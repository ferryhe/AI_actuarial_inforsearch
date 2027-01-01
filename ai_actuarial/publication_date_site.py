"""Verify the Hub date feed against originals held by this serving site."""

import hashlib
import json
import re

from .publication_dates import (
    confirmed_report_attachment,
    date_decision,
    markdown_publication_quote_offset,
    markdown_quote_dates_report,
    normalize_date,
    operator_publication_decision,
    original_date_title_matches,
    pending_date_decisions,
    pending_report_date_subjects,
    report_date_bindings,
    reviewed_catalog_publication_date,
    select_original_date_title,
)
from .report_material_site import LEGACY_URL_FIRST_SEEN, _catalog_version, _digest, _json, _positive
from .report_materials import _title, _url

_NEWER_DATE_EVENT = (
    "(jsonb_exists(newer.payload, 'operator_publication_date')::int, newer.revision) > "
    "(jsonb_exists(e.payload, 'operator_publication_date')::int, e.revision)"
)


def _identity(owned):
    return owned["version_id"], owned["url"], owned["sha256"]


def validate_publication_reference(reference):
    if reference is None:
        return
    keys = {"value", "kind", "scope", "source_url", "observation", "observed_version"}
    if not isinstance(reference, dict) or set(reference) - keys:
        raise ValueError("invalid publication reference fields")
    value, source = reference.get("value"), reference.get("source_url")
    observation, version = reference.get("observation"), reference.get("observed_version")
    if not (
        isinstance(value, str)
        and len(value) == 10
        and normalize_date(value) == value
        and isinstance(source, str)
        and _url(source)
        and reference.get("kind") in {"observed_public", "public_by"}
        and reference.get("scope") in {"exact_version", "related_copy", "prior_page"}
        and isinstance(observation, str)
        and 0 < len(observation) <= 160
        and isinstance(version, str)
        and 0 < len(version) <= 160
    ):
        raise ValueError("invalid publication reference evidence")


def publication_references(storage, urls):
    if not urls:
        return {}
    rows = storage._conn.execute(
        """SELECT ref.payload FROM (
            SELECT DISTINCT ON (version_id) version_id, payload
            FROM original_date_events
            WHERE url = ANY(?) AND jsonb_exists(payload, 'publication_reference')
            ORDER BY version_id, revision DESC
        ) ref
        JOIN LATERAL (
            SELECT payload, verification FROM original_date_events
            WHERE version_id = ref.version_id
            ORDER BY jsonb_exists(payload, 'operator_publication_date') DESC, revision DESC
            LIMIT 1
        ) latest ON latest.verification = 'verified'
          AND NOT jsonb_exists(latest.payload, 'operator_publication_date')
        WHERE jsonb_typeof(ref.payload->'publication_reference') = 'object'""",
        (list(urls),),
    ).fetchall()
    result = {}
    for (event,) in rows:
        identity = event["source_version"]
        if not _binding_conflict(storage, *_identity(identity)):
            result[identity["url"], identity["sha256"]] = {
                **event["publication_reference"],
                "version_id": identity["version_id"],
            }
    return result


def _binding_conflict(storage, version_id, url, sha256):
    identity = (version_id, url, sha256)
    prior = storage._conn.execute(
        "SELECT version_id, url, sha256, NULL FROM report_material_versions "
        "WHERE version_id = ? OR (url, sha256) = (?, ?) UNION ALL "
        "SELECT version_id, url, sha256, status FROM report_material_binding_evidence "
        "WHERE version_id = ? OR (url, sha256) = (?, ?) UNION ALL "
        "SELECT version_id, url, sha256, NULL FROM original_date_events "
        "WHERE version_id = ? OR (url, sha256) = (?, ?)",
        identity * 3,
    ).fetchall()
    observed = _catalog_version(storage, url, sha256)
    return (observed is not None and (not _positive(observed) or observed != version_id)) or any(
        tuple(row[:3]) != identity or row[3] == "conflict" for row in prior
    )


