"""Site-local quotas for delivered documents, originals, and successful registration."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getpid
from pathlib import Path
from threading import Lock, Timer
from typing import Iterable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import psycopg2
from fastapi import Request
from fastapi.responses import JSONResponse

from ai_actuarial.build_info import get_build_info
from ai_actuarial.postgres import (
    DatabaseConfig,
    DatabaseConnectionError,
    initialize_postgresql_schema,
)
from ai_actuarial.storage import Storage

from .client_ip import client_ip
from .deps import AuthContext

logger = logging.getLogger(__name__)
DATABASE_ERRORS = (psycopg2.Error, DatabaseConnectionError)
SITES = {"china", "overseas"}
RULES = {
    "read": {15: 8, 3600: 60, 86400: 200},
    "download": {86400: 50},
    "register": {3600: 3, 86400: 5},
}
OBSERVATION_SECONDS = 7 * 86400
RETENTION_SECONDS = 14 * 86400
LEASE_SECONDS = 120
RULE_VERSION = 1
MAX_IDLE_METER_CONNECTIONS = 2
METER_PROBE_TIMEOUT_SECONDS = 1.0
SUPPORTS_METER_SOCKET_DEADLINE = sys.platform == "linux"

# Additive API-owned tables leave the core schema version readable by older jobs and API builds.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_actuarial_content_limit_events (
    id text PRIMARY KEY,
    operation text NOT NULL,
    actor text NOT NULL,
    egress text,
    resources text[] NOT NULL,
    started_at double precision NOT NULL,
    lease_until double precision,
    delivered boolean NOT NULL DEFAULT false,
    duration_ms double precision,
    decision_ms double precision,
    response_bytes bigint,
    response_status smallint
);
CREATE INDEX IF NOT EXISTS ai_actuarial_content_limit_event_start
    ON ai_actuarial_content_limit_events (started_at);
CREATE INDEX IF NOT EXISTS ai_actuarial_content_limit_pending_actor
    ON ai_actuarial_content_limit_events (operation, actor, started_at)
    WHERE lease_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS ai_actuarial_content_limit_pending_expiry
    ON ai_actuarial_content_limit_events (lease_until) WHERE lease_until IS NOT NULL;
CREATE TABLE IF NOT EXISTS ai_actuarial_content_limit_keys (
    operation text NOT NULL,
    actor text NOT NULL,
    width integer NOT NULL,
    window_start bigint NOT NULL,
    resource text NOT NULL,
    PRIMARY KEY (operation, actor, width, window_start, resource)
);
CREATE INDEX IF NOT EXISTS ai_actuarial_content_limit_key_start
    ON ai_actuarial_content_limit_keys (window_start);
CREATE TABLE IF NOT EXISTS ai_actuarial_content_limit_health (
    minute bigint NOT NULL,
    build text NOT NULL,
    mode text NOT NULL,
    key_version text NOT NULL,
    faults integer NOT NULL,
    PRIMARY KEY (minute, build, mode, key_version)
);
CREATE TABLE IF NOT EXISTS ai_actuarial_content_limit_approval (
    digest text PRIMARY KEY,
    validated_at bigint NOT NULL
);
"""

