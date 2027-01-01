"""Issue #475 runtime, registry, Host and legacy boundary regressions."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from ai_actuarial.agent_runtime import Registry, RunContext, RunResult, Tool, ToolResult, run
from ai_actuarial.api import deps
from ai_actuarial.api.deps import AuthContext
from ai_actuarial.api.routers.assistant_runtime import router as feature_router
from ai_actuarial.assistant.query import FeatureResponse, QueryResponse
from ai_actuarial.assistant.router import router as legacy_router
from ai_actuarial.features.assistant import AssistantFeature
from ai_actuarial.features.assistant import feature as host
from ai_actuarial.skills.test_lookup import executors
from ai_actuarial.skills.test_lookup.manifest import ARGUMENT_MODELS, MANIFEST
from tests.test_publication_dates import URL as PUBLICATION_URL
from tests.test_publication_dates import V1_SEEN, V2_SEEN, _write_original
from tests.test_publication_dates import site_with_dates as site_with_dates


def action(**values):
    return json.dumps(values)


def scripted(*outputs):
    remaining = list(outputs)
    calls = []

    def model(prompt, timeout):
        calls.append((json.loads(prompt), timeout))
        return remaining.pop(0)

    return model, calls


def block_assistant_feature_import(monkeypatch, missing_name):
    import builtins

    original_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "ai_actuarial.features.assistant":
            raise ModuleNotFoundError(f"No module named '{missing_name}'", name=missing_name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)


def registry(enabled=True):
    return Registry(
        (replace(MANIFEST, enabled=enabled),),
        frozenset({"test_lookup.search", "test_lookup.detail"}),
    )


def execute(tool, args, _context, _remaining):
    return {"test_lookup.search": executors.search, "test_lookup.detail": executors.detail}[
        tool.executor
    ](args)


def test_core_import_does_not_load_host_framework_or_storage():
    code = (
        "import sys, ai_actuarial.agent_runtime; "
        "assert not any(name.startswith(('fastapi', 'ai_actuarial.storage', "
        "'ai_actuarial.assistant.knowledge', 'ai_actuarial.features')) "
        "for name in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_independent_skill_and_registry_extension_leave_loop_unchanged():
    loop_file = Path(run.__code__.co_filename)
    before = hashlib.sha256(loop_file.read_bytes()).hexdigest()
    model, calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.search",
            args={"term": "sam"},
        ),
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        ),
        action(action="finish", answer="Sample found", evidence_ids=["test_lookup:sample"]),
    )
    result = run(
        message="Find the sample",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset({"chat.query"})),
        model=model,
        execute=execute,
    )
    assert result.availability == "available" and result.answer == "Sample found"
    assert (result.model_attempts, result.tool_attempts, result.embedding_attempts) == (3, 2, 0)
    assert [(item.tool_id, item.status) for item in result.trace] == [
        ("test_lookup.search", "ok"),
        ("test_lookup.detail", "ok"),
    ]
    assert calls[1][0]["observations"][0]["data"] == {"item_ids": ["sample"]}
    assert calls[2][0]["observations"][1]["evidence_ids"] == ["test_lookup:sample"]

    class MoreArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        value: str

    extra = Tool("test_lookup.more", "Another same-class lookup.", "test_lookup.more", MoreArgs)
    expanded = Registry(
        (replace(MANIFEST, tools=MANIFEST.tools + (extra,)),),
        frozenset({"test_lookup.search", "test_lookup.detail", "test_lookup.more"}),
    )
    assert expanded.tool("test_lookup", "test_lookup.more") == extra
    assert hashlib.sha256(loop_file.read_bytes()).hexdigest() == before
    assert not registry(False).descriptions()
    assert not calls[0][0]["observations"]


def test_packaged_skill_discovery_disable_and_call_without_loop_edit():
    assert Path("ai_actuarial/skills/test_lookup/SKILL.md").is_file()
    assert Path("ai_actuarial/skills/test_lookup/skill.json").is_file()
    loaded = Registry.load_skill("ai_actuarial.skills.test_lookup", ARGUMENT_MODELS)
    assert loaded == MANIFEST and "fixture data" in loaded.description
    catalog = Registry((loaded,), frozenset({"test_lookup.search", "test_lookup.detail"}))
    assert [entry["skill_id"] for entry in catalog.descriptions()] == ["test_lookup"]
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        ),
        action(action="finish", answer="sample", evidence_ids=["test_lookup:sample"]),
    )
    result = run(
        message="sample",
        locale="en",
        registry=catalog,
        context=RunContext(principal="admin", scopes=frozenset({"chat.query"})),
        model=model,
        execute=execute,
    )
    assert result.kind == "finish" and result.evidence_ids == ("test_lookup:sample",)
    disabled = Registry(
        (replace(loaded, enabled=False),), frozenset({"test_lookup.search", "test_lookup.detail"})
    )
    assert not disabled.descriptions()
    with pytest.raises(ValueError, match="disabled"):
        disabled.tool("test_lookup", "test_lookup.detail")


@pytest.mark.parametrize(
    "skills,executors,match",
    [
        ((MANIFEST, MANIFEST), {"test_lookup.search", "test_lookup.detail"}, "Duplicate skill ID"),
        (
            (replace(MANIFEST, version="2.0"),),
            {"test_lookup.search", "test_lookup.detail"},
            "Incompatible skill version",
        ),
        ((MANIFEST,), {"test_lookup.search"}, "Unknown executor"),
    ],
)
def test_registry_fails_closed(skills, executors, match):
    with pytest.raises(ValueError, match=match):
        Registry(skills, frozenset(executors))


@pytest.mark.parametrize(
    "output,code",
    [
        (action(action="clarify", question="Which item?", extra=1), "INVALID_MODEL_RESPONSE"),
        (
            action(
                action="call", skill_id="unknown", tool_id="test_lookup.search", args={"term": "a"}
            ),
            "INVALID_MODEL_RESPONSE",
        ),
        (
            action(
                action="call",
                skill_id="test_lookup",
                tool_id="test_lookup.detail",
                args={"item_id": "sample", "kb_id": "staff"},
            ),
            "INVALID_MODEL_RESPONSE",
        ),
        (action(action="finish", answer="unsupported", evidence_ids=[]), "NO_EVIDENCE"),
        ("not json", "INVALID_MODEL_RESPONSE"),
    ],
)
def test_invalid_or_unsupported_action_never_executes_tool(output, code):
    model, _calls = scripted(output)
    invoked = []
    result = run(
        message="question",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset({"chat.query"})),
        model=model,
        execute=lambda *args: invoked.append(args),
    )
    assert result.error_code == code and not invoked


@pytest.mark.parametrize(
    "documents",
    [
        [],
        [
            {
                "target": {"kb_id": "public", "file_id": "https://example.org/report"},
                "source_url": "https://example.org/report",
            }
        ],
    ],
)
def test_catalog_discovery_contract_rejects_mismatched_target_evidence(documents):
    class FindArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        query: str

    tool = Tool(
        "third.locate",
        "Test-only finder",
        "third.locate",
        FindArgs,
        frozenset({"chat.query"}),
        "catalog_discovery",
    )
    test_skill = replace(MANIFEST, skill_id="third", tools=(tool,))
    catalog = Registry((test_skill,), frozenset({"third.locate"}))
    model, _calls = scripted(
        action(action="call", skill_id="third", tool_id="third.locate", args={"query": "x"})
    )
    result = run(
        message="x",
        locale="en",
        registry=catalog,
        context=RunContext(principal="test", scopes=frozenset({"chat.query"})),
        model=model,
        execute=lambda *_: ToolResult("ok", {"documents": documents}, ("catalog:orphan",)),
    )
    assert result.error_code == "TOOL_UNAVAILABLE"
    assert result.trace[0].status == "error" and not result.evidence_ids


def test_no_match_and_ambiguous_target_clarify_without_mode():
    for question in ("unrelated request", "which of two items?"):
        model, _calls = scripted(action(action="clarify", question="Which item do you mean?"))
        result = run(
            message=question,
            locale="en",
            registry=registry(),
            context=RunContext(principal="anon", scopes=frozenset({"chat.query"})),
            model=model,
            execute=execute,
        )
        assert result.answer == "Which item do you mean?" and result.tool_attempts == 0


def test_disabled_skill_and_no_evidence_fail_without_factual_answer():
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.search",
            args={"term": "sample"},
        )
    )
    result = run(
        message="sample",
        locale="en",
        registry=registry(False),
        context=RunContext(principal="anon", scopes=frozenset()),
        model=model,
        execute=lambda *args: pytest.fail("disabled tool executed"),
    )
    assert result.error_code == "INVALID_MODEL_RESPONSE" and result.tool_attempts == 0

    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.search",
            args={"term": "missing"},
        ),
        action(action="finish", answer="a factual claim", evidence_ids=["invented"]),
    )
    result = run(
        message="missing",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset()),
        model=model,
        execute=execute,
    )
    assert result.error_code == "NO_EVIDENCE" and not result.answer


@pytest.mark.parametrize("include_action", [False, True])
def test_prompt_requires_explicit_finish_action_even_with_evidence(include_action):
    finish = {"answer": "Sample found", "evidence_ids": ["test_lookup:sample"]}
    if include_action:
        finish["action"] = "finish"
    model, calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        ),
        action(**finish),
    )
    result = run(
        message="Find sample",
        locale="en",
        registry=registry(),
        context=RunContext(principal="admin", scopes=frozenset({"chat.query"})),
        model=model,
        execute=execute,
    )
    instruction = json.loads(calls[0][0]["prompt"])["instruction"]
    assert '"action":"finish"' in instruction
    assert "no extra or omitted fields" in instruction
    assert result.tool_attempts == 1 and result.model_attempts == 2
    if include_action:
        assert result.kind == "finish" and result.answer == "Sample found"
        assert result.evidence_ids == ("test_lookup:sample",)
    else:
        assert result.error_code == "INVALID_MODEL_RESPONSE"
        assert result.kind == "error" and not result.answer and not result.evidence_ids


def test_fixed_model_and_embedding_attempt_budgets():
    model, calls = scripted(
        *[
            action(
                action="call",
                skill_id="test_lookup",
                tool_id="test_lookup.search",
                args={"term": "sample"},
            )
            for _ in range(6)
        ]
    )
    context = RunContext(principal="anon", scopes=frozenset())
    result = run(
        message="sample",
        locale="en",
        registry=registry(),
        context=context,
        model=model,
        execute=execute,
    )
    assert result.error_code == "ASSISTANT_TIMEOUT"
    assert result.model_attempts == len(calls) == 6 and result.tool_attempts == 6
    assert result.tool_attempts <= 6
    assert context.take_embedding() > 0 and context.take_embedding() > 0
    with pytest.raises(TimeoutError, match="embedding budget"):
        context.take_embedding()


def test_agent_provider_ledger_counts_create_not_unissued_model_slot():
    context = RunContext(principal="anon", scopes=frozenset())
    assert 179 < context.deadline - time.monotonic() <= 180
    context.take_model()
    assert context.model_attempts == 1 and context.provider_requests == 0
    assert 0 < context.take_provider_request(prepaid=True) <= 60
    assert context.model_attempts == context.provider_requests == 1
    context.reserve_verifier = True
    for _ in range(4):
        assert 0 < context.take_provider_request() <= 60
    assert context.model_attempts == context.provider_requests == 5
    with pytest.raises(TimeoutError, match="model budget"):
        context.take_provider_request()
    assert context.provider_requests == 5
    context.reserve_verifier = False
    context.take_model()
    assert context.take_provider_request(prepaid=True) <= 60
    assert context.provider_requests == 6
    with pytest.raises(TimeoutError, match="model budget"):
        context.take_provider_request()


def test_agent_request_deadline_does_not_change_legacy_assistant_deadline():
    from ai_actuarial.agent_runtime.contracts import AgentBudget
    from ai_actuarial.assistant import query

    assert AgentBudget.from_config({}).total_seconds == 180
    assert query.REQUEST_SECONDS == 30


@pytest.mark.parametrize(
    "section",
    [
        {"model_requests": 0},
        {"total_seconds": -1},
        {"initial_tokens": 0},
        {"recovery_tokens": 2000},
        {"request_seconds": float("nan")},
        {"max_retries": 1.5},
    ],
)
def test_agent_budget_config_rejects_invalid_values(section):
    from ai_actuarial.agent_runtime.contracts import AgentBudget

    with pytest.raises(ValueError, match="assistant_agent"):
        AgentBudget.from_config(section)


def test_agent_budget_config_allows_an_explicit_upward_override():
    from ai_actuarial.agent_runtime.contracts import AgentBudget

    budget = AgentBudget.from_config(
        {
            "initial_tokens": 3500,
            "recovery_tokens": 4500,
            "max_retries": 4,
            "model_requests": 8,
            "total_seconds": 240,
            "request_seconds": 75,
        }
    )
    context = RunContext(principal="test", scopes=frozenset(), budget=budget)
    assert 239 < context.deadline - time.monotonic() <= 240
    assert context.take_model() <= 240
    assert context.take_provider_request(prepaid=True) <= 75
    assert (budget.initial_tokens, budget.recovery_tokens, budget.max_retries) == (
        3500,
        4500,
        4,
    )


def test_agent_provider_preflight_respects_cancel_and_deadline():
    cancelled = Event()
    context = RunContext(principal="anon", scopes=frozenset(), cancelled=cancelled)
    context.take_model()
    cancelled.set()
    with pytest.raises(TimeoutError, match="cancelled"):
        context.take_provider_request(prepaid=True)
    assert context.model_attempts == 1 and context.provider_requests == 0
    cancelled.clear()
    context.deadline = time.monotonic() + 0.1
    # The absolute deadline can round up by one representable float increment.
    assert 0 < context.take_provider_request(prepaid=True) <= 0.1 + math.ulp(context.deadline)
    context.deadline = time.monotonic() - 1
    with pytest.raises(TimeoutError, match="deadline"):
        context.take_provider_request()
    assert context.provider_requests == 1


def test_timeout_cancel_and_tool_failure_are_bounded():
    cancelled = Event()
    cancelled.set()
    model, calls = scripted(action(action="clarify", question="late"))
    result = run(
        message="x",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset(), cancelled=cancelled),
        model=model,
        execute=execute,
    )
    assert result.error_code == "ASSISTANT_TIMEOUT" and not calls

    cancelled.clear()
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        )
    )

    def late_model(prompt, timeout):
        value = model(prompt, timeout)
        cancelled.set()
        return value

    result = run(
        message="x",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset(), cancelled=cancelled),
        model=late_model,
        execute=lambda *args: pytest.fail("late tool executed"),
    )
    assert result.error_code == "ASSISTANT_TIMEOUT" and result.tool_attempts == 0

    cancelled.clear()
    model, calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        ),
        action(action="finish", answer="late", evidence_ids=["test_lookup:sample"]),
    )

    def late_tool(tool, args, context, remaining):
        observed = execute(tool, args, context, remaining)
        cancelled.set()
        return observed

    result = run(
        message="x",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset(), cancelled=cancelled),
        model=model,
        execute=late_tool,
    )
    assert result.error_code == "ASSISTANT_TIMEOUT"
    assert result.model_attempts == len(calls) == 1 and result.tool_attempts == 1
    assert not result.answer
    assert [(item.tool_id, item.status) for item in result.trace] == [
        ("test_lookup.detail", "timeout")
    ]

    cancelled.clear()
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        )
    )
    result = run(
        message="x",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset(), cancelled=cancelled),
        model=model,
        execute=lambda *args: (_ for _ in ()).throw(RuntimeError("tool")),
    )
    assert result.error_code == "TOOL_UNAVAILABLE" and result.tool_attempts == 1
    assert [(item.tool_id, item.status) for item in result.trace] == [
        ("test_lookup.detail", "error")
    ]

    model, calls = scripted(action(action="clarify", question="late"))
    result = run(
        message="x",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset(), deadline=time.monotonic() - 1),
        model=model,
        execute=execute,
    )
    assert result.error_code == "ASSISTANT_TIMEOUT" and not calls


def test_provider_adapter_timeout_is_assistant_timeout():
    from ai_actuarial.chatbot.exceptions import LLMTimeoutError

    def model(_prompt, _remaining):
        raise LLMTimeoutError()

    result = run(
        message="sample",
        locale="en",
        registry=registry(),
        context=RunContext(principal="anon", scopes=frozenset()),
        model=model,
        execute=lambda *args: pytest.fail("tool executed"),
    )
    assert result.error_code == "ASSISTANT_TIMEOUT"
    assert (result.model_attempts, result.tool_attempts) == (1, 0)


@pytest.fixture
def host_fixture(monkeypatch):
    quota = []
    executed = []

    class Storage:
        def __init__(self, database):
            assert database == "test-db"

        def check_and_increment_ai_chat_quota(self, day, limit, **identity):
            quota.append(identity)
            return True, len(quota)

        def get_source_options(self, **_kwargs):
            return [
                {
                    "source_key": key.lower(),
                    "source_name_en": name,
                    "source_name_zh": name,
                    "aliases": [key.lower(), name.lower()],
                }
                for key, name in (
                    ("SOA", "Society of Actuaries (SOA)"),
                    ("CAS", "Casualty Actuarial Society (CAS)"),
                )
            ]

        def close(self):
            pass

    monkeypatch.setattr(host.chat, "Storage", Storage)
    monkeypatch.setattr(host.chat, "_resolve_chat_user", lambda request, auth: ("test", None))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                db_path="test-db", assistant_public_kb_ids=[], assistant_staff_kb_ids=[]
            )
        ),
        state=SimpleNamespace(),
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    feature = AssistantFeature()
    original = feature.executors["test_lookup.detail"]

    def detail(args):
        executed.append(args)
        return original(args)

    feature.executors["test_lookup.detail"] = detail
    return SimpleNamespace(
        feature=feature, request=request, quota=quota, executed=executed, monkeypatch=monkeypatch
    )


@pytest.mark.parametrize(
    "mode", ["agentic", "standard", "revoked", "no_results", "not_permitted", "target_removed"]
)
def test_professional_question_uses_shared_chat_with_one_quota(host_fixture, mode):
    from ai_actuarial.api.services import agentic_rag
    from ai_actuarial.chatbot import exceptions

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader", "group_name": "registered", "_email_user": {"id": 7}},
        frozenset({"chat.query", "files.read", "ai.explain"}),
    )
    current_auth = auth
    state.request.app.state.assistant_public_kb_ids = (
        [] if mode == "not_permitted" else ["ai", "public", "incompatible"]
    )
    state.request.app.state.assistant_staff_kb_ids = ["staff"]
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: current_auth)

    def list_kbs(*, db_path, auth=None):
        assert db_path == "test-db" and mode != "not_permitted"
        if auth is None:
            assert mode == "standard"
            rows = [
                {"kb_id": "public", "usable": True},
                {"kb_id": "incompatible", "usable": False},
                {"kb_id": "staff", "usable": True},
            ]
        else:
            rows = [
                {"kb_id": "ai", "usable": mode != "standard"},
                {"kb_id": "public"},
                {"kb_id": "incompatible"},
                {"kb_id": "staff"},
            ]
        return {"data": {"knowledge_bases": rows}}

    state.monkeypatch.setattr(host.chat, "list_knowledge_bases", list_kbs)
    question = "有什么关于精算的github么"
    link = "https://example.test/actuarial-repositories"
    expected_kb = "public" if mode == "standard" else "ai"
    ref = {"kb_id": expected_kb, "file_url": link, "title": "Actuarial projects"}
    target = host.SelectedTarget(kb_id="public", file_id="https://example.test/report.pdf")
    target_exists = True

    class ChatStorage(host.chat.Storage):
        class _conn:
            @staticmethod
            def execute(sql, params):
                if "FROM files f LEFT JOIN catalog_items" in sql:
                    return SimpleNamespace(
                        fetchall=lambda: [
                            {
                                "url": link,
                                "title": "Actuarial projects",
                                "original_filename": "a.pdf",
                                "local_path": "a.pdf",
                                "sha256": "abc",
                                "kbs": [expected_kb],
                                "catalog_sha": "abc",
                                "enrichment": None,
                                "deleted_at": None,
                            }
                        ]
                    )
                if "FROM rag_kb_files" in sql:
                    assert params == (target.kb_id, target.file_id)
                    row = (target.file_id, "Selected report", None, None) if target_exists else None
                    return SimpleNamespace(fetchone=lambda: row)
                assert "FROM rag_knowledge_bases" in sql
                return SimpleNamespace(fetchone=lambda: ("AI",))

    class Retriever:
        def __init__(self, *_):
            pass

        def retrieve(self, query, kb_ids):
            assert query == question and kb_ids == [expected_kb]
            return [{"metadata": ref, "content": "Repository list."}]

    class Model:
        def __init__(self, *_, **__):
            pass

        def generate_response(self, query, chunks, mode, conversation_history):
            nonlocal current_auth, target_exists
            assert query == question and mode == "expert" and not conversation_history
            assert chunks[0]["content"] == "Repository list."
            if revoke_after_chat:
                current_auth = replace(auth, permissions=frozenset({"chat.query"}))
            target_exists = preserve_target
            return "可以参考这份精算项目清单。"

    revoke_after_chat = mode == "revoked"
    preserve_target = mode != "target_removed"
    state.monkeypatch.setattr(host.chat, "Storage", ChatStorage)
    state.monkeypatch.setattr(
        host.chat,
        "_full_chat_modules",
        lambda: {
            "config": SimpleNamespace(
                ChatbotConfig=SimpleNamespace(from_config=lambda **_: SimpleNamespace(model="fake"))
            ),
            "conversation": SimpleNamespace(
                ConversationManager=lambda *_: pytest.fail("Chat history must stay untouched")
            ),
            "exceptions": exceptions,
            "retrieval": SimpleNamespace(RAGRetriever=Retriever),
            "llm": SimpleNamespace(LLMClient=Model),
        },
    )
    state.monkeypatch.setattr(host.chat, "_agentic_source_fallback_reason", lambda *_, **__: None)

    def lookup(*, db_path, payload):
        assert db_path == "test-db"
        assert payload == {"query": question, "kb_id": "ai", "limit": 10}
        return {"evidence": [] if mode == "no_results" else [{**ref, "text": "Repository list."}]}

    state.monkeypatch.setattr(agentic_rag, "chat_agentic_rag", lookup)
    model, calls = scripted(action(action="chat"))
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        locale="zh",
        message=question,
        model=model,
        selected_target=target if mode != "not_permitted" else None,
    )
    assert len(calls) == 1 and state.quota == [{"user_id": 7}]
    assert '{"action":"chat"}' in json.loads(calls[0][0]["prompt"])["instruction"]
    expect_target = mode not in {"not_permitted", "revoked", "target_removed"}
    assert outcome.response.selected_target == (target.model_dump() if expect_target else None)
    if mode == "not_permitted":
        assert outcome.response.error_code == "CHAT_KB_UNAVAILABLE"
        assert not outcome.response.citations
    elif revoke_after_chat:
        assert outcome.response.error_code == "SCOPE_REVOKED"
        assert not outcome.response.citations
        assert "项目清单" not in outcome.response.answer
    elif mode == "no_results":
        assert outcome.response.intent == "answer"
        assert "没有在选定的知识库中找到" in outcome.response.answer
        assert not outcome.response.citations
    else:
        assert outcome.response.intent == "answer"
        assert outcome.response.answer == "可以参考这份精算项目清单。"
        assert len(outcome.response.citations) == 1
        citation = outcome.response.citations[0]
        assert citation.kb_id == expected_kb and citation.file_id == link
        assert citation.title == "Actuarial projects"
        assert citation.link.startswith("/file-detail?url=")


def test_opened_catalog_file_requires_current_body_permission_and_membership(host_fixture):
    state = host_fixture
    url = "https://example.test/report.pdf"
    file_state = {"exists": True, "members": {"public"}}
    permissions = {"chat.query", "catalog.read", "files.read"}

    class Connection:
        def execute(self, sql, params):
            if sql.startswith("SELECT url FROM files"):
                row = (url,) if file_state["exists"] and params == (url,) else None
            elif "FROM rag_kb_files" in sql:
                row = (
                    (url, "Current report", None, None)
                    if params[0] in file_state["members"] and params[1] == url
                    else None
                )
            else:
                raise AssertionError(sql)
            return SimpleNamespace(fetchone=lambda: row)

    class StorageWithFile(host.chat.Storage):
        def __init__(self, database):
            super().__init__(database)
            self._conn = Connection()

    state.monkeypatch.setattr(host.chat, "Storage", StorageWithFile)
    state.request.app.state.assistant_public_kb_ids = ["public"]

    def auth():
        return AuthContext({"subject": "reader"}, frozenset(permissions))

    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth())

    body_call = action(
        action="call",
        skill_id="document_research",
        tool_id="document_research.read_document_sections",
        args={"kb_id": "public", "file_id": url, "query": "report"},
    )
    denied_model, _ = scripted(body_call)
    denied = state.feature.query(
        request=state.request,
        auth=auth(),
        message="What does this report say?",
        opened_file_url=url,
        model=denied_model,
    )
    assert denied.response.availability == "unavailable"
    assert denied.response.selected_target is None and not denied.response.citations
    assert "42 observations" not in denied.response.answer
    assert "/file-detail?url=https%3A%2F%2Fexample.test%2Freport.pdf" in denied.response.answer

    permissions.add("ai.explain")
    quote = "The report records 42 observations."
    reads = []

    def read(_facade, args):
        reads.append(args)
        return ToolResult(
            "ok",
            {
                "sections": [
                    {
                        "target": {"kb_id": "public", "file_id": url},
                        "section_id": "findings",
                        "excerpt": quote,
                        "source_url": url,
                        "serving_stale": False,
                        "index_stale": False,
                    }
                ]
            },
            ("body:current",),
        )

    state.feature.executors["document_research.read_document_sections"] = read
    model, prompts = scripted(
        body_call,
        action(
            action="finish",
            answer="Current finding",
            evidence_ids=["body:current"],
            findings=[{"evidence_id": "body:current", "quote": quote, "summary": quote}],
        ),
        action(supported=[True]),
    )
    allowed = state.feature.query(
        request=state.request,
        auth=auth(),
        message="What does this report say?",
        opened_file_url=url,
        model=model,
    )
    assert json.loads(prompts[0][0]["prompt"])["selected_target"] == {
        "kb_id": "public",
        "file_id": url,
    }
    assert "skip the finder" in json.loads(prompts[0][0]["prompt"])["opened_report_instruction"]
    scoped_tools = {
        tool["tool_id"]
        for skill in json.loads(prompts[0][0]["prompt"])["skills"]
        for tool in skill["tools"]
    }
    assert "document_research.read_document_sections" in scoped_tools
    assert reads and allowed.response.availability == "available"
    assert quote in allowed.response.answer
    assert allowed.response.selected_target == {"kb_id": "public", "file_id": url}

    file_state["members"].clear()
    revoked_model, _ = scripted(body_call)
    revoked = state.feature.query(
        request=state.request,
        auth=auth(),
        message="What does this report say now?",
        opened_file_url=url,
        model=revoked_model,
    )
    assert (
        revoked.response.availability == "unavailable" and revoked.response.selected_target is None
    )
    assert quote not in revoked.response.answer and len(reads) == 1

    from ai_actuarial.skills.usage_navigation.executors import guide

    weekly = guide({"query": "weekly", "language": "en"})
    help_model, help_prompts = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "weekly", "language": "en"},
        ),
        action(action="finish", answer="Open Weekly", evidence_ids=[weekly.evidence_ids[0]]),
    )
    unrelated = state.feature.query(
        request=state.request,
        auth=auth(),
        message="How do I use Weekly?",
        opened_file_url=url,
        model=help_model,
    )
    assert len(help_prompts) == 2
    assert unrelated.response.availability == "available"
    assert "Weekly" in unrelated.response.answer

    file_state["members"].update({"public", "other"})
    state.request.app.state.assistant_public_kb_ids = ["public", "other"]
    ambiguous_model, ambiguous_prompts = scripted(body_call)
    ambiguous = state.feature.query(
        request=state.request,
        auth=auth(),
        message="What does this report say?",
        opened_file_url=url,
        model=ambiguous_model,
    )
    assert "selected_target" not in json.loads(ambiguous_prompts[0][0]["prompt"])
    assert ambiguous.response.availability == "unavailable" and len(reads) == 1

    file_state["exists"] = False
    deleted_model, _ = scripted(body_call)
    deleted = state.feature.query(
        request=state.request,
        auth=auth(),
        message="What does this report say?",
        opened_file_url=url,
        model=deleted_model,
    )
    assert deleted.response.availability == "unavailable" and len(reads) == 1
    assert "/file-detail?url=" not in deleted.response.answer


def test_host_quota_once_for_anonymous_and_registered_chains(host_fixture):
    state = host_fixture
    for auth in (
        AuthContext(None, frozenset()),
        AuthContext(
            {"subject": "registered", "_email_user": {"id": 7}, "group_name": "registered"},
            frozenset({"chat.query"}),
        ),
    ):
        state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
        model, _calls = scripted(
            action(
                action="call",
                skill_id="test_lookup",
                tool_id="test_lookup.search",
                args={"term": "sample"},
            ),
            action(
                action="call",
                skill_id="test_lookup",
                tool_id="test_lookup.detail",
                args={"item_id": "sample"},
            ),
            action(action="finish", answer="sample", evidence_ids=["test_lookup:sample"]),
        )
        outcome = state.feature.query(
            request=state.request, auth=auth, message="find sample", model=model
        )
        assert outcome.response.answer == "sample" and outcome.runtime.tool_attempts == 2
    assert len(state.quota) == 2 and len(state.executed) == 2
    assert "ip_address" in state.quota[0] and state.quota[1] == {"user_id": 7}

    admin = AuthContext({"subject": "admin", "group_name": "admin"}, frozenset({"chat.query"}))
    model, _calls = scripted(action(action="clarify", question="Which sample?"))
    outcome = state.feature.query(request=state.request, auth=admin, message="sample", model=model)
    assert outcome.runtime.model_attempts == 1 and len(state.quota) == 2


@pytest.mark.parametrize("can_find", [False, True])
def test_host_prompt_only_describes_scoped_tools_and_still_rejects_direct_calls(
    host_fixture, can_find
):
    state = host_fixture
    scopes = {"chat.query"}
    if can_find:
        scopes.update({"catalog.read", "files.read"})
    auth = AuthContext({"subject": "reader"}, frozenset(scopes))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)

    def forbidden(*_args):
        pytest.fail("unauthorized body executor ran")

    state.feature.executors["document_research.read_document_sections"] = forbidden
    model, calls = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={"kb_id": "public", "file_id": "report", "query": "findings"},
        )
    )
    outcome = state.feature.query(request=state.request, auth=auth, message="report", model=model)

    assert outcome.runtime.error_code == "SCOPE_REVOKED"
    raw_prompt = calls[0][0]["prompt"]
    skills = {skill["skill_id"]: skill for skill in json.loads(raw_prompt)["skills"]}
    assert "usage_navigation" in skills
    assert "read_document_sections" not in raw_prompt
    assert ("resources_updates.recent" in raw_prompt) is can_find
    if can_find:
        assert [tool["tool_id"] for tool in skills["document_research"]["tools"]] == [
            "document_research.find_documents"
        ]
    else:
        assert "document_research" not in skills


@pytest.mark.parametrize("can_read_body", [False, True])
def test_resources_prompt_omits_cross_skill_body_guidance_without_permission(
    host_fixture, can_read_body
):
    state = host_fixture
    scopes = {"chat.query", "catalog.read", "files.read"}
    if can_read_body:
        scopes.add("ai.explain")
    auth = AuthContext({"subject": "reader"}, frozenset(scopes))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    executed = []

    def find(_facade, args):
        executed.append(args)
        return ToolResult("not_found")

    state.feature.executors["resources_updates.find_documents"] = find
    model, calls = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.find_documents",
            args={"query": "sample"},
        ),
        action(action="clarify", question="Which report?"),
    )
    outcome = state.feature.query(request=state.request, auth=auth, message="sample", model=model)

    assert executed == [{"query": "sample", "kb_id": None}]
    assert outcome.runtime.kind == "clarify"
    prompt = json.loads(calls[0][0]["prompt"])
    skills = {skill["skill_id"]: skill for skill in prompt["skills"]}
    resources = skills["resources_updates"]
    assert any(tool["tool_id"] == "resources_updates.find_documents" for tool in resources["tools"])
    resource_find = next(
        tool for tool in resources["tools"] if tool["tool_id"] == "resources_updates.find_documents"
    )
    assert ("document_research body read" in resources["description"]) is can_read_body
    assert ("document_research body read" in resource_find["description"]) is can_read_body
    if can_read_body:
        assert "read_document_sections" in skills["document_research"]["description"]
        assert "For document_research body findings" in prompt["instruction"]
    else:
        assert "read_document_sections" not in calls[0][0]["prompt"]
        assert "For document_research body findings" not in prompt["instruction"]


def test_topic_facts_recover_with_valid_targets_and_inventory_stops_at_match():
    from ai_actuarial.skills.resources_updates import executors as resource_executors

    feature = AssistantFeature()
    scopes = frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"})
    target = {"kb_id": "public", "file_id": "https://example.test/ai-governance.pdf"}
    document = {
        "target": target,
        "title": "Artificial Intelligence Oversight for Insurers",
        "source_url": target["file_id"],
    }
    quote = "Insurers should document governance for artificial intelligence models."
    section = {
        "target": target,
        "section_id": "governance",
        "excerpt": quote,
        "source_url": target["file_id"],
    }
    calls_seen, finder_queries, body_args = [], [], []
    inventory = {
        "climate risk": [
            {
                "title": "Climate Risk Practice Note",
                "url": "https://example.test/climate-risk.pdf",
                "summary": "A catalog record about climate risk.",
            }
        ]
    }

    class CatalogStorage:
        def query_files_with_catalog(self, *, query, **_kwargs):
            calls_seen.append(query)
            rows = inventory.get(query, [])
            return rows, len(rows)

    catalog_facade = SimpleNamespace(storage=CatalogStorage())

    def execute(tool, args, _context, _remaining):
        if tool.executor == "document_research.find_documents":
            finder_queries.append(args["query"])
            if len(finder_queries) == 1:
                return ToolResult("not_found")
            return ToolResult("ok", {"documents": [document]}, ("catalog:ai",))
        if tool.executor == "document_research.read_document_sections":
            body_args.append(args)
            return ToolResult("ok", {"status": "available", "sections": [section]}, ("body:ai",))
        if tool.executor == "resources_updates.catalog_search":
            return resource_executors.catalog_search(catalog_facade, args)
        raise AssertionError(f"Unexpected tool: {tool.tool_id}")

    factual_model, factual_calls = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "人工智能法规"},
        ),
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "AI regulation"},
        ),
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={"kb_id": "public", "file_id": target["file_id"], "query": "governance"},
        ),
        action(
            action="finish",
            answer="保险机构应记录人工智能模型的治理流程。",
            evidence_ids=["body:ai"],
            findings=[
                {
                    "evidence_id": "body:ai",
                    "quote": quote,
                    "summary": "保险机构应记录人工智能模型的治理流程。",
                }
            ],
        ),
        action(supported=[True]),
    )
    factual = run(
        message="关于AI的法规有什么？",
        locale="zh",
        registry=feature.registry,
        context=RunContext(principal="reader", scopes=scopes),
        model=factual_model,
        execute=execute,
    )
    assert factual.kind == "finish" and factual.error_code is None
    assert [item.status for item in factual.trace] == ["not_found", "ok", "ok"]
    assert [item.tool_id for item in factual.trace] == [
        "document_research.find_documents",
        "document_research.find_documents",
        "document_research.read_document_sections",
    ]
    assert finder_queries == ["人工智能法规", "AI regulation"]
    assert body_args == [
        {
            "kb_id": target["kb_id"],
            "file_id": target["file_id"],
            "query": "governance",
            "section": None,
        }
    ]
    assert factual_calls[1][0]["observations"][0]["status"] == "not_found"
    prompt = json.loads(factual_calls[0][0]["prompt"])
    resources = next(item for item in prompt["skills"] if item["skill_id"] == "resources_updates")
    assert "validated selected/opened target" in prompt["instruction"]
    assert "at most one materially different synonym" in resources["description"]

    catalog_result = resource_executors.catalog_search(catalog_facade, {"query": "climate risk"})
    calls_seen.clear()
    inventory_model, _ = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.catalog_search",
            args={"query": "climate risk"},
        ),
        action(
            action="finish",
            answer="The catalog lists a climate risk practice note.",
            evidence_ids=list(catalog_result.evidence_ids),
        ),
    )
    discovery = run(
        message="What materials are available about climate risk?",
        locale="en",
        registry=feature.registry,
        context=RunContext(principal="reader", scopes=scopes),
        model=inventory_model,
        execute=execute,
    )
    assert discovery.kind == "finish" and discovery.evidence_ids == catalog_result.evidence_ids
    assert [item.tool_id for item in discovery.trace] == ["resources_updates.catalog_search"]
    assert calls_seen == ["climate risk"]

    ambiguous_model, ambiguous_calls = scripted(
        action(
            action="clarify",
            question="Which report should I use?",
            blocking_input="The user must select one of the two reports.",
            blocking_reason="The question asks for a choice between named alternatives.",
        )
    )
    ambiguous = run(
        message="Which report should I use, the mortality report or the pension report?",
        locale="en",
        registry=feature.registry,
        context=RunContext(principal="reader", scopes=scopes),
        model=ambiguous_model,
        execute=execute,
    )
    assert ambiguous.kind == "clarify" and ambiguous.tool_attempts == 0
    assert ambiguous.model_attempts == 1 and len(ambiguous_calls) == 1
    assert calls_seen == ["climate risk"]


@pytest.mark.parametrize(
    "scenario",
    [
        "direct",
        "refine",
        "repair",
        "verifier_search",
        "verifier_fallback",
        "repair_timeout",
        "repair_cancelled",
        "no_current",
        "repeat",
        "historical",
    ],
)
def test_document_evidence_supports_the_question_time_scope(scenario):
    current = {
        "target": {"kb_id": "public", "file_id": "https://example.test/final"},
        "title": "Published governance requirements",
        "publication_date": "2025-09-01",
        "excerpt": "The final standard requires annual review of automated decisions.",
    }
    historical = {
        "target": {"kb_id": "public", "file_id": "https://example.test/consultation"},
        "title": "Consultation on governance",
        "publication_date": "2023-02-01",
        "excerpt": "The committee is considering annual review of automated decisions.",
    }
    question = (
        "What did this consultation propose?"
        if scenario == "historical"
        else "What governance requirements apply to automated decisions?"
    )

    def read(doc):
        return action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**doc["target"], "query": "annual review"},
        )

    def finish(doc):
        eid = doc["target"]["file_id"]
        return action(
            action="finish",
            answer="A body finding",
            evidence_ids=[eid],
            findings=[{"evidence_id": eid, "quote": doc["excerpt"], "summary": doc["excerpt"]}],
        )

    first = current if scenario == "direct" else historical
    steps = [read(first)]
    verifier_lookup = scenario in (
        "verifier_search",
        "verifier_fallback",
        "repair_timeout",
        "repair_cancelled",
    )
    interrupted = scenario in ("repair_timeout", "repair_cancelled")
    if verifier_lookup:
        steps.insert(
            0,
            action(
                action="call",
                skill_id="document_research",
                tool_id="document_research.find_documents",
                args={"query": "automated decisions"},
            ),
        )
    if scenario == "refine":
        steps.append(read(current))
    steps.append(finish(current if scenario == "refine" else first))
    steps.append(
        action(supported=[True], gap="source")
        if interrupted
        else (
            action(supported=[False], gap="time", search_query="Published governance requirements")
            if scenario == "verifier_search"
            else (
                action(supported=[False], gap="time")
                if scenario in ("no_current", "repeat", "repair", "verifier_fallback")
                else action(supported=[True], gap=None)
            )
        )
    )
    if scenario == "repeat":
        steps.append(read(first))
    if scenario == "repair":
        steps.extend([read(current), finish(current), action(supported=[True], gap=None)])
    if verifier_lookup and not interrupted:
        steps.extend([finish(current), action(supported=[True], gap=None)])
    model, prompts = scripted(*steps)

    def execute(tool, args, _context, _remaining):
        if tool.tool_id == "document_research.find_documents":
            return ToolResult(
                "ok",
                {"documents": [{**historical, "source_url": historical["target"]["file_id"]}]},
                ("finder:consultation",),
            )
        if tool.tool_id == "document_research.search_topic":
            assert verifier_lookup
            assert args["query"] == (
                current["title"] if scenario == "verifier_search" else "annual review"
            )
            assert args["exclude_file_url"] == historical["target"]["file_id"]
            assert args["kb_id"] == historical["target"]["kb_id"]
            if interrupted:
                if scenario == "repair_cancelled":
                    _context.cancelled.set()
                raise TimeoutError("lookup timed out")
            doc = current
        else:
            assert tool.tool_id == "document_research.read_document_sections"
            doc = next(
                doc for doc in (historical, current) if doc["target"]["file_id"] == args["file_id"]
            )
        url = doc["target"]["file_id"]
        section = {**doc, "section_id": "policy", "source_url": url}
        return ToolResult("ok", {"sections": [section]}, (url,))

    from ai_actuarial.agent_runtime.contracts import AgentBudget

    result = run(
        message=question,
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader",
            scopes=frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
            budget=AgentBudget(model_requests=3 if scenario == "no_current" else 6),
        ),
        model=model,
        execute=execute,
        selected_target=historical["target"] if scenario == "historical" else None,
        site_context="current site",
    )
    verification = next(p for p, _ in prompts if "items" in p)
    assert verification["question"] == question
    expected = current if scenario in ("direct", "refine") else historical
    assert verification["items"][0]["source"]["publication_date"] == expected["publication_date"]
    assert "check_evidence_before_finishing" in prompts[2 if verifier_lookup else 1][0]
    if interrupted:
        assert result.model_attempts == 4 and result.tool_attempts == 3
        if scenario == "repair_cancelled":
            assert result.error_code == "ASSISTANT_TIMEOUT" and not result.evidence_ids
        else:
            assert result.kind == "finish" and result.error_code is None
            assert result.evidence_ids == (historical["target"]["file_id"],)
            assert historical["excerpt"] in result.answer
        return
    assert result.kind == "finish"
    assert result.tool_attempts == (
        3 if verifier_lookup else 2 if scenario in ("refine", "repair") else 1
    )
    assert result.model_attempts == (
        6
        if scenario == "repair" or verifier_lookup
        else 4
        if scenario in ("refine", "repeat")
        else 3
    )
    if scenario in ("no_current", "repeat"):
        assert result.error_code == "SUMMARY_UNVERIFIED" and not result.evidence_ids
        assert "requested time" in result.answer and first["excerpt"] not in result.answer
    else:
        final_doc = current if scenario == "repair" or verifier_lookup else expected
        assert result.error_code is None and final_doc["excerpt"] in result.answer


@pytest.mark.parametrize(
    "question",
    [
        "What does Consultation on Governance require for annual reviews?",
        "What governance rules applied in 2023?",
        "What governance requirements does the Public Standards Board identify?",
    ],
)
def test_topic_repair_preserves_named_source_and_period(question):
    document = {
        "target": {"kb_id": "public", "file_id": "https://example.test/consultation"},
        "title": "Consultation on Governance",
        "source_url": "https://example.test/consultation",
    }
    excerpt = "The committee considered requiring annual reviews."
    model, prompts = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": document["title"]},
        ),
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**document["target"], "query": "annual reviews"},
        ),
        action(
            action="finish",
            answer="Annual reviews",
            evidence_ids=["body:consultation"],
            findings=[{"evidence_id": "body:consultation", "quote": excerpt, "summary": excerpt}],
        ),
        action(supported=[False], gap="source", search_query="Different report"),
    )

    def execute(tool, _args, _context, _remaining):
        if tool.tool_id == "document_research.find_documents":
            return ToolResult("ok", {"documents": [document]}, ("finder:consultation",))
        assert tool.tool_id == "document_research.read_document_sections"
        section = {**document, "section_id": "policy", "excerpt": excerpt}
        return ToolResult("ok", {"sections": [section]}, ("body:consultation",))

    result = run(
        message=question,
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader",
            scopes=frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
        ),
        model=model,
        execute=execute,
        site_context="current site",
        source_options=lambda: [{"source_key": "board", "aliases": ["Public Standards Board"]}],
    )
    assert "document_research.search_topic" not in prompts[2][0]["prompt"]
    assert '"search_query"' not in prompts[3][0]["instruction"]
    assert result.kind == "finish" and result.error_code == "SUMMARY_UNVERIFIED"
    assert result.model_attempts == 4 and result.tool_attempts == 2


def test_finish_keeps_valid_findings_within_verifier_limit():
    from ai_actuarial.agent_runtime.loop import _body_findings

    sections = {"source": {"excerpt": "Annual review is required."}}
    valid = {"evidence_id": "source", "quote": sections["source"]["excerpt"], "summary": "Review."}
    findings = _body_findings([{"evidence_id": "wrong"}, *([valid] * 6)], ["source"], sections)
    assert findings == [valid] * 5


def test_formal_reference_can_use_same_passage_without_relaxing_quantities():
    from ai_actuarial.agent_runtime.loop import _summary_numbers_supported

    quote = "Annual review covered 60% of decisions."
    passage = "The review under Standard 2025/1234. " + quote
    assert _summary_numbers_supported("Standard 2025/1234: 60%.", quote, passage)
    assert not _summary_numbers_supported("Standard 2025/1235: 60%.", quote, passage)
    assert not _summary_numbers_supported("Standard 2025/1234: 62%.", quote, passage)


def test_report_title_year_only_supports_the_attribution():
    from ai_actuarial.agent_runtime.loop import _summary_numbers_supported

    quote = "Approximately 60% of respondents use enterprise AI."
    title = "SOA Member AI Survey: Spring 2026"
    assert _summary_numbers_supported(
        "SOA 2026 春季调查称约 60% 使用企业 AI。", quote, quote, title
    )
    assert not _summary_numbers_supported(
        "SOA 2025 春季调查称约 60% 使用企业 AI。", quote, quote, title
    )
    assert not _summary_numbers_supported(
        "SOA 2026 春季调查称有 2026 人使用企业 AI。", quote, quote, title
    )
    assert not _summary_numbers_supported(
        "SOA 2026 春季调查，样本共 2026 人，报告称约 60% 使用企业 AI。",
        quote,
        quote,
        title,
    )
    assert not _summary_numbers_supported(
        "这份有 2026 人参与的调查称约 60% 使用企业 AI。", quote, quote, title
    )


def test_inferred_coverage_does_not_retry_a_verified_mixed_result():
    quote = "About 60% used the service."
    target = {"kb_id": "public", "file_id": "https://example.test/report"}
    section = {**target, "source_url": target["file_id"], "target": target, "excerpt": quote}
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target, "query": "survey participation"},
        ),
        action(
            action="finish",
            answer="unused",
            evidence_ids=["body:survey", "guide:quota"],
            findings=[
                {
                    "evidence_id": "body:survey",
                    "quote": quote,
                    "summary": f"{quote}; this excerpt does not give the headcount.",
                },
            ],
        ),
        action(supported=[True]),
    )
    result = run(
        message="How many respondents used the service, and how do I check my quota?",
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader",
            scopes=frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
        ),
        model=model,
        execute=lambda *_: ToolResult(
            "ok", {"sections": [section]}, ("body:survey", "guide:quota")
        ),
        can_render_evidence=lambda eid: eid == "guide:quota",
        site_context="current site",
    )
    assert result.model_attempts == 3 and result.tool_attempts == 1
    assert quote in result.answer and "did not verify the complete answer" in result.answer
    assert result.evidence_ids == ("body:survey", "guide:quota")


@pytest.mark.parametrize("finish_fields", [{}, {"action": "finish"}, {"answer": "Unused draft"}])
def test_verified_finding_retains_the_reference_in_its_paragraph(finish_fields):
    from ai_actuarial.agent_runtime.contracts import AgentBudget

    quote = "The rule requires annual review."
    target = {"kb_id": "public", "file_id": "https://example.test/standard"}
    section = {
        "target": target,
        "section_id": "policy",
        "source_url": target["file_id"],
        "excerpt": f"Standard 2025/1234 governs this policy. {quote}\n\nDirective 2020/2345.",
    }
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target, "query": "annual review"},
        ),
        action(
            evidence_ids=["body:policy"],
            findings=[{"evidence_id": "body:policy", "quote": quote, "summary": quote}],
            **finish_fields,
        ),
        action(supported=[True], gap="coverage"),
    )
    result = run(
        message="What standards apply to this policy?",
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader",
            scopes=frozenset({"chat.query", "ai.explain"}),
            budget=AgentBudget(model_requests=3),
        ),
        model=model,
        execute=lambda *_: ToolResult("ok", {"sections": [section]}, ("body:policy",)),
        selected_target=target,
        site_context="current site",
    )
    assert result.model_attempts == 3 and result.evidence_ids == ("body:policy",)
    assert "Standard 2025/1234" in result.answer
    assert "2020/2345" not in result.answer


@pytest.mark.parametrize(
    "message,terminal,needs_body,models_used,source_options",
    [
        ("What materials are available on climate risk?", True, False, 1, []),
        ("What does the site have on climate risk?", False, False, 1, []),
        ("What reports does this site have, with the main findings from each?", False, True, 4, []),
        ("站内有哪些报告和它们的结论？", False, True, 4, []),
        ("What does the site have on climate risk in 2025?", True, True, 4, []),
        ("What does the site have on climate risk during the past year?", False, True, 4, []),
        (
            "What does the site have on climate risk from CAS?",
            True,
            True,
            4,
            [{"source_key": "cas", "aliases": ["CAS"]}],
        ),
        (
            "What does this site have on CAS and LIMRA?",
            True,
            True,
            4,
            [{"source_key": "cas"}, {"source_key": "limra"}],
        ),
    ],
)
def test_only_unscoped_inventory_can_finish_at_discovery(
    message, terminal, needs_body, models_used, source_options
):
    url = "https://example.test/practice-note.pdf"
    target = {"kb_id": "public", "file_id": url}
    doc = {"target": target, "source_url": url, "title": "Climate Risk Practice Note"}
    excerpt = "Review all climate scenarios annually."
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "climate risk"},
            **({"catalog_only": True} if terminal else {}),
        ),
        action(
            action="call",
            skill_id="document_research",
            tool_id="read_document_sections",
            args={**target, "query": "climate risk"},
        ),
        action(
            action="finish",
            answer=excerpt,
            evidence_ids=["body:policy"],
            findings=[{"evidence_id": "body:policy", "quote": excerpt, "summary": excerpt}],
        ),
        action(supported=[True]),
    )

    def execute(tool, *_):
        if tool.result_kind == "catalog_discovery":
            return ToolResult("ok", {"documents": [doc]}, ("catalog:policy",))
        return ToolResult(
            "ok",
            {"sections": [{**doc, "excerpt": excerpt, "section_id": "policy"}]},
            ("body:policy",),
        )

    result = run(
        message=message,
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader",
            scopes=frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
        ),
        model=model,
        execute=execute,
        resolve_selected_document=lambda _target: doc,
        source_options=lambda: source_options,
        site_context="current site",
    )
    assert result.kind == "finish"
    assert result.model_attempts == models_used
    if needs_body:
        assert result.tool_attempts == 2
        assert excerpt in result.answer and result.evidence_ids == ("body:policy",)
    else:
        assert result.tool_attempts == 1
        assert doc["title"] in result.answer and result.evidence_ids == ("catalog:policy",)


@pytest.mark.parametrize("preposition", ["in", "for"])
def test_explicit_catalog_finish_checks_the_original_period(preposition):
    target = {"kb_id": "public", "file_id": "https://example.test/report"}
    document = {"target": target, "source_url": target["file_id"], "title": "Climate Risk Note"}
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "climate risk"},
        ),
        action(
            action="finish",
            answer="Climate Risk Note was published in 2025.",
            evidence_ids=["catalog:note"],
            catalog_only=True,
        ),
    )
    result = run(
        message=f"What does the site have on climate risk {preposition} 2025?",
        locale="en",
        registry=AssistantFeature().registry,
        context=RunContext(
            principal="reader", scopes=frozenset({"chat.query", "catalog.read", "files.read"})
        ),
        model=model,
        execute=lambda *_: ToolResult("ok", {"documents": [document]}, ("catalog:note",)),
        resolve_selected_document=lambda _target: document,
        site_context="current site",
    )
    assert result.availability == "unavailable"
    assert "published in 2025" not in result.answer


def test_early_clarification_rechecks_one_authorized_lookup():
    from ai_actuarial.agent_runtime.contracts import AgentBudget
    from ai_actuarial.skills.resources_updates import executors as resource_executors

    feature = AssistantFeature()
    scopes = frozenset({"chat.query", "catalog.read", "files.read"})
    rows = [
        {
            "url": "https://example.test/ai-governance.pdf",
            "title": "AI Governance Report",
            "source_name_en": "SOA",
            "first_seen": "2026-11-01",
        }
    ]

    class CatalogStorage:
        def query_files_with_catalog(self, **_kwargs):
            return rows, len(rows)

    facade = SimpleNamespace(storage=CatalogStorage())
    calls = []
    outputs = [
        action(action="clarify", question="Which report do you mean?"),
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.catalog_search",
            args={"query": "AI governance"},
        ),
    ]

    def model(prompt, _remaining):
        calls.append(json.loads(prompt))
        if outputs:
            return outputs.pop(0)
        evidence_ids = calls[-1]["observations"][-1]["evidence_ids"]
        return action(
            action="finish", answer="The catalog has a matching report.", evidence_ids=evidence_ids
        )

    def execute(tool, args, _context, _remaining):
        assert tool.tool_id == "resources_updates.catalog_search"
        return resource_executors.catalog_search(facade, args)

    result = run(
        message="What materials cover AI governance?",
        locale="en",
        registry=feature.registry,
        context=RunContext(principal="reader", scopes=scopes),
        model=model,
        execute=execute,
        site_context="the current AI Actuarial InfoSearch site and its permitted holdings",
    )
    initial_prompt = json.loads(calls[0]["prompt"])
    assert initial_prompt["site_context"] == (
        "the current AI Actuarial InfoSearch site and its permitted holdings"
    )
    assert calls[1]["clarification_recheck"]["previous_question"] == "Which report do you mean?"
    assert calls[1]["enabled_capabilities"] == sorted(
        tool["tool_id"] for skill in initial_prompt["skills"] for tool in skill["tools"]
    )
    assert calls[1]["model_calls_remaining"] == 5
    assert result.kind == "finish" and result.tool_attempts == 1
    assert [item.tool_id for item in result.trace] == ["resources_updates.catalog_search"]

    low_budget_calls = []
    low_budget, _ = scripted(action(action="clarify", question="Which report do you mean?"))
    low_budget_model = lambda prompt, timeout: (
        low_budget_calls.append(prompt) or low_budget(prompt, timeout)
    )
    preserved = run(
        message="What materials cover AI governance?",
        locale="en",
        registry=feature.registry,
        context=RunContext(principal="reader", scopes=scopes, budget=AgentBudget(model_requests=2)),
        model=low_budget_model,
        execute=lambda *_: pytest.fail("lookup should not start with one call left"),
        site_context="the current AI Actuarial InfoSearch site and its permitted holdings",
    )
    assert preserved.kind == "clarify" and preserved.answer == "Which report do you mean?"
    assert preserved.model_attempts == 1 and len(low_budget_calls) == 1


@pytest.mark.parametrize(
    "mode,model_requests",
    [
        ("no_evidence", 2),
        ("budget", 1),
        ("provider_budget", 2),
        ("cancelled", 2),
    ],
)
def test_host_returns_latest_grounded_resource_after_soft_failure(
    host_fixture, mode, model_requests
):
    from ai_actuarial.agent_runtime.contracts import AgentBudget

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, _target):
            return None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    evidence_id = "catalog:public-rules"
    state.feature.executors["resources_updates.catalog_search"] = lambda *_args: ToolResult(
        "ok",
        {
            "files": [
                {
                    "title": "2026 AI rules overview",
                    "source_url": "https://example.test/ai-rules.pdf",
                    "source": "Public registry",
                }
            ],
            "total": 1,
            "action": "/database",
        },
        (evidence_id,),
    )
    calls = []

    def model(prompt, _remaining):
        payload = json.loads(prompt)
        calls.append(payload)
        if mode == "provider_budget":
            context = state.request.state.assistant_runtime_context
            context.take_provider_request(prepaid=len(calls) == 1)
        if len(calls) == 1:
            return action(
                action="call",
                skill_id="resources_updates",
                tool_id="resources_updates.catalog_search",
                args={"query": "AI rules"},
            )
        if mode == "no_evidence":
            return action(action="finish", answer="Unsupported claim", evidence_ids=["invented:id"])
        return action(action="finish", answer="Unsupported", evidence_ids=[evidence_id])

    cancelled = Event()
    if mode == "cancelled":
        original = state.feature.executors["resources_updates.catalog_search"]

        def cancel_after_lookup(*args):
            result = original(*args)
            cancelled.set()
            return result

        state.feature.executors["resources_updates.catalog_search"] = cancel_after_lookup

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="What materials cover AI rules?",
        model=model,
        cancelled=cancelled,
        budget=AgentBudget(model_requests=model_requests),
    )

    assert calls[0]["model_calls_remaining"] == model_requests
    if mode == "cancelled":
        assert outcome.runtime.error_code == "ASSISTANT_TIMEOUT"
        assert outcome.runtime.kind == "error"
        assert "2026 AI rules overview" not in outcome.response.answer
    else:
        assert outcome.runtime.kind == "finish"
        assert outcome.runtime.evidence_ids == (evidence_id,)
        assert outcome.runtime.error_code is None
        assert "Partial result:" in outcome.response.answer
        assert "2026 AI rules overview" in outcome.response.answer
        assert len(outcome.response.citations) == 1
        assert outcome.runtime.model_budget_exhausted is (mode in {"budget", "provider_budget"})
        if mode in {"budget", "provider_budget"}:
            assert "model-call budget was exhausted" in outcome.response.answer
        else:
            assert "could not be verified" in outcome.response.answer


@pytest.mark.parametrize("case", ["ambiguous", "inventory", "mixed", "mixed_timeout"])
def test_host_preserves_only_cited_resource_for_ambiguous_catalog_finish(host_fixture, case):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    documents = [
        Document(
            target=SelectedTarget(
                kb_id="public", file_id=f"https://example.test/candidate-{index}.pdf"
            ),
            title=f"Candidate report {index}",
            source_url=f"https://example.test/candidate-{index}.pdf",
            internal_link=f"/file-detail?url=candidate-{index}",
        )
        for index in range(3)
    ]

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, target):
            return next((item for item in documents if item.target == target), None)

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["document_research.find_documents"] = lambda *_args: ToolResult(
        "ok",
        {"documents": [item.model_dump() for item in documents]},
        ("finder:one", "finder:two", "finder:three"),
    )
    resource_id = "resource:catalog"
    state.feature.executors["resources_updates.catalog_search"] = lambda *_args: ToolResult(
        "ok",
        {
            "files": [
                {
                    "title": "AI governance catalog record",
                    "source": "Public registry",
                    "source_url": "https://example.test/governance.pdf",
                    "summary": "A catalog summary.",
                }
            ],
            "total": 1,
            "action": "/database",
        },
        (resource_id,),
    )
    outputs = []
    evidence_ids = ["finder:one", "finder:two", "finder:three"]
    include_resource = case in {"mixed", "mixed_timeout"}
    if include_resource:
        outputs.append(
            action(
                action="call",
                skill_id="resources_updates",
                tool_id="resources_updates.catalog_search",
                args={"query": "AI governance"},
            )
        )
        evidence_ids.insert(0, resource_id)
    outputs.extend(
        [
            action(
                action="call",
                skill_id="document_research",
                tool_id="document_research.find_documents",
                args={"query": "AI governance"},
            ),
            action(
                action="finish",
                answer="Several reports are relevant.",
                evidence_ids=evidence_ids,
                **({"catalog_only": True} if case == "inventory" else {}),
            ),
        ]
    )
    model, _calls = scripted(*outputs)
    if case == "mixed_timeout":
        original_run = host.run

        def cancel_after_run(**kwargs):
            result = original_run(**kwargs)
            state.request.state.assistant_runtime_context.cancelled.set()
            return result

        state.monkeypatch.setattr(host, "run", cancel_after_run)

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=(
            "What reports on AI governance does the site have?"
            if case == "inventory"
            else "What does the AI governance material say?"
        ),
        model=model,
    )

    if case == "mixed_timeout":
        assert outcome.runtime.error_code == "ASSISTANT_TIMEOUT"
        assert outcome.runtime.evidence_ids == () and outcome.response.evidence_ids == []
        assert "AI governance catalog record" not in outcome.response.answer
    elif case == "inventory":
        assert outcome.response.availability == "available"
        assert outcome.response.error_code is None
        assert outcome.response.generation_attempts == 2
        assert outcome.response.evidence_ids == evidence_ids
        assert outcome.response.answer.splitlines()[1:] == [
            f"- Candidate report {index}" for index in range(3)
        ]
        assert [item.link for item in outcome.response.citations] == [
            item.internal_link for item in documents
        ]
        assert outcome.response.selected_target is None
    elif include_resource:
        assert outcome.runtime.kind == "finish" and outcome.runtime.error_code is None
        assert outcome.runtime.evidence_ids == (resource_id,)
        assert "Partial result:" in outcome.response.answer
        assert "AI governance catalog record" in outcome.response.answer
        assert [item.title for item in outcome.response.citations] == [
            "AI governance catalog record"
        ]
    else:
        assert outcome.runtime.kind == "clarify" and outcome.runtime.error_code is None
        assert outcome.runtime.evidence_ids == ()
        assert outcome.response.intent == "clarify" and outcome.response.citations == []
    if case != "inventory":
        assert all(f"Candidate report {index}" not in outcome.response.answer for index in range(3))


@pytest.mark.parametrize("case", ["candidate", "selected", "guide_partial"])
def test_host_falls_back_to_revalidated_candidate_when_no_rendered_result_exists(
    host_fixture, case
):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"},
        frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target_a = SelectedTarget(kb_id="public", file_id="https://example.test/selected-report.pdf")
    target_b = SelectedTarget(kb_id="public", file_id="https://example.test/ai-regulation.pdf")
    documents = {
        target_a.file_id: Document(
            target=target_a,
            title="Selected Report A",
            source_url=target_a.file_id,
            internal_link="/file-detail?url=selected-report",
        ),
        target_b.file_id: Document(
            target=target_b,
            title="AI Regulation Overview",
            summary="A candidate record for a regulation question.",
            source_url=target_b.file_id,
            internal_link="/file-detail?url=ai-regulation",
        ),
    }

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            return documents.get(selected.file_id) if selected.kb_id == "public" else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["document_research.find_documents"] = lambda *_args: ToolResult(
        "ok",
        {"documents": [documents[target_b.file_id].model_dump()]},
        ("candidate:ai-regulation",),
    )
    outputs = [
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "AI regulation"},
        )
    ]
    if case == "guide_partial":
        from ai_actuarial.skills.usage_navigation.executors import guide

        sections = guide({"query": "What features are available?", "language": "en"})
        outputs.append(
            action(
                action="call",
                skill_id="usage_navigation",
                tool_id="usage_navigation.guide",
                args={"query": "What features are available?", "language": "en"},
            )
        )
    outputs.append(
        action(action="finish", answer="Unsupported finding", evidence_ids=["made-up:id"])
    )
    model, _calls = scripted(*outputs)

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="What does the AI regulation require?",
        model=model,
        selected_target=target_a if case != "candidate" else None,
    )

    if case == "guide_partial":
        assert outcome.runtime.kind == "finish" and outcome.runtime.error_code is None
        assert outcome.runtime.evidence_ids == sections.evidence_ids
        assert outcome.response.selected_target == target_a.model_dump()
        assert [item.title for item in outcome.response.citations] == [
            item["document_title"] for item in sections.data["sections"]
        ]
        assert "AI Regulation Overview" not in outcome.response.answer
    elif case == "selected":
        assert outcome.runtime.kind == "error" and outcome.runtime.error_code == "NO_EVIDENCE"
        assert outcome.runtime.evidence_ids == ()
        assert "AI Regulation Overview" not in outcome.response.answer
        assert outcome.response.citations == []
        assert outcome.response.selected_target == target_a.model_dump()
    else:
        assert outcome.runtime.kind == "finish" and outcome.runtime.error_code == "NO_EVIDENCE"
        assert outcome.runtime.evidence_ids == ("candidate:ai-regulation",)
        assert "AI Regulation Overview" in outcome.response.answer
        assert "bodies were not verified" in outcome.response.answer
        assert "Unsupported finding" not in outcome.response.answer
        assert len(outcome.response.citations) == 1
        assert outcome.response.citations[0].link == "/file-detail?url=ai-regulation"


@pytest.mark.parametrize("expire_deadline", [False, True])
def test_host_does_not_revalidate_selected_target_after_timeout(host_fixture, expire_deadline):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    cancelled = Event()
    auth = AuthContext(
        {"subject": "reader"},
        frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    target = SelectedTarget(kb_id="public", file_id="https://example.test/selected.pdf")
    document = Document(
        target=target,
        title="Selected report",
        source_url=target.file_id,
        internal_link="/file-detail?url=selected",
    )
    lookups = []

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            lookups.append(selected.file_id)
            if len(lookups) > 1:
                state.request.state.assistant_runtime_context.remaining()
            return document if selected == target else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)

    def model(_prompt, _remaining):
        context = state.request.state.assistant_runtime_context
        if expire_deadline:
            context.deadline = time.monotonic() - 1
        else:
            cancelled.set()
        return action(action="clarify", question="Which section do you mean?")

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="What does this report say?",
        model=model,
        cancelled=cancelled,
        selected_target=target,
    )

    assert outcome.runtime.error_code == "ASSISTANT_TIMEOUT"
    assert outcome.response.selected_target is None
    assert lookups == [target.file_id]


@pytest.fixture
def r16_registry(host_fixture, tmp_path):
    from ai_actuarial.agent_runtime.artifacts import ArtifactStore

    state = host_fixture

    def install(
        *,
        recent_internal=False,
        body_internal=False,
        rewrite_body_hint=False,
        readiness_access=None,
        dates_access=None,
    ):
        executors = frozenset(state.feature.executors)
        builtins = state.feature.registry
        store = ArtifactStore(
            "unused-local-fixture",
            tmp_path,
            executors=executors,
            argument_models=host.RESOURCES_ARGUMENT_MODELS | host.RESEARCH_ARGUMENT_MODELS,
            registered_tools=host.RESOURCES_MANIFEST.tools + host.RESEARCH_MANIFEST.tools,
        )
        replacements = []
        for name in ("resources_updates", "document_research"):
            path = Path("ai_actuarial/skills") / name
            manifest = json.loads((path / "skill.json").read_bytes())
            instructions = (path / "SKILL.md").read_text(encoding="utf8")
            if readiness_access == "omitted" and name == "document_research":
                manifest["tools"] = [
                    tool
                    for tool in manifest["tools"]
                    if tool["tool_id"] != "document_research.readiness"
                ]
            if dates_access == "omitted" and name == "resources_updates":
                manifest["tools"] = [
                    tool
                    for tool in manifest["tools"]
                    if tool["tool_id"] != "resources_updates.document_dates"
                ]
            for tool in manifest["tools"]:
                if (
                    dates_access in {"restricted", "allowed"}
                    and tool["tool_id"] == "resources_updates.document_dates"
                ):
                    tool["required_scopes"].append("assistant.internal")
                if dates_access and tool["tool_id"] == "document_research.find_documents":
                    tool["description"] += (
                        " For date comparisons, follow with resources_updates.document_dates."
                    )
                if (
                    readiness_access == "restricted"
                    and tool["tool_id"] == "document_research.readiness"
                ):
                    tool["required_scopes"].append("assistant.internal")
                if (
                    readiness_access
                    and tool["tool_id"] == "document_research.read_document_sections"
                ):
                    tool["description"] += (
                        " For explicit status questions, call document_research.readiness."
                    )
                if (
                    recent_internal
                    and tool["tool_id"] == "resources_updates.recent"
                    or body_internal
                    and name == "document_research"
                    and tool["tool_id"] != "document_research.find_documents"
                ):
                    tool["required_scopes"].append("assistant.internal")
                if rewrite_body_hint and tool["tool_id"] == "resources_updates.find_documents":
                    tool["description"] += " Then call document_research.read_document_sections."
            if rewrite_body_hint and name == "resources_updates":
                instructions = instructions.replace(
                    "Locate a report before document_research body reading; do not",
                    "After locating a report, call document_research.read_document_sections "
                    "to read its supporting passages. Do not",
                )
            if dates_access and name == "document_research":
                instructions += "\nTo compare publication, first-seen, and KB-added dates, call resources_updates.document_dates."
            content = instructions.encode()
            spec = {
                "artifact_id": "instructions",
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            replacements.append(store._skill(manifest, [spec], {"instructions": content}))
        state.feature.registry = Registry(
            (
                *replacements,
                *(
                    skill
                    for key, skill in builtins.skills.items()
                    if key not in {"resources_updates", "document_research"}
                ),
            ),
            executors,
        )

    return install


def test_catalog_collection_keeps_authorized_search_when_recent_is_hidden(
    host_fixture, r16_registry
):
    from ai_actuarial.shared_auth import REGISTERED_PERMISSIONS

    r16_registry(recent_internal=True)
    state = host_fixture
    auth = AuthContext({"subject": "reader"}, REGISTERED_PERMISSIONS)
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    executed = []

    def search(_facade, args):
        executed.append(args)
        return ToolResult("not_found")

    state.feature.executors["resources_updates.catalog_search"] = search
    state.feature.executors["resources_updates.recent"] = lambda *_: pytest.fail("recent executed")
    model, calls = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.catalog_search",
            args={"query": "SOA"},
        ),
        action(action="clarify", question="Which report?"),
    )
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="Which SOA reports were first collected in the last seven days?",
        model=model,
    )
    prompt = calls[0][0]["prompt"]
    assert "resources_updates.catalog_search" in prompt
    assert "resources_updates.recent" not in prompt
    assert outcome.runtime.kind == "clarify", outcome.runtime.error_code
    assert len(executed) == 1
    assert executed[0]["source"] == "soa" and executed[0]["window_days"] == 7
    assert executed[0]["query"] == ""


def test_host_stops_before_model_after_operator_scope_downgrade(host_fixture, r16_registry):
    from ai_actuarial.shared_auth import OPERATOR_PERMISSIONS, REGISTERED_PERMISSIONS

    r16_registry(recent_internal=True)
    state = host_fixture
    operator = AuthContext({"subject": "reader", "group_name": "operator"}, OPERATOR_PERMISSIONS)
    registered = AuthContext(
        {"subject": "reader", "group_name": "registered"}, REGISTERED_PERMISSIONS
    )
    current = operator
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: current)

    def search(_facade, _args):
        nonlocal current
        current = registered
        return ToolResult("not_found")

    state.feature.executors["resources_updates.catalog_search"] = search
    state.feature.executors["resources_updates.recent"] = lambda *_: pytest.fail("recent executed")
    model, calls = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.catalog_search",
            args={"query": "SOA"},
        ),
        action(
            action="call", skill_id="resources_updates", tool_id="resources_updates.recent", args={}
        ),
    )
    outcome = state.feature.query(
        request=state.request, auth=operator, message="Find SOA research reports", model=model
    )
    assert "resources_updates.recent" in calls[0][0]["prompt"]
    assert len(calls) == 1
    assert outcome.runtime.error_code == "SCOPE_REVOKED"
    assert [item.tool_id for item in outcome.runtime.trace] == ["resources_updates.catalog_search"]


@pytest.mark.parametrize("access", ["no_explain", "registered", "operator"])
def test_published_resource_prompt_requires_available_body_tools(
    host_fixture, r16_registry, access
):
    from ai_actuarial.shared_auth import OPERATOR_PERMISSIONS, REGISTERED_PERMISSIONS

    r16_registry(body_internal=True, rewrite_body_hint=True)
    scopes = {
        "no_explain": REGISTERED_PERMISSIONS - {"ai.explain"},
        "registered": REGISTERED_PERMISSIONS,
        "operator": OPERATOR_PERMISSIONS,
    }[access]
    state = host_fixture
    auth = AuthContext({"subject": "reader"}, scopes)
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    model, calls = scripted(action(action="clarify", question="Which report?"))
    state.feature.query(request=state.request, auth=auth, message="Find SOA reports", model=model)
    prompt = calls[0][0]["prompt"]
    assert "resources_updates.find_documents" in prompt
    assert ("document_research.read_document_sections" in prompt) is (access == "operator")


@pytest.mark.parametrize("readiness_access", ["restricted", "omitted", "allowed"])
def test_published_research_prompt_keeps_only_available_tool_guidance(
    host_fixture,
    r16_registry,
    readiness_access,
):
    from ai_actuarial.shared_auth import REGISTERED_PERMISSIONS

    r16_registry(readiness_access=readiness_access)
    state = host_fixture
    auth = AuthContext({"subject": "reader"}, REGISTERED_PERMISSIONS)
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    executed = []

    def read(_facade, args):
        executed.append(args["file_id"])
        return ToolResult("not_found")

    state.feature.executors["document_research.read_document_sections"] = read
    state.feature.executors["document_research.readiness"] = lambda *_: pytest.fail(
        "readiness executed"
    )
    model, calls = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={"kb_id": "public", "file_id": "report", "query": "findings"},
        ),
        action(action="clarify", question="Which section?"),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="Find the report's main facts", model=model
    )
    assert outcome.runtime.kind == "clarify"
    assert executed == ["report"]
    for payload, _ in calls:
        text = payload["prompt"]
        skills = {skill["skill_id"]: skill for skill in json.loads(text)["skills"]}
        research = skills["document_research"]
        reader = next(
            tool
            for tool in research["tools"]
            if tool["tool_id"] == "document_research.read_document_sections"
        )
        assert bool(reader["description"])
        allowed = readiness_access == "allowed"
        assert ("document_research.readiness" in text) is allowed
        if allowed:
            assert "Use `readiness`" in research["description"]
            assert "explicit status questions" in reader["description"]
        else:
            assert "readiness" not in text
            assert research["description"] == ""
    if readiness_access != "allowed":
        direct_call, _ = scripted(
            action(
                action="call",
                skill_id="document_research",
                tool_id="document_research.readiness",
                args={"kb_id": "public", "file_id": "report"},
            )
        )
        rejected = state.feature.query(
            request=state.request,
            auth=auth,
            message="Check the report",
            model=direct_call,
        )
        assert rejected.runtime.error_code == (
            "SCOPE_REVOKED" if readiness_access == "restricted" else "INVALID_MODEL_RESPONSE"
        )
        assert executed == ["report"]


@pytest.mark.parametrize("dates_access", ["restricted", "omitted", "allowed"])
def test_published_research_guidance_requires_cross_skill_dates_tool(
    host_fixture,
    r16_registry,
    dates_access,
):
    from ai_actuarial.shared_auth import OPERATOR_PERMISSIONS, REGISTERED_PERMISSIONS

    r16_registry(dates_access=dates_access)
    allowed = dates_access == "allowed"
    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, OPERATOR_PERMISSIONS if allowed else REGISTERED_PERMISSIONS
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    executed = []

    def dates(_facade, args):
        executed.append(("dates", args["file_id"]))
        return ToolResult("not_found")

    def find(_facade, args):
        executed.append(("find", args["query"]))
        return ToolResult("not_found")

    state.feature.executors["resources_updates.document_dates"] = dates
    state.feature.executors["document_research.find_documents"] = find
    call_dates = action(
        action="call",
        skill_id="resources_updates",
        tool_id="resources_updates.document_dates",
        args={"kb_id": "public", "file_id": "report"},
    )
    call_find = action(
        action="call",
        skill_id="document_research",
        tool_id="document_research.find_documents",
        args={"query": "report"},
    )
    model, calls = scripted(
        call_dates if allowed else call_find, action(action="clarify", question="Which report?")
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="Compare this report's dates", model=model
    )
    assert outcome.runtime.kind == "clarify"
    assert executed == [("dates" if allowed else "find", "report")]
    for payload, _ in calls:
        prompt = json.loads(payload["prompt"])
        skills = {skill["skill_id"]: skill for skill in prompt["skills"]}
        research = skills["document_research"]
        find_tool = next(
            tool
            for tool in research["tools"]
            if tool["tool_id"] == "document_research.find_documents"
        )
        assert "Find reports by title" in find_tool["description"]
        assert ("resources_updates.document_dates" in research["description"]) is allowed
        assert ("resources_updates.document_dates" in find_tool["description"]) is allowed
        assert ("resources_updates.document_dates" in payload["prompt"]) is allowed
    if not allowed:
        direct_call, _ = scripted(call_dates)
        rejected = state.feature.query(
            request=state.request, auth=auth, message="Check the report dates", model=direct_call
        )
        assert rejected.runtime.error_code == (
            "SCOPE_REVOKED" if dates_access == "restricted" else "INVALID_MODEL_RESPONSE"
        )
        assert executed == [("find", "report")]


@pytest.mark.parametrize(
    "access,field",
    [
        (access, field)
        for access in ("restricted", "omitted", "allowed")
        for field in (
            "manifest",
            "instructions",
            "tool",
            "all",
            "pair-manifest",
            "pair-instructions",
            "pair-tool",
            "pair-all",
            "possessive-manifest",
            "possessive-instructions",
            "possessive-tool",
        )
    ]
    + [
        ("restricted", "prefix"),
        ("restricted", "pair-negative"),
        ("allowed", "pair-other-owner"),
        ("restricted", "possessive-negative"),
        ("allowed", "possessive-other-owner"),
    ],
)
def test_published_navigation_projects_exact_weekly_references(
    host_fixture, tmp_path, access, field
):
    from ai_actuarial.agent_runtime.artifacts import ArtifactStore
    from ai_actuarial.shared_auth import OPERATOR_PERMISSIONS, REGISTERED_PERMISSIONS

    state = host_fixture
    executors = frozenset(state.feature.executors)
    weekly = "resources_updates.weekly"
    registered_weekly = next(
        tool for tool in host.RESOURCES_MANIFEST.tools if tool.tool_id == weekly
    )
    store = ArtifactStore(
        "fixture",
        tmp_path,
        executors=executors,
        argument_models=host.USAGE_ARGUMENT_MODELS | host.RESOURCES_ARGUMENT_MODELS,
        registered_tools=(
            host.USAGE_MANIFEST.tools
            + host.RESOURCES_MANIFEST.tools
            + (replace(registered_weekly, tool_id="other_resources.weekly"),)
        ),
    )
    authored = {}
    skills = []
    for name in ("usage_navigation", "resources_updates"):
        path = Path("ai_actuarial/skills") / name
        manifest = json.loads((path / "skill.json").read_bytes())
        instructions = (path / "SKILL.md").read_text(encoding="utf8").strip()
        if name == "usage_navigation":
            tool = manifest["tools"][0]
            if field in {"manifest", "all"}:
                manifest["description"] += f" Published handoff: {weekly}."
            if field in {"instructions", "all"}:
                instructions += f"\n请调用`{weekly}`，查看周报。"
            if field in {"tool", "all"}:
                tool["description"] += f" Follow with ({weekly}), if needed."
            paired = "the `weekly` tool from the `resources_updates` skill"
            if field in {"pair-manifest", "pair-all"}:
                manifest["description"] += f" Published handoff: {paired}."
            if field in {"pair-instructions", "pair-all"}:
                instructions += f"\nCheck ({paired}), then summarize."
            if field in {"pair-tool", "pair-all"}:
                tool["description"] += f" Check weekly availability: {paired}，再回复。"
            if field == "pair-negative":
                instructions += (
                    "\nCompare weekly tool from the resources_updates skill in ordinary prose; "
                    "the `weekly` tool from the `usage_navigation` skill; "
                    "the `weekly_archive` tool from the `resources_updates` skill; "
                    "the `weekly`, tool from the `resources_updates` skill; "
                    "the `weekly` tool from the `resources_updates_v2` skill."
                )
            if field == "pair-other-owner":
                instructions += "\nCheck the `weekly` tool from the `other_resources` skill."
            if field == "possessive-manifest":
                manifest["description"] += " Check `resources_updates` skill's `weekly` tool."
            if field == "possessive-instructions":
                instructions += "\nCheck `resources_updates` skill’s `weekly` tool，查看周报。"
            if field == "possessive-tool":
                tool["description"] += " Check (`resources_updates` skill's `weekly` tool)."
            if field == "possessive-negative":
                instructions += (
                    "\nCompare resources_updates skill's weekly tool in ordinary prose; "
                    "`usage_navigation` skill's `weekly` tool; "
                    "`resources_updates_archive` skill's `weekly` tool; "
                    "`resources_updates` skill’s `weekly_archive` tool; "
                    "`resources_updates` skill's `weekly` toolkit."
                )
            if field == "possessive-other-owner":
                instructions += "\nCheck `other_resources` skill's `weekly` tool."
            if field == "prefix":
                instructions += (
                    f"\nKeep these labels: {weekly}_archive, {weekly}.archive, {weekly}-draft."
                )
            authored = {
                "description": manifest["description"] + "\n" + instructions,
                "tool": tool["description"],
            }
        else:
            if access == "omitted":
                manifest["tools"] = [
                    tool for tool in manifest["tools"] if tool["tool_id"] != weekly
                ]
            else:
                next(tool for tool in manifest["tools"] if tool["tool_id"] == weekly)[
                    "required_scopes"
                ].append("assistant.internal")
        content = instructions.encode()
        skills.append(
            store._skill(
                manifest,
                [
                    {
                        "artifact_id": "instructions",
                        "size": len(content),
                        "sha256": hashlib.sha256(content).hexdigest(),
                    }
                ],
                {"instructions": content},
            )
        )
    state.feature.registry = Registry(tuple(skills), executors)
    allowed = access == "allowed"
    auth = AuthContext(
        {"subject": "reader"}, OPERATOR_PERMISSIONS if allowed else REGISTERED_PERMISSIONS
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    executed = []

    def guide(_args):
        executed.append("guide")
        return ToolResult("not_found")

    def current_weekly(_facade, _args):
        executed.append("weekly")
        return ToolResult("not_found")

    state.feature.executors["usage_navigation.guide"] = guide
    state.feature.executors[weekly] = current_weekly
    guide_call = action(
        action="call",
        skill_id="usage_navigation",
        tool_id="usage_navigation.guide",
        args={"query": "weekly", "language": "en"},
    )
    weekly_call = action(action="call", skill_id="resources_updates", tool_id=weekly, args={})
    actions = [
        guide_call,
        *([weekly_call] if allowed else []),
        action(action="clarify", question="Which week?"),
    ]
    model, calls = scripted(*actions)
    outcome = state.feature.query(
        request=state.request, auth=auth, message="Which files are new?", model=model
    )
    assert outcome.runtime.kind == "clarify"
    assert executed == (["guide", "weekly"] if allowed else ["guide"])
    for payload, _ in calls:
        projected = json.loads(payload["prompt"])["skills"]
        navigation = next(skill for skill in projected if skill["skill_id"] == "usage_navigation")
        (tool,) = navigation["tools"]
        assert tool["tool_id"] == "usage_navigation.guide"
        assert (
            weekly in {row["tool_id"] for skill in projected for row in skill["tools"]}
        ) is allowed
        if (allowed and not field.endswith("other-owner")) or field in {
            "prefix",
            "pair-negative",
            "possessive-negative",
        }:
            assert navigation["description"] == authored["description"]
            assert tool["description"] == authored["tool"]
        else:
            assert navigation["description"] == ""
            assert tool["description"] == host.USAGE_MANIFEST.tools[0].standalone_description
            if not allowed:
                assert weekly not in payload["prompt"]
    if not allowed:
        direct_model, _ = scripted(weekly_call)
        denied = state.feature.query(
            request=state.request, auth=auth, message="Which files are new?", model=direct_model
        )
        assert denied.runtime.error_code == (
            "SCOPE_REVOKED" if access == "restricted" else "INVALID_MODEL_RESPONSE"
        )
        assert executed == ["guide"]


def test_host_revalidates_before_every_tool_and_rejects_revocation(host_fixture):
    state = host_fixture
    good = AuthContext({"subject": "user", "group_name": "registered"}, frozenset({"chat.query"}))
    revoked = AuthContext(None, frozenset())
    current = iter([good, good, good, revoked])
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: next(current))
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.search",
            args={"term": "sample"},
        ),
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        ),
    )
    outcome = state.feature.query(request=state.request, auth=good, message="sample", model=model)
    assert outcome.runtime.error_code == "SCOPE_REVOKED"
    assert outcome.runtime.model_attempts == 2 and not state.executed
    assert len(state.quota) == 1


@pytest.mark.parametrize("revoke", [False, True])
def test_host_rechecks_identity_after_final_resource_model_callback(host_fixture, revoke):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    current = [auth]

    def current_auth(request):
        if not hasattr(request.state, "auth_context"):
            request.state.auth_context = current[0]
        return request.state.auth_context

    state.monkeypatch.setattr(host.deps, "get_auth_context", current_auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, target):
            return Document(
                target=target,
                title="Sensitive report",
                source_url=target.file_id,
                internal_link="/file-detail?url=https%3A%2F%2Fexample.test%2Freport.pdf",
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    target = SelectedTarget(kb_id="public", file_id="https://example.test/report.pdf")
    state.feature.executors["resources_updates.recent"] = lambda *_: ToolResult(
        "ok",
        {
            "files": [
                {
                    "title": "Sensitive report",
                    "source": "Agency",
                    "source_url": target.file_id,
                    "first_seen": "2026-11-01",
                }
            ],
            "total": 1,
        },
        ("resource:current",),
    )
    outputs = [
        action(
            action="call", skill_id="resources_updates", tool_id="resources_updates.recent", args={}
        ),
        action(
            action="finish",
            answer="Sensitive report is available.",
            evidence_ids=["resource:current"],
        ),
    ]

    def model(_prompt, _remaining):
        output = outputs.pop(0)
        if revoke and not outputs:
            current[0] = AuthContext({"subject": "other-reader"}, auth.permissions)
        return output

    outcome = state.feature.query(
        request=state.request, auth=auth, message="Find the latest report", model=model
    )
    if revoke:
        assert outcome.runtime.error_code == "SCOPE_REVOKED"
        assert outcome.runtime.answer == "" and outcome.runtime.evidence_ids == ()
        assert outcome.response.evidence_ids == [] and outcome.response.citations == []
        assert outcome.response.selected_target is None
        assert "Sensitive report" not in outcome.response.answer
    else:
        assert outcome.runtime.error_code is None
        assert "Sensitive report" in outcome.response.answer
        assert outcome.response.evidence_ids == ["resource:current"]
        assert (
            outcome.response.citations and outcome.response.selected_target == target.model_dump()
        )


@pytest.mark.parametrize("revoke", [None, "before", "after"])
@pytest.mark.parametrize("quote_only", [False, True])
def test_host_rechecks_body_permission_after_summary_verifier_callback(
    host_fixture, revoke, quote_only
):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext({"subject": "reader"}, frozenset({"chat.query", "ai.explain"}))
    current = [auth]

    def current_auth(request):
        if not hasattr(request.state, "auth_context"):
            request.state.auth_context = current[0]
        return request.state.auth_context

    state.monkeypatch.setattr(host.deps, "get_auth_context", current_auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target = SelectedTarget(kb_id="public", file_id="https://example.test/report.pdf")

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            return Document(
                target=selected,
                title="Sensitive report",
                publication_date="2026-09-03",
                source_url=selected.file_id,
                internal_link="/file-detail?url=https%3A%2F%2Fexample.test%2Freport.pdf",
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    quote = "The report states that the figure is 42%."
    state.feature.executors["document_research.read_document_sections"] = lambda *_: ToolResult(
        "ok",
        {
            "status": "available",
            "sections": [
                {
                    "target": target.model_dump(),
                    "section_id": "section-1",
                    "excerpt": quote,
                    "source_url": target.file_id,
                    "serving_stale": False,
                    "index_stale": False,
                    "stale_severity": "none",
                }
            ],
        },
        ("body:current",),
    )
    outputs = [
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target.model_dump(), "query": "figure"},
        ),
        action(
            action="finish",
            answer="The report states 42%.",
            evidence_ids=["body:current"],
            findings=[
                {"evidence_id": "body:current", "quote": quote, "summary": "The report states 42%."}
            ],
        ),
        action(supported=[not quote_only]),
    ]

    def model(_prompt, _remaining):
        output = outputs.pop(0)
        if (revoke == "before" and len(outputs) == 1) or (revoke == "after" and not outputs):
            current[0] = AuthContext({"subject": "reader"}, frozenset({"chat.query"}))
        return output

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=(
            "Quote the exact source and publication date"
            if quote_only
            else "Read the current figure"
        ),
        selected_target=target,
        model=model,
    )
    assert outcome.runtime.model_attempts == 3
    if revoke:
        assert len(outputs) == int(revoke == "before")
        assert outcome.runtime.error_code == "SCOPE_REVOKED"
        assert outcome.runtime.answer == "" and outcome.runtime.evidence_ids == ()
        assert outcome.response.evidence_ids == [] and outcome.response.citations == []
        assert outcome.response.selected_target is None
        assert quote not in outcome.response.answer
        assert "2026-09-03" not in outcome.response.answer
    else:
        assert outcome.runtime.error_code is None
        assert quote in outcome.response.answer
        assert outcome.response.evidence_ids == ["body:current"]
        assert (
            outcome.response.citations and outcome.response.selected_target == target.model_dump()
        )


@pytest.mark.parametrize(
    "body_outcome",
    ["verified", "normalized_quote", "unknown_id", "coverage_note", "time_gap", "invalid_quote"],
)
def test_body_and_guide_keep_both_supported_parts(host_fixture, body_outcome):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"},
        frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target = SelectedTarget(kb_id="public", file_id="https://example.test/report.pdf")
    report = Document(
        target=target,
        title="Research report",
        source_url=target.file_id,
        internal_link="/file-detail?url=report",
    )
    quote = "The survey’s estimate is around 60%\nfor both experience groups."
    guide_query = "Where do I see remaining AI quota and when does it reset?"
    guide_result = guide({"query": guide_query, "language": "en"})
    guide_id = next(
        eid
        for eid, section in zip(guide_result.evidence_ids, guide_result.data["sections"])
        if section["reference"]["section_id"] == "account-quota"
    )

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            return report if selected == target else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["document_research.read_document_sections"] = lambda *_: ToolResult(
        "ok",
        {
            "sections": [
                {
                    "target": target.model_dump(),
                    "section_id": "findings",
                    "excerpt": quote,
                    "source_url": target.file_id,
                }
            ]
        },
        ("body:report",),
    )
    verified = body_outcome in ("verified", "normalized_quote", "unknown_id", "coverage_note")
    quoted = {
        "invalid_quote": "forged",
        "normalized_quote": "The survey's estimate is around 60% for both experience groups.",
    }.get(body_outcome, quote)
    actions = [
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": guide_query, "language": "en"},
        ),
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target.model_dump(), "query": "enterprise AI use"},
        ),
        action(
            action="finish",
            answer="Unverified model draft",
            evidence_ids=[guide_id, "body:report"]
            + (["body:unobserved"] if body_outcome == "unknown_id" else []),
            findings=[
                {
                    "evidence_id": "body:report",
                    "quote": quoted,
                    "summary": quote
                    + (
                        "; this excerpt does not provide the headcount."
                        if body_outcome == "coverage_note"
                        else ""
                    ),
                }
            ]
            + (
                [{"evidence_id": "body:unobserved", "quote": quoted, "summary": "Not observed."}]
                if body_outcome == "unknown_id"
                else []
            ),
        ),
    ]
    if body_outcome != "invalid_quote":
        actions.append(action(supported=[verified], gap=None if verified else "time"))
    model, prompts = scripted(*actions)
    response = state.feature.query(
        request=state.request,
        auth=auth,
        message=f"What percentage uses enterprise AI? {guide_query}",
        locale="en",
        selected_target=target,
        model=model,
    ).response
    assert response.stop_reason == "finish" and response.generation_attempts == len(prompts) == len(
        actions
    )
    assert "Profile" in response.answer and "UTC" in response.answer
    assert (quote in response.answer) == verified
    assert "Unverified model draft" not in response.answer
    if body_outcome == "coverage_note":
        verification = next(prompt for prompt, _ in prompts if "items" in prompt)
        assert verification["items"][0]["summary"] == quote
        assert "did not verify the complete answer" in response.answer
    assert {ref.source_type for ref in response.citations} == (
        {"help", "kb"} if verified else {"help"}
    )
    assert response.selected_target == target.model_dump()
    if not verified:
        assert response.error_code == "SUMMARY_UNVERIFIED"
        expected = "requested time" if body_outcome == "time_gap" else "did not verify"
        assert expected in response.answer


@pytest.mark.parametrize("locale", ["en", "zh"])
@pytest.mark.parametrize("publication_date", ["2026-09-03", None])
@pytest.mark.parametrize("verified", [True, False])
def test_body_answer_states_current_citation_publication_date(
    host_fixture, locale, publication_date, verified
):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext({"subject": "reader"}, frozenset({"chat.query", "ai.explain"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target = SelectedTarget(kb_id="public", file_id="https://example.test/current.pdf")
    document = Document(
        target=target,
        title="Current report",
        publication_date=publication_date,
        system_first_seen="2026-10-01",
        source_url=target.file_id,
        internal_link="/file-detail?url=https%3A%2F%2Fexample.test%2Fcurrent.pdf",
    )

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            return document if selected == target else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    quote = "The current report records 42 observations."
    state.feature.executors["document_research.read_document_sections"] = lambda *_: ToolResult(
        "ok",
        {
            "sections": [
                {
                    "target": target.model_dump(),
                    "section_id": "finding",
                    "excerpt": quote,
                    "source_url": target.file_id,
                }
            ]
        },
        ("body:current",),
    )
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target.model_dump(), "query": "finding"},
        ),
        action(
            action="finish",
            answer="model draft",
            evidence_ids=["body:current"],
            findings=[
                {
                    "evidence_id": "body:current",
                    "quote": quote,
                    "summary": "The report records 42 observations.",
                }
            ],
        ),
        action(supported=[verified]),
    )
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="State the publication date",
        locale=locale,
        selected_target=target,
        model=model,
    )
    assert outcome.runtime.error_code == (None if verified else "SUMMARY_UNVERIFIED")
    assert outcome.response.citations[0].source_date == publication_date
    assert quote in outcome.response.answer
    assert "2026-10-01" not in outcome.response.answer
    expected = (
        ("发布日期：" if locale == "zh" else "Publication date: ") + publication_date
        if publication_date
        else ("发布日期未记录" if locale == "zh" else "Publication date not recorded")
    )
    assert expected in outcome.response.answer


def test_body_publication_date_uses_only_selected_evidence_id(host_fixture):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext({"subject": "reader"}, frozenset({"chat.query", "ai.explain"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target = SelectedTarget(kb_id="public", file_id="https://example.test/current.pdf")
    current_date = ["2026-01-01"]

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            if selected != target:
                return None
            return Document(
                target=target,
                title="Current report",
                publication_date=current_date[0],
                source_url=target.file_id,
                internal_link="/file-detail?url=current",
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    quote = "The current report records 42 observations."
    read_count = [0]

    def read(_facade, _args):
        read_count[0] += 1
        current_date[0] = "2026-01-01" if read_count[0] == 1 else None
        return ToolResult(
            "ok",
            {
                "sections": [
                    {
                        "target": target.model_dump(),
                        "section_id": "finding",
                        "excerpt": quote,
                        "source_url": target.file_id,
                    }
                ]
            },
            (f"body:{read_count[0]}",),
        )

    state.feature.executors["document_research.read_document_sections"] = read
    call = action(
        action="call",
        skill_id="document_research",
        tool_id="document_research.read_document_sections",
        args={**target.model_dump(), "query": "finding"},
    )
    model, _ = scripted(
        call,
        call,
        action(
            action="finish",
            answer="model draft",
            evidence_ids=["body:2"],
            findings=[
                {
                    "evidence_id": "body:2",
                    "quote": quote,
                    "summary": "The report records 42 observations.",
                }
            ],
        ),
        action(supported=[True]),
    )
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="State the publication date",
        selected_target=target,
        model=model,
    )
    assert outcome.runtime.kind == "finish"
    assert outcome.response.evidence_ids == ["body:2"]
    assert len(outcome.response.citations) == 1
    assert outcome.response.citations[0].source_date is None
    assert "Publication date not recorded" in outcome.response.answer
    assert "2026-01-01" not in outcome.response.answer


@pytest.mark.parametrize("kind", ["body", "resource"])
@pytest.mark.parametrize("kb_id", ["staff", "public"])
def test_host_rechecks_returned_kb_after_internal_access_revoked(host_fixture, kind, kb_id):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    state.request.app.state.assistant_public_kb_ids = ["public"]
    state.request.app.state.assistant_staff_kb_ids = ["staff"]
    auth = AuthContext(
        {"subject": "reader"},
        frozenset({"chat.query", "catalog.read", "files.read", "ai.explain", "assistant.internal"}),
    )
    current = [auth]

    def current_auth(request):
        if not hasattr(request.state, "auth_context"):
            request.state.auth_context = current[0]
        return request.state.auth_context

    state.monkeypatch.setattr(host.deps, "get_auth_context", current_auth)
    target = SelectedTarget(kb_id=kb_id, file_id=f"https://example.test/{kb_id}.pdf")

    class Facade:
        def __init__(self, *_args, authorized_kbs, **_kwargs):
            self.authorized_kbs = authorized_kbs

        def _document(self, selected):
            if selected != target or selected.kb_id not in self.authorized_kbs():
                return None
            return Document(
                target=selected,
                title=f"{kb_id} report",
                source_url=selected.file_id,
                internal_link=f"/file-detail?url={selected.file_id}",
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    evidence_id = f"{kind}:{kb_id}:current"
    if kind == "body":
        quote = "The current report says 42%."
        state.feature.executors["document_research.read_document_sections"] = lambda *_: ToolResult(
            "ok",
            {
                "status": "available",
                "sections": [
                    {
                        "target": target.model_dump(),
                        "section_id": "section-1",
                        "excerpt": quote,
                        "source_url": target.file_id,
                    }
                ],
            },
            (evidence_id,),
        )
        outputs = [
            action(
                action="call",
                skill_id="document_research",
                tool_id="document_research.read_document_sections",
                args={**target.model_dump(), "query": "figure"},
            ),
            action(
                action="finish",
                answer="The figure is 42%.",
                evidence_ids=[evidence_id],
                findings=[
                    {"evidence_id": evidence_id, "quote": quote, "summary": "The figure is 42%."}
                ],
            ),
            action(supported=[True]),
        ]
    else:
        state.feature.executors["resources_updates.recent"] = lambda *_: ToolResult(
            "ok",
            {
                "files": [
                    {
                        "title": f"{kb_id} report",
                        "source": "Agency",
                        "source_url": target.file_id,
                        "first_seen": "2026-11-01",
                    }
                ],
                "total": 1,
            },
            (evidence_id,),
        )
        outputs = [
            action(
                action="call",
                skill_id="resources_updates",
                tool_id="resources_updates.recent",
                args={},
            ),
            action(action="finish", answer=f"{kb_id} report found.", evidence_ids=[evidence_id]),
        ]

    def model(_prompt, _remaining):
        output = outputs.pop(0)
        if not outputs:
            current[0] = AuthContext(
                {"subject": "reader"}, auth.permissions - {"assistant.internal"}
            )
        return output

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="Read the current figure" if kind == "body" else "Find the current report",
        selected_target=target if kind == "body" else None,
        model=model,
    )
    assert outcome.runtime.model_attempts == (3 if kind == "body" else 2)
    if kb_id == "staff":
        assert outcome.runtime.error_code == "SCOPE_REVOKED"
        assert outcome.runtime.answer == "" and outcome.runtime.evidence_ids == ()
        assert outcome.response.evidence_ids == [] and outcome.response.citations == []
        assert outcome.response.selected_target is None
        assert f"{kb_id} report" not in outcome.response.answer
    else:
        assert outcome.runtime.error_code is None
        assert outcome.response.evidence_ids == [evidence_id]
        assert outcome.response.citations[0].kb_id == kb_id
        assert outcome.response.selected_target == target.model_dump()


@pytest.mark.parametrize("expire_deadline", [False, True])
def test_host_cancel_or_deadline_during_auth_lookup_prevents_tool_start(
    host_fixture, expire_deadline
):
    state = host_fixture
    cancelled = Event()
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query"}))

    lookups = 0

    def recheck(request):
        nonlocal lookups
        lookups += 1
        if lookups == 2:
            if expire_deadline:
                request.state.assistant_runtime_context.deadline = time.monotonic() - 1
            else:
                cancelled.set()
        return auth

    state.monkeypatch.setattr(host.deps, "get_auth_context", recheck)
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.detail",
            args={"item_id": "sample"},
        )
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="sample", model=model, cancelled=cancelled
    )
    assert outcome.runtime.error_code == "ASSISTANT_TIMEOUT"
    assert (outcome.runtime.model_attempts, outcome.runtime.tool_attempts) == (1, 1)
    assert not state.executed
    assert [(item.tool_id, item.status) for item in outcome.runtime.trace] == [
        ("test_lookup.detail", "timeout")
    ]
    assert state.request.state.assistant_runtime_context.model_attempts == 1


def test_host_quota_rejection_stops_before_model(host_fixture):
    state = host_fixture
    auth = AuthContext(None, frozenset())
    state.monkeypatch.setattr(
        host.chat,
        "_enforce_chat_quota",
        lambda **kwargs: (_ for _ in ()).throw(host.chat.ChatApiError("denied", status_code=429)),
    )
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message="sample",
        model=lambda *args: pytest.fail("model called"),
    )
    assert outcome.runtime.error_code == "QUOTA_EXCEEDED"
    assert outcome.runtime.model_attempts == outcome.runtime.tool_attempts == 0


@pytest.mark.parametrize(
    "assistant,feedback", [(False, False), (False, True), (True, False), (True, True)]
)
def test_feature_install_preserves_independent_feedback_switch(assistant, feedback):
    from ai_actuarial.api.app import _apply_runtime_feature_state

    app = FastAPI()
    _apply_runtime_feature_state(
        app,
        {
            "assistant_enabled": assistant,
            "feedback_enabled": feedback,
            "feedback_site_key": "test-site",
        },
    )
    assert app.state.assistant_enabled == assistant
    assert app.state.feedback_enabled == feedback
    assert hasattr(app.state, "assistant_feature") == assistant


def test_removed_assistant_feature_preserves_startup_legacy_and_feedback(monkeypatch):
    from unittest.mock import MagicMock

    from ai_actuarial.api import app as app_module
    from ai_actuarial.api.services import ops_write

    flags = {
        "assistant_enabled": True,
        "feedback_enabled": True,
        "feedback_site_key": "test-site",
        "require_auth": False,
        "enable_csrf": False,
        "enable_rate_limiting": False,
    }
    monkeypatch.setattr(app_module, "validate_proxy_config", lambda: None)
    monkeypatch.setattr(app_module, "load_sites_config", lambda **kwargs: {})
    monkeypatch.setattr(app_module, "resolve_runtime_features", lambda config: flags)
    monkeypatch.setattr(app_module, "_resolve_database", lambda: "test-db")
    monkeypatch.setattr(app_module, "resolve_data_root", lambda config: "test-root")
    monkeypatch.setattr(app_module, "_bootstrap_admin_token", lambda database: None)
    monkeypatch.setattr(app_module, "NativeTaskRuntime", lambda **kwargs: MagicMock())
    monkeypatch.setattr(ops_write, "resolve_runtime_features", lambda config: flags)
    with monkeypatch.context() as imports:
        block_assistant_feature_import(imports, "ai_actuarial.features.assistant")
        app = app_module.create_app()
        ops_write._notify_runtime_features_updated(SimpleNamespace(app_state=app.state), {})

    assert app.state.assistant_enabled and app.state.feedback_enabled
    assert not hasattr(app.state, "assistant_feature")
    paths = set(app.openapi()["paths"])
    assert {"/api/assistant/query", "/api/assistant/runtime/query", "/api/feedback"} <= paths
    admin = AuthContext({"subject": "admin"}, frozenset({"config.write", "chat.query"}))
    monkeypatch.setattr(deps, "_load_auth_context", lambda request: admin)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.post("/api/feedback", json={}).status_code == 422
        unavailable = client.post(
            "/api/assistant/runtime/query",
            json={"message": "sample"},
            headers={"X-Auth-Token": "test"},
        )
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"] == "Assistant Feature is unavailable"


def test_feature_internal_missing_dependency_still_fails(monkeypatch):
    from ai_actuarial.api.app import _apply_runtime_feature_state
    from ai_actuarial.api.services import ops_write

    flags = {"assistant_enabled": True, "feedback_enabled": True, "feedback_site_key": "test-site"}
    monkeypatch.setattr(ops_write, "resolve_runtime_features", lambda config: flags)
    missing = "ai_actuarial.features.assistant.internal_dependency"
    with monkeypatch.context() as imports:
        block_assistant_feature_import(imports, missing)
        with pytest.raises(ModuleNotFoundError) as startup:
            _apply_runtime_feature_state(FastAPI(), flags)
        with pytest.raises(ModuleNotFoundError) as settings:
            ops_write._notify_runtime_features_updated(
                SimpleNamespace(app_state=SimpleNamespace()), {}
            )
    assert startup.value.name == settings.value.name == missing


def test_feature_response_distinguishes_finish_and_clarify():
    app = FastAPI()
    app.include_router(legacy_router, prefix="/api")
    legacy_schema = app.openapi()["paths"]["/api/assistant/query"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert legacy_schema["$ref"].endswith("/QueryResponse")
    assert '"answer"' not in json.dumps(QueryResponse.model_json_schema()["properties"]["intent"])
    assert '"answer"' in json.dumps(FeatureResponse.model_json_schema()["properties"]["intent"])
    finished = RunResult(
        "Sample found", "available", None, ("test_lookup:sample",), 3, 2, 0, (), "finish"
    )
    reply = AssistantFeature._response(finished, "en")
    assert isinstance(reply, FeatureResponse)
    assert reply.intent == "answer" and reply.stop_reason == "finish"
    assert reply.evidence_ids == ["test_lookup:sample"] and reply.citations == []
    assert (
        reply.generation_attempts,
        reply.routing_generation_attempts,
        reply.answer_generation_attempts,
    ) == (3, 1, 2)
    assert FeatureResponse.model_validate_json(reply.model_dump_json()).intent == "answer"

    unclear = RunResult("Which item?", "available", None, (), 1, 0, 0, (), "clarify")
    reply = AssistantFeature._response(unclear, "en")
    assert reply.intent == "clarify" and reply.stop_reason == "clarify"
    assert reply.evidence_ids == [] and reply.answer_generation_attempts == 0


def test_admin_api_mount_calls_public_feature_and_denies_normal_users(monkeypatch):
    app = FastAPI()
    app.state.assistant_enabled = True
    app.include_router(feature_router, prefix="/api")
    called = []
    admin = AuthContext({"subject": "admin"}, frozenset({"config.write", "chat.query"}))
    current = admin
    monkeypatch.setattr(deps, "_load_auth_context", lambda request: current)

    def query(**kwargs):
        called.append(kwargs)
        runtime = RunResult(
            "Sample found", "available", None, ("test_lookup:sample",), 2, 1, 0, (), "finish"
        )
        return host.Outcome(AssistantFeature._response(runtime, "en"), runtime, None)

    app.state.assistant_feature = SimpleNamespace(query=query)
    with TestClient(app) as client:
        response = client.post(
            "/api/assistant/runtime/query",
            json={"message": "sample"},
            headers={"X-Auth-Token": "test"},
        )
        assert response.status_code == 200
        assert response.json()["intent"] == "answer"
        assert response.json()["evidence_ids"] == ["test_lookup:sample"]
        assert len(called) == 1 and called[0]["message"] == "sample"
        current = AuthContext({"subject": "reader"}, frozenset({"chat.query"}))
        assert (
            client.post(
                "/api/assistant/runtime/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 403
        )
        current = admin
        app.state.assistant_enabled = False
        assert (
            client.post(
                "/api/assistant/runtime/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 404
        )
    assert len(called) == 1


def test_versioned_user_api_requires_chat_query_and_keeps_admin_gate(monkeypatch):
    app = FastAPI()
    app.state.assistant_enabled = True
    app.include_router(feature_router, prefix="/api")
    called = []
    current = AuthContext({"subject": "reader"}, frozenset({"chat.query"}))
    monkeypatch.setattr(deps, "_load_auth_context", lambda request: current)

    def query(**kwargs):
        called.append(kwargs)
        runtime = RunResult(
            "Current answer", "available", None, ("test_lookup:sample",), 1, 0, 0, (), "finish"
        )
        return host.Outcome(AssistantFeature._response(runtime, "en"), runtime, None)

    app.state.assistant_feature = SimpleNamespace(query=query)
    with TestClient(app) as client:
        response = client.post(
            "/api/assistant/v1/query",
            json={"message": "sample", "locale": "en", "recent_questions": ["Earlier question"]},
            headers={"X-Auth-Token": "test"},
        )
        assert response.status_code == 200
        assert response.json()["schema_version"] == "1.0"
        assert called[-1]["auth"].permissions == frozenset({"chat.query"})
        assert called[-1]["recent_questions"] == ["Earlier question"]
        opened = client.post(
            "/api/assistant/v1/query",
            json={
                "message": "What does this report say?",
                "opened_file_url": "https://example.test/report.pdf",
            },
            headers={"X-Auth-Token": "test"},
        )
        assert opened.status_code == 200
        assert called[-1]["opened_file_url"] == "https://example.test/report.pdf"
        invalid = client.post(
            "/api/assistant/v1/query",
            json={"message": "sample", "recent_questions": ["x" * 501]},
            headers={"X-Auth-Token": "test"},
        )
        assert invalid.status_code == 422
        assert invalid.json()["detail"][0]["loc"] == ["body", "recent_questions"]
        assert (
            client.post(
                "/api/assistant/v1/query",
                json={"message": "sample", "opened_file_url": "x" * 1025},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/assistant/runtime/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 403
        )
        current = AuthContext({"subject": "reader"}, frozenset())
        assert (
            client.post(
                "/api/assistant/v1/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 403
        )
        current = AuthContext({"subject": "reader"}, frozenset({"chat.query"}))
        app.state.assistant_enabled = False
        assert (
            client.post(
                "/api/assistant/v1/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 404
        )
    assert len(called) == 2


def test_versioned_user_api_completes_when_disconnect_check_overlaps_query(monkeypatch):
    import asyncio

    from ai_actuarial.api.routers import assistant_runtime

    original_asyncio = assistant_runtime.asyncio
    app = FastAPI()
    app.state.assistant_enabled = True
    app.include_router(feature_router, prefix="/api")
    monkeypatch.setattr(
        deps,
        "_load_auth_context",
        lambda request: AuthContext({"subject": "reader"}, frozenset({"chat.query"})),
    )
    monkeypatch.setattr(
        assistant_runtime,
        "load_agent_budget",
        lambda: SimpleNamespace(total_seconds=3.0),
    )

    async def exercise():
        query_finished = asyncio.Event()
        overlap = asyncio.Event()
        never = asyncio.Event()
        state = {"body_read": False, "feature_done": False}
        sent = []
        body = json.dumps({"message": "sample"}).encode()

        def query(**kwargs):
            state["cancelled"] = kwargs["cancelled"]
            state["feature_done"] = True
            return SimpleNamespace(
                response=FeatureResponse(
                    intent="clarify",
                    answer="Complete answer",
                    availability="available",
                    stop_reason="finish",
                ),
                session_update=None,
            )

        app.state.assistant_feature = SimpleNamespace(query=query)

        async def receive():
            if not state["body_read"]:
                state["body_read"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            if query_finished.is_set():
                overlap.set()
            await never.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        async def wait_for_query(awaitable, timeout):
            result = await original_asyncio.wait_for(awaitable, timeout=timeout)
            query_finished.set()
            await overlap.wait()
            return result

        def create_watcher(coro):
            state["watcher"] = original_asyncio.create_task(coro)
            return state["watcher"]

        monkeypatch.setattr(
            assistant_runtime,
            "asyncio",
            SimpleNamespace(
                create_task=create_watcher,
                wait_for=wait_for_query,
                to_thread=original_asyncio.to_thread,
                gather=original_asyncio.gather,
                sleep=original_asyncio.sleep,
                TimeoutError=original_asyncio.TimeoutError,
                CancelledError=original_asyncio.CancelledError,
            ),
        )
        path = "/api/assistant/v1/query"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
            "server": ("127.0.0.1", 8000),
            "client": ("127.0.0.1", 12345),
        }
        task = original_asyncio.create_task(app(scope, receive, send))
        try:
            await original_asyncio.wait({task}, timeout=1)
            assert state["feature_done"] and overlap.is_set()
            assert task.done(), f"completed feature stalled before the HTTP response: {sent!r}"
            task.result()
            assert [item["status"] for item in sent if item["type"] == "http.response.start"] == [
                200
            ]
            bodies = [item for item in sent if item["type"] == "http.response.body"]
            assert len(bodies) == 1 and not bodies[0].get("more_body", False)
            assert json.loads(bodies[0]["body"])["answer"] == "Complete answer"
        finally:
            if "cancelled" in state:
                state["cancelled"].set()
            if not task.done():
                task.cancel()
            watcher = state.get("watcher")
            if watcher is not None and not watcher.done():
                watcher.cancel()
            await original_asyncio.gather(
                task, *([watcher] if watcher is not None else []), return_exceptions=True
            )

    asyncio.run(exercise())


def test_recent_questions_are_prompt_context_not_evidence():
    model, calls = scripted(action(action="clarify", question="Which report?"))
    result = run(
        message="Tell me more",
        locale="en",
        registry=registry(),
        context=RunContext(principal="reader", scopes=frozenset({"chat.query"})),
        model=model,
        execute=execute,
        recent_questions=["Find the latest SOA report"],
    )
    prompt = json.loads(calls[0][0]["prompt"])
    assert prompt["recent_questions"] == ["Find the latest SOA report"]
    assert "not evidence" in prompt["instruction"]
    assert result.evidence_ids == ()


def test_browser_disconnect_stops_runtime_work():
    import asyncio

    from ai_actuarial.api.routers.assistant_runtime import _watch_disconnection

    class Disconnected:
        async def is_disconnected(self):
            return True

    cancelled = Event()
    asyncio.run(_watch_disconnection(Disconnected(), cancelled))
    assert cancelled.is_set()


def test_finished_document_discovery_exposes_only_current_used_source_card(host_fixture):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    state.request.app.state.assistant_public_kb_ids = ["public"]
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    document = Document(
        target=SelectedTarget(kb_id="public", file_id="soa-report"),
        title="Latest SOA report",
        source_url="https://example.org/soa.pdf",
        internal_link="/file-detail?url=https%3A%2F%2Fexample.org%2Fsoa.pdf",
        publication_date="2026-11-01",
    )

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, target):
            return document if target == document.target else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["document_research.find_documents"] = lambda facade, args: ToolResult(
        "ok", {"documents": [document.model_dump()]}, ("document:soa",)
    )
    model, _calls = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.find_documents",
            args={"query": "SOA"},
        ),
        action(action="finish", answer="Latest report", evidence_ids=["document:soa"]),
    )
    result = state.feature.query(
        request=state.request, auth=auth, message="Latest SOA report", model=model
    )
    assert result.runtime.kind == "finish", result.runtime
    assert result.runtime.evidence_ids == ("document:soa",), result.runtime
    assert result.runtime.availability == "unavailable", result.runtime
    assert result.response.citations[0].link == document.internal_link
    assert result.response.citations[0].title == document.title
    assert result.response.selected_target == document.target.model_dump()


@pytest.mark.parametrize(
    "source,model_query,tool_id",
    [
        ("CAS", "CAS", "document_research.find_documents"),
        ("SOA", "SOA", "document_research.find_documents"),
        ("SOA", "SOA research reports", "document_research.find_documents"),
        ("SOA", "SOA", "resources_updates.catalog_search"),
        ("SOA", "SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "latest SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "SOA 最新收录研究报告", "resources_updates.catalog_search"),
        ("SOA", "latest newly collected SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "most recently collected SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "recently added SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "latest added SOA research reports", "resources_updates.catalog_search"),
        ("SOA", "newly ingested SOA research reports", "resources_updates.catalog_search"),
    ],
)
def test_latest_source_uses_recent_catalog_from_finder_or_catalog_search(
    host_fixture, source, model_query, tool_id
):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget
    from ai_actuarial.skills.resources_updates import executors as resource_executors

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    target = SelectedTarget(kb_id="public", file_id=f"https://example.test/{source.lower()}.pdf")
    document = Document(
        target=target,
        title=f"{source} report",
        source_url=target.file_id,
        internal_link=f"/file-detail?url={target.file_id}",
    )

    calls = []

    def query_files_with_catalog(**kwargs):
        calls.append(("catalog", kwargs))
        rows = [
            {
                "url": target.file_id,
                "title": document.title,
                "source_name_en": source,
                "first_seen": "2026-11-05",
                "last_seen": "2026-11-05",
                "publication_date": "2026-11-05",
            },
            *[
                {
                    "url": f"https://example.test/{source.lower()}-older-{day}.pdf",
                    "title": f"Older {source} report {day}",
                    "source_name_en": source,
                    "first_seen": f"2026-10-0{day}",
                    "last_seen": f"2026-11-0{day + 5}",
                    "publication_date": f"2026-09-0{day}",
                }
                for day in range(1, 4)
            ],
        ]
        ordered = sorted(
            rows, key=lambda row: row[kwargs.get("order_by", "last_seen")], reverse=True
        )
        return ordered[: kwargs.get("limit", 3)], len(rows)

    class Facade:
        def __init__(self, *_args, **_kwargs):
            self.storage = SimpleNamespace(query_files_with_catalog=query_files_with_catalog)

        def _document(self, selected):
            return document if selected == target else None

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)

    def recent(_facade, args):
        calls.append(("recent", args))
        return resource_executors.recent(_facade, args)

    state.feature.executors["resources_updates.recent"] = recent
    state.feature.executors["document_research.find_documents"] = lambda *_: (
        calls.append(("find_documents", {}))
        or ToolResult("ok", {"documents": [document.model_dump()]}, ("document:old",))
    )
    prompts = []

    def model(prompt, _remaining):
        prompts.append(json.loads(prompt))
        if len(prompts) == 1:
            return action(
                action="call",
                skill_id=tool_id.split(".")[0],
                tool_id=tool_id,
                args={"query": model_query},
            )
        return action(
            action="finish",
            answer="latest report",
            evidence_ids=prompts[-1]["observations"][0]["evidence_ids"],
        )

    question = (
        "请找出当前最新收录的 SOA 研究报告，说明标题、来源和系统首次收录时间，并给出可打开的资料卡。"
        if model_query == "SOA research reports" and tool_id.endswith("find_documents")
        else f"请找出当前最新收录的 {source} 研究报告，说明来源与系统首次收录时间。"
    )
    if tool_id == "resources_updates.catalog_search" and model_query in {
        "latest SOA research reports",
        "SOA 最新收录研究报告",
    }:
        question = "请找出当前最新收录的 SOA 研究报告，说明标题、来源和系统首次收录时间，并给出可打开的资料卡。"
    elif model_query in {
        "latest newly collected SOA research reports",
        "most recently collected SOA research reports",
        "recently added SOA research reports",
        "latest added SOA research reports",
        "newly ingested SOA research reports",
    }:
        question = f"Find {model_query} with the source and first collection date."
    elif tool_id == "resources_updates.catalog_search" and model_query != source:
        question = f"请找出最新的 {source} 研究报告，说明来源并给出资料卡。"
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=question,
        locale="zh",
        model=model,
    )
    publication = "最新的" in question
    assert calls[0] == (
        "recent",
        {
            "source": source.lower(),
            "window_days": None,
            **({"order_by_publication": True} if publication else {}),
        },
    )
    assert calls[1][0] == "catalog"
    assert calls[1][1]["source"] == source.lower()
    assert "first_seen_from" not in calls[1][1] and "first_seen_before" not in calls[1][1]
    assert (calls[1][1]["order_by"], calls[1][1]["order_dir"]) == (
        "publication_date" if publication else "first_seen",
        "desc",
    )
    assert outcome.runtime.availability == "available"
    assert f"— {source}" in outcome.response.answer
    assert "2026-11-05" in outcome.response.answer
    assert outcome.response.citations[0].file_id == target.file_id


@pytest.mark.parametrize(
    "message",
    [
        "Find SOA research reports",
        "请找出最新发布的 SOA 报告。",
        "请找出最新收录的 SOA 和 CAS 资料。",
    ],
)
def test_catalog_search_keeps_keyword_route_without_one_latest_collected_source(message):
    from ai_actuarial.skills.resources_updates.manifest import MANIFEST as resources_manifest

    model, _ = scripted(
        action(
            action="call",
            skill_id="resources_updates",
            tool_id="resources_updates.catalog_search",
            args={"query": "SOA"},
        ),
        action(action="finish", answer="Catalog hit", evidence_ids=["catalog:item"]),
    )
    used = []

    def execute_tool(tool, args, *_):
        used.append((tool.tool_id, args))
        return ToolResult("ok", {"files": [{"title": "SOA report"}]}, ("catalog:item",))

    outcome = run(
        message=message,
        locale="zh",
        registry=Registry(
            (resources_manifest,), frozenset(tool.executor for tool in resources_manifest.tools)
        ),
        context=RunContext(
            principal="reader", scopes=frozenset({"chat.query", "catalog.read", "files.read"})
        ),
        model=model,
        execute=execute_tool,
        source_options=lambda: [
            {"source_key": source, "aliases": [source]} for source in ("SOA", "CAS")
        ],
    )
    if "最新发布" in message:
        assert used == [
            (
                "resources_updates.recent",
                {"source": "SOA", "window_days": None, "order_by_publication": True},
            )
        ]
    else:
        expected = {"query": "SOA"}
        if "最新收录" in message:
            expected["order_by_first_seen"] = True
        assert used == [("resources_updates.catalog_search", expected)]
    assert outcome.kind == "finish"


@pytest.mark.parametrize(
    "question_id,tool,case",
    [
        ("ZH17", "recent", "collection"),
        ("ZH18", "recent", "collection"),
        ("EN17", "recent", "collection"),
        ("EN18", "recent", "collection"),
        ("ZH18", "catalog_search", "collection"),
        ("ZH18", "recent", "mixed"),
        ("EN18", "recent", "mixed"),
        ("ZH18", "catalog_search", "mixed"),
        ("EN18", "catalog_search", "mixed"),
        ("EN18", "catalog_search", "publication"),
        ("ZH18", "recent", "publication"),
        ("ZH18", "recent", "near_week"),
        ("EN18", "catalog_search", "source_only"),
        ("EN18", "catalog_search", "topic"),
        ("EN18", "recent", "collection_dates_en"),
        ("ZH18", "recent", "collection_dates_zh"),
        ("EN18", "catalog_search", "publication_with_collection"),
        ("EN18", "catalog_search", "source_generic"),
        ("EN17", "recent", "exclude"),
        ("ZH18", "recent", "collect_zh"),
        ("EN18", "catalog_search", "publication_comma"),
        ("EN18", "catalog_search", "source_files"),
        ("EN17", "recent", "exclude_many"),
        ("EN18", "recent", "collection_with_publication_display"),
        ("ZH18", "catalog_search", "publication_zh_wrapper"),
        ("EN17", "recent", "exclude_besides"),
        ("EN18", "recent", "collection_fronted"),
        ("EN18", "catalog_search", "publication_fronted"),
        ("EN18", "recent", "collection_imperative"),
        ("EN18", "catalog_search", "publication_imperative"),
        ("EN18", "catalog_search", "source_from"),
        ("ZH18", "catalog_search", "source_from"),
        ("EN18", "catalog_search", "topic_from"),
        ("EN18", "catalog_search", "topic_prefix"),
        ("EN18", "recent", "collection_implicit_relative"),
        ("EN18", "catalog_search", "source_from_article"),
        ("EN18", "catalog_search", "source_with_latest"),
        ("EN18", "catalog_search", "source_study"),
        ("EN18", "catalog_search", "source_studies"),
        ("EN18", "catalog_search", "study_from"),
        ("EN18", "catalog_search", "study_prefix"),
        ("EN18", "recent", "collection_passive"),
        ("EN18", "recent", "collection_relative"),
        ("ZH18", "recent", "collection_topic_zh"),
        ("EN18", "catalog_search", "publication_passive"),
        ("EN17", "recent", "added_en"),
        ("ZH17", "recent", "added_zh"),
        ("EN17", "recent", "added_publication_display"),
        ("EN17", "recent", "added_no_period"),
        ("EN17", "recent", "added_no_model_window"),
    ],
)
def test_recent_first_collection_uses_the_requested_seven_day_window(
    host_fixture, tmp_path, question_id, tool, case
):
    from ai_actuarial.skills.resources_updates import executors as resource_executors
    from ai_actuarial.source_registry import install_registry
    from ai_actuarial.storage import Storage
    from tests.postgres_helpers import postgres_url_for_path

    root = Path(__file__).resolve().parents[1]
    questions = json.loads(
        (root / "tests/fixtures/assistant_uat_questions.json").read_text(encoding="utf-8")
    )["questions"]
    question = next(row for row in questions if row["id"] == question_id)
    message = question["question"]
    exact_study = case in {"study_from", "study_prefix"}
    source_topic = case in {"topic_from", "topic_prefix"} or exact_study
    collection_variants = {
        "collection_passive": "Which SOA reports were first collected by this site in the last seven days, with publication dates?",
        "collection_relative": "Over the past seven days, which SOA reports that were published last month did this site first collect?",
        "collection_topic_zh": "过去七天，已发布的 SOA 报告里，哪些是本站首次收录的？",
        "collection_implicit_relative": "Over the past seven days, list the published SOA reports this site first collected.",
    }
    added_questions = {
        "added_en": "What new files were added in the past week?",
        "added_zh": "过去一周本站新增了哪些资料？",
        "added_publication_display": "Which files did the site add in the past week, and when were they published?",
        "added_no_period": "What new files were added?",
        "added_no_model_window": "What new files were added in the past week?",
    }
    if case in added_questions:
        message = added_questions[case]
    elif case in collection_variants:
        message = collection_variants[case]
    elif source_topic:
        message = "Which SOA longevity risk reports were first collected in the past seven days?"
    elif case == "near_week":
        message = "近一周首次收录了哪些 SOA 文件？"
    elif case == "collection_dates_en":
        message = "Which SOA reports did you first collect in the last seven days? Include publication dates."
    elif case == "collection_dates_zh":
        message = "近一周收录的 SOA 报告有哪些？请附上各自的发布日期。"
    elif case == "publication_with_collection":
        message = "Which SOA reports were published in the last seven days? Show when you first collected each one"
    elif case == "exclude":
        message = "Which organizations other than SOA had material added to this site's collection in the last seven days?"
    elif case == "exclude_many":
        message = "Which organizations other than SOA and CAS had material added to this site's collection over the last seven days?"
    elif case == "exclude_besides":
        message = "Which organizations besides SOA and CAS had material added to this site's collection over the last seven days?"
    elif case == "collection_with_publication_display":
        message = "Which SOA reports did the site first collect over the last seven days, with publication dates?"
    elif case == "collection_fronted":
        message = "Over the past seven days, which published SOA reports did the site first collect? Include their publication dates."
    elif case == "publication_fronted":
        message = "Over the past seven days, which SOA reports were published? Show when the site first collected each one."
    elif case == "collection_imperative":
        message = "Over the past seven days, show me the published SOA reports that this site first collected."
    elif case == "publication_imperative":
        message = "Over the past seven days, list the SOA reports that were published, and when the site first collected each one."
    elif case == "publication_passive":
        message = "Which SOA reports were published by the SOA in the last seven days, with first collection dates?"
    elif case == "collect_zh":
        message = "过去七天本站首次收集的 SOA 报告有哪些？"
    elif case == "publication_comma":
        message = "Which SOA reports were published in the past seven days, and when did you first collect each one?"
    elif case in {"publication", "publication_zh_wrapper"}:
        message = (
            "近一周发布了哪些 SOA 文件？"
            if question["language"] == "zh"
            else "Which SOA reports were published in the past seven days?"
        )
    named_source = question_id.endswith("18")
    upper = "2026-11-10T12:00:00+00:00"
    lower = "2026-11-03T12:00:00+00:00"
    now = datetime.fromisoformat(upper)
    database = postgres_url_for_path(tmp_path / "recent.db")
    recent_url = "https://www.casact.org/within-window.pdf"
    old_url = "https://www.soa.org/old-report.pdf"
    upper_url = "https://www.soa.org/at-upper-bound.pdf"
    registry_seed = json.loads(
        (root / "config/source_registry_seed.json").read_text(encoding="utf-8")
    )
    files = [(old_url, "www.soa.org", "Fourteen-day-old SOA report", "2026-10-27T12:00:00+00:00")]
    soa_samples = [f"https://www.soa.org/in-window-{i}.pdf" for i in range(3)]
    joint_url = "https://www.casact.org/joint-study.pdf"
    longevity_url = "https://www.soa.org/longevity-risk.pdf"
    publication_case = case in {
        "publication",
        "publication_with_collection",
        "publication_comma",
        "publication_zh_wrapper",
        "publication_fronted",
        "publication_imperative",
        "publication_passive",
    }
    collection_dates = (
        case
        in {
            "collection_dates_en",
            "collection_dates_zh",
            "collect_zh",
            "collection_with_publication_display",
            "collection_fronted",
            "collection_imperative",
        }
        or case in collection_variants
    )
    split_dates = (
        case
        in {
            "collection_with_publication_display",
            "collection_fronted",
            "collection_imperative",
        }
        or case in collection_variants
    )
    multiple_exclusions = case in {"exclude_many", "exclude_besides"}
    source_wrapper = case in {
        "source_from_article",
        "source_with_latest",
        "source_study",
        "source_studies",
    }
    source_only = (
        case in {"source_only", "source_generic", "source_files", "source_from"} or source_wrapper
    )
    include_longevity = collection_dates or source_only or case == "topic" or source_topic
    longevity_title = "Longevity Risk Study"
    pricing_url = "https://www.soa.org/pricing.pdf"
    cia_url = "https://www.cia-ica.ca/in-window.pdf"
    early_publication_url = "https://www.soa.org/early-publication.pdf"
    unknown_publication_url = "https://www.soa.org/unknown-publication.pdf"
    if case in added_questions:
        files = [
            (old_url, "www.soa.org", "January SOA report", "2026-01-01T12:00:00+00:00"),
            (
                recent_url,
                "www.casact.org",
                "Recently added CAS report",
                "2026-11-09T12:00:00+00:00",
            ),
        ]
    elif case == "mixed":
        files = [(joint_url, "www.casact.org", "Joint CAS/SOA study", lower)]
    elif case in collection_variants:
        old_url = "https://www.soa.org/recent.pdf"
        longevity_url = "https://www.soa.org/early.pdf"
        files = [
            (old_url, "www.soa.org", "Recent publication", "2026-10-30T12:00:00+00:00"),
            (longevity_url, "www.soa.org", longevity_title, "2026-11-08T12:00:00+00:00"),
            (pricing_url, "www.soa.org", "Pricing Study", "2026-11-08T12:00:00+00:00"),
        ]
    elif split_dates:
        files = [
            (old_url, "www.soa.org", "Recent publication", "2026-10-30T12:00:00+00:00"),
            (longevity_url, "www.soa.org", "Longevity Risk Study", "2026-11-09T12:00:00+00:00"),
        ]
    elif include_longevity:
        files.append((longevity_url, "www.soa.org", longevity_title, lower))
        if source_wrapper:
            files.extend(
                [
                    (pricing_url, "www.soa.org", "Pricing Study", "2026-11-08T12:00:00+00:00"),
                    (joint_url, "www.casact.org", "Joint CAS/SOA report", lower),
                ]
            )
        if case == "topic" or source_topic:
            files.append((pricing_url, "www.soa.org", "Pricing Study", lower))
        if exact_study:
            files.append(
                ("https://www.soa.org/outlook.pdf", "www.soa.org", "Longevity Risk Outlook", lower)
            )
        if source_topic:
            files.extend(
                [
                    (joint_url, "www.casact.org", longevity_title, lower),
                    (
                        "https://www.soa.org/outside-window.pdf",
                        "www.soa.org",
                        longevity_title,
                        "2026-10-27T12:00:00+00:00",
                    ),
                ]
            )
    elif case == "exclude" or multiple_exclusions:
        files.extend(
            [
                (recent_url, "www.casact.org", "Included CAS report", lower),
                (longevity_url, "www.soa.org", "Excluded SOA report", lower),
            ]
        )
        if multiple_exclusions:
            files.append((cia_url, "www.cia-ica.ca", "CIA only", lower))
    elif publication_case:
        files.extend(
            [
                (longevity_url, "www.soa.org", "Longevity Risk Study", "2026-10-31T12:00:00+00:00"),
                (early_publication_url, "www.soa.org", "Early SOA publication", lower),
                (upper_url, "www.soa.org", "SOA upper publication bound", lower),
                (unknown_publication_url, "www.soa.org", "SOA unknown publication", lower),
            ]
        )
    elif tool == "recent" and case == "collection":
        files.extend(
            [
                (recent_url, "www.casact.org", "Included CAS report", lower),
                (upper_url, "www.soa.org", "Excluded SOA upper boundary", upper),
            ]
        )
        if not named_source:
            files.extend(
                (url, "www.soa.org", f"Included SOA report {i}", f"2026-11-06T12:00:0{i}+00:00")
                for i, url in enumerate(soa_samples)
            )
    storage = Storage(database)
    try:
        with storage.transaction():
            install_registry(
                storage._conn,
                registry_seed,
                target="test",
                apply=True,
            )
        for version, (url, source, title, first_seen) in enumerate(files, 1):
            published_time = "2026-10-01" if collection_dates else lower
            if split_dates:
                if url == old_url:
                    published_time = "2026-11-09"
                elif case in {"collection_with_publication_display", "collection_imperative"}:
                    published_time = "2026-10-30"
            elif publication_case:
                published_time = {
                    longevity_url: "2026-11-09",
                    early_publication_url: "2026-10-01",
                    upper_url: upper,
                    unknown_publication_url: None,
                }.get(url, lower)
            elif case == "added_publication_display":
                published_time = "2026-11-09" if url == old_url else "2026-10-01"
            filename = url.rsplit("/", 1)[-1]
            checksum = hashlib.sha256(url.encode()).hexdigest()
            storage.insert_file(
                url=url,
                sha256=checksum,
                title=title,
                source_site=source,
                source_page_url=f"https://{source}/",
                original_filename=filename,
                local_path=str(tmp_path / filename),
                bytes=1,
                content_type="application/pdf",
            )
            storage._conn.execute(
                "UPDATE files SET first_seen = ?, last_seen = ?, published_time = ? WHERE url = ?",
                (first_seen, upper, published_time or "2026-11-10", url),
            )
            if published_time:
                day = (
                    {
                        old_url: "2026-11-04",
                        upper_url: "2026-11-11",
                    }.get(url, published_time[:10])
                    if publication_case
                    else published_time[:10]
                )
                event = {
                    "title": title,
                    "source_version": {"url": url, "sha256": checksum, "version_id": version},
                    "extraction": {
                        "kind": "pdf",
                        "language": "en",
                        "reason": None,
                        "evidence": [
                            {
                                "value": day,
                                "precision": "day",
                                "semantic": "publication",
                                "scope": "original",
                                "excerpt": f"Published: {day}",
                                "location": "page 1",
                            },
                        ],
                    },
                }
                storage._conn.execute(
                    "INSERT INTO original_date_events (revision, version_id, url, sha256, payload, verification) "
                    "VALUES (?, ?, ?, ?, CAST(? AS jsonb), 'verified')",
                    (version, version, url, checksum, json.dumps(event)),
                )
        storage._conn.commit()
    finally:
        storage.close()

    state = host_fixture
    state.monkeypatch.setattr(host.chat, "Storage", lambda _database: Storage(database))
    state.monkeypatch.setattr(resource_executors, "datetime", SimpleNamespace(now=lambda _: now))
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    prompts = []
    args = {"source": "soa"} if named_source and case != "mixed" else {}
    if tool == "catalog_search":
        args = {
            "query": {
                "collection": "Fourteen-day-old SOA",
                "mixed": "Joint CAS/SOA",
                "publication": "SOA",
                "publication_with_collection": "SOA",
                "publication_comma": "SOA",
                "publication_zh_wrapper": "SOA的文件",
                "publication_fronted": "SOA",
                "publication_imperative": "SOA",
                "publication_passive": "SOA",
                "source_only": "Society of Actuaries",
                "source_generic": "SOA research reports",
                "source_files": "SOA files",
                "source_from": (
                    "来自SOA的报告" if question["language"] == "zh" else "reports from SOA"
                ),
                "topic": "Longevity Risk",
                "topic_from": "Longevity Risk reports from SOA",
                "topic_prefix": "SOA longevity risk reports",
                "source_from_article": "reports from the SOA",
                "source_with_latest": "the latest reports from SOA",
                "source_study": "study from SOA",
                "source_studies": "studies from SOA",
                "study_from": "Longevity Risk Study from SOA",
                "study_prefix": "SOA Longevity Risk Study",
            }[case]
        }
    elif (
        publication_case
        or collection_dates
        or case == "near_week"
        or (case in added_questions and case != "added_no_model_window")
    ):
        args["window_days"] = 7

    def model(prompt, _remaining):
        prompts.append(json.loads(prompt))
        if len(prompts) == 1:
            return action(
                action="call",
                skill_id="resources_updates",
                tool_id=f"resources_updates.{tool}",
                args=args,
            )
        return action(
            action="finish",
            answer="This draft is replaced by the grounded answer.",
            evidence_ids=prompts[-1]["observations"][0]["evidence_ids"],
        )

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=message,
        locale=question["language"],
        model=model,
    )
    assert outcome.runtime.kind == "finish"
    observation = prompts[-1]["observations"][0]["data"]
    trace_ids = [trace.tool_id for trace in outcome.runtime.trace]
    if case in added_questions:
        assert trace_ids == ["resources_updates.recent"]
        assert "published_time_from" not in observation
        cited = [citation.file_id for citation in outcome.response.citations]
        if case in {"added_en", "added_zh", "added_publication_display"}:
            assert observation["first_seen_from"] == lower
            assert observation["first_seen_before"] == upper
            assert observation["total"] == 1
            assert cited == [recent_url]
            assert old_url not in outcome.response.answer
            if case == "added_publication_display":
                assert "2026-10-01" in outcome.response.answer
        else:
            assert "first_seen_from" not in observation and "first_seen_before" not in observation
            assert observation["total"] == 2
            assert cited == [recent_url, old_url]
        return
    if publication_case:
        assert trace_ids == [f"resources_updates.{tool}"]
        assert "first_seen_from" not in observation and "first_seen_before" not in observation
        assert [citation.file_id for citation in outcome.response.citations] == [
            longevity_url,
            old_url,
        ]
        assert observation["published_time_from"] == "2026-11-04"
        assert observation["published_time_before"] == "2026-11-11"
        assert "2026-10-31T12:00:00+00:00" in outcome.response.answer
        if question["language"] == "zh" and tool == "recent":
            assert "这段时间发布资料的来源机构" in outcome.response.answer
        assert old_url in outcome.response.answer
        assert unknown_publication_url not in outcome.response.answer
        return
    expected_files = [] if named_source else list(reversed(soa_samples))
    if case in collection_variants:
        expected_files = [longevity_url, pricing_url]
    elif source_wrapper:
        expected_files = [pricing_url, longevity_url]
    elif include_longevity:
        expected_files = [longevity_url]
    elif case == "exclude":
        expected_files = [recent_url]
    elif multiple_exclusions:
        expected_files = [cia_url]
    assert observation["total"] == (
        4 if case == "collection" and not named_source else len(expected_files)
    )
    expected_tool = "recent" if source_only else tool
    assert trace_ids == [f"resources_updates.{expected_tool}"]
    assert observation["first_seen_from"] == lower
    assert observation["first_seen_before"] == upper
    assert "published_time_from" not in observation
    if named_source:
        assert observation["source_filter"] == "soa"
    cited_files = [citation.file_id for citation in outcome.response.citations]
    if case in collection_variants:
        assert sorted(cited_files) == sorted(expected_files)
    else:
        assert cited_files == expected_files
    if include_longevity:
        assert longevity_title in outcome.response.answer
    if collection_dates:
        publication_date = (
            "2026-10-30"
            if case in {"collection_with_publication_display", "collection_imperative"}
            else "2026-10-01"
        )
        assert publication_date in outcome.response.answer
    assert old_url not in outcome.response.answer
    assert joint_url not in outcome.response.answer
    assert upper_url not in outcome.response.answer
    assert lower in outcome.response.answer and upper in outcome.response.answer
    if case == "exclude":
        assert recent_url in outcome.response.answer
        assert longevity_url not in outcome.response.answer
        assert observation["excluded_source"] == "soa"
        assert all("SOA" not in name for names in observation["source_names"] for name in names)
    elif multiple_exclusions:
        assert observation["excluded_sources"] == ["cas", "soa"]
        assert observation["source_names"] == [
            [row["name_zh"], row["name_en"]]
            for row in registry_seed["sources"]
            if row["source_key"] == "cia"
        ]
        assert (
            recent_url not in outcome.response.answer
            and longevity_url not in outcome.response.answer
        )
    else:
        assert recent_url not in outcome.response.answer
    if not named_source and case == "collection":
        names = {
            row[f"name_{question['language']}"]
            for row in registry_seed["sources"]
            if row["source_key"] in {"cas", "soa"}
        }
        assert all(name in outcome.response.answer for name in names)
    recent_tool = next(
        tool
        for skill in json.loads(prompts[0]["prompt"])["skills"]
        for tool in skill["tools"]
        if tool["tool_id"] == "resources_updates.recent"
    )
    assert {"const": 7, "type": "integer"} in (
        recent_tool["arguments"]["properties"]["window_days"]["anyOf"]
    )


@pytest.mark.parametrize("recent", [True, False])
def test_source_topic_keeps_catalog_search_and_uses_the_requested_order(host_fixture, recent):
    from ai_actuarial.skills.resources_updates import executors as resource_executors

    state = host_fixture
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    calls = []
    target_title = "Climate risk study" if recent else "SOA climate risk study"

    def query_files_with_catalog(**kwargs):
        calls.append(kwargs)
        rows = [
            {
                "url": f"https://example.test/soa-{index}.pdf",
                "title": title,
                "source_name_en": "SOA",
                "first_seen": f"2026-11-0{8 - index}",
            }
            for index, title in enumerate(
                [
                    "SOA pension funding",
                    "SOA mortality data",
                    "SOA asset modelling",
                    target_title,
                ]
            )
        ]
        if query := kwargs.get("query"):
            rows = [row for row in rows if query.casefold() in row["title"].casefold()]
        return rows[: kwargs.get("limit", 3)], len(rows)

    class Facade:
        def __init__(self, *_args, **_kwargs):
            self.storage = SimpleNamespace(query_files_with_catalog=query_files_with_catalog)

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["resources_updates.catalog_search"] = resource_executors.catalog_search
    state.feature.executors["resources_updates.recent"] = resource_executors.recent
    prompts = []

    def model(prompt, _remaining):
        prompts.append(json.loads(prompt))
        if len(prompts) == 1:
            return action(
                action="call",
                skill_id="resources_updates",
                tool_id="resources_updates.catalog_search",
                args={"query": "SOA climate risk"},
            )
        return action(
            action="finish",
            answer="found",
            evidence_ids=prompts[-1]["observations"][0]["evidence_ids"],
        )

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=(
            "请搜索 SOA 最近关于气候风险的研究报告。"
            if recent
            else "请搜索 SOA 关于气候风险的研究报告。"
        ),
        locale="zh",
        model=model,
    )
    assert calls[0]["query"] == ("climate risk" if recent else "SOA climate risk")
    assert calls[0]["source"] == ("soa" if recent else "")
    assert calls[0]["order_by"] == ("publication_date" if recent else None)
    assert target_title in outcome.response.answer
    assert "SOA pension funding" not in outcome.response.answer
    assert outcome.response.citations[0].file_id == "https://example.test/soa-3.pdf"


@pytest.mark.parametrize("publication_date", ["2026-09-03", None])
@pytest.mark.parametrize(
    "message,locale,available",
    [
        (
            "根据这份报告当前正文，再引用一句原文，说明来源和发布日期；若发布日期未记录，请明确说未知。",
            "zh",
            True,
        ),
        ("请引用一段原文，给出来源和发布日期。", "zh", True),
        ("请引用这篇报告的一句话，并提供来源和发布日期。", "zh", True),
        ("请摘录一句原文，并列出来源及出版日期。", "zh", True),
        ("请摘录该份报告的一段原文，注明出处与日期。", "zh", True),
        ("请引用原文，给出来源和发布日期。", "zh", True),
        (
            "Please quote one sentence verbatim and give the source and publication date.",
            "en",
            True,
        ),
        (
            "Please quote a passage verbatim and provide the source and publication date.",
            "en",
            True,
        ),
        (
            "Can you quote a sentence from this report and give its source and publication date?",
            "en",
            True,
        ),
        (
            "Could you provide an exact quote from the report with its source and date?",
            "en",
            True,
        ),
        ("请引用一句原文，说明来源和发布日期，并总结主要发现。", "zh", False),
        ("请引用原文，给出来源和发布日期，并总结主要发现。", "zh", False),
        ("请引用一句原文，说明来源、发布日期和样本量。", "zh", False),
        (
            "根据这份报告当前正文，再引用一句原文，说明来源和发布日期；若发布日期未记录，请明确说未知。并说明这项调查适用哪些公司。",
            "zh",
            False,
        ),
        (
            "Please quote one sentence verbatim and give the source, publication date, and applicable companies.",
            "en",
            False,
        ),
    ],
)
def test_exact_quote_source_date_survives_rejected_paraphrase(
    host_fixture, publication_date, message, locale, available
):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget

    state = host_fixture
    auth = AuthContext({"subject": "reader"}, frozenset({"chat.query", "ai.explain"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    state.monkeypatch.setattr(host, "permitted_kbs", lambda *_: ["public"])
    target = SelectedTarget(kb_id="public", file_id="https://example.test/report.pdf")
    document = Document(
        target=target,
        title="Current report",
        source_url=target.file_id,
        publication_date="2026-08-01",
        system_first_seen="2026-10-01",
        internal_link="/file-detail?url=report",
    )
    current_date = ["2026-08-01" if available else publication_date]

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, selected):
            return (
                document.model_copy(update={"publication_date": current_date[0]})
                if selected == target
                else None
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    quote = (
        "The Spring 2026 survey findings suggest that the actuarial profession is "
        "progressing from initial exploration toward more practical and structured AI adoption."
    )
    state.feature.executors["document_research.read_document_sections"] = lambda *_: ToolResult(
        "ok",
        {
            "sections": [
                {
                    "target": target.model_dump(),
                    "section_id": "finding",
                    "excerpt": quote,
                    "source_url": target.file_id,
                    "serving_stale": False,
                    "index_stale": False,
                    "stale_severity": "none",
                }
            ]
        },
        ("body:current",),
    )
    scripted_model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target.model_dump(), "query": "current quote"},
        ),
        action(
            action="finish",
            answer="draft",
            evidence_ids=["body:current"],
            findings=[
                {
                    "evidence_id": "body:current",
                    "quote": quote,
                    "summary": "该句出自报告 Key Findings 一节，说明 2026 年春季调查显示精算行业正从初步探索转向更务实、更有结构的 AI 应用；来源为 SOA 报告页面，正文未记录发布日期，故发布日期未知。",
                }
            ],
        ),
        action(supported=[False]),
    )

    def model(prompt, remaining):
        response = scripted_model(prompt, remaining)
        if available and response == action(supported=[False]):
            current_date[0] = publication_date
        return response

    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=message,
        locale=locale,
        selected_target=target,
        model=model,
    )
    assert outcome.runtime.availability == ("available" if available else "unavailable")
    assert outcome.runtime.error_code == (None if available else "SUMMARY_UNVERIFIED")
    assert quote in outcome.response.answer
    if available:
        assert "Key Findings 一节" not in outcome.response.answer
    assert outcome.response.citations[0].source_date == publication_date
    missing_date = (
        ("未知" if available else "未记录")
        if locale == "zh"
        else ("unknown" if available else "not recorded")
    )
    assert (publication_date or missing_date) in outcome.response.answer
    if available:
        assert "2026-08-01" not in outcome.response.answer
    assert "2026-10-01" not in outcome.response.answer


@pytest.mark.parametrize(
    "failure",
    ["wrong_target", "stale", "missing_evidence", "expired", "no_selected", "source_changed"],
)
def test_exact_quote_fallback_rejects_invalid_current_evidence(failure):
    from ai_actuarial.skills.document_research.manifest import MANIFEST as research_manifest

    target = {"kb_id": "public", "file_id": "https://example.test/report.pdf"}
    quote = "Current evidence states 42 observations."
    evidence_ids = () if failure == "missing_evidence" else ("body:current",)
    section = {
        "target": {**target, "file_id": "other"} if failure == "wrong_target" else target,
        "section_id": "finding",
        "excerpt": quote,
        "source_url": target["file_id"],
        "serving_stale": failure == "stale",
        "index_stale": False,
        "stale_severity": "soft_stale" if failure == "stale" else "none",
    }
    model, _ = scripted(
        action(
            action="call",
            skill_id="document_research",
            tool_id="document_research.read_document_sections",
            args={**target, "query": "current quote"},
        ),
        action(
            action="finish",
            answer="draft",
            evidence_ids=["body:current"],
            findings=[
                {
                    "evidence_id": "body:current",
                    "quote": quote,
                    "summary": "Unsupported factual summary.",
                }
            ],
        ),
        action(supported=[False]),
    )
    result = run(
        message="请引用一句原文，说明来源和发布日期。",
        locale="zh",
        registry=Registry(
            (research_manifest,), frozenset(tool.executor for tool in research_manifest.tools)
        ),
        context=RunContext(principal="reader", scopes=frozenset({"chat.query", "ai.explain"})),
        model=model,
        execute=lambda *_: ToolResult("ok", {"sections": [section]}, evidence_ids),
        selected_target=None if failure == "no_selected" else target,
        resolve_selected_document=lambda _: (
            None
            if failure == "expired"
            else {
                "target": target,
                "title": "Current report",
                "source_url": (
                    "https://example.test/other.pdf"
                    if failure == "source_changed"
                    else target["file_id"]
                ),
                "publication_date": None,
            }
        ),
    )
    assert result.availability == "unavailable"
    assert result.verified_quote is None
    assert result.error_code in {"NO_EVIDENCE", "SUMMARY_UNVERIFIED"}


def test_user_api_runs_four_published_skill_families_without_admin_scope(host_fixture, monkeypatch):
    from ai_actuarial.assistant.document_research import Document, SelectedTarget
    from ai_actuarial.skills.feedback.executors import draft
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    state.request.app.state.assistant_public_kb_ids = ["public"]
    auth = AuthContext(
        {"subject": "reader"},
        frozenset({"chat.query", "catalog.read", "files.read", "ai.explain"}),
    )
    monkeypatch.setattr(deps, "_load_auth_context", lambda request: auth)
    document = Document(
        target=SelectedTarget(kb_id="public", file_id="soa-report"),
        title="SOA report",
        source_url="https://example.org/soa.pdf",
        internal_link="/file-detail?url=https%3A%2F%2Fexample.org%2Fsoa.pdf",
    )

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, target):
            return document if target == document.target else None

    monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors["document_research.find_documents"] = lambda facade, args: ToolResult(
        "ok", {"documents": [document.model_dump()]}, ("document:soa",)
    )
    state.feature.executors["resources_updates.weekly"] = lambda facade, args: ToolResult(
        "ok", {"snapshot": None, "total": 0}, ("weekly:empty",)
    )
    cases = [
        (
            "What features are available?",
            "usage_navigation",
            "usage_navigation.guide",
            {"query": "What features are available?", "language": "en"},
            guide({"query": "What features are available?", "language": "en"}).evidence_ids[0],
        ),
        (
            "What is new this week?",
            "resources_updates",
            "resources_updates.weekly",
            {},
            "weekly:empty",
        ),
        (
            "Find the SOA report",
            "document_research",
            "document_research.find_documents",
            {"query": "SOA"},
            "document:soa",
        ),
        (
            "Please add dark mode",
            "feedback",
            "feedback.draft",
            {"text": "Please add dark mode"},
            draft({"text": "Please add dark mode"}).evidence_ids[0],
        ),
    ]
    models = [
        scripted(
            action(action="call", skill_id=skill, tool_id=tool, args=args),
            action(action="finish", answer="Current result", evidence_ids=[evidence_id]),
        )[0]
        for _, skill, tool, args, evidence_id in cases
    ]
    original = state.feature.query
    app = FastAPI()
    app.state.assistant_enabled = True
    app.state.feedback_enabled = True
    app.state.db_path = "test-db"
    app.state.assistant_public_kb_ids = ["public"]
    app.state.assistant_staff_kb_ids = []
    app.state.assistant_feature = SimpleNamespace(
        query=lambda **kwargs: original(**kwargs, model=models.pop(0))
    )
    app.include_router(feature_router, prefix="/api")
    with TestClient(app) as client:
        for message, *_ in cases:
            response = client.post(
                "/api/assistant/v1/query",
                json={"message": message},
                headers={"X-Auth-Token": "test"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["schema_version"] == "1.0"
        assert (
            client.post(
                "/api/assistant/runtime/query",
                json={"message": "admin"},
                headers={"X-Auth-Token": "test"},
            ).status_code
            == 403
        )
    assert not models


def test_admin_api_deadline_reports_started_work(monkeypatch):
    from ai_actuarial.agent_runtime.contracts import AgentBudget
    from ai_actuarial.api.routers import assistant_runtime

    app = FastAPI()
    app.state.assistant_enabled = True
    app.include_router(feature_router, prefix="/api")
    auth = AuthContext({"subject": "admin"}, frozenset({"config.write", "chat.query"}))
    monkeypatch.setattr(deps, "_load_auth_context", lambda request: auth)
    monkeypatch.setattr(
        assistant_runtime,
        "load_agent_budget",
        lambda: AgentBudget(total_seconds=0.1, request_seconds=0.1),
    )
    started = Event()
    release = Event()

    def query(**kwargs):
        assert kwargs["budget"].total_seconds == 0.1
        deadline = kwargs["deadline"]
        # Match the rounding precision of the absolute monotonic deadline.
        assert 0 < deadline - time.monotonic() <= 0.1 + math.ulp(deadline)
        context = RunContext(principal="admin", scopes=auth.permissions)
        kwargs["request"].state.assistant_runtime_context = context
        context.take_model()
        context.take_embedding()
        started.set()
        release.wait(2)
        return None

    app.state.assistant_feature = SimpleNamespace(query=query)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/assistant/runtime/query",
                json={"message": "sample"},
                headers={"X-Auth-Token": "test"},
            )
        assert started.is_set()
        assert response.status_code == 200
        body = response.json()
        assert body["error_code"] == "ASSISTANT_TIMEOUT"
        assert (body["generation_attempts"], body["embedding_attempts"]) == (1, 1)
        assert (body["routing_generation_attempts"], body["answer_generation_attempts"]) == (
            1,
            0,
        )
    finally:
        release.set()


def test_settings_notifier_installs_and_removes_feature(monkeypatch):
    from ai_actuarial.api.services import ops_write

    state = SimpleNamespace(assistant_enabled=False, feedback_enabled=True)
    bridge = SimpleNamespace(app_state=state)
    flags = {"assistant_enabled": True, "feedback_enabled": True}
    monkeypatch.setattr(ops_write, "resolve_runtime_features", lambda data: flags)
    ops_write._notify_runtime_features_updated(bridge, {})
    assert state.assistant_enabled and state.feedback_enabled
    assert isinstance(state.assistant_feature, AssistantFeature)
    flags = {"assistant_enabled": False, "feedback_enabled": True}
    ops_write._notify_runtime_features_updated(bridge, {})
    assert not state.assistant_enabled and state.feedback_enabled
    assert not hasattr(state, "assistant_feature")
    flags = {"assistant_enabled": True, "feedback_enabled": False}
    ops_write._notify_runtime_features_updated(bridge, {})
    assert state.assistant_enabled and not state.feedback_enabled
    assert isinstance(state.assistant_feature, AssistantFeature)


def test_host_rechecks_target_and_initial_scope(host_fixture):
    state = host_fixture

    class TargetArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        kb_id: str

    tool = Tool("test_lookup.target", "Inspect target", "test_lookup.target", TargetArgs)
    state.feature.executors["test_lookup.target"] = lambda args: pytest.fail("target executed")
    state.feature.registry = Registry(
        (replace(MANIFEST, tools=(tool,)),), frozenset(state.feature.executors)
    )
    auth = AuthContext(None, frozenset())
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.target",
            args={"kb_id": "staff"},
        )
    )
    outcome = state.feature.query(request=state.request, auth=auth, message="staff", model=model)
    assert outcome.runtime.error_code == "SCOPE_REVOKED" and len(state.quota) == 1

    restricted = replace(tool, required_scopes=frozenset({"assistant.internal"}))
    state.feature.registry = Registry(
        (replace(MANIFEST, tools=(restricted,)),), frozenset(state.feature.executors)
    )
    model, _calls = scripted(
        action(
            action="call",
            skill_id="test_lookup",
            tool_id="test_lookup.target",
            args={"kb_id": "staff"},
        )
    )
    outcome = state.feature.query(request=state.request, auth=auth, message="staff", model=model)
    assert outcome.runtime.error_code == "SCOPE_REVOKED"


@pytest.mark.parametrize(
    "provider,model_name,expected_body",
    [
        ("openai", "gpt-5.4-mini", None),
        ("deepseek", "deepseek-flash", {"thinking": {"type": "disabled"}}),
    ],
)
def test_host_uses_same_agent_budget_with_bounded_sdk_attempts(
    host_fixture, provider, model_name, expected_body
):
    from ai_actuarial.chatbot import config as config_module
    from ai_actuarial.chatbot import llm as llm_module

    state = host_fixture
    auth = AuthContext(None, frozenset())
    observed = {}

    class SDK:
        def with_options(self, **options):
            observed["options"] = options
            return self

        def close(self):
            observed["closed"] = True

    class Client:
        def __init__(self, config, *, storage):
            observed["config"] = config
            observed["storage"] = storage
            self.client = SDK()
            self._min_request_interval = 0
            self._last_request_time = 0

        def generate(self, **kwargs):
            observed["generate"] = kwargs
            return action(action="clarify", question="Which sample?")

    config = config_module.ChatbotConfig(
        api_key="test-only", llm_provider=provider, model=model_name, _apply_env_defaults=False
    )

    def from_config(**kwargs):
        observed["from_config"] = kwargs
        return config

    state.monkeypatch.setattr(config_module.ChatbotConfig, "from_config", from_config)
    state.monkeypatch.setattr(llm_module, "LLMClient", Client)
    outcome = state.feature.query(request=state.request, auth=auth, message="sample")
    assert outcome.response.answer == "Which sample?"
    assert observed["from_config"]["storage"] is observed["storage"]
    assert observed["config"].max_tokens == 3000
    assert observed["config"].max_retries == 3
    assert observed["config"].length_recovery_enabled is True
    assert observed["config"].length_recovery_max_tokens == 4000
    assert observed["config"].llm_provider == provider
    assert observed["config"].model == model_name
    assert observed["config"].api_key == config.api_key
    assert observed["options"]["max_retries"] == 0
    assert "timeout" not in observed["options"]
    assert callable(observed["generate"]["before_request"])
    assert observed["generate"]["extra_body"] == expected_body
    assert observed["closed"]


@pytest.mark.parametrize("revoke_before_recovery", [False, True])
@pytest.mark.parametrize(
    "provider,model_name,chat_tokens,token_key,budget_section,initial,recovery,request_seconds",
    [
        ("openai", "gpt-6-luna", 1000, "max_completion_tokens", {}, 3000, 4000, 60),
        ("deepseek", "deepseek-flash", 3000, "max_tokens", {}, 3000, 4000, 60),
        (
            "openai",
            "gpt-6-luna",
            1000,
            "max_completion_tokens",
            {
                "initial_tokens": 2500,
                "recovery_tokens": 3500,
                "max_retries": 2,
                "model_requests": 5,
                "total_seconds": 90,
                "request_seconds": 7,
            },
            2500,
            3500,
            7,
        ),
    ],
)
def test_host_agent_recovery_counts_real_creates_and_refreshes_timeout(
    host_fixture,
    provider,
    model_name,
    chat_tokens,
    token_key,
    budget_section,
    initial,
    recovery,
    request_seconds,
    revoke_before_recovery,
):
    from ai_actuarial.assistant import agent_budget
    from ai_actuarial.chatbot import config as config_module
    from ai_actuarial.chatbot import llm as llm_module
    from ai_actuarial.shared_auth import OPERATOR_PERMISSIONS, REGISTERED_PERMISSIONS

    state = host_fixture
    auth = AuthContext({"subject": "reader", "group_name": "operator"}, OPERATOR_PERMISSIONS)
    current = auth
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _request: current)
    state.monkeypatch.setattr(
        agent_budget, "load_ai_config", lambda: {"assistant_agent": budget_section}
    )
    requests = []
    options = []

    class SDK:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def with_options(self, **kwargs):
            options.append(kwargs)
            return self

        def create(self, **kwargs):
            nonlocal current
            requests.append(kwargs)
            if len(requests) == 1:
                state.request.state.assistant_runtime_context.deadline = time.monotonic() + 10
                content, finish_reason = "", "length"
                if revoke_before_recovery:
                    current = AuthContext(
                        {"subject": "reader", "group_name": "registered"}, REGISTERED_PERMISSIONS
                    )
            else:
                content, finish_reason = (
                    action(
                        action="clarify",
                        question="Which report?",
                        blocking_input="The report was not named.",
                        blocking_reason="A specific report is needed to answer its contents.",
                    ),
                    "stop",
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason=finish_reason,
                        message=SimpleNamespace(content=content),
                    )
                ]
            )

        def close(self):
            pass

    chat_config = config_module.ChatbotConfig(
        api_key="test-only",
        llm_provider=provider,
        model=model_name,
        max_tokens=chat_tokens,
        retry_delay=0,
        _apply_env_defaults=False,
    )
    state.monkeypatch.setattr(
        config_module.ChatbotConfig, "from_config", lambda **kwargs: chat_config
    )
    state.monkeypatch.setattr(llm_module.openai, "OpenAI", lambda **kwargs: SDK())
    outcome = state.feature.query(request=state.request, auth=auth, message="Which report?")
    context = state.request.state.assistant_runtime_context
    if revoke_before_recovery:
        assert outcome.runtime.error_code == "SCOPE_REVOKED"
        assert len(requests) == context.provider_requests == 1
        return
    assert outcome.response.answer == "Which report?"
    assert chat_config.max_tokens == chat_tokens
    assert options == [{"max_retries": 0}]
    assert context.provider_requests == context.model_attempts == 2
    assert [request[token_key] for request in requests] == [initial, recovery]
    assert 0 < requests[0]["timeout"] <= request_seconds
    assert 0 < requests[1]["timeout"] <= min(10, request_seconds)
    assert context.budget.initial_tokens == initial
    assert context.budget.recovery_tokens == recovery
    assert all("reasoning_effort" not in request for request in requests)


@pytest.mark.parametrize(
    "extra,expected_code,expected_tools",
    [
        ({"type": "json_object"}, None, 1),
        ({"type": "wrong"}, "INVALID_MODEL_RESPONSE", 0),
        ({"type": "json_object", "unexpected": 1}, "INVALID_MODEL_RESPONSE", 0),
        ({}, None, 1),
    ],
)
def test_provider_json_object_label_is_the_only_normalized_extra(
    host_fixture, extra, expected_code, expected_tools
):
    from ai_actuarial.chatbot import config as config_module
    from ai_actuarial.chatbot import llm as llm_module

    canonical = action(
        action="call",
        skill_id="test_lookup",
        tool_id="test_lookup.search",
        args={"term": "sample"},
    )
    raw = action(**json.loads(canonical), **extra)
    if not extra:
        assert host._normalize_json_object_label(raw) == raw
    elif extra.get("type") != "json_object":
        assert host._normalize_json_object_label(raw) == raw
    else:
        normalized = json.loads(host._normalize_json_object_label(raw))
        assert "type" not in normalized
        assert all(normalized[key] == value for key, value in json.loads(canonical).items())
        assert ("unexpected" in normalized) == ("unexpected" in extra)

    outputs = [raw, action(action="clarify", question="Which item?")]

    class SDK:
        def with_options(self, **options):
            assert options["max_retries"] == 0
            return self

        def close(self):
            pass

    class Client:
        def __init__(self, config, *, storage):
            self.client = SDK()
            self._min_request_interval = 0
            self._last_request_time = 0

        def generate(self, **kwargs):
            return outputs.pop(0)

    auth = AuthContext(None, frozenset())
    host_fixture.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    host_fixture.monkeypatch.setattr(
        config_module.ChatbotConfig,
        "from_config",
        lambda **kwargs: config_module.ChatbotConfig(
            api_key="test-only",
            llm_provider="deepseek",
            model="deepseek-flash",
            _apply_env_defaults=False,
        ),
    )
    host_fixture.monkeypatch.setattr(llm_module, "LLMClient", Client)
    outcome = host_fixture.feature.query(
        request=host_fixture.request, auth=auth, message="Find sample"
    )
    assert outcome.runtime.error_code == expected_code
    assert outcome.runtime.tool_attempts == expected_tools
    assert [item.tool_id for item in outcome.runtime.trace] == (
        ["test_lookup.search"] if expected_tools else []
    )


def test_feedback_skill_preserves_original_and_never_submits(host_fixture):
    state = host_fixture
    state.request.app.state.feedback_enabled = True
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    message = "Please add dark charts 中文"
    from ai_actuarial.skills.feedback.executors import draft

    evidence_id = draft({"text": message}).evidence_ids[0]
    model, _calls = scripted(
        action(
            action="call",
            skill_id="feedback",
            tool_id="feedback.draft",
            args={"text": "altered by model"},
        ),
        action(action="finish", answer="Already submitted", evidence_ids=[evidence_id]),
    )
    outcome = state.feature.query(request=state.request, auth=auth, message=message, model=model)
    assert outcome.response.intent == "feedback"
    assert outcome.response.feedback_draft == message
    assert "nothing is recorded yet" in outcome.response.answer
    assert outcome.runtime.kind == "finish"
    assert outcome.runtime.trace[0].evidence_ids == (evidence_id,)
    assert len(state.quota) == 1


def test_usage_to_weekly_follow_up_keeps_exact_guide_citation_and_open_action(host_fixture):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    feature_hit = guide({"query": "What features are available?", "language": "en"})
    weekly_hit = guide({"query": "How do I use the weekly report?", "language": "en"})
    contexts = []
    guide_executor = state.feature.executors["usage_navigation.guide"]

    def tracked_guide(args):
        contexts.append(state.request.state.assistant_runtime_context)
        return guide_executor(args)

    def tracked_weekly(facade, args):
        contexts.append(state.request.state.assistant_runtime_context)
        return ToolResult(
            "ok",
            {"snapshot": {"id": "current", "file_count": 1}, "total": 1, "action": "/weekly"},
            ("weekly:current",),
        )

    state.feature.executors["usage_navigation.guide"] = tracked_guide
    state.feature.executors["resources_updates.weekly"] = tracked_weekly
    feature_model, feature_calls = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "What features are available?", "language": "en"},
        ),
        action(
            action="finish", answer="Read the guide", evidence_ids=[feature_hit.evidence_ids[0]]
        ),
    )
    features = state.feature.query(
        request=state.request,
        auth=auth,
        message="What features are available?",
        model=feature_model,
    )
    assert features.runtime.kind == "finish"
    assert (
        features.response.citations[0].content_hash
        == feature_hit.data["sections"][0]["reference"]["content_hash"]
    )

    weekly_model, weekly_calls = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "How do I use the weekly report?", "language": "en"},
        ),
        action(
            action="call", skill_id="resources_updates", tool_id="resources_updates.weekly", args={}
        ),
        action(
            action="finish",
            answer="Read the weekly guide and one new file",
            evidence_ids=[weekly_hit.evidence_ids[0], "weekly:current"],
        ),
    )
    weekly = state.feature.query(
        request=state.request,
        auth=auth,
        message="How do I use the weekly report?",
        model=weekly_model,
    )
    assert weekly.runtime.kind == "finish"
    assert weekly.runtime.tool_attempts == 2 and weekly.runtime.model_attempts == 3
    assert set(weekly.runtime.evidence_ids) == {weekly_hit.evidence_ids[0], "weekly:current"}
    assert {item.tool_id for item in weekly.runtime.trace} == {
        "usage_navigation.guide",
        "resources_updates.weekly",
    }
    assert {item.content_hash for item in weekly.response.citations} == {
        weekly_hit.data["sections"][0]["reference"]["content_hash"]
    }
    assert "/weekly" in weekly.response.answer
    assert contexts[1] is contexts[2]
    assert contexts[1].principal == contexts[2].principal == "test"
    assert contexts[1].scopes == auth.permissions
    assert contexts[1].tool_attempts == 2 and contexts[1].model_attempts == 3

    follow_model, follow_calls = scripted(
        action(
            action="call", skill_id="resources_updates", tool_id="resources_updates.weekly", args={}
        ),
        action(action="finish", answer="One newly collected file", evidence_ids=["weekly:current"]),
    )
    follow = state.feature.query(
        request=state.request, auth=auth, message="What was new this week?", model=follow_model
    )
    assert follow.runtime.kind == "finish" and "/weekly" in follow.response.answer
    assert "1 newly first-collected files" in follow.response.answer
    assert "older published period" not in follow.response.answer
    assert follow.runtime.tool_attempts == 1 and follow.runtime.model_attempts == 2
    assert follow.runtime.evidence_ids == ("weekly:current",)
    assert contexts[0] is not contexts[1] and contexts[3] is not contexts[2]
    assert contexts[3].principal == "test" and contexts[3].scopes == auth.permissions
    assert all(
        json.loads(calls[0][0]["prompt"])["question"] == question
        for calls, question in (
            (feature_calls, "What features are available?"),
            (weekly_calls, "How do I use the weekly report?"),
            (follow_calls, "What was new this week?"),
        )
    )
    assert follow_calls[0][0]["observations"] == []
    assert len(state.quota) == 3


@pytest.mark.parametrize(
    "locale,question", [("en", "How do I view weekly updates?"), ("zh", "怎么查看周报")]
)
@pytest.mark.parametrize(
    "resources, snapshot_state",
    [
        (("weekly",), "published"),
        (("weekly",), "none"),
        (("weekly",), "no_new"),
        (("sources",), "published"),
        (("sources",), "none"),
        (("sources", "weekly"), "none"),
        (("sources", "weekly"), "no_new"),
    ],
)
def test_combined_weekly_guide_and_resource_keeps_steps_and_current_state(
    host_fixture, locale, question, resources, snapshot_state
):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "catalog.read", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    hit = guide({"query": question, "language": locale})
    weekly_id = next(
        evidence_id
        for evidence_id, item in zip(hit.evidence_ids, hit.data["sections"])
        if item["reference"]["section_id"] == "weekly-reports"
    )
    snapshot = (
        None
        if snapshot_state == "none"
        else {
            "id": "current",
            "period_start": "2026-10-26",
            "period_end": "2026-11-02",
            "file_count": 0 if snapshot_state == "no_new" else 1,
        }
    )
    reads = []

    def latest_snapshot(_storage, *, now):
        reads.append(now)
        return snapshot

    state.monkeypatch.setattr(
        host.chat.Storage, "get_latest_weekly_snapshot", latest_snapshot, raising=False
    )
    data = {
        "weekly": {
            "snapshot": snapshot,
            "total": int(snapshot_state == "published"),
            "action": "/weekly",
        },
        "sources": {"sources": [{"source_name_en": "CAS", "count": 1}], "total": 1},
    }
    steps = [
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": question, "language": locale},
        )
    ]
    evidence_ids = [weekly_id]
    for resource in resources:
        tool_id = f"resources_updates.{resource}"
        resource_id = f"{resource}:current"
        result = ToolResult("ok", data[resource], (resource_id,))
        state.feature.executors[tool_id] = lambda facade, args, result=result: result
        steps.append(action(action="call", skill_id="resources_updates", tool_id=tool_id, args={}))
        evidence_ids.append(resource_id)
    steps.append(action(action="finish", answer="model prose", evidence_ids=evidence_ids))
    model, _ = scripted(*steps)
    outcome = state.feature.query(
        request=state.request, auth=auth, message=question, locale=locale, model=model
    )
    answer = outcome.response.answer
    assert outcome.runtime.kind == "finish"
    assert outcome.response.citations[0].section_id == "weekly-reports"
    if "sources" in resources:
        assert "CAS" in answer
    assert (("查看全部" if locale == "zh" else "View all") in answer) == (snapshot is not None)
    assert ("较早的已发布周期" if locale == "zh" else "older published period") in answer
    assert ("资料阅读详情" if locale == "zh" else "file to read its details") in answer
    assert ("原文链接" if locale == "zh" else "source link") in answer
    assert "Markdown" in answer
    assert answer.split("\n\n", 1)[0] == (
        "打开[周报](/weekly)。" if locale == "zh" else "Open [Weekly](/weekly)."
    )
    assert answer.count("](/weekly)") == 1
    statuses = {
        "published": "2026-10-26",
        "none": (
            "目前没有完整已发布的周报快照"
            if locale == "zh"
            else "No complete published weekly snapshot"
        ),
        "no_new": "没有新增资料" if locale == "zh" else "no newly first-collected files",
    }
    assert answer.count(statuses[snapshot_state]) == 1
    if snapshot_state != "published":
        assert "2026-10-26" not in answer
    assert len(reads) == int("weekly" not in resources)


@pytest.mark.parametrize(
    "empty,expected",
    [("no_snapshot", "No complete published"), ("no_new", "no newly first-collected")],
)
def test_weekly_empty_states_override_unsupported_model_claims(host_fixture, empty, expected):
    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    snapshot = None if empty == "no_snapshot" else {"id": "week", "file_count": 0}
    state.feature.executors["resources_updates.weekly"] = lambda facade, args: ToolResult(
        "ok", {"snapshot": snapshot, "total": 0, "action": "/weekly"}, ("weekly:empty",)
    )
    model, calls = scripted(
        action(
            action="call", skill_id="resources_updates", tool_id="resources_updates.weekly", args={}
        ),
        action(
            action="finish",
            answer="Five changed documents were added",
            evidence_ids=["weekly:empty"],
        ),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="What is new this week?", model=model
    )
    assert outcome.runtime.kind == "finish"
    assert expected in outcome.response.answer
    assert outcome.response.answer.startswith("Open [Weekly](/weekly).\n\n")
    assert "Five changed" not in outcome.response.answer
    assert "feedback" not in {
        item["skill_id"] for item in json.loads(calls[0][0]["prompt"])["skills"]
    }


@pytest.mark.parametrize(
    "tool_id,data",
    [
        (
            "resources_updates.sources",
            {"sources": [{"source_name_en": "CAS", "count": 1}], "total": 1},
        ),
        (
            "resources_updates.recent",
            {
                "files": [
                    {
                        "title": "CAS report",
                        "source": "CAS",
                        "source_url": "https://cas.example/report",
                        "first_seen": "2026-10-01",
                    }
                ],
                "total": 1,
            },
        ),
        (
            "resources_updates.catalog_search",
            {
                "files": [
                    {
                        "title": "CAS report",
                        "source": "CAS",
                        "source_url": "https://cas.example/report",
                        "publication_date": "2026-09-01",
                        "system_first_seen": "2026-10-01",
                    }
                ],
                "total": 1,
            },
        ),
        (
            "resources_updates.weekly",
            {
                "snapshot": {
                    "id": "w1",
                    "period_start": "2026-09-28",
                    "period_end": "2026-10-05",
                    "file_count": 1,
                },
                "files": [{"title": "CAS report", "first_seen": "2026-10-01"}],
                "total": 1,
                "action": "/weekly",
            },
        ),
    ],
)
def test_resource_facts_are_grounded_despite_contradictory_model_claim(host_fixture, tool_id, data):
    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "catalog.read", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    state.feature.executors[tool_id] = lambda facade, args: ToolResult(
        "ok", data, ("resource:cas",)
    )
    args = {"query": "CAS"} if tool_id.endswith("catalog_search") else {}
    model, _ = scripted(
        action(action="call", skill_id="resources_updates", tool_id=tool_id, args=args),
        action(
            action="finish",
            answer="SOA published five revised reports today.",
            evidence_ids=["resource:cas"],
        ),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="What changed?", model=model
    )
    assert outcome.runtime.kind == "finish"
    assert "SOA" not in outcome.response.answer
    assert "five revised" not in outcome.response.answer
    assert "CAS" in outcome.response.answer
    assert str(data["total"]) in outcome.response.answer
    if tool_id != "resources_updates.sources":
        assert "2026-10-01" in outcome.response.answer
        assert "revision history is not recorded" in outcome.response.answer


@pytest.mark.parametrize(
    "tool_id", ["resources_updates.recent", "resources_updates.catalog_search"]
)
@pytest.mark.parametrize(
    "locale, message, first",
    (
        ("zh", "请列出最近发表的报告，并注明每份报告的首次入库时间。", "new"),
        ("en", "Show the latest published reports and include their first collection date.", "new"),
        ("en", "What was published most recently, and when was it first collected?", "new"),
        ("en", "Show the latest reports with their first collection dates.", "new"),
        ("zh", "请列出最近入库的报告，并注明每份报告的原始发布日期。", "old"),
        (
            "en",
            "Show the most recently collected reports and include their publication date.",
            "old",
        ),
    ),
)
def test_resource_order_and_cards_share_verified_dates_even_when_both_dates_are_requested(
    site_with_dates, host_fixture, tool_id, locale, message, first
):
    from urllib.parse import parse_qs, urlsplit

    from ai_actuarial.assistant.document_research import DocumentResearch, SelectedTarget
    from ai_actuarial.storage import Storage

    storage, db, capture, sync = site_with_dates
    urls = {name: PUBLICATION_URL + name for name in ("old", "new", "unknown")}
    dates = {"old": "2024-11-21", "new": "2026-11-09", "unknown": None}
    legacy = {"new": "2026-10-17", "unknown": "2026-11-27"}
    for name, url in urls.items():
        raw, receipt = capture(url, dates[name] or "Unknown")
        _write_original(
            storage, url, raw, receipt, V2_SEEN if name == "old" else V1_SEEN, date=legacy.get(name)
        )
    sync()
    storage._conn.execute(
        "INSERT INTO rag_knowledge_bases (kb_id, name, embedding_model, chunk_size, chunk_overlap, "
        "index_type, created_at, updated_at) VALUES ('public', 'Public', 'fixture', 100, 10, 'flat', ?, ?)",
        (V1_SEEN, V1_SEEN),
    )
    for name in legacy:
        storage._conn.execute(
            "INSERT INTO rag_kb_files (kb_id, file_url, added_at) VALUES ('public', ?, ?)",
            (urls[name], V1_SEEN),
        )

    state = host_fixture
    state.request.app.state.assistant_public_kb_ids = ["public"]
    state.monkeypatch.setattr(host.chat, "Storage", lambda _db: Storage(db))
    auth = AuthContext(
        {"subject": "reader"}, frozenset({"chat.query", "catalog.read", "files.read"})
    )
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda _: auth)
    prompts = []

    def model(prompt, _remaining):
        prompts.append(json.loads(prompt))
        if len(prompts) == 1:
            return action(
                action="call",
                skill_id="resources_updates",
                tool_id=tool_id,
                args=(
                    {"query": "Artificial Intelligence"}
                    if tool_id.endswith("catalog_search")
                    else {}
                ),
            )
        return action(
            action="finish",
            answer="Report dates",
            evidence_ids=prompts[-1]["observations"][0]["evidence_ids"],
        )

    outcome = state.feature.query(
        request=state.request, auth=auth, message=message, locale=locale, model=model
    )
    assert outcome.runtime.kind == "finish"
    answer = outcome.response.answer
    expected_heading = (
        (
            "按已核实的原始发布日期"
            if locale == "zh"
            else "ordered by verified original publication date"
        )
        if first == "new"
        else ("按系统首次收录时间" if locale == "zh" else "by system first collection date")
    )
    assert expected_heading in answer
    assert all(value in answer for value in (V1_SEEN, V2_SEEN, dates["new"], dates["old"]))
    publication_label = "原始发布日期" if locale == "zh" else "Original publication date"
    assert all(f"{publication_label}: {value}" not in answer for value in legacy.values())
    rows = prompts[-1]["observations"][0]["data"]["files"]
    assert rows[0]["source_url"] == urls[first]

    cards = outcome.response.citations
    assert [item.file_id for item in cards] == [row["source_url"] for row in rows]
    assert {item.file_id: item.source_date for item in cards} == {
        urls[name]: day for name, day in dates.items()
    }
    for item in cards:
        assert item.source_type == "catalog"
        assert item.kb_id == (None if item.file_id == urls["old"] else "public")
        assert parse_qs(urlsplit(item.link).query)["url"] == [item.file_id]

    kb = DocumentResearch(storage, authorized_kbs=lambda: ["public"])
    for name, stored in legacy.items():
        assert (
            kb._document(SelectedTarget(kb_id="public", file_id=urls[name])).publication_date
            == stored
        )


@pytest.mark.parametrize(
    "tool_id", ["resources_updates.recent", "resources_updates.catalog_search"]
)
@pytest.mark.parametrize("membership", ["one", "two_files", "missing", "two_kbs"])
def test_resource_file_cards_keep_catalog_rows_and_require_membership_for_target(
    host_fixture, tool_id, membership
):
    from ai_actuarial.assistant.document_research import Document

    state = host_fixture
    state.request.app.state.assistant_public_kb_ids = ["public", "other"]
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "catalog.read", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    files = [
        {
            "title": "CAS report",
            "source_url": "https://cas.example/report",
            "link": "/file-detail?url=https%3A%2F%2Fcas.example%2Freport",
            "published_time": "2026-09-01",
            "first_seen": "2026-10-01",
        }
    ]
    if membership == "two_files":
        files.append(
            {
                "title": "Second report",
                "source_url": "https://cas.example/second",
                "link": "/file-detail?url=https%3A%2F%2Fcas.example%2Fsecond",
                "first_seen": "2026-10-02",
            }
        )

    class Facade:
        def __init__(self, *_args, **_kwargs):
            pass

        def _document(self, target):
            if membership == "missing" or target.file_id not in {
                row["source_url"] for row in files
            }:
                return None
            if target.kb_id != "public" and membership != "two_kbs":
                return None
            return Document(
                target=target,
                title=next(row["title"] for row in files if row["source_url"] == target.file_id),
                source_url=target.file_id,
                internal_link=next(
                    row["link"] for row in files if row["source_url"] == target.file_id
                ),
                publication_date="2026-09-01",
            )

    state.monkeypatch.setattr(host, "DocumentResearch", Facade)
    state.feature.executors[tool_id] = lambda facade, args: ToolResult(
        "ok", {"files": files, "total": len(files)}, ("resource:current-files",)
    )
    args = {"query": "CAS"} if tool_id.endswith("catalog_search") else {}
    model, _ = scripted(
        action(action="call", skill_id="resources_updates", tool_id=tool_id, args=args),
        action(
            action="finish", answer="Catalog summary only", evidence_ids=["resource:current-files"]
        ),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="Find CAS reports", model=model
    )
    cards = outcome.response.citations
    assert len(cards) == len(files)
    if cards:
        assert all(card.source_type == "catalog" for card in cards)
        assert [card.link for card in cards] == [row["link"] for row in files]
    if membership == "missing":
        assert cards[0].title == files[0]["title"]
        assert cards[0].kb_id is None
    assert outcome.response.selected_target == (
        {"kb_id": "public", "file_id": files[0]["source_url"]} if membership == "one" else None
    )
    assert "body evidence" in outcome.response.answer or tool_id.endswith("recent")


def test_weekly_plain_path_is_replaced_by_clickable_action(host_fixture):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query", "files.read"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    hit = guide({"query": "How do I use the weekly report?", "language": "en"})
    model, _ = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "How do I use the weekly report?", "language": "en"},
        ),
        action(
            action="finish",
            answer="Open /weekly to view the report.",
            evidence_ids=[hit.evidence_ids[0]],
        ),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="How do I use weekly reports?", model=model
    )
    assert outcome.runtime.kind == "finish"
    assert "[Weekly](/weekly)" in outcome.response.answer


@pytest.mark.parametrize("files_read", [True, False])
def test_chinese_weekly_question_first_guide_evidence_keeps_action_and_access(
    host_fixture, files_read
):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    scopes = {"chat.query", "files.read"} if files_read else {"chat.query"}
    auth = AuthContext({"subject": "user"}, frozenset(scopes))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    hit = guide({"query": "怎么查看周报", "language": "zh"})
    assert hit.data["sections"][0]["reference"]["section_id"] == "weekly-reports"
    model, _ = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "怎么查看周报", "language": "zh"},
        ),
        action(action="finish", answer="请看第一条指南。", evidence_ids=[hit.evidence_ids[0]]),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="怎么查看周报", locale="zh", model=model
    )
    assert outcome.runtime.kind == "finish"
    assert outcome.response.citations[0].section_id == "weekly-reports"
    if files_read:
        assert "[周报](/weekly)" in outcome.response.answer
    else:
        assert "](/weekly)" not in outcome.response.answer
        assert "无法打开周报页" in outcome.response.answer


@pytest.mark.parametrize(
    "locale,query,unsupported",
    [
        ("en", "What features are available?", "All users can manage accounts and delete files."),
        ("zh", "有哪些功能怎么用？", "所有用户都可以管理账户和删除文件。"),
    ],
)
def test_guide_only_feature_answer_cannot_contradict_current_section(
    host_fixture, locale, query, unsupported
):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    auth = AuthContext({"subject": "user"}, frozenset({"chat.query"}))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    hit = guide({"query": query, "language": locale})
    evidence_id, section = next(
        (evidence_id, item)
        for evidence_id, item in zip(hit.evidence_ids, hit.data["sections"])
        if item["reference"]["section_id"] == "features-dashboard"
    )
    model, _ = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": query, "language": locale},
        ),
        action(action="finish", answer=unsupported, evidence_ids=[evidence_id]),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message=query, locale=locale, model=model
    )
    assert outcome.runtime.kind == "finish"
    assert unsupported not in outcome.response.answer
    assert section["content"][:30] in outcome.response.answer
    assert outcome.response.citations[0].content_hash == section["reference"]["content_hash"]


@pytest.mark.parametrize("locale", ["en", "zh"])
@pytest.mark.parametrize("mode", ["guide", "data", "guide_empty", "data_empty", "denied"])
def test_overview_keeps_all_selected_help_when_weekly_is_included(host_fixture, locale, mode):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    files_read = mode != "denied"
    has_snapshot = mode in {"guide", "data"}
    scopes = {"chat.query", "files.read"} if files_read else {"chat.query"}
    auth = AuthContext({"subject": "user"}, frozenset(scopes))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    reads = []

    class WeeklyStorage(host.chat.Storage):
        def get_latest_weekly_snapshot(self, *, now):
            reads.append(now)
            if has_snapshot:
                return {"period_start": "2026-10-26", "period_end": "2026-11-02"}
            return None

    state.monkeypatch.setattr(host.chat, "Storage", WeeklyStorage)
    sections = []
    evidence_ids = []
    terms = {
        "en": (
            ("feedback", "feedback-entry"),
            ("features-dashboard", "features-dashboard"),
            ("weekly reports", "weekly-reports"),
        ),
        "zh": (
            ("反馈", "feedback-entry"),
            ("功能", "features-dashboard"),
            ("周报", "weekly-reports"),
        ),
    }
    for query, section_id in terms[locale]:
        hit = guide({"query": query, "language": locale})
        evidence_id, section = next(
            (item_id, item)
            for item_id, item in zip(hit.evidence_ids, hit.data["sections"])
            if item["reference"]["section_id"] == section_id
        )
        evidence_ids.append(evidence_id)
        sections.append(section)
    state.feature.executors["usage_navigation.guide"] = lambda args: ToolResult(
        "ok", {"sections": sections}, tuple(evidence_ids)
    )
    uses_weekly_tool = mode.startswith("data")
    if uses_weekly_tool:
        state.feature.executors["resources_updates.weekly"] = lambda facade, args: ToolResult(
            "ok",
            {
                "snapshot": (
                    {
                        "id": "published",
                        "period_start": "2026-10-26",
                        "period_end": "2026-11-02",
                        "file_count": 3,
                    }
                    if has_snapshot
                    else None
                ),
                "total": 3 if has_snapshot else 0,
                "action": "/weekly",
            },
            ("weekly:published",),
        )
    steps = [
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": "overview", "language": locale},
        )
    ]
    if uses_weekly_tool:
        steps.append(
            action(
                action="call",
                skill_id="resources_updates",
                tool_id="resources_updates.weekly",
                args={},
            )
        )
    steps.append(
        action(
            action="finish",
            answer="model overview",
            evidence_ids=[*evidence_ids, *(["weekly:published"] if uses_weekly_tool else [])],
        )
    )
    model, _ = scripted(*steps)
    outcome = state.feature.query(
        request=state.request, auth=auth, message="overview", locale=locale, model=model
    )
    answer = outcome.response.answer
    assert outcome.runtime.kind == "finish"
    assert [citation.section_id for citation in outcome.response.citations] == [
        "feedback-entry",
        "features-dashboard",
        "weekly-reports",
    ]
    assert sections[0]["content"][:30] in answer
    assert sections[1]["content"][:30] in answer
    assert (("查看全部" if locale == "zh" else "View all") in answer) == has_snapshot
    assert ("](/weekly)" in answer) == files_read
    assert ("2026-10-26" in answer) == has_snapshot
    assert len(reads) == int(mode.startswith("guide"))


@pytest.mark.parametrize("path", ["guide", "resource", "identity_changed"])
def test_weekly_action_is_not_clickable_after_files_read_is_denied(host_fixture, path):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    denied = AuthContext({"subject": "user"}, frozenset({"chat.query"}))
    allowed = AuthContext({"subject": "user"}, frozenset({"chat.query", "files.read"}))
    if path == "identity_changed":
        denied = AuthContext({"subject": "other-user"}, allowed.permissions)
    if path == "guide":
        auth = denied
        state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: denied)
        hit = guide({"query": "How do I view weekly updates?", "language": "en"})
        evidence_id = next(
            evidence_id
            for evidence_id, item in zip(hit.evidence_ids, hit.data["sections"])
            if item["reference"]["section_id"] == "weekly-reports"
        )
        tool_id, args = (
            "usage_navigation.guide",
            {
                "query": "How do I view weekly updates?",
                "language": "en",
            },
        )
        skill_id = "usage_navigation"
    else:
        auth = allowed
        calls = []

        def current_auth(request):
            calls.append(None)
            return allowed if len(calls) == 1 else denied

        state.monkeypatch.setattr(host.deps, "get_auth_context", current_auth)
        state.feature.executors["resources_updates.weekly"] = lambda facade, args: ToolResult(
            "ok", {"snapshot": None, "total": 0, "action": "/weekly"}, ("weekly:revoked",)
        )
        evidence_id = "weekly:revoked"
        tool_id, args, skill_id = "resources_updates.weekly", {}, "resources_updates"
    model, _ = scripted(
        action(action="call", skill_id=skill_id, tool_id=tool_id, args=args),
        action(action="finish", answer="Open [Weekly](/weekly).", evidence_ids=[evidence_id]),
    )
    outcome = state.feature.query(
        request=state.request, auth=auth, message="How do I view weekly updates?", model=model
    )
    if path != "guide":
        assert outcome.runtime.error_code == "SCOPE_REVOKED"
        assert outcome.response.evidence_ids == [] and outcome.response.citations == []
        assert outcome.response.selected_target is None
        assert "sign in" in outcome.response.answer.lower()
        assert "](/weekly)" not in outcome.response.answer
        return
    assert outcome.runtime.kind == "finish"
    assert "](/weekly)" not in outcome.response.answer
    assert "cannot open" in outcome.response.answer.lower()
    assert "sign in" in outcome.response.answer.lower()
    if path == "guide":
        assert outcome.response.citations[0].section_id == "weekly-reports"


@pytest.mark.parametrize("snapshot_state", ["none", "published", "denied", "error"])
@pytest.mark.parametrize(
    "locale,question",
    [("en", "How do I view weekly updates?"), ("zh", "怎么查看周报")],
)
def test_weekly_guide_only_answer_uses_current_published_state(
    host_fixture, snapshot_state, locale, question
):
    from ai_actuarial.skills.usage_navigation.executors import guide

    state = host_fixture
    base_storage = host.chat.Storage
    reads = []

    class WeeklyStorage(base_storage):
        def get_latest_weekly_snapshot(self, *, now):
            reads.append(now)
            if snapshot_state == "error":
                raise RuntimeError("snapshot unavailable")
            if snapshot_state == "published":
                return {"period_start": "2026-10-26", "period_end": "2026-11-02", "file_count": 2}
            return None

    state.monkeypatch.setattr(host.chat, "Storage", WeeklyStorage)
    scopes = {"chat.query"} if snapshot_state == "denied" else {"chat.query", "files.read"}
    auth = AuthContext({"subject": "user"}, frozenset(scopes))
    state.monkeypatch.setattr(host.deps, "get_auth_context", lambda request: auth)
    hit = guide({"query": question, "language": locale})
    weekly_id = next(
        evidence_id
        for evidence_id, item in zip(hit.evidence_ids, hit.data["sections"])
        if item["reference"]["section_id"] == "weekly-reports"
    )
    model, _ = scripted(
        action(
            action="call",
            skill_id="usage_navigation",
            tool_id="usage_navigation.guide",
            args={"query": question, "language": locale},
        ),
        action(
            action="finish",
            answer="Weekly reports are only in admin settings; the current week is already published.",
            evidence_ids=[weekly_id],
        ),
    )
    outcome = state.feature.query(
        request=state.request,
        auth=auth,
        message=question,
        locale=locale,
        model=model,
    )
    assert outcome.runtime.kind == "finish"
    assert "admin settings" not in outcome.response.answer
    assert "current week is already published" not in outcome.response.answer
    assert (
        "资料阅读详情" if locale == "zh" else "file to read its details"
    ) in outcome.response.answer
    assert ("原文链接" if locale == "zh" else "source link") in outcome.response.answer
    assert "Markdown" in outcome.response.answer
    assert (("查看全部" if locale == "zh" else "View all") in outcome.response.answer) == (
        snapshot_state == "published"
    )
    if snapshot_state == "denied":
        assert "](/weekly)" not in outcome.response.answer
        assert (
            "无法打开周报页" if locale == "zh" else "cannot open"
        ) in outcome.response.answer.lower()
    else:
        assert outcome.response.answer.split("\n\n", 1)[0] == (
            "打开[周报](/weekly)。" if locale == "zh" else "Open [Weekly](/weekly)."
        )
        assert outcome.response.answer.count("](/weekly)") == 1
    if snapshot_state == "none":
        assert (
            "目前没有完整已发布的周报快照"
            if locale == "zh"
            else "No complete published weekly snapshot"
        ) in outcome.response.answer
    elif snapshot_state == "published":
        assert "2026-10-26" in outcome.response.answer
        assert "2026-11-02" in outcome.response.answer
    else:
        assert "No complete published weekly snapshot" not in outcome.response.answer
        assert "目前没有完整已发布的周报快照" not in outcome.response.answer
        assert "2026-10-26" not in outcome.response.answer
    assert len(reads) == (0 if snapshot_state == "denied" else 1)


@pytest.mark.parametrize(
    "code,fragment",
    [
        ("QUOTA_EXCEEDED", "quota"),
        ("SCOPE_REVOKED", "access"),
        ("PROVIDER_UNAVAILABLE", "model"),
        ("NO_EVIDENCE", "evidence"),
    ],
)
def test_runtime_error_messages_are_actionable(code, fragment):
    response = AssistantFeature._response(RunResult("", "error", code, (), 0, 0, 0, ()), "en")
    assert fragment in response.answer.lower()
