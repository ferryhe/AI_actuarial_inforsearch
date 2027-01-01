"""Version-bound attachment evidence and the Hub's report material identities."""

from __future__ import annotations

import hashlib
import io
import json
import re
import unicodedata
from collections import Counter
from contextlib import closing
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from lxml import etree, html
from psycopg2.extras import DictCursor, Json
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from . import content_hub as hub
from .original_format import inspect_original
from .source_portals import canonical_collection_host
from .source_registry import PENDING_KEY, resolve_source, source_sql

_DOCUMENT = re.compile(r"\.(?:pdf|docx?|pptx?|xlsx?|rtf|txt)(?:$|[/?&#])|dl_file\.php", re.I)
_DOWNLOAD_ROUTE_SUFFIXES = {"", ".asp", ".aspx", ".cfm", ".cgi", ".jsp", ".php"}
_REPORT_ANCHOR = re.compile(
    r"(?:(?:download|read|view) (?:the )?(?:full )?|full )" r"(?:report|paper)(?:\s*\(?pdf\)?)?",
    re.I,
)
_PDF = re.compile(r"\bpdf\b", re.I)
_TITLE_YEAR = re.compile(r"(?:19|20)[0-9]{2}")
_PDF_FILENAME = re.compile(r"[^/\\]+\.pdf", re.I)
_COVER_MONTH = re.compile(
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r" [0-9]{4}",
    re.I,
)
_SOA_COVER_ATTACHMENT = re.compile(
    r"(?:(?:technical|statistical|data|online) )?"
    r"(?:(?:supplemental )?appendix|supplement(?:(?:al|ary) materials?)?)"
    r"(?: (?:[A-Z]|[0-9]+|[IVXLCDM]+))?"
    r"(?: (?:to|for) .+| ?[.:–—-].*)?",
    re.I,
)
_CONTACT_NOTE = re.compile(
    r"(?:publisher |publication |editorial )?contact(?: person| details| information)?"
    r"(?: (?:updated|changed)[.!]?|:\s*[\w .@’'()+,-]{1,120})",
    re.I,
)
_ERROR_PAGE = re.compile(
    r"^(404|403|access denied|page not found|just a moment|request rejected|sign in|log in)\b",
    re.I,
)
SOA_DOWNLOAD_CARD_RULE = "soa-download-cards@1"
SOA_ORDINARY_COVER_RULE = "soa-ordinary-cover-month@1"
SOA_LINKED_TITLE_RULE = "soa-linked-title-evidence@1"
SOA_ARCH_ENTRY_RULE = "soa-arch-entries@1"
_SOA_HOSTS = {"www.soa.org", "soa.org"}
_SOA_ARCH_ISSUE = re.compile(
    r"/research/arch/(?:arch-\d{4}-iss-?\d+|pub-arch-table-of-contents-\d{4}-\d+)/?"
)
_ARCH_FILE_TYPE = re.compile(r"\.(pdf|docx?|pptx?|xlsx?|rtf|txt|zip)$", re.I)
_ARCH_LINK_PROSE = re.compile(r"\b(?!or\b|and\b)\w+", re.I)
_SOA_REPORT_FILE = re.compile(
    r"/globalassets/assets/files/resources/research-report/.+\.(pdf|xlsx|xlsm|xltx|mp4)", re.I
)
_CIA_HOSTS = {"www.cia-ica.ca", "cia-ica.ca"}
_CIA_DOWNLOAD = "/app/themes/wicket/custom/dl_file.php"


def _url(value, *, base=None):
    try:
        parsed = urlsplit(urljoin(base, value) if base else value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return ""
        if parsed.port == 0:
            return ""
        return urlunsplit(
            (parsed.scheme, parsed.netloc.lower(), parsed.path or "/", parsed.query, "")
        )
    except ValueError:
        return ""


def _text(value):
    return " ".join((value or "").split())


def _language_code(value):
    if not isinstance(value, str):
        return ""
    tag = value.strip().lower().replace("_", "-")
    if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{1,8})*", tag):
        return ""
    code = tag.partition("-")[0]
    return code if code not in {"und", "mul", "zxx"} else ""