def _verify(storage, event):
    from .api.services.files_write import FileWriteError, _download_dir, resolve_local_original_path

    version_id, url, sha256 = _identity(event["source_version"])
    if _binding_conflict(storage, version_id, url, sha256):
        return "local_version_conflict"
    local = storage._conn.execute(
        "SELECT local_path FROM files WHERE url = ? AND sha256 = ? AND deleted_at IS NULL",
        (url, sha256),
    ).fetchone()
    path = local[0] if local else None
    if (
        not path
        and storage._conn.execute(
            "SELECT 1 FROM report_material_versions WHERE (version_id, url, sha256) = (?, ?, ?) "
            "UNION ALL SELECT 1 FROM original_date_events WHERE (version_id, url, sha256) = (?, ?, ?) "
            "AND legacy_first_seen IS NOT NULL",
            (version_id, url, sha256) * 2,
        ).fetchone()
    ):
        blob = storage.get_blob(sha256)
        path = blob["canonical_path"] if blob else None
    if not path:
        return "local_exact_original_missing"
    if event["extraction"]["kind"] == "unavailable":
        return event["extraction"]["reason"]
    try:
        raw = resolve_local_original_path(
            path, download_dir=_download_dir(data_root=storage.data_root)
        ).read_bytes()
    except (FileWriteError, OSError, ValueError):
        return "local_original_unavailable"
    if hashlib.sha256(raw).hexdigest() != sha256:
        return "local_original_checksum_mismatch"
    proof = select_original_date_title(raw, url, event.get("title_candidates") or (event["title"],))
    if any(proof.get(key) != event.get(key) for key in ("title", "title_candidates", "extraction")):
        return "local_evidence_mismatch"
    return "verified"


def _legacy_first_seen(storage, event):
    version_id, url, sha256 = _identity(event["source_version"])
    row = storage._conn.execute(
        f"SELECT ({LEGACY_URL_FIRST_SEEN}) FROM files f "
        "WHERE (f.url, f.sha256) = (?, ?) AND f.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM report_material_versions known WHERE known.url = f.url "
        "AND (known.version_id <> ? OR known.sha256 <> f.sha256 "
        "OR NULLIF(known.first_seen, '') IS NOT NULL OR known.url_time_conflicted)) "
        "AND NOT EXISTS (SELECT 1 FROM report_material_binding_evidence known WHERE known.url = f.url "
        "AND (known.multiple_versions IS TRUE OR known.version_id <> ?)) "
        "AND NOT EXISTS (SELECT 1 FROM original_date_events known WHERE known.url = f.url "
        "AND (known.hub_multiple_versions IS TRUE OR known.version_id <> ?))",
        (url, sha256, version_id, version_id, version_id),
    ).fetchone()
    return row[0] if row and storage._parse_iso_to_utc(row[0]) is not None else None


