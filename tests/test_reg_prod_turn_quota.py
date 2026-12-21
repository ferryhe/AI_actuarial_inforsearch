from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from itsdangerous import URLSafeSerializer

from ai_actuarial.ai_runtime import ProviderCredentials
from ai_actuarial.api.deps import AuthContext
from ai_actuarial.api.middleware import RateLimitMiddleware, RateLimitStore
from ai_actuarial.api.routers import auth, reg_prod
from ai_actuarial.api.services import chat
from ai_actuarial.shared_auth import hash_token
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path

SERVICE = {"Authorization": "Bearer test-reg-prod-service"}
QUESTION = "/api/v1/reg-prod/markets/us/releases/fixture-01/chat"
GENERATE = {
    "step": "plan",
    "system": "Use evidence",
    "input": "Fixture",
    "max_output_tokens": 25,
    "reasoning_effort": "low",
}
ANSWER = {
    "question": "Which provision applies?",
    "locale": "en",
    "records": [
        {"number": 1, "title": "Fixture law", "library": "regulations", "text": "Fixture evidence"}
    ],
}


@pytest.fixture
def site(tmp_path, monkeypatch):
    if not os.getenv("POSTGRES_TEST_URL"):
        pytest.skip("requires PostgreSQL")
    database = postgres_url_for_path(tmp_path / "main")
    app = FastAPI()
    app.state.database = app.state.db_path = database
    app.state.fastapi_session_secret = "reg-prod-test-session"
    app.include_router(reg_prod.router)
    app.include_router(auth.router, prefix="/api")
    monkeypatch.setenv("REG_PROD_INTERNAL_TOKEN", "test-reg-prod-service")
    binding = Mock(
        return_value=(
            ProviderCredentials("openai", "fixture", "https://fixture.invalid/v1", "db", True),
            "gpt-6-luna",
        )
    )
    model = AsyncMock(return_value=("Answer [1].", 5, 8))
    monkeypatch.setattr(reg_prod, "_chatbot_credentials", binding)
    monkeypatch.setattr(reg_prod, "_generate", model)
    return SimpleNamespace(app=app, db=database, binding=binding, model=model)


def _account(site, role="registered"):
    with closing(Storage(site.db)) as storage:
        user_id = storage.create_user(f"{role}@reg-products.test", "unused-fixture-hash", role)
    codec = URLSafeSerializer(site.app.state.fastapi_session_secret, salt="fastapi-session")
    signed = codec.dumps({"email_user_id": user_id})
    return user_id, {"Cookie": f"session={signed}"}


def _access(site, session=None, method="POST", path=QUESTION):
    headers = {**(session or {}), "X-Forwarded-Method": method, "X-Forwarded-Uri": path}
    with TestClient(site.app) as client:
        return client.get(reg_prod.ACCESS_PATH, headers=headers, follow_redirects=False)


def _turn(site, session):
    response = _access(site, session)
    assert response.status_code == 204
    assert response.headers["Cache-Control"] == "no-store"
    return response.headers[reg_prod.TURN_HEADER]


def _generate(site, turn, *, path="generate", payload=GENERATE):
    with TestClient(site.app) as client:
        return client.post(
            f"/_internal/reg-prod/{path}",
            headers={**SERVICE, reg_prod.TURN_HEADER: turn},
            json=payload,
        )


def _quota(site, session):
    with TestClient(site.app) as client:
        response = client.get("/api/user/me", headers=session)
    assert response.status_code == 200
    return response.json()["quota"]


def test_same_turn_is_charged_once_across_both_model_paths(site):
    user_id, session = _account(site)
    public_read = _access(site, session, "GET", "/api/v1/reg-prod/markets/us/releases/fixture-01")
    assert public_read.status_code == 204
    assert reg_prod.TURN_HEADER not in public_read.headers
    discarded_snapshot = _turn(site, session)
    turn = _turn(site, session)
    assert turn != discarded_snapshot
    assert _generate(site, turn, payload={**GENERATE, "input": " "}).status_code == 422
    assert _quota(site, session)["used"] == 0
    site.model.assert_not_called()
    site.model.return_value = ("Answer [1].", 5, 12_123)

    with closing(Storage(site.db)) as storage:
        chat._enforce_chat_quota(
            storage=storage,
            request=None,
            auth=AuthContext(
                {"group_name": "registered", "_email_user": {"id": user_id}}, frozenset()
            ),
        )
    with ThreadPoolExecutor(max_workers=4) as pool:
        review = {k: v for k, v in GENERATE.items() if k != "max_output_tokens"}
        requests = [
            pool.submit(_generate, site, turn, payload={**GENERATE, "step": step})
            for step in ("plan", "draft")
        ] + [
            pool.submit(_generate, site, turn, payload={**review, "step": "review"}),
            pool.submit(_generate, site, turn, path="answer", payload=ANSWER),
        ]
        responses = [request.result() for request in requests]
        assert [response.status_code for response in responses] == [200] * 4
        assert [response.json()["output_tokens"] for response in responses] == [12_123] * 4
    assert _generate(site, turn).status_code == 200
    assert site.model.call_count == 5
    assert _quota(site, session)["used"] == 2


