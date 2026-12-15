import datetime as dt
import hashlib
import ipaddress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest

from ai_actuarial import crawler as base
from ai_actuarial import local_collection_runtime as runtime
from ai_actuarial.security.url_safety import SafeUrlResolution
from tests.test_publication_dates import _cover

DAY = dt.date(2026, 12, 2)
SITE = "soa"
TITLE = "Artificial Intelligence in Actuarial Practice"
REPORTS = "/resources/research-reports/2026/"


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    sent = []
    replies = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            sent.append(self.path)
            status, content_type, data = replies[self.path].pop(0)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", data)
            else:
                self.send_header("Content-Type", content_type)
            self.end_headers()
            if status != 302:
                self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://publisher.test:{server.server_address[1]}"
    site = runtime.Site(SITE, "collect", (origin + "/catalog/",), ("publisher.test",), 0)
    monkeypatch.setattr(
        base,
        "resolve_safe_http_url",
        lambda url: SafeUrlResolution(
            url, urlsplit(url).hostname, (ipaddress.ip_address("127.0.0.1"),)
        ),
    )
    monkeypatch.setattr(base, "_CURL_CFFI_AVAILABLE", False)
    monkeypatch.setattr("ai_actuarial.capacity.ensure_capacity", lambda **_kwargs: None)
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    replies["/robots.txt"] = [(200, "text/plain", b"User-agent: *\nDisallow:\n")] * 5

    def work(path, lane, kind="document"):
        return {
            "url": origin + path,
            "title": TITLE,
            "kind": kind,
            "depth": 1,
            "referrer": site.seeds[0],
            "discovery_metadata": {"catalog_lane": lane},
        }

    def new_state(work_items):
        return {
            "schema_version": 1,
            "articles": {},
            "target_acks": {},
            "sites": {SITE: {"catalog_frontier": {"queue": work_items}}},
        }

    def capture(state, *, directories=0):
        client = runtime._new_crawler(tmp_path)
        client.begin_site(30)
        client.catalog_site = site
        for index in range(directories):
            path = f"/catalog/{index}/"
            replies[path] = [(200, "text/html", b"<html>Directory</html>")]
            client._request(origin + path, delay_seconds=0)
        frontier = state["sites"][SITE]["catalog_frontier"]
        return runtime._capture(
            site,
            state,
            client,
            tmp_path,
            frontier,
            initial_frontier=frontier["queue"],
            preserve_budget=True,
            intake_day=DAY,
            history_reserve=5,
        )

    def article(path, attachment, date="November 30, 2026"):
        return (
            200,
            "text/html",
            (
                f'<html lang="en"><head><link rel="canonical" href="{origin}{path}"></head>'
                f"<main><h1>{TITLE}</h1><p>Published {date}</p><p>This research report studies model validation "
                "for insurance and pension systems. It provides practical guidance and evidence.</p>"
                f'<a href="{attachment}">Download the full report</a></main></html>'
            ).encode(),
        )

    try:
        yield origin, replies, sent, work, new_state, capture, state_path, article
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def pdf_with_date(date):
    return _cover(
        TITLE,
        TITLE,
        f"Published: {date}",
        "This actuarial research report examines artificial intelligence in application and validation.",
    )


def test_collection_budget_pause_learns_enough_for_a_redirected_body(publisher):
    origin, replies, sent, work, new_state, capture, state_path, _article = publisher
    primary, middle, final = (REPORTS + name for name in ("main.pdf", "redirect.pdf", "actual.pdf"))
    replies[primary] = [(302, "", middle)] * 2
    replies[middle] = [(302, "", final)] * 2
    document = pdf_with_date("November 30, 2026")
    archival_doc = pdf_with_date("January 5, 2018")
    replies[final] = [(200, "application/pdf", document)]
    history = [f"{REPORTS}archive-{index}.pdf" for index in range(18)]
    for path in history:
        replies[path] = [(200, "application/pdf", archival_doc)]
    state = new_state([work(primary, "changed"), *[work(path, "history") for path in history]])
    first = capture(state, directories=22)
    assert first["request_count"] == len(sent) == 30 and final not in sent
    assert first["collection_progress"]["history"]["finished"] == 5
    state = runtime._load_state(state_path)
    frontier = state["sites"][SITE]["catalog_frontier"]
    pending = runtime._pending_capture_frontier(frontier)
    paused = next(row for row in pending if row["url"] == origin + primary)
    paused["discovery_metadata"]["catalog_generation"] = "archived"
    rebuilt = runtime._catalog_frontier(
        {
            "candidates": {
                origin
                + primary: {
                    "state": "queued",
                    "lane": "changed",
                    "generation": "archived",
                    "sources": [
                        {"title": TITLE, "kind": "file", "parent_url": origin + "/catalog/"}
                    ],
                }
            }
        },
        frontier,
        {},
        DAY.isoformat(),
    )
    assert (
        next(row for row in rebuilt if row["url"] == origin + primary)["budget_request_floor"] == 3
    )
    frontier.update(queue=rebuilt, visited=[], cursor=0, retry_queue=[])
    sent.clear()
    second = capture(state, directories=22)
    assert final in sent and sent.count(final) == 1
    assert second["request_count"] == len(sent) <= 30
    assert second["collection_progress"]["history"]["finished"] > 0
    assert any(row["url"] == origin + final for row in second["downloads"])


def test_second_introduction_attaches_to_the_same_failed_primary_job(publisher):
    origin, replies, sent, work, new_state, capture, state_path, article = publisher
    first, second, primary = (REPORTS + name for name in ("intro-one/", "intro-two/", "body.pdf"))
    replies[first], replies[second] = [article(first, primary)], [article(second, primary)]
    replies[primary] = [
        (503, "text/plain", b"Unavailable"),
        (200, "application/pdf", pdf_with_date("November 30, 2026")),
    ]
    state = new_state(
        [work(first, "changed", "page"), work(second, "changed", "page"), work(primary, "history")]
    )
    capture(state)
    assert sent == ["/robots.txt", first, primary, second]
    state = runtime._load_state(state_path)
    [retry] = state["sites"][SITE]["catalog_frontier"]["retry_queue"]
    assert retry["attempts"] == 1 and "503" in retry["last_error"]
    sources = retry["discovery_metadata"]["catalog_attachment_sources"]
    assert [source["parent_url"] for source in sources] == [origin + first, origin + second]
    sent.clear()
    [body] = capture(state)["downloads"]
    assert sent == ["/robots.txt", primary]
    assert [source["parent_url"] for source in body["catalog_version_sources"]] == [
        origin + first,
        origin + second,
    ]


def test_verified_old_originals_finish_as_history_but_preserve_request_lane(publisher):
    origin, replies, sent, work, new_state, capture, _state_path, article = publisher
    old_intro, old_body = (REPORTS + name for name in ("old-report/", "old-body.pdf"))
    replies[old_intro] = [article(old_intro, old_body, "January 5, 2018")]
    replies[old_body] = [(200, "application/pdf", pdf_with_date("January 5, 2018"))]
    state = new_state([work(old_intro, "changed", "page"), work(old_body, "changed")])
    output = capture(state)
    assert sent == ["/robots.txt", old_intro, old_body]
    assert [
        row["collection_priority"][SITE]["publication_date"] for row in output["downloads"]
    ] == [
        "2018-01-05",
        "2018-01-05",
    ]
    assert output["collection_progress"]["changed"]["requests"] == 3
    assert output["collection_progress"]["changed"]["finished"] == 0
    assert output["collection_progress"]["history"]["finished"] == 2
    assert state["sites"][SITE]["catalog_frontier"]["history_progress"] == {
        "after": origin + old_body,
        "finished": 2,
    }


