import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from ai_actuarial import content_hub, rights
from ai_actuarial import rights_hub as rh
from tests.test_content_hub import _isolated_database_schema

PAGE = "https://actuaries.org/paper/demo/"
PDF = "https://actuaries.org/docs/demo.pdf"
HTML = b"<html><body><h1>Risk and insurance</h1><p>Complete article body.</p><footer>IAA</footer></body></html>"


def pdf(*pages, encrypted=False):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 40 650 Td ({(text + ' ') * 10}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if encrypted:
        writer.encrypt("secret")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def entry(url=PAGE, **overrides):
    return dict(
        {
            "source_id": "iaa",
            "native_id": "demo",
            "source_language": "en",
            "url": url,
            "component": "article-page" if url == PAGE else "attachment",
            "access_ref": "existing-site-and-entry",
            "access": ["read_page", "fetch_file", "save"],
            "skill_version": "synthetic-papers/1",
            "parents": ["papers"],
            "terms": [],
            "automatic": True,
            "channels": [
                {
                    "target": "local",
                    "actions": ["convert", "title", "create_summary", "infer", "retrieve"],
                    "language": lang,
                    "audience": "internal",
                    "basis_ref": "local-operations",
                }
                for lang in ("zh", "en")
            ],
        },
        **overrides,
    )


@pytest.fixture
def ledger(tmp_path):
    url, schema = _isolated_database_schema(tmp_path, "rights")
    content_hub.apply_content_hub_schema(url, schema=schema)
    return rh.Hub(url, schema)


def captured(ledger, config=None, raw=HTML):
    data = config or entry()
    ledger.register(data)
    return ledger.inspect(data["url"], raw)


def check(ledger, row, action="create_summary", target="local", **options):
    return ledger.decide(
        [(row["url"], row["sha256"])], rights.request(action, target, "zh"), **options
    )


@pytest.mark.parametrize("page", [1, 2, 3])
def test_page_restriction_blocks_before_processing(ledger, page):
    pages = ["Normal article content"] * 3
    pages[page - 1] = "Do not quote or redistribute this document."
    row = captured(ledger, entry(PDF), pdf(*pages))
    assert row["evidence"]["finding"] == "found"
    assert f"page:{page}" in row["evidence"]["locators"]
    for action in (
        "convert",
        "create_summary",
        "create_analysis",
        "translate",
        "quote",
        "publish_translation",
    ):
        assert not check(ledger, row, action)["execute"]


def test_parent_and_independent_components(ledger):
    page = captured(ledger)
    child = captured(ledger, entry(PDF), pdf("Paper", "", "Notes"))
    assert child["evidence"]["finding"] == "unchecked"
    assert child["scope"]["locations"]["page:2"] == "scan_unreadable"
    assert not check(ledger, child)["execute"]
    assert check(ledger, page)["execute"]
    page2 = captured(ledger, entry(terms=["terms-v2"]))
    child2 = captured(ledger, entry(PDF, terms=["terms-v2"]), pdf("Updated report"))
    for row in (page2, child2):
        assert row["evidence"]["finding"] == "unchecked" and not check(ledger, row)["execute"]
    assert (
        ledger.inspect(PDF, pdf("Encrypted", encrypted=True))["evidence"]["finding"] == "unchecked"
    )


def test_scoped_release_recheck_and_idempotent_replay(ledger):
    row = captured(ledger)
    assert check(ledger, row)["execute"]
    assert ledger.inspect(PAGE, HTML)["evidence"] == row["evidence"]
    withdrawal = ledger.stop("papers", "withdrawal", "case-1", {"action": "create_summary"})
    assert not check(ledger, row)["execute"]
    assert check(ledger, row, "title")["execute"]
    with pytest.raises(ValueError):
        ledger.release(
            withdrawal,
            "demo",
            {"action": "create_summary"},
            "reviewer",
            "authority",
            "new-approval",
        )
    alias = captured(ledger, entry(PDF), pdf("A new version"))
    assert not check(ledger, alias)["execute"]
    ledger.stop("demo", "explicit_deny", "case-2", {"action": "create_summary"})
    ledger.release(
        withdrawal, "papers", {"action": "create_summary"}, "reviewer", "authority", "new-approval"
    )
    assert check(ledger, row)["result"] == "deny"


def test_serial_concurrent_read_and_channel_revocation(ledger, monkeypatch):
    data = entry()
    row = captured(ledger, data)
    control_checks, channel_checks = [], []
    controls, permitted = rh._controls, rh._permitted

    def read_controls(cursor, entry, request):
        control_checks.append(request["action"])
        return controls(cursor, entry, request)

    def check_channel(entry, request, now):
        channel_checks.append(request["action"])
        return permitted(entry, request, now)

    monkeypatch.setattr(rh, "_controls", read_controls)
    monkeypatch.setattr(rh, "_permitted", check_channel)
    started = time.perf_counter()

    def batch(n):
        with closing(ledger.connect()) as connection:
            return [check(ledger, row, "retrieve", connection=connection) for _ in range(n)]

    with ThreadPoolExecutor(max_workers=5) as pool:
        checks = [item for group in pool.map(batch, [100] * 5) for item in group] + batch(500)
    assert all(item["execute"] for item in checks)
    assert control_checks == channel_checks == ["retrieve"] * 1000
    assert len({item["input_components"][0]["decision_ref"] for item in checks}) == 1
    with ledger.transaction() as cursor:
        cursor.execute("SELECT count(*),sum(pg_column_size(d)) FROM rights_decisions d")
        count, size = cursor.fetchone()
        assert count == 1
        print(
            "1000 reads",
            round(time.perf_counter() - started, 3),
            "seconds",
            count,
            "decisions",
            size,
            "bytes",
            len(control_checks),
            "control checks",
            len(channel_checks),
            "channel checks",
        )
    ledger.register({**data, "channels": []})
    assert not check(ledger, row, "retrieve")["execute"]
    ledger.stop("demo", "withdrawal", "case")
    assert check(ledger, row, "retrieve")["result"] == "deny"


def run_local(ledger, tmp_path, monkeypatch, rows):
    from functools import partial

    from ai_actuarial import local_collection_runtime as runtime

    for name in [
        "content_hub_url_exclusion",
        "content_hub_read_version",
        "ingest_live_article",
        "save_live_enrichment",
    ]:
        monkeypatch.setattr(
            runtime, name, partial(getattr(content_hub, name), schema=ledger.schema)
        )
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    state = {"articles": {}, "target_acks": {}}
    for url, raw in rows:
        sha = hashlib.sha256(raw).hexdigest()
        path = tmp_path / sha
        path.write_bytes(raw)
        state["articles"][runtime._file_key(url, sha)] = {
            "site_id": "iaa",
            "discovery_sites": ["iaa"],
            "url": url,
            "raw_sha256": sha,
            "artifact_path": str(path),
            "title": "Synthetic report",
            "stage": "downloaded",
            "content_type": "application/pdf",
            "detected_kind": "pdf",
            "processing_due": True,
        }
    config = {"data_root": str(tmp_path), "state_root": str(tmp_path), "_rights_hub": ledger}
    return runtime, state, config


def test_mixed_batch_retains_raw_and_never_models_incomplete_or_restricted(
    ledger, tmp_path, monkeypatch
):
    good = "https://actuaries.org/docs/good.pdf"
    restricted = "https://actuaries.org/docs/restricted.pdf"
    rows = [
        (PDF, pdf("Ordinary research", "", "Conclusions")),
        (restricted, pdf("Cover", "Do not quote", "Conclusions")),
        (good, pdf("Ordinary research", "Conclusions")),
    ]
    for url, raw in rows:
        data = entry(url, native_id=url)
        for lang in ("en", "zh"):
            data["channels"].append(
                {
                    "target": "codex-cli",
                    "actions": ["send_text", "create_summary", "title", "infer"],
                    "language": lang,
                    "audience": "internal",
                    "basis_ref": "simulation",
                }
            )
        ledger.register(data)
    runtime, state, config = run_local(ledger, tmp_path, monkeypatch, rows)
    calls = []

    def model(markdown, *args, **kwargs):
        calls.append(markdown)
        raise RuntimeError("end of simulated call")

    monkeypatch.setattr(runtime, "_run_model", model)
    result = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    assert result["new_versions"] == 3
    assert len(calls) == 1 and "Conclusions" in calls[0], result["article_errors"]
    assert result["conversion"]["succeeded_count"] == 1
    assert len(result["rights_review"]) == 2
    for url, raw in rows:
        stored = content_hub.content_hub_read_version(
            url, hashlib.sha256(raw).hexdigest(), ledger.database_url, schema=ledger.schema
        )
        assert stored["blob_available"] is True
        assert bool(stored.get("markdown")) == (url == good)


def test_inference_stop_precedes_first_model_call(ledger, tmp_path, monkeypatch):
    data = entry(PDF)
    data["channels"] += [
        dict(
            target="codex-cli",
            actions=["title", "create_summary", "send_text", "infer"],
            language=lang,
            audience="internal",
            basis_ref="simulated",
        )
        for lang in ("zh", "en")
    ]
    ledger.register(data)
    ledger.stop(PDF, "explicit_deny", "no inference", {"action": "infer", "language": "en"})
    runtime, state, config = run_local(ledger, tmp_path, monkeypatch, [(PDF, pdf("AI analysis"))])
    calls = []
    monkeypatch.setattr(runtime, "_run_model", lambda *a, **kw: calls.append(1))
    result = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    assert not calls
    assert result["rights_review"][0]["action"] == "infer"


def test_enrichment_transaction_rechecks_exact_original(ledger, tmp_path):
    captured(ledger)
    version = content_hub.ingest_live_article(
        canonical_url=PAGE,
        source_site="iaa",
        source_page_url=PAGE,
        title="AI",
        raw_bytes=HTML,
        markdown="AI analysis",
        content_type="text/html",
        data_root=tmp_path,
        database_url=ledger.database_url,
        schema=ledger.schema,
    )
    package = dict(title="AI", summary="AI analysis", category="AI", keywords=["AI"])

    def save(**options):
        return content_hub.save_live_enrichment(
            **{
                k: version[k]
                for k in ("content_version_id", "markdown_text_variant_id", "markdown_sha256")
            },
            primary_category="AI",
            bilingual_metadata={"zh": package, "en": package},
            categories=[{"key": "AI", "evidence": ["AI analysis"]}],
            date_facts={
                "publication_date": None,
                "revision_date": None,
                "document_version_date": None,
            },
            date_review_status="complete",
            date_review_reason=None,
            date_review_unresolved=[],
            recipe="test",
            run_id="test",
            database_url=ledger.database_url,
            schema=ledger.schema,
            **options,
        )

    with pytest.raises(rh.RightsPending, match="codex-cli"):
        save(_catalog_target="codex-cli")
    revision = ledger.stop(PAGE, "withdrawal", "before write")
    with pytest.raises(rh.RightsPending):
        save()
    with ledger.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM article_enrichment_annotations")
        assert cursor.fetchone()[0] == 0
    ledger.release(revision, PAGE, {}, "editor", "authority", "approved again")
    assert save()["success"]


def test_original_denied_at_entry_never_writes_cas(ledger, tmp_path):
    ledger.register(entry(access=["read_page"]))
    with pytest.raises(rh.RightsPending):
        content_hub.ingest_live_article(
            canonical_url=PAGE,
            source_site="iaa",
            source_page_url=PAGE,
            title="Synthetic",
            raw_bytes=HTML,
            markdown=None,
            content_type="text/html",
            data_root=tmp_path / "data",
            database_url=ledger.database_url,
            schema=ledger.schema,
        )
    assert not (tmp_path / "data").exists()


def test_per_target_observation_fresh_anchor_and_exact_reuse(ledger, tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    config = entry()
    config["channels"] += [
        {
            "target": target,
            "actions": ["convert"],
            "language": "zh",
            "audience": "internal",
            "basis_ref": "simulated",
        }
        for target in ("china", "overseas")
    ]
    row = captured(ledger, config)
    databases = {
        target: postgres_url_for_path(tmp_path / f"{target}.db") for target in ("china", "overseas")
    }

    def invoke(config, target, payload):
        assert payload["target"] == target and payload["operation"] == "sync_rights"
        assert all(
            "entry" not in item and "review" not in item and "url" not in item
            for item in payload["events"]
        )
        return rights_site.apply_projection(
            payload, storage_factory=lambda: Storage(databases[target])
        )

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    settings = {"targets": {target: {"host": "isolated"} for target in databases}}
    synced = runtime._sync_rights(settings, ledger)
    assert synced == {
        target: {"rights_revision": 2, "authority_current": True} for target in databases
    }
    original = [(PAGE, row["sha256"])]
    for target in databases:
        with closing(Storage(databases[target])) as storage:
            assert rights_site.require(storage, original, ["convert"], expected_site=target)
            with pytest.raises(rh.RightsPending):
                rights_site.require(storage, [(PAGE, "b" * 64)], ["convert"])
    ledger.stop("demo", "withdrawal", "stop", {"target": "china"})
    with closing(Storage(databases["china"])) as storage, pytest.raises(rh.RightsPending):
        rights_site.require(storage, original, ["convert"])
    synced = runtime._sync_rights(settings, ledger)
    assert synced["china"] == {"rights_revision": 3, "authority_current": True}
    assert runtime._sync_rights(settings, ledger) == synced
    with closing(Storage(databases["china"])) as storage, pytest.raises(rh.RightsPending):
        rights_site.require(storage, original, ["convert"])
    with closing(Storage(databases["overseas"])) as storage:
        assert rights_site.require(storage, original, ["convert"])
        with pytest.raises(rh.RightsPending):
            rights_site.require(storage, original, ["convert"], expected_site="china")


def test_invalid_policy_cannot_reuse_an_issued_automatic_decision(ledger, monkeypatch, tmp_path):
    row = captured(ledger)
    issued = check(ledger, row)
    assert issued["execute"] and issued["input_components"]
    name = "rights_policy_v2.json"
    (tmp_path / name).write_bytes((rights.ROOT / name).read_bytes() + b" ")
    read_policy = rights.policy
    monkeypatch.setattr(rights, "policy", lambda: read_policy(tmp_path))
    blocked = check(ledger, row)
    assert not blocked["execute"] and blocked["result"] == "pending"
    _approve_summary(ledger, row)
    assert check(ledger, row)["execute"]


def test_unknown_policy_preserves_only_exact_explicit_approval(ledger, monkeypatch):
    from datetime import UTC, datetime

    row = captured(ledger, raw=HTML.replace(b"IAA", b"Copyright: CC BY"))
    ev = row["evidence"]
    approved = {
        **rights.request("convert", "local", "zh"),
        "evidence_version": ev["evidence_version"],
        "rule_version": "approved-v1",
        "reviewed_at": datetime.now(UTC).isoformat(),
        "reviewer_ref": "editor",
        "decision": "conditional",
        "condition_ref": "attribution",
        "basis_ref": "license",
        "recheck_on": "version changes",
    }
    ledger.review(PAGE, row["sha256"], approved, conditions={"attribution": "credit-record"})
    monkeypatch.setattr(rights, "policy", lambda: None)
    assert check(ledger, row, "convert")["execute"]
    assert not check(ledger, row, "title")["execute"]
    changed = ledger.inspect(PAGE, HTML)
    assert not check(ledger, changed, "convert")["execute"]
    ledger.stop("demo", "explicit_deny", "stop")
    assert not check(ledger, row, "convert")["execute"]


def test_denied_transfer_precedes_open_or_dispatch(ledger, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    row = captured(ledger)
    monkeypatch.setattr(
        runtime, "_invoke_target_worker", lambda *args: pytest.fail("no outbound request")
    )
    result = runtime._stream_target(
        {"_rights_hub": ledger},
        "china",
        [{"url": PAGE, "raw_sha256": row["sha256"], "artifact_path": "not-opened"}],
        False,
    )
    assert result["failures"] and not result["acknowledgements"]


def test_archive_only_cli_and_component_failure_ledger(ledger, tmp_path, monkeypatch, capsys):
    import json
    from datetime import date
    from functools import partial

    from ai_actuarial import local_collection_runtime as runtime

    ledger.register(entry())
    content_hub.ingest_live_article(
        canonical_url=PAGE,
        source_site="iaa",
        source_page_url=PAGE,
        title="Synthetic",
        raw_bytes=HTML,
        markdown=None,
        content_type="text/html",
        data_root=tmp_path,
        database_url=ledger.database_url,
        schema=ledger.schema,
    )
    sha = hashlib.sha256(HTML).hexdigest()
    monkeypatch.setattr(
        runtime, "_load_config", lambda _: {"data_root": tmp_path, "_rights_hub": ledger}
    )
    monkeypatch.setattr(
        runtime,
        "content_hub_read_version",
        partial(content_hub.content_hub_read_version, schema=ledger.schema),
    )
    command = ["review-rights", "--config", "synthetic", "--url", PAGE, "--sha256", sha, "--json"]
    assert runtime.main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert set(first) == {"contract_version", "evidence"}
    assert runtime.main(command) == 0
    assert json.loads(capsys.readouterr().out) == first
    with ledger.transaction() as cursor:
        cursor.execute("SELECT count(*) FROM rights_decisions")
        assert cursor.fetchone()[0] == 0
    flow = runtime._load_flow_module()
    issue = dict(
        url=PAGE,
        source_version=sha,
        component="article-page",
        action="convert",
        target="local",
        reason="ocr_failed",
        origin="first-run",
        recheck_on="evidence",
        stage="rights_review",
        status="pending",
    )
    telemetry = flow._normalize_telemetry({"rights_review": [issue]}, tmp_path)
    receipt = {
        "stages": {},
        "run_status": "succeeded",
        "receipt_id": "first",
        "telemetry": telemetry,
        "evidence": [],
    }
    receipts = {("2027-01-01", "iaa"): receipt, ("2027-01-02", "iaa"): {**receipt, "telemetry": {}}}
    assert len(flow._active_failure_cases(receipts, date(2027, 1, 2))) == 1
    receipts["2027-01-03", "iaa"] = {
        **receipt,
        "telemetry": {"rights_review": [dict(issue, status="retested")]},
    }
    assert not flow._active_failure_cases(receipts, date(2027, 1, 3))


def test_registration_serializes_membership_but_not_stops(ledger, tmp_path, monkeypatch, capsys):
    import json

    from ai_actuarial import local_collection_runtime as runtime

    ledger.register(entry())
    ledger.start_run()
    assert ledger.acquire(PAGE, "read_page")
    config = {"state_root": tmp_path, "_rights_hub": ledger}
    monkeypatch.setattr(runtime, "_load_config", lambda _: config)
    registration = tmp_path / "synthetic.json"
    registration.write_text(json.dumps(entry(PDF)), encoding="utf-8")
    command = [
        "register-rights-entry",
        "--config",
        "synthetic",
        "--entry",
        str(registration),
        "--json",
    ]
    with runtime._exclusive_lock(tmp_path / "runtime.lock"):
        assert runtime.main(command) != 0
        assert "lock" in capsys.readouterr().out.lower()
        assert rh.Hub(ledger.database_url, ledger.schema).entry(PDF) is None
        ledger.stop("demo", "withdrawal", "notice")
        with pytest.raises(rh.RightsPending):
            ledger.acquire(PAGE, "read_page")
    for _ in range(2):
        assert runtime.main(command) == 0
        assert json.loads(capsys.readouterr().out)["registered"] is True
    with pytest.raises(rh.RightsPending):
        ledger.acquire(PDF, "fetch_file")


def test_exact_site_request_denied_before_fetch_and_tracked(ledger, tmp_path, monkeypatch):
    from ai_actuarial import capacity

    runtime, state, config = run_local(ledger, tmp_path, monkeypatch, [])
    config["receipts_root"] = str(tmp_path / "receipts")
    state["sites"] = {}
    ledger.register(entry(PDF, access=["read_page"]))
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kw: None)

    class Crawler:
        site_attempts = 0
        site_budget = 50

        def begin_site(self, limit):
            self.site_budget = limit

        def _download_file(self, *args, **kwargs):
            pytest.fail("entry denied before request or storage")

    monkeypatch.setattr(runtime, "_new_crawler", lambda _: Crawler())
    result = runtime._run_site(
        "iaa", "2026-10-27", config, state, ledger.database_url, exact_url=PDF, source_page_url=PAGE
    )
    assert not state["articles"]
    [issue] = result["telemetry"]["rights_review"]
    assert issue["status"] == "pending" and issue["action"] == "fetch_file"
    assert issue["source_version"].startswith("request:")


def test_effective_terms_and_parent_identity_stop_apply_to_page_and_file(ledger):
    terms = "https://actuaries.org/terms/"
    captured(ledger, entry(terms, native_id="terms-id", component="article-page"))
    page = captured(ledger, entry(terms=[terms]))
    child = captured(ledger, entry(PDF, terms=[terms]), pdf("Research"))
    assert check(ledger, page)["execute"] and check(ledger, child)["execute"]
    ledger.stop("terms-id", "withdrawal", "notice", {"action": "create_summary"})
    assert check(ledger, page)["result"] == check(ledger, child)["result"] == "deny"
    assert check(ledger, page, "title")["execute"]
    ledger.inspect(terms, HTML.replace(b"IAA", b"Do not download"))
    with pytest.raises(rh.RightsPending):
        ledger.acquire(PDF, "fetch_file", "save")
    assert not check(ledger, page, "title")["execute"]


def test_explicit_term_restriction_and_conflict_not_mistaken_for_absence(ledger):
    row = captured(
        ledger, raw=HTML.replace(b"IAA", b"Creative Commons CC BY 4.0. All rights reserved.")
    )
    assert row["evidence"]["finding"] == "conflict"
    assert not check(ledger, row)["execute"]
    blocked = ledger.inspect(PAGE, HTML.replace(b"IAA", b"Access denied"))
    assert blocked["evidence"]["finding"] == "unchecked"
    for raw in (b"<", HTML[:-7], pdf("truncated")[:-6]):
        assert ledger.inspect(PAGE, raw)["evidence"]["finding"] == "unchecked"


def test_new_global_restrictions_survive_stale_section_and_partial_observation(ledger, tmp_path):
    from types import SimpleNamespace

    from ai_actuarial import local_collection_runtime as runtime

    root = "https://actuaries.org/terms/"
    captured(ledger, entry(root, native_id="global", component="article-page"))
    captured(ledger, entry(terms=[root]))
    raw = pdf("Original body")
    child = captured(ledger, entry(PDF, terms=[PAGE]), raw)
    assert ledger.acquire(PDF, "fetch_file", "save") and check(ledger, child)["execute"]
    ledger.inspect(root, HTML.replace(b"IAA", b"Do not download. Do not save. Do not quote."))
    for action in ("fetch_file", "save"):
        with pytest.raises(rh.RightsPending):
            ledger.acquire(PDF, action)
    assert check(ledger, child, "quote")["result"] == "deny"
    assert not check(ledger, child)["execute"]
    assert ledger.inspect(root, HTML[:-7])["evidence"]["finding"] == "unchecked"
    with pytest.raises(rh.RightsPending):
        runtime._persist_capture(
            SimpleNamespace(rights_hub=ledger), "iaa", PDF, tmp_path, raw, child["sha256"]
        )
    assert not (tmp_path / "cas").exists()
    # A restriction at an ancestor with no usable direct link still applies.
    missing = entry("https://actuaries.org/other/", terms=[PAGE], component="article-page")
    partial = captured(ledger, missing)
    assert partial["evidence"]["finding"] == "unchecked"
    assert partial["scope"]["locations"][f"terms:{PAGE}"] == "missing"
    assert check(ledger, partial, "quote")["result"] == "deny"
    assert not check(ledger, partial)["execute"]
    assert captured(ledger, entry("https://actuaries.org/unrelated.pdf"), raw)


def test_approved_arxiv_version_needs_its_own_declaration_page(ledger, tmp_path):
    paper = "https://arxiv.org/pdf/2701.01234v2"
    abstract = "https://arxiv.org/abs/2701.01234v2"
    data = entry(paper, native_id="2701.01234", source_id="arxiv", skill_version="arxiv-manual/1")
    with pytest.raises(ValueError):
        ledger.register({**data, "url": paper[:-2]})
    with pytest.raises(ValueError):
        ledger.register({**data, "terms": [abstract[:-1] + "1"]})
    ledger.register({**data, "terms": [abstract]})
    raw = pdf("Actuarial research")
    result = content_hub.ingest_live_article(
        canonical_url=paper,
        source_site="arxiv",
        source_page_url=abstract,
        title="Synthetic",
        raw_bytes=raw,
        markdown=None,
        content_type="application/pdf",
        data_root=tmp_path,
        database_url=ledger.database_url,
        schema=ledger.schema,
    )
    assert result["content_version_id"] > 0
    assert not check(ledger, ledger.inspect(paper, raw))["execute"]
    captured(
        ledger,
        {**data, "url": abstract, "component": "article-page"},
        HTML.replace(b"<body>", b'<body><meta content="test">'),
    )
    assert check(ledger, ledger.inspect(paper, raw))["execute"]


def test_composite_and_weekly_do_not_substitute_current_versions(ledger):
    from ai_actuarial.publication_date_site import weekly_original_fingerprint

    page = captured(ledger)
    attachment = captured(ledger, entry(PDF), pdf("Research"))
    sources = [(row["url"], row["sha256"]) for row in (page, attachment)]
    wanted = rights.request("create_summary", "local", "zh")
    with pytest.raises(rh.RightsPending):
        ledger.weekly_inputs({"members": [{"url": PAGE}], "snapshot": {}})
    bundle = {
        "members": [{"url": url, "first_seen": "t"} for url, _ in sources],
        "snapshot": {
            "metadata": {
                "weekly_original_dates_v1": {
                    url: {
                        "original_fingerprint": weekly_original_fingerprint(sha),
                        "snapshot_first_seen": "t",
                    }
                    for url, sha in sources
                }
            }
        },
    }
    assert ledger.weekly_inputs(bundle) == sources
    verdict = ledger.decide(sources, wanted)
    assert verdict["execute"] and len(verdict["input_components"]) == 2
    declared = [rights.binding(row["evidence"]) for row in (page, attachment)]
    assert not ledger.decide(sources, wanted, declared=declared[:1])["execute"]
    changed = ledger.inspect(PDF, pdf("Modified article"))
    assert not ledger.decide([sources[0], (PDF, changed["sha256"])], wanted, declared=declared)[
        "execute"
    ]
    ledger.stop(PDF, "withdrawal", "notice")
    assert not ledger.decide(sources, wanted)["execute"]
    assert ledger.decide(sources[:1], wanted)["execute"]


@pytest.mark.parametrize(
    "raw,config,key",
    [
        (HTML.replace(b"<footer>IAA</footer>", b""), entry(), "footer"),
        (pdf("Cover", "Body"), entry(PDF, expected_pages=3), "page:3"),
        (HTML, entry(skill_version="unrecognized/1"), "checklist"),
    ],
)
def test_absent_expected_location_requires_recheck(ledger, raw, config, key):
    row = captured(ledger, config, raw)
    assert row["evidence"]["finding"] == "unchecked"
    assert key in row["scope"]["required"]
    assert row["scope"]["locations"][key] == "missing"
    assert not check(ledger, row)["execute"]


def test_native_catalog_translation_embedding_and_manual_decisions(ledger, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ai_actuarial import catalog, embedding_service, rights_site
    from ai_actuarial.article_interpretation_english import EnglishTranslationService
    from ai_actuarial.article_interpretations import ArticleInterpretationService
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    good = entry()
    good["channels"] += [
        dict(target="china", actions=actions, language=lang, audience=group, basis_ref="synthetic")
        for lang, group, actions in (
            ("zh", "internal", ["convert", "infer", "create_summary", "title"]),
            ("zh", "admin", ["preview"]),
            ("en", "internal", ["translate"]),
        )
    ]
    row = captured(ledger, good)
    bad = captured(ledger, entry(PDF), pdf("Cover", "Do not quote", "Notes"))
    database = postgres_url_for_path(tmp_path / "site.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    sync = {
        "schema_version": 1,
        "target": "china",
        "events": rh.projection_page(
            0, database_url=ledger.database_url, schema=ledger.schema, target="china"
        ),
    }
    assert rights_site.apply_projection(sync, storage_factory=lambda: Storage(database))[
        "authority_current"
    ]
    with closing(Storage(database)) as storage:
        items = [
            dict(
                url=item["url"],
                sha256=item["sha256"],
                local_path=str(tmp_path / f"{index}.txt"),
                title="Insurance",
            )
            for index, item in enumerate((bad, row))
        ]
        monkeypatch.setattr(storage, "iter_files", lambda **kw: items)
        (tmp_path / "1.txt").write_bytes(HTML)
        opened = []

        def extract(path, **kwargs):
            opened.append(str(path))
            return "Insurance models require reliable actuarial evidence. " * 4

        monkeypatch.setattr(catalog, "extract_text", extract)
        assert [card.url for card in catalog.build_catalog(storage, None, 10)] == [PAGE]
        assert opened == [items[1]["local_path"]]
        inputs = [(PAGE, row["sha256"])]
        assert rights_site.require(storage, inputs, ["preview"], audience="admin")
        with pytest.raises(rh.RightsPending):
            rights_site.require(storage, inputs, ["preview"], audience="public")
        service = SimpleNamespace(connection=storage._conn)
        with pytest.raises(rh.RightsPending):
            ArticleInterpretationService._run_manual(service, PDF)
        with pytest.raises(rh.RightsPending):
            embedding_service.ensure_chunk_embeddings(
                storage=storage,
                chunks=[{"file_url": PDF, "markdown_hash": "a" * 64}],
                identity=object(),
            )
        draft = {
            "interpretation_id": "case",
            "file_url": PAGE,
            "raw_sha256": row["sha256"],
            "status": "skipped",
            "english_translation": {"status": "ready"},
        }
        service._get = lambda key: draft
        slot = {}
        EnglishTranslationService._translate(service, draft, {}, slot, None)
        assert slot["reason"] == "chinese_interpretation_not_current_ready"
        ledger.stop("demo", "withdrawal", "stop")
        assert catalog.build_catalog(storage, None, 10) == []
        assert opened == [items[1]["local_path"]]


def test_daily_flow_mixed_restrictions_reuse_raw_without_reacquiring(ledger, tmp_path, monkeypatch):
    from ai_actuarial import capacity
    from tests.test_local_collection_runtime import _FixtureCrawler

    runtime, state, config = run_local(ledger, tmp_path, monkeypatch, [])
    original = pdf("Actuarial research", "", "Conclusion")
    blocked = "https://actuaries.org/docs/blocked.pdf"
    ledger.register(entry(blocked, access=[]))
    ledger.register(entry(PDF))
    config["hub_connection_file"] = "synthetic"
    state = runtime._load_state(runtime._state_path(config))
    state["sites"] = {
        "iaa": {
            "queue": [{"url": url, "kind": "document", "depth": 0} for url in [blocked, PDF]],
            "cursor": 0,
        }
    }
    runtime._atomic_json(runtime._state_path(config), state)
    crawler = _FixtureCrawler(HTML, [original])
    flow = runtime._load_flow_module()
    monkeypatch.setattr(
        flow, "make_plan", lambda *_: {"items": [{"action": "collect", "site_id": "iaa"}]}
    )
    monkeypatch.setattr(runtime, "_load_flow_module", lambda: flow)
    monkeypatch.setattr(runtime, "_connection_url", lambda _: ledger.database_url)
    monkeypatch.setattr(runtime, "_new_crawler", lambda _: crawler)
    monkeypatch.setattr(
        runtime, "_invoke_target_worker", lambda *_: pytest.fail("no target dispatch")
    )
    monkeypatch.setattr(runtime, "_run_model", lambda *_: pytest.fail("no model dispatch"))
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kw: None)
    result = runtime._daily_run("2026-10-27", config, limit_reconcile=0)
    [receipt] = result["runs"]
    assert not receipt.get("error"), receipt
    assert crawler.site_attempts == 1
    reviews = receipt["telemetry"]["rights_review"]
    assert {(item["url"], item["action"]) for item in reviews} == {
        (blocked, "fetch_file"),
        (PDF, "convert"),
    }
    restored = runtime._load_state(runtime._state_path(config))
    [saved] = restored["articles"].values()
    assert saved["stage"] == "pending_retry" and saved["url"] == PDF
    assert saved["hub_version"]["content_version_id"]
    assert hashlib.sha256(original).hexdigest() == saved["raw_sha256"]
    result = runtime._process_articles("iaa", restored, config, ledger.database_url, preview=False)
    assert result["rights_review"][0]["status"] == "pending"
    assert crawler.site_attempts == 1


def test_retest_closes_only_the_repaired_use_when_next_action_is_held(
    ledger, tmp_path, monkeypatch
):
    data = entry(PDF)
    ledger.register({**data, "channels": []})
    runtime, state, config = run_local(
        ledger, tmp_path, monkeypatch, [(PDF, pdf("Actuarial research"))]
    )
    monkeypatch.setattr(
        runtime, "_run_model", lambda *args, **kwargs: pytest.fail("no approved model channel")
    )
    before = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    [issue] = before["rights_review"]
    assert issue["action"] == "convert" and issue["status"] == "pending"
    ledger.register(data)
    after = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    assert [(r["action"], r["status"]) for r in after["rights_review"]] == [
        ("convert", "retested"),
        ("title", "pending"),
    ]
    assert after["conversion"]["succeeded_count"] == 1


def test_first_observation_prohibition_precedes_permanent_save(ledger, tmp_path):
    raw = pdf("Cover", "Do not save this document.", "Conclusion")
    ledger.register(entry(PDF))
    with pytest.raises(rh.RightsPending, match="prohibits saving"):
        content_hub.ingest_live_article(
            canonical_url=PDF,
            source_site="iaa",
            source_page_url=PDF,
            title="Synthetic report",
            raw_bytes=raw,
            markdown=None,
            content_type="application/pdf",
            data_root=tmp_path,
            database_url=ledger.database_url,
            schema=ledger.schema,
        )
    sha = hashlib.sha256(raw).hexdigest()
    assert not content_hub.content_hub_read_version(
        PDF, sha, ledger.database_url, schema=ledger.schema
    )
    assert not list(tmp_path.rglob(sha))
    assert "page:2" in ledger.existing(PDF, sha)["evidence"]["locators"]
    with pytest.raises(rh.RightsPending, match="effective restriction"):
        ledger.acquire(PDF, "save")


def test_capture_no_save_keeps_only_evidence_and_continues(ledger, tmp_path, monkeypatch):
    from tests.test_local_collection_runtime import _FixtureCrawler

    runtime, state, _ = run_local(ledger, tmp_path, monkeypatch, [])
    other = "https://actuaries.org/docs/other.pdf"
    blocked = pdf("Cover", "Do not save this document.")
    allowed = pdf("Insurance assessment")
    ledger.register(entry(PDF))
    crawler = _FixtureCrawler(HTML, [blocked, allowed])
    crawler.rights_hub = ledger
    queue = [{"url": url, "kind": "document", "depth": 0} for url in (PDF, other)]
    site_state = {"queue": queue, "cursor": 0}
    state["sites"] = {"iaa": site_state}
    result = runtime._capture(
        runtime.SITES["iaa"], state, crawler, tmp_path, site_state, initial_frontier=queue
    )
    assert [row["url"] for row in result["downloads"]] == [other]
    (issue,) = result["rights_review"]
    sha = hashlib.sha256(blocked).hexdigest()
    assert issue["action"] == "save" and issue["source_version"] == sha
    assert ledger.existing(PDF, sha)["evidence"]["evidence_version"] == issue["evidence_version"]
    assert not runtime._local_cas_path(tmp_path, sha).exists()
    assert (
        runtime._local_cas_path(tmp_path, hashlib.sha256(allowed).hexdigest()).read_bytes()
        == allowed
    )
    assert not any(row["url"] == PDF for row in state["articles"].values())


def test_unprojected_entry_is_not_treated_as_legacy_in_native_catalog(
    ledger, tmp_path, monkeypatch
):
    from ai_actuarial import catalog, rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    captured(ledger)
    db = postgres_url_for_path(tmp_path / "native.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    events = rh.projection_page(
        0, database_url=ledger.database_url, schema=ledger.schema, target="china"
    )
    assert rights_site.apply_projection(
        {"schema_version": 1, "target": "china", "events": events},
        storage_factory=lambda: Storage(db),
    )["authority_current"]
    b = captured(ledger, entry(PDF, channels=[]), pdf("Document"))
    ledger.stop(PDF, "withdrawal", "synthetic stop")
    assert ledger.revision() > events[-1]["revision"]
    legacy = "https://actuaries.org/docs/legacy.pdf"
    with closing(Storage(db)) as storage:
        monkeypatch.setattr(
            storage,
            "iter_files",
            lambda **kw: [
                {
                    "url": url,
                    "sha256": b["sha256"],
                    "local_path": str(tmp_path / name),
                    "title": "Insurance",
                }
                for url, name in [(PDF, "source"), (legacy, "legacy")]
            ],
        )
        opened = []

        def extract(path):
            opened.append(path)
            return "Insurance models require reliable actuarial evidence. " * 4

        monkeypatch.setattr(catalog, "extract_text", extract)
        result = catalog.build_catalog(storage, None, 10)
    assert opened == [tmp_path / "legacy"]
    assert [row.url for row in result] == [legacy]


def test_en_resend_must_check_zh_data_present_in_wire(ledger, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from tests.test_local_collection_runtime import _sync_draft

    draft = _sync_draft("english-retransmission")
    draft.update(file_url=PAGE, raw_sha256=hashlib.sha256(HTML).hexdigest())
    from ai_actuarial.article_interpretations import _hash

    draft["content_key"] = _hash(draft["raw_sha256"] + draft["markdown_sha256"])
    draft["english_translation"] = {
        "status": "ready",
        "title_en": "Methods",
        "body_markdown_en": "English article",
    }
    row = captured(
        ledger,
        entry(
            channels=[
                {
                    "target": "overseas",
                    "actions": ["send_text"],
                    "language": "en",
                    "audience": "internal",
                    "basis_ref": "en only",
                },
                {
                    "target": "overseas",
                    "actions": ["publish_translation"],
                    "language": "en",
                    "audience": "public",
                    "basis_ref": "en only",
                },
            ]
        ),
    )
    sha = row["sha256"]
    denial = ledger.stop(
        PAGE,
        "explicit_deny",
        "zh blocked",
        {"target": "overseas", "language": "zh", "action": "send_text"},
    )
    assert not ledger.decide([(PAGE, sha)], rights.request("send_text", "overseas", "zh"))[
        "execute"
    ]
    assert ledger.decide([(PAGE, sha)], rights.request("send_text", "overseas", "en"))["execute"]
    monkeypatch.setattr(
        runtime,
        "_sync_rights",
        lambda *_args, **_kw: {
            "overseas": {"rights_revision": ledger.revision(), "authority_current": True}
        },
    )
    identity = worker._interpretation_identity(draft)
    source_identity = worker._interpretation_source_identity(identity, draft)
    locales = {
        locale: {
            "locale_digest": worker._interpretation_locale_digest(draft, locale),
            "reader_fields": worker._interpretation_reader_fields(draft, locale),
        }
        for locale in ("zh", "en")
    }
    ack = {
        locale: {"status": "acknowledged", "source_identity": source_identity, **locales[locale]}
        for locale in locales
    }
    calls = []

    def invoke(_config, target, payload):
        if payload["operation"] == "list_article_interpretation_sync_candidates":
            return dict(
                operation=payload["operation"],
                target="china",
                drafts=[
                    {
                        "identity": identity,
                        "source_identity": source_identity,
                        "draft": draft,
                        "locales": locales,
                        "targets": {
                            "china": ack,
                            "overseas": {"zh": ack["zh"], "en": {"status": "pending"}},
                        },
                    }
                ],
                issues=[],
            )
        if payload["operation"] == "record_article_interpretation_target_ack":
            return {"status": "unknown"}
        assert payload["operation"] == "sync_article_interpretation"
        calls.append(payload)
        return {"error": "simulation stops before target"}

    runtime._sync_saved_remote_article_interpretations({"_rights_hub": ledger}, invoke=invoke)
    assert not calls
    scope = {"target": "overseas", "language": "zh", "action": "send_text"}
    ledger.release(denial, PAGE, scope, "operator", "independent", "new consent")
    config = ledger.entry(PAGE)
    config["channels"].append(
        {**scope, "actions": ["send_text"], "audience": "internal", "basis_ref": "zh approved"}
    )
    ledger.register(config)
    runtime._sync_saved_remote_article_interpretations({"_rights_hub": ledger}, invoke=invoke)
    assert len(calls) == 1 and calls[0]["locale"] == "en"
    assert calls[0]["draft"]["body_markdown_zh"] == draft["body_markdown_zh"]


def test_expiring_review_stays_bound_to_one_component_and_version(ledger):
    from datetime import UTC, datetime

    a = captured(ledger)
    b = captured(ledger, entry(PDF), pdf("Insurance research"))
    assert check(ledger, a)["execute"] and check(ledger, b)["execute"]

    def deny(valid_until):
        ledger.review(
            PAGE,
            a["sha256"],
            {
                **rights.request("create_summary", "local", "zh"),
                "evidence_version": a["evidence"]["evidence_version"],
                "reviewed_at": datetime.now(UTC).isoformat(),
                "valid_until": valid_until,
                "rule_version": "independent-v1",
                "reviewer_ref": "project-reviewer",
                "basis_ref": "page-only restriction",
                "decision": "deny",
            },
        )

    deny(datetime.now(UTC).isoformat())
    assert check(ledger, b)["execute"] and check(ledger, a)["execute"]
    deny("2099-12-31T00:00:00Z")
    assert check(ledger, a)["result"] == "deny" and check(ledger, b)["execute"]
    assert check(ledger, ledger.inspect(PAGE, HTML, recheck=True))["result"] == "deny"
    updated = ledger.inspect(PAGE, HTML.replace(b"Risk", b"Updated risk"))
    assert check(ledger, updated)["execute"]
    ledger.stop("demo", "withdrawal", "all components")
    assert all(check(ledger, row)["result"] == "deny" for row in (a, b, updated))


@pytest.mark.parametrize("next_page", ["https://actuaries.org/new-index/", PDF])
def test_rotated_retry_preserves_and_retests_fetch_at_original_action(
    ledger, tmp_path, monkeypatch, next_page
):
    from tests.test_local_collection_runtime import _FixtureCrawler

    runtime, state, _ = run_local(ledger, tmp_path, monkeypatch, [])
    ledger.register(entry(PDF, access=[]))
    raw = pdf("Approved research")
    crawler = _FixtureCrawler(HTML, [raw])
    crawler.rights_hub = ledger
    site_state = {"queue": [{"url": PDF, "kind": "document", "depth": 0}], "cursor": 0}
    state["sites"] = {"iaa": site_state}
    attempts = []
    original = crawler._download_file

    def download(url, *args, **kwargs):
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("synthetic source unreachable")
        return original(url, *args, **kwargs)

    monkeypatch.setattr(crawler, "_download_file", download)

    def capture():
        return runtime._capture(
            runtime.SITES["iaa"],
            state,
            crawler,
            tmp_path,
            site_state,
            initial_frontier=[{"url": next_page, "kind": "page", "depth": 0}],
            record_portals=False,
        )

    first = capture()
    (issue,) = first["rights_review"]
    assert issue["action"] == "fetch_file" and issue["status"] == "pending"
    assert not attempts and not first["request_count"]
    assert site_state["retry_queue"][0]["rights_issue"] == issue
    assert capture()["rights_review"] == [issue] and not attempts
    ledger.register(entry(PDF))
    failed = capture()
    assert attempts == [PDF] and any(
        "synthetic source unreachable" in error for error in failed["errors"]
    )
    assert not any(row["status"] == "retested" for row in failed["rights_review"])
    assert site_state["retry_queue"][0]["rights_issue"] == issue
    success = capture()
    assert attempts == [PDF, PDF] and not site_state.get("retry_queue")
    assert success["rights_review"] == [
        {**issue, "status": "retested", "acquired_version": hashlib.sha256(raw).hexdigest()}
    ]


def test_catalog_destination_is_checked_not_only_provider(ledger, tmp_path, monkeypatch):
    from ai_actuarial import catalog_incremental, catalog_llm, rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    config = entry(
        channels=[
            {
                "target": target,
                "actions": actions,
                "language": lang,
                "audience": "internal",
                "basis_ref": basis,
                **({"base_url": "https://approved-model.example/v1"} if target == "openai" else {}),
            }
            for target, actions, basis in (
                ("china", ["convert", "title", "create_summary"], "local catalog"),
                (
                    "openai",
                    ["send_text", "create_summary", "infer"],
                    "only https://approved-model.example/v1",
                ),
            )
            for lang in ("zh", "en")
        ]
    )
    row = captured(ledger, config)
    db = postgres_url_for_path(tmp_path / "catalog.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    events = rh.projection_page(
        0, database_url=ledger.database_url, schema=ledger.schema, target="china"
    )
    rights_site.apply_projection(
        {"schema_version": 1, "target": "china", "events": events},
        storage_factory=lambda: Storage(db),
    )
    source_file = tmp_path / "synthetic.txt"
    source_file.write_bytes(HTML)
    calls = []

    def dispatch(*_args, **values):
        calls.append(values["base_url"])
        raise OSError("transport stub: no network")

    monkeypatch.setattr(catalog_llm, "catalog_with_openai", dispatch)

    def catalog(endpoint):
        return catalog_incremental._process_single_row(
            {
                "url": PAGE,
                "sha256": row["sha256"],
                "local_path": str(source_file),
                "title": "Research",
                "source_site": "IAA",
                "original_filename": "synthetic.txt",
            },
            db_path=db,
            max_chars=1000,
            ai_only=False,
            provider="openai",
            input_source="source",
            catalog_base_url=endpoint,
        )

    catalog("https://other-model.example/v1")
    assert not calls
    catalog("https://approved-model.example/v1")
    assert calls == ["https://approved-model.example/v1"]
    source_file.write_bytes(HTML.replace(b"Complete", b"Replaced"))
    assert catalog("https://approved-model.example/v1")[2] == "error:rights_review"
    assert len(calls) == 1
    source_file.write_bytes(HTML)
    ledger.stop(
        PAGE,
        "explicit_deny",
        "model cannot infer",
        {"target": "openai", "language": "en", "action": "infer"},
    )
    rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": rh.projection_page(
                0, database_url=ledger.database_url, schema=ledger.schema, target="china"
            ),
        },
        storage_factory=lambda: Storage(db),
    )
    assert catalog("https://approved-model.example/v1")[2] == "error:rights_review"
    assert len(calls) == 1


