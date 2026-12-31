import hashlib
import io
from urllib.parse import parse_qs, urlsplit

import pytest
from pypdf import PdfWriter

from ai_actuarial import content_hub as hub
from ai_actuarial.api.services.read import list_files, parse_file_list_query
from tests.postgres_helpers import uninitialized_postgres_url_for_path

PAGE = "https://www.soa.org/research/primer/"
PDF = "https://www.soa.org/research/primer.pdf"
TITLE = "A Primer on Generative AI for Actuaries"


def _pdf(content, *, language=None, title=TITLE):
    document = PdfWriter()
    document.add_blank_page(width=300, height=300)
    document.add_metadata({"/Title": title, "/Subject": content.decode()})
    if language is not None:
        from pypdf.generic import NameObject, TextStringObject

        document._root_object[NameObject("/Lang")] = TextStringObject(language)
    stream = io.BytesIO()
    document.write(stream)
    return stream.getvalue()


def _page(url=PAGE, pdf=PDF, title=TITLE, links=None):
    if links is None:
        links = [(pdf, title), (pdf, title)]
    markup = "".join(f'<p><a href="{href}">{label}</a></p>' for href, label in links)
    return (
        f'<html lang="en"><head><link rel="canonical" href="{url}"></head>'
        f"<body><main><h1>{title}</h1>{markup}</main></body></html>"
    ).encode()


def _database(tmp_path, name):
    return uninitialized_postgres_url_for_path(tmp_path / name)


def _schema(db):
    return parse_qs(urlsplit(db).query)["options"][0].split("=")[-1]


def _ingest(
    db, root, url, raw, title=TITLE, markdown="# Markdown evidence", content_type="application/pdf"
):
    return hub.ingest_live_article(
        canonical_url=url,
        source_page_url=PAGE,
        source_site="soa",
        title=title,
        raw_bytes=raw,
        markdown=markdown,
        content_type=content_type,
        database_url=db,
        data_root=root,
        schema=_schema(db),
    )


def _source(url, receipt):
    return {"url": url, "sha256": receipt["raw_sha256"]}


@pytest.mark.parametrize(
    ("locale", "label", "pdf_language", "confirmed", "capture_alias"),
    [
        ("en", "Download publication", "en", True, False),
        ("en", "Download publication", "en", True, True),
        ("fr", "Télécharger la publication", "fr", True, False),
        ("en", "Télécharger la publication", "en", False, False),
        ("fr", "Download publication", "fr", False, False),
        ("en", "Download publication", "fr", False, False),
    ],
)
def test_cia_publication_button_requires_matching_language_and_cover(
    tmp_path, locale, label, pdf_language, confirmed, capture_alias
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    prefix = "/fr" if locale == "fr" else ""
    page = f"https://www.cia-ica.ca{prefix}/publications/226093e/"
    endpoint = "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php"
    link = endpoint + "?p=839041&fid=839042"
    archived = endpoint + "?fid=839042&p=839041"
    requested, captured = (archived, link) if capture_alias else (link, archived)
    db = _database(tmp_path, "cia-publication")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _ingest(
        db,
        tmp_path,
        page,
        _page(url=page, links=[(requested, label)]).replace(
            b'lang="en"', f'lang="{locale}"'.encode()
        ),
        content_type="text/html",
    )
    target = _ingest(db, tmp_path, archived, _cover(TITLE, TITLE, language=pdf_language))
    result = materials.observe_report_page(
        tmp_path,
        _source(page, source),
        {captured: {"status": "fetched", **_source(archived, target)}},
        **opts,
        live=True,
    )
    [relation] = result["links"]
    assert (relation["status"] == "confirmed" and relation["role"] == "primary") is confirmed
    assert relation["target_url"] == requested


@pytest.mark.parametrize(
    ("language", "fid", "publication", "exact", "confirmed"),
    [
        ("en", 839042, 839041, False, True),
        ("fr", 839045, 839044, False, True),
        ("fr", 840377, 840374, False, False),
        ("fr", 840377, 840374, True, True),
    ],
)
def test_cia_live_relation_checks_the_exact_request_or_proven_query_equivalence(
    tmp_path, language, fid, publication, exact, confirmed
):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.local_collection_runtime import _canonical_url
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover

    section = "/publications" if language == "en" else "/fr/publications"
    page_url = f"https://www.cia-ica.ca{section}/226093/"
    label = "Download publication" if language == "en" else "Télécharger la publication"
    requested = (
        f"https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?p={publication}&fid={fid}"
    )
    archived = _canonical_url(requested)
    html = _page(url=page_url, links=[(requested, label)]).replace(
        b'lang="en"', f'lang="{language}"'.encode()
    )
    raw = _cover(TITLE, TITLE, language=language)
    root, site = tmp_path / "hub", tmp_path / "site"
    db = _database(root, "cia-request-proof")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page = _ingest(db, root, page_url, html, content_type="text/html")
    target = _ingest(db, root, archived, raw)
    capture = {
        "status": "fetched",
        **_source(archived, target),
        "response_url": requested if exact else archived,
        **({"request_url": requested} if exact else {}),
    }
    result = materials.observe_report_page(
        root,
        _source(page_url, page),
        {archived: capture},
        **opts,
        live=True,
        normalize_url=_canonical_url,
    )
    [relation] = result["links"]
    assert relation["target_url"] == requested
    assert (relation["status"] == "confirmed") is confirmed
    if exact:
        assert relation["request_url"] == requested
    database = postgres_url_for_path(site / "db")
    _serve(database, site, page_url, html, page, "2026-12-01T00:00:00Z", "Intro")
    _serve(database, site, archived, raw, target, "2026-12-01T00:00:00Z", "PDF")
    apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": materials.material_projection_page(0, **opts),
        },
        storage_factory=lambda: Storage(database, data_root=site),
    )
    for url, other in [(page_url, archived), (archived, page_url)]:
        detail = get_file_detail(db_path=database, url=url)
        assert {item["url"] for item in detail.get("material_links", []) if item["url"]} == (
            {other} if confirmed else set()
        )


def test_collector_downloads_the_exact_unaliased_cia_cta_within_the_existing_budget(
    tmp_path, monkeypatch
):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    page_url = "https://www.cia-ica.ca/fr/publications/226093f/"
    requested = "https://www.cia-ica.ca/app/themes/wicket/custom/dl_file.php?p=840374&fid=840377"
    archived = runtime._canonical_url(requested)
    html = _page(url=page_url, links=[(requested, "Télécharger la publication")]).replace(
        b'lang="en"', b'lang="fr"'
    )
    html = html.replace(
        b"</main>",
        b"<p>Verified research introduction. " + b"Study details. " * 12 + b"</p></main>",
    )
    raw = _cover(TITLE, TITLE, language="fr")
    sent = []

    class Source:
        def begin_site(self, budget):
            self.site_budget = budget
            self.site_attempts = 0

        def _request(self, url, **kwargs):
            sent.append(url)
            self.site_attempts += 1
            return html, {"content-type": "text/html"}, url

        def _download_file(self, url, directory, **kwargs):
            sent.append(url)
            self.site_attempts += 1
            staging = tmp_path / "cia-request.part"
            staging.write_bytes(raw)
            return (
                staging,
                {"content-type": "application/pdf"},
                url,
                hashlib.sha256(raw).hexdigest(),
                len(raw),
            )

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "state.json")
    state, site_state = {"articles": {}}, {}
    captured = runtime._capture(
        runtime.SITES["cia-research-publications"],
        state,
        Source(),
        tmp_path,
        site_state,
        initial_frontier=[{"url": page_url, "kind": "page", "depth": 1}],
        request_limit=2,
    )
    assert sent == [page_url, requested]
    assert captured["request_count"] == 2
    assert {row["url"] for row in captured["downloads"]} == {page_url, archived}

    db = _database(tmp_path, "cia-exact-capture")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page = _ingest(db, tmp_path, page_url, html, content_type="text/html")
    target = _ingest(db, tmp_path, archived, raw)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(*args, **(kwargs | opts)),
    )
    runtime._persist_report_observations(
        state, {"data_root": tmp_path}, db, "cia-research-publications"
    )
    [event] = materials.material_projection_page(0, **opts)
    [link] = event["links"]
    assert (link["status"], link["page_version_id"], link["target_version_id"]) == (
        "confirmed",
        page["content_version_id"],
        target["content_version_id"],
    )
    assert (link["target_url"], link["request_url"], link["resolved_url"]) == (
        requested,
        requested,
        archived,
    )


@pytest.mark.parametrize(
    "change",
    [
        "template",
        "body",
        "withdrawal",
        "replacement",
        "edited_with_replacements",
        "edited_after_partial_history",
        "replacement_without_intro_edit",
        "new_url",
        "network_failure",
        "mismatch",
        "unpaired_same",
        "unpaired_conflict",
    ],
)
def test_current_intro_revalidates_only_unchanged_archived_pairs(tmp_path, change):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    db = _database(tmp_path, "intro-reverify")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    translation_url = "https://www.soa.org/research/primer-zh.pdf"
    links = [(PDF, TITLE), (translation_url, "Chinese translation")]
    raw = _page(links=links).replace(
        b"</main>", b'<a href="mailto:?body=old">Share</a><p>Research summary.</p></main>'
    )
    old = _ingest(db, tmp_path, PAGE, raw, content_type="text/html")
    body = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE))
    translation = _ingest(db, tmp_path, translation_url, _cover(TITLE, TITLE, language="zh"))
    initial = materials.observe_report_page(
        tmp_path,
        _source(PAGE, old),
        {
            PDF: {"status": "fetched", **_source(PDF, body)},
            translation_url: {"status": "fetched", **_source(translation_url, translation)},
        },
        **opts,
        live=True,
    )
    assert {(row["role"], row["status"]) for row in initial["links"]} == {
        ("primary", "confirmed"),
        ("translation", "confirmed"),
    }
    [original_event] = materials.material_projection_page(0, **opts)
    changed = raw.replace(b"<main>", b'<main class="new-theme">').replace(b"body=old", b"body=new")
    fetches = {}
    if change == "body":
        changed = changed.replace(b"Research summary.", b"Revised analysis.")
    elif change == "withdrawal":
        changed = changed.replace(
            f'<a href="{translation_url}">Chinese translation</a>'.encode(), b""
        )
    elif change == "replacement":
        target = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE, "Revised report"))
        fetches[PDF] = {"status": "fetched", **_source(PDF, target)}
    elif change in {"edited_with_replacements", "edited_after_partial_history"}:
        if change == "edited_after_partial_history":
            intermediate = _ingest(
                db,
                tmp_path,
                PAGE,
                raw.replace(b"body=old", b"body=middle"),
                content_type="text/html",
            )
            previous = materials.observe_report_page(
                tmp_path,
                _source(PAGE, intermediate),
                {
                    PDF: {"status": "fetched", **_source(PDF, body)},
                    translation_url: {"status": "retrieval_failed"},
                },
                **opts,
                live=True,
            )
            assert [row["role"] for row in previous["links"] if row["status"] == "confirmed"] == [
                "primary"
            ]
        changed = changed.replace(b"Research summary.", b"Revised analysis.")
        target = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE, "Revised report"))
        wrong_translation = _ingest(
            db,
            tmp_path,
            translation_url,
            _cover("Unrelated paper", "Unrelated paper", language="zh"),
        )
        fetches = {
            PDF: {"status": "fetched", **_source(PDF, target)},
            translation_url: {"status": "fetched", **_source(translation_url, wrong_translation)},
        }
    elif change == "replacement_without_intro_edit":
        changed = raw
        wrong_translation = _ingest(
            db,
            tmp_path,
            translation_url,
            _cover("Unrelated paper", "Unrelated paper", language="zh"),
        )
        fetches = {
            PDF: {"status": "fetched", **_source(PDF, body)},
            translation_url: {"status": "fetched", **_source(translation_url, wrong_translation)},
        }
    elif change == "new_url":
        new_url = PDF.replace(".pdf", "-new.pdf")
        changed = changed.replace(PDF.encode(), new_url.encode())
        target = _ingest(db, tmp_path, new_url, _cover(TITLE, TITLE, "Replacement"))
        fetches[new_url] = {"status": "fetched", **_source(new_url, target)}
    elif change == "network_failure":
        fetches[PDF] = {"status": "retrieval_failed"}
    elif change == "mismatch":
        fetches[PDF] = {"status": "fetched", "url": PDF, "sha256": "c" * 64}
    elif change.startswith("unpaired"):
        fetches[PDF] = {
            "status": "source_recheck_required",
            "url": PDF,
            "observed_sha256": body["raw_sha256"] if change == "unpaired_same" else "c" * 64,
        }
    current = _ingest(db, tmp_path, PAGE, changed, content_type="text/html")
    result = materials.observe_report_page(
        tmp_path, _source(PAGE, current), fetches, **opts, live=True
    )
    confirmed = {row["role"]: row for row in result["links"] if row["status"] == "confirmed"}
    if change in {"template", "unpaired_same"}:
        assert set(confirmed) == {"primary", "translation"}
        assert confirmed["primary"]["target_version_id"] == body["content_version_id"]
        assert confirmed["translation"]["target_version_id"] == translation["content_version_id"]
        assert all(
            row["page_version_id"] == current["content_version_id"] for row in confirmed.values()
        )
    elif change == "replacement_without_intro_edit":
        assert current["content_version_id"] == old["content_version_id"]
        assert set(confirmed) == {"primary"}
        replacement = next(row for row in result["links"] if row["target_url"] == translation_url)
        assert replacement["reason"] == "source_recheck_required"
        assert replacement["target_version_id"] is None
    else:
        assert "primary" not in confirmed
        if change in {"edited_with_replacements", "edited_after_partial_history"}:
            assert not confirmed
            assert {row["reason"] for row in result["links"]} == {"source_recheck_required"}
    assert materials.material_projection_page(0, **opts)[0] == original_event
    assert not materials.observe_report_page(
        tmp_path, _source(PAGE, current), fetches, **opts, live=True
    )["changed"]


def test_relationship_inventory_cursor_and_exact_reviewed_backfill(tmp_path):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "reviewed-materials")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    raw = _page(links=[(PDF, TITLE)])
    old = _ingest(db, tmp_path, PAGE, raw)
    body = _ingest(db, tmp_path, PDF, _pdf(b"archived"))
    paired = {PDF: {"status": "fetched", **_source(PDF, body)}}
    materials.observe_report_page(tmp_path, _source(PAGE, old), paired, **opts, live=True)
    current = _ingest(db, tmp_path, PAGE, raw.replace(b"<main>", b'<main class="current">'))

    another = PAGE.replace("primer", "another")
    another_pdf = PDF.replace("primer", "another")
    extra = _ingest(db, tmp_path, another, _page(url=another, links=[(another_pdf, TITLE)]))
    extra_body = _ingest(db, tmp_path, another_pdf, _pdf(b"another"))
    materials.observe_report_page(
        tmp_path,
        _source(another, extra),
        {another_pdf: {"status": "fetched", **_source(another_pdf, extra_body)}},
        **opts,
        live=True,
    )
    first = materials.material_relationship_inventory(**opts, limit=1)
    assert first["has_more"]
    [active] = first["sources"]
    assert active["version_id"] == current["content_version_id"]
    assert [change["reason"] for change in active["changes"]] == ["missing_current"]
    assert active["historical"][0]["page_version_id"] == old["content_version_id"]
    newest = _ingest(
        db,
        tmp_path,
        another,
        _page(url=another, links=[(another_pdf, TITLE)]).replace(b"<main>", b'<main id="new">'),
    )
    rest = materials.material_relationship_inventory(
        **opts, after=first["next_after_version"], through=first["through_version"], limit=1
    )
    assert [row["version_id"] for row in rest["sources"]] == [extra["content_version_id"]]
    assert not rest["has_more"]
    assert (
        materials.material_relationship_inventory(**opts)["next_after_version"]
        == newest["content_version_id"]
    )

    evidence = {
        "schema_version": 1,
        "pages": [
            {
                **_source(PAGE, current),
                "targets": [
                    {
                        "target_url": PDF,
                        "resolved_url": PDF,
                        "sha256": body["raw_sha256"],
                        "provenance": "reviewed paired response and cover",
                    }
                ],
            }
        ],
    }
    version = current["content_version_id"]
    args = {**opts, "version_ids": [version], "evidence": evidence}
    preview = materials.backfill_materials(tmp_path, **args)
    assert [row["page_version_id"] for row in preview["matched"]] == [version]
    assert preview["pages_changed"] == 0
    with pytest.raises(ValueError, match="requires an evidence file and reviewed preview"):
        materials.backfill_materials(tmp_path, **args, apply=True)
    with pytest.raises(ValueError, match="preview changed"):
        materials.backfill_materials(tmp_path, **args, apply=True, expected_preview={})
    applied = materials.backfill_materials(tmp_path, **args, apply=True, expected_preview=preview)
    assert applied["pages_changed"] == 1
    repeated = materials.backfill_materials(tmp_path, **args, apply=True, expected_preview=preview)
    assert repeated["pages_changed"] == 0
    assert not materials.material_relationship_inventory(**opts, versions=[version])["sources"][0][
        "changes"
    ]


@pytest.mark.parametrize("replacement_side", ["source", "target", "while_applying"])
def test_reviewed_active_backfill_rejects_superseded_versions(
    tmp_path, monkeypatch, replacement_side
):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "stale-reviewed-pair")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    _ingest(db, tmp_path, PAGE, _page(links=[(PDF, TITLE)]).replace(b"<main>", b'<main id="old">'))
    source = _ingest(db, tmp_path, PAGE, _page(links=[(PDF, TITLE)]))
    _ingest(db, tmp_path, PDF, _pdf(b"previous"))
    target = _ingest(db, tmp_path, PDF, _pdf(b"reviewed"))
    evidence = {
        "schema_version": 1,
        "pages": [
            {
                **_source(PAGE, source),
                "targets": [
                    {
                        "target_url": PDF,
                        "resolved_url": PDF,
                        "sha256": target["raw_sha256"],
                        "provenance": "verified paired response",
                    }
                ],
            }
        ],
    }
    args = {**opts, "version_ids": [source["content_version_id"]], "evidence": evidence}
    preview = materials.backfill_materials(tmp_path, **args)
    assert [row["target_version_id"] for row in preview["matched"]] == [
        target["content_version_id"]
    ]
    if replacement_side == "source":
        _ingest(
            db, tmp_path, PAGE, _page(links=[(PDF, TITLE)]).replace(b"<main>", b'<main id="new">')
        )
    elif replacement_side == "target":
        _ingest(db, tmp_path, PDF, _pdf(b"after review"))
    else:
        observe = materials.observe_report_page

        def replace_after_recheck(*args, **kwargs):
            if kwargs.get("reviewed_links"):
                _ingest(db, tmp_path, PDF, _pdf(b"after the second preview"))
            return observe(*args, **kwargs)

        monkeypatch.setattr(materials, "observe_report_page", replace_after_recheck)
    with pytest.raises(ValueError, match="preview changed|no longer current"):
        materials.backfill_materials(tmp_path, **args, apply=True, expected_preview=preview)
    assert not materials.material_projection_page(0, **opts)
    archived = materials.backfill_materials(tmp_path, **args)
    assert [row["target_version_id"] for row in archived["matched"]] == [
        target["content_version_id"]
    ]


@pytest.mark.parametrize(
    ("case", "observed"),
    [
        ("word", "docx"),
        ("embedded-pdf", "docx"),
        ("link-only", "docx"),
        ("bad-encoding", "unknown"),
        ("bad-main-header", "unknown"),
        ("fragment", "html"),
        ("div-fragment", "html"),
        ("paragraph-fragment", "html"),
        ("heading-fragment", "html"),
        ("heading-after-comment", "html"),
        ("heading-declared-pdf", "html"),
        ("list-fragment", "html"),
        ("xhtml-doctype", "html"),
        ("xhtml-doctype-comments", "html"),
        ("xhtml-utf16-le", "html"),
        ("xhtml-utf16-be", "html"),
        ("utf16-xml-not-html", "unknown"),
        ("utf16-xml-no-declaration", "unknown"),
        ("utf16-text-pdf-marker", "unknown"),
        ("mime-only", "unknown"),
        ("xml-not-html", "unknown"),
        ("zip-intact", "zip"),
        ("zip-bad-member-header", "unknown"),
        ("zip-truncated", "unknown"),
        ("zip-declared-html", "zip"),
    ],
)
def test_pdf_declared_non_pdf_original_matches_download_and_archive(
    tmp_path, monkeypatch, case, observed
):
    from codecs import BOM_UTF16_BE, BOM_UTF16_LE
    from zipfile import BadZipFile, ZipExtFile, ZipFile

    from docx import Document

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    fragments = {
        "fragment": b"<title>Download unavailable</title><p>Retry later.</p>",
        "div-fragment": b'<div class="download-error"><p>The document is temporarily unavailable.</p></div>',
        "paragraph-fragment": b"\xef\xbb\xbf\n<P data-id=42>Retry this request later.</P>",
        "heading-fragment": b"<h1>Service unavailable</h1><hr>",
        "heading-after-comment": b"<!-- gateway --> \r\n<!-- outage --> <h1>Service unavailable</h1><hr>",
        "heading-declared-pdf": b"<h1>Service unavailable</h1><hr>",
        "list-fragment": b"<ul class='errors'><li>Attachment temporarily unavailable</li></ul>",
        "xhtml-doctype": (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
            b'"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">\n'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Unavailable</title></head>'
            b"<body><p>Service unavailable</p></body></html>"
        ),
        "xhtml-doctype-comments": (
            b'<?xml version="1.0"?><!-- upstream gateway --><!DOCTYPE html>\n'
            b'<!-- unavailable --><html xmlns="http://www.w3.org/1999/xhtml">'
            b"<head><title>Unavailable</title></head><body><p>Please retry</p></body></html>"
        ),
        "mime-only": b"Upstream returned no usable content.",
        "xml-not-html": b'<?xml version="1.0"?><feed><title>Not an HTML response</title></feed>',
    }
    xhtml_utf16 = fragments["xhtml-doctype"].replace(b'encoding="UTF-8"', b'encoding="UTF-16"')
    fragments.update(
        {
            "xhtml-utf16-le": BOM_UTF16_LE + xhtml_utf16.decode("ascii").encode("utf-16-le"),
            "xhtml-utf16-be": BOM_UTF16_BE + xhtml_utf16.decode("ascii").encode("utf-16-be"),
            "utf16-xml-not-html": BOM_UTF16_BE
            + '<?xml version="1.0" encoding="UTF-16"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Not HTML</title></feed>'.encode(
                "utf-16-be"
            ),
            "utf16-xml-no-declaration": BOM_UTF16_LE
            + '<feed xmlns="http://www.w3.org/2005/Atom"><title>Not HTML</title></feed>'.encode(
                "utf-16-le"
            ),
            "utf16-text-pdf-marker": BOM_UTF16_LE
            + "Response did not contain %PDF-1.7".encode("utf-16-le"),
        }
    )
    if case in fragments:
        raw = fragments[case]
        mime = "text/html; charset=utf-8"
        if "utf16" in case:
            mime = "application/xhtml+xml; charset=utf-16"
        elif case == "list-fragment" or case.startswith("xhtml-"):
            mime = "application/xhtml+xml; charset=utf-8"
        elif case == "heading-declared-pdf":
            mime = "application/pdf"
        elif case == "xml-not-html":
            mime = "application/xml"
    elif case.startswith("zip-"):
        output = io.BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("README.txt", "<h1>Notes for this package</h1>")
            archive.writestr("data.csv", "year,count\n2026,19\n")
        raw = output.getvalue()
        mime = "text/html; charset=utf-8" if case == "zip-declared-html" else "application/pdf"
        if case == "zip-bad-member-header":
            with ZipFile(output) as archive:
                offset = archive.getinfo("data.csv").header_offset
            raw = raw[:offset] + b"\0" * 4 + raw[offset + 4 :]
            with ZipFile(io.BytesIO(raw)) as archive:
                with pytest.raises(BadZipFile, match="Bad magic number"):
                    archive.open("data.csv")
        elif case == "zip-truncated":
            raw = raw[:-7]
    else:
        output, docx = io.BytesIO(), io.BytesIO()
        document = Document()
        document.add_paragraph(TITLE)
        document.save(docx)
        with ZipFile(docx) as document_archive, ZipFile(output, "w") as archive:
            if case == "embedded-pdf":
                archive.writestr("word/media/embedded.pdf", b"%PDF-1.7\nembedded file")
            for entry in document_archive.infolist():
                raw_entry = document_archive.read(entry)
                if case == "bad-encoding" and entry.filename == "[Content_Types].xml":
                    raw_entry = raw_entry.replace(b"UTF-8", b"UTF-9")
                archive.writestr(entry, raw_entry)
        raw, mime = output.getvalue(), "application/pdf"
    if case == "bad-main-header":
        with ZipFile(io.BytesIO(raw)) as archive:
            offset = archive.getinfo("word/document.xml").header_offset
        raw = raw[:offset] + b"broken" + raw[offset + len(b"broken") :]
        with ZipFile(io.BytesIO(raw)) as archive:
            with pytest.raises(BadZipFile, match="Bad magic number"):
                archive.open("word/document.xml")
    if case == "word":
        read = ZipExtFile.read

        def read_type_marker(stream, *args, **kwargs):
            assert stream.name != "word/document.xml"
            return read(stream, *args, **kwargs)

        monkeypatch.setattr(ZipExtFile, "read", read_type_marker)
    target = PDF
    if case == "link-only":
        target = "https://www.soa.org/research/download?id=1"
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    page_raw = _page(links=[(target, TITLE)])
    if case == "link-only":
        page_raw = page_raw.replace(b"<a href=", b'<a type="application/pdf" href=')
    digest = hashlib.sha256(raw).hexdigest()

    class Source:
        def __init__(self, response=raw, content_type=mime):
            self.response = response
            self.content_type = content_type

        def begin_site(self, limit):
            self.site_budget = limit
            self.site_attempts = 0

        def _download_file(self, url, path, **_kwargs):
            self.site_attempts += 1
            staging = tmp_path / "simulated-download.part"
            staging.write_bytes(self.response)
            return (
                staging,
                {"content-type": self.content_type},
                url,
                hashlib.sha256(self.response).hexdigest(),
                len(self.response),
            )

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(materials, "PdfReader", lambda *_a, **_kw: pytest.fail("sent to PDF"))
    monkeypatch.setattr("pypdf.PdfReader", lambda *_a, **_kw: pytest.fail("sent to PDF"))
    state, site_state = {"articles": {}}, {}
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",))
    capture = runtime._capture(
        site,
        state,
        Source(),
        tmp_path,
        site_state,
        initial_frontier=[{"url": target, "kind": "document", "expected_pdf": True}],
    )
    assert not capture["downloads"]
    live = state["report_capture_rounds"][site_state["material_round"]]["fetches"][target]
    assert live["status"] == "response_not_accepted"

    db = _database(tmp_path, "original-format")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page = _ingest(db, tmp_path, PAGE, page_raw, content_type="text/html")
    historical = _ingest(db, tmp_path, target, raw, content_type=mime)
    [live_link] = materials.observe_report_page(
        tmp_path, _source(PAGE, page), {target: live}, **opts
    )["links"]
    [archive_link] = materials.observe_report_page(
        tmp_path,
        _source(PAGE, page),
        {target: {"status": "fetched", **_source(target, historical)}},
        **opts,
    )["links"]
    if case in fragments:
        round_state = state["report_capture_rounds"][site_state["material_round"]]
        round_state["pages"][runtime._file_key(PAGE, page["raw_sha256"])] = {
            **_source(PAGE, page),
            "capture_order": live["capture_order"] - 1,
            "scheduled_attachments": [target],
        }

        def observe(*args, **kwargs):
            return materials.observe_report_page(*args, **{**kwargs, **opts})

        monkeypatch.setattr(runtime, "observe_report_page", observe)
        runtime._persist_report_observations(state, {"data_root": tmp_path}, db, "soa")
        [persisted] = materials.read_report_artifact(
            tmp_path, page["content_version_id"], page["raw_sha256"], **opts
        )["links"]
        waiting = [
            url
            for observation in state["report_capture_rounds"].values()
            for pending in observation.get("waiting", {}).values()
            for url in pending["targets"]
        ]
        # An independently downloaded PDF should only queue a recheck for a genuinely pending link.
        result = runtime._capture(
            site,
            state,
            Source(_pdf(b"Later PDF body"), "application/pdf"),
            tmp_path,
            {},
            initial_frontier=[{"kind": "document", "url": target, "expected_pdf": True}],
        )
        assert len(result["downloads"]) == 1
        rechecks = runtime._persist_report_observations(state, {"data_root": tmp_path}, db, "soa")
        queue = []
        runtime._queue_report_recheck(site, state, queue, 0, set(), set())
        expected_reason = "returned_html" if observed == "html" else "declared_pdf_mismatch"
        assert (
            persisted["reason"],
            live_link["reason"],
            archive_link["reason"],
            waiting,
            rechecks,
        ) == (
            expected_reason,
            expected_reason,
            expected_reason,
            [] if observed == "html" else [target],
            0 if observed == "html" else 1,
        )
        assert [item["url"] for item in queue] == ([] if observed == "html" else [PAGE])
        assert persisted["observed_sha256"] == digest and persisted["response_url"] == target
    assert "declared PDF link returned a non-PDF response" in capture["errors"][0]
    assert live_link["status"] == archive_link["status"] == "unavailable"
    assert live_link["actual_type"] == archive_link["actual_type"] == observed
    assert (
        live_link["original_format"]
        == archive_link["original_format"]
        == {
            "declared_content_type": mime,
            "declared_extension": "" if case == "link-only" else ".pdf",
            "observed_type": observed,
            "conflict_reason": "" if case == "link-only" else "declared_pdf_mismatch",
        }
    )
    assert live_link["observed_sha256"] == archive_link["target_sha256"] == digest
    assert live_link["response_url"] == archive_link["resolved_url"] == target
    assert "non-PDF response" in live_link["rejection_error"]
    expected_reason = "returned_html" if observed == "html" else "declared_pdf_mismatch"
    assert live_link["reason"] == archive_link["reason"] == expected_reason
    if case not in fragments and case != "link-only" and observed != "html":
        with pytest.raises(
            runtime.RuntimeErrorSafe, match=f"unsupported document bytes \\({observed}\\)"
        ):
            runtime._extract_markdown(raw, mime, target, tmp_path)


def test_pdf_with_a_short_prefix_reuses_the_existing_archive_gate():
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from ai_actuarial.original_format import inspect_original

    pdf = _pdf(b"PDF with a short leading prefix")
    raw = b"publisher prefix\n" + pdf
    assert materials._kind(raw) == "pdf"
    assert runtime._detect_kind(raw, "application/pdf", PDF) == "unknown"
    for source in (pdf, raw):
        assert inspect_original(source, "text/html; charset=utf-8", PDF)["observed_type"] == "pdf"
    assert materials._kind(b"<p>The missing file should have started with %PDF-</p>") == "html"


@pytest.mark.parametrize(
    "entry",
    [
        "xlsx-attachment",
        "rtf-attachment",
        "declared-pdf-link",
        "pdf-url",
        "pdf-href-redirect",
        "pdf-response-redirect",
    ],
)
def test_attachment_with_pdf_mime_keeps_existing_report_acceptance(tmp_path, monkeypatch, entry):
    from openpyxl import Workbook

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    mime = "application/pdf"
    url = "https://www.soa.org/research/supplement"
    if entry == "rtf-attachment":
        target = f"{url}.rtf"
        marker = "Rich text with verified supplemental data. " * 4
        raw = b"{\\rtf1\\ansi " + marker.encode("ascii") + b"}"
        detected, observed = "text", "unknown"
    else:
        target = PDF if entry in {"pdf-url", "pdf-response-redirect"} else f"{url}.xlsx"
        document = Workbook()
        marker = "Public spreadsheet with verified supplemental data. " * 4
        document.active.append([marker])
        output = io.BytesIO()
        document.save(output)
        raw = output.getvalue()
        detected = observed = "xlsx"
    requested = {"pdf-href-redirect": PDF, "pdf-response-redirect": f"{url}.xlsx"}.get(
        entry, target
    )
    digest = hashlib.sha256(raw).hexdigest()

    class Source:
        def begin_site(self, limit):
            self.site_budget = limit
            self.site_attempts = 0

        def _download_file(self, url, path, **kwargs):
            self.site_attempts += 1
            file = tmp_path / "workbook.part"
            file.write_bytes(raw)
            return file, {"content-type": mime}, target, digest, len(raw)

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(materials, "PdfReader", lambda *args, **kwargs: pytest.fail("sent to PDF"))
    monkeypatch.setattr("pypdf.PdfReader", lambda *args, **kwargs: pytest.fail("sent to PDF"))
    state, site_state = {"articles": {}}, {}
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",))
    capture = runtime._capture(
        site,
        state,
        Source(),
        tmp_path,
        site_state,
        initial_frontier=[
            {"url": requested, "kind": "document", "expected_pdf": entry == "declared-pdf-link"}
        ],
    )
    live = state["report_capture_rounds"][site_state["material_round"]]["fetches"][requested]
    if entry in {"xlsx-attachment", "rtf-attachment", "pdf-href-redirect"}:
        [article] = capture["downloads"]
        assert article["detected_kind"] == detected
        assert marker.strip() in runtime._extract_markdown(raw, mime, target, tmp_path)
    else:
        assert not capture["downloads"] and live["status"] == "response_not_accepted"

    db = _database(tmp_path, "supplement-format")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page_raw = _page(links=[(requested, "Supplement to the report")])
    if entry == "declared-pdf-link":
        page_raw = page_raw.replace(b"<a href=", b'<a type="application/pdf" href=')
    page = _ingest(db, tmp_path, PAGE, page_raw, content_type="text/html")
    archived = _ingest(db, tmp_path, target, raw, content_type=mime)
    [live_link] = materials.observe_report_page(
        tmp_path, _source(PAGE, page), {requested: live}, **opts
    )["links"]
    [archive_link] = materials.observe_report_page(
        tmp_path,
        _source(PAGE, page),
        {requested: {"status": "fetched", **_source(target, archived)}},
        **opts,
    )["links"]
    expected = (
        ("attachment", "confirmed", "verified_source_and_target")
        if entry in {"xlsx-attachment", "rtf-attachment"}
        else ("attachment", "unavailable", "declared_pdf_mismatch")
    )
    for link in (live_link, archive_link):
        assert (link["role"], link["status"], link["reason"]) == expected
        assert link["resolved_url"] == target
        assert (link["observed_sha256"] or link["target_sha256"]) == digest
        assert link["original_format"] == {
            "declared_content_type": mime,
            "declared_extension": "." + target.rsplit(".", 1)[1],
            "observed_type": observed,
            "conflict_reason": "declared_pdf_mismatch",
        }


@pytest.mark.parametrize(
    "case",
    [
        "archived-cache",
        "ordinary-http",
        "absent",
        "explicit-octet-stream",
        "mixed-case",
        "legacy-article",
    ],
)
def test_pdf_capture_keeps_original_mime_after_hub_ingest(tmp_path, monkeypatch, case):
    from functools import partial

    from ai_actuarial import capacity
    from ai_actuarial import collection_catalog as catalog
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from tests.test_local_collection_runtime import _generated_text_pdf

    from_cache = case == "archived-cache"
    missing_header = case in {"absent", "legacy-article"}
    scope = next(
        scope
        for scope in runtime.SITE_SKILLS["iaba"][1]
        if scope.format == "file" and scope.source_url
    )
    if case in {"archived-cache", "ordinary-http"}:
        site = runtime.SITES["iaba"]
        url, page_url = scope.url, scope.source_url
    else:
        url = "https://www.soa.org/api/attachments/format-fixture"
        site = runtime.Site("soa", "collect", (PAGE,), ("www.soa.org",))
        page_url = PAGE
    mime = {
        "absent": "",
        "legacy-article": "",
        "explicit-octet-stream": "application/octet-stream",
        "mixed-case": "Application/PDF",
    }.get(case, "application/pdf")
    raw = _generated_text_pdf()
    digest = hashlib.sha256(raw).hexdigest()
    artifact = tmp_path / digest
    artifact.write_bytes(raw)

    class NoNetwork:
        def begin_site(self, budget):
            self.site_budget = budget
            self.site_attempts = 0

    class OrdinaryResponse(NoNetwork):
        def _download_file(self, requested, path, **kwargs):
            self.site_attempts += 1
            staging = tmp_path / "ordinary.part"
            staging.write_bytes(raw)
            return (
                staging,
                {} if missing_header else {"content-type": mime},
                requested,
                digest,
                len(raw),
            )

    state = {"articles": {}}
    if from_cache:
        archived_page = {
            "url": url,
            "content_type": mime,
            "sha256": digest,
            "artifact_path": str(artifact),
        }
        entries, next_pages = runtime._catalog_parse_observation(
            site, scope, dict(archived_page), raw
        )
        archived_page.update(entries=entries, next_pages=next_pages)
        inventory = {}
        catalog.finish_scope(inventory, scope, "old", "2026-12-12", entries, [archived_page])
        state["sites"] = {site.site_id: {"catalog": inventory}}
        by_scope = runtime._replay_catalog(site.site_id, state, "old")["scopes"]
        [replayed] = [row for row in by_scope if row["scope_url"] == url]
        [original] = replayed["file_originals"]
        assert original["original_format"]["declared_content_type"] == mime
        frontier = runtime._catalog_frontier(
            inventory, {}, catalog.catalog_current_sources(inventory), "2026-12-13"
        )
        crawler = NoNetwork()
    else:
        frontier = [{"url": url, "kind": "document", "title": scope.title}]
        crawler = OrdinaryResponse()
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)
    result = runtime._capture(site, state, crawler, tmp_path, {}, initial_frontier=frontier)
    assert result["request_count"] == (0 if from_cache else 1)
    [article] = result["downloads"]
    legacy_type = "application/octet-stream" if from_cache or missing_header else mime
    assert article["content_type"] == legacy_type
    assert article["original_format"]["declared_content_type"] == mime
    markdown = runtime._convert_article(article, tmp_path)
    assert "Actuarial public PDF extraction text." in markdown
    expected_format = article["original_format"]
    if case == "legacy-article":
        del article["original_format"]
        expected_format = {**expected_format, "declared_content_type": legacy_type}

    db = _database(tmp_path, "capture-original-mime")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    monkeypatch.setattr(
        runtime, "ingest_live_article", partial(hub.ingest_live_article, schema=opts["schema"])
    )
    first = runtime._ingest_live_capture(article, {"data_root": tmp_path}, db, raw, markdown)
    repeat = runtime._ingest_live_capture(article, {"data_root": tmp_path}, db, raw, markdown)
    assert repeat["already_imported"]
    assert repeat["source_snapshot_id"] == first["source_snapshot_id"]
    assert repeat["content_version_id"] == first["content_version_id"]
    archived = materials.read_report_artifact(tmp_path, first["content_version_id"], digest, **opts)
    assert (archived["url"], archived["raw_sha256"], archived["raw_bytes"]) == (url, digest, raw)
    assert archived["original_format"] == expected_format

    page_bytes = _page(url=page_url, links=[(url, "Supplement to the report")])
    page = _ingest(db, tmp_path, page_url, page_bytes, content_type="text/html")
    [link] = materials.observe_report_page(
        tmp_path,
        _source(page_url, page),
        {url: {"status": "fetched", **_source(url, first)}},
        **opts,
    )["links"]
    assert (link["resolved_url"], link["target_sha256"], link["actual_type"]) == (
        url,
        digest,
        "pdf",
    )
    assert link["original_format"] == expected_format
    [source] = hub.content_hub_show_url(url, **opts)["source_records"]
    metadata = source["source_metadata"]
    assert metadata["content_type"] == legacy_type.lower()
    assert metadata.get("original_declared_content_type") == (
        mime if case in {"archived-cache", "absent", "mixed-case"} else None
    )

    if from_cache:
        # An older version at the same URL must retain its legacy declaration fallback.
        old = _ingest(db, tmp_path, url, _pdf(b"Old PDF"), content_type="application/octet-stream")
        old_artifact = materials.read_report_artifact(
            tmp_path, old["content_version_id"], old["raw_sha256"], **opts
        )
        assert (
            old_artifact["original_format"]["declared_content_type"] == "application/octet-stream"
        )
        still_exact = materials.read_report_artifact(
            tmp_path, first["content_version_id"], digest, **opts
        )
        assert still_exact["original_format"] == expected_format