def test_every_download_gets_a_processing_attempt_after_restarting(publisher, monkeypatch):
    origin, replies, _sent, work, new_state, capture, state_path, article = publisher
    intro = REPORTS + "report/"
    documents = [f"{REPORTS}report-{index}.pdf" for index in range(9)]
    replies[intro] = [article(intro, documents[0])]
    pdf = pdf_with_date("November 30, 2026")
    for path in documents:
        replies[path] = [(200, "application/pdf", pdf)]
    state = new_state(
        [work(intro, "changed", "page"), *[work(path, "changed") for path in documents]]
    )
    capture(state)
    state = runtime._load_state(state_path)
    downloaded = {origin + path for path in [intro, *documents]}
    assert {row["url"] for row in state["articles"].values()} == downloaded
    first_url, failed_url, interrupted_url = [row["url"] for row in state["articles"].values()][:3]
    backlog = {origin + f"/old-{number}.pdf" for number in range(2)}
    for url in sorted(backlog):
        row = {"url": url, "raw_sha256": "0" * 64, "stage": "downloaded", "discovery_sites": [SITE]}
        state["articles"][runtime._article_identity(row)] = row
    attempts = []

    def prepare(row, *_args, **_kwargs):
        attempts.append(row["url"])
        if row["url"] == failed_url and attempts.count(failed_url) == 1:
            raise TimeoutError("conversion timed out")
        if row["url"] == interrupted_url and attempts.count(interrupted_url) == 1:
            raise KeyboardInterrupt
        return (
            {
                "url": row["url"],
                "raw_sha256": row["raw_sha256"],
                "content_version_id": row["url"],
                "markdown_text_variant_id": row["raw_sha256"],
                "markdown_sha256": row["raw_sha256"],
                "categories": [{"key": "other"}],
                "ai_candidate": False,
            },
            True,
            True,
        )

    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: None)
    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)
    with pytest.raises(KeyboardInterrupt):
        runtime._process_articles(
            SITE, state, {}, None, preview=False, article_limit=1, prioritize_catalog=True
        )
    state = runtime._load_state(state_path)
    assert attempts == [first_url, failed_url, interrupted_url]
    still_due = downloaded - {first_url, failed_url}
    assert {
        row["url"] for row in state["articles"].values() if row.get("processing_due")
    } == still_due
    [failed] = [row for row in state["articles"].values() if row["stage"] == "pending_retry"]
    assert failed["url"] == failed_url and failed["last_error"] == "conversion timed out"

    result = runtime._process_articles(
        SITE, state, {}, None, preview=False, article_limit=1, prioritize_catalog=True
    )
    assert set(attempts[3:-1]) == still_due
    assert len(attempts) == len(downloaded) + 2
    assert result["pending_article_count"] == 2
    assert not result["article_errors"]
    state = runtime._load_state(state_path)
    assert all("processing_due" not in row for row in state["articles"].values())
    runtime._process_articles(
        SITE, state, {}, None, preview=False, article_limit=2, prioritize_catalog=True
    )
    assert all(row["stage"] == "complete" for row in state["articles"].values())
    assert attempts.count(failed_url) == 2


def test_redownloading_a_failed_version_keeps_it_in_normal_retry(publisher):
    _origin, replies, _sent, work, new_state, capture, state_path, _article = publisher
    document = REPORTS + "retry.pdf"
    replies[document] = [(200, "application/pdf", pdf_with_date("November 30, 2026"))] * 2
    state = new_state([work(document, "changed")])
    [captured] = capture(state)["downloads"]
    assert captured.pop("processing_due") is True
    captured["stage"] = "pending_retry"
    runtime._atomic_json(state_path, state)

    state = runtime._load_state(state_path)
    [redownloaded] = capture(state)["downloads"]
    assert redownloaded["stage"] == "pending_retry"
    assert "processing_due" not in redownloaded


def test_historical_conversion_retry_recovers_under_continuous_priority_pressure(
    tmp_path, monkeypatch
):
    state = runtime._load_state(tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: None)
    attempts = []
    fault = {"on": True}

    def add(number, lane="changed"):
        item = {
            "site_id": SITE,
            "url": f"https://www.soa.org/research/{number}/",
            "raw_sha256": f"{number:064x}",
            "stage": "downloaded",
            "discovery_sites": [SITE],
            "collection_priority": {SITE: {"lane": lane, "primary_body": False}},
        }
        state["articles"][runtime._article_identity(item)] = item
        return item

    historic = add(9999, "history")
    historic_url = historic["url"]
    historic_key = runtime._article_identity(historic)

    def prepare(item, *_args, **_kwargs):
        attempts.append(item["url"])
        if fault["on"] and item["url"] == historic_url:
            raise TimeoutError("conversion timeout")
        return (
            {
                "url": item["url"],
                "content_version_id": item["url"],
                "raw_sha256": item["raw_sha256"],
                "markdown_text_variant_id": item["raw_sha256"],
                "markdown_sha256": item["raw_sha256"],
                "categories": [{"key": "other"}],
                "ai_candidate": False,
            },
            True,
            True,
        )

    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)
    runtime._process_articles(SITE, state, {}, None, preview=False, prioritize_catalog=True)
    assert historic["stage"] == "pending_retry"
    fault["on"] = False
    state = runtime._load_state(tmp_path / "state.json")
    another_history = add(9998, "history")
    background = {historic_url, another_history["url"]}
    for number in range(40):
        add(number)
    recovered = set()
    for round_index in range(4):
        for number in range(40 + 15 * round_index, 55 + 15 * round_index):
            add(number)
        attempts.clear()
        result = runtime._process_articles(
            SITE, state, {}, None, preview=False, prioritize_catalog=True
        )
        assert len(attempts) == result["enrichment_candidate_count"] == 8
        assert attempts[0] not in background
        assert not result["article_errors"]
        assert len(background.intersection(attempts)) <= 1
        recovered.update(background.intersection(attempts))
        state = runtime._load_state(tmp_path / "state.json")
    assert recovered == background
    assert state["articles"][historic_key]["stage"] == "complete"
    assert state["articles"][runtime._article_identity(another_history)]["stage"] == "complete"


def test_historical_target_recovery_rotates_after_an_item_specific_failure(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    state = runtime._load_state(state_path)
    hub_records = {}

    def add(year, number, lane):
        url = f"https://www.soa.org/resources/research-reports/{year}/actuarial-ai-{number:02d}.pdf"
        digest = hashlib.sha256(f"Archive original {year}-{number}".encode()).hexdigest()
        identifier = f"{year}-{number}"
        categories = [{"key": "AI"}]
        full = {
            "url": url,
            "raw_sha256": digest,
            "content_version_id": identifier,
            "markdown_text_variant_id": f"variant-{identifier}",
            "markdown_sha256": digest,
            "source_site": SITE,
            "bilingual_metadata": {
                language: {"title": title, "summary": title, "category": "AI", "keywords": ["AI"]}
                for language, title in (("en", "AI actuarial research"), ("zh", "精算研究"))
            },
            "annotation": {"categories": categories},
            "categories": categories,
            "ai_candidate": True,
        }
        key = runtime._article_identity(full)
        state["articles"][key] = {
            "url": url,
            "raw_sha256": digest,
            "stage": "downloaded",
            "discovery_sites": [SITE],
            "collection_priority": {SITE: {"lane": lane}},
        }
        hub_records[url] = full
        return key, full

    old_key, blocked = add(2023, 0, "history")
    next_key, recoverable = add(2023, 1, "history")
    faults = {blocked["url"], recoverable["url"]}
    sends = []
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda url, *_args: hub_records[url])
    monkeypatch.setattr(
        runtime,
        "_prepare_hub_article",
        lambda row, *_args, **_kw: (hub_records[row["url"]], False, False),
    )

    def write(_config, target, rows, _ready_pending, **_kwargs):
        sends.extend((target, row["url"]) for row in rows)
        rejected = [row for row in rows if target == "overseas" and row["url"] in faults]
        accepted = [
            {
                "content_version_id": row["content_version_id"],
                "raw_sha256": row["raw_sha256"],
                "status": "written",
                "metadata_fingerprint": runtime._target_metadata_fingerprint(row),
            }
            for row in rows
            if row not in rejected
        ]
        return {
            "acknowledgements": accepted,
            "ready_status": "succeeded" if accepted else "not_required",
            "failures": [
                {"url": row["url"], "error": "Item rejected by target"} for row in rejected
            ],
        }

    monkeypatch.setattr(runtime, "_stream_target", write)
    runtime._process_articles(SITE, state, {}, None, preview=False, prioritize_catalog=True)
    state = runtime._load_state(state_path)
    assert (
        state["articles"][old_key]["stage"]
        == state["articles"][next_key]["stage"]
        == "hub_verified"
    )
    faults.remove(recoverable["url"])
    for number in range(60):
        add(2026, number, "changed")
    runtime._atomic_json(state_path, state)
    sends.clear()
    retried = []
    for _ in range(2):
        state = runtime._load_state(state_path)
        result = runtime._process_articles(
            SITE, state, {}, None, preview=False, prioritize_catalog=True
        )
        assert result["reuse_candidate_count"] == 24 and result["enrichment_candidate_count"] == 0
        assert result["duplicates"] == 24 and result["new_versions"] == 0
        assert all(
            target == "overseas"
            for target, url in sends
            if url in {blocked["url"], recoverable["url"]}
        )
        retried.extend(url for _, url in sends if url in {blocked["url"], recoverable["url"]})
        sends.clear()
    state = runtime._load_state(state_path)
    assert retried == [blocked["url"], recoverable["url"]]
    assert state["articles"][old_key]["stage"] == "hub_verified"
    assert state["articles"][next_key]["stage"] == "complete"
    next_ack = state["target_acks"][runtime._target_ack_key("overseas", recoverable)]
    assert next_ack["status"] == "acknowledged" and next_ack["ready_pending"] is False