def _approve_summary(ledger, row):
    from datetime import UTC, datetime

    ledger.review(
        row["url"],
        row["sha256"],
        {
            **rights.request("create_summary", "local", "zh"),
            "evidence_version": row["evidence"]["evidence_version"],
            "rule_version": "editor-v1",
            "reviewed_at": datetime.now(UTC).isoformat(),
            "reviewer_ref": "editor",
            "decision": "allow",
            "basis_ref": "independent license",
            "recheck_on": "license or original change",
        },
    )


@pytest.fixture
def projected_catalog(ledger, tmp_path, monkeypatch, request):
    from ai_actuarial import rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    url = getattr(request, "param", PAGE)
    raw = HTML if url == PAGE else pdf("Insurance research")
    registration = entry(url)
    registration["channels"] += [
        dict(grant, target="china", actions=[*grant["actions"], "ocr"])
        for grant in registration["channels"]
    ]
    row = captured(ledger, registration, raw)
    db = postgres_url_for_path(tmp_path / "native.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": rh.projection_page(
                0, database_url=ledger.database_url, schema=ledger.schema, target="china"
            ),
        },
        storage_factory=lambda: Storage(db),
    )
    path = tmp_path / ("article.html" if url == PAGE else "article.pdf")
    path.write_bytes(raw)
    with closing(Storage(db)) as storage:
        storage.upsert_file(
            url,
            row["sha256"],
            "Insurance",
            "iaa",
            None,
            path.name,
            str(path),
            len(raw),
            "text/html" if url == PAGE else "application/pdf",
            None,
            None,
            None,
        )
    return db, path, row["sha256"]


