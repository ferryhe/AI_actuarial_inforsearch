import hashlib
import io
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

from ai_actuarial import content_hub as hub
from ai_actuarial import local_collection_runtime as runtime
from ai_actuarial import local_collection_target_worker as worker
from ai_actuarial.api.services.read import (
    get_file_detail,
    get_file_markdown,
    list_files,
    parse_file_list_query,
)
from ai_actuarial.api.services.weekly_updates import (
    generate_weekly_update_summary,
    get_weekly_update_summary_files,
    shadow_weekly_dates,
)
from ai_actuarial.collectors.web_page import WebPageCollector
from ai_actuarial.publication_date_hub import (
    backfill_original_dates,
    date_projection_page,
    register_operator_publication_date,
    register_publication_references,
)
from ai_actuarial.publication_date_site import apply_date_projection, site_file_date_projection
from ai_actuarial.publication_dates import (
    date_decision,
    extract_original_dates,
    operator_publication_decision,
    pending_date_decisions,
    report_date_bindings,
    select_original_date_title,
)
from ai_actuarial.report_material_site import apply_material_projection
from ai_actuarial.report_materials import (
    _pdf_title_proof,
    _title,
    material_projection_page,
    observe_report_page,
    read_report_artifact,
)
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path
from tests.test_report_materials import PAGE, PDF, _database, _schema

URL = "https://www.soa.org/resources/research-reports/2026/ai-defined-contribution-plans/"
TITLE = "Artificial Intelligence and Defined Contribution Plans"


def test_publication_date_prefers_pdf_cover_then_url():
    url = "https://example.org/2026/10/report.pdf"
    proof = extract_original_dates(_cover(TITLE, TITLE, "November 2026"), url, TITLE)
    assert date_decision(proof["evidence"])["publication"]["value"] == "2026-11"
    proof = extract_original_dates(_cover(TITLE, TITLE), url, TITLE)
    assert date_decision(proof["evidence"])["publication"]["value"] == "2026-10"


def test_url_date_precedes_webpage_date():
    url = "https://example.org/2025/10/report/"
    proof = extract_original_dates(_html("<p>Published: November 2026</p>", url=url), url, TITLE)
    assert date_decision(proof["evidence"])["publication"]["value"] == "2025-10"


@pytest.mark.parametrize(
    ("label", "slot", "value", "semantic"),
    [
        ("Publication date", "21-09-2026", "2026-09-21", "publication"),
        ("Date de publication", "21-09-2026", "2026-09-21", "publication"),
        ("Date de publication", "03-04-2026", "2026-04-03", "publication"),
    ],
)
def test_cia_publication_header(label, slot, value, semantic, tmp_path):
    url = "https://www.cia-ica.ca/publications/example/"
    intro = "The paper introduces a long-term capital framework and explains its uses in insurance."
    raw = _html(
        f'<div class="meta-details"><h1>{TITLE}</h1><datetime>{label}: {slot}</datetime>'
        "<p>Version: Current</p><p>Language available: Bilingual</p>"
        '<a data-type="file" href="/download.php?p=1&amp;fid=2">Download publication</a>'
        f'</div><div class="row mb-3"><p>{intro}</p><p>{intro}</p></div>',
        url=url,
    ).replace(f"<h1>{TITLE}</h1>".encode(), b"", 1)
    (fact,) = extract_original_dates(raw, url, TITLE)["evidence"]
    assert (fact["semantic"], fact["value"], fact["excerpt"]) == (
        semantic,
        value,
        f"{label}: {slot}",
    )
    assert fact["location"].endswith("/datetime")
    markdown = runtime._extract_markdown(raw, "text/html", url, tmp_path)
    assert markdown.startswith(f"# {TITLE}\n\n{label}: {slot}")
    assert "Version: Current" in markdown
    assert "Language available: Bilingual" in markdown
    assert "[Download publication](https://www.cia-ica.ca/download.php?p=1&fid=2)" in markdown
    assert markdown.count(intro) == 1


def test_cia_header_preserves_legacy_readable_sections(tmp_path):
    url = "https://www.cia-ica.ca/fr/publications/example/"
    intro = "Cette publication présente un cadre de gestion du capital pour les assureurs."
    section = "Le document décrit les tests de sensibilité, leur portée et l’interprétation des résultats."
    raw = _html(
        f'<div class="meta-details"><h1>{TITLE}</h1><datetime>Date de publication: 21-09-2026</datetime>'
        "<p>Version: En cours</p><p>Langue disponible: Bilingue</p>"
        '<a data-type="file" href="/download?f=2">Télécharger la publication</a></div>'
        f'<div class="row mb-3"><p>{intro}</p><p>{intro}</p></div>'
        f'<div class="row mb-3"><h2>Résultats et recommandations</h2><p>{section}</p></div>'
        '<nav><a href="/menu">Voir la navigation latérale</a></nav>',
        url=url,
    ).replace(f"<h1>{TITLE}</h1>".encode(), b"", 1)
    baseline = WebPageCollector._readable_text(raw.decode(), url)
    assert "Résultats et recommandations" in baseline and section in baseline
    markdown = runtime._extract_markdown(raw, "text/html", url, tmp_path)
    assert markdown.startswith(f"# {TITLE}\n\nDate de publication: 21-09-2026")
    assert "[Télécharger la publication](https://www.cia-ica.ca/download?f=2)" in markdown
    assert markdown.count(intro) == 1
    assert "Résultats et recommandations" in markdown and section in markdown
    assert "Voir la navigation latérale" not in markdown


@pytest.mark.parametrize(
    ("machine", "visible", "expected"),
    [("2026-07-15T12:00:00Z", "07/15/2026", "2026-07-15"), ("2026-07-16", "07/15/2026", None)],
)
def test_cas_article_byline_compares_time_to_machine_value(machine, visible, expected, tmp_path):
    url = "https://www.casact.org/article/example"
    raw = _html(
        f'<div class="node__meta"><time datetime="{machine}">{visible}</time></div>'
        "<p>An article about actuarial modelling, computation and insurance portfolios.</p>",
        url=url,
    )
    dates = date_decision(extract_original_dates(raw, url, TITLE)["evidence"])
    assert dates["publication"].get("value") == expected
    if expected:
        assert dates["publication"]["evidence"][0]["excerpt"] == visible
        assert dates["publication"]["evidence"][0]["value_excerpt"] == machine
        assert visible in runtime._extract_markdown(raw, "text/html", url, tmp_path)
    else:
        assert dates["publication"]["reason"] == "conflicting_dates"


def test_pdf_letter_dated_at_issue_excludes_the_course_date():
    title = "Programma del corso"
    url = "https://www.sia-attuari.it/corsi/Circ_FAC_05_2026.pdf"
    raw = _cover(
        title,
        "Roma, 28 aprile 2026",
        "A tutti gli iscritti",
        "Albo Nazionale Attuari",
        "Prot. n. 010/26",
        "Cari Colleghi",
        "Il corso si terra il 13 maggio 2026.",
        language="it",
    )
    extraction = extract_original_dates(raw, url, title)
    result = date_decision(extraction["evidence"])["publication"]
    assert result["value"] == "2026-04-28"
    assert result["evidence"][0]["excerpt"] == "Roma, 28 aprile 2026"
    for wrong_title, wrong_url in (
        (TITLE, url),
        (title, url.replace("sia-attuari.it", "example.org")),
    ):
        assert not extract_original_dates(raw, wrong_url, wrong_title)["evidence"]


@pytest.mark.parametrize(
    ("title", "lines", "url", "semantic", "value"),
    [
        (
            "Materiale didattico",
            ("Design of Actuarial", "Models and Workflows", "13 Maggio 2026", "The Speaker"),
            "https://www.sia-attuari.it/materiale/Corso_Attuari_FAC_example.pdf",
            "cover",
            "2026-05-13",
        ),
        (
            "Claims Analysis: Appendix C. Technical Methodology",
            (
                "Claims Analysis",
                "Appendix C. Technical Methodology",
                "Version: 3.0",
                "Date: December 16, 2025",
            ),
            "https://forum.casact.org/article/example/attachment/350586.pdf",
            "document_version",
            "2025-12-16",
        ),
        (
            "Explainable AI for Executives in the Insurance Industry",
            (
                "EXPLAINABLE ARTIFICIAL INTELLIGENCE",
                "FOR C-LEVEL EXECUTIVES IN INSURANCE",
                "SEPTEMBER 2024",
                "[Image]",
                "AAE",
                "DISCUSSION",
                "PAPER",
            ),
            "https://actuary.eu/wp-content/uploads/2024/08/AAE-Discussion-Paper-on-XAI-DEF.pdf",
            "publication",
            "2024-09",
        ),
    ],
)
def test_pdf_source_context_keeps_date_semantics_and_precision(title, lines, url, semantic, value):
    proof = extract_original_dates(_cover(title, *lines), url, title)
    dates = date_decision(proof["evidence"])
    assert dates[semantic]["value"] == value
    if semantic != "publication":
        assert dates["publication"]["status"] == "pending"


def test_aae_cover_date_requires_an_equivalent_title_not_an_extra_topic():
    url = "https://actuary.eu/wp-content/uploads/2024/08/AAE-Discussion-Paper-on-XAI-DEF.pdf"
    cover_title = "Explainable Artificial Intelligence for C-Level Executives in Insurance"
    alias = "Explainable AI for Executives in the Insurance Industry"
    unrelated = "Explainable AI for Insurance Executives: A Survey of Fraud Detection Models"
    raw = _cover(
        cover_title,
        "EXPLAINABLE ARTIFICIAL INTELLIGENCE",
        "FOR C-LEVEL EXECUTIVES IN INSURANCE",
        "SEPTEMBER 2024",
        "AAE DISCUSSION PAPER",
    )
    bad = extract_original_dates(raw, url, unrelated)
    assert date_decision(bad["evidence"], bad["reason"])["publication"]["status"] == "pending"
    selected = select_original_date_title(raw, url, [alias, unrelated, cover_title])
    assert unrelated not in selected.get("title_candidates", ())
    assert date_decision(selected["extraction"]["evidence"])["publication"]["value"] == "2024-09"


def test_url_and_cover_dates_take_precedence_over_markdown_dates():
    markdown = {
        "semantic": "publication",
        "value": "2024-01",
        "precision": "month",
        "location": "Markdown character 10",
        "source_format": "markdown",
    }
    url = {
        "semantic": "publication",
        "value": "2026-10",
        "precision": "month",
        "location": "source URL",
    }
    cover = {
        "semantic": "publication",
        "value": "2026-11",
        "precision": "month",
        "location": "page 1, text line 4",
    }
    assert date_decision([markdown, url])["publication"]["value"] == "2026-10"
    assert date_decision([markdown, url, cover])["publication"]["value"] == "2026-11"
    web = {
        "semantic": "publication",
        "value": "2025-09",
        "precision": "month",
        "location": "/html/body/time",
        "source_format": "html",
    }
    assert date_decision([markdown, web])["publication"]["value"] == "2025-09"


def test_operator_publication_date_is_bound_to_original():
    identity = {"version_id": 1, "url": URL, "sha256": "a" * 64}
    event = {"source_version": identity, "operator_publication_date": "2026-01-22"}
    decision = operator_publication_decision(event)
    assert decision["value"] == "2026-01-22"
    assert decision["evidence"][0]["source_version"] == identity
    assert operator_publication_decision({**event, "operator_publication_date": "2026-13"}) is None


def test_registered_date_sync_preserves_first_seen_and_survives_backfill(tmp_path):
    root = tmp_path / "hub"
    hub_db = _database(tmp_path, "registered-date-hub")
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(**options)
    site_root = tmp_path / "site"
    db = postgres_url_for_path(site_root / "db")
    raw = _html("<p>Published: January 2026</p>")
    receipt = hub.ingest_live_article(
        canonical_url=URL,
        source_page_url=URL,
        source_site="soa",
        title=TITLE,
        raw_bytes=raw,
        markdown="# " + TITLE,
        content_type="text/html",
        data_root=root,
        **options,
    )
    with closing(Storage(db, data_root=site_root)) as storage:
        _write_original(storage, URL, raw, receipt, "2026-12-15T12:00:00+00:00")
        before = storage.get_file_with_catalog(URL)["first_seen"]
        before_public = get_file_detail(db_path=db, url=URL)["first_seen"]
        result = register_operator_publication_date(
            root, receipt["content_version_id"], URL, receipt["raw_sha256"], "2026-01-22", **options
        )
        assert result["changed"]
        assert not register_operator_publication_date(
            root, receipt["content_version_id"], URL, receipt["raw_sha256"], "2026-01-22", **options
        )["changed"]
        backfill_original_dates(
            root, version_ids=[receipt["content_version_id"]], apply=True, **options
        )
        # A prior collector can append another automatic event for the same bytes.
        with closing(hub._connect(hub_db)) as connection, connection.cursor() as cursor:
            hub._require_current_schema(cursor, _schema(hub_db))
            cursor.execute(
                "INSERT INTO original_date_events (revision, version_id, payload) "
                "SELECT (SELECT MAX(revision) + 1 FROM original_date_events), version_id, "
                "payload - 'operator_publication_date' FROM original_date_events "
                "WHERE version_id = %s ORDER BY revision DESC LIMIT 1",
                (receipt["content_version_id"],),
            )
            connection.commit()
        apply_date_projection(
            {"schema_version": 1, "target": "china", "events": date_projection_page(0, **options)},
            storage_factory=lambda: Storage(db, data_root=site_root),
        )
        local = storage.get_file_with_catalog(URL)
        assert local["first_seen"] == before
        assert get_file_detail(db_path=db, url=URL)["first_seen"] == before_public
        assert site_file_date_projection(storage, local)["publication"]["value"] == "2026-01-22"


def _html(body, *, url=URL, title=TITLE, head=""):
    return (
        f'<html lang="en"><head><link rel="canonical" href="{url}">{head}</head>'
        f"<body><main><h1>{title}</h1>{body}</main></body></html>"
    ).encode()


def _write_original(
    storage, url, raw, receipt, at, *, title=TITLE, markdown="Fixture body", date=None, bind=True
):
    sha = receipt["raw_sha256"]
    path = storage.data_root / f"{sha}.original"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    mime = "application/pdf" if raw.startswith(b"%PDF-") else "text/html"
    with patch.object(Storage, "now", return_value=at):
        previous = storage.get_file_with_catalog(url)
        storage.upsert_blob(sha, str(path), len(raw), mime)
        storage.upsert_file(
            url,
            sha,
            title,
            "SOA",
            url,
            url.rsplit("/", 1)[-1],
            str(path),
            len(raw),
            mime,
            None,
            None,
            date,
        )
        evidence = (
            {
                "publication_date": {
                    "value": date,
                    "precision": {4: "year", 7: "month", 10: "day"}[len(date)],
                    "semantic": "publication",
                    "evidence": f"Published: {date}",
                }
            }
            if date
            else {}
        )
        storage.upsert_catalog_item(
            {
                "url": url,
                "sha256": sha,
                "title": title,
                "category": "AI",
                "bilingual_metadata": (
                    {
                        "hub_enrichment": {
                            "content_version_id": receipt["content_version_id"],
                            "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
                            "date_facts": evidence,
                        }
                    }
                    if bind
                    else {}
                ),
            },
            pipeline_version="test",
            status="ok",
        )
        storage.update_file_markdown(url, markdown, "test")
        if bind:
            storage.record_hub_file_version(url, receipt["content_version_id"], sha, previous)


WEEK = {"period_start": "2026-11-23T00:00:00Z", "period_end": "2026-11-30T00:00:00Z"}
WEEK_CLOSE = datetime(2026, 12, 1, tzinfo=timezone.utc)
V1_SEEN = "2026-11-25T12:00:00+00:00"
V2_SEEN = "2026-11-27T12:00:00+00:00"


@pytest.fixture
def site_with_dates(tmp_path):
    hub_root = tmp_path / "hub"
    hub_db = _database(tmp_path, "dates-hub")
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(**options)
    site_root = tmp_path / "site"
    db = postgres_url_for_path(site_root / "db")

    def capture(url, day):
        raw = _html(f"<p class='publication-date'>Published: {day}</p>", url=url)
        receipt = hub.ingest_live_article(
            canonical_url=url,
            source_page_url=url,
            source_site="soa",
            title=TITLE,
            raw_bytes=raw,
            markdown=f"# {TITLE}",
            content_type="text/html",
            data_root=hub_root,
            **options,
        )
        return raw, receipt

    def sync(*, after=0, limit=100, pending_after=0):
        return apply_date_projection(
            {
                "schema_version": 1,
                "target": "china",
                "events": date_projection_page(after, **options, limit=limit),
                "pending_after_version": pending_after,
            },
            storage_factory=lambda: Storage(db, data_root=site_root),
        )

    with closing(Storage(db, data_root=site_root)) as storage:
        yield storage, db, capture, sync


@pytest.fixture
def report_dates_at_site(tmp_path):
    root = tmp_path / "hub"
    hub_db = _database(tmp_path, "report-date-hub")
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(**options)
    site_root = tmp_path / "site"
    db = postgres_url_for_path(site_root / "db")

    def storage_factory():
        return Storage(db, data_root=site_root)

    with closing(storage_factory()) as storage:

        def ingest(url, raw, media, at, *, bind=True):
            receipt = hub.ingest_live_article(
                canonical_url=url,
                source_page_url=PAGE,
                source_site="soa",
                title=TITLE,
                raw_bytes=raw,
                markdown="# " + TITLE,
                content_type=media,
                data_root=root,
                **options,
            )
            _write_original(storage, url, raw, receipt, at, bind=bind)
            return receipt

        def body(at, day=None):
            lines = [TITLE] + ([f"Published: {day}"] if day else [])
            return ingest(PDF, _cover(TITLE, *lines), "application/pdf", at)

        def intro(report, at, day, *, own_day=None, bind=True, head="", confirm=True):
            main = (f"<p>Published: {own_day}</p>" if own_day else "") + (
                f"<p>Report published: {day}</p>" if day else ""
            )
            main += f'<p><a href="{PDF}">{TITLE}</a></p>'
            page = ingest(PAGE, _html(main, url=PAGE, head=head), "text/html", at, bind=bind)
            if not confirm:
                return page
            result = observe_report_page(
                root,
                {"url": PAGE, "sha256": page["raw_sha256"]},
                {
                    PDF: {"url": PDF, "sha256": report["raw_sha256"], "status": "fetched"},
                },
                **options,
                live=True,
            )
            assert (result["links"][0]["role"], result["links"][0]["status"]) == (
                "primary",
                "confirmed",
            )
            return page

        def sync(
            *, date_from=0, date_limit=None, send_dates=True, review_versions=(), pending_after=0
        ):
            apply_material_projection(
                {
                    "schema_version": 1,
                    "target": "china",
                    "events": material_projection_page(0, **options),
                },
                storage_factory=storage_factory,
            )
            if send_dates:
                date_options = options if date_limit is None else {**options, "limit": date_limit}
                delivery = apply_date_projection(
                    {
                        "schema_version": 1,
                        "target": "china",
                        "events": date_projection_page(date_from, **date_options),
                        "pending_after_version": pending_after,
                    },
                    storage_factory=storage_factory,
                )
                if review_versions:
                    delivery["hub_preview"] = backfill_original_dates(
                        root, version_ids=review_versions, **options
                    )
                return delivery

        yield storage, db, body, intro, sync


@pytest.mark.parametrize("legacy", (False, True))
def test_later_introduction_cannot_change_earlier_weekly_report_date(report_dates_at_site, legacy):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V2_SEEN)
    first = intro(report, "2026-11-20T12:00:00+00:00" if legacy else V1_SEEN, "2026-11-09")
    sync(send_dates=False)
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        if legacy:
            snapshot = storage.publish_weekly_snapshot(
                WEEK, members=storage.list_file_identities_first_seen_between(**WEEK)
            )
        else:
            snapshot = generate_weekly_update_summary(
                db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
            )
    ref = {"db_path": db, "snapshot_id": snapshot["id"], "published_only": True}
    frozen = get_weekly_update_summary_files(**ref)
    sync()

    def report_shadow():
        return next(
            item
            for item in shadow_weekly_dates(storage, snapshot["id"])["members"]
            if item["url"] == PDF
        )

    early = report_shadow()
    assert (early["published_time"], early["timing"]) == ("2026-11-09", "new")
    assert (
        early["date_evidence"]["evidence"][0]["source_version"]["version_id"]
        == first["content_version_id"]
    )
    later = intro(report, "2026-12-03T12:00:00+00:00", "2024-10-01")
    sync(date_from=2)
    (current,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))["files"]
    assert current["url"] == PDF and current["published_time"] == "2024-10-01"
    assert (
        current["date_evidence"]["publication"]["evidence"][0]["source_version"]["version_id"]
        == later["content_version_id"]
    )
    assert report_shadow() == early
    assert get_weekly_update_summary_files(**ref) == frozen
    with patch.object(Storage, "now", return_value="2026-12-08T12:00:00+00:00"):
        current_window = generate_weekly_update_summary(
            db_path=db,
            storage=storage,
            period_start=WEEK["period_start"],
            period_end="2026-12-08T00:00:00Z",
        )
    new_report = current_window["metadata"]["weekly_original_dates_v1"][PDF]
    assert (new_report["published_time"], new_report["timing"]) == ("2024-10-01", "backfill")


