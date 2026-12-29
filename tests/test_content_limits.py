from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from threading import Barrier, Event, Timer
from urllib.parse import quote
from uuid import uuid4

import anyio
import psycopg2
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from ai_actuarial.api import content_limits
from ai_actuarial.api.app import create_app
from ai_actuarial.api.content_limits import RULES, Access, ContentLimitExceeded, ContentLimits
from ai_actuarial.api.routers import article_interpretations
from ai_actuarial.postgres import (
    POSTGRES_SCHEMA_VERSION,
    DatabaseConfig,
    DatabaseConnectionError,
    postgresql_schema_status,
)
from ai_actuarial.storage import Storage
from tests.test_fastapi_auth_endpoints import (
    PDF_BYTES,
    _build_test_client,
    _make_session_cookie,
    _reset_rate_limit_store_buckets,
)

ALPHA = "https://alpha.example/doc-a.pdf"
BETA = "https://example.test/second%20document.pdf"
ALIAS = "https://example.test/alias"
EMPTY = "https://example.test/empty"
ORIGINAL = "/api/rag/files/preview/raw"
PREVIEW = "/api/rag/files/preview"
DAY = 1_800_057_600
BUILD = "b" * 40
SECRET = b"content-limit-test-key-content-limit"
LINUX_METER = pytest.mark.skipif(sys.platform != "linux", reason="Linux TCP meter reuse")


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _markdown(url):
    return f"/api/files/{quote(url, safe='')}/markdown"


def _rules(**overrides):
    return {operation: overrides.get(operation, windows) for operation, windows in RULES.items()}


def _rows(quota, sql, args=None):
    with quota.connection() as storage:
        return [tuple(row) for row in storage._conn.execute(sql, args).fetchall()]


def _backend_pid(storage):
    return storage._conn.execute("SELECT pg_backend_pid()").fetchone()[0]


def _active_meter_pids(database, pids):
    probe = Storage.open_existing(database)
    try:
        return {
            row[0]
            for row in probe._conn.execute(
                "SELECT pid FROM pg_stat_activity WHERE pid=ANY(?)", (list(pids),)
            ).fetchall()
        }
    finally:
        probe.close()


@pytest.fixture
def api(tmp_path, monkeypatch):
    if not os.getenv("POSTGRES_TEST_URL"):
        pytest.skip("Requires isolated PG16")
    monkeypatch.setenv("CONTENT_LIMIT_SITE", "china")
    monkeypatch.setenv("CONTENT_LIMIT_KEY", SECRET.decode())
    monkeypatch.setenv("BUILD_GIT_SHA", BUILD)
    monkeypatch.setenv("CONTENT_LIMIT_MODE", "observe")
    monkeypatch.setenv("ENABLE_RATE_LIMITING", "true")
    _reset_rate_limit_store_buckets()
    _, app, seed = _build_test_client(tmp_path, monkeypatch)
    quota = app.state.content_limits
    quota.now = lambda: DAY + 100
    with quota.connection() as storage:
        for index, (url, body) in enumerate(
            ((BETA, b"%PDF-1.5\nZ"), (ALIAS, PDF_BYTES), (EMPTY, b""))
        ):
            path = tmp_path / "files" / f"test-{index}.pdf"
            path.write_bytes(body)
            storage.insert_file(
                url=url,
                sha256=hashlib.sha256(body).hexdigest(),
                title=str(index),
                source_site="example.test",
                source_page_url="https://example.test/",
                original_filename=path.name,
                local_path=str(path),
                bytes=len(body),
                content_type="application/pdf",
            )
            storage.update_file_markdown(
                url, " " + ("\n" if not body else "Fixture content"), "manual"
            )
    with TestClient(app, client=("198.51.100.10", 52000)) as client:
        yield client, app, seed, quota


@LINUX_METER
def test_meter_connections_are_exclusive_and_idle_capacity_never_blocks(api):
    *_, quota = api
    with quota.connection() as first:
        cached_pid = _backend_pid(first)
        descriptor = first._conn._connection.fileno()
        assert not os.get_blocking(descriptor)
    with quota.connection() as repeat:
        assert _backend_pid(repeat) == cached_pid
        assert not os.get_blocking(descriptor)

    barrier = Barrier(3)

    def borrow():
        with quota.connection() as storage:
            pid = _backend_pid(storage)
            barrier.wait(timeout=5)
            return pid

    with ThreadPoolExecutor(max_workers=3) as workers:
        futures = [workers.submit(borrow) for _ in range(3)]
        pids = {future.result(timeout=7) for future in futures}
    assert len(pids) == 3 and cached_pid in pids
    assert len(_active_meter_pids(quota.database, pids)) == 2


