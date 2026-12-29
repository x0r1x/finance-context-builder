"""One optional publication precondition for every report representation."""

from __future__ import annotations

from fastapi import Request, Response

from finance_context.api.errors import ApiError
from finance_context.api.http import _check_job_id, _ctx
from finance_context.graph.corrections import formula_changes
from finance_context.store.publication import (
    COMPILE,
    CONTEXT,
    GRAPH,
    LAYOUT,
    PUBLICATION,
    SHARED,
    STOPS,
    FileSnapshot,
    owns_publication,
    read_stamp,
    unverified_conversion,
    valid_stops,
)

HEADER = "FCB-Publication"


class PublicationRead:
    """Select once, bind the attempted read, then fence delivery.

    A restored byte-identical file can belong to the same release on the
    next request. It cannot stand in for the file used by this request.
    """

    def __init__(self, request: Request, job_id: str):
        _check_job_id(job_id)
        store = _ctx(request).store
        self.dest = store.dest_dir(job_id)
        self.marker = FileSnapshot.capture(self.dest / PUBLICATION)
        self.stamp = read_stamp(self.marker) if self.marker.identity else {}
        self.book = self.dest if self.stamp.get("colocated") else store.shared_dir(job_id)
        if not self.marker.identity and unverified_conversion(self.dest, self.book):
            raise ApiError(409, "report_not_ready")
        if self.marker.identity and not owns_publication(self.dest, self.stamp):
            raise ApiError(409, "report_not_ready")
        self.release = self.stamp.get("release")
        self.pinned = HEADER in request.headers
        self.parts = {self.marker.path: self.marker}
        self.used = {self.marker}
        self.available = False
        if self.release:
            shared = (COMPILE, LAYOUT, *SHARED)
            for root, names in ((self.dest, GRAPH + CONTEXT), (self.book, (*shared, STOPS))):
                for name in names:
                    path = root / name
                    self.parts[path] = FileSnapshot.capture(path)
            try:
                self.available = (
                    self.stamp.get("job_id") == job_id
                    and all(
                        self.parts[root / name].published(self.stamp, root)
                        for root, names in ((self.dest, GRAPH + CONTEXT), (self.book, shared))
                        for name in names
                    )
                    and valid_stops(self.parts[self.book / COMPILE], self.parts[self.book / STOPS])
                )
            except OSError as exc:
                raise ApiError(409, "report_not_ready") from exc
        if self.pinned and (
            not self.available or request.headers.getlist(HEADER) != [self.release]
        ):
            raise ApiError(409, "report_not_ready")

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
