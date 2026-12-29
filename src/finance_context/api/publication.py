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
    FileSnapshot,
    diagnostics_current,
    owns_publication,
    read_stamp,
    unverified_conversion,
)

HEADER = "FCB-Publication"


class PublicationRead:
    """Capture and finish in the route worker, including for HEAD and 304.

    Only an intact committed set is pinnable. Independent unpinned queries
    still use the narrower checks of their own projection.
    """

    def __init__(self, request: Request, job_id: str):
        _check_job_id(job_id)
        store = _ctx(request).store
        self.dest = store.dest_dir(job_id)
        self.marker = FileSnapshot.capture(self.dest / PUBLICATION)
        self.stamp = read_stamp(self.marker.path) if self.marker.identity else {}
        self.book = self.dest if self.stamp.get("colocated") else store.shared_dir(job_id)
        if not self.marker.identity and unverified_conversion(self.dest, self.book):
            raise ApiError(409, "report_not_ready")
        if self.marker.identity and not owns_publication(self.dest, self.stamp):
            raise ApiError(409, "report_not_ready")
        self.release = self.stamp.get("release")
        self.pinned = HEADER in request.headers
        self._document_inputs: tuple[FileSnapshot, ...] = ()
        self.available = self._complete()
        if self.pinned and (
            not self.available or request.headers.getlist(HEADER) != [self.release]
        ):
            raise ApiError(409, "report_not_ready")

    def _complete(self) -> bool:
        stamp = self.stamp
        if stamp.get("job_id") != self.dest.name or not owns_publication(self.dest, stamp):
            return False
        # Do not advance revision checkpoints just to offer a pin. Editable
        # projections outside the manifest need a fresh build to be pinned.
        return (
            all(FileSnapshot.capture(self.dest / n).published(stamp, self.dest)
                for n in GRAPH + CONTEXT)
            and all(FileSnapshot.capture(self.book / n).published(stamp, self.book)
                    for n in (COMPILE, LAYOUT, *SHARED))
            and diagnostics_current(self.book)
        )

    def check_document(self) -> None:
        """Static reports cannot project a revised expression like a trace can."""
        if not self.release:
            return
        cells = FileSnapshot.capture(self.book / "ir/cells.parquet")
        self._document_inputs = (cells,)
        if not cells.published(self.stamp, self.book):
            graph = FileSnapshot.capture(self.dest / GRAPH[0])
            self._document_inputs = (cells, graph)
            if not cells.identity or not graph.published(self.stamp, self.dest):
                raise ApiError(409, "report_not_ready")
            try:
                if formula_changes(cells, graph):
                    raise ApiError(409, "report_not_ready")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ApiError(409, "report_not_ready") from exc

    def finish[T: Response](self, response: T) -> T:
        if any(FileSnapshot.capture(p.path) != p for p in self._document_inputs):
            raise ApiError(409, "report_not_ready")
        available = self.available and self._complete()
        if (self.pinned and not available) or FileSnapshot.capture(self.marker.path) != self.marker:
            raise ApiError(409, "report_not_ready")
        if available:
            response.headers[HEADER] = self.release
        response.headers["Vary"] = HEADER
        return response
