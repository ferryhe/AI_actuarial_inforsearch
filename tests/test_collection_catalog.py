import datetime as dt

import pytest

from ai_actuarial import collection_catalog as catalog

ENTRY = "https://publisher.example/reports/"
PARENT_2 = ENTRY + "?page=2"


def body(*links, tail=""):
    anchors = "".join(f'<a href="{url}">{label}</a>' for url, label in links)
    return f"<main>{anchors}{tail}</main>".encode()


def parse(raw, parent=ENTRY):
    rule = catalog.Scope(ENTRY, r"^/reports/[^?]+")
    return catalog.parse_catalog_page(rule, parent, raw, {}, lambda url: url)


def entries(raw, parent=ENTRY):
    return parse(raw, parent)[0]


def test_inventory_ab_reordering_label_and_second_parent_do_not_recount_material():
    html_a = body(("/reports/old/", "Old report"), ("/reports/y.pdf", "Report Y"))
    first = entries(html_a)
    assert catalog.compare_entries(None, first) == []
    reordered = entries(body(("/reports/y.pdf", " Report   Y "), ("/reports/old/", "Old report")))
    assert catalog.compare_entries(first, reordered) == []
    assert catalog.compare_entries(first, first) == []

    html_b = body(
        ("/reports/old/", "Old report"),
        ("/reports/old/", "Old report – New Chinese Translation"),
        ("/reports/y.pdf", "Report Y"),
        ("/reports/new/", "New Report"),
        ("/reports/download.pdf", "New direct PDF"),
    )
    second = entries(html_b) + entries(body(("/reports/old/", "Old report")), PARENT_2)
    changes = catalog.compare_entries(first, second)
    assert [change["change"] for change in changes].count("new_url") == 2
    assert [change["change"] for change in changes].count("new_label") == 1
    assert [change["change"] for change in changes].count("new_parent") == 1
    assert [row["candidate_state"] for row in changes if row["change"] == "new_label"] == [
        "version_review"
    ]
    assert catalog.compare_entries(second, second) == []


def test_pagination_move_is_zero_and_extra_parent_still_has_evidence():
    first = entries(body(("/reports/x.pdf", "Report X")), ENTRY)
    second = entries(body(("/reports/y.pdf", "Report Y")), PARENT_2)
    original = first + second
    moved = [
        {**first[0], "parent_url": PARENT_2},
        {**second[0], "parent_url": ENTRY},
    ]
    assert catalog.compare_entries(original, moved) == []
    assert [row["change"] for row in catalog.compare_entries(original, original + moved)] == [
        "new_parent",
        "new_parent",
    ]
    independent = "https://publisher.example/publications/"
    (change,) = catalog.compare_entries(original, [*moved, {**first[0], "parent_url": independent}])
    assert (change["change"], change["parent_url"]) == ("new_parent", independent)


def test_inventory_pagination_cannot_confuse_report_links_and_empty_placeholder():
    rows, next_pages = parse(
        body(("/reports/old/", "Old report"), tail='<a rel="next" href="?page=2">Next</a>')
    )
    assert [row["url"] for row in rows] == ["https://publisher.example/reports/old/"]
    assert next_pages == [PARENT_2]
    assert not entries(b"<main><h1>Demo</h1><p>Under construction</p></main>")


def test_snapshot_advance_and_queue_are_replay_safe_and_scope_bound():
    inventory = {}
    day = dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc).isoformat()
    scope = catalog.Scope(ENTRY, r"^/reports/[^?]+")
    a = entries(body(("/reports/old/", "Old report")))
    b = a + entries(body(("/reports/new.pdf", "New Report")))
    first = catalog.finish_scope(inventory, scope, "R1", day, a, [])
    assert first["changes"] == []
    assert len(inventory["candidates"]) == 1
    second = catalog.finish_scope(inventory, scope, "R2", day, b, [])
    assert [row["change"] for row in second["changes"]] == ["new_url"]
    assert len(inventory["candidates"]) == 2
    assert catalog.finish_scope(inventory, scope, "R2", day, b, []) == second
    pending = catalog.catalog_candidates(inventory)
    assert [row["discovery_metadata"]["catalog_lane"] for row in pending] == [
        "changed",
        "history",
    ]
    changed = catalog.Scope(ENTRY, r"^/reports/new")
    assert catalog.finish_scope(inventory, changed, "R3", day, b[1:], [])["changes"] == []
    assert inventory["scopes"][catalog.scope_key(scope)]["baseline"] == "R2"
    assert len(inventory["candidates"]) == 2


def test_catalog_resume_keeps_complete_baseline_and_preserves_partial_original(
    tmp_path, monkeypatch
):
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.Site("probe", "collect", (ENTRY,), ("publisher.example",), 0)
    scope = catalog.Scope(ENTRY, r"^/reports/[^?]+")
    monkeypatch.setitem(runtime.SITES, site.site_id, site)
    monkeypatch.setitem(runtime.SITE_SKILLS, "probe", ("en", (scope,)))
    state_root = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_root)
    html_a = body(("/reports/old/", "Original"))
    html_b = body(("/reports/old/", "Original"), tail='<a rel="next" href="?page=2">Next</a>')
    second = body(("/reports/new.pdf", "New direct PDF"))

    class FixtureCrawler:
        def __init__(self, responses):
            self.responses = responses
            self.paths = []

        def _request(self, url, **_kwargs):
            self.paths.append(url)
            result = self.responses[url]
            if isinstance(result, Exception):
                raise result
            return result, {"content-type": "text/html"}, url

    initial = runtime._load_state(state_root)
    inventory, a = runtime._observe_catalog_scopes(
        site, "2026-12-02", initial, FixtureCrawler({ENTRY: html_a}), tmp_path
    )
    original = inventory["scopes"][catalog.scope_key(scope)]["baseline"]
    failed = FixtureCrawler(
        {ENTRY: html_b, PARENT_2: runtime.RequestBudgetExceeded("fixture pause")}
    )
    _, interrupted = runtime._observe_catalog_scopes(site, "2026-12-03", initial, failed, tmp_path)
    assert interrupted["status"] == "pending"
    assert interrupted["scopes"][0]["resume_url"] == PARENT_2
    assert inventory["scopes"][catalog.scope_key(scope)]["baseline"] == original
    assert interrupted["changes"] == []
    restored_head = body(
        ("/reports/old/", "Original"),
        ("/reports/head.pdf", "New front-page report"),
        tail='<a rel="next" href="?page=2">Next</a>',
    )
    resumed = FixtureCrawler({ENTRY: restored_head, PARENT_2: second})
    inventory, b = runtime._observe_catalog_scopes(
        site, "2026-12-04", runtime._load_state(state_root), resumed, tmp_path
    )
    assert resumed.paths == [ENTRY, PARENT_2]
    assert b["scopes"][0]["revalidated_resume_url"] == PARENT_2
    assert b["scopes"][0]["previous_snapshot_id"] == a["run_id"]
    assert b["scopes"][0]["observation_run_id"] == interrupted["run_id"]
    assert [(change["change"], change["url"]) for change in b["changes"]] == [
        ("new_url", "https://publisher.example/reports/head.pdf"),
        ("new_url", "https://publisher.example/reports/new.pdf"),
    ]
    assert len(inventory["candidates"]) == 3
    assert all(row["parent_sha256"] for row in b["changes"])

    third = FixtureCrawler({ENTRY: restored_head, PARENT_2: second})
    _, repeated = runtime._observe_catalog_scopes(
        site, "2026-12-05", runtime._load_state(state_root), third, tmp_path
    )
    assert repeated["changes"] == []
    offline = runtime._replay_catalog(
        site.site_id, runtime._load_state(state_root), repeated["run_id"]
    )
    assert offline["http_requests"] == 0
    assert offline["scopes"][0]["status"] == "verified"


