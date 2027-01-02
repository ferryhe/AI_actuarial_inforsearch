from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any, Mapping

from ai_actuarial.embedding_service import validate_chunk_generation_payload
from ai_actuarial.postgres import resolve_data_root
from ai_actuarial.rag.exceptions import ChunkingException
from ai_actuarial.shared_runtime import (
    get_sites_config_path,
    load_yaml,
    parse_int_clamped,
    resolve_data_path,
    resolve_runtime_features,
)
from ai_actuarial.source_portals import SOURCE_PORTAL_URLS
from ai_actuarial.storage import Storage

from .read import SENSITIVE_FILE_FIELDS, FileListQuery, project_database_files


class FileWriteError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


_PDF_MEDIA_TYPE = "application/pdf"
_PREVIEW_IMAGE_TYPES = {
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    ".webp": ("image/webp", None),
    ".bmp": ("image/bmp", b"BM"),
}


def _config_data() -> dict[str, Any]:
    return load_yaml(get_sites_config_path(), default={})


def _download_dir(*, data_root: Path | None = None) -> Path:
    config = _config_data()
    raw = str((config.get("paths") or {}).get("download_dir", "data/files"))
    return resolve_data_path(raw, data_root=data_root or resolve_data_root(config))


def _resolve_local_path(local_path: str | None, *, download_dir: Path | None = None) -> Path | None:
    raw = str(local_path or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    base_dir = download_dir or _download_dir()
    candidate = (base_dir.parent / p).resolve()
    return candidate if candidate.exists() else (base_dir / p).resolve()


def resolve_local_original_path(local_path: str, *, download_dir: Path | None = None) -> Path:
    """Find the same approved original used by downloads and inline previews."""
    directory = download_dir or _download_dir()
    resolved = _resolve_local_path(local_path, download_dir=directory)
    if resolved is None or not resolved.is_file():
        raise FileWriteError("File not found on disk (path resolution failed)", status_code=404)
    if not resolved.is_relative_to(directory.parent.resolve()):
        raise FileWriteError("Forbidden", status_code=403)
    return resolved


def _query_files_for_export(
    storage: Storage, *, query: FileListQuery, include_deleted: bool
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page, total = storage.query_files_with_catalog(
            limit=1000,
            offset=offset,
            order_by=query.order_by,
            order_dir=query.order_dir,
            query=query.query,
            source=query.source,
            category=query.category,
            include_deleted=include_deleted,
            first_seen_from=query.first_seen_from,
            first_seen_before=query.first_seen_before,
            snapshot_id=query.snapshot_id,
            exclude_urls=SOURCE_PORTAL_URLS,
        )
        rows.extend(page)
        offset += len(page)
        if offset >= total or not page:
            return rows


def _is_file_deletion_enabled() -> bool:
    config = _config_data()
    return bool(resolve_runtime_features(config).get("enable_file_deletion"))


def update_file_record(*, db_path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise FileWriteError("Invalid or missing JSON body")
    url = payload.get("url")
    if not url:
        raise FileWriteError("No URL provided")

    title = payload.get("title")
    category = payload.get("category")
    summary = payload.get("summary")
    keywords = payload.get("keywords")
    lang = payload.get("lang")

    if title is not None:
        title = str(title).strip() or None
    if isinstance(category, list):
        category = "; ".join([str(c).strip() for c in category if str(c).strip()])
    elif category is not None:
        category = str(category).strip()
    if keywords is not None and not isinstance(keywords, list):
        raise FileWriteError("Keywords must be a list")
    if lang is not None and str(lang).strip().lower() not in {"zh", "en"}:
        raise FileWriteError("Language must be zh or en")

    storage = Storage(db_path)
    try:
        if title is None and not any(v is not None for v in (category, summary, keywords)):
            raise FileWriteError("No updates provided")

        success, reason = storage.update_file_metadata(
            url=url,
            title=title,
            category=category,
            summary=summary,
            keywords=keywords,
            lang=str(lang).strip().lower() if lang is not None else None,
        )
        if not success and reason == "file_not_found":
            raise FileWriteError("File not found", status_code=404)
        if not success and reason != "no_updates":
            raise FileWriteError("Update failed", status_code=500)

        file_data = storage.get_file_with_catalog(url)
        return {"success": True, "file": file_data}
    finally:
        storage.close()


def update_file_markdown_content(
    *, db_path: str, url: str, payload: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise FileWriteError("Invalid or missing JSON body")
    markdown_content = payload.get("markdown_content")
    if markdown_content is None:
        raise FileWriteError("No markdown_content provided")
    markdown_source = str(payload.get("markdown_source") or "manual")

    storage = Storage(db_path)
    try:
        success, reason = storage.update_file_markdown(
            url=url, markdown_content=str(markdown_content), markdown_source=markdown_source
        )
        if not success and reason == "file_not_found":
            raise FileWriteError("File not found", status_code=404)
        if not success:
            raise FileWriteError("Update failed", status_code=500)
        markdown = storage.get_file_markdown(url)
        return {"success": True, "markdown": markdown}
    finally:
        storage.close()


def _get_local_file(*, db_path: str, url: str) -> tuple[Path, str, str]:
    if not url:
        raise FileWriteError("URL parameter required")
    storage = Storage(db_path)
    try:
        file_record = storage.get_file_by_url(url)
    finally:
        storage.close()
    path, filename = _resolve_local_file_record(file_record)
    digest = str(file_record.get("sha256") or "").lower()
    original = (
        f"sha256:{digest}"
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        else f"url:{url}"
    )
    return path, filename, original


def _resolve_local_file_record(file_record: Mapping[str, Any] | None) -> tuple[Path, str]:
    if not file_record or not file_record.get("local_path") or file_record.get("deleted_at"):
        raise FileWriteError("File not found", status_code=404)

    resolved = resolve_local_original_path(file_record["local_path"])
    filename = str(file_record.get("original_filename") or resolved.name or "download.bin")
    return resolved, filename


def get_downloadable_file(*, db_path: str, url: str) -> tuple[Path, str, str]:
    return _get_local_file(db_path=db_path, url=url)


def has_local_original(file_record: Mapping[str, Any]) -> bool:
    """Report local original availability without revealing its storage path."""
    try:
        path, _ = _resolve_local_file_record(file_record)
        with path.open("rb"):
            return True
    except (FileWriteError, OSError):
        return False


def get_previewable_file(*, db_path: str, url: str) -> tuple[Path, str, str]:
    """Return a locally stored PDF or image for inline-only browser preview."""
    path, filename, _original = _get_local_file(db_path=db_path, url=url)
    filename, media_type = _inline_preview_type(path, filename)
    return path, filename, media_type


def _inline_preview_type(path: Path, filename: str) -> tuple[str, str]:
    suffix = Path(filename).suffix.casefold()
    with path.open("rb") as stream:
        header = stream.read(12)
    if header.startswith(b"%PDF-"):
        return (filename if suffix == ".pdf" else f"{filename}.pdf"), _PDF_MEDIA_TYPE

    file_type = _PREVIEW_IMAGE_TYPES.get(suffix)
    if file_type is None:
        raise FileWriteError("File type is not supported for inline preview", status_code=415)

    media_type, signature = file_type
    if signature is None:
        valid_content = header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    elif isinstance(signature, tuple):
        valid_content = any(header.startswith(value) for value in signature)
    else:
        valid_content = header.startswith(signature)
    if not valid_content:
        raise FileWriteError("File type is not supported for inline preview", status_code=415)
    return filename, media_type


def export_catalog(
    *,
    db_path: str,
    format_type: str,
    query: FileListQuery,
    include_deleted: bool = False,
    include_sensitive: bool = False,
) -> tuple[bytes, str, str, int]:
    storage = Storage(db_path)
    try:
        data = project_database_files(
            _query_files_for_export(storage, query=query, include_deleted=include_deleted),
            include_sensitive=include_sensitive,
        )
    finally:
        storage.close()

    for row in data:
        keywords = row.get("keywords")
        row["keywords"] = ", ".join(keywords) if isinstance(keywords, list) else str(keywords or "")

    normalized = (format_type or "csv").strip().lower()
    if normalized == "json":
        return (
            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json",
            "catalog_export.json",
            len(data),
        )

    si = io.StringIO()
    fieldnames = list(data[0].keys()) if data else []
    writer = csv.DictWriter(si, fieldnames=fieldnames)
    if fieldnames:
        writer.writeheader()
        writer.writerows(data)
    return si.getvalue().encode("utf-8-sig"), "text/csv", "catalog_export.csv", len(data)


def delete_file_record(
    *,
    db_path: str,
    payload: dict[str, Any],
    bridge_state: Any | None = None,
    headers: Mapping[str, str] | None = None,
    auth: Any | None = None,
) -> dict[str, Any]:
    if not _is_file_deletion_enabled():
        raise FileWriteError(
            "File deletion is disabled. Enable it via Settings > System or set ENABLE_FILE_DELETION=true in environment.",
            status_code=403,
        )
    if not isinstance(payload, dict):
        raise FileWriteError("Invalid or missing JSON body")

    url = payload.get("url")
    if not url:
        raise FileWriteError("No URL provided")
    if payload.get("confirm") != "DELETE":
        raise FileWriteError(
            'Explicit confirmation required. Include {"confirm": "DELETE"} in the request body.'
        )

    storage = Storage(db_path)
    details = {
        "url": url,
        "database_marked": False,
        "physical_file_deleted": False,
        "affected_kb_count": 0,
        "reindex_jobs": [],
        "reindex_skipped": [],
        "errors": [],
    }
    try:
        from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager

        manager = KnowledgeBaseManager(storage)
        affected_kb_ids = [
            str(row[0])
            for row in storage._conn.execute(
                "SELECT kb_id FROM rag_kb_files WHERE file_url = ? ORDER BY kb_id",
                (url,),
            ).fetchall()
        ]
        deleted_time = __import__("datetime").datetime.now().isoformat()
        with storage.transaction(immediate=True):
            for kb_id in affected_kb_ids:
                manager.remove_files_from_kb(kb_id, [str(url)])
            storage.mark_file_deleted(url, deleted_time)
        details["database_marked"] = True
        details["affected_kb_count"] = len(affected_kb_ids)
        file_record = storage.get_file_by_url(url)
        if file_record and file_record.get("local_path"):
            candidate = _resolve_local_path(file_record.get("local_path"))
            if candidate is not None:
                base_dir = _download_dir().parent.resolve()
                try:
                    is_within = os.path.commonpath([str(base_dir), str(candidate)]) == str(base_dir)
                except ValueError:
                    is_within = False
                if not is_within:
                    details["errors"].append(
                        f"Security: File outside allowed directory: {candidate}"
                    )
                elif candidate.exists():
                    os.remove(candidate)
                    details["physical_file_deleted"] = True
                    storage.clear_local_path(url)
                else:
                    details["errors"].append(
                        f"Physical file not found (already deleted?): {candidate}"
                    )
                    storage.clear_local_path(url)
        else:
            details["errors"].append("No local_path found in database for this file")
        if bridge_state is not None:
            from ai_actuarial.api.services.rag_admin import (
                RagAdminError,
                create_index_task,
            )

            for kb_id in affected_kb_ids:
                member_count = int(
                    storage._conn.execute(
                        "SELECT COUNT(*) FROM rag_kb_files WHERE kb_id = ?",
                        (kb_id,),
                    ).fetchone()[0]
                    or 0
                )
                if member_count == 0:
                    details["reindex_skipped"].append({"kb_id": kb_id, "reason": "empty_kb"})
                    continue
                try:
                    launched, _status_code = create_index_task(
                        db_path=db_path,
                        kb_id=kb_id,
                        payload={"force_rebuild": True},
                        headers=dict(headers or {}),
                        bridge_state=bridge_state,
                        auth=auth,
                    )
                except RagAdminError as exc:
                    details["reindex_skipped"].append({"kb_id": kb_id, "reason": exc.message})
                    continue
                details["reindex_jobs"].append({"kb_id": kb_id, "job_id": launched["job_id"]})
        return {"success": True, "details": details}
    finally:
        storage.close()


def get_file_chunk_sets(*, db_path: str, file_url: str) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        file_info = storage.get_file_by_url(file_url)
        if not file_info or file_info.get("deleted_at") or not file_info.get("local_path"):
            raise FileWriteError("File not found", status_code=404)
        rows = storage.list_file_chunk_sets(file_url)
        return {"file_url": file_url, "chunk_sets": rows, "count": len(rows)}
    finally:
        storage.close()


def generate_file_chunk_sets(
    *,
    db_path: str,
    file_url: str,
    payload: dict[str, Any],
    expected_markdown_hash: str | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise FileWriteError("Invalid JSON body")
    warnings = validate_chunk_generation_payload(payload)
    profile_id = str(payload.get("profile_id") or "").strip()
    chunk_size = parse_int_clamped(
        payload.get("chunk_size") or 800, default=800, min_value=1, max_value=10000
    )
    chunk_overlap = parse_int_clamped(
        payload.get("chunk_overlap") or 100, default=100, min_value=0, max_value=10000
    )
    if chunk_overlap >= chunk_size:
        chunk_overlap = max(0, chunk_size - 1)
    splitter = str(payload.get("splitter") or "semantic").strip()
    tokenizer = str(payload.get("tokenizer") or "cl100k_base").strip()
    version = str(payload.get("version") or "v1").strip()
    profile_name = str(payload.get("name") or f"default-{chunk_size}-{chunk_overlap}").strip()

    from ai_actuarial.rag.semantic_chunking import SemanticChunker

    storage = Storage(db_path)
    try:
        from ai_actuarial.rights_site import RightsPending, require_markdown

        proof = require_markdown(storage, file_url, None, ["embed"])
        file_info = storage.get_file_by_url(file_url)
        if not file_info:
            raise FileWriteError("File not found", status_code=404)
        markdown_data = storage.get_file_markdown(file_url)
        markdown_content = (markdown_data or {}).get("markdown_content") or ""
        if not markdown_content.strip():
            raise FileWriteError("No markdown content available for this file")
        markdown_hash = hashlib.sha256(markdown_content.encode("utf-8")).hexdigest()
        if proof and proof["markdown_sha256"] != markdown_hash:
            raise RightsPending("embed", "local", "Markdown changed during chunk creation")
        expected_hash = str(expected_markdown_hash or "").strip()
        if expected_hash and markdown_hash != expected_hash:
            raise FileWriteError(f"Markdown changed for {file_url}; rerun Markdown conversion")

        if profile_id:
            profile = storage.get_chunk_profile(profile_id)
            if not profile:
                raise FileWriteError("chunk profile not found", status_code=404)
        else:
            profile = storage.create_chunk_profile(
                name=profile_name,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                splitter=splitter,
                tokenizer=tokenizer,
                version=version,
                metadata={},
                upsert=True,
            )

        chunk_set = storage.get_or_create_file_chunk_set(
            file_url=file_url,
            profile_id=profile["profile_id"],
            markdown_hash=markdown_hash,
            profile_config_hash=str(profile["config_hash"]),
            status="building",
        )
        if not chunk_set.get("created") and str(chunk_set.get("status") or "") == "ready":
            if int(chunk_set.get("chunk_count") or 0) <= 0:
                raise FileWriteError("ready chunk set has no persisted chunks and is immutable")
            return {
                "contract_version": 1,
                "file_url": file_url,
                "chunk_set_id": chunk_set["chunk_set_id"],
                "profile": profile,
                "profile_id": profile["profile_id"],
                "profile_config_hash": profile["config_hash"],
                "markdown_hash": markdown_hash,
                "chunk_count": chunk_set.get("chunk_count", 0),
                "reused_existing": True,
                "overwrote_existing": False,
                "warnings": warnings,
            }

        max_tokens = int(profile.get("chunk_size") or 800)
        min_tokens = max(20, min(100, max_tokens // 4))
        chunker = SemanticChunker(
            max_tokens=max_tokens,
            min_tokens=min_tokens,
            preserve_headers=True,
            preserve_citations=True,
            include_hierarchy=True,
            model="gpt-4",
        )
        chunks = chunker.chunk_document(markdown_content, metadata={"file_url": file_url})
        payload_chunks = [
            {
                "chunk_index": chunk.chunk_index,
                "content": chunk.content,
                "token_count": chunk.token_count,
                "section_hierarchy": chunk.section_hierarchy,
            }
            for chunk in chunks
        ]
        if not payload_chunks:
            raise FileWriteError("Chunk generation returned no chunks")
        write_res = storage.replace_global_chunks(
            chunk_set_id=chunk_set["chunk_set_id"],
            chunks=payload_chunks,
            overwrite=False,
        )
        return {
            "contract_version": 1,
            "file_url": file_url,
            "chunk_set_id": chunk_set["chunk_set_id"],
            "profile": profile,
            "profile_id": profile["profile_id"],
            "profile_config_hash": profile["config_hash"],
            "markdown_hash": markdown_hash,
            "chunk_count": write_res.get("chunk_count", 0),
            "reused_existing": False,
            "overwrote_existing": False,
            "warnings": warnings,
        }
    except ChunkingException as exc:
        raise FileWriteError(str(exc), status_code=400) from exc
    except ValueError as exc:
        raise FileWriteError(str(exc)) from exc
    finally:
        storage.close()


def get_rag_file_preview(
    *,
    db_path: str,
    file_url: str,
    chunk_set_id: str | None,
    include_sensitive: bool = False,
) -> dict[str, Any]:
    if not file_url:
        raise FileWriteError("file_url parameter is required")
    storage = Storage(db_path)
    try:
        file_info = storage.get_file_by_url(file_url)
        if not file_info or file_info.get("deleted_at") or not file_info.get("local_path"):
            raise FileWriteError("File not found", status_code=404)
        markdown_data = storage.get_file_markdown(file_url) or {}
        chunk_sets = storage.list_file_chunk_sets(file_url)
        selected_chunk_set_id = ""
        if chunk_sets:
            available_ids = {str(item.get("chunk_set_id") or "") for item in chunk_sets}
            if chunk_set_id and chunk_set_id in available_ids:
                selected_chunk_set_id = chunk_set_id
            else:
                selected_chunk_set_id = str(chunk_sets[0].get("chunk_set_id") or "")

        chunks: list[dict[str, Any]] = []
        if selected_chunk_set_id:
            rows = storage._conn.execute(
                """
                SELECT chunk_id, chunk_index, content, token_count, section_hierarchy, created_at
                FROM global_chunks
                WHERE chunk_set_id = ?
                ORDER BY chunk_index
                """,
                (selected_chunk_set_id,),
            ).fetchall()
            for row in rows:
                chunks.append(
                    {
                        "chunk_id": row[0],
                        "chunk_index": row[1],
                        "content": row[2],
                        "token_count": row[3],
                        "section_hierarchy": row[4],
                        "created_at": row[5],
                        "chunk_set_id": selected_chunk_set_id,
                    }
                )

        projected_file_info = {
            "url": file_info["url"],
            "title": file_info["title"],
            "original_filename": file_info.get("original_filename", ""),
            "content_type": file_info.get("content_type", ""),
            "bytes": file_info.get("bytes", 0),
            "sha256": file_info.get("sha256", ""),
            "last_modified": file_info.get("last_modified", ""),
        }
        try:
            path, filename = _resolve_local_file_record(file_info)
            projected_file_info["local_path"] = file_info["local_path"]
            _, media_type = _inline_preview_type(path, filename)
        except (FileWriteError, OSError):
            pass  # Keep Markdown, chunks and recorded metadata when an original cannot be previewed.
        else:
            if media_type == _PDF_MEDIA_TYPE:
                projected_file_info["content_type"] = media_type
        if not include_sensitive:
            for field in SENSITIVE_FILE_FIELDS:
                projected_file_info.pop(field, None)

        return {
            "file_info": projected_file_info,
            "markdown": {
                "content": markdown_data.get("markdown_content", ""),
                "source": markdown_data.get("markdown_source", ""),
                "updated_at": markdown_data.get("markdown_updated_at", ""),
            },
            "chunk_sets": chunk_sets,
            "active_chunk_set_id": selected_chunk_set_id,
            "chunks": chunks,
        }
    finally:
        storage.close()