def test_pdf_cover_date_takes_precedence_over_report_page_date(report_dates_at_site):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V2_SEEN, "2026-10-01")
    intro(report, V1_SEEN, "2026-11-09", own_day="2026-11-15")
    result = sync()
    (current,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))["files"]
    assert current["url"] == PDF
    assert current["date_evidence"]["publication"]["value"] == "2026-10-01"
    assert get_file_detail(db_path=db, url=PDF)["published_time"] == "2026-10-01"
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-15"
    assert not any(item.get("scope") == "material" for item in result["pending_dates"])
    assert {
        fact["source_version"]["version_id"]
        for fact in current["date_evidence"]["publication"]["evidence"]
    } == {report["content_version_id"]}
    snapshot = generate_weekly_update_summary(db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK)
    prior = next(
        item
        for item in shadow_weekly_dates(storage, snapshot["id"])["members"]
        if item["url"] == PDF
    )
    assert prior["date_evidence"]["reason"] == "conflicting_dates"


@pytest.mark.parametrize(
    ("report_value", "expected", "precision"),
    (
        ("November 9, 2026", "2026-11-09", "day"),
        ("November 2026", "2026-11", "month"),
        ("2026", "2026", "year"),
    ),
)
def test_material_date_follows_its_exact_body_across_reading_entry_changes(
    report_dates_at_site, report_value, expected, precision
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V1_SEEN)
    page = intro(report, V2_SEEN, report_value, own_day="2026-11-20")
    assert sync()["date_revision"] == 2

    def material():
        rows = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))["files"]
        (row,) = rows
        return row

    start = material()
    assert (start["url"], start["published_time"]) == (PDF, expected)
    decision = start["date_evidence"]["publication"]
    assert decision["precision"] == precision
    (fact,) = decision["evidence"]
    assert fact["excerpt"] == f"Report published: {report_value}"
    assert fact["source_version"]["version_id"] == page["content_version_id"]
    assert fact["describes_version"]["version_id"] == report["content_version_id"]
    original = Path(storage.get_file_with_catalog(PDF)["local_path"])
    offline = original.rename(original.with_suffix(".temporarily-offline"))

    later = material()
    assert (later["url"], later["published_time"]) == (PAGE, expected)
    assert later["material_key"] == start["material_key"]
    assert later["material_first_seen"] == start["material_first_seen"]
    assert later["date_evidence"] == start["date_evidence"]
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-20"
    assert get_file_markdown(db_path=db, url=PAGE)["markdown"]["markdown_content"] == "Fixture body"
    offline.rename(original)
    assert material()["date_evidence"] == start["date_evidence"]


@pytest.mark.parametrize("failure", ("unconfirmed", "competing_body", "competing_target"))
def test_fallback_material_date_stays_pending_without_a_unique_confirmed_body(
    report_dates_at_site, failure
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V1_SEEN, "2026-11-09")
    intro(report, V2_SEEN, "2026-11-09", own_day="2026-11-20")
    assert sync()["date_revision"] == 2
    if failure == "competing_body":
        alternate_url = PDF.replace(".pdf", "-second-edition.pdf")
        raw = _cover(TITLE, TITLE, "Published: 2025-11-09")
        receipt = {"content_version_id": 199, "raw_sha256": hashlib.sha256(raw).hexdigest()}
        _write_original(storage, alternate_url, raw, receipt, V2_SEEN)
        alternate = Path(storage.get_file_with_catalog(alternate_url)["local_path"])
        alternate.rename(alternate.with_suffix(".temporarily-offline"))
    original = Path(storage.get_file_with_catalog(PDF)["local_path"])
    original.rename(original.with_suffix(".temporarily-offline"))
    with storage.transaction():
        if failure == "unconfirmed":
            storage._conn.execute(
                "UPDATE report_attachment_evidence "
                "SET payload = jsonb_set(payload, '{status}', to_jsonb('pending'::text))"
            )
        elif failure == "competing_body":
            storage._conn.execute(
                "INSERT INTO report_material_members (version_id, url, sha256, material_id, role) "
                "SELECT ?, ?, ?, material_id, 'body' FROM report_material_members WHERE version_id = ?",
                (
                    receipt["content_version_id"],
                    alternate_url,
                    receipt["raw_sha256"],
                    report["content_version_id"],
                ),
            )
        else:
            storage._conn.execute(
                "INSERT INTO report_attachment_evidence "
                "(evidence_key, page_version_id, target_version_id, payload) "
                "SELECT ?, page_version_id, 199, jsonb_set(payload, '{target_version_id}', to_jsonb(199)) "
                "FROM report_attachment_evidence",
                ("9" * 64,),
            )
    (fallback,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert fallback["url"] == PAGE and fallback["published_time"] is None
    assert fallback["date_evidence"]["publication"]["reason"] == "material_body_date_unconfirmed"
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-20"


@pytest.mark.parametrize("byline_class", ("", ' class="publication-date"'))
def test_related_card_byline_does_not_date_current_article(byline_class):
    card = (
        '<section aria-labelledby="related"><h2 id="related">Related research</h2>'
        '<div class="card"><h3><a href="/previous">Prior report</a></h3>'
        f"<p{byline_class}>Published on November 18, 2026</p></div></section>"
    )
    raw = _html("<p>This report describes the market.</p>" + card)
    result = extract_original_dates(raw, URL, TITLE)
    assert date_decision(result["evidence"], result["reason"])["publication"]["status"] == "pending"
    own = extract_original_dates(_html("<p>Published on November 9, 2026</p>" + card), URL, TITLE)
    assert date_decision(own["evidence"])["publication"]["value"] == "2026-11-09"


def test_visible_revision_label_controls_datetime_semantic():
    raw = _html(
        '<div class="publication-dates"><time datetime="2026-11-20">Last updated: 20/11/2026</time></div>'
    )
    result = extract_original_dates(raw, URL, TITLE)
    decisions = date_decision(result["evidence"], result["reason"])
    assert decisions["publication"]["status"] == "pending"
    (revision,) = decisions["revision"]["evidence"]
    assert (revision["value"], revision["excerpt"]) == ("2026-11-20", "Last updated: 20/11/2026")
    assert revision["value_location"].endswith("/time/@datetime")
    assert revision["value_excerpt"] == "2026-11-20"
    labelled = _html(
        '<div class="publication-dates"><time datetime="2026-11-20">Last updated:</time></div>'
    )
    assert (
        date_decision(extract_original_dates(labelled, URL, TITLE)["evidence"])["revision"]["value"]
        == "2026-11-20"
    )
    disagree = _html('<time datetime="2026-11-20">Last updated: November 19, 2026</time>')
    assert (
        date_decision(extract_original_dates(disagree, URL, TITLE)["evidence"])["revision"][
            "reason"
        ]
        == "conflicting_dates"
    )


@pytest.mark.parametrize(
    ("visible", "status", "visible_precision"),
    (
        ("November 10, 2026", "pending", "day"),
        ("November 2026", "verified", "month"),
        ("2026", "verified", "year"),
        ("November 9, 2026", "verified", "day"),
    ),
)
def test_labelled_time_retains_machine_excerpt_and_visible_precision(
    visible, status, visible_precision
):
    machine = "2026-11-09T12:34:56-05:00"
    label = f"Published: {visible}"
    raw = _html(f'<p><time datetime="{machine}">{label}</time></p>')
    result = extract_original_dates(raw, URL, TITLE)
    publication = date_decision(result["evidence"])["publication"]
    assert publication["status"] == status
    machine_fact = next(fact for fact in publication["evidence"] if "value_location" in fact)
    assert (machine_fact["value"], machine_fact["precision"], machine_fact["value_excerpt"]) == (
        "2026-11-09",
        "day",
        machine,
    )
    assert machine_fact["value_location"] == "/html/body/main/p/time/@datetime"
    visible_fact = publication["evidence"][0]
    assert (visible_fact["excerpt"], visible_fact["location"], visible_fact["precision"]) == (
        label,
        "/html/body/main/p/time",
        visible_precision,
    )


def test_labelled_datetime_excerpts_reach_site_api_and_pending_review(site_with_dates):
    storage, db, capture, sync = site_with_dates
    machine = "2026-11-09T12:34:56-05:00"
    original = capture(URL, f'<time datetime="{machine}">November 10, 2026</time>')
    _write_original(storage, URL, *original, V1_SEEN)
    result = sync()
    publication = get_file_detail(db_path=db, url=URL)["date_evidence"]["publication"]
    assert publication["reason"] == result["pending_dates"][0]["reason"] == "conflicting_dates"
    visible, attribute = publication["evidence"]
    assert visible["excerpt"] == "Published: November 10, 2026"
    assert attribute["value_excerpt"] == machine
    assert attribute["value_location"].endswith("/@datetime")
    assert result["pending_dates"][0]["evidence"][1]["value_excerpt"] == machine


@pytest.mark.parametrize("marker", ('itemprop="datePublished"', 'class="date-published"'))
def test_confirmed_time_keeps_independently_located_machine_and_visible_dates(marker):
    def read(visible):
        raw = _html(f'<time {marker} datetime="2026-11-09">{visible}</time>')
        return date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])["publication"]

    conflict = read("November 19, 2026")
    assert conflict["reason"] == "conflicting_dates"
    assert {
        (fact["value"], fact["excerpt"], fact["location"], fact["precision"])
        for fact in conflict["evidence"]
    } == {
        ("2026-11-09", "2026-11-09", "/html/body/main/time/@datetime", "day"),
        ("2026-11-19", "November 19, 2026", "/html/body/main/time", "day"),
    }
    assert read("November 9, 2026")["value"] == "2026-11-09"
    assert read("November 2026")["value"] == "2026-11-09"


@pytest.mark.parametrize(
    ("marker", "visible", "machine", "semantic", "reason", "expected"),
    (
        (
            "",
            "Published: 19.11.2026",
            "2026-11-20",
            "publication",
            "conflicting_dates",
            ("2026-11-19", "2026-11-20"),
        ),
        (
            "",
            "Published: 03.04.2026",
            "2026-11-20",
            "publication",
            "visible_date_ambiguous",
            (None, "2026-11-20"),
        ),
        (
            "",
            "Last updated: 19.11.2026",
            "2026-11-20",
            "revision",
            "conflicting_dates",
            ("2026-11-19", "2026-11-20"),
        ),
        (
            "",
            "Published: 19.11.2026.",
            "2026-11-19",
            "publication",
            None,
            ("2026-11-19",),
        ),
        (
            "",
            "Published: 19/11/2026",
            "2026-11-20",
            "publication",
            "conflicting_dates",
            ("2026-11-19", "2026-11-20"),
        ),
        (
            "news-article--datetime",
            "11-22-2024",
            "11-21-2024",
            "publication",
            "conflicting_dates",
            ("2024-11-22", "2024-11-21"),
        ),
        (
            "news-article--datetime",
            "Published: 11-22-2024",
            "11-21-2024",
            "publication",
            "conflicting_dates",
            ("2024-11-22", "2024-11-21"),
        ),
        (
            "news-article--datetime",
            "Published: 19/11/2026",
            "11-20-2026",
            "publication",
            "conflicting_dates",
            ("2026-11-19", "2026-11-20"),
        ),
        (
            "date-published",
            "Last updated: 19/11/2026",
            "2026-11-20",
            "revision",
            "conflicting_dates",
            ("2026-11-19", "2026-11-20"),
        ),
        (
            "",
            "Version date: 03/04/2026",
            "2026-11-20",
            "document_version",
            "visible_date_ambiguous",
            (None, "2026-11-20"),
        ),
        (
            "",
            "Published: 19/11/2026",
            "2026-11-19",
            "publication",
            None,
            ("2026-11-19",),
        ),
        (
            "",
            "Published",
            "2026-11-20",
            "publication",
            None,
            ("2026-11-20",),
        ),
        (
            "news-article--datetime",
            "11-21-2024",
            "11-21-2024",
            "publication",
            None,
            ("2024-11-21",),
        ),
    ),
)
def test_numeric_time_compares_visible_and_machine_dates(
    marker, visible, machine, semantic, reason, expected
):
    url = "https://cia-ica.ca/news/numeric-date/" if marker == "news-article--datetime" else URL
    raw = _html(f'<time class="{marker}" datetime="{machine}">{visible}</time>', url=url)
    decisions = date_decision(extract_original_dates(raw, url, TITLE)["evidence"])
    result = decisions[semantic]
    assert result.get("reason") == reason
    assert result["status"] == ("pending" if reason else "verified")
    facts = result["evidence"]
    assert tuple(fact["value"] for fact in facts) == expected
    assert all(fact["precision"] == "day" for fact in facts)
    if reason:
        assert len(facts) == 2
        assert facts[0]["excerpt"] == visible
        assert facts[0]["location"].endswith("/time")
    assert facts[-1].get("value_excerpt", facts[-1]["excerpt"]) == machine
    assert facts[-1].get("value_location", facts[-1]["location"]).endswith("/time/@datetime")
    if semantic != "publication":
        assert decisions["publication"]["reason"] == "original_publication_date_unconfirmed"


@pytest.mark.parametrize(
    ("itemprop", "label", "expected"),
    (
        (
            "dateModified",
            "Published: November 2026",
            {"publication": "2026-11", "revision": "2026-11-20"},
        ),
        (
            "dateModified",
            "Published: November 20, 2026",
            {"publication": "2026-11-20", "revision": "2026-11-20"},
        ),
        (
            "dateModified",
            "Published: November 19, 2026",
            {"publication": "2026-11-19", "revision": "2026-11-20"},
        ),
        ("dateModified", "Published:", {"revision": "2026-11-20"}),
        (
            "datePublished",
            "Last updated: November 19, 2026",
            {"publication": "2026-11-20", "revision": "2026-11-19"},
        ),
        ("", "Published: November 2026", {"publication": "2026-11-20"}),
        ("", "Last updated: November 20, 2026", {"revision": "2026-11-20"}),
    ),
)
def test_time_label_and_machine_property_keep_independent_semantics(itemprop, label, expected):
    raw = _html(f'<time itemprop="{itemprop}" datetime="2026-11-20">{label}</time>')
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    dates = date_decision(facts)
    assert {
        semantic: date["value"] for semantic, date in dates.items() if "value" in date
    } == expected
    if itemprop:
        semantic = "publication" if itemprop == "datePublished" else "revision"
        machine = dates[semantic]["evidence"][-1]
        assert (machine["excerpt"], machine["location"]) == (
            "2026-11-20",
            "/html/body/main/time/@datetime",
        )


@pytest.mark.parametrize(
    ("medium", "visible", "reason", "value", "location"),
    (
        ("html", "19.11.2026", "conflicting_dates", "2026-11-19", "/html/body/main/p"),
        ("html", "2026.11.19", "conflicting_dates", "2026-11-19", "/html/body/main/p"),
        ("pdf", "2026.11.19", "conflicting_dates", "2026-11-19", "page 1, text line 2"),
        ("html", "03/04/2026", "visible_date_ambiguous", None, "/html/body/main/p"),
        ("pdf", "19.11.2026", "conflicting_dates", "2026-11-19", "page 1, text line 2"),
        ("pdf", "03/04/2026", "visible_date_ambiguous", None, "page 1, text line 2"),
        ("pdf_adjacent", "19/11/2026", "conflicting_dates", "2026-11-19", "page 1, text line 3"),
        ("pdf_adjacent", "03.04.2026", "visible_date_ambiguous", None, "page 1, text line 3"),
    ),
)
def test_trusted_numeric_byline_dates_are_auditable(medium, visible, reason, value, location):
    if medium == "html":
        raw = _html(
            f"<p>Published: {visible}</p>",
            head='<meta property="article:published_time" content="2026-11-20">',
        )
    else:
        lines = ("Published:", visible) if medium == "pdf_adjacent" else (f"Published: {visible}",)
        raw = _cover(TITLE, TITLE, *lines, "Published: November 20, 2026")
    dates = date_decision(
        extract_original_dates(raw, URL if medium == "html" else PDF, TITLE)["evidence"]
    )
    assert dates["publication"]["status"] == "pending"
    assert dates["publication"]["reason"] == reason
    visual = next(fact for fact in dates["publication"]["evidence"] if fact["value"] == value)
    assert visual["precision"] == "day"
    assert visual.get("value_location", visual["location"]) == location
    assert visible in visual.get("value_excerpt", visual["excerpt"])
    assert any(fact["value"] == "2026-11-20" for fact in dates["publication"]["evidence"])


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        (
            '<p>Conference date: <time class="date-published" datetime="2027-01-15">January 15, 2027</time></p>',
            None,
        ),
        (
            '<p><span>Conference date:</span><time class="date-published">January 15, 2027</time></p>',
            None,
        ),
        (
            '<p><time class="date-published" datetime="2027-01-15">Conference date: January 15, 2027</time></p>',
            None,
        ),
        (
            '<p>Conference date: <time class="date-published" datetime="2027-01-15">January 15, 2027</time></p><p>Published: November 2026</p>',
            "2026-11",
        ),
        (
            '<p>Published: <time class="date-published" datetime="2026-11-20">November 20, 2026</time></p>',
            "2026-11-20",
        ),
    ),
)
def test_explicit_html_activity_does_not_inherit_css_publication_semantic(body, expected):
    proof = extract_original_dates(_html(body), URL, TITLE)
    date = date_decision(proof["evidence"], proof["reason"])["publication"]
    assert date.get("value") == expected


@pytest.mark.parametrize(
    ("body", "independent"),
    (
        (
            '<p>Conference date: <span class="publication-date">November 25, 2026</span></p>',
            None,
        ),
        (
            '<p><strong>Conference date:</strong><span class="publication-date">November 25, 2026</span></p>',
            "2026-11-09",
        ),
    ),
)
def test_conference_span_does_not_turn_visible_activity_into_publication(body, independent):
    if independent:
        body += f"<p>Published: {independent}</p>"
    facts = extract_original_dates(_html(body), URL, TITLE)["evidence"]
    assert date_decision(facts)["publication"].get("value") == independent


@pytest.mark.parametrize("element,attribute", (("time", "datetime"), ("data", "value")))
@pytest.mark.parametrize("independent", (None, "2026-11-09"))
def test_typed_conference_date_remains_auditable_beside_independent_publication(
    independent, element, attribute
):
    body = (
        "<p>Conference date: "
        f'<{element} itemprop="datePublished" {attribute}="2026-11-25">'
        f"November 25, 2026</{element}></p>"
    )
    if independent:
        body += f"<p>Published: {independent}</p>"
    facts = extract_original_dates(_html(body), URL, TITLE)["evidence"]
    dates = date_decision(facts)
    assert dates["publication"].get("value") == independent
    ((semantic, decision),) = list(pending_date_decisions(dates))
    assert semantic == "publication"
    assert decision["reason"] == "activity_label_conflicts_with_date_property"
    (machine,) = decision["evidence"]
    assert (machine["value"], machine["precision"]) == ("2026-11-25", "day")
    assert machine["excerpt"] == "Conference date: November 25, 2026"
    assert machine["location"] == ("/html/body/main/p[1]" if independent else "/html/body/main/p")
    assert machine["value_excerpt"] == "2026-11-25"
    assert machine["value_location"].endswith(f"/{element}/@{attribute}")


@pytest.mark.parametrize(
    ("body", "semantic", "expected", "location"),
    (
        ("<p>Published: <time>2026-11-19</time></p>", "publication", "2026-11-19", "/p"),
        (
            "<p><strong>Published:</strong><time>November 2026</time></p>",
            "publication",
            "2026-11",
            "/p",
        ),
        ("<p><time>Published: 2026-11-19</time></p>", "publication", "2026-11-19", "/time"),
        ("<p>Last updated: <time>2026-11-20</time></p>", "revision", "2026-11-20", "/p"),
        ("<p>Conference date: <time>2026-11-19</time></p>", "publication", None, None),
        (
            "<aside><article><p>Published: <time>2026-11-19</time></p></article></aside>",
            "publication",
            None,
            None,
        ),
    ),
)
def test_visible_time_uses_verified_adjacent_byline_without_machine_value(
    body, semantic, expected, location
):
    facts = extract_original_dates(_html(body), URL, TITLE)["evidence"]
    dates = date_decision(facts)
    assert dates[semantic].get("value") == expected
    if expected:
        (fact,) = dates[semantic]["evidence"]
        assert fact["location"].endswith(location) and "value_location" not in fact


@pytest.mark.parametrize("pdf", (False, True))
def test_visible_year_first_dotted_dates_validate_the_calendar_and_semantics(pdf):
    labels = ("Published: 2026.02.30", "Published: November 20, 2026", "Last updated: 2026.11.19")
    raw = (
        _cover(TITLE, TITLE, *labels)
        if pdf
        else _html("".join(f"<p>{label}</p>" for label in labels))
    )
    dates = date_decision(extract_original_dates(raw, PDF if pdf else URL, TITLE)["evidence"])
    assert dates["publication"]["value"] == "2026-11-20"
    assert dates["revision"]["value"] == "2026-11-19"
    assert dates["revision"]["evidence"][0]["excerpt"] == labels[2]


@pytest.mark.parametrize(
    ("prefix", "tag", "semantic", "scope"),
    (
        ("Last updated: ", "p", "revision", "original"),
        ("Version date: ", "p", "document_version", "original"),
        ("Report published: ", "p", "publication", "report"),
        ("<strong>Last updated:</strong>", "div", "revision", "original"),
        ("Published: ", "p", "publication", "original"),
        ("", "p", "publication", "original"),
    ),
)
def test_adjacent_label_takes_precedence_over_publication_css(prefix, tag, semantic, scope):
    raw = _html(f'<{tag}>{prefix}<span class="publication-date">November 19, 2026</span></{tag}>')
    (fact,) = extract_original_dates(raw, URL, TITLE)["evidence"]
    assert (fact["semantic"], fact["scope"], fact["value"]) == (semantic, scope, "2026-11-19")
    assert fact["location"].endswith(f"/{tag}" if prefix else "/span")


