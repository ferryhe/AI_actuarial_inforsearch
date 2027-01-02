"""Offline importer and read-only CLI for the source-attributed content hub."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import sqlite3
import stat
import tempfile
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json

from .postgres import DatabaseConfig
from .source_portal_daily import (
    daily_summary,
    pack_daily_evidence,
    read_daily_evidence,
    validate_ai_discovery,
    validate_daily_evidence,
    validate_daily_run,
)
from .source_registry import (
    PENDING_KEY,
    normalize_aict_institution_payload,
    normalize_aict_institution_text,
    registry_deployed_targets,
    registry_identity,
    resolve_source,
    source_fields,
    source_override_key,
)
from .sqlite_schema import (
    _OPTIONAL_TABLE_ALLOWED_COLUMNS,
    CURRENT_SQLITE_SCHEMA_VERSION,
    _analyze_connection,
    _current_storage_signature,
)

MANIFEST_FORMAT = "ai_actuarial.content_hub.artifact_manifest"
HUB_SCHEMA = "content_hub"
HUB_SCHEMA_VERSION = 10
_MIGRATION_DIR = Path(__file__).with_name("content_hub_migrations")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SCHEMA_RE = re.compile(r"^(?:content_hub|test_[A-Za-z0-9_]{1,58})$")
_CONTENT_FIELDS = (
    "title",
    "keywords",
    "keywords_json",
    "category",
    "summary",
    "markdown_content",
)
_LANGUAGE_FIELDS = frozenset({"summary", "markdown_content"})
APPROVED_CATEGORY_KEYS = frozenset(
    {
        "AI",
        "Data & Analytics",
        "Education / Events",
        "Exam",
        "Health",
        "Investment / ALM",
        "Life",
        "LTC / DI / CI",
        "Operations / Automation",
        "Other",
        "P&C",
        "Pricing",
        "Regulation & Standards",
        "Reserving",
        "Risk & Capital",
        "Underwriting & Claims",
        "Pension & Retirement",
        "Reinsurance",
        "Climate & ESG",
        "Mortality & Longevity",
        "Accounting & Financial Reporting",
        "Professional Practice & Ethics",
        "Product Development & Profitability",
        "Cyber Risk & Insurance",
        "Fintech & InsurTech",
    }
)
DATE_FIELDS = {
    "publication_date": "publication",
    "revision_date": "revision",
    "document_version_date": "document_version",
}


class ContentHubError(RuntimeError):
    """A source snapshot or hub contract cannot be safely applied."""


@dataclass(frozen=True)
class ValidatedManifest:
    source_name: str
    snapshot_sha256: str
    snapshot_bytes: int
    table_counts: dict[str, int]
    manifest_sha256: str
    files: list[dict[str, Any]]
    indexes: list[dict[str, Any]]
    staging_database_name: str | None
    staging_snapshot_sha256: str | None


def _database_url(database_url: DatabaseConfig | str | None = None) -> str:
    if isinstance(database_url, DatabaseConfig):
        return database_url._url
    if database_url:
        return DatabaseConfig(str(database_url))._url
    value = os.getenv("CONTENT_HUB_DATABASE_URL", "").strip()
    if not value:
        raise ContentHubError(
            "CONTENT_HUB_DATABASE_URL must name the dedicated content hub database"
        )
    return DatabaseConfig(value)._url


def _validate_schema(schema: str) -> str:
    if not _SCHEMA_RE.fullmatch(schema):
        raise ContentHubError("Hub schema must be content_hub or an owned test_* schema")
    return schema


def _migrations() -> list[tuple[int, str, bytes]]:
    items = []
    for path in _MIGRATION_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"):
        version = int(path.name.split("_", 1)[0])
        items.append((version, path.name, path.read_bytes()))
    items.sort()
    if [item[0] for item in items] != list(range(1, len(items) + 1)):
        raise RuntimeError("Content hub migrations must be numbered without gaps")
    return items


def _migration_checksum(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _connect(database_url: DatabaseConfig | str | None) -> psycopg2.extensions.connection:
    try:
        return psycopg2.connect(_database_url(database_url))
    except (psycopg2.Error, ValueError) as exc:
        raise ContentHubError("Could not connect to the configured content hub database") from exc


def _set_search_path(cursor: Any, schema: str) -> None:
    cursor.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(schema)))


def _namespace_exists(cursor: Any, schema: str) -> bool:
    cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)", (schema,))
    return bool(cursor.fetchone()[0])


def _applied_migrations(cursor: Any, schema: str) -> dict[int, tuple[str, str]]:
    if not _namespace_exists(cursor, schema):
        return {}
    _set_search_path(cursor, schema)
    cursor.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
    if not cursor.fetchone()[0]:
        return {}
    cursor.execute("SELECT version, filename, checksum FROM schema_migrations ORDER BY version")
    return {int(row[0]): (str(row[1]), str(row[2])) for row in cursor.fetchall()}


def content_hub_schema_plan(
    database_url: DatabaseConfig | str | None = None, *, schema: str = HUB_SCHEMA
) -> dict[str, Any]:
    schema = _validate_schema(schema)
    migrations = _migrations()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            applied = _applied_migrations(cursor, schema)
            for version, (filename, checksum) in applied.items():
                expected = next((item for item in migrations if item[0] == version), None)
                if expected is None or (filename, checksum) != (
                    expected[1],
                    _migration_checksum(expected[2]),
                ):
                    raise ContentHubError(
                        "An applied content hub migration does not match this release"
                    )
            current = max(applied, default=0)
            pending = [
                {"version": version, "file": filename}
                for version, filename, _ in migrations
                if version not in applied
            ]
            return {
                "schema": schema,
                "current_version": current,
                "target_version": len(migrations),
                "pending": pending,
            }
    finally:
        connection.close()


def apply_content_hub_schema(
    database_url: DatabaseConfig | str | None = None, *, schema: str = HUB_SCHEMA
) -> dict[str, Any]:
    schema = _validate_schema(schema)
    migrations = _migrations()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:migrations:{schema}",),
            )
            cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            _set_search_path(cursor, schema)
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, filename TEXT NOT NULL, checksum CHAR(64) NOT NULL, "
                "applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            cursor.execute(
                "SELECT version, filename, checksum FROM schema_migrations ORDER BY version"
            )
            applied = {int(row[0]): (str(row[1]), str(row[2])) for row in cursor.fetchall()}
            for version, (filename, checksum) in applied.items():
                expected = next((item for item in migrations if item[0] == version), None)
                if expected is None or (filename, checksum) != (
                    expected[1],
                    _migration_checksum(expected[2]),
                ):
                    raise ContentHubError(
                        "An applied content hub migration does not match this release"
                    )
            for version, filename, content in migrations:
                if version in applied:
                    continue
                if version == 3:
                    _validate_existing_live_contract(cursor, schema)
                cursor.execute(content.decode("utf-8"))
                cursor.execute(
                    "INSERT INTO schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)",
                    (version, filename, _migration_checksum(content)),
                )
            current = max(len(migrations), 0)
        connection.commit()
        return {"schema": schema, "version": current, "applied": True}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _portal_description(
    previous: dict[str, str] | None,
    current: dict[str, str],
    *,
    intro_zh: str,
    intro_en: str,
    multi_labels: bool = False,
) -> tuple[str, str]:
    if multi_labels:

        def expand(entries: dict[str, str]) -> dict[tuple[str, str], str]:
            expanded = {}
            for url, value in entries.items():
                try:
                    labels = json.loads(value)
                except (TypeError, ValueError):
                    labels = value
                for label in labels if isinstance(labels, list) else [value]:
                    expanded[(url, label)] = label
            return expanded

        previous = expand(previous) if previous is not None else None
        current = expand(current)

    def title_example(title: str) -> str:
        title = " ".join(title.split())
        return title if len(title) <= 120 else title[:119].rstrip() + "…"

    if previous is None:
        initial_titles = [title_example(title) for _url, title in sorted(current.items())[:1]]
        zh_titles = "、".join(f"「{title}」" for title in initial_titles)
        en_titles = ", ".join(f"“{title}”" for title in initial_titles)
        extra_zh = "等资料" if len(current) > len(initial_titles) else "资料"
        extra_en = " and other materials" if len(current) > len(initial_titles) else ""
        return (
            f"{intro_zh.rstrip('。！？')}。这里可以找到{zh_titles}{extra_zh}。",
            f"{intro_en.rstrip('.!?')}. You can find {en_titles}{extra_en} here.",
        )

    added = [(url, current[url]) for url in current.keys() - previous.keys()]
    removed = [(url, previous[url]) for url in previous.keys() - current.keys()]
    renamed = [
        (url, previous[url], current[url])
        for url in current.keys() & previous.keys()
        if current[url] != previous[url]
    ]
    if not added and not removed and not renamed:
        return (
            "上次介绍的内容这次都还在，也没有看到新的资料。",
            "Everything listed last time is still here, and no new materials were listed.",
        )

    def titles(values: list[tuple[str, str]]) -> tuple[str, str]:
        selected = [title_example(title) for title in sorted(title for _url, title in values)[:1]]
        more = len(values) > len(selected)
        return (
            "、".join(f"「{title}」" for title in selected) + ("等" if more else ""),
            ", ".join(f"“{title}”" for title in selected) + (" and other entries" if more else ""),
        )

    zh: list[str] = []
    en: list[str] = []
    if added:
        zh_text, en_text = titles(added)
        zh.append(f"这次多了{zh_text}，可以从入口继续阅读")
        en.append(f"The directory now includes {en_text}")
    if renamed:
        selected = [
            (title_example(old), title_example(new))
            for old, new in sorted((old, new) for _url, old, new in renamed)[:1]
        ]
        more = len(renamed) > len(selected)
        zh.append("、".join(f"「{old}」现在以「{new}」的名称列出" for old, new in selected))
        en.append(" ".join(f"“{old}” is now listed as “{new}”" for old, new in selected))
        if more:
            zh[-1] += "等标题"
            en[-1] += " and other titles"
    if removed:
        zh_text, en_text = titles(removed)
        zh.append(f"{zh_text}这次没有列在入口中")
        en.append(f"The directory no longer lists {en_text}")
    return "。".join(zh) + "。", ". ".join(en) + "."


def content_hub_record_source_portal_capture(
    *,
    portal_key: str,
    page_url: str,
    scope_key: str,
    captured_at: datetime | str,
    acquired_on: date | str,
    page_sha256: str,
    entries: list[dict[str, str]],
    complete: bool,
    intro_zh: str,
    intro_en: str,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Append one real directory-page acquisition and describe its comparable changes."""
    schema = _validate_schema(schema)
    if not isinstance(portal_key, str) or not _SOURCE_RE.fullmatch(portal_key):
        raise ContentHubError("Source portal key is malformed")
    parsed_page_url = urlsplit(page_url) if isinstance(page_url, str) else None
    if (
        not isinstance(page_url, str)
        or page_url != page_url.strip()
        or len(page_url) > 2048
        or parsed_page_url is None
        or parsed_page_url.scheme not in {"https", "http"}
        or not parsed_page_url.hostname
        or parsed_page_url.username
        or parsed_page_url.password
        or not isinstance(scope_key, str)
        or not scope_key.strip()
        or len(scope_key) > 256
        or not isinstance(page_sha256, str)
        or not _HASH_RE.fullmatch(page_sha256)
        or not isinstance(complete, bool)
        or not isinstance(intro_zh, str)
        or not intro_zh.strip()
        or len(intro_zh) > 1000
        or not isinstance(intro_en, str)
        or not intro_en.strip()
        or len(intro_en) > 1000
    ):
        raise ContentHubError("Source portal acquisition metadata is malformed")
    if isinstance(captured_at, str):
        try:
            captured_at = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ContentHubError("Source portal acquisition timestamp is malformed") from exc
    if not isinstance(captured_at, datetime) or captured_at.tzinfo is None:
        raise ContentHubError("Source portal acquisition timestamp must include a timezone")
    if isinstance(acquired_on, str):
        try:
            acquired_on = date.fromisoformat(acquired_on)
        except ValueError as exc:
            raise ContentHubError("Source portal acquisition date is malformed") from exc
    if not isinstance(acquired_on, date) or isinstance(acquired_on, datetime):
        raise ContentHubError("Source portal acquisition date is malformed")
    captured_at = captured_at.astimezone(timezone.utc)
    if acquired_on != captured_at.astimezone(ZoneInfo("America/New_York")).date():
        raise ContentHubError("Source portal acquisition date must match America/New_York time")
    if not isinstance(entries, list) or len(entries) > 2000:
        raise ContentHubError("Source portal entry set is outside its bounded contract")
    compare_ai_resources = (
        portal_key == "soa-artificial-intelligence" and scope_key == "ai-resources-v1"
    )
    normalized: dict[str, str] = {}
    resource_labels: dict[str, set[str]] = {}
    for item in entries:
        if not isinstance(item, dict):
            raise ContentHubError("Source portal entries must be objects")
        url, title = item.get("url"), item.get("title")
        if (
            not isinstance(url, str)
            or url != url.strip()
            or len(url) > 2048
            or urlsplit(url).scheme not in {"https", "http"}
            or not urlsplit(url).hostname
            or urlsplit(url).username
            or urlsplit(url).password
            or not isinstance(title, str)
            or not title.strip()
            or len(title) > 500
            or (
                url in normalized
                if not compare_ai_resources
                else title.strip() in resource_labels.get(url, set())
            )
        ):
            raise ContentHubError("Source portal entry is malformed or duplicated")
        if compare_ai_resources:
            resource_labels.setdefault(url, set()).add(title.strip())
        else:
            normalized[url] = title.strip()
    if compare_ai_resources:
        normalized = {
            url: json.dumps(sorted(labels), ensure_ascii=False, separators=(",", ":"))
            for url, labels in resource_labels.items()
        }
    if complete and not normalized:
        raise ContentHubError("A complete source portal capture must include observed entries")

    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:source_portal:{portal_key}",),
            )
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM source_portal_captures WHERE portal_key = %s "
                "AND acquired_on = %s AND capture_kind = 'daily_collection' "
                "AND (NOT %s OR (NULLIF(btrim(description_zh), '') IS NOT NULL "
                "AND NULLIF(btrim(description_en), '') IS NOT NULL)))",
                (portal_key, acquired_on, compare_ai_resources),
            )
            superseded_by_daily = bool(cursor.fetchone()[0])
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM source_portal_captures "
                "WHERE portal_key = %s AND acquired_on = %s AND capture_kind = 'daily_projection')",
                (portal_key, acquired_on),
            )
            projection_present = bool(cursor.fetchone()[0])
            cursor.execute(
                "SELECT capture_id, captured_at, complete, description_zh, description_en, "
                "page_url, page_sha256 "
                "FROM source_portal_captures WHERE portal_key = %s AND scope_key = %s "
                "AND acquired_on = %s AND captured_at = %s",
                (portal_key, scope_key, acquired_on, captured_at),
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    "SELECT entry_url, title FROM source_portal_entries WHERE capture_id = %s",
                    (existing[0],),
                )
                existing_entries = {str(row[0]): str(row[1]) for row in cursor.fetchall()}
                if (
                    str(existing[5]) != page_url
                    or str(existing[6]).strip() != page_sha256
                    or bool(existing[2]) != complete
                    or existing_entries != normalized
                ):
                    raise ContentHubError(
                        "Source portal retry conflicts with its immutable acquisition evidence"
                    )
                result = {
                    "capture_id": int(existing[0]),
                    "captured_at": existing[1].isoformat(),
                    "acquired_on": acquired_on.isoformat(),
                    "complete": bool(existing[2]),
                    "description_zh": existing[3],
                    "description_en": existing[4],
                    "duplicate": True,
                    "superseded_by_daily": superseded_by_daily,
                    "projection_present": projection_present,
                }
                connection.commit()
                return result

            previous: dict[str, str] | None = None
            cursor.execute(
                "SELECT c.capture_id FROM source_portal_captures c "
                "WHERE c.portal_key = %s AND c.scope_key = %s AND c.complete = TRUE "
                "AND c.capture_kind = 'directory' "
                f"AND c.{'captured_at' if compare_ai_resources else 'acquired_on'} < %s "
                "ORDER BY c.acquired_on DESC, c.captured_at DESC, c.capture_id DESC LIMIT 1",
                (portal_key, scope_key, captured_at if compare_ai_resources else acquired_on),
            )
            prior_row = cursor.fetchone()
            if complete and prior_row:
                cursor.execute(
                    "SELECT entry_url, title FROM source_portal_entries WHERE capture_id = %s",
                    (prior_row[0],),
                )
                previous = {str(row[0]): str(row[1]) for row in cursor.fetchall()}
            description_zh = description_en = None
            if (
                complete
                and normalized
                and not (compare_ai_resources and (previous is None or previous == normalized))
            ):
                description_zh, description_en = _portal_description(
                    previous,
                    normalized,
                    intro_zh=intro_zh.strip(),
                    intro_en=intro_en.strip(),
                    multi_labels=compare_ai_resources,
                )
            cursor.execute(
                "INSERT INTO source_portal_captures "
                "(portal_key, page_url, scope_key, captured_at, acquired_on, page_sha256, complete, description_zh, description_en) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING capture_id",
                (
                    portal_key,
                    page_url,
                    scope_key,
                    captured_at,
                    acquired_on,
                    page_sha256,
                    complete,
                    description_zh,
                    description_en,
                ),
            )
            capture_id = int(cursor.fetchone()[0])
            cursor.executemany(
                "INSERT INTO source_portal_entries (capture_id, entry_url, title) VALUES (%s, %s, %s)",
                [(capture_id, url, title) for url, title in sorted(normalized.items())],
            )
        connection.commit()
        return {
            "capture_id": capture_id,
            "captured_at": captured_at.isoformat(),
            "acquired_on": acquired_on.isoformat(),
            "complete": complete,
            "description_zh": description_zh,
            "description_en": description_en,
            "duplicate": False,
            "superseded_by_daily": superseded_by_daily,
            "projection_present": projection_present,
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Content hub source portal capture failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def content_hub_project_source_portal_update(
    *,
    portal_key: str,
    acquired_on: date | str,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any] | None:
    """Combine publishable daily revisions and independent directory evidence."""
    schema = _validate_schema(schema)
    if not isinstance(portal_key, str) or not _SOURCE_RE.fullmatch(portal_key):
        raise ContentHubError("Source portal key is malformed")
    if isinstance(acquired_on, str):
        try:
            acquired_on = date.fromisoformat(acquired_on)
        except ValueError as exc:
            raise ContentHubError("Source portal projection date is malformed") from exc
    if not isinstance(acquired_on, date) or isinstance(acquired_on, datetime):
        raise ContentHubError("Source portal projection date is malformed")
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT capture_kind, capture_id, captured_at, "
                "description_zh, description_en, ai_discovery_json FROM source_portal_captures "
                "WHERE portal_key = %s AND acquired_on = %s "
                "AND (capture_kind IN ('daily_collection', 'daily_projection') "
                "OR (capture_kind = 'directory' AND (%s <> 'soa-artificial-intelligence' "
                "OR scope_key = 'ai-resources-v1'))) "
                "AND NULLIF(btrim(description_zh), '') IS NOT NULL "
                "AND NULLIF(btrim(description_en), '') IS NOT NULL "
                "ORDER BY captured_at, capture_id",
                (portal_key, acquired_on, portal_key),
            )
            rows = cursor.fetchall()
        if not rows:
            return None
        for row in rows:
            if row[0] in {"daily_collection", "daily_projection"}:
                content_hub_read_source_portal_capture(
                    portal_key=portal_key,
                    capture_id=int(row[1]),
                    database_url=database_url,
                    schema=schema,
                )
        if portal_key != "soa-artificial-intelligence" and not any(
            row[0] == "daily_projection" for row in rows
        ):
            daily_rows = [row for row in rows if row[0] == "daily_collection"]
            latest = max(daily_rows or rows, key=lambda row: (row[2], row[1]))
            return {
                "capture_id": int(latest[1]),
                "captured_at": latest[2].isoformat(),
                "acquired_on": acquired_on.isoformat(),
                "capture_kind": latest[0],
                "description_zh": latest[3],
                "description_en": latest[4],
                **({"ai_discovery": latest[5]} if latest[5] is not None else {}),
            }
        projection_rows = [row for row in rows if row[0] == "daily_projection"]
        daily_rows = projection_rows or (
            [row for row in rows if row[0] == "daily_collection"]
            if portal_key == "soa-artificial-intelligence"
            else []
        )
        daily = max(daily_rows, key=lambda row: (row[2], row[1])) if daily_rows else None
        ordered = [daily] if daily else []
        seen: set[tuple[str, str]] = set()
        directory = []
        for row in rows:
            description = (row[3], row[4])
            if (
                row[0] == "directory"
                and description not in seen
                and (not daily or description != (daily[3], daily[4]))
            ):
                directory.append(row)
                seen.add(description)

        def prose(parts: list[tuple[Any, ...]]) -> tuple[str, str]:
            return "\n".join(row[3] for row in parts), "\n".join(row[4] for row in parts)

        for row in directory:
            candidate = prose([*ordered, row])
            if any(len(value) > 2000 for value in candidate):
                break
            ordered.append(row)
        description_zh, description_en = prose(ordered)
        if len(ordered) < len(directory) + bool(daily):
            suffix_zh, suffix_en = (
                "更多目录变化见来源。",
                "More directory changes are in the source.",
            )
            while len(ordered) > bool(daily) and any(
                len(value) > 2000
                for value in (
                    prose(ordered)[0] + "\n" + suffix_zh,
                    prose(ordered)[1] + "\n" + suffix_en,
                )
            ):
                ordered.pop()
            description_zh, description_en = prose(ordered)
            description_zh = "\n".join(filter(None, (description_zh, suffix_zh)))
            description_en = "\n".join(filter(None, (description_en, suffix_en)))
        if len(description_zh) > 2000 or len(description_en) > 2000:
            raise ContentHubError("Source portal public projection exceeds the target prose limit")
        return {
            "capture_id": max(row[1] for row in rows),
            "captured_at": max(row[2] for row in rows).isoformat(),
            "acquired_on": acquired_on.isoformat(),
            "capture_kind": daily[0] if daily else "directory",
            "description_zh": description_zh,
            "description_en": description_en,
            **({"ai_discovery": daily[5]} if daily and daily[5] is not None else {}),
        }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub source portal projection failed") from exc
    finally:
        connection.close()