def test_page_anchors_and_pdf_revisions_keep_exact_versions_and_archive(tmp_path):
    from ai_actuarial import report_materials as materials

    root = tmp_path / "hub"
    db = _database(tmp_path, "hub-db")
    hub.apply_content_hub_schema(db, schema=_schema(db))
    page = _ingest(db, root, PAGE, _page(), markdown="# Introduces this report")
    body1 = _ingest(db, root, PDF, _pdf(b"first"), markdown="# Only in the first PDF")
    body2 = _ingest(db, root, PDF, _pdf(b"second"), markdown="# Only in the revised PDF")
    fetch = {PDF: {"status": "fetched", **_source(PDF, body1)}}
    first = materials.observe_report_page(
        root, _source(PAGE, page), fetch, database_url=db, schema=_schema(db), live=True
    )
    second = materials.observe_report_page(
        root,
        _source(PAGE, page),
        {PDF: {"status": "fetched", **_source(PDF, body2)}},
        database_url=db,
        schema=_schema(db),
        live=True,
    )
    assert [item["role"] for item in first["links"]] == ["primary", "primary"]
    assert [item["position"] for item in first["links"]] == [1, 2]
    assert [item["target_version_id"] for item in second["links"]] == [
        body2["content_version_id"]
    ] * 2
    assert [item["status"] for item in second["links"]] == ["pending"] * 2
    assert (
        materials.observe_report_page(
            root, _source(PAGE, page), fetch, database_url=db, schema=_schema(db), live=True
        )["changed"]
        is False
    )
    for receipt, value, text in (
        (body1, b"first", "# Only in the first PDF"),
        (body2, b"second", "# Only in the revised PDF"),
    ):
        archived = materials.read_report_artifact(
            root,
            receipt["content_version_id"],
            receipt["raw_sha256"],
            database_url=db,
            schema=_schema(db),
        )
        assert archived["raw_bytes"] == _pdf(value)
        assert archived["markdown"] == text
        assert archived["markdown_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    plan = materials.observe_report_page(
        root, _source(PAGE, page), {}, database_url=db, schema=_schema(db)
    )
    assert {item["status"] for item in plan["links"]} == {"pending"}


def test_existing_file_view_and_snapshots_are_explicitly_ungrouped():
    assert parse_file_list_query({}).view == "files"
    assert parse_file_list_query({"view": "materials"}).view == "materials"
    assert parse_file_list_query({"view": "materials", "snapshot_id": "frozen"}).view == "files"
    assert (
        parse_file_list_query(
            {
                "view": "materials",
                "first_seen_from": "2026-11-30T00:00:00Z",
                "first_seen_before": "2026-12-07T00:00:00Z",
            }
        ).view
        == "files"
    )


def _serve(db, root, url, raw, receipt, time, markdown, *, version=True):
    from ai_actuarial.storage import Storage

    storage = Storage(db, data_root=root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f'{receipt["raw_sha256"]}.original'
        path.write_bytes(raw)
        previous = storage.get_file_with_catalog(url)
        storage.upsert_file(
            url,
            receipt["raw_sha256"],
            TITLE,
            "SOA",
            PAGE,
            url.split("/")[-1],
            str(path),
            len(raw),
            "application/pdf" if url.endswith(".pdf") else "text/html",
            None,
            None,
            None,
        )
        metadata = {
            "hub_enrichment": {
                "content_version_id": receipt["content_version_id"],
                "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            }
        }
        storage.upsert_catalog_item(
            {
                "url": url,
                "sha256": receipt["raw_sha256"],
                "title": TITLE,
                "category": "AI",
                "bilingual_metadata": metadata if version else {},
            },
            pipeline_version="test",
            status="ok",
        )
        storage.update_file_markdown(url, markdown, "test")
        storage._conn.execute("UPDATE files SET first_seen = ? WHERE url = ?", (time, url))
        if previous is None:
            storage._conn.execute("UPDATE files SET last_seen = ? WHERE url = ?", (time, url))
        if version:
            storage.record_hub_file_version(
                url, receipt["content_version_id"], receipt["raw_sha256"], previous
            )
    finally:
        storage.close()


def test_two_target_failure_replay_and_current_file_operations(tmp_path, monkeypatch):
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail, get_file_markdown
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    schema = _schema(db)
    hub_root = tmp_path / "hub"
    hub.apply_content_hub_schema(db, schema=schema)
    page_raw, body_raw = _page(), _pdf(b"body")
    page = _ingest(db, hub_root, PAGE, page_raw)
    options = {"database_url": db, "schema": schema}
    pending = materials.observe_report_page(hub_root, _source(PAGE, page), {}, **options, live=True)
    assert {item["status"] for item in pending["links"]} == {"missing"}
    body = _ingest(db, hub_root, PDF, body_raw, markdown="Only the report body text")
    target_db = {
        target: postgres_url_for_path(tmp_path / target / "db") for target in ("china", "overseas")
    }
    target_root = {target: tmp_path / target for target in target_db}
    dates = {
        "china": ("2026-05-15T20:45:05-04:00", "2026-12-01T06:17:05-05:00"),
        "overseas": ("2026-10-15T19:30:18-04:00", "2026-12-01T06:17:05-05:00"),
    }

    def apply(target, payload):
        return apply_material_projection(
            payload,
            storage_factory=lambda: Storage(target_db[target], data_root=target_root[target]),
        )

    def invoke(_config, target, payload):
        assert payload["operation"] == "sync_report_materials"
        assert "items" not in payload
        if target == "overseas" and payload["events"] and broken:
            raise ConnectionError("interrupted after domestic application")
        return apply(target, payload)

    def list_target(target, **params):
        monkeypatch.setenv("DATA_DIR", str(target_root[target]))
        return list_files(db_path=target_db[target], query=parse_file_list_query(params))

    for target, db_url in target_db.items():
        _serve(
            db_url,
            target_root[target],
            PAGE,
            page_raw,
            page,
            dates[target][1],
            "Only the introduction text",
        )
    _serve(
        target_db["china"],
        target_root["china"],
        PDF,
        body_raw,
        body,
        dates["china"][0],
        "Only the report body text",
        version=False,
    )

    def list_events(after, **params):
        return materials.material_projection_page(
            after, database_url=db, schema=schema, limit=params.get("limit", 100)
        )

    broken = True
    monkeypatch.setattr(runtime, "material_projection_page", list_events)
    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    config = {"targets": {target: {"host": f"example-{target}"} for target in target_db}}
    first_sync = runtime._sync_report_materials(config, db)
    assert first_sync["china"]["material_revision"] == 1
    assert "error" in first_sync["overseas"]
    before = list_target("china", view="materials")
    assert before["total"] == 2
    group = next(row["material_key"] for row in before["files"] if row["url"] == PAGE)

    materials.observe_report_page(
        hub_root,
        _source(PAGE, page),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **options,
        live=True,
    )
    broken = False
    second_sync = runtime._sync_report_materials(config, db)
    assert second_sync == {
        "china": {"material_revision": 2},
        "overseas": {"material_revision": 2},
    }
    assert runtime._sync_report_materials(config, db) == second_sync
    assert (
        apply("china", {"schema_version": 1, "target": "china", "events": list_events(0)})[
            "material_revision"
        ]
        == 2
    )
    local = list_target("china", view="materials", limit="1", order_by="first_seen")
    assert local["total"] == 1
    assert local["files"][0]["url"] == PDF
    assert local["files"][0]["material_key"] == group
    assert local["files"][0]["material_first_seen"] == dates["china"][0]
    assert not list_target("china", view="materials", limit="1", offset="1")["files"]
    filtered = list_target("china", view="materials", query="only the introduction")
    assert filtered["files"][0]["url"] == PAGE
    assert filtered["files"][0]["material_first_seen"] == dates["china"][0]
    assert list_target("china")["total"] == 2

    assert get_file_detail(db_path=target_db["china"], url=PAGE)["material_links"][0]["url"] == PDF
    assert get_file_detail(db_path=target_db["china"], url=PDF)["material_links"][0]["url"] == PAGE
    assert (
        get_file_markdown(db_path=target_db["china"], url=PAGE)["markdown"]["markdown_content"]
        == "Only the introduction text"
    )
    assert (
        get_file_markdown(db_path=target_db["china"], url=PDF)["markdown"]["markdown_content"]
        == "Only the report body text"
    )
    remote = list_target("overseas", view="materials")
    assert remote["files"][0]["url"] == PAGE
    assert remote["files"][0]["material_key"] == group
    assert (
        get_file_detail(db_path=target_db["overseas"], url=PAGE)["material_links"][0]["status"]
        == "unavailable"
    )
    with closing(
        Storage(target_db["overseas"], data_root=target_root["overseas"])
    ) as remote_storage:
        remote_storage._conn.execute(
            "UPDATE report_attachment_evidence SET payload = jsonb_set(payload, '{reason}', '\"operator_verified_source_and_pdf_cover\"'::jsonb) "
            "WHERE page_version_id = ? AND target_version_id = ?",
            (page["content_version_id"], body["content_version_id"]),
        )
        remote_storage._conn.commit()
    external_link = get_file_detail(db_path=target_db["overseas"], url=PAGE)["material_links"][0]
    assert external_link["url"] == PDF and external_link["external"] is True

    _serve(
        target_db["overseas"],
        target_root["overseas"],
        PDF,
        body_raw,
        body,
        dates["overseas"][0],
        "Only the report body text",
    )
    remote = list_target("overseas", view="materials")
    assert remote["total"] == 1
    assert remote["files"][0]["material_key"] == group
    assert remote["files"][0]["material_first_seen"] == dates["overseas"][0]

    revised_raw = _pdf(b"a materially different edition")
    revised = _ingest(db, hub_root, PDF, revised_raw, markdown="A revised report")
    materials.observe_report_page(
        hub_root,
        _source(PAGE, page),
        {PDF: {"status": "fetched", **_source(PDF, revised)}},
        **options,
        live=True,
    )
    _serve(
        target_db["overseas"],
        target_root["overseas"],
        PDF,
        revised_raw,
        revised,
        "2026-12-02T15:00:00Z",
        "A revised report",
    )
    assert runtime._sync_report_materials(config, db)["overseas"]["material_revision"] == 3
    remote = list_target("overseas", view="materials")
    assert remote["total"] == 2
    stored_intro = next(row for row in remote["files"] if row["url"] == PAGE)
    assert stored_intro["material_key"] == group
    assert stored_intro["material_first_seen"] == dates["overseas"][0]
    old_details = get_file_detail(db_path=target_db["overseas"], url=PAGE)
    assert old_details["material_links"][0]["url"] is None
    assert (
        get_file_markdown(db_path=target_db["overseas"], url=PDF)["markdown"]["markdown_content"]
        == "A revised report"
    )

    storage = Storage(target_db["china"], data_root=target_root["china"])
    try:
        storage.mark_file_deleted(PAGE, "2026-12-02T00:00:00Z")
        assert storage.get_file_with_catalog(PDF)["markdown_content"] == "Only the report body text"
    finally:
        storage.close()


def test_archive_backfill_role_redirects_identity_alias_and_rerun(tmp_path):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    hub_root = tmp_path / "hub"
    options = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=options["schema"])
    redirect = "https://www.soa.org/research/redirect.pdf"
    directory = "https://www.soa.org/research/index/"
    chinese = "https://www.soa.org/research/zh.pdf"
    catalog = "https://www.soa.org/research/retirement-proceedings.pdf"
    missing = "https://www.soa.org/research/unavailable.pdf"
    listing = [
        (PDF, TITLE),
        (PDF, "Related report"),
        (redirect, "Other PDF"),
        (chinese, "中文版"),
        (catalog, "Retirement collected papers"),
        (missing, "Supplement"),
    ]
    page = _ingest(db, hub_root, PAGE, _page(links=listing))
    body = _ingest(db, hub_root, PDF, _pdf(b"body"))
    translation = _ingest(db, hub_root, chinese, _pdf(b"translation"))
    proceedings = _ingest(db, hub_root, catalog, _pdf(b"collection"))
    wrong_content = _ingest(
        db, hub_root, directory, _page(url=directory, title="Directory", links=[])
    )
    proof = {
        "schema_version": 1,
        "pages": [
            {
                **_source(PAGE, page),
                "targets": [
                    {
                        "target_url": requested,
                        "resolved_url": resolved,
                        "sha256": receipt["raw_sha256"],
                        "provenance": "saved test capture receipt",
                    }
                    for requested, resolved, receipt in (
                        (PDF, PDF, body),
                        (redirect, directory, wrong_content),
                        (chinese, chinese, translation),
                        (catalog, catalog, proceedings),
                    )
                ],
            }
        ],
    }
    preview = materials.backfill_materials(hub_root, **options, evidence=proof)
    assert preview["pages_changed"] == 0
    assert {edge["role"] for edge in preview["matched"]} == {
        "primary",
        "related",
        "translation",
        "compilation_part",
    }
    assert preview["pending"][0]["actual_type"] == "html"
    assert preview["pending"][0]["resolved_url"] == directory
    assert preview["missing"][0]["target_url"] == missing
    assert not materials.material_projection_page(0, **options)
    assert (
        materials.backfill_materials(hub_root, **options, evidence=proof, apply=True)[
            "pages_changed"
        ]
        == 1
    )
    assert (
        materials.backfill_materials(hub_root, **options, evidence=proof, apply=True)[
            "pages_changed"
        ]
        == 0
    )
    [event] = materials.material_projection_page(0, **options)
    assert event["aliases"] == [
        {"alias_id": page["content_version_id"], "material_id": body["content_version_id"]}
    ]
    assert len(event["members"]) == 2
    assert [row["revision"] for row in materials.material_projection_page(0, **options)] == [1]
    revised_bytes = _page().replace(b"</main>", b"<p>Introduction updated.</p></main>")
    revised = _ingest(db, hub_root, PAGE, revised_bytes)
    source = _source(PAGE, revised)
    materials.observe_report_page(
        hub_root, source, {PDF: {"status": "retrieval_failed"}}, **options, live=True
    )
    earlier, temporary = body["content_version_id"], revised["content_version_id"]
    [waiting] = materials.material_projection_page(1, **options)
    assert waiting["members"][0]["material_id"] == temporary
    paired = {PDF: {"status": "fetched", **_source(PDF, body)}}
    previewed = materials.observe_report_page(hub_root, source, paired, **options)
    applied = materials.observe_report_page(hub_root, source, paired, **options, live=True)
    assert previewed["links"] == applied["links"]
    [resolved] = materials.material_projection_page(2, **options)
    assert resolved["aliases"] == [{"alias_id": temporary, "material_id": earlier}]
    assert resolved["members"][0]["material_id"] == earlier
    raw = hub_root / "cas" / "sha256" / body["raw_sha256"][:2] / body["raw_sha256"]
    raw.unlink()
    missing_body = materials.read_report_artifact(
        hub_root, body["content_version_id"], body["raw_sha256"], **options
    )
    assert missing_body["original_status"] == "unavailable"
    assert missing_body["markdown"] == "# Markdown evidence"


@pytest.mark.parametrize(
    "variant",
    [
        "contact_atomic",
        "contact_split",
        "contact_split_conflict",
        "substantive",
        "translation",
        "new_report",
        "competition",
        "historical",
    ],
)
def test_first_body_after_introduction_revision_preserves_only_proven_material(tmp_path, variant):
    from contextlib import closing

    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    options = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=options["schema"])
    root = tmp_path / "hub"
    old = _page(links=[(PDF, TITLE)]).replace(
        b"</main>", b"<p>The report describes current actuarial work.</p></main>"
    )
    change = {
        "contact_atomic": b"<p>Publisher contact details updated.</p>",
        "contact_split": b"<address><a href='mailto:reports@example.test'>New contact</a></address>",
        "contact_split_conflict": b"<p>Publisher contact details updated.</p>",
        "substantive": b"<p>The revised report introduces a different model.</p>",
    }.get(variant, b"")
    updated = old.replace(b"</main>", change + b"</main>")
    current_title, language = TITLE, ""
    alternate = PDF.replace("primer.pdf", "another.pdf")
    if variant == "new_report":
        current_title = "A Different Guide for Actuaries"
        updated = updated.replace(TITLE.encode(), current_title.encode())
    elif variant == "translation":
        language = "es"
        updated = updated.replace(b'lang="en"', b'lang="es"')
    elif variant == "competition":
        second_link = f'<p><a href="{alternate}">{TITLE}</a></p>'.encode()
        updated = updated.replace(b"</main>", second_link + b"</main>")

    content1 = _ingest(db, root, PAGE, old, markdown="Archived introduction")
    exact1 = _source(PAGE, content1)
    old_id = content1["content_version_id"]
    pdf_date = "2026-12-01T16:00:00Z"
    locations = {
        site: (tmp_path / site, postgres_url_for_path(tmp_path / site / "db"), first)
        for site, first in (
            ("china", "2026-05-15T16:00:00Z"),
            ("overseas", "2026-10-15T16:00:00Z"),
        )
    }

    def deliver(events, *, repeat=False):
        for site, (location, database, _) in locations.items():

            def sync():
                return apply_material_projection(
                    {"schema_version": 1, "target": site, "events": events},
                    storage_factory=lambda: Storage(database, data_root=location),
                )

            assert sync()["material_revision"] == events[-1]["revision"]
            if repeat:
                assert sync()["material_revision"] == events[-1]["revision"]

    def view(location, database, material=True):
        with closing(Storage(database, data_root=location)) as storage:
            return storage.query_files_with_catalog(material_view=material)

    for location, database, first in locations.values():
        _serve(database, location, PAGE, old, content1, first, "Archived introduction")

    history = variant == "historical"
    split = variant in {"contact_split", "contact_split_conflict"}
    late_old_body = variant == "contact_split_conflict"
    stable = variant == "contact_atomic" or split
    if not history:
        first = materials.observe_report_page(root, exact1, {}, **options, live=True)
        assert [(link["target_url"], link["status"]) for link in first["links"]] == [
            (PDF, "missing")
        ]
        deliver(materials.material_projection_page(0, **options))
        for location, database, date in locations.values():
            [row], total = view(location, database)
            assert (total, row["material_key"], row["material_first_seen"]) == (
                1,
                f"hub:{old_id}",
                date,
            )

    content2 = (
        content1 if history else _ingest(db, root, PAGE, updated, markdown="Current introduction")
    )
    exact2 = _source(PAGE, content2)
    current_id = content2["content_version_id"]
    latest_events = materials.material_projection_page(0, **options)
    cursor = latest_events[-1]["revision"] if latest_events else 0
    if not history:
        assert current_id != old_id
        for location, database, date in locations.values():
            _serve(database, location, PAGE, updated, content2, date, "Current introduction")
    if split:
        paused = materials.observe_report_page(
            root, exact2, {}, **options, live=True, capture_finished=False
        )
        assert {link["status"] for link in paused["links"]} == {"missing"}
        deliver(materials.material_projection_page(cursor, **options))
        cursor += 1
        for location, database, date in locations.values():
            [row], total = view(location, database)
            assert (total, row["material_key"], row["material_first_seen"]) == (
                1,
                f"hub:{old_id}",
                date,
            )

    if late_old_body:
        older_body = _ingest(db, root, PDF, _pdf(b"Previously unobserved historical PDF"))
        older = materials.observe_report_page(
            root,
            exact1,
            {PDF: {"status": "fetched", **_source(PDF, older_body)}},
            **options,
            apply=True,
        )
        assert older["links"][0]["status"] == "confirmed"
        late_original = materials.material_projection_page(cursor, **options)
        deliver(late_original)
        cursor = late_original[-1]["revision"]

    body_raw = _pdf(b"First audited body", title=current_title, language=language)
    body = _ingest(db, root, PDF, body_raw, markdown="Exact PDF Markdown")
    body_id = body["content_version_id"]
    for location, database, _ in locations.values():
        _serve(database, location, PDF, body_raw, body, pdf_date, "Exact PDF Markdown")
    fetches = {PDF: {"status": "fetched", **_source(PDF, body)}}
    if variant == "competition":
        competitor = _ingest(db, root, alternate, _pdf(b"Distinct competing bytes"))
        fetches[alternate] = {"status": "fetched", **_source(alternate, competitor)}
    if history:
        for location, database, _ in locations.values():
            rows, total = view(location, database)
            assert total == 2
            assert {row["material_key"] for row in rows} == {f"hub:{old_id}", f"hub:{body_id}"}

    preview = materials.observe_report_page(root, exact2, fetches, **options)
    applied = materials.observe_report_page(root, exact2, fetches, **options, apply=True)
    assert preview["links"] == applied["links"]
    assert not materials.observe_report_page(root, exact2, fetches, **options, apply=True)[
        "changed"
    ]
    events = materials.material_projection_page(cursor, **options)
    deliver(events, repeat=True)
    projected = {
        (entry["version_id"], entry["material_id"])
        for event in events
        for entry in event["members"]
    }
    if variant == "competition" or late_old_body:
        assert not projected
        assert {link["reason"] for link in applied["links"]} == {"conflicting_primary_version"}
    else:
        expected_id = old_id if stable else body_id
        assert (body_id, expected_id) in projected
        assert (current_id, expected_id) in projected or split
        assert [
            (link["page_version_id"], link["target_version_id"], link["status"])
            for link in applied["links"]
        ] == [(current_id, body_id, "confirmed")]
        for location, database, date in locations.values():
            [entry], total = view(location, database)
            assert (total, entry["url"], entry["material_key"]) == (1, PDF, f"hub:{expected_id}")
            if stable or history:
                assert entry["material_first_seen"] == date
            assert sum((row["material_first_seen"] or "") >= pdf_date for row in [entry]) == (
                0 if stable or history else 1
            )
            _, files_count = view(location, database, material=False)
            assert files_count == 2

    archived = materials.read_report_artifact(root, old_id, content1["raw_sha256"], **options)
    assert archived["raw_bytes"] == old and archived["markdown"] == "Archived introduction"
    if not history:
        expected_links = {(None, "missing")}
        if late_old_body:
            expected_links.add((older_body["content_version_id"], "confirmed"))
        assert {
            (edge["target_version_id"], edge["status"]) for edge in archived["links"]
        } == expected_links


def test_material_revisions_wait_for_prior_commits(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread

    from psycopg2.extras import DictCursor

    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    definition = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=_schema(db))
    root = tmp_path / "hub"
    page1 = _ingest(db, root, PAGE, _page())
    page2_url = PAGE + "another/"
    page2 = _ingest(db, root, page2_url, _page(url=page2_url))
    first_written, continue_first, second_lock, second_done = Event(), Event(), Event(), Event()

    class BlockingCursor(DictCursor):
        def execute(self, statement, parameters=None):
            is_worker = current_thread().name.startswith("publication")
            if "pg_advisory_xact_lock" in str(statement) and is_worker and first_written.is_set():
                second_lock.set()
            result = super().execute(statement, parameters)
            if "INSERT INTO report_material_events" in str(statement) and is_worker:
                if not first_written.is_set():
                    first_written.set()
                    assert continue_first.wait(8)
                else:
                    second_done.set()
            return result

    monkeypatch.setattr(materials, "DictCursor", BlockingCursor)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="publication") as executor:
        first = executor.submit(
            materials.observe_report_page, root, _source(PAGE, page1), {}, **definition, live=True
        )
        assert first_written.wait(5)
        second = executor.submit(
            materials.observe_report_page,
            root,
            _source(page2_url, page2),
            {},
            **definition,
            live=True,
        )
        try:
            assert second_lock.wait(5)
            assert not second_done.wait(0.25)
            assert materials.material_projection_page(0, **definition) == []
        finally:
            continue_first.set()
        assert first.result(timeout=5)["changed"]
        assert second.result(timeout=5)["changed"]
    rows = materials.material_projection_page(0, **definition)
    assert [(event["revision"], event["members"][0]["url"]) for event in rows] == [
        (1, PAGE),
        (2, page2_url),
    ]


def test_version_evidence_keeps_original_urls_and_distinct_versions_in_citations(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    import numpy as np

    from ai_actuarial import report_material_site
    from ai_actuarial.api.services.chat import _serialize_agentic_evidence, _serialize_citations
    from ai_actuarial.chatbot.retrieval import RAGRetriever
    from ai_actuarial.rag.config import RAGConfig
    from ai_actuarial.rag.vector_store import VectorStore
    from ai_actuarial.report_material_site import chunk_source_version
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    md = "# Only the report body"
    checksum = hashlib.sha256(md.encode()).hexdigest()
    root = tmp_path / "site"
    db = postgres_url_for_path(root / "db")
    raw = _pdf(b"indexed V1")
    sha = hashlib.sha256(raw).hexdigest()
    _serve(
        db, root, PDF, raw, {"raw_sha256": sha, "content_version_id": 1}, "2026-10-01T12:00:00Z", md
    )
    storage = Storage(db, data_root=root)
    try:
        source = storage.get_file_with_catalog(PDF)
        first = chunk_source_version(storage, source, checksum)
        assert first == {"content_version_id": 1, "raw_sha256": sha, "markdown_sha256": checksum}
        assert (
            chunk_source_version(storage, {**source, "markdown_content": "edited"}, checksum)
            is None
        )
    finally:
        storage.close()
    second = {**first, "content_version_id": 2, "raw_sha256": "b" * 64}
    rows = [
        {"file_url": PDF, "chunk_id": "body-v1", "original_version": first, "content": md},
        {"file_url": PDF, "chunk_id": "body-v2", "original_version": second, "content": md},
        {"file_url": PAGE, "chunk_id": "intro-v1", "content": "# Only the page"},
    ]
    for citations, blocks in (
        _serialize_citations([{"metadata": row, "content": row["content"]} for row in rows]),
        _serialize_agentic_evidence(rows, kb_id="test"),
    ):
        assert len(citations) == len(blocks) == 3
        assert [citation["file_url"] for citation in citations] == [PDF, PDF, PAGE]
        assert [citation["chunk_id"] for citation in citations] == [
            "body-v1",
            "body-v2",
            "intro-v1",
        ]
        assert [citation.get("original_version") for citation in citations] == [first, second, None]

    path = str(tmp_path / "standard.faiss")
    config = RAGConfig()
    vectors = np.eye(len(rows), dtype="float32")
    store = VectorStore(len(rows), config=config, index_path=path)
    store.add_vectors(vectors, rows)
    store.save_index()
    saved = VectorStore(len(rows), config=config, index_path=path)
    retriever = object.__new__(RAGRetriever)
    retriever.storage = SimpleNamespace(database=db)
    retriever.kb_manager = SimpleNamespace(get_kb=lambda _: SimpleNamespace(name="Standard"))
    retriever._get_vector_store = lambda _: saved
    retriever._index_source_cache = {"standard": {"index_version_id": "saved-index"}}
    expected_proofs = {(PDF, "body-v1", md): first, (PDF, "body-v2", md): second}

    def check_published(database, chunks, *, published_versions, data_root):
        assert data_root is None
        [chunk] = chunks
        assert database == db and published_versions == {chunk: expected_proofs[chunk]}
        return {chunk: expected_proofs[chunk]}

    monkeypatch.setattr(report_material_site, "read_chunk_versions", check_published)
    for vector, source in zip(vectors, rows, strict=True):
        [hit] = retriever._retrieve_from_kb("standard", vector, 1, 0.9)
        [citation], [block] = _serialize_citations([hit])
        for item in (hit["metadata"], citation, block):
            assert item["file_url"] == source["file_url"]
            if "original_version" in source:
                assert item["original_version"] == source["original_version"]
            else:
                assert "original_version" not in item
        assert citation["quote"] == block["quote"] == source["content"]


def test_details_keep_both_roles_for_the_same_label_and_target(tmp_path):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    extra = f'<h2>Related reports</h2><p><a href="{PDF}">{TITLE}</a></p>'.encode()
    raw = _page(links=[(PDF, TITLE)]).replace(b"</main>", extra + b"</main>")
    pdf = _pdf(b"one body with another role")
    intro = _ingest(db, root, PAGE, raw)
    materials.observe_report_page(root, _source(PAGE, intro), {}, **opts, live=True)
    body = _ingest(db, root, PDF, pdf)
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    events = materials.material_projection_page(0, **opts)
    assert len(events) == 2
    event = events[-1]
    assert {item["role"] for item in event["links"]} == {"primary", "related"}
    assert len({item["path"] for item in event["links"]}) == 2
    _serve(site_db, site, PAGE, raw, intro, "2026-12-01T12:00:00Z", "Introduction")
    _serve(site_db, site, PDF, pdf, body, "2026-05-15T12:00:00Z", "Body")
    apply_material_projection(
        {"schema_version": 1, "target": "china", "events": events},
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    for url, peer, role in ((PAGE, PDF, "primary"), (PDF, PAGE, "introduction")):
        links = get_file_detail(db_path=site_db, url=url)["material_links"]
        assert {(item["role"], item["url"], item["status"]) for item in links} == {
            (role, peer, "confirmed"),
            ("related", peer, "confirmed"),
        }


@pytest.mark.parametrize(
    "translation_proof",
    ["cover", "separately_reviewed", "unrelated_cover", "unrelated_cover_paired"],
)
def test_three_way_navigation_uses_current_intro_and_independent_translation(
    tmp_path, translation_proof
):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    chinese = PDF.replace(".pdf", "-zh.pdf")
    links = [(PDF, TITLE), (chinese, "Chinese translation")]
    old_raw = _page(links=links)
    raw = old_raw.replace(b"<main>", b'<main class="replacement">')
    translated_title = {
        "cover": TITLE,
        "separately_reviewed": "Localized report title",
        "unrelated_cover": "Unrelated pension tax law statistics",
        "unrelated_cover_paired": "Unrelated pension tax law statistics",
    }[translation_proof]
    primary = _cover(TITLE, TITLE)
    translated = _cover(translated_title, translated_title, language="zh")
    intro = _ingest(db, root, PAGE, old_raw)
    body = _ingest(db, root, PDF, primary)
    translation = _ingest(db, root, chinese, translated)
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {
            PDF: {"status": "fetched", **_source(PDF, body)},
            chinese: {"status": "fetched", **_source(chinese, translation)},
        },
        **opts,
        live=True,
    )
    if translation_proof == "separately_reviewed":
        evidence = {
            "schema_version": 1,
            "pages": [
                {
                    **_source(PAGE, intro),
                    "targets": [
                        {
                            "target_url": url,
                            "resolved_url": url,
                            "sha256": receipt["raw_sha256"],
                            "provenance": "publisher page, paired response and localized cover reviewed",
                        }
                        for url, receipt in [(PDF, body), (chinese, translation)]
                    ],
                }
            ],
        }
        args = {**opts, "version_ids": [intro["content_version_id"]], "evidence": evidence}
        preview = materials.backfill_materials(root, **args)
        assert (
            materials.backfill_materials(root, **args, apply=True, expected_preview=preview)[
                "pages_changed"
            ]
            == 1
        )
        assert (
            materials.backfill_materials(root, **args, apply=True, expected_preview=preview)[
                "pages_changed"
            ]
            == 0
        )
    current = _ingest(db, root, PAGE, raw)
    fresh = (
        {
            PDF: {"status": "fetched", **_source(PDF, body)},
            chinese: {"status": "fetched", **_source(chinese, translation)},
        }
        if translation_proof == "unrelated_cover_paired"
        else {}
    )
    revalidation = materials.observe_report_page(
        root, _source(PAGE, current), fresh, **opts, live=True
    )
    translation_reused = translation_proof in {"cover", "separately_reviewed"}
    [current_translation] = [row for row in revalidation["links"] if row["target_url"] == chinese]
    assert (current_translation["status"] == "confirmed") is translation_reused
    old = materials.read_report_artifact(
        root, intro["content_version_id"], intro["raw_sha256"], **opts
    )
    assert any(
        link["status"] == "confirmed" and link["role"] == "translation" for link in old["links"]
    )
    timestamp = "2026-12-01T12:00:00Z"
    _serve(site_db, site, PAGE, raw, current, timestamp, "Current introduction")
    _serve(site_db, site, PDF, primary, body, timestamp, "Original English body")
    _serve(site_db, site, chinese, translated, translation, timestamp, "Independent translation")
    pairs = [
        {
            "page_version_id": current["content_version_id"],
            "page_url": PAGE,
            "page_sha256": current["raw_sha256"],
            "target_version_id": body["content_version_id"],
            "target_url": PDF,
            "target_sha256": body["raw_sha256"],
            "role": "primary",
        },
        {
            "page_version_id": current["content_version_id"],
            "page_url": PAGE,
            "page_sha256": current["raw_sha256"],
            "target_version_id": translation["content_version_id"],
            "target_url": chinese,
            "target_sha256": translation["raw_sha256"],
            "role": "translation",
        },
    ]
    result = apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": materials.material_projection_page(0, **opts),
            "quality_pairs": pairs,
        },
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    readback, translated_readback = result["quality_readback"]
    assert readback["forward"] == readback["reverse"] == "confirmed"
    assert (
        translated_readback["forward"]
        == translated_readback["reverse"]
        == ("confirmed" if translation_reused else "missing")
    )

    def visible(url):
        return {
            (link["role"], link["url"], link["language"])
            for link in get_file_detail(db_path=site_db, url=url).get("material_links", [])
            if link["status"] == "confirmed"
        }

    linked_translation = {("translation", chinese, "zh")} if translation_reused else set()
    assert visible(PAGE) == {("primary", PDF, "en")} | linked_translation
    assert visible(PDF) == {("introduction", PAGE, "en")} | linked_translation
    assert visible(chinese) == (
        {("introduction", PAGE, "en"), ("primary", PDF, "en")} if translation_reused else set()
    )
    grouped = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))
    assert {row["url"] for row in grouped["files"]} == {PDF, chinese}

    replacement_raw = b"<html>Replaced original</html>"
    replacement = _ingest(db, root, PAGE, replacement_raw)
    _serve(site_db, site, PAGE, replacement_raw, replacement, timestamp, "New page")
    assert visible(PDF) == visible(chinese) == set()
    result = apply_material_projection(
        {"schema_version": 1, "target": "china", "events": [], "quality_pairs": pairs},
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    readback = result["quality_readback"][0]
    assert readback["target"] == "confirmed" and readback["reverse"] == "unavailable"


@pytest.mark.parametrize("changed_cta", ["Read the Chinese translation", "Translated report"])
def test_collector_keeps_a_renamed_and_repointed_translation_pending_on_both_sites(
    tmp_path, monkeypatch, changed_cta
):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover

    db = _database(tmp_path, "replacement-translation")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root = tmp_path / "hub"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", None)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(*args, **(kwargs | opts)),
    )
    chinese = PDF.replace(".pdf", "-zh.pdf")
    replacement_url = PDF.replace(".pdf", "-replacement.pdf")
    french_url = PDF.replace(".pdf", "-fr.pdf")
    primary = _cover(TITLE, TITLE)
    unrelated = _cover("Unrelated paper", "Unrelated paper", language="zh")
    french = _cover("Translated primer", "Translated primer", language="fr")
    original = _ingest(
        db, root, PAGE, _page(links=[(PDF, TITLE), (chinese, "Chinese translation")])
    )
    body = _ingest(db, root, PDF, primary)
    translation = _ingest(
        db, root, chinese, _cover("Chinese primer", "Chinese primer", language="zh")
    )
    state = {"report_capture_rounds": {}}

    def capture(round_id, page, targets):
        state["report_capture_rounds"][round_id] = {
            "site": "soa",
            "finished": True,
            "pages": {"page": {**_source(PAGE, page), "capture_order": 1}},
            "fetches": {
                url: {"status": "fetched", **_source(url, row), "capture_order": 2}
                for url, row in targets
            },
        }
        runtime._persist_report_observations(state, {"data_root": root}, db, "soa")

    capture("old", original, [(PDF, body), (chinese, translation)])
    raw = _page(
        links=[(PDF, TITLE), (replacement_url, changed_cta), (french_url, "French translation")]
    )
    intro = _ingest(db, root, PAGE, raw)
    replacement = _ingest(db, root, replacement_url, unrelated)
    france = _ingest(db, root, french_url, french)
    capture("new", intro, [(PDF, body), (replacement_url, replacement), (french_url, france)])
    events = materials.material_projection_page(0, **opts)
    [pending] = [row for row in events[-1]["links"] if row["target_url"] == replacement_url]
    assert pending["status"] == "pending"
    assert pending["reason"] == "source_recheck_required"
    assert pending["observed_sha256"] == replacement["raw_sha256"]
    [retry] = state["report_capture_rounds"]["new"]["waiting"].values()
    assert retry["targets"] == [replacement_url]

    for target in ("china", "overseas"):
        site = tmp_path / target
        database = postgres_url_for_path(site / "db")
        for url, original_bytes, receipt in [
            (PAGE, raw, intro),
            (PDF, primary, body),
            (replacement_url, unrelated, replacement),
            (french_url, french, france),
        ]:
            _serve(database, site, url, original_bytes, receipt, "2026-12-01T00:00:00Z", "# Text")
        apply_material_projection(
            {"schema_version": 1, "target": target, "events": events},
            storage_factory=lambda: Storage(database, data_root=site),
        )

        def visible(url):
            detail = get_file_detail(db_path=database, url=url)
            return {
                (link["role"], link["url"], link["language"])
                for link in detail.get("material_links", [])
                if link["url"]
            }

        assert visible(PAGE) == {("primary", PDF, "en"), ("translation", french_url, "fr")}
        assert visible(PDF) == {("introduction", PAGE, "en"), ("translation", french_url, "fr")}
        assert not visible(replacement_url)
        assert visible(french_url) == {("introduction", PAGE, "en"), ("primary", PDF, "en")}


