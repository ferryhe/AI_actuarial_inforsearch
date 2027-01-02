"""Serving-site report projection. It writes only the version and relationship side tables."""

from __future__ import annotations

import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from .content_hub import _sha256_file
from .report_materials import _report_attachment_url, _url

_HASH = re.compile(r"^[0-9a-f]{64}$")
MEMBER_BINDINGS = """
    LEFT JOIN report_material_binding_evidence rb ON rb.url = f.url AND rb.sha256 = f.sha256
    LEFT JOIN report_material_versions rv ON rv.url = f.url AND rv.sha256 = f.sha256
        AND rb.status IS DISTINCT FROM 'conflict'
        AND NOT EXISTS (SELECT 1 FROM report_material_binding_evidence expected
            WHERE expected.version_id = rv.version_id
            AND (expected.url, expected.sha256) <> (rv.url, rv.sha256))
    LEFT JOIN report_material_members rm ON rm.url = f.url AND rm.sha256 = f.sha256
        AND rm.version_id = rv.version_id
"""
SUPPLEMENT_BINDING = """
    LEFT JOIN LATERAL (
        SELECT MIN(page.material_id) AS material_id
        FROM report_attachment_evidence e
        JOIN report_material_members page
            ON page.version_id = e.page_version_id AND page.role = 'introduction'
        JOIN files source ON source.url = page.url AND source.sha256 = page.sha256
            AND source.deleted_at IS NULL AND NULLIF(source.local_path, '') IS NOT NULL
        JOIN report_material_binding_evidence proof ON proof.version_id = page.version_id
            AND proof.url = page.url AND proof.sha256 = page.sha256 AND proof.status = 'bound'
        WHERE e.target_version_id = rv.version_id
            AND e.payload->>'status' = 'confirmed' AND e.payload->>'role' = 'supplement'
            AND e.payload->>'resolved_url' = f.url AND e.payload->>'target_sha256' = f.sha256
        HAVING COUNT(DISTINCT page.material_id) = 1
    ) supplement ON rm.material_id IS NULL
"""
CURRENT_VERSION = "rv.version_id"
MATERIAL_KEY = (
    f"COALESCE('hub:' || COALESCE(rm.material_id, supplement.material_id)::text, "
    f"'hub:' || {CURRENT_VERSION}::text, 'url:' || f.url)"
)
_URL_REPLACED = (
    "EXISTS (SELECT 1 FROM report_material_url_changes changed WHERE changed.url = f.url)"
)
MATERIAL_SORT_TIME = f"""
    CASE WHEN rv.version_id IS NOT NULL THEN rv.first_seen
         WHEN rb.version_id IS NOT NULL OR {_URL_REPLACED} OR EXISTS (
            SELECT 1 FROM report_material_versions prior
            WHERE prior.url = f.url AND prior.sha256 <> f.sha256
         ) THEN NULL
         ELSE f.first_seen END
"""
VERSION_INTAKE_TIME = f"""
    COALESCE((
        SELECT e.legacy_first_seen FROM original_date_events e
        WHERE (e.url, e.sha256) = (f.url, f.sha256)
          AND e.version_id = COALESCE(rv.version_id, rb.version_id, e.version_id)
          AND e.legacy_first_seen IS NOT NULL
          AND rv.url_time_conflicted IS DISTINCT FROM TRUE AND rb.status IS DISTINCT FROM 'conflict'
          AND (rv.first_seen IS NULL OR ai_julianday(e.legacy_first_seen) < ai_julianday(rv.first_seen))
        ORDER BY ai_julianday(e.legacy_first_seen), e.revision
        LIMIT 1
    ), {MATERIAL_SORT_TIME})
"""
VERSION_INTAKE_METADATA = f"""
    CASE WHEN c.sha256 = f.sha256 AND rb.status IS DISTINCT FROM 'conflict' AND (
        NULLIF(c.bilingual_metadata_json, '')::jsonb #> '{{hub_enrichment,content_version_id}}'
            = to_jsonb(rv.version_id)
        OR (NOT {_URL_REPLACED} AND rb.multiple_versions IS DISTINCT FROM TRUE
            AND NOT EXISTS (SELECT 1 FROM report_material_versions other
                            WHERE other.url = f.url AND other.sha256 <> f.sha256))
    ) THEN c.bilingual_metadata_json END
"""
BOUND_MATERIAL_VERSION_HISTORY = """
    FROM report_material_versions v
    JOIN report_material_members m ON m.version_id = v.version_id
        AND m.url = v.url AND m.sha256 = v.sha256
    JOIN report_material_binding_evidence evidence ON evidence.version_id = v.version_id
        AND evidence.url = v.url AND evidence.sha256 = v.sha256
        AND evidence.status = 'bound'
"""
VISIBLE = "f.deleted_at IS NULL AND NULLIF(f.local_path, '') IS NOT NULL"
INTRODUCTION_MARKDOWN = """
    CASE WHEN ? AND rm.role = 'introduction' AND rb.status = 'bound'
        AND rb.version_id = rv.version_id
        AND c.sha256 = f.sha256 AND NULLIF(c.bilingual_metadata_json, '')::jsonb
        #> '{hub_enrichment,content_version_id}' = to_jsonb(rv.version_id)
    THEN jsonb_build_array(c.markdown_content, NULLIF(c.bilingual_metadata_json, '')::jsonb
        #>> '{hub_enrichment,markdown_sha256}') END
"""
# An imported original can have a site intake time newer than its retained crawl
# time. A later URL write still leaves the old version's date unproven.
LEGACY_URL_FIRST_SEEN = f"""
    CASE WHEN (
        CASE WHEN ai_julianday(f.first_seen) IS NOT NULL AND ai_julianday(f.last_seen) IS NOT NULL
             THEN f.last_seen::timestamptz <= f.first_seen::timestamptz END
    ) AND NOT {_URL_REPLACED} AND NOT EXISTS (
        SELECT 1 FROM report_material_versions previous WHERE previous.url = f.url
        AND previous.sha256 <> f.sha256
    ) AND NOT EXISTS (
        SELECT 1 FROM blobs original WHERE original.sha256 = f.sha256
        AND ai_julianday(original.first_seen) > ai_julianday(f.first_seen)
    ) THEN f.first_seen END
"""


