"""One optional publication precondition for every report representation."""

from __future__ import annotations

from typing import Literal

from fastapi import Request, Response

from finance_context.api.errors import ApiError
from finance_context.api.http import _check_job_id, _ctx
from finance_context.graph.corrections import formula_changes, legacy_edges_match
from finance_context.store.publication import (
    GRAPH,
    PUBLICATION,
    FileSnapshot,
    legacy_sources,
    owns_publication,
    read_stamp,
    release_inputs,
)

SliceKind = Literal["catalog", "summary"]
HEADER = "FCB-Publication"


class PublicationRead:
    """Select once, bind the attempted read, then fence delivery.

    A restored byte-identical file can belong to the same release on the
    next request. It cannot stand in for the file used by this request.
    """

    def __init__(
        self, request: Request, job_id: str, *, slice_kind: SliceKind | None = None,
    ):
        _check_job_id(job_id)
        store = _ctx(request).store
        self.dest = store.dest_dir(job_id)
        self.marker = FileSnapshot.capture(self.dest / PUBLICATION)
        self.stamp = read_stamp(self.marker) if self.marker.identity else {}
        self.book = self.dest if self.stamp.get("colocated") else store.shared_dir(job_id)
        self.used = {self.marker}
        if not self.marker.identity:
            self._select_legacy(slice_kind)
        if self.marker.identity and not owns_publication(self.dest, self.stamp):
            raise ApiError(409, "report_not_ready")
        self.release = self.stamp.get("release")
        self.pinned = HEADER in request.headers
        self.parts = {self.marker.path: self.marker}
        self.available = False
        if self.release:
            try:
                parts, self.available = release_inputs(self.dest, self.book, self.stamp)
                self.parts.update(parts)
            except OSError as exc:
                raise ApiError(409, "report_not_ready") from exc
        if self.pinned and (
            not self.available or request.headers.getlist(HEADER) != [self.release]
        ):
            raise ApiError(409, "report_not_ready")

    def _select_legacy(self, slice_kind: SliceKind | None) -> None:
        if not self.dest.exists():
            raise ApiError(404, "not_found")
        sources = legacy_sources(self.dest, self.book)
        # A pre-stage {} is readable as a document but has no summary statistics.
        if sources is None or (sources.placeholder_graph and slice_kind == "summary"):
            raise ApiError(409, "report_not_ready")
        self.used.update(sources.evidence)
        if not sources.upload:
            return
        # Only the pre-marker catalog is a projection of context alone.
        # Missing files cannot provide evidence for any dependent response.
        graph = FileSnapshot.capture(self.dest / GRAPH[0])
        local = FileSnapshot.capture(self.dest / GRAPH[3])
        self.used.update((graph, local))
        if not graph.identity:
            if slice_kind == "catalog" and local.identity:
                return  # published_documents still requires the old untagged pair.
            raise ApiError(409, "report_not_ready")
        try:
            verified = False
            for root in {self.dest, self.book}:
                cells = FileSnapshot.capture(root / "ir/cells.parquet")
                edges = FileSnapshot.capture(root / "ir/cell_edges.parquet")
                operands = FileSnapshot.capture(root / "ir/edges.parquet")
                self.used.update((cells, edges, operands))
                if not any(p.identity for p in (cells, edges, operands)):
                    continue
                if (
                    not cells.identity or not edges.identity or not operands.identity
                    or formula_changes(cells, graph)
                    or not legacy_edges_match(edges, graph, operands, cells)
                    or (local.identity and not legacy_edges_match(local, graph, operands, cells))
                ):
                    raise ApiError(409, "report_not_ready")
                verified = True
            if not verified:
                raise ApiError(409, "report_not_ready")
        except (
            OSError, ValueError, LookupError, TypeError, AttributeError,
            OverflowError, RecursionError,
        ) as exc:
            raise ApiError(409, "report_not_ready") from exc

    def require(self, *inputs: FileSnapshot) -> None:
        """Bind even a cache hit to its actual choice of files, before use."""
        for part in inputs:
            if not self.release and part.path != self.marker.path:
                continue
            if self.parts.get(part.path) != part:
                raise ApiError(409, "report_not_ready")
            if part.path == self.book / "ir/cell_edges.parquet" and self.release:
                # Fallback is itself a selection: the primary must have
                # been absent when we chose these inputs.
                primary = self.parts[self.dest / "graph/edges.parquet"]
                if primary.identity:
                    raise ApiError(409, "report_not_ready")
                self.used.add(primary)
            self.used.add(part)

    def check_document(self) -> None:
        """Static reports cannot project a revised expression like a trace can."""
        if not self.release:
            return
        cells = self.parts[self.book / "ir/cells.parquet"]
        self.require(cells)
        try:
            if not cells.published(self.stamp, self.book):
                graph = self.parts[self.dest / GRAPH[0]]
                self.require(graph)
                if (
                    not cells.identity or not graph.published(self.stamp, self.dest)
                    or formula_changes(cells, graph)
                ):
                    raise ApiError(409, "report_not_ready")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ApiError(409, "report_not_ready") from exc

    def finish[T: Response](self, response: T) -> T:
        if any(FileSnapshot.capture(p.path) != p for p in self.used):
            raise ApiError(409, "report_not_ready")
        available = self.available and all(
            FileSnapshot.capture(p.path) == p for p in self.parts.values() if p not in self.used
        )
        if self.pinned and not available:
            raise ApiError(409, "report_not_ready")
        if available:
            response.headers[HEADER] = self.release
        elif self.release and any(
            part.identity and part.path.suffix == ".parquet"
            and not part.published(self.stamp, part.path.parents[1])
            for part in self.used
        ):
            # Source text is still the workbook's expression. A corrected
            # walk is a projection only, never proof of that expression.
            response.headers["FCB-Projection"] = "revised"
        response.headers["Vary"] = HEADER
        return response
