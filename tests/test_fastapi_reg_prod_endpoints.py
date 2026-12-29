from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import ANY, Mock

import httpx
import openai
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_actuarial.ai_runtime import ProviderCredentials
from ai_actuarial.api.routers import reg_prod

PATH = "/_internal/reg-prod/answer"
GENERATE_PATH = "/_internal/reg-prod/generate"
ACCESS_PATH = "/_internal/reg-prod/access"
SERVICE_HEADERS = {"Authorization": "Bearer internal-test-token"}
FAKE_TURN = "a" * 43
HEADERS = {**SERVICE_HEADERS, "X-Reg-Prod-Turn": FAKE_TURN}
RECORD = {"number": 1, "title": "Test law", "library": "regulations", "text": "Test evidence"}
PAYLOAD = {"question": "What applies?", "locale": "en", "records": [RECORD]}
BINDING = "openai:llm:instance:qa"
NEW_GENERATE_PAYLOAD = {
    "step": "plan",
    "system": "Select the provision and any exceptions. Return only search terms.",
    "input": '{"question":"What applies?","previousQuestions":["Which scope?"],"mode":"actuarial"}',
    "reasoning_effort": "low",
}
GENERATE_PAYLOAD = {**NEW_GENERATE_PAYLOAD, "max_output_tokens": 1}
OUTPUT_CAP_FIELDS = {"max_output_tokens", "max_tokens", "max_completion_tokens"}


def _app_client() -> TestClient:
    app = FastAPI()
    app.state.database = "test-db"
    app.include_router(reg_prod.router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def stub_turn_authorization_for_provider_contract_tests(monkeypatch):
    authorize = reg_prod._authorize_generation

    def authorize_fixture(request):
        if request.headers.get("X-Reg-Prod-Turn") == FAKE_TURN:
            return reg_prod._chatbot_credentials(request.app.state.database)
        return authorize(request)

    monkeypatch.setattr(reg_prod, "_authorize_generation", authorize_fixture)


def _mock_responses(monkeypatch, provider) -> Mock:
    real_client = openai.AsyncOpenAI

    def http_client(**kwargs) -> httpx.AsyncClient:
        # The client and mock transport must use the same HTTPX package.
        return httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs)

    def create_client(**kwargs) -> openai.AsyncOpenAI:
        if kwargs.get("http_client") is None:
            kwargs["http_client"] = http_client()
        return real_client(**kwargs)

    client = Mock(side_effect=create_client)
    monkeypatch.setattr(reg_prod.openai, "DefaultAsyncHttpxClient", http_client)
    monkeypatch.setattr(reg_prod.openai, "AsyncOpenAI", client)
    return client


def test_internal_answer_requires_its_bearer_token(monkeypatch) -> None:
    client = _app_client()
    monkeypatch.delenv("REG_PROD_INTERNAL_TOKEN", raising=False)
    assert client.post(PATH, headers=HEADERS).status_code == 404

    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    assert client.post(PATH, headers={"X-API-Token": "internal-test-token"}).status_code == 401
    assert client.post(PATH, headers={"Authorization": "Bearer other"}).status_code == 401
    assert PATH not in client.get("/openapi.json").json()["paths"]
    assert client.post("/api" + PATH, headers=HEADERS, json=PAYLOAD).status_code == 404


@pytest.mark.parametrize("market", ["us", "hk"])
def test_access_requires_a_session_and_keeps_api_unauthorized(monkeypatch, market) -> None:
    from ai_actuarial.api.deps import AuthContext

    monkeypatch.setattr(
        reg_prod, "get_auth_context", lambda _request: AuthContext(None, frozenset())
    )
    client = _app_client()
    headers = {"X-Forwarded-Method": "GET", "If-None-Match": '"stale"'}
    page = client.get(
        ACCESS_PATH,
        headers={**headers, "X-Forwarded-Uri": f"/reg_prod/{market}/?lang=zh"},
        follow_redirects=False,
    )
    assert page.status_code == 302
    assert page.headers["location"] == f"/login?next=%2Freg_prod%2F{market}%2F%3Flang%3Dzh"
    assert page.headers["cache-control"] == "no-store"
    api = client.get(
        ACCESS_PATH, headers={**headers, "X-Forwarded-Uri": f"/api/v1/reg-prod/markets/{market}"}
    )
    assert api.status_code == 401