@LINUX_METER
def test_stale_meter_connection_replaced_before_http_admission(api):
    client, _, seed, quota = api
    quota.mode = "enforce"
    with quota.connection() as storage:
        dead_pid = _backend_pid(storage)
    admin = Storage.open_existing(quota.database)
    try:
        assert admin._conn.execute("SELECT pg_terminate_backend(?, 1000)", (dead_pid,)).fetchone()[
            0
        ]
    finally:
        admin.close()

    response = client.get(_markdown(ALPHA), headers={"X-Auth-Token": seed["admin_token"]})
    assert response.status_code == 200, response.text
    assert _rows(
        quota, "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE delivered"
    ) == [(1,)]
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_keys WHERE width=15") == [
        (1,)
    ]
    assert _rows(quota, "SELECT pg_backend_pid()")[0][0] != dead_pid
    assert quota.faults == 0


@LINUX_METER
@pytest.mark.parametrize(("mode", "status"), [("observe", 200), ("enforce", 503)])
def test_stale_meter_connection_replacement_failure_keeps_mode_behavior(
    api, monkeypatch, mode, status
):
    client, _, seed, quota = api
    quota.mode = mode
    with quota.connection() as storage:
        assert storage._conn.execute("SHOW statement_timeout").fetchone()[0] == "3s"
        dead_pid = _backend_pid(storage)
    admin = Storage.open_existing(quota.database)
    try:
        assert admin._conn.execute("SELECT pg_terminate_backend(?, 1000)", (dead_pid,)).fetchone()[
            0
        ]
    finally:
        admin.close()
    connect = Storage.open_existing

    def failed_replacement(cls, database, **kwargs):
        if database is quota.bounded_database:
            raise DatabaseConnectionError("synthetic reconnect outage")
        return connect(database, **kwargs)

    headers = {"X-Auth-Token": seed["admin_token"]}
    with monkeypatch.context() as outage:
        outage.setattr(Storage, "open_existing", classmethod(failed_replacement))
        response = client.get(_markdown(ALPHA), headers=headers)
        assert response.status_code == status, response.text
    assert quota.faults > 0
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_events") == [(0,)]
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    assert _rows(
        quota, "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE delivered"
    ) == [(1,)]


@LINUX_METER
def test_unanswered_meter_probe_reconnects_before_http_admission(api, monkeypatch):
    client, _, seed, quota = api
    quota.mode = "enforce"
    with quota.connection() as storage:
        old_pid = _backend_pid(storage)
        old_connection = storage._conn
    execute = type(old_connection).execute
    stalled = []

    def execute_with_stalled_probe(connection, sql, parameters=None):
        if connection is old_connection and sql == "SELECT 1":
            assert not os.get_blocking(connection._connection.fileno())
            stalled.append(connection)
            return execute(connection, "SELECT pg_sleep(10)")
        return execute(connection, sql, parameters)

    monkeypatch.setattr(type(old_connection), "execute", execute_with_stalled_probe)
    monkeypatch.setattr(content_limits, "METER_PROBE_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()
    response = client.get(_markdown(ALPHA), headers={"X-Auth-Token": seed["admin_token"]})
    assert response.status_code == 200, response.text
    assert time.monotonic() - started < 2.5
    assert stalled == [old_connection] and old_connection._connection.closed
    assert _rows(quota, "SELECT pg_backend_pid()")[0][0] != old_pid
    assert _rows(quota, "SELECT delivered, lease_until FROM ai_actuarial_content_limit_events") == [
        (True, None)
    ]
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_keys WHERE width=15") == [
        (1,)
    ]
    assert quota.faults == 0


@LINUX_METER
def test_meter_probe_joins_firing_watchdog_before_switching_connections(api, monkeypatch):
    *_, quota = api
    with quota.connection() as storage:
        old_pid = _backend_pid(storage)
        old_connection = storage._conn
    firing = Event()
    instances = []

    class RacingTimer(Timer):
        def __init__(self, _interval, interrupt):
            self.allow_interrupt = Event()

            def interrupt_after_success():
                firing.set()
                assert self.allow_interrupt.wait(2)
                interrupt()

            super().__init__(0, interrupt_after_success)
            instances.append(self)

        def start(self):
            super().start()
            assert firing.wait(2)

        def cancel(self):
            self.allow_interrupt.set()
            super().cancel()

    with monkeypatch.context() as race:
        race.setattr(content_limits, "Timer", RacingTimer)
        with quota.connection() as replacement:
            replacement_pid = _backend_pid(replacement)
            assert replacement_pid != old_pid
            assert len(instances) == 1 and not instances[0].is_alive()
            assert old_connection._connection.closed
    with quota.connection() as cached:
        assert _backend_pid(cached) == replacement_pid


def test_meter_without_supported_socket_deadline_uses_short_connections(api, monkeypatch):
    *_, quota = api
    fresh = ContentLimits(quota.database, quota.site, quota.secret, "observe", "")
    monkeypatch.setattr(content_limits, "SUPPORTS_METER_SOCKET_DEADLINE", False)
    with fresh.reuse_connections():
        with fresh.connection() as first:
            first_pid = _backend_pid(first)
        with fresh.connection() as second:
            second_pid = _backend_pid(second)
        assert first_pid != second_pid and fresh._meter_cache is None
        assert not _active_meter_pids(quota.database, {first_pid, second_pid})