@pytest.mark.parametrize("mode", ["--legacy", "--legacy-incremental", ""])
def test_catalog_cli_keeps_changed_original_pending(
    projected_catalog, tmp_path, monkeypatch, mode, caplog
):
    from ai_actuarial import catalog, cli
    from ai_actuarial.storage import Storage

    db, path, sha = projected_catalog
    path.write_bytes(HTML.replace(b"Complete", b"Replaced"))
    good = tmp_path / "legacy.txt"
    good.write_bytes(b"Insurance risk research.")
    with closing(Storage(db)) as storage:
        storage.upsert_file(
            "https://example.test/legacy",
            hashlib.sha256(good.read_bytes()).hexdigest(),
            "Legacy",
            "iaa",
            None,
            "legacy.txt",
            str(good),
            good.stat().st_size,
            "text/plain",
            None,
            None,
            None,
        )
    opened = []

    def extract(current, **kw):
        opened.append(current)
        return "Insurance risk and pricing models. " * 8

    monkeypatch.setattr(catalog, "extract_text", extract)
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(cli, "resolve_database_config", lambda _: db)
    monkeypatch.setattr(cli, "resolve_data_root", lambda _: tmp_path)
    args = cli.build_parser().parse_args(["catalog", *mode.split()])
    status = cli.cmd_catalog(args)
    assert opened == [good]
    assert status != 0 and "rights_review" in caplog.text
    path.write_bytes(HTML)
    args.retry_errors = True
    assert cli.cmd_catalog(args) == 0
    assert opened.count(path) == 1