def test_reader_keeps_foreign_references_and_same_language_duplicates_out_of_translations(tmp_path):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover

    db = _database(tmp_path, "foreign-auxiliary-links")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    french_url = PDF.replace(".pdf", "-fr.pdf")
    auxiliary = (
        f'<p><a href="{french_url}" hreflang="fr">Related report</a></p>'
        f'<p><a href="{french_url}" hreflang="fr">Appendix</a></p>'
    ).encode()
    page = _page(links=[(PDF, TITLE), (PDF, "Translation")]).replace(
        b"</main>", auxiliary + b"</main>"
    )
    english = _cover(TITLE, TITLE)
    french = _cover("Distinct report", "Distinct report", language="fr")
    intro = _ingest(db, root, PAGE, page)
    main = _ingest(db, root, PDF, english)
    appendix = _ingest(db, root, french_url, french)
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {
            PDF: {"status": "fetched", **_source(PDF, main)},
            french_url: {"status": "fetched", **_source(french_url, appendix)},
        },
        **opts,
        live=True,
    )
    for url, raw, receipt in [
        (PAGE, page, intro),
        (PDF, english, main),
        (french_url, french, appendix),
    ]:
        _serve(site_db, site, url, raw, receipt, "2026-12-01T00:00:00Z", "# Text")
    events = materials.material_projection_page(0, **opts)
    apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": events,
        },
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    expected = {
        ("primary", PDF, "en"),
        ("related", french_url, "fr"),
        ("attachment", french_url, "fr"),
    }
    links = get_file_detail(db_path=site_db, url=PAGE)["material_links"]
    assert {(row["role"], row["url"], row["language"]) for row in links if row["url"]} == expected

    [verified] = [row for row in events[0]["links"] if row["role"] == "primary"]
    legacy = {**verified, "evidence_key": "f" * 64, "role": "translation", "language": "fr"}
    result = apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": [{"revision": 2, "members": [], "aliases": [], "links": [legacy]}],
            "quality_pairs": [
                {
                    **{
                        key: verified[key]
                        for key in (
                            "page_version_id",
                            "page_url",
                            "page_sha256",
                            "target_version_id",
                            "target_sha256",
                        )
                    },
                    "target_url": PDF,
                    "role": "translation",
                }
            ],
        },
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    [readback] = result["quality_readback"]
    assert readback["roles"] == ["primary", "translation"]
    assert readback["forward"] == readback["reverse"] == "missing"
    links = get_file_detail(db_path=site_db, url=PAGE)["material_links"]
    assert {(row["role"], row["url"], row["language"]) for row in links if row["url"]} == expected


def test_legacy_same_language_translation_stays_open_until_both_native_readers_verify_it(
    tmp_path, monkeypatch
):
    from contextlib import closing

    from psycopg2.extras import Json

    from ai_actuarial import collection_quality
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_publication_dates import _cover

    db = _database(tmp_path, "legacy-same-language")
    opts = {"database_url": db, "schema": _schema(db)}
    root = tmp_path / "hub"
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    monkeypatch.setattr(
        collection_quality,
        "material_relationship_inventory",
        lambda **kwargs: materials.material_relationship_inventory(**(kwargs | opts)),
    )
    translated_url = PDF.replace(".pdf", "-zh.pdf")
    html = _page(links=[(translated_url, "Translation")])
    raw = _cover("Chinese edition", "Chinese edition", language="")
    page = _ingest(db, root, PAGE, html)
    translation = _ingest(db, root, translated_url, raw)
    [edge] = materials.observe_report_page(
        root,
        _source(PAGE, page),
        {translated_url: {"status": "fetched", **_source(translated_url, translation)}},
        **opts,
    )["links"]
    # The old generic CTA inherited the page language and wrote a confirmed translation.
    legacy = {
        **edge,
        "evidence_key": "a" * 64,
        "role": "translation",
        "status": "confirmed",
        "reason": "verified_source_and_target",
    }
    assert legacy["language"] == legacy["page_language"] == "en"
    with closing(hub._connect(db)) as connection, connection:
        with connection.cursor() as cursor:
            hub._require_current_schema(cursor, opts["schema"])
            cursor.execute(
                "INSERT INTO report_attachment_evidence "
                "(evidence_key, page_version_id, target_version_id, anchor_position, payload) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    legacy["evidence_key"],
                    legacy["page_version_id"],
                    legacy["target_version_id"],
                    legacy["position"],
                    Json(legacy),
                ),
            )
    state = {}
    candidates, truncated = collection_quality.relationship_quality_candidates(
        state, "soa", [page["content_version_id"]], db
    )
    assert len(candidates) == 1 and not truncated
    pairs = [candidates[0]["pair"]]
    sites = {site: tmp_path / site for site in ("china", "overseas")}
    databases = {site: postgres_url_for_path(directory / "db") for site, directory in sites.items()}
    for site, database in databases.items():
        _serve(database, sites[site], PAGE, html, page, "2026-12-01T00:00:00Z", "Intro")
        _serve(
            database, sites[site], translated_url, raw, translation, "2026-12-01T00:00:00Z", "译文"
        )

    def project(site, events):
        return apply_material_projection(
            {"schema_version": 1, "target": site, "events": events, "quality_pairs": pairs},
            storage_factory=lambda: Storage(databases[site], data_root=sites[site]),
        )

    def visible(site, url):
        monkeypatch.setenv("DATA_DIR", str(sites[site]))
        return {
            link["url"]
            for link in get_file_detail(db_path=databases[site], url=url).get("material_links", [])
            if link["url"]
        }

    old = [{"revision": 1, "members": [], "aliases": [], "links": [legacy]}]
    initial = {site: project(site, old) for site in sites}
    for site in sites:
        assert not visible(site, PAGE)
        assert not visible(site, translated_url)
        [readback] = initial[site]["quality_readback"]
        assert readback["source"] == readback["target"] == "confirmed"
        assert readback["forward"] == readback["reverse"] == "missing"
        assert readback["role_issue"] == "wrong_translation_role"
    first = collection_quality.finish_relationship_quality(
        state, "soa", "2026-12-30", candidates, initial
    )
    assert {(row["reason"], row["status"]) for row in first["cases"]} == {
        ("wrong_translation_role", "open"),
        ("broken_reverse", "open"),
    }

    # A reviewed language correction for the exact original leaves the earlier receipt intact.
    reviewed = {
        **legacy,
        "evidence_key": "b" * 64,
        "language": "zh",
        "reason": "operator_verified_source_and_pdf_cover",
    }
    update = [{"revision": 2, "members": [], "aliases": [], "links": [reviewed]}]
    after_china = {"china": project("china", update), "overseas": project("overseas", [])}
    halfway = collection_quality.finish_relationship_quality(
        state, "soa", "2026-12-31", candidates, after_china
    )
    assert {row["reason"] for row in halfway["cases"] if row["status"] == "open"} == {
        "wrong_translation_role",
        "broken_reverse",
        "two_site_drift",
    }
    after_both = {"china": project("china", []), "overseas": project("overseas", update)}
    finished = collection_quality.finish_relationship_quality(
        state, "soa", "2027-01-01", candidates, after_both
    )
    assert {row["status"] for row in finished["cases"]} == {"recovered"}
    for site in sites:
        assert visible(site, PAGE) == {translated_url}
        assert visible(site, translated_url) == {PAGE}
        [readback] = after_both[site]["quality_readback"]
        assert readback["forward"] == readback["reverse"] == "confirmed"
        assert "role_issue" not in readback


def test_split_and_nested_body_regions_preserve_only_content_anchors(tmp_path):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    link = f'<a href="{PDF}">{TITLE}</a>'
    region = (
        f"<nav><article>{link}</article></nav>"
        f"<article><h1>{TITLE}</h1><article>{link}</article>"
        f"<aside>{link}</aside><h2>Related reports</h2></article>"
        f"<article>{link}<div role='navigation'>{link}</div></article>"
    )
    raw = _page(links=[]).replace(f"<main><h1>{TITLE}</h1></main>".encode(), region.encode())
    intro = _ingest(db, tmp_path, PAGE, raw)
    body = _ingest(db, tmp_path, PDF, _pdf(b"separate archive anchors"))
    result = materials.observe_report_page(
        tmp_path,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    [event] = materials.material_projection_page(0, **opts)
    assert event["links"] and {item["role"] for item in result["links"]} == {"primary"}
    assert [item["path"] for item in event["links"]] == [
        "/html/body/article[1]/article/a",
        "/html/body/article[2]/a",
    ]
    preferred = _page(links=[]).replace(
        f"<main><h1>{TITLE}</h1></main>".encode(),
        f"<article>{link}</article><main><h1>{TITLE}</h1><article>{link}</article></main>".encode(),
    )
    _, _, _, links = materials.parse_report_links(preferred, PAGE)
    assert [item["path"] for item in links] == ["/html/body/main/article/a"]


def test_historical_academy_canonical_alias_keeps_exact_target_proof(tmp_path):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    url = "https://actuary.org/research/report/"
    canonical = "https://www.actuary.org/research/report/"
    target = "https://actuary.org/download/report.pdf"
    requested = "https://www.actuary.org/download/report.pdf"
    unrelated = "https://actuary.org/research/an-independent-report/"
    intro = _ingest(db, tmp_path, url, _page(url=canonical, links=[(requested, TITLE)]))
    body = _ingest(db, tmp_path, target, _pdf(b"academy exact version"))
    other = _ingest(db, tmp_path, unrelated, _page(url=canonical, links=[(requested, TITLE)]))

    def evidence(resolved):
        proof = {
            "target_url": requested,
            "resolved_url": resolved,
            "sha256": body["raw_sha256"],
            "provenance": "test paired receipt",
        }
        return {
            "schema_version": 1,
            "pages": [
                {**_source(url, intro), "targets": [proof]},
                {**_source(unrelated, other), "targets": [proof]},
            ],
        }

    live = materials.observe_report_page(
        tmp_path,
        _source(url, intro),
        {target: {"status": "fetched", **_source(target, body)}},
        **opts,
        normalize_url=runtime._canonical_url,
    )
    assert live["links"][0]["role"] == "primary"
    wrong_target = materials.backfill_materials(tmp_path, **opts, evidence=evidence(requested))
    assert not wrong_target["matched"]
    assert {entry["reason"] for entry in wrong_target["pending"]} == {"awaiting_hub_version"}
    preview = materials.backfill_materials(tmp_path, **opts, evidence=evidence(target))
    applied = materials.backfill_materials(tmp_path, **opts, evidence=evidence(target), apply=True)
    repeated = materials.backfill_materials(tmp_path, **opts, evidence=evidence(target), apply=True)
    [matched] = preview["matched"]
    assert (
        matched["role"] == "primary" and matched["target_version_id"] == body["content_version_id"]
    )
    assert (matched["target_url"], matched["resolved_url"]) == (requested, target)
    assert preview["matched"] == applied["matched"] == repeated["matched"]
    assert repeated["pages_changed"] == 0
    assert [(item["page_url"], item["reason"]) for item in applied["pending"]] == [
        (unrelated, "role_unproven"),
    ]
    assert not materials.parse_report_links(_page(url=PAGE), PAGE.replace("www.", ""))[2]


@pytest.mark.parametrize("element", ["a", "typed_a", "download_a", "object", "iframe", "embed"])
@pytest.mark.parametrize("relative_to_base", [False, True])
def test_normal_capture_resumes_and_records_every_anchor_without_resending_documents(
    tmp_path, monkeypatch, relative_to_base, element
):
    import json

    from docx import Document

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    options = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=options["schema"])
    root = tmp_path / "cas"
    extension = "" if element in {"object", "embed"} else ".pdf"
    target = (
        f"https://www.soa.org/research/downloads/primer{extension}" if relative_to_base else PDF
    )
    href = f"primer{extension}" if relative_to_base else target
    if element in {"typed_a", "download_a"}:
        target = "https://www.soa.org/research/asset?id=7"
        href = "../asset?id=7" if relative_to_base else target
    page_raw = _page(links=[(href, TITLE)] * 2).replace(
        b"</main>", ("<p>" + "Actuarial report evidence. " * 10 + "</p></main>").encode()
    )
    if relative_to_base:
        page_raw = page_raw.replace(
            b"<head>",
            b'<head><base href="/research/downloads/"><base href="/research/ignored/">',
        )
    if element in {"typed_a", "download_a"}:
        untyped = f'<a href="{href}">'.encode()
        if element == "typed_a":
            before, old, after = page_raw.rpartition(untyped)
            assert old
            page_raw = before + b'<a type="Application/PDF; charset=binary"' + old[2:] + after
        else:
            page_raw = page_raw.replace(untyped, b'<a download="Primer.PDF"' + untyped[2:])
            page_raw = page_raw.replace(
                b"</main>",
                b'<a download="readme.txt" href="/media/file?id=8">Data file</a></main>',
            )
        page_raw = page_raw.replace(
            b"</main>",
            b'<a type="application/pdf" href="https://outside.example/research/asset?id=7">Foreign</a>'
            b'<a type="application/pdf" href="/private-files/report?id=7">Private</a></main>',
        )
    if element in {"object", "iframe", "embed"}:
        attribute = "data" if element == "object" else "src"
        typed = ' type="application/pdf"' if element != "iframe" else ""
        opening = f'<{element} {attribute}="{href}" title="{TITLE}"{typed}>'
        embedded = opening if element == "embed" else opening + f"</{element}>"
        page_raw = page_raw.replace(f'<a href="{href}">{TITLE}</a>'.encode(), embedded.encode())
        page_raw = page_raw.replace(
            b"</main>",
            b'<iframe src="/research/explainer-video.html"></iframe>'
            b'<iframe src="https://outside.example/report.pdf" title="External PDF"></iframe>'
            b'<object type="application/pdf" data="/private-files/not-public.pdf"></object>'
            b'<nav><iframe src="/research/navigation.pdf"></iframe></nav></main>',
        )
    pdf_raw = _pdf(b"actual collected target")
    retry_wrong_bytes = relative_to_base and element in {"object", "typed_a", "download_a"}
    wrong_type = "docx" if element == "object" else "html"
    word = io.BytesIO()
    Document().save(word)
    state = {"articles": {}, "sites": {"soa": {}}}
    state_path = tmp_path / "collection-state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)
    seen = []

    class Source:
        def begin_site(self, limit):
            self.site_budget = limit
            self.site_attempts = 0

        def _request(self, url, **kwargs):
            self.site_attempts += 1
            seen.append(url)
            return page_raw, {"content-type": "text/html"}, url

        def _download_file(self, url, path, **kwargs):
            self.site_attempts += 1
            seen.append(url)
            path.mkdir(parents=True, exist_ok=True)
            file = path / "report.pdf"
            raw, mime = pdf_raw, "application/pdf"
            if retry_wrong_bytes and seen.count(url) == 1:
                if wrong_type == "html":
                    raw, mime = b"<html><body>File unavailable</body></html>", "text/html"
                else:
                    raw = word.getvalue()
                    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            file.write_bytes(raw)
            return file, {"content-type": mime}, url, hashlib.sha256(raw).hexdigest(), len(raw)

    collector = Source()
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",), page_hints=("research",))
    queue = [{"kind": "page", "url": PAGE, "depth": 1, "title": TITLE, "referrer": PAGE}]
    if element == "typed_a" and relative_to_base:
        queue.append(
            {"kind": "page", "url": target, "depth": 1, "title": "Earlier generic discovery"}
        )
    config = {"data_root": root}
    first = runtime._capture(
        site, state, collector, root, state["sites"]["soa"], initial_frontier=queue, request_limit=1
    )
    assert first["budget_exhausted"]
    page = _ingest(db, root, PAGE, page_raw)
    if element == "download_a":
        preview = materials.backfill_materials(root, **options)
        assert not preview["matched"]
        assert [
            (
                edge["position"],
                edge["target_url"],
                edge["download_filename"],
                edge["target_version_id"],
            )
            for edge in preview["missing"]
            if edge["target_url"] == target
        ] == [(index, target, "Primer.PDF", None) for index in (1, 2)]
        assert all(
            edge["target_url"] != "https://www.soa.org/media/file?id=8"
            for edge in preview["missing"] + preview["pending"]
        )
        applied = materials.backfill_materials(root, **options, apply=True)
        assert applied["missing"] == preview["missing"] and applied["pages_changed"] == 1
        assert materials.backfill_materials(root, **options, apply=True)["pages_changed"] == 0
        archived = materials.read_report_artifact(
            root, page["content_version_id"], page["raw_sha256"], **options
        )
        assert archived["links"] == preview["missing"]

    def observe(*args, **kwargs):
        return materials.observe_report_page(*args, **{**kwargs, **options})

    monkeypatch.setattr(runtime, "observe_report_page", observe)
    runtime._persist_report_observations(state, config, db, "soa")
    assert [
        member["material_id"]
        for event in materials.material_projection_page(0, **options)
        for member in event["members"]
    ] == [page["content_version_id"]]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    resumed = runtime._capture(
        site, state, collector, root, state["sites"]["soa"], initial_frontier=queue, request_limit=1
    )
    if retry_wrong_bytes:
        assert resumed["request_count"] == 1 and not resumed["downloads"]
        runtime._persist_report_observations(state, config, db, "soa")
        rows = materials.read_report_artifact(
            root, page["content_version_id"], page["raw_sha256"], **options
        )["links"]
        reason = "returned_html" if wrong_type == "html" else "declared_pdf_mismatch"
        rejected = [row for row in rows if row["reason"] == reason]
        assert len(rejected) == 2 and {row["actual_type"] for row in rejected} == {wrong_type}
        assert all(
            row["status"] == "unavailable" and not row["target_version_id"] for row in rejected
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        resumed = runtime._capture(
            site, state, collector, root, state["sites"]["soa"], request_limit=1
        )
    assert seen == [PAGE, target] + ([target] if retry_wrong_bytes else [])
    assert not resumed["budget_exhausted"] and resumed["request_count"] == 1
    [download] = resumed["downloads"]
    assert (download["url"], download["detected_kind"], download["raw_sha256"]) == (
        target,
        "pdf",
        hashlib.sha256(pdf_raw).hexdigest(),
    )
    assert (download["title"], download["source_page_url"]) == (TITLE, PAGE)
    body = _ingest(db, root, target, pdf_raw)
    runtime._persist_report_observations(state, config, db, "soa")
    waiting = [
        url
        for capture in state["report_capture_rounds"].values()
        for entry in capture.get("waiting", {}).values()
        for url in entry["targets"]
    ]
    assert target not in waiting
    latest = materials.material_projection_page(1, **options)[-1]
    assert [item["target_version_id"] for item in latest["links"]] == [
        body["content_version_id"]
    ] * 2
    assert [item["position"] for item in latest["links"]] == [1, 2]
    assert [item["role"] for item in latest["links"]] == ["primary", "primary"]
    assert {item["target_url"] for item in latest["links"]} == {target}
    expected_element = "a" if element in {"typed_a", "download_a"} else element
    assert all(item["path"].split("/")[-1].startswith(expected_element) for item in latest["links"])


@pytest.mark.parametrize(
    ("limits", "preexisting", "pending_ingest", "invalid_response"),
    [
        ((3,), False, False, False),
        ((2, 1), False, False, False),
        ((1, 1, 1), False, False, False),
        ((3,), False, True, False),
        ((3,), False, False, True),
        ((3,), False, False, "outage_pdf"),
        ((3,), False, False, "outage_html"),
        ((2,), True, False, False),
        ((1, 1), True, False, False),
        ((1, 1, 1), True, False, True),
    ],
)
def test_capture_primary_and_first_material_key_ignore_budget_interruptions(
    tmp_path, monkeypatch, limits, preexisting, pending_ingest, invalid_response
):
    import json

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, state_path = tmp_path / "hub", tmp_path / "collection-state.json"
    other = "https://www.soa.org/research/primer-revised.pdf"
    targets = [PDF] if preexisting else [PDF, other]
    page_raw = _page(links=[(url, TITLE) for url in targets]).replace(
        b"</main>", ("<p>" + "Actuarial report evidence. " * 10 + "</p></main>").encode()
    )
    raw = {PAGE: page_raw, PDF: _pdf(b"first edition"), other: _pdf(b"another edition")}
    outage = invalid_response if isinstance(invalid_response, str) else None
    invalid_response = invalid_response is True
    retry_existing_body = preexisting and invalid_response
    if invalid_response and not retry_existing_body:
        raw[other] = b"<html><body>Not found</body></html>"
    records = {}
    seen = []
    state = {"articles": {}, "sites": {"soa": {}}}
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(*args, **(kwargs | opts)),
    )

    class Source:
        def begin_site(self, limit):
            self.site_budget, self.site_attempts = limit, 0

        def _request(self, url, **kwargs):
            self.site_attempts += 1
            seen.append(url)
            return raw[url], {"content-type": "text/html"}, url

        def _download_file(self, url, path, **kwargs):
            self.site_attempts += 1
            seen.append(url)
            if (retry_existing_body and seen.count(PDF) == 1) or (
                outage and url == other and seen.count(other) <= 3
            ):
                raise OSError("temporary publisher failure")
            path.mkdir(parents=True, exist_ok=True)
            original = path / url.rsplit("/", 1)[1]
            original.write_bytes(raw[url])
            content_type = (
                "text/html"
                if url == other and (invalid_response or outage == "outage_html")
                else "application/pdf"
            )
            return (
                original,
                {"content-type": content_type},
                url,
                hashlib.sha256(raw[url]).hexdigest(),
                len(raw[url]),
            )

    if preexisting:
        site_root = tmp_path / "site"
        site_db = postgres_url_for_path(site_root / "db")
        for url in (PDF, PAGE):
            records[url] = _ingest(db, root, url, raw[url])
            _serve(
                site_db,
                site_root,
                url,
                raw[url],
                records[url],
                "2026-05-15T12:00:00Z",
                "Old Markdown",
            )
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",), page_hints=("research",))
    queue = [{"kind": "page", "url": PAGE, "depth": 1, "title": TITLE, "referrer": PAGE}]
    collector = Source()

    def projection():
        return materials.material_projection_page(0, **opts)

    for index, limit in enumerate(limits):
        offset = len(seen)
        result = runtime._capture(
            site,
            state,
            collector,
            root,
            state["sites"]["soa"],
            initial_frontier=queue,
            request_limit=limit,
        )
        assert result["request_count"] <= limit
        for url in seen[offset:]:
            if url not in records and not (
                url == other and (pending_ingest or invalid_response or outage)
            ):
                records[url] = _ingest(db, root, url, raw[url])
        runtime._persist_report_observations(state, {"data_root": root}, db, "soa")
        if index < len(limits) - 1 or pending_ingest:
            assert not any(event["members"] or event["aliases"] for event in projection())
            assert not any(
                link["status"] == "confirmed" for event in projection() for link in event["links"]
            )
        state = json.loads(state_path.read_text(encoding="utf-8"))
    if pending_ingest:
        [frontier] = state["report_capture_rounds"].values()
        assert frontier["finished"] and frontier["pages"]
        records[other] = _ingest(db, root, other, raw[other])
        runtime._persist_report_observations(state, {"data_root": root}, db, "soa")
    if (invalid_response and not retry_existing_body) or outage:
        # The unavailable alternate receives the existing bounded retries before a decision.
        for _ in range(2):
            runtime._capture(site, state, collector, root, state["sites"]["soa"], request_limit=1)
            runtime._persist_report_observations(state, {"data_root": root}, db, "soa")
    retried = [PDF] if retry_existing_body else [other] * 2 if invalid_response or outage else []
    assert seen == [PAGE, *targets, *retried]
    if outage:
        events = projection()
        assert not any(event["members"] or event["aliases"] for event in events)
        links = {edge["target_url"]: edge for event in events for edge in event["links"]}
        assert (links[PDF]["status"], links[PDF]["reason"]) == (
            "pending",
            "awaiting_candidate_evidence",
        )
        failed = links[other]
        assert (failed["status"], failed["reason"], failed["position"]) == (
            "pending",
            "retrieval_failed",
            2,
        )
        assert "temporary publisher failure" in failed["retrieval_error"]
        state = json.loads(state_path.read_text(encoding="utf-8"))
        [previous] = state["report_capture_rounds"].values()
        [pending] = previous["waiting"].values()
        assert pending["targets"] == [other]
        assert pending["candidates"][other]["status"] == "retrieval_failed"
        # The next frontier is otherwise empty, so the source must be scheduled from waiting evidence.
        monkeypatch.setattr(runtime, "_initial_frontier", lambda _site: [])
        offset = len(seen)
        for attempt in range(3 if outage == "outage_pdf" else 5):
            result = runtime._capture(
                site, state, collector, root, state["sites"]["soa"], request_limit=1
            )
            assert result["request_count"] == 1
            if attempt == 2 and outage == "outage_pdf":
                records[other] = _ingest(db, root, other, raw[other])
            if outage == "outage_html":
                raw[other] = b"<html><body>Not found</body></html>"
            runtime._persist_report_observations(state, {"data_root": root}, db, "soa")
            state = json.loads(state_path.read_text(encoding="utf-8"))
        assert seen[offset:] == [PAGE, PDF, other] + (
            [other] * 2 if outage == "outage_html" else []
        )
    events = projection()
    primary = {
        link["target_url"]
        for event in events
        for link in event["links"]
        if (link["role"], link["status"]) == ("primary", "confirmed")
    }
    members = {(item["url"], item["material_id"]) for event in events for item in event["members"]}
    if preexisting or invalid_response or outage == "outage_html":
        body_id = records[PDF]["content_version_id"]
        assert primary == {PDF} and members == {(PAGE, body_id), (PDF, body_id)}
        assert [
            (item["alias_id"], item["material_id"]) for event in events for item in event["aliases"]
        ] == [(records[PAGE]["content_version_id"], body_id)]
    else:
        assert not primary and not members
        assert {
            link["target_url"]
            for event in events
            for link in event["links"]
            if link["reason"] == "conflicting_primary_version"
        } == set(targets)
    if preexisting:
        apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site_root),
        )
        storage = Storage(site_db, data_root=site_root)
        try:
            [material], total = storage.query_files_with_catalog(material_view=True)
            assert total == 1 and material["material_key"] == f"hub:{body_id}"
        finally:
            storage.close()


@pytest.mark.parametrize("older_state", [False, True])
def test_detached_capture_needs_a_fresh_page_specific_fetch(tmp_path, monkeypatch, older_state):
    import json

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, state_path = tmp_path / "cas", tmp_path / "collection-state.json"
    page_raw = _page().replace(
        b"</main>", ("<p>" + "Actuarial report evidence. " * 10 + "</p></main>").encode()
    )
    old_raw, new_raw = _pdf(b"first edition"), _pdf(b"revised edition")
    old = _ingest(db, root, PDF, old_raw, markdown="Old body Markdown")
    new = _ingest(db, root, PDF, new_raw, markdown="Revised body Markdown")
    state = {"articles": {}, "sites": {"soa": {}}}
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *a, **kw: materials.observe_report_page(*a, **(kw | opts)),
    )
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)
    seen = []
    available = old_raw

    class Source:
        def begin_site(self, limit):
            self.site_budget, self.site_attempts = limit, 0

        def _request(self, url, **kwargs):
            self.site_attempts += 1
            seen.append((url, None))
            return page_raw, {"content-type": "text/html"}, url

        def _download_file(self, url, path, **kwargs):
            self.site_attempts += 1
            digest = hashlib.sha256(available).hexdigest()
            seen.append((url, digest))
            path.mkdir(parents=True, exist_ok=True)
            artifact = path / "report.pdf"
            artifact.write_bytes(available)
            return artifact, {"content-type": "application/pdf"}, url, digest, len(available)

    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",), page_hints=("research",))
    queue = [
        {
            "kind": "document",
            "url": PDF,
            "depth": 1,
            "title": TITLE,
            "referrer": PAGE + "directory/",
        },
        {"kind": "page", "url": PAGE, "depth": 1, "title": TITLE, "referrer": PAGE},
    ]
    crawler = Source()
    config = {"data_root": root}

    def capture(limit, frontier=None):
        return runtime._capture(
            site,
            state,
            crawler,
            root,
            state["sites"]["soa"],
            initial_frontier=frontier,
            request_limit=limit,
        )

    assert capture(1, queue)["budget_exhausted"]
    runtime._persist_report_observations(state, config, db, "soa")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if older_state:
        [first_round] = state["report_capture_rounds"].values()
        first_round["fetches"][PDF].pop("capture_order", None)
    available = new_raw
    assert capture(1, queue)["request_count"] == 1
    intro = _ingest(db, root, PAGE, page_raw, markdown="New official introduction")
    runtime._persist_report_observations(state, config, db, "soa")
    prior = materials.read_report_artifact(
        root, intro["content_version_id"], intro["raw_sha256"], **opts
    )
    assert seen == [(PDF, old["raw_sha256"]), (PAGE, None)]
    assert len(prior["links"]) == 2
    assert all(
        edge["status"] == "pending"
        and edge["target_version_id"] is None
        and edge["observed_sha256"] == old["raw_sha256"]
        for edge in prior["links"]
    )
    [waiting_round] = state["report_capture_rounds"].values()
    [waiting] = waiting_round["waiting"].values()
    assert waiting["candidates"][PDF]["observed_sha256"] == old["raw_sha256"]
    # A new GET of an already processed independently discovered version reuses the completed item.
    state["articles"][runtime._file_key(PDF, new["raw_sha256"])] = {
        "url": PDF,
        "raw_sha256": new["raw_sha256"],
        "stage": "complete",
        "content_version_id": new["content_version_id"],
        "detected_kind": "pdf",
    }
    assert capture(1)["budget_exhausted"]
    runtime._persist_report_observations(state, config, db, "soa")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    resumed = capture(1)
    assert not resumed["budget_exhausted"]
    assert [(row["raw_sha256"], row["stage"]) for row in resumed["downloads"]] == [
        (new["raw_sha256"], "complete")
    ]
    runtime._persist_report_observations(state, config, db, "soa")
    assert seen == [(PDF, old["raw_sha256"]), (PAGE, None), (PAGE, None), (PDF, new["raw_sha256"])]
    assert not state["report_capture_rounds"]
    confirmed = [
        edge
        for event in materials.material_projection_page(0, **opts)
        for edge in event["links"]
        if edge["status"] == "confirmed"
    ]
    assert sorted((edge["position"], edge["target_version_id"]) for edge in confirmed) == [
        (1, new["content_version_id"]),
        (2, new["content_version_id"]),
    ]
    original = materials.read_report_artifact(
        root, old["content_version_id"], old["raw_sha256"], **opts
    )
    assert original["raw_bytes"] == old_raw and original["markdown"] == "Old body Markdown"


@pytest.mark.parametrize("base_href", ["https://outside.invalid/research/", "/member-only/"])
def test_normal_capture_keeps_host_and_path_limits_for_relative_links(
    tmp_path, monkeypatch, base_href
):
    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime

    raw = _page(links=[("primer.pdf", TITLE)] * 2).replace(
        b"<head>", f'<head><base href="{base_href}">'.encode()
    )
    requests = []

    class Source:
        def begin_site(self, limit):
            self.site_budget, self.site_attempts = limit, 0

        def _request(self, url, **kwargs):
            self.site_attempts += 1
            requests.append(url)
            return raw, {"content-type": "text/html"}, url

        def _download_file(self, url, path, **kwargs):
            pytest.fail(f"unexpected download outside site scope: {url}")

    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", tmp_path / "collection-state.json")
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",), page_hints=("research",))
    queue = [{"kind": "page", "url": PAGE, "depth": 1, "title": TITLE, "referrer": PAGE}]
    result = runtime._capture(
        site,
        {"articles": {}},
        Source(),
        tmp_path / "cas",
        {},
        initial_frontier=queue,
        request_limit=4,
    )
    assert requests == [PAGE] and not result["budget_exhausted"]


@pytest.mark.parametrize("recorded", [False, True, "proven"])
def test_legacy_recrawl_cannot_inherit_an_earlier_url_date(tmp_path, recorded):
    from contextlib import closing

    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    site = tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    intro_raw, v1, v2 = _page(), _pdf(b"unmapped V1"), _pdf(b"exact V2")
    intro = _ingest(db, tmp_path, PAGE, intro_raw)
    body = _ingest(db, tmp_path, PDF, v2)
    url_date, blob_date, observed, intro_date = (
        "2026-05-15T12:00:00Z",
        "2026-10-15T12:00:00Z",
        "2026-10-16T12:00:00Z",
        "2026-12-01T12:00:00Z",
    )
    _serve(site_db, site, PAGE, intro_raw, intro, intro_date, "Introduction")
    _serve(
        site_db,
        site,
        PDF,
        v1,
        {"raw_sha256": hashlib.sha256(v1).hexdigest(), "content_version_id": 99997},
        url_date,
        "Old body",
        version=False,
    )
    _serve(site_db, site, PDF, v2, body, url_date, "New body", version=False)
    with closing(Storage(site_db, data_root=site)) as store:
        local = store.get_file_with_catalog(PDF)
        store.upsert_blob(body["raw_sha256"], local["local_path"], len(v2), "application/pdf")
        store._conn.execute(
            "UPDATE blobs SET first_seen = ? WHERE sha256 = ?", (blob_date, body["raw_sha256"])
        )
        if recorded:
            store._conn.execute(
                "INSERT INTO report_material_versions (url, sha256, version_id, first_seen) VALUES (?, ?, ?, ?)",
                (
                    PDF,
                    body["raw_sha256"],
                    body["content_version_id"],
                    observed if recorded == "proven" else None,
                ),
            )
    relation = materials.observe_report_page(
        tmp_path,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    assert {row["target_multiple_versions"] for row in relation["links"]} == {False}
    event = materials.material_projection_page(0, **opts)
    apply_material_projection(
        {"schema_version": 1, "target": "china", "events": event},
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    [material] = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))[
        "files"
    ]
    assert material["url"] == PDF and material["first_seen"] == url_date
    assert material["material_first_seen"] == (observed if recorded == "proven" else intro_date)
    with closing(Storage(site_db, data_root=site)) as store:
        [version_date] = store._conn.execute(
            "SELECT first_seen FROM report_material_versions WHERE url = ?", (PDF,)
        ).fetchone()
    assert version_date == (observed if recorded == "proven" else None)


def test_material_falls_back_to_bound_current_markdown_and_respects_permissions(
    tmp_path, monkeypatch
):
    from contextlib import closing
    from pathlib import Path
    from urllib.parse import quote

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ai_actuarial import report_materials as materials
    from ai_actuarial.api import deps
    from ai_actuarial.api.routers.read import router
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    site = tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    html, raw = _page(), _pdf(b"main document")
    intro, body = _ingest(db, tmp_path, PAGE, html), _ingest(db, tmp_path, PDF, raw)
    text = "Still-readable current introduction"
    _serve(site_db, site, PAGE, html, intro, "2026-12-01T12:00:00Z", text)
    _serve(site_db, site, PDF, raw, body, "2026-05-15T12:00:00Z", "PDF Markdown")
    materials.observe_report_page(
        tmp_path,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": materials.material_projection_page(0, **opts),
        },
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    with closing(Storage(site_db, data_root=site)) as store:
        pdf_path = Path(store.get_file_with_catalog(PDF)["local_path"])
        Path(store.get_file_with_catalog(PAGE)["local_path"]).unlink()

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.db_path, app.state.require_auth = site_db, True
    entitled, files_only = frozenset({"files.read", "markdown.read"}), frozenset({"files.read"})
    permissions = entitled
    monkeypatch.setattr(
        deps, "_load_auth_context", lambda _: deps.AuthContext({"id": 1}, permissions)
    )
    monkeypatch.setattr(deps, "PUBLIC_BROWSE_PERMISSIONS", files_only)
    monkeypatch.setenv("DATA_DIR", str(site))

    with TestClient(app, headers={"Authorization": "Bearer report-fixture"}) as client:
        materials_url = "/api/files?view=materials&limit=1"
        markdown_url = f"/api/files/{quote(PAGE, safe='')}/markdown"

        def reverse():
            detail = client.get("/api/files/detail", params={"url": PDF}).json()["file"]
            return [
                (row["status"], row["url"])
                for row in detail["material_links"]
                if row["role"] == "introduction"
            ]

        assert client.get(materials_url).json()["files"][0]["url"] == PDF
        assert reverse() == [("confirmed", PAGE)]
        permissions = files_only
        assert reverse() == [("unavailable", None)]
        permissions = entitled
        with closing(Storage(site_db, data_root=site)) as store:
            store._conn.execute(
                "UPDATE catalog_items SET markdown_content = 'Stale bytes' WHERE file_url = ?",
                (PAGE,),
            )
        assert reverse() == [("unavailable", None)]
        with closing(Storage(site_db, data_root=site)) as store:
            store._conn.execute(
                "UPDATE catalog_items SET markdown_content = ? WHERE file_url = ?", (text, PAGE)
            )
            store._conn.execute("UPDATE files SET sha256 = ? WHERE url = ?", ("a" * 64, PAGE))
        assert reverse() == [("unavailable", None)]
        with closing(Storage(site_db, data_root=site)) as store:
            store._conn.execute(
                "UPDATE files SET sha256 = ? WHERE url = ?", (intro["raw_sha256"], PAGE)
            )
        assert reverse() == [("confirmed", PAGE)]
        pdf_path.unlink()
        listing = client.get(materials_url).json()
        assert listing["total"] == 1 and listing["files"][0]["url"] == PAGE
        assert "markdown_content" not in listing["files"][0]
        assert client.get(materials_url + "&offset=1").json()["files"] == []
        assert client.get("/api/files").json()["total"] == 2
        assert client.get(markdown_url).json()["markdown"]["markdown_content"] == text
        detail = client.get("/api/files/detail", params={"url": PAGE}).json()["file"]
        assert detail["material_links"][0]["status"] == "unavailable"
        permissions = files_only
        assert client.get(markdown_url).status_code == 403
        assert client.get(materials_url).json()["total"] == 0
        assert client.get("/api/files").json()["total"] == 2
        permissions = entitled
        with closing(Storage(site_db, data_root=site)) as store:
            store._conn.execute(
                "UPDATE catalog_items SET markdown_content = 'Stale bytes' WHERE file_url = ?",
                (PAGE,),
            )
        assert client.get(materials_url).json()["total"] == 0
        with closing(Storage(site_db, data_root=site)) as store:
            store._conn.execute(
                "UPDATE catalog_items SET markdown_content = ?, "
                "bilingual_metadata_json = jsonb_set(bilingual_metadata_json::jsonb, "
                "'{hub_enrichment,content_version_id}', '99999')::text WHERE file_url = ?",
                (text, PAGE),
            )
        assert client.get(materials_url).json()["total"] == 0


