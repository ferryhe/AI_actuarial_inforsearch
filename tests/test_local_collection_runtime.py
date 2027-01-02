from __future__ import annotations

import base64
import hashlib
import json
import shlex
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ai_actuarial.capacity as capacity
import ai_actuarial.content_hub as content_hub
import ai_actuarial.local_collection_runtime as runtime


def test_registry_and_audited_source_filters_cover_all_active_sites() -> None:
    assert len(runtime.SITES) == 32
    assert "istituto-italiano-degli-attuari" not in runtime.SITES
    assert tuple(runtime.SITES) == tuple(runtime.SITE_SKILLS)
    assert all(site.action == "collect" for site in runtime.SITES.values())
    flow = runtime._load_flow_module()
    assert flow._action("iaba", date(2026, 11, 30)) == "monitor_only"
    assert flow._action("istituto-italiano-degli-attuari", date(2026, 11, 30)) == "hold"
    assert {
        item["site_id"]
        for offset in range(6)
        for item in flow.make_plan(date(2026, 12, 13 + offset))["items"]
        if item["action"] == "collect"
    } == set(runtime.SITES)
    assert runtime.SITES["iaa"].seeds[0] == "https://actuaries.org/publications/papers/"
    aict = runtime.SITES["aict"]
    assert not runtime._allowed_path("https://www.airc.org.tw/re/pdf/old-rule.pdf", aict)
    assert not runtime._site_candidate_allowed(
        aict, "https://www.airc.org.tw/memberconf/meeting.pdf"
    )
    assert runtime._allowed_path("https://www.airc.org.tw/rule/101", aict)


def test_iaa_filter_excludes_organization_chart_but_keeps_ai_governance_research() -> None:
    iaa = runtime.SITES["iaa"]
    chart_url = "https://actuaries.org/app/uploads/2026/04/IAA_Org_Chart_2026.pdf"
    chart_title = "Organizational Chart"
    assert not runtime._site_candidate_allowed(iaa, chart_url, chart_title, {})
    assert not runtime._site_document_relevant(
        iaa, chart_url, chart_title, "https://actuaries.org/publications/papers/", {}
    )

    governance_url = "https://actuaries.org/paper/artificial-intelligence-governance-framework/"
    governance_title = "Artificial Intelligence Governance Framework"
    assert runtime._site_candidate_allowed(iaa, governance_url, governance_title, {})
    assert runtime._site_document_relevant(
        iaa, governance_url, governance_title, "https://actuaries.org/publications/papers/", {}
    )


def test_iaa_observed_administrative_pdfs_are_filtered_but_research_is_kept() -> None:
    iaa = runtime.SITES["iaa"]
    administrative_urls = (
        "https://actuaries.org/app/uploads/2025/04/Statutes.pdf",
        "https://actuaries.org/app/uploads/2025/04/Statutes_FR.pdf",
        "https://actuaries.org/app/uploads/2025/04/2012-Subsidiarity-Principle-EN.pdf",
        "https://actuaries.org/app/uploads/2025/04/2012-Subsidiarity-Principle-FR.pdf",
        "https://actuaries.org/app/uploads/2025/04/InternalRegulations.pdf",
    )
    for url in administrative_urls:
        assert not runtime._site_candidate_allowed(iaa, url, "", {})
        assert not runtime._site_document_relevant(
            iaa, url, "", "https://actuaries.org/guidelines-and-policies/", {}
        )

    research_url = "https://actuaries.org/paper/artificial-intelligence-governance-framework/"
    assert runtime._site_candidate_allowed(
        iaa, research_url, "Artificial Intelligence Governance Framework", {}
    )


def test_unknown_historical_source_is_not_rewritten_as_a_live_site(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        runtime, "ingest_live_article", lambda **_kwargs: pytest.fail("must not invent source")
    )
    with pytest.raises(runtime.RuntimeErrorSafe, match="without known source-site provenance"):
        runtime._restore_hub_blob(
            {
                "url": "https://example.test/historical.pdf",
                "source_site": None,
                "content_version_id": 18,
                "bilingual_metadata": {"en": {"title": "Historical paper"}},
            },
            b"verified source bytes",
            "unused-hub",
        )


def test_realistic_json_and_embedded_site_adapters_apply_include_rules() -> None:
    cia = runtime.SITES["cia-research-publications"]
    queue: list[dict] = []
    queued: set[str] = set()
    wordpress = [
        {
            "id": 44,
            "link": "https://www.cia-ica.ca/publications/ai-pricing-report",
            "title": {"rendered": "AI pricing research report"},
            "content": {
                "rendered": '<a href="/app/uploads/2026/10/ai-pricing-report.pdf">Download paper</a>'
            },
            "acf": {
                "attachment": {
                    "url": "https://www.cia-ica.ca/app/uploads/2026/10/ai-pricing-report.pdf"
                }
            },
        }
    ]
    runtime._enqueue_wordpress_results(
        cia,
        {"url": "https://www.cia-ica.ca/wp-json/wp/v2/publication?page=1", "page": 1},
        json.dumps(wordpress).encode(),
        {"x-wp-totalpages": "1"},
        "https://www.cia-ica.ca/wp-json/wp/v2/publication?page=1",
        queue,
        queued,
    )
    assert any(
        row["kind"] == "document" and row["url"].endswith("ai-pricing-report.pdf") for row in queue
    )
    assert any(row["kind"] == "page" and row["url"].endswith("ai-pricing-report") for row in queue)

    cia_news_queue: list[dict] = []
    runtime._enqueue_wordpress_results(
        runtime.SITES["cia-ica"],
        {"url": "https://www.cia-ica.ca/wp-json/wp/v2/news", "collection": "news"},
        json.dumps(
            [
                {
                    "id": 843131,
                    "link": "https://www.cia-ica.ca/news/actuaries-ai-lessons-legal-troubles/",
                    "title": {"rendered": "Actuaries, AI, Lessons &amp; Legal Troubles"},
                    "content": {"rendered": "<p>News article body.</p>"},
                }
            ]
        ).encode(),
        {},
        "https://www.cia-ica.ca/wp-json/wp/v2/news",
        cia_news_queue,
        set(),
    )
    assert cia_news_queue == [
        {
            "url": "https://www.cia-ica.ca/news/actuaries-ai-lessons-legal-troubles/",
            "kind": "page",
            "depth": 1,
            "referrer": "https://www.cia-ica.ca/wp-json/wp/v2/news",
            "title": "Actuaries, AI, Lessons & Legal Troubles",
            "discovery_metadata": {"wp_id": 843131, "cia_news": True},
        }
    ]

    caa = runtime.SITES["caa"]
    queue, queued = [], set()
    runtime._enqueue_caa_results(
        caa,
        {
            "kind": "json_post",
            "news_type": 12,
            "page": 1,
            "page_size": 50,
            "url": "https://www.e-caa.org.cn/systemNews/getNewsInfo/index?newsType=12",
        },
        json.dumps(
            {
                "rows": [
                    {
                        "informationTitle": "人工智能研究论文",
                        "informationUrl": "/upload/research/ai-paper.pdf",
                    }
                ],
                "records": 1,
            }
        ).encode(),
        "https://www.e-caa.org.cn/systemNews/getNewsInfo/index?newsType=12",
        queue,
        queued,
    )
    assert any(row["kind"] == "document" and row["url"].endswith("ai-paper.pdf") for row in queue)

    australia = runtime.SITES["australia"]
    queue, queued = [], set()
    hits = {
        "hits": [
            {
                "name": "Public AI research report",
                "slug": "/research-analysis/ai-report",
                "accessLevel": ["public"],
                "contentTypes": ["Publication > Report"],
                "practiceAreas": ["AI"],
            },
            {
                "name": "Restricted AI paper",
                "slug": "/research-analysis/restricted",
                "accessLevel": ["members"],
                "contentTypes": ["Publication > Report"],
            },
            {
                "name": "AI webinar",
                "slug": "/events/ai-webinar",
                "accessLevel": ["public"],
                "contentTypes": ["Event"],
            },
        ],
        "nbPages": 1,
    }
    runtime._enqueue_australia_results(
        australia,
        {"page": 0, "content_type": "Publication > Report", "url": "https://search.test/query"},
        json.dumps(hits).encode(),
        "https://search.test/query",
        queue,
        queued,
    )
    assert [row["title"] for row in queue] == ["Public AI research report"]
    parsed = runtime._parse_algolia_script(
        "const appId = '54YLV1QRFB'; const apiKey='abcdefghijklmnopqrstuvwxyz123456'; const indexName='prod_actuaries_search';"
    )
    assert parsed == {
        "api_key": "abcdefghijklmnopqrstuvwxyz123456",
        "app_id": "54YLV1QRFB",
        "index": "prod_actuaries_search",
    }

    swiss_document = json.dumps(
        {
            "items": [
                {
                    "title": "AI pricing research",
                    "downloadLinkDokument": "/media/ai.pdf",
                    "documentCategoryId": 8,
                },
                {
                    "title": "Membership statutes",
                    "downloadLinkDokument": "/media/statutes.pdf",
                    "documentCategoryId": 5,
                },
                {
                    "title": "Professional standard",
                    "downloadLinkDokument": "/media/standard.pdf",
                    "documentCategoryId": 2,
                },
            ]
        }
    )
    records = runtime._parse_swiss_embedded_documents(
        f"<script>window.download = {swiss_document};</script>"
    )
    assert [item["title"] for item in records if runtime._swiss_document_is_relevant(item)] == [
        "AI pricing research",
        "Professional standard",
    ]


class _FixtureCrawler:
    def __init__(self, listing: bytes, documents: list[bytes]) -> None:
        self.listing = listing
        self.documents = iter(documents)
        self.site_attempts = 0
        self.site_budget = 30
        self.requests: list[str] = []

    def begin_site(self, budget: int) -> None:
        self.site_attempts = 0
        self.site_budget = min(runtime.MAX_SITE_REQUESTS, budget)

    def _request(self, url: str, **_kwargs):
        self.site_attempts += 1
        self.requests.append(url)
        return self.listing, {"content-type": "text/html"}, url

    def _download_file(self, url: str, staging_dir: Path, **_kwargs):
        self.site_attempts += 1
        raw = next(self.documents)
        staging_dir.mkdir(parents=True, exist_ok=True)
        path = staging_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.pdf"
        path.write_bytes(raw)
        return (
            path,
            {"content-type": "application/pdf"},
            url,
            hashlib.sha256(raw).hexdigest(),
            len(raw),
        )


@pytest.mark.parametrize("persistent", [False, True])
def test_uk_checkpoint_contention_does_not_skip_the_next_download(
    persistent: bool, tmp_path: Path, monkeypatch
) -> None:
    site = runtime.SITES["ifoa-uk"]
    urls = [
        "https://actuaries.org.uk/media/leiju4uv/longevitybulletin-issue-11.pdf",
        "https://actuaries.org.uk/media/mdljing3/longevity-bulletin-issue-13.pdf",
    ]
    queue = [{"url": url, "kind": "document", "depth": 0} for url in urls]
    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    state = runtime._load_state(state_path)
    state["sites"][site.site_id] = {"queue": queue, "cursor": 0}
    runtime._atomic_json(state_path, state)
    checkpoint_before = state_path.read_bytes()
    raw = _generated_text_pdf()
    config = {"state_root": str(tmp_path)}
    calls = []

    def run_site(_site_id, _day, _config, state, _hub, **_kwargs):
        capture = runtime._capture(
            site,
            state,
            _FixtureCrawler(b"", [raw, raw]),
            tmp_path / "data",
            state["sites"][site.site_id],
            initial_frontier=queue,
            record_portals=False,
        )
        calls.append(capture)
        return {}

    monkeypatch.setattr(runtime, "_run_site", run_site)
    monkeypatch.setattr(
        runtime,
        "_load_flow_module",
        lambda: SimpleNamespace(
            CATALOG_START=date(2026, 12, 1),
            make_plan=lambda *_args: {"items": [{"site_id": site.site_id, "action": "collect"}]},
        ),
    )
    replace = runtime.os.replace
    blocked = 0

    def contend(source, destination):
        nonlocal blocked
        if destination == state_path and (persistent or not blocked):
            blocked += 1
            error = PermissionError("runtime-state.json is temporarily open")
            error.winerror = 5
            raise error
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.os, "replace", contend)
        patch.setattr(runtime.time, "sleep", lambda _delay: None)
        if persistent:
            with pytest.raises(
                runtime._CaptureCheckpointFailed, match="could not save capture progress"
            ):
                runtime._daily_run("2026-12-15", config, observe_only=True)
            assert blocked == 5
            assert not calls
            assert state_path.read_bytes() == checkpoint_before
        else:
            runtime._daily_run("2026-12-15", config, observe_only=True)
            assert blocked == 1
    if persistent:
        runtime._daily_run("2026-12-15", config, observe_only=True)

    [capture] = calls
    assert [article["url"] for article in capture["downloads"]] == urls
    assert capture["errors"] == []
    saved = runtime._load_state(state_path)
    assert saved["sites"][site.site_id]["cursor"] == len(urls)
    assert not saved["sites"][site.site_id].get("retry_queue")
    assert all(row.get("attempts", 0) == 0 for row in saved["sites"][site.site_id]["queue"])
    assert not list(tmp_path.glob(".runtime-state.json.*.tmp"))


def _generated_text_pdf(*, page_count: int = 1, password: str | None = None) -> bytes:
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for _ in range(page_count):
        page = writer.add_blank_page(width=612, height=792)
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
        content = DecodedStreamObject()
        text = "Actuarial public PDF extraction text. " * 4
        content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    if password is not None:
        writer.encrypt(password)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("password", [None, ""])
def test_pdf_extraction_supports_unencrypted_and_empty_password_files(
    password: str | None, tmp_path: Path
) -> None:
    raw = _generated_text_pdf(password=password)

    markdown = runtime._extract_markdown(
        raw, "application/pdf", "https://documents.example/report.pdf", tmp_path
    )

    assert "Page 1" in markdown
    assert "Actuarial public PDF extraction text." in markdown


def test_pdf_extraction_rejects_files_with_a_required_password(tmp_path: Path) -> None:
    raw = _generated_text_pdf(password="user-password")

    with pytest.raises(runtime.RuntimeErrorSafe, match="encrypted PDF requires a password"):
        runtime._extract_markdown(
            raw, "application/pdf", "https://documents.example/report.pdf", tmp_path
        )


def test_pdf_extraction_preserves_page_and_markdown_size_limits(
    tmp_path: Path, monkeypatch
) -> None:
    too_many_pages = _generated_text_pdf(page_count=601)
    with pytest.raises(runtime.RuntimeErrorSafe, match="600-page extraction limit"):
        runtime._extract_markdown(
            too_many_pages,
            "application/pdf",
            "https://documents.example/report.pdf",
            tmp_path,
        )

    monkeypatch.setattr(runtime, "MAX_MARKDOWN_CHARS", 80)
    too_much_text = _generated_text_pdf()
    with pytest.raises(runtime.RuntimeErrorSafe, match="bounded Markdown extraction size"):
        runtime._extract_markdown(
            too_much_text,
            "application/pdf",
            "https://documents.example/report.pdf",
            tmp_path,
        )


def test_iaa_administrative_pdfs_are_rejected_before_frontier_enqueue(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    admin_urls = (
        "/app/uploads/2025/04/Statutes.pdf",
        "/app/uploads/2025/04/Statutes_FR.pdf",
        "/app/uploads/2025/04/2012-Subsidiarity-Principle-EN.pdf",
        "/app/uploads/2025/04/2012-Subsidiarity-Principle-FR.pdf",
        "/app/uploads/2025/04/InternalRegulations.pdf",
    )
    links = "".join(f'<a href="{url}">Administrative document</a>' for url in admin_urls)
    links += (
        '<a href="/paper/artificial-intelligence-governance-framework/">'
        "Artificial Intelligence Governance Framework</a>"
        '<a href="/app/uploads/2026/10/AI-Research-Report.pdf">AI research report</a>'
    )
    listing = f"<html><body>{links}</body></html>".encode()
    site = runtime.SITES["iaa"]
    seed = "https://actuaries.org/publications/papers/"
    site_state = {
        "queue": [{"url": seed, "kind": "page", "depth": 0, "referrer": seed}],
        "cursor": 0,
        "visited": [],
    }
    state = {"articles": {}, "sites": {"iaa": site_state}}

    class OneRequestCrawler(_FixtureCrawler):
        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = 1

    result = runtime._capture(
        site, state, OneRequestCrawler(listing, []), tmp_path / "data", site_state
    )

    queued_urls = {row["url"] for row in site_state["queue"]}
    assert result["request_count"] == 1
    assert result["frontier_remaining"] == 2
    assert all(f"https://actuaries.org{url}" not in queued_urls for url in admin_urls)
    assert (
        "https://actuaries.org/paper/artificial-intelligence-governance-framework/" in queued_urls
    )
    assert "https://actuaries.org/app/uploads/2026/10/AI-Research-Report.pdf" in queued_urls


@pytest.mark.parametrize(
    ("kind", "content_type"),
    [
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
        ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ],
)
@pytest.mark.parametrize("frontier_kind", ["page", "document"])
@pytest.mark.parametrize("generic_mime", [False, True], ids=["office-mime", "generic-mime"])
def test_extensionless_ooxml_download_uses_format_for_capture_and_extraction(
    kind: str,
    content_type: str,
    frontier_kind: str,
    generic_mime: bool,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from io import BytesIO

    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    if generic_mime:
        content_type = "application/octet-stream"
    marker = "Supported actuarial research content from an extensionless Office download. " * 4
    output = BytesIO()
    if kind == "docx":
        document = Document()
        document.add_paragraph(marker)
        document.save(output)
    elif kind == "pptx":
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 5_000_000, 1_000_000).text_frame.text = marker
        presentation.save(output)
    else:
        workbook = Workbook()
        workbook.active.append(["Actuarial research", marker])
        workbook.save(output)
    raw = output.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    url = "https://documents.example/document/download?id=123"
    referrer = "https://documents.example/research/"
    site = runtime.Site("ooxml-fixture", "collect", (url,), ("documents.example",))

    class DownloadCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, request_url: str, **_kwargs):
            assert frontier_kind == "page" and request_url == url
            self.site_attempts += 1
            return raw, {"content-type": content_type}, url

        def _download_file(self, request_url: str, target_dir: Path, *, delay_seconds: float):
            assert frontier_kind == "document" and request_url == url
            del delay_seconds
            self.site_attempts += 1
            staging = target_dir / "_tmp" / "extensionless-download.part"
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_bytes(raw)
            return staging, {"content-type": content_type}, url, digest, len(raw)

    article_state = {"articles": {}}
    capture = runtime._capture(
        site,
        article_state,
        DownloadCrawler(),
        tmp_path / "data",
        {},
        initial_frontier=[
            {
                "url": url,
                "kind": frontier_kind,
                "depth": 0,
                "referrer": referrer,
                "title": "Actuarial research report",
            }
        ],
    )

    assert capture["request_count"] == 1
    assert capture["errors"] == []
    assert len(capture["downloads"]) == 1
    article = capture["downloads"][0]
    assert article["detected_kind"] == kind
    assert article["content_type"] == content_type
    assert article["original_format"] == {
        "declared_content_type": content_type,
        "declared_extension": "",
        "observed_type": kind,
        "conflict_reason": "",
    }
    assert article["source_page_url"] == referrer
    assert Path(article["artifact_path"]).read_bytes() == raw
    extracted = runtime._extract_markdown(raw, content_type, article["url"], tmp_path / "data")
    assert marker.strip() in extracted


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body>Sign in to see the original presentation.</body></html>",
        b"PK\x03\x04truncated",
    ],
)
def test_page_with_office_mime_rejects_invalid_original(body, tmp_path, monkeypatch):
    class Crawler(_FixtureCrawler):
        def _request(self, url, **_kwargs):
            self.site_attempts += 1
            return (
                body,
                {
                    "content-type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"
                },
                url,
            )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    url = "https://documents.example/research/download"
    site = runtime.Site("office-fixture", "collect", (url,), ("documents.example",))
    capture = runtime._capture(site, {"articles": {}}, Crawler(b"", []), tmp_path / "data", {})
    assert capture["request_count"] == 1
    assert not capture["downloads"]
    assert "invalid Office document" in capture["errors"][0]


def test_page_with_xml_mime_still_discovers_sitemap_document(tmp_path, monkeypatch):
    url = "https://documents.example/sitemap"
    original = "https://documents.example/research/document.pdf"

    class Crawler(_FixtureCrawler):
        def _request(self, request_url, **_kwargs):
            assert request_url == url
            self.site_attempts += 1
            return (
                f"<?xml version='1.0'?><urlset><url><loc>{original}</loc></url></urlset>".encode(),
                {"content-type": "application/xml; charset=utf-8"},
                url,
            )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    site = runtime.Site("xml-fixture", "collect", (url,), ("documents.example",))
    crawler = Crawler(b"", [_generated_text_pdf()])
    capture = runtime._capture(site, {"articles": {}}, crawler, tmp_path / "data", {})
    assert capture["request_count"] == 2
    assert not capture["errors"]
    assert [article["url"] for article in capture["downloads"]] == [original]


@pytest.mark.parametrize(
    ("file_name", "mime", "observed", "admitted", "conflict"),
    [
        ("report.pdf", "application/pdf", "pdf", True, ""),
        ("download", "application/octet-stream", "pdf", True, ""),
        ("file.zip", "application/zip", "zip", False, ""),
        ("file.docx", "application/zip", "zip", False, "declared_type_mismatch"),
        ("file.pdf", "application/pdf", "zip", False, "declared_pdf_mismatch"),
        ("file.pdf", "application/pdf", "unknown", False, "declared_pdf_mismatch"),
        ("file.xlsm", "application/octet-stream", "xlsm", False, ""),
        ("file.xltx", "application/octet-stream", "xltx", False, ""),
        ("file.xltm", "application/octet-stream", "xltm", False, ""),
        (
            "file.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xltx",
            True,
            "declared_type_mismatch",
        ),
        (
            "file.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xlsm",
            True,
            "declared_type_mismatch",
        ),
        ("file.mp4", "video/mp4", "mp4", False, ""),
        ("file.pdf", "application/pdf", "html", False, "declared_pdf_mismatch"),
    ],
)
def test_document_capture_keeps_original_format_and_admission(
    file_name, mime, observed, admitted, conflict, tmp_path, monkeypatch
):
    from io import BytesIO
    from zipfile import ZipFile

    from openpyxl import Workbook

    if observed == "pdf":
        raw = _generated_text_pdf()
    elif observed == "mp4":
        raw = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42"
    elif observed == "html":
        raw = b"<!doctype html><html><body>Download unavailable</body></html>"
    elif observed == "unknown":
        raw = b"PK\x03\x04truncated container"
    elif observed == "zip":
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("notes.txt", "<title>Contents of a generic ZIP</title>")
        raw = output.getvalue()
    else:
        output = BytesIO()
        workbook = Workbook()
        workbook.template = observed != "xlsm"
        marker = "Published workbook can be read by the XLSX extractor. " * 3
        workbook.active.append([marker])
        workbook.save(output)
        if observed != "xltx":
            synthetic = BytesIO()
            mime_stub = b"template" if observed == "xltm" else b"sheet"
            with ZipFile(output) as archive, ZipFile(synthetic, "w") as revised:
                for name in archive.namelist():
                    data = archive.read(name)
                    if name == "[Content_Types].xml":
                        data = data.replace(
                            b"application/vnd.openxmlformats-officedocument.spreadsheetml."
                            + mime_stub
                            + b".main+xml",
                            b"application/vnd.ms-excel." + mime_stub + b".macroEnabled.main+xml",
                        )
                    revised.writestr(name, data)
            output = synthetic
        raw = output.getvalue()

    class Crawler(_FixtureCrawler):
        def _download_file(self, url, staging_dir, **kwargs):
            file, _headers, response_url, digest, size = super()._download_file(
                url, staging_dir, **kwargs
            )
            return file, {"content-type": mime}, response_url, digest, size

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    url = f"https://documents.example/{file_name}"
    site = runtime.Site("format-fixture", "collect", (url,), ("documents.example",))
    state, site_state = {"articles": {}}, {}
    result = runtime._capture(
        site,
        state,
        Crawler(b"", [raw]),
        tmp_path,
        site_state,
        initial_frontier=[{"kind": "document", "url": url}],
    )
    fetch = state["report_capture_rounds"][site_state["material_round"]]["fetches"][url]
    assert bool(result["downloads"]) is admitted
    assert fetch["status"] == ("fetched" if admitted else "response_not_accepted")
    assert fetch["actual_type"] == observed
    assert fetch["original_format"]["declared_content_type"] == mime
    assert fetch["original_format"]["conflict_reason"] == conflict
    assert fetch["observed_sha256"] == hashlib.sha256(raw).hexdigest()
    assert fetch["response_url"] == url
    if not admitted:
        assert "non-document response" in fetch["rejection_error"]
        if observed == "html":
            assert fetch["rejection_reason"] == "returned_html"
        elif conflict == "declared_pdf_mismatch":
            assert fetch["rejection_reason"] == "declared_pdf_mismatch"
        else:
            assert "rejection_reason" not in fetch
    elif file_name.endswith(".xlsx"):
        [article] = result["downloads"]
        assert article["detected_kind"] == "xlsx"
        assert marker.strip() in runtime._extract_markdown(raw, mime, url, tmp_path)


