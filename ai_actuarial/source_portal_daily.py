"""Bounded daily observations and factual bilingual prose, without source/model requests."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .source_portals import source_portal_for_observation

_GENERIC_MATERIAL_LABEL = re.compile(
    r"(?:download(?:\s+(?:(?:the|this|full|complete|entire|free|latest|current)\s+)*(?:paper|report|file|document|pdf|publication))?|click here|read more|view|下载(?:附件|文件)?|点击下载)",
    re.IGNORECASE,
)
_DAILY_BATCH_ITEMS = 32
_DAILY_EVIDENCE_BYTES = 512_000


def is_generic_material_label(title: str) -> bool:
    """Return whether a title is a generic action label rather than a material name."""
    return bool(_GENERIC_MATERIAL_LABEL.fullmatch(" ".join(str(title).split()).strip()))


def _valid_public_url(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2048 or value != value.strip():
        return False
    parsed = urlsplit(value)
    return bool(
        parsed.scheme in {"http", "https"}
        and parsed.hostname
        and not parsed.username
        and not parsed.password
    )


def validate_ai_discovery(discovery: dict[str, Any]) -> None:
    if (
        not isinstance(discovery, dict)
        or set(discovery) != {"materials", "partial"}
        or type(discovery["partial"]) is not bool
        or not isinstance(discovery["materials"], list)
    ):
        raise ValueError("source portal AI discovery has an invalid shape")
    urls = set()
    for material in discovery["materials"]:
        if (
            not isinstance(material, dict)
            or set(material) != {"url", "title"}
            or not _valid_public_url(material["url"])
            or not isinstance(material["title"], str)
            or not 1 <= len(material["title"]) <= 500
            or material["title"] != material["title"].strip()
            or material["url"] in urls
        ):
            raise ValueError("source portal AI material is invalid")
        urls.add(material["url"])
    _daily_evidence_bytes(discovery)


def validate_daily_evidence(evidence: dict[str, Any]) -> tuple[dt.datetime, dt.date, str]:
    return read_daily_evidence(evidence)[1:]


def validate_daily_run(evidence: dict[str, Any]) -> tuple[dt.datetime, dt.date]:
    """Validate a complete incoming run independently of its stored format."""
    _daily_evidence_bytes(evidence)
    return _validate_daily_run(evidence, batched=True)


def _daily_evidence_bytes(evidence: dict[str, Any]) -> bytes:
    encoded = json.dumps(
        evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if len(encoded) > _DAILY_EVIDENCE_BYTES:
        raise ValueError("daily evidence exceeds its byte limit")
    return encoded


def pack_daily_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Keep small runs in v1 and store longer runs as one ordered, atomic record."""
    observations, results = evidence["observations"], evidence["hub_results"]
    if (
        type(evidence.get("schema_version")) is not int
        or evidence["schema_version"] != 1
        or not isinstance(observations, list)
        or not isinstance(results, list)
    ):
        raise ValueError("daily evidence has an invalid shape")
    item_count = max(len(observations), len(results))
    if item_count <= _DAILY_BATCH_ITEMS:
        return evidence
    return {
        **{
            key: value
            for key, value in evidence.items()
            if key not in {"observations", "hub_results"}
        },
        "schema_version": 2,
        "observation_count": len(observations),
        "hub_result_count": len(results),
        "batches": [
            {
                "observations": observations[index : index + _DAILY_BATCH_ITEMS],
                "hub_results": results[index : index + _DAILY_BATCH_ITEMS],
            }
            for index in range(0, item_count, _DAILY_BATCH_ITEMS)
        ],
    }


def read_daily_evidence(
    stored: dict[str, Any],
) -> tuple[dict[str, Any], dt.datetime, dt.date, str]:
    """Verify stored bytes and restore the logical run before using either list."""
    encoded = _daily_evidence_bytes(stored)
    if not isinstance(stored, dict):
        raise ValueError("daily evidence has an invalid shape")
    evidence = stored
    batched = type(stored.get("schema_version")) is int and stored["schema_version"] == 2
    if batched:
        batches = stored.get("batches")
        if (
            not isinstance(batches, list)
            or len(batches) < 2
            or type(stored.get("observation_count")) is not int
            or type(stored.get("hub_result_count")) is not int
        ):
            raise ValueError("daily evidence has invalid batches")
        evidence = {
            key: value
            for key, value in stored.items()
            if key not in {"batches", "observation_count", "hub_result_count"}
        }
        evidence.update(schema_version=1, observations=[], hub_results=[])
        for batch in batches:
            if not isinstance(batch, dict) or set(batch) != {"observations", "hub_results"}:
                raise ValueError("daily evidence batch has an invalid shape")
            for key, items in batch.items():
                if not isinstance(items, list) or len(items) > _DAILY_BATCH_ITEMS:
                    raise ValueError("daily evidence batch exceeds its item limit")
                evidence[key].extend(items)
        if pack_daily_evidence(evidence) != stored:
            raise ValueError("daily evidence batches do not match the complete ordered run")
    captured_at, acquired_on = _validate_daily_run(evidence, batched=batched)
    return evidence, captured_at, acquired_on, hashlib.sha256(encoded).hexdigest()