def test_weekly_input_accepts_exact_native_catalog_sha(projected_catalog):
    from ai_actuarial import rights_site
    from ai_actuarial.publication_date_site import weekly_original_fingerprint
    from ai_actuarial.storage import Storage

    db, _, sha = projected_catalog
    with closing(Storage(db)) as storage:
        storage.upsert_catalog_item(
            {"url": PAGE, "sha256": sha, "category": "AI", "summary": "Insurance"}
        )
        members = [{"url": PAGE, "first_seen": "t"}]
        snapshot = {
            "metadata": {
                "weekly_original_dates_v1": {
                    PAGE: {
                        "original_fingerprint": weekly_original_fingerprint(sha),
                        "snapshot_first_seen": "t",
                    }
                }
            }
        }
        assert rights_site.weekly_inputs(storage, snapshot, members) == [(PAGE, sha)]
        storage._conn.execute(
            "UPDATE catalog_items SET file_sha256=? WHERE file_url=?", ("a" * 64, PAGE)
        )
        with pytest.raises(rh.RightsPending):
            rights_site.weekly_inputs(storage, snapshot, members)


@pytest.mark.parametrize("projected_catalog", [PDF], indirect=True)
def test_local_ocr_requires_ocr_without_sending(projected_catalog, ledger, monkeypatch):
    from types import SimpleNamespace

    from ai_actuarial import rights_site, task_runtime
    from ai_actuarial.storage import Storage

    db, path, sha = projected_catalog
    task = task_runtime.NativeTaskRuntime.__new__(task_runtime.NativeTaskRuntime)
    calls = []
    monkeypatch.setattr(task_runtime, "apply_ocr_runtime_environment", lambda *a: None)
    monkeypatch.setattr(
        task_runtime, "_convert_document_path", lambda path, **kw: calls.append(kw["engine"])
    )
    with closing(Storage(db)) as storage:

        def local(engine):
            return SimpleNamespace(
                provider="local", engine=engine, model=engine, api_key=None, base_url=None
            )

        def convert(engine):
            return task._convert_markdown_candidate_chain(
                path,
                file_url=PDF,
                source_sha256=sha,
                storage=storage,
                config={},
                md_config={},
                explicit_runtime=local(engine) if engine else None,
            )

        convert("marker")
        raw = path.read_bytes()
        path.write_bytes(pdf("Different article"))
        with pytest.raises(rh.RightsPending, match="ocr.*original changed"):
            convert("marker")
        path.write_bytes(raw)
        ledger.stop(PDF, "explicit_deny", "cannot OCR", {"action": "ocr"})
        rights_site.apply_projection(
            {
                "schema_version": 1,
                "target": "china",
                "events": rh.projection_page(
                    0, database_url=ledger.database_url, schema=ledger.schema, target="china"
                ),
            },
            storage_factory=lambda: Storage(db),
        )
        with pytest.raises(rh.RightsPending, match="ocr"):
            convert("marker")
        monkeypatch.setattr(
            task_runtime, "resolve_ocr_runtime", lambda **kw: local(kw["engine_override"])
        )
        monkeypatch.setattr(task_runtime, "candidate_chain_for_path", lambda *a, **k: ["marker"])
        with pytest.raises(rh.RightsPending, match="ocr"):
            convert(None)
        monkeypatch.setattr(
            task_runtime, "candidate_chain_for_path", lambda *a, **k: ["marker", "local"]
        )
        convert(None)
        assert calls == ["marker", "local"]