@pytest.fixture
def archive_directory(monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["italy"]
    scope = catalog.Scope(
        "https://ordineattuari.it/", r"\.(?:pdf|docx?)$|^/pubblicazioni/[^/]", "//body"
    )
    monkeypatch.setitem(runtime.SITE_SKILLS, site.site_id, ("it", (scope,)))
    return site


def test_placeholder_and_restored_directory_leave_distinct_receipts(
    tmp_path, monkeypatch, archive_directory
):
    from ai_actuarial import local_collection_runtime as runtime

    site = archive_directory
    url = runtime.SITE_SKILLS[site.site_id][1][0].url
    contents = iter(
        [
            b"<body><p>This is a free demo result from the Wayback Machine Downloader.</p></body>",
            body(("/pubblicazioni/annali/", "Annali dell'Istituto")),
            body(
                ("/pubblicazioni/annali/", "Annali dell'Istituto"), ("/giornale-1.pdf", "Nuovo PDF")
            ),
            body(
                ("/pubblicazioni/annali/", "Annali dell'Istituto"), ("/giornale-1.pdf", "Nuovo PDF")
            ),
        ]
    )
    monkeypatch.setattr(
        runtime._BudgetCrawler,
        "_request",
        lambda *args, **kwargs: (
            next(contents),
            {"content-type": "text/html"},
            url,
        ),
    )
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    config = {"data_root": str(tmp_path), "state_root": str(tmp_path)}
    receipts = []
    for day in range(2, 6):
        state = runtime._load_state(tmp_path / "state.json")
        receipts.append(
            runtime._run_site(
                site.site_id, f"2026-12-0{day}", config, state, None, observe_only=True
            )
        )
    first, restored, changed, replay = (r["catalog_runs"][0] for r in receipts)
    assert not first["changes"] and first["status"] == "pending"
    assert first["scopes"][0]["resume_url"] == url
    assert not restored["changes"] and restored["status"] == "complete"
    assert replay["changes"] == []
    assert [row["kind"] for row in changed["changes"]] == ["file"]
    assert len({r["catalog_runs"][0]["run_id"] for r in receipts}) == 4
    archive = runtime._load_state(tmp_path / "state.json")["sites"][site.site_id]["catalog"]
    assert len(archive["candidates"]) == 2
    report = runtime._load_flow_module().make_report(
        dt.date(2026, 12, 5), runtime._load_receipts(tmp_path / "receipts")
    )
    assert not report["catalog_week"]["new_material_ids"]
    assert len(report["catalog_week"]["rounds"]) == 4
    assert (
        next(row for row in report["site_statuses"] if row["site_id"] == site.site_id)["state"]
        == "partial"
    )


def test_budget_counts_robots_redirect_failure_and_blocks_send_before_exhaustion(
    tmp_path, monkeypatch
):
    import ipaddress
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import urlsplit

    import pytest

    from ai_actuarial import crawler as base
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.security.url_safety import SafeUrlResolution

    seen = []
    responses = {
        "/robots.txt": (200, None, b"User-agent: *\nDisallow: /forbidden\n"),
        "/dir/": (302, "/moved/", b""),
        "/moved/": (503, None, b""),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen.append(self.path)
            status, target, raw = responses[self.path]
            self.send_response(status)
            if target:
                self.send_header("Location", target)
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    origin = f"http://publisher.example:{port}"

    def resolver(url):
        return SafeUrlResolution(url, urlsplit(url).hostname, (ipaddress.ip_address("127.0.0.1"),))

    monkeypatch.setattr(base, "resolve_safe_http_url", resolver)
    monkeypatch.setattr(base, "_CURL_CFFI_AVAILABLE", False)
    crawler = runtime._new_crawler(tmp_path)
    crawler.begin_site(3)
    crawler.catalog_site = runtime.Site(
        "probe", "collect", (origin + "/dir/",), ("publisher.example",), 0
    )
    try:
        with pytest.raises(RuntimeError, match="HTTP Error 503"):
            crawler._request(origin + "/dir/", delay_seconds=0)
        with pytest.raises(runtime.RuntimeErrorSafe, match="robots.txt disallows"):
            crawler._request(origin + "/forbidden", delay_seconds=0)
        with pytest.raises(runtime.RequestBudgetExceeded):
            crawler._request(origin + "/dir/", delay_seconds=0)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert seen == ["/robots.txt", "/dir/", "/moved/"]
    assert crawler.request_counts == {"robots": 1, "directory": 1, "redirect": 1}


def test_confirmed_hub_material_and_target_receipts_drive_the_catalog_week(tmp_path, monkeypatch):
    import hashlib

    from ai_actuarial import content_hub as hub
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub, report_materials
    from tests.test_report_materials import (
        PAGE,
        PDF,
        TITLE,
        _database,
        _ingest,
        _page,
        _pdf,
        _schema,
    )

    db = _database(tmp_path, "catalog-material-test")
    schema = _schema(db)
    hub.apply_content_hub_schema(db, schema=schema)
    root = tmp_path / "hub"
    pdf = _pdf(b"body")
    page = _page().replace(
        b"</main>", b'<p>Published <time datetime="2026-11-09">November 9, 2026</time></p></main>'
    )
    body_result = _ingest(db, root, PDF, pdf, markdown="## Body")
    page_result = _ingest(db, root, PAGE, page, markdown="## Introduction")
    links = report_materials.observe_report_page(
        root,
        {"url": PAGE, "sha256": page_result["raw_sha256"]},
        {PDF: {"url": PDF, "sha256": body_result["raw_sha256"], "status": "fetched"}},
        database_url=db,
        schema=schema,
        live=True,
    )
    assert any(row["status"] == "confirmed" for row in links["links"])
    version_body, version_page = map(
        str, (body_result["content_version_id"], page_result["content_version_id"])
    )
    monkeypatch.setattr(
        runtime,
        "catalog_material_members",
        lambda ids, db_url: (report_materials.catalog_material_members(ids, db_url, schema=schema)),
    )
    read_original_dates = publication_date_hub.catalog_original_publications
    monkeypatch.setattr(
        publication_date_hub,
        "catalog_original_publications",
        lambda ids, db_url: (read_original_dates(ids, db_url, schema=schema)),
    )
    records = {}
    for url, raw, result in [(PAGE, page, page_result), (PDF, pdf, body_result)]:
        version = result["content_version_id"]
        full = hub.content_hub_read_version(url, result["raw_sha256"], db, schema=schema)
        assert full and full["markdown"].startswith("## ")
        key = runtime._file_key(url, result["raw_sha256"])
        records[key] = {
            "url": url,
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "content_version_id": version,
            "hub_version": full,
            "title": TITLE,
            "detected_kind": "html" if url == PAGE else "pdf",
        }
    page_key = runtime._file_key(PAGE, page_result["raw_sha256"])
    inventory = {"candidates": {PAGE: {"article_key": page_key, "lane": "changed"}}}
    for site, parent in (
        ("soa", "https://www.soa.org/research/"),
        ("alternate", "https://www.naa.org/proceedings/"),
    ):
        runtime._remember_catalog_version_source(
            records[page_key],
            {"parent_url": parent, "version_hint": page_result["raw_sha256"]},
            site,
        )
    target_dates = {"china": "2026-12-03T06:00:00-05:00", "overseas": "2026-12-04T06:00:00-05:00"}
    state = {
        "articles": records,
        "target_acks": {
            runtime._target_ack_key(target, item): {
                "status": "acknowledged",
                "ready_pending": False,
                "ack": {"first_seen": first_seen},
            }
            for target, first_seen in target_dates.items()
            for item in records.values()
        },
    }
    processing = {
        "database": {"new_version_ids": [version_page], "duplicate_version_ids": [version_body]}
    }
    events = runtime._catalog_material_events(
        state,
        inventory,
        {"downloads": list(records.values())},
        processing,
        {"targets": target_dates},
        db,
        preview=False,
    )
    assert len({row["material_id"] for row in events}) == 1
    assert {row["event"] for row in events} == {"supplement", "reused"}
    supplement = next(row for row in events if row["event"] == "supplement")
    assert [row["source_site"] for row in supplement["sources"]] == ["soa", "alternate"]
    assert set(supplement["targets"]) == set(target_dates)
    assert {
        target: ack["original_first_seen"] for target, ack in supplement["targets"].items()
    } == target_dates
    for ack in supplement["targets"].values():
        assert ack["receipt_id"] and ack["status"] == "acknowledged"
        assert ack["material_status"] == "pending"
        assert "first_seen" not in ack and "verified_publication_date" not in ack

    plans = runtime._load_flow_module()
    run = {
        "run_id": "a" * 64,
        "status": "complete",
        "changes": [],
        "observation_only": False,
        "material_events": events,
    }
    receipt = {"catalog_runs": [run]}
    weekly = plans._catalog_week(
        dt.date(2026, 12, 5),
        {
            ("2026-12-02", "soa"): receipt,
            ("2026-12-03", "cia-ica"): receipt,
        },
    )
    assert weekly["new_material_ids"] == []
    assert weekly["supplement_versions"] == [version_page]
    assert all(not row["material_ids"] for row in weekly["targets"].values())


def test_existing_weekly_cli_uses_the_closed_utc_window(tmp_path, monkeypatch, capsys):
    import json

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_weekly_publication as relay

    root = tmp_path / "receipt-state"
    receipts = root / "receipts"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(root),
                "data_root": str(root),
                "hub_connection_file": str(root / "unused"),
                "targets": {},
            }
        ),
        encoding="utf-8",
    )
    for day, observed, prefix in [
        ("2026-12-02", "2026-12-02T09:00:00+00:00", "a"),
        # Same plan date, but observation took place just after the closed UTC period.
        ("2026-12-03", "2026-12-07T00:00:00+00:00", "b"),
    ]:
        runtime._write_receipt(
            receipts,
            day,
            "soa",
            {"catalog": runtime._receipt_stage("succeeded")},
            [],
            None,
            catalog_run={
                "run_id": prefix * 64,
                "site_id": "soa",
                "date_local": day,
                "observed_at": observed,
                "status": "complete",
                "scopes": [
                    {
                        "status": "complete",
                        "scope_id": catalog.scope_key(scope),
                        "url": scope.url,
                        "snapshot_id": prefix * 64,
                        "observation_run_id": prefix * 64,
                        "observation_owner": "soa",
                        "entry_count": 1,
                        "page_count": 1,
                    }
                    for scope in runtime.SITE_SKILLS["soa"][1]
                ],
                "changes": [],
                "history_remaining": 1,
                "observation_only": True,
                "request_count": 2,
                "request_limit": 30,
                "request_breakdown": {"directory": 2},
            },
        )
    period_start = "2026-11-30T00:00:00+00:00"
    period_end = "2026-12-07T00:00:00+00:00"
    monkeypatch.setattr(
        relay,
        "_export_source",
        lambda *_args, **_kwargs: {
            "pending_reason": "fixture source guide pending",
        },
    )
    relay.main(
        [
            "preview",
            "--config",
            str(config),
            "--period-start",
            period_start,
            "--period-end",
            period_end,
            "--json",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "pending"
    assert result["period_end"] == period_end
    assert [row["run_id"] for row in result["catalog_week"]["rounds"]] == ["a" * 64]
    assert not result["catalog_week"]["new_material_ids"]


def test_existing_daily_cli_hands_catalog_candidates_to_normal_collection(
    tmp_path, monkeypatch, capsys
):
    import json

    from ai_actuarial import local_collection_runtime as runtime
    from tests.test_source_portal_daily import _processed

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 2)
    planned = flow.make_plan(day)["baseline_sites"]
    for site_id in planned:
        host = runtime.SITES[site_id].hosts[0]
        scope = catalog.Scope(f"https://{host}/reports/", r"^/reports/[^/]")
        monkeypatch.setitem(runtime.SITE_SKILLS, site_id, ("en", (scope,)))

    def observe(self, url, **kwargs):
        self.site_attempts += 1
        self.request_counts["directory"] = 1
        return (
            body(("/reports/confirmed.pdf", "Historic report")),
            {"content-type": "text/html"},
            url,
        )

    monkeypatch.setattr(runtime._BudgetCrawler, "_request", observe)
    monkeypatch.setattr(runtime, "_connection_url", lambda *_args: "fixture-hub")
    handed_off = []

    def collect(
        site, _state, crawler, _root, _site_state, *, initial_frontier, preserve_budget, **kwargs
    ):
        assert preserve_budget and crawler.site_attempts == 1
        assert initial_frontier[0]["kind"] == "document"
        assert initial_frontier[0]["discovery_metadata"]["catalog_lane"] == "history"
        handed_off.append(site.site_id)
        return {
            "downloads": [],
            "errors": [],
            "request_count": 1,
            "request_limit": 30,
            "frontier_remaining": 1,
            "budget_exhausted": False,
        }

    monkeypatch.setattr(runtime, "_capture", collect)
    monkeypatch.setattr(runtime, "_process_articles", lambda *a, **k: _processed())
    monkeypatch.setattr(runtime, "_persist_report_observations", lambda *a, **k: 0)
    monkeypatch.setattr(runtime, "_sync_report_materials", lambda *a, **k: {})
    monkeypatch.setattr(runtime, "_sync_original_dates", lambda *a, **k: {})
    monkeypatch.setattr(runtime, "_queue_source_portal_annotation_changes", lambda *a, **k: None)
    monkeypatch.setattr(runtime, "_sync_source_portals", lambda *a, **k: {})
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(tmp_path),
                "data_root": str(tmp_path),
                "hub_connection_file": str(tmp_path / "fixture-hub"),
                "targets": {},
            }
        ),
        encoding="utf-8",
    )
    assert (
        runtime.main(
            [
                "run-daily",
                "--date",
                day.isoformat(),
                "--config",
                str(config),
                "--reconcile-limit",
                "0",
                "--json",
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert handed_off == planned
    assert output["run_count"] == 6
    assert all(run["catalog_runs"][0]["status"] == "complete" for run in output["runs"])
    assert all(run["catalog_runs"][0]["material_events"] == [] for run in output["runs"])


def test_durable_catalog_outbox_delivers_interrupted_diff_once(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["soa"]
    scope = catalog.Scope("https://www.soa.org/reports/", r"^/reports/")
    archive = tmp_path / "runtime-state.json"
    receipts = tmp_path / "receipts"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", archive)
    monkeypatch.setitem(runtime.SITE_SKILLS, site.site_id, ("en", (scope,)))

    class Reader:
        def __init__(self, content):
            self.content = content

        def _request(self, url, **_kwargs):
            return self.content, {"content-type": "text/html"}, url

    state = runtime._load_state(archive)
    a = body(("/reports/y.pdf", "Report Y"))
    b = body(("/reports/y.pdf", "Report Y"), ("/reports/x.pdf", "Report X"))
    runtime._observe_catalog_scopes(site, "2026-12-02", state, Reader(a), tmp_path)
    _, failed = runtime._observe_catalog_scopes(site, "2026-12-02", state, Reader(b), tmp_path)
    assert not list(receipts.rglob("*.json"))
    state = runtime._load_state(archive)
    inventory = state["sites"]["soa"]["catalog"]
    assert len(runtime._flush_catalog_receipts(receipts, state, inventory)) == 2
    assert not runtime._flush_catalog_receipts(receipts, runtime._load_state(archive), inventory)
    receipt = runtime._load_receipts(receipts)["2026-12-02", "soa"]
    [change_run] = [run for run in receipt["catalog_runs"] if run["changes"]]
    assert change_run["observation_only"]
    assert change_run["run_id"] == failed["run_id"]
    assert change_run["changes"][0]["url"] == "https://www.soa.org/reports/x.pdf"
    _, replay = runtime._observe_catalog_scopes(site, "2026-12-02", state, Reader(b), tmp_path)
    assert not replay["changes"]


def test_run_site_preview_keeps_official_catalog_and_capture_work(
    tmp_path, monkeypatch, capsys, archive_directory
):
    import json

    from ai_actuarial import local_collection_runtime as runtime
    from tests.test_source_portal_daily import _processed

    site = archive_directory.site_id
    scope = runtime.SITE_SKILLS[site][1][0]
    new_url = scope.url + "giornale-1.pdf"
    saved_url = scope.url + "saved-pending.pdf"
    state_root = tmp_path / "state"
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(state_root),
                "data_root": str(tmp_path / "cas"),
                "hub_connection_file": str(tmp_path / "hub"),
                "targets": {},
            }
        ),
        encoding="utf-8",
    )
    saved_path = state_root / "runtime-state.json"
    receipts = state_root / "receipts"
    listing = body(("/pubblicazioni/annali/", "Annali dell’Istituto"))
    delivered = []
    requested = []
    fail = False

    def fetch(crawler, url, **_kwargs):
        crawler._account_http(url)
        requested.append(url)
        if url == scope.url:
            if fail:
                raise RuntimeError("HTTP Error 503")
            return listing, {"content-type": "text/html"}, url
        return body(), {"content-type": "text/html"}, url

    def download(crawler, url, directory, **_kwargs):
        crawler._account_http(url)
        requested.append(url)
        raw = b"%PDF-1.4\n% capture fixture\n"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "fixture.pdf"
        path.write_bytes(raw)
        return (
            path,
            {"content-type": "application/pdf"},
            url,
            runtime.hashlib.sha256(raw).hexdigest(),
            len(raw),
        )

    def process(_site, state, *_args, preview, **_kwargs):
        if not preview:
            origin = state["active_catalog_material_run"]
            for row in state["articles"].values():
                if row["url"] == new_url and row["stage"] == "downloaded":
                    delivered.append(origin["run_id"])
                    row["stage"] = "complete"
        return _processed()

    monkeypatch.setattr(runtime._BudgetCrawler, "_request", fetch)
    monkeypatch.setattr(runtime._BudgetCrawler, "_download_file", download)
    monkeypatch.setattr(runtime, "_process_articles", process)
    monkeypatch.setattr(runtime, "_connection_url", lambda _path: "fixture-hub")
    monkeypatch.setattr(runtime, "_persist_report_observations", lambda *_args: 0)
    monkeypatch.setattr(runtime, "_sync_report_materials", lambda *_args: {})
    monkeypatch.setattr(runtime, "_sync_original_dates", lambda *_args: {})
    monkeypatch.setattr(
        runtime, "_queue_source_portal_annotation_changes", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(runtime, "_sync_source_portals", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(runtime, "_write_catalog_source_sightings", lambda *_args, **_kwargs: [])

    def run(day, *args):
        code = runtime.main(
            ["run-site", "--site", site, "--date", day, "--config", str(config), "--json", *args]
        )
        return code, json.loads(capsys.readouterr().out)

    def official():
        return saved_path.read_bytes(), {
            path.name: path.read_bytes() for path in receipts.rglob("*.json")
        }

    initial_code, initial = run("2026-12-02")
    assert initial_code == 0
    official_a = initial["catalog_runs"][0]["run_id"]
    saved = runtime._load_state(saved_path)
    catalog_state = saved["sites"][site]
    catalog_state["catalog_frontier"]["retry_queue"] = [
        {
            "url": saved_url,
            "kind": "document",
            "referrer": scope.url,
            "title": "Saved pending document",
            "attempts": 1,
            "discovery_metadata": {"catalog_lane": "history"},
        }
    ]
    runtime._atomic_json(saved_path, saved)
    formal_state = official()

    listing = body(("/pubblicazioni/annali/", "Annali dell’Istituto"), (new_url, "Nuovo PDF"))
    code, peek = run("2026-12-03", "--preview")
    (preview_run,) = peek["catalog_runs"]
    assert code == 0 and preview_run["changes"][0]["url"] == new_url
    assert preview_run["scopes"][0]["previous_snapshot_id"] == official_a
    assert official() == formal_state and not delivered
    assert saved_url in requested and new_url in requested

    code, stopped = run("2026-12-03", "--preview", "--request-limit", "1")
    assert code == 3 and stopped["stages"]["downloaded"]["request_budget"]["paused"]
    assert official() == formal_state
    fail = True
    code, stopped = run("2026-12-03", "--preview")
    assert code in {2, 3} and stopped["catalog_runs"][0]["status"] == "pending"
    assert official() == formal_state
    fail = False

    code, live = run("2026-12-03")
    assert code == 0
    report = runtime._load_flow_module().make_report(
        dt.date(2026, 12, 3), runtime._load_receipts(receipts)
    )
    (actual,) = [
        row for row in report["catalog_week"]["rounds"] if row["date_local"] == "2026-12-03"
    ]
    (production,) = live["catalog_runs"]
    assert production["run_id"] != preview_run["run_id"]
    assert production["scopes"][0]["previous_snapshot_id"] == official_a
    assert actual["run_id"] == production["run_id"] and actual["changes"] == 1
    assert delivered == [production["run_id"]]
    code, repeat = run("2026-12-03")
    assert code == 0 and not repeat["catalog_runs"][-1]["changes"]
    assert delivered == [production["run_id"]]


def test_run_daily_preview_only_reads_a_plan_with_or_without_saved_state(
    tmp_path, monkeypatch, capsys
):
    import json

    from ai_actuarial import local_collection_runtime as runtime

    def unexpected(*_args, **_kwargs):
        raise AssertionError("plan preview opened the Hub or made a source run")

    monkeypatch.setattr(runtime, "_connection_url", unexpected)
    monkeypatch.setattr(runtime, "_run_site", unexpected)
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(tmp_path),
                "data_root": str(tmp_path / "cas"),
                "hub_connection_file": str(tmp_path / "hub"),
                "targets": {},
            }
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "runtime-state.json"
    for date in ("2026-11-01", "2026-12-03"):
        before = state_path.read_bytes() if state_path.exists() else None
        code = runtime.main(
            ["run-daily", "--date", date, "--config", str(config), "--preview", "--json"]
        )
        result = json.loads(capsys.readouterr().out)
        assert code == 0 and result["preview"] and len(result["runs"]) == 6
        assert all(row["preview"] and "catalog_runs" not in row for row in result["runs"])
        assert (state_path.read_bytes() if state_path.exists() else None) == before
        assert not (tmp_path / "receipts").exists()
        if before is None:
            state_path.write_text(
                '{"schema_version":1,"sites":{},"articles":{},"target_acks":{},"backlog_cursor":2}\n',
                encoding="utf-8",
            )


def test_current_receipt_requires_verified_catalog_but_historical_result_is_readable(
    tmp_path, monkeypatch
):
    import pytest

    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    scope = catalog.Scope(ENTRY, r"^/reports/")
    monkeypatch.setitem(runtime.SITE_SKILLS, "soa", ("en", (scope,)))
    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    for target in flow.ACK_STAGES:
        stages[target] = {
            "status": "succeeded",
            "acknowledged": 0,
            "pending": 0,
            "failed": 0,
            "ready_status": "succeeded",
        }
    dates = {
        day: runtime._write_receipt(tmp_path, day, "soa", stages, [], None)
        for day in ("2026-12-01", "2026-12-02")
    }
    assert flow._effective_status(dates["2026-12-01"])[0] == "succeeded"
    assert dates["2026-12-02"]["run_status"] == "succeeded"
    assert flow._effective_status(dates["2026-12-02"])[0] == "partial"
    stale = {
        "run_id": "d" * 64,
        "site_id": "soa",
        "date_local": "2026-12-02",
        "observed_at": "2026-12-02T11:00:00+00:00",
        "status": "complete",
        "scopes": [
            {
                "scope_id": catalog.scope_key(scope),
                "url": ENTRY,
                "status": "pending",
                "resume_url": PARENT_2,
                "error": "timeout",
            }
        ],
        "changes": [],
        "history_remaining": None,
        "observation_only": False,
        "request_count": 2,
        "request_limit": 30,
        "request_breakdown": {"directory": 2},
    }
    with pytest.raises(ValueError, match="contradicts"):
        runtime._write_receipt(
            tmp_path,
            stale["date_local"],
            "soa",
            {**stages, "catalog": runtime._receipt_stage("succeeded")},
            [],
            None,
            catalog_run=stale,
        )


def test_captured_url_translation_review_survives_identical_catalog():
    scope = catalog.Scope(ENTRY, r"^/reports/[^?]+")
    a = entries(body(("/reports/y.pdf", "Report Y")))
    b = entries(
        body(("/reports/y.pdf", "Report Y"), ("/reports/y.pdf", "Report Y – Chinese Translation"))
    )
    inventory = {}
    observed = "2026-12-02T11:00:00+00:00"
    catalog.finish_scope(inventory, scope, "original", observed, a, [])
    item = inventory["candidates"]["https://publisher.example/reports/y.pdf"]
    item["state"] = "captured"
    original = catalog.finish_scope(inventory, scope, "translated", observed, b, [])
    assert [row["candidate_state"] for row in original["changes"]] == ["version_review"]
    replay = catalog.finish_scope(inventory, scope, "unchanged", observed, b, [])
    assert not replay["changes"] and not catalog.catalog_candidates(inventory)
    [review] = inventory["translation_reviews"].values()
    assert review["status"] == "pending" and review["run_id"] == "translated"
    assert item["state"] == "captured"


def test_target_material_date_and_delayed_receipt_require_native_readback(tmp_path, monkeypatch):
    import hashlib
    from contextlib import closing

    from ai_actuarial import content_hub as hub
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial import publication_date_hub, report_materials
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.publication_date_site import apply_date_projection
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover, _write_original
    from tests.test_report_materials import PAGE, PDF, TITLE, _database, _page, _schema

    db = _database(tmp_path, "catalog-native-hub")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(**opts)
    markdown = "# " + TITLE
    originals = {
        PAGE: _page(),
        PDF: _cover(TITLE, TITLE, "Published: November 30, 2026"),
    }
    records = {}
    for url, source in originals.items():
        receipt = hub.ingest_live_article(
            canonical_url=url,
            source_page_url=PAGE,
            source_site="soa",
            title=TITLE,
            raw_bytes=source,
            markdown=markdown,
            content_type="application/pdf" if url == PDF else "text/html",
            data_root=tmp_path / "hub",
            **opts,
        )
        key = runtime._file_key(url, receipt["raw_sha256"])
        records[key] = {
            "url": url,
            "raw_sha256": receipt["raw_sha256"],
            "hub_version": {
                "content_version_id": receipt["content_version_id"],
                "markdown_sha256": None,
            },
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "catalog_material_origin": {
                "new_version": str(receipt["content_version_id"]),
                "run_id": "b" * 64,
                "site_id": "soa",
                "date_local": "2026-12-02",
                "observed_at": "2026-12-02T11:00:00+00:00",
            },
        }
    page, pdf = records.values()
    lookup = report_materials.observe_report_page(
        tmp_path / "hub",
        {"url": PAGE, "sha256": page["raw_sha256"]},
        {PDF: {"url": PDF, "sha256": pdf["raw_sha256"], "status": "fetched"}},
        live=True,
        **opts,
    )
    assert lookup["links"][0]["status"] == "confirmed"

    def site_storage(site):
        path = tmp_path / site
        return Storage(postgres_url_for_path(path / "native"), data_root=path)

    def deliver(site, urls, seen, *, project=False):
        with closing(site_storage(site)) as storage:
            for url in urls:
                row = page if url == PAGE else pdf
                _write_original(
                    storage,
                    url,
                    originals[url],
                    {**row["hub_version"], "raw_sha256": row["raw_sha256"]},
                    seen,
                    title=TITLE,
                    markdown=markdown,
                )
                key = runtime._target_ack_key(site, {**row, **row["hub_version"]})
                state["target_acks"][key] = {"status": "acknowledged", "ack": {"first_seen": seen}}
        if project:
            for apply, list_page in (
                (apply_material_projection, report_materials.material_projection_page),
                (apply_date_projection, publication_date_hub.date_projection_page),
            ):
                apply(
                    {"schema_version": 1, "target": site, "events": list_page(0, **opts)},
                    storage_factory=lambda: site_storage(site),
                )

    dates = publication_date_hub.catalog_original_publications
    monkeypatch.setattr(
        publication_date_hub, "catalog_original_publications", lambda ids, _: dates(ids, **opts)
    )
    monkeypatch.setattr(
        runtime,
        "catalog_material_members",
        lambda ids, _: report_materials.catalog_material_members(ids, **opts),
    )
    monkeypatch.setattr(
        runtime,
        "_invoke_target_worker",
        lambda _cfg, target, payload: worker.read_catalog_material_receipts(
            payload, storage_factory=lambda: site_storage(target)
        ),
    )
    archive = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", archive)
    config = {
        "targets": {"china": {"host": "isolated"}, "overseas": {"host": "isolated"}},
        "state_root": str(tmp_path),
        "data_root": str(tmp_path),
    }
    state = runtime._load_state(archive)
    state["articles"] = records
    deliver("china", [PAGE], "2026-12-01T11:00:00+00:00")
    deliver("overseas", [], "2026-12-03T11:00:00+00:00")
    first = runtime._catalog_material_events(
        state,
        {},
        {"downloads": list(records.values())},
        {},
        config,
        db,
        preview=False,
    )
    assert first[0]["original_publication"]["status"] == "verified"
    assert first[0]["targets"]["china"]["material_status"] == "pending"
    assert "verified_publication_date" not in first[0]["targets"]["china"]
    assert first[1]["targets"]["china"]["status"] == "not_sent"
    state["catalog_material_pending"] = dict(zip(records, first, strict=True))
    deliver("china", [PDF], "2026-12-02T12:00:00+00:00", project=True)
    deliver("overseas", [PAGE, PDF], "2026-12-03T11:00:00+00:00", project=True)
    monkeypatch.setattr(runtime, "content_hub_list_ai_versions", lambda **_kwargs: {"versions": []})
    runtime.reconcile_backlog(config, state, db)
    flow = runtime._load_flow_module()
    receipts_root = tmp_path / "receipts"
    ledger = flow.read_catalog_followups(receipts_root)
    assert len(ledger) == 2 and not state["catalog_material_pending"]
    digest = (receipts_root / flow.CATALOG_FOLLOWUPS_FILE).read_bytes()
    runtime.reconcile_backlog(config, runtime._load_state(archive), db)
    assert (receipts_root / flow.CATALOG_FOLLOWUPS_FILE).read_bytes() == digest
    aggregate = flow._catalog_week(dt.date(2026, 12, 5), {}, followups=ledger)
    for target, seen_day in (("china", "2026-12-01"), ("overseas", "2026-12-03")):
        assert len(aggregate["targets"][target]["material_ids"]) == 1
        for event in ledger.values():
            decision = event["targets"][target]
            assert decision["material_status"] == "confirmed"
            assert decision["date_status"] == "verified"
            assert decision["verified_publication_date"] == "2026-11-30"
            assert decision["first_seen_local_date"] == seen_day

    late_pdf = next(event for event in ledger.values() if event["url"] == PDF)
    assert late_pdf["targets"]["china"]["version_first_seen"] == "2026-12-02T12:00:00+00:00"
    run = {
        **late_pdf["origin"],
        "status": "complete",
        "observation_only": False,
        "changes": [],
        "material_events": [{**late_pdf, "event": "supplement"}],
    }
    runtime._queue_source_catalog_runs(state, receipts_root, [run])
    [projected] = state["pending_source_portal_catalog_runs"].values()
    for target, material_day, original_stamp in (
        ("china", "2026-12-01", "2026-12-02T12:00:00+00:00"),
        ("overseas", "2026-12-03", "2026-12-03T11:00:00+00:00"),
    ):
        worker.apply_source_portals(
            {
                "target": target,
                "cards": runtime.source_portal_cards(),
                "updates": [],
                "catalog_runs": [projected],
            },
            storage_factory=lambda: site_storage(target),
        )
        database = postgres_url_for_path(tmp_path / target / "native")
        card = next(
            card
            for card in list_source_portals(db_path=database)["portals"]
            if card["portal_key"] == "soa-research-topics"
        )
        [saved_run] = card["catalog_runs"]
        saved_pdf = next(event for event in saved_run["originals"] if event["url"] == PDF)
        actual = saved_pdf["targets"][target]
        assert (actual["first_seen_local_date"], actual["version_first_seen"]) == (
            material_day,
            original_stamp,
        )
    report = flow.make_report(dt.date(2026, 12, 2), {}, catalog_followups=ledger)
    for language, material_label, original_label in (
        ("zh", "资料本站首见", "原件入库"),
        ("en", "Material first seen", "Original intake"),
    ):
        assert any(
            f"{material_label} 2026-12-01" in line and f"{original_label} 2026-12-02" in line
            for line in flow.render_markdown(report, language).splitlines()
        )


def test_catalog_does_not_count_raw_or_ambiguous_same_url_versions(monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub

    url = "https://www.soa.org/reports/edition.pdf"
    records = {}
    for number, raw_sha, markdown in (
        (101, "a" * 64, None),
        (102, "b" * 64, "d" * 64),
        (103, "c" * 64, "e" * 64),
    ):
        records[runtime._file_key(url, raw_sha)] = {
            "url": url,
            "raw_sha256": raw_sha,
            "hub_version": {"content_version_id": number, "markdown_sha256": markdown},
        }
    version_ids = ["101", "102", "103"]
    monkeypatch.setattr(runtime, "catalog_material_members", lambda *_args: {})
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_args: {})
    result = runtime._catalog_material_events(
        {"articles": records, "target_acks": {}},
        {},
        {"downloads": list(records.values())},
        {"database": {"new_version_ids": version_ids}},
        {"targets": {}},
        None,
        preview=False,
    )
    assert [event["event"] for event in result] == [
        "original_only",
        "identity_pending",
        "identity_pending",
    ]
    assert all(event["material_id"] is None for event in result)
    flow = runtime._load_flow_module()
    run = {
        "run_id": "a" * 64,
        "status": "complete",
        "changes": [],
        "observation_only": False,
        "material_events": result,
    }
    week = flow._catalog_week(
        dt.date(2026, 12, 2),
        {("2026-12-02", "soa"): {"catalog_runs": [run]}},
    )
    assert week["identity_pending_versions"] == version_ids
    assert not week["new_material_ids"]


def test_catalog_followup_batch_advances_after_reloading_sorted_state(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    archive = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", archive)
    config = {"data_root": str(tmp_path), "state_root": str(tmp_path), "targets": {}}
    state = runtime._load_state(archive)
    keys = [f"{number:02}" for number in range(20)]
    state["articles"] = {key: {"key": key} for key in keys}
    state["catalog_material_pending"] = {key: {} for key in keys}
    runtime._atomic_json(archive, state)
    checked = set()

    def verify(_state, _inventory, captured, *_args, **_kwargs):
        checked.update(row["key"] for row in captured["downloads"])
        return [
            {
                "event": "identity_pending",
                "material_id": None,
                "original_publication": {},
                "targets": {},
            }
            for row in captured["downloads"]
        ]

    monkeypatch.setattr(runtime, "_catalog_material_events", verify)
    for _ in range(2):
        runtime._publish_catalog_followups(runtime._load_state(archive), config, None)
    assert checked == set(keys)


def test_real_http_long_catalog_resumes_each_budget_and_revalidates_before_baseline(
    tmp_path, monkeypatch
):
    import ipaddress
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import parse_qs, urlsplit

    from ai_actuarial import crawler as base
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.local_weekly_publication import _snapshot_material_intake
    from ai_actuarial.security.url_safety import SafeUrlResolution

    seen = []
    gap = False
    fallback = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen.append(self.path)
            url = urlsplit(self.path)
            number = int(parse_qs(url.query).get("page", ["1"])[0])
            response = 200
            if url.path == "/robots.txt":
                raw = b"User-agent: *\nDisallow:\n"
            elif gap and number == 2 and not fallback:
                response = 503
                raw = b"Temporary failure"
            else:
                displayed = 1 if gap and number == 2 else number
                next_page = 3 if gap and displayed == 1 else displayed + 1
                stop = 3 if gap else 30
                tail = (
                    f'<a rel="next" href="?page={next_page}">Next</a>' if displayed < stop else ""
                )
                raw = body(
                    (f"/resources/research-reports/2026/item-{displayed}/", f"Report {displayed}"),
                    tail=tail,
                )
            self.send_response(response)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    seed = f"http://publisher.test:{server.server_address[1]}/catalog/"
    scope = catalog.Scope(seed, r"^/resources/research-reports/")
    site = runtime.Site("soa", "collect", (seed,), ("publisher.test",), 0)
    archive = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", archive)
    monkeypatch.setitem(runtime.SITE_SKILLS, site.site_id, ("en", (scope,)))
    monkeypatch.setattr(base, "_CURL_CFFI_AVAILABLE", False)
    monkeypatch.setattr(
        base,
        "resolve_safe_http_url",
        lambda url: SafeUrlResolution(
            url, urlsplit(url).hostname, (ipaddress.ip_address("127.0.0.1"),)
        ),
    )

    def check_public_stop(observation, crawler, reason, status=None):
        scope = observation["scopes"][0]
        raw_error = scope["error"]
        run = {
            **runtime._catalog_run_summary(inventory, observation, crawler),
            "observation_only": True,
        }
        state = {}
        runtime._queue_source_catalog_runs(state, tmp_path / "empty-receipts", [run])
        [reader] = state["pending_source_portal_catalog_runs"].values()
        expected = {"url": scope["resume_url"], "reason": reason}
        if status:
            expected["http_status"] = status
        assert reader["reason"] == reason and reader["stops"] == [expected]
        day = run["date_local"]
        ledger = runtime._load_flow_module()._catalog_week(
            dt.date.fromisoformat(day), {(day, "soa"): {"catalog_runs": [run]}}
        )
        public = _snapshot_material_intake(ledger, [], [], {})["rounds"][0]["scope_details"][0]
        assert public["resume_url"] == expected["url"] and public["reason"] == reason
        assert public.get("http_status") == status and "error" not in public
        assert scope["error"] == raw_error
        saved = runtime._write_receipt(
            tmp_path / "scope-receipts",
            day,
            "soa",
            {
                "catalog": runtime._receipt_stage(
                    "partial", error=raw_error, evidence=[scope["resume_url"]]
                )
            },
            [],
            raw_error,
            catalog_run=run,
        )
        flow = runtime._load_flow_module()
        report = flow.make_report(dt.date.fromisoformat(day), {(day, "soa"): saved})
        assert any(
            scope["resume_url"] in line
            and ("HTTP 503" if status else "Request budget paused") in line
            for line in flow.render_markdown(report, "en").splitlines()
        )

    try:
        budget_run = None
        for day, expected_seen, status in (
            ("2026-12-02", 29, "pending"),
            ("2026-12-03", 30, "pending"),
            ("2026-12-04", 30, "complete"),
        ):
            seen.clear()
            crawler = runtime._new_crawler(tmp_path)
            crawler.begin_site(30)
            crawler.catalog_site = site
            inventory, result = runtime._observe_catalog_scopes(
                site,
                day,
                runtime._load_state(archive),
                crawler,
                tmp_path,
            )
            assert crawler.request_counts["robots"] == 1
            assert len(seen) == crawler.site_attempts <= 30
            assert result["status"] == status and result["scopes"][0]["page_count"] == expected_seen
            if day == "2026-12-03":
                assert "/catalog/?page=30" in seen
            if status == "pending":
                assert not inventory.get("scopes")
            if day == "2026-12-02":
                budget_run = (result, crawler)
        snapshot = inventory["scopes"][catalog.scope_key(scope)]["snapshots"][result["run_id"]]
        assert len(snapshot["pages"]) == 30 and len(snapshot["entries"]) == 30
        assert not result["changes"] and snapshot["revalidated_from"]["resume_url"].endswith(
            "page=30"
        )
        previous = result["run_id"]

        gap = True
        seen.clear()
        crawler = runtime._new_crawler(tmp_path)
        crawler.begin_site(30)
        crawler.catalog_site = site
        inventory, result = runtime._observe_catalog_scopes(
            site,
            "2026-12-05",
            runtime._load_state(archive),
            crawler,
            tmp_path,
        )
        assert result["status"] == "pending"
        assert result["scopes"][0]["resume_url"].endswith("page=2")
        assert "/catalog/?page=3" not in seen
        assert inventory["scopes"][catalog.scope_key(scope)]["baseline"] == previous
        check_public_stop(result, crawler, "check_failed", 503)
        check_public_stop(*budget_run, "budget")

        fallback = True
        crawler = runtime._new_crawler(tmp_path)
        crawler.begin_site(30)
        crawler.catalog_site = site
        inventory, result = runtime._observe_catalog_scopes(
            site,
            "2026-12-05",
            runtime._load_state(archive),
            crawler,
            tmp_path,
        )
        assert result["status"] == "pending"
        assert "repeated an earlier page" in result["scopes"][0]["error"]
        assert inventory["scopes"][catalog.scope_key(scope)]["baseline"] == previous
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_receipt_requires_recorded_scope_set_and_preserves_historic_rule_version(
    tmp_path, monkeypatch
):
    import pytest

    from ai_actuarial import local_collection_runtime as runtime

    registry = runtime.SITE_SKILLS["soa-ai-bulletin-focused"]
    site = "soa-ai-bulletin-focused"
    run_id = "a" * 64
    day = "2026-12-02"
    scopes = [
        {
            "scope_id": catalog.scope_key(scope),
            "url": scope.url,
            "status": "complete",
            "observation_owner": site,
            "snapshot_id": run_id,
            "observation_run_id": run_id,
            "page_count": 1,
            "entry_count": 1,
        }
        for scope in registry[1]
    ]
    run = {
        "run_id": run_id,
        "site_id": site,
        "date_local": day,
        "observed_at": day + "T14:30:00+00:00",
        "status": "complete",
        "observation_only": False,
        "material_events": [],
        "scopes": scopes,
        "changes": [],
        "request_limit": 30,
        "request_count": 2,
        "request_breakdown": {"directory": 2},
    }
    stages = {"catalog": runtime._receipt_stage("succeeded")}
    receipt = runtime._write_receipt(
        tmp_path / "archive", day, site, stages, [], None, catalog_run=run
    )
    manifest = receipt["catalog_runs"][0]["catalog_rules"]
    assert manifest == runtime._site_catalog_rules(site)
    flow = runtime._load_flow_module()
    missing_ledger = {
        key: value for key, value in receipt["catalog_runs"][0].items() if key != "material_events"
    }
    with pytest.raises(flow.FlowError, match="requires a catalog material ledger"):
        flow.normalize_receipt({**receipt, "catalog_runs": [missing_ledger]}, tmp_path)
    observed_only = {**missing_ledger, "observation_only": True}
    assert flow.normalize_receipt({**receipt, "catalog_runs": [observed_only]}, tmp_path)[
        "catalog_runs"
    ] == [observed_only]
    for invalid in (None, "not-a-time", "2026-12-02T13:00:00"):
        altered = {**receipt["catalog_runs"][0], "observed_at": invalid}
        if invalid is None:
            altered.pop("observed_at")
        with pytest.raises(flow.FlowError, match="catalog observation time is invalid"):
            flow.normalize_receipt({**receipt, "catalog_runs": [altered]}, tmp_path)
    legacy = {
        key: value
        for key, value in receipt["catalog_runs"][0].items()
        if key not in {"observed_at", "catalog_rules", "material_events"}
    }
    assert flow.normalize_receipt({**receipt, "catalog_runs": [legacy]}, tmp_path)[
        "catalog_runs"
    ] == [legacy]
    with pytest.raises(ValueError, match="missing registered scopes"):
        runtime._write_receipt(
            tmp_path / "missing",
            day,
            site,
            stages,
            [],
            None,
            catalog_run={**run, "scopes": scopes[:-1]},
        )
    wrong = {**scopes[0], "observation_owner": "italy"}
    with pytest.raises(ValueError, match="outside the recorded site rules"):
        runtime._write_receipt(
            tmp_path / "wrong",
            day,
            site,
            stages,
            [],
            None,
            catalog_run={**run, "scopes": [wrong, *scopes[1:]]},
        )
    monkeypatch.setitem(runtime.SITE_SKILLS, site, ("en", (catalog.Scope(ENTRY, r"^/reports/"),)))
    assert runtime._site_catalog_rules(site)["version"] != manifest["version"]
    old = runtime._load_receipts(tmp_path / "archive")[day, site]
    assert old["catalog_runs"][0]["catalog_rules"] == manifest


def test_outbox_replays_pdf_paths_with_spaces_without_changing_inventory_urls(tmp_path):
    import json

    from ai_actuarial import local_collection_runtime as runtime

    run_id = "a" * 64
    site = "ashk"
    url = "https://www.actuaries.org.hk/files/精算%20Handbook 2026.pdf?lang=zh"
    discovery = {"url": url, "kind": "file", "change": "initial"}
    run = {
        "run_id": run_id,
        "site_id": site,
        "date_local": "2026-12-03",
        "observed_at": "2026-12-03T12:00:00+00:00",
        "status": "complete",
        "observation_only": True,
        "scopes": [
            {
                "scope_id": "b" * 64,
                "url": "https://www.actuaries.org.hk/files/",
                "status": "complete",
                "observation_owner": site,
                "observation_run_id": run_id,
                "snapshot_id": run_id,
                "page_count": 1,
                "entry_count": 1,
            }
        ],
        "changes": [],
        "baseline_discoveries": [discovery],
        "request_limit": 30,
        "request_count": 1,
        "request_breakdown": {"directory": 1},
    }
    delivery = {"run": run, "stages": {"catalog": runtime._receipt_stage("succeeded")}}
    inventory = {"receipt_outbox": {run_id: delivery}}
    (receipt,) = runtime._flush_catalog_receipts(tmp_path, {}, inventory)
    (saved_run,) = receipt["catalog_runs"]
    assert saved_run["baseline_discoveries"][0]["url"] == url.replace(" ", "%20")
    assert discovery["url"] == url
    assert not inventory["receipt_outbox"]
    inventory["receipt_outbox"][run_id] = delivery
    assert runtime._flush_catalog_receipts(tmp_path, {}, inventory) == [receipt]
    assert json.loads((tmp_path / run["date_local"] / f"{site}.json").read_text("utf-8")) == receipt
    for invalid in ("https://bad host/path.pdf", "https://example.org/path\t name.pdf"):
        run["baseline_discoveries"] = [{**discovery, "url": invalid}]
        with pytest.raises(ValueError, match="initial catalog discoveries are invalid"):
            runtime._flush_catalog_receipts(
                tmp_path / "invalid", {}, {"receipt_outbox": {run_id: delivery}}
            )


def test_planned_run_shares_failed_read_once_and_independent_retry_observes_freshly(
    tmp_path, monkeypatch
):
    from ai_actuarial import local_collection_runtime as runtime

    day = "2026-12-07"
    site, follower = "soa", "soa-ai-bulletin-focused"
    scope = catalog.Scope(
        "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
        r"^/resources/research-reports/",
        shared=True,
    )
    for key in (site, follower):
        monkeypatch.setitem(runtime.SITE_SKILLS, key, ("en", (scope,)))
    fail = True
    shared_requests = []

    def request(crawler, url, **_kwargs):
        crawler.site_attempts += 1
        crawler.request_counts["directory"] = crawler.site_attempts
        if url != scope.url:
            raise RuntimeError("controlled non-overlapping scope")
        shared_requests.append(url)
        if fail:
            raise RuntimeError("HTTP Error 503")
        raw = body(("/resources/research-reports/2026/fresh/", "New release"))
        return raw, {"content-type": "text/html"}, url

    monkeypatch.setattr(runtime._BudgetCrawler, "_request", request)
    config = {
        "state_root": str(tmp_path / "state"),
        "data_root": str(tmp_path / "data"),
        "targets": {},
    }
    output = runtime._daily_run(day, config, observe_only=True)
    runs = {
        item["site_id"]: item["catalog_runs"][-1]
        for item in output["runs"]
        if item["site_id"] in {site, follower}
    }
    assert shared_requests == [scope.url]
    assert [runs[key]["status"] for key in (site, follower)] == ["pending", "pending"]
    copied = runs[follower]["scopes"][0]
    assert copied["observation_owner"] == site
    assert copied["observation_run_id"] == runs[site]["run_id"]
    assert copied["observation_execution_id"] == runs[follower]["catalog_execution_id"]
    replayed = runtime._replay_catalog(
        follower, runtime._load_state(runtime._state_path(config)), None
    )
    assert replayed["scopes"][0]["resume_url"] == scope.url

    fail = False
    retry = runtime._run_site(
        follower,
        day,
        config,
        runtime._load_state(runtime._state_path(config)),
        None,
        observe_only=True,
    )["catalog_runs"][-1]
    assert shared_requests == [scope.url, scope.url]
    assert retry["status"] == "complete" and retry["scopes"][0]["observation_owner"] == follower
    assert retry["catalog_execution_id"] != runs[follower]["catalog_execution_id"]


def test_standalone_html_requires_exact_article_body_and_no_unresolved_attachment(
    tmp_path, monkeypatch
):
    import hashlib

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub

    url = "https://publisher.example/research/complete-analysis/"
    title = "An analysis of actuarial pricing and decision support"
    prose = [
        "The report examines how different actuarial assumptions change the premiums estimated across a large portfolio.",
        "Sensitivity tests applied to three distinct scenarios quantify the uncertainty and show when the projected result changes.",
    ]
    markdown = f"# {title}\n\n" + "\n\n".join(prose)
    doc = (
        f'<html><head><link rel="canonical" href="{url}"></head>'
        f'<body><main><h1>{title}</h1>{"".join(f"<p>{p}</p>" for p in prose)}{{attachment}}</main></body></html>'
    )
    version = "18"
    relation = {
        "material_id": None,
        "role": None,
        "members": [],
        "relationship_pending": False,
        "has_attachment_evidence": False,
    }
    monkeypatch.setattr(runtime, "catalog_material_members", lambda *_: {version: relation})
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})
    artifact = tmp_path / "source.html"
    state = {"articles": {}, "target_acks": {}}
    processing = {"database": {"new_version_ids": [version]}}

    def classify(source, text=markdown):
        artifact.write_bytes(source.encode())
        digest = hashlib.sha256(source.encode()).hexdigest()
        row = {
            "url": url,
            "artifact_path": str(artifact),
            "raw_sha256": digest,
            "detected_kind": "html",
            "hub_version": {
                "content_version_id": int(version),
                "raw_sha256": digest,
                "blob_available": True,
                "markdown": text,
                "markdown_sha256": hashlib.sha256(text.encode()).hexdigest(),
            },
        }
        return runtime._catalog_material_events(
            state,
            {},
            {"downloads": [row]},
            processing,
            {"targets": {}},
            "isolated",
            preview=False,
        )[0]

    plain = doc.format(attachment="")
    assert classify(plain)["material_id"] == version
    assert (
        classify(doc.format(attachment='<a href="/full-report.pdf">Download full report</a>'))[
            "material_id"
        ]
        is None
    )
    assert classify(plain, f"# {title}\n\n{prose[0]}")["material_id"] is None
    relation["has_attachment_evidence"] = True
    assert classify(plain)["event"] == "identity_pending"
    relation.update(has_attachment_evidence=False, relationship_pending=True)
    assert classify(plain)["event"] == "identity_pending"
    relation.update(material_id=version, role="introduction", members=[version])
    intro = classify(plain)
    assert intro["event"] == "identity_pending" and intro["relationship_status"] == "pending"


def test_late_confirmation_retains_origin_and_counts_only_current_intake():
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_weekly_publication as relay

    flow = runtime._load_flow_module()
    origin = {
        "run_id": "a" * 64,
        "site_id": "italy",
        "date_local": "2026-12-02",
        "observed_at": "2026-12-02T11:00:00+00:00",
    }
    target = {
        "status": "acknowledged",
        "material_status": "confirmed",
        "timing": "other",
        "receipt_id": "overseas:42",
        "first_seen": "2026-12-08T12:15:00+00:00",
        "first_seen_local_date": "2026-12-08",
    }
    old = {
        "event": "intake",
        "material_id": "42",
        "version_id": "42",
        "url": "https://ordineattuari.it/old.pdf",
        "origin": origin,
        "followup_at": "2026-12-08T13:00:00+00:00",
        "targets": {"overseas": target},
    }
    new = {
        **old,
        "material_id": "43",
        "version_id": "43",
        "url": "https://ordineattuari.it/new.pdf",
        "origin": {
            **origin,
            "date_local": "2026-12-08",
            "observed_at": "2026-12-08T11:00:00+00:00",
            "run_id": "b" * 64,
        },
    }
    ledger = {"old": old, "new": new}
    end = dt.date(2026, 12, 9)
    utc = (
        dt.datetime.fromisoformat("2026-12-07T00:00:00+00:00"),
        dt.datetime.fromisoformat("2026-12-14T00:00:00+00:00"),
    )
    week = relay._snapshot_catalog_week(
        flow._catalog_week(end, {}, utc_period=utc, followups=ledger)
    )
    assert week["new_material_ids"] == ["43"]
    assert list(week["targets"]["overseas"]["material_ids"]) == ["42", "43"]
    archived, current = week["material_events"]
    assert archived["run_id"] == origin["run_id"] and archived["date_local"] == "2026-12-02"
    assert archived["event"] == "intake" and archived["report_event"] == "late_confirmation"
    assert archived["origin_in_period"] is False and current["report_event"] == "intake"
    unconfirmed = {**old, "event": "identity_pending", "material_id": None, "targets": {}}
    pending = flow._catalog_week(end, {}, utc_period=utc, followups={"pending": unconfirmed})
    assert pending["material_events"][0]["report_event"] == "identity_pending"
    daily = flow.make_report(end, {}, catalog_followups=ledger)
    for lang, late, fresh, name in (
        ("zh", "迟到确认", "新资料", "资料"),
        ("en", "Late confirmation", "New material", "Material"),
    ):
        markdown = flow.render_markdown(daily, lang)
        assert f"- {late} · {name} 42" in markdown
        assert f"- {fresh} · {name} 43" in markdown
        assert f"- {fresh} · {name} 42" not in markdown


def test_aaa_pager_is_scoped_and_old_snapshot_does_not_seed_coverage(tmp_path):
    import hashlib
    from dataclasses import replace

    from ai_actuarial import local_collection_runtime as runtime

    scope = runtime.SITE_SKILLS["aaa"][1][0]
    url = scope.url
    first = body(("/resources/a/", "Report A"), tail='<a href="?gp=3">Last</a>')
    old = replace(scope, page_query_key=None)
    old_entries, old_successors = catalog.parse_catalog_page(
        old, url, first, {}, runtime._canonical_url
    )
    entries_now, successors = catalog.parse_catalog_page(
        scope, url, first, {}, runtime._canonical_url
    )
    assert len(entries_now) == len(old_entries) == 1
    assert old_successors == [] and successors == [url + "?gp=3"]
    assert catalog.pagination_number(successors[0], scope.page_query_key) == 3
    assert (
        catalog.preceding_pagination_url(successors[0], {1}, scope.page_query_key) == url + "?gp=2"
    )
    saved = tmp_path / "first.html"
    saved.write_bytes(first)
    inventory = {}
    past = catalog.finish_scope(
        inventory,
        old,
        "old-one-page",
        "2026-12-02T11:00:00+00:00",
        old_entries,
        [{"url": url, "artifact_path": str(saved), "sha256": hashlib.sha256(first).hexdigest()}],
    )
    state = {"sites": {"aaa": {"catalog": inventory}}}
    replay = runtime._replay_catalog("aaa", state, "old-one-page")
    [result] = replay["scopes"]
    assert result["status"] == "pending"
    assert result["previous_snapshot_id"] is None
    assert result["superseded_snapshot"]["run_id"] == past["run_id"]
    assert inventory["candidates"][old_entries[0]["url"]]["state"] == "queued"
    assert catalog.scope_key(scope) not in inventory["scopes"]


def test_distinct_translation_candidates_queue_while_same_address_label_only_waits():
    scope = catalog.Scope(ENTRY, r"^/reports/")
    first = entries(body(("/reports/english.pdf", "Original English")))
    scan = entries(
        body(
            ("/reports/english.pdf", "Original English"),
            ("/reports/english.pdf", "Simplified Chinese translation"),
            ("/reports/chinese.pdf", "Separate Chinese translation"),
            ("/reports/english-review/", "Final Standards: Translation Review"),
        )
    )
    inventory = {}
    stamp = "2026-12-02T11:00:00+00:00"
    catalog.finish_scope(inventory, scope, "first", stamp, first, [])
    inventory["candidates"].clear()  # A legacy baseline need not retain all consumed candidates.
    observed = catalog.finish_scope(inventory, scope, "second", stamp, scan, [])
    queued = {row["url"] for row in catalog.catalog_candidates(inventory)}
    assert queued == {
        "https://publisher.example/reports/chinese.pdf",
        "https://publisher.example/reports/english-review/",
    }
    assert any(row["change"] == "new_label" for row in observed["changes"])
    assert {record["status"] for record in inventory["translation_reviews"].values()} == {"pending"}


def test_readback_timeout_preserves_exact_site_evidence_and_negative_does_not(
    tmp_path, monkeypatch
):
    import copy

    from ai_actuarial import local_collection_runtime as runtime

    config = {"targets": {site: {"host": "isolated"} for site in ("china", "overseas")}}
    digest = "a" * 64
    url = "https://publisher.example/report.pdf"
    event = {
        "version_id": "7",
        "material_id": "7",
        "raw_sha256": digest,
        "markdown_sha256": "b" * 64,
        "url": url,
        "members": ["7"],
        "standalone": True,
        "relation_role": "body",
        "targets": {},
    }
    state = {"target_acks": {}}
    state["target_acks"][f"china:7:{digest}"] = {
        "status": "acknowledged",
        "ack": {"first_seen": "2026-12-08T12:00:00+00:00"},
        "ready_pending": False,
    }
    status = {"china": "good", "overseas": "good"}

    def invoke(_cfg, site, request):
        if status[site] == "timeout":
            raise runtime.RuntimeErrorSafe("SSH timed out")
        found = []
        if status[site] == "good":
            first = "2026-12-08" if site == "china" else "2026-12-09"
            found.append(
                {
                    **request["versions"][0],
                    "first_seen": first + "T12:00:00+00:00",
                    "date_status": "verified",
                    "published_time": "2026-12-07",
                }
            )
        return {"target": site, "schema_version": 1, "confirmed": found}

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)

    def read(value=event):
        row = copy.deepcopy(value)
        runtime._catalog_target_evidence([row], state, config)
        return row["targets"]

    initial = read()
    assert initial["china"]["material_status"] == "confirmed"
    assert initial["overseas"]["status"] == "not_sent"
    state["catalog_material_pending"] = {
        runtime._file_key(url, digest): {**event, "targets": initial}
    }

    status["china"] = "timeout"
    state["target_acks"][f"overseas:7:{digest}"] = {
        "status": "acknowledged",
        "ack": {"first_seen": "2026-12-09T12:00:00+00:00"},
    }
    partial = read()
    assert partial["china"]["readback_status"] == "retry"
    assert partial["china"]["verified_publication_date"] == "2026-12-07"
    assert partial["china"]["first_seen"] == initial["china"]["first_seen"]
    assert partial["overseas"]["first_seen_local_date"] == "2026-12-09"

    changed = read({**event, "markdown_sha256": "c" * 64})
    assert changed["china"]["material_status"] == "pending"
    state["catalog_target_confirmations"].clear()
    status["china"] = "good"
    assert read()["china"]["material_status"] == "confirmed"
    status["china"] = "conflict"
    assert read()["china"]["material_status"] == "pending"
    status["china"] = "timeout"
    assert read()["china"]["material_status"] == "pending"


