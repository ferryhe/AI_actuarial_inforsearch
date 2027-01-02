"""Read an existing Hub withdrawal and reconcile separately observed receipts. Never release."""

import argparse
import json
from contextlib import closing
from datetime import timedelta
from itertools import product
from pathlib import Path

from . import content_hub, rights
from .rights_capture import digest
from .rights_client import SITES
from .rights_hub import Hub, _lineage

CHANNELS = (
    "native",
    "list",
    "detail",
    "original",
    "markdown",
    "slices",
    "search",
    "export",
    "qa",
    "history",
    "cache",
    "weekly",
    "interpretation",
)
LIMIT = timedelta(minutes=30)
_FIELDS = ("withdrawal", "url_key", "sha256", "evidence_version", "site", "language", "channel")
_CAPTURE = ("outcome", "observed_at", "receipt_sha256")


def _channels(scope):
    action = scope.get("action")
    if action == "download":
        return ("native", "original", "cache")
    if action == "preview":
        return ("native", "original", "markdown", "slices", "cache")
    if action in ("quote", "retrieve", "embed"):
        return ("native", "search", "qa", "history", "cache")
    if action in (
        "title",
        "source_link",
        "publish_summary",
        "publish_analysis",
        "publish_translation",
    ):
        return tuple(name for name in CHANNELS if name not in {"original", "markdown", "slices"})
    return CHANNELS


def evaluate(revision, start, scope, bindings, observations, now):
    """Pure time and identity check. A late confirmation cannot erase a missed deadline."""
    deadline = start + LIMIT
    sites = (scope["target"],) if scope.get("target") in SITES else SITES
    languages = (scope["language"],) if scope.get("language") in {"zh", "en"} else ("zh", "en")
    expected = {}
    for item, site, language, channel in product(bindings, sites, languages, _channels(scope)):
        key = (
            revision,
            item["url_key"],
            item["sha256"],
            item["evidence_version"],
            site,
            language,
            channel,
        )
        expected[key] = dict(zip(_FIELDS, key, strict=True))
    if not isinstance(observations, list):
        raise ValueError("expected an array of local readbacks")
    latest = {}
    on_time = {}
    for fact in observations:
        if not isinstance(fact, dict) or set(fact) != set(_FIELDS + _CAPTURE):
            continue
        key = tuple(fact[k] for k in _FIELDS)
        if type(key[0]) is not int or key not in expected or not key[2] or not key[3]:
            continue
        try:
            observed = rights._instant(fact["observed_at"])
        except (TypeError, ValueError):
            continue
        proof = fact["receipt_sha256"]
        if not (
            isinstance(proof, str)
            and len(proof) == 64
            and all(c in "0123456789abcdef" for c in proof)
            and start <= observed <= now
            and fact["outcome"] in {"blocked", "visible", "unavailable"}
        ):
            continue
        # A simultaneous contradictory result never counts as a successful check.
        order = (observed, fact["outcome"] != "blocked")
        if order > latest.get(key, ()):
            latest[key] = order
            expected[key].update({k: fact[k] for k in _CAPTURE})
        if observed <= deadline and order > on_time.get(key, ()):
            on_time[key] = order
    missing = sum(key not in latest or latest[key][1] for key in expected)
    missed = sum(key not in on_time or on_time[key][1] for key in expected)
    late = sum(
        key in latest and not latest[key][1] and (key not in on_time or on_time[key][1])
        for key in expected
    )
    pending = not expected or bool(missing)
    overdue = now >= deadline and (pending or missed > 0)
    return dict(
        schema_version=1,
        withdrawal=revision,
        scope=scope,
        recorded_at=start.isoformat(),
        deadline=deadline.isoformat(),
        as_of=now.isoformat(),
        owner="user",
        publication_paused=True,
        status="overdue" if overdue else "pending" if pending else "verified",
        report_to_owner=overdue
        or any(item.get("outcome") == "visible" for item in expected.values()),
        unconfirmed=missing,
        late=late,
        checks=list(expected.values()),
    )


def readback(ledger, revision, observations):
    with closing(ledger.connect()) as connection, connection.cursor() as cursor:
        connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
        content_hub._set_search_path(cursor, ledger.schema)
        cursor.execute(
            "SELECT subject,scope,recorded_at,CURRENT_TIMESTAMP FROM rights_controls c "
            "WHERE revision=%s AND kind='withdrawal' AND NOT EXISTS "
            "(SELECT 1 FROM rights_controls r WHERE r.release_of=c.revision)",
            (revision,),
        )
        stop = cursor.fetchone()
        if not stop:
            raise ValueError("no active withdrawal")
        subject, scope, start, now = stop
        cursor.execute("SELECT entry FROM rights_entries ORDER BY url")
        urls = [
            entry["url"] for (entry,) in cursor.fetchall() if subject in _lineage(cursor, entry)[0]
        ]
        cursor.execute(
            "SELECT DISTINCT ON (r.url,e.sha256) r.url,e.sha256,e.evidence_version "
            "FROM rights_entries r LEFT JOIN rights_evidence e USING(url) "
            "WHERE r.url=ANY(%s) ORDER BY r.url,e.sha256,e.revision DESC",
            (urls,),
        )
        bindings = [
            dict(url_key=digest(url), sha256=sha, evidence_version=ev)
            for url, sha, ev in cursor.fetchall()
        ]
    return {
        **evaluate(revision, start, scope, bindings, observations, now),
        "subject_key": digest(subject),
    }


def main(argv=None):
    from .local_collection_runtime import _connection_url

    parser = argparse.ArgumentParser(
        description="Reconcile an active withdrawal with local, original-version receipts (read only)."
    )
    parser.add_argument("--hub-connection-file", type=Path, required=True)
    parser.add_argument("--revision", type=int, required=True)
    parser.add_argument(
        "--receipt-file", type=Path, help="JSON array of native and public readbacks"
    )
    parser.add_argument("--json", action="store_true", help="JSON is the default output")
    args = parser.parse_args(argv)
    try:
        observations = (
            json.loads(args.receipt_file.read_text(encoding="utf-8-sig"))
            if args.receipt_file
            else []
        )
        report = readback(
            Hub(_connection_url(args.hub_connection_file)), args.revision, observations
        )
    except Exception:
        report = {"schema_version": 1, "status": "unavailable", "report_to_owner": True}
    print(json.dumps(report, ensure_ascii=False))
    if report["report_to_owner"]:
        return 2
    return 0 if report["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
