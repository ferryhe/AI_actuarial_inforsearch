"""Append-only Hub feed for evidence bound to archived originals."""

import hashlib
import json
from contextlib import closing

from psycopg2.extras import DictCursor, Json

from . import content_hub as hub
from .publication_date_site import validate_publication_reference
from .publication_dates import (
    date_decision,
    normalize_date,
    operator_publication_decision,
    pending_date_decisions,
    pending_report_date_subjects,
    report_date_bindings,
    select_original_date_title,
)
from .report_materials import _kind, _read_raw, _url, _version


def _latest(cursor, version_id):
    cursor.execute(
        "SELECT payload FROM original_date_events WHERE version_id = %s "
        "ORDER BY jsonb_exists(payload, 'operator_publication_date') DESC, revision DESC LIMIT 1",
        (version_id,),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _report_bindings(cursor, page):
    if not any(fact["scope"] == "report" for fact in page["extraction"]["evidence"]):
        return {}
    cursor.execute(
        "SELECT evidence_key, payload FROM report_attachment_evidence "
        "WHERE page_version_id = %s ORDER BY evidence_key",
        (page["source_version"]["version_id"],),
    )
    return report_date_bindings(page, cursor.fetchall(), lambda id_: _latest(cursor, id_))


def _plan(cursor, version_id, url, sha256, raw, status):
    cursor.execute(
        "SELECT payload_value_json FROM text_variants WHERE content_version_id = %s "
        "AND field_name = 'title' AND NOT payload_is_null ORDER BY text_variant_id",
        (version_id,),
    )
    titles = [json.loads(encoded) for (encoded,) in cursor.fetchall()]
    cursor.execute(
        "SELECT legacy_metadata_json::jsonb->'date_hint' FROM source_file_observations "
        "WHERE content_version_id = %s AND legacy_metadata_json::jsonb->>'date_hint' IS NOT NULL "
        "ORDER BY source_snapshot_id LIMIT 1",
        (version_id,),
    )
    hint = cursor.fetchone()
    if raw is not None:
        proof = select_original_date_title(raw, url, titles)
    else:
        proof = {
            "title": next((title for title in titles if isinstance(title, str)), ""),
            "extraction": {
                "kind": "unavailable",
                "language": "",
                "evidence": [],
                "reason": f"original_{status}",
            },
        }
    return {
        "source_version": {"version_id": version_id, "url": url, "sha256": sha256},
        **proof,
        "directory_hint": hint[0] if hint else None,
    }


def _lock_date_events(cursor, schema):
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"original-dates:{schema}",),
    )


def _keep_reviewed_dates(finding, prior):
    return {
        **{
            key: prior[key]
            for key in ("operator_publication_date", "publication_reference")
            if prior and key in prior
        },
        **finding,
    }


def _append(cursor, finding):
    version_id = finding["source_version"]["version_id"]
    prior = _latest(cursor, version_id)
    finding = _keep_reviewed_dates(finding, prior)
    if prior == finding:
        return False
    cursor.execute(
        "INSERT INTO original_date_events(revision, version_id, payload) "
        "SELECT COALESCE(MAX(revision), 0) + 1, %s, %s FROM original_date_events",
        (version_id, Json(finding)),
    )
    return True


def capture_original_dates(cursor, schema, version_id, url, sha256, raw):
    """Record the raw evidence in the live capture's transaction, without changing its manifest."""
    if _kind(raw) in {"html", "pdf"}:
        _lock_date_events(cursor, schema)
        _append(cursor, _plan(cursor, version_id, url, sha256, raw, "verified"))


def original_date_record(cursor, version_id):
    return _latest(cursor, version_id)