def test_meter_does_not_retain_connection_with_open_transaction(api):
    *_, quota = api
    with quota.connection() as storage:
        dirty_pid = _backend_pid(storage)
        storage._conn.execute("BEGIN")
        storage._conn.execute(
            "INSERT INTO ai_actuarial_content_limit_keys VALUES ('read','pending',15,0,'pending')"
        )
    assert not _active_meter_pids(quota.database, {dirty_pid})
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_keys") == [(0,)]


@LINUX_METER
def test_meter_lifespan_closes_idle_and_late_returns_and_ignores_other_pid(api, monkeypatch):
    *_, parent = api
    app = create_app()
    quota = app.state.content_limits
    with quota.connection() as storage:
        outside_pid = _backend_pid(storage)
    assert not _active_meter_pids(parent.database, {outside_pid})
    with ExitStack() as leases:
        with TestClient(app):
            borrowed = _backend_pid(leases.enter_context(quota.connection()))
            with quota.connection() as storage:
                idle = _backend_pid(storage)
            with monkeypatch.context() as child:
                child.setattr(content_limits, "getpid", lambda: os.getpid() + 1)
                with quota.connection() as storage:
                    child_pid = _backend_pid(storage)
                assert child_pid not in {borrowed, idle}
                assert not _active_meter_pids(parent.database, {child_pid})
        assert _active_meter_pids(parent.database, {borrowed, idle}) == {borrowed}
        with TestClient(app):
            leases.close()
            assert not _active_meter_pids(parent.database, {borrowed, idle})
            with quota.connection() as storage:
                assert _backend_pid(storage) not in {borrowed, idle}


def test_meter_lock_timeout_releases_transaction_and_does_not_retry_write(api):
    client, _, seed, quota = api
    quota.mode = "enforce"
    headers = {"X-Auth-Token": seed["admin_token"]}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with quota.connection() as blocker, blocker.transaction():
            blocker._conn.execute(
                "LOCK TABLE ai_actuarial_content_limit_keys IN ACCESS EXCLUSIVE MODE"
            )
            result = pool.submit(client.get, _markdown(ALPHA), headers=headers).result(timeout=5)
            assert result.status_code == 503 and result.headers["retry-after"] == "5"
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_events") == [(0,)]
    assert quota.faults == 1
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    assert _rows(
        quota, "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE delivered"
    ) == [(1,)]


