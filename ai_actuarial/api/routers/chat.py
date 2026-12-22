from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from ..deps import AuthContext, require_permissions, restricted_kbs
from ..services.chat import (
    ChatApiError,
    apply_session_update,
    clear_conversation_document_scope,
    create_conversation,
    delete_conversation,
    get_conversation_detail,
    list_available_documents,
    list_conversations,
    list_knowledge_bases,
    query_chat,
)

router = APIRouter()


def _db_path(request: Request):
    db_path = getattr(request.app.state, "database", None) or getattr(
        request.app.state, "db_path", None
    )
    if not db_path:
        raise ChatApiError("Database path is unavailable", status_code=500)
    return db_path


def _error_response(exc: ChatApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.payload)


@router.get("/chat/conversations")
def api_list_conversations(
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.conversations")),
):
    """
    List all chat conversations for the authenticated user.

    Returns:
        A list of conversation summaries, each containing the conversation
        ID, title, creation time, last-message timestamp, and message count.

    Raises:
        401: If the request is not authenticated.
        403: If the caller lacks the ``chat.conversations`` permission.
    """
    try:
        payload, session_update = list_conversations(
            db_path=_db_path(request), request=request, auth=auth
        )
        apply_session_update(response, request, session_update)
        return payload
    except ChatApiError as exc:
        return _error_response(exc)


@router.post("/chat/conversations", status_code=201)
def api_create_conversation(
    payload: dict[str, object],
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.conversations")),
):
    try:
        result, session_update = create_conversation(
            db_path=_db_path(request), request=request, auth=auth, payload=payload
        )
        apply_session_update(response, request, session_update)
        return result
    except ChatApiError as exc:
        return _error_response(exc)


@router.get("/chat/conversations/{conversation_id}")
def api_get_conversation(
    conversation_id: str,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.conversations")),
):
    """
    Retrieve the full message history of a specific conversation.

    Path params:
        conversation_id: The unique identifier of the conversation.

    Returns:
        A dict with the conversation metadata (id, title, created_at)
        and a ``messages`` list containing all turns with role, content,
        and timestamps.

    Raises:
        401: If the request is not authenticated.
        403: If the caller lacks the ``chat.conversations`` permission.
        404: If the conversation does not exist or belongs to another user.
    """
    try:
        payload, session_update = get_conversation_detail(
            db_path=_db_path(request), request=request, auth=auth, conversation_id=conversation_id
        )
        apply_session_update(response, request, session_update)
        return payload
    except ChatApiError as exc:
        return _error_response(exc)


@router.delete("/chat/conversations/{conversation_id}")
def api_delete_conversation(
    conversation_id: str,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.conversations")),
):
    try:
        payload, session_update = delete_conversation(
            db_path=_db_path(request), request=request, auth=auth, conversation_id=conversation_id
        )
        apply_session_update(response, request, session_update)
        return payload
    except ChatApiError as exc:
        return _error_response(exc)


@router.delete("/chat/conversations/{conversation_id}/document-scope")
def api_clear_conversation_document_scope(
    conversation_id: str,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.conversations")),
):
    try:
        result, session_update = clear_conversation_document_scope(
            db_path=_db_path(request),
            request=request,
            auth=auth,
            conversation_id=conversation_id,
        )
        apply_session_update(response, request, session_update)
        return result
    except ChatApiError as exc:
        return _error_response(exc)


@router.get("/chat/knowledge-bases")
def api_list_chat_knowledge_bases(
    request: Request,
    auth: AuthContext = Depends(require_permissions("chat.view")),
):
    try:
        response = list_knowledge_bases(db_path=_db_path(request), auth=auth)
        blocked = restricted_kbs(request, auth)
        data = response["data"]
        data["knowledge_bases"] = [
            kb for kb in data["knowledge_bases"] if kb["kb_id"] not in blocked
        ]
        return response
    except ChatApiError as exc:
        return _error_response(exc)


@router.get("/chat/available-documents")
def api_list_available_documents(
    request: Request,
    _auth: AuthContext = Depends(require_permissions("chat.view")),
):
    try:
        return list_available_documents(
            db_path=_db_path(request),
            query=request.query_params,
            blocked=restricted_kbs(request, _auth),
        )
    except ChatApiError as exc:
        return _error_response(exc)


@router.post("/chat/query")
def api_chat_query(
    payload: dict[str, object],
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_permissions("chat.query")),
):
    """
    Send a user message to the RAG chatbot and receive a streamed or
    blocking LLM response backed by the knowledge base.

    Payload:
        conversation_id (str): ID of the conversation to continue,
            or null to start a new one.
        message (str): The user's natural-language query.
        kb_ids (list[str]): Optional list of knowledge-base IDs to
            restrict retrieval to.

    Returns:
        A dict with ``success`` flag and a ``data`` object containing
        ``conversation_id``, ``message_id``, ``response`` (reply text),
        ``citations``, ``retrieved_blocks``, and ``metadata``.

    Raises:
        400: If the payload is malformed or missing required fields.
        401: If the request is not authenticated.
        403: If the caller lacks the ``chat.query`` permission.
        429: If the rate limit for chat queries is exceeded.
        503: If no LLM provider is configured or reachable.
    """
    try:
        result, session_update = query_chat(
            db_path=_db_path(request), request=request, auth=auth, payload=payload
        )
        apply_session_update(response, request, session_update)
        return result
    except ChatApiError as exc:
        error_response = _error_response(exc)
        apply_session_update(error_response, request, exc.session_update)
        return error_response