def test_hong_kong_chat_requires_a_session_and_uses_the_existing_turn(monkeypatch) -> None:
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    issue_turn = Mock(return_value=FAKE_TURN)
    monkeypatch.setattr(reg_prod, "_issue_turn", issue_turn)
    client = _app_client()
    headers = {
        "X-Forwarded-Method": "POST",
        "X-Forwarded-Uri": "/api/v1/reg-prod/markets/hk/releases/hk-01/chat",
    }
    context = Mock(return_value=reg_prod.AuthContext(None, frozenset()))
    monkeypatch.setattr(reg_prod, "get_auth_context", context)
    assert client.get(ACCESS_PATH, headers=headers).status_code == 401
    issue_turn.assert_not_called()
    context.return_value = reg_prod.AuthContext(
        {"_email_user": {"id": 34, "is_active": True}}, frozenset()
    )
    response = client.get(ACCESS_PATH, headers=headers)
    assert response.status_code == 204
    assert response.headers[reg_prod.TURN_HEADER] == FAKE_TURN
    issue_turn.assert_called_once_with("test-db", 34)


@pytest.mark.parametrize("path,payload", [(PATH, PAYLOAD), (GENERATE_PATH, GENERATE_PAYLOAD)])
def test_internal_model_requires_a_turn_even_with_the_service_token(
    monkeypatch, path, payload
) -> None:
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    credentials = Mock(side_effect=AssertionError("Unexpected credential lookup"))
    monkeypatch.setattr(reg_prod, "_chatbot_credentials", credentials)
    response = _app_client().post(path, headers=SERVICE_HEADERS, json=payload)
    assert response.status_code == 401
    credentials.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {**PAYLOAD, "model": "other"},
        {**PAYLOAD, "locale": "es"},
        {**PAYLOAD, "question": "x" * 1201},
        {**PAYLOAD, "records": []},
        {**PAYLOAD, "records": [RECORD, RECORD]},
        {**PAYLOAD, "records": [{**RECORD, "number": "1"}]},
        {**PAYLOAD, "records": [{**RECORD, "library": "other"}]},
        {**PAYLOAD, "records": [{**RECORD, "text": "x" * 3201}]},
        {**PAYLOAD, "records": [{**RECORD, "catalog_effective_from": None}]},
    ],
)
def test_internal_answer_rejects_invalid_payload_before_resolving_credentials(monkeypatch, payload):
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    credentials = Mock(side_effect=AssertionError("Unexpected credential lookup"))
    monkeypatch.setattr(reg_prod, "_chatbot_credentials", credentials)
    response = _app_client().post(PATH, headers=HEADERS, json=payload)
    assert response.status_code == 422
    credentials.assert_not_called()