def test_catalog_cutover_preserves_the_old_monitor_and_current_run(tmp_path):
    import pytest

    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    site = "iaba"
    day = "2026-12-06"
    old = runtime._write_receipt(
        tmp_path, day, site, {"monitor": runtime._receipt_stage("succeeded")}, ["old"], None
    )
    key = (day, site)
    before = flow._window_day(dt.date.fromisoformat(day), {key: old})
    assert before["monitor_attempted_sites"] == [site]
    assert before["collection_attempted_sites"] == []
    run_id = "a" * 64
    run = {
        "run_id": run_id,
        "site_id": site,
        "date_local": day,
        "observed_at": f"{day}T14:00:00+00:00",
        "status": "complete",
        "observation_only": True,
        "changes": [],
        "request_limit": 30,
        "request_count": 3,
        "request_breakdown": {"directory": 3},
        "scopes": [
            {
                "scope_id": catalog.scope_key(scope),
                "url": scope.url,
                "status": "complete",
                "snapshot_id": run_id,
                "observation_run_id": run_id,
                "observation_owner": site,
                "page_count": 1,
                "entry_count": 1,
            }
            for scope in runtime.SITE_SKILLS[site][1]
        ],
    }
    stages = {"catalog": runtime._receipt_stage("succeeded")}
    current = runtime._write_receipt(tmp_path, day, site, stages, ["new"], None, catalog_run=run)
    repeated = runtime._write_receipt(tmp_path, day, site, stages, ["new"], None, catalog_run=run)
    assert current == repeated and current["attempt_count"] == 2
    assert current["legacy_monitor"] == old and current["evidence"] == ["new"]
    assert set(current["stages"]) == {"catalog"}
    report = flow.make_report(dt.date.fromisoformat(day), flow.read_receipts(tmp_path))
    assert report["coverage"]["actual_monitor_receipt_sites"] == [site]
    assert report["coverage"]["actual_collection_receipt_sites"] == [site]
    assert report["receipts"][0]["legacy_monitor"] == old
    assert report["receipts"][0]["action"] == "collect"
    assert "Check succeeded" in flow.render_markdown(report, "en")
    with pytest.raises(flow.FlowError, match="invalid retained monitor"):
        flow.normalize_receipt(
            {**current, "legacy_monitor": {**old, "receipt_id": "elsewhere"}}, tmp_path
        )


def test_catalog_history_uses_only_the_current_verified_original(tmp_path):
    import hashlib

    from ai_actuarial import local_collection_runtime as runtime

    url = ENTRY + "material.pdf"

    def record(name, raw):
        path = tmp_path / name
        path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        return {"url": url, "raw_sha256": digest, "artifact_path": str(path), "stage": "complete"}

    old = record("old", b"original")
    revised = record("new", b"revised")
    old_source = {
        "scope_id": "a",
        "cached_original": old["artifact_path"],
        "version_hint": old["raw_sha256"],
    }
    revised_source = {
        "scope_id": "a",
        "cached_original": revised["artifact_path"],
        "version_hint": revised["raw_sha256"],
    }
    old_key = runtime._file_key(url, old["raw_sha256"])
    new_key = runtime._file_key(url, revised["raw_sha256"])
    state = {"articles": {old_key: old}}
    candidate = {"lane": "history", "state": "queued", "sources": [old_source, revised_source]}
    inventory = {"candidates": {url: candidate}}
    assert not runtime._reuse_catalog_history("iaba", state, inventory)
    state["articles"][new_key] = revised
    candidate["sources"].append({**old_source, "scope_id": "b"})
    assert not runtime._reuse_catalog_history("iaba", state, inventory)
    candidate["sources"] = [{"parent_url": ENTRY}]
    assert not runtime._reuse_catalog_history("iaba", state, inventory)
    assert candidate["state"] == "queued"
    candidate["sources"] = [old_source, revised_source]
    assert runtime._reuse_catalog_history("iaba", state, inventory) == [revised]
    assert candidate["article_key"] == new_key


def test_catalog_failure_fold_preserves_real_errors_and_skips_budget_only():
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 3)
    site = "aaa"
    budget_stop = {"status": "pending", "error": "RequestBudgetExceeded: test limit"}
    real_failure = {"status": "pending", "error": "RuntimeError: source unavailable"}
    run = {"scopes": [budget_stop]}
    receipt = {
        "run_status": "partial",
        "date_local": day.isoformat(),
        "receipt_id": f"{day}/{site}",
        "site_id": site,
        "reason": "retained scope",
        "evidence": [],
        "attempt_count": 1,
        "stages": {"catalog": runtime._receipt_stage("partial", error="retained scope")},
        "catalog_runs": [run],
    }
    receipts = {(day.isoformat(), site): receipt}
    assert not flow._active_failure_cases(receipts, day)
    assert site not in flow.make_plan(day + dt.timedelta(days=1), receipts)["extra_retry_sites"]
    run["scopes"].append(real_failure)
    assert {row["stage"] for row in flow._active_failure_cases(receipts, day).values()} == {
        "catalog"
    }
    run["scopes"].pop()
    run["material_events_error"] = "material ledger pending readback: OperationalError: fault"
    assert {row["stage"] for row in flow._active_failure_cases(receipts, day).values()} == {
        "catalog"
    }


def test_catalog_sightings_bind_current_parents_and_exact_archived_originals(tmp_path, monkeypatch):
    import hashlib

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub
    from ai_actuarial.local_weekly_publication import _snapshot_catalog_week

    inventory = {}
    url = ENTRY + "report.pdf"
    current = catalog.Scope(ENTRY, "report")
    archive = catalog.Scope(ENTRY + "archive", "report")
    stamp = "2026-12-02T12:00:00+00:00"
    base = {"url": url, "title": "Report", "kind": "file", "version_hint": "2025"}
    catalog.finish_scope(
        inventory, current, "old", stamp, [{**base, "parent_url": current.url}], []
    )
    catalog.finish_scope(
        inventory, archive, "old", stamp, [{**base, "parent_url": archive.url}], []
    )
    sightings = []

    def ingest(article, *_args):
        sightings.append((article["hub_version"]["content_version_id"], article["source_page_url"]))
        return article["hub_version"]

    monkeypatch.setattr(runtime, "_ingest_live_capture", ingest)

    def captured(version, raw):
        path = tmp_path / str(version)
        path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        article = {
            "url": url,
            "raw_sha256": digest,
            "artifact_path": str(path),
            "hub_version": {"content_version_id": version},
        }
        key = runtime._file_key(url, digest)
        inventory["candidates"][url].update(state="captured", article_key=key)
        return {"articles": {key: article}}, article

    old_state, old_version = captured(1, b"old report")
    assert not runtime._write_catalog_source_sightings("soa", inventory, old_state, {}, None)
    assert set(sightings) == {(1, current.url), (1, archive.url)}
    revised = {**base, "version_hint": "2026", "parent_url": current.url}
    revised["parent_sha256"] = "a" * 64
    catalog.finish_scope(inventory, current, "new", stamp, [revised], [])
    inventory["pending"] = {catalog.scope_key(archive): {"queue": [archive.url]}}
    assert catalog.catalog_candidates(inventory)[0]["referrer"] == current.url
    new_state, new = captured(2, b"new report")
    assert not runtime._write_catalog_source_sightings("soa", inventory, new_state, {}, None)
    assert sightings[-1] == (2, current.url) and len(sightings) == 3
    assert inventory["pending"]
    monkeypatch.setattr(runtime, "catalog_material_members", lambda *_: {})
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})
    new_state["target_acks"] = {}
    new["markdown_sha256"] = "b" * 64
    event = runtime._catalog_material_events(
        new_state, inventory, {"downloads": [new]}, {}, {}, None, preview=False
    )[0]
    assert [(source["parent_url"], source["version_hint"]) for source in event["sources"]] == [
        (current.url, "2026")
    ]
    source = _snapshot_catalog_week({"material_events": [event]})["material_events"][0]["sources"][
        0
    ]
    assert source["parent_sha256"] == "a" * 64 and source["version_hint"] == "2026"
    followup = runtime._catalog_material_events(
        new_state, {}, {"downloads": [new]}, {}, {}, None, preview=False
    )[0]
    assert followup["sources"] == event["sources"]

    catalog.finish_scope(
        inventory,
        archive,
        "new",
        stamp,
        [{**base, "url": ENTRY + "another.pdf", "parent_url": archive.url}],
        [],
    )
    inventory["pending"].clear()
    stale_digest = catalog.Scope(ENTRY + "stale-digest", "report")
    catalog.finish_scope(
        inventory,
        stale_digest,
        "new",
        stamp,
        [{**base, "parent_url": stale_digest.url, "version_hint": old_version["raw_sha256"]}],
        [],
    )
    assert not runtime._write_catalog_source_sightings("soa", inventory, new_state, {}, None)
    assert len(sightings) == 3
    exact_parent = ENTRY + "official-attachment"
    inventory["candidates"][url]["sources"].append(
        {
            "parent_url": exact_parent,
            "cached_original": new["artifact_path"],
            "version_hint": new["raw_sha256"],
        }
    )
    independent = catalog.Scope(ENTRY + "independent", "report")
    catalog.finish_scope(
        inventory, independent, "again", stamp, [{**revised, "parent_url": independent.url}], []
    )
    assert not runtime._write_catalog_source_sightings("soa", inventory, new_state, {}, None)
    assert {row[1] for row in sightings if row[0] == 2} == {
        current.url,
        exact_parent,
        independent.url,
    }
    assert not runtime._write_catalog_source_sightings("soa", inventory, new_state, {}, None)
    assert len(sightings) == 5
    archived = inventory["scopes"][catalog.scope_key(archive)]["snapshots"]["old"]["entries"]
    assert archived[0]["url"] == url and archived[0]["version_hint"] == "2025"


def test_target_catalog_member_readback_rejects_crossed_html_and_pdf(tmp_path):
    import hashlib
    from contextlib import closing

    from ai_actuarial import content_hub, local_collection_target_worker, report_materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original
    from tests.test_report_materials import PAGE, PDF, TITLE, _database, _page, _pdf, _schema

    db = _database(tmp_path, "catalog-member-identity")
    opts = {"database_url": db, "schema": _schema(db)}
    content_hub.apply_content_hub_schema(**opts)
    originals = {PAGE: _page(), PDF: _pdf(b"body")}
    markdown = {PAGE: "## Introduction", PDF: "## Body"}
    rows = {
        url: content_hub.ingest_live_article(
            canonical_url=url,
            source_page_url=PAGE,
            source_site="soa",
            title=TITLE,
            raw_bytes=raw,
            markdown=markdown[url],
            content_type="application/pdf" if url == PDF else "text/html",
            data_root=tmp_path,
            **opts,
        )
        for url, raw in originals.items()
    }
    report_materials.observe_report_page(
        tmp_path,
        {"url": PAGE, "sha256": rows[PAGE]["raw_sha256"]},
        {PDF: {"url": PDF, "sha256": rows[PDF]["raw_sha256"], "status": "fetched"}},
        live=True,
        **opts,
    )
    versions = {url: str(row["content_version_id"]) for url, row in rows.items()}
    group = report_materials.catalog_material_members(
        {int(v) for v in versions.values()}, db, schema=opts["schema"]
    )
    material_id = group[versions[PDF]]["material_id"]
    records = {
        url: {
            "version_id": versions[url],
            "material_id": material_id,
            "url": url,
            "raw_sha256": row["raw_sha256"],
            "markdown_sha256": hashlib.sha256(markdown[url].encode()).hexdigest(),
            "members": sorted(versions.values()),
            "standalone": False,
        }
        for url, row in rows.items()
    }
    for site, day in (("china", "2026-12-02"), ("overseas", "2026-12-03")):
        root = tmp_path / site
        target_db = postgres_url_for_path(root / "native")

        def factory():
            return Storage(target_db, data_root=root)

        with closing(factory()) as storage:
            for url, raw in originals.items():
                hour = "15" if url == PAGE else "12"
                _write_original(
                    storage,
                    url,
                    raw,
                    rows[url],
                    f"{day}T{hour}:00:00+00:00",
                    title=TITLE,
                    markdown=markdown[url],
                )
        apply_material_projection(
            {
                "schema_version": 1,
                "target": site,
                "events": report_materials.material_projection_page(0, **opts),
            },
            storage_factory=factory,
        )
        requests = [
            records[PAGE],
            records[PDF],
            {**records[PAGE], "version_id": versions[PDF]},
            {**records[PDF], "version_id": versions[PAGE]},
        ]
        confirmed = local_collection_target_worker.read_catalog_material_receipts(
            {"schema_version": 1, "target": site, "versions": requests},
            storage_factory=factory,
        )["confirmed"]
        assert [(row["version_id"], row["raw_sha256"]) for row in confirmed] == [
            (versions[url], rows[url]["raw_sha256"]) for url in (PAGE, PDF)
        ]
        assert {row["first_seen"] for row in confirmed} == {f"{day}T12:00:00+00:00"}


def test_target_catalog_members_accept_bound_history_at_the_same_url(tmp_path):
    import hashlib
    from contextlib import closing

    from ai_actuarial import content_hub, local_collection_target_worker, report_materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_report_materials import (
        PAGE,
        PDF,
        _database,
        _ingest,
        _page,
        _pdf,
        _schema,
        _serve,
        _source,
    )

    db = _database(tmp_path, "catalog-member-history")
    opts = {"database_url": db, "schema": _schema(db)}
    content_hub.apply_content_hub_schema(**opts)
    old = _page().replace(b"</main>", b"<p>The paper describes actuarial work.</p></main>")
    revised = old.replace(b"</main>", b"<p>Publisher contact details updated.</p></main>")
    raw = [old, revised, _pdf(b"body")]
    urls = [PAGE, PAGE, PDF]
    markdown = ["Archived introduction", "Current introduction", "PDF text"]
    originals = [_ingest(db, tmp_path, PAGE, old, markdown=markdown[0])]
    report_materials.observe_report_page(
        tmp_path, _source(PAGE, originals[0]), {}, live=True, **opts
    )
    pending = report_materials.material_projection_page(0, **opts)
    originals.extend(
        _ingest(db, tmp_path, url, content, markdown=md)
        for url, content, md in zip(urls[1:], raw[1:], markdown[1:], strict=True)
    )
    result = report_materials.observe_report_page(
        tmp_path,
        _source(PAGE, originals[1]),
        {PDF: {"status": "fetched", **_source(PDF, originals[2])}},
        apply=True,
        **opts,
    )
    assert result["links"][0]["status"] == "confirmed"
    versions = [str(row["content_version_id"]) for row in originals]
    final = report_materials.material_projection_page(pending[-1]["revision"], **opts)
    requests = [
        {
            "version_id": version,
            "material_id": versions[0],
            "url": url,
            "raw_sha256": row["raw_sha256"],
            "markdown_sha256": hashlib.sha256(md.encode()).hexdigest(),
            "members": versions,
            "standalone": False,
        }
        for version, url, row, md in zip(versions, urls, originals, markdown, strict=True)
    ]
    controls = [
        {**requests[1], "version_id": versions[2]},
        {**requests[2], "markdown_sha256": requests[1]["markdown_sha256"]},
    ]
    for target, first_seen in (("china", "2026-05-15"), ("overseas", "2026-10-15")):
        root = tmp_path / target
        target_db = postgres_url_for_path(root / "native")

        def factory():
            return Storage(target_db, data_root=root)

        def apply(events):
            return apply_material_projection(
                {"schema_version": 1, "target": target, "events": events}, storage_factory=factory
            )

        older = f"{first_seen}T16:00:00+00:00"
        _serve(target_db, root, PAGE, old, originals[0], older, markdown[0])
        apply(pending)
        for index in (1, 2):
            first = older if index == 1 else "2026-12-03T16:00:00+00:00"
            _serve(
                target_db, root, urls[index], raw[index], originals[index], first, markdown[index]
            )
        apply(final)
        with closing(factory()) as storage:
            rows, count = storage.query_files_with_catalog(material_view=True)
            assert count == 1 and rows[0]["material_first_seen"] == older
        confirmed = local_collection_target_worker.read_catalog_material_receipts(
            {"schema_version": 1, "target": target, "versions": requests + controls},
            storage_factory=factory,
        )["confirmed"]
        assert [(row["version_id"], row["first_seen"]) for row in confirmed] == [
            (version, older) for version in versions[1:]
        ]


