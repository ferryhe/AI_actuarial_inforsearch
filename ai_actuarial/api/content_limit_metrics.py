"""Aggregate #580 observation evidence without returning pseudonyms or resource keys."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing

from ai_actuarial.postgres import PostgresConnection

from .content_limits import RULE_VERSION, RULES, ContentLimits

_WINDOWS = """
WITH rules AS (
    SELECT * FROM unnest(?::text[], ?::integer[], ?::integer[]) AS r(operation, width, threshold)
), ranked AS (
    SELECT events.id, events.operation, events.actor, events.started_at, rules.width, rules.threshold,
           floor(events.started_at / rules.width)::bigint * rules.width AS window_start,
           row_number() OVER (
                PARTITION BY events.operation, events.actor, rules.width,
                             floor(events.started_at / rules.width), resource
                ORDER BY events.started_at, events.id
           ) AS occurrence
    FROM ai_actuarial_content_limit_events AS events JOIN rules USING (operation)
    CROSS JOIN LATERAL unnest(events.resources) AS resource
    WHERE events.delivered AND events.started_at >= ? AND events.started_at < ?
      AND (events.operation <> 'register' OR events.egress IS NOT NULL)
), per_request AS (
    SELECT id, operation, actor, started_at, width, threshold, window_start,
           count(*) FILTER (WHERE occurrence=1) AS new_keys,
           count(*) FILTER (WHERE occurrence>1) AS repeated_keys
    FROM ranked GROUP BY id, operation, actor, started_at, width, threshold, window_start
), per_actor_window AS (
    SELECT operation, width, threshold, sum(new_keys) AS distinct_keys,
           count(*) AS requests, sum(repeated_keys) AS repeated_keys,
           count(*) FILTER (WHERE new_keys=0) AS repeat_requests
    FROM per_request GROUP BY operation, width, threshold, actor, window_start
)
SELECT operation, width AS window_seconds, threshold, count(*) AS actor_windows,
       sum(requests)::bigint AS requests, sum(repeated_keys)::bigint AS repeated_keys,
       sum(repeat_requests)::bigint AS repeat_requests,
       max(distinct_keys)::bigint AS max_distinct,
       percentile_disc(0.50) WITHIN GROUP (ORDER BY distinct_keys)::bigint AS p50_distinct,
       percentile_disc(0.90) WITHIN GROUP (ORDER BY distinct_keys)::bigint AS p90_distinct,
       percentile_disc(0.95) WITHIN GROUP (ORDER BY distinct_keys)::bigint AS p95_distinct,
       percentile_disc(0.99) WITHIN GROUP (ORDER BY distinct_keys)::bigint AS p99_distinct,
       count(*) FILTER (WHERE distinct_keys>threshold) AS actor_windows_over_threshold
FROM per_actor_window GROUP BY operation, width, threshold ORDER BY operation, width
"""

_REPLAY = """
WITH events AS NOT MATERIALIZED (
    SELECT id, operation, actor, egress, floor(started_at / 86400) AS egress_day, started_at, resources
    FROM ai_actuarial_content_limit_events
    WHERE delivered AND started_at >= ? AND started_at < ?
), daily AS MATERIALIZED (
    SELECT egress, egress_day,
           count(DISTINCT actor) FILTER (WHERE operation IN ('read', 'download')) AS readers,
           min(id) FILTER (WHERE started_at >= ?) AS reported_event,
           count(*) FILTER (WHERE operation='register' AND started_at >= ?) AS reported_signups
    FROM events WHERE egress IS NOT NULL GROUP BY egress, egress_day
)
SELECT operation, actor, started_at, resources,
       CASE WHEN egress IS NULL THEN 'unknown' WHEN readers <= 1 THEN readers::text
            WHEN readers <= 5 THEN '2-5' WHEN readers <= 20 THEN '6-20' ELSE '21+' END AS band,
       CASE WHEN id=reported_event THEN reported_signups END AS egress_signups
FROM events LEFT JOIN daily USING (egress, egress_day)
ORDER BY operation, actor, started_at, id
"""

_RESPONSE = """
SELECT operation, response_status, count(*) AS successful_responses,
       count(*) FILTER (WHERE egress IS NULL) AS unknown_egress_responses,
       sum(response_bytes)::bigint AS asgi_body_bytes,
       round(percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms)::numeric, 2) AS p50_ms,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)::numeric, 2) AS p95_ms,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY decision_ms)::numeric, 2) AS p95_admission_ms
FROM ai_actuarial_content_limit_events
WHERE delivered AND started_at >= ? AND started_at < ?
GROUP BY operation, response_status ORDER BY operation, response_status
"""

_HEALTH = """
SELECT build, mode, key_version, count(*) AS minutes, sum(faults) AS faults,
       min(minute)*60 AS first_minute, max(minute)*60 AS last_minute
