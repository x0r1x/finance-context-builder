"""One read set per pinned HTTP request, including deferred response streams."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
from fastapi import Request
from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from finance_context.adapters.disk_store import DiskStore
from finance_context.api.errors import ApiError
from finance_context.api.http import _check_job_id, _ctx
from finance_context.api.state import AppContext
from finance_context.api.threads import run_blocking
from finance_context.app.publisher import publisher_stamp
from finance_context.store.release import MANIFEST, capture

_HEADER = "FCB-Publication"


def validator(request: Request, fallback: str) -> str:
    # Paths and inodes in the private directory change on every request.
    token = getattr(request.state, "publication", None)
    if token is None:
        return fallback
    key = token.encode() + b":" + request.url.path.encode() + b"?" + request.scope["query_string"]
    return '"' + sha256(key).hexdigest() + '"'


def _open(
    ctx: AppContext, job: str, expected: str | None, scratch: TemporaryDirectory,
) -> tuple[AppContext, str] | None:
    dest = ctx.store.dest_dir(job)
    if expected is None and not (dest / MANIFEST).exists():
        # Legacy catalog remains readable, but cannot establish a pin.
        return None
    store = DiskStore(Path(scratch.name), session_id=ctx.store.session_id)
    token = capture(
        dest, ctx.store.shared_dir(job), store.dest_dir(job), store.shared_dir(job),
        publisher_stamp(), ctx.settings.trace_range_members, expected,
    )
    return replace(ctx, store=store), token


class PublicationRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        pins = request.headers.getlist(_HEADER)
        bootstrap = request.method == "HEAD" and self.path.endswith("/catalog")
        if not pins and not bootstrap:
            return await super().handle(scope, receive, send)
        job = request.path_params["job_id"]
        _check_job_id(job)
        if len(pins) > 1 or (pins and not pins[0]):
            raise ApiError(409, "report_not_ready")
        ctx = _ctx(request)
        scratch = await run_blocking(ctx, TemporaryDirectory)
        try:
            try:
                expected = pins[0] if pins else None
                opened = await run_blocking(ctx, _open, ctx, job, expected, scratch)
            except (ValueError, OSError) as exc:
                raise ApiError(409, "report_not_ready") from exc
            if opened is None:
                return await super().handle(scope, receive, send)
            request.state.read_ctx, token = opened
            request.state.publication = token

            async def publish(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] in (200, 304):
                    MutableHeaders(scope=message)[_HEADER] = token
                await send(message)

            await super().handle(scope, receive, publish)
        finally:
            with anyio.CancelScope(shield=True):
                await run_blocking(ctx, scratch.cleanup)
