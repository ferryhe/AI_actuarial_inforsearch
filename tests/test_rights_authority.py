"""Exercise the private site/read path against a synthetic authority and isolated PostgreSQL."""

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from ai_actuarial import rights_site
from ai_actuarial.rights_capture import digest
from ai_actuarial.rights_hub import RightsPending, projection_page
from ai_actuarial.storage import Storage
from tests import test_rights_hub
from tests.test_rights_hub import HTML, PAGE, captured, entry

ledger = test_rights_hub.ledger


@pytest.fixture
def channel(ledger, tmp_path, monkeypatch):
    from ai_actuarial import rights_authority, rights_client
    from tests.postgres_helpers import postgres_url_for_path

    tokens = {site: secrets.token_urlsafe(32) for site in ("china", "overseas")}
    token = tmp_path / "site_token"
    token.write_text(tokens["china"], encoding="ascii")
    grants = entry()
    grants["channels"] += [
        dict(
            target=site,
            actions=["convert", "title"],
            language="zh",
            audience="internal",
            basis_ref="private approval",
        )
        for site in tokens
    ]
    grants["channels"].append(
        dict(
            target="synthetic",
            actions=["infer", "send_text"],
            base_url="https://example.invalid/private-endpoint",
            language="zh",
            audience="internal",
            basis_ref="internal evidence",
        )
    )
    record = captured(ledger, grants, HTML)
    storage = Storage(postgres_url_for_path(tmp_path / "site"))
    monkeypatch.delenv("CONTENT_HUB_DATABASE_URL", raising=False)
    monkeypatch.setenv("IAA_RIGHTS_SITE", "china")
    monkeypatch.setenv("IAA_RIGHTS_SOCKET", "/run/iaa607-authority/authority.sock")
    monkeypatch.setenv("IAA_RIGHTS_TOKEN_FILE", str(token))

    def sync():
        return rights_site.apply_projection(
            {
                "schema_version": 1,
                "target": "china",
                "events": projection_page(
                    0, database_url=ledger.database_url, schema=ledger.schema, target="china"
                ),
            },
            storage_factory=lambda: Storage(postgres_url_for_path(tmp_path / "site")),
        )

    calls = []

    def no_site_database():
        pytest.fail("a configured site must not use a Hub database connection")

    with closing(storage), TestClient(rights_authority.create_service(ledger, tokens)) as client:

        def send(path, token_value, operation, payload):
            assert path == "/run/iaa607-authority/authority.sock"
            request = json.dumps(payload)
            assert all(
                marker not in request
                for marker in (
                    PAGE,
                    "https://",
                    "private-endpoint",
                    HTML.decode(),
                    "private approval",
                    str(tmp_path),
                )
            )
            calls.append((operation, payload))
            reply = client.post(
                "/v1/" + operation, headers={"Authorization": "Bearer " + token_value}, json=payload
            )
            assert not any(
                marker in reply.text
                for marker in (
                    PAGE,
                    "private approval",
                    "reviewer_ref",
                    "private-endpoint",
                    str(tmp_path),
                )
            )
            return reply.status_code, reply.json()

        monkeypatch.setattr(rights_client, "_post", send)
        monkeypatch.setattr(rights_site, "Hub", no_site_database)
        assert sync()["authority_current"] is True
        yield storage, record, sync, client, tokens, calls


def counts(ledger):
    with ledger.transaction() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM rights_tasks), (SELECT count(*) FROM rights_decisions), (SELECT count(*) FROM rights_controls), (SELECT count(*) FROM rights_entries)"
        )
        return cursor.fetchone()


def test_only_the_local_service_journals_used_rights(channel, ledger):
    storage, row, sync, _, _, calls = channel
    inputs = [(PAGE, row["sha256"])]
    assert not rights_site.require(storage, [("https://example.invalid/legacy", None)], ["convert"])
    assert calls[-1][0] == "enrolled"
    assert counts(ledger) == (0, 0, 0, 1)

    def checked(_):
        with closing(Storage(storage.db_path)) as reader:
            return rights_site.require(reader, inputs, ["convert"], expected_site="china")

    assert checked(0) and checked(1)
    assert calls[-1][0] == "require"
    assert counts(ledger) == (1, 1, 0, 1)
    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(checked, range(8)))
    assert counts(ledger) == (1, 1, 0, 1)
    for options in (
        dict(language="en"),
        dict(audience="public"),
        dict(target="overseas"),
        dict(expected_site="overseas"),
        dict(expected_revision=1),
    ):
        with pytest.raises(RightsPending):
            rights_site.require(storage, inputs, ["convert"], **options)
    assert counts(ledger) == (1, 1, 0, 1)
    ledger.stop("demo", "withdrawal", "current stop", {"target": "china"})
    with pytest.raises(RightsPending):
        checked(2)
    assert sync()["authority_current"]
    with pytest.raises(RightsPending):
        checked(3)
    assert counts(ledger) == (1, 1, 1, 1)