@pytest.mark.parametrize("element,attribute", (("time", "datetime"), ("data", "value")))
@pytest.mark.parametrize(
    ("owner", "prop", "value", "visible", "semantic", "scope", "blocked"),
    (
        (
            "webpage",
            "dateModified",
            "2026-11-20",
            "November 9, 2026",
            "revision",
            "original",
            False,
        ),
        (
            "webpage",
            "datePublished",
            "2026-11-09",
            "November 9, 2026",
            "publication",
            "original",
            False,
        ),
        ("absent", "dateModified", "2026-11-20", "November 9, 2026", "revision", "original", True),
        ("report", "dateModified", "2026-11-20", "November 9, 2026", "revision", "report", False),
        ("absent", "", "2026-11-09", "November 9, 2026", "publication", "report", False),
        ("absent", "", "2026-11-20", "", "publication", "report", True),
    ),
)
def test_report_byline_and_machine_fact_keep_their_declared_subjects(
    owner, prop, value, visible, semantic, scope, blocked, element, attribute
):
    body = f'<p>Report published: <{element} itemprop="{prop}" {attribute}="{value}">{visible}</{element}></p>'
    link = f'<a href="{PDF}">{TITLE}</a>'
    if owner == "webpage":
        main = (
            f'<main itemscope itemtype="https://schema.org/WebPage" itemid="{PAGE}">'
            f'<h1 itemprop="name">{TITLE}</h1>{body}{link}</main>'
        )
    elif owner == "report":
        main = (
            f'<main><h1>{TITLE}</h1><div itemscope itemtype="https://schema.org/Report" itemid="{PAGE}#report">'
            f'<meta itemprop="name" content="{TITLE}"><link itemprop="url" href="{PDF}">'
            f"{body}{link}</div></main>"
        )
    else:
        main = f"<main><h1>{TITLE}</h1>{body}{link}</main>"
    raw = f'<html lang="en"><head><link rel="canonical" href="{PAGE}"></head><body>{main}</body></html>'
    facts = extract_original_dates(raw.encode(), PAGE, TITLE)["evidence"]
    (machine,) = [
        fact
        for fact in facts
        if fact.get("value_location", fact["location"]).endswith(f"/@{attribute}")
    ]
    assert (machine["semantic"], machine["scope"], machine["value"]) == (semantic, scope, value)
    if blocked:
        decision = date_decision([machine])[semantic]
        assert decision["status"] == "pending"
        assert machine["review_reason"] == decision["reason"] == "machine_date_subject_unconfirmed"
    else:
        assert not machine.get("review_reason")
    if visible and prop:
        (report_publication,) = [
            fact
            for fact in facts
            if fact["scope"] == "report" and fact["semantic"] == "publication"
        ]
        assert report_publication["value"] == "2026-11-09"
        assert "value_location" not in report_publication
        assert report_publication["excerpt"] == f"Report published: {visible}"


@pytest.mark.parametrize(
    ("visible", "expected"),
    (
        ("November 19, 2026", ("pending", "conflicting_dates", ("2026-11-19", "2026-11-09"))),
        ("03/04/2026", ("pending", "visible_date_ambiguous", (None, "2026-11-09"))),
        ("English edition", ("verified", None, ("2026-11-09",))),
        ("November 9, 2026", ("verified", None, ("2026-11-09",))),
    ),
)
def test_data_value_and_visible_publication_share_the_date_evidence_path(visible, expected):
    raw = (
        f'<html lang="en"><head><link rel="canonical" href="{URL}"></head><body>'
        f'<article itemscope itemtype="https://schema.org/Article" itemid="{URL}">'
        f'<h1 itemprop="headline">{TITLE}</h1>'
        f'<p class="byline">Published: <data itemprop="datePublished" value="2026-11-09" '
        f'datetime="2026-11-25">{visible}</data></p></article></body></html>'
    ).encode()
    result = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])["publication"]
    facts = result["evidence"]
    assert (
        result["status"],
        result.get("reason"),
        tuple(fact["value"] for fact in facts),
    ) == expected
    assert {fact["precision"] for fact in facts} == {"day"}
    assert facts[-1]["value_excerpt"] == "2026-11-09"
    assert facts[-1]["value_location"].endswith("/data/@value")
    if len(facts) == 2:
        assert facts[0]["excerpt"] == f"Published: {visible}"
        assert facts[0]["location"].endswith("/p")


def test_data_property_keeps_its_revision_semantic_separate_from_visible_publication():
    raw = _html(
        '<p>Published: <data itemprop="dateModified" value="2026-11-20">November 2026</data></p>'
    )
    decisions = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    assert decisions["publication"]["value"] == "2026-11"
    assert decisions["revision"]["value"] == "2026-11-20"
    (machine,) = decisions["revision"]["evidence"]
    assert (machine["excerpt"], machine["location"]) == (
        "2026-11-20",
        "/html/body/main/p/data/@value",
    )


@pytest.mark.parametrize("element,attribute", (("time", "datetime"), ("data", "value")))
@pytest.mark.parametrize("depth", (0, 1, 3))
def test_activity_label_stays_with_date_through_layout_wrappers(element, attribute, depth):
    slot = f'<{element} itemprop="datePublished" {attribute}="2026-11-25">November 25, 2026</{element}>'
    for _ in range(depth):
        slot = f'<span class="date">{slot}</span>'
    raw = _html(f"<p><strong>Conference date:</strong> {slot}</p>")
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    result = date_decision(facts)["publication"]
    assert result["status"] == "pending"
    assert result["reason"] == "activity_label_conflicts_with_date_property"
    (claim,) = result["evidence"]
    assert claim["location"] == "/html/body/main/p"
    assert claim["excerpt"] == "Conference date: November 25, 2026"
    assert claim["value_excerpt"] == "2026-11-25"
    assert claim["value_location"].endswith("/span" * depth + f"/{element}/@{attribute}")


@pytest.mark.parametrize("wrapped", (False, True))
def test_visible_publication_and_machine_revision_keep_separate_dates_through_layout(wrapped):
    slot = '<data itemprop="dateModified" value="2026-11-20">November 9, 2026</data>'
    if wrapped:
        slot = f'<span class="date"><em><span>{slot}</span></em></span>'
    raw = _html(f"<p><span><b>Published:</b></span> {slot}</p>")
    dates = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    assert (dates["publication"]["value"], dates["revision"]["value"]) == (
        "2026-11-09",
        "2026-11-20",
    )
    assert dates["publication"]["evidence"][0]["location"] == "/html/body/main/p"
    assert dates["revision"]["evidence"][0]["location"].endswith("/data/@value")


def test_distinct_dates_in_one_byline_keep_their_own_labels_through_layout():
    raw = _html(
        '<p>Conference date: <span><time itemprop="datePublished" datetime="2026-11-25">'
        'November 25, 2026</time></span> · Published: <span><strong><time datetime="2026-11-09">'
        "November 9, 2026</time></strong></span></p>"
    )
    dates = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    assert dates["publication"]["value"] == "2026-11-09"
    (review,) = pending_date_decisions(dates)
    assert review[1]["evidence"][0]["value"] == "2026-11-25"


@pytest.mark.parametrize(
    ("prefix", "wrapper"),
    (
        ("<p>Conference date:</p><p>", "<span>"),
        ('<div class="byline">Last updated: <p>', "<span>"),
        (
            '<p><span itemscope itemtype="https://schema.org/Event"><strong>Conference date:</strong></span>',
            "<span>",
        ),
        ('<p><span role="navigation">Conference date:</span>', "<span>"),
        ("<p><q>Conference date:</q>", "<span>"),
    ),
)
def test_date_slot_does_not_borrow_a_label_across_semantic_boundaries(prefix, wrapper):
    raw = _html(
        f'{prefix}{wrapper}<time itemprop="datePublished" datetime="2026-11-09">'
        "November 9, 2026</time></span></p>"
    )
    dates = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    assert dates["publication"]["value"] == "2026-11-09"
    assert "revision" not in dates
    assert list(pending_date_decisions(dates)) == []


@pytest.mark.parametrize(
    "body",
    (
        '<p>Published: <q><span><time class="date-published" datetime="2026-11-09">November 9, 2026</time></span></q></p>',
        '<nav><p>Published: <span><time class="date-published" datetime="2026-11-09">November 9, 2026</time></span></p></nav>',
    ),
)
def test_wrapped_dates_in_quotes_or_navigation_do_not_date_the_page(body):
    facts = extract_original_dates(_html(body), URL, TITLE)["evidence"]
    assert date_decision(facts)["publication"]["status"] == "pending"


@pytest.mark.parametrize("element,attribute", (("time", "datetime"), ("data", "value")))
@pytest.mark.parametrize("depth", (0, 1, 3))
@pytest.mark.parametrize("suffix", ("", ":"))
def test_standalone_activity_label_has_an_explicit_dom_boundary(element, attribute, depth, suffix):
    slot = f'<{element} itemprop="datePublished" {attribute}="2026-11-25">November 25, 2026</{element}>'
    for _ in range(depth):
        slot = f'<span class="date-value">{slot}</span>'
    prefix = f"Conference date{suffix}"
    raw = _html(f'<p class="byline"><strong>{prefix}</strong> {slot}</p>')
    dates = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    result = dates["publication"]
    assert result["status"] == "pending"
    assert result["reason"] == "activity_label_conflicts_with_date_property"
    (claim,) = result["evidence"]
    assert (claim["label_excerpt"], claim["label_location"]) == (prefix, "/html/body/main/p/strong")
    assert (claim["excerpt"], claim["location"]) == (
        f"{prefix} November 25, 2026",
        "/html/body/main/p",
    )
    assert claim["value_excerpt"] == "2026-11-25"
    assert claim["value_location"].endswith("/span" * depth + f"/{element}/@{attribute}")


@pytest.mark.parametrize(
    ("prefix", "semantics", "scope", "status"),
    (
        ("<strong>Published</strong>", "publication", "original", "verified"),
        ("<strong>Last updated</strong>", "revision", "original", "verified"),
        ("<strong>Report published</strong>", "publication", "report", "verified"),
        ("", "publication", "original", "verified"),
        ("<strong>Conference date</strong>", "publication", "original", "pending"),
    ),
)
def test_standalone_visible_semantics_take_precedence_over_date_css(
    prefix, semantics, scope, status
):
    raw = _html(
        f'<p>{prefix} <span><time class="date-published" datetime="2026-11-09">'
        "November 9, 2026</time></span></p>"
    )
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    dates = date_decision(facts)
    assert dates[semantics]["status"] == status
    if status == "verified":
        (fact,) = dates[semantics]["evidence"]
        assert (fact["scope"], fact["value"]) == (scope, "2026-11-09")
    else:
        assert dates["publication"]["evidence"] == []


@pytest.mark.parametrize(
    "prefix",
    (
        "<p><strong>Conference date</strong></p><p>",
        '<p><span itemprop="description">Conference date</span>',
        '<p><span role="navigation">Conference date</span>',
        "<p><q>Conference date</q>",
        "<p><strong>Conference date should be announced</strong>",
        "<p><strong>Conference date</strong> · ",
        "<p><strong>Conference date</strong><time>November 25, 2026</time>",
    ),
)
def test_standalone_activity_label_does_not_cross_independent_content(prefix):
    raw = _html(
        f'{prefix}<span><data itemprop="datePublished" value="2026-11-09">November 9, 2026</data></span></p>'
    )
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    result = date_decision(facts)["publication"]
    assert result["value"] == "2026-11-09"
    assert not any(fact.get("review_reason") for fact in result["evidence"])


@pytest.mark.parametrize("carrier", ("time", "data", "span"))
@pytest.mark.parametrize("wrapped", (False, True))
@pytest.mark.parametrize("separate_label", (False, True))
@pytest.mark.parametrize("suffix", ("", ":"))
@pytest.mark.parametrize(
    ("label", "semantic", "scope", "property_name"),
    (
        ("Conference date", None, "original", "datePublished"),
        ("Published", "publication", "original", "datePublished"),
        ("Last updated", "revision", "original", "dateModified"),
        ("Version date", "document_version", "original", ""),
        ("Report published", "publication", "report", ""),
    ),
)
def test_trusted_byline_label_and_carrier_keep_explicit_semantics(
    carrier, wrapped, separate_label, suffix, label, semantic, scope, property_name
):
    prefix = f"{label}{suffix}"
    displayed = "November 25, 2026"
    if carrier == "span":
        slot = f'<span class="publication-date">{displayed}</span>'
    else:
        attr = "datetime" if carrier == "time" else "value"
        itemprop = f' itemprop="{property_name}"' if property_name else ""
        slot = f'<{carrier} class="date-published"{itemprop} {attr}="2026-11-25">{displayed}</{carrier}>'
    if wrapped:
        slot = f'<span class="date-value"><em>{slot}</em></span>'
    prefix_markup = f"<strong>{prefix}</strong>" if separate_label else prefix
    raw = _html(f'<p class="byline">{prefix_markup} {slot}</p>')
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    original = date_decision([fact for fact in facts if fact["scope"] == "original"])
    if semantic:
        assert {(fact["semantic"], fact["scope"], fact["value"]) for fact in facts} == {
            (semantic, scope, "2026-11-25")
        }
        if scope == "report" or semantic != "publication":
            assert original["publication"]["status"] == "pending"
        return
    assert original["publication"]["status"] == "pending"
    if carrier == "span":
        assert facts == []
        return
    (claim,) = original["publication"]["evidence"]
    assert claim["review_reason"] == "activity_label_conflicts_with_date_property"
    assert (claim["excerpt"], claim["location"]) == (f"{prefix} {displayed}", "/html/body/main/p")
    assert claim["label_excerpt"] == prefix
    assert (
        claim["label_location"]
        == f"/html/body/main/p/{'strong' if separate_label else 'text()[1]'}"
    )
    assert claim["value_excerpt"] == "2026-11-25"
    assert claim["value_location"].endswith(f"/{carrier}/@{attr}")


@pytest.mark.parametrize("carrier,attr", (("time", "datetime"), ("data", "value")))
def test_independent_publication_survives_direct_activity_text_and_audits_tail(carrier, attr):
    raw = _html(
        '<p class="byline">Published: <time datetime="2026-11-09">November 9, 2026</time>'
        f' · Conference date <span><{carrier} itemprop="datePublished" {attr}="2026-11-25">'
        f"November 25, 2026</{carrier}></span></p>"
    )
    facts = extract_original_dates(raw, URL, TITLE)["evidence"]
    dates = date_decision(facts)
    assert dates["publication"]["value"] == "2026-11-09"
    ((_, review),) = list(pending_date_decisions(dates))
    (claim,) = review["evidence"]
    assert claim["label_excerpt"] == "Conference date"
    assert claim["label_location"] == "/html/body/main/p/time/following-sibling::text()[1]"
    assert claim["value_location"].endswith(f"/span/{carrier}/@{attr}")


@pytest.mark.parametrize(
    ("body", "verified"),
    (
        ("## References\n\nEarlier UK Benchmark Report\n\nPublished: 2026-11-08", False),
        ("References\n----------\n\nPublished: 2026-11-08", False),
        ("> Published: 2026-11-08", False),
        ("Earlier UK Benchmark Report\n\nPublished: 2026-11-08", False),
        ("Published: 2026-11-08\n\n## References\n\nPublished: 2026-11-08", True),
    ),
)
def test_bound_markdown_dates_only_prove_the_current_original(report_dates_at_site, body, verified):
    storage, db, write_body, _, sync = report_dates_at_site
    original = write_body(V1_SEEN)
    raw = Path(storage.get_file_with_catalog(PDF)["local_path"]).read_bytes()
    markdown = f"# {TITLE}\n\n{body}"
    _write_original(storage, PDF, raw, original, V1_SEEN, markdown=markdown, date="2026-11-08")
    sync()
    detail = get_file_detail(db_path=db, url=PDF)
    publication = detail["date_evidence"]["publication"]
    if verified:
        assert detail["published_time"] == "2026-11-08"
        (fact,) = publication["evidence"]
        assert fact["source_format"] == "markdown"
        assert fact["location"] == f"Markdown character {markdown.index('Published:')}"
    else:
        assert detail["published_time"] is None
        assert publication["status"] == "pending"
    assert get_file_markdown(db_path=db, url=PDF)["markdown"]["markdown_content"] == markdown