def register_publication_references(root, records, *, database_url=None, schema=hub.HUB_SCHEMA):
    """Append reviewed references for a batch of exact originals in one transaction."""
    changed = []
    with (
        closing(hub._connect(database_url)) as connection,
        connection.cursor(cursor_factory=DictCursor) as cursor,
    ):
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        _lock_date_events(cursor, schema)
        for identity, reference in records:
            validate_publication_reference(reference)
            version = _version(cursor, identity)
            raw, status = _read_raw(root, version)
            if (
                not version
                or version["version_id"] != identity["version_id"]
                or status != "verified"
            ):
                raise ValueError(
                    f"exact original could not be verified for {identity['version_id']}"
                )
            finding = _latest(cursor, version["version_id"]) or _plan(
                cursor, version["version_id"], identity["url"], identity["sha256"], raw, status
            )
            if finding["source_version"] != identity:
                raise ValueError("reference does not match the archived date event")
            if _append(cursor, {**finding, "publication_reference": reference}):
                changed.append(version["version_id"])
        connection.commit()
    return changed


def register_operator_publication_date(
    root, version_id, url, sha256, value, *, database_url=None, schema=hub.HUB_SCHEMA
):
    """Register an operator-supplied date without changing the original or intake time."""
    if (
        type(version_id) is not int
        or version_id < 1
        or not isinstance(value, str)
        or normalize_date(value) != value
    ):
        raise ValueError("invalid version or publication date")
    with (
        closing(hub._connect(database_url)) as connection,
        connection.cursor(cursor_factory=DictCursor) as cursor,
    ):
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        _lock_date_events(cursor, schema)
        version = _version(cursor, {"url": url, "sha256": sha256})
        raw, status = _read_raw(root, version)
        if not version or version["version_id"] != version_id or status != "verified":
            raise ValueError("exact original version could not be verified")
        finding = _plan(cursor, version_id, url, sha256, raw, status)
        finding["operator_publication_date"] = value
        changed = _append(cursor, finding)
        connection.commit()
        return {"version_id": version_id, "value": value, "changed": changed}


def catalog_original_publications(version_ids, database_url, *, schema=hub.HUB_SCHEMA):
    if not version_ids:
        return {}
    with closing(hub._connect(database_url)) as connection, connection.cursor() as cursor:
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        cursor.execute(
            "SELECT DISTINCT ON (version_id) version_id, payload FROM original_date_events "
            "WHERE version_id = ANY(%s) ORDER BY version_id, "
            "jsonb_exists(payload, 'operator_publication_date') DESC, revision DESC",
            (list(version_ids),),
        )
        publications = {}
        for version, event in cursor.fetchall():
            extraction = event["extraction"]
            own = [fact for fact in extraction["evidence"] if fact["scope"] == "original"]
            publications[str(version)] = (
                operator_publication_decision(event)
                or date_decision(own, extraction["reason"])["publication"]
            )
        return publications


def date_projection_page(after, *, database_url=None, schema=hub.HUB_SCHEMA, limit=100):
    with closing(hub._connect(database_url)) as connection, connection.cursor() as cursor:
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        cursor.execute(
            "SELECT e.revision, e.payload, EXISTS (SELECT 1 FROM content_versions other "
            "WHERE other.url_identity_sha256 = v.url_identity_sha256 "
            "AND other.content_version_id <> v.content_version_id) "
            "FROM original_date_events e JOIN content_versions v ON v.content_version_id = e.version_id "
            "WHERE e.revision > %s ORDER BY e.revision LIMIT %s",
            (after, limit),
        )
        # Current archive multiplicity is transport metadata, separate from an immutable event.
        return [
            {"revision": revision, **payload, "hub_multiple_versions": multiple}
            for revision, payload, multiple in cursor.fetchall()
        ]