@pytest.mark.parametrize("second_limit", [5, 4])
def test_normal_short_soa_round_keeps_history_runnable_after_learning_redirect_floor(
    publisher, tmp_path, monkeypatch, capsys, second_limit
):
    import json

    from ai_actuarial.collection_catalog import Scope
    from tests.test_source_portal_daily import _processed

    origin, replies, sent, _work, _new_state, _capture, _state_path, _article = publisher
    scope = Scope(origin + "/catalog/", REPORTS)
    monkeypatch.setitem(
        runtime.SITES,
        SITE,
        runtime.Site(SITE, "collect", (scope.url,), (urlsplit(origin).hostname,), 0),
    )
    monkeypatch.setitem(runtime.SITE_SKILLS, SITE, ("en", (scope,)))
    monkeypatch.setattr(runtime, "_connection_url", lambda _path: None)
    monkeypatch.setattr(runtime, "_process_articles", lambda *_args, **_kwargs: _processed())
    monkeypatch.setattr(runtime, "_write_catalog_source_sightings", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(runtime, "_catalog_material_events", lambda *_args, **_kwargs: [])
    config = tmp_path / "fixture-config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(tmp_path),
                "data_root": str(tmp_path),
                "targets": {},
                "hub_connection_file": str(tmp_path / "fixture-hub"),
            }
        ),
        encoding="utf-8",
    )
    history, middle, actual, other = (
        REPORTS + name
        for name in ("archive.pdf", "archive-hop.pdf", "archive-final.pdf", "other-old.pdf")
    )
    additions = [REPORTS + f"new-{i}.pdf" for i in range(4)]
    baseline = [(history, "Archived research report"), (other, "Another archived research report")]

    def index(entries):
        links = "".join(f'<a href="{url}">{title}</a>' for url, title in entries)
        return 200, "text/html", f"<main>{links}</main>".encode()

    next_index = index(baseline + [(url, "Recent research report") for url in additions])
    replies["/catalog/"] = [index(baseline), next_index, next_index]
    replies[history] = [(302, "", middle)] * 2
    replies[middle] = [(302, "", actual)] * 2
    for url in [actual, other, *additions]:
        date = "January 5, 2018" if url in {actual, other} else "November 30, 2026"
        replies[url] = [(200, "application/pdf", pdf_with_date(date))]

    def run(date, cap, *options):
        sent.clear()
        exit_code = runtime.main(
            [
                "run-site",
                "--site",
                SITE,
                "--date",
                date,
                "--config",
                str(config),
                "--request-limit",
                str(cap),
                "--json",
                *options,
            ]
        )
        assert exit_code in {0, 2}
        [receipt] = json.loads(capsys.readouterr().out)["catalog_runs"]
        assert receipt["request_count"] == len(sent) <= cap
        return receipt

    run("2026-12-02", 5, "--observe-only")
    first = run("2026-12-03", 5)
    assert sent == ["/robots.txt", "/catalog/", additions[0], history, middle]
    assert first["history_cursor"]["finished"] == 0
    state_path = tmp_path / "runtime-state.json"
    state = runtime._load_state(state_path)
    frontier = state["sites"][SITE]["catalog_frontier"]
    pending = runtime._pending_capture_frontier(frontier)
    assert (
        next(item for item in pending if item["url"] == origin + history)["budget_request_floor"]
        == 3
    )

    second = run("2026-12-04", second_limit)
    assert second["history_cursor"]["finished"] == 1, (sent, second["collection_progress"])
    assert second["collection_progress"]["history"]["finished"] == 1
    assert (
        runtime._load_receipts(tmp_path / "receipts")[("2026-12-04", SITE)]["catalog_runs"][-1]
        == second
    )
    if second_limit == 5:
        assert sent == ["/robots.txt", "/catalog/", history, middle, actual]
    else:
        assert other in sent and not {history, middle, actual}.intersection(sent)
        saved = runtime._load_state(state_path)
        pending = runtime._pending_capture_frontier(saved["sites"][SITE]["catalog_frontier"])
        assert (
            next(item for item in pending if item["url"] == origin + history)[
                "budget_request_floor"
            ]
            == 3
        )


@pytest.mark.parametrize("same_attempt", [True, False])
def test_late_source_requires_exact_attachment_evidence_from_its_capture_attempt(
    publisher, monkeypatch, tmp_path, same_attempt
):
    from pathlib import Path

    from ai_actuarial import content_hub as hub
    from ai_actuarial import report_materials as materials
    from tests.test_report_materials import _database, _ingest, _schema

    origin, replies, sent, work, new_state, capture, state_path, article = publisher
    first, second, primary = (
        REPORTS + name for name in ("first-source/", "later-source/", "body.pdf")
    )
    _, _, secondary_page = article(second, primary)
    replies[first] = [article(first, primary)]
    replies[second] = [
        (200, "text/html", secondary_page.replace(b"Download the full report", b"Supplement PDF"))
    ]
    replies[primary] = [(200, "application/pdf", pdf_with_date("November 30, 2026"))]
    if same_attempt:
        state = new_state(
            [
                work(first, "changed", "page"),
                work(second, "changed", "page"),
                work(primary, "history"),
            ]
        )
        output = capture(state)
        assert not output["errors"]
        assert sent == ["/robots.txt", first, primary, second]
        downloads = output["downloads"]
    else:
        history = [REPORTS + f"backlog-{i}.pdf" for i in range(7)]
        old_pdf = pdf_with_date("January 5, 2018")
        for path in history:
            replies[path] = [(200, "application/pdf", old_pdf)]
        state = new_state(
            [
                work(first, "changed", "page"),
                work(primary, "history"),
                *[work(path, "history") for path in history],
            ]
        )
        output = capture(state, directories=21)
        assert output["budget_exhausted"] and not output["errors"]
        assert sent[22:24] == [first, primary]
        downloads = output["downloads"]
        state = runtime._load_state(state_path)
        frontier = state["sites"][SITE]["catalog_frontier"]
        round_key = frontier["material_round"]
        frontier["queue"].append(work(second, "changed", "page"))
        sent.clear()
        output = capture(state)
        assert not output["errors"] and primary not in sent and second in sent
        assert frontier["material_round"] == round_key
        downloads += output["downloads"]

    db = _database(tmp_path, "late-same-attempt-relationships")
    options = {"schema": _schema(db), "database_url": db}
    hub.apply_content_hub_schema(db, schema=options["schema"])
    root = state_path.parent
    originals = {
        row["url"]: _ingest(
            db, root, row["url"], Path(row["artifact_path"]).read_bytes(), title=row["title"]
        )
        for row in downloads
        if row["url"] in {origin + first, origin + second, origin + primary}
    }
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(*args, **(kwargs | options)),
    )

    def read(path):
        record = originals[origin + path]
        return materials.read_report_artifact(
            root, record["content_version_id"], record["raw_sha256"], **options
        )

    state = runtime._load_state(state_path)
    runtime._persist_report_observations(state, {"data_root": root}, db, SITE)
    body = originals[origin + primary]
    if not same_attempt:
        [relation] = read(second)["links"]
        assert relation["status"] == "pending" and relation["reason"] == "source_recheck_required"
        assert relation["target_version_id"] is None
        return
    for path in (first, second):
        [relation] = read(path)["links"]
        assert relation["status"] == "confirmed"
        assert relation["target_version_id"] == body["content_version_id"]
        assert relation["target_sha256"] == body["raw_sha256"]
        assert relation["page_sha256"] == originals[origin + path]["raw_sha256"]
    assert read(second)["links"][0]["role"] == "attachment"
    [body_state] = [row for row in state["articles"].values() if row["url"] == origin + primary]
    assert [source["parent_url"] for source in body_state["catalog_version_sources"]] == [
        origin + first,
        origin + second,
    ]

    sent.clear()
    state = runtime._load_state(state_path)
    frontier = state["sites"][SITE]["catalog_frontier"]
    frontier.update(queue=[], cursor=0, visited=[], retry_queue=[], completed_frontier=False)
    output = capture(state)
    assert not output["errors"] and sent == []
    assert read(second)["links"][0]["target_version_id"] == body["content_version_id"]