def test_observe_counts_full_cross_route_content_and_original_bytes(api, monkeypatch):
    client, app, seed, quota = api
    headers = {"Authorization": f"Bearer {seed['admin_token']}"}
    result = client.get("/api/files/detail", params={"url": ALPHA}, headers=headers)
    file_id = _rows(quota, "SELECT id FROM files WHERE url=?", (ALPHA,))[0][0]
    assert result.json()["file"]["markdown_content"].startswith("# Alpha")
    assert (
        client.get("/api/files/detail", params={"file_id": file_id}, headers=headers).status_code
        == 200
    )
    assert (
        client.get(
            "/api/files/detail", params={"url": ALPHA, "view": "compact"}, headers=headers
        ).status_code
        == 200
    )
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    assert client.get(PREVIEW, params={"file_url": ALPHA}, headers=headers).status_code == 200

    zh = {
        "reader_eligible": True,
        "file_url": ALPHA,
        "interpretation_id": "a",
        "body_markdown_zh": "全文",
    }
    en = {"file_url": ALPHA, "interpretation_id": "b", "body_markdown_en": "Full interpretation"}
    monkeypatch.setattr(
        article_interpretations, "read_interpretations", lambda *args, **kwargs: [zh]
    )
    monkeypatch.setattr(
        article_interpretations, "read_english_interpretations", lambda *args, **kwargs: [en]
    )
    path = "/api/article-interpretations"
    assert client.get(path, params={"file_url": ALPHA, "locale": "zh"}).json()["interpretations"][
        0
    ]["truncated"]
    assert (
        client.get(path, params={"file_url": ALPHA, "locale": "zh"}, headers=headers).status_code
        == 200
    )
    assert (
        client.get(
            path, params={"interpretation_id": "b", "locale": "en"}, headers=headers
        ).status_code
        == 200
    )

    original_params = {"file_url": ALPHA}
    assert client.head(ORIGINAL, params=original_params, headers=headers).status_code == 200
    assert (
        client.get(
            ORIGINAL, params=original_params, headers={**headers, "Range": "bad"}
        ).status_code
        == 400
    )
    assert (
        client.get(
            ORIGINAL, params=original_params, headers={**headers, "Range": "bytes=999-1000"}
        ).status_code
        == 416
    )
    ranged = client.get(ORIGINAL, params=original_params, headers={**headers, "Range": "bytes=0-4"})
    assert ranged.status_code == 206 and ranged.content == PDF_BYTES[:5]
    multipart = client.get(
        ORIGINAL, params=original_params, headers={**headers, "Range": "bytes=0-2, 8-12"}
    )
    assert (
        multipart.status_code == 206 and "multipart/byteranges" in multipart.headers["content-type"]
    )
    uncached = client.get(
        ORIGINAL,
        params=original_params,
        headers={**headers, "Range": "bytes=0-4", "If-Range": "bad"},
    )
    assert uncached.status_code == 200 and uncached.content == PDF_BYTES
    assert uncached.headers["cache-control"] == "private, no-store"

    for url, expected_bytes in (
        (ALPHA, PDF_BYTES),
        (ALIAS, PDF_BYTES),
        (BETA, b"%PDF-1.5\nZ"),
        (EMPTY, b""),
    ):
        download = client.get("/api/download", params={"url": url}, headers=headers)
        assert download.status_code == 200 and download.content == expected_bytes
        assert download.headers["content-disposition"].startswith("attachment;")
    assert client.get(PREVIEW, params={"file_url": EMPTY}, headers=headers).status_code == 200
    assert client.get(_markdown(EMPTY), headers=headers).status_code == 200
    assert client.get(_markdown(ALPHA)).status_code == 401
    assert (
        client.get(_markdown(ALPHA), headers={"X-Auth-Token": seed["guest_token"]}).status_code
        == 403
    )
    assert client.get(_markdown("https://example.test/missing"), headers=headers).status_code == 404
    assert (
        client.get("/api/files/detail", params={"file_id": -1}, headers=headers).status_code == 400
    )
    assert (
        client.get(f"/api/files/{quote(ALPHA, safe='')}/chunk-sets", headers=headers).status_code
        == 200
    )

    token_id = _rows(quota, "SELECT id FROM auth_tokens WHERE group_name='admin'")[0][0]
    client.cookies.set("session", _make_session_cookie(app, {"auth_token_id": token_id}))
    assert client.get(_markdown(ALPHA)).status_code == 200
    assert _rows(
        quota,
        "SELECT operation, width, count(*) FROM ai_actuarial_content_limit_keys GROUP BY 1, 2 ORDER BY 1, 2",
    ) == [
        ("download", 86400, 2),
        ("read", 15, 1),
        ("read", 3600, 1),
        ("read", 86400, 1),
    ]
    assert _rows(
        quota,
        "SELECT operation, count(*) FROM ai_actuarial_content_limit_events WHERE delivered GROUP BY 1 ORDER BY 1",
    ) == [
        ("download", 3),
        ("read", 10),
    ]
    assert (
        postgresql_schema_status(quota.database)["database"]["schema_version"]
        == POSTGRES_SCHEMA_VERSION
    )

    client.cookies.clear()
    query = {"start": _stamp(DAY), "end": _stamp(DAY + 100)}
    assert client.get("/api/metrics/content-limits", params=query).status_code == 401
    quota.now = lambda: DAY + 101
    export = client.get(
        "/api/metrics/content-limits",
        params={"start": query["start"], "end": _stamp(DAY + 101)},
        headers=headers,
    )
    assert export.status_code == 200, export.text
    assert export.json()["mode"] == "observe"
    assert export.json()["windows"][0]["repeat_requests"] == 1
    assert export.json()["egress"][0]["reader_accounts"] == "1"
    assert "198.51.100.10" not in export.text and ALPHA not in export.text


def test_enforcement_preserves_repeats_and_separates_utc_windows_and_subjects(api):
    client, app, seed, quota = api
    quota.mode = "enforce"
    quota.rules = _rules(read={15: 1, 3600: 2, 86400: 3}, download={86400: 1})
    headers = {"X-API-Token": seed["admin_token"]}
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    denial = client.get(_markdown(BETA), headers=headers)
    assert denial.status_code == 429, denial.text
    assert denial.headers["retry-after"] == "5"
    assert denial.json()["error"] == "read_limit_exceeded"
    assert client.get(PREVIEW, params={"file_url": ALPHA}, headers=headers).status_code == 200
    assert client.get(PREVIEW, params={"file_url": EMPTY}, headers=headers).status_code == 200
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200

    client.cookies.set("session", _make_session_cookie(app, {"email_user_id": seed["user_id"]}))
    assert client.get(_markdown(BETA)).status_code == 200
    client.cookies.clear()
    quota.now = lambda: DAY + 105
    assert client.get(_markdown(BETA), headers=headers).status_code == 200
    denial = client.get(_markdown(ALIAS), headers=headers)
    assert denial.status_code == 429 and denial.headers["retry-after"] == "3495"
    quota.now = lambda: DAY + 3600
    assert client.get(_markdown(ALIAS), headers=headers).status_code == 200
    assert client.get("/api/download", params={"url": ALPHA}, headers=headers).status_code == 200
    assert client.get("/api/download", params={"url": ALIAS}, headers=headers).status_code == 200
    denial = client.get("/api/download", params={"url": BETA}, headers=headers)
    assert denial.status_code == 429 and denial.headers["retry-after"] == "82800"

    restarted = ContentLimits(quota.database, quota.site, quota.secret, "observe", "")
    restarted.initialize()
    restarted.mode = "enforce"
    restarted.rules = quota.rules
    restarted.now = quota.now
    app.state.content_limits = restarted
    assert client.get("/api/download", params={"url": BETA}, headers=headers).status_code == 429
    restarted.now = lambda: DAY + 86400
    assert client.get("/api/download", params={"url": BETA}, headers=headers).status_code == 200


