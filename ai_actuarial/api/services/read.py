from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ai_actuarial.api.services.weekly_updates import (
    _verified_publication_timing,
    current_utc_iso_week_period,
    display_publication_timing,
    eastern_intake_day,
    publication_timing,
    weekly_intake,
)
from ai_actuarial.publication_dates import reviewed_catalog_publication_date
from ai_actuarial.shared_runtime import get_categories_config_path, load_yaml, parse_int_clamped
from ai_actuarial.source_portals import (
    RETIRED_PORTAL_KEYS,
    SIA_FAC_ENTRY_LINKS,
    SOA_AI_ENTRY_LINKS,
    SOURCE_PORTAL_URLS,
    SOURCE_PORTALS,
    source_portal_cards,
    source_portal_for_observation,
)
from ai_actuarial.source_registry import source_sql
from ai_actuarial.storage import EASTERN_FILE_INTAKE_DATE_SQL, Storage

PUBLIC_FILE_LIST_FIELDS: tuple[str, ...] = (
    "url",
    "title",
    "source_site",
    "source_key",
    "source_name_zh",
    "source_name_en",
    "source_page_url",
    "original_filename",
    "bytes",
    "content_type",
    "last_modified",
    "published_time",
    "first_seen",
    "last_seen",
    "crawl_time",
    "category",
    "summary",
    "keywords",
    "bilingual_metadata",
    "has_markdown",
    "markdown_source",
    "markdown_updated_at",
    "rag_chunk_count",
    "rag_indexed_at",
)

SENSITIVE_FILE_FIELDS: tuple[str, ...] = (
    "sha256",
    "local_path",
    "etag",
    "deleted_at",
)

FILE_LIST_FIELDS: tuple[str, ...] = PUBLIC_FILE_LIST_FIELDS + SENSITIVE_FILE_FIELDS

PUBLIC_FILE_DETAIL_FIELDS: tuple[str, ...] = PUBLIC_FILE_LIST_FIELDS + (
    "publication_date",
    "publication_reference",
    "has_local_original",
    "catalog_status",
    "catalog_version",
    "catalog_processed_at",
    "catalog_updated_at",
    "rag_kb_entries",
)

FILE_LIST_ORDER_FIELDS = frozenset(
    {
        "id",
        "url",
        "title",
        "source_site",
        "bytes",
        "first_seen",
        "last_seen",
        "crawl_time",
        "publication_date",
        "snapshot_order",
    }
)
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


class FileListValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FileListQuery:
    limit: int
    offset: int
    order_by: str
    order_dir: str
    query: str
    source: str
    category: str
    include_deleted: bool
    first_seen_from: str | None
    first_seen_before: str | None
    snapshot_id: str
    view: str = "files"