@pytest.fixture
def normal_soa_run(publisher, tmp_path, monkeypatch, capsys):
    import json

    from ai_actuarial.collection_catalog import Scope
    from tests.test_source_portal_daily import _processed

    origin, _, sent, _, _, _, _, _ = publisher
    scope = Scope(origin + "/catalog/", REPORTS)
    monkeypatch.setitem(
        runtime.SITES,
        SITE,
        runtime.Site(SITE, "collect", (scope.url,), (urlsplit(origin).hostname,), 0),
    )
    monkeypatch.setitem(runtime.SITE_SKILLS, SITE, ("en", (scope,)))
    monkeypatch.setattr(runtime, "_connection_url", lambda _path: None)
    monkeypatch.setattr(runtime, "_process_articles", lambda *_args, **_kwargs: _processed())
    monkeypatch.setattr(runtime, "_write_catalog_source_sightings", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(runtime, "_catalog_material_events", lambda *_args, **_kwargs: [])
    config = tmp_path / "fixture-config.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state_root": str(tmp_path),
                "data_root": str(tmp_path),
                "targets": {},
                "hub_connection_file": str(tmp_path / "fixture-hub"),
            }
        ),
        encoding="utf-8",
    )

    def run(day, cap, *options):
        sent.clear()
        rc = runtime.main(
            [
                "run-site",
                "--site",
                SITE,
                "--date",
                f"2026-12-0{day}",
                "--config",
                str(config),
                "--request-limit",
                str(cap),
                "--json",
                *options,
            ]
        )
        stdout = json.loads(capsys.readouterr().out)
        assert rc in {0, 2}, stdout
        receipt = stdout["catalog_runs"][-1]
        assert receipt["request_count"] == len(sent) <= cap
        return receipt

    return run


def catalog_index(entries):
    links = "".join(f'<a href="{url}">{title}</a>' for url, title in entries)
    return 200, "text/html", f"<main>{links}</main>".encode()


def test_changed_catalog_pdf_retry_gets_one_slot_ahead_of_unrelated_pages(
    publisher, tmp_path, normal_soa_run
):
    origin, replies, sent, _, _, _, _, _ = publisher
    history = [
        (REPORTS + f"archive-{index:02d}.pdf", f"Archive report {index}") for index in range(20)
    ]
    pdf = REPORTS + "current-report.pdf"
    for path, _ in history:
        replies[path] = [(200, "application/pdf", pdf_with_date("January 8, 2024"))]
    replies["/catalog/"] = [catalog_index(history)]
    normal_soa_run(2, 2)

    entries = [*history, (pdf, "New direct PDF report")]
    replies["/catalog/"].append(catalog_index(entries))
    replies[pdf] = [
        (503, "text/plain", b"Temporary publisher error"),
        (200, "application/pdf", pdf_with_date("November 30, 2026")),
    ]
    failed = normal_soa_run(3, 8)
    assert sent.count(pdf) == 1 and failed["retry_remaining"] == 1
    saved = runtime._load_state(tmp_path / "runtime-state.json")["sites"][SITE]["catalog_frontier"]
    [retry] = [
        row for row in runtime._pending_capture_frontier(saved) if row["url"] == origin + pdf
    ]
    assert retry["attempts"] == 1 and not retry.get("budget_request_floor")
    assert not retry["discovery_metadata"].get("catalog_primary_body")

    retries, finished = [], []
    for day in (4, 5):
        for index in range(6):
            path = REPORTS + f"new-report-{day}-{index}/"
            entries.append((path, f"New introduction {day}-{index}"))
            replies[path] = [
                (
                    200,
                    "text/html",
                    (
                        f"<main><h1>New research introduction {day}-{index}</h1><p>Published December 2, 2026</p>"
                        "<p>This actuarial report studies exposure, model validation and pensions, "
                        "and presents new findings and implications for practitioners.</p></main>"
                    ).encode(),
                )
            ]
        replies["/catalog/"].append(catalog_index(entries))
        receipt = normal_soa_run(day, 8)
        assert receipt["request_count"] == 8
        assert any(path.startswith(REPORTS + "new-report-") for path in sent)
        assert receipt["collection_progress"]["history"]["finished"] >= 3
        retries.append(sent.count(pdf))
        finished.append(receipt["collection_progress"]["changed"]["retries"])
    assert retries == finished == [1, 0]


def test_short_rotation_pairs_new_body_with_short_history_then_resumes_long_history(
    publisher,
    tmp_path,
    normal_soa_run,
):
    origin, replies, sent, _, _, _, _, article = publisher
    intro, pdf, body, later, later_pdf = (
        REPORTS + name
        for name in ("intro/", "body.pdf", "body-final.pdf", "later/", "later-body.pdf")
    )
    history, hop, final, short_history = (
        REPORTS + name
        for name in ("01-archive.pdf", "archive-hop.pdf", "archive-final.pdf", "99-archive.pdf")
    )
    replies[intro] = [article(intro, pdf)]
    replies[later] = [article(later, later_pdf)]
    replies[pdf] = [(302, "", body)]
    replies[body] = [(200, "application/pdf", pdf_with_date("November 30, 2026"))]
    replies[history] = [(302, "", hop)] * 2
    replies[hop] = [(302, "", final)] * 2
    for url in final, short_history:
        replies[url] = [(200, "application/pdf", pdf_with_date("January 5, 2018"))]
    baseline = [(history, "First archived report"), (short_history, "Second archived report")]
    first_change = [*baseline, (intro, "New research report introduction")]
    replies["/catalog/"] = [
        catalog_index(baseline),
        catalog_index(baseline),
        catalog_index(first_change),
        catalog_index([*first_change, (later, "Another new introduction")]),
    ]

    normal_soa_run(2, 4, "--observe-only")
    learning = normal_soa_run(3, 4)
    assert sent == ["/robots.txt", "/catalog/", history, hop]
    assert learning["history_cursor"]["finished"] == 0
    first = normal_soa_run(4, 6)
    assert sent == ["/robots.txt", "/catalog/", intro, pdf, body, short_history]
    assert first["collection_progress"]["changed"]["finished"] == 2
    assert first["collection_progress"]["history"]["finished"] == 1
    state = runtime._load_state(tmp_path / "runtime-state.json")
    frontier = state["sites"][SITE]["catalog_frontier"]
    pending = runtime._pending_capture_frontier(frontier)
    assert (
        next(row["budget_request_floor"] for row in pending if row["url"] == origin + history) == 3
    )
    second = normal_soa_run(5, 6)
    assert sent == ["/robots.txt", "/catalog/", later, history, hop, final]
    assert second["collection_progress"]["changed"]["finished"] == 1
    assert second["collection_progress"]["history"]["finished"] == 1