def test_report_list_reuses_verified_original_checksum_until_identity_changes(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from ai_actuarial import report_material_site

    download_dir = tmp_path / "files"
    download_dir.mkdir()
    original = download_dir / "report.pdf"
    original.write_bytes(b"verified")
    digest = hashlib.sha256(b"verified").hexdigest()
    storage = SimpleNamespace(data_root=tmp_path, _report_original_download_dir=download_dir)
    reads = []
    hash_file = report_material_site._sha256_file

    def count_reads(path):
        reads.append(path)
        return hash_file(path)

    monkeypatch.setattr(report_material_site, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(report_material_site, "_sha256_file", count_reads)

    def readable():
        return report_material_site.site_report_member_readable(
            storage, str(original), digest, None, reuse_raw_checksum=True
        )

    assert readable() and readable()
    assert len(reads) == 1
    original.write_bytes(b"changed!")
    assert not readable()
    replacement = download_dir / "replacement.pdf"
    replacement.write_bytes(b"verified")
    replacement.replace(original)
    assert readable()
    original.unlink()
    assert not readable()
    assert len(reads) == 3


@pytest.mark.parametrize("legacy_stdlib", [False, True])
def test_report_raw_verification_supports_python310_stdlib(tmp_path, monkeypatch, legacy_stdlib):
    from types import SimpleNamespace

    from ai_actuarial.report_material_site import _site_raw_available

    path = tmp_path / "report.pdf"
    raw = b"%PDF-1.4\n" + b"chunked" * 200_000
    path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    if legacy_stdlib:
        monkeypatch.delattr(hashlib, "file_digest", raising=False)
    storage = SimpleNamespace(data_root=tmp_path)
    local = {"local_path": str(path), "sha256": sha}
    assert _site_raw_available(storage, local)
    path.write_bytes(raw[:-1])
    assert not _site_raw_available(storage, local)


def test_indexed_intro_and_pdf_cite_only_the_matching_original_and_excerpt(tmp_path):
    from ai_actuarial.agentic_rag.ready_data_builder import build_l0
    from ai_actuarial.agentic_rag.ready_data_tools import search_sections
    from ai_actuarial.api.services.chat import _serialize_agentic_evidence
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db_url = postgres_url_for_path(tmp_path / "site" / "db")
    root = tmp_path / "site"
    documents = [
        (PAGE, _page(), 205, "A zebrafish visits only the official introduction"),
        (PDF, _pdf(b"report"), 206, "A kingfisher visits only the report body"),
    ]
    for url, raw, version, text in documents:
        receipt = {"content_version_id": version, "raw_sha256": hashlib.sha256(raw).hexdigest()}
        _serve(db_url, root, url, raw, receipt, "2026-11-26T12:00:00Z", text)
    storage = Storage(db_url, data_root=root)
    try:
        profile = storage.create_chunk_profile(
            name="report-search", chunk_size=100, chunk_overlap=10
        )
        for url, _, _, text in documents:
            chunk = storage.get_or_create_file_chunk_set(
                file_url=url,
                profile_id=profile["profile_id"],
                markdown_hash=hashlib.sha256(text.encode()).hexdigest(),
            )
            storage.replace_global_chunks(
                chunk_set_id=chunk["chunk_set_id"],
                chunks=[
                    {"content": text, "token_count": len(text.split())},
                ],
            )
    finally:
        storage.close()
    build_l0(db_url, str(tmp_path / "ready"))
    for query, expected in zip(["zebrafish", "kingfisher"], documents):
        url, raw, version, quote = expected
        hits = search_sections(query, output_dir=tmp_path / "ready")
        citations, blocks = _serialize_agentic_evidence(hits, kb_id="test")
        assert len(citations) == len(blocks) == 1
        [result] = citations
        assert result["source_url"] == url
        assert result["quote"] == quote
        assert result["original_version"]["content_version_id"] == version
        assert result["original_version"]["raw_sha256"] == hashlib.sha256(raw).hexdigest()


def test_recrawled_original_does_not_reuse_old_catalog_or_chunk_identity(tmp_path, monkeypatch):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root = tmp_path / "hub"
    v1, v2 = _pdf(b"prior"), _pdf(b"new raw bytes, same URL and same text")
    md = "The old preserved Markdown"
    page = _ingest(db, root, PAGE, _page())
    first = _ingest(db, root, PDF, v1, markdown=md)
    second = _ingest(db, root, PDF, v2, markdown=md)
    materials.observe_report_page(
        root,
        _source(PAGE, page),
        {PDF: {"status": "fetched", **_source(PDF, first)}},
        **opts,
        live=True,
    )
    site_root = tmp_path / "site"
    site_db = postgres_url_for_path(site_root / "db")
    monkeypatch.setenv("DATA_DIR", str(site_root))
    date = "2026-08-20T12:00:00Z"
    _serve(site_db, site_root, PAGE, _page(), page, date, "Introduction")
    _serve(site_db, site_root, PDF, v1, first, date, md)
    apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": materials.material_projection_page(0, **opts),
        },
        storage_factory=lambda: Storage(site_db, data_root=site_root),
    )

    def chunk(storage, profile_name):
        profile = storage.create_chunk_profile(
            name=profile_name, chunk_size=100, chunk_overlap=10, version=profile_name
        )
        set_id = storage.get_or_create_file_chunk_set(
            file_url=PDF,
            profile_id=profile["profile_id"],
            markdown_hash=hashlib.sha256(md.encode()).hexdigest(),
        )["chunk_set_id"]
        saved = storage._conn.execute(
            "SELECT payload FROM report_chunk_versions WHERE chunk_set_id = ?", (set_id,)
        ).fetchone()
        return saved[0] if saved else None

    site = Storage(site_db, data_root=site_root)
    try:
        original = chunk(site, "original profile")
        path = site_root / "recrawl-v2.pdf"
        path.write_bytes(v2)
        site.upsert_file(
            PDF,
            second["raw_sha256"],
            TITLE,
            "SOA",
            PAGE,
            "recrawl-v2.pdf",
            str(path),
            len(v2),
            "application/pdf",
            None,
            None,
            None,
        )
        assert chunk(site, "new profile using stale catalog") is None
        result = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))
        assert result["total"] == 2
        assert {row["url"] for row in result["files"]} == {PAGE, PDF}
        assert original["content_version_id"] == first["content_version_id"]
        assert (
            materials.read_report_artifact(
                root, original["content_version_id"], original["raw_sha256"], **opts
            )["raw_bytes"]
            == v1
        )
        assert (
            site._conn.execute(
                "SELECT COUNT(*) FROM report_chunk_versions WHERE payload->>'raw_sha256' = ?",
                (original["raw_sha256"],),
            ).fetchone()[0]
            == 1
        )
    finally:
        site.close()


def test_completed_frontier_retains_independent_target_until_paired_recheck(tmp_path, monkeypatch):
    import json

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root = tmp_path / "hub"
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(*args, **(kwargs | opts)),
    )
    page = _ingest(db, root, PAGE, _page())
    source = _source(PAGE, page)

    def round_state(pages, fetches):
        return {"site": "soa", "finished": True, "pages": pages, "fetches": fetches}

    config = {"data_root": root}
    state = {"report_capture_rounds": {"intro": round_state({"intro": source}, {})}}
    assert runtime._persist_report_observations(state, config, db, "soa") == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["report_capture_rounds"]["same verified page again"] = round_state({"intro": source}, {})
    assert runtime._persist_report_observations(state, config, db, "soa") == 0
    assert (
        sum(len(value.get("waiting", {})) for value in state["report_capture_rounds"].values()) == 1
    )
    body = _ingest(db, root, PDF, _pdf(b"later verified bytes"))
    fetch = {PDF: {"status": "fetched", **_source(PDF, body)}}
    state["report_capture_rounds"]["body"] = round_state({}, fetch)
    assert runtime._persist_report_observations(state, config, db, "soa") == 1
    state = json.loads(state_path.read_text(encoding="utf-8"))
    previous = materials.read_report_artifact(
        root, page["content_version_id"], page["raw_sha256"], **opts
    )
    pending = [link for link in previous["links"] if link["reason"] == "source_recheck_required"]
    assert len(pending) == 2
    assert all(
        link["target_version_id"] is None and link["observed_sha256"] == body["raw_sha256"]
        for link in pending
    )
    assert not any(link["status"] == "confirmed" for link in previous["links"])
    site = runtime.Site("soa", "download", (PAGE,), ("www.soa.org",))
    queue = []
    runtime._queue_report_recheck(site, state, queue, 0, set(), set(), frontier="first")
    assert [candidate["url"] for candidate in queue] == [PAGE]
    assert queue[0]["kind"] == "page"
    queue = []
    runtime._queue_report_recheck(site, state, queue, 0, set(), set(), frontier="first")
    assert not queue
    runtime._queue_report_recheck(site, state, queue, 0, set(), set(), frontier="second")
    assert [candidate["url"] for candidate in queue] == [PAGE]
    state["report_capture_rounds"]["paired"] = round_state(
        {"intro": {**source, "capture_order": 1}},
        {PDF: {"status": "fetched", **_source(PDF, body), "capture_order": 2}},
    )
    assert runtime._persist_report_observations(state, config, db, "soa") == 0
    assert not state["report_capture_rounds"]
    events = materials.material_projection_page(0, **opts)
    assert events[-1]["members"][0]["material_id"] == page["content_version_id"]
    assert [link["status"] for link in events[-1]["links"]] == ["confirmed", "confirmed"]


def test_site_binding_retries_missing_original_and_reports_only_local_conflict(
    tmp_path, monkeypatch
):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    monkeypatch.setenv("DATA_DIR", str(site))
    page, raw = _page(), _pdf(b"exact legacy body")
    intro = _ingest(db, root, PAGE, page)
    body = _ingest(db, root, PDF, raw)
    earlier = "2026-05-15T12:00:00Z"
    _serve(site_db, site, PAGE, page, intro, "2026-12-01T13:00:00Z", "Introduction")
    _serve(site_db, site, PDF, raw, body, earlier, "Body", version=False)
    path = site / f'{body["raw_sha256"]}.original'
    path.unlink()
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )

    def project(events):
        return apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site),
        )

    def view():
        return list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))

    events = materials.material_projection_page(0, **opts)
    assert project(events)["material_revision"] == 1
    assert [row["url"] for row in view()["files"]] == [PAGE]
    assert (
        get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["status"] == "unavailable"
    )

    path.write_bytes(raw)
    storage = Storage(site_db, data_root=site)
    try:
        storage._conn.execute(
            "UPDATE catalog_items SET bilingual_metadata_json = ? WHERE file_url = ?",
            ('{"hub_enrichment":{"content_version_id":99977}}', PDF),
        )
        unrelated_url = PAGE + "announcement/"
        unrelated_raw = _page(
            unrelated_url, title="A different announcement", links=[(PDF, "Related report")]
        )
        announcement = _ingest(db, root, unrelated_url, unrelated_raw)
        _serve(site_db, site, unrelated_url, unrelated_raw, announcement, earlier, "Unrelated text")
        materials.observe_report_page(
            root,
            _source(unrelated_url, announcement),
            {PDF: {"status": "fetched", **_source(PDF, body)}},
            **opts,
            apply=True,
        )
        result = project(materials.material_projection_page(1, **opts))
        assert result["material_revision"] == 2
        assert result["conflicts"] == [
            {
                "url": PDF,
                "sha256": body["raw_sha256"],
                "version_id": body["content_version_id"],
                "observed_version": "99977",
                "status": "pending",
                "reason": "local_version_conflict",
            }
        ]
        assert (
            get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["status"] == "pending"
        )
        storage._conn.execute(
            "UPDATE catalog_items SET bilingual_metadata_json = '{}' WHERE file_url = ?", (PDF,)
        )
        assert project([]) == {"schema_version": 1, "target": "china", "material_revision": 2}
        assert project(events)["material_revision"] == 2
        files = view()["files"]
        assert {row["url"] for row in files} == {PDF, unrelated_url}
        assert next(row for row in files if row["url"] == PDF)["material_first_seen"] == earlier
        assert {
            link["url"] for link in get_file_detail(db_path=site_db, url=PDF)["material_links"]
        } == {PAGE, unrelated_url}
    finally:
        storage.close()


def test_backfill_reports_unmatched_evidence_once_in_its_page(tmp_path):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root = tmp_path / "hub"
    page = _ingest(db, root, PAGE, _page(links=[(PDF, TITLE)]))
    body = _ingest(db, root, PDF, _pdf(b"body"))
    valid = {
        "target_url": PDF,
        "resolved_url": PDF,
        "sha256": body["raw_sha256"],
        "provenance": "Paired receipt",
    }
    stale = "2" * 64
    evidence = {
        "schema_version": 1,
        "pages": [
            {
                "url": PAGE,
                "sha256": page["raw_sha256"],
                "targets": [valid, {**valid, "target_url": PDF + "?retired"}],
            },
            {"url": PAGE, "sha256": stale, "targets": [valid]},
        ],
    }
    preview = materials.backfill_materials(root, **opts, evidence=evidence, limit=1)
    assert len(preview["matched"]) == 1
    assert {row["reason"] for row in preview["pending"]} == {
        "source_anchor_unmatched",
        "source_version_unmatched",
    }
    assert (
        next(row for row in preview["pending"] if row["reason"] == "source_version_unmatched")[
            "page_sha256"
        ]
        == stale
    )
    assert preview["has_more"]
    tail = materials.backfill_materials(
        root, **opts, evidence=evidence, after=preview["next_after_version"], limit=1
    )
    assert not tail["pending"] and not tail["has_more"]
    assert (
        materials.backfill_materials(root, **opts, evidence=evidence, limit=1, apply=True)[
            "pages_changed"
        ]
        == 1
    )
    assert (
        materials.backfill_materials(root, **opts, evidence=evidence, limit=1, apply=True)[
            "pages_changed"
        ]
        == 0
    )


def test_sync_reports_existing_unverifiable_original_only_on_its_site(
    tmp_path, monkeypatch, capsys
):
    import json
    from contextlib import closing
    from pathlib import Path

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_material_site as site_materials
    from ai_actuarial import report_materials as materials
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root = tmp_path / "hub"
    not_sent_url = "https://www.soa.org/research/related-not-yet-sent.pdf"
    html = _page(links=[(PDF, TITLE), (not_sent_url, "Related report")])
    pdf = _pdf(b"exact local bytes when restored")
    intro, body = _ingest(db, root, PAGE, html), _ingest(db, root, PDF, pdf)
    not_sent = _ingest(db, root, not_sent_url, _pdf(b"ordinary not-yet-delivered report"))
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {
            url: {"status": "fetched", **_source(url, receipt)}
            for url, receipt in ((PDF, body), (not_sent_url, not_sent))
        },
        **opts,
        apply=True,
    )
    site_dates = {"china": "2026-05-15T12:00:00Z", "overseas": "2026-10-15T12:00:00Z"}
    sites = {
        site: (tmp_path / site, postgres_url_for_path(tmp_path / site / "db"))
        for site in site_dates
    }
    for site, (site_root, site_db) in sites.items():
        _serve(site_db, site_root, PAGE, html, intro, "2026-12-01T12:00:00Z", "Introduction")
        _serve(
            site_db,
            site_root,
            PDF,
            pdf,
            body,
            site_dates[site],
            "Local old Markdown",
            version=site == "overseas",
        )
    missing = sites["china"][0] / f'{body["raw_sha256"]}.original'
    missing.unlink()
    worker_results = {}

    def invoke(config, site, payload):
        site_root, site_db = sites[site]
        response = site_materials.apply_material_projection(
            payload, storage_factory=lambda: Storage(site_db, data_root=site_root)
        )
        worker_results[site] = response
        return response

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(
        runtime,
        "material_projection_page",
        lambda after, *, database_url, limit=100: materials.material_projection_page(
            after, **opts, limit=limit
        ),
    )
    config = {
        "targets": {site: {"host": "local-test-only"} for site in sites},
        "hub_connection_file": tmp_path / "isolated-connection",
    }
    monkeypatch.setattr(runtime, "_load_config", lambda path: config)
    monkeypatch.setattr(runtime, "_connection_url", lambda path: db)

    def synchronize_cli():
        args = ["sync-materials", "--config", str(tmp_path / "isolated-config.json"), "--json"]
        assert runtime.main(args) == 0
        return json.loads(capsys.readouterr().out)

    def synchronize():
        return runtime._sync_report_materials(config, db)

    expected = [
        {
            "url": PDF,
            "sha256": body["raw_sha256"],
            "version_id": body["content_version_id"],
            "first_seen": site_dates["china"],
            "status": "pending",
            "reason": "local_original_unverifiable",
        }
    ]
    first = synchronize()
    assert first == {
        "china": {"material_revision": 1, "pending_bindings": expected},
        "overseas": {"material_revision": 1},
    }
    assert worker_results["china"]["pending_bindings"] == expected
    assert synchronize() == first
    assert synchronize_cli() == {"schema_version": 1, "targets": first}
    for site, (site_root, site_db) in sites.items():
        with closing(Storage(site_db, data_root=site_root)) as storage:
            [state] = storage._conn.execute(
                "SELECT status FROM report_material_binding_evidence WHERE url = ?", (not_sent_url,)
            ).fetchone()
            assert state == "pending" and not storage.get_file_with_catalog(not_sent_url)
            local = storage.get_file_with_catalog(PDF)
            assert (
                local["first_seen"] == site_dates[site]
                and local["markdown_content"] == "Local old Markdown"
            )

    missing.write_bytes(b"unverified bytes under a known path")
    assert synchronize() == first
    missing.write_bytes(pdf)
    original_digest = site_materials._sha256_file

    def unreadable(path):
        if Path(path) == missing:
            raise PermissionError("local archive not readable by this process")
        return original_digest(path)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(site_materials, "_sha256_file", unreadable)
        assert synchronize() == first
    recovered = {site: {"material_revision": 1} for site in sites}
    assert synchronize() == synchronize() == recovered
    assert synchronize_cli() == {"schema_version": 1, "targets": recovered}
    for site, (site_root, site_db) in sites.items():
        with closing(Storage(site_db, data_root=site_root)) as storage:
            [bound] = storage._conn.execute(
                "SELECT first_seen FROM report_material_versions WHERE url = ?", (PDF,)
            ).fetchone()
            assert bound == site_dates[site]
            local = storage.get_file_with_catalog(PDF)
            assert local["url"] == PDF and local["sha256"] == body["raw_sha256"]
            assert (site_root / f'{body["raw_sha256"]}.original').read_bytes() == pdf


@pytest.mark.parametrize(
    ("china_mode", "overseas_mode"),
    [("unmatched", "missing"), ("missing", "unmatched"), ("exact", "proven_other")],
)
def test_sync_distinguishes_unrecognized_legacy_versions_on_each_site(
    tmp_path, monkeypatch, capsys, china_mode, overseas_mode
):
    import json
    from contextlib import closing

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as reports
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    hub_db = _database(tmp_path, "hub-db")
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(hub_db, schema=options["schema"])
    archive = tmp_path / "hub"
    intro_raw, body_raw, other_raw, legacy_raw = (
        _page(),
        _pdf(b"expected Hub PDF"),
        _pdf(b"proven different version"),
        _pdf(b"unrecognized local version"),
    )
    intro = _ingest(hub_db, archive, PAGE, intro_raw)
    older = _ingest(hub_db, archive, PDF, other_raw)
    body = _ingest(hub_db, archive, PDF, body_raw)
    legacy_sha = hashlib.sha256(legacy_raw).hexdigest()
    reports.observe_report_page(
        archive,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **options,
        apply=True,
    )
    events = reports.material_projection_page(0, **options)
    [event] = events
    modes = {"china": china_mode, "overseas": overseas_mode}
    site_dates = {"china": "2026-05-15T12:00:00Z", "overseas": "2026-10-15T12:00:00Z"}
    sites = {
        site: (tmp_path / site, postgres_url_for_path(tmp_path / site / "db")) for site in modes
    }
    sources = {
        "unmatched": (legacy_raw, {"raw_sha256": legacy_sha, "content_version_id": None}, False),
        "exact": (body_raw, body, False),
        "proven_other": (other_raw, older, True),
    }
    for site, (root, db) in sites.items():
        _serve(db, root, PAGE, intro_raw, intro, "2026-12-01T12:00:00Z", "Introduction")
        if modes[site] != "missing":
            raw, receipt, proven = sources[modes[site]]
            _serve(db, root, PDF, raw, receipt, site_dates[site], "Local original", version=proven)

    def invoke(_config, site, payload):
        root, db = sites[site]
        return apply_material_projection(
            payload, storage_factory=lambda: Storage(db, data_root=root)
        )

    config = {
        "hub_connection_file": tmp_path / "isolated-connection",
        "targets": {site: {"host": "local-test-only"} for site in modes},
    }
    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    monkeypatch.setattr(
        runtime,
        "material_projection_page",
        lambda after, *, database_url, limit=100: reports.material_projection_page(
            after, **options, limit=limit
        ),
    )
    monkeypatch.setattr(runtime, "_load_config", lambda _: config)
    monkeypatch.setattr(runtime, "_connection_url", lambda _: hub_db)
    first = runtime._sync_report_materials(config, hub_db)
    expected = {site: {"material_revision": event["revision"]} for site in modes}
    for site, mode in modes.items():
        if mode == "unmatched":
            expected[site]["pending_bindings"] = [
                {
                    "url": PDF,
                    "version_id": body["content_version_id"],
                    "sha256": body["raw_sha256"],
                    "first_seen": site_dates[site],
                    "status": "pending",
                    "reason": "local_version_unrecognized",
                    "observed_sha256": legacy_sha,
                }
            ]
    assert first == expected
    args = ["sync-materials", "--config", str(tmp_path / "isolated-config.json"), "--json"]
    assert runtime.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "targets": expected}
    for site, mode in modes.items():
        receipt = invoke(config, site, {"schema_version": 1, "target": site, "events": events})
        assert receipt == {"schema_version": 1, "target": site, **expected[site]}
        root, db = sites[site]
        with closing(Storage(db, data_root=root)) as storage:
            local = storage.get_file_with_catalog(PDF)
            rows, total = storage.query_files_with_catalog(material_view=True)
            if mode == "missing":
                assert total == 1 and local is None
                continue
            raw, original, _ = sources[mode]
            current = original["raw_sha256"]
            assert (local["sha256"], local["first_seen"], local["markdown_content"]) == (
                current,
                site_dates[site],
                "Local original",
            )
            assert (root / f"{current}.original").read_bytes() == raw
            exact = storage._conn.execute(
                "SELECT version_id FROM report_material_versions WHERE url = ? AND sha256 = ?",
                (PDF, current),
            ).fetchone()
            if mode == "unmatched":
                assert total == 2 and exact is None
            elif mode == "proven_other":
                assert total == 2 and exact is not None and exact[0] == older["content_version_id"]
                assert any(
                    row["material_key"] == f'hub:{older["content_version_id"]}' for row in rows
                )
            else:
                assert total == 1 and exact is not None and exact[0] == body["content_version_id"]
        if mode == "unmatched":
            _serve(db, root, PDF, body_raw, body, site_dates[site], "Arrived exact PDF")
            assert (root / f"{legacy_sha}.original").read_bytes() == legacy_raw

    done = {site: {"material_revision": 1} for site in modes}
    assert runtime._sync_report_materials(config, hub_db) == done
    assert runtime._sync_report_materials(config, hub_db) == done


def test_pending_local_bindings_are_reported_past_the_verification_batch(tmp_path):
    from contextlib import closing

    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    site = tmp_path / "site"
    db = postgres_url_for_path(site / "db")
    with closing(Storage(db, data_root=site)) as storage:
        storage._conn.execute(
            "INSERT INTO report_material_binding_evidence (version_id, url, sha256) "
            "SELECT counter, 'https://www.soa.org/research/' || counter || '.pdf', LPAD(counter::text, 64, '0') "
            "FROM generate_series(1, 105) counter"
        )
        storage._conn.execute(
            "INSERT INTO files (url, sha256, first_seen, local_path, deleted_at) "
            "SELECT url, sha256, '2026-05-15T12:00:00Z', 'missing.pdf', "
            "CASE WHEN version_id = 104 THEN '2026-05-16T12:00:00Z' END "
            "FROM report_material_binding_evidence WHERE version_id <= 104"
        )
        storage._conn.commit()

    def sync():
        return apply_material_projection(
            {"schema_version": 1, "target": "china", "events": []},
            storage_factory=lambda: Storage(db, data_root=site),
        )

    first = sync()
    assert first["material_revision"] == 0
    pending = first["pending_bindings"]
    assert [item["version_id"] for item in pending] == list(range(1, 104))
    assert {item["reason"] for item in pending[:100]} == {"local_original_unverifiable"}
    assert {item["reason"] for item in pending[100:]} == {"local_binding_check_pending"}
    assert {item["reason"] for item in sync()["pending_bindings"]} == {
        "local_original_unverifiable"
    }


@pytest.mark.parametrize(
    "mode",
    ["same", "fresh", "shared", "native", "native_refresh", "metadata_refresh", "known_refresh"],
)
def test_same_url_legacy_replacement_does_not_inherit_the_url_date(tmp_path, monkeypatch, mode):
    from contextlib import closing

    from ai_actuarial import capacity
    from ai_actuarial import report_materials as materials
    from ai_actuarial.local_collection_target_worker import _normalize_item, _write_item
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_local_collection_target_worker import _item

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    old_date, intro_date, receipt_date = (
        "2026-05-15T12:00:00Z",
        "2026-12-01T12:00:00Z",
        "2026-10-15T12:00:00Z",
    )
    page_raw, raw_v2 = _page(), _pdf(b"new shared original bytes")
    raw_v1 = raw_v2 if mode == "same" else _pdf(b"old site-only bytes")
    v1_sha = hashlib.sha256(raw_v1).hexdigest()
    v2 = _ingest(db, root, PDF, raw_v2)
    intro = _ingest(db, root, PAGE, page_raw)
    sha = v2["raw_sha256"]
    _serve(site_db, site, PAGE, page_raw, intro, intro_date, "Introduction")
    shared = PDF.replace("primer.pdf", "earlier-shared.pdf")
    refreshing = mode.endswith("_refresh")
    if mode != "fresh":
        _serve(
            site_db,
            site,
            shared,
            raw_v2,
            v2,
            "2026-01-01T12:00:00Z",
            "Other publication",
            version=False,
        )
    _serve(
        site_db,
        site,
        PDF,
        raw_v1,
        _ingest(db, root, PDF, raw_v1) if refreshing else {**v2, "raw_sha256": v1_sha},
        old_date,
        "Original",
        version=refreshing,
    )
    if refreshing:
        _serve(
            site_db,
            site,
            PDF,
            raw_v2,
            v2,
            old_date,
            "New Markdown" if mode == "metadata_refresh" else "Old V2 Markdown",
            version=False,
        )
    known_date = "2026-08-01T12:00:00Z"
    with closing(Storage(site_db, data_root=site)) as storage:
        if mode != "fresh":
            original = storage.get_file_with_catalog(shared)
            storage.upsert_blob(sha, original["local_path"], len(raw_v2), "application/pdf")
            storage._conn.execute(
                "UPDATE blobs SET first_seen = ? WHERE sha256 = ?", ("2026-01-01T12:00:00Z", sha)
            )
        if mode == "known_refresh":
            storage._conn.execute(
                "INSERT INTO report_material_versions (url, sha256, version_id, first_seen) VALUES (?, ?, ?, ?)",
                (PDF, sha, v2["content_version_id"], known_date),
            )
        if mode == "native" or refreshing:
            monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)
            monkeypatch.setattr(storage, "now", lambda: receipt_date)
            item = _normalize_item(
                _item(PDF, raw_v2, "New Markdown", version=v2["content_version_id"]),
                "china",
                ["AI", "Pricing", "Other"],
            )
            ack, needs_chunks = _write_item(storage, None, item, site, [])
            assert ack["status"] == "written"
            assert needs_chunks is (mode != "metadata_refresh")
            assert ack.get("metadata_only", False) is (mode == "metadata_refresh")
        elif mode == "same":
            storage.update_file_markdown(PDF, "New Markdown", "test")
        else:
            _serve(site_db, site, PDF, raw_v2, v2, old_date, "New Markdown", version=False)
            if mode == "fresh":
                current = storage.get_file_with_catalog(PDF)
                storage.upsert_blob(sha, current["local_path"], len(raw_v2), "application/pdf")
                storage._conn.execute(
                    "UPDATE blobs SET first_seen = ? WHERE sha256 = ?", (receipt_date, sha)
                )
        materials.observe_report_page(
            root,
            _source(PAGE, intro),
            {PDF: {"status": "fetched", **_source(PDF, v2)}},
            **opts,
            apply=True,
        )
        events = materials.material_projection_page(0, **opts)
        for _ in range(2):
            state = apply_material_projection(
                {"schema_version": 1, "target": "china", "events": events},
                storage_factory=lambda: Storage(site_db, data_root=site),
            )
            assert state["material_revision"] == 1 and not state.get("conflicts")
        local = storage.get_file_with_catalog(PDF)
        assert (local["first_seen"], local["sha256"], local["markdown_content"]) == (
            old_date,
            sha,
            "New Markdown",
        )
        [exact_date] = storage._conn.execute(
            "SELECT first_seen FROM report_material_versions WHERE version_id = ?",
            (v2["content_version_id"],),
        ).fetchone()
        expected = {"same": old_date, "native": receipt_date, "known_refresh": known_date}.get(mode)
        assert exact_date == expected
        visible = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))
        body = next(row for row in visible["files"] if row["url"] == PDF)
        assert body["material_first_seen"] == (expected or intro_date)
        assert (site / f"{v1_sha}.original").read_bytes() == raw_v1


@pytest.mark.parametrize("other_archived", [False, True])
def test_historical_competing_bodies_wait_for_all_exact_proofs(tmp_path, other_archived):
    from contextlib import closing

    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    unrelated = PAGE + "another/"
    unique_page = _page(unrelated, links=[(PDF, "Reference copy")])
    _ingest(db, root, unrelated, unique_page)
    second = PDF.replace("primer.pdf", "primer-revised.pdf")
    page_raw = _page(links=[(PDF, TITLE), (second, TITLE)])
    source = _ingest(db, root, PAGE, page_raw)
    originals = {PDF: _pdf(b"original report"), second: _pdf(b"revised report")}
    receipts = {PDF: _ingest(db, root, PDF, originals[PDF])}
    if other_archived:
        receipts[second] = _ingest(db, root, second, originals[second])

    def backfill(urls, **kwargs):
        proof = {
            "schema_version": 1,
            "pages": [
                {
                    **_source(PAGE, source),
                    "targets": [
                        {
                            "target_url": url,
                            "resolved_url": url,
                            "sha256": receipts[url]["raw_sha256"],
                            "provenance": "verified independently replayable archive response",
                        }
                        for url in urls
                    ],
                }
            ],
        }
        return materials.backfill_materials(root, evidence=proof, limit=1, **(opts | kwargs))

    first = backfill([PDF])
    assert first["has_more"] and not first["matched"]
    opts["after"] = first["next_after_version"]
    preview = backfill([PDF])
    applied = backfill([PDF], apply=True)
    assert not preview["matched"] and not applied["matched"]
    assert preview["pending"] == applied["pending"]
    assert [(edge["target_url"], edge["reason"]) for edge in preview["pending"]] == [
        (PDF, "awaiting_candidate_evidence"),
        (second, "version_unproven" if other_archived else "not_in_hub"),
    ]
    assert backfill([PDF], apply=True)["pages_changed"] == 0
    if not other_archived:
        receipts[second] = _ingest(db, root, second, originals[second])
    complete = backfill([PDF, second])
    saved = backfill([PDF, second], apply=True)
    assert not complete["matched"] and not saved["matched"]
    assert complete["pending"] == saved["pending"]
    assert {edge["reason"] for edge in saved["pending"]} == {"conflicting_primary_version"}
    assert backfill([PDF, second], apply=True)["pages_changed"] == 0
    tail = backfill([PDF, second], after=saved["next_after_version"])
    assert not tail["pending"]

    for url, raw, receipt in [
        (PAGE, page_raw, source),
        *((url, raw, receipts[url]) for url, raw in originals.items()),
    ]:
        _serve(site_db, site, url, raw, receipt, "2026-11-01T12:00:00Z", "Earlier copy")
    events = materials.material_projection_page(0, database_url=db, schema=_schema(db))
    assert not any(event["members"] or event["aliases"] for event in events)
    for _ in range(2):
        apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site),
        )
    with closing(Storage(site_db, data_root=site)) as storage:
        rows, total = storage.query_files_with_catalog(material_view=True)
        assert total == 3 and {row["url"] for row in rows} == {PAGE, PDF, second}


@pytest.mark.parametrize("proven", [True, False])
def test_native_target_replacement_keeps_only_proven_legacy_index_version(tmp_path, proven):
    test_existing_indexes_cite_read_only_and_refuse_ambiguous_historical_version(
        tmp_path, native_replacement=proven
    )