def test_chunk_only_counts(api):
    client, _, seed, quota = api
    quota.mode = "enforce"
    quota.rules = _rules(read={15: 1, 3600: 2, 86400: 3})
    headers = {"X-Auth-Token": seed["admin_token"]}
    with quota.connection() as storage:
        profile = storage.create_chunk_profile(name="quota test", chunk_size=200, chunk_overlap=20)
        chunk_set = storage.get_or_create_file_chunk_set(
            file_url=EMPTY,
            profile_id=profile["profile_id"],
            markdown_hash="test-markdown-hash",
        )
        storage.replace_global_chunks(
            chunk_set_id=chunk_set["chunk_set_id"], chunks=[{"content": "chunk only"}]
        )
    chunk_only = client.get(PREVIEW, params={"file_url": EMPTY}, headers=headers)
    assert (
        chunk_only.status_code == 200 and chunk_only.json()["chunks"][0]["content"] == "chunk only"
    )
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 429
    assert _rows(
        quota, "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE delivered"
    ) == [(1,)]


@pytest.mark.parametrize("locale", ["zh", "en"])
def test_management_list_keeps_the_full_payload_and_explicit_reads_use_quota(
    api, monkeypatch, locale
):
    client, app, seed, quota = api
    quota.mode = "enforce"
    quota.rules = _rules(read={15: 1, 3600: 2, 86400: 3})
    headers = {"X-Auth-Token": seed["admin_token"]}
    field = f"body_markdown_{locale}"
    drafts = [
        {
            "reader_eligible": True,
            "file_url": url,
            "interpretation_id": str(index),
            field: "完整内容 / Full interpretation",
        }
        for index, url in enumerate(
            [ALPHA, BETA] + [f"https://example.test/doc-{i}" for i in range(100)]
        )
    ]

    def read_drafts(_db, *, file_url, interpretation_id):
        return [
            draft
            for draft in drafts
            if (
                (not file_url or draft["file_url"] == file_url)
                and (not interpretation_id or draft["interpretation_id"] == interpretation_id)
            )
        ]

    monkeypatch.setattr(
        article_interpretations,
        "read_interpretations" if locale == "zh" else "read_english_interpretations",
        read_drafts,
    )

    path = "/api/article-interpretations"
    listed = client.get(path, params={"locale": locale}, headers=headers)
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["interpretations"]) == 100
    assert all(item[field] == drafts[0][field] for item in listed.json()["interpretations"])
    assert _rows(
        quota, "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE delivered"
    ) == [(0,)]

    assert (
        client.get(path, params={"locale": locale, "file_url": ALPHA}, headers=headers).status_code
        == 200
    )
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    assert (
        client.get(
            path, params={"locale": locale, "interpretation_id": "1"}, headers=headers
        ).status_code
        == 429
    )
    assert client.get(path, params={"locale": locale}, headers=headers).status_code == 200

    client.cookies.set("session", _make_session_cookie(app, {"email_user_id": seed["user_id"]}))
    assert client.get(path, params={"locale": locale}).status_code == 400
    assert client.get(path, params={"locale": locale, "file_url": BETA}).status_code == 200
    assert client.get(path, params={"locale": locale, "interpretation_id": "0"}).status_code == 429
    assert client.get(_markdown(BETA)).status_code == 200


def test_projection_rejects_repeated_unadmitted_documents(api):
    client, _, seed, quota = api
    for index, resource in enumerate([str(index) for index in range(8)] + ["ninth"] * 3):
        quota.finish(
            Access(uuid4().hex, "read", "actor", None, [resource], DAY + index), (1, 20, 200)
        )

    report = client.get(
        "/api/metrics/content-limits",
        params={"start": _stamp(DAY), "end": _stamp(DAY + 60)},
        headers={"X-Auth-Token": seed["admin_token"]},
    ).json()
    short = next(window for window in report["windows"] if window["window_seconds"] == 15)
    assert (short["requests"], short["max_distinct"], short["repeat_requests"]) == (11, 9, 2)
    assert short["projected_hits"] == 3
    assert report["projected_request_hits"] == {
        "total": 3,
        "by_operation": {"read": 3, "download": 0, "register": 0},
    }