@pytest.mark.parametrize("provider_reply", ["success", "incomplete", "missing-usage", "http-error"])
def test_internal_answer_uses_bound_responses_api(monkeypatch, provider_reply: str) -> None:
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    section = Mock(
        return_value={"provider": "openai", "model": "gpt-6-luna", "credential_id": BINDING}
    )
    monkeypatch.setattr(reg_prod, "get_ai_function_section", section)
    storage = Mock()
    monkeypatch.setattr(reg_prod, "Storage", Mock(return_value=storage))
    resolve = Mock(
        return_value=ProviderCredentials(
            "openai", "fixture-key", "https://fixture.invalid/v1", "db", True, credential_id=BINDING
        )
    )
    monkeypatch.setattr(reg_prod, "resolve_provider_credentials", resolve)

    def provider(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://fixture.invalid/v1/responses"
        assert request.headers["Authorization"] == "Bearer fixture-key"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6-luna"
        assert body["store"] is False
        assert body["reasoning"] == {"effort": "low"}
        assert OUTPUT_CAP_FIELDS.isdisjoint(body)
        assert body["service_tier"] == "default"
        assert json.loads(body["input"]) == PAYLOAD
        assert "[1] [2]" in body["instructions"]
        if provider_reply == "http-error":
            return httpx.Response(500, json={"error": {"message": "sensitive fixture error"}})
        return httpx.Response(
            200,
            json={
                "status": "completed" if provider_reply != "incomplete" else "incomplete",
                "usage": (
                    {"input_tokens": 42, "output_tokens": 12_123}
                    if provider_reply != "missing-usage"
                    else None
                ),
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "  Applies [1].\n"}],
                    }
                ],
            },
        )

    transport = Mock(side_effect=provider)
    client = _mock_responses(monkeypatch, transport)
    response = _app_client().post(PATH, headers=HEADERS, json=PAYLOAD)

    section.assert_called_once_with("chatbot")
    resolve.assert_called_once_with("openai", storage=storage, credential_id=BINDING)
    storage.close.assert_called_once()
    client.assert_called_once_with(
        api_key="fixture-key",
        base_url="https://fixture.invalid/v1",
        max_retries=0,
        timeout=32.0,
        http_client=None,
    )
    transport.assert_called_once()
    if provider_reply == "success":
        assert response.status_code == 200
        assert response.json() == {
            "answer": "Applies [1].",
            "input_tokens": 42,
            "output_tokens": 12_123,
        }
    else:
        assert response.status_code == 503
        assert response.json() == {"detail": "Answer unavailable"}


@pytest.mark.parametrize(
    "override", [{"credential_id": ""}, {"model": "other"}, {"provider": "other"}]
)
def test_internal_answer_refuses_other_or_missing_bindings(monkeypatch, override: dict) -> None:
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    section = {"provider": "openai", "model": "gpt-6-luna", "credential_id": BINDING, **override}
    monkeypatch.setattr(reg_prod, "get_ai_function_section", Mock(return_value=section))
    resolve = Mock()
    monkeypatch.setattr(reg_prod, "resolve_provider_credentials", resolve)
    assert _app_client().post(PATH, headers=HEADERS, json=PAYLOAD).status_code == 503
    resolve.assert_not_called()


@pytest.fixture
def generate_client(monkeypatch):
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    credentials = Mock(
        return_value=(
            ProviderCredentials(
                "openai",
                "fixture-key",
                "https://fixture.invalid/v1",
                "db",
                True,
                credential_id=BINDING,
            ),
            "gpt-6-luna",
        )
    )
    monkeypatch.setattr(reg_prod, "_chatbot_credentials", credentials)
    return _app_client(), credentials


def _generated_text(text: str, **overrides) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": "completed",
            "usage": {"input_tokens": 42, "output_tokens": 19},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            **overrides,
        },
    )