def _title(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _kind(raw):
    return inspect_original(raw)["observed_type"]


def report_link_base(page_url: str, base_href: str | None) -> str:
    try:
        return _url(urljoin(page_url, (base_href or "").strip())) or page_url
    except ValueError:
        return page_url


def _report_page_identity(value):
    parsed = urlsplit(value)
    host = parsed.hostname
    canonical_host = canonical_collection_host(host)
    if canonical_host == host:
        return value
    return parsed._replace(netloc=canonical_host + parsed.netloc[len(host) :]).geturl()


def _inside_navigation(node, *, full_page=False):
    return any(
        ancestor.tag in {"nav", "footer", "aside"}
        or (full_page and ancestor.tag == "header")
        or ancestor.get("role") == "navigation"
        for ancestor in node.iterancestors()
    )


def _body_anchors(regions, *, full_page, publisher_cards=()):
    position = 0
    for region in regions:
        section = ""
        for el in region.xpath(
            ".//h2|.//h3|.//h4|.//a[@href]|.//object[@data]|.//iframe[@src]|.//embed[@src]"
            "|.//button[@data-download-url or @data-pdf-url]"
        ):
            navigation = _inside_navigation(el, full_page=full_page)
            if el.tag in {"h2", "h3", "h4"}:
                if not navigation:
                    section = _text(el.text_content())[:250]
                continue
            position += 1
            if not navigation or el in publisher_cards:
                yield position, el, section


def _attachment_reference(node, page_url, base):
    href = node.get("href") or node.get("data") or node.get("src")
    if node.tag == "button":
        href = node.get("data-pdf-url") or node.get("data-download-url")
    if not href or href.startswith("#"):
        return None
    target = _url(href, base=base)
    return (href, target) if target and target != page_url else None


def _pdf_declaration(node):
    mime = (node.get("type") or "").partition(";")[0].strip().lower()
    filename = (node.get("download") or "").strip() if node.tag == "a" else ""
    pdf_filename = filename if _PDF_FILENAME.fullmatch(filename) else ""
    return mime == "application/pdf" or bool(pdf_filename or node.get("data-pdf-url")), pdf_filename


def _pdf_action(node, target, label):
    # Explicit file controls only. Do not guess a download from arbitrary prose or run JS.
    path = urlsplit(target).path.lower()
    if path.endswith(".pdf"):
        # Ordinary anchors already carry a document URL. Keep archived evidence stable.
        return node.tag != "a"
    if node.tag not in {"a", "button"} or re.search(r"\.(?:docx?|xlsx?|pptx?|zip|html?)$", path):
        return False
    if (
        node.tag == "button"
        and node.get("data-download-url")
        and re.fullmatch(r"download (?:the )?(?:full )?(?:report|paper)", label, re.I)
    ):
        return True
    return bool(
        re.fullmatch(
            r"(?:(?:download|view|open|read)\s+(?:the\s+)?(?:full\s+)?(?:report\s+|paper\s+)?)?"
            r"\(?pdf\)?(?:\s+(?:file|document))?|下载\s*(?:报告|全文)?\s*pdf|pdf\s*下载",
            label,
            re.I,
        )
    )


def _australian_report_pdf(url):
    target = urlsplit(url)
    return bool(
        target.scheme == "https"
        and target.netloc == "content.actuaries.asn.au"
        and re.fullmatch(r"/resources/resource-[a-z0-9]+-[0-9]+-[0-9]+/?", target.path)
    )


def _australian_report_cta(page_url, label):
    page = urlsplit(page_url)
    return bool(
        label.casefold() in {"read the paper", "read paper", "read the report", "view the report"}
        and page.scheme == "https"
        and page.netloc in {"actuaries.asn.au", "www.actuaries.asn.au"}
        and re.fullmatch(r"/research-analysis/thought-leadership/[a-z0-9-]+/?", page.path)
    )


def _cia_publication_cta(page_url, target_url, label, language):
    page = urlsplit(page_url)
    prefix = {"en": "/publications/", "fr": "/fr/publications/"}.get(language)
    return bool(
        prefix
        and page.scheme == "https"
        and page.netloc in _CIA_HOSTS
        and re.fullmatch(rf"{prefix}[a-z0-9-]+/?", page.path)
        and cia_report_request_url(target_url)
        and label.casefold()
        == {"en": "download publication", "fr": "télécharger la publication"}[language]
    )


def cia_report_request_url(url):
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if (
        parts.scheme == "https"
        and parts.netloc in _CIA_HOSTS
        and parts.path == _CIA_DOWNLOAD
        and re.fullmatch(r"(?:fid=\d+&p=\d+|p=\d+&fid=\d+)", parts.query)
    ):
        return url


def _report_attachment_url(url):
    if cia_report_request_url(url):
        parts = urlsplit(url)
        # Each pair was downloaded in both orders and matched to the exact archived PDF.
        equivalent = {
            "p=839041&fid=839042": "fid=839042&p=839041",
            "p=839044&fid=839045": "fid=839045&p=839044",
        }.get(parts.query)
        if equivalent:
            return parts._replace(query=equivalent).geturl()
    return url


def _report_capture_url(url, normalize_url):
    if not normalize_url or cia_report_request_url(url):
        return _report_attachment_url(url)
    return normalize_url(url)


def _report_attachment_fetches(fetches):
    fetches = {
        cia_report_request_url(capture.get("request_url")) or requested: capture
        for requested, capture in fetches.items()
    }
    updated = dict(fetches)
    for requested, capture in fetches.items():
        equivalent = _report_attachment_url(requested)
        if requested == equivalent:
            continue
        other = fetches.get(equivalent)
        if other is None:
            updated[equivalent] = capture
        elif any(capture.get(field) != other.get(field) for field in ("status", "sha256")):
            unresolved = {"status": "source_recheck_required", "provenance": "cia_query_conflict"}
            updated[requested] = updated[equivalent] = unresolved
    return updated


def _soa_report_page(page_url, *, expanded=False):
    page = urlsplit(page_url)
    report_path = (
        r"(?:[0-9]{4}/)?(?=[a-z0-9-]*[a-z])[a-z0-9-]+(?:/[a-z0-9-]+)?"
        if expanded
        else r"[0-9]{4}/[a-z0-9-]+"
    )
    return (
        page.scheme == "https"
        and page.netloc in _SOA_HOSTS
        and re.fullmatch(rf"/resources/research-reports/{report_path}/?", page.path) is not None
    )


def _soa_https_url(url):
    target = urlsplit(url)
    host = target.netloc.lower().removesuffix(":443")
    if target.scheme == "https" and host in _SOA_HOSTS:
        return target._replace(netloc=host).geturl()
    return url


def _soa_alternate_https_url(url):
    portless = _soa_https_url(url)
    target = urlsplit(portless)
    if portless == url:
        return target._replace(netloc=f"{target.netloc}:443").geturl()
    return portless


def _soa_report_file_type(url, *, allow_default_port=False):
    target = urlsplit(_soa_https_url(url) if allow_default_port else url)
    if target.scheme == "https" and target.netloc in _SOA_HOSTS:
        if match := _SOA_REPORT_FILE.fullmatch(target.path):
            return match[1].lower()


def _soa_download_cards(regions, page_url, base, *, expanded=False):
    def has_class(element, suffix):
        return ("soa-individualcontent-" + suffix) in (element.get("class") or "").split()

    standard_page = _soa_report_page(page_url)
    cards = {}
    for main in regions:
        if main.tag != "main" or not has_class(main, "main"):
            continue
        for aside in main.xpath(".//article/aside"):
            if (
                not has_class(aside.getparent(), "article")
                or not has_class(aside, "aside")
                or _inside_navigation(aside)
            ):
                continue
            for panel in aside.xpath(".//div[div[@role='list']]"):
                if not has_class(panel, "sidecard") or _text(
                    panel.xpath("string(./h4[1])")
                ) not in {"Download Material", "Download Materials"}:
                    continue
                for anchor in panel.xpath(
                    "./div[@role='list']/div[@role='listitem']/a[@role='button'][@href]"
                ):
                    if not has_class(anchor, "downloads-item") or not has_class(
                        anchor.getparent().getparent(), "downloads"
                    ):
                        continue
                    label = anchor.find("h6")
                    if (
                        label is not None
                        and has_class(label, "downloads-itemtitle")
                        and (
                            file_type := _soa_report_file_type(_url(anchor.get("href"), base=base))
                        )
                        and (title := _text(label.text_content()))
                    ):
                        aria_label = anchor.get("aria-label", "")
                        if (
                            standard_page
                            and file_type == "pdf"
                            and aria_label == "Open PDF Document"
                        ):
                            cards[anchor] = {"anchor": title[:500]}
                        elif expanded and (
                            not aria_label.strip()
                            or aria_label == "Open PDF Document"
                            and file_type == "pdf"
                            or aria_label == "Open Excel Document"
                            and file_type in {"xlsx", "xlsm", "xltx"}
                        ):
                            cards[anchor] = {
                                "anchor": title[:500],
                                "soa_file_type": file_type,
                                "soa_aria_label": aria_label,
                                **(
                                    {"download_restriction": "soa_non_pdf_evidence_only"}
                                    if file_type != "pdf"
                                    else {}
                                ),
                            }
    return cards


def soa_download_card_evidence(regions, page_url, base):
    """Read version-selected SOA download card evidence for a validated report page."""
    return _soa_download_cards(regions, page_url, base, expanded=True)


def _report_rule_modes(report_rules):
    if report_rules is None:
        return {}
    if not isinstance(report_rules, dict):
        raise ValueError("Report rules must map a rule name and version to a mode")
    for rule, mode in report_rules.items():
        if rule not in (
            SOA_DOWNLOAD_CARD_RULE,
            SOA_ORDINARY_COVER_RULE,
            SOA_LINKED_TITLE_RULE,
            SOA_ARCH_ENTRY_RULE,
        ):
            raise ValueError(f"Unknown report rule: {rule}")
        if mode not in ("enabled", "off", "observe"):
            raise ValueError(f"Unknown report rule mode for {rule}: {mode}")
    return report_rules


def _soa_title_variant(heading, card):
    if _title(heading) == _title(card):
        return True
    main, _, subtitle = heading.partition(":")
    card_main, _, card_subtitle = card.partition(":")
    if len(_title(main)) < 12 or _title(main) != _title(card_main):
        return False
    short, long = sorted(
        (re.findall(r"\w+", variant.casefold()) for variant in (subtitle, card_subtitle)), key=len
    )
    return not short or long[-len(short) :] == short


def _attachment_language(node, label):
    language = _language_code(node.get("hreflang"))
    if not language and re.search(
        r"中文版|中文译[本文]|(?:simplified|traditional) Chinese|Chinese translation", label, re.I
    ):
        return "zh"
    return language


def _report_document(raw):
    if _kind(raw) != "html":
        return None
    try:
        try:
            document = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            document = raw
        return html.fromstring(document, parser=html.HTMLParser(recover=True, no_network=True))
    except (etree.ParserError, ValueError):
        return None


def _report_regions(doc):
    scope = [node for node in doc.xpath('//main|//*[@role="main"]') if not _inside_navigation(node)]
    if not scope:
        scope = [node for node in doc.xpath("//article") if not _inside_navigation(node)]
    selected = set(scope)
    return [node for node in scope if not any(p in selected for p in node.iterancestors())]


def _report_headline(doc, regions):
    return next(
        (text for node in regions if (text := _text(node.xpath("string((.//h1)[1])")))),
        _text(doc.xpath("string((//h1)[1])")),
    )


def _report_html_page_allowed(doc, page_url, title):
    document_title = _text(doc.xpath("string((//title)[1])"))
    return bool(
        title
        and _url(page_url)
        and not _DOCUMENT.search(page_url)
        and not _ERROR_PAGE.search(document_title or title)
    )


def parse_report_links(
    raw,
    page_url,
    *,
    normalize_url=None,
    pdf_downloads_only=False,
    report_rules=None,
    rule_errors=None,
    _allow_soa_cover_identity=False,
):
    """Read each physical anchor, including repeated URL/label pairs."""
    rules = _report_rule_modes(report_rules)
    mode = rules.get(SOA_DOWNLOAD_CARD_RULE)
    doc = _report_document(raw)
    if doc is None:
        return "", "", False, []
    base = report_link_base(page_url, doc.xpath("string((//base[@href])[1]/@href)"))
    regions = _report_regions(doc)
    title = _report_headline(doc, regions)
    language = _language_code(doc.get("lang"))
    canonical = doc.xpath('string((//link[@rel="canonical"])[1]/@href)')
    normalized = _url(canonical, base=base) if canonical else ""
    identify_page = normalize_url or _report_page_identity
    page_identity = _url(page_url)
    soa_page_url = page_url
    equivalent_soa_page = False
    if _allow_soa_cover_identity:
        portless_url = _soa_https_url(page_identity)
        canonical_url = _soa_https_url(normalized).rstrip("/")
        equivalent_soa_page = _soa_report_page(
            portless_url
        ) and canonical_url == portless_url.rstrip("/")
        if equivalent_soa_page:
            soa_page_url = portless_url
    valid_page = (
        _report_html_page_allowed(doc, page_url, title)
        and bool(normalized)
        and (
            equivalent_soa_page
            or identify_page(normalized).rstrip("/") == identify_page(page_identity).rstrip("/")
        )
    )
    tree = doc.getroottree()
    links = []
    soa_cards = {}
    unavailable = None
    if (
        valid_page
        and mode != "off"
        and (
            _soa_report_page(soa_page_url)
            or mode == "enabled"
            and _soa_report_page(soa_page_url, expanded=True)
        )
    ):
        if mode == "enabled":
            try:
                soa_cards = soa_download_card_evidence(regions, soa_page_url, base)
            except Exception as exc:
                if rule_errors is not None:
                    unavailable = {
                        "rule": SOA_DOWNLOAD_CARD_RULE,
                        "error_type": type(exc).__name__,
                        "page_url": page_url,
                        "page_sha256": hashlib.sha256(raw).hexdigest(),
                        "links": [],
                    }
                    rule_errors.append(unavailable)
                    if _soa_report_page(soa_page_url):
                        soa_cards = _soa_download_cards(regions, soa_page_url, base)
        else:
            soa_cards = _soa_download_cards(regions, soa_page_url, base)
    for position, el, section in _body_anchors(
        regions or [doc], full_page=not regions, publisher_cards=soa_cards
    ):
        reference = _attachment_reference(el, page_url, base)
        if not reference:
            continue
        href, target = reference
        card = soa_cards.get(el, {})
        soa_title = card.get("anchor")
        label = (
            soa_title
            or (_text(el.text_content()) or _text(el.get("aria-label") or el.get("title")))[:500]
        )
        if soa_title:
            section = "Download Materials"
        mime = el.get("type", "")
        pdf_declared, pdf_filename = _pdf_declaration(el)
        if card:
            pdf_declared = not card.get("download_restriction") and (
                pdf_declared
                or "soa_file_type" not in card
                or card["soa_aria_label"] == "Open PDF Document"
            )
            if not pdf_declared:
                pdf_filename = ""
        else:
            pdf_declared = pdf_declared or _pdf_action(el, target, label)
        download_name = el.get("download") if el.tag == "a" else None
        opaque_download = (
            (download_name is not None or (el.tag == "button" and el.get("data-download-url")))
            and Path(urlsplit(target).path).suffix.lower() in _DOWNLOAD_ROUTE_SUFFIXES
            and (not Path(download_name or "").suffix or _DOCUMENT.search(download_name))
        )
        publisher_cta = (
            el.tag == "a"
            and valid_page
            and _australian_report_cta(page_url, label)
            and any(
                "hero-standard-ctas" in (parent.get("class") or "").split()
                for parent in el.iterancestors("div")
            )
        )
        cia_primary = (
            el.tag == "a" and valid_page and _cia_publication_cta(page_url, target, label, language)
        )
        anchor_language = _attachment_language(el, label) or (language if cia_primary else "")
        pdf_declared = pdf_declared or cia_primary
        publisher_primary = cia_primary or (publisher_cta and _australian_report_pdf(target))
        if soa_title and not card.get("download_restriction"):
            publisher_primary = _soa_title_variant(title, soa_title) and not _attachment_role(
                {"anchor": label, "section": section, "language": anchor_language or language},
                language,
            )
        if (
            pdf_downloads_only
            and not pdf_declared
            and not publisher_primary
            and (el.tag == "a" or not urlsplit(target).path.lower().endswith(".pdf"))
        ):
            continue
        link = {
            "position": position,
            "path": tree.getpath(el),
            "href": href,
            "target_url": target,
            "anchor": label,
            "section": section,
            "language": anchor_language or language,
            "anchor_language": anchor_language,
            "declared_document": bool(
                publisher_cta
                or pdf_declared
                or card
                or _DOCUMENT.search(target)
                or _PDF.search(f"{label} {mime}")
            ),
            **({"publisher_primary": True} if publisher_primary else {}),
            **({"soa_report_card": True} if soa_title else {}),
            **({"opaque_download": True} if opaque_download else {}),
            **({"pdf_declared": True} if pdf_declared else {}),
            **({"download_filename": pdf_filename} if pdf_filename else {}),
            **card,
        }
        if soa_title and unavailable is not None:
            unavailable["links"].append(link)
        else:
            links.append(link)
    return title, language, valid_page, links


def _soa_arch_nested_item(block):
    return (
        block is not None
        and block.tag == "li"
        and "nested_list" in (block.get("class") or "").split()
    )


def _soa_arch_entry_text(block):
    if (
        block.tag == "p"
        and len(block) >= 2
        and block[0].tag == "br"
        and block[1].tag == "a"
        and len(block.xpath(".//br")) == 1
    ):
        byline = _text(block[0].tail)
        trailing = block.xpath(
            "./*[position()>1]//text()[not(ancestor::a)]|./a/following-sibling::text()"
        )
        if byline.endswith("—") and not _ARCH_LINK_PROSE.search(" ".join(trailing)):
            return _text(block.text), byline.removesuffix("—").rstrip()

    title_parts, author, trailing = [], "", []
    title_breaks = []
    after_author_line = False
    for node in block.xpath(
        ".//text()[not(ancestor::a or ancestor::em or ancestor::i)]"
        "|.//br[not(ancestor::a or ancestor::em or ancestor::i)]"
        "|.//em[not(ancestor::a or ancestor::em or ancestor::i)]"
        "|.//i[not(ancestor::a or ancestor::em or ancestor::i)]"
        "|.//a"
    ):
        if isinstance(node, str):
            (trailing if author else title_parts).append(node)
        elif node.tag == "br":
            if author:
                after_author_line = True
            else:
                title_breaks.append(len(title_parts))
        elif node.tag == "a":
            after_author_line = True
        else:
            name = _text(" ".join(node.xpath(".//text()[not(ancestor::a)]")))
            name = re.sub(r"(?:\s*\(\s*(?:(?:or|and)\s*)?\))+\s*$", "", name, flags=re.I)
            if not name:
                continue
            if author:
                separator = "".join(trailing)
                if after_author_line or not re.fullmatch(r"\s*[,;&]\s*", separator):
                    return "", ""
                author = _text(author + separator.rstrip() + " " + name)
                trailing.clear()
            else:
                current_line = title_breaks[-1] if title_breaks else 0
                initials = _text(" ".join(title_parts[current_line:]))
                if title_breaks and re.fullmatch(r"(?:[A-Z]\.\s*)+", initials):
                    del title_parts[current_line:]
                    name = f"{initials} {name}"
                author = name
    split_title = any(
        _text(" ".join(title_parts[:offset])) and _text(" ".join(title_parts[offset:]))
        for offset in title_breaks
    )
    legacy_title_wrap = (
        block.tag == "p"
        and "bodyText" in (block.get("class") or "").split()
        and len(block) >= 3
        and block[0].tag == block[1].tag == "br"
        and block[2].tag in {"em", "i"}
        and len(title_breaks) == 2
    )
    if (split_title and not legacy_title_wrap) or _ARCH_LINK_PROSE.search(" ".join(trailing)):
        return "", ""
    title = _text(" ".join(title_parts)).strip(" ,.:;-()[]|/")
    previous = block.getprevious()
    if (
        not title
        and not author
        and block.tag in {"li", "p"}
        and len(block)
        and all(child.tag == "a" for child in block)
        and previous is not None
        and previous.tag == block.tag
        and len(previous) == 1
        and previous[0].tag in {"em", "i"}
        and not previous.xpath(".//a|.//br")
        and not _text(previous.text)
        and not _text(previous[0].tail)
        and (heading := previous.getprevious()) is not None
        and heading.tag == block.tag
        and not len(heading)
    ):
        return _text(heading.text), _text(previous[0].text_content())
    if _soa_arch_nested_item(block):
        parent = block.getparent()
        if not author and previous is not None and previous.tag == "li" and not len(previous):
            byline = _text(block.text)
            if (
                len(block) == 1
                and block[0].tag == "a"
                and byline.endswith("(")
                and _text(block[0].tail) == ")"
                and _soa_arch_role_hint(_text(block[0].text_content()), "") == "paper"
            ):
                return _text(previous.text), byline.removesuffix("(").rstrip()
        if (
            author
            and not title
            and parent.tag == "ul"
            and "no_bullet" in (parent.get("class") or "").split()
            and len(parent) == 1
            and not _text(block.tail)
        ):
            return _text(parent.text), author
    if (
        not title
        and block.tag == "li"
        and previous is not None
        and previous.tag == "li"
        and not previous.xpath(".//a|.//em|.//i|.//br")
    ):
        title = _text(previous.text_content())
    return title, author


def _soa_arch_role_hint(label, file_type):
    if re.search(r"\b(?:schedule|agenda|program(?:me)?)\b", label, re.I):
        return "schedule"
    if re.search(r"\babstracts?\b", label, re.I):
        return "abstract"
    if file_type in {"ppt", "pptx"} or re.search(
        r"\b(?:presentations?|slides?|powerpoint)\b", label, re.I
    ):
        return "slides"
    if re.fullmatch(
        r"(?:(?:download|view|read) )?(?:the )?(?:(?:complete|full) (?:article|paper|text)"
        r"|(?:article|paper))(?:\s*\(?pdf\)?)?",
        label,
        re.I,
    ):
        return "paper"
    return "unclassified"


def _soa_arch_entries(raw, page_url, anchors, normalize_url):
    page = urlsplit(_soa_https_url(page_url))
    if page.hostname not in _SOA_HOSTS or not _SOA_ARCH_ISSUE.fullmatch(page.path):
        return []
    doc = _report_document(raw)
    tree = doc.getroottree()
    page_sha = hashlib.sha256(raw).hexdigest()
    by_block = {}
    file_counts = Counter()
    for anchor in anchors:
        target = anchor["target_url"]
        path = urlsplit(target).path
        suffix = _ARCH_FILE_TYPE.search(path)
        if not (suffix or anchor["declared_document"] or anchor.get("opaque_download")):
            continue
        file_type = suffix[1].lower() if suffix else "pdf" if anchor.get("pdf_declared") else ""
        node = tree.xpath(anchor["path"])[0]
        block = next(node.iterancestors("p", "tr", "li"), node.getparent())
        label = _text(node.text_content()) or anchor["anchor"]
        identity = normalize_url(target) if normalize_url else target
        file_counts[identity] += 1
        by_block.setdefault(block, []).append(
            (
                identity,
                {
                    "position": anchor["position"],
                    "path": anchor["path"],
                    "href": anchor["href"],
                    "target_url": target,
                    "label": label,
                    "file_type": file_type,
                    "role_hint": _soa_arch_role_hint(label, file_type),
                },
            )
        )

    entries = []
    list_entries = {}
    for block, occurrences in by_block.items():
        title, author = _soa_arch_entry_text(block)
        entry = None
        if _soa_arch_nested_item(block) and not title and author:
            previous = list_entries.get(block.getprevious())
            if previous and previous["title"] and previous["author"] == author:
                entry = previous
        if entry is None:
            entry = {
                "page_url": page_url,
                "page_sha256": page_sha,
                "block_path": tree.getpath(block),
                "title": title,
                "author": author,
                "files": [],
            }
            entries.append(entry)
        if (
            _soa_arch_nested_item(block)
            and "no_bullet" in (block.getparent().get("class") or "").split()
        ):
            list_entries[block] = entry
        has_entry = bool(entry["author"] and 10 <= len(entry["title"]) <= 320)
        for identity, file in occurrences:
            file["shared"] = file_counts[identity] > 1 or (
                file["role_hint"] == "abstract"
                and bool(re.search(r"abstracts\b", urlsplit(identity).path, re.I))
            )
            if file["role_hint"] == "paper" and not (has_entry and not file["shared"]):
                file["role_hint"] = "unclassified"
            entry["files"].append(file)

    for entry in entries:
        files = entry["files"]
        roles = {file["role_hint"] for file in files}
        entry["multi_file_candidate"] = (
            bool(entry["author"])
            and 10 <= len(entry["title"]) <= 320
            and len(files) == len(roles) > 1
            and roles <= {"paper", "abstract", "slides"}
            and not any(file["shared"] for file in files)
        )
    return entries


def compare_report_rules(
    raw, page_url, *, baseline_rules=None, candidate_rules, normalize_url=None
):
    """Compare candidate roles at physical link locations without fetching or writing."""
    report = {
        "page_url": page_url,
        "page_sha256": hashlib.sha256(raw).hexdigest(),
        "changes": [],
        "conflicts": [],
        "errors": [],
    }
    by_side = []
    for side, rules in (("baseline", baseline_rules), ("candidate", candidate_rules)):
        rules = {
            rule: "enabled" if mode == "observe" else mode
            for rule, mode in _report_rule_modes(rules).items()
        }
        errors = []
        title, language, valid, links = parse_report_links(
            raw, page_url, normalize_url=normalize_url, report_rules=rules, rule_errors=errors
        )
        if valid and rules.get(SOA_ARCH_ENTRY_RULE) == "enabled":
            entries = _soa_arch_entries(raw, page_url, links, normalize_url)
            if entries:
                report.setdefault("arch_entries", {})[side] = entries
        roles = {}
        primary_urls = set()
        for link in links:
            role = _attachment_role(link, language) or "unclassified"
            if valid and report_primary_candidate(link, title, language):
                role = "primary"
                target = link["target_url"]
                primary_urls.add(normalize_url(target) if normalize_url else target)
            roles[(link["position"], link["path"], link["target_url"])] = (link, role)
        if len(primary_urls) > 1:
            report["conflicts"].append({"side": side, "target_urls": sorted(primary_urls)})
        report["errors"].extend({"side": side, **error} for error in errors)
        by_side.append(roles)
    before, after = by_side
    unknown = {
        (link["position"], link["path"], link["target_url"])
        for error in report["errors"]
        for link in error["links"]
    }
    for key in sorted((before.keys() | after.keys()) - unknown):
        old, old_role = before.get(key, (None, None))
        new, new_role = after.get(key, (None, None))
        if old_role != new_role:
            report["changes"].append(
                {
                    "kind": (
                        "added" if old is None else "removed" if new is None else "role_changed"
                    ),
                    "before": old,
                    "after": new,
                    "before_role": old_role,
                    "after_role": new_role,
                }
            )
    return report


def catalog_standalone_html_body(raw, page_url, markdown, *, normalize_url=None, report_rules=None):
    rules = _report_rule_modes(report_rules)
    card_rules = {rule: mode for rule, mode in rules.items() if rule == SOA_DOWNLOAD_CARD_RULE}
    errors = []
    title, _, valid, links = parse_report_links(
        raw, page_url, normalize_url=normalize_url, report_rules=card_rules, rule_errors=errors
    )
    if (
        not valid
        or any(error["links"] for error in errors)
        # A newly exposed sidebar alone does not disprove an existing standalone HTML body.
        or any(link["declared_document"] and "soa_file_type" not in link for link in links)
    ):
        return False
    text = _title(markdown)
    if not _title(title) or _title(title) not in text:
        return False
    doc = _report_document(raw)
    # Match source prose so a headline or short download introduction cannot confirm a body.
    paragraphs = {
        paragraph
        for node in doc.xpath("//p")
        if not _inside_navigation(node, full_page=True)
        and len(paragraph := _title(node.text_content())) >= 40
        and paragraph in text
    }
    return len(paragraphs) >= 2


def _publisher_pdfs(cursor, publisher):
    """Read only present, non-excluded PDF titles. Respect version-level attribution overrides."""
    cursor.execute(
        "WITH files AS (SELECT content_version_id AS version_id, "
        "url_value_json::jsonb #>> '{}' AS url, raw_sha256 AS sha256, NULL::text AS source_site "
        "FROM content_versions v JOIN content_blobs b ON b.sha256 = v.blob_sha256 "
        "WHERE b.availability = 'present' AND NOT EXISTS (SELECT 1 FROM excluded_urls x "
        "WHERE x.url_identity_sha256 = v.url_identity_sha256)) "
        "SELECT DISTINCT f.version_id, f.url, f.sha256, t.payload_value_json::jsonb #>> '{}' AS title "
        "FROM files f JOIN source_file_observations o ON o.content_version_id = f.version_id "
        "JOIN text_variants t ON t.content_version_id = f.version_id "
        "AND t.source_snapshot_id = o.source_snapshot_id AND t.field_name = 'title' "
        "AND NOT t.payload_is_null WHERE o.deleted_at_json = 'null' AND o.availability = 'present' "
        "AND (o.legacy_metadata_json::jsonb->>'detected_kind' = 'pdf' OR "
        "o.legacy_metadata_json::jsonb->>'content_type' ILIKE 'application/pdf%%' OR "
        "split_part(f.url, '?', 1) ILIKE '%%.pdf') "
        f"AND {source_sql()} = %s",
        (publisher,),
    )
    return [dict(row) for row in cursor.fetchall()]


def _rank_pdf_titles(title, rows):
    expected = _title(title)
    years = _TITLE_YEAR.findall(expected)
    ranked = {}
    for row in rows:
        candidate = _title(row["title"] or "")
        if not 0.75 * len(expected) <= len(candidate) <= 1.34 * len(expected):
            continue
        other_years = _TITLE_YEAR.findall(candidate)
        if years and other_years and years != other_years:
            continue
        matcher = SequenceMatcher(None, expected, candidate, autojunk=False)
        if matcher.quick_ratio() < 0.86 or (score := matcher.ratio()) < 0.86:
            continue
        key = row["version_id"]
        if key not in ranked or (score, row["title"]) > (
            ranked[key]["score"],
            ranked[key]["title"],
        ):
            ranked[key] = {**row, "score": score}
    return sorted(ranked.values(), key=lambda row: (-row["score"], row["version_id"]))


def _pdf_suggestions(cursor, root, page, title, cache):
    """Hints never supply fetch evidence or grant a material identity."""
    if not 12 <= len(_title(title)) <= 300:
        return []
    publisher = resolve_source(
        cursor.connection, url=page["url"], raw_source=None, raw_sha256=page["sha256"]
    )
    if publisher == PENDING_KEY:
        return []
    if publisher not in cache:
        cache[publisher] = _publisher_pdfs(cursor, publisher)
    suggestions = []
    for row in _rank_pdf_titles(title, cache[publisher])[:10]:
        if row["url"] == page["url"] or not _url(row["url"]):
            continue
        raw, _ = _read_raw(root, _version(cursor, row))
        if _kind(raw) != "pdf":
            continue
        suggestions.append({**row, "score": round(row["score"], 4), "source_key": publisher})
        if len(suggestions) == 5:
            break
    return suggestions


def _version(cursor, source):
    url, digest = source["url"], source["sha256"]
    cursor.execute(
        "SELECT v.content_version_id AS version_id, b.cas_relpath, b.byte_size, b.availability, "
        "EXISTS (SELECT 1 FROM content_versions other WHERE other.url_identity_sha256 = v.url_identity_sha256 "
        "AND other.content_version_id <> v.content_version_id) AS multiple_versions, "
        "(SELECT COALESCE(r.source_metadata_json::jsonb->>'original_declared_content_type', "
        "r.source_metadata_json::jsonb->>'content_type') FROM source_record_map r "
        "WHERE r.content_version_id = v.content_version_id AND r.source_table = 'files' "
        "AND r.source_metadata_json::jsonb->>'content_type' IS NOT NULL "
        "ORDER BY r.source_snapshot_id DESC, r.legacy_pk_json LIMIT 1) AS declared_content_type "
        "FROM content_versions v LEFT JOIN content_blobs b ON b.sha256 = v.blob_sha256 "
        "WHERE v.url_identity_sha256 = %s AND v.raw_sha256 = %s AND v.url_value_json::jsonb = %s",
        (hashlib.sha256(url.encode()).hexdigest(), digest, Json(url)),
    )
    row = cursor.fetchone()
    return {**dict(row), "url": url, "sha256": digest} if row else None


def _require_current_report_links(cursor, links):
    expected = {
        (link["page_version_id"], link["page_url"], link["page_sha256"]) for link in links
    } | {(link["target_version_id"], link["resolved_url"], link["target_sha256"]) for link in links}
    cursor.execute(
        "SELECT DISTINCT ON (url_identity_sha256) content_version_id, url_value_json, raw_sha256 "
        "FROM content_versions WHERE url_identity_sha256 = ANY(%s) "
        "ORDER BY url_identity_sha256, content_version_id DESC",
        (sorted({hashlib.sha256(url.encode()).hexdigest() for _, url, _ in expected}),),
    )
    current = {
        (version, json.loads(url), sha.strip() if sha else None)
        for version, url, sha in cursor.fetchall()
    }
    if expected != current:
        raise ValueError("reviewed report source or target is no longer current; preview again")


def _read_raw(root, record):
    if not record or record["availability"] != "present":
        return None, "unavailable"
    try:
        path = hub._resolve_artifact(Path(root).resolve(), record["cas_relpath"])
        raw = path.read_bytes()
    except (OSError, hub.ContentHubError):
        return None, "unavailable"
    if len(raw) != record["byte_size"] or hashlib.sha256(raw).hexdigest() != record["sha256"]:
        return None, "checksum_mismatch"
    return raw, "verified"


def _read_report_pdf(raw):
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
    except (PyPdfError, OSError, ValueError, IndexError, TypeError):
        return None, ""
    try:
        language = _language_code(reader.trailer["/Root"].get("/Lang"))
    except (PyPdfError, OSError, ValueError, TypeError, KeyError, AttributeError):
        language = ""
    return reader, language


def _australian_dialogue_cover(metadata_title, expected, lines):
    return bool(
        expected
        and metadata_title == expected
        and len(lines) >= 3
        and lines[0].casefold() == "dialogue paper"
        and _COVER_MONTH.fullmatch(lines[1])
        and any("".join(map(_title, lines[2:end])) == expected for end in range(3, 7))
    )


def _cover_title_prefixes(cover_lines):
    cover = ""
    for line in cover_lines[:4]:
        cover += _title(line)
        yield cover


def _pdf_cover(reader, *, raw_title=False):
    try:
        metadata = (reader.metadata.title or "") if reader.metadata else ""
        title = _text(metadata) if raw_title else _title(metadata)
        lines = [
            _text(line)
            for line in (reader.pages[0].extract_text() or "").splitlines()
            if _title(line)
        ]
    except (PyPdfError, OSError, ValueError, LookupError, TypeError):
        return None
    return title, lines


def _pdf_title_proof(reader, expected, *, cover_title=None, require_cover=False):
    cover = _pdf_cover(reader)
    if cover is None:
        return False
    title, lines = cover
    if not expected or (title and title != expected):
        return False
    if cover_title is not None and _australian_dialogue_cover(title, expected, lines):
        return True
    cover_lines = list(map(_title, lines))
    if not cover_lines:
        return not require_cover and cover_title is None and title == expected
    # A title may span a few cover lines. A later mention in ordinary prose is not title evidence.
    for end, cover in enumerate(_cover_title_prefixes(lines), start=1):
        if cover == expected:
            return True
        if cover == cover_title and title == expected:
            # On the publisher's split cover, the subtitle follows the report type and month.
            subtitle = expected[len(cover) :]
            return any(
                "".join(cover_lines[start : start + width]) == subtitle
                for start in range(end, min(end + 8, len(cover_lines)))
                for width in range(1, 5)
            )
        if not expected.startswith(cover):
            break
    return False


def _primary_anchor(link, title):
    if link.get("soa_report_card"):
        return bool(link.get("publisher_primary"))
    return (
        link.get("publisher_primary")
        or _title(link["anchor"]) == _title(title)
        or _REPORT_ANCHOR.fullmatch(link["anchor"])
        or re.fullmatch(
            r"(?:download|open|view|read) pdf(?: (?:file|document))?|下载(?:报告|全文)?\s*pdf|pdf\s*下载",
            link["anchor"],
            re.I,
        )
    )


def _attachment_role(link, page_language):
    label = f"{link['anchor']} {link['section']}".lower()
    if re.search(r"proceedings|compilation|collected papers|chapter|合订|论文集|分篇", label):
        return "compilation_part"
    if re.search(r"related|references?|further reading|相关|参考", label):
        return "related"
    if (
        link.get("soa_report_card")
        and not link.get("download_restriction")
        and link["anchor"].casefold() == "supplementary materials"
    ):
        return "supplement"
    if link.get("download_restriction") or re.search(
        r"\b(?:appendix|supplement|data table|spreadsheet)\b|附录|补充材料", label
    ):
        return "attachment"
    if (page_language and link["language"] and link["language"] != page_language) or re.search(
        r"translat(?:ion|ed)|chinese|español|traduction|译[文本]|中文版", label
    ):
        return "translation"


def report_download_candidate(link, page_language):
    """Prioritize the page's own files without promoting them to primary bodies."""
    return (
        not link.get("download_restriction")
        and (
            link.get("pdf_declared")
            or link.get("opaque_download")
            or _DOCUMENT.search(link["target_url"])
        )
        and _attachment_role(link, page_language)
        in {None, "attachment", "supplement", "translation"}
    )


def is_full_report_download(link, page_language):
    return bool(_REPORT_ANCHOR.fullmatch(link["anchor"])) and not _attachment_role(
        link, page_language
    )


def report_primary_candidate(link, page_title, page_language):
    return (
        link["declared_document"]
        and not _attachment_role(link, page_language)
        and bool(_primary_anchor(link, page_title))
    )


def _soa_report_cover_matches(reader, page_title, card_title):
    """Return True for a proven cover, False for a title mismatch, or None if unproven."""
    aliases = {_title(title) for title in (page_title, card_title)}
    complete_titles = {_title(title) for title in (page_title, card_title) if ":" in title}
    evidence = _pdf_cover(reader)
    if evidence is None:
        return None
    metadata_title, cover = evidence
    # SOA precedes the title with a folio or a printed month on these covers.
    for _ in range(2):
        if cover and (
            re.fullmatch(r"(?:[0-9]{1,3}|[A-Z])", cover[0])
            or _COVER_MONTH.fullmatch(_text(cover[0].replace("|", " ")))
        ):
            cover.pop(0)
        else:
            break
    if not cover:
        return None
    if metadata_title and metadata_title not in aliases:
        return False
    if any(title in (complete_titles or aliases) for title in _cover_title_prefixes(cover)):
        return True
    return None


def _role(link, page_title, page_language, valid_page, pdf):
    if role := _attachment_role(link, page_language):
        if role == "translation" and (
            not page_language or not link["language"] or link["language"] == page_language
        ):
            return "unclassified"
        return role
    expected = _title(page_title)
    if (
        valid_page
        and pdf is not None
        and len(expected) >= 12
        and _primary_anchor(link, page_title)
        and (
            _soa_report_cover_matches(pdf, page_title, link["anchor"])
            if link.get("soa_report_card")
            else _pdf_title_proof(
                pdf,
                expected,
                cover_title=(
                    _title(page_title.split(":", 1)[0]) if link.get("publisher_primary") else None
                ),
            )
        )
    ):
        return "primary"
    return "unclassified"


def _public_member(cursor, version_id):
    cursor.execute(
        "SELECT m.version_id, m.material_id, m.role, v.url_value_json, v.raw_sha256, "
        "EXISTS (SELECT 1 FROM content_versions other WHERE other.url_identity_sha256 = v.url_identity_sha256 "
        "AND other.content_version_id <> v.content_version_id) AS multiple_versions "
        "FROM report_material_members m JOIN content_versions v "
        "ON v.content_version_id = m.version_id WHERE m.version_id = %s",
        (version_id,),
    )
    row = dict(cursor.fetchone())
    row["url"] = json.loads(row.pop("url_value_json"))
    row["sha256"] = row.pop("raw_sha256").strip()
    return row


def _member(cursor, version_id):
    cursor.execute("SELECT * FROM report_material_members WHERE version_id = %s", (version_id,))
    return cursor.fetchone()


def _report_main_text(raw):
    doc = _report_document(raw)
    regions = _report_regions(doc) if doc is not None else []
    text = []
    for region in regions:
        for node in region.xpath(".//script|.//style|.//template|.//nav|.//aside|.//footer"):
            if node.getparent() is not None:
                node.drop_tree()
        text.append(_text(" ".join(region.itertext())))
    return tuple(part for part in text if part)


def _report_link_shape(links, language):
    return {
        (
            _report_attachment_url(link["target_url"]),
            link["anchor"],
            link["language"],
            _attachment_role(link, language),
            link["declared_document"],
            bool(link.get("publisher_primary")),
        )
        for link in links
    }


def _reviewed_translation_pair(evidence):
    return (
        evidence.get("translation_pair_reviewed") is True
        or evidence["reason"] == "operator_verified_source_and_pdf_cover"
        or bool(
            evidence.get("reviewed_document")
            and hub._HASH_RE.fullmatch(evidence.get("official_page_sha256") or "")
            and evidence.get("official_page_checked_at")
            and evidence.get("official_pdf_checked_at")
            and evidence.get("observed_sha256") == evidence["target_sha256"]
        )
    )


def _revalidate_report_pairs(
    cursor, root, page, raw, title, language, anchors, fetches, capture_finished, normalize, rules
):
    url, version = page["url"], page["version_id"]
    url_hash = hashlib.sha256(url.encode()).hexdigest()
    fresh = any(
        fetch.get("status") == "fetched" and fetch.get("sha256") for fetch in fetches.values()
    )
    prior = None
    if page["multiple_versions"]:
        cursor.execute(
            "SELECT p.content_version_id AS version_id, p.raw_sha256 AS sha256, "
            "b.cas_relpath, b.byte_size, b.availability FROM content_versions p "
            "JOIN content_blobs b ON b.sha256 = p.blob_sha256 "
            "WHERE p.url_identity_sha256 = %s AND p.url_value_json::jsonb = %s "
            "AND p.content_version_id < %s AND NOT EXISTS ("
            "SELECT 1 FROM content_versions newer WHERE newer.url_identity_sha256 = p.url_identity_sha256 "
            "AND newer.content_version_id > %s) AND EXISTS ("
            "SELECT 1 FROM report_attachment_evidence e WHERE e.page_version_id = p.content_version_id "
            "AND e.payload->>'status' = 'confirmed' AND e.payload->>'role' IN ('primary','translation') "
            "AND e.payload->>'actual_type' = 'pdf') ORDER BY p.content_version_id DESC LIMIT 1",
            (url_hash, Json(url), version, version),
        )
        prior = cursor.fetchone()
    if not (prior or fresh):
        return fetches, {}
    reusable = False
    previous_raw, _ = _read_raw(root, prior)
    if previous_raw is not None and capture_finished:
        errors = []
        old_title, old_language, old_valid, old_anchors = parse_report_links(
            previous_raw, url, normalize_url=normalize, report_rules=rules, rule_errors=errors
        )
        main = _report_main_text(raw)
        reusable = (
            not errors
            and old_valid
            and (title, language) == (old_title, old_language)
            and bool(main)
            and main == _report_main_text(previous_raw)
            and _report_link_shape(anchors, language) == _report_link_shape(old_anchors, language)
        )
    cursor.execute(
        "SELECT e.evidence_key, e.payload, e.page_version_id, t.content_version_id AS target_id, "
        "NOT EXISTS (SELECT 1 FROM content_versions newer "
        "WHERE newer.url_identity_sha256 = t.url_identity_sha256 "
        "AND newer.content_version_id > t.content_version_id) AS current "
        "FROM content_versions p JOIN report_attachment_evidence e "
        "ON e.page_version_id = p.content_version_id AND p.raw_sha256 = e.payload->>'page_sha256' "
        "JOIN content_versions t "
        "ON t.content_version_id = e.target_version_id "
        "AND t.url_value_json::jsonb #>> '{}' = e.payload->>'resolved_url' "
        "AND t.raw_sha256 = e.payload->>'target_sha256' "
        "WHERE p.url_identity_sha256 = %s AND (p.content_version_id < %s OR "
        "(%s AND p.content_version_id = %s)) "
        "AND e.payload->>'page_url' = %s AND e.payload->>'page_language' = %s "
        "AND e.payload->>'status' = 'confirmed' AND e.payload->>'role' IN ('primary','translation') "
        "AND e.payload->>'actual_type' = 'pdf' ORDER BY p.content_version_id DESC, e.evidence_key",
        (url_hash, version, fresh, version, url, language),
    )
    pairs = {}
    prior_actions = set()
    prior_translations = {}
    current_primary = False
    for row in cursor.fetchall():
        previous = row["payload"]
        key = _report_attachment_url(previous["target_url"]), previous["role"]
        pairs.setdefault(key, {}).setdefault((row["target_id"], row["page_version_id"]), row)
        prior_actions.add((previous["role"], previous["anchor"], previous["language"]))
        if previous["role"] == "primary" and row["page_version_id"] == version:
            current_primary = True
        translated_language = previous["language"]
        if (
            previous["role"] == "translation"
            and translated_language
            and translated_language != language
        ):
            exact_pairs = prior_translations.setdefault(translated_language, {})
            if row["current"]:
                identity = key[0], previous["resolved_url"], previous["target_sha256"]
                current, reviewed = exact_pairs.get(identity, (False, False))
                exact_pairs[identity] = (
                    current or row["page_version_id"] == version,
                    reviewed or _reviewed_translation_pair(previous),
                )
    if not pairs:
        return fetches, prior_translations
    updated = dict(fetches)
    for anchor in anchors:
        target = anchor["target_url"]
        role = _attachment_role(anchor, language) or (
            "primary" if report_primary_candidate(anchor, title, language) else None
        )
        matching = pairs.get((_report_attachment_url(target), role), {})
        capture_key = target if target in updated else _report_capture_url(target, normalize)
        capture = updated.get(capture_key)
        if capture and capture.get("status") == "fetched" and capture.get("sha256"):
            if role == "primary" and current_primary:
                # Keep exact pending versions under the existing primary assignment check.
                continue
            same_action = (role, anchor["anchor"], anchor["language"]) in prior_actions
            if (matching or same_action) and not any(
                row["current"]
                and row["payload"]["target_sha256"] == capture["sha256"]
                and row["payload"]["resolved_url"] == capture.get("url")
                for row in matching.values()
            ):
                updated[capture_key] = {
                    **capture,
                    "status": "source_recheck_required",
                    "observed_sha256": capture["sha256"],
                    "sha256": None,
                }
            continue
        if not reusable:
            continue
        matching_snapshot = [
            row for row in matching.values() if row["page_version_id"] == prior["version_id"]
        ]
        if len(matching_snapshot) != 1:
            continue
        [row] = matching_snapshot
        if capture and not (
            capture.get("status") == "source_recheck_required"
            and capture.get("observed_sha256") == row["payload"]["target_sha256"]
            and capture.get("url") == row["payload"]["resolved_url"]
        ):
            continue
        if row["current"]:
            previous = row["payload"]
            request_url = (
                previous.get("request_url")
                or previous.get("response_url")
                or previous["resolved_url"]
            )
            if cia_report_request_url(target) and (
                _report_attachment_url(request_url) != _report_attachment_url(target)
            ):
                continue
            updated[capture_key] = {
                "status": "fetched",
                "url": previous["resolved_url"],
                "response_url": previous.get("response_url"),
                "sha256": previous["target_sha256"],
                "observed_sha256": previous["target_sha256"],
                "provenance": "revalidated_report_pair",
                "previous_evidence_key": row["evidence_key"].strip(),
                **({"request_url": request_url} if cia_report_request_url(target) else {}),
            }
    return updated, prior_translations


def _introduction_core(raw, url):
    doc = _report_document(raw)
    if doc is None:
        return None
    regions = _report_regions(doc)
    if not regions:
        return None
    for region in regions:
        for node in region.xpath(
            ".//address[not(ancestor::address)] | .//p[not(ancestor::address)]"
        ):
            if node.tag != "address" and not _CONTACT_NOTE.fullmatch(_text(node.text_content())):
                continue
            if node.xpath(".//object|.//embed|.//iframe|.//img|.//audio|.//video"):
                continue
            if any(
                not href.lower().startswith(("mailto:", "tel:"))
                for href in node.xpath(".//a[@href]/@href")
            ):
                continue
            node.drop_tree()
        # Ignore indentation around blocks affected by an added or removed contact note.
        if region.text and region.text.isspace():
            region.text = None
        for child in region:
            if child.tail and child.tail.isspace():
                child.tail = None
    return (
        _text(doc.xpath("string((//title)[1])")),
        report_link_base(url, doc.xpath("string((//base[@href])[1]/@href)")),
        tuple(html.tostring(region, encoding="unicode", with_tail=False) for region in regions),
    )


def _earlier_unpaired_introduction(
    cursor,
    root,
    page,
    raw,
    title,
    language,
    possible,
    normalize_url,
    report_rules,
    rule_errors,
    *,
    compare_target_url,
    soa_cover_proven,
):
    if not page["multiple_versions"] or not language:
        return None, False
    targets = {link["target_url"] for link in possible}
    possible_urls = set(map(compare_target_url, targets))
    if len(possible_urls) != 1:
        return None, False
    cursor.execute(
        "SELECT p.content_version_id AS version_id, p.raw_sha256 AS sha256, "
        "m.material_id, b.cas_relpath, b.byte_size, b.availability "
        "FROM content_versions p JOIN content_blobs b ON b.sha256 = p.blob_sha256 "
        "JOIN report_material_members m ON m.version_id = p.content_version_id "
        "WHERE p.url_identity_sha256 = %s AND p.url_value_json::jsonb = %s "
        "AND p.content_version_id < %s AND m.role = 'introduction' "
        "AND NOT EXISTS (SELECT 1 FROM report_material_members body "
        "WHERE body.material_id = m.material_id AND body.role = 'body') "
        "AND EXISTS (SELECT 1 FROM report_attachment_evidence e "
        "WHERE e.page_version_id = p.content_version_id AND e.target_version_id IS NULL "
        "AND e.payload->>'reason' IN ('not_in_hub', 'retrieval_failed') "
        "AND e.payload->>'target_url' = ANY(%s))",
        (
            hashlib.sha256(page["url"].encode()).hexdigest(),
            Json(page["url"]),
            page["version_id"],
            sorted(targets),
        ),
    )
    previous = cursor.fetchall()
    if not previous:
        return None, False
    core = _introduction_core(raw, page["url"])
    if core is None:
        return None, False
    matches = set()
    unverified = set()
    for record in previous:
        record["sha256"] = record["sha256"].strip()
        old, check = _read_raw(root, record)
        if check != "verified":
            continue
        errors = []
        old_title, old_language, valid, links = parse_report_links(
            old,
            page["url"],
            normalize_url=normalize_url,
            report_rules=report_rules,
            rule_errors=errors,
            _allow_soa_cover_identity=soa_cover_proven,
        )
        rule_errors.extend(errors)
        if not valid or old_title != title or old_language != language:
            continue
        old_targets = set()
        for link in links:
            if _primary_anchor(link, title) and not _attachment_role(link, language):
                target = compare_target_url(link["target_url"])
                if "soa_file_type" not in link or target in possible_urls:
                    old_targets.add(target)
        unverified_targets = {
            compare_target_url(link["target_url"])
            for error in errors
            for link in error["links"]
            if link.get("publisher_primary")
        }
        if not old_targets <= possible_urls <= old_targets | unverified_targets:
            continue
        if _introduction_core(old, page["url"]) != core:
            continue
        if not unverified_targets <= old_targets:
            unverified.add(record["material_id"])
        else:
            matches.add(record["material_id"])
        if len(matches) > 1:
            return None, False
    return next(iter(matches), None), bool(unverified - matches)


def _primary_material_id(cursor, page, body_id, earlier_introduction):
    page_id = page["version_id"]
    cursor.execute(
        "SELECT e.page_version_id, e.target_version_id FROM report_attachment_evidence e "
        "JOIN content_versions p ON p.content_version_id = e.page_version_id "
        "WHERE e.payload->>'role' = 'primary' AND e.payload->>'status' = 'confirmed' "
        "AND (e.page_version_id = %s OR (e.target_version_id = %s AND p.url_value_json::jsonb <> %s)) "
        "AND NOT (e.page_version_id = %s AND e.target_version_id = %s) LIMIT 1",
        (page_id, body_id, Json(page["url"]), page_id, body_id),
    )
    if cursor.fetchone() is not None:
        return None
    introduction, body = _member(cursor, page_id), _member(cursor, body_id)
    if introduction and introduction["material_id"] != page_id and body is None:
        # An introduction group can acquire its first body after the pages are matched.
        cursor.execute(
            "SELECT 1 FROM report_material_members WHERE material_id = %s AND role = 'body' LIMIT 1",
            (introduction["material_id"],),
        )
        if cursor.fetchone() is not None:
            return None
    if earlier_introduction is not None and body is None:
        if introduction is None:
            return earlier_introduction
        if introduction["role"] == "introduction" and introduction["material_id"] == page_id:
            cursor.execute(
                "SELECT 1 FROM report_material_members WHERE material_id = %s AND version_id <> %s LIMIT 1",
                (page_id, page_id),
            )
            if cursor.fetchone() is None:
                return earlier_introduction
    if not (introduction and body and introduction["material_id"] != body["material_id"]):
        return (
            introduction["material_id"]
            if introduction
            else body["material_id"]
            if body
            else body_id
        )
    if introduction["material_id"] != page_id or introduction["role"] != "introduction":
        return None
    # Only a provisional singleton may rejoin the group of its own earlier, verified introduction.
    cursor.execute(
        "SELECT 1 FROM report_attachment_evidence e "
        "JOIN content_versions p ON p.content_version_id = e.page_version_id "
        "JOIN report_material_members m ON m.version_id = e.page_version_id "
        "WHERE e.target_version_id = %s AND e.page_version_id <> %s "
        "AND e.payload->>'role' = 'primary' AND e.payload->>'status' = 'confirmed' "
        "AND p.url_value_json::jsonb = %s AND m.material_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM report_material_members sibling "
        "WHERE sibling.material_id = %s AND sibling.version_id <> %s) LIMIT 1",
        (body_id, page_id, Json(page["url"]), body["material_id"], page_id, page_id),
    )
    return body["material_id"] if cursor.fetchone() else None


def _put_member(cursor, version_id, material_id, role):
    cursor.execute(
        "INSERT INTO report_material_members (version_id, material_id, role) "
        "VALUES (%s, %s, %s) ON CONFLICT (version_id) DO UPDATE "
        "SET material_id = excluded.material_id, role = excluded.role "
        "WHERE (report_material_members.material_id, report_material_members.role) "
        "IS DISTINCT FROM (excluded.material_id, excluded.role) RETURNING version_id",
        (version_id, material_id, role),
    )
    return cursor.fetchone() is not None


def _put_aliases(cursor, material_id, *version_ids):
    aliases = []
    for alias_id in version_ids:
        if alias_id == material_id:
            continue
        cursor.execute(
            "INSERT INTO report_material_aliases (alias_id, material_id) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING RETURNING alias_id",
            (alias_id, material_id),
        )
        if cursor.fetchone():
            aliases.append({"alias_id": alias_id, "material_id": material_id})
    return aliases


def _assign_primary(cursor, page_id, body_id, material_id):
    changed = [
        _public_member(cursor, version_id)
        for version_id, role in ((page_id, "introduction"), (body_id, "body"))
        if _put_member(cursor, version_id, material_id, role)
    ]
    return changed, _put_aliases(cursor, material_id, page_id, body_id)


def _soa_ordinary_cover_year(raw, page_url, title):
    from .publication_dates import extract_original_dates

    # The directory year can rule out a mismatch but supplies no publication date.
    year = urlsplit(page_url).path.split("/")[3]
    dates = extract_original_dates(raw, page_url, title, normalize_html_url=_soa_https_url)
    if dates["reason"] not in {None, "original_publication_date_unconfirmed"} or any(
        fact["semantic"] == "publication" and fact["value"] and fact["value"][:4] != year
        for fact in dates["evidence"]
    ):
        return None
    return year


def _apply_soa_ordinary_cover(raw, page_url, title, evidence, cover_pdfs, targets):
    expected = _title(title)
    if len(expected) < 12:
        return False
    possible = set()
    matches = []
    for link in evidence:
        if link["role"] not in {"primary", "unclassified"} or not _primary_anchor(link, title):
            continue
        target = targets[link["target_url"]]
        if link["reason"] == "role_unproven":
            pdf, language = cover_pdfs[link["position"]]
            if pdf is not None and language == "en" and (cover := _pdf_cover(pdf)):
                metadata, lines = cover
                month = lines[0] if lines and _COVER_MONTH.fullmatch(lines[0]) else ""
                cover_lines = lines[1:] if month else lines
                heading_ends = {
                    heading: end
                    for end, heading in enumerate(_cover_title_prefixes(cover_lines), start=1)
                }
                if metadata in heading_ends:
                    if metadata != expected and expected not in heading_ends:
                        continue
                    title_end = heading_ends[metadata]
                    if (
                        month
                        and not link.get("soa_report_card")
                        and metadata == expected
                        and not any(
                            _SOA_COVER_ATTACHMENT.fullmatch(line)
                            for line in cover_lines[title_end : title_end + 1]
                        )
                        and all(
                            _soa_report_file_type(url, allow_default_port=True) == "pdf"
                            for url in (
                                link["target_url"],
                                link["resolved_url"],
                                link["response_url"] or link["resolved_url"],
                            )
                        )
                    ):
                        matches.append((link, month[-4:]))
        possible.add(link["target_version_id"] or target)
    if not matches:
        return False
    year = _soa_ordinary_cover_year(raw, page_url, title)
    matched_links = [link for link, cover_year in matches if cover_year == year]
    if len(possible) > 1:
        # Two proven bodies need the existing version-conflict handling.
        proven_versions = {link["target_version_id"] for link in matched_links}
        proven_versions.update(
            link["target_version_id"]
            for link in evidence
            if link["role"] == "primary" and link["status"] == "confirmed"
        )
        if len(proven_versions) < 2:
            return False
    for link in matched_links:
        link.update(role="primary", status="confirmed", reason="verified_source_and_target")
    return bool(matched_links)


def _linked_title_lines(expected, lines, *, conflicting_year=False):
    # A heading for related reports ends the current title block.
    for index, line in enumerate(lines[:14]):
        if re.fullmatch(r"(?:related reports?|references?)(?::.*)?", line, re.I):
            lines = lines[:index]
            break
    # Review only the cover window used for the verified weak-label samples.
    year_template = _TITLE_YEAR.sub("#", expected) if conflicting_year else ""
    for start in range(min(10, len(lines))):
        normalized = ""
        for index in range(start, min(start + 5, len(lines))):
            normalized += _title(lines[index])
            matches = normalized == expected
            if conflicting_year:
                matches = (
                    normalized != expected and _TITLE_YEAR.sub("#", normalized) == year_template
                )
            if matches:
                return [
                    {"line": offset + 1, "text": lines[offset]}
                    for offset in range(start, index + 1)
                ]
            if not conflicting_year and not expected.startswith(normalized):
                break
    return []


def _linked_suggestion_order(item):
    return (
        bool(set(item["reasons"]) - {"anchor_title_unproven"}),
        item["file_count"] != 1,
        not item["metadata_matches"],
        not item["cover_title_matches"],
        -item["title_score"],
        item["page_url"],
        item["page_version_id"],
        item["position"],
        item["target_version_id"],
    )


def _linked_secondary_role(link, language, expected, lines):
    if role := _attachment_role(link, language):
        return role
    label = f"{link['anchor']} {link['section']}"
    if re.search(r"\b(?:abstract|executive summary|report summary)\b", label, re.I):
        return "abstract"
    if re.search(r"\b(?:essay collection|collection of essays)\b", label, re.I):
        return "compilation_part"
    if lines:
        cover_role = {"executive summary": "abstract", "collection of essays": "compilation_part"}
        if role := cover_role.get(lines[0].casefold()):
            title_lines = _linked_title_lines(expected, lines[1:6])
            if title_lines and title_lines[0]["line"] == 1:
                return role


def _linked_pdf_suggestions(title, language, anchors, links, pdfs, normalize_url):
    expected = _title(title)
    if not pdfs or len(expected) < 12:
        return []
    normalize = normalize_url or (lambda url: url)
    file_urls = set()
    primary_urls = set()
    secondary_roles = {}
    covers = {}
    observed = {link["position"]: link for link in links}
    for anchor in anchors:
        position = anchor["position"]
        evidence = observed.get(position, {})
        actual_type = evidence.get("actual_type")
        reason = evidence.get("reason")
        if actual_type == "html" or reason == "returned_html":
            continue
        url = normalize(anchor["target_url"])
        version = evidence.get("target_version_id")
        declared = anchor["declared_document"]
        if (
            declared
            or anchor.get("opaque_download")
            or urlsplit(url).path.lower().endswith(".zip")
            or (version is not None and actual_type not in {"unavailable", "unknown"})
        ):
            file_urls.add(url)
        if position in pdfs and version not in covers:
            pdf, _ = pdfs[position]
            covers[version] = (_pdf_cover(pdf, raw_title=True) if pdf is not None else None) or (
                "",
                [],
            )
        lines = covers[version][1] if position in pdfs else []
        review_link = {**anchor, "language": evidence.get("pdf_language") or anchor["language"]}
        if role := _linked_secondary_role(review_link, language, expected, lines):
            secondary_roles[position] = role
            continue
        if reason in {"declared_pdf_mismatch", "language_conflict"}:
            continue
        if version is not None and actual_type not in {"pdf", "unavailable"}:
            continue
        if (declared or position in pdfs) and _primary_anchor(anchor, title):
            primary_urls.add(url)
    expected_years = _TITLE_YEAR.findall(expected)
    suggestions = []
    for link in links:
        position = link["position"]
        if position not in pdfs:
            continue
        if (
            link["role"] == "primary"
            and position not in secondary_roles
            and len(primary_urls) == 1
            and not link["target_multiple_versions"]
        ):
            continue
        version = link["target_version_id"]
        _, pdf_language = pdfs[position]
        metadata, lines = covers[version]
        cover_lines = _linked_title_lines(expected, lines)
        year_conflict_lines = (
            _linked_title_lines(expected, lines, conflicting_year=True)
            if expected_years and not cover_lines
            else []
        )
        metadata_matches = _title(metadata) == expected
        reasons = []
        if not _primary_anchor(link, title):
            reasons.append("anchor_title_unproven")
        if len(file_urls) > 1:
            reasons.append("multiple_linked_files")
        if len(primary_urls) > 1:
            reasons.append("multiple_primary_candidates")
        if link["target_multiple_versions"]:
            reasons.append("multiple_target_versions")
        if pdf_language and (
            (language and language != pdf_language)
            or (link.get("anchor_language") and link["anchor_language"] != pdf_language)
        ):
            reasons.append("language_conflict")
        if position in secondary_roles:
            reasons.append(secondary_roles[position])
        if not metadata_matches:
            reasons.append("metadata_title_mismatch" if metadata else "metadata_title_missing")
        if not cover_lines:
            reasons.append("cover_title_unproven")
        pdf_years = _TITLE_YEAR.findall(_title(metadata))
        if year_conflict_lines or (expected_years and pdf_years and expected_years != pdf_years):
            reasons.append("title_year_conflict")
        if not reasons:
            reasons.append(link["reason"])
        suggestions.append(
            {
                **{
                    key: link[key]
                    for key in (
                        "page_url",
                        "page_sha256",
                        "page_version_id",
                        "page_title",
                        "page_language",
                        "target_url",
                        "target_sha256",
                        "target_version_id",
                        "target_multiple_versions",
                        "anchor",
                        "position",
                    )
                },
                "pdf_language": pdf_language,
                "metadata_title": metadata,
                "metadata_matches": metadata_matches,
                "cover_lines": cover_lines,
                "cover_title_matches": bool(cover_lines),
                **(
                    {"cover_year_conflict_lines": year_conflict_lines}
                    if year_conflict_lines
                    else {}
                ),
                "file_count": len(file_urls),
                "primary_candidate_count": len(primary_urls),
                "reasons": reasons,
            }
        )
    scores = {
        item["version_id"]: round(item["score"], 4)
        for item in _rank_pdf_titles(
            title,
            [
                {"version_id": item["target_version_id"], "title": item["metadata_title"]}
                for item in suggestions
            ],
        )
    }
    for item in suggestions:
        item["title_score"] = scores.get(item["target_version_id"], 0.0)
    return sorted(suggestions, key=_linked_suggestion_order)


def _candidate_links(
    cursor,
    root,
    page,
    title,
    language,
    valid_page,
    anchors,
    fetches,
    normalize_url,
    unavailable_positions,
    *,
    soa_cover_raw=None,
    linked_pdfs=None,
    prior_translations=None,
):
    normalize = normalize_url or _report_attachment_url
    candidates = {anchor["target_url"]: normalize(anchor["target_url"]) for anchor in anchors}
    urls = list(set(candidates.values()))
    cursor.execute(
        "SELECT url_value_json::jsonb #>> '{}' AS url, EXISTS ("
        "SELECT 1 FROM source_file_observations o WHERE o.content_version_id = v.content_version_id "
        "AND (o.legacy_metadata_json::jsonb->>'content_type' ILIKE '%%pdf%%' "
        "OR o.legacy_metadata_json::jsonb->>'detected_kind' = 'pdf')) AS pdf "
        "FROM content_versions v WHERE url_identity_sha256 = ANY(%s)",
        ([hashlib.sha256(url.encode()).hexdigest() for url in urls],),
    )
    archived = cursor.fetchall()
    known = {row["url"] for row in archived}
    known_documents = {row["url"] for row in archived if row["pdf"]}
    inspected = {}
    cover_pdfs = {} if soa_cover_raw is not None else None
    evidence = []
    for anchor in anchors:
        requested = anchor["target_url"]
        target_url = candidates[requested]
        capture_url = (
            requested if requested in fetches else _report_capture_url(requested, normalize_url)
        )
        if (
            soa_cover_raw is not None
            and not anchor.get("soa_report_card")
            and _soa_report_file_type(requested, allow_default_port=True) == "pdf"
        ):
            if requested in fetches:
                capture_url = requested
            elif target_url not in fetches:
                alternate = _soa_alternate_https_url(requested)
                alternate_fetch = fetches.get(alternate, {})
                if (
                    alternate in candidates
                    and alternate_fetch.get("status") == "fetched"
                    and alternate_fetch.get("sha256")
                ):
                    capture_url = alternate
        fetch = fetches.get(capture_url)
        if not anchor["declared_document"] and not fetch and target_url not in known_documents:
            continue
        if capture_url not in inspected:
            target = _version(cursor, fetch) if fetch and fetch.get("sha256") else None
            raw, check = _read_raw(root, target)
            original_format = (
                inspect_original(
                    raw,
                    (fetch.get("original_format") or {}).get(
                        "declared_content_type", target["declared_content_type"] or ""
                    ),
                    fetch.get("response_url") or target["url"],
                )
                if raw is not None
                else (fetch or {}).get("original_format")
            )
            kind = original_format["observed_type"] if raw is not None else "unavailable"
            pdf, pdf_language = _read_report_pdf(raw) if kind == "pdf" else (None, "")
            inspected[capture_url] = target, check, kind, pdf, pdf_language, original_format
        target, check, kind, pdf, pdf_language, original_format = inspected[capture_url]
        if (
            linked_pdfs is not None
            and anchor["position"] not in unavailable_positions
            and kind == "pdf"
            and check == "verified"
            and fetch["status"] == "fetched"
            and target["url"] in (requested, target_url)
            and capture_url in (requested, target_url)
        ):
            linked_pdfs[anchor["position"]] = (pdf, pdf_language)
        if cover_pdfs is not None:
            cover_pdfs[anchor["position"]] = pdf, pdf_language
        status, reason = "pending", "version_unproven"
        anchor_language = anchor["anchor_language"]
        language_conflict = bool(
            pdf_language and anchor_language and pdf_language != anchor_language
        )
        link_language = pdf_language or anchor["language"]
        rule_failed = anchor["position"] in unavailable_positions
        # The alternate request lookup only supplies cover evidence to the enabled SOA rule.
        baseline_pdf = pdf if capture_url in (requested, target_url) else None
        role = (
            "unclassified"
            if language_conflict or rule_failed
            else _role(
                {**anchor, "language": link_language}, title, language, valid_page, baseline_pdf
            )
        )
        if fetch and fetch.get("status") == "fetched" and target is None:
            status, reason = "pending", "awaiting_hub_version"
        elif not fetch and target_url not in known:
            status, reason = "missing", "not_in_hub"
        elif fetch and fetch["status"] in {"source_recheck_required", "retrieval_failed"}:
            status, reason = "pending", fetch["status"]
        elif fetch and fetch.get("status") != "fetched":
            status, reason = (
                "unavailable",
                fetch.get("rejection_reason")
                or (
                    "returned_html" if fetch.get("actual_type") == "html" else str(fetch["status"])
                ),
            )
        elif target and check != "verified":
            status, reason = "unavailable", check
        elif target and kind == "html":
            status, reason = "unavailable", "returned_html"
        elif (
            target
            and kind != "pdf"
            and (
                anchor.get("pdf_declared")
                or urlsplit(requested).path.lower().endswith(".pdf")
                or original_format["declared_extension"] == ".pdf"
            )
        ):
            status, reason = "unavailable", "declared_pdf_mismatch"
        elif language_conflict:
            status, reason = "pending", "language_conflict"
        elif (
            fetch
            and fetch.get("previous_evidence_key")
            and role != "translation"
            and (not pdf or not (cover := _pdf_cover(pdf)) or not cover[1])
        ):
            status, reason = "pending", "pdf_cover_unproven"
        elif target and kind not in {"html", "unavailable"}:
            if role == "unclassified":
                status, reason = "pending", "role_unproven"
            else:
                status, reason = "confirmed", "verified_source_and_target"
                prior_pairs = (prior_translations or {}).get(link_language)
                if role == "translation" and prior_pairs is not None:
                    identity = _report_attachment_url(requested), target["url"], target["sha256"]
                    pairing = prior_pairs.get(identity)
                    if pairing is None or not (
                        any(pairing)
                        or (pdf and _pdf_title_proof(pdf, _title(title), require_cover=True))
                    ):
                        status, reason = "pending", "source_recheck_required"
                        fetch = {**fetch, "actual_type": kind, "observed_sha256": target["sha256"]}
                        target = None
        if rule_failed:
            status = "pending"
            reason = (fetch or {}).get("rejection_reason") or "rule_evidence_unavailable"
            if check == "verified" and fetch["status"] == "fetched":
                if kind != "pdf":
                    reason = "returned_html" if kind == "html" else "declared_pdf_mismatch"
                elif pdf is not None and not language_conflict:
                    if pdf_language and language and pdf_language != language:
                        reason = "pdf_language_mismatch"
                    elif _soa_report_cover_matches(pdf, title, anchor["anchor"]) is False:
                        reason = "pdf_title_mismatch"
        evidence.append(
            {
                **{
                    key: val
                    for key, val in anchor.items()
                    if key not in {"anchor_language", "declared_document", "opaque_download"}
                },
                **({"pdf_language": pdf_language} if pdf_language else {}),
                **({"anchor_language": anchor_language} if language_conflict else {}),
                "language": link_language,
                "role": role,
                "status": status,
                "reason": reason,
                "page_url": page["url"],
                "page_sha256": page["sha256"],
                "page_title": title,
                "page_language": language,
                "page_version_id": page["version_id"],
                "page_multiple_versions": page["multiple_versions"],
                "target_version_id": target["version_id"] if target else None,
                "target_multiple_versions": target["multiple_versions"] if target else None,
                "target_sha256": target["sha256"] if target else None,
                "resolved_url": fetch.get("url") if fetch else None,
                "response_url": (fetch or {}).get("response_url"),
                **(
                    {"request_url": cia_report_request_url(fetch.get("request_url")) or capture_url}
                    if fetch and cia_report_request_url(requested)
                    else {}
                ),
                "actual_type": kind if target else (fetch or {}).get("actual_type", "unavailable"),
                "observed_sha256": (fetch or {}).get("observed_sha256"),
                **({"original_format": original_format} if original_format else {}),
                **(
                    {"rejection_error": fetch["rejection_error"]}
                    if fetch and fetch.get("rejection_error")
                    else {}
                ),
                **(
                    {"retrieval_error": fetch["retrieval_error"]}
                    if fetch and fetch.get("retrieval_error")
                    else {}
                ),
                "provenance": (fetch or {}).get("provenance")
                or ("normal_discovery" if fetch else None),
                **(
                    {"previous_evidence_key": fetch["previous_evidence_key"]}
                    if fetch and fetch.get("previous_evidence_key")
                    else {}
                ),
            }
        )
    soa_cover_proven = bool(cover_pdfs) and _apply_soa_ordinary_cover(
        soa_cover_raw, page["url"], title, evidence, cover_pdfs, candidates
    )
    return evidence, soa_cover_proven


def observe_report_page(
    root,
    source,
    fetches,
    *,
    database_url=None,
    schema=hub.HUB_SCHEMA,
    live=False,
    capture_finished=True,
    pdf_title_cache=None,
    apply=False,
    normalize_url=None,
    report_rules=None,
    reviewed_links=None,
):
    """Inspect an archived page; apply only exact observed target evidence."""
    rules = _report_rule_modes(report_rules)
    if "observe" in rules.values():
        live = apply = False
    if rules.get(SOA_ORDINARY_COVER_RULE) == "observe":
        rules = {**rules, SOA_ORDINARY_COVER_RULE: "enabled"}
    fetches = _report_attachment_fetches(fetches)
    connection = hub._connect(database_url)
    try:
        if reviewed_links is not None:
            connection.set_session(isolation_level="READ COMMITTED")
        with connection.cursor(cursor_factory=DictCursor) as cursor:
            hub._require_current_schema(cursor, hub._validate_schema(schema))
            page = _version(cursor, source)
            raw, check = _read_raw(root, page)
            if raw is None or _kind(raw) != "html":
                if reviewed_links is not None:
                    raise ValueError("reviewed report original is no longer verifiable")
                return {
                    "changed": False,
                    "links": [],
                    "page_status": check if raw is None else "non_html",
                }
            rule_errors = []
            title, language, valid_page, anchors = parse_report_links(
                raw,
                page["url"],
                normalize_url=normalize_url,
                report_rules=rules,
                rule_errors=rule_errors,
            )
            prior_translations = None
            if (
                live
                and valid_page
                and language
                and (page["multiple_versions"] or fetches)
                and not rule_errors
            ):
                fetches, prior_translations = _revalidate_report_pairs(
                    cursor,
                    root,
                    page,
                    raw,
                    title,
                    language,
                    anchors,
                    fetches,
                    capture_finished,
                    normalize_url,
                    rules,
                )
            arch_preview = {}
            if (
                valid_page
                and not (live or apply)
                and rules.get(SOA_ARCH_ENTRY_RULE) in {"enabled", "observe"}
            ):
                entries = _soa_arch_entries(raw, page["url"], anchors, normalize_url)
                if entries:
                    arch_preview["arch_entries"] = entries
            cover_page = (
                rules.get(SOA_ORDINARY_COVER_RULE) == "enabled"
                and language == "en"
                and _soa_report_page(_soa_https_url(page["url"]))
            )

            review_linked_pdfs = (
                not (live or apply)
                and rules.get(SOA_LINKED_TITLE_RULE) in {"enabled", "observe"}
                and urlsplit(page["url"]).hostname in _SOA_HOSTS
            )

            def read_candidates(valid, page_anchors, errors):
                unavailable = [link for error in errors for link in error["links"]]
                if unavailable:
                    page_anchors = sorted(
                        page_anchors + unavailable, key=lambda link: link["position"]
                    )
                positions = {link["position"] for link in unavailable}
                linked_pdfs = {} if review_linked_pdfs and valid else None
                links, cover_proven = _candidate_links(
                    cursor,
                    root,
                    page,
                    title,
                    language,
                    valid,
                    page_anchors,
                    fetches,
                    normalize_url,
                    positions,
                    soa_cover_raw=raw if cover_page and valid else None,
                    linked_pdfs=linked_pdfs,
                    prior_translations=prior_translations,
                )
                return links, positions, cover_proven, linked_pdfs

            evidence = linked_pdfs = None
            soa_cover_proven = False
            if cover_page and fetches and not valid_page:
                # The alternate page identity must earn a month-cover proof before it
                # can affect the existing relationship and competition checks.
                alternate_errors = []
                _, _, alternate_valid, alternate_anchors = parse_report_links(
                    raw,
                    page["url"],
                    normalize_url=normalize_url,
                    report_rules=rules,
                    rule_errors=alternate_errors,
                    _allow_soa_cover_identity=True,
                )
                if alternate_valid:
                    links, positions, cover_proven, linked_pdfs = read_candidates(
                        alternate_valid, alternate_anchors, alternate_errors
                    )
                    if cover_proven:
                        evidence, unavailable_positions, soa_cover_proven = links, positions, True
                        valid_page, anchors, rule_errors = (
                            alternate_valid,
                            alternate_anchors,
                            alternate_errors,
                        )
            if evidence is None:
                evidence, unavailable_positions, soa_cover_proven, linked_pdfs = read_candidates(
                    valid_page, anchors, rule_errors
                )

            def find_suggestions():
                if not live:
                    return []
                return _pdf_suggestions(
                    cursor,
                    root,
                    page,
                    title or source.get("title", ""),
                    pdf_title_cache if pdf_title_cache is not None else {},
                )

            if not evidence:
                if reviewed_links is not None:
                    raise ValueError("reviewed report relationships are no longer present")
                return {
                    "changed": False,
                    "links": [],
                    "page_status": check,
                    "pdf_suggestions": find_suggestions(),
                    **arch_preview,
                    **({"rule_errors": rule_errors} if rule_errors else {}),
                }
            writing = live or apply
            if writing:
                # Assignment and revision order share a lock so committed revisions cannot overtake.
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"report-materials:{schema}",),
                )
            confirmed_bodies = [
                item
                for item in evidence
                if item["role"] == "primary" and item["status"] == "confirmed"
            ]
            candidates = {item["target_version_id"] for item in confirmed_bodies}
            expected_title = _title(title)
            # Extra SOA cards enter the grouping decision only after their body is verified.
            possible = [
                item
                for item in evidence
                if valid_page
                and len(expected_title) >= 12
                and item["role"] in {"primary", "unclassified"}
                and (
                    "soa_file_type" not in item
                    or item["role"] == "primary"
                    and item["status"] == "confirmed"
                )
                and _primary_anchor(item, title)
                and not (
                    item["position"] in unavailable_positions
                    and item["reason"]
                    in {
                        "returned_html",
                        "declared_pdf_mismatch",
                        "pdf_language_mismatch",
                        "pdf_title_mismatch",
                    }
                )
            ]

            def compare_target_url(url):
                normalized = normalize_url(url) if normalize_url else url
                return _soa_https_url(normalized) if soa_cover_proven else normalized

            possible_urls = {compare_target_url(item["target_url"]) for item in possible}
            unresolved = any(
                item["reason"]
                in {
                    "awaiting_hub_version",
                    "version_unproven",
                    "source_recheck_required",
                    "checksum_mismatch",
                    "language_conflict",
                }
                or (
                    item["reason"] == "rule_evidence_unavailable"
                    and item["target_version_id"] not in candidates
                )
                or (item["reason"] == "unavailable" and item["target_version_id"] is not None)
                or (item["reason"] == "retrieval_failed" and len(possible_urls) > 1)
                for item in possible
            )
            paused = not capture_finished and any(
                item["status"] in {"missing", "unavailable"} for item in possible
            )
            # Wait before making a new pair while another card's exact evidence is in flight.
            if not (unresolved or paused) and len(candidates) == 1:
                normalize = normalize_url or (lambda url: url)
                proven_urls = {normalize(item["target_url"]) for item in confirmed_bodies}
                scheduled = {normalize(url) for url in source.get("scheduled_attachments") or ()}
                competing_card = any(
                    item.get("soa_file_type") == "pdf"
                    and item.get("publisher_primary")
                    and item["role"] == "unclassified"
                    and (target := normalize(item["target_url"])) not in proven_urls
                    and (
                        item["reason"] == "awaiting_hub_version"
                        and fetches.get(target, {}).get("sha256")
                        or not capture_finished
                        and target in scheduled
                        and item["reason"]
                        in {
                            "not_in_hub",
                            "version_unproven",
                            "source_recheck_required",
                            "retrieval_failed",
                        }
                    )
                    for item in evidence
                )
                if competing_card:
                    cursor.execute(
                        "SELECT 1 FROM report_attachment_evidence "
                        "WHERE page_version_id = %s AND target_version_id = %s "
                        "AND payload->>'role' = 'primary' AND payload->>'status' = 'confirmed' LIMIT 1",
                        (page["version_id"], next(iter(candidates))),
                    )
                    unresolved = cursor.fetchone() is None
            missing_historical = not live and any(item["status"] == "missing" for item in possible)
            awaiting_primary = len(candidates) == 1 and (unresolved or paused or missing_historical)
            # A paused discovery may expose a genuinely new page with one missing body.
            # A pending retry or competing attachment cannot reserve that page's key.
            standalone_statuses = {"missing", "unavailable"} if capture_finished else {"missing"}
            standalone_evidence = possible or (
                item for item in evidence if "soa_file_type" not in item
            )
            standalone = (
                live
                and not candidates
                and not unresolved
                and (capture_finished or len(possible_urls) <= 1)
                and any(
                    item["status"] in standalone_statuses
                    or (capture_finished and item["reason"] == "retrieval_failed")
                    for item in standalone_evidence
                )
            )
            pair = len(candidates) == 1 and not awaiting_primary
            earlier_introduction, earlier_unverified = (
                _earlier_unpaired_introduction(
                    cursor,
                    root,
                    page,
                    raw,
                    title,
                    language,
                    possible,
                    normalize_url,
                    rules,
                    rule_errors,
                    compare_target_url=compare_target_url,
                    soa_cover_proven=soa_cover_proven,
                )
                if standalone or pair
                else (None, False)
            )
            if reviewed_links is not None:
                # Hold the archive head stable through the reviewed evidence write.
                cursor.execute("LOCK TABLE content_versions IN SHARE MODE")
                _require_current_report_links(cursor, reviewed_links)
            members, aliases = [], []
            confirmed = None
            if pair and not earlier_unverified:
                body_id = next(iter(candidates))
                material_id = _primary_material_id(cursor, page, body_id, earlier_introduction)
                if material_id is not None:
                    confirmed = body_id
                    if writing:
                        members, aliases = _assign_primary(
                            cursor, page["version_id"], body_id, material_id
                        )
            if standalone and not earlier_unverified:
                page_id = page["version_id"]
                material_id = earlier_introduction or page_id
                if _member(cursor, page_id) is None and _put_member(
                    cursor, page_id, material_id, "introduction"
                ):
                    members.append(_public_member(cursor, page_id))
                    aliases = _put_aliases(cursor, material_id, page_id)
            for link in evidence:
                if (
                    confirmed is not None
                    and link["role"] == "translation"
                    and link["status"] == "confirmed"
                    and link["target_version_id"] == confirmed
                ):
                    link.update(status="pending", reason="translation_matches_primary")
                if (
                    missing_historical
                    and awaiting_primary
                    and link in possible
                    and link["status"] == "missing"
                ):
                    link["status"] = "pending"
                if link["role"] == "primary" and link["target_version_id"] != confirmed:
                    link.update(
                        role="unclassified",
                        status="pending",
                        reason=(
                            "rule_evidence_unavailable"
                            if earlier_unverified
                            else (
                                "awaiting_candidate_evidence"
                                if awaiting_primary
                                else "conflicting_primary_version"
                            )
                        ),
                    )
            if not writing:
                linked_suggestions = _linked_pdf_suggestions(
                    title, language, anchors, evidence, linked_pdfs, normalize_url
                )
                return {
                    "changed": False,
                    "links": evidence,
                    "page_status": check,
                    **arch_preview,
                    **(
                        {"linked_pdf_suggestions": linked_suggestions} if linked_suggestions else {}
                    ),
                    **({"rule_errors": rule_errors} if rule_errors else {}),
                }
            if reviewed_links is not None:
                confirmed_links = [link for link in evidence if link["status"] == "confirmed"]
                if confirmed_links != reviewed_links:
                    raise ValueError("report relationships changed since review; preview again")
            suggestions = find_suggestions() if confirmed is None else []
            added = []
            for link in evidence:
                if (
                    link["position"] in unavailable_positions
                    or link["reason"] == "rule_evidence_unavailable"
                    or (reviewed_links is not None and link["status"] != "confirmed")
                ):
                    continue
                if reviewed_links is not None and link["role"] == "translation":
                    link = {**link, "translation_pair_reviewed": True}
                key = hashlib.sha256(
                    json.dumps(link, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()
                cursor.execute(
                    "INSERT INTO report_attachment_evidence "
                    "(evidence_key, page_version_id, target_version_id, anchor_position, payload) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING evidence_key",
                    (
                        key,
                        page["version_id"],
                        link["target_version_id"],
                        link["position"],
                        Json(link),
                    ),
                )
                if cursor.fetchone():
                    added.append({**link, "evidence_key": key})
            if added or members or aliases:
                cursor.execute(
                    "SELECT COALESCE(MAX(revision), 0) + 1 AS next FROM report_material_events"
                )
                revision = cursor.fetchone()["next"]
                cursor.execute(
                    "INSERT INTO report_material_events (revision, payload) VALUES (%s, %s)",
                    (revision, Json({"members": members, "aliases": aliases, "links": added})),
                )
        connection.commit()
        return {
            "changed": bool(added or members or aliases),
            "pdf_suggestions": suggestions,
            "links": evidence,
            "page_status": check,
            **({"rule_errors": rule_errors} if rule_errors else {}),
        }
    finally:
        connection.close()


def read_report_artifact(root, version_id, raw_sha256, *, database_url=None, schema=hub.HUB_SCHEMA):
    """Read one known Hub original, its exact Markdown, and its preserved evidence."""
    from .publication_date_hub import original_date_record

    connection = hub._connect(database_url)
    try:
        with connection.cursor(cursor_factory=DictCursor) as cursor:
            hub._require_current_schema(cursor, hub._validate_schema(schema))
            cursor.execute(
                "SELECT url_value_json AS url FROM content_versions "
                "WHERE content_version_id = %s AND raw_sha256 = %s",
                (version_id, raw_sha256),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            url = json.loads(row["url"])
            record = _version(cursor, {"url": url, "sha256": raw_sha256})
            raw, status = _read_raw(root, record)
            cursor.execute(
                "SELECT payload FROM report_attachment_evidence "
                "WHERE page_version_id = %s OR target_version_id = %s "
                "ORDER BY anchor_position, evidence_key",
                (version_id, version_id),
            )
            links = [row["payload"] for row in cursor.fetchall()]
            dates = original_date_record(cursor, version_id)
    finally:
        connection.close()
    exact = hub.content_hub_read_version(url, raw_sha256, database_url, schema=schema)
    original_format = inspect_original(raw, (record or {}).get("declared_content_type") or "", url)
    return {
        **exact,
        "blob_available": raw is not None,
        "raw_bytes": raw,
        "original_status": status,
        "actual_type": original_format["observed_type"],
        "original_format": original_format,
        "links": links,
        **({"date_evidence": dates} if dates else {}),
    }


def catalog_material_members(version_ids, database_url, *, schema=hub.HUB_SCHEMA):
    if not version_ids:
        return {}
    # New SOA cards remain evidence, but only a proven PDF can block standalone intake.
    grouping_evidence = (
        "NOT (evidence.payload ? 'soa_file_type') OR "
        "(evidence.target_version_id IS NOT NULL AND evidence.payload->>'actual_type' = 'pdf' "
        "AND ((evidence.payload->>'role' = 'primary' AND evidence.payload->>'status' = 'confirmed') "
        "OR evidence.payload->>'reason' IN "
        "('conflicting_primary_version', 'awaiting_candidate_evidence')))"
    )
    with closing(hub._connect(database_url)) as connection, connection.cursor() as cursor:
        hub._require_current_schema(cursor, hub._validate_schema(schema))
        cursor.execute(
            "SELECT current_version.content_version_id, member.material_id, member.role, "
            "sibling.version_id, sibling.role, "
            "EXISTS (SELECT 1 FROM content_versions previous "
            "WHERE previous.url_identity_sha256 = current_version.url_identity_sha256 "
            "AND previous.content_version_id < current_version.content_version_id "
            "AND previous.raw_sha256 <> current_version.raw_sha256), "
            "EXISTS (SELECT 1 FROM report_attachment_evidence evidence "
            "WHERE (evidence.target_version_id = current_version.content_version_id OR "
            "(evidence.target_version_id IS NULL AND "
            "evidence.payload->'target_url' = current_version.url_value_json::jsonb)) "
            f"AND ({grouping_evidence}) "
            "AND (evidence.payload->>'reason' IN ('conflicting_primary_version', "
            "'awaiting_candidate_evidence', 'awaiting_hub_version', 'version_unproven', "
            "'source_recheck_required', 'checksum_mismatch', 'language_conflict') "
            "OR (evidence.payload->>'publisher_primary' = 'true' "
            "AND evidence.payload->>'reason' = 'role_unproven')) "
            "AND NOT EXISTS (SELECT 1 FROM report_attachment_evidence confirmed "
            "WHERE confirmed.page_version_id = evidence.page_version_id "
            "AND confirmed.anchor_position = evidence.anchor_position "
            "AND confirmed.target_version_id = current_version.content_version_id "
            "AND confirmed.payload->>'status' = 'confirmed')), "
            "EXISTS (SELECT 1 FROM report_attachment_evidence evidence "
            f"WHERE evidence.page_version_id = current_version.content_version_id AND ({grouping_evidence})) "
            "FROM content_versions current_version "
            "LEFT JOIN report_material_members member "
            "ON current_version.content_version_id = member.version_id "
            "LEFT JOIN report_material_members sibling ON sibling.material_id = member.material_id "
            "WHERE current_version.content_version_id = ANY(%s) "
            "ORDER BY current_version.content_version_id, sibling.version_id",
            (list(version_ids),),
        )
        members = {}
        for (
            version,
            material,
            role,
            sibling,
            sibling_role,
            revision,
            pending,
            outbound,
        ) in cursor.fetchall():
            row = members.setdefault(
                str(version),
                {
                    "material_id": str(material) if material is not None else None,
                    "role": role,
                    "members": [],
                    "same_url_revision": revision,
                    "relationship_pending": pending,
                    "has_attachment_evidence": outbound,
                },
            )
            if sibling is not None:
                row["members"].append(str(sibling))
            if sibling_role == "body":
                row.setdefault("body_versions", []).append(str(sibling))
        return members


def material_projection_page(after, *, database_url=None, schema=hub.HUB_SCHEMA, limit=100):
    connection = hub._connect(database_url)
    try:
        with connection.cursor() as cursor:
            hub._require_current_schema(cursor, hub._validate_schema(schema))
            cursor.execute(
                "SELECT revision, payload FROM report_material_events WHERE revision > %s "
                "ORDER BY revision LIMIT %s",
                (after, limit),
            )
            return [{"revision": rev, **payload} for rev, payload in cursor.fetchall()]
    finally:
        connection.close()


def material_relationship_inventory(
    *, database_url=None, schema=hub.HUB_SCHEMA, after=0, through=None, limit=100, versions=None
):
    """Compare exact current versions with confirmed archived edges in version order."""
    if not 1 <= limit <= 1000 or after < 0 or (through is not None and through < after):
        raise ValueError("invalid report relationship inventory cursor or limit")
    with closing(hub._connect(database_url)) as connection:
        connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with connection.cursor(cursor_factory=DictCursor) as cursor:
            hub._require_current_schema(cursor, hub._validate_schema(schema))
            if through is None:
                cursor.execute("SELECT COALESCE(MAX(content_version_id), 0) FROM content_versions")
                through = cursor.fetchone()[0]
            cursor.execute(
                """
                WITH touched_urls AS (
                    SELECT url_identity_sha256 FROM content_versions
                    WHERE content_version_id = ANY(%s)
                ), known_sources AS (
                    SELECT DISTINCT page.url_identity_sha256
                    FROM report_attachment_evidence e
                    JOIN content_versions page ON page.content_version_id = e.page_version_id
                    LEFT JOIN content_versions target ON target.content_version_id = e.target_version_id
                    WHERE page.content_version_id <= %s AND e.payload->>'status' = 'confirmed'
                      AND (NOT %s OR page.url_identity_sha256 IN (SELECT * FROM touched_urls)
                           OR target.url_identity_sha256 IN (SELECT * FROM touched_urls))
                )
                SELECT source.version_id, source.url, source.sha256
                FROM known_sources known
                JOIN LATERAL (
                    SELECT content_version_id AS version_id, url_value_json::jsonb #>> '{}' AS url,
                           raw_sha256 AS sha256
                    FROM content_versions WHERE url_identity_sha256 = known.url_identity_sha256
                      AND content_version_id <= %s
                    ORDER BY content_version_id DESC LIMIT 1
                ) source ON TRUE
                WHERE source.version_id > %s ORDER BY source.version_id LIMIT %s
                """,
                (list(versions or ()), through, versions is not None, through, after, limit + 1),
            )
            sources = {
                row["version_id"]: {
                    "version_id": row["version_id"],
                    "url": row["url"],
                    "sha256": row["sha256"].strip(),
                    "current": [],
                    "historical": [],
                }
                for row in cursor.fetchmany(limit)
            }
            has_more = cursor.fetchone() is not None
            if sources:
                cursor.execute(
                    """
                    SELECT current_page.content_version_id AS current_id, e.page_version_id,
                           e.evidence_key, e.payload, newest.version_id AS current_target_id
                    FROM content_versions current_page
                    JOIN content_versions page ON page.url_identity_sha256 = current_page.url_identity_sha256
                        AND page.content_version_id <= current_page.content_version_id
                    JOIN report_attachment_evidence e ON e.page_version_id = page.content_version_id
                    LEFT JOIN content_versions target ON target.content_version_id = e.target_version_id
                    LEFT JOIN LATERAL (
                        SELECT content_version_id AS version_id FROM content_versions
                        WHERE url_identity_sha256 = target.url_identity_sha256 AND content_version_id <= %s
                        ORDER BY content_version_id DESC LIMIT 1
                    ) newest ON TRUE
                    WHERE current_page.content_version_id = ANY(%s)
                      AND (page.content_version_id = current_page.content_version_id
                           OR e.payload->>'status' = 'confirmed')
                    ORDER BY current_id, e.page_version_id, e.target_version_id, e.evidence_key
                    """,
                    (through, list(sources)),
                )
                for row in cursor.fetchall():
                    current = row["page_version_id"] == row["current_id"]
                    sources[row["current_id"]]["current" if current else "historical"].append(
                        {
                            **row["payload"],
                            "evidence_key": row["evidence_key"].strip(),
                            "current_target_version_id": row["current_target_id"],
                        }
                    )
    for source in sources.values():
        confirmed = {
            (edge["target_version_id"], edge["role"]): edge
            for edge in source["current"]
            if edge["status"] == "confirmed"
        }
        history = {(edge["target_version_id"], edge["role"]): edge for edge in source["historical"]}
        source["changes"] = [
            {"reason": "missing_current", "evidence": edge}
            for key, edge in history.items()
            if key not in confirmed
        ] + [
            {
                "reason": (
                    "target_replaced"
                    if edge["current_target_version_id"] != edge["target_version_id"]
                    else "confirmed_current"
                ),
                "evidence": edge,
            }
            for key, edge in confirmed.items()
            if key not in history or edge["current_target_version_id"] != edge["target_version_id"]
        ]
    return {
        "schema_version": 1,
        "sources": list(sources.values()),
        "next_after_version": next(reversed(sources), after),
        "through_version": through,
        "has_more": has_more,
    }


def _historical_fetches(evidence):
    if evidence is None:
        return {}
    if not isinstance(evidence, dict) or evidence.get("schema_version") != 1:
        raise ValueError("report evidence schema_version must be 1")
    result = {}
    pages = evidence.get("pages")
    if not isinstance(pages, list):
        raise ValueError("report evidence pages must be an array")
    for page in pages:
        source = (page["url"], page["sha256"])
        if not _url(source[0]) or not hub._HASH_RE.fullmatch(source[1]) or source in result:
            raise ValueError("invalid or duplicate report evidence source")
        fetches = {}
        for target in page["targets"]:
            requested = target["target_url"]
            if not (
                _url(requested)
                and _url(target["resolved_url"])
                and hub._HASH_RE.fullmatch(target["sha256"])
                and isinstance(target["provenance"], str)
                and target["provenance"].strip()
                and requested not in fetches
            ):
                raise ValueError("invalid or duplicate report target evidence")
            fetches[requested] = {
                "status": "fetched",
                "url": target["resolved_url"],
                "sha256": target["sha256"],
                "provenance": target["provenance"],
            }
        result[source] = fetches
    return result


def _unmatched_proof(source, version_id, requested, capture, reason):
    return {
        "status": "pending",
        "reason": reason,
        "page_version_id": version_id,
        "page_url": source[0],
        "page_sha256": source[1],
        "target_url": requested,
        "resolved_url": capture["url"],
        "target_sha256": capture["sha256"],
        "provenance": capture["provenance"],
    }


def backfill_materials(
    root,
    *,
    database_url=None,
    schema=hub.HUB_SCHEMA,
    after=0,
    limit=100,
    evidence=None,
    apply=False,
    report_rules=None,
    version_ids=(),
    expected_preview=None,
):
    """Read a stable bounded archive page; preview is the default."""
    rules = dict(_report_rule_modes(report_rules))
    if "observe" in rules.values():
        apply = False
    if not apply:
        rules.setdefault(SOA_LINKED_TITLE_RULE, "enabled")
        rules.setdefault(SOA_ARCH_ENTRY_RULE, "enabled")
    if after < 0 or not 1 <= limit <= 1000:
        raise ValueError("after-version must be nonnegative and limit must be 1–1000")
    if version_ids and (
        after
        or len(version_ids) > 100
        or any(type(version) is not int or version < 1 for version in version_ids)
    ):
        raise ValueError("select up to 100 positive version IDs without an after-version cursor")
    if expected_preview is not None and not (apply and version_ids):
        raise ValueError("expected preview requires apply and selected version IDs")
    reviewed = None
    if version_ids and apply:
        if expected_preview is None or evidence is None:
            raise ValueError(
                "applying selected relationships requires an evidence file and reviewed preview"
            )
        preview = backfill_materials(
            root,
            database_url=database_url,
            schema=schema,
            evidence=evidence,
            report_rules=report_rules,
            version_ids=version_ids,
        )
        if preview != expected_preview:
            raise ValueError("report relationship preview changed; review again before applying")
        reviewed = {}
        for link in preview["matched"]:
            reviewed.setdefault(link["page_version_id"], []).append(link)
    proof = _historical_fetches(evidence)
    proof_versions = {}
    connection = hub._connect(database_url)
    try:
        with connection.cursor() as cursor:
            hub._require_current_schema(cursor, hub._validate_schema(schema))
            if reviewed:
                _require_current_report_links(
                    cursor, [link for group in reviewed.values() for link in group]
                )
            if version_ids:
                cursor.execute(
                    "SELECT content_version_id, url_value_json, raw_sha256 FROM content_versions "
                    "WHERE content_version_id = ANY(%s) ORDER BY content_version_id",
                    (list(version_ids),),
                )
                limit = len(version_ids)
            else:
                cursor.execute(
                    "SELECT content_version_id, url_value_json, raw_sha256 FROM content_versions "
                    "WHERE content_version_id > %s ORDER BY content_version_id LIMIT %s",
                    (after, limit + 1),
                )
            versions = cursor.fetchall()
            if proof:
                cursor.execute(
                    "SELECT url_value_json, raw_sha256, MIN(content_version_id) "
                    "FROM content_versions WHERE url_identity_sha256 = ANY(%s) "
                    "GROUP BY url_value_json, raw_sha256",
                    ([hashlib.sha256(url.encode()).hexdigest() for url, _ in proof],),
                )
                for encoded_url, sha, version in cursor.fetchall():
                    url = json.loads(encoded_url)
                    proof_versions.setdefault(url, {})[sha] = version
    finally:
        connection.close()
    output = {
        "schema_version": 1,
        "mode": "apply" if apply else "preview",
        "has_more": len(versions) > limit,
        "next_after_version": after,
        "pages_changed": 0,
        "matched": [],
        "missing": [],
        "pending": [],
        "unavailable_pages": [],
        **(
            {
                "selected_versions": sorted(set(version_ids)),
                "unmatched_versions": sorted(set(version_ids) - {row[0] for row in versions}),
            }
            if version_ids
            else {}
        ),
    }
    for version_id, encoded_url, sha in versions[:limit]:
        output["next_after_version"] = version_id
        url = json.loads(encoded_url)
        if not isinstance(url, str) or not sha:
            continue
        source = (url, sha)
        source_proof = proof.get(source, {})
        approved = reviewed.get(version_id) if reviewed is not None else None
        result = observe_report_page(
            root,
            {"url": url, "sha256": sha},
            source_proof,
            database_url=database_url,
            schema=schema,
            apply=apply and (reviewed is None or approved is not None),
            report_rules=rules,
            reviewed_links=approved,
        )
        if result.get("linked_pdf_suggestions"):
            output.setdefault("linked_pdf_suggestions", []).extend(result["linked_pdf_suggestions"])
        if result.get("arch_entries"):
            output.setdefault("arch_entries", []).extend(result["arch_entries"])
        if result.get("rule_errors"):
            output.setdefault("rule_errors", []).extend(result["rule_errors"])
        output["pages_changed"] += int(result["changed"])
        page_status = result["page_status"]
        if page_status in {"unavailable", "checksum_mismatch"}:
            output["unavailable_pages"].append(
                {
                    "version_id": version_id,
                    "url": url,
                    "sha256": sha,
                    "status": page_status,
                }
            )
        for link in result["links"]:
            status = {"confirmed": "matched", "missing": "missing"}.get(link["status"], "pending")
            output[status].append(link)
        observed_targets = {_report_attachment_url(link["target_url"]) for link in result["links"]}
        for requested in sorted(
            requested
            for requested in source_proof
            if _report_attachment_url(requested) not in observed_targets
        ):
            reason = (
                "source_anchor_unmatched" if page_status == "verified" else f"source_{page_status}"
            )
            output["pending"].append(
                _unmatched_proof(source, version_id, requested, source_proof[requested], reason)
            )
    for source, proposed in proof.items():
        known = proof_versions.get(source[0])
        if known and source[1] in known:
            continue
        if known:
            # A stale hash belongs with its URL's first archived version in the pagination order.
            if not after < min(known.values()) <= output["next_after_version"]:
                continue
            reason = "source_version_unmatched"
        else:
            if output["has_more"]:
                continue
            reason = "source_url_unmatched"
        output["pending"].extend(
            _unmatched_proof(source, None, requested, capture, reason)
            for requested, capture in proposed.items()
        )
    if "linked_pdf_suggestions" in output:
        output["linked_pdf_suggestions"].sort(key=_linked_suggestion_order)
    return output