def test_completed_catalog_reappearance_queues_the_existing_url_again():
    scope = catalog.Scope(ENTRY, r"^/reports/")
    snapshot = body(("/reports/again.pdf", "Report"), ("/reports/other.pdf", "Other"))
    absent = body(("/reports/other.pdf", "Other"))
    inventory = {}
    stamp = "2026-12-04T12:00:00+00:00"
    url = ENTRY + "again.pdf"
    catalog.finish_scope(inventory, scope, "a", stamp, entries(snapshot), [])
    for candidate in inventory["candidates"].values():
        candidate.update(state="captured", article_key="known")
    gone = catalog.finish_scope(inventory, scope, "b", stamp, entries(absent), [])
    assert not gone["changes"] and not catalog.catalog_candidates(inventory)
    current = catalog.finish_scope(inventory, scope, "c", stamp, entries(snapshot), [])
    assert [row["change"] for row in current["changes"]] == ["new_url"]
    (item,) = catalog.catalog_candidates(inventory)
    assert item["url"] == url
    assert item["discovery_metadata"]["catalog_lane"] == "changed"
    assert item["discovery_metadata"]["catalog_generation"] == "c"
    inventory["candidates"][url].update(state="captured", article_key="checked")
    assert catalog.finish_scope(inventory, scope, "c", stamp, entries(snapshot), []) == current
    assert not catalog.catalog_candidates(inventory)


def test_weekly_direct_receipt_counts_each_target_in_its_own_closed_utc_week():
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    observed = "2026-12-06T23:59:00+00:00"
    event = {
        "event": "intake",
        "lane": "changed",
        "material_id": "8",
        "version_id": "8",
        "url": ENTRY + "same.pdf",
        "raw_sha256": "a" * 64,
        "origin": {
            "run_id": "sun",
            "date_local": "2026-12-06",
            "site_id": "soa",
            "observed_at": observed,
        },
        "targets": {
            site: {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": site,
                "date_status": "pending",
                "first_seen": stamp,
                "first_seen_local_date": "2026-12-06",
            }
            for site, stamp in (("china", observed), ("overseas", "2026-12-07T00:01:00+00:00"))
        },
    }
    receipts = {
        ("2026-12-06", "soa"): {
            "catalog_runs": [
                {
                    "run_id": "sun",
                    "observed_at": observed,
                    "status": "complete",
                    "changes": [],
                    "observation_only": False,
                    "material_events": [event],
                }
            ]
        }
    }
    start = dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc)
    boundary = start + dt.timedelta(days=7)
    earlier = flow._catalog_week(dt.date(2026, 12, 6), receipts, utc_period=(start, boundary))
    later = flow._catalog_week(
        dt.date(2026, 12, 13), receipts, utc_period=(boundary, boundary + dt.timedelta(days=7))
    )
    assert list(earlier["targets"]["china"]["material_ids"]) == ["8"]
    assert not earlier["targets"]["overseas"]["material_ids"]
    assert list(later["targets"]["overseas"]["material_ids"]) == ["8"]
    assert not later["targets"]["china"]["material_ids"]
    assert not later["new_material_ids"] and not later["rounds"]
    (late,) = later["material_events"]
    assert late["run_id"] == "sun" and late["report_event"] == "late_confirmation"
    assert late["lane"] == "changed"


def test_iaba_direct_file_hash_belongs_to_the_file_and_parent_is_attribution():
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["iaba"]
    scope = next(item for item in runtime.SITE_SKILLS["iaba"][1] if item.source_url)
    page = {
        "url": scope.url,
        "content_type": "application/pdf",
        "sha256": "a" * 64,
        "artifact_path": "archived-pdf",
    }
    rows, links = runtime._catalog_parse_observation(site, scope, page, b"%PDF-1.4")
    assert not links
    (current,) = rows
    assert current["parent_url"] == page["url"] and current["version_hint"] == page["sha256"]
    assert current["attribution_url"] == scope.source_url
    before = {**current, "parent_url": scope.source_url}
    before.pop("attribution_url")
    inventory = {}
    catalog.finish_scope(inventory, scope, "old", "2026-12-02", [before], [page])
    assert (
        catalog.catalog_current_sources(inventory)[current["url"]][0]["parent_url"] == page["url"]
    )
    new = catalog.finish_scope(inventory, scope, "new", "2026-12-03", [current], [page])
    assert not new["changes"]
    assert inventory["scopes"][catalog.scope_key(scope)]["snapshots"]["old"]["entries"] == [before]


@pytest.mark.parametrize("case", ["registered-pdf", "registered-pdf-word", "docx", "extensionless"])
def test_existing_catalog_cache_retains_mime_without_changing_replayed_entries(
    tmp_path, monkeypatch, case
):
    import hashlib
    import io
    import json

    from docx import Document

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from tests.test_local_collection_runtime import _generated_text_pdf

    if case.startswith("registered-pdf"):
        site = runtime.SITES["iaba"]
        scope = next(
            scope
            for scope in runtime.SITE_SKILLS["iaba"][1]
            if scope.format == "file" and scope.source_url
        )
        url = scope.url
    else:
        url = f"https://documents.example/download{'.docx' if case == 'docx' else '?id=415'}"
        site = runtime.Site("format-fixture", "collect", (url,), ("documents.example",))
        scope = catalog.Scope(url, "", format="file", title="Archived research document")
    if case == "registered-pdf":
        mime, kind, raw = "application/pdf", "pdf", _generated_text_pdf()
        marker = "Actuarial public PDF extraction text."
    else:
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        kind = "docx"
        stream = io.BytesIO()
        marker = "Cached actuarial report retains its original admission conditions. " * 3
        document = Document()
        document.add_paragraph(marker)
        document.save(stream)
        raw = stream.getvalue()
    artifact = tmp_path / "archived-source"
    artifact.write_bytes(raw)
    page = {
        "url": url,
        "content_type": mime,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "artifact_path": str(artifact),
    }
    previous = {
        "url": url,
        "title": scope.title,
        "kind": "file",
        "version_hint": page["sha256"],
        "parent_url": url,
        "cached_original": page["artifact_path"],
        **({"attribution_url": scope.source_url} if scope.source_url else {}),
    }
    stored = json.loads(json.dumps({**page, "entries": [previous], "next_pages": []}))
    replay = dict(stored)
    entries, next_pages = runtime._catalog_parse_observation(site, scope, replay, raw)
    assert entries == stored["entries"] and next_pages == stored["next_pages"]
    assert replay["original_format"]["observed_type"] == kind

    inventory = {}
    catalog.finish_scope(inventory, scope, "old", "2026-12-12", stored["entries"], [stored])
    frontier = runtime._catalog_frontier(
        inventory, {}, catalog.catalog_current_sources(inventory), "2026-12-13"
    )
    [candidate] = frontier
    assert candidate["discovery_metadata"]["catalog_original"]["content_type"] == mime
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)

    class NoNetwork:
        def begin_site(self, budget):
            self.site_attempts = 0
            self.site_budget = budget

    state, site_state = {"articles": {}}, {}
    result = runtime._capture(
        site, state, NoNetwork(), tmp_path, site_state, initial_frontier=frontier
    )
    assert result["request_count"] == 0
    fetch = state["report_capture_rounds"][site_state["material_round"]]["fetches"][url]
    assert fetch["actual_type"] == kind and fetch["original_format"] == replay["original_format"]
    assert fetch["url"] == fetch["response_url"] == url
    assert fetch["observed_sha256"] == stored["sha256"]
    if case in {"registered-pdf", "docx"}:
        [record] = result["downloads"]
        assert fetch["status"] == "fetched" and record["content_type"] == "application/octet-stream"
        assert record["raw_sha256"] == stored["sha256"] and record["url"] == url
        assert record["original_format"] == replay["original_format"]
        assert marker.strip() in runtime._convert_article(record, tmp_path)
    else:
        assert not result["downloads"] and not state["articles"]
        assert fetch["status"] == "response_not_accepted"
        assert "non-document response" in fetch["rejection_error"]
        if case == "registered-pdf-word":
            assert fetch["original_format"]["declared_extension"] == ".pdf"
            assert fetch["rejection_reason"] == "declared_pdf_mismatch"
        else:
            assert fetch["original_format"]["declared_extension"] == ""
            assert "rejection_reason" not in fetch
    assert stored["entries"] == [previous]


@pytest.mark.parametrize("status", ["pending", "verified"])
def test_replay_catalog_returns_file_original_format_without_editing_archive(
    tmp_path, capsys, status
):
    import hashlib
    import io
    import json

    from docx import Document

    from ai_actuarial import local_collection_runtime as runtime
    from tests.test_report_materials import _pdf

    site = runtime.SITES["iaba"]
    scope = next(item for item in runtime.SITE_SKILLS["iaba"][1] if item.format == "file")
    archive = {}
    if status == "pending":
        stream = io.BytesIO()
        Document().save(stream)
        raw = stream.getvalue()
        observed = "docx"
    else:
        raw = _pdf(b"Offline IABA attachment")
        observed = "pdf"
    artifact = tmp_path / "original"
    artifact.write_bytes(raw)
    page = {
        "url": scope.url,
        "artifact_path": str(artifact),
        "content_type": "application/pdf",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    if status == "pending":
        archive["pending"] = {catalog.scope_key(scope): {"last_response": page}}
    else:
        parsed_entries, successors = runtime._catalog_parse_observation(
            site, scope, dict(page), raw
        )
        page.update(entries=parsed_entries, next_pages=successors)
        catalog.finish_scope(archive, scope, "old", "2026-12-12", parsed_entries, [page])
    state = tmp_path / "runtime-state.json"
    state.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sites": {site.site_id: {"catalog": archive}},
                "articles": {},
                "target_acks": {},
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_root": str(tmp_path),
                "state_root": str(tmp_path),
                "hub_connection_file": str(tmp_path / "unused"),
                "targets": {},
            }
        ),
        encoding="utf-8",
    )
    old_state = state.read_bytes()
    result = runtime.main(
        ["replay-catalog", "--site", site.site_id, "--config", str(config), "--json"]
    )
    assert result == 3  # The other registered scopes have no archived observation.
    report = json.loads(capsys.readouterr().out)
    assert report["schema_version"] == 1 and report["http_requests"] == 0
    [matched] = [row for row in report["scopes"] if row["scope_id"] == catalog.scope_key(scope)]
    assert matched["status"] == status
    if status == "pending":
        assert matched["raw_verified"] is True and matched["resume_url"] == scope.url
        evidence = matched["evidence"]
    else:
        assert matched["entries"] == matched["pages"] == 1 and not matched["changes"]
        [evidence] = matched["file_originals"]
    assert evidence["url"] == scope.url and evidence["sha256"] == page["sha256"]
    assert evidence["original_format"] == {
        "declared_content_type": "application/pdf",
        "declared_extension": ".pdf",
        "observed_type": observed,
        "conflict_reason": "declared_pdf_mismatch" if status == "pending" else "",
    }
    second = runtime.main(
        ["replay-catalog", "--site", site.site_id, "--config", str(config), "--json"]
    )
    assert second == result and json.loads(capsys.readouterr().out) == report
    assert state.read_bytes() == old_state
    assert artifact.read_bytes() == raw


def test_france_registrations_accept_the_official_high_document_number():
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["france"]
    direct = "https://www.institutdesactuaires.com/global/gene/link.php"
    expected = {f"{direct}?doc_id={number}&fg=1" for number in (2, 19, 100, 17512)}
    anchors = [(url, "Published original") for url in sorted(expected)]
    anchors.extend((f"{direct}?doc_id={number}&fg=1", "Navigation") for number in (0, 1))
    for scope in runtime.SITE_SKILLS["france"][1]:
        raw = ("<html><body>" + body(*anchors).decode() + "</body></html>").encode()
        rows, _ = runtime._catalog_parse_observation(site, scope, {"url": scope.url}, raw)
        assert {row["url"] for row in rows} == expected
        assert all(row["kind"] == "file" for row in rows)


def test_revalidation_cursor_bounds_retries_and_keeps_changed_work_first():
    from ai_actuarial import local_collection_runtime as runtime

    scope = catalog.Scope(ENTRY, r"^/reports/")
    a, b = ENTRY + "a.pdf", ENTRY + "b/"
    inventory = {}
    catalog.finish_scope(
        inventory, scope, "old", "2026-12-02", entries(body((a, "A"), (b, "B"))), []
    )
    for candidate in inventory["candidates"].values():
        candidate.update(state="captured", article_key="retained")
    current = catalog.catalog_current_sources(inventory)
    day = "2026-12-03"
    pending = catalog.catalog_revalidation(inventory, current, day)
    assert pending["url"] == a
    runtime._save_catalog_progress(inventory, {"queue": [pending]})
    assert catalog.catalog_revalidation(inventory, current, day)["url"] == a
    runtime._save_catalog_progress(inventory, {"queue": [{**pending, "last_error": "503"}]})
    assert inventory["candidates"][a]["article_key"] == "retained"
    assert catalog.catalog_revalidation(inventory, current, day) is None
    assert catalog.catalog_revalidation(inventory, {}, "2026-12-04") is None
    later = catalog.catalog_revalidation(inventory, current, "2026-12-04")
    assert later["url"] == b
    changed = {
        "url": ENTRY + "changed",
        "kind": "page",
        "discovery_metadata": {"catalog_lane": "changed"},
    }
    history = {
        "url": ENTRY + "history.pdf",
        "kind": "document",
        "discovery_metadata": {"catalog_lane": "history"},
    }
    queue = [history, later, changed]
    runtime._prioritize_pending_documents(runtime.SITES["soa"], queue, 0)
    assert queue == [changed, later, history]


def test_stopped_catalog_queues_proven_discovery_without_current_version_evidence(monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    scope = catalog.Scope(ENTRY, r"^/reports/")
    url = ENTRY + "saved.pdf"
    (row,) = entries(body((url, "Saved report")))
    stamp = "2026-12-03T12:00:00+00:00"
    inventory = {}
    catalog.finish_scope(inventory, scope, "first", stamp, [{**row, "parent_sha256": "d" * 64}], [])
    (work,) = catalog.catalog_candidates(inventory, {})
    assert work["referrer"] == ENTRY
    metadata = work["discovery_metadata"]
    assert metadata["catalog_prior_discovery"] == {
        "parent_url": ENTRY,
        "parent_sha256": "d" * 64,
        "scope_id": catalog.scope_key(scope),
        "run_id": "first",
    }
    assert "catalog_original" not in metadata and "catalog_scope_origin" not in metadata
    ingested = []
    monkeypatch.setattr(runtime, "ingest_live_article", lambda **fields: ingested.append(fields))
    runtime._ingest_live_capture(
        {"url": url, "site_id": "soa", "source_page_url": ENTRY, "discovery_metadata": metadata},
        {"data_root": "fixture"},
        None,
        b"%PDF-1.4",
        None,
    )
    assert ingested[0]["source_page_url"] == url
    (current,) = catalog.catalog_candidates(inventory)
    assert current["referrer"] == ENTRY
    assert "catalog_prior_discovery" not in current["discovery_metadata"]


def test_catalog_reuse_preserves_the_original_lane_and_adds_other_target_evidence():
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.local_weekly_publication import _snapshot_catalog_week

    flow = runtime._load_flow_module()
    for original_lane, reuse_lane in (("changed", "history"), ("history", "changed")):
        stamp = "2026-12-03T12:00:00+00:00"
        origin = {"run_id": "a", "site_id": "soa", "date_local": "2026-12-03", "observed_at": stamp}
        first = {
            "event": "intake",
            "origin_event": "intake",
            "origin": origin,
            "lane": original_lane,
            "url": ENTRY + "same.pdf",
            "raw_sha256": "f" * 64,
            "version_id": "3",
            "material_id": "3",
            "targets": {"china": {"status": "acknowledged", "receipt_id": "cn"}},
            "sources": [{"source_site": "soa"}],
        }
        next_event = {
            **first,
            "event": "reused",
            "lane": reuse_lane,
            "targets": {"overseas": {"status": "acknowledged", "receipt_id": "os"}},
            "sources": [{"source_site": "soa-ai-bulletin-focused"}],
        }
        inputs = {
            (date, site): {
                "catalog_runs": [
                    {
                        "run_id": run_id,
                        "status": "complete",
                        "observation_only": False,
                        "changes": [],
                        "material_events": [event],
                    }
                ]
            }
            for date, site, run_id, event in (
                ("2026-12-03", "soa", "a", first),
                ("2026-12-04", "soa-ai-bulletin-focused", "b", next_event),
                ("2026-12-05", "soa-ai-bulletin-focused", "c", next_event),
            )
        }
        week = _snapshot_catalog_week(flow._catalog_week(dt.date(2026, 12, 5), inputs))
        (event,) = week["material_events"]
        assert event["lane"] == original_lane and event["run_id"] == "a"
        assert week["new_material_ids"] == ["3"]
        assert {row["source_site"] for row in event["sources"]} == {
            "soa",
            "soa-ai-bulletin-focused",
        }
        assert {site: fact["receipt_id"] for site, fact in event["targets"].items()} == {
            "china": "cn",
            "overseas": "os",
        }


def test_first_confirmed_body_is_intake_after_an_earlier_pending_introduction(monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub

    state = {"articles": {}, "target_acks": {}}
    groups = {
        "1": {"role": "introduction", "material_id": None, "members": []},
        "2": {"role": "body", "material_id": "1", "members": ["1", "2"], "body_versions": ["2"]},
    }
    monkeypatch.setattr(runtime, "catalog_material_members", lambda *_: groups)
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})

    def add(version, letter):
        key = runtime._file_key(ENTRY + version, letter * 64)
        item = {
            "url": ENTRY + version,
            "raw_sha256": letter * 64,
            "hub_version": {"content_version_id": int(version), "markdown_sha256": "d" * 64},
            "catalog_material_origin": {"run_id": letter * 64, "new_version": version},
        }
        state["articles"][key] = item
        return item

    def describe(item, round_id):
        return runtime._catalog_material_events(
            state,
            {},
            {"downloads": [item]},
            {},
            {},
            None,
            preview=False,
            current_run_id=round_id * 64,
        )[0]

    intro = add("1", "a")
    prior = describe(intro, "a")
    assert prior["event"] == "identity_pending" and prior["material_id"] is None
    pdf = add("2", "b")
    groups["1"].update(material_id="1", members=["1", "2"], body_versions=["2"])
    first = describe(pdf, "b")
    assert first["event"] == "intake" and first["material_id"] == "1"
    later_intro = describe(intro, "b")
    assert later_intro["event"] == "reused" and later_intro["origin"]["run_id"] == "a" * 64
    retry = describe(pdf, "c")
    assert retry["event"] == "reused" and retry["origin_event"] == "intake"
    second_intro = add("3", "c")
    groups["3"] = {**groups["1"], "members": ["1", "2", "3"]}
    assert describe(second_intro, "c")["event"] == "supplement"


def test_followup_only_stamps_new_confirmation_and_keeps_its_original_period(tmp_path, monkeypatch):
    from copy import deepcopy

    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    version = "42"
    raw = "b" * 64
    origin = {
        "run_id": "a" * 64,
        "site_id": "soa",
        "date_local": "2026-12-02",
        "observed_at": "2026-12-02T11:00:00+00:00",
    }
    ack = {
        "status": "acknowledged",
        "material_status": "pending",
        "date_status": "pending",
        "ready_pending": True,
    }
    original = {
        "url": ENTRY + "body.pdf",
        "version_id": version,
        "raw_sha256": raw,
        "material_id": version,
        "event": "intake",
        "origin_event": "intake",
        "origin": origin,
        "original_publication": {},
        "targets": {"china": ack, "overseas": deepcopy(ack)},
    }
    key = runtime._file_key(original["url"], raw)
    state = {"articles": {key: original}, "catalog_material_pending": {key: deepcopy(original)}}
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    real_datetime = dt.datetime

    class FakeClock(real_datetime):
        stamp = "2026-12-10T11:00:00+00:00"

        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromisoformat(cls.stamp).astimezone(tz)

    monkeypatch.setattr(runtime.dt, "datetime", FakeClock)
    current = deepcopy(original)
    monkeypatch.setattr(runtime, "_catalog_material_events", lambda *_, **__: [deepcopy(current)])
    week_end = dt.date(2026, 12, 13)

    def settle(day=week_end):
        runtime._publish_catalog_followups(state, {"state_root": str(tmp_path)}, None)
        report = flow._catalog_week(
            day, {}, followups=flow.read_catalog_followups(tmp_path / "receipts")
        )
        return report["material_events"][0]

    current["targets"]["china"]["readback_status"] = "retry"
    current["targets"]["overseas"]["readback_status"] = "retry"
    failed = settle()
    assert failed["report_event"] == "confirmation_pending" and failed["confirmation_times"] == {}
    FakeClock.stamp = "2026-12-11T11:00:00+00:00"
    current["targets"]["china"] = {
        **ack,
        "material_status": "confirmed",
        "first_seen": "2026-12-09T14:00:00+00:00",
        "first_seen_local_date": "2026-12-09",
        "timing": "other",
        "receipt_id": "china:42",
    }
    success = settle()
    assert success["report_event"] == "late_confirmation" and success["run_id"] == origin["run_id"]
    assert success["confirmation_times"] == {"china.material": FakeClock.stamp}
    assert settle()["confirmation_times"] == success["confirmation_times"]
    FakeClock.stamp = "2026-12-17T11:00:00+00:00"
    current["targets"]["china"]["readback_status"] = "retry"
    retried = settle(dt.date(2026, 12, 20))
    assert retried["report_event"] == "confirmation_pending"
    assert retried["confirmation_times"] == success["confirmation_times"]
    assert retried["targets"]["china"]["material_status"] == "confirmed"
    assert settle()["report_event"] == "late_confirmation"
    legacy = {key: value for key, value in retried.items() if key != "confirmation_times"}
    day = origin["date_local"]
    old_round = {**origin, "material_events": [original]}
    legacy_retry = flow._catalog_week(
        dt.date(2026, 12, 20),
        {(day, origin["site_id"]): {"catalog_runs": [old_round]}},
        followups={"old-material": legacy},
    )
    assert legacy_retry["material_events"][0]["report_event"] == "confirmation_pending"
    current["targets"]["china"]["ready_pending"] = False
    assert settle(dt.date(2026, 12, 20))["confirmation_times"]["china.ready"] == FakeClock.stamp
    ready_at = FakeClock.stamp
    FakeClock.stamp = "2026-12-19T11:00:00+00:00"
    current["targets"]["china"].update(
        date_status="verified", verified_publication_date="2026-12-01"
    )
    with_date = settle(dt.date(2026, 12, 20))["confirmation_times"]
    assert (
        with_date["china.publication"] == FakeClock.stamp and with_date["china.ready"] == ready_at
    )


def test_catalog_counts_exact_target_first_seen_independently_of_hub_events():
    from copy import deepcopy

    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 9)
    stamp = f"{day}T12:00:00+00:00"
    origin = {
        "run_id": "d" * 64,
        "date_local": day.isoformat(),
        "site_id": "italy",
        "observed_at": stamp,
    }
    fresh = {
        "status": "acknowledged",
        "material_status": "confirmed",
        "date_status": "verified",
        "first_seen": stamp,
        "first_seen_local_date": day.isoformat(),
        "verified_publication_date": "2019-11-06",
        "timing": "backfill",
    }
    early = {
        **fresh,
        "first_seen": "2026-11-27T12:00:00+00:00",
        "first_seen_local_date": "2026-11-27",
    }
    supplement = {
        "event": "supplement",
        "origin": origin,
        "material_id": "50",
        "version_id": "51",
        "url": ENTRY + "introduction/",
        "relationship_status": "related",
        "targets": {
            "china": {**early, "receipt_id": "china:51"},
            "overseas": {**fresh, "receipt_id": "overseas:51"},
        },
    }
    body = {**supplement, "event": "intake", "version_id": "50", "url": ENTRY + "body.pdf"}

    def week(rows, *, end=day, followups=None):
        run = {
            **origin,
            "status": "complete",
            "observation_only": False,
            "changes": [],
            "material_events": rows,
        }
        return flow._catalog_week(
            end, {(day.isoformat(), "italy"): {"catalog_runs": [run]}}, followups=followups
        )

    missing_hub_event = week([supplement])
    assert missing_hub_event["new_material_ids"] == []
    assert missing_hub_event["supplement_versions"] == ["51"]
    assert missing_hub_event["targets"]["china"]["material_ids"] == {}
    assert missing_hub_event["targets"]["overseas"]["material_ids"] == {
        "50": {"timing": "backfill", "receipt_id": "overseas:51"}
    }
    with_body = week([body, supplement])
    assert with_body["new_material_ids"] == ["50"]
    assert with_body["targets"]["overseas"]["timing"] == {"backfill": 1}
    old = deepcopy(supplement)
    old["targets"]["overseas"].update(early)
    assert not week([old])["targets"]["overseas"]["material_ids"]
    pending_date = deepcopy(supplement)
    pending_date["targets"]["overseas"].update(
        date_status="pending", verified_publication_date=None
    )
    assert week([pending_date])["targets"]["overseas"]["timing"] == {"other": 1}
    pending_date["targets"]["overseas"]["material_status"] = "pending"
    assert not week([pending_date])["targets"]["overseas"]["material_ids"]
    conflict = {**supplement, "relationship_status": "pending"}
    assert not week([conflict])["targets"]["overseas"]["material_ids"]
    later = week(
        [],
        end=day + dt.timedelta(days=7),
        followups={
            "replayed": {
                **supplement,
                "followup_at": "2026-12-16T12:00:00+00:00",
                "confirmation_times": {},
            }
        },
    )
    assert not later["new_material_ids"] and not later["supplement_versions"]
    assert not later["targets"]["overseas"]["material_ids"]