def test_generate_rejects_missing_or_wrong_bearer_before_reading_body(
    monkeypatch, generate_client
) -> None:
    client, credentials = generate_client
    assert client.post(GENERATE_PATH, headers={}, json=GENERATE_PAYLOAD).status_code == 401
    response = client.post(GENERATE_PATH, headers={"Authorization": "Bearer other"}, content=b"{")
    assert response.json() == {"detail": "Unauthorized"}
    assert response.status_code == 401
    monkeypatch.delenv("REG_PROD_INTERNAL_TOKEN")
    assert client.post(GENERATE_PATH, headers=HEADERS, json=GENERATE_PAYLOAD).status_code == 404
    assert GENERATE_PATH not in client.get("/openapi.json").json()["paths"]
    credentials.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {key: value for key, value in GENERATE_PAYLOAD.items() if key != missing}
        for missing in NEW_GENERATE_PAYLOAD
    ]
    + [
        {**GENERATE_PAYLOAD, **override}
        for override in (
            {"step": "answer"},
            {"max_output_tokens": 0},
            {"max_output_tokens": 8193},
            {"max_output_tokens": True},
            {"max_output_tokens": 1.0},
            {"max_output_tokens": "1"},
            {"max_output_tokens": None},
            {"reasoning_effort": "minimal"},
            {"model": "other"},
            {"system": None},
            {"input": {"question": "not pre-serialized"}},
        )
    ],
)
def test_generate_rejects_invalid_envelope_before_resolving_credentials(
    generate_client, payload
) -> None:
    client, credentials = generate_client
    response = client.post(GENERATE_PATH, headers=HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid generate request"}
    credentials.assert_not_called()


def test_generate_rejects_non_json_media_type_and_non_utf8_json(generate_client) -> None:
    client, credentials = generate_client
    for content, content_type in [
        (json.dumps(GENERATE_PAYLOAD).encode(), "text/plain"),
        (json.dumps(GENERATE_PAYLOAD).encode("utf-16"), "application/json"),
        (b'{"input":"\xff"}', "application/json"),
        (b"{", "application/json"),
    ]:
        response = client.post(
            GENERATE_PATH, headers={**HEADERS, "Content-Type": content_type}, content=content
        )
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid generate request"}
    credentials.assert_not_called()


@pytest.mark.parametrize("step_case", ["plan", "checklist", "draft", "review"])
@pytest.mark.parametrize("legacy_field", [True, False], ids=["legacy-field", "omitted-field"])
def test_generate_preserves_legacy_engine_prompts_and_outputs(
    monkeypatch, generate_client, step_case, legacy_field
) -> None:
    task = {
        "question": "概述示例条款",
        "mode": "actuarial",
        "scope": "Full Hub",
        "previousQuestions": ["Which rule?"],
    }
    sources = [
        {
            "marker": f"[S{index}]",
            "id": f"example-{index}",
            "title": "Example law",
            "heading": "Conditions",
            "excerpt": "合成的精算证据" * 700,
        }
        for index in range(1, 19)
    ]
    checklist = ["[S1] 合成的精算证据"]
    scope = {"intent": "summary", "status": "applicable", "products": [], "required": []}
    cases = {
        "plan": ("plan", task, "  example section condition\n", 1, "low"),
        "checklist": (
            "plan",
            {
                "question": task["question"],
                "history": task["previousQuestions"],
                "sources": sources,
            },
            " [S1] 合成的精算证据\n",
            1200,
            "low",
        ),
        "draft": (
            "draft",
            {
                "task": task,
                "sources": sources,
                "checklist": checklist,
                "revision": {"draft": "Earlier wording", "issues": "Include exceptions"},
                "missing": ["Optional comparison"],
                "scope": scope,
            },
            "  ## Applicable conditions\n" + "Detailed synthetic answer [S1].\n" * 300,
            8192,
            "high",
        ),
        "review": (
            "review",
            {
                "task": {key: task[key] for key in ("question", "previousQuestions", "mode")},
                "sources": sources,
                "checklist": checklist,
                "candidate": {"bodyMarkdown": "## Scope\nApplies [S1].", "nextSteps": []},
                "missing": ["Optional comparison"],
                "scope": scope,
            },
            '\n { "verdict": "PASS", "sources": ["S1"] } \n',
            8192,
            "medium",
        ),
    }
    step, source_input, output, output_limit, effort = cases[step_case]
    payload = {
        "step": step,
        "system": f"  {step_case}: preserve format.\n",
        "input": json.dumps(source_input, ensure_ascii=False),
        "reasoning_effort": effort,
    }
    if legacy_field:
        payload["max_output_tokens"] = output_limit
    if step_case == "draft":
        assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 256 * 1024
    usage = {"input_tokens": 42, "output_tokens": 12_123}
    transport = Mock(return_value=_generated_text(output, usage=usage))
    upstream = _mock_responses(monkeypatch, transport)
    client, credentials = generate_client
    response = client.post(GENERATE_PATH, headers=HEADERS, json=payload)
    assert response.status_code == 200
    assert response.json() == {"text": output, **usage}
    credentials.assert_called_once_with("test-db")
    upstream.assert_called_once_with(
        api_key="fixture-key",
        base_url="https://fixture.invalid/v1",
        max_retries=0,
        timeout=180.0,
        http_client=ANY,
    )
    transport.assert_called_once()
    request = transport.call_args.args[0]
    assert str(request.url) == "https://fixture.invalid/v1/responses"
    assert request.headers["Authorization"] == "Bearer fixture-key"
    assert json.loads(request.content) == {
        "model": "gpt-6-luna",
        "instructions": payload["system"],
        "input": payload["input"],
        "store": False,
        "reasoning": {"effort": effort},
        "service_tier": "default",
    }


def test_generate_limits_raw_json_bytes_not_characters(monkeypatch, generate_client) -> None:
    transport = Mock(return_value=_generated_text("plan"))
    _mock_responses(monkeypatch, transport)
    client, credentials = generate_client
    headers = {**HEADERS, "Content-Type": "application/json; charset=UTF-8"}
    raw = json.dumps({**GENERATE_PAYLOAD, "input": "证"}, ensure_ascii=False).encode("utf-8")
    at_limit = raw + b" " * (1_048_576 - len(raw))
    over_limit = at_limit.replace("证".encode(), "证据".encode())[:-2]
    assert len(at_limit) == 1_048_576
    assert len(over_limit) == 1_048_577
    assert len(over_limit.decode()) < len(at_limit)
    assert client.post(GENERATE_PATH, headers=headers, content=at_limit).status_code == 200
    response = client.post(GENERATE_PATH, headers=headers, content=over_limit)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid generate request"}
    credentials.assert_called_once_with("test-db")
    transport.assert_called_once()


@pytest.mark.parametrize(
    ("text", "overrides"),
    [
        ("   \n", {}),
        ("Partial draft", {"status": "incomplete"}),
        ("Partial draft", {"status": "failed"}),
        ("Draft", {"usage": None}),
        ("Draft", {"usage": {"output_tokens": 12}}),
        ("Draft", {"usage": {"input_tokens": 42, "output_tokens": -1}}),
        ("Draft", {"usage": {"input_tokens": True, "output_tokens": 12}}),
        ("Draft", {"usage": {"input_tokens": "42", "output_tokens": 12}}),
        ("Draft", {"usage": {"input_tokens": 42, "output_tokens": 12.0}}),
    ],
)
def test_generate_rejects_partial_responses_and_invalid_usage(
    monkeypatch, generate_client, text, overrides
) -> None:
    transport = Mock(return_value=_generated_text(text, **overrides))
    _mock_responses(monkeypatch, transport)
    client, _ = generate_client
    response = client.post(GENERATE_PATH, headers=HEADERS, json=GENERATE_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"detail": "Generation unavailable"}
    transport.assert_called_once()


@pytest.mark.parametrize("status", [400, 429, 500])
def test_generate_sanitizes_upstream_failure_without_retry(
    monkeypatch, generate_client, status
) -> None:
    transport = Mock(
        return_value=httpx.Response(status, json={"error": {"message": "private fixture-key"}})
    )
    _mock_responses(monkeypatch, transport)
    client, _ = generate_client
    response = client.post(GENERATE_PATH, headers=HEADERS, json=GENERATE_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"detail": "Generation unavailable"}
    transport.assert_called_once()


@pytest.mark.parametrize(
    ("path", "payload", "expected_paths", "detail"),
    [
        (GENERATE_PATH, GENERATE_PAYLOAD, ["/v1/responses"], "Generation unavailable"),
        (PATH, PAYLOAD, ["/v1/responses", "/provider/responses"], "Answer unavailable"),
    ],
)
def test_internal_responses_redirect_behavior(
    monkeypatch, path, payload, expected_paths, detail
) -> None:
    calls: list[tuple[str, bytes]] = []

    class RedirectProvider(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            if self.path == "/v1/responses":
                self.send_response(307)
                self.send_header("Location", "/provider/responses")
            else:
                self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), RedirectProvider) as provider:
        credentials = ProviderCredentials(
            "openai", "fixture-key", f"http://127.0.0.1:{provider.server_port}/v1", "db", True
        )
        monkeypatch.setattr(
            reg_prod, "_chatbot_credentials", Mock(return_value=(credentials, "gpt-6-luna"))
        )
        worker = Thread(target=provider.serve_forever, daemon=True)
        worker.start()
        try:
            response = _app_client().post(path, headers=HEADERS, json=payload)
        finally:
            provider.shutdown()
            worker.join()

    assert response.status_code == 503
    assert response.json() == {"detail": detail}
    assert [url for url, _ in calls] == expected_paths
    assert all(body == calls[0][1] for _, body in calls)