def test_private_surface_returns_no_rows_or_write_methods(channel, ledger):
    storage, row, _, client, tokens, calls = channel
    assert rights_site.require(storage, [(PAGE, row["sha256"])], ["convert"])
    payload = calls[-1][1]

    def post(operation="require", body=payload, site="china"):
        return client.post(
            "/v1/" + operation, headers={"Authorization": "Bearer " + tokens[site]}, json=body
        )

    assert post(site="overseas").status_code != 200
    assert client.post("/v1/require", json=payload).status_code != 200
    for op in (
        "sql",
        "register",
        "review",
        "release",
        "stop",
        "sync",
        "inspect",
        "before_save",
        "decide",
        "tasks",
        "controls",
        "ddl",
    ):
        assert post(op).status_code == 404
    for field in (
        "sql",
        "raw",
        "url",
        "review",
        "decision",
        "schema",
        "database_url",
        "conditions",
        "basis_ref",
        "approval",
        "evidence",
    ):
        reply = post(body={**payload, field: "private-original-or-path"})
        assert reply.status_code != 200 and "private-original-or-path" not in reply.text
    for patch in (
        {"revision": True},
        {"actions": ["unknown"]},
        {"inputs": []},
        {"target": "overseas"},
        {"language": "unknown"},
        {"actions": ["convert", "convert"]},
    ):
        assert post(body={**payload, **patch}).status_code != 200
    for key, value in (
        ("url_key", digest(PAGE + "changed")),
        ("sha256", "f" * 64),
        ("evidence_version", "a" * 32),
        ("text", "private"),
    ):
        assert (
            post(body={**payload, "inputs": [{**payload["inputs"][0], key: value}]}).status_code
            != 200
        )
    assert counts(ledger) == (1, 1, 0, 1)


def test_live_channel_hash_and_stop_bound_to_caller(channel, ledger):
    storage, row, sync, *_ = channel

    def infer(addr):
        return rights_site.require(
            storage,
            [(PAGE, row["sha256"])],
            ["infer", "send_text"],
            target="synthetic",
            base_url=addr,
        )

    assert infer("https://example.invalid/private-endpoint/")
    with pytest.raises(RightsPending):
        infer("https://wrong.invalid/private-endpoint")
    ledger.stop("demo", "withdrawal", "stop only this site", {"target": "china"})
    sync()
    with pytest.raises(RightsPending):
        infer("https://example.invalid/private-endpoint")


def test_partial_configuration_or_unavailable_service_never_authorizes(channel, monkeypatch):
    from ai_actuarial import rights_client

    storage, row, sync, _, _, calls = channel
    inputs = [(PAGE, row["sha256"])]
    assert rights_site.require(storage, inputs, ["convert"])
    successful = calls[-1]
    with pytest.raises(RightsPending):
        rights_site.acquisition(storage, PAGE, ["read_page", "save"], raw=HTML)
    assert not any("raw" in payload for _, payload in calls)

    def offline(*args):
        raise TimeoutError()

    monkeypatch.setattr(rights_client, "_post", offline)
    assert sync()["authority_current"] is False
    with pytest.raises(RightsPending):
        rights_site.require(storage, inputs, ["convert"])
    monkeypatch.delenv("IAA_RIGHTS_TOKEN_FILE")
    with pytest.raises(RightsPending):
        rights_site.require(storage, inputs, ["convert"])
    assert successful[0] == "require"


def test_partial_private_configuration_is_not_a_legacy_database(ledger, tmp_path, monkeypatch):
    from tests.postgres_helpers import postgres_url_for_path

    monkeypatch.delenv("CONTENT_HUB_DATABASE_URL", raising=False)
    monkeypatch.setenv("IAA_RIGHTS_SITE", "china")
    with closing(Storage(postgres_url_for_path(tmp_path / "no-projection"))) as storage:
        with pytest.raises(RightsPending):
            rights_site.require(storage, [(PAGE, None)], ["convert"])


def test_missing_projection_and_late_reply_do_not_count_as_current(
    channel, ledger, tmp_path, monkeypatch
):
    from ai_actuarial import rights_client
    from tests.postgres_helpers import postgres_url_for_path

    storage, row, sync, _, _, _ = channel
    inputs = [(PAGE, row["sha256"])]
    with (
        closing(Storage(postgres_url_for_path(tmp_path / "unbound"))) as unbound,
        pytest.raises(RightsPending),
    ):
        rights_site.require(unbound, inputs, ["convert"])
    original = rights_client._post
    seen = []

    def remember(*args):
        response = original(*args)
        seen.append(response)
        return response

    monkeypatch.setattr(rights_client, "_post", remember)
    assert rights_site.require(storage, inputs, ["convert"])
    prior = seen[-1]
    ledger.stop(PAGE, "withdrawal", "newer stop")
    assert sync()["authority_current"]
    monkeypatch.setattr(rights_client, "_post", lambda *args: prior)
    with pytest.raises(RightsPending):
        rights_site.require(storage, inputs, ["convert"])


