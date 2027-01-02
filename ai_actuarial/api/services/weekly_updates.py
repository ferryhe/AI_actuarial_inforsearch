from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import batched
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo

from ai_actuarial.publication_dates import (
    NEW_PUBLICATION_MAX_AGE_DAYS,
    reviewed_catalog_publication_date,
)
from ai_actuarial.shared_runtime import coerce_bool, parse_int_clamped
from ai_actuarial.storage import Storage

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)
_EASTERN_TIME = ZoneInfo("America/New_York")
WEEKLY_UPDATE_FILE_FIELDS: tuple[str, ...] = (
    "url",
    "title",
    "original_filename",
    "first_seen",
    "summary",
    "category",
    "keywords",
)


class WeeklySnapshotValidationError(ValueError):
    pass


class WeeklySnapshotNotFoundError(KeyError):
    pass


@dataclass(frozen=True, slots=True)
class WeeklySnapshotPeriod:
    period_start: str
    period_end: str
    relative_period: str | None


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def current_utc_iso_week_period(now: datetime | None = None) -> tuple[str, str]:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    start = (current - timedelta(days=current.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    end = start + timedelta(days=7)
    return start.isoformat(), end.isoformat()


def previous_utc_iso_week_period(now: datetime | None = None) -> tuple[str, str]:
    current_start, _current_end = current_utc_iso_week_period(now)
    end = datetime.fromisoformat(current_start)
    start = end - timedelta(days=7)
    return start.isoformat(), end.isoformat()


def _parse_rfc3339(value: str, *, field: str) -> datetime:
    text = str(value or "").strip()
    if not _RFC3339_RE.fullmatch(text):
        raise WeeklySnapshotValidationError(f"{field} must be a timezone-aware RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(
            text.replace("t", "T").replace("z", "+00:00").replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise WeeklySnapshotValidationError(
            f"{field} must be a timezone-aware RFC3339 timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WeeklySnapshotValidationError(f"{field} must be a timezone-aware RFC3339 timestamp")
    return parsed.astimezone(timezone.utc)


def validate_weekly_snapshot_period(
    *,
    period_start: str | None = None,
    period_end: str | None = None,
    relative_period: str | None = None,
    now: datetime | None = None,
) -> WeeklySnapshotPeriod:
    start_text = str(period_start or "").strip()
    end_text = str(period_end or "").strip()
    relative_text = str(relative_period or "").strip()
    has_explicit = bool(start_text or end_text)
    if relative_text and has_explicit:
        raise WeeklySnapshotValidationError(
            "Choose relative_period or period_start/period_end, not both"
        )
    if relative_text:
        if relative_text != "previous_week":
            raise WeeklySnapshotValidationError("relative_period must be exactly 'previous_week'")
        start, end = previous_utc_iso_week_period(now)
        return WeeklySnapshotPeriod(start, end, "previous_week")
    if not start_text and not end_text:
        raise WeeklySnapshotValidationError(
            "Provide relative_period='previous_week' or both period_start and period_end"
        )
    if not start_text or not end_text:
        raise WeeklySnapshotValidationError("period_start and period_end must be provided together")
    start = _parse_rfc3339(start_text, field="period_start")
    end = _parse_rfc3339(end_text, field="period_end")
    if start >= end:
        raise WeeklySnapshotValidationError("period_start must be before period_end")
    return WeeklySnapshotPeriod(_utc_iso(start), _utc_iso(end), None)


def parse_weekly_update_list_query(raw_query: Mapping[str, str | None]) -> dict[str, int]:
    return {
        "limit": parse_int_clamped(
            raw_query.get("limit", 20),
            default=20,
            min_value=1,
            max_value=100,
        ),
        "offset": parse_int_clamped(
            raw_query.get("offset", 0),
            default=0,
            min_value=0,
            max_value=1_000_000,
        ),
    }


def parse_weekly_update_files_query(raw_query: Mapping[str, str | None]) -> dict[str, int]:
    return {
        "limit": parse_int_clamped(
            raw_query.get("limit", 100),
            default=100,
            min_value=1,
            max_value=500,
        ),
        "offset": parse_int_clamped(
            raw_query.get("offset", 0),
            default=0,
            min_value=0,
            max_value=1_000_000,
        ),
    }


def _project_weekly_file(row: dict[str, Any]) -> dict[str, Any]:
    return {field: row.get(field) for field in WEEKLY_UPDATE_FILE_FIELDS}


def eastern_intake_day(first_seen: str | None) -> date | None:
    value = first_seen or ""
    try:
        if len(value) <= 10:
            return date.fromisoformat(value)
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(_EASTERN_TIME).date()


def publication_timing(row: Mapping[str, Any], reviewed: Any = None) -> tuple[str, str | None]:
    """Compare the verified publication date with the Eastern intake day."""
    value = reviewed_catalog_publication_date(row, reviewed)
    return _verified_publication_timing(row, value)


def _verified_publication_timing(row, value):
    if not value:
        return "other", None
    acquired_on = eastern_intake_day(row.get("first_seen"))
    if acquired_on is None:
        return "other", None
    suffix = {4: "-01-01", 7: "-01", 10: ""}[len(value)]
    try:
        day = date.fromisoformat(value + suffix)
    except ValueError:
        return "other", None
    if day.isoformat() != value + suffix:
        return "other", None
    cutoff = acquired_on - timedelta(days=NEW_PUBLICATION_MAX_AGE_DAYS)
    if value < cutoff.isoformat()[: len(value)]:
        return "backfill", value
    if not suffix and day <= acquired_on and re.fullmatch(r"https?://[^\s]+", row["url"]):
        return "new", value
    return "other", value


def display_publication_timing(row, timing, published_time):
    reference = row.get("publication_reference")
    if published_time is None and reference:
        candidate, _ = _verified_publication_timing(row, reference["value"])
        if candidate == "new":
            return "new"
    return timing


_FROZEN_MEMBER_DATES = "weekly_original_dates_v1"


def preserve_legacy_weekly_dates(storage, url):
    """Keep the old public date decision before a normal write supersedes its input."""
    legacy = storage._conn.execute(
        "SELECT m.snapshot_id, m.first_seen, s.metadata_json FROM weekly_snapshot_members m "
        "JOIN weekly_snapshots s ON s.id = m.snapshot_id "
        "WHERE m.file_url = ? AND s.status IN ('published', 'superseded') "
        "AND jsonb_typeof(NULLIF(s.metadata_json, '')::jsonb -> ?) IS DISTINCT FROM 'object' "
        "AND NOT EXISTS (SELECT 1 FROM weekly_legacy_member_dates d "
        "WHERE (d.snapshot_id, d.file_url) = (m.snapshot_id, m.file_url))",
        (url, _FROZEN_MEMBER_DATES),
    ).fetchall()
    if not legacy:
        return
    current = storage.get_file_with_catalog(url)
    if not current:
        return
    for snapshot_id, first_seen, metadata in legacy:
        reviewed = storage._decode_bilingual_metadata(metadata).get(
            "weekly_publication_date_evidence"
        )
        reviewed_date = reviewed.get(url) if isinstance(reviewed, dict) else None
        timing, value = (
            ("other", None)
            if current.get("deleted_at")
            else publication_timing({**current, "first_seen": first_seen}, reviewed_date)
        )
        storage._conn.execute(
            "INSERT INTO weekly_legacy_member_dates (snapshot_id, file_url, timing, published_time, source_sha256) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (snapshot_id, file_url) DO NOTHING",
            (snapshot_id, url, timing, value, current["sha256"]),
        )


def _weekly_member_date(storage, row, expected=None, *, snapshot=None, frozen_dates=None):
    from ai_actuarial.publication_date_site import weekly_member_date

    identity, date, first_seen = weekly_member_date(
        storage,
        row,
        expected,
        snapshot=snapshot,
        frozen_dates=frozen_dates,
    )
    timing, value = "other", None
    if date["status"] == "verified":
        timing, value = _verified_publication_timing(
            {**row, "first_seen": first_seen}, date["value"]
        )
    if value and timing == "other":
        cutoff = eastern_intake_day(first_seen)
        if cutoff and len(value) == 10 and value > cutoff.isoformat():
            date = {
                "evidence": date["evidence"],
                "status": "pending",
                "reason": "publication_after_site_intake",
            }
            value = None
    return {
        "first_seen": first_seen,
        "snapshot_first_seen": row["first_seen"],
        "version": identity,
        "timing": timing,
        "published_time": value,
        "date_evidence": date,
    }


def weekly_intake(
    storage: Storage,
    snapshot: Mapping[str, Any],
    *,
    use_versioned_dates=True,
    offset: int = 0,
    limit: int | None = None,
) -> Iterator[tuple[dict[str, Any], str, str | None]]:
    metadata = snapshot.get("metadata") or {}
    frozen = metadata.get(_FROZEN_MEMBER_DATES) if use_versioned_dates else None
    reviewed_dates = metadata.get("weekly_publication_date_evidence")
    if not isinstance(reviewed_dates, dict):
        reviewed_dates = {}
    prior = {}
    if use_versioned_dates and not isinstance(frozen, dict):
        read_legacy_dates = getattr(storage, "get_legacy_weekly_dates", None)
        if read_legacy_dates is not None:
            prior = read_legacy_dates(snapshot["id"])
    end = snapshot["file_count"]
    if limit is not None:
        end = min(end, offset + limit)
    while offset < end:
        rows, _ = storage.list_weekly_snapshot_files(
            snapshot_id=snapshot["id"],
            limit=min(500, end - offset),
            offset=offset,
            include_publication=True,
        )
        if not rows:
            break
        offset += len(rows)
        for row in rows:
            if isinstance(frozen, dict):
                member = frozen.get(row["url"])
                if (
                    isinstance(member, dict)
                    and member.get("snapshot_first_seen") == row["first_seen"]
                ):
                    yield row, member["timing"], member["published_time"]
                else:
                    yield row, "other", None
            elif row["url"] in prior:
                yield row, *prior[row["url"]]
            elif not row["file_available"]:
                yield row, "other", None
            else:
                timing, published_time = publication_timing(row, reviewed_dates.get(row["url"]))
                yield row, timing, published_time


def shadow_weekly_dates(storage, snapshot_id, *, bindings=None):
    """Compare the prior weekly view and a version-bound replay without updating either."""
    from ai_actuarial.report_material_site import _digest, _positive
    from ai_actuarial.report_materials import _url

    expected = {}
    if bindings is not None:
        if not isinstance(bindings, list):
            raise ValueError("weekly bindings must be a JSON array")
        for item in bindings:
            if not (
                isinstance(item, dict)
                and set(item) - {"snapshot_first_seen"} == {"url", "version_id", "sha256"}
                and isinstance(item["url"], str)
                and _url(item["url"])
                and _positive(item["version_id"])
                and _digest(item["sha256"])
                and (
                    "snapshot_first_seen" not in item
                    or isinstance(item["snapshot_first_seen"], str)
                )
                and item["url"] not in expected
            ):
                raise ValueError(
                    "weekly bindings require one exact version, URL and SHA-256 per original"
                )
            expected[item["url"]] = item
    snapshot = storage.get_weekly_snapshot(snapshot_id=snapshot_id)
    if snapshot is None:
        raise ValueError("weekly snapshot not found")
    before = {"new": 0, "backfill": 0, "other": 0}
    after = before.copy()
    members = []
    frozen = (snapshot.get("metadata") or {}).get(_FROZEN_MEMBER_DATES)
    for row, old_timing, previous in weekly_intake(storage, snapshot):
        url = row["url"]
        binding = expected.pop(url, None)
        if binding and binding.get("snapshot_first_seen", row["first_seen"]) != row["first_seen"]:
            raise ValueError("weekly membership receipt has a different snapshot first-seen time")
        member = _weekly_member_date(storage, row, binding, snapshot=snapshot, frozen_dates=frozen)
        before[old_timing] += 1
        after[member["timing"]] += 1
        members.append(
            {"url": url, "before": {"timing": old_timing, "published_time": previous}, **member}
        )
    if expected:
        raise ValueError("weekly bindings contain a URL outside the snapshot")
    return {
        "schema_version": 1,
        "mode": "shadow",
        "snapshot_id": snapshot_id,
        "file_count": snapshot["file_count"],
        "before": before,
        "after": after,
        "members": members,
    }


def weekly_publications(
    storage: Storage, snapshot: Mapping[str, Any], *, display=False
) -> tuple[list[dict[str, Any]], int]:
    """Return recently published intake and the count of historical backfills."""
    published = []
    backfill_count = 0
    rows = (
        _weekly_display_intake(storage, snapshot) if display else weekly_intake(storage, snapshot)
    )
    for row, timing, published_time in rows:
        if timing == "new":
            row.pop("source_site")
            row.pop("source_page_url")
            row.pop("file_available")
            published.append({**row, "published_time": published_time})
        elif timing == "backfill":
            backfill_count += 1
    published.sort(
        key=lambda row: (
            -date.fromisoformat(
                row["published_time"] or row["publication_reference"]["value"]
            ).toordinal(),
            row["url"],
        )
    )
    return published, backfill_count


def _weekly_display_intake(storage, snapshot, **query):
    from ai_actuarial.publication_date_site import (
        _frozen_weekly_matches,
        publication_references,
        weekly_member_date,
    )

    rows = weekly_intake(storage, snapshot, **query)
    if not storage._conn.table_exists("original_date_events"):
        yield from rows
        return
    frozen = (snapshot.get("metadata") or {}).get(_FROZEN_MEMBER_DATES)
    for members in batched(rows, 500):
        references = publication_references(
            storage, {row["url"] for row, _, value in members if not value}
        )
        by_url = {}
        for (url, sha256), reference in references.items():
            by_url.setdefault(url, []).append((reference["version_id"], sha256))
        for row, timing, published_time in members:
            url = row["url"]
            if published_time is None and url in by_url:
                if isinstance(frozen, dict):
                    member = frozen.get(url) or {}
                    matches = _frozen_weekly_matches(frozen, url, by_url[url])
                    digest = (
                        matches[0][1]
                        if len(matches) == 1
                        and member.get("snapshot_first_seen") == row["first_seen"]
                        else None
                    )
                else:
                    identity, _, _ = weekly_member_date(storage, row, snapshot=snapshot)
                    digest = identity["sha256"] if identity else None
                if reference := references.get((url, digest)):
                    row["publication_reference"] = reference
                    timing = display_publication_timing(row, timing, published_time)
            yield row, timing, published_time


def _format_summary_markdown(
    *,
    period_start: str,
    period_end: str,
    file_count: int,
    files: list[dict[str, Any]],
) -> str:
    lines = [
        f"# Weekly Updates ({period_start} to {period_end})",
        "",
        f"New files: {file_count}",
    ]
    if not files:
        return "\n".join(lines) + "\n"

    lines.extend(["", "## New Files"])
    for file_row in files:
        title = str(
            file_row.get("title")
            or file_row.get("original_filename")
            or file_row.get("url")
            or "Untitled"
        )
        url = str(file_row.get("url") or "")
        first_seen = str(file_row.get("first_seen") or "")
        lines.append(f"- [{title}]({url}) — first seen {first_seen}")
    return "\n".join(lines) + "\n"


def generate_weekly_update_summary(
    *,
    db_path: str,
    storage: Storage | None = None,
    period_start: str | None = None,
    period_end: str | None = None,
    relative_period: str | None = None,
    max_files: int = 500,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    period = validate_weekly_snapshot_period(
        period_start=period_start,
        period_end=period_end,
        relative_period=relative_period,
        now=now,
    )
    preview_limit = parse_int_clamped(
        max_files,
        default=500,
        min_value=1,
        max_value=500,
    )
    force_rebuild = coerce_bool(force, default=False)
    request_started_at = _utc_now()
    active_storage = storage or Storage(db_path)
    try:
        with active_storage.transaction(immediate=True):
            existing = active_storage.get_published_weekly_snapshot_for_period(
                period_start=period.period_start,
                period_end=period.period_end,
                include_detail=True,
            )
            if existing is not None and not force_rebuild:
                stored = existing
            else:
                file_count = active_storage.count_files_first_seen_between(
                    period_start=period.period_start,
                    period_end=period.period_end,
                )
                members = active_storage.list_file_identities_first_seen_between(
                    period_start=period.period_start,
                    period_end=period.period_end,
                )
                source_preview = [
                    _project_weekly_file(row)
                    for row in active_storage.list_files_first_seen_between(
                        period_start=period.period_start,
                        period_end=period.period_end,
                        limit=preview_limit,
                    )
                ]
                summary = {
                    "period_start": period.period_start,
                    "period_end": period.period_end,
                    "file_count": file_count,
                    "summary_markdown": _format_summary_markdown(
                        period_start=period.period_start,
                        period_end=period.period_end,
                        file_count=file_count,
                        files=source_preview,
                    ),
                    "metadata": {
                        "logic": "files.first_seen >= period_start AND files.first_seen < period_end",
                        "content_change_detection": False,
                        "relative_period": period.relative_period,
                    },
                }
                if active_storage._conn.table_exists("original_date_events"):
                    from ai_actuarial.publication_date_site import (
                        public_date_decision,
                        public_version,
                        weekly_original_fingerprint,
                    )

                    frozen_dates = {}
                    for row in members:
                        member = _weekly_member_date(active_storage, row)
                        fingerprint = weekly_original_fingerprint(row.get("sha256"))
                        if fingerprint:
                            member["original_fingerprint"] = fingerprint
                        member["version"] = public_version(member["version"])
                        member["date_evidence"] = public_date_decision(member["date_evidence"])
                        frozen_dates[row["url"]] = member
                    summary["metadata"][_FROZEN_MEMBER_DATES] = frozen_dates
                stored = active_storage.publish_weekly_snapshot(
                    summary,
                    members=members,
                    force=force_rebuild,
                    request_started_at=request_started_at,
                )
            preview, total = active_storage.list_weekly_snapshot_files(
                snapshot_id=str(stored["id"]),
                limit=preview_limit,
                offset=0,
            )
    finally:
        if storage is None:
            active_storage.close()
    return {
        **stored,
        "files": preview,
        "included_count": len(preview),
        "truncated": total > len(preview),
    }


def list_weekly_update_summaries(
    *,
    db_path: str,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    query = parse_weekly_update_list_query({"limit": str(limit), "offset": str(offset)})
    storage = Storage(db_path)
    try:
        summaries, total = storage.list_weekly_snapshots(**query)
    finally:
        storage.close()
    return {"summaries": summaries, "total": total, **query}


def get_latest_weekly_update_summary(*, db_path: str) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        summary = storage.get_latest_weekly_snapshot(now=_utc_now())
    finally:
        storage.close()
    return {"summary": summary}


def get_weekly_update_summary_detail(
    *,
    db_path: str,
    snapshot_id: str,
) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        summary = storage.get_weekly_snapshot(
            snapshot_id=str(snapshot_id or "").strip(),
            include_detail=True,
        )
    finally:
        storage.close()
    if summary is None:
        raise WeeklySnapshotNotFoundError(snapshot_id)
    return {"summary": summary}


def get_weekly_update_summary_files(
    *,
    db_path: str,
    snapshot_id: str,
    limit: int = 100,
    offset: int = 0,
    published_only: bool = False,
    classified: bool = False,
) -> dict[str, Any]:
    query = parse_weekly_update_files_query({"limit": str(limit), "offset": str(offset)})
    storage = Storage(db_path)
    counts = {}
    try:
        if published_only:
            snapshot = storage.get_weekly_snapshot(snapshot_id=snapshot_id)
            if snapshot is None:
                raise WeeklySnapshotNotFoundError(snapshot_id)
            published, backfill_count = weekly_publications(storage, snapshot, display=True)
            total = len(published)
            files = published[query["offset"] : query["offset"] + query["limit"]]
            material = (snapshot.get("metadata") or {}).get("collection_material_intake_v1") or {}
            bindings = dict(material.get("member_material_ids") or {})
            for entry in material.get("materials") or []:
                for url in entry["member_urls"]:
                    bindings.setdefault(url, entry["material_id"])
            counts = {
                "published_only": True,
                "backfill_count": backfill_count,
                "material_publication_count": len(
                    {bindings.get(row["url"], row["url"]) for row in published}
                ),
            }
        elif classified:
            snapshot = storage.get_weekly_snapshot(snapshot_id=snapshot_id)
            if snapshot is None:
                raise WeeklySnapshotNotFoundError(snapshot_id)
            total = snapshot["file_count"]
            files = [
                {
                    **row,
                    "published_time": published_time,
                    "intake_timing": timing,
                    "file_available": row["file_available"],
                }
                for row, timing, published_time in _weekly_display_intake(
                    storage, snapshot, **query
                )
            ]
        else:
            try:
                files, total = storage.list_weekly_snapshot_files(
                    snapshot_id=str(snapshot_id or "").strip(),
                    **query,
                )
            except KeyError as exc:
                raise WeeklySnapshotNotFoundError(snapshot_id) from exc
    finally:
        storage.close()
    included_count = len(files)
    return {
        "snapshot_id": snapshot_id,
        "files": files,
        "total": total,
        **query,
        "included_count": included_count,
        "truncated": query["offset"] + included_count < total,
        **counts,
    }