def content_hub_latest_source_portal_update(
    *,
    portal_key: str,
    acquired_on: date | str,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any] | None:
    """Read the current card/date composition from immutable Hub captures."""
    return content_hub_project_source_portal_update(
        portal_key=portal_key,
        acquired_on=acquired_on,
        database_url=database_url,
        schema=schema,
    )


def content_hub_record_source_portal_daily(
    evidence: dict[str, Any],
    *,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Append immutable run evidence; project the union of that card's observed day."""
    schema = _validate_schema(schema)
    try:
        captured_at, acquired_on = validate_daily_run(evidence)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ContentHubError(f"Source portal daily evidence is invalid: {exc}") from exc
    portal_key = evidence["portal_key"]
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:source_portal:{portal_key}",),
            )
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM source_portal_captures "
                "WHERE portal_key = %s AND acquired_on = %s AND capture_kind = 'daily_projection')",
                (portal_key, acquired_on),
            )
            projection_present = bool(cursor.fetchone()[0])
            cursor.execute(
                "SELECT capture_id, evidence_sha256, evidence_json FROM source_portal_captures "
                "WHERE portal_key = %s AND capture_kind = 'daily_collection' "
                "AND evidence_json->>'run_id' = %s",
                (portal_key, evidence["run_id"]),
            )
            existing = cursor.fetchone()
            if existing:
                previous_evidence, _, _, previous_sha = read_daily_evidence(existing[2])
                if previous_sha != str(existing[1]).strip():
                    raise ContentHubError(
                        "Stored source portal daily evidence failed SHA verification"
                    )
                if previous_evidence != evidence:
                    raise ContentHubError(
                        "Source portal retry conflicts with its immutable daily evidence"
                    )
                # A replay must publish the newest aggregate, even after another site/attempt.
                cursor.execute(
                    "SELECT capture_id, captured_at, description_zh, description_en, "
                    "evidence_json, evidence_sha256, ai_discovery_json FROM source_portal_captures "
                    "WHERE portal_key = %s AND acquired_on = %s AND capture_kind = 'daily_collection' "
                    "ORDER BY capture_id DESC LIMIT 1",
                    (portal_key, acquired_on),
                )
                (
                    capture_id,
                    projected_at,
                    description_zh,
                    description_en,
                    newest_evidence,
                    newest_sha,
                    discovery,
                ) = cursor.fetchone()
                if validate_daily_evidence(newest_evidence)[2] != str(newest_sha).strip():
                    raise ContentHubError(
                        "Stored source portal daily evidence failed SHA verification"
                    )
            else:
                try:
                    stored_evidence = pack_daily_evidence(evidence)
                    _, _, evidence_sha = validate_daily_evidence(stored_evidence)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise ContentHubError(
                        f"Source portal daily evidence is invalid: {exc}"
                    ) from exc
                cursor.execute(
                    "SELECT acquired_on, evidence_json, evidence_sha256 FROM source_portal_captures "
                    "WHERE portal_key = %s AND acquired_on <= %s AND capture_kind = 'daily_collection' "
                    "ORDER BY capture_id",
                    (portal_key, acquired_on),
                )
                current, previous = [evidence], []
                for prior_date, stored, prior_sha in cursor.fetchall():
                    prior_evidence, _, evidence_date, digest = read_daily_evidence(stored)
                    if (
                        digest != str(prior_sha).strip()
                        or evidence_date != prior_date
                        or prior_evidence["portal_key"] != portal_key
                    ):
                        raise ContentHubError(
                            "Stored source portal daily evidence failed SHA verification"
                        )
                    (current if prior_date == acquired_on else previous).append(prior_evidence)
                observed = sorted(
                    {
                        (item["url"], item["raw_sha256"])
                        for run in current
                        for item in run["observations"]
                    }
                )
                url_hashes = [
                    hashlib.sha256(url.encode("utf-8")).hexdigest() for url, _sha in observed
                ]
                url_by_hash = {
                    identity_hash: url
                    for (url, _sha), identity_hash in zip(observed, url_hashes, strict=True)
                }
                ai_materials: set[tuple[str, str]] = set()
                if observed:
                    cursor.execute(
                        "SELECT v.url_value_json, v.url_identity_sha256, v.raw_sha256 "
                        "FROM content_versions v "
                        "JOIN article_enrichment_annotations a USING (content_version_id) "
                        "JOIN unnest(%s::text[], %s::text[]) AS observed(url_identity_sha256, raw_sha256) "
                        "ON observed.url_identity_sha256 = v.url_identity_sha256 "
                        "AND observed.raw_sha256 = v.raw_sha256 "
                        "WHERE a.categories_json->0->>'key' = 'AI' "
                        "AND a.source_primary_category = 'AI' "
                        "AND NOT EXISTS (SELECT 1 FROM excluded_urls e "
                        "WHERE e.url_identity_sha256 = v.url_identity_sha256)",
                        (url_hashes, [sha for _url, sha in observed]),
                    )
                    for url_value, identity_hash, raw_sha in cursor.fetchall():
                        identity_hash = str(identity_hash).strip()
                        url = _load_json(url_value)
                        if url != url_by_hash.get(identity_hash):
                            raise ContentHubError(
                                "AI URL identity hash does not match the exact stored URL"
                            )
                        ai_materials.add((url, str(raw_sha).strip()))
                description_zh, description_en, discovery = daily_summary(
                    current, previous, ai_materials=ai_materials
                )
                validate_ai_discovery(discovery)
                cursor.execute(
                    "SELECT max(captured_at) FROM source_portal_captures "
                    "WHERE portal_key = %s AND acquired_on = %s",
                    (portal_key, acquired_on),
                )
                previous_at = cursor.fetchone()[0]
                # The target timestamp gate must accept out-of-order runs; exact run times remain in evidence.
                projected_at = max(captured_at, previous_at) if previous_at else captured_at
                cursor.execute(
                    "INSERT INTO source_portal_captures (portal_key, scope_key, captured_at, acquired_on, "
                    "complete, description_zh, description_en, capture_kind, evidence_json, "
                    "evidence_sha256, ai_discovery_json) "
                    "VALUES (%s, %s, %s, %s, FALSE, %s, %s, 'daily_collection', %s, %s, %s) RETURNING capture_id",
                    (
                        portal_key,
                        f"daily:{evidence['run_id']}",
                        projected_at,
                        acquired_on,
                        description_zh,
                        description_en,
                        Json(stored_evidence),
                        evidence_sha,
                        Json(discovery),
                    ),
                )
                capture_id = int(cursor.fetchone()[0])
        connection.commit()
        return {
            "capture_id": int(capture_id),
            "captured_at": projected_at.isoformat(),
            "acquired_on": acquired_on.isoformat(),
            "complete": False,
            "capture_kind": "daily_collection",
            "description_zh": description_zh,
            "description_en": description_en,
            **({"ai_discovery": discovery} if discovery is not None else {}),
            "duplicate": bool(existing),
            "projection_present": projection_present,
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Content hub source portal daily capture failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def content_hub_project_source_portal_daily(
    *,
    portal_key: str,
    acquired_on: date | str,
    data_root: str | Path,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any] | None:
    """Revise one dated card from saved captures and exact, current Hub annotations."""
    schema = _validate_schema(schema)
    if not isinstance(portal_key, str) or not _SOURCE_RE.fullmatch(portal_key):
        raise ContentHubError("Source portal key is malformed")
    if isinstance(acquired_on, str):
        acquired_on = date.fromisoformat(acquired_on)
    if not isinstance(acquired_on, date) or isinstance(acquired_on, datetime):
        raise ContentHubError("Source portal projection date is malformed")
    root = Path(data_root).expanduser().resolve()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:source_portal:{portal_key}",),
            )
            cursor.execute(
                "SELECT capture_id, acquired_on, evidence_json, evidence_sha256 "
                "FROM source_portal_captures WHERE portal_key = %s "
                "AND acquired_on <= %s AND capture_kind = 'daily_collection' "
                "ORDER BY captured_at, capture_id LIMIT 2001",
                (portal_key, acquired_on),
            )
            rows = cursor.fetchall()
            if len(rows) > 2000:
                raise ContentHubError("Source portal projection exceeds its capture limit")
            current, previous, capture_ids = [], [], []
            for capture_id, row_date, stored, stored_sha in rows:
                evidence, captured_at, evidence_date, digest = read_daily_evidence(stored)
                if (
                    evidence["portal_key"] != portal_key
                    or evidence_date != row_date
                    or digest != str(stored_sha).strip()
                ):
                    raise ContentHubError(
                        "Stored daily capture evidence conflicts with its identity"
                    )
                (current if row_date == acquired_on else previous).append(evidence)
                if row_date == acquired_on:
                    capture_ids.append((int(capture_id), captured_at, digest))
            if not current:
                connection.commit()
                return None
            current_urls = {
                item["url"]
                for run in current
                for item in run["observations"]
                if item["kind"] == "file" or item.get("is_article") is True
            }
            pairs = {
                (item["url"], item["raw_sha256"])
                for run in [*previous, *current]
                for item in run["observations"]
                if (item["kind"] == "file" or item.get("is_article") is True)
                and item["url"] in current_urls
            }
            ai_materials = set()
            invalid_ai_urls = set()
            versions = []
            for url, raw_sha in sorted(pairs):
                url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
                cursor.execute(
                    "SELECT url_value_json FROM excluded_urls WHERE url_identity_sha256 = %s",
                    (url_hash,),
                )
                exclusion = cursor.fetchone()
                if exclusion:
                    if _load_json(exclusion[0]) != url:
                        raise ContentHubError("Excluded URL identity conflicts with the exact URL")
                    continue
                cursor.execute(
                    "SELECT v.content_version_id, v.url_value_json, v.raw_sha256, "
                    "b.cas_relpath, b.byte_size, b.availability, "
                    "a.source_primary_category, a.categories_json, a.source_signature, a.result_sha256, "
                    "EXISTS (SELECT 1 FROM source_file_observations o "
                    "JOIN source_snapshots s USING (source_snapshot_id) "
                    "WHERE o.content_version_id = v.content_version_id "
                    "AND o.raw_sha256 = v.raw_sha256 AND o.availability = 'present' "
                    "AND s.source_kind = 'live_capture') "
                    "FROM content_versions v "
                    "LEFT JOIN content_blobs b ON b.sha256 = v.blob_sha256 "
                    "LEFT JOIN article_enrichment_annotations a USING (content_version_id) "
                    "WHERE v.url_identity_sha256 = %s AND v.raw_sha256 = %s",
                    (url_hash, raw_sha),
                )
                version = cursor.fetchone()
                if version is None:
                    continue
                (
                    version_id,
                    stored_url,
                    stored_raw,
                    cas_relpath,
                    byte_size,
                    availability,
                    primary,
                    categories,
                    signature,
                    annotation_sha,
                    live_original,
                ) = version
                if _load_json(stored_url) != url or str(stored_raw).strip() != raw_sha:
                    raise ContentHubError("Stored version conflicts with the exact URL/SHA")
                first = (
                    categories[0].get("key")
                    if isinstance(categories, list) and categories
                    else None
                )
                if categories is not None and (first == "AI") != (primary == "AI"):
                    raise ContentHubError("Stored ordered category conflicts with primary category")
                expected_path = f"cas/sha256/{raw_sha[:2]}/{raw_sha}"
                path = root.joinpath(*PurePosixPath(expected_path).parts)
                if (
                    not live_original
                    or availability != "present"
                    or cas_relpath != expected_path
                    or not path.is_file()
                    or path.stat().st_size != byte_size
                    or hashlib.sha256(path.read_bytes()).hexdigest() != raw_sha
                ):
                    if first == "AI":
                        invalid_ai_urls.add(url)
                    continue
                if first != "AI":
                    continue
                ai_materials.add((url, raw_sha))
                versions.append(
                    {
                        "url": url,
                        "raw_sha256": raw_sha,
                        "content_version_id": int(version_id),
                        "source_signature": str(signature).strip(),
                        "annotation_sha256": str(annotation_sha).strip(),
                    }
                )
            if invalid_ai_urls - {url for url, _sha in ai_materials}:
                raise ContentHubError("AI material lacks a verified live original")
            projected_current = []
            for run in current:
                results = [
                    {"url": item["url"], "raw_sha256": item["raw_sha256"], "status": "new"}
                    for item in run["observations"]
                    if (item["url"], item["raw_sha256"]) in ai_materials
                ]
                projected_current.append(
                    {
                        **run,
                        "observations": [
                            item
                            for item in run["observations"]
                            if (item["url"], item["raw_sha256"]) in ai_materials
                            and (item["kind"] == "file" or item.get("is_article") is True)
                        ],
                        "hub_results": results,
                    }
                )
            projected_previous = [
                {
                    **run,
                    "observations": [
                        item
                        for item in run["observations"]
                        if (item["url"], item["raw_sha256"]) in ai_materials
                        and (item["kind"] == "file" or item.get("is_article") is True)
                    ],
                    "hub_results": [],
                }
                for run in previous
            ]
            description_zh, description_en, discovery = daily_summary(
                projected_current, projected_previous, ai_materials=ai_materials
            )
            validate_ai_discovery(discovery)
            cursor.execute(
                "SELECT capture_id, captured_at, description_zh, description_en, capture_kind, ai_discovery_json "
                "FROM source_portal_captures WHERE portal_key = %s AND acquired_on = %s "
                "AND capture_kind IN ('daily_collection', 'daily_projection') "
                "ORDER BY (capture_kind = 'daily_projection') DESC, "
                "captured_at DESC, capture_id DESC LIMIT 1",
                (portal_key, acquired_on),
            )
            latest = cursor.fetchone()
            if description_zh is None:
                if latest is None or not latest[2] or not latest[3]:
                    connection.commit()
                    return None
                description_zh, description_en = (
                    "未发现新的AI资料。",
                    "No new AI materials were found.",
                )
            if latest and (latest[2], latest[3], latest[5]) == (
                description_zh,
                description_en,
                discovery,
            ):
                connection.commit()
                return {
                    "capture_id": int(latest[0]),
                    "captured_at": latest[1].isoformat(),
                    "acquired_on": acquired_on.isoformat(),
                    "capture_kind": latest[4],
                    "description_zh": description_zh,
                    "description_en": description_en,
                    "ai_discovery": discovery,
                    "duplicate": True,
                }
            cursor.execute(
                "SELECT capture_id, captured_at, page_sha256 FROM source_portal_captures "
                "WHERE portal_key = %s AND acquired_on = %s AND capture_kind = 'directory'",
                (portal_key, acquired_on),
            )
            directories = cursor.fetchall()
            projected_at = max(
                [item[1] for item in capture_ids] + [item[1] for item in directories]
            )
            content_sha = hashlib.sha256(
                (description_zh + "\0" + description_en).encode("utf-8")
            ).hexdigest()
            trace = {
                "schema_version": 1,
                "source_captures": [
                    {"capture_id": item[0], "evidence_sha256": item[2]} for item in capture_ids
                ],
                "directory_captures": [
                    {"capture_id": int(item[0]), "page_sha256": str(item[2]).strip()}
                    for item in directories
                ],
                "versions": versions,
                "content_sha256": content_sha,
                "ai_discovery": discovery,
            }
            trace_sha = hashlib.sha256(_canonical_json(trace).encode("utf-8")).hexdigest()
            cursor.execute(
                "INSERT INTO source_portal_captures "
                "(portal_key, scope_key, captured_at, acquired_on, complete, description_zh, "
                "description_en, capture_kind, evidence_json, evidence_sha256, generated_at, ai_discovery_json) "
                "VALUES (%s, %s, %s, %s, FALSE, %s, %s, 'daily_projection', %s, %s, clock_timestamp(), %s) "
                "RETURNING capture_id, generated_at",
                (
                    portal_key,
                    f"daily-projection:{uuid.uuid4().hex}",
                    projected_at,
                    acquired_on,
                    description_zh,
                    description_en,
                    Json(trace),
                    trace_sha,
                    Json(discovery),
                ),
            )
            capture_id, generated_at = cursor.fetchone()
        connection.commit()
        return {
            "capture_id": int(capture_id),
            "captured_at": projected_at.isoformat(),
            "acquired_on": acquired_on.isoformat(),
            "capture_kind": "daily_projection",
            "description_zh": description_zh,
            "description_en": description_en,
            "ai_discovery": discovery,
            "content_sha256": content_sha,
            "generated_at": generated_at.isoformat(),
            "duplicate": False,
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Content hub daily projection failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def content_hub_source_portal_dates_for_versions(
    version_ids: list[int],
    *,
    after: tuple[str, str] | None = None,
    limit: int = 32,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> list[tuple[str, str]]:
    """Read one stable page of saved material dates for processed versions' exact URLs."""
    schema = _validate_schema(schema)
    if (
        not isinstance(version_ids, list)
        or len(version_ids) > 32
        or any(type(value) is not int or value < 1 for value in version_ids)
        or type(limit) is not int
        or not 1 <= limit <= 32
    ):
        raise ContentHubError("Source portal version set is outside its bounded contract")
    if after is not None:
        try:
            if len(after) != 2 or not _SOURCE_RE.fullmatch(after[0]):
                raise ValueError("invalid portal")
            after_day = date.fromisoformat(after[1])
        except (TypeError, ValueError) as exc:
            raise ContentHubError("Source portal date cursor is malformed") from exc
    if not version_ids:
        return []
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT DISTINCT c.portal_key, c.acquired_on "
                "FROM content_versions v JOIN source_portal_captures c "
                "ON c.capture_kind = 'daily_collection' "
                "WHERE v.content_version_id = ANY(%s) "
                "AND EXISTS (SELECT 1 FROM ("
                "SELECT jsonb_array_elements(c.evidence_json->'observations') AS item "
                "UNION ALL SELECT jsonb_array_elements(batch->'observations') "
                "FROM jsonb_array_elements(c.evidence_json->'batches') batch) observed "
                "WHERE observed.item->>'url' = v.url_value_json::jsonb #>> '{}' "
                "AND (observed.item->>'kind' = 'file' OR observed.item->>'is_article' = 'true')) "
                + ("AND (c.acquired_on, c.portal_key) > (%s, %s) " if after is not None else "")
                + "ORDER BY c.acquired_on, c.portal_key LIMIT %s",
                (version_ids, *((after_day, after[0]) if after is not None else ()), limit),
            )
            rows = cursor.fetchall()
            return [(str(key), day.isoformat()) for key, day in rows]
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub affected-date query failed") from exc
    finally:
        connection.close()


def content_hub_source_portal_annotation_watermark(
    *, database_url: DatabaseConfig | str | None = None, schema: str = HUB_SCHEMA
) -> str:
    """Return the v7 activation time; earlier annotations stay outside ordinary refresh."""
    schema = _validate_schema(schema)
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute("SELECT applied_at FROM schema_migrations WHERE version = 7")
            row = cursor.fetchone()
            if row is None:
                raise ContentHubError("Source portal annotation scan requires Hub migration 7")
            return row[0].isoformat()
    finally:
        connection.close()


def content_hub_source_portal_annotation_versions(
    *,
    after_at: str,
    after_id: int,
    limit: int = 16,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> list[tuple[str, int]]:
    """Read a bounded slice of annotation changes since Hub migration 7."""
    schema = _validate_schema(schema)
    try:
        after = datetime.fromisoformat(after_at)
    except ValueError as exc:
        raise ContentHubError("Source portal annotation cursor is malformed") from exc
    if (
        after.tzinfo is None
        or type(after_id) is not int
        or after_id < 0
        or type(limit) is not int
        or not 1 <= limit <= 16
    ):
        raise ContentHubError("Source portal annotation cursor is malformed")
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT a.annotated_at, a.content_version_id "
                "FROM article_enrichment_annotations a "
                "WHERE (a.annotated_at, a.content_version_id) > (%s, %s) "
                "ORDER BY a.annotated_at, a.content_version_id LIMIT %s",
                (after, after_id, limit),
            )
            return [(row[0].isoformat(), int(row[1])) for row in cursor.fetchall()]
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub annotation change query failed") from exc
    finally:
        connection.close()


def content_hub_read_source_portal_capture(
    *,
    portal_key: str,
    capture_id: int,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any] | None:
    """Read the actual acquisition identity for one persisted portal capture."""
    schema = _validate_schema(schema)
    if (
        not isinstance(portal_key, str)
        or not _SOURCE_RE.fullmatch(portal_key)
        or type(capture_id) is not int
        or capture_id < 1
    ):
        raise ContentHubError("Source portal capture identity is malformed")
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT captured_at, acquired_on, complete, description_zh, description_en, "
                "capture_kind, evidence_json, evidence_sha256, generated_at, ai_discovery_json "
                "FROM source_portal_captures "
                "WHERE portal_key = %s AND capture_id = %s",
                (portal_key, capture_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            if (
                row[5] == "daily_collection"
                and validate_daily_evidence(row[6])[2] != str(row[7]).strip()
            ):
                raise ContentHubError("Stored source portal daily evidence failed SHA verification")
            if row[5] == "daily_projection" and (
                not isinstance(row[6], dict)
                or hashlib.sha256(_canonical_json(row[6]).encode("utf-8")).hexdigest()
                != str(row[7]).strip()
                or row[6].get("content_sha256")
                != hashlib.sha256((row[3] + "\0" + row[4]).encode("utf-8")).hexdigest()
                or row[6].get("ai_discovery") != row[9]
            ):
                raise ContentHubError("Stored daily projection failed SHA verification")
            if row[9] is not None:
                validate_ai_discovery(row[9])
            return {
                "capture_id": capture_id,
                "captured_at": row[0].isoformat(),
                "acquired_on": row[1].isoformat(),
                "complete": bool(row[2]),
                "description_zh": row[3],
                "description_en": row[4],
                "capture_kind": row[5],
                "evidence_sha256": str(row[7]).strip() if row[7] else None,
                "generated_at": row[8].isoformat() if row[8] else None,
                **({"ai_discovery": row[9]} if row[9] is not None else {}),
            }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub source portal capture read failed") from exc
    finally:
        connection.close()


def _json_safe(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        import base64

        return {"$sqlite_blob_base64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and not (float("-inf") < value < float("inf")):
        return {"$sqlite_float": "nan" if value != value else "-inf" if value < 0 else "inf"}
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _json_text(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _verify_hub_markdown_binding(
    markdown: Any,
    payload_value_json: Any,
    payload_sha256: Any,
    hub_binding_sha256: Any,
) -> tuple[str, str]:
    """Validate both Hub payload integrity and its historical or live Markdown binding."""
    if not isinstance(markdown, str) or not markdown.strip():
        raise ContentHubError("Stored enrichment Markdown is missing")
    if not isinstance(payload_value_json, str) or payload_value_json != _json_text(markdown):
        raise ContentHubError("Stored enrichment Markdown payload is not canonical JSON")

    payload_digest = hashlib.sha256(payload_value_json.encode("utf-8")).hexdigest()
    stored_payload_digest = str(payload_sha256 or "").strip()
    binding_digest = str(hub_binding_sha256 or "").strip()
    if (
        not _HASH_RE.fullmatch(stored_payload_digest)
        or stored_payload_digest != payload_digest
        or not _HASH_RE.fullmatch(binding_digest)
    ):
        raise ContentHubError("Stored enrichment Markdown payload digest is invalid")

    raw_digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    matches = [
        kind
        for kind, digest in (
            ("raw_utf8", raw_digest),
            ("json_payload_utf8", payload_digest),
        )
        if digest == binding_digest
    ]
    if len(matches) != 1:
        raise ContentHubError("Stored enrichment Markdown binding is invalid")
    return raw_digest, matches[0]


def _source_sha256(path: Path) -> tuple[str, int, tuple[int, int]]:
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ContentHubError("SQLite snapshot changed while its hash was checked")
    return digest.hexdigest(), int(after.st_size), (after.st_size, after.st_mtime_ns)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _quote_sqlite_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _resolve_artifact(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ContentHubError("Artifact manifest contains an invalid relative path")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise ContentHubError("Artifact manifest contains an invalid relative path")
    root = root.resolve()
    target = root.joinpath(*pure.parts).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ContentHubError("Artifact manifest path escapes its configured root") from exc
    return target


def _validate_manifest(path: Path, artifact_root: Path) -> ValidatedManifest:
    try:
        raw = path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContentHubError("Artifact manifest is not readable UTF-8 JSON") from exc
    if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT:
        raise ContentHubError("Artifact manifest format is not supported")
    if document.get("version") != 1:
        raise ContentHubError("Artifact manifest version is not supported")
    source_name = document.get("source_name")
    if not isinstance(source_name, str) or not _SOURCE_RE.fullmatch(source_name):
        raise ContentHubError("Artifact manifest source_name is invalid")
    snapshot = document.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ContentHubError("Artifact manifest snapshot metadata is missing")
    snapshot_sha256 = snapshot.get("sha256")
    snapshot_bytes = snapshot.get("bytes")
    if not isinstance(snapshot_sha256, str) or not _HASH_RE.fullmatch(snapshot_sha256):
        raise ContentHubError("Artifact manifest snapshot SHA-256 is invalid")
    if type(snapshot_bytes) is not int or snapshot_bytes < 0:
        raise ContentHubError("Artifact manifest snapshot size is invalid")
    if snapshot.get("sqlite_user_version") != CURRENT_SQLITE_SCHEMA_VERSION:
        raise ContentHubError("Artifact manifest must identify a SQLite v16 snapshot")
    if snapshot.get("wal_checkpointed") is not True:
        raise ContentHubError("Artifact manifest snapshot must be checkpointed")
    table_counts = snapshot.get("table_counts")
    if not isinstance(table_counts, dict) or any(
        not isinstance(name, str) or type(count) is not int or count < 0
        for name, count in table_counts.items()
    ):
        raise ContentHubError("Artifact manifest table_counts are invalid")
    files = document.get("files")
    indexes = document.get("indexes")
    if not isinstance(files, list) or not isinstance(indexes, list):
        raise ContentHubError("Artifact manifest files and indexes must be arrays")

    manifest_location = (
        artifact_root.resolve() / "manifests" / source_name / f"{snapshot_sha256}.json"
    )
    try:
        if path.resolve() != manifest_location.resolve():
            raise ContentHubError("Artifact manifest is not stored at its source snapshot path")
    except OSError as exc:
        raise ContentHubError("Artifact manifest path cannot be resolved") from exc

    normalized_files: list[dict[str, Any]] = []
    file_ids: set[int] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise ContentHubError("Artifact manifest file entry is invalid")
        legacy_id, url = entry.get("legacy_id"), entry.get("url")
        raw_sha256 = entry.get("raw_sha256")
        byte_size = entry.get("bytes")
        state = entry.get("state")
        deleted_at = entry.get("deleted_at")
        if type(legacy_id) is not int or legacy_id in file_ids:
            raise ContentHubError("Artifact manifest file ids must be unique integers")
        file_ids.add(legacy_id)
        if url is not None and not isinstance(url, str):
            raise ContentHubError("Artifact manifest file URL is invalid")
        if raw_sha256 is not None and (
            not isinstance(raw_sha256, str) or not _HASH_RE.fullmatch(raw_sha256)
        ):
            raise ContentHubError("Artifact manifest raw SHA-256 is invalid")
        if byte_size is not None and (type(byte_size) is not int or byte_size < 0):
            raise ContentHubError("Artifact manifest file size is invalid")
        if state not in {"present", "missing"}:
            raise ContentHubError("Artifact manifest file state is invalid")
        if deleted_at is not None and not isinstance(deleted_at, str):
            raise ContentHubError("Artifact manifest deleted_at must be source text or null")
        relpath = entry.get("cas_relpath")
        verified = entry.get("verified_sha256")
        expected_relpath = f"cas/sha256/{raw_sha256[:2]}/{raw_sha256}" if raw_sha256 else None
        if state == "present":
            if raw_sha256 is None or relpath != expected_relpath or verified != raw_sha256:
                raise ContentHubError("Present file artifact must identify its verified CAS object")
        elif relpath is not None or verified is not None:
            raise ContentHubError("Missing file artifact cannot claim a CAS path or verified hash")
        normalized_files.append(
            {
                "legacy_id": legacy_id,
                "url": url,
                "raw_sha256": raw_sha256,
                "bytes": byte_size,
                "state": state,
                "deleted_at": deleted_at,
                "cas_relpath": relpath,
                "verified_sha256": verified,
            }
        )
    normalized_files.sort(key=lambda entry: entry["legacy_id"])

    normalized_indexes: list[dict[str, Any]] = []
    for entry in indexes:
        if not isinstance(entry, dict):
            raise ContentHubError("Artifact manifest index entry is invalid")
        kb_id = entry.get("legacy_kb_id")
        artifact_kind = entry.get("artifact_kind")
        state = entry.get("state")
        if not isinstance(kb_id, (str, int)) or isinstance(kb_id, bool):
            raise ContentHubError("Artifact manifest legacy_kb_id is invalid")
        if not isinstance(artifact_kind, str) or not artifact_kind:
            raise ContentHubError("Artifact manifest artifact_kind is invalid")
        if state not in {"present", "missing"}:
            raise ContentHubError("Artifact manifest index state is invalid")
        relpath = entry.get("artifact_relpath")
        digest = entry.get("sha256")
        size = entry.get("bytes")
        if state == "present":
            prefix = f"legacy/{source_name}/{snapshot_sha256}/"
            if not isinstance(relpath, str) or not relpath.startswith(prefix):
                raise ContentHubError("Legacy index path is outside its source namespace")
            if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
                raise ContentHubError("Legacy index artifact SHA-256 is invalid")
            if type(size) is not int or size < 0:
                raise ContentHubError("Legacy index artifact size is invalid")
        elif digest is not None or size is not None:
            raise ContentHubError("Missing legacy index artifacts cannot claim a hash or size")
        if relpath is not None:
            _resolve_artifact(artifact_root, relpath)
        identity = entry.get("embedding_identity") or {}
        if not isinstance(identity, dict):
            raise ContentHubError("Artifact manifest embedding_identity is invalid")
        dimension = identity.get("dimension")
        if dimension is not None and (type(dimension) is not int or dimension <= 0):
            raise ContentHubError("Artifact manifest embedding dimension is invalid")
        normalized_indexes.append(
            {
                "legacy_kb_id": str(kb_id),
                "artifact_kind": artifact_kind,
                "source_path": entry.get("source_path"),
                "artifact_relpath": relpath,
                "sha256": digest,
                "bytes": size,
                "state": state,
                "embedding_identity": {
                    "provider": str(identity.get("provider") or "unknown"),
                    "model": str(identity.get("model") or "unknown"),
                    "dimension": dimension,
                    "profile_id": str(identity.get("profile_id") or "unknown"),
                },
                "source_metadata": entry.get("source_metadata") or {},
            }
        )

    staging = document.get("source_staging") or {}
    if not isinstance(staging, dict):
        raise ContentHubError("Artifact manifest source_staging metadata is invalid")
    staging_database = staging.get("database_name")
    staging_sha = staging.get("snapshot_sha256")
    if staging_database is not None:
        if not isinstance(staging_database, str) or not re.fullmatch(
            r"[A-Za-z0-9_]{1,63}", staging_database
        ):
            raise ContentHubError("Artifact manifest staging database name is invalid")
        if staging_sha != snapshot_sha256:
            raise ContentHubError(
                "Artifact manifest staging database must reference the same snapshot"
            )
    elif staging_sha is not None:
        raise ContentHubError("Artifact manifest staging database identity is incomplete")

    return ValidatedManifest(
        source_name=source_name,
        snapshot_sha256=snapshot_sha256,
        snapshot_bytes=snapshot_bytes,
        table_counts={str(name): int(count) for name, count in table_counts.items()},
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        files=normalized_files,
        indexes=normalized_indexes,
        staging_database_name=staging_database,
        staging_snapshot_sha256=staging_sha,
    )


def _verify_artifacts(
    manifest: ValidatedManifest, artifact_root: Path
) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for entry in manifest.files:
        if entry["state"] != "present":
            continue
        digest = entry["raw_sha256"]
        if digest in verified:
            if entry["bytes"] is not None and verified[digest]["size"] != entry["bytes"]:
                raise ContentHubError("Shared CAS objects have conflicting source sizes")
            continue
        path = _resolve_artifact(artifact_root, entry["cas_relpath"])
        if not path.is_file() or stat.S_ISLNK(path.lstat().st_mode):
            raise ContentHubError("Present CAS artifact is unavailable as a regular file")
        actual_sha, actual_size = _sha256_file(path)
        if actual_sha != digest or (entry["bytes"] is not None and actual_size != entry["bytes"]):
            raise ContentHubError("CAS artifact hash or size does not match its manifest")
        verified[digest] = {"size": actual_size, "relpath": entry["cas_relpath"]}
    for entry in manifest.indexes:
        if entry["state"] != "present":
            continue
        path = _resolve_artifact(artifact_root, entry["artifact_relpath"])
        if not path.is_file() or stat.S_ISLNK(path.lstat().st_mode):
            raise ContentHubError("Present legacy index artifact is unavailable as a regular file")
        actual_sha, actual_size = _sha256_file(path)
        if actual_sha != entry["sha256"] or actual_size != entry["bytes"]:
            raise ContentHubError("Legacy index artifact hash or size does not match its manifest")
    return verified


def _hash_source_value(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ContentHubError("SQLite source contains an invalid content hash") from exc
    value = str(value).lower()
    if not _HASH_RE.fullmatch(value):
        raise ContentHubError("SQLite source contains an invalid content hash")
    return value


def _open_source_snapshot(
    path: Path, manifest: ValidatedManifest
) -> tuple[sqlite3.Connection, dict[str, list[str]], dict[str, int], tuple[int, int]]:
    if not path.is_file():
        raise ContentHubError("SQLite v16 source file does not exist")
    wal_path = Path(str(path) + "-wal")
    if wal_path.exists() and wal_path.stat().st_size:
        raise ContentHubError("SQLite v16 source must be a checkpointed single-file snapshot")
    source_sha, source_size, source_stat = _source_sha256(path)
    if source_sha != manifest.snapshot_sha256 or source_size != manifest.snapshot_bytes:
        raise ContentHubError("SQLite source hash or size does not match the artifact manifest")
    try:
        source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        status = _analyze_connection(source)
        database = status.get("database") if isinstance(status.get("database"), dict) else {}
        if (
            status.get("state") != "current"
            or int(database.get("user_version") or 0) != CURRENT_SQLITE_SCHEMA_VERSION
        ):
            raise ContentHubError("SQLite source must pass the repository v16 schema check")
        quick_check = source.execute("PRAGMA quick_check").fetchall()
        if quick_check != [("ok",)]:
            raise ContentHubError("SQLite source failed its integrity check")
        if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ContentHubError("SQLite source failed its foreign key check")
        actual_tables = {
            str(row[0])
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        expected_tables = set(_current_storage_signature())
        optional_tables = set(_OPTIONAL_TABLE_ALLOWED_COLUMNS)
        if not expected_tables.issubset(actual_tables) or not actual_tables.issubset(
            expected_tables | optional_tables
        ):
            raise ContentHubError("SQLite source contains an unexpected v16 table set")
        table_counts: dict[str, int] = {}
        table_columns: dict[str, list[str]] = {}
        for table in sorted(actual_tables):
            escaped = _quote_sqlite_identifier(table)
            table_counts[table] = int(
                source.execute(f"SELECT COUNT(*) FROM {escaped}").fetchone()[0]
            )
            table_columns[table] = [
                str(row[1]) for row in source.execute(f"PRAGMA table_info({escaped})").fetchall()
            ]
        if table_counts != manifest.table_counts:
            raise ContentHubError("SQLite table row counts do not match the artifact manifest")
        if "files" not in actual_tables or "catalog_items" not in actual_tables:
            raise ContentHubError("SQLite v16 source is missing its content tables")
        _verify_file_manifest(source, table_columns, manifest)
        return source, table_columns, table_counts, source_stat
    except ContentHubError:
        try:
            source.close()
        except (UnboundLocalError, sqlite3.Error):
            pass
        raise
    except sqlite3.Error as exc:
        try:
            source.close()
        except UnboundLocalError:
            pass
        raise ContentHubError("SQLite source is not a readable, valid v16 snapshot") from exc


def _verify_file_manifest(
    source: sqlite3.Connection,
    table_columns: dict[str, list[str]],
    manifest: ValidatedManifest,
) -> None:
    columns = set(table_columns["files"])
    required = {"id", "url"}
    if not required.issubset(columns):
        raise ContentHubError("SQLite files table has an unsupported v16 shape")
    selected = [name for name in ("id", "url", "sha256", "bytes", "deleted_at") if name in columns]
    projection = ", ".join(_quote_sqlite_identifier(name) for name in selected)
    expected = iter(manifest.files)
    rows = source.execute(f"SELECT {projection} FROM files ORDER BY id")
    count = 0
    for row in rows:
        actual = dict(zip(selected, row))
        item = next(expected, None)
        if item is None:
            raise ContentHubError("Artifact manifest omits SQLite files rows")
        count += 1
        if actual.get("id") != item["legacy_id"] or actual.get("url") != item["url"]:
            raise ContentHubError("Artifact manifest file identity does not match SQLite v16")
        source_hash = _hash_source_value(actual.get("sha256"))
        if source_hash is not None and source_hash != item["raw_sha256"]:
            raise ContentHubError("Artifact manifest raw hash conflicts with the SQLite files row")
        source_size = actual.get("bytes")
        if (
            source_size is not None
            and item["bytes"] is not None
            and int(source_size) != item["bytes"]
        ):
            raise ContentHubError("Artifact manifest byte size conflicts with the SQLite files row")
        if actual.get("deleted_at") != item["deleted_at"]:
            raise ContentHubError(
                "Artifact manifest deletion state conflicts with the SQLite files row"
            )
    if count != len(manifest.files):
        raise ContentHubError("Artifact manifest has file rows absent from SQLite v16")


def _typed_source_rows(
    source: sqlite3.Connection, table: str, columns: list[str], primary_key: list[str]
) -> Iterable[tuple[int | None, dict[str, Any]]]:
    table_sql = _quote_sqlite_identifier(table)
    info = source.execute(f"PRAGMA table_info({table_sql})").fetchall()
    pk = [str(row[1]) for row in sorted(info, key=lambda row: int(row[5])) if row[5]]
    if not pk:
        raise ContentHubError(f"SQLite content table {table} has no stable primary key")
    rowid_column = next((name for name in ("rowid", "_rowid_", "oid") if name not in columns), None)
    projection = ", ".join(_quote_sqlite_identifier(name) for name in columns)
    if rowid_column is not None:
        select = f"SELECT {rowid_column}, {projection} FROM {table_sql} ORDER BY {rowid_column}"
        for row in source.execute(select):
            yield int(row[0]), dict(zip(columns, row[1:]))
    else:
        order = ", ".join(_quote_sqlite_identifier(name) for name in pk)
        select = f"SELECT {projection} FROM {table_sql} ORDER BY {order}"
        for row in source.execute(select):
            yield None, dict(zip(columns, row))


def _primary_key_values(row: dict[str, Any], table: str, rowid: int | None) -> tuple[Any, str]:
    if table == "files":
        primary_key: Any = row.get("id")
    elif table == "catalog_items":
        primary_key = row.get("file_url")
    else:
        primary_key = None
    key = {"pk": _json_safe(primary_key)}
    if rowid is not None:
        key["rowid"] = rowid
    else:
        key["rowid"] = None
    return primary_key, _json_text(key)


def _source_metadata(row: dict[str, Any], table: str) -> dict[str, Any]:
    identity_fields = {"files": {"id", "url"}, "catalog_items": {"file_url"}}[table]
    return {
        name: value
        for name, value in row.items()
        if name not in _CONTENT_FIELDS and name not in identity_fields
    }


def _version_identity_key(
    url: str | None,
    raw_sha256: str | None,
    source_sha256: str,
    source_table: str,
    source_pk_json: str,
) -> str:
    if url is not None and raw_sha256 is not None:
        identity = b"url-version\0" + url.encode("utf-8") + b"\0" + raw_sha256.encode("ascii")
    else:
        identity = (
            b"source-version\0"
            + source_sha256.encode("ascii")
            + b"\0"
            + source_table.encode("ascii")
            + b"\0"
            + source_pk_json.encode("utf-8")
        )
    return hashlib.sha256(identity).hexdigest()


def _ensure_blob(
    cursor: Any,
    raw_sha256: str,
    *,
    byte_size: int | None,
    availability: str,
    cas_relpath: str,
) -> None:
    cursor.execute(
        "SELECT byte_size, cas_relpath, availability FROM content_blobs WHERE sha256 = %s FOR UPDATE",
        (raw_sha256,),
    )
    previous = cursor.fetchone()
    if previous is None:
        cursor.execute(
            "INSERT INTO content_blobs (sha256, byte_size, cas_relpath, availability, verified_at) "
            "VALUES (%s, %s, %s, %s, CASE WHEN %s = 'present' THEN CURRENT_TIMESTAMP ELSE NULL END)",
            (raw_sha256, byte_size, cas_relpath, availability, availability),
        )
        return
    old_size, old_path, old_availability = previous
    if old_path != cas_relpath or (
        old_size is not None and byte_size is not None and int(old_size) != int(byte_size)
    ):
        raise ContentHubError("A shared CAS hash has conflicting metadata")
    if availability == "present":
        cursor.execute(
            "UPDATE content_blobs SET byte_size = COALESCE(byte_size, %s), availability = 'present', "
            "verified_at = COALESCE(verified_at, CURRENT_TIMESTAMP) WHERE sha256 = %s",
            (byte_size, raw_sha256),
        )
    elif old_availability == "missing" and old_size is None and byte_size is not None:
        cursor.execute(
            "UPDATE content_blobs SET byte_size = %s WHERE sha256 = %s", (byte_size, raw_sha256)
        )


def _validate_existing_live_contract(cursor: Any, schema: str) -> None:
    """Refuse to adopt pre-existing operational tables with a different contract."""
    expected_columns = {
        "article_enrichment_annotations": [
            ("content_version_id", "bigint", False, None, None),
            ("source_text_variant_id", "bigint", False, None, None),
            ("source_markdown_sha256", "character", False, 64, None),
            ("source_primary_category", "text", True, None, None),
            ("source_signature", "character", False, 64, None),
            ("categories_json", "jsonb", False, None, None),
            ("date_facts_json", "jsonb", False, None, None),
            ("date_review_status", "text", False, None, None),
            ("date_review_reason", "text", True, None, None),
            ("date_review_unresolved_json", "jsonb", False, None, None),
            ("result_sha256", "character", False, 64, None),
            ("recipe", "text", False, None, None),
            ("run_id", "text", False, None, None),
            ("annotated_at", "timestamp with time zone", False, None, "clock_timestamp()"),
        ],
        "excluded_urls": [
            ("url_identity_sha256", "character", False, 64, None),
            ("url_value_json", "text", False, None, None),
            ("reason", "text", False, None, None),
            ("excluded_at", "timestamp with time zone", False, None, "current_timestamp"),
        ],
    }
    for table, expected in expected_columns.items():
        cursor.execute(
            "SELECT column_name, data_type, is_nullable, character_maximum_length, column_default "
            "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
            "ORDER BY ordinal_position",
            (schema, table),
        )
        actual = [
            (
                str(name),
                str(kind),
                str(nullable) == "YES",
                length,
                " ".join(str(default).lower().split()) if default is not None else None,
            )
            for name, kind, nullable, length, default in cursor.fetchall()
        ]
        if actual and actual != expected:
            raise ContentHubError(f"Existing {table} table does not match the approved contract")
        if not actual:
            continue
        cursor.execute(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = %s AND t.relname = %s",
            (schema, table),
        )
        definitions = [" ".join(str(row[0]).lower().split()) for row in cursor.fetchall()]
        if table == "excluded_urls":
            valid = len(definitions) == 2
            valid = valid and any(
                "primary key (url_identity_sha256)" in item for item in definitions
            )
            valid = valid and any(
                "recruitment" in item and "tender" in item for item in definitions
            )
        else:
            valid = len(definitions) == 9
            valid = valid and any(
                "primary key (content_version_id)" in item for item in definitions
            )
            valid = valid and any(
                "foreign key (content_version_id)" in item for item in definitions
            )
            valid = valid and all(
                token in " ".join(definitions)
                for token in (
                    "source_markdown_sha256",
                    "source_signature",
                    "categories_json",
                    "date_facts_json",
                    "date_review_status",
                    "date_review_unresolved_json",
                    "result_sha256",
                )
            )
        if not valid:
            raise ContentHubError(
                f"Existing {table} constraints do not match the approved contract"
            )


def content_hub_url_exclusion(
    url: str, database_url: DatabaseConfig | str | None = None, *, schema: str = HUB_SCHEMA
) -> dict[str, Any] | None:
    """Return a verified recruitment/tender exclusion for one exact canonical URL."""
    schema = _validate_schema(schema)
    if not isinstance(url, str) or not url.strip():
        raise ContentHubError("URL must be non-empty source text")
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT url_value_json, reason FROM excluded_urls WHERE url_identity_sha256 = %s",
                (digest,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            stored_url = _load_json(row[0])
            if stored_url != url or row[1] not in {"recruitment", "tender"}:
                raise ContentHubError("Stored excluded URL identity conflicts with its source")
            return {"url": url, "reason": str(row[1])}
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub exclusion query failed") from exc
    finally:
        connection.close()


def _persist_live_cas(data_root: Path, raw_sha256: str, raw_bytes: bytes) -> str:
    relative = PurePosixPath("cas") / "sha256" / raw_sha256[:2] / raw_sha256
    target = data_root.joinpath(*relative.parts)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.resolve().is_relative_to(data_root.resolve()):
            raise ContentHubError("Live CAS destination escapes the configured data root")
        if target.exists():
            existing = target.read_bytes()
            if hashlib.sha256(existing).hexdigest() != raw_sha256 or len(existing) != len(
                raw_bytes
            ):
                raise ContentHubError("Existing live CAS artifact does not match its digest")
            return relative.as_posix()
        fd, name = tempfile.mkstemp(prefix=".live-cas-", suffix=".tmp", dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            if hashlib.sha256(temporary.read_bytes()).hexdigest() != raw_sha256:
                raise ContentHubError("Live CAS write failed digest verification")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise ContentHubError("Could not persist the verified live CAS artifact") from exc
    return relative.as_posix()


def ingest_live_article(
    *,
    canonical_url: str,
    source_site: str,
    source_page_url: str,
    title: str,
    raw_bytes: bytes,
    markdown: str | None,
    content_type: str,
    data_root: str | Path,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one verified live capture with immutable source and version provenance."""
    from .publication_date_hub import capture_original_dates
    from .rights_hub import capture

    schema = _validate_schema(schema)
    if not isinstance(canonical_url, str) or not canonical_url.strip():
        raise ContentHubError("Live article URL is required")
    parsed = urlsplit(canonical_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ContentHubError("Live article URL must be an HTTP(S) URL without credentials")
    if not isinstance(source_site, str) or not _SOURCE_RE.fullmatch(source_site):
        raise ContentHubError("Live source site must be a stable lowercase registry key")
    if not isinstance(source_page_url, str) or not source_page_url.strip():
        raise ContentHubError("Live source page URL is required")
    if not isinstance(title, str) or not title.strip():
        raise ContentHubError("Live article title must be non-empty")
    if markdown is not None and (not isinstance(markdown, str) or not markdown.strip()):
        raise ContentHubError("Live Markdown must be non-empty when supplied")
    if not isinstance(raw_bytes, bytes) or not raw_bytes:
        raise ContentHubError("Live source bytes must be non-empty")
    title = normalize_aict_institution_text(title.strip())
    markdown = normalize_aict_institution_text(markdown) if markdown is not None else None
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    markdown_sha256 = (
        hashlib.sha256(markdown.encode("utf-8")).hexdigest() if markdown is not None else None
    )
    capture_metadata = {
        **(metadata or {}),
        "source_site": source_site,
        "source_page_url": source_page_url,
        "canonical_url": canonical_url,
        "title": title,
        "content_type": str(content_type or "application/octet-stream").strip().lower(),
        "raw_sha256": raw_sha256,
        "raw_bytes": len(raw_bytes),
        "markdown_sha256": markdown_sha256,
    }
    manifest_bytes = _json_text(capture_metadata).encode("utf-8")
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    source_name = f"live_{source_site}_{manifest_sha256[:24]}"
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:live_import:{schema}:{source_site}:{canonical_url}",),
            )
            url_identity = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
            cursor.execute(
                "SELECT url_value_json, reason FROM excluded_urls WHERE url_identity_sha256 = %s",
                (url_identity,),
            )
            exclusion = cursor.fetchone()
            if exclusion is not None:
                if _load_json(exclusion[0]) != canonical_url or exclusion[1] not in {
                    "recruitment",
                    "tender",
                }:
                    raise ContentHubError("Stored excluded URL identity conflicts with live source")
                raise ContentHubError(f"Hub excludes this URL as {exclusion[1]}")
            if refusal := capture(cursor, schema, canonical_url, source_site, raw_bytes, markdown):
                # Only the non-content observation has been written at this point.
                connection.commit()
                raise refusal
            cas_relpath = _persist_live_cas(
                Path(data_root).expanduser().resolve(), raw_sha256, raw_bytes
            )
            cursor.execute(
                "SELECT source_snapshot_id, snapshot_sha256, snapshot_bytes, manifest_sha256, source_kind "
                "FROM source_snapshots WHERE source_name = %s FOR UPDATE",
                (source_name,),
            )
            existing_source = cursor.fetchone()
            if existing_source is not None:
                if (
                    str(existing_source[1]).strip() != manifest_sha256
                    or int(existing_source[2]) != len(raw_bytes)
                    or str(existing_source[3]).strip() != manifest_sha256
                    or existing_source[4] != "live_capture"
                ):
                    raise ContentHubError("Live source identity conflicts with an existing capture")
                snapshot_id = int(existing_source[0])
                cursor.execute(
                    "SELECT content_version_id FROM source_record_map "
                    "WHERE source_snapshot_id = %s AND source_table = 'files'",
                    (snapshot_id,),
                )
                version_row = cursor.fetchone()
                cursor.execute(
                    "SELECT text_variant_id, payload_is_null FROM text_variants WHERE source_snapshot_id = %s "
                    "AND field_name = 'markdown_content' ORDER BY text_variant_id DESC LIMIT 1",
                    (snapshot_id,),
                )
                markdown_row = cursor.fetchone()
                if version_row is None or markdown_row is None:
                    raise ContentHubError("Existing live capture is missing its version binding")
                markdown_variant_id = None if bool(markdown_row[1]) else int(markdown_row[0])
                result = {
                    "success": True,
                    "already_imported": True,
                    "source_name": source_name,
                    "source_snapshot_id": snapshot_id,
                    "content_version_id": int(version_row[0]),
                    "markdown_text_variant_id": markdown_variant_id,
                    "raw_sha256": raw_sha256,
                    "markdown_sha256": markdown_sha256,
                    "byte_size": len(raw_bytes),
                }
                capture_original_dates(
                    cursor, schema, int(version_row[0]), canonical_url, raw_sha256, raw_bytes
                )
                connection.commit()
                return result

            cursor.execute(
                "SELECT content_version_id FROM content_versions "
                "WHERE url_identity_sha256 = %s AND raw_sha256 = %s",
                (url_identity, raw_sha256),
            )
            already_versioned = cursor.fetchone() is not None
            cursor.execute(
                "INSERT INTO source_snapshots (source_name, snapshot_sha256, snapshot_bytes, "
                "sqlite_user_version, manifest_sha256, source_kind) "
                "VALUES (%s, %s, %s, NULL, %s, 'live_capture') RETURNING source_snapshot_id",
                (source_name, manifest_sha256, len(raw_bytes), manifest_sha256),
            )
            snapshot_id = int(cursor.fetchone()[0])
            cursor.execute(
                "INSERT INTO source_table_counts (source_snapshot_id, table_name, row_count) "
                "VALUES (%s, 'files', 1)",
                (snapshot_id,),
            )
            _ensure_blob(
                cursor,
                raw_sha256,
                byte_size=len(raw_bytes),
                availability="present",
                cas_relpath=cas_relpath,
            )
            source_pk = {"url": canonical_url, "sha256": raw_sha256}
            source_pk_json = _json_text(source_pk)
            version_id = _ensure_content_version(
                cursor,
                url=canonical_url,
                raw_sha256=raw_sha256,
                source_sha256=manifest_sha256,
                source_table="files",
                source_pk_json=source_pk_json,
            )
            cursor.execute(
                "INSERT INTO source_file_observations (source_snapshot_id, legacy_file_id, "
                "content_version_id, file_url_json, raw_sha256, source_byte_size, artifact_byte_size, "
                "deleted_at_json, availability, cas_relpath, verified_sha256, legacy_metadata_json) "
                "VALUES (%s, 'live', %s, %s, %s, %s, %s, 'null', 'present', %s, %s, %s)",
                (
                    snapshot_id,
                    version_id,
                    _json_text(canonical_url),
                    raw_sha256,
                    len(raw_bytes),
                    len(raw_bytes),
                    cas_relpath,
                    raw_sha256,
                    _json_text(capture_metadata),
                ),
            )
            cursor.execute(
                "INSERT INTO source_record_map (source_snapshot_id, source_table, legacy_pk_json, "
                "content_version_id, source_metadata_json) VALUES (%s, 'files', %s, %s, %s)",
                (snapshot_id, source_pk_json, version_id, _json_text(capture_metadata)),
            )
            provenance = {"source_site": source_site, "source_page_url": source_page_url}
            _insert_variant(
                cursor,
                snapshot_id=snapshot_id,
                version_id=version_id,
                source_table="files",
                source_pk_json=source_pk_json,
                field_name="title",
                payload=title.strip(),
                recipe_identity="local-live-capture-v1",
                provenance=provenance,
            )
            _insert_variant(
                cursor,
                snapshot_id=snapshot_id,
                version_id=version_id,
                source_table="files",
                source_pk_json=source_pk_json,
                field_name="markdown_content",
                payload=markdown,
                recipe_identity="local-live-capture-v1",
                provenance={
                    **provenance,
                    "markdown_sha256": markdown_sha256,
                    "extraction_status": "extraction_gap" if markdown is None else "available",
                },
            )
            if markdown is not None:
                cursor.execute(
                    "SELECT text_variant_id FROM text_variants WHERE source_snapshot_id = %s "
                    "AND content_version_id = %s AND field_name = 'markdown_content' "
                    "AND payload_sha256 = %s",
                    (
                        snapshot_id,
                        version_id,
                        hashlib.sha256(_json_text(markdown).encode("utf-8")).hexdigest(),
                    ),
                )
                markdown_row = cursor.fetchone()
                if markdown_row is None:
                    raise ContentHubError("Live Markdown variant was not persisted")
            else:
                markdown_row = None
            capture_original_dates(cursor, schema, version_id, canonical_url, raw_sha256, raw_bytes)
        connection.commit()
        return {
            "success": True,
            "already_imported": False,
            "already_versioned": already_versioned,
            "source_name": source_name,
            "source_snapshot_id": snapshot_id,
            "content_version_id": version_id,
            "markdown_text_variant_id": int(markdown_row[0]) if markdown_row else None,
            "raw_sha256": raw_sha256,
            "markdown_sha256": markdown_sha256,
            "byte_size": len(raw_bytes),
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Live content hub import failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _normalize_live_enrichment_payload(
    *,
    primary_category: str,
    bilingual_metadata: dict[str, Any],
    categories: list[dict[str, Any]],
    date_facts: dict[str, Any],
    date_review_status: str,
    date_review_reason: str | None,
    date_review_unresolved: list[dict[str, Any]],
    recipe: str,
    run_id: str,
    allow_empty_primary: bool = False,
) -> dict[str, Any]:
    """Validate enrichment values before either preflight or writer execution."""
    if primary_category not in APPROVED_CATEGORY_KEYS:
        raise ContentHubError("Primary category is outside the approved taxonomy")
    if not isinstance(categories, list) or not 1 <= len(categories) <= 4:
        raise ContentHubError("Enrichment must include one to four ordered categories")
    normalized_categories = []
    seen_categories: set[str] = set()
    for index, category in enumerate(categories):
        if not isinstance(category, dict):
            raise ContentHubError("Enrichment category is malformed")
        key, evidence = category.get("key"), category.get("evidence")
        if key not in APPROVED_CATEGORY_KEYS or key in seen_categories:
            raise ContentHubError("Enrichment category key is invalid or repeated")
        legacy_empty_primary = (
            allow_empty_primary and index == 0 and key == primary_category and evidence == []
        )
        if not legacy_empty_primary and (
            not isinstance(evidence, list)
            or not 1 <= len(evidence) <= 3
            or any(not isinstance(item, str) or not item.strip() for item in evidence)
        ):
            raise ContentHubError("Category evidence must contain one to three exact quotes")
        seen_categories.add(key)
        normalized_categories.append({"key": key, "evidence": evidence})
    if normalized_categories[0]["key"] != primary_category:
        raise ContentHubError("Ordered enrichment categories must preserve the bilingual primary")
    if allow_empty_primary and normalized_categories[0]["evidence"] != []:
        raise ContentHubError("Legacy name correction requires an empty primary evidence array")
    if not isinstance(bilingual_metadata, dict) or set(bilingual_metadata) != {"zh", "en"}:
        raise ContentHubError("Bilingual metadata must include exactly zh and en packages")
    normalized_bilingual: dict[str, dict[str, Any]] = {}
    for language in ("zh", "en"):
        package = bilingual_metadata[language]
        if not isinstance(package, dict):
            raise ContentHubError("Bilingual language package must be an object")
        title = package.get("title")
        summary = package.get("summary")
        category = package.get("category")
        keywords = package.get("keywords")
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(summary, str)
            or not summary.strip()
            or category != primary_category
            or not isinstance(keywords, list)
            or not any(isinstance(word, str) and word.strip() for word in keywords)
            or (allow_empty_primary and any(not isinstance(word, str) for word in keywords))
        ):
            raise ContentHubError(
                "Bilingual metadata is incomplete or disagrees on primary category"
            )
        normalized_bilingual[language] = {
            "title": title if allow_empty_primary else title.strip(),
            "summary": summary if allow_empty_primary else summary.strip(),
            "category": category,
            "keywords": (
                list(keywords)
                if allow_empty_primary
                else [word.strip() for word in keywords if isinstance(word, str) and word.strip()]
            ),
        }
    if not isinstance(date_facts, dict) or set(date_facts) != set(DATE_FIELDS):
        raise ContentHubError("Date facts must have the three approved semantic fields")
    normalized_dates: dict[str, dict[str, str] | None] = {}
    for field, semantic in DATE_FIELDS.items():
        fact = date_facts[field]
        if fact is None:
            normalized_dates[field] = None
            continue
        if not isinstance(fact, dict) or fact.get("semantic") != semantic:
            raise ContentHubError("Date fact does not match its approved semantic field")
        value, precision = fact.get("value"), fact.get("precision")
        evidence, location = fact.get("evidence"), fact.get("location")
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value)
            or precision not in {"year", "month", "day"}
            or len(value) != {"year": 4, "month": 7, "day": 10}[precision]
            or not isinstance(evidence, str)
            or not evidence.strip()
            or not isinstance(location, str)
            or not location.strip()
            or len(location) > 120
        ):
            raise ContentHubError("Date value, precision, evidence, or location is malformed")
        try:
            date.fromisoformat(
                value + ("-01-01" if precision == "year" else "-01" if precision == "month" else "")
            )
        except ValueError as exc:
            raise ContentHubError("Date value is not a valid calendar date") from exc
        normalized_dates[field] = {
            "value": value,
            "precision": precision,
            "semantic": semantic,
            "evidence": evidence,
            "location": location if allow_empty_primary else location.strip(),
        }
    if date_review_status not in {"complete", "candidate_limit_gap", "unsupported_format_gap"}:
        raise ContentHubError("Date review status is invalid")
    if not isinstance(date_review_unresolved, list):
        raise ContentHubError("Unresolved date evidence must be an array")
    if date_review_status == "complete" and date_review_unresolved:
        raise ContentHubError("Complete date review cannot retain unresolved date candidates")
    if date_review_status != "complete" and not date_review_reason:
        raise ContentHubError("Incomplete date review requires a reason")
    if (
        not isinstance(recipe, str)
        or not recipe.strip()
        or not isinstance(run_id, str)
        or not run_id.strip()
    ):
        raise ContentHubError("Enrichment recipe and run id are required")
    return {
        "categories": normalized_categories,
        "bilingual_metadata": normalized_bilingual,
        "date_facts": normalized_dates,
        "date_review_status": date_review_status,
        "date_review_reason": date_review_reason,
        "date_review_unresolved": date_review_unresolved,
    }


def _validate_enrichment_markdown(
    markdown: Any,
    *,
    categories: list[dict[str, Any]],
    date_facts: dict[str, Any],
    date_review_unresolved: list[dict[str, Any]],
) -> None:
    if not isinstance(markdown, str) or not markdown.strip():
        raise ContentHubError("Enrichment Markdown is missing")
    if any(quote not in markdown for item in categories for quote in item["evidence"]):
        raise ContentHubError("Category evidence is not an exact Markdown quote")
    if any(fact and fact["evidence"] not in markdown for fact in date_facts.values()):
        raise ContentHubError("Date evidence is not an exact Markdown quote")
    for unresolved in date_review_unresolved:
        if (
            not isinstance(unresolved, dict)
            or unresolved.get("field") not in DATE_FIELDS
            or not isinstance(unresolved.get("evidence"), str)
            or unresolved["evidence"] not in markdown
        ):
            raise ContentHubError("Unresolved date evidence is not bound to the Markdown")


def _legacy_bilingual_payload_sha256(
    variant_id: int, binding_sha256: str, bilingual_metadata: dict[str, Any]
) -> str:
    payload = {
        "markdown_text_variant_id": variant_id,
        "markdown_sha256": binding_sha256,
        "bilingual_metadata": bilingual_metadata,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _verify_legacy_name_copy_proof(
    cursor: Any,
    *,
    content_version_id: int,
    new_variant_id: int | None,
    new_markdown: str,
    primary_category: str,
    bilingual_metadata: dict[str, Any],
    categories: list[dict[str, Any]],
    date_facts: dict[str, Any],
    date_review_status: str,
    date_review_reason: str | None,
    date_review_unresolved: list[dict[str, Any]],
    proof: dict[str, Any],
    for_update: bool,
) -> dict[str, Any]:
    proof_fields = {
        "source_text_variant_id",
        "markdown_sha256",
        "hub_markdown_sha256",
        "hub_markdown_sha256_kind",
        "source_signature",
        "result_sha256",
        "source_primary_category",
        "annotation",
        "bilingual_metadata",
        "bilingual_payload_sha256",
    }
    if not isinstance(proof, dict) or set(proof) != proof_fields:
        raise ContentHubError("Legacy name-copy binding proof is malformed")
    old_variant_id = proof.get("source_text_variant_id")
    old_markdown_sha = str(proof.get("markdown_sha256") or "").strip().lower()
    old_hub_sha = str(proof.get("hub_markdown_sha256") or "").strip().lower()
    old_sig = str(proof.get("source_signature") or "").strip().lower()
    old_result_sha = str(proof.get("result_sha256") or "").strip().lower()
    old_bilingual_sha = str(proof.get("bilingual_payload_sha256") or "").strip().lower()
    if (
        type(old_variant_id) is not int
        or old_variant_id < 1
        or type(new_variant_id) is int
        and new_variant_id == old_variant_id
        or not all(
            _HASH_RE.fullmatch(value)
            for value in (old_markdown_sha, old_hub_sha, old_sig, old_result_sha, old_bilingual_sha)
        )
        or proof.get("hub_markdown_sha256_kind") not in {"raw_utf8", "json_payload_utf8"}
    ):
        raise ContentHubError("Legacy name-copy binding proof identity is malformed")
    if proof.get("source_primary_category") != primary_category:
        raise ContentHubError("Legacy name-copy primary category changed")

    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        "SELECT source_text_variant_id, source_markdown_sha256, source_primary_category, "
        "categories_json, date_facts_json, date_review_status, date_review_reason, "
        "date_review_unresolved_json, source_signature, result_sha256 "
        "FROM article_enrichment_annotations WHERE content_version_id=%s" + suffix,
        (content_version_id,),
    )
    row = cursor.fetchone()
    if row is None:
        raise ContentHubError("Legacy name-copy requires an existing Hub annotation")
    (
        stored_variant_id,
        stored_hub_sha,
        stored_primary,
        stored_categories,
        stored_dates,
        stored_review_status,
        stored_review_reason,
        stored_unresolved,
        stored_source_signature,
        stored_result_sha,
    ) = row
    stored_categories = (
        stored_categories if isinstance(stored_categories, list) else _load_json(stored_categories)
    )
    stored_dates = stored_dates if isinstance(stored_dates, dict) else _load_json(stored_dates)
    stored_unresolved = (
        stored_unresolved if isinstance(stored_unresolved, list) else _load_json(stored_unresolved)
    )
    old_annotation = {
        "categories": stored_categories,
        "date_facts": stored_dates,
        "date_review_status": stored_review_status,
        "date_review_reason": stored_review_reason,
        "date_review_unresolved": stored_unresolved,
    }
    if (
        int(stored_variant_id) != old_variant_id
        or str(stored_hub_sha).strip().lower() != old_hub_sha
        or str(stored_primary) != proof.get("source_primary_category")
        or str(stored_source_signature).strip().lower() != old_sig
        or str(stored_result_sha).strip().lower() != old_result_sha
        or old_annotation != proof.get("annotation")
    ):
        raise ContentHubError("Legacy name-copy annotation changed after planning")
    recalculated_result_sha = hashlib.sha256(
        _canonical_json(old_annotation).encode("utf-8")
    ).hexdigest()
    if recalculated_result_sha != old_result_sha:
        raise ContentHubError("Legacy name-copy result digest does not verify")

    cursor.execute(
        "SELECT payload_value_json, payload_is_null, payload_sha256 FROM text_variants "
        "WHERE text_variant_id=%s AND content_version_id=%s "
        "AND field_name='markdown_content'" + suffix,
        (old_variant_id, content_version_id),
    )
    markdown_row = cursor.fetchone()
    if markdown_row is None or bool(markdown_row[1]):
        raise ContentHubError("Legacy name-copy Markdown variant is missing")
    old_markdown = _load_json(markdown_row[0])
    old_raw_sha, binding_kind = _verify_hub_markdown_binding(
        old_markdown, markdown_row[0], markdown_row[2], stored_hub_sha
    )
    if old_raw_sha != old_markdown_sha or binding_kind != proof.get("hub_markdown_sha256_kind"):
        raise ContentHubError("Legacy name-copy Markdown binding changed after planning")

    old_source_signature = str(stored_source_signature).strip().lower()
    if not _HASH_RE.fullmatch(old_source_signature):
        raise ContentHubError("Legacy name-copy source signature is malformed")
    if not isinstance(stored_categories, list) or not 1 <= len(stored_categories) <= 4:
        raise ContentHubError("Legacy name-copy categories are malformed")
    if (
        not isinstance(stored_categories[0], dict)
        or stored_categories[0].get("key") != stored_primary
        or stored_categories[0].get("evidence") != []
    ):
        raise ContentHubError("Legacy name-copy requires exactly an empty primary evidence array")
    seen_categories: set[str] = set()
    for index, item in enumerate(stored_categories):
        if not isinstance(item, dict):
            raise ContentHubError("Legacy name-copy category is malformed")
        key, evidence = item.get("key"), item.get("evidence")
        if key not in APPROVED_CATEGORY_KEYS or key in seen_categories:
            raise ContentHubError("Legacy name-copy category key is invalid")
        seen_categories.add(key)
        if index == 0:
            if evidence != []:
                raise ContentHubError("Legacy name-copy primary evidence is not empty")
        elif (
            not isinstance(evidence, list)
            or not 1 <= len(evidence) <= 3
            or any(
                not isinstance(quote, str) or not quote.strip() or quote not in old_markdown
                for quote in evidence
            )
        ):
            raise ContentHubError("Legacy name-copy secondary evidence is invalid")
    if not isinstance(stored_dates, dict) or set(stored_dates) != set(DATE_FIELDS):
        raise ContentHubError("Legacy name-copy date facts are malformed")
    for fact in stored_dates.values():
        if fact is not None and (
            not isinstance(fact, dict)
            or not isinstance(fact.get("evidence"), str)
            or fact["evidence"] not in old_markdown
        ):
            raise ContentHubError("Legacy name-copy date quote is not exact")
    if not isinstance(stored_unresolved, list) or any(
        not isinstance(item, dict)
        or item.get("field") not in DATE_FIELDS
        or not isinstance(item.get("evidence"), str)
        or item["evidence"] not in old_markdown
        for item in stored_unresolved
    ):
        raise ContentHubError("Legacy name-copy unresolved date quote is not exact")

    cursor.execute(
        "SELECT language_code, markdown_text_variant_id, markdown_sha256, title, summary, "
        "category, keywords_json FROM bilingual_metadata WHERE content_version_id=%s "
        "ORDER BY language_code" + (" FOR UPDATE" if for_update else ""),
        (content_version_id,),
    )
    old_bilingual: dict[str, dict[str, Any]] = {}
    for language, variant_id, binding_sha, title, summary, category, keywords in cursor.fetchall():
        if (
            language in old_bilingual
            or int(variant_id) != old_variant_id
            or str(binding_sha).strip().lower() != old_hub_sha
        ):
            raise ContentHubError("Legacy name-copy bilingual Markdown binding changed")
        if not isinstance(keywords, list):
            keywords = _load_json(keywords)
        old_bilingual[str(language)] = {
            "title": title,
            "summary": summary,
            "category": category,
            "keywords": keywords,
        }
    if set(old_bilingual) != {"zh", "en"} or old_bilingual != proof.get("bilingual_metadata"):
        raise ContentHubError("Legacy name-copy bilingual values changed after planning")
    for package in old_bilingual.values():
        if (
            not isinstance(package.get("title"), str)
            or not package["title"].strip()
            or not isinstance(package.get("summary"), str)
            or not package["summary"].strip()
            or package.get("category") != stored_primary
            or not isinstance(package.get("keywords"), list)
            or not any(isinstance(word, str) and word.strip() for word in package["keywords"])
        ):
            raise ContentHubError("Legacy name-copy bilingual metadata is incomplete")
    if (
        _legacy_bilingual_payload_sha256(old_variant_id, old_hub_sha, old_bilingual)
        != old_bilingual_sha
    ):
        raise ContentHubError("Legacy name-copy bilingual payload digest does not verify")

    if normalize_aict_institution_text(old_markdown) != new_markdown:
        raise ContentHubError("Legacy name-copy Markdown contains changes beyond institution names")
    if normalize_aict_institution_payload(old_bilingual) != bilingual_metadata:
        raise ContentHubError("Legacy name-copy bilingual values contain non-name changes")
    old_annotation_payload = {
        **old_annotation,
        "source_primary_category": stored_primary,
    }
    new_annotation_payload = {
        "categories": categories,
        "date_facts": date_facts,
        "date_review_status": date_review_status,
        "date_review_reason": date_review_reason,
        "date_review_unresolved": date_review_unresolved,
        "source_primary_category": primary_category,
    }
    if normalize_aict_institution_payload(old_annotation_payload) != new_annotation_payload:
        raise ContentHubError("Legacy name-copy annotation contains non-name changes")
    return {
        "source_text_variant_id": old_variant_id,
        "hub_markdown_sha256": old_hub_sha,
        "hub_markdown_sha256_kind": binding_kind,
        "source_signature": old_source_signature,
        "result_sha256": old_result_sha,
    }


def _preflight_legacy_name_correction_copy(
    *,
    content_version_id: int,
    markdown: str,
    primary_category: str,
    bilingual_metadata: dict[str, Any],
    categories: list[dict[str, Any]],
    date_facts: dict[str, Any],
    date_review_status: str,
    date_review_reason: str | None,
    date_review_unresolved: list[dict[str, Any]],
    recipe: str,
    run_id: str,
    legacy_copy_proof: dict[str, Any],
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Read-only validation of one proof-carrying historical name-only rebind."""
    schema = _validate_schema(schema)
    normalized = _normalize_live_enrichment_payload(
        primary_category=primary_category,
        bilingual_metadata=bilingual_metadata,
        categories=categories,
        date_facts=date_facts,
        date_review_status=date_review_status,
        date_review_reason=date_review_reason,
        date_review_unresolved=date_review_unresolved,
        recipe=recipe,
        run_id=run_id,
        allow_empty_primary=True,
    )
    _validate_enrichment_markdown(
        markdown,
        categories=normalized["categories"],
        date_facts=normalized["date_facts"],
        date_review_unresolved=normalized["date_review_unresolved"],
    )
    connection = _connect(database_url)
    connection.set_session(readonly=True)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            result = _verify_legacy_name_copy_proof(
                cursor,
                content_version_id=content_version_id,
                new_variant_id=None,
                new_markdown=markdown,
                primary_category=primary_category,
                bilingual_metadata=normalized["bilingual_metadata"],
                categories=normalized["categories"],
                date_facts=normalized["date_facts"],
                date_review_status=normalized["date_review_status"],
                date_review_reason=normalized["date_review_reason"],
                date_review_unresolved=normalized["date_review_unresolved"],
                proof=legacy_copy_proof,
                for_update=False,
            )
        return {"success": True, **result}
    except psycopg2.Error as exc:
        raise ContentHubError("Legacy name-copy read-only preflight failed") from exc
    finally:
        connection.close()


def _locked_derivative_binding(cursor, content_version_id):
    cursor.execute(
        "SELECT source_text_variant_id, source_markdown_sha256, result_sha256 "
        "FROM article_enrichment_annotations WHERE content_version_id = %s FOR UPDATE",
        (content_version_id,),
    )
    binding = cursor.fetchone()
    cursor.execute(
        "SELECT language_code, title, summary, category, keywords_json "
        "FROM bilingual_metadata WHERE content_version_id = %s FOR UPDATE",
        (content_version_id,),
    )
    packages = {
        language: {"title": title, "summary": summary, "category": category, "keywords": keywords}
        for language, title, summary, category, keywords in cursor.fetchall()
    }
    return {
        "markdown_text_variant_id": binding[0] if binding else None,
        "hub_markdown_sha256": str(binding[1]).strip() if binding else None,
        "result_sha256": str(binding[2]).strip() if binding else None,
        "bilingual_metadata": packages,
    }


def save_live_enrichment(
    *,
    content_version_id: int,
    markdown_text_variant_id: int,
    markdown_sha256: str,
    primary_category: str,
    bilingual_metadata: dict[str, Any],
    categories: list[dict[str, Any]],
    date_facts: dict[str, Any],
    date_review_status: str,
    date_review_reason: str | None,
    date_review_unresolved: list[dict[str, Any]],
    recipe: str,
    run_id: str,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
    _legacy_copy_proof: dict[str, Any] | None = None,
    _derivative_before: dict[str, Any] | None = None,
    _catalog_target: str = "local",
) -> dict[str, Any]:
    """Store complete version/hash-bound bilingual metadata and article annotations."""
    schema = _validate_schema(schema)
    if type(content_version_id) is not int or content_version_id < 1:
        raise ContentHubError("content_version_id must be positive")
    if type(markdown_text_variant_id) is not int or markdown_text_variant_id < 1:
        raise ContentHubError("markdown_text_variant_id must be positive")
    if not _HASH_RE.fullmatch(str(markdown_sha256)):
        raise ContentHubError("Markdown SHA-256 is malformed")
    normalized = _normalize_live_enrichment_payload(
        primary_category=primary_category,
        bilingual_metadata=bilingual_metadata,
        categories=categories,
        date_facts=date_facts,
        date_review_status=date_review_status,
        date_review_reason=date_review_reason,
        date_review_unresolved=date_review_unresolved,
        recipe=recipe,
        run_id=run_id,
        allow_empty_primary=_legacy_copy_proof is not None,
    )
    normalized_categories = normalized["categories"]
    normalized_bilingual = normalized["bilingual_metadata"]
    normalized_dates = normalized["date_facts"]
    date_review_unresolved = normalized["date_review_unresolved"]
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            from .rights_hub import require_derivative

            require_derivative(
                cursor,
                schema,
                content_version_id,
                catalog_target=None if _derivative_before is not None else _catalog_target,
            )
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:live_enrichment:{schema}:{content_version_id}",),
            )
            cursor.execute(
                "SELECT payload_value_json, payload_is_null FROM text_variants "
                "WHERE text_variant_id = %s AND content_version_id = %s "
                "AND field_name = 'markdown_content' FOR UPDATE",
                (markdown_text_variant_id, content_version_id),
            )
            markdown_row = cursor.fetchone()
            if markdown_row is None or bool(markdown_row[1]):
                raise ContentHubError("Enrichment Markdown binding is not a stored text variant")
            markdown = _load_json(markdown_row[0])
            if (
                not isinstance(markdown, str)
                or hashlib.sha256(markdown.encode("utf-8")).hexdigest() != markdown_sha256
            ):
                raise ContentHubError(
                    "Enrichment Markdown digest does not match the stored variant"
                )
            _validate_enrichment_markdown(
                markdown,
                categories=normalized_categories,
                date_facts=normalized_dates,
                date_review_unresolved=date_review_unresolved,
            )

            source_signature = hashlib.sha256(
                _canonical_json(
                    {
                        "content_version_id": content_version_id,
                        "source_text_variant_id": markdown_text_variant_id,
                        "source_markdown_sha256": markdown_sha256,
                        "source_primary_category": primary_category,
                    }
                ).encode("utf-8")
            ).hexdigest()
            annotation = {
                "categories": normalized_categories,
                "date_facts": normalized_dates,
                "date_review_status": date_review_status,
                "date_review_reason": date_review_reason,
                "date_review_unresolved": date_review_unresolved,
            }
            result_sha256 = hashlib.sha256(_canonical_json(annotation).encode("utf-8")).hexdigest()
            cursor.execute(
                "SELECT 1 FROM content_versions WHERE content_version_id = %s FOR UPDATE",
                (content_version_id,),
            )
            if cursor.fetchone() is None:
                raise ContentHubError("Enrichment references an unknown content version")
            if _derivative_before is not None:
                current = _locked_derivative_binding(cursor, content_version_id)
                desired = {
                    "markdown_text_variant_id": markdown_text_variant_id,
                    "hub_markdown_sha256": markdown_sha256,
                    "result_sha256": result_sha256,
                    "bilingual_metadata": normalized_bilingual,
                }
                if current == desired:
                    connection.commit()
                    return {"success": True, "already_current": True}
                if current != _derivative_before:
                    raise ContentHubError(
                        "Exact derivative preview no longer matches the Hub binding"
                    )
            if _legacy_copy_proof is not None:
                _verify_legacy_name_copy_proof(
                    cursor,
                    content_version_id=content_version_id,
                    new_variant_id=markdown_text_variant_id,
                    new_markdown=markdown,
                    primary_category=primary_category,
                    bilingual_metadata=normalized_bilingual,
                    categories=normalized_categories,
                    date_facts=normalized_dates,
                    date_review_status=date_review_status,
                    date_review_reason=date_review_reason,
                    date_review_unresolved=date_review_unresolved,
                    proof=_legacy_copy_proof,
                    for_update=True,
                )
            for language, package in normalized_bilingual.items():
                provenance = [
                    {
                        "recipe": recipe,
                        "author": (
                            "Deterministic AICT name-only correction copy"
                            if _legacy_copy_proof is not None
                            else (
                                "Verified original derivative repair"
                                if _derivative_before is not None
                                else "Codex CLI gpt-6-luna/high"
                            )
                        ),
                        "fields": ["title", "summary", "category", "keywords"],
                    }
                ]
                cursor.execute(
                    "SELECT markdown_text_variant_id, markdown_sha256, title, summary, category, "
                    "keywords_json, provenance_json FROM bilingual_metadata "
                    "WHERE content_version_id = %s AND language_code = %s FOR UPDATE",
                    (content_version_id, language),
                )
                previous = cursor.fetchone()
                if previous is not None:
                    current_binding = (
                        int(previous[0]) == markdown_text_variant_id
                        and str(previous[1]).strip() == markdown_sha256
                    )
                    if current_binding:
                        current = {
                            "title": previous[2],
                            "summary": previous[3],
                            "category": previous[4],
                            "keywords": previous[5],
                        }
                        current_keywords = list(current["keywords"] or [])
                        if current == {**package, "keywords": current_keywords}:
                            continue
                    if _legacy_copy_proof is not None or current_binding:
                        provenance = list(previous[6] or []) + provenance
                cursor.execute(
                    "INSERT INTO bilingual_metadata (content_version_id, language_code, markdown_text_variant_id, "
                    "markdown_sha256, title, summary, category, keywords_json, provenance_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (content_version_id, language_code) DO UPDATE SET "
                    "markdown_text_variant_id = EXCLUDED.markdown_text_variant_id, "
                    "markdown_sha256 = EXCLUDED.markdown_sha256, title = EXCLUDED.title, "
                    "summary = EXCLUDED.summary, category = EXCLUDED.category, "
                    "keywords_json = EXCLUDED.keywords_json, provenance_json = EXCLUDED.provenance_json, "
                    "updated_at = CURRENT_TIMESTAMP",
                    (
                        content_version_id,
                        language,
                        markdown_text_variant_id,
                        markdown_sha256,
                        package["title"],
                        package["summary"],
                        package["category"],
                        Json(package["keywords"]),
                        Json(provenance),
                    ),
                )
            cursor.execute(
                "INSERT INTO article_enrichment_annotations (content_version_id, source_text_variant_id, "
                "source_markdown_sha256, source_primary_category, source_signature, categories_json, "
                "date_facts_json, date_review_status, date_review_reason, date_review_unresolved_json, "
                "result_sha256, recipe, run_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (content_version_id) DO UPDATE SET source_text_variant_id = EXCLUDED.source_text_variant_id, "
                "source_markdown_sha256 = EXCLUDED.source_markdown_sha256, source_primary_category = EXCLUDED.source_primary_category, "
                "source_signature = EXCLUDED.source_signature, categories_json = EXCLUDED.categories_json, "
                "date_facts_json = EXCLUDED.date_facts_json, date_review_status = EXCLUDED.date_review_status, "
                "date_review_reason = EXCLUDED.date_review_reason, date_review_unresolved_json = EXCLUDED.date_review_unresolved_json, "
                "result_sha256 = EXCLUDED.result_sha256, recipe = EXCLUDED.recipe, run_id = EXCLUDED.run_id, annotated_at = clock_timestamp()",
                (
                    content_version_id,
                    markdown_text_variant_id,
                    markdown_sha256,
                    primary_category,
                    source_signature,
                    Json(normalized_categories),
                    Json(normalized_dates),
                    date_review_status,
                    date_review_reason,
                    Json(date_review_unresolved),
                    result_sha256,
                    recipe,
                    run_id,
                ),
            )
        connection.commit()
        return {
            "success": True,
            "content_version_id": content_version_id,
            "markdown_text_variant_id": markdown_text_variant_id,
            "markdown_sha256": markdown_sha256,
            "source_signature": source_signature,
            "result_sha256": result_sha256,
            "category_keys": [item["key"] for item in normalized_categories],
            "is_ai_candidate": normalized_categories[0]["key"] == "AI",
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Live enrichment write failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _version_source_projection(
    connection: Any, version_id: int, url: str, raw_sha256: str
) -> tuple[dict[str, Any], str, str | None]:
    """Resolve the latest immutable observations without arbitrating conflicting publishers."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT r.source_metadata_json FROM source_record_map r "
            "WHERE r.content_version_id = %s AND r.source_snapshot_id = ("
            "SELECT latest.source_snapshot_id FROM source_record_map latest "
            "JOIN source_snapshots ss USING (source_snapshot_id) "
            "WHERE latest.content_version_id = %s "
            "ORDER BY ss.imported_at DESC, ss.source_snapshot_id DESC LIMIT 1) "
            "ORDER BY r.source_table, r.legacy_pk_json",
            (version_id, version_id),
        )
        observations = [_load_json(row[0]) for row in cursor.fetchall()]
    nonempty = [
        row
        for row in observations
        if isinstance(row.get("source_site"), str) and row["source_site"].strip()
    ]
    candidates = nonempty or observations or [{}]
    keys = {
        resolve_source(
            connection, url=url, raw_source=row.get("source_site"), raw_sha256=raw_sha256
        )
        for row in candidates
    } - {PENDING_KEY}
    return (
        candidates[0],
        next(iter(keys)) if len(keys) == 1 else PENDING_KEY,
        source_override_key(connection, url=url, raw_sha256=raw_sha256),
    )


def content_hub_list_ai_versions(
    *,
    after_version_id: int = 0,
    limit: int = 50,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Read an ordered, hash-validated page of already-enriched AI versions for reconciliation."""
    schema = _validate_schema(schema)
    if (
        type(after_version_id) is not int
        or after_version_id < 0
        or type(limit) is not int
        or not 1 <= limit <= 200
    ):
        raise ContentHubError("AI reconciliation page is outside its bounded cursor contract")
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT v.content_version_id, v.url_value_json, v.raw_sha256, b.cas_relpath, b.byte_size, "
                "a.source_text_variant_id, a.source_markdown_sha256, a.source_primary_category, "
                "a.categories_json, a.date_facts_json, a.date_review_status, a.date_review_reason, "
                "a.date_review_unresolved_json, a.source_signature, a.result_sha256, "
                "tv.payload_value_json, bmzh.title, bmzh.summary, bmzh.category, bmzh.keywords_json, "
                "bmen.title, bmen.summary, bmen.category, bmen.keywords_json, "
                "b.availability, "
                "tv.payload_sha256, bmzh.markdown_text_variant_id, bmzh.markdown_sha256, "
                "bmen.markdown_text_variant_id, bmen.markdown_sha256 "
                "FROM article_enrichment_annotations a "
                "JOIN content_versions v USING (content_version_id) "
                "LEFT JOIN content_blobs b ON b.sha256 = v.blob_sha256 "
                "JOIN text_variants tv ON tv.text_variant_id = a.source_text_variant_id "
                " AND tv.content_version_id = a.content_version_id AND tv.field_name = 'markdown_content' "
                "JOIN bilingual_metadata bmzh ON bmzh.content_version_id = v.content_version_id AND bmzh.language_code = 'zh' "
                "JOIN bilingual_metadata bmen ON bmen.content_version_id = v.content_version_id AND bmen.language_code = 'en' "
                "WHERE v.content_version_id > %s AND v.raw_sha256 IS NOT NULL "
                "AND a.categories_json->0->>'key' = 'AI' AND a.source_primary_category = 'AI' "
                "AND a.source_markdown_sha256 = bmzh.markdown_sha256 AND bmzh.markdown_sha256 = bmen.markdown_sha256 "
                "AND a.source_text_variant_id = bmzh.markdown_text_variant_id "
                "AND bmzh.markdown_text_variant_id = bmen.markdown_text_variant_id "
                "AND NOT EXISTS (SELECT 1 FROM excluded_urls e WHERE e.url_identity_sha256 = v.url_identity_sha256) "
                "ORDER BY v.content_version_id LIMIT %s",
                (after_version_id, limit + 1),
            )
            rows = cursor.fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            versions: list[dict[str, Any]] = []
            for row in rows:
                url = _load_json(row[1])
                markdown = _load_json(row[15])
                if not isinstance(url, str) or not _HASH_RE.fullmatch(str(row[2]).strip()):
                    continue
                try:
                    markdown_sha, markdown_sha_kind = _verify_hub_markdown_binding(
                        markdown, row[15], row[25], row[6]
                    )
                except ContentHubError:
                    continue
                if (
                    int(row[26]) != int(row[5])
                    or int(row[28]) != int(row[5])
                    or str(row[27]).strip() != str(row[6]).strip()
                    or str(row[29]).strip() != str(row[6]).strip()
                ):
                    continue
                categories = row[8] if isinstance(row[8], list) else json.loads(row[8])
                keys = [str(item.get("key") or "") for item in categories if isinstance(item, dict)]
                if not keys or keys[0] != "AI" or keys[0] != str(row[7] or ""):
                    continue
                source_metadata, source_key, override = _version_source_projection(
                    connection, int(row[0]), url, str(row[2]).strip()
                )
                metadata = {
                    language: {
                        "title": row[offset],
                        "summary": row[offset + 1],
                        "category": row[offset + 2],
                        "keywords": (
                            row[offset + 3]
                            if isinstance(row[offset + 3], list)
                            else json.loads(row[offset + 3] or "[]")
                        ),
                    }
                    for language, offset in (("zh", 16), ("en", 20))
                }
                versions.append(
                    {
                        "content_version_id": int(row[0]),
                        "url": url,
                        "raw_sha256": str(row[2]).strip(),
                        "cas_relpath": row[3],
                        "byte_size": int(row[4] or 0),
                        "markdown_text_variant_id": int(row[5]),
                        "markdown_sha256": markdown_sha,
                        "hub_markdown_sha256": str(row[6]).strip().lower(),
                        "hub_markdown_sha256_kind": markdown_sha_kind,
                        "source_primary_category": str(row[7] or ""),
                        "categories": categories,
                        "date_facts": row[9] if isinstance(row[9], dict) else json.loads(row[9]),
                        "date_review_status": row[10],
                        "date_review_reason": row[11],
                        "date_review_unresolved": (
                            row[12] if isinstance(row[12], list) else json.loads(row[12])
                        ),
                        "source_signature": str(row[13]).strip(),
                        "result_sha256": str(row[14]).strip(),
                        "markdown": markdown,
                        "bilingual_metadata": metadata,
                        "source_site": source_metadata.get("source_site"),
                        **source_fields(connection, source_key),
                        "source_override_key": override,
                        **registry_identity(connection),
                        "source_registry_targets": registry_deployed_targets(connection),
                        "source_page_url": str(source_metadata.get("source_page_url") or ""),
                        "content_type": str(
                            source_metadata.get("content_type") or "application/octet-stream"
                        ),
                        "blob_availability": str(row[24] or "missing"),
                    }
                )
            cursor.execute(
                "SELECT count(*) FROM article_enrichment_annotations a "
                "WHERE a.categories_json->0->>'key' = 'AI' AND a.source_primary_category = 'AI'"
            )
            annotated_ai_count = int(cursor.fetchone()[0])
            cursor.execute(
                "SELECT count(*) FROM article_enrichment_annotations a JOIN content_versions v USING (content_version_id) "
                "WHERE a.categories_json->0->>'key' = 'AI' AND a.source_primary_category = 'AI' AND NOT EXISTS "
                "(SELECT 1 FROM excluded_urls e WHERE e.url_identity_sha256 = v.url_identity_sha256)"
            )
            eligible_ai_count = int(cursor.fetchone()[0])
            cursor.execute(
                "SELECT count(*) FROM article_enrichment_annotations a "
                "JOIN content_versions v USING (content_version_id) "
                "LEFT JOIN content_blobs b ON b.sha256 = v.blob_sha256 "
                "WHERE a.categories_json->0->>'key' = 'AI' AND a.source_primary_category = 'AI' AND (b.sha256 IS NULL OR b.availability != 'present') "
                "AND NOT EXISTS (SELECT 1 FROM excluded_urls e WHERE e.url_identity_sha256 = v.url_identity_sha256)"
            )
            missing_blob_ai_count = int(cursor.fetchone()[0])
            return {
                "success": True,
                "versions": versions,
                "has_more": has_more,
                "next_after_version_id": (
                    versions[-1]["content_version_id"] if versions else after_version_id
                ),
                "annotated_ai_count": annotated_ai_count,
                "eligible_ai_count": eligible_ai_count,
                "missing_blob_ai_count": missing_blob_ai_count,
            }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub AI reconciliation query failed") from exc
    finally:
        connection.close()


def content_hub_ai_url_versions(
    canonical_urls: list[str],
    *,
    database_url: DatabaseConfig | str | None = None,
    schema: str = HUB_SCHEMA,
) -> dict[str, list[int]]:
    """Return every eligible AI version grouped by exact URL identity."""
    schema = _validate_schema(schema)
    if (
        not isinstance(canonical_urls, list)
        or len(canonical_urls) > 200
        or any(not isinstance(url, str) or not url.strip() for url in canonical_urls)
    ):
        raise ContentHubError("AI URL identity lookup is outside its bounded URL contract")
    urls = list(dict.fromkeys(canonical_urls))
    url_hashes = [hashlib.sha256(url.encode("utf-8")).hexdigest() for url in urls]
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT v.content_version_id, v.url_value_json, v.url_identity_sha256 FROM content_versions v "
                "JOIN article_enrichment_annotations a USING (content_version_id) "
                "WHERE v.url_identity_sha256 = ANY(%s) AND a.categories_json->0->>'key' = 'AI' "
                "AND a.source_primary_category = 'AI' "
                "AND NOT EXISTS (SELECT 1 FROM excluded_urls e WHERE e.url_identity_sha256 = v.url_identity_sha256) "
                "ORDER BY v.url_identity_sha256, v.content_version_id",
                (url_hashes,),
            )
            rows = cursor.fetchall()
            url_by_hash = dict(zip(url_hashes, urls, strict=True))
            if any(_load_json(row[1]) != url_by_hash.get(str(row[2]).strip()) for row in rows):
                raise ContentHubError("AI URL identity hash does not match the exact stored URL")
            grouped = {url: [] for url in urls}
            for version_id, url_json, identity_hash in rows:
                grouped[url_by_hash[str(identity_hash).strip()]].append(int(version_id))
            return grouped
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub AI URL identity lookup failed") from exc
    finally:
        connection.close()


def _ensure_content_version(
    cursor: Any,
    *,
    url: str | None,
    raw_sha256: str | None,
    source_sha256: str,
    source_table: str,
    source_pk_json: str,
) -> int:
    url_json = _json_text(url)
    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest() if url is not None else None
    identity_key = _version_identity_key(
        url, raw_sha256, source_sha256, source_table, source_pk_json
    )
    cursor.execute(
        "INSERT INTO content_versions (url_value_json, url_identity_sha256, raw_sha256, identity_key, blob_sha256) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (url_json, url_hash, raw_sha256, identity_key, raw_sha256),
    )
    if raw_sha256 is not None and url is not None:
        cursor.execute(
            "SELECT content_version_id, url_value_json, identity_key FROM content_versions "
            "WHERE url_identity_sha256 = %s AND raw_sha256 = %s",
            (url_hash, raw_sha256),
        )
    else:
        cursor.execute(
            "SELECT content_version_id, url_value_json, identity_key FROM content_versions WHERE identity_key = %s",
            (identity_key,),
        )
    row = cursor.fetchone()
    # A content version is identified by its exact URL and raw bytes. A later
    # source snapshot may describe the same capture with different provenance;
    # that should add an observation, not manufacture a competing version.
    if row is None or row[1] != url_json:
        raise ContentHubError("Content version identity conflicts with an existing source")
    return int(row[0])


def _insert_variant(
    cursor: Any,
    *,
    snapshot_id: int,
    version_id: int,
    source_table: str,
    source_pk_json: str,
    field_name: str,
    payload: Any,
    recipe_identity: str,
    provenance: dict[str, Any],
) -> None:
    payload_json = _json_text(payload)
    payload_digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    candidates, language_code, detection = detect_language(payload, field_name)
    cursor.execute(
        "INSERT INTO text_variants (source_snapshot_id, content_version_id, source_table, source_pk_json, "
        "field_name, payload_value_json, payload_is_null, payload_sha256, language_code, "
        "language_candidates_json, language_detection_json, model_identity_json, recipe_identity_json, "
        "provenance_json) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (source_snapshot_id, source_table, source_pk_json, field_name, payload_sha256) DO NOTHING",
        (
            snapshot_id,
            version_id,
            source_table,
            source_pk_json,
            field_name,
            payload_json,
            payload is None,
            payload_digest,
            language_code,
            _json_text(candidates),
            _json_text(detection),
            _json_text("unknown"),
            _json_text(recipe_identity or "unknown"),
            _json_text(provenance),
        ),
    )


def detect_language(
    payload: Any, field_name: str
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Classify long summary/markdown text offline and retain uncertainty."""
    if field_name not in _LANGUAGE_FIELDS:
        return [], "und", {"method": "not_applicable", "seed": 0}
    if not isinstance(payload, str) or not payload.strip():
        return [], "und", {"method": "langdetect", "seed": 0, "reason": "empty_or_non_text"}
    sample = payload.strip()
    if len(sample) < 80:
        return [], "und", {"method": "langdetect", "seed": 0, "reason": "short_text"}
    if len(sample) > 6000:
        left, middle, right = (
            sample[:2500],
            sample[len(sample) // 2 - 500 : len(sample) // 2 + 500],
            sample[-2500:],
        )
        sample = left + "\n" + middle + "\n" + right
    try:
        from langdetect import DetectorFactory, detect_langs

        DetectorFactory.seed = 0
        probabilities = detect_langs(sample)
        candidates = [
            {"language": str(item.lang).lower(), "probability": round(float(item.prob), 6)}
            for item in probabilities[:5]
        ]
        version = importlib.metadata.version("langdetect")
    except Exception:
        return [], "und", {"method": "langdetect", "seed": 0, "reason": "detection_failed"}
    top = candidates[0] if candidates else None
    second = candidates[1]["probability"] if len(candidates) > 1 else 0.0
    margin = (top["probability"] - second) if top else 0.0
    detection = {
        "method": "langdetect",
        "version": version,
        "seed": 0,
        "confidence": top["probability"] if top else 0.0,
        "margin": round(margin, 6),
        "minimum_characters": 80,
        "sample_characters": len(sample),
    }
    if top is None or top["probability"] < 0.85 or margin < 0.20:
        detection["reason"] = "low_confidence_or_mixed"
        return candidates, "und", detection
    return candidates, top["language"], detection


def _manifest_row_for_source(
    row: dict[str, Any], manifest_file: dict[str, Any]
) -> tuple[str | None, int | None]:
    raw_sha256 = manifest_file["raw_sha256"]
    source_hash = _hash_source_value(row.get("sha256"))
    if source_hash is not None and source_hash != raw_sha256:
        raise ContentHubError("Source file hash changed after manifest validation")
    source_size = row.get("bytes")
    source_size = int(source_size) if source_size is not None else None
    if (
        source_size is not None
        and manifest_file["bytes"] is not None
        and source_size != manifest_file["bytes"]
    ):
        raise ContentHubError("Source file size changed after manifest validation")
    return raw_sha256, source_size


def import_content_snapshot(
    source_path: str | Path,
    manifest_path: str | Path,
    artifact_root: str | Path,
    data_root: str | Path,
    database_url: DatabaseConfig | str | None = None,
    *,
    schema: str = HUB_SCHEMA,
    expected_source_name: str | None = None,
) -> dict[str, Any]:
    """Verify and append one complete SQLite v16 content projection atomically."""
    schema = _validate_schema(schema)
    source_path = Path(source_path).expanduser().resolve()
    manifest_path = Path(manifest_path).expanduser().resolve()
    artifact_root = Path(artifact_root).expanduser().resolve()
    data_root = Path(data_root).expanduser().resolve()
    manifest = _validate_manifest(manifest_path, artifact_root)
    if expected_source_name is not None and expected_source_name != manifest.source_name:
        raise ContentHubError("Requested source name does not match the artifact manifest")
    verified_artifacts = _verify_artifacts(manifest, artifact_root)
    source, table_columns, table_counts, source_stat = _open_source_snapshot(source_path, manifest)
    pg: psycopg2.extensions.connection | None = None
    try:
        pg = _connect(database_url)
        with pg.cursor() as cursor:
            applied = _applied_migrations(cursor, schema)
            if max(applied, default=0) < HUB_SCHEMA_VERSION:
                raise ContentHubError(
                    "Content hub schema must be applied before importing a source"
                )
            _set_search_path(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:import:{schema}",),
            )
            cursor.execute(
                "SELECT source_snapshot_id, snapshot_sha256, snapshot_bytes, manifest_sha256, staging_database_name "
                "FROM source_snapshots WHERE source_name = %s FOR UPDATE",
                (manifest.source_name,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                if str(existing[1]) != manifest.snapshot_sha256:
                    raise ContentHubError(
                        "Source name is already bound to a different SQLite snapshot"
                    )
                if (
                    int(existing[2]) != manifest.snapshot_bytes
                    or str(existing[3]) != manifest.manifest_sha256
                    or existing[4] != manifest.staging_database_name
                ):
                    raise ContentHubError("Existing source snapshot conflicts with this manifest")
                _verify_import_counts(
                    cursor,
                    int(existing[0]),
                    table_counts,
                    table_columns,
                    len(manifest.files),
                    len(manifest.indexes),
                )
                pg.commit()
                result = _import_result(
                    manifest,
                    already_imported=True,
                    table_counts=table_counts,
                    file_count=len(manifest.files),
                    index_count=len(manifest.indexes),
                )
                _write_import_receipt(data_root, result)
                return result

            cursor.execute(
                "INSERT INTO source_snapshots (source_name, snapshot_sha256, snapshot_bytes, sqlite_user_version, "
                "manifest_sha256, staging_database_name, staging_snapshot_sha256) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING source_snapshot_id",
                (
                    manifest.source_name,
                    manifest.snapshot_sha256,
                    manifest.snapshot_bytes,
                    CURRENT_SQLITE_SCHEMA_VERSION,
                    manifest.manifest_sha256,
                    manifest.staging_database_name,
                    manifest.staging_snapshot_sha256,
                ),
            )
            snapshot_id = int(cursor.fetchone()[0])
            cursor.executemany(
                "INSERT INTO source_table_counts (source_snapshot_id, table_name, row_count) VALUES (%s, %s, %s)",
                [(snapshot_id, table, count) for table, count in sorted(table_counts.items())],
            )
            for entry in manifest.files:
                raw_sha256 = entry["raw_sha256"]
                if raw_sha256 is None:
                    continue
                artifact = verified_artifacts.get(raw_sha256)
                global_state = "present" if artifact else "missing"
                size = artifact["size"] if artifact else entry["bytes"]
                relpath = (
                    artifact["relpath"] if artifact else f"cas/sha256/{raw_sha256[:2]}/{raw_sha256}"
                )
                _ensure_blob(
                    cursor,
                    raw_sha256,
                    byte_size=size,
                    availability=global_state,
                    cas_relpath=relpath,
                )

            file_entries = {entry["legacy_id"]: entry for entry in manifest.files}
            file_columns = table_columns["files"]
            file_pk_info = source.execute('PRAGMA table_info("files")').fetchall()
            file_pk = [
                str(row[1]) for row in sorted(file_pk_info, key=lambda item: int(item[5])) if row[5]
            ]
            if file_pk != ["id"]:
                raise ContentHubError("SQLite files primary key is not the supported v16 identity")
            for rowid, row in _typed_source_rows(source, "files", file_columns, file_pk):
                legacy_id = int(row["id"])
                manifest_file = file_entries.get(legacy_id)
                if manifest_file is None:
                    raise ContentHubError(
                        "SQLite source file was not present in the validated manifest"
                    )
                raw_sha256, source_size = _manifest_row_for_source(row, manifest_file)
                _, source_pk_json = _primary_key_values(row, "files", rowid)
                url = row.get("url")
                if url is not None and not isinstance(url, str):
                    raise ContentHubError("SQLite file URL is not source text")
                if raw_sha256 is not None and raw_sha256 not in verified_artifacts:
                    _ensure_blob(
                        cursor,
                        raw_sha256,
                        byte_size=(
                            manifest_file["bytes"]
                            if manifest_file["bytes"] is not None
                            else source_size
                        ),
                        availability="missing",
                        cas_relpath=f"cas/sha256/{raw_sha256[:2]}/{raw_sha256}",
                    )
                version_id = _ensure_content_version(
                    cursor,
                    url=url,
                    raw_sha256=raw_sha256,
                    source_sha256=manifest.snapshot_sha256,
                    source_table="files",
                    source_pk_json=source_pk_json,
                )
                cursor.execute(
                    "INSERT INTO source_file_observations (source_snapshot_id, legacy_file_id, content_version_id, "
                    "file_url_json, raw_sha256, source_byte_size, artifact_byte_size, deleted_at_json, availability, "
                    "cas_relpath, verified_sha256, legacy_metadata_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        snapshot_id,
                        str(legacy_id),
                        version_id,
                        _json_text(url),
                        raw_sha256,
                        source_size,
                        verified_artifacts.get(raw_sha256, {}).get("size"),
                        _json_text(row.get("deleted_at")),
                        manifest_file["state"],
                        manifest_file["cas_relpath"],
                        manifest_file["verified_sha256"],
                        _json_text(row),
                    ),
                )
                cursor.execute(
                    "INSERT INTO source_record_map (source_snapshot_id, source_table, legacy_pk_json, "
                    "content_version_id, source_metadata_json) VALUES (%s, 'files', %s, %s, %s)",
                    (
                        snapshot_id,
                        source_pk_json,
                        version_id,
                        _json_text(_source_metadata(row, "files")),
                    ),
                )
                _import_text_fields(
                    cursor,
                    snapshot_id=snapshot_id,
                    version_id=version_id,
                    table="files",
                    source_pk_json=source_pk_json,
                    row=row,
                    table_columns=file_columns,
                )

            catalog_columns = table_columns["catalog_items"]
            catalog_pk_info = source.execute('PRAGMA table_info("catalog_items")').fetchall()
            catalog_pk = [
                str(row[1])
                for row in sorted(catalog_pk_info, key=lambda item: int(item[5]))
                if row[5]
            ]
            if catalog_pk != ["file_url"]:
                raise ContentHubError(
                    "SQLite catalog_items primary key is not the supported v16 identity"
                )
            for rowid, row in _typed_source_rows(
                source, "catalog_items", catalog_columns, catalog_pk
            ):
                _, source_pk_json = _primary_key_values(row, "catalog_items", rowid)
                url = row.get("file_url")
                if url is not None and not isinstance(url, str):
                    raise ContentHubError("SQLite catalog URL is not source text")
                raw_sha256 = _hash_source_value(row.get("sha256"))
                if raw_sha256 is None:
                    raw_sha256 = _hash_source_value(row.get("file_sha256"))
                if raw_sha256 is not None:
                    _ensure_blob(
                        cursor,
                        raw_sha256,
                        byte_size=None,
                        availability="missing",
                        cas_relpath=f"cas/sha256/{raw_sha256[:2]}/{raw_sha256}",
                    )
                version_id = _ensure_content_version(
                    cursor,
                    url=url,
                    raw_sha256=raw_sha256,
                    source_sha256=manifest.snapshot_sha256,
                    source_table="catalog_items",
                    source_pk_json=source_pk_json,
                )
                cursor.execute(
                    "INSERT INTO source_record_map (source_snapshot_id, source_table, legacy_pk_json, "
                    "content_version_id, source_metadata_json) VALUES (%s, 'catalog_items', %s, %s, %s)",
                    (
                        snapshot_id,
                        source_pk_json,
                        version_id,
                        _json_text(_source_metadata(row, "catalog_items")),
                    ),
                )
                recipe = str(row.get("pipeline_version") or row.get("catalog_version") or "unknown")
                provenance = {
                    name: row.get(name)
                    for name in (
                        "sha256",
                        "file_sha256",
                        "pipeline_version",
                        "catalog_version",
                        "processed_at",
                        "status",
                        "updated_at",
                    )
                    if name in row
                }
                _import_text_fields(
                    cursor,
                    snapshot_id=snapshot_id,
                    version_id=version_id,
                    table="catalog_items",
                    source_pk_json=source_pk_json,
                    row=row,
                    table_columns=catalog_columns,
                    recipe_identity=recipe,
                    provenance=provenance,
                )

            for entry in manifest.indexes:
                identity = entry["embedding_identity"]
                cursor.execute(
                    "INSERT INTO legacy_index_artifacts (source_snapshot_id, legacy_kb_id_json, artifact_kind, "
                    "source_path_json, artifact_relpath, sha256, byte_size, availability, embedding_provider_json, "
                    "embedding_model_json, embedding_dimension, profile_id_json, source_metadata_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        snapshot_id,
                        _json_text(entry["legacy_kb_id"]),
                        entry["artifact_kind"],
                        _json_text(entry["source_path"]),
                        entry["artifact_relpath"],
                        entry["sha256"],
                        entry["bytes"],
                        entry["state"],
                        _json_text(identity["provider"]),
                        _json_text(identity["model"]),
                        identity["dimension"],
                        _json_text(identity["profile_id"]),
                        _json_text(entry["source_metadata"]),
                    ),
                )

            _verify_import_counts(
                cursor,
                snapshot_id,
                table_counts,
                table_columns,
                len(manifest.files),
                len(manifest.indexes),
            )
            after_sha, after_size, after_stat = _source_sha256(source_path)
            if (
                after_sha != manifest.snapshot_sha256
                or after_size != manifest.snapshot_bytes
                or after_stat != source_stat
            ):
                raise ContentHubError(
                    "SQLite source changed while the content hub import was running"
                )
        pg.commit()
    except Exception:
        pg.rollback()
        raise
    finally:
        source.close()
        if pg is not None:
            pg.close()

    result = _import_result(
        manifest,
        already_imported=False,
        table_counts=table_counts,
        file_count=len(manifest.files),
        index_count=len(manifest.indexes),
    )
    _write_import_receipt(data_root, result)
    return result


def _import_text_fields(
    cursor: Any,
    *,
    snapshot_id: int,
    version_id: int,
    table: str,
    source_pk_json: str,
    row: dict[str, Any],
    table_columns: list[str],
    recipe_identity: str = "unknown",
    provenance: dict[str, Any] | None = None,
) -> None:
    provenance = provenance or {}
    for field_name in _CONTENT_FIELDS:
        if field_name not in table_columns:
            continue
        _insert_variant(
            cursor,
            snapshot_id=snapshot_id,
            version_id=version_id,
            source_table=table,
            source_pk_json=source_pk_json,
            field_name=field_name,
            payload=row.get(field_name),
            recipe_identity=recipe_identity,
            provenance=provenance,
        )


def _verify_import_counts(
    cursor: Any,
    snapshot_id: int,
    table_counts: dict[str, int],
    table_columns: dict[str, list[str]],
    file_count: int,
    index_count: int,
) -> None:
    cursor.execute(
        "SELECT table_name, row_count FROM source_table_counts WHERE source_snapshot_id = %s",
        (snapshot_id,),
    )
    recorded_counts = {str(table): int(count) for table, count in cursor.fetchall()}
    if recorded_counts != table_counts:
        raise ContentHubError("Imported source table counts do not match the SQLite snapshot")
    cursor.execute(
        "SELECT COUNT(*) FROM source_file_observations WHERE source_snapshot_id = %s",
        (snapshot_id,),
    )
    if int(cursor.fetchone()[0]) != file_count:
        raise ContentHubError("Imported file observation count does not match the source snapshot")
    cursor.execute(
        "SELECT source_table, COUNT(*) FROM source_record_map WHERE source_snapshot_id = %s "
        "GROUP BY source_table",
        (snapshot_id,),
    )
    record_counts = {str(table): int(count) for table, count in cursor.fetchall()}
    expected_record_counts = {
        table: table_counts[table] for table in ("files", "catalog_items") if table in table_counts
    }
    if record_counts != expected_record_counts:
        raise ContentHubError("Imported content crosswalk count does not match the source snapshot")

    expected_variants = sum(
        table_counts.get(table, 0)
        * sum(field_name in table_columns.get(table, []) for field_name in _CONTENT_FIELDS)
        for table in ("files", "catalog_items")
    )
    cursor.execute(
        "SELECT COUNT(*) FROM text_variants WHERE source_snapshot_id = %s", (snapshot_id,)
    )
    if int(cursor.fetchone()[0]) != expected_variants:
        raise ContentHubError("Imported text variant count does not match the source snapshot")

    cursor.execute(
        "SELECT COUNT(*) FROM legacy_index_artifacts WHERE source_snapshot_id = %s", (snapshot_id,)
    )
    if int(cursor.fetchone()[0]) != index_count:
        raise ContentHubError("Imported index artifact count does not match the source manifest")


def _import_result(
    manifest: ValidatedManifest,
    *,
    already_imported: bool,
    table_counts: dict[str, int],
    file_count: int,
    index_count: int,
) -> dict[str, Any]:
    return {
        "success": True,
        "source_name": manifest.source_name,
        "snapshot_sha256": manifest.snapshot_sha256,
        "manifest_sha256": manifest.manifest_sha256,
        "already_imported": already_imported,
        "table_count": len(table_counts),
        "table_counts": table_counts,
        "file_observation_count": file_count,
        "legacy_index_artifact_count": index_count,
    }


def _validate_bilingual_metadata_input(path: str | Path) -> list[dict[str, Any]]:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContentHubError("Bilingual metadata input is not readable UTF-8 JSON") from exc
    if (
        not isinstance(document, dict)
        or document.get("format") != "ai_actuarial.content_hub.generated_metadata"
        or type(document.get("version")) is not int
        or document["version"] != 1
        or set(document) != {"format", "version", "items"}
    ):
        raise ContentHubError("Bilingual metadata input format or version is not supported")
    items = document["items"]
    if not isinstance(items, list) or not items:
        raise ContentHubError("Bilingual metadata input must contain a nonempty items array")

    from .catalog import CATEGORY_RULES

    allowed_categories = {"Other", *(CATEGORY_RULES or {}).keys()}
    required = {
        "content_version_id",
        "language_code",
        "markdown_text_variant_id",
        "markdown_sha256",
        "title",
        "summary",
        "category",
        "keywords",
        "recipe",
        "author",
    }
    normalized: dict[tuple[int, str], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != required:
            raise ContentHubError("Bilingual metadata item fields are invalid")
        version_id = item["content_version_id"]
        variant_id = item["markdown_text_variant_id"]
        language = item["language_code"]
        if type(version_id) is not int or version_id <= 0:
            raise ContentHubError(
                "Bilingual metadata content_version_id must be a positive integer"
            )
        if type(variant_id) is not int or variant_id <= 0:
            raise ContentHubError(
                "Bilingual metadata markdown_text_variant_id must be a positive integer"
            )
        if not isinstance(language, str) or language not in {"zh", "en"}:
            raise ContentHubError("Bilingual metadata language_code must be zh or en")
        digest = item["markdown_sha256"]
        if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
            raise ContentHubError("Bilingual metadata markdown_sha256 is invalid")
        fields: dict[str, str] = {}
        for field in ("title", "summary", "category", "recipe", "author"):
            value = item[field]
            if not isinstance(value, str) or not value.strip():
                raise ContentHubError(f"Bilingual metadata {field} must be nonempty text")
            fields[field] = value.strip()
        if fields["category"] not in allowed_categories:
            raise ContentHubError("Bilingual metadata category is not in the configured taxonomy")
        keywords = item["keywords"]
        if not isinstance(keywords, list) or not keywords:
            raise ContentHubError("Bilingual metadata keywords must be a nonempty array")
        clean_keywords: list[str] = []
        seen_keywords: set[str] = set()
        for keyword in keywords:
            if not isinstance(keyword, str) or not keyword.strip():
                raise ContentHubError("Bilingual metadata keywords must contain nonempty text")
            value = keyword.strip()
            if value.casefold() not in seen_keywords:
                clean_keywords.append(value)
                seen_keywords.add(value.casefold())
        record = {
            "content_version_id": version_id,
            "language_code": language,
            "markdown_text_variant_id": variant_id,
            "markdown_sha256": digest,
            **fields,
            "keywords": clean_keywords,
        }
        key = (version_id, language)
        previous = normalized.get(key)
        if previous is not None and previous != record:
            raise ContentHubError("Bilingual metadata input has conflicting duplicate records")
        normalized[key] = record
    records = list(normalized.values())
    categories_by_version: dict[int, set[str]] = {}
    for record in records:
        categories_by_version.setdefault(record["content_version_id"], set()).add(
            record["category"]
        )
    if any(len(categories) > 1 for categories in categories_by_version.values()):
        raise ContentHubError(
            "Bilingual metadata languages for one content version must share a canonical category"
        )
    return records


def import_bilingual_metadata(
    input_path: str | Path,
    database_url: DatabaseConfig | str | None = None,
    *,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Import generated zh/en metadata without changing source-attributed rows."""
    schema = _validate_schema(schema)
    records = _validate_bilingual_metadata_input(input_path)
    connection = _connect(database_url)
    inserted = filled = unchanged = 0
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"content_hub:bilingual_metadata:{schema}",),
            )
            locked_versions: set[int] = set()
            for record in records:
                version_id = record["content_version_id"]
                if version_id not in locked_versions:
                    cursor.execute(
                        "SELECT 1 FROM content_versions WHERE content_version_id = %s FOR UPDATE",
                        (version_id,),
                    )
                    if cursor.fetchone() is None:
                        raise ContentHubError(
                            "Bilingual metadata references an unknown content version"
                        )
                    locked_versions.add(version_id)
                cursor.execute(
                    "SELECT payload_value_json, payload_is_null, payload_sha256 "
                    "FROM text_variants WHERE text_variant_id = %s AND content_version_id = %s "
                    "AND field_name = 'markdown_content'",
                    (record["markdown_text_variant_id"], record["content_version_id"]),
                )
                markdown = cursor.fetchone()
                if markdown is None:
                    raise ContentHubError(
                        "Bilingual metadata Markdown variant does not match its content version"
                    )
                markdown_value = _load_json(markdown[0])
                if (
                    bool(markdown[1])
                    or not isinstance(markdown_value, str)
                    or not markdown_value.strip()
                    or str(markdown[2]).strip() != record["markdown_sha256"]
                ):
                    raise ContentHubError(
                        "Bilingual metadata Markdown digest does not match stored content"
                    )

            categories_by_version: dict[int, set[str]] = {}
            for record in records:
                categories_by_version.setdefault(record["content_version_id"], set()).add(
                    record["category"]
                )
            for version_id, incoming_categories in categories_by_version.items():
                if len(incoming_categories) != 1:
                    raise ContentHubError(
                        "Bilingual metadata languages for one content version must share a canonical category"
                    )
                incoming_category = next(iter(incoming_categories))
                cursor.execute(
                    "SELECT language_code, category FROM bilingual_metadata "
                    "WHERE content_version_id = %s FOR UPDATE",
                    (version_id,),
                )
                existing_categories = {
                    str(row[1]).strip()
                    for row in cursor.fetchall()
                    if isinstance(row[1], str) and row[1].strip()
                }
                if len(existing_categories) > 1 or any(
                    category != incoming_category for category in existing_categories
                ):
                    raise ContentHubError(
                        "Bilingual metadata category conflicts with an existing language package"
                    )

            for record in records:
                key = (record["content_version_id"], record["language_code"])
                cursor.execute(
                    "SELECT markdown_text_variant_id, markdown_sha256, title, summary, category, "
                    "keywords_json, provenance_json FROM bilingual_metadata "
                    "WHERE content_version_id = %s AND language_code = %s FOR UPDATE",
                    key,
                )
                existing = cursor.fetchone()
                if existing is None:
                    provenance = [
                        {
                            "recipe": record["recipe"],
                            "author": record["author"],
                            "fields": ["title", "summary", "category", "keywords"],
                        }
                    ]
                    cursor.execute(
                        "INSERT INTO bilingual_metadata (content_version_id, language_code, "
                        "markdown_text_variant_id, markdown_sha256, title, summary, category, "
                        "keywords_json, provenance_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            *key,
                            record["markdown_text_variant_id"],
                            record["markdown_sha256"],
                            record["title"],
                            record["summary"],
                            record["category"],
                            Json(record["keywords"]),
                            Json(provenance),
                        ),
                    )
                    inserted += 1
                    continue

                if (
                    int(existing[0]) != record["markdown_text_variant_id"]
                    or str(existing[1]).strip() != record["markdown_sha256"]
                ):
                    raise ContentHubError(
                        "Existing bilingual metadata is bound to a different Markdown variant"
                    )
                current = {
                    "title": existing[2],
                    "summary": existing[3],
                    "category": existing[4],
                    "keywords": existing[5],
                }
                merged = dict(current)
                filled_fields = []
                for field in ("title", "summary", "category", "keywords"):
                    if not current[field]:
                        merged[field] = record[field]
                        filled_fields.append(field)
                if not filled_fields:
                    unchanged += 1
                    continue
                provenance = list(existing[6])
                provenance.append(
                    {
                        "recipe": record["recipe"],
                        "author": record["author"],
                        "fields": filled_fields,
                    }
                )
                cursor.execute(
                    "UPDATE bilingual_metadata SET title = %s, summary = %s, category = %s, "
                    "keywords_json = %s, provenance_json = %s, updated_at = CURRENT_TIMESTAMP "
                    "WHERE content_version_id = %s AND language_code = %s",
                    (
                        merged["title"],
                        merged["summary"],
                        merged["category"],
                        Json(merged["keywords"]),
                        Json(provenance),
                        *key,
                    ),
                )
                filled += 1
        connection.commit()
        return {
            "success": True,
            "schema": schema,
            "item_count": len(records),
            "inserted_count": inserted,
            "filled_count": filled,
            "unchanged_count": unchanged,
        }
    except psycopg2.Error as exc:
        connection.rollback()
        raise ContentHubError("Bilingual metadata import failed") from exc
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _write_import_receipt(data_root: Path, result: dict[str, Any]) -> None:
    receipt_root = data_root / "content-hub" / "import-receipts" / result["source_name"]
    destination = receipt_root / f"{result['snapshot_sha256']}.json"
    temporary = destination.with_suffix(".json.tmp")
    canonical_result = {**result, "already_imported": False}
    payload = _json_text(canonical_result) + "\n"
    try:
        receipt_root.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            existing = destination.read_text(encoding="utf-8")
            if existing != payload:
                raise ContentHubError("Existing import receipt conflicts with the source snapshot")
            return
        temporary.write_text(payload, encoding="utf-8", newline="\n")
        temporary.replace(destination)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise ContentHubError("Could not write the sanitized content hub import receipt") from exc


def _require_current_schema(cursor: Any, schema: str) -> None:
    applied = _applied_migrations(cursor, schema)
    if max(applied, default=0) < HUB_SCHEMA_VERSION:
        raise ContentHubError("Content hub schema must be applied before querying it")
    _set_search_path(cursor, schema)


def content_hub_status(
    database_url: DatabaseConfig | str | None = None, *, schema: str = HUB_SCHEMA
) -> dict[str, Any]:
    schema = _validate_schema(schema)
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT source_name, snapshot_sha256, manifest_sha256, sqlite_user_version, "
                "staging_database_name, imported_at, source_kind FROM source_snapshots ORDER BY source_name"
            )
            sources = [
                {
                    "source_name": row[0],
                    "snapshot_sha256": str(row[1]).strip(),
                    "manifest_sha256": str(row[2]).strip(),
                    "sqlite_user_version": int(row[3]) if row[3] is not None else None,
                    "source_kind": str(row[6]),
                    "staging_database_name": row[4],
                    "imported_at": row[5].isoformat(),
                }
                for row in cursor.fetchall()
            ]
            cursor.execute("SELECT COUNT(*) FROM content_versions")
            version_count = int(cursor.fetchone()[0])
            cursor.execute("SELECT availability, COUNT(*) FROM content_blobs GROUP BY availability")
            blob_counts = {str(state): int(count) for state, count in cursor.fetchall()}
            cursor.execute("SELECT COUNT(*) FROM source_file_observations")
            file_observations = int(cursor.fetchone()[0])
            cursor.execute(
                "SELECT availability, COUNT(*) FROM source_file_observations GROUP BY availability"
            )
            file_states = {str(state): int(count) for state, count in cursor.fetchall()}
            cursor.execute("SELECT COUNT(*) FROM source_record_map")
            source_records = int(cursor.fetchone()[0])
            cursor.execute("SELECT COUNT(*) FROM text_variants")
            text_variants = int(cursor.fetchone()[0])
            cursor.execute(
                "SELECT language_code, COUNT(*) FROM bilingual_metadata GROUP BY language_code"
            )
            metadata_counts = {str(language): int(count) for language, count in cursor.fetchall()}
            cursor.execute(
                "SELECT availability, COUNT(*) FROM legacy_index_artifacts GROUP BY availability"
            )
            index_states = {str(state): int(count) for state, count in cursor.fetchall()}
            return {
                "success": True,
                "schema": schema,
                "schema_version": HUB_SCHEMA_VERSION,
                "source_count": len(sources),
                "source_kind_counts": {
                    kind: sum(source["source_kind"] == kind for source in sources)
                    for kind in ("sqlite_v16", "live_capture")
                },
                "sources": sources,
                "content_version_count": version_count,
                "content_blob_counts": {
                    state: blob_counts.get(state, 0) for state in ("present", "missing")
                },
                "source_file_observation_count": file_observations,
                "source_file_observation_counts": {
                    state: file_states.get(state, 0) for state in ("present", "missing")
                },
                "source_record_count": source_records,
                "text_variant_count": text_variants,
                "bilingual_metadata_count": sum(metadata_counts.values()),
                "bilingual_metadata_by_language": {
                    language: metadata_counts.get(language, 0) for language in ("zh", "en")
                },
                "legacy_index_artifact_counts": {
                    state: index_states.get(state, 0) for state in ("present", "missing")
                },
            }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub status query failed") from exc
    finally:
        connection.close()


def _load_json(value: str) -> Any:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ContentHubError("Stored content hub JSON text is invalid") from exc


def content_hub_show_url(
    url: str,
    database_url: DatabaseConfig | str | None = None,
    *,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Return every exact URL/hash version and source-attributed text variant."""
    if not isinstance(url, str):
        raise ContentHubError("URL must be source text")
    schema = _validate_schema(schema)
    url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT content_version_id, url_value_json, raw_sha256, blob_sha256 "
                "FROM content_versions WHERE url_identity_sha256 = %s ORDER BY raw_sha256 NULLS FIRST, "
                "content_version_id",
                (url_digest,),
            )
            versions = []
            for version_id, url_json, raw_sha256, blob_sha256 in cursor.fetchall():
                stored_url = _load_json(url_json)
                if stored_url != url:
                    raise ContentHubError("Stored URL digest conflicts with its source value")
                versions.append(
                    {
                        "content_version_id": int(version_id),
                        "url": stored_url,
                        "raw_sha256": str(raw_sha256).strip() if raw_sha256 else None,
                        "blob_sha256": str(blob_sha256).strip() if blob_sha256 else None,
                        "bilingual_metadata": {},
                    }
                )
            version_ids = [item["content_version_id"] for item in versions]
            versions_by_id = {item["content_version_id"]: item for item in versions}
            variants: list[dict[str, Any]] = []
            observations: list[dict[str, Any]] = []
            if version_ids:
                cursor.execute(
                    "SELECT s.source_name, r.source_table, r.legacy_pk_json, r.source_metadata_json "
                    "FROM source_record_map r JOIN source_snapshots s USING (source_snapshot_id) "
                    "WHERE r.content_version_id = ANY(%s) "
                    "ORDER BY s.source_name, r.source_table, r.legacy_pk_json",
                    (version_ids,),
                )
                source_records = [
                    {
                        "source_name": row[0],
                        "source_table": row[1],
                        "source_primary_key": _load_json(row[2]),
                        "source_metadata": _load_json(row[3]),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    "SELECT s.source_name, o.legacy_file_id, o.raw_sha256, o.source_byte_size, "
                    "o.artifact_byte_size, o.deleted_at_json, o.availability, o.cas_relpath, "
                    "o.verified_sha256, o.legacy_metadata_json "
                    "FROM source_file_observations o JOIN source_snapshots s USING (source_snapshot_id) "
                    "WHERE o.content_version_id = ANY(%s) ORDER BY s.source_name, o.legacy_file_id",
                    (version_ids,),
                )
                observations = [
                    {
                        "source_name": row[0],
                        "legacy_file_id": row[1],
                        "raw_sha256": str(row[2]).strip() if row[2] else None,
                        "source_byte_size": row[3],
                        "artifact_byte_size": row[4],
                        "deleted_at": _load_json(row[5]),
                        "availability": row[6],
                        "cas_relpath": row[7],
                        "verified_sha256": str(row[8]).strip() if row[8] else None,
                        "legacy_metadata": _load_json(row[9]),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    "SELECT v.text_variant_id, s.source_name, v.source_table, v.source_pk_json, v.field_name, "
                    "v.payload_value_json, v.payload_is_null, v.payload_sha256, v.language_code, "
                    "v.language_candidates_json, v.language_detection_json, v.model_identity_json, "
                    "v.recipe_identity_json, v.provenance_json "
                    "FROM text_variants v JOIN source_snapshots s USING (source_snapshot_id) "
                    "WHERE v.content_version_id = ANY(%s) "
                    "ORDER BY s.source_name, v.source_table, v.source_pk_json, v.field_name, v.payload_sha256",
                    (version_ids,),
                )
                variants = [
                    {
                        "text_variant_id": int(row[0]),
                        "source_name": row[1],
                        "source_table": row[2],
                        "source_primary_key": _load_json(row[3]),
                        "field_name": row[4],
                        "value": _load_json(row[5]),
                        "is_null": bool(row[6]),
                        "payload_sha256": str(row[7]).strip(),
                        "language": row[8],
                        "language_candidates": _load_json(row[9]),
                        "language_detection": _load_json(row[10]),
                        "model_identity": _load_json(row[11]),
                        "recipe_identity": _load_json(row[12]),
                        "provenance": _load_json(row[13]),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    "SELECT content_version_id, language_code, markdown_text_variant_id, "
                    "markdown_sha256, title, summary, category, keywords_json, provenance_json, "
                    "created_at, updated_at FROM bilingual_metadata "
                    "WHERE content_version_id = ANY(%s) ORDER BY content_version_id, language_code",
                    (version_ids,),
                )
                for row in cursor.fetchall():
                    versions_by_id[int(row[0])]["bilingual_metadata"][row[1]] = {
                        "markdown_text_variant_id": int(row[2]),
                        "markdown_sha256": str(row[3]).strip(),
                        "title": row[4],
                        "summary": row[5],
                        "category": row[6],
                        "keywords": row[7],
                        "provenance": row[8],
                        "created_at": row[9].isoformat(),
                        "updated_at": row[10].isoformat(),
                    }
            return {
                "success": True,
                "url": url,
                "versions": versions,
                "source_records": source_records if version_ids else [],
                "source_file_observations": observations,
                "text_variants": variants,
            }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub URL query failed") from exc
    finally:
        connection.close()


def stage_original_derivative(
    url, raw_sha256, version_id, before, markdown, recipe, database_url, *, schema=HUB_SCHEMA
):
    """Stage Markdown against the preceding capture without writing a new original observation."""
    from .rights_hub import require_derivative

    digest = hashlib.sha256(_json_text(markdown).encode("utf-8")).hexdigest()
    with closing(_connect(database_url)) as connection, connection.cursor() as cursor:
        _require_current_schema(cursor, _validate_schema(schema))
        require_derivative(cursor, schema, version_id)
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"content_hub:live_enrichment:{schema}:{version_id}",),
        )
        if _locked_derivative_binding(cursor, version_id) != before:
            raise ContentHubError("Exact derivative preview no longer matches the Hub binding")
        prior_variant = before["markdown_text_variant_id"]
        cursor.execute(
            "SELECT t.source_snapshot_id,t.source_table,t.source_pk_json "
            "FROM content_versions v JOIN text_variants t USING (content_version_id) "
            "WHERE v.content_version_id = %s AND v.url_value_json = %s AND v.raw_sha256 = %s "
            "AND t.text_variant_id = %s AND t.field_name = 'markdown_content' AND NOT t.payload_is_null",
            (version_id, _json_text(url), raw_sha256, prior_variant),
        )
        origin = cursor.fetchone()
        if not origin:
            raise ContentHubError(
                "Exact derivative does not match the prior original and Markdown variant"
            )
        snapshot, table, pk = origin
        _insert_variant(
            cursor,
            snapshot_id=snapshot,
            version_id=version_id,
            source_table=table,
            source_pk_json=pk,
            field_name="markdown_content",
            payload=markdown,
            recipe_identity=recipe,
            provenance={
                "original_derivative": True,
                "prior_variant_id": prior_variant,
                "raw_sha256": raw_sha256,
            },
        )
        cursor.execute(
            "SELECT text_variant_id,provenance_json FROM text_variants "
            "WHERE content_version_id=%s AND source_snapshot_id=%s AND source_table=%s AND source_pk_json=%s "
            "AND field_name='markdown_content' AND payload_sha256=%s",
            (version_id, snapshot, table, pk, digest),
        )
        variant_id, provenance = cursor.fetchone()
        if not isinstance((origin_proof := _load_json(provenance)), dict) or not origin_proof.get(
            "original_derivative"
        ):
            raise ContentHubError("Candidate is already stored under different Markdown provenance")
        connection.commit()
        return int(variant_id)


def content_hub_read_version(
    url: str,
    raw_sha256: str,
    database_url: DatabaseConfig | str | None = None,
    *,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any] | None:
    """Read one exact URL/raw-byte version and its verified reusable enrichment."""
    if not isinstance(url, str) or not url.strip() or not _HASH_RE.fullmatch(str(raw_sha256)):
        raise ContentHubError("Exact URL and lowercase raw SHA-256 are required")
    schema = _validate_schema(schema)
    url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    connection = _connect(database_url)
    try:
        with connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT content_version_id, url_value_json, raw_sha256, blob_sha256 "
                "FROM content_versions WHERE url_identity_sha256 = %s AND raw_sha256 = %s",
                (url_digest, raw_sha256),
            )
            version = cursor.fetchone()
            if version is None:
                return None
            version_id, url_value, stored_sha, blob_sha = version
            if _load_json(url_value) != url or str(stored_sha).strip() != raw_sha256:
                raise ContentHubError("Stored URL/raw hash identity conflicts with its source")
            cursor.execute(
                "SELECT text_variant_id, payload_value_json, payload_is_null, provenance_json, payload_sha256 "
                "FROM text_variants WHERE content_version_id = %s AND field_name = 'markdown_content' "
                "ORDER BY text_variant_id DESC",
                (version_id,),
            )
            variants = cursor.fetchall()
            cursor.execute(
                "SELECT source_text_variant_id, source_markdown_sha256, source_primary_category, "
                "categories_json, date_facts_json, date_review_status, date_review_reason, "
                "date_review_unresolved_json, source_signature, result_sha256 "
                "FROM article_enrichment_annotations WHERE content_version_id = %s",
                (version_id,),
            )
            annotation = cursor.fetchone()
            selected = None
            hub_markdown_sha = None
            hub_markdown_sha_kind = None
            if annotation is not None:
                selected = next(
                    (row for row in variants if int(row[0]) == int(annotation[0])), None
                )
                if selected is None or bool(selected[2]):
                    raise ContentHubError("Stored enrichment Markdown binding is missing")
                markdown = _load_json(selected[1])
                hub_markdown_sha = str(annotation[1]).strip()
                markdown_sha, hub_markdown_sha_kind = _verify_hub_markdown_binding(
                    markdown, selected[1], selected[4], hub_markdown_sha
                )
            else:
                selected = next((row for row in variants if not bool(row[2])), None)
                markdown = _load_json(selected[1]) if selected else None
                markdown_sha = (
                    hashlib.sha256(markdown.encode("utf-8")).hexdigest()
                    if isinstance(markdown, str)
                    else None
                )
            null_markdown_variant = next((row for row in variants if bool(row[2])), None)
            extraction_status = "available" if selected else "missing"
            if selected is None and null_markdown_variant is not None:
                provenance = _load_json(null_markdown_variant[3])
                if isinstance(provenance, dict) and isinstance(
                    provenance.get("extraction_status"), str
                ):
                    extraction_status = provenance["extraction_status"]
            bilingual: dict[str, dict[str, Any]] = {}
            if selected is not None:
                cursor.execute(
                    "SELECT language_code, markdown_text_variant_id, markdown_sha256, title, summary, "
                    "category, keywords_json FROM bilingual_metadata WHERE content_version_id = %s",
                    (version_id,),
                )
                for row in cursor.fetchall():
                    if annotation is not None and (
                        int(row[1]) != int(selected[0]) or str(row[2]).strip() != hub_markdown_sha
                    ):
                        raise ContentHubError(
                            "Stored bilingual Markdown binding conflicts with its enrichment"
                        )
                    expected_binding_sha = hub_markdown_sha or markdown_sha
                    if int(row[1]) != int(selected[0]) or str(row[2]).strip() != str(
                        expected_binding_sha or ""
                    ):
                        continue
                    language = str(row[0])
                    if language in bilingual:
                        raise ContentHubError("Stored bilingual language binding is duplicated")
                    bilingual[language] = {
                        "title": row[3],
                        "summary": row[4],
                        "category": row[5],
                        "keywords": (
                            row[6] if isinstance(row[6], list) else _load_json(row[6]) or []
                        ),
                    }
                if annotation is not None and set(bilingual) != {"zh", "en"}:
                    raise ContentHubError("Stored enrichment requires matching zh/en bindings")
            cursor.execute(
                "SELECT cas_relpath, byte_size, availability FROM content_blobs WHERE sha256 = %s",
                (blob_sha,),
            )
            blob = cursor.fetchone()
            cursor.execute(
                "SELECT url_value_json, reason FROM excluded_urls WHERE url_identity_sha256 = %s",
                (url_digest,),
            )
            exclusion = cursor.fetchone()
            if exclusion is not None and _load_json(exclusion[0]) != url:
                raise ContentHubError("Stored excluded URL identity conflicts with its source")
            categories = (
                annotation[3]
                if annotation and isinstance(annotation[3], list)
                else (_load_json(annotation[3]) if annotation else [])
            )
            dates = (
                annotation[4]
                if annotation and isinstance(annotation[4], dict)
                else (_load_json(annotation[4]) if annotation else {})
            )
            _source_metadata, source_key, override = _version_source_projection(
                connection, int(version_id), url, raw_sha256
            )
            selected_proof = _load_json(selected[3]) if selected else None
            return {
                **source_fields(connection, source_key),
                "source_override_key": override,
                **registry_identity(connection),
                "source_registry_targets": registry_deployed_targets(connection),
                "content_version_id": int(version_id),
                "url": url,
                "raw_sha256": raw_sha256,
                "blob_sha256": str(blob_sha).strip() if blob_sha else None,
                "cas_relpath": blob[0] if blob else None,
                "byte_size": int(blob[1]) if blob and blob[1] is not None else None,
                "blob_available": bool(blob and blob[2] == "present"),
                "markdown_text_variant_id": int(selected[0]) if selected else None,
                "markdown_sha256": markdown_sha,
                "hub_markdown_sha256": hub_markdown_sha,
                "hub_markdown_sha256_kind": hub_markdown_sha_kind,
                "markdown": markdown,
                **(
                    {"requires_derivative_repair": True}
                    if isinstance(selected_proof, dict)
                    and selected_proof.get("original_derivative")
                    else {}
                ),
                "markdown_extraction_status": extraction_status,
                "bilingual_metadata": bilingual,
                "annotation": (
                    {
                        "categories": categories or [],
                        "source_primary_category": str(annotation[2] or ""),
                        "date_facts": dates or {},
                        "date_review_status": annotation[5],
                        "date_review_reason": annotation[6],
                        "date_review_unresolved": (
                            annotation[7]
                            if isinstance(annotation[7], list)
                            else _load_json(annotation[7])
                        ),
                        "source_signature": str(annotation[8]).strip(),
                        "result_sha256": str(annotation[9]).strip(),
                    }
                    if annotation
                    else None
                ),
                "excluded_reason": str(exclusion[1]) if exclusion else None,
            }
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub exact version query failed") from exc
    finally:
        connection.close()


def sync_content_hub_catalog_metadata(
    target_database_url: DatabaseConfig | str,
    hub_database_url: DatabaseConfig | str | None = None,
    *,
    schema: str = HUB_SCHEMA,
) -> dict[str, Any]:
    """Fill missing catalog translations from exact URL and original-file versions.

    The content hub connection is read-only. The target must already be an initialized
    application database; it is checked before Storage is allowed to run migrations. The
    verifier accepts both exact Hub Markdown hash forms, while this legacy projection retains
    its existing three-field ``hub_binding`` shape for fill-only target compatibility.
    """
    schema = _validate_schema(schema)
    from .postgres import PostgresConnection
    from .storage import Storage

    target_config = (
        target_database_url
        if isinstance(target_database_url, DatabaseConfig)
        else DatabaseConfig(str(target_database_url))
    )
    hub_url = _database_url(hub_database_url)
    target_probe = PostgresConnection(target_config, read_only=True)
    try:
        target_identity = target_probe.execute(
            "SELECT current_database(), COALESCE(inet_server_addr()::text, ''), "
            "inet_server_port(), current_schema()"
        ).fetchone()
        if not target_probe.table_exists("files") or not target_probe.table_exists("catalog_items"):
            raise ContentHubError(
                "Target DATABASE_URL must point to an initialized application storage schema"
            )
        target_columns = target_probe.table_columns("catalog_items")
        if not {"file_url", "sha256", "category"}.issubset(target_columns):
            raise ContentHubError("Target catalog_items table is not an application catalog")
        if not target_probe.table_exists("ai_actuarial_schema_migrations"):
            raise ContentHubError("Target database does not have the application migration ledger")
        target_version = int(
            target_probe.execute(
                "SELECT COALESCE(MAX(version), 0) FROM ai_actuarial_schema_migrations"
            ).fetchone()[0]
        )
        if target_version < 2:
            raise ContentHubError("Target application database must be migrated through v2")
    finally:
        target_probe.close()

    hub_connection = _connect(hub_url)
    try:
        hub_connection.set_session(readonly=True, autocommit=False)
        with hub_connection.cursor() as cursor:
            _require_current_schema(cursor, schema)
            cursor.execute(
                "SELECT current_database(), COALESCE(inet_server_addr()::text, ''), "
                "inet_server_port(), current_schema()"
            )
            hub_identity = cursor.fetchone()
            # A separate schema in the same PostgreSQL database is still the same physical
            # database. Reject it before Storage can run application migrations there.
            if (
                str(hub_identity[0]) == str(target_identity[0])
                and str(hub_identity[1]) == str(target_identity[1])
                and hub_identity[2] == target_identity[2]
            ):
                raise ContentHubError(
                    "Content hub and target must be separate PostgreSQL databases"
                )
            cursor.execute(
                "SELECT cv.content_version_id, cv.url_value_json, cv.url_identity_sha256, "
                "cv.raw_sha256, "
                "bm.language_code, bm.markdown_text_variant_id, bm.markdown_sha256, "
                "bm.title, bm.summary, bm.category, bm.keywords_json, "
                "tv.content_version_id, tv.field_name, tv.payload_value_json, "
                "tv.payload_is_null, tv.payload_sha256 "
                "FROM content_versions cv JOIN bilingual_metadata bm "
                "ON bm.content_version_id = cv.content_version_id "
                "LEFT JOIN text_variants tv ON tv.text_variant_id = bm.markdown_text_variant_id "
                "ORDER BY cv.content_version_id, bm.language_code"
            )
            rows = cursor.fetchall()
    except psycopg2.Error as exc:
        raise ContentHubError("Content hub catalog metadata query failed") from exc
    finally:
        hub_connection.close()

    from .catalog import CATEGORY_RULES

    allowed_categories = {"Other", *(CATEGORY_RULES or {}).keys()}
    versions: dict[tuple[str, str], dict[str, Any]] = {}
    invalid_identities: set[tuple[str, str]] = set()
    identity_versions: dict[tuple[str, str], set[int]] = {}
    unmatched_source_rows = 0
    for row in rows:
        (
            version_id,
            url_value,
            url_identity_sha,
            raw_sha,
            language,
            variant_id,
            markdown_sha,
            title,
            summary,
            category,
            keywords,
            variant_version_id,
            field_name,
            markdown_json,
            markdown_is_null,
            variant_sha,
        ) = row
        try:
            url = _load_json(url_value) if isinstance(url_value, str) else url_value
        except ContentHubError:
            url = None
        digest = str(raw_sha or "").strip().lower()
        if not isinstance(url, str) or not url.strip() or not _HASH_RE.fullmatch(digest):
            unmatched_source_rows += 1
            continue
        expected_url_sha = hashlib.sha256(url.encode("utf-8")).hexdigest()
        if str(url_identity_sha or "").strip().lower() != expected_url_sha:
            invalid_identities.add((url, digest))
        identity = (url, digest)
        identity_versions.setdefault(identity, set()).add(int(version_id))
        is_valid_variant = (
            variant_version_id is not None
            and int(variant_version_id) == int(version_id)
            and field_name == "markdown_content"
            and not bool(markdown_is_null)
            and isinstance(variant_sha, str)
            and _HASH_RE.fullmatch(str(variant_sha).strip().lower())
        )
        try:
            markdown_value = (
                _load_json(markdown_json) if isinstance(markdown_json, str) else markdown_json
            )
        except ContentHubError:
            markdown_value = None
        markdown_json_text = (
            markdown_json if isinstance(markdown_json, str) else _json_text(markdown_json)
        )
        if (
            not is_valid_variant
            or not isinstance(markdown_value, str)
            or not markdown_value.strip()
        ):
            invalid_identities.add(identity)
            continue
        try:
            _verify_hub_markdown_binding(
                markdown_value,
                markdown_json_text,
                variant_sha,
                str(markdown_sha or "").strip(),
            )
        except ContentHubError:
            invalid_identities.add(identity)
            continue
        if language not in {"zh", "en"}:
            invalid_identities.add(identity)
            continue
        clean_title = str(title or "").strip()
        clean_summary = str(summary or "").strip()
        clean_category = str(category or "").strip()
        if (
            not clean_title
            or not clean_summary
            or clean_category not in allowed_categories
            or not isinstance(keywords, list)
            or not [item for item in keywords if isinstance(item, str) and item.strip()]
        ):
            invalid_identities.add(identity)
            continue
        record = versions.setdefault(
            identity,
            {"content_version_id": int(version_id), "metadata_by_language": {}},
        )
        language_record = {
            "title": clean_title,
            "summary": clean_summary,
            "category": clean_category,
            "keywords": [
                item.strip() for item in keywords if isinstance(item, str) and item.strip()
            ],
            "hub_binding": {
                "content_version_id": int(version_id),
                "markdown_text_variant_id": int(variant_id),
                "markdown_sha256": str(markdown_sha).strip().lower(),
            },
        }
        previous = record["metadata_by_language"].get(language)
        if previous is not None and previous != language_record:
            invalid_identities.add(identity)
        record["metadata_by_language"][language] = language_record

    for identity, record in versions.items():
        languages = record["metadata_by_language"]
        bindings = {
            language: metadata.get("hub_binding") for language, metadata in languages.items()
        }
        if set(bindings) != {"zh", "en"} or bindings["zh"] != bindings["en"]:
            invalid_identities.add(identity)

    for identity, version_ids in identity_versions.items():
        if len(version_ids) != 1:
            invalid_identities.add(identity)

    # Preflight is complete before this constructor can apply a target schema migration.
    target_storage = Storage(target_config, data_root=Path.cwd())
    try:
        totals = {
            "success": True,
            "source_version_count": len(
                {
                    version_id
                    for version_ids in identity_versions.values()
                    for version_id in version_ids
                }
            ),
            "metadata_record_count": len(rows),
            "updated_count": 0,
            "unchanged_count": 0,
            "unmatched_count": unmatched_source_rows,
            "version_changed_count": 0,
            "conflict_count": 0,
            "field_fill_count": 0,
        }
        for identity in sorted(identity_versions):
            if identity in invalid_identities:
                totals["conflict_count"] += 1
                continue
            record = versions.get(identity)
            if record is None:
                totals["conflict_count"] += 1
                continue
            disposition, filled = target_storage.merge_hub_bilingual_metadata(
                url=identity[0],
                file_sha256=identity[1],
                metadata_by_language=record["metadata_by_language"],
            )
            if disposition == "updated":
                totals["updated_count"] += 1
                totals["field_fill_count"] += filled
            elif disposition == "unchanged":
                totals["unchanged_count"] += 1
            elif disposition == "version_changed":
                totals["version_changed_count"] += 1
            elif disposition == "conflict":
                totals["conflict_count"] += 1
            else:
                totals["unmatched_count"] += 1
        return totals
    finally:
        target_storage.close()
