"""Reproducible date evidence from an original HTML page or PDF cover."""

import json
import re
from datetime import date, datetime
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

from pypdf.errors import PyPdfError

from .report_materials import (
    _attachment_language,
    _attachment_reference,
    _australian_dialogue_cover,
    _australian_report_pdf,
    _body_anchors,
    _inside_navigation,
    _kind,
    _language_code,
    _pdf_declaration,
    _pdf_title_proof,
    _read_report_pdf,
    _report_document,
    _report_headline,
    _report_html_page_allowed,
    _report_page_identity,
    _report_regions,
    _text,
    _title,
    _url,
    report_link_base,
)

NEW_PUBLICATION_MAX_AGE_DAYS = 30

_LABEL = re.compile(
    r"(?P<label>(?:(?:the |this )?report |(?:this )?article )?"
    r"(?:first published(?: online)?|originally published|published(?: online)?|publication date|last updated|updated|modified|revised|"
    r"date de publication|revision date|document version date|version date|发布日期|出版日期|修订日期))"
    r"(?:\s+on)?(?:(?:\s*[:：]\s*|\s+)(?P<date>.*))?",
    re.I,
)
_PROPERTIES = {
    "datePublished": "publication",
    "dateModified": "revision",
    "article:published_time": "publication",
    "article:modified_time": "revision",
}
_DATE_ELEMENT_ATTRIBUTES = {"time": "datetime", "data": "value"}
_CITATION_DATES = {"citation_publication_date", "citation_date"}
_CITATION_URLS = {
    "citation_abstract_html_url",
    "citation_fulltext_html_url",
    "citation_pdf_url",
    "citation_public_url",
    "citation_url",
}
_ARTICLE_TYPES = ("Article", "NewsArticle", "Report", "ScholarlyArticle", "BlogPosting", "WebPage")
_BYLINE = re.compile(
    r"(?:byline|dateline|published|publication[-_]date|news-article--datetime)", re.I
)
_PUBLICATION_SLOT = re.compile(r"(?:published|publication[-_]date)", re.I)
_REFERENCE = re.compile(
    r"^(?:references|bibliography|works cited|sources|suggested citation)\b", re.I
)
_PREVIOUS_WORK = re.compile(
    r"^(?:(?:this|the current) (?:report|paper|document|edition|version)\s+)?"
    r"(?:supersedes|replaces)\b",
    re.I,
)
_ACTIVITY_TYPE = r"(?:conference|convention|activity|event|meeting|webinar|seminar|workshop|symposium|forum|presentation)"
_ACTIVITY_DATES = re.compile(
    rf"^(?:{_ACTIVITY_TYPE}\s*[:：]|(?:(?:annual\s+)?{_ACTIVITY_TYPE}\s+(?:dates?|time|period)|"
    rf"dates?\s+of\s+(?:the\s+)?{_ACTIVITY_TYPE}|(?:会议|大会|活动)(?:日期|时间))(?=\s*[:：]|\s*$))",
    re.I,
)
_ACTIVITY_PROPERTY_CONFLICT = "activity_label_conflicts_with_date_property"
_MACHINE_SUBJECT_UNCONFIRMED = "machine_date_subject_unconfirmed"
_UNCONFIRMED_DATE_CLAIMS = {_ACTIVITY_PROPERTY_CONFLICT, _MACHINE_SUBJECT_UNCONFIRMED}
_ACTIVITY_PRESENTATION = re.compile(
    rf"^(?:(?:this\s+)?(?:paper|report|study|work)\s+(?:(?:was|is|will\s+be)\s+)?)?"
    rf"(?:(?:forthcoming|upcoming)\s+presentation|"
    rf"(?:previously\s+|(?:scheduled\s+)?to\s+be\s+)?(?:presented|delivered|given))"
    rf"\s+(?:at|during|to)\b.*\b{_ACTIVITY_TYPE}\b",
    re.I,
)
_REPORT_DOWNLOAD = re.compile(
    r"\b(?:(?:download|read|view|access|open)\s+(?:the\s+)?(?:full\s+)?"
    r"(?:report|study|paper|publication|pdf)|full\s+(?:report|study|paper))\b|(?:下载|阅读)(?:完整)?报告",
    re.I,
)
_ISSUE_MASTHEAD = re.compile(
    r"(?:vol(?:ume)?\.?\s+\d+\s*[,·|–—-]\s*)?(?:issue|no\.)\s*\d+\s*[,·|:–—-]\s*(.+)",
    re.I,
)
_MONTHS = (
    "january february march april may june july august september october november december".split()
)
_ITALIAN_MONTHS = "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split()
_PRECISION = {4: "year", 7: "month", 10: "day"}


def normalize_date(value):
    text = _text(value).rstrip(".")
    if re.fullmatch(r"\d{4}/\d{2}(?:/\d{2})?", text):
        text = text.replace("/", "-")
    if re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", text):
        try:
            date.fromisoformat(text + {4: "-01-01", 7: "-01", 10: ""}[len(text)])
        except ValueError:
            return None
        return text
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt ].+", text):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            return None
    match = re.fullmatch(r"(\d{4})年(?:\s*(\d{1,2})月(?:\s*(\d{1,2})日)?)?", text)
    if match:
        year, month, day = match.groups()
        return normalize_date(
            year + (f"-{int(month):02}" if month else "") + (f"-{int(day):02}" if day else "")
        )
    match = re.fullmatch(r"([A-Za-z]+)\.?\s+(?:(\d{1,2}),?\s+)?(\d{4})", text)
    if match:
        month, day, year = match.groups()
        for index, name in enumerate(_MONTHS, 1):
            if month.lower() in {name, name[:3], "sept" if index == 9 else name}:
                return normalize_date(f"{year}-{index:02}" + (f"-{int(day):02}" if day else ""))
    match = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]+)\.?\s+(\d{4})", text)
    if match:
        day, month, year = match.groups()
        if month.casefold() in _ITALIAN_MONTHS:
            return normalize_date(
                f"{year}-{_ITALIAN_MONTHS.index(month.casefold()) + 1:02}-{int(day):02}"
            )
        return normalize_date(f"{month} {day}, {year}")
    return None


def reviewed_catalog_publication_date(row: Mapping[str, Any], reviewed: Any = None) -> str | None:
    """Read a reviewed publication date that agrees with the catalog record."""
    value = row.get("published_time")
    enrichment = (row.get("bilingual_metadata") or {}).get("hub_enrichment")
    facts = enrichment.get("date_facts") if isinstance(enrichment, dict) else None
    fact = facts.get("publication_date") if isinstance(facts, dict) else None
    if (
        isinstance(reviewed, dict)
        and "catalog_date" in reviewed
        and reviewed["catalog_date"] == value
        and re.fullmatch(r"https?://[^\s]+", str(reviewed.get("source_url") or ""))
    ):
        fact, value = reviewed, reviewed.get("value")
    if not isinstance(value, str) or len(value) not in _PRECISION:
        return None
    if not (
        isinstance(fact, dict)
        and fact.get("semantic") == "publication"
        and fact.get("precision") == _PRECISION[len(value)]
        and fact.get("value") == value
        and isinstance(fact.get("evidence"), str)
        and fact["evidence"].strip()
    ):
        return None
    return value if normalize_date(value) == value else None


