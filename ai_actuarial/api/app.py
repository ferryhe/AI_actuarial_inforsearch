from __future__ import annotations

import logging
import os
import re
import secrets
import time

from fastapi import FastAPI, HTTPException
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from itsdangerous import BadSignature, URLSafeSerializer

from ai_actuarial.answer_policy import AnswerUsage, current_usage
from ai_actuarial.assistant.router import router as assistant_router
from ai_actuarial.build_info import public_build_info
from ai_actuarial.config import settings
from ai_actuarial.postgres import resolve_data_root, resolve_database_config
from ai_actuarial.shared_auth import hash_token
from ai_actuarial.shared_runtime import (
    load_sites_config,
    resolve_data_path,
    resolve_fastapi_env,
    resolve_runtime_features,
)
from ai_actuarial.storage import Storage
from ai_actuarial.task_runtime import NativeTaskRuntime

from .client_ip import validate_proxy_config
from .content_limits import ContentLimits
from .deps import _extract_presented_token, _session_allows_explicit_token
from .logging_config import configure_application_logging
from .middleware import RateLimitMiddleware
from .middleware.content_limits import (
    ContentAdmissionMiddleware,
    ContentDeliveryMiddleware,
    content_limit_lifespan,
)
from .route_inventory import (
    collect_fastapi_api_paths,
    collect_fastapi_route_signatures,
)
from .routers.agentic_rag import router as agentic_rag_router
from .routers.article_interpretations import router as article_interpretations_router
from .routers.assistant_help import router as assistant_help_router
from .routers.assistant_runtime import router as assistant_runtime_router
from .routers.auth import router as auth_router
from .routers.chat import router as chat_router
from .routers.feedback import feedback_disabled_response
from .routers.feedback import router as feedback_router
from .routers.files_write import router as files_write_router
from .routers.meta import router as meta_router
from .routers.metrics import router as metrics_router
from .routers.migration import router as migration_router
from .routers.ops_read import router as ops_read_router
from .routers.ops_write import router as ops_write_router
from .routers.rag_admin import router as rag_admin_router
from .routers.read import router as read_router
from .routers.ready_data_automation import router as ready_data_automation_router
from .routers.ready_data_publication import router as ready_data_publication_router
from .routers.reg_prod import router as reg_prod_router
from .routers.support import router as support_router
from .routers.weekly_updates import router as weekly_updates_router

logger = logging.getLogger(__name__)

CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}


def _native_paths(app: FastAPI) -> list[str]:
    return collect_fastapi_api_paths(app)


def _resolve_database():
    config_data = load_sites_config()
    return resolve_database_config(config_data)


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _presented_api_token(request) -> bool:
    return bool(_extract_presented_token(request)) and _session_allows_explicit_token(request)


def _csrf_serializer(request) -> URLSafeSerializer | None:
    secret = str(getattr(request.app.state, "fastapi_session_secret", "") or "")
    if not secret:
        return None
    return URLSafeSerializer(secret, salt="fastapi-csrf")


def _create_csrf_token(request) -> str:
    serializer = _csrf_serializer(request)
    if serializer is None:
        return ""
    return serializer.dumps({"nonce": secrets.token_urlsafe(32)})


def _valid_csrf_token(request, token: str) -> bool:
    serializer = _csrf_serializer(request)
    if serializer is None or not token:
        return False
    try:
        data = serializer.loads(token)
    except BadSignature:
        return False
    except Exception:
        return False
    return isinstance(data, dict) and isinstance(data.get("nonce"), str) and bool(data.get("nonce"))


def _default_session_cookie_secure(require_auth: bool, config_data: dict[str, object]) -> bool:
    fastapi_env, _source = resolve_fastapi_env(config_data)
    if not fastapi_env:
        fastapi_env = settings.FASTAPI_ENV
    return fastapi_env in {"prod", "production"} and require_auth