def _positive(value):
    return type(value) is int and value > 0


def _digest(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _file_signature(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=1024)
def _list_original_checksum(path: Path, signature: tuple[int, int, int, int, int]) -> str:
    checksum, _ = _sha256_file(path)
    if _file_signature(path) != signature:
        raise OSError("report original changed during checksum verification")
    return checksum


def _local_original_matches(path, sha, download_dir, *, reuse_raw_checksum=False):
    from .api.services.files_write import FileWriteError, resolve_local_original_path

    try:
        path = resolve_local_original_path(path, download_dir=download_dir)
        # Windows ctime is creation time, so it cannot detect a restored mtime.
        if reuse_raw_checksum and os.name == "posix":
            signature = _file_signature(path)
            checksum = _list_original_checksum(path, signature)
            return checksum == sha and _file_signature(path) == signature
        checksum, _ = _sha256_file(path)
        return checksum == sha
    except (FileWriteError, ValueError, OSError):
        return False


def _site_raw_available(storage, local, *, reuse_raw_checksum=False):
    if not local or not local.get("local_path") or local.get("deleted_at"):
        return False
    from .api.services.files_write import _download_dir

    download_dir = getattr(storage, "_report_original_download_dir", None)
    if download_dir is None:
        try:
            download_dir = _download_dir(data_root=storage.data_root)
        except (ValueError, OSError):
            return False
        storage._report_original_download_dir = download_dir
    return _local_original_matches(
        local["local_path"],
        local.get("sha256"),
        download_dir,
        reuse_raw_checksum=reuse_raw_checksum,
    )


def site_report_member_readable(storage, path, sha, proof, *, reuse_raw_checksum=False):
    if _site_raw_available(
        storage, {"local_path": path, "sha256": sha}, reuse_raw_checksum=reuse_raw_checksum
    ):
        return True
    if not proof:
        return False
    markdown, expected_hash = proof
    return (
        isinstance(markdown, str)
        and bool(markdown.strip())
        and _digest(expected_hash)
        and hashlib.sha256(markdown.encode()).hexdigest() == expected_hash
    )


def record_site_version(storage, local, version_id, *, first_seen):
    if not local or not _positive(version_id) or not _digest(local.get("sha256")):
        return
    identity = (version_id, local["url"], local["sha256"])
    expected = storage._conn.execute(
        "SELECT version_id, url, sha256, status FROM report_material_binding_evidence "
        "WHERE version_id = ? OR (url, sha256) = (?, ?)",
        identity,
    ).fetchall()
    if any(tuple(row[:3]) != identity for row in expected):
        raise ValueError("site original conflicts with Hub version evidence")
    url_time_conflicted = False
    if expected:
        conflicts = storage._conn.execute(
            "SELECT version_id, url, sha256 FROM report_material_versions "
            "WHERE (version_id = ? OR (url, sha256) = (?, ?)) "
            "AND (version_id, url, sha256) <> (?, ?, ?)",
            identity + identity,
        ).fetchall()
        if (conflicts or expected[0][3] == "conflict") and not _site_raw_available(storage, local):
            raise ValueError("site original has two conflicting Hub version bindings")
        for old_id, url, sha in conflicts:
            # An exact pair with a wrong ID does not establish its original arrival time.
            url_time_conflicted = url_time_conflicted or old_id != version_id
            storage._conn.execute(
                "DELETE FROM report_material_versions WHERE (version_id, url, sha256) = (?, ?, ?)",
                (old_id, url, sha),
            )
    saved = storage._conn.execute(
        "INSERT INTO report_material_versions (url, sha256, version_id, first_seen, url_time_conflicted) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (url, sha256) DO UPDATE "
        "SET first_seen = COALESCE(report_material_versions.first_seen, excluded.first_seen) "
        "WHERE report_material_versions.version_id = excluded.version_id RETURNING version_id",
        (local["url"], local["sha256"], version_id, first_seen, url_time_conflicted),
    ).fetchone()
    if not saved:
        raise ValueError("site original has two conflicting Hub version bindings")


def _catalog_version(storage, url, sha):
    row = (
        getattr(storage, "_conn", storage)
        .execute(
            "SELECT NULLIF(bilingual_metadata_json, '')::jsonb #> '{hub_enrichment,content_version_id}' "
            "FROM catalog_items WHERE file_url = ? AND sha256 = ?",
            (url, sha),
        )
        .fetchone()
    )
    return row[0] if row else None


_CATALOG_MARKDOWN_HASH = (
    "NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{hub_enrichment,markdown_sha256}'"
)
_CURRENT_CHUNK_VERSION_JOINS = (
    "LEFT JOIN files f ON f.url = s.file_url AND f.deleted_at IS NULL "
    "LEFT JOIN report_material_versions rv ON rv.url = f.url AND rv.sha256 = f.sha256 "
    "AND rv.first_seen IS NOT NULL AND ai_julianday(rv.first_seen) <= ai_julianday(s.created_at) "
    "LEFT JOIN report_material_binding_evidence rb ON rb.version_id = rv.version_id "
    "AND rb.url = rv.url AND rb.sha256 = rv.sha256 "
    "AND rb.status = 'bound' AND rb.multiple_versions IS FALSE "
    "AND NOT EXISTS (SELECT 1 FROM report_material_binding_evidence other "
    "WHERE other.url = rv.url AND other.multiple_versions IS TRUE) "
    "LEFT JOIN catalog_items c ON rb.version_id IS NOT NULL AND c.file_url = s.file_url "
    "AND c.sha256 = rv.sha256 "
    "AND NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{hub_enrichment,content_version_id}' = rv.version_id::text "
)


def _verified_chunk_version(version, raw_sha, md_sha, markdown):
    if not isinstance(markdown, str) or hashlib.sha256(markdown.encode()).hexdigest() != md_sha:
        return None
    return {"content_version_id": version, "raw_sha256": raw_sha, "markdown_sha256": md_sha}


def _preserve_replaced_chunk_versions(storage, url, sha):
    rows = storage._conn.execute(
        "SELECT s.chunk_set_id, rv.version_id, rv.sha256, s.markdown_hash, c.markdown_content "
        "FROM file_chunk_sets s "
        f"{_CURRENT_CHUNK_VERSION_JOINS} AND {_CATALOG_MARKDOWN_HASH} = s.markdown_hash "
        "WHERE s.file_url = ? AND f.sha256 = ? AND s.status = 'ready' AND c.file_url IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM report_chunk_versions saved WHERE saved.chunk_set_id = s.chunk_set_id)",
        (url, sha),
    ).fetchall()
    for chunk_set, version, raw_sha, md_sha, markdown in rows:
        proof = _verified_chunk_version(version, raw_sha, md_sha, markdown)
        if proof:
            storage._conn.execute(
                "INSERT INTO report_chunk_versions (chunk_set_id, payload) VALUES (?, CAST(? AS jsonb)) "
                "ON CONFLICT DO NOTHING",
                (chunk_set, json.dumps(proof)),
            )


def preserve_replaced_site_version(storage, url, sha, replacement_sha):
    """Keep exact old-site evidence under the caller's file lock before replacing its URL row."""
    _preserve_replaced_chunk_versions(storage, url, sha)
    existing = storage._conn.execute(
        f"SELECT f.local_path, f.deleted_at, ({LEGACY_URL_FIRST_SEEN}), saved.version_id "
        "FROM files f LEFT JOIN report_material_versions saved ON (saved.url, saved.sha256) = (f.url, f.sha256) "
        "WHERE f.url = ? AND f.sha256 = ? AND saved.first_seen IS NULL AND saved.prior_url_first_seen IS NULL "
        "AND saved.url_time_conflicted IS DISTINCT FROM TRUE",
        (url, sha),
    ).fetchone()
    # The prior file row proves a change even when it has no Hub ID or original bytes available.
    storage._conn.execute(
        "INSERT INTO report_material_url_changes (url, previous_sha256, replacement_sha256) "
        "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        (url, sha, replacement_sha),
    )
    if not existing:
        return
    path, deleted, first_seen, saved = existing
    version = _catalog_version(storage, url, sha)
    if not _positive(version) or not _site_raw_available(
        storage, {"local_path": path, "deleted_at": deleted, "sha256": sha}
    ):
        return
    # The URL date is provisional until the Hub confirms this exact version without ambiguity.
    if saved is None:
        storage._conn.execute(
            "INSERT INTO report_material_versions (url, sha256, version_id, prior_url_first_seen) "
            "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (url, sha, version, first_seen),
        )
    elif saved == version and first_seen is not None:
        storage._conn.execute(
            "UPDATE report_material_versions SET prior_url_first_seen = ? "
            "WHERE (url, sha256, version_id) = (?, ?, ?)",
            (first_seen, url, sha, version),
        )


def _expect_site_version(storage, url, sha, version, multiple):
    if not (_url(url) and _digest(sha) and _positive(version)):
        raise ValueError("invalid Hub original identity")
    receipt = storage._conn.execute(
        "INSERT INTO report_material_binding_evidence (version_id, url, sha256, multiple_versions) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (version_id) DO UPDATE SET "
        "multiple_versions = CASE WHEN report_material_binding_evidence.multiple_versions IS TRUE "
        "THEN TRUE ELSE COALESCE(excluded.multiple_versions, report_material_binding_evidence.multiple_versions) END, "
        "status = 'pending', checked_at = NULL "
        "WHERE report_material_binding_evidence.url = excluded.url "
        "AND report_material_binding_evidence.sha256 = excluded.sha256 RETURNING version_id",
        (version, url, sha, multiple),
    ).fetchone()
    if not receipt:
        raise ValueError("immutable Hub version identity conflicts")


def _reconcile_site_versions(storage):
    # A delivered Hub revision is independent of whether its exact local original can be bound yet.
    original_rows = storage._conn.execute(
        f"SELECT p.version_id, p.url, p.sha256, p.multiple_versions, f.local_path, ({LEGACY_URL_FIRST_SEEN}), "
        "EXISTS (SELECT 1 FROM report_material_binding_evidence other WHERE other.url = p.url "
        "AND other.multiple_versions IS TRUE) AS ambiguous "
        "FROM report_material_binding_evidence p "
        "LEFT JOIN files f ON f.url = p.url AND f.sha256 = p.sha256 AND f.deleted_at IS NULL "
        "WHERE p.status <> 'bound' AND (f.url IS NOT NULL OR p.status = 'conflict' OR EXISTS ("
        "SELECT 1 FROM report_material_versions saved WHERE saved.version_id = p.version_id "
        "OR (saved.url, saved.sha256) = (p.url, p.sha256))) "
        "ORDER BY p.checked_at ASC NULLS FIRST, p.version_id LIMIT 100"
    ).fetchall()
    for version, url, sha, multiple, path, first_seen, ambiguous in original_rows:
        catalog = _catalog_version(storage, url, sha) if path is not None else None
        stored = storage._conn.execute(
            "SELECT version_id, url, sha256 FROM report_material_versions "
            "WHERE version_id = ? OR (url = ? AND sha256 = ?)",
            (version, url, sha),
        ).fetchall()
        conflicting = next((row[0] for row in stored if tuple(row) != (version, url, sha)), None)
        status, observed = "unavailable", None
        if catalog is not None and (not _positive(catalog) or catalog != version):
            status, observed = "conflict", _json(catalog)
        elif conflicting is not None:
            status, observed = "conflict", str(conflicting)
        elif stored:
            if multiple is False:
                storage._conn.execute(
                    "UPDATE report_material_versions SET first_seen = "
                    "COALESCE(first_seen, prior_url_first_seen, CASE WHEN NOT url_time_conflicted THEN ? END) "
                    "WHERE url = ? AND sha256 = ? AND version_id = ?",
                    (first_seen if not ambiguous else None, url, sha, version),
                )
            status = "bound"
        else:
            local = {"url": url, "sha256": sha, "local_path": path}
            if catalog == version or _site_raw_available(storage, local):
                record_site_version(
                    storage,
                    local,
                    version,
                    first_seen=first_seen if multiple is False and not ambiguous else None,
                )
                status = "bound"
        storage._conn.execute(
            "UPDATE report_material_binding_evidence SET status = ?, observed_version = ?, "
            "checked_at = clock_timestamp() WHERE version_id = ?",
            (status, observed, version),
        )
    conflicts = [
        {
            "version_id": row[0],
            "url": row[1],
            "sha256": row[2],
            "observed_version": row[3],
            "status": "pending",
            "reason": "local_version_conflict",
            **({"observed_url": row[4], "observed_sha256": row[5]} if row[4] else {}),
        }
        for row in storage._conn.execute(
            "SELECT p.version_id, p.url, p.sha256, p.observed_version, saved.url, saved.sha256 "
            "FROM report_material_binding_evidence p LEFT JOIN report_material_versions saved "
            "ON saved.version_id = p.version_id AND (saved.url, saved.sha256) <> (p.url, p.sha256) "
            "WHERE p.status = 'conflict' ORDER BY p.version_id LIMIT 100"
        ).fetchall()
    ]

    # Report local originals awaiting verification and unrecognized originals at the same URL.
    pending = [
        {
            "version_id": version,
            "url": url,
            "sha256": sha,
            "first_seen": first_seen,
            "status": "pending",
            "reason": (
                "local_version_unrecognized"
                if observed_sha is not None
                else (
                    "local_original_unverifiable"
                    if status == "unavailable"
                    else "local_binding_check_pending"
                )
            ),
            **({"observed_sha256": observed_sha} if observed_sha is not None else {}),
        }
        for version, url, sha, first_seen, status, observed_sha in storage._conn.execute(
            "SELECT p.version_id, p.url, p.sha256, f.first_seen, p.status, "
            "CASE WHEN f.sha256 <> p.sha256 THEN f.sha256 END "
            "FROM report_material_binding_evidence p JOIN files f ON f.url = p.url "
            "LEFT JOIN report_material_versions local ON (local.url, local.sha256) = (f.url, f.sha256) "
            "AND NOT EXISTS (SELECT 1 FROM report_material_binding_evidence expected "
            "WHERE (expected.version_id = local.version_id OR (expected.url, expected.sha256) = (local.url, local.sha256)) "
            "AND (expected.status = 'conflict' OR (expected.version_id, expected.url, expected.sha256) "
            "<> (local.version_id, local.url, local.sha256))) "
            "WHERE p.status IN ('pending', 'unavailable') AND f.deleted_at IS NULL "
            "AND (f.sha256 = p.sha256 OR (NULLIF(f.sha256, '') IS NOT NULL AND local.version_id IS NULL)) "
            "ORDER BY p.version_id"
        ).fetchall()
    ]
    return {
        **({"conflicts": conflicts} if conflicts else {}),
        **({"pending_bindings": pending} if pending else {}),
    }


def apply_material_projection(payload, *, storage_factory=None):
    """Apply a contiguous committed Hub page, or return the durable target revision."""
    if payload.get("schema_version") != 1 or payload.get("target") not in {"china", "overseas"}:
        raise ValueError("invalid report material projection contract")
    events = payload.get("events")
    if not isinstance(events, list) or len(events) > 100:
        raise ValueError("report material sync requires at most 100 events")
    from .storage import Storage

    storage = storage_factory() if storage_factory else Storage.open_existing()
    try:
        if not storage._conn.table_exists("report_material_events"):
            raise RuntimeError("Report material application migration 9 is required")
        with storage.transaction(immediate=True):
            storage._lock_postgres_key("report-materials", "projection")
            cursor = storage._conn.execute(
                "SELECT COALESCE(MAX(revision), 0) FROM report_material_events"
            ).fetchone()[0]
            for event in events:
                revision = event["revision"]
                if not _positive(revision):
                    raise ValueError("invalid Hub material revision")
                encoded = _json(event)
                if revision <= cursor:
                    prior = storage._conn.execute(
                        "SELECT payload FROM report_material_events WHERE revision = ?", (revision,)
                    ).fetchone()
                    if not prior or prior[0] != event:
                        raise ValueError("conflicting replayed Hub material revision")
                    continue
                if revision != cursor + 1:
                    raise ValueError("Hub material projection revision is missing")
                for item in event["members"]:
                    version, url, sha = item["version_id"], item["url"], item["sha256"]
                    group, role = item["material_id"], item["role"]
                    if not (
                        _positive(version)
                        and _positive(group)
                        and _url(url)
                        and _digest(sha)
                        and role in {"introduction", "body"}
                    ):
                        raise ValueError("invalid Hub material member")
                    storage._conn.execute(
                        "INSERT INTO report_material_members (version_id, url, sha256, material_id, role) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (version_id) DO UPDATE "
                        "SET material_id = excluded.material_id, role = excluded.role "
                        "WHERE report_material_members.url = excluded.url "
                        "AND report_material_members.sha256 = excluded.sha256",
                        (version, url, sha, group, role),
                    )
                    bound = storage._conn.execute(
                        "SELECT url, sha256 FROM report_material_members WHERE version_id = ?",
                        (version,),
                    ).fetchone()
                    if not bound or tuple(bound) != (url, sha):
                        raise ValueError("immutable Hub version identity conflicts")
                    _expect_site_version(storage, url, sha, version, item.get("multiple_versions"))
                for item in event["aliases"]:
                    storage._conn.execute(
                        "INSERT INTO report_material_aliases (alias_id, material_id) "
                        "VALUES (?, ?) ON CONFLICT DO NOTHING",
                        (item["alias_id"], item["material_id"]),
                    )
                    alias = storage._conn.execute(
                        "SELECT material_id FROM report_material_aliases WHERE alias_id = ?",
                        (item["alias_id"],),
                    ).fetchone()
                    if not alias or alias[0] != item["material_id"]:
                        raise ValueError("conflicting report material alias")
                for item in event["links"]:
                    key = item["evidence_key"]
                    if not _digest(key) or not _positive(item["page_version_id"]):
                        raise ValueError("invalid Hub attachment evidence")
                    _expect_site_version(
                        storage,
                        item["page_url"],
                        item["page_sha256"],
                        item["page_version_id"],
                        item.get("page_multiple_versions"),
                    )
                    if item.get("target_version_id") and item.get("target_sha256"):
                        _expect_site_version(
                            storage,
                            item["resolved_url"],
                            item["target_sha256"],
                            item["target_version_id"],
                            item.get("target_multiple_versions"),
                        )
                    storage._conn.execute(
                        "INSERT INTO report_attachment_evidence "
                        "(evidence_key, page_version_id, target_version_id, payload) "
                        "VALUES (?, ?, ?, CAST(? AS jsonb)) ON CONFLICT DO NOTHING",
                        (key, item["page_version_id"], item["target_version_id"], _json(item)),
                    )
                storage._conn.execute(
                    "INSERT INTO report_material_events (revision, payload) VALUES (?, CAST(? AS jsonb))",
                    (revision, encoded),
                )
                cursor = revision
            diagnostics = _reconcile_site_versions(storage)
            if "quality_pairs" in payload:
                diagnostics["quality_readback"] = _relationship_readback(
                    storage, payload["quality_pairs"]
                )
        return {
            "schema_version": 1,
            "target": payload["target"],
            "material_revision": cursor,
            **diagnostics,
        }
    finally:
        storage.close()


def _site_link_versions(storage, identities, allow_material_markdown):
    if not identities:
        return {}
    versions, urls, hashes = zip(*identities, strict=True)
    rows = storage._conn.execute(
        f"""
        WITH peer AS (
            SELECT * FROM unnest(?::bigint[], ?::text[], ?::text[]) AS p(version, url, sha)
        )
        SELECT peer.version, peer.url, peer.sha, f.sha256, f.local_path,
               {CURRENT_VERSION}, {INTRODUCTION_MARKDOWN}, proof.status
        FROM peer
        LEFT JOIN files f ON f.url = peer.url AND f.deleted_at IS NULL
        LEFT JOIN catalog_items c ON c.file_url = f.url
        {MEMBER_BINDINGS}
        LEFT JOIN report_material_binding_evidence proof ON proof.version_id = peer.version
        """,
        (list(versions), list(urls), list(hashes), allow_material_markdown),
    ).fetchall()
    return {
        (expected, url, sha): {
            "status": (
                "confirmed"
                if (
                    expected == version
                    and actual == sha
                    and path
                    and site_report_member_readable(
                        storage, path, actual, markdown, reuse_raw_checksum=True
                    )
                )
                else "pending"
                if binding == "conflict"
                else "unavailable"
            ),
            "replaced": bool(actual and actual != sha),
        }
        for expected, url, sha, actual, path, version, markdown, binding in rows
    }


def _reader_role_sql(alias):
    return f"""
        ({alias}.payload->>'role' <> 'translation'
         OR (NULLIF({alias}.payload->>'language', '') <> NULLIF({alias}.payload->>'page_language', '')
             AND NOT EXISTS (
                 SELECT 1 FROM report_attachment_evidence body
                 WHERE body.page_version_id = {alias}.page_version_id
                   AND body.target_version_id = {alias}.target_version_id
                   AND body.payload->>'status' = 'confirmed' AND body.payload->>'role' = 'primary'
             )))
    """


def _relationship_readback(storage, pairs):
    if (
        not isinstance(pairs, list)
        or len(pairs) > 100
        or any(
            not (
                isinstance(row, dict)
                and _positive(row.get("page_version_id"))
                and _positive(row.get("target_version_id"))
                and _url(row.get("page_url"))
                and _url(row.get("target_url"))
                and _digest(row.get("page_sha256"))
                and _digest(row.get("target_sha256"))
                and row.get("role") in {"primary", "translation"}
            )
            for row in pairs
        )
    ):
        raise ValueError("quality readback requires up to 100 exact report relationships")
    if not pairs:
        return []
    roles = storage._conn.execute(
        f"""
        SELECT wanted.page_version_id, wanted.target_version_id,
               array_agg(DISTINCT e.payload->>'role' ORDER BY e.payload->>'role'),
               array_agg(DISTINCT e.payload->>'role') FILTER (WHERE {_reader_role_sql("e")})
        FROM jsonb_to_recordset(CAST(? AS jsonb)) AS wanted(
            page_version_id bigint, page_url text, page_sha256 text,
            target_version_id bigint, target_url text, target_sha256 text
        )
        JOIN report_attachment_evidence e USING (page_version_id, target_version_id)
        WHERE e.payload->>'status' = 'confirmed'
          AND e.payload->>'page_url' = wanted.page_url AND e.payload->>'page_sha256' = wanted.page_sha256
          AND e.payload->>'resolved_url' = wanted.target_url
          AND e.payload->>'target_sha256' = wanted.target_sha256
        GROUP BY wanted.page_version_id, wanted.target_version_id
        """,
        (_json(pairs),),
    ).fetchall()
    roles_by_pair = {
        (page, target): (observed, available or []) for page, target, observed, available in roles
    }
    identities = {
        (row[f"{side}_version_id"], row[f"{side}_url"], row[f"{side}_sha256"])
        for row in pairs
        for side in ("page", "target")
    }
    checks = _site_link_versions(storage, identities, True)
    readback = []
    for row in pairs:
        page, target = (
            checks[(row[f"{side}_version_id"], row[f"{side}_url"], row[f"{side}_sha256"])]["status"]
            for side in ("page", "target")
        )
        observed, available = roles_by_pair.get(
            (row["page_version_id"], row["target_version_id"]), ([], [])
        )
        wrong_translation = row["role"] == "translation" and (
            "primary" in observed or ("translation" in observed and "translation" not in available)
        )
        directions = (
            ("confirmed" if row["role"] in available else "missing")
            if page == target == "confirmed"
            else "unavailable"
        )
        readback.append(
            {
                "page_version_id": row["page_version_id"],
                "target_version_id": row["target_version_id"],
                "role": row["role"],
                "roles": observed,
                "source": page,
                "target": target,
                "forward": directions,
                "reverse": directions,
                **({"role_issue": "wrong_translation_role"} if wrong_translation else {}),
            }
        )
    return readback


def site_material_links(storage, local, *, allow_material_markdown=True):
    # Apply the same visibility and exact identity checks used by material lists.
    if not local.get("local_path") or local.get("deleted_at"):
        return []
    rows = storage._conn.execute(
        f"""
        WITH owner_version AS (
            SELECT {CURRENT_VERSION} AS version_id
            FROM files f {MEMBER_BINDINGS}
            WHERE f.url = ? AND f.sha256 = ?
        ), direct AS (
            SELECT evidence_key, page_version_id, target_version_id, payload, FALSE AS sibling
            FROM report_attachment_evidence
            WHERE page_version_id = (SELECT version_id FROM owner_version)
                OR target_version_id = (SELECT version_id FROM owner_version)
                OR (payload->>'role' = 'supplement' AND page_version_id IN (
                    SELECT page.version_id
                    FROM report_material_members body
                    JOIN report_material_members page
                        ON page.material_id = body.material_id AND page.role = 'introduction'
                    JOIN files source ON source.url = page.url AND source.sha256 = page.sha256
                        AND source.deleted_at IS NULL AND NULLIF(source.local_path, '') IS NOT NULL
                    JOIN report_material_binding_evidence proof ON proof.version_id = page.version_id
                        AND proof.url = page.url AND proof.sha256 = page.sha256 AND proof.status = 'bound'
                    WHERE body.version_id = (SELECT version_id FROM owner_version) AND body.role = 'body'
                ))
        ), siblings AS (
            SELECT DISTINCT peer.evidence_key, peer.page_version_id, peer.target_version_id,
                            peer.payload, TRUE AS sibling
            FROM report_attachment_evidence incoming
            JOIN report_attachment_evidence peer ON peer.page_version_id = incoming.page_version_id
                AND peer.target_version_id <> incoming.target_version_id
                AND peer.payload->>'page_sha256' = incoming.payload->>'page_sha256'
                AND peer.payload->>'page_url' = incoming.payload->>'page_url'
                AND peer.payload->>'status' = 'confirmed'
                AND peer.payload->>'role' IN ('primary', 'translation')
            JOIN files source ON source.url = incoming.payload->>'page_url'
                AND source.sha256 = incoming.payload->>'page_sha256' AND source.deleted_at IS NULL
            WHERE incoming.target_version_id = (SELECT version_id FROM owner_version)
                AND incoming.payload->>'status' = 'confirmed'
                AND incoming.payload->>'role' IN ('primary', 'translation')
                AND {_reader_role_sql("incoming")}
                AND incoming.payload->>'resolved_url' = ? AND incoming.payload->>'target_sha256' = ?
                AND (incoming.payload->>'role' = 'translation' OR peer.payload->>'role' = 'translation')
        )
        SELECT association.*, owner_version.version_id
        FROM (SELECT * FROM direct UNION ALL SELECT * FROM siblings) association
        CROSS JOIN owner_version
        WHERE association.payload->>'status' <> 'confirmed' OR {_reader_role_sql("association")}
        ORDER BY sibling, evidence_key
        """,
        (local["url"], local["sha256"], local["url"], local["sha256"]),
    ).fetchall()
    identities = set()
    relations = []
    for _, page_id, target_id, evidence, sibling, version in rows:
        to_intro = version == target_id and not sibling
        source = (page_id, evidence["page_url"], evidence["page_sha256"])
        target = (target_id, evidence.get("resolved_url"), evidence.get("target_sha256"))
        peer = source if to_intro else target
        if peer[0] is not None and evidence["status"] == "confirmed":
            identities.add(peer)
            if sibling:
                identities.add(source)
        relations.append((evidence, peer, to_intro, source if sibling else None))
    checks = _site_link_versions(storage, identities, allow_material_markdown)
    links = {}
    for evidence, peer, to_intro, sibling_source in relations:
        if sibling_source and checks[sibling_source]["status"] != "confirmed":
            continue
        role = evidence["role"]
        if to_intro and role in {"primary", "translation", "supplement"}:
            role = "introduction"
        elif role == "supplement":
            role = "attachment"
        status = evidence["status"]
        url = None
        external = False
        if peer[0] is not None and status == "confirmed":
            check = checks[peer]
            if check["status"] == "confirmed":
                url = peer[1]
            elif (
                check["status"] == "unavailable"
                and not check["replaced"]
                and not to_intro
                and not sibling_source
                and evidence.get("reason") == "operator_verified_source_and_pdf_cover"
            ):
                url = peer[1]
                external = True
            else:
                status = check["status"]
        relation = {
            "role": role,
            "status": status,
            "url": url,
            "label": evidence["page_title"] if to_intro else evidence["anchor"],
            "language": evidence["page_language"] if to_intro else evidence["language"],
            **({"external": True} if external else {}),
        }
        # Keep distinct reader actions while collapsing older observations of the same action.
        key = (
            to_intro,
            evidence["page_url"] if to_intro else _report_attachment_url(evidence["target_url"]),
            None if to_intro else evidence["anchor"],
            relation["language"],
        )
        roles = links.setdefault(key, {})
        old = roles.get(role)
        priority = {"confirmed": 3, "unavailable": 2, "pending": 1, "missing": 0}
        if old is None or priority[status] > priority[old["status"]]:
            roles[role] = relation
    return [
        relation
        for roles in links.values()
        for role, relation in roles.items()
        if role != "unclassified" or len(roles) == 1
    ]


def has_bound_hub_original(storage, url, sha, enrichment):
    """Check the catalog and original binding independently of the current local text."""
    version = enrichment.get("content_version_id")
    if (
        not _positive(version)
        or not _digest(sha)
        or not _digest(enrichment.get("markdown_sha256"))
        or _catalog_version(storage, url, sha) != version
    ):
        return False
    saved = (
        getattr(storage, "_conn", storage)
        .execute(
            "SELECT 1 FROM report_material_versions local "
            "WHERE local.url = ? AND local.sha256 = ? AND local.version_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM report_material_binding_evidence expected "
            "WHERE expected.version_id = local.version_id "
            "AND (expected.status = 'conflict' OR (expected.url, expected.sha256) <> (local.url, local.sha256)))",
            (url, sha, version),
        )
        .fetchone()
    )
    return bool(saved)


def chunk_source_version(storage, local, markdown_hash):
    if not local:
        return None
    markdown = local.get("markdown_content")
    enrichment = (local.get("bilingual_metadata") or {}).get("hub_enrichment")
    if (
        not isinstance(enrichment, dict)
        or not isinstance(markdown, str)
        or enrichment.get("markdown_sha256") != markdown_hash
        or hashlib.sha256(markdown.encode()).hexdigest() != markdown_hash
        or not has_bound_hub_original(storage, local.get("url"), local.get("sha256"), enrichment)
    ):
        return None
    return {
        "content_version_id": enrichment["content_version_id"],
        "raw_sha256": local["sha256"],
        "markdown_sha256": markdown_hash,
    }


def _valid_chunk_version(proof):
    return (
        isinstance(proof, dict)
        and _positive(proof.get("content_version_id"))
        and _digest(proof.get("raw_sha256"))
        and _digest(proof.get("markdown_sha256"))
    )


def _without_identity_conflicts(conn, proofs):
    if not proofs:
        return {}
    rows = conn.execute(
        "SELECT version_id, url, sha256 FROM report_material_binding_evidence "
        "WHERE version_id = ANY(?) OR url = ANY(?)",
        (
            list({proof["content_version_id"] for proof in proofs.values()}),
            list({key[0] for key in proofs}),
        ),
    ).fetchall()
    # The Hub identity stays authoritative even while a site's binding is being repaired.
    by_version = {version: (url, sha) for version, url, sha in rows}
    by_original = {(url, sha): version for version, url, sha in rows}
    accepted = {}
    for key, proof in proofs.items():
        original = (key[0], proof["raw_sha256"])
        version = proof["content_version_id"]
        if (
            by_version.get(version, original) == original
            and by_original.get(original, version) == version
        ):
            accepted[key] = proof
    return accepted


def read_chunk_versions(
    database, chunks, *, published_versions=None, data_root=None, connection=None
):
    """Resolve original provenance without changing published chunks or indexes."""
    from .postgres import DatabaseConfigurationError, DatabaseConnectionError, PostgresConnection

    published_versions = published_versions or {}
    native, legacy = {}, {}
    for url, chunk, full_text in chunks:
        if not isinstance(url, str) or not isinstance(chunk, str) or not isinstance(full_text, str):
            continue
        if chunk.startswith("cs_"):
            native[(url, chunk, hashlib.sha256(full_text.encode()).hexdigest())] = full_text
        else:
            key = (url, chunk, full_text)
            proof = published_versions.get(key)
            if _valid_chunk_version(proof):
                legacy[key] = proof
            elif data_root is not None and key not in published_versions:
                legacy[key] = None
    if not native and not legacy:
        return {}
    try:
        conn = (
            connection if connection is not None else PostgresConnection(database, read_only=True)
        )
    except (DatabaseConfigurationError, DatabaseConnectionError):
        return {}
    try:
        if not conn.table_exists("report_material_binding_evidence"):
            return {}
        proofs = {}
        if native:
            rows = conn.execute(
                "SELECT g.chunk_id, s.file_url, g.content_hash, history.payload, "
                "rv.version_id, rv.sha256, s.markdown_hash, c.markdown_content "
                "FROM global_chunks g JOIN file_chunk_sets s ON s.chunk_set_id = g.chunk_set_id "
                "LEFT JOIN report_chunk_versions history ON history.chunk_set_id = s.chunk_set_id "
                f"{_CURRENT_CHUNK_VERSION_JOINS} AND {_CATALOG_MARKDOWN_HASH} = s.markdown_hash "
                "WHERE g.chunk_id = ANY(?) AND s.status = 'ready'",
                (list({chunk for _, chunk, _ in native}),),
            ).fetchall()
            for chunk, url, content_hash, historical, version, raw_sha, md_sha, markdown in rows:
                text = native.get((url, chunk, content_hash))
                if text is None:
                    continue
                proof = historical or _verified_chunk_version(version, raw_sha, md_sha, markdown)
                if not _valid_chunk_version(proof) or proof["markdown_sha256"] != md_sha:
                    continue
                key = (url, chunk, text)
                if published_versions.get(key, proof) == proof:
                    proofs[key] = proof
        if legacy and conn.table_exists("rag_chunks"):
            # Legacy chunks without a saved proof can identify an original when the whole
            # Markdown, the current exact Hub binding and the original bytes all agree.
            rows = conn.execute(
                "SELECT s.file_url, s.chunk_id, s.content, rv.version_id, rv.sha256, "
                f"{_CATALOG_MARKDOWN_HASH}, c.markdown_content, "
                "CASE WHEN s.chunk_id = s.kb_id || ':' || s.file_url || ':' || s.chunk_index::text "
                f"AND NOT {_URL_REPLACED} AND NOT EXISTS ("
                "SELECT 1 FROM report_material_versions older "
                "WHERE older.url = f.url AND older.sha256 <> f.sha256) THEN f.local_path END "
                "FROM rag_chunks s "
                f"{_CURRENT_CHUNK_VERSION_JOINS}"
                "WHERE s.chunk_id = ANY(?)",
                (list({chunk for _, chunk, _ in legacy}),),
            ).fetchall()
            download_dir = None
            for url, chunk, text, version, raw_sha, md_sha, markdown, path in rows:
                key = (url, chunk, text)
                if key not in legacy:
                    continue
                if legacy[key]:
                    proofs[key] = legacy[key]
                elif path and text == markdown:
                    proof = _verified_chunk_version(version, raw_sha, md_sha, markdown)
                    if not _valid_chunk_version(proof):
                        continue
                    if download_dir is None:
                        from .api.services.files_write import _download_dir

                        try:
                            download_dir = _download_dir(data_root=data_root)
                        except (ValueError, OSError):
                            continue
                    if _local_original_matches(path, raw_sha, download_dir):
                        proofs[key] = proof
        return _without_identity_conflicts(conn, proofs)
    finally:
        if connection is None:
            conn.close()