def _fact(semantic, value, excerpt, location, scope="original"):
    value = normalize_date(value)
    if value:
        return {
            "semantic": semantic,
            "scope": scope,
            "value": value,
            "precision": _PRECISION[len(value)],
            "excerpt": excerpt,
            "location": location,
        }
    return None


def _label_semantic(label):
    if "version" in label:
        return "document_version"
    if re.search(r"updated|modified|revis|修订", label):
        return "revision"
    return "publication"


def _labelled(text, location, *, html=False, adjacent_date=None):
    match = _LABEL.fullmatch(text)
    if not match:
        return None
    label = match["label"].lower()
    return _visible_date_fact(
        _label_semantic(label),
        adjacent_date if adjacent_date is not None else match["date"],
        text,
        location,
        "report" if html and "report " in label else "original",
    )


def markdown_publication_quote_offset(markdown, quote, value, title, *, html=False):
    """Locate an exact quote that dates the Markdown's own opening title/byline."""
    expected = _title(title or "")
    title_seen = False
    for line in re.finditer(r"[^\r\n]+", markdown):
        raw = line.group()
        stripped = raw.strip()
        text = re.sub(r"^#{1,6}\s+", "", stripped).strip("*_ ")
        if not text:
            continue
        if not title_seen and expected and _title(text) == expected:
            title_seen = True
            parts = re.split(r"\s+[-–—]\s+", text)
            if len(parts) < 2 or not normalize_date(parts[-1]):
                continue
            date_text = parts[-1]
        else:
            if stripped.startswith(("#", ">", "`", "~")) or _REFERENCE.search(text):
                break
            if title_seen and re.fullmatch(r"(?:authors?|by|publishers?)\s*[:：]\s*.+", text, re.I):
                continue
            label = _LABEL.fullmatch(text)
            if label:
                fact = _labelled(text, "", html=html)
                if not fact or (fact["semantic"], fact["scope"]) != ("publication", "original"):
                    break
                date_text = label["date"]
            elif title_seen:
                date_text = text
            else:
                break
        if normalize_date(date_text) != value:
            break
        start = line.start() + raw.rindex(date_text)
        end = start + len(date_text)
        offset = markdown.find(quote, max(0, end - len(quote)), start + len(quote))
        return offset if 0 <= offset <= start and end <= offset + len(quote) else None
    return None


def markdown_quote_dates_report(quote, value):
    fact = _labelled(quote.strip().strip("*_ "), "", html=True)
    return bool(fact and fact["scope"] == "report" and fact["value"] == value)


def _numeric_date(text, month_first):
    text = _text(text).rstrip(".")
    if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", text):
        return normalize_date(text.replace(".", "-")), False
    match = re.fullmatch(r"(\d{1,2})([./-])(\d{1,2})\2(\d{4})", text)
    if not match:
        return None, False
    first, separator, second, year = match.groups()
    pairs = [(first, second)]
    if not (month_first and separator == "-"):
        pairs.append((second, first))
    candidates = {
        value
        for month, day in pairs
        if (value := normalize_date(f"{year}-{int(month):02}-{int(day):02}"))
    }
    return (next(iter(candidates)), False) if len(candidates) == 1 else (None, bool(candidates))


def _visible_date_fact(semantic, value, excerpt, location, scope="original", *, month_first=False):
    normalized, ambiguous = _numeric_date(value, month_first)
    if not ambiguous:
        return _fact(semantic, normalized or value, excerpt, location, scope)
    return {
        "semantic": semantic,
        "scope": scope,
        "value": None,
        "precision": "day",
        "excerpt": excerpt,
        "location": location,
        "review_reason": "visible_date_ambiguous",
    }


def _date_element_facts(
    property_semantic,
    displayed_text,
    raw_value,
    path,
    *,
    machine_attribute,
    label=None,
    month_first=False,
    declared_subject=False,
):
    displayed_date, location, scope = displayed_text, path, "original"
    visible_semantic = property_semantic or "publication"
    if label:
        match, displayed_text, location = label
        name = match["label"].lower()
        displayed_date, visible_semantic = match["date"], _label_semantic(name)
        if "report " in name:
            scope = "report"
    machine_semantic = property_semantic or visible_semantic
    machine_scope = "original" if property_semantic else scope
    displayed = _visible_date_fact(
        visible_semantic, displayed_date, displayed_text, location, scope, month_first=month_first
    )
    attribute = f"{path}/@{machine_attribute}"
    label_matches_machine = label and (visible_semantic, scope) == (machine_semantic, machine_scope)
    machine_date = (
        _numeric_date(raw_value, True)[0]
        if month_first and raw_value and "-" in raw_value
        else None
    )
    machine = _fact(
        machine_semantic,
        machine_date or raw_value,
        displayed_text if label_matches_machine else raw_value,
        location if label_matches_machine else attribute,
        machine_scope,
    )
    if machine:
        if label_matches_machine:
            machine.update(value_location=attribute, value_excerpt=raw_value)
        if scope == "report" and (
            (property_semantic and not declared_subject)
            or (not property_semantic and not displayed)
        ):
            machine["review_reason"] = _MACHINE_SUBJECT_UNCONFIRMED
    if (
        displayed
        and machine
        and (
            scope != machine_scope
            or visible_semantic != machine_semantic
            or displayed["value"] != machine["value"]
        )
    ):
        return [displayed, machine]
    return [machine or displayed]


