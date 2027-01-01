from __future__ import annotations

import datetime as dt
import hashlib
import json
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
import pytest

import ai_actuarial.content_hub as hub
import ai_actuarial.local_collection_runtime as runtime
from ai_actuarial.content_hub import (
    ContentHubError,
    apply_content_hub_schema,
    content_hub_read_source_portal_capture,
    content_hub_record_source_portal_capture,
)
from ai_actuarial.source_portals import (
    SOURCE_PORTAL_URLS,
    SOURCE_PORTALS,
    SOURCE_PORTALS_BY_KEY,
    SOURCE_PORTALS_BY_URL,
    source_portal_for_observation,
)
from tests.postgres_helpers import uninitialized_postgres_url_for_path


def _database_schema(tmp_path: Path, name: str) -> tuple[str, str]:
    url = uninitialized_postgres_url_for_path(tmp_path / f"{name}.db")
    connection = psycopg2.connect(url)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            return url, str(cursor.fetchone()[0])
    finally:
        connection.close()


def test_catalog_urls_are_exact_runtime_site_seeds_and_aliases() -> None:
    assert SOURCE_PORTAL_URLS
    monitored = [portal for portal in SOURCE_PORTALS if portal.site_ids]
    assert len(monitored) == 30
    assert "istituto-historical-site" not in SOURCE_PORTALS_BY_KEY
    represented = {site_id for portal in SOURCE_PORTALS for site_id in portal.site_ids}
    assert set(runtime.SITES) - represented == set()
    for portal in monitored:
        assert set(portal.site_ids) <= set(runtime.SITES)
        assert portal.extraction_source_id in runtime.SITES
        site = runtime.SITES[portal.extraction_source_id]
        assert runtime._allowed_host(portal.capture_urls[0], site)
        assert runtime._allowed_path(portal.capture_urls[0], site)
        for url in (portal.url, *portal.capture_urls):
            assert SOURCE_PORTALS_BY_URL[url] == portal
        assert SOURCE_PORTALS_BY_KEY[portal.portal_key] == portal
    assert SOURCE_PORTALS_BY_URL["https://www.casact.org/publications-research"].portal_key == (
        "cas-publications-research"
    )
    assert SOURCE_PORTALS_BY_URL["https://www.cia-ica.ca/publications/"].portal_key == (
        "cia-publications"
    )
    assert (
        SOURCE_PORTALS_BY_URL["https://www.actuaries.jp/english/lib/index.html"].portal_key
        == "japan-library"
    )
    assert SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"].extraction_source_id == (
        "soa-ai-topic-landing"
    )
    assert "https://www.actuaries.org.uk/insight/" in SOURCE_PORTAL_URLS


@pytest.mark.parametrize(
    ("raw_source", "source_key", "referrer"),
    [
        ("arxiv", "pending", "https://arxiv.org/abs/2612.34833v1"),
        ("local_docling", "arxiv", "https://www.soa.org/research/papers/"),
    ],
)
def test_arxiv_card_has_no_rotation_or_catalog_capture(raw_source, source_key, referrer) -> None:
    from ai_actuarial.api.services.read import _source_intake_updates

    portal = SOURCE_PORTALS_BY_KEY["arxiv"]
    assert not portal.site_ids and not portal.capture_urls and portal.extraction_source_id is None
    assert portal.url in SOURCE_PORTAL_URLS and portal.url not in SOURCE_PORTALS_BY_URL
    assert "arxiv" not in runtime.SITES
    assert "arxiv" not in runtime._load_flow_module().ACTIVE_SITES
    assert source_portal_for_observation("arxiv", "") is None
    assert source_portal_for_observation("arxiv", "http://arxiv.org/pdf/2612.34833v1") is None
    assert source_portal_for_observation("arxiv", "https://mirror.example/pdf/2612.34833v1") is None
    article = {
        "url": "https://arxiv.org/pdf/2612.34833v1",
        "source_site": raw_source,
        "source_key": source_key,
        "source_page_url": referrer,
        "first_seen": "2027-01-01T15:22:23Z",
    }
    records = _source_intake_updates(None, {"arxiv"}, rows=iter([(article, "new", "2026-12-21")]))
    assert records["arxiv"][0]["files"][0]["published_on"] == "2026-12-21"


def test_arxiv_manual_intake_is_visible_on_its_eastern_day_and_in_the_week(tmp_path) -> None:
    from ai_actuarial.api.services.read import list_source_portals, source_portal_daily_intake
    from ai_actuarial.api.services.weekly_updates import (
        generate_weekly_update_summary,
        weekly_intake,
    )
    from ai_actuarial.source_registry import install_registry
    from ai_actuarial.storage import Storage

    db = uninitialized_postgres_url_for_path(tmp_path / "arxiv-intake.db")
    paper = "https://arxiv.org/pdf/2612.34833v1"
    mirror = "https://mirror.example/pdf/2612.34833v1"
    calendar_day = dt.date(2027, 1, 1)
    seed = Path(__file__).resolve().parents[1] / "config/source_registry_seed.json"
    storage = Storage(db)
    try:
        with storage.transaction():
            install_registry(
                storage._conn, json.loads(seed.read_bytes()), target="test", apply=True
            )
        for url in (paper, mirror):
            digest = hashlib.sha256(url.encode()).hexdigest()
            storage.insert_file(
                url,
                digest,
                "Paper title",
                "arxiv",
                None,
                "paper.pdf",
                "/tmp/paper.pdf",
                20,
                "application/pdf",
                published_time="2026-12-21",
            )
            stamp = "2027-01-02T02:00:00+00:00"
            storage._conn.execute(
                "UPDATE files SET first_seen=?, last_seen=? WHERE url=?", (stamp, stamp, url)
            )
            if url == paper:
                storage.upsert_catalog_item(
                    {
                        "url": url,
                        "sha256": digest,
                        "category": "AI",
                        "summary": "Summary",
                        "bilingual_metadata": {
                            "hub_enrichment": {
                                "date_facts": {
                                    "publication_date": {
                                        "value": "2026-12-21",
                                        "semantic": "publication",
                                        "precision": "day",
                                        "evidence": "Submitted on 21 Dec 2026",
                                    }
                                }
                            },
                        },
                    },
                    pipeline_version="manual-intake",
                )
        storage._conn.commit()
        cards = list_source_portals(db_path=db, include_collection_activity=False)["portals"]
        [update] = next(card for card in cards if card["portal_key"] == "arxiv")["updates"]
        assert update["acquired_on"] == calendar_day.isoformat()
        assert update["manual_intake"] and "1 paper" in update["description_en"]
        [entry] = source_portal_daily_intake(db_path=db, day=calendar_day)["intake"]["arxiv"]
        assert (entry["url"], entry["published_on"]) == (paper, "2026-12-21")
        assert source_portal_daily_intake(db_path=db, day=dt.date(2027, 1, 2)) == {"intake": {}}
        generate_weekly_update_summary(
            db_path=db,
            storage=storage,
            period_start="2026-12-28T00:00:00+00:00",
            period_end="2027-01-04T00:00:00+00:00",
            now=dt.datetime(2027, 1, 4, 1, tzinfo=dt.timezone.utc),
        )
        snapshot = storage.get_published_weekly_snapshot_for_period(
            period_start="2026-12-28T00:00:00+00:00",
            period_end="2027-01-04T00:00:00+00:00",
        )
        assert paper in {row["url"] for row, _, _ in weekly_intake(storage, snapshot)}
    finally:
        storage.close()


def test_soa_ai_card_entries_and_fixed_collection_sources() -> None:
    from ai_actuarial.source_portals import SOA_AI_ENTRY_LINKS

    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    assert [entry["url"] for entry in SOA_AI_ENTRY_LINKS] == [
        "https://www.soa.org/programs/ai-resources/",
        "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
        "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/",
    ]
    assert all(entry["title_zh"] and entry["title_en"] for entry in SOA_AI_ENTRY_LINKS)
    assert portal.capture_urls == (SOA_AI_ENTRY_LINKS[0]["url"],)
    assert runtime.SITES[portal.extraction_source_id].seeds == portal.capture_urls
    assert SOA_AI_ENTRY_LINKS[1]["url"] in runtime.SITES["soa-ai-bulletin-focused"].seeds
    assert (
        "https://www.soa.org/research/topics/artificial-intelligence-topic-landing/"
        in SOURCE_PORTAL_URLS
    )
    assert len(runtime.SITES) == 32


def test_ai_resources_capture_uses_live_section_shape_and_partial_safety() -> None:
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 13, 12, tzinfo=ZoneInfo("America/New_York"))
    body = (
        '<nav><a href="/research/unrelated">Navigation</a></nav>'
        '<main><a href="/research/unrelated-main-link">Unrelated main link</a></main>'
        '<section class="nextsteps-block soa-redesign"><h2>Explore AI Resources</h2>'
        '<a class="nextsteps-block-item" href="/research/topics/artificial-intelligence-res-report-list/">'
        "<h4>AI Research Reports</h4></a>"
        '<a class="nextsteps-block-item" href="/prof-dev/pdopportunities/">'
        "<h4>AI Webcasts</h4></a>"
        '<a class="nextsteps-block-item" href="https://getpluggedin.libsyn.com/">'
        "<h4>AI Insights Podcast</h4></a></section>"
    ).encode()
    observed = runtime._source_portal_observation(portal, portal.url, body, at)
    assert observed["complete"] is True
    assert observed["entries"] == [
        {"url": "https://getpluggedin.libsyn.com/", "title": "AI Insights Podcast"},
        {"url": "https://www.soa.org/prof-dev/pdopportunities/", "title": "AI Webcasts"},
        {
            "url": "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
            "title": "AI Research Reports",
        },
    ]
    assert (
        runtime._source_portal_observation(portal, portal.url, body[:-10], at)["complete"] is False
    )
    unrelated = b'<main><a href="/research/unrelated-main-link">Unrelated main link</a></main>'
    unrelated_observation = runtime._source_portal_observation(portal, portal.url, unrelated, at)
    assert unrelated_observation["entries"] == []
    assert unrelated_observation["complete"] is False


def test_soa_report_directory_preserves_year_month_and_one_document_identity() -> None:
    from ai_actuarial.local_collection_runtime import _SoaAiReportsParser

    parser = _SoaAiReportsParser()
    parser.feed(
        '<nav><ul><li><a href="/about/nav">Navigation</a></li></ul></nav>'
        '<main><div class="card__text"><h3>2026</h3><ul class="no_bullet">'
        '<li><strong><a href="/resources/research-reports/soa-member-ai-survey/">'
        "SOA Member AI Survey: Spring 2026</a></strong><br><strong>October</strong></li>"
        '<li><a href="/resources/research-reports/soa-member-ai-survey/">'
        "SOA Member AI Survey: Spring 2026</a><br><strong>October</strong></li>"
        '<li><a href="/resources/research-reports/2025/research-ai-bulletin/">'
        "<b>Actuarial Intelligence Bulletin</b></a><br><b>September</b></li>"
        '</ul><ul><li><a href="/about/other">Other list</a></li></ul></div></main>'
        '<footer><ul><li><a href="/about/footer">Footer</a></li></ul></footer>'
    )
    assert parser.report_links == [
        (
            "/resources/research-reports/soa-member-ai-survey/",
            "SOA Member AI Survey: Spring 2026",
            "2026-10",
        ),
        (
            "/resources/research-reports/2025/research-ai-bulletin/",
            "Actuarial Intelligence Bulletin",
            "2026-09",
        ),
    ]