def _write_iaba_intake_receipt(
    runtime,
    root,
    run_id,
    observed,
    events,
    acknowledgement_counts,
    *,
    target_outcomes=None,
    date_local=None,
    site_id="iaba",
):
    scopes = [
        {
            "scope_id": catalog.scope_key(scope),
            "url": scope.url,
            "status": "complete",
            "snapshot_id": run_id,
            "observation_run_id": run_id,
            "observation_owner": site_id,
            "page_count": 1,
            "entry_count": 1,
        }
        for scope in runtime.SITE_SKILLS[site_id][1]
    ]
    run = {
        "site_id": site_id,
        "run_id": run_id,
        "date_local": date_local or observed[:10],
        "observed_at": observed,
        "status": "complete",
        "observation_only": False,
        "changes": [],
        "scopes": scopes,
        "request_count": 2,
        "request_limit": 30,
        "request_breakdown": {"page": 2},
        "history_remaining": 0,
        "material_events": events,
    }
    stages = {
        stage: runtime._receipt_stage("succeeded", count=int(stage != "duplicates"))
        for stage in runtime._load_flow_module().COUNT_STAGES
    }
    stages["catalog"] = runtime._receipt_stage("succeeded")
    for target, count in acknowledgement_counts.items():
        stages[f"{target}_ack"] = {
            "status": "succeeded",
            "acknowledged": count,
            "pending": 0,
            "failed": 0,
            "ready_status": "succeeded",
        }
    telemetry = {
        "targets": {
            target: {
                "acknowledged_ids": [f"{target}:1"],
                "ready_ids": [f"{target}:1"],
                "ready_status": "succeeded",
            }
            for target, count in acknowledgement_counts.items()
            if count
        }
    }
    if target_outcomes:
        for target, outcome in target_outcomes.items():
            stages[f"{target}_ack"] = runtime._ack_stage(outcome)
            telemetry["targets"][target] = {
                key: outcome[key] for key in ("acknowledged_ids", "ready_ids", "ready_status")
            }
    return runtime._write_receipt(
        root, run["date_local"], site_id, stages, [], None, telemetry, catalog_run=run
    )


def _iaba_matched_report(flow, root, receipt, **options):
    day = dt.date.fromisoformat(receipt["date_local"])
    manifest = flow._normalize_runtime_output(
        {"schema_version": 1, "date_local": day.isoformat(), "runs": [receipt]},
        day,
        root / "run-daily.json",
    )
    report = flow.make_report(day, flow.read_receipts(root), runtime_output=manifest, **options)
    assert report["coverage"]["runtime_attempts_with_receipts"] == ["iaba"]
    return report


@pytest.mark.parametrize("known", [False, True])
def test_day_marks_missing_planned_collection_receipts_without_implying_attempts(tmp_path, known):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    no_receipts = flow.make_report(day, {})["material_intake"]
    assert no_receipts["status"] == "not_recorded"
    assert "has_unrecorded" not in no_receipts
    stamp = f"{day}T11:02:00+00:00"
    event = {
        "event": "intake",
        "url": "https://www.blackactuaries.org/public-meeting.pdf",
        "version_id": "1",
        "raw_sha256": "c" * 64,
        "material_id": "1",
        "relationship_status": "standalone",
        "targets": {
            "china": {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": "china:1",
                "first_seen": stamp,
                "first_seen_local_date": str(day),
            },
        },
    }
    receipt = _write_iaba_intake_receipt(
        runtime,
        tmp_path,
        "a" * 64,
        f"{day}T11:00:00+00:00",
        [event] if known else [],
        {"china": int(known), "overseas": 0},
    )
    loaded = flow.read_receipts(tmp_path)
    report = flow.make_report(day, loaded)
    planned_collect = {
        row["site_id"] for row in report["plan"]["items"] if row["action"] == "collect"
    }
    assert len(planned_collect) == 6 and "iaba" in planned_collect
    assert report["coverage"]["actual_receipt_sites"] == ["iaba"]
    assert report["coverage"]["runtime_attempt_sites"] is None
    for row in report["site_statuses"]:
        if row["site_id"] in planned_collect - {"iaba"}:
            assert (row["state"], row["attempt_count"], row["failure_stages"]) == ("not_run", 0, [])
    summary = report["material_intake"]
    assert summary["status"] == "partial"
    assert summary["target_intake_status"] == {"china": "partial", "overseas": "partial"}
    source = summary["sites"]["iaba"]
    assert source["target_intake_status"] == {"china": "complete", "overseas": "complete"}
    assert source["targets"] == summary["targets"]
    assert summary["targets"]["china"]["other"] == int(known)
    assert sum(summary["targets"]["overseas"].values()) == 0
    assert "国内部分首次收录未记录" in flow._material_intake_text(summary, "zh")
    assert "Overseas first intake partly unrecorded" in flow._material_intake_text(summary, "en")
    if known:
        assert "China first intake: 1" in flow._material_intake_text(summary, "en")
    matched = _iaba_matched_report(flow, tmp_path, receipt)
    assert matched["material_intake"]["status"] == "complete"
    assert summary["events"] == matched["material_intake"]["events"]
    assert report["stages"] == matched["stages"]
    assert report["telemetry"]["targets"] == matched["telemetry"]["targets"]


@pytest.mark.parametrize(
    ("day_text", "noncollecting"),
    [
        ("2026-12-06", set()),
        ("2026-11-22", {"eaa"}),
        ("2026-11-23", {"istituto-italiano-degli-attuari"}),
    ],
)
def test_daily_complete_collect_receipts_ignore_historical_monitor_and_hold(
    tmp_path, day_text, noncollecting
):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date.fromisoformat(day_text)
    plan = flow.make_plan(day)
    assert {row["site_id"] for row in plan["items"] if row["action"] != "collect"} == noncollecting
    for index, item in enumerate(plan["items"], 1):
        if item["action"] == "collect":
            _write_iaba_intake_receipt(
                runtime,
                tmp_path,
                f"{index:064x}",
                f"{day}T11:00:00+00:00",
                [],
                {"china": 0, "overseas": 0},
                site_id=item["site_id"],
            )
    report = flow.make_report(day, flow.read_receipts(tmp_path))
    summary = report["material_intake"]
    assert summary["status"] == "complete"
    assert summary["target_intake_status"] == {"china": "complete", "overseas": "complete"}
    assert "has_unrecorded" not in summary
    assert not (noncollecting & set(report["coverage"]["actual_receipt_sites"]))


@pytest.mark.parametrize("iaba_action", ["observe_only", "legacy_monitor"])
def test_daily_planned_collection_stays_unrecorded_with_only_observation(
    tmp_path, monkeypatch, capsys, iaba_action
):
    import hashlib
    import json
    import subprocess
    import sys
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    root = tmp_path / "receipts"
    stamp = f"{day}T11:02:00+00:00"
    url, raw, markdown = (
        "https://actuaries.org/paper/fixture/",
        b"<main>Research</main>",
        "Research",
    )
    sha = hashlib.sha256(raw).hexdigest()
    request = runtime._catalog_readback_request(
        {
            "version_id": "1",
            "material_id": "1",
            "url": url,
            "raw_sha256": sha,
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "members": ["1"],
            "standalone": True,
        }
    )
    targets = {}
    for target in ("china", "overseas"):
        target_root = tmp_path / target
        db = postgres_url_for_path(target_root / "site")

        def storage():
            return Storage(db, data_root=target_root)

        with closing(storage()) as store:
            _write_original(
                store,
                url,
                raw,
                {"content_version_id": 1, "raw_sha256": sha},
                stamp,
                markdown=markdown,
            )
        [confirmed] = worker.read_catalog_material_receipts(
            {"schema_version": 1, "target": target, "versions": [request]}, storage_factory=storage
        )["confirmed"]
        assert (confirmed["material_id"], confirmed["first_seen"]) == ("1", stamp)
        targets[target] = {
            "status": "acknowledged",
            "material_status": "confirmed",
            "receipt_id": f"{target}:1",
            "first_seen": confirmed["first_seen"],
            "first_seen_local_date": str(day),
        }
    event = {
        "event": "intake",
        "url": url,
        "version_id": "1",
        "raw_sha256": sha,
        "material_id": "1",
        "relationship_status": "standalone",
        "targets": targets,
    }
    plan = flow.make_plan(day)["items"]
    assert len(plan) == 6 and all(item["action"] == "collect" for item in plan)
    assert {item["site_id"] for item in plan} >= {"iaa", "iaba"}
    for index, item in enumerate(plan, 1):
        site_id = item["site_id"]
        if site_id != "iaba":
            receipt = _write_iaba_intake_receipt(
                runtime,
                root,
                f"{index:064x}",
                f"{day}T11:00:00+00:00",
                [event] if site_id == "iaa" else [],
                dict.fromkeys(targets, int(site_id == "iaa")),
                site_id=site_id,
            )
            if site_id == "iaa":
                manifest = tmp_path / "run-daily.json"
                manifest.write_text(
                    json.dumps({"schema_version": 1, "date_local": str(day), "runs": [receipt]}),
                    encoding="utf-8",
                )

    def report(*options, output_format="json"):
        output = subprocess.check_output(
            [
                sys.executable,
                "-X",
                "utf8",
                str(runtime.FLOW_SCRIPT),
                "report",
                "--date",
                str(day),
                "--receipts",
                str(root),
                "--format",
                output_format,
                *options,
            ],
            encoding="utf-8",
        )
        return json.loads(output) if output_format == "json" else output

    before = report()
    assert before["material_intake"]["status"] == "partial"
    count = dict.fromkeys(targets, {"new": 0, "backfill": 0, "other": 1})
    assert before["material_intake"]["targets"] == count
    before_matched = report("--runtime-output", str(manifest))["material_intake"]
    assert before_matched["status"] == "complete"
    if iaba_action == "observe_only":
        scopes = runtime.SITE_SKILLS["iaba"][1]
        responses = {
            scope.url: (
                (
                    b"%PDF-1.4\nIsolated IABA catalog fixture\n",
                    {"content-type": "application/pdf"},
                )
                if scope.format == "file"
                else (
                    (
                        b'<main id="content"><a href="/voices-of-iaba/when-numbers-meet-impact-2/">Read More</a></main>'
                        if scope.url.endswith("/voices-of-iaba/")
                        else b'<main id="content"><a href="/events/2027-annual-meeting/">Annual Meeting</a></main>'
                    ),
                    {"content-type": "text/html"},
                )
            )
            for scope in scopes
        }
        requested = []

        def replay(crawler, requested_url, **_options):
            crawler._account_http(requested_url)
            requested.append(requested_url)
            data, headers = responses[requested_url]
            return data, headers, requested_url

        config = tmp_path / "config.json"
        config.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "state_root": str(tmp_path),
                    "data_root": str(tmp_path / "data"),
                    "hub_connection_file": str(tmp_path / "unused"),
                    "targets": {},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
        monkeypatch.setattr(runtime._BudgetCrawler, "_request", replay)
        assert (
            runtime.main(
                [
                    "run-site",
                    "--site",
                    "iaba",
                    "--date",
                    str(day),
                    "--observe-only",
                    "--config",
                    str(config),
                    "--json",
                ]
            )
            == 0
        )
        receipt = json.loads(capsys.readouterr().out)
        assert len(requested) == len(scopes)
        assert set(requested) == set(responses)
        [run] = receipt["catalog_runs"]
        assert run["status"] == "complete" and run["observation_only"]
        assert "material_events" not in run
        assert set(receipt["stages"]) == {"catalog"}
    else:
        receipt = runtime._write_receipt(
            root, str(day), "iaba", {"monitor": runtime._receipt_stage("succeeded")}, [], None
        )
        assert set(receipt["stages"]) == {"monitor"}

    path = root / str(day) / "iaba.json"
    stored = path.read_bytes()
    after = report()
    assert after["material_intake"]["sites"]["iaba"]["status"] == "not_recorded"
    assert after["material_intake"]["targets"] == count
    assert after["material_intake"]["status"] == "partial"
    assert after["material_intake"]["target_intake_status"] == dict.fromkeys(targets, "partial")
    assert after["material_intake"]["has_unrecorded"] is True
    for stage in flow.COUNT_STAGES:
        assert (
            after["stages"][stage]["run_observation_sum"]
            == before["stages"][stage]["run_observation_sum"]
        )
    for target in targets:
        after_target = after["telemetry"]["targets"][target]
        before_target = before["telemetry"]["targets"][target]
        assert (
            after_target["acknowledged_exact_unique_count"]
            == before_target["acknowledged_exact_unique_count"]
            == 1
        )
        assert (
            after_target["ready_confirmed_exact_unique_count"]
            == before_target["ready_confirmed_exact_unique_count"]
            == 1
        )
    [site_status] = [row for row in after["site_statuses"] if row["site_id"] == "iaba"]
    assert not site_status["failure_stages"]
    assert report("--runtime-output", str(manifest))["material_intake"] == before_matched
    assert "国内部分首次收录未记录" in report("--language", "zh", output_format="markdown")
    assert "Overseas first intake partly unrecorded" in report(
        "--language", "en", output_format="markdown"
    )
    assert path.read_bytes() == stored

    formal = _write_iaba_intake_receipt(
        runtime, root, "f" * 64, f"{day}T12:00:00+00:00", [], dict.fromkeys(targets, 0)
    )
    assert formal["attempt_count"] == 2
    complete = report()["material_intake"]
    assert complete["status"] == complete["sites"]["iaba"]["status"] == "complete"
    assert complete["targets"] == count
    assert "has_unrecorded" not in complete


def test_daily_report_flags_exact_collection_without_catalog_ledger(tmp_path, monkeypatch):
    import hashlib
    import json
    import subprocess
    import sys
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    root = tmp_path / "receipts"
    observed = f"{day}T14:00:00+00:00"
    first_seen = f"{day}T14:02:00+00:00"
    exact_seen = {"china": f"{day}T19:05:00+00:00", "overseas": f"{day}T19:05:03+00:00"}
    dbs = {target: postgres_url_for_path(tmp_path / target / "site") for target in exact_seen}

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    def original(number):
        url = f"https://www.blackactuaries.org/public-meeting-{number}.pdf"
        raw = f"%PDF-1.4\npublic meeting {number}\n".encode()
        markdown = f"AI research {number}"
        sha = hashlib.sha256(raw).hexdigest()
        artifact = tmp_path / f"public-meeting-{number}.pdf"
        artifact.write_bytes(raw)
        return raw, {
            "url": url,
            "raw_sha256": sha,
            "content_version_id": number,
            "markdown_text_variant_id": number,
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "markdown": markdown,
            "bilingual_metadata": {},
            "categories": [],
            "date_facts": {},
            "ai_candidate": True,
            "blob_availability": "present",
            "title": f"Public meeting {number}",
            "artifact_path": str(artifact),
            "source_page_url": url,
            "content_type": "application/pdf",
        }

    first_raw, first = original(1)
    for target in dbs:
        with closing(storage(target)) as store:
            _write_original(
                store, first["url"], first_raw, first, first_seen, markdown=first["markdown"]
            )
    event = {
        "event": "intake",
        "url": first["url"],
        "version_id": "1",
        "raw_sha256": first["raw_sha256"],
        "material_id": "1",
        "relationship_status": "standalone",
        "targets": {
            target: {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": f"{target}:1",
                "first_seen": first_seen,
                "first_seen_local_date": str(day),
            }
            for target in dbs
        },
    }
    for index, item in enumerate(flow.make_plan(day)["items"], 1):
        assert item["action"] == "collect"
        site_id = item["site_id"]
        receipt = _write_iaba_intake_receipt(
            runtime,
            root,
            f"{index:064x}",
            observed,
            [event] if site_id == "iaba" else [],
            dict.fromkeys(dbs, int(site_id == "iaba")),
            site_id=site_id,
        )
        if site_id == "iaba":
            manifest = tmp_path / "run-daily.json"
            manifest.write_text(
                json.dumps({"schema_version": 1, "date_local": str(day), "runs": [receipt]}),
                encoding="utf-8",
            )

    def report_cli(*options, format="json"):
        output = subprocess.check_output(
            [
                sys.executable,
                "-X",
                "utf8",
                str(runtime.FLOW_SCRIPT),
                "report",
                "--date",
                str(day),
                "--receipts",
                str(root),
                "--format",
                format,
                *options,
            ],
            encoding="utf-8",
        )
        return json.loads(output) if format == "json" else output

    before = report_cli()
    before_matched = report_cli("--runtime-output", str(manifest))["material_intake"]
    assert before["material_intake"]["status"] == "complete"
    assert before_matched["period"] == "current_run"
    assert before_matched["status"] == "complete"
    assert before_matched["events"] == before["material_intake"]["events"]
    assert before["material_intake"]["target_intake_status"] == dict.fromkeys(dbs, "complete")
    assert before["material_intake"]["targets"] == {
        target: {"new": 0, "backfill": 0, "other": 1} for target in dbs
    }
    exact_raw, exact = original(2)
    state_path = tmp_path / "state.json"
    state = runtime._load_state(state_path)
    config = {
        "state_root": str(tmp_path),
        "data_root": str(tmp_path),
        "targets": {target: {"host": target} for target in dbs},
    }

    def capture(_site, state, *_args, initial_frontier, **_options):
        [requested] = initial_frontier
        assert requested["url"] == exact["url"]
        assert requested["discovery_metadata"] == {"operator_exact_url": True}
        article = {
            **exact,
            "site_id": "iaba",
            "stage": "downloaded",
            "discovery_sites": ["iaba"],
            "detected_kind": "pdf",
        }
        state["articles"][runtime._file_key(exact["url"], exact["raw_sha256"])] = article
        return {
            "downloads": [article],
            "errors": [],
            "request_count": 1,
            "budget_exhausted": False,
            "frontier_remaining": 0,
        }

    def send(_config, target, items, *_args, **_options):
        [item] = items
        assert (item["url"], item["content_version_id"], item["raw_sha256"]) == (
            exact["url"],
            2,
            exact["raw_sha256"],
        )
        with closing(storage(target)) as store:
            _write_original(
                store,
                exact["url"],
                exact_raw,
                exact,
                exact_seen[target],
                markdown=exact["markdown"],
            )
        return {
            "ready_status": "succeeded",
            "acknowledgements": [
                {
                    "content_version_id": 2,
                    "raw_sha256": exact["raw_sha256"],
                    "status": "written",
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                    "first_seen": exact_seen[target],
                }
            ],
        }

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(runtime, "_capture", capture)
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_: None)
    monkeypatch.setattr(runtime, "_prepare_hub_article", lambda *a, **kw: (exact, True, True))
    monkeypatch.setattr(runtime, "_stream_target", send)
    monkeypatch.setattr(runtime, "_persist_report_observations", lambda *_: 0)
    monkeypatch.setattr(runtime, "_sync_report_materials", lambda *_: {})
    monkeypatch.setattr(runtime, "_sync_original_dates", lambda *_: {})
    monkeypatch.setattr(runtime, "_queue_source_portal_annotation_changes", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "_sync_source_portals", lambda *a, **kw: {})

    receipt = runtime._run_site("iaba", str(day), config, state, None, exact_url=exact["url"])
    assert receipt["attempt_count"] == 2 and len(receipt["catalog_runs"]) == 1
    assert receipt["stages"]["downloaded"]["count"] == 2
    for target in dbs:
        assert receipt["stages"][f"{target}_ack"]["acknowledged"] == 2
        assert len(receipt["telemetry"]["targets"][target]["ready_ids"]) == 2
        request = runtime._catalog_readback_request(
            {**exact, "version_id": "2", "material_id": "2", "members": ["2"], "standalone": True}
        )
        readback = worker.read_catalog_material_receipts(
            {
                "schema_version": 1,
                "operation": "read_catalog_material_receipts",
                "target": target,
                "versions": [request],
            },
            storage_factory=lambda: storage(target),
        )
        [verified] = readback["confirmed"]
        assert (verified["material_id"], verified["first_seen"]) == ("2", exact_seen[target])

    receipt_path = root / str(day) / "iaba.json"
    stored = receipt_path.read_bytes()
    after = report_cli()
    summary = after["material_intake"]
    for totals in (summary, summary["sites"]["iaba"]):
        assert totals["status"] == "partial"
        assert totals["has_unrecorded"] is True
        assert totals["target_intake_status"] == dict.fromkeys(dbs, "partial")
        assert totals["targets"] == before["material_intake"]["targets"]
    assert summary["events"] == before["material_intake"]["events"]
    assert after["stages"]["downloaded"]["run_observation_sum"] == (
        before["stages"]["downloaded"]["run_observation_sum"] + 1
    )
    for target in dbs:
        assert after["telemetry"]["targets"][target]["ready_confirmed_exact_unique_count"] == 2
    assert "国内部分首次收录未记录" in report_cli("--language", "zh", format="markdown")
    assert "Overseas first intake partly unrecorded" in report_cli(
        "--language", "en", format="markdown"
    )
    assert receipt_path.read_bytes() == stored

    latest = _write_iaba_intake_receipt(
        runtime,
        root,
        "b" * 64,
        f"{day}T20:00:00+00:00",
        [],
        dict.fromkeys(dbs, 0),
    )
    assert latest["attempt_count"] == 3 and len(latest["catalog_runs"]) == 2
    manifest.write_text(
        json.dumps({"schema_version": 1, "date_local": str(day), "runs": [latest]}),
        encoding="utf-8",
    )
    assert report_cli()["material_intake"]["status"] == "partial"
    matched = report_cli("--runtime-output", str(manifest))["material_intake"]
    assert matched["period"] == "current_run"
    assert matched["status"] == "complete"
    assert matched["events"] == {"china": [], "overseas": []}


def test_daily_report_counts_retained_monitor_and_observation_as_accounted_attempts(tmp_path):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    for _ in range(2):
        runtime._write_receipt(
            tmp_path, str(day), "iaba", {"monitor": runtime._receipt_stage("succeeded")}, [], None
        )
    for index, item in enumerate(flow.make_plan(day)["items"], 1):
        receipt = _write_iaba_intake_receipt(
            runtime,
            tmp_path,
            f"{index:064x}",
            f"{day}T11:00:00+00:00",
            [],
            {"china": 0, "overseas": 0},
            site_id=item["site_id"],
        )
        if item["site_id"] == "iaba":
            [collected] = receipt["catalog_runs"]

    def write_observation(run_id, stamp):
        run = {key: value for key, value in collected.items() if key != "material_events"}
        run.update(run_id=run_id, observed_at=stamp, observation_only=True)
        run["scopes"] = [
            {**scope, "snapshot_id": run_id, "observation_run_id": run_id}
            for scope in collected["scopes"]
        ]
        return runtime._write_receipt(
            tmp_path,
            str(day),
            "iaba",
            {"catalog": runtime._receipt_stage("succeeded")},
            [],
            None,
            catalog_run=run,
        )

    recorded = write_observation("a" * 64, f"{day}T13:00:00+00:00")
    assert recorded == write_observation("a" * 64, f"{day}T13:00:00+00:00")
    assert recorded["legacy_monitor"]["attempt_count"] == 2
    assert recorded["attempt_count"] == 4
    assert len(recorded["catalog_runs"]) == 2
    assert "material_events" not in recorded["catalog_runs"][-1]
    summary = flow.make_report(day, flow.read_receipts(tmp_path))["material_intake"]
    assert summary["status"] == summary["sites"]["iaba"]["status"] == "complete"
    assert "has_unrecorded" not in summary
    assert summary["target_intake_status"] == {"china": "complete", "overseas": "complete"}


@pytest.mark.parametrize("known", [False, True])
def test_same_run_missing_receipt_marks_report_totals_incomplete(tmp_path, known):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    stamp = f"{day}T11:02:00+00:00"
    event = {
        "event": "intake",
        "url": "https://www.blackactuaries.org/public-meeting.pdf",
        "version_id": "1",
        "raw_sha256": "c" * 64,
        "material_id": "1",
        "relationship_status": "standalone",
        "targets": {
            "china": {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": "china:1",
                "first_seen": stamp,
                "first_seen_local_date": str(day),
            }
        },
    }
    rc = _write_iaba_intake_receipt(
        runtime,
        tmp_path,
        "a" * 64,
        f"{day}T11:00:00+00:00",
        [event] if known else [],
        {"china": int(known)},
    )
    manifest = flow._normalize_runtime_output(
        {
            "schema_version": 1,
            "date_local": str(day),
            "runs": [
                rc,
                {"site_id": "eaa", "error": "RuntimeError: before writing receipt"},
            ],
        },
        day,
        tmp_path / "run-daily.json",
    )
    loaded = flow.read_receipts(tmp_path)
    report = flow.make_report(day, loaded, runtime_output=manifest)
    assert report["coverage"]["runtime_attempts_without_receipts"] == ["eaa"]
    summary = report["material_intake"]
    assert summary["status"] == "partial"
    assert summary["target_intake_status"] == {"china": "partial", "overseas": "partial"}
    assert summary["sites"]["iaba"]["status"] == "complete"
    assert summary["sites"]["eaa"]["status"] == "not_recorded"
    assert summary["targets"]["china"]["other"] == int(known)
    original = flow.make_report(day, loaded)
    assert report["stages"] == original["stages"]
    assert report["telemetry"]["targets"] == original["telemetry"]["targets"]
    headline_en = next(
        line
        for line in flow.render_markdown(report, "en").splitlines()
        if "China first intake" in line
    )
    headline_zh = next(
        line
        for line in flow.render_markdown(report, "zh").splitlines()
        if "国内" in line and "部分首次收录未记录" in line
    )
    assert "Overseas first intake partly unrecorded" in headline_en
    assert "国内部分首次收录未记录" in headline_zh
    assert ("China first intake: 1" in headline_en) == known
    assert "Overseas first intake: 0" not in headline_en