def test_catalog_cli_reports_permission_hold(
    projected_catalog, ledger, tmp_path, monkeypatch, caplog
):
    from ai_actuarial import cli

    db, _, _ = projected_catalog
    ledger.stop(PAGE, "withdrawal", "new hold")
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(cli, "resolve_database_config", lambda _: db)
    monkeypatch.setattr(cli, "resolve_data_root", lambda _: tmp_path)
    args = cli.build_parser().parse_args(["catalog", "--legacy"])
    assert cli.cmd_catalog(args) != 0 and "rights_review" in caplog.text


def test_independent_and_automatic_inputs_use_their_own_decisions(ledger):
    page = captured(ledger, entry(automatic=False), HTML.replace(b"IAA", b"Copyright CC BY"))
    attachment = captured(ledger, entry(PDF), pdf("Independent attachment body"))
    wanted = rights.request("create_summary", "local", "zh")
    inputs = [(row["url"], row["sha256"]) for row in (page, attachment)]
    assert not ledger.decide(inputs, wanted)["execute"]
    _approve_summary(ledger, page)
    separate = [ledger.decide([x], wanted) for x in inputs]
    assert all(part["execute"] for part in separate)
    composite = ledger.decide(inputs, wanted)
    assert composite["execute"]
    assert composite["input_components"] == [part["input_components"][0] for part in separate]
    assert not ledger.decide(inputs, rights.request("infer", "local", "zh"))["execute"]
    ledger.register(entry(PDF, channels=[]))
    assert not ledger.decide(inputs, wanted)["execute"]
    ledger.register(entry(PDF))
    ledger.stop(PAGE, "withdrawal", "individual stop")
    assert ledger.decide(inputs, wanted)["result"] == "deny"


def test_searchable_header_does_not_cover_an_unreadable_scanned_fragment(ledger):
    from PIL import Image, ImageDraw
    from pypdf import PdfReader

    writer = PdfWriter()
    page = writer.add_page(PdfReader(BytesIO(pdf("Searchable report heading"))).pages[0])
    scan = Image.new("RGB", (800, 120), "white")
    ImageDraw.Draw(scan).text(
        (25, 20), "ALL RIGHTS RESERVED. DO NOT QUOTE OR SHARE.", fill="black", font_size=26
    )
    fragment = BytesIO()
    scan.save(fragment, "PDF")
    page.merge_page(PdfReader(BytesIO(fragment.getvalue())).pages[0])
    combined = BytesIO()
    writer.write(combined)
    raw = combined.getvalue()
    assert page.images and "Searchable report heading" in page.extract_text()
    assert "DO NOT QUOTE" not in page.extract_text()
    row = captured(ledger, entry(PDF), raw)
    assert row["scope"]["locations"]["page:1"] == "scan_unreadable"
    assert row["evidence"]["finding"] == "unchecked"
    assert not check(ledger, row)["execute"]
    _approve_summary(ledger, row)
    assert check(ledger, row)["execute"]
    assert not check(ledger, row, "infer")["execute"]
    assert check(ledger, ledger.inspect(PDF, pdf("Readable full text")))["execute"]