@pytest.mark.parametrize(
    ("source", "label", "expected"),
    (
        ("html", "Report published", None),
        ("html", "Published", "2026-11-09"),
        ("pdf", "Report published", "2026-11-09"),
    ),
)
def test_legacy_markdown_preserves_the_source_documents_date_subject(
    report_dates_at_site, source, label, expected
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V1_SEEN)
    page = intro(report, V2_SEEN, "2026-11-09")
    url, received, at = (PAGE, page, V2_SEEN) if source == "html" else (PDF, report, V1_SEEN)
    raw = Path(storage.get_file_with_catalog(url)["local_path"]).read_bytes()
    quote = f"{label}: 2026-11-09"
    markdown = f"# {TITLE}\n\n{quote}\n\nBody."
    _write_original(storage, url, raw, received, at, markdown=markdown, date="2026-11-09")
    record = storage.get_file_with_catalog(url)
    metadata = record["bilingual_metadata"]
    metadata["hub_enrichment"]["date_facts"]["publication_date"]["evidence"] = quote
    storage.upsert_catalog_item(
        {"url": url, "sha256": record["sha256"], "category": "AI", "bilingual_metadata": metadata},
        pipeline_version="test",
        status="ok",
    )
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    assert snapshot["metadata"]["weekly_original_dates_v1"][url]["published_time"] == expected
    sync()
    assert get_file_detail(db_path=db, url=url)["published_time"] == expected
    assert get_file_markdown(db_path=db, url=url)["markdown"]["markdown_content"] == markdown
    (material,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert (material["url"], material["published_time"]) == (PDF, "2026-11-09")


@pytest.mark.parametrize("late_conflict", (False, True))
def test_replaced_report_retains_frozen_markdown_and_checks_same_version_conflicts(
    report_dates_at_site, late_conflict
):
    storage, db, body, intro, sync = report_dates_at_site
    old = body(V1_SEEN)
    original_path = Path(storage.get_file_with_catalog(PDF)["local_path"])
    _write_original(
        storage,
        PDF,
        original_path.read_bytes(),
        old,
        V1_SEEN,
        markdown="Published: 2026-11-08",
        date="2026-11-08",
    )
    sync()
    if late_conflict:
        intro(old, V2_SEEN, "2026-11-10")
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    baseline = snapshot["metadata"]["weekly_original_dates_v1"][PDF]["date_evidence"]["evidence"][0]
    assert baseline["source_format"] == "markdown"

    def shadow():
        return next(
            item
            for item in shadow_weekly_dates(storage, snapshot["id"])["members"]
            if item["url"] == PDF
        )

    assert shadow()["published_time"] == "2026-11-08"
    body("2026-12-03T12:00:00+00:00", "2024-10-01")
    sync(date_from=1)
    assert get_file_detail(db_path=db, url=PDF)["published_time"] == "2024-10-01"
    prior = shadow()
    assert prior["version"]["version_id"] == old["content_version_id"]
    if late_conflict:
        assert prior["date_evidence"]["reason"] == "conflicting_dates"
        assert {fact["value"] for fact in prior["date_evidence"]["evidence"]} == {
            "2026-11-08",
            "2026-11-10",
        }
    else:
        assert (prior["timing"], prior["published_time"]) == ("new", "2026-11-08")
        (fact,) = prior["date_evidence"]["evidence"]
        assert fact["markdown_sha256"] == baseline["markdown_sha256"]
        assert fact["source_version"]["sha256"] == old["raw_sha256"]


@pytest.mark.parametrize("replace", (False, True))
def test_legacy_weekly_classification_is_retained_before_original_or_metadata_update(
    site_with_dates, replace
):
    storage, db, capture, sync = site_with_dates
    old = capture(URL, "2026-11-08")
    _write_original(
        storage, URL, *old, V1_SEEN, markdown="Published: 2026-11-08", date="2026-11-08"
    )
    with patch.object(Storage, "now", return_value="2026-11-26T12:00:00+00:00"):
        snapshot = storage.publish_weekly_snapshot(
            WEEK, members=storage.list_file_identities_first_seen_between(**WEEK)
        )
    current = capture(URL, "2024-10-01") if replace else old
    _write_original(
        storage, URL, *current, V2_SEEN, markdown="Published: 2024-10-01", date="2024-10-01"
    )
    sync()
    result = get_weekly_update_summary_files(
        db_path=db, snapshot_id=snapshot["id"], published_only=True
    )
    assert (result["total"], result["backfill_count"], result["files"][0]["published_time"]) == (
        1,
        0,
        "2026-11-08",
    )
    assert storage.get_weekly_snapshot(snapshot_id=snapshot["id"], include_detail=True) == snapshot
    receipt = storage._conn.execute(
        "SELECT timing, published_time, source_sha256 FROM weekly_legacy_member_dates WHERE snapshot_id = ?",
        (snapshot["id"],),
    ).fetchone()
    assert tuple(receipt) == ("new", "2026-11-08", old[1]["raw_sha256"])


@pytest.mark.parametrize("conflicts", (False, True))
def test_html_original_and_other_date_semantics_roundtrip(tmp_path, conflicts):
    if conflicts:
        raw = _html(
            "<p>Published: 2026-11-09</p><p>Last updated: 2026-11-20</p><p>Document version date: 2026-10</p><p>Version date: 2026-11</p>",
            head='<meta property="article:modified_time" content="2026-11-22">',
        )
    else:
        item = {"@type": "Report", "headline": TITLE, "url": URL, "datePublished": "2026-11-09"}
        raw = _html(
            "<p>This page is the original report.</p>",
            head=f'<script type="application/ld+json">{json.dumps(item)}</script>',
        )
    hub_root = tmp_path / "hub"
    hdb = _database(tmp_path, "report-html-hub")
    opts = {"database_url": hdb, "schema": _schema(hdb)}
    hub.apply_content_hub_schema(**opts)
    receipt = hub.ingest_live_article(
        canonical_url=URL,
        source_page_url=URL,
        source_site="soa",
        title=TITLE,
        raw_bytes=raw,
        markdown="# " + TITLE,
        content_type="text/html",
        data_root=hub_root,
        **opts,
    )
    site_root = tmp_path / "site"
    db = postgres_url_for_path(site_root / "db")
    with closing(Storage(db, data_root=site_root)) as storage:
        _write_original(storage, URL, raw, receipt, V1_SEEN)
    target = apply_date_projection(
        {"schema_version": 1, "target": "china", "events": date_projection_page(0, **opts)},
        storage_factory=lambda: Storage(db, data_root=site_root),
    )
    preview = backfill_original_dates(hub_root, version_ids=[receipt["content_version_id"]], **opts)
    detail = get_file_detail(db_path=db, url=URL)
    (material,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert detail["published_time"] == material["published_time"] == "2026-11-09"
    assert get_file_markdown(db_path=db, url=URL)["markdown"]["markdown_content"] == "Fixture body"
    for pending in (target["pending_dates"], preview["pending"]):
        if conflicts:
            conflicts_by_kind = {item["semantic"]: item for item in pending}
            assert set(conflicts_by_kind) == {"revision", "document_version"}
            assert all(
                item["reason"] == "conflicting_dates"
                and item["version_id"] == receipt["content_version_id"]
                for item in pending
            )
            assert {
                fact["precision"] for fact in conflicts_by_kind["document_version"]["evidence"]
            } == {"month"}
        else:
            assert pending == []
    if not conflicts:
        (fact,) = detail["date_evidence"]["publication"]["evidence"]
        assert (
            fact["source_version"]
            == fact["describes_version"]
            == {"version_id": receipt["content_version_id"], "url": URL}
        )


@pytest.mark.parametrize("labelled", (False, True))
def test_each_time_uses_its_adjacent_visible_label(labelled):
    original, revision = (
        ("<strong>Published</strong>", "<span>Last updated</span>")
        if labelled
        else ("Published ", "Last updated ")
    )
    raw = _html(
        f'<p class="publication-dates">{original}<time datetime="2026-11-09">November 9, 2026</time> · {revision}<time datetime="2026-11-20">20/11/2026</time></p>'
    )
    dates = date_decision(extract_original_dates(raw, URL, TITLE)["evidence"])
    assert (dates["publication"]["value"], dates["revision"]["value"]) == (
        "2026-11-09",
        "2026-11-20",
    )


def test_old_same_site_url_first_seen_does_not_identify_member_at_publication(site_with_dates):
    storage, db, capture, sync = site_with_dates
    original = capture(URL, "2026-11-08")
    replacement = capture(URL, "2024-10-01")
    _write_original(storage, URL, *original, V1_SEEN)
    _write_original(
        storage, URL, *replacement, V2_SEEN, markdown="Published: 2024-10-01", date="2024-10-01"
    )
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        stored = storage.publish_weekly_snapshot(
            {**WEEK, "file_count": 1},
            members=storage.list_file_identities_first_seen_between(**WEEK),
        )
    sync()
    published = get_weekly_update_summary_files(
        db_path=db, snapshot_id=stored["id"], published_only=True
    )
    assert published["backfill_count"] == 1
    (row,) = shadow_weekly_dates(storage, stored["id"])["members"]
    assert row["snapshot_first_seen"] == V1_SEEN
    assert (
        row["version"] is None
        and row["date_evidence"]["reason"] == "weekly_member_version_unconfirmed"
    )


def test_new_weekly_freezes_verified_markdown_when_all_dates_are_delayed(site_with_dates):
    storage, db, capture, sync = site_with_dates
    original = capture(URL, "2026-11-08")
    replacement = capture(URL, "2024-10-01")
    unresolved_url = URL + "unconfirmed/"
    _write_original(
        storage, URL, *original, V1_SEEN, markdown="Published: 2026-11-08", date="2026-11-08"
    )
    _write_original(storage, unresolved_url, *capture(unresolved_url, "2026-11-08"), V1_SEEN)
    stored = generate_weekly_update_summary(db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK)
    before = get_weekly_update_summary_files(
        db_path=db, snapshot_id=stored["id"], published_only=True
    )
    assert (before["total"], before["backfill_count"]) == (1, 0)
    _write_original(
        storage, URL, *replacement, V2_SEEN, markdown="Published: 2024-10-01", date="2024-10-01"
    )
    sync()
    after = get_weekly_update_summary_files(
        db_path=db, snapshot_id=stored["id"], published_only=True
    )
    assert (after["total"], after["backfill_count"]) == (1, 0)
    frozen = stored["metadata"]["weekly_original_dates_v1"]
    assert frozen[URL]["version"]["version_id"] == original[1]["content_version_id"]
    assert frozen[unresolved_url]["date_evidence"]["status"] == "pending"
    assert shadow_weekly_dates(storage, stored["id"])["after"]["new"] == 2
    rebuilt = generate_weekly_update_summary(
        db_path=db, storage=storage, now=WEEK_CLOSE, force=True, **WEEK
    )
    assert rebuilt["id"] != stored["id"]
    assert (
        rebuilt["metadata"]["weekly_original_dates_v1"][URL]["version"]["version_id"]
        == replacement[1]["content_version_id"]
    )
    assert (
        get_weekly_update_summary_files(db_path=db, snapshot_id=stored["id"], published_only=True)[
            "total"
        ]
        == 1
    )


@pytest.mark.parametrize(
    ("case", "expected"),
    (
        ("multiple_entities", None),
        ("different_attachment", None),
        ("conflicting_subject_url", None),
        ("split_subject_url", None),
        ("wrong_page_fragment", None),
        ("wrong_language", None),
        ("missing_relation", None),
        ("exact_attachment", "2026-11-09"),
    ),
)
def test_structured_report_dates_require_the_confirmed_pdf_subject(
    report_dates_at_site, case, expected
):
    storage, db, body, intro, sync = report_dates_at_site
    pdf = body(V1_SEEN)
    webpage = {
        "@type": "WebPage",
        "@id": "#webpage",
        "url": PAGE,
        "name": TITLE,
        "datePublished": "2026-11-23",
    }
    subject = {
        "@type": "Report",
        "@id": "#report",
        "headline": TITLE,
        "mainEntityOfPage": {"@id": "#webpage"},
        "datePublished": "2026-11-09",
    }
    other = "https://www.soa.org/research/other-version.pdf"
    report_entries = [subject]
    if case == "multiple_entities":
        report_entries.append({**subject, "@id": "#other-report"})
    elif case == "different_attachment":
        subject["url"] = other
    elif case == "conflicting_subject_url":
        subject["url"] = PDF
        report_entries.append({**subject, "url": other})
    elif case == "split_subject_url":
        report_entries.append({"@id": "#report", "url": other})
    elif case == "wrong_page_fragment":
        subject["mainEntityOfPage"] = {"@id": "#report"}
    elif case == "wrong_language":
        subject.update(url=PDF, inLanguage="zh-CN")
    elif case == "exact_attachment":
        subject["url"] = PDF + "#page=1"
        report_entries.append({**subject, "@id": "#other-report", "url": other})
    graph = json.dumps({"@graph": [webpage, *report_entries]})
    page = intro(
        pdf,
        V2_SEEN,
        None,
        head=f'<script type="application/ld+json">{graph}</script>',
        confirm=case != "missing_relation",
    )
    assert sync()["date_revision"] == 2
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-23"
    assert get_file_detail(db_path=db, url=PDF)["published_time"] is None
    assert get_file_markdown(db_path=db, url=PDF)["markdown"]["markdown_content"] == "Fixture body"
    items = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))["files"]
    report = next(row for row in items if row["url"] == PDF)
    assert report["published_time"] == expected
    if expected:
        (proof,) = report["date_evidence"]["publication"]["evidence"]
        assert proof["report_subject"] == PAGE + "#report"
        assert proof["described_url"] == PDF
        assert proof["source_version"]["version_id"] == page["content_version_id"]
        assert proof["describes_version"]["version_id"] == pdf["content_version_id"]


@pytest.mark.parametrize(
    ("case", "expected"),
    (
        ("flat", "2026-11-09"),
        ("main_entity", "2026-11-09"),
        ("wrong_url", None),
        ("wrong_language", None),
        ("no_relation", None),
        ("multiple_entities", None),
        ("other_page", None),
        ("related", None),
    ),
)
def test_verified_webpage_can_date_its_direct_main_report(report_dates_at_site, case, expected):
    _, db, body, intro, sync = report_dates_at_site
    pdf = body(V1_SEEN)
    page = {
        "@type": "WebPage",
        "@id": "#landing",
        "url": PAGE,
        "name": TITLE,
        "inLanguage": "en",
        "datePublished": "2026-11-23",
    }
    report = {
        "@type": "Report",
        "@id": "#report",
        "name": TITLE,
        "url": PDF,
        "inLanguage": "en",
        "datePublished": "2026-11-09",
    }
    if case == "wrong_url":
        report["url"] = PDF + "?edition=other"
    elif case == "wrong_language":
        report["inLanguage"] = "zh"
    if case == "flat":
        data = {"@graph": [page, {**report, "mainEntityOfPage": {"@id": "#landing"}}]}
    elif case == "multiple_entities":
        data = {
            **page,
            "mainEntity": [report, {**report, "@id": "#another", "datePublished": "2026-11-08"}],
        }
    elif case == "other_page":
        data = {
            "@graph": [
                page,
                {
                    **page,
                    "@id": "https://example.com/not-the-page",
                    "url": "https://example.com/not-the-page",
                    "mainEntity": report,
                },
            ]
        }
    elif case == "related":
        data = {**page, "mentions": report}
    else:
        data = {**page, "mainEntity": report}
    source = intro(
        pdf,
        V2_SEEN,
        None,
        head=f'<script type="application/ld+json">{json.dumps(data)}</script>',
        confirm=case != "no_relation",
    )
    result = sync(review_versions=(source["content_version_id"],))
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-23"
    assert get_file_detail(db_path=db, url=PDF)["published_time"] is None
    assert get_file_markdown(db_path=db, url=PAGE)["markdown"]["markdown_content"] == "Fixture body"
    assert get_file_markdown(db_path=db, url=PDF)["markdown"]["markdown_content"] == "Fixture body"
    material = next(
        row
        for row in list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
            "files"
        ]
        if row["url"] == PDF
    )
    assert material["published_time"] == expected
    pending = [row for row in result["hub_preview"]["pending"] if row.get("scope") == "report"]
    if case in {"wrong_url", "no_relation", "multiple_entities"}:
        assert pending
    elif case in {"wrong_language", "other_page", "related"}:
        assert not pending
    if expected:
        (proof,) = material["date_evidence"]["publication"]["evidence"]
        path = "$.@graph[1].datePublished" if case == "flat" else "$.mainEntity.datePublished"
        assert proof["location"].endswith(path)
        assert proof["source_version"]["version_id"] == source["content_version_id"]
        assert proof["describes_version"]["version_id"] == pdf["content_version_id"]
        assert not pending


def test_microdata_report_scope_keeps_distinct_subject_and_publication():
    raw = (
        f'<html lang="en"><head><link rel="canonical" href="{PAGE}"></head><body>'
        f'<main itemscope itemtype="https://schema.org/WebPage" itemid="{PAGE}#page">'
        f'<h1 itemprop="name">{TITLE}</h1><meta itemprop="datePublished" content="2026-11-23">'
        f'<article itemscope itemtype="https://schema.org/Report" itemid="{PAGE}#report">'
        f'<meta itemprop="name" content="{TITLE}"><link itemprop="mainEntityOfPage" href="#page">'
        f'<link itemprop="url" href="{PDF}"><meta itemprop="datePublished" content="2026-11-09">'
        f'<a href="{PDF}">{TITLE}</a></article></main></body></html>'
    ).encode()
    page, report = extract_original_dates(raw, PAGE, TITLE)["evidence"]
    assert (page["scope"], page["value"]) == ("original", "2026-11-23")
    assert (
        report["scope"],
        report["value"],
        report["report_subject"],
        report["described_url"],
    ) == (
        "report",
        "2026-11-09",
        PAGE + "#report",
        PDF,
    )


@pytest.mark.parametrize(
    ("attachment", "page_evidence", "language", "expected"),
    (
        (True, None, "en", {("report", "2026-11-09")}),
        (True, "structured", "en", {("report", "2026-11-09"), ("original", "2026-11-23")}),
        (True, "visible", "en", {("report", "2026-11-09"), ("original", "2026-11-23")}),
        (False, None, "en", {("original", "2026-11-09")}),
        (True, "structured", "fr", {("original", "2026-11-23")}),
    ),
)
def test_self_referencing_microdata_report_does_not_date_its_introduction(
    attachment, page_evidence, language, expected
):
    webpage = ""
    if page_evidence == "structured":
        item = {"@type": "WebPage", "name": TITLE, "url": PAGE, "datePublished": "2026-11-23"}
        webpage = f'<script type="application/ld+json">{json.dumps(item)}</script>'
    pdf_link = f'<a href="{PDF}" type="application/pdf">{TITLE}</a>' if attachment else ""
    byline = "<p>Published: 2026-11-23</p>" if page_evidence == "visible" else ""
    raw = (
        f'<html lang="en"><head><link rel="canonical" href="{PAGE}">{webpage}</head>'
        f'<body><main itemscope itemtype="https://schema.org/Report" itemid="{PAGE}">'
        f'<h1 itemprop="name">{TITLE}</h1><meta itemprop="inLanguage" content="{language}">'
        f'<meta itemprop="datePublished" content="2026-11-09">{byline}{pdf_link}</main></body></html>'
    ).encode()
    facts = extract_original_dates(raw, PAGE, TITLE)["evidence"]
    assert {(fact["scope"], fact["value"]) for fact in facts} == expected
    if ("report", "2026-11-09") in expected:
        (claim,) = [fact for fact in facts if fact["scope"] == "report"]
        assert claim["subject_unconfirmed"] is True
        assert claim["location"] == "/html/body/main/meta[2]/@content"


@pytest.mark.parametrize("encoding", ("microdata", "jsonld"))
@pytest.mark.parametrize(
    ("link_pdf", "page_revision", "report_revision", "expected_scope"),
    (
        (True, None, "2026-11-20", "report"),
        (True, None, "2026-11-09", "report"),
        (True, "2026-11-20", "2026-11-20", "original"),
        (True, "2026-11-21", "2026-11-20", "report"),
        (False, None, "2026-11-20", "original"),
    ),
)
def test_self_report_requires_independent_page_confirmation_per_date(
    encoding, link_pdf, page_revision, report_revision, expected_scope
):
    visible = "<p>Published: 2026-11-09</p>"
    if page_revision:
        visible += f"<p>Last updated: {page_revision}</p>"
    if link_pdf:
        visible += f'<a href="{PDF}" type="application/pdf">{TITLE}</a>'
    if encoding == "microdata":
        raw = (
            f'<html lang="en"><head><link rel="canonical" href="{PAGE}"></head>'
            f'<body><main itemscope itemtype="https://schema.org/Report" itemid="{PAGE}">'
            f'<h1 itemprop="name">{TITLE}</h1>'
            '<meta itemprop="datePublished" content="2026-11-09">'
            f'<meta itemprop="dateModified" content="{report_revision}">{visible}</main></body></html>'
        ).encode()
    else:
        report = {
            "@type": "Report",
            "name": TITLE,
            "url": PAGE,
            "datePublished": "2026-11-09",
            "dateModified": report_revision,
        }
        raw = _html(
            visible,
            url=PAGE,
            head=f'<script type="application/ld+json">{json.dumps(report)}</script>',
        )
    facts = extract_original_dates(raw, PAGE, TITLE)["evidence"]
    (claim,) = [
        fact
        for fact in facts
        if fact["semantic"] == "revision"
        and fact["location"].endswith(("/@content", ".dateModified"))
    ]
    assert claim["scope"] == expected_scope
    assert claim.get("subject_unconfirmed", False) == (expected_scope == "report")
    own = date_decision([fact for fact in facts if fact["scope"] == "original"])
    assert own["publication"]["value"] == "2026-11-09"
    if not page_revision and expected_scope == "report":
        assert "revision" not in own
    else:
        assert own["revision"]["value"] == (page_revision or report_revision)


def test_matching_json_ld_identifies_original_without_canonical_tag():
    structured = {
        "@type": "NewsArticle",
        "headline": TITLE,
        "url": URL,
        "datePublished": "2026-11-09",
    }

    def html(item, head="", body=""):
        return (
            f'<html lang="en"><head>{head}<script type="application/ld+json">{json.dumps(item)}</script></head>'
            f"<body><main><h1>{TITLE}</h1>{body}</main></body></html>"
        ).encode()

    result = extract_original_dates(html(structured), URL, TITLE)
    (fact,) = result["evidence"]
    assert (fact["value"], fact["precision"], fact["excerpt"], fact["location"]) == (
        "2026-11-09",
        "day",
        "2026-11-09",
        "/html/head/script#$.datePublished",
    )
    conflicting = html(structured, body='<p class="publication-date">Published: 2026-11-10</p>')
    assert (
        date_decision(extract_original_dates(conflicting, URL, TITLE)["evidence"])["publication"][
            "reason"
        ]
        == "conflicting_dates"
    )
    for raw in (
        html(structured, head='<link rel="canonical" href="https://publisher.example/another">'),
        html({**structured, "url": "https://publisher.example/another"}),
        html({**structured, "mainEntityOfPage": "https://publisher.example/another"}),
        html({key: value for key, value in structured.items() if key != "url"}),
    ):
        assert not extract_original_dates(raw, URL, TITLE)["evidence"]


@pytest.mark.parametrize(
    ("case", "expected"),
    (
        ("one_report", "2026-11-09"),
        ("shared_landing_url", None),
        ("no_confirmed_relation", None),
    ),
)
def test_report_landing_url_does_not_identify_it_as_the_page(report_dates_at_site, case, expected):
    _, db, make_body, intro, sync = report_dates_at_site
    body = make_body(V1_SEEN)
    report = {
        "@type": "Report",
        "headline": TITLE,
        "url": PAGE,
        "inLanguage": "en",
        "mainEntityOfPage": {"@id": PAGE},
        "datePublished": "2026-11-09",
    }
    reports = [report]
    if case == "shared_landing_url":
        reports.append({**report, "datePublished": "2026-11-09"})
    graph = json.dumps({"@graph": reports})
    intro(
        body,
        V2_SEEN,
        None,
        own_day="2026-11-23",
        head=f'<script type="application/ld+json">{graph}</script>',
        confirm=case != "no_confirmed_relation",
    )
    sync()
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-23"
    rows = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))["files"]
    material = next(row for row in rows if row["url"] == PDF)
    assert material["published_time"] == expected


def test_array_json_ld_types_keep_original_report_and_other_entity_scopes():
    structured = {
        "@type": ["Article", "Report"],
        "headline": TITLE,
        "url": URL,
        "datePublished": "2026-11-09",
        "inLanguage": "en-US",
    }

    def read(item):
        script = f'<script type="application/ld+json">{json.dumps(item)}</script>'
        return extract_original_dates(_html("", head=script), URL, TITLE)["evidence"]

    (fact,) = read(structured)
    assert (fact["scope"], fact["value"], fact["location"]) == (
        "original",
        "2026-11-09",
        "/html/head/script#$.datePublished",
    )
    (report,) = read({key: value for key, value in structured.items() if key != "url"})
    assert report["scope"] == "report"
    for item in (
        {**structured, "url": "https://publisher.example/another"},
        {**structured, "headline": f"{TITLE} – Chinese translation"},
        {**structured, "inLanguage": "zh-CN"},
        {**structured, "@type": ["Event", "Report"]},
    ):
        assert not read(item)


