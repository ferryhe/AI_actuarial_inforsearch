from __future__ import annotations

import hashlib
import importlib
import json
import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, quote, unquote, urlparse

from itsdangerous import URLSafeSerializer

from ai_actuarial.ai_runtime import infer_embedding_dimension, resolve_ai_function_runtime
from ai_actuarial.answer_policy import current_usage, project_answer
from ai_actuarial.answer_policy import references as evidence_rows
from ai_actuarial.api import deps
from ai_actuarial.api.client_ip import client_ip
from ai_actuarial.api.deps import (
    AuthContext,
    _decode_request_sessions,
    effective_permissions,
    restricted_kbs,
)
from ai_actuarial.chatbot.prompts import build_full_prompt
from ai_actuarial.config import settings as settings
from ai_actuarial.kb_status import classify_kb_status
from ai_actuarial.retrieval_indicators import (
    build_retrieval_indicators,
    normalize_semantic_relevance,
)
from ai_actuarial.shared_auth import AI_CHAT_QUOTA
from ai_actuarial.shared_runtime import SitesConfigError
from ai_actuarial.storage import Storage

logger = logging.getLogger(__name__)


class ChatApiError(Exception):
    def __init__(
        self, message: str, *, status_code: int = 400, payload: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.payload = payload or {"success": False, "error": message}
        self.session_update: dict[str, Any] | None = None


class SessionUpdate(dict):
    pass


class ChatModules(dict):
    pass


VALID_CHAT_MODES = {"expert", "summary", "tutorial", "comparison"}
MAX_DOCUMENT_SOURCES = 3
MAX_DOCUMENT_SOURCE_CONTENT_CHARS = 15000
MAX_DOCUMENT_CONTEXT_CHARS = 45000
MAX_DOCUMENT_FIELD_CHARS = 512
MAX_AGENTIC_SYNTHESIS_CHUNKS = 8
MAX_AGENTIC_SYNTHESIS_CONTENT_CHARS = 4000
MAX_AGENTIC_FALLBACK_ITEMS = 5


def _ensure_conversation_schema(storage: Storage) -> None:
    conn = storage._conn
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            title TEXT,
            kb_id TEXT,
            mode TEXT DEFAULT 'expert',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            message_count INTEGER DEFAULT 0,
            metadata TEXT
        )
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            message_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            citations TEXT,
            created_at TEXT NOT NULL,
            token_count INTEGER,
            metadata TEXT,
            FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
        )
        """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_messages_conversation
        ON messages(conversation_id, created_at)
        """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_conversations_user
        ON conversations(user_id, updated_at DESC)
        """)
    conn.commit()


def _default_conversation_title() -> str:
    return f"New Conversation - {datetime.now(timezone.utc).strftime('%b %d')}"


def _base_chat_modules() -> ChatModules:
    try:
        return ChatModules(
            config=importlib.import_module("ai_actuarial.chatbot.config"),
            conversation=importlib.import_module("ai_actuarial.chatbot.conversation"),
            exceptions=importlib.import_module("ai_actuarial.chatbot.exceptions"),
            knowledge_base=importlib.import_module("ai_actuarial.rag.knowledge_base"),
        )
    except ImportError as exc:  # noqa: BLE001
        raise ChatApiError(
            "Chatbot functionality not available",
            status_code=503,
            payload={"success": False, "error": "Chatbot functionality not available"},
        ) from exc


def _full_chat_modules() -> ChatModules:
    modules = _base_chat_modules()
    try:
        modules.update(
            retrieval=importlib.import_module("ai_actuarial.chatbot.retrieval"),
            llm=importlib.import_module("ai_actuarial.chatbot.llm"),
            router=importlib.import_module("ai_actuarial.chatbot.router"),
        )
        return modules
    except ImportError as exc:  # noqa: BLE001
        raise ChatApiError(
            "Chatbot functionality not available",
            status_code=503,
            payload={"success": False, "error": "Chatbot functionality not available"},
        ) from exc


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _query_values(query: Mapping[str, Any], key: str) -> list[str]:
    getlist = getattr(query, "getlist", None)
    if callable(getlist):
        raw_values = getlist(key)
    else:
        value = query.get(key)
        if isinstance(value, (list, tuple)):
            raw_values = list(value)
        elif value is None:
            raw_values = []
        else:
            raw_values = [value]

    values: list[str] = []
    for raw_value in raw_values:
        for part in str(raw_value or "").split(","):
            normalized = part.strip()
            if normalized and normalized not in values:
                values.append(normalized)
    return values


def _current_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_file_links(raw_file_url: str, *, return_to: str = "/chat") -> dict[str, str]:
    source_url = str(raw_file_url or "").strip()
    if not source_url:
        return {"source_url": "", "file_detail_url": "", "file_preview_url": ""}
    if source_url.startswith("/file-detail"):
        return {"source_url": source_url, "file_detail_url": source_url, "file_preview_url": ""}
    if source_url.startswith("/file-preview"):
        return {"source_url": source_url, "file_detail_url": "", "file_preview_url": source_url}
    if source_url.startswith("/file/"):
        encoded_source = source_url[len("/file/") :].split("?", 1)[0]
        try:
            source_url = unquote(encoded_source)
        except Exception:
            source_url = encoded_source
    elif source_url.startswith("/file_preview"):
        parsed_file_url = parse_qs(urlparse(source_url).query).get("file_url", [""])[0]
        source_url = parsed_file_url or source_url
    elif source_url.startswith("/database/"):
        return {"source_url": source_url, "file_detail_url": source_url, "file_preview_url": ""}

    encoded_source = quote(source_url, safe="")
    encoded_return_to = quote(return_to, safe="")
    return {
        "source_url": source_url,
        "file_detail_url": f"/file-detail?url={encoded_source}&from={encoded_return_to}",
        "file_preview_url": f"/file-preview?file_url={encoded_source}&from={encoded_return_to}",
    }


def _valid_file_name(value: Any) -> str:
    name = _normalize_text(value)
    return name if name and name.lower() != "unknown" else ""


def _file_lookup_url(value: Any) -> str:
    raw_url = _normalize_text(value)
    if not raw_url:
        return ""
    parsed = urlparse(raw_url)
    if parsed.path in {"/file-detail", "/file-preview", "/file_preview"}:
        query = parse_qs(parsed.query)
        return _normalize_text((query.get("url") or query.get("file_url") or [""])[0])
    if raw_url.startswith("/file/"):
        encoded_source = raw_url[len("/file/") :].split("?", 1)[0]
        return _normalize_text(unquote(encoded_source))
    return raw_url


def _file_url_basename(value: Any) -> str:
    file_url = _file_lookup_url(value)
    if not file_url:
        return ""
    path = unquote(urlparse(file_url).path or file_url.split("?", 1)[0])
    return _valid_file_name(path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])


def _reference_display_name(reference: Mapping[str, Any], fallback: str = "Document") -> str:
    return (
        _valid_file_name(reference.get("title"))
        or _valid_file_name(reference.get("filename"))
        or fallback
    )


def _visible_index_references(storage, pending):
    """Check native chunks in one batch, including Ready hits whose text is only a snippet."""
    from ai_actuarial.report_material_site import read_chunk_versions

    archived = {chunk for ref, _, chunk, _ in pending if ref.get("original_version")}
    rows = storage._conn.execute(
        """
        SELECT b.kb_id, b.file_url, g.chunk_id, s.markdown_hash,
               CASE WHEN g.chunk_id = ANY(?::text[]) THEN g.content END AS original
        FROM global_chunks g
        JOIN file_chunk_sets s ON s.chunk_set_id=g.chunk_set_id AND s.status='ready'
        JOIN kb_chunk_bindings b ON b.chunk_set_id=s.chunk_set_id AND b.file_url=s.file_url
        WHERE b.binding_mode='pin' AND g.chunk_id=ANY(?::text[]) AND b.kb_id=ANY(?::text[])
        """,
        (
            list(archived),
            list({chunk for _, _, chunk, _ in pending}),
            list({ref["kb_id"] for ref, _, _, _ in pending}),
        ),
    ).fetchall()
    bound = {(kb, url, chunk): (digest, body) for kb, url, chunk, digest, body in rows}
    originals = {(url, chunk, body) for (_, url, chunk), (_, body) in bound.items() if body}
    proven = (
        read_chunk_versions(storage.database, originals, connection=storage._conn)
        if originals
        else {}
    )
    visible = set()
    for ref, url, chunk, current_digest in pending:
        indexed_digest, body = bound.get((ref["kb_id"], url, chunk), (None, None))
        version = ref.get("original_version")
        if not version:
            # Missing optional archive metadata alone does not invalidate an ordinary result.
            if not indexed_digest or indexed_digest == current_digest:
                visible.add(id(ref))
            continue
        if not body or proven.get((url, chunk, body)) != version:
            continue
        excerpt = ref.get("content") or ref.get("quote")
        if excerpt and excerpt not in body:
            # Ready also emits a whitespace-normalized, bounded section preview.
            from ai_actuarial.agentic_rag.ready_data_tools import _text_snippet

            if ref["chunk_id"] == chunk or excerpt != _text_snippet(body):
                continue
        visible.add(id(ref))
    return visible


def _canonicalize_file_references(
    storage: Storage,
    references: list[dict[str, Any]],
    *,
    blocked: set[str] | None = None,
    document_versions: Mapping[int, list] | None = None,
    full: bool = False,
) -> tuple[set[int], set[int]]:
    """Refresh names once and distinguish denied references from withdrawn public sources."""
    prepared: list[tuple[dict[str, Any], str]] = []
    file_urls: list[str] = []
    seen_urls: set[str] = set()
    versioned_urls = set()
    for reference in references:
        if not isinstance(reference, dict):
            continue
        file_url = _file_lookup_url(reference.get("file_url") or reference.get("source_url"))
        prepared.append((reference, file_url))
        if document_versions and id(reference) in document_versions:
            versioned_urls.add(file_url)
        if file_url and file_url not in seen_urls:
            seen_urls.add(file_url)
            file_urls.append(file_url)

    current_files = {}
    pending = []
    visible = set()
    denied = set()
    if file_urls:
        rows = storage._conn.execute(
            """
            SELECT f.url, f.title, f.original_filename, f.local_path, f.sha256,
                   ARRAY(SELECT kb_id FROM rag_kb_files WHERE file_url=f.url) AS kbs,
                   coalesce(nullif(c.file_sha256,''), c.sha256) AS catalog_sha,
                   nullif(c.bilingual_metadata_json,'')::jsonb -> 'hub_enrichment' AS enrichment,
                   f.deleted_at,
                   CASE WHEN f.url = ANY(?::text[])
                        THEN encode(sha256(convert_to(c.markdown_content, 'UTF8')), 'hex')
                   END AS markdown_sha
            FROM files f LEFT JOIN catalog_items c ON c.file_url=f.url
            WHERE f.url = ANY(?::text[])
            """,
            (list(versioned_urls), file_urls),
        ).fetchall()
        current_files = {row["url"]: row for row in rows}

    for reference, file_url in prepared:
        existing_title = _valid_file_name(reference.get("title"))
        existing_filename = _valid_file_name(reference.get("filename"))
        basename = _file_url_basename(file_url)
        current = current_files.get(file_url)
        # Keep membership for access checks even when a file was soft-deleted.
        members = current["kbs"] if current else []
        if current and current["deleted_at"] is not None:
            current = None
        if blocked is not None:
            kb = reference.get("kb_id")
            version = reference.get("original_version") or {}
            if kb in blocked or (members and set(members) <= blocked):
                denied.add(id(reference))
                permitted = False
            elif not file_url:
                # Old messages and pasted text can have no site identifier.
                permitted = not kb or kb == "document_explanation"
            elif current is None:
                permitted = False
            else:
                raw = current["sha256"]
                enrichment = current["enrichment"] or {}
                permitted = (
                    bool(current["local_path"])
                    and (not current["catalog_sha"] or raw == current["catalog_sha"])
                    and (not kb or kb == "document_explanation" or kb in members)
                )
                if permitted:
                    current_version = not version or (
                        version.get("raw_sha256") == raw
                        and all(
                            version.get(k) == enrichment.get(k)
                            for k in ("content_version_id", "markdown_sha256")
                        )
                    )
                    chunk = str(reference.get("chunk_id") or "").removeprefix(file_url + "#")
                    digest = enrichment.get("markdown_sha256")
                    if (
                        kb
                        and kb != "document_explanation"
                        and chunk.startswith("cs_")
                        and ((full and not current_version) or (not version and digest))
                    ):
                        pending.append((reference, file_url, chunk, digest))
                        permitted = False
                    else:
                        permitted = current_version
                if permitted and document_versions and id(reference) in document_versions:
                    permitted = document_versions[id(reference)] == [
                        raw,
                        current["markdown_sha"],
                        enrichment.get("content_version_id"),
                    ]
            if permitted:
                visible.add(id(reference))
        if current is not None:
            current_title = _valid_file_name(current["title"])
            current_filename = _valid_file_name(current["original_filename"])
            reference["title"] = current_title
            reference["filename"] = current_filename or basename or existing_filename
        elif file_url:
            reference["title"] = ""
            reference["filename"] = existing_filename or basename
        else:
            reference["title"] = existing_title
            reference["filename"] = existing_filename
    if pending:
        visible.update(_visible_index_references(storage, pending))
    return visible, denied


def _chunks_for_llm(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    display_chunks: list[dict[str, Any]] = []
    for chunk in chunks:
        display_chunk = dict(chunk)
        metadata = dict(chunk.get("metadata") or {})
        metadata["filename"] = _reference_display_name(metadata)
        display_chunk["metadata"] = metadata
        display_chunks.append(display_chunk)
    return display_chunks


def _resolve_chat_user(request, auth: AuthContext) -> tuple[str, SessionUpdate | None]:
    token = auth.token or {}
    subject = _normalize_text(token.get("subject"))
    if subject:
        return f"user:{subject}", None

    token_id = token.get("id")
    if token_id is not None:
        return f"token:{token_id}", None

    _cookie_values, session_payloads = _decode_request_sessions(request)
    session_data = next(
        (payload for payload in session_payloads if payload.get("guest_chat_user_id")),
        {},
    )
    guest_id = _normalize_text(session_data.get("guest_chat_user_id"))
    if guest_id.startswith("guest:"):
        return guest_id, None

    guest_id = f"guest:{uuid.uuid4().hex[:16]}"
    session_data["guest_chat_user_id"] = guest_id
    return guest_id, SessionUpdate(session_data)


def apply_session_update(response, request, session_update: SessionUpdate | None) -> None:
    if not session_update:
        return
    secret = str(getattr(request.app.state, "fastapi_session_secret", "") or "")
    if not secret:
        logger.debug("Skipping chat session update because no FastAPI session secret is configured")
        return
    cookie_name = str(
        getattr(request.app.state, "fastapi_session_cookie_name", "session") or "session"
    )
    serializer = URLSafeSerializer(secret, salt="fastapi-session")
    response.set_cookie(
        key=cookie_name,
        value=serializer.dumps(dict(session_update)),
        httponly=bool(getattr(request.app.state, "fastapi_session_cookie_httponly", True)),
        secure=bool(getattr(request.app.state, "fastapi_session_cookie_secure", False)),
        samesite=getattr(request.app.state, "fastapi_session_cookie_samesite", "Lax") or "Lax",
        path=getattr(request.app.state, "fastapi_session_cookie_path", "/") or "/",
        domain=getattr(request.app.state, "fastapi_session_cookie_domain", None) or None,
    )


def _trace_summary(trace):
    return [
        {
            key: entry[key]
            for key in ("tool_name", "status", "result_count")
            if key in entry and isinstance(entry[key], (str, int))
        }
        for entry in evidence_rows(trace)
    ]


def _project_history_metadata(metadata, *, full: bool, blocked: set[str], message: bool = False):
    if not isinstance(metadata, dict):
        return
    metadata.pop("document_versions", None)
    if metadata.get("kb_id") in blocked:
        metadata["kb_id"] = None
    if isinstance(metadata.get("kb_ids"), list):
        metadata["kb_ids"] = [kb for kb in metadata["kb_ids"] if kb not in blocked]
    if not full:
        metadata.pop("document_content", None)
        metadata.pop("citations", None)
        if not message:
            metadata.pop("retrieved_blocks", None)
        if "tool_trace" in metadata:
            metadata["tool_trace"] = _trace_summary(metadata["tool_trace"])
        for key in ("document_scope", "document_sources"):
            if key in metadata:
                metadata[key] = _document_scope_sources(metadata[key])[0]
        if "retry_request" in metadata:
            retry = metadata["retry_request"]
            metadata["retry_request"] = _turn_metadata(
                retry if isinstance(retry, dict) else {}, "failed"
            )["retry_request"]


def _remove_withdrawn_quotes(text, spans, visible_indices):
    # Indices address this turn's saved block order, before filtering retired evidence.
    position = 0
    kept = []
    for start, end, indices in spans:
        if visible_indices.isdisjoint(indices):
            kept.append(text[position:start])
            position = end
    return "".join(kept) + text[position:]


def _project_history(storage, messages, *, full: bool, blocked: set[str]):
    prepared = []
    refs = []
    document_versions = {}
    for message in messages:
        meta = message.get("metadata")
        versions = meta.get("document_versions") if isinstance(meta, dict) else None
        _project_history_metadata(meta, full=full, blocked=blocked, message=True)
        citations = evidence_rows(message.get("citations"))
        blocks = evidence_rows(meta.get("retrieved_blocks")) if isinstance(meta, dict) else []
        if isinstance(versions, dict):
            # Different answers in one conversation can cite different versions of the same URL.
            for ref in (*citations, *blocks):
                url = ref.get("file_url")
                if ref.get("kb_id") == "document_explanation" and url in versions:
                    document_versions[id(ref)] = versions[url]
        refs.extend(citations)
        refs.extend(blocks)
        prepared.append((message, meta or {}, citations, blocks))
    visible, denied = _canonicalize_file_references(
        storage, refs, blocked=blocked, document_versions=document_versions, full=full
    )
    for message, meta, citations, blocks in prepared:
        spans = meta.pop("quote_spans", None)
        withdrawn = [ref for ref in (*blocks, *citations) if id(ref) not in visible]
        if withdrawn:
            if "tool_trace" in meta:
                meta["tool_trace"] = _trace_summary(meta["tool_trace"])
            if message.get("role") == "assistant":
                if any(id(ref) in denied for ref in withdrawn):
                    message["content"] = ""
                elif spans:
                    kept = {i for i, ref in enumerate(blocks or citations) if id(ref) in visible}
                    message["content"] = _remove_withdrawn_quotes(message["content"], spans, kept)
            citations = [ref for ref in citations if id(ref) in visible]
            blocks = [ref for ref in blocks if id(ref) in visible]
        content, citations, blocks = project_answer(
            message.get("content") if message.get("role") == "assistant" else "",
            citations,
            blocks,
            full=full,
            fallback=meta.get("synthesis_source") == "deterministic_fallback",
            withdrawn=() if spans else withdrawn,
        )
        if message.get("role") == "assistant":
            message["content"] = content
        if message.get("citations") is not None:
            message["citations"] = citations
        if "retrieved_blocks" in meta:
            meta["retrieved_blocks"] = blocks
    return messages


def list_conversations(
    *, db_path: str, request, auth: AuthContext
) -> tuple[dict[str, Any], SessionUpdate | None]:
    user_id, session_update = _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    try:
        _ensure_conversation_schema(storage)
        rows = storage._conn.execute(
            """
            SELECT conversation_id, user_id, title, kb_id, mode, created_at,
                   updated_at, message_count, metadata
            FROM conversations
            WHERE user_id = ?
            ORDER BY updated_at DESC
            LIMIT 50 OFFSET 0
            """,
            (user_id,),
        ).fetchall()
        conversations = [
            {
                "conversation_id": row[0],
                "user_id": row[1],
                "title": row[2],
                "kb_id": row[3],
                "mode": row[4],
                "created_at": row[5],
                "updated_at": row[6],
                "message_count": row[7],
                "metadata": json.loads(row[8]) if row[8] else None,
            }
            for row in rows
        ]
        blocked = restricted_kbs(request, auth)
        for conversation in conversations:
            _project_history_metadata(
                conversation["metadata"], full="markdown.read" in auth.permissions, blocked=blocked
            )
            if conversation["kb_id"] in blocked:
                conversation["kb_id"] = None
        return {"success": True, "data": {"conversations": conversations}}, session_update
    finally:
        storage.close()


def create_conversation(
    *, db_path: str, request, auth: AuthContext, payload: dict[str, Any]
) -> tuple[dict[str, Any], SessionUpdate | None]:
    if not isinstance(payload, dict):
        raise ChatApiError("Invalid JSON body", status_code=400)
    mode = _normalize_text(payload.get("mode") or "expert").lower()
    if mode not in VALID_CHAT_MODES:
        raise ChatApiError("Invalid mode", status_code=400)
    kb_id = _normalize_text(payload.get("kb_id")) or None
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None
    if metadata:
        metadata.pop("document_versions", None)

    user_id, session_update = _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    try:
        _ensure_conversation_schema(storage)
        conversation_id = f"conv_{uuid.uuid4().hex[:16]}"
        now = _current_timestamp()
        storage._conn.execute(
            """
            INSERT INTO conversations
            (conversation_id, user_id, title, kb_id, mode, created_at, updated_at, message_count, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                user_id,
                _default_conversation_title(),
                kb_id,
                mode,
                now,
                now,
                0,
                json.dumps(metadata) if metadata else None,
            ),
        )
        storage._conn.commit()
        return {"success": True, "data": {"conversation_id": conversation_id}}, session_update
    finally:
        storage.close()


