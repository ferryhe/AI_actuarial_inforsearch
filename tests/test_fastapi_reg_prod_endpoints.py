from __future__ import annotations

import json
from unittest.mock import Mock

import httpx
import openai
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_actuarial.ai_runtime import ProviderCredentials
from ai_actuarial.api.routers import reg_prod

PATH = "/_internal/reg-prod/answer"
HEADERS = {"Authorization": "Bearer internal-test-token"}
RECORD = {"number": 1, "title": "Test law", "library": "regulations", "text": "Test evidence"}
PAYLOAD = {"question": "What applies?", "locale": "en", "records": [RECORD]}
BINDING = "openai:llm:instance:qa"


def _app_client() -> TestClient:
    app = FastAPI()
    app.state.database = "test-db"
    app.include_router(reg_prod.router)
    return TestClient(app)


def test_internal_answer_requires_its_bearer_token(monkeypatch) -> None:
    client = _app_client()
    monkeypatch.delenv("REG_PROD_INTERNAL_TOKEN", raising=False)
    assert client.post(PATH, headers=HEADERS).status_code == 404

    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    assert client.post(PATH, headers={"X-API-Token": "internal-test-token"}).status_code == 401
    assert client.post(PATH, headers={"Authorization": "Bearer other"}).status_code == 401
    assert PATH not in client.get("/openapi.json").json()["paths"]
    assert client.post("/api" + PATH, headers=HEADERS, json=PAYLOAD).status_code == 404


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
        assert body["max_output_tokens"] == 1200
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
                    {"input_tokens": 42, "output_tokens": 12}
                    if provider_reply != "missing-usage"
                    else None
                ),
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Applies [1]."}],
                    }
                ],
            },
        )

    real_client = openai.AsyncOpenAI
    transport = Mock(side_effect=provider)
    client = Mock(
        side_effect=lambda **kwargs: real_client(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport))
        ),
    )
    monkeypatch.setattr(reg_prod.openai, "AsyncOpenAI", client)
    response = _app_client().post(PATH, headers=HEADERS, json=PAYLOAD)

    section.assert_called_once_with("chatbot")
    resolve.assert_called_once_with("openai", storage=storage, credential_id=BINDING)
    storage.close.assert_called_once()
    client.assert_called_once_with(
        api_key="fixture-key", base_url="https://fixture.invalid/v1", max_retries=0, timeout=32.0
    )
    transport.assert_called_once()
    if provider_reply == "success":
        assert response.status_code == 200
        assert response.json() == {
            "answer": "Applies [1].",
            "input_tokens": 42,
            "output_tokens": 12,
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
