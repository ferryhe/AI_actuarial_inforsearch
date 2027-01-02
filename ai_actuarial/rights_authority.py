"""Private loopback authority. Sites can check existing bindings, never supply evidence or decisions."""

import argparse
import re
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import rights
from .rights_capture import digest
from .rights_client import SITES
from .rights_hub import Hub, RightsPending, _controls, _require

Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _Message(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    schema_version: int = Field(ge=1, le=1)
    site: Literal["china", "overseas"]
    nonce: Identifier


class _Enrollment(_Message):
    keys: list[Fingerprint] = Field(min_length=1, max_length=1024)


class _Bound(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    url_key: Fingerprint
    sha256: Fingerprint
    evidence_version: Identifier


class _Check(_Message):
    revision: int = Field(ge=1)
    inputs: list[_Bound] = Field(min_length=1, max_length=1024)
    actions: list[str] = Field(min_length=1, max_length=len(rights.ACTIONS))
    target: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    language: Literal["zh", "en"]
    audience: Literal["internal", "public", "admin", "registered"]
    service_ref: Fingerprint | None


def _allowed(cursor, check):
    actions = set(check.actions)
    if len(actions) != len(check.actions) or not actions <= rights.ACTIONS.keys():
        raise ValueError("invalid actions")
    other = check.target != check.site
    if other and (check.target in (*SITES, "local") or check.audience != "internal"):
        raise ValueError("wrong target")
    versions = [item.evidence_version for item in check.inputs]
    # A global event for another object or site cannot stale these exact inputs.
    # Each binding must already have been projected at the claimed revision and
    # still be the latest for this edition. _require checks live parent controls.
    cursor.execute(
        """SELECT e.evidence_version,e.url,e.sha256,r.entry FROM rights_evidence e
        JOIN rights_entries r USING(url)
        WHERE e.evidence_version=ANY(%s)
        AND %s <= (SELECT MAX(revision) FROM rights_events)
        AND EXISTS (SELECT 1 FROM rights_events v WHERE v.url=e.url AND v.sha256=e.sha256
                    AND v.evidence_version=e.evidence_version AND v.revision<=%s
                    AND (v.target IS NULL OR v.target=%s))
        AND NOT EXISTS (SELECT 1 FROM rights_evidence n WHERE n.url=e.url AND n.sha256=e.sha256
                        AND n.revision>e.revision)""",
        (versions, check.revision, check.revision, check.site),
    )
    records = {ev: (url, sha, entry) for ev, url, sha, entry in cursor.fetchall()}
    inputs = []
    base_url = None
    for item in check.inputs:
        url, sha, entry = records[item.evidence_version]
        if digest(url) != item.url_key or sha != item.sha256:
            raise ValueError("wrong original")
        if other:
            # An independent service channel still inherits a stop for this site.
            if not any(
                grant["target"] == check.site
                and grant["language"] == check.language
                and (
                    "valid_until" not in grant
                    or datetime.now(UTC) < datetime.fromisoformat(grant["valid_until"])
                )
                for grant in entry["channels"]
            ):
                raise ValueError("unbound service")
            for action in check.actions:
                scope = rights.request(action, check.site, check.language, check.audience)
                active, _ = _controls(cursor, entry, {**scope, "source_version": sha})
                if active:
                    raise ValueError("site stopped")
        if check.service_ref is not None:
            endpoint = next(
                (
                    grant["base_url"]
                    for grant in entry["channels"]
                    if grant["target"] == check.target
                    and grant.get("base_url")
                    and digest(grant["base_url"].rstrip("/")) == check.service_ref
                ),
                None,
            )
            if not endpoint:
                raise ValueError("wrong provider")
            base_url = endpoint
        inputs.append((url, sha))
    _require(
        cursor,
        inputs,
        check.actions,
        check.target,
        check.language,
        check.audience,
        base_url=base_url,
    )
    return True


def _query(cursor, check):
    # A restored pre-addon database is not evidence of an empty registry.
    cursor.execute(
        "SELECT 'rights_entries'::regclass,'rights_events'::regclass,"
        "'rights_controls'::regclass,'rights_evidence'::regclass,"
        "'rights_decisions'::regclass,'rights_tasks'::regclass "
        "FROM rights_schema_migrations WHERE component='hub' AND version=1"
    )
    if not cursor.fetchone():
        raise RuntimeError("authority schema unavailable")
    if isinstance(check, _Check):
        return _allowed(cursor, check)
    if isinstance(check, _Enrollment):
        cursor.execute(
            "SELECT 1 FROM rights_entries "
            "WHERE encode(sha256(convert_to(to_json(url)::text,'UTF8')),'hex')=ANY(%s) LIMIT 1",
            (check.keys,),
        )
        return cursor.fetchone() is not None
    cursor.execute("SELECT COALESCE(MAX(revision),0) FROM rights_events")
    return cursor.fetchone()[0]


def create_service(ledger, tokens):
    if (
        set(tokens) != set(SITES)
        or len(set(tokens.values())) != len(SITES)
        or not all(re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token) for token in tokens.values())
    ):
        raise ValueError("each target needs an independent private token")
    # Hub already serializes these checks on its advisory transaction lock. Reuse only
    # the connection. Every request commits or rolls back before giving up the socket.
    gate = Lock()
    connection = None

    def lookup(value):
        nonlocal connection
        with gate:
            if connection is None or connection.closed:
                connection = ledger.connect()
            with ledger.transaction(connection) as cursor:
                return _query(cursor, value)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if connection is not None:
                connection.close()

    app = FastAPI(
        openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False, lifespan=lifespan
    )
    operations = {"/v1/revision": _Message, "/v1/enrolled": _Enrollment, "/v1/require": _Check}

    async def check(request: Request):
        try:
            auth = request.headers.get("authorization", "")
            site = next(
                (
                    site
                    for site, token in tokens.items()
                    if secrets.compare_digest(auth, "Bearer " + token)
                ),
                None,
            )
            if (
                site is None
                or request.query_params
                or not 0 < int(request.headers.get("content-length", "0")) <= 400000
            ):
                raise ValueError("unverified request")
            value = operations[request.url.path].model_validate_json(await request.body())
            if value.site != site:
                raise ValueError("wrong site")
            result = await run_in_threadpool(lookup, value)
        except (RightsPending, ValueError, KeyError):
            return JSONResponse({"error": "denied"}, status_code=403)
        except Exception:
            return JSONResponse({"error": "unavailable"}, status_code=503)
        return JSONResponse(
            {
                "binding": digest([value.nonce, value.model_dump(exclude={"nonce"}), result]),
                "result": result,
            },
            headers={"Cache-Control": "no-store"},
        )

    for path in operations:
        app.add_api_route(path, check, methods=["POST"])
    return app


def main():
    import uvicorn

    from .local_collection_runtime import _connection_url

    parser = argparse.ArgumentParser(
        description="Serve private rights checks only on IPv4 loopback."
    )
    parser.add_argument("--hub-connection-file", type=Path, required=True)
    parser.add_argument("--port", default=8791, type=int)
    for site in SITES:
        parser.add_argument(f"--{site}-token-file", type=Path, required=True)
    args = parser.parse_args()
    tokens = {
        site: getattr(args, site + "_token_file").read_text(encoding="ascii").strip()
        for site in SITES
    }
    app = create_service(Hub(_connection_url(args.hub_connection_file)), tokens)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