@pytest.mark.parametrize("known_run", [False, True])
def test_source_card_counts_only_firsts_with_exact_run_evidence_on_both_sites(
    tmp_path, monkeypatch, known_run
):
    import hashlib
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    flow = runtime._load_flow_module()
    day, next_day = dt.date(2026, 12, 6), dt.date(2026, 12, 7)
    observed, executed = f"{day}T19:00:00+00:00", f"{next_day}T14:00:00+00:00"
    seen, received = f"{next_day}T15:00:00+00:00", f"{next_day}T15:30:00+00:00"
    run_a, run_b = "a" * 64, "b" * 64
    url = "https://www.blackactuaries.org/public-meeting.pdf"
    raw, markdown = b"%PDF-1.4\npublic fixture\n", "AI research"
    sha = hashlib.sha256(raw).hexdigest()
    row = {
        "event": "intake",
        "url": url,
        "version_id": "1",
        "raw_sha256": sha,
        "material_id": "1",
        "relationship_status": "standalone",
        "standalone": True,
        "members": ["1"],
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "origin": {
            "run_id": run_a,
            "site_id": "iaba",
            "date_local": str(day),
            "observed_at": observed,
        },
    }
    root = tmp_path / "receipts"
    receipt_a = _write_iaba_intake_receipt(
        runtime,
        root,
        run_a,
        observed,
        [{**row, "targets": {"overseas": {"status": "pending", "material_status": "pending"}}}],
        {},
    )
    dbs = {
        target: postgres_url_for_path(tmp_path / target / "site")
        for target in ("china", "overseas")
    }

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    identity = {"content_version_id": 1, "raw_sha256": sha}
    with closing(storage("overseas")) as store:
        _write_original(store, url, raw, identity, seen, markdown=markdown)

    def invoke(_config, target, payload):
        def factory():
            return storage(target)

        if payload["operation"] == "sync_source_portals":
            return worker.apply_source_portals(payload, storage_factory=factory)
        return worker.read_catalog_material_receipts(payload, storage_factory=factory)

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = cls.fromisoformat(received)
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime.dt, "datetime", Clock)
    state = {
        "target_acks": {
            runtime._target_ack_key("overseas", identity): {
                "status": "acknowledged",
                "ack": {"first_seen": seen},
                "ready_pending": False,
                "ack_received_at": received,
            }
        }
    }
    confirmed = {**row, "targets": {}, "followup_at": received}
    runtime._catalog_target_evidence(
        [confirmed], state, {"targets": {"overseas": {"host": "overseas"}}}
    )
    assert confirmed["targets"]["overseas"]["first_seen"] == seen
    assert confirmed["targets"]["china"]["status"] == "unconfigured"
    followups = {"iaba:1": confirmed}
    runs = list(receipt_a["catalog_runs"])
    if known_run:
        receipt_b = _write_iaba_intake_receipt(
            runtime,
            root,
            run_b,
            executed,
            [{**confirmed, "event": "reused", "origin_event": "intake"}],
            {"overseas": 1},
        )
        runs.extend(receipt_b["catalog_runs"])
    raw_receipts = {path: path.read_bytes() for path in root.glob("*.json")}
    runtime._atomic_json(
        root / flow.CATALOG_FOLLOWUPS_FILE, {"schema_version": 1, "events": followups}
    )
    runtime._queue_source_catalog_runs(state, root, runs)
    config = {"targets": {name: {"host": name} for name in dbs}}
    sync = runtime._sync_source_portals(state, config, None)
    assert sync["status"] == "succeeded", sync
    for db_url in dbs.values():
        card = next(
            portal
            for portal in list_source_portals(db_path=db_url)["portals"]
            if portal["portal_key"] == "iaba-official-site"
        )
        projected = {run["run_id"]: run for run in card["catalog_runs"]}
        original = projected[run_a]
        assert original["date_local"] == str(day)
        assert original["targets"]["overseas"] == []
        [original_file] = original["originals"]
        assert original_file["url"] == url
        evidence = original_file["targets"]["overseas"]
        assert (
            evidence["first_seen"],
            evidence["first_seen_local_date"],
            evidence["ack_received_at"],
        ) == (
            seen,
            str(next_day),
            received,
        )
        if known_run:
            [actual] = projected[run_b]["targets"]["overseas"]
            assert actual["first_seen_utc"] == seen
            assert original["target_intake_status"]["overseas"] == "complete"
            assert "intake_run_pending" not in evidence
        else:
            assert original["target_intake_status"]["overseas"] == "pending"
            assert evidence["intake_run_pending"] is True
    assert all(path.read_bytes() == value for path, value in raw_receipts.items())

    loaded = flow.read_receipts(root)
    daily = [
        flow.make_report(date, loaded, catalog_followups=followups) for date in (day, next_day)
    ]
    assert not daily[0]["material_intake"]["events"]["overseas"]
    [actual] = daily[1]["material_intake"]["events"]["overseas"]
    assert actual["intake_run_id"] == (run_b if known_run else None)
    boundary = dt.datetime.fromisoformat("2026-12-07T00:00:00+00:00")
    week = dt.timedelta(days=7)
    before = flow._catalog_week(
        day, loaded, followups=followups, utc_period=(boundary - week, boundary)
    )
    after = flow._catalog_week(
        next_day, loaded, followups=followups, utc_period=(boundary, boundary + week)
    )
    assert before["intakes"]["overseas"] == []
    assert after["intakes"]["overseas"] == [actual]


@pytest.mark.parametrize("backlog", [False, True])
def test_matched_daily_intake_follows_confirmed_execution_across_midnight(tmp_path, backlog):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day, following = dt.date(2026, 12, 6), dt.date(2026, 12, 7)
    observed = "2026-12-07T04:59:00+00:00"
    seen = "2026-12-07T05:01:00+00:00"
    run_id, execution_id = "a" * 64, "b" * 32
    origin = {"run_id": run_id, "site_id": "iaba", "date_local": str(day), "observed_at": observed}
    row = {
        "url": "https://www.blackactuaries.org/public-meeting.pdf",
        "version_id": "1",
        "raw_sha256": "c" * 64,
        "material_id": "1",
        "origin": origin,
        "relationship_status": "standalone",
        "event": "intake",
    }
    receipt_id = runtime._target_ack_key("overseas", {**row, "content_version_id": "1"})
    ack = {
        "status": "acknowledged",
        "material_status": "confirmed",
        "receipt_id": receipt_id,
        "first_seen": seen,
        "original_first_seen": seen,
        "first_seen_local_date": str(following),
        "ack_received_at": seen,
    }
    scan_ack = ack
    followups = {}
    stage = None
    if backlog:
        scan_ack = {"status": "pending", "material_status": "pending"}
        stage = {"execution_id": execution_id, "phase": "daily_backlog"}
        ack["backlog_write"] = {
            **stage,
            "catalog_run_id": run_id,
            "url": row["url"],
            "receipt_id": receipt_id,
            "first_seen": seen,
            "ack_received_at": seen,
        }
        followups["iaba:1"] = {**row, "followup_at": seen, "targets": {"overseas": ack}}
    receipt = _write_iaba_intake_receipt(
        runtime,
        tmp_path,
        run_id,
        observed,
        [{**row, "targets": {"overseas": scan_ack}}],
        {"overseas": int(not backlog)},
        date_local=str(day),
    )
    manifest = flow._normalize_runtime_output(
        {"schema_version": 1, "date_local": str(day), "runs": [receipt], "backlog": stage},
        day,
        tmp_path / "run.json",
    )
    loaded = flow.read_receipts(tmp_path)
    matched = flow.make_report(day, loaded, runtime_output=manifest, catalog_followups=followups)
    assert matched["coverage"]["runtime_attempts_with_receipts"] == ["iaba"]
    [actual] = matched["material_intake"]["events"]["overseas"]
    assert actual["first_seen_utc"] == seen
    for language, needle in (("en", "Overseas first intake: 1"), ("zh", "海外首次收录 1")):
        main, round_detail = flow.render_markdown(matched, language).split(run_id, 1)
        assert needle in main
        assert needle in round_detail
    daily = [
        flow.make_report(date, loaded, catalog_followups=followups) for date in (day, following)
    ]
    assert [len(report["material_intake"]["events"]["overseas"]) for report in daily] == [0, 1]


@pytest.mark.parametrize("legacy_catalog", [False, True])
def test_daily_mixed_legacy_and_complete_intake_reports_missing_coverage(tmp_path, legacy_catalog):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 6)
    stamp = f"{day}T14:00:00+00:00"
    run_id = "1" * 64
    if legacy_catalog:
        _write_iaba_intake_receipt(runtime, tmp_path, run_id, stamp, [], {})
        [path] = tmp_path.rglob("*.json")
        raw = flow.json.loads(path.read_text(encoding="utf-8"))
        del raw["catalog_runs"][0]["catalog_rules"]
        del raw["catalog_runs"][0]["material_events"]
        runtime._atomic_json(path, raw)
    else:
        runtime._write_receipt(
            tmp_path,
            str(day),
            "soa",
            {"downloaded": runtime._receipt_stage("succeeded", count=1)},
            [],
            None,
        )
    _write_iaba_intake_receipt(runtime, tmp_path, "2" * 64, f"{day}T15:00:00+00:00", [], {})
    report = flow.make_report(day, flow.read_receipts(tmp_path))
    summary = report["material_intake"]
    assert summary["status"] == "partial"
    assert summary["target_intake_status"] == {"china": "partial", "overseas": "partial"}
    assert flow._material_intake_text(summary, "zh") == (
        "国内部分首次收录未记录 · 海外部分首次收录未记录"
    )
    assert "China first intake partly unrecorded" in flow._material_intake_text(summary, "en")
    assert summary["targets"]["china"]["other"] == 0
    if not legacy_catalog:
        assert summary["sites"]["soa"]["status"] == "not_recorded"
        assert summary["sites"]["iaba"]["status"] == "complete"
    seen = f"{day}T16:02:00+00:00"
    known = {
        "event": "intake",
        "url": "https://www.blackactuaries.org/public-meeting.pdf",
        "version_id": "1",
        "raw_sha256": "c" * 64,
        "material_id": "1",
        "relationship_status": "standalone",
        "targets": {
            "china": {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": "china:1",
                "first_seen": seen,
                "first_seen_local_date": str(day),
            }
        },
    }
    _write_iaba_intake_receipt(
        runtime, tmp_path, "3" * 64, f"{day}T16:00:00+00:00", [known], {"china": 1}
    )
    updated = flow.make_report(day, flow.read_receipts(tmp_path))["material_intake"]
    assert updated["targets"]["china"]["other"] == 1
    text = flow._material_intake_text(updated, "zh")
    assert "国内首次收录 1" in text and "国内部分首次收录未记录" in text


def test_target_send_timeout_and_retry_count_first_intake_in_its_actual_run(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 2)
    first_run, retry_run = "1" * 64, "2" * 64
    receipts_root = tmp_path / "receipts"
    url = "https://www.blackactuaries.org/public-meeting.pdf"
    sha = "a" * 64
    origin = {
        "run_id": first_run,
        "date_local": day.isoformat(),
        "site_id": "iaba",
        "observed_at": "2026-12-02T14:00:00+00:00",
    }
    base = {
        "event": "intake",
        "version_id": "1",
        "material_id": "1",
        "raw_sha256": sha,
        "relationship_status": "standalone",
        "url": url,
        "origin": origin,
        "members": ["1"],
        "standalone": True,
    }
    article = {
        "url": url,
        "raw_sha256": sha,
        "content_version_id": 1,
        "markdown_text_variant_id": 1,
        "markdown_sha256": "b" * 64,
        "markdown": "AI research",
        "bilingual_metadata": {},
        "categories": [],
        "date_facts": {},
        "ai_candidate": True,
    }
    key = runtime._file_key(url, sha)
    state = {
        "articles": {
            key: {**article, "site_id": "iaba", "stage": "downloaded", "discovery_sites": ["iaba"]}
        },
        "target_acks": {},
    }
    stamps = {
        "china": "2026-12-02T14:07:00+00:00",
        "overseas": "2026-12-02T16:07:00+00:00",
    }
    config = {
        "state_root": str(tmp_path),
        "data_root": str(tmp_path),
        "targets": {target: {"host": target} for target in stamps},
    }
    recovered = False

    def send(_config, target, items, *args, **kwargs):
        if target == "overseas" and not recovered:
            raise TimeoutError("isolated target connection timed out")
        return {
            "ready_status": "succeeded",
            "acknowledgements": [
                {
                    "content_version_id": row["content_version_id"],
                    "raw_sha256": sha,
                    "status": "written",
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(row),
                    "first_seen": stamps[target],
                }
                for row in items
            ],
        }

    def read(_config, target, payload):
        return {
            "schema_version": 1,
            "target": target,
            "confirmed": [
                {
                    **version,
                    "first_seen": stamps[target],
                    "version_first_seen": stamps[target],
                    "date_status": "pending",
                }
                for version in payload["versions"]
            ],
        }

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_prepare_hub_article", lambda *a, **kw: (article, True, True))
    monkeypatch.setattr(runtime, "_stream_target", send)
    monkeypatch.setattr(runtime, "_invoke_target_worker", read)

    failed = runtime._process_articles(
        "iaba", state, config, "unused", preview=False, article_limit=1
    )["target"]
    first = {**base, "targets": {}}
    runtime._catalog_target_evidence([first], state, config)
    receipt1 = _write_iaba_intake_receipt(
        runtime,
        receipts_root,
        first_run,
        origin["observed_at"],
        [first],
        {},
        target_outcomes=failed,
    )
    stage = receipt1["stages"]["overseas_ack"]
    assert (stage["status"], stage["acknowledged"], stage["pending"]) == ("failed", 0, 1)
    assert first["targets"]["overseas"]["status"] == "pending"
    failed_report = _iaba_matched_report(flow, receipts_root, receipt1)
    ready = failed_report["telemetry"]["targets"]
    assert ready["china"]["ready_confirmed_exact_unique_count"] == 1
    assert ready["overseas"]["ready_confirmed_exact_unique_count"] == 0
    day_failed = flow.make_report(day, flow.read_receipts(receipts_root))
    for report in (failed_report, day_failed):
        summary = report["material_intake"]
        assert summary["targets"]["china"]["other"] == 1
        assert summary["target_intake_status"]["overseas"] == "pending"
        assert summary["sites"]["iaba"]["target_intake_status"]["overseas"] == "pending"
        assert "Overseas first intake pending confirmation" in flow.render_markdown(report, "en")
        assert "海外首次收录待确认" in flow.render_markdown(report, "zh")
    runtime._queue_source_catalog_runs(state, receipts_root, receipt1["catalog_runs"])
    cards = state["pending_source_portal_catalog_runs"]
    key1, key2 = (f"iaba-official-site|{run_id}" for run_id in (first_run, retry_run))
    assert cards[key1]["target_intake_status"]["overseas"] == "pending"
    assert len(cards[key1]["targets"]["china"]) == 1

    recovered = True
    state["articles"][key]["stage"] = "downloaded"
    succeeded = runtime._process_articles(
        "iaba", state, config, "unused", preview=False, article_limit=1
    )["target"]
    reused = {**base, "event": "reused", "origin_event": "intake", "targets": {}}
    runtime._catalog_target_evidence([reused], state, config)
    receipt2 = _write_iaba_intake_receipt(
        runtime,
        receipts_root,
        retry_run,
        "2026-12-02T16:01:00+00:00",
        [reused],
        {},
        target_outcomes=succeeded,
    )
    report = _iaba_matched_report(flow, receipts_root, receipt2)
    summary = report["material_intake"]
    assert summary["original_actions"] == {"reused": 1}
    assert not summary["events"]["china"]
    [overseas] = summary["events"]["overseas"]
    assert (overseas["intake_run_id"], overseas["run_id"], overseas["observed_on"]) == (
        retry_run,
        first_run,
        day.isoformat(),
    )
    assert summary["sites"]["iaba"]["targets"]["overseas"]["other"] == 1
    for language, heading, china_zero, overseas_one, overseas_pending in (
        (
            "en",
            "Catalog changes and history",
            "China first intake: 0",
            "Overseas first intake: 1",
            "Overseas first intake pending confirmation",
        ),
        ("zh", "栏目变化和历史停点", "国内首次收录 0", "海外首次收录 1", "海外首次收录待确认"),
    ):
        summary_text, round_text = flow.render_markdown(report, language).split(f"## {heading}", 1)
        assert china_zero in summary_text and overseas_one in summary_text
        old_round, retry_round_text = round_text.split(retry_run, 1)
        assert overseas_pending in old_round and overseas_one not in old_round
        assert china_zero in retry_round_text and overseas_one in retry_round_text

    runtime._queue_source_catalog_runs(state, receipts_root, receipt2["catalog_runs"])
    assert len(cards[key1]["targets"]["china"]) == 1
    assert cards[key1]["targets"]["overseas"] == []
    [first_original] = cards[key1]["originals"]
    assert first_original["targets"]["overseas"]["first_seen"] == stamps["overseas"]
    assert cards[key2]["targets"]["china"] == []
    [source_intake] = cards[key2]["targets"]["overseas"]
    assert source_intake["first_seen_utc"] == stamps["overseas"]
    [source_original] = cards[key2]["originals"]
    assert (source_original["observation_run_id"], source_original["observed_on"]) == (
        first_run,
        day.isoformat(),
    )
    receipts = flow.read_receipts(receipts_root)
    today = flow.make_report(day, receipts)["material_intake"]
    assert today["target_intake_status"]["overseas"] == "partial"
    assert today["sites"]["iaba"]["target_intake_status"]["overseas"] == "complete"
    window = (
        dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc),
    )
    weekly = flow._catalog_week(window[1].date(), receipts, utc_period=window)["intakes"]
    assert {target: len(rows) for target, rows in today["events"].items()} == {
        "china": 1,
        "overseas": 1,
    }
    assert weekly == today["events"]

    runtime._catalog_target_evidence(
        [reused], {"target_acks": {}}, {"targets": {"china": {"host": "isolated"}}}
    )
    assert {target: ack["status"] for target, ack in reused["targets"].items()} == {
        "china": "not_sent",
        "overseas": "unconfigured",
    }
    assert not flow._pending_catalog_targets([reused])


@pytest.mark.parametrize(
    "mode", ["daily", "read-late", "standalone", "already-current", "metadata-only", "reindex"]
)
def test_default_daily_backlog_records_its_exact_write_on_both_sites(tmp_path, monkeypatch, mode):
    import hashlib
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial import publication_date_hub
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_weekly_publication import _snapshot_catalog_week
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    flow = runtime._load_flow_module()
    day, run_id = "2026-12-06", "1" * 64
    observed, now = day + "T11:00:00+00:00", day + "T11:02:00+00:00"
    phase = "site"
    receipts_root = tmp_path / "receipts"
    lost_ack_case = mode in {"already-current", "metadata-only", "reindex"}
    seen = {
        "china": day + "T11:01:00+00:00",
        "overseas": (
            "2026-12-07T06:04:00+00:00"
            if mode == "standalone"
            else day + ("T11:01:00+00:00" if lost_ack_case else "T11:04:00+00:00")
        ),
    }

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = cls.fromisoformat(now)
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    url = "https://www.blackactuaries.org/public-meeting.pdf"
    raw, markdown = b"%PDF-1.4\npublic fixture\n", "AI research"
    sha = hashlib.sha256(raw).hexdigest()
    markdown_sha = hashlib.sha256(markdown.encode()).hexdigest()
    artifact = tmp_path / "public-meeting.pdf"
    artifact.write_bytes(raw)
    prepared = {
        "url": url,
        "raw_sha256": sha,
        "content_version_id": 1,
        "markdown_text_variant_id": 1,
        "markdown_sha256": markdown_sha,
        "markdown": markdown,
        "bilingual_metadata": {},
        "categories": [],
        "date_facts": {},
        "ai_candidate": True,
        "blob_availability": "present",
        "title": "Public meeting",
        "artifact_path": str(artifact),
        "source_page_url": url,
        "content_type": "application/pdf",
    }
    article = {
        **prepared,
        "site_id": "iaba",
        "stage": "downloaded",
        "discovery_sites": ["iaba"],
        "detected_kind": "pdf",
        "catalog_material_origin": {
            "run_id": run_id,
            "date_local": day,
            "site_id": "iaba",
            "observed_at": observed,
            "new_version": "1",
        },
        "hub_version": {
            "content_version_id": 1,
            "blob_available": True,
            "raw_sha256": sha,
            "markdown_sha256": markdown_sha,
        },
    }
    key = runtime._file_key(url, sha)
    config = {
        "state_root": str(tmp_path),
        "data_root": str(tmp_path),
        "hub_connection_file": str(tmp_path / "unused"),
        "targets": {target: {"host": target} for target in seen},
    }
    dbs = {target: postgres_url_for_path(tmp_path / target / "site") for target in seen}

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    def send(_config, target, items, *args, **kwargs):
        if not items:
            return {"ready_status": "succeeded", "acknowledgements": []}
        lost_ack = lost_ack_case and target == "overseas"
        if phase != "site" or target == "china" or lost_ack:
            if not lost_ack or phase == "site":
                with closing(storage(target)) as store:
                    _write_original(store, url, raw, article, seen[target], markdown=markdown)
        if phase == "site" and target == "overseas":
            raise TimeoutError("isolated target send timeout")
        return {
            "ready_status": "succeeded",
            "acknowledgements": [
                {
                    "content_version_id": item["content_version_id"],
                    "raw_sha256": sha,
                    "status": (
                        "already_current" if lost_ack and mode == "already-current" else "written"
                    ),
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                    "first_seen": seen[target],
                    **({"metadata_only": True} if lost_ack and mode == "metadata-only" else {}),
                    **({"original_written": False} if lost_ack and mode == "reindex" else {}),
                }
                for item in items
            ],
        }

    def invoke(_config, target, payload):
        def factory():
            return storage(target)

        if payload["operation"] == "sync_source_portals":
            return worker.apply_source_portals(payload, storage_factory=factory)
        assert payload["operation"] == "read_catalog_material_receipts"
        if mode == "read-late" and phase == "daily" and target == "overseas":
            raise TimeoutError("isolated material readback timeout")
        return worker.read_catalog_material_receipts(payload, storage_factory=factory)

    saved = {}

    def site(site_id, _date, cfg, state, hub, **kwargs):
        nonlocal phase, now
        if site_id != "iaba":
            return {"site_id": site_id, "error": "unrelated sources omitted in isolated test"}
        state["articles"][key] = article
        outcome = runtime._process_articles(
            site_id, state, cfg, hub, preview=False, article_limit=1
        )
        [event] = runtime._catalog_material_events(
            state,
            {},
            {"downloads": [article]},
            outcome,
            cfg,
            hub,
            preview=False,
            current_run_id=run_id,
        )
        state.setdefault("catalog_material_pending", {})[key] = event
        receipt = _write_iaba_intake_receipt(
            runtime, receipts_root, run_id, observed, [event], {}, target_outcomes=outcome["target"]
        )
        assert receipt["stages"]["overseas_ack"]["status"] == "failed"
        saved.update({path: path.read_bytes() for path in receipts_root.glob("*.json")})
        runtime._queue_source_catalog_runs(state, receipts_root, receipt["catalog_runs"])
        phase, now = "daily", day + "T11:05:00+00:00"
        return receipt

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_run_site", site)
    monkeypatch.setattr(runtime, "_connection_url", lambda *_: None)
    monkeypatch.setattr(runtime, "_prepare_hub_article", lambda *a, **kw: (prepared, True, True))
    monkeypatch.setattr(runtime, "_stream_target", send)
    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(
        runtime, "catalog_material_members", lambda *_: {"1": {"relationship_pending": False}}
    )
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})
    monkeypatch.setattr(
        runtime,
        "content_hub_list_ai_versions",
        lambda **kw: {
            "versions": [prepared] if not kw["after_version_id"] else [],
            "has_more": False,
            "next_after_version_id": 1,
        },
    )
    monkeypatch.setattr(runtime, "content_hub_ai_url_versions", lambda *a, **kw: {url: [1]})
    monkeypatch.setattr(runtime, "_refresh_pending_target_item", lambda item, _hub: (item, None))
    monkeypatch.setattr(runtime.dt, "datetime", Clock)

    result = runtime._daily_run(
        day, config, **({"limit_reconcile": 0} if mode == "standalone" else {})
    )
    local_day = dt.date.fromisoformat(day)
    receipts = flow.read_receipts(receipts_root)

    def report(manifest):
        runtime_output = flow._normalize_runtime_output(manifest, local_day, tmp_path / "run.json")
        return flow.make_report(
            local_day,
            receipts,
            runtime_output=runtime_output,
            catalog_followups=flow.read_catalog_followups(receipts_root),
        )

    first = report(result)
    assert first["coverage"]["runtime_attempts_with_receipts"] == ["iaba"]
    archive = tmp_path / "daily-archived.md"
    archive.write_text(flow.render_markdown(first, "zh"), encoding="utf-8")
    archived_bytes = archive.read_bytes()
    expect_matched = mode in {"daily", "read-late"}
    if mode != "daily":
        assert not first["material_intake"]["events"]["overseas"]
        assert first["material_intake"]["target_intake_status"]["overseas"] == "pending"
    phase, now = "standalone", "2026-12-07T06:05:00+00:00"
    state = runtime._load_state(runtime._state_path(config))
    separate = runtime.reconcile_backlog(config, state, None)
    assert separate["phase"] == "backlog"
    runtime._sync_source_portals(state, config, None)
    final = report(result)["material_intake"]
    assert len(final["events"]["overseas"]) == int(expect_matched)
    assert final["sites"]["iaba"]["target_intake_status"]["overseas"] == (
        "complete" if expect_matched else "pending"
    )
    assert final["target_intake_status"]["overseas"] == ("partial" if expect_matched else "pending")
    assert all(path.read_bytes() == body for path, body in saved.items())
    assert archive.read_bytes() == archived_bytes

    followups = flow.read_catalog_followups(receipts_root)
    [followup] = followups.values()
    target = followup["targets"]["overseas"]
    phase_id = result["backlog"]["execution_id"] if result["backlog"] else None
    write = target.get("backlog_write")
    if expect_matched:
        [actual] = final["events"]["overseas"]
        assert (actual["run_id"], actual["intake_phase"], actual["intake_execution_id"]) == (
            run_id,
            "daily_backlog",
            phase_id,
        )
        assert actual["first_seen_utc"] == seen["overseas"]
        assert actual["ack_received_at"] == day + "T11:05:00+00:00"
        for backlog in (None, {**result["backlog"], "execution_id": "b" * 32}):
            wrong_manifest = report({**result, "backlog": backlog})["material_intake"]
            assert not wrong_manifest["events"]["overseas"]
            assert wrong_manifest["target_intake_status"]["overseas"] == "pending"
        assert phase_id in flow.render_markdown(report(result), "en")
        assert "日采集内积压补写" in flow.render_markdown(report(result), "zh")
    elif mode == "standalone":
        assert write["execution_id"] == separate["execution_id"]
    else:
        assert write is None

    boundary = dt.datetime.fromisoformat("2026-12-07T00:00:00+00:00")
    week = dt.timedelta(days=7)
    before = flow._catalog_week(
        local_day, receipts, followups=followups, utc_period=(boundary - week, boundary)
    )
    after = flow._catalog_week(
        local_day, receipts, followups=followups, utc_period=(boundary, boundary + week)
    )
    assert (len(before["intakes"]["overseas"]), len(after["intakes"]["overseas"])) == (
        (0, 1) if mode == "standalone" else (1, 0)
    )
    for snapshot in map(_snapshot_catalog_week, (before, after)):
        assert all(
            "backlog_write" not in ack
            for event in snapshot["material_events"]
            for ack in event["targets"].values()
        )
    for db_url in dbs.values():
        card = next(
            row
            for row in list_source_portals(db_path=db_url)["portals"]
            if row["portal_key"] == "iaba-official-site"
        )
        [projected] = card["catalog_runs"]
        if expect_matched:
            [first_intake] = projected["targets"]["overseas"]
            assert first_intake["first_seen_utc"] == seen["overseas"]
        else:
            assert projected["targets"]["overseas"] == []
        [original] = projected["originals"]
        evidence = original["targets"]["overseas"]
        assert evidence["first_seen"] == seen["overseas"]
        assert evidence.get("intake_run_pending", False) is (write is None)
        assert projected["target_intake_status"]["overseas"] == (
            "pending" if write is None else "complete"
        )
        public_write = evidence.get("backlog_write")
        assert public_write == (
            {field: write[field] for field in ("execution_id", "phase")} if write else None
        )