def test_last_query_is_atomic_and_reset_releases_new_turns(site):
    user_id, session = _account(site)
    with closing(Storage(site.db)) as storage:
        for _ in range(39):
            storage.check_and_increment_ai_chat_quota(chat._today_utc(), 40, user_id=user_id)
    turns = [_turn(site, session), _turn(site, session)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda turn: _generate(site, turn), turns))
    assert sorted(response.status_code for response in responses) == [200, 429]
    blocked = next(response for response in responses if response.status_code == 429)
    assert 1 <= int(blocked.headers["Retry-After"]) <= 86400
    assert site.model.call_count == 1
    assert _quota(site, session)["remaining"] == 0
    with closing(Storage(site.db)) as storage:
        storage.reset_user_quota(user_id, chat._today_utc())
    assert _quota(site, session)["used"] == 0
    assert _generate(site, _turn(site, session)).status_code == 200
    assert _quota(site, session)["used"] == 1


def test_turn_revalidates_account_and_rolls_back_failed_charge(site, monkeypatch):
    user_id, session = _account(site)
    with closing(Storage(site.db)) as storage:
        storage.upsert_auth_token_by_hash(
            subject="test bearer",
            group_name="operator",
            token_hash=hash_token("fixture-only-token"),
            is_active=True,
        )
    assert _access(site, {"Authorization": "Bearer fixture-only-token"}).status_code == 403
    assert _access(site, {"Cookie": "session=bad-signature"}).status_code == 401
    turn = _turn(site, session)
    with closing(Storage(site.db)) as storage:
        storage.update_user_active(user_id, False)
    assert _generate(site, turn).status_code == 403
    assert _access(site, session).status_code == 401
    with closing(Storage(site.db)) as storage:
        storage.update_user_active(user_id, True)
        storage._conn.execute(
            "ALTER TABLE reg_prod_turns ADD CONSTRAINT force_billing_rollback CHECK (NOT charged)"
        )
        storage._conn.commit()
    assert _generate(site, turn).status_code == 503
    assert _quota(site, session)["used"] == 0
    site.model.assert_not_called()
    with closing(Storage(site.db)) as storage:
        with storage.transaction():
            storage._conn.execute(
                "ALTER TABLE reg_prod_turns DROP CONSTRAINT force_billing_rollback"
            )
            storage._conn.execute(
                "UPDATE reg_prod_turns SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' WHERE token_hash = ?",
                (hash_token(turn),),
            )
    assert _generate(site, turn).status_code == 401
    replacement = _turn(site, session)
    site.binding.side_effect = ValueError("fixture missing model binding")
    assert _generate(site, replacement).status_code == 503
    assert _quota(site, session)["used"] == 0
    site.model.assert_not_called()
    site.binding.side_effect = None
    site.model.side_effect = TimeoutError
    assert _generate(site, replacement).status_code == 503
    assert _quota(site, session)["used"] == 1
    assert _generate(site, replacement).status_code == 503
    assert _quota(site, session)["used"] == 1
    assert site.model.call_count == 2

    tomorrow = (date.fromisoformat(chat._today_utc()) + timedelta(days=1)).isoformat()
    monkeypatch.setattr(chat, "_today_utc", lambda: tomorrow)
    site.model.side_effect = None
    assert _generate(site, _turn(site, session)).status_code == 200
    with closing(Storage(site.db)) as storage:
        assert storage.get_ai_chat_quota_used(tomorrow, user_id=user_id) == 1


@pytest.mark.parametrize(
    ("role", "limit", "used"), [("premium", 50, 1), ("operator", 200, 1), ("admin", 999999, 0)]
)
def test_reg_prod_role_uses_the_site_quota(site, role, limit, used):
    _, session = _account(site, role)
    assert _generate(site, _turn(site, session)).status_code == 200
    quota = _quota(site, session)
    assert (quota["limit"], quota["used"]) == (limit, used)


def test_reg_prod_only_rate_limits_new_model_turns(site, monkeypatch):
    from ai_actuarial.api.middleware import rate_limit

    monkeypatch.setitem(rate_limit.ROLE_RATE_LIMITS, "registered", 1)
    site.app.add_middleware(RateLimitMiddleware, enabled=True, store=RateLimitStore())
    _, session = _account(site)
    turn = _turn(site, session)
    assert _access(site, session).status_code == 429
    assert _access(site, session, "GET", "/reg_prod/us").status_code == 204
    assert _generate(site, turn).status_code == 200


def test_two_site_databases_keep_turns_and_quotas_separate(site, tmp_path):
    overseas_db = postgres_url_for_path(tmp_path / "overseas")
    overseas_app = FastAPI()
    overseas_app.state.database = overseas_app.state.db_path = overseas_db
    overseas_app.state.fastapi_session_secret = "separate-site-session"
    overseas_app.include_router(reg_prod.router)
    overseas_app.include_router(auth.router, prefix="/api")
    overseas = SimpleNamespace(app=overseas_app, db=overseas_db)
    _, domestic_session = _account(site)
    _, overseas_session = _account(overseas)
    domestic_turn = _turn(site, domestic_session)
    assert _generate(overseas, domestic_turn).status_code == 401
    assert _access(overseas, domestic_session).status_code == 401
    assert _generate(site, domestic_turn).status_code == 200
    assert _quota(site, domestic_session)["used"] == 1
    assert _quota(overseas, overseas_session)["used"] == 0