FROM ai_actuarial_content_limit_health WHERE minute >= ? AND minute < ?
GROUP BY build, mode, key_version ORDER BY build, mode, key_version
"""

_GAPS = """
WITH absent AS (
    SELECT minute, minute-row_number() OVER (ORDER BY minute) AS gap
    FROM generate_series(?::bigint, ?::bigint-1) AS minute
    WHERE NOT EXISTS (
        SELECT 1 FROM ai_actuarial_content_limit_health AS health
        WHERE health.minute=minute.minute AND health.key_version=? AND health.faults=0
    )
)
SELECT min(minute)*60 AS start, (max(minute)+1)*60 AS end, count(*) AS minutes
FROM absent GROUP BY gap ORDER BY start LIMIT 100
"""


def _projected_hits(connection: PostgresConnection, rules: dict, start: float, end: float):
    by_window: Counter[tuple[str, int]] = Counter()
    by_operation = dict.fromkeys(rules, 0)
    by_egress: dict[str, Counter] = defaultdict(Counter)
    egress_hits: Counter[tuple[str, str]] = Counter()
    active_actor = None
    admitted: dict[int, tuple[int, set[str]]] = {}
    observed_reads: set[str] = set()
    observed_window = None
    short_window = min(rules["read"])
    # Earlier requests can fill windows that are already open at the report start.
    first_day = int(start) // 86400 * 86400
    for batch in connection.iter_batches(_REPLAY, (first_day, end, start, start)):
        for operation, actor, started_at, resources, band, egress_signups in batch:
            if (operation, actor) != active_actor:
                admitted.clear()
                observed_reads.clear()
                observed_window = None
                active_actor = (operation, actor)
            document_keys = set(resources)
            if started_at >= start:
                summary = by_egress[band]
                if egress_signups is not None:
                    summary["egress_days"] += 1
                    summary["successful_registrations"] += egress_signups
                    summary["max_successful_registrations"] = max(
                        summary["max_successful_registrations"], egress_signups
                    )
                if operation == "read":
                    summary["read_requests"] += 1
                    window = int(started_at) // short_window
                    if observed_window != window:
                        observed_reads.clear()
                        observed_window = window
                    if document_keys <= observed_reads:
                        summary["repeat_read_requests"] += 1
                    observed_reads.update(document_keys)
                if operation == "register" and band == "unknown":
                    summary["successful_registrations"] += 1
            if operation == "register" and band == "unknown":
                continue
            blocked = []
            for width, threshold in rules[operation].items():
                window_start = int(started_at) // width * width
                if width not in admitted or admitted[width][0] != window_start:
                    admitted[width] = (window_start, set())
                keys = admitted[width][1]
                new_keys = document_keys - keys
                if new_keys and len(keys) + len(new_keys) > threshold:
                    blocked.append(width)
            if blocked:
                if started_at >= start:
                    by_operation[operation] += 1
                    egress_hits[band, operation] += 1
                    by_window.update((operation, width) for width in blocked)
            else:
                for _, keys in admitted.values():
                    keys.update(document_keys)
    by_egress.setdefault("unknown", Counter())
    egress = [
        {
            "reader_accounts": band,
            "egress_days": stats["egress_days"] if band != "unknown" else None,
            "successful_registrations": stats["successful_registrations"],
            "max_successful_registrations": (
                stats["max_successful_registrations"] if band != "unknown" else None
            ),
            "read_requests": stats["read_requests"],
            "repeat_read_requests": stats["repeat_read_requests"],
            "projected_hits": {operation: egress_hits[band, operation] for operation in rules},
        }
        for band, stats in sorted(by_egress.items())
    ]
    return by_window, {"total": sum(by_operation.values()), "by_operation": by_operation}, egress


def metrics(quota: ContentLimits, start: float, end: float) -> dict:
    with closing(
        PostgresConnection(quota.bounded_database, read_only=True, autocommit=False)
    ) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        rules = [
            (operation, width, limit)
            for operation, windows in quota.rules.items()
            for width, limit in windows.items()
        ]
        operations, widths, thresholds = (list(column) for column in zip(*rules))
        expected_at = (int(start) // 60, int(end) // 60)
        windows = [
            dict(row)
            for row in connection.execute(
                _WINDOWS, (operations, widths, thresholds, start, end)
            ).fetchall()
        ]
        hits_by_window, hits, egress = _projected_hits(connection, quota.rules, start, end)
        for window in windows:
            window["projected_hits"] = hits_by_window[window["operation"], window["window_seconds"]]
        return {
            "site": quota.site,
            "requested_mode": quota.requested_mode,
            "mode": quota.mode,
            "rule_version": RULE_VERSION,
            "build": quota.build,
            "key_version": quota.key_version,
            "start": start,
            "end": end,
            "thresholds": quota.rules,
            "observation_thresholds": RULES,
            "windows": windows,
            "projected_request_hits": hits,
            "egress": egress,
            "responses": [
                dict(row) for row in connection.execute(_RESPONSE, (start, end)).fetchall()
            ],
            "health": [dict(row) for row in connection.execute(_HEALTH, expected_at).fetchall()],
            "first_100_coverage_gaps": [
                dict(row)
                for row in connection.execute(
                    _GAPS,
                    (*expected_at, quota.key_version),
                ).fetchall()
            ],
        }