def test_report_from_directory_and_bulletin_is_collected_once_with_official_period(
    tmp_path: Path, monkeypatch
) -> None:
    site = runtime.SITES["soa-ai-bulletin-focused"]
    directory, bulletin = site.seeds
    report = "https://www.soa.org/resources/research-reports/soa-member-ai-survey/"
    pdf = "https://www.soa.org/globalassets/assets/files/resources/research-report/ai-survey.pdf"
    pages = {
        directory: (
            '<main><div class="card__text"><h3>2026</h3><ul class="no_bullet">'
            f'<li><strong><a href="{report}">SOA Member AI Survey: Spring 2026</a></strong>'
            "<br><strong>October</strong></li></ul></div></main>"
        ).encode(),
        bulletin: f'<main><a href="{report}">SOA Member AI Survey: Spring 2026</a><a href="{pdf}">Survey PDF</a></main>'.encode(),
        report: f'<article><h1>SOA Member AI Survey: Spring 2026</h1><p>Published on: October 29, 2026</p><a href="{pdf}">Survey PDF</a></article>'.encode(),
    }

    class Crawler:
        site_attempts = 0
        site_budget = 4
        caa_cookie = None
        algolia_key = None
        requested: list[str] = []

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            self.requested.append(url)
            return pages[url], {"content-type": "text/html"}, url

        def _download_file(self, url: str, root: Path, **_kwargs):
            self.site_attempts += 1
            self.requested.append(url)
            root.mkdir(parents=True, exist_ok=True)
            raw = b"%PDF-1.4\nNo embedded publication date.\n%%EOF"
            path = root / "survey.pdf"
            path.write_bytes(raw)
            return (
                path,
                {"content-type": "application/pdf"},
                url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    monkeypatch.setattr(
        runtime.WebPageCollector,
        "_extract_text",
        lambda *_args: "Published on: October 29, 2026. " * 8,
    )
    state = {"articles": {}}
    crawler = Crawler()
    result = runtime._capture(site, state, crawler, tmp_path / "data", {}, request_limit=4)
    assert result["errors"] == []
    assert crawler.requested == [directory, bulletin, report, pdf]
    assert len(result["downloads"]) == 2
    assert result["downloads"][0]["discovery_metadata"]["date_hint"] == "2026-10"
    assert result["downloads"][0]["discovery_metadata"]["date_hint_source_page_url"] == directory
    assert b"October 29, 2026" in Path(result["downloads"][0]["artifact_path"]).read_bytes()
    assert result["downloads"][1]["url"] == pdf
    assert result["downloads"][1]["discovery_metadata"]["date_hint"] == "2026-10"
    assert result["downloads"][1]["discovery_metadata"]["date_hint_source_page_url"] == directory


def test_bulletin_summary_period_does_not_pass_to_undated_issue_pdf_links(
    tmp_path: Path, monkeypatch
) -> None:
    site = runtime.SITES["soa-ai-bulletin-focused"]
    directory, bulletin = site.seeds
    issues = (
        (
            "https://www.soa.org/globalassets/assets/files/resources/research-report/2026/2026-07-ait170-aib.pdf",
            "c666d7073e8ba491d384b1e6451f7ea76fa712f27ec7f5e17917ec62748643f7",
            3616,
            "2026-07",
        ),
        (
            "https://www.soa.org/globalassets/assets/files/resources/research-report/2026/2026-03-ait170-ai-bulletin.pdf",
            "f1509e665eb5ed58c6254379f5fa71d166b766785985ce1e38e4ad3722163afd",
            1965,
            "2026-03",
        ),
    )
    direct = "https://www.soa.org/resources/research-reports/2026/direct-ai-report/"
    directory_body = (
        '<main><h3>2026</h3><ul class="no_bullet">'
        f'<li><strong><a href="{bulletin}">Actuarial Intelligence Bulletin</a></strong>'
        "<br><strong>September</strong></li>"
        f'<li><strong><a href="{direct}">Direct AI report</a></strong>'
        "<br><strong>October</strong></li></ul></main>"
    ).encode()
    bulletin_body = (
        "<main>"
        + "".join(f'<a href="{url}">Actuarial Intelligence Bulletin</a>' for url, *_ in issues)
        + "</main>"
    ).encode()

    class Crawler:
        site_attempts = 0
        site_budget = 2
        caa_cookie = None
        algolia_key = None

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            return (
                (directory_body if url == directory else bulletin_body),
                {"content-type": "text/html"},
                url,
            )

        def _download_file(self, *_args, **_kwargs):
            pytest.fail("the bounded regression must not download live issue PDFs")

    articles = {
        runtime._file_key(url, sha): {
            "url": url,
            "raw_sha256": sha,
            "stage": "complete",
            "content_version_id": version,
            "publication_date": published,
            "discovery_metadata": {},
            "discovery_sites": [site.site_id],
        }
        for url, sha, version, published in issues
    }
    state = {"articles": articles}
    site_state = {}
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    result = runtime._capture(
        site, state, Crawler(), tmp_path / "data", site_state, request_limit=2, record_portals=False
    )
    assert result["errors"] == []
    pending = {item["url"]: item for item in site_state["queue"]}
    assert pending[bulletin]["discovery_metadata"]["date_hint"] == "2026-09"
    assert pending[direct]["discovery_metadata"]["date_hint"] == "2026-10"
    for url, sha, version, published in issues:
        assert not (pending[url].get("discovery_metadata") or {}).get("date_hint")
        prior = state["articles"][runtime._file_key(url, sha)]
        assert prior["content_version_id"] == version
        assert prior["publication_date"] == published
        assert not prior["discovery_metadata"]
        assert "source_provenance_pending" not in prior

    class IssuePeriodParser(runtime._SoaAiReportsParser):
        def feed(self, data: str) -> None:
            super().feed(data)
            self.report_links = [
                (issues[0][0], "Actuarial Intelligence Bulletin", "2026-07"),
                (issues[1][0], "Actuarial Intelligence Bulletin", ""),
            ]

    monkeypatch.setattr(runtime, "_LinkParser", IssuePeriodParser)
    period_site_state = {}
    runtime._capture(
        site,
        state,
        Crawler(),
        tmp_path / "data-with-issue-period",
        period_site_state,
        request_limit=2,
        record_portals=False,
    )
    period_pending = {item["url"]: item for item in period_site_state["queue"]}
    assert period_pending[issues[0][0]]["discovery_metadata"] == {
        "date_hint": "2026-07",
        "date_hint_source_page_url": bulletin,
    }
    assert not (period_pending[issues[1][0]].get("discovery_metadata") or {}).get("date_hint")


@pytest.mark.parametrize(
    ("issue_path", "published"),
    [
        ("2026-07-ait170-aib.pdf", "2026-07"),
        ("2026-03-ait170-ai-bulletin.pdf", "2026-03"),
    ],
)
def test_completed_bulletin_issue_does_not_ingest_summary_period_as_provenance(
    tmp_path: Path, monkeypatch, issue_path: str, published: str
) -> None:
    hub_url, schema = _database_schema(tmp_path, f"bulletin-{published}")
    apply_content_hub_schema(hub_url, schema=schema)
    site = runtime.SITES["soa-ai-bulletin-focused"]
    directory, bulletin = site.seeds
    issue_url = (
        "https://www.soa.org/globalassets/assets/files/resources/research-report/2026/" + issue_path
    )
    raw = f"%PDF-1.4\n{published} official issue evidence\n%%EOF".encode()
    digest = hashlib.sha256(raw).hexdigest()
    config = {
        "data_root": str(tmp_path / "data"),
        "state_root": str(tmp_path / "state"),
        "targets": {},
    }
    Path(config["data_root"]).mkdir()
    Path(config["state_root"]).mkdir()
    first = hub.ingest_live_article(
        canonical_url=issue_url,
        source_site=site.site_id,
        source_page_url=bulletin,
        title="Actuarial Intelligence Bulletin",
        raw_bytes=raw,
        markdown=f"Official {published} issue evidence.",
        content_type="application/pdf",
        data_root=tmp_path / "data",
        database_url=hub_url,
        schema=schema,
    )
    package = {
        "title": "Actuarial Intelligence Bulletin",
        "summary": f"Official {published} issue",
        "category": "AI",
        "keywords": ["AI"],
    }
    hub.save_live_enrichment(
        content_version_id=first["content_version_id"],
        markdown_text_variant_id=first["markdown_text_variant_id"],
        markdown_sha256=first["markdown_sha256"],
        primary_category="AI",
        bilingual_metadata={"zh": package, "en": package},
        categories=[{"key": "AI", "evidence": [f"Official {published} issue evidence"]}],
        date_facts={
            "publication_date": {
                "value": published,
                "precision": "month",
                "semantic": "publication",
                "evidence": f"Official {published} issue evidence",
                "location": "PDF first page",
            },
            "revision_date": None,
            "document_version_date": None,
        },
        date_review_status="complete",
        date_review_reason=None,
        date_review_unresolved=[],
        recipe="bulletin-period-boundary-test",
        run_id=f"bulletin-{published}",
        database_url=hub_url,
        schema=schema,
    )
    original = hub.content_hub_read_version(issue_url, digest, hub_url, schema=schema)
    prior = {
        "site_id": site.site_id,
        "url": issue_url,
        "source_page_url": bulletin,
        "title": "Actuarial Intelligence Bulletin",
        "raw_sha256": digest,
        "artifact_path": str(runtime._persist_cas(tmp_path / "data", raw, digest)),
        "content_type": "application/pdf",
        "detected_kind": "pdf",
        "stage": "complete",
        "content_version_id": first["content_version_id"],
        "discovery_metadata": {},
        "discovery_sites": [site.site_id],
    }
    directory_body = (
        '<main><h3>2026</h3><ul class="no_bullet"><li><strong>'
        f'<a href="{bulletin}">Actuarial Intelligence Bulletin</a></strong>'
        "<br><strong>September</strong></li></ul></main>"
    ).encode()
    bulletin_body = (
        f'<main><a href="{issue_url}">Actuarial Intelligence Bulletin</a></main>'.encode()
    )

    class Crawler:
        site_attempts = 0
        site_budget = 3
        caa_cookie = None
        algolia_key = None

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            return (
                (directory_body if url == directory else bulletin_body),
                {"content-type": "text/html"},
                url,
            )

        def _download_file(self, url: str, root: Path, **_kwargs):
            self.site_attempts += 1
            root.mkdir(parents=True, exist_ok=True)
            path = root / issue_path
            path.write_bytes(raw)
            return path, {"content-type": "application/pdf"}, url, digest, len(raw)

    state = {
        "articles": {runtime._file_key(issue_url, digest): prior},
        "sites": {site.site_id: {}},
        "target_acks": {},
    }
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state" / "runtime.json")
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: Crawler())
    monkeypatch.setattr(
        runtime, "ingest_live_article", partial(hub.ingest_live_article, schema=schema)
    )
    monkeypatch.setattr(
        runtime,
        "_process_articles",
        lambda *_args, **_kwargs: {
            "candidate_count": 0,
            "pending_article_count": 0,
            "new_versions": 0,
            "duplicates": 0,
            "enriched": 0,
            "ai_candidates": 0,
            "article_errors": [],
            "target": {
                name: {"acknowledged": 0, "pending": 0, "failed": 0, "ready_status": "succeeded"}
                for name in ("china", "overseas")
            },
        },
    )
    monkeypatch.setattr(
        runtime,
        "_sync_source_portals",
        lambda *_args: {"status": "succeeded", "targets": {}, "digests": [], "errors": []},
    )
    runtime._run_site(site.site_id, "2026-11-13", config, state, hub_url, request_limit=3)
    assert len(state["articles"]) == 1
    assert prior["stage"] == "complete"
    assert prior["content_version_id"] == first["content_version_id"]
    assert not prior["discovery_metadata"]
    assert "source_provenance_pending" not in prior
    current = hub.content_hub_read_version(issue_url, digest, hub_url, schema=schema)
    assert current["content_version_id"] == original["content_version_id"]
    assert current["annotation"] == original["annotation"]
    with psycopg2.connect(hub_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute(
                "SELECT source_metadata_json::jsonb->>'date_hint' FROM source_record_map "
                "WHERE content_version_id = %s",
                (first["content_version_id"],),
            )
            assert cursor.fetchall() == [(None,)]


def test_report_directory_period_reaches_hub_capture_metadata(monkeypatch, tmp_path: Path) -> None:
    captured = {}
    monkeypatch.setattr(runtime, "ingest_live_article", lambda **kwargs: captured.update(kwargs))
    runtime._ingest_live_capture(
        {
            "url": "https://www.soa.org/resources/research-reports/soa-member-ai-survey/",
            "site_id": "soa-ai-bulletin-focused",
            "source_page_url": "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
            "title": "SOA Member AI Survey: Spring 2026",
            "content_type": "text/html",
            "discovery_metadata": {"date_hint": "2026-10"},
        },
        {"data_root": str(tmp_path)},
        object(),
        b"report",
        None,
    )
    assert captured["metadata"]["date_hint"] == "2026-10"


def test_report_without_embedded_date_keeps_directory_period_in_hub(tmp_path: Path) -> None:
    hub_url, _schema = _database_schema(tmp_path, "soa-report-period")
    apply_content_hub_schema(hub_url)
    raw = b"%PDF-1.4\nNo publication date in this file.\n%%EOF"
    runtime._ingest_live_capture(
        {
            "url": "https://www.soa.org/resources/research-reports/no-date-report.pdf",
            "site_id": "soa-ai-bulletin-focused",
            "source_page_url": "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
            "title": "Undated report",
            "content_type": "application/pdf",
            "discovery_metadata": {"date_hint": "2026-10"},
        },
        {"data_root": str(tmp_path)},
        hub_url,
        raw,
        None,
    )
    connection = psycopg2.connect(hub_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT source_metadata_json::jsonb->>'date_hint' FROM content_hub.source_record_map "
                "WHERE source_table = 'files' AND source_metadata_json::jsonb->>'title' = 'Undated report'"
            )
            assert cursor.fetchone()[0] == "2026-10"
    finally:
        connection.close()


@pytest.mark.parametrize("kind", ["pdf", "html"])
@pytest.mark.parametrize("existing_hint", [None, "2026-09"])
def test_later_directory_period_reaches_completed_duplicate_without_reprocessing(
    tmp_path: Path, monkeypatch, kind: str, existing_hint: str | None
) -> None:
    hub_url, schema = _database_schema(tmp_path, f"late-period-{kind}-{existing_hint}")
    apply_content_hub_schema(hub_url, schema=schema)
    for name in (
        "ingest_live_article",
        "content_hub_record_source_portal_daily",
        "content_hub_record_source_portal_capture",
        "content_hub_read_source_portal_capture",
    ):
        monkeypatch.setattr(runtime, name, partial(getattr(hub, name), schema=schema))
    site = runtime.SITES["soa-ai-bulletin-focused"]
    directory, bulletin = site.seeds
    report_url = (
        "https://www.soa.org/globalassets/assets/files/resources/research-report/late-ai-study.pdf"
        if kind == "pdf"
        else "https://www.soa.org/resources/research-reports/late-ai-study/"
    )
    directory_link = (
        "https://www.soa.org/resources/research-reports/late-ai-study/"
        if kind == "pdf"
        else report_url
    )
    raw = (
        b"%PDF-1.4\nPublished January 15, 2026.\n%%EOF"
        if kind == "pdf"
        else b"<article><h1>Late AI Study</h1><p>Published January 15, 2026. Actuarial research findings and analysis with substantial source text for the collector.</p></article>"
    )
    markdown = "Published January 15, 2026. Actuarial AI research findings and analysis."
    config = {
        "data_root": str(tmp_path / "data"),
        "state_root": str(tmp_path / "state"),
        "targets": {name: {"host": name} for name in ("china", "overseas")},
    }
    for path in (tmp_path / "data", tmp_path / "state"):
        path.mkdir()
    digest = hashlib.sha256(raw).hexdigest()
    first_site = "soa" if kind == "html" else site.site_id
    prior = {
        "site_id": first_site,
        "url": report_url,
        "source_page_url": (
            SOURCE_PORTALS_BY_KEY["soa-research-topics"].url if kind == "html" else bulletin
        ),
        "title": "Late AI Study",
        "raw_sha256": digest,
        "artifact_path": str(runtime._persist_cas(tmp_path / "data", raw, digest)),
        "content_type": "application/pdf" if kind == "pdf" else "text/html",
        "detected_kind": kind,
        "stage": "complete",
        "discovery_sites": [first_site],
        "discovery_metadata": {"date_hint": existing_hint} if existing_hint else {},
    }
    first = runtime._ingest_live_capture(prior, config, hub_url, raw, markdown)
    prior["content_version_id"] = first["content_version_id"]
    date_facts = {
        "publication_date": {
            "value": "2026-01-15",
            "precision": "day",
            "semantic": "publication",
            "evidence": "Published January 15, 2026",
            "location": "report",
        },
        "revision_date": None,
        "document_version_date": None,
    }
    package = {
        "title": "Late AI Study",
        "summary": "AI research study",
        "category": "AI",
        "keywords": ["AI"],
    }
    hub.save_live_enrichment(
        content_version_id=first["content_version_id"],
        markdown_text_variant_id=first["markdown_text_variant_id"],
        markdown_sha256=first["markdown_sha256"],
        primary_category="AI",
        bilingual_metadata={"zh": package, "en": package},
        categories=[{"key": "AI", "evidence": ["Actuarial AI research findings"]}],
        date_facts=date_facts,
        date_review_status="complete",
        date_review_reason=None,
        date_review_unresolved=[],
        recipe="late-directory-period-test",
        run_id=f"late-period-{kind}-{existing_hint}",
        database_url=hub_url,
        schema=schema,
    )
    original = hub.content_hub_read_version(report_url, digest, hub_url, schema=schema)
    directory_body = (
        '<main><div class="card__text"><h3>2026</h3><ul class="no_bullet">'
        f'<li><strong><a href="{directory_link}">Late AI Study</a></strong>'
        "<br><strong>October</strong></li></ul></div></main>"
    ).encode()
    report_body = f'<main><a href="{report_url}">Download PDF</a></main>'.encode()

    class Crawler:
        site_attempts = 0
        site_budget = 2
        caa_cookie = None
        algolia_key = None

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            body = directory_body if url == directory else report_body if kind == "pdf" else raw
            return body, {"content-type": "text/html"}, url

        def _download_file(self, url: str, root: Path, **_kwargs):
            self.site_attempts += 1
            root.mkdir(parents=True, exist_ok=True)
            path = root / "late.pdf"
            path.write_bytes(raw)
            return path, {"content-type": "application/pdf"}, url, digest, len(raw)

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state" / "runtime.json")
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: Crawler())
    monkeypatch.setattr(
        runtime.WebPageCollector,
        "_extract_text",
        lambda *_args: markdown * 3 if kind == "html" else "",
    )
    monkeypatch.setattr(
        runtime, "_run_model", lambda *_args, **_kwargs: pytest.fail("enrichment repeated")
    )
    published = []
    monkeypatch.setattr(
        runtime,
        "_stream_source_portals",
        lambda _config, _target, updates: published.extend(updates) or {"failures": []},
    )
    monkeypatch.setattr(
        runtime, "_stream_target", lambda *_args: pytest.fail("article republished")
    )
    state = {
        "articles": {runtime._file_key(report_url, digest): prior},
        "sites": {
            site.site_id: {
                "queue": [{"url": directory, "kind": "page", "depth": 0, "referrer": directory}],
                "cursor": 0,
                "visited": [],
            }
        },
        "target_acks": {},
    }
    if kind == "pdf" and existing_hint is None:
        ingest = runtime.ingest_live_article
        attempts = 0

        def fail_once(**kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary Hub failure")
            return ingest(**kwargs)

        monkeypatch.setattr(runtime, "ingest_live_article", fail_once)
    runtime._run_site(
        site.site_id, "2026-11-13", config, state, hub_url, request_limit=3 if kind == "pdf" else 2
    )
    if kind == "pdf" and existing_hint is None:
        assert prior["source_provenance_pending"] is True
        assert not published
        runtime._run_site(site.site_id, "2026-11-13", config, state, hub_url, request_limit=1)
    assert len(state["articles"]) == 1
    assert prior["stage"] == "complete"
    assert prior["discovery_metadata"]["date_hint"] == (existing_hint or "2026-10")
    if existing_hint is None:
        assert prior["discovery_metadata"]["date_hint_source_site"] == site.site_id
        assert prior["discovery_metadata"]["date_hint_source_page_url"] == directory
    assert not published
    assert "source_provenance_pending" not in prior
    current = hub.content_hub_read_version(report_url, digest, hub_url, schema=schema)
    assert current["content_version_id"] == original["content_version_id"]
    assert current["annotation"] == original["annotation"]
    with psycopg2.connect(hub_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT source_metadata_json::jsonb->>'date_hint', "
                "source_metadata_json::jsonb->>'source_site', "
                "source_metadata_json::jsonb->>'source_page_url' FROM source_record_map "
                "WHERE content_version_id = %s ORDER BY source_snapshot_id DESC",
                (first["content_version_id"],),
            )
            rows = cursor.fetchall()
            assert rows[0] == (
                existing_hint or "2026-10",
                first_site if existing_hint else site.site_id,
                prior["source_page_url"] if existing_hint else directory,
            )
            assert len(rows) == (1 if existing_hint else 2)
            if existing_hint is None:
                assert rows[-1] == (None, first_site, prior["source_page_url"])


def test_ai_resources_baseline_change_rerun_and_independent_target_retry(
    tmp_path: Path, monkeypatch
) -> None:
    hub_url, schema = _database_schema(tmp_path, "soa-ai-resources")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 10, 12, tzinfo=ZoneInfo("America/New_York"))
    base = b'<section class="nextsteps-block"><a href="/research/ai-report">AI report</a></section>'
    changed = base.replace(
        b"</section>", b'<a href="/research/new-ai-report">New AI report</a></section>'
    )
    config = {"targets": {"china": {"host": "china"}, "overseas": {"host": "overseas"}}}
    state: dict = {}
    sent: list[tuple[str, list[dict]]] = []
    fail_overseas = True

    def stream(_config, target, updates):
        sent.append((target, updates))
        if target == "overseas" and updates and fail_overseas:
            raise RuntimeError("temporary target failure")
        return {"failures": []}

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    monkeypatch.setattr(
        runtime,
        "content_hub_latest_source_portal_update",
        partial(hub.content_hub_latest_source_portal_update, schema=schema),
    )

    def capture(body: bytes, when: dt.datetime, *, complete: bool = True) -> dict:
        observed = runtime._source_portal_observation(portal, portal.url, body, when)
        record = content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=when,
            acquired_on=when.date(),
            page_sha256=observed["page_sha256"],
            entries=observed["entries"],
            complete=complete and observed["complete"],
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )
        runtime._queue_source_portal_update(
            state.setdefault("pending_source_portal_publications", {}), portal.portal_key, record
        )
        return record

    baseline = capture(base, at)
    assert baseline["description_en"] is None
    assert state["pending_source_portal_publications"] == {}
    unrelated = b'<main><a href="/research/unrelated-main-link">Unrelated main link</a></main>'
    unrelated_observation = runtime._source_portal_observation(
        portal, portal.url, unrelated, at + dt.timedelta(days=1)
    )
    assert unrelated_observation["complete"] is False
    assert capture(unrelated, at + dt.timedelta(days=1))["description_en"] is None
    assert state["pending_source_portal_publications"] == {}
    assert (
        capture(base[:-10], at + dt.timedelta(days=1, hours=1), complete=False)["description_en"]
        is None
    )
    update = capture(changed, at + dt.timedelta(days=2))
    assert "New AI report" in update["description_en"]
    assert capture(changed, at + dt.timedelta(days=2, hours=1))["description_en"] is None
    assert capture(changed, at + dt.timedelta(days=3))["description_en"] is None
    assert capture(changed, at + dt.timedelta(days=3))["duplicate"] is True
    assert len(state["pending_source_portal_publications"]) == 1

    first = runtime._sync_source_portals(state, config, hub_url)
    assert first["targets"]["china"]["status"] == "succeeded"
    assert first["targets"]["overseas"]["status"] == "pending"
    fail_overseas = False
    second = runtime._sync_source_portals(state, config, hub_url)
    assert second["status"] == "succeeded"
    assert [target for target, updates in sent if updates] == ["china", "overseas", "overseas"]
    assert state["pending_source_portal_publications"] == {}