def test_catalog_never_dispatches_a_previous_denied_original(ledger, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from ai_actuarial import ai_runtime, catalog_incremental, catalog_llm, rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    endpoint = "https://approved-model.example/v1"
    config = entry(
        channels=[
            {
                "target": target,
                "actions": actions,
                "language": lang,
                "audience": "internal",
                "basis_ref": "synthetic",
                **({"base_url": endpoint} if target == "openai" else {}),
            }
            for lang in ("zh", "en")
            for target, actions in (
                ("china", ["title", "create_summary", "create_analysis", "embed"]),
                ("openai", ["send_text", "create_summary", "infer", "ocr", "send_file"]),
            )
        ]
    )
    past = captured(
        ledger, config, HTML.replace(b"Complete article body.", b"Do not share the old article.")
    )
    current = ledger.inspect(PAGE, HTML)
    with pytest.raises(rh.RightsPending, match="deny"):
        ledger.require([(PAGE, past["sha256"])], ["send_text"], "openai", "zh", base_url=endpoint)
    assert ledger.require(
        [(PAGE, current["sha256"])], ["send_text"], "openai", "zh", base_url=endpoint
    )
    db = postgres_url_for_path(tmp_path / "catalog.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    assert rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": rh.projection_page(
                0, database_url=ledger.database_url, schema=ledger.schema, target="china"
            ),
        },
        storage_factory=lambda: Storage(db),
    )["authority_current"]
    prior_text = "Do not share the old article. Synthetic text from the original revision only."

    def save_file(storage, row):
        storage.upsert_file(
            PAGE,
            row["sha256"],
            "Demo",
            "IAA",
            PAGE,
            "demo.html",
            str(tmp_path / "demo.html"),
            100,
            "text/html",
            None,
            None,
            None,
        )

    with closing(Storage(db)) as storage:
        save_file(storage, past)
        assert storage.update_file_markdown(PAGE, prior_text) == (True, None)
        save_file(storage, current)
        assert storage.get_file_by_url(PAGE)["sha256"] == current["sha256"]
        assert storage.get_file_markdown(PAGE)["markdown_content"] == prior_text

    monkeypatch.setattr(
        ai_runtime,
        "resolve_ai_function_runtime",
        lambda *a, **kw: SimpleNamespace(
            provider="openai", model="synthetic", api_key="synthetic", base_url=endpoint
        ),
    )
    calls = []

    def transport(**kw):
        calls.append(kw["content"])
        return SimpleNamespace(
            summary="New version",
            keywords=["risk"],
            category="AI",
            suggested_title="Insurance",
            bilingual_metadata={
                lang: dict(
                    title="Insurance", summary="New version", keywords=["risk"], category="AI"
                )
                for lang in ("zh", "en")
            },
        )

    monkeypatch.setattr(catalog_llm, "catalog_with_openai", transport)
    options = dict(
        db_path=db,
        out_jsonl=tmp_path / "out.jsonl",
        out_md=tmp_path / "out.md",
        provider="openai",
        input_source="markdown",
        max_workers=1,
        skip_existing=False,
    )
    for stats in (
        catalog_incremental.run_catalog_for_urls(file_urls=[PAGE], **options),
        catalog_incremental.run_incremental_catalog(**options),
    ):
        assert stats["error_samples"] == ["rights_review"]
    assert not calls

    # The catalog record can advance without replacing the old Markdown.
    new_text = "  Synthetic text exclusively from the current approved article.\n"
    proof = {
        "content_version_id": 77,
        "markdown_sha256": hashlib.sha256(new_text.encode()).hexdigest(),
    }
    with closing(Storage(db)) as storage:
        storage._conn.execute(
            "UPDATE catalog_items SET sha256=?, file_sha256=?, bilingual_metadata_json=? WHERE file_url=?",
            (current["sha256"], current["sha256"], json.dumps({"hub_enrichment": proof}), PAGE),
        )
        storage._conn.execute(
            "INSERT INTO report_material_versions (url,sha256,version_id) VALUES (?,?,?)",
            (PAGE, current["sha256"], 77),
        )
        storage._conn.commit()
        from ai_actuarial.api.services.files_write import generate_file_chunk_sets
        from ai_actuarial.article_interpretations import ArticleInterpretationService
        from ai_actuarial.rag import semantic_chunking

        with pytest.raises(rh.RightsPending):
            ArticleInterpretationService._run_manual(
                SimpleNamespace(connection=storage._conn), PAGE
            )
        assert catalog_incremental.run_catalog_for_urls(file_urls=[PAGE], **options)[
            "error_samples"
        ] == ["rights_review"]
        assert not calls
        chunked = []

        def split(text, **kwargs):
            chunked.append(text)
            return [
                SimpleNamespace(chunk_index=0, content=text, token_count=9, section_hierarchy=[])
            ]

        monkeypatch.setattr(
            semantic_chunking, "SemanticChunker", lambda **kw: SimpleNamespace(chunk_document=split)
        )
        with pytest.raises(rh.RightsPending):
            generate_file_chunk_sets(db_path=db, file_url=PAGE, payload={})
        assert not chunked
        assert storage.update_file_markdown(PAGE, new_text) == (True, None)
        assert generate_file_chunk_sets(db_path=db, file_url=PAGE, payload={})["chunk_count"] == 1
        assert chunked == [new_text]
        from ai_actuarial import task_runtime

        runtime = task_runtime.NativeTaskRuntime.__new__(task_runtime.NativeTaskRuntime)
        sent = []
        monkeypatch.setattr(task_runtime, "apply_ocr_runtime_environment", lambda *a: None)
        monkeypatch.setattr(
            task_runtime,
            "_convert_document_path",
            lambda path, **kw: sent.append(path.read_bytes()),
        )
        path = tmp_path / "staged.html"

        def ocr():
            runtime._convert_markdown_candidate_chain(
                path,
                file_url=PAGE,
                source_sha256=current["sha256"],
                storage=storage,
                config={},
                md_config={},
                explicit_runtime=SimpleNamespace(
                    provider="openai",
                    engine="synthetic",
                    model="synthetic",
                    api_key="synthetic",
                    base_url=endpoint,
                ),
            )

        path.write_bytes(HTML.replace(b"Complete", b"Earlier"))
        with pytest.raises(rh.RightsPending, match="original changed"):
            ocr()
        assert not sent
        path.write_bytes(HTML)
        ocr()
        assert sent == [HTML]
    for _ in range(2):
        assert (
            catalog_incremental.run_catalog_for_urls(file_urls=[PAGE], **options)["processed"] == 1
        )
    assert calls == [new_text.strip()] * 2


@pytest.mark.parametrize("outcome", ["written", "backlog", "wrong_url", "lost_ack", "timeout"])
def test_target_retest_requires_an_exact_confirmed_transfer(ledger, tmp_path, monkeypatch, outcome):
    import json

    from ai_actuarial.local_collection_runtime import _target_metadata_fingerprint

    raw = pdf("Actuarial research section")
    original = captured(ledger, entry(PDF), raw)
    runtime, state, config = run_local(ledger, tmp_path, monkeypatch, [(PDF, raw)])
    [article] = state["articles"].values()
    markdown = "Pricing analysis uses AI methods."
    item = {
        **article,
        "blob_availability": "present",
        "content_version_id": 91,
        "markdown_text_variant_id": 101,
        "markdown": markdown,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "bilingual_metadata": {
            language: {
                "title": "Pricing and AI",
                "summary": markdown,
                "category": "AI",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
        "categories": [{"key": "AI", "evidence": ["Pricing analysis"]}],
        "date_facts": {
            "publication_date": None,
            "revision_date": None,
            "document_version_date": None,
        },
        "source_signature": "a" * 64,
        "result_sha256": "b" * 64,
        "ai_candidate": True,
    }
    monkeypatch.setattr(runtime, "_prepare_hub_article", lambda *a, **kw: (item, False, False))
    monkeypatch.setattr(
        runtime,
        "_sync_rights",
        lambda config, ledger, only_target: {
            only_target: {"authority_current": True, "rights_revision": ledger.revision()}
        },
    )
    calls = []
    probes = []

    def target_transport(config, target, payload):
        if payload.get("operation") == "read_article_delivery":
            assert not payload.get("items")
            probes.append(target)
            return {"schema_version": 1, "target": target}
        calls.append(target)
        assert target == "china"
        assert payload["items"][0]["raw_sha256"] == original["sha256"]
        if outcome == "lost_ack":
            return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
        if outcome == "timeout":
            raise TimeoutError("simulated delivery without readback")
        return {
            "ready_status": "succeeded",
            "failures": [],
            "acknowledgements": [
                {
                    "url": PAGE if outcome == "wrong_url" else PDF,
                    "content_version_id": 91,
                    "raw_sha256": original["sha256"],
                    "status": "written",
                    "metadata_fingerprint": _target_metadata_fingerprint(item),
                }
            ],
        }

    monkeypatch.setattr(runtime, "_invoke_target_worker", target_transport)
    before = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    initial = [i for i in before["rights_review"] if i["target"] == "china"]
    assert len(initial) == 1 and initial[0]["action"] == "send_file"
    assert initial[0]["status"] == "pending" and not calls
    state = json.loads((tmp_path / "runtime-state.json").read_text(encoding="utf-8"))
    assert initial[0]["language"] == "zh"
    allowed = ledger.entry(PDF)
    allowed["channels"] += [
        {
            "target": "china",
            "actions": actions,
            "language": lang,
            "audience": audience,
            "basis_ref": "synthetic",
        }
        for lang in ("zh", "en")
        for audience, actions in (
            ("internal", ["send_file", "send_text", "save"]),
            ("public", ["publish_summary", "title", "source_link"]),
        )
    ]
    ledger.register({**allowed, "channels": allowed["channels"][:-2]})
    partial = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    unresolved = [i for i in partial["rights_review"] if i["target"] == "china"]
    assert not calls and all(i["status"] == "pending" for i in unresolved)
    english = next(i for i in unresolved if i["language"] == "en")
    ledger.register(allowed)

    if outcome == "backlog":
        monkeypatch.setattr(
            runtime, "content_hub_list_ai_versions", lambda **kw: {"versions": [item]}
        )
        monkeypatch.setattr(runtime, "content_hub_ai_url_versions", lambda *a, **kw: {PDF: [91]})
        monkeypatch.setattr(runtime, "_refresh_pending_target_item", lambda row, hub: (row, None))
        monkeypatch.setattr(runtime, "_publish_catalog_followups", lambda *a: None)
        backlog = runtime.reconcile_backlog(config, state, ledger.database_url)
        assert {**initial[0], "status": "retested"} in backlog["rights_review"]
        assert backlog["pending_target_reconciliation"] == 1
    after = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
    assert calls == ["china"]
    assert any(
        i["target"] == "overseas" and i["status"] == "pending" for i in after["rights_review"]
    )
    if outcome in {"wrong_url", "lost_ack", "timeout"}:
        assert not after["target"]["china"]["acknowledged"]
        assert not any(i["status"] == "retested" for i in after["rights_review"])
        again = runtime._process_articles("iaa", state, config, ledger.database_url, preview=False)
        assert calls == ["china"] and again["target"]["china"]["pending"] == 1
        assert again["target"]["china"]["ready_status"] == "unknown"
        assert probes == ["china"]
    else:
        assert after["target"]["china"]["acknowledged"] == 1
        for issue in (initial[0], english):
            assert {**issue, "status": "retested"} in after["rights_review"]


def test_historical_independent_approval_maps_original_timestamp(ledger):
    from datetime import UTC, datetime, timedelta

    original = captured(ledger, raw=HTML.replace(b"IAA", b"Copyright: CC BY"))
    now = datetime.now(UTC)
    approval = {
        **rights.request("convert", "local", "zh"),
        "evidence_version": original["evidence"]["evidence_version"],
        "rule_version": "prior-approval",
        "reviewer_ref": "editor",
        "basis_ref": "original-sha-exact-approval",
        "reviewed_at": (now - timedelta(days=30)).isoformat(),
        "valid_until": (now + timedelta(days=30)).isoformat(),
        "decision": "allow",
        "recheck_on": "original changes",
    }
    ref = ledger.review(PAGE, original["sha256"], approval)
    with ledger.transaction() as cursor:
        cursor.execute("SELECT payload FROM rights_decisions WHERE decision_ref=%s", (ref,))
        assert cursor.fetchone()[0]["review"] == approval
    assert check(ledger, original, "convert")["execute"]
    assert not check(ledger, original, "title")["execute"]
    with pytest.raises(ValueError, match="not an independent"):
        ledger.review(
            PAGE,
            original["sha256"],
            {**approval, "reviewed_at": (now + timedelta(days=1)).isoformat()},
        )
    expired = {
        **approval,
        **rights.request("title", "local", "zh"),
        "valid_until": (now - timedelta(days=1)).isoformat(),
    }
    ledger.review(PAGE, original["sha256"], expired)
    assert not check(ledger, original, "title")["execute"]
    ledger.stop(PAGE, "withdrawal", "current stop")
    assert check(ledger, original, "convert")["result"] == "deny"


def test_recategory_does_not_send_summary_from_denied_old_edition(ledger, tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import openai

    from ai_actuarial import catalog_llm, rights_site
    from ai_actuarial.recategory import apply_recategory
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_recategory import _add_item, _write_categories

    categories = tmp_path / "categories.yaml"
    monkeypatch.setenv("CATEGORIES_CONFIG_PATH", str(categories))
    _write_categories(categories, {"Finance": ["finance"]})
    config = entry()
    endpoint = "https://example.invalid/v1"
    config["channels"].append(
        {
            "target": "openai",
            "base_url": endpoint,
            "language": "zh",
            "audience": "internal",
            "actions": ["send_text", "infer"],
            "basis_ref": "synthetic",
        }
    )
    older = captured(ledger, config)
    newer = ledger.inspect(PAGE, HTML.replace(b"Complete", b"Revised"))
    request = rights.request("send_text", "openai", "zh")
    ledger.review(
        PAGE,
        older["sha256"],
        {
            **request,
            "evidence_version": older["evidence"]["evidence_version"],
            "rule_version": "editorial",
            "reviewer_ref": "editor",
            "basis_ref": "older-only",
            "reviewed_at": datetime.now(UTC).isoformat(),
            "decision": "deny",
            "recheck_on": "original changes",
        },
    )
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    site = postgres_url_for_path(tmp_path / "recategory.db")
    assert rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": rh.projection_page(
                0, database_url=ledger.database_url, schema=ledger.schema, target="china"
            ),
        },
        storage_factory=lambda: Storage(site),
    )["authority_current"]
    monkeypatch.setattr(
        catalog_llm,
        "resolve_ai_function_runtime",
        lambda *a, **k: SimpleNamespace(
            provider="openai",
            base_url=endpoint,
            model="gpt-4.1-mini",
            api_key="synthetic",
            raw_config={},
        ),
    )
    calls = []

    def create(**kw):
        calls.append(kw["messages"][-1]["content"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"belongs":true}'))]
        )

    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    with closing(Storage(site)) as storage:

        def put_file(digest):
            storage.upsert_file(
                PAGE,
                digest,
                "Risk and insurance",
                "iaa",
                None,
                "article.html",
                "article.html",
                99,
                "text/html",
                None,
                None,
                None,
            )

        put_file(older["sha256"])
        storage.upsert_catalog_item(
            {
                "url": PAGE,
                "sha256": older["sha256"],
                "category": "Other",
                "summary": "Actuarial legacy edition summary",
                "keywords": [],
            }
        )
        put_file(newer["sha256"])
        row = storage._conn.execute(
            "SELECT f.sha256,c.sha256 FROM files f JOIN catalog_items c ON c.file_url=f.url WHERE f.url=?",
            (PAGE,),
        ).fetchone()
        assert tuple(row) == (newer["sha256"], older["sha256"])
        assert ledger.require(
            [(PAGE, newer["sha256"])], ["send_text"], "openai", "zh", base_url=endpoint
        )
        try:
            ledger.require(
                [(PAGE, older["sha256"])], ["send_text"], "openai", "zh", base_url=endpoint
            )
        except rh.RightsPending as exc:
            assert exc.reason == "deny"
        else:
            raise AssertionError("old edition should be denied")
        _write_categories(categories, {"Finance": ["finance"], "Insurance": ["Actuarial"]})
        _add_item(storage, "unrelated", "Finance", summary="Actuarial approved")
        first = apply_recategory(storage)
        assert not first["success"] and first["failed_items"] == 1
        assert len(calls) == 1 and "Actuarial approved" in calls[0]
        assert storage.taxonomy_needs_recategory()
        assert storage.get_applied_taxonomy_categories() == ["Finance"]
        storage.upsert_catalog_item(
            {
                "url": PAGE,
                "sha256": newer["sha256"],
                "category": "Other",
                "summary": "Actuarial new edition summary",
                "keywords": [],
            }
        )
        with pytest.raises(rh.RightsPending):
            catalog_llm.confirm_category_for_summary(
                storage=storage,
                file_url=PAGE,
                summary="Actuarial legacy edition summary",
                source_sha256=newer["sha256"],
                candidate_category="Insurance",
                category_terms=["Actuarial"],
            )
        second = apply_recategory(storage)
        assert second["success"] and second["added_counts"] == {"Insurance": 1}
        assert not storage.taxonomy_needs_recategory()
        assert not apply_recategory(storage)["added_categories"]
        assert len(calls) == 2 and "Actuarial new edition" in calls[1]


