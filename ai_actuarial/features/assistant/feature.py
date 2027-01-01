"""Host-owned identity, quota, provider and executor boundary."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import Event
from typing import Callable
from urllib.parse import urlencode

from ai_actuarial.agent_runtime import Registry, RunContext, RunResult, ToolResult, run
from ai_actuarial.agent_runtime.artifacts import ArtifactError, ArtifactStore
from ai_actuarial.agent_runtime.contracts import AgentBudget
from ai_actuarial.answer_policy import QuoteBudget, observe_copy
from ai_actuarial.api import deps
from ai_actuarial.api.deps import AuthContext, public_permissions_for_request
from ai_actuarial.api.services import chat
from ai_actuarial.assistant.agent_budget import load_agent_budget
from ai_actuarial.assistant.document_research import DocumentResearch, SelectedTarget
from ai_actuarial.assistant.knowledge import SourceCitation, permitted_kbs
from ai_actuarial.assistant.query import FeatureResponse, HelpCitation
from ai_actuarial.postgres import DatabaseConfig, resolve_data_root
from ai_actuarial.skills.document_research import executors as research_executors
from ai_actuarial.skills.document_research.manifest import (
    ARGUMENT_MODELS as RESEARCH_ARGUMENT_MODELS,
)
from ai_actuarial.skills.document_research.manifest import MANIFEST as RESEARCH_MANIFEST
from ai_actuarial.skills.feedback import executors as feedback_executors
from ai_actuarial.skills.feedback.manifest import ARGUMENT_MODELS as FEEDBACK_ARGUMENT_MODELS
from ai_actuarial.skills.feedback.manifest import MANIFEST as FEEDBACK_MANIFEST
from ai_actuarial.skills.resources_updates import executors as resources_executors
from ai_actuarial.skills.resources_updates.manifest import (
    ARGUMENT_MODELS as RESOURCES_ARGUMENT_MODELS,
)
from ai_actuarial.skills.resources_updates.manifest import MANIFEST as RESOURCES_MANIFEST
from ai_actuarial.skills.test_lookup import executors as test_executors
from ai_actuarial.skills.test_lookup.manifest import ARGUMENT_MODELS
from ai_actuarial.skills.test_lookup.manifest import MANIFEST as TEST_MANIFEST
from ai_actuarial.skills.usage_navigation import executors as usage_executors
from ai_actuarial.skills.usage_navigation.manifest import ARGUMENT_MODELS as USAGE_ARGUMENT_MODELS
from ai_actuarial.skills.usage_navigation.manifest import MANIFEST as USAGE_MANIFEST

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    response: FeatureResponse
    runtime: RunResult
    session_update: chat.SessionUpdate | None


def _identity(auth: AuthContext) -> tuple:
    token = auth.token or {}
    return (token.get("id"), token.get("subject"), token.get("_email_user_id"))


def _normalize_json_object_label(raw: str) -> str:
    try:
        action = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if isinstance(action, dict) and action.get("type") == "json_object":
        del action["type"]
        return json.dumps(action, ensure_ascii=False)
    return raw


class AssistantFeature:
    def __init__(self, *, enabled: bool = True):
        self.executors: dict[str, Callable[[dict], ToolResult]] = {
            "test_lookup.search": test_executors.search,
            "test_lookup.detail": test_executors.detail,
            "document_research.find_documents": research_executors.find_documents,
            "document_research.read_document_sections": research_executors.read_document_sections,
            "document_research.search_knowledge": research_executors.search_knowledge,
            "document_research.search_topic": research_executors.search_topic,
            "document_research.readiness": research_executors.readiness,
            "usage_navigation.guide": usage_executors.guide,
            "resources_updates.sources": resources_executors.sources,
            "resources_updates.recent": resources_executors.recent,
            "resources_updates.catalog_search": resources_executors.catalog_search,
            "resources_updates.weekly": resources_executors.weekly,
            "resources_updates.find_documents": resources_executors.find_documents,
            "resources_updates.document_dates": resources_executors.document_dates,
            "feedback.draft": feedback_executors.draft,
        }
        self.registry = Registry(
            tuple(
                replace(item, enabled=enabled)
                for item in (
                    TEST_MANIFEST,
                    RESEARCH_MANIFEST,
                    USAGE_MANIFEST,
                    RESOURCES_MANIFEST,
                    FEEDBACK_MANIFEST,
                )
            ),
            frozenset(self.executors),
        )

    def artifact_store(self, database, data_root=None) -> ArtifactStore:
        return ArtifactStore(
            database,
            data_root or resolve_data_root(),
            executors=frozenset(self.executors),
            argument_models=(
                ARGUMENT_MODELS
                | RESEARCH_ARGUMENT_MODELS
                | USAGE_ARGUMENT_MODELS
                | RESOURCES_ARGUMENT_MODELS
                | FEEDBACK_ARGUMENT_MODELS
            ),
            registered_tools=(
                TEST_MANIFEST.tools
                + RESEARCH_MANIFEST.tools
                + USAGE_MANIFEST.tools
                + RESOURCES_MANIFEST.tools
                + FEEDBACK_MANIFEST.tools
            ),
        )

    def query(
        self,
        *,
        request,
        auth: AuthContext,
        message: str,
        locale: str = "en",
        model: Callable[[str, float], str] | None = None,
        cancelled: Event | None = None,
        deadline: float | None = None,
        selected_target: SelectedTarget | None = None,
        opened_file_url: str | None = None,
        recent_questions: list[str] | None = None,
        budget: AgentBudget | None = None,
    ) -> Outcome:
        initial_identity = _identity(auth)
        initial_scopes = auth.permissions if auth.token else public_permissions_for_request(request)
        if "chat.query" not in initial_scopes:
            raise PermissionError("chat.query required")

        def refresh_authorization() -> tuple[AuthContext, frozenset[str]]:
            if hasattr(request.state, "auth_context"):
                del request.state.auth_context
            current = deps.get_auth_context(request)
            scopes = (
                current.permissions if current.token else public_permissions_for_request(request)
            )
            return current, scopes

        def check_model_authorization() -> None:
            current, scopes = refresh_authorization()
            if _identity(current) != initial_identity or scopes != initial_scopes:
                raise PermissionError("identity or scope changed")

        principal, session_update = chat._resolve_chat_user(request, auth)
        budget = budget or load_agent_budget()
        context = RunContext(
            principal=principal,
            scopes=initial_scopes,
            cancelled=cancelled,
            deadline=deadline,
            budget=budget,
        )
        request.state.assistant_runtime_context = context
        database = getattr(request.app.state, "database", None) or request.app.state.db_path
        storage = chat.Storage(database)
        client = None
        try:
            registry = self.registry
            if isinstance(database, DatabaseConfig) or str(database).startswith(
                ("postgres://", "postgresql://")
            ):
                store = self.artifact_store(database, getattr(request.app.state, "data_root", None))
                try:
                    registry, pinned = store.resolve_active(
                        feature_key="assistant", site_key="default"
                    )
                    request.state.assistant_release_ids = pinned
                    if not pinned:
                        request.state.assistant_release_status = "not_ready"
                        logger.warning(
                            "Assistant skills are not ready: no active releases "
                            "(feature=assistant site=default)"
                        )
                        runtime = RunResult(
                            "", "unavailable", "ASSISTANT_SKILLS_NOT_READY", (), 0, 0, 0, ()
                        )
                        return Outcome(self._response(runtime, locale), runtime, session_update)
                except ArtifactError:
                    request.state.assistant_release_status = "invalid"
                    runtime = RunResult("", "error", "INVALID_SKILL_RELEASE", (), 0, 0, 0, ())
                    return Outcome(self._response(runtime, locale), runtime, session_update)
            if (
                not getattr(request.app.state, "feedback_enabled", False)
                and "feedback" in registry.skills
            ):
                registry = Registry(
                    tuple(
                        replace(skill, enabled=False) if skill.skill_id == "feedback" else skill
                        for skill in registry.skills.values()
                    ),
                    frozenset(self.executors),
                )
            try:
                chat._enforce_chat_quota(storage=storage, request=request, auth=auth)
            except chat.ChatApiError as exc:
                if exc.status_code != 429:
                    raise
                runtime = RunResult("", "error", "QUOTA_EXCEEDED", (), 0, 0, 0, ())
                return Outcome(self._response(runtime, locale), runtime, session_update)
            opened_target = None
            file_row = None
            if opened_file_url is not None:
                if hasattr(request.state, "auth_context"):
                    del request.state.auth_context
                current = deps.get_auth_context(request)
                current_scopes = (
                    current.permissions
                    if current.token
                    else public_permissions_for_request(request)
                )
                if (
                    _identity(current) == initial_identity
                    and {"chat.query", "catalog.read", "files.read"}
                    <= initial_scopes & current_scopes
                ):
                    file_row = storage._conn.execute(
                        "SELECT url FROM files WHERE url = ? AND deleted_at IS NULL",
                        (opened_file_url,),
                    ).fetchone()
                    if file_row and "ai.explain" in initial_scopes & current_scopes:
                        facade = DocumentResearch(
                            storage, authorized_kbs=lambda: permitted_kbs(request, current)
                        )
                        matches = [
                            target
                            for kb_id in permitted_kbs(request, current)
                            if facade._document(
                                target := SelectedTarget(kb_id=kb_id, file_id=opened_file_url)
                            )
                            is not None
                        ]
                        if len(matches) == 1:
                            opened_target = matches[0]
            if model is None:
                from ai_actuarial.chatbot.config import ChatbotConfig
                from ai_actuarial.chatbot.exceptions import LLMException
                from ai_actuarial.chatbot.llm import LLMClient

                config = replace(
                    ChatbotConfig.from_config(storage=storage),
                    max_tokens=budget.initial_tokens,
                    max_retries=budget.max_retries,
                    length_recovery_enabled=True,
                    length_recovery_max_tokens=budget.recovery_tokens,
                )
                client = LLMClient(config, storage=storage)
                client.client = client.client.with_options(max_retries=0)

                def model(prompt: str, _remaining: float) -> str:
                    first_request = True

                    def before_request() -> float:
                        nonlocal first_request
                        check_model_authorization()
                        timeout = context.take_provider_request(prepaid=first_request)
                        first_request = False
                        return timeout

                    extra_body = (
                        {"thinking": {"type": "disabled"}}
                        if config.llm_provider == "deepseek" and config.model == "deepseek-flash"
                        else None
                    )
                    try:
                        raw = client.generate(
                            messages=[
                                {"role": "system", "content": "Return the requested JSON object."},
                                {"role": "user", "content": prompt},
                            ],
                            temperature=0,
                            response_format={"type": "json_object"},
                            extra_body=extra_body,
                            before_request=before_request,
                        )
                    except LLMException as exc:
                        cause = exc.__cause__
                        if isinstance(cause, PermissionError):
                            # Pylint does not narrow the optional cause after the type check.
                            raise PermissionError.with_traceback(
                                cause, cause.__traceback__
                            ) from None
                        raise
                    return _normalize_json_object_label(raw)

            else:
                supplied_model = model

                def model(prompt: str, remaining: float) -> str:
                    check_model_authorization()
                    return supplied_model(prompt, min(remaining, context.remaining()))

            verified_target = opened_target if opened_file_url is not None else selected_target
            found_targets: set[tuple[str, str]] = set()
            found_evidence_targets: dict[str, SelectedTarget] = {}
            body_read_targets: set[tuple[str, str]] = set()
            requested_body_targets: set[tuple[str, str]] = set()
            body_evidence_kbs: dict[str, str] = {}
            excerpts = []
            quote_budget = QuoteBudget(full="markdown.read" in initial_scopes)
            help_citations: dict[str, HelpCitation] = {}
            source_citations: dict[str, SourceCitation] = {}
            resource_file_citations: dict[str, list[SourceCitation]] = {}
            resource_file_targets: dict[str, SelectedTarget | None] = {}
            help_answers: dict[str, str] = {}
            weekly_actions: set[str] = set()
            weekly_guide_ids: set[str] = set()
            weekly_empty: dict[str, str] = {}
            resource_answers: dict[str, str] = {}
            attempted_opened_body = False
            if verified_target is not None:
                current_facade = DocumentResearch(
                    storage, authorized_kbs=lambda: permitted_kbs(request, auth)
                )
                try:
                    if current_facade._document(verified_target) is None:
                        verified_target = None
                except PermissionError:
                    verified_target = None
            initial_accepted_target = verified_target

            def execute(tool, args: dict, run_context: RunContext, _remaining: float) -> ToolResult:
                nonlocal verified_target, attempted_opened_body
                if (
                    opened_target is None
                    and opened_file_url is not None
                    and tool.executor
                    in {
                        "document_research.read_document_sections",
                        "document_research.search_knowledge",
                        "document_research.readiness",
                    }
                    and args.get("file_id") == opened_file_url
                    and (args.get("kb_id"), args.get("file_id")) not in found_targets
                ):
                    attempted_opened_body = True
                current, current_scopes = refresh_authorization()
                if (
                    _identity(current) != initial_identity
                    or not tool.required_scopes <= run_context.scopes
                    or not tool.required_scopes <= current_scopes
                    or (
                        opened_target is not None
                        and not {"catalog.read", "files.read"} <= current_scopes
                    )
                ):
                    raise PermissionError("identity or scope changed")
                if args.get("kb_id") is not None and args["kb_id"] not in permitted_kbs(
                    request, current
                ):
                    raise PermissionError("KB target is outside current scope")
                run_context.remaining()
                if tool.executor in {
                    "document_research.read_document_sections",
                    "document_research.search_knowledge",
                }:
                    requested_body_targets.add((args["kb_id"], args["file_id"]))
                if (
                    attempted_opened_body
                    and opened_target is None
                    and args.get("file_id") == opened_file_url
                    and (args.get("kb_id"), args.get("file_id")) not in found_targets
                ):
                    return ToolResult(
                        "unavailable", {"message": "Opened report body is unavailable."}
                    )
                if tool.executor == "feedback.draft":
                    if not getattr(request.app.state, "feedback_enabled", False):
                        return ToolResult("unavailable", {"message": "Feedback is disabled."})
                    return self.executors[tool.executor]({"text": message})
                if tool.executor == "usage_navigation.guide":
                    result = self.executors[tool.executor](
                        {**args, "language": "zh" if locale.startswith("zh") else "en"}
                    )
                    for evidence_id, item in zip(
                        result.evidence_ids, result.data.get("sections", [])
                    ):
                        help_citations[evidence_id] = HelpCitation(
                            **item["reference"],
                            title=item["document_title"],
                            source_type="help",
                            link=item["link"],
                        )
                        help_answers[evidence_id] = item["content"]
                        if item.get("action") == "/weekly":
                            weekly_actions.add(evidence_id)
                            weekly_guide_ids.add(evidence_id)
                    return result
                if (
                    tool.executor.startswith(("document_research.", "resources_updates."))
                    or tool.result_kind == "catalog_discovery"
                ):
                    if tool.executor in {
                        "document_research.read_document_sections",
                        "document_research.search_knowledge",
                        "document_research.readiness",
                    }:
                        requested = (args["kb_id"], args["file_id"])
                        if (
                            verified_target is not None
                            and requested != (verified_target.kb_id, verified_target.file_id)
                            and requested not in found_targets
                        ):
                            raise PermissionError("New target requires a current find")
                    facade = DocumentResearch(
                        storage,
                        authorized_kbs=lambda: permitted_kbs(request, current),
                        deadline=run_context.deadline,
                        on_embedding=run_context.take_embedding,
                    )
                    result = self.executors[tool.executor](facade, args)
                    if result.status == "ok" and tool.executor.startswith("resources_updates."):
                        answer = resources_executors.grounded_answer(
                            tool.executor, result.data, locale
                        )
                        if answer:
                            resource_answers.update({item: answer for item in result.evidence_ids})
                    if result.status == "ok" and tool.executor in {
                        "resources_updates.recent",
                        "resources_updates.catalog_search",
                    }:
                        files = result.data.get("files", [])
                        cards: list[SourceCitation] = []
                        single_target = None
                        for item in files:
                            url = item.get("source_url") if isinstance(item, dict) else None
                            if not isinstance(url, str) or not url or len(url) > 1024:
                                continue
                            documents = [
                                document
                                for kb_id in permitted_kbs(request, current)
                                if (
                                    document := facade._document(
                                        SelectedTarget(kb_id=kb_id, file_id=url)
                                    )
                                )
                                is not None
                                and document.source_url == url
                            ]
                            document = documents[0] if documents else None
                            cards.append(
                                SourceCitation(
                                    source_type="catalog",
                                    file_id=url,
                                    kb_id=(
                                        document.target.kb_id
                                        if document and len(documents) == 1
                                        else None
                                    ),
                                    title=(
                                        document.title
                                        if document
                                        else str(item.get("title") or url)
                                    ),
                                    link=(
                                        document.internal_link
                                        if document
                                        else "/file-detail?" + urlencode({"url": url})
                                    ),
                                    source_date=(
                                        str(
                                            item.get("publication_date", item.get("published_time"))
                                            or ""
                                        )
                                        or None
                                    ),
                                )
                            )
                            found_targets.update(
                                (member.target.kb_id, member.target.file_id) for member in documents
                            )
                            if len(files) == 1 and len(documents) == 1:
                                single_target = document.target
                        for evidence_id in result.evidence_ids:
                            resource_file_citations[evidence_id] = cards
                            resource_file_targets[evidence_id] = single_target
                    if tool.executor == "resources_updates.weekly" and result.status == "ok":
                        weekly_actions.update(result.evidence_ids)
                        if result.data.get("snapshot") is None:
                            weekly_empty.update(
                                {item: "no_snapshot" for item in result.evidence_ids}
                            )
                        elif result.data.get("total") == 0:
                            weekly_empty.update({item: "no_new" for item in result.evidence_ids})
                    if result.status == "ok" and tool.result_kind == "catalog_discovery":
                        documents = result.discovery_documents()
                        for item in documents:
                            target = SelectedTarget.model_validate(item["target"])
                            current_document = facade._document(target)
                            if (
                                current_document is None
                                or current_document.source_url != item["source_url"]
                            ):
                                raise ValueError("Catalog target is no longer current")
                        found_targets.update(
                            (item["target"]["kb_id"], item["target"]["file_id"])
                            for item in documents
                        )
                        found_evidence_targets.update(
                            (evidence_id, SelectedTarget.model_validate(item["target"]))
                            for evidence_id, item in zip(result.evidence_ids, documents)
                        )
                        source_citations.update(
                            (
                                evidence_id,
                                SourceCitation(
                                    source_type="catalog",
                                    file_id=item["target"]["file_id"],
                                    kb_id=item["target"]["kb_id"],
                                    title=item["title"],
                                    link=item["internal_link"],
                                    source_date=item.get("publication_date"),
                                ),
                            )
                            for evidence_id, item in zip(result.evidence_ids, documents)
                        )
                        if len(documents) == 1:
                            verified_target = SelectedTarget.model_validate(documents[0]["target"])
                    if result.status == "ok" and tool.executor in {
                        "document_research.read_document_sections",
                        "document_research.search_knowledge",
                        "document_research.search_topic",
                    }:
                        sections = result.data.get("sections") or [result.data.get("document", {})]
                        fixed_target = (
                            SelectedTarget(kb_id=args["kb_id"], file_id=args["file_id"])
                            if "file_id" in args
                            else None
                        )
                        documents = {}
                        for evidence_id, section in zip(result.evidence_ids, sections):
                            target = fixed_target or SelectedTarget.model_validate(
                                section["target"]
                            )
                            key = (target.kb_id, target.file_id)
                            if key not in documents:
                                documents[key] = facade._document(target)
                            document = documents[key]
                            body_evidence_kbs[evidence_id] = target.kb_id
                            if section.get("excerpt"):
                                excerpts.append(section["excerpt"])
                            if document is None:
                                raise ValueError("Body source is no longer available")
                            if section.get("section_id") and (
                                section.get("target") != target.model_dump()
                                or section.get("source_url") != document.source_url
                            ):
                                raise ValueError("Body source does not match the current document")
                            source_citations[evidence_id] = SourceCitation(
                                source_type="kb" if section.get("section_id") else "catalog",
                                file_id=target.file_id,
                                kb_id=target.kb_id,
                                section_id=section.get("section_id", ""),
                                title=document.title,
                                link=document.internal_link,
                                source_version=section.get("source_version"),
                                source_date=document.publication_date,
                                stale=section.get("serving_stale", False),
                            )
                            if fixed_target is None:
                                found_targets.add(key)
                                found_evidence_targets[evidence_id] = target
                        if fixed_target is not None:
                            body_read_targets.add((fixed_target.kb_id, fixed_target.file_id))
                            verified_target = fixed_target
                    if (
                        result.status == "not_found"
                        and args.get("file_id")
                        and verified_target is not None
                        and (args["kb_id"], args["file_id"])
                        == (verified_target.kb_id, verified_target.file_id)
                    ):
                        verified_target = None
                    return result
                return self.executors[tool.executor](args)

            def resolve_selected_document(target: dict[str, str]) -> dict | None:
                nonlocal verified_target
                key = (target["kb_id"], target["file_id"])
                if key not in found_targets and (
                    verified_target is None or verified_target.model_dump() != target
                ):
                    return None
                try:
                    if hasattr(request.state, "auth_context"):
                        del request.state.auth_context
                    current = deps.get_auth_context(request)
                    scopes = (
                        current.permissions
                        if current.token
                        else public_permissions_for_request(request)
                    )
                    required = (
                        {"chat.query", "catalog.read", "files.read"}
                        if key in found_targets
                        else {"chat.query", "ai.explain"}
                    )
                    if key in body_read_targets:
                        required.add("ai.explain")
                    if _identity(current) != initial_identity or not required <= scopes:
                        return None
                    facade = DocumentResearch(
                        storage,
                        authorized_kbs=lambda: permitted_kbs(request, current),
                        deadline=context.deadline,
                    )
                    document = facade._document(SelectedTarget.model_validate(target))
                    if (
                        document is None
                        and verified_target is not None
                        and verified_target.model_dump() == target
                    ):
                        verified_target = None
                    return document.model_dump() if document else None
                except TimeoutError:
                    raise
                except Exception:
                    return None

            def revalidate_target(target: SelectedTarget) -> SelectedTarget | None:
                nonlocal verified_target
                try:
                    context.remaining()
                    verified_target = target
                    current = resolve_selected_document(target.model_dump())
                    context.remaining()
                except TimeoutError:
                    verified_target = None
                    return None
                if isinstance(current, dict) and current.get("target") == target.model_dump():
                    return target
                verified_target = None
                return None

            chat_scopes = {"chat.query", "files.read", "ai.explain"}
            runtime = run(
                message=message,
                locale=locale,
                registry=registry,
                context=context,
                model=model,
                execute=execute,
                selected_target=verified_target.model_dump() if verified_target else None,
                opened_file=(
                    {
                        "url": opened_file_url,
                        "detail_link": "/file-detail?" + urlencode({"url": opened_file_url}),
                        "body_access": "available" if opened_target else "unavailable",
                    }
                    if file_row
                    else None
                ),
                recent_questions=recent_questions or [],
                resolve_selected_document=resolve_selected_document,
                source_options=lambda: storage.get_source_options(include_empty=True),
                site_context="the current AI Actuarial InfoSearch site and its permitted holdings",
                can_render_evidence=lambda item: item in help_answers or item in resource_answers,
                allow_chat=chat_scopes <= initial_scopes,
                render_quote=quote_budget.preview,
            )
            if runtime.route_to_chat:
                try:
                    context.remaining()
                    current, scopes = refresh_authorization()
                    if _identity(current) != initial_identity or not chat_scopes <= scopes:
                        raise PermissionError()
                    permitted = set(permitted_kbs(request, auth)) & set(
                        permitted_kbs(request, current)
                    )
                    if not permitted:
                        raise chat.ChatApiError("No permitted Chat knowledge base", status_code=404)
                    available = chat.list_knowledge_bases(db_path=database, auth=current)["data"][
                        "knowledge_bases"
                    ]
                    kb_ids = [
                        kb["kb_id"]
                        for kb in available
                        if kb["kb_id"] in permitted and kb.get("usable") is not False
                    ]
                    agentic = "ai" in kb_ids
                    if (
                        not agentic
                        and len(kb_ids) > 1
                        and any(kb["kb_id"] in kb_ids and "usable" not in kb for kb in available)
                    ):
                        # Standard validates every selected index before searching any of them.
                        statuses = chat.list_knowledge_bases(db_path=database)["data"][
                            "knowledge_bases"
                        ]
                        usable_ids = {kb["kb_id"] for kb in statuses if kb.get("usable")}
                        kb_ids = [kb_id for kb_id in kb_ids if kb_id in usable_ids]
                    if not kb_ids:
                        raise chat.ChatApiError("No available Chat knowledge base", status_code=404)
                    context.remaining()
                    result, _ = chat.query_chat(
                        db_path=database,
                        request=request,
                        auth=current,
                        payload={
                            "message": message,
                            "mode": "expert",
                            "rag_mode": "agentic" if agentic else "standard",
                            "kb_ids": ["ai"] if agentic else kb_ids,
                        },
                        prepaid_session=(principal, session_update),
                    )
                    context.remaining()
                    current, scopes = refresh_authorization()
                    used_kbs = {"ai"} if agentic else set(kb_ids)
                    if (
                        _identity(current) != initial_identity
                        or not chat_scopes <= scopes
                        or not used_kbs <= set(permitted_kbs(request, current))
                    ):
                        raise PermissionError()
                except (PermissionError, TimeoutError, chat.ChatApiError) as exc:
                    if isinstance(exc, PermissionError):
                        code = "SCOPE_REVOKED"
                    elif isinstance(exc, TimeoutError) or exc.status_code == 504:
                        code = "ASSISTANT_TIMEOUT"
                    elif exc.status_code == 404:
                        code = "CHAT_KB_UNAVAILABLE"
                    else:
                        code = "CHAT_UNAVAILABLE"
                    runtime = replace(runtime, availability="error", error_code=code, kind="error")
                    return Outcome(self._response(runtime, locale), runtime, session_update)
                data = result["data"]
                runtime = replace(
                    runtime,
                    answer=(
                        "Chat 没有在选定的知识库中找到与这个问题相关的资料。"
                        if locale.startswith("zh") and data["metadata"]["no_results"]
                        else data["response"]
                    ),
                )
                response = self._response(runtime, locale)
                response.citations = [
                    SourceCitation(
                        source_type="kb",
                        file_id=chat._file_lookup_url(ref["source_url"]),
                        kb_id=ref["kb_id"],
                        section_id=str(ref.get("chunk_id") or ""),
                        title=chat._reference_display_name(ref),
                        link=ref["file_detail_url"],
                    )
                    for ref in data["citations"]
                    if ref.get("kb_id") in used_kbs
                    and ref.get("source_url")
                    and str(ref.get("file_detail_url") or "").startswith("/file-detail?url=")
                ]
                if initial_accepted_target is not None:
                    target = revalidate_target(initial_accepted_target)
                    if target is not None:
                        response.selected_target = target.model_dump()
                return Outcome(response, runtime, session_update)
            partial_prefix = None
            cited_partial_ids = runtime.evidence_ids if runtime.error_code == "NO_EVIDENCE" else ()
            preserve_cited_partial = bool(cited_partial_ids)
            if (
                runtime.error_code in {"NO_EVIDENCE", "TOOL_UNAVAILABLE"}
                or runtime.model_budget_exhausted
            ):
                try:
                    context.remaining()
                except TimeoutError:
                    if preserve_cited_partial:
                        runtime = replace(
                            runtime,
                            availability="error",
                            error_code="ASSISTANT_TIMEOUT",
                            evidence_ids=(),
                        )
                else:
                    if preserve_cited_partial:
                        visible_ids = tuple(
                            item
                            for item in cited_partial_ids
                            if item in help_answers or item in resource_answers
                        )
                    else:
                        latest_result = next(
                            (
                                item
                                for item in reversed(runtime.trace)
                                if item.tool_id.startswith(
                                    ("usage_navigation.", "resources_updates.")
                                )
                            ),
                            None,
                        )
                        visible_ids = (
                            tuple(
                                evidence_id
                                for evidence_id in latest_result.evidence_ids
                                if evidence_id in help_answers or evidence_id in resource_answers
                            )
                            if latest_result is not None and latest_result.status == "ok"
                            else ()
                        )
                    recovered_ids = visible_ids
                    answer = ""
                    availability = "available"
                    error_code = None
                    if not visible_ids and not preserve_cited_partial:
                        discovery_tools = {
                            tool.tool_id
                            for skill in registry.skills.values()
                            for tool in skill.tools
                            if tool.result_kind == "catalog_discovery"
                        }
                        latest_finder = next(
                            (
                                item
                                for item in reversed(runtime.trace)
                                if item.tool_id in discovery_tools
                            ),
                            None,
                        )
                        candidates = []
                        if latest_finder is not None and latest_finder.status == "ok":
                            try:
                                for evidence_id in latest_finder.evidence_ids:
                                    target = found_evidence_targets.get(evidence_id)
                                    citation = source_citations.get(evidence_id)
                                    if (
                                        target is None
                                        or citation is None
                                        or (
                                            initial_accepted_target is not None
                                            and target != initial_accepted_target
                                        )
                                        or (
                                            requested_body_targets
                                            and (target.kb_id, target.file_id)
                                            not in requested_body_targets
                                        )
                                    ):
                                        continue
                                    current = resolve_selected_document(target.model_dump())
                                    if (
                                        isinstance(current, dict)
                                        and current.get("target") == target.model_dump()
                                        and isinstance(current.get("title"), str)
                                        and current["title"].strip()
                                        and isinstance(current.get("internal_link"), str)
                                        and current["internal_link"].strip()
                                    ):
                                        source_citations[evidence_id] = citation.model_copy(
                                            update={
                                                "title": current["title"],
                                                "link": current["internal_link"],
                                                "source_date": current.get("publication_date"),
                                            }
                                        )
                                        candidates.append((evidence_id, current["title"]))
                                context.remaining()
                            except TimeoutError:
                                candidates = []
                        if candidates:
                            recovered_ids = tuple(item[0] for item in candidates)
                            notice = (
                                "候选资料正文未核验："
                                if locale.startswith("zh")
                                else "Candidate document bodies were not verified:"
                            )
                            answer = "\n".join([notice, *(f"- {title}" for _, title in candidates)])
                            availability = "unavailable"
                            error_code = runtime.error_code
                    if preserve_cited_partial and not visible_ids:
                        runtime = replace(
                            runtime,
                            availability="available",
                            error_code=None,
                            evidence_ids=(),
                            kind="clarify",
                        )
                    if recovered_ids:
                        reason = (
                            "模型调用额度已用完，无法核验完整答案"
                            if runtime.model_budget_exhausted
                            else "未能核验完整答案"
                        )
                        partial_prefix = (
                            f"部分结果：{reason}。已核实的部分如下。"
                            if locale.startswith("zh")
                            else (
                                "Partial result: the model-call budget was exhausted before the complete answer could be verified. Verified information follows."
                                if runtime.model_budget_exhausted
                                else "Partial result: the complete answer could not be verified. Verified information follows."
                            )
                        )
                        runtime = replace(
                            runtime,
                            answer=answer,
                            availability=availability,
                            error_code=error_code,
                            evidence_ids=recovered_ids,
                            kind="finish",
                            verified_quote=None,
                        )
            if runtime.verified_quote is not None:
                evidence_id = runtime.evidence_ids[0]
                quote, source_url = runtime.verified_quote
                current_document = (
                    resolve_selected_document(verified_target.model_dump())
                    if verified_target is not None
                    else None
                )
                citation = source_citations.get(evidence_id)
                if (
                    not isinstance(current_document, dict)
                    or verified_target is None
                    or current_document.get("target") != verified_target.model_dump()
                    or current_document.get("source_url") != source_url
                    or citation is None
                    or citation.kb_id != verified_target.kb_id
                    or citation.file_id != verified_target.file_id
                    or evidence_id not in body_evidence_kbs
                    or not isinstance(current_document.get("title"), str)
                    or not current_document["title"]
                    or not isinstance(current_document.get("internal_link"), str)
                    or not current_document["internal_link"]
                    or not isinstance(current_document.get("publication_date"), (str, type(None)))
                ):
                    verified_target = None
                    runtime = replace(
                        runtime,
                        answer="",
                        availability="unavailable",
                        error_code="SCOPE_REVOKED",
                        evidence_ids=(),
                        kind="error",
                        verified_quote=None,
                    )
                else:
                    quote = quote_budget.take(quote)
                    publication_date = current_document.get("publication_date")
                    runtime = replace(
                        runtime,
                        answer=(
                            f"原文：“{quote}”\n来源：《{current_document['title']}》 {source_url}"
                            f"\n发布日期：{publication_date or '未知'}。"
                            if locale.startswith("zh")
                            else f"Exact quote: “{quote}”\nSource: {current_document['title']} {source_url}"
                            f"\nPublication date: {publication_date or 'unknown'}."
                        ),
                    )
                    source_citations[evidence_id] = citation.model_copy(
                        update={
                            "title": current_document["title"],
                            "link": current_document["internal_link"],
                            "source_date": publication_date,
                        }
                    )
            if runtime.error_code in {"SCOPE_REVOKED", "ASSISTANT_TIMEOUT"}:
                verified_target = None
            elif partial_prefix is not None:
                partial_target = initial_accepted_target
                if partial_target is None:
                    grounded_targets = {}
                    for evidence_id in runtime.evidence_ids:
                        target = resource_file_targets.get(
                            evidence_id
                        ) or found_evidence_targets.get(evidence_id)
                        if target is not None:
                            grounded_targets[(target.kb_id, target.file_id)] = target
                    if len(grounded_targets) == 1:
                        partial_target = next(iter(grounded_targets.values()))
                verified_target = (
                    revalidate_target(partial_target) if partial_target is not None else None
                )
            elif runtime.kind == "finish" and len(runtime.evidence_ids) == 1:
                evidence_id = runtime.evidence_ids[0]
                if evidence_id in resource_file_targets:
                    verified_target = resource_file_targets[evidence_id]
                else:
                    verified_target = found_evidence_targets.get(evidence_id, verified_target)
            elif runtime.kind == "finish":
                topic_targets = {
                    (target.kb_id, target.file_id): target
                    for item in runtime.evidence_ids
                    if item in body_evidence_kbs
                    and (target := found_evidence_targets.get(item)) is not None
                }
                if len(topic_targets) == 1:
                    verified_target = next(iter(topic_targets.values()))
            elif runtime.kind != "finish":
                verified_target = (
                    revalidate_target(initial_accepted_target)
                    if initial_accepted_target is not None
                    else None
                )
            if runtime.kind == "finish":
                try:
                    required_scopes = {"chat.query"}
                    for item in runtime.trace:
                        required_scopes.update(
                            registry.tool(item.skill_id, item.tool_id).required_scopes
                        )
                    required_kbs = {
                        body_evidence_kbs[item]
                        for item in runtime.evidence_ids
                        if item in body_evidence_kbs
                    }
                    required_kbs.update(
                        source_citations[item].kb_id
                        for item in runtime.evidence_ids
                        if item in source_citations and source_citations[item].kb_id
                    )
                    required_kbs.update(
                        citation.kb_id
                        for item in runtime.evidence_ids
                        for citation in resource_file_citations.get(item, ())
                        if citation.kb_id
                    )
                    if verified_target is not None:
                        required_kbs.add(verified_target.kb_id)
                    if hasattr(request.state, "auth_context"):
                        del request.state.auth_context
                    current = deps.get_auth_context(request)
                    current_scopes = (
                        current.permissions
                        if current.token
                        else public_permissions_for_request(request)
                    )
                    still_authorized = (
                        _identity(current) == initial_identity
                        and required_scopes <= current_scopes
                        and not (
                            excerpts and quote_budget.full and "markdown.read" not in current_scopes
                        )
                        and required_kbs <= set(permitted_kbs(request, current))
                        and (
                            opened_target is None
                            or {"catalog.read", "files.read"} <= current_scopes
                        )
                    )
                except Exception:
                    still_authorized = False
                if not still_authorized:
                    verified_target = None
                    runtime = replace(
                        runtime,
                        answer="",
                        availability="unavailable",
                        error_code="SCOPE_REVOKED",
                        evidence_ids=(),
                        kind="error",
                    )
            if (
                attempted_opened_body
                and opened_target is None
                and not any(file_id == opened_file_url for _, file_id in body_read_targets)
            ):
                try:
                    if hasattr(request.state, "auth_context"):
                        del request.state.auth_context
                    current = deps.get_auth_context(request)
                    current_scopes = (
                        current.permissions
                        if current.token
                        else public_permissions_for_request(request)
                    )
                    can_reference = (
                        _identity(current) == initial_identity
                        and {"chat.query", "catalog.read", "files.read"}
                        <= initial_scopes & current_scopes
                    )
                    current_file = (
                        storage._conn.execute(
                            "SELECT url FROM files WHERE url = ? AND deleted_at IS NULL",
                            (opened_file_url,),
                        ).fetchone()
                        if can_reference
                        else None
                    )
                except Exception:
                    can_reference = False
                    current_file = None
                if can_reference:
                    answer = (
                        "当前权限下无法读取这份资料的正文，不能说明其内容。"
                        if locale.startswith("zh")
                        else "The report body is unavailable with your current access, so I cannot say what it contains."
                    )
                    if current_file:
                        link = "/file-detail?" + urlencode({"url": opened_file_url})
                        answer += (
                            f"\n\n[打开的资料]({link})"
                            if locale.startswith("zh")
                            else f"\n\n[Opened report]({link})"
                        )
                    runtime = replace(
                        runtime,
                        answer=answer,
                        availability="unavailable",
                        error_code="KNOWLEDGE_UNAVAILABLE",
                        evidence_ids=(),
                        kind="finish",
                        verified_quote=None,
                    )
                else:
                    verified_target = None
                    runtime = replace(
                        runtime,
                        answer="",
                        availability="unavailable",
                        error_code="SCOPE_REVOKED",
                        evidence_ids=(),
                        kind="error",
                        verified_quote=None,
                    )
            response = self._response(runtime, locale)
            response.citations = [
                help_citations[item] for item in runtime.evidence_ids if item in help_citations
            ]
            if runtime.kind == "finish" and runtime.error_code != "SCOPE_REVOKED":
                response.citations.extend(
                    source_citations[item]
                    for item in runtime.evidence_ids
                    if item in source_citations
                )
                response.citations.extend(
                    citation
                    for item in runtime.evidence_ids
                    for citation in resource_file_citations.get(item, [])
                )
            selected_weekly_actions = weekly_actions.intersection(runtime.evidence_ids)
            weekly_used = runtime.kind == "finish" and bool(selected_weekly_actions)
            weekly_guide_used = bool(weekly_guide_ids.intersection(runtime.evidence_ids))
            weekly_access: bool | None = None
            empty = None
            if weekly_used:
                try:
                    if hasattr(request.state, "auth_context"):
                        del request.state.auth_context
                    current = deps.get_auth_context(request)
                    current_scopes = (
                        current.permissions
                        if current.token
                        else public_permissions_for_request(request)
                    )
                    weekly_access = (
                        _identity(current) == initial_identity
                        and {
                            "chat.query",
                            "files.read",
                        }
                        <= current_scopes
                    )
                except Exception:
                    pass
                if weekly_access:
                    empty = next(
                        (
                            weekly_empty[item]
                            for item in runtime.evidence_ids
                            if item in weekly_empty
                        ),
                        None,
                    )
            if runtime.kind == "finish":
                guide_answers = [
                    help_answers[item]
                    for item in runtime.evidence_ids
                    if item in help_answers and item not in weekly_guide_ids
                ]
                grounded = [
                    resource_answers[item]
                    for item in runtime.evidence_ids
                    if item in resource_answers
                ]
                if weekly_guide_used:
                    weekly_guide_answer = (
                        "有快照时，周报页展示最近一期完整已发布的周期，未结束的本周不在其中；也可选择较早的已发布周期。有权访问周报清单时，可打开其中资料阅读详情、原文链接，以及可用的预览或 Markdown。"
                        if locale.startswith("zh")
                        else "When available, the Weekly page shows the latest complete published period. The current week appears once it is complete and published. You can select an older published period. When you can access a weekly list, open a listed file to read its details, source link, and a preview or Markdown when available."
                    )
                    has_weekly_data = bool(selected_weekly_actions - weekly_guide_ids)
                    has_snapshot = has_weekly_data and empty != "no_snapshot"
                    if weekly_access and not has_weekly_data:
                        try:
                            context.remaining()
                            snapshot = storage.get_latest_weekly_snapshot(
                                now=datetime.now(timezone.utc).isoformat()
                            )
                            has_snapshot = snapshot is not None
                            if snapshot is None:
                                weekly_guide_answer += (
                                    " 目前没有完整已发布的周报快照。"
                                    if locale.startswith("zh")
                                    else " No complete published weekly snapshot is available yet."
                                )
                            elif snapshot.get("period_start") and snapshot.get("period_end"):
                                weekly_guide_answer += (
                                    f" 最近已发布周期：{snapshot['period_start']} 至 {snapshot['period_end']}。"
                                    if locale.startswith("zh")
                                    else f" Latest published period: {snapshot['period_start']} to {snapshot['period_end']}."
                                )
                        except Exception:
                            pass
                    if weekly_access and has_snapshot:
                        dashboard_entry = (
                            "仪表盘显示周报卡片时，也可点击‘查看全部’进入周报页。"
                            if locale.startswith("zh")
                            else "If the Dashboard shows the weekly card, its View all link also opens Weekly. "
                        )
                        weekly_guide_answer = dashboard_entry + weekly_guide_answer
                    guide_answers.append(weekly_guide_answer)
                if grounded or guide_answers:
                    parts = [*guide_answers, *grounded]
                    if runtime.answer and (
                        runtime.error_code == "SUMMARY_UNVERIFIED"
                        or any(item in body_evidence_kbs for item in runtime.evidence_ids)
                    ):
                        parts.insert(0, runtime.answer)
                    response.answer = "\n\n".join(dict.fromkeys(parts))
            if weekly_used:
                if weekly_access is not True:
                    if weekly_access is False:
                        notice = (
                            "当前账户无法打开周报页。请登录有资料读取权限的账户，或联系管理员开通权限。"
                            if locale.startswith("zh")
                            else "You cannot open the Weekly page with your current access. Sign in with a permitted account or ask an administrator for access."
                        )
                    else:
                        notice = (
                            "无法核实当前周报访问权限；请重新登录或联系管理员。"
                            if locale.startswith("zh")
                            else "Current Weekly access could not be verified; sign in again or ask an administrator."
                        )
                    response.answer = (response.answer + " " if weekly_guide_used else "") + notice
                else:
                    weekly_entry = (
                        "打开[周报](/weekly)。"
                        if locale.startswith("zh")
                        else "Open [Weekly](/weekly)."
                    )
                    response.answer = f"{weekly_entry}\n\n{response.answer}"
            if runtime.kind == "finish" and runtime.verified_quote is None:
                dated_documents = set()
                for evidence_id in runtime.evidence_ids:
                    if evidence_id not in body_evidence_kbs or evidence_id not in source_citations:
                        continue
                    citation = source_citations[evidence_id]
                    document_key = (citation.kb_id, citation.file_id)
                    if document_key in dated_documents:
                        continue
                    dated_documents.add(document_key)
                    if locale.startswith("zh"):
                        date_text = (
                            f"发布日期：{citation.source_date}。"
                            if citation.source_date
                            else "发布日期未记录。"
                        )
                    else:
                        date_text = (
                            f"Publication date: {citation.source_date}."
                            if citation.source_date
                            else "Publication date not recorded."
                        )
                    response.answer += f"\n\n{citation.title}：{date_text}"
            if (
                runtime.kind == "finish"
                and getattr(request.app.state, "feedback_enabled", False)
                and any(
                    item.tool_id == "feedback.draft" and item.status == "ok"
                    for item in runtime.trace
                )
            ):
                response.intent = "feedback"
                response.feedback_draft = message
                response.answer = (
                    "这只是草稿。请检查、编辑后确认提交；尚未记录。"
                    if locale.startswith("zh")
                    else "This is only a draft. Review, edit and confirm to submit; nothing is recorded yet."
                )
            if (
                partial_prefix
                and runtime.kind == "finish"
                and runtime.error_code != "SCOPE_REVOKED"
            ):
                response.answer = f"{partial_prefix}\n\n{response.answer}"
            if excerpts and runtime.kind == "finish" and not quote_budget.full:
                observe_copy(response.answer, excerpts)
            response.selected_target = verified_target.model_dump() if verified_target else None
            return Outcome(response, runtime, session_update)
        finally:
            if client is not None:
                client.client.close()
            storage.close()

    @staticmethod
    def _response(runtime: RunResult, locale: str) -> FeatureResponse:
        zh = locale.startswith("zh")
        errors = {
            "QUOTA_EXCEEDED": (
                "每日 AI 额度已用完；可免 AI 查阅使用指南，或在 UTC 日期重置后重试。",
                "Daily AI quota reached. Open the guide without AI or retry after the UTC reset.",
            ),
            "SCOPE_REVOKED": (
                "当前身份或权限已变化；请重新登录，或联系管理员确认权限。",
                "Your identity or access changed. Sign in again or ask an administrator to check access.",
            ),
            "ASSISTANT_TIMEOUT": (
                "助手超时；请稍后重试，或免 AI 查阅使用指南。",
                "The assistant timed out. Retry or open the guide without AI.",
            ),
            "PROVIDER_UNAVAILABLE": (
                "模型暂不可用；请稍后重试，或免 AI 查阅使用指南。",
                "The model is unavailable. Retry later or open the guide without AI.",
            ),
            "PROVIDER_RATE_LIMITED": (
                "模型请求过于频繁；请稍后重试，或免 AI 查阅使用指南。",
                "The model is rate limited. Retry later or open the guide without AI.",
            ),
            "NO_EVIDENCE": (
                "没有可核验的当前证据；请缩小问题范围或打开资料原文。",
                "No current evidence was found. Narrow the question or open the source file.",
            ),
            "CHAT_KB_UNAVAILABLE": (
                "当前没有可供小助手通过 Chat 查询的知识库。",
                "No Chat knowledge base is currently available to the assistant.",
            ),
            "CHAT_UNAVAILABLE": (
                "Chat 暂时无法回答，请稍后重试。",
                "Chat could not answer right now. Please retry later.",
            ),
            "ASSISTANT_SKILLS_NOT_READY": (
                "助手暂未就绪。你可以先查阅使用指南。",
                "The assistant is not ready yet. You can still open the user guide.",
            ),
        }
        answer = runtime.answer or (
            errors[runtime.error_code][int(not zh)]
            if runtime.error_code in errors
            else "请补充更多细节或稍后重试。"
            if zh
            else "Please add more detail or retry later."
        )
        routing = 1 if runtime.model_attempts else 0
        return FeatureResponse(
            intent=(
                "answer"
                if runtime.kind == "finish" or runtime.error_code == "ASSISTANT_SKILLS_NOT_READY"
                else "clarify"
            ),
            answer=answer,
            availability=runtime.availability,
            error_code=runtime.error_code,
            generation_attempts=runtime.model_attempts,
            routing_generation_attempts=routing,
            answer_generation_attempts=runtime.model_attempts - routing,
            embedding_attempts=runtime.embedding_attempts,
            stop_reason=runtime.kind,
            evidence_ids=list(runtime.evidence_ids),
        )


def install(app) -> AssistantFeature:
    feature = AssistantFeature()
    app.state.assistant_feature = feature
    return feature