@pytest.mark.parametrize(
    "silent_daily_same_day", [False, True], ids=["next-day", "same-day-after-silent-daily"]
)
def test_ai_resources_real_hub_projects_one_update_to_two_isolated_targets(
    tmp_path: Path, monkeypatch, silent_daily_same_day: bool
) -> None:
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.storage import Storage

    hub_url, _schema = _database_schema(tmp_path, "soa-ai-hub-to-targets")
    apply_content_hub_schema(hub_url)
    target_urls = {
        target: uninitialized_postgres_url_for_path(tmp_path / f"soa-ai-{target}.db")
        for target in ("china", "overseas")
    }
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 10, 12, tzinfo=ZoneInfo("America/New_York"))
    base = b'<section class="nextsteps-block"><a href="/research/ai-report">AI report</a></section>'
    changed = base.replace(
        b"</section>", b'<a href="/research/new-ai-report">New AI report</a></section>'
    )
    state: dict = {}
    sent: list[tuple[str, int]] = []

    def stream(_config, target, updates):
        sent.append((target, len(updates)))
        return apply_source_portals(
            {"target": target, "cards": runtime.source_portal_cards(), "updates": updates},
            storage_factory=lambda: Storage(target_urls[target]),
        )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    config = {"targets": {target: {"host": target} for target in target_urls}}

    def sync(body: bytes, when: dt.datetime) -> None:
        observed = runtime._source_portal_observation(portal, portal.url, body, when)
        artifact = tmp_path / f"capture-{when.day}-{when.hour}.html"
        artifact.write_bytes(body)
        observed["artifact_path"] = str(artifact)
        state.setdefault("pending_source_portal_captures", []).append(observed)
        result = runtime._sync_source_portals(state, config, hub_url)
        assert result["status"] == "succeeded", result["errors"]

    sync(base, at)
    for target_url in target_urls.values():
        card = next(
            c
            for c in list_source_portals(db_path=target_url)["portals"]
            if c["portal_key"] == portal.portal_key
        )
        assert card["url"] == portal.url
        assert len(card["entry_links"]) == 3
        assert card["updates"] == []

    if silent_daily_same_day:
        raw_sha = hashlib.sha256(base).hexdigest()
        artifact = tmp_path / "daily-baseline.html"
        artifact.write_bytes(base)
        run_id = hashlib.sha256(b"soa-ai-silent-daily").hexdigest()
        state.setdefault("source_portal_daily_runs", {})[run_id] = {
            "site_id": "soa-ai-topic-landing",
            "run_id": run_id,
            "captured_at": (at + dt.timedelta(hours=1)).isoformat(),
            "acquired_on": at.date().isoformat(),
            "observations": [
                {
                    "url": portal.url,
                    "raw_sha256": raw_sha,
                    "kind": "page",
                    "title": "",
                    "source_page_url": portal.url,
                    "request_scope": "a" * 64,
                    "artifact_path": str(artifact),
                }
            ],
            "hub_results": [],
            "limits": {
                "request_count": 1,
                "request_limit": 1,
                "budget_exhausted": False,
                "frontier_remaining": 0,
                "source_error_count": 0,
                "finished": True,
            },
        }
        assert runtime._sync_source_portals(state, config, hub_url)["status"] == "succeeded"
        assert not state["pending_source_portal_publications"]
        with psycopg2.connect(hub_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT description_zh, description_en FROM content_hub.source_portal_captures "
                    "WHERE portal_key = %s AND capture_kind = 'daily_collection'",
                    (portal.portal_key,),
                )
                assert cursor.fetchall() == [(None, None)]
    changed_at = at + (dt.timedelta(hours=2) if silent_daily_same_day else dt.timedelta(days=1))
    sync(changed, changed_at)
    sync(changed, changed_at + dt.timedelta(hours=1))
    assert sent == [("china", 0), ("overseas", 0), ("china", 1), ("overseas", 1)]
    for target_url in target_urls.values():
        card = next(
            c
            for c in list_source_portals(db_path=target_url)["portals"]
            if c["portal_key"] == portal.portal_key
        )
        assert len(card["updates"]) == 1
        assert "New AI report" in card["updates"][0]["description_en"]