@pytest.mark.parametrize("proven", [True, False])
@pytest.mark.parametrize("mode", ["standard", "agentic"])
def test_chat_preserves_proven_published_edition_after_replacement(
    tmp_path, monkeypatch, proven, mode
):
    from contextlib import closing
    from copy import deepcopy
    from types import SimpleNamespace

    from ai_actuarial.api.services import agentic_rag, chat
    from ai_actuarial.chatbot.conversation import ConversationManager
    from ai_actuarial.storage import Storage
    from tests.test_fastapi_chat_endpoints import _build_test_client, _install_guest_chat_fakes

    site_db, hits, ready, old_text, proof = (
        test_existing_indexes_cite_read_only_and_refuse_ambiguous_historical_version(
            tmp_path, native_replacement=proven
        )
    )
    client, app, _ = _build_test_client(tmp_path / "http", monkeypatch)
    app.state.database = app.state.db_path = site_db
    with closing(Storage(site_db)) as storage:
        storage.upsert_auth_token_by_hash(
            subject="reader",
            group_name="registered",
            token_hash=hashlib.sha256(b"reader").hexdigest(),
            is_active=True,
        )
    model_inputs = []
    kb = "legacy-standard"

    class Retriever:
        def __init__(self, *args, **kwargs):
            pass

        def retrieve(self, query, kb_ids):
            assert kb_ids == [kb]
            return deepcopy(hits)

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def generate_response(self, query, chunks, mode, conversation_history):
            model_inputs.append(chunks[0]["content"])
            return f"Analysis “{chunks[0]['content']}”"

    _install_guest_chat_fakes(
        monkeypatch,
        llm_client_class=Model,
        retriever_class=Retriever,
        patch_user_resolution=False,
        config_override=SimpleNamespace(
            model="stub",
            available_modes=["expert"],
            max_messages=20,
            max_context_tokens=8000,
            similarity_threshold=0.35,
        ),
    )
    modules = chat._full_chat_modules()
    modules["conversation"] = SimpleNamespace(ConversationManager=ConversationManager)
    monkeypatch.setattr(chat, "_full_chat_modules", lambda: modules)
    monkeypatch.setattr(chat, "_agentic_source_fallback_reason", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        agentic_rag, "chat_agentic_rag", lambda **kwargs: {"evidence": [deepcopy(ready)]}
    )

    def ask(token):
        response = client.post(
            "/api/chat/query",
            headers={"X-Auth-Token": token},
            json={"message": "Where is the kingfisher?", "kb_ids": [kb], "rag_mode": mode},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    signed = ask("reader")
    assert signed["metadata"]["no_results"] is not proven
    assert model_inputs == ([old_text] if proven else [])
    assert ask("")["metadata"]["no_results"]
    if not proven:
        assert not signed["citations"]
        # A normal unversioned result without a known superseded binding remains usable.
        hits[0]["metadata"]["chunk_id"] = "cs_current_without_archive"
        ready["section_id"] = PDF + "#cs_current_without_archive"
        current_text = "A marmot is unique to the replacement text."
        hits[0]["content"] = ready["text_snippet"] = current_text
        assert not ask("reader")["metadata"]["no_results"]
        assert model_inputs == [current_text]
        return
    assert signed["citations"][0]["original_version"] == proof
    assert old_text in signed["response"]
    url = "/api/chat/conversations/" + signed["conversation_id"]

    def history():
        response = client.get(url, headers={"X-Auth-Token": "reader"})
        assert response.status_code == 200, response.text
        assert "quote_spans" not in response.text
        return response.json()["data"]["messages"][-1]

    for _ in range(2):
        saved = history()
        assert saved["citations"][0]["original_version"] == proof
        assert old_text in saved["content"]
    altered = deepcopy(saved)
    for item in (*altered["citations"], *altered["metadata"]["retrieved_blocks"]):
        item["original_version"]["content_version_id"] += 1
    with closing(Storage(site_db)) as storage:
        chat._project_history(storage, [altered], full=True, blocked=set())
        removed_member = deepcopy(saved)
        storage._conn.execute("DELETE FROM rag_kb_files WHERE kb_id=? AND file_url=?", (kb, PDF))
        chat._project_history(storage, [removed_member], full=True, blocked=set())
        storage._conn.rollback()
    assert old_text not in str(removed_member) and not removed_member["citations"]
    assert old_text not in str(altered) and not altered["citations"]
    app.state.assistant_staff_kb_ids = [kb]
    assert history()["content"] == "" and history()["citations"] == []
    app.state.assistant_staff_kb_ids = []
    with closing(Storage(site_db)) as storage:
        storage._conn.execute("DELETE FROM report_chunk_versions")
        storage._conn.commit()
    withdrawn = history()
    assert "Analysis" in withdrawn["content"] and old_text not in str(withdrawn)
    assert not withdrawn["citations"]
    assert ask("reader")["metadata"]["no_results"]
    assert model_inputs == [old_text]


def test_existing_indexes_cite_read_only_and_refuse_ambiguous_historical_version(
    tmp_path, native_replacement=None
):
    import numpy as np

    from ai_actuarial import report_materials as materials
    from ai_actuarial.agentic_rag.ready_data_builder import build_l0, get_builder_source_fingerprint
    from ai_actuarial.agentic_rag.ready_data_tools import search_sections
    from ai_actuarial.api.services.chat import _serialize_citations
    from ai_actuarial.chatbot.retrieval import RAGRetriever
    from ai_actuarial.rag.config import RAGConfig
    from ai_actuarial.rag.kb_index import build_kb_index, resolve_kb_bound_chunks
    from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager
    from ai_actuarial.rag.vector_store import VectorStore
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_issue_238_kb_index_ready import _identity

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site, ready = tmp_path / "hub", tmp_path / "site", tmp_path / "ready"
    site_db = postgres_url_for_path(site / "db")
    raw_page, raw_body = _page(), _pdf(b"known V1")
    text = "A kingfisher lives only in the body."
    checksum = hashlib.sha256(text.encode()).hexdigest()
    page = _ingest(db, root, PAGE, raw_page)
    body = _ingest(db, root, PDF, raw_body, markdown=text)
    _serve(site_db, site, PAGE, raw_page, page, "2026-06-01T12:00:00Z", "Introduction")
    _serve(site_db, site, PDF, raw_body, body, "2026-05-15T12:00:00Z", text)
    storage = Storage(site_db, data_root=site)
    try:
        storage._conn.execute("DELETE FROM report_material_versions")
        profile = storage.create_chunk_profile(
            name="legacy-ready", chunk_size=100, chunk_overlap=10
        )
        chunk = storage.get_or_create_file_chunk_set(
            file_url=PDF, profile_id=profile["profile_id"], markdown_hash=checksum
        )
        storage.replace_global_chunks(
            chunk_set_id=chunk["chunk_set_id"], chunks=[{"content": text, "token_count": 8}]
        )
        [source_chunk] = storage.list_chunks_for_embedding([chunk["chunk_set_id"]])
        identity = _identity()
        config = RAGConfig(embedding_provider="local", data_dir=str(tmp_path / "standard"))
        manager = object.__new__(KnowledgeBaseManager)
        manager.storage, manager.config, manager.embedding_generator = storage, config, None
        manager._ensure_rag_tables()
        kb_id = "legacy-standard"
        manager.create_kb(
            kb_id=kb_id,
            name="Legacy Standard",
            kb_mode="manual",
            chunk_profile_id=profile["profile_id"],
            embedding_provider=identity.provider,
            embedding_model=identity.model,
            embedding_dimension=identity.dimension,
            embedding_identity_key=identity.embedding_identity_key,
        )
        manager.add_files_to_kb(kb_id, [PDF])
        storage.bind_chunk_set_to_kb(
            kb_id=kb_id, file_url=PDF, chunk_set_id=chunk["chunk_set_id"], binding_mode="pin"
        )
        storage.batch_upsert_chunk_embeddings(
            [{"chunk_id": source_chunk["chunk_id"], "vector": [1.0, 0.0, 0.0]}],
            identity=identity.as_dict(),
        )
        storage._conn.commit()
        standard_fingerprint = resolve_kb_bound_chunks(storage, kb_id)[
            "binding_snapshot_fingerprint"
        ]
        standard = build_kb_index(
            storage=storage,
            kb_id=kb_id,
            expected_binding_snapshot_fingerprint=standard_fingerprint,
            embedding_identity_key=identity.embedding_identity_key,
            identity=identity,
            config=config,
        )
        build_l0(site_db, str(ready))

        legacy_kb = "classic-published"
        old_index = None
        if native_replacement is None:
            manager.create_kb(
                kb_id=legacy_kb,
                name="Classic",
                kb_mode="manual",
                embedding_provider="local",
                embedding_model="example",
                embedding_dimension=3,
            )
            old_id = f"{legacy_kb}:{PDF}:0"
            storage._conn.execute(
                "INSERT INTO rag_chunks (chunk_id, kb_id, file_url, chunk_index, content, token_count, created_at) "
                "VALUES (?, ?, ?, 0, ?, 10, ?)",
                (old_id, legacy_kb, PDF, text, "2026-11-01T12:00:00Z"),
            )
            old_path = tmp_path / "standard" / "classic.faiss"
            old_store = VectorStore(dimension=3, config=config, index_path=str(old_path))
            old_store.add_vectors(
                np.array([[1.0, 0.0, 0.0]], dtype="float32"),
                [{"file_url": PDF, "chunk_id": old_id, "content": text, "filename": "primer.pdf"}],
            )
            old_store.save_index()
            storage._conn.execute(
                "UPDATE rag_knowledge_bases SET index_path = ? WHERE kb_id = ?",
                (str(old_path), legacy_kb),
            )
            storage._conn.commit()
            old_index = storage.create_kb_index_version(
                kb_id=legacy_kb,
                embedding_provider="local",
                embedding_model="example",
                embedding_dimension=3,
                index_type="Flat",
                chunk_count=1,
                status="ready",
                artifact_path=str(old_path),
            )

        def published_bytes():
            return {
                path.relative_to(tmp_path): hashlib.sha256(path.read_bytes()).hexdigest()
                for directory in (ready, tmp_path / "standard")
                for path in directory.rglob("*")
                if path.is_file()
            }

        before = published_bytes()
        fingerprint = get_builder_source_fingerprint(db_path=site_db, kb_id=None)
        retriever = object.__new__(RAGRetriever)
        retriever.storage, retriever.kb_manager = storage, manager
        retriever._vector_store_cache, retriever._index_source_cache = {}, {}

        def standard_refs(*, legacy=False):
            hits = retriever._retrieve_from_kb(
                legacy_kb if legacy else kb_id, np.array([1.0, 0.0, 0.0]), 1, 0.9
            )
            [citation], [block] = _serialize_citations(hits)
            expected_index = old_index if legacy else standard
            assert expected_index is not None
            assert hits[0]["metadata"]["index_version_id"] == expected_index["index_version_id"]
            for result in (citation, block):
                assert result["file_url"] == PDF and result["quote"] == text
            return citation, block

        def project_after(cursor):
            return apply_material_projection(
                {
                    "schema_version": 1,
                    "target": "china",
                    "events": materials.material_projection_page(cursor, **opts),
                },
                storage_factory=lambda: Storage(site_db, data_root=site),
            )["material_revision"]

        [oldref] = search_sections("kingfisher", output_dir=ready)
        assert "original_version" not in oldref
        assert all("original_version" not in result for result in standard_refs())
        if native_replacement is None:
            assert all("original_version" not in item for item in standard_refs(legacy=True))
        materials.observe_report_page(
            root,
            _source(PAGE, page),
            {PDF: {"status": "fetched", **_source(PDF, body)}},
            **opts,
            apply=True,
        )
        after = project_after(0)
        [ref] = search_sections("kingfisher", output_dir=ready)
        assert ref["original_version"] == {
            "content_version_id": body["content_version_id"],
            "raw_sha256": body["raw_sha256"],
            "markdown_sha256": checksum,
        }
        assert all(
            result["original_version"] == ref["original_version"] for result in standard_refs()
        )
        # A vector hit using a different complete text cannot borrow the same chunk's provenance.
        store = retriever._get_vector_store(kb_id)
        store.metadata[0]["content"] = "A different section published under the same chunk ID."
        [altered] = retriever._retrieve_from_kb(kb_id, np.array([1.0, 0.0, 0.0]), 1, 0.9)
        assert "original_version" not in altered["metadata"]
        store.metadata[0]["content"] = text
        if native_replacement is None:
            assert all(
                item["original_version"] == ref["original_version"]
                for item in standard_refs(legacy=True)
            )
            classic = retriever._get_vector_store(legacy_kb)
            for field, invalid in (
                ("file_url", PAGE),
                ("chunk_id", f"{legacy_kb}:{PDF}:99"),
                ("content", "Unrelated hit text"),
            ):
                original = classic.metadata[0][field]
                classic.metadata[0][field] = invalid
                [altered] = retriever._retrieve_from_kb(
                    legacy_kb, np.array([1.0, 0.0, 0.0]), 1, 0.9
                )
                assert "original_version" not in altered["metadata"]
                classic.metadata[0][field] = original
            raw_path = site / f'{body["raw_sha256"]}.original'
            raw_path.write_bytes(_pdf(b"not the exact original"))
            assert all("original_version" not in item for item in standard_refs(legacy=True))
            raw_path.write_bytes(raw_body)
            set_markdown = (
                "UPDATE catalog_items SET markdown_content = ?, bilingual_metadata_json = "
                "jsonb_set(bilingual_metadata_json::jsonb, '{hub_enrichment,markdown_sha256}', "
                "to_jsonb(?::text))::text WHERE file_url = ?"
            )
            longer_markdown = f"{text} Another paragraph."
            for markdown, digest in (
                (longer_markdown, checksum),
                (longer_markdown, hashlib.sha256(longer_markdown.encode()).hexdigest()),
            ):
                storage._conn.execute(set_markdown, (markdown, digest, PDF))
                storage._conn.commit()
                assert all("original_version" not in item for item in standard_refs(legacy=True))
            storage._conn.execute(set_markdown, (text, checksum, PDF))
            for cut_from, has_version in (
                ("2026-01-01T12:00:00Z", False),
                ("2026-11-01T12:00:00Z", True),
            ):
                storage._conn.execute(
                    "UPDATE rag_chunks SET created_at = ? WHERE chunk_id = ?", (cut_from, old_id)
                )
                storage._conn.commit()
                assert all(
                    ("original_version" in item) is has_version
                    for item in standard_refs(legacy=True)
                )
            assert all(
                item["original_version"] == ref["original_version"]
                for item in standard_refs(legacy=True)
            )
        if native_replacement is not None:
            from unittest.mock import patch

            from ai_actuarial import capacity
            from ai_actuarial.local_collection_target_worker import _normalize_item, _write_item
            from tests.test_local_collection_target_worker import _item

            if not native_replacement:
                storage._conn.execute(
                    "UPDATE report_material_binding_evidence SET multiple_versions = TRUE WHERE url = ?",
                    (PDF,),
                )
                storage._conn.commit()
                [ambiguous] = search_sections("kingfisher", output_dir=ready)
                assert "original_version" not in ambiguous
            new_raw, new_text = (
                _pdf(b"replacement original"),
                "A marmot is unique to the replacement text.",
            )
            replacement = _ingest(db, root, PDF, new_raw, markdown=new_text)
            materials.observe_report_page(
                root,
                _source(PAGE, page),
                {PDF: {"status": "fetched", **_source(PDF, replacement)}},
                **opts,
                apply=True,
            )
            target = _normalize_item(
                _item(PDF, new_raw, new_text, version=replacement["content_version_id"]),
                "china",
                ["AI", "Pricing", "Other"],
            )
            with patch.object(capacity, "ensure_capacity", lambda **_: None):
                ack, needs_chunks = _write_item(storage, None, target, site, [])
            assert needs_chunks and ack["status"] == "written"
            project_after(after)
            current = storage.get_file_with_catalog(PDF)
            assert (current["sha256"], current["markdown_content"]) == (
                replacement["raw_sha256"],
                new_text,
            )
            assert ack["content_version_id"] == replacement["content_version_id"]
            for original, contents in ((body, text), (replacement, new_text)):
                assert (
                    materials.read_report_artifact(
                        root, original["content_version_id"], original["raw_sha256"], **opts
                    )["markdown"]
                    == contents
                )
            [historical] = search_sections("kingfisher", output_dir=ready)
            expected = ref["original_version"] if native_replacement else None
            assert [
                result.get("original_version") for result in (historical, *standard_refs())
            ] == [expected] * 3
            frozen = storage._conn.execute(
                "SELECT payload FROM report_chunk_versions WHERE chunk_set_id = ?",
                (chunk["chunk_set_id"],),
            ).fetchone()
            assert (frozen[0] if frozen else None) == expected
            pinned = retriever._retrieve_from_kb(kb_id, np.array([1.0, 0.0, 0.0]), 1, 0.9)
            store.metadata[0]["content"] = "A different section after the original was replaced."
            [altered] = retriever._retrieve_from_kb(kb_id, np.array([1.0, 0.0, 0.0]), 1, 0.9)
            assert "original_version" not in altered["metadata"]
            assert (
                resolve_kb_bound_chunks(storage, kb_id)["binding_snapshot_fingerprint"]
                == standard_fingerprint
            )
            assert published_bytes() == before
            return site_db, pinned, historical, text, expected
        v2 = _ingest(db, root, PDF, _pdf(b"different V2 with the same Markdown"), markdown=text)
        materials.observe_report_page(
            root,
            _source(PAGE, page),
            {PDF: {"status": "fetched", **_source(PDF, v2)}},
            **opts,
            apply=True,
        )
        project_after(after)
        [uncertain] = search_sections("kingfisher", output_dir=ready)
        assert "original_version" not in uncertain
        assert all("original_version" not in result for result in standard_refs())
        assert all("original_version" not in result for result in standard_refs(legacy=True))
        assert get_builder_source_fingerprint(db_path=site_db, kb_id=None) == fingerprint
        assert (
            resolve_kb_bound_chunks(storage, kb_id)["binding_snapshot_fingerprint"]
            == standard_fingerprint
        )
        assert published_bytes() == before
        assert (
            storage._conn.execute("SELECT COUNT(*) FROM report_chunk_versions").fetchone()[0] == 0
        )
    finally:
        storage.close()


@pytest.mark.parametrize("wrong_side", [False, True])
def test_local_identity_conflict_excludes_its_date_and_recovers_only_with_exact_original(
    tmp_path, monkeypatch, wrong_side
):
    from contextlib import closing
    from pathlib import Path

    from ai_actuarial import capacity
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.local_collection_target_worker import _normalize_item, _write_item
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_local_collection_target_worker import _item

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)
    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    intro_time, body_time = "2026-12-01T12:00:00Z", "2026-05-15T12:00:00Z"
    intro_raw, pdf, text = _page(), _pdf(b"exact body"), "Known body Markdown"
    intro = _ingest(db, root, PAGE, intro_raw)
    body = _ingest(db, root, PDF, pdf, markdown=text)
    version = body["content_version_id"]
    _serve(site_db, site, PAGE, intro_raw, intro, intro_time, "Introduction")

    def write(identity, raw=pdf, url=PDF):
        item = _normalize_item(
            _item(url, raw, text, version=identity), "china", ["AI", "Pricing", "Other"]
        )
        with closing(Storage(site_db, data_root=site)) as storage:
            return _write_item(storage, None, item, site, [])[0]

    def project(events):
        return apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site),
        )

    def original():
        with closing(Storage(site_db, data_root=site)) as storage:
            return storage.get_file_with_catalog(PDF)

    def by_url(view="materials"):
        rows = list_files(db_path=site_db, query=parse_file_list_query({"view": view}))
        return {row["url"]: row for row in rows["files"]}

    _serve(site_db, site, PDF, pdf, body, body_time, text)
    with closing(Storage(site_db, data_root=site)) as storage:
        if wrong_side:
            storage._conn.execute(
                "UPDATE report_material_versions SET version_id = 99977 WHERE url = ?", (PDF,)
            )
        storage._conn.execute(
            "UPDATE catalog_items SET bilingual_metadata_json = ? WHERE file_url = ?",
            ('{"hub_enrichment":{"content_version_id":99977}}', PDF),
        )
    if wrong_side:
        with pytest.raises(ValueError, match="conflicting Hub version"):
            write(version)
        assert original()["bilingual_metadata"]["hub_enrichment"]["content_version_id"] == 99977
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    events = materials.material_projection_page(0, **opts)
    assert project(events)["conflicts"][0]["observed_version"] == "99977"
    assert get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["status"] == "pending"
    assert by_url()[PAGE]["material_first_seen"] == intro_time
    assert by_url("files")[PDF]["first_seen"] == body_time

    if wrong_side:
        local = Path(original()["local_path"])
        local.write_bytes(b"corrupt old local copy")
        with pytest.raises(ValueError, match="conflicting Hub version"):
            write(version)
        assert original()["bilingual_metadata"]["hub_enrichment"]["content_version_id"] == 99977
        local.write_bytes(pdf)

    with pytest.raises(ValueError, match="Hub version"):
        write(version, _pdf(b"different raw original"))
    with pytest.raises(ValueError, match="Hub version"):
        write(version, url=PDF + "?different-url")
    assert original()["sha256"] == body["raw_sha256"]
    ack = write(version)
    assert ack["status"] == "written" and ack["metadata_only"]
    assert project([]) == {"schema_version": 1, "target": "china", "material_revision": 1}
    assert project(events)["material_revision"] == 1
    assert project([]).get("conflicts") is None
    assert get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["url"] == PDF
    assert original()["first_seen"] == body_time and original()["markdown_content"] == text
    assert by_url()[PDF]["material_first_seen"] == (intro_time if wrong_side else body_time)
    assert write(version)["status"] == "already_current"
    if wrong_side:
        assert materials.observe_report_page(
            root,
            _source(PAGE, intro),
            {PDF: {"status": "fetched", **_source(PDF, body), "provenance": "new exact receipt"}},
            **opts,
            apply=True,
        )["changed"]
        assert project(materials.material_projection_page(1, **opts))["material_revision"] == 2
        assert by_url()[PDF]["material_first_seen"] == intro_time
        revised_raw = _pdf(b"verified V2 with the same Markdown")
        revised = _ingest(db, root, PDF, revised_raw, markdown=text)
        assert write(revised["content_version_id"], revised_raw)["status"] == "written"
        assert by_url()[PAGE]["material_first_seen"] == intro_time


def test_native_original_can_arrive_after_conflicting_local_claim(tmp_path, monkeypatch):
    from contextlib import closing

    from ai_actuarial import capacity
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.local_collection_target_worker import _normalize_item, _write_item
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_local_collection_target_worker import _item

    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)
    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    intro_bytes, body_bytes = _page(), _pdf(b"true original")
    intro = _ingest(db, root, PAGE, intro_bytes)
    body = _ingest(db, root, PDF, body_bytes)
    wrong_url, wrong_bytes = PDF.replace("primer", "unrelated"), _pdf(b"wrong identity")
    _serve(site_db, site, PAGE, intro_bytes, intro, "2026-12-01T12:00:00Z", "Introduction")
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )

    def write(url, raw):
        item = _normalize_item(
            _item(url, raw, "original Markdown", version=body["content_version_id"]),
            "china",
            ["AI", "Pricing", "Other"],
        )
        with closing(Storage(site_db, data_root=site)) as storage:
            ack, _ = _write_item(storage, None, item, site, [])
        assert ack["status"] == "written"

    def project(events):
        return apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site),
        )

    write(wrong_url, wrong_bytes)
    assert (
        project(materials.material_projection_page(0, **opts))["conflicts"][0]["observed_url"]
        == wrong_url
    )
    assert get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["status"] == "pending"
    write(PDF, body_bytes)
    assert project([]) == {"schema_version": 1, "target": "china", "material_revision": 1}
    rows = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))
    assert {row["url"] for row in rows["files"]} == {PDF, wrong_url}
    assert get_file_detail(db_path=site_db, url=PAGE)["material_links"][0]["url"] == PDF
    assert get_file_detail(db_path=site_db, url=wrong_url).get("material_links") is None
    with closing(Storage(site_db, data_root=site)) as storage:
        independent = storage.get_file_with_catalog(wrong_url)
        assert independent["sha256"] == hashlib.sha256(wrong_bytes).hexdigest()
        assert independent["markdown_content"] == "original Markdown"


@pytest.mark.parametrize("wrong_field", ["url", "sha", "version"])
def test_published_citations_reject_projected_identity_conflicts(
    tmp_path, monkeypatch, wrong_field
):
    from contextlib import closing
    from pathlib import Path

    import numpy as np

    from ai_actuarial import capacity
    from ai_actuarial import report_materials as materials
    from ai_actuarial.agentic_rag import ready_data_tools as ready_tools
    from ai_actuarial.agentic_rag.ready_data_builder import build_l0
    from ai_actuarial.api.services.chat import _serialize_agentic_evidence, _serialize_citations
    from ai_actuarial.chatbot.retrieval import RAGRetriever
    from ai_actuarial.local_collection_target_worker import _normalize_item, _write_item
    from ai_actuarial.rag.config import RAGConfig
    from ai_actuarial.rag.kb_index import build_kb_index, resolve_kb_bound_chunks
    from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager
    from ai_actuarial.report_material_site import apply_material_projection, read_chunk_versions
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path
    from tests.test_issue_238_kb_index_ready import _identity
    from tests.test_local_collection_target_worker import _item

    root, site = tmp_path / "hub", tmp_path / "site"
    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    site_db = postgres_url_for_path(site / "db")
    intro_raw, true_raw = _page(), _pdf(b"correct report bytes")
    intro = _ingest(db, root, PAGE, intro_raw)
    body = _ingest(db, root, PDF, true_raw, markdown="Official body")
    _serve(site_db, site, PAGE, intro_raw, intro, "2026-12-01T12:00:00Z", "Intro")
    version = body["content_version_id"]
    url = PDF.replace("primer", "unrelated") if wrong_field == "url" else PDF
    raw = _pdf(b"unrelated original preserved separately") if wrong_field == "sha" else true_raw
    claim_id = version + 100000 if wrong_field == "version" else version
    text = "An isolated kingfisher phrase belongs to the native citation."
    checksum = hashlib.sha256(text.encode()).hexdigest()
    sha = hashlib.sha256(raw).hexdigest()
    initial_proof = {"content_version_id": claim_id, "raw_sha256": sha, "markdown_sha256": checksum}
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)

    with closing(Storage(site_db, data_root=site)) as storage:

        def write(file_url, data, markdown, version_id):
            normalized = _normalize_item(
                _item(file_url, data, markdown, version=version_id),
                "china",
                ["AI", "Pricing", "Other"],
            )
            assert _write_item(storage, None, normalized, site, [])[0]["status"] == "written"

        write(url, raw, text, claim_id)
        archived_path = Path(storage.get_file_with_catalog(url)["local_path"])
        profile = storage.create_chunk_profile(name="review", chunk_size=100, chunk_overlap=10)
        chunk = storage.get_or_create_file_chunk_set(
            file_url=url, profile_id=profile["profile_id"], markdown_hash=checksum
        )
        storage.replace_global_chunks(
            chunk_set_id=chunk["chunk_set_id"], chunks=[{"content": text, "token_count": 9}]
        )
        [source] = storage.list_chunks_for_embedding([chunk["chunk_set_id"]])
        chunk_id = source["chunk_id"]
        exact = (url, chunk_id, text)
        identity = _identity()
        standard_dir, ready = tmp_path / "standard", tmp_path / "ready"
        config = RAGConfig(embedding_provider="local", data_dir=str(standard_dir))
        manager = object.__new__(KnowledgeBaseManager)
        manager.storage, manager.config, manager.embedding_generator = storage, config, None
        manager._ensure_rag_tables()
        kb_id = "published-standard"
        manager.create_kb(
            kb_id=kb_id,
            name="Standard citation",
            kb_mode="manual",
            chunk_profile_id=profile["profile_id"],
            embedding_provider=identity.provider,
            embedding_model=identity.model,
            embedding_dimension=identity.dimension,
            embedding_identity_key=identity.embedding_identity_key,
        )
        manager.add_files_to_kb(kb_id, [url])
        storage.bind_chunk_set_to_kb(
            kb_id=kb_id, file_url=url, chunk_set_id=chunk["chunk_set_id"], binding_mode="pin"
        )
        storage.batch_upsert_chunk_embeddings(
            [{"chunk_id": chunk_id, "vector": [1.0, 0.0, 0.0]}], identity=identity.as_dict()
        )
        legacy_id = f"{kb_id}:{url}:0"
        storage._conn.execute(
            "INSERT INTO rag_chunks (chunk_id, kb_id, file_url, chunk_index, content, token_count, created_at) "
            "VALUES (?, ?, ?, 0, ?, 9, ?)",
            (legacy_id, kb_id, url, text, "2026-12-01T12:00:00Z"),
        )
        storage._conn.commit()
        fingerprint = resolve_kb_bound_chunks(storage, kb_id)["binding_snapshot_fingerprint"]
        build_kb_index(
            storage=storage,
            kb_id=kb_id,
            expected_binding_snapshot_fingerprint=fingerprint,
            embedding_identity_key=identity.embedding_identity_key,
            identity=identity,
            config=config,
        )
        build_l0(site_db, str(ready), profile="regulation" if wrong_field == "sha" else "general")

        def hashes():
            return {
                path.relative_to(tmp_path): hashlib.sha256(path.read_bytes()).hexdigest()
                for directory in (standard_dir, ready)
                for path in directory.rglob("*")
                if path.is_file()
            }

        published = hashes()
        retriever = object.__new__(RAGRetriever)
        retriever.storage, retriever.kb_manager = storage, manager
        retriever._vector_store_cache, retriever._index_source_cache = {}, {}
        vector_store = retriever._get_vector_store(kb_id)

        def standard():
            return retriever._retrieve_from_kb(kb_id, np.array([1.0, 0.0, 0.0]), 1, 0.9)

        def citations():
            (hit,) = standard()
            (ready_hit,) = ready_tools.search_sections("kingfisher", output_dir=ready)
            assert (hit["metadata"]["file_url"], hit["content"]) == (url, text)
            assert (ready_hit["file_url"], ready_hit["text_snippet"]) == (url, text)
            standard_citations, standard_blocks = _serialize_citations([hit])
            ready_citations, ready_blocks = _serialize_agentic_evidence([ready_hit], kb_id=kb_id)
            version_facts = [
                row.get("original_version")
                for row in [*standard_citations, *standard_blocks, *ready_citations, *ready_blocks]
            ]
            vector_store.metadata[0]["chunk_id"] = legacy_id
            try:
                legacy_version = standard()[0]["metadata"].get("original_version")
            finally:
                vector_store.metadata[0]["chunk_id"] = chunk_id
            return version_facts + [
                legacy_version,
                read_chunk_versions(site_db, [exact]).get(exact),
            ]

        assert citations() == [initial_proof] * 6
        if wrong_field == "url":
            ready_data = ready_tools._load_ready_data(ready)
            [saved_section] = ready_data["sections"]
            for vector_edit, ready_edit in (
                (
                    {"content": "A different kingfisher fragment."},
                    {"text": "A different kingfisher fragment."},
                ),
                ({"file_url": PAGE}, {"file_url": PAGE}),
                (
                    {"original_version": {**initial_proof, "raw_sha256": "b" * 64}},
                    {"original_version": {**initial_proof, "raw_sha256": "b" * 64}},
                ),
            ):
                with monkeypatch.context() as modified:
                    for field, value in vector_edit.items():
                        modified.setitem(vector_store.metadata[0], field, value)
                    modified.setattr(
                        ready_tools,
                        "_load_ready_data",
                        lambda _: {**ready_data, "sections": [{**saved_section, **ready_edit}]},
                    )
                    [changed_vector] = standard()
                    [changed_ready] = ready_tools.search_sections("kingfisher", output_dir=ready)
                    assert "original_version" not in changed_vector["metadata"]
                    assert "original_version" not in changed_ready
            assert citations() == [initial_proof] * 6
        materials.observe_report_page(
            root,
            _source(PAGE, intro),
            {PDF: {"status": "fetched", **_source(PDF, body)}},
            **opts,
            apply=True,
        )
        events = materials.material_projection_page(0, **opts)

        def project(events):
            return apply_material_projection(
                {"schema_version": 1, "target": "china", "events": events},
                storage_factory=lambda: Storage(site_db, data_root=site),
            )

        conflict = project(events)
        assert conflict["conflicts"][0]["reason"] == "local_version_conflict"
        active = citations()
        write(PDF, true_raw, "Official body", version)
        assert not project(events).get("conflicts")
        fixed = citations()
        assert active == fixed == [None] * 6
        assert hashes() == published
        assert (
            resolve_kb_bound_chunks(storage, kb_id)["binding_snapshot_fingerprint"] == fingerprint
        )
        assert archived_path.read_bytes() == raw
        current = storage.get_file_with_catalog(PDF)
        assert (current["sha256"], current["markdown_content"]) == (
            body["raw_sha256"],
            "Official body",
        )
        correct = storage.get_or_create_file_chunk_set(
            file_url=PDF,
            profile_id=profile["profile_id"],
            markdown_hash=hashlib.sha256(b"Official body").hexdigest(),
        )
        storage.replace_global_chunks(
            chunk_set_id=correct["chunk_set_id"],
            chunks=[{"content": "Official body", "token_count": 2}],
        )
        [correct_chunk] = storage.list_chunks_for_embedding([correct["chunk_set_id"]])
        key = (PDF, correct_chunk["chunk_id"], "Official body")
        assert read_chunk_versions(site_db, [key])[key]["content_version_id"] == version
        assert not read_chunk_versions(
            site_db,
            [
                (PDF, correct_chunk["chunk_id"], "Wrong text"),
                (PAGE, correct_chunk["chunk_id"], key[2]),
            ],
        )


@pytest.mark.parametrize("placement", ["relative", "fallback", "missing", "wrong_bytes", "outside"])
def test_material_original_uses_preview_path_and_checks_sha(tmp_path, monkeypatch, placement):
    from contextlib import closing
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.routers.files_write import router as files_router
    from ai_actuarial.api.routers.read import router as read_router
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.shared_auth import hash_token
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    root, site = tmp_path / "hub", tmp_path / "site"
    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    site_db = postgres_url_for_path(site / "db")
    html, raw = _page(), _pdf(b"exact archived report")
    intro, body = _ingest(db, root, PAGE, html), _ingest(db, root, PDF, raw)
    dates = ("2026-05-15T12:00:00Z", "2026-12-01T12:00:00Z")
    _serve(site_db, site, PAGE, html, intro, dates[1], "Introduction only")
    _serve(site_db, site, PDF, raw, body, dates[0], "Body only", version=False)
    local_config = tmp_path / "sites.yaml"
    local_config.write_text("paths:\n  download_dir: data/archive/files\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(local_config))
    monkeypatch.setenv("DATA_DIR", str(site))
    download_dir = site / "archive" / "files"
    download_dir.mkdir(parents=True)
    physical = download_dir / "primer.pdf"
    relative = "primer.pdf" if placement == "fallback" else "files/primer.pdf"
    if placement == "outside":
        physical = site / "outside.pdf"
        relative = str(physical)
    if placement != "missing":
        physical.write_bytes(_pdf(b"other PDF") if placement == "wrong_bytes" else raw)
    with closing(Storage(site_db, data_root=site)) as storage:
        storage.upsert_auth_token_by_hash(
            subject="reader",
            group_name="registered",
            token_hash=hash_token("material-fixture"),
            is_active=True,
        )
        Path(storage.get_file_with_catalog(PDF)["local_path"]).unlink()
        storage._conn.execute(
            "UPDATE files SET local_path = ?, original_filename = 'primer.pdf' WHERE url = ?",
            (relative, PDF),
        )
        storage._conn.commit()
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **opts,
        apply=True,
    )
    projection = apply_material_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": materials.material_projection_page(0, **opts),
        },
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    app = FastAPI()
    app.include_router(read_router, prefix="/api")
    app.include_router(files_router, prefix="/api")
    app.state.db_path = site_db
    with TestClient(app, headers={"X-Auth-Token": "material-fixture"}) as client:
        preview = client.get("/api/rag/files/preview/raw", params={"file_url": PDF})
        assert preview.status_code == {"missing": 404, "outside": 403}.get(placement, 200)
        result = client.get("/api/files", params={"view": "materials"}).json()
        detail = client.get("/api/files/detail", params={"url": PAGE}).json()["file"]
        assert client.get("/api/files").json()["total"] == 2
    readable = placement in {"relative", "fallback"}
    [entry] = result["files"]
    assert (entry["url"], entry["material_first_seen"]) == (
        (PDF, dates[0]) if readable else (PAGE, dates[1])
    )
    [link] = detail["material_links"]
    assert (link["status"], link["url"]) == (
        ("confirmed", PDF) if readable else ("unavailable", None)
    )
    assert bool(projection.get("pending_bindings")) is not readable
    if readable:
        assert preview.content == raw
    with closing(Storage(site_db, data_root=site)) as storage:
        assert storage.get_file_with_catalog(PDF)["first_seen"] == dates[0]


@pytest.mark.parametrize(
    ("pdf_tag", "anchor_tag", "source_language", "expected_language", "role", "status"),
    [
        ("es-ES", None, True, "es", "translation", "confirmed"),
        ("en-US", None, True, "en", "primary", "confirmed"),
        ("es-ES", "en-GB", True, "es", "unclassified", "pending"),
        ("en-US", "es", True, "en", "unclassified", "pending"),
        ("es-ES", "es", True, "es", "translation", "confirmed"),
        (None, None, False, "", "primary", "confirmed"),
    ],
)
def test_pdf_catalog_language_guides_roles_without_guessing(
    tmp_path, pdf_tag, anchor_tag, source_language, expected_language, role, status
):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    raw = _pdf(b"exact same report title", language=pdf_tag)
    page_raw = _page(links=[(PDF, TITLE)])
    if anchor_tag:
        page_raw = page_raw.replace(b"<a href=", f'<a hreflang="{anchor_tag}" href='.encode())
    if not source_language:
        page_raw = page_raw.replace(b' lang="en"', b"")
    page = _ingest(db, tmp_path, PAGE, page_raw)
    body = _ingest(db, tmp_path, PDF, raw)
    source = _source(PAGE, page)
    fetches = {PDF: {"status": "fetched", **_source(PDF, body)}}
    preview = materials.observe_report_page(tmp_path, source, fetches, **opts)
    applied = materials.observe_report_page(tmp_path, source, fetches, **opts, apply=True)
    assert preview["links"] == applied["links"]
    [edge] = applied["links"]
    assert (edge["language"], edge["role"], edge["status"]) == (expected_language, role, status)
    if status == "pending":
        assert edge["reason"] == "language_conflict"
        assert edge["anchor_language"] == anchor_tag.partition("-")[0]
    assert edge["target_version_id"] == body["content_version_id"]
    assert edge["target_sha256"] == body["raw_sha256"]
    assert edge.get("pdf_language") == (expected_language if pdf_tag else None)
    [event] = materials.material_projection_page(0, **opts)
    assert len(event["members"]) == (2 if role == "primary" else 0)
    assert not materials.observe_report_page(tmp_path, source, fetches, **opts, apply=True)[
        "changed"
    ]


@pytest.mark.parametrize("other_version", [True, False])
def test_replaced_legacy_version_date_requires_exact_unambiguous_evidence(tmp_path, other_version):
    from contextlib import closing

    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    root, site = tmp_path / "hub", tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    intro_bytes, v2_bytes, v3_bytes = _page(), _pdf(b"second edition"), _pdf(b"third edition")
    if other_version:
        _ingest(db, root, PDF, _pdf(b"first edition"))
    v2 = _ingest(db, root, PDF, v2_bytes)
    intro = _ingest(db, root, PAGE, intro_bytes)
    _serve(site_db, site, PAGE, intro_bytes, intro, "2026-12-01T12:00:00Z", "Introduction")
    legacy_date = "2026-05-15T12:00:00Z"
    _serve(site_db, site, PDF, v2_bytes, v2, legacy_date, "Second edition")
    with closing(Storage(site_db, data_root=site)) as storage:
        # A metadata-only acknowledgement recorded the exact identity before projection, with no date.
        storage._conn.execute(
            "UPDATE report_material_versions SET first_seen = NULL WHERE url = ?", (PDF,)
        )
    materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, v2)}},
        **opts,
        apply=True,
    )
    events = materials.material_projection_page(0, **opts)
    v3 = _ingest(db, root, PDF, v3_bytes)
    _serve(site_db, site, PDF, v3_bytes, v3, legacy_date, "Third edition")
    assert (
        apply_material_projection(
            {"schema_version": 1, "target": "china", "events": events},
            storage_factory=lambda: Storage(site_db, data_root=site),
        )["material_revision"]
        == 1
    )
    rows = list_files(db_path=site_db, query=parse_file_list_query({"view": "materials"}))
    assert next(row for row in rows["files"] if row["url"] == PAGE)["material_first_seen"] == (
        "2026-12-01T12:00:00Z" if other_version else legacy_date
    )
    with closing(Storage(site_db, data_root=site)) as storage:
        assert storage._conn.execute(
            "SELECT version_id, first_seen FROM report_material_versions WHERE url = ? AND sha256 = ?",
            (PDF, v2["raw_sha256"]),
        ).fetchone() == [v2["content_version_id"], None if other_version else legacy_date]