def test_promoted_periodic_pdf_checks_survive_a_real_503_in_the_normal_entry(
    publisher,
    tmp_path,
    normal_soa_run,
):
    import hashlib

    origin, replies, sent, _, _, _, _, article = publisher
    body, other, intro = (REPORTS + name for name in ("01-main.pdf", "99-other.pdf", "new-intro/"))
    baseline = [(body, "Previously collected main report"), (other, "Another historical report")]
    updated = catalog_index([*baseline, (intro, "New report introduction")])
    replies["/catalog/"] = [catalog_index(baseline), updated, updated]
    old = pdf_with_date("January 5, 2018")
    new = pdf_with_date("November 30, 2026")
    replies[body] = [
        (200, "application/pdf", old),
        (503, "text/plain", b"Temporary publisher error"),
        (200, "application/pdf", new),
    ]
    replies[other] = [(200, "application/pdf", old)] * 2
    replies[intro] = [article(intro, body)]
    normal_soa_run(2, 30)
    first = normal_soa_run(3, 30)
    assert sent == ["/robots.txt", "/catalog/", intro, body]
    assert first["retry_remaining"] == 1
    assert first["collection_stops"][0]["attempts"] == 1
    assert first["collection_stops"][0]["lane"] == "changed"

    second = normal_soa_run(4, 30)
    assert sent.count(body) == 1
    assert second["collection_progress"]["changed"]["retries"] == 1
    state = runtime._load_state(tmp_path / "runtime-state.json")
    archive = state["articles"]
    old_key, new_key = [
        runtime._file_key(origin + body, hashlib.sha256(data).hexdigest()) for data in (old, new)
    ]
    assert old_key != new_key and old_key in archive and new_key in archive
    assert archive[new_key]["collection_priority"][SITE]["version_check"]
    [new_origin] = archive[new_key]["catalog_version_sources"]
    assert new_origin["parent_url"] == origin + intro
    assert new_origin["parent_sha256"] == hashlib.sha256(article(intro, body)[2]).hexdigest()


def test_soa_official_download_cards_distinguish_cover_titles_and_exclude_related_documents(
    monkeypatch,
):
    from io import BytesIO

    from ai_actuarial import report_materials as materials

    page = "https://www.soa.org" + REPORTS + "official-report/"
    pdf = "/globalassets/assets/files/resources/research-report/2026/"
    heading = "Actuarial Assessment of Predictive Models: Findings from the First Study"
    main_card = "Actuarial Assessment of Predictive Models: First Study"
    translation = "Actuarial Assessment of Predictive Models – Simplified Chinese Summary"
    supplementary = "Actuarial Assessment of Predictive Models: Supplement"
    unrelated = "Actuarial Assessment of Predictive Models: Second Study"
    cards = "".join(
        f'<div role="listitem"><a role="button" aria-label="Open PDF Document" '
        f'class="soa-individualcontent-downloads-item" href="{pdf}{url}">'
        f'<h6 class="soa-individualcontent-downloads-itemtitle">{title}</h6>'
        "<div>Download PDF</div></a></div>"
        for url, title in (
            ("report.pdf", main_card),
            ("translated.pdf", translation),
            ("appendix.pdf", supplementary),
            ("other.pdf", unrelated),
        )
    )
    html = (
        f'<html lang="en"><head><link rel="canonical" href="{page}"></head>'
        '<main class="soa-individualcontent-main"><article class="soa-individualcontent-article">'
        f"<h1>{heading}</h1><h2>References</h2>"
        '<aside class="soa-individualcontent-aside"><div class="soa-individualcontent-sidecard">'
        '<h4>Download Materials</h4><div class="soa-individualcontent-downloads" role="list">'
        f'{cards}</div></div><a href="{pdf}nav.pdf">Related report</a></aside></article></main></html>'
    ).encode()

    title, language, valid, links = materials.parse_report_links(
        html, page, pdf_downloads_only=True
    )
    assert title == heading and valid
    main, translated, supplement, other = links
    assert main["anchor"] == main_card
    assert [link["target_url"].split("/")[-1] for link in links] == [
        "report.pdf",
        "translated.pdf",
        "appendix.pdf",
        "other.pdf",
    ]
    assert [
        link["anchor"]
        for link in links
        if materials.report_primary_candidate(link, title, language)
    ] == [main_card]
    assert translated["anchor_language"] == "zh"

    def read_pdf(data):
        return materials.PdfReader(BytesIO(data))

    cover_bytes = _cover(
        "", "1", "Actuarial Assessment of Predictive Models", "Findings from the First Study"
    )
    bad_cover, cover = read_pdf(cover_bytes), read_pdf(cover_bytes)

    def unsupported_font():
        raise LookupError("unknown encoding: /SymbolSetEncoding")

    monkeypatch.setattr(bad_cover.pages[0], "extract_text", unsupported_font)
    assert [materials._role(main, title, language, valid, pdf) for pdf in (bad_cover, cover)] == [
        "unclassified",
        "primary",
    ]
    assert materials._role(translated, title, language, valid, cover) == "translation"
    assert materials._role(supplement, title, language, valid, cover) == "attachment"
    assert materials._role(other, title, language, valid, cover) == "unclassified"
    wrong = read_pdf(_cover("", "1", "Actuarial Assessment of Predictive Models", "Second Study"))
    assert materials._role(main, title, language, valid, wrong) == "unclassified"
    fake_host = page.replace("www.soa.org", "foreign.test")
    assert not materials.parse_report_links(
        html.replace(b"www.soa.org", b"foreign.test"), fake_host, pdf_downloads_only=True
    )[3]


@pytest.mark.parametrize(
    "control",
    [
        '<a href="{url}" download>Download</a>',
        '<button data-download-url="{url}">Download</button>',
    ],
    ids=["download-attribute", "download-button"],
)
@pytest.mark.parametrize(
    "date, lane",
    [("November 30, 2026", "changed"), ("November 30, 2025", "history")],
    ids=["new-page", "historical-page"],
)
@pytest.mark.parametrize("endpoint", ["asset", "download.php", "Download.aspx"])
def test_page_download_stays_a_general_file_after_catalog_rebuild(
    publisher, control, date, lane, endpoint
):
    origin, replies, sent, work, new_state, capture, state_path, article = publisher
    intro, pdf = REPORTS + "page/", f"{REPORTS}{endpoint}?id=7"
    raw = (
        article(intro, pdf, date)[2]
        .replace(f'<link rel="canonical" href="{origin}{intro}">'.encode(), b"")
        .replace(
            f'<a href="{pdf}">Download the full report</a>'.encode(),
            (
                control.format(url=pdf)
                + f'<a href="{REPORTS}ordinary.php?id=9">Download</a>'
                + control.format(url=f"{REPORTS}archive.zip")
                + f'<a href="{REPORTS}archive" download="data.zip">Download</a>'
                + f'<nav>{control.format(url=REPORTS + "navigation")}</nav>'
                + control.format(url="https://outside.test/asset")
                + control.format(url="/member-only/asset")
            ).encode(),
        )
    )
    replies[intro] = [(200, "text/html", raw)]
    replies[pdf] = [
        (200, "text/html", b"<html>Login required</html>"),
        (200, "application/octet-stream", pdf_with_date(date)),
    ]
    state = new_state([work(intro, lane, "page")])
    result = capture(state)
    assert sent == ["/robots.txt", intro, pdf]
    assert len(result["errors"]) == 1
    assert [row["detected_kind"] for row in result["downloads"]] == ["html"]
    state = runtime._load_state(state_path)
    frontier = state["sites"][SITE]["catalog_frontier"]
    [retry] = frontier["retry_queue"]
    assert retry["kind"] == "document" and not retry.get("expected_pdf")
    inventory = {
        "candidates": {
            origin
            + pdf: {
                "state": "queued",
                "lane": "history",
                "generation": "next-day",
                "sources": [{"parent_url": origin + "/catalog/", "kind": "page", "title": TITLE}],
            }
        }
    }
    pending = runtime._catalog_frontier(inventory, frontier, {}, "2026-12-03")
    [job] = pending
    assert job["kind"] == "document" and job["title"] == "Download" and job["attempts"] == 1
    assert not job.get("expected_pdf")
    assert runtime._catalog_work_lane(job) == lane
    frontier.update(queue=pending, cursor=0, visited=[], retry_queue=[], completed_frontier=False)
    [document] = capture(state)["downloads"]
    assert sent.count(pdf) == 2
    assert document["detected_kind"] == "pdf"
    metadata = document["discovery_metadata"]
    assert bool(metadata.get("catalog_page_download")) == (lane == "changed")
    assert not metadata.get("catalog_primary_body")
    [source] = document["catalog_version_sources"]
    assert source["parent_url"] == origin + intro
    assert source["parent_sha256"] == hashlib.sha256(raw).hexdigest()
    assert not runtime._pending_capture_frontier(frontier)