@pytest.mark.parametrize("kind", ["html", "attachment"])
def test_archived_recovery_uses_the_registered_component(ledger, tmp_path, monkeypatch, kind):
    from ai_actuarial import local_collection_runtime as runtime
    from tests.test_local_collection_runtime import _FixtureCrawler

    if kind == "html":
        url, raw, action = PAGE, HTML, "read_page"
    else:
        url, raw, action = PDF, pdf("Full approved text"), "fetch_file"
    item = captured(ledger, entry(url, access=[action, "save"]), raw)
    version = {
        "url": url,
        "raw_sha256": item["sha256"],
        "source_site": "iaa",
        "content_version_id": 99,
    }
    state = {"pending_source_recovery": {"99": version}}
    crawler = _FixtureCrawler(HTML, [raw])
    monkeypatch.setattr(runtime, "_new_crawler", lambda root: crawler)
    monkeypatch.setattr(
        runtime, "_refresh_pending_target_item", lambda version, hub: (version, None)
    )
    restored = []
    monkeypatch.setattr(runtime, "_restore_hub_blob", lambda item, data, hub: restored.append(data))
    monkeypatch.setattr(runtime, "_state_path_for_data", lambda _: tmp_path / "state.json")

    def recover():
        return runtime._recover_one_source(state, tmp_path, ledger.database_url, ledger=ledger)

    ledger.register(entry(url, access=["save"]))
    assert not recover() and not crawler.site_attempts
    ledger.register(entry(url, access=[action, "save"]))
    assert recover()["raw_sha256"] == item["sha256"]
    assert restored == [raw] and not state["pending_source_recovery"]
    assert crawler.requests == ([PAGE] if kind == "html" else [])


def test_backlog_applies_article_page_read_scope(ledger, tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    original = captured(ledger, entry(access=["read_page", "save"]))
    assert ledger.acquire(PAGE, "read_page", "save")
    artifact = tmp_path / "article.html"
    artifact.write_bytes(HTML)
    item = {
        "content_version_id": 99,
        "raw_sha256": original["sha256"],
        "url": PAGE,
        "artifact_path": str(artifact),
        "blob_availability": "present",
        "title": "Article",
        "markdown_sha256": "a" * 64,
    }
    state = {"pending_target_reconciliation": {"99": item}, "target_acks": {}}
    monkeypatch.setattr(runtime, "_refresh_pending_target_item", lambda row, db: (row, None))
    monkeypatch.setattr(runtime, "content_hub_list_ai_versions", lambda **kw: {"versions": []})
    monkeypatch.setattr(runtime, "content_hub_ai_url_versions", lambda *a, **kw: {PAGE: [99]})
    monkeypatch.setattr(runtime, "_publish_catalog_followups", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "_state_path_for_data", lambda _: tmp_path / "state.json")
    calls = []

    def target(config, destination, items, pending_ready, **kw):
        calls.append(destination)
        return {"target": destination, "ready_status": "succeeded"}

    monkeypatch.setattr(runtime, "_stream_target", target)
    config = {"_rights_hub": ledger, "data_root": str(tmp_path)}
    result = runtime.reconcile_backlog(config, state, ledger.database_url)
    assert result["processed"] == 1
    assert calls == ["china", "overseas"]


@pytest.mark.parametrize("mode", ["match", "absent", "blocked", "wrong", "missing"])
def test_backlog_reads_target_when_article_write_ack_is_lost(ledger, tmp_path, monkeypatch, mode):
    from ai_actuarial import local_collection_runtime as runtime

    approved = entry()
    approved["channels"] += [
        {
            "target": "china",
            "actions": actions,
            "language": lang,
            "audience": audience,
            "basis_ref": "probe",
        }
        for lang in ("zh", "en")
        for audience, actions in (
            ("internal", ["send_file", "send_text", "save"]),
            ("public", ["publish_summary", "title", "source_link"]),
        )
    ]
    original = captured(ledger, approved)
    if mode == "blocked":
        ledger.stop(PAGE, "withdrawal", "late stop")
    artifact = tmp_path / "article.html"
    artifact.write_bytes(HTML)
    item = {
        "content_version_id": 99,
        "raw_sha256": original["sha256"],
        "url": PAGE,
        "artifact_path": str(artifact),
        "blob_availability": "present",
        "title": "Article",
        "markdown_sha256": "a" * 64,
    }
    china = runtime._target_ack_key("china", item)
    overseas = runtime._target_ack_key("overseas", item)
    state = {
        "pending_target_reconciliation": {"99": item},
        "target_acks": {
            china: {
                "status": "pending",
                "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
            },
            overseas: {
                "status": "acknowledged",
                "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
            },
        },
    }
    runtime._target_receipts(
        state,
        "china",
        [item],
        {
            "_rights_submitted": [china],
            "_transport": "unknown",
            "error": "lost acknowledgement",
        },
        [],
    )
    assert state["target_acks"][china]["ack_unknown"]
    monkeypatch.setattr(runtime, "_refresh_pending_target_item", lambda row, db: (row, None))
    monkeypatch.setattr(runtime, "content_hub_list_ai_versions", lambda **kw: {"versions": []})
    monkeypatch.setattr(runtime, "content_hub_ai_url_versions", lambda *a, **kw: {PAGE: [99]})
    monkeypatch.setattr(runtime, "_publish_catalog_followups", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "_state_path_for_data", lambda _: tmp_path / "state.json")

    calls = []
    monkeypatch.setattr(
        runtime,
        "_sync_rights",
        lambda config, ledger, only_target: {
            only_target: {"authority_current": True, "rights_revision": ledger.revision()}
        },
    )

    def target(config, destination, payload):
        assert destination == "china"
        result = {"target": destination, "schema_version": 1, "ready_status": "succeeded"}
        if payload.get("operation") == "read_article_delivery":
            calls.append("probe")
            assert (
                not payload.get("items")
                and "markdown" not in payload["versions"][0]
                and "raw_bytes_b64" not in payload["versions"][0]
            )
            identity = payload["versions"][0]
            if mode in ("absent", "blocked"):
                return {**result, "absent": [identity]}
            if mode == "missing":
                return result
            return {
                **result,
                "acknowledgements": [
                    {
                        **identity,
                        "url": PDF if mode == "wrong" else PAGE,
                        "status": "already_current",
                        "ready_status": "succeeded",
                    }
                ],
            }
        calls.append("send")
        assert mode == "absent" and payload["items"][0]["url"] == PAGE
        return {
            **result,
            "acknowledgements": [
                {
                    "url": PAGE,
                    "content_version_id": 99,
                    "raw_sha256": original["sha256"],
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                    "status": "written",
                }
            ],
        }

    monkeypatch.setattr(runtime, "_invoke_target_worker", target)
    for _ in range(2):
        result = runtime.reconcile_backlog(
            {"_rights_hub": ledger, "data_root": str(tmp_path)}, state, ledger.database_url
        )
    assert (
        calls
        == {
            "match": ["probe"],
            "absent": ["probe", "send"],
            "blocked": ["probe"],
            "wrong": ["probe", "probe"],
            "missing": ["probe", "probe"],
        }[mode]
    )
    assert result["pending_target_reconciliation"] == int(mode not in ("match", "absent"))
    assert (state["target_acks"][china]["status"] == "acknowledged") == (
        mode in ("match", "absent")
    )


def test_native_delivery_probe_is_read_only_and_recomputes_saved_metadata(
    ledger, tmp_path, monkeypatch
):
    import json

    from ai_actuarial import capacity, rights_site
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial.rag.config import RAGConfig
    from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_local_collection_target_worker import _item

    earlier, raw = pdf("Earlier body"), pdf("Synthetic body only")
    approved = entry(PDF)
    approved["channels"] += [
        dict(
            target="overseas", actions=actions, language=lang, audience=audience, basis_ref="probe"
        )
        for lang in ("zh", "en")
        for audience, actions in (
            ("internal", ["send_file", "send_text", "save"]),
            ("public", ["publish_summary", "title", "source_link"]),
        )
    ]
    captured(ledger, approved, earlier)
    ledger.inspect(PDF, raw)
    data = tmp_path / "data"
    db = postgres_url_for_path(tmp_path / "probe.db")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kw: None)
    rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "overseas",
            "events": rh.projection_page(
                0, database_url=ledger.database_url, schema=ledger.schema, target="overseas"
            ),
        },
        storage_factory=lambda: Storage(db, data_root=data),
    )
    categories = ["AI", "Pricing", "Other"]
    old = worker._normalize_item(
        _item(PDF, earlier, "Earlier markdown", version=16), "overseas", categories
    )
    item = worker._normalize_item(
        _item(PDF, raw, "Synthetic local markdown"), "overseas", categories
    )
    identity = {
        k: item[k]
        for k in (
            "url",
            "content_version_id",
            "raw_sha256",
            "markdown_sha256",
            "metadata_fingerprint",
        )
    }

    def probe(target="overseas", candidate=identity):
        return worker.read_article_delivery(
            {"schema_version": 1, "target": target, "versions": [candidate]},
            storage_factory=lambda: Storage.open_read_only(db, data_root=data),
        )

    with closing(Storage(db, data_root=data)) as storage:
        manager = KnowledgeBaseManager(storage, config=RAGConfig(data_dir=str(tmp_path / "rag")))
        manager.create_kb(
            kb_id="ai",
            name="AI",
            kb_mode="manual",
            embedding_provider="openai",
            embedding_model="text-embedding-3-large",
            embedding_dimension=3072,
            embedding_identity_key="test-ai",
        )
        assert probe()["absent"] == [identity]
        worker._write_item(storage, manager, old, data, ["ai"])
        assert probe()["absent"] == [identity]
        assert not probe("china")["absent"]
        assert not probe(candidate={**identity, "content_version_id": 15})["absent"]
        assert not probe(candidate={**identity, "raw_sha256": old["raw_sha256"]})["absent"]
        storage._conn.execute("UPDATE files SET deleted_at='2026-01-01' WHERE url=?", (PDF,))
        assert not probe()["absent"]
        storage._conn.execute("UPDATE files SET deleted_at=NULL WHERE url=?", (PDF,))
        storage._conn.execute(
            "UPDATE report_material_versions SET version_id=19 WHERE url=?", (PDF,)
        )
        assert not probe()["absent"]
        storage._conn.execute(
            "UPDATE report_material_versions SET version_id=16 WHERE url=?", (PDF,)
        )
        storage._conn.execute(
            "INSERT INTO report_material_binding_evidence(url,sha256,version_id) VALUES(?,?,?)",
            (PDF, item["raw_sha256"], item["content_version_id"]),
        )
        assert probe()["absent"] == [identity]
        for status in ("bound", "conflict"):
            storage._conn.execute(
                "UPDATE report_material_binding_evidence SET status=? WHERE url=?", (status, PDF)
            )
            assert not probe()["absent"]
        storage._conn.execute(
            "UPDATE report_material_binding_evidence SET status='pending' WHERE url=?", (PDF,)
        )
        storage._conn.execute(
            "INSERT INTO report_material_versions(url,sha256,version_id) VALUES(?,?,?)",
            (PDF, item["raw_sha256"], item["content_version_id"]),
        )
        assert not probe()["absent"]
        worker._write_item(storage, manager, item, data, ["ai"])
        result = probe()
        assert not result["absent"] and "Synthetic" not in json.dumps(result)
        (ack,) = result["acknowledgements"]
        assert (
            ack["status"] == "already_current"
            and ack["metadata_fingerprint"] == identity["metadata_fingerprint"]
        )
        assert ack["ready_status"] != "succeeded"
        assert probe("china")["acknowledgements"] == []
        metadata = storage.get_file_with_catalog(PDF)["bilingual_metadata"]
        original_metadata = json.dumps(metadata)
        metadata["en"]["summary"] = "Revised locally"
        storage._conn.execute(
            "UPDATE catalog_items SET bilingual_metadata_json=? WHERE file_url=?",
            (json.dumps(metadata), PDF),
        )
        mismatched = probe()
        assert not mismatched["acknowledgements"] and not mismatched["absent"]
        storage._conn.execute(
            "UPDATE catalog_items SET bilingual_metadata_json=? WHERE file_url=?",
            (original_metadata, PDF),
        )
        assert probe()["acknowledgements"]
        ledger.stop(
            PDF, "explicit_deny", "stop English", {"language": "en", "action": "publish_summary"}
        )
        assert not probe()["acknowledgements"]
        rights_site.apply_projection(
            {
                "schema_version": 1,
                "target": "overseas",
                "events": rh.projection_page(
                    0, database_url=ledger.database_url, schema=ledger.schema, target="overseas"
                ),
            },
            storage_factory=lambda: Storage(db, data_root=data),
        )
        blocked = probe()
        assert not blocked["acknowledgements"] and not blocked["absent"]


