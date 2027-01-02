"""One-target, additive publisher for the local actuarial collection flow.

This module is deliberately self-contained so its source can be streamed to the
existing ``ai-api`` container without deploying or restarting that application.
It uses only the target's native Storage, KnowledgeBaseManager and TaskRuntime
contracts. Input and output are one JSON object per process on stdin/stdout.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

MAX_BATCH_ITEMS = 100
MAX_ARTICLE_BYTES = 40 * 1024 * 1024
MAX_INTERPRETATION_EVENT_BYTES = 512 * 1024
MAX_INTERPRETATION_STREAM_PROMPTS = 12
MAX_INTERPRETATION_SYNC_LIMIT = 3
_INTERPRETATION_SYNC_SCAN_CURSOR_KEY = "article-target-sync:v1:candidate-scan:china"
_TERMINAL_TASK_STATES = {"completed", "error", "stopped"}
_DATE_FACT_SEMANTICS = {
    "publication_date": "publication",
    "revision_date": "revision",
    "document_version_date": "document_version",
}
_DERIVATIVE_PENDING_PIPELINE = "local-original-derivative-pending"
_LIVE_MARKDOWN_SOURCE = "local-live-capture-v1"
_AICT_NAME_ALIASES = {
    "actuarial institute of chinese taipei": "Actuarial Institute Of Chinese Taibei (AICT)",
    "actuarial institute of chinese taipei (aict)": "Actuarial Institute Of Chinese Taibei (AICT)",
    "actuarial institute of chinese taipei (airc)": "Actuarial Institute Of Chinese Taibei (AICT)",
    "actuarial institute of the republic of china": "Actuarial Institute Of Chinese Taibei (AICT)",
    "actuarial institute of the republic of china (aict)": "Actuarial Institute Of Chinese Taibei (AICT)",
    "actuarial institute of the republic of china (airc)": "Actuarial Institute Of Chinese Taibei (AICT)",
}
_AICT_CHINESE_NAME_ALIASES = (
    "中华民国精算学会",
    "中華民國精算學會",
    "中华台北精算学会",
    "中華台北精算學會",
    "台湾精算学会",
    "台灣精算學會",
    "台湾精算师协会",
    "台灣精算師協會",
)
for _aict_chinese_alias in (*_AICT_CHINESE_NAME_ALIASES, "中华台北精算师协会"):
    _aict_compact_alias = "".join(_aict_chinese_alias.split()).casefold()
    for _aict_acronym in ("aict", "airc"):
        _AICT_NAME_ALIASES[f"{_aict_compact_alias} ({_aict_acronym})"] = "中华台北精算师协会"
        _AICT_NAME_ALIASES[f"{_aict_compact_alias}({_aict_acronym})"] = "中华台北精算师协会"
    _AICT_NAME_ALIASES[_aict_compact_alias] = "中华台北精算师协会"


def _normalize_aict_display_name(value: str) -> str:
    collapsed = " ".join(value.split()).translate(str.maketrans({"（": "(", "）": ")"}))
    normalized = collapsed.lower()
    if normalized in _AICT_NAME_ALIASES:
        return _AICT_NAME_ALIASES[normalized]
    compact = "".join(normalized.split())
    return _AICT_NAME_ALIASES.get(compact, value)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class _NativeTaskFailure(RuntimeError):
    diagnostic_evidence: list[str]

    def __init__(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "unknown")
        task_type = str(task.get("type") or "task")
        status = str(task.get("status") or "unknown")
        errors = task.get("errors") or []
        detail = "; ".join(str(error) for error in errors if str(error).strip())
        message = f"native {task_type} task ended with {status} (id={task_id})"
        if detail:
            message += f": {detail}"
        super().__init__(message)
        self.diagnostic_evidence = [_canonical_json(task)]


def _write_cas(data_root: Path, raw: bytes, digest: str) -> Path:
    if not raw or len(raw) > MAX_ARTICLE_BYTES or _hash(raw) != digest:
        raise ValueError("source bytes do not match the declared SHA-256 or size limit")
    relative = Path("cas") / "sha256" / digest[:2] / digest
    destination = (data_root / relative).resolve()
    root = data_root.resolve()
    if root not in destination.parents:
        raise ValueError("CAS path escapes the configured data root")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if _hash(destination.read_bytes()) != digest:
            raise ValueError("existing target CAS object conflicts with its digest")
        return destination
    fd, temporary_name = tempfile.mkstemp(prefix=".local-ingest-", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if _hash(temporary.read_bytes()) != digest:
            raise ValueError("target CAS write failed digest verification")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _verified_existing_blob(storage: Any, digest: str, expected_size: int) -> Path | None:
    record = storage.get_blob(digest)
    if not record or int(record.get("bytes") or -1) != expected_size:
        return None
    path = Path(str(record.get("canonical_path") or ""))
    try:
        if (
            path.is_file()
            and path.stat().st_size == expected_size
            and _hash(path.read_bytes()) == digest
        ):
            return path
    except OSError:
        return None
    return None


def _pending_ready_path(data_root: Path, target: str) -> Path:
    if target not in {"china", "overseas"}:
        raise ValueError("unknown pending Ready target")
    return data_root / "local_collection" / f"{target}-pending-ready.json"


def _publication_date_value(date_facts: dict[str, Any]) -> str | None:
    fact = date_facts.get("publication_date")
    if fact is None:
        return None
    if not isinstance(fact, dict):
        raise ValueError("publication_date fact must be an object or null")
    value = fact.get("value")
    precision = fact.get("precision")
    if (
        fact.get("semantic") != _DATE_FACT_SEMANTICS["publication_date"]
        or not isinstance(value, str)
        or precision not in {"year", "month", "day"}
        or len(value) != {"year": 4, "month": 7, "day": 10}[precision]
        or not isinstance(fact.get("evidence"), str)
        or not fact["evidence"].strip()
    ):
        raise ValueError("publication_date value, precision, semantic, or evidence is malformed")
    try:
        date.fromisoformat(
            value + ("-01-01" if precision == "year" else "-01" if precision == "month" else "")
        )
    except ValueError as exc:
        raise ValueError("publication_date is not a valid ISO calendar date") from exc
    return value


def _read_pending_ready(data_root: Path, target: str) -> dict[str, list[str]]:
    path = _pending_ready_path(data_root, target)
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "pending native Ready state is unreadable; refusing to lose target acknowledgements"
        ) from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("target") != target
    ):
        raise RuntimeError("pending native Ready state has an unsupported contract")
    pending = value.get("knowledge_bases")
    if not isinstance(pending, dict):
        raise RuntimeError("pending native Ready KB map is malformed")
    output: dict[str, list[str]] = {}
    for kb_id, urls in pending.items():
        if (
            not isinstance(kb_id, str)
            or not isinstance(urls, list)
            or any(not isinstance(url, str) for url in urls)
        ):
            raise RuntimeError("pending native Ready URL list is malformed")
        output[kb_id] = list(dict.fromkeys(urls))
    return output


def _write_pending_ready(data_root: Path, target: str, pending: dict[str, list[str]]) -> None:
    path = _pending_ready_path(data_root, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        _canonical_json({"schema_version": 1, "target": target, "knowledge_bases": pending}) + "\n"
    )
    temporary = path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _add_pending_ready(
    data_root: Path, target: str, kb_ids: list[str], urls: list[str]
) -> dict[str, list[str]]:
    pending = _read_pending_ready(data_root, target)
    for kb_id in kb_ids:
        current = pending.setdefault(kb_id, [])
        current.extend(url for url in urls if url not in current)
    _write_pending_ready(data_root, target, pending)
    return pending


def _clear_pending_ready(data_root: Path, target: str, kb_id: str, urls: list[str]) -> None:
    pending = _read_pending_ready(data_root, target)
    remaining = [url for url in pending.get(kb_id, []) if url not in set(urls)]
    if remaining:
        pending[kb_id] = remaining
    else:
        pending.pop(kb_id, None)
    _write_pending_ready(data_root, target, pending)


def _clear_pending_ready_for_kb(data_root: Path, kb_id: str, urls: list[str]) -> None:
    for target in ("china", "overseas"):
        if _pending_ready_path(data_root, target).exists():
            pending = _read_pending_ready(data_root, target)
            if kb_id in pending:
                _clear_pending_ready(data_root, target, kb_id, urls)


def _pending_cleanup_path(data_root: Path, target: str) -> Path:
    return data_root / "local_collection" / f"{target}-pending-cleanup-ready.json"


def _read_pending_cleanup(data_root: Path, target: str) -> list[str]:
    path = _pending_cleanup_path(data_root, target)
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("pending cleanup Ready state is unreadable") from exc
    pending = value.get("knowledge_bases") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("target") != target
        or not isinstance(pending, list)
        or any(not isinstance(kb_id, str) or not kb_id for kb_id in pending)
    ):
        raise RuntimeError("pending cleanup Ready state has an unsupported contract")
    return list(dict.fromkeys(pending))


def _write_pending_cleanup(data_root: Path, target: str, kb_ids: list[str]) -> None:
    path = _pending_cleanup_path(data_root, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                _canonical_json(
                    {
                        "schema_version": 1,
                        "target": target,
                        "knowledge_bases": list(dict.fromkeys(kb_ids)),
                    }
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _clear_pending_cleanup_kb(data_root: Path, target: str, kb_id: str) -> list[str]:
    pending = [item for item in _read_pending_cleanup(data_root, target) if item != kb_id]
    if pending:
        _write_pending_cleanup(data_root, target, pending)
    else:
        _pending_cleanup_path(data_root, target).unlink(missing_ok=True)
    return pending


def _pending_index_refresh_path(data_root: Path, target: str) -> Path:
    return data_root / "local_collection" / f"{target}-pending-index-refresh.json"


def _read_pending_index_refresh(data_root: Path, target: str) -> list[str]:
    path = _pending_index_refresh_path(data_root, target)
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("pending index refresh state is unreadable") from exc
    pending = value.get("knowledge_bases") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("target") != target
        or not isinstance(pending, list)
        or any(not isinstance(kb_id, str) or not kb_id for kb_id in pending)
    ):
        raise RuntimeError("pending index refresh state has an unsupported contract")
    return list(dict.fromkeys(pending))


def _write_pending_index_refresh(data_root: Path, target: str, kb_ids: list[str]) -> None:
    path = _pending_index_refresh_path(data_root, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                _canonical_json(
                    {
                        "schema_version": 1,
                        "target": target,
                        "knowledge_bases": list(dict.fromkeys(kb_ids)),
                    }
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _clear_pending_index_refresh_kb(data_root: Path, target: str, kb_id: str) -> list[str]:
    pending = [item for item in _read_pending_index_refresh(data_root, target) if item != kb_id]
    if pending:
        _write_pending_index_refresh(data_root, target, pending)
    else:
        _pending_index_refresh_path(data_root, target).unlink(missing_ok=True)
    return pending


def _normalize_item(
    item: dict[str, Any], target: str, approved_categories: list[str], *, derivative: bool = False
) -> dict[str, Any]:
    url = item.get("url")
    raw_sha = str(item.get("raw_sha256") or "")
    md_sha = str(item.get("markdown_sha256") or "")
    hub_md_sha = str(item.get("hub_markdown_sha256") or "")
    hub_md_sha_kind = str(item.get("hub_markdown_sha256_kind") or "")
    markdown = item.get("markdown")
    raw_b64 = item.get("raw_bytes_b64")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError("target item URL must be HTTP(S)")
    if len(raw_sha) != 64 or any(ch not in "0123456789abcdef" for ch in raw_sha):
        raise ValueError("target item raw SHA-256 is malformed")
    if len(md_sha) != 64 or any(ch not in "0123456789abcdef" for ch in md_sha):
        raise ValueError("target item Markdown SHA-256 is malformed")
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError("target item Markdown is empty")
    if _hash(markdown.encode("utf-8")) != md_sha:
        raise ValueError("target item Markdown digest mismatch")
    json_payload_sha = _hash(_canonical_json(markdown).encode("utf-8"))
    expected_hub_sha = {
        "raw_utf8": md_sha,
        "json_payload_utf8": json_payload_sha,
    }.get(hub_md_sha_kind)
    if (
        len(hub_md_sha) != 64
        or any(ch not in "0123456789abcdef" for ch in hub_md_sha)
        or expected_hub_sha is None
        or hub_md_sha != expected_hub_sha
    ):
        raise ValueError("target item Hub Markdown binding digest mismatch")
    raw = b""
    if not derivative:
        if not isinstance(raw_b64, str):
            raise ValueError("target item requires verified source bytes")
        try:
            raw = base64.b64decode(raw_b64, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ValueError("target item source bytes are not valid base64") from exc
        if not raw or len(raw) > MAX_ARTICLE_BYTES or _hash(raw) != raw_sha:
            raise ValueError("target item source bytes do not match their digest")
    packages = item.get("bilingual_metadata")
    if not isinstance(packages, dict) or set(packages) != {"zh", "en"}:
        raise ValueError("target item requires complete zh/en packages")
    for language in ("zh", "en"):
        package = packages[language]
        if not isinstance(package, dict) or any(
            not isinstance(package.get(field), str) or not package[field].strip()
            for field in ("title", "summary", "category")
        ):
            raise ValueError(f"target item has incomplete {language} metadata")
        keywords = package.get("keywords")
        if not isinstance(keywords, list) or not any(
            isinstance(value, str) and value.strip() for value in keywords
        ):
            raise ValueError(f"target item has incomplete {language} keywords")
    categories = item.get("categories")
    if not isinstance(categories, list) or not 1 <= len(categories) <= 4:
        raise ValueError("target item requires one to four canonical categories")
    keys = [entry.get("key") for entry in categories if isinstance(entry, dict)]
    source_primary_value = item.get("source_primary_category")
    source_primary_category = source_primary_value if isinstance(source_primary_value, str) else ""
    legacy_hub_annotation = item.get("legacy_hub_annotation") is True
    annotation = {
        key: item.get(key)
        for key in (
            "categories",
            "date_facts",
            "date_review_status",
            "date_review_reason",
            "date_review_unresolved",
        )
    }
    annotation_result_sha = _hash(_canonical_json(annotation).encode("utf-8"))
    source_signature = item.get("source_signature")
    if not isinstance(source_signature, str) or not re.fullmatch(r"[0-9a-f]{64}", source_signature):
        raise ValueError("target item Hub source signature is malformed")
    if item.get("result_sha256") != annotation_result_sha:
        raise ValueError("target item Hub annotation result digest mismatch")
    if (
        len(keys) != len(categories)
        or len(set(keys)) != len(keys)
        or keys[0] != "AI"
        or any(key not in approved_categories for key in keys)
        or source_primary_category != (keys[0] if keys else None)
        or any(
            not isinstance(entry.get("evidence"), list)
            or len(entry["evidence"]) > 3
            or (not entry["evidence"] and not (index == 0 and legacy_hub_annotation))
            or any(not isinstance(text, str) or not text.strip() for text in entry["evidence"])
            for index, entry in enumerate(categories)
        )
        or (not legacy_hub_annotation and any(not entry["evidence"] for entry in categories))
    ):
        raise ValueError("target item primary category must be AI and categories must be unique")
    if any(packages[lang].get("category") != keys[0] for lang in ("zh", "en")):
        raise ValueError(
            "target bilingual primary category does not match its ordered Hub categories"
        )
    if not isinstance(item.get("date_facts"), dict):
        raise ValueError("target item date facts must be an object")
    published_time = _publication_date_value(item["date_facts"])
    version_id = item.get("content_version_id")
    md_variant_id = item.get("markdown_text_variant_id")
    if (
        type(version_id) is not int
        or version_id < 1
        or type(md_variant_id) is not int
        or md_variant_id < 1
    ):
        raise ValueError("target item must carry its Hub version and Markdown variant IDs")
    if not legacy_hub_annotation:
        expected_signature = _hash(
            _canonical_json(
                {
                    "content_version_id": version_id,
                    "source_text_variant_id": md_variant_id,
                    "source_markdown_sha256": md_sha,
                    "source_primary_category": source_primary_category,
                }
            ).encode("utf-8")
        )
        if source_signature != expected_signature:
            raise ValueError("target item Hub source signature mismatch")
    source_site = item.get("source_site")
    if source_site is not None and (not isinstance(source_site, str) or not source_site.strip()):
        raise ValueError("target source-site provenance is malformed")
    if source_site is not None:
        source_site = _normalize_aict_display_name(source_site)
    serving_metadata = {
        # The serving catalog is an AI bucket. Keep each source primary
        # category and the ordered category evidence in hub_enrichment.
        "zh": {**packages["zh"], "category": "AI"},
        "en": {**packages["en"], "category": "AI"},
        "hub_enrichment": {
            "content_version_id": version_id,
            "markdown_text_variant_id": md_variant_id,
            "markdown_sha256": md_sha,
            "hub_markdown_sha256": hub_md_sha,
            "hub_markdown_sha256_kind": hub_md_sha_kind,
            "source_primary_category": source_primary_category,
            "ordered_categories": categories,
            "date_facts": item["date_facts"],
            "date_review_status": item.get("date_review_status"),
            "date_review_reason": item.get("date_review_reason"),
            "date_review_unresolved": item.get("date_review_unresolved") or [],
            "source_signature": item.get("source_signature"),
            "result_sha256": item.get("result_sha256"),
        },
    }
    fingerprint_input = {
        "content_version_id": version_id,
        "raw_sha256": raw_sha,
        "markdown_text_variant_id": md_variant_id,
        "markdown_sha256": md_sha,
        "hub_markdown_sha256": hub_md_sha,
        "hub_markdown_sha256_kind": hub_md_sha_kind,
        "source_site": source_site,
        "bilingual_metadata": packages,
        "categories": categories,
        "source_primary_category": source_primary_category,
        "date_facts": item["date_facts"],
        "date_review_status": item.get("date_review_status"),
        "date_review_reason": item.get("date_review_reason"),
        "date_review_unresolved": item.get("date_review_unresolved") or [],
        "source_signature": item.get("source_signature"),
        "result_sha256": item.get("result_sha256"),
    }
    if item.get("registry_version") is not None:
        fingerprint_input.update(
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
    if published_time is not None:
        fingerprint_input["published_time"] = published_time
    return {
        **item,
        "url": url,
        "raw_bytes": raw,
        "raw_sha256": raw_sha,
        "markdown_sha256": md_sha,
        "content_type": str(item.get("content_type") or "application/octet-stream"),
        "title": str(item.get("title") or packages["en"]["title"]).strip(),
        "source_site": source_site,
        "published_time": published_time,
        "bilingual_metadata": packages,
        "serving_metadata": serving_metadata,
        "metadata_fingerprint": _hash(_canonical_json(fingerprint_input).encode("utf-8")),
        "target_category": "AI",
        "target_summary": packages["en"]["summary"],
        "target_keywords": packages["en"]["keywords"],
        "target": target,
    }


def _existing_is_current(storage: Any, item: dict[str, Any], kb_ids: list[str]) -> bool:
    row = storage.get_file_with_catalog(item["url"])
    if not row or row.get("deleted_at") is not None:
        return False
    if row.get("sha256") != item["raw_sha256"] or row.get("markdown_content") != item["markdown"]:
        return False
    if (
        not item.get("requires_derivative_repair")
        and item.get("published_time") is not None
        and row.get("published_time") != item["published_time"]
    ):
        return False
    if item.get("source_site") is not None and row.get("source_site") != item["source_site"]:
        return False
    if item.get("registry_version") is not None and row.get("source_key") != item.get("source_key"):
        return False
    if item.get("registry_version") is not None and row.get("source_override_key") != item.get(
        "source_override_key"
    ):
        return False
    if row.get("category") != "AI" or row.get("catalog_status") != "ok":
        return False
    for kb_id in kb_ids:
        membership = storage._conn.execute(
            "SELECT 1 FROM rag_kb_files WHERE kb_id = ? AND file_url = ?",
            (kb_id, item["url"]),
        ).fetchone()
        if membership is None:
            return False
    metadata = row.get("bilingual_metadata") or {}
    enrichment = metadata.get("hub_enrichment") if isinstance(metadata, dict) else None
    if not isinstance(enrichment, dict):
        return False
    if enrichment.get("content_version_id") != item["content_version_id"]:
        return False
    if enrichment.get("markdown_text_variant_id") != item["markdown_text_variant_id"]:
        return False
    if enrichment.get("markdown_sha256") != item["markdown_sha256"]:
        return False
    if enrichment.get("hub_markdown_sha256") != item["hub_markdown_sha256"]:
        return False
    if enrichment.get("hub_markdown_sha256_kind") != item["hub_markdown_sha256_kind"]:
        return False
    if enrichment.get("ordered_categories") != item["categories"]:
        return False
    if enrichment.get("source_primary_category") != str(
        item.get("source_primary_category") or item["bilingual_metadata"]["en"]["category"]
    ):
        return False
    if enrichment.get("date_facts") != item["date_facts"]:
        return False
    for field in (
        "date_review_status",
        "date_review_reason",
        "source_signature",
        "result_sha256",
    ):
        if enrichment.get(field) != item.get(field):
            return False
    if enrichment.get("date_review_unresolved") != (item.get("date_review_unresolved") or []):
        return False
    for language in ("zh", "en"):
        saved_package = metadata.get(language)
        if not isinstance(saved_package, dict) or saved_package.get("category") != "AI":
            return False
    return True


def _existing_content_and_memberships_current(
    storage: Any, item: dict[str, Any], kb_ids: list[str]
) -> bool:
    row = storage.get_file_with_catalog(item["url"])
    if (
        not row
        or row.get("deleted_at") is not None
        or row.get("catalog_status") != "ok"
        or row.get("sha256") != item["raw_sha256"]
    ):
        return False
    if row.get("markdown_content") != item["markdown"]:
        return False
    for kb_id in kb_ids:
        membership = storage._conn.execute(
            "SELECT 1 FROM rag_kb_files WHERE kb_id = ? AND file_url = ?",
            (kb_id, item["url"]),
        ).fetchone()
        if membership is None:
            return False
    return True


def _derivative_bindings(storage, url):
    return {
        kb_id: {"chunk_set_id": set_id, "binding_mode": mode, "markdown_sha256": digest}
        for kb_id, set_id, mode, digest in storage._conn.execute(
            "SELECT b.kb_id,b.chunk_set_id,b.binding_mode,s.markdown_hash "
            "FROM kb_chunk_bindings b JOIN file_chunk_sets s USING (chunk_set_id) "
            "WHERE b.file_url=? ORDER BY b.kb_id,b.chunk_set_id",
            (url,),
        ).fetchall()
    }


def _derivative_snapshot(storage, identity):
    from ai_actuarial.api.services.files_write import _download_dir, resolve_local_original_path

    url, digest, version = (identity[key] for key in ("url", "raw_sha256", "content_version_id"))
    row = storage.get_file_with_catalog(url)
    metadata = (row or {}).get("bilingual_metadata") or {}
    enrichment = metadata.get("hub_enrichment") or {}
    if (
        not row
        or row["sha256"] != digest
        or row["deleted_at"]
        or not row["local_path"]
        or enrichment.get("content_version_id") != version
        or row.get("category") != "AI"
        or row.get("catalog_status") != "ok"
    ):
        raise ValueError("target does not have this active, Hub-bound AI original")
    original = resolve_local_original_path(
        row["local_path"], download_dir=_download_dir(data_root=storage.data_root)
    )
    if original.stat().st_size > MAX_ARTICLE_BYTES or _hash(original.read_bytes()) != digest:
        raise ValueError("target original does not match its archived SHA-256")
    markdown = row.get("markdown_content")
    markdown_sha = _hash(markdown.encode("utf-8")) if isinstance(markdown, str) else None
    if markdown_sha != enrichment.get("markdown_sha256") or not markdown_sha:
        raise ValueError("target Markdown no longer matches its Hub binding")
    pipeline = storage._conn.execute(
        "SELECT pipeline_version FROM catalog_items WHERE file_url=? AND sha256=?", (url, digest)
    ).fetchone()
    if not pipeline:
        raise ValueError("target catalog original binding no longer matches")
    if any(
        str(row.get(key) or "").casefold().startswith("manual")
        for key in ("markdown_source", "catalog_version")
    ) or str(pipeline[0] or "").casefold().startswith("manual"):
        raise ValueError("target contains a manual catalog or Markdown correction")
    anchors = {
        key: row.get(key)
        for key in (
            "url",
            "sha256",
            "title",
            "source_site",
            "source_key",
            "source_page_url",
            "bytes",
            "local_path",
            "original_filename",
            "first_seen",
            "published_time",
            "catalog_version",
        )
    }
    guarded = {
        **anchors,
        "markdown_sha256": markdown_sha,
        "bilingual_metadata": metadata,
        "summary": row.get("summary"),
        "keywords": row.get("keywords"),
    }
    return {
        "fingerprint": _hash(_canonical_json(guarded).encode("utf-8")),
        "file": {**anchors, "pipeline_version": pipeline[0]},
        "markdown_sha256": markdown_sha,
        "markdown_source": row.get("markdown_source"),
        "markdown_updated_at": row.get("markdown_updated_at"),
        "markdown_text_variant_id": enrichment.get("markdown_text_variant_id"),
        "annotation_result_sha256": enrichment.get("result_sha256"),
        "bilingual_metadata": metadata,
        "catalog_summary": row.get("summary"),
        "catalog_keywords": row.get("keywords"),
        "bindings": _derivative_bindings(storage, url),
        "ready_index_ids": dict(
            storage._conn.execute(
                "SELECT state.kb_id,state.index_version_id FROM kb_ready_index_state state "
                "JOIN rag_kb_files member ON member.kb_id=state.kb_id WHERE member.file_url=?",
                (url,),
            ).fetchall()
        ),
        "ready_slots": [
            {
                "kb_id": kb_id,
                "profile": profile,
                "active_publication_id": active,
                "previous_publication_id": previous,
            }
            for kb_id, profile, active, previous in storage._conn.execute(
                "SELECT slot.kb_id,slot.profile,slot.active_publication_id,slot.previous_publication_id "
                "FROM agentic_ready_slots slot JOIN rag_kb_files member ON member.kb_id=slot.kb_id "
                "WHERE member.file_url=? ORDER BY slot.kb_id,slot.profile",
                (url,),
            ).fetchall()
        ],
    }


def read_original_derivative(payload, *, storage_factory=None):
    from ai_actuarial.rights_site import require
    from ai_actuarial.storage import Storage

    target = payload["target"]
    if target not in {"china", "overseas"}:
        raise ValueError("unknown original-derivative target")
    with_storage = storage_factory or Storage.open_read_only
    storage = with_storage()
    try:
        identity = payload["identity"]
        for lang in ("zh", "en"):
            require(
                storage,
                [(identity["url"], identity["raw_sha256"])],
                ["send_text"],
                target="local-editor",
                language=lang,
                expected_site=target,
                expected_revision=payload.get("rights_revision"),
            )
        return {"target": target, "snapshot": _derivative_snapshot(storage, payload["identity"])}
    finally:
        storage.close()


def _derivative_metadata(before, old_packages, item):
    metadata = before["bilingual_metadata"]
    serving = item["serving_metadata"]
    updated = {
        **metadata,
        "hub_enrichment": {**metadata["hub_enrichment"], **serving["hub_enrichment"]},
    }
    for lang in ("zh", "en"):
        old = old_packages[lang]
        package = metadata[lang]
        changes = {
            key: serving[lang][key]
            for key in ("title", "summary", "keywords")
            if serving[lang][key] != old[key]
        }
        if any(package.get(key) != old[key] for key in changes):
            raise ValueError("target localized metadata differs from the reviewed source fields")
        updated[lang] = {**package, **changes}
    summary = before["catalog_summary"]
    if updated["en"]["summary"] != metadata["en"]["summary"]:
        if summary not in {None, "", old_packages["en"]["summary"]}:
            raise ValueError("target contains a separately edited catalog summary")
        summary = updated["en"]["summary"]
    return updated, summary


def _apply_original_derivative(runtime, storage, knowledge_bases, target, item, proof):
    from ai_actuarial.capacity import ensure_capacity
    from ai_actuarial.report_material_site import _preserve_replaced_chunk_versions
    from ai_actuarial.rights_site import require

    url = item["url"]
    before = proof["target_before"]
    if before["file"]["url"] != url or before["file"]["sha256"] != item["raw_sha256"]:
        raise ValueError("derivative preview does not name the selected target original")
    root = Path(runtime.data_root)
    indexes = list(knowledge_bases)
    articles = {(url, item["raw_sha256"])}
    markdown_sha = item["markdown_sha256"]
    previous_pipeline = before["file"]["pipeline_version"]

    def check_current():
        require(
            storage,
            [(url, item["raw_sha256"])],
            ["convert", "save"],
            expected_site=target,
            expected_revision=item.get("rights_revision"),
        )

    check_current()
    metadata, summary = _derivative_metadata(before, proof["hub_bilingual_before"], item)
    with storage.transaction(immediate=True):
        if item.get("registry_version") is not None:
            storage._conn.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(current_schema() || ':source_registry', 0))"
            )
        storage._lock_postgres_key("file", url)
        storage._lock_postgres_key("file-binding", url)
        _check_source_identity(storage, item)
        current = _derivative_snapshot(storage, item)
        pending = _read_pending_ready(root, target)
        if any(pending.values()):
            raise ValueError(
                "target has unrelated native Ready work; resume that work before this repair"
            )
        if any(
            not storage._conn.execute(
                "SELECT 1 FROM rag_kb_files WHERE kb_id=? AND file_url=?", (kb_id, url)
            ).fetchone()
            for kb_id in indexes
        ):
            raise ValueError("target must already have the exact original in each serving KB")
        if any(
            current["file"].get(key) != value
            for key, value in before["file"].items()
            if key != "pipeline_version"
        ):
            raise ValueError("target original metadata changed after derivative preview")
        applied = (
            current["markdown_sha256"] == markdown_sha
            and current["markdown_source"] == _LIVE_MARKDOWN_SOURCE
            and current["file"]["pipeline_version"]
            in {_DERIVATIVE_PENDING_PIPELINE, previous_pipeline}
            and current["markdown_text_variant_id"] == item["markdown_text_variant_id"]
            and current["bilingual_metadata"] == metadata
            and current["catalog_summary"] == summary
            and current["catalog_keywords"] == before["catalog_keywords"]
        )
        if not applied:
            if (
                current["fingerprint"] != before["fingerprint"]
                or current["markdown_source"] != before["markdown_source"]
                or current["file"]["pipeline_version"] != previous_pipeline
                or current["bindings"] != before["bindings"]
            ):
                raise ValueError("target Markdown, catalog, or KB binding changed after preview")
            ensure_capacity(path="/", operation="local_content_hub_original_derivative")
            check_current()
            _preserve_replaced_chunk_versions(storage, url, item["raw_sha256"])
            ok, reason = storage.update_file_markdown(url, item["markdown"], _LIVE_MARKDOWN_SOURCE)
            if not ok:
                raise RuntimeError(f"native Markdown update failed: {reason}")
            storage.upsert_catalog_item(
                {
                    "url": url,
                    "sha256": item["raw_sha256"],
                    "category": "AI",
                    "summary": summary,
                    "keywords": before["catalog_keywords"],
                    "bilingual_metadata": metadata,
                },
                pipeline_version=_DERIVATIVE_PENDING_PIPELINE,
                status="ok",
            )
    ready, errors = {}, {}
    for kb_id, kb in knowledge_bases.items():
        try:
            prior = before["bindings"].get(kb_id)
            current_binding = _derivative_bindings(storage, url).get(kb_id)
            bound = _derivative_binding_matches(current_binding, prior, markdown_sha)
            if not bound and current_binding != prior:
                raise ValueError("target has a different current KB binding after preview")
            ready[kb_id] = (
                _confirm_current_ready(storage, kb, articles, markdown_sha256=markdown_sha)
                if bound
                else None
            )
            if not ready[kb_id]:
                check_current()
                _refresh_ready(
                    runtime,
                    storage,
                    kb,
                    [] if bound else [url],
                    derivative={
                        "markdown_sha256": markdown_sha,
                        "bindings": before["bindings"],
                    },
                )
        except Exception as exc:
            errors[kb_id] = str(exc)
    with storage.transaction(immediate=True):
        storage._lock_postgres_key("file", url)
        storage._lock_postgres_key("file-binding", url)
        check_current()
        final = _derivative_snapshot(storage, item)
        if (
            final["markdown_sha256"] != markdown_sha
            or final["bilingual_metadata"] != metadata
            or final["markdown_source"] != _LIVE_MARKDOWN_SOURCE
            or final["file"]["pipeline_version"]
            not in {_DERIVATIVE_PENDING_PIPELINE, previous_pipeline}
        ):
            raise RuntimeError("target Markdown and metadata failed exact readback")
        for kb_id, kb in knowledge_bases.items():
            if kb_id in errors:
                continue
            if _derivative_binding_matches(
                final["bindings"].get(kb_id), before["bindings"].get(kb_id), markdown_sha
            ):
                ready[kb_id] = _confirm_current_ready(
                    storage, kb, articles, markdown_sha256=markdown_sha
                )
            else:
                ready[kb_id] = None
            if not ready[kb_id]:
                errors[kb_id] = (
                    "active Ready index does not confirm the repaired Markdown and binding mode"
                )
        if not errors and final["file"]["pipeline_version"] == _DERIVATIVE_PENDING_PIPELINE:
            storage._conn.execute(
                "UPDATE catalog_items SET pipeline_version=? "
                "WHERE file_url=? AND sha256=? AND pipeline_version=?",
                (previous_pipeline, url, item["raw_sha256"], _DERIVATIVE_PENDING_PIPELINE),
            )
            final["file"]["pipeline_version"] = previous_pipeline
    return {
        "schema_version": 1,
        "target": target,
        "failures": [],
        "acknowledgements": [
            {
                "url": url,
                "raw_sha256": item["raw_sha256"],
                "content_version_id": item["content_version_id"],
                "markdown_sha256": final["markdown_sha256"],
                "metadata_fingerprint": item["metadata_fingerprint"],
                "status": "already_current" if applied else "written",
            }
        ],
        "ready_status": "failed" if errors else "succeeded",
        "ready_error": errors or None,
        "ready": ready,
        "snapshot": final,
    }


def _derivative_binding_matches(current, before, markdown_sha):
    return bool(
        current
        and current["markdown_sha256"] == markdown_sha
        and current["binding_mode"] == (before or {}).get("binding_mode", "follow_latest")
    )


def _confirmed_source_projection(storage, item):
    if item.get("registry_version") is None:
        return None
    _check_source_identity(storage, item)
    from ai_actuarial.source_registry import resolve_source, source_override_key

    existing_override = source_override_key(
        storage._conn, url=item["url"], raw_sha256=item["raw_sha256"]
    )
    if existing_override != item["source_override_key"]:
        raise ValueError("source projection conflict; use exact correction before replay")
    if (
        item["source_override_key"] is None
        and resolve_source(
            storage._conn,
            url=item["url"],
            raw_source=item.get("source_site"),
            raw_sha256=item["raw_sha256"],
        )
        != item["source_key"]
    ):
        raise ValueError("automatic source key does not match current target aliases")
    receipt_id = None
    if existing_override is not None:
        evidence = storage._conn.execute(
            "SELECT p.correction_receipt_id,r.receipt_json FROM source_projection p "
            "LEFT JOIN source_correction_receipts r ON r.receipt_id=p.correction_receipt_id "
            "WHERE p.url=? AND p.raw_sha256=?",
            (item["url"], item["raw_sha256"]),
        ).fetchone()
        receipt_id, receipt = evidence if evidence else (None, None)
        if (
            not receipt_id
            or not receipt
            or receipt.get("overlay_state_version") != 2
            or receipt.get("receipt_id") != receipt_id
            or receipt.get("hub") is not False
            or receipt.get("apply") is not True
            or not any(
                row.get("url") == item["url"]
                and row.get("raw_sha256") == item["raw_sha256"]
                and row.get("status") == "applied"
                and row.get("new_override")
                == {
                    "exists": True,
                    "source_key": existing_override,
                    "correction_receipt_id": receipt_id,
                }
                for row in receipt.get("records", [])
            )
        ):
            raise ValueError("target exact source requires its confirmed correction receipt")
    return receipt_id


def _write_item(
    storage: Any, manager: Any, item: dict[str, Any], data_root: Path, kb_ids: list[str]
) -> tuple[dict[str, Any], bool]:
    if item.get("registry_version") is None:
        return _write_item_locked(storage, manager, item, data_root, kb_ids)
    with storage.transaction(immediate=True):
        storage._conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtextextended(current_schema() || ':source_registry', 0))"
        )
        storage._lock_postgres_key("file", item["url"])
        receipt_id = _confirmed_source_projection(storage, item)
        acknowledgement, needs_chunks = _write_item_locked(
            storage, manager, item, data_root, kb_ids
        )
        acknowledgement["source_correction_receipt_id"] = receipt_id
        return acknowledgement, needs_chunks


def _write_item_locked(
    storage: Any, manager: Any, item: dict[str, Any], data_root: Path, kb_ids: list[str]
) -> tuple[dict[str, Any], bool]:
    record_version = getattr(storage, "record_hub_file_version", None)
    if _existing_is_current(storage, item, kb_ids):
        existing = storage.get_file_with_catalog(item["url"])
        if record_version is not None:
            record_version(
                item["url"],
                item["content_version_id"],
                item["raw_sha256"],
                existing,
                received=False,
            )
        return (
            {
                "url": item["url"],
                "content_version_id": item["content_version_id"],
                "raw_sha256": item["raw_sha256"],
                "markdown_text_variant_id": item["markdown_text_variant_id"],
                "markdown_sha256": item["markdown_sha256"],
                "hub_markdown_sha256": item["hub_markdown_sha256"],
                "hub_markdown_sha256_kind": item["hub_markdown_sha256_kind"],
                "metadata_fingerprint": item["metadata_fingerprint"],
                "status": "already_current",
                "source_site": existing.get("source_site"),
                **_source_ack(item, existing),
                "first_seen": existing.get("first_seen"),
                "published_time_status": (
                    "verified_source_date"
                    if item.get("published_time") is not None
                    else (
                        "legacy_preserved_unverified"
                        if existing.get("published_time") is not None
                        else "unknown"
                    )
                ),
            },
            False,
        )

    if item.get("requires_derivative_repair"):
        raise ValueError("this original requires its preview-bound derivative repair")
    existing_before_write = storage.get_file_with_catalog(item["url"])
    needs_chunks = not _existing_content_and_memberships_current(storage, item, kb_ids)
    serving_metadata = item["serving_metadata"]
    prior_metadata = (
        existing_before_write.get("bilingual_metadata")
        if isinstance(existing_before_write, dict)
        else None
    )
    source_content_unchanged = bool(
        isinstance(existing_before_write, dict)
        and existing_before_write.get("sha256") == item["raw_sha256"]
        and existing_before_write.get("markdown_content") == item["markdown"]
    )
    if source_content_unchanged and isinstance(prior_metadata, dict):
        serving_metadata = {**prior_metadata, **serving_metadata}
        for language in ("zh", "en"):
            prior_package = prior_metadata.get(language)
            if isinstance(prior_package, dict):
                serving_metadata[language] = {
                    **item["serving_metadata"][language],
                    **prior_package,
                    "category": "AI",
                }
        serving_metadata["hub_enrichment"] = item["serving_metadata"]["hub_enrichment"]

    from ai_actuarial.capacity import ensure_capacity

    ensure_capacity(path="/", operation="local_content_hub_article_upsert")
    if not needs_chunks and existing_before_write:
        source_site = item.get("source_site") or existing_before_write.get("source_site")
        if source_site is not None:
            source_site = _normalize_aict_display_name(source_site)
        with storage.transaction(immediate=True):
            if record_version is not None:
                storage._lock_postgres_key("file", item["url"])
            before = storage._ready_data_builder_metadata_snapshot(item["url"])
            preserve_weekly_dates = getattr(storage, "preserve_legacy_weekly_dates", None)
            if preserve_weekly_dates and item.get("published_time") not in {
                None,
                existing_before_write.get("published_time"),
            }:
                preserve_weekly_dates(item["url"])
            storage._conn.execute(
                "UPDATE files SET published_time = COALESCE(?, published_time), source_site = ? "
                "WHERE url = ? AND sha256 = ?",
                (item.get("published_time"), source_site, item["url"], item["raw_sha256"]),
            )
            storage._mark_ready_data_builder_metadata_change(file_url=item["url"], before=before)
            storage.upsert_catalog_item(
                {
                    "url": item["url"],
                    "sha256": item["raw_sha256"],
                    "category": "AI",
                    "summary": existing_before_write.get("summary") or "",
                    "keywords": existing_before_write.get("keywords") or [],
                    "bilingual_metadata": serving_metadata,
                },
                pipeline_version="content-hub-live-v1",
                status="ok",
            )
            _update_catalog_source_site(storage, item["url"], source_site)
            row = storage.get_file_with_catalog(item["url"])
            if not row or row.get("sha256") != item["raw_sha256"]:
                raise RuntimeError("metadata-only target update failed exact URL/raw-SHA readback")
            if not _existing_is_current(storage, item, kb_ids):
                raise RuntimeError("metadata-only target update failed Hub metadata/date readback")
            if record_version is not None:
                record_version(
                    item["url"],
                    item["content_version_id"],
                    item["raw_sha256"],
                    existing_before_write,
                    received=False,
                )
        return (
            {
                "url": item["url"],
                "content_version_id": item["content_version_id"],
                "raw_sha256": item["raw_sha256"],
                "markdown_text_variant_id": item["markdown_text_variant_id"],
                "markdown_sha256": item["markdown_sha256"],
                "hub_markdown_sha256": item["hub_markdown_sha256"],
                "hub_markdown_sha256_kind": item["hub_markdown_sha256_kind"],
                "metadata_fingerprint": item["metadata_fingerprint"],
                "status": "written",
                "source_site": row.get("source_site"),
                **_source_ack(item, row),
                "first_seen": row.get("first_seen"),
                "metadata_only": True,
                "published_time_status": (
                    "verified_source_date"
                    if item.get("published_time") is not None
                    else (
                        "legacy_preserved_unverified"
                        if row.get("published_time") is not None
                        else "unknown"
                    )
                ),
            },
            False,
        )
    local_path = _verified_existing_blob(storage, item["raw_sha256"], len(item["raw_bytes"]))
    if local_path is None:
        local_path = _write_cas(data_root, item["raw_bytes"], item["raw_sha256"])
    # Keep old deployed Storage signatures compatible. The outer transaction
    # ensures the narrowly scoped reactivation joins the native upserts.
    with storage.transaction(immediate=True):
        storage.upsert_blob(
            item["raw_sha256"], str(local_path), len(item["raw_bytes"]), item["content_type"]
        )
        if record_version is not None:
            storage._lock_postgres_key("file", item["url"])
        existing = storage.get_file_with_catalog(item["url"])
        source_site = item.get("source_site")
        if source_site is None and existing:
            source_site = existing.get("source_site")
        if source_site is not None:
            source_site = _normalize_aict_display_name(source_site)
        effective_published_time = item.get("published_time")
        if effective_published_time is None and existing:
            effective_published_time = existing.get("published_time")
        storage.upsert_file(
            item["url"],
            item["raw_sha256"],
            item["title"],
            source_site,
            item.get("source_page_url"),
            item.get("original_filename") or Path(item["url"].split("?")[0]).name,
            str(local_path),
            len(item["raw_bytes"]),
            item["content_type"],
            item.get("last_modified"),
            item.get("etag"),
            effective_published_time,
            content_kind="file",
        )
        # The old ef906bd upsert_file preserves deleted_at. Only the selected
        # exact URL is reactivated; unrelated retired files remain untouched.
        storage._conn.execute("UPDATE files SET deleted_at = NULL WHERE url = ?", (item["url"],))
        ok, reason = storage.update_file_markdown(
            item["url"], item["markdown"], _LIVE_MARKDOWN_SOURCE
        )
        if not ok:
            raise RuntimeError(f"native Markdown upsert failed: {reason}")
        storage.upsert_catalog_item(
            {
                "url": item["url"],
                "sha256": item["raw_sha256"],
                "title": item["title"],
                "category": "AI",
                "summary": item["target_summary"],
                "keywords": item["target_keywords"],
                "bilingual_metadata": serving_metadata,
            },
            pipeline_version="content-hub-live-v1",
            status="ok",
        )
        _update_catalog_source_site(storage, item["url"], source_site)
        if record_version is not None:
            record_version(item["url"], item["content_version_id"], item["raw_sha256"], existing)
        memberships = {kb_id: manager.add_files_to_kb(kb_id, [item["url"]]) for kb_id in kb_ids}

    row = storage.get_file_with_catalog(item["url"])
    if (
        not row
        or row.get("deleted_at") is not None
        or row.get("sha256") != item["raw_sha256"]
        or row.get("source_site") != source_site
    ):
        raise RuntimeError("target file readback failed URL/raw SHA/reactivation check")
    if row.get("markdown_content") != item["markdown"]:
        raise RuntimeError("target Markdown exact readback failed")
    if row.get("category") != "AI" or row.get("catalog_status") != "ok":
        raise RuntimeError("target AI catalog selector readback failed")
    if not _existing_is_current(storage, item, kb_ids):
        raise RuntimeError("target bilingual enrichment/version fingerprint readback failed")
    return (
        {
            "url": item["url"],
            "content_version_id": item["content_version_id"],
            "raw_sha256": item["raw_sha256"],
            "markdown_text_variant_id": item["markdown_text_variant_id"],
            "markdown_sha256": item["markdown_sha256"],
            "hub_markdown_sha256": item["hub_markdown_sha256"],
            "hub_markdown_sha256_kind": item["hub_markdown_sha256_kind"],
            "metadata_fingerprint": item["metadata_fingerprint"],
            "status": "written",
            "original_written": not existing or existing["sha256"] != item["raw_sha256"],
            "source_site": row.get("source_site"),
            **_source_ack(item, row),
            "published_time_status": (
                "verified_source_date"
                if item.get("published_time") is not None
                else (
                    "legacy_preserved_unverified"
                    if row.get("published_time") is not None
                    else "unknown"
                )
            ),
            "kb_memberships": {
                kb_id: {
                    "added_count": int(value.get("added_count") or 0),
                    "skipped_count": int(value.get("skipped_count") or 0),
                }
                for kb_id, value in memberships.items()
            },
            "first_seen": row.get("first_seen"),
        },
        needs_chunks,
    )


def _wait_task(runtime: Any, task_id: str, *, timeout_seconds: int = 21600) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        status = runtime._pipeline_task_status(task_id)
        if status in _TERMINAL_TASK_STATES:
            result = dict(runtime._pipeline_task_result(task_id) or {})
            if status != "completed":
                result["id"] = str(result.get("id") or task_id)
                result["type"] = str(result.get("type") or "task")
                result["status"] = str(status)
                diagnostic = {
                    key: result[key]
                    for key in ("id", "type", "status", "errors", "error_details", "log_file")
                    if key in result
                }
                raise _NativeTaskFailure(diagnostic)
            return result
        if status is None:
            raise RuntimeError("native task disappeared before completion")
        time.sleep(1)
    raise TimeoutError("native task did not finish before the bounded wait expired")


def _refresh_ready(
    runtime: Any, storage: Any, kb: Any, file_urls: list[str], *, derivative: dict | None = None
) -> dict[str, Any]:
    from ai_actuarial.rag.kb_index import resolve_kb_bound_chunks

    # Reuse the configured chunk profile, chunk sets and server embedding identity.
    if file_urls:
        chunk_task_id = runtime.start_background_task(
            "chunk_generation",
            {
                "profile_id": str(kb.chunk_profile_id),
                "files": [
                    {
                        "file_url": url,
                        "markdown_hash": (
                            derivative["markdown_sha256"]
                            if derivative
                            else _hash(
                                str(storage.get_file_with_catalog(url)["markdown_content"]).encode(
                                    "utf-8"
                                )
                            )
                        ),
                    }
                    for url in file_urls
                ],
            },
            task_name=f"Local ingest chunks: {kb.kb_id}",
        )
        chunk_result = _wait_task(runtime, chunk_task_id)
        chunk_result_data = chunk_result.get("result")
        chunk_sets = (
            chunk_result_data.get("chunk_sets") if isinstance(chunk_result_data, dict) else None
        )
        if not isinstance(chunk_sets, list):
            raise RuntimeError("native chunk task returned a malformed chunk-set result")
        expected_urls = set(file_urls)
        returned_urls = [
            row.get("file_url") if isinstance(row, dict) else None for row in chunk_sets
        ]
        if (
            len(chunk_sets) != len(expected_urls)
            or any(not isinstance(url, str) or not url for url in returned_urls)
            or set(returned_urls) != expected_urls
        ):
            raise RuntimeError(
                "native chunk task did not return exactly one current chunk set per changed article"
            )
        profile_id = str(kb.chunk_profile_id or "")
        if not profile_id or any(row.get("profile_id") != profile_id for row in chunk_sets):
            raise RuntimeError("native chunk task returned a chunk set for a different KB profile")
        chunk_set_ids = [row.get("chunk_set_id") for row in chunk_sets]
        if any(
            not isinstance(chunk_set_id, str) or not chunk_set_id.strip()
            for chunk_set_id in chunk_set_ids
        ) or len(set(chunk_set_ids)) != len(chunk_set_ids):
            raise RuntimeError("native chunk task did not return distinct nonblank chunk-set IDs")
        embed_id = runtime.start_background_task(
            "embedding_generation",
            {
                "chunk_set_ids": chunk_set_ids,
                "embedding_identity_key": str(kb.embedding_identity_key),
            },
            task_name=f"Local ingest embeddings: {kb.kb_id}",
        )
        _wait_task(runtime, embed_id)
        for row in chunk_sets:
            mode = "follow_latest"
            file_url = str(row["file_url"])
            if derivative:
                with storage.transaction(immediate=True):
                    storage._lock_postgres_key("file", file_url)
                    storage._lock_postgres_key("file-binding", file_url)
                    current = _derivative_bindings(storage, file_url).get(kb.kb_id)
                    previous = derivative["bindings"].get(kb.kb_id)
                    if current != previous:
                        raise ValueError("target chunk binding changed after derivative preview")
                    current_markdown = storage.get_file_with_catalog(file_url)["markdown_content"]
                    if (
                        _hash((current_markdown or "").encode("utf-8"))
                        != derivative["markdown_sha256"]
                    ):
                        raise ValueError("target Markdown changed before derivative chunk binding")
                    if previous:
                        mode = previous["binding_mode"]
                    result = storage.bind_chunk_set_to_kb(
                        kb_id=kb.kb_id,
                        file_url=file_url,
                        chunk_set_id=str(row["chunk_set_id"]),
                        bound_by="local-actuarial-flow",
                        binding_mode=mode,
                    )
            else:
                result = storage.bind_chunk_set_to_kb(
                    kb_id=kb.kb_id,
                    file_url=file_url,
                    chunk_set_id=str(row["chunk_set_id"]),
                    bound_by="local-actuarial-flow",
                    binding_mode=mode,
                )
            if result.get("kb_id") != kb.kb_id or result.get("file_url") != row["file_url"]:
                raise RuntimeError("native KB chunk binding was not confirmed")
            if (
                result.get("chunk_set_id") != row.get("chunk_set_id")
                or result.get("binding_mode") != mode
            ):
                raise RuntimeError("native KB chunk binding readback does not match the source set")
        # Once every requested URL is bound to its native, profile-specific
        # chunk set, a Ready-only retry can safely rebuild the full index
        # without repeating chunk or embedding work.
        if derivative is None:
            _clear_pending_ready_for_kb(Path(runtime.data_root), kb.kb_id, file_urls)

    snapshot = resolve_kb_bound_chunks(storage, kb.kb_id)
    if not snapshot.get("binding_snapshot_fingerprint"):
        raise RuntimeError("full AI KB binding snapshot is unavailable")
    index_payload = {
        "contract_version": 1,
        "kb_id": kb.kb_id,
        "expected_binding_snapshot_fingerprint": snapshot["binding_snapshot_fingerprint"],
        "embedding_identity_key": str(kb.embedding_identity_key),
        "force_rebuild": False,
    }
    index_id = runtime.start_background_task(
        "rag_indexing", index_payload, task_name=f"Local ingest full index: {kb.kb_id}"
    )
    index_task = _wait_task(runtime, index_id)
    index_result = index_task.get("result")
    if not isinstance(index_result, dict) or not index_result.get("index_version_id"):
        raise RuntimeError("native full KB index returned no index version")
    ready_id = str(index_task.get("ready_data_task_id") or "")
    if not ready_id:
        raise RuntimeError("native TaskRuntime did not launch the configured Ready task")
    ready_task = _wait_task(runtime, ready_id)
    ready_result = ready_task.get("result") or {}
    if ready_result.get("publish_status") != "published":
        raise RuntimeError("native Ready Data build did not publish the active Ready version")
    return {
        "index_task_id": index_id,
        "index_version_id": str(index_result["index_version_id"]),
        "ready_task_id": ready_id,
        "ready_result": ready_result,
        "binding_snapshot_fingerprint": snapshot["binding_snapshot_fingerprint"],
    }


def _confirm_current_ready(
    storage: Any, kb: Any, articles: set[tuple[str, str]], *, markdown_sha256: str | None = None
) -> dict[str, Any] | None:
    from ai_actuarial.agentic_rag.ready_data_builder import validate
    from ai_actuarial.agentic_rag.ready_data_tools import _read_jsonl
    from ai_actuarial.api.services.rag_admin import (
        _ready_data_root,
        _validate_recorded_ready_publication,
    )

    profile = kb.manifest_profile
    with storage.transaction(read_snapshot=True):
        active = storage.get_agentic_ready_publication_state(kb_id=kb.kb_id, profile=profile).get(
            "active_publication"
        )
        if not active or active["status"] != "active" or not active["index_version_id"]:
            return None
        source = storage.get_agentic_ready_source_state(kb_id=kb.kb_id, profile=profile)
        if (
            source["state"] != "fresh"
            or source["evaluated_source_version_kind"] != active["source_version_kind"]
            or source["evaluated_source_version_id"] != active["source_version_id"]
        ):
            return None
        index_id = active["index_version_id"]
        urls = sorted({url for url, _ in articles})
        placeholders = ", ".join("?" for _ in urls)
        rows = storage._conn.execute(
            f"""
            SELECT DISTINCT sets.file_url, files.sha256, sets.markdown_hash
            FROM kb_ready_index_state ready
            JOIN kb_index_versions version ON version.index_version_id = ready.index_version_id
            JOIN kb_index_items items ON items.index_version_id = ready.index_version_id
            JOIN global_chunks chunks ON chunks.chunk_id = items.chunk_id
            JOIN file_chunk_sets sets ON sets.chunk_set_id = chunks.chunk_set_id
            JOIN rag_kb_files members ON members.kb_id = ready.kb_id
                AND members.file_url = sets.file_url
            JOIN files ON files.url = sets.file_url
            WHERE ready.kb_id = ? AND ready.index_version_id = ?
              AND version.status = 'ready' AND files.deleted_at IS NULL
              AND sets.file_url IN ({placeholders})
            """,
            (kb.kb_id, index_id, *urls),
        ).fetchall()
        if {(row[0], row[1]) for row in rows} != articles:
            return None
        if markdown_sha256 and any(row[2] != markdown_sha256 for row in rows):
            return None
    validation = _validate_recorded_ready_publication(
        active, validator=validate, allowed_output_root=str(_ready_data_root().resolve())
    )
    if not validation["valid"] or "doc_catalog.jsonl" not in active["artifact_files"]:
        return None
    catalog_urls = {
        row.get("file_url")
        for row in _read_jsonl(Path(active["output_dir"]) / "doc_catalog.jsonl")
        if isinstance(row.get("rag_chunk_count"), int) and row["rag_chunk_count"] > 0
    }
    if not catalog_urls.issuperset(urls):
        return None
    return {"index_version_id": index_id, "publication_id": active["publication_id"]}


def _confirm_target_ready(
    storage: Any, knowledge_bases: dict[str, Any], articles: set[tuple[str, str]]
) -> dict[str, Any]:
    confirmed = {}
    with storage.transaction(read_snapshot=True):
        for kb_id, kb in knowledge_bases.items():
            proof = _confirm_current_ready(storage, kb, articles)
            if proof is not None:
                confirmed[kb_id] = proof
    return confirmed


def _target_knowledge_bases(manager: Any, target: str) -> dict[str, Any]:
    expected_ids = ("ai", "all") if target == "china" else ("ai",)
    output = {}
    expected_dimension = 1024 if target == "china" else 3072
    for kb_id in expected_ids:
        kb = manager.get_kb(kb_id)
        if not kb or str(kb.kb_id) != kb_id:
            raise RuntimeError(f"existing {target} {kb_id} knowledge base was not found")
        if (
            int(kb.embedding_dimension or 0) != expected_dimension
            or not str(kb.embedding_identity_key or "").strip()
        ):
            raise RuntimeError(
                f"existing {target} {kb_id} embedding profile does not match its approved dimension/identity"
            )
        output[kb_id] = kb
    return output


def _read_target_profiles(runtime: Any, target: str) -> dict[str, dict[str, Any]]:
    """Read the existing serving KB profiles without Storage or schema migration."""
    from ai_actuarial.postgres import PostgresConnection

    config = runtime._load_site_config()
    database = runtime._resolve_db_path(config)
    expected_ids = ("ai", "all") if target == "china" else ("ai",)
    expected_dimension = 1024 if target == "china" else 3072
    connection = PostgresConnection(database, read_only=True)
    try:
        rows = connection.execute(
            "SELECT kb_id, embedding_provider, embedding_model, embedding_dimension, "
            "embedding_identity_key, chunk_size, chunk_overlap, chunk_profile_id "
            "FROM rag_knowledge_bases WHERE kb_id IN (" + ",".join("?" for _ in expected_ids) + ")",
            expected_ids,
        ).fetchall()
    finally:
        connection.close()
    profiles = {
        str(row["kb_id"]): {
            "embedding_provider": str(row["embedding_provider"]),
            "embedding_model": str(row["embedding_model"]),
            "embedding_dimension": int(row["embedding_dimension"] or 0),
            "embedding_identity_key": str(row["embedding_identity_key"] or ""),
            "chunk_size": int(row["chunk_size"] or 0),
            "chunk_overlap": int(row["chunk_overlap"] or 0),
            "chunk_profile_id": str(row["chunk_profile_id"] or ""),
        }
        for row in rows
    }
    if set(profiles) != set(expected_ids):
        raise RuntimeError(
            f"existing {target} knowledge base set does not match the approved profile"
        )
    for kb_id, profile in profiles.items():
        if (
            profile["embedding_dimension"] != expected_dimension
            or not profile["embedding_identity_key"]
        ):
            raise RuntimeError(
                f"existing {target} {kb_id} embedding profile is incomplete or changed"
            )
    return profiles


def _normalize_cleanup_records(raw_records: Any, approved_categories: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_records, list) or not 1 <= len(raw_records) <= MAX_BATCH_ITEMS:
        raise ValueError("cleanup manifest must contain one to 100 exact records")
    if not isinstance(approved_categories, list) or not approved_categories:
        raise ValueError("cleanup requires the current canonical category registry")
    urls: set[str] = set()
    output = []
    for record in raw_records:
        if not isinstance(record, dict):
            raise ValueError("cleanup manifest record must be an object")
        url = record.get("url")
        raw_sha = record.get("raw_sha256")
        evidence = record.get("hub_evidence")
        if (
            not isinstance(url, str)
            or url != url.strip()
            or not url.startswith(("https://", "http://"))
            or url in urls
            or not isinstance(raw_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", raw_sha)
            or not isinstance(evidence, dict)
            or evidence.get("url") != url
            or evidence.get("raw_sha256") != raw_sha
        ):
            raise ValueError("cleanup record requires a unique exact URL/raw-SHA Hub binding")
        urls.add(url)
        categories = evidence.get("categories")
        primary = evidence.get("primary_category")
        if not isinstance(categories, list) or not 1 <= len(categories) <= 4:
            raise ValueError("cleanup Hub evidence must include one to four ordered categories")
        keys = [category.get("key") for category in categories if isinstance(category, dict)]
        if (
            len(keys) != len(categories)
            or len(set(keys)) != len(keys)
            or any(key not in approved_categories for key in keys)
            or keys[0] == "AI"
            or primary != keys[0]
            or any(
                not isinstance(category.get("evidence"), list)
                or len(category["evidence"]) > 3
                or (not category["evidence"] and index != 0)
                or (category["evidence"] and not 1 <= len(category["evidence"]) <= 3)
                or any(
                    not isinstance(value, str) or not value.strip()
                    for value in category["evidence"]
                )
                for index, category in enumerate(categories)
            )
        ):
            raise ValueError(
                "cleanup requires exact non-AI-first Hub categories; only legacy primary evidence may be empty"
            )
        version_id = evidence.get("content_version_id")
        if type(version_id) is not int or version_id < 1:
            raise ValueError("cleanup Hub content_version_id is malformed")
        output.append(
            {
                "url": url,
                "raw_sha256": raw_sha,
                "content_version_id": version_id,
                "primary_category": primary,
                "categories": categories,
            }
        )
    return output


def _cleanup_memberships(storage: Any, url: str) -> list[str]:
    rows = storage._conn.execute(
        "SELECT kb_id FROM rag_kb_files WHERE file_url = ? ORDER BY kb_id", (url,)
    ).fetchall()
    return [str(row["kb_id"] if isinstance(row, dict) else row[0]) for row in rows]


def _normalize_metadata_records(raw_records: Any, approved_categories: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_records, list) or not 1 <= len(raw_records) <= MAX_BATCH_ITEMS:
        raise ValueError("metadata backfill manifest must contain one to 100 exact records")
    if not isinstance(approved_categories, list) or not approved_categories:
        raise ValueError("metadata backfill requires the current canonical category registry")
    expected_date_keys = set(_DATE_FACT_SEMANTICS)
    urls: set[str] = set()
    output = []
    for record in raw_records:
        if not isinstance(record, dict):
            raise ValueError("metadata backfill record must be an object")
        url = record.get("url")
        raw_sha = record.get("raw_sha256")
        if (
            not isinstance(url, str)
            or url != url.strip()
            or not url.startswith(("https://", "http://"))
            or url in urls
            or not isinstance(raw_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", raw_sha)
        ):
            raise ValueError("metadata backfill requires unique exact URL/raw-SHA identities")
        urls.add(url)
        for field in ("content_version_id", "markdown_text_variant_id"):
            if type(record.get(field)) is not int or record[field] < 1:
                raise ValueError(f"metadata backfill requires a positive {field}")
        hashes = (
            record.get("markdown_sha256"),
            record.get("hub_markdown_sha256"),
            record.get("source_signature"),
            record.get("result_sha256"),
        )
        if any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
            for value in hashes
        ):
            raise ValueError("metadata backfill requires lowercase verified Hub SHA-256 values")
        if record.get("hub_markdown_sha256_kind") not in {"raw_utf8", "json_payload_utf8"}:
            raise ValueError("metadata backfill Hub Markdown hash kind is unsupported")
        categories = record.get("categories")
        if not isinstance(categories, list) or not 1 <= len(categories) <= 4:
            raise ValueError("metadata backfill requires one to four ordered Hub categories")
        keys = [entry.get("key") for entry in categories if isinstance(entry, dict)]
        if (
            len(keys) != len(categories)
            or len(set(keys)) != len(keys)
            or keys[0] != "AI"
            or any(key not in approved_categories for key in keys)
            or record.get("source_primary_category") != "AI"
            or any(
                not isinstance(entry.get("evidence"), list)
                or len(entry["evidence"]) > 3
                or (not entry["evidence"] and index != 0)
                or (entry["evidence"] and not 1 <= len(entry["evidence"]) <= 3)
                or any(
                    not isinstance(quote, str) or not quote.strip() for quote in entry["evidence"]
                )
                for index, entry in enumerate(categories)
            )
        ):
            raise ValueError(
                "metadata backfill requires AI-first Hub categories; only legacy primary evidence may be empty"
            )
        facts = record.get("date_facts")
        if not isinstance(facts, dict) or set(facts) != expected_date_keys:
            raise ValueError("metadata backfill date_facts must contain the three semantic fields")
        for field, semantic in _DATE_FACT_SEMANTICS.items():
            fact = facts[field]
            if fact is None:
                continue
            if not isinstance(fact, dict):
                raise ValueError(f"metadata backfill {field} fact must be an object or null")
            value, precision = fact.get("value"), fact.get("precision")
            evidence, location = fact.get("evidence"), fact.get("location")
            if (
                fact.get("semantic") != semantic
                or not isinstance(value, str)
                or not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value)
                or precision not in {"year", "month", "day"}
                or len(value) != {"year": 4, "month": 7, "day": 10}[precision]
                or not isinstance(evidence, str)
                or not evidence.strip()
                or not isinstance(location, str)
                or not location.strip()
                or len(location) > 120
            ):
                raise ValueError(f"metadata backfill {field} fact is malformed")
            try:
                date.fromisoformat(
                    value
                    + ("-01-01" if precision == "year" else "-01" if precision == "month" else "")
                )
            except ValueError as exc:
                raise ValueError(
                    f"metadata backfill {field} value is not a valid ISO date"
                ) from exc
        expected_published_time = record.get("expected_published_time")
        if "expected_published_time" not in record or (
            expected_published_time is not None
            and (
                not isinstance(expected_published_time, str) or not expected_published_time.strip()
            )
        ):
            raise ValueError(
                "metadata backfill requires exact expected_published_time, including null"
            )
        review_status = record.get("date_review_status")
        if review_status not in {"complete", "candidate_limit_gap", "unsupported_format_gap"}:
            raise ValueError("metadata backfill date review status is unsupported")
        review_reason = record.get("date_review_reason")
        if review_reason is not None and not isinstance(review_reason, str):
            raise ValueError("metadata backfill date review reason is malformed")
        unresolved = record.get("date_review_unresolved") or []
        if not isinstance(unresolved, list):
            raise ValueError("metadata backfill unresolved date evidence must be an array")
        if (review_status == "complete" and unresolved) or (
            review_status != "complete" and not (review_reason or "").strip()
        ):
            raise ValueError(
                "metadata backfill date-review status and unresolved evidence disagree"
            )
        if any(
            not isinstance(item, dict)
            or item.get("field") not in expected_date_keys
            or not isinstance(item.get("evidence"), str)
            or not item["evidence"].strip()
            for item in unresolved
        ):
            raise ValueError("metadata backfill unresolved date evidence is malformed")
        annotation = {
            key: record.get(key)
            for key in (
                "categories",
                "date_facts",
                "date_review_status",
                "date_review_reason",
                "date_review_unresolved",
            )
        }
        if _hash(_canonical_json(annotation).encode("utf-8")) != record["result_sha256"]:
            raise ValueError("metadata backfill annotation does not match its Hub result digest")
        output.append(
            {
                **record,
                "expected_published_time": expected_published_time,
                "date_review_unresolved": unresolved,
            }
        )
    return output


def _metadata_backfill_enrichment(record: dict[str, Any]) -> dict[str, Any]:
    return {
        key: record.get(key)
        for key in (
            "content_version_id",
            "markdown_text_variant_id",
            "markdown_sha256",
            "hub_markdown_sha256",
            "hub_markdown_sha256_kind",
            "source_primary_category",
            "categories",
            "date_facts",
            "date_review_status",
            "date_review_reason",
            "date_review_unresolved",
            "source_signature",
            "result_sha256",
        )
    } | {"ordered_categories": record["categories"]}


def _metadata_matches(existing: Any, expected: dict[str, Any]) -> bool:
    if not isinstance(existing, dict):
        return False
    return all(existing.get(key) == value for key, value in expected.items())


def apply_metadata_backfill(
    payload: dict[str, Any],
    *,
    runtime_factory: Callable[[], Any] | None = None,
    storage_factory: Callable[..., Any] | None = None,
    manager_factory: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Update Hub metadata/date fields on exact existing records, without chunk or Ready work."""
    target = str(payload.get("target") or "")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    if payload.get("schema_version") != 1:
        raise ValueError("metadata backfill payload schema_version must be 1")
    dry_run = payload.get("dry_run", True)
    if type(dry_run) is not bool:
        raise ValueError("metadata backfill dry_run must be boolean")
    records = _normalize_metadata_records(
        payload.get("records"), payload.get("approved_categories")
    )
    expected_date_keys = set(_DATE_FACT_SEMANTICS)
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    if storage_factory is None:
        from ai_actuarial.storage import Storage

        storage_factory = Storage.open_read_only if dry_run else Storage
    db_path = runtime._resolve_db_path(runtime._load_site_config())
    storage = storage_factory(db_path, data_root=runtime.data_root)
    try:
        if manager_factory is None:
            expected_kbs = list(_read_target_profiles(runtime, target))
        else:
            knowledge_bases = _target_knowledge_bases(manager_factory(storage), target)
            expected_kbs = list(knowledge_bases)
        data_root = Path(runtime.data_root)
        pending_before = _read_pending_index_refresh(data_root, target)
        unexpected = set(pending_before) - set(expected_kbs)
        if unexpected:
            raise RuntimeError(
                "pending index refresh state references an unexpected knowledge base"
            )
        audit = []
        prepared = []
        for record in records:
            row = storage.get_file_with_catalog(record["url"])
            if not row:
                raise ValueError("metadata backfill URL is absent from the existing target")
            if row.get("sha256") != record["raw_sha256"]:
                raise ValueError("metadata backfill exact target URL/raw-SHA binding mismatch")
            if row.get("deleted_at") is not None or row.get("catalog_status") != "ok":
                raise ValueError(
                    "metadata backfill target record is not active and catalog-visible"
                )
            if row.get("category") != "AI":
                raise ValueError("metadata backfill target catalog category is not AI")
            markdown = row.get("markdown_content")
            if not isinstance(markdown, str) or not markdown.strip():
                raise ValueError("metadata backfill target Markdown is missing")
            markdown_sha = _hash(markdown.encode("utf-8"))
            if markdown_sha != record["markdown_sha256"]:
                raise ValueError("metadata backfill target Markdown binding mismatch")
            expected_hub_sha = {
                "raw_utf8": markdown_sha,
                "json_payload_utf8": _hash(_canonical_json(markdown).encode("utf-8")),
            }[record["hub_markdown_sha256_kind"]]
            if expected_hub_sha != record["hub_markdown_sha256"]:
                raise ValueError("metadata backfill Hub Markdown digest binding mismatch")
            if any(
                quote not in markdown
                for category in record["categories"]
                for quote in category["evidence"]
            ):
                raise ValueError(
                    "metadata backfill category evidence does not match target Markdown"
                )
            if any(
                fact and fact["evidence"] not in markdown for fact in record["date_facts"].values()
            ):
                raise ValueError("metadata backfill date evidence does not match target Markdown")
            if any(
                not isinstance(item, dict)
                or item.get("field") not in expected_date_keys
                or not isinstance(item.get("evidence"), str)
                or item["evidence"] not in markdown
                for item in record["date_review_unresolved"]
            ):
                raise ValueError(
                    "metadata backfill unresolved date evidence does not match Markdown"
                )
            memberships = _cleanup_memberships(storage, record["url"])
            if set(memberships) != set(expected_kbs):
                raise ValueError(
                    "metadata backfill target KB memberships are incomplete or unexpected"
                )
            current_published_time = row.get("published_time")
            projected_date = _publication_date_value(record["date_facts"])
            allowed_dates = {record["expected_published_time"]}
            if projected_date is not None:
                # A retry after the native date write may replay the original CAS value.
                allowed_dates.add(projected_date)
            if current_published_time not in allowed_dates:
                raise ValueError(
                    "metadata backfill published_time changed since exact manifest readback"
                )
            current_metadata = row.get("bilingual_metadata")
            if not isinstance(current_metadata, dict):
                current_metadata = {}
            current_enrichment = current_metadata.get("hub_enrichment")
            if isinstance(current_enrichment, dict):
                existing_version_id = current_enrichment.get("content_version_id")
                if (
                    existing_version_id is not None
                    and existing_version_id != record["content_version_id"]
                ):
                    raise ValueError("metadata backfill existing Hub version binding conflicts")
            expected_enrichment = _metadata_backfill_enrichment(record)
            needs_update = not _metadata_matches(
                current_enrichment, expected_enrichment
            ) or current_published_time != (projected_date or record["expected_published_time"])
            effective_published_time = projected_date or current_published_time
            audit.append(
                {
                    "url": record["url"],
                    "raw_sha256": record["raw_sha256"],
                    "content_version_id": record["content_version_id"],
                    "target_status": "would_update" if needs_update else "already_current",
                    "current_published_time": current_published_time,
                    "projected_published_time": effective_published_time,
                    "published_time_status": (
                        "verified_source_date"
                        if projected_date is not None
                        else (
                            "legacy_preserved_unverified"
                            if current_published_time is not None
                            else "unknown"
                        )
                    ),
                    "knowledge_base_memberships": memberships,
                }
            )
            prepared.append(
                {
                    "record": record,
                    "row": row,
                    "current_published_time": current_published_time,
                    "effective_published_time": effective_published_time,
                    "needs_update": needs_update,
                }
            )
        from ai_actuarial.capacity import capacity_status

        capacity = capacity_status(path="/", threshold_percent=80.0)
        changed_kbs = sorted(
            set(pending_before)
            | (set(expected_kbs) if any(item["needs_update"] for item in prepared) else set())
        )
        if dry_run:
            return {
                "schema_version": 1,
                "target": target,
                "dry_run": True,
                "capacity": capacity,
                "records": audit,
                "ready_status": "deferred",
                "pending_index_refresh": changed_kbs,
            }
        if any(item["needs_update"] for item in prepared) and capacity.get("blocked"):
            error = (
                f"[CAPACITY_BLOCKED] / is {capacity.get('used_percent')}% used, at or over the "
                "80% threshold; no metadata or date changes were made"
            )
            return {
                "schema_version": 1,
                "target": target,
                "dry_run": False,
                "capacity": capacity,
                "records": audit,
                "failures": [{"url": "", "error": error}],
                "backfill_status": "not_started_capacity_blocked",
                "ready_status": "deferred",
                "pending_index_refresh": pending_before,
            }
        if changed_kbs:
            _write_pending_index_refresh(data_root, target, changed_kbs)
        failures = []
        for item in prepared:
            if not item["needs_update"]:
                continue
            record = item["record"]
            try:
                with storage.transaction(immediate=True):
                    storage._lock_postgres_key("file", record["url"])
                    current = storage.get_file_with_catalog(record["url"])
                    if (
                        not current
                        or current.get("sha256") != record["raw_sha256"]
                        or current.get("deleted_at") is not None
                        or current.get("catalog_status") != "ok"
                        or current.get("category") != "AI"
                        or current.get("markdown_content") != item["row"].get("markdown_content")
                        or current.get("published_time")
                        not in {
                            item["current_published_time"],
                            item["effective_published_time"],
                        }
                        or set(_cleanup_memberships(storage, record["url"])) != set(expected_kbs)
                    ):
                        raise RuntimeError(
                            "metadata backfill exact target precondition changed before write"
                        )
                    current_metadata = current.get("bilingual_metadata")
                    if not isinstance(current_metadata, dict):
                        current_metadata = {}
                    current_enrichment = current_metadata.get("hub_enrichment")
                    if isinstance(current_enrichment, dict):
                        existing_version_id = current_enrichment.get("content_version_id")
                        if (
                            existing_version_id is not None
                            and existing_version_id != record["content_version_id"]
                        ):
                            raise RuntimeError(
                                "metadata backfill Hub version binding changed before write"
                            )
                    latest_enrichment = {
                        **(current_enrichment if isinstance(current_enrichment, dict) else {}),
                        **_metadata_backfill_enrichment(record),
                    }
                    latest_metadata = {
                        **current_metadata,
                        "hub_enrichment": latest_enrichment,
                    }
                    before = storage._ready_data_builder_metadata_snapshot(record["url"])
                    if item["effective_published_time"] != current.get("published_time"):
                        preserve_weekly_dates = getattr(
                            storage, "preserve_legacy_weekly_dates", None
                        )
                        if preserve_weekly_dates:
                            preserve_weekly_dates(record["url"])
                        storage._conn.execute(
                            "UPDATE files SET published_time = ? WHERE url = ? AND sha256 = ?",
                            (
                                item["effective_published_time"],
                                record["url"],
                                record["raw_sha256"],
                            ),
                        )
                    storage._mark_ready_data_builder_metadata_change(
                        file_url=record["url"], before=before
                    )
                    storage.upsert_catalog_item(
                        {
                            "url": record["url"],
                            "sha256": record["raw_sha256"],
                            "category": "AI",
                            "summary": current.get("summary") or "",
                            "keywords": current.get("keywords") or [],
                            "bilingual_metadata": latest_metadata,
                        },
                        pipeline_version="content-hub-metadata-backfill-v1",
                        status="ok",
                    )
                saved = storage.get_file_with_catalog(record["url"])
                if (
                    not saved
                    or saved.get("sha256") != record["raw_sha256"]
                    or saved.get("markdown_content") != item["row"].get("markdown_content")
                    or saved.get("published_time") != item["effective_published_time"]
                    or not _metadata_matches(
                        (saved.get("bilingual_metadata") or {}).get("hub_enrichment"),
                        _metadata_backfill_enrichment(record),
                    )
                ):
                    raise RuntimeError(
                        "metadata backfill failed exact target metadata/date readback"
                    )
                audit_row = next(row for row in audit if row["url"] == record["url"])
                audit_row["target_status"] = "updated"
            except Exception as exc:
                failures.append({"url": record["url"], "error": str(exc)})
        return {
            "schema_version": 1,
            "target": target,
            "dry_run": False,
            "capacity": capacity,
            "records": audit,
            "failures": failures,
            "backfill_status": "partial" if failures else "succeeded",
            "ready_status": "deferred",
            "pending_index_refresh": _read_pending_index_refresh(data_root, target),
            "resume_with_same_manifest": bool(
                failures or _read_pending_index_refresh(data_root, target)
            ),
        }
    finally:
        storage.close()