@pytest.mark.parametrize(
    ("history", "overseas_clock"),
    [
        ("shared", "same"),
        ("unshared", "same"),
        ("no_blob", "same"),
        ("shared", "imported"),
        ("shared", "equivalent_offset"),
        ("shared", "later_microsecond"),
        ("unshared", "missing"),
        ("unshared", "invalid"),
    ],
)
@pytest.mark.parametrize("replace_before_sync", [False, True])
def test_migrated_sites_require_url_local_evidence_of_the_version_date(
    tmp_path, monkeypatch, history, overseas_clock, replace_before_sync
):
    from contextlib import closing

    from ai_actuarial import postgres
    from ai_actuarial import report_materials as materials
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import uninitialized_postgres_url_for_path

    hub_db = _database(tmp_path, "hub-db")
    root = tmp_path / "hub"
    options = {"database_url": hub_db, "schema": _schema(hub_db)}
    hub.apply_content_hub_schema(hub_db, schema=options["schema"])
    first, current, later = (
        _pdf(b"only the old official URL had this original"),
        _pdf(b"new exact official original"),
        _pdf(b"new unrelated version before the projection"),
    )
    mirror = PDF.replace("primer.pdf", "mirror.pdf")
    intro_raw = _page()
    intro = _ingest(hub_db, root, PAGE, intro_raw)
    body = _ingest(hub_db, root, PDF, current)
    _ingest(hub_db, root, mirror, current)
    relation = materials.observe_report_page(
        root,
        _source(PAGE, intro),
        {PDF: {"status": "fetched", **_source(PDF, body)}},
        **options,
        apply=True,
    )
    assert relation["links"][0]["status"] == "confirmed"
    assert relation["links"][0]["target_multiple_versions"] is False
    events = materials.material_projection_page(0, **options)

    config = tmp_path / "sites.yaml"
    config.write_text("paths:\n  download_dir: data/files\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(config))
    intro_date = "2026-12-01T12:00:00Z"

    def put(storage, url, raw, date, *, blob=True):
        digest = hashlib.sha256(raw).hexdigest()
        path = storage.data_root / "files" / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        mime = "text/html" if url == PAGE else "application/pdf"
        with monkeypatch.context() as clock:
            clock.setattr(storage, "now", lambda: date)
            if blob:
                storage.upsert_blob(digest, str(path), len(raw), mime)
            storage.upsert_file(
                url,
                digest,
                TITLE,
                "soa",
                PAGE,
                path.name,
                str(path),
                len(raw),
                mime,
                None,
                None,
                None,
            )

    overseas_first_seen = "2026-10-16T07:58:53.250729+08:00"
    overseas_last_seen = {
        "same": overseas_first_seen,
        "imported": "2026-05-16T00:45:05.655005+00:00",
        "equivalent_offset": "2026-10-15T23:58:53.250729+00:00",
        "later_microsecond": "2026-10-16T07:58:53.250730+08:00",
        "missing": None,
        "invalid": "unknown crawl time",
    }[overseas_clock]
    for target, original_date in (
        ("china", "2026-05-01T12:00:00Z"),
        ("overseas", overseas_first_seen),
    ):
        site = tmp_path / target
        site_db = uninitialized_postgres_url_for_path(site / "db")
        with monkeypatch.context() as old_release:
            old_release.setattr(postgres, "POSTGRES_SCHEMA_VERSION", 8)
            with closing(Storage(site_db, data_root=site)) as storage:
                if target == "overseas" or history == "shared":
                    put(storage, mirror, current, "2026-04-01T12:00:00Z")
                if target == "china":
                    put(storage, PDF, first, original_date, blob=history != "no_blob")
                    put(storage, PDF, current, "2026-10-01T12:00:00Z", blob=history != "no_blob")
                else:
                    put(storage, PDF, current, original_date)
                    if overseas_clock == "later_microsecond":
                        put(storage, PDF, current, overseas_last_seen)
                    else:
                        storage._conn.execute(
                            "UPDATE files SET last_seen = ? WHERE url = ?",
                            (overseas_last_seen, PDF),
                        )
                    assert storage.get_file_by_url(PDF)["last_seen"] == overseas_last_seen
                put(storage, PAGE, intro_raw, intro_date, blob=False)
                assert not storage._conn.table_exists("report_material_url_changes")
                assert storage.get_file_by_url(PDF)["first_seen"] == original_date

        postgres.initialize_postgresql_schema(site_db)
        with closing(Storage(site_db, data_root=site)) as storage:
            if replace_before_sync:
                storage.upsert_catalog_item(
                    {
                        "url": PDF,
                        "sha256": body["raw_sha256"],
                        "category": "AI",
                        "bilingual_metadata": {
                            "hub_enrichment": {"content_version_id": body["content_version_id"]},
                        },
                    }
                )
                put(storage, PDF, later, "2026-12-02T12:00:00Z")
            for _ in range(2):
                state = apply_material_projection(
                    {"schema_version": 1, "target": target, "events": events},
                    storage_factory=lambda: Storage(site_db, data_root=site),
                )
                assert state["material_revision"] == 1 and not state.get("conflicts")
            assert storage.get_file_by_url(PDF)["first_seen"] == original_date
            assert (site / "files" / body["raw_sha256"]).read_bytes() == current
            date = (
                original_date
                if target == "overseas"
                and overseas_clock in {"same", "imported", "equivalent_offset"}
                else None
            )
            assert storage._conn.execute(
                "SELECT version_id, first_seen FROM report_material_versions WHERE url = ? AND sha256 = ?",
                (PDF, body["raw_sha256"]),
            ).fetchone() == [body["content_version_id"], date]
            visible, _ = storage.query_files_with_catalog(material_view=True)
            representative = PAGE if replace_before_sync else PDF
            assert next(row for row in visible if row["url"] == representative)[
                "material_first_seen"
            ] == (date or intro_date)


def test_pdf_title_ranking_keeps_distinct_versions_and_rejects_other_years():
    from ai_actuarial import report_materials as materials

    matches = materials._rank_pdf_titles(
        TITLE + " 2026",
        [
            {"version_id": 3, "title": TITLE + " 2025"},
            {"version_id": 2, "title": TITLE + " 2026 (PDF)"},
            {"version_id": 1, "title": TITLE.upper() + " - 2026"},
            {"version_id": 1, "title": TITLE + " 2026 PDF"},
            {"version_id": 4, "title": "Insurance Pricing 2026"},
        ],
    )
    assert [row["version_id"] for row in matches] == [1, 2]
    assert matches[0]["score"] == 1 > matches[1]["score"]


@pytest.mark.parametrize("conflicting", [False, True], ids=["no-links", "conflicting-pdfs"])
def test_page_without_confirmed_body_suggests_verified_publisher_pdfs(tmp_path, conflicting):
    from ai_actuarial import report_materials as materials

    root = tmp_path / "hub"
    db = _database(tmp_path, "hub-db")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    alternate = "https://www.soa.org/research/primer-revision.pdf"
    links = [(PDF, TITLE), (alternate, TITLE)] if conflicting else []
    page = _ingest(db, root, PAGE, _page(links=links))
    source = _source(PAGE, page)
    pdf = _ingest(db, root, PDF, _pdf(b"original"), title=TITLE + " (PDF)")
    expected = {pdf["content_version_id"]}
    fetches = {}
    if conflicting:
        revision = _ingest(db, root, alternate, _pdf(b"revision"), title=TITLE + " (PDF)")
        expected.add(revision["content_version_id"])
        fetches = {
            url: {"status": "fetched", **_source(url, receipt)}
            for url, receipt in ((PDF, pdf), (alternate, revision))
        }
    _ingest(db, root, "https://other.example/report.pdf", _pdf(b"wrong publisher"))
    _ingest(db, root, "https://www.soa.org/returns-html", _page(links=[]))
    with hub._connect(db) as conn, conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO canonical_sources VALUES ('soa','SOA','SOA','active',NULL,'{}')"
        )
        cursor.execute(
            "INSERT INTO source_aliases VALUES ('www.soa.org','hostname','soa','verified','{}')"
        )
    cache = {}
    for finished in (False, True):
        result = materials.observe_report_page(
            root,
            source,
            fetches,
            live=True,
            capture_finished=finished,
            pdf_title_cache=cache,
            report_rules={materials.SOA_LINKED_TITLE_RULE: "enabled"},
            **opts,
        )
        assert "linked_pdf_suggestions" not in result
        if conflicting:
            assert {edge["target_version_id"] for edge in result["links"]} == expected
            assert {(edge["role"], edge["status"], edge["reason"]) for edge in result["links"]} == {
                ("unclassified", "pending", "conflicting_primary_version")
            }
        else:
            assert not result["links"]
        assert result["changed"] == (conflicting and not finished)
        suggestions = result["pdf_suggestions"]
        assert {candidate["version_id"] for candidate in suggestions} == expected
        assert all(
            candidate["source_key"] == "soa" and candidate["score"] < 1 for candidate in suggestions
        )
    if conflicting:
        [event] = materials.material_projection_page(0, **opts)
        assert not event["members"] and not event["aliases"]
    with hub._connect(db) as conn, conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO source_projection (url, raw_sha256, source_key) VALUES (%s, %s, NULL)",
            (PDF, pdf["raw_sha256"]),
        )
    suggestions = materials.observe_report_page(root, source, fetches, live=True, **opts)[
        "pdf_suggestions"
    ]
    assert {candidate["version_id"] for candidate in suggestions} == expected - {
        pdf["content_version_id"]
    }


def _soa_rule_page(
    *, ordinary="", after_cards="", card_files=("report.pdf",), report_path="2026/replay"
):
    page = f"https://www.soa.org/resources/research-reports/{report_path}/"
    pdf_root = "/globalassets/assets/files/resources/research-report/2026/"
    paragraphs = (
        "The research estimates realistic outcomes using a range of assumptions.",
        "The results explain which modeling decisions affect the conclusions.",
    )
    aria = {"pdf": "Open PDF Document", "xlsx": "Open Excel Document"}
    cards = []
    for filename in card_files:
        aria_label = aria.get(filename.rsplit(".", 1)[-1])
        attribute = f' aria-label="{aria_label}"' if aria_label else ""
        cards.append(
            f'<div role="listitem"><a role="button"{attribute} '
            f'class="soa-individualcontent-downloads-item" href="{pdf_root}{filename}">'
            f'<h6 class="soa-individualcontent-downloads-itemtitle">{TITLE}</h6></a></div>'
        )
    raw = (
        f'<html lang="en"><head><link rel="canonical" href="{page}"></head><body>'
        '<main class="soa-individualcontent-main"><article class="soa-individualcontent-article">'
        f"<h1>{TITLE}</h1><p>{paragraphs[0]}</p><p>{paragraphs[1]}</p>"
        f'{ordinary.replace("PDF_ROOT", pdf_root)}'
        '<aside class="soa-individualcontent-aside"><div class="soa-individualcontent-sidecard">'
        '<h4>Download Materials</h4><div class="soa-individualcontent-downloads" role="list">'
        f"{''.join(cards)}</div></div></aside>{after_cards}</article></main></body></html>"
    ).encode()
    return raw, page, "\n\n".join((TITLE, *paragraphs))


def test_soa_supplement_shares_the_report_entry_and_remains_linked(tmp_path, monkeypatch):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.api.services.read import get_file_detail
    from ai_actuarial.report_material_site import apply_material_projection
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    raw, page, markdown = _soa_rule_page(card_files=("report.pdf", "supplement.pdf"))
    raw = raw.replace(
        f'supplement.pdf"><h6 class="soa-individualcontent-downloads-itemtitle">{TITLE}'.encode(),
        b'supplement.pdf"><h6 class="soa-individualcontent-downloads-itemtitle">Supplementary Materials',
    )
    _, _, _, links = materials.parse_report_links(raw, page)
    main, supplement = (item["target_url"] for item in links)
    hub_root = tmp_path / "hub"
    db = _database(tmp_path, "hub-db")
    options = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=options["schema"])
    monkeypatch.setattr(
        materials, "_pdf_cover", lambda reader: ("", ["A", TITLE, "DECEMBER | 2026"])
    )
    originals = {
        page: (raw, "text/html"),
        main: (_pdf(b"main", language="en"), "application/pdf"),
        supplement: (_pdf(b"supplement", language="en"), "application/pdf"),
    }
    receipts = {
        url: _ingest(db, hub_root, url, data, markdown=markdown, content_type=content_type)
        for url, (data, content_type) in originals.items()
    }
    fetches = {
        url: {"status": "fetched", **_source(url, receipts[url])} for url in (main, supplement)
    }
    result = materials.observe_report_page(
        hub_root, _source(page, receipts[page]), fetches, **options, live=True
    )
    assert [(link["role"], link["status"]) for link in result["links"]] == [
        ("primary", "confirmed"),
        ("supplement", "confirmed"),
    ]
    assert not materials.observe_report_page(
        hub_root, _source(page, receipts[page]), fetches, **options, live=True
    )["changed"]

    site_root = tmp_path / "site"
    site_db = postgres_url_for_path(site_root / "db")
    monkeypatch.setenv("DATA_DIR", str(site_root))
    for url, (data, _) in originals.items():
        _serve(site_db, site_root, url, data, receipts[url], "2026-12-16T12:00:00Z", markdown)
    events = materials.material_projection_page(0, **options)
    apply_material_projection(
        {"schema_version": 1, "target": "china", "events": events},
        storage_factory=lambda: Storage(site_db, data_root=site_root),
    )

    def read(view):
        return list_files(db_path=site_db, query=parse_file_list_query({"view": view}))

    assert read("materials")["total"] == 1
    assert [row["url"] for row in read("materials")["files"]] == [main]
    assert {row["url"] for row in read("files")["files"]} == set(originals)
    report_links = get_file_detail(db_path=site_db, url=main)["material_links"]
    assert {(link["role"], link["url"]) for link in report_links} == {
        ("introduction", page),
        ("attachment", supplement),
    }


def test_soa_rule_replay_compares_physical_links_and_preserves_current_results(monkeypatch):
    from ai_actuarial import report_materials as materials

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("rule comparison must not fetch or connect to Hub")

    monkeypatch.setattr(hub, "_connect", unexpected_io)
    monkeypatch.setattr("socket.create_connection", unexpected_io)
    raw, page, _ = _soa_rule_page(
        ordinary='<h2>References</h2><a href="PDF_ROOTreport.pdf">Related report</a>',
        after_cards='<a href="/education/">Ordinary page link</a>',
        card_files=("report.pdf", "alternative.pdf"),
    )
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    off, enabled, observe = ({rule: mode} for mode in ("off", "enabled", "observe"))
    original = materials.parse_report_links(raw, page)
    assert original == materials.parse_report_links(raw, page, report_rules={})
    assert original == materials.parse_report_links(raw, page, report_rules=enabled)
    assert original == materials.parse_report_links(raw, page, report_rules=observe)
    assert [(link["position"], link["path"]) for link in original[3]] == [
        (1, "/html/body/main/article/a[1]"),
        (2, "/html/body/main/article/aside/div/div/div[1]/a"),
        (3, "/html/body/main/article/aside/div/div/div[2]/a"),
        (4, "/html/body/main/article/a[2]"),
    ]
    baseline = materials.parse_report_links(raw, page, report_rules=off)
    assert baseline[3] == [original[3][0], original[3][-1]]
    report = materials.compare_report_rules(raw, page, baseline_rules=off, candidate_rules=observe)
    assert report == materials.compare_report_rules(
        raw, page, baseline_rules=off, candidate_rules=observe
    )
    assert report["page_sha256"] == hashlib.sha256(raw).hexdigest()
    assert [(item["kind"], item["after"]["position"]) for item in report["changes"]] == [
        ("added", 2),
        ("added", 3),
    ]
    assert all(item["after_role"] == "primary" for item in report["changes"])
    assert len(report["conflicts"]) == 1
    assert len(report["conflicts"][0]["target_urls"]) == 2
    assert not report["errors"]
    reverse = materials.compare_report_rules(raw, page, baseline_rules=enabled, candidate_rules=off)
    assert [(item["kind"], item["before"]["position"]) for item in reverse["changes"]] == [
        ("removed", 2),
        ("removed", 3),
    ]
    repeated_url, _, _ = _soa_rule_page(card_files=("report.pdf", "report.pdf"))
    replay = materials.compare_report_rules(
        repeated_url, page, baseline_rules=off, candidate_rules=observe
    )
    assert len(replay["changes"]) == 2 and not replay["conflicts"]


def test_soa_rule_exception_keeps_ordinary_links_and_observation_keeps_html_decision(monkeypatch):
    from ai_actuarial import report_materials as materials

    raw, page, markdown = _soa_rule_page(ordinary='<a href="/education/">Ordinary page link</a>')
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    off, enabled, observe = ({rule: mode} for mode in ("off", "enabled", "observe"))
    baseline = materials.parse_report_links(raw, page)
    ordinary = materials.parse_report_links(raw, page, report_rules=off)
    assert materials.catalog_standalone_html_body(raw, page, markdown, report_rules=off)
    assert not materials.catalog_standalone_html_body(raw, page, markdown)

    def broken_rule(*_args):
        raise RuntimeError("sample observer failure")

    monkeypatch.setattr(materials, "soa_download_card_evidence", broken_rule)
    errors = []
    assert ordinary == materials.parse_report_links(
        raw, page, report_rules=enabled, rule_errors=errors
    )
    [error] = errors
    assert (error["rule"], error["error_type"], error["page_url"], error["page_sha256"]) == (
        rule,
        "RuntimeError",
        page,
        hashlib.sha256(raw).hexdigest(),
    )
    assert error["links"] == [baseline[3][1]]
    assert baseline == materials.parse_report_links(raw, page, report_rules=observe)
    assert not materials.catalog_standalone_html_body(raw, page, markdown, report_rules=observe)
    assert not materials.catalog_standalone_html_body(raw, page, markdown, report_rules=enabled)
    report = materials.compare_report_rules(raw, page, baseline_rules=off, candidate_rules=observe)
    assert report["errors"] == [{"side": "candidate", **errors[0]}]
    assert not report["changes"] and not report["conflicts"]
    reverse = materials.compare_report_rules(raw, page, candidate_rules=observe)
    assert not reverse["changes"] and reverse["errors"] == report["errors"]
    with pytest.raises(ValueError, match="Unknown report rule"):
        materials.parse_report_links(raw, page, report_rules={"soa-download-cards@2": "enabled"})
    with pytest.raises(ValueError, match="Unknown report rule mode"):
        materials.parse_report_links(raw, page, report_rules={rule: "silent"})
    with pytest.raises(ValueError, match="Report rules must map"):
        materials.parse_report_links(b"", page, report_rules="enabled")
    missing_card, _, _ = _soa_rule_page(card_files=())
    assert materials.catalog_standalone_html_body(
        missing_card, page, markdown, report_rules=enabled
    )

    foreign_page = page.replace("www.soa.org", "example.org")
    foreign_raw = raw.replace(b"www.soa.org", b"example.org")
    errors.clear()
    assert materials.parse_report_links(
        foreign_raw, foreign_page, report_rules=enabled, rule_errors=errors
    ) == materials.parse_report_links(foreign_raw, foreign_page)
    assert not errors


def test_soa_rule_replay_detects_a_role_change_on_an_existing_physical_link(monkeypatch):
    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(
        ordinary='<h2>References</h2><a href="PDF_ROOTreport.pdf">Referenced report</a>'
    )
    rule = materials.SOA_DOWNLOAD_CARD_RULE

    def promote_existing_anchor(regions, _page, _base):
        return {regions[0].xpath(".//article/a")[0]: {"anchor": TITLE}}

    monkeypatch.setattr(materials, "soa_download_card_evidence", promote_existing_anchor)
    report = materials.compare_report_rules(
        raw, page, baseline_rules={rule: "off"}, candidate_rules={rule: "observe"}
    )
    (change,) = report["changes"]
    assert change["kind"] == "role_changed"
    assert (change["before_role"], change["after_role"]) == ("related", "primary")
    assert change["before"]["position"] == change["after"]["position"] == 1
    assert change["before"]["path"] == change["after"]["path"]
    assert change["before"]["target_url"] == change["after"]["target_url"]
    assert not report["conflicts"]


def test_soa_historical_rule_preview_and_failure_leave_existing_evidence_pending(
    tmp_path, monkeypatch
):
    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(
        ordinary=(
            f'<a href="{PDF}">{TITLE}</a>' f'<h2>References</h2><a href="{PDF}">Related report</a>'
        )
    )
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    db = _database(tmp_path, "rule-replay")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    saved_page = _ingest(db, tmp_path, page, raw)
    saved_body = _ingest(db, tmp_path, PDF, _pdf(b"verified ordinary document"))
    source = _source(page, saved_page)
    fetched = {PDF: {"status": "fetched", **_source(PDF, saved_body)}}
    off, enabled, observe = ({rule: mode} for mode in ("off", "enabled", "observe"))
    off_preview = materials.backfill_materials(tmp_path, **opts, report_rules=off)
    assert all(not edge.get("soa_report_card") for edge in off_preview["missing"])
    default = materials.backfill_materials(tmp_path, **opts)
    assert default == materials.backfill_materials(tmp_path, **opts, report_rules=enabled)
    assert default == materials.backfill_materials(
        tmp_path, **opts, report_rules=observe, apply=True
    )
    assert any(edge.get("soa_report_card") for edge in default["missing"])
    assert not materials.observe_report_page(
        tmp_path, source, fetched, **opts, report_rules=observe, live=True
    )["changed"]
    assert not materials.material_projection_page(0, **opts)

    def broken_rule(*_args):
        raise RuntimeError("sample observer failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(materials, "soa_download_card_evidence", broken_rule)
        failed = materials.observe_report_page(
            tmp_path, source, fetched, **opts, report_rules=enabled
        )
    [error] = failed["rule_errors"]
    assert (error["rule"], error["error_type"]) == (rule, "RuntimeError")
    assert [link["position"] for link in error["links"]] == [3]
    assert [
        (edge["position"], edge["role"], edge["status"], edge["reason"]) for edge in failed["links"]
    ] == [
        (1, "unclassified", "pending", "awaiting_candidate_evidence"),
        (2, "related", "confirmed", "verified_source_and_target"),
        (3, "unclassified", "pending", "rule_evidence_unavailable"),
    ]
    assert not failed["changed"]
    assert not materials.material_projection_page(0, **opts)
    saved = materials.observe_report_page(tmp_path, source, fetched, **opts, apply=True)
    assert saved["changed"]
    events = materials.material_projection_page(0, **opts)
    repeated = materials.observe_report_page(
        tmp_path, source, fetched, **opts, report_rules=enabled, apply=True
    )
    assert not repeated["changed"] and repeated["links"] == saved["links"]
    assert materials.material_projection_page(0, **opts) == events


@pytest.mark.parametrize(
    "card_kind, proof_status, excluded_reason",
    [
        ("html", "fetched", "returned_html"),
        ("office", "fetched", "declared_pdf_mismatch"),
        ("html", "wrong_hash", None),
        ("office", "wrong_hash", None),
        ("office", "source_recheck_required", None),
        ("pdf", "fetched", None),
        ("mismatched_title", "fetched", "pdf_title_mismatch"),
        ("mismatched_title", "wrong_hash", None),
        ("mismatched_title", "source_recheck_required", None),
        ("different_language", "fetched", "pdf_language_mismatch"),
        ("conflicting_language", "fetched", None),
        ("missing_metadata", "fetched", None),
        ("missing_cover", "fetched", None),
        ("unreadable_pdf", "fetched", None),
    ],
)
def test_soa_failed_card_only_competes_without_conclusive_target_evidence(
    tmp_path, monkeypatch, card_kind, proof_status, excluded_reason
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    raw, page, _ = _soa_rule_page(ordinary=f'<a href="{PDF}">{TITLE}</a>')
    if card_kind == "conflicting_language":
        raw = raw.replace(
            b'aria-label="Open PDF Document"', b'aria-label="Open PDF Document" hreflang="en"'
        )
    target = materials.parse_report_links(raw, page)[3][1]["target_url"]
    db = _database(tmp_path, "rule-target-evidence")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    pdf = _source(PDF, _ingest(db, tmp_path, PDF, _pdf(b"independent PDF")))
    other_title = "A Different Report on Solvency"
    card_raw = {
        "html": b"<html><body>Publisher response</body></html>",
        "office": b"PK\x03\x04incorrect embedded Word document",
        "pdf": _cover(TITLE, TITLE),
        "mismatched_title": _cover(other_title, other_title),
        "different_language": _cover(TITLE, TITLE, language="es"),
        "conflicting_language": _cover(TITLE, TITLE, language="es"),
        "missing_metadata": _cover("", other_title),
        "missing_cover": _cover(other_title),
        "unreadable_pdf": b"%PDF-1.7\nunreadable PDF bytes",
    }[card_kind]
    card = _source(target, _ingest(db, tmp_path, target, card_raw))
    if proof_status == "wrong_hash":
        card["sha256"] = "0" * 64
    fetches = {
        PDF: {"status": "fetched", **pdf},
        target: {
            "status": proof_status if proof_status == "source_recheck_required" else "fetched",
            **card,
        },
    }

    def broken_rule(*_args):
        raise RuntimeError("failed rule on a distinct card")

    monkeypatch.setattr(materials, "soa_download_card_evidence", broken_rule)
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    result = materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        report_rules=enabled,
        capture_finished=False,
    )
    ordinary, failed_card = result["links"]
    if excluded_reason:
        assert (ordinary["role"], ordinary["status"]) == ("primary", "confirmed")
        assert failed_card["reason"] == excluded_reason
        assert failed_card["target_sha256"] == card["sha256"]
        applied = materials.observe_report_page(
            tmp_path,
            source,
            fetches,
            **opts,
            report_rules=enabled,
            apply=True,
            capture_finished=False,
        )
        assert applied["changed"]
        [event] = materials.material_projection_page(0, **opts)
        assert [link["target_url"] for link in event["links"]] == [PDF]
    else:
        assert (ordinary["role"], ordinary["status"], ordinary["reason"]) == (
            "unclassified",
            "pending",
            "awaiting_candidate_evidence",
        )
        assert failed_card["reason"] == "rule_evidence_unavailable"
        assert not materials.material_projection_page(0, **opts)
    assert (failed_card["role"], failed_card["status"]) == ("unclassified", "pending")
    assert [link["target_url"] for link in result["rule_errors"][0]["links"]] == [target]


@pytest.mark.parametrize("same_introduction", [True, False])
def test_soa_rule_failure_on_older_introduction_preserves_the_original_material(
    tmp_path, monkeypatch, same_introduction
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    raw, page, _ = _soa_rule_page()
    revision = (
        "Publisher contact details updated."
        if same_introduction
        else "The current research describes a substantively different model."
    )
    updated = raw.replace(b"</article>", f"<p>{revision}</p></article>".encode())
    [link] = materials.parse_report_links(raw, page)[3]
    target = link["target_url"]
    db = _database(tmp_path, "rule-introduction")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    old = _ingest(db, tmp_path, page, raw)
    assert materials.observe_report_page(tmp_path, _source(page, old), {}, **opts, live=True)[
        "changed"
    ]
    original = materials.material_projection_page(0, **opts)
    current = _source(page, _ingest(db, tmp_path, page, updated))
    body = _ingest(db, tmp_path, target, _cover(TITLE, TITLE))
    fetches = {target: {"status": "fetched", **_source(target, body)}}
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    original_rule = materials.soa_download_card_evidence

    def old_page_failure(regions, page_url, base):
        if revision not in regions[0].text_content():
            raise RuntimeError("sample old introduction failure")
        return original_rule(regions, page_url, base)

    with monkeypatch.context() as scoped:
        scoped.setattr(materials, "soa_download_card_evidence", old_page_failure)
        pending = materials.observe_report_page(
            tmp_path, current, fetches, **opts, report_rules=enabled, apply=True
        )
    assert pending["rule_errors"][0]["page_sha256"] == old["raw_sha256"]
    if not same_introduction:
        assert pending["changed"] and pending["links"][0]["role"] == "primary"
        [event] = materials.material_projection_page(original[-1]["revision"], **opts)
        assert {member["material_id"] for member in event["members"]} == {
            body["content_version_id"]
        }
        return

    assert not pending["changed"]
    assert pending["links"][0]["reason"] == "rule_evidence_unavailable"
    assert materials.material_projection_page(0, **opts) == original

    applied = materials.observe_report_page(
        tmp_path, current, fetches, **opts, report_rules=enabled, apply=True
    )
    assert applied["links"][0]["role"] == "primary"
    [event] = materials.material_projection_page(original[-1]["revision"], **opts)
    assert {member["material_id"] for member in event["members"]} == {old["content_version_id"]}


@pytest.mark.parametrize("report_path", ["replay", "replay/2025-q4", "2026/replay"])
def test_expanded_soa_download_cards_keep_file_types_and_roles_separate(report_path):
    from ai_actuarial import report_materials as materials

    raw, page, markdown = _soa_rule_page(
        report_path=report_path,
        card_files=(
            "report.pdf",
            "translated.pdf",
            "workbook.xlsx",
            "model.xlsm",
            "tool.xltx",
            "demo.mp4",
        ),
    )
    raw = raw.replace(b'translated.pdf"><h6', b'translated.pdf" hreflang="zh"><h6').replace(
        b'aria-label="Open PDF Document" ', b""
    )
    raw = raw.replace(b'workbook.xlsx"><h6', b'workbook.xlsx" type="application/pdf"><h6')
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    enabled, observe, off = ({rule: mode} for mode in ("enabled", "observe", "off"))
    title, language, valid, links = materials.parse_report_links(raw, page, report_rules=enabled)
    assert valid
    assert len(links) == 6
    assert all(link["declared_document"] for link in links)
    assert [link["soa_file_type"] for link in links] == [
        "pdf",
        "pdf",
        "xlsx",
        "xlsm",
        "xltx",
        "mp4",
    ]
    assert [link["soa_aria_label"] for link in links] == ["", "", "Open Excel Document", "", "", ""]
    assert not any(link.get("pdf_declared") for link in links)
    assert materials.report_primary_candidate(links[0], title, language)
    assert [materials._attachment_role(link, language) for link in links[1:]] == [
        "translation",
        "attachment",
        "attachment",
        "attachment",
        "attachment",
    ]
    assert all(link["download_restriction"] == "soa_non_pdf_evidence_only" for link in links[2:])
    assert all(not materials.report_primary_candidate(link, title, language) for link in links[1:])
    assert all(not materials.report_download_candidate(link, language) for link in links[2:])
    assert (
        materials.parse_report_links(raw, page, report_rules=observe)
        == materials.parse_report_links(raw, page, report_rules=off)
        == materials.parse_report_links(raw, page)
    )
    assert materials.catalog_standalone_html_body(raw, page, markdown, report_rules=enabled)


@pytest.mark.parametrize(
    "before, after",
    [
        (b"Download Materials", b"Recommended Reading"),
        (b"/resources/research-reports/replay/", b"/education/exam/"),
        (b'href="/globalassets', b'href="https://unrelated.test/globalassets'),
        (b"/resources/research-reports/replay/", b"/resources/research-reports/wrong/"),
        (b'downloads-item"', b'downloads-item-card"'),
        (b'role="listitem"', b'role="group"'),
        (b"research-report/2026/report.pdf", b"education/exams/report.pdf"),
        (b"report.pdf", b"report.exe"),
        (b'role="button"', b'role="link"'),
    ],
    ids=[
        "recommendation",
        "exam-page",
        "foreign-target",
        "canonical",
        "similar-class",
        "no-listitem",
        "exam-file",
        "unsupported",
        "non-button",
    ],
)
def test_expanded_soa_download_cards_reject_incomplete_publisher_controls(before, after):
    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(report_path="replay")
    changed = raw.replace(before, after)
    assert raw != changed
    if after == b"/education/exam/":
        page = page.replace(before.decode(), after.decode())
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    assert not materials.parse_report_links(changed, page, report_rules=enabled)[3]


def test_expanded_soa_download_card_replay_tracks_each_position_and_role():
    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(
        report_path="replay",
        ordinary='<h2>References</h2><a href="PDF_ROOTreport.pdf">Related report</a>',
        card_files=("report.pdf", "report.pdf", "demo.mp4"),
    )
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    observe = {rule: "observe"}
    report = materials.compare_report_rules(raw, page, candidate_rules=observe)
    assert [
        (change["kind"], change["after"]["position"], change["after_role"])
        for change in report["changes"]
    ] == [("added", 2, "primary"), ("added", 3, "primary"), ("added", 4, "attachment")]
    assert len({change["after"]["path"] for change in report["changes"]}) == 3
    assert not report["conflicts"]
    enabled = {rule: "enabled"}
    links = materials.parse_report_links(raw, page, report_rules=enabled, pdf_downloads_only=True)[
        3
    ]
    assert [link["position"] for link in links] == [2, 3]
    assert all(link["pdf_declared"] for link in links)


def test_expanded_soa_historical_preview_keeps_non_pdf_cards_out_of_materials(tmp_path):
    from ai_actuarial import report_materials as materials

    raw, page, markdown = _soa_rule_page(
        report_path="replay", card_files=("workbook.xlsx", "demo.mp4")
    )
    db = _database(tmp_path, "expanded-soa")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw, markdown=markdown))
    rule = materials.SOA_DOWNLOAD_CARD_RULE
    enabled, off, observe = ({rule: mode} for mode in ("enabled", "off", "observe"))
    baseline = materials.backfill_materials(tmp_path, **opts)
    assert baseline == materials.backfill_materials(tmp_path, **opts, report_rules=off)
    assert baseline == materials.backfill_materials(
        tmp_path, **opts, report_rules=observe, apply=True
    )
    preview = materials.backfill_materials(tmp_path, **opts, report_rules=enabled)
    assert not preview["matched"]
    assert [
        (edge["role"], edge["reason"], edge["actual_type"], edge["download_restriction"])
        for edge in preview["missing"]
    ] == [("attachment", "not_in_hub", "unavailable", "soa_non_pdf_evidence_only")] * 2
    assert not materials.material_projection_page(0, **opts)
    capture = materials.observe_report_page(
        tmp_path, source, {}, **opts, live=True, report_rules=enabled
    )
    assert len(capture["links"]) == 2
    assert all(not event["members"] for event in materials.material_projection_page(0, **opts))
    assert materials.catalog_standalone_html_body(raw, page, markdown, report_rules=enabled)


@pytest.mark.parametrize("awaiting_version", [False, True], ids=["missing", "awaiting-hub"])
def test_expanded_soa_unproven_card_preserves_ordinary_introduction(tmp_path, awaiting_version):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    raw, page, markdown = _soa_rule_page(
        report_path="replay",
        ordinary='<a href="PDF_ROOTtechnical-appendix.pdf">Technical appendix</a>',
    )
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    _, card = materials.parse_report_links(raw, page, report_rules=enabled)[3]
    target = card["target_url"]
    db = _database(tmp_path, "expanded-introduction")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    saved = _ingest(db, tmp_path, page, raw, markdown=markdown)
    source = _source(page, saved)
    fetches = (
        {target: {"status": "fetched", "sha256": "1" * 64, "url": target}}
        if awaiting_version
        else {}
    )
    observed = materials.observe_report_page(
        tmp_path, source, fetches, **opts, live=True, report_rules=enabled
    )
    appendix, card = observed["links"]
    assert (appendix["role"], appendix["status"]) == ("attachment", "missing")
    assert (card["role"], card["status"], card["reason"]) == (
        ("unclassified", "pending", "awaiting_hub_version")
        if awaiting_version
        else ("unclassified", "missing", "not_in_hub")
    )
    original = materials.material_projection_page(0, **opts)
    [member] = [item for event in original for item in event["members"]]
    assert (member["role"], member["material_id"]) == ("introduction", saved["content_version_id"])

    body = _ingest(db, tmp_path, target, _cover(TITLE, TITLE))
    paired = materials.observe_report_page(
        tmp_path,
        source,
        {target: {"status": "fetched", **_source(target, body)}},
        **opts,
        live=True,
        report_rules=enabled,
    )
    assert (paired["links"][1]["role"], paired["links"][1]["status"]) == ("primary", "confirmed")
    [member] = [
        item
        for event in materials.material_projection_page(original[-1]["revision"], **opts)
        for item in event["members"]
    ]
    assert (member["role"], member["material_id"]) == ("body", saved["content_version_id"])


def test_expanded_soa_missing_card_preserves_earlier_introduction_with_proven_ordinary_pdf(
    tmp_path,
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    raw, page, _ = _soa_rule_page(report_path="replay", ordinary=f'<a href="{PDF}">{TITLE}</a>')
    db = _database(tmp_path, "expanded-earlier-introduction")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    old = _ingest(db, tmp_path, page, raw)
    assert materials.observe_report_page(tmp_path, _source(page, old), {}, **opts, live=True)[
        "changed"
    ]
    original = materials.material_projection_page(0, **opts)
    revised = raw.replace(b"</article>", b"<p>Publisher contact details updated.</p></article>")
    current = _source(page, _ingest(db, tmp_path, page, revised))
    body = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE))
    fetches = {PDF: {"status": "fetched", **_source(PDF, body)}}
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    baseline = materials.observe_report_page(tmp_path, current, fetches, **opts)
    result = materials.observe_report_page(
        tmp_path, current, fetches, **opts, apply=True, report_rules=enabled
    )
    ordinary, card = result["links"]
    assert ordinary == baseline["links"][0]
    assert (ordinary["role"], ordinary["status"]) == ("primary", "confirmed")
    assert (card["role"], card["status"], card["reason"]) == (
        "unclassified",
        "missing",
        "not_in_hub",
    )
    [event] = materials.material_projection_page(original[-1]["revision"], **opts)
    assert {member["material_id"] for member in event["members"]} == {old["content_version_id"]}


@pytest.fixture
def soa_catalog_event(tmp_path, monkeypatch):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import publication_date_hub
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "soa-catalog-event")
    schema = _schema(db)
    hub.apply_content_hub_schema(db, schema=schema)
    dates = publication_date_hub.catalog_original_publications
    monkeypatch.setattr(
        publication_date_hub,
        "catalog_original_publications",
        lambda ids, db_url: dates(ids, db_url, schema=schema),
    )
    monkeypatch.setattr(
        runtime,
        "catalog_material_members",
        lambda ids, db_url: materials.catalog_material_members(ids, db_url, schema=schema),
    )

    def event(url, saved, raw, markdown, file_type):
        version = saved["content_version_id"]
        sha = saved["raw_sha256"]
        artifact = tmp_path / f"{version}.{file_type}"
        artifact.write_bytes(raw)
        row = {
            "url": url,
            "raw_sha256": sha,
            "artifact_path": str(artifact),
            "detected_kind": file_type,
            "hub_version": {
                "content_version_id": version,
                "raw_sha256": sha,
                "blob_available": True,
                "markdown": markdown,
                "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
            },
        }
        [classification] = runtime._catalog_material_events(
            {"articles": {}, "target_acks": {}},
            {},
            {"downloads": [row]},
            {"database": {"new_version_ids": [version]}},
            {"targets": {}},
            db,
            preview=False,
        )
        return tuple(
            classification[key]
            for key in ("event", "standalone", "material_id", "relationship_status")
        )

    return event, {"database_url": db, "schema": schema}


@pytest.mark.parametrize(
    "path, cards, blocks",
    [
        ("replay", ("workbook.xlsx", "demo.mp4"), False),
        ("replay", ("report.pdf",), False),
        ("2026/replay", ("report.pdf",), True),
    ],
    ids=["non-pdf-cards", "missing-pdf", "legacy-pdf"],
)
def test_soa_catalog_html_keeps_standalone_intake_with_unproven_new_cards(
    tmp_path, soa_catalog_event, path, cards, blocks
):
    from ai_actuarial import report_materials as materials

    event, opts = soa_catalog_event
    raw, page, markdown = _soa_rule_page(report_path=path, card_files=cards)
    saved = _ingest(opts["database_url"], tmp_path, page, raw, markdown=markdown)
    version = saved["content_version_id"]
    before = event(page, saved, raw, markdown, "html")
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    observed = materials.observe_report_page(
        tmp_path, _source(page, saved), {}, **opts, apply=True, report_rules=enabled
    )
    assert observed["changed"]
    assert [link["reason"] for link in observed["links"]] == ["not_in_hub"] * len(cards)
    assert (
        materials.read_report_artifact(tmp_path, version, saved["raw_sha256"], **opts)["links"]
        == observed["links"]
    )
    [lookup] = materials.catalog_material_members({version}, **opts).values()
    assert lookup["has_attachment_evidence"] is blocks
    after = event(page, saved, raw, markdown, "html")
    if blocks:
        assert after[:3] == ("identity_pending", False, None)
    else:
        assert before[:3] == ("intake", True, str(version))
        assert after == before


@pytest.mark.parametrize("link_type", ["expanded", "legacy", "ordinary"])
def test_soa_catalog_pdf_requires_exact_new_card_evidence(tmp_path, soa_catalog_event, link_type):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    event, opts = soa_catalog_event
    db = opts["database_url"]
    if link_type == "ordinary":
        raw, page, markdown = _soa_rule_page(
            report_path="replay", ordinary=f'<a href="{PDF}">{TITLE}</a>', card_files=()
        )
    else:
        path = "replay" if link_type == "expanded" else "2026/replay"
        raw, page, markdown = _soa_rule_page(report_path=path)
    source = _source(page, _ingest(db, tmp_path, page, raw, markdown=markdown))
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    [card] = materials.parse_report_links(raw, page, report_rules=enabled)[3]
    target = card["target_url"]
    pdf = _cover(TITLE, TITLE)
    saved = _ingest(db, tmp_path, target, pdf, markdown=markdown)
    version = str(saved["content_version_id"])
    before = event(target, saved, pdf, markdown, "pdf")
    assert before[:3] == ("intake", True, version)
    observed = materials.observe_report_page(
        tmp_path, source, {}, **opts, apply=True, report_rules=enabled
    )
    [link] = observed["links"]
    assert (link["reason"], link["target_version_id"]) == ("version_unproven", None)
    after = event(target, saved, pdf, markdown, "pdf")
    if link_type == "expanded":
        assert after == before
    else:
        assert after == ("identity_pending", False, None, "pending")
    verified = materials.observe_report_page(
        tmp_path,
        source,
        {target: {"status": "fetched", **_source(target, saved)}},
        **opts,
        apply=True,
        report_rules=enabled,
    )
    [exact] = verified["links"]
    assert (exact["role"], exact["status"], str(exact["target_version_id"])) == (
        "primary",
        "confirmed",
        version,
    )
    assert event(target, saved, pdf, markdown, "pdf") == ("intake", False, version, "related")


