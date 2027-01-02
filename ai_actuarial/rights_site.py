"""Ordered private identity readback. A site cursor is never permission to execute."""

import hashlib
import os
from contextlib import closing

from . import rights_client
from .postgres import DatabaseConfig, PostgresConnection
from .rights_capture import digest
from .rights_hub import Hub, RightsPending, check_redirect, frozen_inputs
from .rights_schema import initialize


def apply_projection(payload, *, storage_factory=None):
    from .storage import Storage

    events = payload["events"]
    target = payload["target"]
    if (
        payload.get("schema_version") != 1
        or target not in rights_client.SITES
        or (rights_client.configured() and target != os.getenv("IAA_RIGHTS_SITE"))
        or not isinstance(events, list)
        or len(events) > 100
    ):
        raise ValueError("invalid rights projection")
    with closing(storage_factory() if storage_factory else Storage.open_existing()) as storage:
        with storage.transaction(immediate=True), storage._conn.cursor() as cursor:
            initialize(cursor, "site")
            cursor.execute(
                "SELECT revision,target FROM rights_site_events ORDER BY revision DESC LIMIT 1"
            )
            prior = cursor.fetchone()
            if prior and prior[1] != target:
                raise ValueError("rights readback belongs to another target")
            current = prior[0] if prior else 0
            for event in events:
                revision = event["revision"]
                url, sha, version = (
                    event.get("url_key"),
                    event.get("sha256"),
                    event.get("evidence_version"),
                )
                if (
                    type(revision) is not int
                    or revision < 1
                    or revision > current + 1
                    or (url is not None and len(url) != 64)
                    or bool(sha) != bool(version)
                ):
                    raise ValueError("missing or invalid rights revision")
                if revision <= current:
                    cursor.execute(
                        "SELECT url,sha256,evidence_version FROM rights_site_events WHERE revision=%s",
                        (revision,),
                    )
                    if tuple(cursor.fetchone() or ()) != (url, sha, version):
                        raise ValueError("conflicting replay of rights revision")
                    continue
                cursor.execute(
                    "INSERT INTO rights_site_events(revision,url,sha256,evidence_version,target) VALUES(%s,%s,%s,%s,%s)",
                    (revision, url, sha, version, target),
                )
                current = revision
    try:
        verified = (
            current > 0
            and (rights_client.revision(target) if rights_client.configured() else Hub().revision())
            == current
        )
    except Exception:
        verified = False
    return {
        "schema_version": 1,
        "target": target,
        "rights_revision": current,
        "authority_current": verified,
    }


def authority_configured():
    return rights_client.configured() or bool(
        Hub().database_url or os.getenv("CONTENT_HUB_DATABASE_URL", "").strip()
    )


def _managed(connection, inputs):
    if not isinstance(connection, PostgresConnection) or not inputs:
        return None
    if connection.table_exists("rights_site_events"):
        keys = [digest(url) for url, sha in inputs]
        row = connection.execute(
            "SELECT target,revision FROM rights_site_events WHERE EXISTS "
            "(SELECT 1 FROM rights_site_events WHERE url=ANY(?)) "
            "ORDER BY revision DESC LIMIT 1",
            (keys,),
        ).fetchone()
        if row:
            return tuple(row)
    if authority_configured():
        try:
            urls = [url for url, _ in inputs]
            enrolled = (
                rights_client.has_entries(urls)
                if rights_client.configured()
                else Hub().has_entries(urls)
            )
        except Exception as exc:
            raise RightsPending("read_page", "local", "current enrollment unavailable") from exc
        if enrolled:
            raise RightsPending("read_page", "local", "missing current site binding")
    return None