def apply_date_projection(payload, *, storage_factory=None):
    """Commit one contiguous page independently of the other site and of report grouping."""
    from .storage import Storage

    target, events = payload.get("target"), payload.get("events")
    if payload.get("schema_version") != 1 or target not in {"china", "overseas"}:
        raise ValueError("invalid original date projection contract")
    if not isinstance(events, list) or len(events) > 100:
        raise ValueError("original date sync requires at most 100 events")
    pending_after = payload.get("pending_after_version", 0)
    if type(pending_after) is not int or pending_after < 0:
        raise ValueError("pending-after-version must be nonnegative")
    storage = storage_factory() if storage_factory else Storage.open_existing()
    try:
        with storage.transaction(immediate=True):
            storage._lock_postgres_key("original-dates", "projection")
            current = storage._conn.execute(
                "SELECT COALESCE(MAX(revision), 0) FROM original_date_events"
            ).fetchone()[0]
            for received in events:
                event = dict(received)
                multiple = event.pop("hub_multiple_versions", None)
                if multiple is not None and type(multiple) is not bool:
                    raise ValueError("invalid Hub original version multiplicity")
                revision = event["revision"]
                version_id, url, sha256 = _identity(event["source_version"])
                if not (
                    _positive(revision) and _positive(version_id) and _url(url) and _digest(sha256)
                ):
                    raise ValueError("invalid original date event identity")
                validate_publication_reference(event.get("publication_reference"))
                if revision <= current:
                    prior = storage._conn.execute(
                        "SELECT payload FROM original_date_events WHERE revision = ?", (revision,)
                    ).fetchone()
                    if not prior or prior[0] != event:
                        raise ValueError("conflicting replayed Hub original date revision")
                    if multiple is True:
                        storage._conn.execute(
                            "UPDATE original_date_events SET hub_multiple_versions = TRUE WHERE revision = ? "
                            "AND hub_multiple_versions IS DISTINCT FROM TRUE",
                            (revision,),
                        )
                    continue
                if revision != current + 1:
                    raise ValueError("Hub original date projection revision is missing")
                storage._conn.execute(
                    "INSERT INTO original_date_events "
                    "(revision, version_id, url, sha256, payload, hub_multiple_versions) "
                    "VALUES (?, ?, ?, ?, CAST(? AS jsonb), ?)",
                    (revision, version_id, url, sha256, _json(event), multiple),
                )
                current = revision
            for revision, event, multiple in storage._conn.execute(
                "SELECT e.revision, e.payload, e.hub_multiple_versions FROM original_date_events e "
                "WHERE e.verification IS DISTINCT FROM 'verified' AND NOT EXISTS ("
                "SELECT 1 FROM original_date_events newer WHERE newer.version_id = e.version_id AND "
                f"{_NEWER_DATE_EVENT}) "
                "ORDER BY e.checked_at NULLS FIRST, e.revision LIMIT 100"
            ).fetchall():
                if multiple is False:
                    storage._lock_postgres_key("file", event["source_version"]["url"])
                status = _verify(storage, event)
                first_seen = (
                    _legacy_first_seen(storage, event)
                    if multiple is False and status == "verified"
                    else None
                )
                storage._conn.execute(
                    "UPDATE original_date_events SET verification = ?, legacy_first_seen = ?, "
                    "checked_at = clock_timestamp() WHERE revision = ?",
                    (status, first_seen, revision),
                )
        reviewed_page = storage._conn.execute(
            "SELECT e.payload, e.verification FROM original_date_events e WHERE e.version_id > ? AND NOT EXISTS ("
            "SELECT 1 FROM original_date_events newer WHERE newer.version_id = e.version_id AND "
            f"{_NEWER_DATE_EVENT}) "
            "ORDER BY e.version_id LIMIT 101",
            (pending_after,),
        ).fetchall()
        pending = []
        for event, verification in reviewed_page[:100]:
            identity = event["source_version"]
            local = _current_local(storage, identity)
            status = _local_verification(storage, event, verification)
            dates = version_date_decision(storage, event, status, local=local)
            bindings = (
                _report_bindings(storage, event)
                if status == "verified"
                and (not local or original_date_title_matches(event, local["title"]))
                else {}
            )
            pending.extend(pending_report_date_subjects(event, bindings))
            for semantic, decision in pending_date_decisions(dates):
                pending.append(
                    {
                        **identity,
                        "semantic": semantic,
                        "reason": decision["reason"],
                        **({"evidence": decision["evidence"]} if decision["evidence"] else {}),
                    }
                )
            if local and event["extraction"]["kind"] == "pdf":
                material = version_date_decision(storage, event, status, local=local, material=True)
                for semantic, decision in pending_date_decisions(material):
                    if decision["reason"] == "conflicting_dates" and any(
                        fact.get("attachment_evidence_key") for fact in decision["evidence"]
                    ):
                        pending.append(
                            {
                                **identity,
                                "semantic": semantic,
                                "reason": "conflicting_dates",
                                "scope": "material",
                                "evidence": decision["evidence"],
                            }
                        )
        return {
            "schema_version": 1,
            "target": target,
            "date_revision": current,
            "pending_dates": pending,
            **(
                {"quality_readback": _quality_readback(storage, payload["quality_versions"])}
                if payload.get("quality_versions")
                else {}
            ),
            **(
                {
                    "pending_dates_next_after_version": reviewed_page[99][0]["source_version"][
                        "version_id"
                    ]
                }
                if len(reviewed_page) > 100
                else {}
            ),
        }
    finally:
        storage.close()


def _latest(storage, *, version_id=None, url=None, sha256=None):
    if version_id is not None:
        where, values = "version_id = ?", (version_id,)
    else:
        where, values = "url = ? AND sha256 = ?", (url, sha256)
    row = storage._conn.execute(
        f"SELECT payload, verification FROM original_date_events WHERE {where} "
        "ORDER BY jsonb_exists(payload, 'operator_publication_date') DESC, revision DESC LIMIT 1",
        values,
    ).fetchone()
    if not row:
        return None, "exact_date_evidence_missing"
    event, status = row
    return event, _local_verification(storage, event, status)


def _local_verification(storage, event, status):
    if _binding_conflict(storage, *_identity(event["source_version"])):
        return "local_version_conflict"
    return status or "site_verification_pending"


def _bound_fact(event, fact, describes, *, relation=None):
    return {
        **fact,
        "source_version": event["source_version"],
        "describes_version": describes,
        "language": event["extraction"]["language"],
        "source_format": event["extraction"]["kind"],
        **({"attachment_evidence_key": relation} if relation else {}),
    }


