"""Check source quality on the exact originals processed by the daily collection."""

import hashlib
import re
from contextlib import closing

from . import content_hub
from .publication_dates import _publisher_page_kind, date_decision

TARGETS = ("china", "overseas")
RETRY_LIMIT = 8
CHECK_LIMIT = 100


def collection_quality_candidates(state, site, captured, processed, database):
    pending = state.setdefault("collection_quality_pending", {})
    previous = sorted(
        (item for item in pending.values() if item["site_id"] == site),
        key=lambda item: (item["last_checked"], item["url"]),
    )[:RETRY_LIMIT]
    version_ids = {
        int(value) for values in (processed.get("database") or {}).values() for value in values
    }
    current = [
        article
        for article in captured.get("downloads", [])
        if article.get("url") and article.get("raw_sha256")
    ]
    versions = {
        row.get("content_version_id")
        or (row.get("hub_version") or {}).get("content_version_id"): row
        for row in state["articles"].values()
        if site in (row.get("discovery_sites") or [])
    }
    captured_ids = {(article["url"], article["raw_sha256"]) for article in current}
    current.extend(
        article
        for article in versions.values()
        if (article["url"], article["raw_sha256"]) in captured_ids
    )
    by_original = {}
    for row in [
        *previous,
        *current,
        *(versions[key] for key in sorted(version_ids) if key in versions),
    ]:
        by_original[(row["url"], row["raw_sha256"])] = row
    candidates = []
    for row in list(by_original.values())[:CHECK_LIMIT]:
        identity = {
            "url": row["url"],
            "sha256": row["raw_sha256"],
            "version_id": row.get("content_version_id")
            or row.get("version_id")
            or (row.get("hub_version") or {}).get("content_version_id"),
        }
        candidates.append(
            {
                "identity": identity,
                "title": row.get("title") or row["url"],
                "pending_body": row.get("stage") == "pending_retry",
            }
        )
    ids = [row["identity"]["version_id"] for row in candidates if row["identity"]["version_id"]]
    cached = {}
    for version in ids:
        previous_article = versions.get(version) or {}
        enrichment = previous_article.get("enrichment") or {}
        if enrichment.get("markdown_text_variant_id") and isinstance(
            enrichment.get("markdown"), str
        ):
            cached[version] = (enrichment["markdown_text_variant_id"], enrichment["markdown"])
    try:
        readings = _read_quality_originals(database, ids, cached) if ids else {}
    except Exception:
        for candidate in candidates:
            identity = candidate["identity"]
            if identity["version_id"]:
                pending.setdefault(
                    f"{identity['url']}:{identity['sha256']}",
                    {
                        "site_id": site,
                        "url": identity["url"],
                        "raw_sha256": identity["sha256"],
                        "version_id": identity["version_id"],
                        "title": candidate["title"],
                        "last_checked": "",
                        "reasons": {},
                        "awaiting_confirmation": True,
                    },
                )
        raise
    for candidate in candidates:
        identity = candidate["identity"]
        reading = readings.get(identity["version_id"])
        if reading and (
            reading["url"] != identity["url"] or reading["sha256"] != identity["sha256"]
        ):
            reading = None
        candidate["reading"] = reading
    return candidates, len(by_original) > CHECK_LIMIT


def _read_quality_originals(database, version_ids, cached):
    with closing(content_hub._connect(database)) as connection:
        connection.set_session(readonly=True)
        with connection.cursor() as cursor:
            content_hub._require_current_schema(cursor, content_hub.HUB_SCHEMA)
            cursor.execute(
                """
                WITH cached AS (SELECT * FROM unnest(%s::bigint[],%s::bigint[]) AS known(version,variant))
                SELECT v.content_version_id,v.url_value_json,v.raw_sha256,t.text_variant_id,
                       CASE WHEN t.text_variant_id IS DISTINCT FROM cached.variant THEN t.payload_value_json END,
                       a.source_primary_category,a.date_facts_json,d.payload
                FROM content_versions v
                LEFT JOIN cached ON cached.version=v.content_version_id
                LEFT JOIN article_enrichment_annotations a USING (content_version_id)
                LEFT JOIN LATERAL (
                    SELECT m.text_variant_id,m.payload_value_json FROM text_variants m
                    WHERE m.content_version_id=v.content_version_id AND m.field_name='markdown_content'
                      AND NOT m.payload_is_null AND (a.source_text_variant_id IS NULL
                                                    OR m.text_variant_id=a.source_text_variant_id)
                    ORDER BY m.text_variant_id DESC LIMIT 1
                ) t ON TRUE
                LEFT JOIN LATERAL (
                    SELECT o.payload FROM original_date_events o WHERE o.version_id=v.content_version_id
                    ORDER BY jsonb_exists(o.payload,'operator_publication_date') DESC,o.revision DESC LIMIT 1
                ) d ON TRUE
                WHERE v.content_version_id=ANY(%s)
                """,
                (list(cached), [value[0] for value in cached.values()], list(set(version_ids))),
            )
            return {
                version: {
                    "url": content_hub._load_json(url),
                    "sha256": sha.strip(),
                    "markdown": (
                        cached[version][1]
                        if version in cached and cached[version][0] == variant
                        else (content_hub._load_json(markdown) if markdown is not None else None)
                    ),
                    "primary": primary,
                    "facts": content_hub._load_json(facts) if isinstance(facts, str) else facts,
                    "dates": dates,
                }
                for version, url, sha, variant, markdown, primary, facts, dates in cursor.fetchall()
            }


