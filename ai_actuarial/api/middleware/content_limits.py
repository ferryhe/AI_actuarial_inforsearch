from __future__ import annotations

import time
from contextlib import asynccontextmanager

import anyio
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..content_limits import (
    DATABASE_ERRORS,
    LEASE_SECONDS,
    ContentLimitExceeded,
    ContentLimitUnavailable,
    limit_response,
)


@asynccontextmanager
async def content_limit_lifespan(app):
    quota = app.state.content_limits
    if quota is None:
        yield
        return

    async def maintain():
        if not quota.ready:
            await anyio.to_thread.run_sync(quota.initialize)
        await anyio.to_thread.run_sync(quota.maintain)

    async def maintain_safely():
        try:
            await maintain()
        except (RuntimeError, *DATABASE_ERRORS):
            quota.fault("maintenance")

    async def periodic():
        while True:
            await anyio.sleep(30)
            await maintain_safely()

    with quota.reuse_connections():
        await maintain_safely()
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(periodic)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()


def _eligible_route(scope: Scope) -> bool:
    if scope["type"] != "http" or scope["method"] != "GET" or not scope["app"].state.content_limits:
        return False
    path = scope["path"]
    return path in {
        "/api/download",
        "/api/files/detail",
        "/api/rag/files/preview",
        "/api/rag/files/preview/raw",
        "/api/article-interpretations",
    } or (path.startswith("/api/files/") and path.endswith("/markdown"))


def _length(message: Message) -> int | None:
    value = Headers(raw=message.get("headers", [])).get("content-length", "")
    return int(value) if value.isdecimal() else None


def _content_response(message: Message) -> bool:
    status = message["status"]
    if status == 200:
        return _length(message) != 0
    if status != 206 or not _length(message):
        return False
    headers = Headers(raw=message.get("headers", []))
    return headers.get("content-range", "").startswith("bytes ") or headers.get(
        "content-type", ""
    ).startswith("multipart/byteranges;")


class ContentAdmissionMiddleware:
    """Test the final status and reserve before normal middleware accepts the response."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _eligible_route(scope):
            await self.app(scope, receive, send)
            return
        quota = scope["app"].state.content_limits
        state = scope.setdefault("state", {})
        start = None

        async def allow(header, access):
            access.started_at = quota.now()
            if quota.mode == "enforce":
                await anyio.to_thread.run_sync(quota.reserve, access)
            state["content_admitted"] = True
            await send(header)

        async def inspect(message: Message) -> None:
            nonlocal start
            access = state.get("content_access")
            if access and message["type"] == "http.response.start" and _content_response(message):
                if _length(message) is None:
                    start = message
                    return
                await allow(message, access)
                return
            if message["type"] == "http.response.body":
                if start:
                    if message.get("body"):
                        await allow(start, access)
                        start = None
                    elif message.get("more_body", False):
                        return
                    else:
                        await send(start)
                        start = None
                if not message.get("more_body", False):
                    state["content_inner_finished"] = True
            await send(message)

        # The standard body stream gives the outer middleware the actual delivered byte count.
        if "http.response.pathsend" in scope.get("extensions", {}):
            scope = {**scope, "extensions": {**scope["extensions"]}}
            scope["extensions"].pop("http.response.pathsend")
        try:
            await self.app(scope, receive, inspect)
        except (ContentLimitExceeded, ContentLimitUnavailable) as exc:
            response = limit_response(exc, state["content_access"].operation)
            await response(scope, receive, send)


class ContentDeliveryMiddleware:
    """Observe transport completion outside the application's streaming middlewares."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _eligible_route(scope):
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        quota = scope["app"].state.content_limits
        began = time.perf_counter()
        size = 0
        status = 0
        expected = None
        delivery = None
        disconnected = False

        async def watch_disconnection():
            nonlocal disconnected
            while True:
                if (await receive())["type"] == "http.disconnect":
                    if delivery is None:
                        disconnected = True
                        tasks.cancel_scope.cancel()
                    return

        async def renew(access):
            while True:
                await anyio.sleep(LEASE_SECONDS / 4)
                if not await anyio.to_thread.run_sync(quota.renew, access):
                    tasks.cancel_scope.cancel()
                    return

        async def track(message: Message) -> None:
            nonlocal size, status, expected, delivery
            if state.get("content_admitted") and message["type"] == "http.response.start":
                status = message["status"]
                expected = _length(message)
                tasks.start_soon(watch_disconnection)
                access = state["content_access"]
                if access.reserved:
                    tasks.start_soon(renew, access)
            await send(message)
            if message["type"] == "http.response.body" and status in {200, 206}:
                size += len(message.get("body", b""))
                if (
                    not message.get("more_body", False)
                    and size
                    and not disconnected
                    and state.get("content_inner_finished")
                    and (expected is None or expected == size)
                ):
                    delivery = ((time.perf_counter() - began) * 1000, size, status)

        try:
            async with anyio.create_task_group() as tasks:
                try:
                    await self.app(scope, receive, track)
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            access = state.get("content_access")
            if access and (access.reserved or (delivery and quota.ready)):
                with anyio.CancelScope(shield=True):
                    for _ in range(2):
                        try:
                            await anyio.to_thread.run_sync(quota.finish, access, delivery)
                            break
                        except DATABASE_ERRORS:
                            quota.fault("finish")
