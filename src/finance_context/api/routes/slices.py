from __future__ import annotations

from collections import deque
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from finance_context.api.errors import ApiError
from finance_context.api.etag import (
    CACHE_CONTROL,
    cached_json,
    etag_matches,
    json_bytes,
    not_modified,
    strong_etag,
)
from finance_context.api.http import (
    _content_sha256,
    _ctx,
    _errors,
    _read_json,
    _require_artifact,
    _schema_id,
)
from finance_context.api.publication import PublicationRead
from finance_context.api.routes.trace import _precedents
from finance_context.api.threads import run_blocking
from finance_context.context.catalog import build_catalog
from finance_context.context.observations import build_observations
from finance_context.context.summary import build_summary
from finance_context.graph.models import FormulaLink
from finance_context.graph.trace import (
    TRACE_READ_ATTEMPTS,
    ObservationInputs,
    TraceInputsChanged,
    may_have_stops,
)
from finance_context.models.catalog import CatalogDocument
from finance_context.models.context import ContextDocument
from finance_context.models.observation import ObservationDocument
from finance_context.models.summary import SummaryDocument
from finance_context.store.publication import PUBLICATION, FileSnapshot, published_documents
from finance_context.store.read_view import InputChanged, open_inputs

router = APIRouter()

_NOT_MODIFIED = {304: {"description": "Not modified"}}
_OWN_LABEL = "Case-insensitive substring of the row's own label."
# Bump when the observation body can change for unchanged input artifacts.
_OBSERVATION_REPRESENTATION_VERSION = 21
# Only validators of successful deep projections, never workbook data.
_CHECKED_TRACES: deque[str] = deque(maxlen=128)


def _stat_head(etag: str) -> Response:
    """HEAD answers from the file stat. It does not build a projection."""
    return Response(
        status_code=200,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": CACHE_CONTROL},
    )


def _not_modified_or_none(request: Request, etag: str) -> Response | None:
    if etag_matches(request.headers.get("if-none-match"), etag):
        return not_modified(etag)
    return None


def _json_slice(
    request: Request, job_id: str, schema: str, paths: tuple[Path, ...],
    selector: tuple, head: bool, build: Callable[[], dict], *, catalog_only: bool = False,
) -> Response:
    ctx = _ctx(request)
    dest = ctx.store.dest_dir(job_id)

    def capture():
        return (
            publication.stamp.get("source_sha256") or _content_sha256(dest),
            tuple(FileSnapshot.capture(p) for p in paths),
            FileSnapshot.capture(dest / PUBLICATION),
        )

    for _ in range(TRACE_READ_ATTEMPTS):
        publication = PublicationRead(
            request, job_id, slice_kind="catalog" if catalog_only else "summary",
        )
        before = capture()
        digest, parts, marker = before
        publication.require(*parts, marker)
        if not all(p.identity for p in parts) or not published_documents(
            dest, *parts, summary=not catalog_only,
        ):
            continue
        key = (
            publication.release, ctx.settings.session_id, job_id, selector,
            [part.identity for part in parts],
        )
        etag = strong_etag(schema, digest, variant=sha256(json_bytes(key)).hexdigest())
        try:
            response = _not_modified_or_none(request, etag)
            if response is None:
                if head:
                    response = _stat_head(etag)
                else:
                    with open_inputs(*parts):
                        response = cached_json(build(), etag)
        except InputChanged:
            continue
        except Exception:
            if capture() != before:
                continue
            raise
        if capture() == before:
            return publication.finish(response)
    raise ApiError(409, "report_not_ready")


