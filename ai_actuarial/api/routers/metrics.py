from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ai_actuarial.api.content_limit_metrics import metrics as content_limit_metrics
from ai_actuarial.api.content_limits import DATABASE_ERRORS, RETENTION_SECONDS, _utc_epoch
from ai_actuarial.api.deps import AuthContext, require_authenticated_permissions
from ai_actuarial.api.middleware.rate_limit import ROLE_RATE_LIMITS
from ai_actuarial.build_info import detailed_build_info, public_build_info

router = APIRouter()

# Global metrics state (protected by _metrics_lock for thread safety)
_metrics_start_time: float = time.time()
_request_counts: dict[str, int] = defaultdict(int)
_total_requests: int = 0
_metrics_lock = threading.Lock()


def record_request(endpoint: str) -> None:
    """Record a request to an endpoint (thread-safe)."""
    global _total_requests
    with _metrics_lock:
        _total_requests += 1
        _request_counts[endpoint] += 1


def get_uptime_seconds() -> float:
    return time.time() - _metrics_start_time


@router.get("/metrics/content-limits")
def get_content_limit_metrics(
    request: Request,
    response: Response,
    start: str,
    end: str,
    _auth: AuthContext = Depends(require_authenticated_permissions("logs.system.read")),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    quota = request.app.state.content_limits
    if quota is None:
        return {"mode": "unconfigured"}
    try:
        since, until = _utc_epoch(start), _utc_epoch(end)
    except ValueError as exc:
        raise HTTPException(422, "Provide UTC ISO timestamps.") from exc
    if not 0 < until - since <= RETENTION_SECONDS or until > quota.now():
        raise HTTPException(422, "Provide a past interval of at most 14 days.")
    try:
        return content_limit_metrics(quota, since, until)
    except DATABASE_ERRORS as exc:
        raise HTTPException(503, "Content limit metrics are temporarily unavailable.") from exc


get_content_limit_metrics  # reason: FastAPI registers this handler through the router decorator.


@router.get("/metrics")
async def get_metrics(
    request: Request,
    _auth: AuthContext = Depends(require_authenticated_permissions("logs.system.read")),
) -> dict:
    """Return system metrics in JSON format (authenticated system-log permission required)."""
    rate_limit_tiers = {}
    for role, limit in ROLE_RATE_LIMITS.items():
        rate_limit_tiers[role] = {"limit_per_minute": limit}

    with _metrics_lock:
        total = _total_requests
        by_endpoint = dict(_request_counts)

    return {
        "uptime_seconds": round(get_uptime_seconds(), 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "requests": {
            "total": total,
            "by_endpoint": by_endpoint,
        },
        "rate_limits": {
            "enabled": bool(getattr(request.app.state, "enable_rate_limiting", False)),
            "defaults": str(getattr(request.app.state, "rate_limit_defaults", "") or ""),
            "storage_backend": (
                "memory"
                if getattr(request.app.state, "rate_limit_storage_uri", "memory://") == "memory://"
                else "configured"
            ),
            "tiers": rate_limit_tiers,
        },
        "version": public_build_info()["release_manifest_id"],
        "build_info": detailed_build_info(),
    }