def test_generate_cancels_timed_out_upstream_call_without_retry(
    monkeypatch, generate_client
) -> None:
    monkeypatch.setattr(reg_prod, "GENERATE_TIMEOUT_SECONDS", 0.1)
    started, cancelled = Mock(), Mock()

    async def provider(request: httpx.Request) -> httpx.Response:
        started(request)
        try:
            await asyncio.sleep(60)
        finally:
            cancelled()
        raise AssertionError("Provider should be cancelled")

    _mock_responses(monkeypatch, provider)
    client, _ = generate_client
    response = client.post(GENERATE_PATH, headers=HEADERS, json=GENERATE_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"detail": "Generation unavailable"}
    started.assert_called_once()
    cancelled.assert_called_once()


def test_generate_fails_closed_when_binding_is_unavailable(monkeypatch, generate_client) -> None:
    client, credentials = generate_client
    credentials.side_effect = ValueError("private binding")
    upstream = Mock()
    monkeypatch.setattr(reg_prod.openai, "AsyncOpenAI", upstream)
    response = client.post(GENERATE_PATH, headers=HEADERS, json=GENERATE_PAYLOAD)
    assert response.status_code == 503
    assert response.json() == {"detail": "Generation unavailable"}
    upstream.assert_not_called()


@pytest.mark.parametrize(
    ("path", "payload", "thinking"),
    [
        (PATH, PAYLOAD, "disabled"),
        (GENERATE_PATH, GENERATE_PAYLOAD, "disabled"),
        (GENERATE_PATH, NEW_GENERATE_PAYLOAD, "disabled"),
        (GENERATE_PATH, {**GENERATE_PAYLOAD, "reasoning_effort": "medium"}, "enabled"),
        (GENERATE_PATH, {**NEW_GENERATE_PAYLOAD, "reasoning_effort": "high"}, "enabled"),
    ],
)
@pytest.mark.parametrize("finish_reason", ["stop", "length"])
def test_internal_deepseek_uses_bound_model_and_chat_completions(
    monkeypatch, path, payload, thinking, finish_reason
) -> None:
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    storage = Mock()
    monkeypatch.setattr(reg_prod, "Storage", Mock(return_value=storage))
    monkeypatch.setattr(
        reg_prod,
        "get_ai_function_section",
        Mock(
            return_value={
                "provider": "deepseek",
                "credential_id": "test-cn",
                "model": "deepseek-flash",
            }
        ),
    )
    resolve = Mock(
        return_value=ProviderCredentials(
            "deepseek", "china-fixture-key", "https://deepseek.fixture.invalid/v1", "db", True
        )
    )
    monkeypatch.setattr(reg_prod, "resolve_provider_credentials", resolve)

    def provider(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer china-fixture-key"
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash"
        assert body["thinking"] == {"type": thinking}
        assert body.get("reasoning_effort") == ("high" if thinking == "enabled" else None)
        assert OUTPUT_CAP_FIELDS.isdisjoint(body)
        assert body["stream"] is False
        assert body["messages"][0]["content"] == (
            reg_prod.INSTRUCTIONS if path == PATH else payload["system"]
        )
        if path == PATH:
            assert json.loads(body["messages"][1]["content"]) == PAYLOAD
        else:
            assert body["messages"][1]["content"] == payload["input"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "  Evidence [1].  ",
                            "reasoning_content": "private",
                        },
                        "finish_reason": finish_reason,
                        "index": 0,
                    }
                ],
                "usage": {
                    "prompt_tokens": 42,
                    "completion_tokens": 12_123,
                    "total_tokens": 12_165,
                },
            },
        )

    transport = Mock(side_effect=provider)
    _mock_responses(monkeypatch, transport)
    response = _app_client().post(path, headers=HEADERS, json=payload)
    resolve.assert_called_once_with("deepseek", storage=storage, credential_id="test-cn")
    transport.assert_called_once()
    if finish_reason == "length":
        assert response.status_code == 503
    else:
        assert response.status_code == 200
        output = {"answer": "Evidence [1]."} if path == PATH else {"text": "  Evidence [1].  "}
        assert response.json() == {**output, "input_tokens": 42, "output_tokens": 12_123}
