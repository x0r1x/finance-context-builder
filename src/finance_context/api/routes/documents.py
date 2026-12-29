from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from finance_context.api.errors import ApiError
from finance_context.api.http import _LOGGER, _MARKDOWN, _ctx, _errors, _require_artifact
from finance_context.api.publication import PublicationRead
from finance_context.api.state import AppContext
from finance_context.api.threads import run_blocking
from finance_context.graph.models import GraphDocument
from finance_context.graph.trace import TRACE_READ_ATTEMPTS
from finance_context.models.context import ContextDocument
from finance_context.observability import log_event
from finance_context.render.markdown import commit_renderer_stamp, refresh_context_markdown
from finance_context.settings import Settings
from finance_context.store.duckdb_io import PublishedFile, republish_file
from finance_context.store.fs import file_lock
from finance_context.store.publication import PUBLICATION, FileSnapshot, published_documents
from finance_context.store.read_view import verify

router = APIRouter()


def _next_chunk(iterator: Iterator[bytes]) -> bytes:
    return next(iterator, b"")


async def _chunks(ctx: AppContext, body: PublishedFile) -> AsyncIterator[bytes]:
    """Read the next chunk outside the event loop. ``run_blocking`` owns the thread."""
    iterator = iter(body)
    try:
        while True:
            chunk = await run_blocking(ctx, _next_chunk, iterator)
            if not chunk:
                return
            yield chunk
    finally:
        await run_blocking(ctx, body.close)


def _document_response(ctx: AppContext, body: PublishedFile, media_type: str) -> StreamingResponse:
    return StreamingResponse(
        _chunks(ctx, body),
        media_type=media_type,
        headers={"Content-Length": str(body.content_length)},
    )


def _republish_context_md(settings: Settings, path: Path, job_id: str) -> bool:
    """Copy the refreshed markdown. False leaves the caller on the local bytes."""
    try:
        republish_file(settings, path, job_id, "context/context.md")
    except Exception:
        _LOGGER.warning("minio export failed for context.md")
        return False
    return True


def _freeze(part: FileSnapshot, expected: str | None) -> PublishedFile:
    """A response may outlive both the release and its on-disk files.

    Spool only the requested document. Its private handle survives replacement
    and in-place repair between chunks. RAM is bounded by one copy buffer.
    """
    body = TemporaryFile()
    try:
        digest = sha256()
        with part.path.open("rb") as source:
            verify(part, source.fileno())
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                body.write(chunk)
            verify(part, source.fileno())
        if expected and digest.hexdigest() != expected:
            raise OSError("unpublished document")
        size = body.tell()
        body.seek(0)
        return PublishedFile(size, body)
    except BaseException:
        body.close()
        raise


def _open_document(request: Request, job_id: str, name: str) -> StreamingResponse:
    ctx = _ctx(request)
    path = _require_artifact(request, job_id, name)
    dest = ctx.store.dest_dir(job_id)
    publication = PublicationRead(request, job_id)
    publication.check_document()
    marker = dest / PUBLICATION
    # The renderer can replace context.md independently of the pipeline.
    source = dest / "context/context.json" if name == "context/context.md" else path
    for _ in range(TRACE_READ_ATTEMPTS):
        before = FileSnapshot.capture(marker)
        part = FileSnapshot.capture(source)
        if not published_documents(dest, part):
            continue
        try:
            publication.require(before, part)
            # A committed release is immutable to GET. Only a legacy export
            # can need an on-demand render, under the writer's job lock.
            if source != path and not publication.release:
                with file_lock(dest / ".lock", blocking=False) as acquired:
                    if not acquired or marker.exists() or FileSnapshot.capture(source) != part:
                        continue
                    _refresh_markdown(ctx.settings, path, job_id)
            document = FileSnapshot.capture(path) if source != path else part
            publication.require(document)
            if source != path and not published_documents(dest, document):
                continue
            body = _freeze(document, publication.stamp.get(name + ".sha256"))
        except OSError:
            continue
        # Verify both the renderer input and the file opened for streaming.
        if (
            FileSnapshot.capture(marker) == before and FileSnapshot.capture(source) == part
            and (source == path or FileSnapshot.capture(path) == document)
        ):
            try:
                media = "application/json" if name.endswith(".json") else "text/markdown"
                return publication.finish(_document_response(ctx, body, media))
            except BaseException:
                body.close()
                raise
        body.close()
    raise ApiError(409, "report_not_ready")


def _refresh_markdown(settings: Settings, path: Path, job_id: str) -> bool:
    """Return whether an export failure requires streaming the local file."""
    if refresh_context_markdown(path.parent):
        log_event(
            _LOGGER,
            logging.INFO,
            "context_md_refresh",
            "context.md rewritten from context.json",
            job_id=job_id,
        )
        if not _republish_context_md(settings, path, job_id):
            return True
        commit_renderer_stamp(path.parent)
    return False


@router.get(
    "/v1/context-jobs/{job_id}/context.json",
    response_model=ContextDocument,
    summary="Context JSON",
    responses=_errors(404, 409),
)
async def get_context_json(request: Request, job_id: str) -> StreamingResponse:
    ctx = _ctx(request)
    return await run_blocking(ctx, _open_document, request, job_id, "context/context.json")


@router.get(
    "/v1/context-jobs/{job_id}/context.md",
    response_class=PlainTextResponse,
    summary="Context Markdown",
    responses={200: _MARKDOWN, **_errors(404, 409)},
)
async def get_context_md(request: Request, job_id: str) -> StreamingResponse:
    ctx = _ctx(request)
    return await run_blocking(ctx, _open_document, request, job_id, "context/context.md")


@router.get(
    "/v1/context-jobs/{job_id}/graph.json",
    response_model=GraphDocument,
    summary="Formula graph JSON",
    responses=_errors(404, 409),
)
async def get_graph_json(request: Request, job_id: str) -> StreamingResponse:
    ctx = _ctx(request)
    return await run_blocking(ctx, _open_document, request, job_id, "graph/graph.json")


@router.get(
    "/v1/context-jobs/{job_id}/graph.md",
    response_class=PlainTextResponse,
    summary="Formula graph Markdown",
    responses={200: _MARKDOWN, **_errors(404, 409)},
)
async def get_graph_md(request: Request, job_id: str) -> StreamingResponse:
    ctx = _ctx(request)
    return await run_blocking(ctx, _open_document, request, job_id, "graph/graph.md")