@pytest.mark.parametrize(
    "both_fetched, reason",
    [(True, "conflicting_primary_version"), (False, "awaiting_candidate_evidence")],
)
def test_soa_catalog_keeps_verified_pdf_competition(
    tmp_path, soa_catalog_event, both_fetched, reason
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    event, opts = soa_catalog_event
    db = opts["database_url"]
    raw, page, markdown = _soa_rule_page(
        report_path="replay",
        ordinary="" if both_fetched else f'<a href="{PDF}">{TITLE}</a>',
        card_files=("report.pdf", "alternative.pdf") if both_fetched else ("report.pdf",),
    )
    intro = _ingest(db, tmp_path, page, raw, markdown=markdown)
    enabled = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    pdf = _cover(TITLE, TITLE)
    targets = [
        link["target_url"]
        for link in materials.parse_report_links(raw, page, report_rules=enabled)[3]
        if "soa_file_type" in link
    ]
    saved = {url: _ingest(db, tmp_path, url, pdf, markdown=markdown) for url in targets}
    fetches = {url: {"status": "fetched", **_source(url, body)} for url, body in saved.items()}
    observed = materials.observe_report_page(
        tmp_path, _source(page, intro), fetches, **opts, apply=True, report_rules=enabled
    )
    assert all(
        (link["reason"], link["actual_type"], link["target_version_id"])
        == (reason, "pdf", saved[link["target_url"]]["content_version_id"])
        for link in observed["links"]
        if "soa_file_type" in link
    )
    [lookup] = materials.catalog_material_members({intro["content_version_id"]}, **opts).values()
    assert lookup["has_attachment_evidence"]
    for url, body in saved.items():
        assert event(url, body, pdf, markdown, "pdf") == (
            "identity_pending",
            False,
            None,
            "pending",
        )


@pytest.mark.parametrize(
    "other_evidence",
    [
        "ordinary-only",
        "ordinary-and-card",
        "legacy",
        "non-pdf",
        "translation",
        "different-label",
        "normalized-url",
        "different-cover",
        "finished-url-only",
        "unscheduled-card",
        "established-ordinary",
        "established-legacy",
    ],
)
def test_expanded_soa_paused_capture_does_not_hold_a_non_competing_body(tmp_path, other_evidence):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    ordinary = ""
    if other_evidence in {"ordinary-only", "ordinary-and-card", "established-ordinary"}:
        first_href = PDF if other_evidence == "ordinary-only" else "PDF_ROOTfirst.pdf"
        ordinary = f'<a href="{first_href}">{TITLE}</a>'
    raw, page, markdown = _soa_rule_page(
        report_path=(
            "2026/replay" if other_evidence in {"legacy", "established-legacy"} else "replay"
        ),
        ordinary=ordinary,
        card_files=("first.pdf", "other.xlsx" if other_evidence == "non-pdf" else "other.pdf"),
    )
    if other_evidence in {"legacy", "established-legacy"}:
        raw = b"".join(raw.rsplit(b'aria-label="Open PDF Document" ', 1))
    elif other_evidence == "translation":
        raw = raw.replace(b'other.pdf"><h6', b'other.pdf" hreflang="zh"><h6')
    elif other_evidence == "different-label":
        raw = b"Related Work".join(raw.rsplit(TITLE.encode(), 1))
    elif other_evidence == "normalized-url":
        raw = raw.replace(b"other.pdf", b"/first.pdf")

    rule = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    _, _, _, links = materials.parse_report_links(raw, page, report_rules=rule)
    assert len(links) == 2 + bool(ordinary)
    normalize = runtime._canonical_url
    target = normalize(links[0]["target_url"])
    if other_evidence == "normalized-url":
        assert links[0]["target_url"] != links[1]["target_url"]
        assert {normalize(link["target_url"]) for link in links} == {target}
    db = _database(tmp_path, "partial-soa-proof")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(**opts)
    source = _source(page, _ingest(db, tmp_path, page, raw, markdown=markdown))
    saved = _ingest(db, tmp_path, target, _cover(TITLE, TITLE), markdown=markdown)
    fetches = {target: {"status": "fetched", **_source(target, saved)}}
    other_url = normalize(links[-1]["target_url"])
    if other_evidence.startswith("established-"):
        assert materials.observe_report_page(
            tmp_path, source, fetches, **opts, live=True, normalize_url=normalize
        )["changed"]
        if other_evidence == "established-legacy":
            body = _cover(TITLE, TITLE, "Other report")
            fetches[other_url] = {
                "status": "fetched",
                "url": other_url,
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        else:
            source["scheduled_attachments"] = [other_url]
    if other_evidence == "different-cover":
        other = _ingest(db, tmp_path, other_url, _cover("Unrelated Cover", "Unrelated Cover"))
        fetches[other_url] = {"status": "fetched", **_source(other_url, other)}
    observed = materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        live=True,
        capture_finished=other_evidence in {"finished-url-only", "established-legacy"},
        normalize_url=normalize,
        report_rules=rule,
    )
    assert (observed["links"][0]["role"], observed["links"][0]["status"]) == (
        "primary",
        "confirmed",
    )
    members = [
        member
        for entry in materials.material_projection_page(0, **opts)
        for member in entry["members"]
    ]
    assert len(members) == 2
    assert {member["material_id"] for member in members} == {saved["content_version_id"]}
    assert {member["role"] for member in members} == {"introduction", "body"}


@pytest.fixture
def soa_capture(tmp_path, monkeypatch):
    import datetime as dt

    from ai_actuarial import capacity
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    def prepare(raw, page, bodies, *, report_rules=None, initial_documents=()):
        raw = raw.replace(b"</h1>", b"</h1><p>Published December 13, 2026</p>", 1)
        state_path = tmp_path / "capture.json"
        monkeypatch.setattr(runtime, "_ACTIVE_STATE_PATH", state_path)
        monkeypatch.setattr(capacity, "ensure_capacity", lambda **_: None)
        if report_rules:
            monkeypatch.setattr(
                runtime,
                "parse_report_links",
                lambda *args, **kwargs: materials.parse_report_links(
                    *args, **kwargs, report_rules=report_rules
                ),
            )
        sent = []

        class Source:
            def __init__(self, limit):
                self.site_budget, self.site_attempts = limit, 0

            def _request(self, url, **kwargs):
                assert url == page
                self.site_attempts += 1
                sent.append(url)
                return raw, {"content-type": "text/html"}, url

            def _download_file(self, url, path, **kwargs):
                self.site_attempts += 1
                sent.append(url)
                path.mkdir(parents=True, exist_ok=True)
                artifact = path / url.rsplit("/", 1)[-1]
                body = bodies[url]
                artifact.write_bytes(body)
                return (
                    artifact,
                    {"content-type": "application/pdf"},
                    url,
                    hashlib.sha256(body).hexdigest(),
                    len(body),
                )

        site = runtime.Site("soa", "download", (page,), ("www.soa.org",), page_hints=("research",))
        queue = [
            {
                "kind": "page",
                "url": page,
                "depth": 1,
                "discovery_metadata": {"catalog_lane": "changed"},
            },
            *initial_documents,
        ]
        state = {
            "schema_version": 1,
            "articles": {},
            "target_acks": {},
            "sites": {"soa": {"catalog_frontier": {"queue": queue}}},
        }

        def capture(state, limit):
            return runtime._capture(
                site,
                state,
                Source(limit),
                tmp_path,
                state["sites"]["soa"]["catalog_frontier"],
                request_limit=limit,
                initial_frontier=queue if not sent else None,
                preserve_budget=True,
                intake_day=dt.date(2026, 12, 13),
            )

        return raw, sent, state, state_path, capture

    return prepare


@pytest.mark.parametrize("arrival", ["atomic", "saved-cursor", "hub-delayed"])
@pytest.mark.parametrize("two_bodies", [True, False], ids=["conflict", "one-body"])
@pytest.mark.parametrize(
    "ordinary_duplicates, expanded",
    [
        ((), True),
        (("first",), True),
        (("second",), True),
        (("first", "second"), True),
        (("first", "second"), False),
    ],
    ids=["cards-only", "first-duplicated", "second-duplicated", "both-duplicated", "a-comparison"],
)
def test_expanded_soa_capture_resolves_primary_after_evidence_arrives(
    tmp_path,
    monkeypatch,
    soa_catalog_event,
    soa_capture,
    arrival,
    two_bodies,
    ordinary_duplicates,
    expanded,
):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    event, opts = soa_catalog_event
    db = opts["database_url"]
    enabled_rule = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"}
    rule = enabled_rule if expanded else None
    raw, page, markdown = _soa_rule_page(
        report_path="replay",
        card_files=("first.pdf", "second.pdf"),
        after_cards="".join(
            f'<a href="/globalassets/assets/files/resources/research-report/2026/{name}.pdf">{TITLE}</a>'
            for name in ordinary_duplicates
        ),
    )
    links = materials.parse_report_links(raw, page, report_rules=enabled_rule)[3]
    first, second = [link["target_url"] for link in links if "soa_file_type" in link]
    expected_positions = len(ordinary_duplicates) + (2 if expanded else 0)
    alternate = TITLE if two_bodies else "A Different Report"
    bodies = {
        first: _cover(TITLE, TITLE, "First version"),
        second: _cover(alternate, alternate, "Second version"),
    }
    raw, sent, state, state_path, capture = soa_capture(raw, page, bodies, report_rules=rule)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(
            *args, **(kwargs | opts), report_rules=rule
        ),
    )
    saved = {}
    for limit in (2, 1) if arrival == "saved-cursor" else (3,):
        offset = len(sent)
        capture(state, limit)
        for url in sent[offset:]:
            if arrival == "hub-delayed" and url == second:
                continue
            saved[url] = _ingest(
                db, tmp_path, url, raw if url == page else bodies[url], markdown=markdown
            )
        runtime._persist_report_observations(state, {"data_root": tmp_path}, db, "soa")
        state = runtime._load_state(state_path)
        if limit == 2 or arrival == "hub-delayed":
            assert [
                row["url"]
                for row in runtime._pending_capture_frontier(
                    state["sites"]["soa"]["catalog_frontier"]
                )
            ] == ([second] if limit == 2 else [])
            [observation] = state["report_capture_rounds"].values()
            if limit == 2:
                [observed_page] = observation["pages"].values()
                assert second in observed_page["scheduled_attachments"]
            else:
                assert observation["finished"]
                assert (
                    observation["fetches"][second]["sha256"]
                    == hashlib.sha256(bodies[second]).hexdigest()
                )
            partial = materials.material_projection_page(0, **opts)
            assert all(not entry["members"] for entry in partial)
            assert {(link["target_url"], link["reason"]) for link in partial[-1]["links"]} == {
                (first, "awaiting_candidate_evidence"),
                (second, "not_in_hub" if limit == 2 else "awaiting_hub_version"),
            }
            assert event(first, saved[first], bodies[first], markdown, "pdf") == (
                "identity_pending",
                False,
                None,
                "pending",
            )

    if arrival == "hub-delayed":
        saved[second] = _ingest(db, tmp_path, second, bodies[second], markdown=markdown)
        runtime._persist_report_observations(state, {"data_root": tmp_path}, db, "soa")

    assert sent == [page, first, second]
    projection = materials.material_projection_page(0, **opts)
    members = [member for entry in projection for member in entry["members"]]
    last = {
        (link["position"], link["target_url"]): link["reason"]
        for entry in projection
        for link in entry["links"]
    }
    assert len(last) == expected_positions
    assert {url for _, url in last} == {first, second}
    if two_bodies:
        assert not members
        assert set(last.values()) == {"conflicting_primary_version"}
        for url in (first, second):
            assert event(url, saved[url], bodies[url], markdown, "pdf") == (
                "identity_pending",
                False,
                None,
                "pending",
            )
    else:
        version = saved[first]["content_version_id"]
        assert {(member["url"], member["role"], member["material_id"]) for member in members} == {
            (page, "introduction", version),
            (first, "body", version),
        }
        assert set(last.values()) == {"verified_source_and_target", "role_unproven"}
        assert event(first, saved[first], bodies[first], markdown, "pdf") == (
            "intake",
            False,
            str(version),
            "related",
        )
        # Ordinary anchors already retain a URL-only Hub wait after an unmatched PDF arrives.
        assert event(second, saved[second], bodies[second], markdown, "pdf") == (
            ("identity_pending", False, None, "pending")
            if arrival == "hub-delayed" and "second" in ordinary_duplicates
            else ("intake", True, str(saved[second]["content_version_id"]), "standalone")
        )


@pytest.mark.parametrize("expanded", [False, True], ids=["ordinary", "enabled-parser"])
def test_expanded_soa_sidecards_leave_one_queued_document_across_resume(soa_capture, expanded):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(
        report_path="replay",
        ordinary='<a href="PDF_ROOTreport.pdf">Download PDF</a>',
        card_files=("report.pdf", "report.pdf", "demo.mp4", "model.xlsm"),
    )
    pdf_url = (
        "https://www.soa.org/globalassets/assets/files/resources/research-report/2026/report.pdf"
    )
    rule = {materials.SOA_DOWNLOAD_CARD_RULE: "enabled"} if expanded else None
    raw, sent, state, state_path, capture = soa_capture(
        raw,
        page,
        {pdf_url: _pdf(b"queued publisher document")},
        report_rules=rule,
        initial_documents=(
            {"kind": "document", "url": pdf_url, "title": "Already queued", "depth": 1},
        ),
    )
    assert capture(state, 1)["budget_exhausted"]
    state = runtime._load_state(state_path)
    frontier = state["sites"]["soa"]["catalog_frontier"]
    pending, *already_discoverable = runtime._pending_capture_frontier(frontier)
    assert pending["url"] == pdf_url
    assert pending["expected_pdf"] is True
    [source] = pending["discovery_metadata"]["catalog_attachment_sources"]
    assert (source["parent_url"], source["parent_sha256"]) == (
        page,
        hashlib.sha256(raw).hexdigest(),
    )
    # The ordinary link collector already sees both kinds of /globalassets/ anchors.
    assert [row["url"].rsplit("/", 1)[-1] for row in already_discoverable] == [
        "demo.mp4",
        "model.xlsm",
    ]
    assert all(not row.get("expected_pdf") for row in already_discoverable)
    assert all(
        not row["discovery_metadata"].get("catalog_page_download") for row in already_discoverable
    )
    resumed = capture(state, 1)
    assert sent == [page, pdf_url]
    assert [row["url"] for row in resumed["downloads"]] == [pdf_url]


SOA_REPORT_PDF = (
    "https://www.soa.org/globalassets/assets/files/resources/research-report/2026/primer.pdf"
)


@pytest.mark.parametrize(
    ("head", "prefix", "metadata", "cover", "language", "label", "confirmed"),
    [
        ("", ("January 2026",), TITLE, (TITLE,), "en", TITLE, True),
        ("", ("January 2026",), TITLE, (TITLE[:25], TITLE[26:]), "en", TITLE, True),
        ("", ("January 2025",), TITLE, (TITLE,), "en", TITLE, False),
        (
            "<meta property='article:published_time' content='2025-01-20'>",
            ("January 2026",),
            TITLE,
            (TITLE,),
            "en",
            TITLE,
            False,
        ),
        ("", ("12",), TITLE, (TITLE,), "en", TITLE, False),
        ("", ("January 2026",), "", (TITLE,), "en", TITLE, False),
        ("", ("January 2026",), f"{TITLE}: A Supplement", (TITLE,), "en", TITLE, False),
        ("", ("January 2026",), TITLE, (f"{TITLE} Supplement",), "en", TITLE, False),
        (
            "",
            ("January 2026",),
            TITLE,
            ("Background and findings", TITLE),
            "en",
            TITLE,
            False,
        ),
        ("", ("January 2026",), TITLE, (TITLE,), "es", TITLE, False),
        ("", ("January 2026",), TITLE, (TITLE,), "", TITLE, False),
        ("", ("January 2026",), TITLE, (TITLE,), "en", "Report translation", False),
        ("", ("January 2026",), TITLE, (TITLE,), "en", "Report appendix", False),
        ("", ("January 2026",), TITLE, (TITLE,), "en", "AI primer", False),
        ("", (), TITLE, (), "en", TITLE, False),
    ],
    ids=[
        "month",
        "multiline",
        "different-cover-year",
        "conflicting-source-year",
        "folio",
        "missing-metadata",
        "metadata-alias",
        "similar-cover",
        "later-mention",
        "language",
        "unknown-language",
        "translation",
        "appendix",
        "weak-label",
        "unreadable",
    ],
)
def test_soa_ordinary_cover_month_needs_exact_report_evidence(
    tmp_path, head, prefix, metadata, cover, language, label, confirmed
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    ordinary = f'<a href="{SOA_REPORT_PDF}">{label}</a>'
    raw, page, _ = _soa_rule_page(card_files=(), ordinary=ordinary)
    raw = raw.replace(b"</head>", head.encode() + b"</head>")
    db = _database(tmp_path, "ordinary-cover")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    pdf = _cover(metadata, *prefix, *cover, language=language) if cover else b"%PDF-1.7\ninvalid"
    saved = _ingest(db, tmp_path, SOA_REPORT_PDF, pdf)
    fetches = {SOA_REPORT_PDF: {"status": "fetched", **_source(SOA_REPORT_PDF, saved)}}

    def run(mode):
        rules = None if mode is None else {materials.SOA_ORDINARY_COVER_RULE: mode}
        return materials.observe_report_page(tmp_path, source, fetches, **opts, report_rules=rules)

    old = run(None)
    assert run("off") == old
    assert old["links"][0]["role"] != "primary"
    actual = run("enabled")
    assert run("observe") == actual
    assert (actual["links"][0]["role"] == "primary") is confirmed
    if confirmed:
        assert actual["links"][0]["status"] == "confirmed"
        assert actual["links"][0]["target_version_id"] == saved["content_version_id"]
        assert actual["links"][0]["target_sha256"] == saved["raw_sha256"]
    assert not materials.material_projection_page(0, **opts)


@pytest.mark.parametrize(
    ("after_title", "response_port", "canonical_port", "published", "confirmed"),
    [
        ((), "", "", "", True),
        (("How New Developments Affect the Work of", "Actuaries"), "", "", "", True),
        ((), ":443", "", "", True),
        ((), "", ":443", "", True),
        ((), "", ":443", "2025-01-20", False),
        ((), "", "", "2025-01-20", False),
        ((), "", ":444", "", False),
        (("Technical Appendix",), "", "", "", False),
        (("Supplementary Material",), "", "", "", False),
        (("Technical Appendix A - Detailed Results",), "", "", "", False),
        (("Supplementary Material - Detailed Results",), "", "", "", False),
        (("Appendix II - Detailed Results",), "", "", "", False),
        (("Supplement 1: Detailed Results",), "", "", "", False),
        (("Supplemental Appendix",), "", "", "", False),
    ],
    ids=[
        "month",
        "ordinary-subtitle",
        "response-default-port",
        "canonical-default-port",
        "canonical-default-port-conflicting-year",
        "no-port-conflicting-year",
        "canonical-nonstandard-port",
        "appendix",
        "supplement",
        "appendix-with-description",
        "supplement-with-description",
        "roman-appendix",
        "numbered-supplement",
        "supplemental-appendix",
    ],
)
def test_soa_ordinary_cover_month_live_and_historical_reuse_existing_introduction(
    tmp_path, after_title, response_port, canonical_port, published, confirmed
):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.local_collection_runtime import _canonical_url
    from tests.test_publication_dates import _cover

    title = "Population Mortality Observations with 2020 Experience"
    raw, page, _ = _soa_rule_page(card_files=(), ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>')
    raw = raw.replace(TITLE.encode(), title.encode())
    if canonical_port:
        declared_url = page.replace("www.soa.org", "www.soa.org" + canonical_port)
        raw = raw.replace(page.encode(), declared_url.encode())
    if published:
        meta = f'<meta property="article:published_time" content="{published}">'
        raw = raw.replace(b"</head>", meta.encode() + b"</head>")
    db = _database(tmp_path, "ordinary-month-parity")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    introduction = _ingest(db, tmp_path, page, raw, title=title)
    source = _source(page, introduction)
    assert materials.observe_report_page(
        tmp_path, source, {}, **opts, live=True, normalize_url=_canonical_url
    )["changed"]
    original = materials.material_projection_page(0, **opts)
    heading = f"{title}:" if after_title else title
    raw_pdf = _cover(title, "January 2026", heading, *after_title)
    pdf = _ingest(db, tmp_path, SOA_REPORT_PDF, raw_pdf, title=title)
    target = {
        "target_url": SOA_REPORT_PDF,
        "resolved_url": SOA_REPORT_PDF,
        "sha256": pdf["raw_sha256"],
        "provenance": "normal_discovery",
    }
    proof = {"schema_version": 1, "pages": [{**source, "targets": [target]}]}
    fetches = {
        SOA_REPORT_PDF: {
            "status": "fetched",
            **_source(SOA_REPORT_PDF, pdf),
            "provenance": "normal_discovery",
        }
    }
    if response_port:
        fetches[SOA_REPORT_PDF]["response_url"] = SOA_REPORT_PDF.replace(
            "www.soa.org", "www.soa.org" + response_port
        )
    rule = materials.SOA_ORDINARY_COVER_RULE
    assert not materials.backfill_materials(tmp_path, **opts, evidence=proof)["matched"]
    historical = materials.backfill_materials(
        tmp_path, **opts, evidence=proof, report_rules={rule: "enabled"}
    )
    assert (
        materials.backfill_materials(
            tmp_path, **opts, evidence=proof, apply=True, report_rules={rule: "observe"}
        )
        == historical
    )
    assert materials.material_projection_page(0, **opts) == original
    live = materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        live=True,
        normalize_url=_canonical_url,
        report_rules={rule: "enabled"},
    )
    [link] = live["links"]
    assert link["target_sha256"] == pdf["raw_sha256"]
    assert link["target_version_id"] == pdf["content_version_id"]
    assert link["response_url"] == fetches[SOA_REPORT_PDF].get("response_url")
    assert historical["matched" if confirmed else "pending"] == [{**link, "response_url": None}]
    assert (link["status"], link["role"]) == (
        ("confirmed", "primary") if confirmed else ("pending", "unclassified")
    )
    new_members = [
        member
        for event in materials.material_projection_page(original[-1]["revision"], **opts)
        for member in event["members"]
    ]
    assert [member["material_id"] for member in new_members] == (
        [introduction["content_version_id"]] if confirmed else []
    )
    assert not materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        live=True,
        normalize_url=_canonical_url,
        report_rules={rule: "enabled"},
    )["changed"]


@pytest.mark.parametrize("year", [None, "2025", "2026"])
def test_soa_ordinary_cover_month_reads_equal_page_references(year):
    import json

    from ai_actuarial import report_materials as materials

    raw, page, _ = _soa_rule_page(card_files=(), ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>')
    explicit_port = page.replace("www.soa.org", "www.soa.org:443")
    raw = raw.replace(page.encode(), explicit_port.encode())
    metadata = f'<meta property="og:url" content="{page}">'
    if year:
        page_date = {
            "@type": "WebPage",
            "url": page,
            "name": TITLE,
            "datePublished": f"{year}-01-20",
        }
        metadata += f'<script type="application/ld+json">{json.dumps(page_date)}</script>'
    raw = raw.replace(b"</head>", metadata.encode() + b"</head>")
    assert materials._soa_ordinary_cover_year(raw, page, TITLE) == (
        None if year == "2025" else "2026"
    )


@pytest.mark.parametrize(
    "case",
    [
        "canonical",
        "foreign-page",
        "link",
        "redirect",
        "cross-year-redirect",
        "response",
        "nonstandard-port",
        "nonofficial",
        "sha",
    ],
)
def test_soa_ordinary_cover_month_requires_verified_source_and_official_target(tmp_path, case):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    foreign = SOA_REPORT_PDF.replace("www.soa.org", "reports.example.org")
    target = foreign if case == "link" else SOA_REPORT_PDF
    resolved = foreign if case in {"link", "redirect"} else target
    if case == "cross-year-redirect":
        resolved = target.replace("/2026/", "/2025/")
    raw, page, _ = _soa_rule_page(card_files=(), ordinary=f'<a href="{target}">{TITLE}</a>')
    if case == "canonical":
        raw = raw.replace(
            page.encode(), b"https://www.soa.org/resources/research-reports/2026/other/"
        )
    if case == "foreign-page":
        new_page = page.replace("www.soa.org", "reports.example.org")
        raw, page = raw.replace(page.encode(), new_page.encode()), new_page
    db = _database(tmp_path, "ordinary-scope")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    cover_month = "December 2025" if case == "cross-year-redirect" else "January 2026"
    pdf = _ingest(db, tmp_path, resolved, _cover(TITLE, cover_month, TITLE))
    fetch = {"status": "fetched", **_source(resolved, pdf)}
    if case == "response":
        fetch["response_url"] = foreign
    if case == "nonstandard-port":
        fetch["response_url"] = SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:444")
    if case == "nonofficial":
        fetch["response_url"] = SOA_REPORT_PDF.replace("/research-report/", "/other/")
    if case == "sha":
        fetch["sha256"] = "0" * 64
    [link] = materials.observe_report_page(
        tmp_path,
        source,
        {target: fetch},
        **opts,
        live=True,
        report_rules={materials.SOA_ORDINARY_COVER_RULE: "enabled"},
    )["links"]
    assert (link["role"], link["status"]) == ("unclassified", "pending")
    if case == "cross-year-redirect":
        assert link["resolved_url"] == resolved and link["target_sha256"] == pdf["raw_sha256"]
        assert link["original_format"]["observed_type"] == "pdf"
    assert not any(event["members"] for event in materials.material_projection_page(0, **opts))


@pytest.mark.parametrize(
    "rival", ["missing", "awaiting-sha", "different", "same", "older", "conflict", "aliases"]
)
def test_soa_ordinary_cover_month_waits_for_competing_exact_versions(tmp_path, rival):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    other = SOA_REPORT_PDF.replace("primer.pdf", "revised.pdf")
    alias = SOA_REPORT_PDF.replace("primer.pdf", "also-primer.pdf")
    ordinary = f'<a href="{SOA_REPORT_PDF}">{TITLE}</a><a href="{other}">{TITLE}</a>'
    if rival == "aliases":
        ordinary += f'<a href="{alias}">{TITLE}</a>'
    raw, page, _ = _soa_rule_page(card_files=(), ordinary=ordinary)
    db = _database(tmp_path, "ordinary-rival")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    first = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    fetches = {SOA_REPORT_PDF: {"status": "fetched", **_source(SOA_REPORT_PDF, first)}}
    if rival == "aliases":
        fetches[alias] = fetches[SOA_REPORT_PDF].copy()
    elif rival == "awaiting-sha":
        fetches[other] = {"status": "fetched", "url": other, "sha256": "0" * 64}
    elif rival != "missing":
        other_title = (
            "A Different Study of Generative AI" if rival in {"different", "conflict"} else TITLE
        )
        other_cover = TITLE if rival == "conflict" else other_title
        month = "December 2025" if rival == "older" else "February 2026"
        second = _ingest(db, tmp_path, other, _cover(other_title, month, other_cover))
        fetches[other] = {"status": "fetched", **_source(other, second)}
    rules = {materials.SOA_ORDINARY_COVER_RULE: "enabled"}
    historical = materials.observe_report_page(
        tmp_path, source, fetches, **opts, report_rules=rules
    )
    live = materials.observe_report_page(
        tmp_path, source, fetches, **opts, report_rules=rules, live=True
    )
    assert historical["links"] == live["links"]
    assert {link["target_url"] for link in live["links"] if link["status"] == "confirmed"} == (
        {SOA_REPORT_PDF} if rival == "different" else set()
    )
    assert bool(
        [
            row
            for event in materials.material_projection_page(0, **opts)
            for row in event["members"]
            if row["role"] == "body"
        ]
    ) == (rival == "different")


@pytest.mark.parametrize("enabled", [False, True])
def test_soa_ordinary_cover_month_keeps_capture_requests_and_receipt(
    tmp_path, monkeypatch, soa_catalog_event, soa_capture, enabled
):
    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    _, opts = soa_catalog_event
    db = opts["database_url"]
    rules = {materials.SOA_ORDINARY_COVER_RULE: "enabled"} if enabled else None
    raw, page, markdown = _soa_rule_page(
        card_files=(), ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>'
    )
    pdf = _cover(TITLE, "December 2026", TITLE)
    raw, sent, state, _, capture = soa_capture(raw, page, {SOA_REPORT_PDF: pdf}, report_rules=rules)
    monkeypatch.setattr(
        runtime,
        "observe_report_page",
        lambda *args, **kwargs: materials.observe_report_page(
            *args, **(kwargs | opts), report_rules=rules
        ),
    )
    capture(state, 2)
    assert sent == [page, SOA_REPORT_PDF]
    saved_page = _ingest(db, tmp_path, page, raw, markdown=markdown)
    saved_pdf = _ingest(db, tmp_path, SOA_REPORT_PDF, pdf, markdown=markdown)
    receipt_key = runtime._target_ack_key("overseas", saved_pdf)
    receipt = {
        "status": "acknowledged",
        "first_seen": "2026-12-12T13:00:00Z",
        "ready_pending": False,
    }
    state["target_acks"] = {receipt_key: receipt.copy()}

    def observations():
        with hub._connect(db) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT content_version_id, imported_at, legacy_metadata_json "
                "FROM source_file_observations JOIN source_snapshots USING (source_snapshot_id) "
                "ORDER BY content_version_id, source_snapshot_id"
            )
            return cursor.fetchall()

    originals = observations()
    assert originals and saved_page["content_version_id"] == originals[0][0]
    runtime._persist_report_observations(state, {"data_root": tmp_path}, db, "soa")
    assert state["target_acks"] == {receipt_key: receipt}
    assert observations() == originals
    assert sent == [page, SOA_REPORT_PDF]
    version_id = saved_pdf["content_version_id"]
    membership = materials.catalog_material_members([version_id], db, schema=opts["schema"])
    assert membership[str(version_id)]["role"] == ("body" if enabled else None)
    assert membership[str(version_id)]["material_id"] == (str(version_id) if enabled else None)


@pytest.mark.parametrize("canonical_port", ["", ":443"])
@pytest.mark.parametrize("card_proof", ["damaged", "different", "same-title"])
def test_soa_ordinary_cover_month_checks_competing_expanded_pdf_card(
    tmp_path, card_proof, canonical_port
):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.local_collection_runtime import _canonical_url
    from tests.test_publication_dates import _cover

    raw, page, _ = _soa_rule_page(ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>')
    raw = raw.replace(b' aria-label="Open PDF Document"', b"")
    if canonical_port:
        declared_page = page.replace("www.soa.org", "www.soa.org" + canonical_port)
        raw = raw.replace(page.encode(), declared_page.encode())
    rules = {
        materials.SOA_ORDINARY_COVER_RULE: "enabled",
        materials.SOA_DOWNLOAD_CARD_RULE: "enabled",
    }
    assert len(materials.parse_report_links(raw, page)[3]) == 1
    _, card = materials.parse_report_links(
        raw, page, normalize_url=_canonical_url, report_rules=rules
    )[3]
    assert card["soa_file_type"] == "pdf" and card["publisher_primary"]
    card_url = card["target_url"]
    db = _database(tmp_path, "ordinary-with-card")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    body = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    other_title = "A Different Study of Generative AI"
    card_pdf = {
        "damaged": b"%PDF-1.7\ninvalid",
        "different": _cover(other_title, other_title),
        "same-title": _cover(TITLE, TITLE),
    }[card_proof]
    candidate = _ingest(db, tmp_path, card_url, card_pdf)
    fetches = {
        SOA_REPORT_PDF: {"status": "fetched", **_source(SOA_REPORT_PDF, body)},
        card_url: {"status": "fetched", **_source(card_url, candidate)},
    }
    historical = materials.observe_report_page(
        tmp_path, source, fetches, **opts, report_rules=rules
    )
    live = materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        report_rules=rules,
        live=True,
        normalize_url=_canonical_url,
    )
    ordinary, other = live["links"]
    if canonical_port and card_proof == "damaged":
        assert historical["links"] == [ordinary]
    else:
        assert historical["links"] == live["links"]
    assert (ordinary["status"], ordinary["role"]) == (
        ("confirmed", "primary") if card_proof == "different" else ("pending", "unclassified")
    )
    assert (other["status"], other["role"]) == ("pending", "unclassified")
    if card_proof == "same-title":
        assert ordinary["reason"] == other["reason"] == "conflicting_primary_version"


@pytest.mark.parametrize("previously_confirmed", [False, True])
def test_soa_ordinary_cover_month_competes_with_old_title_proof(tmp_path, previously_confirmed):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    standard = SOA_REPORT_PDF.replace("primer.pdf", "standard.pdf")
    raw, page, _ = _soa_rule_page(
        card_files=(),
        ordinary=f'<a href="{standard}">{TITLE}</a><a href="{SOA_REPORT_PDF}">{TITLE}</a>',
    )
    db = _database(tmp_path, "ordinary-with-legacy")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    old = _ingest(db, tmp_path, standard, _cover(TITLE, TITLE))
    month = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    fetches = {
        standard: {"status": "fetched", **_source(standard, old)},
        SOA_REPORT_PDF: {"status": "fetched", **_source(SOA_REPORT_PDF, month)},
    }
    baseline = materials.observe_report_page(
        tmp_path, source, fetches, **opts, live=previously_confirmed
    )
    assert [(link["status"], link["role"]) for link in baseline["links"]] == [
        ("confirmed", "primary"),
        ("pending", "unclassified"),
    ]
    rules = {materials.SOA_ORDINARY_COVER_RULE: "enabled"}
    historical = materials.observe_report_page(
        tmp_path, source, fetches, **opts, report_rules=rules
    )
    live = materials.observe_report_page(
        tmp_path, source, fetches, **opts, report_rules=rules, live=True
    )
    assert historical["links"] == live["links"]
    assert [(link["status"], link["reason"]) for link in live["links"]] == [
        ("pending", "conflicting_primary_version")
    ] * 2
    members = materials.catalog_material_members(
        [old["content_version_id"], month["content_version_id"]], db, schema=opts["schema"]
    )
    old_member = members[str(old["content_version_id"])]
    assert old_member["role"] == ("body" if previously_confirmed else None)
    assert old_member["material_id"] == (
        str(old["content_version_id"]) if previously_confirmed else None
    )
    assert old_member["relationship_pending"] is not previously_confirmed
    assert members[str(month["content_version_id"])]["material_id"] is None


@pytest.mark.parametrize(
    "case",
    ["one-proof", "two-distinct-shas", "third-unseen", "unanchored-port", "unanchored-plain"],
)
def test_soa_ordinary_cover_month_reuses_equivalent_exact_capture(tmp_path, case):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.local_collection_runtime import _canonical_url
    from tests.test_publication_dates import _cover

    explicit = SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:443")
    unknown = SOA_REPORT_PDF.replace("primer.pdf", "unseen.pdf")
    unanchored = {"unanchored-port": explicit, "unanchored-plain": SOA_REPORT_PDF}.get(case)
    links = [href for href in (SOA_REPORT_PDF, explicit) if href != unanchored]
    if case == "third-unseen":
        links.append(unknown)
    raw, page, _ = _soa_rule_page(
        ordinary="".join(f'<a href="{url}">{TITLE}</a>' for url in links), card_files=()
    )
    db = _database(tmp_path, "ordinary-aliased-capture")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    first = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    saved = {unanchored or SOA_REPORT_PDF: first}
    if case == "two-distinct-shas":
        saved[explicit] = _ingest(
            db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "February 2026", TITLE)
        )
    fetches = {
        endpoint: {"status": "fetched", **_source(SOA_REPORT_PDF, receipt)}
        for endpoint, receipt in saved.items()
    }
    targets = [
        {
            "target_url": endpoint,
            "resolved_url": SOA_REPORT_PDF,
            "sha256": receipt["raw_sha256"],
            "provenance": "normal_discovery",
        }
        for endpoint, receipt in saved.items()
    ]
    proof = {"schema_version": 1, "pages": [{**source, "targets": targets}]}
    rules = {materials.SOA_ORDINARY_COVER_RULE: "enabled"}
    historical = materials.backfill_materials(tmp_path, **opts, evidence=proof, report_rules=rules)
    if unanchored:
        applied = materials.backfill_materials(
            tmp_path, **opts, evidence=proof, apply=True, report_rules=rules
        )
        for result in (historical, applied):
            assert not result["matched"]
            [pending] = [
                row for row in result["pending"] if row["reason"] == "source_anchor_unmatched"
            ]
            assert (pending["target_url"], pending["reason"]) == (
                unanchored,
                "source_anchor_unmatched",
            )
        version = first["content_version_id"]
        assert (
            materials.catalog_material_members([version], db, schema=opts["schema"])[str(version)][
                "role"
            ]
            is None
        )
        targets[0]["target_url"] = links[0]
        historical = materials.backfill_materials(
            tmp_path, **opts, evidence=proof, report_rules=rules
        )
        assert not historical["pending"]
        fetches = {SOA_REPORT_PDF: fetches[unanchored]}
    live = materials.observe_report_page(
        tmp_path,
        source,
        fetches,
        **opts,
        live=True,
        normalize_url=_canonical_url,
        report_rules=rules,
    )["links"]
    archived = sorted(
        historical["matched"] + historical["pending"] + historical["missing"],
        key=lambda edge: edge["position"],
    )
    fields = ("href", "resolved_url", "target_sha256", "target_version_id", "role", "status")
    observed = [tuple(link[k] for k in fields) for link in live]
    from_archive = [tuple(link[k] for k in fields) for link in archived]
    assert observed == from_archive
    if case == "one-proof" or unanchored:
        assert [link["target_version_id"] for link in live] == [first["content_version_id"]] * len(
            links
        )
        assert len(historical["matched"]) == len(links)
    else:
        assert not historical["matched"]
        assert not any(link["status"] == "confirmed" for link in live)
        if case == "two-distinct-shas":
            assert [edge["target_sha256"] for edge in live] == [
                receipt["raw_sha256"] for receipt in saved.values()
            ]


