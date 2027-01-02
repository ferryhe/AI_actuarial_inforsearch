from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from ..deps import AuthContext, require_permissions
from ..services.read import public_metadata
from ..services.weekly_explanations import (
    generate_weekly_explanation,
    get_latest_weekly_explanation,
    get_weekly_explanation,
    preview_weekly_explanation,
    regenerate_weekly_explanation,
    retry_weekly_explanation,
)
from ..services.weekly_updates import (
    WeeklySnapshotNotFoundError,
    get_latest_weekly_update_summary,
    get_weekly_update_summary_detail,
    get_weekly_update_summary_files,
    list_weekly_update_summaries,
    parse_weekly_update_files_query,
    parse_weekly_update_list_query,
)
from .read import _get_db_path

router = APIRouter()


class WeeklySnapshotSummaryModel(BaseModel):
    id: str
    period_start: str
    period_end: str
    generated_at: str
    status: Literal["published", "superseded", "failed"]
    file_count: int
    metadata: dict[str, Any]
    _safe_metadata = field_validator("metadata")(public_metadata)


class WeeklySnapshotDetailModel(WeeklySnapshotSummaryModel):
    summary_markdown: str


class WeeklySnapshotFileModel(BaseModel):
    url: str
    title: str
    original_filename: str | None
    first_seen: str
    category: str | None
    keywords: list[str]
    summary: str | None
    bilingual_metadata: dict[str, Any] | None = None
    _safe_metadata = field_validator("bilingual_metadata")(public_metadata)
    published_time: str | None = None
    publication_reference: dict[str, Any] | None = None
    intake_timing: Literal["new", "backfill", "other"] | None = None
    file_available: bool | None = None


class WeeklySnapshotListModel(BaseModel):
    summaries: list[WeeklySnapshotSummaryModel]
    total: int
    limit: int
    offset: int


class WeeklySnapshotLatestModel(BaseModel):
    summary: WeeklySnapshotSummaryModel | None


class WeeklySnapshotDetailEnvelopeModel(BaseModel):
    summary: WeeklySnapshotDetailModel


class WeeklySnapshotFilesModel(BaseModel):
    snapshot_id: str
    files: list[WeeklySnapshotFileModel]
    total: int
    limit: int
    offset: int
    included_count: int
    truncated: bool
    published_only: bool = False
    backfill_count: int | None = None
    material_publication_count: int | None = None


class WeeklyExplanationModel(BaseModel):
    snapshot_id: str
    status: Literal["missing", "complete", "failed"]
    explanation_zh: str
    explanation_en: str
    generated_at: str | None
    generation_mode: Literal["ai", "empty", "fallback", "catalog"] | None = None


class WeeklyExplanationEnvelopeModel(BaseModel):
    explanation: WeeklyExplanationModel | None


def _not_found_response() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "Weekly snapshot not found"})


@router.get("/weekly-updates", response_model=WeeklySnapshotListModel)
def api_weekly_updates(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    query = parse_weekly_update_list_query(request.query_params)
    return list_weekly_update_summaries(db_path=_get_db_path(request), **query)


@router.get("/weekly-updates/latest", response_model=WeeklySnapshotLatestModel)
def api_weekly_updates_latest(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    return get_latest_weekly_update_summary(db_path=_get_db_path(request))


def _explanation_generator(request: Request):
    return getattr(request.app.state, "weekly_explanation_generator", None)


@router.get(
    "/weekly-updates/explanations/latest",
    response_model=WeeklyExplanationEnvelopeModel,
)
def api_weekly_explanation_latest(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
) -> dict[str, object]:
    return {"explanation": get_latest_weekly_explanation(db_path=_get_db_path(request))}


@router.post(
    "/weekly-updates/{snapshot_id}/explanation/generate",
    response_model=WeeklyExplanationEnvelopeModel,
)
def api_weekly_explanation_generate(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("tasks.run")),
):
    try:
        explanation = generate_weekly_explanation(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
            generator=_explanation_generator(request),
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()
    return {"explanation": explanation}


@router.post(
    "/weekly-updates/{snapshot_id}/explanation/retry",
    response_model=WeeklyExplanationEnvelopeModel,
)
def api_weekly_explanation_retry(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("tasks.run")),
):
    try:
        explanation = retry_weekly_explanation(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
            generator=_explanation_generator(request),
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()
    return {"explanation": explanation}


class WeeklyExplanationMaintenancePreviewModel(BaseModel):
    snapshot_id: str
    file_count: int
    membership_sha256: str
    candidate_count: int
    selection: list[dict[str, Any]]
    budgets: dict[str, Any]
    budget_error: str | None
    prompt_version: str | None
    model_calls: int


class WeeklyExplanationMaintenanceModel(WeeklyExplanationEnvelopeModel):
    receipt: dict[str, Any]


@router.get(
    "/weekly-updates/{snapshot_id}/explanation/preview",
    response_model=WeeklyExplanationMaintenancePreviewModel,
)
def api_weekly_explanation_preview(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("tasks.run")),
):
    try:
        return preview_weekly_explanation(db_path=_get_db_path(request), snapshot_id=snapshot_id)
    except WeeklySnapshotNotFoundError:
        return _not_found_response()


@router.post(
    "/weekly-updates/{snapshot_id}/explanation/regenerate",
    response_model=WeeklyExplanationMaintenanceModel,
)
def api_weekly_explanation_regenerate(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("tasks.run")),
):
    try:
        return regenerate_weekly_explanation(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
            generator=_explanation_generator(request),
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()


@router.get(
    "/weekly-updates/{snapshot_id}/explanation",
    response_model=WeeklyExplanationEnvelopeModel,
)
def api_weekly_explanation_detail(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
):
    try:
        explanation = get_weekly_explanation(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()
    return {"explanation": explanation}


@router.get(
    "/weekly-updates/{snapshot_id}/files",
    response_model=WeeklySnapshotFilesModel,
    response_model_exclude_unset=True,
)
def api_weekly_update_files(
    snapshot_id: str,
    request: Request,
    published_only: bool = False,
    classified: bool = False,
    _auth: AuthContext = Depends(require_permissions("files.read")),
):
    query = parse_weekly_update_files_query(request.query_params)
    try:
        return get_weekly_update_summary_files(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
            published_only=published_only,
            classified=classified,
            **query,
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()


@router.get(
    "/weekly-updates/{snapshot_id}",
    response_model=WeeklySnapshotDetailEnvelopeModel,
)
def api_weekly_update_detail(
    snapshot_id: str,
    request: Request,
    _auth: AuthContext = Depends(require_permissions("files.read")),
):
    try:
        return get_weekly_update_summary_detail(
            db_path=_get_db_path(request),
            snapshot_id=snapshot_id,
        )
    except WeeklySnapshotNotFoundError:
        return _not_found_response()
