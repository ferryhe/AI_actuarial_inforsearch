"""Restartable local collection and publication runtime for the active site plan."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import datetime as dt
import hashlib
import html
import http.client
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from bisect import bisect_right
from dataclasses import dataclass, replace
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from uuid import uuid4
from zoneinfo import ZoneInfo

from ai_actuarial.codex_environment import codex_environment
from ai_actuarial.collection_catalog import (
    Scope,
    catalog_cached_original,
    catalog_candidates,
    catalog_current_sources,
    catalog_difference,
    catalog_intake_lane,
    catalog_observed_source,
    catalog_revalidation,
    catalog_source_digest,
    compare_entries,
    finish_scope,
    pagination_number,
    parse_catalog_page,
    preceding_pagination_url,
    scope_key,
    stage_catalog_candidates,
)
from ai_actuarial.collection_quality import (
    collection_quality_candidates,
    finish_collection_quality,
    finish_relationship_quality,
    relationship_quality_candidates,
)
from ai_actuarial.collection_site_skills import (
    CAS_GRANTS,
    IABA_FILES,
    SITE_SKILLS,
    SOA_BULLETIN,
)
from ai_actuarial.collectors.web_page import WebPageCollector
from ai_actuarial.content_hub import (
    apply_content_hub_schema,
    content_hub_ai_url_versions,
    content_hub_latest_source_portal_update,
    content_hub_list_ai_versions,
    content_hub_project_source_portal_daily,
    content_hub_project_source_portal_update,
    content_hub_read_source_portal_capture,
    content_hub_read_version,
    content_hub_record_source_portal_capture,
    content_hub_record_source_portal_daily,
    content_hub_schema_plan,
    content_hub_source_portal_annotation_versions,
    content_hub_source_portal_annotation_watermark,
    content_hub_source_portal_dates_for_versions,
    content_hub_status,
    content_hub_url_exclusion,
    ingest_live_article,
    save_live_enrichment,
)
from ai_actuarial.crawler import Crawler
from ai_actuarial.original_format import OOXML_MIME_TYPES, PDF_HEADER, ZIP_HEADERS, inspect_original
from ai_actuarial.postgres import DatabaseConfig
from ai_actuarial.publication_dates import date_decision, extract_original_dates
from ai_actuarial.report_materials import (
    backfill_materials,
    catalog_material_members,
    catalog_standalone_html_body,
    cia_report_request_url,
    is_full_report_download,
    material_projection_page,
    material_relationship_inventory,
    observe_report_page,
    parse_report_links,
    read_report_artifact,
    report_download_candidate,
    report_link_base,
    report_primary_candidate,
)
from ai_actuarial.rights_hub import Hub as RightsHub
from ai_actuarial.rights_hub import RightsPending, check_redirect
from ai_actuarial.security import resolve_safe_http_url
from ai_actuarial.source_portal_daily import (
    is_generic_material_label,
    public_collection_stop,
    public_scope_stop,
)
from ai_actuarial.source_portals import (
    RETIRED_PORTAL_KEYS,
    RETIRED_SITE_IDS,
    SIA_FAC_URLS,
    SOA_AI_ENTRY_LINKS,
    SOURCE_PORTALS,
    SOURCE_PORTALS_BY_KEY,
    SOURCE_PORTALS_BY_URL,
    canonical_collection_host,
    source_portal_cards,
    source_portal_for_observation,
)
from ai_actuarial.utils import extract_metadata

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PROJECT_ROOT / ".agents" / "skills" / "local-actuarial-flow"
FLOW_SCRIPT = SKILL_ROOT / "scripts" / "local_flow.py"
TARGET_WORKER = Path(__file__).with_name("local_collection_target_worker.py")
TIME_ZONE = ZoneInfo("America/New_York")
MAX_SITE_REQUESTS = 30
HISTORY_REQUEST_RESERVE = 5
SOA_BULLETIN_OWNER = "soa-ai-bulletin-focused"
MAX_SWISS_SITE_REQUESTS = 60
MAX_DAILY_SITE_RUNS = 8
MAX_RECONCILE_PAGE = 100
MAX_ENRICHMENTS_PER_SITE_RUN = 8
MAX_CHEAP_ARTICLES_PER_SITE_RUN = 24
MAX_ARTICLE_SCAN_PER_SITE_RUN = MAX_CHEAP_ARTICLES_PER_SITE_RUN + MAX_ENRICHMENTS_PER_SITE_RUN
ALGOLIA_HOST = "54YLV1QRFB-dsn.algolia.net"
AUSTRALIA_RESEARCH_TYPES = (
    "Publication > Report",
    "Publication > Dialogue Paper",
    "Publication > Discussion Paper",
    "Publication > Public Policy Position Statement",
    "Papers",
    "Professional Practice Document > Technical Paper",
    "Professional Practice Document > Information Note",
    "Professional Practice Document > Practice Guidelines",
)
IFOA_INTERNSHIP = "https://blog.actuaries.org.uk/2019/how-to-secure-an-actuarial-internship/"
_IFOA_LEGACY_DOCUMENT_PREFIX = "actuaries.org.uk/system/files/field/document/"
_IFOA_LINK_REPLACEMENTS = {
    "https://blog.actuaries.org.uk/blog/how-secure-actuarial-internship": IFOA_INTERNSHIP,
}
_IFOA_RETIRED_DISCUSSION = (
    "https://communities.actuaries.org.uk/ifoa-activities/f/announcements/1092/"
    "reflective-practice-discussions-turning-cpd-into-meaningful-professional-development"
)
_IFOA_CLOSURE_NOTICE = (
    "https://actuaries.org.uk/news-and-media-releases/news-articles/2026/jun/"
    "01-jun-26-ifoa-communities-platform-to-close/"
)
_CONVERTIBLE_OOXML = {"docx", "pptx", "xlsx"}
MAX_ARTICLE_BYTES = 40 * 1024 * 1024
MAX_MARKDOWN_CHARS = 500_000
MAX_EVIDENCE_QUOTE_CHARS = 240
MAX_EVIDENCE_SPAN_CHARS = 200
EVIDENCE_SPAN_OVERLAP_CHARS = 40
EVIDENCE_SPAN_ID_PATTERN = r"^span-[0-9a-f]{16}$"
RECIPE = "gpt-6-luna-high-local-live-v1"

_FILE_SUFFIXES = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls", ".txt", ".rtf"}
_PATH_HINTS = (
    "publication",
    "research",
    "report",
    "paper",
    "study",
    "document",
    "technical",
    "standard",
    "guideline",
    "journal",
    "resource",
    "white-paper",
    "whitepaper",
    "bulletin",
    "analysis",
    "library",
    "download",
    "upload",
    "proceeding",
    "actuarial",
    "practice",
)
_EXCLUDE_HINTS = (
    "recruit",
    "vacanc",
    "career",
    "tender",
    "rfp",
    "privacy",
    "login",
    "account",
    "donat",
)
_IAA_ADMIN_DOCUMENT_NAMES = frozenset(
    {
        "statutes.pdf",
        "statutes_fr.pdf",
        "2012-subsidiarity-principle-en.pdf",
        "2012-subsidiarity-principle-fr.pdf",
        "internalregulations.pdf",
    }
)


@dataclass(frozen=True)
class Site:
    site_id: str
    action: str
    seeds: tuple[str, ...]
    hosts: tuple[str, ...]
    delay: float = 0.5
    max_depth: int = 2
    page_hints: tuple[str, ...] = _PATH_HINTS


SITES: dict[str, Site] = {
    "iaa": Site(
        "iaa",
        "collect",
        (
            "https://actuaries.org/publications/papers/",
            "https://actuaries.org/publications/papers/?paged=2",
            "https://actuaries.org/paper/professional-considerations-for-actuaries-interacting-with-artificial-intelligence/",
        ),
        ("actuaries.org",),
        0.5,
    ),
    "iaba": Site(
        "iaba",
        "collect",
        ("https://www.blackactuaries.org/sitemap_index.xml",),
        ("blackactuaries.org",),
        0.6,
    ),
    "soa": Site(
        "soa",
        "collect",
        (
            "https://www.soa.org/research/topics/artificial-intelligence-topic-landing/",
            "https://www.soa.org/research/research-topic-list/",
            "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/",
        ),
        ("soa.org",),
        0.5,
    ),
    "soa-ai-topic-landing": Site(
        "soa-ai-topic-landing",
        "collect",
        ("https://www.soa.org/programs/ai-resources/",),
        ("soa.org",),
        2.0,
    ),
    "soa-ai-bulletin-focused": Site(
        "soa-ai-bulletin-focused",
        "collect",
        (
            "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
            "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/",
        ),
        ("soa.org",),
        2.0,
        1,
    ),
    "cas": Site(
        "cas",
        "collect",
        (
            "https://www.casact.org/publications-research",
            "https://www.casact.org/sitemap.xml",
            "https://forum.casact.org/sitemap.xml",
            "https://variancejournal.org/sitemap.xml",
        ),
        ("casact.org", "variancejournal.org"),
        0.6,
    ),
    "aaa": Site(
        "aaa",
        "collect",
        (
            "https://actuary.org/sitemap_index.xml",
            "https://actuary.org/resource-center/",
            "https://actuary.org/policy-research/",
            "https://actuary.org/practice-area/health/",
        ),
        ("actuary.org",),
        0.6,
    ),
    "cia-ica": Site(
        "cia-ica",
        "collect",
        (
            "https://www.cia-ica.ca/sitemap_index.xml",
            "https://www.cia-ica.ca/publications",
            "https://www.cia-ica.ca/wp-json/wp/v2/publication?per_page=50&page=1",
        ),
        ("cia-ica.ca",),
        0.5,
    ),
    "cia-research-publications": Site(
        "cia-research-publications",
        "collect",
        (
            "https://www.cia-ica.ca/publications",
            "https://www.cia-ica.ca/wp-json/wp/v2/publication?per_page=50&page=1",
        ),
        ("cia-ica.ca",),
        0.5,
    ),
    "cca": Site(
        "cca",
        "collect",
        (
            "https://www.ccactuaries.org/professional-resources",
            "https://www.ccactuaries.org/professional-resources/archives",
            "https://www.ccactuaries.org/professional-resources/papers",
            "https://www.ccactuaries.org/professional-resources/technical-resource-library-main",
        ),
        ("ccactuaries.org",),
        0.5,
    ),
    "aae": Site(
        "aae",
        "collect",
        (
            "https://actuary.eu/sitemap.xml",
            "https://actuary.eu/papers/",
            "https://actuary.eu/publications/the-european-actuary/",
            "https://actuary.eu/the-european-actuary-issues/",
        ),
        ("actuary.eu",),
        0.6,
    ),
    "eaa": Site(
        "eaa",
        "collect",
        ("https://actuarial-academy.com/en/sitemap.xml",),
        ("actuarial-academy.com",),
        0.6,
    ),
    "ifoa-uk": Site(
        "ifoa-uk",
        "collect",
        (
            "https://actuaries.org.uk/sitemap.xml",
            "https://actuaries.org.uk/insight/",
            "https://actuaries.org.uk/standards/",
            "https://actuaries.org.uk/about-us/",
        ),
        ("actuaries.org.uk",),
        0.6,
    ),
    "france": Site(
        "france",
        "collect",
        (
            "https://www.institutdesactuaires.com/se-documenter/memoires/memoires-d-actuariat-4651",
            "https://www.institutdesactuaires.com/se-documenter/supports-des-presentations-39",
        ),
        ("institutdesactuaires.com",),
        0.5,
    ),
    "dav": Site(
        "dav",
        "collect",
        ("https://aktuar.de/de/sitemap.xml", "https://aktuar.de/en/sitemap.xml"),
        ("aktuar.de",),
        0.6,
    ),
    "swiss-association-of-actuaries": Site(
        "swiss-association-of-actuaries",
        "collect",
        (
            "https://www.actuaries.ch/de/download",
            "https://www.actuaries.ch/fr/download",
            "https://www.actuaries.ch/en/download",
            "https://www.actuaries.ch/it/download",
            "https://www.actuaries.ch/de/download-archiv",
        ),
        ("actuaries.ch",),
        0.6,
    ),
    "italy": Site(
        "italy",
        "collect",
        (
            "https://ordineattuari.it/linee-guida/",
            "https://ordineattuari.it/linee-guida/documenti-tecnici/",
            "https://ordineattuari.it/linee-guida/position-paper/",
            "https://ordineattuari.it/pubblicazioni/",
        ),
        ("ordineattuari.it",),
        0.6,
    ),
    "sia-italy": Site("sia-italy", "collect", SIA_FAC_URLS, ("sia-attuari.it",), 0.6),
    "spain": Site(
        "spain",
        "collect",
        (
            "https://actuarios.org/sitemap_index.xml",
            "https://actuarios.org/document-category/",
        ),
        ("actuarios.org",),
        0.6,
    ),
    "australia": Site(
        "australia",
        "collect",
        (
            "https://www.actuaries.asn.au/research-analysis/thought-leadership",
            "https://www.actuaries.asn.au/research-analysis",
            "https://www.actuaries.asn.au/research-analysis/public-policy-approach",
        ),
        ("actuaries.asn.au", "content.actuaries.asn.au"),
        0.6,
    ),
    "iai": Site(
        "iai",
        "collect",
        (
            "https://actuariesindia.org/magazine",
            "https://actuariesindia.org/annual-report",
            "https://actuariesindia.org/mortality-table",
            "https://actuariesindia.org/actuarial-practice-standards",
            "https://actuariesindia.org/regulations",
            "https://actuariesindia.org/library-services",
        ),
        ("actuariesindia.org",),
        1.0,
    ),
    "iaj": Site(
        "iaj",
        "collect",
        (
            "https://www.actuaries.jp/english/lib/index.html",
            "https://www.actuaries.jp/english/lib/journal/",
            "https://www.actuaries.jp/english/lib/y_ronbun/",
            "https://www.actuaries.jp/english/lib/IT_ronbun/",
        ),
        ("actuaries.jp",),
        0.7,
    ),
    "institute-of-actuaries-of": Site(
        "institute-of-actuaries-of",
        "collect",
        (
            "https://www.actuary.or.kr/main/main.do",
            "https://www.actuary.or.kr/work",
            "https://www.actuary.or.kr/regulation/report",
        ),
        ("actuary.or.kr",),
        0.6,
    ),
    "aict": Site(
        "aict",
        "collect",
        (
            "https://www.airc.org.tw/rule/101",
            "https://www.airc.org.tw/rule/201",
            "https://www.airc.org.tw/rule/202",
            "https://en.airc.org.tw/rule/101",
            "https://www.airc.org.tw/page/101",
            "https://www.airc.org.tw/re/pdf/",
        ),
        ("airc.org.tw",),
        0.6,
    ),
    "caa": Site("caa", "collect", ("https://www.e-caa.org.cn/",), ("e-caa.org.cn",), 0.5),
    "ashk": Site("ashk", "collect", ("https://www.actuaries.org.hk/",), ("actuaries.org.hk",), 0.6),
    "assa": Site(
        "assa",
        "collect",
        (
            "https://www.actuarialsociety.org.za/wp-sitemap.xml",
            "https://www.actuarialsociety.org.za/document-category/",
            "https://www.actuarialsociety.org.za/sa-actuarial-journal/",
            "https://www.actuarialsociety.org.za/public-benefits-research/",
        ),
        ("actuarialsociety.org.za",),
        0.5,
    ),
    "task": Site(
        "task",
        "collect",
        ("https://www.actuarieskenya.or.ke/resources",),
        ("actuarieskenya.or.ke",),
        0.5,
        1,
    ),
    "ama": Site(
        "ama",
        "collect",
        (
            "https://www.ama.ma/sitemap.xml",
            "https://www.ama.ma/en/",
            "https://www.ama.ma/en/documents/",
        ),
        ("ama.ma",),
        0.5,
    ),
    "iba-brazil": Site(
        "iba-brazil",
        "collect",
        (
            "https://atuarios.org.br/wp-sitemap.xml",
            "https://atuarios.org.br/wp-json/wp/v2/posts?per_page=50&page=1",
        ),
        ("atuarios.org.br",),
        0.5,
    ),
    "aca-colombia": Site(
        "aca-colombia",
        "collect",
        (
            "https://actuarios.org.co/wp-sitemap.xml",
            "https://actuarios.org.co/",
        ),
        ("actuarios.org.co",),
        0.6,
    ),
    "conac-mexico": Site(
        "conac-mexico",
        "collect",
        (
            "https://www.conacmexico.org.mx/sitemap.xml",
            "https://www.conacmexico.org.mx/publicaciones-y-recursos",
            "https://www.conacmexico.org.mx/normatividad",
            "https://www.conacmexico.org.mx/revista-vol-19-",
            "https://www.conacmexico.org.mx/revista-vol-18",
        ),
        ("conacmexico.org.mx",),
        0.5,
    ),
}


class RuntimeErrorSafe(RuntimeError):
    """A bounded, user-actionable local flow failure."""


class _CaptureCheckpointFailed(RuntimeErrorSafe):
    pass


class _TargetWorkerFailure(RuntimeErrorSafe):
    def __init__(self, target: str, reply: dict[str, Any], message: str) -> None:
        self.ack_unknown = reply.get("target") != target
        diagnostic = {
            "configured_target": target,
            "worker_target": reply.get("target"),
            "error": reply.get("error"),
        }
        details = reply.get("error_details")
        if details is not None:
            diagnostic["error_details"] = details
        super().__init__(f"{target} target worker failed: {message}")
        self.diagnostic_evidence = [
            json.dumps(diagnostic, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        ]


class RequestBudgetExceeded(RuntimeErrorSafe):
    pass


class _RobotsUnavailable(RuntimeErrorSafe):
    """The publisher's robots policy could not be read."""


class _ExternalReference(RuntimeErrorSafe):
    """An AAA article points to a third party. The request was not sent."""

    def __init__(self, url: str):
        super().__init__("HTTP destination is outside the approved site skill")
        self.host = urlsplit(url).hostname


class _BudgetCrawler(Crawler):
    rights_hub: RightsHub | None = None
    rights_site: Site | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.site_attempts = 0
        self.site_budget = MAX_SITE_REQUESTS
        self.request_ceiling: int | None = None
        self.caa_cookie: str | None = None
        self.algolia_key: str | None = None
        self.catalog_site: Site | None = None
        self.catalog_request_kind = "directory"
        self.request_counts: dict[str, int] = {}
        self._robots: dict[str, RobotFileParser] = {}
        self._robots_error: str | None = None
        self._reading_robots = False
        self._next_redirect: str | None = None

    def begin_site(self, budget: int = MAX_SITE_REQUESTS) -> None:
        self.site_attempts = 0
        self.site_budget = min(MAX_SWISS_SITE_REQUESTS, max(1, int(budget)))
        self.request_ceiling = None
        self.request_counts.clear()
        self._robots.clear()
        self._robots_error = None

    def _preferred_addresses(self, resolution: Any):
        addresses = super()._preferred_addresses(resolution)
        # Each budgeted dispatch must have a single transport send.
        return addresses[:1] if self.catalog_site else addresses

    def _check_catalog_url(self, url: str, *, timeout: int, delay_seconds: float | None) -> None:
        site = self.catalog_site
        if self.rights_hub and not self._reading_robots:
            if not site and self.rights_site and not _allowed_host(url, self.rights_site):
                raise RuntimeErrorSafe("HTTP destination is outside the approved site skill")
            if (
                self.catalog_request_kind == "attachment"
                or Path(urlsplit(url).path).suffix.lower() in _FILE_SUFFIXES
            ):
                self.rights_hub.acquire(_canonical_url(url), "fetch_file", "save")
            else:
                self.rights_hub.acquire(_canonical_url(url), "save", discover=True)
        if site is None:
            return
        if not (
            _allowed_host(url, site)
            or (
                site.site_id == "conac-mexico"
                and self._next_redirect == url
                and re.fullmatch(
                    r"https://static1\.squarespace\.com/static/694987771d60827a9dbf41de/t/"
                    r"[0-9a-f]{24}/[0-9]+/[^/?]+\.pdf",
                    url,
                    re.I,
                )
            )
            or (self._reading_robots and url == "https://static1.squarespace.com/robots.txt")
        ):
            raise RuntimeErrorSafe("HTTP destination is outside the approved site skill")
        if self._reading_robots:
            return
        if self._robots_error:
            raise _RobotsUnavailable(self._robots_error)
        target = urlsplit(url)
        origin = urlunsplit((target.scheme, target.netloc, "", "", ""))
        if origin not in self._robots:
            robots_url = origin + "/robots.txt"
            policy = RobotFileParser(robots_url)
            self._reading_robots = True
            redirect = self._next_redirect
            try:
                for attempt in range(2):
                    self._next_redirect = None
                    requests_before = self.site_attempts
                    try:
                        raw, _, _ = super()._request(
                            robots_url, timeout=timeout, delay_seconds=delay_seconds
                        )
                    except Exception as exc:
                        if isinstance(exc, RuntimeError) and str(exc).startswith(
                            ("HTTP Error 404 ", "HTTP Error 410 ")
                        ):
                            policy.parse(["User-agent: *", "Allow: /"])
                            break
                        if site.site_id != "iba-brazil" or isinstance(exc, RequestBudgetExceeded):
                            raise
                        ceiling = self.request_ceiling or self.site_budget
                        if attempt == 0 and requests_before < self.site_attempts < ceiling:
                            continue
                        self._robots_error = f"{robots_url}: {type(exc).__name__}: {exc}"
                        raise _RobotsUnavailable(self._robots_error) from exc
                    policy.parse(raw.decode("utf-8", errors="replace").splitlines())
                    break
            finally:
                self._reading_robots = False
                self._next_redirect = redirect
            self._robots[origin] = policy
        if not self._robots[origin].can_fetch(self.user_agent, url):
            raise RuntimeErrorSafe(f"publisher robots.txt disallows {url}")

    def _redirect_target(self, url: str, status: int, headers: dict[str, str]) -> str | None:
        target = super()._redirect_target(url, status, headers)
        if target and self.rights_hub and not self._reading_robots:
            origin = self.rights_hub.entry(_canonical_url(url))
            if origin and _canonical_url(target) != _canonical_url(url):
                destination = self.rights_hub.entry(_canonical_url(target))
                check_redirect(origin, destination)
        # Identify external references before resolving even the first external host.
        if (
            target
            and self.catalog_site
            and self.catalog_site.site_id == "aaa"
            and self.catalog_request_kind == "article"
            and not self._reading_robots
            and urlsplit(target).scheme in {"http", "https"}
            and urlsplit(target).hostname
            and not _allowed_host(target, self.catalog_site)
        ):
            raise _ExternalReference(target)
        self._next_redirect = target
        return target

    def _account_http(self, url: str) -> None:
        if self.site_attempts >= (
            self.site_budget if self.request_ceiling is None else self.request_ceiling
        ):
            raise RequestBudgetExceeded("site HTTP request budget reached before the next request")
        self.site_attempts += 1
        kind = (
            "robots"
            if self._reading_robots
            else "redirect"
            if self._next_redirect == url
            else self.catalog_request_kind
        )
        self._next_redirect = None
        self.request_counts[kind] = self.request_counts.get(kind, 0) + 1

    def _open_pinned_http(
        self, url: str, resolution: Any, *, timeout: int, delay_seconds: float | None
    ):
        self._check_catalog_url(url, timeout=timeout, delay_seconds=delay_seconds)
        self._account_http(url)
        return super()._open_pinned_http(
            url, resolution, timeout=timeout, delay_seconds=delay_seconds
        )

    def _request_post(
        self, url: str, body: bytes, headers: dict[str, str], *, timeout: int, delay_seconds: float
    ) -> tuple[bytes, dict[str, str], str]:
        """POST through the crawler's DNS validation, pinning, and host pacing."""
        self._check_catalog_url(url, timeout=timeout, delay_seconds=delay_seconds)
        self._account_http(url)
        resolution = resolve_safe_http_url(url)
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        host_header = resolution.host
        if (scheme == "http" and port != 80) or (scheme == "https" and port != 443):
            host_header = f"{host_header}:{port}"
        last_error: Exception | None = None
        for address in self._preferred_addresses(resolution):
            conn = http.client.HTTPConnection(resolution.host, port=port, timeout=timeout)
            try:
                self._pace_request(url, delay_seconds)
                sock = socket.create_connection((str(address), port), timeout=timeout)
                if scheme == "https":
                    sock = ssl.create_default_context().wrap_socket(
                        sock, server_hostname=resolution.host
                    )
                conn.sock = sock
                request_headers = {"User-Agent": self.user_agent, "Host": host_header, **headers}
                conn.request("POST", target, body=body, headers=request_headers)
                response = conn.getresponse()
                status = int(response.status)
                response_headers = {
                    str(key).lower(): str(value) for key, value in response.getheaders()
                }
                if status in {301, 302, 303, 307, 308}:
                    raise RuntimeErrorSafe(
                        "POST endpoint redirected; refusing to forward form data"
                    )
                self._raise_for_status(url, status)
                return response.read(), response_headers, url
            except Exception as exc:
                conn.close()
                last_error = exc
        if last_error:
            raise last_error
        raise RuntimeErrorSafe("no validated address was available for the POST endpoint")


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.base_href: str | None = None
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "base" and self.base_href is None:
            self.base_href = next((value or "" for key, value in attrs if key == "href"), None)
        elif tag == "a":
            self._href = next(
                (value for key, value in attrs if key.lower() == "href" and value), None
            )
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href:
            label = " ".join(" ".join(self._text).split())[:240]
            self.links.append((self._href, label))
            self._href, self._text = None, []


class _SoaAiReportsParser(_LinkParser):
    """Keep the directory's year/month alongside each report link."""

    def __init__(self) -> None:
        super().__init__()
        self.report_links: list[tuple[str, str, str]] = []
        self._year = ""
        self._main = False
        self._report_list = False
        self._heading = False
        self._heading_text: list[str] = []
        self._li_start: int | None = None
        self._month = ""
        self._strong = False
        self._strong_text: list[str] = []
        self._seen: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if tag == "main":
            self._main = True
        elif tag == "h3" and self._main:
            self._heading, self._heading_text = True, []
        elif tag == "ul" and self._main and "no_bullet" in (dict(attrs).get("class") or "").split():
            self._report_list = True
        elif tag == "li" and self._report_list and self._year:
            self._li_start, self._month = len(self.links), ""
        elif tag in {"strong", "b"} and self._li_start is not None:
            self._strong, self._strong_text = True, []

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self._heading:
            self._heading_text.append(data)
        if self._strong:
            self._strong_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        super().handle_endtag(tag)
        if tag == "h3":
            year = "".join(self._heading_text).strip()
            self._year = year if re.fullmatch(r"20\d{2}", year) else ""
            self._heading = False
        elif tag in {"strong", "b"} and self._strong:
            month = " ".join("".join(self._strong_text).split()).casefold()
            if month in _SOA_REPORT_MONTHS:
                self._month = _SOA_REPORT_MONTHS[month]
            self._strong = False
        elif tag == "li" and self._li_start is not None:
            if len(self.links) > self._li_start:
                href, title = self.links[self._li_start]
                if href not in self._seen and title:
                    self.report_links.append(
                        (href, title, self._year + (f"-{self._month}" if self._month else ""))
                    )
                    self._seen.add(href)
            self._li_start = None
        elif tag == "ul" and self._report_list:
            self._report_list = False
        elif tag == "main":
            self._main = False
            self._year = ""


_SOA_REPORT_MONTHS = {
    month.casefold(): f"{index:02d}"
    for index, month in enumerate(
        (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        1,
    )
}


class _PortalLinkParser(HTMLParser):
    """Collect entry links from semantic main/article content, not shared navigation."""

    _PAGINATION_CLASSES = {
        "load-more",
        "loadmore",
        "more-results",
        "next",
        "next-page",
        "page-nav",
        "page-navigation",
        "page-numbers",
        "pager",
        "pagination",
        "pagination-container",
        "previous",
        "prev",
        "show-more",
        "showmore",
    }
    _PAGINATION_LABELS = {
        "next",
        "next page",
        "older",
        "load more",
        "load more results",
        "show more",
        "show more results",
        "more results",
        "previous",
        "previous page",
        "pagination",
        "page navigation",
        "下一页",
        "下页",
        "加载更多",
        "查看更多",
        "›",
        "»",
        ">",
        "→",
    }

    def __init__(self, *, resource_sections: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.resource_sections = resource_sections
        self.links: list[tuple[str, str]] = []
        self.section_found = False
        self.section_depth = 0
        self._section_stack: list[str] = []
        self._excluded_container_stack: list[str] = []
        self._pagination_container_stack: list[str] = []
        self.pagination = False
        self._href: str | None = None
        self._text: list[str] = []
        self._next = False
        self._button_depth = 0
        self._button_text: list[str] = []

    @classmethod
    def _pagination_signal(cls, values: dict[str, str], label: str = "") -> bool:
        classes = {token.replace("_", "-") for token in values.get("class", "").casefold().split()}
        rel = set(values.get("rel", "").casefold().split())
        aria = " ".join(values.get("aria-label", "").casefold().split())
        visible = " ".join(label.casefold().split())
        class_signal = bool(
            classes & cls._PAGINATION_CLASSES
            or any(
                token.startswith(
                    (
                        "pagination-",
                        "pager-",
                        "page-nav-",
                        "page-navigation-",
                        "load-more-",
                        "show-more-",
                        "next-page-",
                        "prev-page-",
                        "previous-page-",
                    )
                )
                for token in classes
            )
        )
        return bool(
            class_signal
            or rel & {"next", "prev", "previous"}
            or aria in cls._PAGINATION_LABELS
            or any(
                phrase in aria for phrase in ("next page", "load more", "show more", "pagination")
            )
            or visible in cls._PAGINATION_LABELS
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        tag_name = tag.lower()
        signal = self._pagination_signal(values)
        if signal:
            self.pagination = True
            if tag_name not in {"a", "button", "link"}:
                self._pagination_container_stack.append(tag_name)
        if (not self.resource_sections and tag_name in {"main", "article"}) or (
            self.resource_sections
            and tag_name == "section"
            and "nextsteps-block" in values.get("class", "").split()
        ):
            self.section_found = True
            self._section_stack.append(tag_name)
            self.section_depth += 1
        if tag_name in {"nav", "footer"} and self.section_depth:
            self._excluded_container_stack.append(tag_name)
        if tag_name == "button":
            if self._button_depth == 0:
                self._button_text = []
            self._button_depth += 1
        if tag_name == "a":
            self._href = values.get("href") or None
            self._text = []
            self._next = signal

    def handle_data(self, data: str) -> None:
        if self._href:
            self._text.append(data)
        if self._button_depth:
            self._button_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_name = tag.lower()
        if tag_name == "button" and self._button_depth:
            self._button_depth -= 1
            if self._button_depth == 0:
                if self._pagination_signal({}, " ".join(self._button_text)):
                    self.pagination = True
                self._button_text = []
        if tag_name == "a" and self._href:
            label = " ".join(" ".join(self._text).split())[:500]
            is_pagination_control = (
                self._next
                or bool(self._pagination_container_stack)
                or self._pagination_signal({}, label)
            )
            self.pagination = self.pagination or is_pagination_control
            if self.section_depth:
                if not is_pagination_control and not self._excluded_container_stack:
                    self.links.append((self._href, label))
            self._href, self._text, self._next = None, [], False
        if tag_name in self._section_stack:
            del self._section_stack[
                len(self._section_stack) - 1 - self._section_stack[::-1].index(tag_name) :
            ]
            self.section_depth = len(self._section_stack)
        if tag_name in self._excluded_container_stack:
            del self._excluded_container_stack[
                len(self._excluded_container_stack)
                - 1
                - self._excluded_container_stack[::-1].index(tag_name) :
            ]
        if tag_name in self._pagination_container_stack:
            del self._pagination_container_stack[
                len(self._pagination_container_stack)
                - 1
                - self._pagination_container_stack[::-1].index(tag_name) :
            ]


def _source_portal_observation(
    portal: Any,
    page_url: str,
    body: bytes,
    captured_at: dt.datetime,
) -> dict[str, Any]:
    site = SITES[portal.extraction_source_id]
    entries: dict[str, str] = {}
    resource_entries: set[tuple[str, str]] = set()
    ai_resources = portal.portal_key == "soa-artificial-intelligence" and page_url == portal.url
    capture_scope = portal.scope_key
    if site.site_id == "sia-italy":
        # FAC uses legacy table markup without <main>. Keep each directory's
        # baseline separate even though both are shown on one public card.
        scope = next((s for s in SITE_SKILLS[site.site_id][1] if s.url == page_url), None)
        next_pages = []
        if scope:
            capture_scope = scope_key(scope)
            rows, next_pages = parse_catalog_page(scope, page_url, body, {}, _canonical_url)
            entries = {row["url"]: row["title"] or row["url"] for row in rows}
        complete = bool(entries) and len(entries) <= 2000 and not next_pages
    else:
        parser = _PortalLinkParser(
            resource_sections=portal.portal_key == "soa-artificial-intelligence"
        )
        parser.feed(body.decode("utf-8", errors="replace"))
        for href, label in parser.links:
            candidate = _canonical_http_link(page_url, href)
            if (
                not candidate
                or candidate == page_url
                or not label.strip()
                or (
                    not ai_resources
                    and (
                        not _allowed_host(candidate, site)
                        or not _allowed_path(candidate, site)
                        or not _site_candidate_allowed(site, candidate, label)
                        or not (
                            _looks_site_document(candidate, label, site)
                            or _relevant_page(candidate, label, site)
                        )
                    )
                )
            ):
                continue
            if ai_resources:
                resource_entries.add((candidate, label.strip()))
            else:
                entries[candidate] = label.strip()
            if len(resource_entries if ai_resources else entries) > 2000:
                break
        complete = (
            parser.section_found
            and parser.section_depth == 0
            and bool(resource_entries if ai_resources else entries)
            and not parser.pagination
            and len(resource_entries if ai_resources else entries) <= 2000
        )
    return {
        "portal_key": portal.portal_key,
        "page_url": page_url,
        "scope_key": capture_scope,
        "captured_at": captured_at.isoformat(),
        "acquired_on": captured_at.date().isoformat(),
        "page_sha256": hashlib.sha256(body).hexdigest(),
        "entries": [
            {"url": url, "title": title}
            for url, title in sorted(resource_entries if ai_resources else entries.items())[:2000]
        ],
        "complete": complete,
    }


def _load_flow_module():
    spec = importlib.util.spec_from_file_location("local_actuarial_flow", FLOW_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeErrorSafe("the v2 local-flow receipt contract is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        for delay in (0.05, 0.1, 0.2, 0.4, None):
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                if delay is None or getattr(exc, "winerror", None) not in {5, 32}:
                    raise
                time.sleep(delay)
    finally:
        temp.unlink(missing_ok=True)


@contextlib.contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        try:
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except ImportError:
            fcntl = importlib.import_module("fcntl")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeErrorSafe("another local collection run holds the runtime lock") from exc
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def _ifoa_replacement_url(url: str) -> str:
    scheme, _, address = url.partition("://")
    bare_address = address.removeprefix("www.")
    if scheme in {"http", "https"} and bare_address.startswith(_IFOA_LEGACY_DOCUMENT_PREFIX):
        return f"https://www.{bare_address}"
    return _IFOA_LINK_REPLACEMENTS.get(url, url)


def _canonical_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise RuntimeErrorSafe("discovered URL is not a safe HTTP(S) URL")
    host = canonical_collection_host(parsed.hostname)
    port = parsed.port
    netloc = (
        host
        if not port
        or (parsed.scheme == "https" and port == 443)
        or (parsed.scheme == "http" and port == 80)
        else f"{host}:{port}"
    )
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    canonical = urlunsplit(
        (parsed.scheme.lower(), netloc, re.sub(r"/{2,}", "/", parsed.path or "/"), query, "")
    )
    return _ifoa_replacement_url(canonical)


def _allowed_host(url: str, site: Site) -> bool:
    hostname = (urlsplit(url).hostname or "").lower().rstrip(".")
    if site.site_id == "iaba" and hostname == "cdn.ymaws.com":
        return url == "https://cdn.ymaws.com/robots.txt" or bool(re.search(IABA_FILES, url, re.I))
    if site.site_id == "eaa" and hostname == "actuview.com":
        return url in {
            "https://actuview.com/events/165",
            "https://actuview.com/events/165/",
            "https://actuview.com/robots.txt",
        }
    if site.site_id == "australia" and hostname in {"content.actuaries.asn.au", ALGOLIA_HOST}:
        return True
    return any(hostname == allowed or hostname.endswith("." + allowed) for allowed in site.hosts)


def _is_conac_pdf_redirect(site_id: str | None, source_url: str, final_url: str, kind: str) -> bool:
    if site_id != "conac-mexico" or kind != "pdf":
        return False
    source, destination = urlsplit(source_url), urlsplit(final_url)
    return (
        source.scheme == destination.scheme == "https"
        and source.netloc in {"www.conacmexico.org.mx", "conacmexico.org.mx"}
        and source.path.startswith("/s/")
        and source.path.lower().endswith(".pdf")
        and destination.netloc.lower() == "static1.squarespace.com"
        and re.fullmatch(
            r"/static/694987771d60827a9dbf41de/t/[0-9a-f]{24}/[0-9]+/[^/]+\.pdf",
            destination.path,
            re.IGNORECASE,
        )
        is not None
    )


def _looks_document(url: str, label: str = "") -> bool:
    path = urlsplit(url).path.lower()
    return Path(path).suffix in _FILE_SUFFIXES or any(
        token in path
        for token in (
            "/document/download",
            "/download/",
            "/app/uploads/",
            "/globalassets/",
            "/docs/",
            "/re/pdf/",
            "/re/files/",
        )
    )


def _looks_site_document(url: str, label: str, site: Site) -> bool:
    path = urlsplit(url).path.lower()
    if any(token in path for token in ("/private-files/", "/member-only/")):
        return False
    if _looks_document(url, label):
        return True
    parsed = urlsplit(url)
    if site.site_id in {"cia-ica", "cia-research-publications"}:
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        return (
            parsed.path.lower() == "/app/themes/wicket/custom/dl_file.php"
            and bool(query.get("p"))
            and bool(query.get("fid"))
        )
    if site.site_id == "france" and parsed.path.lower() == "/global/gene/link.php":
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        try:
            document_id = int(query.get("doc_id") or 0)
        except (TypeError, ValueError):
            return False
        return document_id > 1 and query.get("fg") == "1"
    return False


def _canonical_http_link(base_url: str, href: str) -> str | None:
    try:
        candidate = urljoin(base_url, html.unescape(href).strip())
        if urlsplit(candidate).scheme.lower() not in {"http", "https"}:
            return None
        return _canonical_url(candidate)
    except (RuntimeErrorSafe, ValueError):
        return None


def _relevant_page(url: str, label: str, site: Site) -> bool:
    probe = f"{url} {label}".lower()
    parsed = urlsplit(url)
    if site.site_id == "cia-ica" and parsed.path.lower().startswith("/news/"):
        return True
    if (
        site.site_id == "cca"
        and (parsed.hostname or "").lower() == "my.ccactuaries.org"
        and parsed.path.lower() == "/security/sign-in"
    ):
        return False
    if any(token in probe for token in _EXCLUDE_HINTS):
        return False
    if site.site_id == "france" and re.search(
        r"mémoire|memoire|présentation|presentation|conférences|conferences|congrès|congres|actuariat",
        probe,
        re.I,
    ):
        return not bool(re.search(r"inscription|agenda général|événementiel", probe, re.I))
    return any(token in probe for token in site.page_hints)


def _initial_frontier(site: Site) -> list[dict[str, Any]]:
    if site.site_id == "caa":
        news = [
            {
                "url": "https://www.e-caa.org.cn/systemNews/getNewsInfo/index?newsType="
                + str(news_type),
                "kind": "json_post",
                "news_type": news_type,
                "page": 1,
                "page_size": 50,
                "referrer": "https://www.e-caa.org.cn/",
            }
            for news_type in (12, 13, 20, 21, 22, 25)
        ]
        datatype_parents = (
            "40284c814d8f8966014d8f8966c00000",
            "40284c814d8f8966014d8f89a5b70001",
            "40284c814d8f835b014d8f87b6030003",
        )
        return news + [
            {
                "url": "https://www.e-caa.org.cn/uploadDataType/getDataTypeByParent",
                "kind": "caa_children",
                "parent_id": parent_id,
                "referrer": "https://www.e-caa.org.cn/",
            }
            for parent_id in datatype_parents
        ]
    if site.site_id in {"cia-ica", "cia-research-publications"}:
        rest_url = "https://www.cia-ica.ca/wp-json/wp/v2/publication?per_page=100&page=1&_fields=id,slug,link,title,content,acf,publication-category,publication-type,publication-topic"
        page_url = "https://www.cia-ica.ca/publications/"
        result = [
            {"url": page_url, "kind": "page", "depth": 0, "referrer": page_url},
            {"url": rest_url, "kind": "json_rest", "page": 1, "referrer": page_url},
        ]
        if site.site_id == "cia-ica":
            result.append(
                {
                    "url": "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date",
                    "kind": "json_rest",
                    "page": 1,
                    "collection": "news",
                    "referrer": "https://www.cia-ica.ca/news/",
                }
            )
        return result
    if site.site_id == "iba-brazil":
        return [
            {
                "url": "https://atuarios.org.br/wp-json/wp/v2/posts?per_page=100&page=1&_fields=id,slug,link,title,content,acf,categories,tags",
                "kind": "json_rest",
                "page": 1,
                "referrer": site.seeds[0],
            }
        ]
    if site.site_id == "australia":
        rows = [{"url": seed, "kind": "page", "depth": 0, "referrer": seed} for seed in site.seeds]
        rows.append(
            {
                "url": "https://www.actuaries.asn.au/",
                "kind": "algolia_bootstrap",
                "depth": 0,
                "referrer": "https://www.actuaries.asn.au/",
            }
        )
        return rows
    return [
        {
            "url": seed,
            "kind": (
                "sitemap"
                if "sitemap" in seed.lower()
                else "document"
                if _looks_document(seed)
                else "page"
            ),
            "depth": 0,
            "referrer": seed,
        }
        for seed in site.seeds
    ]


_SITE_EXCLUDE = {
    "iaa": re.compile(
        r"membership|election|meeting|award|event|newsletter|recruit|vacan|press-release|/news/|"
        r"org[_\s-]*chart|organizational[_\s-]*chart|organization[_\s-]*chart",
        re.I,
    ),
    "soa": re.compile(
        r"education|exam|curriculum|candidate|event|newsletter|governance|/link/[0-9a-f]{8,}", re.I
    ),
    "soa-ai-topic-landing": re.compile(
        r"education|exam|curriculum|candidate|event|/link/[0-9a-f]{8,}", re.I
    ),
    "soa-ai-bulletin-focused": re.compile(r"newsletter|exam|candidate|/link/[0-9a-f]{8,}", re.I),
    "cas": re.compile(
        r"admission|exam|membership|continuing-education|professional-education|/admin/|/user/",
        re.I,
    ),
    "aaa": re.compile(r"publication-issue|event|biography|glossary|newsletter|/wp-admin/", re.I),
    "cia-ica": re.compile(
        r"/private-files/|members[_-]?only|newsletter|exam|syllab|governance|admin", re.I
    ),
    "cia-research-publications": re.compile(
        r"/private-files/|members[_-]?only|newsletter|exam|syllab|governance|admin", re.I
    ),
    "cca": re.compile(r"license-fee|pension|asop-checklist|member-admin|/account/", re.I),
    "aae": re.compile(r"event|board|agenda|minutes|training|newsletter", re.I),
    "ifoa-uk": re.compile(
        r"exam|qualification|event|press-release|/news/|membership|governance|vacan", re.I
    ),
    "france": re.compile(r"event|agenda|news|training|membership|admin|member-only", re.I),
    "dav": re.compile(r"event|newsroom|exam|training|regularity|/admin/", re.I),
    "iba-brazil": re.compile(
        r"^/(?:eventos?|team|author|category|tag|blog)(?:/|$)|exame|admiss[aã]o|curso|congresso|elei[cç][aã]o|recrut|vaga|inscri",
        re.I,
    ),
    "aict": re.compile(r"/re/|/memberconf/|/member/|/board/|login", re.I),
    "swiss-association-of-actuaries": re.compile(
        r"mitglieder|mitgliedschaft|statuten|impressum|newsletter|account|register", re.I
    ),
    "australia": re.compile(
        r"consultation|professional-standard|media-release|newsletter|podcast|webinar|presentation-slide|video",
        re.I,
    ),
    "italy": re.compile(
        r"assembl|elezion|training|concorso|job|recruit|member-register|event|trasparenza", re.I
    ),
    "spain": re.compile(
        r"assemble|election|statute|conduct|CPD|training|job|news|event|member", re.I
    ),
    "iai": re.compile(
        r"advert|vacan|recruit|tender|\brfp\b|announcement|notice|member-admin", re.I
    ),
    "iaj": re.compile(r"collection|exam|directory|person|CERA", re.I),
    "institute-of-actuaries-of": re.compile(
        r"general-meeting|board|executive|member|about|application", re.I
    ),
    "caa": re.compile(r"exam|recruit|job|member-notice|meeting|education|admin", re.I),
    "ashk": re.compile(
        r"AGM|general-meeting|council|governance|minutes|membership|training|event|career|admin",
        re.I,
    ),
    "assa": re.compile(r"newsletter|brochure|annual-report|member|admin", re.I),
    "ama": re.compile(
        r"event|agenda|webinar|training|statute|governance|member|private|/fr/", re.I
    ),
    "task": re.compile(r"newsletter|brochure|apprenticeship|admin", re.I),
    "aca-colombia": re.compile(
        r"statute|conduct|membership|form|exam|syllabus|course|governance", re.I
    ),
    "conac-mexico": re.compile(
        r"assembly|governance|statute|ethic|exam|certification|education|event|award|fee", re.I
    ),
}


def _allowed_path(url: str, site: Site) -> bool:
    path = urlsplit(url).path
    if site.site_id == "ifoa-uk" and url == _IFOA_RETIRED_DISCUSSION:
        return False
    if site.site_id == "aict" and path.lower().startswith(("/re/", "/tmp/")):
        # AICT explicitly disallows its entire public-document directory in robots.txt.
        return False
    rule = _SITE_EXCLUDE.get(site.site_id)
    return not (rule and rule.search(url))


def _site_candidate_allowed(
    site: Site, url: str, title: str = "", metadata: dict[str, Any] | None = None
) -> bool:
    if not _allowed_path(url, site):
        return False
    if (
        site.site_id == "iaa"
        and Path(urlsplit(url).path).name.casefold() in _IAA_ADMIN_DOCUMENT_NAMES
    ):
        return False
    probe = f"{url} {title}"
    rule = _SITE_EXCLUDE.get(site.site_id)
    if rule and rule.search(probe):
        return False
    if site.site_id == "iaa" and re.search(r"governance", probe, re.I):
        path = urlsplit(url).path.lower()
        ai_research_title = re.search(
            r"\b(?:ai|artificial intelligence)\b", title, re.I
        ) and re.search(r"framework|research|paper|study|report", title, re.I)
        if not path.startswith("/paper/") or not ai_research_title:
            return False
    if site.site_id == "swiss-association-of-actuaries":
        if metadata and metadata.get("category_id") in {5, 6}:
            return False
        category_id = (metadata or {}).get("category_id")
        if category_id == 11:
            return bool(
                re.search(
                    r"AI|KI|IA|machine learning|data science|neural|actuar|research|pricing",
                    title,
                    re.I,
                )
            )
        if category_id == 8:
            return bool(
                re.search(
                    r"AI|KI|IA|machine learning|data science|neural|actuar|research|pricing",
                    title,
                    re.I,
                )
            )
    if site.site_id == "australia" and metadata is not None and "contentTypes" in metadata:
        content_types = metadata.get("contentTypes") or []
        return any(kind in content_types for kind in AUSTRALIA_RESEARCH_TYPES)
    return True


def _site_document_relevant(
    site: Site, url: str, title: str, referrer: str, metadata: dict[str, Any] | None = None
) -> bool:
    metadata = metadata or {}
    if metadata.get("operator_exact_url"):
        return True
    if site.site_id == "australia":
        return _site_candidate_allowed(site, url, title, metadata)
    evidence = " ".join(
        [url, title, referrer, *(str(value) for value in metadata.values())]
    ).lower()
    if _site_candidate_allowed(site, url, title, metadata) is False:
        return False
    return (
        _relevant_page(url, title, site)
        or _relevant_page(referrer, title, site)
        or bool(
            re.search(
                r"research|publication|report|paper|study|technical|standard|guideline|journal|document|bulletin|analysis|actuar|data.science|machine.learning|人工智能|研究|精算|论文|標準|标准|報告|报告|技術|技术",
                evidence,
                re.I,
            )
        )
    )


def _queue_identity(item: dict[str, Any]) -> str:
    if (
        item.get("collection") == "news"
        and item.get("poll_id") is not None
        and item.get("page", 1) == 1
    ):
        return f"{item.get('url')}|news-poll|{item.get('poll_id')}"
    if item.get("kind") == "algolia":
        return f"{item.get('url')}|{item.get('content_type')}|{item.get('page')}"
    if item.get("kind") == "json_post":
        return f"{item.get('url')}|{item.get('news_type')}|{item.get('page')}"
    if item.get("kind") == "caa_children":
        return f"{item.get('url')}|children|{item.get('parent_id')}"
    if item.get("kind") == "caa_shared":
        return f"{item.get('url')}|shared|{item.get('parent_id')}|{item.get('page')}"
    return _ifoa_replacement_url(str(item.get("url") or ""))


_DOCUMENT_PRIORITY_SITES = {
    "cia-ica",
    "cia-research-publications",
    "cca",
    "france",
}


def _prioritize_pending_documents(
    site: Site,
    queue: list[dict[str, Any]],
    cursor: int,
    *,
    catalog_retry: dict[str, Any] | None = None,
) -> None:
    """Stable-partition the unconsumed queue suffix for audited sources only."""
    if cursor < 0 or cursor >= len(queue):
        return
    if any((item.get("discovery_metadata") or {}).get("catalog_lane") for item in queue[cursor:]):
        queue[cursor:] = sorted(
            queue[cursor:],
            key=lambda item: (
                (item.get("discovery_metadata") or {}).get("catalog_lane") != "changed",
                not item.get("budget_request_floor"),
                not (item.get("discovery_metadata") or {}).get("catalog_primary_body"),
                not (item.get("discovery_metadata") or {}).get("catalog_page_download")
                or bool(item.get("attempts")),
                not (item.get("discovery_metadata") or {}).get("catalog_revalidation_date"),
                item is not catalog_retry,
                _catalog_work_lane(item) == "changed" and item.get("kind") == "document",
            ),
        )
        return
    if site.site_id not in _DOCUMENT_PRIORITY_SITES:
        return

    def priority(item: dict[str, Any]) -> int:
        if not isinstance(item, dict):
            return 1
        if item.get("source_portal_key"):
            return -2
        if (
            site.site_id == "cia-ica"
            and item.get("collection") == "news"
            and item.get("page", 1) == 1
        ):
            return -3
        if site.site_id == "cia-ica" and (
            item.get("collection") == "news"
            or (item.get("discovery_metadata") or {}).get("cia_news")
            or urlsplit(str(item.get("url") or "")).path.lower().startswith("/news/")
        ):
            return -1
        if site.site_id == "france" and item.get("frontier_priority") == "france_memoirs_v2":
            return -1
        if item.get("kind") != "document":
            return 1
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        referrer = str(item.get("referrer") or "")
        metadata = item.get("discovery_metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        try:
            path = urlsplit(url).path.lower()
            if any(token in path for token in ("/private-files/", "/member-only/")):
                return 1
            public = (
                _allowed_host(url, site)
                and _allowed_path(url, site)
                and _looks_site_document(url, title, site)
                and _site_candidate_allowed(site, url, title, metadata)
                and _site_document_relevant(site, url, title, referrer, metadata)
            )
        except (RuntimeErrorSafe, ValueError):
            public = False
        return 0 if public else 1

    queue[cursor:] = sorted(queue[cursor:], key=priority)


def _frontier_repair_items(site: Site) -> tuple[set[str], list[dict[str, Any]]]:
    if site.site_id in {"cia-ica", "cia-research-publications"}:
        page = "https://www.cia-ica.ca/publications/"
        additions = [{"url": page, "kind": "page", "depth": 0, "referrer": page}]
        if site.site_id == "cia-ica":
            news_page = "https://www.cia-ica.ca/news/"
            additions.append(
                {
                    "url": "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date",
                    "kind": "json_rest",
                    "page": 1,
                    "collection": "news",
                    "referrer": news_page,
                }
            )
        return set(), additions
    if site.site_id == "cca":
        old = {
            "https://www.ccactuaries.org/papers",
            "https://www.ccactuaries.org/technical-resource-library-main",
        }
        replacements = (
            "https://www.ccactuaries.org/professional-resources/papers",
            "https://www.ccactuaries.org/professional-resources/technical-resource-library-main",
        )
        return old, [
            {"url": url, "kind": "page", "depth": 0, "referrer": url} for url in replacements
        ]
    if site.site_id == "soa":
        return {"https://www.soa.org/research/soa-research/"}, []
    if site.site_id == "france":
        obsolete = {
            "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=1&fg=1",
            "https://www.institutdesactuaires.com/se-documenter/memoire-d-actuariat-38",
            "https://www.institutdesactuaires.com/se-documenter/memoires-38",
        }
        memoir_listing, presentations_listing = site.seeds
        return obsolete, [
            {
                "url": memoir_listing,
                "kind": "page",
                "depth": 0,
                "referrer": memoir_listing,
                "frontier_priority": "france_memoirs_v2",
            },
            {
                "url": presentations_listing,
                "kind": "page",
                "depth": 0,
                "referrer": presentations_listing,
            },
        ]
    return set(), []


def _repair_saved_frontier(site: Site, site_state: dict[str, Any]) -> None:
    """Patch only the observed obsolete seeds in persisted source frontiers."""
    marker_version = "v2" if site.site_id in {"france", "soa"} else "v1"
    marker = f"frontier_repair_{site.site_id}_{marker_version}"
    if site_state.get(marker):
        return
    queue = list(site_state.get("queue") or [])
    retry_queue = list(site_state.get("retry_queue") or [])
    cursor = min(max(0, int(site_state.get("cursor") or 0)), len(queue))
    visited = set(site_state.get("visited") or [])
    obsolete, replacements = _frontier_repair_items(site)
    obsolete_keys = set()
    for value in obsolete:
        try:
            obsolete_keys.add(_canonical_url(value))
        except RuntimeErrorSafe:
            continue

    kept: list[dict[str, Any]] = []
    removed_before_cursor = 0
    for index, row in enumerate(queue):
        if not isinstance(row, dict):
            if index < cursor:
                removed_before_cursor += 1
            continue
        raw_url = str(row.get("url") or "")
        try:
            scheme = urlsplit(raw_url).scheme.lower()
        except ValueError:
            scheme = ""
        try:
            canonical = _canonical_url(raw_url) if scheme in {"http", "https"} else None
        except (RuntimeErrorSafe, ValueError):
            canonical = None
        if canonical is None or canonical in obsolete_keys:
            if index < cursor:
                removed_before_cursor += 1
            continue
        kept.append(row)
    queue = kept
    cursor = max(0, cursor - removed_before_cursor)

    kept_retries = []
    for row in retry_queue:
        if not isinstance(row, dict):
            continue
        raw_url = str(row.get("url") or "")
        try:
            scheme = urlsplit(raw_url).scheme.lower()
        except ValueError:
            scheme = ""
        if scheme not in {"http", "https"}:
            continue
        try:
            if _canonical_url(raw_url) in obsolete_keys:
                continue
        except (RuntimeErrorSafe, ValueError):
            continue
        kept_retries.append(row)

    if site.site_id == "france":
        memoir_listing = site.seeds[0]
        memoir_identity = _queue_identity({"url": memoir_listing, "kind": "page"})
        if memoir_identity not in visited:
            for row in [*queue[cursor:], *kept_retries]:
                if isinstance(row, dict) and _queue_identity(row) == memoir_identity:
                    row["kind"] = "page"
                    row["depth"] = 0
                    row["frontier_priority"] = "france_memoirs_v2"

    existing = {
        _queue_identity(row) for row in [*queue, *kept_retries] if isinstance(row, dict)
    } | visited
    insertions = [row for row in replacements if _queue_identity(row) not in existing]
    if insertions:
        queue[cursor:cursor] = insertions
    site_state["queue"] = queue
    site_state["cursor"] = cursor
    site_state["retry_queue"] = kept_retries
    site_state[marker] = True


def _enqueue_url(
    site: Site,
    queue: list[dict[str, Any]],
    queued: set[str],
    url: str,
    *,
    title: str,
    referrer: str,
    metadata: dict[str, Any] | None = None,
    kind: str | None = None,
) -> None:
    candidate = _canonical_http_link(referrer, url)
    if candidate is None:
        return
    metadata = metadata or {}
    document = kind == "document" or (kind is None and _looks_site_document(candidate, title, site))
    if not _allowed_host(candidate, site) or not _site_candidate_allowed(
        site, candidate, title, metadata
    ):
        return
    if document and not _site_document_relevant(site, candidate, title, referrer, metadata):
        return
    row = {
        "url": candidate,
        "kind": "document" if document else "page",
        "depth": 1,
        "referrer": referrer,
        "title": title,
        "discovery_metadata": metadata,
    }
    identity = _queue_identity(row)
    if identity not in queued:
        queue.append(row)
        queued.add(identity)


def _parse_swiss_embedded_documents(document: str) -> list[dict[str, Any]]:
    match = re.search(r"\"items\"\s*:\s*\[", document)
    if not match:
        return []
    start = document.find("[", match.start())
    try:
        items, _end = json.JSONDecoder().raw_decode(document[start:])
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    output = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        link = str(item.get("downloadLinkDokument") or "").strip()
        category = item.get("documentCategoryId")
        try:
            category_id = int(category)
        except (TypeError, ValueError):
            category_id = None
        metadata = {
            "category_id": category_id,
            "document_detail_id": item.get("documentDetailId"),
            "document_type": item.get("documentType"),
            "language_id": item.get("languageId"),
            "published_hint": item.get("datum"),
        }
        if link and title:
            output.append({"url": link, "title": title, "metadata": metadata})
    return output


def _swiss_document_is_relevant(item: dict[str, Any]) -> bool:
    category = (item.get("metadata") or {}).get("category_id")
    if category in {2, 3, 4, 7, 9}:
        return True
    return category in {8, 11} and bool(
        re.search(
            r"AI|KI|IA|machine learning|data science|neural|actuar|research|pricing|reserving",
            item.get("title", ""),
            re.I,
        )
    )


def _parse_algolia_script(script: str) -> dict[str, str] | None:
    key_match = re.search(
        r"(?:apiKey|searchOnlyApiKey|searchApiKey|api_key)\s*[:=]\s*['\"]([^'\"]{20,})['\"]",
        script,
        re.I,
    )
    app_match = re.search(
        r"(?:appId|applicationId|applicationID)\s*[:=]\s*['\"]([A-Z0-9]{6,})['\"]", script, re.I
    )
    if not key_match or not app_match:
        return None
    index_match = re.search(r"indexName\s*[:=]\s*['\"]([^'\"]+)['\"]", script, re.I)
    index = index_match.group(1) if index_match else "prod_actuaries_search"
    return {"api_key": key_match.group(1), "app_id": app_match.group(1), "index": index}


def _wp_html_links(
    site: Site,
    html_body: str,
    referrer: str,
    queue: list[dict[str, Any]],
    queued: set[str],
    title: str,
) -> None:
    parser = _LinkParser()
    parser.feed(html_body)
    link_base = report_link_base(referrer, parser.base_href)
    for href, label in parser.links:
        candidate = _canonical_http_link(link_base, href)
        if candidate is None:
            continue
        if _looks_site_document(candidate, label, site):
            _enqueue_url(
                site,
                queue,
                queued,
                candidate,
                title=label or title,
                referrer=referrer,
                kind="document",
            )


def _recursive_values(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            yield from _recursive_values(child, str(child_key))
    elif isinstance(value, list):
        for child in value:
            yield from _recursive_values(child, key)
    else:
        yield key.lower(), value


def _wp_item_relevant(site: Site, row: dict[str, Any], title: str, url: str) -> bool:
    if not _site_candidate_allowed(site, url, title):
        return False
    probe = f"{url} {title} " + " ".join(
        str(v) for _, v in _recursive_values(row) if isinstance(v, str)
    )
    if site.site_id in {"cia-ica", "cia-research-publications"}:
        if site.site_id == "cia-ica" and urlsplit(url).path.lower().startswith("/news/"):
            return True
        return bool(
            re.search(
                r"research|publication|study|report|technical|practice|standard|actuar|research|经验|研究|publication",
                probe,
                re.I,
            )
        )
    return bool(
        re.search(
            r"revista|white.?paper|caderno|publica|nota.?t[eé]cnica|estudo.?atuarial|posicionamento|manifesta|parecer|cpa[-_ ]?\d|consulta.?t[eé]cnica|metodologia|actuari|actuarial",
            probe,
            re.I,
        )
    )


def _enqueue_wordpress_results(
    site: Site,
    item: dict[str, Any],
    body: bytes,
    headers: dict[str, str],
    final_url: str,
    queue: list[dict[str, Any]],
    queued: set[str],
) -> None:
    try:
        rows = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("WordPress REST returned invalid JSON") from exc
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        title_value = row.get("title")
        title = str(
            (title_value.get("rendered") if isinstance(title_value, dict) else title_value) or ""
        ).strip()
        if site.site_id == "cia-ica" and item.get("collection") == "news":
            title = html.unescape(title)
        link = str(row.get("link") or "").strip()
        content = row.get("content")
        rendered = (
            str(content.get("rendered") or "") if isinstance(content, dict) else str(content or "")
        )
        if link and _wp_item_relevant(site, row, title, link):
            metadata = {"wp_id": row.get("id")}
            if item.get("collection") == "news":
                metadata["cia_news"] = True
            _enqueue_url(
                site,
                queue,
                queued,
                link,
                title=title,
                referrer=final_url,
                metadata=metadata,
            )
            _wp_html_links(site, rendered, link, queue, queued, title)
            for key, value in _recursive_values(row):
                if isinstance(value, str) and (
                    "/app/uploads/" in value
                    or "/wp-content/uploads/" in value
                    or _looks_document(value)
                ):
                    candidate = urljoin(link, html.unescape(value))
                    _enqueue_url(
                        site, queue, queued, candidate, title=title, referrer=link, kind="document"
                    )
                elif (
                    key in {"file", "attachment", "file_id"}
                    and isinstance(value, int)
                    and value > 0
                ):
                    media_url = f"{urlsplit(link).scheme}://{urlsplit(link).netloc}/wp-json/wp/v2/media/{value}"
                    media_item = {
                        "url": _canonical_url(media_url),
                        "kind": "json_media",
                        "referrer": link,
                        "title": title,
                    }
                    identity = _queue_identity(media_item)
                    if identity not in queued:
                        queue.append(media_item)
                        queued.add(identity)
    try:
        page = int(item.get("page") or 1)
        total_pages = min(int(headers.get("x-wp-totalpages") or 1), 20)
    except (TypeError, ValueError):
        page, total_pages = 1, 1
    if page < total_pages:
        parsed = urlsplit(str(item["url"]))
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["page"] = str(page + 1)
        next_item = {
            **item,
            "url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), "")),
            "page": page + 1,
        }
        identity = _queue_identity(next_item)
        if identity not in queued:
            queue.append(next_item)
            queued.add(identity)


def _enqueue_caa_results(
    site: Site,
    item: dict[str, Any],
    body: bytes,
    final_url: str,
    queue: list[dict[str, Any]],
    queued: set[str],
) -> None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("CAA endpoint returned invalid JSON") from exc
    if item.get("kind") == "caa_children":
        rows = payload if isinstance(payload, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            child_id = row.get("dataTypeId")
            child_name = str(row.get("dataTypeName") or "").strip()
            if not child_id or not re.search(r"论文|规范|标准|研究|学术", child_name):
                continue
            next_item = {
                "url": "https://www.e-caa.org.cn/informationSharing/more",
                "kind": "caa_shared",
                "parent_id": str(child_id),
                "parent_name": child_name,
                "page": 1,
                "page_size": 50,
                "referrer": final_url,
            }
            identity = _queue_identity(next_item)
            if identity not in queued:
                queue.append(next_item)
                queued.add(identity)
        return
    if item.get("kind") == "caa_shared":
        rows = (
            payload
            if isinstance(payload, list)
            else payload.get("rows") or []
            if isinstance(payload, dict)
            else []
        )
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("fileName") or row.get("title") or "").strip()
            document_url = str(row.get("filePath") or row.get("url") or "").strip()
            if (
                not title
                or not document_url
                or not re.search(r"研究|论文|标准|規範|精算|actuar|research|standard", title, re.I)
            ):
                continue
            _enqueue_url(
                site,
                queue,
                queued,
                urljoin("https://www.e-caa.org.cn/", document_url),
                title=title,
                referrer=final_url,
                metadata={
                    "parent_name": item.get("parent_name"),
                    "parent_id": item.get("parent_id"),
                },
                kind="document",
            )
        page = int(item.get("page") or 1)
        if len(rows) >= int(item.get("page_size") or 50) and page < 5:
            next_item = {**item, "page": page + 1}
            identity = _queue_identity(next_item)
            if identity not in queued:
                queue.append(next_item)
                queued.add(identity)
        return
    rows = payload.get("rows") or [] if isinstance(payload, dict) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(
            row.get("informationTitle") or row.get("title") or row.get("informationIntro") or ""
        ).strip()
        url = str(row.get("informationUrl") or row.get("url") or "").strip()
        if not url or not title:
            continue
        metadata = {
            "news_type": item.get("news_type"),
            "date_hint": row.get("auditTime") or row.get("year"),
        }
        if not _site_candidate_allowed(site, urljoin(final_url, url), title, metadata):
            continue
        if not re.search(
            r"研究|经验|论文|标准|规范|实践|精算|数据|report|research|actuar|standard", title, re.I
        ):
            continue
        _enqueue_url(
            site,
            queue,
            queued,
            urljoin(final_url, url),
            title=title,
            referrer=final_url,
            metadata=metadata,
        )
    page = int(item.get("page") or 1)
    size = int(item.get("page_size") or 50)
    total = int(payload.get("records") or 0) if isinstance(payload, dict) else 0
    if page * size < total and page < 20:
        next_item = {**item, "page": page + 1}
        parsed = urlsplit(str(item["url"]))
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["page"] = str(page + 1)
        next_item["url"] = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), "")
        )
        identity = _queue_identity(next_item)
        if identity not in queued:
            queue.append(next_item)
            queued.add(identity)


def _enqueue_australia_results(
    site: Site,
    item: dict[str, Any],
    body: bytes,
    final_url: str,
    queue: list[dict[str, Any]],
    queued: set[str],
) -> None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("Australia Algolia endpoint returned invalid JSON") from exc
    if not isinstance(payload, dict):
        return
    for hit in payload.get("hits") or []:
        if not isinstance(hit, dict):
            continue
        access = hit.get("accessLevel") or []
        if access and "public" not in [str(value).lower() for value in access]:
            continue
        slug = str(hit.get("slug") or "").strip()
        if not slug:
            continue
        url = slug if slug.startswith("http") else urljoin("https://www.actuaries.asn.au/", slug)
        if "content.actuaries.asn.au/resources/" in url and Path(urlsplit(url).path).suffix == "":
            kind = "document"
        else:
            kind = None
        content_types = hit.get("contentTypes") or []
        content_types = [
            str(value[-1] if isinstance(value, list) and value else value)
            for value in content_types
        ]
        metadata = {
            "contentTypes": content_types,
            "practiceAreas": hit.get("practiceAreas") or [],
            "year": hit.get("year"),
            "ai_hint": bool(
                re.search(
                    r"artificial intelligence|machine learning|data science|AI",
                    str(hit.get("name") or ""),
                    re.I,
                )
            ),
        }
        if not _site_candidate_allowed(site, url, str(hit.get("name") or ""), metadata):
            continue
        _enqueue_url(
            site,
            queue,
            queued,
            url,
            title=str(hit.get("name") or Path(urlsplit(url).path).name),
            referrer=final_url,
            metadata=metadata,
            kind=kind,
        )
    page = int(item.get("page") or 0)
    total_pages = min(int(payload.get("nbPages") or 1), 10)
    if page + 1 < total_pages:
        next_item = {**item, "page": page + 1}
        identity = _queue_identity(next_item)
        if identity not in queued:
            queue.append(next_item)
            queued.add(identity)


def _extract_search_script_urls(html_body: str, page_url: str) -> list[str]:
    urls = []
    for match in re.finditer(r"<script\b[^>]*\bsrc=[\"']([^\"']+)[\"'][^>]*>", html_body, re.I):
        script = _canonical_url(urljoin(page_url, html.unescape(match.group(1))))
        if "search" in script.lower() or ("astro" in script.lower() and "main" in script.lower()):
            urls.append(script)
    return list(dict.fromkeys(urls))[:3]


def _verified_ooxml_kind(original_format: dict[str, str]) -> str | None:
    observed = original_format["observed_type"]
    if observed in _CONVERTIBLE_OOXML and not original_format["conflict_reason"]:
        return observed
    return None


def _detect_kind(raw: bytes, content_type: str, url: str, *, original_format=None) -> str:
    if raw.startswith(PDF_HEADER):
        return "pdf"
    facts = original_format or inspect_original(raw, content_type, url)
    observed = facts["observed_type"]
    if raw.startswith(ZIP_HEADERS):
        declared = facts["declared_extension"][1:]
        mime_type = content_type.partition(";")[0].strip().lower()
        if declared not in _CONVERTIBLE_OOXML:
            declared = OOXML_MIME_TYPES.get(mime_type)
        if declared == "xlsx" and observed in {"xlsm", "xltx", "xltm"}:
            return "xlsx"
        if declared in _CONVERTIBLE_OOXML and (observed == declared or observed == "unknown"):
            return declared
        return "zip"
    if len(raw) > 8 and observed == "office_ole":
        return "office_ole"
    lowered_type = content_type.lower()
    if "html" in lowered_type or raw.lstrip().lower().startswith(
        (b"<!doctype html", b"<html", b"<?xml")
    ):
        return "html"
    if Path(urlsplit(url).path).suffix.lower() in {".txt", ".rtf"}:
        return "text"
    return "unknown"


def _extract_markdown(raw: bytes, content_type: str, url: str, data_root: Path) -> str:
    original_format = inspect_original(raw, content_type, url)
    kind = _verified_ooxml_kind(original_format) or _detect_kind(
        raw, content_type, url, original_format=original_format
    )
    if kind == "pdf":
        from io import BytesIO

        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeErrorSafe("pypdf is required to extract verified PDF text") from exc
        reader = PdfReader(BytesIO(raw), strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            raise RuntimeErrorSafe("encrypted PDF requires a password")
        if len(reader.pages) > 600:
            raise RuntimeErrorSafe("PDF exceeds the bounded 600-page extraction limit")
        sections = []
        for index, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                sections.append(f"## Page {index}\n\n{text}")
            if sum(map(len, sections)) > MAX_MARKDOWN_CHARS:
                raise RuntimeErrorSafe("PDF text exceeds the bounded Markdown extraction size")
        markdown = "\n\n".join(sections)
    elif kind == "html":
        collector = WebPageCollector(SimpleNamespace(data_root=data_root), str(data_root))
        markdown = collector._extract_text(raw.decode("utf-8", errors="replace"), url) or ""
    elif kind == "text":
        markdown = raw.decode("utf-8", errors="replace")
    elif kind == "docx":
        try:
            from io import BytesIO

            from docx import Document

            document = Document(BytesIO(raw))
            markdown = "\n\n".join(p.text for p in document.paragraphs if p.text.strip())
        except Exception as exc:
            raise RuntimeErrorSafe("DOCX text extraction failed") from exc
    elif kind == "pptx":
        try:
            from io import BytesIO

            from pptx import Presentation

            deck = Presentation(BytesIO(raw))
            markdown = "\n\n".join(
                "\n".join(
                    shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False)
                )
                for slide in deck.slides
            )
        except Exception as exc:
            raise RuntimeErrorSafe("PPTX text extraction failed") from exc
    elif kind == "xlsx":
        try:
            from io import BytesIO

            from openpyxl import load_workbook

            book = load_workbook(BytesIO(raw), read_only=True, data_only=True)
            markdown = "\n\n".join(
                f"## {sheet.title}\n"
                + "\n".join(
                    " | ".join(str(cell or "") for cell in row)
                    for row in sheet.iter_rows(values_only=True)
                )
                for sheet in book.worksheets
            )
        except Exception as exc:
            raise RuntimeErrorSafe("XLSX text extraction failed") from exc
    else:
        observed = original_format["observed_type"]
        raise RuntimeErrorSafe(
            f"unsupported document bytes ({observed}); original remains in local CAS"
        )
    markdown = markdown.strip()
    if len(markdown) > MAX_MARKDOWN_CHARS:
        raise RuntimeErrorSafe("extracted Markdown exceeds the configured size limit")
    if len(markdown) < 100:
        raise RuntimeErrorSafe("source produced no usable text; recorded as an extraction gap")
    return markdown


def _local_cas_path(data_root: Path, digest: str) -> Path:
    return data_root / "cas" / "sha256" / digest[:2] / digest


def _persist_capture(crawler, site_id, url, data_root, raw, digest):
    if ledger := getattr(crawler, "rights_hub", None):
        ledger.before_save(_canonical_url(url), raw, site_id)
    return _persist_cas(data_root, raw, digest)


def _persist_cas(data_root: Path, raw: bytes, digest: str) -> Path:
    if len(raw) > MAX_ARTICLE_BYTES or hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeErrorSafe("downloaded object failed the source digest or size check")
    from ai_actuarial.capacity import ensure_capacity

    data_root.mkdir(parents=True, exist_ok=True)
    ensure_capacity(path=str(data_root), operation="local_source_cas_capture")
    path = _local_cas_path(data_root, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeErrorSafe("existing local CAS object does not match its digest")
        return path
    fd, name = tempfile.mkstemp(prefix=".source-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _load_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeErrorSafe(
            f"local config is missing: {path}; copy config.example.json and set machine paths"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("local config could not be read as JSON") from exc
    if not isinstance(config, dict) or int(config.get("schema_version") or 0) != 1:
        raise RuntimeErrorSafe("local config schema_version must be 1")
    for key in ("data_root", "state_root", "hub_connection_file", "targets"):
        if key not in config:
            raise RuntimeErrorSafe(f"local config is missing {key}")
    return config


def _connection_url(path: Path) -> DatabaseConfig:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeErrorSafe(
            "the configured private Hub connection file cannot be opened"
        ) from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = text
    if isinstance(value, dict):
        value = next(
            (
                value.get(key)
                for key in ("database_url", "dsn", "url", "connection_string")
                if value.get(key)
            ),
            None,
        )
    if not isinstance(value, str) or not value.startswith(("postgresql://", "postgres://")):
        raise RuntimeErrorSafe("the private Hub connection file has no supported PostgreSQL URL")
    return DatabaseConfig(value)


def _runtime_rights(config, hub=None):
    if isinstance(config.get("_rights_hub"), RightsHub):
        return config["_rights_hub"]
    if hub is None and config.get("hub_connection_file"):
        hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
    if isinstance(hub, DatabaseConfig):
        config["_rights_hub"] = RightsHub(hub).start_run()
        return config["_rights_hub"]
    return None


def _state_path(config: dict[str, Any]) -> Path:
    return Path(config["state_root"]).expanduser().resolve() / "runtime-state.json"


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": 1,
            "sites": {},
            "articles": {},
            "target_acks": {},
            "backlog_cursor": 0,
        }
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("local runtime state is corrupt; no state was changed") from exc
    if value.get("schema_version") != 1 or not all(
        isinstance(value.get(key), dict) for key in ("sites", "articles", "target_acks")
    ):
        raise RuntimeErrorSafe("local runtime state does not match schema v1")
    return value


def _file_key(url: str, raw_sha: str) -> str:
    return hashlib.sha256(f"{url}\0{raw_sha}".encode("utf-8")).hexdigest()


def _article_identity(article: dict[str, Any]) -> str:
    return _file_key(str(article.get("url") or ""), str(article.get("raw_sha256") or ""))


def _load_category_keys() -> list[str]:
    from ai_actuarial.content_hub import APPROVED_CATEGORY_KEYS

    return sorted(APPROVED_CATEGORY_KEYS)


def _model_schema() -> dict[str, Any]:
    strings = {"type": "string", "minLength": 1}
    span_id = {"type": "string", "pattern": EVIDENCE_SPAN_ID_PATTERN}
    package = {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "summary", "category", "keywords"],
        "properties": {
            "title": strings,
            "summary": strings,
            "category": {"type": "string", "enum": _load_category_keys()},
            "keywords": {"type": "array", "minItems": 1, "maxItems": 16, "items": strings},
        },
    }
    date_fact = {
        "anyOf": [
            {"type": "null"},
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["value", "precision", "semantic", "evidence", "location"],
                "properties": {
                    "value": {"type": "string"},
                    "precision": {"type": "string", "enum": ["year", "month", "day"]},
                    "semantic": {
                        "type": "string",
                        "enum": ["publication", "revision", "document_version"],
                    },
                    "evidence": span_id,
                    "location": strings,
                },
            },
        ]
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "primary_category",
            "bilingual_metadata",
            "categories",
            "date_facts",
            "date_review_status",
            "date_review_reason",
            "date_review_unresolved",
        ],
        "properties": {
            "primary_category": {"type": "string", "enum": _load_category_keys()},
            "bilingual_metadata": {
                "type": "object",
                "additionalProperties": False,
                "required": ["zh", "en"],
                "properties": {"zh": package, "en": package},
            },
            "categories": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["key", "evidence"],
                    "properties": {
                        "key": {"type": "string", "enum": _load_category_keys()},
                        "evidence": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 3,
                            "items": span_id,
                        },
                    },
                },
            },
            "date_facts": {
                "type": "object",
                "additionalProperties": False,
                "required": ["publication_date", "revision_date", "document_version_date"],
                "properties": {
                    key: date_fact
                    for key in ("publication_date", "revision_date", "document_version_date")
                },
            },
            "date_review_status": {
                "type": "string",
                "enum": ["complete", "candidate_limit_gap", "unsupported_format_gap"],
            },
            "date_review_reason": {"anyOf": [{"type": "null"}, strings]},
            "date_review_unresolved": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["field", "evidence"],
                    "properties": {
                        "field": {
                            "type": "string",
                            "enum": ["publication_date", "revision_date", "document_version_date"],
                        },
                        "evidence": span_id,
                    },
                },
            },
        },
    }


def _build_evidence_span_catalog(markdown: str) -> list[dict[str, Any]]:
    """Create stable IDs for overlapping, verbatim non-NUL Markdown spans."""
    if not isinstance(markdown, str) or not markdown:
        raise RuntimeErrorSafe("model evidence source Markdown is empty")
    spans: list[dict[str, Any]] = []
    region_start = 0
    while region_start <= len(markdown):
        region_end = markdown.find("\x00", region_start)
        if region_end < 0:
            region_end = len(markdown)
        start = region_start
        while start < region_end:
            end = min(start + MAX_EVIDENCE_SPAN_CHARS, region_end)
            text = markdown[start:end]
            identity = hashlib.sha256(f"{start}\0{end}\0{text}".encode("utf-8")).hexdigest()[:16]
            spans.append(
                {
                    "id": f"span-{identity}",
                    "text": text,
                    "start": start,
                    "end": end,
                }
            )
            if end == region_end:
                break
            start = end - EVIDENCE_SPAN_OVERLAP_CHARS
        if region_end == len(markdown):
            break
        region_start = region_end + 1
    if not spans:
        raise RuntimeErrorSafe("model evidence source Markdown has no non-NUL text")
    return spans


def _resolve_model_evidence_span_ids(
    model_result: dict[str, Any], span_catalog: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """Replace model-selected span IDs with their exact source Markdown substrings."""
    span_text = {
        row.get("id"): row.get("text")
        for row in span_catalog
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and isinstance(row.get("text"), str)
    }
    errors: list[str] = []

    def resolve(path: str, span_id: Any) -> Any:
        quote = span_text.get(span_id) if isinstance(span_id, str) else None
        if quote is None:
            errors.append(path)
            return span_id
        return quote

    result = dict(model_result)
    categories = model_result.get("categories")
    if isinstance(categories, list):
        resolved_categories = []
        for index, category in enumerate(categories):
            if not isinstance(category, dict):
                resolved_categories.append(category)
                continue
            copied = dict(category)
            evidence = category.get("evidence")
            if isinstance(evidence, list):
                if not evidence:
                    errors.append(f"categories[{index}].evidence")
                copied["evidence"] = [
                    resolve(f"categories[{index}].evidence[{quote_index}]", span_id)
                    for quote_index, span_id in enumerate(evidence)
                ]
            resolved_categories.append(copied)
        result["categories"] = resolved_categories

    date_facts = model_result.get("date_facts")
    if isinstance(date_facts, dict):
        resolved_dates = {}
        for field, fact in date_facts.items():
            if isinstance(fact, dict) and "evidence" in fact:
                copied = dict(fact)
                copied["evidence"] = resolve(f"date_facts.{field}.evidence", fact.get("evidence"))
                resolved_dates[field] = copied
            else:
                resolved_dates[field] = fact
        result["date_facts"] = resolved_dates

    unresolved = model_result.get("date_review_unresolved")
    if isinstance(unresolved, list):
        resolved_unresolved = []
        for index, candidate in enumerate(unresolved):
            if isinstance(candidate, dict) and "evidence" in candidate:
                copied = dict(candidate)
                copied["evidence"] = resolve(
                    f"date_review_unresolved[{index}].evidence",
                    candidate.get("evidence"),
                )
                resolved_unresolved.append(copied)
            else:
                resolved_unresolved.append(candidate)
        result["date_review_unresolved"] = resolved_unresolved
    return result, list(dict.fromkeys(errors))


def _model_evidence_errors(markdown: str, model_result: dict[str, Any]) -> list[str]:
    """Return evidence paths that are not short, exact source substrings."""
    errors: list[str] = []

    def check(path: str, quote: Any) -> None:
        if not isinstance(quote, str) or not quote.strip():
            errors.append(path)
        elif len(quote) > MAX_EVIDENCE_QUOTE_CHARS or quote not in markdown:
            errors.append(path)

    categories = model_result.get("categories")
    if isinstance(categories, list):
        for category_index, category in enumerate(categories):
            if not isinstance(category, dict) or not isinstance(category.get("evidence"), list):
                errors.append(f"categories[{category_index}].evidence")
                continue
            quotes = category["evidence"]
            if not quotes:
                errors.append(f"categories[{category_index}].evidence")
                continue
            for quote_index, quote in enumerate(quotes):
                check(f"categories[{category_index}].evidence[{quote_index}]", quote)
    else:
        errors.append("categories")

    date_fields = ("publication_date", "revision_date", "document_version_date")
    date_facts = model_result.get("date_facts")
    if isinstance(date_facts, dict):
        for field in date_fields:
            fact = date_facts.get(field)
            if fact is not None:
                path = f"date_facts.{field}.evidence"
                check(path, fact.get("evidence") if isinstance(fact, dict) else None)
    else:
        errors.append("date_facts")

    unresolved = model_result.get("date_review_unresolved")
    if isinstance(unresolved, list):
        for index, candidate in enumerate(unresolved):
            check(
                f"date_review_unresolved[{index}].evidence",
                candidate.get("evidence") if isinstance(candidate, dict) else None,
            )
    else:
        errors.append("date_review_unresolved")
    return errors


def _run_model(
    markdown: str,
    title: str,
    state_root: Path,
    version_key: str,
    codex_executable: str | None,
    *,
    evidence_feedback: list[str] | None = None,
    category_feedback: str | None = None,
    evidence_spans: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    executable = codex_executable or shutil.which("codex.exe") or shutil.which("codex")
    if not executable:
        raise RuntimeErrorSafe("logged-in local Codex CLI was not found")
    attempt = state_root / "model-runs" / version_key
    attempt.mkdir(parents=True, exist_ok=True)
    schema_path = attempt / "output-schema.json"
    phase = "correction" if evidence_feedback or category_feedback else "initial"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output_path = attempt / f"raw-{phase}-{stamp}.json"
    suffix = 1
    while output_path.exists():
        output_path = attempt / f"raw-{phase}-{stamp}-{suffix}.json"
        suffix += 1
    evidence_spans = (
        evidence_spans if evidence_spans is not None else _build_evidence_span_catalog(markdown)
    )
    catalog_path = attempt / "evidence-spans.json"
    catalog_path.write_text(
        json.dumps(evidence_spans, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    catalog_lines = "\n".join(
        json.dumps(
            {"id": row["id"], "text": row["text"]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for row in evidence_spans
    )
    schema_path.write_text(json.dumps(_model_schema(), ensure_ascii=False), encoding="utf-8")
    prompt = (
        "Enrich this source-bound actuarial article using the source span catalog below. "
        "Return only JSON matching the supplied schema. Use only the approved canonical categories. "
        "Set primary_category, categories[0].key, and the category in both zh/en packages to the same value. "
        "Categories are ordered, unique, and limited to four. "
        "Choose the primary category from the main subject of the article as a whole. Assign Other as primary "
        "to personal award, honor, or scholarship announcements and winner profiles whose main subject is "
        "the recipient or their career, even if the award or their work concerns AI. For these pieces, AI is allowed "
        "only as a supported secondary category. When an article centers on AI methods, applications, or research "
        "findings, classify it by that subject even if it mentions an award or its author won one. "
        "For every category evidence array, choose one to three span IDs. For each non-null date fact and "
        "each unresolved-date entry, choose one span ID. The IDs map to exact, non-empty, contiguous "
        f"original Markdown substrings without NUL characters and no longer than "
        f"{MAX_EVIDENCE_QUOTE_CHARS} characters. The catalog uses overlapping spans and preserves "
        "original Markdown offsets; NUL characters are omitted from evidence spans. Return IDs only in evidence fields; "
        "never copy, normalize, paraphrase, or invent quote text or IDs. Use the span text and nearby spans "
        "as source context when deciding which evidence supports each field. Preserve all three date "
        "semantics separately, with ISO value and year/month/day precision; do not treat HTTP Last-Modified "
        "as a document date. Unknown dates are null; incomplete review requires a reason. Do not infer a date.\n\n"
        f"Source title: {title}\n\nExact source evidence spans as JSONL:\n{catalog_lines}"
    )
    if evidence_feedback:
        prompt += (
            "\n\nEvidence span correction required. The previous JSON had unknown or invalid IDs at these fields: "
            + ", ".join(evidence_feedback)
            + ". Choose only IDs that appear in the source span catalog above. Category evidence fields use "
            "an array of IDs; each date evidence field uses one ID. Do not return quote text, invent IDs, or "
            "remove a required evidence field. Return the complete corrected JSON."
        )
    if category_feedback:
        prompt += (
            "\n\nCategory correction required. "
            + category_feedback
            + " Choose a consistent primary category supported by the source and return the complete corrected JSON."
        )
    command = [
        str(executable),
        "--ask-for-approval",
        "never",
        "--model",
        "gpt-6-luna",
        "--cd",
        str(state_root),
        "--sandbox",
        "read-only",
        "--no-daemon",
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        str(output_path),
        "--color",
        "never",
        "-c",
        "model_reasoning_effort=high",
        "-",
    ]
    allowed_env = codex_environment()
    try:
        completed = subprocess.run(
            command, input=prompt, text=True, capture_output=True, timeout=2400, env=allowed_env
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeErrorSafe(
            "local Codex enrichment timed out; version remains queued for retry"
        ) from exc
    if completed.returncode != 0 or not output_path.is_file():
        raise RuntimeErrorSafe("local Codex enrichment did not produce a structured result")
    try:
        value = json.loads(output_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeErrorSafe("local Codex enrichment output was not valid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeErrorSafe("local Codex enrichment output root must be an object")
    return value


def _valid_existing_enrichment(existing: dict[str, Any] | None) -> bool:
    if not existing or not isinstance(existing.get("annotation"), dict):
        return False
    bilingual = existing.get("bilingual_metadata")
    if not isinstance(bilingual, dict) or set(bilingual) != {"zh", "en"}:
        return False
    return all(
        isinstance(bilingual[lang].get("title"), str)
        and bilingual[lang]["title"].strip()
        and isinstance(bilingual[lang].get("summary"), str)
        and bilingual[lang]["summary"].strip()
        and bilingual[lang].get("category")
        == existing["annotation"].get("categories", [{}])[0].get("key")
        and isinstance(bilingual[lang].get("keywords"), list)
        and bilingual[lang]["keywords"]
        for lang in ("zh", "en")
    )


def _catalog_work_lane(item):
    return (item.get("discovery_metadata") or {}).get("catalog_lane") or "history"


def _catalog_request_floor(item):
    if (item.get("discovery_metadata") or {}).get("catalog_original"):
        return 0
    return item.get("budget_request_floor", 1)


def _catalog_priority_body(item):
    return _catalog_work_lane(item) == "changed" and bool(
        (item.get("discovery_metadata") or {}).get("catalog_primary_body")
    )


def _runnable_catalog_index(queue, start, remaining, *, history_only=False):
    return min(
        (
            index
            for index in range(start, len(queue))
            if _catalog_request_floor(queue[index]) <= remaining
            and (not history_only or _catalog_work_lane(queue[index]) == "history")
        ),
        default=None,
        key=lambda index: bool(
            (queue[index].get("discovery_metadata") or {}).get("catalog_revalidation_date")
        ),
    )


def _collection_priority(item, body, url, title, day):
    metadata = item.get("discovery_metadata") or {}
    extraction = extract_original_dates(body, url, title)
    own = [fact for fact in extraction["evidence"] if fact["scope"] == "original"]
    publication = date_decision(own, extraction["reason"])["publication"]
    lane = catalog_intake_lane(
        _catalog_work_lane(item),
        publication,
        day,
        attachment=bool(metadata.get("catalog_attachment_sources"))
        and not metadata.get("catalog_primary_body")
        and not metadata.get("catalog_generation"),
    )
    return {
        "lane": lane,
        "primary_body": bool(metadata.get("catalog_primary_body")) and lane == "changed",
        "publication_date": publication.get("value"),
        "date_status": publication["status"],
        "version_check": bool(metadata.get("catalog_version_check")),
    }


def _capture(
    site: Site,
    state: dict[str, Any],
    crawler: _BudgetCrawler,
    data_root: Path,
    site_state: dict[str, Any],
    *,
    initial_frontier: list[dict[str, Any]] | None = None,
    request_limit: int = MAX_SITE_REQUESTS,
    record_portals: bool = True,
    refresh_portal_roots: bool = False,
    preserve_budget: bool = False,
    intake_day: dt.date | None = None,
    history_reserve: int = 0,
    current_sources=None,
) -> dict[str, Any]:
    """Enumerate one resumable source frontier, capturing verified files/pages."""

    def save_checkpoint() -> None:
        try:
            _atomic_json(_state_path_for_data(state), state)
        except OSError as exc:
            raise _CaptureCheckpointFailed(f"could not save capture progress: {exc}") from exc

    if site_state.get("completed_frontier"):
        site_state["cycle"] = int(site_state.get("cycle") or 0) + 1
        site_state["completed_frontier"] = False
        site_state["queue"] = (
            _initial_frontier(site) if initial_frontier is None else initial_frontier
        )
        site_state["visited"] = []
        site_state["cursor"] = 0
        site_state["retry_queue"] = [
            row for row in site_state.get("retry_queue", []) if row.get("rights_issue")
        ]
        site_state.pop("material_round", None)
    if not site_state.get("queue"):
        site_state["queue"] = (
            _initial_frontier(site) if initial_frontier is None else initial_frontier
        )
        site_state["visited"] = []
        site_state["cursor"] = 0
        site_state.setdefault("retry_queue", [])
    maximum = (
        MAX_SWISS_SITE_REQUESTS
        if site.site_id == "swiss-association-of-actuaries"
        else MAX_SITE_REQUESTS
    )
    request_limit = int(request_limit)
    if not 1 <= request_limit <= maximum:
        raise RuntimeErrorSafe(f"request limit for {site.site_id} must be between 1 and {maximum}")
    if record_portals:
        round_key = site_state.setdefault(
            "material_round",
            hashlib.sha256(f"{site.site_id}|{time.time_ns()}".encode()).hexdigest(),
        )
        material_round = state.setdefault("report_capture_rounds", {}).setdefault(
            round_key, {"site": site.site_id, "pages": {}, "fetches": {}, "finished": False}
        )
    else:
        material_round = None
    if initial_frontier is None:
        _repair_saved_frontier(site, site_state)
    # A previous partial/budget result describes that attempt only.
    site_state.pop("partial_reason", None)
    if not preserve_budget:
        crawler.begin_site(request_limit)
    downloads: list[dict[str, Any]] = []
    errors: list[str] = []
    rights_reviews = []

    def complete_access(item, sha):
        issue = item.get("rights_issue")
        if issue and issue["action"] == "save" and not _local_cas_path(data_root, sha).is_file():
            return
        if issue and (
            issue["source_version"].startswith("request:") or issue["source_version"] == sha
        ):
            rights_reviews.append(
                {**item.pop("rights_issue"), "status": "retested", "acquired_version": sha}
            )

    successful_requests = 0
    pages_visited = 0
    links_discovered = 0
    portal_captures: list[dict[str, Any]] = []
    observed_at = dt.datetime.now(TIME_ZONE)
    daily_run = {
        "site_id": site.site_id,
        "run_id": hashlib.sha256(f"{site.site_id}|{observed_at.isoformat()}".encode()).hexdigest(),
        "captured_at": observed_at.isoformat(),
        "acquired_on": observed_at.date().isoformat(),
        "observations": [],
        "hub_results": [],
        "limits": {
            "request_count": 0,
            "request_limit": request_limit,
            "budget_exhausted": False,
            "frontier_remaining": 0,
            "source_error_count": 0,
            "finished": False,
        },
    }

    def retain_directory_period(prior: dict[str, Any], record: dict[str, Any]) -> None:
        if site.site_id != "soa-ai-bulletin-focused" or not record_portals:
            return
        metadata = record.get("discovery_metadata") or {}
        hint = metadata.get("date_hint")
        origin = metadata.get("date_hint_source_page_url") or record.get("source_page_url")
        if (
            hint
            and origin == SOA_AI_ENTRY_LINKS[1]["url"]
            and not (prior.get("discovery_metadata") or {}).get("date_hint")
        ):
            prior["discovery_metadata"] = {
                **(prior.get("discovery_metadata") or {}),
                "date_hint": hint,
                "date_hint_source_site": site.site_id,
                "date_hint_source_page_url": origin,
            }
            if prior.get("stage") == "complete":
                prior["source_provenance_pending"] = True

    def usable_material_title(value: Any, url: str) -> str:
        title = " ".join(str(value or "").split())
        if (
            len(title) < 5
            or title in {site.site_id, Path(urlsplit(url).path).name}
            or is_generic_material_label(title)
        ):
            return ""
        return title[:500]

    def observe(
        url: str,
        body: bytes,
        kind: str,
        item: dict[str, Any],
        *,
        is_article: bool = False,
        article_title: str | None = None,
        artifact: Path | None = None,
    ) -> None:
        if not record_portals or not body:
            return
        digest = hashlib.sha256(body).hexdigest()
        title = (
            usable_material_title(article_title, url)
            if is_article
            else usable_material_title(item.get("title"), url)
        )
        if kind == "page" and not is_article:
            title = ""
        observation = {
            "url": _canonical_url(url),
            "raw_sha256": digest,
            "kind": kind,
            "title": title[:500],
            "source_page_url": str(item.get("referrer") or ""),
            "artifact_path": str(
                artifact or _persist_capture(crawler, site.site_id, url, data_root, body, digest)
            ),
        }
        if kind == "page":
            observation["request_scope"] = hashlib.sha256(
                _queue_identity({**item, "url": observation["url"]}).encode("utf-8")
            ).hexdigest()
        if is_article:
            observation["is_article"] = True
        existing = next(
            (
                prior
                for prior in daily_run["observations"]
                if prior["url"] == observation["url"]
                and prior["raw_sha256"] == digest
                and prior["kind"] == kind
                and prior["source_page_url"] == observation["source_page_url"]
                and prior.get("request_scope") == observation.get("request_scope")
            ),
            None,
        )
        if existing is None:
            daily_run["observations"].append(observation)
        elif is_article:
            existing["is_article"] = True
            if observation["title"]:
                existing["title"] = observation["title"]
        daily_run["limits"]["request_count"] = crawler.site_attempts
        state.setdefault("source_portal_daily_runs", {})[daily_run["run_id"]] = daily_run

    page_ids: set[str] = set()
    link_ids: set[str] = set()
    progress = {
        lane: {"attempted": 0, "finished": 0, "retries": 0, "failed": 0, "requests": 0}
        for lane in ("changed", "history")
    }
    history_turn = False
    collection_failures = []
    external_references = []
    downloaded_pdfs = {}

    def finish_work(item, lane):
        if not intake_day:
            return
        progress[lane]["finished"] += 1
        if lane == "history" and not (item.get("discovery_metadata") or {}).get(
            "catalog_revalidation_date"
        ):
            history = site_state.setdefault("history_progress", {"finished": 0, "after": None})
            history.update(finished=history["finished"] + 1, after=_queue_identity(item))

    def record_priority(article, item, body, *, priority=None):
        if not intake_day:
            return _catalog_work_lane(item)
        priority = priority or _collection_priority(
            item, body, article["url"], article["title"], intake_day
        )
        article.setdefault("collection_priority", {})[site.site_id] = priority
        return priority["lane"]

    def source_for_attachment(parent, parent_sha, title):
        return {
            **(item.get("discovery_metadata") or {}).get("catalog_scope_origin", {}),
            "parent_url": parent,
            "parent_sha256": parent_sha,
            "title": title,
            "kind": "file",
        }

    def attach_source(row, parent, parent_sha, title, *, primary):
        metadata = row.setdefault("discovery_metadata", {})
        candidates = (
            state.get("sites", {}).get(site.site_id, {}).get("catalog", {}).get("candidates", {})
        )
        if candidate := candidates.get(row["url"]):
            metadata.setdefault("catalog_generation", candidate.get("generation"))
        if primary:
            row.update(kind="document", title=title, expected_pdf=True)
            metadata.update(catalog_lane="changed", catalog_primary_body=True)
        elif row["url"] in page_downloads:
            metadata.update(catalog_lane="changed", catalog_page_download=True)
        metadata.setdefault("catalog_lane", "history")
        if current_sources and (
            cached := catalog_cached_original(current_sources.get(row["url"], []))
        ):
            metadata.setdefault("catalog_original", cached)
        source = source_for_attachment(parent, parent_sha, title)
        sources = metadata.setdefault("catalog_attachment_sources", [])
        if source not in sources:
            sources.append(source)

    def record_page_read(url: str) -> None:
        nonlocal pages_visited
        pages_visited += 1
        page_ids.add(hashlib.sha256(_canonical_url(url).encode("utf-8")).hexdigest())

    queue = site_state["queue"]
    visited = set(site_state.get("visited") or [])
    cursor = int(site_state.get("cursor") or 0)
    retries = site_state.pop("retry_queue", [])
    frontier = {_queue_identity(row): row for row in queue[cursor:]} if retries else {}
    for retry in retries:
        match = frontier.get(_queue_identity(retry))
        if retry.get("rights_issue") and match is not None:
            # Rediscovery at the same URL cannot substitute a page read for a file retry.
            match.update(kind=retry["kind"], rights_issue=retry["rights_issue"])
        else:
            queue.append(retry)
    if (
        site.site_id == "cia-ica"
        and initial_frontier is None
        and not any(
            item.get("collection") == "news" and item.get("page", 1) == 1
            for item in queue[cursor:]
            if isinstance(item, dict)
        )
    ):
        poll_id = int(site_state.get("cia_news_poll_sequence") or 0) + 1
        site_state["cia_news_poll_sequence"] = poll_id
        queue.insert(
            cursor,
            {
                "url": "https://www.cia-ica.ca/wp-json/wp/v2/news?per_page=100&page=1&_fields=id,link,title,content,date",
                "kind": "json_rest",
                "page": 1,
                "collection": "news",
                "poll_id": poll_id,
                "referrer": "https://www.cia-ica.ca/news/",
            },
        )
        site_state["cursor"] = cursor
    if initial_frontier is None and refresh_portal_roots:
        portal_roots = [
            {
                "url": capture_url,
                "kind": "page",
                "depth": 0,
                "referrer": portal.url,
                "title": portal.title_en,
                "source_portal_key": portal.portal_key,
            }
            for portal in SOURCE_PORTALS
            if site.site_id in portal.site_ids
            for capture_url in (
                portal.capture_urls if site.site_id == "sia-italy" else portal.capture_urls[:1]
            )
        ]
        if portal_roots:
            portal_identities = {_queue_identity(item) for item in portal_roots}
            pending = queue[cursor:]
            queue = portal_roots + [
                item for item in pending if _queue_identity(item) not in portal_identities
            ]
            cursor = 0
            visited.difference_update(portal_identities)
            site_state["queue"] = queue
            site_state["cursor"] = cursor
            site_state["visited"] = sorted(visited)
    queued_urls = {_queue_identity(row) for row in queue if isinstance(row, dict)}
    catalog_retry = None
    if intake_day:
        # Reserve one carried PDF retry before unrelated introductions for this capture.
        catalog_retry = next(
            (
                row
                for row in queue[cursor:]
                if _catalog_work_lane(row) == "changed"
                and row.get("kind") == "document"
                and row.get("attempts")
                and not row.get("budget_request_floor")
                and not _catalog_priority_body(row)
                and not (row.get("discovery_metadata") or {}).get("catalog_revalidation_date")
            ),
            None,
        )
    prioritize_documents = partial(
        _prioritize_pending_documents, site, queue, catalog_retry=catalog_retry
    )
    prioritize_documents(cursor)
    if record_portals and (initial_frontier is None or preserve_budget):
        _queue_report_recheck(site, state, queue, cursor, queued_urls, visited, frontier=round_key)
        if intake_day:
            prioritize_documents(cursor)
    bulletin_catalog = (
        state.get("sites", {}).get(site.site_id, {}).get("catalog")
        if intake_day and SOA_BULLETIN in SITE_SKILLS.get(site.site_id, ("", ()))[1]
        else None
    )

    if site.site_id == "caa" and any(
        str(row.get("kind") or "").startswith("caa_") or row.get("kind") == "json_post"
        for row in queue[cursor:]
    ):
        # CAA issues a session cookie on its public home page before accepting AJAX POSTs.
        try:
            _body, headers, final_url = crawler._request(
                site.seeds[0], timeout=30, delay_seconds=site.delay
            )
            record_page_read(final_url)
            if _allowed_host(final_url, site):
                observe(final_url, _body, "page", {})
            set_cookie = headers.get("set-cookie") or ""
            crawler.caa_cookie = set_cookie.split(";", 1)[0] if "=" in set_cookie else None
        except Exception as exc:
            errors.append(f"CAA session bootstrap: {type(exc).__name__}: {exc}")
    if site.site_id == "australia" and any(row.get("kind") == "algolia" for row in queue[cursor:]):
        script_url = site_state.get("algolia_script_url") or next(
            (
                row.get("script_url")
                for row in queue[cursor:]
                if row.get("kind") == "algolia" and row.get("script_url")
            ),
            None,
        )
        if script_url:
            try:
                script_body, _headers, final_url = crawler._request(
                    str(script_url), timeout=30, delay_seconds=site.delay
                )
                record_page_read(final_url)
                parsed = _parse_algolia_script(script_body.decode("utf-8", errors="replace"))
                if parsed:
                    crawler.algolia_key = parsed["api_key"]
                    if _allowed_host(final_url, site):
                        observe(final_url, script_body, "page", {})
                else:
                    errors.append("Australia Algolia bootstrap: public search key was not found")
            except Exception as exc:
                errors.append(f"Australia Algolia bootstrap: {type(exc).__name__}: {exc}")

    robots_error = (
        getattr(crawler, "_robots_error", None)
        if site.site_id == "iba-brazil" and preserve_budget
        else None
    )
    if robots_error:
        errors.append(robots_error)
    while cursor < len(queue) and not robots_error:
        if intake_day:
            crawler.request_ceiling = None
            remaining = crawler.site_budget - crawler.site_attempts
            if _catalog_request_floor(queue[cursor]) > remaining:
                runnable = _runnable_catalog_index(queue, cursor + 1, remaining)
                if runnable is None:
                    site_state["partial_reason"] = (
                        f"no queued source request fits the {remaining} remaining requests; cursor retained"
                    )
                    break
                queue.insert(cursor, queue.pop(runnable))
            # The reservation is a temporary ceiling inside the source's one HTTP budget.
            if _catalog_work_lane(queue[cursor]) == "changed":
                history_index = _runnable_catalog_index(
                    queue, cursor + 1, remaining, history_only=True
                )
                if history_index is not None and history_reserve:
                    history_head = queue[history_index]
                    history_floor = _catalog_request_floor(history_head)
                    reserve = max(history_reserve, history_floor)
                    if _catalog_priority_body(queue[cursor]) and not history_head.get(
                        "budget_history_yielded"
                    ):
                        # Leave room for the PDF and one redirect if its cost is still unknown.
                        body_floor = _catalog_request_floor(queue[cursor])
                        body_requests = max(2, body_floor) if body_floor else 0
                        history_room = remaining - body_requests
                        if 0 < history_room < reserve:
                            compatible = _runnable_catalog_index(
                                queue, cursor + 1, history_room, history_only=True
                            )
                            if compatible is not None and not (
                                queue[compatible].get("discovery_metadata") or {}
                            ).get("catalog_revalidation_date"):
                                if compatible != history_index:
                                    history_head["budget_history_yielded"] = True
                                history_index = compatible
                                history_floor = _catalog_request_floor(queue[compatible])
                                reserve = min(reserve, history_room)
                    ceiling = crawler.site_budget - reserve
                    floor = queue[cursor].get("budget_request_floor", 0)
                    if floor and floor + max(1, history_floor) <= remaining:
                        ceiling = max(ceiling, crawler.site_attempts + floor)
                    if history_turn or crawler.site_attempts >= ceiling:
                        queue.insert(cursor, queue.pop(history_index))
                    else:
                        crawler.request_ceiling = ceiling
        item = queue[cursor]
        scheduled_lane = _catalog_work_lane(item)
        requests_before = crawler.site_attempts
        is_retry = bool(item.get("attempts"))
        url = _canonical_url(str(item.get("url") or ""))
        work_key = _queue_identity(item)
        if bulletin_catalog is not None and _is_soa_bulletin_directory(url):
            _retain_soa_bulletin_cursor(bulletin_catalog, site.site_id, item)
            cursor += 1
            continue
        if not _allowed_host(url, site) or not _allowed_path(url, site):
            item["outcome"] = "rejected_off_host"
            finish_work(item, scheduled_lane)
            cursor += 1
            continue
        if work_key in visited:
            cursor += 1
            continue
        request_url = url
        exact_report_request = cia_report_request_url(item.get("report_request_url"))
        if exact_report_request and _canonical_url(exact_report_request) == url:
            request_url = exact_report_request
        if site.site_id == "iai" and url.startswith("https://www.actuariesindia.org/"):
            # The apex serves HTTPS while the published URL remains the queue identity.
            request_url = url.replace("https://www.", "https://", 1)
        queued_before = set(queued_urls)
        is_article = False
        article_title = ""
        capture_order = None
        completed_lane = scheduled_lane
        robots_unavailable = False
        try:
            metadata = item.get("discovery_metadata") or {}
            if crawler.site_attempts >= crawler.site_budget and not metadata.get(
                "catalog_original"
            ):
                raise RequestBudgetExceeded(
                    f"site reached its {crawler.site_budget}-request limit; cursor retained"
                )
            if scheduled_lane == "history":
                item.pop("budget_history_yielded", None)
            if material_round is not None:
                capture_order = material_round.get("capture_order", 0) + 1
                material_round["capture_order"] = capture_order
            # Publication links can return documents. Reuse the checked response and its budget.
            page_document = False
            page_format = None
            rights_hub = getattr(crawler, "rights_hub", None)
            if rights_hub:
                action = "fetch_file" if item.get("kind") == "document" else "read_page"
                registration = rights_hub.acquire(url, action, "save")
                if registration and registration["source_id"] != site.site_id:
                    raise RightsPending(action, "local", "entry site mismatch")
                crawler.catalog_request_kind = "attachment" if action == "fetch_file" else "article"
            if item.get("kind") == "page":
                if preserve_budget:
                    crawler.catalog_request_kind = "article"
                try:
                    body, headers, final_url = crawler._request(
                        request_url, timeout=40, delay_seconds=site.delay
                    )
                except _ExternalReference as exc:
                    if not intake_day or site.site_id != "aaa" or not item.get("depth"):
                        raise
                    item.update(outcome="external_reference", external_host=exc.host)
                    external_references.append({"url": url, "host": exc.host})
                    visited.add(work_key)
                    cursor += 1
                    site_state["cursor"] = cursor
                    site_state["visited"] = sorted(visited)
                    continue
                if not _allowed_host(final_url, site):
                    raise RuntimeErrorSafe("source page redirect left the approved host list")
                page_document = body.startswith(PDF_HEADER)
                page_content_type = headers.get("content-type", "")
                page_mime = page_content_type.partition(";")[0].strip().lower()
                page_suffix = Path(urlsplit(final_url).path).suffix.lower()
                if not page_document and (page_mime == "application/pdf" or page_suffix == ".pdf"):
                    raise RuntimeErrorSafe("declared PDF link returned a non-PDF response")
                declared_ooxml = (
                    OOXML_MIME_TYPES.get(page_mime) in _CONVERTIBLE_OOXML
                    or page_suffix[1:] in _CONVERTIBLE_OOXML
                )
                if not page_document and (declared_ooxml or body.startswith(ZIP_HEADERS)):
                    page_format = inspect_original(body, page_content_type, final_url)
                    page_document = _verified_ooxml_kind(page_format) is not None
                    if not page_document and declared_ooxml:
                        raise RuntimeErrorSafe(
                            "declared Office link returned an invalid Office document"
                        )
            if item.get("kind") == "document" or page_document:
                from ai_actuarial.capacity import ensure_capacity

                ensure_capacity(path=str(data_root), operation="local_document_download")
                cached = metadata.get("catalog_original")
                if page_document:
                    cached = None
                    raw = body
                    size = len(raw)
                    digest = hashlib.sha256(raw).hexdigest()
                elif cached:
                    raw = Path(cached["cached_original"]).read_bytes()
                    digest = cached["version_hint"]
                    size, headers, final_url = len(raw), {}, url
                else:
                    if preserve_budget:
                        crawler.catalog_request_kind = "attachment"
                    staging, headers, final_url, digest, size = crawler._download_file(
                        request_url, data_root / "downloads", delay_seconds=site.delay
                    )
                    raw = staging.read_bytes()
                    staging.unlink(missing_ok=True)
                if (
                    size > MAX_ARTICLE_BYTES
                    or len(raw) != size
                    or hashlib.sha256(raw).hexdigest() != digest
                ):
                    raise RuntimeErrorSafe(
                        "download exceeded size limit or failed streamed digest check"
                    )
                content_type = headers.get("content-type", "")
                declared_type = (cached.get("content_type") or "") if cached else content_type
                original_format = page_format or inspect_original(raw, declared_type, final_url)
                # Archived captures retain the admission rules used by their catalog replay.
                verified_ooxml = None if cached else _verified_ooxml_kind(original_format)
                kind = verified_ooxml or _detect_kind(
                    raw, content_type, final_url, original_format=original_format
                )
                if material_round is not None:
                    material_round["fetches"][url] = {
                        "status": "response_not_accepted",
                        "capture_order": capture_order,
                        "actual_type": original_format["observed_type"],
                        "original_format": original_format,
                        "url": _canonical_url(final_url),
                        "response_url": final_url,
                        "observed_sha256": digest,
                        **(
                            {"request_url": request_url}
                            if not cached and cia_report_request_url(request_url)
                            else {}
                        ),
                    }
                conac_mirror = _is_conac_pdf_redirect(site.site_id, url, final_url, kind)
                article_url = url if conac_mirror else final_url
                if (not conac_mirror and not _allowed_host(final_url, site)) or not (
                    _site_candidate_allowed(
                        site,
                        article_url,
                        str(item.get("title") or ""),
                        item.get("discovery_metadata"),
                    )
                ):
                    raise RuntimeErrorSafe(
                        "document redirect left the approved source host or matched an exclusion"
                    )
                pdf_rejected = (
                    item.get("expected_pdf") or item.get("embedded_pdf")
                ) and kind != "pdf"
                if pdf_rejected or kind not in {
                    "pdf",
                    "docx",
                    "pptx",
                    "xlsx",
                    "office_ole",
                    "text",
                }:
                    if material_round is not None:
                        observed = original_format["observed_type"]
                        fetch = material_round["fetches"][url]
                        if observed == "html":
                            fetch["rejection_reason"] = "returned_html"
                        elif observed != "pdf" and (
                            pdf_rejected
                            or original_format["conflict_reason"] == "declared_pdf_mismatch"
                        ):
                            fetch["rejection_reason"] = "declared_pdf_mismatch"
                    raise RuntimeErrorSafe(
                        "declared PDF link returned a non-PDF response"
                        if pdf_rejected
                        else "document link returned a non-document response"
                    )
                artifact = _persist_capture(
                    crawler, site.site_id, article_url, data_root, raw, digest
                )
                source_page = (
                    url if page_document and url != article_url else str(item.get("referrer") or "")
                )
                record = {
                    "site_id": site.site_id,
                    "url": _canonical_url(article_url),
                    "source_page_url": source_page,
                    "title": str(
                        item.get("title") or Path(urlsplit(final_url).path).name or site.site_id
                    ),
                    "raw_sha256": digest,
                    "byte_size": size,
                    "content_type": headers.get("content-type", "application/octet-stream"),
                    "last_modified": headers.get("last-modified"),
                    "etag": headers.get("etag"),
                    "artifact_path": str(artifact),
                    "detected_kind": kind,
                    "original_format": original_format,
                    "source_page": source_page,
                    "discovery_metadata": item.get("discovery_metadata") or {},
                }
                if material_round is not None:
                    material_round["fetches"][url].update(
                        status="fetched", url=record["url"], sha256=digest
                    )
                key = _file_key(record["url"], digest)
                prior = state["articles"].get(key)
                if prior:
                    prior.setdefault("discovery_sites", [])
                    if site.site_id not in prior["discovery_sites"]:
                        prior["discovery_sites"].append(site.site_id)
                    retain_directory_period(prior, record)
                else:
                    state["articles"][key] = {
                        **record,
                        "stage": "downloaded",
                        "discovery_sites": [site.site_id],
                    }
                article = state["articles"][key]
                if article.get("stage") == "downloaded":
                    article["processing_due"] = True
                downloads.append(article)
                completed_lane = record_priority(state["articles"][key], item, raw)
                if page_document and url != article_url:
                    _remember_catalog_version_source(
                        article,
                        {
                            **(metadata.get("catalog_scope_origin") or {}),
                            "parent_url": url,
                            "version_hint": digest,
                            "kind": "file",
                            "title": record["title"],
                        },
                        site.site_id,
                    )
                attachment_sources = metadata.get("catalog_attachment_sources") or []
                if metadata.get("catalog_attachment_source"):
                    attachment_sources = [
                        metadata["catalog_attachment_source"],
                        *attachment_sources,
                    ]
                for attachment_source in attachment_sources:
                    _remember_catalog_version_source(
                        state["articles"][key],
                        {**attachment_source, "version_hint": digest},
                        site.site_id,
                    )
                if intake_day and material_round is not None and kind == "pdf" and not cached:
                    downloaded_pdfs[url] = (
                        state["articles"][key],
                        dict(material_round["fetches"][url]),
                    )
                item["catalog_result"] = key
                item.pop("budget_request_floor", None)
                observe(article_url, raw, "file", item, artifact=artifact)
                complete_access(item, digest)
                visited.add(work_key)
                finish_work(item, completed_lane)
                cursor += 1
                prioritize_documents(cursor)
                successful_requests += 1
                site_state["cursor"] = cursor
                site_state["visited"] = sorted(visited)
                save_checkpoint()
                continue

            if item.get("kind") in {"json_post", "caa_children", "caa_shared"}:
                if item.get("kind") == "caa_children":
                    form_fields = {"parentId": str(item["parent_id"])}
                elif item.get("kind") == "caa_shared":
                    form_fields = {
                        "pageNo": int(item.get("page") or 1),
                        "pageSize": int(item.get("page_size") or 50),
                        "parentDataType": str(item["parent_id"]),
                        "fileName": "",
                        "upLoaderType": "",
                    }
                else:
                    form_fields = {
                        "pageNo": int(item.get("page") or 1),
                        "pageSize": int(item.get("page_size") or 50),
                    }
                form = urlencode(form_fields).encode("ascii")
                request_headers = {
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.e-caa.org.cn/",
                    "Content-Type": "application/x-www-form-urlencoded",
                }
                if crawler.caa_cookie:
                    request_headers["Cookie"] = crawler.caa_cookie
                body, headers, final_url = crawler._request_post(
                    url, form, request_headers, timeout=30, delay_seconds=site.delay
                )
            elif item.get("kind") == "algolia":
                if not crawler.algolia_key:
                    raise RuntimeErrorSafe(
                        "public Algolia search key could not be read from the site bundle"
                    )
                query = {
                    "query": "",
                    "hitsPerPage": 100,
                    "page": int(item.get("page") or 0),
                    "facetFilters": [[f"contentTypes:{item.get('content_type')}"]],
                    "attributesToRetrieve": [
                        "name",
                        "slug",
                        "contentTypes",
                        "accessLevel",
                        "practiceAreas",
                        "tags",
                        "year",
                    ],
                }
                request_headers = {
                    "X-Algolia-API-Key": crawler.algolia_key,
                    "X-Algolia-Application-Id": str(item.get("app_id") or "54YLV1QRFB"),
                    "Content-Type": "application/json",
                }
                body, headers, final_url = crawler._request_post(
                    url,
                    json.dumps(query).encode("utf-8"),
                    request_headers,
                    timeout=35,
                    delay_seconds=site.delay,
                )
            elif item.get("kind") != "page":
                if preserve_budget:
                    crawler.catalog_request_kind = "article"
                body, headers, final_url = crawler._request(
                    url, timeout=40, delay_seconds=site.delay
                )
            if not _allowed_host(final_url, site):
                raise RuntimeErrorSafe("source page redirect left the approved host list")
            exact_metadata = item.get("discovery_metadata") or {}
            if (
                site.site_id == "cia-ica"
                and exact_metadata.get("operator_exact_url")
                and urlsplit(url).path.lower().startswith("/news/")
                and not _site_candidate_allowed(
                    site, final_url, str(item.get("title") or ""), exact_metadata
                )
            ):
                raise RuntimeErrorSafe("exact article redirect matched a source exclusion")
            successful_requests += 1
            if item.get("kind") != "document":
                record_page_read(final_url)
            content_type = headers.get("content-type", "")
            if item.get("kind") in {"json_post", "caa_children", "caa_shared"}:
                _enqueue_caa_results(site, item, body, final_url, queue, queued_urls)
            elif item.get("kind") == "json_rest":
                _enqueue_wordpress_results(site, item, body, headers, final_url, queue, queued_urls)
            elif item.get("kind") == "algolia":
                _enqueue_australia_results(site, item, body, final_url, queue, queued_urls)
            elif item.get("kind") == "json_media":
                try:
                    media = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RuntimeErrorSafe(
                        "WordPress media endpoint returned invalid JSON"
                    ) from exc
                source_url = media.get("source_url") if isinstance(media, dict) else None
                title_value = media.get("title") if isinstance(media, dict) else None
                media_title = (
                    title_value.get("rendered") if isinstance(title_value, dict) else title_value
                )
                if source_url:
                    _enqueue_url(
                        site,
                        queue,
                        queued_urls,
                        str(source_url),
                        title=str(media_title or item.get("title") or ""),
                        referrer=str(item.get("referrer") or final_url),
                        kind="document",
                    )
            elif item.get("kind") == "algolia_bootstrap":
                scripts = _extract_search_script_urls(
                    body.decode("utf-8", errors="replace"), final_url
                )
                for script_url in scripts:
                    script_item = {
                        "url": script_url,
                        "kind": "algolia_config",
                        "depth": 1,
                        "referrer": final_url,
                    }
                    identity = _queue_identity(script_item)
                    if identity not in queued_urls:
                        queue.append(script_item)
                        queued_urls.add(identity)
            elif (
                item.get("kind") == "sitemap"
                or content_type.partition(";")[0].strip().lower() in {"application/xml", "text/xml"}
                or b"<urlset" in body[:512].lower()
                or b"<sitemapindex" in body[:512].lower()
            ):
                try:
                    root = ET.fromstring(body)
                    locs = [
                        el.text.strip()
                        for el in root.iter()
                        if el.tag.rsplit("}", 1)[-1].lower() == "loc"
                        and el.text
                        and el.text.strip()
                    ]
                except ET.ParseError as exc:
                    raise RuntimeErrorSafe("sitemap XML did not parse") from exc
                for loc in locs:
                    candidate = _canonical_http_link(final_url, loc)
                    if candidate is None:
                        continue
                    if (
                        not _allowed_host(candidate, site)
                        or not _allowed_path(candidate, site)
                        or candidate in queued_urls
                        or candidate in visited
                    ):
                        continue
                    is_document = _looks_site_document(candidate, "", site)
                    is_map = "sitemap" in urlsplit(candidate).path.lower() and not is_document
                    if is_map or is_document or _relevant_page(candidate, "", site):
                        queue.append(
                            {
                                "url": candidate,
                                "kind": (
                                    "sitemap" if is_map else "document" if is_document else "page"
                                ),
                                "depth": 1,
                                "referrer": final_url,
                            }
                        )
                        queued_urls.add(candidate)
            else:
                report_directory = (
                    site.site_id == "soa-ai-bulletin-focused"
                    and _canonical_url(final_url) == SOA_AI_ENTRY_LINKS[1]["url"]
                )
                parser = _SoaAiReportsParser() if report_directory else _LinkParser()
                parser.feed(body.decode("utf-8", errors="replace"))
                discovery_url = url if final_url == request_url else final_url
                link_base = report_link_base(discovery_url, parser.base_href)
                portal = SOURCE_PORTALS_BY_URL.get(url)
                if item.get("kind") == "page" and portal is not None:
                    captured_at = dt.datetime.now(TIME_ZONE)
                    observation = _source_portal_observation(
                        portal, _canonical_url(final_url), body, captured_at
                    )
                    observation["artifact_path"] = str(
                        _persist_capture(
                            crawler,
                            site.site_id,
                            final_url,
                            data_root,
                            body,
                            observation["page_sha256"],
                        )
                    )
                    portal_captures.append(observation)
                    if record_portals:
                        state.setdefault("pending_source_portal_captures", []).append(observation)
                if site.site_id == "swiss-association-of-actuaries":
                    for document in _parse_swiss_embedded_documents(
                        body.decode("utf-8", errors="replace")
                    ):
                        candidate = _canonical_http_link(final_url, document["url"])
                        if candidate is None:
                            continue
                        if (
                            _allowed_host(candidate, site)
                            and candidate not in queued_urls
                            and _swiss_document_is_relevant(document)
                        ):
                            queue.append(
                                {
                                    "url": candidate,
                                    "kind": "document",
                                    "depth": 1,
                                    "referrer": final_url,
                                    "title": document["title"],
                                }
                            )
                            queued_urls.add(candidate)
                if item.get("kind") == "algolia_config":
                    parsed = _parse_algolia_script(body.decode("utf-8", errors="replace"))
                    if not parsed:
                        raise RuntimeErrorSafe(
                            "Australia search bundle lacks a readable public Algolia configuration"
                        )
                    crawler.algolia_key = parsed["api_key"]
                    site_state["algolia_script_url"] = url
                    for content_type_name in AUSTRALIA_RESEARCH_TYPES:
                        endpoint = f"https://{parsed['app_id']}-dsn.algolia.net/1/indexes/{parsed['index']}/query"
                        query_item = {
                            "url": endpoint,
                            "kind": "algolia",
                            "content_type": content_type_name,
                            "page": 0,
                            "app_id": parsed["app_id"],
                            "script_url": url,
                            "referrer": final_url,
                        }
                        identity = _queue_identity(query_item)
                        if identity not in queued_urls:
                            queue.append(query_item)
                            queued_urls.add(identity)
                links = list(
                    parser.report_links
                    if isinstance(parser, _SoaAiReportsParser)
                    else [(href, label, "") for href, label in parser.links]
                )
                pdf_titles = {}
                file_titles = {}
                primary_titles = {}
                report_request_urls = {}
                page_downloads = set()
                preferred_downloads = set()
                hints = item.get("report_pdf_hints") or {}
                hinted = (
                    set(hints["urls"])
                    if hints
                    and hints["url"] == _canonical_url(final_url)
                    and hints["sha256"] == hashlib.sha256(body).hexdigest()
                    else set()
                )
                page_priority = None
                queued_attachments = set()
                late_attachments = {}
                if item.get("kind") == "page" and (
                    intake_day
                    or hinted
                    or (
                        site.site_id == "australia"
                        and b"content.actuaries.asn.au/resources/resource-" in body
                    )
                    or (
                        site.site_id in {"cia-ica", "cia-research-publications"}
                        and b"/app/themes/wicket/custom/dl_file.php" in body
                    )
                    or re.search(
                        rb"\bpdf\b|\bdownload\s*=|data-download-url|<(?:object|iframe|embed)\b",
                        body,
                        re.I,
                    )
                ):
                    page_title, page_language, valid_page, pdf_links = parse_report_links(
                        body,
                        _canonical_url(discovery_url),
                        normalize_url=_canonical_url,
                        pdf_downloads_only=not intake_day and not hinted,
                    )
                    if (
                        intake_day
                        or valid_page
                        or hinted
                        or any(link.get("pdf_declared") for link in pdf_links)
                    ):
                        if intake_day:
                            page_priority = _collection_priority(
                                item, body, _canonical_url(final_url), page_title, intake_day
                            )
                        for link in pdf_links:
                            target = _canonical_http_link(link_base, link["target_url"])
                            if target is None:
                                continue
                            exact_report_request = cia_report_request_url(link["target_url"])
                            if link.get("publisher_primary") and exact_report_request:
                                report_request_urls.setdefault(target, exact_report_request)
                            if target in hinted:
                                pdf_titles.setdefault(target, link["anchor"])
                                page_downloads.add(target)
                            if target in downloaded_pdfs and (
                                link["declared_document"] or target in hinted
                            ):
                                late_attachments.setdefault(target, link["anchor"])
                            if intake_day and report_download_candidate(link, page_language):
                                if page_priority["lane"] == "changed":
                                    page_downloads.add(target)
                                    if is_full_report_download(link, page_language):
                                        preferred_downloads.add(target)
                                if urlsplit(target).path.lower().endswith(".pdf"):
                                    pdf_titles.setdefault(target, link["anchor"])
                                elif not link.get("pdf_declared"):
                                    file_titles.setdefault(target, link["anchor"])
                            if not valid_page and not link.get("pdf_declared"):
                                continue
                            if (
                                not intake_day
                                and hinted
                                and not (link.get("pdf_declared") or link.get("publisher_primary"))
                            ):
                                continue
                            primary = (
                                intake_day
                                and report_primary_candidate(link, page_title, page_language)
                                and (
                                    urlsplit(target).path.lower().endswith(".pdf")
                                    or link.get("pdf_declared")
                                    or link.get("publisher_primary")
                                    or re.search(r"\bpdf\b", link["anchor"], re.I)
                                )
                            )
                            if primary and valid_page and page_priority["lane"] == "changed":
                                primary_titles[target] = page_title
                                pdf_titles[target] = page_title
                            if intake_day and not (
                                link.get("pdf_declared") or link.get("publisher_primary") or primary
                            ):
                                continue
                            pdf_titles.setdefault(
                                target,
                                (
                                    page_title
                                    if primary or link.get("publisher_primary")
                                    else link["anchor"]
                                ),
                            )
                        links.extend(
                            (target, title, "")
                            for target, title in (file_titles | pdf_titles).items()
                        )
                if len(primary_titles) > 1:
                    primary_titles.clear()
                parent_sha = hashlib.sha256(body).hexdigest() if preserve_budget else None
                for href, label, date_hint in links:
                    if (item.get("discovery_metadata") or {}).get("operator_exact_url"):
                        break
                    period_hint = date_hint or (
                        (item.get("discovery_metadata") or {}).get("date_hint", "")
                        if site.site_id == "soa-ai-bulletin-focused"
                        and _canonical_url(final_url) != SOA_AI_ENTRY_LINKS[2]["url"]
                        else ""
                    )
                    period_origin = (
                        _canonical_url(final_url)
                        if date_hint
                        else (item.get("discovery_metadata") or {}).get("date_hint_source_page_url")
                    )
                    period_metadata = (
                        {
                            "date_hint": period_hint,
                            **(
                                {"date_hint_source_page_url": period_origin}
                                if period_origin
                                else {}
                            ),
                        }
                        if period_hint
                        else {}
                    )
                    candidate = _canonical_http_link(link_base, href)
                    if candidate is None:
                        continue
                    if bulletin_catalog is not None and _is_soa_bulletin_directory(candidate):
                        _remember_soa_bulletin_discovery(
                            bulletin_catalog,
                            candidate,
                            {
                                "parent_url": _canonical_url(final_url),
                                "parent_sha256": parent_sha,
                                "source_site": site.site_id,
                                "title": label,
                                "kind": "page",
                            },
                        )
                        continue
                    if (
                        not _allowed_host(candidate, site)
                        or not _allowed_path(candidate, site)
                        or candidate in visited
                        or any(
                            token in urlsplit(candidate).path.lower()
                            for token in ("/private-files/", "/member-only/")
                        )
                    ):
                        continue
                    expected_pdf = candidate in pdf_titles
                    primary = candidate in primary_titles
                    if expected_pdf:
                        label = pdf_titles[candidate] or label
                    if candidate in queued_urls:
                        if (
                            period_hint
                            or expected_pdf
                            or candidate in file_titles
                            or (intake_day and _looks_site_document(candidate, label, site))
                        ):
                            for pending in [
                                *queue[cursor + 1 :],
                                *site_state.get("retry_queue", []),
                            ]:
                                if _queue_identity(pending) != candidate:
                                    continue
                                if period_hint:
                                    pending_metadata = pending.setdefault("discovery_metadata", {})
                                    if not pending_metadata.get("date_hint"):
                                        pending_metadata.update(period_metadata)
                                if (expected_pdf or candidate in file_titles) and pending.get(
                                    "kind"
                                ) in {"page", "document"}:
                                    if pending["kind"] == "page":
                                        pending.update(
                                            kind="document",
                                            title=label or pending.get("title", ""),
                                            referrer=final_url,
                                        )
                                    if expected_pdf:
                                        pending["expected_pdf"] = True
                                if (
                                    candidate in report_request_urls
                                    and pending["kind"] == "document"
                                ):
                                    pending.setdefault(
                                        "report_request_url", report_request_urls[candidate]
                                    )
                                if intake_day and pending.get("kind") == "document":
                                    queued_attachments.add(candidate)
                                    attach_source(
                                        pending,
                                        _canonical_url(final_url),
                                        parent_sha,
                                        primary_titles.get(candidate, label),
                                        primary=primary,
                                    )
                                break
                        continue
                    if (
                        expected_pdf
                        or candidate in file_titles
                        or _looks_site_document(candidate, label, site)
                    ):
                        if site.site_id == "iaa" and not _site_candidate_allowed(
                            site, candidate, label
                        ):
                            continue
                        queue.append(
                            {
                                "url": candidate,
                                "kind": "document",
                                "depth": int(item.get("depth") or 0) + 1,
                                "referrer": final_url,
                                "title": label,
                                **({"expected_pdf": True} if expected_pdf else {}),
                                **(
                                    {"report_request_url": report_request_urls[candidate]}
                                    if candidate in report_request_urls
                                    else {}
                                ),
                                **(
                                    {"discovery_metadata": dict(period_metadata)}
                                    if period_hint
                                    else {}
                                ),
                            }
                        )
                        if intake_day:
                            queued_attachments.add(candidate)
                            attach_source(
                                queue[-1],
                                _canonical_url(final_url),
                                parent_sha,
                                primary_titles.get(candidate, label),
                                primary=primary,
                            )
                        elif preserve_budget:
                            metadata = queue[-1].setdefault("discovery_metadata", {})
                            metadata.update(item.get("discovery_metadata") or {})
                            metadata.pop("catalog_original", None)
                            metadata.pop("catalog_prior_discovery", None)
                            metadata.pop("catalog_revalidation_date", None)
                            metadata["catalog_attachment_source"] = {
                                **metadata.get("catalog_scope_origin", {}),
                                "parent_url": _canonical_url(final_url),
                                "parent_sha256": hashlib.sha256(body).hexdigest(),
                                "title": label,
                                "kind": "file",
                            }
                        queued_urls.add(candidate)
                    elif (
                        not preserve_budget
                        and int(item.get("depth") or 0) < site.max_depth
                        and _relevant_page(candidate, label, site)
                    ):
                        queue.append(
                            {
                                "url": candidate,
                                "kind": "page",
                                "depth": int(item.get("depth") or 0) + 1,
                                "referrer": final_url,
                                "title": label,
                                **(
                                    {"discovery_metadata": dict(period_metadata)}
                                    if period_hint
                                    else {}
                                ),
                            }
                        )
                        queued_urls.add(candidate)
                preferred_downloads &= queued_attachments
                if len(preferred_downloads) == 1:
                    for index in range(cursor + 1, len(queue)):
                        if queue[index]["url"] in preferred_downloads:
                            queue.insert(cursor + 1, queue.pop(index))
                            break
                # Direct publication pages are useful source records; nav/list pages are not.
                if (
                    int(item.get("depth") or 0) > 0
                    and url not in SOURCE_PORTALS_BY_URL
                    and (
                        _relevant_page(url, str(item.get("title") or ""), site)
                        or (item.get("discovery_metadata") or {}).get("operator_exact_url")
                        or preserve_budget
                    )
                ):
                    kind = _detect_kind(body, content_type, final_url)
                    if kind == "html":
                        article_html = body.decode("utf-8", errors="replace")
                        # For a managed page, preserve the raw bytes before any extraction.
                        managed = rights_hub and rights_hub.entry(_canonical_url(final_url))
                        markdown = (
                            None
                            if managed
                            else WebPageCollector(
                                SimpleNamespace(data_root=data_root), str(data_root)
                            )._extract_text(article_html, final_url)
                        )
                        if managed or (markdown and len(markdown.strip()) >= 100):
                            is_article = True
                            article_title = usable_material_title(item.get("title"), final_url)
                            if managed:
                                article_title = article_title or site.site_id
                            if not article_title:
                                headline = re.search(r"(?is)<h1\b[^>]*>(.*?)</h1>", article_html)
                                headline_text = (
                                    re.sub(r"<[^>]+>", " ", headline.group(1)) if headline else ""
                                )
                                article_title = usable_material_title(
                                    html.unescape(headline_text), final_url
                                )
                            if not article_title:
                                metadata_title, _published_time = extract_metadata(
                                    article_html, final_url
                                )
                                heading = re.search(r"(?m)^#{1,6}\s+(.+?)\s*#*\s*$", markdown)
                                article_title = usable_material_title(
                                    metadata_title, final_url
                                ) or usable_material_title(
                                    heading.group(1) if heading else "", final_url
                                )
                            raw_sha = hashlib.sha256(body).hexdigest()
                            artifact = _persist_capture(
                                crawler, site.site_id, final_url, data_root, body, raw_sha
                            )
                            record = {
                                "site_id": site.site_id,
                                "url": _canonical_url(final_url),
                                "source_page_url": str(item.get("referrer") or ""),
                                "title": article_title
                                or urlsplit(final_url).path.rsplit("/", 1)[-1]
                                or site.site_id,
                                "raw_sha256": raw_sha,
                                "byte_size": len(body),
                                "content_type": content_type,
                                "last_modified": headers.get("last-modified"),
                                "etag": headers.get("etag"),
                                "artifact_path": str(artifact),
                                "detected_kind": "html",
                                "preset_markdown": markdown,
                                "discovery_metadata": item.get("discovery_metadata") or {},
                            }
                            key = _file_key(record["url"], raw_sha)
                            if material_round is not None:
                                exact_backlinks = {}
                                for target, label in late_attachments.items():
                                    article, fetch = downloaded_pdfs[target]
                                    origin = source_for_attachment(record["url"], raw_sha, label)
                                    _remember_catalog_version_source(
                                        article,
                                        {**origin, "version_hint": fetch["sha256"]},
                                        site.site_id,
                                    )
                                    exact_backlinks[target] = {
                                        **fetch,
                                        "provenance": "same_attempt_version",
                                    }
                                material_round["pages"][key] = {
                                    "url": record["url"],
                                    "sha256": raw_sha,
                                    "title": record["title"],
                                    "capture_order": capture_order,
                                    **(
                                        {"scheduled_attachments": sorted(queued_attachments)}
                                        if intake_day
                                        else {}
                                    ),
                                    **(
                                        {"same_attempt_attachments": exact_backlinks}
                                        if exact_backlinks
                                        else {}
                                    ),
                                }
                            if key not in state["articles"]:
                                state["articles"][key] = {
                                    **record,
                                    "stage": "downloaded",
                                    "discovery_sites": [site.site_id],
                                }
                            else:
                                prior = state["articles"][key]
                                prior.setdefault("discovery_sites", [])
                                if site.site_id not in prior["discovery_sites"]:
                                    prior["discovery_sites"].append(site.site_id)
                                retain_directory_period(prior, record)
                            article = state["articles"][key]
                            if article.get("stage") == "downloaded":
                                article["processing_due"] = True
                            downloads.append(article)
                            item["catalog_result"] = key
                            completed_lane = record_priority(
                                state["articles"][key], item, body, priority=page_priority
                            )
            # Parsing and adapter work must finish before this item becomes visited.
            # Failed JSON/XML parsing remains eligible for the durable retry queue.
            if item.get("kind") != "document":
                discovered = queued_urls - queued_before
                links_discovered += len(discovered)
                link_ids.update(
                    hashlib.sha256(identity.encode("utf-8")).hexdigest() for identity in discovered
                )
            observe(
                final_url,
                body,
                "page",
                item,
                is_article=is_article,
                article_title=article_title,
                artifact=artifact if is_article else None,
            )
            if body and item.get("rights_issue"):
                complete_access(item, hashlib.sha256(body).hexdigest())
            visited.add(work_key)
            if preserve_budget:
                item["catalog_checked"] = True
            item.pop("budget_request_floor", None)
            finish_work(item, completed_lane)
            cursor += 1
            prioritize_documents(cursor)
            site_state["cursor"] = cursor
            site_state["visited"] = sorted(visited)
            if _ACTIVE_STATE_PATH is not None:
                save_checkpoint()
        except _RobotsUnavailable as exc:
            robots_unavailable = True
            errors.append(str(exc))
            break
        except RequestBudgetExceeded as exc:
            if intake_day and crawler.site_attempts > requests_before:
                item["budget_request_floor"] = max(
                    item.get("budget_request_floor", 0), crawler.site_attempts - requests_before + 1
                )
                save_checkpoint()
            if intake_day and crawler.request_ceiling is not None:
                history_turn = True
                continue
            site_state["cursor"] = cursor
            site_state["visited"] = sorted(visited)
            site_state["partial_reason"] = str(exc)
            break
        except _CaptureCheckpointFailed:
            raise
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {exc}")
            if isinstance(exc, RightsPending):
                previous = item.get("rights_issue") or {}
                if (
                    exc.evidence
                    and previous.get("action") in {"fetch_file", "read_page"}
                    and exc.action == "save"
                ):
                    complete_access(item, exc.evidence["source_version"])
                item["rights_issue"] = {
                    "url": url,
                    "source_version": "request:" + hashlib.sha256(work_key.encode()).hexdigest(),
                    "component": item["kind"],
                    **(previous if previous.get("action") == exc.action else {}),
                    "action": exc.action,
                    "target": exc.target,
                    "reason": exc.reason,
                    "status": "pending",
                    "stage": "rights_review",
                    "origin": previous.get("origin", daily_run["run_id"]),
                    "recheck_on": "updated entry scope or effective restriction",
                    **(exc.evidence or {}),
                }
                rights_reviews.append(item["rights_issue"])
            if material_round is not None and item.get("kind") == "document":
                prior_fetch = material_round["fetches"].get(url, {})
                if prior_fetch.get("capture_order") != capture_order:
                    material_round["fetches"][url] = {
                        "status": "retrieval_failed",
                        "retrieval_error": f"{type(exc).__name__}: {exc}"[:500],
                        "capture_order": capture_order,
                    }
                elif prior_fetch.get("status") == "response_not_accepted":
                    prior_fetch["rejection_error"] = f"{type(exc).__name__}: {exc}"[:500]
            if isinstance(item, dict):
                item["last_error"] = str(exc)[:500]
                item["attempts"] = int(item.get("attempts") or 0) + 1
            if intake_day:
                progress[scheduled_lane]["failed"] += 1
                collection_failures.append(
                    {
                        "url": url,
                        "lane": scheduled_lane,
                        "error": item["last_error"],
                        "attempts": item["attempts"],
                        "parent_url": item.get("referrer"),
                    }
                )
            if not item.get("rights_issue") and not intake_day and item.get("attempts", 0) >= 3:
                visited.add(work_key)
            else:
                retry = list(site_state.get("retry_queue") or [])
                retry.append(item)
                site_state["retry_queue"] = retry
            cursor += 1
            prioritize_documents(cursor)
            site_state["cursor"] = cursor
            site_state["visited"] = sorted(visited)
            save_checkpoint()
        finally:
            if intake_day:
                requests = crawler.site_attempts - requests_before
                progress[scheduled_lane]["requests"] += requests
                if (requests and not robots_unavailable) or item.get("catalog_result"):
                    progress[scheduled_lane]["attempted"] += 1
                    progress[scheduled_lane]["retries"] += int(is_retry)

    if intake_day:
        crawler.request_ceiling = None
    site_state["cursor"] = cursor
    site_state["visited"] = sorted(visited)
    site_state["queue"] = queue
    site_state["last_request_count"] = crawler.site_attempts
    site_state["last_successful_requests"] = successful_requests
    frontier_remaining = (
        len({row["url"] for row in _pending_capture_frontier(site_state)})
        if preserve_budget
        else max(0, len(queue) - cursor)
    )
    daily_run["limits"].update(
        request_count=crawler.site_attempts,
        budget_exhausted=bool(site_state.get("partial_reason")),
        frontier_remaining=frontier_remaining,
        source_error_count=len(errors),
        finished=True,
    )
    if daily_run["observations"]:
        save_checkpoint()
    if cursor >= len(queue) and all(
        row.get("rights_issue") for row in site_state.get("retry_queue", [])
    ):
        site_state["completed_frontier"] = True
        if material_round is not None:
            material_round["finished"] = True
    if material_round is not None and _ACTIVE_STATE_PATH is not None:
        save_checkpoint()
    file_types = {"html": 0, "pdf": 0, "other": 0}
    file_ids = set()
    for article in downloads:
        kind = article.get("detected_kind")
        file_types["html" if kind == "html" else "pdf" if kind == "pdf" else "other"] += 1
        file_ids.add(_article_identity(article))
    return {
        "downloads": downloads,
        "rights_review": rights_reviews,
        "portal_captures": portal_captures,
        "daily_run_id": daily_run["run_id"] if daily_run["observations"] else None,
        "errors": errors,
        "request_count": crawler.site_attempts,
        "request_limit": crawler.site_budget,
        "successful_requests": successful_requests,
        "budget_exhausted": bool(site_state.get("partial_reason")),
        "frontier_remaining": frontier_remaining,
        **(
            {
                "collection_progress": progress,
                "collection_failures": collection_failures,
                "external_references": external_references,
            }
            if intake_day
            else {}
        ),
        "telemetry": {
            "request_count": crawler.site_attempts,
            "pages_visited": pages_visited,
            "links_discovered": links_discovered,
            "page_ids": sorted(page_ids),
            "link_ids": sorted(link_ids),
            "files_by_type": file_types,
            "file_ids": sorted(file_ids),
        },
    }


# State writes from _capture use the active path registered for the process.
_ACTIVE_STATE_PATH: Path | None = None


def _state_path_for_data(_state: dict[str, Any]) -> Path:
    if _ACTIVE_STATE_PATH is None:
        raise RuntimeErrorSafe("runtime state path has not been initialized")
    return _ACTIVE_STATE_PATH


def _convert_article(article: dict[str, Any], data_root: Path) -> str:
    preset = article.get("preset_markdown")
    if isinstance(preset, str) and preset.strip():
        markdown = preset.strip()
    else:
        raw = Path(article["artifact_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != article["raw_sha256"]:
            raise RuntimeErrorSafe("source CAS readback failed SHA-256 verification")
        markdown = _extract_markdown(
            raw, article.get("content_type") or "", article["url"], data_root
        )
    if not markdown or not markdown.strip():
        raise RuntimeErrorSafe("source Markdown is empty")
    return markdown


def _verified_article_raw_bytes(article: dict[str, Any]) -> bytes:
    raw = Path(article["artifact_path"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != article["raw_sha256"]:
        raise RuntimeErrorSafe("source CAS readback failed SHA-256 verification")
    return raw


def _ingest_live_capture(
    article: dict[str, Any],
    config: dict[str, Any],
    hub: DatabaseConfig,
    raw: bytes,
    markdown: str | None,
) -> dict[str, Any]:
    discovery = article.get("discovery_metadata") or {}
    content_type = article.get("content_type") or "application/octet-stream"
    original_type = (article.get("original_format") or {}).get("declared_content_type")
    return ingest_live_article(
        canonical_url=article["url"],
        source_site=article["site_id"],
        source_page_url=(
            article["url"]
            if discovery.get("catalog_prior_discovery")
            else article.get("source_page_url") or article["url"]
        ),
        title=article.get("title") or article["url"],
        raw_bytes=raw,
        markdown=markdown,
        content_type=content_type,
        data_root=config["data_root"],
        database_url=hub,
        metadata={
            "last_modified": article.get("last_modified"),
            "etag": article.get("etag"),
            "detected_kind": article.get("detected_kind"),
            **({"date_hint": discovery["date_hint"]} if discovery.get("date_hint") else {}),
            **(
                {"original_declared_content_type": original_type}
                if isinstance(original_type, str)
                and original_type != str(content_type).strip().lower()
                else {}
            ),
        },
    )


def _prepare_hub_article(
    article: dict[str, Any],
    state: dict[str, Any],
    config: dict[str, Any],
    hub: DatabaseConfig,
    preview: bool,
    *,
    on_hub_version: Callable[[bool, dict[str, Any]], None] | None = None,
    on_conversion: Callable[[bool], None] | None = None,
) -> tuple[dict[str, Any], bool, bool]:
    ledger = _runtime_rights(config, hub)
    with ledger.for_article(article["url"]) if ledger else contextlib.nullcontext() as session:
        return _prepare_article_version(
            article, state, config, hub, preview, session, on_hub_version, on_conversion
        )


def _prepare_article_version(
    article, state, config, hub, preview, ledger, on_hub_version, on_conversion
):
    entry = ledger.entry(article["url"]) if ledger else None
    inputs = [(article["url"], article["raw_sha256"])]

    def check_use(actions, target, language):
        ledger.require(inputs, actions, target, language)
        prior = article.get("rights_issue")
        if (
            prior
            and prior["source_version"] == article["raw_sha256"]
            and prior["url"] == article["url"]
            and prior["action"] in actions
            and prior["target"] == target
            and prior.get("language") == language
        ):
            article["rights_retested"] = {**article.pop("rights_issue"), "status": "retested"}

    def require_catalog(*, send=False, reuse=False):
        if entry:
            actions = ["title", "create_summary"]
            if not reuse:
                actions.append("infer")
            if send:
                actions.append("send_text")
            for lang in ("zh", "en"):
                check_use(actions, "codex-cli", lang)

    def convert_article() -> str:
        if entry:
            check_use(["convert"], "local", entry["source_language"])
        try:
            markdown = _convert_article(article, Path(config["data_root"]).expanduser().resolve())
        except Exception:
            if on_conversion:
                on_conversion(False)
            raise
        if on_conversion:
            on_conversion(True)
        return markdown

    raw_sha = str(article["raw_sha256"])
    existing = content_hub_read_version(article["url"], raw_sha, hub)
    if existing and existing.get("excluded_reason"):
        raise RuntimeErrorSafe(f"Hub excludes this URL as {existing['excluded_reason']}")
    if not existing:
        exclusion = content_hub_url_exclusion(article["url"], hub)
        if exclusion:
            raise RuntimeErrorSafe(f"Hub excludes this URL as {exclusion['reason']}")
    newly_enriched = False
    new_version = existing is None
    hub_version_reported = False
    if entry:
        if article["site_id"] != entry["source_id"]:
            raise RightsPending("convert", "local", "source mismatch")
        if preview:
            raise RightsPending("convert", "local", "preview cannot issue a decision")
        if existing and not ledger.existing(article["url"], raw_sha):
            ledger.acquire(
                article["url"],
                "read_page" if entry["component"] == "article-page" else "fetch_file",
            )
            ledger.inspect(article["url"], _verified_article_raw_bytes(article))
    if preview:
        if (
            existing
            and isinstance(existing.get("markdown"), str)
            and existing.get("markdown_text_variant_id")
        ):
            markdown = existing["markdown"]
        else:
            try:
                markdown = convert_article()
            except Exception as exc:
                detected_kind = str(article.get("detected_kind") or "unknown")
                raise RuntimeErrorSafe(
                    f"extraction gap ({detected_kind}): {type(exc).__name__}: {exc}"
                ) from exc
        if not existing:
            return (
                {
                    **article,
                    "markdown": markdown,
                    "content_version_id": None,
                    "markdown_text_variant_id": None,
                    "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                    "annotation": None,
                    "bilingual_metadata": {},
                },
                True,
                False,
            )
        if not existing.get("markdown_text_variant_id"):
            return (
                {
                    **article,
                    "markdown": markdown,
                    "content_version_id": existing["content_version_id"],
                    "markdown_text_variant_id": None,
                    "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                    "annotation": None,
                    "bilingual_metadata": {},
                },
                new_version,
                False,
            )
    elif not existing:
        raw_bytes = _verified_article_raw_bytes(article)
        capture_result = _ingest_live_capture(article, config, hub, raw_bytes, None)
        existing = content_hub_read_version(article["url"], raw_sha, hub)
        if (
            not existing
            or existing["content_version_id"] != capture_result["content_version_id"]
            or existing.get("raw_sha256") != raw_sha
            or not existing.get("blob_available")
            or existing.get("markdown_text_variant_id") is not None
        ):
            raise RuntimeErrorSafe(
                "Hub raw-only version readback did not confirm the original capture"
            )
        new_version = not bool(
            capture_result.get("already_versioned") or capture_result.get("already_imported")
        )
        if on_hub_version:
            on_hub_version(
                new_version,
                {
                    "content_version_id": existing["content_version_id"],
                    "markdown_text_variant_id": None,
                    "markdown_sha256": None,
                },
            )
            hub_version_reported = True
        try:
            markdown = convert_article()
        except RightsPending:
            raise
        except Exception as exc:
            detected_kind = str(article.get("detected_kind") or "unknown")
            raise RuntimeErrorSafe(
                f"extraction gap ({detected_kind}): {type(exc).__name__}: {exc}"
            ) from exc
    elif isinstance(existing.get("markdown"), str) and existing.get("markdown_text_variant_id"):
        markdown = existing["markdown"]
    else:
        try:
            markdown = convert_article()
        except RightsPending:
            raise
        except Exception as exc:
            detected_kind = str(article.get("detected_kind") or "unknown")
            raise RuntimeErrorSafe(
                f"extraction gap ({detected_kind}): {type(exc).__name__}: {exc}"
            ) from exc

    if not preview and not existing.get("markdown_text_variant_id"):
        raw_bytes = _verified_article_raw_bytes(article)
        markdown_capture = _ingest_live_capture(article, config, hub, raw_bytes, markdown)
        if markdown_capture.get("content_version_id") != existing["content_version_id"]:
            raise RuntimeErrorSafe(
                "Hub Markdown capture changed the immutable raw version identity"
            )
        existing = content_hub_read_version(article["url"], raw_sha, hub)
        if (
            not existing
            or existing.get("content_version_id") != markdown_capture["content_version_id"]
            or not existing.get("markdown_text_variant_id")
            or not isinstance(existing.get("markdown"), str)
        ):
            raise RuntimeErrorSafe("Hub Markdown exact readback did not complete the raw version")
        markdown = existing["markdown"]

    if not preview and not hub_version_reported and on_hub_version:
        on_hub_version(
            new_version,
            {
                "content_version_id": existing["content_version_id"],
                "markdown_text_variant_id": existing.get("markdown_text_variant_id"),
                "markdown_sha256": existing.get("markdown_sha256"),
                "hub_markdown_sha256": existing.get("hub_markdown_sha256"),
                "hub_markdown_sha256_kind": existing.get("hub_markdown_sha256_kind"),
            },
        )
        hub_version_reported = True
    if (
        not existing
        or not existing.get("markdown_text_variant_id")
        or not isinstance(markdown, str)
    ):
        raise RuntimeErrorSafe("Hub version has no reusable bound Markdown text variant")
    md_sha = str(
        existing.get("markdown_sha256") or hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    )
    if hashlib.sha256(markdown.encode("utf-8")).hexdigest() != md_sha:
        raise RuntimeErrorSafe("Hub Markdown version/hash binding failed")
    if not _valid_existing_enrichment(existing):
        if preview:
            return (
                {
                    **article,
                    "markdown": markdown,
                    "content_version_id": existing["content_version_id"],
                    "markdown_text_variant_id": existing["markdown_text_variant_id"],
                    "markdown_sha256": md_sha,
                    "hub_markdown_sha256": existing.get("hub_markdown_sha256"),
                    "hub_markdown_sha256_kind": existing.get("hub_markdown_sha256_kind"),
                    "annotation": None,
                    "bilingual_metadata": {},
                },
                new_version,
                False,
            )
        require_catalog(send=True)
        evidence_spans = _build_evidence_span_catalog(markdown)
        raw_model_result = _run_model(
            markdown,
            article.get("title") or article["url"],
            Path(config["state_root"]).expanduser().resolve(),
            f"{existing['content_version_id']}_{md_sha[:16]}",
            config.get("codex_executable"),
            evidence_spans=evidence_spans,
        )

        def resolve_model_result(
            raw_result: dict[str, Any],
        ) -> tuple[dict[str, Any], list[str], str | None]:
            resolved, unresolved_ids = _resolve_model_evidence_span_ids(raw_result, evidence_spans)
            errors = unresolved_ids + _model_evidence_errors(markdown, resolved)
            categories = resolved.get("categories") or []
            bilingual = resolved.get("bilingual_metadata") or {}
            primary = resolved.get("primary_category")
            category_error = None
            if (
                not categories
                or categories[0].get("key") != primary
                or any(bilingual.get(lang, {}).get("category") != primary for lang in ("zh", "en"))
            ):
                category_error = "primary_category, categories[0].key, and bilingual_metadata categories must match."
            return resolved, list(dict.fromkeys(errors)), category_error

        model_result, invalid_evidence, category_error = resolve_model_result(raw_model_result)
        if invalid_evidence or category_error:
            require_catalog(send=True)
            raw_model_result = _run_model(
                markdown,
                article.get("title") or article["url"],
                Path(config["state_root"]).expanduser().resolve(),
                f"{existing['content_version_id']}_{md_sha[:16]}",
                config.get("codex_executable"),
                evidence_feedback=invalid_evidence or None,
                category_feedback=category_error,
                evidence_spans=evidence_spans,
            )
            model_result, invalid_evidence, category_error = resolve_model_result(raw_model_result)
            if invalid_evidence:
                raise RuntimeErrorSafe(
                    "model evidence failed the exact Markdown quote check after one correction attempt: "
                    + ", ".join(invalid_evidence)
                )
            if category_error:
                raise RuntimeErrorSafe(
                    f"model category check failed after one correction attempt: {category_error}"
                )
        if model_result.get("primary_category") not in _load_category_keys():
            raise RuntimeErrorSafe("model returned a noncanonical primary category")
        require_catalog()
        saved = save_live_enrichment(
            content_version_id=existing["content_version_id"],
            markdown_text_variant_id=existing["markdown_text_variant_id"],
            markdown_sha256=md_sha,
            primary_category=model_result["primary_category"],
            bilingual_metadata=model_result["bilingual_metadata"],
            categories=model_result["categories"],
            date_facts=model_result["date_facts"],
            date_review_status=model_result["date_review_status"],
            date_review_reason=model_result.get("date_review_reason"),
            date_review_unresolved=model_result["date_review_unresolved"],
            recipe=RECIPE,
            run_id=f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{existing['content_version_id']}",
            database_url=hub,
            _catalog_target="codex-cli",
        )
        if not saved.get("success"):
            raise RuntimeErrorSafe(
                "Hub enrichment writer did not confirm the metadata and annotation"
            )
        existing = content_hub_read_version(article["url"], raw_sha, hub)
        if not existing or not _valid_existing_enrichment(existing):
            raise RuntimeErrorSafe("Hub enrichment version/hash readback failed")
        newly_enriched = True
    if not newly_enriched:
        require_catalog(reuse=True)
    annotation = existing["annotation"]
    categories = annotation.get("categories") or []
    category_keys = [item.get("key") for item in categories if isinstance(item, dict)]
    source_primary_category = str(annotation.get("source_primary_category") or "")
    return (
        {
            **article,
            **(
                {
                    key: existing[key]
                    for key in (
                        "source_key",
                        "source_override_key",
                        "registry_version",
                        "registry_sha256",
                    )
                }
                if existing.get("registry_version") is not None
                else {}
            ),
            "source_registry_targets": existing.get("source_registry_targets"),
            "markdown": existing["markdown"],
            "content_version_id": existing["content_version_id"],
            "markdown_text_variant_id": existing["markdown_text_variant_id"],
            "markdown_sha256": existing["markdown_sha256"],
            "hub_markdown_sha256": existing.get("hub_markdown_sha256"),
            "hub_markdown_sha256_kind": existing.get("hub_markdown_sha256_kind"),
            "annotation": annotation,
            "bilingual_metadata": existing["bilingual_metadata"],
            "categories": categories,
            "date_facts": annotation.get("date_facts") or {},
            "date_review_status": annotation.get("date_review_status"),
            "date_review_reason": annotation.get("date_review_reason"),
            "date_review_unresolved": annotation.get("date_review_unresolved") or [],
            "source_primary_category": source_primary_category,
            "source_signature": annotation.get("source_signature"),
            "result_sha256": annotation.get("result_sha256"),
            "ai_candidate": bool(
                category_keys and category_keys[0] == "AI" and source_primary_category == "AI"
            ),
            "legacy_hub_annotation": not newly_enriched,
            **(
                {"requires_derivative_repair": True}
                if existing.get("requires_derivative_repair")
                else {}
            ),
        },
        new_version,
        newly_enriched,
    )


def _target_ack_key(target: str, item: dict[str, Any]) -> str:
    return f"{target}:{item['content_version_id']}:{item['raw_sha256']}"


def _queue_catalog_ready_followup(state, item):
    key = _file_key(item["url"], item["raw_sha256"])
    article = state.get("articles", {}).get(key) or {}
    if article.get("catalog_material_origin"):
        state.setdefault("catalog_material_pending", {}).setdefault(key, {})


def _target_needs_item(state: dict[str, Any], target: str, item: dict[str, Any]) -> bool:
    ack = state["target_acks"].get(_target_ack_key(target, item))
    if ack and ack.get("ack_unknown"):
        return False  # An unconfirmed delivery needs independent readback before any resend.
    return not (
        isinstance(ack, dict)
        and ack.get("status") == "acknowledged"
        and ack.get("metadata_fingerprint") == _target_metadata_fingerprint(item)
    )


def _pending_target_attempt(state, target, item):
    key = _target_ack_key(target, item)
    prior = state["target_acks"].get(key) or {}
    fingerprint = _target_metadata_fingerprint(item)
    if prior.get("status") != "pending" or prior.get("metadata_fingerprint") != fingerprint:
        state["target_acks"][key] = {
            "status": "pending",
            "metadata_fingerprint": fingerprint,
            "ready_pending": True,
            **{field: prior[field] for field in ("ack", "backlog_write") if field in prior},
        }


def _target_receipts(state, target, items, reply, reviews):
    """Only an ACK of the actual authorized transfer can retest an earlier channel failure."""
    by_version = {
        (row.get("content_version_id"), row.get("raw_sha256")): row
        for row in reply.get("acknowledgements") or []
    }
    submitted = set(reply.get("_rights_submitted") or [])
    failures = [row for row in reply.get("failures") or [] if isinstance(row, dict)]
    failed_urls = {row.get("url") for row in failures if not row.get("rights_issue")}
    blocked = {
        (issue["url"], issue["source_version"]): issue
        for failure in failures
        if (issue := failure.get("rights_issue"))
    }
    accepted = {}
    for item in items:
        key = _target_ack_key(target, item)
        prior = state["target_acks"].get(key) or {}
        issue = blocked.get((item["url"], item["raw_sha256"]))
        if issue and issue["target"] == target:
            pending = prior.setdefault("rights_issues", [])
            if issue not in pending:
                pending.append(issue)
            reviews.append(issue)
            continue
        if prior.get("rights_issues") and key not in submitted:
            continue
        ack = by_version.get((item["content_version_id"], item["raw_sha256"]))
        confirmed = (
            ack
            and ack.get("status") in {"written", "already_current"}
            and ack.get("metadata_fingerprint") == _target_metadata_fingerprint(item)
            and (
                item.get("registry_version") is None
                or (
                    "source_override_key" in ack
                    and (
                        item.get("source_override_key") is None
                        or bool(ack.get("source_correction_receipt_id"))
                    )
                    and all(
                        ack.get(field) == item.get(field)
                        for field in (
                            "source_key",
                            "source_override_key",
                            "registry_version",
                            "registry_sha256",
                        )
                    )
                )
            )
        )
        if key in submitted:
            if item["url"] in failed_urls:
                continue
            if (
                not confirmed
                or ack.get("url") != item["url"]
                or reply.get("target", target) != target
                or reply.get("_transport") == "unknown"
                or reply.get("error")
            ):
                prior.update(ack_unknown=True, ready_pending=False)
                continue
        if confirmed:
            retested = [
                {**issue, "status": "retested"}
                for issue in prior.get("rights_issues", [])
                if issue.get("url") == item["url"]
                and issue.get("source_version") == item["raw_sha256"]
                and issue.get("target") == target
                and issue.get("language") in (*_TARGET_LANGUAGES, None)
                and issue.get("action") in _TARGET_TRANSFER + _TARGET_PUBLIC
                and prior.get("metadata_fingerprint") == ack["metadata_fingerprint"]
            ]
            reviews.extend(retested)
            accepted[key] = (ack, retested)
    return accepted


def _pending_ready_articles(
    state: dict[str, Any], target: str, items: Iterable[dict[str, Any]]
) -> list[tuple[str, str]]:
    return [
        (item["url"], item["raw_sha256"])
        for item in items
        if state["target_acks"].get(_target_ack_key(target, item), {}).get("ready_pending")
    ]


def _read_unknown_deliveries(config, state, target, items, reviews, *, backlog=False):
    """Reconcile only uncertain deliveries. Missing responses are never proof of absence."""
    pending = {}
    for item in items:
        key = _target_ack_key(target, item)
        prior = state["target_acks"].get(key) or {}
        if prior.get("ack_unknown") and prior.get(
            "metadata_fingerprint"
        ) == _target_metadata_fingerprint(item):
            pending[key] = item
    if not pending:
        return
    identities = {
        key: {
            **{
                k: item[k]
                for k in (
                    "url",
                    "content_version_id",
                    "raw_sha256",
                    "markdown_sha256",
                    "source_key",
                    "source_override_key",
                    "registry_version",
                    "registry_sha256",
                    "legacy_hub_annotation",
                )
                if k in item
            },
            "metadata_fingerprint": state["target_acks"][key]["metadata_fingerprint"],
        }
        for key, item in pending.items()
    }
    try:
        reply = _invoke_target_worker(
            config,
            target,
            {
                "schema_version": 1,
                "operation": "read_article_delivery",
                "target": target,
                "versions": list(identities.values()),
            },
        )
    except (RuntimeErrorSafe, OSError, subprocess.TimeoutExpired):
        return
    if (
        not isinstance(reply, dict)
        or reply.get("schema_version") != 1
        or reply.get("target") != target
        or reply.get("error")
        or reply.get("_transport") == "unknown"
    ):
        return
    responses = reply.get("acknowledgements") or []
    for key, item in pending.items():
        prior = state["target_acks"][key]
        identity = identities[key]
        matches = [
            row
            for row in responses
            if isinstance(row, dict) and row.get("content_version_id") == item["content_version_id"]
        ]
        if identity in (reply.get("absent") or []):
            if not matches:
                prior.pop("ack_unknown")
            continue
        if (
            len(matches) != 1
            or matches[0].get("status") != "already_current"
            or matches[0].get("markdown_sha256") != item["markdown_sha256"]
        ):
            continue
        verified = _target_receipts(
            state,
            target,
            [item],
            {**reply, "_rights_submitted": [key], "acknowledgements": matches},
            reviews,
        )
        if key not in verified:
            continue
        ack, retested = verified[key]
        state["target_acks"][key] = {
            "status": "acknowledged",
            "metadata_fingerprint": ack["metadata_fingerprint"],
            "ready_pending": ack.get("ready_status") != "succeeded",
            "ack": ack,
            "ack_received_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            **({"rights_retested": retested} if backlog and retested else {}),
        }
        _queue_catalog_ready_followup(state, item)
    _atomic_json(_state_path_for_data(state), state)


def _target_metadata_fingerprint(item: dict[str, Any]) -> str:
    value = {
        key: item.get(key)
        for key in (
            "content_version_id",
            "raw_sha256",
            "markdown_text_variant_id",
            "markdown_sha256",
            "hub_markdown_sha256",
            "hub_markdown_sha256_kind",
            "source_site",
            "bilingual_metadata",
            "categories",
            "source_primary_category",
            "date_facts",
            "date_review_status",
            "date_review_reason",
            "date_review_unresolved",
            "source_signature",
            "result_sha256",
        )
    }
    if item.get("registry_version") is not None:
        value.update(
            {
                key: item.get(key)
                for key in (
                    "source_key",
                    "source_override_key",
                    "registry_version",
                    "registry_sha256",
                )
            }
        )
    publication_date = (item.get("date_facts") or {}).get("publication_date")
    projected_date = publication_date.get("value") if isinstance(publication_date, dict) else None
    # Keep the historical fingerprint for unknown dates; a verified date must
    # invalidate old acknowledgements so target published_time is backfilled.
    if projected_date is not None:
        value["published_time"] = projected_date
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _invoke_target_worker(
    config: dict[str, Any], target: str, payload: dict[str, Any]
) -> dict[str, Any]:
    if payload.get("operation") == "apply_weekly_publication":
        ledger = _runtime_rights(config)
        if ledger and (originals := ledger.weekly_inputs(payload["bundle"])):
            for language in ("zh", "en"):
                ledger.require(originals, ["send_text"], target, language)
                ledger.require(
                    originals,
                    ["publish_analysis", "publish_summary"],
                    target,
                    language,
                    audience="public",
                )
    target_cfg = config["targets"].get(target)
    if not isinstance(target_cfg, dict) or not target_cfg.get("host"):
        raise RuntimeErrorSafe(f"target {target} has no configured SSH host")
    worker_code = TARGET_WORKER.read_bytes()
    b64_code = base64.b64encode(worker_code).decode("ascii")
    one_shot = (
        b64_code + "\n" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    container = str(target_cfg.get("container") or "ai-api")
    remote_python = 'import sys,base64;exec(compile(base64.b64decode(sys.stdin.readline()),"<local-target-worker>","exec"))'
    remote_tokens = (["sudo", "-n"] if target_cfg.get("sudo") is True else []) + [
        "docker",
        "exec",
        "-i",
        container,
        "python",
        "-c",
        remote_python,
    ]
    remote = shlex.join(remote_tokens)
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=20",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                str(target_cfg["host"]),
                remote,
            ],
            input=one_shot,
            text=True,
            capture_output=True,
            timeout=int(target_cfg.get("timeout_seconds") or 21600),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeErrorSafe(
            f"{target} target worker could not complete: {type(exc).__name__}"
        ) from exc
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        message = f"{target} target worker returned no JSON result (exit {result.returncode})"
        details: dict[str, Any] = {"exit_code": result.returncode}
        stderr = result.stderr.strip()
        if stderr:
            details["stderr"] = stderr[-2000:]
        stdout = result.stdout.strip()
        if stdout:
            details["stdout_tail"] = stdout[-1000:]
        raise _TargetWorkerFailure(
            target,
            {"target": None, "error": message, "error_details": details},
            message,
        )
    try:
        reply = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        message = f"{target} target worker returned malformed JSON"
        details = {"parse_error": str(exc), "exit_code": result.returncode}
        stderr = result.stderr.strip()
        if stderr:
            details["stderr"] = stderr[-2000:]
        details["stdout_tail"] = result.stdout[-1000:]
        raise _TargetWorkerFailure(
            target,
            {"target": None, "error": message, "error_details": details},
            message,
        ) from exc
    if isinstance(reply, dict) and reply.get("error"):
        raise _TargetWorkerFailure(target, reply, str(reply["error"]))
    if (
        result.returncode not in (0, 2)
        or not isinstance(reply, dict)
        or reply.get("target") != target
    ):
        raise _TargetWorkerFailure(
            target, {}, "target worker did not confirm its own target identity"
        )
    return reply


ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES = 512 * 1024
ARTICLE_INTERPRETATION_STREAM_TIMEOUT_SECONDS = 930.0
ARTICLE_INTERPRETATION_STREAM_CALLS_PER_STAGE = 6
ARTICLE_INTERPRETATION_STREAM_MAX_RESULT_BYTES = 256 * 1024


def _article_interpretation_target_command(
    config: dict[str, Any], target: str
) -> tuple[list[str], dict[str, Any]]:
    target_cfg = (config.get("targets") or {}).get(target)
    if not isinstance(target_cfg, dict) or not target_cfg.get("host"):
        raise RuntimeErrorSafe(f"target {target} has no configured SSH host")
    container = str(target_cfg.get("container") or "ai-api")
    remote_tokens = (["sudo", "-n"] if target_cfg.get("sudo") is True else []) + [
        "docker",
        "exec",
        "-i",
        container,
        "python",
        "-c",
        'import sys,base64;exec(compile(base64.b64decode(sys.stdin.readline()),"<local-target-worker>","exec"))',
    ]
    remote = shlex.join(remote_tokens)
    ssh = shutil.which("ssh")
    if not ssh:
        raise RuntimeErrorSafe("SSH client is unavailable")
    return (
        [
            ssh,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=20",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            str(target_cfg["host"]),
            remote,
        ],
        target_cfg,
    )


def _invoke_article_interpretation_target_worker(
    config: dict[str, Any], target: str, payload: dict[str, Any]
) -> dict[str, Any]:
    command, target_cfg = _article_interpretation_target_command(config, target)
    encoded_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded_payload.encode("utf-8")) > ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES:
        return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
    worker_code = TARGET_WORKER.read_bytes()
    one_shot = base64.b64encode(worker_code).decode("ascii") + "\n" + encoded_payload + "\n"
    try:
        result = subprocess.run(
            command,
            input=one_shot,
            text=True,
            capture_output=True,
            timeout=min(int(target_cfg.get("timeout_seconds") or 120), 180),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
    try:
        reply = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
    expected_target = (
        payload.get("target")
        if payload.get("operation") == "record_article_interpretation_target_ack"
        else target
    )
    if not isinstance(reply, dict) or reply.get("target") != expected_target:
        return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
    if result.returncode not in (0, 2):
        return {"target": target, "_transport": "unknown", "error": "target_ack_unknown"}
    if "error" in reply:
        error = reply.get("error")
        if not isinstance(error, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", error):
            error = "target_operation_failed"
        return {"target": target, "error": error}
    return reply


async def _terminate_article_interpretation_stream(process) -> None:
    from ai_actuarial.article_interpretations import _terminate_codex_process_tree

    await _terminate_codex_process_tree(process)


async def _run_article_interpretation_stream_async(
    config: dict[str, Any],
    *,
    generator: Any,
    round_key: str,
    retry_id: str | None = None,
    file_url: str | None = None,
) -> dict[str, Any]:
    if file_url is not None:
        file_url = _validate_article_interpretation_file_url(file_url)
    command, target_cfg = _article_interpretation_target_command(config, "china")
    worker_code = base64.b64encode(TARGET_WORKER.read_bytes()).decode("ascii")
    route = getattr(generator, "runtime", None)
    if (
        route is None
        or getattr(route, "backend", None) != "codex-cli"
        or not getattr(route, "model", None)
        or not getattr(route, "reasoning_effort", None)
    ):
        raise RuntimeErrorSafe("article interpretation Codex route is not configured")
    request = {
        "schema_version": 1,
        "operation": "run_article_interpretation_stream",
        "target": "china",
        "round_key": round_key,
        "retry_id": retry_id,
        "backend": route.backend,
        "requested_model": route.model,
        "reasoning_effort": route.reasoning_effort,
    }
    if file_url is not None:
        request["file_url"] = file_url
    request_line = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    if len(request_line.encode("utf-8")) > ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES:
        raise RuntimeErrorSafe("article interpretation stream request is too large")
    options: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.DEVNULL,
        "limit": ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        options["start_new_session"] = True
    process = await asyncio.create_subprocess_exec(*command, **options)
    configured_timeout = target_cfg.get("timeout_seconds")
    target_timeout = (
        ARTICLE_INTERPRETATION_STREAM_TIMEOUT_SECONDS
        if configured_timeout is None
        else float(configured_timeout)
    )
    deadline = time.monotonic() + min(
        ARTICLE_INTERPRETATION_STREAM_TIMEOUT_SECONDS,
        max(30.0, target_timeout),
    )
    prompt_counts = {"generation": 0, "english_translation": 0}
    complete = False
    try:
        process.stdin.write((worker_code + "\n" + request_line + "\n").encode("utf-8"))
        await asyncio.wait_for(
            process.stdin.drain(), timeout=min(20.0, deadline - time.monotonic())
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeErrorSafe("article interpretation round deadline reached")
            try:
                raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
            except (asyncio.TimeoutError, ValueError, OSError):
                raise RuntimeErrorSafe("article interpretation stream was interrupted") from None
            if not raw or len(raw) > ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES:
                raise RuntimeErrorSafe("article interpretation stream was interrupted")
            try:
                event = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RuntimeErrorSafe(
                    "article interpretation stream returned an invalid event"
                ) from None
            if not isinstance(event, dict) or event.get("schema_version") != 1:
                raise RuntimeErrorSafe("article interpretation stream returned an invalid event")
            event_type = event.get("event")
            if event_type == "failure":
                code = event.get("code")
                safe_code = (
                    code
                    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,80}", code)
                    else "article_interpretation_stream_failed"
                )
                return {"status": "failed", "error": safe_code}
            if event_type == "complete":
                generation = event.get("generation")
                route = event.get("route")
                locales = event.get("locale_settings")
                if (
                    not isinstance(generation, dict)
                    or not isinstance(route, dict)
                    or not isinstance(locales, dict)
                    or any(
                        type(locales.get(key)) is not bool
                        for key in (
                            "english_translation_enabled",
                            "english_proxy_enabled",
                        )
                    )
                ):
                    raise RuntimeErrorSafe(
                        "article interpretation stream returned an invalid receipt"
                    )
                exit_code = await asyncio.wait_for(process.wait(), timeout=5.0)
                if exit_code != 0:
                    raise RuntimeErrorSafe(
                        "article interpretation stream did not confirm completion"
                    )
                complete = True
                if file_url is not None:
                    generation = dict(generation)
                    generation["cumulative_outer_attempts"] = generation.get("outer_attempts", 0)
                    generation["outer_attempts"] = prompt_counts["generation"]
                return {
                    "status": str(generation.get("status") or "failed"),
                    "generation": generation,
                    "english_translation": event.get("english_translation"),
                    "route": route,
                    "locale_settings": {
                        "english_translation_enabled": locales["english_translation_enabled"],
                        "english_proxy_enabled": locales["english_proxy_enabled"],
                    },
                }
            if event_type != "prompt":
                raise RuntimeErrorSafe("article interpretation stream returned an invalid event")
            stage = event.get("stage")
            if stage not in prompt_counts:
                raise RuntimeErrorSafe("article interpretation stream stage is invalid")
            prompt_counts[stage] += 1
            if prompt_counts[stage] > ARTICLE_INTERPRETATION_STREAM_CALLS_PER_STAGE:
                raise RuntimeErrorSafe(
                    "article interpretation stream exceeded its outer call limit"
                )
            request_id = event.get("request_id")
            messages = event.get("messages")
            timeout_seconds = event.get("timeout_seconds")
            if (
                not isinstance(request_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", request_id)
                or not isinstance(messages, list)
                or not 1 <= len(messages) <= 4
                or type(timeout_seconds) not in (int, float)
                or not math.isfinite(float(timeout_seconds))
                or not 0 < float(timeout_seconds) <= 240
                or any(
                    not isinstance(message, dict)
                    or message.get("role") not in {"system", "user", "assistant"}
                    or not isinstance(message.get("content"), str)
                    for message in messages
                )
            ):
                raise RuntimeErrorSafe("article interpretation prompt event is invalid")
            if sum(len(message["content"].encode("utf-8")) for message in messages) > 128 * 1024:
                raise RuntimeErrorSafe("article interpretation prompt event is too large")
            response: dict[str, Any]
            try:
                request_deadline = min(deadline, time.monotonic() + float(timeout_seconds))
                request_remaining = request_deadline - time.monotonic()
                if request_remaining <= 0:
                    raise TimeoutError("article interpretation request deadline reached")
                result = await asyncio.wait_for(
                    generator.generate(messages, deadline=request_deadline),
                    timeout=request_remaining,
                )
                if (
                    not isinstance(result, str)
                    or len(result.encode("utf-8")) > ARTICLE_INTERPRETATION_STREAM_MAX_RESULT_BYTES
                ):
                    raise RuntimeErrorSafe("Codex result exceeds the stream size limit")
                response = {
                    "schema_version": 1,
                    "event": "result",
                    "request_id": request_id,
                    "result": result,
                }
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    raise
                from ai_actuarial.chatbot.exceptions import (
                    LLMAuthenticationError,
                    LLMTimeoutError,
                )

                response = {
                    "schema_version": 1,
                    "event": "provider_error",
                    "request_id": request_id,
                    "kind": (
                        "authentication"
                        if isinstance(exc, LLMAuthenticationError)
                        else (
                            "timeout"
                            if isinstance(exc, (TimeoutError, LLMTimeoutError))
                            else "provider"
                        )
                    ),
                }
            encoded_response = json.dumps(
                response, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            if len(encoded_response) > ARTICLE_INTERPRETATION_STREAM_EVENT_BYTES:
                raise RuntimeErrorSafe("article interpretation result event is too large")
            process.stdin.write(encoded_response + b"\n")
            await asyncio.wait_for(
                process.stdin.drain(),
                timeout=max(0.1, min(20.0, deadline - time.monotonic())),
            )
    except BaseException:
        await _terminate_article_interpretation_stream(process)
        raise
    finally:
        if not complete and process.returncode is None:
            await _terminate_article_interpretation_stream(process)
        if process.stdin and not process.stdin.is_closing():
            process.stdin.close()
            try:
                await process.stdin.wait_closed()
            except (BrokenPipeError, OSError):
                pass


def _run_article_interpretation_stream(
    config: dict[str, Any],
    *,
    generator: Any,
    round_key: str,
    retry_id: str | None = None,
    file_url: str | None = None,
) -> dict[str, Any]:
    stream_args = {"generator": generator, "round_key": round_key, "retry_id": retry_id}
    if file_url is not None:
        stream_args["file_url"] = file_url
    return asyncio.run(
        _run_article_interpretation_stream_async(
            config,
            **stream_args,
        )
    )


def _sync_saved_remote_article_interpretations(
    config: dict[str, Any],
    *,
    limit: int = 3,
    interpretation_id: str | None = None,
    invoke: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not 1 <= int(limit) <= 3:
        raise RuntimeErrorSafe("interpretation sync limit must be between 1 and 3")
    invoke = invoke or _invoke_article_interpretation_target_worker
    request = {
        "schema_version": 1,
        "operation": "list_article_interpretation_sync_candidates",
        "target": "china",
        "limit": int(limit),
    }
    if interpretation_id is not None:
        request["interpretation_id"] = interpretation_id
    listed = invoke(config, "china", request)
    if (
        listed.get("_transport") == "unknown"
        or listed.get("operation") != "list_article_interpretation_sync_candidates"
        or listed.get("target") != "china"
        or not isinstance(listed.get("drafts"), list)
        or not isinstance(listed.get("issues"), list)
    ):
        return {
            "schema_version": 1,
            "status": "partial",
            "all_targets_acknowledged": False,
            "more_pending": False,
            "drafts": [],
            "issues": [{"status": "unknown", "error": "china_candidate_read_unknown"}],
            "generation_calls": 0,
        }
    results = [
        {
            key: issue[key]
            for key in ("interpretation_id", "identity", "status", "target", "locale", "error")
            if key in issue
        }
        for issue in listed["issues"]
        if isinstance(issue, dict)
    ]
    from ai_actuarial.local_collection_target_worker import (
        _interpretation_identity,
        _interpretation_locale_digest,
        _interpretation_reader_fields,
        _interpretation_source_identity,
        _interpretation_source_projection_digest,
        _InterpretationTargetFailure,
    )

    for item in listed["drafts"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("identity"), dict)
            or not isinstance(item.get("source_identity"), dict)
            or not isinstance(item.get("draft"), dict)
            or not isinstance(item.get("locales"), dict)
        ):
            results.append({"status": "failed", "error": "candidate_identity_invalid"})
            continue
        identity = item["identity"]
        source_identity = item["source_identity"]
        draft = item["draft"]
        try:
            current_identity = _interpretation_identity(draft)
            current_source_identity = _interpretation_source_identity(current_identity, draft)
            if identity != current_identity or source_identity != current_source_identity:
                raise _InterpretationTargetFailure("interpretation_identity_conflict")
            expected_locales = {"zh"}
            translation = draft.get("english_translation")
            if isinstance(translation, dict) and translation.get("status") == "ready":
                expected_locales.add("en")
            if set(item["locales"]) != expected_locales:
                raise _InterpretationTargetFailure("candidate_locale_set_mismatch")
            locale_data = {}
            for locale, supplied in item["locales"].items():
                digest = _interpretation_locale_digest(draft, locale)
                fields = _interpretation_reader_fields(draft, locale)
                if (
                    not isinstance(supplied, dict)
                    or supplied.get("locale_digest") != digest
                    or supplied.get("reader_fields") != fields
                ):
                    raise _InterpretationTargetFailure("candidate_locale_identity_mismatch")
                locale_data[locale] = {"locale_digest": digest, "reader_fields": fields}
        except _InterpretationTargetFailure as exc:
            results.append(
                {
                    "interpretation_id": identity.get("interpretation_id"),
                    "status": "failed",
                    "error": exc.code,
                }
            )
            continue

        target_states = item.get("targets") if isinstance(item.get("targets"), dict) else {}
        target_results: dict[str, Any] = {}
        for target in ("china", "overseas"):
            saved_locales = target_states.get(target)
            if not isinstance(saved_locales, dict):
                saved_locales = {}
            locale_results = {}
            for locale in ("zh", "en"):
                data = locale_data.get(locale)
                if data is None:
                    continue
                expected_digest = data["locale_digest"]
                expected_fields = data["reader_fields"]
                state = saved_locales.get(locale)
                if not isinstance(state, dict):
                    state = {"status": "pending"}
                if state.get("status") == "conflict":
                    locale_results[locale] = {
                        "status": "failed",
                        "error": state.get("error") or "target_receipt_identity_conflict",
                    }
                    continue
                if (
                    state.get("status") == "acknowledged"
                    and state.get("source_identity") == source_identity
                    and state.get("locale_digest") == expected_digest
                    and state.get("reader_fields") == expected_fields
                ):
                    locale_results[locale] = {
                        "status": "acknowledged",
                        "target_status": state.get("target_status"),
                        "locale_digest": expected_digest,
                        "reader_fields": expected_fields,
                    }
                    continue

                ack_request = {
                    "schema_version": 1,
                    "operation": "record_article_interpretation_target_ack",
                    "target": target,
                    "source_identity": source_identity,
                    "locale": locale,
                    "locale_digest": expected_digest,
                    "draft_sha256": identity["draft_sha256"],
                }
                reserved = invoke(
                    config,
                    "china",
                    {
                        **ack_request,
                        "status": "unknown",
                        "error": "target_ack_unknown",
                    },
                )
                if reserved.get("_transport") == "unknown":
                    locale_results[locale] = {
                        "status": "unknown",
                        "error": "target_ack_unknown",
                    }
                    continue
                if reserved.get("error"):
                    locale_results[locale] = {
                        "status": "failed",
                        "error": str(reserved["error"]),
                    }
                    continue
                if (
                    reserved.get("status") == "acknowledged"
                    and reserved.get("source_identity") == source_identity
                    and reserved.get("locale") == locale
                    and reserved.get("locale_digest") == expected_digest
                    and reserved.get("reader_fields") == expected_fields
                ):
                    locale_results[locale] = {
                        "status": "acknowledged",
                        "target_status": reserved.get("target_status"),
                        "locale_digest": expected_digest,
                        "reader_fields": expected_fields,
                    }
                    continue

                ledger = _runtime_rights(config)
                controlled = ledger and ledger.entry(identity["file_url"])
                wire = draft
                if controlled:
                    try:
                        inputs = [(identity["file_url"], identity["raw_sha256"])]
                        ledger.require(inputs, ["send_text"], target, locale)
                        control_readback = (
                            _sync_rights(config, ledger, only_target=target).get(target) or {}
                        )
                        if not control_readback.get("authority_current") or control_readback.get(
                            "pending"
                        ):
                            raise RightsPending("send_text", target, "site controls unavailable")
                        revision = control_readback["rights_revision"]
                        ledger.require(inputs, ["send_text"], target, locale, anchor=revision)
                        ledger.require(
                            inputs,
                            ["publish_analysis" if locale == "zh" else "publish_translation"],
                            target,
                            locale,
                            audience="public",
                            anchor=revision,
                        )
                    except RightsPending:
                        locale_results[locale] = {"status": "failed", "error": "rights_review"}
                        continue
                    if locale == "zh":
                        wire = {k: v for k, v in draft.items() if k != "english_translation"}
                reply = None
                expected_sha = (
                    _interpretation_source_projection_digest(draft)
                    if locale == "zh"
                    else identity["draft_sha256"]
                )
                if state.get("status") == "unknown":
                    reply = invoke(
                        config,
                        target,
                        {**ack_request, "operation": "read_article_interpretation_target"},
                    )
                    if (
                        reply.get("status") == "missing"
                        and reply.get("source_identity") == source_identity
                        and reply.get("locale") == locale
                        and reply.get("target") == target
                        and not reply.get("error")
                        and not reply.get("_transport")
                    ):
                        reply = None
                reading_back = reply is not None
                if reply is None:
                    if controlled and locale == "en":
                        # The current English wire includes the complete Chinese source draft.
                        try:
                            ledger.require(inputs, ["send_text"], target, "zh", anchor=revision)
                        except RightsPending:
                            locale_results[locale] = {"status": "failed", "error": "rights_review"}
                            continue
                    expected_sha = _interpretation_identity(wire)["draft_sha256"]
                    reply = invoke(
                        config,
                        target,
                        {
                            "schema_version": 1,
                            "operation": "sync_article_interpretation",
                            "target": target,
                            "locale": locale,
                            "draft": wire,
                            **({"rights_revision": revision} if controlled else {}),
                        },
                    )
                result_state = "acknowledged"
                result_error = ""
                target_status = reply.get("status")
                if reply.get("_transport") == "unknown":
                    result_state, result_error = "unknown", "target_ack_unknown"
                elif reply.get("error"):
                    result_state, result_error = "failed", str(reply["error"])
                elif (
                    reply.get("target") != target
                    or reply.get("locale") != locale
                    or target_status not in {"verified", "inserted", "already_present", "updated"}
                    or reply.get("source_identity") != source_identity
                    or reply.get("locale_digest") != expected_digest
                    or reply.get("draft_sha256") != expected_sha
                    or reply.get("reader_fields") != expected_fields
                ):
                    result_state, result_error = "failed", "target_ack_locale_identity_mismatch"
                if reading_back and result_state != "acknowledged":
                    # Retain the existing unknown reservation until readback proves presence or absence.
                    result_state = "unknown"
                saved = invoke(
                    config,
                    "china",
                    {
                        **ack_request,
                        "status": result_state,
                        "target_status": target_status if result_state == "acknowledged" else None,
                        "error": result_error or None,
                        **(
                            {"reader_fields": expected_fields}
                            if result_state == "acknowledged"
                            else {}
                        ),
                    },
                )
                if saved.get("_transport") == "unknown":
                    locale_results[locale] = {
                        "status": "unknown",
                        "error": "target_ack_unknown",
                    }
                elif saved.get("error"):
                    locale_results[locale] = {
                        "status": "failed",
                        "error": str(saved["error"]),
                    }
                elif (
                    saved.get("status") == "acknowledged"
                    and saved.get("source_identity") == source_identity
                    and saved.get("locale") == locale
                    and saved.get("locale_digest") == expected_digest
                    and saved.get("draft_sha256") == identity["draft_sha256"]
                    and saved.get("reader_fields") == expected_fields
                ):
                    locale_results[locale] = {
                        "status": "acknowledged",
                        "target_status": saved.get("target_status") or target_status,
                        "locale_digest": expected_digest,
                        "reader_fields": expected_fields,
                    }
                elif result_state != "acknowledged":
                    locale_results[locale] = {
                        "status": result_state,
                        "error": result_error or saved.get("error") or None,
                    }
                else:
                    locale_results[locale] = {
                        "status": "failed",
                        "error": "target_ack_persist_unconfirmed",
                    }
            target_complete = all(
                result.get("status") == "acknowledged" for result in locale_results.values()
            )
            target_results[target] = {
                "status": "acknowledged" if target_complete else "partial",
                "locales": locale_results,
            }
        complete = all(
            target_results[target]["status"] == "acknowledged" for target in ("china", "overseas")
        )
        results.append(
            {
                "interpretation_id": identity.get("interpretation_id"),
                "identity": identity,
                "source_identity": source_identity,
                "status": "complete" if complete else "partial",
                "all_targets_acknowledged": complete,
                "locales": locale_data,
                "targets": target_results,
            }
        )
    more_pending = listed.get("more_pending") is True
    no_issues = not results and not listed["issues"] and not more_pending
    scan_complete = (
        listed.get("status") in {"complete", "no_candidates"}
        and listed.get("more_pending") is False
        and not listed["issues"]
    )
    all_acknowledged = scan_complete and all(
        item.get("all_targets_acknowledged") is True or item.get("status") == "already_acknowledged"
        for item in results
    )
    return {
        "schema_version": 1,
        "status": ("complete" if all_acknowledged else "no_candidates" if no_issues else "partial"),
        "all_targets_acknowledged": all_acknowledged,
        "more_pending": more_pending,
        "drafts": results,
        "issues": listed["issues"],
        "generation_calls": 0,
    }


def _article_interpretation_run_status(
    generation: dict[str, Any] | None,
    sync: dict[str, Any],
    *,
    sync_only: bool,
    english_translation: dict[str, Any] | None = None,
    english_translation_enabled: bool = False,
) -> str:
    if sync_only:
        return str(sync.get("status") or "partial")
    status = str((generation or {}).get("status") or "failed")
    if status == "interrupted":
        return "interrupted"
    if status in {"authentication", "provider_cleanup", "budget_exhausted", "failed"}:
        return "failed"
    if status in {"busy", "stopped"}:
        return status
    if any(
        slot.get("status") == "failed"
        for slot in ((generation or {}).get("slots") or [])
        if isinstance(slot, dict)
    ):
        return "partial"
    generation_slots = (generation or {}).get("slots") or []
    generation_interpretation = (generation or {}).get("interpretation")
    has_ready_chinese = any(
        slot.get("status") == "ready" for slot in generation_slots if isinstance(slot, dict)
    ) or (
        isinstance(generation_interpretation, dict)
        and generation_interpretation.get("status") == "ready"
    )
    english_slots = (english_translation or {}).get("slots") or []
    if (
        english_translation_enabled
        and has_ready_chinese
        and (
            not isinstance(english_translation, dict)
            or english_translation.get("status") != "complete"
            or any(
                slot.get("status") != "ready" for slot in english_slots if isinstance(slot, dict)
            )
            or not english_slots
        )
    ):
        return "partial"
    if sync.get("status") == "complete":
        return "complete" if status == "complete" else "partial"
    if sync.get("status") == "no_candidates" and status == "complete":
        if (
            has_ready_chinese
            and sync.get("all_targets_acknowledged") is True
            and sync.get("more_pending") is False
            and not sync.get("issues")
        ):
            return "complete"
        if all(
            slot.get("status") == "skipped" for slot in generation_slots if isinstance(slot, dict)
        ):
            return "no_candidates"
    return "partial"


def _validate_article_interpretation_file_url(file_url: str) -> str:
    if not isinstance(file_url, str) or not file_url.strip() or len(file_url) > 2048:
        raise RuntimeErrorSafe("article_interpretation_file_url_invalid")
    file_url = file_url.strip()
    try:
        parsed = urlsplit(file_url)
    except ValueError:
        raise RuntimeErrorSafe("article_interpretation_file_url_invalid") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeErrorSafe("article_interpretation_file_url_invalid")
    return file_url


def run_local_article_interpretations(
    target_config: dict[str, Any],
    *,
    generator: Any | None = None,
    sync_only: bool = False,
    retry_id: str | None = None,
    file_url: str | None = None,
    limit: int = 3,
    round_key: str | None = None,
    stream_function: Callable[..., dict[str, Any]] | None = None,
    sync_function: Callable[..., dict[str, Any]] | None = None,
    target_invoke: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not 1 <= int(limit) <= 3:
        raise RuntimeErrorSafe("interpretation sync limit must be between 1 and 3")
    if sync_only and retry_id:
        raise RuntimeErrorSafe("--sync-only and --retry-id are mutually exclusive")
    if file_url is not None and (sync_only or retry_id):
        raise RuntimeErrorSafe("--file-url is mutually exclusive with --sync-only and --retry-id")
    if file_url is not None:
        file_url = _validate_article_interpretation_file_url(file_url)
    generation = None
    route = {}
    if not sync_only:
        if generator is None:
            raise RuntimeErrorSafe("Codex article generator is not configured")
        route_value = getattr(generator, "runtime", None)
        receipt_metadata: Callable[[], dict[str, Any]] | None = getattr(
            route_value, "receipt_metadata", None
        )
        if callable(receipt_metadata):
            route = receipt_metadata()  # pylint: disable=not-callable
        round_key = round_key or dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        stream_kwargs = {
            "generator": generator,
            "round_key": round_key,
            "retry_id": retry_id,
        }
        if file_url is not None:
            stream_kwargs["file_url"] = file_url
        generation = (stream_function or _run_article_interpretation_stream)(
            target_config, **stream_kwargs
        )
    manual_interpretation_id = None
    if file_url is not None:
        receipt = (generation or {}).get("generation")
        if (
            isinstance(receipt, dict)
            and receipt.get("status") == "complete"
            and type(receipt.get("outer_attempts")) is int
            and receipt["outer_attempts"] > 0
        ):
            ready_ids = [
                slot["interpretation_id"]
                for slot in receipt.get("slots", [])
                if isinstance(slot, dict)
                and slot.get("status") == "ready"
                and isinstance(slot.get("interpretation_id"), str)
                and slot["interpretation_id"].strip()
            ]
            if len(ready_ids) == 1:
                manual_interpretation_id = ready_ids[0]
    if file_url is not None and manual_interpretation_id is None:
        sync = {
            "schema_version": 1,
            "status": "no_candidates",
            "all_targets_acknowledged": False,
            "more_pending": False,
            "drafts": [],
            "issues": [],
            "generation_calls": 0,
        }
    else:
        sync_kwargs = {"limit": limit, "invoke": target_invoke}
        if manual_interpretation_id is not None:
            sync_kwargs["interpretation_id"] = manual_interpretation_id
        sync = (sync_function or _sync_saved_remote_article_interpretations)(
            target_config, **sync_kwargs
        )
    generation_receipt = (generation or {}).get("generation") or (
        {"status": (generation or {}).get("status"), "error": (generation or {}).get("error")}
        if generation is not None
        else {}
    )
    outer_attempts = int(generation_receipt.get("outer_attempts") or 0)
    return {
        "schema_version": 1,
        "status": _article_interpretation_run_status(
            generation_receipt if generation is not None else None,
            sync,
            sync_only=sync_only,
            english_translation=(generation or {}).get("english_translation"),
            english_translation_enabled=((generation or {}).get("locale_settings") or {}).get(
                "english_translation_enabled"
            )
            is True,
        ),
        "generation_calls": outer_attempts,
        "outer_attempts": outer_attempts,
        "internal_provider_requests": ("unknown/unmetered" if not sync_only else None),
        "backend": route,
        "generation": (
            generation_receipt
            if generation_receipt
            else {"status": "sync_only", "outer_attempts": 0}
        ),
        "english_translation": (generation or {}).get("english_translation"),
        "locale_settings": (generation or {}).get("locale_settings"),
        "sync": sync,
    }


def _run_article_interpretations_command(args) -> dict[str, Any]:
    file_url = getattr(args, "file_url", None)
    if file_url is not None:
        file_url = _validate_article_interpretation_file_url(file_url)
    target_config = _load_config(args.config.resolve())
    generator = None
    if not args.sync_only:
        interpretation_config = target_config.get("article_interpretation")
        if not isinstance(interpretation_config, dict):
            interpretation_config = {}
        route_config = {
            key: interpretation_config.get(key) for key in ("backend", "model", "reasoning_effort")
        }
        if any(value is None for value in route_config.values()):
            raise RuntimeErrorSafe("article_interpretation_codex_route_missing")
        try:
            from ai_actuarial.article_interpretations import create_codex_article_generator

            generator = create_codex_article_generator(route_config)
        except ValueError as error:
            raise RuntimeErrorSafe(str(error)) from None
        except Exception:
            raise RuntimeErrorSafe("Codex CLI backend is unavailable or not logged in") from None
    try:
        return run_local_article_interpretations(
            target_config,
            generator=generator,
            sync_only=args.sync_only,
            retry_id=args.retry_id,
            file_url=file_url,
            limit=args.limit,
        )
    except RuntimeErrorSafe:
        raise
    except Exception:
        raise RuntimeErrorSafe("article interpretation run failed") from None


def _stream_target(
    config: dict[str, Any],
    target: str,
    items: list[dict[str, Any]],
    ready_pending: bool,
    *,
    preview: bool = False,
    ready_checks: list[tuple[str, str]] | None = None,
    original_derivative: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if any(
        item.get("registry_version") is not None
        and target not in (item.get("source_registry_targets") or [])
        for item in items
    ):
        raise RuntimeErrorSafe(
            f"{target} has not acknowledged the current Hub source dictionary; retry this target after registry sync"
        )
    if any(
        item.get("registry_version") is not None and "source_override_key" not in item
        for item in items
    ):
        raise RuntimeErrorSafe("fresh Hub source override state is required before dispatch")
    ledger = _runtime_rights(config) if items else None
    failures = []
    managed = []
    payload_items = []
    for item in items:
        if ledger and ledger.entry(item["url"]):
            try:
                _require_target(ledger, item, target, derivative=original_derivative is not None)
            except RightsPending as exc:
                failures.append(
                    {
                        "url": item["url"],
                        "error": str(exc),
                        "rights_issue": _rights_issue(item, exc),
                    }
                )
                continue
            managed.append(item)
        source_bytes = {}
        if original_derivative is None:
            raw = Path(item["artifact_path"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != item["raw_sha256"]:
                raise RuntimeErrorSafe("target source bytes changed after Hub validation")
            source_bytes["raw_bytes_b64"] = base64.b64encode(raw).decode("ascii")
        payload_items.append(
            {
                key: item.get(key)
                for key in (
                    "url",
                    "raw_sha256",
                    "markdown",
                    "markdown_sha256",
                    "hub_markdown_sha256",
                    "hub_markdown_sha256_kind",
                    "content_version_id",
                    "markdown_text_variant_id",
                    "bilingual_metadata",
                    "categories",
                    "date_facts",
                    "title",
                    "source_site",
                    "source_page_url",
                    "content_type",
                    "last_modified",
                    "etag",
                    "source_primary_category",
                    "date_review_status",
                    "date_review_reason",
                    "date_review_unresolved",
                    "source_signature",
                    "result_sha256",
                    "legacy_hub_annotation",
                )
            }
            | (
                {
                    key: item[key]
                    for key in (
                        "source_key",
                        "source_override_key",
                        "registry_version",
                        "registry_sha256",
                    )
                }
                if item.get("registry_version") is not None
                else {}
            )
            | (
                {"requires_derivative_repair": True}
                if item.get("requires_derivative_repair")
                else {}
            )
            | source_bytes
        )
    if managed:
        result = _sync_rights(config, ledger, only_target=target).get(target) or {}
        blocked = set()
        for item in managed:
            try:
                if (
                    not result.get("rights_revision")
                    or not result.get("authority_current")
                    or result.get("pending")
                    or result.get("error")
                ):
                    raise RightsPending("send_file", target, "control readback unavailable")
                _require_target(
                    ledger,
                    item,
                    target,
                    anchor=result["rights_revision"],
                    derivative=original_derivative is not None,
                )
            except RightsPending as exc:
                blocked.add((item["url"], item["raw_sha256"]))
                failures.append(
                    {
                        "url": item["url"],
                        "error": str(exc),
                        "rights_issue": _rights_issue(item, exc),
                    }
                )
        payload_items = [
            item for item in payload_items if (item["url"], item["raw_sha256"]) not in blocked
        ]
        protected = {(item["url"], item["raw_sha256"]) for item in managed}
        for outbound in payload_items:
            if (outbound["url"], outbound["raw_sha256"]) in protected:
                outbound["rights_revision"] = result["rights_revision"]
    if items and not payload_items:
        return {
            "acknowledgements": [],
            "failures": failures,
            "ready_status": "unknown",
            "ready_error": "rights_review pending before transfer",
        }
    payload = {
        "schema_version": 1,
        "target": target,
        "items": payload_items,
        "ready_pending": bool(ready_pending),
        **({"ready_checks": ready_checks} if ready_checks else {}),
        "preview_only": bool(preview),
        "approved_categories": _load_category_keys(),
        **({"original_derivative": original_derivative} if original_derivative else {}),
    }
    submitted = [
        _target_ack_key(target, item)
        for item in payload_items
        if item.get("rights_revision") and not preview and original_derivative is None
    ]
    try:
        reply = _invoke_target_worker(config, target, payload)
    except (RuntimeErrorSafe, TimeoutError, subprocess.TimeoutExpired) as exc:
        if not submitted or not (
            getattr(exc, "ack_unknown", False)
            or isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            or isinstance(exc.__cause__, subprocess.TimeoutExpired)
        ):
            raise
        reply = {"_transport": "unknown", "ready_status": "unknown", "ready_error": str(exc)}
    if submitted:
        reply["_rights_submitted"] = submitted
    if failures:
        reply.setdefault("failures", []).extend(failures)
    return reply


_TARGET_LANGUAGES = ("zh", "en")
_TARGET_TRANSFER = ("send_file", "send_text", "save")
_TARGET_PUBLIC = ("publish_summary", "title", "source_link")


def _require_target(ledger, item, target, *, anchor=None, derivative=False):
    inputs = [(item["url"], item["raw_sha256"])]
    for lang in _TARGET_LANGUAGES:
        ledger.require(
            inputs,
            ("convert", *_TARGET_TRANSFER[1:]) if derivative else _TARGET_TRANSFER,
            target,
            lang,
            anchor=anchor,
        )
        ledger.require(
            inputs,
            _TARGET_PUBLIC,
            target,
            lang,
            audience="public",
            anchor=anchor,
        )


def _sync_rights(config, ledger, *, only_target=None):
    from ai_actuarial.rights_hub import projection_page

    return _sync_versioned_evidence(
        config,
        ledger.database_url,
        partial(projection_page, schema=ledger.schema),
        "sync_rights",
        "rights_revision",
        ("authority_current",),
        targets=(only_target,) if only_target else ("china", "overseas"),
    )


def _queue_report_recheck(site, state, queue, cursor, queued_urls, visited, *, frontier=None):
    for round_state in state.get("report_capture_rounds", {}).values():
        if round_state["site"] != site.site_id:
            continue
        for pending in round_state.get("waiting", {}).values():
            candidates = pending["candidates"]
            if not candidates or (
                pending.get("scheduled") == candidates
                and pending.get("scheduled_frontier") == frontier
            ):
                continue
            url = pending["page"]["url"]
            identity = _canonical_url(url)
            if identity in visited:
                continue
            if identity in queued_urls:
                index = next(
                    (
                        i
                        for i, row in enumerate(queue[cursor:], cursor)
                        if isinstance(row, dict)
                        and row.get("kind") == "page"
                        and _queue_identity(row) == identity
                    ),
                    None,
                )
                if index is None:
                    continue
                page = queue.pop(index)
                page["depth"] = max(1, int(page.get("depth") or 0))
            else:
                insertion = []
                _enqueue_url(
                    site,
                    insertion,
                    queued_urls,
                    url,
                    title=pending["title"],
                    referrer=url,
                    kind="page",
                )
                if not insertion:
                    continue
                page = insertion[0]
            hints = [
                target
                for target, candidate in candidates.items()
                if candidate.get("status") == "hub_title_match"
            ]
            if hints:
                page["report_pdf_hints"] = {
                    "url": url,
                    "sha256": pending["page"]["sha256"],
                    "urls": sorted(hints),
                }
            queue.insert(cursor, page)
            pending["scheduled"] = dict(candidates)
            pending["scheduled_frontier"] = frontier
            return


def _unpaired_report_fetch(fetch, provenance):
    return {
        "status": "source_recheck_required",
        "url": fetch["url"],
        "actual_type": fetch.get("actual_type"),
        "observed_sha256": fetch["sha256"],
        "provenance": provenance,
        **({"original_format": fetch["original_format"]} if fetch.get("original_format") else {}),
    }


def _persist_report_observations(state, config, hub, site_id):
    rounds = state.get("report_capture_rounds", {})
    incoming = {
        url: (key, fetch)
        for key, observation in rounds.items()
        if observation["site"] == site_id
        for url, fetch in observation["fetches"].items()
        if fetch["status"] == "fetched"
    }
    checked = {}
    pdf_title_cache = {}
    frontier = (state.get("sites", {}).get(site_id) or {}).get("catalog_frontier", {})
    pending_urls = {row["url"] for row in _pending_capture_frontier(frontier)}
    waiting_sources = {
        identity: pending
        for observation in rounds.values()
        if observation["site"] == site_id
        for identity, pending in observation.get("waiting", {}).items()
    }
    for observation in rounds.values():
        if observation["site"] != site_id:
            continue
        for page_key, page in list(observation["pages"].items()):
            page_finished = observation["finished"] or (
                "scheduled_attachments" in page
                and not pending_urls.intersection(page["scheduled_attachments"])
            )
            fetches = {}
            page_order = page.get("capture_order")
            for url, fetch in observation["fetches"].items():
                fetch_order = fetch.get("capture_order")
                if (
                    type(page_order) is int
                    and type(fetch_order) is int
                    and page_order < fetch_order
                ):
                    fetches[url] = fetch
                elif fetch["status"] == "fetched":
                    fetches[url] = _unpaired_report_fetch(fetch, "unpaired_frontier_fetch")
            fetches.update(page.get("same_attempt_attachments", {}))
            result = observe_report_page(
                config["data_root"],
                page,
                fetches,
                database_url=hub,
                live=True,
                capture_finished=page_finished,
                pdf_title_cache=pdf_title_cache,
                normalize_url=_canonical_url,
            )
            if result["page_status"] != "verified":
                continue
            links = result["links"]
            identity = _file_key(page["url"], page["sha256"])
            paired = checked.setdefault(identity, set())
            paired.update(
                _canonical_url(link["target_url"])
                for link in links
                if (link["target_version_id"] is not None and link["status"] != "unavailable")
                or (link["reason"] == "returned_html" and link["observed_sha256"])
            )
            # A long-running download retry must not hide an already archived alternative.
            suggestions = result.get("pdf_suggestions") or []
            article = state.get("articles", {}).get(identity)
            if article is not None:
                if suggestions:
                    article["report_pdf_suggestions"] = suggestions
                else:
                    article.pop("report_pdf_suggestions", None)
            if not page_finished or any(link["reason"] == "awaiting_hub_version" for link in links):
                continue
            # An archived title can prompt a new paired observation, never replace it.
            hinted_urls = {
                _canonical_url(link["target_url"])
                for link in links
                if link["reason"] == "version_unproven" and link["role"] == "unclassified"
            } & {_canonical_url(row["url"]) for row in suggestions}
            waiting = {
                _canonical_url(link["target_url"])
                for link in links
                if link["status"] in {"missing", "unavailable"}
                or link["reason"]
                in {"version_unproven", "source_recheck_required", "retrieval_failed"}
            } - paired
            if waiting:
                pending = waiting_sources.get(identity)
                if pending is None:
                    pending = {
                        "page": page,
                        "title": links[0]["page_title"],
                        "targets": [],
                        "candidates": {},
                    }
                    observation.setdefault("waiting", {})[identity] = pending
                    waiting_sources[identity] = pending
                pending["targets"] = sorted(set(pending["targets"]) | waiting)
                for url in sorted(hinted_urls & waiting):
                    pending["candidates"].setdefault(url, {"status": "hub_title_match", "url": url})
                pending["candidates"].update(
                    {
                        url: fetches[url]
                        for url in waiting
                        if fetches.get(url, {}).get("status")
                        in {"source_recheck_required", "retrieval_failed"}
                    }
                )
                for link in links:
                    url = _canonical_url(link["target_url"])
                    if (
                        url in waiting
                        and link["reason"] == "source_recheck_required"
                        and fetches.get(url, {}).get("status") == "fetched"
                    ):
                        pending["candidates"][url] = _unpaired_report_fetch(
                            fetches[url], "changed_report_attachment"
                        )
            observation["pages"].pop(page_key)
        if (observation["finished"] or frontier) and not observation["pages"]:
            observation["fetches"].clear()
        elif frontier and all(
            "scheduled_attachments" in page for page in observation["pages"].values()
        ):
            live_links = {
                url
                for page in observation["pages"].values()
                for url in page["scheduled_attachments"]
            }
            observation["fetches"] = {
                url: fetch for url, fetch in observation["fetches"].items() if url in live_links
            }

    rechecks = 0
    for key, observation in list(rounds.items()):
        waiting = observation.get("waiting", {})
        for identity, pending in list(waiting.items()):
            targets = set(pending["targets"]) - checked.get(identity, set())
            if not targets:
                waiting.pop(identity)
                continue
            pending["targets"] = sorted(targets)
            candidates = pending["candidates"]
            for target in set(candidates) - targets:
                candidates.pop(target)
            changed = {}
            for target in targets & incoming.keys():
                capture, fetch = incoming[target]
                if capture == key:
                    continue
                candidate = _unpaired_report_fetch(fetch, "independent_discovery")
                if candidates.get(target) != candidate:
                    changed[target] = candidate
            if changed:
                observe_report_page(
                    config["data_root"],
                    pending["page"],
                    changed,
                    database_url=hub,
                    apply=True,
                    normalize_url=_canonical_url,
                )
                candidates.update(changed)
                rechecks += len(changed)
        if observation["finished"] and not observation["pages"] and not waiting:
            rounds.pop(key)
    if _ACTIVE_STATE_PATH is not None:
        _atomic_json(_state_path_for_data(state), state)
    return rechecks


def _sync_versioned_evidence(
    config,
    hub,
    read_page,
    operation,
    revision_key,
    diagnostics,
    *,
    worker_options=None,
    targets=("china", "overseas"),
):
    if not read_page(0, database_url=hub, limit=1):
        return {}
    results = {}
    for target in targets:
        if not ((config.get("targets") or {}).get(target) or {}).get("host"):
            results[target] = {"error": "target is not configured"}
            continue
        payload = {
            "operation": operation,
            "schema_version": 1,
            "target": target,
            **(worker_options or {}),
        }
        quality_versions = payload.pop("quality_versions", None)
        quality_params = {"quality_versions": quality_versions} if quality_versions else {}
        quality_ids = {item["version_id"] for item in quality_versions or ()}
        quality_pairs = payload.pop("quality_pairs", None)
        if quality_pairs:
            quality_params["quality_pairs"] = quality_pairs
        quality_materials = {
            pair[field]
            for pair in quality_pairs or ()
            for field in ("page_version_id", "target_version_id")
        }
        revision = None
        read_target = partial(read_page, target=target) if operation == "sync_rights" else read_page
        try:
            reply = _invoke_target_worker(
                config, target, {**payload, **quality_params, "events": []}
            )
            if operation == "sync_rights" and reply.get("target") != target:
                raise RuntimeErrorSafe("control acknowledgement belongs to another target")
            quality_readback = reply.get("quality_readback")
            observed = reply[revision_key]
            if type(observed) is not int or observed < 0:
                raise RuntimeErrorSafe(f"target returned an invalid {revision_key}")
            revision = observed
            for _ in range(10):
                events = read_target(revision, database_url=hub)
                if not events:
                    break
                changed_quality = quality_ids and any(
                    event["source_version"]["version_id"] in quality_ids for event in events
                )
                if quality_materials and not changed_quality:
                    changed_quality = any(
                        edge["page_version_id"] in quality_materials
                        or edge["target_version_id"] in quality_materials
                        for event in events
                        for edge in event["links"]
                    ) or any(
                        member["version_id"] in quality_materials
                        for event in events
                        for member in event["members"]
                    )
                reply = _invoke_target_worker(
                    config,
                    target,
                    {
                        **payload,
                        **(quality_params if changed_quality else {}),
                        "events": events,
                    },
                )
                if changed_quality:
                    quality_readback = reply.get("quality_readback")
                if operation == "sync_rights" and reply.get("target") != target:
                    raise RuntimeErrorSafe("control acknowledgement belongs to another target")
                if reply[revision_key] != events[-1]["revision"]:
                    raise RuntimeErrorSafe(f"target did not confirm all {operation} revisions")
                revision = reply[revision_key]
            results[target] = {revision_key: revision}
            for key in diagnostics:
                if reply.get(key):
                    results[target][key] = reply[key]
            if quality_readback is not None:
                results[target]["quality_readback"] = quality_readback
            if read_target(revision, database_url=hub, limit=1):
                results[target]["pending"] = True
        except Exception as exc:
            results[target] = {
                **({revision_key: revision} if revision is not None else {}),
                "error": str(exc),
            }
    return results


def _sync_report_materials(config, hub, *, quality_pairs=None):
    return _sync_versioned_evidence(
        config,
        hub,
        material_projection_page,
        "sync_report_materials",
        "material_revision",
        ("conflicts", "pending_bindings"),
        worker_options={"quality_pairs": quality_pairs} if quality_pairs else None,
    )


def _sync_original_dates(config, hub, *, pending_after_version=0, quality_versions=None):
    from ai_actuarial.publication_date_hub import date_projection_page

    return _sync_versioned_evidence(
        config,
        hub,
        date_projection_page,
        "sync_original_dates",
        "date_revision",
        ("pending_dates", "pending_dates_next_after_version", "quality_readback"),
        worker_options={
            "pending_after_version": pending_after_version,
            **({"quality_versions": quality_versions} if quality_versions else {}),
        },
    )


def _stream_source_portals(
    config: dict[str, Any], target: str, updates: list[dict[str, Any]], *, catalog_runs=None
) -> dict[str, Any]:
    return _invoke_target_worker(
        config,
        target,
        {
            "operation": "sync_source_portals",
            "schema_version": 1,
            "target": target,
            "cards": source_portal_cards(),
            "updates": [
                {key: value for key, value in update.items() if key != "capture_kind"}
                for update in updates
            ],
            **({"catalog_runs": catalog_runs} if catalog_runs else {}),
        },
    )


def _upgrade_legacy_source_portal_updates(
    pending_updates: dict[str, Any], hub: DatabaseConfig
) -> tuple[set[str], bool, dict[str, str]]:
    """Recover actual timestamps for branch-head pending updates from Hub evidence."""
    blocked: set[str] = set()
    upgraded = False
    errors: dict[str, str] = {}
    for identity, update in list(pending_updates.items()):
        if not isinstance(update, dict) or (
            update.get("captured_at") and update.get("capture_kind") != "daily_collection"
        ):
            continue
        portal_key = str(update.get("portal_key") or "")
        capture_id = update.get("capture_id")
        portal = SOURCE_PORTALS_BY_KEY.get(portal_key)
        try:
            if portal is None or type(capture_id) is not int or capture_id < 1:
                raise RuntimeErrorSafe("pending update identity is incomplete")
            capture = (
                content_hub_project_source_portal_update(
                    portal_key=portal_key, acquired_on=update.get("acquired_on"), database_url=hub
                )
                if portal_key == "soa-artificial-intelligence"
                and update.get("capture_kind") == "daily_collection"
                else content_hub_read_source_portal_capture(
                    portal_key=portal_key,
                    capture_id=capture_id,
                    database_url=hub,
                )
            )
            if capture is None:
                raise RuntimeErrorSafe("matching Content Hub capture was not found")
            acquired_on = str(update.get("acquired_on") or "")
            if (
                (
                    capture.get("complete") is not True
                    and capture.get("capture_kind") != "daily_collection"
                )
                or capture.get("acquired_on") != acquired_on
                or identity != f"{portal_key}|{acquired_on}"
                or capture.get("description_zh") != update.get("description_zh")
                or capture.get("description_en") != update.get("description_en")
                or (
                    "ai_discovery" in update
                    and capture.get("ai_discovery") != update["ai_discovery"]
                )
                or (
                    portal_key == "soa-artificial-intelligence"
                    and update.get("capture_kind") == "daily_collection"
                    and capture.get("capture_id") != capture_id
                )
                or (
                    update.get("capture_kind") == "daily_collection"
                    and capture.get("capture_kind") != "daily_collection"
                )
                or (
                    update.get("captured_at")
                    and capture.get("captured_at") != update["captured_at"]
                )
            ):
                raise RuntimeErrorSafe("Content Hub evidence does not match the pending update")
            captured_at = dt.datetime.fromisoformat(
                str(capture["captured_at"]).replace("Z", "+00:00")
            )
            if (
                captured_at.tzinfo is None
                or captured_at.astimezone(TIME_ZONE).date().isoformat() != acquired_on
            ):
                raise RuntimeErrorSafe("Content Hub capture date does not match the update")
            if not update.get("captured_at"):
                update["captured_at"] = str(capture["captured_at"])
                upgraded = True
        except Exception as exc:
            blocked.add(identity)
            errors[identity] = (
                f"{portal_key or 'unknown portal'}: pending update cannot be retried: "
                f"{type(exc).__name__}: {exc}"
            )
    return blocked, upgraded, errors


def _queue_source_portal_update(
    pending_updates: dict[str, Any],
    portal_key: str,
    record: dict[str, Any],
    *,
    hub: DatabaseConfig | None = None,
) -> None:
    if not record.get("description_zh") or not record.get("description_en"):
        return
    if portal_key == "soa-artificial-intelligence" and hub is not None:
        record = content_hub_project_source_portal_update(
            portal_key=portal_key, acquired_on=record["acquired_on"], database_url=hub
        )
        if record is None:
            return
    elif hub is not None and (
        record.get("capture_kind") == "daily_projection" or record.get("projection_present")
    ):
        record = content_hub_latest_source_portal_update(
            portal_key=portal_key, acquired_on=record["acquired_on"], database_url=hub
        )
        if record is None:
            return
    if (
        not record.get("description_zh")
        or not record.get("description_en")
        or record.get("superseded_by_daily")
    ):
        return
    identity = f"{portal_key}|{record['acquired_on']}"
    existing = pending_updates.get(identity)
    new_order = (
        dt.datetime.fromisoformat(str(record["captured_at"]).replace("Z", "+00:00")),
        int(record["capture_id"]),
    )
    old_order = (
        (
            dt.datetime.fromisoformat(str(existing["captured_at"]).replace("Z", "+00:00")),
            int(existing["capture_id"]),
        )
        if isinstance(existing, dict) and existing.get("captured_at")
        else None
    )
    if old_order is None or new_order > old_order:
        pending_updates[identity] = {
            "portal_key": portal_key,
            **{
                field: record[field]
                for field in (
                    "capture_id",
                    "captured_at",
                    "acquired_on",
                    "description_zh",
                    "description_en",
                )
            },
        }
        if record.get("capture_kind") in {"daily_collection", "daily_projection"}:
            pending_updates[identity]["capture_kind"] = record["capture_kind"]
        if "ai_discovery" in record:
            pending_updates[identity]["ai_discovery"] = record["ai_discovery"]


def _queue_source_portal_annotation_changes(
    site_id: str,
    state: dict[str, Any],
    hub: DatabaseConfig,
    *,
    include_url: str | None = None,
) -> None:
    """Queue changed Hub annotations before moving the durable bounded scan cursor."""
    if include_url is not None or not any(site_id in portal.site_ids for portal in SOURCE_PORTALS):
        return
    pending = state.setdefault("pending_source_portal_projection_versions", [])
    scan = state.setdefault("source_portal_annotation_scan", {})
    if not scan:
        baseline = content_hub_source_portal_annotation_watermark(database_url=hub)
        scan["cursor"] = [baseline, 0]
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_state_path_for_data(state), state)
    cursor = scan["cursor"]
    # The projection queue also receives collected versions and can exceed one sync batch.
    batch = content_hub_source_portal_annotation_versions(
        after_at=cursor[0],
        after_id=cursor[1],
        limit=16,
        database_url=hub,
    )
    date_cursors = state.get("source_portal_projection_date_cursors", {})
    for annotated_at, version_id in batch:
        if content_hub_source_portal_dates_for_versions([version_id], database_url=hub):
            queued = version_id in pending
            if not queued:
                pending.append(version_id)
            # A new annotation can change dates already processed for this version.
            rewind = date_cursors.pop(str(version_id), None)
            if (not queued or rewind is not None) and _ACTIVE_STATE_PATH is not None:
                _atomic_json(_state_path_for_data(state), state)
        scan["cursor"] = [annotated_at, version_id]
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_state_path_for_data(state), state)


def _persist_daily_source_portals(
    state: dict[str, Any], hub: DatabaseConfig, *, data_root: str | Path | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    digests, errors = [], []
    runs = state.setdefault("source_portal_daily_runs", {})
    for run_id, run in list(runs.items()):
        try:
            if "evidence" not in run:
                grouped: dict[str, dict[str, Any]] = {}
                for observation in run["observations"]:
                    raw = Path(observation["artifact_path"]).read_bytes()
                    if hashlib.sha256(raw).hexdigest() != observation["raw_sha256"]:
                        raise RuntimeErrorSafe("daily source original failed SHA-256 verification")
                    key = source_portal_for_observation(
                        run["site_id"], observation["url"], observation["source_page_url"]
                    )
                    if key is None:
                        raise RuntimeErrorSafe(
                            f"unmapped daily source observation for {run['site_id']}"
                        )
                    group = grouped.setdefault(
                        key,
                        {
                            "schema_version": 1,
                            "portal_key": key,
                            **{
                                field: run[field]
                                for field in (
                                    "site_id",
                                    "run_id",
                                    "captured_at",
                                    "acquired_on",
                                    "limits",
                                )
                            },
                            "observations": [],
                            "hub_results": [],
                        },
                    )
                    group["observations"].append(
                        {
                            field: value
                            for field, value in observation.items()
                            if field != "artifact_path"
                        }
                    )
                for item in run["hub_results"]:
                    key = source_portal_for_observation(
                        run["site_id"], item["url"], item["source_page_url"]
                    )
                    if key in grouped:
                        grouped[key]["hub_results"].append(item)
                run["evidence"] = list(grouped.values())
            # Deduplicate within each attributed card, including invalid snapshots queued by older attempts.
            for evidence in run["evidence"]:
                for field in ("observations", "hub_results"):
                    unique = {}
                    for item in evidence[field]:
                        identity = (
                            item["url"],
                            item["raw_sha256"],
                            item.get("kind"),
                            item.get("request_scope"),
                        )
                        retained = unique.setdefault(identity, item)
                        if field == "observations" and item.get("is_article") is True:
                            retained["is_article"] = True
                            if item.get("title") and not retained.get("title"):
                                retained["title"] = item["title"]
                    evidence[field] = list(unique.values())
            if _ACTIVE_STATE_PATH is not None:
                _atomic_json(_state_path_for_data(state), state)
            for evidence in run["evidence"]:
                record = content_hub_record_source_portal_daily(evidence, database_url=hub)
                if record.get("projection_present"):
                    if data_root is None:
                        raise RuntimeErrorSafe(
                            "saved daily projection needs its original data root"
                        )
                    revised = content_hub_project_source_portal_daily(
                        portal_key=evidence["portal_key"],
                        acquired_on=record["acquired_on"],
                        data_root=data_root,
                        database_url=hub,
                    )
                    if revised is None:
                        raise RuntimeErrorSafe("saved daily projection could not be recomposed")
                    record = revised
                _queue_source_portal_update(
                    state.setdefault("pending_source_portal_publications", {}),
                    evidence["portal_key"],
                    record,
                    hub=hub,
                )
                digests.append(
                    {
                        "portal_key": evidence["portal_key"],
                        "acquired_on": record["acquired_on"],
                        "capture_id": record["capture_id"],
                        "digest_count": 1,
                    }
                )
                # Persist the publication before removing its acquisition, for crash-safe retry.
                if _ACTIVE_STATE_PATH is not None:
                    _atomic_json(_state_path_for_data(state), state)
            runs.pop(run_id)
            if _ACTIVE_STATE_PATH is not None:
                _atomic_json(_state_path_for_data(state), state)
        except Exception as exc:
            errors.append(f"daily {run.get('site_id', run_id)}: {type(exc).__name__}: {exc}")
    return digests, errors


def _archive_retired_portal_work(state: dict[str, Any]) -> None:
    """Preserve unsent evidence without including it in active card batches."""
    archived = []
    for name in (
        "pending_source_portal_publications",
        "pending_source_portal_catalog_runs",
        "source_portal_daily_runs",
    ):
        queue = state.get(name, {})
        for identity, payload in list(queue.items()):
            if not isinstance(payload, dict):
                continue
            if (
                payload.get("portal_key") in RETIRED_PORTAL_KEYS
                or payload.get("site_id") in RETIRED_SITE_IDS
            ):
                archived.append({"queue": name, "identity": identity, "payload": payload})
                del queue[identity]
    captures = state.get("pending_source_portal_captures", [])
    for item in list(captures):
        if isinstance(item, dict) and item.get("portal_key") in RETIRED_PORTAL_KEYS:
            archived.append({"queue": "pending_source_portal_captures", "payload": item})
            captures.remove(item)
    if archived:
        state.setdefault("retired_source_portal_work", []).extend(archived)
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_state_path_for_data(state), state)


def _sync_source_portals(
    state: dict[str, Any],
    config: dict[str, Any],
    hub: DatabaseConfig,
    *,
    projection_versions: list[int] | None = None,
    only_key: str | None = None,
) -> dict[str, Any]:
    if only_key is None:
        _archive_retired_portal_work(state)
    pending_captures = state.setdefault("pending_source_portal_captures", [])
    pending_updates = state.setdefault("pending_source_portal_publications", {})
    pending_rounds = state.get("pending_source_portal_catalog_runs", {}) if only_key is None else {}
    pending_versions = state.setdefault("pending_source_portal_projection_versions", [])
    if projection_versions and not only_key:
        for version_id in projection_versions:
            if version_id not in pending_versions:
                pending_versions.append(version_id)
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_state_path_for_data(state), state)
    errors: list[str] = []
    persisted = 0
    blocked_update_keys, state_upgraded, legacy_errors = (
        (set(), False, {})
        if only_key
        else _upgrade_legacy_source_portal_updates(pending_updates, hub)
    )
    blocked_values = {identity: pending_updates[identity] for identity in blocked_update_keys}
    if state_upgraded and _ACTIVE_STATE_PATH is not None:
        _atomic_json(_state_path_for_data(state), state)

    def is_complete_ai_resources(observation: dict[str, Any]) -> bool:
        return (
            observation.get("portal_key") == "soa-artificial-intelligence"
            and observation.get("scope_key") == "ai-resources-v1"
            and observation.get("complete") is True
        )

    def capture_time(observation: dict[str, Any]) -> dt.datetime:
        try:
            captured_at = dt.datetime.fromisoformat(
                str(observation["captured_at"]).replace("Z", "+00:00")
            )
            if captured_at.tzinfo is not None:
                return captured_at.astimezone(dt.timezone.utc)
        except (KeyError, ValueError, TypeError):
            pass
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    ai_captures = iter(
        sorted(
            (item for item in pending_captures if is_complete_ai_resources(item)),
            key=capture_time,
        )
    )
    capture_order = [
        next(ai_captures) if is_complete_ai_resources(item) else item
        for item in list(pending_captures)
    ]
    blocked_ai_resources = False
    for observation in [] if only_key else capture_order:
        if blocked_ai_resources and is_complete_ai_resources(observation):
            continue
        portal = SOURCE_PORTALS_BY_KEY.get(str(observation.get("portal_key") or ""))
        if portal is None:
            errors.append("pending source portal capture refers to an unknown portal")
            continue
        try:
            raw = Path(str(observation.get("artifact_path") or "")).read_bytes()
            if hashlib.sha256(raw).hexdigest() != observation.get("page_sha256"):
                raise RuntimeErrorSafe("source portal original failed SHA-256 verification")
            record = content_hub_record_source_portal_capture(
                portal_key=portal.portal_key,
                page_url=str(observation["page_url"]),
                scope_key=str(observation["scope_key"]),
                captured_at=str(observation["captured_at"]),
                acquired_on=str(observation["acquired_on"]),
                page_sha256=str(observation["page_sha256"]),
                entries=observation.get("entries") or [],
                complete=observation.get("complete") is True,
                intro_zh=portal.overview_zh,
                intro_en=portal.overview_en,
                database_url=hub,
            )
            _queue_source_portal_update(pending_updates, portal.portal_key, record, hub=hub)
            pending_captures.remove(observation)
            persisted += 1
            if _ACTIVE_STATE_PATH is not None:
                _atomic_json(_state_path_for_data(state), state)
        except Exception as exc:
            errors.append(f"{portal.portal_key}: {type(exc).__name__}: {exc}")
            if is_complete_ai_resources(observation):
                blocked_ai_resources = True

    digests, daily_errors = (
        ([], [])
        if only_key
        else _persist_daily_source_portals(state, hub, data_root=config.get("data_root"))
    )
    errors.extend(daily_errors)
    page_progress: list[tuple[int, tuple[str, str] | None, bool, list[str], bool]] = []
    remaining_dates = 32
    cursors = state.setdefault("source_portal_projection_date_cursors", {})
    for page_version in [] if only_key else list(pending_versions)[:32]:
        if remaining_dates == 0:
            break
        after = tuple(cursors[str(page_version)]) if str(page_version) in cursors else None
        page_last = None
        page_keys: list[str] = []
        failed = False
        requested = remaining_dates
        try:
            dates = content_hub_source_portal_dates_for_versions(
                [page_version], after=after, limit=requested, database_url=hub
            )
            page_exhausted = len(dates) < requested
            for portal_key, acquired_on in dates:
                remaining_dates -= 1
                if portal_key in RETIRED_PORTAL_KEYS:
                    # The historical Hub record stays intact. Advance past this date.
                    page_last = (portal_key, acquired_on)
                    continue
                identity = f"{portal_key}|{acquired_on}"
                try:
                    record = content_hub_project_source_portal_daily(
                        portal_key=portal_key,
                        acquired_on=acquired_on,
                        data_root=config["data_root"],
                        database_url=hub,
                    )
                    if record:
                        _queue_source_portal_update(pending_updates, portal_key, record, hub=hub)
                    page_last = (portal_key, acquired_on)
                    page_keys.append(identity)
                except Exception as exc:
                    blocked_update_keys.add(identity)
                    errors.append(f"{identity}: {type(exc).__name__}: {exc}")
                    page_exhausted = False
                    failed = True
                    break
        except Exception as exc:
            errors.append(f"daily projection {page_version}: {type(exc).__name__}: {exc}")
            page_exhausted = False
            failed = True
        page_progress.append((page_version, page_last, page_exhausted, page_keys, failed))
    if page_progress and _ACTIVE_STATE_PATH is not None:
        _atomic_json(_state_path_for_data(state), state)
    for identity in list(blocked_update_keys):
        update = pending_updates.get(identity)
        if (
            identity in blocked_values
            and isinstance(update, dict)
            and update is not blocked_values[identity]
            and update.get("captured_at")
        ):
            blocked_update_keys.discard(identity)
            legacy_errors.pop(identity, None)
    errors.extend(legacy_errors.values())

    for identity, update in list(pending_updates.items()):
        if identity in blocked_update_keys or (only_key is not None and identity != only_key):
            continue
        try:
            latest = content_hub_latest_source_portal_update(
                portal_key=update["portal_key"],
                acquired_on=update["acquired_on"],
                database_url=hub,
            )
            if latest is None:
                raise RuntimeErrorSafe("pending source update has no publishable Hub evidence")
            pending_updates[identity] = {
                "portal_key": update["portal_key"],
                **{
                    field: latest[field]
                    for field in (
                        "capture_id",
                        "captured_at",
                        "acquired_on",
                        "description_zh",
                        "description_en",
                    )
                },
                "capture_kind": latest["capture_kind"],
                **({"ai_discovery": latest["ai_discovery"]} if "ai_discovery" in latest else {}),
            }
        except Exception as exc:
            blocked_update_keys.add(identity)
            errors.append(f"{identity}: {type(exc).__name__}: {exc}")

    cards = source_portal_cards()
    catalog_hash = hashlib.sha256(
        json.dumps(cards, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    target_hashes = state.setdefault("source_portal_target_catalog_hashes", {})
    target_results: dict[str, Any] = {}
    update_keys = [
        identity
        for identity, update in pending_updates.items()
        if identity not in blocked_update_keys
        and (only_key is None or identity == only_key)
        and isinstance(update, dict)
        and update.get("captured_at")
    ]
    updates = [pending_updates[identity] for identity in update_keys]
    digests = list(
        {
            (item["portal_key"], item["acquired_on"]): item
            for item in [
                *digests,
                *[
                    {
                        "portal_key": update["portal_key"],
                        "acquired_on": update["acquired_on"],
                        "capture_id": update["capture_id"],
                        "digest_count": 1,
                    }
                    for update in updates
                    if update.get("capture_kind") in {"daily_collection", "daily_projection"}
                ],
            ]
        }.values()
    )
    target_config = config.get("targets")
    missing_targets = [
        target
        for target in ("china", "overseas")
        if not isinstance(target_config, dict)
        or not isinstance(target_config.get(target), dict)
        or not target_config[target].get("host")
    ]
    if missing_targets:
        return {
            "status": "deferred",
            "captures_persisted": persisted,
            "updates_pending": len(pending_updates),
            "projection_versions_pending": len(pending_versions),
            "captures_pending": len(pending_captures),
            "missing_targets": missing_targets,
            "targets": {},
            "errors": errors,
            "digests": digests,
            "daily_runs_pending": len(state.get("source_portal_daily_runs") or {}),
        }
    target_update_ids = state.setdefault("source_portal_target_update_ids", {})
    all_targets_current = True
    for target in ("china", "overseas"):
        acknowledged = target_update_ids.setdefault(target, {})
        target_updates = [
            update
            for update in updates
            if acknowledged.get(f"{update['portal_key']}|{update['acquired_on']}")
            != update["capture_id"]
        ]
        if target_hashes.get(target) == catalog_hash and not target_updates and not pending_rounds:
            target_results[target] = {"status": "already_current"}
            continue
        try:
            replies = []
            update_batches = [
                target_updates[index : index + 1000]
                for index in range(0, len(target_updates), 1000)
            ] or [[]]
            for batch in update_batches:
                reply = _stream_source_portals(config, target, batch)
                if reply.get("failures"):
                    raise RuntimeErrorSafe(str(reply["failures"][0]))
                for skipped in reply.get("updates_skipped") or []:
                    actual = content_hub_latest_source_portal_update(
                        portal_key=skipped["portal_key"],
                        acquired_on=skipped["acquired_on"],
                        database_url=hub,
                    )
                    if not actual or any(
                        actual.get(field) != skipped.get(field)
                        for field in (
                            "capture_id",
                            "captured_at",
                            "acquired_on",
                            "description_zh",
                            "description_en",
                            "ai_discovery",
                        )
                    ):
                        raise RuntimeErrorSafe(
                            "target has a newer source update without comparable Hub evidence"
                        )
                replies.append(reply)
                for update in batch:
                    acknowledged[f"{update['portal_key']}|{update['acquired_on']}"] = update[
                        "capture_id"
                    ]
                if _ACTIVE_STATE_PATH is not None:
                    _atomic_json(_state_path_for_data(state), state)
            for offset in range(0, len(pending_rounds), 16):
                rounds = list(pending_rounds.values())[offset : offset + 16]
                reply = _stream_source_portals(config, target, [], catalog_runs=rounds)
                if reply.get("catalog_runs_synced") != len(rounds):
                    raise RuntimeErrorSafe("target did not verify source catalog run readback")
            target_hashes[target] = catalog_hash
            target_results[target] = {"status": "succeeded", "batches": len(replies)}
        except Exception as exc:
            all_targets_current = False
            errors.append(f"{target}: {type(exc).__name__}: {exc}")
            target_results[target] = {"status": "pending", "error": str(exc)}
    if all_targets_current:
        pending_rounds.clear()
        for identity in update_keys:
            pending_updates.pop(identity, None)
            for acknowledged in target_update_ids.values():
                acknowledged.pop(identity, None)
        for page_version, page_last, exhausted, page_keys, failed in page_progress:
            if all(
                identity not in pending_updates and identity not in blocked_update_keys
                for identity in page_keys
            ):
                if exhausted:
                    pending_versions.remove(page_version)
                    cursors.pop(str(page_version), None)
                elif page_last is not None:
                    cursors[str(page_version)] = list(page_last)
            if failed and page_version in pending_versions:
                pending_versions.remove(page_version)
                pending_versions.append(page_version)
    if _ACTIVE_STATE_PATH is not None:
        _atomic_json(_state_path_for_data(state), state)
    return {
        "status": "partial" if errors or pending_versions else "succeeded",
        "captures_persisted": persisted,
        "updates_pending": len(pending_updates),
        "projection_versions_pending": len(pending_versions),
        "targets": target_results,
        "errors": errors,
        "digests": digests,
        "daily_runs_pending": len(state.get("source_portal_daily_runs") or {}),
    }


def _stream_target_cleanup(
    config: dict[str, Any],
    target: str,
    records: list[dict[str, Any]],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    return _invoke_target_worker(
        config,
        target,
        {
            "schema_version": 1,
            "operation": "retire_non_ai_primary",
            "target": target,
            "dry_run": bool(dry_run),
            "records": records,
            "approved_categories": _load_category_keys(),
        },
    )


def _stream_target_metadata_backfill(
    config: dict[str, Any],
    target: str,
    records: list[dict[str, Any]],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_RECONCILE_PAGE:
        raise RuntimeErrorSafe("metadata backfill requires one to 100 exact records")
    hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
    for record in records:
        if not isinstance(record, dict):
            raise RuntimeErrorSafe("metadata backfill record must be an object")
        url = record.get("url")
        raw_sha = record.get("raw_sha256")
        if (
            not isinstance(url, str)
            or not url.startswith(("http://", "https://"))
            or not isinstance(raw_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", raw_sha)
        ):
            raise RuntimeErrorSafe("metadata backfill requires exact URL/raw-SHA identities")
        current = content_hub_read_version(url, raw_sha, hub)
        annotation = current.get("annotation") if current else None
        if not current or current.get("excluded_reason") or not isinstance(annotation, dict):
            raise RuntimeErrorSafe("metadata manifest has no current exact Hub annotation")
        authoritative = {
            "url": current.get("url"),
            "raw_sha256": current.get("raw_sha256"),
            "content_version_id": current.get("content_version_id"),
            "markdown_text_variant_id": current.get("markdown_text_variant_id"),
            "markdown_sha256": current.get("markdown_sha256"),
            "hub_markdown_sha256": current.get("hub_markdown_sha256"),
            "hub_markdown_sha256_kind": current.get("hub_markdown_sha256_kind"),
            "source_primary_category": annotation.get("source_primary_category"),
            "categories": annotation.get("categories") or [],
            "date_facts": annotation.get("date_facts") or {},
            "date_review_status": annotation.get("date_review_status"),
            "date_review_reason": annotation.get("date_review_reason"),
            "date_review_unresolved": annotation.get("date_review_unresolved") or [],
            "source_signature": annotation.get("source_signature"),
            "result_sha256": annotation.get("result_sha256"),
        }
        if any(record.get(field) != value for field, value in authoritative.items()):
            raise RuntimeErrorSafe("metadata manifest no longer matches its fresh exact Hub read")
    return _invoke_target_worker(
        config,
        target,
        {
            "schema_version": 1,
            "operation": "backfill_ai_primary_metadata",
            "target": target,
            "dry_run": bool(dry_run),
            "records": records,
            "approved_categories": _load_category_keys(),
        },
    )


def _record_daily_hub_result(
    state: dict[str, Any],
    site_id: str,
    article: dict[str, Any],
    is_new: bool,
    version: dict[str, Any],
) -> None:
    run = (state.get("source_portal_daily_runs") or {}).get(
        state.get("active_source_portal_daily_run")
    )
    if not run or run["site_id"] != site_id or not version.get("content_version_id"):
        return
    result = {
        "url": article["url"],
        "raw_sha256": article["raw_sha256"],
        "source_page_url": str(article.get("source_page_url") or article.get("source_page") or ""),
        "content_version_id": str(version["content_version_id"]),
        "status": "new" if is_new else "existing",
    }
    observed = next(
        (
            item
            for item in run["observations"]
            if item["url"] == article["url"] and item["raw_sha256"] == article["raw_sha256"]
        ),
        None,
    )
    if observed:
        result["source_page_url"] = observed["source_page_url"]
    if result not in run["hub_results"]:
        run["hub_results"].append(result)


def _include_waiting_articles(articles, limit, *waiting):
    selected = articles[:limit]
    waiting_ids = {id(article) for article in waiting if article is not None}
    if not waiting_ids:
        return selected
    deferred = [article for article in articles[limit:] if id(article) in waiting_ids]
    for index in range(len(selected) - 1, -1, -1):
        if not deferred:
            break
        if id(selected[index]) not in waiting_ids:
            selected[index] = deferred.pop()
    return selected


def _rights_issue(article, failure):
    return {
        "url": article["url"],
        "source_version": article["raw_sha256"],
        "component": article.get("detected_kind") or "original",
        "action": failure.action,
        "target": failure.target,
        "reason": failure.reason,
        "language": failure.language,
        "status": "pending",
        "stage": "rights_review",
        "origin": (article.get("rights_issue") or {}).get("origin")
        or (article.get("catalog_material_origin") or {}).get("run_id")
        or _article_identity(article),
        "recheck_on": "current evidence, controls and channel",
        **(failure.evidence or {}),
    }


def _process_articles(
    site_id: str,
    state: dict[str, Any],
    config: dict[str, Any],
    hub: DatabaseConfig,
    *,
    preview: bool,
    article_limit: int = MAX_ENRICHMENTS_PER_SITE_RUN,
    include_url: str | None = None,
    include_identity: str | None = None,
    prioritize_catalog: bool = False,
) -> dict[str, Any]:
    site_articles = [
        row for row in state["articles"].values() if site_id in (row.get("discovery_sites") or [])
    ]
    site_incomplete_count = sum(row.get("stage") != "complete" for row in site_articles)
    if include_url:
        articles = [
            row
            for row in site_articles
            if row.get("url") == include_url
            and row.get("stage") != "complete"
            and (include_identity is None or _article_identity(row) == include_identity)
        ]
    else:
        cursor_key = state.setdefault("article_cursors", {}).get(site_id)
        if cursor_key:
            prior_index = next(
                (
                    index
                    for index, row in enumerate(site_articles)
                    if _article_identity(row) == cursor_key
                ),
                None,
            )
            if prior_index is not None:
                # Completed entries remain useful cursor anchors across runs.
                site_articles = site_articles[prior_index + 1 :] + site_articles[: prior_index + 1]
        articles = [row for row in site_articles if row.get("stage") != "complete"]
    downloaded_articles = [row for row in articles if row.get("processing_due")]
    articles = [row for row in articles if not row.get("processing_due")]
    target_recovery = None
    if prioritize_catalog:

        def collection_order(article):
            priority = (article.get("collection_priority") or {}).get(site_id) or {}
            return (priority.get("lane") != "changed", not priority.get("primary_body"))

        if not preview and not include_url:
            target_waiting = {
                _article_identity(row): row
                for row in articles
                if row.get("stage") == "hub_verified"
                and isinstance(row.get("enrichment"), dict)
                and _valid_existing_enrichment(row["enrichment"])
            }
            if target_waiting:
                target_keys = sorted(target_waiting)
                target_cursors = state.setdefault("article_target_recovery_cursors", {})
                target_index = bisect_right(target_keys, target_cursors.get(site_id, ""))
                target_recovery = target_waiting[target_keys[target_index % len(target_keys)]]
        articles.sort(key=collection_order)
    article_limit = min(MAX_ENRICHMENTS_PER_SITE_RUN, max(1, int(article_limit)))
    recovery = None
    if prioritize_catalog and not preview:
        if article_limit >= 3:
            waiting = {
                _article_identity(row): row
                for row in articles
                if row.get("stage") == "pending_retry"
                or (row.get("stage") != "hub_verified" and collection_order(row)[0])
            }
            if waiting:
                keys = sorted(waiting)
                cursors = state.setdefault("article_recovery_cursors", {})
                index = bisect_right(keys, cursors.get(site_id, "")) % len(keys)
                recovery = waiting[keys[index]]
    scanned_articles = _include_waiting_articles(
        articles, MAX_ARTICLE_SCAN_PER_SITE_RUN, recovery, target_recovery
    )
    if preview:
        selected_articles = downloaded_articles + scanned_articles[:article_limit]
        reuse_articles: list[dict[str, Any]] = []
        enrichment_articles = selected_articles
    else:
        reuse_articles = []
        enrichment_articles = []
        downloaded_reuse = 0
        downloaded_enrichment = 0
        for article in downloaded_articles + scanned_articles:
            existing = None
            if article.get("stage") == "hub_verified" and isinstance(
                article.get("enrichment"), dict
            ):
                existing = article["enrichment"]
            else:
                try:
                    existing = content_hub_read_version(
                        str(article.get("url") or ""),
                        str(article.get("raw_sha256") or ""),
                        hub,
                    )
                except Exception:
                    # The normal per-article path records the concrete failure.
                    existing = None
            if _valid_existing_enrichment(existing):
                reuse_articles.append(article)
                downloaded_reuse += bool(article.get("processing_due"))
            else:
                enrichment_articles.append(article)
                downloaded_enrichment += bool(article.get("processing_due"))
        # The two caps apply to backlog only. Captures checkpointed before a
        # run was interrupted also get their processing attempt.
        reuse_articles = reuse_articles[:downloaded_reuse] + _include_waiting_articles(
            reuse_articles[downloaded_reuse:],
            MAX_CHEAP_ARTICLES_PER_SITE_RUN,
            recovery,
            target_recovery,
        )
        enrichment_articles = enrichment_articles[
            :downloaded_enrichment
        ] + _include_waiting_articles(
            enrichment_articles[downloaded_enrichment:], article_limit, recovery
        )
        selected_articles = enrichment_articles + reuse_articles
    selected_identities = {_article_identity(article) for article in selected_articles}
    if (
        recovery is not None
        and (recovered_id := _article_identity(recovery)) in selected_identities
    ):
        state["article_recovery_cursors"][site_id] = recovered_id
    if (
        target_recovery is not None
        and (target_id := _article_identity(target_recovery)) in selected_identities
    ):
        target_cursors[site_id] = target_id
    # Stop before the first deferred row so it leads the next bounded scan.
    first_deferred_index = next(
        (
            index
            for index, article in enumerate(scanned_articles)
            if _article_identity(article) not in selected_identities
        ),
        len(scanned_articles),
    )
    cursor_anchor = scanned_articles[first_deferred_index - 1] if first_deferred_index else None
    summary = {
        "candidate_count": len(selected_articles),
        "pending_article_count": max(0, site_incomplete_count - len(selected_articles)),
        "enrichment_candidate_count": len(enrichment_articles),
        "reuse_candidate_count": len(reuse_articles),
        "new_versions": 0,
        "duplicates": 0,
        "enriched": 0,
        "ai_candidates": 0,
        "database": {"new_version_ids": [], "duplicate_version_ids": []},
        "enrichment": {"succeeded_count": 0, "succeeded_ids": []},
        "conversion": {
            "succeeded_count": 0,
            "failed_count": 0,
            "succeeded_ids": [],
            "failed_ids": [],
        },
        "ai_first_candidate_ids": [],
        "article_errors": [],
        "rights_review": [],
        "target": {
            name: {
                "acknowledged": 0,
                "pending": 0,
                "failed": 0,
                "failures": [],
                "ready_status": "unknown",
                "ready_error": None,
                "ready_evidence": [],
                "acknowledged_ids": [],
                "ready_ids": [],
                "invalidated_ready_ids": [],
            }
            for name in ("china", "overseas")
        },
    }
    prepared: list[dict[str, Any]] = []
    for article in selected_articles:
        version_counted = False
        # Local v2 state can contain the former any-category-AI flag. The exact
        # Hub read in _prepare_hub_article below is the current eligibility source.
        article["ai_candidate"] = False

        def count_hub_version(is_new: bool, version: dict[str, Any]) -> None:
            nonlocal version_counted
            if version_counted:
                raise RuntimeErrorSafe("Hub version stage was reported more than once")
            summary["new_versions"] += int(is_new)
            summary["duplicates"] += int(not is_new)
            version_id = version.get("content_version_id")
            if (
                isinstance(version_id, (str, int))
                and not isinstance(version_id, bool)
                and str(version_id)
            ):
                version_id = str(version_id)
                field = "new_version_ids" if is_new else "duplicate_version_ids"
                if version_id not in summary["database"][field]:
                    summary["database"][field].append(version_id)
            article["hub_version"] = {
                **version,
                "status": "new" if is_new else "existing",
                "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            origin = state.get("active_catalog_material_run")
            if (
                origin
                and origin["site_id"] == site_id
                and version_id
                and not article.get("catalog_material_origin")
            ):
                article["catalog_material_origin"] = {
                    **origin,
                    "new_version": version_id if is_new else None,
                }
                state.setdefault("catalog_material_pending", {})[
                    _file_key(article["url"], article["raw_sha256"])
                ] = {}
            article["stage"] = "hub_ingested"
            _record_daily_hub_result(state, site_id, article, is_new, version)
            version_counted = True
            _atomic_json(_state_path_for_data(state), state)

        def count_conversion(succeeded: bool) -> None:
            key = "succeeded" if succeeded else "failed"
            summary["conversion"][f"{key}_count"] += 1
            identity = _article_identity(article)
            if identity not in summary["conversion"][f"{key}_ids"]:
                summary["conversion"][f"{key}_ids"].append(identity)

        try:
            full, is_new, enriched = _prepare_hub_article(
                article,
                state,
                config,
                hub,
                preview,
                on_hub_version=count_hub_version,
                on_conversion=count_conversion,
            )
            if not version_counted:
                _record_daily_hub_result(state, site_id, article, is_new, full)
                summary["new_versions"] += int(is_new)
                summary["duplicates"] += int(not is_new)
                version_id = full.get("content_version_id")
                if (
                    isinstance(version_id, (str, int))
                    and not isinstance(version_id, bool)
                    and str(version_id)
                ):
                    version_id = str(version_id)
                    field = "new_version_ids" if is_new else "duplicate_version_ids"
                    if version_id not in summary["database"][field]:
                        summary["database"][field].append(version_id)
            if issue := article.pop("rights_retested", None):
                summary["rights_review"].append(issue)
            summary["enriched"] += int(enriched)
            if enriched:
                summary["enrichment"]["succeeded_count"] += 1
                version_id = full.get("content_version_id")
                if (
                    isinstance(version_id, (str, int))
                    and not isinstance(version_id, bool)
                    and str(version_id)
                ):
                    version_id = str(version_id)
                    if version_id not in summary["enrichment"]["succeeded_ids"]:
                        summary["enrichment"]["succeeded_ids"].append(version_id)
            if preview:
                article["stage"] = "preview"
                article["preview"] = {
                    "content_version_id": full.get("content_version_id"),
                    "ai_candidate": full.get("ai_candidate"),
                }
                prepared.append(full)
                continue
            if not full.get("source_site") and article.get("site_id") in SITES:
                full["source_site"] = article["site_id"]
            article.update(
                {
                    "stage": "hub_verified",
                    "content_version_id": full["content_version_id"],
                    "markdown_text_variant_id": full["markdown_text_variant_id"],
                    "markdown_sha256": full["markdown_sha256"],
                    "hub_markdown_sha256": full.get("hub_markdown_sha256"),
                    "hub_markdown_sha256_kind": full.get("hub_markdown_sha256_kind"),
                    "ai_candidate": full["ai_candidate"],
                    "enrichment": full,
                }
            )
            if full["ai_candidate"]:
                summary["ai_candidates"] += 1
                version_id = full.get("content_version_id")
                if (
                    isinstance(version_id, (str, int))
                    and not isinstance(version_id, bool)
                    and str(version_id)
                ):
                    version_id = str(version_id)
                    if version_id not in summary["ai_first_candidate_ids"]:
                        summary["ai_first_candidate_ids"].append(version_id)
                prepared.append(full)
            else:
                categories = full.get("categories") or []
                primary = (
                    categories[0].get("key")
                    if categories and isinstance(categories[0], dict)
                    else "unknown"
                )
                reason = (
                    f"Hub source primary category {full.get('source_primary_category')!r} "
                    "conflicts with categories[0]"
                    if primary == "AI"
                    else f"current Hub primary category is {primary!r}"
                )
                _suppress_non_primary_retry(
                    state,
                    full,
                    reason,
                )
                article["stage"] = "complete"
            article.pop("processing_due", None)
            _atomic_json(_state_path_for_data(state), state)
        except Exception as exc:
            if repaired := article.pop("rights_retested", None):
                summary["rights_review"].append(repaired)
            if isinstance(exc, RightsPending):
                issue = _rights_issue(article, exc)
                article["rights_issue"] = issue
                summary["rights_review"].append(issue)
            summary["article_errors"].append(f"{article.get('url')}: {type(exc).__name__}: {exc}")
            article["last_error"] = str(exc)[:500]
            article["stage"] = "pending_retry"
            article.pop("processing_due", None)
            _atomic_json(_state_path_for_data(state), state)
    if preview:
        return summary
    for target in ("china", "overseas"):
        _read_unknown_deliveries(config, state, target, prepared, summary["rights_review"])
        for item in prepared:
            prior = state["target_acks"].get(_target_ack_key(target, item)) or {}
            if prior.get("rights_retested") and prior.get(
                "metadata_fingerprint"
            ) == _target_metadata_fingerprint(item):
                summary["rights_review"].extend(prior.pop("rights_retested"))
        needs = [item for item in prepared if _target_needs_item(state, target, item)]
        waiting_ready = {
            _target_ack_key(target, item)
            for item in prepared
            if state["target_acks"].get(_target_ack_key(target, item), {}).get("ready_pending")
        }
        ready_pending = bool(waiting_ready)
        if not needs and not ready_pending:
            if not prepared and summary["article_errors"]:
                # A raw-only capture cannot confirm target membership or Ready.
                # Keep downstream state unknown so an extraction gap cannot
                # close an earlier Ready failure for this site.
                summary["target"][target]["ready_status"] = "unknown"
                continue
            ready_confirmed = True
            for item in prepared:
                state_key = _target_ack_key(target, item)
                ack = state["target_acks"].get(state_key) or {}
                if ack.get("ack_unknown"):
                    summary["target"][target]["pending"] += 1
                    ready_confirmed = False
                    continue
                if ack.get("status") != "acknowledged" or ack.get(
                    "metadata_fingerprint"
                ) != _target_metadata_fingerprint(item):
                    continue
                summary["target"][target]["acknowledged"] += 1
                summary["target"][target]["acknowledged_ids"].append(state_key)
                if ack.get("ready_pending") is False:
                    summary["target"][target]["ready_ids"].append(state_key)
                else:
                    ready_confirmed = False
            summary["target"][target]["ready_status"] = (
                "succeeded" if ready_confirmed else "unknown"
            )
            continue
        for item in needs:
            _pending_target_attempt(state, target, item)
        _atomic_json(_state_path_for_data(state), state)
        try:
            reply = _stream_target(
                config,
                target,
                needs,
                ready_pending,
                ready_checks=(
                    _pending_ready_articles(state, target, prepared)
                    if ready_pending and not needs
                    else None
                ),
            )
            accepted = _target_receipts(state, target, prepared, reply, summary["rights_review"])
            ack_received_at = dt.datetime.now(dt.timezone.utc).isoformat()
            for item in prepared:
                state_key = _target_ack_key(target, item)
                if state_key in accepted:
                    ack, _ = accepted[state_key]
                    state["target_acks"][state_key] = {
                        "status": "acknowledged",
                        "metadata_fingerprint": ack["metadata_fingerprint"],
                        "ready_pending": reply.get("ready_status") != "succeeded",
                        "ack": ack,
                        "ack_received_at": ack_received_at,
                    }
                    summary["target"][target]["acknowledged"] += 1
                elif (
                    reply.get("ready_status") == "succeeded"
                    and isinstance(state["target_acks"].get(state_key), dict)
                    and state["target_acks"][state_key].get("status") == "acknowledged"
                    and state["target_acks"][state_key].get("metadata_fingerprint")
                    == _target_metadata_fingerprint(item)
                ):
                    state["target_acks"][state_key]["ready_pending"] = False
                    summary["target"][target]["acknowledged"] += 1
                elif (
                    reply.get("ready_status") != "succeeded"
                    and isinstance(state["target_acks"].get(state_key), dict)
                    and state["target_acks"][state_key].get("status") == "acknowledged"
                    and state["target_acks"][state_key].get("metadata_fingerprint")
                    == _target_metadata_fingerprint(item)
                ):
                    # A Ready-only retry cannot revoke the earlier per-item
                    # readback acknowledgement. Keep that ack and report the
                    # failed Ready stage separately.
                    state["target_acks"][state_key]["ready_pending"] = True
                    summary["target"][target]["acknowledged"] += 1
                else:
                    state["target_acks"].setdefault(
                        state_key,
                        {
                            "status": "pending",
                            "metadata_fingerprint": _target_metadata_fingerprint(item),
                            "ready_pending": True,
                        },
                    )
                    summary["target"][target]["pending"] += 1
            target_failures = reply.get("failures") or []
            summary["target"][target]["failed"] = len(target_failures)
            summary["target"][target]["failures"] = [
                {"url": failure["url"], "error": failure["error"]}
                for failure in target_failures
                if isinstance(failure, dict)
                and isinstance(failure.get("url"), str)
                and failure["url"].strip()
                and isinstance(failure.get("error"), str)
                and failure["error"].strip()
            ]
            summary["target"][target]["ready_status"] = (
                "unknown"
                if any(
                    state["target_acks"].get(_target_ack_key(target, item), {}).get("ack_unknown")
                    for item in prepared
                )
                else reply.get("ready_status") or "unknown"
            )
            summary["target"][target]["ready_error"] = _target_ready_error_text(
                reply.get("ready_error")
            )
            summary["target"][target]["ready_evidence"] = _target_ready_evidence(
                reply.get("ready_evidence")
            )
            if reply.get("ready_status") == "succeeded":
                for item in prepared:
                    state_key = _target_ack_key(target, item)
                    if state_key in state["target_acks"]:
                        state["target_acks"][state_key]["ready_pending"] = False
        except Exception as exc:
            summary["target"][target]["failed"] = max(1, len(needs))
            summary["target"][target]["pending"] = len(prepared)
            summary["target"][target]["ready_status"] = "failed"
            summary["target"][target]["ready_error"] = f"{type(exc).__name__}: {exc}"
            summary["target"][target]["ready_evidence"] = list(
                getattr(exc, "diagnostic_evidence", []) or []
            )
            for item in prepared:
                state_key = _target_ack_key(target, item)
                state["target_acks"].setdefault(
                    state_key,
                    {
                        "status": "pending",
                        "metadata_fingerprint": _target_metadata_fingerprint(item),
                        "ready_pending": True,
                    },
                )
        for item in prepared:
            state_key = _target_ack_key(target, item)
            ack = state["target_acks"].get(state_key) or {}
            if state_key in waiting_ready and ack.get("ready_pending") is False:
                _queue_catalog_ready_followup(state, item)
            if ack.get("status") == "acknowledged" and ack.get(
                "metadata_fingerprint"
            ) == _target_metadata_fingerprint(item):
                if state_key not in summary["target"][target]["acknowledged_ids"]:
                    summary["target"][target]["acknowledged_ids"].append(state_key)
                if (
                    ack.get("ready_pending") is False
                    and state_key not in summary["target"][target]["ready_ids"]
                ):
                    summary["target"][target]["ready_ids"].append(state_key)
            elif ack.get("status") == "acknowledged" and ack.get("ready_pending"):
                if state_key not in summary["target"][target]["invalidated_ready_ids"]:
                    summary["target"][target]["invalidated_ready_ids"].append(state_key)
        _atomic_json(_state_path_for_data(state), state)
    for article in selected_articles:
        if article.get("ai_candidate"):
            flags = [
                state["target_acks"].get(_target_ack_key(target, article), {}).get("status")
                == "acknowledged"
                and state["target_acks"]
                .get(_target_ack_key(target, article), {})
                .get("ready_pending")
                is False
                for target in ("china", "overseas")
            ]
            if all(flags):
                article["stage"] = "complete"
        elif article.get("stage") == "hub_verified":
            article["stage"] = "complete"
    _atomic_json(_state_path_for_data(state), state)
    if not preview and not include_url and cursor_anchor is not None:
        state.setdefault("article_cursors", {})[site_id] = _article_identity(cursor_anchor)
        _atomic_json(_state_path_for_data(state), state)
    return summary


def _receipt_stage(
    status: str,
    *,
    count: int | None = None,
    pending_count: int | None = None,
    error: str | None = None,
    evidence: list[str] | None = None,
    request_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"status": status, "evidence": evidence or []}
    if count is not None:
        row["count"] = count
    if pending_count is not None:
        row["pending_count"] = pending_count
    if error:
        row["error"] = error
    if request_budget is not None:
        row["request_budget"] = request_budget
    return row


def _target_ready_error_text(value: Any) -> str | None:
    if isinstance(value, dict):
        parts = [
            f"{kb_id}: {message}"
            for kb_id, message in value.items()
            if isinstance(message, str) and message.strip()
        ]
        return "; ".join(parts) or None
    return value if isinstance(value, str) and value.strip() else None


def _target_ready_evidence(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [
            f"{kb_id}: {item}"
            for kb_id, items in value.items()
            if isinstance(items, list)
            for item in items
            if isinstance(item, str) and item.strip()
        ]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def _ack_stage(value: dict[str, Any]) -> dict[str, Any]:
    result = {key: int(value.get(key) or 0) for key in ("acknowledged", "pending", "failed")}
    result["status"] = (
        "failed" if value.get("failed") else "partial" if value.get("pending") else "succeeded"
    )
    failures = [
        f"{failure['url']}: {failure['error']}"
        for failure in value.get("failures") or []
        if isinstance(failure, dict)
        and isinstance(failure.get("url"), str)
        and failure["url"].strip()
        and isinstance(failure.get("error"), str)
        and failure["error"].strip()
    ]
    result["evidence"] = failures
    result["ready_status"] = value.get("ready_status") or "unknown"
    result["ready_evidence"] = _target_ready_evidence(value.get("ready_evidence"))
    if result["status"] == "failed":
        result["error"] = (
            "target item failure: " + "; ".join(failures)
            if failures
            else str(value.get("ready_error") or "target item acknowledgement failed")
        )
    if result["ready_status"] == "failed":
        result["ready_error"] = str(value.get("ready_error") or "native Ready/index build failed")
    return result


def _receipt_discovery(row):
    if not isinstance(row, dict):
        return row
    result = dict(row)
    for field in ("url", "parent_url"):
        link = row.get(field)
        # Publishers sometimes leave spaces in PDF paths. Keep the original inventory key.
        if (
            isinstance(link, str)
            and " " in link
            and re.fullmatch(r"https?://[^\s/?#]+/[^?#]*(?:[?#]\S*)?", link)
        ):
            result[field] = link.replace(" ", "%20")
    return result


def _write_receipt(
    receipts_dir: Path,
    date_text: str,
    site_id: str,
    stages: dict[str, Any],
    evidence: list[str],
    reason: str | None,
    telemetry: dict[str, Any] | None = None,
    catalog_run: dict[str, Any] | None = None,
    *,
    recovered_catalog: bool = False,
    quality: dict[str, Any] | None = None,
) -> dict[str, Any]:
    flow = _load_flow_module()
    destination = receipts_dir / date_text / f"{site_id}.json"
    old = None
    if destination.is_file():
        old = flow.normalize_receipt(
            json.loads(destination.read_text(encoding="utf-8")), destination
        )
        if catalog_run and any(
            row["run_id"] == catalog_run["run_id"] for row in old.get("catalog_runs", [])
        ):
            return old
    previous_receipt = old or {}
    legacy_monitor = previous_receipt.get("legacy_monitor")
    if stages and "monitor" not in stages and "monitor" in previous_receipt.get("stages", {}):
        legacy_monitor, previous_receipt = previous_receipt, {}
    merged = dict(previous_receipt.get("stages", {}))
    for stage, value in stages.items():
        if stage in flow.COUNT_STAGES:
            previous = merged.get(stage, {})
            count = value.get("count")
            old_count = previous.get("count")
            value = {
                **value,
                "count": (
                    (count + old_count)
                    if count is not None and old_count is not None
                    else count
                    if count is not None
                    else old_count
                ),
            }
            if "pending_count" not in value and "pending_count" in previous:
                value["pending_count"] = previous["pending_count"]
            if stage == "downloaded" and "request_budget" not in value:
                if "request_budget" in previous:
                    value["request_budget"] = previous["request_budget"]
        elif stage in flow.ACK_STAGES:
            previous = merged.get(stage, {})
            for name in ("acknowledged", "pending", "failed"):
                current, prior = value.get(name), previous.get(name)
                value[name] = (
                    (current + prior)
                    if current is not None and prior is not None
                    else current
                    if current is not None
                    else prior
                )
        merged[stage] = value
    merged_telemetry = (
        dict(telemetry or {})
        if not previous_receipt
        else _merge_attempt_telemetry(previous_receipt.get("telemetry"), telemetry)
    )
    statuses = [row.get("status", "unknown") for row in merged.values()]
    failed = [
        value
        for value in merged.values()
        if value.get("status") in {"failed", "partial"}
        or value.get("ready_status") in {"failed", "partial"}
    ]
    ai_count = (merged.get("ai_candidates") or {}).get("count") or 0
    if ai_count and any(
        value.get("ready_status") == "not_required"
        for name, value in merged.items()
        if name in flow.ACK_STAGES
    ):
        failed.append({"status": "partial", "error": "native Ready was marked not_required"})
    run_status = (
        "failed"
        if failed and all(value.get("status") == "failed" for value in failed)
        else "partial"
        if failed or any(value == "unknown" for value in statuses)
        else "succeeded"
    )
    receipt_reason = reason if run_status != "succeeded" else None
    if run_status != "succeeded" and not (
        isinstance(receipt_reason, str) and receipt_reason.strip()
    ):
        receipt_reason = next(
            (
                candidate
                for value in merged.values()
                for candidate in (
                    value.get("error") if value.get("status") in {"failed", "partial"} else None,
                    (
                        value.get("ready_error")
                        if value.get("ready_status") in {"failed", "partial"}
                        else None
                    ),
                )
                if isinstance(candidate, str) and candidate.strip()
            ),
            (
                "native Ready was marked not_required"
                if any(
                    value.get("ready_status") == "not_required"
                    for name, value in merged.items()
                    if name in flow.ACK_STAGES
                )
                else "one or more stages reported failure or partial completion"
            ),
        )
    all_evidence = list(dict.fromkeys(previous_receipt.get("evidence", []) + evidence))
    record = {
        "schema_version": 2,
        "receipt_id": f"{date_text}/{site_id}",
        "date_local": date_text,
        "site_id": site_id,
        "run_status": run_status,
        "reason": receipt_reason,
        "evidence": all_evidence,
        "attempt_count": int((old or {}).get("attempt_count") or 0) + 1,
        "stages": merged,
    }
    if merged_telemetry:
        record["telemetry"] = merged_telemetry
    if quality is not None:
        record["collection_quality"] = quality
    if legacy_monitor:
        record["legacy_monitor"] = legacy_monitor
    if catalog_run is not None:
        active_rules = _site_catalog_rules(site_id, flow=flow)
        recorded = catalog_run.get("catalog_rules")
        if recorded is not None and recorded != active_rules and not recovered_catalog:
            raise RuntimeErrorSafe("new catalog receipt does not use the active site rules")
        if recorded is None and not recovered_catalog:
            catalog_run = {**catalog_run, "catalog_rules": active_rules}
        catalog_run = dict(catalog_run)
        for field in ("baseline_discoveries", "changes"):
            if isinstance(catalog_run.get(field), list):
                catalog_run[field] = [_receipt_discovery(row) for row in catalog_run[field]]
        record["catalog_runs"] = [*(old or {}).get("catalog_runs", []), catalog_run]
    elif old and "catalog_runs" in old:
        record["catalog_runs"] = old["catalog_runs"]
    normalized = flow.normalize_receipt(record, destination)
    _atomic_json(destination, normalized)
    return normalized


def _merge_attempt_telemetry(
    previous: dict[str, Any] | None, current: dict[str, Any] | None
) -> dict[str, Any]:
    """Keep cumulative fields only when every attempt supplied that field."""
    if previous is None or current is None:
        return {}

    merged: dict[str, Any] = {}

    def merge_sum(
        target: dict[str, Any], old: dict[str, Any], new: dict[str, Any], name: str
    ) -> None:
        if name in old and name in new:
            target[name] = old[name] + new[name]

    def merge_ids(
        target: dict[str, Any], old: dict[str, Any], new: dict[str, Any], name: str
    ) -> None:
        if name in old and name in new:
            target[name] = sorted(set(old[name]) | set(new[name]))

    merge_sum(merged, previous, current, "elapsed_seconds")
    if "rights_review" in previous or "rights_review" in current:
        merged["rights_review"] = previous.get("rights_review", []) + current.get(
            "rights_review", []
        )
    old_source = previous.get("source") or {}
    new_source = current.get("source") or {}
    if isinstance(old_source, dict) and isinstance(new_source, dict):
        source: dict[str, Any] = {}
        for name in ("request_count", "pages_visited", "links_discovered"):
            merge_sum(source, old_source, new_source, name)
        if "files_by_type" in old_source and "files_by_type" in new_source:
            source["files_by_type"] = {
                kind: old_source["files_by_type"][kind] + new_source["files_by_type"][kind]
                for kind in ("html", "pdf", "other")
            }
        for name in ("file_ids", "page_ids", "link_ids"):
            merge_ids(source, old_source, new_source, name)
        if source:
            merged["source"] = source

    for group, counters, identities in (
        ("database", (), ("new_version_ids", "duplicate_version_ids")),
        ("enrichment", ("succeeded_count",), ("succeeded_ids",)),
        ("conversion", ("succeeded_count", "failed_count"), ("succeeded_ids", "failed_ids")),
    ):
        old_group = previous.get(group) or {}
        new_group = current.get(group) or {}
        if isinstance(old_group, dict) and isinstance(new_group, dict):
            value: dict[str, Any] = {}
            for name in counters:
                merge_sum(value, old_group, new_group, name)
            for name in identities:
                merge_ids(value, old_group, new_group, name)
            if value:
                merged[group] = value

    merge_sum(merged, previous, current, "ai_first_candidate_count")
    merge_ids(merged, previous, current, "ai_first_candidate_ids")

    old_targets = previous.get("targets") or {}
    new_targets = current.get("targets") or {}
    if isinstance(old_targets, dict) and isinstance(new_targets, dict):
        targets: dict[str, Any] = {}
        for target in old_targets.keys() & new_targets.keys():
            old_target = old_targets[target]
            new_target = new_targets[target]
            if not isinstance(old_target, dict) or not isinstance(new_target, dict):
                continue
            value: dict[str, Any] = {}
            merge_ids(value, old_target, new_target, "acknowledged_ids")
            if "ready_status" in new_target:
                value["ready_status"] = new_target["ready_status"]
            if (
                "ready_ids" in old_target
                and "ready_ids" in new_target
                and "invalidated_ready_ids" in new_target
            ):
                ready_ids = set(old_target["ready_ids"])
                ready_ids.difference_update(new_target["invalidated_ready_ids"])
                ready_ids.update(new_target["ready_ids"])
                value["ready_ids"] = sorted(ready_ids)
            if (
                "invalidated_ready_ids" in old_target
                and "invalidated_ready_ids" in new_target
                and "ready_ids" in new_target
            ):
                invalidated = set(old_target["invalidated_ready_ids"])
                invalidated.update(new_target["invalidated_ready_ids"])
                invalidated.difference_update(new_target["ready_ids"])
                value["invalidated_ready_ids"] = sorted(invalidated)
            if value:
                targets[target] = value
        if targets:
            merged["targets"] = targets
    return merged


def run_monitor(
    site_id: str, config: dict[str, Any], state: dict[str, Any], crawler: _BudgetCrawler
) -> dict[str, Any]:
    site = SITES[site_id]
    crawler.begin_site(4)
    url = site.seeds[0]
    try:
        body, headers, final_url = crawler._request(url, timeout=40, delay_seconds=site.delay)
        success = bool(body) and bool(headers)
        return {
            "status": "succeeded" if success else "failed",
            "error": None if success else "monitor response was empty",
            "request_count": crawler.site_attempts,
            "page_id": (
                hashlib.sha256(_canonical_url(final_url).encode("utf-8")).hexdigest()
                if success
                else None
            ),
            "evidence": [
                f"requested {url}; response bytes={len(body)}; final_host={urlsplit(final_url).hostname}"
            ],
        }
    except Exception as exc:
        return {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "request_count": crawler.site_attempts,
            "page_id": None,
            "evidence": [url],
        }


def _new_crawler(data_root: Path) -> _BudgetCrawler:
    return _BudgetCrawler(
        SimpleNamespace(data_root=data_root),
        str(data_root / "download-staging"),
        "AI-Actuarial-Local-Flow/1.0",
        default_delay_seconds=0.5,
    )


def _catalog_caa_fetch(site: Site, crawler: _BudgetCrawler, url: str):
    if crawler.caa_cookie is None:
        _body, headers, _ = crawler._request(site.seeds[0], timeout=12, delay_seconds=site.delay)
        cookie = (headers.get("set-cookie") or "").split(";", 1)[0]
        crawler.caa_cookie = cookie if "=" in cookie else ""
    query = dict(parse_qsl(urlsplit(url).query))
    page = int(query.get("page", "1"))
    headers = {
        "Referer": site.seeds[0],
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if crawler.caa_cookie:
        headers["Cookie"] = crawler.caa_cookie
    raw, response_headers, final = crawler._request_post(
        url,
        urlencode({"pageNo": page, "pageSize": 50}).encode("ascii"),
        headers,
        timeout=12,
        delay_seconds=site.delay,
    )
    return raw, response_headers, final


def _catalog_caa_entries(
    site: Site, url: str, body: bytes
) -> tuple[list[dict[str, Any]], list[str]]:
    payload = json.loads(body)
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("rows"), list)
        or "records" not in payload
    ):
        raise ValueError("CAA did not return its public catalog and page total")
    query = dict(parse_qsl(urlsplit(url).query))
    page = int(query.get("page", "1"))
    total = int(payload["records"])
    work: list[dict[str, Any]] = []
    _enqueue_caa_results(
        site,
        {
            "url": url,
            "kind": "json_post",
            "page": page,
            "page_size": 50,
            "news_type": query["newsType"],
        },
        body,
        url,
        work,
        set(),
    )
    if page * 50 < total and not any(row.get("kind") == "json_post" for row in work):
        raise ValueError("CAA pagination exceeds the current enumerator boundary")
    return [
        {
            "url": row["url"],
            "title": row["title"],
            "parent_url": url,
            "version_hint": "",
            "kind": "file" if row.get("kind") == "document" else "page",
        }
        for row in work
        if row["kind"] in {"page", "document"}
    ], [row["url"] for row in work if row["kind"] == "json_post"]


def _catalog_parse_observation(site: Site, scope: Scope, page, raw):
    url = page["url"]
    if scope.format == "file":
        original_format = inspect_original(raw, page["content_type"], url)
        page["original_format"] = original_format
        if _detect_kind(raw, page["content_type"], url, original_format=original_format) not in {
            "pdf",
            "pptx",
            "docx",
            "xlsx",
            "office_ole",
        }:
            raise ValueError("archived attachment did not return a recognized original")
        return [
            {
                "url": _canonical_url(scope.url),
                "title": scope.title or Path(urlsplit(url).path).name,
                "kind": "file",
                "version_hint": page["sha256"],
                "parent_url": url,
                **({"attribution_url": scope.source_url} if scope.source_url else {}),
                "cached_original": page["artifact_path"],
            }
        ], []
    if scope.format == "caa":
        return _catalog_caa_entries(site, url, raw)
    headers = {"x-wp-totalpages": page["wp_total_pages"]} if page.get("wp_total_pages") else {}
    entries, successors = parse_catalog_page(scope, url, raw, headers, _canonical_url)
    if scope.format == "swiss":
        entries.extend(
            {
                "url": candidate,
                "title": item["title"],
                "kind": "file",
                "version_hint": "",
                "parent_url": url,
            }
            for item in _parse_swiss_embedded_documents(raw.decode("utf-8", errors="replace"))
            if _swiss_document_is_relevant(item)
            and (candidate := _canonical_http_link(url, item["url"]))
            and _allowed_host(candidate, site)
        )
    if url == SOA_AI_ENTRY_LINKS[1]["url"]:
        parser = _SoaAiReportsParser()
        parser.feed(raw.decode("utf-8", errors="replace"))
        hints = {
            linked: period
            for href, _, period in parser.report_links
            if (linked := _canonical_http_link(url, href)) and period
        }
        for entry in entries:
            if entry["url"] in hints:
                entry["date_hint"] = hints[entry["url"]]
    entries = [
        row
        for row in entries
        if _allowed_host(row["url"], site)
        and (
            site.site_id == "aict"
            or url == SOA_AI_ENTRY_LINKS[1]["url"]
            or _site_candidate_allowed(site, row["url"], row["title"])
        )
    ]
    if not entries and not successors and scope.format != "sitemap":
        raise ValueError("no verified catalog entries or pagination in this response")
    return entries, successors


def _replay_catalog(site_id: str, state: dict[str, Any], run_id: str | None) -> dict[str, Any]:
    site = SITES[site_id]
    archive = state["sites"].get(site_id, {}).get("catalog", {})
    report = []
    for scope in SITE_SKILLS[site_id][1]:
        key = scope_key(scope)
        history = archive.get("scopes", {}).get(key, {})
        active = archive.get("pending", {}).get(key)
        shared_stop = archive.get("shared_catalog_stops", {}).get(key)
        snapshot = history.get("snapshots", {}).get(run_id or history.get("baseline"))
        scope_report = {"scope_id": key, "scope_url": scope.url}
        report.append(scope_report)
        if not snapshot or ((active or shared_stop) and not run_id):
            pending = active or {}
            stop = shared_stop or pending
            page = stop.get("last_response")
            if page:
                raw = _verified_article_raw_bytes(
                    {"artifact_path": page["artifact_path"], "raw_sha256": page["sha256"]}
                )
                if scope.format == "file":
                    page = {
                        **page,
                        "original_format": inspect_original(
                            raw, page.get("content_type") or "", page["url"]
                        ),
                    }
            scope_report.update(
                status="pending",
                resume_url=stop.get("resume_url") or (pending.get("queue") or [scope.url])[0],
                evidence=page,
                raw_verified=True if page else None,
                previous_snapshot_id=history.get("baseline"),
            )
            if scope.page_query_key:
                old_key = scope_key(replace(scope, page_query_key=None))
                old = archive.get("scopes", {}).get(old_key, {})
                legacy = old.get("snapshots", {}).get(run_id or old.get("baseline"))
                if legacy:
                    archived_page = legacy["pages"][0]
                    _verified_article_raw_bytes(
                        {
                            "artifact_path": archived_page["artifact_path"],
                            "raw_sha256": archived_page["sha256"],
                        }
                    )
                    scope_report["superseded_snapshot"] = {
                        "scope_id": old_key,
                        "run_id": legacy["run_id"],
                        "sha256": archived_page["sha256"],
                        "artifact_path": archived_page["artifact_path"],
                        "reason": "earlier scope did not verify the publisher's numbered pages",
                    }
            continue
        file_originals = []
        for page in snapshot["pages"]:
            raw = _verified_article_raw_bytes(
                {"artifact_path": page["artifact_path"], "raw_sha256": page["sha256"]}
            )
            evidence = dict(page)
            observed, next_pages = _catalog_parse_observation(site, scope, evidence, raw)
            expected = [
                {
                    key: value
                    for key, value in catalog_observed_source(row, [page]).items()
                    if key not in {"source_site", "parent_sha256"}
                }
                for row in page["entries"]
            ]
            if observed != expected or next_pages != page["next_pages"]:
                raise RuntimeErrorSafe(
                    f"catalog evidence replay disagreed with snapshot at {page['url']}"
                )
            if scope.format == "file":
                file_originals.append(
                    {key: evidence[key] for key in ("url", "sha256", "original_format")}
                )
        stable = compare_entries(
            snapshot["entries"],
            list(reversed(snapshot["entries"])),
            page_query_key=scope.page_query_key,
        )
        if stable:
            raise RuntimeErrorSafe("identical scoped catalog produced changes on replay")
        scope_report.update(
            status="verified",
            snapshot_id=snapshot["run_id"],
            pages=len(snapshot["pages"]),
            entries=len(snapshot["entries"]),
            changes=stable,
        )
        if scope.format == "file":
            scope_report["file_originals"] = file_originals
    return {
        "schema_version": 1,
        "site_id": site_id,
        "http_requests": 0,
        "scopes": report,
        "translation_reviews": list(archive.get("translation_reviews", {}).values()),
    }


def _site_catalog_rules(site_id, *, flow=None):
    scopes = [
        {
            "scope_id": scope_key(scope),
            "url": scope.url,
            "owners": (
                sorted(
                    owner for owner, (_, registered) in SITE_SKILLS.items() if scope in registered
                )
                if scope.shared
                else [site_id]
            ),
        }
        for scope in SITE_SKILLS[site_id][1]
    ]
    version = (flow or _load_flow_module()).catalog_rule_version(site_id, scopes)
    return {"version": version, "scopes": scopes}


def _observe_catalog_scopes(
    site: Site,
    date_text: str,
    state: dict[str, Any],
    crawler: _BudgetCrawler,
    data_root: Path,
    *,
    shared: dict[str, Any] | None = None,
    stage_partial: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    site_state = state["sites"].setdefault(site.site_id, {})
    inventory = site_state.setdefault("catalog", {})
    pending = inventory.setdefault("pending", {})
    if shared is None:
        shared = {}
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    run_id = hashlib.sha256(f"{site.site_id}|{date_text}|{time.time_ns()}".encode()).hexdigest()
    execution_id = shared.setdefault("execution_id", run_id)
    observations = []
    round_changes = []
    scopes = SITE_SKILLS[site.site_id][1]
    rules = _site_catalog_rules(site.site_id)
    start = next(
        (
            index
            for index, scope in enumerate(scopes)
            if scope_key(scope) == inventory.get("budget_next_scope")
        ),
        0,
    )
    scopes = scopes[start:] + scopes[:start]
    next_scope = None

    def outcome() -> dict[str, Any]:
        remaining = [
            {
                "scope_id": scope_key(scope),
                "url": scope.url,
                "status": "pending",
                "resume_url": scope.url,
                "error": "observation interrupted before reaching scope",
            }
            for scope in scopes[len(observations) :]
        ]
        statuses = [*observations, *remaining]
        return {
            "run_id": run_id,
            "catalog_execution_id": execution_id,
            "site_id": site.site_id,
            "date_local": date_text,
            "observed_at": now,
            "catalog_rules": rules,
            "status": (
                "complete" if all(row["status"] == "complete" for row in statuses) else "pending"
            ),
            "scopes": statuses,
            "changes": list(round_changes),
        }

    def checkpoint_receipt() -> None:
        run = _catalog_run_summary(inventory, outcome(), crawler)
        inventory.setdefault("receipt_outbox", {})[run_id] = {
            "run": {**run, "observation_only": True, "processing_interrupted": True}
        }
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_ACTIVE_STATE_PATH, state)

    for index, scope in enumerate(scopes):
        page_number = partial(pagination_number, page_query_key=scope.page_query_key)
        requests_before = getattr(crawler, "site_attempts", 0)
        key = scope_key(scope)
        reused = shared.get(key) if scope.shared else None
        designated_owner = SOA_BULLETIN_OWNER if scope == SOA_BULLETIN else None
        if designated_owner and site.site_id != designated_owner and not reused:
            owner_inventory = state["sites"].get(designated_owner, {}).get("catalog", {})
            owner_observation = owner_inventory.get("owned_scope_observations", {}).get(key)
            if owner_observation and owner_observation.get("date_local") == date_text:
                reused = owner_observation
            if reused and reused.get("snapshot_id"):
                version = owner_inventory["scopes"][key]["snapshots"][reused["snapshot_id"]]
                reused = {
                    **reused,
                    "pages": version["pages"],
                    "entries": version["entries"],
                }
            if not reused:
                result = {
                    "scope_id": key,
                    "url": scope.url,
                    "status": "pending",
                    "resume_url": scope.url,
                    "last_complete": (inventory.get("scopes", {}).get(key) or {}).get("baseline"),
                    "error": f"Awaiting designated catalog owner {designated_owner} for {date_text}",
                    "required_observation_owner": designated_owner,
                }
                inventory.setdefault("shared_catalog_stops", {})[key] = result
                observations.append(result)
                checkpoint_receipt()
                continue
        reused_execution = reused.get("execution_id") if reused else None
        borrowed = (
            {"reused_prior_execution": True}
            if reused_execution and reused_execution != execution_id
            else {}
        )
        if reused and reused["site_id"] == site.site_id:
            reused = None
        if reused and reused.get("stop"):
            result = {
                **reused["stop"],
                **borrowed,
                "last_complete": (inventory.get("scopes", {}).get(key) or {}).get("baseline"),
            }
            inventory.setdefault("shared_catalog_stops", {})[key] = result
            observations.append(result)
            checkpoint_receipt()
            continue
        inventory.setdefault("shared_catalog_stops", {}).pop(key, None)
        checkpoint = pending.setdefault(
            key,
            {
                "id": run_id,
                "started_at": now,
                "plan_date": date_text,
                "queue": [scope.url],
                "pages": {},
                "errors": [],
            },
        )
        stop = None
        if reused:
            pages = reused["pages"]
            rows = [{**row, "source_site": site.site_id} for row in reused["entries"]]
        else:
            queue = checkpoint["queue"]
            recorded = checkpoint["pages"]
            verify = checkpoint.setdefault("verify_pages", [])
            closing = checkpoint.setdefault("closing_pages", [])
            observed_day = now[:10]
            if recorded and (
                checkpoint.get("plan_date") != date_text
                or checkpoint.get("last_observed_day", checkpoint["started_at"][:10])
                != observed_day
            ):
                if not checkpoint.get("stability_check"):
                    checkpoint["stability_check"] = True
                    checkpoint["verify_head"] = scope.url in recorded
                    checkpoint["revalidated_from"] = {
                        "run_id": checkpoint["id"],
                        "resume_url": (queue or [scope.url])[0],
                        "pages": list(recorded.values()),
                    }
                if not checkpoint.get("checking_saved_pages"):
                    verify[:] = sorted(
                        [
                            url
                            for url in recorded
                            if url not in verify
                            and (url != scope.url or not checkpoint["verify_head"])
                        ]
                        + verify,
                        key=page_number,
                    )
                elif not checkpoint.get("checking_boundaries"):
                    tail = max(recorded, key=page_number)
                    closing[:] = list(dict.fromkeys((tail, scope.url)))
                    checkpoint["checking_boundaries"] = True
            checkpoint.update(plan_date=date_text, last_observed_day=observed_day)

            while queue or verify or checkpoint.get("verify_head") or closing:
                if checkpoint.get("verify_head"):
                    url = scope.url
                elif queue:
                    url = queue[0]
                    if scope.format == "html" and recorded:
                        gap = preceding_pagination_url(
                            url,
                            {page_number(page_url) for page_url in recorded},
                            scope.page_query_key,
                        )
                        if gap:
                            url = _canonical_url(gap)
                            if url in queue:
                                queue.remove(url)
                            queue.insert(0, url)
                elif verify:
                    checkpoint["checking_saved_pages"] = True
                    url = verify[0]
                else:
                    url = closing[0]
                crawler.catalog_request_kind = (
                    "attachment" if scope.format == "file" else "directory"
                )
                try:
                    raw, headers, final = (
                        _catalog_caa_fetch(site, crawler, url)
                        if scope.format == "caa"
                        else crawler._request(url, timeout=12, delay_seconds=site.delay)
                    )
                    if len(raw) > MAX_ARTICLE_BYTES:
                        raise RuntimeErrorSafe("catalog response exceeds the bounded original size")
                    digest = hashlib.sha256(raw).hexdigest()
                    artifact = _persist_capture(
                        crawler, site.site_id, final, data_root, raw, digest
                    )
                    observed = dt.datetime.now(dt.timezone.utc).isoformat()
                    final = _canonical_url(final)
                    page = {
                        "requested_url": url,
                        "url": final,
                        "observed_at": observed,
                        "sha256": digest,
                        "artifact_path": str(artifact),
                        "content_type": headers.get("content-type", ""),
                        "etag": headers.get("etag"),
                        "last_modified": headers.get("last-modified"),
                        "wp_total_pages": headers.get("x-wp-totalpages"),
                    }
                    checkpoint["last_response"] = page
                    requested = urlsplit(_canonical_url(url))
                    resolved = urlsplit(final)
                    if (
                        requested.path.removesuffix("index.html").rstrip("/")
                        != resolved.path.removesuffix("index.html").rstrip("/")
                        or requested.query != resolved.query
                    ):
                        raise ValueError("catalog response redirected outside its registered page")
                    entries, successors = _catalog_parse_observation(site, scope, page, raw)
                    previous = recorded.get(url)
                    if previous:
                        previous_entries = [
                            {
                                name: value
                                for name, value in catalog_observed_source(row, [previous]).items()
                                if name not in {"parent_sha256", "source_site"}
                            }
                            for row in previous["entries"]
                        ]
                        if previous_entries != entries or previous["next_pages"] != successors:
                            # Changes during a multi-day scan invalidate its unfinished coverage.
                            checkpoint["revalidated_from"]["mismatch"] = {
                                "url": url,
                                "before_sha256": previous["sha256"],
                                "after_sha256": digest,
                                "observed_at": observed,
                            }
                            recorded.clear()
                            verify.clear()
                            closing.clear()
                            queue[:] = [scope.url]
                            checkpoint.update(
                                verify_head=False,
                                stability_check=False,
                                checking_saved_pages=False,
                                checking_boundaries=False,
                            )
                            if url != scope.url:
                                if _ACTIVE_STATE_PATH is not None:
                                    _atomic_json(_ACTIVE_STATE_PATH, state)
                                continue
                            previous = None
                    if any(
                        final == item["url"] for other, item in recorded.items() if other != url
                    ):
                        raise ValueError(
                            "a later catalog page redirected to an already observed page"
                        )
                    if scope.format == "html" and any(
                        item["sha256"] == digest and page_number(other) != page_number(url)
                        for other, item in recorded.items()
                        if other != url
                    ):
                        raise ValueError(
                            "numbered catalog page repeated an earlier page's original"
                        )
                    for row in entries:
                        row["parent_sha256"] = digest
                        row["source_site"] = site.site_id
                    recorded[url] = {**page, "entries": entries, "next_pages": successors}
                    if previous:
                        if url in verify:
                            verify.remove(url)
                        if url == scope.url:
                            checkpoint["verify_head"] = False
                        if not queue and not verify and closing and url == closing[0]:
                            closing.pop(0)
                    else:
                        queue.remove(url)
                        queue.extend(
                            successor
                            for successor in successors
                            if successor not in recorded
                            and successor not in queue
                            and _allowed_host(successor, site)
                        )
                        if scope.format == "html":
                            queue.sort(key=page_number)
                    if _ACTIVE_STATE_PATH is not None:
                        _atomic_json(_ACTIVE_STATE_PATH, state)
                except Exception as exc:
                    stop = f"{type(exc).__name__}: {exc}"
                    checkpoint["errors"].append({"url": url, "at": now, "error": stop})
                    break
            pages = list(checkpoint["pages"].values())
            rows = [entry for page in pages for entry in page["entries"]]
            if not rows and not stop:
                checkpoint["queue"] = [scope.url]
                checkpoint["pages"] = {}
                url = scope.url
                stop = "catalog had no verified material entries; baseline remains unestablished"
        if stop:
            if stage_partial and pages:
                prior_scope = inventory.get("scopes", {}).get(key, {})
                prior = prior_scope.get("snapshots", {}).get(prior_scope.get("baseline"))
                if prior:
                    verified_additions = [
                        row
                        for row in catalog_difference(scope, prior, rows)
                        if row["change"] in {"new_url", "version_clue"}
                    ]
                    stage_catalog_candidates(
                        inventory,
                        key,
                        checkpoint["id"],
                        verified_additions,
                        checkpoint.setdefault("staged_changes", []),
                    )
            if next_scope is None and stop.startswith("RequestBudgetExceeded:"):
                next_index = index + int(getattr(crawler, "site_attempts", 0) > requests_before)
                next_scope = scope_key(scopes[next_index % len(scopes)])
                inventory["budget_next_scope"] = next_scope
            result = {
                "scope_id": key,
                "url": scope.url,
                "status": "pending",
                "resume_url": url,
                "last_complete": (inventory.get("scopes", {}).get(key) or {}).get("baseline"),
                "error": stop,
                "page_count": len(pages),
                "last_response": checkpoint.get("last_response"),
                "observation_owner": site.site_id,
                "observation_run_id": run_id,
                "observation_execution_id": execution_id,
                "observation_at": now,
            }
            checkpoint["resume_url"] = url
            if scope.shared:
                shared[key] = {
                    "site_id": site.site_id,
                    "date_local": date_text,
                    "stop": result,
                    "execution_id": execution_id,
                }
                if designated_owner:
                    inventory.setdefault("owned_scope_observations", {})[key] = shared[key]
            observations.append(result)
            checkpoint_receipt()
            continue
        if scope.shared and not reused:
            shared[key] = {
                "site_id": site.site_id,
                "date_local": date_text,
                "run_id": run_id,
                "observed_at": now,
                "execution_id": execution_id,
                "pages": pages,
                "entries": rows,
            }
        snapshot = finish_scope(
            inventory,
            scope,
            run_id,
            now,
            rows,
            pages,
            staged_changes=checkpoint.get("staged_changes"),
        )
        if designated_owner and not reused:
            inventory.setdefault("owned_scope_observations", {})[key] = {
                field: shared[key][field]
                for field in ("site_id", "date_local", "run_id", "observed_at", "execution_id")
            } | {"snapshot_id": run_id}
        if checkpoint.get("revalidated_from"):
            snapshot["revalidated_from"] = checkpoint["revalidated_from"]
        pending.pop(key)
        if not (designated_owner and reused):
            round_changes.extend(snapshot["changes"])
        observing_run_id = reused["run_id"] if reused else run_id
        observations.append(
            {
                "scope_id": key,
                "url": scope.url,
                "status": "complete",
                "snapshot_id": run_id,
                "previous_snapshot_id": snapshot["previous_run_id"],
                "observation_owner": reused["site_id"] if reused else site.site_id,
                "observation_run_id": (
                    observing_run_id if designated_owner or reused else checkpoint["id"]
                ),
                "observation_execution_id": reused_execution or execution_id,
                "observation_at": reused["observed_at"] if reused else now,
                **(
                    {
                        "observation_snapshot_id": observing_run_id,
                        "observation_sha256": pages[0]["sha256"],
                    }
                    if designated_owner
                    else {}
                ),
                **borrowed,
                "entry_count": len(rows),
                "page_count": len(pages),
                **(
                    {"revalidated_resume_url": checkpoint["revalidated_from"]["resume_url"]}
                    if "revalidated_from" in checkpoint
                    else {}
                ),
            }
        )
        checkpoint_receipt()
    if next_scope is None:
        inventory.pop("budget_next_scope", None)
    return inventory, outcome()


def _pending_capture_frontier(capture_state):
    queue = capture_state.get("queue") or []
    return [*queue[capture_state.get("cursor", 0) :], *capture_state.get("retry_queue", [])]


def _is_soa_bulletin_directory(url):
    parts = urlsplit(url)
    return parts.netloc in {"www.soa.org", "soa.org"} and parts.path.rstrip("/") == urlsplit(
        SOA_BULLETIN.url
    ).path.rstrip("/")


def _remember_soa_bulletin_discovery(inventory, url, source):
    candidate = inventory.setdefault("candidates", {}).setdefault(
        url, {"lane": "history", "generation": "legacy", "sources": []}
    )
    candidate["state"] = "shared_catalog"
    if source and source not in candidate["sources"]:
        candidate["sources"].append(source)
    return candidate


def _retain_soa_bulletin_cursor(inventory, site_id, row):
    source = next(
        (
            origin
            for origin in inventory.get("candidates", {}).get(row["url"], {}).get("sources", [])
            if origin["parent_url"] == row.get("referrer")
        ),
        None,
    )
    if source is None and row.get("referrer") and not _is_soa_bulletin_directory(row["referrer"]):
        source = {
            "parent_url": row["referrer"],
            "source_site": site_id,
            "kind": "page",
            "title": row.get("title", ""),
            "source": "catalog_capture_cursor",
        }
    candidate = _remember_soa_bulletin_discovery(inventory, row["url"], source)
    if row.get("attempts", 0) > candidate.get("attempts", 0):
        candidate.update(attempts=row["attempts"], last_error=row.get("last_error"))


def _catalog_legacy_sources(candidate):
    return [
        source
        for source in candidate.get("sources", [])
        if source.get("source") == "legacy_discovery_cursor"
    ]


def _catalog_run_summary(
    inventory: dict[str, Any],
    observation: dict[str, Any],
    crawler: _BudgetCrawler,
    *,
    capture_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    candidates = inventory.get("candidates", {})
    pending = {
        url: (candidate["lane"], bool(candidate.get("attempts")))
        for url, candidate in candidates.items()
        if candidate["state"] == "queued"
    }
    frontier = _pending_capture_frontier(capture_state or {})
    for row in frontier:
        pending.setdefault(row["url"], (_catalog_work_lane(row), bool(row.get("attempts"))))
    stops = []
    for row in sorted(
        {row["url"]: row for row in reversed(frontier)}.values(),
        key=lambda item: (_catalog_work_lane(item) != "changed", not item.get("last_error")),
    )[:8]:
        url = row["url"]
        stop = {
            "url": url,
            "lane": _catalog_work_lane(row),
            "attempts": row.get("attempts", 0),
            "error": row.get("last_error"),
        }
        parent = row.get("referrer")
        if not parent or parent == url:
            parents = {
                source["parent_url"] for source in _catalog_legacy_sources(candidates.get(url, {}))
            }
            parent = next(iter(parents)) if len(parents) == 1 else None
        if parent and parent != url:
            stop["parent_url"] = parent
        stops.append(stop)
    history = sum(lane == "history" for lane, _ in pending.values())
    bulletin_sources = {
        (row["parent_url"], row.get("source_site"), row.get("title")): row
        for candidate in candidates.values()
        if candidate["state"] == "shared_catalog"
        for row in candidate["sources"]
    }
    if bulletin_sources:
        observation = {
            **observation,
            "scopes": [
                (
                    {**row, "discovery_sources": list(bulletin_sources.values())}
                    if row["url"] == SOA_BULLETIN.url
                    else row
                )
                for row in observation["scopes"]
            ],
        }
    discovered = {
        (entry["url"], entry.get("parent_url")): entry
        for scope in observation.get("scopes", [])
        if "previous_snapshot_id" in scope and scope["previous_snapshot_id"] is None
        for entry in (
            inventory.get("scopes", {})
            .get(scope["scope_id"], {})
            .get("snapshots", {})
            .get(scope.get("snapshot_id"), {})
            .get("entries", [])
        )
    }
    return {
        **observation,
        **(
            {
                "baseline_discoveries": [
                    {key: row.get(key) for key in ("url", "kind", "title", "parent_url")}
                    | {"change": "initial"}
                    for row in discovered.values()
                ]
            }
            if discovered
            else {}
        ),
        "request_count": getattr(crawler, "site_attempts", 0),
        "request_limit": getattr(crawler, "site_budget", MAX_SITE_REQUESTS),
        "request_breakdown": dict(getattr(crawler, "request_counts", {})),
        "history_remaining": history if observation["status"] == "complete" else None,
        "known_history_remaining": history,
        "changed_remaining": sum(lane == "changed" for lane, _ in pending.values()),
        "retry_remaining": sum(retry for _, retry in pending.values()),
        "history_cursor": (capture_state or {}).get("history_progress"),
        "collection_stops": stops,
        "translation_reviews": [
            review
            for review in inventory.get("translation_reviews", {}).values()
            if review["status"] == "pending"
        ],
    }


def _current_portal_stops(run):
    """Keep pending URLs without projecting an old error as a fresh failure."""
    stops = run.get("collection_stops", [])
    events = run.get("collection_failures")
    if events is None:
        # Preserve historical public cards on replay. Only the new event list
        # distinguishes a pending URL from one that failed in this exact run.
        return stops
    current = {row["url"]: row for row in events}
    return [
        *current.values(),
        *({**row, "error": None} for row in stops if row["url"] not in current),
    ]


def _queue_source_catalog_runs(state, directory, runs):
    flow = _load_flow_module()
    receipts = _load_receipts(directory)
    followups = flow.read_catalog_followups(directory)
    readbacks = flow._catalog_confirmed_readbacks(followups.values())
    backlog_readbacks = flow._catalog_backlog_readbacks(readbacks)
    by_day = {}
    for run in runs:
        key = (run["date_local"], run["site_id"])
        receipt = receipts.setdefault(key, {})
        receipt["catalog_runs"] = [
            past for past in receipt.get("catalog_runs", []) if past["run_id"] != run["run_id"]
        ] + [run]
        by_day.setdefault(key[0], []).append(run)
    pending = state.setdefault("pending_source_portal_catalog_runs", {})
    for day, day_runs in by_day.items():
        ledger = flow._catalog_week(
            dt.date.fromisoformat(day),
            receipts,
            local_days=1,
            followups=followups,
            source_run_ids={run["run_id"] for run in day_runs},
        )
        for run in day_runs:
            site, run_id = run["site_id"], run["run_id"]
            scopes = run.get("scopes", [])
            scope_keys = {source_portal_for_observation(site, scope["url"]) for scope in scopes}
            if not scope_keys:
                scope_keys = {source_portal_for_observation(site, "")}
            events = {
                (event["url"], event.get("raw_sha256")): {
                    **event,
                    "targets": flow._catalog_resolved_targets(
                        event, readbacks, backlog_readbacks, run_id
                    ),
                }
                for event in run.get("material_events", [])
            }
            for event in ledger["material_events"]:
                if event["run_id"] == run_id:
                    events[(event["url"], event.get("raw_sha256"))] = event
            originals_by_version = {
                (event["url"], event.get("version_id")): event for event in events.values()
            }
            budget_reached = (
                bool(run.get("request_limit")) and run.get("request_count") == run["request_limit"]
            )
            stops = _current_portal_stops(run)

            def portal_for(row):
                parents = (
                    [row["parent_url"]]
                    if row.get("parent_url")
                    else [
                        source["parent_url"]
                        for source in row.get("sources", [])
                        if source.get("parent_url")
                    ]
                )
                key = source_portal_for_observation(site, row["url"], next(iter(parents), ""))
                # A generic SOA URL alone cannot establish a new ordinary research projection.
                if site == "soa" and key == "soa-research-topics" and key not in scope_keys:
                    if not parents or any(
                        parent == row["url"]
                        or not _allowed_host(parent, SITES[site])
                        or source_portal_for_observation(site, row["url"], parent) != key
                        for parent in parents
                    ):
                        return None
                return key

            keys = scope_keys | {portal_for(row) for row in (*events.values(), *stops)}
            for key in keys - {None}:

                def attributed(row):
                    return portal_for(row) == key

                card_scopes = [row for row in scopes if attributed(row)]
                changes = [row for row in run["changes"] if attributed(row)]
                baseline = "not_recorded"
                if card_scopes:
                    baseline = flow._catalog_baseline(
                        {
                            **run,
                            "status": (
                                "complete"
                                if all(row["status"] == "complete" for row in card_scopes)
                                else "pending"
                            ),
                            "scopes": card_scopes,
                            "changes": changes,
                        }
                    )
                originals = [row for row in events.values() if attributed(row)]
                pending_targets = flow._pending_catalog_targets(originals)
                unassigned = {
                    (row["url"], row["version_id"], target)
                    for target, rows in ledger["unassigned_intakes"].items()
                    for row in rows
                    if row["run_id"] == run_id
                    and attributed(originals_by_version.get((row["url"], row["version_id"]), row))
                }
                pending_assignments = {target for _, _, target in unassigned}
                targets = {
                    target: [
                        row
                        for row in rows
                        if row["intake_run_id"] == run_id
                        and attributed(
                            originals_by_version.get((row["url"], row.get("version_id")), row)
                        )
                    ]
                    for target, rows in ledger["intakes"].items()
                }
                scope_stops = {
                    stop["url"]: stop
                    for row in card_scopes
                    if row["status"] == "pending"
                    for stop in [public_scope_stop(row)]
                }
                collection_stops = {
                    row["url"]: public_collection_stop(row, budget_reached=budget_reached)
                    for row in stops
                    if attributed(row)
                }
                reason = None
                if scope_stops:
                    reasons = {stop["reason"] for stop in scope_stops.values()}
                    reason = next(
                        kind
                        for kind in ("check_failed", "placeholder", "budget", "pending")
                        if kind in reasons
                    )
                elif run.get("observation_only"):
                    reason = "observed"
                elif run.get("material_events_error"):
                    reason = "readback"
                elif "material_events" not in run:
                    reason = "unrecorded"
                elif any(stop["reason"] == "download_failed" for stop in collection_stops.values()):
                    reason = "download_failed"
                elif pending_targets or pending_assignments:
                    reason = "readback"
                elif not any(targets.values()):
                    reason = "budget" if collection_stops and budget_reached else "empty"
                history = run.get("history_cursor") or {}
                projection = {
                    "schema_version": 1,
                    "portal_key": key,
                    "run_id": run_id,
                    "site_id": site,
                    "date_local": day,
                    "observed_at": run["observed_at"],
                    "projected_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "baseline": baseline,
                    "reason": reason,
                    "request_count": run.get("request_count", 0),
                    "request_limit": run.get("request_limit", 0),
                    "history_remaining": run.get("history_remaining"),
                    "history_cursor": history.get("after"),
                    "progress": run.get("collection_progress"),
                    "target_intake_status": {
                        target: (
                            "pending"
                            if target in pending_targets
                            or target in pending_assignments
                            or run.get("material_events_error")
                            else "complete"
                            if "material_events" in run
                            else "not_recorded"
                        )
                        for target in targets
                    },
                    "stops": sorted(
                        (collection_stops | scope_stops).values(), key=lambda stop: stop["url"]
                    ),
                    "discoveries": [
                        {
                            field: row.get(field)
                            for field in ("url", "parent_url", "title", "change", "kind")
                        }
                        for row in (
                            *(
                                row
                                for row in run.get("baseline_discoveries", [])
                                if attributed(row)
                            ),
                            *changes,
                        )
                    ],
                    "originals": [
                        {
                            field: row.get(field)
                            for field in (
                                "url",
                                "version_id",
                                "material_id",
                                "event",
                                "lane",
                                "relation_role",
                                "file_type",
                            )
                        }
                        | (
                            {
                                "observed_on": row["origin"]["date_local"],
                                "observation_run_id": row["origin"]["run_id"],
                            }
                            if row.get("origin") and row["origin"]["run_id"] != run_id
                            else {}
                        )
                        | {
                            "targets": {
                                target: {
                                    field: ack.get(field)
                                    for field in (
                                        "status",
                                        "material_status",
                                        "first_seen_local_date",
                                        "first_seen",
                                        "version_first_seen",
                                        "ack_received_at",
                                        "confirmed_first_seen",
                                        "timing",
                                        "ready_pending",
                                    )
                                }
                                | (
                                    {"readback_status": "retry"}
                                    if ack.get("readback_status") == "retry"
                                    else {}
                                )
                                | (
                                    {"intake_run_pending": True}
                                    if (row["url"], row.get("version_id"), target) in unassigned
                                    else {}
                                )
                                | (
                                    {
                                        "backlog_write": {
                                            field: write[field]
                                            for field in ("execution_id", "phase")
                                        }
                                    }
                                    if (write := flow._catalog_backlog_write(row, ack))
                                    else {}
                                )
                                for target, ack in (row.get("targets") or {}).items()
                            }
                        }
                        for row in originals
                    ],
                    "targets": {
                        target: [
                            {
                                field: row[field]
                                for field in ("url", "material_id", "timing", "first_seen_utc")
                            }
                            for row in rows
                        ]
                        for target, rows in targets.items()
                    },
                }
                pending[f"{key}|{run_id}"] = projection


def _publish_catalog_receipt(
    receipts_dir, state, inventory, run, stages, evidence, reason, telemetry, *, quality=None
):
    outbox = inventory.setdefault("receipt_outbox", {})
    delivery = {
        "run": run,
        "stages": stages,
        "evidence": evidence,
        "reason": reason,
        "telemetry": telemetry,
        **({"quality": quality} if quality is not None else {}),
    }
    outbox[run["run_id"]] = delivery
    if _ACTIVE_STATE_PATH is not None:
        _atomic_json(_ACTIVE_STATE_PATH, state)
    return _flush_catalog_receipts(receipts_dir, state, inventory)[-1]


def _flush_catalog_receipts(receipts_dir, state, inventory):
    outbox = inventory.get("receipt_outbox", {})
    receipts = []
    for run_id, delivery in sorted(outbox.items(), key=lambda row: row[1]["run"]["observed_at"]):
        run = delivery["run"]
        resumed = "stages" not in delivery
        evidence = delivery.get("evidence") or [f"Recovered catalog observation {run_id}"]
        reason = delivery.get("reason") or (
            "catalog observation was interrupted before collection/reporting" if resumed else None
        )
        stages = delivery.get("stages") or {
            "catalog": _receipt_stage("partial", error=reason, evidence=evidence)
        }
        receipts.append(
            _write_receipt(
                receipts_dir,
                run["date_local"],
                run["site_id"],
                stages,
                evidence,
                reason,
                delivery.get("telemetry"),
                catalog_run=run,
                recovered_catalog=True,
                **({"quality": delivery["quality"]} if "quality" in delivery else {}),
            )
        )
        outbox.pop(run_id)
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_ACTIVE_STATE_PATH, state)
    return receipts


def _retain_legacy_catalog_work(
    site: Site, site_state: dict[str, Any], inventory: dict[str, Any]
) -> None:
    if inventory.get("legacy_frontier_retained"):
        return
    candidates = inventory.setdefault("candidates", {})
    for item in _pending_capture_frontier(site_state):
        kind = item.get("kind")
        if kind != "document" and not (kind == "page" and item.get("depth", 0) > 0):
            continue
        url = item.get("url")
        parent = item.get("referrer")
        title = item.get("title") or ""
        if not (
            url
            and parent
            and _allowed_host(url, site)
            and _site_candidate_allowed(site, url, title, item.get("discovery_metadata"))
        ):
            continue
        candidate = candidates.setdefault(
            url,
            {
                "lane": "history",
                "state": "queued",
                "generation": "legacy",
                "sources": [],
            },
        )
        origin = {
            "parent_url": parent,
            "source_site": site.site_id,
            "kind": "file" if kind == "document" else "page",
            "title": title,
            "source": "legacy_discovery_cursor",
        }
        if origin not in candidate["sources"]:
            candidate["sources"].append(origin)
        if item.get("attempts", 0) > candidate.get("attempts", 0):
            candidate.update(attempts=item["attempts"], last_error=item.get("last_error"))
    inventory["legacy_frontier_retained"] = True


def _retire_cas_grants_link(inventory, capture_state, current_sources):
    """Retain the failed legacy cursor as evidence once the grant catalog has entries."""
    old = "https://www.casact.org/news/research-grants"
    candidate = inventory.get("candidates", {}).get(old)
    if not candidate or candidate.get("generation") != "legacy" or candidate["state"] != "queued":
        return set()
    grant_scope = scope_key(CAS_GRANTS)
    grants = {
        url
        for url, origins in current_sources.items()
        if any(src.get("scope_id") == grant_scope for src in origins)
    }
    if not grants:
        return set()
    candidate.update(state="not_collectable", replaced_by=CAS_GRANTS.url)
    # The active cursor is rebuilt immediately afterwards. Keep its consumed prefix intact.
    cursor = capture_state.get("cursor", 0)
    queue = capture_state.get("queue", [])
    queue[cursor:] = [row for row in queue[cursor:] if row["url"] != old]
    if "retry_queue" in capture_state:
        capture_state["retry_queue"] = [
            row for row in capture_state["retry_queue"] if row["url"] != old
        ]
    return grants


def _retire_ifoa_legacy_links(inventory, capture_state) -> set[str]:
    """Keep the failed URLs in the inventory and move pending work to live locations."""
    candidates = inventory.get("candidates", {})
    obsolete = {_IFOA_RETIRED_DISCUSSION}
    replacements = set()
    for old_url, candidate in list(candidates.items()):
        new_url = _ifoa_replacement_url(old_url)
        if new_url == old_url:
            continue
        if candidate["state"] == "queued":
            candidate.update(state="not_collectable", replaced_by=new_url)
            candidates.setdefault(
                new_url,
                {
                    "lane": candidate["lane"],
                    "state": "queued",
                    "generation": "legacy",
                    "sources": candidate["sources"].copy(),
                },
            )
        if candidate["state"] == "not_collectable":
            obsolete.add(old_url)
            if candidates.get(new_url, {}).get("state") == "queued":
                replacements.add(new_url)
    if (retired := candidates.get(_IFOA_RETIRED_DISCUSSION)) and retired["state"] == "queued":
        retired.update(
            state="not_collectable",
            retirement_evidence=_IFOA_CLOSURE_NOTICE,
        )
    cursor = capture_state.get("cursor", 0)
    queue = capture_state.get("queue", [])
    queue[cursor:] = [row for row in queue[cursor:] if row["url"] not in obsolete]
    if "retry_queue" in capture_state:
        capture_state["retry_queue"] = [
            row for row in capture_state["retry_queue"] if row["url"] not in obsolete
        ]
    return replacements


def _save_catalog_progress(
    inventory: dict[str, Any],
    capture_state: dict[str, Any],
) -> None:
    candidates = inventory.get("candidates", {})
    for row in capture_state.get("queue", []):
        candidate = candidates.get(row["url"])
        metadata = row.get("discovery_metadata") or {}
        if candidate is None or candidate.get("generation") != metadata.get("catalog_generation"):
            continue
        for source in metadata.get("catalog_attachment_sources", []):
            if source not in candidate["sources"]:
                candidate["sources"].append(source)
        if metadata.get("catalog_primary_body"):
            candidate.update(lane="changed", primary_body=True)
        if date_local := metadata.get("catalog_revalidation_date"):
            if row.get("catalog_result"):
                candidate["article_key"] = row["catalog_result"]
            if (
                row.get("catalog_result")
                or row.get("catalog_checked")
                or row.get("last_error")
                or row.get("outcome") == "rejected_off_host"
            ):
                inventory.update(
                    catalog_revalidation_date=date_local, catalog_revalidation_after=row["url"]
                )
            if not _catalog_priority_body(row):
                continue
        if row.get("outcome") == "external_reference":
            candidate.update(state="not_collectable", external_host=row["external_host"])
            candidate.pop("last_error", None)
        elif row.get("catalog_result"):
            candidate.update(state="captured", article_key=row["catalog_result"])
            candidate.pop("last_error", None)
            candidate.pop("attempts", None)
        elif row.get("catalog_checked") or row.get("outcome") == "rejected_off_host":
            candidate["state"] = "not_collectable"
        elif row.get("last_error"):
            candidate["last_error"] = row["last_error"]
            candidate["attempts"] = row.get("attempts", 1)


def _catalog_frontier(inventory, capture_state, current_sources, date_text, *, replacement_urls=()):
    pending = {
        _queue_identity(row): row
        for row in _pending_capture_frontier(capture_state)
        if inventory.get("candidates", {}).get(row["url"], {}).get("state") != "shared_catalog"
    }
    pending_order = {key: index for index, key in enumerate(pending)}
    frontier = []
    day = dt.date.fromisoformat(date_text)
    for item in catalog_candidates(inventory, current_sources):
        metadata = item["discovery_metadata"]
        if cached := metadata.get("catalog_original"):
            try:
                raw = _verified_article_raw_bytes(
                    {
                        "artifact_path": cached["cached_original"],
                        "raw_sha256": cached["version_hint"],
                    }
                )
            except (OSError, RuntimeErrorSafe):
                pass  # The capture stage records the exact stop and retains this version's work.
            else:
                priority = _collection_priority(item, raw, item["url"], item["title"], day)
                metadata["catalog_lane"] = priority["lane"]
        saved = pending.pop(_queue_identity(item), None)
        if saved:
            previous = saved.get("discovery_metadata") or {}
            if previous.get("catalog_attachment_sources"):
                metadata["catalog_attachment_sources"] = previous["catalog_attachment_sources"]
                if saved.get("kind") == "document" or saved.get("expected_pdf"):
                    item.update(kind="document", title=saved["title"])
                if saved.get("expected_pdf"):
                    item["expected_pdf"] = True
            if saved.get("report_pdf_hints"):
                item["report_pdf_hints"] = saved["report_pdf_hints"]
            if previous.get("catalog_page_download"):
                item.update(kind="document", title=saved["title"])
                metadata.update(catalog_lane="changed", catalog_page_download=True)
            if previous.get("catalog_primary_body"):
                item.update(kind="document", title=saved["title"], expected_pdf=True)
                metadata.update(catalog_lane="changed", catalog_primary_body=True)
            if previous.get("catalog_version_check"):
                metadata["catalog_version_check"] = True
            item["attempts"] = max(item.get("attempts", 0), saved.get("attempts", 0))
            if saved.get("budget_request_floor"):
                item["budget_request_floor"] = saved["budget_request_floor"]
            if saved.get("budget_history_yielded"):
                item["budget_history_yielded"] = True
            if saved.get("last_error"):
                item["last_error"] = saved["last_error"]
            if saved.get("rights_issue"):
                item.update(kind=saved["kind"], rights_issue=saved["rights_issue"])
        frontier.append(item)
    frontier.extend(
        row
        for row in pending.values()
        if row.get("rights_issue")
        or _catalog_priority_body(row)
        or (row.get("discovery_metadata") or {}).get("catalog_page_download")
        or not (row.get("discovery_metadata") or {}).get("catalog_revalidation_date")
    )
    # Process replacement entries once near the front of their original lane.
    # Preserve the reserved retry, publication date rules and the history budget.
    frontier.sort(
        key=lambda item: (
            item["url"] not in replacement_urls,
            pending_order.get(_queue_identity(item), len(pending_order)),
        )
    )
    if revalidation := catalog_revalidation(inventory, current_sources, date_text):
        if all(row["url"] != revalidation["url"] for row in frontier):
            frontier.append(revalidation)
    # Rotate an existing retry into each lane without letting a failing head stop forward work.
    for lane in ("changed", "history"):
        first = next((i for i, row in enumerate(frontier) if _catalog_work_lane(row) == lane), None)
        retry = next(
            (
                i
                for i, row in enumerate(frontier)
                if _catalog_work_lane(row) == lane and row.get("attempts")
            ),
            None,
        )
        if retry is not None and first != retry:
            frontier.insert(first, frontier.pop(retry))
    return frontier


def _catalog_source_portal_captures(site_id, state, observation, inventory):
    captures = []
    for row in observation["scopes"]:
        if row["status"] != "complete":
            continue
        snapshot = inventory["scopes"][row["scope_id"]]["snapshots"][row["snapshot_id"]]
        for page in snapshot["pages"]:
            portal = SOURCE_PORTALS_BY_URL.get(page["url"])
            if (
                not portal
                or site_id != portal.extraction_source_id
                or "html" not in page["content_type"]
            ):
                continue
            raw = _verified_article_raw_bytes(
                {"artifact_path": page["artifact_path"], "raw_sha256": page["sha256"]}
            )
            checked = _source_portal_observation(
                portal, page["url"], raw, dt.datetime.fromisoformat(page["observed_at"])
            )
            checked["artifact_path"] = page["artifact_path"]
            captures.append(checked)
    state.setdefault("pending_source_portal_captures", []).extend(captures)


def _reuse_catalog_history(
    site_id: str,
    state: dict[str, Any],
    inventory: dict[str, Any],
    *,
    current_sources=None,
) -> list[dict[str, Any]]:
    if current_sources is None and "scopes" in inventory:
        current_sources = catalog_current_sources(inventory)
    reused = []
    for url, candidate in inventory.get("candidates", {}).items():
        if candidate["state"] != "queued" or candidate["lane"] != "history":
            continue
        sources = candidate["sources"] if current_sources is None else current_sources.get(url, [])
        original = catalog_cached_original(sources)
        if original is None:
            continue
        digest = original["version_hint"]
        key = _file_key(url, digest)
        article = state["articles"].get(key)
        if not (
            article
            and article["stage"] in {"hub_verified", "complete"}
            and article["url"] == url
            and article["raw_sha256"] == digest
        ):
            continue
        try:
            _verified_article_raw_bytes(article)
        except (OSError, KeyError, RuntimeErrorSafe):
            continue
        sites = article.setdefault("discovery_sites", [])
        if site_id not in sites:
            sites.append(site_id)
        candidate.update(state="captured", article_key=key)
        reused.append(article)
        if len(reused) == MAX_CHEAP_ARTICLES_PER_SITE_RUN:
            break
    return reused


def _remember_catalog_version_source(article, origin, site_id):
    source = {
        field: origin[field]
        for field in (
            "parent_url",
            "parent_sha256",
            "attribution_url",
            "scope_id",
            "run_id",
            "version_hint",
            "title",
            "kind",
        )
        if field in origin
    }
    source.update(url=article["url"], source_site=origin.get("source_site") or site_id)
    evidence = article.setdefault("catalog_version_sources", [])
    identity = ("source_site", "scope_id", "parent_url", "parent_sha256")
    if not any(all(row.get(field) == source.get(field) for field in identity) for row in evidence):
        evidence.append(source)


def _write_catalog_source_sightings(
    site_id, inventory, state, config, hub, *, current_sources=None
):
    if current_sources is None:
        current_sources = catalog_current_sources(inventory)
    saved = inventory.setdefault("confirmed_source_sightings", {})
    errors = []
    count = 0
    for candidate in inventory.get("candidates", {}).values():
        if candidate["state"] != "captured":
            continue
        article = state["articles"].get(candidate.get("article_key"))
        if not article or not article.get("hub_version"):
            continue
        exact_originals = (
            catalog_observed_source(
                row,
                inventory.get("scopes", {})
                .get(row.get("scope_id"), {})
                .get("snapshots", {})
                .get(row.get("run_id"), {})
                .get("pages", []),
            )
            for row in candidate["sources"]
            if catalog_source_digest(row) == article["raw_sha256"]
        )
        current = (
            row
            for row in current_sources.get(article["url"], [])
            if catalog_source_digest(row) == article["raw_sha256"]
            or (not row.get("cached_original") and not catalog_source_digest(row))
        )
        for origin in [*current, *exact_originals]:
            source_page = origin["parent_url"]
            key = hashlib.sha256(
                f"{site_id}|{source_page}|{article['url']}|{article['raw_sha256']}".encode()
            ).hexdigest()
            version = str(article["hub_version"]["content_version_id"])
            if key not in saved:
                try:
                    # Attach the current source to the exact version already held in the Hub.
                    existing = _ingest_live_capture(
                        {
                            **article,
                            "site_id": site_id,
                            "source_page_url": source_page,
                            "discovery_metadata": {
                                field: value
                                for field, value in (
                                    article.get("discovery_metadata") or {}
                                ).items()
                                if field != "catalog_prior_discovery"
                            },
                        },
                        config,
                        hub,
                        _verified_article_raw_bytes(article),
                        None,
                    )
                    if str(existing.get("content_version_id")) != version:
                        raise RuntimeErrorSafe(
                            "catalog source attachment changed the verified Hub version"
                        )
                    saved[key] = {
                        "version_id": existing["content_version_id"],
                        "parent_url": source_page,
                    }
                except Exception as exc:
                    errors.append(
                        f"{source_page}: catalog source evidence: {type(exc).__name__}: {exc}"
                    )
                count += 1
            if str(saved.get(key, {}).get("version_id")) == version:
                _remember_catalog_version_source(article, origin, site_id)
            if count >= MAX_CHEAP_ARTICLES_PER_SITE_RUN:
                return errors
    return errors


def _catalog_readback_request(event):
    return {
        field: event.get(field)
        for field in (
            "version_id",
            "material_id",
            "raw_sha256",
            "markdown_sha256",
            "url",
            "members",
            "standalone",
        )
    } | {
        "members": sorted(event.get("members") or []),
        "standalone": event.get("standalone", False),
    }


def _catalog_target_evidence(events, state, config):
    from ai_actuarial.api.services.weekly_updates import (
        _verified_publication_timing,
        eastern_intake_day,
    )

    projection_fields = (
        "material_status",
        "date_status",
        "first_seen",
        "version_first_seen",
        "first_seen_local_date",
        "verified_publication_date",
        "publication_evidence",
        "timing",
    )
    for target in ("china", "overseas"):
        configured = config.get("targets", {}).get(target)
        requests = {}
        for event in events:
            ack_id = _target_ack_key(target, {**event, "content_version_id": event["version_id"]})
            saved = state["target_acks"].get(ack_id) or {}
            ack = saved.get("ack") or {}
            event["targets"][target] = {
                "status": saved.get("status") or ("not_sent" if configured else "unconfigured"),
                "receipt_id": ack_id if ack else None,
                "original_first_seen": ack.get("first_seen"),
                "material_status": "pending",
                "date_status": "pending",
                "ready_pending": saved.get("ready_pending"),
                **(
                    {"ack_received_at": saved["ack_received_at"]}
                    if saved.get("ack_received_at")
                    else {}
                ),
            }
            if (
                event["material_id"]
                and configured
                and saved.get("status") == "acknowledged"
                and event.get("relationship_status") != "pending"
            ):
                key = event["version_id"], event["material_id"], event["raw_sha256"]
                requests[key] = _catalog_readback_request(event)
        if not isinstance(configured, dict) or not configured.get("host"):
            continue
        confirmed = {}
        failures = {}
        keys = list(requests)
        for start in range(0, len(keys), 32):
            batch = keys[start : start + 32]
            try:
                reply = _invoke_target_worker(
                    config,
                    target,
                    {
                        "schema_version": 1,
                        "operation": "read_catalog_material_receipts",
                        "target": target,
                        "versions": [requests[key] for key in batch],
                    },
                )
                if (
                    not isinstance(reply, dict)
                    or reply.get("schema_version") != 1
                    or reply.get("target") != target
                    or not isinstance(reply.get("confirmed"), list)
                ):
                    raise ValueError("invalid target receipt response")
                observed = {}
                for row in reply["confirmed"]:
                    key = row["version_id"], row["material_id"], row["raw_sha256"]
                    if key not in batch or key in observed:
                        raise ValueError("unexpected target receipt identity")
                    intake_day = eastern_intake_day(row["first_seen"])
                    if intake_day is None:
                        raise ValueError("target receipt is missing first seen")
                    publication = (
                        row["published_time"] if row["date_status"] == "verified" else None
                    )
                    timing = (
                        _verified_publication_timing(
                            {"first_seen": row["first_seen"], "url": requests[key]["url"]},
                            publication,
                        )[0]
                        if publication
                        else "other"
                    )
                    observed[key] = {
                        "material_status": "confirmed",
                        "date_status": row["date_status"],
                        "first_seen": row["first_seen"],
                        "first_seen_local_date": intake_day.isoformat(),
                        **(
                            {"version_first_seen": row["version_first_seen"]}
                            if "version_first_seen" in row
                            else {}
                        ),
                        "verified_publication_date": publication,
                        "publication_evidence": row.get("publication_evidence", []),
                        "timing": timing,
                    }
                confirmed.update(observed)
            except (
                RuntimeErrorSafe,
                OSError,
                subprocess.TimeoutExpired,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                failures.update({key: type(exc.__cause__ or exc).__name__ for key in batch})
        saved_readbacks = state.setdefault("catalog_target_confirmations", {}).setdefault(
            target, {}
        )
        for event in events:
            ack = event["targets"][target]
            key = event["version_id"], event["material_id"], event["raw_sha256"]
            ack_id = _target_ack_key(target, {**event, "content_version_id": event["version_id"]})
            identity = {"request": requests.get(key), "role": event.get("relation_role")}
            prior = saved_readbacks.get(ack_id)
            if key in failures:
                ack.update(
                    readback_status="retry",
                    readback_error=f"target readback failed ({failures[key]})",
                )
                if prior and prior["identity"] == identity:
                    ack.update(prior["projection"])
                elif prior is None:
                    previous = (state.get("catalog_material_pending") or {}).get(
                        _file_key(event["url"], event["raw_sha256"])
                    ) or {}
                    old_ack = (previous.get("targets") or {}).get(target) or {}
                    if (
                        _catalog_readback_request(previous) == identity["request"]
                        and previous.get("relation_role") == identity["role"]
                        and old_ack.get("receipt_id") == ack_id
                        and old_ack.get("status") == "acknowledged"
                        and old_ack.get("material_status") == "confirmed"
                    ):
                        projection = {
                            field: old_ack[field] for field in projection_fields if field in old_ack
                        }
                        ack.update(projection)
                        saved_readbacks[ack_id] = {"identity": identity, "projection": projection}
            elif key in requests or prior is not None:
                projection = confirmed.get(key, {})
                ack.update(projection)
                saved_readbacks[ack_id] = {"identity": identity, "projection": projection}


def _catalog_material_events(
    state: dict[str, Any],
    inventory: dict[str, Any],
    captured: dict[str, Any],
    processed: dict[str, Any],
    config: dict[str, Any],
    hub: DatabaseConfig,
    *,
    preview: bool,
    current_run_id: str | None = None,
) -> list[dict[str, Any]]:
    from ai_actuarial.publication_date_hub import catalog_original_publications

    if preview:
        return []
    database = processed.get("database") or {}
    new_versions = {str(version) for version in database.get("new_version_ids", [])}
    touched_versions = new_versions | {
        str(version) for version in database.get("duplicate_version_ids", [])
    }
    results = {_file_key(row["url"], row["raw_sha256"]): row for row in captured["downloads"]}
    for key, row in state["articles"].items():
        if str((row.get("hub_version") or {}).get("content_version_id")) in touched_versions:
            results[key] = row
    versions = {
        str(row["hub_version"]["content_version_id"])
        for row in results.values()
        if (row.get("hub_version") or {}).get("content_version_id")
    }
    links = catalog_material_members({int(version) for version in versions}, hub)
    all_versions = versions | {
        version for item in links.values() for version in item.get("body_versions", [])
    }
    verified_dates = catalog_original_publications({int(version) for version in all_versions}, hub)
    evidence_by_key = {
        row["article_key"]: row
        for row in inventory.get("candidates", {}).values()
        if row.get("article_key")
    }
    cohort = {}
    unconfirmed_versions = set()
    pending_events = state.get("catalog_material_pending") or {}
    for key, row in state["articles"].items():
        origin = row.get("catalog_material_origin") or {}
        if origin.get("new_version"):
            cohort.setdefault(origin["run_id"], set()).add(origin["new_version"])
        proven = row.get("catalog_material_confirmed")
        pending = pending_events.get(key)
        if proven is False or (
            proven is None
            and pending is not None
            and (not pending.get("material_id") or pending.get("relationship_status") == "pending")
        ):
            version_id = (row.get("hub_version") or {}).get("content_version_id")
            if version_id:
                unconfirmed_versions.add(str(version_id))
    events = []
    for key, row in results.items():
        hub_version = row.get("hub_version") or {}
        version = (
            str(hub_version["content_version_id"])
            if hub_version.get("content_version_id")
            else None
        )
        markdown_sha = row.get("markdown_sha256") or hub_version.get("markdown_sha256")
        if version and not markdown_sha and hub:
            exact = content_hub_read_version(row["url"], row["raw_sha256"], hub) or {}
            if str(exact.get("content_version_id")) == version and exact.get(
                "markdown_text_variant_id"
            ):
                markdown_sha = exact.get("markdown_sha256")
        relation = (links.get(version) or {}) if markdown_sha else {}
        awaiting_body = relation.get("role") == "introduction" and not relation.get("body_versions")
        member = relation if relation.get("material_id") and not awaiting_body else {}
        file_type = row.get("detected_kind")
        standalone = False
        if (
            relation
            and not member
            and relation.get("relationship_pending") is False
            and not awaiting_body
            and (
                file_type == "pdf"
                or (file_type == "html" and relation.get("has_attachment_evidence") is False)
            )
        ):
            exact = (
                hub_version
                if hub_version.get("blob_available")
                else (content_hub_read_version(row["url"], row["raw_sha256"], hub) or {})
            )
            if (
                exact.get("blob_available")
                and str(exact.get("content_version_id")) == version
                and exact.get("raw_sha256") == row["raw_sha256"]
                and exact.get("markdown_sha256") == markdown_sha
            ):
                digest = row["raw_sha256"]
                artifact = row.get("artifact_path")
                if not artifact and config.get("data_root"):
                    artifact = Path(config["data_root"]) / "cas" / "sha256" / digest[:2] / digest
                try:
                    raw = (
                        _verified_article_raw_bytes({**row, "artifact_path": artifact})
                        if artifact
                        else b""
                    )
                except (OSError, RuntimeErrorSafe):
                    raw = b""
                if raw and (
                    (file_type == "pdf" and raw.startswith(b"%PDF-"))
                    or (
                        file_type == "html"
                        and isinstance(exact.get("markdown"), str)
                        and catalog_standalone_html_body(
                            raw, row["url"], exact["markdown"], normalize_url=_canonical_url
                        )
                    )
                ):
                    standalone = True
                    member = {
                        **relation,
                        "material_id": version,
                        "members": [version],
                        "body_versions": [version],
                        "role": "body",
                    }
        origin = row.get("catalog_material_origin")
        new = version in new_versions or (origin and origin.get("new_version") == version)
        body_versions = member.get("body_versions") or []
        if version:
            if member and not relation.get("relationship_pending"):
                row["catalog_material_confirmed"] = True
            else:
                row.setdefault("catalog_material_confirmed", False)
        if not version:
            kind = "download_only"
        elif not markdown_sha:
            kind = "original_only"
        elif not member:
            kind = "identity_pending"
        elif not new:
            kind = "reused"
        elif member.get("same_url_revision"):
            kind = "revision"
        elif any(
            int(body) < int(version)
            for body in (
                set(body_versions)
                - new_versions
                - cohort.get((origin or {}).get("run_id"), set())
                - unconfirmed_versions
            )
        ):
            kind = "supplement"
        elif member.get("role") == "introduction":
            kind = "reused"
        else:
            kind = "intake"
        evidence_version = body_versions[0] if len(body_versions) == 1 else version
        publication = verified_dates.get(evidence_version) or {}
        metadata = row.get("discovery_metadata") or {}
        catalog_row = evidence_by_key.get(key, {})
        priority = (row.get("collection_priority") or {}).get((origin or {}).get("site_id")) or {}
        lane = priority.get("lane") or catalog_row.get("lane") or metadata.get("catalog_lane")
        if lane and origin and current_run_id == origin["run_id"]:
            origin.setdefault("lane", lane)
        sources = list(row.get("catalog_version_sources", []))
        if prior_discovery := metadata.get("catalog_prior_discovery"):
            sources.insert(
                0,
                {
                    **prior_discovery,
                    "url": row["url"],
                    "source_site": prior_discovery.get("source_site") or row.get("site_id"),
                    "evidence_kind": "prior_discovery",
                },
            )
        elif not sources:
            sources = [
                {**source, "url": row["url"], "evidence_kind": "prior_discovery"}
                for source in _catalog_legacy_sources(catalog_row)
            ]
        reused_in_round = (
            kind in {"intake", "revision", "supplement"}
            and current_run_id
            and origin
            and current_run_id != origin["run_id"]
        )
        events.append(
            {
                "event": "reused" if reused_in_round else kind,
                "origin_event": kind,
                "material_id": member.get("material_id"),
                "members": member.get("members", []),
                "standalone": standalone,
                "relationship_status": (
                    "pending"
                    if relation.get("relationship_pending") or awaiting_body
                    else ("standalone" if standalone else "related" if member else "unconfirmed")
                ),
                "relation_role": member.get("role"),
                "origin": origin,
                "original_publication": {
                    "evidence_version_id": evidence_version,
                    "status": publication.get("status", "pending"),
                    "value": publication.get("value"),
                    "precision": publication.get("precision"),
                },
                "version_id": version,
                "url": row["url"],
                "raw_sha256": row["raw_sha256"],
                "markdown_sha256": markdown_sha,
                "file_type": row.get("detected_kind"),
                "lane": (origin or {}).get("lane") or lane,
                "sources": sources,
                "targets": {},
            }
        )
    _catalog_target_evidence(events, state, config)
    return events


def _publish_catalog_followups(state, config, hub):
    pending = state.get("catalog_material_pending") or {}
    if not pending:
        return
    keys = sorted(pending)
    start = bisect_right(keys, state.get("catalog_material_pending_after", ""))
    selected = (keys[start:] + keys[:start])[:16]
    articles = {key: state["articles"][key] for key in selected if key in state["articles"]}
    events = _catalog_material_events(
        state, {}, {"downloads": list(articles.values())}, {}, config, hub, preview=False
    )
    directory = Path(config.get("receipts_root") or (Path(config["state_root"]) / "receipts"))
    flow = _load_flow_module()
    path = directory / flow.CATALOG_FOLLOWUPS_FILE
    latest = flow.read_catalog_followups(directory)
    target_acks = state.get("target_acks") or {}
    changed = False
    changed_origins = set()
    changed_readbacks = set()
    changed_backlog_runs = set()
    for key, event in zip(articles, events, strict=True):
        previous = pending.pop(key)
        prior = latest.get(key, previous)
        for target, ack in event["targets"].items():
            saved = target_acks.get(
                _target_ack_key(target, {**event, "content_version_id": event["version_id"]}), {}
            )
            write = saved.get("backlog_write") or prior.get("targets", {}).get(target, {}).get(
                "backlog_write"
            )
            if write and (write["url"], write["receipt_id"], write["first_seen"]) == (
                event["url"],
                ack.get("receipt_id"),
                ack.get("original_first_seen"),
            ):
                ack["backlog_write"] = write
        if event["material_id"] and event["material_id"] == previous.get("material_id"):
            event["event"] = previous["event"]
            event["origin_event"] = previous["event"]
        if any(
            event[field] != previous.get(field)
            for field in ("event", "material_id", "original_publication", "targets")
        ) or (event.get("sources") or []) != (previous.get("sources") or []):
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            prior_facts = flow._catalog_confirmation_facts(prior)
            prior_times = prior.get("confirmation_times", {})
            event["confirmation_times"] = {
                name: now if prior_facts.get(name) != fact else prior_times[name]
                for name, fact in flow._catalog_confirmation_facts(event).items()
                if prior_facts.get(name) != fact or name in prior_times
            }
            event["followup_at"] = now
            latest[key] = event
            changed = True
            changed_readbacks.update(flow._catalog_confirmed_readbacks([event]))
            changed_backlog_runs.update(
                write["catalog_run_id"]
                for ack in event["targets"].values()
                if (write := flow._catalog_backlog_write(event, ack))
                and write.get("catalog_run_id")
            )
            origin = event.get("origin")
            if origin:
                changed_origins.add((origin["date_local"], origin["site_id"], origin["run_id"]))
        if not event["material_id"] or any(
            ack["status"] != "unconfigured"
            and (
                ack["material_status"] != "confirmed"
                or ack["date_status"] != "verified"
                or ack.get("ready_pending") is True
                or ack.get("readback_status") == "retry"
            )
            for ack in event["targets"].values()
        ):
            pending[key] = event
    if changed:
        _atomic_json(path, {"schema_version": 1, "events": latest})
    if changed_origins or changed_readbacks or changed_backlog_runs:
        receipts = _load_receipts(directory)
        updated_runs = [
            run
            for (day, site), receipt in sorted(receipts.items())
            for run in receipt.get("catalog_runs", [])
            if (day, site, run["run_id"]) in changed_origins
            or run["run_id"] in changed_backlog_runs
            or any(
                ack.get("material_status") != "confirmed"
                and flow._catalog_file_ack_key(event, target, ack) in changed_readbacks
                for event in run.get("material_events", [])
                for target, ack in event.get("targets", {}).items()
            )
        ]
        if updated_runs:
            _queue_source_catalog_runs(state, directory, updated_runs)
    state["catalog_material_pending_after"] = selected[-1]
    _atomic_json(_state_path_for_data(state), state)


def _migrate_pending_cia_news_exact_replay(selected_url: str, replay_state: dict[str, Any]) -> None:
    """Switch only pending saved CIA news exact-replay rows to HTML capture."""
    queue = replay_state.get("queue")
    if not isinstance(queue, list):
        return
    cursor = min(max(0, int(replay_state.get("cursor") or 0)), len(queue))
    retry_queue = replay_state.get("retry_queue")

    def migrate(row: Any) -> None:
        if not isinstance(row, dict):
            return
        try:
            matches = _canonical_url(str(row.get("url") or "")) == selected_url
        except RuntimeErrorSafe:
            return
        if matches:
            row["kind"] = "page"
            row["depth"] = 1
            row["title"] = ""

    for row in queue[cursor:]:
        migrate(row)
    if isinstance(retry_queue, list):
        for row in retry_queue:
            migrate(row)


def _run_site(
    site_id: str,
    date_text: str,
    config: dict[str, Any],
    state: dict[str, Any],
    hub: DatabaseConfig | None,
    *,
    preview: bool = False,
    exact_url: str | None = None,
    article_limit: int = MAX_ENRICHMENTS_PER_SITE_RUN,
    request_limit: int = MAX_SITE_REQUESTS,
    source_page_url: str | None = None,
    observe_only: bool = False,
    shared_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if site_id not in SITES:
        raise RuntimeErrorSafe(f"unknown monitored site: {site_id}")
    site = SITES[site_id]
    site_started = time.perf_counter()
    flow = _load_flow_module()
    day = dt.date.fromisoformat(date_text)
    action = flow._action(site_id, day)
    if action == "hold":
        raise RuntimeErrorSafe("held source cannot be executed")
    request_maximum = (
        MAX_SWISS_SITE_REQUESTS
        if site_id == "swiss-association-of-actuaries"
        else MAX_SITE_REQUESTS
    )
    if not 1 <= int(request_limit) <= request_maximum:
        raise RuntimeErrorSafe(
            f"--request-limit for {site_id} must be between 1 and {request_maximum}"
        )
    receipts_dir = Path(
        config.get("receipts_root") or (Path(config["state_root"]) / "receipts")
    ).resolve()
    evidence: list[str] = []
    if action == "monitor_only":
        monitor = run_monitor(
            site_id, config, state, _new_crawler(Path(config["data_root"]).resolve())
        )
        stage = {
            "monitor": _receipt_stage(
                monitor["status"], error=monitor.get("error"), evidence=monitor.get("evidence")
            )
        }
        telemetry = {
            "elapsed_seconds": time.perf_counter() - site_started,
            "source": {
                "request_count": monitor.get("request_count", 0),
                "pages_visited": int(monitor.get("page_id") is not None),
                "links_discovered": 0,
                "files_by_type": {"html": 0, "pdf": 0, "other": 0},
                "file_ids": [],
                "page_ids": [monitor["page_id"]] if monitor.get("page_id") else [],
                "link_ids": [],
            },
        }
        if preview:
            return {
                "site_id": site_id,
                "date_local": date_text,
                "preview": True,
                "stages": stage,
                "telemetry": telemetry,
            }
        return _write_receipt(
            receipts_dir,
            date_text,
            site_id,
            stage,
            monitor.get("evidence") or [],
            monitor.get("error"),
            telemetry,
        )
    site_state = state["sites"].setdefault(site_id, {})
    capture_state = site_state
    selected_url = None
    process_url = None
    process_identity = None
    resuming_exact_capture = False
    initial_frontier = None
    catalog_observation = None
    inventory: dict[str, Any] = {}
    reused_history: list[dict[str, Any]] = []
    data_root = Path(config["data_root"]).resolve()
    if observe_only and (day < flow.CATALOG_START or exact_url or preview):
        raise RuntimeErrorSafe(
            "catalog-only observation requires a current date and normal site scope"
        )
    if exact_url:
        selected_url = _canonical_url(exact_url)
        if not _allowed_host(selected_url, site) or not _site_candidate_allowed(
            site, selected_url, Path(urlsplit(selected_url).path).name, {"operator_exact_url": True}
        ):
            raise RuntimeErrorSafe(
                "exact URL is outside this site's approved source and include/exclude rules"
            )
        replay_key = hashlib.sha256(selected_url.encode("utf-8")).hexdigest()
        replay_states = site_state.setdefault("exact_replays", {})
        capture_state = replay_states.setdefault(replay_key, {"url": selected_url})
        process_url = selected_url
        saved_key = next(
            (
                item["catalog_result"]
                for item in reversed(capture_state.get("queue") or [])
                if item.get("url") == selected_url and item.get("catalog_result")
            ),
            None,
        )
        saved_article = state["articles"].get(saved_key)
        if saved_article and saved_article.get("stage") != "complete":
            process_url = saved_article["url"]
            process_identity = saved_key
            if saved_article.get("processing_due"):
                # Resume the verified original before reopening its exact URL frontier.
                capture_state["completed_frontier"] = False
                resuming_exact_capture = True
        exact_site = Site(
            site.site_id, site.action, (selected_url,), site.hosts, site.delay, 0, site.page_hints
        )
        cia_exact_news = site_id == "cia-ica" and urlsplit(selected_url).path.lower().startswith(
            "/news/"
        )
        exact_html_article = cia_exact_news or (
            site_id == "ifoa-uk" and selected_url == IFOA_INTERNSHIP
        )
        initial_frontier = [
            {
                "url": selected_url,
                "kind": "page" if exact_html_article else "document",
                "depth": 1 if exact_html_article else 0,
                "referrer": _canonical_url(source_page_url) if source_page_url else selected_url,
                "title": "" if exact_html_article else Path(urlsplit(selected_url).path).name,
                "discovery_metadata": {"operator_exact_url": True},
            }
        ]
        if cia_exact_news:
            _migrate_pending_cia_news_exact_replay(selected_url, capture_state)
    else:
        exact_site = site
    crawler = _new_crawler(data_root)
    ledger = config.get("_rights_hub") if observe_only else _runtime_rights(config, hub)
    if ledger:
        crawler.rights_hub = ledger
        crawler.rights_site = site
    if not exact_url and day >= flow.CATALOG_START:
        capture_state = site_state.setdefault("catalog_frontier", {})
        existing_inventory = site_state.setdefault("catalog", {})
        if not preview:
            _flush_catalog_receipts(receipts_dir, state, existing_inventory)
        _save_catalog_progress(existing_inventory, capture_state)
        has_bulletin = SOA_BULLETIN in SITE_SKILLS[site_id][1]
        carried_work = _pending_capture_frontier(capture_state)
        if has_bulletin and not observe_only:
            legacy_work = (
                []
                if existing_inventory.get("legacy_frontier_retained")
                else _pending_capture_frontier(site_state)
            )
            _retain_legacy_catalog_work(site, site_state, existing_inventory)
            for row in [*legacy_work, *carried_work]:
                if _is_soa_bulletin_directory(row["url"]):
                    _retain_soa_bulletin_cursor(existing_inventory, site_id, row)
            carried_work = [
                row for row in carried_work if not _is_soa_bulletin_directory(row["url"])
            ]
            for url, candidate in existing_inventory.get("candidates", {}).items():
                if _is_soa_bulletin_directory(url):
                    candidate["state"] = "shared_catalog"
        history_position = capture_state.setdefault(
            "history_progress", {"finished": 0, "after": None}
        )
        if "legacy_cursor" not in history_position:
            legacy_queue, legacy_cursor = site_state.get("queue") or [], site_state.get("cursor", 0)
            history_position.update(legacy_cursor=legacy_cursor)
            if 0 < legacy_cursor <= len(legacy_queue):
                history_position["after"] = _queue_identity(legacy_queue[legacy_cursor - 1])
        crawler.begin_site(request_limit)
        crawler.catalog_site = site
        has_history = (
            any(
                candidate["state"] == "queued" and candidate["lane"] == "history"
                for candidate in existing_inventory.get("candidates", {}).values()
            )
            or any(_catalog_work_lane(row) == "history" for row in carried_work)
            or bool(
                _pending_capture_frontier(site_state)
                and not existing_inventory.get("legacy_frontier_retained")
            )
        )
        history_reserve = (
            0 if observe_only else min(HISTORY_REQUEST_RESERVE, (request_limit - 1) // 2)
        )
        if has_history and not observe_only and request_limit >= 3:
            # Leave source requests for both a newly discovered original and the carried inventory.
            priority_requests = max(
                (
                    row.get("budget_request_floor", 0)
                    for row in carried_work
                    if _catalog_work_lane(row) == "changed"
                ),
                default=0,
            )
            history_requests = max(
                (
                    floor
                    for row in carried_work
                    if _catalog_work_lane(row) == "history"
                    and (floor := _catalog_request_floor(row)) <= request_limit - 2
                ),
                default=0,
            )
            crawler.request_ceiling = max(
                2,
                request_limit - max(history_reserve, history_requests) - max(2, priority_requests),
            )
        inventory, catalog_observation = _observe_catalog_scopes(
            site,
            date_text,
            state,
            crawler,
            data_root,
            shared=shared_catalog,
            stage_partial=not observe_only,
        )
        crawler.request_ceiling = None
        pending_scopes = [
            row for row in catalog_observation["scopes"] if row["status"] == "pending"
        ]
        catalog_error = "; ".join(row["error"] for row in pending_scopes) or None
        catalog_stage = _receipt_stage(
            "partial" if pending_scopes else "succeeded",
            error=catalog_error,
            evidence=[f"Catalog round {catalog_observation['run_id']}"],
        )
        if observe_only:
            summary = _catalog_run_summary(
                inventory, catalog_observation, crawler, capture_state=capture_state
            )
            return _publish_catalog_receipt(
                receipts_dir,
                state,
                inventory,
                {**summary, "observation_only": True},
                {"catalog": catalog_stage},
                catalog_stage["evidence"],
                catalog_error,
                {
                    "elapsed_seconds": time.perf_counter() - site_started,
                    "source": {"request_count": crawler.site_attempts},
                },
            )
        if not preview:
            _catalog_source_portal_captures(site_id, state, catalog_observation, inventory)
        _retain_legacy_catalog_work(site, site_state, inventory)
        if has_bulletin:
            for url, candidate in inventory.get("candidates", {}).items():
                if _is_soa_bulletin_directory(url):
                    candidate["state"] = "shared_catalog"
        current_sources = catalog_current_sources(inventory, catalog_observation["scopes"])
        replacement_urls = ()
        if site_id == "cas":
            replacement_urls = _retire_cas_grants_link(inventory, capture_state, current_sources)
        elif site_id == "ifoa-uk":
            replacement_urls = _retire_ifoa_legacy_links(inventory, capture_state)
        reused_history = _reuse_catalog_history(
            site_id, state, inventory, current_sources=current_sources
        )
        if reused_history:
            history_position.update(
                finished=history_position["finished"] + len(reused_history),
                after=reused_history[-1]["url"],
            )
        initial_frontier = _catalog_frontier(
            inventory, capture_state, current_sources, date_text, replacement_urls=replacement_urls
        )
        remaining = request_limit - crawler.site_attempts
        history_floors = [
            row["budget_request_floor"]
            for row in initial_frontier
            if _catalog_work_lane(row) == "history" and row.get("budget_request_floor")
        ]
        if (request_limit <= 4 or remaining in history_floors) and any(
            _catalog_work_lane(row) == "changed" for row in initial_frontier
        ):
            if capture_state.get("short_budget_history_turn", bool(history_floors)):
                capture_state["short_budget_history_turn"] = False
            else:
                history_reserve = 0
                capture_state["short_budget_history_turn"] = True
        capture_state.update(
            queue=initial_frontier, visited=[], cursor=0, retry_queue=[], completed_frontier=False
        )
    captured = _capture(
        exact_site,
        state,
        crawler,
        data_root,
        capture_state,
        initial_frontier=initial_frontier,
        request_limit=request_limit,
        record_portals=not preview,
        refresh_portal_roots=not selected_url
        and catalog_observation is None
        and site_id != "soa-ai-bulletin-focused"
        and bool(config.get("targets"))
        and any(site.site_id in portal.site_ids for portal in SOURCE_PORTALS),
        preserve_budget=catalog_observation is not None,
        **(
            {
                "intake_day": day,
                "history_reserve": history_reserve,
                "current_sources": current_sources,
            }
            if catalog_observation
            else {}
        ),
    )
    if catalog_observation is not None:
        if reused_history:
            if progress := captured.get("collection_progress"):
                progress["history"]["finished"] += len(reused_history)
        _save_catalog_progress(inventory, capture_state)
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_ACTIVE_STATE_PATH, state)
    if selected_url and captured["downloads"]:
        # A validated redirect can change the article identity used for exact replay.
        captured_article = captured["downloads"][0]
        process_url = _canonical_url(str(captured_article["url"]))
        process_identity = _article_identity(captured_article)
    if not preview:
        state["active_source_portal_daily_run"] = captured.get("daily_run_id")
        daily_run = (state.get("source_portal_daily_runs") or {}).get(
            captured.get("daily_run_id")
        ) or {}
        soa_ai_observed = {
            (item["url"], item["raw_sha256"])
            for item in daily_run.get("observations", [])
            if source_portal_for_observation(site_id, item["url"], item["source_page_url"])
            == "soa-artificial-intelligence"
        }
        for article in captured["downloads"]:
            if (
                article.get("stage") == "complete"
                and (article["url"], article["raw_sha256"]) in soa_ai_observed
            ):
                _record_daily_hub_result(state, site_id, article, False, article)
        for article in state["articles"].values():
            if site_id not in (article.get("discovery_sites") or []) or not article.get(
                "source_provenance_pending"
            ):
                continue
            try:
                origin = article["discovery_metadata"]
                if (
                    origin.get("date_hint_source_site") != "soa-ai-bulletin-focused"
                    or origin.get("date_hint_source_page_url") != SOA_AI_ENTRY_LINKS[1]["url"]
                ):
                    raise RuntimeErrorSafe("pending directory period lacks its official origin")
                _ingest_live_capture(
                    {
                        **article,
                        "site_id": origin["date_hint_source_site"],
                        "source_page_url": origin["date_hint_source_page_url"],
                    },
                    config,
                    hub,
                    _verified_article_raw_bytes(article),
                    None,
                )
            except Exception as exc:
                captured["errors"].append(
                    f"{article['url']}: source provenance: {type(exc).__name__}: {exc}"
                )
            else:
                article.pop("source_provenance_pending")
                _atomic_json(_state_path_for_data(state), state)
    state.pop("active_catalog_material_run", None)
    if catalog_observation is not None and not preview:
        state["active_catalog_material_run"] = {
            "run_id": catalog_observation["run_id"],
            "observed_at": catalog_observation["observed_at"],
            "site_id": site_id,
            "date_local": date_text,
        }
    processed = _process_articles(
        site_id,
        state,
        config,
        hub,
        preview=preview,
        article_limit=article_limit,
        include_url=process_url,
        include_identity=process_identity,
        **({"prioritize_catalog": True} if catalog_observation else {}),
    )
    state.pop("active_catalog_material_run", None)
    if catalog_observation is not None and not preview:
        captured["errors"].extend(
            _write_catalog_source_sightings(
                site_id, inventory, state, config, hub, current_sources=current_sources
            )
        )
    state.pop("active_source_portal_daily_run", None)
    quality = None
    quality_candidates = []
    quality_truncated = False
    relationship_candidates = []
    relationship_quality = None
    relationship_truncated = False
    material_sync = {}
    if not preview and config.get("_daily_quality"):
        try:
            quality_candidates, quality_truncated = collection_quality_candidates(
                state, site_id, captured, processed, hub
            )
        except Exception as exc:
            quality = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
    if not preview:
        try:
            rechecks = _persist_report_observations(state, config, hub, site_id)
            for article in captured["downloads"]:
                if suggestions := article.get("report_pdf_suggestions"):
                    evidence.append(
                        f"PDF title matches for review, {article['url']}: "
                        + ", ".join(
                            f"Hub {row['version_id']} ({row['score']:.0%})" for row in suggestions
                        )
                    )
            if rechecks:
                evidence.append(
                    f"Report attachments queued for source re-verification: {rechecks}."
                )
            if config.get("_daily_quality"):
                original_versions = {
                    int(version)
                    for values in (processed.get("database") or {}).values()
                    for version in values
                }
                original_versions.update(
                    candidate["identity"]["version_id"]
                    for candidate in quality_candidates
                    if candidate["identity"]["version_id"]
                )
                try:
                    relationship_candidates, relationship_truncated = (
                        relationship_quality_candidates(state, site_id, original_versions, hub)
                    )
                except Exception as exc:
                    relationship_quality = {"status": "unavailable", "error": type(exc).__name__}
            material_sync = _sync_report_materials(
                config,
                hub,
                **(
                    {"quality_pairs": [row["pair"] for row in relationship_candidates]}
                    if relationship_candidates
                    else {}
                ),
            )
            for target, result in material_sync.items():
                if result.get("error"):
                    evidence.append(f"Report relationships pending in {target}: {result['error']}")
                elif result.get("pending"):
                    evidence.append(f"Report relationships pending in {target} after bounded sync.")
                if result.get("conflicts"):
                    evidence.append(
                        f"Report relationships need local identity verification in {target}: "
                        f"{len(result['conflicts'])} conflicts."
                    )
        except Exception as exc:
            evidence.append(f"Report relationships queued for retry: {type(exc).__name__}: {exc}")
            if not relationship_candidates:
                relationship_quality = {"status": "unavailable", "error": type(exc).__name__}
        date_targets = {}
        try:
            quality_versions = [
                row["identity"]
                for row in quality_candidates
                if row["reading"] and row["reading"].get("primary") == "AI"
            ]
            date_targets = _sync_original_dates(
                config, hub, **({"quality_versions": quality_versions} if quality_versions else {})
            )
            for target, result in date_targets.items():
                if result.get("error"):
                    evidence.append(f"Original dates pending in {target}: {result['error']}")
                elif result.get("pending"):
                    evidence.append(f"Original dates pending in {target} after bounded sync.")
                if result.get("pending_dates"):
                    evidence.append(
                        f"Original dates need review in {target}: {len(result['pending_dates'])} cases."
                    )
        except Exception as exc:
            evidence.append(f"Original dates queued for retry: {type(exc).__name__}: {exc}")
        if config.get("_daily_quality"):
            if quality is None:
                quality = finish_collection_quality(
                    state,
                    site_id,
                    date_text,
                    quality_candidates,
                    date_targets,
                    truncated=quality_truncated,
                )
            quality["relationships"] = relationship_quality or finish_relationship_quality(
                state,
                site_id,
                date_text,
                relationship_candidates,
                material_sync,
                truncated=relationship_truncated,
            )
    scan_error = None
    if not preview:
        try:
            _queue_source_portal_annotation_changes(site_id, state, hub, include_url=process_url)
        except Exception as exc:
            scan_error = f"source portal annotation scan: {type(exc).__name__}: {exc}"
    processed_versions = [
        int(value)
        for field in ("new_version_ids", "duplicate_version_ids")
        for value in (processed.get("database") or {}).get(field, [])
    ]
    projection_versions = list(dict.fromkeys(processed_versions))
    source_errors = captured["errors"]
    downloaded = captured["downloads"]
    budget_pause = {
        "used": int(captured["request_count"]),
        "cap": int(captured.get("request_limit") or request_limit),
        "paused": bool(captured["budget_exhausted"]),
        "frontier_remaining": int(captured["frontier_remaining"]),
    }
    if source_errors:
        source_error = "; ".join(source_errors[:3])
        if captured["budget_exhausted"]:
            source_error += "; request budget reached with discovery cursor retained"
        source_status = "partial" if downloaded or processed["candidate_count"] else "failed"
    elif captured["budget_exhausted"]:
        source_error = "site reached its bounded HTTP request budget; discovery cursor was retained"
        source_status = "partial"
    elif (
        not catalog_observation
        and captured["request_count"] == 0
        and not (resuming_exact_capture and processed["candidate_count"])
    ):
        source_error = "source made no verified HTTP requests"
        source_status = "failed"
    elif (
        not catalog_observation
        and not downloaded
        and not processed["candidate_count"]
        and not processed["article_errors"]
    ):
        source_error = (
            "bounded source discovery produced no verified article or document candidates"
        )
        source_status = "failed"
    else:
        source_error = None
        source_status = "succeeded"
    if (
        quality
        and quality.get("status") == "checked"
        and not quality["checked_count"]
        and source_status != "succeeded"
    ):
        quality["status"] = "not_run"
    if captured["request_count"]:
        evidence.append(
            f"HTTP requests={captured['request_count']}/{budget_pause['cap']}; frontier_remaining={captured['frontier_remaining']}; downloaded={len(downloaded)}"
        )
    elif resuming_exact_capture and processed["candidate_count"]:
        evidence.append("Resumed a verified exact download without another HTTP request.")
    stages = {
        "downloaded": _receipt_stage(
            source_status,
            count=len(downloaded),
            error=(source_error if source_errors or not captured["budget_exhausted"] else None),
            evidence=evidence,
            request_budget=budget_pause,
        ),
        "new_versions": _receipt_stage(
            "partial" if processed["article_errors"] else "succeeded",
            count=processed["new_versions"],
            error=(
                "; ".join(processed["article_errors"][:3]) if processed["article_errors"] else None
            ),
            pending_count=processed.get("pending_article_count", 0),
        ),
        "duplicates": _receipt_stage("succeeded", count=processed["duplicates"]),
        "enriched": _receipt_stage(
            "partial" if processed["article_errors"] else "succeeded",
            count=processed["enriched"],
            error=(
                "; ".join(processed["article_errors"][:3]) if processed["article_errors"] else None
            ),
            pending_count=processed.get("pending_article_count", 0),
        ),
        "ai_candidates": _receipt_stage(
            "partial" if processed["article_errors"] else "succeeded",
            count=processed["ai_candidates"],
            error=(
                "; ".join(processed["article_errors"][:3]) if processed["article_errors"] else None
            ),
        ),
        "china_ack": _ack_stage(processed["target"]["china"]),
        "overseas_ack": _ack_stage(processed["target"]["overseas"]),
    }
    catalog_run = None
    if catalog_observation is not None:
        stages["catalog"] = catalog_stage
        catalog_run = _catalog_run_summary(
            inventory, catalog_observation, crawler, capture_state=capture_state
        )
        catalog_run["observation_only"] = False
        if "collection_progress" in captured:
            catalog_run["collection_progress"] = captured["collection_progress"]
            for field in ("collection_failures", "external_references"):
                if field in captured:
                    catalog_run[field] = captured[field]
        try:
            catalog_run["material_events"] = _catalog_material_events(
                state,
                inventory,
                {**captured, "downloads": [*captured["downloads"], *reused_history]},
                processed,
                config,
                hub,
                preview=preview,
                current_run_id=catalog_run["run_id"],
            )
            for event in catalog_run["material_events"]:
                if event["origin"]:
                    key = _file_key(event["url"], event["raw_sha256"])
                    if event["origin"]["run_id"] == catalog_run["run_id"]:
                        state.setdefault("catalog_material_pending", {})[key] = event
        except Exception as exc:
            error = f"material ledger pending readback: {type(exc).__name__}: {exc}"
            catalog_run["material_events_error"] = error
            stages["catalog"] = _receipt_stage(
                "partial", error=error, evidence=catalog_stage["evidence"]
            )
    if not preview and catalog_run is not None:
        _queue_source_catalog_runs(state, receipts_dir, [catalog_run])
        if _ACTIVE_STATE_PATH is not None:
            _atomic_json(_state_path_for_data(state), state)
    portal_sync = (
        {
            "status": "preview",
            "captures_previewed": len(captured.get("portal_captures") or []),
            "targets": {},
            "errors": [],
        }
        if preview
        else _sync_source_portals(
            state,
            config,
            hub,
            **({"projection_versions": projection_versions} if projection_versions else {}),
        )
    )
    if scan_error:
        portal_sync.setdefault("errors", []).append(scan_error)
        if portal_sync.get("status") == "succeeded":
            portal_sync["status"] = "partial"
    if portal_sync.get("status") == "deferred":
        missing_targets = portal_sync.get("missing_targets") or ["unknown target configuration"]
        evidence.append(
            "Source portal reader projection is deferred: "
            f"{portal_sync.get('updates_pending', 0)} update(s) remain pending; "
            f"{portal_sync.get('captures_pending', 0)} capture(s) await Hub persistence; "
            "no serving target received them because configuration is missing for "
            f"{', '.join(str(target) for target in missing_targets)}."
        )
    if portal_sync.get("errors"):
        evidence.append(
            "Source portal reader updates are queued for retry: "
            + "; ".join(str(error) for error in portal_sync["errors"][:3])
        )
    if portal_sync.get("projection_versions_pending"):
        evidence.append(
            "Source portal projection versions pending bounded date pages: "
            f"{portal_sync['projection_versions_pending']}."
        )
    for digest in portal_sync.get("digests") or []:
        target_status = (
            "; ".join(
                f"{target}={result['status']}"
                for target, result in portal_sync.get("targets", {}).items()
            )
            or "targets=deferred"
        )
        evidence.append(
            f"Source portal {digest['portal_key']} {digest['acquired_on']}: digest_count={digest['digest_count']}; "
            f"capture_id={digest['capture_id']}; {target_status}."
        )
    if not preview and not captured.get("daily_run_id"):
        evidence.append(
            "Source portal digest_count=0 for this attempt: no verified source observation; pending retries are reported separately."
        )
    telemetry = {
        "elapsed_seconds": time.perf_counter() - site_started,
        "source": captured.get("telemetry") or {"request_count": captured["request_count"]},
        "targets": {
            target: {
                **(
                    {"acknowledged_ids": processed["target"][target]["acknowledged_ids"]}
                    if "acknowledged_ids" in processed["target"][target]
                    else {}
                ),
                **(
                    {"ready_ids": processed["target"][target]["ready_ids"]}
                    if "ready_ids" in processed["target"][target]
                    else {}
                ),
                **(
                    {"invalidated_ready_ids": processed["target"][target]["invalidated_ready_ids"]}
                    if "invalidated_ready_ids" in processed["target"][target]
                    else {}
                ),
                "ready_status": processed["target"][target].get("ready_status", "unknown"),
            }
            for target in ("china", "overseas")
        },
    }
    if "database" in processed:
        telemetry["database"] = processed["database"]
    if "enrichment" in processed:
        telemetry["enrichment"] = processed["enrichment"]
    if "conversion" in processed:
        telemetry["conversion"] = processed["conversion"]
    if reviews := captured.get("rights_review", []) + processed.get("rights_review", []):
        telemetry["rights_review"] = reviews
    if "ai_first_candidate_ids" in processed:
        telemetry["ai_first_candidate_count"] = processed["ai_candidates"]
        telemetry["ai_first_candidate_ids"] = processed["ai_first_candidate_ids"]
    if preview:
        evidence.append(
            "Preview may cache verified source files. Runtime checkpoints use temporary state."
        )
        # Preserve the plan for callers without claiming a production receipt.
        return {
            "date_local": date_text,
            "site_id": site_id,
            "preview": True,
            "stages": stages,
            "target_candidates": processed["ai_candidates"],
            "http_requests": captured["request_count"],
            "request_limit": budget_pause["cap"],
            "pending_article_count": processed.get("pending_article_count", 0),
            "telemetry": telemetry,
            **({"catalog_runs": [catalog_run]} if catalog_run else {}),
        }
    if catalog_run is not None:
        receipt = _publish_catalog_receipt(
            receipts_dir,
            state,
            inventory,
            catalog_run,
            stages,
            evidence,
            source_error or catalog_error,
            telemetry,
            **({"quality": quality} if quality is not None else {}),
        )
    else:
        receipt = _write_receipt(
            receipts_dir,
            date_text,
            site_id,
            stages,
            evidence,
            source_error,
            telemetry,
            **({"quality": quality} if quality is not None else {}),
        )
    return receipt


def _restore_hub_blob(version: dict[str, Any], raw: bytes, hub: DatabaseConfig) -> None:
    source_site = version.get("source_site")
    if not isinstance(source_site, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9._-]{0,127}", source_site
    ):
        raise RuntimeErrorSafe(
            "historical source bytes cannot be restored without known source-site provenance"
        )
    restored = ingest_live_article(
        canonical_url=str(version["url"]),
        source_site=source_site,
        source_page_url=str(version.get("source_page_url") or version["url"]),
        title=str(version["bilingual_metadata"]["en"]["title"]),
        raw_bytes=raw,
        markdown=str(version["markdown"]),
        content_type=str(version.get("content_type") or "application/octet-stream"),
        data_root=Path(version.get("local_data_root") or "."),
        database_url=hub,
        metadata={
            "recovered_historical_version_id": int(version["content_version_id"]),
            "recovered_from_hub_ai_backlog": True,
        },
    )
    if int(restored["content_version_id"]) != int(version["content_version_id"]):
        raise RuntimeErrorSafe(
            "verified source bytes did not restore the expected Hub URL/raw-SHA version"
        )
    current = content_hub_read_version(str(version["url"]), str(version["raw_sha256"]), hub)
    if not current or int(current["content_version_id"]) != int(version["content_version_id"]):
        raise RuntimeErrorSafe("restored Hub version failed exact URL/raw-SHA readback")


def _refresh_pending_target_item(
    item: dict[str, Any], hub: DatabaseConfig, *, schema: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Re-read durable retries so old any-category-AI snapshots cannot publish."""
    current = content_hub_read_version(
        str(item.get("url") or ""),
        str(item.get("raw_sha256") or ""),
        hub,
        **({"schema": schema} if schema is not None else {}),
    )
    if not current or current.get("excluded_reason"):
        return None, "exact Hub version is missing, excluded, or no longer enriched"
    if int(current.get("content_version_id") or 0) != int(item.get("content_version_id") or 0):
        return None, "exact Hub version ID changed"
    if not _valid_existing_enrichment(current):
        return None, "exact Hub enrichment is no longer valid"
    annotation = current["annotation"]
    categories = annotation.get("categories") or []
    keys = [entry.get("key") for entry in categories if isinstance(entry, dict)]
    if not keys or keys[0] != "AI" or annotation.get("source_primary_category") != "AI":
        primary = keys[0] if keys else "unknown"
        if primary == "AI":
            return None, (
                f"Hub source primary category {annotation.get('source_primary_category')!r} "
                "conflicts with categories[0]"
            )
        return None, f"current Hub primary category is {primary!r}"
    refreshed = {
        **item,
        **(
            {
                key: current[key]
                for key in (
                    "source_key",
                    "source_override_key",
                    "registry_version",
                    "registry_sha256",
                )
            }
            if current.get("registry_version") is not None
            else {}
        ),
        "source_registry_targets": current.get("source_registry_targets"),
        "url": current["url"],
        "raw_sha256": current["raw_sha256"],
        "content_version_id": current["content_version_id"],
        "markdown_text_variant_id": current["markdown_text_variant_id"],
        "markdown_sha256": current["markdown_sha256"],
        "hub_markdown_sha256": current["hub_markdown_sha256"],
        "hub_markdown_sha256_kind": current["hub_markdown_sha256_kind"],
        "markdown": current["markdown"],
        "bilingual_metadata": current["bilingual_metadata"],
        "categories": categories,
        "source_primary_category": annotation["source_primary_category"],
        "date_facts": annotation.get("date_facts") or {},
        "date_review_status": annotation.get("date_review_status"),
        "date_review_reason": annotation.get("date_review_reason"),
        "date_review_unresolved": annotation.get("date_review_unresolved") or [],
        "source_signature": annotation.get("source_signature"),
        "result_sha256": annotation.get("result_sha256"),
        "legacy_hub_annotation": True,
        "blob_availability": "present" if current.get("blob_available") else "missing",
        **(
            {"requires_derivative_repair": True}
            if current.get("requires_derivative_repair")
            else {}
        ),
    }
    return refreshed, None


def _suppress_non_primary_retry(state: dict[str, Any], item: dict[str, Any], reason: str) -> None:
    version_id = str(item.get("content_version_id") or "")
    if version_id:
        state.setdefault("pending_target_reconciliation", {}).pop(version_id, None)
        state.setdefault("pending_source_recovery", {}).pop(version_id, None)
        state.setdefault("ineligible_target_reconciliation", {})[version_id] = {
            "url": item.get("url"),
            "raw_sha256": item.get("raw_sha256"),
            "reason": reason,
            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        for target in ("china", "overseas"):
            state.setdefault("target_acks", {}).pop(_target_ack_key(target, item), None)


def _recover_one_source(
    state: dict[str, Any], data_root: Path, hub: DatabaseConfig, *, ledger=None
) -> dict[str, Any] | None:
    pending = state.setdefault("pending_source_recovery", {})
    if not pending:
        return None
    key = sorted(pending, key=lambda value: int(value))[0]
    version = pending[key]
    try:
        refreshed, ineligible_reason = _refresh_pending_target_item(version, hub)
        if refreshed is None:
            del pending[key]
            _suppress_non_primary_retry(state, version, ineligible_reason or "not AI-first")
            _atomic_json(_state_path_for_data(state), state)
            return None
        version = refreshed
        url = str(version["url"])
        crawler = _new_crawler(data_root)
        crawler.rights_hub = ledger or _runtime_rights({}, hub)
        crawler.rights_site = SITES.get(version.get("source_site"))
        entry = crawler.rights_hub.entry(url) if crawler.rights_hub else None
        page = entry and entry["component"] == "article-page"
        if crawler.rights_hub:
            crawler.rights_hub.acquire(url, "read_page" if page else "fetch_file", "save")
            crawler.catalog_request_kind = "article" if page else "attachment"
        crawler.begin_site(1)
        if page:
            raw, headers, final_url = crawler._request(url, timeout=40, delay_seconds=0.5)
            digest, size = hashlib.sha256(raw).hexdigest(), len(raw)
        else:
            staging, headers, final_url, digest, size = crawler._download_file(
                url, data_root / "recovery-staging", delay_seconds=0.5
            )
            raw = staging.read_bytes()
            staging.unlink(missing_ok=True)
        if _canonical_url(final_url) != _canonical_url(url) and not _is_conac_pdf_redirect(
            version.get("source_site"),
            url,
            final_url,
            _detect_kind(raw, headers.get("content-type", ""), final_url),
        ):
            raise RuntimeErrorSafe(
                "source recovery redirected away from the Hub's exact URL identity"
            )
        if (
            digest != version["raw_sha256"]
            or hashlib.sha256(raw).hexdigest() != version["raw_sha256"]
        ):
            raise RuntimeErrorSafe(
                "current source bytes do not match the missing historical Hub SHA; version remains pending"
            )
        artifact = _persist_capture(
            crawler, version.get("source_site"), url, data_root, raw, digest
        )
        _restore_hub_blob({**version, "local_data_root": str(data_root)}, raw, hub)
        item = {
            **version,
            "artifact_path": str(artifact),
            "byte_size": size,
            "content_type": headers.get("content-type") or version.get("content_type"),
        }
        state.setdefault("pending_target_reconciliation", {})[key] = item
        del pending[key]
        return item
    except Exception as exc:
        version["recovery_attempts"] = int(version.get("recovery_attempts") or 0) + 1
        version["recovery_error"] = f"{type(exc).__name__}: {exc}"[:500]
        return None


def reconcile_backlog(
    config: dict[str, Any],
    state: dict[str, Any],
    hub: DatabaseConfig,
    *,
    limit: int = 10,
    daily_catalog_runs: dict[tuple[str, str, str, str], set[str]] | None = None,
) -> dict[str, Any]:
    execution = {
        "execution_id": uuid4().hex,
        "phase": "backlog" if daily_catalog_runs is None else "daily_backlog",
    }
    limit = min(MAX_RECONCILE_PAGE - 1, max(1, int(limit)))
    ledger = _runtime_rights(config, hub)
    cursor = int(state.get("backlog_cursor") or 0)
    data_root = Path(config["data_root"]).resolve()
    recovered = _recover_one_source(state, data_root, hub, ledger=ledger)
    pending_targets = state.setdefault("pending_target_reconciliation", {})
    # Reserve room for both a fresh Hub page and a source recovery. The remote
    # worker rejects batches above 100 and must never receive an overflow page.
    pending_cap = MAX_RECONCILE_PAGE - 2
    pending_items = [
        pending_targets[key]
        for key in sorted(pending_targets, key=lambda value: int(value))[:pending_cap]
    ]
    refreshed_pending_items: list[dict[str, Any]] = []
    for item in pending_items:
        refreshed, ineligible_reason = _refresh_pending_target_item(item, hub)
        if refreshed is None:
            _suppress_non_primary_retry(
                state, item, ineligible_reason or "current Hub version is not AI-first"
            )
            continue
        pending_targets[str(refreshed["content_version_id"])] = refreshed
        refreshed_pending_items.append(refreshed)
    pending_items = refreshed_pending_items
    page_limit = min(limit, MAX_RECONCILE_PAGE - len(pending_items) - int(recovered is not None))
    page_limit = max(1, page_limit)
    page = content_hub_list_ai_versions(after_version_id=cursor, limit=page_limit, database_url=hub)
    page_versions = page.get("versions") or []
    fresh_version_ids = {int(row["content_version_id"]) for row in page_versions}
    candidates = {int(row["content_version_id"]): row for row in page_versions}
    if recovered:
        candidates[int(recovered["content_version_id"])] = recovered
        fresh_version_ids.discard(int(recovered["content_version_id"]))
    for item in pending_items:
        candidates[int(item["content_version_id"])] = item
        fresh_version_ids.discard(int(item["content_version_id"]))
    if not candidates:
        _publish_catalog_followups(state, config, hub)
        _atomic_json(_state_path_for_data(state), state)
        return {
            **execution,
            "processed": 0,
            "cursor": cursor,
            "has_more": page.get("has_more"),
            "eligible_ai_count": page.get("eligible_ai_count"),
            "remaining_estimate": max(
                0,
                int(page.get("eligible_ai_count") or 0)
                - len(state.get("reconciled_version_ids") or []),
            ),
            "missing_blob_ai_count": page.get("missing_blob_ai_count"),
            "pending_source_recovery": len(state.get("pending_source_recovery") or {}),
            "pending_target_reconciliation": len(pending_targets),
            "deferred_ambiguous_urls": len(state.get("deferred_ambiguous") or {}),
        }
    candidate_versions = list(candidates.values())
    groups = content_hub_ai_url_versions(
        list(dict.fromkeys(str(row["url"]) for row in candidate_versions)), database_url=hub
    )
    state.setdefault("deferred_ambiguous", {})
    ambiguous_groups = {url: ids for url, ids in groups.items() if len(ids) > 1}
    state["deferred_ambiguous"].update(ambiguous_groups)
    ambiguous_ids = {version_id for ids in ambiguous_groups.values() for version_id in ids}
    state["deferred_ambiguous_ids"] = sorted(
        set(state.get("deferred_ambiguous_ids", [])) | ambiguous_ids
    )
    eligible_versions = [
        row for row in candidate_versions if int(row["content_version_id"]) not in ambiguous_ids
    ]

    keys_by_version: dict[int, dict[str, Any]] = {}
    newly_missing: list[dict[str, Any]] = []
    for version in eligible_versions:
        version_id = int(version["content_version_id"])
        if version_id in fresh_version_ids:
            refreshed, ineligible_reason = _refresh_pending_target_item(version, hub)
            if refreshed is None:
                _suppress_non_primary_retry(
                    state,
                    version,
                    ineligible_reason or "current Hub version is no longer AI-first",
                )
                continue
            version = refreshed
        artifact = Path(
            version.get("artifact_path") or _local_cas_path(data_root, str(version["raw_sha256"]))
        )
        if not artifact.is_file():
            recovery_key = str(version_id)
            state.setdefault("pending_source_recovery", {}).setdefault(recovery_key, version)
            newly_missing.append(version)
            continue
        entry = ledger.entry(version["url"]) if ledger else None
        restore = version.get("blob_availability") != "present"
        if entry and restore:
            try:
                ledger.acquire(
                    version["url"],
                    "read_page" if entry["component"] == "article-page" else "fetch_file",
                    "save",
                )
            except RightsPending as exc:
                pending_targets[str(version_id)] = {**version, "rights_issue": str(exc)}
                continue
        # For an already archived managed item _stream_target checks the actual
        # transfer permissions before opening and verifying the CAS bytes.
        if not entry or restore:
            raw = artifact.read_bytes()
            if hashlib.sha256(raw).hexdigest() != version["raw_sha256"]:
                raise RuntimeErrorSafe("AI backlog CAS object failed its exact SHA binding")
            if restore:
                _restore_hub_blob({**version, "local_data_root": str(data_root)}, raw, hub)
        item = {
            **version,
            "artifact_path": str(artifact),
            "title": version.get("title") or version["bilingual_metadata"]["en"]["title"],
            "source_page_url": version.get("source_page_url") or version.get("url"),
            "content_type": version.get("content_type") or "application/octet-stream",
        }
        keys_by_version[version_id] = item
        state.setdefault("pending_target_reconciliation", {})[str(version_id)] = item
    ready_errors = {}
    rights_reviews = []
    for target in ("china", "overseas"):
        _read_unknown_deliveries(
            config, state, target, keys_by_version.values(), rights_reviews, backlog=True
        )
        items = [
            item for item in keys_by_version.values() if _target_needs_item(state, target, item)
        ]
        pending_ready = any(
            bool(state["target_acks"].get(_target_ack_key(target, item), {}).get("ready_pending"))
            for item in keys_by_version.values()
        )
        if not items and not pending_ready:
            continue
        for item in items:
            _pending_target_attempt(state, target, item)
        _atomic_json(_state_path_for_data(state), state)
        try:
            reply = _stream_target(
                config,
                target,
                items,
                pending_ready,
                ready_checks=(
                    _pending_ready_articles(state, target, keys_by_version.values())
                    if pending_ready and not items
                    else None
                ),
            )
            accepted = _target_receipts(
                state, target, keys_by_version.values(), reply, rights_reviews
            )
            for item in keys_by_version.values():
                key = _target_ack_key(target, item)
                prior = state["target_acks"].get(key) or {}
                prior_pending_ready = prior.get("ready_pending")
                if key in accepted:
                    ack, retested = accepted[key]
                    ack_received_at = dt.datetime.now(dt.timezone.utc).isoformat()
                    first_seen = ack.get("first_seen")
                    prior_seen = (prior.get("ack") or {}).get("first_seen")
                    write = prior.get("backlog_write") if prior_seen == first_seen else None
                    if (
                        ack["status"] == "written"
                        and not ack.get("metadata_only")
                        and ack.get("original_written") is not False
                        and first_seen
                        and first_seen != prior_seen
                    ):
                        original = (
                            item["url"],
                            str(item["content_version_id"]),
                            item["raw_sha256"],
                        )
                        source_runs = (daily_catalog_runs or {}).get((*original, target), set())
                        write = {
                            **execution,
                            "catalog_run_id": (
                                next(iter(source_runs)) if len(source_runs) == 1 else None
                            ),
                            "url": item["url"],
                            "receipt_id": key,
                            "first_seen": first_seen,
                            "ack_received_at": ack_received_at,
                        }
                        _queue_catalog_ready_followup(state, item)
                    state["target_acks"][key] = {
                        "status": "acknowledged",
                        "metadata_fingerprint": ack["metadata_fingerprint"],
                        "ready_pending": reply.get("ready_status") != "succeeded",
                        "ack": ack,
                        "ack_received_at": ack_received_at,
                        **({"backlog_write": write} if write else {}),
                        **({"rights_retested": retested} if retested else {}),
                    }
                elif reply.get("ready_status") == "succeeded":
                    # A previous run may have committed the item's row but
                    # failed while building the complete native index/Ready.
                    # The ready-only retry has no per-item acknowledgement;
                    # clear its durable pending flag after the full readback.
                    prior = state["target_acks"].get(key)
                    if (
                        isinstance(prior, dict)
                        and prior.get("status") == "acknowledged"
                        and prior.get("metadata_fingerprint") == _target_metadata_fingerprint(item)
                    ):
                        prior["ready_pending"] = False
                if (
                    prior_pending_ready
                    and (state["target_acks"].get(key) or {}).get("ready_pending") is False
                ):
                    _queue_catalog_ready_followup(state, item)
            if reply.get("ready_status") != "succeeded":
                ready_errors[target] = str(
                    reply.get("ready_error") or "target Ready remains pending"
                )
        except Exception as exc:
            ready_errors[target] = f"{type(exc).__name__}: {exc}"
        _atomic_json(_state_path_for_data(state), state)
    for item in keys_by_version.values():
        if all(
            state["target_acks"].get(_target_ack_key(target, item), {}).get("status")
            == "acknowledged"
            and not state["target_acks"].get(_target_ack_key(target, item), {}).get("ready_pending")
            for target in ("china", "overseas")
        ):
            state["pending_target_reconciliation"].pop(str(item["content_version_id"]), None)
    _publish_catalog_followups(state, config, hub)
    if rights_reviews:
        execution["rights_review"] = rights_reviews
    if ready_errors:
        _atomic_json(_state_path_for_data(state), state)
        return {
            **execution,
            "processed": 0,
            "cursor": cursor,
            "has_more": True,
            "ready_errors": ready_errors,
            "eligible_ai_count": page.get("eligible_ai_count"),
            "missing_blob_ai_count": page.get("missing_blob_ai_count"),
            "pending_source_recovery": len(state.get("pending_source_recovery") or {}),
            "pending_target_reconciliation": len(state["pending_target_reconciliation"]),
        }
    if page_versions:
        state["backlog_cursor"] = int(page.get("next_after_version_id") or cursor)
        state.setdefault("reconciled_version_ids", []).extend(
            int(item["content_version_id"])
            for item in eligible_versions
            if int(item["content_version_id"]) in keys_by_version
        )
        state["reconciled_version_ids"] = sorted(set(state["reconciled_version_ids"]))
    _atomic_json(_state_path_for_data(state), state)
    return {
        **execution,
        "processed": len(keys_by_version),
        "cursor": int(state.get("backlog_cursor") or cursor),
        "has_more": page.get("has_more"),
        "eligible_ai_count": page.get("eligible_ai_count"),
        "missing_blob_ai_count": page.get("missing_blob_ai_count"),
        "remaining_estimate": max(
            0,
            int(page.get("eligible_ai_count") or 0)
            - len(state.get("reconciled_version_ids") or []),
        ),
        "pending_source_recovery": len(state.get("pending_source_recovery") or {}),
        "pending_target_reconciliation": len(state["pending_target_reconciliation"]),
        "source_recovery_failures": sum(
            1
            for row in (state.get("pending_source_recovery") or {}).values()
            if row.get("recovery_error")
        ),
        "deferred_ambiguous_urls": len(state.get("deferred_ambiguous") or {}),
        "deferred_ambiguous_version_count": len(state.get("deferred_ambiguous_ids") or []),
    }


def _load_receipts(receipts: Path) -> dict[tuple[str, str], dict[str, Any]]:
    return _load_flow_module().read_receipts(receipts) if receipts.exists() else {}


def preflight(config: dict[str, Any], *, remote: bool = False) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": 1,
        "read_only": True,
        "checks": {},
        "production_writes": False,
    }
    state_root, data_root = (
        Path(config["state_root"]).expanduser().resolve(),
        Path(config["data_root"]).expanduser().resolve(),
    )

    def writable_location(path: Path) -> bool:
        candidate = path
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        return candidate.is_dir() and os.access(candidate, os.W_OK)

    report["checks"]["state_root_writable"] = writable_location(state_root)
    report["checks"]["data_root_writable"] = writable_location(data_root)
    report["checks"]["site_registry_count"] = len(SITES)
    report["checks"]["planned_collect_count"] = sum(
        site.action == "collect" for site in SITES.values()
    )
    report["checks"]["monitor_only_count"] = sum(
        site.action == "monitor_only" for site in SITES.values()
    )
    report["checks"]["hold_count"] = sum(site.action == "hold" for site in SITES.values())
    hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
    report["hub_schema"] = content_hub_schema_plan(hub)
    report["checks"]["hub_schema_current"] = not bool(report["hub_schema"].get("pending"))
    if report["checks"]["hub_schema_current"]:
        report["hub_status"] = content_hub_status(hub)
        backlog = content_hub_list_ai_versions(after_version_id=0, limit=1, database_url=hub)
        report["ai_backlog"] = {
            "eligible_versions": backlog.get("eligible_ai_count"),
            "missing_original_versions": backlog.get("missing_blob_ai_count"),
            "first_page_count": len(backlog.get("versions") or []),
            "bounded_page_limit": MAX_RECONCILE_PAGE,
        }
    else:
        report["hub_status"] = {
            "available": False,
            "reason": "apply the pending Hub migration before live operations",
        }
        report["ai_backlog"] = {
            "available": False,
            "reason": "requires the live-capture Hub schema",
        }
    report["targets"] = {}
    if remote:
        for target in ("china", "overseas"):
            target_result = _stream_target(config, target, [], False, preview=True)
            report["targets"][target] = target_result
            capacity = target_result.get("capacity") or {}
            report["checks"][f"{target}_target_capacity_clear"] = not bool(
                capacity.get("blocked", True)
            )
            kb_ids = set((target_result.get("knowledge_bases") or {}).keys())
            expected_ids = {"ai", "all"} if target == "china" else {"ai"}
            report["checks"][f"{target}_target_profiles_valid"] = kb_ids == expected_ids
    report["checks"]["codex_cli_found"] = bool(
        config.get("codex_executable") or shutil.which("codex.exe") or shutil.which("codex")
    )
    flow = _load_flow_module()
    report["checks"]["all_active_registry_actions_match_offline_contract"] = tuple(
        SITES
    ) == flow.ACTIVE_SITES == tuple(SITE_SKILLS) and all(
        site.action
        == flow._action(site_id, max(dt.datetime.now(TIME_ZONE).date(), flow.CATALOG_START))
        for site_id, site in SITES.items()
    )
    report["checks"]["all_active_site_skills_have_source_cards"] = set(SITE_SKILLS) == {
        site_id for portal in SOURCE_PORTALS for site_id in portal.site_ids
    }
    report["site_skills"] = {
        site_id: {
            "language": language,
            "catalog_rule_version": _site_catalog_rules(site_id, flow=flow)["version"],
            "scopes": [
                {
                    "scope_id": scope_key(scope),
                    "url": scope.url,
                    "format": scope.format,
                    "entry_rule": scope.entries,
                    "attachment_rule": scope.attachments,
                    "shared": scope.shared,
                }
                for scope in scopes
            ],
            "request_limit": MAX_SITE_REQUESTS,
            "maximum_request_limit": (
                MAX_SWISS_SITE_REQUESTS
                if site_id == "swiss-association-of-actuaries"
                else MAX_SITE_REQUESTS
            ),
        }
        for site_id, (language, scopes) in SITE_SKILLS.items()
    }
    return report


def _daily_run(
    date_text: str,
    config: dict[str, Any],
    *,
    preview: bool = False,
    limit_reconcile: int = 5,
    observe_only: bool = False,
) -> dict[str, Any]:
    run_started = time.perf_counter()
    date_value = dt.date.fromisoformat(date_text)
    receipts_dir = Path(
        config.get("receipts_root") or (Path(config["state_root"]) / "receipts")
    ).resolve()
    receipts = _load_receipts(receipts_dir)
    plan = _load_flow_module().make_plan(date_value, receipts)
    state_path = _state_path(config)
    global _ACTIVE_STATE_PATH
    if not preview:
        _ACTIVE_STATE_PATH = state_path
    with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
        state = _load_state(state_path)
        hub = (
            None
            if preview or observe_only
            else _connection_url(Path(config["hub_connection_file"]).expanduser())
        )
        results = []
        site_config = (
            {**config, "_daily_quality": True} if not (preview or observe_only) else config
        )
        run_count = 0
        shared_catalog = {}
        planned = [
            item for item in plan["items"] if item["action"] != "hold" and item["site_id"] in SITES
        ][:MAX_DAILY_SITE_RUNS]
        if not preview and date_value >= _load_flow_module().CATALOG_START:
            active = {item["site_id"]: index for index, item in enumerate(planned)}
            owner = active.get(SOA_BULLETIN_OWNER)
            if owner is not None:
                first_follower = next(
                    (
                        index
                        for site_id, index in active.items()
                        if index < owner and SOA_BULLETIN in SITE_SKILLS[site_id][1]
                    ),
                    None,
                )
                if first_follower is not None:
                    planned.insert(first_follower, planned.pop(owner))
        for plan_item in planned:
            site = plan_item["site_id"]
            if preview:
                results.append({"site_id": site, "action": plan_item["action"], "preview": True})
            else:
                site_started = time.perf_counter()
                try:
                    results.append(
                        _run_site(
                            site,
                            date_text,
                            site_config,
                            state,
                            hub,
                            shared_catalog=shared_catalog,
                            **({"observe_only": True} if observe_only else {}),
                        )
                    )
                except _CaptureCheckpointFailed:
                    # Resume from the last saved checkpoint, including any unprocessed captures.
                    raise
                except Exception as exc:
                    results.append(
                        {
                            "site_id": site,
                            "error": f"{type(exc).__name__}: {exc}",
                            "elapsed_seconds": time.perf_counter() - site_started,
                        }
                    )
                _atomic_json(state_path, state)
            run_count += 1
        backlog = None
        if not (preview or observe_only) and limit_reconcile > 0:
            try:
                daily_catalog_runs = {}
                for receipt in results:
                    runs = receipt.get("catalog_runs")
                    if not runs or receipt.get("error"):
                        continue
                    run = runs[-1]
                    for event in run.get("material_events", []):
                        identity = (event["url"], event.get("version_id"), event.get("raw_sha256"))
                        for target, ack in event.get("targets", {}).items():
                            if ack.get("status") == "pending" and all(identity):
                                daily_catalog_runs.setdefault((*identity, target), set()).add(
                                    run["run_id"]
                                )
                backlog = reconcile_backlog(
                    config, state, hub, limit=limit_reconcile, daily_catalog_runs=daily_catalog_runs
                )
            except Exception as exc:
                backlog = {"error": f"{type(exc).__name__}: {exc}", "remaining_estimate": None}
        if not (preview or observe_only) and state.get("pending_source_portal_catalog_runs"):
            _sync_source_portals(state, config, hub)
        return {
            "schema_version": 1,
            "date_local": date_text,
            "plan": plan,
            "runs": results,
            "backlog": backlog,
            "receipts_dir": str(receipts_dir),
            "run_count": run_count,
            "preview": preview,
            "elapsed_seconds": time.perf_counter() - run_started,
            **(
                {
                    "collection_quality": {
                        "schema_version": 1,
                        "sites": {
                            row["site_id"]: row.pop("collection_quality", None)
                            or {"status": "not_run"}
                            for row in results
                        },
                        "pending_retries": len(state.get("collection_quality_pending", {})),
                    }
                }
                if not (preview or observe_only)
                else {}
            ),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded local collection, Content Hub enrichment and native two-target publication."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    replay = sub.add_parser(
        "replay-catalog", help="validate locally archived original bytes and catalog pagination"
    )
    replay.add_argument("--site", required=True, choices=tuple(SITES))
    replay.add_argument("--config", type=Path, required=True)
    replay.add_argument(
        "--run-id", help="validate a saved complete observation instead of the latest scoped run"
    )
    replay.add_argument("--json", action="store_true")
    pre = sub.add_parser(
        "preflight", help="read-only local, Hub and optional target contract checks"
    )
    pre.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    pre.add_argument(
        "--remote", action="store_true", help="also run read-only target container/profile probes"
    )
    pre.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    migrate = sub.add_parser(
        "apply-hub-schema",
        help="apply the additive live-capture Hub migration after approved review",
    )
    migrate.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    migrate.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    materials = sub.add_parser(
        "backfill-materials", help="preview or apply archived report relationships"
    )
    materials.add_argument("--config", type=Path, required=True)
    materials.add_argument("--after-version", type=int, default=0)
    materials.add_argument("--limit", type=int, default=100)
    materials.add_argument("--version-id", action="append", type=int, default=[])
    materials.add_argument(
        "--evidence", type=Path, help="versioned JSON containing exact archived fetch evidence"
    )
    materials.add_argument("--apply", action="store_true")
    materials.add_argument("--expect-preview", type=Path)
    materials.add_argument("--json", action="store_true")
    inventory = sub.add_parser(
        "inventory-materials", help="compare current Hub relationships with confirmed history"
    )
    inventory.add_argument("--config", type=Path, required=True)
    inventory.add_argument("--after-version", type=int, default=0)
    inventory.add_argument("--through-version", type=int)
    inventory.add_argument("--limit", type=int, default=100)
    inventory.add_argument("--json", action="store_true")
    sync = sub.add_parser(
        "sync-materials", help="resume independent report projection on both serving sites"
    )
    sync.add_argument("--config", type=Path, required=True)
    sync.add_argument("--json", action="store_true")
    register = sub.add_parser(
        "register-rights-entry", help="register one pre-approved local entry and its scope"
    )
    register.add_argument("--config", type=Path, required=True)
    register.add_argument("--entry", type=Path, required=True)
    register.add_argument("--json", action="store_true")
    check = sub.add_parser(
        "review-rights",
        help="inspect one approved archived original without fetching or publishing",
    )
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--url", required=True)
    check.add_argument("--sha256", required=True)
    check.add_argument("--recheck", action="store_true")
    check.add_argument("--json", action="store_true")
    sync_rights = sub.add_parser(
        "sync-rights", help="read back private rights revision markers per target"
    )
    sync_rights.add_argument("--config", type=Path, required=True)
    sync_rights.add_argument("--json", action="store_true")
    artifact = sub.add_parser(
        "read-material-original", help="verify and retrieve one exact archived original"
    )
    artifact.add_argument("--config", type=Path, required=True)
    artifact.add_argument("--version-id", type=int, required=True)
    artifact.add_argument("--sha256", required=True)
    artifact.add_argument("--output-original", type=Path)
    artifact.add_argument("--output-markdown", type=Path)
    artifact.add_argument("--json", action="store_true")
    dates = sub.add_parser(
        "backfill-dates", help="preview or record one bounded page of archived date evidence"
    )
    dates.add_argument("--config", type=Path, required=True)
    dates.add_argument("--after-version", type=int, default=0)
    dates.add_argument("--version-id", type=int, action="append", default=[])
    dates.add_argument("--limit", type=int, default=100)
    dates.add_argument("--apply", action="store_true")
    dates.add_argument(
        "--expect-preview",
        type=Path,
        help="apply only matching explicit versions from a prior JSON preview",
    )
    dates.add_argument("--json", action="store_true")
    sync_dates = sub.add_parser(
        "sync-dates", help="resume each serving site's independent date projection"
    )
    sync_dates.add_argument("--config", type=Path, required=True)
    sync_dates.add_argument(
        "--pending-after-version",
        type=int,
        default=0,
        help="continue a site's pending date review page",
    )
    sync_dates.add_argument("--json", action="store_true")
    derivative = sub.add_parser(
        "repair-original-derivative", help="preview or resume one exact archived Markdown repair"
    )
    derivative.add_argument("--config", type=Path, required=True)
    derivative.add_argument("--candidate", type=Path, required=True)
    derivative.add_argument("--apply-preview", type=Path)
    derivative.add_argument("--receipt", type=Path)
    derivative.add_argument("--json", action="store_true")
    shadow = sub.add_parser(
        "shadow-weekly-dates", help="compare frozen weekly members in a local site copy"
    )
    shadow.add_argument("--snapshot-id", required=True)
    shadow.add_argument(
        "--bindings", type=Path, help="JSON array of exact version, URL and SHA-256 bindings"
    )
    shadow.add_argument("--json", action="store_true")
    for command in ("plan", "run-daily"):
        item = sub.add_parser(command, help=f"{command} the PR #427 six-site daily schedule")
        item.add_argument("--date", default=dt.datetime.now(TIME_ZONE).date().isoformat())
        item.add_argument("--receipts", type=Path, default=None)
        item.add_argument(
            "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
        )
        item.add_argument("--preview", action="store_true")
        if command == "run-daily":
            item.add_argument(
                "--observe-only",
                action="store_true",
                help="run the planned catalog observations and write local receipts without processing materials",
            )
        item.add_argument("--reconcile-limit", type=int, default=5)
        item.add_argument(
            "--json",
            action="store_true",
            help="emit machine-readable JSON (the default output format)",
        )
    site = sub.add_parser(
        "run-site", help="run one bounded site discovery and its Hub/AI/target stages"
    )
    site.add_argument("--site", required=True, choices=tuple(SITES))
    site.add_argument(
        "--observe-only",
        action="store_true",
        help="observe publisher catalogs and write local receipts without Hub or target processing",
    )
    site.add_argument("--date", default=dt.datetime.now(TIME_ZONE).date().isoformat())
    site.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    site.add_argument(
        "--preview",
        action="store_true",
        help="fetch and plan without updating official state, receipts, Hub or targets",
    )
    site.add_argument(
        "--exact-url", help="capture one validated official-site URL, useful for low-volume replay"
    )
    site.add_argument(
        "--source-page-url", help="official listing/detail page that linked the exact URL"
    )
    site.add_argument(
        "--article-limit",
        type=int,
        default=MAX_ENRICHMENTS_PER_SITE_RUN,
        help="maximum older pending articles to enrich in addition to current downloads (1-8)",
    )
    site.add_argument(
        "--request-limit",
        type=int,
        default=MAX_SITE_REQUESTS,
        help=("HTTP request cap for this run (1-30; Switzerland may explicitly use 1-60)"),
    )
    site.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    projection = sub.add_parser(
        "resume-daily-projection",
        help="revise one saved source card/date and retry its existing target update",
    )
    projection.add_argument("--portal", required=True, choices=tuple(SOURCE_PORTALS_BY_KEY))
    projection.add_argument("--date", required=True)
    projection.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    projection.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    backlog = sub.add_parser(
        "reconcile-targets", help="resume bounded AI-primary target acknowledgements"
    )
    backlog.add_argument("--limit", type=int, default=10)
    backlog.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    backlog.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    cleanup = sub.add_parser(
        "cleanup-targets",
        help="audit or retire exact Hub-verified non-AI-primary files on one serving target",
    )
    cleanup.add_argument("--manifest", type=Path, required=True)
    cleanup.add_argument("--target", choices=("china", "overseas"), required=True)
    cleanup.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    cleanup.add_argument(
        "--apply", action="store_true", help="apply exact file retirement after the default dry-run"
    )
    cleanup.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    backfill = sub.add_parser(
        "backfill-target-metadata",
        help="audit or backfill exact existing AI-primary Hub metadata and article dates",
    )
    backfill.add_argument("--manifest", type=Path, required=True)
    backfill.add_argument("--target", choices=("china", "overseas"), required=True)
    backfill.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    backfill.add_argument(
        "--apply", action="store_true", help="apply metadata-only updates after the default dry-run"
    )
    backfill.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    interpretations = sub.add_parser(
        "article-interpretations",
        help="generate bounded local article drafts and sync saved ready drafts",
    )
    mode = interpretations.add_mutually_exclusive_group()
    mode.add_argument(
        "--sync-only",
        action="store_true",
        help="retry target sync from saved ready drafts without calling a generator",
    )
    mode.add_argument(
        "--retry-id",
        help="retry one saved interpretation without changing its source identity or budget",
    )
    mode.add_argument(
        "--file-url",
        help="generate an interpretation for one current HTTPS source URL",
    )
    interpretations.add_argument(
        "--limit",
        type=int,
        default=3,
        help="maximum current drafts to sync (1-3)",
    )
    interpretations.add_argument(
        "--config", type=Path, default=Path("reports/local-automation-state/config.local.json")
    )
    interpretations.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (the default output format)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    global _ACTIVE_STATE_PATH
    args = build_parser().parse_args(argv)
    try:
        if args.command == "replay-catalog":
            config = _load_config(args.config.resolve())
            output = _replay_catalog(args.site, _load_state(_state_path(config)), args.run_id)
        elif args.command == "preflight":
            config = _load_config(args.config.resolve())
            output = preflight(config, remote=args.remote)
        elif args.command == "apply-hub-schema":
            config = _load_config(args.config.resolve())
            _ACTIVE_STATE_PATH = _state_path(config)
            with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
                hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
                output = apply_content_hub_schema(hub)
        elif args.command == "register-rights-entry":
            config = _load_config(args.config.resolve())
            # Membership is fixed only while this same lock protects a collection run.
            # Restrictions and withdrawal readback never wait on the run lock.
            with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
                ledger = _runtime_rights(config)
                ledger.register(json.loads(args.entry.read_text(encoding="utf-8-sig")))
                output = {"schema_version": 1, "registered": True}
        elif args.command in {"review-rights", "sync-rights"}:
            config = _load_config(args.config.resolve())
            ledger = _runtime_rights(config)
            if args.command == "sync-rights":
                output = {"schema_version": 1, "targets": _sync_rights(config, ledger)}
            else:
                entry = ledger.entry(args.url)
                if not entry or not re.fullmatch(r"[0-9a-f]{64}", args.sha256):
                    raise ValueError("an approved exact rights entry and SHA-256 are required")
                ledger.acquire(
                    args.url, "read_page" if entry["component"] == "article-page" else "fetch_file"
                )
                existing = content_hub_read_version(args.url, args.sha256, ledger.database_url)
                if not existing or existing.get("raw_sha256") != args.sha256:
                    raise ValueError("missing exact archived version")
                path = _local_cas_path(Path(config["data_root"]), args.sha256)
                raw = _verified_article_raw_bytes(
                    {"artifact_path": path, "raw_sha256": args.sha256}
                )
                record = ledger.inspect(args.url, raw, recheck=args.recheck)
                output = {key: record[key] for key in ("contract_version", "evidence")}
        elif args.command == "shadow-weekly-dates":
            from ai_actuarial.api.services.weekly_updates import shadow_weekly_dates
            from ai_actuarial.storage import Storage

            bindings = (
                json.loads(args.bindings.read_text(encoding="utf-8-sig")) if args.bindings else None
            )
            storage = Storage.open_existing()
            try:
                output = shadow_weekly_dates(storage, args.snapshot_id, bindings=bindings)
            finally:
                storage.close()
        elif args.command == "repair-original-derivative":
            from ai_actuarial.original_derivative_repair import repair_original_derivative

            config = _load_config(args.config.resolve())
            hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
            with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
                output = repair_original_derivative(
                    config,
                    hub,
                    args.candidate,
                    preview_path=args.apply_preview,
                    receipt_path=args.receipt,
                )
        elif args.command in {
            "backfill-dates",
            "sync-dates",
            "backfill-materials",
            "inventory-materials",
            "sync-materials",
            "read-material-original",
        }:
            config = _load_config(args.config.resolve())
            hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
            if args.command == "backfill-dates":
                from ai_actuarial.publication_date_hub import backfill_original_dates

                output = backfill_original_dates(
                    config["data_root"],
                    database_url=hub,
                    after=args.after_version,
                    limit=args.limit,
                    version_ids=args.version_id,
                    apply=args.apply,
                    expected_preview=(
                        json.loads(args.expect_preview.read_text(encoding="utf-8-sig"))
                        if args.expect_preview
                        else None
                    ),
                )
            elif args.command == "sync-dates":
                if args.pending_after_version < 0:
                    raise ValueError("pending-after-version must be nonnegative")
                output = {
                    "schema_version": 1,
                    "targets": _sync_original_dates(
                        config, hub, pending_after_version=args.pending_after_version
                    ),
                }
            elif args.command == "backfill-materials":
                proof = (
                    json.loads(args.evidence.read_text(encoding="utf-8-sig"))
                    if args.evidence
                    else None
                )
                output = backfill_materials(
                    config["data_root"],
                    database_url=hub,
                    after=args.after_version,
                    limit=args.limit,
                    evidence=proof,
                    apply=args.apply,
                    version_ids=args.version_id,
                    expected_preview=(
                        json.loads(args.expect_preview.read_text(encoding="utf-8-sig"))
                        if args.expect_preview
                        else None
                    ),
                )
            elif args.command == "inventory-materials":
                output = material_relationship_inventory(
                    database_url=hub,
                    after=args.after_version,
                    through=args.through_version,
                    limit=args.limit,
                )
            elif args.command == "sync-materials":
                output = {"schema_version": 1, "targets": _sync_report_materials(config, hub)}
            else:
                output = read_report_artifact(
                    config["data_root"], args.version_id, args.sha256, database_url=hub
                )
                if output is None:
                    raise RuntimeErrorSafe(
                        "Hub version and raw hash do not match an archived original"
                    )
                raw = output.pop("raw_bytes")
                if args.output_original and raw is not None:
                    with args.output_original.open("xb") as stream:
                        stream.write(raw)
                if args.output_markdown and output["markdown"] is not None:
                    with args.output_markdown.open("x", encoding="utf-8", newline="") as stream:
                        stream.write(output["markdown"])
                output["schema_version"] = 1
        elif args.command == "plan":
            config = _load_config(args.config.resolve())
            receipts = Path(
                args.receipts
                or config.get("receipts_root")
                or (Path(config["state_root"]) / "receipts")
            ).resolve()
            output = _load_flow_module().make_plan(
                dt.date.fromisoformat(args.date), _load_receipts(receipts)
            )
        elif args.command == "run-daily":
            config = _load_config(args.config.resolve())
            output = _daily_run(
                args.date,
                config,
                preview=args.preview,
                limit_reconcile=args.reconcile_limit,
                observe_only=args.observe_only,
            )
        elif args.command == "article-interpretations":
            output = _run_article_interpretations_command(args)
        elif args.command == "resume-daily-projection":
            day = dt.date.fromisoformat(args.date)
            config = _load_config(args.config.resolve())
            _ACTIVE_STATE_PATH = _state_path(config)
            with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
                state = _load_state(_ACTIVE_STATE_PATH)
                hub = _connection_url(Path(config["hub_connection_file"]).expanduser())
                record = content_hub_project_source_portal_daily(
                    portal_key=args.portal,
                    acquired_on=day,
                    data_root=config["data_root"],
                    database_url=hub,
                )
                key = f"{args.portal}|{day.isoformat()}"
                if record:
                    _queue_source_portal_update(
                        state.setdefault("pending_source_portal_publications", {}),
                        args.portal,
                        record,
                        hub=hub,
                    )
                    _atomic_json(_ACTIVE_STATE_PATH, state)
                    sync = _sync_source_portals(state, config, hub, only_key=key)
                else:
                    sync = {"status": "no_capture"}
                output = {
                    "schema_version": 1,
                    "portal_key": args.portal,
                    "acquired_on": day.isoformat(),
                    "projection": record,
                    "sync": sync,
                }
        elif args.command == "run-site":
            if not 1 <= args.article_limit <= MAX_ENRICHMENTS_PER_SITE_RUN:
                raise RuntimeErrorSafe(
                    f"--article-limit must be between 1 and {MAX_ENRICHMENTS_PER_SITE_RUN}"
                )
            maximum_requests = (
                MAX_SWISS_SITE_REQUESTS
                if args.site == "swiss-association-of-actuaries"
                else MAX_SITE_REQUESTS
            )
            if not 1 <= args.request_limit <= maximum_requests:
                raise RuntimeErrorSafe(
                    f"--request-limit for {args.site} must be between 1 and {maximum_requests}"
                )
            config = _load_config(args.config.resolve())
            state_path = _state_path(config)
            with (
                _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"),
                contextlib.ExitStack() as scratch,
            ):
                state = _load_state(state_path)
                hub = (
                    None
                    if args.observe_only
                    else _connection_url(Path(config["hub_connection_file"]).expanduser())
                )
                _ACTIVE_STATE_PATH = state_path
                if args.preview:
                    # Capture checkpoints must target scratch, including the catalog outbox.
                    preview_dir = scratch.enter_context(
                        tempfile.TemporaryDirectory(prefix="actuarial-collection-preview-")
                    )
                    _ACTIVE_STATE_PATH = Path(preview_dir) / state_path.name
                try:
                    output = _run_site(
                        args.site,
                        args.date,
                        config,
                        state,
                        hub,
                        preview=args.preview,
                        exact_url=args.exact_url,
                        article_limit=args.article_limit,
                        request_limit=args.request_limit,
                        source_page_url=args.source_page_url,
                        **({"observe_only": True} if args.observe_only else {}),
                    )
                    if not args.preview:
                        _atomic_json(state_path, state)
                finally:
                    _ACTIVE_STATE_PATH = state_path
        elif args.command == "cleanup-targets":
            config = _load_config(args.config.resolve())
            manifest = json.loads(args.manifest.resolve().read_text(encoding="utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema_version") != 1
                or not isinstance(manifest.get("records"), list)
            ):
                raise RuntimeErrorSafe("cleanup manifest must use schema_version 1 with records")
            output = _stream_target_cleanup(
                config,
                args.target,
                manifest["records"],
                dry_run=not args.apply,
            )
        elif args.command == "backfill-target-metadata":
            config = _load_config(args.config.resolve())
            manifest = json.loads(args.manifest.resolve().read_text(encoding="utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema_version") != 1
                or not isinstance(manifest.get("records"), list)
            ):
                raise RuntimeErrorSafe(
                    "metadata backfill manifest must use schema_version 1 with records"
                )
            output = _stream_target_metadata_backfill(
                config,
                args.target,
                manifest["records"],
                dry_run=not args.apply,
            )
        else:
            config = _load_config(args.config.resolve())
            _ACTIVE_STATE_PATH = _state_path(config)
            with _exclusive_lock(Path(config["state_root"]).resolve() / "runtime.lock"):
                state = _load_state(_ACTIVE_STATE_PATH)
                output = reconcile_backlog(
                    config,
                    state,
                    _connection_url(Path(config["hub_connection_file"]).expanduser()),
                    limit=args.limit,
                )
        print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=2))
        if args.command == "replay-catalog":
            return 3 if any(row["status"] == "pending" for row in output["scopes"]) else 0
        if args.command == "preflight":
            required = [
                key
                for key in output["checks"]
                if key.endswith(
                    ("_writable", "_found", "_current", "_capacity_clear", "_profiles_valid")
                )
                or key.startswith("all_active_")
            ]
            return 0 if required and all(output["checks"][key] for key in required) else 2
        if args.command == "article-interpretations":
            return {
                "complete": 0,
                "no_candidates": 0,
                "partial": 3,
                "busy": 3,
                "stopped": 3,
                "interrupted": 3,
                "failed": 2,
            }.get(str(output.get("status") or "failed"), 2)
        if args.command == "run-site":
            if args.preview:
                statuses = {
                    stage.get("status")
                    for stage in (output.get("stages") or {}).values()
                    if isinstance(stage, dict)
                }
                if "failed" in statuses:
                    return 2
                if "partial" in statuses:
                    return 3
                return 0
            return 0 if output.get("run_status") == "succeeded" else 2
        if args.command == "run-daily":
            failed = any(
                row.get("error") or row.get("run_status") not in (None, "succeeded")
                for row in output.get("runs", [])
            )
            backlog = output.get("backlog") or {}
            failed = failed or bool(backlog.get("error") or backlog.get("ready_errors"))
            return 2 if failed else 0
        if args.command in {"sync-dates", "sync-materials", "sync-rights"}:
            if any(row.get("error") for row in output["targets"].values()):
                return 2
            return (
                3
                if any(
                    row.get("pending")
                    or (args.command == "sync-materials" and row.get("conflicts"))
                    for row in output["targets"].values()
                )
                else 0
            )
        if args.command == "backfill-dates" and args.expect_preview:
            return (
                2 if any(entry["disposition"] == "conflict" for entry in output["versions"]) else 0
            )
        if args.command == "repair-original-derivative" and args.apply_preview:
            return (
                2
                if any(
                    entry.get("ready_status") != "succeeded" for entry in output["targets"].values()
                )
                else 0
            )
        if args.command == "resume-daily-projection":
            return 0 if output["sync"]["status"] in {"succeeded", "no_capture"} else 2
        if args.command == "cleanup-targets":
            return 2 if output.get("failures") or output.get("ready_status") == "failed" else 0
        if args.command == "backfill-target-metadata":
            return 2 if output.get("failures") else 0
        if args.command == "reconcile-targets":
            return 2 if output.get("ready_errors") or output.get("error") else 0
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"schema_version": 1, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