def _existing_markdown_fact(storage, local, identity, *, is_pdf, exact_catalog=False):
    if not local:
        return []
    enrichment = (local.get("bilingual_metadata") or {}).get("hub_enrichment") or {}
    markdown = local.get("markdown_content")
    if (
        not isinstance(markdown, str)
        or enrichment.get("content_version_id") != identity["version_id"]
    ):
        return []
    if hashlib.sha256(markdown.encode()).hexdigest() != enrichment.get("markdown_sha256"):
        return []
    fact = (enrichment.get("date_facts") or {}).get("publication_date") or {}
    quote, value = fact.get("evidence"), fact.get("value")
    if (
        (local["url"], local["sha256"]) == (identity["url"], identity["sha256"])
        and (
            exact_catalog
            or _catalog_version(storage, identity["url"], identity["sha256"])
            == identity["version_id"]
        )
        and fact.get("semantic") == "publication"
        and isinstance(quote, str)
        and quote.strip()
        and isinstance(value, str)
        and normalize_date(value) == value
        and fact.get("precision") == {4: "year", 7: "month", 10: "day"}.get(len(value))
        and (
            offset := markdown_publication_quote_offset(
                markdown, quote, value, local["title"], html=not is_pdf
            )
        )
        is not None
    ):
        return [
            {
                "value": value,
                "precision": fact["precision"],
                "semantic": "publication",
                "scope": "original",
                "excerpt": quote,
                "location": f"Markdown character {offset}",
                "markdown_text_variant_id": enrichment.get("markdown_text_variant_id"),
                "markdown_sha256": enrichment["markdown_sha256"],
                "source_format": "markdown",
                "source_version": identity,
                "describes_version": identity,
            }
        ]
    return []


def _current_local(storage, identity):
    local = storage.get_file_with_catalog(identity["url"])
    if (
        local
        and local["sha256"] == identity["sha256"]
        and local.get("local_path")
        and not local.get("deleted_at")
    ):
        return local
    return None


def _markdown_facts(
    storage, local, identity, frozen_dates, *, original_kind=None, exact_catalog=False
):
    url = identity["url"]
    frozen_version = _snapshot_member_version(frozen_dates, url) == identity["version_id"]
    is_pdf = original_kind == "pdf"
    if original_kind not in {"html", "pdf"}:
        source = local or (storage.get_blob(identity["sha256"]) if frozen_version else None)
        media = ((source or {}).get("content_type") or "").partition(";")[0].strip().lower()
        is_pdf = media == "application/pdf"
    facts = _existing_markdown_fact(
        storage, local, identity, is_pdf=is_pdf, exact_catalog=exact_catalog
    )
    if not frozen_version:
        return facts
    public_identity = public_version(identity)
    decision = frozen_dates[url].get("date_evidence") or {}
    for fact in decision.get("evidence", []):
        value, excerpt = fact.get("value"), fact.get("excerpt")
        if (
            fact.get("source_format") != "markdown"
            or fact.get("semantic") != "publication"
            or fact.get("scope") != "original"
            or fact.get("source_version") != public_identity
            or fact.get("describes_version") != public_identity
            or not _digest(fact.get("markdown_sha256"))
            or not isinstance(value, str)
            or normalize_date(value) != value
            or not isinstance(excerpt, str)
            or not excerpt.strip()
            or (not is_pdf and markdown_quote_dates_report(excerpt, value))
            or fact.get("precision") != {4: "year", 7: "month", 10: "day"}.get(len(value))
        ):
            continue
        retained = {**fact, "source_version": identity, "describes_version": identity}
        if retained not in facts:
            facts.append(retained)
    return facts


def _snapshot_member_version(frozen_dates, url):
    member = frozen_dates.get(url) if isinstance(frozen_dates, dict) else None
    version = member.get("version") if isinstance(member, dict) else None
    return (
        version.get("version_id")
        if isinstance(version, dict) and version.get("url") == url
        else None
    )


def weekly_original_fingerprint(sha256):
    """Let a frozen release verify its original without disclosing the raw checksum."""
    return hashlib.sha256(bytes.fromhex(sha256)).hexdigest() if _digest(sha256) else None


def _frozen_weekly_matches(frozen_dates, url, rows):
    frozen = frozen_dates.get(url)
    if not isinstance(frozen, dict):
        return []
    version = _snapshot_member_version(frozen_dates, url)
    fingerprint = frozen.get("original_fingerprint")
    if frozen.get("version") is not None and not _positive(version):
        return []
    if version is None and not _digest(fingerprint):
        return []
    return [
        row
        for row in rows
        if (version is None or row[0] == version)
        and (fingerprint is None or weekly_original_fingerprint(row[1]) == fingerprint)
    ]