def _parse_first_seen_boundary(value: str, *, field: str) -> tuple[str, datetime]:
    text = str(value or "").strip()
    if not _RFC3339_RE.fullmatch(text):
        raise FileListValidationError(f"{field} must be a timezone-aware RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(
            text.replace("t", "T").replace("z", "+00:00").replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise FileListValidationError(
            f"{field} must be a timezone-aware RFC3339 timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FileListValidationError(f"{field} must be a timezone-aware RFC3339 timestamp")
    normalized = parsed.astimezone(timezone.utc)
    return normalized.isoformat(), normalized


def parse_file_list_query(raw_query: Mapping[str, str | None]) -> FileListQuery:
    first_seen_from_raw = str(raw_query.get("first_seen_from", "") or "").strip()
    first_seen_before_raw = str(raw_query.get("first_seen_before", "") or "").strip()
    has_period_boundary = "first_seen_from" in raw_query or "first_seen_before" in raw_query
    first_seen_from = None
    first_seen_before = None
    parsed_from = None
    parsed_before = None
    if first_seen_from_raw:
        first_seen_from, parsed_from = _parse_first_seen_boundary(
            first_seen_from_raw,
            field="first_seen_from",
        )
    if first_seen_before_raw:
        first_seen_before, parsed_before = _parse_first_seen_boundary(
            first_seen_before_raw,
            field="first_seen_before",
        )
    if has_period_boundary and not (first_seen_from_raw and first_seen_before_raw):
        raise FileListValidationError(
            "first_seen_from and first_seen_before must be provided together"
        )
    if parsed_from is not None and parsed_before is not None:
        if parsed_from >= parsed_before:
            raise FileListValidationError("first_seen_from must be before first_seen_before")

    view = str(raw_query.get("view", "files") or "files")
    if view not in {"files", "materials"}:
        raise FileListValidationError("Invalid view")
    snapshot_id = str(raw_query.get("snapshot_id", "") or "").strip()
    include_deleted = str(raw_query.get("include_deleted", "false") or "false").lower() == "true"
    if snapshot_id or has_period_boundary or include_deleted:
        view = "files"

    if snapshot_id:
        default_order = "snapshot_order"
    elif has_period_boundary:
        default_order = "first_seen"
    else:
        default_order = "publication_date" if view == "materials" else "last_seen"
    order_by = str(raw_query.get("order_by", default_order) or "").strip().lower()
    if order_by not in FILE_LIST_ORDER_FIELDS or (order_by == "snapshot_order" and not snapshot_id):
        raise FileListValidationError("Invalid order_by")
    default_direction = "asc" if order_by == "snapshot_order" else "desc"
    order_dir = str(raw_query.get("order_dir", default_direction) or "").strip().lower()
    if order_dir not in {"asc", "desc"}:
        raise FileListValidationError("Invalid order_dir")

    return FileListQuery(
        limit=parse_int_clamped(
            raw_query.get("limit", 20), default=20, min_value=1, max_value=1000
        ),
        offset=parse_int_clamped(
            raw_query.get("offset", 0), default=0, min_value=0, max_value=1_000_000
        ),
        order_by=order_by,
        order_dir=order_dir,
        query=str(raw_query.get("query", "") or ""),
        source=str(raw_query.get("source", "") or ""),
        category=str(raw_query.get("category", "") or ""),
        include_deleted=include_deleted,
        first_seen_from=first_seen_from,
        first_seen_before=first_seen_before,
        snapshot_id=snapshot_id,
        view=view,
    )


def public_metadata(value: Any) -> Any:
    """Nested catalog/weekly metadata can include raw extraction and evidence fields."""
    if isinstance(value, dict):
        return {
            key: public_metadata(item)
            for key, item in value.items()
            if key
            not in {
                "content",
                "markdown_content",
                "markdown",
                "document_content",
                "raw_text",
                "full_text",
                "body",
                "body_markdown_zh",
                "body_markdown_en",
                "text_snippet",
                "evidence",
                "retrieved_blocks",
                "citations",
                "chunks",
                "quote",
            }
        }
    if isinstance(value, list):
        return [public_metadata(item) for item in value]
    return value


def _project_file_row(
    file_row: dict[str, Any], *, include_sensitive: bool = False
) -> dict[str, Any]:
    fields = FILE_LIST_FIELDS if include_sensitive else PUBLIC_FILE_LIST_FIELDS
    return {field: file_row.get(field) for field in fields}


def project_database_files(
    files: list[dict[str, Any]], *, include_sensitive: bool = False
) -> list[dict[str, Any]]:
    return [_project_file_row(item, include_sensitive=include_sensitive) for item in files]


def get_dashboard_stats(*, db_path: str, active_tasks: int) -> dict[str, int]:
    storage = Storage(db_path)
    try:
        return {
            "total_files": storage.get_file_count(
                require_local=True, exclude_urls=SOURCE_PORTAL_URLS
            ),
            "cataloged_files": storage.get_cataloged_count(exclude_urls=SOURCE_PORTAL_URLS),
            "total_sources": storage.get_sources_count(exclude_urls=SOURCE_PORTAL_URLS),
            "active_tasks": active_tasks,
        }
    finally:
        storage.close()


def list_categories(*, db_path: str, mode: str = "") -> dict[str, list[str]]:
    if mode.strip().lower() == "used":
        storage = Storage(db_path)
        try:
            categories = storage.get_unique_categories(exclude_urls=SOURCE_PORTAL_URLS)
        finally:
            storage.close()
        return {"categories": categories}

    category_config_path = get_categories_config_path()
    if os.path.exists(category_config_path):
        cat_config = load_yaml(category_config_path, default={})
        configured = cat_config.get("categories") or {}
        if isinstance(configured, dict):
            return {"categories": list(configured.keys())}
        return {"categories": []}

    storage = Storage(db_path)
    try:
        categories = storage.get_unique_categories(exclude_urls=SOURCE_PORTAL_URLS)
    finally:
        storage.close()
    return {"categories": categories}


def list_sources(*, db_path: str) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        options = storage.get_source_options(exclude_urls=SOURCE_PORTAL_URLS)
        sources = [row["source_key"] for row in options]
    finally:
        storage.close()
    return {"sources": sources, "source_options": options}


def _source_intake(storage: Storage) -> Iterator[tuple[dict[str, Any], str, str | None]]:
    now = datetime.now(timezone.utc)
    closed_at = now.isoformat()
    offset = 0
    while True:
        snapshots, total = storage.list_weekly_snapshots(limit=100, offset=offset)
        for snapshot in snapshots:
            if snapshot["period_end"] <= closed_at:
                yield from weekly_intake(storage, snapshot, use_versioned_dates=False)
        offset += len(snapshots)
        if not snapshots or offset >= total:
            break

    start, end = current_utc_iso_week_period(now)
    offset = 0
    while True:
        rows, total = storage.query_files_with_catalog(
            first_seen_from=start,
            first_seen_before=end,
            order_by="id",
            include_deleted=True,
            limit=500,
            offset=offset,
        )
        for row in rows:
            if row["deleted_at"] is None:
                timing, published_on = publication_timing(row)
                yield row, timing, published_on
        offset += len(rows)
        if not rows or offset >= total:
            break


def _source_intake_updates(
    storage: Storage,
    portal_keys: set[str],
    *,
    rows: Iterator[tuple[dict[str, Any], str, str | None]] | None = None,
) -> dict[str | None, list[dict[str, Any]]]:
    by_host: dict[str, set[str]] = {}
    for portal in SOURCE_PORTALS:
        host = (urlsplit(portal.url).hostname or "").removeprefix("www.")
        site_id = portal.site_ids[0] if portal.site_ids else portal.portal_key
        by_host.setdefault(host, set()).add(site_id)
    by_key: dict[str | None, dict[str, dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for row, timing, published_on in _source_intake(storage) if rows is None else rows:
        url = row["url"]
        first_seen = row["first_seen"]
        day = eastern_intake_day(first_seen)
        if day is None:
            continue
        acquired_on = day.isoformat()
        identity = (url, first_seen)
        if identity in seen:
            continue
        seen.add(identity)

        referrer = row.get("source_page_url") or ""
        source_key = row.get("source_key")
        site = source_key if source_key == "arxiv" else row.get("source_site") or source_key or ""
        portal_key = source_portal_for_observation(site, url, referrer)
        if portal_key is None:
            host = (urlsplit(referrer or url).hostname or "").removeprefix("www.")
            site_ids = by_host.get(host, set())
            if len(site_ids) == 1:
                portal_key = source_portal_for_observation(next(iter(site_ids)), url, referrer)
        days = by_key.setdefault(portal_key if portal_key in portal_keys else None, {})
        update = days.setdefault(
            acquired_on,
            {
                "acquired_on": acquired_on,
                "new_count": 0,
                "backfill_count": 0,
                "other_count": 0,
                "files": [],
            },
        )
        update[f"{timing}_count"] += 1
        titles = {}
        if rows is not None:
            metadata = row.get("bilingual_metadata") or {}
            titles = {
                f"title_{lang}": metadata[lang]["title"]
                for lang in ("zh", "en")
                if isinstance(metadata.get(lang), dict)
                and isinstance(metadata[lang].get("title"), str)
            }
        update["files"].append(
            {
                "url": url,
                "title": row.get("title") or row.get("original_filename") or url,
                "first_seen": first_seen,
                "timing": timing,
                "published_on": published_on,
                **(
                    {"publication_reference": row["publication_reference"]}
                    if row.get("publication_reference") and not published_on
                    else {}
                ),
                "available": row.get("file_available", True),
                **titles,
            }
        )
    for days in by_key.values():
        for update in days.values():
            update["files"].sort(
                key=lambda row: (
                    row["timing"] == "new",
                    row["published_on"] or row.get("publication_reference", {}).get("value", ""),
                ),
                reverse=True,
            )
    return {
        key: sorted(days.values(), key=lambda update: update["acquired_on"], reverse=True)
        for key, days in by_key.items()
    }


def _arxiv_intake_days(storage: Storage, day: date | None = None):
    day_filter = " = ?" if day is not None else " IS NOT NULL"
    aggregate = "ARRAY_AGG(url)" if day is not None else "COUNT(*)"
    # Resolve canonical sources only after narrowing to official paper URLs.
    return storage._conn.execute(
        f"""
        WITH official_files AS MATERIALIZED (
            SELECT url, sha256, source_site, first_seen
            FROM files
            WHERE starts_with(url, 'https://arxiv.org/')
              AND url ~ '^https://arxiv[.]org/(abs|html|pdf)/[^/?#]+'
              AND deleted_at IS NULL AND NULLIF(local_path, '') IS NOT NULL
        )
        SELECT intake_day, {aggregate} FROM (
            SELECT {EASTERN_FILE_INTAKE_DATE_SQL} AS intake_day, f.url
            FROM official_files f
            WHERE {source_sql()} = 'arxiv'
        ) AS manual_intake
        WHERE intake_day{day_filter}
        GROUP BY intake_day
        ORDER BY intake_day DESC
        """,
        (day,) if day is not None else (),
    ).fetchall()


def source_portal_daily_intake(*, db_path: str, day: date) -> dict[str, Any]:
    """Show visible intake for published observations and manual arXiv submissions."""
    acquired_on = day.isoformat()
    storage = Storage(db_path)
    try:
        keys = {
            key
            for (key,) in storage._conn.execute(
                "SELECT portal_key FROM source_portal_updates WHERE acquired_on = ?",
                (acquired_on,),
            ).fetchall()
            if key not in RETIRED_PORTAL_KEYS
        }
        arxiv_urls = dict(_arxiv_intake_days(storage, day)).get(day)
        if not keys and not arxiv_urls:
            return {"intake": {}}
        end = datetime.combine(day + timedelta(days=1), time.min, ZoneInfo("America/New_York"))

        def daily_rows(*, urls=None):
            files, _ = storage.query_files_with_catalog(
                first_seen_from=None if urls else acquired_on,
                first_seen_before=None if urls else end.astimezone(timezone.utc).isoformat(),
                limit=None,
                exclude_urls=SOURCE_PORTAL_URLS,
                only_urls=urls,
                include_publication_date=True,
                version_first_seen=not urls,
            )
            for row in files:
                if eastern_intake_day(row["first_seen"]) != day:
                    continue
                timing, published_on = (
                    _verified_publication_timing(row, row["publication_date"])
                    if row.get("date_evidence")
                    else publication_timing(row)
                )
                if published_on and published_on > acquired_on[: len(published_on)]:
                    timing, published_on = "other", None
                yield row, display_publication_timing(row, timing, published_on), published_on

        automated = keys - {"arxiv"}
        groups = _source_intake_updates(storage, automated, rows=daily_rows()) if automated else {}
        if arxiv_urls:
            groups.update(
                _source_intake_updates(storage, {"arxiv"}, rows=daily_rows(urls=arxiv_urls))
            )
            keys.add("arxiv")
        baselines = dict(
            storage._conn.execute(
                "SELECT portal_key, min(observed_on) FROM source_portal_catalog_runs "
                "WHERE portal_key = ANY(?) AND detail_json->>'baseline' = 'first' "
                "GROUP BY portal_key",
                (sorted(keys),),
            ).fetchall()
        )
    finally:
        storage.close()
    intake = {}
    for key in keys:
        summary = next(iter(groups.get(key, [])), None)
        entries = summary["files"] if summary else []
        baseline = str(baselines.get(key) or "")
        for entry in entries:
            published = entry["published_on"]
            entry["since_baseline"] = bool(
                baseline and published and published > baseline[: len(published)]
            )
        intake[key] = entries
    return {"intake": intake}


def list_source_portals(
    *, db_path: str, include_collection_activity: bool = True
) -> dict[str, list[dict[str, Any]]]:
    storage = Storage(db_path)
    try:
        card_rows = storage._conn.execute(
            "SELECT portal_key, official_url, title_zh, title_en, institution_zh, institution_en, "
            "overview_zh, overview_en, sort_order FROM source_portal_cards ORDER BY sort_order, portal_key"
        ).fetchall()
        # Historical cards and their updates remain in storage after retirement.
        card_rows = [row for row in card_rows if row[0] not in RETIRED_PORTAL_KEYS]
        update_rows = storage._conn.execute(
            "SELECT portal_key, acquired_on, description_zh, description_en, ai_discovery_json "
            "FROM source_portal_updates ORDER BY portal_key, acquired_on DESC"
        ).fetchall()
        arxiv_days = (
            _arxiv_intake_days(storage)
            if not card_rows or any(row[0] == "arxiv" for row in card_rows)
            else []
        )
        if include_collection_activity:
            catalog_rows = storage._conn.execute(
                "SELECT portal_key, detail_json FROM source_portal_catalog_runs "
                "ORDER BY observed_on DESC, projected_at DESC, run_id"
            ).fetchall()
            portal_keys = {str(row[0]) for row in card_rows} or {
                portal.portal_key for portal in SOURCE_PORTALS
            }
            intake_updates = _source_intake_updates(storage, portal_keys)
    finally:
        storage.close()
    cards = [
        {
            "portal_key": str(row[0]),
            "url": str(row[1]),
            "title_zh": str(row[2]),
            "title_en": str(row[3]),
            "institution_zh": str(row[4]),
            "institution_en": str(row[5]),
            "overview_zh": str(row[6]),
            "overview_en": str(row[7]),
            "sort_order": int(row[8]),
            "updates": [],
        }
        for row in card_rows
    ]
    if not cards:
        cards = [{**card, "updates": []} for card in source_portal_cards()]
    for card in cards:
        if card["portal_key"] == "soa-artificial-intelligence":
            card["entry_links"] = list(SOA_AI_ENTRY_LINKS)
        elif card["portal_key"] == "sia-fac":
            card["entry_links"] = list(SIA_FAC_ENTRY_LINKS)
    by_key = {card["portal_key"]: card for card in cards}
    for row in update_rows:
        card = by_key.get(str(row[0]))
        if card is None:
            continue
        acquired_on = row[1].isoformat() if hasattr(row[1], "isoformat") else str(row[1])
        card["updates"].append(
            {
                "acquired_on": acquired_on,
                "description_zh": str(row[2]),
                "description_en": str(row[3]),
                **({"ai_discovery": row[4]} if row[4] is not None else {}),
            }
        )
    if "arxiv" in by_key:
        by_key["arxiv"]["updates"] = [
            {
                "acquired_on": day.isoformat(),
                "description_zh": f"按人工提供的链接收录了 {count} 篇论文。",
                "description_en": f"Collected {count} {'paper' if count == 1 else 'papers'} from manually supplied links.",
                "manual_intake": True,
            }
            for day, count in arxiv_days
        ]
    response = {"portals": cards}
    if include_collection_activity:
        for card in cards:
            card["intake_updates"] = intake_updates.get(card["portal_key"], [])
        for portal_key, run in catalog_rows:
            if str(portal_key) in by_key:
                by_key[str(portal_key)].setdefault("catalog_runs", []).append(run)
        response["other_intake_updates"] = intake_updates.get(None, [])
    return response


def get_file_detail(
    *,
    db_path: str,
    url: str = "",
    file_id: int | None = None,
    include_sensitive: bool = False,
    allow_material_markdown: bool = True,
    compact: bool = False,
) -> dict[str, Any] | None:
    storage = Storage(db_path)
    try:
        if file_id is not None:
            row = storage._conn.execute(
                "SELECT url, deleted_at FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            file_data = (
                storage.get_file_with_catalog(
                    str(row[0]), include_markdown=allow_material_markdown and not compact
                )
                if row and row[0] and not row[1]
                else None
            )
        else:
            file_data = storage.get_file_with_catalog(
                url, include_markdown=allow_material_markdown and not compact
            )
        if file_data and file_data.get("deleted_at"):
            return None
        if file_data:
            from ai_actuarial.api.services.files_write import has_local_original
            from ai_actuarial.publication_date_site import (
                public_date_decision,
                publication_references,
                site_file_date_projection,
            )
            from ai_actuarial.report_material_site import site_material_links

            file_data["has_local_original"] = has_local_original(file_data)
            has_dates = storage._conn.table_exists("original_date_events")
            dates = site_file_date_projection(storage, file_data) if has_dates else None
            if dates:
                file_data["date_evidence"] = (
                    dates
                    if include_sensitive
                    else {key: public_date_decision(value) for key, value in dates.items()}
                )
                file_data["publication_date"] = file_data["published_time"] = dates[
                    "publication"
                ].get("value")
            else:
                file_data["publication_date"] = reviewed_catalog_publication_date(file_data)
            if has_dates and file_data["has_local_original"] and not file_data["publication_date"]:
                key = (file_data["url"], file_data["sha256"])
                file_data["publication_reference"] = publication_references(storage, {key[0]}).get(
                    key
                )
            links = site_material_links(
                storage, file_data, allow_material_markdown=allow_material_markdown
            )
            if links:
                file_data["material_links"] = links
    finally:
        storage.close()
    if not file_data:
        return None
    if not allow_material_markdown:
        file_data = public_metadata(file_data)
    if include_sensitive:
        return file_data
    return {
        **{field: file_data.get(field) for field in PUBLIC_FILE_DETAIL_FIELDS},
        **({"date_evidence": file_data["date_evidence"]} if "date_evidence" in file_data else {}),
        **(
            {"material_links": file_data["material_links"]} if "material_links" in file_data else {}
        ),
    }


def get_file_markdown(*, db_path: str, url: str) -> dict[str, Any] | None:
    storage = Storage(db_path)
    try:
        record = storage.get_file_by_url(url)
        if not record or record.get("deleted_at") or not record.get("local_path"):
            return None
        markdown_data = storage.get_file_markdown(url)
    finally:
        storage.close()

    if markdown_data and markdown_data.get("markdown_content"):
        return {
            "success": True,
            "markdown": markdown_data,
        }

    return {
        "success": True,
        "markdown": None,
    }


def list_files(
    *,
    db_path: str,
    query: FileListQuery,
    include_sensitive: bool = False,
    allow_material_markdown: bool = True,
) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        files, total = storage.query_files_with_catalog(
            limit=query.limit,
            offset=query.offset,
            order_by=query.order_by,
            order_dir=query.order_dir,
            query=query.query,
            source=query.source,
            category=query.category,
            include_deleted=query.include_deleted,
            first_seen_from=query.first_seen_from,
            first_seen_before=query.first_seen_before,
            snapshot_id=query.snapshot_id,
            exclude_urls=SOURCE_PORTAL_URLS,
            material_view=query.view == "materials",
            allow_material_markdown=allow_material_markdown,
        )
    finally:
        storage.close()

    from ai_actuarial.publication_date_site import public_date_decision

    projected = project_database_files(files, include_sensitive=include_sensitive)
    for row, original in zip(projected, files):
        for field in (
            "material_key",
            "material_first_seen",
            "publication_date",
            "publication_reference",
        ):
            if field in original:
                row[field] = original[field]
        if dates := original.get("date_evidence"):
            row["date_evidence"] = (
                dates
                if include_sensitive
                else {key: public_date_decision(value) for key, value in dates.items()}
            )
    return {
        "files": projected if allow_material_markdown else public_metadata(projected),
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
    }