def test_projection_replays_atomic_batches_and_correlated_windows(api):
    client, _, seed, quota = api
    quota.rules = _rules(read={15: 1, 3600: 2, 86400: 3})
    sequence = [
        (1, ["a"]),
        (2, ["b", "c"]),
        (3, ["b"]),
        (16, ["b"]),
        (17, ["c"]),
        (18, ["b"]),
        (31, ["c"]),
        (3601, ["c"]),
        (3602, ["d"]),
        (7201, ["d"]),
    ]
    for seconds, resources in sequence:
        quota.finish(
            Access(uuid4().hex, "read", "actor", None, resources, DAY + seconds), (1, 20, 200)
        )
    quota.now = lambda: DAY + 7203
    report = client.get(
        "/api/metrics/content-limits",
        params={"start": _stamp(DAY + 2), "end": _stamp(DAY + 7202)},
        headers={"X-Auth-Token": seed["admin_token"]},
    ).json()
    assert {window["window_seconds"]: window["projected_hits"] for window in report["windows"]} == {
        15: 4,
        3600: 3,
        86400: 2,
    }
    assert report["projected_request_hits"]["total"] == 6


def test_egress_report_identifies_shared_reading_and_registration_pressure(api):
    client, _, seed, quota = api
    for index, resource in enumerate([str(index) for index in range(9)] + ["0"]):
        quota.finish(
            Access(uuid4().hex, "read", "hot-actor", "egress-1", [resource], DAY + index),
            (1, 20, 200),
        )
    for actor, egress in (
        ("quiet-a", "egress-1"),
        ("quiet-b", "egress-2"),
        ("unknown-actor", None),
    ):
        for index in range(2 if egress is None else 1):
            quota.finish(
                Access(uuid4().hex, "read", actor, egress, ["doc"], DAY + index), (1, 20, 200)
            )
    for index in range(4):
        quota.finish(
            Access(uuid4().hex, "register", "egress-1", "egress-1", [f"new-{index}"], DAY + index),
            (1, None, 201),
        )
    quota.finish(
        Access(uuid4().hex, "register", "unknown-signup", None, ["signup"], DAY), (1, None, 201)
    )

    def export():
        result = client.get(
            "/api/metrics/content-limits",
            params={"start": _stamp(DAY), "end": _stamp(DAY + 60)},
            headers={"X-Auth-Token": seed["admin_token"]},
        )
        assert result.status_code == 200, result.text
        assert all(
            value not in result.text
            for value in ("hot-actor", "quiet-a", "egress-1", "unknown-signup")
        )
        return result.json()

    shared = export()
    with quota.connection() as storage:
        storage._conn.execute(
            "UPDATE ai_actuarial_content_limit_events SET egress='egress-2' WHERE actor='quiet-a'"
        )
    single = export()

    assert {key: value for key, value in shared.items() if key != "egress"} == {
        key: value for key, value in single.items() if key != "egress"
    }
    zero_hits = {"read": 0, "download": 0, "register": 0}
    pressure = {"read": 1, "download": 0, "register": 1}
    assert shared["projected_request_hits"] == {"total": 2, "by_operation": pressure}
    for report, high_band, low_band in ((shared, "2-5", "1"), (single, "1", "2-5")):
        egress = {row["reader_accounts"]: row for row in report["egress"]}
        assert egress[high_band]["projected_hits"] == pressure
        assert egress[low_band]["projected_hits"] == zero_hits
        assert egress[high_band]["repeat_read_requests"] == 1
        assert egress[high_band]["read_requests"] == (11 if high_band == "2-5" else 10)
        assert egress["unknown"]["projected_hits"] == zero_hits
        assert egress["unknown"]["read_requests"] == 2
        assert egress["unknown"]["repeat_read_requests"] == 1
        assert egress["unknown"]["successful_registrations"] == 1
        assert egress["unknown"]["egress_days"] is None


def test_day_read_limit_waits_for_utc_reset(api):
    client, _, seed, quota = api
    quota.mode = "enforce"
    quota.rules = _rules(read={15: 2, 3600: 2, 86400: 1})
    headers = {"X-Auth-Token": seed["admin_token"]}
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    quota.now = lambda: DAY + 7200
    denied = client.get(_markdown(BETA), headers=headers)
    assert denied.status_code == 429 and denied.headers["retry-after"] == "79200"
    quota.now = lambda: DAY + 86400
    assert client.get(_markdown(BETA), headers=headers).status_code == 200


def _register(client, email):
    return client.post("/api/auth/register", json={"email": email, "password": "12345678"})


def test_shared_egress_registration_limit_preserves_short_limit_login_and_atomicity(api):
    client, _app, _seed, quota = api
    quota.mode = "enforce"
    quota.rules = _rules(register={3600: 1, 86400: 2})
    first = "new1@example.test"
    assert _register(client, first).status_code == 201
    assert _register(client, first).status_code == 409
    assert _register(client, "malformed").status_code == 400
    second = _register(client, "new2@example.test")
    assert second.status_code == 429 and second.json()["error"] == "register_limit_exceeded"
    assert second.headers["retry-after"] == "3500" and "set-cookie" not in second.headers
    assert _register(client, "another@example.test").json()["error"] == "register_limit_exceeded"
    assert _register(client, "another@example.test").json()["error"] == "rate_limit_exceeded"
    client.cookies.clear()
    assert (
        client.post("/api/auth/login", json={"email": first, "password": "12345678"}).status_code
        == 200
    )
    assert _rows(quota, "SELECT count(*) FROM users WHERE email LIKE 'new%'") == [(1,)]
    assert _rows(quota, "SELECT count(*) FROM user_activity_logs WHERE action='register'") == [(1,)]
    _reset_rate_limit_store_buckets()
    quota.now = lambda: DAY + 3600
    assert _register(client, "new2@example.test").status_code == 201
    quota.now = lambda: DAY + 7200
    daily = _register(client, "new3@example.test")
    assert daily.status_code == 429 and daily.headers["retry-after"] == "79200"
    quota.mode = "observe"
    assert _register(client, "new3@example.test").status_code == 201