@pytest.mark.parametrize(
    "label, other_label, report_first",
    [
        ("Download the full report", "Appendix PDF", True),
        ("Download PDF", "Appendix PDF", False),
        ("Download the full report", "Download the full paper", False),
    ],
    ids=["explicit-report", "generic-pdf", "ambiguous-reports"],
)
@pytest.mark.parametrize(
    "canonical, declared_pdf",
    [(False, True), (False, False), (True, False)],
    ids=["pdf-button", "download-without-canonical", "download-with-canonical"],
)
def test_page_download_order(publisher, label, other_label, report_first, canonical, declared_pdf):
    origin, replies, sent, work, new_state, capture, _, article = publisher
    intro, report, other = (
        REPORTS + name for name in ("page/", "download.php?id=2", "download.php?id=1")
    )
    raw = article(intro, report)[2]
    if not canonical:
        raw = raw.replace(f'<link rel="canonical" href="{origin}{intro}">'.encode(), b"")
    if declared_pdf:
        control = '<button data-pdf-url="{url}">{label}</button>'
    else:
        control = '<a href="{url}" download>{label}</a>'
        label = label.removesuffix(" PDF")
        other_label = other_label.removesuffix(" PDF")
    raw = raw.replace(
        f'<a href="{report}">Download the full report</a>'.encode(),
        (
            control.format(url=other, label=other_label) + control.format(url=report, label=label)
        ).encode(),
    )
    replies[intro] = [(200, "text/html", raw)]
    pdf = pdf_with_date("November 30, 2026")
    for url in (report, other):
        replies[url] = [(200, "application/octet-stream", pdf)]
    state = new_state([work(intro, "changed", "page")])
    result = capture(state)
    assert sent == ["/robots.txt", intro, *([report, other] if report_first else [other, report])]
    page, *downloads = result["downloads"]
    assert page["detected_kind"] == "html"
    assert len(downloads) == 2
    for document in downloads:
        assert document["detected_kind"] == "pdf"
        assert not document["discovery_metadata"].get("catalog_primary_body")
    queue = state["sites"][SITE]["catalog_frontier"]["queue"]
    assert all(bool(job.get("expected_pdf")) == declared_pdf for job in queue[1:])


def test_new_page_downloads_survive_html_response_and_catalog_rebuild(publisher, monkeypatch):
    origin, replies, sent, work, new_state, capture, state_path, article = publisher
    intro, pdf, later = (REPORTS + name for name in ("page/", "asset?id=7", "later/"))
    raw = (
        article(intro, pdf)[2]
        .replace(f'<link rel="canonical" href="{origin}{intro}">'.encode(), b"")
        .replace(
            f'<a href="{pdf}">Download the full report</a>'.encode(),
            (
                f'<button data-pdf-url="{pdf}">Download PDF</button>'
                f'<a href="{pdf}" aria-label="Open PDF Document"></a>'
                '<button data-pdf-url="https://outside.test/private">Download PDF</button>'
                '<button data-pdf-url="/member-only/report">Download PDF</button>'
                '<nav><button data-pdf-url="/nav">Download PDF</button></nav>'
            ).encode(),
        )
    )
    replies[intro] = [(200, "text/html", raw)]
    replies[later] = [(200, "text/html", b"<main>No additional documents</main>")]
    replies[pdf] = [
        (200, "application/pdf", b"<html>Login required</html>"),
        (200, "application/pdf", pdf_with_date("November 30, 2026")),
    ]
    state = new_state([work(intro, "changed", "page"), work(later, "changed", "page")])
    first = capture(state)
    assert sent == ["/robots.txt", intro, pdf, later]
    assert len(first["errors"]) == 1
    assert [row["detected_kind"] for row in first["downloads"]] == ["html"]
    state = runtime._load_state(state_path)
    frontier = state["sites"][SITE]["catalog_frontier"]
    [retry] = frontier["retry_queue"]
    meta = retry["discovery_metadata"]
    assert meta["catalog_page_download"] and not meta.get("catalog_primary_body")
    page = state["articles"][runtime._article_identity(first["downloads"][0])]
    match = {"url": origin + "/earlier.pdf", "version_id": 24, "score": 0.93}

    def pending(*args, **kwargs):
        assert not kwargs["capture_finished"]
        return {"page_status": "verified", "pdf_suggestions": [match], "links": []}

    monkeypatch.setattr(runtime, "observe_report_page", pending)
    runtime._persist_report_observations(state, {"data_root": "."}, None, SITE)
    assert page["report_pdf_suggestions"] == [match]
    assert meta["catalog_attachment_sources"][0]["parent_sha256"] == hashlib.sha256(raw).hexdigest()
    # A listing may describe the very same opaque URL as a page on the following day.
    monkeypatch.setattr(runtime, "catalog_candidates", lambda *_: [work(pdf, "history", "page")])
    monkeypatch.setattr(runtime, "catalog_revalidation", lambda *_: None)
    pending = runtime._catalog_frontier({}, frontier, {}, "2026-12-03")
    [job] = pending
    assert job["kind"] == "document" and job["expected_pdf"] and job["attempts"] == 1
    assert job["discovery_metadata"]["catalog_lane"] == "changed"
    frontier.update(queue=pending, cursor=0, visited=[], retry_queue=[], completed_frontier=False)
    [body] = capture(state)["downloads"]
    assert body["detected_kind"] == "pdf" and sent.count(pdf) == 2
    assert body["catalog_version_sources"][0]["parent_url"] == origin + intro
    assert not runtime._pending_capture_frontier(frontier)


@pytest.mark.parametrize("changed", [True, False])
def test_title_match_rechecks_only_a_still_linked_version(publisher, monkeypatch, changed):
    origin, replies, sent, work, new_state, capture, _, article = publisher
    intro, pdf = REPORTS + "intro/", REPORTS + "opaque?id=2"
    raw = article(intro, pdf)[2].replace(b"Download the full report", TITLE.encode())
    replies[intro] = [(200, "text/html", raw), (200, "text/html", raw + (b" " if changed else b""))]
    replies[pdf] = [(200, "application/pdf", pdf_with_date("November 30, 2026"))]
    state = new_state([work(intro, "changed", "page")])
    [page] = capture(state)["downloads"]
    match = {"url": origin + pdf, "version_id": 23, "score": 0.96}
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *a, **k: {
            "page_status": "verified",
            "pdf_suggestions": [match],
            "links": [
                {
                    "target_url": origin + pdf,
                    "status": "pending",
                    "role": "unclassified",
                    "page_title": TITLE,
                    "target_version_id": None,
                    "reason": "version_unproven",
                }
            ],
        },
    )
    runtime._persist_report_observations(state, {"data_root": "."}, None, SITE)
    assert page["report_pdf_suggestions"] == [match]
    frontier = state["sites"][SITE]["catalog_frontier"]
    frontier.update(queue=[], visited=[], cursor=0, retry_queue=[], completed_frontier=False)
    capture(state)
    assert sent.count(intro) == 2
    assert sent.count(pdf) == (0 if changed else 1)


