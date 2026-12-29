from __future__ import annotations

from datetime import date
from typing import Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ai_actuarial.storage import Storage

from ..content_limits import mark_content
from ..deps import AuthContext, effective_permissions, require_permissions, restricted_kbs
from ..services.globe import read_globe
from ..services.read import (
    FileListValidationError,
    get_dashboard_stats,
    get_file_detail,
    get_file_markdown,
    list_categories,
    list_files,
    list_source_portals,
    list_sources,
    parse_file_list_query,
    source_portal_daily_intake,
)


class SourceOption(BaseModel):
    source_key: str
    source_name_zh: str
    source_name_en: str
    count: int
    aliases: list[str]


class SourcesResponse(BaseModel):
    sources: list[str]
    source_options: list[SourceOption]


router = APIRouter()


def _get_db_path(request: Request):
    db_path = getattr(request.app.state, "database", None) or getattr(
        request.app.state, "db_path", None
    )
    if not db_path:
        raise HTTPException(status_code=500, detail="Database path is unavailable")
    return db_path


def _check_document_membership(request: Request, auth: AuthContext, url: str) -> None:
    blocked = restricted_kbs(request, auth)
    if not url or not blocked:
        return
    storage = Storage(_get_db_path(request))
    try:
        members = {
            row[0]
            for row in storage._conn.execute(
                "SELECT kb_id FROM rag_kb_files WHERE file_url=?", (url,)
            ).fetchall()
        }
    finally:
        storage.close()
    if members and members <= blocked:
        raise HTTPException(status_code=404, detail="File not found")


def _can_read_markdown(request: Request, auth: AuthContext) -> bool:
    return "markdown.read" in effective_permissions(request, auth)


def _get_active_task_count(request: Request) -> int:
    active_tasks_ref = getattr(request.app.state, "active_tasks_ref", None)
    if not isinstance(active_tasks_ref, dict):
        return 0

    task_lock = getattr(request.app.state, "task_lock", None)
    if task_lock is None:
        return len(active_tasks_ref)

    with task_lock:
        return len(active_tasks_ref)


def _extract_encoded_file_url(request: Request, *, suffix: str) -> str | None:
    raw_path = request.scope.get("raw_path")
    if not isinstance(raw_path, (bytes, bytearray)):
        return None

    try:
        raw_text = bytes(raw_path).decode("ascii")
    except Exception:
        return None

    prefix = "/api/files/"
    if not raw_text.startswith(prefix) or not raw_text.endswith(suffix):
        return None

    return raw_text[len(prefix) : -len(suffix)]


def _decode_file_url_path(request: Request, file_url: str, *, suffix: str) -> str:
    encoded = _extract_encoded_file_url(request, suffix=suffix)
    if not encoded:
        return file_url

    try:
        return unquote(encoded)
    except Exception:
        return file_url


def _can_view_sensitive_file_fields(auth: AuthContext) -> bool:
    return bool(auth.token) and (
        "files.download" in auth.permissions
        or "files.delete" in auth.permissions
        or "catalog.write" in auth.permissions
    )


@router.get("/stats")
def api_stats(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("stats.read")),
) -> dict[str, int]:
    return get_dashboard_stats(
        db_path=_get_db_path(request),
        active_tasks=_get_active_task_count(request),
    )


@router.get("/sources", response_model=SourcesResponse)
def api_sources(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    return list_sources(db_path=_get_db_path(request))


@router.get("/source-portals")
def api_source_portals(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    return list_source_portals(db_path=_get_db_path(request), include_collection_activity=False)


@router.get("/source-portals/daily")
def api_source_portals_daily(
    request: Request,
    day: date,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    return source_portal_daily_intake(db_path=_get_db_path(request), day=day)


@router.get("/categories")
def api_categories(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, list[str]]:
    mode = str(request.query_params.get("mode", "") or "")
    return list_categories(db_path=_get_db_path(request), mode=mode)


@router.get("/globe")
def api_globe(
    request: Request,
    year: int | None = Query(None, ge=1, le=9999),
    period: Literal["today", "last-7-days", "last-month"] | None = None,
    location: str = Query("", pattern=r"^(?:[A-Z]{2}|GLOBAL|UNKNOWN)?$"),
    category: str = Query("", max_length=128),
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0, le=1_000_000),
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    if year is not None and period is not None:
        raise HTTPException(status_code=422, detail="Choose either year or period")
    return read_globe(
        period=period,
        db_path=_get_db_path(request),
        year=year,
        location=location,
        category=category,
        query=q.strip(),
        offset=offset,
    )


@router.get("/files")
def api_files(
    request: Request,
    auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    try:
        query = parse_file_list_query(request.query_params)
    except FileListValidationError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    if query.include_deleted and "files.delete" not in auth.permissions:
        detail = "Unauthorized" if not auth.token else "Forbidden"
        status_code = 401 if not auth.token else 403
        raise HTTPException(status_code=status_code, detail=detail)
    return list_files(
        db_path=_get_db_path(request),
        query=query,
        include_sensitive=_can_view_sensitive_file_fields(auth),
        allow_material_markdown=_can_read_markdown(request, auth),
    )


@router.get("/files/detail")
def api_file_detail(
    request: Request,
    auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    url = str(request.query_params.get("url", "") or "").strip()
    raw_file_id = request.query_params.get("file_id")
    file_id: int | None = None
    if raw_file_id is not None:
        try:
            file_id = int(raw_file_id)
        except ValueError:
            return JSONResponse(
                status_code=400, content={"error": "file_id must be a positive integer"}
            )
        if file_id < 1 or file_id > 2**63 - 1 or str(file_id) != raw_file_id or url:
            return JSONResponse(
                status_code=400, content={"error": "file_id must be a positive integer"}
            )
    elif not url:
        return JSONResponse(status_code=400, content={"error": "url parameter is required"})

    file_data = get_file_detail(
        db_path=_get_db_path(request),
        url=url,
        file_id=file_id,
        include_sensitive=_can_view_sensitive_file_fields(auth),
        allow_material_markdown=_can_read_markdown(request, auth),
        compact=request.query_params.get("view") == "compact",
    )
    if not file_data:
        return JSONResponse(status_code=404, content={"error": "File not found"})

    if _can_read_markdown(request, auth):
        _check_document_membership(request, auth, file_data.get("url", url))
        if (file_data.get("markdown_content") or "").strip():
            mark_content(request, auth, [file_data["url"]])
    return {"file": file_data}


@router.get("/files/{file_url:path}/markdown")
def api_file_markdown(
    file_url: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("markdown.read")),
) -> dict[str, object]:
    decoded_url = _decode_file_url_path(request, file_url, suffix="/markdown")
    _check_document_membership(request, _auth, decoded_url)
    result = get_file_markdown(db_path=_get_db_path(request), url=decoded_url)
    if result is None:
        raise HTTPException(status_code=404, detail="File not found")
    if ((result.get("markdown") or {}).get("markdown_content") or "").strip():
        mark_content(request, _auth, [decoded_url])
    return result