def _register_process(email, barrier, queue):
    app = create_app()
    quota = app.state.content_limits
    quota.mode = "enforce"
    quota.rules = _rules(register={3600: 1, 86400: 2})
    quota.now = lambda: DAY + 100
    client = TestClient(app, client=("198.51.100.10", 52000))
    barrier.wait(timeout=20)
    result = _register(client, email)
    queue.put(result.status_code)


def test_registration_last_slot_is_shared_between_processes(api):
    *_, quota = api
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    children = [
        context.Process(
            target=_register_process, args=(f"process-{index}@example.test", barrier, queue)
        )
        for index in range(2)
    ]
    try:
        for child in children:
            child.start()
        assert sorted(queue.get(timeout=25) for _ in children) == [201, 429]
    finally:
        for child in children:
            child.join(timeout=5)
            if child.is_alive():
                child.terminate()
                child.join()
        queue.close()
    assert _rows(quota, "SELECT count(*) FROM users WHERE email LIKE 'process-%'") == [(1,)]
    assert _rows(quota, "SELECT count(*) FROM user_activity_logs WHERE action='register'") == [(1,)]


@pytest.mark.parametrize(("mode", "status"), [("observe", 201), ("enforce", 503)])
def test_registration_bounds_wait_on_metering_table_without_losing_atomicity(api, mode, status):
    client, _, _, quota = api
    quota.mode = mode
    email = "during-metering-maintenance@example.test"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with quota.connection() as maintenance, maintenance.transaction():
            maintenance._conn.execute(
                "LOCK TABLE ai_actuarial_content_limit_keys IN ACCESS EXCLUSIVE MODE"
            )
            response = pool.submit(_register, client, email).result(timeout=2)

    assert response.status_code == status, response.text
    if mode == "enforce":
        assert response.headers["retry-after"] == "5" and "set-cookie" not in response.headers
    persisted = int(mode == "observe")
    assert _rows(quota, "SELECT count(*) FROM users WHERE email=?", (email,)) == [(persisted,)]
    assert _rows(quota, "SELECT count(*) FROM user_activity_logs WHERE action='register'") == [
        (persisted,)
    ]
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_events") == [(0,)]
    assert quota.faults == 1
    quota.maintain()
    assert _rows(quota, "SELECT max(faults) FROM ai_actuarial_content_limit_health") == [(1,)]
    assert _register(client, "after-metering-maintenance@example.test").status_code == 201


def test_registration_metering_restores_caller_lock_timeout(api):
    _, _, seed, quota = api
    request = Request({"type": "http", "headers": [], "client": ("198.51.100.10", 52000)})
    with quota.connection() as storage, storage.transaction():
        storage._conn.execute("SET LOCAL lock_timeout = '1800ms'")
        quota.registration(storage, request, seed["user_id"], time.perf_counter())
        assert storage._conn.execute("SHOW lock_timeout").fetchone()[0] == "1800ms"


def _attempt(resource, actor="actor"):
    return Access(uuid4().hex, "read", actor, None, [resource])


def _reserve_process(db, now, access, barrier, queue):
    quota = ContentLimits(DatabaseConfig(db), "china", SECRET, "observe", "")
    quota.rules = _rules(read={15: 1, 3600: 2, 86400: 3})
    quota.now = lambda: now
    barrier.wait(timeout=15)
    try:
        quota.reserve(access)
    except ContentLimitExceeded:
        queue.put((access.id, False))
    else:
        queue.put((access.id, True))


@pytest.mark.parametrize("same_document", [False, True])
def test_pg_separate_processes_share_last_slot_and_releases(api, same_document):
    *_, quota = api
    first = _attempt("same")
    second = _attempt("same" if same_document else "different")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    children = [
        context.Process(
            target=_reserve_process,
            args=(quota.database._url, quota.now(), attempt, barrier, queue),
        )
        for attempt in (first, second)
    ]
    try:
        for child in children:
            child.start()
        outcomes = dict(queue.get(timeout=20) for _ in children)
        assert sum(outcomes.values()) == (2 if same_document else 1)
    finally:
        for child in children:
            child.join(timeout=5)
            if child.is_alive():
                child.terminate()
                child.join()
        queue.close()
    successful = [attempt for attempt in (first, second) if outcomes[attempt.id]]
    for attempt in successful:
        attempt.reserved = True
        attempt.started_at = quota.now()
    failed = successful.pop()
    quota.finish(failed, None)
    if successful:
        quota.finish(successful[0], (5, 10, 200))
    assert _rows(
        quota,
        "SELECT count(*) FROM ai_actuarial_content_limit_events WHERE lease_until IS NOT NULL",
    ) == [(0,)]
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_keys WHERE width=15") == [
        (int(same_document),)
    ]