def _body_reason(markdown):
    if not isinstance(markdown, str) or not re.sub(
        r"(?im)^\s{0,3}#{1,6}[ \t]+[^\r\n]*|<!--\s*image\s*-->|\[image\]|\s+", "", markdown
    ):
        return "missing_markdown"
    suspect = re.findall(r"[\ufffd\u3400-\u4dbf\u2500-\u257f\ua500-\uabff]", markdown)
    if len(suspect) >= 12 and len(suspect) * 40 >= len(markdown):
        return "garbled_markdown"
    return None


def finish_collection_quality(state, site, day, candidates, target_results, *, truncated=False):
    pending = state.setdefault("collection_quality_pending", {})
    target_rows = {
        target: {row["version_id"]: row for row in reply.get("quality_readback", [])}
        for target, reply in target_results.items()
    }
    checked, unknown = [], 0
    for item in candidates:
        version, url, sha = (item["identity"][field] for field in ("version_id", "url", "sha256"))
        reading = item["reading"]
        key = f"{url}:{sha}"
        previous = pending.get(key, {})
        reasons = {}
        target_states = {}
        if reading:
            markdown = reading.get("markdown")
            markdown_sha = (
                hashlib.sha256(markdown.encode()).hexdigest() if isinstance(markdown, str) else None
            )
            if reason := _body_reason(markdown):
                reasons[reason] = "empty_or_obviously_unreadable_original_derivative"
            extraction = (reading.get("dates") or {}).get("extraction") or {}
            evidence = [
                fact for fact in extraction.get("evidence", []) if fact.get("scope") == "original"
            ]
            classified = (reading.get("facts") or {}).get("publication_date") or {}
            if reading["primary"] == "AI":
                for target in TARGETS:
                    reply = (target_rows.get(target) or {}).get(version, {})
                    target_states[target] = reply.get("status", "unknown")
                    if target_states[target] != "confirmed":
                        continue
                    if classified.get("value") and not reply.get("publication_date"):
                        target_states[target] = "publication_date_missing"
                        reasons["classification_date_not_public"] = classified["value"]
                    if markdown_sha and reply.get("markdown_sha256") != markdown_sha:
                        target_states[target] = "markdown_differs"
            else:
                target_states = {target: "not_applicable" for target in TARGETS}
            if _publisher_page_kind(url) and isinstance(markdown, str):
                header = next(
                    (
                        fact
                        for fact in date_decision(evidence)["publication"]["evidence"]
                        if fact.get("value")
                        and (
                            fact["location"].endswith("/datetime")
                            or fact["location"].endswith("/time")
                        )
                    ),
                    None,
                )
                if header and header["excerpt"] not in markdown:
                    reasons["html_header_missing"] = header["excerpt"]
            if (
                extraction.get("kind") == "pdf"
                and classified.get("value")
                and re.search(
                    r"\b(?:page|p\.?)\s*#?1\b|cover|封面|第\s*1\s*页",
                    classified.get("location", ""),
                    re.I,
                )
                and not any(fact.get("value") == classified["value"] for fact in evidence)
            ):
                reasons["cover_date_unconfirmed"] = (
                    extraction.get("reason") or classified["evidence"]
                )
        elif item["pending_body"]:
            reasons["missing_markdown"] = "archive_processing_incomplete"
        if not reading:
            target_states = {target: "unknown" for target in TARGETS}
        readback_unknown = not reading or (
            reading["primary"] == "AI"
            and any(
                status in {"unknown", "original_pending", "identity_conflict"}
                for status in target_states.values()
            )
        )
        body_not_confirmed = "markdown_differs" in target_states.values()
        awaiting_confirmation = readback_unknown or body_not_confirmed
        unknown += int(awaiting_confirmation)
        if readback_unknown:
            reasons.update(
                {
                    reason: detail
                    for reason, detail in previous.get("reasons", {}).items()
                    if reason not in reasons
                }
            )
        elif body_not_confirmed:
            for reason in {"html_header_missing", "missing_markdown", "garbled_markdown"}:
                if reason in previous.get("reasons", {}):
                    reasons.setdefault(reason, previous["reasons"][reason])
        recovered = sorted(set(previous.get("reasons", ())) - reasons.keys())
        if not reasons and not previous and not awaiting_confirmation:
            continue
        row = {
            "site_id": site,
            "url": url,
            "raw_sha256": sha,
            "version_id": version,
            "last_checked": day,
            "title": item["title"],
            "targets": target_states,
            "reasons": reasons,
            "recovered": recovered,
            "retry": bool(previous),
            "awaiting_confirmation": awaiting_confirmation,
        }
        checked.append(row)
        if reasons or awaiting_confirmation:
            pending[key] = row
        else:
            pending.pop(key, None)
    return {
        "status": "partial" if unknown or truncated else "checked",
        "checked_count": len(candidates) - unknown,
        "unknown_count": unknown,
        "cases": checked,
        "truncated": truncated,
    }