@router.get(
    "/v1/context-jobs/{job_id}/catalog",
    response_model=CatalogDocument,
    summary="Row catalog without values",
    responses={**_NOT_MODIFIED, **_errors(404, 409)},
)
async def get_catalog(
    request: Request,
    job_id: str,
    q: Annotated[str | None, Query(description=_OWN_LABEL)] = None,
    sheet: Annotated[str | None, Query()] = None,
    limit: Annotated[int | None, Query(ge=1, le=10000)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    ctx = _ctx(request)
    return await run_blocking(
        ctx,
        _catalog,
        request,
        job_id,
        q,
        sheet,
        limit,
        offset,
        request.method == "HEAD",
    )


def _catalog(
    request: Request,
    job_id: str,
    q: str | None,
    sheet: str | None,
    limit: int | None,
    offset: int,
    head: bool,
) -> Response:
    path = _require_artifact(request, job_id, "context/context.json")

    def build() -> dict:
        context = ContextDocument.model_validate(_read_json(path))
        doc = build_catalog(context, q=q, sheet=sheet, limit=limit, offset=offset)
        return doc.model_dump(mode="json", by_alias=True)

    return _json_slice(
        request, job_id, _schema_id(CatalogDocument), (path,),
        (q, sheet, limit, offset), head, build, catalog_only=True,
    )


router.add_api_route(
    "/v1/context-jobs/{job_id}/catalog",
    get_catalog,
    methods=["HEAD"],
    include_in_schema=False,
    response_model=CatalogDocument,
)


@router.get(
    "/v1/context-jobs/{job_id}/summary",
    response_model=SummaryDocument,
    summary="Workbook passport without links or cell caches",
    responses={**_NOT_MODIFIED, **_errors(404, 409)},
)
async def get_summary(request: Request, job_id: str) -> Response:
    ctx = _ctx(request)
    return await run_blocking(ctx, _summary, request, job_id, request.method == "HEAD")


def _summary(request: Request, job_id: str, head: bool) -> Response:
    context_path = _require_artifact(request, job_id, "context/context.json")
    graph_path = _require_artifact(request, job_id, "graph/graph.json")

    def build() -> dict:
        doc = build_summary(_read_json(context_path), _read_json(graph_path))
        return doc.model_dump(mode="json", by_alias=True)

    return _json_slice(
        request, job_id, _schema_id(SummaryDocument), (context_path, graph_path), (), head, build,
    )


router.add_api_route(
    "/v1/context-jobs/{job_id}/summary",
    get_summary,
    methods=["HEAD"],
    include_in_schema=False,
    response_model=SummaryDocument,
)


@router.get(
    "/v1/context-jobs/{job_id}/observations",
    response_model=ObservationDocument,
    summary="Selected row-period observations",
    responses={**_NOT_MODIFIED, **_errors(400, 404, 409)},
)
async def get_observations(
    request: Request,
    job_id: str,
    row_key: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query(description=_OWN_LABEL)] = None,
    period_id: Annotated[list[str] | None, Query()] = None,
    precedent_depth: Annotated[int, Query(ge=0, le=3)] = 0,
    limit: Annotated[int, Query(ge=1, le=48)] = 24,
) -> Response:
    ctx = _ctx(request)
    return await run_blocking(
        ctx,
        _observations,
        request,
        job_id,
        row_key,
        q,
        period_id,
        precedent_depth,
        limit,
        request.method == "HEAD",
    )


def _observations(
    request: Request,
    job_id: str,
    row_key: list[str] | None,
    q: str | None,
    period_id: list[str] | None,
    precedent_depth: int,
    limit: int,
    head: bool,
) -> Response:
    _require_artifact(request, job_id, "context/context.json")
    _require_artifact(request, job_id, "graph/graph.json")
    if not (row_key or (q and q.strip())):
        raise ApiError(400, "selector_required")
    ctx = _ctx(request)
    dest = ctx.store.dest_dir(job_id)

    def read(inputs: ObservationInputs) -> dict:
        with open_inputs(inputs.context, inputs.graph_json, inputs.copy_cells):
            return project(inputs)

    def project(inputs: ObservationInputs) -> dict:
        context_payload = _read_json(inputs.context.path)
        graph_payload = _read_json(inputs.graph_json.path)
        context = ContextDocument.model_validate(context_payload)
        raw_links = graph_payload.get("links") or []
        links = [
            FormulaLink.model_validate(item)
            for item in raw_links
            if isinstance(raw_links, list) and isinstance(item, dict)
        ]
        changes = inputs.publication.corrections(inputs.copy_cells, inputs.graph_json)
        for link in links:
            if link.cell in changes:
                # A corrected link cannot prove the previously inherited unit.
                link.value_source_cell = None
                if change := changes[link.cell]:
                    link.formula = change.formula
                    link.refs = [change.target]
                    link.formula_class = None
        lookup = (
            _precedents(dest, inputs.trace, ctx.settings.trace_range_members)
            if inputs.trace is not None else None
        )
        doc = build_observations(
            context,
            links,
            row_keys=row_key,
            q=q,
            period_ids=period_id,
            precedent_depth=precedent_depth,
            limit=limit,
            precedents=lookup,
            cell_cache=inputs.copy_cells.path if inputs.copy_cells.identity else None,
        )
        for item in doc.observations:
            cell = f"{item.source.sheet}!{item.source.cell}"
            if cell in changes and not changes[cell]:
                raise TraceInputsChanged
        return doc.model_dump(mode="json", by_alias=True)

    schema = _schema_id(ObservationDocument)

    def respond(inputs: ObservationInputs, digest: str) -> Response:
        if inputs.context.identity is None or inputs.graph_json.identity is None:
            raise ApiError(409, "report_not_ready")
        key = (
            _OBSERVATION_REPRESENTATION_VERSION,
            publication.release,
            ctx.settings.session_id,
            job_id,
            row_key,
            q,
            period_id,
            limit,
            precedent_depth,
            ctx.settings.trace_range_members,
            inputs.cache_key(),
        )
        # Compute the validator and body from the same captured artifacts.
        variant = sha256(json_bytes(key)).hexdigest()
        etag = strong_etag(schema, digest, variant=variant)
        cached = _not_modified_or_none(request, etag)
        if cached is not None or head:
            # Only the selected walk can tell whether it crosses a stopped
            # formula or needs a missing range input. Check before the first 304.
            trace = inputs.trace
            if etag not in _CHECKED_TRACES and (
                inputs.publication.corrections(inputs.copy_cells, inputs.graph_json)
                or (trace and (
                    not trace.index.identity or not trace.presence.identity
                    or trace.publication.stops.identity or may_have_stops(inputs.copy_cells)
                ))
            ):
                read(inputs)
            return cached if cached is not None else _stat_head(etag)
        return cached_json(read(inputs), etag)

    for _ in range(TRACE_READ_ATTEMPTS):
        publication = PublicationRead(request, job_id)
        book = publication.book
        inputs = ObservationInputs.capture(dest, book, with_trace=bool(precedent_depth))
        publication.require(*inputs.files())
        digest = publication.stamp.get("source_sha256") or _content_sha256(dest)
        try:
            response = inputs.read_consistently(
                dest, book, lambda inputs=inputs, digest=digest: respond(inputs, digest)
            )
            if publication.stamp.get("source_sha256") or _content_sha256(dest) == digest:
                validated = publication.finish(response)
                if validated.headers["etag"] not in _CHECKED_TRACES:
                    _CHECKED_TRACES.append(validated.headers["etag"])
                return validated
        except TraceInputsChanged:
            continue
    raise ApiError(409, "report_not_ready")


router.add_api_route(
    "/v1/context-jobs/{job_id}/observations",
    get_observations,
    methods=["HEAD"],
    include_in_schema=False,
    response_model=ObservationDocument,
)