def test_finished_lease_can_be_renewed_and_abandoned_lease_is_recovered(api):
    *_, quota = api
    access = _attempt("old")
    quota.reserve(access)
    quota.now = lambda: DAY + 200
    assert quota.renew(access)
    quota.now = lambda: DAY + 321
    assert not quota.renew(access)
    quota.maintain()
    quota.finish(access, (5, 10, 200))
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_events") == [(0,)]
    assert quota.faults == 1


def test_observation_requires_two_sites_and_exact_local_coverage_for_enforcement(api, tmp_path):
    *_, quota = api
    start = DAY - 8 * 86400
    end = start + 7 * 86400
    thresholds = {
        operation: {str(width): limit for width, limit in windows.items()}
        for operation, windows in RULES.items()
    }
    proof = {
        "observed_from": _stamp(start),
        "observed_to": _stamp(end),
        "observed_sha": BUILD,
        "evidence": "synthetic test",
        "reason": "synthetic test",
        "continuous": True,
        "proxy_verified": True,
        "thresholds": thresholds,
        "key_version": quota.key_version,
    }
    record = {
        "rule_version": 1,
        "approved_at": _stamp(end),
        "enable_at": _stamp(end),
        "approval": "test",
    }
    calibration = tmp_path / "calibration.json"

    def restart(mode="enforce"):
        calibration.write_text(json.dumps(record), encoding="utf-8")
        candidate = ContentLimits(quota.database, quota.site, quota.secret, mode, str(calibration))
        candidate.now = quota.now
        candidate.initialize()
        return candidate.mode

    record["sites"] = {"china": proof}
    assert restart() == "observe"
    overseas = {**proof, "key_version": "a" * 16, "observed_to": _stamp(end - 1)}
    record["sites"]["overseas"] = overseas
    assert restart() == "observe"
    overseas["observed_to"] = _stamp(end)
    assert restart() == "observe"
    with quota.connection() as storage:
        storage._conn.execute(
            """INSERT INTO ai_actuarial_content_limit_health
               SELECT minute, ?, 'observe', ?, 0 FROM generate_series(?::bigint, ?::bigint-1) AS minute""",
            (BUILD, quota.key_version, start // 60, end // 60),
        )
    assert restart("observe") == "observe"
    assert restart() == "enforce"
    with quota.connection() as storage:
        storage._conn.execute("DELETE FROM ai_actuarial_content_limit_health")
    assert restart() == "enforce"
    assert restart("observe") == "observe"


@pytest.mark.parametrize("disconnect", [False, True])
def test_failed_and_disconnected_asgi_body_releases_reservation(api, disconnect, monkeypatch):
    _client, app, seed, quota = api
    quota.mode = "enforce"
    meter_connection = quota.connection
    borrowed = set()

    @contextmanager
    def track_borrowed():
        with meter_connection() as storage:
            borrowed.add(storage)
            try:
                yield storage
            finally:
                borrowed.remove(storage)

    monkeypatch.setattr(quota, "connection", track_borrowed)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": ORIGINAL,
        "raw_path": ORIGINAL.encode(),
        "query_string": f"file_url={quote(ALPHA, safe='')}".encode(),
        "headers": [(b"x-auth-token", seed["admin_token"].encode())],
        "server": ("example.test", 80),
        "client": ("198.51.100.10", 52000),
        "root_path": "",
    }

    async def request():
        stop = anyio.Event()

        async def receive():
            await stop.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body"):
                # Admission must return its connection before yielding any original bytes.
                assert not borrowed
                if disconnect:
                    stop.set()
                    await anyio.sleep(0.05)
                else:
                    raise OSError("simulated broken transport")

        await app(scope, receive, send)

    if disconnect:
        anyio.run(request)
    else:
        with pytest.raises(Exception, match="simulated broken transport|unhandled errors"):
            anyio.run(request)
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_events") == [(0,)]
    assert _rows(quota, "SELECT count(*) FROM ai_actuarial_content_limit_keys") == [(0,)]


def test_meter_failure_cannot_block_observation_or_create_unmetered_enforced_registration(
    api, monkeypatch
):
    client, _, seed, quota = api

    def fail(*args):
        raise psycopg2.OperationalError("synthetic metering outage")

    monkeypatch.setattr(quota, "_record_keys", fail)
    headers = {"Authorization": f"Bearer {seed['admin_token']}"}
    assert client.get(_markdown(ALPHA), headers=headers).status_code == 200
    assert _register(client, "observe@example.test").status_code == 201
    quota.mode = "enforce"
    assert _register(client, "enforce@example.test").status_code == 503
    assert _rows(
        quota,
        "SELECT email FROM users WHERE email IN ('observe@example.test','enforce@example.test')",
    ) == [("observe@example.test",)]