@pytest.mark.parametrize(("page_prefix", "same_time"), [("a", False), ("zz", False), ("a", True)])
def test_grouped_backlog_first_uses_earliest_native_original(
    tmp_path, monkeypatch, page_prefix, same_time
):
    from contextlib import closing
    from copy import deepcopy

    from ai_actuarial import content_hub as hub
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_weekly_publication import _snapshot_catalog_week
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original
    from tests.test_report_materials import TITLE, _database, _page, _pdf, _schema

    flow = runtime._load_flow_module()
    day, run_id, execution_id = dt.date(2026, 12, 6), "1" * 64, "2" * 32
    observed = f"{day}T11:00:00+00:00"
    origin = {
        "site_id": "iaba",
        "run_id": run_id,
        "date_local": day.isoformat(),
        "observed_at": observed,
    }
    pdf = "https://www.blackactuaries.org/z-primer.pdf"
    page = f"https://www.blackactuaries.org/{page_prefix}-primer/"
    raws = {pdf: _pdf(b"Original report"), page: _page(url=page, pdf=pdf)}
    oldest = {"china": f"{day}T11:02:00+00:00", "overseas": f"{day}T11:04:00+00:00"}
    received = f"{day}T11:05:00+00:00"
    markdown = "# " + TITLE
    hub_root = tmp_path / "hub"
    hub_db = _database(tmp_path, "grouped-backlog")
    opts = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(**opts)
    originals = {
        url: hub.ingest_live_article(
            canonical_url=url,
            source_page_url=page,
            source_site="iaba",
            title=TITLE,
            raw_bytes=raw,
            markdown=markdown,
            content_type="application/pdf" if url == pdf else "text/html",
            data_root=hub_root,
            **opts,
        )
        for url, raw in raws.items()
    }
    relation = materials.observe_report_page(
        hub_root,
        {"url": page, "sha256": originals[page]["raw_sha256"]},
        {pdf: {"status": "fetched", "url": pdf, "sha256": originals[pdf]["raw_sha256"]}},
        live=True,
        **opts,
    )
    assert relation["links"][0]["status"] == "confirmed"
    projection = materials.material_projection_page(0, **opts)
    versions = {url: str(item["content_version_id"]) for url, item in originals.items()}
    members = materials.catalog_material_members(set(map(int, versions.values())), **opts)
    rows = [
        {
            "origin": origin,
            "url": url,
            "version_id": version,
            "material_id": members[version]["material_id"],
            "members": members[version]["members"],
            "relationship_status": "related",
            "relation_role": members[version]["role"],
            "file_type": "pdf" if url == pdf else "html",
            "event": "intake" if url == pdf else "reused",
            "raw_sha256": originals[url]["raw_sha256"],
            "markdown_sha256": originals[url]["markdown_sha256"],
            "targets": {},
        }
        for url, version in versions.items()
    ]
    dbs = {target: postgres_url_for_path(tmp_path / target / "site") for target in oldest}

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    target_acks = {}
    for target, first_seen in oldest.items():
        with closing(storage(target)) as store:
            for url, raw in raws.items():
                stamp = first_seen
                if url == page and not same_time:
                    stamp = (dt.datetime.fromisoformat(stamp) + dt.timedelta(seconds=2)).isoformat()
                _write_original(store, url, raw, originals[url], stamp, markdown=markdown)
                key = runtime._target_ack_key(target, originals[url])
                target_acks[key] = {
                    "status": "acknowledged",
                    "ack": {"first_seen": stamp},
                    "ready_pending": False,
                    "ack_received_at": received,
                }
        apply_material_projection(
            {"schema_version": 1, "target": target, "events": projection},
            storage_factory=lambda: storage(target),
        )

    def invoke(_config, target, payload):
        def factory():
            return storage(target)

        if payload["operation"] == "sync_source_portals":
            return worker.apply_source_portals(payload, storage_factory=factory)
        return worker.read_catalog_material_receipts(payload, storage_factory=factory)

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    state = {"target_acks": target_acks}
    config = {"targets": {target: {"host": target} for target in oldest}}
    runtime._catalog_target_evidence(rows, state, config)
    followups = {}
    pending = []
    for row in rows:
        url = row["url"]
        for target, ack in row["targets"].items():
            assert (ack["material_status"], ack["first_seen"]) == ("confirmed", oldest[target])
        ack = row["targets"]["overseas"]
        ack["backlog_write"] = {
            "phase": "daily_backlog",
            "execution_id": execution_id,
            "catalog_run_id": run_id,
            "url": url,
            "receipt_id": ack["receipt_id"],
            "first_seen": ack["version_first_seen"],
            "ack_received_at": received,
        }
        followups[url] = {**row, "followup_at": received}
        pending.append(
            {
                **row,
                "targets": {
                    "china": row["targets"]["china"],
                    "overseas": {"status": "pending", "material_status": "pending"},
                },
            }
        )
    receipts_root = tmp_path / "receipts"
    rc = _write_iaba_intake_receipt(runtime, receipts_root, run_id, observed, pending, {"china": 2})
    raw_receipts = {path: path.read_bytes() for path in receipts_root.glob("*.json")}
    runtime._atomic_json(
        receipts_root / flow.CATALOG_FOLLOWUPS_FILE, {"schema_version": 1, "events": followups}
    )
    receipt_data = flow.read_receipts(receipts_root)
    manifest = flow._normalize_runtime_output(
        {
            "schema_version": 1,
            "date_local": day.isoformat(),
            "runs": [rc],
            "backlog": {"phase": "daily_backlog", "execution_id": execution_id},
        },
        day,
        tmp_path / "run-daily.json",
    )

    def summarize(output, rendered_followups=followups):
        return flow.make_report(
            day, receipt_data, runtime_output=output, catalog_followups=rendered_followups
        )["material_intake"]

    summary = summarize(manifest)
    assert summary["events"] == summarize(None)["events"]
    [china] = summary["events"]["china"]
    [overseas] = summary["events"]["overseas"]
    assert china["first_seen_utc"] == oldest["china"]
    assert overseas["first_seen_utc"] == oldest["overseas"]
    assert overseas["intake_execution_id"] == execution_id
    assert overseas["url"] == min(page, pdf)
    assert len(overseas["originals"]) == 2
    assert summary["target_intake_status"]["overseas"] == "complete"
    if not same_time:
        wrong = deepcopy(followups)
        wrong[pdf]["targets"]["overseas"]["backlog_write"]["receipt_id"] = "overseas:wrong"
        mismatched = summarize(manifest, wrong)
        assert not mismatched["events"]["overseas"]
        assert mismatched["target_intake_status"]["overseas"] == "pending"
        assert len(summarize(None, wrong)["events"]["overseas"]) == 1

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = cls.fromisoformat(received)
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    monkeypatch.setattr(runtime.dt, "datetime", Clock)
    runtime._queue_source_catalog_runs(state, receipts_root, rc["catalog_runs"])
    sync = runtime._sync_source_portals(state, config, None)
    assert sync["status"] == "succeeded", sync
    for db_url in dbs.values():
        card = next(
            source
            for source in list_source_portals(db_path=db_url)["portals"]
            if source["portal_key"] == "iaba-official-site"
        )
        [public] = card["catalog_runs"]
        for target, stamp in oldest.items():
            [actual] = public["targets"][target]
            assert actual["first_seen_utc"] == stamp
        assert len(public["originals"]) == 2
    assert all(path.read_bytes() == data for path, data in raw_receipts.items())
    end = dt.datetime.fromisoformat("2026-12-07T00:00:00+00:00")
    week = flow._catalog_week(
        day, receipt_data, followups=followups, utc_period=(end - dt.timedelta(days=7), end)
    )
    assert week["intakes"] == summary["events"]
    snapshot = _snapshot_catalog_week(week)
    assert all(
        "backlog_write" not in ack
        for event in snapshot["material_events"]
        for ack in event["targets"].values()
    )


def test_readback_recovery_reprojects_the_exact_ack_run_on_both_sites(tmp_path, monkeypatch):
    import hashlib
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial import publication_date_hub
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    flow = runtime._load_flow_module()
    day = "2026-12-06"
    observed_a = day + "T22:00:00+00:00"
    observed_b = day + "T23:51:00+00:00"
    recovered_at = "2026-12-07T00:30:00+00:00"
    run_a, run_b, run_c = (number * 64 for number in "123")
    seen = {"china": day + "T22:07:00+00:00", "overseas": day + "T23:55:00+00:00"}
    first_ack, retry_ack = day + "T22:07:06+00:00", day + "T23:55:06+00:00"
    now = first_ack
    phase = "send-fail"

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = cls.fromisoformat(now)
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    receipts_root = tmp_path / "receipts"
    url = "https://www.blackactuaries.org/public-meeting.pdf"
    raw = b"%PDF-1.4\npublic fixture\n"
    markdown = "AI research"
    raw_sha = hashlib.sha256(raw).hexdigest()
    markdown_sha = hashlib.sha256(markdown.encode()).hexdigest()
    artifact = tmp_path / "public-meeting.pdf"
    artifact.write_bytes(raw)
    prepared = {
        "url": url,
        "raw_sha256": raw_sha,
        "content_version_id": 1,
        "markdown_text_variant_id": 1,
        "markdown_sha256": markdown_sha,
        "markdown": markdown,
        "bilingual_metadata": {},
        "categories": [],
        "date_facts": {},
        "ai_candidate": True,
    }
    article = {
        **prepared,
        "site_id": "iaba",
        "stage": "downloaded",
        "discovery_sites": ["iaba"],
        "detected_kind": "pdf",
        "artifact_path": str(artifact),
        "catalog_material_origin": {
            "run_id": run_a,
            "date_local": day,
            "site_id": "iaba",
            "observed_at": observed_a,
            "new_version": "1",
        },
        "hub_version": {
            "content_version_id": 1,
            "blob_available": True,
            "raw_sha256": raw_sha,
            "markdown_sha256": markdown_sha,
        },
    }
    key = runtime._file_key(url, raw_sha)
    state = {"articles": {key: article}, "target_acks": {}}
    config = {
        "state_root": str(tmp_path),
        "data_root": str(tmp_path),
        "targets": {target: {"host": target} for target in seen},
    }
    dbs = {target: postgres_url_for_path(tmp_path / target / "site") for target in seen}

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    def send(_config, target, items, *args, **kwargs):
        if target == "overseas" and phase == "send-fail":
            raise TimeoutError("isolated send timeout")
        with closing(storage(target)) as store:
            _write_original(store, url, raw, article, seen[target], markdown=markdown)
        return {
            "ready_status": "succeeded",
            "acknowledgements": [
                {
                    "content_version_id": item["content_version_id"],
                    "raw_sha256": raw_sha,
                    "status": "written",
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                    "first_seen": seen[target],
                }
                for item in items
            ],
        }

    def invoke(_config, target, payload):
        def factory():
            return storage(target)

        if payload["operation"] == "sync_source_portals":
            return worker.apply_source_portals(payload, storage_factory=factory)
        assert payload["operation"] == "read_catalog_material_receipts"
        if target == "overseas" and phase == "read-fail":
            raise TimeoutError("isolated material readback timeout")
        return worker.read_catalog_material_receipts(payload, storage_factory=factory)

    def process(run_id, observed):
        outcome = runtime._process_articles(
            "iaba", state, config, None, preview=False, article_limit=1
        )
        [event] = runtime._catalog_material_events(
            state,
            {},
            {"downloads": [article]},
            outcome,
            config,
            None,
            preview=False,
            current_run_id=run_id,
        )
        if run_id == run_a:
            state.setdefault("catalog_material_pending", {})[key] = event
        receipt = _write_iaba_intake_receipt(
            runtime, receipts_root, run_id, observed, [event], {}, target_outcomes=outcome["target"]
        )
        runtime._queue_source_catalog_runs(state, receipts_root, [receipt["catalog_runs"][-1]])
        assert runtime._sync_source_portals(state, config, None)["status"] == "succeeded"
        return receipt, event

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_prepare_hub_article", lambda *a, **kw: (prepared, True, True))
    monkeypatch.setattr(runtime, "_stream_target", send)
    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(
        runtime, "catalog_material_members", lambda *_: {"1": {"relationship_pending": False}}
    )
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})
    monkeypatch.setattr(runtime.dt, "datetime", Clock)

    receipt_a, event_a = process(run_a, observed_a)
    assert receipt_a["stages"]["overseas_ack"]["status"] == "failed"
    assert event_a["targets"]["overseas"]["status"] == "pending"
    phase, now = "read-fail", retry_ack
    article["stage"] = "downloaded"
    receipt_b, event_b = process(run_b, observed_b)
    assert receipt_b["stages"]["overseas_ack"]["acknowledged"] == 1
    assert event_b["targets"]["overseas"]["readback_status"] == "retry"
    before = _iaba_matched_report(flow, receipts_root, receipt_b)
    assert before["material_intake"]["target_intake_status"]["overseas"] == "pending"
    raw_receipts = {path: path.read_bytes() for path in receipts_root.glob("*.json")}

    phase, now = "recovered", recovered_at
    runtime._publish_catalog_followups(state, config, None)
    assert runtime._sync_source_portals(state, config, None)["status"] == "succeeded"
    assert all(path.read_bytes() == value for path, value in raw_receipts.items())
    followups = flow.read_catalog_followups(receipts_root)
    [confirmed] = followups.values()
    target = confirmed["targets"]["overseas"]
    assert target["first_seen"] == seen["overseas"]
    assert target["ack_received_at"] == retry_ack
    assert confirmed["confirmation_times"]["overseas.material"] == recovered_at

    report = _iaba_matched_report(flow, receipts_root, receipt_b, catalog_followups=followups)
    summary = report["material_intake"]
    assert not summary["events"]["china"]
    [intake] = summary["events"]["overseas"]
    assert (intake["run_id"], intake["intake_run_id"], intake["first_seen_utc"]) == (
        run_a,
        run_b,
        seen["overseas"],
    )
    assert summary["target_intake_status"]["overseas"] == "complete"
    assert summary["sites"]["iaba"]["target_intake_status"]["overseas"] == "complete"
    for language, needle in (("en", "Overseas first intake: 1"), ("zh", "海外首次收录 1")):
        assert needle in flow.render_markdown(report, language).split(run_b, 1)[1]

    receipts = flow.read_receipts(receipts_root)
    local_day = dt.date.fromisoformat(day)
    daily = flow.make_report(local_day, receipts, catalog_followups=followups)["material_intake"]
    boundary = dt.datetime.fromisoformat("2026-12-07T00:00:00+00:00")
    week = dt.timedelta(days=7)
    prior = flow._catalog_week(
        local_day, receipts, followups=followups, utc_period=(boundary - week, boundary)
    )
    later = flow._catalog_week(
        local_day, receipts, followups=followups, utc_period=(boundary, boundary + week)
    )
    assert daily["events"] == prior["intakes"]
    assert {name: len(rows) for name, rows in daily["events"].items()} == {
        "china": 1,
        "overseas": 1,
    }
    assert not any(later["intakes"].values())

    for db_url in dbs.values():
        card = next(
            row
            for row in list_source_portals(db_path=db_url)["portals"]
            if row["portal_key"] == "iaba-official-site"
        )
        runs = {row["run_id"]: row for row in card["catalog_runs"]}
        assert runs[run_a]["targets"]["overseas"] == []
        [actual] = runs[run_b]["targets"]["overseas"]
        assert actual["first_seen_utc"] == seen["overseas"]
        assert runs[run_b]["target_intake_status"]["overseas"] == "complete"
        [original] = runs[run_b]["originals"]
        assert original["observation_run_id"] == run_a
        assert original["targets"]["overseas"]["ack_received_at"] == retry_ack

    [observation, retry] = receipts[(day, "iaba")]["catalog_runs"]
    reused = {**retry, "run_id": run_c, "observed_at": day + "T23:59:00+00:00"}
    receipts[(day, "iaba")]["catalog_runs"] = [observation, retry, reused]
    replay = flow._catalog_week(local_day, receipts, followups=followups, run_ids={run_c})
    assert not any(replay["intakes"].values())
    assert replay["pending_targets_by_run"][run_c] == []

    for event_changes, ack_changes in (
        ({"url": url + "?different=1"}, {}),
        ({"version_id": "2"}, {}),
        ({"raw_sha256": "a" * 64}, {}),
        ({}, {"receipt_id": "overseas:other"}),
        ({}, {"original_first_seen": retry_ack}),
        ({}, {"ack_received_at": recovered_at}),
    ):
        mismatched = {
            **confirmed,
            **event_changes,
            "targets": {**confirmed["targets"], "overseas": {**target, **ack_changes}},
        }
        inexact = flow._catalog_week(
            local_day, receipts, followups={key: mismatched}, run_ids={run_b}
        )
        assert inexact["intakes"]["overseas"] == []
        assert inexact["pending_targets_by_run"][run_b] == ["overseas"]
    fallback = flow._catalog_week(
        local_day, receipts, followups={key: mismatched}, source_run_ids={run_a}
    )
    assert fallback["intakes"]["overseas"] == []
    assert fallback["unassigned_intakes"]["overseas"] == [
        {"url": url, "version_id": "1", "run_id": run_a}
    ]


def test_acknowledged_file_with_target_readback_timeout_keeps_intake_pending(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.source_portal_daily import validate_catalog_projection

    flow = runtime._load_flow_module()
    stamp, date, run_id = "2026-12-02T14:07:00+00:00", "2026-12-02", "1" * 64
    origin = {
        "run_id": run_id,
        "date_local": date,
        "site_id": "iaba",
        "observed_at": "2026-12-02T14:00:00+00:00",
    }
    event = {
        "event": "intake",
        "version_id": "1",
        "material_id": "1",
        "raw_sha256": "a" * 64,
        "url": "https://www.blackactuaries.org/public-meeting.pdf",
        "origin": origin,
        "relationship_status": "standalone",
        "members": ["1"],
        "standalone": True,
        "targets": {},
    }
    state = {
        "target_acks": {
            f"{target}:1:{event['raw_sha256']}": {
                "status": "acknowledged",
                "ready_pending": False,
                "ack": {"first_seen": stamp},
                "ack_received_at": stamp,
            }
            for target in ("china", "overseas")
        }
    }
    config = {"targets": {target: {"host": "isolated"} for target in ("china", "overseas")}}
    outage = True

    def readback(_cfg, target, payload):
        if target == "overseas" and outage:
            raise TimeoutError("isolated readback timeout")
        return {
            "schema_version": 1,
            "target": target,
            "confirmed": [
                {**payload["versions"][0], "first_seen": stamp, "date_status": "pending"}
            ],
        }

    monkeypatch.setattr(runtime, "_invoke_target_worker", readback)
    runtime._catalog_target_evidence([event], state, config)
    assert event["targets"]["overseas"]["readback_status"] == "retry"
    receipt = _write_iaba_intake_receipt(
        runtime, tmp_path, run_id, origin["observed_at"], [event], {"china": 1, "overseas": 1}
    )
    report = _iaba_matched_report(flow, tmp_path, receipt)
    assert report["material_intake"]["targets"]["china"]["other"] == 1
    assert report["material_intake"]["target_intake_status"] == {
        "china": "complete",
        "overseas": "pending",
    }
    assert "Overseas first intake pending confirmation" in flow.render_markdown(report, "en")
    assert "海外首次收录待确认" in flow.render_markdown(report, "zh")
    assert "Overseas first intake: 0" not in flow.render_markdown(report, "en")
    receipts = flow.read_receipts(tmp_path)
    report_day = dt.date.fromisoformat(date)
    daily = flow.make_report(report_day, receipts)["material_intake"]
    assert daily["target_intake_status"] == {"china": "partial", "overseas": "pending"}
    assert (
        daily["sites"]["iaba"]["target_intake_status"]
        == report["material_intake"]["target_intake_status"]
    )
    assert all(
        receipt["stages"][f"{target}_ack"]["acknowledged"] == 1
        and report["telemetry"]["targets"][target]["ready_confirmed_exact_unique_count"] == 1
        for target in ("china", "overseas")
    )
    [run] = receipt["catalog_runs"]
    runtime._queue_source_catalog_runs(state, tmp_path, [run])
    [projected] = state["pending_source_portal_catalog_runs"].values()
    validate_catalog_projection(projected, {"iaba-official-site"})
    assert projected["target_intake_status"] == {"china": "complete", "overseas": "pending"}
    assert projected["originals"][0]["targets"]["overseas"]["readback_status"] == "retry"
    assert "readback_error" not in projected["originals"][0]["targets"]["overseas"]

    outage = False
    followup = {**event, "targets": {}, "followup_at": "2026-12-03T14:00:00+00:00"}
    runtime._catalog_target_evidence([followup], state, config)
    followups = {"iaba:1": followup}
    runtime._atomic_json(
        tmp_path / flow.CATALOG_FOLLOWUPS_FILE, {"schema_version": 1, "events": followups}
    )
    runtime._queue_source_catalog_runs(state, tmp_path, [run])
    [projected] = state["pending_source_portal_catalog_runs"].values()
    assert projected["target_intake_status"] == {"china": "complete", "overseas": "complete"}
    [overseas] = projected["targets"]["overseas"]
    assert overseas["first_seen_utc"] == stamp
    daily = flow.make_report(report_day, receipts, catalog_followups=followups)["material_intake"]
    assert daily["target_intake_status"] == {"china": "partial", "overseas": "partial"}
    assert daily["sites"]["iaba"]["target_intake_status"] == {
        "china": "complete",
        "overseas": "complete",
    }
    assert [row["first_seen_utc"] for row in daily["events"]["overseas"]] == [stamp]


def test_daily_material_intake_replays_late_relationship_by_actual_site_date():
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    first_day, new_day = "2026-12-06", "2026-12-07"
    first_seen = "2026-12-07T02:00:00+00:00"
    new_seen = "2026-12-07T17:00:00+00:00"

    def event(version, material, role, targets, members):
        return {
            "event": "supplement" if role == "introduction" else "intake",
            "version_id": version,
            "material_id": material,
            "members": members,
            "relationship_status": "related" if len(members) > 1 else "standalone",
            "relation_role": role,
            "url": f"https://www.blackactuaries.org/{version}",
            "raw_sha256": version * 64,
            "file_type": "html" if role == "introduction" else "pdf",
            "targets": {
                site: {
                    "status": "acknowledged",
                    "material_status": "confirmed",
                    "receipt_id": f"{site}:{version}",
                    "first_seen": seen,
                    "first_seen_local_date": first_day if seen == first_seen else new_day,
                    "ack_received_at": new_seen,
                }
                for site, seen in targets.items()
            },
        }

    def receipt(day, stamp, run_id, item):
        return {
            "catalog_runs": [
                {
                    "run_id": run_id,
                    "observed_at": stamp,
                    "status": "complete",
                    "observation_only": False,
                    "changes": [],
                    "material_events": [item],
                }
            ]
        }

    old = event("1", "1", "body", {"china": first_seen}, ["1"])
    linked = event(
        "2", "2", "introduction", {"china": first_seen, "overseas": new_seen}, ["1", "2"]
    )
    receipts = {
        (first_day, "iaba"): receipt(first_day, first_seen, "original", old),
        (new_day, "iaba"): receipt(new_day, new_seen, "linked", linked),
    }
    prior = flow._catalog_week(dt.date.fromisoformat(first_day), receipts, local_days=1)
    current = flow._catalog_week(dt.date.fromisoformat(new_day), receipts, local_days=1)
    assert [(row["material_id"], row["first_seen_utc"]) for row in prior["intakes"]["china"]] == [
        ("2", first_seen)
    ]
    assert not current["intakes"]["china"]
    assert [
        (row["material_id"], row["ack_received_at"]) for row in current["intakes"]["overseas"]
    ] == [("2", new_seen)]
    assert current["original_actions"]["supplement_page"][0]["version_id"] == "2"
    utc = (
        dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 14, tzinfo=dt.timezone.utc),
    )
    weekly = flow._catalog_week(dt.date(2026, 12, 13), receipts, utc_period=utc)
    assert [row["material_id"] for row in weekly["intakes"]["china"]] == ["2"]


def test_weekly_target_intake_preserves_first_confirmed_original_through_a_revision():
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    url = ENTRY + "report.pdf"
    first = "2026-12-03T14:00:00+00:00"
    revised = "2026-12-08T14:00:00+00:00"

    def ack(target, version, first_seen):
        return {
            "status": "acknowledged",
            "receipt_id": f"{target}:{version}",
            "material_status": "confirmed",
            "first_seen": first_seen,
            "first_seen_local_date": first_seen[:10],
        }

    def run(version, stamp, event, targets):
        origin = {"run_id": f"run-{version}", "date_local": stamp[:10], "site_id": "italy"}
        return {
            **origin,
            "observed_at": stamp,
            "status": "complete",
            "observation_only": False,
            "changes": [],
            "material_events": [
                {
                    "origin": {**origin, "observed_at": stamp},
                    "event": event,
                    "version_id": version,
                    "material_id": version,
                    "relationship_status": "standalone",
                    "url": url,
                    "raw_sha256": version * 64,
                    "targets": targets,
                }
            ],
        }

    a = run("1", first, "intake", {"china": ack("china", "1", first)})
    b = run(
        "3",
        revised,
        "revision",
        {"china": ack("china", "3", revised), "overseas": ack("overseas", "3", revised)},
    )
    [original] = a["material_events"]
    [revision] = b["material_events"]
    pending = {
        "status": "acknowledged",
        "material_status": "pending",
        "receipt_id": "china:1",
        "original_first_seen": first,
        "readback_status": "retry",
    }
    b["material_events"].append(
        {**original, "event": "reused", "origin_event": "intake", "targets": {"china": pending}}
    )
    receipts = {
        (a["date_local"], "italy"): {"catalog_runs": [a]},
        (b["date_local"], "italy"): {"catalog_runs": [b]},
    }
    both = flow._catalog_week(dt.date(2026, 12, 9), receipts)
    assert both["new_material_ids"] == ["1"]
    assert both["targets"]["china"]["material_ids"] == {
        "1": {"timing": "other", "receipt_id": "china:1"}
    }
    assert both["targets"]["overseas"]["material_ids"] == {
        "3": {"timing": "other", "receipt_id": "overseas:3"}
    }
    merged = next(row for row in both["material_events"] if row["version_id"] == "1")
    assert merged["targets"]["china"]["material_status"] == "pending"
    assert merged["targets"]["china"]["confirmed_first_seen"] == {
        "first_seen": first,
        "first_seen_local_date": first[:10],
        "receipt_id": "china:1",
    }
    later = flow._catalog_week(dt.date(2026, 12, 13), receipts)
    assert not later["targets"]["china"]["material_ids"]
    assert set(later["targets"]["overseas"]["material_ids"]) == {"3"}
    assert any(row["event"] == "revision" for row in later["material_events"])
    assert flow._catalog_week(dt.date(2026, 12, 9), dict(reversed(receipts.items()))) == both

    supplement = {
        **revision,
        "event": "supplement",
        "version_id": "4",
        "raw_sha256": "4" * 64,
        "url": ENTRY + "introduction/",
        "targets": {"china": ack("china", "4", revised)},
    }
    b["material_events"].append(supplement)
    with_supplement = flow._catalog_week(dt.date(2026, 12, 13), receipts)
    assert with_supplement["supplement_versions"] == ["4"]
    assert not with_supplement["targets"]["china"]["material_ids"]

    revision["targets"]["overseas"] = {"status": "acknowledged", "material_status": "pending"}
    assert not flow._catalog_week(dt.date(2026, 12, 13), receipts)["targets"]["overseas"][
        "material_ids"
    ]
    revision["targets"]["overseas"] = ack("overseas", "3", revised)
    original["targets"]["overseas"] = {**pending, "receipt_id": "overseas:1"}
    assert not flow._catalog_week(dt.date(2026, 12, 13), receipts)["targets"]["overseas"][
        "material_ids"
    ]