def test_failed_container_inspection_keeps_pdf_rejected_and_supported_office_eligible(
    tmp_path, monkeypatch
):
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile
    from zlib import error as ZlibError

    from docx import Document

    from ai_actuarial import original_format

    compressed = BytesIO()
    with ZipFile(compressed, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", b"unsupported manifest")
    broken = bytearray(compressed.getvalue())
    broken[30 + len("[Content_Types].xml")] = 7  # Reserved DEFLATE block type.
    with ZipFile(BytesIO(broken)) as archive:
        with pytest.raises(ZlibError):
            archive.read("[Content_Types].xml")
    bad_url = "https://documents.example/report.pdf"
    assert (
        original_format.inspect_original(bytes(broken), "application/pdf", bad_url)["observed_type"]
        == "unknown"
    )
    with pytest.raises(runtime.RuntimeErrorSafe, match="unsupported document bytes"):
        runtime._extract_markdown(bytes(broken), "application/pdf", bad_url, tmp_path)

    source = BytesIO()
    document = Document()
    marker = (
        "Supported Office file can still proceed to extraction after an unavailable probe. " * 2
    )
    document.add_paragraph(marker)
    document.save(source)
    monkeypatch.setattr(original_format, "_MAX_ZIP_ENTRIES", 0)
    url = "https://documents.example/report.docx"
    assert (
        original_format.inspect_original(source.getvalue(), "", url)["observed_type"] == "unknown"
    )
    assert marker.strip() in runtime._extract_markdown(source.getvalue(), "", url, tmp_path)
    with pytest.raises(runtime.RuntimeErrorSafe, match="unsupported document bytes"):
        runtime._extract_markdown(source.getvalue(), "application/pdf", bad_url, tmp_path)


def test_format_evidence_does_not_replace_http_error_or_budget_pause(tmp_path, monkeypatch):
    class Crawler(_FixtureCrawler):
        def _download_file(self, url, *_args, **_kwargs):
            self.site_attempts += 1
            runtime.Crawler._raise_for_status(url, 404)

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    missing, paused = (f"https://documents.example/{path}.pdf" for path in ("missing", "paused"))
    site = runtime.Site("format-fixture", "collect", (missing,), ("documents.example",))
    state, site_state = {"articles": {}}, {}
    result = runtime._capture(
        site,
        state,
        Crawler(b"", []),
        tmp_path,
        site_state,
        request_limit=1,
        initial_frontier=[{"kind": "document", "url": url} for url in (missing, paused)],
    )
    fetches = state["report_capture_rounds"][site_state["material_round"]]["fetches"]
    assert result["budget_exhausted"] and site_state["cursor"] == 1
    assert set(fetches) == {missing}
    assert fetches[missing]["status"] == "retrieval_failed"
    assert "HTTP Error 404" in fetches[missing]["retrieval_error"]
    assert "original_format" not in fetches[missing]


@pytest.mark.parametrize("off_host", [False, True])
def test_pdf_conflict_reason_does_not_replace_source_or_pdf_header_gate(
    tmp_path, monkeypatch, off_host
):
    class Crawler(_FixtureCrawler):
        def _download_file(self, url, staging_dir, **kwargs):
            staging, headers, final, digest, size = super()._download_file(
                url, staging_dir, **kwargs
            )
            if off_host:
                final = "https://outside.example/report.pdf"
            return staging, headers, final, digest, size

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    raw = b"PK\x03\x04truncated container" if off_host else b"prefixed\n" + _generated_text_pdf()
    url = "https://documents.example/report.pdf"
    site = runtime.Site("format-fixture", "collect", (url,), ("documents.example",))
    state, site_state = {"articles": {}}, {}
    result = runtime._capture(
        site,
        state,
        Crawler(b"", [raw]),
        tmp_path,
        site_state,
        initial_frontier=[{"kind": "document", "url": url, "expected_pdf": True}],
    )
    fetch = state["report_capture_rounds"][site_state["material_round"]]["fetches"][url]
    assert not result["downloads"] and fetch["status"] == "response_not_accepted"
    assert fetch["actual_type"] == ("unknown" if off_host else "pdf")
    assert "rejection_reason" not in fetch
    assert ("redirect" if off_host else "non-PDF response") in fetch["rejection_error"]


def test_extensionless_generic_zip_keeps_unsupported_type() -> None:
    raw = b"PK\x03\x04generic ZIP payload"
    url = "https://documents.example/document/download?id=123"
    assert runtime._detect_kind(raw, "application/zip", url) == "zip"


def test_invalid_json_frontier_item_is_retried_after_restart(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    site = runtime.SITES["cia-research-publications"]
    rest_url = runtime._initial_frontier(site)[0]["url"]
    site_state = {
        "queue": [{"url": rest_url, "kind": "json_rest", "page": 1}],
        "cursor": 0,
        "visited": [],
    }
    state = {"articles": {}, "sites": {site.site_id: site_state}}

    class RetryJsonCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS
        responses = [b"{invalid JSON", b"[]"]
        requests: list[str] = []

        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            self.requests.append(url)
            return self.responses.pop(0), {"content-type": "application/json"}, url

    crawler = RetryJsonCrawler()
    first = runtime._capture(site, state, crawler, tmp_path / "data", site_state)
    assert first["errors"]
    assert site_state["visited"] == []
    assert site_state["retry_queue"][0]["attempts"] == 1

    retry = runtime._capture(site, state, crawler, tmp_path / "data", site_state)
    assert retry["errors"] == []
    assert crawler.requests == [runtime._canonical_url(rest_url)] * 2
    assert site_state.get("retry_queue", []) == []
    assert runtime._queue_identity(site_state["queue"][1]) in site_state["visited"]
    assert site_state["completed_frontier"] is True


def test_model_evidence_must_be_an_exact_short_contiguous_markdown_quote() -> None:
    category_evidence_schema = runtime._model_schema()["properties"]["categories"]["items"][
        "properties"
    ]["evidence"]
    assert category_evidence_schema["minItems"] == 1
    assert category_evidence_schema["items"]["pattern"] == runtime.EVIDENCE_SPAN_ID_PATTERN

    markdown = "AI evidence.\nPublication date: September 2026."
    model_result = {
        "categories": [{"key": "AI", "evidence": ["AI evidence.", "AI  evidence."]}],
        "date_facts": {
            "publication_date": {"evidence": "Publication date:  September 2026."},
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_unresolved": [{"field": "revision_date", "evidence": "September 2026."}],
    }

    assert runtime._model_evidence_errors(markdown, model_result) == [
        "categories[0].evidence[1]",
        "date_facts.publication_date.evidence",
    ]
    long_quote_result = {
        **model_result,
        "categories": [{"key": "AI", "evidence": ["x" * (runtime.MAX_EVIDENCE_QUOTE_CHARS + 1)]}],
    }
    assert runtime._model_evidence_errors(markdown, long_quote_result) == [
        "categories[0].evidence[0]",
        "date_facts.publication_date.evidence",
    ]
    empty_category_evidence = {
        **model_result,
        "categories": [{"key": "AI", "evidence": []}],
    }
    assert "categories[0].evidence" in runtime._model_evidence_errors(
        markdown, empty_category_evidence
    )


def test_evidence_span_ids_map_to_exact_category_and_date_source_text() -> None:
    markdown = (
        "Pricing analysis uses AI risk models.\n"
        "Publication date: September 2026.\n"
        "The revision date remains unresolved.\n"
    ) * 12
    spans = runtime._build_evidence_span_catalog(markdown)
    assert spans == runtime._build_evidence_span_catalog(markdown)
    assert spans[0]["start"] == 0
    assert spans[-1]["end"] == len(markdown)
    assert all(0 < len(row["text"]) <= runtime.MAX_EVIDENCE_SPAN_CHARS for row in spans)
    assert all(row["text"] == markdown[row["start"] : row["end"]] for row in spans)
    assert all(current["start"] <= previous["end"] for previous, current in zip(spans, spans[1:]))
    assert len({row["id"] for row in spans}) == len(spans)

    def id_for(quote: str) -> str:
        return next(row["id"] for row in spans if quote in row["text"])

    def text_for(span_id: str) -> str:
        return next(row["text"] for row in spans if row["id"] == span_id)

    pricing_id = id_for("Pricing analysis uses AI risk models.")
    ai_id = id_for("AI risk models.")
    publication_id = id_for("Publication date: September 2026.")
    unresolved_id = id_for("revision date remains unresolved.")
    raw_result = {
        "categories": [
            {"key": "Pricing", "evidence": [pricing_id]},
            {"key": "AI", "evidence": [ai_id]},
        ],
        "date_facts": {
            "publication_date": {
                "value": "2026-09",
                "precision": "month",
                "semantic": "publication",
                "evidence": publication_id,
                "location": "cover",
            },
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_unresolved": [{"field": "revision_date", "evidence": unresolved_id}],
    }
    resolved, errors = runtime._resolve_model_evidence_span_ids(raw_result, spans)
    assert errors == []
    assert resolved["categories"][0]["evidence"] == [text_for(pricing_id)]
    assert resolved["categories"][1]["evidence"] == [text_for(ai_id)]
    assert resolved["date_facts"]["publication_date"]["evidence"] == text_for(publication_id)
    assert resolved["date_review_unresolved"][0]["evidence"] == text_for(unresolved_id)
    assert "Pricing analysis uses AI risk models." in resolved["categories"][0]["evidence"][0]
    assert "AI risk models." in resolved["categories"][1]["evidence"][0]
    assert (
        "Publication date: September 2026."
        in resolved["date_facts"]["publication_date"]["evidence"]
    )
    assert "revision date remains unresolved." in resolved["date_review_unresolved"][0]["evidence"]
    assert runtime._model_evidence_errors(markdown, resolved) == []

    nul_markdown = "Exact AI evidence.\x00Publication date: September 2026."
    nul_spans = runtime._build_evidence_span_catalog(nul_markdown)
    nul_offset = nul_markdown.index("\x00")
    assert all("\x00" not in row["text"] for row in nul_spans)
    assert all(row["text"] == nul_markdown[row["start"] : row["end"]] for row in nul_spans)
    assert not any(row["start"] < nul_offset < row["end"] for row in nul_spans)
    nul_ids = {row["text"]: row["id"] for row in nul_spans}
    nul_result = {
        **raw_result,
        "categories": [{"key": "AI", "evidence": [nul_ids["Exact AI evidence."]]}],
        "date_facts": {
            **raw_result["date_facts"],
            "publication_date": {
                **raw_result["date_facts"]["publication_date"],
                "evidence": nul_ids["Publication date: September 2026."],
            },
        },
        "date_review_unresolved": [],
    }
    nul_resolved, nul_errors = runtime._resolve_model_evidence_span_ids(nul_result, nul_spans)
    assert nul_errors == []
    assert runtime._model_evidence_errors(nul_markdown, nul_resolved) == []
    assert "\x00" not in nul_resolved["categories"][0]["evidence"][0]
    assert "\x00" not in nul_resolved["date_facts"]["publication_date"]["evidence"]

    unknown_id = "span-" + "f" * 16
    if unknown_id in {row["id"] for row in spans}:
        unknown_id = "span-" + "0" * 16
    unknown_result = {
        **raw_result,
        "date_facts": {
            **raw_result["date_facts"],
            "publication_date": {
                **raw_result["date_facts"]["publication_date"],
                "evidence": unknown_id,
            },
        },
    }
    unresolved, unknown_paths = runtime._resolve_model_evidence_span_ids(unknown_result, spans)
    assert "date_facts.publication_date.evidence" in unknown_paths
    assert "date_facts.publication_date.evidence" in runtime._model_evidence_errors(
        markdown, unresolved
    )

    empty_result = {
        **raw_result,
        "categories": [raw_result["categories"][0], {"key": "AI", "evidence": []}],
    }
    _, empty_paths = runtime._resolve_model_evidence_span_ids(empty_result, spans)
    assert "categories[1].evidence" in empty_paths


def test_raw_only_extraction_gap_retries_same_hub_version_without_fake_ai_or_ready(
    tmp_path: Path, monkeypatch
) -> None:
    schema = "test_r7_raw_" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    hub_url = __import__("os").environ["POSTGRES_TEST_URL"]
    runtime.apply_content_hub_schema(hub_url, schema=schema)

    def use_schema(function):
        def wrapped(*args, **kwargs):
            kwargs["schema"] = schema
            return function(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(
        runtime, "content_hub_read_version", use_schema(content_hub.content_hub_read_version)
    )
    monkeypatch.setattr(
        runtime, "content_hub_url_exclusion", use_schema(content_hub.content_hub_url_exclusion)
    )
    monkeypatch.setattr(runtime, "ingest_live_article", use_schema(content_hub.ingest_live_article))
    monkeypatch.setattr(
        runtime, "save_live_enrichment", use_schema(content_hub.save_live_enrichment)
    )

    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    raw = bytes.fromhex("d0cf11e0a1b11ae1") + b"legacy Office source bytes"
    raw_sha = hashlib.sha256(raw).hexdigest()
    article_path = tmp_path / "legacy-source.doc"
    article_path.write_bytes(raw)
    url = "https://actuaries.org/app/uploads/2026/10/legacy-source.doc"
    article = {
        "site_id": "iaa",
        "discovery_sites": ["iaa"],
        "url": url,
        "source_page_url": "https://actuaries.org/publications/papers/",
        "title": "Legacy actuarial source",
        "raw_sha256": raw_sha,
        "artifact_path": str(article_path),
        "content_type": "application/msword",
        "detected_kind": "office_ole",
        "stage": "downloaded",
    }
    state = {
        "articles": {runtime._file_key(url, raw_sha): article},
        "target_acks": {},
    }

    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"
    previous_stages = {
        stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES
    }
    previous_stages.update(
        {
            "china_ack": runtime._ack_stage(
                {
                    "acknowledged": 1,
                    "pending": 0,
                    "failed": 0,
                    "ready_status": "failed",
                    "ready_error": "prior native Ready failure task=known-task",
                    "ready_evidence": ["prior log=/logs/known-task.log"],
                }
            ),
            "overseas_ack": runtime._ack_stage(
                {
                    "acknowledged": 1,
                    "pending": 0,
                    "failed": 0,
                    "ready_status": "succeeded",
                }
            ),
        }
    )
    runtime._write_receipt(
        receipt_root,
        "2026-10-25",
        "iaa",
        previous_stages,
        [],
        reason=None,
    )
    monkeypatch.setattr(
        runtime,
        "_stream_target",
        lambda *_args, **_kwargs: pytest.fail("raw-only article must not call a target"),
    )

    first = runtime._process_articles(
        "iaa",
        state,
        {"data_root": str(tmp_path / "hubdata"), "state_root": str(tmp_path)},
        hub_url,
        preview=False,
        article_limit=1,
    )
    assert first["new_versions"] == 1
    assert first["ai_candidates"] == 0
    assert "extraction gap (office_ole)" in first["article_errors"][0]
    assert article["hub_version"]["status"] == "new"
    assert all(
        first["target"][target]["ready_status"] == "unknown" for target in ("china", "overseas")
    )
    assert all(first["target"][target]["acknowledged"] == 0 for target in ("china", "overseas"))
    raw_only = content_hub.content_hub_read_version(url, raw_sha, hub_url, schema=schema)
    assert raw_only["content_version_id"] == article["hub_version"]["content_version_id"]
    assert raw_only["markdown"] is None
    assert raw_only["markdown_extraction_status"] == "extraction_gap"
    assert raw_only["annotation"] is None

    def save_site_receipt(summary, date_text):
        stages = {
            stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES
        }
        article_error = "; ".join(summary["article_errors"])
        stages.update(
            {
                "downloaded": runtime._receipt_stage("succeeded", count=1),
                "new_versions": runtime._receipt_stage(
                    "partial", count=summary["new_versions"], error=article_error
                ),
                "enriched": runtime._receipt_stage("partial", count=0, error=article_error),
                "ai_candidates": runtime._receipt_stage("partial", count=0, error=article_error),
                "china_ack": runtime._ack_stage(summary["target"]["china"]),
                "overseas_ack": runtime._ack_stage(summary["target"]["overseas"]),
            }
        )
        return runtime._write_receipt(receipt_root, date_text, "iaa", stages, [], article_error)

    first_receipt = save_site_receipt(first, "2026-10-26")
    assert first_receipt["run_status"] == "partial"
    assert first_receipt["stages"]["china_ack"]["ready_status"] == "unknown"

    retry = runtime._process_articles(
        "iaa",
        state,
        {"data_root": str(tmp_path / "hubdata"), "state_root": str(tmp_path)},
        hub_url,
        preview=False,
        article_limit=1,
    )
    assert retry["new_versions"] == 0
    assert retry["ai_candidates"] == 0
    assert "extraction gap (office_ole)" in retry["article_errors"][0]
    assert (
        content_hub.content_hub_read_version(url, raw_sha, hub_url, schema=schema)[
            "content_version_id"
        ]
        == raw_only["content_version_id"]
    )
    status = content_hub.content_hub_status(hub_url, schema=schema)
    assert status["content_version_count"] == 1
    assert status["source_count"] == 1
    second_receipt = save_site_receipt(retry, "2026-10-26")
    assert second_receipt["attempt_count"] == 2

    report_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "report",
            "--date",
            "2026-10-26",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert report_process.returncode == 0, report_process.stderr
    report = json.loads(report_process.stdout)
    prior_ready_case = next(
        case
        for case in report["failure_cases"]
        if case["site_id"] == "iaa" and case["stage"] == "china_ready"
    )
    assert "known-task" in prior_ready_case["error"]
    plan_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "plan",
            "--date",
            "2026-10-27",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert plan_process.returncode == 0, plan_process.stderr
    assert "iaa" in json.loads(plan_process.stdout)["extra_retry_sites"]

    markdown = (
        "The same original actuarial source is now available\x00 to a supported converter. "
        "Its evidence remains bound to the original PDF or Office bytes."
    )
    monkeypatch.setattr(runtime, "_extract_markdown", lambda *_args: markdown)
    evidence_spans = runtime._build_evidence_span_catalog(markdown)
    span_id = evidence_spans[0]["id"]
    package = {
        "title": "AI actuarial source",
        "summary": "An AI research document for actuarial practice.",
        "category": "AI",
        "keywords": ["AI", "actuarial"],
    }
    model_result = {
        "primary_category": "AI",
        "bilingual_metadata": {"zh": package, "en": package},
        "categories": [{"key": "AI", "evidence": [span_id]}],
        "date_facts": {
            "publication_date": None,
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
    }
    monkeypatch.setattr(runtime, "_run_model", lambda *_args, **_kwargs: model_result)
    completed_counts: list[tuple[bool, int]] = []
    completed, new_version, enriched = runtime._prepare_hub_article(
        article,
        state,
        {"data_root": str(tmp_path / "hubdata"), "state_root": str(tmp_path)},
        hub_url,
        preview=False,
        on_hub_version=lambda is_new, row: completed_counts.append(
            (is_new, int(row["content_version_id"]))
        ),
    )
    assert completed["content_version_id"] == raw_only["content_version_id"]
    assert new_version is False
    assert enriched is True
    assert completed["ai_candidate"] is True
    assert completed_counts == [(False, raw_only["content_version_id"])]
    final_readback = content_hub.content_hub_read_version(url, raw_sha, hub_url, schema=schema)
    assert final_readback["content_version_id"] == raw_only["content_version_id"]
    assert final_readback["markdown_text_variant_id"] is not None
    assert final_readback["markdown"] == markdown
    assert final_readback["markdown_sha256"] == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    assert final_readback["markdown_extraction_status"] == "available"
    assert final_readback["annotation"] is not None
    assert all(
        "\x00" not in quote
        for category in final_readback["annotation"].get("categories", [])
        for quote in category.get("evidence", [])
    )
    final_status = content_hub.content_hub_status(hub_url, schema=schema)
    assert final_status["content_version_count"] == 1
    assert final_status["source_count"] == 2


@pytest.mark.parametrize(
    "initial_error",
    ["unknown-span-id", "empty-evidence", "ordering", "bilingual", "ordering-and-evidence"],
)
@pytest.mark.parametrize("correction_is_valid", [True, False])
def test_invalid_model_result_gets_one_specific_correction_before_hub_write(
    correction_is_valid: bool,
    initial_error: str,
    tmp_path: Path,
    monkeypatch,
) -> None:
    markdown = "This is exact AI evidence."
    evidence_spans = runtime._build_evidence_span_catalog(markdown)
    valid_span_id = evidence_spans[0]["id"]
    unknown_span_id = "span-" + "f" * 16
    if unknown_span_id == valid_span_id:
        unknown_span_id = "span-" + "0" * 16
    empty_evidence = initial_error == "empty-evidence"
    wrong_evidence = initial_error in {"unknown-span-id", "empty-evidence", "ordering-and-evidence"}
    wrong_ordering = initial_error in {"ordering", "ordering-and-evidence"}
    wrong_bilingual = initial_error == "bilingual"
    initial_evidence = (
        [] if empty_evidence else [unknown_span_id if wrong_evidence else valid_span_id]
    )
    raw_sha = "a" * 64
    markdown_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    initial = {
        "content_version_id": 41,
        "markdown_text_variant_id": 52,
        "markdown_sha256": markdown_sha,
        "markdown": markdown,
        "annotation": {},
        "bilingual_metadata": {},
    }
    categories = [{"key": "AI", "evidence": ["This is exact AI evidence."]}]
    model_categories = [{"key": "AI", "evidence": [valid_span_id]}]
    bilingual = {
        language: {
            "title": "AI paper",
            "summary": "AI research summary",
            "category": "AI",
            "keywords": ["AI"],
        }
        for language in ("zh", "en")
    }
    enriched = {
        **initial,
        "annotation": {
            "categories": categories,
            "date_facts": {},
            "date_review_unresolved": [],
        },
        "bilingual_metadata": bilingual,
    }
    reads = iter([initial, enriched])
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: next(reads))
    monkeypatch.setattr(runtime, "_load_category_keys", lambda: ["AI", "Other"])
    corrected = {
        "primary_category": "AI",
        "bilingual_metadata": bilingual,
        "categories": model_categories,
        "date_facts": {
            "publication_date": None,
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
    }
    bad = {
        **corrected,
        "primary_category": "Other" if wrong_ordering else "AI",
        "bilingual_metadata": {
            lang: {
                **bilingual[lang],
                "category": (
                    "Other" if wrong_ordering or (wrong_bilingual and lang == "en") else "AI"
                ),
            }
            for lang in ("zh", "en")
        },
        "categories": [{"key": "AI", "evidence": initial_evidence}],
    }
    responses = [bad, corrected if correction_is_valid else bad]
    model_calls: list[dict[str, Any]] = []

    def run_model(*_args, **kwargs):
        model_calls.append(kwargs)
        return responses.pop(0)

    saved_categories: list[list[dict[str, Any]]] = []

    def save_enrichment(**kwargs):
        saved_categories.append(kwargs["categories"])
        return {"success": True}

    monkeypatch.setattr(runtime, "_run_model", run_model)
    monkeypatch.setattr(runtime, "save_live_enrichment", save_enrichment)
    article = {
        "url": "https://example.test/ai-paper.pdf",
        "raw_sha256": raw_sha,
        "title": "AI paper",
    }

    if correction_is_valid:
        result, new_version, newly_enriched = runtime._prepare_hub_article(
            article,
            {},
            {"data_root": str(tmp_path), "state_root": str(tmp_path)},
            "unused-hub",
            False,
        )
        assert result["categories"] == categories
        assert new_version is False
        assert newly_enriched is True
        assert saved_categories == [categories]
    else:
        failure = "model evidence" if wrong_evidence else "model category check"
        with pytest.raises(
            runtime.RuntimeErrorSafe, match=f"{failure}.*after one correction attempt"
        ):
            runtime._prepare_hub_article(
                article,
                {},
                {"data_root": str(tmp_path), "state_root": str(tmp_path)},
                "unused-hub",
                False,
            )
        assert saved_categories == []

    assert len(model_calls) == 2
    assert "evidence_feedback" not in model_calls[0]
    if wrong_evidence:
        assert model_calls[1]["evidence_feedback"] == [
            "categories[0].evidence" if empty_evidence else "categories[0].evidence[0]"
        ]
    else:
        assert model_calls[1]["evidence_feedback"] is None
    feedback = model_calls[1]["category_feedback"]
    if wrong_ordering or wrong_bilingual:
        assert "categories[0].key" in feedback
    else:
        assert feedback is None


@pytest.mark.parametrize("site_id", ["caa", "australia"])
def test_source_bootstrap_errors_are_recorded_in_v2_site_receipts(
    site_id: str, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")

    class BootstrapFailureCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS
        caa_cookie = None
        algolia_key = None

        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0

        def _request(self, _url: str, **_kwargs):
            self.site_attempts += 1
            raise OSError("source bootstrap unavailable")

        def _request_post(self, *_args, **_kwargs):
            self.site_attempts += 1
            raise OSError("source endpoint unavailable")

    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: BootstrapFailureCrawler())
    monkeypatch.setattr(
        runtime,
        "_process_articles",
        lambda *_args, **_kwargs: {
            "candidate_count": 0,
            "new_versions": 0,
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
        },
    )
    state = {"sites": {}, "articles": {}, "target_acks": {}}
    if site_id == "australia":
        state["sites"][site_id] = {
            "queue": [
                {
                    "url": f"https://{runtime.ALGOLIA_HOST}/1/indexes/public/query",
                    "kind": "algolia",
                    "page": 0,
                    "content_type": runtime.AUSTRALIA_RESEARCH_TYPES[0],
                    "script_url": "https://www.actuaries.asn.au/assets/search.js",
                }
            ],
            "cursor": 0,
            "visited": [],
        }
    config = {
        "state_root": str(tmp_path),
        "receipts_root": str(tmp_path / "receipts"),
        "data_root": str(tmp_path / "data"),
    }

    result = runtime._run_site(site_id, "2026-10-25", config, state, "unused-hub")

    receipt_path = tmp_path / "receipts" / "2026-10-25" / f"{site_id}.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == 2
    assert receipt["run_status"] in {"partial", "failed"}
    assert result["stages"]["downloaded"]["status"] in {"partial", "failed"}
    assert "bootstrap" in result["stages"]["downloaded"]["error"].lower()


@pytest.mark.parametrize("site_id", ["iaba", "eaa"])
def test_monitor_only_writes_a_reportable_receipt_after_retry(
    tmp_path: Path, monkeypatch, site_id: str
) -> None:
    class MonitorCrawler:
        site_attempts = 0

        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            if not available:
                raise TimeoutError("source timed out")
            return b"<html>Source</html>", {"content-type": "text/html"}, url

    available = False
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: MonitorCrawler())
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path / "data")}
    day = date(2026, 11, 17)
    failed = runtime._run_site(site_id, day.isoformat(), config, {}, "unused-hub")
    assert failed["run_status"] == "failed"
    assert failed["stages"]["monitor"]["error"] == "TimeoutError: source timed out"
    assert failed["telemetry"]["source"]["page_ids"] == []

    available = True
    succeeded = runtime._run_site(site_id, day.isoformat(), config, {}, "unused-hub")
    assert succeeded["run_status"] == "succeeded"
    assert succeeded["attempt_count"] == 2
    assert succeeded["stages"]["monitor"]["status"] == "succeeded"
    assert succeeded["telemetry"]["source"]["request_count"] == 2
    assert len(succeeded["telemetry"]["source"]["page_ids"]) == 1

    flow = runtime._load_flow_module()
    report = flow.make_report(day, flow.read_receipts(tmp_path / "receipts"))
    assert report["monitoring_only"]["actual_receipt_sites"] == [site_id]
    assert report["coverage"]["actual_collection_receipt_sites"] == []


@pytest.mark.parametrize(
    ("site_id", "requested_url", "final_url", "raw", "expected_url", "interrupt_at"),
    [
        *[
            (
                "iaa",
                "https://actuaries.org/app/uploads/2026/10/Requested_AI_Paper_Final_Approved.pdf",
                "https://actuaries.org/app/uploads/2026/10/Canonical_AI_Paper.pdf",
                b"%PDF-1.7\nverified same-host redirect payload",
                "https://actuaries.org/app/uploads/2026/10/Canonical_AI_Paper.pdf",
                checkpoint,
            )
            for checkpoint in (None, "capture", "frontier", "retry", "retry-frontier")
        ],
        (
            "conac-mexico",
            "https://www.conacmexico.org.mx/s/RT-de-Fianzas.pdf",
            "https://static1.squarespace.com/static/694987771d60827a9dbf41de/t/"
            "69b2c07f9d515c1d9c5ff6e0/1773322401221/RT+de+Fianzas.pdf",
            b"%PDF-1.7\nverified official CONAC mirror payload",
            "https://www.conacmexico.org.mx/s/RT-de-Fianzas.pdf",
            None,
        ),
        (
            "conac-mexico",
            "https://www.conacmexico.org.mx/s/RT-de-Fianzas.pdf",
            "https://static1.squarespace.com/static/594987771d60827a9dbf41de/t/"
            "69b2c07f9d515c1d9c5ff6e0/1773322401221/RT+de+Fianzas.pdf",
            b"%PDF-1.7\nother Squarespace account",
            None,
            None,
        ),
        (
            "conac-mexico",
            "https://www.conacmexico.org.mx/s/RT-de-Fianzas.pdf",
            "https://static1.squarespace.com/static/694987771d60827a9dbf41de/t/"
            "69b2c07f9d515c1d9c5ff6e0/1773322401221/RT+de+Fianzas.pdf",
            b"<html>Attachment unavailable</html>",
            None,
            None,
        ),
    ],
    ids=[
        "same-host",
        "restart-after-redirect",
        "restart-after-frontier",
        "restart-after-retry",
        "restart-after-retry-frontier",
        "conac-pdf-mirror",
        "other-tenant",
        "non-pdf",
    ],
)
def test_exact_url_processes_only_approved_document_redirects(
    tmp_path: Path,
    monkeypatch,
    site_id: str,
    requested_url: str,
    final_url: str,
    raw: bytes,
    expected_url: str | None,
    interrupt_at: str | None,
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    fail_source_once = interrupt_at in {"retry", "retry-frontier"}

    class RedirectCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS

        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0

        def _download_file(self, _url: str, staging_dir: Path, **_kwargs):
            nonlocal fail_source_once
            self.site_attempts += 1
            if fail_source_once:
                fail_source_once = False
                raise RuntimeError("HTTP 503")
            staging_dir.mkdir(parents=True, exist_ok=True)
            staging_path = staging_dir / "redirected.pdf"
            staging_path.write_bytes(raw)
            return (
                staging_path,
                {"content-type": "application/pdf"},
                final_url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

    processed_urls: list[str | None] = []
    processed_identities: list[str | None] = []
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: RedirectCrawler())

    def process_articles(*_args, **kwargs):
        processed_urls.append(kwargs["include_url"])
        processed_identities.append(kwargs["include_identity"])
        return {
            "candidate_count": 1,
            "new_versions": 1,
            "duplicates": 0,
            "enriched": 1,
            "ai_candidates": 1,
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

    monkeypatch.setattr(runtime, "_process_articles", process_articles)
    config = {
        "state_root": str(tmp_path),
        "receipts_root": str(tmp_path / "receipts"),
        "data_root": str(tmp_path / "data"),
    }
    state = runtime._load_state(state_path)
    if fail_source_once:
        runtime._run_site(
            site_id, "2026-10-25", config, state, "unused-hub", exact_url=requested_url
        )
        state = runtime._load_state(state_path)
        processed_urls.clear()
        processed_identities.clear()
    if interrupt_at:
        save_checkpoint = runtime._atomic_json

        def interrupt(path, state):
            save_checkpoint(path, state)
            [replay] = state["sites"][site_id]["exact_replays"].values()
            if state["articles"] and (
                interrupt_at in {"capture", "retry"} or replay.get("completed_frontier")
            ):
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(runtime, "_atomic_json", interrupt)
            runtime._run_site(
                site_id, "2026-10-25", config, state, "unused-hub", exact_url=requested_url
            )
        state = runtime._load_state(state_path)
        assert next(iter(state["articles"].values()))["processing_due"] is True

    result = runtime._run_site(
        site_id,
        "2026-10-25",
        config,
        state,
        "unused-hub",
        exact_url=requested_url,
    )

    assert processed_urls == [expected_url or requested_url]
    assert processed_identities == [
        runtime._file_key(expected_url, hashlib.sha256(raw).hexdigest()) if expected_url else None
    ]
    assert [item["url"] for item in state["articles"].values()] == (
        [expected_url] if expected_url else []
    )
    assert result["stages"]["downloaded"]["count"] == int(
        expected_url is not None and interrupt_at is None
    )
    if interrupt_at:
        assert result["stages"]["downloaded"]["status"] == "succeeded"
        assert (
            "Resumed a verified exact download without another HTTP request." in result["evidence"]
        )
    if site_id == "conac-mexico":
        assert not runtime._allowed_host(final_url, runtime.SITES[site_id])


@pytest.mark.parametrize(
    ("site_id", "exact_url", "source_page_url"),
    [
        (
            "cia-ica",
            "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?p=840374&fid=840377",
            "https://www.cia-ica.ca/publications/",
        ),
        (
            "cia-ica",
            "https://www.cia-ica.ca/news/actuaries-ai-lessons-legal-troubles/",
            "https://www.cia-ica.ca/news/",
        ),
        (
            "cia-research-publications",
            "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?p=840374&fid=840377",
            "https://www.cia-ica.ca/publications/",
        ),
        (
            "cca",
            "https://www.ccactuaries.org/docs/default-source/papers/evaluating-the-cost-effectiveness-of-ai-driven-health-care-solutions_october-2025.pdf",
            "https://www.ccactuaries.org/professional-resources/papers",
        ),
        (
            "france",
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=20148&fg=1",
            "https://www.institutdesactuaires.com/article/conferences-1105",
        ),
        (
            "ifoa-uk",
            "https://actuaries.org.uk/system/files/field/document/"
            "IFO_3821_THE_GUIDE_2019_PRINT%20spreads%20web.pdf",
            "https://actuaries.org.uk/qualify/become-an-actuary/actuarial-apprenticeships/",
        ),
    ],
)
def test_exact_url_capture_does_not_repair_normal_site_frontier(
    tmp_path: Path,
    monkeypatch,
    site_id: str,
    exact_url: str,
    source_page_url: str,
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    raw = b"%PDF-1.7\nexact source payload"

    class ExactCrawler:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.site_attempts = 0
            self.site_budget = runtime.MAX_SITE_REQUESTS

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _download_file(self, url: str, staging_dir: Path, **_kwargs):
            self.calls.append(url)
            self.site_attempts += 1
            staging_dir.mkdir(parents=True, exist_ok=True)
            staging_path = staging_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.pdf"
            staging_path.write_bytes(raw)
            return (
                staging_path,
                {"content-type": "application/pdf"},
                url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

        def _request(self, url: str, **_kwargs):
            self.calls.append(url)
            self.site_attempts += 1
            body = (
                "<html><body><h1>Actuaries, AI, Lessons &amp; Legal Troubles</h1><p>"
                + "Verified actuarial research listing. " * 8
                + "</p></body></html>"
            ).encode()
            return body, {"content-type": "text/html"}, url

    crawler = ExactCrawler()
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: crawler)
    processed_urls: list[str | None] = []

    def process_articles(_site_id, state, *_args, **kwargs):
        processed_urls.append(kwargs["include_url"])
        [article] = [
            row for row in state["articles"].values() if row["url"] == kwargs["include_url"]
        ]
        article["stage"] = "complete"
        article.pop("processing_due", None)
        return {
            "candidate_count": 1,
            "new_versions": 1,
            "duplicates": 0,
            "enriched": 1,
            "ai_candidates": 1,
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

    monkeypatch.setattr(runtime, "_process_articles", process_articles)
    site = runtime.SITES[site_id]
    normal_queue = [{"url": site.seeds[0], "kind": "page"}]
    state = {
        "sites": {
            site_id: {
                "queue": normal_queue.copy(),
                "cursor": 1,
                "visited": [runtime._queue_identity(normal_queue[0])],
                "retry_queue": [],
            }
        },
        "articles": {},
        "target_acks": {},
    }
    config = {
        "state_root": str(tmp_path),
        "receipts_root": str(tmp_path / "receipts"),
        "data_root": str(tmp_path / "data"),
    }
    canonical_exact_url = runtime._canonical_url(exact_url)
    if site_id == "ifoa-uk":
        assert canonical_exact_url == exact_url.replace("https://", "https://www.", 1)

    for attempt in range(2):
        result = runtime._run_site(
            site_id,
            "2026-10-27",
            config,
            state,
            "unused-hub",
            exact_url=exact_url,
            source_page_url=source_page_url,
        )
        assert result["stages"]["downloaded"]["count"] == attempt + 1

    assert crawler.calls == [canonical_exact_url, canonical_exact_url]
    assert processed_urls == [canonical_exact_url, canonical_exact_url]
    assert state["sites"][site_id]["queue"] == normal_queue
    assert state["sites"][site_id]["cursor"] == 1
    replay_state = next(iter(state["sites"][site_id]["exact_replays"].values()))
    assert [row["url"] for row in replay_state["queue"]] == [canonical_exact_url]
    if "/news/" in exact_url:
        article = next(iter(state["articles"].values()))
        assert article["detected_kind"] == "html"
        assert article["title"] == "Actuaries, AI, Lessons & Legal Troubles"


def test_frontier_budget_and_restart_advance_without_replaying_first_page(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    state_path = tmp_path / "runtime-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    links = "".join(
        f'<a href="/research/document-{number}.pdf">Research report {number}</a>'
        for number in range(32)
    )
    listing = f"<html><body>{links}</body></html>".encode()
    documents = [f"%PDF-1.7\nDocument {number}".encode() for number in range(32)]
    site = runtime.Site(
        "fixture", "collect", ("https://example.test/research",), ("example.test",), 0.5, 1
    )
    site_state: dict = {
        "queue": [{"url": site.seeds[0], "kind": "page", "depth": 0, "referrer": site.seeds[0]}],
        "cursor": 0,
        "visited": [],
    }
    state = {"articles": {}, "sites": {"fixture": site_state}}
    first = _FixtureCrawler(listing, documents)
    result1 = runtime._capture(site, state, first, tmp_path / "data", site_state)
    assert result1["request_count"] == 30
    assert result1["frontier_remaining"] == 3
    assert len(result1["downloads"]) == 29
    assert site_state["cursor"] == 30
    assert len(json.loads(state_path.read_text())["articles"]) == 29

    second = _FixtureCrawler(b"", documents[29:])
    result2 = runtime._capture(site, state, second, tmp_path / "data", site_state)
    assert result2["request_count"] == 3
    assert result2["frontier_remaining"] == 0
    assert len(result2["downloads"]) == 3
    assert first.requests == [site.seeds[0]]
    assert second.requests == []
    assert site_state["completed_frontier"] is True

    next_cycle = _FixtureCrawler(listing, documents)
    result3 = runtime._capture(site, state, next_cycle, tmp_path / "data", site_state)
    assert result3["request_count"] == runtime.MAX_SITE_REQUESTS
    assert next_cycle.requests == [site.seeds[0]]
    assert site_state["cycle"] == 1


def test_receipt_counts_merge_across_restart_and_target_retries_are_independent(
    tmp_path: Path, monkeypatch
) -> None:
    receipt_root = tmp_path / "receipts"
    count_stages = ("downloaded", "new_versions", "duplicates", "enriched", "ai_candidates")

    def stages(count: int, acknowledged: int = 1) -> dict:
        result = {
            name: runtime._receipt_stage("succeeded", count=count if name == "downloaded" else 0)
            for name in count_stages
        }
        result["china_ack"] = runtime._ack_stage(
            {"acknowledged": acknowledged, "pending": 0, "failed": 0, "ready_status": "succeeded"}
        )
        result["overseas_ack"] = runtime._ack_stage(
            {"acknowledged": acknowledged, "pending": 0, "failed": 0, "ready_status": "succeeded"}
        )
        return result

    first = runtime._write_receipt(receipt_root, "2026-10-25", "cas", stages(2), [], None)
    second = runtime._write_receipt(receipt_root, "2026-10-25", "cas", stages(3), [], None)
    assert first["attempt_count"] == 1
    assert second["attempt_count"] == 2
    assert second["stages"]["downloaded"]["count"] == 5
    assert second["stages"]["china_ack"]["acknowledged"] == 2

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_atomic_json", lambda *_args, **_kwargs: None)
    raw = b"same original bytes"
    markdown = "AI research source-bound Markdown"
    item = {
        "url": "https://example.test/ai.pdf",
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "content_version_id": 17,
        "markdown_text_variant_id": 27,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "markdown": markdown,
        "bilingual_metadata": {
            "zh": {"title": "AI", "summary": "summary", "category": "AI", "keywords": ["AI"]},
            "en": {"title": "AI", "summary": "summary", "category": "AI", "keywords": ["AI"]},
        },
        "categories": [{"key": "AI", "evidence": ["AI research"]}],
        "date_facts": {},
        "ai_candidate": True,
    }
    item.update({"annotation": {"categories": item["categories"]}, "source_primary_category": "AI"})
    article_key = runtime._file_key(item["url"], item["raw_sha256"])
    state = {
        "articles": {article_key: {**item, "stage": "downloaded", "discovery_sites": ["fixture"]}},
        "target_acks": {},
    }
    monkeypatch.setattr(
        runtime, "_prepare_hub_article", lambda *_args, **_kwargs: (item, True, True)
    )
    calls: list[str] = []

    def target_write(_config, target, items, ready_pending, **_kwargs):
        calls.append(target)
        if target == "overseas" and calls.count("overseas") == 1:
            raise RuntimeError("temporary overseas outage")
        ack = {
            "content_version_id": items[0]["content_version_id"],
            "raw_sha256": items[0]["raw_sha256"],
            "metadata_fingerprint": runtime._target_metadata_fingerprint(items[0]),
            "status": "written",
        }
        return {"acknowledgements": [ack], "failures": [], "ready_status": "succeeded"}

    monkeypatch.setattr(runtime, "_stream_target", target_write)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}
    first_run = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert first_run["target"]["china"]["acknowledged"] == 1
    assert first_run["target"]["overseas"]["ready_status"] == "failed"
    assert state["target_acks"]["china:17:" + item["raw_sha256"]]["status"] == "acknowledged"

    second_run = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert second_run["target"]["china"]["acknowledged"] == 1
    assert second_run["target"]["overseas"]["acknowledged"] == 1
    china_key = "china:17:" + item["raw_sha256"]
    assert first_run["target"]["china"]["acknowledged_ids"] == [china_key]
    assert first_run["target"]["china"]["ready_ids"] == [china_key]
    assert second_run["target"]["china"]["acknowledged_ids"] == [china_key]
    assert second_run["target"]["china"]["ready_ids"] == [china_key]

    # An old acknowledged row without explicit Ready state keeps its exact
    # acknowledgement identity, but cannot be reported as confirmed searchable.
    state["target_acks"][china_key].pop("ready_pending")
    state["articles"][article_key]["stage"] = "downloaded"
    third_run = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert third_run["target"]["china"]["acknowledged_ids"] == [china_key]
    assert third_run["target"]["china"]["ready_ids"] == []
    assert third_run["target"]["china"]["ready_status"] == "unknown"
    assert calls == ["china", "overseas", "overseas"]


def test_ready_only_retry_counts_prior_item_ack_and_clears_pending(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    raw = b"same original bytes"
    markdown = "AI research source-bound Markdown"
    item = {
        "url": "https://example.test/ai.pdf",
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "content_version_id": 71,
        "markdown_text_variant_id": 81,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "markdown": markdown,
        "bilingual_metadata": {
            "zh": {"title": "AI", "summary": "summary", "category": "AI", "keywords": ["AI"]},
            "en": {"title": "AI", "summary": "summary", "category": "AI", "keywords": ["AI"]},
        },
        "categories": [{"key": "AI", "evidence": ["AI research"]}],
        "date_facts": {},
        "ai_candidate": True,
    }
    article_key = runtime._file_key(item["url"], item["raw_sha256"])
    article = {
        **item,
        "site_id": "iaa",
        "stage": "downloaded",
        "discovery_sites": ["fixture"],
    }
    state = {"articles": {article_key: article}, "target_acks": {}}
    monkeypatch.setattr(
        runtime, "_prepare_hub_article", lambda *_args, **_kwargs: (item, True, True)
    )
    calls: list[tuple[str, list[dict], bool]] = []
    china_ready_attempt = 0

    def target_write(_config, target, items, ready_pending, *, ready_checks=None, **_kwargs):
        nonlocal china_ready_attempt
        calls.append((target, list(items), ready_pending))
        if not items and ready_pending:
            assert ready_checks == [(item["url"], item["raw_sha256"])]
        acknowledgements = [
            {
                "content_version_id": item["content_version_id"],
                "raw_sha256": item["raw_sha256"],
                "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                "status": "written",
            }
            for item in items
        ]
        if target == "china":
            china_ready_attempt += 1
            if china_ready_attempt <= 2:
                task_record = {
                    "id": f"china-ai-ready-{china_ready_attempt}",
                    "type": "rag_indexing",
                    "status": "error",
                    "errors": [f"index error {china_ready_attempt}"],
                    "error_details": {"kb_id": "ai", "attempt": china_ready_attempt},
                    "log_file": f"/logs/china-ai-{china_ready_attempt}.log",
                }
                return {
                    "acknowledgements": acknowledgements,
                    "failures": [],
                    "ready_status": "failed",
                    "ready_error": {
                        "ai": f"native rag_indexing task {task_record['id']} ended with error: {task_record['errors'][0]}"
                    },
                    "ready_evidence": {
                        "ai": [json.dumps(task_record, sort_keys=True, separators=(",", ":"))]
                    },
                }
        if items:
            return {
                "acknowledgements": acknowledgements,
                "failures": [],
                "ready_status": "succeeded",
            }
        return {"acknowledgements": [], "failures": [], "ready_status": "succeeded"}

    monkeypatch.setattr(runtime, "_stream_target", target_write)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}
    first = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert first["target"]["china"]["acknowledged"] == 1
    assert first["target"]["china"]["failed"] == 0
    first_ack = runtime._ack_stage(first["target"]["china"])
    assert first_ack["status"] == "succeeded"
    assert first_ack["failed"] == 0
    assert first_ack["ready_status"] == "failed"
    assert calls[0][1][0]["source_site"] == "iaa"

    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"

    def save_receipt(summary):
        stages = {
            stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES
        }
        stages.update(
            {
                "china_ack": runtime._ack_stage(summary["target"]["china"]),
                "overseas_ack": runtime._ack_stage(summary["target"]["overseas"]),
            }
        )
        return runtime._write_receipt(receipt_root, "2026-10-26", "iaa", stages, [], reason=None)

    first_receipt = save_receipt(first)
    assert first_receipt["run_status"] == "partial"
    assert first_receipt["stages"]["china_ack"]["status"] == "succeeded"
    assert first_receipt["stages"]["china_ack"]["failed"] == 0
    assert first_receipt["stages"]["china_ack"]["ready_status"] == "failed"

    retried = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    retry_ack = runtime._ack_stage(retried["target"]["china"])
    assert retry_ack["status"] == "succeeded"
    assert retry_ack["acknowledged"] == 1
    assert retry_ack["pending"] == 0
    assert retry_ack["failed"] == 0
    assert retry_ack["ready_status"] == "failed"
    assert state["target_acks"][f"china:71:{item['raw_sha256']}"]["ready_pending"] is True
    assert calls[2][1] == [] and calls[2][2] is True

    second_receipt = save_receipt(retried)
    assert second_receipt["attempt_count"] == 2
    assert second_receipt["stages"]["china_ack"]["failed"] == 0
    assert second_receipt["stages"]["china_ack"]["ready_status"] == "failed"
    assert "china-ai-ready-2" in second_receipt["stages"]["china_ack"]["ready_error"]
    assert (
        '"log_file":"/logs/china-ai-2.log"'
        in second_receipt["stages"]["china_ack"]["ready_evidence"][0]
    )

    report_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "report",
            "--date",
            "2026-10-26",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert report_process.returncode == 0, report_process.stderr
    failure_case = next(
        case
        for case in json.loads(report_process.stdout)["failure_cases"]
        if case["site_id"] == "iaa" and case["stage"] == "china_ready"
    )
    assert "china-ai-ready-2" in failure_case["error"]
    assert any('"log_file":"/logs/china-ai-2.log"' in row for row in failure_case["evidence"])

    plan_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "plan",
            "--date",
            "2026-10-27",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert plan_process.returncode == 0, plan_process.stderr
    assert "iaa" in json.loads(plan_process.stdout)["extra_retry_sites"]

    ready_recovered = runtime._process_articles(
        "fixture", state, config, "unused-hub", preview=False, article_limit=1
    )
    recovered_ack = runtime._ack_stage(ready_recovered["target"]["china"])
    assert recovered_ack["status"] == "succeeded"
    assert recovered_ack["acknowledged"] == 1
    assert recovered_ack["ready_status"] == "succeeded"
    assert state["target_acks"][f"china:71:{item['raw_sha256']}"]["ready_pending"] is False
    assert article["stage"] == "complete"


def test_hub_version_count_survives_enrichment_failure_without_retry_recount(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    raw_sha = hashlib.sha256(b"captured bytes").hexdigest()
    article_key = runtime._file_key("https://example.test/paper.pdf", raw_sha)
    article = {
        "url": "https://example.test/paper.pdf",
        "raw_sha256": raw_sha,
        "stage": "downloaded",
        "discovery_sites": ["cas"],
    }
    state = {"articles": {article_key: article}, "target_acks": {}}
    full = {
        "url": article["url"],
        "raw_sha256": raw_sha,
        "content_version_id": 19,
        "markdown_text_variant_id": 29,
        "markdown_sha256": hashlib.sha256(b"markdown").hexdigest(),
        "ai_candidate": False,
    }
    attempts = 0

    def prepare(
        _article, _state, _config, _hub, _preview, *, on_hub_version=None, on_conversion=None
    ):
        nonlocal attempts
        attempts += 1
        on_hub_version(
            attempts == 1,
            {
                "content_version_id": 19,
                "markdown_text_variant_id": 29,
                "markdown_sha256": full["markdown_sha256"],
            },
        )
        if attempts == 1:
            raise RuntimeError("model unavailable after Hub commit")
        return full, False, True

    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}
    first = runtime._process_articles(
        "cas", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert first["new_versions"] == 1
    assert first["duplicates"] == 0
    assert first["article_errors"]
    assert first["database"]["new_version_ids"] == ["19"]
    assert article["hub_version"]["status"] == "new"
    assert state_path.is_file()

    second = runtime._process_articles(
        "cas", state, config, "unused-hub", preview=False, article_limit=1
    )
    assert second["new_versions"] == 0
    assert second["duplicates"] == 1
    assert second["enriched"] == 1
    assert second["database"]["duplicate_version_ids"] == ["19"]
    assert second["enrichment"]["succeeded_ids"] == ["19"]
    assert article["stage"] == "complete"

    receipt_root = tmp_path / "receipts"
    first_receipt = runtime._write_receipt(
        receipt_root,
        "2026-10-25",
        "cas",
        {
            "new_versions": runtime._receipt_stage(
                "partial", count=first["new_versions"], error="model unavailable"
            ),
            "duplicates": runtime._receipt_stage("succeeded", count=first["duplicates"]),
        },
        [],
        "model unavailable",
    )
    second_receipt = runtime._write_receipt(
        receipt_root,
        "2026-10-25",
        "cas",
        {
            "new_versions": runtime._receipt_stage("succeeded", count=second["new_versions"]),
            "duplicates": runtime._receipt_stage("succeeded", count=second["duplicates"]),
        },
        [],
        None,
    )
    assert first_receipt["stages"]["new_versions"]["count"] == 1
    assert second_receipt["stages"]["new_versions"]["count"] == 1
    assert second_receipt["attempt_count"] == 2


@pytest.mark.parametrize(
    ("failed_target", "expected_run_status", "expected_failure_stage", "expected_reason"),
    [
        (
            {
                "acknowledged": 0,
                "pending": 0,
                "failed": 1,
                "ready_status": "succeeded",
            },
            "failed",
            "china_ack",
            "target item acknowledgement failed",
        ),
        (
            {
                "acknowledged": 1,
                "pending": 0,
                "failed": 0,
                "ready_status": "failed",
                "ready_error": "native index build failed",
            },
            "partial",
            "china_ready",
            "native index build failed",
        ),
    ],
)
def test_target_only_failure_receipt_is_durable_and_readable_offline(
    tmp_path: Path,
    failed_target: dict[str, Any],
    expected_run_status: str,
    expected_failure_stage: str,
    expected_reason: str,
) -> None:
    receipt_root = tmp_path / "receipts"
    stages = {
        stage: runtime._receipt_stage("succeeded", count=0)
        for stage in runtime._load_flow_module().COUNT_STAGES
    }
    stages.update(
        {
            "china_ack": runtime._ack_stage(failed_target),
            "overseas_ack": runtime._ack_stage(
                {
                    "acknowledged": 1,
                    "pending": 0,
                    "failed": 0,
                    "ready_status": "succeeded",
                }
            ),
        }
    )

    receipt = runtime._write_receipt(receipt_root, "2026-10-25", "cas", stages, [], reason=None)

    saved_path = receipt_root / "2026-10-25" / "cas.json"
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2
    assert saved["run_status"] == expected_run_status
    assert saved["reason"] == expected_reason
    assert receipt == runtime._load_flow_module().normalize_receipt(saved, saved_path)

    report_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "report",
            "--date",
            "2026-10-25",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert report_process.returncode == 0, report_process.stderr
    report = json.loads(report_process.stdout)
    assert "cas" in report["coverage"]["actual_collection_receipt_sites"]
    assert any(
        case["site_id"] == "cas" and case["stage"] == expected_failure_stage
        for case in report["failure_cases"]
    )

    plan_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "plan",
            "--date",
            "2026-10-26",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert plan_process.returncode == 0, plan_process.stderr
    plan = json.loads(plan_process.stdout)
    assert "cas" in plan["extra_retry_sites"]


def test_target_item_failures_reach_summary_receipt_and_offline_case(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    url = "https://example.test/a.pdf"
    raw = b"verified target-failure article"
    markdown = "Pricing analysis uses AI methods."
    raw_sha = hashlib.sha256(raw).hexdigest()
    markdown_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    item = {
        "url": url,
        "source_site": "cas",
        "raw_sha256": raw_sha,
        "content_version_id": 91,
        "markdown_text_variant_id": 101,
        "markdown_sha256": markdown_sha,
        "markdown": markdown,
        "bilingual_metadata": {
            language: {
                "title": "Pricing and AI",
                "summary": "Pricing analysis uses AI methods.",
                "category": "Pricing",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
        "categories": [
            {"key": "Pricing", "evidence": ["Pricing analysis"]},
            {"key": "AI", "evidence": ["AI methods"]},
        ],
        "date_facts": {
            "publication_date": None,
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
        "source_signature": "a" * 64,
        "result_sha256": "b" * 64,
        "ai_candidate": True,
    }
    article_key = runtime._file_key(url, raw_sha)
    article = {
        **item,
        "site_id": "cas",
        "artifact_path": str(tmp_path / "article.pdf"),
        "stage": "downloaded",
        "discovery_sites": ["cas"],
    }
    Path(article["artifact_path"]).write_bytes(raw)
    state = {"articles": {article_key: article}, "target_acks": {}}
    monkeypatch.setattr(
        runtime, "_prepare_hub_article", lambda *_args, **_kwargs: (item, False, False)
    )
    failure = {
        "url": url,
        "error": "native Markdown upsert failed: disk full",
    }

    def target_reply(_config, target, items, _ready_pending, **_kwargs):
        if target == "china":
            return {
                "acknowledgements": [],
                "failures": [failure],
                "ready_status": "succeeded",
                "ready_error": None,
            }
        return {
            "acknowledgements": [
                {
                    "url": items[0]["url"],
                    "content_version_id": items[0]["content_version_id"],
                    "raw_sha256": items[0]["raw_sha256"],
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(items[0]),
                    "status": "written",
                }
            ],
            "failures": [],
            "ready_status": "succeeded",
            "ready_error": None,
        }

    monkeypatch.setattr(runtime, "_stream_target", target_reply)
    summary = runtime._process_articles(
        "cas",
        state,
        {"data_root": str(tmp_path), "state_root": str(tmp_path)},
        "unused-hub",
        preview=False,
        article_limit=1,
    )
    target_summary = summary["target"]["china"]
    assert target_summary["failures"] == [failure]
    assert target_summary["failed"] == 1
    ack = runtime._ack_stage(target_summary)
    expected_evidence = f"{url}: {failure['error']}"
    assert expected_evidence in ack["error"]
    assert ack["evidence"] == [expected_evidence]

    flow = runtime._load_flow_module()
    stages = {stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES}
    stages.update(
        {
            "china_ack": ack,
            "overseas_ack": runtime._ack_stage(summary["target"]["overseas"]),
        }
    )
    receipt_root = tmp_path / "receipts"
    receipt = runtime._write_receipt(receipt_root, "2026-10-25", "cas", stages, [], reason=None)
    assert receipt["run_status"] == "failed"
    assert receipt["stages"]["china_ack"]["evidence"] == [expected_evidence]

    report_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "report",
            "--date",
            "2026-10-25",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert report_process.returncode == 0, report_process.stderr
    report = json.loads(report_process.stdout)
    case = next(
        row
        for row in report["failure_cases"]
        if row["site_id"] == "cas" and row["stage"] == "china_ack"
    )
    assert expected_evidence in case["error"]
    assert case["evidence"] == [expected_evidence]


def test_site_receipt_download_count_uses_capture_results_not_retry_queue(
    tmp_path: Path, monkeypatch
) -> None:
    captured = {
        "downloads": [],
        "errors": [],
        "request_count": 1,
        "frontier_remaining": 0,
        "budget_exhausted": False,
    }
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: object())
    monkeypatch.setattr(runtime, "_capture", lambda *_args, **_kwargs: captured)
    monkeypatch.setattr(
        runtime,
        "_process_articles",
        lambda *_args, **_kwargs: {
            "candidate_count": 1,
            "pending_article_count": 0,
            "new_versions": 0,
            "duplicates": 1,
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
        },
    )

    def save_receipt(_root, _date, _site, stages, _evidence, reason, _telemetry=None):
        return {"stages": stages, "reason": reason}

    monkeypatch.setattr(runtime, "_write_receipt", save_receipt)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}
    state = {"sites": {}, "articles": {}, "target_acks": {}}

    result = runtime._run_site("cas", "2026-10-25", config, state, "unused-hub")
    assert result["stages"]["downloaded"]["count"] == 0
    assert result["stages"]["downloaded"]["status"] == "succeeded"

    captured["downloads"] = [{"url": "https://example.test/one.pdf"}] * 2
    result = runtime._run_site("cas", "2026-10-25", config, state, "unused-hub")
    assert result["stages"]["downloaded"]["count"] == 2


def test_cli_help_and_plan_json_contract(tmp_path: Path, monkeypatch, capsys) -> None:
    help_result = subprocess.run(
        [sys.executable, "-m", "ai_actuarial.local_collection_runtime", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "apply-hub-schema" in help_result.stdout
    assert "reconcile-targets" in help_result.stdout
    run_site_help = subprocess.run(
        [sys.executable, "-m", "ai_actuarial.local_collection_runtime", "run-site", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--request-limit" in run_site_help.stdout
    assert "Switzerland" in run_site_help.stdout
    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: {"state_root": str(tmp_path), "data_root": str(tmp_path)},
    )
    assert (
        runtime.main(["plan", "--date", "2026-10-25", "--receipts", str(tmp_path), "--json"]) == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["date_local"] == "2026-10-25"
    assert output["baseline_size"] == 6
    assert len(output["items"]) == output["baseline_size"]


def test_cleanup_cli_reads_manifest_and_defaults_to_dry_run(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    manifest_path = tmp_path / "cleanup-manifest.json"
    manifest = {
        "schema_version": 1,
        "records": [
            {
                "url": "https://example.test/non-ai-first.pdf",
                "raw_sha256": "a" * 64,
                "hub_evidence": {
                    "content_version_id": 17,
                    "url": "https://example.test/non-ai-first.pdf",
                    "raw_sha256": "a" * 64,
                    "primary_category": "Pricing",
                    "categories": [
                        {"key": "Pricing", "evidence": ["Pricing models"]},
                        {"key": "AI", "evidence": ["AI methods"]},
                    ],
                },
            }
        ],
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(runtime, "_load_config", lambda _path: {"test": True})
    calls: list[tuple[str, list[dict[str, Any]], bool]] = []

    def cleanup(_config, target, records, *, dry_run):
        calls.append((target, records, dry_run))
        return {"schema_version": 1, "target": target, "dry_run": dry_run}

    monkeypatch.setattr(runtime, "_stream_target_cleanup", cleanup)
    assert (
        runtime.main(
            [
                "cleanup-targets",
                "--manifest",
                str(manifest_path),
                "--target",
                "china",
                "--config",
                str(tmp_path / "config.json"),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert calls[-1] == ("china", manifest["records"], True)

    assert (
        runtime.main(
            [
                "cleanup-targets",
                "--manifest",
                str(manifest_path),
                "--target",
                "china",
                "--config",
                str(tmp_path / "config.json"),
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["dry_run"] is False
    assert calls[-1] == ("china", manifest["records"], False)


def test_metadata_backfill_cli_forwards_exact_manifest_in_dry_run_and_apply(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    manifest_path = tmp_path / "metadata-manifest.json"
    records = [
        {
            "url": "https://example.test/existing-ai.pdf",
            "raw_sha256": "a" * 64,
            "content_version_id": 17,
            "markdown_text_variant_id": 117,
            "expected_published_time": "2024-12",
        }
    ]
    manifest_path.write_text(
        json.dumps({"schema_version": 1, "records": records}), encoding="utf-8"
    )
    monkeypatch.setattr(runtime, "_load_config", lambda _path: {"test": True})
    calls: list[tuple[str, list[dict[str, Any]], bool]] = []

    def backfill(_config, target, manifest_records, *, dry_run):
        calls.append((target, manifest_records, dry_run))
        return {"schema_version": 1, "target": target, "dry_run": dry_run}

    monkeypatch.setattr(runtime, "_stream_target_metadata_backfill", backfill)
    assert (
        runtime.main(
            [
                "backfill-target-metadata",
                "--manifest",
                str(manifest_path),
                "--target",
                "overseas",
                "--config",
                str(tmp_path / "config.json"),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert calls[-1] == ("overseas", records, True)

    assert (
        runtime.main(
            [
                "backfill-target-metadata",
                "--manifest",
                str(manifest_path),
                "--target",
                "overseas",
                "--config",
                str(tmp_path / "config.json"),
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["dry_run"] is False
    assert calls[-1] == ("overseas", records, False)


def test_metadata_backfill_preserves_historical_hub_signature_and_rejects_stale_manifest(
    monkeypatch,
) -> None:
    url = "https://example.test/historical-ai.pdf"
    raw_sha = hashlib.sha256(b"historical source bytes").hexdigest()
    markdown_sha = hashlib.sha256(b"AI actuarial analysis").hexdigest()
    annotation = {
        "categories": [
            {"key": "AI", "evidence": []},
            {"key": "Pricing", "evidence": ["actuarial analysis"]},
        ],
        "source_primary_category": "AI",
        "date_facts": {
            "publication_date": None,
            "revision_date": None,
            "document_version_date": None,
        },
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
        "source_signature": "f" * 64,
    }
    digest_fields = {
        key: annotation.get(key)
        for key in (
            "categories",
            "date_facts",
            "date_review_status",
            "date_review_reason",
            "date_review_unresolved",
        )
    }
    annotation["result_sha256"] = hashlib.sha256(
        json.dumps(digest_fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    record = {
        "url": url,
        "raw_sha256": raw_sha,
        "content_version_id": 17,
        "markdown_text_variant_id": 117,
        "markdown_sha256": markdown_sha,
        "hub_markdown_sha256": markdown_sha,
        "hub_markdown_sha256_kind": "raw_utf8",
        "source_primary_category": annotation["source_primary_category"],
        "categories": annotation["categories"],
        "date_facts": annotation["date_facts"],
        "date_review_status": annotation["date_review_status"],
        "date_review_reason": annotation["date_review_reason"],
        "date_review_unresolved": annotation["date_review_unresolved"],
        "source_signature": annotation["source_signature"],
        "result_sha256": annotation["result_sha256"],
        "expected_published_time": None,
    }
    current = {
        "url": url,
        "raw_sha256": raw_sha,
        "content_version_id": 17,
        "markdown_text_variant_id": 117,
        "markdown_sha256": markdown_sha,
        "hub_markdown_sha256": markdown_sha,
        "hub_markdown_sha256_kind": "raw_utf8",
        "annotation": annotation,
        "excluded_reason": None,
    }
    sent_payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(runtime, "_connection_url", lambda _path: "test-hub")
    monkeypatch.setattr(
        runtime,
        "content_hub_read_version",
        lambda read_url, read_sha, hub: (
            current if (read_url, read_sha, hub) == (url, raw_sha, "test-hub") else None
        ),
    )
    monkeypatch.setattr(
        runtime,
        "_invoke_target_worker",
        lambda _config, _target, payload: (
            sent_payloads.append(payload)
            or {"schema_version": 1, "target": "china", "dry_run": True}
        ),
    )
    config = {"hub_connection_file": "hub.json"}

    runtime._stream_target_metadata_backfill(config, "china", [record], dry_run=True)
    assert sent_payloads[0]["records"][0]["source_signature"] == "f" * 64

    stale_signature = {**record, "source_signature": "0" * 64}
    with pytest.raises(runtime.RuntimeErrorSafe, match="fresh exact Hub read"):
        runtime._stream_target_metadata_backfill(config, "china", [stale_signature], dry_run=True)
    assert len(sent_payloads) == 1

    stale_binding = {**record, "markdown_text_variant_id": 118}
    with pytest.raises(runtime.RuntimeErrorSafe, match="fresh exact Hub read"):
        runtime._stream_target_metadata_backfill(config, "china", [stale_binding], dry_run=True)
    assert len(sent_payloads) == 1


@pytest.mark.parametrize(
    ("stage_status", "expected_code"), [("failed", 2), ("partial", 3), ("succeeded", 0)]
)
def test_run_site_preview_exit_codes_follow_observed_stage_status(
    tmp_path: Path, monkeypatch, capsys, stage_status: str, expected_code: int
) -> None:
    from contextlib import nullcontext

    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: {
            "state_root": str(tmp_path),
            "data_root": str(tmp_path),
            "hub_connection_file": str(tmp_path / "hub.json"),
        },
    )
    monkeypatch.setattr(runtime, "_state_path", lambda _config: tmp_path / "state.json")
    monkeypatch.setattr(runtime, "_exclusive_lock", lambda _path: nullcontext())
    monkeypatch.setattr(runtime, "_load_state", lambda _path: {"sites": {}, "articles": {}})
    monkeypatch.setattr(runtime, "_connection_url", lambda _path: "unused-hub")
    monkeypatch.setattr(
        runtime,
        "_run_site",
        lambda *_args, **_kwargs: {
            "preview": True,
            "stages": {
                "downloaded": {"status": stage_status},
                "china_ack": {"status": "succeeded", "ready_status": "unknown"},
                "overseas_ack": {"status": "succeeded", "ready_status": "unknown"},
            },
        },
    )
    code = runtime.main(
        [
            "run-site",
            "--site",
            "iaa",
            "--config",
            str(tmp_path / "config.json"),
            "--preview",
            "--json",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert code == expected_code
    assert output["preview"] is True


@pytest.mark.parametrize(
    ("site_id", "page_url", "listing", "expected_url", "rejected_url"),
    [
        (
            "cia-research-publications",
            "https://www.cia-ica.ca/publications/226099e/",
            b'<a href="mailto:research@example.ca">Email</a><a href="tel:+14165551212">Call</a>'
            b'<a href="javascript:void(0)">Menu</a><a href="/app/themes/wicket/custom/dl_file.php?p=840374&amp;fid=840377">Download publication</a>'
            b'<a href="/private-files/226099e.pdf">Download publication</a>',
            "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?fid=840377&p=840374",
            "https://www.cia-ica.ca/private-files/226099e.pdf",
        ),
        (
            "cca",
            "https://www.ccactuaries.org/professional-resources/papers",
            b'<a href="mailto:info@ccactuaries.org">Email</a><a href="tel:555">Call</a>'
            b'<a href="javascript:openMenu()">Menu</a><a href="/docs/default-source/papers/evaluating-ai.pdf">AI actuarial research paper</a>'
            b'<a href="https://my.ccactuaries.org/Security/Sign-In?returnurl=%2Fpapers">Sign In</a>',
            "https://www.ccactuaries.org/docs/default-source/papers/evaluating-ai.pdf",
            "https://my.ccactuaries.org/Security/Sign-In?returnurl=%2Fpapers",
        ),
        (
            "france",
            "https://www.institutdesactuaires.com/article/conferences-1105",
            b'<a href="mailto:info@institutdesactuaires.com">Email</a><a href="tel:555">Call</a>'
            b'<a href="javascript:void(0)">Menu</a><a href="/global/gene/link.php?doc_id=20148&amp;fg=1">Presentation AI 2026</a>'
            b'<a href="/global/gene/link.php?doc_id=1&amp;fg=1">Old unrelated link</a>',
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=20148&fg=1",
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=1&fg=1",
        ),
    ],
)
def test_observed_source_links_skip_non_http_and_queue_only_public_documents(
    site_id: str,
    page_url: str,
    listing: bytes,
    expected_url: str,
    rejected_url: str,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")

    class OneRequestCrawler(_FixtureCrawler):
        def begin_site(self, _budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = 1

    site = runtime.SITES[site_id]
    site_state = {
        "queue": [{"url": page_url, "kind": "page", "depth": 0, "referrer": page_url}],
        "cursor": 0,
        "visited": [],
    }
    state = {"articles": {}, "sites": {site_id: site_state}}
    result = runtime._capture(
        site, state, OneRequestCrawler(listing, []), tmp_path / "data", site_state
    )

    urls = {row["url"] for row in site_state["queue"]}
    assert result["request_count"] == 1
    assert expected_url in urls
    assert rejected_url not in urls
    assert not any(
        urlsplit_scheme.startswith(("mailto", "tel", "javascript"))
        for urlsplit_scheme in (row["url"].split(":", 1)[0].lower() for row in site_state["queue"])
    )
    if site_id == "cia-research-publications":
        assert runtime._looks_site_document(expected_url, "Download publication", site)
        assert not runtime._looks_site_document(rejected_url, "Download publication", site)
    if site_id == "france":
        assert runtime._relevant_page(
            "https://www.institutdesactuaires.com/article/conferences-1105", "Conférences", site
        )
        assert not runtime._looks_site_document(rejected_url, "Old unrelated link", site)


@pytest.mark.parametrize(
    ("site_id", "obsolete_url", "expected_urls"),
    [
        (
            "cca",
            "https://www.ccactuaries.org/papers",
            (
                "https://www.ccactuaries.org/professional-resources/papers",
                "https://www.ccactuaries.org/professional-resources/technical-resource-library-main",
            ),
        ),
        (
            "france",
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=1&fg=1",
            (
                "https://www.institutdesactuaires.com/se-documenter/memoires/memoires-d-actuariat-4651",
                "https://www.institutdesactuaires.com/se-documenter/supports-des-presentations-39",
            ),
        ),
        (
            "soa",
            "https://www.soa.org/research/soa-research/",
            (),
        ),
    ],
)
def test_legacy_site_frontier_repair_is_idempotent_and_keeps_cursor_and_articles(
    site_id: str, obsolete_url: str, expected_urls: tuple[str, ...]
) -> None:
    site = runtime.SITES[site_id]
    if site_id == "soa":
        assert obsolete_url not in site.seeds
    consumed = "https://www.institutdesactuaires.com/" if site_id == "france" else site.seeds[0]
    pending = f"https://{site.hosts[0]}/research/other-valid-item"
    state = {
        "articles": {"keep": {"stage": "complete", "url": "https://example.test/a.pdf"}},
        "sites": {
            site_id: {
                "queue": [
                    {"url": consumed, "kind": "page"},
                    {"url": obsolete_url, "kind": "page"},
                    {"url": pending, "kind": "page"},
                ],
                "cursor": 1,
                "visited": [runtime._queue_identity({"url": consumed, "kind": "page"})],
                "retry_queue": [
                    {"url": obsolete_url, "kind": "page", "attempts": 2},
                    {"url": pending, "kind": "page", "attempts": 1, "last_error": "kept"},
                    {"url": "javascript:void(0)", "kind": "page", "attempts": 1},
                ],
            }
        },
    }
    site_state = state["sites"][site_id]
    if site_id == "soa":
        site_state["frontier_repair_soa_v1"] = True

    runtime._repair_saved_frontier(site, site_state)
    after_first = json.loads(json.dumps(site_state))
    runtime._repair_saved_frontier(site, site_state)

    queue_urls = [row["url"] for row in site_state["queue"]]
    assert site_state == after_first
    assert site_state["cursor"] == 1
    assert queue_urls[0] == consumed
    assert queue_urls[1 : 1 + len(expected_urls)] == list(expected_urls)
    assert queue_urls[-1] == pending
    assert obsolete_url not in queue_urls
    assert obsolete_url not in [row["url"] for row in site_state["retry_queue"]]
    assert {row["url"] for row in site_state["retry_queue"]} == {pending}
    assert site_state["retry_queue"] == [
        {"url": pending, "kind": "page", "attempts": 1, "last_error": "kept"}
    ]
    marker_version = "v2" if site_id in {"france", "soa"} else "v1"
    assert site_state[f"frontier_repair_{site_id}_{marker_version}"] is True
    if site_id == "soa":
        assert site_state["frontier_repair_soa_v1"] is True
    assert all(
        urlsplit_scheme in {"http", "https"}
        for urlsplit_scheme in (
            row["url"].split(":", 1)[0].lower() for row in site_state["retry_queue"]
        )
    )
    assert state["articles"]["keep"]["stage"] == "complete"


def test_cia_legacy_frontier_adds_verified_publications_page_without_resetting_rest_cursor() -> (
    None
):
    site = runtime.SITES["cia-research-publications"]
    rest = runtime._initial_frontier(site)[1]
    later = {
        "url": "https://www.cia-ica.ca/wp-json/wp/v2/publication?page=60",
        "kind": "json_rest",
        "page": 60,
    }
    site_state = {"queue": [rest, later], "cursor": 1, "visited": [runtime._queue_identity(rest)]}

    runtime._repair_saved_frontier(site, site_state)
    after_first = json.loads(json.dumps(site_state))
    runtime._repair_saved_frontier(site, site_state)

    assert site_state == after_first
    assert site_state["cursor"] == 1
    assert site_state["queue"][0] == rest
    assert site_state["queue"][1]["url"] == "https://www.cia-ica.ca/publications/"
    assert site_state["queue"][2] == later


def test_cia_ica_news_feed_is_added_to_existing_frontier_and_prioritized() -> None:
    news_feed = "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date"
    assert any(
        item.get("collection") == "news"
        for item in runtime._initial_frontier(runtime.SITES["cia-ica"])
    )
    assert not any(
        item.get("collection") == "news"
        for item in runtime._initial_frontier(runtime.SITES["cia-research-publications"])
    )

    site = runtime.SITES["cia-ica"]
    saved = {
        "queue": [
            {"url": "https://www.cia-ica.ca/app/uploads/report.pdf", "kind": "document"},
            {"url": news_feed, "kind": "json_rest", "collection": "news"},
        ],
        "cursor": 0,
        "visited": [],
    }
    runtime._repair_saved_frontier(site, saved)
    assert saved["cursor"] == 0
    runtime._prioritize_pending_documents(site, saved["queue"], saved["cursor"])
    assert any(item.get("collection") == "news" for item in saved["queue"][:2])


def test_exact_html_capture_uses_article_path_and_deduplicates(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    url = "https://www.cia-ica.ca/news/actuaries-ai-lessons-legal-troubles/"
    raw = (
        "<html><head><title>Actuaries, AI, Lessons &amp; Legal Troubles | CIA</title></head>"
        "<body><h1>Actuaries, AI, Lessons &amp; Legal Troubles</h1><p>"
        + "A complete article body with verified source text. " * 12
        + "</p><a href='/news/unrelated/'>unrelated</a></body></html>"
    ).encode()

    class HtmlCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, requested_url: str, **_kwargs):
            self.site_attempts += 1
            assert requested_url == url
            return raw, {"content-type": "text/html"}, url

    crawler = HtmlCrawler()
    site = runtime.Site("cia-ica", "collect", (url,), ("cia-ica.ca",), 0, 1)
    site_state = {
        "queue": [
            {
                "url": url,
                "kind": "page",
                "depth": 1,
                "referrer": "https://www.cia-ica.ca/news/",
                "discovery_metadata": {"operator_exact_url": True},
            }
        ],
        "cursor": 0,
        "visited": [],
    }
    state = {"sites": {"cia-ica": site_state}, "articles": {}}
    site_state["frontier_repair_cia-ica_v1"] = True
    result = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        initial_frontier=site_state["queue"].copy(),
    )

    assert len(result["downloads"]) == 1
    article = result["downloads"][0]
    assert article["detected_kind"] == "html"
    assert article["title"] == "Actuaries, AI, Lessons & Legal Troubles"
    assert len(article["preset_markdown"]) >= 100
    assert crawler.site_attempts == 1
    assert len(state["articles"]) == 1
    replay = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        initial_frontier=site_state["queue"].copy(),
    )
    assert len(replay["downloads"]) == 1
    assert len(state["articles"]) == 1


def test_exact_cia_news_redirect_to_excluded_path_is_not_captured(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    url = "https://www.cia-ica.ca/news/public-story/"
    final_url = "https://www.cia-ica.ca/private-files/redirected/"
    raw = (
        "<html><body><h1>Public story</h1><p>"
        + "Article text that must not be captured after an excluded redirect. " * 5
        + "</p></body></html>"
    ).encode()

    class RedirectCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, requested_url: str, **_kwargs):
            self.site_attempts += 1
            assert requested_url == url
            return raw, {"content-type": "text/html"}, final_url

    crawler = RedirectCrawler()
    site = runtime.SITES["cia-ica"]
    site_state = {"queue": [], "cursor": 0, "visited": [], "retry_queue": []}
    state = {"articles": {}}

    result = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        initial_frontier=[
            {
                "url": url,
                "kind": "page",
                "depth": 1,
                "referrer": "https://www.cia-ica.ca/news/",
                "title": "",
                "discovery_metadata": {"operator_exact_url": True},
            }
        ],
    )

    assert crawler.site_attempts == 1
    assert result["downloads"] == []
    assert state["articles"] == {}
    assert any("matched a source exclusion" in error for error in result["errors"])


def test_legacy_cia_news_exact_replay_migrates_only_pending_retry(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    url = "https://www.cia-ica.ca/news/actuaries-ai-lessons-legal-troubles/"
    raw = (
        "<html><body><h1>Actuaries, AI, Lessons &amp; Legal Troubles</h1><p>"
        + "A complete article body with verified source text. " * 10
        + "</p></body></html>"
    ).encode()

    class ResumeCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS
        requested: list[str] = []

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, requested_url: str, **_kwargs):
            self.site_attempts += 1
            self.requested.append(requested_url)
            return raw, {"content-type": "text/html"}, url

        def _download_file(self, *_args, **_kwargs):
            raise AssertionError("legacy CIA news retry should use HTML capture")

    exact_document = {
        "url": url,
        "kind": "document",
        "depth": 0,
        "referrer": "https://www.cia-ica.ca/news/",
        "title": "actuaries-ai-lessons-legal-troubles",
        "discovery_metadata": {"operator_exact_url": True},
        "attempts": 1,
        "last_error": "document link returned a non-document response",
    }
    processed_prefix = {"url": "https://www.cia-ica.ca/old-report.pdf", "kind": "document"}
    cursor_prefix = {**exact_document}
    replay_state = {
        "url": url,
        "queue": [processed_prefix.copy(), cursor_prefix.copy()],
        "cursor": 2,
        "visited": [],
        "retry_queue": [{**exact_document}],
        "completed_frontier": False,
    }
    old_prefix = json.loads(json.dumps(replay_state["queue"]))
    runtime._migrate_pending_cia_news_exact_replay(url, replay_state)

    assert replay_state["cursor"] == 2
    assert replay_state["queue"] == old_prefix
    assert replay_state["retry_queue"] == [
        {
            **exact_document,
            "kind": "page",
            "depth": 1,
            "title": "",
        }
    ]

    crawler = ResumeCrawler()
    result = runtime._capture(
        runtime.SITES["cia-ica"],
        {"articles": {}},
        crawler,
        tmp_path / "data",
        replay_state,
        initial_frontier=[
            {
                "url": url,
                "kind": "page",
                "depth": 1,
                "referrer": "https://www.cia-ica.ca/news/",
                "title": "",
                "discovery_metadata": {"operator_exact_url": True},
            }
        ],
    )
    assert crawler.requested == [url]
    assert result["errors"] == []
    assert len(result["downloads"]) == 1
    assert result["downloads"][0]["detected_kind"] == "html"

    pdf_url = "https://www.cia-ica.ca/app/uploads/official-report.pdf"
    pdf_replay = {
        "queue": [{"url": pdf_url, "kind": "document", "depth": 0, "title": "report.pdf"}],
        "cursor": 0,
        "retry_queue": [],
    }
    runtime._migrate_pending_cia_news_exact_replay(url, pdf_replay)
    assert pdf_replay["queue"][0]["kind"] == "document"
    assert pdf_replay["queue"][0]["depth"] == 0


def test_cia_news_feed_refreshes_after_saved_prefix_without_replaying_it(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    site = runtime.SITES["cia-ica"]
    feed_url = "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date"
    prefix = {"url": "https://www.cia-ica.ca/old-item/", "kind": "page", "outcome": "visited"}
    site_state = {
        "queue": [prefix, {"url": "https://www.cia-ica.ca/old-report.pdf", "kind": "document"}],
        "cursor": 1,
        "visited": [runtime._queue_identity(prefix)],
        "frontier_repair_cia-ica_v1": True,
    }
    state = {"sites": {"cia-ica": site_state}, "articles": {}}

    class FeedCrawler:
        site_attempts = 0
        site_budget = 1

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            assert runtime._canonical_url(url) == runtime._canonical_url(feed_url)
            self.site_attempts += 1
            return b"[]", {"content-type": "application/json"}, url

    for sequence in (1, 2):
        crawler = FeedCrawler()
        runtime._capture(
            site,
            state,
            crawler,
            tmp_path / f"data-{sequence}",
            site_state,
            request_limit=1,
        )
        assert site_state["queue"][0] == prefix
        assert site_state["cursor"] == sequence + 1
        assert site_state["queue"][sequence]["collection"] == "news"
        assert site_state["queue"][sequence]["poll_id"] == sequence


def test_cia_news_page_two_backlog_does_not_suppress_fresh_page_one_poll(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    site = runtime.SITES["cia-ica"]
    feed_url = "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date"
    poll = {
        "url": feed_url,
        "kind": "json_rest",
        "page": 1,
        "collection": "news",
        "poll_id": 1,
        "referrer": "https://www.cia-ica.ca/news/",
    }
    queued_news: list[dict] = []
    runtime._enqueue_wordpress_results(
        site,
        poll,
        json.dumps(
            [
                {
                    "id": 31,
                    "link": "https://www.cia-ica.ca/news/older-story-one/",
                    "title": {"rendered": "Older story one"},
                    "content": {"rendered": "<p>Story one.</p>"},
                },
                {
                    "id": 32,
                    "link": "https://www.cia-ica.ca/news/older-story-two/",
                    "title": {"rendered": "Older story two"},
                    "content": {"rendered": "<p>Story two.</p>"},
                },
            ]
        ).encode(),
        {"x-wp-totalpages": "2"},
        feed_url,
        queued_news,
        set(),
    )
    [page_two] = [item for item in queued_news if item.get("page") == 2]
    story_pages = [item for item in queued_news if item.get("kind") == "page"]
    assert len(story_pages) == 2

    prefix = dict(poll, outcome="visited")
    site_state = {
        "queue": [prefix, *queued_news],
        "cursor": 1,
        "visited": [runtime._queue_identity(poll)],
        "cia_news_poll_sequence": 1,
        "frontier_repair_cia-ica_v1": True,
    }
    state = {"sites": {"cia-ica": site_state}, "articles": {}}

    class PaginatedNewsCrawler:
        site_attempts = 0
        site_budget = 1

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, requested_url: str, **_kwargs):
            assert runtime._canonical_url(requested_url) == runtime._canonical_url(feed_url)
            self.site_attempts += 1
            return (
                b"[]",
                {"content-type": "application/json", "x-wp-totalpages": "2"},
                requested_url,
            )

    result = runtime._capture(
        site,
        state,
        PaginatedNewsCrawler(),
        tmp_path / "data",
        site_state,
        request_limit=1,
    )

    assert result["request_count"] == 1 and result["budget_exhausted"]
    assert site_state["queue"][0] == prefix
    assert site_state["cursor"] == 2
    assert site_state["queue"][1]["poll_id"] == 2
    assert sum(item.get("page") == 2 for item in site_state["queue"]) == 1
    assert any(
        runtime._queue_identity(item) == runtime._queue_identity(page_two)
        for item in site_state["queue"]
    )
    assert site_state["queue"][site_state["cursor"]]["url"].endswith("older-story-one/")


def test_cia_failed_news_poll_retry_runs_before_large_story_backlog(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    site = runtime.SITES["cia-ica"]
    feed_url = "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date"
    first_poll = {
        "url": feed_url,
        "kind": "json_rest",
        "page": 1,
        "collection": "news",
        "poll_id": 1,
        "referrer": "https://www.cia-ica.ca/news/",
    }
    backlog: list[dict] = []
    runtime._enqueue_wordpress_results(
        site,
        first_poll,
        json.dumps(
            [
                {
                    "id": number,
                    "link": f"https://www.cia-ica.ca/news/old-story-{number}/",
                    "title": {"rendered": f"Old story {number}"},
                    "content": {"rendered": "<p>Old story excerpt.</p>"},
                }
                for number in range(35)
            ]
        ).encode(),
        {"x-wp-totalpages": "2"},
        feed_url,
        backlog,
        set(),
    )
    [page_two] = [item for item in backlog if item.get("page") == 2]
    stories = [item for item in backlog if item.get("kind") == "page"]
    assert len(stories) == 35

    failed_poll = {
        **first_poll,
        "poll_id": 2,
        "outcome": "failed",
        "attempts": 1,
        "last_error": "temporary feed error",
    }
    site_state = {
        "queue": [first_poll, failed_poll, *backlog],
        "cursor": 2,
        "visited": [runtime._queue_identity(first_poll)],
        "retry_queue": [dict(failed_poll)],
        "cia_news_poll_sequence": 2,
        "frontier_repair_cia-ica_v1": True,
    }
    state = {"sites": {"cia-ica": site_state}, "articles": {}}

    class NewsRetryCrawler:
        site_attempts = 0
        site_budget = runtime.MAX_SITE_REQUESTS

        def __init__(self) -> None:
            self.requests: list[str] = []

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, requested_url: str, **_kwargs):
            self.site_attempts += 1
            self.requests.append(requested_url)
            if runtime._canonical_url(requested_url) == runtime._canonical_url(feed_url):
                return (
                    b"[]",
                    {"content-type": "application/json", "x-wp-totalpages": "2"},
                    requested_url,
                )
            return (
                b"<html><body><main><h1>Old story</h1></main></body></html>",
                {"content-type": "text/html"},
                requested_url,
            )

    crawler = NewsRetryCrawler()
    result = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        request_limit=runtime.MAX_SITE_REQUESTS,
    )

    assert result["request_count"] == runtime.MAX_SITE_REQUESTS
    assert result["budget_exhausted"]
    assert runtime._canonical_url(crawler.requests[0]) == runtime._canonical_url(feed_url)
    assert site_state["queue"][:2] == [first_poll, failed_poll]
    assert site_state["queue"][1]["attempts"] == 1
    assert site_state["queue"][1]["last_error"] == "temporary feed error"
    page_one_polls = [
        item
        for item in site_state["queue"]
        if item.get("collection") == "news" and item.get("page", 1) == 1
    ]
    assert {item.get("poll_id") for item in page_one_polls} == {1, 2}
    assert sum(item.get("page") == 2 for item in site_state["queue"]) == 1
    assert (
        len(
            [
                item
                for item in site_state["queue"][site_state["cursor"] :]
                if item.get("kind") == "page" and item.get("discovery_metadata", {}).get("cia_news")
            ]
        )
        == 6
    )
    assert runtime._queue_identity(page_two) == next(
        runtime._queue_identity(item) for item in site_state["queue"] if item.get("page") == 2
    )
    assert not site_state.get("retry_queue")


def test_swiss_sixty_request_budget_stops_at_limit_and_resumes_at_saved_cursor(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    site = runtime.SITES["swiss-association-of-actuaries"]
    listing = "".join(
        f'<a href="/docs/research-{number}.pdf">AI actuarial research {number}</a>'
        for number in range(61)
    ).encode()

    class SwissBudgetCrawler:
        def __init__(self, html_body: bytes) -> None:
            self.listing = html_body
            self.site_attempts = 0
            self.site_budget = 30
            self.requests: list[str] = []

        def begin_site(self, budget: int) -> None:
            self.site_attempts = 0
            self.site_budget = budget

        def _request(self, url: str, **_kwargs):
            self.site_attempts += 1
            self.requests.append(url)
            return self.listing, {"content-type": "text/html"}, url

        def _download_file(self, url: str, staging_dir: Path, **_kwargs):
            self.site_attempts += 1
            self.requests.append(url)
            raw = b"%PDF-1.7\nSwiss fixture article"
            staging_dir.mkdir(parents=True, exist_ok=True)
            path = staging_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.pdf"
            path.write_bytes(raw)
            return (
                path,
                {"content-type": "application/pdf"},
                url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

    page = "https://www.actuaries.ch/en/download"
    site_state = {
        "queue": [{"url": page, "kind": "page", "depth": 0, "referrer": page}],
        "cursor": 0,
        "visited": [],
    }
    state = {"articles": {}, "sites": {site.site_id: site_state}}
    first_crawler = SwissBudgetCrawler(listing)

    first = runtime._capture(
        site, state, first_crawler, tmp_path / "data", site_state, request_limit=60
    )

    assert first["request_count"] == 60
    assert len(first_crawler.requests) == 60
    assert first["budget_exhausted"] is True
    assert site_state["cursor"] == 60
    assert first["frontier_remaining"] == 2
    second_crawler = SwissBudgetCrawler(b"")
    second = runtime._capture(
        site, state, second_crawler, tmp_path / "data", site_state, request_limit=60
    )
    assert second["request_count"] == 2
    assert second_crawler.requests == [row["url"] for row in site_state["queue"][60:62]]
    assert site_state["completed_frontier"] is True
    with pytest.raises(runtime.RuntimeErrorSafe, match="between 1 and 30"):
        runtime._capture(
            runtime.SITES["cca"],
            {"articles": {}},
            SwissBudgetCrawler(b""),
            tmp_path / "data",
            {},
            request_limit=31,
        )


def test_budget_receipt_stays_partial_without_researching_source_and_reports_pending_articles(
    tmp_path: Path,
) -> None:
    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"

    def stages(download_error: str | None = None):
        result = {
            name: runtime._receipt_stage("succeeded", count=(29 if name == "downloaded" else 0))
            for name in flow.COUNT_STAGES
        }
        result["downloaded"] = runtime._receipt_stage(
            "partial",
            count=29,
            error=download_error,
            evidence=["HTTP requests=30/30; frontier_remaining=5"],
            request_budget={"used": 30, "cap": 30, "paused": True, "frontier_remaining": 5},
        )
        result["new_versions"] = runtime._receipt_stage("succeeded", count=3, pending_count=17)
        result["enriched"] = runtime._receipt_stage("succeeded", count=1, pending_count=17)
        for target in ("china", "overseas"):
            result[f"{target}_ack"] = runtime._ack_stage(
                {"acknowledged": 1, "pending": 0, "failed": 0, "ready_status": "succeeded"}
            )
        return result

    pure_budget = runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "cas",
        stages(),
        ["request budget reached; cursor retained"],
        "site reached its bounded HTTP request budget; discovery cursor was retained",
    )
    assert pure_budget["run_status"] == "partial"
    assert pure_budget["stages"]["downloaded"]["error"] is None
    assert pure_budget["stages"]["downloaded"]["request_budget"]["used"] == 30
    assert pure_budget["stages"]["enriched"]["pending_count"] == 17
    receipts = flow.read_receipts(receipt_root)
    report = flow.make_report(__import__("datetime").date(2026, 10, 27), receipts)
    assert report["failure_cases"] == []
    assert report["research_queue"] == []
    cas = next(row for row in report["site_statuses"] if row["site_id"] == "cas")
    assert cas["state"] == "partial"
    assert cas["pending_article_count"] == 17
    assert cas["request_budget"] == {
        "used": 30,
        "cap": 30,
        "paused": True,
        "frontier_remaining": 5,
    }

    error_receipt = runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "cas",
        stages("https://www.casact.org: TimeoutError: request timed out"),
        [],
        "https://www.casact.org: TimeoutError: request timed out",
    )
    assert error_receipt["attempt_count"] == 2
    assert "TimeoutError" in error_receipt["stages"]["downloaded"]["error"]
    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27), flow.read_receipts(receipt_root)
    )
    assert any(case["site_id"] == "cas" for case in report["failure_cases"])


def test_site_receipt_keeps_source_error_when_request_budget_is_also_exhausted(
    tmp_path: Path, monkeypatch
) -> None:
    captured = {
        "downloads": [],
        "errors": ["https://www.casact.org/research/: TimeoutError: connection reset"],
        "request_count": 30,
        "request_limit": 30,
        "frontier_remaining": 5,
        "budget_exhausted": True,
    }
    monkeypatch.setattr(runtime, "_new_crawler", lambda _root: object())
    monkeypatch.setattr(runtime, "_capture", lambda *_args, **_kwargs: captured)
    monkeypatch.setattr(
        runtime,
        "_process_articles",
        lambda *_args, **_kwargs: {
            "candidate_count": 0,
            "pending_article_count": 12,
            "new_versions": 0,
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
        },
    )
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}
    state = {"sites": {}, "articles": {}, "target_acks": {}}

    receipt = runtime._run_site("cas", "2026-10-27", config, state, "unused-hub")
    downloaded = receipt["stages"]["downloaded"]
    assert receipt["run_status"] == "failed"
    assert "TimeoutError: connection reset" in downloaded["error"]
    assert "budget reached" in downloaded["error"]
    assert downloaded["request_budget"] == {
        "used": 30,
        "cap": 30,
        "paused": True,
        "frontier_remaining": 5,
    }
    assert receipt["stages"]["enriched"]["pending_count"] == 12

    report = runtime._load_flow_module().make_report(
        __import__("datetime").date(2026, 10, 27),
        runtime._load_flow_module().read_receipts(tmp_path / "receipts"),
    )
    source_case = next(
        case
        for case in report["failure_cases"]
        if case["site_id"] == "cas" and case["stage"] == "downloaded"
    )
    assert "TimeoutError: connection reset" in source_case["error"]
    assert "budget reached" in source_case["error"]
    cas = next(row for row in report["site_statuses"] if row["site_id"] == "cas")
    assert cas["pending_article_count"] == 12


def test_readable_report_preserves_legacy_unknowns_and_keeps_runtime_evidence_separate(
    tmp_path: Path,
) -> None:
    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"
    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    # This historical count uses the old any-category-AI meaning.
    stages["ai_candidates"] = runtime._receipt_stage("succeeded", count=8)
    for target in ("china", "overseas"):
        stages[f"{target}_ack"] = runtime._ack_stage(
            {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "ready_status": "not_required",
            }
        )
    saved = runtime._write_receipt(receipt_root, "2026-10-27", "cas", stages, [], "legacy receipt")
    assert "telemetry" not in saved

    day = __import__("datetime").date(2026, 10, 27)
    receipts = flow.read_receipts(receipt_root)
    report = flow.make_report(day, receipts)
    assert report["telemetry"]["source"]["request_count"]["observation_sum"] is None
    assert report["telemetry"]["ai_first_candidates"]["observations"]["observation_sum"] is None
    assert report["telemetry"]["targets"]["china"]["ready_confirmed_exact_unique_count"] is None
    assert report["failure_cases"] == []
    markdown = flow.render_markdown(report)
    assert "AI 首类候选 | 首类候选未记录；旧口径 AI 候选 8（不能推断首类）" in markdown
    assert "已可搜索篇数 未记录" in markdown

    runtime_path = tmp_path / "runtime-output.json"
    runtime_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "date_local": "2026-10-27",
                "elapsed_seconds": 73,
                "preview": False,
                "runs": [
                    {
                        "site_id": site,
                        "preview": False,
                        "elapsed_seconds": 20,
                        **(
                            {
                                "receipt_id": saved["receipt_id"],
                                "attempt_count": saved["attempt_count"],
                                "run_status": saved["run_status"],
                            }
                            if site == "cas"
                            else {}
                        ),
                    }
                    for site in ("cas", "iaa", "aaa", "soa", "cia-ica", "cca", "ifoa-uk", "dav")
                ],
            }
        ),
        encoding="utf-8",
    )
    with_runtime = flow.make_report(
        day,
        receipts,
        runtime_output=flow._normalize_runtime_output(
            json.loads(runtime_path.read_text(encoding="utf-8")), day, runtime_path
        ),
    )
    assert with_runtime["failure_cases"] == report["failure_cases"]
    assert len(with_runtime["coverage"]["runtime_attempts_without_receipts"]) == 7
    markdown_with_runtime = flow.render_markdown(with_runtime)
    assert "缺少 7 项运行回执" in markdown_with_runtime
    assert "有运行证据 8 项，其中 1 项有本次回执、7 项缺回执" in markdown_with_runtime

    for raw, stage, expected in (
        ("HTTPError: HTTP 404 while reading", "downloaded", "HTTP 404：链接不存在"),
        ("HTTP 400 Bad Request", "downloaded", "HTTP 400：链接格式或请求错误"),
        (
            "request budget reached; frontier_remaining=5",
            "downloaded",
            "请求预算暂停（剩余队列 5 项）",
        ),
        ("encrypted PDF: password required", "conversion", "加密 PDF 无法转换"),
        ("target capacity_blocked at 80% threshold", "china_ack", "目标容量门槛，发布未继续"),
        ("SSH connect timeout after 20 seconds", "overseas_ack", "SSH 连接超时"),
    ):
        assert flow._short_failure_reason(raw, stage) == expected
    long_error = "Exact source diagnostic " + ("detail " * 40)
    assert flow._short_failure_reason(long_error, "downloaded") == long_error[:117].rstrip() + "..."
    error_root = tmp_path / "long-error-receipts"
    error_stages = {
        name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES
    }
    error_stages["downloaded"] = runtime._receipt_stage("failed", count=0, error=long_error)
    for target in ("china", "overseas"):
        error_stages[f"{target}_ack"] = runtime._ack_stage(
            {"acknowledged": 0, "pending": 0, "failed": 0, "ready_status": "unknown"}
        )
    runtime._write_receipt(error_root, "2026-10-27", "aaa", error_stages, [], long_error)
    error_report = flow.make_report(day, flow.read_receipts(error_root))
    raw_error = error_report["receipts"][0]["stages"]["downloaded"]["error"]
    error_markdown = flow.render_markdown(error_report)
    assert raw_error == long_error
    assert long_error not in error_markdown
    assert long_error[:117].rstrip() + "..." in error_markdown

    command = [
        sys.executable,
        str(runtime.FLOW_SCRIPT),
        "report",
        "--date",
        "2026-10-27",
        "--receipts",
        str(receipt_root),
        "--runtime-output",
        str(runtime_path),
        "--format",
        "markdown",
    ]
    first = subprocess.run(command, check=False, capture_output=True, text=True)
    second = subprocess.run(command, check=False, capture_output=True, text=True)
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    assert first.stdout == second.stdout
    assert "| 国际精算协会 |" in first.stdout
    assert "运行回执缺失" in first.stdout
    json_result = subprocess.run(
        [*command[:-2], "--json"], check=False, capture_output=True, text=True
    )
    assert json_result.returncode == 0, json_result.stderr
    assert json.loads(json_result.stdout)["failure_cases"] == []


def test_receipt_telemetry_accumulates_retries_and_preserves_ready_identity(
    tmp_path: Path,
) -> None:
    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"
    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    stages["ai_candidates"] = runtime._receipt_stage("succeeded", count=1)
    for target in ("china", "overseas"):
        stages[f"{target}_ack"] = runtime._ack_stage(
            {
                "acknowledged": 1,
                "pending": 0,
                "failed": 0,
                "ready_status": "succeeded",
            }
        )
    first_telemetry = {
        "elapsed_seconds": 6,
        "source": {
            "request_count": 5,
            "pages_visited": 1,
            "links_discovered": 2,
            "files_by_type": {"html": 1, "pdf": 0, "other": 0},
            "file_ids": ["file-a"],
            "page_ids": ["page-a"],
            "link_ids": ["link-a"],
        },
        "database": {"new_version_ids": ["version-a"], "duplicate_version_ids": []},
        "enrichment": {"succeeded_count": 1, "succeeded_ids": ["version-a"]},
        "conversion": {
            "succeeded_count": 1,
            "failed_count": 0,
            "succeeded_ids": ["file-a"],
            "failed_ids": [],
        },
        "ai_first_candidate_count": 1,
        "ai_first_candidate_ids": ["version-a"],
        "targets": {
            target: {
                "acknowledged_ids": [f"{target}-ack-a"],
                "ready_status": "succeeded",
                "ready_ids": [f"{target}-ready-a"],
                "invalidated_ready_ids": [],
            }
            for target in ("china", "overseas")
        },
    }
    second_stages = {
        **stages,
        "ai_candidates": runtime._receipt_stage("succeeded", count=0),
    }
    for target in ("china", "overseas"):
        second_stages[f"{target}_ack"] = runtime._ack_stage(
            {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "ready_status": "not_required",
            }
        )
    second_telemetry = {
        "elapsed_seconds": 10,
        "source": {
            "request_count": 3,
            "pages_visited": 2,
            "links_discovered": 1,
            "files_by_type": {"html": 0, "pdf": 1, "other": 0},
            "file_ids": ["file-b"],
            "page_ids": ["page-a", "page-b"],
            "link_ids": ["link-b"],
        },
        "database": {"new_version_ids": [], "duplicate_version_ids": ["version-b"]},
        "enrichment": {"succeeded_count": 0, "succeeded_ids": []},
        "conversion": {
            "succeeded_count": 0,
            "failed_count": 1,
            "succeeded_ids": [],
            "failed_ids": ["file-b"],
        },
        "ai_first_candidate_count": 0,
        "ai_first_candidate_ids": [],
        "targets": {
            target: {
                "acknowledged_ids": [f"{target}-ack-b"],
                "ready_status": "not_required",
                "ready_ids": [],
                "invalidated_ready_ids": [],
            }
            for target in ("china", "overseas")
        },
    }
    runtime._write_receipt(receipt_root, "2026-10-27", "cas", stages, [], None, first_telemetry)
    receipt = runtime._write_receipt(
        receipt_root, "2026-10-27", "cas", second_stages, [], None, second_telemetry
    )
    assert receipt["attempt_count"] == 2
    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27), flow.read_receipts(receipt_root)
    )
    telemetry = report["telemetry"]
    assert telemetry["elapsed_seconds"]["observation_sum"] == 16
    assert telemetry["source"]["request_count"]["observation_sum"] == 8
    assert telemetry["source"]["pages_visited"]["observation_sum"] == 3
    assert telemetry["source"]["unique_page_count"]["exact_unique_count"] == 2
    assert telemetry["database"]["new_versions"]["exact_unique_count"] == 1
    assert telemetry["conversion"]["succeeded"]["observation_sum"] == 1
    assert telemetry["conversion"]["failed"]["observation_sum"] == 1
    for target in ("china", "overseas"):
        summary = telemetry["targets"][target]
        assert summary["acknowledged_exact_unique_count"] == 2
        assert summary["ready_confirmed_exact_unique_count"] == 1
        assert summary["latest_ready_status_counts"] == {"not_required": 1}


def test_retry_telemetry_keeps_missing_fields_unknown_through_three_attempts(
    tmp_path: Path,
) -> None:
    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"
    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    for target in ("china", "overseas"):
        stages[f"{target}_ack"] = runtime._ack_stage(
            {"acknowledged": 0, "pending": 0, "failed": 0, "ready_status": "unknown"}
        )

    first = runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "cas",
        stages,
        [],
        None,
        {
            "elapsed_seconds": 1,
            "source": {
                "request_count": 4,
                "links_discovered": 7,
                "files_by_type": {"html": 1, "pdf": 0, "other": 0},
                "file_ids": ["file-1"],
                "link_ids": ["link-1"],
            },
            "database": {},
            "enrichment": {"succeeded_count": 1},
            "conversion": {"succeeded_count": 1, "failed_count": 0},
            "ai_first_candidate_count": 1,
            "targets": {target: {"ready_status": "succeeded"} for target in ("china", "overseas")},
        },
    )
    assert "succeeded_ids" not in first["telemetry"]["enrichment"]

    second = runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "cas",
        stages,
        [],
        None,
        {
            "elapsed_seconds": 2,
            "source": {
                "request_count": 3,
                "pages_visited": 2,
                "file_ids": ["file-2"],
                "page_ids": ["page-2"],
            },
            "database": {"new_version_ids": ["version-1"]},
            "enrichment": {"succeeded_count": 2, "succeeded_ids": ["version-1"]},
            "conversion": {
                "succeeded_count": 2,
                "failed_count": 0,
                "succeeded_ids": ["file-2"],
            },
            "ai_first_candidate_count": 2,
            "ai_first_candidate_ids": ["version-1"],
            "targets": {
                target: {
                    "acknowledged_ids": [f"{target}:17:sha"],
                    "ready_status": "succeeded",
                    "ready_ids": [f"{target}:17:sha"],
                    "invalidated_ready_ids": [],
                }
                for target in ("china", "overseas")
            },
        },
    )
    assert "links_discovered" not in second["telemetry"].get("source", {})
    assert "link_ids" not in second["telemetry"].get("source", {})
    assert "new_version_ids" not in second["telemetry"].get("database", {})
    assert "ai_first_candidate_ids" not in second["telemetry"]

    third = runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "cas",
        stages,
        [],
        None,
        {
            "elapsed_seconds": 3,
            "source": {
                "request_count": 1,
                "pages_visited": 3,
                "links_discovered": 1,
                "files_by_type": {"html": 0, "pdf": 1, "other": 0},
                "file_ids": ["file-3"],
                "page_ids": ["page-3"],
                "link_ids": ["link-3"],
            },
            "database": {"new_version_ids": ["version-2"]},
            "enrichment": {"succeeded_count": 3, "succeeded_ids": ["version-2"]},
            "conversion": {
                "succeeded_count": 3,
                "failed_count": 0,
                "succeeded_ids": ["file-3"],
                "failed_ids": [],
            },
            "ai_first_candidate_count": 3,
            "ai_first_candidate_ids": ["version-2"],
            "targets": {
                target: {
                    "acknowledged_ids": [f"{target}:18:sha"],
                    "ready_status": "succeeded",
                    "ready_ids": [f"{target}:18:sha"],
                    "invalidated_ready_ids": [],
                }
                for target in ("china", "overseas")
            },
        },
    )
    assert third["telemetry"]["source"]["request_count"] == 8
    for field in ("pages_visited", "links_discovered", "page_ids", "link_ids", "files_by_type"):
        assert field not in third["telemetry"].get("source", {})
    assert "new_version_ids" not in third["telemetry"].get("database", {})
    assert "succeeded_ids" not in third["telemetry"].get("enrichment", {})
    assert "succeeded_ids" not in third["telemetry"].get("conversion", {})
    assert "ai_first_candidate_ids" not in third["telemetry"]
    for target in ("china", "overseas"):
        assert "acknowledged_ids" not in third["telemetry"]["targets"][target]
        assert "ready_ids" not in third["telemetry"]["targets"][target]

    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27), flow.read_receipts(receipt_root)
    )
    telemetry = report["telemetry"]
    assert telemetry["source"]["request_count"]["observation_sum"] == 8
    assert telemetry["source"]["pages_visited"]["observation_sum"] is None
    assert telemetry["source"]["links_discovered"]["observation_sum"] is None
    assert telemetry["source"]["unique_page_count"]["exact_unique_count"] is None
    assert telemetry["database"]["new_versions"]["exact_unique_count"] is None
    assert telemetry["enrichment"]["observation_sum"] == 6
    assert telemetry["enrichment"]["exact_unique_count"] is None
    assert telemetry["conversion"]["succeeded"]["observation_sum"] == 6
    assert telemetry["conversion"]["succeeded"]["exact_unique_count"] is None
    assert telemetry["ai_first_candidates"]["observations"]["observation_sum"] == 6
    assert telemetry["ai_first_candidates"]["exact_unique_count"]["exact_unique_count"] is None
    for target in ("china", "overseas"):
        assert telemetry["targets"][target]["acknowledged_exact_unique_count"] is None
        assert telemetry["targets"][target]["ready_confirmed_exact_unique_count"] is None


def test_conversion_failure_telemetry_stops_at_conversion_stage(
    tmp_path: Path, monkeypatch
) -> None:
    flow = runtime._load_flow_module()
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    raw_sha = hashlib.sha256(b"encrypted pdf bytes").hexdigest()
    article = {
        "url": "https://example.test/encrypted.pdf",
        "raw_sha256": raw_sha,
        "stage": "downloaded",
        "discovery_sites": ["cas"],
    }
    state = {
        "articles": {runtime._file_key(article["url"], raw_sha): article},
        "target_acks": {},
    }

    def fail_conversion(
        _article, _state, _config, _hub, _preview, *, on_conversion=None, **_kwargs
    ):
        on_conversion(False)
        raise RuntimeError("encrypted PDF requires a password")

    monkeypatch.setattr(runtime, "_prepare_hub_article", fail_conversion)
    summary = runtime._process_articles(
        "cas",
        state,
        {"state_root": str(tmp_path), "data_root": str(tmp_path)},
        "unused-hub",
        preview=False,
        article_limit=1,
    )
    assert summary["conversion"]["failed_count"] == 1
    assert summary["conversion"]["failed_ids"] == [runtime._article_identity(article)]
    assert summary["article_errors"]

    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    stages["enriched"] = runtime._receipt_stage(
        "partial", count=0, error=summary["article_errors"][0]
    )
    for target in ("china", "overseas"):
        stages[f"{target}_ack"] = runtime._ack_stage(
            {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "ready_status": "unknown",
            }
        )
    receipt = runtime._write_receipt(
        tmp_path / "receipts",
        "2026-10-27",
        "cas",
        stages,
        [],
        summary["article_errors"][0],
        {"conversion": summary["conversion"]},
    )
    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27),
        flow.read_receipts(tmp_path / "receipts"),
    )
    assert receipt["telemetry"]["conversion"]["failed_count"] == 1
    assert report["receipts"][0]["failure_point"]["stage"] == "conversion"
    assert "加密 PDF 无法转换" in flow.render_markdown(report)


def test_budget_pause_does_not_mask_later_encrypted_pdf_failure(tmp_path: Path) -> None:
    flow = runtime._load_flow_module()
    conversion_error = "encrypted PDF requires a password"
    stages = {name: runtime._receipt_stage("succeeded", count=0) for name in flow.COUNT_STAGES}
    stages["downloaded"] = runtime._receipt_stage(
        "partial",
        count=1,
        request_budget={"used": 30, "cap": 30, "paused": True, "frontier_remaining": 5},
    )
    for name in ("new_versions", "enriched"):
        stages[name] = runtime._receipt_stage("partial", count=0, error=conversion_error)
    for target in ("china", "overseas"):
        stages[f"{target}_ack"] = runtime._ack_stage(
            {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "ready_status": "unknown",
            }
        )
    receipt_root = tmp_path / "receipts"
    runtime._write_receipt(
        receipt_root,
        "2026-10-27",
        "italy",
        stages,
        [],
        "source budget paused; encrypted PDF conversion failed",
    )
    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27),
        flow.read_receipts(receipt_root),
    )
    italy = next(row for row in report["receipts"] if row["site_id"] == "italy")
    assert italy["failure_point"]["stage"] == "conversion"
    assert "来源采集因请求预算暂停" in italy["failure_point"]["reason"]
    markdown = flow.render_markdown(report)
    assert "正文转换（Markdown）" in markdown
    assert "加密 PDF 无法转换；请求预算暂停（剩余队列 5 项）" in markdown


def test_article_model_limit_is_separate_from_bounded_reuse_and_target_retries(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    site_id = "swiss-association-of-actuaries"
    all_items: dict[str, dict[str, Any]] = {}
    state_articles: dict[str, dict[str, Any]] = {}
    for number in range(runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN + 1):
        raw_sha = hashlib.sha256(f"raw-{number}".encode()).hexdigest()
        markdown = f"AI source evidence {number}"
        categories = [{"key": "AI", "evidence": [markdown]}]
        item = {
            "url": f"https://www.actuaries.ch/docs/research-{number}.pdf",
            "raw_sha256": raw_sha,
            "content_version_id": number + 1,
            "markdown_text_variant_id": number + 100,
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "markdown": markdown,
            "source_site": site_id,
            "source_page_url": "https://www.actuaries.ch/en/download",
            "title": f"AI actuarial research {number}",
            "bilingual_metadata": {
                "zh": {"title": "AI", "summary": "摘要", "category": "AI", "keywords": ["AI"]},
                "en": {"title": "AI", "summary": "summary", "category": "AI", "keywords": ["AI"]},
            },
            "categories": categories,
            "annotation": {"categories": categories},
            "date_facts": {},
            "date_review_status": "reviewed",
            "date_review_unresolved": [],
            "ai_candidate": True,
        }
        all_items[item["url"]] = item
        stage = "hub_verified" if number < runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN else "downloaded"
        state_articles[runtime._file_key(item["url"], raw_sha)] = {
            **item,
            "stage": stage,
            "enrichment": item if stage == "hub_verified" else None,
            "discovery_sites": [site_id],
            "artifact_path": str(tmp_path / f"raw-{number}.pdf"),
        }

    state = {"articles": state_articles, "target_acks": {}, "sites": {}}
    candidate_url = (
        f"https://www.actuaries.ch/docs/research-{runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN}.pdf"
    )
    monkeypatch.setattr(
        runtime,
        "content_hub_read_version",
        lambda url, _sha, _hub: None if url == candidate_url else all_items.get(url),
    )
    prepared: list[int] = []

    def prepare(article, *_args, **_kwargs):
        item = all_items[article["url"]]
        prepared.append(item["content_version_id"])
        return (
            item,
            item["content_version_id"] == runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN + 1,
            item["content_version_id"] == runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN + 1,
        )

    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)

    def target_write(_config, _target, _items, _ready_pending, **_kwargs):
        raise RuntimeError("bounded fixture leaves target retry pending")

    monkeypatch.setattr(runtime, "_stream_target", target_write)
    first = runtime._process_articles(
        site_id,
        state,
        {"state_root": str(tmp_path), "data_root": str(tmp_path)},
        "unused-hub",
        preview=False,
        article_limit=1,
    )
    assert first["reuse_candidate_count"] == runtime.MAX_CHEAP_ARTICLES_PER_SITE_RUN
    assert first["enrichment_candidate_count"] == 0
    assert first["pending_article_count"] == 9
    assert state["article_cursors"][site_id] == runtime._article_identity(
        list(state_articles.values())[runtime.MAX_CHEAP_ARTICLES_PER_SITE_RUN - 1]
    )

    prepared.clear()
    second = runtime._process_articles(
        site_id,
        state,
        {"state_root": str(tmp_path), "data_root": str(tmp_path)},
        "unused-hub",
        preview=False,
        article_limit=1,
    )
    assert second["enrichment_candidate_count"] == 1
    assert second["new_versions"] == 1
    assert runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN + 1 in prepared
    assert second["pending_article_count"] == 8


@pytest.mark.parametrize("mixed_model_and_reuse", [False, True])
def test_retry_cursor_stops_before_first_deferred_scanned_article(
    tmp_path: Path, monkeypatch, mixed_model_and_reuse: bool
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    site_id = "swiss-association-of-actuaries"
    records: list[tuple[str, int, dict[str, Any]]] = []
    for number in range(runtime.MAX_ARTICLE_SCAN_PER_SITE_RUN):
        raw_sha = hashlib.sha256(f"retry-cursor-raw-{number}".encode()).hexdigest()
        markdown = f"AI source evidence for retry record {number}"
        categories = [{"key": "AI", "evidence": [markdown]}]
        url = f"https://www.actuaries.ch/docs/retry-{number:02d}.pdf"
        item = {
            "url": url,
            "raw_sha256": raw_sha,
            "content_version_id": number + 100,
            "markdown_text_variant_id": number + 200,
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "markdown": markdown,
            "source_site": site_id,
            "source_page_url": "https://www.actuaries.ch/en/download",
            "title": f"AI actuarial research {number}",
            "bilingual_metadata": {
                "zh": {"title": "AI", "summary": "摘要", "category": "AI", "keywords": ["AI"]},
                "en": {
                    "title": "AI",
                    "summary": "Summary",
                    "category": "AI",
                    "keywords": ["AI"],
                },
            },
            "categories": categories,
            "annotation": {"categories": categories},
            "date_facts": {},
            "date_review_status": "reviewed",
            "date_review_unresolved": [],
            "ai_candidate": True,
        }
        records.append((runtime._file_key(url, raw_sha), number, item))
    records.sort(key=lambda row: row[0])
    model_urls = {
        item["url"]
        for position, (_, _, item) in enumerate(records)
        if mixed_model_and_reuse and position < 25
    }
    state_articles: dict[str, dict[str, Any]] = {}
    for position, (key, index, item) in enumerate(records):
        reusable = not mixed_model_and_reuse or position >= 25
        state_articles[key] = {
            **item,
            "stage": "hub_verified" if reusable else "downloaded",
            "enrichment": item if reusable else None,
            "discovery_sites": [site_id],
            "artifact_path": str(tmp_path / f"retry-{index}.pdf"),
        }
    record_urls = [item["url"] for _, _, item in records]
    state_path = tmp_path / "state.json"
    state: dict[str, Any] = {
        "schema_version": 1,
        "sites": {},
        "articles": state_articles,
        "target_acks": {},
    }
    runtime._atomic_json(state_path, state)
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: None)
    model_attempts: list[list[str]] = []
    target_attempts: list[dict[str, list[str]]] = []

    def prepare(article, *_args, **_kwargs):
        if article["url"] in model_urls:
            model_attempts[-1].append(article["url"])
            raise RuntimeError("fixture model timeout")
        return article["enrichment"], False, False

    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)

    def target_write(_config, target, items, _ready_pending, **_kwargs):
        target_attempts[-1][target] = [item["url"] for item in items]
        raise RuntimeError("fixture target outage")

    monkeypatch.setattr(runtime, "_stream_target", target_write)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}

    def process_persisted_round() -> dict[str, Any]:
        nonlocal state
        model_attempts.append([])
        target_attempts.append({})
        result = runtime._process_articles(
            site_id,
            state,
            config,
            "unused-hub",
            preview=False,
            article_limit=8,
        )
        state = runtime._load_state(state_path)
        return result

    first = process_persisted_round()
    first_selected = first["reuse_candidate_count"] + first["enrichment_candidate_count"]
    assert first_selected == (
        15 if mixed_model_and_reuse else runtime.MAX_CHEAP_ARTICLES_PER_SITE_RUN
    )
    first_deferred_index = 8 if mixed_model_and_reuse else runtime.MAX_CHEAP_ARTICLES_PER_SITE_RUN
    expected_first_anchor = record_urls[first_deferred_index - 1]
    first_cursor_url = next(
        row["url"]
        for row in state["articles"].values()
        if runtime._article_identity(row) == state["article_cursors"][site_id]
    )
    assert first_cursor_url == expected_first_anchor

    second = process_persisted_round()
    second_target_urls = set(target_attempts[1].get("china", []))
    if mixed_model_and_reuse:
        assert set(model_attempts[0]) == set(record_urls[:8])
        expected_model_urls = set(record_urls[8:16])
        assert set(model_attempts[1]) == expected_model_urls
        assert target_attempts[0]["china"] == record_urls[25:32]
        assert target_attempts[1]["china"] == record_urls[25:32]
        assert second["reuse_candidate_count"] == 7
        assert second["enrichment_candidate_count"] == 8
    else:
        assert target_attempts[0]["china"] == record_urls[:24]
        assert len(target_attempts[0]["china"]) == 24
        assert len(target_attempts[1]["china"]) == 24
        assert set(record_urls[24:32]).issubset(second_target_urls)

    if mixed_model_and_reuse:
        third = process_persisted_round()
        assert third["enrichment_candidate_count"] == 8
        assert set(model_attempts[2]) == set(record_urls[16:24])
        assert target_attempts[2]["china"] == record_urls[25:32]


def test_completed_reuse_cursor_survives_restart_and_rotates_to_new_articles(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    site_id = "swiss-association-of-actuaries"
    state_articles: dict[str, dict[str, Any]] = {}
    records: dict[str, dict[str, Any]] = {}

    def make_item(kind: str, number: int) -> dict[str, Any]:
        raw_sha = hashlib.sha256(f"{kind}-{number}".encode()).hexdigest()
        markdown = f"AI evidence {kind} {number}"
        categories = [{"key": "AI", "evidence": [markdown]}]
        url = f"https://www.actuaries.ch/docs/{kind}-{number}.pdf"
        item = {
            "url": url,
            "raw_sha256": raw_sha,
            "content_version_id": f"{kind}-{number}",
            "markdown_text_variant_id": f"variant-{kind}-{number}",
            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            "markdown": markdown,
            "source_site": site_id,
            "source_page_url": "https://www.actuaries.ch/en/download",
            "title": f"AI actuarial research {kind} {number}",
            "bilingual_metadata": {
                "zh": {
                    "title": "AI 研究",
                    "summary": "摘要",
                    "category": "AI",
                    "keywords": ["AI"],
                },
                "en": {
                    "title": "AI research",
                    "summary": "Summary",
                    "category": "AI",
                    "keywords": ["AI"],
                },
            },
            "categories": categories,
            "annotation": {"categories": categories},
            "date_facts": {},
            "date_review_status": "reviewed",
            "date_review_unresolved": [],
            "ai_candidate": True,
        }
        records[url] = item
        if kind == "old":
            stage = "pending_retry"
            row = {**item, "stage": stage, "last_error": "previous model timeout"}
        elif kind == "reuse":
            stage = "hub_verified"
            row = {**item, "stage": stage, "enrichment": item}
        else:
            stage = "downloaded"
            row = {**item, "stage": stage}
        row["discovery_sites"] = [site_id]
        row["artifact_path"] = str(tmp_path / f"{kind}-{number}.pdf")
        state_articles[f"{ {'old': '00', 'reuse': '10', 'new': '20'}[kind] }-{number:02d}"] = row
        return item

    for number in range(8):
        make_item("old", number)
    for number in range(24):
        make_item("reuse", number)
    for number in range(8):
        make_item("new", number)

    state_path = tmp_path / "state.json"
    runtime._atomic_json(
        state_path,
        {"schema_version": 1, "sites": {}, "articles": state_articles, "target_acks": {}},
    )
    state = runtime._load_state(state_path)
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: None)

    attempted_old: list[str] = []
    attempted_new: list[str] = []

    def prepare(article, *_args, **_kwargs):
        item = records[article["url"]]
        if "old-" in article["url"]:
            attempted_old.append(article["url"])
            raise RuntimeError("fixture model timeout")
        if "new-" in article["url"]:
            attempted_new.append(article["url"])
            return item, True, True
        return item, False, False

    monkeypatch.setattr(runtime, "_prepare_hub_article", prepare)

    def target_write(_config, _target, items, _ready_pending, **_kwargs):
        return {
            "acknowledgements": [
                {
                    "content_version_id": item["content_version_id"],
                    "raw_sha256": item["raw_sha256"],
                    "status": "written",
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                }
                for item in items
            ],
            "ready_status": "succeeded",
            "failures": [],
        }

    monkeypatch.setattr(runtime, "_stream_target", target_write)
    config = {"state_root": str(tmp_path), "data_root": str(tmp_path)}

    first = runtime._process_articles(
        site_id, state, config, "unused-hub", preview=False, article_limit=8
    )
    assert first["reuse_candidate_count"] == 24
    assert first["enrichment_candidate_count"] == 8
    assert len(attempted_old) == 8
    assert len(attempted_new) == 0
    anchor = state["article_cursors"][site_id]
    anchor_article = next(
        row for row in state["articles"].values() if runtime._article_identity(row) == anchor
    )
    assert anchor_article["stage"] == "complete"

    state = runtime._load_state(state_path)
    second = runtime._process_articles(
        site_id, state, config, "unused-hub", preview=False, article_limit=8
    )
    assert second["enrichment_candidate_count"] == 8
    assert second["new_versions"] == 8
    assert len(attempted_new) == 8
    assert len(attempted_old) == 8
    assert all(
        row["stage"] == "pending_retry" and row["last_error"] == "fixture model timeout"
        for row in state["articles"].values()
        if "old-" in row["url"]
    )

    site_cursor = state["article_cursors"][site_id]
    exact_retry_url = next(
        row["url"] for row in state["articles"].values() if "old-0.pdf" in row["url"]
    )
    exact = runtime._process_articles(
        site_id,
        state,
        config,
        "unused-hub",
        preview=False,
        article_limit=1,
        include_url=exact_retry_url,
    )
    assert exact["enrichment_candidate_count"] == 1
    assert state["article_cursors"][site_id] == site_cursor
    assert len(attempted_old) == 9

    state = runtime._load_state(state_path)
    third = runtime._process_articles(
        site_id, state, config, "unused-hub", preview=False, article_limit=8
    )
    assert third["enrichment_candidate_count"] == 8
    assert len(attempted_old) == 17
    assert all(
        row["stage"] == "pending_retry"
        for row in state["articles"].values()
        if "old-" in row["url"]
    )


def test_exact_url_pending_count_stays_site_wide_in_daily_report(
    tmp_path: Path, monkeypatch
) -> None:
    site_id = "cas"
    exact_url = "https://www.casact.org/research/exact.pdf"
    articles: dict[str, dict[str, Any]] = {}
    for number in range(40):
        url = exact_url if number == 0 else f"https://www.casact.org/research/{number}.pdf"
        raw_sha = hashlib.sha256(f"article-{number}".encode()).hexdigest()
        article = {
            "url": url,
            "raw_sha256": raw_sha,
            "stage": "pending_retry",
            "discovery_sites": [site_id],
            "last_error": "previous retry still pending",
        }
        articles[runtime._file_key(url, raw_sha)] = article
    cursor = runtime._article_identity(next(iter(articles.values())))
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: None)
    state = {"articles": articles, "article_cursors": {site_id: cursor}, "target_acks": {}}
    runtime._atomic_json(state_path, state)

    attempted: list[str] = []

    def fail_selected_article(article, *_args, **_kwargs):
        attempted.append(article["url"])
        raise RuntimeError("fixture model timeout")

    monkeypatch.setattr(runtime, "_prepare_hub_article", fail_selected_article)
    config = {"data_root": str(tmp_path), "state_root": str(tmp_path)}

    def run_exact() -> dict[str, Any]:
        return runtime._process_articles(
            site_id,
            state,
            config,
            "unused-hub",
            preview=False,
            article_limit=1,
            include_url=exact_url,
        )

    first = run_exact()
    second = run_exact()
    assert first["candidate_count"] == second["candidate_count"] == 1
    assert first["pending_article_count"] == second["pending_article_count"] == 39
    assert attempted == [exact_url, exact_url]
    assert state["article_cursors"][site_id] == cursor
    assert sum(row["stage"] != "complete" for row in state["articles"].values()) == 40
    other_version = {
        **articles[cursor],
        "raw_sha256": hashlib.sha256(b"another version at this URL").hexdigest(),
        "stage": "downloaded",
        "processing_due": True,
    }
    articles[runtime._article_identity(other_version)] = other_version
    bound = runtime._process_articles(
        site_id,
        state,
        config,
        "unused-hub",
        preview=False,
        include_url=exact_url,
        include_identity=cursor,
        article_limit=1,
    )
    assert bound["candidate_count"] == 1 and bound["pending_article_count"] == 40
    assert other_version["stage"] == "downloaded" and other_version["processing_due"] is True

    flow = runtime._load_flow_module()
    receipt_root = tmp_path / "receipts"

    def write_attempt(summary: dict[str, Any], pending_count: int, error: str | None = None):
        stages = {
            stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES
        }
        for stage in ("new_versions", "enriched", "ai_candidates"):
            stages[stage] = runtime._receipt_stage(
                "partial" if error else "succeeded",
                count=summary.get(stage, 0),
                error=error,
                pending_count=pending_count,
            )
        for target in ("china", "overseas"):
            stages[f"{target}_ack"] = runtime._ack_stage(summary["target"][target])
        return runtime._write_receipt(
            receipt_root,
            "2026-10-27",
            site_id,
            stages,
            [],
            error,
        )

    prior_stages = {
        stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES
    }
    prior_stages["new_versions"] = runtime._receipt_stage("succeeded", count=0, pending_count=38)
    prior_stages["enriched"] = runtime._receipt_stage("succeeded", count=0, pending_count=38)
    for target in ("china", "overseas"):
        prior_stages[f"{target}_ack"] = runtime._ack_stage(
            {"acknowledged": 0, "pending": 0, "failed": 0, "ready_status": "succeeded"}
        )
    runtime._write_receipt(receipt_root, "2026-10-27", site_id, prior_stages, [], None)

    for summary in (first, second):
        error = "; ".join(summary["article_errors"])
        receipt = write_attempt(summary, summary["pending_article_count"], error)
    assert receipt["attempt_count"] == 3
    assert receipt["stages"]["new_versions"]["pending_count"] == 39
    assert receipt["stages"]["enriched"]["pending_count"] == 39

    report = flow.make_report(
        __import__("datetime").date(2026, 10, 27), flow.read_receipts(receipt_root)
    )
    cas = next(row for row in report["site_statuses"] if row["site_id"] == site_id)
    assert cas["pending_article_count"] == 39


def test_streamed_target_command_is_shell_safe_noninteractive_and_supports_sudo(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        runtime,
        "TARGET_WORKER",
        type("WorkerFile", (), {"read_bytes": lambda self: b"worker-code"})(),
    )
    seen: dict[str, object] = {}

    def fake_run(command, *, input, text, capture_output, timeout):
        seen.update(
            {
                "command": command,
                "input": input,
                "text": text,
                "capture_output": capture_output,
                "timeout": timeout,
            }
        )
        return subprocess.CompletedProcess(
            command, 0, '{"target":"china","failures":[],"ready_status":"not_required"}\n', ""
        )

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)
    result = runtime._stream_target(
        {"targets": {"china": {"host": "existing-host", "sudo": True, "container": "ai-api"}}},
        "china",
        [],
        False,
    )
    assert result["target"] == "china"
    command = seen["command"]
    assert command[:9] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    assert command[9] == "existing-host"
    remote_tokens = shlex.split(command[10])
    assert remote_tokens[:5] == ["sudo", "-n", "docker", "exec", "-i"]
    assert remote_tokens[5:7] == ["ai-api", "python"]
    assert remote_tokens[7] == "-c"
    assert "<local-target-worker>" in remote_tokens[8]
    lines = str(seen["input"]).splitlines()
    assert base64.b64decode(lines[0]) == b"worker-code"
    assert json.loads(lines[1])["target"] == "china"
    assert seen["timeout"] == 21600


def test_streamed_target_timeout_uses_existing_worker_failure_path(monkeypatch) -> None:
    monkeypatch.setattr(
        runtime,
        "TARGET_WORKER",
        type("WorkerFile", (), {"read_bytes": lambda self: b"worker-code"})(),
    )
    seen: dict[str, object] = {}

    def fake_run(command, *, input, text, capture_output, timeout):
        seen["command"] = command
        seen["timeout"] = timeout
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)

    with pytest.raises(
        runtime.RuntimeErrorSafe,
        match="china target worker could not complete: TimeoutExpired",
    ):
        runtime._stream_target(
            {"targets": {"china": {"host": "existing-host"}}}, "china", [], False
        )

    assert seen["timeout"] == 21600
    assert "ServerAliveInterval=30" in seen["command"]
    assert "ServerAliveCountMax=3" in seen["command"]


@pytest.mark.parametrize(
    ("reply_text", "returncode", "stderr", "error_text", "error_details"),
    [
        (
            '{"schema_version":1,"error":"database unavailable"}\n',
            2,
            "",
            "database unavailable",
            None,
        ),
        (
            "",
            255,
            "ssh: connect to host configured-china-host port 22: Connection timed out",
            "china target worker returned no JSON result (exit 255)",
            {
                "exit_code": 255,
                "stderr": "ssh: connect to host configured-china-host port 22: Connection timed out",
            },
        ),
    ],
)
def test_target_worker_startup_error_keeps_configured_identity_and_receipt_evidence(
    tmp_path: Path,
    monkeypatch,
    reply_text: str,
    returncode: int,
    stderr: str,
    error_text: str,
    error_details: dict[str, Any] | None,
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    raw = b"target startup failure source bytes"
    url = "https://example.test/target-startup-failure.pdf"
    markdown = "Actuarial AI source text used for target startup failure verification."
    raw_sha = hashlib.sha256(raw).hexdigest()
    artifact = tmp_path / "target-startup-failure.pdf"
    artifact.write_bytes(raw)
    item = {
        "url": url,
        "source_site": "iaa",
        "raw_sha256": raw_sha,
        "content_version_id": 211,
        "markdown_text_variant_id": 311,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "markdown": markdown,
        "bilingual_metadata": {
            language: {
                "title": "AI actuarial source",
                "summary": "Actuarial AI source summary.",
                "category": "AI",
                "keywords": ["actuarial", "AI"],
            }
            for language in ("zh", "en")
        },
        "categories": [{"key": "AI", "evidence": ["Actuarial AI source"]}],
        "date_facts": {},
        "ai_candidate": True,
        "artifact_path": str(artifact),
    }
    key = runtime._file_key(url, raw_sha)
    article = {**item, "site_id": "iaa", "stage": "downloaded", "discovery_sites": ["iaa"]}
    state = {"articles": {key: article}, "target_acks": {}}
    monkeypatch.setattr(
        runtime, "_prepare_hub_article", lambda *_args, **_kwargs: (item, False, False)
    )
    seen_commands: list[list[str]] = []
    real_stream_target = runtime._stream_target

    def target_transport(config, target, items, ready_pending, **kwargs):
        if target == "china":
            return real_stream_target(config, target, items, ready_pending, **kwargs)
        return {
            "target": target,
            "acknowledgements": [
                {
                    "content_version_id": item["content_version_id"],
                    "raw_sha256": item["raw_sha256"],
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                    "status": "written",
                }
            ],
            "failures": [],
            "ready_status": "succeeded",
        }

    def fake_ssh(command, **_kwargs):
        seen_commands.append(command)
        return subprocess.CompletedProcess(command, returncode, reply_text, stderr)

    monkeypatch.setattr(runtime, "_stream_target", target_transport)
    config = {
        "data_root": str(tmp_path),
        "state_root": str(tmp_path),
        "targets": {"china": {"host": "configured-china-host"}},
    }
    with monkeypatch.context() as context:
        context.setattr(runtime.subprocess, "run", fake_ssh)
        summary = runtime._process_articles(
            "iaa", state, config, "unused-hub", preview=False, article_limit=1
        )

    assert len(seen_commands) == 1
    assert summary["target"]["china"]["failed"] == 1
    assert summary["target"]["china"]["acknowledged"] == 0
    assert error_text in summary["target"]["china"]["ready_error"]
    evidence = json.loads(summary["target"]["china"]["ready_evidence"][0])
    expected_evidence = {
        "configured_target": "china",
        "error": error_text,
        "worker_target": None,
    }
    if error_details is not None:
        expected_evidence["error_details"] = error_details
    assert evidence == expected_evidence
    china_ack = runtime._ack_stage(summary["target"]["china"])
    assert china_ack["status"] == "failed"
    assert china_ack["error"] == summary["target"]["china"]["ready_error"]

    flow = runtime._load_flow_module()
    stages = {stage: runtime._receipt_stage("succeeded", count=0) for stage in flow.COUNT_STAGES}
    stages.update(
        {
            "china_ack": china_ack,
            "overseas_ack": runtime._ack_stage(summary["target"]["overseas"]),
        }
    )
    receipt_root = tmp_path / "receipts"
    receipt = runtime._write_receipt(receipt_root, "2026-10-26", "iaa", stages, [], reason=None)
    assert receipt["run_status"] == "failed"
    assert error_text in receipt["reason"]
    assert receipt["stages"]["china_ack"]["ready_evidence"] == [
        summary["target"]["china"]["ready_evidence"][0]
    ]
    report_process = subprocess.run(
        [
            sys.executable,
            str(runtime.FLOW_SCRIPT),
            "report",
            "--date",
            "2026-10-26",
            "--receipts",
            str(receipt_root),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert report_process.returncode == 0, report_process.stderr
    ready_case = next(
        case
        for case in json.loads(report_process.stdout)["failure_cases"]
        if case["site_id"] == "iaa" and case["stage"] == "china_ready"
    )
    assert error_text in ready_case["error"]
    diagnostic_text = ready_case["evidence"][0]
    if diagnostic_text.startswith("ai: "):
        diagnostic_text = diagnostic_text.partition(": ")[2]
    diagnostic = json.loads(diagnostic_text)
    assert diagnostic["configured_target"] == "china"
    if error_details is not None:
        assert diagnostic["error_details"] == error_details


@pytest.mark.parametrize(
    ("site_id", "document_url", "referrer", "title"),
    [
        (
            "cia-research-publications",
            "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?fid=840377&p=840374",
            "https://www.cia-ica.ca/publications/",
            "AI actuarial research paper",
        ),
        (
            "cca",
            "https://www.ccactuaries.org/docs/default-source/papers/evaluating-ai-health-solutions.pdf",
            "https://www.ccactuaries.org/professional-resources/papers",
            "Evaluating AI health solutions research paper",
        ),
        (
            "france",
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=20148&fg=1",
            "https://www.institutdesactuaires.com/article/conferences-1105",
            "The human factor in AI adoption",
        ),
    ],
)
def test_pending_document_priority_preserves_prefix_and_nonpriority_order(
    site_id: str, document_url: str, referrer: str, title: str
) -> None:
    site = runtime.SITES[site_id]
    prefix = [
        {"url": f"https://{site.hosts[0]}/already-visited-{number}", "kind": "page"}
        for number in range(2)
    ]
    nav_before = {"url": f"https://{site.hosts[0]}/research-nav-before", "kind": "page"}
    private = {
        "url": f"https://{site.hosts[0]}/private-files/research.pdf",
        "kind": "document",
        "referrer": referrer,
        "title": title,
    }
    document = {
        "url": document_url,
        "kind": "document",
        "referrer": referrer,
        "title": title,
    }
    nav_after = {"url": f"https://{site.hosts[0]}/research-nav-after", "kind": "page"}
    queue = [*prefix, nav_before, private, document, nav_after]

    runtime._prioritize_pending_documents(site, queue, cursor=len(prefix))

    assert queue[: len(prefix)] == prefix
    assert queue[len(prefix) :] == [document, nav_before, private, nav_after]

    swiss_queue = [*prefix, nav_before, private, document, nav_after]
    original_swiss_queue = list(swiss_queue)
    runtime._prioritize_pending_documents(
        runtime.SITES["swiss-association-of-actuaries"],
        swiss_queue,
        cursor=len(prefix),
    )
    assert swiss_queue == original_swiss_queue


class _PriorityQueueCrawler:
    def __init__(self, page_bodies: dict[str, bytes] | None = None) -> None:
        self.page_bodies = page_bodies or {}
        self.site_attempts = 0
        self.site_budget = 0
        self.calls: list[str] = []

    def begin_site(self, budget: int) -> None:
        self.site_attempts = 0
        self.site_budget = budget

    def _request(self, url: str, **_kwargs):
        self.site_attempts += 1
        self.calls.append(url)
        body = self.page_bodies.get(
            url,
            (
                "<html><body><h1>Research publications</h1><p>"
                + "Verified actuarial research listing. " * 8
                + "</p></body></html>"
            ).encode(),
        )
        return body, {"content-type": "text/html"}, url

    def _download_file(self, url: str, staging_dir: Path, **_kwargs):
        self.site_attempts += 1
        self.calls.append(url)
        raw = b"%PDF-1.7\nverified public research attachment"
        digest = hashlib.sha256(raw).hexdigest()
        staging_dir.mkdir(parents=True, exist_ok=True)
        staging_path = staging_dir / f"{digest}.pdf"
        staging_path.write_bytes(raw)
        return (
            staging_path,
            {"content-type": "application/pdf"},
            url,
            digest,
            len(raw),
        )


def test_france_v2_bootstrap_migrates_v1_queue_and_runs_before_pending_documents(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    site = runtime.SITES["france"]
    prefix = [
        {"url": f"https://www.institutdesactuaires.com/visited/{n}", "kind": "page"}
        for n in range(2)
    ]
    old_paths = [
        "https://www.institutdesactuaires.com/se-documenter/memoire-d-actuariat-38",
        "https://www.institutdesactuaires.com/se-documenter/memoires-38",
        "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=1&fg=1",
    ]
    documents = [
        {
            "url": f"https://www.institutdesactuaires.com/docs/research-{n}.pdf",
            "kind": "document",
            "title": "Mémoire actuariel",
            "referrer": "https://www.institutdesactuaires.com/article/conferences-1105",
        }
        for n in range(5)
    ]
    valid_retry = {
        "url": "https://www.institutdesactuaires.com/article/conferences-1105",
        "kind": "page",
        "attempts": 1,
        "last_error": "kept retry",
    }
    queue = [*prefix, *[{"url": url, "kind": "page"} for url in old_paths], *documents]
    prefix_before = json.loads(json.dumps(prefix))
    documents_before = json.loads(json.dumps(documents))
    site_state = {
        "queue": queue,
        "cursor": len(prefix),
        "visited": [runtime._queue_identity(row) for row in prefix],
        "retry_queue": [
            {"url": old_paths[1], "kind": "page", "attempts": 2},
            valid_retry,
        ],
        "frontier_repair_france_v1": True,
    }
    state = {"articles": {"prior": {"stage": "complete", "url": "https://example.test/a"}}}
    crawler = _PriorityQueueCrawler()

    result = runtime._capture(site, state, crawler, tmp_path / "data", site_state, request_limit=1)

    assert crawler.calls == [site.seeds[0]]
    assert result["request_count"] == 1
    assert site_state["frontier_repair_france_v1"] is True
    assert site_state["frontier_repair_france_v2"] is True
    assert site_state["cursor"] == len(prefix) + 1
    assert site_state["queue"][: len(prefix)] == prefix_before
    assert [
        row["url"]
        for row in site_state["queue"][len(prefix) + 1 : len(prefix) + 1 + len(documents)]
    ] == [row["url"] for row in documents_before]
    assert not set(old_paths).intersection(row["url"] for row in site_state["queue"])
    assert not set(old_paths).intersection(row["url"] for row in site_state.get("retry_queue", []))
    preserved_retry = next(row for row in site_state["queue"] if row["url"] == valid_retry["url"])
    assert preserved_retry["attempts"] == valid_retry["attempts"]
    assert preserved_retry["last_error"] == valid_retry["last_error"]
    assert sum(row["url"] == site.seeds[0] for row in site_state["queue"]) == 1
    assert state["articles"]["prior"]["stage"] == "complete"

    migrated = json.loads(json.dumps(site_state))
    runtime._repair_saved_frontier(site, site_state)
    assert site_state == migrated


@pytest.mark.parametrize("placement", ["queue", "retry", "visited"])
def test_france_v2_migration_promotes_existing_seed_or_skips_visited_seed(
    placement: str,
) -> None:
    site = runtime.SITES["france"]
    current = {"url": site.seeds[0], "kind": "page", "depth": 1}
    already_visited = placement == "visited"
    site_state = {
        "queue": [current] if placement != "retry" else [],
        "cursor": 1 if already_visited else 0,
        "visited": [runtime._queue_identity(current)] if already_visited else [],
        "retry_queue": [current] if placement == "retry" else [],
        "frontier_repair_france_v1": True,
    }

    runtime._repair_saved_frontier(site, site_state)

    assert site_state["frontier_repair_france_v2"] is True
    copies = [*site_state["queue"], *site_state["retry_queue"]]
    assert sum(row["url"] == site.seeds[0] for row in copies) == 1
    if already_visited:
        assert "frontier_priority" not in current
    else:
        assert current["frontier_priority"] == "france_memoirs_v2"
        assert current["depth"] == 0


def test_france_current_memoir_listing_discovers_public_detail_pdf(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    site = runtime.SITES["france"]
    listing_url = site.seeds[0]
    detail_url = f"{listing_url}?id=4846c6057c963bcd1c19c2921023050a"
    document_url = (
        "https://www.institutdesactuaires.com/docs/mem/92120aac7893c2700f17b737734ddad1.pdf"
    )
    listing = (
        '<html><body><h1>Mémoires d’actuariat</h1><a href="?id=4846c6057c963bcd1c19c2921023050a">'
        "Mémoire d’actuariat : intelligence artificielle</a></body></html>"
    ).encode()
    detail = (
        "<html><body><h1>Mémoire d’actuariat</h1><p>"
        + "Recherche actuarielle et intelligence artificielle. " * 6
        + f'<a href="{document_url}">Télécharger le mémoire</a></p></body></html>'
    ).encode()
    crawler = _PriorityQueueCrawler({listing_url: listing, detail_url: detail})
    state = {"articles": {}}
    site_state: dict[str, Any] = {"queue": [], "cursor": 0, "visited": [], "retry_queue": []}

    result = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        request_limit=3,
        initial_frontier=[{"url": listing_url, "kind": "page", "depth": 0}],
    )

    assert crawler.calls == [listing_url, detail_url, document_url]
    assert result["request_count"] == 3
    assert [article["url"] for article in result["downloads"]] == [detail_url, document_url]
    assert site_state["cursor"] == 3


def test_existing_public_document_jumps_over_navigation_and_restarts_without_duplicates(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    site = runtime.SITES["cia-research-publications"]
    document_url = "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?fid=840377&p=840374"
    prefix = [
        {"url": f"https://www.cia-ica.ca/visited-prefix-{number}", "kind": "page"}
        for number in range(2)
    ]
    prefix_identities = {runtime._queue_identity(item) for item in prefix}
    navigation = [
        {
            "url": f"https://www.cia-ica.ca/publications/archive-{number}/",
            "kind": "page",
            "depth": 1,
            "referrer": "https://www.cia-ica.ca/publications/",
            "title": f"Research publications {number}",
        }
        for number in range(100)
    ]
    document = {
        "url": document_url,
        "kind": "document",
        "depth": 1,
        "referrer": "https://www.cia-ica.ca/publications/",
        "title": "AI actuarial research paper",
    }
    retry = {
        "url": "https://www.cia-ica.ca/publications/retry-page/",
        "kind": "page",
        "depth": 1,
        "referrer": "https://www.cia-ica.ca/publications/",
        "title": "Research publications retry",
        "last_error": "previous timeout",
        "attempts": 1,
    }
    queue = [*prefix, *navigation, document]
    site_state = {
        "queue": queue,
        "cursor": len(prefix),
        "visited": sorted(prefix_identities),
        "retry_queue": [retry],
        "frontier_repair_cia-research-publications_v1": True,
    }
    state = {"articles": {}}
    prefix_before = json.loads(json.dumps(queue[: len(prefix)]))
    retry_before = dict(retry)
    first_crawler = _PriorityQueueCrawler()

    first = runtime._capture(
        site,
        state,
        first_crawler,
        tmp_path / "data",
        site_state,
        request_limit=30,
    )

    page_urls = [item["url"] for item in navigation]
    assert first["request_count"] == 30
    assert first["budget_exhausted"] is True
    assert first_crawler.calls == [document_url, *page_urls[:29]]
    assert len(first_crawler.calls) == 30
    assert site_state["cursor"] == len(prefix) + 30
    assert site_state["queue"][: len(prefix)] == prefix_before
    assert prefix_identities.issubset(set(site_state["visited"]))
    retry_after = next(item for item in site_state["queue"] if item["url"] == retry["url"])
    assert retry_after["last_error"] == retry_before["last_error"]
    assert retry_after["attempts"] == retry_before["attempts"]
    assert len(state["articles"]) == 30

    second_crawler = _PriorityQueueCrawler()
    second = runtime._capture(
        site,
        state,
        second_crawler,
        tmp_path / "data",
        site_state,
        request_limit=30,
    )
    assert second["request_count"] == 30
    assert second_crawler.calls == page_urls[29:59]
    assert len(set(first_crawler.calls + second_crawler.calls)) == 60
    assert site_state["cursor"] == len(prefix) + 60
    assert site_state["queue"][: len(prefix)] == prefix_before


def test_ifoa_discovers_one_legacy_attachment_for_both_host_forms(tmp_path, monkeypatch):
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    site = runtime.SITES["ifoa-uk"]
    parent = "https://actuaries.org.uk/qualify/become-an-actuary/actuarial-apprenticeships/"
    apex = "https://actuaries.org.uk/system/files/field/document/careers-guide.pdf"
    www = apex.replace("https://", "https://www.", 1)
    body = (
        f'<html><body><h1>Actuarial apprenticeships</h1><a href="{www}">Careers guide</a>'
        f'<a href="{apex}">Careers guide</a></body></html>'
    ).encode()
    crawler = _PriorityQueueCrawler({parent: body})
    state = {"articles": {}}
    capture = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        {},
        initial_frontier=[{"url": parent, "kind": "page", "depth": 0, "title": ""}],
        request_limit=2,
    )
    assert crawler.calls == [parent, www]
    assert not capture["errors"]
    assert [record["url"] for record in capture["downloads"]] == [www]
    assert capture["downloads"][0]["source_page_url"] == parent


def test_document_discovered_from_page_is_next_and_restart_skips_visited_work(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")
    site = runtime.SITES["cia-research-publications"]
    page_url = "https://www.cia-ica.ca/publications/current/"
    document_url = "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?fid=840377&p=840374"
    navigation_urls = [
        f"https://www.cia-ica.ca/publications/archive-{number}/" for number in range(2)
    ]
    page_body = (
        f'<html><body><h1>Research publications</h1><a href="{document_url}">'
        "AI actuarial research paper</a><p>"
        + "Verified actuarial research. " * 8
        + "</p></body></html>"
    ).encode()
    crawler = _PriorityQueueCrawler({page_url: page_body})
    site_state = {
        "queue": [
            {
                "url": page_url,
                "kind": "page",
                "depth": 1,
                "referrer": "https://www.cia-ica.ca/publications/",
                "title": "Research publications",
            },
            *[
                {
                    "url": url,
                    "kind": "page",
                    "depth": 1,
                    "referrer": page_url,
                    "title": "Research publications archive",
                }
                for url in navigation_urls
            ],
        ],
        "cursor": 0,
        "visited": [],
        "frontier_repair_cia-research-publications_v1": True,
    }
    state = {"articles": {}}

    first = runtime._capture(
        site,
        state,
        crawler,
        tmp_path / "data",
        site_state,
        request_limit=2,
    )
    assert crawler.calls == [page_url, document_url]
    assert first["request_count"] == 2
    assert first["budget_exhausted"] is True
    assert site_state["queue"][site_state["cursor"] :]
    assert [item["url"] for item in site_state["queue"][site_state["cursor"] :]] == navigation_urls

    resumed_crawler = _PriorityQueueCrawler()
    resumed = runtime._capture(
        site,
        state,
        resumed_crawler,
        tmp_path / "data",
        site_state,
        request_limit=2,
    )
    assert resumed_crawler.calls == navigation_urls
    assert resumed["request_count"] == 2
    assert set(crawler.calls).isdisjoint(resumed_crawler.calls)


def test_cached_hub_metadata_uses_primary_category_not_old_ai_candidate_flag(monkeypatch) -> None:
    url = "https://example.test/pricing-secondary-ai.pdf"
    raw_sha = "a" * 64
    markdown = "Pricing research uses AI methods."
    existing = {
        "content_version_id": 51,
        "url": url,
        "raw_sha256": raw_sha,
        "markdown_text_variant_id": 61,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256_kind": "raw_utf8",
        "markdown": markdown,
        "bilingual_metadata": {
            language: {
                "title": "Pricing and AI",
                "summary": "Pricing research uses AI methods.",
                "category": "Pricing",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
        "annotation": {
            "categories": [
                {"key": "Pricing", "evidence": ["Pricing research"]},
                {"key": "AI", "evidence": ["AI methods"]},
            ],
            "source_primary_category": "Pricing",
            "date_facts": {},
            "date_review_status": "complete",
            "date_review_reason": None,
            "date_review_unresolved": [],
            "source_signature": "b" * 64,
            "result_sha256": "c" * 64,
        },
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: existing)
    monkeypatch.setattr(runtime, "_valid_existing_enrichment", lambda _value: True)
    article = {"url": url, "raw_sha256": raw_sha, "ai_candidate": True}

    prepared, _new, _enriched = runtime._prepare_hub_article(
        article, {}, {"data_root": "."}, "unused-hub", False
    )

    assert prepared["categories"] == existing["annotation"]["categories"]
    assert prepared["source_primary_category"] == "Pricing"
    assert prepared["ai_candidate"] is False


def test_cached_hub_legacy_empty_primary_evidence_stays_bound_and_publishable(monkeypatch) -> None:
    url = "https://example.test/legacy-empty-ai-evidence.pdf"
    raw_sha = hashlib.sha256(b"legacy source bytes").hexdigest()
    markdown = "Pricing research applies AI methods."
    categories = [
        {"key": "AI", "evidence": []},
        {"key": "Pricing", "evidence": ["Pricing research"]},
    ]
    date_facts = {
        "publication_date": None,
        "revision_date": None,
        "document_version_date": None,
    }
    annotation = {
        "categories": categories,
        "date_facts": date_facts,
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
    }
    result_sha256 = hashlib.sha256(
        json.dumps(annotation, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    existing = {
        "content_version_id": 81,
        "url": url,
        "raw_sha256": raw_sha,
        "markdown_text_variant_id": 91,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256_kind": "raw_utf8",
        "markdown": markdown,
        "bilingual_metadata": {
            language: {
                "title": "Pricing research",
                "summary": "Pricing research applies AI methods.",
                "category": "AI",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
        "annotation": {
            **annotation,
            "source_primary_category": "AI",
            "source_signature": "a" * 64,
            "result_sha256": result_sha256,
        },
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: existing)

    prepared, new_version, newly_enriched = runtime._prepare_hub_article(
        {"url": url, "raw_sha256": raw_sha, "ai_candidate": False},
        {},
        {"data_root": "."},
        "unused-hub",
        False,
    )

    assert not new_version and not newly_enriched
    assert prepared["categories"] == categories
    assert prepared["ai_candidate"] is True
    assert prepared["legacy_hub_annotation"] is True


def test_cached_hub_category_does_not_rewrite_conflicting_source_primary(monkeypatch) -> None:
    markdown = "AI research methods."
    existing = {
        "content_version_id": 52,
        "url": "https://example.test/conflicting-primary.pdf",
        "raw_sha256": "b" * 64,
        "markdown_text_variant_id": 62,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256_kind": "raw_utf8",
        "markdown": markdown,
        "bilingual_metadata": {
            language: {
                "title": "AI research",
                "summary": "AI research methods.",
                "category": "AI",
                "keywords": ["AI"],
            }
            for language in ("zh", "en")
        },
        "annotation": {
            "categories": [{"key": "AI", "evidence": ["AI research"]}],
            "source_primary_category": "Pricing",
            "date_facts": {},
            "date_review_status": "complete",
            "date_review_reason": None,
            "date_review_unresolved": [],
            "source_signature": "c" * 64,
            "result_sha256": "d" * 64,
        },
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: existing)
    monkeypatch.setattr(runtime, "_valid_existing_enrichment", lambda _value: True)

    prepared, _new, _enriched = runtime._prepare_hub_article(
        {"url": existing["url"], "raw_sha256": existing["raw_sha256"]},
        {},
        {"data_root": "."},
        "unused-hub",
        False,
    )

    assert prepared["categories"][0]["key"] == "AI"
    assert prepared["source_primary_category"] == "Pricing"
    assert prepared["ai_candidate"] is False


def test_pending_historic_any_ai_retry_is_rechecked_and_never_streamed(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    url = "https://example.test/pending-secondary-ai.pdf"
    raw_sha = hashlib.sha256(b"pending source bytes").hexdigest()
    old_pending = {
        "url": url,
        "raw_sha256": raw_sha,
        "content_version_id": 72,
        "markdown_text_variant_id": 82,
        "categories": [
            {"key": "Pricing", "evidence": ["Pricing research"]},
            {"key": "AI", "evidence": ["AI methods"]},
        ],
        "source_primary_category": "Pricing",
        "bilingual_metadata": {
            language: {
                "title": "Pricing and AI",
                "summary": "Pricing research uses AI methods.",
                "category": "Pricing",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
    }
    current = {
        **old_pending,
        "excluded_reason": None,
        "markdown": "Pricing research uses AI methods.",
        "markdown_sha256": "d" * 64,
        "hub_markdown_sha256": "d" * 64,
        "hub_markdown_sha256_kind": "raw_utf8",
        "blob_available": True,
        "annotation": {
            "categories": old_pending["categories"],
            "source_primary_category": "Pricing",
            "date_facts": {},
            "date_review_status": "complete",
            "date_review_reason": None,
            "date_review_unresolved": [],
            "source_signature": "e" * 64,
            "result_sha256": "f" * 64,
        },
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: current)
    monkeypatch.setattr(
        runtime,
        "content_hub_list_ai_versions",
        lambda **_kwargs: {
            "versions": [],
            "has_more": False,
            "eligible_ai_count": 0,
            "missing_blob_ai_count": 0,
            "next_after_version_id": 0,
        },
    )
    monkeypatch.setattr(
        runtime,
        "_stream_target",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not stream")),
    )
    state = {
        "backlog_cursor": 0,
        "pending_target_reconciliation": {"72": old_pending},
        "target_acks": {
            runtime._target_ack_key(target, old_pending): {"status": "acknowledged"}
            for target in ("china", "overseas")
        },
    }

    result = runtime.reconcile_backlog({"data_root": str(tmp_path)}, state, "unused-hub", limit=10)

    assert result["processed"] == 0
    assert state["pending_target_reconciliation"] == {}
    assert state["target_acks"] == {}
    assert state["ineligible_target_reconciliation"]["72"]["reason"].endswith("'Pricing'")


def test_pending_ai_first_legacy_empty_primary_evidence_is_rebound_from_hub(monkeypatch) -> None:
    url = "https://example.test/pending-empty-ai-evidence.pdf"
    raw_sha = hashlib.sha256(b"pending legacy source").hexdigest()
    markdown = "Pricing analysis uses AI methods."
    categories = [
        {"key": "AI", "evidence": []},
        {"key": "Pricing", "evidence": ["Pricing analysis"]},
    ]
    date_facts = {
        "publication_date": None,
        "revision_date": None,
        "document_version_date": None,
    }
    annotation_digest = hashlib.sha256(
        json.dumps(
            {
                "categories": categories,
                "date_facts": date_facts,
                "date_review_status": "complete",
                "date_review_reason": None,
                "date_review_unresolved": [],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    current = {
        "content_version_id": 91,
        "url": url,
        "raw_sha256": raw_sha,
        "markdown_text_variant_id": 101,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "hub_markdown_sha256_kind": "raw_utf8",
        "markdown": markdown,
        "blob_available": True,
        "bilingual_metadata": {
            language: {
                "title": "Pricing analysis",
                "summary": "Pricing analysis uses AI methods.",
                "category": "AI",
                "keywords": ["pricing", "AI"],
            }
            for language in ("zh", "en")
        },
        "annotation": {
            "categories": categories,
            "source_primary_category": "AI",
            "date_facts": date_facts,
            "date_review_status": "complete",
            "date_review_reason": None,
            "date_review_unresolved": [],
            "source_signature": "b" * 64,
            "result_sha256": annotation_digest,
        },
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: current)
    pending = {
        "url": url,
        "raw_sha256": raw_sha,
        "content_version_id": 91,
        "categories": [
            {"key": "Pricing", "evidence": ["stale"]},
            {"key": "AI", "evidence": []},
        ],
        "source_primary_category": "Pricing",
    }

    refreshed, reason = runtime._refresh_pending_target_item(pending, "unused-hub")

    assert reason is None
    assert refreshed is not None
    assert refreshed["categories"] == categories
    assert refreshed["source_primary_category"] == "AI"
    assert refreshed["legacy_hub_annotation"] is True


def test_fresh_ai_backlog_rows_refresh_legacy_annotation_before_target_stream(
    tmp_path: Path, monkeypatch
) -> None:
    from ai_actuarial import local_collection_target_worker as target_worker

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    url = "https://example.test/fresh-legacy-ai-first.pdf"
    raw = b"fresh historical AI-first source bytes"
    raw_sha = hashlib.sha256(raw).hexdigest()
    markdown = "Pricing analysis uses AI methods."
    markdown_sha = hashlib.sha256(markdown.encode()).hexdigest()
    categories = [
        {"key": "AI", "evidence": []},
        {"key": "Pricing", "evidence": ["Pricing analysis"]},
    ]
    date_facts = {
        "publication_date": None,
        "revision_date": None,
        "document_version_date": None,
    }
    annotation = {
        "categories": categories,
        "date_facts": date_facts,
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
    }
    result_sha = target_worker._hash(target_worker._canonical_json(annotation).encode("utf-8"))
    bilingual_metadata = {
        language: {
            "title": "Historical pricing AI article",
            "summary": "Pricing analysis uses AI methods.",
            "category": "AI",
            "keywords": ["pricing", "AI"],
        }
        for language in ("zh", "en")
    }
    source_signature = "b" * 64
    current = {
        "content_version_id": 91,
        "url": url,
        "raw_sha256": raw_sha,
        "markdown_text_variant_id": 101,
        "markdown_sha256": markdown_sha,
        "hub_markdown_sha256": markdown_sha,
        "hub_markdown_sha256_kind": "raw_utf8",
        "markdown": markdown,
        "blob_available": True,
        "bilingual_metadata": bilingual_metadata,
        "annotation": {
            **annotation,
            "source_primary_category": "AI",
            "source_signature": source_signature,
            "result_sha256": result_sha,
        },
    }
    cas_path = runtime._local_cas_path(tmp_path, raw_sha)
    cas_path.parent.mkdir(parents=True, exist_ok=True)
    cas_path.write_bytes(raw)
    fresh_row = {
        "content_version_id": 91,
        "url": url,
        "raw_sha256": raw_sha,
        "cas_relpath": raw_sha,
        "byte_size": len(raw),
        "markdown_text_variant_id": 101,
        "markdown_sha256": markdown_sha,
        "hub_markdown_sha256": markdown_sha,
        "hub_markdown_sha256_kind": "raw_utf8",
        "source_primary_category": "AI",
        "categories": categories,
        "date_facts": date_facts,
        "date_review_status": "complete",
        "date_review_reason": None,
        "date_review_unresolved": [],
        "source_signature": source_signature,
        "result_sha256": result_sha,
        "markdown": markdown,
        "bilingual_metadata": bilingual_metadata,
        "source_site": "iaa",
        "source_page_url": url,
        "content_type": "application/pdf",
        "blob_availability": "present",
    }
    monkeypatch.setattr(runtime, "content_hub_read_version", lambda *_args: current)
    monkeypatch.setattr(
        runtime,
        "content_hub_list_ai_versions",
        lambda **_kwargs: {
            "versions": [fresh_row],
            "has_more": False,
            "eligible_ai_count": 1,
            "missing_blob_ai_count": 0,
            "next_after_version_id": 91,
        },
    )
    monkeypatch.setattr(
        runtime, "content_hub_ai_url_versions", lambda *_args, **_kwargs: {url: [91]}
    )
    streamed = []

    def stream(_config, target, items, _ready_pending, **_kwargs):
        acknowledgements = []
        for item in items:
            assert item["legacy_hub_annotation"] is True
            normalized = target_worker._normalize_item(
                {
                    **item,
                    "raw_bytes_b64": base64.b64encode(raw).decode("ascii"),
                },
                target,
                ["AI", "Pricing", "Other"],
            )
            assert normalized["categories"] == categories
            assert normalized["source_signature"] == source_signature
            streamed.append((target, normalized["content_version_id"]))
            acknowledgements.append(
                {
                    "content_version_id": item["content_version_id"],
                    "raw_sha256": item["raw_sha256"],
                    "status": "written",
                    "metadata_fingerprint": runtime._target_metadata_fingerprint(item),
                }
            )
        return {"acknowledgements": acknowledgements, "ready_status": "succeeded"}

    monkeypatch.setattr(runtime, "_stream_target", stream)
    state = {"backlog_cursor": 0, "target_acks": {}}

    result = runtime.reconcile_backlog({"data_root": str(tmp_path)}, state, "unused-hub", limit=10)

    assert result["processed"] == 1
    assert result["pending_target_reconciliation"] == 0
    assert streamed == [("china", 91), ("overseas", 91)]
    assert state["reconciled_version_ids"] == [91]


def _sync_draft(identity="sync-draft-1"):
    from ai_actuarial import article_interpretations as articles

    messages = [{"role": "user", "content": f"bounded evidence fixture {identity}"}]
    coverage = {"evidence": [{"id": f"E{i}"} for i in range(1, 6)]}
    raw_sha = articles._hash("raw-" + identity)
    markdown_sha = articles._hash("markdown-" + identity)
    return {
        "interpretation_id": identity,
        "file_url": f"https://example.test/{identity}.pdf",
        "raw_sha256": raw_sha,
        "markdown_sha256": markdown_sha,
        "content_key": articles._hash(raw_sha + markdown_sha),
        "source_key": "cas",
        "input_fingerprint": articles._hash(
            articles._json({"messages": messages, "coverage": coverage})
        ),
        "prompt_version": articles.PROMPT_VERSION,
        "status": "ready",
        "title_zh": "研究方法与应用边界",
        "body_markdown_zh": "## 研究解读\n\n依据原文证据形成的说明。",
        "coverage": coverage,
        "messages": messages,
        "references": {"authors": [], "evidence": coverage["evidence"]},
    }


def test_article_interpretations_cli_help_contract(capsys):
    with pytest.raises(SystemExit) as exit_info:
        runtime.main(["article-interpretations", "--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    assert "--sync-only" in output
    assert "--retry-id" in output
    assert "--file-url" in output
    assert "--limit" in output
    assert "--json" in output


@pytest.mark.parametrize(
    "mode_args",
    [
        ["--sync-only", "--file-url", "https://example.test/current.pdf"],
        ["--retry-id", "saved-draft", "--file-url", "https://example.test/current.pdf"],
    ],
    ids=["sync-only", "retry-id"],
)
def test_article_interpretations_cli_file_url_is_mutually_exclusive(mode_args):
    with pytest.raises(SystemExit) as exit_info:
        runtime.build_parser().parse_args(["article-interpretations", *mode_args])
    assert exit_info.value.code == 2


@pytest.mark.parametrize(
    "file_url",
    [
        "",
        "not-a-url",
        "http://example.test/current.pdf",
        "https://user:pass@example.test/current.pdf",
    ],
    ids=["empty", "malformed", "http", "userinfo"],
)
def test_local_article_interpretations_reject_invalid_manual_file_url(file_url):
    with pytest.raises(runtime.RuntimeErrorSafe, match="article_interpretation_file_url_invalid"):
        runtime.run_local_article_interpretations({}, file_url=file_url)


def test_article_interpretations_manual_file_url_cli_json(monkeypatch, capsys):
    url = "https://example.test/current.pdf"
    stream_calls = []
    sync_calls = []

    class Generator:
        runtime = SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")

    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: {
            "schema_version": 1,
            "data_root": "fixture-data",
            "targets": {},
            "article_interpretation": {
                "backend": "codex-cli",
                "model": "gpt-6-luna",
                "reasoning_effort": "high",
            },
        },
    )
    from ai_actuarial import article_interpretations as articles

    monkeypatch.setattr(articles, "create_codex_article_generator", lambda _config: Generator())

    def stream(_config, **kwargs):
        stream_calls.append(kwargs)
        return {
            "status": "complete",
            "generation": {
                "status": "complete",
                "receipt_type": "manual",
                "outer_attempts": 1,
                "slots": [{"interpretation_id": "manual-fixture", "status": "ready"}],
            },
            "english_translation": {
                "status": "complete",
                "slots": [{"interpretation_id": "manual-fixture", "status": "ready"}],
            },
            "locale_settings": {
                "english_translation_enabled": True,
                "english_proxy_enabled": False,
            },
        }

    monkeypatch.setattr(runtime, "_run_article_interpretation_stream", stream)

    def sync(_config, **kwargs):
        sync_calls.append(kwargs)
        return {
            "status": "complete",
            "all_targets_acknowledged": True,
            "more_pending": False,
            "issues": [],
        }

    monkeypatch.setattr(
        runtime,
        "_sync_saved_remote_article_interpretations",
        sync,
    )

    exit_code = runtime.main(
        ["article-interpretations", "--file-url", url, "--json", "--config", "fixture.json"]
    )
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert stream_calls[0]["file_url"] == url
    assert sync_calls[0]["interpretation_id"] == "manual-fixture"
    assert result["status"] == "complete"
    assert result["generation"]["receipt_type"] == "manual"
    assert result["generation"]["outer_attempts"] == 1
    assert result["english_translation"]["status"] == "complete"
    assert result["locale_settings"]["english_translation_enabled"] is True


def test_local_article_interpretations_failed_manual_skips_sync():
    class Generator:
        runtime = SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")

    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        file_url="https://example.test/current.pdf",
        stream_function=lambda *_args, **_kwargs: {
            "status": "failed",
            "generation": {"status": "failed", "slots": []},
        },
        sync_function=lambda *_args, **_kwargs: pytest.fail(
            "an unsuccessful manual generation must not scan or sync saved drafts"
        ),
    )

    assert result["status"] == "failed"
    assert result["sync"]["status"] == "no_candidates"
    assert result["sync"]["drafts"] == []


def test_article_interpretations_cli_json_rejects_invalid_file_url(monkeypatch, capsys):
    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: pytest.fail("invalid URL must be rejected before loading the runtime config"),
    )
    exit_code = runtime.main(
        ["article-interpretations", "--file-url", "http://example.test/current.pdf", "--json"]
    )
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 2
    assert result["error"].endswith("article_interpretation_file_url_invalid")


def test_article_interpretation_stream_wrapper_forwards_file_url(monkeypatch):
    received = []

    async def stream(_config, **kwargs):
        received.append(kwargs)
        return {"status": "complete"}

    monkeypatch.setattr(runtime, "_run_article_interpretation_stream_async", stream)
    url = "https://example.test/current.pdf"

    result = runtime._run_article_interpretation_stream(
        {}, generator=object(), round_key="2026-11-02", file_url=url
    )

    assert result["status"] == "complete"
    assert received[0]["file_url"] == url
    assert received[0]["retry_id"] is None


@pytest.mark.parametrize("prompt_count", [0, 1], ids=["no-new-prompt", "new-prompt"])
def test_manual_file_url_sync_requires_current_generation_prompt(
    monkeypatch, tmp_path: Path, prompt_count
):
    worker_script = tmp_path / "worker.py"
    worker_script.write_text("print('fixture')", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture-host"], {"timeout_seconds": 60}),
    )
    prompt = {
        "schema_version": 1,
        "event": "prompt",
        "stage": "generation",
        "request_id": "c" * 32,
        "timeout_seconds": 30,
        "messages": [{"role": "user", "content": "fixture"}],
    }
    complete = {
        "schema_version": 1,
        "event": "complete",
        "route": {"backend": "codex-cli"},
        "locale_settings": {
            "english_translation_enabled": False,
            "english_proxy_enabled": False,
        },
        "generation": {
            "status": "complete",
            "outer_attempts": 7,
            "slots": [{"interpretation_id": "historic-ready", "status": "ready"}],
        },
    }
    events = ([prompt] if prompt_count else []) + [complete]

    class Writer:
        def __init__(self):
            self.data = bytearray()
            self.closed = False

        def write(self, value):
            self.data.extend(value)

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    class Reader:
        def __init__(self):
            self.lines = [json.dumps(event).encode("utf-8") + b"\n" for event in events]

        async def readline(self):
            return self.lines.pop(0)

    class Process:
        pid = 4010
        returncode = 0

        def __init__(self):
            self.stdin = Writer()
            self.stdout = Reader()

        async def wait(self):
            return self.returncode

    process = Process()

    async def create_process(*_args, **_kwargs):
        return process

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", create_process)

    class Generator:
        runtime = SimpleNamespace(
            backend="codex-cli",
            model="gpt-6-luna",
            reasoning_effort="high",
            receipt_metadata=lambda: {"backend": "codex-cli"},
        )

        async def generate(self, _messages, *, deadline):
            return "fixture result"

    sync_calls = []

    def sync(_config, **kwargs):
        sync_calls.append(kwargs)
        return {
            "schema_version": 1,
            "status": "complete",
            "all_targets_acknowledged": True,
            "more_pending": False,
            "drafts": [],
            "issues": [],
            "generation_calls": 0,
        }

    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        round_key="manual-attempt-fixture",
        file_url="https://example.test/current.pdf",
        sync_function=sync,
    )

    assert result["generation"]["outer_attempts"] == prompt_count
    assert result["generation"]["cumulative_outer_attempts"] == 7
    assert result["outer_attempts"] == prompt_count
    if prompt_count:
        assert [call["interpretation_id"] for call in sync_calls] == ["historic-ready"]
    else:
        assert sync_calls == []
        assert result["sync"]["status"] == "no_candidates"


def test_article_interpretations_sync_only_cli_json_skips_codex(monkeypatch, capsys):
    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: {"schema_version": 1, "data_root": "fixture-data", "targets": {}},
    )
    monkeypatch.setattr(
        runtime,
        "_sync_saved_remote_article_interpretations",
        lambda *_args, **_kwargs: {
            "schema_version": 1,
            "status": "no_candidates",
            "all_targets_acknowledged": False,
            "drafts": [],
            "issues": [],
            "generation_calls": 0,
        },
    )
    from ai_actuarial import article_interpretations as articles

    monkeypatch.setattr(
        articles,
        "create_codex_article_generator",
        lambda *_args: pytest.fail("sync-only must never resolve or invoke Codex"),
    )

    exit_code = runtime.main(
        ["article-interpretations", "--sync-only", "--json", "--config", "fixture.json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "no_candidates"
    assert payload["generation_calls"] == 0
    assert payload["generation"]["outer_attempts"] == 0
    assert payload["internal_provider_requests"] is None


@pytest.mark.parametrize(
    "status,expected_exit",
    [("complete", 0), ("no_candidates", 0), ("partial", 3), ("stopped", 3), ("failed", 2)],
)
def test_article_interpretations_cli_exit_contract(monkeypatch, capsys, status, expected_exit):
    monkeypatch.setattr(
        runtime,
        "_run_article_interpretations_command",
        lambda _args: {"schema_version": 1, "status": status},
    )
    assert runtime.main(["article-interpretations", "--json"]) == expected_exit
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_article_interpretations_cli_requires_explicit_codex_route(monkeypatch, capsys):
    monkeypatch.setattr(
        runtime,
        "_load_config",
        lambda _path: {"schema_version": 1, "data_root": "fixture-data", "targets": {}},
    )
    exit_code = runtime.main(["article-interpretations", "--json", "--config", "fixture.json"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert output["error"].endswith("article_interpretation_codex_route_missing")


def test_interpretation_ack_reply_uses_payload_target_not_ssh_destination(monkeypatch, tmp_path):
    worker_script = tmp_path / "worker.py"
    worker_script.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture"], {"timeout_seconds": 30}),
    )
    response = {"schema_version": 1, "target": "overseas", "status": "unknown"}
    monkeypatch.setattr(
        runtime.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(response)),
    )

    result = runtime._invoke_article_interpretation_target_worker(
        {},
        "china",
        {
            "schema_version": 1,
            "operation": "record_article_interpretation_target_ack",
            "target": "overseas",
        },
    )

    assert result == response


def test_remote_article_sync_preserves_candidate_conflict_target_and_locale():
    issue = {
        "interpretation_id": "fixture-interpretation",
        "status": "conflict",
        "target": "overseas",
        "locale": "zh",
        "error": "target_locale_ack_projection_conflict",
    }

    def invoke(_config, target, payload):
        assert target == "china"
        assert payload["operation"] == "list_article_interpretation_sync_candidates"
        return {
            "schema_version": 1,
            "operation": payload["operation"],
            "target": "china",
            "status": "partial",
            "drafts": [],
            "issues": [issue],
            "more_pending": False,
        }

    result = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)

    assert result["status"] == "partial"
    assert result["issues"] == [issue]
    assert result["all_targets_acknowledged"] is False


def test_remote_article_sync_empty_complete_scan_is_acknowledged():
    def invoke(_config, target, payload):
        assert target == "china"
        assert payload["operation"] == "list_article_interpretation_sync_candidates"
        assert "interpretation_id" not in payload
        return {
            "schema_version": 1,
            "operation": payload["operation"],
            "target": "china",
            "status": "no_candidates",
            "drafts": [],
            "issues": [],
            "more_pending": False,
        }

    result = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)

    assert result["status"] == "complete"
    assert result["all_targets_acknowledged"] is True
    assert result["drafts"] == []


def test_remote_article_sync_requests_only_the_manual_interpretation_id():
    requests = []
    interpretation_id = "manual-ready"

    def invoke(_config, target, payload):
        assert target == "china"
        requests.append(payload)
        return {
            "schema_version": 1,
            "operation": payload["operation"],
            "target": "china",
            "status": "no_candidates",
            "drafts": [],
            "issues": [],
            "more_pending": False,
        }

    result = runtime._sync_saved_remote_article_interpretations(
        {}, interpretation_id=interpretation_id, invoke=invoke
    )

    assert result["status"] == "complete"
    assert requests[0]["interpretation_id"] == interpretation_id


def test_remote_article_sync_manual_candidate_lookup_error_is_not_acknowledged():
    issue = {
        "interpretation_id": "missing-manual-ready",
        "status": "failed",
        "error": "sync_candidate_interpretation_not_found",
    }

    def invoke(_config, target, payload):
        assert target == "china"
        assert payload["interpretation_id"] == issue["interpretation_id"]
        return {
            "schema_version": 1,
            "operation": payload["operation"],
            "target": "china",
            "status": "partial",
            "drafts": [],
            "issues": [issue],
            "more_pending": False,
        }

    result = runtime._sync_saved_remote_article_interpretations(
        {}, interpretation_id=issue["interpretation_id"], invoke=invoke
    )

    assert result["status"] == "partial"
    assert result["all_targets_acknowledged"] is False
    assert result["issues"] == [issue]


def test_local_article_interpretations_no_candidate_and_sync_only_never_generate():
    result = runtime.run_local_article_interpretations(
        {},
        sync_only=True,
        sync_function=lambda *_args, **_kwargs: {
            "schema_version": 1,
            "status": "no_candidates",
            "all_targets_acknowledged": False,
            "drafts": [],
            "issues": [],
            "generation_calls": 0,
        },
    )
    assert result["status"] == "no_candidates"
    assert result["generation_calls"] == 0
    assert result["generation"]["outer_attempts"] == 0
    assert result["internal_provider_requests"] is None


def test_local_article_interpretations_rerun_with_acked_draft_is_complete():
    class Generator:
        runtime = SimpleNamespace(
            receipt_metadata=lambda: {
                "backend": "codex-cli",
                "requested_model": "gpt-6-luna",
                "effective_model": "unreported",
                "requested_reasoning_effort": "high",
                "effective_reasoning_effort": "unreported",
                "internal_provider_requests": "unknown/unmetered",
            }
        )

    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        round_key="2026-11-02",
        stream_function=lambda *_args, **_kwargs: {
            "status": "complete",
            "generation": {
                "status": "complete",
                "outer_attempts": 1,
                "slots": [{"interpretation_id": "already-synced", "status": "ready"}],
            },
            "locale_settings": {
                "english_translation_enabled": False,
                "english_proxy_enabled": False,
            },
        },
        sync_function=lambda *_args, **_kwargs: {
            "schema_version": 1,
            "status": "no_candidates",
            "all_targets_acknowledged": True,
            "more_pending": False,
            "drafts": [],
            "issues": [],
            "generation_calls": 0,
        },
    )

    assert result["status"] == "complete"
    assert result["generation"]["status"] == "complete"
    assert result["sync"]["status"] == "no_candidates"


@pytest.mark.parametrize(
    "sync_overrides",
    [
        {"all_targets_acknowledged": False, "issues": []},
        {"issues": []},
        {"all_targets_acknowledged": True, "issues": [{"status": "conflict"}]},
    ],
)
def test_ready_rerun_with_no_candidates_requires_complete_ack_evidence(sync_overrides):
    class Generator:
        runtime = SimpleNamespace(receipt_metadata=lambda: {"backend": "codex-cli"})

    sync = {
        "schema_version": 1,
        "status": "no_candidates",
        "more_pending": False,
        "drafts": [],
        "generation_calls": 0,
        **sync_overrides,
    }
    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        round_key="2026-11-02",
        stream_function=lambda *_args, **_kwargs: {
            "status": "complete",
            "generation": {
                "status": "complete",
                "outer_attempts": 1,
                "slots": [{"interpretation_id": "already-synced", "status": "ready"}],
            },
            "locale_settings": {
                "english_translation_enabled": False,
                "english_proxy_enabled": False,
            },
        },
        sync_function=lambda *_args, **_kwargs: sync,
    )

    assert result["status"] == "partial"


def test_local_article_interpretations_failure_is_not_reported_as_success():
    class Route:
        def receipt_metadata(self):
            return {
                "backend": "codex-cli",
                "requested_model": "gpt-6-luna",
                "effective_model": "unreported",
                "requested_reasoning_effort": "high",
                "effective_reasoning_effort": "unreported",
                "internal_provider_requests": "unknown/unmetered",
            }

    class Generator:
        runtime = Route()

    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        round_key="2026-11-02",
        stream_function=lambda *_args, **_kwargs: {
            "status": "authentication",
            "error": "local_generator_unavailable",
        },
        sync_function=lambda *_args, **_kwargs: {
            "schema_version": 1,
            "status": "no_candidates",
            "all_targets_acknowledged": False,
            "drafts": [],
            "issues": [],
        },
    )
    assert result["status"] == "failed"
    assert result["generation"]["status"] == "authentication"
    assert result["internal_provider_requests"] == "unknown/unmetered"


@pytest.mark.parametrize(
    "english_slot_status,expected_status",
    [("failed", "partial"), ("ready", "complete")],
)
def test_local_article_interpretations_english_slot_status_is_reflected(
    english_slot_status, expected_status
):
    class Route:
        def receipt_metadata(self):
            return {
                "backend": "codex-cli",
                "requested_model": "gpt-6-luna",
                "effective_model": "unreported",
                "requested_reasoning_effort": "high",
                "effective_reasoning_effort": "unreported",
                "internal_provider_requests": "unknown/unmetered",
            }

    class Generator:
        runtime = Route()

    result = runtime.run_local_article_interpretations(
        {},
        generator=Generator(),
        round_key="2026-11-02",
        stream_function=lambda *_args, **_kwargs: {
            "status": "complete",
            "generation": {
                "status": "complete",
                "outer_attempts": 1,
                "slots": [{"interpretation_id": "draft-1", "status": "ready"}],
            },
            "english_translation": {
                "status": "complete",
                "slots": [{"interpretation_id": "draft-1", "status": english_slot_status}],
            },
            "locale_settings": {
                "english_translation_enabled": True,
                "english_proxy_enabled": False,
            },
        },
        sync_function=lambda *_args, **_kwargs: {
            "schema_version": 1,
            "status": "complete",
            "all_targets_acknowledged": True,
            "drafts": [],
            "issues": [],
        },
    )

    assert result["sync"]["status"] == "complete"
    assert result["english_translation"]["slots"][0]["status"] == english_slot_status
    assert result["status"] == expected_status


def test_remote_article_sync_retries_only_the_unacknowledged_target():
    from ai_actuarial.local_collection_target_worker import (
        _interpretation_identity,
        _interpretation_locale_digest,
        _interpretation_reader_fields,
        _interpretation_source_identity,
    )

    draft = _sync_draft("remote-sync-retry")
    draft["english_translation"] = {
        "status": "ready",
        "title_en": "Methods and application boundaries",
        "body_markdown_en": "## Research interpretation\n\nA concise evidence-based explanation.",
    }
    identity = _interpretation_identity(draft)
    source_identity = _interpretation_source_identity(identity, draft)
    locales = {
        locale: {
            "locale_digest": _interpretation_locale_digest(draft, locale),
            "reader_fields": _interpretation_reader_fields(draft, locale),
        }
        for locale in ("zh", "en")
    }
    target_states = {
        target: {
            "zh": {
                "status": "acknowledged",
                "target_status": "verified",
                "source_identity": source_identity,
                "locale_digest": locales["zh"]["locale_digest"],
                "draft_sha256": identity["draft_sha256"],
                "reader_fields": locales["zh"]["reader_fields"],
            },
            "en": {"status": "pending"},
        }
        for target in ("china", "overseas")
    }
    calls = []
    overseas_attempts = 0

    def invoke(_config, target, payload):
        nonlocal overseas_attempts
        operation = payload["operation"]
        if operation == "list_article_interpretation_sync_candidates":
            all_acknowledged = all(
                target_states[target][locale]["status"] == "acknowledged"
                for target in ("china", "overseas")
                for locale in locales
            )
            return {
                "schema_version": 1,
                "operation": operation,
                "target": "china",
                "status": "complete",
                "drafts": (
                    []
                    if all_acknowledged
                    else [
                        {
                            "identity": identity,
                            "source_identity": source_identity,
                            "draft": draft,
                            "locales": locales,
                            "targets": json.loads(json.dumps(target_states)),
                        }
                    ]
                ),
                "issues": [],
                "more_pending": False,
            }
        if operation == "record_article_interpretation_target_ack":
            assert target == "china"
            actual_target = payload["target"]
            locale = payload["locale"]
            target_states[actual_target][locale] = {
                "status": payload["status"],
                "target_status": payload.get("target_status"),
                "error": payload.get("error"),
                "source_identity": source_identity,
                "locale_digest": locales[locale]["locale_digest"],
                "draft_sha256": identity["draft_sha256"],
                "reader_fields": payload.get("reader_fields"),
            }
            return {
                "schema_version": 1,
                "operation": operation,
                "target": actual_target,
                "locale": locale,
                "status": payload["status"],
                "source_identity": source_identity,
                "locale_digest": locales[locale]["locale_digest"],
                "draft_sha256": identity["draft_sha256"],
                **(
                    {"reader_fields": payload["reader_fields"]}
                    if payload["status"] == "acknowledged"
                    else {}
                ),
            }
        if operation == "read_article_interpretation_target":
            assert "draft" not in payload
            assert target == "overseas" and payload["locale"] == "en"
            assert payload["source_identity"] == source_identity
            calls.append((target, "en-readback"))
            if calls.count((target, "en-readback")) == 1:
                return {"error": "readback_unavailable"}
            return {
                **payload,
                "status": "verified",
                "reader_fields": locales["en"]["reader_fields"],
            }
        assert operation == "sync_article_interpretation"
        locale = payload["locale"]
        calls.append((target, locale))
        assert locale == "en"
        if target == "overseas":
            overseas_attempts += 1
            if overseas_attempts == 1:
                return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
        return {
            "target": target,
            "locale": locale,
            "status": "verified" if target == "china" else "already_present",
            "source_identity": source_identity,
            "locale_digest": locales[locale]["locale_digest"],
            "draft_sha256": identity["draft_sha256"],
            "reader_fields": locales[locale]["reader_fields"],
        }

    first = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)
    assert first["status"] == "partial"
    assert first["all_targets_acknowledged"] is False
    assert first["drafts"][0]["targets"]["china"]["locales"]["zh"]["status"] == "acknowledged"
    assert first["drafts"][0]["targets"]["china"]["locales"]["en"]["status"] == "acknowledged"
    assert first["drafts"][0]["targets"]["overseas"]["locales"]["en"]["status"] == "unknown"
    assert calls == [("china", "en"), ("overseas", "en")]

    unavailable = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)
    assert unavailable["drafts"][0]["targets"]["overseas"]["locales"]["en"]["status"] == "unknown"
    assert calls[-1] == ("overseas", "en-readback")
    second = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)
    assert second["status"] == "complete"
    assert second["all_targets_acknowledged"] is True
    assert calls == [
        ("china", "en"),
        ("overseas", "en"),
        ("overseas", "en-readback"),
        ("overseas", "en-readback"),
    ]
    third = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)
    assert third["status"] == "complete"
    assert third["all_targets_acknowledged"] is True
    assert calls == [
        ("china", "en"),
        ("overseas", "en"),
        ("overseas", "en-readback"),
        ("overseas", "en-readback"),
    ]
    cli_result = runtime.run_local_article_interpretations(
        {}, sync_only=True, sync_function=lambda *_args, **_kwargs: second
    )
    cli_fields = cli_result["sync"]["drafts"][0]["targets"]["overseas"]["locales"]["en"][
        "reader_fields"
    ]
    assert cli_fields["locale"] == "en"
    assert cli_fields["title"] == "Methods and application boundaries"
    assert "body" not in cli_fields
    assert cli_result["generation_calls"] == 0


def test_remote_article_sync_writes_chinese_before_english_when_json_keys_are_sorted():
    from ai_actuarial.local_collection_target_worker import (
        _interpretation_identity,
        _interpretation_locale_digest,
        _interpretation_reader_fields,
        _interpretation_source_identity,
    )

    draft = _sync_draft("remote-sync-locale-order")
    draft["english_translation"] = {
        "status": "ready",
        "title_en": "Methods and application boundaries",
        "body_markdown_en": "## Research interpretation\n\nA concise explanation.",
    }
    identity = _interpretation_identity(draft)
    source_identity = _interpretation_source_identity(identity, draft)
    locales = {
        locale: {
            "locale_digest": _interpretation_locale_digest(draft, locale),
            "reader_fields": _interpretation_reader_fields(draft, locale),
        }
        for locale in ("en", "zh")
    }
    calls = []

    def invoke(_config, target, payload):
        operation = payload["operation"]
        if operation == "list_article_interpretation_sync_candidates":
            return {
                "schema_version": 1,
                "operation": operation,
                "target": "china",
                "status": "complete",
                "drafts": [
                    {
                        "identity": identity,
                        "source_identity": source_identity,
                        "draft": draft,
                        "locales": locales,
                        "targets": {"china": {}, "overseas": {}},
                    }
                ],
                "issues": [],
                "more_pending": False,
            }
        locale = payload["locale"]
        target_locale = payload["target"]
        locale_data = locales[locale]
        if operation == "record_article_interpretation_target_ack":
            return {
                "schema_version": 1,
                "operation": operation,
                "target": target_locale,
                "locale": locale,
                "status": payload["status"],
                "source_identity": source_identity,
                "locale_digest": locale_data["locale_digest"],
                "draft_sha256": identity["draft_sha256"],
                **(
                    {"reader_fields": locale_data["reader_fields"]}
                    if payload["status"] == "acknowledged"
                    else {}
                ),
            }
        assert operation == "sync_article_interpretation"
        calls.append((target_locale, locale))
        if target_locale == "overseas" and locale == "en":
            assert ("overseas", "zh") in calls
        return {
            "target": target_locale,
            "locale": locale,
            "status": "verified" if target_locale == "china" else "inserted",
            "source_identity": source_identity,
            "locale_digest": locale_data["locale_digest"],
            "draft_sha256": identity["draft_sha256"],
            "reader_fields": locale_data["reader_fields"],
        }

    result = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)

    assert calls == [("china", "zh"), ("china", "en"), ("overseas", "zh"), ("overseas", "en")]
    assert result["status"] == "complete"
    assert result["all_targets_acknowledged"] is True


@pytest.mark.parametrize(
    "mismatch_kind,expected_error",
    [
        ("identity", "target_ack_locale_identity_mismatch"),
        ("reader_fields", "target_ack_locale_identity_mismatch"),
    ],
)
def test_remote_article_sync_keeps_mismatched_ack_failed(mismatch_kind, expected_error):
    from ai_actuarial.local_collection_target_worker import (
        _interpretation_identity,
        _interpretation_locale_digest,
        _interpretation_reader_fields,
        _interpretation_source_identity,
    )

    draft = _sync_draft("remote-sync-mismatch")
    identity = _interpretation_identity(draft)
    source_identity = _interpretation_source_identity(identity, draft)
    reader_fields = _interpretation_reader_fields(draft, "zh")
    locale_digest = _interpretation_locale_digest(draft, "zh")
    locales = {"zh": {"locale_digest": locale_digest, "reader_fields": reader_fields}}

    def invoke(_config, target, payload):
        operation = payload["operation"]
        if operation == "list_article_interpretation_sync_candidates":
            return {
                "schema_version": 1,
                "operation": operation,
                "target": "china",
                "drafts": [
                    {
                        "identity": identity,
                        "source_identity": source_identity,
                        "draft": draft,
                        "locales": locales,
                        "targets": {
                            "china": {"zh": {"status": "pending"}},
                            "overseas": {"zh": {"status": "pending"}},
                        },
                    }
                ],
                "issues": [],
                "more_pending": False,
            }
        if operation == "record_article_interpretation_target_ack":
            return {
                "schema_version": 1,
                "operation": operation,
                "target": payload["target"],
                "locale": payload["locale"],
                "status": payload["status"],
                "source_identity": source_identity,
                "locale_digest": locale_digest,
                "draft_sha256": identity["draft_sha256"],
                **(
                    {"reader_fields": payload["reader_fields"]}
                    if payload["status"] == "acknowledged"
                    else {}
                ),
            }
        returned_source_identity = dict(source_identity)
        returned_fields = reader_fields
        if target == "china" and mismatch_kind == "identity":
            returned_source_identity["markdown_sha256"] = "0" * 64
        elif target == "china" and mismatch_kind == "reader_fields":
            returned_fields = {**reader_fields, "title": "mismatched title"}
        return {
            "target": target,
            "locale": payload["locale"],
            "status": "verified" if target == "china" else "inserted",
            "source_identity": returned_source_identity,
            "locale_digest": locale_digest,
            "draft_sha256": identity["draft_sha256"],
            "reader_fields": returned_fields,
        }

    result = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)
    assert result["status"] == "partial"
    assert result["all_targets_acknowledged"] is False
    assert result["drafts"][0]["targets"]["china"]["locales"]["zh"] == {
        "status": "failed",
        "error": expected_error,
    }
    assert result["drafts"][0]["targets"]["overseas"]["locales"]["zh"]["status"] == "acknowledged"
    assert (
        result["drafts"][0]["targets"]["overseas"]["locales"]["zh"]["reader_fields"]
        == reader_fields
    )


def test_remote_article_sync_does_not_reack_or_write_conflicted_locale():
    from ai_actuarial.local_collection_target_worker import (
        _interpretation_identity,
        _interpretation_locale_digest,
        _interpretation_reader_fields,
        _interpretation_source_identity,
    )

    draft = _sync_draft("remote-sync-projection-conflict")
    identity = _interpretation_identity(draft)
    source_identity = _interpretation_source_identity(identity, draft)
    locales = {
        "zh": {
            "locale_digest": _interpretation_locale_digest(draft, "zh"),
            "reader_fields": _interpretation_reader_fields(draft, "zh"),
        }
    }
    candidate = {
        "identity": identity,
        "source_identity": source_identity,
        "draft": draft,
        "locales": locales,
        "targets": {
            target: {
                "zh": {
                    "status": "conflict",
                    "error": "target_locale_ack_projection_conflict",
                }
            }
            for target in ("china", "overseas")
        },
    }
    operations = []

    def invoke(_config, _target, payload):
        operations.append(payload["operation"])
        if payload["operation"] == "list_article_interpretation_sync_candidates":
            return {
                "schema_version": 1,
                "operation": payload["operation"],
                "target": "china",
                "drafts": [candidate],
                "issues": [],
                "more_pending": False,
            }
        pytest.fail("a conflicted locale must not be re-ACKed or written")

    result = runtime._sync_saved_remote_article_interpretations({}, invoke=invoke)

    assert result["status"] == "partial"
    assert result["all_targets_acknowledged"] is False
    assert operations == ["list_article_interpretation_sync_candidates"]
    for target in ("china", "overseas"):
        assert result["drafts"][0]["targets"][target]["locales"]["zh"] == {
            "status": "failed",
            "error": "target_locale_ack_projection_conflict",
        }


@pytest.mark.parametrize(
    "stream_timeout,request_timeout",
    [(0.05, 10.0), (5.0, 0.02)],
    ids=["stream-deadline-first", "request-timeout-first"],
)
def test_article_interpretation_prompt_uses_earlier_deadline_and_cancels_generation(
    monkeypatch, tmp_path: Path, stream_timeout, request_timeout
):
    import asyncio

    worker_script = tmp_path / "worker.py"
    worker_script.write_text("print('fixture')", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture-host"], {"timeout_seconds": 60}),
    )
    monkeypatch.setattr(
        runtime,
        "ARTICLE_INTERPRETATION_STREAM_TIMEOUT_SECONDS",
        stream_timeout,
    )
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: 100.0))

    request_id = "a" * 32
    prompt = {
        "schema_version": 1,
        "event": "prompt",
        "stage": "generation",
        "request_id": request_id,
        "timeout_seconds": request_timeout,
        "messages": [{"role": "user", "content": "fixture"}],
    }
    complete = {
        "schema_version": 1,
        "event": "complete",
        "route": {"backend": "codex-cli"},
        "locale_settings": {
            "english_translation_enabled": False,
            "english_proxy_enabled": False,
        },
        "generation": {"status": "complete"},
    }

    class Writer:
        def __init__(self):
            self.data = bytearray()
            self.closed = False

        def write(self, value):
            self.data.extend(value)

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    class Reader:
        def __init__(self):
            self.lines = [
                json.dumps(prompt).encode("utf-8") + b"\n",
                json.dumps(complete).encode("utf-8") + b"\n",
            ]

        async def readline(self):
            return self.lines.pop(0)

    class Process:
        pid = 4003
        returncode = 0

        def __init__(self):
            self.stdin = Writer()
            self.stdout = Reader()

        async def wait(self):
            return self.returncode

    process = Process()

    async def create_process(*_args, **_kwargs):
        return process

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", create_process)
    received_deadlines = []
    cancelled = []

    class Generator:
        runtime = SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")

        async def generate(self, _messages, *, deadline):
            received_deadlines.append(deadline)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

    result = asyncio.run(
        runtime._run_article_interpretation_stream_async(
            {"targets": {"china": {"timeout_seconds": 60}}},
            generator=Generator(),
            round_key="deadline-fixture",
        )
    )

    expected_deadline = 100.0 + min(stream_timeout, request_timeout)
    assert received_deadlines == [pytest.approx(expected_deadline)]
    assert cancelled == [True]
    assert result["status"] == "complete"
    response_lines = process.stdin.data.decode("utf-8").splitlines()
    provider_error = json.loads(response_lines[-1])
    assert provider_error == {
        "schema_version": 1,
        "event": "provider_error",
        "request_id": request_id,
        "kind": "timeout",
    }


def test_article_interpretation_stream_missing_target_timeout_uses_round_default(
    monkeypatch, tmp_path: Path
):
    import asyncio

    worker_script = tmp_path / "worker.py"
    worker_script.write_text("print('fixture')", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture"], {}),
    )
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: 100.0))
    prompt = {
        "schema_version": 1,
        "event": "prompt",
        "stage": "generation",
        "request_id": "b" * 32,
        "timeout_seconds": 240.0,
        "messages": [{"role": "user", "content": "fixture"}],
    }
    complete = {
        "schema_version": 1,
        "event": "complete",
        "route": {"backend": "codex-cli"},
        "locale_settings": {
            "english_translation_enabled": False,
            "english_proxy_enabled": False,
        },
        "generation": {"status": "complete"},
    }

    class Writer:
        def __init__(self):
            self.closed = False

        def write(self, _value):
            return None

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    class Reader:
        def __init__(self):
            self.lines = [
                json.dumps(prompt).encode("utf-8") + b"\n",
                json.dumps(complete).encode("utf-8") + b"\n",
            ]

        async def readline(self):
            return self.lines.pop(0)

    class Process:
        pid = 4004
        returncode = 0

        def __init__(self):
            self.stdin = Writer()
            self.stdout = Reader()

        async def wait(self):
            return self.returncode

    async def create_process(*_args, **_kwargs):
        return Process()

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", create_process)
    received_deadlines = []

    class Generator:
        runtime = SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")

        async def generate(self, _messages, *, deadline):
            received_deadlines.append(deadline)
            return "fixture result"

    result = asyncio.run(
        runtime._run_article_interpretation_stream_async(
            {"targets": {"china": {}}},
            generator=Generator(),
            round_key="timeout-default-fixture",
        )
    )

    assert received_deadlines == [pytest.approx(340.0)]
    assert result["status"] == "complete"


@pytest.mark.parametrize(
    "file_url",
    [None, "https://example.test/current.pdf"],
    ids=["daily-compatible", "manual"],
)
def test_article_interpretation_ssh_stream_cancellation_reaps_worker_tree(
    monkeypatch, tmp_path: Path, file_url
):
    import asyncio

    worker_script = tmp_path / "worker.py"
    worker_script.write_text("print('fixture')", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture-host"], {"timeout_seconds": 60}),
    )
    started = asyncio.Event()
    cleanup_calls = []

    class FakeWriter:
        def __init__(self):
            self.data = bytearray()
            self.closed = False

        def write(self, value):
            self.data.extend(value)

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    class FakeReader:
        async def readline(self):
            started.set()
            await asyncio.Event().wait()

    class FakeProcess:
        pid = 4001
        returncode = None

        def __init__(self):
            self.stdin = FakeWriter()
            self.stdout = FakeReader()

        async def wait(self):
            return self.returncode

    process = FakeProcess()
    created = []
    generator = SimpleNamespace(
        runtime=SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")
    )

    async def create_process(*args, **options):
        created.append((args, options))
        return process

    async def terminate(value):
        cleanup_calls.append(value.pid)
        value.returncode = -1

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(runtime, "_terminate_article_interpretation_stream", terminate)

    async def cancel_stream():
        stream_args = {"generator": generator, "round_key": "2026-11-02"}
        if file_url is not None:
            stream_args["file_url"] = file_url
        task = asyncio.create_task(
            runtime._run_article_interpretation_stream_async(
                {"targets": {"china": {"timeout_seconds": 60}}},
                **stream_args,
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_stream())
    assert cleanup_calls == [process.pid]
    assert process.stdin.closed is True
    assert created[0][0] == ("ssh", "fixture-host")
    assert created[0][1]["stderr"] is asyncio.subprocess.DEVNULL
    initial_input = process.stdin.data.decode("utf-8").splitlines()
    assert len(initial_input) == 2
    request = json.loads(initial_input[1])
    assert request["operation"] == "run_article_interpretation_stream"
    assert request.get("file_url") == file_url
    if file_url is None:
        assert "file_url" not in request
    assert "credential" not in json.dumps(request).lower()


@pytest.mark.parametrize(
    "line",
    [
        b"not-json\n",
        b'{"schema_version":1,"event":"unrecognized"}\n',
        b"x" * (runtime.ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES + 1),
    ],
    ids=["malformed", "unknown-event", "oversize"],
)
def test_article_interpretation_ssh_stream_rejects_bad_worker_events(
    monkeypatch, tmp_path: Path, line
):
    import asyncio

    worker_script = tmp_path / "worker.py"
    worker_script.write_text("print('fixture')", encoding="utf-8")
    monkeypatch.setattr(runtime, "TARGET_WORKER", worker_script)
    monkeypatch.setattr(
        runtime,
        "_article_interpretation_target_command",
        lambda *_args: (["ssh", "fixture-host"], {"timeout_seconds": 60}),
    )
    cleanup_calls = []

    class Writer:
        def __init__(self):
            self.closed = False

        def write(self, _value):
            pass

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            pass

    class Reader:
        async def readline(self):
            return line

    class Process:
        pid = 4002
        returncode = None
        stdin = Writer()
        stdout = Reader()

    process = Process()
    generator = SimpleNamespace(
        runtime=SimpleNamespace(backend="codex-cli", model="gpt-6-luna", reasoning_effort="high")
    )

    async def create_process(*_args, **_kwargs):
        return process

    async def terminate(value):
        cleanup_calls.append(value.pid)
        value.returncode = -1

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(runtime, "_terminate_article_interpretation_stream", terminate)
    with pytest.raises(runtime.RuntimeErrorSafe):
        asyncio.run(
            runtime._run_article_interpretation_stream_async(
                {"targets": {"china": {"timeout_seconds": 60}}},
                generator=generator,
                round_key="2026-11-02",
            )
        )
    assert cleanup_calls == [process.pid]
    assert process.stdin.closed is True


def test_india_capture_reuses_saved_www_pdf_when_page_rediscovers_it(tmp_path, monkeypatch):
    site = runtime.SITES["iai"]
    page_url = "https://www.actuariesindia.org/magazine"
    document_path = "/sites/default/files/actuarial-research-report.pdf"
    document_url = "https://www.actuariesindia.org" + document_path
    listing = (
        f'<main><a href="{document_url}">Actuarial research report</a>'
        f'<a href="{document_path}">Actuarial research report</a></main>'
    )
    crawler = _FixtureCrawler(listing.encode(), [b"%PDF-1.7\nActuarial research report"])
    real_download = crawler._download_file
    response_url = "https://actuariesindia.org/sites/default/files/current-research-report.pdf"

    def download(url, *args, **kwargs):
        crawler.requests.append(url)
        path, headers, _, digest, size = real_download(url, *args, **kwargs)
        return path, headers, response_url, digest, size

    monkeypatch.setattr(crawler, "_download_file", download)
    site_state = {
        "queue": [
            {"url": page_url, "kind": "page", "depth": 0, "referrer": page_url},
            {
                "url": document_url,
                "kind": "document",
                "depth": 1,
                "referrer": page_url,
                "title": "Actuarial research report",
                "attempts": 1,
            },
        ]
    }
    state = {"articles": {}, "sites": {"iai": site_state}}
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime-state.json")

    result = runtime._capture(site, state, crawler, tmp_path / "data", site_state)

    assert crawler.requests == [
        "https://actuariesindia.org/magazine",
        "https://actuariesindia.org" + document_path,
    ]
    assert [row["url"] for row in site_state["queue"]] == [page_url, document_url]
    assert not result["errors"]
    assert [row["url"] for row in result["downloads"]] == [response_url]