@pytest.mark.parametrize("page_claim", ("byline", "graph", "unconfirmed_page_date"))
def test_same_url_report_claim_without_body_identity_stays_under_review(
    report_dates_at_site, page_claim
):
    _, db, body, intro, sync = report_dates_at_site
    pdf = body(V1_SEEN)
    report = {
        "@type": "Report",
        "name": TITLE,
        "url": PAGE,
        "inLanguage": "en",
        "datePublished": "2026-11-09",
    }
    graph = [report]
    if page_claim == "graph":
        graph.append(
            {"@type": "WebPage", "name": TITLE, "url": PAGE, "datePublished": "2026-11-23"}
        )
    payload = json.dumps({"@graph": graph})
    page = intro(
        pdf,
        V2_SEEN,
        None,
        own_day="2026-11-23" if page_claim == "byline" else None,
        head=f'<script type="application/ld+json">{payload}</script>',
    )
    received = sync(review_versions=(page["content_version_id"],))
    own_date = None if page_claim == "unconfirmed_page_date" else "2026-11-23"
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == own_date
    assert get_file_detail(db_path=db, url=PDF)["published_time"] is None
    (material,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert material["published_time"] is None
    assert get_file_markdown(db_path=db, url=PDF)["markdown"]["markdown_content"] == "Fixture body"
    (pending,) = [row for row in received["pending_dates"] if row.get("scope") == "report"]
    (fact,) = pending["evidence"]
    assert pending["version_id"] == page["content_version_id"]
    assert pending["reason"] == "report_subject_unconfirmed"
    assert (fact["excerpt"], fact["precision"]) == ("2026-11-09", "day")
    preview = received["hub_preview"]
    assert preview["changed"] == 0
    assert [entry for entry in preview["pending"] if entry.get("scope") == "report"] == [pending]


def test_standalone_report_self_identity_preserves_original_byline():
    report = {"@type": "Report", "url": PAGE, "name": TITLE, "datePublished": "2026-11-09"}
    raw = _html(
        "<p>Published: November 9, 2026</p>",
        url=PAGE,
        head=f'<script type="application/ld+json">{json.dumps(report)}</script>',
    )
    proof = extract_original_dates(raw, PAGE, TITLE)
    assert {fact["scope"] for fact in proof["evidence"]} == {"original"}
    assert date_decision(proof["evidence"])["publication"]["value"] == "2026-11-09"


@pytest.mark.parametrize(
    ("body", "status"),
    (
        (f'<a href="{PDF}" type="application/pdf">Download the full report (PDF)</a>', "pending"),
        (
            '<a href="/download?id=123" type="application/pdf; charset=UTF-8" aria-label="Read the report">↓</a>',
            "pending",
        ),
        (
            f'<footer><a href="{PDF}" type="application/pdf">Download the full report (PDF)</a></footer>',
            "verified",
        ),
        ("<p>The report is presented in full here.</p>", "verified"),
    ),
)
def test_same_url_report_subject_considers_main_content_pdf_downloads(body, status):
    report = {"@type": "Report", "name": TITLE, "url": PAGE, "datePublished": "2026-11-09"}
    html = _html(
        body, url=PAGE, head=f'<script type="application/ld+json">{json.dumps(report)}</script>'
    )
    facts = extract_original_dates(html, PAGE, TITLE)["evidence"]
    assert (
        date_decision([fact for fact in facts if fact["scope"] == "original"])["publication"][
            "status"
        ]
        == status
    )
    if status == "pending":
        (fact,) = facts
        assert (fact["scope"], fact["value"], fact["subject_unconfirmed"]) == (
            "report",
            "2026-11-09",
            True,
        )


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        (f'<a href="/download?id=519" download="full-report.pdf">{TITLE}</a>', "pending"),
        ('<a href="/get?item=519" download="full-report.pdf"></a>', "pending"),
        (f'<object data="{PDF}" type="application/pdf"><p>{TITLE}</p></object>', "pending"),
        ('<iframe src="/reader?id=519" type="application/pdf"></iframe>', "pending"),
        (f'<embed src="{PDF}">', "pending"),
        (f'<nav><object data="{PDF}" type="application/pdf"></object></nav>', "verified"),
        (f'<footer><object data="{PDF}" type="application/pdf"></object></footer>', "verified"),
        (f'<a href="{PDF}" hreflang="fr" type="application/pdf">{TITLE}</a>', "verified"),
    ),
)
def test_same_url_report_date_respects_pdf_entry_type_location_and_language(body, expected):
    metadata = {"@type": "Report", "name": TITLE, "url": PAGE, "datePublished": "2026-11-09"}
    raw = _html(
        body, url=PAGE, head=f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
    )
    extracted = extract_original_dates(raw, PAGE, TITLE)
    own = [fact for fact in extracted["evidence"] if fact["scope"] == "original"]
    assert date_decision(own, extracted["reason"])["publication"]["status"] == expected
    if expected == "pending":
        (report,) = extracted["evidence"]
        assert (report["scope"], report["subject_unconfirmed"], report["value"]) == (
            "report",
            True,
            "2026-11-09",
        )


def test_pdf_attachment_does_not_hide_independent_page_publication():
    metadata = {"@type": "Report", "name": TITLE, "url": PAGE, "datePublished": "2026-11-09"}
    raw = _html(
        f'<p>Published: 2026-11-23</p><object data="{PDF}" type="application/pdf"></object>',
        url=PAGE,
        head=f'<script type="application/ld+json">{json.dumps(metadata)}</script>',
    )
    facts = extract_original_dates(raw, PAGE, TITLE)["evidence"]
    assert {(fact["scope"], fact["value"]) for fact in facts} == {
        ("original", "2026-11-23"),
        ("report", "2026-11-09"),
    }


@pytest.mark.parametrize("wrong_target", (False, True))
def test_report_date_pending_review_recomputes_after_relationship_delivery(
    report_dates_at_site, wrong_target
):
    _, db, body, intro, sync = report_dates_at_site
    pdf = body(V1_SEEN, "2026-11-10")
    report = {
        "@type": "Report",
        "@id": "#report",
        "headline": TITLE,
        "mainEntityOfPage": {"@id": PAGE},
        "datePublished": "2026-11-09",
    }
    if wrong_target:
        report["url"] = "https://www.soa.org/research/unrelated.pdf"
    head = f'<script type="application/ld+json">{json.dumps(report)}</script>'
    page = intro(pdf, V2_SEEN, None, own_day="2026-11-23", head=head, confirm=False)
    version = page["content_version_id"]

    def review(*, after=0, pending_after=0):
        return sync(date_from=after, review_versions=(version,), pending_after=pending_after)

    def report_pending(rows):
        return [row for row in rows if row.get("scope") == "report"]

    first = review()
    (pending,) = report_pending(first["pending_dates"])
    assert report_pending(first["hub_preview"]["pending"]) == [pending]
    assert pending["version_id"] == version and pending["sha256"] == page["raw_sha256"]
    (fact,) = pending["evidence"]
    assert (fact["excerpt"], fact["precision"], fact["report_subject"]) == (
        "2026-11-09",
        "day",
        PAGE + "#report",
    )
    assert fact["location"].endswith(".datePublished")
    assert not report_pending(review(after=2, pending_after=version)["pending_dates"])
    assert report_pending(review(after=2, pending_after=version - 1)["pending_dates"]) == [pending]

    linked = intro(pdf, V2_SEEN, None, own_day="2026-11-23", head=head)
    assert linked["content_version_id"] == version
    after = review(after=2)
    assert after["date_revision"] == 2
    assert after["hub_preview"]["changed"] == 0
    unresolved = [pending] if wrong_target else []
    assert report_pending(after["pending_dates"]) == unresolved
    assert report_pending(after["hub_preview"]["pending"]) == unresolved
    assert review(after=2) == after
    assert get_file_detail(db_path=db, url=PDF)["published_time"] == "2026-11-10"
    assert get_file_detail(db_path=db, url=PAGE)["published_time"] == "2026-11-23"
    (material,) = list_files(db_path=db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert material["published_time"] == "2026-11-10"
    assert material["date_evidence"]["publication"]["value"] == "2026-11-10"


def test_report_date_needs_one_body_version_but_accepts_repeated_exact_links():
    page = {
        "source_version": {"version_id": 1, "url": PAGE, "sha256": "1" * 64},
        "title": TITLE,
        "extraction": {
            "kind": "html",
            "language": "en",
            "reason": None,
            "evidence": [
                {"scope": "report", "report_subject": PAGE + "#report"},
            ],
        },
    }
    bodies = {}
    links = []
    for index in (2, 3):
        sha = str(index) * 64
        bodies[index] = {
            "source_version": {"version_id": index, "url": PDF, "sha256": sha},
            "title": TITLE,
            "extraction": {"kind": "pdf", "language": "en", "reason": None},
        }
        links.append(
            (
                str(index),
                {
                    "page_version_id": 1,
                    "page_url": PAGE,
                    "page_sha256": "1" * 64,
                    "page_title": TITLE,
                    "target_version_id": index,
                    "resolved_url": PDF,
                    "target_sha256": sha,
                    "status": "confirmed",
                    "role": "primary",
                    "language": "en",
                    "page_language": "en",
                },
            )
        )
    assert report_date_bindings(page, links, bodies.get) == {}
    assert report_date_bindings(page, links, {2: bodies[2]}.get) == {}
    duplicate = ("another-anchor", links[0][1])
    assert report_date_bindings(page, [links[0], duplicate], bodies.get) == {
        0: (bodies[2]["source_version"], ["2", "another-anchor"])
    }


@pytest.mark.parametrize(
    ("translated_first", "historical"), ((True, False), (False, False), (True, True))
)
def test_original_title_is_verified_independent_of_title_observation_order(
    tmp_path, translated_first, historical
):
    target_hub = _database(tmp_path, "title-variant-hub")
    options = {"database_url": target_hub, "schema": _schema(target_hub)}
    hub_root = tmp_path / "hub"
    hub.apply_content_hub_schema(**options)
    zh_title = "\u4eba\u5de5\u667a\u80fd\u4e0e\u786e\u5b9a\u63d0\u7f34\u8ba1\u5212"
    raw = _html('<p class="publication-date">Published November 9, 2026</p>')

    def record(title):
        return hub.ingest_live_article(
            canonical_url=URL,
            source_page_url=URL,
            source_site="soa",
            title=title,
            raw_bytes=raw,
            markdown=f"# {title}",
            content_type="text/html",
            data_root=hub_root,
            **options,
        )

    order = (zh_title, TITLE) if translated_first else (TITLE, zh_title)
    original = record(order[0])
    if historical:
        with patch("ai_actuarial.publication_date_hub.capture_original_dates"):
            later = record(order[1])
    else:
        later = record(order[1])
    version = original["content_version_id"]
    assert version == later["content_version_id"]
    before = date_projection_page(0, **options)
    lookup = {"version_ids": [version], **options}
    preview = backfill_original_dates(hub_root, **lookup)["versions"][0]
    assert preview["title"] == TITLE
    assert preview["dates"]["publication"]["value"] == "2026-11-09"
    assert backfill_original_dates(hub_root, **lookup, apply=True)["changed"] == int(historical)
    after = date_projection_page(0, **options)
    assert len(after) == (2 if translated_first else 1)
    assert after[-1]["title"] == TITLE
    assert backfill_original_dates(hub_root, **lookup, apply=True)["changed"] == 0
    assert record(TITLE)["already_imported"]
    assert date_projection_page(0, **options) == after
    if not historical:
        assert before == after

    for target, title, seen, expected in (
        ("china", zh_title, V1_SEEN, None),
        ("overseas", TITLE, V2_SEEN, "2026-11-09"),
    ):
        site = tmp_path / target
        db = postgres_url_for_path(site / "db")
        with closing(Storage(db, data_root=site)) as storage:
            _write_original(
                storage,
                URL,
                raw,
                original,
                seen,
                title=title,
                markdown="Published: 2026-11-09",
                date="2026-11-09",
            )
        apply_date_projection(
            {"schema_version": 1, "target": target, "events": after},
            storage_factory=lambda: Storage(db, data_root=site),
        )
        detail = get_file_detail(db_path=db, url=URL)
        assert (detail["published_time"], detail["first_seen"]) == (expected, seen)
        assert detail["publication_date"] == expected
        assert detail["date_evidence"]["publication"]["status"] == (
            "verified" if expected else "pending"
        )


def test_multiple_distinct_titles_on_same_pdf_cover_remain_pending(tmp_path):
    target_hub = _database(tmp_path, "cover-titles-hub")
    options = {"database_url": target_hub, "schema": _schema(target_hub)}
    hub_root = tmp_path / "hub"
    hub.apply_content_hub_schema(**options)
    alternative = "Different Official Report Title"
    raw = _cover(TITLE, TITLE, alternative, "Published: November 9, 2026")
    receipts = []
    for title in (alternative, TITLE):
        receipts.append(
            hub.ingest_live_article(
                canonical_url=PDF,
                source_page_url=PAGE,
                source_site="soa",
                title=title,
                raw_bytes=raw,
                content_type="application/pdf",
                markdown=f"# {title}",
                data_root=hub_root,
                **options,
            )
        )
    version = receipts[0]["content_version_id"]
    assert receipts[1]["content_version_id"] == version
    events = date_projection_page(0, **options)
    latest = events[-1]
    assert latest["extraction"]["reason"] == "original_title_ambiguous"
    assert set(latest["title_candidates"]) == {TITLE, alternative}
    assert (
        backfill_original_dates(hub_root, **options, version_ids=[version], apply=True)["changed"]
        == 0
    )
    site = tmp_path / "china"
    db = postgres_url_for_path(site / "db")
    with closing(Storage(db, data_root=site)) as storage:
        _write_original(storage, PDF, raw, receipts[0], V1_SEEN, title=alternative)
    delivery = apply_date_projection(
        {"schema_version": 1, "target": "china", "events": events},
        storage_factory=lambda: Storage(db, data_root=site),
    )
    assert delivery["pending_dates"][0]["reason"] == "original_title_ambiguous"
    assert get_file_detail(db_path=db, url=PDF)["published_time"] is None


def test_open_graph_can_prove_original_identity_and_keeps_both_date_locations():
    def read(ref, title=TITLE, *, canonical=None, second_url=None):
        head = (
            f'<meta property="og:url" content="{ref}"><meta property="og:title" content="{title}">'
        )
        if canonical:
            head += f'<link rel="canonical" href="{canonical}">'
        if second_url:
            head += f'<meta property="og:url" content="{second_url}">'
        head += '<meta property="article:published_time" content="2026-11-09">'
        raw = (
            f'<html lang="en"><head>{head}</head><body><main><h1>{TITLE}</h1>'
            '<p class="publication-date">Published November 9, 2026</p></main></body></html>'
        ).encode()
        return extract_original_dates(raw, URL, TITLE)

    assert {
        (fact["location"], fact["value"], fact["precision"]) for fact in read(URL)["evidence"]
    } == {
        ("/html/head/meta[3]/@content", "2026-11-09", "day"),
        ("/html/body/main/p", "2026-11-09", "day"),
    }
    other = "https://www.soa.org/other-article/"
    for extracted in (
        read(other),
        read(URL, "A Different Report"),
        read(other, canonical=URL),
        read(URL, second_url=other),
    ):
        assert extracted["reason"] == "original_page_identity_conflict"
        assert not extracted["evidence"]


@pytest.mark.parametrize(
    ("citation_title", "citation_url", "own_date", "expected"),
    (
        (TITLE, URL, "", "2024-11-21"),
        (TITLE, None, "", "2024-11-21"),
        (None, None, "", None),
        ("A Different Report", URL, "", None),
        (TITLE, PDF, "", None),
        ("A Different Report", PDF, "Published: November 9, 2026", "2026-11-09"),
    ),
)
def test_citation_meta_requires_own_bibliographic_subject(
    citation_title, citation_url, own_date, expected
):
    header = '<meta name="citation_publication_date" content="2024-11-21">'
    if citation_title:
        header += f'<meta name="citation_title" content="{citation_title}">'
    if citation_url:
        prop = "citation_public_url" if citation_url == URL else "citation_pdf_url"
        header += f'<meta name="{prop}" content="{citation_url}">'
    result = extract_original_dates(
        _html(f'<p class="publication-date">{own_date}</p>', head=header), URL, TITLE
    )
    assert (
        date_decision(result["evidence"], result["reason"])["publication"].get("value") == expected
    )


def test_cambridge_online_byline_is_publication_evidence_for_its_article():
    url = "https://www.cambridge.org/core/journals/annals/article/report/" + "A" * 32
    byline = "Published online by Cambridge University Press: <strong>29 December 2026</strong>"
    for page, body, expected in (
        (url, f'<div class="row published-date"><p>{byline}</p></div>', "2026-12-29"),
        (url, f'<div class="row published-date" hidden><p>{byline}</p></div>', None),
        (url, f"<p>{byline}</p>", None),
        (URL, f'<div class="row published-date"><p>{byline}</p></div>', None),
    ):
        result = extract_original_dates(_html(body, url=page), page, TITLE)
        publication = date_decision(result["evidence"], result["reason"])["publication"]
        assert publication.get("value") == expected


def test_pending_dates_can_be_traversed_past_newer_successful_deliveries(site_with_dates):
    storage, _, capture, sync = site_with_dates
    first_missing = capture(URL + "first-missing/", "2026-11-08")[1]["content_version_id"]
    assert [item["version_id"] for item in sync()["pending_dates"]] == [first_missing]
    for index in range(100):
        newer = URL + f"valid-{index}/"
        _write_original(storage, newer, *capture(newer, "2026-11-08"), V1_SEEN)
    last_missing = capture(URL + "last-missing/", "2026-11-08")[1]["content_version_id"]
    sync(after=1, limit=100)
    result = sync(after=101)
    assert result["date_revision"] == 102
    assert [item["version_id"] for item in result["pending_dates"]] == [first_missing]
    following = sync(after=102, pending_after=result["pending_dates_next_after_version"])
    assert [item["version_id"] for item in following["pending_dates"]] == [last_missing]
    assert following.get("pending_dates_next_after_version") is None
    sparse = sync(after=102, pending_after=first_missing)
    assert (
        sparse["pending_dates"] == [] and sparse["pending_dates_next_after_version"] < last_missing
    )


def test_generated_weekly_freezes_current_version_after_normal_same_week_replacement(
    site_with_dates,
):
    storage, db, capture, sync = site_with_dates
    first = "2026-12-07T12:00:00+00:00"
    revised = "2026-12-09T12:00:00+00:00"
    period = {"period_start": "2026-12-07T00:00:00Z", "period_end": "2026-12-14T00:00:00Z"}
    closed = datetime.fromisoformat(period["period_end"])
    original = capture(URL, "2026-11-08")
    replacement = capture(URL, "2024-10-01")
    _write_original(storage, URL, *original, first)
    sync(limit=1)
    old = generate_weekly_update_summary(
        db_path=db,
        storage=storage,
        now=closed,
        **{**period, "period_start": "2026-12-06T00:00:00Z"},
    )
    assert (
        old["metadata"]["weekly_original_dates_v1"][URL]["version"]["version_id"]
        == original[1]["content_version_id"]
    )
    _write_original(storage, URL, *replacement, revised)
    sync(after=1)
    current = storage.get_file_with_catalog(URL)
    assert (current["sha256"], current["first_seen"], current["last_seen"]) == (
        replacement[1]["raw_sha256"],
        first,
        revised,
    )
    newer = generate_weekly_update_summary(db_path=db, storage=storage, now=closed, **period)
    assert newer["files"][0]["first_seen"] == first
    for snapshot, expected, day, timing, version_seen in (
        (newer, replacement, "2024-10-01", "backfill", revised),
        (old, original, "2026-11-08", "new", first),
    ):
        version_id = expected[1]["content_version_id"]
        frozen = snapshot["metadata"]["weekly_original_dates_v1"][URL]
        (replay,) = shadow_weekly_dates(storage, snapshot["id"])["members"]
        for item in (frozen, replay):
            assert (
                item["version"]["version_id"],
                item["published_time"],
                item["timing"],
                item["first_seen"],
            ) == (version_id, day, timing, version_seen)
            assert item["snapshot_first_seen"] == first
    assert (
        get_weekly_update_summary_files(db_path=db, snapshot_id=newer["id"], published_only=True)[
            "backfill_count"
        ]
        == 1
    )
    from ai_actuarial.local_weekly_publication import _snapshot_material_intake

    flow = runtime._load_flow_module()
    for same_identity in (True, False):
        ids = [str(item[1]["content_version_id"]) for item in (original, replacement)]
        receipts = {}
        for index, ((_, version), seen) in enumerate(
            zip((original, replacement), (first, revised), strict=True)
        ):
            run_id, day = str(index + 1) * 64, seen[:10]
            run = {
                "run_id": run_id,
                "observed_at": seen,
                "status": "complete",
                "observation_only": False,
                "changes": [],
                "material_events": [
                    {
                        "event": "intake" if index == 0 else "revision",
                        "version_id": ids[index],
                        "material_id": ids[0] if same_identity else ids[index],
                        "url": URL,
                        "raw_sha256": version["raw_sha256"],
                        "targets": {
                            "china": {
                                "status": "acknowledged",
                                "material_status": "confirmed",
                                "receipt_id": f"china:{ids[index]}",
                                "first_seen": seen,
                                "first_seen_local_date": day,
                                "version_first_seen": seen,
                            }
                        },
                    }
                ],
            }
            receipts[(day, "soa")] = {"catalog_runs": [run]}
        utc_period = tuple(
            datetime.fromisoformat(period[key]) for key in ("period_start", "period_end")
        )
        week = flow._catalog_week(
            datetime.fromisoformat(revised).date(), receipts, utc_period=utc_period
        )
        projected = _snapshot_material_intake(
            week, newer["files"], [URL], newer["metadata"]["weekly_original_dates_v1"]
        )
        assert projected["file_count"] == projected["material_count"] == 1
        assert projected["materials"][0]["first_seen_utc"] == first
        assert projected["recommended_material_ids"] == [ids[0]]


def test_versioned_snapshot_freezes_late_members_before_their_date_delivery(site_with_dates):
    storage, db, capture, sync = site_with_dates
    late = URL + "later/"
    _write_original(storage, URL, *capture(URL, "2026-11-08"), V1_SEEN)
    _write_original(storage, late, *capture(late, "2026-11-11"), V1_SEEN)
    same = capture(late, "2026-11-11")
    sync(limit=1)
    stored = generate_weekly_update_summary(db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK)
    before = get_weekly_update_summary_files(
        db_path=db, snapshot_id=stored["id"], published_only=True
    )
    assert before["total"] == 1
    sync(after=1)
    _write_original(
        storage, late, *same, V2_SEEN, markdown="Published: 2026-11-11", date="2026-11-11"
    )
    after = get_weekly_update_summary_files(
        db_path=db, snapshot_id=stored["id"], published_only=True
    )
    assert after == before
    frozen = stored["metadata"]["weekly_original_dates_v1"][late]
    assert (
        frozen["timing"] == "other"
        and frozen["version"]["version_id"] == same[1]["content_version_id"]
    )
    replay = shadow_weekly_dates(storage, stored["id"])
    assert replay["after"]["new"] == 2


def test_unversioned_relay_receipt_cannot_disambiguate_same_week_versions(site_with_dates):
    storage, _, capture, sync = site_with_dates
    original = capture(URL, "2026-11-08")
    replacement = capture(URL, "2024-10-01")
    _write_original(storage, URL, *original, V1_SEEN)
    sync(limit=1)
    _write_original(storage, URL, *replacement, V2_SEEN)
    sync(after=1)
    sender_first_seen = "2026-11-25T12:03:00+00:00"
    stored = storage.publish_weekly_snapshot(
        {**WEEK, "file_count": 1}, members=[{"url": URL, "first_seen": sender_first_seen}]
    )
    for _, receipt in (original, replacement):
        supplied = {
            "url": URL,
            "version_id": receipt["content_version_id"],
            "sha256": receipt["raw_sha256"],
            "snapshot_first_seen": sender_first_seen,
        }
        (replay,) = shadow_weekly_dates(storage, stored["id"], bindings=[supplied])["members"]
        assert replay["date_evidence"]["reason"] == "weekly_member_version_unconfirmed"
        for invalid in (
            [supplied, supplied],
            [{key: value for key, value in supplied.items() if key != "sha256"}],
        ):
            with pytest.raises(ValueError, match="one exact version"):
                shadow_weekly_dates(storage, stored["id"], bindings=invalid)
    independent = {"url": URL, "version_id": original[1]["content_version_id"]}
    versioned = storage.publish_weekly_snapshot(
        {
            **WEEK,
            "period_start": "2026-11-22T00:00:00Z",
            "file_count": 1,
            "metadata": {
                "weekly_original_dates_v1": {
                    URL: {
                        "snapshot_first_seen": sender_first_seen,
                        "version": independent,
                        "timing": "new",
                        "published_time": "2026-11-08",
                    }
                }
            },
        },
        members=[{"url": URL, "first_seen": sender_first_seen}],
    )
    (item,) = shadow_weekly_dates(storage, versioned["id"])["members"]
    assert item["version"]["version_id"] == independent["version_id"]
    assert (item["first_seen"], item["snapshot_first_seen"], item["published_time"]) == (
        V1_SEEN,
        sender_first_seen,
        "2026-11-08",
    )
    short_period = storage.publish_weekly_snapshot(
        {**WEEK, "period_end": "2026-11-26T00:00:00Z", "file_count": 1},
        members=[{"url": URL, "first_seen": sender_first_seen}],
    )
    for bad_receipt in (supplied, {**supplied, "version_id": independent["version_id"]}):
        (item,) = shadow_weekly_dates(storage, short_period["id"], bindings=[bad_receipt])[
            "members"
        ]
        assert item["version"] is None
    with pytest.raises(ValueError, match="different snapshot first-seen"):
        shadow_weekly_dates(
            storage, short_period["id"], bindings=[{**supplied, "snapshot_first_seen": V2_SEEN}]
        )


def test_first_date_sync_after_replacement_can_read_a_bound_cached_original(site_with_dates):
    storage, _, capture, sync = site_with_dates
    original = capture(URL, "2026-11-08")
    replacement = capture(URL, "2024-10-01")
    unrelated_url = URL + "old-unbound/"
    unbound = capture(unrelated_url, "2025-05-21")
    unrelated_replacement = capture(unrelated_url, "2025-06-19")
    _write_original(storage, URL, *original, V1_SEEN)
    _write_original(storage, unrelated_url, *unbound, V1_SEEN, bind=False)
    with patch.object(Storage, "now", return_value="2026-11-26T12:00:00+00:00"):
        stored = storage.publish_weekly_snapshot(
            {**WEEK, "file_count": 1}, members=[{"url": URL, "first_seen": V1_SEEN}]
        )
    _write_original(storage, URL, *replacement, V2_SEEN)
    _write_original(storage, unrelated_url, *unrelated_replacement, V2_SEEN)
    cache = storage.data_root / f"{original[1]['raw_sha256']}.original"
    cache.write_bytes(b"damaged local original")
    first_sync = sync()
    assert first_sync["date_revision"] == 4
    unresolved = {item["version_id"]: item["reason"] for item in first_sync["pending_dates"]}
    assert unresolved[original[1]["content_version_id"]] == "local_original_checksum_mismatch"
    assert unresolved[unbound[1]["content_version_id"]] == "local_exact_original_missing"
    cache.write_bytes(original[0])
    resumed = sync(after=4)
    assert resumed["date_revision"] == 4 and resumed == sync(after=4)
    (old,) = shadow_weekly_dates(storage, stored["id"])["members"]
    assert (old["published_time"], old["timing"]) == ("2026-11-08", "new")
    assert storage.get_file_with_catalog(URL)["sha256"] == replacement[1]["raw_sha256"]


@pytest.mark.parametrize("history", ("unique", "known_other", "later_other", "unclear_arrival"))
def test_legacy_date_delivery_binds_only_a_verified_unique_site_arrival(site_with_dates, history):
    storage, db, capture, sync = site_with_dates
    raw, original = capture(URL, "2026-11-08")
    _write_original(storage, URL, raw, original, V1_SEEN, bind=False)
    if history == "known_other":
        capture(URL, "2026-11-10")
    elif history == "unclear_arrival":
        _write_original(storage, URL, raw, original, V2_SEEN, bind=False)
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = storage.publish_weekly_snapshot(
            WEEK, members=[{"url": URL, "first_seen": V1_SEEN}]
        )

    def shadow():
        return shadow_weekly_dates(storage, snapshot["id"])["members"][0]

    assert sync(limit=1)["date_revision"] == 1
    assert get_file_detail(db_path=db, url=URL)["first_seen"] == V1_SEEN
    if history in {"unique", "later_other"}:
        assert (shadow()["published_time"], shadow()["first_seen"]) == ("2026-11-08", V1_SEEN)
    if history == "later_other":
        capture(URL, "2026-11-10")
        assert sync(after=1)["date_revision"] == 2
    if history != "unique":
        assert shadow()["date_evidence"]["reason"] == "weekly_member_version_unconfirmed"


def test_snapshot_keeps_exact_legacy_date_binding_after_normal_replacement(site_with_dates):
    storage, db, capture, sync = site_with_dates
    original = capture(URL, "2026-11-08")
    _write_original(storage, URL, *original, V1_SEEN, bind=False)
    assert sync()["date_revision"] == 1
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    assert (
        snapshot["metadata"]["weekly_original_dates_v1"][URL]["version"]["version_id"]
        == (original[1]["content_version_id"])
    )
    replacement = capture(URL, "2024-10-01")
    _write_original(storage, URL, *replacement, "2026-12-02T12:00:00+00:00")
    assert sync(after=1)["date_revision"] == 2
    assert get_file_detail(db_path=db, url=URL)["published_time"] == "2024-10-01"
    (old,) = shadow_weekly_dates(storage, snapshot["id"])["members"]
    assert (old["published_time"], old["first_seen"]) == ("2026-11-08", V1_SEEN)


@pytest.mark.parametrize("replacement_before_sync", (False, True))
def test_snapshot_retains_original_identity_before_any_verified_binding(
    site_with_dates, replacement_before_sync
):
    storage, db, capture, sync = site_with_dates
    raw, original = capture(URL, "2026-11-08")
    _write_original(storage, URL, raw, original, V1_SEEN, bind=False)
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    frozen = snapshot["metadata"]["weekly_original_dates_v1"][URL]
    assert frozen["version"] is None
    assert original["raw_sha256"] not in json.dumps(snapshot["metadata"])
    request = {"db_path": db, "snapshot_id": snapshot["id"], "published_only": True}
    before = get_weekly_update_summary_files(**request)

    if not replacement_before_sync:
        assert sync()["date_revision"] == 1
    replacement = capture(URL, "2024-10-01")
    _write_original(storage, URL, *replacement, "2026-12-02T12:00:00+00:00")
    assert sync(after=0 if replacement_before_sync else 1)["date_revision"] == 2
    assert get_weekly_update_summary_files(**request) == before
    (member,) = shadow_weekly_dates(storage, snapshot["id"])["members"]
    if replacement_before_sync:
        assert member["date_evidence"]["reason"] == "weekly_member_version_unconfirmed"
    else:
        assert member["version"]["version_id"] == original["content_version_id"]
        assert (member["published_time"], member["first_seen"]) == ("2026-11-08", V1_SEEN)


def test_late_binding_of_frozen_introduction_can_date_its_exact_report(report_dates_at_site):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V2_SEEN)
    page = intro(report, V1_SEEN, "2026-11-09", bind=False)
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    assert snapshot["metadata"]["weekly_original_dates_v1"][PAGE]["version"] is None
    assert sync()["date_revision"] == 2
    dates = {row["url"]: row for row in shadow_weekly_dates(storage, snapshot["id"])["members"]}
    assert dates[PDF]["published_time"] == "2026-11-09"
    (evidence,) = dates[PDF]["date_evidence"]["evidence"]
    assert evidence["source_version"]["version_id"] == page["content_version_id"]