def test_ai_resources_same_day_additions_keep_both_public_descriptions(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.storage import Storage

    hub_url, schema = _database_schema(tmp_path, "soa-ai-two-structure-changes")
    apply_content_hub_schema(hub_url, schema=schema)
    for name in (
        "content_hub_record_source_portal_capture",
        "content_hub_project_source_portal_update",
        "content_hub_latest_source_portal_update",
    ):
        monkeypatch.setattr(runtime, name, partial(getattr(hub, name), schema=schema))
    targets = {
        name: uninitialized_postgres_url_for_path(tmp_path / f"two-changes-{name}.db")
        for name in ("china", "overseas")
    }
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 10, 10, tzinfo=ZoneInfo("America/New_York"))
    state: dict = {}
    sent: list[tuple[str, list[dict]]] = []

    def stream(_config, target, updates):
        sent.append((target, updates))
        return apply_source_portals(
            {"target": target, "cards": runtime.source_portal_cards(), "updates": updates},
            storage_factory=lambda: Storage(targets[target]),
        )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    config = {"targets": {name: {"host": name} for name in targets}}

    def capture(labels: tuple[str, ...], when: dt.datetime) -> None:
        body = (
            '<section class="nextsteps-block">'
            + "".join(f'<a href="/research/{label}">{label}</a>' for label in labels)
            + "</section>"
        ).encode()
        observed = runtime._source_portal_observation(portal, portal.url, body, when)
        assert observed["complete"] is True
        artifact = tmp_path / f"capture-{when.day}-{when.hour}.html"
        artifact.write_bytes(body)
        observed["artifact_path"] = str(artifact)
        state.setdefault("pending_source_portal_captures", []).append(observed)
        result = runtime._sync_source_portals(state, config, hub_url)
        assert result["status"] == "succeeded", result["errors"]

    capture(("A",), at)
    capture(("A", "B"), at + dt.timedelta(days=1))
    capture(("A", "B", "C"), at + dt.timedelta(days=1, hours=1))
    public_text = {}
    for name, target_url in targets.items():
        card = next(
            item
            for item in list_source_portals(db_path=target_url)["portals"]
            if item["portal_key"] == portal.portal_key
        )
        assert len(card["updates"]) == 1
        public_text[name] = card["updates"][0]
        assert "“B”" in public_text[name]["description_en"]
        assert "“C”" in public_text[name]["description_en"]
        assert public_text[name]["description_en"].index("“B”") < public_text[name][
            "description_en"
        ].index("“C”")
        assert len(public_text[name]["description_zh"]) <= 2000
        assert len(public_text[name]["description_en"]) <= 2000
    assert public_text["china"] == public_text["overseas"]
    with psycopg2.connect(hub_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute(
                "SELECT capture_id, description_en FROM source_portal_captures "
                "WHERE portal_key = %s AND acquired_on = %s AND complete = TRUE "
                "ORDER BY captured_at",
                (portal.portal_key, (at + dt.timedelta(days=1)).date()),
            )
            captures = cursor.fetchall()
            assert len(captures) == 2
            assert "“B”" in captures[0][1] and "“C”" not in captures[0][1]
            assert "“C”" in captures[1][1] and "“B”" not in captures[1][1]
            for capture_id, expected_count in zip((row[0] for row in captures), (2, 3)):
                cursor.execute(
                    "SELECT count(*) FROM source_portal_entries WHERE capture_id = %s",
                    (capture_id,),
                )
                assert cursor.fetchone()[0] == expected_count
    capture(("A", "B"), at + dt.timedelta(days=1))
    capture(("A", "B", "C"), at + dt.timedelta(days=1, hours=1))
    for name, target_url in targets.items():
        card = next(
            item
            for item in list_source_portals(db_path=target_url)["portals"]
            if item["portal_key"] == portal.portal_key
        )
        assert card["updates"] == [public_text[name]]
    assert not state["pending_source_portal_captures"]
    assert not state["pending_source_portal_publications"]


def test_ai_resources_day_projection_bounds_many_distinct_structure_changes(
    tmp_path: Path,
) -> None:
    hub_url, schema = _database_schema(tmp_path, "soa-ai-bounded-structure-day")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 10, 10, tzinfo=ZoneInfo("America/New_York"))
    entries = [{"url": "https://www.soa.org/research/a", "title": "A"}]

    def record(when: dt.datetime) -> None:
        content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=when,
            acquired_on=when.date(),
            page_sha256=hashlib.sha256(when.isoformat().encode()).hexdigest(),
            entries=list(entries),
            complete=True,
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )

    record(at)
    for index in range(20):
        entries.append(
            {
                "url": f"https://www.soa.org/research/long-{index}",
                "title": f"Long topic {index:02d} " + "X" * 110,
            }
        )
        record(at + dt.timedelta(days=1, minutes=index))
    projection = hub.content_hub_project_source_portal_update(
        portal_key=portal.portal_key,
        acquired_on=(at + dt.timedelta(days=1)).date(),
        database_url=hub_url,
        schema=schema,
    )
    assert projection is not None
    assert "Long topic 00" in projection["description_en"]
    assert "More directory changes are in the source." in projection["description_en"]
    assert len(projection["description_zh"]) <= 2000
    assert len(projection["description_en"]) <= 2000


def test_ai_resources_failed_baseline_holds_later_capture_until_hub_recovers(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.storage import Storage

    hub_url, _schema = _database_schema(tmp_path, "soa-ai-retry-hub")
    apply_content_hub_schema(hub_url)
    target_urls = {
        target: uninitialized_postgres_url_for_path(tmp_path / f"soa-ai-retry-{target}.db")
        for target in ("china", "overseas")
    }
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 10, 10, tzinfo=ZoneInfo("America/New_York"))
    base = b'<section class="nextsteps-block"><a href="/research/ai-report">AI report</a></section>'
    changed = base.replace(
        b"</section>", b'<a href="/research/new-ai-report">New AI report</a></section>'
    )
    state: dict = {}
    sent: list[tuple[str, int]] = []
    attempts: list[str] = []
    hub_failed = True
    record_capture = runtime.content_hub_record_source_portal_capture

    def persist(**values):
        attempts.append(values["captured_at"])
        if hub_failed and values["captured_at"] == at.isoformat():
            raise RuntimeError("temporary Hub failure")
        return record_capture(**values)

    def stream(_config, target, updates):
        sent.append((target, len(updates)))
        return apply_source_portals(
            {"target": target, "cards": runtime.source_portal_cards(), "updates": updates},
            storage_factory=lambda: Storage(target_urls[target]),
        )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "content_hub_record_source_portal_capture", persist)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    config = {"targets": {target: {"host": target} for target in target_urls}}

    def queue(body: bytes, when: dt.datetime) -> None:
        observed = runtime._source_portal_observation(portal, portal.url, body, when)
        assert observed["complete"] is True
        artifact = tmp_path / f"retry-{when.hour}.html"
        artifact.write_bytes(body)
        observed["artifact_path"] = str(artifact)
        state.setdefault("pending_source_portal_captures", []).append(observed)

    queue(base, at)
    first = runtime._sync_source_portals(state, config, hub_url)
    assert first["status"] == "partial"
    assert first["captures_persisted"] == 0
    queue(changed, at + dt.timedelta(hours=1))
    second = runtime._sync_source_portals(state, config, hub_url)
    assert second["status"] == "partial"
    assert second["captures_persisted"] == 0
    assert attempts == [at.isoformat(), at.isoformat()]
    assert len(state["pending_source_portal_captures"]) == 2
    assert state["pending_source_portal_publications"] == {}

    hub_failed = False
    state["pending_source_portal_captures"].reverse()
    recovered = runtime._sync_source_portals(state, config, hub_url)
    assert recovered["status"] == "succeeded", recovered["errors"]
    assert recovered["captures_persisted"] == 2
    assert attempts[-2:] == [at.isoformat(), (at + dt.timedelta(hours=1)).isoformat()]
    assert state["pending_source_portal_captures"] == []
    assert state["pending_source_portal_publications"] == {}
    assert [(target, count) for target, count in sent if count] == [
        ("china", 1),
        ("overseas", 1),
    ]
    with psycopg2.connect(hub_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT description_en FROM content_hub.source_portal_captures "
                "WHERE portal_key = %s AND capture_kind = 'directory' ORDER BY captured_at",
                (portal.portal_key,),
            )
            descriptions = [row[0] for row in cursor.fetchall()]
    assert descriptions[0] is None
    assert "New AI report" in descriptions[1]

    queue(changed, at + dt.timedelta(hours=1))
    rerun = runtime._sync_source_portals(state, config, hub_url)
    assert rerun["status"] == "succeeded", rerun["errors"]
    assert state["pending_source_portal_captures"] == []
    for target_url in target_urls.values():
        card = next(
            c
            for c in list_source_portals(db_path=target_url)["portals"]
            if c["portal_key"] == portal.portal_key
        )
        assert len(card["updates"]) == 1
        assert "New AI report" in card["updates"][0]["description_en"]