def _report_bindings(storage, page):
    if not any(fact["scope"] == "report" for fact in page["extraction"]["evidence"]):
        return {}
    links = storage._conn.execute(
        "SELECT evidence_key, payload FROM report_attachment_evidence "
        "WHERE page_version_id = ? ORDER BY evidence_key",
        (page["source_version"]["version_id"],),
    ).fetchall()

    def load_body(version_id):
        body, status = _latest(storage, version_id=version_id)
        if status != "verified":
            return None
        local = _current_local(storage, body["source_version"])
        if local and _title(local["title"] or "") != _title(body["title"]):
            return None
        return body

    return report_date_bindings(page, links, load_body)


def _report_facts(storage, event, *, snapshot=None, frozen_dates=None):
    describes = event["source_version"]
    language = event["extraction"]["language"]
    if event["extraction"]["kind"] != "pdf" or not language:
        return []
    evidence = []
    source_versions = {}
    for (page_id,) in storage._conn.execute(
        "SELECT DISTINCT page_version_id FROM report_attachment_evidence "
        "WHERE target_version_id = ? ORDER BY page_version_id",
        (describes["version_id"],),
    ).fetchall():
        page, status = _latest(storage, version_id=page_id)
        if not page or status != "verified" or page["extraction"]["language"] != language:
            continue
        source = page["source_version"]
        if snapshot is not None:
            url = source["url"]
            if url not in source_versions:
                rows = _versions_at_url(storage, url)
                generated_at = snapshot["generated_at"]
                if isinstance(frozen_dates, dict) and url in frozen_dates:
                    possible = _frozen_weekly_matches(frozen_dates, url, rows)
                else:
                    possible = _possible_weekly_versions(storage, rows, url, generated_at)
                parse = storage._parse_iso_to_utc
                generated = parse(generated_at)
                source_versions[url] = (
                    possible[0][0]
                    if len(possible) == 1
                    and generated is not None
                    and (first_seen := parse(possible[0][2])) is not None
                    and first_seen <= generated
                    else None
                )
            if source_versions[url] != source["version_id"]:
                continue
        else:
            local = _current_local(storage, source)
            if not local or _title(local["title"] or "") != _title(page["title"]):
                continue
        for index, (body, keys) in _report_bindings(storage, page).items():
            if body == describes:
                fact = page["extraction"]["evidence"][index]
                evidence.extend(_bound_fact(page, fact, body, relation=key) for key in keys)
    return evidence


def version_date_decision(
    storage,
    event,
    status,
    *,
    local=None,
    material=False,
    snapshot=None,
    frozen_dates=None,
    exact_catalog=False,
):
    if not event or status == "local_version_conflict":
        return date_decision([], status)
    if (
        snapshot is None
        and status == "verified"
        and (registered := operator_publication_decision(event))
    ):
        return {"publication": registered}
    identity = event["source_version"]
    extraction = event["extraction"]
    if extraction["reason"] in {"original_title_ambiguous", "original_page_identity_conflict"}:
        return date_decision([], extraction["reason"])
    title_disagrees = local and not original_date_title_matches(event, local.get("title"))
    if title_disagrees or extraction["reason"] == "original_title_or_url_unconfirmed":
        if any(
            re.search(r"\b(?:chinese|translation|translated)\b|译[文本]|中文版", title, re.I)
            for title in (event["title"], (local or {}).get("title") or "")
        ):
            return date_decision([], "original_language_version_unconfirmed")
        if title_disagrees:
            return date_decision([], "local_title_unconfirmed")
        return date_decision(
            _markdown_facts(
                storage,
                local,
                identity,
                frozen_dates,
                original_kind=extraction["kind"],
                exact_catalog=exact_catalog,
            ),
            extraction["reason"],
        )
    facts = _markdown_facts(
        storage,
        local,
        identity,
        frozen_dates,
        original_kind=extraction["kind"],
        exact_catalog=exact_catalog,
    )
    if status != "verified":
        return date_decision(facts, status)
    facts.extend(
        _bound_fact(event, fact, identity)
        for fact in extraction["evidence"]
        if fact["scope"] == "original"
    )
    if material:
        facts += _report_facts(storage, event, snapshot=snapshot, frozen_dates=frozen_dates)
    return date_decision(facts, extraction["reason"], prioritize_sources=snapshot is None)


def _dates_without_exact_event(has_history):
    return date_decision([], "local_exact_version_unconfirmed") if has_history else None