@pytest.mark.parametrize("metadata_first", (False, True))
def test_verified_legacy_arrival_survives_metadata_only_and_later_rearrival(
    site_with_dates, metadata_first
):
    storage, db, capture, sync = site_with_dates

    def intake_on(start, end):
        rows, _ = storage.query_files_with_catalog(
            first_seen_from=start, first_seen_before=end, version_first_seen=True
        )
        return {row["url"]: row["first_seen"] for row in rows}

    original = capture(URL, "2026-10-28")
    _write_original(storage, URL, *original, V1_SEEN, bind=False)
    if not metadata_first:
        assert sync()["date_revision"] == 1
        sha = original[1]["raw_sha256"]
        other_sha = hashlib.sha256(b"unbound recrawl").hexdigest()
        with storage.transaction():
            for previous, current in ((sha, other_sha), (other_sha, sha)):
                storage._conn.execute(
                    "INSERT INTO report_material_url_changes (url, previous_sha256, replacement_sha256) "
                    "VALUES (?, ?, ?)",
                    (URL, previous, current),
                )
        assert intake_on("2026-11-25", "2026-11-26") == {URL: V1_SEEN}
    storage.record_hub_file_version(
        URL,
        original[1]["content_version_id"],
        original[1]["raw_sha256"],
        storage.get_file_with_catalog(URL),
        received=False,
    )
    if metadata_first:
        assert sync()["date_revision"] == 1
    assert intake_on("2026-11-25", "2026-11-26") == {URL: V1_SEEN}
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = generate_weekly_update_summary(
            db_path=db, storage=storage, now=WEEK_CLOSE, **WEEK
        )
    (member,) = shadow_weekly_dates(storage, snapshot["id"])["members"]
    assert (member["published_time"], member["first_seen"], member["timing"]) == (
        "2026-10-28",
        V1_SEEN,
        "new",
    )

    other = capture(URL, "2024-10-01")
    _write_original(storage, URL, *other, V2_SEEN)
    _write_original(storage, URL, *original, "2026-12-02T12:00:00+00:00")
    assert sync(after=1)["date_revision"] == 2
    (member,) = shadow_weekly_dates(storage, snapshot["id"])["members"]
    assert (member["published_time"], member["first_seen"], member["timing"]) == (
        "2026-10-28",
        V1_SEEN,
        "new",
    )
    assert get_file_detail(db_path=db, url=URL)["first_seen"] == V1_SEEN
    assert intake_on("2026-11-25", "2026-11-26") == {URL: V1_SEEN}
    assert URL not in intake_on("2026-12-02", "2026-12-03")


@pytest.mark.parametrize(
    ("byline", "expected"),
    (
        ((), None),
        (("Published: October 26, 2026",), "2026-10-26"),
        (("October 2026",), "2026-10"),
    ),
)
def test_pdf_cover_supersedes_citation_does_not_date_the_current_work(byline, expected):
    raw = _cover(
        TITLE,
        TITLE,
        *byline,
        "This report supersedes the Previous Benchmark Report.",
        "Previous Benchmark Report",
        "Published: November 9, 2026",
    )
    extracted = extract_original_dates(raw, PDF, TITLE)
    assert date_decision(extracted["evidence"], extracted["reason"])["publication"].get(
        "value"
    ) == (expected)


@pytest.mark.parametrize(
    ("overseas_result", "code"),
    (
        ({"date_revision": 4, "error": "disconnected"}, 2),
        ({"date_revision": 4, "pending": True}, 3),
        ({"date_revision": 9, "pending_dates": [{"reason": "conflicting_dates"}]}, 0),
    ),
)
def test_sync_dates_cli_returns_delivery_status(
    tmp_path, monkeypatch, capsys, overseas_result, code
):
    monkeypatch.setattr(runtime, "_load_config", lambda _: {"hub_connection_file": "test"})
    monkeypatch.setattr(runtime, "_connection_url", lambda _: "test")
    targets = {"china": {"date_revision": 9}, "overseas": overseas_result}
    monkeypatch.setattr(runtime, "_sync_original_dates", lambda *_args, **_opts: targets)
    assert runtime.main(["sync-dates", "--config", str(tmp_path / "flow.json"), "--json"]) == code
    assert json.loads(capsys.readouterr().out)["targets"] == targets


def test_interrupted_date_delivery_keeps_last_confirmed_target_cursor(monkeypatch):
    cursors = {"china": 0, "overseas": 0}
    sent = []
    unavailable = {"overseas"}

    def page(after, **_):
        return [{"revision": after + 1}] if after < 2 else []

    def send(_config, target, payload):
        if payload["events"]:
            revision = payload["events"][-1]["revision"]
            sent.append((target, revision))
            if revision == 2 and target in unavailable:
                raise ConnectionError("interrupted before commit")
            cursors[target] = revision
        return {"date_revision": cursors[target]}

    monkeypatch.setattr(runtime, "_invoke_target_worker", send)
    config = {"targets": {target: {"host": target} for target in cursors}}

    def sync():
        return runtime._sync_versioned_evidence(
            config, "hub", page, "sync_original_dates", "date_revision", ()
        )

    failed = sync()
    assert failed["china"] == {"date_revision": 2}
    assert failed["overseas"] == {"date_revision": 1, "error": "interrupted before commit"}
    unavailable.clear()
    assert sync() == {target: {"date_revision": 2} for target in cursors}
    assert sent == [("china", 1), ("china", 2), ("overseas", 1), ("overseas", 2), ("overseas", 2)]


@pytest.mark.parametrize("nested_type", ("Book", "NewsArticle"))
def test_html_date_property_belongs_to_its_own_microdata_entity(nested_type):
    nested = (
        f'<section itemscope itemtype="https://schema.org/{nested_type}">'
        '<h2 itemprop="name">Referenced article</h2>'
        '<time itemprop="datePublished" datetime="2026-11-20"></time>'
        '<p class="publication-date">Published: 2026-11-20</p></section>'
    )
    extraction = extract_original_dates(_html(f'<div class="published">{nested}</div>'), URL, TITLE)
    assert not extraction["evidence"]
    outer = f'<article itemscope itemtype="https://schema.org/NewsArticle" itemid="{URL}"><h1 itemprop="headline">{TITLE}</h1><time itemprop="datePublished" datetime="2026-11-09"></time>{nested}</article>'
    raw = f'<html lang="en"><head><link rel="canonical" href="{URL}"></head><body><main>{outer}</main></body></html>'.encode()
    (fact,) = extract_original_dates(raw, URL, TITLE)["evidence"]
    assert fact["value"] == "2026-11-09"


def test_json_ld_entity_with_another_id_does_not_date_the_page():
    script = {
        "@graph": [
            {
                "@type": "NewsArticle",
                "headline": TITLE,
                "@id": "https://publisher.example/referenced",
                "datePublished": "2026-11-20",
            },
            {
                "@type": "NewsArticle",
                "headline": TITLE,
                "@id": f"{URL}#main-article",
                "datePublished": "2026-11-09",
            },
        ]
    }
    raw = _html("", head=f'<script type="application/ld+json">{json.dumps(script)}</script>')
    (fact,) = extract_original_dates(raw, URL, TITLE)["evidence"]
    assert fact["value"] == "2026-11-09"