def test_ai_resources_shared_href_keeps_each_label_and_projects_both_changes(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.storage import Storage

    hub_url, schema = _database_schema(tmp_path, "soa-ai-shared-href")
    apply_content_hub_schema(hub_url, schema=schema)
    targets = {
        name: uninitialized_postgres_url_for_path(tmp_path / f"shared-href-{name}.db")
        for name in ("china", "overseas")
    }
    portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    at = dt.datetime(2026, 11, 20, 10, tzinfo=ZoneInfo("America/New_York"))

    def page(labels, pd_edge_href="/prof-dev/pd-edge/"):
        return (
            '<section class="nextsteps-block">'
            + "".join(
                f'<a href="{pd_edge_href if label == "PD Edge +" else "/prof-dev/pd-edge/"}">{label}</a>'
                for label in labels
            )
            + "</section>"
        ).encode()

    state: dict = {}
    sent: list[tuple[str, int]] = []

    def stream(_config, target, updates):
        sent.append((target, len(updates)))
        return apply_source_portals(
            {"target": target, "cards": runtime.source_portal_cards(), "updates": updates},
            storage_factory=lambda: Storage(targets[target]),
        )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    monkeypatch.setattr(
        runtime,
        "content_hub_latest_source_portal_update",
        partial(hub.content_hub_latest_source_portal_update, schema=schema),
    )
    config = {"targets": {name: {"host": name} for name in targets}}

    def capture(labels, when, pd_edge_href="/prof-dev/pd-edge/"):
        body = page(labels, pd_edge_href)
        observed = runtime._source_portal_observation(portal, portal.url, body, when)
        assert observed["complete"] is True
        record = content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=when,
            acquired_on=when.date(),
            page_sha256=observed["page_sha256"],
            entries=observed["entries"],
            complete=True,
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )
        runtime._queue_source_portal_update(
            state.setdefault("pending_source_portal_publications", {}), portal.portal_key, record
        )
        assert runtime._sync_source_portals(state, config, hub_url)["status"] == "succeeded"
        return observed, record

    baseline, first = capture(["PD Edge +", "AI Insights Symposium"], at)
    assert len(baseline["entries"]) == 2
    assert first["description_en"] is None
    with psycopg2.connect(hub_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute(
                "SELECT title FROM source_portal_entries WHERE capture_id = %s AND entry_url = %s",
                (first["capture_id"], "https://www.soa.org/prof-dev/pd-edge/"),
            )
            assert json.loads(cursor.fetchone()[0]) == ["AI Insights Symposium", "PD Edge +"]
    removed, second = capture(["AI Insights Symposium"], at + dt.timedelta(days=1))
    assert len(removed["entries"]) == 1
    assert "PD Edge +" in second["description_en"]
    assert "no longer lists" in second["description_en"]
    _, third = capture(["PD Edge +", "AI Insights Symposium"], at + dt.timedelta(days=2))
    assert "PD Edge +" in third["description_en"]
    assert "now includes" in third["description_en"]
    _, moved = capture(
        ["PD Edge +", "AI Insights Symposium"],
        at + dt.timedelta(days=3),
        pd_edge_href="/prof-dev/pd-edge-new/",
    )
    assert "PD Edge +" in moved["description_en"]
    assert "now includes" in moved["description_en"]
    assert "no longer lists" in moved["description_en"]
    assert [item for item in sent if item[1]] == [
        ("china", 1),
        ("overseas", 1),
        ("china", 1),
        ("overseas", 1),
        ("china", 1),
        ("overseas", 1),
    ]
    _, replay = capture(
        ["PD Edge +", "AI Insights Symposium"],
        at + dt.timedelta(days=3),
        pd_edge_href="/prof-dev/pd-edge-new/",
    )
    assert replay["duplicate"] is True
    for url in targets.values():
        card = next(
            item
            for item in list_source_portals(db_path=url)["portals"]
            if item["portal_key"] == portal.portal_key
        )
        assert len(card["updates"]) == 3
        assert all("PD Edge +" in item["description_en"] for item in card["updates"])


def test_portal_parser_uses_only_main_entries_and_marks_partial_sections() -> None:
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    page = (
        '<nav><a href="/research/nav-report">Navigation research</a></nav>'
        "<main><h1>Research directory</h1>"
        '<a href="/research/ai-pricing-paper">AI pricing paper</a></main>'
        '<footer><a href="/research/footer-report">Footer research</a></footer>'
    ).encode()
    captured_at = dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York"))
    observation = runtime._source_portal_observation(portal, portal.url, page, captured_at)
    assert observation["complete"] is True
    assert observation["entries"] == [
        {"url": "https://www.soa.org/research/ai-pricing-paper", "title": "AI pricing paper"}
    ]

    paginated = page.replace(
        b"</main>",
        b'<a class="next page-numbers" href="?page=2">\xe2\x80\xba</a></main>',
    )
    incomplete = runtime._source_portal_observation(portal, portal.url, paginated, captured_at)
    assert incomplete["complete"] is False
    assert all("page=2" not in entry["url"] for entry in incomplete["entries"])
    truncated = runtime._source_portal_observation(
        portal,
        portal.url,
        b'<main><a href="/research/ai-pricing-paper">AI pricing paper</a>',
        captured_at,
    )
    assert truncated["entries"] == observation["entries"]
    assert truncated["complete"] is False
    no_semantic_section = runtime._source_portal_observation(
        portal,
        portal.url,
        b'<div><a href="/research/ai-paper">AI research paper</a></div>',
        captured_at,
    )
    assert no_semantic_section["complete"] is False


def test_portal_parser_excludes_nested_navigation_and_uses_fixed_portal_policy() -> None:
    captured_at = dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York"))
    topics = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    nested_navigation = (
        "<main><nav><a href='/research/breadcrumb'>Research home</a></nav>"
        "<section></section></main>"
    ).encode()
    empty = runtime._source_portal_observation(topics, topics.url, nested_navigation, captured_at)
    assert empty["entries"] == []
    assert empty["complete"] is False

    page = (
        "<main><nav><a href='/research/breadcrumb'>Research home</a></nav>"
        "<section><a href='/research/ai-pricing-paper'>AI pricing paper</a></section>"
        "<footer><a href='/research/footer-paper'>Footer paper</a></footer></main>"
    ).encode()
    observed = runtime._source_portal_observation(topics, topics.url, page, captured_at)
    assert observed["complete"] is True
    assert observed["entries"] == [
        {"url": "https://www.soa.org/research/ai-pricing-paper", "title": "AI pricing paper"}
    ]

    ai_portal = SOURCE_PORTALS_BY_KEY["soa-artificial-intelligence"]
    ai_body = (
        "<section class='nextsteps-block'>"
        "<a href='/research/topics/ai-newsletter'>AI newsletter</a>"
        "<a href='/research/topics/ai-governance-paper'>AI governance paper</a>"
        "<a href='/research/topics/ai-study'>AI study</a>"
        "</section>"
    ).encode()
    ai_observation = runtime._source_portal_observation(
        ai_portal, ai_portal.url, ai_body, captured_at
    )
    assert ai_observation["complete"] is True
    assert [entry["title"] for entry in ai_observation["entries"]] == [
        "AI governance paper",
        "AI newsletter",
        "AI study",
    ]


def test_portal_parser_preserves_long_title_through_hub_member_evidence(tmp_path: Path) -> None:
    hub_url, schema = _database_schema(tmp_path, "source-portal-long-parser-title")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    title = ("Long actuarial research title " + ("Evidence " * 30)).strip()
    captured_at = dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York"))
    body = ("<main><a href='/research/long-title-paper'>" + title + "</a></main>").encode()
    observation = runtime._source_portal_observation(portal, portal.url, body, captured_at)
    assert observation["entries"] == [
        {"url": "https://www.soa.org/research/long-title-paper", "title": title}
    ]

    record = content_hub_record_source_portal_capture(
        portal_key=portal.portal_key,
        page_url=observation["page_url"],
        scope_key=observation["scope_key"],
        captured_at=observation["captured_at"],
        acquired_on=observation["acquired_on"],
        page_sha256=observation["page_sha256"],
        entries=observation["entries"],
        complete=observation["complete"],
        intro_zh=portal.overview_zh,
        intro_en=portal.overview_en,
        database_url=hub_url,
        schema=schema,
    )
    persisted = content_hub_read_source_portal_capture(
        portal_key=portal.portal_key,
        capture_id=record["capture_id"],
        database_url=hub_url,
        schema=schema,
    )
    assert persisted["complete"] is True
    connection = psycopg2.connect(hub_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute(
                "SELECT title FROM source_portal_entries WHERE capture_id = %s",
                (record["capture_id"],),
            )
            stored_title = cursor.fetchone()[0]
    finally:
        connection.close()
    assert stored_title == title


@pytest.mark.parametrize(
    ("control", "expected_complete"),
    [
        ('<button class="load-more">Load more</button>', False),
        ("<button>Load more</button>", False),
        ('<button aria-label="Load more">More</button>', False),
        ('<nav class="pagination"><a href="?page=1">1</a><a href="?page=2">2</a></nav>', False),
        ('<a aria-label="Next page" href="?page=2">›</a>', False),
        ('<a rel="next" href="?page=2">Next</a>', False),
        ("<button>Subscribe</button>", True),
    ],
)
def test_portal_pagination_signals_exclude_controls_but_keep_ordinary_entries(
    control: str, expected_complete: bool
) -> None:
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    body = (
        f'<main><a href="/research/ai-pricing-paper">AI pricing paper</a>{control}</main>'
    ).encode()

    observation = runtime._source_portal_observation(
        portal,
        portal.url,
        body,
        dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York")),
    )

    assert observation["complete"] is expected_complete
    assert observation["entries"] == [
        {"url": "https://www.soa.org/research/ai-pricing-paper", "title": "AI pricing paper"}
    ]


def test_collection_refreshes_visited_portal_root_without_classifying_it_as_an_article(
    tmp_path: Path, monkeypatch
) -> None:
    portal = SOURCE_PORTALS_BY_KEY["cia-publications"]
    site = runtime.SITES["cia-ica"]
    body = b"<html><main><h1>Publications</h1></main></html>"

    class PortalCrawler:
        site_attempts = 0
        site_budget = 1
        caa_cookie = None
        algolia_key = None
        requests: list[str] = []

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            self.requests.append(url)
            if "/wp-json/wp/v2/news" in url:
                return b"[]", {"content-type": "application/json"}, url
            return body, {"content-type": "text/html"}, url

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    prior_documents = [
        {
            "url": f"https://www.cia-ica.ca/public-research/report-{index}.pdf",
            "kind": "document",
            "depth": 1,
            "title": f"Research report {index}",
            "referrer": portal.url,
        }
        for index in range(35)
    ]
    site_state = {
        "queue": prior_documents,
        "cursor": 0,
        "visited": [runtime._queue_identity({"url": portal.url, "kind": "page"})],
    }
    state = {"articles": {}, "sites": {site.site_id: site_state}}
    crawler = PortalCrawler()

    result = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        request_limit=2,
        refresh_portal_roots=True,
    )

    assert result["request_count"] == 2
    assert result["portal_captures"], (result["errors"], site_state)
    assert result["portal_captures"][0]["portal_key"] == portal.portal_key
    assert result["portal_captures"][0]["page_sha256"] == hashlib.sha256(body).hexdigest()
    assert result["downloads"] == []
    assert "/wp-json/wp/v2/news" in crawler.requests[0]
    assert crawler.requests[1] == portal.capture_urls[0]
    assert result["portal_captures"][0]["page_url"] == portal.capture_urls[0]


def test_ordinary_standalone_html_remains_a_captured_material(tmp_path: Path, monkeypatch) -> None:
    site = runtime.SITES["soa"]
    article_url = "https://www.soa.org/research/ordinary-html-research-paper/"

    class ArticleCrawler:
        site_attempts = 0
        site_budget = 1
        caa_cookie = None
        algolia_key = None

        def begin_site(self, budget: int) -> None:
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            return (
                b"<html><article><h1>Ordinary HTML paper</h1><p>Research details.</p></article></html>",
                {"content-type": "text/html"},
                url,
            )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    monkeypatch.setattr(runtime, "_relevant_page", lambda _url, _label, _site: True)
    monkeypatch.setattr(
        runtime.WebPageCollector,
        "_extract_text",
        lambda *_args: "Actuarial research material. " * 10,
    )
    state = {"articles": {}}
    site_state: dict = {}
    result = runtime._capture(
        site,
        state,
        ArticleCrawler(),
        tmp_path / "data",
        site_state,
        initial_frontier=[{"url": article_url, "kind": "page", "depth": 1}],
        request_limit=1,
    )

    assert result["errors"] == [], result["errors"]
    assert len(result["downloads"]) == 1
    assert result["downloads"][0]["url"] == article_url
    assert result["downloads"][0]["detected_kind"] == "html"
    assert result["portal_captures"] == []


def test_hub_portal_captures_are_append_only_idempotent_and_compare_only_complete_same_scope(
    tmp_path: Path,
) -> None:
    hub_url, schema = _database_schema(tmp_path, "source-portal-hub")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    first_time = dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York"))
    first_entries = [{"url": "https://www.soa.org/research/ai-paper", "title": "AI paper"}]

    def record(
        acquired_at: dt.datetime,
        page: bytes,
        entries: list[dict[str, str]],
        *,
        complete: bool = True,
    ) -> dict:
        return content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=acquired_at,
            acquired_on=acquired_at.date(),
            page_sha256=hashlib.sha256(page).hexdigest(),
            entries=entries,
            complete=complete,
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )

    first = record(first_time, b"first page", first_entries)
    assert first["acquired_on"] == "2026-10-31"
    assert "这里可以找到" in first["description_zh"]
    same_day_retry = record(first_time, b"first page", first_entries)
    assert same_day_retry["duplicate"] is True
    assert same_day_retry["capture_id"] == first["capture_id"]
    with pytest.raises(ContentHubError, match="immutable acquisition evidence"):
        record(
            first_time,
            b"first page",
            [{"url": "https://www.soa.org/research/other-paper", "title": "Other paper"}],
        )

    next_time = dt.datetime(2026, 11, 1, 12, tzinfo=ZoneInfo("America/New_York"))
    second_entries = first_entries + [
        {"url": "https://www.soa.org/research/new-paper", "title": "New paper"}
    ]
    second = record(next_time, b"second page", second_entries)
    assert second["acquired_on"] == "2026-11-01"
    assert "这次多了" in second["description_zh"]
    changed_same_day = record(
        next_time + dt.timedelta(hours=3),
        b"second page changed",
        second_entries
        + [{"url": "https://www.soa.org/research/new-paper-two", "title": "New paper two"}],
    )
    assert "New paper" in changed_same_day["description_en"]
    assert len(changed_same_day["description_en"]) <= 2000
    final_a = record(next_time + dt.timedelta(hours=6), b"first page", first_entries)
    assert final_a["duplicate"] is False
    assert final_a["capture_id"] > changed_same_day["capture_id"]

    next_day = record(
        next_time + dt.timedelta(days=1),
        b"third page",
        first_entries + [{"url": "https://www.soa.org/research/c-next", "title": "C next"}],
    )
    assert "C next" in next_day["description_en"]
    assert "New paper" not in next_day["description_en"]
    assert "New paper two" not in next_day["description_en"]
    truncated_body = b'<main><a href="/research/ai-paper">AI paper</a>'
    truncated_observation = runtime._source_portal_observation(
        portal,
        portal.url,
        truncated_body,
        next_time + dt.timedelta(days=2),
    )
    assert truncated_observation["complete"] is False
    assert truncated_observation["entries"] == first_entries
    partial = record(
        next_time + dt.timedelta(days=2),
        truncated_body,
        truncated_observation["entries"],
        complete=truncated_observation["complete"],
    )
    assert partial["description_zh"] is None
    assert partial["description_en"] is None
    load_more_body = (
        b'<main><a href="/research/ai-paper">AI paper</a>'
        b'<button class="load-more">Load more</button></main>'
    )
    load_more_observation = runtime._source_portal_observation(
        portal,
        portal.url,
        load_more_body,
        next_time + dt.timedelta(days=2, hours=1),
    )
    assert load_more_observation["complete"] is False
    assert load_more_observation["entries"] == first_entries
    load_more_partial = record(
        next_time + dt.timedelta(days=2, hours=1),
        load_more_body,
        load_more_observation["entries"],
        complete=load_more_observation["complete"],
    )
    assert load_more_partial["description_zh"] is None
    assert load_more_partial["description_en"] is None
    complete_after_partial = record(next_time + dt.timedelta(days=3), b"fourth page", first_entries)
    assert "这次没有列在入口中" in complete_after_partial["description_zh"]
    assert "C next" in complete_after_partial["description_en"]
    nav_only_body = b"<main><nav><a href='/research/'>Research</a></nav><section></section></main>"
    nav_only = runtime._source_portal_observation(
        portal, portal.url, nav_only_body, next_time + dt.timedelta(days=4)
    )
    assert nav_only["entries"] == []
    assert nav_only["complete"] is False
    nav_only_record = record(
        next_time + dt.timedelta(days=4),
        nav_only_body,
        nav_only["entries"],
        complete=nav_only["complete"],
    )
    assert nav_only_record["description_zh"] is None
    assert nav_only_record["description_en"] is None

    connection = psycopg2.connect(hub_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute("SELECT count(*) FROM source_portal_captures")
            assert cursor.fetchone()[0] == 9
            cursor.execute(
                "SELECT count(*) FROM source_portal_entries WHERE capture_id = %s",
                (partial["capture_id"],),
            )
            assert cursor.fetchone()[0] == 1
    finally:
        connection.close()


def test_hub_baseline_uses_actual_capture_time_when_persistence_is_out_of_order(
    tmp_path: Path,
) -> None:
    hub_url, schema = _database_schema(tmp_path, "source-portal-out-of-order-hub")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    earlier_time = dt.datetime(2026, 10, 31, 13, tzinfo=ZoneInfo("America/New_York"))
    later_time = earlier_time + dt.timedelta(hours=1)
    earlier_entries = [{"url": "https://www.soa.org/research/earlier", "title": "Earlier"}]
    later_entries = [{"url": "https://www.soa.org/research/later", "title": "Later"}]

    def record(at: dt.datetime, page: bytes, entries: list[dict[str, str]]) -> dict:
        return content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=at,
            acquired_on=at.date(),
            page_sha256=hashlib.sha256(page).hexdigest(),
            entries=entries,
            complete=True,
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )

    later_persisted_first = record(later_time, b"later acquisition", later_entries)
    earlier_persisted_second = record(earlier_time, b"earlier acquisition", earlier_entries)
    assert later_persisted_first["capture_id"] < earlier_persisted_second["capture_id"]

    next_date = record(
        later_time + dt.timedelta(days=1),
        b"next date",
        later_entries + [{"url": "https://www.soa.org/research/new", "title": "New"}],
    )
    assert "New" in next_date["description_en"]
    assert "Earlier" not in next_date["description_en"]
    assert "no longer lists" not in next_date["description_en"]