def test_australian_report_requires_official_hero_link_pdf_and_matching_title():
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_dates, report_materials
    from tests.test_publication_dates import _cover

    page = "https://www.actuaries.asn.au/research-analysis/thought-leadership/verified-research"
    official = "https://content.actuaries.asn.au/resources/resource-publisher-123456-12345"
    headline = "Actuarial decision research"
    title = headline + ": A practical guide"
    first = "This is the first substantive paragraph from the Australian actuaries' own ongoing research."
    second = "This second substantive paragraph discusses the practical scope, methods and limits of the analysis."
    markdown = f"# {title}\n\n{first}\n\n{second}"

    def html(link, label="Read the Paper", container="hero-standard-ctas", canonical=page):
        return (
            f'<html lang="en"><head><link rel="canonical" href="{canonical}"></head>'
            f'<body><h1>{title}</h1><div class="{container}"><a href="{link}">{label}</a></div>'
            f"<p>{first}</p><p>{second}</p></body></html>"
        ).encode()

    raw = html(official)
    found_title, lang, valid, links = report_materials.parse_report_links(
        raw, page, pdf_downloads_only=True
    )
    assert found_title == title and valid and links[0]["target_url"] == official
    assert links[0]["publisher_primary"] and links[0]["declared_document"]
    for label in ("Read paper", "Read the Report", "View the Report"):
        assert report_materials.parse_report_links(
            html(official, label), page, pdf_downloads_only=True
        )[3][0]["publisher_primary"]
    body = _cover(title, headline, "Discussion Paper", "November 2026", "A practical guide")
    reader, _ = report_materials._read_report_pdf(body)
    assert report_materials._role(links[0], title, lang, valid, reader) == "primary"
    other, _ = report_materials._read_report_pdf(_cover("Other report", "Other report"))
    assert report_materials._role(links[0], title, lang, valid, other) == "unclassified"
    wrong_subtitle, _ = report_materials._read_report_pdf(
        _cover(title, headline, "Discussion Paper", "November 2026", "A different study")
    )
    assert report_materials._role(links[0], title, lang, valid, wrong_subtitle) == "unclassified"
    contiguous, _ = report_materials._read_report_pdf(_cover(title, title, "November 2026"))
    assert report_materials._role(links[0], title, lang, valid, contiguous) == "primary"
    assert not report_materials.catalog_standalone_html_body(raw, page, markdown)
    for independent in (
        html(official, label="Read more"),
        html(official, container="article-references"),
    ):
        assert not report_materials.parse_report_links(independent, page, pdf_downloads_only=True)[
            3
        ]
        assert report_materials.catalog_standalone_html_body(independent, page, markdown)
    offsite = html("https://publisher.example/paper")
    assert not report_materials.parse_report_links(offsite, page, pdf_downloads_only=True)[3]
    assert not report_materials.catalog_standalone_html_body(offsite, page, markdown)
    assert not report_materials.parse_report_links(
        html(official, canonical=page + "-different"), page, pdf_downloads_only=True
    )[3]

    site = runtime.SITES["australia"]
    assert runtime._site_candidate_allowed(site, official, title, {"catalog_lane": "history"})
    assert not runtime._site_candidate_allowed(site, official, title, {"contentTypes": []})
    unsupported_media = b"<html><body>The paper isn't served here.</body></html>"
    assert runtime._detect_kind(unsupported_media, "application/pdf", official) == "html"
    dates = publication_dates.extract_original_dates(body, official, title)
    assert [(fact["semantic"], fact["value"], fact["precision"]) for fact in dates["evidence"]] == [
        ("publication", "2026-11", "month")
    ]
    assert not publication_dates.extract_original_dates(
        body, "https://publisher.example/paper.pdf", title
    )["evidence"]
    for unproven in (
        _cover(title, headline, "November 2026"),
        _cover("Other metadata title", headline, "November 2026", "A practical guide"),
    ):
        assert not publication_dates.extract_original_dates(unproven, official, title)["evidence"]

    dialogue = _cover(title, "Dialogue Paper", "November 2025", headline, "A practical guide")
    reader, _ = report_materials._read_report_pdf(dialogue)
    assert report_materials._role(links[0], title, lang, valid, reader) == "primary"
    evidence = publication_dates.extract_original_dates(dialogue, official, title)["evidence"]
    assert [(d["value"], d["location"], d["excerpt"]) for d in evidence] == [
        ("2025-11", "page 1, text line 2", "November 2025")
    ]
    conflict = _cover(title, "Dialogue Paper", "November 2025", title, "Published: December 2025")
    dates = publication_dates.extract_original_dates(conflict, official, title)
    result = publication_dates.date_decision(dates["evidence"])["publication"]
    assert result["status"] == "pending" and result["reason"] == "conflicting_dates"
    assert not publication_dates.extract_original_dates(
        dialogue, "https://publisher.example/paper.pdf", title
    )["evidence"]
    for unproven in (
        _cover(title, "Media Release", "November 2025", title),
        _cover(title, "Dialogue Paper", "Meeting Date: November 2025", title),
        _cover(title, "Dialogue Paper", "November 2025", "A different print title"),
        _cover("A different metadata title", "Dialogue Paper", "November 2025", title),
    ):
        reader, _ = report_materials._read_report_pdf(unproven)
        assert report_materials._role(links[0], title, lang, valid, reader) == "unclassified"
        assert not publication_dates.extract_original_dates(unproven, official, title)["evidence"]


def test_catalog_backlog_counts_dynamic_attachment_retries_once():
    from ai_actuarial import local_collection_runtime as runtime

    a, b, c = (ENTRY + f"{name}.pdf" for name in ("a", "b", "c"))
    inventory = {
        "candidates": {
            a: {"state": "queued", "lane": "history"},
            c: {"state": "captured", "lane": "history"},
        }
    }
    status = {"status": "complete"}
    first = {"url": a, "discovery_metadata": {"catalog_lane": "history"}}
    child = {"url": b, "discovery_metadata": {"catalog_lane": "history"}, "attempts": 1}
    frontier = {"queue": [child, first, child], "cursor": 1, "retry_queue": [first, child]}
    summary = runtime._catalog_run_summary(inventory, status, None, capture_state=frontier)
    assert summary["history_remaining"] == summary["known_history_remaining"] == 2
    assert summary["changed_remaining"] == 0
    incomplete = runtime._catalog_run_summary(
        inventory, {"status": "pending"}, None, capture_state=frontier
    )
    assert incomplete["history_remaining"] is None and incomplete["known_history_remaining"] == 2
    inventory["candidates"][a]["state"] = "captured"
    resolved = runtime._catalog_run_summary(
        inventory, status, None, capture_state={"queue": [first, child], "cursor": 2}
    )
    assert resolved["history_remaining"] == resolved["known_history_remaining"] == 0


def test_report_priority_uses_verified_original_date_and_preserves_first_inventory():
    day = dt.date(2026, 12, 2)
    assert catalog.catalog_intake_lane("history", {"status": "pending"}, day) == "history"
    assert catalog.catalog_intake_lane("changed", {"status": "pending"}, day) == "changed"
    assert (
        catalog.catalog_intake_lane("history", {"status": "verified", "value": "2026-11-22"}, day)
        == "changed"
    )
    assert (
        catalog.catalog_intake_lane("changed", {"status": "verified", "value": "2024-04"}, day)
        == "history"
    )
    assert (
        catalog.catalog_intake_lane(
            "changed",
            {"status": "verified", "value": "2026-11-22"},
            day,
            attachment=True,
        )
        == "history"
    )


def test_large_legacy_frontier_promotes_the_tail_body_and_still_advances_history(
    tmp_path, monkeypatch
):
    import hashlib
    from io import BytesIO

    from pypdf import PdfWriter

    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["soa-ai-bulletin-focused"]
    root = "https://www.soa.org/resources/research-reports/2026/"
    page = root + "new/"
    pdf = root + "body.pdf"
    extra = root + "appendix.pdf"
    history = [root + f"history-{i:04d}.pdf" for i in range(1205)] + [pdf]
    seen = []

    class PressureCrawler:
        site_budget = 30
        site_attempts = 2  # the catalog and its robots check reached the source first
        request_ceiling = None
        catalog_request_kind = "article"

        def send(self, url):
            cap = self.request_ceiling if self.request_ceiling is not None else self.site_budget
            if self.site_attempts >= cap:
                raise runtime.RequestBudgetExceeded("fixture HTTP cap")
            self.site_attempts += 1
            seen.append(url)

        def _request(self, url, **kwargs):
            self.send(url)
            return (
                f'<html lang="en"><head><link rel="canonical" href="{url}"></head>'
                "<main><h1>Artificial Intelligence in Actuarial Practice</h1>"
                "<p>Published November 30, 2026</p>"
                "<p>This report presents the methods and results of a substantial actuarial "
                "research study of model validation for several lines of business.</p>"
                f'<a href="{extra}">Supplement</a><a href="{pdf}">Download the full report</a>'
                "</main></html>".encode(),
                {"content-type": "text/html"},
                url,
            )

        def _download_file(self, url, output, **kwargs):
            self.send(url)
            writer = PdfWriter()
            writer.add_blank_page(width=300, height=300)
            writer.add_metadata({"/Subject": url})
            output_data = BytesIO()
            writer.write(output_data)
            raw = output_data.getvalue()
            fixture = tmp_path / "download"
            fixture.write_bytes(raw)
            return (
                fixture,
                {"content-type": "application/pdf"},
                url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

    def row(url, lane, kind="document"):
        return {
            "url": url,
            "title": "Artificial Intelligence in Actuarial Practice",
            "kind": kind,
            "referrer": root,
            "depth": 1,
            "discovery_metadata": {"catalog_lane": lane, "catalog_generation": "baseline"},
        }

    queue = [row(url, "history") for url in history] + [row(page, "changed", "page")]
    queue[-2].update(attempts=2, last_error="previous HTTP timeout")
    frontier = {"queue": queue}
    state = {
        "schema_version": 1,
        "articles": {},
        "target_acks": {},
        "sites": {site.site_id: {"catalog_frontier": frontier}},
    }
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr("ai_actuarial.capacity.ensure_capacity", lambda **kwargs: None)
    crawler = PressureCrawler()
    run = runtime._capture(
        site,
        state,
        crawler,
        tmp_path,
        frontier,
        initial_frontier=queue,
        preserve_budget=True,
        intake_day=dt.date(2026, 12, 2),
        history_reserve=5,
    )
    assert seen[:2] == [page, pdf] and seen.count(pdf) == 1
    assert seen[2] == extra and seen.count(extra) == 1
    assert queue[2]["discovery_metadata"]["catalog_page_download"]
    assert not queue[2]["discovery_metadata"].get("catalog_primary_body")
    assert seen[3:8] == history[:5]
    assert crawler.site_attempts == 30
    assert run["collection_progress"]["history"]["finished"] > 0
    promoted = queue[1]
    assert promoted["discovery_metadata"]["catalog_generation"] == "baseline"
    assert promoted["discovery_metadata"]["catalog_attachment_sources"][0]["parent_url"] == page
    assert run["collection_progress"]["changed"]["retries"] == 1

    # Repeat with a fresh process and continuing additions. The next history row
    # must come from the saved suffix, while a new introduction/body pair wins again.
    next_pdf = root + "body-2.pdf"
    next_page = root + "new-2/"
    state = runtime._load_state(tmp_path / "state.json")
    frontier = state["sites"][site.site_id]["catalog_frontier"]
    first_cursor = frontier["history_progress"]["finished"]
    before = set(seen)
    seen.clear()
    pdf = next_pdf
    frontier["queue"].append(row(next_page, "changed", "page"))
    run = runtime._capture(
        site,
        state,
        PressureCrawler(),
        tmp_path,
        frontier,
        initial_frontier=frontier["queue"],
        preserve_budget=True,
        intake_day=dt.date(2026, 12, 3),
        history_reserve=5,
    )
    assert seen[:2] == [next_page, next_pdf] and seen.count(next_pdf) == 1
    assert set(seen).isdisjoint(before)
    assert frontier["history_progress"]["finished"] > first_cursor
    assert run["collection_progress"]["history"]["requests"] >= 5

    seen.clear()
    changed = [row(root + f"changed-{i}.pdf", "changed") for i in range(32)]
    untouched_history = history[-10:-1]
    saturated = changed + [row(url, "history") for url in untouched_history]
    run = runtime._capture(
        site,
        {"articles": {}},
        PressureCrawler(),
        tmp_path,
        {"queue": saturated},
        initial_frontier=saturated,
        preserve_budget=True,
        intake_day=dt.date(2026, 12, 4),
        history_reserve=5,
    )
    assert seen[:23] == [item["url"] for item in changed[:23]]
    assert seen[23:] == untouched_history[:5]
    assert run["collection_progress"]["history"]["requests"] == 5


def test_soa_shared_bulletin_reuses_the_designated_owners_exact_receipt(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.collection_site_skills import SOA_BULLETIN

    owner, follower = "soa-ai-bulletin-focused", "soa"
    ordinary_scope = catalog.Scope(
        "https://www.soa.org/research/topics/collection-fixture/", r"^/globalassets/"
    )
    monkeypatch.setitem(runtime.SITE_SKILLS, owner, ("en", (SOA_BULLETIN, ordinary_scope)))
    monkeypatch.setitem(runtime.SITE_SKILLS, follower, ("en", (SOA_BULLETIN,)))
    sends = []
    unavailable = True

    def request(crawler, url, **kwargs):
        crawler._account_http(url)
        sends.append(url)
        if unavailable:
            raise RuntimeError("HTTP 503")
        raw = body(("/globalassets/assets/files/research/report.pdf", "Verified bulletin entry"))
        return raw, {"content-type": "text/html"}, url

    monkeypatch.setattr(runtime._BudgetCrawler, "_request", request)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path / "data"), "targets": {}}
    state_path = runtime._state_path(config)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)

    def run(site, day):
        state = runtime._load_state(state_path)
        receipt = runtime._run_site(site, day, config, state, None, observe_only=True)
        return receipt["catalog_runs"][-1]

    waiting = run(follower, "2026-12-02")
    assert waiting["status"] == "pending" and waiting["request_count"] == 0
    assert waiting["scopes"][0]["required_observation_owner"] == owner
    failed = run(owner, "2026-12-02")
    assert failed["status"] == "pending"
    assert all(scope["observation_run_id"] == failed["run_id"] for scope in failed["scopes"])
    assert "snapshot_id" not in failed["scopes"][0]
    old_receipt = tmp_path / "receipts" / "2026-12-02" / f"{owner}.json"
    old_bytes = old_receipt.read_bytes()
    unavailable = False
    original = run(owner, "2026-12-07")
    replay = run(follower, "2026-12-07")
    expected_reads = [SOA_BULLETIN.url, ordinary_scope.url] * 2
    assert sends == expected_reads
    assert replay["request_count"] == 0 and replay["status"] == "complete"
    own_scope, non_shared = original["scopes"]
    [scope] = replay["scopes"]
    assert own_scope["observation_owner"] == scope["observation_owner"] == owner
    assert own_scope["observation_run_id"] == scope["observation_run_id"] == original["run_id"]
    assert (
        own_scope["observation_snapshot_id"]
        == scope["observation_snapshot_id"]
        == original["run_id"]
    )
    assert own_scope["observation_execution_id"] == scope["observation_execution_id"]
    assert scope["observation_execution_id"] == original["catalog_execution_id"]
    assert own_scope["observation_sha256"] == scope["observation_sha256"]
    assert non_shared["observation_run_id"] == failed["run_id"]
    assert old_receipt.read_bytes() == old_bytes
    assert scope["reused_prior_execution"]
    assert scope["observation_at"] == original["observed_at"]
    later = run(follower, "2026-12-08")
    assert sends == expected_reads
    assert later["status"] == "pending" and later["request_count"] == 0
    assert later["scopes"][0]["required_observation_owner"] == owner
    assert "observation_at" not in later["scopes"][0]
    assert later["scopes"][0]["last_complete"] == scope["snapshot_id"]
    assert runtime._load_receipts(tmp_path / "receipts")[("2026-12-08", follower)]


def test_indirect_bulletin_discovery_keeps_old_and_current_sources_while_waiting(
    tmp_path, monkeypatch
):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.collection_site_skills import SOA_BULLETIN
    from tests.test_source_portal_daily import _processed

    site_id = "soa-ai-topic-landing"
    seed = runtime.SITE_SKILLS[site_id][1][0].url
    older_source = "https://www.soa.org/resources/research-reports/2024/previous/"
    sent = []

    def request(crawler, url, **_kwargs):
        crawler._account_http(url)
        sent.append(url)
        return body((SOA_BULLETIN.url, "Research Bulletin")), {"content-type": "text/html"}, url

    monkeypatch.setattr(runtime._BudgetCrawler, "_request", request)
    monkeypatch.setattr(runtime, "_process_articles", lambda *_args, **_kwargs: _processed())
    monkeypatch.setattr(runtime, "_write_catalog_source_sightings", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(runtime, "_catalog_material_events", lambda *_args, **_kwargs: [])
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path / "data"), "targets": {}}
    state_path = runtime._state_path(config)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    state = runtime._load_state(state_path)
    old = {
        "url": SOA_BULLETIN.url,
        "kind": "page",
        "depth": 1,
        "referrer": older_source,
        "title": "Prior bulletin link",
        "attempts": 1,
        "last_error": "HTTP 503",
    }
    state["sites"][site_id] = {
        "cursor": 1,
        "queue": [
            {**old, "attempts": 0},
            old,
            {
                **old,
                "url": SOA_BULLETIN.url.rstrip("/"),
                "referrer": SOA_BULLETIN.url,
                "depth": 0,
                "attempts": 2,
                "last_error": "Prior direct read failed",
            },
        ],
        "catalog_frontier": {"cursor": 0, "queue": [], "retry_queue": [old]},
    }
    for day in ("2026-12-02", "2026-12-03"):
        receipt = runtime._run_site(site_id, day, config, state, None)["catalog_runs"][-1]
        assert receipt["request_count"] == 1
        assert [scope["url"] for scope in receipt["scopes"]] == [seed, SOA_BULLETIN.url]
        shared = receipt["scopes"][1]
        assert shared["status"] == "pending"
        assert shared["required_observation_owner"] == "soa-ai-bulletin-focused"
        assert not shared.get("observation_run_id")
        by_parent = {row["parent_url"]: row for row in shared["discovery_sources"]}
        assert set(by_parent) == {older_source, seed}
        assert by_parent[seed]["parent_sha256"]
        assert by_parent[seed]["source_site"] == site_id
        assert by_parent[older_source]["source"] == "legacy_discovery_cursor"
        state = runtime._load_state(state_path)
        site_state = state["sites"][site_id]
        assert (
            site_state["cursor"]
            == site_state["catalog_frontier"]["history_progress"]["legacy_cursor"]
            == 1
        )
        assert not runtime._pending_capture_frontier(site_state["catalog_frontier"])
        candidate = site_state["catalog"]["candidates"][SOA_BULLETIN.url]
        assert candidate["attempts"] == 1 and candidate["last_error"] == "HTTP 503"
        direct = site_state["catalog"]["candidates"][SOA_BULLETIN.url.rstrip("/")]
        assert direct["attempts"] == 2 and not direct["sources"]
    assert sent == [seed, seed]


def test_old_captured_body_still_has_independent_version_verification_to_resume():
    from ai_actuarial import local_collection_runtime as runtime

    url, page = ENTRY + "report.pdf", ENTRY + "new-introduction/"
    candidate = {
        "lane": "history",
        "state": "captured",
        "generation": "legacy",
        "article_key": "old",
        "sources": [{"parent_url": ENTRY, "kind": "file", "title": "Old title"}],
    }
    inventory = {"candidates": {url: candidate}}
    pending = {
        "url": url,
        "kind": "document",
        "title": "Report",
        "referrer": page,
        "attempts": 2,
        "last_error": "HTTP Error 404",
        "discovery_metadata": {
            "catalog_generation": "legacy",
            "catalog_lane": "changed",
            "catalog_primary_body": True,
            "catalog_attachment_sources": [{"parent_url": page, "parent_sha256": "d" * 64}],
        },
    }
    state = {"queue": [pending], "cursor": 0}
    runtime._save_catalog_progress(inventory, state)
    assert candidate["article_key"] == "old"
    assert [source["parent_url"] for source in candidate["sources"]] == [ENTRY, page]
    assert runtime._catalog_frontier(inventory, state, {}, "2026-12-03") == [pending]
    summary = runtime._catalog_run_summary(
        inventory, {"status": "complete"}, None, capture_state=state
    )
    assert summary["changed_remaining"] == summary["retry_remaining"] == 1
    assert summary["collection_stops"][0]["error"] == "HTTP Error 404"


def test_iaba_discovery_is_limited_to_public_articles_meetings_and_professional_events():
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["iaba"]
    base = "https://www.blackactuaries.org"
    issue = "/wp-content/uploads/2026/10/Voices-of-IABA-Vol-2.pdf"
    article = "/voices-of-iaba/when-numbers-meet-impact-2/"
    annual = "/events/2027-annual-meeting/"
    webinar = "/events/actuarial-ai-webinar/"
    paths = [
        issue,
        article,
        annual,
        webinar,
        "/events/boot-camp/",
        "/events/scholarship-application/",
        "/voices-of-iaba/page/2/",
        "/wp-content/uploads/2026/10/sponsor-list.pdf",
        "https://other.example/voices-of-iaba/foreign/",
        "https://other.example" + issue,
    ]
    raw = body(*[(path, "Read More") for path in paths]).replace(b"<main>", b'<main id="content">')
    scopes = {s.url: s for s in runtime.SITE_SKILLS["iaba"][1]}
    for path, wanted in [
        ("/voices-of-iaba/", {issue, article}),
        ("/annual-meeting/", {annual}),
        ("/events-calendar/", {annual, webinar, issue}),
    ]:
        scope = scopes[base + path]
        rows, _ = runtime._catalog_parse_observation(site, scope, {"url": scope.url}, raw)
        assert {row["url"] for row in rows} == {base + p for p in wanted}
        assert all(row["parent_url"] == scope.url for row in rows)
        assert [row["url"] for row in rows if row["kind"] == "file"] == (
            [base + issue] if issue in wanted else []
        )


def test_sia_fac_two_directories_share_one_card_but_keep_independent_baselines():
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.source_portals import SIA_FAC_ENTRY_LINKS, SOURCE_PORTALS_BY_KEY

    site = runtime.SITES["sia-italy"]
    portal = SOURCE_PORTALS_BY_KEY["sia-fac"]
    language, scopes = runtime.SITE_SKILLS[site.site_id]
    assert language == "it"
    assert site.seeds == portal.capture_urls == tuple(scope.url for scope in scopes)
    assert [entry["url"] for entry in SIA_FAC_ENTRY_LINKS] == list(site.seeds)
    current, archive = scopes
    raw = [
        b'<table><tr><td><a href="corsi/Circ_FAC_01_2026.pdf">Programma del corso</a>'
        b'<a href="materiale/IA.pdf">Intelligenza artificiale</a>'
        b'<a href="corsi_fac_archivio.htm">Archivio</a></td></tr></table>',
        body(
            ("materiale/IA.pdf", "Intelligenza artificiale"),
            ("corsi/corso_01-19_FAC.htm", "Programma"),
            ("materiale/Fac2-23/reserve.xlsx", "Reserving"),
            ("materiale/2019.pptx", "Slides"),
            ("materiale/programma.zip", "Code"),
            ("materiale/allegati.rar", "Archive"),
            ("https://other.example/materiale/2019.pdf", "External"),
            ("corsi/iscrizione.htm", "Registration"),
        ),
    ]
    inventory = {}
    when = dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc)
    for run in ("initial", "repeat"):
        for scope, content in zip(scopes, raw, strict=True):
            rows, pages = runtime._catalog_parse_observation(
                site, scope, {"url": scope.url}, content
            )
            assert len(rows) == (2 if scope == current else 4)
            assert not pages
            snapshot = catalog.finish_scope(inventory, scope, run, when.isoformat(), rows, [])
            assert not snapshot["changes"]
            capture = runtime._source_portal_observation(portal, scope.url, content, when)
            assert capture["complete"] and capture["scope_key"] == catalog.scope_key(scope)
            assert {e["url"] for e in capture["entries"]} == {e["url"] for e in rows}
    assert len(inventory["scopes"]) == 2
    assert len(inventory["candidates"]) == 5
    assert {c["lane"] for c in inventory["candidates"].values()} == {"history"}
    assert (
        len(inventory["candidates"]["https://www.sia-attuari.it/materiale/IA.pdf"]["sources"]) == 2
    )


def test_retirement_preserves_historical_plans_and_continuous_active_rotation(monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime

    flow = runtime._load_flow_module()
    old = "istituto-italiano-degli-attuari"
    assert old in flow.make_plan(dt.date(2026, 12, 9))["baseline_sites"]
    assert tuple(runtime.SITES) == flow.ACTIVE_SITES
    day = dt.date(2026, 12, 13)
    assert "eaa" in flow.baseline_sites(day)
    assert "sia-italy" in flow.baseline_sites(day + dt.timedelta(days=1))
    assert flow.baseline_sites(day - dt.timedelta(days=1)) == list(flow.SITES[:6])
    monkeypatch.setattr(flow, "_active_failure_cases", lambda *_: {"old": {"site_id": old}})
    receipts = {("2026-12-09", old): {"date_local": "2026-12-09"}}
    for i in range(38):
        plan = flow.make_plan(day + dt.timedelta(days=i), receipts)
        assert len(set(plan["baseline_sites"])) == 6
        assert old not in [item["site_id"] for item in plan["items"]]
    for i in range(-6, 32):
        week = {s for j in range(7) for s in flow.baseline_sites(day + dt.timedelta(days=i + j))}
        # The first mixed window ends before SIA first runs on Dec 14.
        assert set(runtime.SITES) - ({"sia-italy"} if i == -6 else set()) <= week


def test_india_catalog_replay_keeps_existing_www_pdf_candidate():
    from ai_actuarial import local_collection_runtime as runtime

    site = runtime.SITES["iai"]
    scope, *_ = runtime.SITE_SKILLS["iai"][1]
    url = "https://www.actuariesindia.org/sites/default/files/actuarial-research-report.pdf"
    raw = body((url, "Actuarial research report"))
    old_entries, _ = catalog.parse_catalog_page(scope, scope.url, raw, {}, lambda url: url)
    inventory = {}
    catalog.finish_scope(inventory, scope, "old", "2026-12-14", old_entries, [])
    inventory["candidates"][url].update(attempts=1, last_error="certificate verify failed")

    new_entries, _ = runtime._catalog_parse_observation(site, scope, {"url": scope.url}, raw)
    replay = catalog.finish_scope(inventory, scope, "replay", "2026-12-15", new_entries, [])

    assert new_entries == old_entries
    assert not replay["changes"]
    assert list(inventory["candidates"]) == [url]
    assert inventory["candidates"][url]["attempts"] == 1