def _apply_runtime_feature_state(app: FastAPI, features: dict[str, object]) -> None:
    app.state.feedback_enabled = bool(features.get("feedback_enabled"))
    app.state.assistant_enabled = bool(features.get("assistant_enabled"))
    app.state.assistant_public_kb_ids = list(features.get("assistant_public_kb_ids") or [])
    app.state.assistant_staff_kb_ids = list(features.get("assistant_staff_kb_ids") or [])
    app.state.feedback_site_key = str(features.get("feedback_site_key") or "")
    app.state.feedback_rate_limit = str(features.get("feedback_rate_limit") or "")
    if app.state.feedback_enabled and not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]{0,63}", app.state.feedback_site_key
    ):
        raise ValueError("Enabled feedback requires a valid deployment feedback_site_key")
    if app.state.assistant_enabled:
        try:
            from ai_actuarial.features.assistant import install as install_assistant_feature
        except ModuleNotFoundError as exc:
            if exc.name != "ai_actuarial.features.assistant":
                raise
        else:
            install_assistant_feature(app)
    app.state.require_auth = bool(features.get("require_auth"))
    app.state.enable_global_logs_api = bool(features.get("enable_global_logs_api"))
    app.state.enable_rate_limiting = bool(features.get("enable_rate_limiting"))
    app.state.enable_csrf = bool(features.get("enable_csrf"))
    app.state.enable_security_headers = bool(features.get("enable_security_headers"))
    app.state.expose_error_details = bool(features.get("expose_error_details"))
    app.state.rate_limit_defaults = str(features.get("rate_limit_defaults") or "")
    app.state.rate_limit_storage_uri = str(features.get("rate_limit_storage_uri") or "memory://")
    app.state.content_security_policy = str(features.get("content_security_policy") or "")


def _bootstrap_admin_token(database) -> None:
    token = os.getenv("BOOTSTRAP_ADMIN_TOKEN", "").strip()
    if not token:
        return
    subject = os.getenv("BOOTSTRAP_ADMIN_SUBJECT", "").strip() or "bootstrap-admin"
    storage = Storage(database)
    try:
        storage.upsert_auth_token_by_hash(
            subject=subject,
            group_name="admin",
            token_hash=hash_token(token),
            is_active=True,
        )
    finally:
        storage.close()


def _private_response(path: str) -> bool:
    return path.startswith(
        (
            "/api/chat/",
            "/api/assistant/",
            "/api/agentic-rag/",
            "/api/files/",
            "/api/rag/files/",
            "/api/article-interpretations",
            "/api/download",
            "/api/export",
            "/api/auth/me",
        )
    )