def test_portal_descriptions_fit_transport_limit_and_keep_full_member_evidence(
    tmp_path: Path,
) -> None:
    hub_url, schema = _database_schema(tmp_path, "source-portal-long-titles")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    previous_entries = [
        {"url": "https://www.soa.org/research/unchanged", "title": "Unchanged"},
        *[
            {
                "url": f"https://www.soa.org/research/rename-{index}",
                "title": f"Old renamed title {index} " + ("A" * 210),
            }
            for index in range(3)
        ],
        *[
            {
                "url": f"https://www.soa.org/research/removed-{index}",
                "title": f"Removed title {index} " + ("B" * 210),
            }
            for index in range(3)
        ],
    ]
    current_entries = [
        {"url": "https://www.soa.org/research/unchanged", "title": "Unchanged"},
        *[
            {
                "url": f"https://www.soa.org/research/rename-{index}",
                "title": f"New renamed title {index} " + ("C" * 210),
            }
            for index in range(3)
        ],
        *[
            {
                "url": f"https://www.soa.org/research/added-{index}",
                "title": f"Added title {index} " + ("D" * 210),
            }
            for index in range(3)
        ],
    ]

    def record(at: dt.datetime, page: bytes, entries: list[dict[str, str]]) -> dict:
        return content_hub_record_source_portal_capture(
            portal_key=portal.portal_key,
            page_url=portal.url,
            scope_key=portal.scope_key,
            captured_at=at,
            acquired_on=at.date(),
            page_sha256=hashlib.sha256(page).hexdigest(),
            entries=entries,
            complete=True,
            intro_zh=portal.overview_zh,
            intro_en=portal.overview_en,
            database_url=hub_url,
            schema=schema,
        )

    first_time = dt.datetime(2026, 10, 30, 12, tzinfo=ZoneInfo("America/New_York"))
    current_time = first_time + dt.timedelta(days=1)
    record(first_time, b"previous page", previous_entries)
    current = record(current_time, b"current page", current_entries)

    assert "这次多了" in current["description_zh"]
    assert "现在以" in current["description_zh"]
    assert "没有列在入口中" in current["description_zh"]
    assert "includes" in current["description_en"]
    assert "is now listed as" in current["description_en"]
    assert "no longer lists" in current["description_en"]
    assert len(current["description_zh"]) <= 2000
    assert len(current["description_en"]) <= 2000

    connection = psycopg2.connect(hub_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute(
                "SELECT title FROM source_portal_entries WHERE capture_id = %s AND entry_url = %s",
                (current["capture_id"], "https://www.soa.org/research/added-0"),
            )
            full_title = cursor.fetchone()[0]
    finally:
        connection.close()
    assert len(full_title) == len(current_entries[-3]["title"])


def test_pending_portal_projection_uses_capture_time_when_persistence_is_out_of_order(
    tmp_path: Path, monkeypatch
) -> None:
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    captures = []
    for label, captured_at in (
        ("newer", "2026-10-31T14:00:00-04:00"),
        ("older", "2026-10-31T13:00:00-04:00"),
    ):
        raw = f"<main>{label}</main>".encode()
        path = tmp_path / f"{label}.html"
        path.write_bytes(raw)
        captures.append(
            {
                "portal_key": portal.portal_key,
                "page_url": portal.url,
                "scope_key": portal.scope_key,
                "captured_at": captured_at,
                "acquired_on": "2026-10-31",
                "page_sha256": hashlib.sha256(raw).hexdigest(),
                "entries": [{"url": f"https://www.soa.org/research/{label}", "title": label}],
                "complete": True,
                "artifact_path": str(path),
            }
        )

    def record_capture(**values):
        newer = values["captured_at"].endswith("14:00:00-04:00")
        return {
            "capture_id": 10 if newer else 20,
            "captured_at": values["captured_at"],
            "acquired_on": "2026-10-31",
            "description_zh": "较新的观察。" if newer else "较早的观察。",
            "description_en": "Newer observation." if newer else "Older observation.",
        }

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "content_hub_record_source_portal_capture", record_capture)
    monkeypatch.setattr(
        runtime,
        "content_hub_latest_source_portal_update",
        lambda **_kwargs: {
            **record_capture(captured_at="2026-10-31T14:00:00-04:00"),
            "capture_kind": "directory",
        },
    )
    streamed: list[dict] = []

    def stream(config, target, updates):
        streamed.append({"target": target, "updates": updates})
        return {"failures": []}

    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    state = {"pending_source_portal_captures": captures}
    config = {"targets": {"china": {"host": "china"}, "overseas": {"host": "overseas"}}}

    result = runtime._sync_source_portals(state, config, object())

    assert result["status"] == "succeeded"
    assert result["captures_persisted"] == 2
    assert len(streamed) == 2
    for target_batch in streamed:
        [update] = target_batch["updates"]
        assert update["capture_id"] == 10
        assert update["captured_at"] == "2026-10-31T14:00:00-04:00"
        assert update["description_en"] == "Newer observation."


def test_legacy_pending_portal_updates_backfill_only_from_matching_hub_evidence(
    tmp_path: Path, monkeypatch
) -> None:
    hub_url, schema = _database_schema(tmp_path, "source-portal-legacy-pending")
    apply_content_hub_schema(hub_url, schema=schema)
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    captured_at = dt.datetime(2026, 10, 31, 12, tzinfo=ZoneInfo("America/New_York"))
    capture = content_hub_record_source_portal_capture(
        portal_key=portal.portal_key,
        page_url=portal.url,
        scope_key=portal.scope_key,
        captured_at=captured_at,
        acquired_on=captured_at.date(),
        page_sha256=hashlib.sha256(b"saved legacy capture").hexdigest(),
        entries=[{"url": "https://www.soa.org/research/saved", "title": "Saved research"}],
        complete=True,
        intro_zh=portal.overview_zh,
        intro_en=portal.overview_en,
        database_url=hub_url,
        schema=schema,
    )
    missing_portal = SOURCE_PORTALS_BY_KEY["cia-publications"]
    acquired_on = "2026-10-31"
    valid_key = f"{portal.portal_key}|{acquired_on}"
    missing_key = f"{missing_portal.portal_key}|{acquired_on}"
    pending_updates = {
        valid_key: {
            "portal_key": portal.portal_key,
            "capture_id": capture["capture_id"],
            "acquired_on": acquired_on,
            "description_zh": capture["description_zh"],
            "description_en": capture["description_en"],
        },
        missing_key: {
            "portal_key": missing_portal.portal_key,
            "capture_id": capture["capture_id"] + 1000,
            "acquired_on": acquired_on,
            "description_zh": "已保存但缺少来源证据。",
            "description_en": "Saved without matching source evidence.",
        },
    }
    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)

    def read_capture(*, portal_key, capture_id, database_url):
        return content_hub_read_source_portal_capture(
            portal_key=portal_key,
            capture_id=capture_id,
            database_url=hub_url,
            schema=schema,
        )

    monkeypatch.setattr(runtime, "content_hub_read_source_portal_capture", read_capture)
    monkeypatch.setattr(
        runtime,
        "content_hub_latest_source_portal_update",
        partial(hub.content_hub_latest_source_portal_update, schema=schema),
    )
    streamed: list[dict] = []

    def stream(_config, target, updates):
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        saved_updates = saved_state["pending_source_portal_publications"]
        assert saved_updates[valid_key]["captured_at"] == capture["captured_at"]
        assert "captured_at" not in saved_updates[missing_key]
        streamed.append({"target": target, "updates": updates})
        return {"failures": []}

    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    config = {"targets": {"china": {"host": "china"}, "overseas": {"host": "overseas"}}}
    state = {"pending_source_portal_publications": pending_updates}

    result = runtime._sync_source_portals(state, config, hub_url)

    assert result["status"] == "partial"
    assert result["updates_pending"] == 1
    assert valid_key not in state["pending_source_portal_publications"]
    assert "captured_at" not in state["pending_source_portal_publications"][missing_key]
    assert "matching Content Hub capture was not found" in result["errors"][0]
    assert len(streamed) == 2
    for target_batch in streamed:
        assert len(target_batch["updates"]) == 1
        assert target_batch["updates"][0]["capture_id"] == capture["capture_id"]
        assert target_batch["updates"][0]["captured_at"] == capture["captured_at"]


def test_source_portal_app_sync_and_database_role_filter(tmp_path: Path) -> None:
    from ai_actuarial.api.services.files_write import _query_files_for_export
    from ai_actuarial.api.services.read import (
        list_categories,
        list_files,
        list_source_portals,
        list_sources,
        parse_file_list_query,
    )
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.source_portals import source_portal_cards
    from ai_actuarial.storage import Storage

    app_url = uninitialized_postgres_url_for_path(tmp_path / "source-portal-app.db")
    portal = SOURCE_PORTALS_BY_KEY["soa-research-topics"]
    update_rows = [
        {
            "portal_key": portal.portal_key,
            "capture_id": 12,
            "captured_at": "2026-10-31T16:00:00+00:00",
            "acquired_on": "2026-10-31",
            "description_zh": "本次记录了入口当前列出的内容。",
            "description_en": "This record covers the current directory entries.",
        },
        {
            "portal_key": portal.portal_key,
            "capture_id": 13,
            "captured_at": "2026-11-01T17:00:00+00:00",
            "acquired_on": "2026-11-01",
            "description_zh": "上次介绍的内容这次都还在，也没有看到新的资料。",
            "description_en": "Everything listed last time is still here, and no new materials were listed.",
        },
    ]
    payload = {
        "target": "china",
        "cards": source_portal_cards(),
        "updates": update_rows,
    }
    first_sync = apply_source_portals(payload, storage_factory=lambda: Storage(app_url))
    retry_sync = apply_source_portals(payload, storage_factory=lambda: Storage(app_url))
    assert first_sync["updates_synced"] == retry_sync["updates_synced"] == 2
    latest_same_day = {
        **update_rows[1],
        "capture_id": 14,
        "captured_at": "2026-11-01T18:00:00+00:00",
        "description_zh": "这次多了「研究新进展」，可以从入口继续阅读。",
        "description_en": "This time, “New research” was added and can be opened from the directory.",
    }
    apply_source_portals(
        {**payload, "updates": [latest_same_day]},
        storage_factory=lambda: Storage(app_url),
    )
    older_arrival = {
        **latest_same_day,
        "capture_id": 15,
        "captured_at": "2026-11-01T17:30:00+00:00",
        "description_zh": "这次多了较早到达的更新。",
        "description_en": "This older acquisition arrived later.",
    }
    apply_source_portals(
        {**payload, "updates": [older_arrival]},
        storage_factory=lambda: Storage(app_url),
    )

    storage = Storage(app_url)
    try:
        latest_row = storage._conn.execute(
            "SELECT capture_id, captured_at FROM source_portal_updates "
            "WHERE portal_key = ? AND acquired_on = ?",
            (portal.portal_key, "2026-11-01"),
        ).fetchone()
        rows = (
            (
                portal.url,
                "legacy portal directory",
                "SOA",
                "portal.html",
                "Research Portal Only",
                "Portal directory page.",
            ),
            (
                "https://www.soa.org/research/ai-pricing-study",
                "AI pricing study",
                "SOA",
                "study.html",
                "AI",
                "Standalone HTML research content.",
            ),
        )
        for url, title, source, filename, category, summary in rows:
            digest = hashlib.sha256(url.encode()).hexdigest()
            storage.insert_file(
                url=url,
                sha256=digest,
                title=title,
                source_site=source,
                source_page_url=portal.url,
                original_filename=filename,
                local_path=f"/tmp/{filename}",
                bytes=10,
                content_type="text/html",
            )
            storage.upsert_catalog_item(
                item={
                    "url": url,
                    "sha256": digest,
                    "category": category,
                    "summary": summary,
                    "keywords": ["research"],
                },
                pipeline_version="source-portals-test",
            )
    finally:
        storage.close()
    assert latest_row[0] == 14
    assert latest_row[1] == dt.datetime(2026, 11, 1, 18, tzinfo=dt.timezone.utc)

    visible = list_files(db_path=app_url, query=parse_file_list_query({}))
    assert visible["total"] == 1
    assert [row["url"] for row in visible["files"]] == [
        "https://www.soa.org/research/ai-pricing-study"
    ]
    assert list_sources(db_path=app_url)["source_options"][0]["count"] == 1
    assert list_categories(db_path=app_url, mode="used")["categories"] == ["AI"]
    storage = Storage(app_url)
    try:
        assert storage.get_file_count(exclude_urls=SOURCE_PORTAL_URLS) == 1
        exported = _query_files_for_export(
            storage, query=parse_file_list_query({}), include_deleted=False
        )
    finally:
        storage.close()
    assert [row["url"] for row in exported] == ["https://www.soa.org/research/ai-pricing-study"]

    source_portals = list_source_portals(db_path=app_url)["portals"]
    arxiv = next(item for item in source_portals if item["portal_key"] == "arxiv")
    assert arxiv["url"] == "https://arxiv.org/" and arxiv["updates"] == []
    synced = next(item for item in source_portals if item["portal_key"] == portal.portal_key)
    assert [item["acquired_on"] for item in synced["updates"]] == ["2026-11-01", "2026-10-31"]
    assert "capture_id" not in synced["updates"][0]
    assert "added" in synced["updates"][0]["description_en"]
    assert "Portal directory page" not in [file["summary"] for file in visible["files"]]