def _quality_readback(storage, identities):
    if (
        not isinstance(identities, list)
        or len(identities) > 100
        or any(
            not (_positive(row["version_id"]) and _url(row["url"]) and _digest(row["sha256"]))
            for row in identities
        )
    ):
        raise ValueError("quality readback requires up to 100 exact original identities")
    rows = storage._conn.execute(
        """
        WITH selected AS (
          SELECT * FROM jsonb_to_recordset(CAST(? AS jsonb)) AS wanted(version_id bigint, url text, sha256 text)
        )
        SELECT wanted.version_id, f.url, f.sha256, f.title, f.published_time,
               c.markdown_content, c.bilingual_metadata_json, e.payload, e.verification,
               EXISTS (SELECT 1 FROM original_date_events h WHERE h.url = wanted.url),
               EXISTS (
                   SELECT 1 FROM report_material_versions m
                   WHERE (m.version_id = wanted.version_id OR (m.url,m.sha256) = (wanted.url,wanted.sha256))
                     AND (m.version_id,m.url,m.sha256) <> (wanted.version_id,wanted.url,wanted.sha256)
                   UNION ALL
                   SELECT 1 FROM report_material_binding_evidence b
                   WHERE (b.version_id = wanted.version_id OR (b.url,b.sha256) = (wanted.url,wanted.sha256))
                     AND ((b.version_id,b.url,b.sha256) <> (wanted.version_id,wanted.url,wanted.sha256)
                          OR b.status = 'conflict')
                   UNION ALL
                   SELECT 1 FROM original_date_events d
                   WHERE (d.version_id = wanted.version_id OR (d.url,d.sha256) = (wanted.url,wanted.sha256))
                     AND (d.version_id,d.url,d.sha256) <> (wanted.version_id,wanted.url,wanted.sha256)
               )
        FROM selected wanted
        LEFT JOIN files f ON (f.url,f.sha256) = (wanted.url,wanted.sha256)
             AND f.deleted_at IS NULL AND COALESCE(f.local_path,'') <> ''
        LEFT JOIN catalog_items c ON (c.file_url,c.sha256) = (f.url,f.sha256)
        LEFT JOIN LATERAL (
          SELECT d.payload,d.verification FROM original_date_events d
          WHERE (d.version_id,d.url,d.sha256) = (wanted.version_id,wanted.url,wanted.sha256)
          ORDER BY jsonb_exists(d.payload,'operator_publication_date') DESC,d.revision DESC LIMIT 1
        ) e ON TRUE
        """,
        (json.dumps(identities),),
    ).fetchall()
    result = []
    for (
        version,
        url,
        sha,
        title,
        filed_date,
        markdown,
        metadata,
        event,
        status,
        history,
        conflict,
    ) in rows:
        if not url:
            result.append({"version_id": version, "status": "original_pending"})
            continue
        packages = storage._decode_bilingual_metadata(metadata)
        bound_version = (packages.get("hub_enrichment") or {}).get("content_version_id")
        if (
            conflict
            or status == "local_version_conflict"
            or (bound_version is not None and bound_version != version)
        ):
            result.append({"version_id": version, "status": "identity_conflict"})
            continue
        if event and status in {
            None,
            "local_exact_original_missing",
            "local_original_unavailable",
            "local_original_checksum_mismatch",
        }:
            result.append(
                {
                    "version_id": version,
                    "status": "original_pending",
                    "reason": status or "site_verification_pending",
                }
            )
            continue
        local = {
            "title": title,
            "url": url,
            "sha256": sha,
            "published_time": filed_date,
            "bilingual_metadata": packages,
            "markdown_content": markdown,
        }
        dates = (
            version_date_decision(
                storage,
                event,
                status,
                local=local,
                exact_catalog=bound_version == version,
            )
            if event
            else _dates_without_exact_event(history)
        )
        public_date = (
            dates["publication"].get("value") if dates else reviewed_catalog_publication_date(local)
        )
        result.append(
            {
                "version_id": version,
                "status": "confirmed",
                "publication_date": public_date,
                "markdown_sha256": (
                    hashlib.sha256(markdown.encode()).hexdigest() if markdown else None
                ),
            }
        )
    return result