def clear_conversation_document_scope(
    *, db_path: str, request, auth: AuthContext, conversation_id: str
) -> tuple[dict[str, Any], SessionUpdate | None]:
    user_id, session_update = _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    try:
        _ensure_conversation_schema(storage)
        row = storage._conn.execute(
            "SELECT user_id, metadata FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if not row:
            raise ChatApiError("Conversation not found", status_code=404)
        if row[0] != user_id:
            raise ChatApiError("Access denied", status_code=403)
        metadata = json.loads(row[1]) if row[1] else {}
        _save_conversation_document_scope(
            storage,
            conversation_id=conversation_id,
            metadata=metadata,
            sources=[],
        )
        return {"success": True}, session_update
    finally:
        storage.close()


def get_conversation_detail(
    *, db_path: str, request, auth: AuthContext, conversation_id: str
) -> tuple[dict[str, Any], SessionUpdate | None]:
    user_id, session_update = _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    try:
        _ensure_conversation_schema(storage)
        row = storage._conn.execute(
            """
            SELECT conversation_id, user_id, title, kb_id, mode, created_at,
                   updated_at, message_count, metadata
            FROM conversations
            WHERE conversation_id = ?
            """,
            (conversation_id,),
        ).fetchone()
        conversation = (
            None
            if not row
            else {
                "conversation_id": row[0],
                "user_id": row[1],
                "title": row[2],
                "kb_id": row[3],
                "mode": row[4],
                "created_at": row[5],
                "updated_at": row[6],
                "message_count": row[7],
                "metadata": json.loads(row[8]) if row[8] else None,
            }
        )
        if not conversation:
            raise ChatApiError("Conversation not found", status_code=404)
        if conversation.get("user_id") != user_id:
            raise ChatApiError("Access denied", status_code=403)
        message_rows = storage._conn.execute(
            """
            SELECT message_id, conversation_id, role, content, citations, created_at, token_count, metadata
            FROM messages
            WHERE conversation_id = ?
            ORDER BY created_at ASC, message_order ASC
            """,
            (conversation_id,),
        ).fetchall()
        messages = [
            {
                "message_id": row[0],
                "conversation_id": row[1],
                "role": row[2],
                "content": row[3],
                "citations": json.loads(row[4]) if row[4] else None,
                "created_at": row[5],
                "token_count": row[6],
                "metadata": json.loads(row[7]) if row[7] else None,
            }
            for row in message_rows
        ]
        _backfill_retrieval_indicators(messages)
        blocked = restricted_kbs(request, auth)
        full = "markdown.read" in auth.permissions
        _project_history_metadata(conversation["metadata"], full=full, blocked=blocked)
        if conversation["kb_id"] in blocked:
            conversation["kb_id"] = None
        _project_history(storage, messages, full=full, blocked=blocked)
        return {
            "success": True,
            "data": {"conversation": conversation, "messages": messages},
        }, session_update
    finally:
        storage.close()


def delete_conversation(
    *, db_path: str, request, auth: AuthContext, conversation_id: str
) -> tuple[dict[str, Any], SessionUpdate | None]:
    user_id, session_update = _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    try:
        _ensure_conversation_schema(storage)
        row = storage._conn.execute(
            "SELECT conversation_id, user_id FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        conversation = None if not row else {"conversation_id": row[0], "user_id": row[1]}
        if not conversation:
            raise ChatApiError("Conversation not found", status_code=404)
        if conversation.get("user_id") != user_id:
            raise ChatApiError("Access denied", status_code=403)
        storage._conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
        storage._conn.execute(
            "DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,)
        )
        storage._conn.commit()
        return {"success": True, "message": "Conversation deleted"}, session_update
    finally:
        storage.close()


def _embedding_metadata_matches(
    current: Mapping[str, Any],
    *,
    provider: Any,
    model: Any,
    dimension: Any,
) -> bool:
    current_provider = str(current.get("provider") or "").strip().lower()
    current_model = str(current.get("model") or "").strip()
    current_dimension = current.get("dimension")

    index_provider = str(provider or "").strip().lower()
    index_model = str(model or "").strip()
    index_dimension = dimension

    if index_provider and current_provider and index_provider != current_provider:
        return False
    if index_model and current_model and index_model != current_model:
        return False
    if index_dimension not in (None, "") and current_dimension not in (None, ""):
        try:
            if int(index_dimension) != int(current_dimension):
                return False
        except (TypeError, ValueError):
            return False
    return True


def list_knowledge_bases(*, db_path: str, auth: AuthContext | None = None) -> dict[str, Any]:
    storage = Storage(db_path)
    try:
        if not (auth is None or "tasks.run" in getattr(auth, "permissions", frozenset())):
            rows = storage._conn.execute(
                "SELECT kb_id, name, description, file_count "
                "FROM rag_knowledge_bases ORDER BY created_at DESC"
            ).fetchall()
            knowledge_bases = [
                {"kb_id": row[0], "name": row[1], "description": row[2], "file_count": row[3]}
                for row in rows
            ]
            return {"success": True, "data": {"knowledge_bases": knowledge_bases}}
        embeddings_runtime = resolve_ai_function_runtime("embeddings", storage=storage)
        current_embeddings = {
            "provider": embeddings_runtime.provider,
            "model": embeddings_runtime.model,
            "dimension": infer_embedding_dimension(embeddings_runtime.model),
            "credential_source": embeddings_runtime.credential_source,
            "credential_id": embeddings_runtime.credential_id,
            "stable_credential_id": embeddings_runtime.stable_credential_id,
            "credential_label": embeddings_runtime.credential_label,
            "configured": embeddings_runtime.configured,
            "credential_error": embeddings_runtime.credential_error,
        }
        knowledge_bases: list[dict[str, Any]] = []
        rows = storage._conn.execute("""
            SELECT kb_id, name, description, embedding_provider, embedding_model, embedding_dimension,
                   file_count, chunk_count, manifest_profile
            FROM rag_knowledge_bases
            ORDER BY created_at DESC
            """).fetchall()
        for row in rows:
            kb_id = row[0]
            composition = storage.get_kb_composition_status(kb_id)
            latest_index = composition.get("latest_index") or {}
            has_index = bool(composition.get("has_index"))
            kb_provider = row[3] or "openai"
            kb_model = row[4]
            kb_dimension = row[5]
            manifest_profile = str(row[8] or "general").strip().lower() or "general"
            agentic_manifest = storage.get_agentic_ready_manifest(
                kb_id=kb_id, profile=manifest_profile
            )
            # ``serving_stale`` is produced by ready_data_publication's
            # source-state projection and preserves last-good Ask AI serving.
            source_state = storage.get_agentic_ready_source_state(
                kb_id=kb_id, profile=manifest_profile
            )
            effective_index_provider = latest_index.get("embedding_provider") or kb_provider
            effective_index_model = latest_index.get("embedding_model") or kb_model
            effective_index_dimension = latest_index.get("embedding_dimension")
            if effective_index_dimension in (None, ""):
                effective_index_dimension = kb_dimension
            embedding_compatible = _embedding_metadata_matches(
                current_embeddings,
                provider=effective_index_provider,
                model=effective_index_model,
                dimension=effective_index_dimension,
            )
            status = classify_kb_status(
                composition=composition,
                embedding_compatible=embedding_compatible,
                serving_stale=bool(source_state.get("serving_stale")),
            )
            knowledge_bases.append(
                {
                    "kb_id": kb_id,
                    "name": row[1],
                    "description": row[2],
                    "file_count": row[6],
                    "chunk_count": row[7],
                    "manifest_profile": manifest_profile,
                    "agentic_ready_manifest": agentic_manifest,
                    "embedding_provider": kb_provider,
                    "embedding_model": kb_model,
                    "embedding_dimension": kb_dimension,
                    "index_embedding_provider": effective_index_provider,
                    "index_embedding_model": effective_index_model,
                    "index_embedding_dimension": effective_index_dimension,
                    "index_status": latest_index.get("status")
                    or ("ready" if has_index and effective_index_model else None),
                    "index_built_at": latest_index.get("built_at"),
                    "needs_reindex": bool(composition.get("needs_reindex"))
                    or not embedding_compatible,
                    "needs_reembed": status["needs_reembed"],
                    "reason": status["reason"],
                    "serving": status["serving"],
                    "embedding_compatible": embedding_compatible,
                    "availability": status["availability"],
                    "usable": status["serving"],
                }
            )
        data: dict[str, Any] = {
            "knowledge_bases": knowledge_bases,
            "current_embeddings": current_embeddings,
        }
        return {"success": True, "data": data}
    finally:
        storage.close()


def list_available_documents(
    *, db_path: str, query: Mapping[str, Any], blocked: set[str] | None = None
) -> dict[str, Any]:
    try:
        limit = min(100, max(1, int(query.get("limit", 50))))
        offset = max(0, int(query.get("offset", 0)))
    except (TypeError, ValueError):
        raise ChatApiError("limit and offset must be integers") from None
    categories = _query_values(query, "category")
    categories.extend(
        category for category in _query_values(query, "categories") if category not in categories
    )
    search = _normalize_text(query.get("query"))
    keywords_raw = _normalize_text(query.get("keywords"))
    keywords = (
        [search] if search else [item.strip() for item in keywords_raw.split(",") if item.strip()]
    )

    storage = Storage(db_path)
    try:
        where_parts = [
            "f.deleted_at IS NULL",
            "c.markdown_content IS NOT NULL",
            "c.markdown_content != ''",
        ]
        params: list[Any] = []
        if blocked:
            where_parts.append("""NOT EXISTS (SELECT 1 FROM rag_kb_files k WHERE k.file_url=f.url
                GROUP BY k.file_url HAVING bool_and(k.kb_id = ANY(?::text[])))""")
            params.append(list(blocked))
        if categories:
            category_clauses = []
            for category in categories:
                if category == "__uncategorized__":
                    category_clauses.append("(c.category IS NULL OR TRIM(c.category) = '')")
                else:
                    category_clauses.append(
                        "(c.category = ? OR c.category LIKE ? OR c.category LIKE ? OR c.category LIKE ?)"
                    )
                    params.extend([category, f"{category};%", f"%; {category}", f"%; {category};%"])
            where_parts.append(f"({' OR '.join(category_clauses)})")
        if keywords:
            keyword_clauses = []
            escape_clause = " ESCAPE '!'" if search else ""
            for keyword in keywords:
                keyword_clauses.append(
                    f"(LOWER(f.title) LIKE ?{escape_clause} OR LOWER(f.original_filename) LIKE ?{escape_clause} OR LOWER(c.keywords) LIKE ?{escape_clause})"
                )
                term = keyword.lower()
                if search:
                    term = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                wildcard = f"%{term}%"
                params.extend([wildcard, wildcard, wildcard])
            where_parts.append(f"({' OR '.join(keyword_clauses)})")
        where_sql = " AND ".join(where_parts)
        total = int(
            storage._conn.execute(
                f"SELECT COUNT(*) FROM files f JOIN catalog_items c ON c.file_url = f.url WHERE {where_sql}",
                params,
            ).fetchone()[0]
        )
        rows = storage._conn.execute(
            f"""
            SELECT f.url, f.original_filename, f.title, c.category, c.keywords
            FROM files f
            JOIN catalog_items c ON c.file_url = f.url
            WHERE {where_sql}
            ORDER BY LOWER(TRIM(COALESCE(NULLIF(TRIM(f.title), ''), NULLIF(TRIM(f.original_filename), ''), f.url))), f.url
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        documents = []
        for row in rows:
            raw_keywords = row[4]
            parsed_keywords: list[str]
            if isinstance(raw_keywords, str) and raw_keywords.strip().startswith("["):
                try:
                    loaded = json.loads(raw_keywords)
                    parsed_keywords = [str(item).strip() for item in loaded if str(item).strip()]
                except Exception:
                    parsed_keywords = [
                        item.strip() for item in raw_keywords.split(",") if item.strip()
                    ]
            else:
                parsed_keywords = [
                    item.strip() for item in str(raw_keywords or "").split(",") if item.strip()
                ]
            documents.append(
                {
                    "file_url": row[0],
                    "filename": _valid_file_name(row[1]),
                    "title": _valid_file_name(row[2]),
                    "category": row[3] or "",
                    "keywords": parsed_keywords,
                }
            )
        return {
            "success": True,
            "data": {
                "items": documents,
                "total": total,
                "limit": limit,
                "offset": offset,
                "documents": documents,
            },
        }
    finally:
        storage.close()


def _friendly_no_results_message() -> str:
    return (
        "I couldn't find relevant source material for that question in the selected knowledge bases. "
        "Try broadening the question, selecting a different knowledge base, or asking about a document directly."
    )


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _chat_quota_role(token: dict[str, Any]) -> str:
    role = _normalize_text(token.get("group_name")).lower()
    email_user = token.get("_email_user")
    if not role and isinstance(email_user, dict):
        role = _normalize_text(email_user.get("role")).lower()
    if not role and token.get("_email_user_id") is not None:
        role = "registered"
    return role or "anonymous"


def _record_chat_usage_identity(auth: AuthContext) -> None:
    metrics = current_usage.get()
    if metrics is not None:
        metrics.anonymous = not bool(auth.token)


def _enforce_chat_quota(*, storage: Storage, request, auth: AuthContext) -> None:
    _record_chat_usage_identity(auth)
    token = auth.token or {}
    email_user = token.get("_email_user") if isinstance(token, dict) else None
    role = _chat_quota_role(token) if isinstance(token, dict) else "anonymous"
    if role == "admin":
        return
    limit = AI_CHAT_QUOTA.get(role, AI_CHAT_QUOTA.get("anonymous", 2))
    today = _today_utc()

    if email_user:
        allowed, _count = storage.check_and_increment_ai_chat_quota(
            today, limit, user_id=int(email_user["id"])
        )
    else:
        allowed, _count = storage.check_and_increment_ai_chat_quota(
            today, limit, ip_address=client_ip(request)
        )

    if not allowed:
        upgrade_hint = (
            "Please register to get more queries."
            if role == "anonymous"
            else (
                "Please upgrade to Premium for higher limits."
                if role == "registered"
                else "Daily quota exceeded."
            )
        )
        raise ChatApiError(
            f"Daily AI chat limit reached ({limit}/day). {upgrade_hint}",
            status_code=429,
        )


def _serialize_citations(
    chunks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    citations: list[dict[str, Any]] = []
    retrieved_blocks: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int | None]] = set()
    for chunk in chunks:
        metadata = chunk.get("metadata") or {}
        content = str(chunk.get("content") or "")
        links = _build_file_links(str(metadata.get("file_url") or ""))
        version = metadata.get("original_version")
        exact = {"original_version": version} if isinstance(version, dict) else {}
        source = metadata.get("source")
        if metadata.get("kb_id") == "document_explanation":
            indicators = build_retrieval_indicators(retrieval_method="other")
        else:
            if (
                not source
                and normalize_semantic_relevance(metadata.get("similarity_score")) is not None
            ):
                source = "vector"
            indicators = build_retrieval_indicators(
                similarity_score=metadata.get("similarity_score"),
                semantic_relevance_100=metadata.get("semantic_relevance_100"),
                keyword_relevance_100=metadata.get("keyword_relevance_100"),
                source=source,
                tool=metadata.get("tool"),
                retrieval_method=metadata.get("retrieval_method"),
            )
        block = {
            "title": _valid_file_name(metadata.get("title")),
            "filename": _valid_file_name(metadata.get("filename"))
            or _file_url_basename(links["source_url"]),
            "kb_id": metadata.get("kb_id") or "",
            "kb_name": metadata.get("kb_name") or "",
            "chunk_id": metadata.get("chunk_id") or "",
            "similarity_score": metadata.get("similarity_score"),
            "content": content,
            "source_url": links["source_url"],
            "file_url": links["source_url"],
            "file_detail_url": links["file_detail_url"],
            "file_preview_url": links["file_preview_url"],
            "quote": content[:280].strip(),
            **exact,
            **indicators,
        }
        retrieved_blocks.append(block)
        dedupe_key = (
            links["source_url"]
            or str(metadata.get("filename") or metadata.get("chunk_id") or len(citations)),
            version.get("content_version_id") if exact else None,
        )
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        citations.append(
            {
                "filename": block["filename"],
                "title": _valid_file_name(metadata.get("title")),
                "kb_id": metadata.get("kb_id") or "",
                "kb_name": metadata.get("kb_name") or "",
                "chunk_id": metadata.get("chunk_id") or "",
                "similarity_score": metadata.get("similarity_score"),
                "source_url": links["source_url"],
                "file_url": links["source_url"],
                "file_detail_url": links["file_detail_url"],
                "file_preview_url": links["file_preview_url"],
                "quote": content[:280].strip(),
                **exact,
                **indicators,
            }
        )
    return citations, retrieved_blocks


def _backfill_reference_indicators(reference: dict[str, Any]) -> None:
    if reference.get("kb_id") == "document_explanation":
        reference.update(build_retrieval_indicators(retrieval_method="other"))
        return
    source = reference.get("source")
    if (
        not source
        and not reference.get("retrieval_method")
        and normalize_semantic_relevance(reference.get("similarity_score")) is not None
    ):
        source = "vector"
    reference.update(
        build_retrieval_indicators(
            similarity_score=reference.get("similarity_score"),
            semantic_relevance_100=reference.get("semantic_relevance_100"),
            keyword_relevance_100=reference.get("keyword_relevance_100"),
            source=source,
            tool=reference.get("tool"),
            retrieval_method=reference.get("retrieval_method"),
        )
    )


def _backfill_retrieval_indicators(messages: list[dict[str, Any]]) -> None:
    for message in messages:
        citations = message.get("citations")
        if isinstance(citations, list):
            for citation in citations:
                if isinstance(citation, dict):
                    _backfill_reference_indicators(citation)
        metadata = message.get("metadata")
        if not isinstance(metadata, dict):
            continue
        retrieved_blocks = metadata.get("retrieved_blocks")
        if isinstance(retrieved_blocks, str):
            try:
                retrieved_blocks = json.loads(retrieved_blocks)
            except (TypeError, ValueError):
                retrieved_blocks = []
            metadata["retrieved_blocks"] = retrieved_blocks
        if isinstance(retrieved_blocks, list):
            for block in retrieved_blocks:
                if isinstance(block, dict):
                    _backfill_reference_indicators(block)


def _selected_agentic_kb_id(kb_ids: Any) -> str:
    if isinstance(kb_ids, list):
        selected = [_normalize_text(item) for item in kb_ids if _normalize_text(item)]
    elif isinstance(kb_ids, str) and kb_ids.strip().lower() not in {"", "auto", "all"}:
        selected = [_normalize_text(kb_ids)]
    else:
        selected = []
    if len(selected) != 1:
        raise ChatApiError("Agentic RAG requires exactly one knowledge base", status_code=400)
    return selected[0]


def _agentic_source_fallback_reason(
    storage: Storage,
    *,
    kb_id: str,
    requested_profile: str,
) -> str | None:
    profile = requested_profile
    if not profile:
        row = storage._conn.execute(
            "SELECT manifest_profile FROM rag_knowledge_bases WHERE kb_id = ?",
            (kb_id,),
        ).fetchone()
        profile = _normalize_text(row[0] if row else "")
    profile = profile.lower() or "general"
    publication_state = storage.get_agentic_ready_publication_state(
        kb_id=kb_id,
        profile=profile,
    )
    manifest = storage.get_agentic_ready_manifest(
        kb_id=kb_id,
        profile=profile,
    )
    serving_record = publication_state.get("active_publication") or manifest
    if not serving_record or serving_record.get("status") not in {"ready", "active"}:
        return "agentic_unavailable"
    source_state = storage.get_agentic_ready_source_state(
        kb_id=kb_id,
        profile=profile,
    )
    return "hard_stale" if not bool(source_state["serving_allowed"]) else None


def _filter_agentic_fallback_chunks(
    storage: Storage,
    *,
    kb_id: str,
    chunks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Fail closed against current KB membership for hard-stale fallback results."""
    allowed_file_urls = {
        _normalize_text(row[0])
        for row in storage._conn.execute(
            "SELECT file_url FROM rag_kb_files WHERE kb_id = ?",
            (kb_id,),
        ).fetchall()
        if _normalize_text(row[0])
    }
    retained: list[dict[str, Any]] = []
    for chunk in chunks:
        metadata = chunk.get("metadata") if isinstance(chunk, dict) else None
        if not isinstance(metadata, dict):
            continue
        chunk_kb_id = _normalize_text(metadata.get("kb_id"))
        file_url = _normalize_text(metadata.get("file_url"))
        if chunk_kb_id == kb_id and file_url and file_url in allowed_file_urls:
            retained.append(chunk)
    return retained, len(chunks) - len(retained)


def _agentic_first_text(item: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = _normalize_text(item.get(key))
        if value:
            return value
    return ""


def _agentic_relation_text(item: Mapping[str, Any]) -> str:
    return " ".join(
        part
        for part in (
            _normalize_text(item.get("relation_type")),
            _normalize_text(item.get("target_type")),
            _normalize_text(item.get("target_id")),
        )
        if part
    )


def _coerce_agentic_score(value: Any) -> float | None:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if score < 0:
        return None
    return score


def _serialize_agentic_evidence(
    evidence: Any,
    *,
    kb_id: str,
    kb_name: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = (
        [item for item in evidence if isinstance(item, Mapping)]
        if isinstance(evidence, list)
        else []
    )
    citations: list[dict[str, Any]] = []
    retrieved_blocks: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int | None]] = set()
    for index, item in enumerate(rows):
        file_url = _agentic_first_text(item, ("file_url", "source_url"))
        links = _build_file_links(file_url)
        version = item.get("original_version")
        exact = {"original_version": version} if isinstance(version, dict) else {}
        title = _agentic_first_text(
            item,
            ("title", "heading", "section_heading"),
        )
        filename = _agentic_first_text(item, ("filename",))
        snippet = _agentic_first_text(
            item,
            ("summary", "text_snippet", "text", "content", "quote", "heading", "section_heading"),
        ) or _agentic_relation_text(item)
        score = _coerce_agentic_score(item.get("score"))
        chunk_id = _agentic_first_text(item, ("section_id", "chunk_id", "doc_id", "target_id"))
        indicators = build_retrieval_indicators(
            similarity_score=item.get("similarity_score"),
            semantic_relevance_100=item.get("semantic_relevance_100"),
            keyword_relevance_100=item.get("keyword_relevance_100"),
            source=item.get("source"),
            tool=item.get("tool"),
            retrieval_method=item.get("retrieval_method"),
        )
        block = {
            "title": _valid_file_name(title),
            "filename": _valid_file_name(filename) or _file_url_basename(links["source_url"]),
            "kb_id": kb_id,
            "kb_name": kb_name or kb_id,
            "chunk_id": chunk_id,
            "score": score,
            "content": snippet,
            "source_url": links["source_url"],
            "file_url": links["source_url"],
            "file_detail_url": links["file_detail_url"],
            "file_preview_url": links["file_preview_url"],
            "quote": snippet[:280].strip(),
            **exact,
            **indicators,
        }
        retrieved_blocks.append(block)
        dedupe_key = (
            links["source_url"] or chunk_id or f"agentic-{index}",
            version.get("content_version_id") if exact else None,
        )
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        citations.append(dict(block))
    return citations, retrieved_blocks


def _agentic_blocks_to_llm_chunks(retrieved_blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for index, block in enumerate(retrieved_blocks[:MAX_AGENTIC_SYNTHESIS_CHUNKS], start=1):
        content = _normalize_text(
            block.get("content") or block.get("quote") or block.get("filename")
        )
        if not content:
            continue
        if len(content) > MAX_AGENTIC_SYNTHESIS_CONTENT_CHARS:
            content = content[:MAX_AGENTIC_SYNTHESIS_CONTENT_CHARS].rstrip() + "…"
        chunks.append(
            {
                "content": content,
                "metadata": {
                    "filename": _reference_display_name(block, f"Agentic evidence {index}"),
                    "title": _valid_file_name(block.get("title")),
                    "kb_id": _normalize_text(block.get("kb_id")),
                    "kb_name": _normalize_text(block.get("kb_name")),
                    "score": block.get("score"),
                    "semantic_relevance_100": block.get("semantic_relevance_100"),
                    "keyword_relevance_100": block.get("keyword_relevance_100"),
                    "retrieval_method": block.get("retrieval_method"),
                    "chunk_id": _normalize_text(block.get("chunk_id")) or f"agentic_{index}",
                    "file_url": _normalize_text(block.get("file_url") or block.get("source_url")),
                    "untrusted_context": True,
                    "source": "agentic_rag",
                },
            }
        )
    return chunks


def _deterministic_agentic_fallback_answer(
    query: str, retrieved_blocks: list[dict[str, Any]]
) -> str:
    if not retrieved_blocks:
        return _friendly_no_results_message()
    bullets: list[str] = []
    for block in retrieved_blocks[:MAX_AGENTIC_FALLBACK_ITEMS]:
        title = _reference_display_name(block, "Evidence")
        quote = _normalize_text(block.get("quote") or block.get("content"))
        if len(quote) > 320:
            quote = quote[:320].rstrip() + "…"
        bullets.append(f"- {title}: {quote}" if quote else f"- {title}")
    return (
        f'I found relevant ready-data evidence for "{query}", but could not generate a full narrative answer. '
        "Key evidence:\n" + "\n".join(bullets)
    )


def _synthesize_agentic_response(
    *,
    modules: Mapping[str, Any],
    config: Any,
    storage: Storage,
    query: str,
    retrieved_blocks: list[dict[str, Any]],
    mode: str,
    conversation_history: list[dict[str, Any]],
) -> tuple[str, str]:
    chunks = _agentic_blocks_to_llm_chunks(retrieved_blocks)
    if not chunks:
        return _friendly_no_results_message(), "deterministic_fallback"
    fallback = _deterministic_agentic_fallback_answer(query, retrieved_blocks)
    try:
        llm_client = modules["llm"].LLMClient(config, storage=storage)
        answer = _normalize_text(
            llm_client.generate_response(
                query=query,
                chunks=chunks,
                mode=mode,
                conversation_history=conversation_history,
            )
        )
        if answer:
            return answer, "llm"
    except Exception as exc:  # pragma: no cover - exact provider errors vary by configured runtime
        logger.warning(
            "Agentic RAG synthesis failed; using deterministic evidence fallback "
            "provider_error_type=%s classification=%s",
            type(exc).__name__,
            getattr(exc, "classification", "provider_error"),
        )
    return fallback, "deterministic_fallback"


def _bounded_source_text(
    value: Any, *, fallback: str = "", max_chars: int = MAX_DOCUMENT_FIELD_CHARS
) -> str:
    text = _normalize_text(value) or fallback
    return text[:max_chars]


def _bounded_document_source_url(
    value: Any, *, max_chars: int = MAX_DOCUMENT_FIELD_CHARS
) -> tuple[str, bool]:
    text = _normalize_text(value)
    if not text:
        return "", False
    if len(text) > max_chars:
        return "", True
    return text, False


def _document_scope_sources(value: Any) -> tuple[list[dict[str, str]], bool]:
    if not isinstance(value, list) or len(value) > MAX_DOCUMENT_SOURCES:
        return [], True
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    invalid = False
    for item in value:
        if not isinstance(item, Mapping):
            invalid = True
            continue
        file_url, omitted = _bounded_document_source_url(item.get("file_url"))
        if not isinstance(item.get("file_url"), str) or omitted or not file_url:
            invalid = True
            continue
        if file_url in seen_urls:
            continue
        seen_urls.add(file_url)
        sources.append(
            {
                "file_url": file_url,
                "filename": _bounded_source_text(item.get("filename")),
                "title": _bounded_source_text(item.get("title")),
            }
        )
    return sources, invalid


def _document_scope_from_request(payload: Mapping[str, Any]) -> tuple[list[dict[str, str]], bool]:
    raw_sources = payload.get("document_sources")
    if isinstance(raw_sources, list) and raw_sources:
        return _document_scope_sources(raw_sources)
    if not payload.get("document_file_url"):
        return [], False
    return _document_scope_sources(
        [
            {
                "file_url": payload.get("document_file_url"),
                "filename": payload.get("document_filename"),
                "title": payload.get("document_title"),
            }
        ]
    )


def _document_scope_urls(sources: list[Mapping[str, Any]]) -> set[str]:
    return {str(source.get("file_url") or "") for source in sources if source.get("file_url")}


def _document_scope_matches(left: list[Mapping[str, Any]], right: list[Mapping[str, Any]]) -> bool:
    return len(left) == len(right) and _document_scope_urls(left) == _document_scope_urls(right)


def _source_error(status: int, code: str, message: str) -> ChatApiError:
    return ChatApiError(
        message,
        status_code=status,
        payload={"success": False, "code": code, "error": message, "retryable": status == 422},
    )


def _resolve_document_sources(storage, scope, versions, blocked):
    from ai_actuarial.report_material_site import VISIBLE, has_bound_hub_original

    rows = storage._conn.execute(
        f"""SELECT f.url, f.sha256, f.title, f.original_filename, c.markdown_content,
                   c.markdown_source, coalesce(nullif(c.file_sha256, ''),c.sha256) AS catalog_sha,
                   nullif(c.bilingual_metadata_json,'')::jsonb -> 'hub_enrichment' AS enrichment,
                   ARRAY(SELECT kb_id FROM rag_kb_files WHERE file_url=f.url) AS kbs
            FROM files f LEFT JOIN catalog_items c ON c.file_url=f.url
            WHERE {VISIBLE} AND f.url = ANY(?::text[])""",
        ([source["file_url"] for source in scope],),
    ).fetchall()
    current = {row["url"]: dict(row) for row in rows}
    sources = []
    bound = {}
    for source in scope:
        url = source["file_url"]
        row = current.get(url)
        if not row or (row["kbs"] and set(row["kbs"]) <= blocked):
            raise _source_error(404, "CHAT_DOCUMENT_NOT_FOUND", "Document not found.")
        content = row["markdown_content"] or ""
        if not content.strip():
            raise _source_error(
                422, "CHAT_DOCUMENT_EMPTY", "The selected document has no usable Markdown content."
            )
        digest = hashlib.sha256(content.encode()).hexdigest()
        enrichment = row["enrichment"] or {}
        version = [row["sha256"], digest, enrichment.get("content_version_id")]
        hub_article = "content_version_id" in enrichment
        # The editor revises local Markdown without changing the archived Hub text.
        manual = row["markdown_source"] == "manual"
        if (
            not row["sha256"]
            or row["catalog_sha"] != row["sha256"]
            or (url in versions and versions[url] != version)
            or (hub_article and not manual and enrichment.get("markdown_sha256") != digest)
            or (hub_article and not has_bound_hub_original(storage, url, row["sha256"], enrichment))
        ):
            raise _source_error(
                409,
                "CHAT_DOCUMENT_STALE",
                "The document changed. Select the current version again.",
            )
        bound[url] = version
        sources.append(
            {
                "file_url": url,
                "title": row["title"],
                "filename": row["original_filename"],
                "content": content,
            }
        )
    return sources, bound


def _save_conversation_document_scope(
    storage: Storage,
    *,
    conversation_id: str,
    metadata: Any,
    sources: list[dict[str, str]],
) -> dict[str, Any]:
    updated = dict(metadata) if isinstance(metadata, dict) else {}
    updated["document_scope"] = sources
    if not sources:
        updated.pop("document_versions", None)
    storage._conn.execute(
        "UPDATE conversations SET metadata = ? WHERE conversation_id = ?",
        (json.dumps(updated), conversation_id),
    )
    storage._conn.commit()
    return updated


def _prepare_document_source_chunks(
    *,
    document_content: str,
    document_filename: str,
    document_file_url: str,
    document_sources: list[Any],
    document_title: str = "",
    max_total_chars: int = MAX_DOCUMENT_CONTEXT_CHARS,
    max_content_chars: int = MAX_DOCUMENT_SOURCE_CONTENT_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    has_explicit_sources = bool(document_sources)
    sources = document_sources or [
        {
            "file_url": document_file_url,
            "filename": document_filename,
            "title": document_title,
            "content": document_content,
        }
    ]
    chunks: list[dict[str, Any]] = []
    original_chars = 0
    used_chars = 0
    truncated_sources: list[str] = []
    skipped_sources: list[str] = []
    omitted_file_url_sources: list[str] = []

    for index, source in enumerate(sources, start=1):
        source_dict = source if isinstance(source, dict) else {}
        filename = _bounded_source_text(source_dict.get("filename"))
        title = _bounded_source_text(source_dict.get("title"))
        display_name = _reference_display_name(
            {"title": title, "filename": filename}, f"Document {index}"
        )
        file_url, file_url_omitted = _bounded_document_source_url(source_dict.get("file_url"))
        if file_url_omitted:
            omitted_file_url_sources.append(display_name)
        raw_content = _normalize_text(source_dict.get("content"))
        if not has_explicit_sources:
            raw_content = raw_content or document_content
        original_chars += len(raw_content)

        remaining_chars = max(0, max_total_chars - used_chars)
        if remaining_chars == 0:
            truncated_sources.append(display_name)
            skipped_sources.append(display_name)
            continue
        content_limit = min(max_content_chars, remaining_chars)
        content = raw_content[:content_limit]
        if not content:
            continue
        used_chars += len(content)
        if len(content) < len(raw_content):
            truncated_sources.append(display_name)

        chunks.append(
            {
                "content": content,
                "metadata": {
                    "title": title,
                    "filename": filename,
                    "kb_id": "document_explanation",
                    "kb_name": "Full Document",
                    "similarity_score": 1.0,
                    "chunk_id": f"document_{index}",
                    "file_url": file_url,
                    "untrusted_context": True,
                },
            }
        )

    context_notice = {
        "context_truncated": bool(truncated_sources),
        "original_chars": original_chars,
        "used_chars": used_chars,
        "max_chars": max_total_chars,
        "truncated_sources": truncated_sources,
        "skipped_sources": skipped_sources,
        "omitted_file_url_sources": omitted_file_url_sources,
    }
    return chunks, context_notice


def _estimated_message_tokens(llm_client, messages: list[dict[str, str]], model: str) -> int:
    count_tokens = getattr(
        llm_client, "count_tokens", lambda text, _model=None: max(1, len(text) // 4)
    )
    return 3 + sum(16 + count_tokens(message.get("content", ""), model) for message in messages)


def _call_llm_generate(
    generate: Callable[[list[dict[str, str]]], str], messages: list[dict[str, str]]
) -> str:
    return generate(messages)


def _prepare_budgeted_document_chunks(
    *,
    llm_client,
    config,
    query: str,
    mode: str,
    conversation_history: list[dict[str, Any]],
    document_content: str,
    document_filename: str,
    document_file_url: str,
    document_sources: list[Any],
    document_title: str = "",
    max_document_chars: int = MAX_DOCUMENT_CONTEXT_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    model = str(getattr(config, "model", "") or "")
    output_reserve = max(1, int(getattr(config, "max_tokens", 1000)))
    if bool(getattr(config, "length_recovery_enabled", False)):
        output_reserve = max(
            output_reserve,
            int(getattr(config, "length_recovery_max_tokens", output_reserve)),
        )
    input_budget = max(0, int(getattr(config, "max_context_tokens", 8000)) - output_reserve)

    def prepare(
        limit: int, history: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        candidate_chunks, candidate_notice = _prepare_document_source_chunks(
            document_content=document_content,
            document_filename=document_filename,
            document_file_url=document_file_url,
            document_sources=document_sources,
            document_title=document_title,
            max_total_chars=limit,
        )
        messages = build_full_prompt(
            mode=mode,
            retrieved_chunks=_chunks_for_llm(candidate_chunks),
            query=query,
            conversation_history=history,
        )
        return (
            candidate_chunks,
            candidate_notice,
            _estimated_message_tokens(llm_client, messages, model),
        )

    bounded_history = list(conversation_history)
    while bounded_history:
        minimum_chunks, _, minimum_tokens = prepare(1, bounded_history)
        if minimum_chunks and minimum_tokens <= input_budget:
            break
        bounded_history = bounded_history[1:]

    chunks, notice, estimated_tokens = prepare(max_document_chars, bounded_history)
    if estimated_tokens > input_budget and notice["used_chars"]:
        low, high = 0, notice["used_chars"]
        while low < high:
            midpoint = (low + high + 1) // 2
            _, _, candidate_tokens = prepare(midpoint, bounded_history)
            if candidate_tokens <= input_budget:
                low = midpoint
            else:
                high = midpoint - 1
        chunks, notice, estimated_tokens = prepare(low, bounded_history)

    notice.update(
        {
            "active_model": model,
            "model": model,
            "estimated_prompt_tokens": estimated_tokens,
            "output_reserve": output_reserve,
            "max_context_tokens": int(getattr(config, "max_context_tokens", 8000)),
        }
    )
    return chunks, notice, bounded_history


def _turn_metadata(
    payload: Mapping[str, Any],
    status: str,
    *,
    code: str | None = None,
    retryable: bool | None = None,
) -> dict[str, Any]:
    raw_scope = payload.get("document_scope")
    raw_sources = payload.get("document_sources")
    sources = (
        raw_scope
        if isinstance(raw_scope, list)
        else raw_sources
        if isinstance(raw_sources, list)
        else []
    )
    if not sources and not isinstance(raw_scope, list) and payload.get("document_file_url"):
        sources = [payload]
    document_sources = [
        {
            "file_url": _bounded_document_source_url(
                source.get("file_url") or source.get("document_file_url")
            )[0],
            "filename": _bounded_source_text(
                source.get("filename") or source.get("document_filename")
            ),
            "title": _bounded_source_text(source.get("title") or source.get("document_title")),
        }
        for source in sources
        if isinstance(source, Mapping)
    ]
    metadata: dict[str, Any] = {
        "status": status,
        "retry_request": {
            "mode": _normalize_text(payload.get("mode") or "expert"),
            "rag_mode": _normalize_text(payload.get("rag_mode") or "standard"),
            "kb_ids": (
                [
                    _bounded_source_text(value)
                    for value in payload.get("kb_ids", [])
                    if isinstance(value, str) and _normalize_text(value)
                ]
                if isinstance(payload.get("kb_ids"), list)
                else []
            ),
            "document_sources": document_sources,
        },
    }
    if isinstance(payload.get("document_scope_from"), list):
        metadata["retry_request"]["document_scope_from"] = payload["document_scope_from"]
    if code:
        metadata["error_code"] = code
    if retryable is not None:
        metadata["retryable"] = retryable
    return metadata


def _mark_turn(storage: Storage, message_id: str | None, metadata: dict[str, Any]) -> None:
    if not message_id:
        return
    storage._conn.execute(
        "UPDATE messages SET metadata = ? WHERE message_id = ?",
        (json.dumps(metadata), message_id),
    )
    storage._conn.commit()


def _retrieval_failure_error() -> ChatApiError:
    message = (
        "Knowledge retrieval failed. Retry, or ask an administrator to rebuild "
        "the knowledge base index."
    )
    return ChatApiError(
        message,
        status_code=502,
        payload={
            "success": False,
            "code": "CHAT_RETRIEVAL_FAILED",
            "error": message,
            "retryable": True,
            "data": {},
        },
    )


def _kb_unavailable_error() -> ChatApiError:
    message = "The selected knowledge base is no longer available. Select another knowledge base."
    return ChatApiError(
        message,
        status_code=409,
        payload={
            "success": False,
            "code": "CHAT_KB_UNAVAILABLE",
            "error": message,
            "retryable": False,
            "data": {},
        },
    )


def _conversation_failure_error() -> ChatApiError:
    message = "Chat could not save the response. Please retry."
    return ChatApiError(
        message,
        status_code=500,
        payload={
            "success": False,
            "code": "CHAT_CONVERSATION_FAILED",
            "error": message,
            "retryable": True,
            "data": {},
        },
    )


def _provider_configuration_error() -> ChatApiError:
    message = "The AI provider is not configured correctly. Contact an administrator."
    return ChatApiError(
        message,
        status_code=502,
        payload={
            "success": False,
            "code": "CHAT_PROVIDER_AUTH",
            "error": message,
            "retryable": False,
        },
    )


def _agentic_unavailable_error() -> ChatApiError:
    message = "Agentic ready data is temporarily unavailable. Retry, or contact an administrator."
    return ChatApiError(
        message,
        status_code=503,
        payload={
            "success": False,
            "code": "CHAT_AGENTIC_UNAVAILABLE",
            "error": message,
            "retryable": True,
            "data": {},
        },
    )


def _processing_failure_error() -> ChatApiError:
    message = "Chat processing failed. Please retry."
    return ChatApiError(
        message,
        status_code=500,
        payload={
            "success": False,
            "code": "CHAT_PROCESSING_FAILED",
            "error": message,
            "retryable": True,
            "data": {},
        },
    )


def query_chat(
    *,
    db_path: str,
    request,
    auth: AuthContext,
    payload: dict[str, Any],
    prepaid_session: tuple[str, SessionUpdate | None] | None = None,
) -> tuple[dict[str, Any], SessionUpdate | None]:
    if not isinstance(payload, dict):
        raise ChatApiError("Invalid or missing JSON body", status_code=400)

    message = _normalize_text(payload.get("message"))
    if not message:
        raise ChatApiError("Message is required", status_code=400)
    mode = _normalize_text(payload.get("mode") or "expert").lower()
    if mode not in VALID_CHAT_MODES:
        raise ChatApiError("Invalid mode", status_code=400)
    requested_rag_mode = _normalize_text(payload.get("rag_mode") or "standard").lower()
    if requested_rag_mode not in {"standard", "agentic"}:
        raise ChatApiError("Invalid rag_mode", status_code=400)
    rag_mode = requested_rag_mode
    fallback_reason: str | None = None
    fallback_kb_id: str | None = None
    fallback_membership_filter_applied = False
    fallback_membership_filter_retained_count = 0
    fallback_membership_filter_removed_count = 0

    kb_ids = payload.get("kb_ids")
    conversation_id = _normalize_text(payload.get("conversation_id")) or None
    document_content = _normalize_text(payload.get("document_content"))
    document_filename = _normalize_text(payload.get("document_filename"))
    document_title = _normalize_text(payload.get("document_title"))
    document_file_url = _normalize_text(payload.get("document_file_url"))
    raw_document_sources = payload.get("document_sources")
    document_sources = raw_document_sources if isinstance(raw_document_sources, list) else []
    if "document_sources" in payload and not isinstance(raw_document_sources, list):
        raise ChatApiError("Invalid document_sources.", status_code=400)
    if "document_file_url" in payload and (
        not isinstance(payload["document_file_url"], str) or not document_file_url
    ):
        raise ChatApiError("A document identifier is required.", status_code=400)
    if len(document_sources) > MAX_DOCUMENT_SOURCES:
        raise ChatApiError("Too many files selected; choose up to 3.", status_code=400)
    document_scope_supplied = "document_scope" in payload
    document_scope_clear = payload.get("document_scope_clear") is True
    requested_document_scope: list[dict[str, str]] | None = None
    if document_scope_supplied:
        requested_document_scope, invalid_scope = _document_scope_sources(
            payload.get("document_scope")
        )
        if invalid_scope:
            raise ChatApiError("Invalid document_scope; select up to 3 files.", status_code=400)
    if document_scope_clear and (
        not document_scope_supplied
        or requested_document_scope
        or document_content
        or document_sources
        or document_file_url
    ):
        raise ChatApiError("Invalid document scope clear request.", status_code=400)
    if rag_mode == "agentic" and (
        document_content or document_sources or document_file_url or requested_document_scope
    ):
        raise ChatApiError(
            "Agentic RAG cannot be combined with direct document context", status_code=400
        )
    request_scope_sources, request_scope_invalid = _document_scope_from_request(payload)
    if request_scope_invalid or (
        document_file_url and request_scope_sources[0]["file_url"] != document_file_url
    ):
        raise ChatApiError("Invalid or conflicting document identifiers.", status_code=400)
    agentic_kb_id = _selected_agentic_kb_id(kb_ids) if rag_mode == "agentic" else None
    permissions = effective_permissions(request, auth)
    can_explain = "ai.explain" in permissions
    full = "markdown.read" in permissions
    blocked = restricted_kbs(request, auth)
    explicit_kbs = kb_ids if isinstance(kb_ids, list) else [kb_ids] if kb_ids else []
    if "chat.query" not in permissions or (
        not can_explain
        and (explicit_kbs or agentic_kb_id or request_scope_sources or requested_document_scope)
    ):
        raise _source_error(403 if auth.token else 401, "CHAT_FORBIDDEN", "Permission required.")
    if any(_normalize_text(kb) in blocked for kb in explicit_kbs):
        raise _source_error(404, "CHAT_KB_UNAVAILABLE", "Knowledge base not found.")

    def recheck_access():
        current = auth
        if auth.token and hasattr(getattr(request, "state", None), "auth_context"):
            del request.state.auth_context
            current = deps.get_auth_context(request)
        if (
            any(
                (current.token or {}).get(key) != (auth.token or {}).get(key)
                for key in ("id", "subject", "_email_user_id")
            )
            or not permissions <= effective_permissions(request, current)
            or restricted_kbs(request, current) - blocked
        ):
            raise _source_error(
                403 if current.token else 401, "CHAT_FORBIDDEN", "Permission required."
            )

    modules = _full_chat_modules()

    # The Assistant has already resolved identity and charged the quota for this turn.
    user_id, session_update = prepaid_session or _resolve_chat_user(request, auth)
    storage = Storage(db_path)
    user_message_id: str | None = None
    exceptions = modules["exceptions"]
    try:
        config_error: ValueError | SitesConfigError | None = None
        config_class = modules["config"].ChatbotConfig
        load_unvalidated = getattr(config_class, "load_unvalidated", None)
        try:
            config = (
                load_unvalidated(storage=storage, default_mode=mode)
                if callable(load_unvalidated)
                else config_class.from_config(storage=storage, default_mode=mode)
            )
        except (SitesConfigError, ValueError) as exc:
            config_error = exc
            config = SimpleNamespace(
                available_modes=sorted(VALID_CHAT_MODES),
                max_messages=20,
                max_context_tokens=8000,
            )
        else:
            validate_config = getattr(config, "validate", None)
            if callable(validate_config):
                try:
                    validate_config()
                except ValueError as exc:
                    config_error = exc
        conversation_manager = (
            modules["conversation"].ConversationManager(storage, config)
            if prepaid_session is None
            else None
        )
        requested_profile = _normalize_text(
            payload.get("manifest_profile") or payload.get("profile")
        )
        if config_error is None and requested_rag_mode == "agentic" and agentic_kb_id:
            fallback_reason = _agentic_source_fallback_reason(
                storage,
                kb_id=agentic_kb_id,
                requested_profile=requested_profile,
            )
            if fallback_reason:
                rag_mode = "standard"
                kb_ids = [agentic_kb_id]
                fallback_kb_id = agentic_kb_id
                fallback_membership_filter_applied = fallback_reason == "hard_stale"

        conversation_metadata = {}
        if conversation_manager is None:
            conversation_id = None
        elif conversation_id:
            conversation = conversation_manager.get_conversation(conversation_id)
            if not conversation:
                raise ChatApiError("Conversation not found", status_code=404)
            if conversation.get("user_id") != user_id:
                raise ChatApiError("Access denied", status_code=403)
            if isinstance(conversation.get("metadata"), dict):
                conversation_metadata = conversation["metadata"]
        else:
            conversation_metadata = {
                "kb_ids": kb_ids,
                "mode": mode,
                "rag_mode": rag_mode,
                "requested_rag_mode": requested_rag_mode,
                "effective_rag_mode": rag_mode,
                "fallback_reason": fallback_reason,
                "fallback_kb_id": fallback_kb_id,
            }
        stored_scope_present = "document_scope" in conversation_metadata
        stored_scope: list[dict[str, str]] = []
        stored_scope_invalid = False
        if stored_scope_present:
            stored_scope, stored_scope_invalid = _document_scope_sources(
                conversation_metadata.get("document_scope")
            )

        scope_mismatch = False
        if document_scope_supplied:
            effective_document_scope = requested_document_scope or []
            if effective_document_scope:
                scope_switch = payload.get("document_scope_switch") is True
                if scope_switch and "document_scope_from" in payload:
                    # A failed switch can be resumed only while the original selection still holds.
                    scope_mismatch = payload["document_scope_from"] != [
                        item["file_url"] for item in stored_scope
                    ]
                if (
                    stored_scope_present
                    and not scope_switch
                    and not _document_scope_matches(stored_scope, effective_document_scope)
                ):
                    scope_mismatch = True
                if request_scope_sources:
                    scope_mismatch = scope_mismatch or bool(
                        request_scope_invalid
                        or not _document_scope_matches(
                            effective_document_scope, request_scope_sources
                        )
                    )
            elif document_scope_clear:
                effective_document_scope = []
            elif stored_scope:
                effective_document_scope = stored_scope
                if request_scope_sources:
                    scope_mismatch = bool(
                        request_scope_invalid
                        or not _document_scope_matches(stored_scope, request_scope_sources)
                    )
            elif request_scope_sources:
                scope_mismatch = True
        elif stored_scope:
            effective_document_scope = stored_scope
            if request_scope_sources:
                scope_mismatch = bool(
                    request_scope_invalid
                    or not _document_scope_matches(stored_scope, request_scope_sources)
                )
        else:
            effective_document_scope = request_scope_sources

        if requested_rag_mode == "agentic" and (
            effective_document_scope or (stored_scope_invalid and not document_scope_supplied)
        ):
            raise ChatApiError(
                "Agentic RAG cannot be combined with direct document context", status_code=400
            )

        if effective_document_scope and not can_explain:
            raise _source_error(
                403 if auth.token else 401, "CHAT_FORBIDDEN", "Permission required."
            )
        turn_payload = dict(payload)
        turn_payload.pop("document_scope_from", None)
        turn_payload["document_scope"] = effective_document_scope
        source_error = None
        bound = {}
        if scope_mismatch:
            source_error = _source_error(
                409,
                "CHAT_DOCUMENT_SCOPE_MISMATCH",
                "The supplied document content does not match this conversation's document scope.",
            )
        elif stored_scope_invalid and not (
            document_scope_clear
            or (requested_document_scope and payload.get("document_scope_switch") is True)
        ):
            source_error = _source_error(400, "CHAT_DOCUMENT_INVALID", "Select the document again.")
        elif effective_document_scope:
            versions = conversation_metadata.get("document_versions") or {}
            if requested_document_scope and payload.get("document_scope_switch") is True:
                versions = {}
            try:
                document_sources, bound = _resolve_document_sources(
                    storage, effective_document_scope, versions, blocked
                )
            except ChatApiError as exc:
                source_error = exc

        direct_document = bool(
            document_content
            or document_sources
            or document_file_url
            or effective_document_scope
            or stored_scope_invalid
        )
        validated = source_error is None and config_error is None
        conversation_history = []
        if validated and conversation_manager is not None and conversation_id:
            conversation_manager.project_history = lambda messages: _project_history(
                storage, messages, full=full, blocked=blocked
            )
            conversation_history = conversation_manager.get_context(conversation_id)
        chunks: list[dict[str, Any]] = []
        context_notice: dict[str, Any] = {
            "context_truncated": False,
            "original_chars": 0,
            "used_chars": 0,
            "max_chars": MAX_DOCUMENT_CONTEXT_CHARS,
            "truncated_sources": [],
        }
        prompt_history = conversation_history
        llm_client = None
        if direct_document and validated:
            if effective_document_scope:
                document_content = ""
            llm_client = modules["llm"].LLMClient(config, storage=storage)
            budget_sources = [
                dict(source) for source in document_sources if isinstance(source, Mapping)
            ] or [
                {
                    "content": document_content,
                    "filename": document_filename,
                    "title": document_title,
                    "file_url": document_file_url,
                }
            ]
            if not effective_document_scope:
                _canonicalize_file_references(storage, budget_sources)
            chunks, context_notice, prompt_history = _prepare_budgeted_document_chunks(
                llm_client=llm_client,
                config=config,
                query=message,
                mode=mode,
                conversation_history=prompt_history,
                document_content=document_content,
                document_filename=document_filename,
                document_file_url=document_file_url,
                document_sources=budget_sources,
                document_title=document_title,
            )
            logger.info(
                "Direct document prompt budget original_chars=%s used_chars=%s active_model=%s "
                "estimated_prompt_tokens=%s output_reserve=%s max_context_tokens=%s",
                context_notice["original_chars"],
                context_notice["used_chars"],
                context_notice["active_model"],
                context_notice["estimated_prompt_tokens"],
                context_notice["output_reserve"],
                context_notice["max_context_tokens"],
            )

        # Record failed selections for retry, but never debit them. A denied quota must
        # leave the conversation and its selected scope untouched.
        if prepaid_session is None:
            if validated and (not direct_document or chunks):
                _enforce_chat_quota(storage=storage, request=request, auth=auth)
            else:
                _record_chat_usage_identity(auth)
        if conversation_manager is not None:
            if not conversation_id:
                primary_kb = agentic_kb_id
                if not primary_kb and isinstance(kb_ids, list) and kb_ids:
                    primary_kb = _normalize_text(kb_ids[0]) or None
                elif not primary_kb and isinstance(kb_ids, str) and kb_ids not in {"auto", "all"}:
                    primary_kb = _normalize_text(kb_ids) or None
                conversation_id = conversation_manager.create_conversation(
                    user_id=user_id,
                    kb_id=primary_kb,
                    mode=mode,
                    metadata=conversation_metadata,
                )
            user_message_id = conversation_manager.add_message(
                conversation_id,
                "user",
                message,
                metadata=_turn_metadata(turn_payload, "pending"),
            )
        if source_error is not None:
            raise source_error
        if effective_document_scope:
            conversation_metadata["document_versions"] = bound
        if conversation_manager and (
            document_scope_supplied or effective_document_scope or stored_scope_present
        ):
            _save_conversation_document_scope(
                storage,
                conversation_id=conversation_id,
                metadata=conversation_metadata,
                sources=effective_document_scope,
            )
        if config_error is not None:
            logger.warning(
                "Chat provider configuration failure config_error_type=%s",
                type(config_error).__name__,
            )
            raise _provider_configuration_error() from config_error
        if direct_document and not chunks:
            raise _source_error(
                422,
                "CHAT_CONTEXT_TOO_LARGE",
                "The selected document is too large for the active AI model.",
            )
        quote_spans = []
        if rag_mode == "agentic":
            from .agentic_rag import AgenticRagError, chat_agentic_rag

            manifest_profile = _normalize_text(
                payload.get("manifest_profile") or payload.get("profile")
            )
            agentic_payload: dict[str, Any] = {
                "query": message,
                "kb_id": agentic_kb_id,
                "limit": payload.get("limit", 10),
            }
            if manifest_profile:
                agentic_payload["manifest_profile"] = manifest_profile
                agentic_payload["profile"] = manifest_profile
            try:
                agentic_response = chat_agentic_rag(db_path=db_path, payload=agentic_payload)
            except AgenticRagError as exc:
                logger.warning(
                    "Agentic ready-data failure agentic_error_type=%s",
                    type(exc).__name__,
                )
                raise _agentic_unavailable_error() from exc

            evidence = agentic_response.get("evidence") or agentic_response.get("results") or []
            kb_name = ""
            kb_row = storage._conn.execute(
                "SELECT name FROM rag_knowledge_bases WHERE kb_id = ?",
                (agentic_kb_id,),
            ).fetchone()
            if kb_row:
                kb_name = _normalize_text(kb_row[0])
            citations, retrieved_blocks = _serialize_agentic_evidence(
                evidence,
                kb_id=agentic_kb_id,
                kb_name=kb_name,
            )
            visible, _ = _canonicalize_file_references(
                storage, [*citations, *retrieved_blocks], blocked=blocked, full=full
            )
            citations = [item for item in citations if id(item) in visible]
            retrieved_blocks = [item for item in retrieved_blocks if id(item) in visible]
            recheck_access()
            response_text, synthesis_source = _synthesize_agentic_response(
                modules=modules,
                config=config,
                storage=storage,
                query=message,
                retrieved_blocks=retrieved_blocks,
                mode=mode,
                conversation_history=conversation_history,
            )
            recheck_access()
            response_text, citations, retrieved_blocks = project_answer(
                response_text,
                citations,
                retrieved_blocks,
                full=full,
                fallback=synthesis_source == "deterministic_fallback",
                observe=True,
                quote_spans=quote_spans,
            )
            agentic_metadata = (
                agentic_response.get("metadata")
                if isinstance(agentic_response.get("metadata"), dict)
                else {}
            )
            assistant_metadata = {
                "model": "agentic-ready-data",
                "mode": mode,
                "rag_mode": "agentic",
                "requested_rag_mode": requested_rag_mode,
                "effective_rag_mode": "agentic",
                "fallback_reason": None,
                "fallback_kb_id": None,
                "fallback_membership_filter_applied": False,
                "fallback_membership_filter_retained_count": 0,
                "fallback_membership_filter_removed_count": 0,
                "retrieval_time_ms": 0,
                "generation_time_ms": 0,
                "synthesis_source": synthesis_source,
                "synthesis_model": (
                    getattr(config, "model", None) if synthesis_source == "llm" else None
                ),
                "num_chunks": len(retrieved_blocks),
                "no_results": len(retrieved_blocks) == 0,
                "used_threshold": None,
                "retrieved_blocks": retrieved_blocks,
                "context_truncated": False,
                "context_notice": {
                    "context_truncated": False,
                    "original_chars": 0,
                    "used_chars": 0,
                    "max_chars": 0,
                    "truncated_sources": [],
                },
                "tool_trace": (
                    _trace_summary(agentic_metadata.get("tool_trace"))
                    if not full
                    else agentic_metadata.get("tool_trace") or []
                ),
                "category": agentic_metadata.get("category"),
                "evidence_count": agentic_metadata.get("evidence_count", len(retrieved_blocks)),
                "kb_id": agentic_response.get("kb_id") or agentic_kb_id,
                "profile": agentic_response.get("profile"),
            }
            if quote_spans:
                assistant_metadata["quote_spans"] = quote_spans
            message_id = None
            if conversation_manager is not None:
                message_id = conversation_manager.add_message(
                    conversation_id,
                    "assistant",
                    response_text,
                    citations=citations,
                    metadata=assistant_metadata,
                )
            _mark_turn(storage, user_message_id, _turn_metadata(turn_payload, "succeeded"))
            return {
                "success": True,
                "data": {
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "response": response_text,
                    "citations": citations,
                    "retrieved_blocks": retrieved_blocks,
                    "metadata": {
                        "retrieval_time_ms": 0,
                        "generation_time_ms": 0,
                        "model": "agentic-ready-data",
                        "mode": mode,
                        "rag_mode": "agentic",
                        "requested_rag_mode": requested_rag_mode,
                        "effective_rag_mode": "agentic",
                        "fallback_reason": None,
                        "fallback_kb_id": None,
                        "fallback_membership_filter_applied": False,
                        "fallback_membership_filter_retained_count": 0,
                        "fallback_membership_filter_removed_count": 0,
                        "synthesis_source": assistant_metadata["synthesis_source"],
                        "synthesis_model": assistant_metadata["synthesis_model"],
                        "num_chunks": len(retrieved_blocks),
                        "no_results": len(retrieved_blocks) == 0,
                        "used_threshold": None,
                        "context_truncated": False,
                        "context_notice": assistant_metadata["context_notice"],
                        "tool_trace": assistant_metadata["tool_trace"],
                        "category": assistant_metadata["category"],
                        "evidence_count": assistant_metadata["evidence_count"],
                        "kb_id": assistant_metadata["kb_id"],
                        "profile": assistant_metadata["profile"],
                    },
                },
            }, session_update

        no_results = False
        used_threshold = getattr(config, "similarity_threshold", None)

        if not direct_document and can_explain:
            retriever = None
            normalized_kb_ids: Any = kb_ids
            if kb_ids in (None, "", "all"):
                normalized_kb_ids = None
            elif kb_ids == "auto":
                normalized_kb_ids = (
                    modules["router"].QueryRouter(storage, config).select_kb(message)
                )
            try:
                if blocked:
                    if normalized_kb_ids is None:
                        normalized_kb_ids = [
                            row[0]
                            for row in storage._conn.execute(
                                "SELECT kb_id FROM rag_knowledge_bases ORDER BY created_at DESC"
                            ).fetchall()
                        ]
                    if isinstance(normalized_kb_ids, list):
                        normalized_kb_ids = [kb for kb in normalized_kb_ids if kb not in blocked]
                retriever = modules["retrieval"].RAGRetriever(storage, config)
                if blocked and not normalized_kb_ids:
                    chunks = []
                    no_results = True
                else:
                    chunks = retriever.retrieve(message, normalized_kb_ids)
                used_threshold = getattr(retriever, "last_effective_threshold", used_threshold)
                if fallback_membership_filter_applied and fallback_kb_id:
                    chunks, fallback_membership_filter_removed_count = (
                        _filter_agentic_fallback_chunks(
                            storage,
                            kb_id=fallback_kb_id,
                            chunks=chunks,
                        )
                    )
                    fallback_membership_filter_retained_count = len(chunks)
                    no_results = not chunks
            except exceptions.NoResultsException:
                used_threshold = getattr(retriever, "last_effective_threshold", used_threshold)
                no_results = True
                chunks = []
            except exceptions.EmbeddingConfigurationMismatchException as exc:
                mismatch_message = (
                    "Knowledge base embedding settings do not match its index. "
                    "Reindex the knowledge base before asking again."
                )
                raise ChatApiError(
                    mismatch_message,
                    status_code=409,
                    payload={
                        "success": False,
                        "code": "KB_EMBEDDING_MISMATCH",
                        "error": mismatch_message,
                        "retryable": False,
                        "data": {
                            "kb_id": exc.kb_id,
                            "current_embedding": {
                                "provider": exc.current_provider,
                                "model": exc.current_model,
                                "dimension": exc.current_dimension,
                            },
                            "index_embedding": {
                                "provider": exc.index_provider,
                                "model": exc.index_model,
                                "dimension": exc.index_dimension,
                            },
                            "needs_reindex": exc.needs_reindex,
                        },
                    },
                ) from exc
            except exceptions.InvalidKBException as exc:
                logger.warning(
                    "Selected knowledge base unavailable error_type=%s",
                    type(exc).__name__,
                )
                raise _kb_unavailable_error() from exc
            except exceptions.RetrievalException as exc:
                logger.warning(
                    "Chat retrieval failure retrieval_error_type=%s",
                    type(exc).__name__,
                )
                raise _retrieval_failure_error() from exc

        if chunks and not direct_document:
            visible, _ = _canonicalize_file_references(
                storage,
                [chunk["metadata"] for chunk in chunks if isinstance(chunk.get("metadata"), dict)],
                blocked=blocked,
                full=full,
            )
            chunks = [chunk for chunk in chunks if id(chunk.get("metadata")) in visible]
            no_results = not chunks

        if no_results:
            response_text = _friendly_no_results_message()
            citations: list[dict[str, Any]] = []
            retrieved_blocks: list[dict[str, Any]] = []
        else:
            recheck_access()
            llm_client = llm_client or modules["llm"].LLMClient(config, storage=storage)
            try:
                if direct_document:
                    messages = build_full_prompt(
                        mode=mode,
                        retrieved_chunks=_chunks_for_llm(chunks),
                        query=message,
                        conversation_history=prompt_history,
                    )
                    generate = getattr(llm_client, "generate", None)
                    response_text = (
                        _call_llm_generate(generate, messages)
                        if callable(generate)
                        else llm_client.generate_response(
                            query=message,
                            chunks=_chunks_for_llm(chunks),
                            mode=mode,
                            conversation_history=prompt_history,
                        )
                    )
                else:
                    response_text = llm_client.generate_response(
                        query=message,
                        chunks=_chunks_for_llm(chunks),
                        mode=mode,
                        conversation_history=conversation_history,
                    )
            except Exception as exc:
                is_context_error = getattr(
                    exc, "classification", None
                ) == "context_length" or getattr(exc, "code", None) in {
                    "LLM_CONTEXT_LENGTH",
                    "CHAT_CONTEXT_TOO_LARGE",
                }
                if not direct_document or not is_context_error:
                    raise
                previous_used_chars = context_notice["used_chars"]
                if previous_used_chars <= 1:
                    raise
                chunks, context_notice, prompt_history = _prepare_budgeted_document_chunks(
                    llm_client=llm_client,
                    config=config,
                    query=message,
                    mode=mode,
                    conversation_history=prompt_history,
                    document_content=document_content,
                    document_filename=document_filename,
                    document_file_url=document_file_url,
                    document_sources=budget_sources,
                    document_title=document_title,
                    max_document_chars=previous_used_chars // 2,
                )
                if not chunks or context_notice["used_chars"] >= previous_used_chars:
                    raise
                logger.warning(
                    "Direct document provider context rejection; retrying once original_chars=%s "
                    "used_chars=%s active_model=%s estimated_prompt_tokens=%s output_reserve=%s "
                    "provider_error_type=%s",
                    context_notice["original_chars"],
                    context_notice["used_chars"],
                    context_notice["active_model"],
                    context_notice["estimated_prompt_tokens"],
                    context_notice["output_reserve"],
                    type(exc).__name__,
                )
                recheck_access()
                retry_messages = build_full_prompt(
                    mode=mode,
                    retrieved_chunks=_chunks_for_llm(chunks),
                    query=message,
                    conversation_history=prompt_history,
                )
                generate = getattr(llm_client, "generate", None)
                response_text = (
                    _call_llm_generate(generate, retry_messages)
                    if callable(generate)
                    else llm_client.generate_response(
                        query=message,
                        chunks=_chunks_for_llm(chunks),
                        mode=mode,
                        conversation_history=prompt_history,
                    )
                )
            citations, retrieved_blocks = _serialize_citations(chunks)
            recheck_access()
            response_text, citations, retrieved_blocks = project_answer(
                response_text,
                citations,
                retrieved_blocks,
                full=full,
                observe=True,
                quote_spans=quote_spans,
            )

        assistant_metadata = {
            "model": getattr(config, "model", None),
            "mode": mode,
            "rag_mode": rag_mode,
            "requested_rag_mode": requested_rag_mode,
            "effective_rag_mode": rag_mode,
            "fallback_reason": fallback_reason,
            "fallback_kb_id": fallback_kb_id,
            "fallback_membership_filter_applied": fallback_membership_filter_applied,
            "fallback_membership_filter_retained_count": fallback_membership_filter_retained_count,
            "fallback_membership_filter_removed_count": fallback_membership_filter_removed_count,
            "retrieval_time_ms": 0,
            "generation_time_ms": 0,
            "num_chunks": len(chunks),
            "no_results": no_results,
            "used_threshold": used_threshold,
            "retrieved_blocks": retrieved_blocks,
            "context_truncated": context_notice["context_truncated"],
            "context_notice": context_notice,
        }
        if bound:
            assistant_metadata["document_versions"] = bound
        if quote_spans:
            assistant_metadata["quote_spans"] = quote_spans
        message_id = None
        if conversation_manager is not None:
            message_id = conversation_manager.add_message(
                conversation_id,
                "assistant",
                response_text,
                citations=citations,
                metadata=assistant_metadata,
            )
        _mark_turn(storage, user_message_id, _turn_metadata(turn_payload, "succeeded"))

        return {
            "success": True,
            "data": {
                "conversation_id": conversation_id,
                "message_id": message_id,
                "response": response_text,
                "citations": citations,
                "retrieved_blocks": retrieved_blocks,
                "metadata": {
                    "retrieval_time_ms": 0,
                    "generation_time_ms": 0,
                    "model": getattr(config, "model", None),
                    "mode": mode,
                    "rag_mode": rag_mode,
                    "requested_rag_mode": requested_rag_mode,
                    "effective_rag_mode": rag_mode,
                    "fallback_reason": fallback_reason,
                    "fallback_kb_id": fallback_kb_id,
                    "fallback_membership_filter_applied": fallback_membership_filter_applied,
                    "fallback_membership_filter_retained_count": fallback_membership_filter_retained_count,
                    "fallback_membership_filter_removed_count": fallback_membership_filter_removed_count,
                    "num_chunks": len(chunks),
                    "no_results": no_results,
                    "used_threshold": used_threshold,
                    "context_truncated": context_notice["context_truncated"],
                    "context_notice": context_notice,
                },
            },
        }, session_update
    except ChatApiError as exc:
        exc.session_update = session_update
        if user_message_id and exc.payload.get("code"):
            if (
                exc.payload["code"] == "CHAT_DOCUMENT_EMPTY"
                and requested_document_scope
                and payload.get("document_scope_switch") is True
            ):
                previous = [item["file_url"] for item in stored_scope]
                turn_payload["document_scope_from"] = previous
                exc.payload["data"] = {"document_scope_from": previous}
            _mark_turn(
                storage,
                user_message_id,
                _turn_metadata(
                    turn_payload,
                    "failed",
                    code=str(exc.payload["code"]),
                    retryable=bool(exc.payload.get("retryable", True)),
                ),
            )
            error_data = exc.payload.get("data")
            if not isinstance(error_data, dict):
                error_data = {}
                exc.payload["data"] = error_data
            error_data.setdefault("conversation_id", conversation_id)
            error_data.setdefault("message_id", user_message_id)
            exc.payload.setdefault("conversation_id", conversation_id)
            exc.payload.setdefault("message_id", user_message_id)
        raise
    except Exception as exc:  # noqa: BLE001
        conversation_exc = getattr(exceptions, "ConversationException", None)
        invalid_kb_exc = getattr(exceptions, "InvalidKBException", None)
        llm_exc = getattr(exceptions, "LLMException", None)
        retrieval_exc = getattr(exceptions, "RetrievalException", None)
        if invalid_kb_exc and isinstance(exc, invalid_kb_exc):
            error = _kb_unavailable_error()
            if user_message_id:
                _mark_turn(
                    storage,
                    user_message_id,
                    _turn_metadata(
                        turn_payload,
                        "failed",
                        code="CHAT_KB_UNAVAILABLE",
                        retryable=False,
                    ),
                )
                error.payload["data"].update(
                    {
                        "conversation_id": conversation_id,
                        "message_id": user_message_id,
                    }
                )
                error.payload["conversation_id"] = conversation_id
                error.payload["message_id"] = user_message_id
            logger.warning(
                "Selected knowledge base unavailable error_type=%s",
                type(exc).__name__,
            )
            error.session_update = session_update
            raise error from exc
        if conversation_exc and isinstance(exc, conversation_exc):
            error = _conversation_failure_error()
            if user_message_id:
                _mark_turn(
                    storage,
                    user_message_id,
                    _turn_metadata(
                        turn_payload,
                        "failed",
                        code="CHAT_CONVERSATION_FAILED",
                        retryable=True,
                    ),
                )
                error.payload["data"].update(
                    {
                        "conversation_id": conversation_id,
                        "message_id": user_message_id,
                    }
                )
                error.payload["conversation_id"] = conversation_id
                error.payload["message_id"] = user_message_id
            logger.warning(
                "Chat conversation failure conversation_error_type=%s",
                type(exc).__name__,
            )
            error.session_update = session_update
            raise error from exc
        if llm_exc and isinstance(exc, llm_exc):
            raw_code = str(getattr(exc, "code", ""))
            code = (
                "CHAT_CONTEXT_TOO_LARGE"
                if raw_code in {"CHAT_CONTEXT_TOO_LARGE", "LLM_CONTEXT_LENGTH"}
                or getattr(exc, "classification", None) == "context_length"
                else (
                    "CHAT_PROVIDER_TIMEOUT"
                    if raw_code in {"CHAT_PROVIDER_TIMEOUT", "LLM_PROVIDER_TIMEOUT"}
                    else (
                        "CHAT_PROVIDER_AUTH"
                        if raw_code == "CHAT_PROVIDER_AUTH"
                        else "CHAT_PROVIDER_UPSTREAM"
                    )
                )
            )
            message_by_code = {
                "CHAT_CONTEXT_TOO_LARGE": "The selected document is still too large. Try a shorter file or section.",
                "CHAT_PROVIDER_TIMEOUT": "The AI provider timed out. Please retry.",
                "CHAT_PROVIDER_UPSTREAM": "The AI provider is temporarily unavailable. Please retry.",
                "CHAT_PROVIDER_AUTH": "The AI provider is not configured correctly. Contact an administrator.",
            }
            retryable = bool(getattr(exc, "retryable", code != "CHAT_PROVIDER_AUTH"))
            _mark_turn(
                storage,
                user_message_id,
                _turn_metadata(turn_payload, "failed", code=code, retryable=retryable),
            )
            logger.warning(
                "Chat provider failure active_model=%s provider_error_type=%s classification=%s",
                getattr(locals().get("config"), "model", None),
                type(exc).__name__,
                getattr(exc, "classification", "provider_error"),
            )
            error = ChatApiError(
                message_by_code[code],
                status_code=(
                    422
                    if code == "CHAT_CONTEXT_TOO_LARGE"
                    else 504
                    if code == "CHAT_PROVIDER_TIMEOUT"
                    else 502
                ),
                payload={
                    "success": False,
                    "code": code,
                    "error": message_by_code[code],
                    "retryable": retryable,
                    "conversation_id": conversation_id,
                    "message_id": user_message_id,
                    "data": {
                        "conversation_id": conversation_id,
                        "message_id": user_message_id,
                    },
                },
            )
            error.session_update = session_update
            raise error from exc
        if retrieval_exc and isinstance(exc, retrieval_exc):
            error = _retrieval_failure_error()
            if user_message_id:
                _mark_turn(
                    storage,
                    user_message_id,
                    _turn_metadata(
                        turn_payload,
                        "failed",
                        code="CHAT_RETRIEVAL_FAILED",
                        retryable=True,
                    ),
                )
                error.payload["data"].update(
                    {
                        "conversation_id": conversation_id,
                        "message_id": user_message_id,
                    }
                )
                error.payload["conversation_id"] = conversation_id
                error.payload["message_id"] = user_message_id
            logger.warning(
                "Chat retrieval failure retrieval_error_type=%s",
                type(exc).__name__,
            )
            error.session_update = session_update
            raise error from exc
        if user_message_id:
            error = _processing_failure_error()
            _mark_turn(
                storage,
                user_message_id,
                _turn_metadata(
                    turn_payload,
                    "failed",
                    code="CHAT_PROCESSING_FAILED",
                    retryable=True,
                ),
            )
            error.payload["data"].update(
                {
                    "conversation_id": conversation_id,
                    "message_id": user_message_id,
                }
            )
            error.payload["conversation_id"] = conversation_id
            error.payload["message_id"] = user_message_id
            logger.warning(
                "Chat processing failure processing_error_type=%s",
                type(exc).__name__,
            )
            error.session_update = session_update
            raise error from exc
        raise
    finally:
        storage.close()