def _validate_daily_run(evidence: dict[str, Any], *, batched: bool) -> tuple[dt.datetime, dt.date]:
    if not isinstance(evidence, dict) or set(evidence) != {
        "schema_version",
        "portal_key",
        "site_id",
        "run_id",
        "captured_at",
        "acquired_on",
        "observations",
        "hub_results",
        "limits",
    }:
        raise ValueError("daily evidence has an invalid shape")
    if (
        type(evidence["schema_version"]) is not int
        or evidence["schema_version"] != 1
        or not isinstance(evidence["run_id"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", evidence["run_id"])
        or not isinstance(evidence["portal_key"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", evidence["portal_key"])
        or not isinstance(evidence["site_id"], str)
    ):
        raise ValueError("daily evidence identity is invalid")
    captured_at = dt.datetime.fromisoformat(evidence["captured_at"].replace("Z", "+00:00"))
    acquired_on = dt.date.fromisoformat(evidence["acquired_on"])
    if (
        captured_at.tzinfo is None
        or acquired_on != captured_at.astimezone(ZoneInfo("America/New_York")).date()
    ):
        raise ValueError("daily evidence date does not match its acquisition")

    def validate_items(name: str, maximum: int | None) -> None:
        items = evidence[name]
        if not isinstance(items, list) or (maximum is not None and len(items) > maximum):
            raise ValueError("daily evidence exceeds its item limit")
        seen = set()
        for item in items:
            fields = (
                {"url", "raw_sha256", "source_page_url", "title", "kind"}
                if name == "observations"
                else {"url", "raw_sha256", "source_page_url", "content_version_id", "status"}
            )
            allowed_shapes = (
                (
                    fields,
                    fields | {"request_scope"},
                    fields | {"is_article"},
                    fields | {"request_scope", "is_article"},
                )
                if name == "observations"
                else (fields,)
            )
            if not isinstance(item, dict) or set(item) not in allowed_shapes:
                raise ValueError("daily evidence item has an invalid shape")
            if "request_scope" in item and (
                not isinstance(item["request_scope"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["request_scope"])
            ):
                raise ValueError("daily evidence request scope is invalid")
            for field in ("url", "source_page_url"):
                value = item[field]
                if field == "source_page_url" and value == "":
                    continue
                if not _valid_public_url(value):
                    raise ValueError("daily evidence URL is invalid")
            if not isinstance(item["raw_sha256"], str) or not re.fullmatch(
                r"[0-9a-f]{64}", item["raw_sha256"]
            ):
                raise ValueError("daily evidence SHA is invalid")
            if (
                source_portal_for_observation(
                    evidence["site_id"], item["url"], item["source_page_url"]
                )
                != evidence["portal_key"]
            ):
                raise ValueError("daily evidence belongs to another source portal")
            if name == "observations":
                if (
                    item["kind"] not in {"page", "file"}
                    or not isinstance(item["title"], str)
                    or len(item["title"]) > 500
                ):
                    raise ValueError("daily observation text is invalid")
                if "is_article" in item and (
                    type(item["is_article"]) is not bool or item["kind"] != "page"
                ):
                    raise ValueError("daily article observation is invalid")
            elif (
                item["status"] not in {"new", "existing"}
                or not isinstance(item["content_version_id"], str)
                or not re.fullmatch(r"[1-9][0-9]*", item["content_version_id"])
            ):
                raise ValueError("daily Hub result is invalid")
            identity = (
                item["url"],
                item["raw_sha256"],
                item.get("kind"),
                item.get("request_scope"),
            )
            if identity in seen:
                raise ValueError("daily evidence contains duplicate items")
            seen.add(identity)

    validate_items("observations", 60)
    validate_items("hub_results", None if batched else _DAILY_BATCH_ITEMS)
    if not evidence["observations"]:
        raise ValueError("daily digest requires a successful source observation")
    limits = evidence["limits"]
    if (
        not isinstance(limits, dict)
        or set(limits)
        != {
            "request_count",
            "request_limit",
            "budget_exhausted",
            "frontier_remaining",
            "source_error_count",
            "finished",
        }
        or any(
            type(limits[name]) is not int or limits[name] < 0
            for name in (
                "request_count",
                "request_limit",
                "frontier_remaining",
                "source_error_count",
            )
        )
        or not 1
        <= limits["request_limit"]
        <= (60 if evidence["site_id"] == "swiss-association-of-actuaries" else 30)
        or limits["request_count"] < 1
        or limits["request_count"] > limits["request_limit"]
        or any(type(limits[name]) is not bool for name in ("budget_exhausted", "finished"))
    ):
        raise ValueError("daily evidence request limits are invalid")
    return captured_at.astimezone(dt.timezone.utc), acquired_on


def _public_http_status(error: str) -> int | None:
    match = re.match(r"^(?:\w+: )?HTTP(?: Error)? ([45]\d{2})\b", error)
    return int(match[1]) if match else None


def public_scope_stop(scope: dict[str, Any]) -> dict[str, Any]:
    stop = {"url": scope.get("resume_url") or scope["url"], "reason": "pending"}
    error = scope.get("error") or ""
    if "incomplete archive demo" in error:
        stop["reason"] = "placeholder"
    elif error.startswith("RequestBudgetExceeded:"):
        stop["reason"] = "budget"
    elif status := _public_http_status(error):
        stop.update(reason="check_failed", http_status=status)
    return stop


def public_collection_stop(stop: dict[str, Any], *, budget_reached: bool) -> dict[str, Any]:
    error = stop.get("error")
    if error:
        public = {"url": stop["url"], "reason": "download_failed"}
        if status := _public_http_status(error):
            public["http_status"] = status
        return public
    return {"url": stop["url"], "reason": "budget" if budget_reached else "pending"}


def validate_catalog_projection(run: dict[str, Any], portal_keys: set[str]) -> None:
    """Validate the separate source-log projection without changing raw daily evidence v1."""
    if not isinstance(run, dict) or set(run) - {"target_intake_status"} != {
        "schema_version",
        "portal_key",
        "run_id",
        "date_local",
        "observed_at",
        "projected_at",
        "site_id",
        "baseline",
        "reason",
        "history_remaining",
        "history_cursor",
        "progress",
        "discoveries",
        "originals",
        "targets",
        "request_count",
        "request_limit",
        "stops",
    }:
        raise ValueError("invalid source catalog projection shape")
    if (
        type(run["schema_version"]) is not int
        or run["schema_version"] != 1
        or run["portal_key"] not in portal_keys
        or not re.fullmatch(r"[0-9a-f]{64}", run["run_id"])
        or run["baseline"] not in {"first", "changed", "unchanged", "partial", "not_recorded"}
        or run["reason"]
        not in {
            None,
            "pending",
            "placeholder",
            "budget",
            "readback",
            "observed",
            "empty",
            "unrecorded",
            "download_failed",
            "check_failed",
        }
        or any(
            type(run[key]) is not int or run[key] < 0 for key in ("request_count", "request_limit")
        )
        or run["request_count"] > run["request_limit"]
        or source_portal_for_observation(run["site_id"], "") is None
    ):
        raise ValueError("invalid source catalog projection identity or status")
    observed = dt.datetime.fromisoformat(run["observed_at"])
    projected = dt.datetime.fromisoformat(run["projected_at"])
    dt.date.fromisoformat(run["date_local"])
    if observed.tzinfo is None or projected.tzinfo is None or projected < observed:
        raise ValueError("invalid source catalog projection timestamp")
    if set(run["targets"]) != {"china", "overseas"}:
        raise ValueError("invalid source catalog target lists")
    if "target_intake_status" in run:
        statuses = run["target_intake_status"]
        if (
            not isinstance(statuses, dict)
            or set(statuses) != set(run["targets"])
            or any(
                value not in ("complete", "pending", "not_recorded") for value in statuses.values()
            )
        ):
            raise ValueError("invalid source catalog target intake status")
    for field, rows in (
        *((field, run[field]) for field in ("discoveries", "originals", "stops")),
        *(("target", rows) for rows in run["targets"].values()),
    ):
        if not isinstance(rows, list):
            raise ValueError(f"invalid source catalog {field} list")
        for row in rows:
            if field == "stops" and (
                set(row) - {"url", "reason", "http_status"}
                or row.get("reason")
                not in {None, "pending", "budget", "placeholder", "download_failed", "check_failed"}
                or (
                    "http_status" in row
                    and (
                        type(row["http_status"]) is not int
                        or not 400 <= row["http_status"] <= 599
                        or row.get("reason") not in {"download_failed", "check_failed"}
                    )
                )
            ):
                raise ValueError("invalid public collection stop reason")
            url = urlsplit(row["url"])
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
            ):
                raise ValueError(f"invalid source catalog {field} URL")
    if len(json.dumps(run, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 2_000_000:
        raise ValueError("source catalog projection exceeds its byte limit")


def daily_description(
    evidence: list[dict[str, Any]],
    previous: list[dict[str, Any]],
    *,
    ai_materials: set[tuple[str, str]],
) -> tuple[str | None, str | None]:
    zh, en, _ = daily_summary(evidence, previous, ai_materials=ai_materials)
    return zh, en


def daily_summary(
    evidence: list[dict[str, Any]],
    previous: list[dict[str, Any]],
    *,
    ai_materials: set[tuple[str, str]],
) -> tuple[str | None, str | None, dict[str, Any]]:
    previous_urls: set[str] = set()

    def run_sort_key(run: dict[str, Any]) -> tuple[dt.datetime, str]:
        return (
            dt.datetime.fromisoformat(run["captured_at"].replace("Z", "+00:00")),
            run["run_id"],
        )

    ordered_evidence = sorted(evidence, key=run_sort_key)
    for run in sorted(previous, key=run_sort_key):
        for item in run["observations"]:
            previous_urls.add(item["url"])
        previous_urls.update(item["url"] for item in run["hub_results"])
    known_urls = set(previous_urls)
    first_files: dict[str, tuple[dict[str, Any], str | None, bool]] = {}
    for run in ordered_evidence:
        hub = {(item["url"], item["raw_sha256"]): item["status"] for item in run["hub_results"]}
        material_pairs = {
            (item["url"], item["raw_sha256"])
            for item in run["observations"]
            if item["kind"] == "file" or item.get("is_article") is True
        }
        known_urls.update(
            item["url"]
            for item in run["hub_results"]
            if (item["url"], item["raw_sha256"]) not in material_pairs
        )
        for item in run["observations"]:
            if item["kind"] == "file" or item.get("is_article") is True:
                first_files.setdefault(
                    item["url"],
                    (
                        item,
                        hub.get((item["url"], item["raw_sha256"])),
                        item["url"] in known_urls,
                    ),
                )
                known_urls.add(item["url"])
        known_urls.update(item["url"] for item in run["hub_results"])
    materials = [
        {
            "url": item["url"],
            "title": (
                (
                    ""
                    if is_generic_material_label(item["title"])
                    else " ".join(item["title"].split())
                )
                or urlsplit(item["url"]).path.rstrip("/").rsplit("/", 1)[-1]
                or "untitled material"
            )[:500].rstrip(),
        }
        for item, status, previously_known in first_files.values()
        if (item["url"], item["raw_sha256"]) in ai_materials
        and not previously_known
        and status != "existing"
    ]
    materials.sort(key=lambda item: item["title"])
    partial = any(
        run["limits"]["source_error_count"] or not run["limits"]["finished"] for run in evidence
    )
    discovery = {"materials": materials, "partial": partial}
    if not materials and evidence[0]["portal_key"] == "soa-artificial-intelligence":
        return None, None, discovery
    if materials:
        zh = f"新发现{len(materials)}份AI资料"
        material_word = "material" if len(materials) == 1 else "materials"
        en = f"Found {len(materials)} new AI {material_word}"
        titles = [item["title"][:120] for item in materials]
        shown_titles = titles[:8]
        listing_zh = "、".join(f"「{title}」" for title in shown_titles)
        listing_en = "; ".join(f"“{title}”" for title in shown_titles)
        remaining = len(materials) - len(shown_titles)
        if remaining:
            listing_zh += f"，另有{remaining}份AI资料"
            listing_en += f" and {remaining} more"
        zh += "：" + listing_zh + "。"
        en += ": " + listing_en + "."
    else:
        zh = "未发现新的AI资料。"
        en = "No new AI materials were found."
    if partial:
        zh += " 部分内容暂时无法查看；本次汇报只包含已成功查看的内容。"
        en += " Some content could not be checked; this report covers only successful reads."
    return zh, en, discovery