def _introduction_body_date(storage, page, material_id, *, page_title, page_language):
    page_id, page_url, page_sha = page
    bodies = storage._conn.execute(
        "SELECT m.version_id, m.url, m.sha256, v.version_id, rb.status "
        "FROM report_material_members m "
        "LEFT JOIN report_material_versions v USING (version_id, url, sha256) "
        "LEFT JOIN report_material_binding_evidence rb USING (version_id, url, sha256) "
        "JOIN files f ON (f.url, f.sha256) = (m.url, m.sha256) AND f.deleted_at IS NULL "
        "WHERE m.material_id = ? AND m.role = 'body' LIMIT 2",
        (material_id,),
    ).fetchall()
    if len(bodies) != 1:
        return None
    version, url, sha, local_version, binding = bodies[0]
    if local_version != version or binding != "bound":
        return None
    body, status = _latest(storage, version_id=version)
    if (
        not body
        or status != "verified"
        or _identity(body["source_version"]) != (version, url, sha)
        or body["extraction"]["kind"] != "pdf"
        or not body["extraction"]["language"]
    ):
        return None
    links = storage._conn.execute(
        "SELECT target_version_id, payload FROM report_attachment_evidence WHERE page_version_id = ? "
        "AND payload->>'status' = 'confirmed' AND payload->>'role' = 'primary' "
        "AND payload->>'page_url' = ? AND payload->>'page_sha256' = ?",
        (page_id, page_url, page_sha),
    ).fetchall()
    if (
        {target for target, _ in links} != {version}
        or {link.get("target_version_id") for _, link in links} != {version}
        or not any(
            confirmed_report_attachment(link, body)
            and _title(link.get("page_title") or "") == _title(page_title or "")
            and (page_language is None or link["page_language"] == page_language)
            for _, link in links
        )
    ):
        return None
    local = storage.get_file_with_catalog(url)
    if not local or (local["sha256"], local["deleted_at"]) != (sha, None):
        return None
    return version_date_decision(storage, body, status, local=local, material=True)


def site_file_date_projection(storage, local, *, material=False):
    if not local.get("local_path") or local.get("deleted_at"):
        return None
    event, status = _latest(storage, url=local["url"], sha256=local["sha256"])
    if event and status == "verified" and operator_publication_decision(event):
        return version_date_decision(storage, event, status, local=local)
    if material:
        introductions = storage._conn.execute(
            "SELECT m.version_id, m.material_id, v.version_id = m.version_id AND rb.status = 'bound' "
            "FROM report_material_members m "
            "LEFT JOIN report_material_versions v USING (version_id, url, sha256) "
            "LEFT JOIN report_material_binding_evidence rb USING (version_id, url, sha256) "
            "WHERE (m.url, m.sha256) = (?, ?) AND m.role = 'introduction' LIMIT 2",
            (local["url"], local["sha256"]),
        ).fetchall()
        if introductions:
            dates = None
            if len(introductions) == 1:
                version, material_id, bound = introductions[0]
                page = (version, local["url"], local["sha256"])
                language = None
                if event:
                    extraction = event["extraction"]
                    language = extraction["language"]
                    page_proven = (
                        status == "verified"
                        and _identity(event["source_version"]) == page
                        and extraction["kind"] == "html"
                        and bool(language)
                        and extraction["reason"]
                        not in {"original_title_ambiguous", "original_page_identity_conflict"}
                        and original_date_title_matches(event, local.get("title"))
                    )
                else:
                    page_proven = not _binding_conflict(storage, *page)
                if bound and page_proven:
                    dates = _introduction_body_date(
                        storage,
                        page,
                        material_id,
                        page_title=local.get("title"),
                        page_language=language,
                    )
            return dates or date_decision([], "material_body_date_unconfirmed")
    if not event:
        return _dates_without_exact_event(
            storage._conn.execute(
                "SELECT 1 FROM original_date_events WHERE url = ? LIMIT 1", (local["url"],)
            ).fetchone()
        )
    if "markdown_content" not in local:
        local = storage.get_file_with_catalog(local["url"])
    return version_date_decision(storage, event, status, local=local, material=material)


def public_version(identity):
    return {key: value for key, value in identity.items() if key != "sha256"} if identity else None


def public_date_decision(decision):
    return {
        **decision,
        "evidence": [
            {
                **fact,
                "source_version": public_version(fact["source_version"]),
                "describes_version": public_version(fact["describes_version"]),
            }
            for fact in decision["evidence"]
        ],
    }


