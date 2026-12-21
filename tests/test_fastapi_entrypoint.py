from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import ANY, Mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from ai_actuarial.api.app import create_app
from ai_actuarial.api.routers import reg_prod
from ai_actuarial.services.token_encryption import TokenEncryption
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path


@pytest.fixture(autouse=True)
def _hermetic_fastapi_env(monkeypatch, tmp_path: Path) -> None:
    database_url = postgres_url_for_path(str(tmp_path / "index.db"))
    config_path = tmp_path / "sites.yaml"
    categories_path = tmp_path / "categories.yaml"
    config_path.write_text(
        "paths:\n  db: {}\n  download_dir: {}\n  updates_dir: {}\n"
        "features:\n  require_auth: false\n  enable_csrf: false\n  enable_rate_limiting: false\n"
        "sites: []\nscheduled_tasks: []\n".format(
            tmp_path / "index.db",
            tmp_path / "files",
            tmp_path / "updates",
        ),
        encoding="utf-8",
    )
    categories_path.write_text("categories: {}\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv("CATEGORIES_CONFIG_PATH", str(categories_path))
    monkeypatch.setenv("REQUIRE_AUTH", "0")
    monkeypatch.setenv("ENABLE_CSRF", "0")
    monkeypatch.setenv("ENABLE_RATE_LIMITING", "0")
    monkeypatch.setenv("FASTAPI_SESSION_SECRET", "fastapi-entrypoint-test-secret")
    monkeypatch.setenv("DATABASE_URL", database_url)


def test_fastapi_health_endpoint_returns_ok() -> None:
    client = TestClient(create_app())

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["backend"] == "fastapi"


@pytest.mark.parametrize(
    ("path", "payload", "timeout"),
    [
        (
            "/_internal/reg-prod/answer",
            {
                "question": "What applies?",
                "locale": "en",
                "records": [
                    {"number": 1, "title": "Example", "library": "regulations", "text": "Evidence"}
                ],
            },
            32.0,
        ),
        (
            "/_internal/reg-prod/generate",
            {
                "step": "review",
                "system": "Check the candidate against the source.",
                "input": '{"candidate":"Example."}',
                "max_output_tokens": 8192,
                "reasoning_effort": "high",
            },
            180.0,
        ),
    ],
)
def test_internal_reg_prod_reaches_bound_chatbot_with_csrf_enabled(
    monkeypatch, path, payload, timeout
) -> None:
    monkeypatch.setenv("ENABLE_CSRF", "1")
    monkeypatch.setenv("REQUIRE_AUTH", "1")
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(TokenEncryption, "_instance", None)
    config = Path(os.environ["CONFIG_PATH"])
    with config.open("a", encoding="utf-8") as stream:
        stream.write(
            "ai_config:\n  chatbot:\n    provider: openai\n    model: gpt-6-luna\n"
            "    credential_id: openai:llm:instance:reg-qa-test\n"
        )
    app = create_app()
    assert app.state.enable_csrf
    storage = Storage(app.state.database)
    try:
        storage.upsert_llm_provider(
            provider="openai",
            api_key_encrypted=TokenEncryption().encrypt("fixture-key"),
            base_url="https://fixture.invalid/v1",
            instance_id="reg-qa-test",
        )
    finally:
        storage.close()
    upstream = Mock(side_effect=RuntimeError("Synthetic upstream failure"))
    monkeypatch.setattr(reg_prod.openai, "AsyncOpenAI", upstream)
    client = TestClient(app)
    assert client.post(path, json=payload).status_code == 401
    client.get("/api/auth/me")
    registered = client.post(
        "/api/auth/register",
        headers={"X-CSRF-Token": client.cookies["csrf_token"]},
        json={"email": "reader@reg-prod.example", "password": "a test-only password"},
    )
    assert registered.status_code == 201
    checked = client.get(
        reg_prod.ACCESS_PATH,
        headers={
            "X-Forwarded-Method": "POST",
            "X-Forwarded-Uri": "/api/v1/reg-prod/markets/us/releases/fixture/chat",
        },
    )
    assert checked.status_code == 204
    assert client.get("/api/user/me").json()["quota"]["used"] == 0
    response = client.post(
        path,
        headers={
            "Authorization": "Bearer internal-test-token",
            reg_prod.TURN_HEADER: checked.headers[reg_prod.TURN_HEADER],
        },
        json=payload,
    )
    assert response.status_code == 503
    upstream.assert_called_once_with(
        api_key="fixture-key",
        base_url="https://fixture.invalid/v1",
        max_retries=0,
        timeout=timeout,
        http_client=ANY,
    )
    assert client.get("/api/user/me").json()["quota"]["used"] == 1


def test_fastapi_migration_status_reports_gateway_state() -> None:
    client = TestClient(create_app())

    response = client.get("/api/migration/status")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["backend"] == "fastapi"
    assert body["api_authority"] == "fastapi"
    assert body["runtime_mode"] == "fastapi_only"
    assert body["legacy_runtime_present"] is False
    assert body["migration_inventory_enabled"] is False
    assert body["legacy_api_fallback_allowed"] is False
    assert "/api/health" in body["native_paths"]
    assert "/api/migration/status" in body["native_paths"]


def test_fastapi_migration_inventory_is_disabled_by_default() -> None:
    client = TestClient(create_app())

    response = client.get("/api/migration/inventory")

    assert response.status_code == 404
    assert response.json()["detail"] == "Migration inventory is disabled"


def test_fastapi_migration_inventory_exposes_native_routes_when_enabled(monkeypatch) -> None:
    monkeypatch.setenv("FASTAPI_ENABLE_MIGRATION_INVENTORY", "1")
    client = TestClient(create_app())

    response = client.get("/api/migration/inventory")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["api_authority"] == "fastapi"
    assert body["runtime_mode"] == "fastapi_only"
    assert body["legacy_runtime_present"] is False
    assert body["legacy_api_fallback_allowed"] is False
    assert "/api/health" in body["native_paths"]
    assert "/api/migration/status" in body["native_paths"]
    assert "GET /api/health" in body["native_route_signatures"]


@pytest.mark.parametrize("fastapi_env", ["development", "test"])
def test_fastapi_docs_remain_available_outside_production(monkeypatch, fastapi_env: str) -> None:
    monkeypatch.setenv("FASTAPI_ENV", fastapi_env)
    client = TestClient(create_app())

    for path in ("/docs", "/redoc", "/openapi.json"):
        response = client.get(path)
        assert response.status_code == 200, response.text


def test_fastapi_production_meta_and_docs_policy(monkeypatch) -> None:
    admin_token = "entrypoint-production-admin-token"
    monkeypatch.setenv("FASTAPI_ENV", "production")
    monkeypatch.setenv("FASTAPI_ENABLE_MIGRATION_INVENTORY", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_TOKEN", admin_token)
    client = TestClient(create_app())

    health = client.get("/api/health")
    assert health.status_code == 200, health.text
    assert set(health.json()) == {"status", "backend", "timestamp", "build_info"}

    protected_paths = (
        "/api/health/detailed",
        "/api/migration/status",
        "/api/migration/inventory",
    )
    for path in protected_paths:
        response = client.get(path)
        assert response.status_code == 401, response.text

    headers = {"Authorization": f"Bearer {admin_token}"}
    for path in protected_paths:
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text

    for path in ("/docs", "/redoc", "/openapi.json"):
        response = client.get(path)
        assert response.status_code == 404, response.text


def test_unported_legacy_api_fallback_is_blocked_by_default() -> None:
    client = TestClient(create_app())

    response = client.get("/api/collections/history")
    head_response = client.head("/api/collections/history")

    assert response.status_code == 410
    assert "Legacy /api fallback is disabled" in response.json()["detail"]
    assert head_response.status_code == 410


def test_retired_api_fallback_stays_blocked(monkeypatch) -> None:
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    client = TestClient(create_app())

    response = client.get("/api/files/example/indexes")

    assert response.status_code == 410


def test_fastapi_uses_rebound_legacy_task_history_reference(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    config_path = tmp_path / "sites.yaml"
    categories_path = tmp_path / "categories.yaml"
    db_path = tmp_path / "index.db"
    config_path.write_text(
        "paths:\n  db: {}\n  download_dir: {}\n  updates_dir: {}\nsites: []\nscheduled_tasks: []\n".format(
            db_path,
            tmp_path / "files",
            tmp_path / "updates",
        ),
        encoding="utf-8",
    )
    categories_path.write_text("categories: {}\n", encoding="utf-8")
    history_dir = tmp_path / "data"
    history_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATA_DIR", str(history_dir))
    history_lines = ["{not-json}\n"]
    history_lines.extend(
        json.dumps(
            {
                "id": f"task-history-{index}",
                "name": f"Loaded History {index}",
                "type": "markdown_conversion",
                "status": "completed",
                "started_at": "2026-04-15T12:43:39.212434",
                "completed_at": "2026-04-15T12:43:40.097561",
                "items_processed": index,
                "items_total": index,
            }
        )
        + "\n"
        for index in range(105)
    )
    (history_dir / "job_history.jsonl").write_text("".join(history_lines), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv("CATEGORIES_CONFIG_PATH", str(categories_path))
    monkeypatch.setenv("FASTAPI_SESSION_SECRET", "fastapi-entrypoint-test-secret")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_TOKEN", "entrypoint-admin-token")

    client = TestClient(create_app())
    response = client.get(
        "/api/tasks/history?limit=5", headers={"X-Auth-Token": "entrypoint-admin-token"}
    )

    assert response.status_code == 200
    body = response.json()
    task_ids = [task.get("id") for task in body["tasks"]]
    assert len(body["tasks"]) == 5
    assert task_ids == [
        "task-history-5",
        "task-history-6",
        "task-history-7",
        "task-history-8",
        "task-history-9",
    ]