@pytest.mark.parametrize("redirect", [True, False])
def test_page_serving_pdf_uses_the_original_response_once(publisher, redirect):
    origin, replies, sent, work, new_state, capture, *_ = publisher
    page = "/article/"
    final = "/actual.pdf" if redirect else page
    if redirect:
        replies[page] = [(302, "", final)]
    pdf = pdf_with_date("November 30, 2026") + b"<![z7["
    replies[final] = [(200, "text/html", pdf)]
    state = new_state([work(page, "history", "page")])
    result = capture(state)
    assert result["errors"] == []
    assert sent == ["/robots.txt", page] + ([final] if redirect else [])
    assert result["request_count"] == len(sent)
    assert result["telemetry"]["files_by_type"] == {"html": 0, "pdf": 1, "other": 0}
    assert result["telemetry"]["pages_visited"] == 0
    (article,) = result["downloads"]
    assert article["url"] == origin + final
    if redirect:
        assert article["source_page_url"] == origin + page
    assert article["raw_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert article["detected_kind"] == "pdf"
    # The PDF cover dates this work within 30 days, moving completion to priority.
    assert result["collection_progress"]["changed"]["finished"] == 1
    assert not result["frontier_remaining"]


@pytest.mark.parametrize("bad_type", ["application/pdf", "text/html"])
def test_page_redirect_to_fake_pdf_is_rejected(publisher, bad_type):
    _origin, replies, _, work, new_state, capture, *_ = publisher
    replies["/article/"] = [(302, "", "/fake.pdf")]
    replies["/fake.pdf"] = [(200, bad_type, b"<html>Please sign in</html>")]
    state = new_state([work("/article/", "changed", "page")])
    result = capture(state)
    assert not result["downloads"]
    assert result["collection_progress"]["changed"]["failed"] == 1
    assert "non-PDF" in result["collection_failures"][0]["error"]
    assert result["frontier_remaining"] == 1


def test_cas_grant_scope_retires_only_legacy_link_after_observed_publications():
    scope = runtime.CAS_GRANTS
    assert scope in runtime.SITE_SKILLS["cas"][1]
    old = "https://www.casact.org/news/research-grants"
    page = b"""<main>
      <a href="/article/cas-and-soa-announce-2027-individual-grants-competition">2027</a>
      <a href="/article/correction-list-2026-individual-research-grant-recipients">Correction</a>
      <a href="/article/casualty-actuarial-society-announces-2026-individual-grant-recipients">2026</a>
      <a href="/article/other">Other</a>
      <a href="https://elsewhere.test/article/grants">External</a></main>"""
    entries, _ = runtime.parse_catalog_page(scope, scope.url, page, {}, runtime._canonical_url)
    assert len(entries) == 3
    candidate = {"generation": "legacy", "state": "queued", "last_error": "HTTP Error 404"}
    inventory = {"candidates": {old: candidate}}
    frontier = {
        "queue": [{"url": old}, {"url": "keep"}, {"url": old}],
        "cursor": 1,
        "retry_queue": [{"url": old}],
    }
    runtime._retire_cas_grants_link(inventory, frontier, {})
    assert candidate["state"] == "queued" and len(frontier["retry_queue"]) == 1
    sources = {row["url"]: [{"scope_id": runtime.scope_key(scope)}] for row in entries}
    grants = runtime._retire_cas_grants_link(inventory, frontier, sources)
    assert grants == set(sources)
    assert not runtime._retire_cas_grants_link(inventory, frontier, sources)
    assert candidate["state"] == "not_collectable" and candidate["replaced_by"] == scope.url
    assert candidate["last_error"] == "HTTP Error 404"
    assert frontier == {"queue": [{"url": old}, {"url": "keep"}], "cursor": 1, "retry_queue": []}


def test_ifoa_legacy_queue_preserves_history_and_prioritizes_replacements():
    from copy import deepcopy

    old_blog = "https://blog.actuaries.org.uk/blog/how-secure-actuarial-internship"
    archive = "https://actuaries.org.uk/system/files/field/document/"
    old_pdf = archive + "IFOA%20Employers%20Directory%20VIDEO%20Interactive.pdf"
    old_guide = archive + "IFO_3821_THE_GUIDE_2019_PRINT%20spreads%20web.pdf"
    old_charter = archive + "ethical-charter"
    captured = archive + "captured.pdf"
    new_pdf, new_guide, new_charter = (
        url.replace("https://", "https://www.", 1) for url in (old_pdf, old_guide, old_charter)
    )
    retired = runtime._IFOA_RETIRED_DISCUSSION
    old_urls = old_blog, old_pdf, old_guide, old_charter, retired
    unrelated = "https://actuaries.org.uk/insight/other/"
    pdf_candidate = {
        "generation": "catalog-run",
        "state": "queued",
        "lane": "history",
        "attempts": 1,
        "sources": [{"kind": "file", "title": "Employer directory", "parent_url": unrelated}],
    }
    inventory = {
        "candidates": {
            **{
                url: {
                    "generation": "legacy",
                    "state": "queued",
                    "lane": "history",
                    "attempts": 2,
                    "last_error": "HTTP Error 404",
                    "sources": [
                        {
                            "kind": "file" if url in (old_pdf, old_guide, old_charter) else "page",
                            "title": "Original",
                            "parent_url": unrelated,
                        },
                    ],
                }
                for url in (*old_urls, unrelated)
            },
            new_pdf: pdf_candidate,
            captured: {"state": "captured", "article_key": "previously-captured"},
        }
    }
    frontier = {
        "queue": [{"url": u} for u in (*old_urls, *old_urls, unrelated)],
        "cursor": len(old_urls),
        "retry_queue": [{"url": u} for u in old_urls],
    }
    expected_pdf = deepcopy(pdf_candidate)
    replacements = runtime._retire_ifoa_legacy_links(inventory, frontier)
    assert replacements == {runtime.IFOA_INTERNSHIP, new_pdf, new_guide, new_charter}
    assert pdf_candidate == expected_pdf
    assert inventory["candidates"][captured] == {
        "state": "captured",
        "article_key": "previously-captured",
    }
    assert runtime._canonical_url(captured) not in inventory["candidates"]
    before = deepcopy((inventory, frontier))
    assert runtime._retire_ifoa_legacy_links(inventory, frontier) == replacements
    assert (inventory, frontier) == before
    assert [item["url"] for item in frontier["queue"]] == [*old_urls, unrelated]
    assert not frontier["retry_queue"]
    assert all(inventory["candidates"][url]["last_error"] == "HTTP Error 404" for url in old_urls)
    assert inventory["candidates"][retired]["retirement_evidence"] == runtime._IFOA_CLOSURE_NOTICE

    ready = runtime._catalog_frontier(
        inventory, frontier, {}, "2026-12-15", replacement_urls=replacements
    )
    assert [row["url"] for row in ready] == [
        new_pdf,
        runtime.IFOA_INTERNSHIP,
        new_guide,
        new_charter,
        unrelated,
    ]
    assert [row["kind"] for row in ready] == ["document", "page", "document", "document", "page"]
    for old, new in (
        (old_blog, runtime.IFOA_INTERNSHIP),
        (old_pdf, new_pdf),
        (old_guide, new_guide),
        (old_charter, new_charter),
    ):
        assert runtime._canonical_url(old) == runtime._canonical_url(new) == new
        assert runtime._queue_identity({"url": old}) == runtime._queue_identity({"url": new})
        assert inventory["candidates"][old]["replaced_by"] == new
    assert runtime._canonical_url(old_guide.replace("https://", "http://", 1)) == new_guide
    site = runtime.SITES["ifoa-uk"]
    assert not runtime._site_candidate_allowed(site, retired)
    assert (
        runtime._canonical_url("https://www.actuaries.org.uk/insight/")
        == "https://actuaries.org.uk/insight/"
    )
    assert runtime._site_candidate_allowed(site, unrelated)


def test_aaa_history_external_redirect_never_dispatched_or_requeued(publisher, monkeypatch):
    origin, replies, sent, work, new_state, capture, *_ = publisher
    replies["/history/"] = [(302, "", "https://other.test/story")]
    row = work("/history/", "history", "page")
    state = new_state([row])
    site = runtime.Site("aaa", "collect", (origin + "/catalog/",), ("publisher.test",), 0)
    original = runtime._capture
    resolve = base.resolve_safe_http_url

    def only_source(url):
        assert urlsplit(url).hostname == "publisher.test"
        return resolve(url)

    monkeypatch.setattr(base, "resolve_safe_http_url", only_source)

    def as_aaa(_site, state, client, *args, **kwargs):
        client.catalog_site = site
        return original(site, state, client, *args, **kwargs)

    monkeypatch.setattr(runtime, "_capture", as_aaa)
    result = capture(state)
    assert sent == ["/robots.txt", "/history/"]
    assert not result["errors"] and not result["downloads"] and not result["frontier_remaining"]
    assert result["external_references"] == [{"url": row["url"], "host": "other.test"}]
    inventory = {"candidates": {row["url"]: {"state": "queued"}}}
    runtime._save_catalog_progress(inventory, state["sites"][SITE]["catalog_frontier"])
    assert inventory["candidates"][row["url"]]["state"] == "not_collectable"


def test_cas_replacement_enters_history_ahead_of_older_backlog(monkeypatch):
    def page(url):
        return {
            "kind": "page",
            "depth": 1,
            "url": url,
            "discovery_metadata": {"catalog_lane": "history"},
        }

    prior = page("https://www.casact.org/article/archive")
    grant = page("https://www.casact.org/article/2027-grants")
    monkeypatch.setattr(runtime, "catalog_candidates", lambda *_: [prior, grant])
    monkeypatch.setattr(runtime, "catalog_revalidation", lambda *_: None)
    queue = runtime._catalog_frontier(
        {}, {"queue": [prior]}, {}, "2026-12-14", replacement_urls={grant["url"]}
    )
    runtime._prioritize_pending_documents(runtime.SITES["cas"], queue, 0)
    assert queue == [grant, prior]
    assert runtime._catalog_work_lane(queue[0]) == "history"


def test_page_redirect_reuses_stored_pdf_and_retains_each_source(publisher):
    origin, replies, sent, work, new_state, capture, *_ = publisher
    pdf = pdf_with_date("November 30, 2026")
    replies["/actual.pdf"] = [(200, "application/pdf", pdf)] * 2
    pages = ["/a/", "/b/"]
    for page in pages:
        replies[page] = [(302, "", "/actual.pdf")]
    state = new_state([work(page, "history", "page") for page in pages])
    assert not capture(state)["errors"]
    (article,) = state["articles"].values()
    assert article["source_page_url"] == origin + pages[0]
    assert {row["parent_url"] for row in article["catalog_version_sources"]} == {
        origin + p for p in pages
    }
    assert all(
        row["version_hint"] == article["raw_sha256"] for row in article["catalog_version_sources"]
    )


def test_source_card_ignores_prior_error_and_includes_unsampled_current_event():
    old = {"url": "https://example.org/old", "lane": "history", "error": "HTTP Error 404"}
    event = {"url": "https://example.org/new", "lane": "changed", "error": "HTTP Error 403"}
    run = {
        "collection_stops": [old],
        "collection_progress": {"history": {"failed": 0}, "changed": {"failed": 1}},
    }
    assert runtime._current_portal_stops(run) == [old]
    run["collection_failures"] = []
    assert runtime._current_portal_stops(run) == [{**old, "error": None}]
    run["collection_failures"] = [event]
    assert runtime._current_portal_stops(run) == [event, {**old, "error": None}]
    assert old["error"] == "HTTP Error 404"


def test_brazil_robots_outage_retains_work_and_next_round_recovers(
    publisher, tmp_path, monkeypatch
):
    from ai_actuarial.collection_catalog import Scope
    from tests.test_source_portal_daily import _processed

    origin, replies, sent, work, *_ = publisher
    site_id = "iba-brazil"
    scope = Scope(origin + "/catalog/", r"\.pdf$")
    site = runtime.Site(site_id, "collect", (scope.url,), ("publisher.test",), 0)
    monkeypatch.setitem(runtime.SITES, site_id, site)
    monkeypatch.setitem(runtime.SITE_SKILLS, site_id, ("pt", (scope,)))
    monkeypatch.setattr(runtime, "_process_articles", lambda *_args, **_kwargs: _processed())
    monkeypatch.setattr(runtime, "_write_catalog_source_sightings", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(runtime, "_catalog_material_events", lambda *_args, **_kwargs: [])

    paths = ["/archive.pdf", "/report.pdf"]
    first, second = (work(path, "history") for path in paths)
    first.update(attempts=2, last_error="prior article failure")
    state = {
        "schema_version": 1,
        "articles": {},
        "target_acks": {},
        "sites": {site_id: {"queue": [first, second]}},
    }
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path), "targets": {}}
    requests = []
    real_open = base.Crawler._open_pinned_http

    def transport(self, url, *args, **kwargs):
        requests.append(urlsplit(url).path)
        if len(requests) <= 2:
            assert requests[-1] == "/robots.txt"
            raise ConnectionRefusedError("fixture publisher connection refused")
        return real_open(self, url, *args, **kwargs)

    monkeypatch.setattr(base.Crawler, "_open_pinned_http", transport)
    failed = runtime._run_site(site_id, "2026-12-15", config, state, None)
    [catalog] = failed["catalog_runs"]
    assert requests == ["/robots.txt", "/robots.txt"] and not sent
    assert catalog["request_count"] == 2
    assert catalog["request_breakdown"] == {"robots": 2}
    assert "fixture publisher connection refused" in catalog["scopes"][0]["error"]
    assert not catalog["collection_failures"]
    assert catalog["collection_progress"]["history"]["attempted"] == 0
    assert not failed["stages"]["downloaded"]["request_budget"]["paused"]
    assert "fixture publisher connection refused" in failed["stages"]["downloaded"]["error"]
    frontier = state["sites"][site_id]["catalog_frontier"]
    assert frontier["cursor"] == 0 and not frontier.get("retry_queue")
    assert {row["url"]: row.get("attempts", 0) for row in frontier["queue"]} == {
        first["url"]: 2,
        second["url"]: 0,
    }

    requests.clear()
    monkeypatch.setattr(base.Crawler, "_open_pinned_http", real_open)
    replies["/catalog/"] = [catalog_index([(path, TITLE) for path in paths])]
    for path in paths:
        replies[path] = [(200, "application/pdf", pdf_with_date("January 5, 2018"))]
    recovered = runtime._run_site(site_id, "2026-12-16", config, state, None)
    [catalog] = recovered["catalog_runs"]
    assert sent[:2] == ["/robots.txt", "/catalog/"]
    assert sorted(sent[2:]) == paths
    assert catalog["request_count"] == len(sent) == 4
    assert catalog["status"] == "complete" and not catalog["collection_failures"]
    assert recovered["stages"]["downloaded"]["count"] == 2