def _structured_items(value, path="$"):
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _structured_items(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        yield value, path
        if isinstance(value.get("@graph"), list):
            yield from _structured_items(value["@graph"], f"{path}.@graph")


def _page_ref(value, base=None):
    normalized = _url(value, base=base) if isinstance(value, str) and value.strip() else ""
    return _report_page_identity(normalized).rstrip("/") if normalized else ""


def _structured_refs(value, base):
    values = value if isinstance(value, list) else [value]
    refs = set()
    for node in values:
        names = (node.get("@id"), node.get("url")) if isinstance(node, dict) else (node,)
        for name in names:
            if not name:
                continue
            if not isinstance(name, str):
                refs.add(("", ""))
                continue
            try:
                resolved = urljoin(base, name.strip())
                refs.add((_url(resolved), urlsplit(resolved).fragment))
            except ValueError:
                refs.add(("", ""))
    return refs


def _structured_scope(
    kinds,
    subjects,
    pages,
    page,
    page_fragments,
    attachments,
    *,
    page_ref,
    normalize_html_url=None,
    separate=False,
):
    if any(
        page_ref(url) != page or (fragment and fragment not in page_fragments)
        for url, fragment in pages
    ):
        return None
    if any(not url for url, _ in subjects):
        return None
    foreign = {url for url, _ in subjects if page_ref(url) != page}
    if "Report" not in kinds:
        return {} if not foreign else None
    if foreign:
        identities = foreign
        if normalize_html_url is not None:
            identities = {normalize_html_url(url) for url in foreign}
            attachments = {normalize_html_url(url) for url in attachments}
        if (
            len(identities) != 1
            or any(not fragment and page_ref(url) == page for url, fragment in subjects)
            or (not pages and not identities <= attachments)
        ):
            return None
        return {"scope": "report", "described_url": min(foreign)}
    has_fragment = any(fragment for _, fragment in subjects)
    if separate and subjects and not pages and not has_fragment:
        return {"scope": "report", "subject_unconfirmed": True}
    if separate or pages or not subjects or has_fragment:
        return {"scope": "report"}
    return {}


def _report_subject(identifiers, page, fallback, *, page_ref):
    # A shared, unfragmented landing URL cannot distinguish separately described reports.
    identifiers = {
        (url, fragment) for url, fragment in identifiers if fragment or page_ref(url) != page
    }
    if len(identifiers) == 1:
        url, fragment = next(iter(identifiers))
        return f"{url}#{fragment}" if fragment else url
    return fallback


def _retain_self_report_claims(evidence, claims, *, possible_body):
    page = [
        fact
        for fact in evidence
        if fact["scope"] == "original" and fact.get("review_reason") not in _UNCONFIRMED_DATE_CLAIMS
    ]
    for subject, facts in claims.items():
        separate_evidence = page + [
            fact
            for other, asserted in claims.items()
            if other != subject
            for fact in asserted
            if fact.get("review_reason") not in _UNCONFIRMED_DATE_CLAIMS
        ]
        for fact in facts:
            semantic, value = fact["semantic"], fact["value"]
            disagreement = value is not None and any(
                semantic == seen["semantic"]
                and seen["value"] is not None
                and not (value.startswith(seen["value"]) or seen["value"].startswith(value))
                for seen in separate_evidence
            )
            page_confirmation = (
                value is not None
                and fact.get("review_reason") not in _UNCONFIRMED_DATE_CLAIMS
                and any(semantic == seen["semantic"] and value == seen["value"] for seen in page)
            )
            if disagreement or (possible_body and not page_confirmation):
                fact = {
                    **fact,
                    "scope": "report",
                    "report_subject": subject,
                    "subject_unconfirmed": True,
                }
            evidence.append(fact)


def _jsonld_types(item, headline, language):
    name = item.get("headline") or item.get("name")
    kinds = item.get("@type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    item_language = _language_code(item.get("inLanguage"))
    if (
        not isinstance(name, str)
        or _title(name) != _title(headline)
        or not kinds
        or any(kind not in _ARTICLE_TYPES for kind in kinds)
        or (language and item_language and language != item_language)
    ):
        return []
    return kinds


def _jsonld_entries(doc, tree, headline, language, base, page_url, *, page_ref):
    items = []
    identity_urls = {}
    page = page_ref(page_url)

    def record(item, path, nested=None):
        ids = _structured_refs(item.get("@id"), base)
        urls = _structured_refs(item.get("url"), base)
        if len(ids) == 1 and urls:
            identity_urls.setdefault(next(iter(ids)), set()).update(urls)
        items.append((item, path, ids, urls, nested))

    def merged_subjects(ids, urls):
        subjects = ids | urls
        if len(ids) == 1:
            subjects.update(identity_urls.get(next(iter(ids)), ()))
        return subjects

    for node in doc.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(node.text or "")
        except (ValueError, RecursionError):
            continue
        for item, path in _structured_items(data):
            record(item, f"{tree.getpath(node)}#{path}")
    for parent, path, ids, urls, _ in tuple(items):
        kinds = _jsonld_types(parent, headline, language)
        subjects = merged_subjects(ids, urls)
        page_fragments = {fragment for _, fragment in subjects}
        if (
            "WebPage" not in kinds
            or "Report" in kinds
            or not subjects
            or any(page_ref(url) != page for url, _ in subjects)
            or any(
                page_ref(url) != page or (fragment and fragment not in page_fragments)
                for url, fragment in _structured_refs(parent.get("mainEntityOfPage"), base)
            )
        ):
            continue
        entity = parent.get("mainEntity")
        children = (
            [(child, f"{path}.mainEntity[{index}]") for index, child in enumerate(entity)]
            if isinstance(entity, list)
            else [(entity, f"{path}.mainEntity")]
        )
        reports = [
            (child, location)
            for child, location in children
            if isinstance(child, dict)
            and "Report" in _jsonld_types(child, headline, language)
            and not (_structured_refs(child.get("@id"), base) & subjects)
        ]
        for child, location in reports:
            record(child, location, nested=len(reports) > 1)
    for item, path, ids, urls, nested in items:
        kinds = _jsonld_types(item, headline, language)
        if not kinds:
            continue
        pages = _structured_refs(item.get("mainEntityOfPage"), base)
        if nested is not None:
            pages.add((_url(page_url), ""))
        yield item, path, kinds, ids, merged_subjects(ids, urls), pages, nested


def _byline_nodes(region, heading):
    seen_heading = False
    headings = ("h1", "h2", "h3", "h4", "h5", "h6")
    for node in region.iterdescendants(
        *headings,
        "p",
        "div",
        "span",
        *_DATE_ELEMENT_ATTRIBUTES,
        "datetime",
        "meta",
        "header",
        "small",
    ):
        if node is heading:
            seen_heading = True
        elif node.tag in headings and seen_heading and not _inside_navigation(node):
            break
        elif node.tag not in headings:
            yield node


def _publisher_page_kind(url):
    source = urlsplit(url)
    if source.hostname in {"cia-ica.ca", "www.cia-ica.ca"} and re.fullmatch(
        r"/(?:fr/)?publications/[^/]+/?", source.path
    ):
        return "cia"
    if source.hostname in {"casact.org", "www.casact.org"} and re.fullmatch(
        r"/article/[^/]+/?", source.path
    ):
        return "cas"
    if source.hostname in {"cambridge.org", "www.cambridge.org"} and re.fullmatch(
        r"/core/journals/[^/]+/article/[^/]+/[0-9A-Fa-f]{32}/?", source.path
    ):
        return "cambridge"
    return None


def _publisher_date_node(heading, kind):
    if heading is None or kind is None:
        return None
    following = next((node for node in heading.itersiblings() if isinstance(node.tag, str)), None)
    if following is None or _inside_navigation(following):
        return None
    if (
        kind == "cia"
        and following.tag == "datetime"
        and any(
            "meta-details" in node.get("class", "").split() for node in heading.iterancestors("div")
        )
    ):
        return following
    if kind == "cas" and "node__meta" in following.get("class", "").split():
        dates = following.xpath("./time[@datetime]")
        if (
            len(dates) == 1
            and dates[0].get("itemprop") in (None, "datePublished")
            and _text(dates[0].text_content()) == _text(following.text_content())
        ):
            return dates[0]
    return None


def _publisher_date_facts(node, path):
    displayed = _text(node.text_content())
    if node.tag == "datetime":
        match = _LABEL.fullmatch(displayed)
        if not match or match["label"].casefold() not in {
            "publication date",
            "date de publication",
        }:
            return []
        value = match["date"]
        if value and (parts := re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", value)):
            day, month, year = parts.groups()
            value = f"{year}-{int(month):02}-{int(day):02}"
        return [_visible_date_fact("publication", value, displayed, path)]

    if parts := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", displayed):
        month, day, year = parts.groups()
        value = f"{year}-{int(month):02}-{int(day):02}"
    else:
        value = displayed
    visible = _fact("publication", value, displayed, path)
    raw_value = node.get("datetime")
    attribute = f"{path}/@datetime"
    machine = _fact("publication", raw_value, raw_value, attribute)
    if visible and machine and visible["value"] == machine["value"]:
        return [{**visible, "value_excerpt": raw_value, "value_location": attribute}]
    if visible and machine:
        return [visible, machine]
    return [fact for fact in (visible, machine) if fact]


def _plain_date_inline(node):
    return (
        node.tag in {"span", "label", "strong", "b", "em", "i", "small"}
        and node.get("role") in {None, "none", "presentation"}
        and node.get("aria-hidden") != "true"
        and not {
            "aria-label",
            "aria-labelledby",
            "hidden",
            "for",
            "itemprop",
            "itemscope",
            "itemtype",
            "itemid",
            "property",
            "typeof",
            "about",
            "resource",
            "datetime",
        }.intersection(node.attrib)
    )


def _adjacent_date_label(node, text, tree):
    current = node
    while (parent := current.getparent()) is not None:
        previous = current.getprevious()
        prefix = (parent.text if previous is None else previous.tail) or ""
        if previous is None and not _text(prefix) and _plain_date_inline(parent):
            current = parent
            continue
        fragment = _text(re.split(r"[·•|;]", prefix)[-1])
        standalone = None
        if fragment:
            location = (
                f"{tree.getpath(parent)}/text()[1]"
                if previous is None
                else f"{tree.getpath(previous)}/following-sibling::text()[1]"
            )
            standalone = (location, fragment)
        if previous is not None and all(_plain_date_inline(child) for child in previous.iter()):
            previous_text = previous.text_content()
            if not prefix.strip():
                standalone = (tree.getpath(previous), _text(previous_text))
            prefix = previous_text + prefix
        return parent, _text(re.split(r"[·•|;]", prefix)[-1] + " " + text), standalone
    return node, text, None


def _date_property_attribute(node):
    if node.tag == "data":
        return "value" if node.get("value") else None
    return next((name for name in ("datetime", "content") if node.get(name)), None)


def _activity_property_fact(node, semantic, label_node, label, standalone=None):
    tree = node.getroottree()
    attribute = _date_property_attribute(node)
    value = node.get(attribute) if attribute else _text(node.text_content())
    fact = _fact(semantic, value, label, tree.getpath(label_node))
    if fact:
        fact["review_reason"] = _ACTIVITY_PROPERTY_CONFLICT
        if standalone:
            label_location, label_text = standalone
            fact.update(label_excerpt=label_text, label_location=label_location)
        if attribute:
            fact.update(value_excerpt=value, value_location=f"{tree.getpath(node)}/@{attribute}")
    return fact


def _microdata_types(scope):
    return {kind.rstrip("/").rsplit("/", 1)[-1] for kind in scope.get("itemtype", "").split()}


def _microdata_scope(
    scope,
    heading,
    headline,
    language,
    page,
    base,
    page_fragments,
    attachments,
    *,
    page_ref,
    normalize_html_url=None,
):
    kinds = _microdata_types(scope)
    if not kinds.issubset(_ARTICLE_TYPES):
        return None
    ids = _structured_refs(scope.get("itemid"), base)
    subjects = set(ids)
    pages = set()
    names = []
    languages = set()
    for node in scope.xpath(".//*[@itemprop]"):
        owner = next(
            (
                parent
                for parent in node.iterancestors()
                if "itemscope" in parent.attrib or parent.get("itemtype")
            ),
            None,
        )
        if owner is not scope:
            continue
        props = set(node.get("itemprop", "").split())
        if props & {"headline", "name"}:
            names.append(node.get("content") or _text(node.text_content()))
        if "inLanguage" in props:
            languages.add(_language_code(node.get("content") or _text(node.text_content())))
        ref = node.get("href") or node.get("content") or node.get("itemid")
        if "url" in props:
            subjects.update(_structured_refs(ref, base))
        if "mainEntityOfPage" in props:
            pages.update(_structured_refs(ref, base))
    declared_names = {_title(name) for name in names if name}
    if (declared_names and declared_names != {_title(headline)}) or (
        language and languages - {"", language}
    ):
        return None
    on_heading = heading is not None and (scope is heading or scope in heading.iterancestors())
    if not on_heading and not (declared_names and (subjects or pages)):
        return None
    context = _structured_scope(
        kinds,
        subjects,
        pages,
        page,
        page_fragments,
        attachments,
        page_ref=page_ref,
        normalize_html_url=normalize_html_url,
        separate=not on_heading
        or any("WebPage" in _microdata_types(parent) for parent in scope.iterancestors()),
    )
    if context is None:
        return None
    if "Report" not in kinds:
        return {"declared_date_subject": True} if kinds and subjects else context
    subject = _report_subject(
        ids,
        page,
        context.get("described_url") or scope.getroottree().getpath(scope),
        page_ref=page_ref,
    )
    return {**context, "report_subject": subject} if context else {"self_report_subject": subject}


def _meta_field(node):
    return node.get("property") or node.get("itemprop") or node.get("name") or ""


def _possible_pdf_body(node, target, headline, language):
    declared, filename = _pdf_declaration(node)
    if not declared and not urlsplit(target).path.lower().endswith(".pdf"):
        return False
    text = _text(node.text_content() or node.get("title"))
    attachment_language = _attachment_language(node, text)
    if language and attachment_language and language != attachment_language:
        return False
    filename_label = re.sub(r"[-_]+", " ", filename[:-4])
    return (
        node.tag != "a"
        or _title(text) == _title(headline)
        or any(
            label.casefold() in {"download", "pdf"} or _REPORT_DOWNLOAD.search(label)
            for value in (text, node.get("aria-label"), node.get("title"), filename_label)
            if (label := _text(value))
        )
    )


def _html_evidence(raw, url, title, *, normalize_html_url=None):
    def page_ref(value, base=None):
        identity = _page_ref(value, base)
        return normalize_html_url(identity) if normalize_html_url else identity

    doc = _report_document(raw)
    if doc is None:
        return "", [], "original_title_or_url_unconfirmed"
    tree = doc.getroottree()
    regions = _report_regions(doc)
    headline = _report_headline(doc, regions)
    language = _language_code(doc.get("lang"))
    if not _report_html_page_allowed(doc, url, headline):
        return language, [], "original_title_or_url_unconfirmed"
    full_page = not regions
    regions = regions or [doc]
    main_heading = next(
        (
            node
            for region in regions
            for node in region.xpath("(.//h1)[1]")
            if _title(node.text_content()) == _title(headline)
        ),
        None,
    )
    base = report_link_base(url, doc.xpath("string((//base[@href])[1]/@href)"))
    page_identity = page_ref(url)
    canonicals = {
        page_ref(node.get("href"), base)
        for node in doc.xpath("//link[@rel]")
        if "canonical" in node.get("rel", "").casefold().split()
    }
    head_meta = doc.xpath("//head/meta[@content]")
    metadata = {}
    for node in head_meta:
        metadata.setdefault(_meta_field(node).casefold(), set()).add(node.get("content"))
    og_urls = {page_ref(ref, base) for ref in metadata.get("og:url", ())}
    og_titles = {_title(name) for name in metadata.get("og:title", ())}
    if (
        (canonicals and canonicals != {page_identity})
        or (og_urls and og_urls != {page_identity})
        or (not canonicals and og_urls and og_titles and og_titles != {_title(headline)})
    ):
        return language, [], "original_page_identity_conflict"
    if _title(title) != _title(headline):
        return language, [], "original_title_or_url_unconfirmed"
    page_declared = bool(canonicals or og_urls)
    anchors = [
        (node, reference[1])
        for _, node, _ in _body_anchors(regions, full_page=full_page)
        if (reference := _attachment_reference(node, url, base))
    ]
    attachments = {target for _, target in anchors}
    possible_body = any(
        _possible_pdf_body(node, target, headline, language) for node, target in anchors
    )
    entries = list(_jsonld_entries(doc, tree, headline, language, base, url, page_ref=page_ref))
    webpage_refs = [
        subjects
        for _, _, kinds, _, subjects, _, _ in entries
        if "WebPage" in kinds
        and "Report" not in kinds
        and subjects
        and all(page_ref(ref) == page_identity for ref, _ in subjects)
    ]
    page_fragments = {fragment for subjects in webpage_refs for _, fragment in subjects}
    for node in (main_heading, *main_heading.iterancestors()) if main_heading is not None else ():
        if "WebPage" in _microdata_types(node):
            page_fragments.update(
                fragment
                for ref, fragment in _structured_refs(node.get("itemid"), base)
                if page_ref(ref) == page_identity
            )
    scopes = {}

    def lineage_scope(lineage):
        context = {}
        for scope in reversed(lineage):
            if "itemscope" not in scope.attrib and not scope.get("itemtype"):
                continue
            if scope not in scopes:
                scopes[scope] = _microdata_scope(
                    scope,
                    main_heading,
                    headline,
                    language,
                    page_identity,
                    base,
                    page_fragments,
                    attachments,
                    page_ref=page_ref,
                    normalize_html_url=normalize_html_url,
                )
            if scopes[scope] is None:
                return None
            if scopes[scope] or "WebPage" in _microdata_types(scope):
                context = scopes[scope]
        return context

    evidence = []
    self_report_claims = {}

    def add(fact, context):
        if not fact:
            return
        if subject := context.get("self_report_subject"):
            if fact["scope"] == "original":
                claims = self_report_claims.setdefault(subject, [])
                if fact not in claims:
                    claims.append(fact)
                return
            context = {}
        owned = {
            **fact,
            **{key: value for key, value in context.items() if key != "declared_date_subject"},
        }
        if owned not in evidence:
            evidence.append(owned)

    identified = page_declared
    for item, path, kinds, ids, subjects, pages, nested in entries:
        context = _structured_scope(
            kinds,
            subjects,
            pages,
            page_identity,
            page_fragments,
            attachments,
            page_ref=page_ref,
            normalize_html_url=normalize_html_url,
            separate=bool(webpage_refs),
        )
        if context is None:
            continue
        if not context and not subjects and not page_declared:
            continue
        if context:
            context["report_subject"] = _report_subject(
                ids, page_identity, context.get("described_url") or path, page_ref=page_ref
            )
            if nested is not None and (nested or not context.get("described_url")):
                context["subject_unconfirmed"] = True
        elif subjects:
            identified = True
            if "Report" in kinds:
                context = {
                    "self_report_subject": _report_subject(
                        ids, page_identity, path, page_ref=page_ref
                    )
                }
        for prop in ("datePublished", "dateModified"):
            text = item.get(prop)
            if isinstance(text, str):
                add(_fact(_PROPERTIES[prop], text, text, f"{path}.{prop}"), context)
    if not identified:
        return language, [], "original_title_or_url_unconfirmed"
    citation_titles = {_title(name) for name in metadata.get("citation_title", ())}
    citation_urls = {page_ref(ref, base) for key in _CITATION_URLS for ref in metadata.get(key, ())}
    self_citation = citation_titles == {_title(headline)} and citation_urls <= {page_identity}
    for node in head_meta:
        prop = _meta_field(node)
        semantic = (
            "publication"
            if self_citation and prop.casefold() in _CITATION_DATES
            else (_PROPERTIES.get(prop))
        )
        context = lineage_scope((node, *node.iterancestors()))
        if semantic and context is not None:
            text = node.get("content")
            add(_fact(semantic, text, text, tree.getpath(node) + "/@content"), context)
    publisher = _publisher_page_kind(url)
    publisher_node = _publisher_date_node(main_heading, publisher)
    for region in regions:
        region_headings = region.xpath(".//h1")
        if not region_headings or _title(region_headings[0].text_content()) != _title(headline):
            continue
        heading = region_headings[0]
        nodes = list(_byline_nodes(region, heading))
        nearby = set([node for node in nodes if node.tag in {"p", "small"}][:6])
        main_articles = set(heading.iterancestors("article"))
        for node in nodes:
            lineage = (node, *node.iterancestors())
            context = lineage_scope(lineage)
            prop = node.get("itemprop")
            if context and context.get("self_report_subject") and prop not in _PROPERTIES:
                context = {}
            if (
                context is None
                or _inside_navigation(node)
                or any(
                    parent.tag in {"blockquote", "cite", "figure", "q"}
                    or (parent.tag == "article" and parent not in main_articles and not context)
                    or "hidden" in parent.attrib
                    or parent.get("aria-hidden") == "true"
                    for parent in lineage
                )
            ):
                continue
            path = tree.getpath(node)
            text = _text(node.text_content())
            if node is publisher_node:
                for fact in _publisher_date_facts(node, path):
                    add(fact, context)
                continue
            byline = next(
                (
                    parent
                    for parent in lineage
                    if _BYLINE.search(f"{parent.get('class', '')} {parent.get('id', '')}")
                ),
                None,
            )
            property_semantic = _PROPERTIES.get(prop)
            publication_slot = byline is node and _PUBLICATION_SLOT.search(node.get("class", ""))
            machine_attribute = _DATE_ELEMENT_ATTRIBUTES.get(node.tag)
            if machine_attribute or property_semantic or publication_slot:
                adjacent_node, adjacent, standalone = _adjacent_date_label(node, text, tree)
                activity_node, activity_label = (
                    (node, text) if _ACTIVITY_DATES.match(text) else (adjacent_node, adjacent)
                )
                activity_prefix = None
                if standalone and activity_node is adjacent_node:
                    prefix = standalone[1]
                    if _ACTIVITY_DATES.fullmatch(prefix) or _ACTIVITY_DATES.fullmatch(
                        prefix.rstrip(":：").rstrip()
                    ):
                        activity_prefix = standalone
                        activity_label = _text(f"{prefix} {text}")
                if activity_prefix or _ACTIVITY_DATES.match(activity_label):
                    if property_semantic:
                        add(
                            _activity_property_fact(
                                node,
                                property_semantic,
                                activity_node,
                                activity_label,
                                activity_prefix,
                            ),
                            context,
                        )
                    continue
            if machine_attribute:
                marker = (
                    f"{byline.get('class', '')} {byline.get('id', '')}"
                    if byline is not None
                    else ""
                )
                cia_slot = "news-article--datetime" in marker.split() and urlsplit(
                    url
                ).hostname in {"cia-ica.ca", "www.cia-ica.ca"}
                label_node = node
                label = text
                if not _LABEL.fullmatch(label) and _LABEL.fullmatch(adjacent):
                    label_node, label = adjacent_node, adjacent
                matched = _LABEL.fullmatch(label)
                raw_value = node.get(machine_attribute)
                if matched or (
                    raw_value
                    and (property_semantic or cia_slot or _PUBLICATION_SLOT.search(marker))
                ):
                    for fact in _date_element_facts(
                        property_semantic,
                        text,
                        raw_value,
                        path,
                        machine_attribute=machine_attribute,
                        label=(matched, label, tree.getpath(label_node)) if matched else None,
                        month_first=cia_slot,
                        declared_subject=bool(
                            context.get("declared_date_subject")
                            or context.get("report_subject")
                            or context.get("self_report_subject")
                        ),
                    ):
                        add(fact, context)
                    continue
            if prop in _PROPERTIES:
                attr = _date_property_attribute(node)
                value = node.get(attr) if attr else text
                add(
                    _fact(_PROPERTIES[prop], value, value, f"{path}/@{attr}" if attr else path),
                    context,
                )
            elif 0 < len(text) <= 160 and (byline is node or node in nearby):
                # A complete byline is evidence. Dates embedded in article prose or links are not.
                if node.xpath(".//a|.//blockquote|.//time|.//data|.//*[@itemscope]"):
                    continue
                labelled = _labelled(text, path, html=True)
                if labelled is None and publication_slot:
                    cambridge_byline = "Published online by Cambridge University Press: "
                    if publisher == "cambridge" and text.startswith(cambridge_byline):
                        labelled = _visible_date_fact(
                            "publication", text.removeprefix(cambridge_byline), text, path
                        )
                    elif _LABEL.fullmatch(adjacent):
                        labelled = _labelled(adjacent, tree.getpath(adjacent_node), html=True)
                    else:
                        labelled = _visible_date_fact("publication", text, text, path)
                add(labelled, context)
            elif node.tag == "header" and (match := _ISSUE_MASTHEAD.fullmatch(text)):
                add(_fact("publication", match[1], text, path), context)
    _retain_self_report_claims(evidence, self_report_claims, possible_body=possible_body)
    return language, evidence, None


def _italian_letter_issues(url, title, cover):
    source = urlsplit(url)
    if not (
        source.hostname in {"sia-attuari.it", "www.sia-attuari.it"}
        and re.fullmatch(r"/corsi/Circ_FAC_\d+_\d{4}\.pdf", source.path, re.I)
        and _title(title) == "programmadelcorso"
    ):
        return []
    preamble = cover[:10]
    markers = {text.casefold() for _, text in preamble}
    if "albo nazionale attuari" not in markers or not any(
        re.fullmatch(r"prot\.\s*n\.\s*\d+/\d+", text, re.I) for _, text in preamble
    ):
        return []
    return [
        fact
        for index, text in preamble
        if (match := re.fullmatch(r"Roma,\s+(\d{1,2} [a-z]+ \d{4})", text, re.I))
        and (fact := _fact("publication", match[1], text, f"page 1, text line {index}"))
    ]


def _course_cover(url, title, cover, end):
    source = urlsplit(url)
    if not (
        source.hostname in {"sia-attuari.it", "www.sia-attuari.it"}
        and re.fullmatch(r"/materiale/Corso_Attuari_FAC_.+\.pdf", source.path, re.I)
    ):
        return None
    candidates = (
        cover[end : end + 1]
        if end is not None
        else (cover[1:4] if _title(title) == "materialedidattico" else [])
    )
    for index, text in candidates:
        if re.fullmatch(r"\d{1,2} [a-z]+ \d{4}", text, re.I):
            return _fact("cover", text, text, f"page 1, text line {index}")
    return None


def _aae_uploaded_discussion_paper(url):
    source = urlsplit(url)
    return (
        source.hostname in {"actuary.eu", "www.actuary.eu"}
        and source.path.startswith("/wp-content/uploads/")
        and re.search(r"/AAE-Discussion-Paper[-_]", source.path, re.I)
    )


def _aae_cover_heading(url, title, cover):
    if not (
        _aae_uploaded_discussion_paper(url)
        and re.search(r"\bAAE DISCUSSION PAPER\b", " ".join(text for _, text in cover[:10]), re.I)
    ):
        return None
    for end in range(1, min(len(cover), 5)):
        if len(normalize_date(cover[end][1]) or "") != 7:
            continue
        heading = " ".join(text for _, text in cover[:end])
        if _aae_title_equivalent(title) and _aae_title_equivalent(heading):
            return end, heading
    return None


def _aae_title_equivalent(title):
    # A shortened title can drop "C-level" or spell AI out while retaining the complete subject.
    return bool(
        re.fullmatch(
            r"explainable (?:ai|artificial intelligence) for (?:c[-– ]level )?"
            r"(?:executives in (?:the )?insurance(?: industry)?|insurance executives)",
            _text(title).rstrip("."),
            re.I,
        )
    )


def original_date_title_matches(event, title):
    cover_titles = [
        fact["source_title"] for fact in event["extraction"]["evidence"] if fact.get("source_title")
    ]
    if cover_titles and not _aae_title_equivalent(title):
        return False
    verified = [event["title"], *cover_titles]
    if cover_titles:
        verified.extend(event.get("title_candidates", ()))
    return any(_title(title or "") == _title(candidate) for candidate in verified)


def _version_cover_date(lines, position):
    if position == 0:
        return None
    index, text = lines[position]
    previous_index, previous = lines[position - 1]
    version = re.fullmatch(r"Version\s*:\s*(\d+(?:\.\d+)+)", previous, re.I)
    date_label = re.fullmatch(r"Date\s*:\s*(.+)", text, re.I)
    if version and date_label and previous_index == index - 1:
        fact = _visible_date_fact(
            "document_version", date_label[1], text, f"page 1, text line {index}"
        )
        if fact:
            fact.update(
                version=version[1],
                version_excerpt=previous,
                version_location=f"page 1, text line {previous_index}",
            )
        return fact
    return None


def _pdf_evidence(raw, title, url):
    reader, language = _read_report_pdf(raw)
    try:
        page = next(iter(reader.pages), None) if reader is not None else None
        if page is None:
            return language, [], "pdf_cover_read_failed"
        lines = (page.extract_text() or "").splitlines()
    except (PyPdfError, OSError, ValueError, LookupError, TypeError):
        return language, [], "pdf_cover_read_failed"
    cover = [
        (index, _text(line))
        for index, line in enumerate(lines, 1)
        if _title(line) and not re.fullmatch(r"\s*(?:\[image\]|<!--\s*image\s*-->)\s*", line, re.I)
    ]
    if not cover:
        return language, [], "pdf_cover_no_text"
    for boundary, (_, text) in enumerate(cover):
        if _REFERENCE.search(text) or _PREVIOUS_WORK.search(text):
            cover = cover[:boundary]
            break

    def subject_end(subject, starts):
        if not subject:
            return None
        return next(
            (
                start + width
                for start in starts
                for width in range(1, 5)
                if "".join(_title(line) for _, line in cover[start : start + width]) == subject
            ),
            None,
        )

    expected = _title(title)
    leading_lines = range(min(4, len(cover)))
    end = subject_end(expected, leading_lines)
    evidence = _italian_letter_issues(url, title, cover)
    if evidence:
        return language or "it", evidence, None
    course_cover = _course_cover(url, title, cover, end)
    if course_cover and end is None:
        return language or "it", [course_cover], None
    aae_heading = _aae_cover_heading(url, title, cover)
    if aae_heading and end is None:
        end = aae_heading[0]
    heading, separator, subtitle = title.partition(":")
    if end is None and separator and _australian_report_pdf(url):
        main = _title(heading)
        heading_end = subject_end(main, leading_lines)
        # The publisher prints the month between the heading and subtitle on this cover.
        if (
            heading_end
            and _pdf_title_proof(reader, expected, cover_title=main)
            and subject_end(_title(subtitle), range(heading_end, min(heading_end + 8, len(cover))))
        ):
            end = heading_end
    if not expected or end is None:
        return language, [], "pdf_cover_title_unconfirmed"
    evidence = [course_cover] if course_cover else []
    explicit_label_seen = False
    source = urlsplit(url)
    if source.scheme == "https" and source.netloc.casefold() == "arxiv.org":
        preprint = re.fullmatch(r"/pdf/(\d{4}\.\d{4,5}v1)(?:\.pdf)?", source.path)
        if preprint:
            stamp = re.compile(
                rf"arXiv:{re.escape(preprint[1])} \[[a-zA-Z0-9.-]+\] (\d{{1,2}} [A-Za-z]{{3}} \d{{4}})"
            )
            for index, text in cover:
                if match := stamp.fullmatch(text):
                    fact = _fact("publication", match[1], text, f"page 1, text line {index}")
                    if fact:
                        evidence.append(fact)
                        explicit_label_seen = True
    if _australian_report_pdf(url) and _australian_dialogue_cover(
        _title(reader.metadata.title or "") if reader.metadata else "",
        expected,
        [text for _, text in cover],
    ):
        index, text = cover[1]
        evidence.append(_fact("publication", text, text, f"page 1, text line {index}"))
    cover_lines = cover[: end + 10]
    activity_positions = {
        position
        for position, (_, text) in enumerate(cover_lines)
        if _ACTIVITY_DATES.search(text) or _ACTIVITY_PRESENTATION.search(text)
    }
    claimed_value_line = None
    for position, (index, text) in enumerate(cover_lines):
        if index == claimed_value_line:
            continue
        location = f"page 1, text line {index}"
        fact = _labelled(text, location) or _version_cover_date(cover_lines, position)
        label = _LABEL.fullmatch(text)
        if (
            position in activity_positions
            or fact
            or (course_cover and location == course_cover["location"])
        ):
            explicit_label_seen = True
        if label:
            explicit_label_seen = True
            if not label["date"] and position + 1 < len(cover_lines):
                value_index, value_text = cover_lines[position + 1]
                if value_index == index + 1:
                    fact = _labelled(text, location, adjacent_date=value_text)
                    if fact:
                        fact["value_excerpt"] = value_text
                        fact["value_location"] = f"page 1, text line {value_index}"
                        claimed_value_line = value_index
        if fact is None and text.casefold().startswith("received:"):
            for field in text.split(";")[1:]:
                if field.strip().casefold().startswith("first published online"):
                    fact = _labelled(field.strip(), location)
                    if fact:
                        fact["excerpt"] = text
        if fact is None and (match := _ISSUE_MASTHEAD.fullmatch(text)):
            fact = _fact("publication", match[1], text, location)
        if (
            fact is None
            and not explicit_label_seen
            and position + 1 not in activity_positions
            and cover[end - 1][0] < index <= cover[end - 1][0] + 5
        ):
            value = normalize_date(text)
            if value and len(value) == 7:
                fact = _fact("publication", value, text, location)
                if aae_heading:
                    fact["source_title"] = aae_heading[1]
        evidence.append(fact)
    return language, evidence, None


def extract_original_dates(raw, url, title, *, normalize_html_url=None):
    """Extract dates, preferring a PDF cover and then a date in the URL."""
    kind = _kind(raw)
    if kind == "html":
        language, evidence, reason = _html_evidence(
            raw, url, title, normalize_html_url=normalize_html_url
        )
    elif kind == "pdf":
        language, evidence, reason = _pdf_evidence(raw, title, url)
    else:
        language, evidence, reason = "", [], "unsupported_original_format"
    facts = [item for item in evidence if item]
    path = urlsplit(url).path
    match = re.search(
        r"(?<!\d)((?:19|20)\d{2})[-/](0[1-9]|1[0-2])(?:[-/](0[1-9]|[12]\d|3[01]))?(?!\d)", path
    )
    url_date = normalize_date("-".join(part for part in match.groups() if part)) if match else None
    cover_date = kind == "pdf" and any(
        fact["semantic"] == "publication" and fact.get("value") for fact in facts
    )
    if url_date and not cover_date and not (kind == "pdf" and _aae_uploaded_discussion_paper(url)):
        facts = [
            fact
            for fact in facts
            if (fact["semantic"], fact["scope"]) != ("publication", "original")
        ]
        facts.append(_fact("publication", url_date, match.group(), "source URL"))
    return {
        "kind": kind,
        "language": language,
        "evidence": facts,
        "reason": reason or (None if facts else "original_publication_date_unconfirmed"),
    }


def operator_publication_decision(event):
    """Return an explicitly registered date for this exact original version."""
    value = event.get("operator_publication_date")
    if not isinstance(value, str) or normalize_date(value) != value:
        return None
    identity = event["source_version"]
    return {
        "status": "verified",
        "value": value,
        "precision": _PRECISION[len(value)],
        "evidence": [
            {
                "value": value,
                "precision": _PRECISION[len(value)],
                "semantic": "publication",
                "scope": "original",
                "excerpt": value,
                "location": "user registration",
                "source_format": "operator",
                "source_version": identity,
                "describes_version": identity,
            }
        ],
    }


def select_original_date_title(raw, url, titles):
    """Select a stored title variant only when the original confirms its identity."""
    variants = {}
    for title in titles:
        if isinstance(title, str) and (key := _title(title)):
            variants.setdefault(key, title)
    candidates = [
        (title, extract_original_dates(raw, url, title)) for title in variants.values() or ("",)
    ]
    matched = [
        (title, extraction)
        for title, extraction in candidates
        if extraction["reason"] in {None, "original_publication_date_unconfirmed"}
    ]
    title, extraction = (matched or candidates)[0]
    if len(matched) <= 1:
        return {"title": title, "extraction": extraction}
    titles = sorted(candidate for candidate, _ in matched)
    if all(candidate == extraction for _, candidate in matched) and any(
        fact.get("source_title") for fact in extraction["evidence"]
    ):
        return {"title": titles[0], "title_candidates": titles, "extraction": extraction}
    return {
        "title": titles[0],
        "title_candidates": titles,
        "extraction": {
            **extraction,
            "evidence": [],
            "reason": "original_title_ambiguous",
        },
    }


def date_decision(evidence, reason=None, *, prioritize_sources=True):
    dates = {}
    for semantic in ("publication", "revision", "document_version", "cover"):
        facts = [fact for fact in evidence if fact["semantic"] == semantic]
        if semantic == "publication" and prioritize_sources:
            cover = [
                fact
                for fact in facts
                if fact.get("location", "").startswith("page 1, text line ")
                and (fact.get("value") or fact.get("review_reason"))
            ]
            url = [
                fact for fact in facts if fact.get("location") == "source URL" and fact.get("value")
            ]
            source = [fact for fact in facts if fact.get("source_format") != "markdown"]
            facts = cover or url or source or facts
        if not facts:
            continue
        eligible = [
            fact for fact in facts if fact.get("review_reason") not in _UNCONFIRMED_DATE_CLAIMS
        ]
        resolved = [fact for fact in eligible if fact["value"] is not None]
        precise = max(resolved, key=lambda fact: len(fact["value"]), default=None)
        review_reason = next(
            (fact["review_reason"] for fact in eligible if "review_reason" in fact),
            None if eligible else facts[0]["review_reason"],
        )
        if precise and any(not precise["value"].startswith(fact["value"]) for fact in resolved):
            review_reason = "conflicting_dates"
        if review_reason:
            dates[semantic] = {"status": "pending", "reason": review_reason, "evidence": facts}
        elif precise:
            dates[semantic] = {
                "status": "verified",
                "value": precise["value"],
                "precision": precise["precision"],
                "evidence": facts,
            }
    dates.setdefault(
        "publication",
        {
            "status": "pending",
            "reason": reason or "original_publication_date_unconfirmed",
            "evidence": [],
        },
    )
    return dates


def pending_date_decisions(dates):
    for semantic, decision in dates.items():
        if decision["status"] == "pending":
            yield semantic, decision
        else:
            disputed = {}
            for fact in decision["evidence"]:
                reason = fact.get("review_reason")
                if reason in _UNCONFIRMED_DATE_CLAIMS:
                    disputed.setdefault(reason, []).append(fact)
            for reason, facts in disputed.items():
                yield semantic, {"status": "pending", "reason": reason, "evidence": facts}


def confirmed_report_attachment(link, body):
    version = body["source_version"]
    extraction = body["extraction"]
    return (
        link.get("status") == "confirmed"
        and link.get("role") == "primary"
        and (link.get("target_version_id"), link.get("resolved_url"), link.get("target_sha256"))
        == (version["version_id"], version["url"], version["sha256"])
        and extraction["kind"] == "pdf"
        and extraction["language"]
        and link.get("page_language") == link.get("language") == extraction["language"]
        and _title(link.get("page_title") or "") == _title(body["title"])
        and extraction["reason"]
        not in {"original_title_ambiguous", "pdf_cover_title_unconfirmed", "pdf_cover_read_failed"}
    )


def report_date_bindings(page, links, load_body):
    """Resolve each report-date claim to one exact body version, or leave it pending."""
    source = page["source_version"]
    extraction = page["extraction"]
    if extraction["kind"] != "html" or not extraction["language"]:
        return {}
    claims = {
        index: fact
        for index, fact in enumerate(extraction["evidence"])
        if fact["scope"] == "report" and not fact.get("subject_unconfirmed")
    }
    if not claims:
        return {}
    subject_urls = {}
    for fact in claims.values():
        if subject := fact.get("report_subject"):
            urls = subject_urls.setdefault(subject, set())
            if url := fact.get("described_url"):
                urls.add(url)
    matches = {}
    possible = {}
    bodies = {}
    for key, link in links:
        version = link.get("target_version_id")
        if (
            link.get("status") != "confirmed"
            or link.get("role") != "primary"
            or version is None
            or (link.get("page_version_id"), link.get("page_url"), link.get("page_sha256"))
            != (source["version_id"], source["url"], source["sha256"])
            or link.get("page_language") != extraction["language"]
            or link.get("language") != extraction["language"]
            or link.get("actual_type") not in {None, "pdf"}
            or _title(link.get("page_title") or "") != _title(page["title"])
        ):
            continue
        url, sha = link.get("resolved_url"), link.get("target_sha256")
        target = _url(url or "")
        if not target or not sha:
            continue
        matching = {subject for subject, urls in subject_urls.items() if urls == {target}}
        if len(subject_urls) == 1 and not any(subject_urls.values()):
            matching.update(subject_urls)
        eligible = [
            index
            for index, fact in claims.items()
            if not fact.get("report_subject") or fact["report_subject"] in matching
        ]
        if not eligible:
            continue
        for index in eligible:
            possible.setdefault(index, set()).add((version, url, sha))
        if version not in bodies:
            bodies[version] = load_body(version)
        body = bodies[version]
        if body and confirmed_report_attachment(link, body):
            for index in eligible:
                matches.setdefault(index, {}).setdefault(version, (body["source_version"], []))[
                    1
                ].append(key)
    return {
        index: next(iter(targets.values()))
        for index, targets in matches.items()
        if len(possible[index]) == 1 and len(targets) == 1
    }


def pending_report_date_subjects(page, bindings):
    unbound = {}
    bound = {}
    for index, fact in enumerate(page["extraction"]["evidence"]):
        if fact["scope"] != "report":
            continue
        semantic = fact["semantic"]
        if index in bindings:
            described, _ = bindings[index]
            bound.setdefault((described["version_id"], semantic), (described, []))[1].append(fact)
        else:
            unbound.setdefault(semantic, []).append(fact)
    pending = [
        {
            **page["source_version"],
            "scope": "report",
            "semantic": semantic,
            "reason": "report_subject_unconfirmed",
            "evidence": facts,
        }
        for semantic, facts in unbound.items()
    ]
    for (_, semantic), (described, facts) in bound.items():
        dates = date_decision(facts)
        for _, decision in pending_date_decisions({semantic: dates[semantic]}):
            pending.append(
                {
                    **page["source_version"],
                    "scope": "report",
                    "semantic": semantic,
                    "reason": decision["reason"],
                    "describes_version": described,
                    "evidence": decision["evidence"],
                }
            )
    return pending