def apply_cleanup(
    payload: dict[str, Any],
    *,
    runtime_factory: Callable[[], Any] | None = None,
    storage_factory: Callable[..., Any] | None = None,
    manager_factory: Callable[[Any], Any] | None = None,
    ready_builder: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Audit or retire exact Hub-proven non-AI-first records on one target."""
    target = str(payload.get("target") or "")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    if payload.get("schema_version") != 1:
        raise ValueError("cleanup payload schema_version must be 1")
    dry_run = payload.get("dry_run", True)
    if type(dry_run) is not bool:
        raise ValueError("cleanup dry_run must be boolean")
    records = _normalize_cleanup_records(payload.get("records"), payload.get("approved_categories"))
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    if storage_factory is None:
        from ai_actuarial.storage import Storage

        storage_factory = Storage.open_read_only if dry_run else Storage
    db_path = runtime._resolve_db_path(runtime._load_site_config())
    storage = storage_factory(db_path, data_root=runtime.data_root)
    try:
        if dry_run and manager_factory is None:
            knowledge_bases = {}
            expected_kbs = list(_read_target_profiles(runtime, target))
        else:
            if manager_factory is None:
                from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager

                manager_factory = KnowledgeBaseManager
            manager = manager_factory(storage)
            knowledge_bases = _target_knowledge_bases(manager, target)
            expected_kbs = list(knowledge_bases)
        data_root = Path(runtime.data_root)
        pending_index_refresh = _read_pending_index_refresh(data_root, target)
        unexpected = (
            set(_read_pending_cleanup(data_root, target)) | set(pending_index_refresh)
        ) - set(expected_kbs)
        if unexpected:
            raise RuntimeError(
                "pending cleanup Ready state references an unexpected knowledge base"
            )
        pending_urls = _read_pending_ready(data_root, target)
        audit = []
        affected_kbs: set[str] = set(_read_pending_cleanup(data_root, target))
        affected_kbs.update(pending_index_refresh)
        for record in records:
            row = storage.get_file_with_catalog(record["url"])
            if row and row.get("sha256") != record["raw_sha256"]:
                raise ValueError("target URL exists with a different raw SHA-256; refusing cleanup")
            memberships = _cleanup_memberships(storage, record["url"])
            if set(memberships) - set(expected_kbs):
                raise ValueError(
                    "target URL has a knowledge-base membership outside the approved profile"
                )
            pending_memberships = [
                kb_id for kb_id in expected_kbs if record["url"] in pending_urls.get(kb_id, [])
            ]
            affected_kbs.update(memberships)
            affected_kbs.update(pending_memberships)
            status = (
                "already_absent"
                if row is None
                else (
                    "already_retired"
                    if row.get("deleted_at") is not None
                    and not memberships
                    and not pending_memberships
                    else "present"
                )
            )
            audit.append(
                {
                    **record,
                    "target_status": status,
                    "target_sha256": row.get("sha256") if row else None,
                    "catalog_status": row.get("catalog_status") if row else None,
                    "deleted_at": row.get("deleted_at") if row else None,
                    "knowledge_base_memberships": memberships,
                    "pending_ready_memberships": pending_memberships,
                }
            )
        from ai_actuarial.capacity import capacity_status

        capacity = capacity_status(path="/", threshold_percent=80.0)
        if dry_run:
            return {
                "schema_version": 1,
                "target": target,
                "dry_run": True,
                "capacity": capacity,
                "knowledge_bases": expected_kbs,
                "records": audit,
                "ready_status": "not_required",
                "pending_cleanup_ready": sorted(affected_kbs),
                "pending_index_refresh": pending_index_refresh,
            }
        if affected_kbs and capacity.get("blocked"):
            error = (
                f"[CAPACITY_BLOCKED] / is {capacity.get('used_percent')}% used, at or over the "
                "80% threshold; no file or membership changes were made"
            )
            return {
                "schema_version": 1,
                "target": target,
                "dry_run": False,
                "capacity": capacity,
                "knowledge_bases": expected_kbs,
                "records": audit,
                "failures": [{"url": "", "error": error}],
                "cleanup_status": "not_started_capacity_blocked",
                "ready_status": "failed",
                "ready_error": error,
                "ready": {},
                "pending_cleanup_ready": _read_pending_cleanup(data_root, target),
                "resume_with_same_manifest": True,
            }

        pending_cleanup = sorted(affected_kbs)
        if pending_cleanup:
            _write_pending_cleanup(
                data_root,
                target,
                sorted(set(pending_cleanup) | set(_read_pending_cleanup(data_root, target))),
            )
        failures: list[dict[str, str]] = []
        failed_kbs: set[str] = set()
        for record, detail in zip(records, audit, strict=True):
            url = record["url"]
            audited_memberships = set(detail["knowledge_base_memberships"])
            pending_memberships = set(detail["pending_ready_memberships"])
            record_kbs = audited_memberships | pending_memberships
            cleared_pending_memberships: set[str] = set()
            try:
                # File writers take this advisory key lock while holding their
                # outer transaction. Keep it through the exact SHA/membership
                # recheck, all membership removals, and catalog retirement.
                with storage.transaction(immediate=True):
                    storage._lock_postgres_key("file", url)
                    current = storage.get_file_with_catalog(url)
                    if detail["target_status"] == "already_absent":
                        if current is not None:
                            raise RuntimeError(
                                "target URL appeared after cleanup audit; refusing cleanup"
                            )
                    else:
                        if current is None:
                            raise RuntimeError(
                                "target URL disappeared after cleanup audit; refusing cleanup"
                            )
                        if current.get("sha256") != record["raw_sha256"]:
                            raise RuntimeError(
                                "target URL raw SHA-256 changed after cleanup audit; refusing cleanup"
                            )
                        if (
                            current.get("deleted_at") != detail["deleted_at"]
                            or current.get("catalog_status") != detail["catalog_status"]
                        ):
                            raise RuntimeError(
                                "target visibility changed after cleanup audit; refusing cleanup"
                            )

                    current_memberships = _cleanup_memberships(storage, url)
                    current_kbs = set(current_memberships)
                    record_kbs.update(current_kbs)
                    if current_kbs - set(expected_kbs):
                        raise RuntimeError(
                            "target URL gained a knowledge-base membership outside the approved profile"
                        )
                    if current_kbs != audited_memberships:
                        raise RuntimeError(
                            "target knowledge-base memberships changed after cleanup audit"
                        )

                    latest_pending = _read_pending_ready(data_root, target)
                    cleared_pending_memberships = {
                        kb_id for kb_id in expected_kbs if url in latest_pending.get(kb_id, [])
                    }
                    record_kbs.update(cleared_pending_memberships)
                    if cleared_pending_memberships:
                        current_cleanup = set(_read_pending_cleanup(data_root, target))
                        _write_pending_cleanup(
                            data_root,
                            target,
                            sorted(current_cleanup | cleared_pending_memberships),
                        )
                        for kb_id in sorted(cleared_pending_memberships):
                            _clear_pending_ready(data_root, target, kb_id, [url])

                    for kb_id in expected_kbs:
                        manager.remove_files_from_kb(kb_id, [url])
                    if detail["target_status"] != "already_retired":
                        storage.mark_file_deleted(url, datetime.now(timezone.utc).isoformat())

                detail["catalog_retired"] = True
                detail["membership_removals"] = {kb_id: "completed" for kb_id in expected_kbs}
            except Exception as exc:
                failed_kbs.update(record_kbs)
                # A precondition or native write failure leaves the database
                # transaction unchanged; preserve any pending chunk work too.
                pending_to_restore = pending_memberships | cleared_pending_memberships
                if pending_to_restore:
                    _add_pending_ready(data_root, target, sorted(pending_to_restore), [url])
                failures.append({"url": url, "error": f"cleanup transaction: {exc}"})
                detail["catalog_retired"] = False
                detail["membership_removals"] = {
                    kb_id: "pending" if kb_id in record_kbs else "not_required"
                    for kb_id in expected_kbs
                }

        ready = {}
        ready_errors = {}
        builder = ready_builder or _refresh_ready
        for kb_id in _read_pending_cleanup(data_root, target):
            if kb_id in failed_kbs:
                ready_errors[kb_id] = "native membership removal must be retried before Ready"
                continue
            try:
                from ai_actuarial.capacity import ensure_capacity

                ensure_capacity(path="/", operation="local_non_ai_primary_cleanup_index")
                ready[kb_id] = builder(runtime, storage, knowledge_bases[kb_id], [])
                _clear_pending_cleanup_kb(data_root, target, kb_id)
                _clear_pending_index_refresh_kb(data_root, target, kb_id)
            except Exception as exc:
                ready_errors[kb_id] = str(exc)
        remaining_cleanup = _read_pending_cleanup(data_root, target)
        pending_after = _read_pending_ready(data_root, target)
        if ready_errors:
            failures.extend(
                {"url": "", "error": f"{kb_id} Ready/index: {error}"}
                for kb_id, error in ready_errors.items()
            )
        return {
            "schema_version": 1,
            "target": target,
            "dry_run": False,
            "capacity": capacity,
            "knowledge_bases": expected_kbs,
            "records": audit,
            "failures": failures,
            "cleanup_status": "partial" if failures else "succeeded",
            "ready_status": "failed" if ready_errors else "succeeded" if ready else "not_required",
            "ready_error": ready_errors or None,
            "ready": ready,
            "pending_cleanup_ready": remaining_cleanup,
            "pending_index_refresh": _read_pending_index_refresh(data_root, target),
            "pending_ready_urls": pending_after,
            "resume_with_same_manifest": bool(remaining_cleanup or failures),
        }
    finally:
        storage.close()


def _source_ack(item: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    return (
        {
            "source_key": row.get("source_key"),
            "source_override_key": row.get("source_override_key"),
            "registry_version": item["registry_version"],
            "registry_sha256": item["registry_sha256"],
        }
        if item.get("registry_version") is not None
        else {}
    )


def _update_catalog_source_site(storage: Any, url: str, source_site: str | None) -> None:
    if source_site is None:
        return
    columns = getattr(storage._conn, "table_columns", None)
    if callable(columns) and "source_site" in columns("catalog_items"):
        storage._conn.execute(
            "UPDATE catalog_items SET source_site = ? WHERE file_url = ?",
            (source_site, url),
        )


def _check_source_identity(storage: Any, item: dict[str, Any]) -> None:
    if item.get("registry_version") is None:
        return
    from ai_actuarial.source_registry import registry_identity

    if "source_override_key" not in item:
        raise ValueError("fresh Hub source override state is required")
    override = item["source_override_key"]
    if override is not None and (
        not isinstance(override, str) or override != item.get("source_key")
    ):
        raise ValueError("target source override must be null or its effective canonical key")
    current = registry_identity(storage._conn)
    if any(item.get(key) != current.get(key) for key in ("registry_version", "registry_sha256")):
        raise ValueError("target source registry revision/hash does not match the Hub")
    if not storage._conn.execute(
        "SELECT 1 FROM canonical_sources WHERE source_key = ?", (item.get("source_key"),)
    ).fetchone():
        raise ValueError("unknown target canonical source key")


def apply_source_registry(
    payload: dict[str, Any], *, storage_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    from ai_actuarial.source_registry import install_registry
    from ai_actuarial.storage import Storage

    target = payload.get("target")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    apply = payload.get("apply") is True
    profiles = None
    if storage_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        profiles = _read_target_profiles(NativeTaskRuntime(), target)
    storage = (
        storage_factory() if storage_factory else (Storage() if apply else Storage.open_read_only())
    )
    try:
        if apply:
            with storage.transaction(immediate=True):
                receipt = install_registry(
                    storage._conn, payload["registry"], target=target, apply=True
                )
        else:
            receipt = install_registry(
                storage._conn, payload["registry"], target=target, apply=False
            )
        return {**receipt, "knowledge_bases": profiles}
    finally:
        storage.close()


def apply_source_portals(
    payload: dict[str, Any], *, storage_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    """Persist reader-only portal cards and dated observations without touching article KBs."""
    target = payload.get("target")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    cards = payload.get("cards")
    updates = payload.get("updates")
    if not isinstance(cards, list) or not 1 <= len(cards) <= 100:
        raise ValueError("source portal sync requires one to 100 cards")
    if not isinstance(updates, list) or len(updates) > 1000:
        raise ValueError("source portal sync exceeds its update limit")
    normalized_cards = []
    card_keys: set[str] = set()
    for index, card in enumerate(cards):
        if not isinstance(card, dict):
            raise ValueError("source portal card must be an object")
        key = card.get("portal_key")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", key)
            or key in card_keys
        ):
            raise ValueError("source portal card key is malformed or duplicated")
        card_keys.add(key)
        fields = (
            "url",
            "title_zh",
            "title_en",
            "institution_zh",
            "institution_en",
            "overview_zh",
            "overview_en",
        )
        parsed_url = urlsplit(card["url"]) if isinstance(card.get("url"), str) else None
        if any(
            not isinstance(card.get(field), str)
            or not card[field].strip()
            or len(card[field]) > (2048 if field == "url" else 1000)
            for field in fields
        ) or (
            parsed_url is None
            or parsed_url.scheme not in {"https", "http"}
            or not parsed_url.hostname
            or parsed_url.username
            or parsed_url.password
        ):
            raise ValueError("source portal card text or URL is malformed")
        order = card.get("sort_order", index)
        if type(order) is not int or not 0 <= order <= 1000:
            raise ValueError("source portal card ordering is malformed")
        normalized_cards.append(
            {
                **{field: card[field].strip() for field in fields},
                "portal_key": key,
                "sort_order": order,
            }
        )

    normalized_updates = []
    seen_updates: set[tuple[str, str]] = set()
    from ai_actuarial.source_portal_daily import validate_ai_discovery, validate_catalog_projection
    from ai_actuarial.storage import Storage

    for update in updates:
        if not isinstance(update, dict):
            raise ValueError("source portal update must be an object")
        key = update.get("portal_key")
        acquired_on = update.get("acquired_on")
        capture_id = update.get("capture_id")
        captured_at = update.get("captured_at")
        if (
            not isinstance(key, str)
            or key not in card_keys
            or not isinstance(acquired_on, str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", acquired_on)
            or type(capture_id) is not int
            or capture_id < 1
            or not isinstance(captured_at, str)
            or not captured_at.strip()
            or len(captured_at) > 64
        ):
            raise ValueError("source portal update identity is malformed")
        try:
            acquired_date = date.fromisoformat(acquired_on)
            captured_datetime = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            if captured_datetime.tzinfo is None:
                raise ValueError("timezone required")
            captured_datetime = captured_datetime.astimezone(timezone.utc)
        except ValueError as exc:
            raise ValueError("source portal acquisition date is invalid") from exc
        if captured_datetime.astimezone(ZoneInfo("America/New_York")).date() != acquired_date:
            raise ValueError("source portal acquisition date does not match captured_at")
        identity = (key, acquired_on)
        if identity in seen_updates:
            raise ValueError("source portal sync contains duplicate dated updates")
        seen_updates.add(identity)
        description_zh, description_en = update.get("description_zh"), update.get("description_en")
        if any(
            not isinstance(value, str) or not value.strip() or len(value) > 2000
            for value in (description_zh, description_en)
        ):
            raise ValueError("source portal update prose is malformed")
        discovery = update.get("ai_discovery")
        if discovery is not None:
            validate_ai_discovery(discovery)
        normalized_updates.append(
            {
                "portal_key": key,
                "acquired_on": acquired_on,
                "capture_id": capture_id,
                "captured_at": captured_datetime.isoformat(),
                "description_zh": description_zh.strip(),
                "description_en": description_en.strip(),
                "ai_discovery": discovery,
            }
        )

    catalog_runs = payload.get("catalog_runs", [])
    if not isinstance(catalog_runs, list) or len(catalog_runs) > 16:
        raise ValueError("source portal sync exceeds its catalog run limit")
    for run in catalog_runs:
        validate_catalog_projection(run, card_keys)

    if storage_factory is None:
        probe = Storage.open_read_only()
        try:
            missing = [
                table
                for table in ("source_portal_cards", "source_portal_updates")
                if not probe._conn.table_exists(table)
            ]
        finally:
            probe.close()
        if missing:
            raise RuntimeError(
                "Source portal application migration is missing; apply schema migration 6 before syncing"
            )
        storage = Storage()
    else:
        storage = storage_factory()
    try:
        missing = [
            table
            for table in ("source_portal_cards", "source_portal_updates")
            if not storage._conn.table_exists(table)
        ]
        if missing:
            raise RuntimeError(
                "Source portal application migration is missing; apply schema migration 6 before syncing"
            )
        skipped_updates = []
        with storage.transaction(immediate=True):
            for card in normalized_cards:
                storage._conn.execute(
                    "INSERT INTO source_portal_cards "
                    "(portal_key, official_url, title_zh, title_en, institution_zh, institution_en, "
                    "overview_zh, overview_en, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(portal_key) DO UPDATE SET official_url = excluded.official_url, "
                    "title_zh = excluded.title_zh, title_en = excluded.title_en, "
                    "institution_zh = excluded.institution_zh, institution_en = excluded.institution_en, "
                    "overview_zh = excluded.overview_zh, overview_en = excluded.overview_en, "
                    "sort_order = excluded.sort_order, updated_at = CURRENT_TIMESTAMP",
                    (
                        card["portal_key"],
                        card["url"],
                        card["title_zh"],
                        card["title_en"],
                        card["institution_zh"],
                        card["institution_en"],
                        card["overview_zh"],
                        card["overview_en"],
                        card["sort_order"],
                    ),
                )
            for update in normalized_updates:
                storage._conn.execute(
                    "INSERT INTO source_portal_updates "
                    "(portal_key, acquired_on, capture_id, captured_at, description_zh, description_en, ai_discovery_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?::jsonb) ON CONFLICT(portal_key, acquired_on) DO UPDATE SET "
                    "capture_id = excluded.capture_id, description_zh = excluded.description_zh, "
                    "description_en = excluded.description_en, captured_at = excluded.captured_at, "
                    "ai_discovery_json = excluded.ai_discovery_json, "
                    "created_at = CURRENT_TIMESTAMP "
                    "WHERE excluded.captured_at > source_portal_updates.captured_at "
                    "OR (excluded.captured_at = source_portal_updates.captured_at "
                    "AND excluded.capture_id > source_portal_updates.capture_id)",
                    (
                        update["portal_key"],
                        update["acquired_on"],
                        update["capture_id"],
                        update["captured_at"],
                        update["description_zh"],
                        update["description_en"],
                        (
                            json.dumps(update["ai_discovery"], ensure_ascii=False)
                            if update["ai_discovery"] is not None
                            else None
                        ),
                    ),
                )
                actual = storage._conn.execute(
                    "SELECT capture_id, captured_at, description_zh, description_en, ai_discovery_json "
                    "FROM source_portal_updates WHERE portal_key = ? AND acquired_on = ?",
                    (update["portal_key"], update["acquired_on"]),
                ).fetchone()
                if (
                    int(actual[0]) != update["capture_id"]
                    or datetime.fromisoformat(str(actual[1])).astimezone(timezone.utc)
                    != datetime.fromisoformat(update["captured_at"])
                    or (actual[2], actual[3])
                    != (update["description_zh"], update["description_en"])
                    or actual[4] != update["ai_discovery"]
                ):
                    skipped_updates.append(
                        {
                            "portal_key": update["portal_key"],
                            "acquired_on": update["acquired_on"],
                            "capture_id": int(actual[0]),
                            "captured_at": datetime.fromisoformat(str(actual[1]))
                            .astimezone(timezone.utc)
                            .isoformat(),
                            "description_zh": actual[2],
                            "description_en": actual[3],
                            **({"ai_discovery": actual[4]} if actual[4] is not None else {}),
                        }
                    )
            for run in catalog_runs:
                storage._conn.execute(
                    "INSERT INTO source_portal_catalog_runs "
                    "(portal_key, run_id, observed_on, projected_at, detail_json) "
                    "VALUES (?, ?, ?, ?, ?::jsonb) ON CONFLICT (portal_key, run_id) DO UPDATE SET "
                    "projected_at = excluded.projected_at, detail_json = excluded.detail_json "
                    "WHERE excluded.projected_at > source_portal_catalog_runs.projected_at",
                    (
                        run["portal_key"],
                        run["run_id"],
                        run["date_local"],
                        run["projected_at"],
                        _canonical_json(run),
                    ),
                )
                saved = storage._conn.execute(
                    "SELECT detail_json FROM source_portal_catalog_runs WHERE portal_key = ? AND run_id = ?",
                    (run["portal_key"], run["run_id"]),
                ).fetchone()
                if saved[0] != run:
                    raise ValueError("source catalog run failed exact target readback")
        return {
            "schema_version": 1,
            "target": target,
            "cards_synced": len(normalized_cards),
            "updates_synced": len(normalized_updates),
            **({"catalog_runs_synced": len(catalog_runs)} if catalog_runs else {}),
            "updates_skipped": skipped_updates,
            "failures": [],
        }
    finally:
        storage.close()


_WEEKLY_RECOMMENDATION_CARD_FIELD = "weekly_recommendation_cards_v1"
_WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD = "weekly_recommendation_cards_v1_owner"
_WEEKLY_GUIDE_LINK = re.compile(r"^- \[(?:\\.|[^\]\\])*\]\((https?://\S+)\)\s*$", re.MULTILINE)
_WEEKLY_EXPLANATION_FIELDS = (
    "snapshot_id",
    "input_fingerprint",
    "explanation_zh",
    "explanation_en",
    "provider",
    "model",
    "prompt_version",
    "generated_at",
    "status",
    "error",
    "coverage",
)
_WEEKLY_SNAPSHOT_FIELDS = (
    "id",
    "period_start",
    "period_end",
    "generated_at",
    "status",
    "file_count",
    "summary_markdown",
    "metadata",
)


def _weekly_guide_url(url: str) -> str:
    return url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def _weekly_guide_urls(text: str) -> list[str]:
    return [match.group(1) for match in _WEEKLY_GUIDE_LINK.finditer(text)]


def weekly_publication_bundle_sha256(bundle: dict[str, Any]) -> str:
    return _hash(_canonical_json(bundle).encode("utf-8"))


def validate_weekly_publication_bundle(bundle: Any) -> dict[str, Any]:
    if (
        not isinstance(bundle, dict)
        or set(bundle)
        != {
            "schema_version",
            "snapshot",
            "members",
            "explanation",
        }
        or bundle.get("schema_version") != 1
    ):
        raise ValueError("weekly publication bundle schema_version must be 1")
    snapshot = bundle.get("snapshot")
    explanation = bundle.get("explanation")
    members = bundle.get("members")
    if (
        not isinstance(snapshot, dict)
        or set(snapshot) != set(_WEEKLY_SNAPSHOT_FIELDS)
        or not isinstance(explanation, dict)
        or set(explanation) != set(_WEEKLY_EXPLANATION_FIELDS)
        or not isinstance(members, list)
    ):
        raise ValueError("weekly publication bundle is incomplete")
    snapshot_id = snapshot.get("id")
    if (
        not isinstance(snapshot_id, str)
        or not snapshot_id.strip()
        or snapshot.get("status") != "published"
        or not isinstance(snapshot.get("metadata"), dict)
        or not isinstance(snapshot.get("summary_markdown"), str)
    ):
        raise ValueError("weekly publication snapshot is not a complete published row")
    try:
        period_start = datetime.fromisoformat(
            str(snapshot.get("period_start") or "").replace("Z", "+00:00")
        )
        period_end = datetime.fromisoformat(
            str(snapshot.get("period_end") or "").replace("Z", "+00:00")
        )
        datetime.fromisoformat(str(snapshot.get("generated_at") or "").replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("weekly publication snapshot timestamps are malformed") from exc
    if period_start.tzinfo is None or period_end.tzinfo is None or period_start >= period_end:
        raise ValueError("weekly publication period must be an ordered timezone-aware range")
    file_count = snapshot.get("file_count")
    if type(file_count) is not int or file_count < 0 or len(members) != file_count:
        raise ValueError("weekly publication member count does not match the snapshot")
    member_by_guide_url: dict[str, str] = {}
    normalized_members = []
    for ordinal, member in enumerate(members):
        if (
            not isinstance(member, dict)
            or set(member) != {"url", "first_seen", "original_filename", "ordinal"}
            or not isinstance(member.get("url"), str)
            or not member["url"].startswith(("http://", "https://"))
            or not isinstance(member.get("first_seen"), str)
            or type(member.get("ordinal")) is not int
            or member["ordinal"] != ordinal
            or member.get("original_filename") is not None
            and not isinstance(member.get("original_filename"), str)
        ):
            raise ValueError("weekly publication membership is malformed or unordered")
        link_url = _weekly_guide_url(member["url"])
        if link_url in member_by_guide_url:
            raise ValueError("weekly publication membership contains ambiguous guide URLs")
        member_by_guide_url[link_url] = member["url"]
        normalized_members.append(member)
    if explanation.get("snapshot_id") != snapshot_id or explanation.get("status") != "complete":
        raise ValueError("weekly explanation is incomplete or belongs to a different snapshot")
    for key in (
        "input_fingerprint",
        "prompt_version",
        "generated_at",
        "explanation_zh",
        "explanation_en",
    ):
        if not isinstance(explanation.get(key), str) or not explanation[key].strip():
            raise ValueError(f"weekly explanation is missing {key}")
    if not isinstance(explanation.get("coverage"), dict):
        raise ValueError("weekly explanation coverage is malformed")
    try:
        datetime.fromisoformat(explanation["generated_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("weekly explanation generated_at is malformed") from exc
    zh_links = _weekly_guide_urls(explanation["explanation_zh"])
    en_links = _weekly_guide_urls(explanation["explanation_en"])
    if (
        len(zh_links) != len(set(zh_links))
        or len(en_links) != len(set(en_links))
        or set(zh_links) != set(en_links)
    ):
        raise ValueError("Chinese and English guides must share the same distinct recommendations")
    if any(url not in member_by_guide_url for url in (*zh_links, *en_links)):
        raise ValueError("weekly guide recommendations must belong to the published snapshot")
    recommended_urls = [member_by_guide_url[url] for url in en_links[:3]]
    projections = snapshot["metadata"].get(_WEEKLY_RECOMMENDATION_CARD_FIELD)
    if not isinstance(projections, list) or len(projections) != len(recommended_urls):
        raise ValueError("weekly snapshot must freeze each visible recommendation card")
    owner = snapshot["metadata"].get(_WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD)
    expected_owner = {
        "snapshot_id": snapshot_id,
        "guide_generated_at": explanation["generated_at"],
    }
    if owner != expected_owner:
        raise ValueError(
            "weekly recommendation cards are not owned by the successful guide revision"
        )
    expected_projection_fields = {
        "url",
        "first_seen",
        "original_filename",
        "title",
        "category",
        "keywords",
        "summary",
        "bilingual_metadata",
    }
    for url, projection in zip(recommended_urls, projections):
        if (
            not isinstance(projection, dict)
            or set(projection) != expected_projection_fields
            or projection.get("url") != url
            or not isinstance(projection.get("title"), str)
            or not isinstance(projection.get("first_seen"), str)
            or projection.get("original_filename") is not None
            and not isinstance(projection.get("original_filename"), str)
            or projection.get("category") is not None
            and not isinstance(projection.get("category"), str)
            or not isinstance(projection.get("keywords"), list)
            or any(not isinstance(keyword, str) for keyword in projection["keywords"])
            or projection.get("summary") is not None
            and not isinstance(projection.get("summary"), str)
            or projection.get("bilingual_metadata") is not None
            and not isinstance(projection.get("bilingual_metadata"), dict)
        ):
            raise ValueError("weekly recommendation card projection is incomplete or unordered")
    return {
        "snapshot_id": snapshot_id,
        "period_start": snapshot["period_start"],
        "period_end": snapshot["period_end"],
        "recommendation_urls": recommended_urls,
        "guide_generated_at": explanation["generated_at"],
        "card_projection_sha256": _hash(_canonical_json(projections).encode("utf-8")),
    }


def export_weekly_publication(
    payload: dict[str, Any], *, storage_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    if payload.get("schema_version") != 1 or payload.get("target") != "china":
        raise ValueError("weekly publication export requires schema v1 and the China source")
    period_start = payload.get("period_start")
    period_end = payload.get("period_end")
    if not isinstance(period_start, str) or not isinstance(period_end, str):
        raise ValueError("weekly publication export requires an exact period")
    if storage_factory is None:
        from ai_actuarial.storage import Storage

        storage_factory = Storage.open_read_only
    storage = storage_factory()
    try:
        snapshot = storage.get_published_weekly_snapshot_for_period(
            period_start=period_start,
            period_end=period_end,
            include_detail=True,
        )
        if snapshot is None:
            return {
                "schema_version": 1,
                "target": "china",
                "status": "pending",
                "reason": "snapshot_missing",
            }
        explanation_row = storage.get_weekly_explanation(snapshot_id=str(snapshot["id"]))
        if not explanation_row or explanation_row.get("status") != "complete":
            return {
                "schema_version": 1,
                "target": "china",
                "status": "pending",
                "reason": "guide_incomplete",
                "snapshot_id": snapshot["id"],
            }
        cursor = storage._conn.execute(
            "SELECT file_url, first_seen, original_filename, ordinal "
            "FROM weekly_snapshot_members WHERE snapshot_id = ? ORDER BY ordinal",
            (snapshot["id"],),
        )
        members = [
            {
                "url": str(row[0]),
                "first_seen": str(row[1]),
                "original_filename": row[2],
                "ordinal": int(row[3]),
            }
            for row in cursor.fetchall()
        ]
        metadata = dict(snapshot.get("metadata") or {})
        from ai_actuarial.rights_site import require, weekly_inputs

        if inputs := weekly_inputs(storage, snapshot, members):
            for lang in ("zh", "en"):
                require(
                    storage,
                    inputs,
                    ["send_text"],
                    target="local-editor",
                    language=lang,
                    expected_site="china",
                )
        guide_owner = {
            "snapshot_id": str(snapshot["id"]),
            "guide_generated_at": str(explanation_row["generated_at"]),
        }
        projections = metadata.get(_WEEKLY_RECOMMENDATION_CARD_FIELD)
        if metadata.get(_WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD) != guide_owner:
            files, offset = [], 0
            while offset < int(snapshot["file_count"]):
                page, _total = storage.list_weekly_snapshot_files(
                    snapshot_id=str(snapshot["id"]), limit=500, offset=offset
                )
                if not page:
                    break
                files.extend(page)
                offset += len(page)
            file_by_url = {str(item["url"]): item for item in files}
        else:
            file_by_url = {}
        guide_urls = _weekly_guide_urls(str(explanation_row["explanation_en"]))[:3]
        member_by_guide_url = {
            _weekly_guide_url(member["url"]): member["url"] for member in members
        }
        member_by_url = {member["url"]: member for member in members}
        recommended_urls = [member_by_guide_url.get(url) for url in guide_urls]
        if any(url is None for url in recommended_urls):
            raise ValueError("weekly guide recommendation is not a current snapshot member")
        if metadata.get(_WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD) != guide_owner:
            projections = []
            for url in recommended_urls:
                item = file_by_url.get(url)
                if item is None:
                    raise ValueError("weekly recommendation is absent from its published snapshot")
                member = member_by_url[url]
                projections.append(
                    {
                        "url": url,
                        "first_seen": member["first_seen"],
                        "original_filename": member["original_filename"],
                        **{
                            key: item.get(key)
                            for key in (
                                "title",
                                "category",
                                "keywords",
                                "summary",
                                "bilingual_metadata",
                            )
                        },
                    }
                )
        metadata[_WEEKLY_RECOMMENDATION_CARD_FIELD] = projections
        metadata[_WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD] = guide_owner
        bundle = {
            "schema_version": 1,
            "snapshot": {
                key: snapshot.get(key) for key in _WEEKLY_SNAPSHOT_FIELDS if key != "metadata"
            }
            | {"metadata": metadata},
            "members": members,
            "explanation": {key: explanation_row.get(key) for key in _WEEKLY_EXPLANATION_FIELDS},
        }
        validate_weekly_publication_bundle(bundle)
        return {
            "schema_version": 1,
            "target": "china",
            "status": "ready",
            "snapshot_id": snapshot["id"],
            "bundle": bundle,
            "bundle_sha256": weekly_publication_bundle_sha256(bundle),
        }
    finally:
        storage.close()


def _weekly_sync_row(connection: Any, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
    cursor = connection.execute(sql, params)
    row = cursor.fetchone()
    if row is None:
        return None
    return dict(zip([column[0] for column in cursor.description], row))


def _weekly_json_object(value: Any, field: str) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or "{}"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"stored weekly {field} JSON is invalid") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"stored weekly {field} must be an object")
    return decoded


def _weekly_snapshot_values(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "period_start": row["period_start"],
        "period_end": row["period_end"],
        "generated_at": row["generated_at"],
        "status": row["status"],
        "file_count": int(row["file_count"]),
        "summary_markdown": row["summary_markdown"],
        "metadata": _weekly_json_object(row["metadata_json"], "snapshot metadata"),
    }


def _weekly_member_values(
    connection: Any, snapshot_id: str, *, lock: bool = False
) -> list[dict[str, Any]]:
    cursor = connection.execute(
        "SELECT file_url, first_seen, original_filename, ordinal FROM weekly_snapshot_members "
        "WHERE snapshot_id = ? ORDER BY ordinal" + (" FOR UPDATE" if lock else ""),
        (snapshot_id,),
    )
    return [
        {
            "url": str(row[0]),
            "first_seen": str(row[1]),
            "original_filename": row[2],
            "ordinal": int(row[3]),
        }
        for row in cursor.fetchall()
    ]


def _weekly_explanation_values(
    connection: Any, snapshot_id: str, *, lock: bool = False
) -> dict[str, Any] | None:
    suffix = " FOR UPDATE" if lock else ""
    row = _weekly_sync_row(
        connection,
        "SELECT snapshot_id, input_fingerprint, explanation_zh, explanation_en, provider, model, "
        "prompt_version, generated_at, status, error, coverage_json FROM weekly_explanations "
        "WHERE snapshot_id = ?" + suffix,
        (snapshot_id,),
    )
    if row is None:
        return None
    return {
        key: (
            _weekly_json_object(row["coverage_json"], "explanation coverage")
            if key == "coverage"
            else row[key]
        )
        for key in _WEEKLY_EXPLANATION_FIELDS
    }


def _weekly_base_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metadata.items()
        if key
        not in {
            _WEEKLY_RECOMMENDATION_CARD_FIELD,
            _WEEKLY_RECOMMENDATION_CARD_OWNER_FIELD,
            "collection_catalog_week_v1",
            "collection_material_intake_v1",
        }
    }


def _weekly_explanation_revision(explanation: dict[str, Any] | None) -> dict[str, Any] | None:
    if explanation is None:
        return None
    normalized = dict(explanation)
    if normalized.get("status") == "complete":
        coverage = dict(normalized.get("coverage") or {})
        coverage.pop("last_failed_attempt", None)
        normalized["coverage"] = coverage
    return normalized


def _weekly_explanation_matches(current: dict[str, Any] | None, expected: dict[str, Any]) -> bool:
    return _weekly_explanation_revision(current) == _weekly_explanation_revision(expected)


def _weekly_insert_explanation(connection: Any, explanation: dict[str, Any]) -> None:
    connection.execute(
        "INSERT INTO weekly_explanations (snapshot_id, input_fingerprint, explanation_zh, "
        "explanation_en, provider, model, prompt_version, generated_at, status, error, coverage_json, "
        "claim_fingerprint, claim_token, claim_expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'complete', ?, ?, '', '', '')",
        (
            explanation["snapshot_id"],
            explanation["input_fingerprint"],
            explanation["explanation_zh"],
            explanation["explanation_en"],
            explanation["provider"],
            explanation["model"],
            explanation["prompt_version"],
            explanation["generated_at"],
            explanation["error"],
            _canonical_json(explanation["coverage"]),
        ),
    )


def _weekly_update_explanation(connection: Any, explanation: dict[str, Any]) -> None:
    connection.execute(
        "UPDATE weekly_explanations SET input_fingerprint = ?, explanation_zh = ?, "
        "explanation_en = ?, provider = ?, model = ?, prompt_version = ?, generated_at = ?, "
        "status = 'complete', error = ?, coverage_json = ?, claim_fingerprint = '', "
        "claim_token = '', claim_expires_at = '' WHERE snapshot_id = ?",
        (
            explanation["input_fingerprint"],
            explanation["explanation_zh"],
            explanation["explanation_en"],
            explanation["provider"],
            explanation["model"],
            explanation["prompt_version"],
            explanation["generated_at"],
            explanation["error"],
            _canonical_json(explanation["coverage"]),
            explanation["snapshot_id"],
        ),
    )


def _verify_weekly_publication(storage: Any, bundle: dict[str, Any], digest: str) -> dict[str, Any]:
    snapshot_id = bundle["snapshot"]["id"]
    snapshot = storage.get_weekly_snapshot(snapshot_id=snapshot_id, include_detail=True)
    if snapshot != bundle["snapshot"]:
        raise RuntimeError("weekly snapshot read-back differs from the canonical bundle")
    members = _weekly_member_values(storage._conn, snapshot_id)
    if members != bundle["members"]:
        raise RuntimeError("weekly membership read-back differs from the canonical bundle")
    explanation = storage.get_weekly_explanation(snapshot_id=snapshot_id)
    current = (
        {key: explanation.get(key) for key in _WEEKLY_EXPLANATION_FIELDS} if explanation else None
    )
    if not _weekly_explanation_matches(current, bundle["explanation"]):
        raise RuntimeError("weekly explanation read-back differs from the canonical bundle")
    summary = validate_weekly_publication_bundle(bundle)
    return {
        "schema_version": 1,
        "target": "china" if str(bundle.get("_source_target") or "") == "china" else "overseas",
        "status": "acknowledged",
        "snapshot_id": snapshot_id,
        "bundle_sha256": digest,
        "guide_generated_at": summary["guide_generated_at"],
        "card_projection_sha256": summary["card_projection_sha256"],
        "recommendation_urls": summary["recommendation_urls"],
    }


def apply_weekly_publication(
    payload: dict[str, Any], *, storage_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    target = payload.get("target")
    mode = payload.get("mode")
    if payload.get("schema_version") != 1 or mode not in {"freeze_source", "import_replica"}:
        raise ValueError("weekly publication import requires schema v1 and a supported mode")
    if target not in {"china", "overseas"} or (mode == "freeze_source") != (target == "china"):
        raise ValueError("weekly publication import mode does not match its target")
    bundle = payload.get("bundle")
    summary = validate_weekly_publication_bundle(bundle)
    digest = weekly_publication_bundle_sha256(bundle)
    if payload.get("bundle_sha256") != digest:
        raise ValueError("weekly publication bundle SHA-256 does not match its contents")
    if storage_factory is None:
        from ai_actuarial.storage import Storage

        storage_factory = getattr(Storage, "open_existing", None)
        if storage_factory is None:
            raise RuntimeError(
                "weekly publication requires the native non-initializing Storage opener"
            )
    storage = storage_factory()
    snapshot = bundle["snapshot"]
    explanation = bundle["explanation"]
    changed = False
    try:
        from ai_actuarial.rights_site import require, weekly_inputs

        if inputs := weekly_inputs(storage, snapshot, bundle["members"]):
            for lang in ("zh", "en"):
                require(
                    storage,
                    inputs,
                    ["publish_analysis", "publish_summary"],
                    language=lang,
                    audience="public",
                    expected_site=target,
                )
        with storage.transaction(immediate=True):
            storage._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                (f"weekly-snapshot:{summary['period_start']}:{summary['period_end']}",),
            )
            if mode == "import_replica" and summary["recommendation_urls"]:
                recommendation_urls = summary["recommendation_urls"]
                placeholders = ", ".join("?" for _ in recommendation_urls)
                existing_urls = {
                    str(row[0])
                    for row in storage._conn.execute(
                        "SELECT url FROM files WHERE deleted_at IS NULL "
                        f"AND url IN ({placeholders})",
                        tuple(recommendation_urls),
                    ).fetchall()
                }
                missing_urls = [url for url in recommendation_urls if url not in existing_urls]
                if missing_urls:
                    raise ValueError(
                        "Overseas is missing a non-deleted article row for weekly recommendation(s): "
                        + ", ".join(missing_urls)
                    )
            if mode == "freeze_source":
                current_row = _weekly_sync_row(
                    storage._conn,
                    "SELECT id, period_start, period_end, generated_at, status, file_count, "
                    "summary_markdown, metadata_json FROM weekly_snapshots WHERE id = ? FOR UPDATE",
                    (snapshot["id"],),
                )
                if current_row is None:
                    raise ValueError(
                        "canonical source snapshot disappeared before projection freeze"
                    )
                current_snapshot = _weekly_snapshot_values(current_row)
                current_explanation = _weekly_explanation_values(
                    storage._conn, snapshot["id"], lock=True
                )
                current_members = _weekly_member_values(storage._conn, snapshot["id"], lock=True)
                if (
                    current_snapshot["status"] != "published"
                    or any(
                        current_snapshot[key] != snapshot[key]
                        for key in (
                            "id",
                            "period_start",
                            "period_end",
                            "generated_at",
                            "status",
                            "file_count",
                            "summary_markdown",
                        )
                    )
                    or _weekly_base_metadata(current_snapshot["metadata"])
                    != _weekly_base_metadata(snapshot["metadata"])
                    or current_members != bundle["members"]
                    or not _weekly_explanation_matches(current_explanation, explanation)
                ):
                    raise ValueError(
                        "canonical China weekly publication changed after it was frozen"
                    )
                if current_snapshot["metadata"] != snapshot["metadata"]:
                    storage._conn.execute(
                        "UPDATE weekly_snapshots SET metadata_json = ? WHERE id = ?",
                        (_canonical_json(snapshot["metadata"]), snapshot["id"]),
                    )
                    changed = True
            else:
                latest = _weekly_sync_row(
                    storage._conn,
                    "SELECT id, period_end FROM weekly_snapshots WHERE status = 'published' "
                    "ORDER BY period_end DESC, generated_at DESC LIMIT 1 FOR UPDATE",
                    (),
                )
                if latest and str(latest["period_end"]) > str(snapshot["period_end"]):
                    raise ValueError("refusing to replace a newer Overseas weekly publication")
                current_row = _weekly_sync_row(
                    storage._conn,
                    "SELECT id, period_start, period_end, generated_at, status, file_count, "
                    "summary_markdown, metadata_json FROM weekly_snapshots "
                    "WHERE period_start = ? AND period_end = ? AND status = 'published' FOR UPDATE",
                    (snapshot["period_start"], snapshot["period_end"]),
                )
                if current_row and current_row["id"] == snapshot["id"]:
                    current_snapshot = _weekly_snapshot_values(current_row)
                    current_members = _weekly_member_values(
                        storage._conn, snapshot["id"], lock=True
                    )
                    current_explanation = _weekly_explanation_values(
                        storage._conn, snapshot["id"], lock=True
                    )
                    if (
                        any(
                            current_snapshot[key] != snapshot[key]
                            for key in (
                                "id",
                                "period_start",
                                "period_end",
                                "generated_at",
                                "status",
                                "file_count",
                                "summary_markdown",
                            )
                        )
                        or _weekly_base_metadata(current_snapshot["metadata"])
                        != _weekly_base_metadata(snapshot["metadata"])
                        or current_members != bundle["members"]
                        or current_explanation is None
                    ):
                        raise ValueError(
                            "same-ID Overseas weekly publication conflicts with the source"
                        )
                    if not _weekly_explanation_matches(current_explanation, explanation):
                        current_at = datetime.fromisoformat(
                            str(current_explanation["generated_at"]).replace("Z", "+00:00")
                        )
                        incoming_at = datetime.fromisoformat(
                            explanation["generated_at"].replace("Z", "+00:00")
                        )
                        if current_at >= incoming_at:
                            raise ValueError(
                                "refusing to overwrite an equal or newer Overseas guide"
                            )
                        _weekly_update_explanation(storage._conn, explanation)
                        changed = True
                    if current_snapshot["metadata"] != snapshot["metadata"]:
                        storage._conn.execute(
                            "UPDATE weekly_snapshots SET metadata_json = ? WHERE id = ?",
                            (_canonical_json(snapshot["metadata"]), snapshot["id"]),
                        )
                        changed = True
                else:
                    if current_row:
                        storage._conn.execute(
                            "UPDATE weekly_snapshots SET status = 'superseded' WHERE id = ?",
                            (current_row["id"],),
                        )
                    existing_id = _weekly_sync_row(
                        storage._conn,
                        "SELECT status FROM weekly_snapshots WHERE id = ? FOR UPDATE",
                        (snapshot["id"],),
                    )
                    if existing_id:
                        raise ValueError("canonical snapshot ID already exists in Overseas history")
                    storage._conn.execute(
                        "INSERT INTO weekly_snapshots (id, period_start, period_end, generated_at, "
                        "status, file_count, summary_markdown, metadata_json) "
                        "VALUES (?, ?, ?, ?, 'published', ?, ?, ?)",
                        (
                            snapshot["id"],
                            snapshot["period_start"],
                            snapshot["period_end"],
                            snapshot["generated_at"],
                            snapshot["file_count"],
                            snapshot["summary_markdown"],
                            _canonical_json(snapshot["metadata"]),
                        ),
                    )
                    storage._conn.executemany(
                        "INSERT INTO weekly_snapshot_members (snapshot_id, file_url, first_seen, "
                        "original_filename, ordinal) VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                snapshot["id"],
                                member["url"],
                                member["first_seen"],
                                member["original_filename"],
                                member["ordinal"],
                            )
                            for member in bundle["members"]
                        ],
                    )
                    _weekly_insert_explanation(storage._conn, explanation)
                    changed = True
        ack = _verify_weekly_publication(storage, bundle, digest)
        ack["target"] = target
        ack["status"] = "applied" if changed else "unchanged"
        return ack
    finally:
        storage.close()


def apply_aict_source_label_normalization(
    payload: dict[str, Any], *, storage_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    """Update only explicitly listed, active file/catalog display labels."""
    target = payload.get("target")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    records = payload.get("records")
    if not isinstance(records, list) or not 1 <= len(records) <= 100:
        raise ValueError("source-label normalization requires one to 100 records")
    normalized = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("source-label record must be an object")
        url, digest, expected = (
            record.get("url"),
            record.get("raw_sha256"),
            record.get("expected_source_site"),
        )
        if (
            not isinstance(url, str)
            or not url.strip()
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(expected, str)
            or not expected.strip()
            or _normalize_aict_display_name(expected) == expected
            or url in seen
        ):
            raise ValueError("source-label record identity or former name is malformed")
        seen.add(url)
        normalized.append(
            {
                "url": url,
                "raw_sha256": digest,
                "expected_source_site": expected,
                "source_site": _normalize_aict_display_name(expected),
            }
        )

    from ai_actuarial.source_registry import resolve_source
    from ai_actuarial.storage import Storage

    apply = payload.get("apply") is True
    storage = (
        storage_factory() if storage_factory else (Storage() if apply else Storage.open_read_only())
    )
    try:
        if not storage._conn.table_exists("catalog_items"):
            raise RuntimeError("catalog_items is required for source-label normalization")
        audit = []
        context = storage.transaction(immediate=True) if apply else nullcontext()
        with context:
            for record in normalized:
                suffix = " FOR UPDATE" if apply else ""
                file_cursor = storage._conn.execute(
                    "SELECT * FROM files WHERE url = ?" + suffix, (record["url"],)
                )
                file_row = file_cursor.fetchone()
                if file_row is None:
                    raise ValueError("target file is missing; refusing source-label update")
                file_values = dict(zip([column[0] for column in file_cursor.description], file_row))
                catalog_cursor = storage._conn.execute(
                    "SELECT * FROM catalog_items WHERE file_url = ?" + suffix, (record["url"],)
                )
                catalog_row = catalog_cursor.fetchone()
                if catalog_row is None:
                    raise ValueError("target catalog item is missing; refusing source-label update")
                catalog_values = dict(
                    zip([column[0] for column in catalog_cursor.description], catalog_row)
                )
                if file_values.get("sha256") != record["raw_sha256"]:
                    raise ValueError(
                        "target file raw SHA-256 changed; refusing source-label update"
                    )
                if record["raw_sha256"] not in {
                    catalog_values.get("sha256"),
                    catalog_values.get("file_sha256"),
                }:
                    raise ValueError(
                        "target catalog raw SHA-256 changed; refusing source-label update"
                    )
                if file_values.get("deleted_at") is not None:
                    raise ValueError("target file is deleted; refusing source-label update")
                old_file_site = file_values.get("source_site")
                old_catalog_site = catalog_values.get("source_site")
                if old_file_site != old_catalog_site:
                    raise ValueError("target file and catalog source labels disagree")
                if old_file_site not in {record["expected_source_site"], record["source_site"]}:
                    raise ValueError("target source label changed; refusing unreviewed update")
                effective_before = resolve_source(
                    storage._conn,
                    url=record["url"],
                    raw_source=old_file_site,
                    raw_sha256=record["raw_sha256"],
                )
                effective_after = resolve_source(
                    storage._conn,
                    url=record["url"],
                    raw_source=record["source_site"],
                    raw_sha256=record["raw_sha256"],
                )
                if effective_before != effective_after:
                    raise ValueError("source label would change the effective publisher key")
                changed = old_file_site != record["source_site"]
                backup = {
                    "file_id": file_values.get("id"),
                    "url": record["url"],
                    "raw_sha256": record["raw_sha256"],
                    "file_source_site": old_file_site,
                    "catalog_source_site": old_catalog_site,
                    "source_key": file_values.get("source_key"),
                    "deleted_at": file_values.get("deleted_at"),
                    "file_row_sha256": _hash(
                        json.dumps(
                            file_values, ensure_ascii=False, sort_keys=True, default=str
                        ).encode("utf-8")
                    ),
                    "catalog_row_sha256": _hash(
                        json.dumps(
                            catalog_values, ensure_ascii=False, sort_keys=True, default=str
                        ).encode("utf-8")
                    ),
                }
                if changed and apply:
                    before_ready = storage._ready_data_builder_metadata_snapshot(record["url"])
                    storage._conn.execute(
                        "UPDATE files SET source_site = ? WHERE url = ? AND sha256 = ? AND source_site = ?",
                        (record["source_site"], record["url"], record["raw_sha256"], old_file_site),
                    )
                    storage._conn.execute(
                        "UPDATE catalog_items SET source_site = ? WHERE file_url = ? AND source_site = ?",
                        (record["source_site"], record["url"], old_catalog_site),
                    )
                    affected_ready = storage._mark_ready_data_builder_metadata_change(
                        file_url=record["url"], before=before_ready
                    )
                else:
                    affected_ready = ()
                check_file = storage._conn.execute(
                    "SELECT * FROM files WHERE url = ?", (record["url"],)
                )
                current_file = dict(
                    zip([column[0] for column in check_file.description], check_file.fetchone())
                )
                check_catalog = storage._conn.execute(
                    "SELECT * FROM catalog_items WHERE file_url = ?", (record["url"],)
                )
                current_catalog = dict(
                    zip(
                        [column[0] for column in check_catalog.description],
                        check_catalog.fetchone(),
                    )
                )
                expected_current_site = record["source_site"] if apply else old_file_site
                if (
                    current_file.get("source_site") != expected_current_site
                    or current_catalog.get("source_site") != expected_current_site
                    or current_file.get("source_key") != file_values.get("source_key")
                    or current_file.get("deleted_at") is not None
                    or current_file.get("sha256") != record["raw_sha256"]
                    or any(
                        current_file.get(key) != value
                        for key, value in file_values.items()
                        if key != "source_site"
                    )
                    or any(
                        current_catalog.get(key) != value
                        for key, value in catalog_values.items()
                        if key != "source_site"
                    )
                ):
                    raise RuntimeError(
                        "source-label update changed an unapproved file/catalog field"
                    )
                audit.append(
                    {
                        "url": record["url"],
                        "raw_sha256": record["raw_sha256"],
                        "source_site_before": old_file_site,
                        "source_site_after": current_file["source_site"],
                        "source_key_before": file_values.get("source_key"),
                        "source_key_after": current_file.get("source_key"),
                        "effective_publisher_key": effective_before,
                        "backup": backup,
                        "file_label_only": True,
                        "catalog_label_only": True,
                        "file_row_unchanged_except_source_site": True,
                        "catalog_row_unchanged_except_source_site": True,
                        "ready_affected_kbs": sorted(affected_ready),
                        "status": (
                            "updated"
                            if changed and apply
                            else "would_update"
                            if changed
                            else "unchanged"
                        ),
                    }
                )
        return {"schema_version": 1, "target": target, "apply": apply, "records": audit}
    finally:
        storage.close()


def _pending_derivative_identities(storage, urls):
    scope = "AND c.file_url=ANY(?)" if urls else "LIMIT 1"
    params = (
        (_DERIVATIVE_PENDING_PIPELINE, sorted(urls)) if urls else (_DERIVATIVE_PENDING_PIPELINE,)
    )
    rows = storage._conn.execute(
        "SELECT c.file_url,c.sha256 FROM catalog_items c "
        "JOIN files f ON (f.url,f.sha256)=(c.file_url,c.sha256) "
        "WHERE f.deleted_at IS NULL AND c.pipeline_version=? " + scope,
        params,
    ).fetchall()
    return {(url, sha) for url, sha in rows}


def _require_article_delivery(storage, item, target):
    from ai_actuarial.rights_site import require

    inputs = [(item["url"], item["raw_sha256"])]
    for lang in ("zh", "en"):
        require(
            storage,
            inputs,
            ["save"],
            language=lang,
            expected_site=target,
            expected_revision=item.get("rights_revision"),
        )
        require(
            storage,
            inputs,
            ["title", "source_link", "publish_summary"],
            audience="public",
            language=lang,
            expected_site=target,
        )


def apply_batch(
    payload: dict[str, Any],
    *,
    runtime_factory: Callable[[], Any] | None = None,
    storage_factory: Callable[..., Any] | None = None,
    manager_factory: Callable[[Any], Any] | None = None,
    ready_builder: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    target = str(payload.get("target") or "")
    if target not in {"china", "overseas"}:
        raise ValueError("target must be china or overseas")
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list) or len(raw_items) > MAX_BATCH_ITEMS:
        raise ValueError("target batch exceeds its item limit")
    ready_pending = bool(payload.get("ready_pending"))
    raw_ready_checks = payload.get("ready_checks", [])
    if not isinstance(raw_ready_checks, list) or len(raw_ready_checks) > MAX_BATCH_ITEMS:
        raise ValueError("target Ready checks exceed the item limit or are invalid")
    if raw_ready_checks and (raw_items or not ready_pending):
        raise ValueError("target Ready checks require a Ready-only retry")
    ready_checks: set[tuple[str, str]] = set()
    for check in raw_ready_checks:
        if not isinstance(check, (list, tuple)) or len(check) != 2:
            raise ValueError("target Ready check requires a URL and source SHA-256")
        url, digest = check
        if (
            not isinstance(url, str)
            or not url.startswith(("https://", "http://"))
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("target Ready check requires a URL and source SHA-256")
        ready_checks.add((url, digest))
    approved_categories = payload.get("approved_categories")
    if not isinstance(approved_categories, list) or not approved_categories:
        raise ValueError("target payload requires the current canonical category registry")
    items = [
        _normalize_item(
            item, target, approved_categories, derivative=bool(payload.get("original_derivative"))
        )
        for item in raw_items
    ]
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    if payload.get("preview_only"):
        profiles = _read_target_profiles(runtime, target)
        from ai_actuarial.capacity import capacity_status

        capacity = capacity_status(path="/", threshold_percent=80.0)
        return {
            "schema_version": 1,
            "target": target,
            "preview_only": True,
            "knowledge_bases": profiles,
            "capacity": capacity,
            "acknowledgements": [],
            "failures": [],
            "ready_status": "not_required",
            "ready_error": None,
            "ready": {},
        }
    if storage_factory is None:
        from ai_actuarial.storage import Storage

        storage_factory = Storage
    if manager_factory is None:
        from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager

        manager_factory = KnowledgeBaseManager

    config = runtime._load_site_config()
    db_path = runtime._resolve_db_path(config)
    storage = storage_factory(db_path, data_root=runtime.data_root)
    try:
        from ai_actuarial.rights_site import require

        for item in items:
            _check_source_identity(storage, item)
        manager = manager_factory(storage)
        knowledge_bases = _target_knowledge_bases(manager, target)
        if proof := payload.get("original_derivative"):
            if len(items) != 1 or not items[0].get("requires_derivative_repair"):
                raise ValueError("one reviewed original derivative is required")
            return _apply_original_derivative(
                runtime, storage, knowledge_bases, target, items[0], proof
            )
        from ai_actuarial.capacity import capacity_status

        capacity = capacity_status(path="/", threshold_percent=80.0)
        data_root = Path(runtime.data_root)
        pending_urls = _read_pending_ready(data_root, target)
        queued_urls = {url for urls in pending_urls.values() for url in urls}
        checked_urls = {url for url, _ in ready_checks}
        requested_urls = queued_urls | checked_urls | {item["url"] for item in items}
        derivative_originals = (
            _pending_derivative_identities(storage, requested_urls)
            if requested_urls or ready_pending
            else set()
        )
        derivative_urls = {url for url, _ in derivative_originals}
        # A normal arrival for a different original at this URL has its own binding.
        derivative_urls.difference_update(
            item["url"]
            for item in items
            if (item["url"], item["raw_sha256"]) not in derivative_originals
        )
        derivative_ready_blocked = bool(
            derivative_urls & queued_urls
            or derivative_originals & ready_checks
            or (ready_pending and derivative_originals and not requested_urls)
        )
        ready_checks.difference_update(derivative_originals)
        if derivative_ready_blocked and not (
            queued_urls - derivative_urls or ready_checks or items
        ):
            ready_pending = False
        acknowledgements: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        metadata_ready_pending = False
        for item in items:
            try:
                _require_article_delivery(storage, item, target)
            except Exception as exc:
                failures.append({"url": item["url"], "error": str(exc)})
                continue
            if (item["url"], item["raw_sha256"]) in derivative_originals:
                failures.append(
                    {
                        "url": item["url"],
                        "error": "original derivative requires its reviewed preview",
                    }
                )
                continue
            was_pending = any(item["url"] in urls for urls in pending_urls.values())
            already_current = _existing_is_current(storage, item, list(knowledge_bases))
            content_current = _existing_content_and_memberships_current(
                storage, item, list(knowledge_bases)
            )
            # Record the intended URL before the item transaction. If the
            # process stops after the file acknowledgement, a restart still
            # knows it must finish native chunk/embed/bind work before Ready.
            if not already_current or was_pending:
                if not content_current or was_pending:
                    pending_urls = _add_pending_ready(
                        data_root, target, list(knowledge_bases), [item["url"]]
                    )
            try:
                with (
                    storage.transaction(immediate=True)
                    if item.get("registry_version") is not None
                    else nullcontext()
                ):
                    if item.get("registry_version") is not None:
                        storage._conn.execute(
                            "SELECT pg_advisory_xact_lock_shared(hashtextextended(current_schema() || ':source_registry', 0))"
                        )
                        _check_source_identity(storage, item)
                    ack, needs_chunks = _write_item(
                        storage, manager, item, data_root, list(knowledge_bases)
                    )
                acknowledgements.append(ack)
                metadata_ready_pending = metadata_ready_pending or (
                    not needs_chunks and ack.get("status") == "written"
                )
            except Exception as exc:  # per-item isolation preserves earlier acknowledgements
                if not was_pending:
                    for kb_id in knowledge_bases:
                        _clear_pending_ready(data_root, target, kb_id, [item["url"]])
                    pending_urls = _read_pending_ready(data_root, target)
                failures.append({"url": item["url"], "error": str(exc)})

        ready: dict[str, Any] = {}
        ready_errors: dict[str, str] = {}
        ready_evidence: dict[str, list[str]] = {}
        if (
            not any(set(urls) - derivative_urls for urls in pending_urls.values())
            and not metadata_ready_pending
        ):
            articles = (
                ready_checks
                if ready_pending
                else {(ack["url"], ack["raw_sha256"]) for ack in acknowledgements}
            )
            confirmed = (
                _confirm_target_ready(storage, knowledge_bases, articles) if articles else {}
            )
            if confirmed.keys() == knowledge_bases.keys():
                ready = confirmed
        if not ready:
            builder = ready_builder or _refresh_ready
            for kb_id, kb in knowledge_bases.items():
                urls = [url for url in pending_urls.get(kb_id, []) if url not in derivative_urls]
                if not urls and not ready_pending and not metadata_ready_pending:
                    continue
                try:
                    for url in urls:
                        require(storage, [(url, None)], ["embed"], expected_site=target)
                    ready[kb_id] = builder(runtime, storage, kb, urls)
                except Exception as exc:
                    ready_errors[kb_id] = str(exc)
                    if isinstance(exc, _NativeTaskFailure):
                        ready_evidence[kb_id] = exc.diagnostic_evidence
            if ready_checks and not ready_errors:
                confirmed = _confirm_target_ready(storage, knowledge_bases, ready_checks)
                ready_errors = {
                    kb_id: "active Ready publication does not confirm every requested URL and SHA-256"
                    for kb_id in knowledge_bases.keys() - confirmed.keys()
                }
                for kb_id, publication in confirmed.items():
                    ready[kb_id]["confirmed_publication"] = publication
        if derivative_ready_blocked:
            for kb_id in knowledge_bases:
                ready_errors.setdefault(
                    kb_id, "original derivative Ready requires its reviewed preview"
                )
        ready_ok = bool(ready) and not ready_errors
        ready_status = "succeeded" if ready_ok else ("failed" if ready_errors else "not_required")
        pending_after = _read_pending_ready(data_root, target)
        return {
            "schema_version": 1,
            "target": target,
            "knowledge_bases": {
                kb_id: {
                    "embedding_provider": str(kb.embedding_provider),
                    "embedding_model": str(kb.embedding_model),
                    "embedding_dimension": int(kb.embedding_dimension or 0),
                    "embedding_identity_key": str(kb.embedding_identity_key),
                }
                for kb_id, kb in knowledge_bases.items()
            },
            "capacity": capacity,
            "acknowledgements": acknowledgements,
            "failures": failures,
            "ready_status": ready_status,
            "ready_error": ready_errors or None,
            "ready_evidence": ready_evidence or None,
            "ready": ready,
            "pending_ready_urls": pending_after,
        }
    finally:
        storage.close()


class _InterpretationTargetFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _article_interpretation_database(runtime: Any):
    from ai_actuarial.postgres import (
        POSTGRES_SCHEMA_VERSION,
        PostgresConnection,
        postgresql_schema_status,
    )

    database = runtime._resolve_db_path(runtime._load_site_config())
    status = postgresql_schema_status(database)
    if (
        not status.get("success")
        or status.get("state") != "current"
        or int(status.get("database", {}).get("schema_version") or 0) != POSTGRES_SCHEMA_VERSION
    ):
        raise _InterpretationTargetFailure("app_schema_not_current")
    probe = PostgresConnection(database, read_only=True)
    try:
        required = {
            "article_interpretations",
            "article_interpretation_rounds",
            "article_interpretation_state",
        }
        if not all(probe.table_exists(name) for name in required):
            raise _InterpretationTargetFailure("article_interpretation_schema_missing")
    finally:
        probe.close()
    return database


def _interpretation_identity(draft: dict[str, Any]) -> dict[str, str]:
    fields = (
        "interpretation_id",
        "file_url",
        "raw_sha256",
        "markdown_sha256",
        "prompt_version",
        "input_fingerprint",
    )
    if not isinstance(draft.get("source_key"), str) or not draft["source_key"]:
        raise _InterpretationTargetFailure("canonical_source_missing")
    if not isinstance(draft.get("content_key"), str):
        raise _InterpretationTargetFailure("interpretation_identity_invalid")
    if any(not isinstance(draft.get(field), str) or not draft[field] for field in fields):
        raise _InterpretationTargetFailure("interpretation_identity_invalid")
    if any(
        not re.fullmatch(r"[0-9a-f]{64}", draft[field])
        for field in ("raw_sha256", "markdown_sha256", "input_fingerprint")
    ):
        raise _InterpretationTargetFailure("interpretation_identity_invalid")
    parsed = urlsplit(draft["file_url"])
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise _InterpretationTargetFailure("interpretation_identity_invalid")
    if (
        draft.get("status") != "ready"
        or not str(draft.get("title_zh") or "").strip()
        or not str(draft.get("body_markdown_zh") or "").strip()
    ):
        raise _InterpretationTargetFailure("interpretation_not_ready")
    coverage = draft.get("coverage")
    if (
        not isinstance(coverage, dict)
        or not isinstance(coverage.get("evidence"), list)
        or len(coverage["evidence"]) < 5
    ):
        raise _InterpretationTargetFailure("interpretation_validation_evidence_missing")
    from ai_actuarial.article_interpretations import _hash as article_hash
    from ai_actuarial.article_interpretations import _json

    expected_input = article_hash(_json({"messages": draft.get("messages"), "coverage": coverage}))
    if (
        expected_input != draft["input_fingerprint"]
        or article_hash(draft["raw_sha256"] + draft["markdown_sha256"]) != draft["content_key"]
    ):
        raise _InterpretationTargetFailure("interpretation_identity_conflict")
    revision = draft.get("manual_edit_revision")
    if revision is not None and (
        not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision)
    ):
        raise _InterpretationTargetFailure("interpretation_identity_invalid")
    return {
        **{field: draft[field] for field in fields},
        **({"manual_edit_revision": revision} if revision else {}),
        "draft_sha256": _hash(_canonical_json(draft).encode("utf-8")),
    }


def _interpretation_source_identity(
    identity: dict[str, str], draft: dict[str, Any]
) -> dict[str, str]:
    return {
        "interpretation_id": identity["interpretation_id"],
        "file_url": identity["file_url"],
        "raw_sha256": identity["raw_sha256"],
        "markdown_sha256": identity["markdown_sha256"],
        "content_key": draft["content_key"],
        "input_fingerprint": identity["input_fingerprint"],
        **(
            {"manual_edit_revision": identity["manual_edit_revision"]}
            if identity.get("manual_edit_revision")
            else {}
        ),
    }


def _interpretation_current_row(connection: Any, identity: dict[str, str], source_key: str) -> None:
    from ai_actuarial.article_interpretations import _identity, _load_file, _visible

    row = _load_file(connection, identity["file_url"])
    if not row:
        raise _InterpretationTargetFailure("source_missing")
    if not _visible(row) or _identity(row) != {
        "file_url": identity["file_url"],
        "raw_sha256": identity["raw_sha256"],
        "markdown_sha256": identity["markdown_sha256"],
    }:
        raise _InterpretationTargetFailure("source_version_stale")
    source = connection.execute(
        "SELECT status FROM canonical_sources WHERE source_key=?", (source_key,)
    ).fetchone()
    if not source or source[0] != "active":
        raise _InterpretationTargetFailure("canonical_source_missing")


def _interpretation_locale_projection(draft: dict[str, Any], locale: str) -> dict[str, str]:
    if locale == "zh":
        title = draft.get("title_zh")
        body = draft.get("body_markdown_zh")
        summary = draft.get("short_reason") or ""
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(body, str)
            or not body.strip()
            or not isinstance(summary, str)
        ):
            raise _InterpretationTargetFailure("interpretation_reader_fields_missing")
        return {"locale": "zh", "title": title, "summary": summary, "body": body}
    if locale == "en":
        translation = draft.get("english_translation")
        if not isinstance(translation, dict) or translation.get("status") != "ready":
            raise _InterpretationTargetFailure("interpretation_locale_not_ready")
        title = translation.get("title_en")
        body = translation.get("body_markdown_en")
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(body, str)
            or not body.strip()
        ):
            raise _InterpretationTargetFailure("interpretation_reader_fields_missing")
        return {"locale": "en", "title": title, "body": body}
    raise _InterpretationTargetFailure("interpretation_locale_invalid")


def _interpretation_locale_digest(draft: dict[str, Any], locale: str) -> str:
    return _hash(_canonical_json(_interpretation_locale_projection(draft, locale)).encode("utf-8"))


def _interpretation_source_projection_digest(draft: dict[str, Any]) -> str:
    projection = dict(draft)
    projection.pop("english_translation", None)
    return _hash(_canonical_json(projection).encode("utf-8"))


def _interpretation_reader_fields(draft: dict[str, Any], locale: str) -> dict[str, Any]:
    projection = _interpretation_locale_projection(draft, locale)
    body = projection["body"]
    result: dict[str, Any] = {
        "locale": locale,
        "title": projection["title"],
        "body_chars": len(body),
        "body_sha256": _hash(body.encode("utf-8")),
    }
    if locale == "zh":
        summary = projection["summary"]
        result.update(
            summary_chars=len(summary),
            summary_sha256=_hash(summary.encode("utf-8")),
        )
    else:
        result["status"] = "ready"
    return result


def read_article_interpretation_target(payload, *, runtime_factory=None):
    """Reconcile ambiguous delivery without relaying or updating the original draft."""
    from ai_actuarial.postgres import PostgresConnection
    from ai_actuarial.rights_site import require
    from ai_actuarial.task_runtime import NativeTaskRuntime

    identity = payload["source_identity"]
    locale, target = payload["locale"], payload["target"]
    if target not in {"china", "overseas"} or locale not in {"zh", "en"}:
        raise _InterpretationTargetFailure("target_invalid")
    runtime = (runtime_factory or NativeTaskRuntime)()
    connection = PostgresConnection(_article_interpretation_database(runtime), read_only=True)
    try:
        require(
            connection,
            [(identity["file_url"], identity["raw_sha256"])],
            ["publish_analysis" if locale == "zh" else "publish_translation"],
            audience="public",
            language=locale,
            expected_site=target,
        )
        row = connection.execute(
            "SELECT status,payload_json FROM article_interpretations WHERE interpretation_id=?",
            (identity["interpretation_id"],),
        ).fetchone()
        result = {
            "schema_version": 1,
            "source_identity": identity,
            "locale": locale,
            "target": target,
        }
        if not row:
            return {**result, "status": "missing"}
        draft = dict(row[1])
        if (
            row[0] != "ready"
            or _interpretation_source_identity(_interpretation_identity(draft), draft) != identity
        ):
            raise _InterpretationTargetFailure("interpretation_identity_conflict")
        _interpretation_current_row(connection, identity, str(draft.get("source_key") or ""))
        if locale == "en" and not draft.get("english_translation"):
            return {**result, "status": "missing"}
        return {
            **result,
            "status": "verified",
            "locale_digest": _interpretation_locale_digest(draft, locale),
            "reader_fields": _interpretation_reader_fields(draft, locale),
            "draft_sha256": _interpretation_source_projection_digest(draft)
            if locale == "zh"
            else _interpretation_identity(draft)["draft_sha256"],
        }
    finally:
        connection.close()


def apply_article_interpretation(
    payload: dict[str, Any], *, runtime_factory: Callable[[], Any] | None = None
) -> dict:
    target = str(payload.get("target") or "")
    if target not in {"china", "overseas"}:
        raise _InterpretationTargetFailure("target_invalid")
    locale = payload.get("locale")
    if locale not in {"zh", "en"}:
        raise _InterpretationTargetFailure("interpretation_locale_invalid")
    draft = payload.get("draft")
    if not isinstance(draft, dict):
        raise _InterpretationTargetFailure("interpretation_not_ready")
    identity = _interpretation_identity(draft)
    source_identity = _interpretation_source_identity(identity, draft)
    source_projection_digest = _interpretation_source_projection_digest(draft)
    locale_digest = _interpretation_locale_digest(draft, locale)
    reader_fields = _interpretation_reader_fields(draft, locale)
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    database = _article_interpretation_database(runtime)
    from ai_actuarial.capacity import capacity_status
    from ai_actuarial.postgres import PostgresConnection

    if capacity_status(path="/", threshold_percent=80.0).get("blocked", True):
        raise _InterpretationTargetFailure("target_capacity_blocked")
    connection = PostgresConnection(database, read_only=target == "china")
    try:
        from ai_actuarial.rights_site import require

        require(
            connection,
            [(identity["file_url"], identity["raw_sha256"])],
            ["publish_analysis" if locale == "zh" else "publish_translation"],
            language=locale,
            expected_site=target,
            audience="public",
            expected_revision=payload.get("rights_revision"),
        )
        stored_before = None
        zh_digest_before = None
        if target == "china":
            _interpretation_current_row(connection, identity, str(draft.get("source_key") or ""))
            status = "verified"
        else:
            connection.execute("BEGIN")
            try:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?,0))",
                    ("file:" + identity["file_url"],),
                )
                _interpretation_current_row(
                    connection, identity, str(draft.get("source_key") or "")
                )
                existing = connection.execute(
                    "SELECT interpretation_id,file_url,raw_sha256,markdown_sha256,content_key,"
                    "input_fingerprint,status,payload_json FROM article_interpretations "
                    "WHERE interpretation_id=? OR input_fingerprint=? "
                    "OR (content_key=? AND status='ready')",
                    (
                        identity["interpretation_id"],
                        identity["input_fingerprint"],
                        draft.get("content_key", ""),
                    ),
                ).fetchall()
                if existing:
                    if len(existing) != 1 or tuple(existing[0][:7]) != (
                        source_identity["interpretation_id"],
                        source_identity["file_url"],
                        source_identity["raw_sha256"],
                        source_identity["markdown_sha256"],
                        source_identity["content_key"],
                        source_identity["input_fingerprint"],
                        "ready",
                    ):
                        raise _InterpretationTargetFailure("interpretation_identity_conflict")
                    stored_before = dict(existing[0][7])
                    zh_digest_before = _interpretation_locale_digest(stored_before, "zh")
                else:
                    if locale == "en":
                        raise _InterpretationTargetFailure("interpretation_chinese_locale_missing")
                    chinese_draft = dict(draft)
                    chinese_draft.pop("english_translation", None)
                    connection.execute(
                        "INSERT INTO article_interpretations(interpretation_id,file_url,raw_sha256,"
                        "markdown_sha256,content_key,source_key,input_fingerprint,status,payload_json) "
                        "VALUES (?,?,?,?,?,?,?,'ready',?::jsonb)",
                        (
                            identity["interpretation_id"],
                            identity["file_url"],
                            identity["raw_sha256"],
                            identity["markdown_sha256"],
                            draft["content_key"],
                            draft["source_key"],
                            identity["input_fingerprint"],
                            _canonical_json(chinese_draft),
                        ),
                    )
                    stored_before = chinese_draft
                    zh_digest_before = _interpretation_locale_digest(stored_before, "zh")
                if zh_digest_before != _interpretation_locale_digest(draft, "zh"):
                    raise _InterpretationTargetFailure("interpretation_chinese_locale_conflict")
                if (
                    _interpretation_source_projection_digest(stored_before)
                    != source_projection_digest
                ):
                    raise _InterpretationTargetFailure("interpretation_source_projection_conflict")
                if locale == "zh":
                    status = "already_present" if existing else "inserted"
                else:
                    existing_translation = stored_before.get("english_translation")
                    if (
                        isinstance(existing_translation, dict)
                        and existing_translation.get("status") == "ready"
                    ):
                        existing_en_digest = _interpretation_locale_digest(stored_before, "en")
                        if existing_en_digest != locale_digest:
                            raise _InterpretationTargetFailure(
                                "interpretation_english_locale_conflict"
                            )
                        status = "already_present"
                    else:
                        connection.execute(
                            "UPDATE article_interpretations SET payload_json=jsonb_set("
                            "payload_json,'{english_translation}',?::jsonb,true), "
                            "updated_at=CURRENT_TIMESTAMP WHERE interpretation_id=? "
                            "AND file_url=? AND raw_sha256=? AND markdown_sha256=? "
                            "AND content_key=? AND input_fingerprint=? AND status='ready'",
                            (
                                _canonical_json(draft["english_translation"]),
                                source_identity["interpretation_id"],
                                source_identity["file_url"],
                                source_identity["raw_sha256"],
                                source_identity["markdown_sha256"],
                                source_identity["content_key"],
                                source_identity["input_fingerprint"],
                            ),
                        )
                        status = "updated"
                connection.commit()
            except _InterpretationTargetFailure:
                connection.rollback()
                raise
            except Exception:
                connection.rollback()
                raise _InterpretationTargetFailure("interpretation_target_write_failed") from None
        stored = connection.execute(
            "SELECT interpretation_id,file_url,raw_sha256,markdown_sha256,content_key,"
            "input_fingerprint,status,payload_json FROM article_interpretations "
            "WHERE interpretation_id=?",
            (source_identity["interpretation_id"],),
        ).fetchone()
        expected_row = (
            source_identity["interpretation_id"],
            source_identity["file_url"],
            source_identity["raw_sha256"],
            source_identity["markdown_sha256"],
            source_identity["content_key"],
            source_identity["input_fingerprint"],
            "ready",
        )
        if not stored:
            raise _InterpretationTargetFailure(
                "china_interpretation_missing"
                if target == "china"
                else "interpretation_target_readback_missing"
            )
        stored_draft = dict(stored[7])
        if tuple(stored[:7]) != expected_row:
            raise _InterpretationTargetFailure(
                "china_interpretation_identity_mismatch"
                if target == "china"
                else "interpretation_identity_conflict"
            )
        stored_identity = _interpretation_source_identity(
            _interpretation_identity(stored_draft), stored_draft
        )
        if stored_identity != source_identity:
            raise _InterpretationTargetFailure("interpretation_identity_conflict")
        if _interpretation_source_projection_digest(stored_draft) != source_projection_digest:
            raise _InterpretationTargetFailure("interpretation_source_projection_readback_mismatch")
        zh_digest_after = _interpretation_locale_digest(stored_draft, "zh")
        if zh_digest_after != _interpretation_locale_digest(draft, "zh"):
            raise _InterpretationTargetFailure("interpretation_chinese_locale_readback_mismatch")
        if locale == "en":
            if zh_digest_before is not None and zh_digest_after != zh_digest_before:
                raise _InterpretationTargetFailure("interpretation_chinese_locale_changed")
            if _interpretation_locale_digest(stored_draft, "en") != locale_digest:
                raise _InterpretationTargetFailure(
                    "interpretation_english_locale_readback_mismatch"
                )
        elif _interpretation_locale_digest(stored_draft, "zh") != locale_digest:
            raise _InterpretationTargetFailure("interpretation_chinese_locale_readback_mismatch")
        reader_fields = _interpretation_reader_fields(stored_draft, locale)
        return {
            "schema_version": 1,
            "target": target,
            "status": status,
            "identity": identity,
            "source_identity": source_identity,
            "locale": locale,
            "locale_digest": locale_digest,
            "draft_sha256": identity["draft_sha256"],
            "reader_fields": reader_fields,
        }
    finally:
        connection.close()


class _ArticleInterpretationStreamFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _interpretation_stream_emit(output_stream: Any, value: dict[str, Any]) -> None:
    encoded = _canonical_json(value).encode("utf-8")
    if len(encoded) > MAX_INTERPRETATION_EVENT_BYTES:
        raise _ArticleInterpretationStreamFailure("stream_event_too_large")
    try:
        output_stream.write(encoded.decode("utf-8") + "\n")
        output_stream.flush()
    except (BrokenPipeError, OSError):
        from ai_actuarial.article_interpretations import ArticleStreamInterrupted

        raise ArticleStreamInterrupted() from None


class _ArticleInterpretationPromptStream:
    def __init__(self, runtime: Any, input_stream: Any, output_stream: Any) -> None:
        self.runtime = runtime
        self.input_stream = input_stream
        self.output_stream = output_stream
        self.stage = "generation"
        self.prompts = 0
        self.last_call_metadata = {}

    async def generate(self, messages: list[dict[str, str]], *, deadline: float) -> str:
        from ai_actuarial.article_interpretations import (
            ArticleStreamInterrupted,
            ArticleStreamProviderError,
        )

        self.prompts += 1
        if self.prompts > MAX_INTERPRETATION_STREAM_PROMPTS:
            raise ArticleStreamInterrupted()
        request_id = uuid.uuid4().hex
        timeout_seconds = max(0.0, deadline - time.monotonic())
        if timeout_seconds <= 0:
            raise TimeoutError("article_stream_deadline")
        self.last_call_metadata = {
            **self.runtime.receipt_metadata(),
            "outer_attempts": 1,
            "stream_stage": self.stage,
        }
        _interpretation_stream_emit(
            self.output_stream,
            {
                "schema_version": 1,
                "event": "prompt",
                "stage": self.stage,
                "request_id": request_id,
                "timeout_seconds": timeout_seconds,
                "messages": messages,
            },
        )
        try:
            raw_line = await asyncio.to_thread(
                self.input_stream.readline, MAX_INTERPRETATION_EVENT_BYTES + 1
            )
        except (OSError, ValueError):
            raise ArticleStreamInterrupted() from None
        if not raw_line or len(raw_line) > MAX_INTERPRETATION_EVENT_BYTES:
            raise ArticleStreamInterrupted()
        try:
            response = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ArticleStreamInterrupted() from None
        if (
            not isinstance(response, dict)
            or response.get("schema_version") != 1
            or response.get("event") not in {"result", "provider_error"}
            or response.get("request_id") != request_id
        ):
            raise ArticleStreamInterrupted()
        if response["event"] == "provider_error":
            kind = response.get("kind")
            if kind == "authentication":
                from ai_actuarial.chatbot.exceptions import LLMAuthenticationError

                raise LLMAuthenticationError("local Codex login unavailable")
            if kind == "timeout":
                from ai_actuarial.chatbot.exceptions import LLMTimeoutError

                raise LLMTimeoutError("local Codex request timed out")
            raise ArticleStreamProviderError("local Codex request failed")
        result = response.get("result")
        if (
            not isinstance(result, str)
            or not result.strip()
            or len(result.encode("utf-8")) > MAX_INTERPRETATION_EVENT_BYTES // 2
        ):
            raise ArticleStreamInterrupted()
        return result


def _article_interpretation_stream_request(payload: Any) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("operation") != "run_article_interpretation_stream"
        or payload.get("target") != "china"
        or payload.get("backend") != "codex-cli"
    ):
        raise _ArticleInterpretationStreamFailure("stream_request_invalid")
    try:
        from ai_actuarial.article_interpretations import CodexArticleRuntime

        route = CodexArticleRuntime(
            backend=payload.get("backend"),
            model=payload.get("requested_model"),
            reasoning_effort=payload.get("reasoning_effort"),
        )
    except (ImportError, TypeError, ValueError):
        raise _ArticleInterpretationStreamFailure("stream_route_invalid") from None
    round_key = payload.get("round_key")
    if not isinstance(round_key, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", round_key):
        raise _ArticleInterpretationStreamFailure("round_key_invalid")
    retry_id = payload.get("retry_id")
    if retry_id is not None and (
        not isinstance(retry_id, str) or not retry_id.strip() or len(retry_id) > 80
    ):
        raise _ArticleInterpretationStreamFailure("retry_id_invalid")
    request = {
        "round_key": round_key,
        "retry_id": retry_id,
        "backend": route.backend,
        "requested_model": route.model,
        "reasoning_effort": route.reasoning_effort,
    }
    file_url = payload.get("file_url")
    if file_url is not None:
        if retry_id:
            raise _ArticleInterpretationStreamFailure(
                "file_url_and_retry_id_are_mutually_exclusive"
            )
        if not isinstance(file_url, str) or not file_url.strip() or len(file_url) > 2048:
            raise _ArticleInterpretationStreamFailure("file_url_invalid")
        try:
            parsed = urlsplit(file_url.strip())
        except ValueError:
            raise _ArticleInterpretationStreamFailure("file_url_invalid") from None
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise _ArticleInterpretationStreamFailure("file_url_invalid")
        request["file_url"] = file_url.strip()
    return request


def _interpretation_generation_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "status",
        "round_key",
        "receipt_type",
        "provider_calls",
        "outer_attempts",
        "internal_provider_requests",
        "elapsed_seconds",
        "backend",
        "requested_backend",
        "effective_backend",
        "requested_model",
        "effective_model",
        "reasoning_effort",
        "requested_reasoning_effort",
        "effective_reasoning_effort",
    )
    summary = {key: receipt[key] for key in allowed if key in receipt}
    slots = receipt.get("slots")
    if isinstance(slots, list):
        slot_fields = (
            "source_key",
            "interpretation_id",
            "status",
            "reason",
            "prompt_version",
            "input_fingerprint",
            "outer_attempts_before",
            "backend",
            "requested_backend",
            "effective_backend",
            "requested_model",
            "effective_model",
            "reasoning_effort",
            "requested_reasoning_effort",
            "effective_reasoning_effort",
            "internal_provider_requests",
        )
        summary["slots"] = [
            {key: slot[key] for key in slot_fields if key in slot} for slot in slots
        ]
    interpretation = receipt.get("interpretation")
    if isinstance(interpretation, dict):
        summary["interpretation"] = {
            key: interpretation[key]
            for key in (
                "interpretation_id",
                "status",
                "error",
                "backend",
                "requested_model",
                "effective_model",
                "requested_reasoning_effort",
                "effective_reasoning_effort",
                "outer_attempts",
                "internal_provider_requests",
            )
            if key in interpretation
        }
    return summary


def read_article_interpretation_locale_settings(
    payload: dict[str, Any], *, runtime_factory: Callable[[], Any] | None = None
) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("operation") != "read_article_interpretation_locale_settings"
        or payload.get("target") != "china"
    ):
        raise _InterpretationTargetFailure("locale_settings_request_invalid")
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    site_config = runtime._load_site_config()
    settings = dict(site_config.get("article_interpretation") or {})
    return {
        "schema_version": 1,
        "operation": "read_article_interpretation_locale_settings",
        "target": "china",
        "english_translation_enabled": (
            dict(settings.get("english_translation") or {}).get("enabled") is True
        ),
        "english_proxy_enabled": (dict(settings.get("english_proxy") or {}).get("enabled") is True),
    }


def run_article_interpretation_stream(
    payload: dict[str, Any],
    *,
    input_stream=None,
    output_stream=None,
    runtime_factory: Callable[[], Any] | None = None,
    service_factory: Callable[..., Any] | None = None,
    english_service_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    request = _article_interpretation_stream_request(payload)
    input_stream = input_stream or sys.stdin
    output_stream = output_stream or sys.stdout
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    site_config = runtime._load_site_config()
    interpretation_settings = dict(site_config.get("article_interpretation") or {})
    locale_settings = {
        "english_translation_enabled": (
            dict(interpretation_settings.get("english_translation") or {}).get("enabled") is True
        ),
        "english_proxy_enabled": (
            dict(interpretation_settings.get("english_proxy") or {}).get("enabled") is True
        ),
    }

    from ai_actuarial.article_interpretations import (
        ArticleInterpretationService,
        CodexArticleRuntime,
    )

    route = CodexArticleRuntime(
        backend=request["backend"],
        model=request["requested_model"],
        reasoning_effort=request["reasoning_effort"],
    )
    generator = _ArticleInterpretationPromptStream(route, input_stream, output_stream)
    database = _article_interpretation_database(runtime)
    from ai_actuarial.storage import Storage

    storage = Storage.open_existing(database, data_root=getattr(runtime, "data_root", None))
    try:
        service = (service_factory or ArticleInterpretationService)(
            storage,
            generator=generator,
            config={
                "environment": "china",
                "timezone": "America/New_York",
                "china_base_url": interpretation_settings.get(
                    "china_base_url", "https://aiactuary.cn"
                ),
            },
        )
        run_kwargs = {"round_key": request["round_key"], "retry_id": request["retry_id"]}
        if "file_url" in request:
            run_kwargs["file_url"] = request["file_url"]
        generation = service.run(**run_kwargs)
        english = None
        if locale_settings["english_translation_enabled"] and generation.get("status") not in {
            "authentication",
            "busy",
            "provider_cleanup",
            "stopped",
            "interrupted",
        }:
            interpretation_ids = [
                slot["interpretation_id"]
                for slot in generation.get("slots", [])
                if slot.get("status") == "ready" and slot.get("interpretation_id")
            ]
            if generation.get("interpretation", {}).get("status") == "ready":
                interpretation_ids.append(generation["interpretation"]["interpretation_id"])
            if interpretation_ids:
                from ai_actuarial.article_interpretation_english import EnglishTranslationService

                generator.stage = "english_translation"
                translator = (english_service_factory or EnglishTranslationService)(
                    storage, generator=generator
                )
                english = translator.run(interpretation_ids=interpretation_ids)
        result = {
            "schema_version": 1,
            "event": "complete",
            "route": route.receipt_metadata(),
            "locale_settings": locale_settings,
            "generation": _interpretation_generation_summary(generation),
            "english_translation": (
                _interpretation_generation_summary(english) if english is not None else None
            ),
        }
        _interpretation_stream_emit(output_stream, result)
        return result
    finally:
        storage.close()


def _interpretation_ack_key(target: str, source_identity: dict[str, str], locale: str) -> str:
    revision = source_identity.get("manual_edit_revision")
    edit_revision = f":edit:{revision}" if revision else ""
    return f"article-target-sync:v2:{target}:{source_identity['interpretation_id']}{edit_revision}:{locale}"


def _interpretation_ack_read(
    connection: Any,
    target: str,
    source_identity: dict[str, str],
    locale: str,
    locale_digest: str,
    reader_fields: dict[str, Any],
):
    row = connection.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (_interpretation_ack_key(target, source_identity, locale),),
    ).fetchone()
    if not row:
        return None
    receipt = dict(row[0])
    if (
        receipt.get("receipt_type") != "target_sync_locale"
        or receipt.get("target") != target
        or receipt.get("locale") != locale
        or receipt.get("source_identity") != source_identity
    ):
        return {"status": "conflict", "error": "target_receipt_identity_conflict"}
    if receipt.get("status") == "acknowledged" and (
        receipt.get("locale_digest") != locale_digest
        or receipt.get("reader_fields") != reader_fields
    ):
        return {"status": "conflict", "error": "target_locale_ack_projection_conflict"}
    return receipt


def list_article_interpretation_sync_candidates(
    payload: dict[str, Any], *, runtime_factory: Callable[[], Any] | None = None
) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("operation") != "list_article_interpretation_sync_candidates"
        or payload.get("target") != "china"
        or type(payload.get("limit")) is not int
        or not 1 <= payload["limit"] <= MAX_INTERPRETATION_SYNC_LIMIT
    ):
        raise _InterpretationTargetFailure("sync_candidate_request_invalid")
    interpretation_id = payload.get("interpretation_id")
    if interpretation_id is not None and (
        not isinstance(interpretation_id, str)
        or not interpretation_id.strip()
        or len(interpretation_id) > 80
    ):
        raise _InterpretationTargetFailure("sync_candidate_interpretation_id_invalid")
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    database = _article_interpretation_database(runtime)
    from ai_actuarial.postgres import PostgresConnection

    connection = PostgresConnection(database)
    drafts: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    more_pending = False
    offset = 0
    scan_cursor = None
    cursor_row = None
    last_candidate_position = None
    try:
        connection.execute("BEGIN")
        if interpretation_id is None:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(?,0))",
                ("article-target-sync:candidate-scan:china",),
            )
            cursor_row = connection.execute(
                "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
                (_INTERPRETATION_SYNC_SCAN_CURSOR_KEY,),
            ).fetchone()
            if cursor_row:
                scan_cursor = dict(cursor_row[0])
                if (
                    scan_cursor.get("receipt_type") != "target_sync_scan"
                    or scan_cursor.get("target") != "china"
                    or not isinstance(scan_cursor.get("last_created_at"), str)
                    or not isinstance(scan_cursor.get("last_interpretation_id"), str)
                    or not scan_cursor["last_interpretation_id"].strip()
                ):
                    raise _InterpretationTargetFailure("sync_candidate_cursor_invalid")
                try:
                    datetime.fromisoformat(scan_cursor["last_created_at"])
                except ValueError:
                    raise _InterpretationTargetFailure("sync_candidate_cursor_invalid") from None
        while True:
            if interpretation_id is not None:
                page = connection.execute(
                    "SELECT payload_json, created_at, interpretation_id, status "
                    "FROM article_interpretations WHERE interpretation_id=?",
                    (interpretation_id,),
                ).fetchall()
            elif scan_cursor:
                page = connection.execute(
                    "SELECT payload_json, created_at, interpretation_id "
                    "FROM article_interpretations WHERE status='ready' "
                    "ORDER BY CASE WHEN (created_at, interpretation_id) > (?, ?) "
                    "THEN 0 ELSE 1 END, created_at ASC, interpretation_id ASC "
                    "LIMIT 100 OFFSET ?",
                    (
                        scan_cursor["last_created_at"],
                        scan_cursor["last_interpretation_id"],
                        offset,
                    ),
                ).fetchall()
            else:
                page = connection.execute(
                    "SELECT payload_json, created_at, interpretation_id "
                    "FROM article_interpretations WHERE status='ready' "
                    "ORDER BY created_at ASC, interpretation_id ASC LIMIT 100 OFFSET ?",
                    (offset,),
                ).fetchall()
            if not page:
                if interpretation_id is not None:
                    issues.append(
                        {
                            "interpretation_id": interpretation_id,
                            "status": "failed",
                            "error": "sync_candidate_interpretation_not_found",
                        }
                    )
                break
            for row in page:
                if interpretation_id is not None and row[3] != "ready":
                    issues.append(
                        {
                            "interpretation_id": interpretation_id,
                            "status": "failed",
                            "error": "sync_candidate_interpretation_not_ready",
                        }
                    )
                    continue
                draft = dict(row[0])
                try:
                    identity = _interpretation_identity(draft)
                except _InterpretationTargetFailure as exc:
                    if len(issues) < 100:
                        issues.append(
                            {
                                "interpretation_id": draft.get("interpretation_id"),
                                "status": "failed",
                                "error": exc.code,
                            }
                        )
                    continue
                try:
                    _interpretation_current_row(
                        connection, identity, str(draft.get("source_key") or "")
                    )
                except _InterpretationTargetFailure as exc:
                    if len(issues) < 100:
                        issues.append(
                            {
                                "interpretation_id": identity["interpretation_id"],
                                "identity": identity,
                                "status": "failed",
                                "error": exc.code,
                            }
                        )
                    continue
                source_identity = _interpretation_source_identity(identity, draft)
                locales = {}
                for locale in ("zh", "en"):
                    if locale == "en" and (
                        not isinstance(draft.get("english_translation"), dict)
                        or draft["english_translation"].get("status") != "ready"
                    ):
                        continue
                    try:
                        digest = _interpretation_locale_digest(draft, locale)
                        reader_fields = _interpretation_reader_fields(draft, locale)
                    except _InterpretationTargetFailure as exc:
                        if len(issues) < 100:
                            issues.append(
                                {
                                    "interpretation_id": identity["interpretation_id"],
                                    "identity": identity,
                                    "status": "failed",
                                    "error": exc.code,
                                }
                            )
                        continue
                    locales[locale] = {
                        "locale_digest": digest,
                        "reader_fields": reader_fields,
                    }
                if not locales:
                    continue
                targets = {target: {} for target in ("china", "overseas")}
                for target in ("china", "overseas"):
                    for locale, locale_data in locales.items():
                        saved = _interpretation_ack_read(
                            connection,
                            target,
                            source_identity,
                            locale,
                            locale_data["locale_digest"],
                            locale_data["reader_fields"],
                        )
                        targets[target][locale] = (
                            {
                                key: saved[key]
                                for key in (
                                    "status",
                                    "target_status",
                                    "error",
                                    "source_identity",
                                    "locale_digest",
                                    "draft_sha256",
                                    "reader_fields",
                                )
                                if key in saved
                            }
                            if isinstance(saved, dict)
                            else {"status": "pending"}
                        )
                locale_states = [
                    (target, locale, targets[target][locale])
                    for target in ("china", "overseas")
                    for locale in locales
                ]
                conflicts = [
                    (target, locale, state)
                    for target, locale, state in locale_states
                    if state["status"] == "conflict"
                ]
                if conflicts and all(
                    state["status"] in {"acknowledged", "conflict"}
                    for _target, _locale, state in locale_states
                ):
                    for target, locale, state in conflicts:
                        if len(issues) >= 100:
                            break
                        issues.append(
                            {
                                "interpretation_id": identity["interpretation_id"],
                                "identity": identity,
                                "status": "conflict",
                                "target": target,
                                "locale": locale,
                                "error": state.get("error") or "target_receipt_identity_conflict",
                            }
                        )
                    continue
                if all(
                    targets[target][locale]["status"] == "acknowledged"
                    for target in ("china", "overseas")
                    for locale in locales
                ):
                    continue
                if len(drafts) >= payload["limit"]:
                    more_pending = True
                    break
                from ai_actuarial.rights_site import RightsPending, require

                try:
                    for lang in locales:
                        require(
                            connection,
                            [(identity["file_url"], identity["raw_sha256"])],
                            ["send_text"],
                            target="local-editor",
                            language=lang,
                        )
                except RightsPending:
                    issues.append(
                        {
                            "interpretation_id": identity["interpretation_id"],
                            "status": "failed",
                            "error": "rights_review",
                        }
                    )
                    continue
                encoded_draft = _canonical_json(draft).encode("utf-8")
                if len(encoded_draft) > MAX_INTERPRETATION_EVENT_BYTES // 2:
                    if len(issues) < 100:
                        issues.append(
                            {
                                "interpretation_id": identity["interpretation_id"],
                                "identity": identity,
                                "status": "failed",
                                "error": "draft_too_large",
                            }
                        )
                    continue
                drafts.append(
                    {
                        "identity": identity,
                        "source_identity": source_identity,
                        "draft": draft,
                        "locales": locales,
                        "targets": targets,
                    }
                )
                created_at = row[1]
                last_candidate_position = {
                    "last_created_at": (
                        created_at.isoformat()
                        if hasattr(created_at, "isoformat")
                        else str(created_at)
                    ),
                    "last_interpretation_id": identity["interpretation_id"],
                }
            if more_pending or len(page) < 100:
                break
            offset += len(page)
        if last_candidate_position and interpretation_id is None:
            next_cursor = {
                "receipt_type": "target_sync_scan",
                "target": "china",
                **last_candidate_position,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if cursor_row:
                connection.execute(
                    "UPDATE article_interpretation_rounds SET receipt_json=?::jsonb "
                    "WHERE round_key=?",
                    (_canonical_json(next_cursor), _INTERPRETATION_SYNC_SCAN_CURSOR_KEY),
                )
            else:
                connection.execute(
                    "INSERT INTO article_interpretation_rounds(round_key,receipt_json) "
                    "VALUES (?,?::jsonb)",
                    (_INTERPRETATION_SYNC_SCAN_CURSOR_KEY, _canonical_json(next_cursor)),
                )
        connection.commit()
        return {
            "schema_version": 1,
            "operation": "list_article_interpretation_sync_candidates",
            "target": "china",
            "status": "partial" if issues else "complete" if drafts else "no_candidates",
            "drafts": drafts,
            "issues": issues,
            "more_pending": more_pending,
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def record_article_interpretation_target_ack(
    payload: dict[str, Any], *, runtime_factory: Callable[[], Any] | None = None
) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("operation") != "record_article_interpretation_target_ack"
        or payload.get("target") not in {"china", "overseas"}
        or payload.get("status") not in {"acknowledged", "failed", "unknown"}
        or payload.get("locale") not in {"zh", "en"}
        or not isinstance(payload.get("source_identity"), dict)
        or not isinstance(payload.get("locale_digest"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", payload["locale_digest"])
        or not isinstance(payload.get("draft_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", payload["draft_sha256"])
    ):
        raise _InterpretationTargetFailure("target_ack_request_invalid")
    target = payload["target"]
    locale = payload["locale"]
    source_identity = payload["source_identity"]
    locale_digest = payload["locale_digest"]
    draft_sha256 = payload["draft_sha256"]
    if runtime_factory is None:
        from ai_actuarial.task_runtime import NativeTaskRuntime

        runtime_factory = NativeTaskRuntime
    runtime = runtime_factory()
    database = _article_interpretation_database(runtime)
    from ai_actuarial.postgres import PostgresConnection

    connection = PostgresConnection(database)
    key = _interpretation_ack_key(target, source_identity, locale)
    status = payload["status"]
    error = payload.get("error")
    if error is not None and (
        not isinstance(error, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", error)
    ):
        connection.close()
        raise _InterpretationTargetFailure("target_ack_error_invalid")
    target_status = payload.get("target_status")
    if target_status is not None and target_status not in {
        "verified",
        "inserted",
        "already_present",
        "updated",
    }:
        connection.close()
        raise _InterpretationTargetFailure("target_ack_status_invalid")
    reader_fields = payload.get("reader_fields")
    if status != "acknowledged" and reader_fields is not None:
        connection.close()
        raise _InterpretationTargetFailure("target_ack_reader_fields_invalid")
    try:
        connection.execute("BEGIN")
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?,0))",
            ("article-target-sync:" + key,),
        )
        draft_row = connection.execute(
            "SELECT status,payload_json FROM article_interpretations WHERE interpretation_id=?",
            (source_identity.get("interpretation_id"),),
        ).fetchone()
        if not draft_row or draft_row[0] != "ready":
            raise _InterpretationTargetFailure("interpretation_not_ready")
        draft = dict(draft_row[1])
        full_identity = _interpretation_identity(draft)
        expected_source_identity = _interpretation_source_identity(full_identity, draft)
        if expected_source_identity != source_identity:
            raise _InterpretationTargetFailure("interpretation_identity_conflict")
        if full_identity["draft_sha256"] != draft_sha256:
            raise _InterpretationTargetFailure("target_ack_draft_audit_mismatch")
        expected_locale_digest = _interpretation_locale_digest(draft, locale)
        expected_reader_fields = _interpretation_reader_fields(draft, locale)
        if locale_digest != expected_locale_digest:
            raise _InterpretationTargetFailure("target_ack_locale_digest_mismatch")
        if status == "acknowledged" and reader_fields != expected_reader_fields:
            raise _InterpretationTargetFailure("target_ack_reader_fields_mismatch")
        _interpretation_current_row(connection, full_identity, str(draft.get("source_key") or ""))
        existing = connection.execute(
            "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
            (key,),
        ).fetchone()
        now = datetime.now(timezone.utc).isoformat()
        if existing:
            receipt = dict(existing[0])
            if (
                receipt.get("receipt_type") != "target_sync_locale"
                or receipt.get("target") != target
                or receipt.get("locale") != locale
                or receipt.get("source_identity") != source_identity
            ):
                raise _InterpretationTargetFailure("target_receipt_identity_conflict")
        else:
            receipt = {
                "receipt_type": "target_sync_locale",
                "target": target,
                "locale": locale,
                "source_identity": source_identity,
                "attempts": [],
            }
        if receipt.get("status") == "acknowledged":
            if (
                receipt.get("locale_digest") != locale_digest
                or receipt.get("reader_fields") != expected_reader_fields
            ):
                raise _InterpretationTargetFailure("target_locale_ack_projection_conflict")
            connection.rollback()
            return {
                "schema_version": 1,
                "operation": "record_article_interpretation_target_ack",
                "target": target,
                "locale": locale,
                "status": "acknowledged",
                "source_identity": source_identity,
                "locale_digest": locale_digest,
                "draft_sha256": receipt.get("draft_sha256"),
                "target_status": receipt.get("target_status"),
                "preserved_ack": True,
                "reader_fields": receipt.get("reader_fields"),
            }
        receipt.update(
            status=status,
            locale=locale,
            source_identity=source_identity,
            locale_digest=locale_digest,
            draft_sha256=draft_sha256,
            target_status=target_status,
            error=error or "",
            updated_at=now,
        )
        if status == "acknowledged":
            receipt["reader_fields"] = expected_reader_fields
        else:
            receipt.pop("reader_fields", None)
        receipt["attempts"] = [
            *receipt.get("attempts", []),
            {
                "status": status,
                "locale_digest": locale_digest,
                "draft_sha256": draft_sha256,
                "target_status": target_status,
                "error": error or "",
                "at": now,
            },
        ][-20:]
        if existing:
            connection.execute(
                "UPDATE article_interpretation_rounds SET receipt_json=?::jsonb WHERE round_key=?",
                (_canonical_json(receipt), key),
            )
        else:
            connection.execute(
                "INSERT INTO article_interpretation_rounds(round_key,receipt_json) VALUES (?,?::jsonb)",
                (key, _canonical_json(receipt)),
            )
        connection.commit()
        return {
            "schema_version": 1,
            "operation": "record_article_interpretation_target_ack",
            "target": target,
            "locale": locale,
            "status": status,
            "source_identity": source_identity,
            "locale_digest": locale_digest,
            "draft_sha256": draft_sha256,
            **({"reader_fields": expected_reader_fields} if status == "acknowledged" else {}),
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _run_article_interpretation_stream_operation(payload: dict[str, Any]) -> int:
    try:
        run_article_interpretation_stream(payload)
        return 0
    except Exception as exc:
        if isinstance(exc, _ArticleInterpretationStreamFailure):
            code = exc.code
        else:
            code = "article_interpretation_stream_failed"
        _interpretation_stream_emit(
            sys.stdout,
            {"schema_version": 1, "event": "failure", "code": code},
        )
        return 2


def _delivery_absent(storage, local, identity):
    """Only a new URL or an intact older edition can prove a candidate never arrived."""
    from ai_actuarial.report_material_site import _site_raw_available, chunk_source_version

    url, sha, version = identity["url"], identity["raw_sha256"], identity["content_version_id"]
    if type(version) is not int or version <= 0:
        return False
    older, old_sha = 0, None
    if local:
        enrichment = (local.get("bilingual_metadata") or {}).get("hub_enrichment")
        if not isinstance(enrichment, dict) or local.get("catalog_status") != "ok":
            return False
        prior = chunk_source_version(storage, local, enrichment.get("markdown_sha256"))
        if (
            not prior
            or prior["content_version_id"] >= version
            or not _site_raw_available(storage, local)
        ):
            return False
        older, old_sha = prior["content_version_id"], prior["raw_sha256"]
    # A pending projection names the expected original. Only a bound one proves arrival.
    return not storage._conn.execute(
        """
        WITH probe(url, sha, version, older, old_sha) AS (VALUES (?,?,?,?,?))
        SELECT 1 FROM files f, probe p
            WHERE f.url=p.url AND (p.older=0 OR f.deleted_at IS NOT NULL OR f.sha256 IS DISTINCT FROM p.old_sha)
        UNION ALL SELECT 1 FROM report_material_versions v, probe p
            WHERE v.version_id=p.version OR (v.url=p.url AND (v.version_id>p.older OR v.sha256=p.sha))
        UNION ALL SELECT 1 FROM report_material_url_changes c, probe p
            WHERE c.url=p.url AND (p.older=0 OR p.sha IN (c.previous_sha256,c.replacement_sha256))
        UNION ALL SELECT 1 FROM report_material_binding_evidence b, probe p
            WHERE (b.version_id=p.version AND (b.url,b.sha256)<>(p.url,p.sha))
               OR (b.url=p.url AND (b.status='conflict' OR (b.status='bound' AND b.version_id>p.older)
                   OR (b.sha256=p.sha AND b.version_id<>p.version)
                   OR (b.sha256=p.old_sha AND b.version_id<>p.older)))
        LIMIT 1
        """,
        (url, sha, version, older, old_sha),
    ).fetchone()


def read_article_delivery(payload, *, storage_factory=None):
    """Resolve a lost write ACK without accepting or returning an article body."""
    from contextlib import closing
    from types import SimpleNamespace

    from ai_actuarial.report_material_site import _site_raw_available, has_bound_hub_original
    from ai_actuarial.rights_capture import digest
    from ai_actuarial.rights_site import RightsPending
    from ai_actuarial.storage import Storage

    target = payload.get("target")
    versions = payload.get("versions")
    if (
        payload.get("schema_version") != 1
        or target not in {"china", "overseas"}
        or not isinstance(versions, list)
        or not 1 <= len(versions) <= MAX_BATCH_ITEMS
    ):
        raise ValueError("invalid article delivery readback")
    result = {"schema_version": 1, "target": target, "acknowledgements": [], "absent": []}
    with closing((storage_factory or Storage.open_read_only)()) as storage:
        if not storage._conn.table_exists("rights_site_events"):
            return result
        kb_ids = ["ai", "all"] if target == "china" else ["ai"]
        profiles = dict(
            storage._conn.execute(
                "SELECT kb_id,manifest_profile FROM rag_knowledge_bases WHERE kb_id=ANY(?)",
                (kb_ids,),
            ).fetchall()
        )
        if set(profiles) != set(kb_ids):
            return result
        for identity in versions:
            url, sha = identity["url"], identity["raw_sha256"]
            if not storage._conn.execute(
                "SELECT 1 FROM rights_site_events WHERE url=? AND sha256=? AND target=?",
                (digest(url), sha, target),
            ).fetchone():
                continue
            local = storage.get_file_with_catalog(url)
            if not local or local.get("sha256") != sha:
                if _delivery_absent(storage, local, identity):
                    result["absent"].append(identity)
                continue
            metadata = local.get("bilingual_metadata") or {}
            enrichment = metadata.get("hub_enrichment") or {}
            if (
                enrichment.get("content_version_id") != identity["content_version_id"]
                or enrichment.get("markdown_sha256") != identity["markdown_sha256"]
                or not has_bound_hub_original(storage, url, sha, enrichment)
                or not _site_raw_available(storage, local)
            ):
                continue
            try:
                # Rebuild the wire fingerprint from native fields, never from the expected digest.
                categories = enrichment["ordered_categories"]
                item = _normalize_item(
                    {
                        **identity,
                        **enrichment,
                        "source_site": local.get("source_site"),
                        "markdown": local["markdown_content"],
                        "categories": categories,
                        "bilingual_metadata": {lang: metadata[lang] for lang in ("zh", "en")},
                    },
                    target,
                    [row["key"] for row in categories],
                    derivative=True,
                )
                if item["metadata_fingerprint"] != identity[
                    "metadata_fingerprint"
                ] or not _existing_is_current(storage, item, kb_ids):
                    continue
                receipt_id = _confirmed_source_projection(storage, item)
                ready = all(
                    _confirm_current_ready(
                        storage,
                        SimpleNamespace(kb_id=kb, manifest_profile=profiles[kb]),
                        {(url, sha)},
                        markdown_sha256=item["markdown_sha256"],
                    )
                    for kb in kb_ids
                )
                _require_article_delivery(storage, item, target)
            except (KeyError, TypeError, ValueError, OSError, RightsPending):
                continue
            result["acknowledgements"].append(
                {
                    **identity,
                    **_source_ack(item, local),
                    "source_correction_receipt_id": receipt_id,
                    "status": "already_current",
                    "first_seen": local.get("first_seen"),
                    "ready_status": "succeeded" if ready else "unknown",
                }
            )
    return result


def read_catalog_material_receipts(payload, *, storage_factory=None):
    from contextlib import closing

    from ai_actuarial.publication_date_site import site_file_date_projection
    from ai_actuarial.report_material_site import (
        BOUND_MATERIAL_VERSION_HISTORY,
        MEMBER_BINDINGS,
        VISIBLE,
        _site_raw_available,
    )
    from ai_actuarial.storage import Storage

    target = payload.get("target")
    versions = payload.get("versions")
    if (
        payload.get("schema_version") != 1
        or target not in {"china", "overseas"}
        or not isinstance(versions, list)
        or len(versions) > 32
    ):
        raise ValueError("invalid catalog target readback request")
    confirmed = []
    with closing((storage_factory or Storage.open_read_only)()) as storage:
        for record in versions:
            version_id = record["version_id"]
            material_id = record["material_id"]
            url = record["url"]
            sha256 = record["raw_sha256"]
            member_ids = record["members"]
            standalone = record.get("standalone", False)
            if (
                not re.fullmatch(r"[1-9][0-9]*", version_id)
                or not re.fullmatch(r"[1-9][0-9]*", material_id)
                or not re.fullmatch(r"[0-9a-f]{64}", sha256)
                or not re.fullmatch(r"https?://[^\s]+", url)
                or version_id not in member_ids
                or type(standalone) is not bool
                or (standalone and (material_id != version_id or member_ids != [version_id]))
            ):
                raise ValueError("invalid catalog source or material identity")
            local = storage.get_file_with_catalog(url)
            if (
                not local
                or local.get("sha256") != sha256
                or not _site_raw_available(storage, local)
                or not isinstance(local.get("markdown_content"), str)
                or _hash(local["markdown_content"].encode("utf-8")) != record["markdown_sha256"]
            ):
                continue
            statement = (
                "SELECT rv.version_id, rv.first_seen, f.local_path, f.sha256, f.url "
                f"FROM files f {MEMBER_BINDINGS} WHERE {VISIBLE}"
            )
            if standalone:
                members = storage._conn.execute(
                    statement + " AND f.url = ? AND f.sha256 = ? AND rv.version_id = ? "
                    "AND rm.material_id IS NULL",
                    (url, sha256, int(version_id)),
                ).fetchall()
            else:
                members = storage._conn.execute(
                    statement + " AND rm.material_id = ?", (int(material_id),)
                ).fetchall()
            current = {
                str(version): (member_url, digest, first_seen)
                for version, first_seen, path, digest, member_url in members
                if _site_raw_available(storage, {"local_path": path, "sha256": digest})
            }
            if version_id not in current or current[version_id][:2] != (url, sha256):
                continue
            first_seen = [value for _, _, value in current.values()]
            missing_members = set(member_ids).difference(current)
            if not standalone:
                historical = storage._conn.execute(
                    f"SELECT v.version_id, v.url, v.sha256, v.first_seen "
                    f"{BOUND_MATERIAL_VERSION_HISTORY} WHERE m.material_id = ?",
                    (int(material_id),),
                ).fetchall()
                current_by_url = {member_url: digest for member_url, digest, _ in current.values()}
                # A bound historical version may be absent when its URL serves a newer member.
                replaced = {
                    str(version)
                    for version, member_url, digest, _ in historical
                    if member_url in current_by_url and current_by_url[member_url] != digest
                }
                if not missing_members.issubset(replaced):
                    continue
                first_seen.extend(value for _, _, _, value in historical)
            stamps = [
                stamp
                for value in first_seen
                if (stamp := storage._parse_iso_to_utc(value)) is not None
            ]
            if not stamps:
                continue
            publication = (site_file_date_projection(storage, local, material=True) or {}).get(
                "publication"
            ) or {}
            confirmed.append(
                {
                    "version_id": version_id,
                    "material_id": material_id,
                    "raw_sha256": sha256,
                    "first_seen": min(stamps).isoformat(),
                    "version_first_seen": (
                        version_seen.isoformat()
                        if (version_seen := storage._parse_iso_to_utc(current[version_id][2]))
                        is not None
                        else None
                    ),
                    "date_status": publication.get("status", "pending"),
                    "published_time": (
                        publication.get("value")
                        if publication.get("status") == "verified"
                        else None
                    ),
                    "publication_evidence": [
                        {
                            "source_version": fact.get("source_version"),
                            "describes_version": fact.get("describes_version"),
                            "precision": fact.get("precision"),
                        }
                        for fact in publication.get("evidence", [])
                    ],
                }
            )
    return {"schema_version": 1, "target": target, "confirmed": confirmed}


def main() -> int:
    payload: Any = None
    try:
        first_line = sys.stdin.readline()
        payload = json.loads(first_line)
        if (
            isinstance(payload, dict)
            and payload.get("operation") == "run_article_interpretation_stream"
        ):
            if len(first_line.encode("utf-8")) > MAX_INTERPRETATION_EVENT_BYTES:
                _interpretation_stream_emit(
                    sys.stdout,
                    {
                        "schema_version": 1,
                        "event": "failure",
                        "code": "stream_request_too_large",
                    },
                )
                return 2
            return _run_article_interpretation_stream_operation(payload)
        if (
            isinstance(payload, dict)
            and payload.get("operation") == "read_article_interpretation_locale_settings"
        ):
            result = read_article_interpretation_locale_settings(payload)
        elif (
            isinstance(payload, dict)
            and payload.get("operation") == "list_article_interpretation_sync_candidates"
        ):
            result = list_article_interpretation_sync_candidates(payload)
        elif (
            isinstance(payload, dict)
            and payload.get("operation") == "record_article_interpretation_target_ack"
        ):
            result = record_article_interpretation_target_ack(payload)
        elif (
            isinstance(payload, dict) and payload.get("operation") == "sync_article_interpretation"
        ):
            result = apply_article_interpretation(payload)
        elif (
            isinstance(payload, dict)
            and payload.get("operation") == "read_article_interpretation_target"
        ):
            result = read_article_interpretation_target(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "sync_rights":
            from ai_actuarial.rights_site import apply_projection

            result = apply_projection(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "sync_report_materials":
            from ai_actuarial.report_material_site import apply_material_projection

            result = apply_material_projection(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "sync_original_dates":
            from ai_actuarial.publication_date_site import apply_date_projection

            result = apply_date_projection(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "read_article_delivery":
            result = read_article_delivery(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "read_original_derivative":
            result = read_original_derivative(payload)
        elif (
            isinstance(payload, dict)
            and payload.get("operation") == "read_catalog_material_receipts"
        ):
            result = read_catalog_material_receipts(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "sync_source_portals":
            result = apply_source_portals(payload)
        elif (
            isinstance(payload, dict) and payload.get("operation") == "normalize_aict_source_labels"
        ):
            result = apply_aict_source_label_normalization(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "sync_source_registry":
            result = apply_source_registry(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "retire_non_ai_primary":
            result = apply_cleanup(payload)
        elif (
            isinstance(payload, dict) and payload.get("operation") == "backfill_ai_primary_metadata"
        ):
            result = apply_metadata_backfill(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "export_weekly_publication":
            result = export_weekly_publication(payload)
        elif isinstance(payload, dict) and payload.get("operation") == "apply_weekly_publication":
            result = apply_weekly_publication(payload)
        else:
            result = apply_batch(payload)
        sys.stdout.write(_canonical_json(result) + "\n")
        return 0 if not result.get("failures") and result.get("ready_status") != "failed" else 2
    except Exception as exc:
        if isinstance(payload, dict) and payload.get("operation") in {
            "sync_article_interpretation",
            "read_article_interpretation_locale_settings",
            "list_article_interpretation_sync_candidates",
            "record_article_interpretation_target_ack",
        }:
            failure = {
                "schema_version": 1,
                "operation": "sync_article_interpretation",
                "target": payload.get("target"),
                "error": (
                    exc.code
                    if isinstance(exc, _InterpretationTargetFailure)
                    else "interpretation_target_failed"
                ),
            }
        else:
            failure = {"schema_version": 1, "error": str(exc)}
        target = payload.get("target") if isinstance(payload, dict) else None
        if isinstance(target, str):
            failure["target"] = target
        sys.stdout.write(_canonical_json(failure) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