def test_live_collection_retains_raw_byline_before_markdown(tmp_path):
    database_url = _database(tmp_path, "dates-hub")
    options = {"database_url": database_url, "schema": _schema(database_url)}
    hub.apply_content_hub_schema(**options)
    raw = _html('<p class="soa-individualcontent-published">Published on: November 9, 2026</p>')
    capture = dict(
        canonical_url=URL,
        source_page_url=URL,
        source_site="soa",
        title=TITLE,
        raw_bytes=raw,
        content_type="text/html",
        data_root=tmp_path,
        **options,
    )
    first = hub.ingest_live_article(**capture, markdown=None)
    archived = read_report_artifact(
        tmp_path, first["content_version_id"], first["raw_sha256"], **options
    )
    assert archived["raw_bytes"] == raw and archived["markdown"] is None
    finding = archived.get("date_evidence")
    assert finding, "Publication evidence from the original byline was discarded"
    assert finding["source_version"] == {
        "version_id": first["content_version_id"],
        "url": URL,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    fact = finding["extraction"]["evidence"][0]
    assert (fact["semantic"], fact["value"], fact["precision"]) == (
        "publication",
        "2026-11-09",
        "day",
    )
    assert fact["excerpt"] == "Published on: November 9, 2026"
    assert fact["location"] == "/html/body/main/p"
    text = "# Maintained Markdown without the original byline"
    completed = hub.ingest_live_article(**capture, markdown=text)
    assert completed["content_version_id"] == first["content_version_id"]
    assert hub.ingest_live_article(**capture, markdown=text)["already_imported"]
    archived = read_report_artifact(
        tmp_path, first["content_version_id"], first["raw_sha256"], **options
    )
    assert archived["date_evidence"] == finding
    assert archived["markdown"] == text


def _cover(title, *lines, language="en"):
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    writer.add_metadata({"/Title": title})
    writer.root_object[NameObject("/Lang")] = TextStringObject(language)
    if lines:
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {
                        NameObject("/F1"): DictionaryObject(
                            {
                                NameObject("/Type"): NameObject("/Font"),
                                NameObject("/Subtype"): NameObject("/Type1"),
                                NameObject("/BaseFont"): NameObject("/Helvetica"),
                            }
                        )
                    }
                ),
            }
        )
        stream = DecodedStreamObject()
        text = " T* ".join(f"({line}) Tj" for line in lines)
        stream.set_data(f"BT /F1 12 Tf 15 TL 40 720 Td {text} ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    target = io.BytesIO()
    writer.write(target)
    return target.getvalue()


@pytest.mark.parametrize(
    ("url", "title", "expected"),
    [
        ("https://arxiv.org/pdf/2612.45556v1", TITLE, "2026-12-28"),
        ("https://arxiv.org/pdf/2612.45556v1.pdf", TITLE, "2026-12-28"),
        ("https://arxiv.org/pdf/2612.45556v2", TITLE, None),
        ("https://arxiv.org/pdf/2612.45557v1", TITLE, None),
        ("https://example.org/pdf/2612.45556v1", TITLE, None),
        ("https://arxiv.org/pdf/2612.45556v1", "A different paper", None),
    ],
)
def test_arxiv_first_page_stamp_requires_the_exact_first_version(url, title, expected):
    original = _cover(TITLE, TITLE, "December 30, 2026", "arXiv:2612.45556v1  [cs.AI]  28 Dec 2026")
    result = extract_original_dates(original, url, title)
    publication = date_decision(result["evidence"], result["reason"])["publication"]
    assert publication.get("value") == expected


@pytest.mark.parametrize(
    ("nearby", "status", "value"),
    [
        ("January 2027", "verified", "2026-12-28"),
        ("Published: January 2, 2027", "pending", None),
    ],
)
def test_arxiv_stamp_takes_precedence_only_over_inferred_dates(nearby, status, value):
    raw = _cover(TITLE, TITLE, nearby, "arXiv:2612.45556v1 [cs.AI] 28 Dec 2026")
    result = extract_original_dates(raw, "https://arxiv.org/pdf/2612.45556v1", TITLE)
    publication = date_decision(result["evidence"], result["reason"])["publication"]
    assert (publication["status"], publication.get("value")) == (status, value)


@pytest.mark.parametrize(
    ("lines", "value", "reason"),
    [
        ((TITLE, "March 2022"), "2022-03", None),
        ((TITLE, "Published: 2021"), "2021", None),
        ((TITLE, "Volume 18, Issue 2, March 2025"), "2025-03", None),
        (
            (
                TITLE,
                "Received: 9 February 2023; Accepted: 22 March 2023; First published online: 24 April 2023",
            ),
            "2023-04-24",
            None,
        ),
        (
            (TITLE, "References", "Published: 2000", "2020"),
            None,
            "original_publication_date_unconfirmed",
        ),
        (
            (TITLE, "2022", "Copyright 2023", "Smith, Other Report, published October 2020"),
            None,
            "original_publication_date_unconfirmed",
        ),
        ((), None, "pdf_cover_no_text"),
    ],
)
def test_pdf_cover_precision_and_references(lines, value, reason):
    extraction = extract_original_dates(_cover(TITLE, *lines), URL + "paper.pdf", TITLE)
    facts = date_decision(extraction["evidence"], extraction["reason"])["publication"]
    assert (facts.get("value"), facts.get("reason")) == (value, reason)
    if value:
        assert facts["evidence"][0]["location"] == "page 1, text line 2"
        assert facts["precision"] == {4: "year", 7: "month", 10: "day"}[len(value)]


def test_unreadable_pdf_cover_has_a_distinct_review_reason():
    assert (
        extract_original_dates(b"%PDF-1.6\ntruncated\n", URL, TITLE)["reason"]
        == "pdf_cover_read_failed"
    )


def test_pdf_cover_with_an_unsupported_font_stays_unverified():
    raw = _cover(TITLE, TITLE, "Published: November 9, 2026")
    with patch.object(
        PageObject, "extract_text", side_effect=LookupError("unknown encoding: /SymbolSetEncoding")
    ):
        extraction = extract_original_dates(raw, PDF, TITLE)
        assert not _pdf_title_proof(PdfReader(io.BytesIO(raw)), _title(TITLE))
    assert extraction["evidence"] == []
    assert extraction["reason"] == "pdf_cover_read_failed"
    undated = extract_original_dates(_cover(TITLE, TITLE), PDF, TITLE)
    assert undated["reason"] == "original_publication_date_unconfirmed"
    dated = extract_original_dates(raw, PDF, TITLE)
    assert date_decision(dated["evidence"])["publication"]["value"] == "2026-11-09"


@pytest.mark.parametrize(
    ("label", "date_text", "semantic", "precision"),
    (
        ("Publication Date:", "2026", "publication", "year"),
        ("Document Version Date", "November 2026", "document_version", "month"),
        ("Revision Date:", "November 18, 2026", "revision", "day"),
    ),
)
def test_publication_label_and_adjacent_cover_value_keep_independent_source_lines(
    label, date_text, semantic, precision
):
    raw = _cover(TITLE, TITLE, label, date_text, "References", "Published: October 2017")
    extraction = extract_original_dates(raw, PDF, TITLE)
    result = date_decision(extraction["evidence"], extraction["reason"])
    (fact,) = result[semantic]["evidence"]
    assert (fact["precision"], fact["excerpt"], fact["value_excerpt"]) == (
        precision,
        label,
        date_text,
    )
    assert fact["location"] == "page 1, text line 2"
    assert fact["value_location"] == "page 1, text line 3"
    if semantic != "publication":
        assert result["publication"]["status"] == "pending"


@pytest.mark.parametrize("interruption", ("Comments on an older issue", "References"))
def test_cover_date_does_not_jump_over_an_intervening_line(interruption):
    raw = _cover(TITLE, TITLE, "Revision Date:", interruption, "November 2026")
    extraction = extract_original_dates(raw, PDF, TITLE)
    assert not extraction["evidence"]


@pytest.mark.parametrize(
    ("lines", "expected"),
    (
        (("Annual Actuarial Conference", "Conference dates:", "January 2027"), None),
        (("Conference: 2027 Annual Meeting of the Society of Actuaries", "January 2027"), None),
        (
            ("Conference: 2027 Annual Meeting", "January 2027", "Published: November 2026"),
            "2026-11",
        ),
        (("Webinar date", "December 2026"), None),
        (("Dates of the workshop:", "December 2026", "Published: November 2026"), "2026-11"),
        (("December 2026",), "2026-12"),
    ),
)
def test_pdf_cover_keeps_activity_month_out_of_the_original_date(lines, expected):
    proof = extract_original_dates(_cover(TITLE, TITLE, *lines), PDF, TITLE)
    publication = date_decision(proof["evidence"], proof["reason"])["publication"]
    assert publication.get("value") == expected
    assert all(fact["value"] != "2027-01" for fact in publication["evidence"])


@pytest.mark.parametrize(
    ("byline", "expected"),
    (
        (
            ("Forthcoming presentation at the 2027 Annual Actuarial Conference", "January 2027"),
            None,
        ),
        (("This paper is scheduled to be presented during a workshop", "January 2027"), None),
        (
            (
                "Forthcoming presentation at a conference",
                "January 2027",
                "Published: November 2026",
            ),
            "2026-11",
        ),
        (("January 2027", "To Be Presented at the Annual Pension Conference"), None),
        (("To Be Presented at the Annual Pension Conference", "January 2027"), None),
        (("January 2027", "Webinar dates: 2027 pension seminar"), None),
        (("Workshop dates:", "January 2027"), None),
        (
            (
                "January 2027",
                "Upcoming presentation during the research forum",
                "Published: November 2026",
            ),
            "2026-11",
        ),
        (
            ("Published: January 2027", "To Be Presented at the Annual Pension Conference"),
            "2027-01",
        ),
        (("January 2027", "Society of Actuaries"), "2027-01"),
        (("Presented at the 2026 Annual Actuarial Conference", "December 2026"), None),
        (("This paper was presented during a research workshop", "December 2026"), None),
        (("Presented at a conference", "December 2026", "Published: November 2026"), "2026-11"),
        (("References", "Other report", "Published: December 2026"), None),
        (("December 2026",), "2026-12"),
    ),
)
def test_pdf_cover_presentation_date_is_distinct_from_its_own_publication(byline, expected):
    extraction = extract_original_dates(_cover(TITLE, TITLE, *byline), PDF, TITLE)
    assert (
        date_decision(extraction["evidence"], extraction["reason"])["publication"].get("value")
        == expected
    )


def test_structured_publication_conflict_revision_version_and_unrelated_dates():
    structured = {
        "@type": "NewsArticle",
        "headline": TITLE,
        "url": URL,
        "datePublished": "2025-11-09",
    }
    raw = _html(
        '<div class="byline"><p>Published on: November 10, 2025</p></div>'
        '<div class="byline">Updated: <time datetime="2025-12-04">December 4, 2025</time></div>'
        "<p>Document version date: 2025-12</p>"
        '<div itemtype="https://schema.org/Event"><time itemprop="datePublished" datetime="2026-11-01"></time></div>'
        "<blockquote><p>Published on March 12, 2020</p></blockquote>"
        "<article><h2>Related report</h2><p>Published on March 13, 2020</p></article>",
        head=f'<script type="application/ld+json">{json.dumps(structured)}</script>',
    )
    extraction = extract_original_dates(raw, URL, TITLE)
    decisions = date_decision(extraction["evidence"])
    assert decisions["publication"]["reason"] == "conflicting_dates"
    assert {item["value"] for item in decisions["publication"]["evidence"]} == {
        "2025-11-09",
        "2025-11-10",
    }
    assert decisions["revision"]["value"] == "2025-12-04"
    assert decisions["document_version"]["value"] == "2025-12"
    for expected_url, expected_title, reason in (
        (URL + "wrong", TITLE, "original_page_identity_conflict"),
        (URL, TITLE + " – Simplified Chinese Summary", "original_title_or_url_unconfirmed"),
    ):
        assert extract_original_dates(raw, expected_url, expected_title)["reason"] == reason
    cia_url = "https://www.cia-ica.ca/news/example/"
    cia = _html(
        '<div class="news-article--datetime"><time datetime="11-21-2024">11-21-2024</time></div>',
        url=cia_url,
    )
    (fact,) = extract_original_dates(cia, cia_url, TITLE)["evidence"]
    assert (fact["value"], fact["excerpt"], fact["location"]) == (
        "2024-11-21",
        "11-21-2024",
        "/html/body/main/div/time/@datetime",
    )


def test_staged_backfill_and_two_site_version_bound_replay(tmp_path, monkeypatch, capsys):
    from tests.test_report_materials import PDF
    from tests.test_report_materials import TITLE as REPORT_TITLE

    root = tmp_path / "hub"
    hub_db = _database(tmp_path, "hub-db")
    schema = _schema(hub_db)
    options = {"database_url": hub_db, "schema": schema}
    hub.apply_content_hub_schema(**options)
    intro_md, pdf_md = "# Only the introduction", "# Only the PDF body"
    intro = _html(
        "<p>Published on: November 20, 2026</p><p>Report published on: November 9, 2026</p>"
        f'<p><a href="{PDF}">{REPORT_TITLE}</a></p>',
        title=REPORT_TITLE,
    )
    body_v1 = _cover(REPORT_TITLE, REPORT_TITLE)
    body_v2 = _cover(
        REPORT_TITLE, REPORT_TITLE, "Published: October 2024", "Document version date: 2026-12"
    )

    def ingest(url, raw, text, content_type):
        return hub.ingest_live_article(
            canonical_url=url,
            source_page_url=URL,
            source_site="soa",
            title=REPORT_TITLE,
            raw_bytes=raw,
            markdown=text,
            content_type=content_type,
            data_root=root,
            **options,
        )

    page = ingest(URL, intro, intro_md, "text/html")
    v1 = ingest(PDF, body_v1, pdf_md, "application/pdf")
    assert (
        observe_report_page(
            root,
            {"url": URL, "sha256": page["raw_sha256"]},
            {
                PDF: {"url": PDF, "sha256": v1["raw_sha256"], "status": "fetched"},
            },
            **options,
            live=True,
        )["links"][0]["role"]
        == "primary"
    )
    with closing(hub._connect(hub_db)) as connection, connection.cursor() as cursor:
        hub._require_current_schema(cursor, schema)
        cursor.execute(
            "TRUNCATE original_date_events"
        )  # Simulate an archive captured before migration.
        cursor.execute("SELECT COUNT(*) FROM content_versions")
        versions_before = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM source_file_observations")
        observations_before = cursor.fetchone()[0]
        connection.commit()

    # Normal capture and backfill share the exact parser and version binding.
    exact_ids = [page["content_version_id"], v1["content_version_id"]]
    preview = backfill_original_dates(root, **options, version_ids=exact_ids)
    assert (
        preview["mode"] == "preview"
        and preview["changed"] == 0
        and not date_projection_page(0, **options)
    )
    applied = backfill_original_dates(root, **options, version_ids=exact_ids, apply=True)
    assert applied["changed"] == 2 and applied["versions"] == preview["versions"]
    assert (
        backfill_original_dates(root, **options, version_ids=exact_ids, apply=True)["changed"] == 0
    )
    with closing(hub._connect(hub_db)) as connection, connection.cursor() as cursor:
        hub._require_current_schema(cursor, schema)
        cursor.execute(
            "SELECT (SELECT COUNT(*) FROM content_versions), (SELECT COUNT(*) FROM source_file_observations)"
        )
        assert cursor.fetchone() == (versions_before, observations_before)

    targets = ("china", "overseas")
    site_dbs = {site: postgres_url_for_path(tmp_path / site / "db") for site in targets}
    seen = {
        "china": "2026-11-26T11:30:56.264427+00:00",
        "overseas": "2026-11-26T11:32:15.852732+00:00",
    }
    blocked = True
    date_pages = []

    def serve_in(site, url, raw, version, first, md, *, bound=True):
        local_root = tmp_path / site
        with closing(Storage(site_dbs[site], data_root=local_root)) as storage:
            _write_original(
                storage, url, raw, version, first, title=REPORT_TITLE, markdown=md, bind=bound
            )

    def select_site(site):
        monkeypatch.setenv("DATA_DIR", str(tmp_path / site))
        monkeypatch.setenv("DATABASE_URL", site_dbs[site])

    def invoke(_config, site, payload):
        if payload["operation"] == "sync_original_dates" and payload["events"]:
            date_pages.append(site)
            if blocked and site == "overseas":
                raise ConnectionError("test connection lost before overseas commit")
        with monkeypatch.context() as patch:
            patch.setenv("DATA_DIR", str(tmp_path / site))
            patch.setenv("DATABASE_URL", site_dbs[site])
            patch.setattr(worker.sys, "stdin", io.StringIO(json.dumps(payload) + "\n"))
            assert worker.main() == 0
            return json.loads(capsys.readouterr().out)

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    from ai_actuarial import publication_date_hub

    real_page = date_projection_page
    monkeypatch.setattr(
        publication_date_hub,
        "date_projection_page",
        lambda after, **kwargs: real_page(
            after,
            database_url=kwargs["database_url"],
            schema=schema,
            limit=kwargs.get("limit", 100),
        ),
    )
    config = {"targets": {site: {"host": "isolated"} for site in targets}}
    period = {"period_start": "2026-11-23T00:00:00Z", "period_end": "2026-11-30T00:00:00Z"}
    before = {}
    for site in targets:
        serve_in(site, URL, intro, page, seen[site], intro_md)
        serve_in(site, PDF, body_v1, v1, seen[site], pdf_md)
        monkeypatch.setenv("DATA_DIR", str(tmp_path / site))
        with (
            closing(Storage(site_dbs[site], data_root=tmp_path / site)) as storage,
            patch.object(Storage, "now", return_value="2026-11-30T00:30:48+00:00"),
        ):
            ref = storage.publish_weekly_snapshot(
                {
                    **period,
                    "file_count": 2,
                    "summary_markdown": "original frozen summary",
                    "metadata": {},
                },
                members=[
                    {"url": URL, "first_seen": seen["china"], "original_filename": "introduction"},
                    {"url": PDF, "first_seen": seen["china"], "original_filename": "body.pdf"},
                ],
            )
            before[site] = (
                ref,
                storage.list_weekly_snapshot_files(snapshot_id=ref["id"]),
                storage._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            )
        invoke(
            config,
            site,
            {
                "operation": "sync_report_materials",
                "schema_version": 1,
                "target": site,
                "events": material_projection_page(0, **options),
            },
        )

    first = runtime._sync_original_dates(config, hub_db)
    assert first["china"]["date_revision"] == 2 and "error" in first["overseas"]
    blocked = False
    second = runtime._sync_original_dates(config, hub_db)
    assert {site: value["date_revision"] for site, value in second.items()} == {
        site: 2 for site in targets
    }
    assert runtime._sync_original_dates(config, hub_db) == second
    assert date_pages == ["china", "overseas", "overseas"]

    for site in targets:
        select_site(site)
        db_path = site_dbs[site]
        query = parse_file_list_query({"view": "materials"})
        (item,) = list_files(db_path=db_path, query=query, include_sensitive=True)["files"]
        assert item["url"] == PDF and item["published_time"] == "2026-11-09"
        (fact,) = item["date_evidence"]["publication"]["evidence"]
        assert fact["source_version"] == {
            "version_id": exact_ids[0],
            "url": URL,
            "sha256": page["raw_sha256"],
        }
        assert fact["describes_version"] == {
            "version_id": exact_ids[1],
            "url": PDF,
            "sha256": v1["raw_sha256"],
        }
        assert (fact["source_format"], item["material_first_seen"]) == ("html", seen[site])
        (public_fact,) = list_files(db_path=db_path, query=query)["files"][0]["date_evidence"][
            "publication"
        ]["evidence"]
        assert public_fact["source_version"] == {"version_id": exact_ids[0], "url": URL}
        assert "sha256" not in public_fact["describes_version"]
        assert get_file_detail(db_path=db_path, url=URL)["published_time"] == "2026-11-20"
        assert get_file_detail(db_path=db_path, url=PDF)["published_time"] is None
        for url, original in ((URL, intro_md), (PDF, pdf_md)):
            assert (
                get_file_markdown(db_path=db_path, url=url)["markdown"]["markdown_content"]
                == original
            )
        with closing(Storage(db_path)) as storage:
            ref, members, count = before[site]
            assert (
                storage.get_weekly_snapshot(snapshot_id=ref["id"], include_detail=True),
                storage.list_weekly_snapshot_files(snapshot_id=ref["id"]),
                storage._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            ) == (ref, members, count)
            shadow = shadow_weekly_dates(storage, ref["id"])
            if site == "overseas":
                assert shadow["after"] == {"new": 0, "backfill": 0, "other": 2}
                shadow = shadow_weekly_dates(
                    storage,
                    ref["id"],
                    bindings=[
                        {
                            "url": url,
                            "version_id": receipt["content_version_id"],
                            "sha256": receipt["raw_sha256"],
                            "snapshot_first_seen": seen["china"],
                        }
                        for url, receipt in ((URL, page), (PDF, v1))
                    ],
                )
            assert shadow["before"] == {"new": 0, "backfill": 0, "other": 2}
            assert shadow["after"] == {"new": 2, "backfill": 0, "other": 0}
            assert all(member["first_seen"] == seen[site] for member in shadow["members"])
            assert all(
                member["snapshot_first_seen"] == seen["china"] for member in shadow["members"]
            )

    v2 = ingest(PDF, body_v2, "# Only the revised PDF body", "application/pdf")
    fixed_next = "2026-12-03T11:30:00+00:00"
    for site in targets:
        serve_in(
            site, PDF, body_v2, v2, fixed_next, "# Only the revised PDF body", bound=site == "china"
        )
    assert runtime._sync_original_dates(config, hub_db)["china"]["date_revision"] == 3
    select_site("china")
    db_path = site_dbs["china"]
    assert get_file_detail(db_path=db_path, url=PDF)["published_time"] == "2024-10"
    with closing(Storage(db_path)) as storage:
        old, _, _ = before["china"]
        old_shadow = shadow_weekly_dates(storage, old["id"])
        prior = next(member for member in old_shadow["members"] if member["url"] == PDF)
        assert (prior["version"]["version_id"], prior["published_time"], prior["timing"]) == (
            v1["content_version_id"],
            "2026-11-09",
            "new",
        )
        wrong = shadow_weekly_dates(
            storage,
            old["id"],
            bindings=[
                {"url": PDF, "version_id": v2["content_version_id"], "sha256": v2["raw_sha256"]}
            ],
        )
        assert (
            next(member for member in wrong["members"] if member["url"] == PDF)["date_evidence"][
                "reason"
            ]
            == "weekly_member_version_unconfirmed"
        )
        newer = generate_weekly_update_summary(
            db_path=db_path,
            storage=storage,
            period_start="2026-11-23T00:00:00Z",
            period_end="2026-12-08T00:00:00Z",
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        newest = newer["metadata"]["weekly_original_dates_v1"][PDF]
        assert newest["version"]["version_id"] == v2["content_version_id"]
        assert (newest["first_seen"], newest["snapshot_first_seen"]) == (fixed_next, seen["china"])
        assert (
            get_weekly_update_summary_files(
                db_path=db_path, snapshot_id=newer["id"], published_only=True
            )["backfill_count"]
            == 1
        )


def test_material_order_uses_verified_dates_across_pages(site_with_dates):
    storage, db, capture, sync = site_with_dates
    dates = {
        "old": "2024-11-21",
        "year": "2026",
        "month": "2026-11",
        "day-b": "2026-11-09",
        "day-a": "2026-11-09",
        "unknown": None,
    }
    for index, (name, day) in enumerate(dates.items()):
        url = URL + name
        raw, receipt = capture(url, day or "Unknown")
        _write_original(
            storage,
            url,
            raw,
            receipt,
            "2026-12-01T12:00:00Z" if name == "old" else f"2026-11-24T1{index}:00:00Z",
            date="2099-01-01" if name == "unknown" else None,
        )
    sync()

    def browse(**params):
        query = parse_file_list_query({"view": "materials", **params})
        return list_files(db_path=db, query=query)

    for direction, order in (
        ("desc", ["day-b", "day-a", "month", "year", "old", "unknown"]),
        ("asc", ["old", "year", "month", "day-b", "day-a", "unknown"]),
    ):
        first = browse(limit="3", order_dir=direction)
        second = browse(limit="3", offset="3", order_dir=direction)
        assert first["total"] == second["total"] == 6
        rows = first["files"] + second["files"]
        assert [row["url"] for row in rows] == [URL + name for name in order]
        assert [row["publication_date"] for row in rows] == [dates[name] for name in order]
        assert len({row["material_key"] for row in rows}) == 6

    assert browse(order_by="first_seen")["files"][0]["url"] == URL + "old"
    assert browse(order_by="last_seen")["files"][0]["url"] == URL + "old"
    assert (
        list_files(
            db_path=db,
            query=parse_file_list_query(
                {
                    "first_seen_from": "2026-12-01T00:00:00Z",
                    "first_seen_before": "2026-12-02T00:00:00Z",
                }
            ),
        )["files"][0]["url"]
        == URL + "old"
    )


def test_reference_date_is_display_only_and_bound_to_snapshot_version(site_with_dates, tmp_path):
    storage, db, capture, sync = site_with_dates
    hub_db = _database(tmp_path, "dates-hub")
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    raw, receipt = capture(URL, "Unknown")
    _write_original(storage, URL, raw, receipt, V1_SEEN)
    before = sync()["date_revision"]
    snapshot = generate_weekly_update_summary(db_path=db, storage=storage, **WEEK, now=WEEK_CLOSE)
    identity = {
        "url": URL,
        "sha256": receipt["raw_sha256"],
        "version_id": receipt["content_version_id"],
    }
    reference = {
        "value": "2026-11-20",
        "kind": "observed_public",
        "scope": "exact_version",
        "source_url": URL,
        "observation": "archived public response",
        "observed_version": receipt["raw_sha256"],
    }
    rows = [(identity, reference)]
    assert register_publication_references(tmp_path / "hub", rows, **options) == [
        identity["version_id"]
    ]
    assert register_publication_references(tmp_path / "hub", rows, **options) == []
    backfill_original_dates(
        tmp_path / "hub", version_ids=[identity["version_id"]], apply=True, **options
    )
    assert sync(after=before)["date_revision"] == before + 1

    detail = get_file_detail(db_path=db, url=URL)
    assert detail["publication_date"] is None
    assert detail["publication_reference"] == {**reference, "version_id": identity["version_id"]}
    direct, _ = storage.query_files_with_catalog(published_time_from="2026-11-01T00:00:00Z")
    assert not direct
    published = get_weekly_update_summary_files(
        db_path=db, snapshot_id=snapshot["id"], published_only=True
    )
    assert [
        (row["url"], row["published_time"], row["publication_reference"]["value"])
        for row in published["files"]
    ] == [(URL, None, reference["value"])]
    frozen = storage.get_weekly_snapshot(snapshot_id=snapshot["id"])["metadata"][
        "weekly_original_dates_v1"
    ]
    assert frozen[URL]["published_time"] is None

    updated_raw, updated = capture(URL, "2026-11-26")
    _write_original(storage, URL, updated_raw, updated, V2_SEEN)
    sync(after=before + 1)
    newer = get_file_detail(db_path=db, url=URL)
    assert newer["publication_date"] == "2026-11-26"
    assert newer["publication_reference"] is None


def test_publication_order_uses_reviewed_catalog_dates_before_date_replay(
    site_with_dates,
):
    storage, db, capture, _ = site_with_dates
    old, new, unreviewed = (URL + name for name in ("old", "new", "unreviewed"))
    for url, value in (
        (old, "2023-03-28"),
        (new, "2026-11"),
        (unreviewed, "2025-02-20"),
    ):
        raw, receipt = capture(url, value if url != unreviewed else "Unknown")
        _write_original(storage, url, raw, receipt, V2_SEEN, date=value, bind=url != unreviewed)

    expected = [(old, "2023-03-28"), (new, "2026-11"), (unreviewed, None)]
    for url, value in expected:
        assert get_file_detail(db_path=db, url=url)["publication_date"] == value

    for view in ("materials", "files"):
        for direction, order in (
            ("asc", expected),
            ("desc", [expected[1], expected[0], expected[2]]),
        ):
            query = parse_file_list_query(
                {"view": view, "order_by": "publication_date", "order_dir": direction}
            )
            rows = list_files(db_path=db, query=query)["files"]
            assert [(row["url"], row["publication_date"]) for row in rows] == order

    for order_by in ("publication_date", "first_seen"):
        rows, total = storage.query_files_with_catalog(
            order_by=order_by, published_time_from="2023-01-01", published_time_before="2027-01-01"
        )
        assert total == 1
        assert [(row["url"], row["publication_date"]) for row in rows] == expected[:1]


@pytest.mark.parametrize("intro_date_evidence", (True, False))
def test_introduction_search_keeps_material_date_and_original_url(
    report_dates_at_site, intro_date_evidence
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V2_SEEN, "2024-11-21")
    intro(report, V1_SEEN, None, own_day="2026-11-26")
    sync()
    storage._conn.execute(
        "UPDATE catalog_items SET summary = ? WHERE file_url = ?",
        ("Introduction-only keyword", PAGE),
    )
    if not intro_date_evidence:
        storage._conn.execute("DELETE FROM original_date_events WHERE url = ?", (PAGE,))

    def browse(**params):
        return list_files(db_path=db, query=parse_file_list_query({"view": "materials", **params}))

    ordinary = browse()
    matched = browse(query="Introduction-only keyword")
    assert ordinary["total"] == matched["total"] == 1
    assert ordinary["files"][0]["url"] == PDF
    assert matched["files"][0]["url"] == PAGE
    assert (
        ordinary["files"][0]["publication_date"]
        == matched["files"][0]["publication_date"]
        == "2024-11-21"
    )
    assert ordinary["files"][0]["material_key"] == matched["files"][0]["material_key"]

    # The frozen order deliberately disagrees with both date orders.
    members = list(reversed(storage.list_file_identities_first_seen_between(**WEEK)))
    with patch.object(Storage, "now", return_value=WEEK_CLOSE.isoformat()):
        snapshot = storage.publish_weekly_snapshot(WEEK, members=members)
    assert [member["url"] for member in members] == [PAGE, PDF]
    result = browse(snapshot_id=snapshot["id"])
    assert result["total"] == 2
    assert [row["url"] for row in result["files"]] == [PAGE, PDF]
    assert [row["first_seen"] for row in result["files"]] == [V1_SEEN, V2_SEEN]
    assert [
        row["url"] for row in browse(snapshot_id=snapshot["id"], order_by="first_seen")["files"]
    ] == [PDF, PAGE]


@pytest.mark.parametrize("body_state", ("temporarily_unreadable", "deleted", "conflicted"))
def test_material_introduction_can_use_only_its_current_verified_body_date(
    report_dates_at_site, body_state
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V1_SEEN, "2024-11-21")
    intro(report, V2_SEEN, None, own_day="2026-11-26")
    assert sync(date_limit=1)["date_revision"] == 1
    assert storage._conn.execute("SELECT url FROM original_date_events").fetchall() == [[PDF]]

    material_query = parse_file_list_query({"view": "materials"})
    first = list_files(db_path=db, query=material_query)["files"]
    assert [(row["url"], row["publication_date"]) for row in first] == [(PDF, "2024-11-21")]
    assert sync(date_limit=1)["date_revision"] == 1
    assert list_files(db_path=db, query=material_query)["files"] == first
    assert list_files(db_path=db, query=parse_file_list_query({}))["total"] == 2

    original = Path(storage.get_file_with_catalog(PDF)["local_path"])
    original.rename(original.with_suffix(".offline"))
    if body_state == "deleted":
        storage._conn.execute("UPDATE files SET deleted_at = ? WHERE url = ?", (V2_SEEN, PDF))
    if body_state == "conflicted":
        storage._conn.execute(
            "UPDATE report_material_binding_evidence SET status = 'conflict' WHERE url = ?",
            (PDF,),
        )

    listing = list_files(db_path=db, query=material_query)
    expected_date = "2024-11-21" if body_state == "temporarily_unreadable" else None
    assert listing["total"] == 1
    assert [
        (row["url"], row["material_key"], row["publication_date"]) for row in listing["files"]
    ] == [(PAGE, first[0]["material_key"], expected_date)]


def test_material_introduction_date_does_not_follow_an_unrelated_replacement(report_dates_at_site):
    _, db, body, intro, sync = report_dates_at_site
    earlier = body(V1_SEEN, "2024-11-21")
    intro(earlier, V1_SEEN, "2024-11-21", own_day="2026-11-26")
    sync()
    query = parse_file_list_query({"view": "materials"})
    original = list_files(db_path=db, query=query)["files"][0]
    later = body(V2_SEEN, "2026-11-09")
    assert earlier["raw_sha256"] != later["raw_sha256"]
    sync()

    listing = list_files(db_path=db, query=query)
    assert listing["total"] == 2
    assert [
        (row["url"], row["material_key"], row["publication_date"]) for row in listing["files"]
    ] == [
        (PDF, "hub:" + str(later["content_version_id"]), "2026-11-09"),
        (PAGE, original["material_key"], None),
    ]


def test_original_list_and_export_keep_raw_dates_under_publication_sort(site_with_dates):
    from ai_actuarial.api.services.files_write import export_catalog

    storage, db, capture, sync = site_with_dates
    dates = {"raw-only": None, "verified": "2024-11-21"}
    stored_date = "2026-10-17"
    for name, value in dates.items():
        raw, receipt = capture(URL + name, value or "Unknown")
        _write_original(storage, URL + name, raw, receipt, V2_SEEN, date=stored_date)
    sync()

    for order in ("last_seen", "publication_date"):
        query = parse_file_list_query({"view": "files", "order_by": order})
        listing = list_files(db_path=db, query=query)
        raw_export, _, _, count = export_catalog(db_path=db, format_type="json", query=query)
        assert listing["total"] == count == 2
        expected = {URL + name: stored_date for name in dates}
        for rows in (listing["files"], json.loads(raw_export)):
            assert {row["url"]: row["published_time"] for row in rows} == expected
        if order == "publication_date":
            assert [row["publication_date"] for row in listing["files"]] == ["2024-11-21", None]


@pytest.mark.parametrize("intake_known", (True, False))
@pytest.mark.parametrize(
    "tool_name, intake_field", (("recent", "first_seen"), ("catalog_search", "system_first_seen"))
)
def test_assistant_publication_uses_material_intake_with_no_original_fallback(
    report_dates_at_site, intake_known, tool_name, intake_field
):
    from types import SimpleNamespace

    from ai_actuarial.skills.resources_updates import executors

    storage, db, body, intro, sync = report_dates_at_site
    report = body(V2_SEEN, "2024-11-21")
    intro(report, V1_SEEN, None, own_day="2026-11-26")
    sync()
    if not intake_known:
        storage._conn.execute(
            "UPDATE report_material_versions SET first_seen = NULL WHERE url IN (?, ?)",
            (PDF, PAGE),
        )
    expected = V1_SEEN if intake_known else None
    material_query = parse_file_list_query({"view": "materials"})
    (material,) = list_files(db_path=db, query=material_query)["files"]
    assert material["url"] == PDF
    assert material["material_first_seen"] == expected and material["first_seen"] == V2_SEEN

    executor = getattr(executors, tool_name)
    facade = SimpleNamespace(storage=storage)
    args = {"query": TITLE} if tool_name == "catalog_search" else {}
    published = executor(facade, {**args, "order_by_publication": True})
    assert published.data["total"] == 1
    (item,) = published.data["files"]
    assert item["source_url"] == PDF
    assert item[intake_field] == expected
    answer = executors.grounded_answer(f"resources_updates.{tool_name}", published.data, "en")
    assert (f"System first collected: {V1_SEEN}" in answer) is intake_known
    assert f"System first collected: {V2_SEEN}" not in answer

    originals = executor(facade, {**args, "order_by_first_seen": True})
    assert originals.data["total"] == 2
    assert {row["source_url"]: row[intake_field] for row in originals.data["files"]} == {
        PAGE: V1_SEEN,
        PDF: V2_SEEN,
    }

    if tool_name == "catalog_search":
        storage._conn.execute(
            "UPDATE catalog_items SET summary = 'Only this introduction' WHERE file_url = ?",
            (PAGE,),
        )
        matched = executor(
            facade, {"query": "Only this introduction", "order_by_publication": True}
        )
        (item,) = matched.data["files"]
        assert item["source_url"] == PAGE
        assert item["publication_date"] == "2024-11-21"
        assert item[intake_field] == expected


@pytest.mark.parametrize("date_feed", ("complete", "body_only"))
@pytest.mark.parametrize(
    "relation", ("missing", "different_version", "competing", "different_language")
)
def test_matching_introduction_date_requires_its_exact_same_language_attachment(
    report_dates_at_site, date_feed, relation
):
    storage, db, body, intro, sync = report_dates_at_site
    report = body(V1_SEEN, "2024-11-21")
    intro(report, V2_SEEN, None, own_day="2026-11-26")
    sync(date_limit=1 if date_feed == "body_only" else None)
    storage._conn.execute(
        "UPDATE catalog_items SET summary = 'Only the introduction' WHERE file_url = ?", (PAGE,)
    )
    query = parse_file_list_query({"view": "materials", "query": "Only the introduction"})
    (original,) = list_files(db_path=db, query=query)["files"]
    assert (original["url"], original["publication_date"]) == (PAGE, "2024-11-21")

    if relation == "missing":
        storage._conn.execute("DELETE FROM report_attachment_evidence")
    elif relation == "different_version":
        storage._conn.execute(
            "UPDATE report_attachment_evidence SET target_version_id = 199, "
            "payload = jsonb_set(payload, '{target_version_id}', to_jsonb(199))"
        )
    elif relation == "competing":
        storage._conn.execute(
            "INSERT INTO report_attachment_evidence "
            "(evidence_key, page_version_id, target_version_id, payload) "
            "SELECT ?, page_version_id, 199, jsonb_set(payload, '{target_version_id}', to_jsonb(199)) "
            "FROM report_attachment_evidence",
            ("9" * 64,),
        )
    else:
        storage._conn.execute(
            "UPDATE report_attachment_evidence "
            "SET payload = jsonb_set(payload, '{page_language}', to_jsonb('fr'::text))"
        )
    result = list_files(db_path=db, query=query)
    assert result["total"] == 1
    (selected,) = result["files"]
    assert (selected["url"], selected["material_key"]) == (PAGE, original["material_key"])
    assert selected["publication_date"] is None
    assert selected["date_evidence"]["publication"]["reason"] == "material_body_date_unconfirmed"


@pytest.mark.parametrize(
    "message, method, term, expected",
    (
        ("Show the latest published SOA research reports", "recent", None, "newer"),
        ("Show recently published SOA research reports", "recent", None, "newer"),
        (
            "Show the latest published SOA research reports",
            "catalog_search",
            "SOA research reports",
            "newer",
        ),
        (
            "Show recently published SOA research reports",
            "catalog_search",
            "latest published SOA research reports",
            "newer",
        ),
        (
            "Show the latest published SOA research reports about longevity risk",
            "catalog_search",
            "Longevity risk",
            "older",
        ),
        ("Show the latest published SOA reports on longevity risk.", "recent", None, "older"),
        (
            "Which reports on longevity risk did the SOA publish most recently?",
            "recent",
            None,
            "older",
        ),
        (
            "Show the latest reports on longevity risk published by the SOA.",
            "recent",
            None,
            "older",
        ),
        ("Which reports on longevity risk were published most recently?", "recent", None, "older"),
        (
            "Show the latest SOA reports on credit ratings published by governments.",
            "recent",
            None,
            "older",
        ),
        (
            "Show the latest reports on longevity risk published by the SOA.",
            "recent",
            "Longevity Risk",
            "older",
        ),
        (
            "Show the latest published SOA longevity risk reports.",
            "recent",
            "longevity risk",
            "older",
        ),
        (
            "Show the latest SOA longevity risk research reports.",
            "recent",
            "longevity risk",
            "older",
        ),
        ("请列出最新发布的 SOA 关于长寿风险的研究报告。", "recent", None, "older"),
        ("Show the latest reports.", "recent", None, "newer"),
        ("Which reports were published most recently?", "recent", None, "newer"),
        ("Show me the most recent reports.", "recent", None, "newer"),
        ("Show me the most recently added reports.", "recent", None, "older"),
        ("Which reports did this site collect most recently?", "recent", None, "older"),
        (
            "Show the latest SOA reports on longevity risk.",
            "catalog_search",
            "SOA longevity risk",
            "older",
        ),
        ("Show the latest reports.", "catalog_search", "latest reports", "newer"),
    ),
)
def test_assistant_recent_reports_use_requested_date_and_keep_source_and_topic(
    site_with_dates, message, method, term, expected
):
    from types import SimpleNamespace

    from ai_actuarial.agent_runtime import Registry, RunContext, run
    from ai_actuarial.skills.resources_updates import executors
    from ai_actuarial.skills.resources_updates.manifest import MANIFEST
    from ai_actuarial.source_registry import install_registry
    from tests.test_assistant_agent_runtime import action, scripted

    storage, _, capture, sync = site_with_dates
    with storage.transaction():
        install_registry(
            storage._conn,
            json.loads(Path("config/source_registry_seed.json").read_text(encoding="utf-8")),
            target="test",
            apply=True,
        )
    for name, date, seen in (("newer", "2026-11-09", V1_SEEN), ("older", "2024-11-21", V2_SEEN)):
        raw, receipt = capture(URL + name, date)
        _write_original(storage, URL + name, raw, receipt, seen)
    storage._conn.execute(
        "UPDATE catalog_items SET summary = ? WHERE file_url = ?",
        ("Longevity risk 长寿风险 and credit ratings published by governments", URL + "older"),
    )
    sync()
    model, _ = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates." + method,
            args={
                **({"source": "SOA"} if method == "recent" and "SOA" in message else {}),
                **({"query": term} if term else {}),
            },
        )
    )
    calls = []

    def execute(tool, args, *_):
        executor = tool.tool_id.rsplit(".", 1)[1]
        result = getattr(executors, executor)(SimpleNamespace(storage=storage), args)
        calls.append((executor, args, result.data))
        return result

    run(
        message=message,
        locale="zh" if "长寿风险" in message else "en",
        registry=Registry((MANIFEST,), frozenset(tool.executor for tool in MANIFEST.tools)),
        context=RunContext(
            principal="reader", scopes=frozenset({"chat.query", "catalog.read", "files.read"})
        ),
        model=model,
        execute=execute,
        source_options=lambda: [{"source_key": "soa", "aliases": ["SOA"]}],
    )
    [(executor, args, result)] = calls
    assert args.get("source") == ("soa" if "SOA" in message else None)
    intake = any(phrase in message for phrase in ("recently added", "collect most recently"))
    assert bool(args.get("order_by_publication")) is not intake
    topic = next(
        (
            name
            for name in ("longevity risk", "长寿风险", "credit ratings published by governments")
            if name in message.casefold()
        ),
        None,
    )
    assert result["total"] == (1 if topic else 2)
    assert result["files"][0]["source_url"] == URL + expected
    if topic:
        assert executor == method and args["query"].casefold() == topic
        if method == "recent" and term:
            assert args["query"] == term
    elif executor == "recent":
        assert "query" not in args