@pytest.mark.parametrize("budget", [1, 3])
def test_brazil_catalog_retries_robots_without_article_queue(
    publisher, tmp_path, monkeypatch, budget
):
    from ai_actuarial.collection_catalog import Scope

    origin, replies, sent, *_ = publisher
    site_id = "iba-brazil"
    scope = Scope(origin + "/catalog/", r"\.pdf$")
    site = runtime.Site(site_id, "collect", (scope.url,), ("publisher.test",), 0)
    monkeypatch.setitem(runtime.SITES, site_id, site)
    monkeypatch.setitem(runtime.SITE_SKILLS, site_id, ("pt", (scope,)))
    replies["/catalog/"] = [catalog_index([("/report.pdf", TITLE)])]
    real_open = base.Crawler._open_pinned_http
    requests = []

    def transport(self, url, *args, **kwargs):
        requests.append(urlsplit(url).path)
        if len(requests) == 1:
            assert requests[-1] == "/robots.txt"
            raise ConnectionRefusedError("fixture transient connection refusal")
        return real_open(self, url, *args, **kwargs)

    monkeypatch.setattr(base.Crawler, "_open_pinned_http", transport)
    state = {"schema_version": 1, "articles": {}, "target_acks": {}, "sites": {}}
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path), "targets": {}}
    observed = runtime._run_site(
        site_id, "2026-12-15", config, state, None, observe_only=True, request_limit=budget
    )
    [catalog] = observed["catalog_runs"]
    assert catalog["request_count"] == len(requests) == budget
    if budget == 1:
        assert requests == ["/robots.txt"] and not sent
        assert catalog["status"] == "pending"
        assert "fixture transient connection refusal" in catalog["scopes"][0]["error"]
    else:
        assert requests == ["/robots.txt", "/robots.txt", "/catalog/"]
        assert sent == requests[1:]
        assert catalog["status"] == "complete"
        assert catalog["request_breakdown"] == {"robots": 2, "directory": 1}