def _versions_at_url(storage, url):
    rows = storage._conn.execute(
        "WITH legacy AS ("
        "SELECT DISTINCT ON (e.version_id, e.sha256) e.version_id, e.sha256, e.legacy_first_seen "
        "FROM original_date_events e WHERE e.url = ? AND e.legacy_first_seen IS NOT NULL "
        "ORDER BY e.version_id, e.sha256, ai_julianday(e.legacy_first_seen), e.revision) "
        "SELECT version_id, sha256, known.first_seen, legacy.legacy_first_seen, known.url_time_conflicted "
        "FROM (SELECT * FROM report_material_versions WHERE url = ?) known "
        "FULL JOIN legacy USING (version_id, sha256)",
        (url, url),
    ).fetchall()
    results = []
    parse = storage._parse_iso_to_utc
    for version, sha, received, legacy, conflicted in rows:
        first_seen = received
        if not conflicted and legacy:
            imported_at, received_at = parse(legacy), parse(received)
            if not received or (imported_at and received_at and imported_at < received_at):
                first_seen = legacy
        results.append((version, sha, first_seen))
    return results


def _possible_weekly_versions(storage, rows, url, generated_at):
    parse = storage._parse_iso_to_utc
    generated = parse(generated_at)
    # A URL first-seen time cannot exclude a replacement already present at generation.
    possible = [
        row for row in rows if not generated or not (seen := parse(row[2])) or seen <= generated
    ]
    if len(possible) != 1:
        return []
    known_hashes = {row[1] for row in rows}
    change_hashes = storage._conn.execute(
        "SELECT previous_sha256, replacement_sha256 FROM report_material_url_changes WHERE url = ?",
        (url,),
    ).fetchall()
    current = storage._conn.execute("SELECT sha256 FROM files WHERE url = ?", (url,)).fetchone()
    if any(sha not in known_hashes for change in change_hashes for sha in change) or (
        current and current[0] not in known_hashes
    ):
        return []
    return possible


def _legacy_weekly_version(storage, rows, url, first, expected, snapshot):
    possible = _possible_weekly_versions(storage, rows, url, snapshot["generated_at"])
    if not possible:
        return []
    if storage._conn.execute(
        "SELECT EXISTS (SELECT 1 FROM original_date_events e WHERE e.url = ? "
        "AND (e.hub_multiple_versions IS TRUE OR e.version_id <> ?)) "
        "AND NOT EXISTS (SELECT 1 FROM report_material_versions known WHERE known.version_id = ? "
        "AND NULLIF(known.first_seen, '') IS NOT NULL)",
        (url, possible[0][0], possible[0][0]),
    ).fetchone()[0]:
        return []
    parse = storage._parse_iso_to_utc
    seen, frozen = parse(possible[0][2]), parse(first)
    if seen is not None and seen == frozen:
        return possible
    if expected and expected.get("snapshot_first_seen") == first:
        start, end = parse(snapshot["period_start"]), parse(snapshot["period_end"])
        if start is not None and end is not None and seen is not None and start <= seen < end:
            return possible
    return []


def weekly_member_date(storage, member, expected=None, *, snapshot=None, frozen_dates=None):
    """Resolve a historical member only by its own site-recorded version and intake instant."""
    url, first = member["url"], member["first_seen"]
    rows = _versions_at_url(storage, url)
    if "sha256" in member:
        matches = [row for row in rows if row[1] == member["sha256"]]
    elif isinstance(frozen_dates, dict):
        frozen_member = frozen_dates.get(url)
        matches = (
            _frozen_weekly_matches(frozen_dates, url, rows)
            if isinstance(frozen_member, dict) and frozen_member.get("snapshot_first_seen") == first
            else []
        )
    else:
        matches = (
            _legacy_weekly_version(storage, rows, url, first, expected, snapshot)
            if snapshot
            else []
        )
    if len(matches) != 1 or (
        expected and tuple(matches[0][:2]) != (expected["version_id"], expected["sha256"])
    ):
        return None, date_decision([], "weekly_member_version_unconfirmed")["publication"], None
    version_id, sha256, site_first_seen = matches[0]
    identity = {"version_id": version_id, "url": url, "sha256": sha256}
    if _binding_conflict(storage, version_id, url, sha256):
        return identity, date_decision([], "local_version_conflict")["publication"], site_first_seen
    if storage._parse_iso_to_utc(site_first_seen) is None:
        return identity, date_decision([], "weekly_member_intake_unconfirmed")["publication"], None
    event, status = _latest(storage, version_id=version_id)
    local = _current_local(storage, identity)
    if event and event["source_version"] != identity:
        return identity, date_decision([], "local_version_conflict")["publication"], site_first_seen
    if not event:
        decision = date_decision(_markdown_facts(storage, local, identity, frozen_dates), status)
    else:
        decision = version_date_decision(
            storage,
            event,
            status,
            local=local,
            material=True,
            snapshot=snapshot,
            frozen_dates=frozen_dates,
        )
    return identity, decision["publication"], site_first_seen