def test_withdrawal_evidence_keys_and_time_dont_release_a_stop(ledger):
    from datetime import timedelta

    from ai_actuarial import rights
    from ai_actuarial import rights_withdrawal as audit

    row = captured(ledger)
    wanted = rights.request("create_summary", "local", "zh")
    assert ledger.decide([(PAGE, row["sha256"])], wanted)["execute"]
    revision = ledger.stop("demo", "withdrawal", "synthetic")
    before = counts(ledger)
    report = audit.readback(ledger, revision, [])
    assert (
        report["status"] == "pending"
        and report["publication_paused"]
        and not report["report_to_owner"]
    )
    assert len(report["checks"]) == len(audit.CHANNELS) * 4
    assert PAGE not in json.dumps(report) and row["evidence"]["evidence_version"] in json.dumps(
        report
    )
    start = rights._instant(report["recorded_at"])
    clock = start + timedelta(minutes=30)
    facts = [
        {
            **check,
            "outcome": "blocked",
            "observed_at": (start + timedelta(minutes=2)).isoformat(),
            "receipt_sha256": digest(check),
        }
        for check in report["checks"]
    ]
    scope = report["scope"]
    keys = [{key: report["checks"][0][key] for key in ("url_key", "sha256", "evidence_version")}]

    def outcome(observations, now=clock):
        return audit.evaluate(revision, start, scope, keys, observations, now)

    assert outcome(facts)["status"] == "verified"
    partial = outcome(facts[:-1])
    assert partial["report_to_owner"] and partial["status"] == "overdue"
    assert partial["unconfirmed"] == 1
    missing = facts[-1]
    for change in (
        {"withdrawal": revision + 1},
        {"sha256": "f" * 64},
        {"evidence_version": "a" * 32},
        {"site": "china"},
        {"language": "zh"},
        {"outcome": "unavailable"},
        {"outcome": "visible"},
        {"observed_at": (start - timedelta(seconds=1)).isoformat()},
    ):
        result = outcome([*facts[:-1], {**missing, **change}])
        assert result["report_to_owner"]
    late_time = clock + timedelta(seconds=3)
    late = outcome([*facts[:-1], {**missing, "observed_at": late_time.isoformat()}], late_time)
    assert late["status"] == "overdue" and late["late"] == 1 and late["publication_paused"]
    assert late["report_to_owner"]
    assert not ledger.decide([(PAGE, row["sha256"])], wanted)["execute"]
    assert counts(ledger) == before


def test_narrow_stop_keeps_other_targets_and_channels_independent(ledger):
    from ai_actuarial import rights_withdrawal as audit

    captured(ledger)
    revision = ledger.stop(
        PAGE, "withdrawal", "targeted", {"target": "china", "language": "en", "action": "download"}
    )
    report = audit.readback(ledger, revision, [])
    assert {(item["site"], item["language"], item["channel"]) for item in report["checks"]} == {
        ("china", "en", channel) for channel in ("native", "original", "cache")
    }


def test_unrelated_withdrawal_does_not_revoke_another_current_binding(channel, ledger):
    storage, row, sync, *_ = channel
    second = ledger.entry(PAGE)
    other = PAGE + "another"
    current = captured(
        ledger, {**second, "url": other, "native_id": "another"}, HTML.replace(b"IAA", b"Society")
    )
    original_revision = sync()["rights_revision"]

    def allowed(item):
        return rights_site.require(
            storage,
            [(item["url"], item["sha256"])],
            ["convert"],
            expected_revision=original_revision,
        )

    assert allowed(row) and allowed(current)
    ledger.stop(PAGE, "withdrawal", "A only", {"target": "china"})
    with pytest.raises(RightsPending):
        allowed(row)
    assert allowed(current)
    latest = sync()
    assert latest["rights_revision"] > original_revision and latest["authority_current"]
    assert allowed(current)
    with pytest.raises(RightsPending):
        allowed(row)
    with pytest.raises(RightsPending):
        rights_site.require(
            storage,
            [(other, current["sha256"])],
            ["convert"],
            expected_revision=latest["rights_revision"] + 1,
        )
    ledger.inspect(other, HTML.replace(b"IAA", b"Society"), recheck=True)
    with pytest.raises(RightsPending):
        allowed(current)