def test_source_portal_worker_fails_without_reader_migration() -> None:
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.source_portals import source_portal_cards

    class MissingConnection:
        @staticmethod
        def table_exists(_table: str) -> bool:
            return False

    class MissingStorage:
        _conn = MissingConnection()
        closed = False

        def close(self) -> None:
            self.closed = True

    storage = MissingStorage()
    with pytest.raises(RuntimeError, match="migration 6"):
        apply_source_portals(
            {"target": "china", "cards": source_portal_cards(), "updates": []},
            storage_factory=lambda: storage,
        )
    assert storage.closed is True


def test_deferred_portal_projection_is_receipt_evidence_without_failing_article_work(
    tmp_path: Path, monkeypatch
) -> None:
    ordinary_url = "https://www.cia-ica.ca/research/ordinary-actuarial-paper/"
    captured = {
        "downloads": [{"url": ordinary_url}],
        "errors": [],
        "request_count": 1,
        "request_limit": 30,
        "budget_exhausted": False,
        "frontier_remaining": 0,
    }
    processed = {
        "candidate_count": 1,
        "pending_article_count": 0,
        "new_versions": 1,
        "duplicates": 0,
        "enriched": 0,
        "ai_candidates": 0,
        "article_errors": [],
        "target": {
            name: {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "ready_status": "succeeded",
            }
            for name in ("china", "overseas")
        },
    }
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: object())
    monkeypatch.setattr(runtime, "_capture", lambda *_args, **_kwargs: captured)
    monkeypatch.setattr(runtime, "_process_articles", lambda *_args, **_kwargs: processed)
    monkeypatch.setattr(
        runtime,
        "_stream_source_portals",
        lambda *_args, **_kwargs: pytest.fail(
            "portal updates must not be sent without both targets"
        ),
    )
    saved_receipt: dict[str, object] = {}

    def save_receipt(_root, _date, _site, stages, evidence, reason, _telemetry=None):
        saved_receipt.update(stages=stages, evidence=evidence, reason=reason)
        return saved_receipt

    monkeypatch.setattr(runtime, "_write_receipt", save_receipt)

    state = {
        "sites": {},
        "articles": {},
        "target_acks": {},
        "pending_source_portal_publications": {
            "soa-research-topics|2026-11-01": {
                "portal_key": "soa-research-topics",
                "capture_id": 9,
                "acquired_on": "2026-11-01",
                "description_zh": "这次多了研究论文。",
                "description_en": "The directory now includes a research paper.",
            }
        },
    }
    config = {
        "state_root": str(tmp_path),
        "receipts_root": str(tmp_path / "receipts"),
        "data_root": str(tmp_path / "data"),
        "targets": {"china": {"host": "reader.example.cn"}},
    }

    result = runtime._run_site("cia-ica", "2026-11-01", config, state, "unused-hub")

    assert result["stages"]["downloaded"]["status"] == "succeeded"
    assert result["stages"]["new_versions"]["status"] == "succeeded"
    portal_evidence = next(
        item
        for item in saved_receipt["evidence"]
        if "Source portal reader projection is deferred" in item
    )
    assert "1 update(s) remain pending" in portal_evidence
    assert "overseas" in portal_evidence
    assert "no serving target received them" in portal_evidence


def test_soa_actual_ai_scopes_publish_legacy_research_intake_to_both_sites(tmp_path, monkeypatch):
    from contextlib import closing

    from ai_actuarial import collection_catalog as catalog
    from ai_actuarial import local_collection_target_worker as worker
    from ai_actuarial import publication_date_hub
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _write_original

    # Public fields retained in the local SOA discovery queue.
    parent = "https://www.soa.org/resources/research-reports/2025/provider-use-ai-healthcare/"
    public_files = "https://www.soa.org/globalassets/assets/files/resources/research-report/2025/"
    original = public_files + "2025-10-provider-use-ai-healthcare.pdf"
    supplement = public_files + "provider-use-ai-healthcare-sc.pdf"
    title = "Provider Use of AI in Healthcare"
    queued = [
        {"url": url, "kind": "document", "depth": 2, "referrer": parent, "title": title}
        for url in (original, supplement)
    ]
    day, run_id = "2026-12-02", "a" * 64
    stamp = f"{day}T14:00:00+00:00"
    seen = {"china": f"{day}T14:02:00+00:00", "overseas": f"{day}T14:03:00+00:00"}
    config = {"targets": {target: {"host": target} for target in seen}}
    dbs = {target: postgres_url_for_path(tmp_path / target / "site") for target in seen}
    state = {"target_acks": {}}
    inventory = {}
    runtime._retain_legacy_catalog_work(runtime.SITES["soa"], {"queue": queued}, inventory)
    frontier = runtime._catalog_frontier(inventory, {}, {}, day)
    assert {row["url"] for row in frontier} == {original, supplement}
    assert all(row["discovery_metadata"]["catalog_lane"] == "history" for row in frontier)
    assert all(
        candidate["sources"][0]["parent_url"] == parent
        for candidate in inventory["candidates"].values()
    )
    assert inventory["candidates"][original]["generation"] == "legacy"
    [stop] = [row for row in frontier if row["url"] == supplement]
    stop.update(attempts=1, last_error="HTTP Error 404 while reading an isolated fixture")
    scopes = [
        {
            "scope_id": catalog.scope_key(scope),
            "url": scope.url,
            "status": "complete",
            "snapshot_id": run_id,
            "previous_snapshot_id": None,
            "observation_run_id": run_id,
            "observation_owner": "soa",
            "page_count": 1,
            "entry_count": 1,
        }
        for scope in runtime.SITE_SKILLS["soa"][1]
    ]
    assert len(scopes) == 2
    assert {runtime.source_portal_for_observation("soa", scope["url"]) for scope in scopes} == {
        "soa-artificial-intelligence"
    }
    inventory["candidates"][original]["state"] = "captured"
    cursor = runtime._queue_identity(next(row for row in frontier if row["url"] == original))
    crawler = runtime._new_crawler(tmp_path)
    crawler._account_http(original)
    run = runtime._catalog_run_summary(
        inventory,
        {
            "site_id": "soa",
            "run_id": run_id,
            "date_local": day,
            "observed_at": stamp,
            "status": "complete",
            "observation_only": False,
            "scopes": scopes,
            "changes": [],
        },
        crawler,
        capture_state={"queue": [stop], "history_progress": {"after": cursor, "finished": 1}},
    )
    run["collection_progress"] = {
        "changed": {"attempted": 0, "finished": 0, "retries": 0, "failed": 0, "requests": 0},
        "history": {"attempted": 1, "finished": 1, "retries": 0, "failed": 0, "requests": 1},
    }
    raw, markdown = b"%PDF-1.4\nIsolated SOA original fixture\n", "Actuarial research"
    sha = hashlib.sha256(raw).hexdigest()
    markdown_sha = hashlib.sha256(markdown.encode()).hexdigest()
    artifact = tmp_path / "provider.pdf"
    artifact.write_bytes(raw)
    file_identity = {
        "url": original,
        "raw_sha256": sha,
        "content_version_id": 1,
    }
    article_key = runtime._file_key(original, sha)
    article = {
        **file_identity,
        "site_id": "soa",
        "detected_kind": "pdf",
        "artifact_path": str(artifact),
        "hub_version": {**file_identity, "blob_available": True, "markdown_sha256": markdown_sha},
        "catalog_material_origin": {
            "run_id": run_id,
            "observed_at": stamp,
            "site_id": "soa",
            "date_local": day,
            "new_version": "1",
        },
    }
    state["articles"] = {article_key: article}
    inventory["candidates"][original].update(state="captured", article_key=article_key)

    def storage(target):
        return Storage(dbs[target], data_root=tmp_path / target)

    def invoke(_config, target, payload):
        def factory():
            return storage(target)

        if payload["operation"] == "sync_source_portals":
            return worker.apply_source_portals(payload, storage_factory=factory)
        assert payload["operation"] == "read_catalog_material_receipts"
        return worker.read_catalog_material_receipts(payload, storage_factory=factory)

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(
        runtime, "catalog_material_members", lambda *_: {"1": {"relationship_pending": False}}
    )
    monkeypatch.setattr(publication_date_hub, "catalog_original_publications", lambda *_: {})
    for target in seen:
        with closing(storage(target)) as store:
            _write_original(
                store,
                original,
                raw,
                {"content_version_id": 1, "raw_sha256": sha},
                seen[target],
                title=title,
                markdown=markdown,
            )
        key = runtime._target_ack_key(target, file_identity)
        state["target_acks"][key] = {
            "status": "acknowledged",
            "ack": {"first_seen": seen[target]},
            "ready_pending": False,
        }
    [event] = runtime._catalog_material_events(
        state,
        inventory,
        {"downloads": [article]},
        {"database": {"new_version_ids": [1]}},
        config,
        None,
        preview=False,
        current_run_id=run_id,
    )
    assert {target: row["first_seen"] for target, row in event["targets"].items()} == seen
    assert all(row["material_status"] == "confirmed" for row in event["targets"].values())
    run["material_events"] = [event]
    root = tmp_path / "receipts"
    stages = {"catalog": runtime._receipt_stage("succeeded")}
    receipt = runtime._write_receipt(root, day, "soa", stages, [], None, catalog_run=run)
    flow = runtime._load_flow_module()
    path = root / day / "soa.json"
    stored = path.read_bytes()
    report = flow.make_report(dt.date.fromisoformat(day), flow.read_receipts(root))
    assert report["material_intake"]["sites"]["soa"]["targets"] == {
        target: {"new": 0, "backfill": 0, "other": 1} for target in seen
    }

    for _ in range(2):
        runtime._queue_source_catalog_runs(state, root, receipt["catalog_runs"])
        sync = runtime._sync_source_portals(state, config, None)
        assert sync["status"] == "succeeded", sync
    for db in dbs.values():
        cards = {row["portal_key"]: row for row in list_source_portals(db_path=db)["portals"]}
        [ordinary] = cards["soa-research-topics"]["catalog_runs"]
        [ai] = cards["soa-artificial-intelligence"]["catalog_runs"]
        assert ordinary["run_id"] == ai["run_id"] == run_id
        assert ordinary["baseline"] == "not_recorded" and ai["baseline"] == "first"
        for projected in (ordinary, ai):
            assert projected["history_cursor"] == cursor
            assert projected["history_remaining"] == 1
            assert projected["progress"] == run["collection_progress"]
        assert ordinary["discoveries"] == []
        [original_row] = ordinary["originals"]
        assert (original_row["url"], original_row["lane"]) == (original, "history")
        assert ordinary["targets"] == {
            target: [{"url": original, "material_id": "1", "timing": "other", "first_seen_utc": at}]
            for target, at in seen.items()
        }
        assert ordinary["stops"] == [
            {"url": supplement, "reason": "download_failed", "http_status": 404}
        ]
        assert ai["originals"] == ai["stops"] == []
        assert ai["targets"] == {"china": [], "overseas": []}
    assert path.read_bytes() == stored


@pytest.mark.parametrize("parent_type", ["none", "conflicting", "foreign", "ordinary", "ai"])
def test_soa_stops_can_add_a_projection_only_with_known_source(tmp_path, parent_type):
    ai, ordinary = "soa-artificial-intelligence", "soa-research-topics"
    ai_scopes = runtime.SITE_SKILLS["soa"][1]
    parent = "https://www.soa.org/resources/research-reports/2025/provider-use-ai-healthcare/"
    url = "https://www.soa.org/globalassets/assets/files/provider-use-ai-healthcare.pdf"
    generic_stop = {"url": url, "lane": "history", "attempts": 1, "error": "HTTP Error 404"}
    if parent_type == "ordinary":
        generic_stop["parent_url"] = parent
    elif parent_type == "ai":
        generic_stop["parent_url"] = ai_scopes[0].url
    elif parent_type == "foreign":
        generic_stop["parent_url"] = "https://actuaries.org/publications/papers/"
    elif parent_type == "conflicting":
        generic_stop["sources"] = [{"parent_url": value} for value in (parent, ai_scopes[0].url)]
    run = {
        "site_id": "soa",
        "run_id": "c" * 64,
        "date_local": "2026-12-02",
        "observed_at": "2026-12-02T14:00:00+00:00",
        "status": "complete",
        "observation_only": False,
        "scopes": [
            {"url": scope.url, "status": "complete", "snapshot_id": "c" * 64} for scope in ai_scopes
        ],
        "changes": [],
        "material_events": [],
        "collection_stops": [generic_stop],
    }
    state = {}
    runtime._queue_source_catalog_runs(state, tmp_path, [run])
    cards = {
        record["portal_key"]: record
        for record in state["pending_source_portal_catalog_runs"].values()
    }
    assert set(cards) == ({ai, ordinary} if parent_type == "ordinary" else {ai})
    expected = [{"url": url, "reason": "download_failed", "http_status": 404}]
    assert cards[ai]["baseline"] == "first"
    assert cards[ai]["stops"] == (expected if parent_type == "ai" else [])
    if parent_type == "ordinary":
        assert cards[ordinary]["baseline"] == "not_recorded"
        assert cards[ordinary]["stops"] == expected
        assert cards[ordinary]["originals"] == []