def backfill_original_dates(
    root,
    *,
    database_url=None,
    schema=hub.HUB_SCHEMA,
    after=0,
    limit=100,
    version_ids=(),
    apply=False,
    expected_preview=None,
):
    """Review one ordered page or explicit version selection, then optionally append its findings."""
    if after < 0 or not 1 <= limit <= 100 or len(version_ids) > limit:
        raise ValueError(
            "date backfill requires a nonnegative cursor and a limit of 1–100 versions"
        )
    guards = None
    if expected_preview is not None:
        if not apply or expected_preview.get("mode") != "preview":
            raise ValueError("applying dates with a preview requires the original preview output")
        guards = {
            entry["source_version"]["version_id"]: entry for entry in expected_preview["versions"]
        }
        if not guards or set(guards) != set(version_ids):
            raise ValueError("date preview must match the explicitly selected version IDs")
    output = {
        "schema_version": 1,
        "mode": "apply" if apply else "preview",
        "next_after_version": after,
        "has_more": False,
        "changed": 0,
        "versions": [],
        "pending": [],
    }
    with (
        closing(hub._connect(database_url)) as connection,
        connection.cursor(cursor_factory=DictCursor) as cursor,
    ):
        if not apply:
            connection.set_session(readonly=True)
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        cursor.execute(
            "SELECT content_version_id, url_value_json, raw_sha256 FROM content_versions "
            "WHERE content_version_id > %s AND (%s OR content_version_id = ANY(%s)) "
            "ORDER BY content_version_id LIMIT %s",
            (after, not version_ids, list(version_ids), limit + 1),
        )
        rows = cursor.fetchall()
        if version_ids and set(version_ids) != {row[0] for row in rows}:
            raise ValueError("one or more requested Hub versions are missing or precede the cursor")
        if apply and rows:
            _lock_date_events(cursor, schema)
        output["has_more"] = len(rows) > limit
        for version_id, encoded_url, sha256 in rows[:limit]:
            output["next_after_version"] = version_id
            url = json.loads(encoded_url)
            if not isinstance(url, str) or not _url(url) or not sha256:
                output["pending"].append(
                    {"version_id": version_id, "url": url, "reason": "original_identity_missing"}
                )
                continue
            record = _version(cursor, {"url": url, "sha256": sha256})
            raw, status = _read_raw(root, record)
            finding = _plan(cursor, version_id, url, sha256, raw, status)
            # An archive outage does not invalidate a previous proof of immutable bytes.
            prior = _latest(cursor, version_id)
            if raw is None and prior and prior["extraction"]["kind"] in {"html", "pdf"}:
                finding = prior
            finding = _keep_reviewed_dates(finding, prior)
            before = _date_fingerprint(prior)
            candidate = _date_fingerprint(finding)
            disposition = "kept" if prior == finding else "changed"
            if raw is None:
                disposition = "pending"
            if guards is not None:
                expected = guards[version_id]
                if (
                    expected["source_version"] != finding["source_version"]
                    or expected["candidate_sha256"] != candidate
                    or before not in {candidate, expected["previous_sha256"]}
                ):
                    disposition = "conflict"
            extraction = finding["extraction"]
            own = [fact for fact in extraction["evidence"] if fact["scope"] == "original"]
            dates = date_decision(own, extraction["reason"])
            if registered := operator_publication_decision(finding):
                dates["publication"] = registered
            output["versions"].append(
                {
                    **finding,
                    "archive_status": status,
                    "dates": dates,
                    "previous_sha256": before,
                    "candidate_sha256": candidate,
                    "disposition": disposition,
                }
            )
            output["pending"].extend(
                pending_report_date_subjects(finding, _report_bindings(cursor, finding))
            )
            if raw is None:
                output["pending"].append(
                    {**finding["source_version"], "reason": f"original_{status}"}
                )
            for semantic, decision in pending_date_decisions(dates):
                if raw is not None or semantic != "publication":
                    output["pending"].append(
                        {
                            **finding["source_version"],
                            "semantic": semantic,
                            "reason": decision["reason"],
                            **({"evidence": decision["evidence"]} if decision["evidence"] else {}),
                        }
                    )
            if disposition == "conflict":
                output["pending"].append(
                    {
                        **finding["source_version"],
                        "reason": "date_preview_state_changed",
                    }
                )
            if apply and disposition != "conflict" and (guards is None or raw is not None):
                output["changed"] += int(_append(cursor, finding))
        if apply:
            connection.commit()
    return output


def _date_fingerprint(finding):
    return hashlib.sha256(hub._canonical_json(finding).encode("utf-8")).hexdigest()