def _native_crawler(tmp_path, monkeypatch, ledger, responses):
    from contextlib import contextmanager

    from ai_actuarial import crawler, rights_site
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = postgres_url_for_path(tmp_path / "native")
    monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
    monkeypatch.setattr(crawler, "resolve_safe_http_url", lambda url: None)
    rights_site.apply_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": rh.projection_page(
                0, target="china", database_url=ledger.database_url, schema=ledger.schema
            ),
        },
        storage_factory=lambda: Storage(db, data_root=tmp_path),
    )
    worker = crawler.Crawler(Storage(db, data_root=tmp_path), str(tmp_path / "downloads"), "test")
    calls = []

    @contextmanager
    def network(url, *args, **kwargs):
        calls.append(url)
        raw = responses[url]
        with BytesIO(raw if isinstance(raw, bytes) else b"") as response:
            response.geturl = lambda: url
            response.status = 302 if isinstance(raw, str) else 200
            response.headers = (
                {"Location": raw}
                if isinstance(raw, str)
                else {"Content-Type": "application/pdf" if raw.startswith(b"%PDF") else "text/html"}
            )
            yield response

    monkeypatch.setattr(worker, "_open_pinned_http", network)
    monkeypatch.setattr(worker, "_load_sitemap", lambda *a, **k: [])
    return worker, calls


def test_known_attachment_first_hop_redirect_and_url_collector(ledger, tmp_path, monkeypatch):
    from ai_actuarial.collectors.base import CollectionConfig
    from ai_actuarial.collectors.url import URLCollector
    from ai_actuarial.crawler import SiteConfig

    other = "https://actuaries.org/docs/other.pdf"
    alias = "https://actuaries.org/document/42"
    for url in (PDF, alias):
        ledger.register(entry(url))
        ledger.stop(url, "explicit_deny", "restricted", {"action": "fetch_file"})
    ledger.register(entry(PAGE, access=["read_page"]))
    ledger.register(entry(other, access=["fetch_file", "save"]))
    raw = pdf("Approved")
    worker, calls = _native_crawler(
        tmp_path, monkeypatch, ledger, {PAGE: PDF, PDF: raw, alias: raw, other: raw}
    )
    with closing(worker.storage):
        cfg = SiteConfig(name="Synthetic", url=PDF, file_exts=[".pdf"])
        for url in (PDF, alias, PAGE):
            report = worker.scan_page_for_files_with_outcome(url, cfg, cfg.name)
            assert not report.items and report.outcome["subreason"] == "rights_review"
        assert calls == [PAGE]
        assert not worker.crawl_site(cfg)
        assert "rights_review" in worker.get_last_crawl_diagnostic()["error_text"]
        result = URLCollector(worker.storage, worker).collect(
            CollectionConfig("Synthetic", "url", metadata={"urls": [PDF, other]})
        )
        assert result.items_downloaded == 1 and "rights_review" in result.errors[0]
        assert calls == [PAGE, other, other]
        assert worker.storage.get_file_by_url(other)["sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("scheduled", [False, True])
def test_native_page_authorized_bytes_and_independent_links(
    ledger, tmp_path, monkeypatch, scheduled
):
    from ai_actuarial import crawler

    permitted = "https://actuaries.org/approved/"
    blocked = "https://actuaries.org/restricted/"
    raw = HTML.replace(b"Complete article body.", b"Actuarial research on insurance risk. " * 20)
    linked = raw.replace(b"</body>", f'<a href="{PDF}">Research</a></body>'.encode())
    for url, original in ((PAGE, linked), (permitted, raw), (blocked, raw)):
        config = entry(url, component="article-page")
        config["channels"].append(
            {
                "target": "china",
                "language": "zh",
                "audience": "internal",
                "actions": ["convert", "title"],
                "basis_ref": "local approval",
            }
        )
        captured(ledger, config, original)
    ledger.stop(PAGE, "explicit_deny", "no save", {"action": "save"})
    ledger.stop(blocked, "explicit_deny", "no transform", {"action": "convert"})
    captured(ledger, entry(PDF, access=["fetch_file", "save"]), pdf("Independent file"))
    worker, calls = _native_crawler(
        tmp_path,
        monkeypatch,
        ledger,
        {PAGE: linked, PDF: pdf("Independent file"), permitted: raw, blocked: raw},
    )
    extracts = []
    metadata = []
    extract = worker._extract_text_from_html

    def convert(html, url):
        extracts.append(url)
        return extract(html, url)

    monkeypatch.setattr(worker, "_extract_text_from_html", convert)
    monkeypatch.setattr(crawler, "extract_metadata", lambda html, url: (metadata.append(url), None))

    def run(url):
        cfg = crawler.SiteConfig(name="Synthetic", url=url, collect_page_content=True, max_pages=1)
        if scheduled:
            items = worker.crawl_site(cfg)
            return items, worker.get_last_crawl_diagnostic()["error_text"]
        report = worker.scan_page_for_files_with_outcome(url, cfg, cfg.name)
        return report.items, report.outcome["reason"]

    with closing(worker.storage):
        items, reason = run(PAGE)
        assert [row["url"] for row in items] == [PDF] and "rights_review" in reason
        items, reason = run(blocked)
        assert not items and "rights_review" in reason
        assert not metadata and not extracts
        assert not worker.storage.get_file_by_url(PAGE) and not worker.storage.get_file_by_url(
            blocked
        )
        assert not list(tmp_path.rglob("*.md"))
        items, _ = run(permitted)
        assert [row["url"] for row in items] == [permitted]
        assert not run(permitted)[0]
        assert extracts == [permitted]
        assert calls == [PAGE, PDF, blocked, permitted, permitted]
        (saved,) = list(tmp_path.rglob("*.md"))
        assert "Actuarial research" in saved.read_text(encoding="utf-8")
        assert worker.storage.get_file_by_url(permitted)["sha256"] == items[0]["sha256"]


def test_native_page_rechecks_save_after_extraction(ledger, tmp_path, monkeypatch):
    from ai_actuarial.crawler import SiteConfig

    config = entry()
    config["channels"].append(
        {
            "target": "china",
            "language": "zh",
            "audience": "internal",
            "actions": ["convert", "title"],
            "basis_ref": "local approval",
        }
    )
    captured(ledger, config)
    worker, calls = _native_crawler(tmp_path, monkeypatch, ledger, {PAGE: HTML})

    def extract(html, url):
        ledger.stop(PAGE, "withdrawal", "late restriction", {"action": "save"})
        return "Synthetic body. " * 30

    monkeypatch.setattr(worker, "_extract_text_from_html", extract)
    with closing(worker.storage):
        report = worker.scan_page_for_files_with_outcome(
            PAGE, SiteConfig(name="Synthetic", url=PAGE, collect_page_content=True), "Synthetic"
        )
        assert calls == [PAGE]
        assert not report.items and report.outcome["subreason"] == "rights_review"
        assert not worker.storage.get_file_by_url(PAGE) and not list(tmp_path.rglob("*.md"))


def test_native_redirect_keeps_attachment_identity_and_budget(ledger, tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.crawler import SiteConfig

    unknown = "https://actuaries.org/docs/unregistered.pdf"
    blocked = "https://actuaries.org/download/123"
    ledger.register(entry(PDF, access=["read_page", "fetch_file", "save"]))
    ledger.register(entry(blocked))
    ledger.stop(blocked, "explicit_deny", "blocked", {"action": "fetch_file"})
    worker, calls = _native_crawler(
        tmp_path, monkeypatch, ledger, {PDF: unknown, unknown: pdf("Redirect target")}
    )
    with closing(worker.storage):
        report = worker.scan_page_for_files_with_outcome(
            PDF, SiteConfig(name="Synthetic", url=PDF), "Synthetic"
        )
        assert calls == [PDF] and report.outcome["subreason"] == "rights_review"
    crawler = runtime._new_crawler(tmp_path)
    crawler.rights_hub = ledger
    crawler.catalog_request_kind = "article"
    with pytest.raises(rh.RightsPending):
        crawler._check_catalog_url(blocked, timeout=10, delay_seconds=0)
    assert crawler.site_attempts == 0