def require(
    storage,
    inputs,
    actions,
    *,
    target=None,
    language="zh",
    audience="internal",
    expected_site=None,
    expected_revision=None,
    base_url=None,
    catalog_summary=None,
):
    """Use exact file versions, including the actual sources of composite or derived tasks."""
    if isinstance(storage, (DatabaseConfig, str)):
        with closing(PostgresConnection(storage, read_only=True)) as connection:
            return require(
                connection,
                inputs,
                actions,
                target=target,
                language=language,
                audience=audience,
                expected_site=expected_site,
                expected_revision=expected_revision,
                base_url=base_url,
                catalog_summary=catalog_summary,
            )
    connection = getattr(storage, "_conn", storage)
    managed = _managed(connection, inputs)
    private = rights_client.configured()
    if expected_revision is not None and (
        not managed
        or type(expected_revision) is not int
        or expected_revision > managed[1]
        or (not private and expected_revision != managed[1])
    ):
        raise RightsPending(actions[0], expected_site, "missing or stale site binding")
    if not managed:
        return []
    site, revision = managed
    if expected_site and expected_site != site:
        raise RightsPending(actions[0], site, "target mismatch")
    bound = []
    for url, sha in inputs:
        if not sha and any(
            action in {"send_text", "send_file", "send_vector"} for action in actions
        ):
            raise RightsPending(actions[0], target, "missing original version for transfer")
        if catalog_summary is not None and (
            not sha
            or not connection.execute(
                "SELECT 1 FROM catalog_items c JOIN files f ON c.file_url=f.url AND c.sha256=f.sha256 "
                "WHERE c.file_url=? AND c.sha256=? AND c.status='ok' AND c.summary=? AND f.deleted_at IS NULL",
                (url, sha, catalog_summary),
            ).fetchone()
        ):
            raise RightsPending(actions[0], target, "stale or unbound catalog summary")
        if not sha:
            current = connection.execute(
                "SELECT sha256 FROM files WHERE url=? AND deleted_at IS NULL", (url,)
            ).fetchone()
            sha = current[0] if current else None
        row = connection.execute(
            "SELECT evidence_version,revision FROM rights_site_events WHERE url=? AND sha256=? "
            "ORDER BY revision DESC LIMIT 1",
            (digest(url), sha),
        ).fetchone()
        if not row or not row[0] or (expected_revision is not None and row[1] > expected_revision):
            raise RightsPending(actions[0], site, "missing site evidence binding")
        bound.append((url, sha, row[0]))
    try:
        if private:
            return rights_client.require(
                site, revision, bound, actions, target or site, language, audience, base_url
            )
        return Hub().require(
            [(url, sha) for url, sha, _ in bound],
            actions,
            target or site,
            language,
            audience=audience,
            anchor=revision,
            evidence_versions=[v for _, _, v in bound],
            base_url=base_url,
        )
    except RightsPending:
        raise
    except Exception as exc:
        raise RightsPending(actions[0], site, "current control readback unavailable") from exc


def require_original(storage, url, sha, path, actions, **channel):
    """A registered file path can be reused or replaced after the database row was read."""
    if not require(storage, [(url, sha)], actions, **channel):
        return False
    try:
        with path.open("rb") as handle:
            current = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise RightsPending(
            actions[0], channel.get("target", "local"), "original unavailable"
        ) from exc
    if current != sha:
        raise RightsPending(actions[0], channel.get("target", "local"), "original changed")
    return True


def require_markdown(connection, url, sha, actions, *, markdown_sha256=None, **channel):
    """A newer file or catalog metadata alone cannot authorize previously cached text."""
    from .report_material_site import has_bound_hub_original

    connection = getattr(connection, "_conn", connection)
    if not _managed(connection, [(url, sha)]):
        return None
    row = connection.execute(
        "SELECT f.sha256, NULLIF(c.bilingual_metadata_json,'')::jsonb->'hub_enrichment' "
        "FROM files f JOIN catalog_items c ON c.file_url=f.url AND c.sha256=f.sha256 "
        "WHERE f.url=? AND f.deleted_at IS NULL",
        (url,),
    ).fetchone()
    if (
        not row
        or (sha is not None and sha != row[0])
        or not isinstance(row[1], dict)
        or (markdown_sha256 is not None and markdown_sha256 != row[1].get("markdown_sha256"))
        or not has_bound_hub_original(connection, url, row[0], row[1])
    ):
        raise RightsPending(actions[0], channel.get("target", "local"), "unbound Markdown")
    require(connection, [(url, row[0])], actions, **channel)
    current = connection.execute(
        "SELECT 1 FROM catalog_items WHERE file_url=? AND sha256=? "
        "AND encode(sha256(convert_to(markdown_content,'UTF8')),'hex')=?",
        (url, row[0], row[1]["markdown_sha256"]),
    ).fetchone()
    if not current:
        raise RightsPending(actions[0], channel.get("target", "local"), "stale Markdown")
    return row[1]