@pytest.mark.parametrize("named_source", (False, True))
@pytest.mark.parametrize(
    "method, term, window",
    (
        ("catalog_search", "Longevity risk", False),
        ("recent", "Longevity risk", False),
        ("recent", None, False),
        ("recent", None, True),
    ),
)
def test_assistant_recently_collected_topic_sorts_originals_by_first_seen(
    site_with_dates, named_source, method, term, window
):
    from types import SimpleNamespace

    from ai_actuarial.agent_runtime import Registry, RunContext, run
    from ai_actuarial.skills.resources_updates import executors
    from ai_actuarial.skills.resources_updates.manifest import MANIFEST
    from ai_actuarial.source_registry import install_registry
    from tests.test_assistant_agent_runtime import action, scripted

    storage, _, capture, sync = site_with_dates
    with storage.transaction():
        install_registry(
            storage._conn,
            json.loads(Path("config/source_registry_seed.json").read_text(encoding="utf-8")),
            target="test",
            apply=True,
        )
    recent_url, revisited_url, unrelated_url = (
        URL + "newly-collected",
        URL + "older-collected-revisited",
        URL + "unrelated-newest",
    )
    for url, day, seen, summary in (
        (recent_url, "2024-11-21", V2_SEEN, "Longevity risk"),
        (revisited_url, "2026-11-09", V1_SEEN, "Longevity risk"),
        (unrelated_url, "2026-11-26", "2026-11-30T12:00:00+00:00", "Capital modelling"),
    ):
        raw, receipt = capture(url, day)
        _write_original(storage, url, raw, receipt, seen)
        storage._conn.execute(
            "UPDATE catalog_items SET summary = ? WHERE file_url = ?", (summary, url)
        )
    storage._conn.execute(
        "UPDATE files SET last_seen = ? WHERE url = ?",
        ("2026-11-30T12:00:00+00:00", revisited_url),
    )
    sync()
    storage._conn.execute("UPDATE files SET source_key = 'cia' WHERE url = ?", (unrelated_url,))
    source_prefix = "SOA " if named_source else ""
    tool_id = "resources_updates." + method
    model, _ = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id=tool_id,
            args={"query": source_prefix + term} if term else {},
        )
    )
    calls = []

    def execute(tool, args, *_):
        assert tool.tool_id == tool_id
        result = getattr(executors, method)(SimpleNamespace(storage=storage), args)
        calls.append((args, result.data))
        return result

    message = f"Show me the most recently added {source_prefix}reports about longevity risk."
    if window:
        message = (
            f"Show the {source_prefix}reports about longevity risk first collected "
            "in the past seven days."
        )
    with patch.object(executors, "datetime") as clock:
        clock.now.return_value = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        run(
            message=message,
            locale="en",
            registry=Registry((MANIFEST,), frozenset(tool.executor for tool in MANIFEST.tools)),
            context=RunContext(
                principal="reader", scopes=frozenset({"chat.query", "catalog.read", "files.read"})
            ),
            model=model,
            execute=execute,
            source_options=storage.get_source_options,
        )
    [(args, result)] = calls
    assert args["query"].casefold() == "longevity risk"
    assert args.get("source") == ("soa" if named_source else None)
    expected = [recent_url] if window else [recent_url, revisited_url]
    assert result["total"] == len(expected)
    assert [row["source_url"] for row in result["files"]] == expected
    assert "system first collection date" in executors.grounded_answer(tool_id, result, "en")
    if window:
        assert result["first_seen_from"] == "2026-11-26T12:00:00+00:00"
        assert result["first_seen_before"] == "2026-12-03T12:00:00+00:00"
        assert result["source_names"] == [("美国精算师协会", "Society of Actuaries")]