_ADMISSION = """
WITH windows AS (
    SELECT width, ?::bigint / width * width AS start_at, threshold
    FROM unnest(?::integer[], ?::integer[]) AS rule(width, threshold)
), successes AS (
    SELECT keys.width, keys.resource
    FROM windows JOIN ai_actuarial_content_limit_keys AS keys
      ON keys.width=windows.width AND keys.window_start=windows.start_at
    WHERE keys.operation=? AND keys.actor=?
), occupied AS (
    SELECT width, resource FROM successes
    UNION
    SELECT windows.width, resource
    FROM windows JOIN ai_actuarial_content_limit_events AS events
      ON events.started_at >= windows.start_at AND events.started_at < windows.start_at + windows.width
    CROSS JOIN LATERAL unnest(events.resources) AS resource
    WHERE events.operation=? AND events.actor=? AND events.lease_until > ?
), requested AS (SELECT unnest(?::text[]) AS resource), usage AS (
    SELECT width, start_at, threshold,
      (SELECT count(*) FROM occupied WHERE occupied.width=windows.width) AS occupied_count,
      (SELECT count(*) FROM successes WHERE successes.width=windows.width) AS success_count,
      (SELECT count(*) FROM requested WHERE resource NOT IN (
          SELECT resource FROM occupied WHERE occupied.width=windows.width)) AS new_count,
      (SELECT count(*) FROM requested WHERE resource NOT IN (
          SELECT resource FROM successes WHERE successes.width=windows.width)) AS new_success_count
    FROM windows
)
SELECT COALESCE(max(CASE WHEN new_count > 0 AND occupied_count + new_count > threshold THEN
    CASE WHEN success_count + new_success_count > threshold
        THEN GREATEST(1, ceil(start_at + width - ?)) ELSE 2 END
    ELSE 0 END), 0)::integer FROM usage
"""

_INSERT_EVENT = """
INSERT INTO ai_actuarial_content_limit_events
    (id, operation, actor, egress, resources, started_at, lease_until, delivered,
     duration_ms, decision_ms, response_bytes, response_status)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING
"""