def test_soa_topic_intake_keeps_the_exact_originals_source_portal(tmp_path):
    from ai_actuarial.source_portals import SOURCE_PORTALS_BY_KEY

    ai_key, general_key = "soa-artificial-intelligence", "soa-research-topics"
    ai_url, general_url = (SOURCE_PORTALS_BY_KEY[key].url for key in (ai_key, general_key))
    report_url = (
        "https://www.soa.org/resources/research-reports/2026/ai-defined-contribution-plans/"
    )
    general_report = "https://www.soa.org/resources/research-reports/2026/pension-risk/"
    day, stamp, run_id = "2026-12-02", "2026-12-02T14:00:00+00:00", "a" * 64

    def event(url, parent, version, target):
        return {
            "event": "intake",
            "url": url,
            "version_id": version,
            "material_id": version,
            "raw_sha256": version * 64,
            "sources": [{"parent_url": parent, "run_id": run_id}],
            "targets": {
                target: {
                    "status": "acknowledged",
                    "material_status": "confirmed",
                    "first_seen": stamp,
                    "first_seen_local_date": day,
                    "receipt_id": f"{target}:{version}",
                }
            },
        }

    run = {
        "site_id": "soa",
        "run_id": run_id,
        "date_local": day,
        "observed_at": stamp,
        "status": "complete",
        "observation_only": False,
        "changes": [],
        "scopes": [{"url": url, "status": "complete"} for url in (ai_url, general_url)],
        "material_events": [
            event(report_url, ai_url, "1", "china"),
            event(general_report, general_url, "2", "overseas"),
            {**event(report_url, general_url, "3", "china"), "targets": {}},
        ],
    }
    state = {}
    runtime._queue_source_catalog_runs(state, tmp_path, [run])
    cards = state["pending_source_portal_catalog_runs"]
    for key, url, target, other in (
        (ai_key, report_url, "china", "overseas"),
        (general_key, general_report, "overseas", "china"),
    ):
        card = cards[f"{key}|{run_id}"]
        assert [row["url"] for row in card["originals"]] == (
            [url] if key == ai_key else [url, report_url]
        )
        assert [row["url"] for row in card["targets"][target]] == [url]
        assert card["targets"][other] == []


@pytest.mark.parametrize(
    ("error", "requests", "summary", "reason", "status"),
    [
        (
            "HTTP Error 404 while reading C:/private/attachment.pdf",
            2,
            "download_failed",
            "download_failed",
            404,
        ),
        (
            "HTTP Error 404 while reading C:/private/attachment.pdf",
            30,
            "download_failed",
            "download_failed",
            404,
        ),
        ("read timeout from local state", 2, "download_failed", "download_failed", None),
        (None, 30, "budget", "budget", None),
        (None, 2, "empty", "pending", None),
    ],
)
def test_source_and_weekly_projections_keep_public_collection_stop_reason(
    tmp_path, error, requests, summary, reason, status
):
    from ai_actuarial.local_weekly_publication import _snapshot_material_intake
    from ai_actuarial.source_portal_daily import validate_catalog_projection

    url = "https://www.blackactuaries.org/public-meeting.pdf"
    day, stamp, run_id = "2026-12-02", "2026-12-02T14:00:00+00:00", "a" * 64
    stop = {"url": url, "error": error, "lane": "changed", "attempts": 1}
    run = {
        "site_id": "iaba",
        "run_id": run_id,
        "date_local": day,
        "observed_at": stamp,
        "status": "complete",
        "observation_only": False,
        "changes": [],
        "material_events": [],
        "request_count": requests,
        "request_limit": 30,
        "collection_stops": [stop],
    }
    state = {}
    runtime._queue_source_catalog_runs(state, tmp_path, [run])
    [projected] = state["pending_source_portal_catalog_runs"].values()
    expected = {"url": url, "reason": reason}
    if status:
        expected["http_status"] = status
    assert projected["reason"] == summary and projected["stops"] == [expected]
    validate_catalog_projection(projected, {"iaba-official-site"})
    if status == 404 and requests == 2:
        with pytest.raises(ValueError, match="invalid public collection stop reason"):
            validate_catalog_projection(
                {**projected, "stops": [{**expected, "error": error}]}, {"iaba-official-site"}
            )
    flow = runtime._load_flow_module()
    ledger = flow._catalog_week(
        dt.date.fromisoformat(day), {(day, "iaba"): {"catalog_runs": [run]}}
    )
    weekly = _snapshot_material_intake(ledger, [], [], {})
    assert weekly["rounds"][0]["collection_stops"] == [
        {**expected, "lane": "changed", "attempts": 1}
    ]
    assert run["collection_stops"] == [stop] and stop["error"] == error


def test_catalog_source_runs_read_back_on_both_sites_with_replay(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial.api.services.read import list_source_portals
    from ai_actuarial.local_collection_target_worker import apply_source_portals
    from ai_actuarial.source_portals import SOURCE_PORTALS_BY_KEY, source_portal_cards
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    urls = {
        target: postgres_url_for_path(tmp_path / target / "index.db")
        for target in ("china", "overseas")
    }
    config = {"targets": {target: {"host": target} for target in urls}}
    options = [
        ("iaba", "iaba-official-site"),
        ("eaa", "eaa-official-site"),
        ("italy", "italy-publications"),
    ]
    runs = []
    for index, (site, key) in enumerate(options):
        url = SOURCE_PORTALS_BY_KEY[key].url
        stamp = "2026-12-01T11:00:00+00:00"
        blocked = site == "italy"
        scope = {"status": "pending" if blocked else "complete", "url": url, "scope_id": str(index)}
        if blocked:
            scope.update(
                error="ValueError: publisher entry is an incomplete archive demo", resume_url=url
            )
        runs.append(
            {
                "site_id": site,
                "run_id": str(index + 1) * 64,
                "date_local": "2026-12-01",
                "observed_at": stamp,
                "status": scope["status"],
                "observation_only": False,
                "scopes": [scope],
                "history_remaining": 0 if not blocked else None,
                "request_count": 1,
                "request_limit": 30,
                "changes": (
                    []
                    if blocked
                    else [{"url": url + "study.pdf", "kind": "file", "change": "new_url"}]
                ),
                "material_events": [],
            }
        )
    state = {}
    iaba = runs[0]
    observed_on, confirmed_on = iaba["date_local"], "2026-12-02"
    first_seen = f"{confirmed_on}T18:00:00+00:00"
    iaba_original = {
        "event": "intake",
        "version_id": "1",
        "material_id": "1",
        "url": iaba["changes"][0]["url"],
        "raw_sha256": "a" * 64,
        "origin": {
            field: iaba[field] for field in ("run_id", "site_id", "date_local", "observed_at")
        },
        "targets": {"china": {"status": "not_sent", "material_status": "pending"}},
    }
    iaba["material_events"].append(iaba_original)
    runtime._queue_source_catalog_runs(state, tmp_path, runs)
    original = dict(state["pending_source_portal_catalog_runs"])
    failed = False

    def stream(_config, target, updates, *, catalog_runs=None):
        nonlocal failed
        if catalog_runs and target == "overseas" and not failed:
            failed = True
            raise OSError("isolated target unavailable")
        return apply_source_portals(
            {
                "target": target,
                "cards": source_portal_cards(),
                "updates": updates,
                **({"catalog_runs": catalog_runs} if catalog_runs else {}),
            },
            storage_factory=lambda: Storage(urls[target]),
        )

    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    assert runtime._sync_source_portals(state, config, None)["status"] == "partial"
    assert state["pending_source_portal_catalog_runs"] == original
    result = runtime._sync_source_portals(state, config, None)
    assert result["status"] == "succeeded", result["errors"]
    assert not state["pending_source_portal_catalog_runs"]
    for db in urls.values():
        cards = {card["portal_key"]: card for card in list_source_portals(db_path=db)["portals"]}
        for source, portal in options:
            [projected] = cards[portal]["catalog_runs"]
            assert projected["site_id"] == source
            assert projected["targets"] == {"china": [], "overseas": []}
            if source == "italy":
                assert projected["reason"] == "placeholder" and projected["stops"]
                assert not projected["discoveries"]
            else:
                assert projected["reason"] == "empty" and projected["discoveries"]

    flow = runtime._load_flow_module()
    received = {
        **iaba_original,
        "followup_at": first_seen,
        "targets": {
            "china": {
                "status": "acknowledged",
                "material_status": "confirmed",
                "receipt_id": "china:1",
                "first_seen": first_seen,
                "first_seen_local_date": confirmed_on,
            }
        },
    }
    runtime._atomic_json(
        tmp_path / flow.CATALOG_FOLLOWUPS_FILE,
        {"schema_version": 1, "events": {"iaba-study": received}},
    )
    runtime._queue_source_catalog_runs(state, tmp_path, [iaba])
    assert runtime._sync_source_portals(state, config, None)["status"] == "succeeded"
    for db in urls.values():
        card = next(
            card
            for card in list_source_portals(db_path=db)["portals"]
            if card["portal_key"] == "iaba-official-site"
        )
        [projected] = card["catalog_runs"]
        assert projected["date_local"] == observed_on and projected["run_id"] == iaba["run_id"]
        assert projected["reason"] == "readback"
        assert projected["target_intake_status"] == {"china": "pending", "overseas": "complete"}
        assert projected["targets"] == {"china": [], "overseas": []}
        [original] = projected["originals"]
        assert original["targets"]["china"]["first_seen"] == first_seen
        assert original["targets"]["china"]["first_seen_local_date"] == confirmed_on
        assert original["targets"]["china"]["intake_run_pending"] is True
    receipts = {(observed_on, "iaba"): {"catalog_runs": [iaba]}}
    followups = {"iaba-study": received}
    assert not flow._catalog_week(
        dt.date.fromisoformat(observed_on), receipts, local_days=1, followups=followups
    )["intakes"]["china"]
    assert (
        len(
            flow._catalog_week(
                dt.date.fromisoformat(confirmed_on), receipts, local_days=1, followups=followups
            )["intakes"]["china"]
        )
        == 1
    )
    week = (
        dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc),
    )
    assert (
        len(
            flow._catalog_week(week[1].date(), receipts, utc_period=week, followups=followups)[
                "intakes"
            ]["china"]
        )
        == 1
    )


@pytest.mark.parametrize("include_active", [False, True])
def test_retired_cards_stay_hidden_with_persisted_rows_and_empty_fallback(
    monkeypatch, include_active
):
    from unittest.mock import MagicMock

    from ai_actuarial.api.services import read

    old = "istituto-historical-site"
    storage = MagicMock()
    cards = [(old, "https://retired.example/", *["old"] * 6, 1)]
    if include_active:
        cards.append(("custom", "https://example.org/", *["active"] * 6, 2))
    storage._conn.execute.return_value.fetchall.side_effect = [
        cards,
        [(old, "2026-12-01", "旧", "Old", None)],
        [(old,)],
    ]
    monkeypatch.setattr(read, "Storage", lambda _: storage)
    monkeypatch.setattr(read, "_arxiv_intake_days", lambda *_: [])
    public = read.list_source_portals(db_path="unused", include_collection_activity=False)
    keys = {card["portal_key"] for card in public["portals"]}
    assert keys == ({"custom"} if include_active else set(SOURCE_PORTALS_BY_KEY))
    assert old not in keys
    assert read.source_portal_daily_intake(db_path="unused", day=dt.date(2026, 12, 1)) == {
        "intake": {}
    }
    storage.query_files_with_catalog.assert_not_called()


def test_retired_pending_work_is_archived_once_without_blocking_active_batches(
    tmp_path, monkeypatch
):
    old, live, day = "istituto-historical-site", "iaba-official-site", "2026-12-12"
    path = tmp_path / "runtime-state.json"
    state = runtime._load_state(path)
    update = {
        "portal_key": live,
        "capture_id": 687,
        "captured_at": day + "T12:30:00+00:00",
        "capture_kind": "daily_projection",
        "acquired_on": day,
        "description_zh": "已核查",
        "description_en": "Checked",
    }
    state["pending_source_portal_publications"] = {live + "|" + day: update}
    state["pending_source_portal_catalog_runs"] = {live + "|run": {"portal_key": live}}
    retired = {
        "pending_source_portal_publications": (old + "|" + day, dict(update, portal_key=old)),
        "pending_source_portal_catalog_runs": (old + "|run", {"portal_key": old, "run_id": "run"}),
        "source_portal_daily_runs": ("daily", {"site_id": "istituto-italiano-degli-attuari"}),
    }
    for name, (identity, payload) in retired.items():
        state.setdefault(name, {})[identity] = payload
    capture = {"portal_key": old, "artifact_path": "retained.html"}
    state["pending_source_portal_captures"] = [capture]
    state["pending_source_portal_projection_versions"] = [42]
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", path)
    monkeypatch.setattr(
        runtime, "content_hub_source_portal_dates_for_versions", lambda *a, **kw: [(old, day)]
    )

    def latest(*, portal_key, **kwargs):
        assert portal_key == live
        return update

    calls = []

    def stream(_config, target, updates, *, catalog_runs=None):
        rows = updates or catalog_runs or []
        assert all(r["portal_key"] == live for r in rows)
        calls.append((target, len(updates), len(catalog_runs or [])))
        return {"catalog_runs_synced": len(catalog_runs or [])}

    monkeypatch.setattr(runtime, "content_hub_latest_source_portal_update", latest)
    monkeypatch.setattr(runtime, "_stream_source_portals", stream)
    config = {"targets": {k: {"host": k} for k in ("china", "overseas")}}
    for _ in range(2):
        result = runtime._sync_source_portals(state, config, None)
        assert result["status"] == "succeeded", result
        state = runtime._load_state(path)
        assert all(not state[name] for name in retired)
        assert not state["pending_source_portal_captures"]
        assert not state["pending_source_portal_projection_versions"]
        archive = state["retired_source_portal_work"]
        assert len(archive) == 4
        for name, (identity, payload) in retired.items():
            assert {"queue": name, "identity": identity, "payload": payload} in archive
        assert {"queue": "pending_source_portal_captures", "payload": capture} in archive
    assert calls == [
        (target, n, m) for target in ("china", "overseas") for n, m in [(1, 0), (0, 1)]
    ]
