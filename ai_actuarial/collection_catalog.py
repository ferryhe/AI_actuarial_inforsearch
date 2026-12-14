"""Observable catalog entries and their durable handoff to collection."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from lxml import html

from ai_actuarial.publication_dates import NEW_PUBLICATION_MAX_AGE_DAYS

MAIN = "//main | //*[@role='main'] | //*[@id='main-content']"
FILE_PATH = re.compile(r"\.(pdf|docx?|pptx?|xlsx?|txt|rtf)$", re.I)
TRANSLATION = re.compile(r"translat|simplified chinese|中文|译文|翻译|traduci|traduction", re.I)
PAGER_QUERY = {"p", "page", "paged", "offset", "start", "currentpage"}
PAGER_PATH = re.compile(r"/(?:page|pagina|seite)/\d+/?$", re.I)
VERSION_QUERY = {"version", "revision", "rev", "modified", "updated", "v"}


@dataclass(frozen=True)
class Scope:
    url: str
    entries: str
    container: str = MAIN
    format: str = "html"
    attachments: str = ""
    shared: bool = False
    title: str = ""
    source_url: str = ""
    page_window: int | None = None
    page_query_key: str | None = None


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def scope_key(scope: Scope) -> str:
    return _digest({key: value for key, value in asdict(scope).items() if value is not None})


def _normalized(value: str) -> str:
    return " ".join(value.split())


def _inside_navigation(element, container) -> bool:
    for parent in element.iterancestors():
        if parent is container:
            return False
        if parent.tag in {"nav", "header", "footer"}:
            return True
    return False


def _pagination_url(parent: str, candidate: str, page_query_key: str | None = None) -> bool:
    source = urlsplit(parent)
    target = urlsplit(candidate)
    if source.netloc != target.netloc:
        return False
    if PAGER_PATH.sub("/", source.path).rstrip("/") != PAGER_PATH.sub("/", target.path).rstrip("/"):
        return False
    source_query = dict(parse_qsl(source.query))
    target_query = dict(parse_qsl(target.query))
    pager = PAGER_QUERY | {page_query_key} if page_query_key else PAGER_QUERY
    return (
        {key: value for key, value in source_query.items() if key.casefold() not in pager}
        == {key: value for key, value in target_query.items() if key.casefold() not in pager}
    ) and (
        bool(PAGER_PATH.search(target.path))
        or any(key.casefold() in pager and value.isdigit() for key, value in target_query.items())
    )


def pagination_number(url: str, page_query_key: str | None = None) -> int:
    parts = urlsplit(url)
    for key, value in parse_qsl(parts.query):
        if (key.casefold() == page_query_key or key.casefold() in PAGER_QUERY) and value.isdigit():
            return max(1, int(value))
    if match := PAGER_PATH.search(parts.path):
        return int(match[0].rstrip("/").rsplit("/", 1)[-1])
    return 1


def preceding_pagination_url(
    url: str, present: set[int], page_query_key: str | None = None
) -> str | None:
    """Fill a declared numbered gap one request at a time."""
    parts = urlsplit(url)
    parts_query = parse_qsl(parts.query)
    numbered = next(
        (
            (key, int(value))
            for key, value in parts_query
            if (
                key.casefold() == page_query_key
                or key.casefold() in {"p", "page", "paged", "currentpage"}
            )
            and value.isdigit()
        ),
        None,
    )
    path_number = PAGER_PATH.search(parts.path)
    if numbered:
        key, number = numbered
    elif path_number:
        number = int(path_number[0].rstrip("/").rsplit("/", 1)[-1])
    else:
        return None
    missing = next((value for value in range(2, number) if value not in present), None)
    if missing is None:
        return None
    if numbered:
        return parts._replace(
            query=urlencode(
                [(name, str(missing) if name == key else value) for name, value in parts_query]
            )
        ).geturl()
    return parts._replace(path=re.sub(r"/\d+(?=/?$)", f"/{missing}", parts.path)).geturl()


def parse_catalog_page(
    scope: Scope,
    parent: str,
    raw: bytes,
    headers: dict[str, str],
    canonical: Callable[[str], str],
) -> tuple[list[dict[str, str]], list[str]]:
    approved_host = (urlsplit(scope.url).hostname or "").removeprefix("www.").lower()
    entries = re.compile(scope.entries, re.I)
    attachments = re.compile(scope.attachments, re.I) if scope.attachments else None
    titles: list[tuple[str, str, str, bool]] = []
    next_pages: list[str] = []
    link_base = parent

    if scope.format == "sitemap":
        root = ET.fromstring(raw)
        tag = root.tag.rsplit("}", 1)[-1]
        if tag not in {"urlset", "sitemapindex"}:
            raise ValueError("Expected an XML sitemap or sitemap index")
        for row in root:
            url = row.findtext("{*}loc") or ""
            if not url:
                continue
            if tag == "sitemapindex":
                if (urlsplit(url).hostname or "").removeprefix("www.").lower() == approved_host:
                    next_pages.append(canonical(url))
            else:
                titles.append((url, "", row.findtext("{*}lastmod") or "", False))
    elif scope.format == "wordpress":
        data = json.loads(raw)
        if not isinstance(data, list) or "x-wp-totalpages" not in headers:
            raise ValueError("Expected an enumerated WordPress catalog response")
        for item in data:
            if isinstance(item, dict) and item.get("link"):
                label = (item.get("title") or {}).get("rendered", "")
                titles.append(
                    (
                        item["link"],
                        html.fromstring(f"<span>{label}</span>").text_content(),
                        item.get("modified_gmt") or item.get("modified") or "",
                        False,
                    )
                )
        number = int(dict(parse_qsl(urlsplit(parent).query)).get("page", "1"))
        if number < int(headers["x-wp-totalpages"]):
            next_pages.append(re.sub(r"([?&]page=)\d+", rf"\g<1>{number + 1}", parent))
    else:
        doc = html.fromstring(raw)
        base_href = doc.xpath("string((//base[@href]/@href)[1])")
        if base_href:
            link_base = urljoin(parent, base_href)
        if "It is not a complete website" in doc.text_content() or "Wayback Machine Downloader" in (
            doc.text_content()
        ):
            raise ValueError("publisher entry is an incomplete archive demo")
        containers = doc.xpath(scope.container)
        if not containers:
            return [], []
        for container in containers:
            for a in container.xpath(".//a[@href]"):
                if _inside_navigation(a, container):
                    continue
                titles.append(
                    (
                        a.get("href"),
                        a.text_content(),
                        a.get("data-sha256")
                        or a.get("data-version")
                        or a.get("data-updated")
                        or "",
                        a.get("download") is not None
                        or (a.get("type") or "").partition(";")[0].strip().lower()
                        == "application/pdf",
                    )
                )
            for element in container.xpath(".//iframe[@src] | .//embed[@src] | .//object[@data]"):
                if _inside_navigation(element, container):
                    continue
                titles.append(
                    (
                        element.get("src") or element.get("data"),
                        element.get("title") or "",
                        "",
                        (element.get("type") or "").partition(";")[0].strip().lower()
                        == "application/pdf",
                    )
                )
        for a in doc.xpath("//a[@href] | //link[@href][@rel='next']"):
            rel = (a.get("rel") or "").casefold().split()
            candidate = urljoin(link_base, a.get("href"))
            if "next" in rel or _pagination_url(parent, candidate, scope.page_query_key):
                if _pagination_url(scope.url, candidate, scope.page_query_key):
                    number = pagination_number(candidate, scope.page_query_key)
                    if number > 1 and (scope.page_window is None or number <= scope.page_window):
                        next_pages.append(canonical(candidate))
    page_set = set(next_pages)
    found = {}
    for href, label, version, download in titles:
        if not href:
            continue
        resolved = urljoin(link_base, href)
        if urlsplit(resolved).scheme not in {"http", "https"}:
            continue
        url = canonical(resolved)
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or url in page_set or url in {parent, scope.url}:
            continue
        if scope.format == "html" and _pagination_url(scope.url, url, scope.page_query_key):
            continue
        same_source = (parsed.hostname or "").removeprefix("www.").lower() == approved_host
        attachment = bool(attachments and attachments.search(url))
        if not (attachment or same_source and entries.search(parsed.path)):
            continue
        kind = (
            "file"
            if download
            or FILE_PATH.search(parsed.path)
            or (attachment and parsed.path.endswith(".php"))
            else "page"
        )
        label = _normalized(label)
        if not label and kind == "page" and scope.format == "html":
            continue
        version = str(version or "")
        if not version:
            version = "&".join(
                f"{key}={value}"
                for key, value in parse_qsl(parsed.query)
                if key.casefold() in VERSION_QUERY
            )
        key = (url, label, version)
        found[key] = dict(url=url, title=label, kind=kind, version_hint=version, parent_url=parent)
    return [found[k] for k in sorted(found)], sorted(
        page_set - {parent, scope.url},
        key=lambda url: (pagination_number(url, scope.page_query_key), url),
    )


def compare_entries(
    before: list[dict[str, str]] | None,
    after: list[dict[str, str]],
    *,
    page_query_key: str | None = None,
) -> list[dict[str, str]]:
    if before is None:
        return []
    old_urls = {row["url"] for row in before}
    old_labels = {(row["url"], row["title"]) for row in before}
    old_parents = {(row["url"], row["parent_url"]) for row in before}
    current_parents = {(row["url"], row["parent_url"]) for row in after}
    vacated_pages = defaultdict(set)
    for url, parent in old_parents - current_parents:
        vacated_pages[url].add(parent)
    old_versions = {(row["url"], row["version_hint"]) for row in before if row["version_hint"]}
    changes = []
    for row in after:
        url, title, parent, version = (
            row[k] for k in ("url", "title", "parent_url", "version_hint")
        )
        types = []
        if url not in old_urls:
            types.append("new_url")
            old_urls.add(url)
            old_labels.add((url, title))
            old_parents.add((url, parent))
            if version:
                old_versions.add((url, version))
        else:
            if (url, title) not in old_labels:
                types.append("new_label")
                old_labels.add((url, title))
            if (url, parent) not in old_parents:
                moved_from = next(
                    (
                        old
                        for old in sorted(vacated_pages[url])
                        if _pagination_url(old, parent, page_query_key)
                        or _pagination_url(parent, old, page_query_key)
                    ),
                    None,
                )
                if moved_from is None:
                    types.append("new_parent")
                else:
                    vacated_pages[url].remove(moved_from)
                old_parents.add((url, parent))
            if version and (url, version) not in old_versions:
                types.append("version_clue")
                old_versions.add((url, version))
        for change in types:
            needs_review = change in {"new_label", "version_clue"} or bool(
                TRANSLATION.search(title)
            )
            changes.append(
                {
                    **row,
                    "change": change,
                    "candidate_state": "version_review" if needs_review else "candidate",
                }
            )
    return changes


def catalog_observed_source(row, pages):
    if row.get("cached_original") and not row.get("attribution_url"):
        for page in pages:
            if (
                row["cached_original"] == page.get("artifact_path")
                and row.get("version_hint") == page.get("sha256")
                and row.get("parent_url") != page["url"]
            ):
                return {**row, "attribution_url": row["parent_url"], "parent_url": page["url"]}
    return row


def catalog_difference(scope, previous, entries):
    before = (
        [catalog_observed_source(row, previous["pages"]) for row in previous["entries"]]
        if previous
        else None
    )
    return compare_entries(before, entries, page_query_key=scope.page_query_key)


def finish_scope(
    inventory: dict[str, Any],
    scope: Scope,
    run_id: str,
    observed_at: str,
    entries: list[dict[str, str]],
    pages: list[dict[str, Any]],
    *,
    staged_changes=None,
) -> dict[str, Any]:
    """Stage snapshot, differences and candidate consumption state in one atomic state update."""
    key = scope_key(scope)
    current = inventory.setdefault("scopes", {}).setdefault(key, {"snapshots": {}})
    snapshots = current["snapshots"]
    if run_id in snapshots:
        return snapshots[run_id]
    previous = current.get("baseline")
    changes = catalog_difference(scope, snapshots.get(previous), entries)
    snapshot = {
        "scope_id": key,
        "seed_url": scope.url,
        "run_id": run_id,
        "previous_run_id": previous,
        "observed_at": observed_at,
        "entries": entries,
        "pages": pages,
        "changes": changes,
    }
    stage_catalog_candidates(
        inventory, key, run_id, changes if previous else entries, staged_changes
    )
    snapshots[run_id] = snapshot
    current["baseline"] = run_id
    return snapshot


def stage_catalog_candidates(inventory, key, run_id, rows, staged_changes=None):
    candidates = inventory.setdefault("candidates", {})
    for row in rows:
        url = row["url"]
        is_translation = bool(TRANSLATION.search(row["title"]))
        source = {**row, "scope_id": key, "run_id": run_id}
        if is_translation:
            review_key = _digest([key, url, row["parent_url"], row["title"]])
            inventory.setdefault("translation_reviews", {}).setdefault(
                review_key,
                {
                    "review_id": review_key,
                    "status": "pending",
                    "verification": [
                        "independent_language_version",
                        "original_publication",
                        "site_intake",
                    ],
                    **source,
                },
            )
            if url not in candidates and row.get("change") in {"new_label", "new_parent"}:
                continue
        is_change = row.get("change") in {"new_url", "version_clue"} or (
            row.get("change") == "new_label" and not is_translation
        )
        lane = "changed" if is_change else "history"
        candidate = candidates.setdefault(
            url, {"lane": lane, "state": "queued", "generation": run_id, "sources": []}
        )
        signature = _digest([url, row["version_hint"], row.get("change"), row["title"]])
        already_staged = staged_changes is not None and signature in staged_changes
        if is_change and not already_staged:
            candidate["lane"] = lane
            candidate.update(state="queued", generation=run_id)
            candidate.pop("article_key", None)
            candidate.pop("primary_body", None)
            if staged_changes is not None:
                staged_changes.append(signature)
        if source not in candidate["sources"]:
            candidate["sources"].append(source)


def catalog_current_sources(inventory, observations=None):
    scopes = inventory.get("scopes", {})
    if observations is None:
        stopped = (
            inventory.get("pending", {}).keys() | inventory.get("shared_catalog_stops", {}).keys()
        )
        snapshots = (
            (key, scope.get("baseline")) for key, scope in scopes.items() if key not in stopped
        )
    else:
        snapshots = (
            (row["scope_id"], row["snapshot_id"])
            for row in observations
            if row["status"] == "complete"
        )
    sources = defaultdict(list)
    for scope_id, run_id in snapshots:
        snapshot = scopes[scope_id]["snapshots"].get(run_id, {})
        pages = snapshot.get("pages", [])
        content_types = {
            (page.get("artifact_path"), page.get("sha256")): page["content_type"]
            for page in pages
            if page.get("content_type") and page.get("artifact_path") and page.get("sha256")
        }
        for row in snapshot.get("entries", []):
            content_type = content_types.get((row.get("cached_original"), row.get("version_hint")))
            sources[row["url"]].append(
                {
                    **catalog_observed_source(row, pages),
                    **({"content_type": content_type} if content_type else {}),
                    "scope_id": scope_id,
                    "run_id": run_id,
                }
            )
    for url, rows in sources.items():
        hints = {
            row["version_hint"]
            for row in rows
            if row.get("version_hint") and not catalog_source_digest(row)
        }
        if len(hints) > 1:
            sources[url] = [row for row in rows if catalog_source_digest(row)]
    return sources


def catalog_source_digest(source):
    hint = source.get("version_hint")
    return hint if isinstance(hint, str) and re.fullmatch(r"[0-9a-f]{64}", hint) else None


def catalog_cached_original(sources):
    latest = {
        row.get("scope_id") or row["parent_url"]: row
        for row in sources
        if row.get("cached_original")
    }
    versions = {catalog_source_digest(row) for row in latest.values()}
    if len(versions) == 1 and None not in versions:
        return next(iter(latest.values()))
    return None


def catalog_intake_lane(lane, publication, day: date, *, attachment=False):
    """Classify scheduling from an original, keeping an uncertain first baseline historical."""
    if attachment:
        return "history"
    if publication.get("status") != "verified":
        return lane
    value = publication["value"]
    cutoff = (day - timedelta(days=NEW_PUBLICATION_MAX_AGE_DAYS)).isoformat()
    if value < cutoff[: len(value)]:
        return "history"
    if len(value) == 10 and value <= day.isoformat():
        return "changed"
    return lane


def catalog_candidates(inventory: dict[str, Any], current_sources=None) -> list[dict[str, Any]]:
    if current_sources is None:
        current_sources = catalog_current_sources(inventory)
    ready = []
    for url, item in inventory.get("candidates", {}).items():
        if item["state"] != "queued":
            continue
        evidence = [
            catalog_observed_source(
                row,
                inventory.get("scopes", {})
                .get(row.get("scope_id"), {})
                .get("snapshots", {})
                .get(row.get("run_id"), {})
                .get("pages", []),
            )
            for row in item["sources"]
        ]
        first = next(
            (row for row in reversed(evidence) if not TRANSLATION.search(row["title"])),
            evidence[-1],
        )
        if all(
            TRANSLATION.search(row["title"]) and row.get("change") in {"new_label", "new_parent"}
            for row in evidence
        ):
            continue
        current = current_sources.get(url, [])
        cached = catalog_cached_original(current)
        parent = cached or next(
            (
                row
                for row in reversed(current)
                if not row.get("cached_original") and not catalog_source_digest(row)
            ),
            None,
        )
        prior_discovery = None
        if parent is None:
            required = ("parent_url", "parent_sha256", "scope_id", "run_id")
            prior_discovery = next(
                (
                    {
                        field: row[field]
                        for field in (*required, "source_site", "attribution_url")
                        if field in row
                    }
                    for row in reversed(evidence)
                    if all(row.get(field) for field in required)
                    and re.fullmatch(r"[0-9a-f]{64}", row["parent_sha256"])
                ),
                None,
            )
        ready.append(
            {
                "url": url,
                "kind": "document" if first["kind"] == "file" else "page",
                "title": first["title"],
                "referrer": (parent or prior_discovery or {}).get("parent_url", url),
                "depth": 1,
                "attempts": item.get("attempts", 0),
                "discovery_metadata": {
                    "catalog_lane": item["lane"],
                    "catalog_generation": item.get("generation"),
                    **({"catalog_primary_body": True} if item.get("primary_body") else {}),
                    **(
                        {"catalog_version_check": True}
                        if any(row.get("change") == "version_clue" for row in evidence)
                        or TRANSLATION.search(first["title"])
                        else {}
                    ),
                    **({"catalog_prior_discovery": prior_discovery} if prior_discovery else {}),
                    **(
                        {
                            "catalog_scope_origin": {
                                "scope_id": parent["scope_id"],
                                "run_id": parent["run_id"],
                            },
                        }
                        if parent and parent.get("scope_id") and parent.get("run_id")
                        else {}
                    ),
                    **({"catalog_original": cached} if cached else {}),
                    **(
                        {
                            "date_hint": parent["date_hint"],
                            "date_hint_source_page_url": parent["parent_url"],
                        }
                        if parent and parent.get("date_hint")
                        else {}
                    ),
                },
            }
        )
    return sorted(ready, key=lambda row: row["discovery_metadata"]["catalog_lane"] != "changed")


def catalog_revalidation(inventory, current_sources, date_local):
    if inventory.get("catalog_revalidation_date") == date_local:
        return None
    candidates = inventory.get("candidates", {})
    after = inventory.get("catalog_revalidation_after", "")
    eligible = (
        url
        for url, rows in current_sources.items()
        if (item := candidates.get(url))
        and item["state"] == "captured"
        and item.get("article_key")
        and not catalog_cached_original(rows)
        and any(not row.get("cached_original") and not catalog_source_digest(row) for row in rows)
    )
    url = min(eligible, key=lambda value: (value <= after, value), default=None)
    if url is None:
        return None
    reread = {**candidates[url], "state": "queued", "lane": "history", "attempts": 0}
    work = catalog_candidates({**inventory, "candidates": {url: reread}}, current_sources)
    if not work:
        return None
    [candidate] = work
    candidate["discovery_metadata"].update(
        catalog_revalidation_date=date_local, catalog_version_check=True
    )
    return candidate