class ContentLimitExceeded(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after


class ContentLimitUnavailable(Exception):
    pass


@dataclass
class Access:
    id: str
    operation: str
    actor: str
    egress: str | None
    resources: list[str]
    started_at: float = 0
    reserved: bool = False
    decision_ms: float = 0


def _utc_epoch(value: str) -> float:
    stamp = datetime.fromisoformat(
        value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value
    )
    if stamp.utcoffset() != timezone.utc.utcoffset(stamp):
        raise ValueError("UTC timestamps required")
    return stamp.timestamp()


def _approved_rules(record: dict, *, site: str, now: float, key_version: str) -> dict:
    sites = record["sites"]
    if record["rule_version"] != RULE_VERSION or set(sites) != SITES:
        raise ValueError("Calibration must cover both sites for this rule version")
    approved_at = _utc_epoch(record["approved_at"])
    enable_at = _utc_epoch(record["enable_at"])
    if not record["approval"].strip() or not approved_at <= enable_at <= now:
        raise ValueError("Calibration approval or activation time is unavailable")
    for name, evidence in sites.items():
        start = _utc_epoch(evidence["observed_from"])
        end = _utc_epoch(evidence["observed_to"])
        if (
            not 0 < start <= end - OBSERVATION_SECONDS
            or end > approved_at
            or evidence["continuous"] is not True
            or evidence["proxy_verified"] is not True
            or not evidence["evidence"].strip()
            or not evidence["reason"].strip()
            or not re.fullmatch(r"[a-f0-9]{40}", evidence["observed_sha"])
            or not re.fullmatch(r"[a-f0-9]{16}", evidence["key_version"])
            or (name == site and evidence["key_version"] != key_version)
        ):
            raise ValueError("Insufficient continuous observation or proxy evidence")
        limits = evidence["thresholds"]
        if set(limits) != set(RULES):
            raise ValueError("Calibration is missing thresholds")
        for operation, windows in RULES.items():
            values = limits[operation]
            if set(values) != {str(width) for width in windows} or any(
                type(value) is not int or not 0 < value <= 2**31 - 1 for value in values.values()
            ):
                raise ValueError("Invalid calibrated threshold")
    return {
        operation: {int(width): threshold for width, threshold in values.items()}
        for operation, values in sites[site]["thresholds"].items()
    }


def _numeric_ip(request: Request) -> str | None:
    try:
        address = ipaddress.ip_address(client_ip(request))
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(address)
    except ValueError:
        return None


def mark_content(
    request: Request, auth: AuthContext, resources: Iterable[str | None], *, operation: str = "read"
) -> None:
    quota = getattr(request.app.state, "content_limits", None)
    if quota is None or not auth.token or request.method != "GET":
        return
    token = auth.token
    identity = token.get("_email_user_id")
    kind = "user" if identity is not None else "token"
    identity = identity if identity is not None else token.get("id")
    keys = sorted({quota.key(operation, value) for value in resources if value})
    if identity is not None and keys:
        ip = _numeric_ip(request)
        request.scope.setdefault("state", {})["content_access"] = Access(
            uuid4().hex,
            operation,
            quota.key(kind, str(identity)),
            quota.key("ip", ip) if ip else None,
            keys,
        )


def limit_response(exc: ContentLimitExceeded | ContentLimitUnavailable, operation: str):
    if isinstance(exc, ContentLimitUnavailable):
        return JSONResponse(
            {"error": "content_limit_unavailable", "detail": "Please try again shortly."},
            status_code=503,
            headers={"Cache-Control": "private, no-store", "Retry-After": "5"},
        )
    wait = exc.retry_after
    action = {"read": "reading", "download": "download", "register": "registration"}[operation]
    action_zh = {"read": "阅读", "download": "下载", "register": "注册"}[operation]
    return JSONResponse(
        {
            "error": f"{operation}_limit_exceeded",
            "detail": f"The {action} limit has been reached. Try again in {wait} seconds.",
            "message_zh": f"已达到{action_zh}限额，请在 {wait} 秒后重试。",
            "retry_after": wait,
        },
        status_code=429,
        headers={"Cache-Control": "private, no-store", "Retry-After": str(wait)},
    )


class _MeterConnectionCache:
    def __init__(self) -> None:
        self.pid = getpid()
        self.lock = Lock()
        self.idle: list[Storage] = []


def _meter_connection_is_idle(storage: Storage) -> bool:
    try:
        return storage._tx_depth == 0 and not storage._conn.in_transaction
    except DATABASE_ERRORS:
        return False


def _meter_connection_is_tcp(storage: Storage) -> bool:
    try:
        connection = socket.socket(fileno=storage._conn._connection.fileno())
        try:
            return connection.family in (socket.AF_INET, socket.AF_INET6)
        finally:
            connection.detach()
    except (*DATABASE_ERRORS, OSError):
        return False


def _probe_meter_connection(storage: Storage) -> bool:
    try:
        # Duplicating the descriptor directly preserves libpq's nonblocking mode.
        descriptor = os.dup(storage._conn._connection.fileno())
        try:
            duplicate = socket.socket(fileno=descriptor)
        except OSError:
            os.close(descriptor)
            raise
        with duplicate:
            expired = False

            def interrupt_probe() -> None:
                nonlocal expired
                expired = True
                # On Linux this wakes libpq waiting on the same connected TCP socket.
                with suppress(OSError):
                    duplicate.shutdown(socket.SHUT_RDWR)

            watchdog = Timer(METER_PROBE_TIMEOUT_SECONDS, interrupt_probe)
            watchdog.daemon = True
            try:
                watchdog.start()
            except RuntimeError:
                return False
            try:
                storage._conn.execute("SELECT 1").close()
            finally:
                watchdog.cancel()
                watchdog.join()
            return not expired
    except (*DATABASE_ERRORS, OSError):
        return False


class ContentLimits:
    def __init__(
        self,
        database: DatabaseConfig,
        site: str,
        secret: bytes,
        requested_mode: str,
        calibration: str,
    ):
        self.database = database
        url = urlsplit(database._url)
        query = dict(parse_qsl(url.query, keep_blank_values=True))
        query["connect_timeout"] = "3"
        query["options"] = f"{query.get('options', '')} -c statement_timeout=3000".strip()
        self.bounded_database = DatabaseConfig(
            url._replace(query=urlencode(query, quote_via=quote)).geturl()
        )
        self.site = site
        self.secret = secret
        self.build = get_build_info()["git_sha"]
        self.key_version = self.key("key-version", str(RULE_VERSION))[:16]
        self.requested_mode = requested_mode
        self.calibration = calibration
        self.mode = "observe"
        self.rules = RULES
        self.faults = 0
        self.fault_lock = Lock()
        self.ready = False
        self.now = time.time
        self._meter_cache: _MeterConnectionCache | None = None

    @classmethod
    def from_environment(cls, database: DatabaseConfig) -> ContentLimits | None:
        site = os.getenv("CONTENT_LIMIT_SITE", "").strip()
        secret = os.getenv("CONTENT_LIMIT_KEY", "").encode()
        mode = os.getenv("CONTENT_LIMIT_MODE", "observe").strip().lower()
        if site not in SITES or len(secret) < 32:
            if site or secret or mode != "observe":
                logger.warning("Content limit observation is unavailable: configure site and key")
            return None
        return cls(database, site, secret, mode, os.getenv("CONTENT_LIMIT_CALIBRATION", ""))

    def key(self, kind: str, value: str) -> str:
        return hmac.new(
            self.secret, f"{self.site}\0{kind}\0{value}".encode(), hashlib.sha256
        ).hexdigest()

    def fault(self, step: str) -> None:
        with self.fault_lock:
            self.faults += 1
        logger.warning("Content limit metering failure site=%s step=%s", self.site, step)

    @contextmanager
    def reuse_connections(self):
        if not SUPPORTS_METER_SOCKET_DEADLINE:
            yield
            return
        cache = _MeterConnectionCache()
        self._meter_cache = cache
        try:
            yield
        finally:
            if cache.pid == getpid():
                with cache.lock:
                    if self._meter_cache is cache:
                        self._meter_cache = None
                    idle, cache.idle = cache.idle, []
                for storage in idle:
                    with suppress(*DATABASE_ERRORS):
                        storage.close()

    @contextmanager
    def connection(self):
        pid = getpid()
        cache = self._meter_cache
        storage = None
        if cache is not None and cache.pid == pid:
            with cache.lock:
                if cache.idle:
                    storage = cache.idle.pop()

        if storage is not None and (
            not _meter_connection_is_idle(storage) or not _probe_meter_connection(storage)
        ):
            with suppress(*DATABASE_ERRORS):
                storage.close()
            storage = None
        reused = storage is not None
        if storage is None:
            storage = Storage.open_existing(self.bounded_database)

        reusable = False
        try:
            yield storage
        except ContentLimitExceeded:
            reusable = True
            raise
        else:
            reusable = True
        finally:
            if pid == getpid():
                retained = False
                if (
                    reusable
                    and cache is not None
                    and cache.pid == pid
                    and _meter_connection_is_idle(storage)
                    and (reused or _meter_connection_is_tcp(storage))
                ):
                    with cache.lock:
                        if (
                            self._meter_cache is cache
                            and len(cache.idle) < MAX_IDLE_METER_CONNECTIONS
                        ):
                            cache.idle.append(storage)
                            retained = True
                if not retained:
                    with suppress(*DATABASE_ERRORS):
                        storage.close()

    def initialize(self) -> None:
        initialize_postgresql_schema(self.bounded_database)
        with self.connection() as storage, storage.transaction():
            storage._lock_postgres_key("content-limits-schema", "1")
            storage._conn.execute(_SCHEMA)
        self.ready = True
        if self.requested_mode == "enforce":
            try:
                raw = Path(self.calibration).read_bytes()
                record = json.loads(raw)
                rules = _approved_rules(
                    record, site=self.site, now=self.now(), key_version=self.key_version
                )
                self._verify_local_coverage(
                    record["sites"][self.site], hashlib.sha256(raw).hexdigest()
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError, *DATABASE_ERRORS):
                logger.warning(
                    "Content limit enforcement stayed in observe mode site=%s: invalid calibration",
                    self.site,
                )
            else:
                self.rules = rules
                self.mode = "enforce"
        elif self.requested_mode != "observe":
            logger.warning("Content limit mode is invalid site=%s; using observe", self.site)
        logger.info("Content limit mode site=%s mode=%s", self.site, self.mode)

    def _verify_local_coverage(self, evidence: dict, digest: str) -> None:
        begin = int(_utc_epoch(evidence["observed_from"])) // 60
        end = int(_utc_epoch(evidence["observed_to"])) // 60
        with self.connection() as storage, storage.transaction():
            storage._lock_postgres_key("content-limits-approval", self.site)
            if storage._conn.execute(
                "SELECT 1 FROM ai_actuarial_content_limit_approval WHERE digest=?",
                (digest,),
            ).fetchone():
                # The original coverage ages out, while the exact approved record remains valid.
                return
            covered = storage._conn.execute(
                """SELECT count(*) FROM ai_actuarial_content_limit_health
                   WHERE minute >= ? AND minute < ? AND build=? AND mode='observe'
                     AND key_version=? AND faults=0""",
                (begin, end, evidence["observed_sha"], self.key_version),
            ).fetchone()[0]
            faulty = storage._conn.execute(
                """SELECT 1 FROM ai_actuarial_content_limit_health
                   WHERE minute >= ? AND minute < ? AND faults>0 LIMIT 1""",
                (begin, end),
            ).fetchone()
            if covered != end - begin or faulty:
                raise ValueError("Observation contains a local coverage gap")
            storage._conn.execute("DELETE FROM ai_actuarial_content_limit_approval")
            storage._conn.execute(
                "INSERT INTO ai_actuarial_content_limit_approval VALUES (?, ?)",
                (digest, int(self.now())),
            )

    def _lock(self, storage: Storage, access: Access) -> None:
        storage._lock_postgres_key(f"content-limits-{access.operation}", access.actor)

    def _check(self, storage: Storage, access: Access) -> None:
        windows = self.rules[access.operation]
        retry = storage._conn.execute(
            _ADMISSION,
            (
                int(access.started_at),
                list(windows),
                list(windows.values()),
                access.operation,
                access.actor,
                access.operation,
                access.actor,
                access.started_at,
                access.resources,
                access.started_at,
            ),
        ).fetchone()[0]
        if retry:
            raise ContentLimitExceeded(retry)

    def _event(self, storage: Storage, access: Access, *, lease_until=None, delivery=None) -> None:
        duration, size, status = delivery or (None, None, None)
        storage._conn.execute(
            _INSERT_EVENT,
            (
                access.id,
                access.operation,
                access.actor,
                access.egress,
                access.resources,
                access.started_at,
                lease_until,
                delivery is not None,
                duration,
                access.decision_ms,
                size,
                status,
            ),
        )

    def _record_keys(self, storage: Storage, access: Access) -> None:
        widths = list(RULES[access.operation])
        storage._conn.execute(
            """INSERT INTO ai_actuarial_content_limit_keys (operation, actor, width, window_start, resource)
               SELECT ?, ?, width, ?::bigint / width * width, resource
               FROM unnest(?::integer[]) AS width CROSS JOIN unnest(?::text[]) AS resource
               ON CONFLICT DO NOTHING""",
            (access.operation, access.actor, int(access.started_at), widths, access.resources),
        )

    def reserve(self, access: Access) -> None:
        started = time.perf_counter()
        try:
            with self.connection() as storage, storage.transaction():
                self._lock(storage, access)
                access.started_at = self.now()
                self._check(storage, access)
                self._event(storage, access, lease_until=access.started_at + LEASE_SECONDS)
            access.reserved = True
            access.decision_ms = (time.perf_counter() - started) * 1000
        except DATABASE_ERRORS as exc:
            self.fault("reserve")
            raise ContentLimitUnavailable from exc

    def renew(self, access: Access) -> bool:
        try:
            with self.connection() as storage, storage.transaction():
                self._lock(storage, access)
                now = self.now()
                return (
                    storage._conn.execute(
                        """UPDATE ai_actuarial_content_limit_events SET lease_until=?
                       WHERE id=? AND lease_until>? RETURNING id""",
                        (now + LEASE_SECONDS, access.id, now),
                    ).fetchone()
                    is not None
                )
        except DATABASE_ERRORS:
            self.fault("renew")
            return False

    def finish(self, access: Access, delivery: tuple[float, int, int] | None) -> None:
        if delivery is None and not access.reserved:
            return
        with self.connection() as storage, storage.transaction():
            self._lock(storage, access)
            if delivery is None:
                storage._conn.execute(
                    "DELETE FROM ai_actuarial_content_limit_events WHERE id=? AND lease_until IS NOT NULL",
                    (access.id,),
                )
                return
            if access.reserved:
                duration, size, status = delivery
                result = storage._conn.execute(
                    """UPDATE ai_actuarial_content_limit_events SET delivered=true, lease_until=NULL,
                         duration_ms=?, decision_ms=?, response_bytes=?, response_status=?
                       WHERE id=? AND lease_until>? RETURNING id""",
                    (duration, access.decision_ms, size, status, access.id, self.now()),
                ).fetchone()
                if not result:
                    previous = storage._conn.execute(
                        "SELECT delivered FROM ai_actuarial_content_limit_events WHERE id=?",
                        (access.id,),
                    ).fetchone()
                    if previous and previous[0]:
                        return  # A previous attempt may have committed before its connection failed.
                    self.fault("lease-expired")
                    return
            else:
                self._event(storage, access, delivery=delivery)
            self._record_keys(storage, access)

    def registration(
        self, storage: Storage, request: Request, user_id: int, started: float
    ) -> None:
        ip = _numeric_ip(request)
        if not self.ready and self.mode == "observe":
            return
        egress = self.key("ip", ip) if ip else None
        subject = self.key("register", str(user_id))
        access = Access(uuid4().hex, "register", egress or subject, egress, [subject])
        try:
            with storage.transaction():
                previous_timeout = storage._conn.execute(
                    "SELECT setting FROM pg_settings WHERE name='lock_timeout'"
                ).fetchone()[0]
                metering_timeout = min(int(previous_timeout) or 500, 500)
                storage._conn.execute(
                    "SELECT set_config('lock_timeout', ?, true)", (str(metering_timeout),)
                )
                if egress:
                    self._lock(storage, access)
                access.started_at = self.now()
                if egress:
                    if self.mode == "enforce":
                        self._check(storage, access)
                    self._record_keys(storage, access)
                self._event(
                    storage, access, delivery=((time.perf_counter() - started) * 1000, None, 201)
                )
                # RELEASE SAVEPOINT keeps local settings in the outer transaction.
                storage._conn.execute(
                    "SELECT set_config('lock_timeout', ?, true)", (previous_timeout,)
                )
        except DATABASE_ERRORS as exc:
            self.fault("register")
            if self.mode == "enforce":
                raise ContentLimitUnavailable from exc

    def maintain(self) -> None:
        now = int(self.now())
        with self.fault_lock:
            faults = self.faults
        with self.connection() as storage, storage.transaction():
            storage._conn.execute(
                """INSERT INTO ai_actuarial_content_limit_health VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (minute, build, mode, key_version) DO UPDATE
                   SET faults=GREATEST(ai_actuarial_content_limit_health.faults, excluded.faults)""",
                (now // 60, self.build, self.mode, self.key_version, faults),
            )
            storage._conn.execute(
                """DELETE FROM ai_actuarial_content_limit_events WHERE id IN (
                    SELECT id FROM ai_actuarial_content_limit_events WHERE lease_until <= ?
                    ORDER BY lease_until LIMIT 5000 FOR UPDATE SKIP LOCKED)""",
                (now,),
            )
            storage._conn.execute(
                """DELETE FROM ai_actuarial_content_limit_events WHERE id IN (
                    SELECT id FROM ai_actuarial_content_limit_events WHERE started_at < ?
                    ORDER BY started_at LIMIT 5000 FOR UPDATE SKIP LOCKED)""",
                (now - RETENTION_SECONDS,),
            )
            storage._conn.execute(
                """DELETE FROM ai_actuarial_content_limit_keys WHERE ctid IN (
                    SELECT ctid FROM ai_actuarial_content_limit_keys WHERE window_start < ?
                    ORDER BY window_start LIMIT 5000 FOR UPDATE SKIP LOCKED)""",
                (now - 86400,),
            )
            storage._conn.execute(
                "DELETE FROM ai_actuarial_content_limit_health WHERE minute < ?",
                ((now - RETENTION_SECONDS) // 60,),
            )
        with self.fault_lock:
            self.faults -= faults