def acquisition(storage, url, actions=(), *, raw=None, redirect_from=None):
    if not _managed(getattr(storage, "_conn", storage), [(url, None)]):
        check_redirect(redirect_from, None)
        return
    if rights_client.configured():
        # A private result lookup cannot inspect new source bytes or register evidence.
        raise RightsPending(
            actions[0] if actions else "read_page", "local", "use the local capture authority"
        )
    ledger = Hub()
    entry = ledger.acquire(url, *actions, discover=not actions)
    check_redirect(redirect_from, entry)
    if not entry:
        raise RightsPending(
            actions[0] if actions else "read_page", "local", "entry mapping missing"
        )
    if raw is not None:
        ledger.before_save(url, raw if isinstance(raw, bytes) else raw.read_bytes())
    return entry


def page_content_inputs(storage, requested, final, raw, *, collect=True):
    """Check the original response before even metadata extraction can convert the page."""
    urls = dict.fromkeys((requested, final))
    if not collect:
        # Managed discovery may follow links without preparing an article.
        return (
            None
            if _managed(getattr(storage, "_conn", storage), [(url, None) for url in urls])
            else []
        )
    inputs = []
    for url in urls:
        if acquisition(storage, url, ["read_page", "save"], raw=raw):
            inputs.append((url, hashlib.sha256(raw).hexdigest()))
    if inputs:
        require(storage, inputs, ["convert", "title"])
    return inputs


def before_page_save(storage, inputs):
    if not inputs:
        return
    if rights_client.configured():
        raise RightsPending("save", "local", "use the local capture authority")
    ledger = Hub()
    for url, sha in inputs:
        if not ledger.acquire(url, "save", sha=sha):
            raise RightsPending("save", "local", "entry mapping missing")
    require(storage, inputs, ["convert", "title"])


def embedding_inputs(storage, sources):
    """Resolve chunk provenance from the same verified Markdown as the stored chunk set."""
    from .report_material_site import chunk_source_version

    sources = list(dict.fromkeys(sources))
    inputs = [(url, None) for url, _ in sources]
    if not _managed(getattr(storage, "_conn", storage), inputs):
        return inputs
    exact = []
    for url, markdown_hash in sources:
        if not url or not markdown_hash:
            raise RightsPending("embed", "local", "missing original identity")
        require(storage, [(url, None)], ["embed"])
        proof = chunk_source_version(storage, storage.get_file_with_catalog(url), markdown_hash)
        if not proof:
            raise RightsPending("embed", "local", "chunk set does not prove the original version")
        exact.append((url, proof["raw_sha256"]))
    require(storage, exact, ["embed"])
    return exact


def weekly_inputs(storage, snapshot, members):
    urls = [row["url"] for row in members]
    connection = getattr(storage, "_conn", storage)
    if not _managed(connection, [(url, None) for url in urls]):
        return []
    versions = connection.execute(
        "SELECT f.url,f.sha256 FROM files f JOIN catalog_items c ON f.url=c.file_url "
        "AND f.sha256=COALESCE(NULLIF(c.file_sha256,''), c.sha256) "
        "WHERE f.url=ANY(?) AND f.deleted_at IS NULL",
        (urls,),
    ).fetchall()
    return frozen_inputs(snapshot, members, versions)