def test_pre_addon_restore_is_not_a_trusted_empty_registry(ledger, monkeypatch, tmp_path):
    from ai_actuarial import rights_authority
    from tests.postgres_helpers import postgres_url_for_path

    tokens = {site: secrets.token_urlsafe(32) for site in ("china", "overseas")}
    with TestClient(rights_authority.create_service(ledger, tokens)) as client:
        body = dict(schema_version=1, site="china", nonce="a" * 32)
        for operation, payload in [
            ("revision", body),
            ("enrolled", {**body, "keys": [digest(PAGE)]}),
        ]:
            response = client.post(
                "/v1/" + operation,
                json=payload,
                headers={"Authorization": "Bearer " + tokens["china"]},
            )
            assert response.status_code == 503
    for name in (
        "IAA_RIGHTS_SITE",
        "IAA_RIGHTS_SOCKET",
        "IAA_RIGHTS_TOKEN_FILE",
        "CONTENT_HUB_DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    with closing(Storage(postgres_url_for_path(tmp_path / "unbound"))) as unbound:
        assert rights_site.require(unbound, [(PAGE, None)], ["convert"]) == []


def test_service_reuses_only_a_connection_and_recovers_after_disconnect(ledger, monkeypatch):
    from ai_actuarial import rights_authority

    captured(ledger)
    tokens = {site: secrets.token_urlsafe(32) for site in ("china", "overseas")}
    connections = []
    connect = ledger.connect

    def counted():
        connections.append(connect())
        return connections[-1]

    monkeypatch.setattr(ledger, "connect", counted)
    with TestClient(rights_authority.create_service(ledger, tokens)) as client:

        def revision():
            reply = client.post(
                "/v1/revision",
                json={"schema_version": 1, "site": "china", "nonce": secrets.token_hex(16)},
                headers={"Authorization": "Bearer " + tokens["china"]},
            )
            return reply.json()["result"]

        assert revision() == revision() == 2
        assert len(connections) == 1
        assert connections[0].get_transaction_status() == 0
        with monkeypatch.context() as mp:
            mp.setattr(ledger, "connect", connect)
            ledger.stop(PAGE, "withdrawal", "test")
        assert revision() == 3
        connections[0].close()
        assert revision() == 3
        assert len(connections) == 2
    assert all(conn.closed for conn in connections)


def test_withdrawal_command_keeps_overdue_visible_and_uses_the_real_clock(
    ledger, monkeypatch, capsys, tmp_path
):
    from datetime import UTC, datetime, timedelta

    from ai_actuarial import local_collection_runtime as runtime
    from ai_actuarial import rights_withdrawal as audit

    captured(ledger)
    revision = ledger.stop(
        PAGE, "withdrawal", "fixture", {"target": "china", "language": "zh", "action": "download"}
    )
    monkeypatch.setattr(runtime, "_connection_url", lambda _: None)
    monkeypatch.setattr(audit, "Hub", lambda _: ledger)
    # The clock is injected only in this synthetic test. No CLI argument can shift the deadline.
    actual = audit.evaluate

    def elapsed(revision, start, scope, bindings, observations, now):
        return actual(revision, start, scope, bindings, observations, now + timedelta(minutes=30))

    monkeypatch.setattr(audit, "evaluate", elapsed)
    args = ["--hub-connection-file", "not-a-real-file", "--revision", str(revision), "--json"]
    assert audit.main(args) == 2
    missing = json.loads(capsys.readouterr().out)
    assert (
        missing["status"] == "overdue"
        and missing["unconfirmed"] == 3
        and missing["report_to_owner"]
    )
    receipts = tmp_path / "synthetic.json"
    receipts.write_text(
        json.dumps(
            [
                {
                    **item,
                    "observed_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
                    "receipt_sha256": digest(item),
                    "outcome": "blocked",
                }
                for item in missing["checks"]
            ]
        ),
        encoding="utf-8",
    )
    assert audit.main([*args, "--receipt-file", str(receipts)]) == 2
    late = json.loads(capsys.readouterr().out)
    assert late["late"] == 3 and late["publication_paused"] and late["report_to_owner"]


def test_existing_snapshot_stops_when_current_site_permission_expires(channel, ledger):
    storage, row, *_ = channel
    inputs = [(PAGE, row["sha256"])]
    assert rights_site.require(storage, inputs, ["convert"])
    registration = ledger.entry(PAGE)
    for grant in registration["channels"]:
        if grant["target"] == "china":
            grant["valid_until"] = "2020-01-01T00:00:00Z"
    ledger.register(registration)
    with pytest.raises(RightsPending):
        rights_site.require(storage, inputs, ["convert"])
    assert counts(ledger) == (1, 1, 0, 1)