def create_app() -> FastAPI:
    validate_proxy_config()
    config_data = load_sites_config(require_writable=True)
    runtime_features = resolve_runtime_features(config_data)
    fastapi_env, fastapi_env_source = resolve_fastapi_env(config_data)
    production = fastapi_env in {"prod", "production"}
    app = FastAPI(
        title="AI Actuarial Info Search API",
        description=(
            "REST API for the AI Actuarial Info Search platform. "
            "Provides document search, RAG administration, chat, and system management endpoints."
        ),
        version=public_build_info()["release_manifest_id"],
        summary="FastAPI product API for the React frontend.",
        docs_url=None if production else "/docs",
        redoc_url=None if production else "/redoc",
        openapi_url=None if production else "/openapi.json",
        lifespan=content_limit_lifespan,
        responses={
            401: {"description": "Authentication required"},
            403: {"description": "Insufficient permissions"},
            429: {"description": "Rate limit exceeded"},
            500: {"description": "Internal server error"},
        },
    )

    app.state.anonymous_ai_explain_enabled = _env_bool("ANONYMOUS_AI_EXPLAIN_ENABLED", True)

    async def validation_error(request, exc):
        if _private_response(request.url.path):
            return JSONResponse(status_code=422, content={"detail": "Invalid request"})
        return await request_validation_exception_handler(request, exc)

    app.add_exception_handler(RequestValidationError, validation_error)

    app.add_middleware(ContentAdmissionMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Rate limiting middleware (applied after CORS)
    app.add_middleware(
        RateLimitMiddleware,
        enabled=None,
    )

    from starlette.middleware.base import BaseHTTPMiddleware

    class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            if bool(getattr(request.app.state, "enable_security_headers", False)):
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
                response.headers.setdefault("X-Frame-Options", "DENY")
                response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
                response.headers.setdefault(
                    "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
                )
                csp = str(getattr(request.app.state, "content_security_policy", "") or "").strip()
                if csp:
                    response.headers.setdefault("Content-Security-Policy", csp)
            return response

    app.add_middleware(_SecurityHeadersMiddleware)

    class _CsrfProtectionMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            # Let the disabled feature return its stable 404 before CSRF or rate checks.
            if (
                request.method == "POST"
                and request.url.path == "/api/feedback"
                and not getattr(request.app.state, "feedback_enabled", False)
            ):
                return feedback_disabled_response()
            if not bool(getattr(request.app.state, "enable_csrf", False)):
                return await call_next(request)

            if request.url.path.startswith("/api/"):
                serializer = _csrf_serializer(request)
                if serializer is None:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "detail": "FastAPI session secret is required when CSRF protection is enabled"
                        },
                    )

                unsafe_method = request.method.upper() not in CSRF_SAFE_METHODS
                if unsafe_method and not _presented_api_token(request):
                    cookie_token = request.cookies.get(CSRF_COOKIE_NAME) or ""
                    header_token = request.headers.get(CSRF_HEADER_NAME) or ""
                    if (
                        not cookie_token
                        or not header_token
                        or not secrets.compare_digest(cookie_token, header_token)
                        or not _valid_csrf_token(request, cookie_token)
                    ):
                        return JSONResponse(
                            status_code=403,
                            content={"detail": "CSRF token missing or invalid"},
                        )

            response = await call_next(request)
            if request.url.path.startswith("/api/"):
                current_token = request.cookies.get(CSRF_COOKIE_NAME) or ""
                if not _valid_csrf_token(request, current_token):
                    response.set_cookie(
                        key=CSRF_COOKIE_NAME,
                        value=_create_csrf_token(request),
                        path="/",
                        secure=bool(
                            getattr(request.app.state, "fastapi_session_cookie_secure", False)
                        ),
                        httponly=False,
                        samesite=getattr(
                            request.app.state, "fastapi_session_cookie_samesite", "Lax"
                        )
                        or "Lax",
                    )
            return response

    app.add_middleware(_CsrfProtectionMiddleware)

    app.include_router(meta_router, prefix="/api", tags=["meta"])
    app.include_router(support_router, prefix="/api", tags=["support"])
    app.include_router(assistant_help_router, prefix="/api", tags=["assistant-help"])
    app.include_router(assistant_runtime_router, prefix="/api", tags=["assistant-runtime"])
    app.include_router(assistant_router, prefix="/api", tags=["assistant"])
    app.include_router(feedback_router, prefix="/api", tags=["feedback"])
    app.include_router(metrics_router, prefix="/api", tags=["metrics"])
    app.include_router(migration_router, prefix="/api", tags=["migration"])
    app.include_router(read_router, prefix="/api", tags=["read"])
    app.include_router(weekly_updates_router, prefix="/api", tags=["weekly-updates"])
    app.include_router(
        article_interpretations_router, prefix="/api", tags=["article-interpretations"]
    )
    app.include_router(auth_router, prefix="/api", tags=["auth"])
    app.include_router(ops_read_router, prefix="/api", tags=["ops-read"])
    app.include_router(ops_write_router, prefix="/api", tags=["ops-write"])
    app.include_router(files_write_router, prefix="/api", tags=["files-write"])
    app.include_router(rag_admin_router, prefix="/api", tags=["rag-admin"])
    app.include_router(
        ready_data_automation_router,
        prefix="/api",
        tags=["ready-data-automation"],
    )
    app.include_router(
        ready_data_publication_router,
        prefix="/api",
        tags=["ready-data-publication"],
    )
    app.include_router(agentic_rag_router, prefix="/api", tags=["agentic-rag"])
    app.include_router(chat_router, prefix="/api", tags=["chat"])
    app.include_router(reg_prod_router)

    app.state.fastapi_session_secret = os.getenv(
        "FASTAPI_SESSION_SECRET", settings.FASTAPI_SESSION_SECRET
    )
    app.state.fastapi_session_cookie_name = "session"
    app.state.fastapi_session_cookie_path = "/"
    app.state.fastapi_session_cookie_domain = None
    app.state.fastapi_env = fastapi_env
    app.state.fastapi_env_source = fastapi_env_source
    app.state.site_config = config_data
    app.state.fastapi_session_cookie_secure = _env_bool(
        "FASTAPI_SESSION_COOKIE_SECURE",
        settings.FASTAPI_SESSION_COOKIE_SECURE
        or _default_session_cookie_secure(bool(runtime_features["require_auth"]), config_data),
    )
    app.state.fastapi_session_cookie_httponly = True
    app.state.fastapi_session_cookie_samesite = "Lax"
    app.state.database = _resolve_database()
    app.state.content_limits = ContentLimits.from_environment(app.state.database)
    app.state.db_path = app.state.database  # Compatibility for existing service signatures.
    app.state.data_root = resolve_data_root(config_data)
    try:
        _bootstrap_admin_token(app.state.database)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to bootstrap admin auth token")
    _apply_runtime_feature_state(app, runtime_features)
    native_runtime = NativeTaskRuntime(
        ready_data_database=app.state.database, data_root=app.state.data_root
    )
    native_refs = native_runtime.refs()
    app.state.native_task_runtime = native_runtime
    app.state.active_tasks_ref = native_refs.active_tasks_ref
    app.state.task_history_ref = native_refs.task_history_ref
    app.state.task_lock = native_refs.task_lock
    app.state.schedule_ref = native_refs.schedule_ref
    app.state.start_background_task = native_refs.start_background_task
    app.state.init_scheduler = native_refs.init_scheduler
    app.state.set_site_config = native_refs.set_site_config
    app.state.pipeline_baton_status = native_refs.pipeline_baton_status
    app.state.pipeline_baton_start = native_refs.pipeline_baton_start
    app.state.pipeline_baton_tick = native_refs.pipeline_baton_tick
    app.state.pipeline_baton_configure = native_refs.pipeline_baton_configure
    app.state.native_route_signatures = collect_fastapi_route_signatures(app)
    app.state.legacy_api_fallback_allowed = False

    @app.api_route(
        "/api/{retired_api_path:path}",
        methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    async def block_retired_api_fallback(retired_api_path: str) -> None:
        raise HTTPException(
            status_code=410,
            detail=(
                "Legacy /api fallback is disabled in FastAPI-only mode. "
                f"Port /api/{retired_api_path} to ai_actuarial/api/routers before exposing it in React."
            ),
        )

    block_retired_api_fallback  # reason: FastAPI registers this nested decorated route.

    try:
        app.state.init_scheduler()
    except Exception:  # noqa: BLE001
        logger.exception("Failed to initialize native FastAPI scheduler")

    app.state.native_paths = _native_paths(app)

    # Attach metrics tracking to request lifecycle
    from .routers.metrics import record_request

    class _MetricsMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path in {
                "/api/chat/query",
                "/api/agentic-rag/chat",
                "/api/assistant/query",
                "/api/assistant/v1/query",
                "/api/assistant/runtime/query",
            }:
                usage = AnswerUsage()
                token = current_usage.set(usage)
                started = time.monotonic()
                try:
                    response = await call_next(request)
                finally:
                    current_usage.reset(token)
                if usage.anonymous is not None:
                    sdk_retries = max(0, usage.http_attempts - usage.calls)
                    missing_cost = usage.missing_cost + sdk_retries
                    known_cost = usage.cost_usd if usage.calls > usage.missing_cost else "unknown"
                    logger.info(
                        "ai_usage site=%s endpoint=%s anonymous=%d status=%d latency_ms=%d "
                        "calls=%d http_attempts=%d input_tokens=%d output_tokens=%d missing_usage=%d "
                        "cost_usd=%s known_cost_usd=%s missing_cost=%d observed_answers=%d "
                        "copy_hits=%d false_positives=unknown",
                        app.state.feedback_site_key
                        or (app.state.site_config.get("article_interpretation") or {}).get(
                            "environment", "local"
                        ),
                        request.url.path,
                        int(usage.anonymous),
                        response.status_code,
                        (time.monotonic() - started) * 1000,
                        usage.calls,
                        usage.http_attempts,
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.missing_usage + sdk_retries,
                        known_cost if not missing_cost else "unknown",
                        known_cost,
                        missing_cost,
                        usage.observed,
                        usage.hits,
                    )
            else:
                response = await call_next(request)
            if _private_response(request.url.path) or (
                request.url.path == "/api/files" and getattr(request.state, "auth_context", None)
            ):
                response.headers["Cache-Control"] = "private, no-store"
            record_request(request.url.path)
            return response

    app.add_middleware(_MetricsMiddleware)
    app.add_middleware(ContentDeliveryMiddleware)

    return app


def run_server(host: str = "127.0.0.1", port: int = 5000, reload: bool = False) -> None:
    import uvicorn

    config_data = load_sites_config()
    configure_application_logging(
        log_file=resolve_data_path(settings.LOG_FILE, data_root=resolve_data_root(config_data)),
        level=settings.LOG_LEVEL,
    )
    uvicorn.run(
        "ai_actuarial.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        log_config=None,
        proxy_headers=False,
    )