@pytest.mark.parametrize(
    ("subject", "year", "linked"),
    [
        ("plain", "2025", True),
        ("default-port", "2025", True),
        ("default-port", "2026", True),
        ("id-and-url", "2025", True),
        ("other-path", "2025", False),
        ("other-port", "2025", False),
        ("other-host", "2025", False),
    ],
)
def test_soa_ordinary_cover_month_reads_only_linked_report_dates(subject, year, linked):
    import json

    from ai_actuarial import report_materials as materials
    from ai_actuarial.publication_dates import extract_original_dates

    raw, page, _ = _soa_rule_page(card_files=(), ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>')
    references = {
        "plain": SOA_REPORT_PDF,
        "default-port": SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:443"),
        "id-and-url": SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:443"),
        "other-path": SOA_REPORT_PDF.replace("primer.pdf", "different-report.pdf"),
        "other-port": SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:444"),
        "other-host": SOA_REPORT_PDF.replace("www.soa.org", "different.example.org"),
    }
    record = {
        "@type": "Report",
        "name": TITLE,
        "url": references[subject],
        "datePublished": f"{year}-01-20",
    }
    if subject == "id-and-url":
        record["@id"] = SOA_REPORT_PDF
    script = f'<script type="application/ld+json">{json.dumps(record)}</script>'
    raw = raw.replace(b"</head>", script.encode() + b"</head>")
    assert bool(extract_original_dates(raw, page, TITLE)["evidence"]) == (subject == "plain")
    dates = extract_original_dates(raw, page, TITLE, normalize_html_url=materials._soa_https_url)
    if linked:
        [fact] = dates["evidence"]
        assert fact["value"] == f"{year}-01-20"
        assert fact["described_url"] in {record["url"], record.get("@id")}
    else:
        assert not dates["evidence"]
    assert materials._soa_ordinary_cover_year(raw, page, TITLE) == (
        None if linked and year == "2025" else "2026"
    )


@pytest.mark.parametrize("mode", ["history", "live"])
@pytest.mark.parametrize("repeat_with_port", [False, True], ids=["single-link", "equivalent-links"])
def test_soa_ordinary_cover_month_keeps_earlier_introduction_id(tmp_path, mode, repeat_with_port):
    from ai_actuarial import report_materials as materials
    from ai_actuarial.local_collection_runtime import _canonical_url
    from tests.test_publication_dates import _cover

    urls = [SOA_REPORT_PDF]
    if repeat_with_port:
        urls.append(SOA_REPORT_PDF.replace("www.soa.org", "www.soa.org:443"))
    raw, page, _ = _soa_rule_page(
        ordinary="".join(f'<a href="{url}">{TITLE}</a>' for url in urls), card_files=()
    )
    if repeat_with_port:
        declared_page = page.replace("www.soa.org", "www.soa.org:443")
        raw = raw.replace(page.encode(), declared_page.encode())
    db = _database(tmp_path, "ordinary-alias-prior-intro")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    old = _ingest(db, tmp_path, page, raw)
    assert materials.observe_report_page(
        tmp_path, _source(page, old), {}, **opts, normalize_url=_canonical_url, live=True
    )["changed"]

    revised = raw.replace(b"</head>", b'<meta name="application-name" content="SOA"></head>')
    current = _ingest(db, tmp_path, page, revised)
    pdf = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    source = _source(page, current)
    fetch = {"status": "fetched", **_source(SOA_REPORT_PDF, pdf)}
    fetches = {SOA_REPORT_PDF: fetch}
    proof = {
        "schema_version": 1,
        "pages": [
            {
                **source,
                "targets": [
                    {
                        "target_url": SOA_REPORT_PDF,
                        "resolved_url": fetch["url"],
                        "sha256": fetch["sha256"],
                        "provenance": "normal_discovery",
                    },
                ],
            }
        ],
    }
    rules = {materials.SOA_ORDINARY_COVER_RULE: "enabled"}

    assert not materials.backfill_materials(tmp_path, **opts, evidence=proof)["matched"]
    assert all(
        link["status"] != "confirmed"
        for link in materials.observe_report_page(
            tmp_path, source, fetches, **opts, normalize_url=_canonical_url
        )["links"]
    )
    if mode == "history":
        edges = materials.backfill_materials(
            tmp_path,
            **opts,
            after=old["content_version_id"],
            apply=True,
            evidence=proof,
            report_rules=rules,
        )["matched"]
    else:
        edges = materials.observe_report_page(
            tmp_path,
            source,
            fetches,
            **opts,
            normalize_url=_canonical_url,
            live=True,
            report_rules=rules,
        )["links"]
    assert [link["href"] for link in edges] == urls
    assert all(
        link["status"] == "confirmed"
        and link["target_sha256"] == pdf["raw_sha256"]
        and link["resolved_url"] == SOA_REPORT_PDF
        for link in edges
    )
    version_ids = [row["content_version_id"] for row in (old, current, pdf)]
    members = materials.catalog_material_members(version_ids, db, schema=opts["schema"])
    assert [members[str(version_id)]["material_id"] for version_id in version_ids] == [
        str(old["content_version_id"])
    ] * 3


def test_soa_ordinary_cover_month_and_expanded_cards_can_run_independently(tmp_path):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    cards = materials.SOA_DOWNLOAD_CARD_RULE
    covers = materials.SOA_ORDINARY_COVER_RULE
    raw, page, _ = _soa_rule_page(
        ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>', card_files=("workbook.xlsx",)
    )
    db = _database(tmp_path, "soa-independent-rules")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    pdf = _ingest(db, tmp_path, SOA_REPORT_PDF, _cover(TITLE, "January 2026", TITLE))
    fetch = {"status": "fetched", **_source(SOA_REPORT_PDF, pdf)}
    fetches = {SOA_REPORT_PDF: fetch}
    cases = [
        ({cards: "enabled"}, False, True),
        (None, False, False),
        ({cards: "off", covers: "off"}, False, False),
        ({cards: "enabled", covers: "off"}, False, True),
        ({covers: "enabled"}, True, False),
        ({cards: "off", covers: "enabled"}, True, False),
        ({cards: "enabled", covers: "enabled"}, True, True),
    ]
    for rules, primary, workbook in cases:
        [link, *attachments] = materials.observe_report_page(
            tmp_path, source, fetches, **opts, report_rules=rules
        )["links"]
        assert (link["role"] == "primary") is primary, rules
        assert bool(attachments) is workbook, rules

    enabled = {cards: "enabled", covers: "enabled"}
    preview = materials.observe_report_page(tmp_path, source, fetches, **opts, report_rules=enabled)
    assert (
        materials.observe_report_page(
            tmp_path,
            source,
            fetches,
            **opts,
            live=True,
            apply=True,
            report_rules=enabled | {covers: "observe"},
        )
        == preview
    )
    proof = {
        "schema_version": 1,
        "pages": [
            {
                **source,
                "targets": [
                    {
                        "target_url": SOA_REPORT_PDF,
                        "resolved_url": fetch["url"],
                        "sha256": fetch["sha256"],
                        "provenance": "normal_discovery",
                    }
                ],
            }
        ],
    }
    assert materials.backfill_materials(
        tmp_path, **opts, apply=True, evidence=proof, report_rules={covers: "observe"}
    )["matched"]
    assert not materials.material_projection_page(0, **opts)


def test_soa_ordinary_cover_month_rule_key_validation_and_mixed_comparison(monkeypatch):
    from ai_actuarial import report_materials as materials

    cards = materials.SOA_DOWNLOAD_CARD_RULE
    covers = materials.SOA_ORDINARY_COVER_RULE
    raw, page, _ = _soa_rule_page(
        ordinary=f'<a href="{SOA_REPORT_PDF}">{TITLE}</a>', card_files=("workbook.xlsx",)
    )
    assert materials.parse_report_links(raw, page, report_rules={covers: "off"})
    with pytest.raises(ValueError, match="Unknown report rule: soa-ordinary-cover-month@2"):
        materials.parse_report_links(
            raw, page, report_rules={"soa-ordinary-cover-month@2": "enabled"}
        )
    with pytest.raises(ValueError, match="Unknown report rule mode"):
        materials.parse_report_links(raw, page, report_rules={covers: "silent"})

    candidate = {cards: "observe", covers: "enabled"}
    report = materials.compare_report_rules(raw, page, candidate_rules=candidate)
    assert report == materials.compare_report_rules(
        raw, page, candidate_rules=candidate | {cards: "enabled"}
    )
    assert any(change["after"].get("soa_file_type") == "xlsx" for change in report["changes"])

    port = page.replace("www.soa.org", "www.soa.org:443")
    seen = []
    parse = materials.parse_report_links

    def record_rules(*args, **kwargs):
        seen.append(kwargs["report_rules"])
        return parse(*args, **kwargs)

    with monkeypatch.context() as recording:
        recording.setattr(materials, "parse_report_links", record_rules)
        materials.compare_report_rules(raw, page, candidate_rules=candidate)
    assert seen == [{}, {cards: "enabled", covers: "enabled"}]

    standalone, _, markdown = _soa_rule_page(card_files=())
    standalone = standalone.replace(page.encode(), port.encode())
    assert materials.parse_report_links(standalone, page, report_rules={covers: "observe"}) == (
        materials.parse_report_links(standalone, page)
    )
    assert not materials.catalog_standalone_html_body(
        standalone, page, markdown, report_rules={covers: "observe"}
    )
    assert not materials.catalog_standalone_html_body(
        standalone, page, markdown, report_rules={covers: "enabled"}
    )


@pytest.mark.parametrize("legacy_path", [False, True], ids=["official", "outside-cover-rule"])
def test_soa_ordinary_cover_month_does_not_enable_generic_historical_body(tmp_path, legacy_path):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    target = SOA_REPORT_PDF
    if legacy_path:
        target = target.replace("/resources/research-report/", "/research/projects/")
    raw, page, _ = _soa_rule_page(card_files=(), ordinary=f'<a href="{target}">{TITLE}</a>')
    port_page = page.replace("www.soa.org", "www.soa.org:443")
    raw = raw.replace(page.encode(), port_page.encode())
    db = _database(tmp_path, "soa-generic-cover")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    source = _source(page, _ingest(db, tmp_path, page, raw))
    pdf = _ingest(db, tmp_path, target, _cover(TITLE, TITLE))
    proof = {
        "schema_version": 1,
        "pages": [
            {
                **source,
                "targets": [
                    {
                        "target_url": target,
                        "resolved_url": target,
                        "sha256": pdf["raw_sha256"],
                        "provenance": "normal_discovery",
                    }
                ],
            }
        ],
    }
    cards, covers = materials.SOA_DOWNLOAD_CARD_RULE, materials.SOA_ORDINARY_COVER_RULE
    baseline = materials.backfill_materials(tmp_path, **opts, evidence=proof)
    assert not baseline["matched"]
    assert baseline == materials.backfill_materials(
        tmp_path, **opts, evidence=proof, report_rules={cards: "enabled"}
    )
    for rules in ({covers: "enabled"}, {cards: "enabled", covers: "enabled"}):
        assert not materials.backfill_materials(
            tmp_path, **opts, evidence=proof, apply=True, report_rules=rules
        )["matched"]
        assert not any(event["members"] for event in materials.material_projection_page(0, **opts))
        assert materials.parse_report_links(raw, page, report_rules=rules) == (
            materials.parse_report_links(raw, page)
        )


@pytest.mark.parametrize(
    ("case", "expected_reasons"),
    [
        ("weak", {"anchor_title_unproven"}),
        ("archive", {"anchor_title_unproven", "multiple_linked_files"}),
        ("confirmed_html", {"anchor_title_unproven"}),
        ("pending_pdf", {"anchor_title_unproven", "multiple_linked_files"}),
        ("competition", {"multiple_primary_candidates"}),
        ("competition_opaque", {"multiple_primary_candidates"}),
        ("abstract", {"abstract"}),
        ("translation", {"translation", "language_conflict"}),
        ("compilation", {"compilation_part"}),
        ("year", {"title_year_conflict", "metadata_title_mismatch", "cover_title_unproven"}),
        (
            "cover_year_empty",
            {"title_year_conflict", "metadata_title_missing", "cover_title_unproven"},
        ),
        ("cover_year_stale", {"title_year_conflict", "cover_title_unproven"}),
        ("cover_publication_date", {"anchor_title_unproven"}),
        ("cover_other_title", {"cover_title_unproven"}),
        ("cover_prose", {"cover_title_unproven"}),
        ("cover_related", {"cover_title_unproven"}),
        ("cover_related_year", {"cover_title_unproven"}),
        ("cover_wrapped", {"anchor_title_unproven"}),
        ("revision", {"multiple_target_versions"}),
        ("unlinked", None),
        ("wrong_hash", None),
        ("wrong_url", None),
    ],
)
def test_linked_pdf_title_evidence_is_only_in_local_preview(
    tmp_path, monkeypatch, case, expected_reasons
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    title = "Mortality Experience Study for 2025"
    competing = case in {"competition", "competition_opaque"}
    label = {
        "competition": "Full Report",
        "competition_opaque": "Full Report",
        "abstract": "Executive Summary",
        "translation": "Spanish Translation",
        "compilation": "Essay Collection",
    }.get(case, "Mortality Experience")
    other = PDF.replace(".pdf", "-other.pdf")
    links = [] if case == "unlinked" else [(PDF, label), (PDF, label)]
    if case == "competition_opaque":
        other = "https://www.soa.org/research/download?document=2"
    if competing:
        links.append((other, "Full Report"))
    if case == "archive":
        links.append((PDF.replace(".pdf", "-data.zip"), "Data Download"))
    if case in {"confirmed_html", "pending_pdf"}:
        links.append((other, "Open PDF"))
    db = _database(tmp_path, "linked-title-review")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    intro = _ingest(db, tmp_path, PAGE, _page(links=links, title=title), content_type="text/html")
    earlier_title = title.replace("2025", "2024")
    pdf_title = {"year": earlier_title, "cover_year_empty": ""}.get(case, title)
    cover_title = {
        "year": earlier_title,
        "cover_year_empty": earlier_title,
        "cover_year_stale": earlier_title,
        "cover_other_title": "Retirement Experience Study for 2024",
        "cover_prose": f"For more details see the {earlier_title} from last year.",
    }.get(case, title)
    cover_date = "February 2024" if case == "cover_publication_date" else "February 2025"
    cover = {
        "cover_related": ("Pension Experience Study for 2025", "Related report:", title),
        "cover_related_year": (
            "Pension Experience Study for 2025",
            "Related report:",
            earlier_title,
        ),
        "cover_wrapped": (cover_date, "Mortality Experience", "Study for 2025"),
    }.get(case, (cover_date, cover_title))
    expected_title_lines = {
        "cover_related": [],
        "cover_related_year": [],
        "cover_wrapped": [
            {"line": 2, "text": "Mortality Experience"},
            {"line": 3, "text": "Study for 2025"},
        ],
    }.get(case, [{"line": 2, "text": title}] if cover_title == title else [])
    language = "es" if case == "translation" else "en"
    original = _ingest(db, tmp_path, PDF, _cover(pdf_title, *cover, language=language))
    proof_url = PDF
    proof_sha = original["raw_sha256"]
    if case == "revision":
        _ingest(db, tmp_path, PDF, _cover(title, title, "Revision"))
    if case == "wrong_hash":
        proof_sha = "1" * 64
    if case == "wrong_url":
        proof_url = other
        proof_sha = _ingest(db, tmp_path, other, _cover(title, title))["raw_sha256"]
    source = _source(PAGE, intro)
    fetches = {PDF: {"status": "fetched", "url": proof_url, "sha256": proof_sha}}
    if case == "competition_opaque":
        opaque = _ingest(db, tmp_path, other, _cover(title, title))
        fetches[other] = {"status": "fetched", **_source(other, opaque)}
    if case == "confirmed_html":
        html = _ingest(db, tmp_path, other, _page(url=other, links=[]), content_type="text/html")
        fetches[other] = {"status": "fetched", **_source(other, html)}
    baseline = materials.observe_report_page(tmp_path, source, fetches, **opts)

    def publisher_scan(*_args):
        pytest.fail("linked evidence may use only the exact captured PDF")

    monkeypatch.setattr(materials, "_publisher_pdfs", publisher_scan)
    mode = {materials.SOA_LINKED_TITLE_RULE: "enabled"}
    preview = materials.observe_report_page(tmp_path, source, fetches, report_rules=mode, **opts)
    assert preview == materials.observe_report_page(
        tmp_path, source, fetches, report_rules=mode, **opts
    )
    suggestions = preview.pop("linked_pdf_suggestions", [])
    assert preview == baseline
    assert not materials.material_projection_page(0, **opts)
    if expected_reasons is None:
        assert not suggestions
        return

    hint = suggestions[0]
    assert hint["target_url"] == PDF
    assert hint["target_sha256"] == original["raw_sha256"]
    assert hint["target_version_id"] == original["content_version_id"]
    assert hint["page_version_id"] == intro["content_version_id"]
    assert hint["file_count"] == (2 if competing or case in {"archive", "pending_pdf"} else 1)
    assert hint["primary_candidate_count"] == (2 if competing else int(case == "pending_pdf"))
    if case == "confirmed_html":
        assert "multiple_linked_files" not in hint["reasons"]
        assert any(item["reason"] == "returned_html" for item in baseline["links"])
    if case == "competition_opaque":
        assert {item["target_url"] for item in suggestions} == {PDF, other}
        assert all("multiple_primary_candidates" in item["reasons"] for item in suggestions)
    assert hint["metadata_title"] == pdf_title
    assert hint["metadata_matches"] == (pdf_title == title)
    assert hint["pdf_language"] == language
    assert hint["cover_lines"] == expected_title_lines
    assert hint["cover_title_matches"] == bool(expected_title_lines)
    cover_year_conflict = cover_title == earlier_title
    assert ("title_year_conflict" in hint["reasons"]) == cover_year_conflict
    assert hint.get("cover_year_conflict_lines", []) == (
        [{"line": 2, "text": earlier_title}] if cover_year_conflict else []
    )
    assert expected_reasons <= set(hint["reasons"])

    proof = {
        "schema_version": 1,
        "pages": [
            {
                **source,
                "targets": [
                    {
                        "target_url": target,
                        "resolved_url": capture["url"],
                        "sha256": capture["sha256"],
                        "provenance": "offline_fixture",
                    }
                    for target, capture in fetches.items()
                ],
            }
        ],
    }
    archive = materials.backfill_materials(tmp_path, evidence=proof, **opts)
    assert archive["linked_pdf_suggestions"] == suggestions
    off = materials.backfill_materials(
        tmp_path, evidence=proof, report_rules={materials.SOA_LINKED_TITLE_RULE: "off"}, **opts
    )
    observed = materials.backfill_materials(
        tmp_path,
        evidence=proof,
        report_rules={materials.SOA_LINKED_TITLE_RULE: "observe"},
        apply=True,
        **opts,
    )
    assert observed == archive
    assert {k: v for k, v in archive.items() if k != "linked_pdf_suggestions"} == off
    assert not materials.material_projection_page(0, **opts)


@pytest.mark.parametrize("other_kind", ["translation", "html", "pending", "english"])
def test_linked_pdf_competition_reads_verified_files_and_keeps_pending_proof(tmp_path, other_kind):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    second = PDF.replace(".pdf", "-second.pdf")
    db = _database(tmp_path, "linked-competition")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page = _ingest(
        db,
        tmp_path,
        PAGE,
        _page(links=[(PDF, "Full Report"), (second, "Full Report")]),
        content_type="text/html",
    )
    original = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE))
    if other_kind == "pending":
        other = {"raw_sha256": "1" * 64}
    elif other_kind == "html":
        other = _ingest(db, tmp_path, second, _page(url=second, links=[]), content_type="text/html")
    else:
        language = "es" if other_kind == "translation" else "en"
        other = _ingest(
            db, tmp_path, second, _cover(TITLE, TITLE, "Other version", language=language)
        )
    fetches = {
        url: {"status": "fetched", **_source(url, receipt)}
        for url, receipt in ((PDF, original), (second, other))
    }
    source = _source(PAGE, page)
    baseline = materials.observe_report_page(tmp_path, source, fetches, **opts)
    preview = materials.observe_report_page(
        tmp_path, source, fetches, report_rules={materials.SOA_LINKED_TITLE_RULE: "enabled"}, **opts
    )
    suggestions = preview.pop("linked_pdf_suggestions", [])
    assert preview == baseline
    assert not materials.material_projection_page(0, **opts)
    if other_kind == "html":
        assert not suggestions
    elif other_kind == "translation":
        [hint] = suggestions
        assert hint["target_url"] == second
        assert hint["primary_candidate_count"] == 1
        assert {"translation", "language_conflict"} <= set(hint["reasons"])
        assert "multiple_primary_candidates" not in hint["reasons"]
    else:
        assert len(suggestions) == (1 if other_kind == "pending" else 2)
        assert all(hint["primary_candidate_count"] == 2 for hint in suggestions)
        assert all("multiple_primary_candidates" in hint["reasons"] for hint in suggestions)


@pytest.mark.parametrize(
    ("section", "reason", "with_report"),
    [
        ("Executive Summary", "abstract", False),
        ("Executive Summary", "abstract", True),
        ("Collection of Essays", "compilation_part", True),
        ("Appendix", "attachment", True),
        ("Related Reports", "related", True),
    ],
)
def test_linked_pdf_preview_uses_secondary_section_for_counts_and_hints(
    tmp_path, section, reason, with_report
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    secondary = PDF.replace(".pdf", "-secondary.pdf")
    db = _database(tmp_path, "linked-secondary-role")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    markup = f'<h2>{section}</h2><p><a href="{secondary}">Download PDF</a></p>'
    captures = {secondary: _ingest(db, tmp_path, secondary, _cover(TITLE, TITLE, section))}
    if with_report:
        markup = f'<h2>Research Report</h2><p><a href="{PDF}">Full Report</a></p>' + markup
        captures[PDF] = _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE))
    raw = _page(links=[]).replace(b"</h1>", b"</h1>" + markup.encode())
    page = _ingest(db, tmp_path, PAGE, raw, content_type="text/html")
    source = _source(PAGE, page)
    fetches = {
        url: {"status": "fetched", **_source(url, receipt)} for url, receipt in captures.items()
    }
    baseline = materials.observe_report_page(tmp_path, source, fetches, **opts)
    preview = materials.observe_report_page(
        tmp_path, source, fetches, report_rules={materials.SOA_LINKED_TITLE_RULE: "enabled"}, **opts
    )
    assert preview == materials.observe_report_page(
        tmp_path, source, fetches, report_rules={materials.SOA_LINKED_TITLE_RULE: "enabled"}, **opts
    )
    hints = preview.pop("linked_pdf_suggestions", [])
    assert preview == baseline
    assert not materials.material_projection_page(0, **opts)
    [hint] = [hint for hint in hints if hint["target_url"] == secondary]
    assert hint["primary_candidate_count"] == int(with_report)
    assert hint["file_count"] == len(captures)
    assert reason in hint["reasons"]
    assert "multiple_primary_candidates" not in hint["reasons"]
    assert all("multiple_primary_candidates" not in item["reasons"] for item in hints)


@pytest.mark.parametrize(
    ("cover_lines", "reason"),
    [
        (("Executive Summary", TITLE), "abstract"),
        (("Collection of Essays", TITLE), "compilation_part"),
        ((TITLE, "Executive Summary"), None),
        (("Executive Summary of a Different Publication", TITLE), None),
        (("Executive Summary", "A Different Report for Actuaries", TITLE), None),
    ],
)
def test_linked_pdf_preview_requires_explicit_cover_role_and_adjacent_title(
    tmp_path, cover_lines, reason
):
    from ai_actuarial import report_materials as materials
    from tests.test_publication_dates import _cover

    secondary = PDF.replace(".pdf", "-secondary.pdf")
    db = _database(tmp_path, "linked-cover-role")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    page = _ingest(
        db,
        tmp_path,
        PAGE,
        _page(links=[(PDF, "Full Report"), (secondary, "Open PDF")]),
        content_type="text/html",
    )
    captures = {
        PDF: _ingest(db, tmp_path, PDF, _cover(TITLE, TITLE)),
        secondary: _ingest(db, tmp_path, secondary, _cover(TITLE, *cover_lines)),
    }
    source = _source(PAGE, page)
    fetches = {url: {"status": "fetched", **_source(url, rec)} for url, rec in captures.items()}
    baseline = materials.observe_report_page(tmp_path, source, fetches, **opts)
    preview = materials.observe_report_page(
        tmp_path, source, fetches, report_rules={materials.SOA_LINKED_TITLE_RULE: "enabled"}, **opts
    )
    hints = preview.pop("linked_pdf_suggestions")
    assert preview == baseline
    assert not materials.material_projection_page(0, **opts)
    [hint] = [hint for hint in hints if hint["target_url"] == secondary]
    assert hint["file_count"] == 2
    if reason:
        assert hint["primary_candidate_count"] == 1
        assert hint["cover_title_matches"]
        assert reason in hint["reasons"]
        assert "multiple_primary_candidates" not in hint["reasons"]

    else:
        assert hint["primary_candidate_count"] == 2
        assert "multiple_primary_candidates" in hint["reasons"]
        assert not {"abstract", "compilation_part"} & set(hint["reasons"])


ARCH_PAGE = "https://www.soa.org/research/arch/arch-2025-iss-1/"
ARCH_RULE = "soa-arch-entries@1"


def _arch_page(markup, url=ARCH_PAGE):
    return _page(
        url=url, title="2025.1 Actuarial Research Conference Proceedings", links=[]
    ).replace(b"</h1>", b"</h1>" + markup.encode())


def test_soa_arch_replay_preserves_occurrences_and_separates_list_entries():
    from ai_actuarial import report_materials as materials

    raw = _arch_page("""
        <ul><li>Risk Pooling for Retirement Income</li>
          <li><em>R. Smith (<a href="/risk.pdf">Complete Article</a> or
            <a href="/risk.pptx">Presentation</a>)</em></li>
          <li>Income Resilience After Retirement</li>
          <li><em>Q. Smith</em> <a href="/income.pdf">Abstract</a></li></ul>
        <p>Capital Requirements in Retirement Risk<br><em>J. Lam</em>
           <a href="/all-abstracts.pdf">Abstract Only</a></p>
        <p>What Retirement Savings Can Buy<br><em>P. Lam</em>
           <a href="/all-abstracts.pdf">View Abstract</a></p>
        <p><a href="/schedule.pdf">Conference Schedule</a></p>
        <p>Capital Modeling for Insurers<br><a href="/capital.pdf">Complete Article</a></p>
        <p>Modeling Insurer Capital<br><em>M. Yu</em>
           <a href="/modeling.pdf">Complete Article</a><br>
           Measuring Interest Rate Risk<br><em>T. Yu</em>
           <a href="/rates.pdf">Abstract</a></p>
        <table><tr><td>New Methods for Life Insurance</td><td><i>A. Li</i></td>
           <td><a href="/life.pdf">Abstract</a></td></tr></table>
        <nav><a href="/navigation.pdf">Abstract</a></nav>
        """)
    off, enabled = {ARCH_RULE: "off"}, {ARCH_RULE: "enabled"}
    baseline = materials.parse_report_links(raw, ARCH_PAGE, report_rules=off)
    assert materials.parse_report_links(raw, ARCH_PAGE, report_rules=enabled) == baseline
    replay = materials.compare_report_rules(
        raw, ARCH_PAGE, baseline_rules=off, candidate_rules=enabled
    )
    assert not replay["changes"]
    entries = replay["arch_entries"]["candidate"]
    assert replay == materials.compare_report_rules(
        raw, ARCH_PAGE, baseline_rules=off, candidate_rules={ARCH_RULE: "observe"}
    )
    assert all(e["page_url"] == ARCH_PAGE for e in entries)
    assert all(e["page_sha256"] == hashlib.sha256(raw).hexdigest() for e in entries)
    anchors = {(a["position"], a["path"], a["target_url"]) for a in baseline[3]}
    files = [f for entry in entries for f in entry["files"]]
    assert {(f["position"], f["path"], f["target_url"]) for f in files} == anchors
    risk, income, capital, savings, schedule, no_author, mixed, life = entries
    assert (risk["title"], risk["author"]) == ("Risk Pooling for Retirement Income", "R. Smith")
    assert income["title"] == "Income Resilience After Retirement"
    assert risk["block_path"] != income["block_path"]
    assert [e for e in entries if e["multi_file_candidate"]] == [risk]
    assert [(f["label"], f["file_type"], f["role_hint"]) for f in risk["files"]] == [
        ("Complete Article", "pdf", "paper"),
        ("Presentation", "pptx", "slides"),
    ]
    repeated = [capital["files"][0], savings["files"][0]]
    assert repeated[0]["path"] != repeated[1]["path"]
    assert repeated[0]["target_url"] == repeated[1]["target_url"]
    assert all(f["shared"] and f["role_hint"] == "abstract" for f in repeated)
    assert schedule["files"][0]["role_hint"] == "schedule"
    assert not no_author["author"]
    assert no_author["files"][0]["role_hint"] == "unclassified"
    assert mixed["files"][0]["role_hint"] == "unclassified"
    assert life["title"] == "New Methods for Life Insurance"


def test_soa_arch_replay_scopes_entries_and_reads_each_version_fresh():
    from ai_actuarial import report_materials as materials

    rule = {ARCH_RULE: "enabled"}
    markup = (
        '<p>Long-Term Life Insurance Pricing<br><em>A. Li</em><a href="/life.pdf">Abstract</a></p>'
    )
    raw = _arch_page(markup)

    def entries(raw, page=ARCH_PAGE):
        return materials.compare_report_rules(raw, page, candidate_rules=rule).get("arch_entries")

    [original] = entries(raw)["candidate"]
    [changed] = entries(raw.replace(b"A. Li", b"B. Xu"))["candidate"]
    [moved] = entries(_arch_page("<p>New issue introduction</p>" + markup))["candidate"]
    assert original["block_path"] == changed["block_path"]
    assert original["author"] != changed["author"]
    assert original["page_sha256"] != changed["page_sha256"] != moved["page_sha256"]
    assert original["block_path"] != moved["block_path"]
    assert (original["title"], original["author"]) == (moved["title"], moved["author"])
    assert [f["target_url"] for f in original["files"]] == [f["target_url"] for f in moved["files"]]
    for page in (
        ARCH_PAGE.replace("www.soa.org", "www.example.org"),
        ARCH_PAGE.replace("/arch/", "/archived/"),
        ARCH_PAGE.replace("arch-2025-iss-1/", ""),
    ):
        assert entries(_arch_page(markup, page), page) is None
    assert entries(_arch_page(markup, PAGE)) is None
    assert "arch_entries" not in materials.compare_report_rules(
        raw, ARCH_PAGE, candidate_rules={ARCH_RULE: "off"}
    )


@pytest.mark.parametrize(
    ("markup", "title", "author", "roles"),
    [
        (
            "<p>Beyond Exams: Research Opportunities for Small Actuarial Programs<br>"
            'J. Cai, Z. Wu — <a href="/study.pdf?v=2">Abstract</a> | '
            '<a href="/slides.pdf?v=1">Presentation</a></p>',
            "Beyond Exams: Research Opportunities for Small Actuarial Programs",
            "J. Cai, Z. Wu",
            ["abstract", "slides"],
        ),
        (
            '<p>Long-Term Life Insurance Pricing<br>Garrido, J. — <a href="/study.pdf">Paper</a></p>',
            "Long-Term Life Insurance Pricing",
            "Garrido, J.",
            ["paper"],
        ),
        (
            '<p class="bodyText">Factors Affecting the Use of Futures Hedging by Commodity Producing'
            "<br>Firms: A Multifactor Risk Management Approach<br><em>C. Grant</em>"
            '<br><a href="/study.pdf">View Abstract</a></p>',
            "Factors Affecting the Use of Futures Hedging by Commodity Producing Firms: "
            "A Multifactor Risk Management Approach",
            "C. Grant",
            ["abstract"],
        ),
        (
            '<p class="bodyText">Loss Given Default in the Presence of Multivariate Regular Variation'
            "<br>Part 1: Introduction<br><em>Q. Tang, Z. Yuan</em>"
            '<br><a href="/study.pdf">View Abstract</a></p>',
            "Loss Given Default in the Presence of Multivariate Regular Variation Part 1: Introduction",
            "Q. Tang, Z. Yuan",
            ["abstract"],
        ),
        (
            "<p>A Graphical Risk Metric for Natural Hedging<br><em>L. Gabric</em>, <em>K. Zhou</em>"
            ' (<a href="/study.pdf">Abstract</a>)</p>',
            "A Graphical Risk Metric for Natural Hedging",
            "L. Gabric, K. Zhou",
            ["abstract"],
        ),
        (
            "<p>Pooling Functional Disability and Mortality<br>A. <em>Villegas </em>"
            '(<a href="/study.pdf">Abstract</a>)</p>',
            "Pooling Functional Disability and Mortality",
            "A. Villegas",
            ["abstract"],
        ),
        (
            "<ul><li>Is the Cost Method of the Canada Pension Plan Suitable?</li>"
            '<li><em>Douglas Andrews</em></li><li><a href="/study.pdf">View Article</a></li></ul>',
            "Is the Cost Method of the Canada Pension Plan Suitable?",
            "Douglas Andrews",
            ["paper"],
        ),
        (
            "<ul><li>Relative Compression or Expansion of Morbidity</li>"
            '<li><em>Bridget Browne</em></li><li><a href="/study.pdf">View Article</a></li></ul>',
            "Relative Compression or Expansion of Morbidity",
            "Bridget Browne",
            ["paper"],
        ),
        (
            "<p>Develop Students’ Key Actuarial Capabilities in College</p>"
            '<p><em>Zhixin Wu</em></p><p><a href="/study.pdf">View Article</a></p>',
            "Develop Students’ Key Actuarial Capabilities in College",
            "Zhixin Wu",
            ["paper"],
        ),
        (
            "<ul><li>Bayesian Reserving Models Inspired by Chain Ladder Methods</li>"
            '<li class="nested_list">David P.M. Scollnik (<a href="/study.pdf">Complete Paper</a>)'
            "</li></ul>",
            "Bayesian Reserving Models Inspired by Chain Ladder Methods",
            "David P.M. Scollnik",
            ["paper"],
        ),
        (
            '<ul class="no_bullet">Natural Hedging of Life and Annuity Mortality Risks'
            '<li class="nested_list"><em>S. Cox and Y. Lin</em> '
            '(<a href="/issue-abstracts.pdf">Abstract</a>) or '
            '(<a href="/study.pdf">Complete Article</a>)</li></ul>',
            "Natural Hedging of Life and Annuity Mortality Risks",
            "S. Cox and Y. Lin",
            ["abstract", "paper"],
        ),
        (
            "<p>Develop Students’ Key Actuarial Capabilities in College</p>"
            "<p><em>Zhixin Wu</em> chaired this session</p>"
            '<p><a href="/study.pdf">View Article</a></p>',
            "",
            "",
            ["unclassified"],
        ),
        (
            '<p>Long-Term Life Insurance Pricing<br> — <a href="/study.pdf">Paper</a></p>',
            "Long-Term Life Insurance Pricing",
            "",
            ["unclassified"],
        ),
        (
            '<p class="bodyText"><strong>Insurance Pricing Methods</strong><br>'
            "<strong>Prudential Risk Capital</strong><br><em>R. Roth</em><br>"
            '<a href="/study.pdf">Paper</a></p>',
            "",
            "",
            ["unclassified"],
        ),
        (
            "<p>Reviewing Earnings Scenarios<br><em>R. Roth</em><br><em>Y. Carter</em>"
            '<a href="/study.pdf">Paper</a></p>',
            "",
            "",
            ["unclassified"],
        ),
        (
            "<ul><li>Is the Cost Method of the Canada Pension Plan Suitable?</li>"
            "<li><em>Douglas Andrews</em></li><li>New presentation session</li>"
            '<li><a href="/study.pdf">View Article</a></li></ul>',
            "New presentation session",
            "",
            ["unclassified"],
        ),
    ],
)
def test_soa_arch_reads_observed_author_layouts(markup, title, author, roles):
    from ai_actuarial import report_materials as materials

    raw = _arch_page(markup)
    report = materials.compare_report_rules(raw, ARCH_PAGE, candidate_rules={ARCH_RULE: "enabled"})
    [entry] = report["arch_entries"]["candidate"]
    assert (entry["title"], entry["author"]) == (title, author)
    assert [f["role_hint"] for f in entry["files"]] == roles
    assert entry["multi_file_candidate"] == (
        len(roles) > 1 and not any(f["shared"] for f in entry["files"])
    )
    links = materials.parse_report_links(raw, ARCH_PAGE)[3]
    assert [(f["path"], f["target_url"]) for f in entry["files"]] == [
        (a["path"], a["target_url"]) for a in links
    ]


def test_soa_arch_keeps_repeated_authors_within_their_titled_legacy_list_item():
    from ai_actuarial import report_materials as materials

    raw = _arch_page("""
        <ul class="no_bullet">
          <li>Reserving for Longevity Risk in Impaired Lives</li>
          <li class="nested_list"><em>S. Ranasinghe</em>
            (<a href="/issue-abstracts.pdf">Abstract</a>)</li>
          <li class="nested_list"><em>S. Ranasinghe</em>
            (<a href="/study.pdf">Complete Article</a>)</li>
          <li class="nested_list"><em>J. Li</em>
            (<a href="/different-author.pdf">Complete Article</a>)</li>
          <li class="nested_list"><em>S. Ranasinghe</em>
            (<a href="/no-title.pdf">Complete Article</a>)</li>
          <li>Pandemic Influenza Claims Risk in the United States</li>
          <li class="nested_list"><em>S. Ranasinghe</em>
            (<a href="/issue-abstracts.pdf">Abstract</a>)</li>
          <li class="nested_list"><em>S. Ranasinghe</em>
            (<a href="/new-title.pdf">Complete Article</a>)</li>
        </ul>
        """)
    report = materials.compare_report_rules(raw, ARCH_PAGE, candidate_rules={ARCH_RULE: "enabled"})
    first, different, untitled, last = report["arch_entries"]["candidate"]
    assert first["title"] == "Reserving for Longevity Risk in Impaired Lives"
    assert last["title"] == "Pandemic Influenza Claims Risk in the United States"
    assert first["block_path"] != last["block_path"]
    for entry in (first, last):
        abstract, paper = entry["files"]
        assert abstract["path"] != paper["path"]
        assert abstract["position"] < paper["position"]
        assert abstract["shared"] and abstract["role_hint"] == "abstract"
        assert paper["role_hint"] == "paper"
        assert not entry["multi_file_candidate"]
    for entry in (different, untitled):
        assert not entry["title"]
        assert entry["files"][0]["role_hint"] == "unclassified"


def test_soa_arch_preview_reads_local_entries_without_changing_relations(tmp_path):
    from ai_actuarial import report_materials as materials

    db = _database(tmp_path, "arch-preview")
    opts = {"database_url": db, "schema": _schema(db)}
    hub.apply_content_hub_schema(db, schema=opts["schema"])
    raw = _arch_page(
        '<p>Long-Term Life Insurance Pricing<br><em>A. Li</em><a href="/life.pdf">Abstract</a></p>'
    )
    page = _ingest(db, tmp_path, ARCH_PAGE, raw, content_type="text/html")
    source = _source(ARCH_PAGE, page)
    baseline = materials.observe_report_page(tmp_path, source, {}, **opts)
    rules = {ARCH_RULE: "enabled"}
    preview = materials.observe_report_page(tmp_path, source, {}, report_rules=rules, **opts)
    entries = preview.pop("arch_entries")
    assert preview == baseline
    archive = materials.backfill_materials(tmp_path, **opts)
    assert archive.pop("arch_entries") == entries
    assert (
        materials.backfill_materials(tmp_path, report_rules={ARCH_RULE: "off"}, **opts) == archive
    )
    observed = materials.backfill_materials(
        tmp_path, report_rules={ARCH_RULE: "observe"}, apply=True, **opts
    )
    assert observed.pop("arch_entries") == entries
    assert observed == archive
    observed = materials.observe_report_page(
        tmp_path, source, {}, report_rules={ARCH_RULE: "observe"}, live=True, **opts
    )
    assert observed.pop("arch_entries") == entries
    assert observed == baseline
    assert not materials.material_projection_page(0, **opts)
    result = materials.backfill_materials(tmp_path, report_rules=rules, apply=True, **opts)
    assert result["mode"] == "apply"
    assert "arch_entries" not in result
    projection = materials.material_projection_page(0, **opts)
    assert projection and not any(event["members"] for event in projection)
    materials.backfill_materials(tmp_path, report_rules={ARCH_RULE: "off"}, apply=True, **opts)
    assert materials.material_projection_page(0, **opts) == projection
