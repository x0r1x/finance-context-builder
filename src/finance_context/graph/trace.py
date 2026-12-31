from __future__ import annotations

import json
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pyarrow.parquet as pq

from finance_context.formulas.csr import SheetUsage, _span_has, present_count, whole_axis
from finance_context.graph.corrections import Correction, formula_changes, reconcile_targets
from finance_context.graph.models import TraceDocument, TraceEdge, TraceNode
from finance_context.graph.ownership import GraphCells
from finance_context.graph.ranges import CellGrid, CoverIndex, range_nodes
from finance_context.graph.refs import parse_node_id
from finance_context.labels import own_label_contains
from finance_context.layout.models import Layout
from finance_context.settings import DEFAULT_TRACE_RANGE_MEMBERS
from finance_context.store.fs import read_parquet
from finance_context.store.publication import (
    COMPILE,
    LAYOUT,
    PRESENCE,
    PUBLICATION,
    STOPS,
    FileSnapshot,
    legacy_sources,
    owns_publication,
    published_documents,
    read_stamp,
    stop_nodes,
    valid_stops,
)
from finance_context.store.read_view import InputChanged, open_inputs, read_path

_FILLED = {"calculated", "input"}
TRACE_READ_ATTEMPTS = 2


class TraceInputsChanged(RuntimeError):
    """A graph publication changed while the request was reading it."""


def _input_root(dest: Path, book: Path) -> Path:
    # Pipeline.run without shared_dir keeps the whole compilation in dest.
    # Select it only if this publication pins that exact compile.json.
    if dest != book:
        local = FileSnapshot.capture(dest / COMPILE)
        if local.identity and read_stamp(dest / PUBLICATION).get(COMPILE) == list(local.identity):
            return dest
    return book


@lru_cache(maxsize=128)
def _marker(part: FileSnapshot) -> dict:
    return read_stamp(part)


@dataclass(frozen=True, slots=True)
class _Publication:
    stamp: FileSnapshot
    compile: FileSnapshot
    stops: FileSnapshot

    @classmethod
    def capture(cls, dest: Path, book: Path) -> _Publication:
        return cls(
            FileSnapshot.capture(dest / PUBLICATION), FileSnapshot.capture(book / COMPILE),
            FileSnapshot.capture(book / STOPS),
        )

    def presence(self, book: Path) -> FileSnapshot:
        """An unverified map is unavailable only to walks needing a whole axis."""
        part = FileSnapshot.capture(book / PRESENCE)
        if not part.identity or not self.stamp.identity:
            return part
        stamp = _marker(self.stamp)
        receipt = stamp
        if PRESENCE not in stamp:
            # Older publications pinned the map through the shared layout.
            receipt = read_stamp(book / "layout/inputs.json")
            if any(receipt.get(k) != stamp.get(k) for k in (COMPILE, LAYOUT)):
                return FileSnapshot(part.path, None)
        return part if part.published(receipt, book) else FileSnapshot(part.path, None)

    def corrections(
        self, cells: FileSnapshot, graph: FileSnapshot,
    ) -> dict[str, Correction | None]:
        if not self.stamp.identity:
            return {}
        stamp = _marker(self.stamp)
        if cells.published(stamp, self.compile.path.parents[1]):
            return {}
        try:
            return formula_changes(cells, graph)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise TraceInputsChanged from exc

    def check(
        self, cells: FileSnapshot, context: FileSnapshot, graph: FileSnapshot,
        trace: TraceInputs | None,
    ) -> None:
        dest = self.stamp.path.parents[1]
        if trace is not None and self.compile.identity:
            if not valid_stops(self.compile, self.stops):
                raise TraceInputsChanged
        if self.stamp.identity is None:
            # Legacy exports can identify their JSON documents, but a staged
            # build has no proof tying the Parquet enrichment to those files.
            meta = read_stamp(dest / "meta/meta.json")
            book = self.compile.path.parents[1]
            if self.compile.identity or "stages" in meta or (
                dest.parent.name == "jobs" and cells.identity and (
                    not meta or (book / LAYOUT).exists() or (book / "raw/workbook.json").exists()
                )
            ):
                raise TraceInputsChanged
            # A ZIP proves the upload, never a markerless IR. Only a
            # direct publisher can serve a raw trace during invalidation.
            sources = legacy_sources(dest, book)
            if sources is None or sources.upload or not published_documents(dest, context, graph):
                raise TraceInputsChanged
            return
        stamp = _marker(self.stamp)
        if not owns_publication(dest, stamp):
            raise TraceInputsChanged
        if not context.published(stamp, dest) or not graph.published(stamp, dest):
            raise TraceInputsChanged
        if not self.compile.identity or stamp.get(COMPILE) != list(self.compile.identity):
            raise TraceInputsChanged
        if cells.path != self.compile.path.with_name("cells.parquet") or not cells.identity:
            raise TraceInputsChanged
        book = self.compile.path.parents[1]
        if not cells.projection(stamp, book):
            raise TraceInputsChanged
        if trace is None:
            return
        if not trace.layout.identity or stamp.get(LAYOUT) != list(trace.layout.identity):
            raise TraceInputsChanged
        raw_edges = trace.edges.path.name == "cell_edges.parquet"
        if not trace.edges.projection(stamp, book if raw_edges else dest):
            raise TraceInputsChanged
        if trace.index.identity is None and raw_edges:
            return
        if not trace.index.projection(stamp, dest):
            raise TraceInputsChanged


@dataclass(frozen=True, slots=True)
class TraceInputs:
    """Chosen trace artifacts and their cheap metadata identities."""

    publication: _Publication
    cells: FileSnapshot
    index: FileSnapshot
    edges: FileSnapshot
    presence: FileSnapshot
    layout: FileSnapshot
    context: FileSnapshot
    graph_json: FileSnapshot

    @classmethod
    def capture(cls, dest: Path, book: Path) -> TraceInputs:
        book = _input_root(dest, book)
        edges = FileSnapshot.capture(dest / "graph" / "edges.parquet")
        if edges.identity is None:
            # Legacy reports can trace using the shared raw formula edges.
            edges = FileSnapshot.capture(book / "ir" / "cell_edges.parquet")
        publication = _Publication.capture(dest, book)
        return cls(
            publication=publication,
            cells=FileSnapshot.capture(book / "ir" / "cells.parquet"),
            index=FileSnapshot.capture(dest / "graph" / "index.parquet"),
            edges=edges,
            layout=FileSnapshot.capture(book / "layout" / "layout.json"),
            presence=publication.presence(book),
            context=FileSnapshot.capture(dest / "context" / "context.json"),
            graph_json=FileSnapshot.capture(dest / "graph" / "graph.json"),
        )

    def files(self) -> tuple[FileSnapshot, ...]:
        selected = (
            self.publication.stamp, self.publication.compile, self.publication.stops,
            self.cells, self.index, self.edges, self.layout, self.context, self.graph_json,
        )
        # An unavailable optional map was not used by this walk.
        return (*selected, self.presence) if self.presence.identity else selected

    def cache_key(self) -> tuple[object, ...]:
        # Include the selected edge source even when its metadata is identical.
        # Presence can affect traces that traverse whole rows or columns.
        return (
            self.cells.identity,
            self.index.identity,
            (self.edges.path.name, self.edges.identity),
            self.presence.identity,
            self.layout.identity,
            self.context.identity,
            self.graph_json.identity,
        )

    def read_consistently[T](self, dest: Path, book: Path, read: Callable[[], T]) -> T:
        """Recheck metadata on success and when a reader fails after capture.

        The backend can report disappearing files as e.g. DuckDB IOException
        rather than FileNotFoundError. Only retry errors explained by a changed
        snapshot; a stable read error is not an artifact-publishing race.
        """
        self.publication.check(self.cells, self.context, self.graph_json, self)
        return _read_consistently(lambda: self != self.capture(dest, book), read)


@lru_cache(maxsize=128)
def may_have_stops(cells: FileSnapshot) -> bool:
    """A negative footer check keeps ordinary HEAD and 304 on the metadata path."""
    if not cells.identity:
        return False
    try:
        with open_inputs(cells):
            meta = pq.read_metadata(read_path(cells.path))
        if "unparsed" not in meta.schema.names:
            return False
        column = meta.schema.names.index("unparsed")
        for i in range(meta.num_row_groups):
            stats = meta.row_group(i).column(column).statistics
            if not stats or not stats.has_min_max or stats.max:
                return True
        return False
    except (ValueError, OSError) as exc:
        raise TraceInputsChanged from exc


@dataclass(frozen=True, slots=True)
class ObservationInputs:
    """Metadata for the observation projection and, optionally, its trace."""

    context: FileSnapshot
    graph_json: FileSnapshot
    publication: _Publication
    copy_cells: FileSnapshot
    trace: TraceInputs | None

    @classmethod
    def capture(cls, dest: Path, book: Path, *, with_trace: bool) -> ObservationInputs:
        trace = TraceInputs.capture(dest, book) if with_trace else None
        if trace is None:
            book = _input_root(dest, book)
        copy_cells = trace.cells if trace else FileSnapshot.capture(book / "ir" / "cells.parquet")
        if copy_cells.identity is None and dest != book:
            # Keep compatibility with a report whose IR is colocated with the report.
            copy_cells = FileSnapshot.capture(dest / "ir" / "cells.parquet")
        return cls(
            context=(
                trace.context if trace else FileSnapshot.capture(dest / "context" / "context.json")
            ),
            graph_json=(
                trace.graph_json if trace else FileSnapshot.capture(dest / "graph" / "graph.json")
            ),
            publication=trace.publication if trace else _Publication.capture(dest, book),
            copy_cells=copy_cells,
            trace=trace,
        )

    def files(self) -> tuple[FileSnapshot, ...]:
        if self.trace:
            return self.trace.files()
        return (
            self.publication.stamp, self.publication.compile, self.copy_cells,
            self.context, self.graph_json,
        )

    def cache_key(self) -> tuple[object, ...]:
        return (
            self.context.identity,
            self.graph_json.identity,
            self.publication.compile.identity,
            self.copy_cells.identity,
            self.trace.cache_key() if self.trace else None,
        )

    def read_consistently[T](self, dest: Path, book: Path, read: Callable[[], T]) -> T:
        self.publication.check(self.copy_cells, self.context, self.graph_json, self.trace)
        return _read_consistently(
            lambda: self != self.capture(dest, book, with_trace=self.trace is not None), read,
        )


def _read_consistently[T](changed: Callable[[], bool], read: Callable[[], T]) -> T:
    try:
        result = read()
    except InputChanged as exc:
        raise TraceInputsChanged from exc
    except Exception as exc:
        if changed():
            raise TraceInputsChanged from exc
        raise
    if changed():
        raise TraceInputsChanged
    return result


def trace_graph(
    dest_dir: Path,
    *,
    origin: str,
    direction: str = "precedents",
    depth: int = 8,
    book_dir: Path | None = None,
    range_members: int = DEFAULT_TRACE_RANGE_MEMBERS,
    require: Callable[..., None] | None = None,
) -> TraceDocument:
    """Walk precedents or dependents.

    A range node is passed through, never visited. Its members are the filled
    cells inside its bounds, row then column. ``range_members`` caps how many of
    them a precedents walk follows (0 follows all); the edge then says how many
    there are and how many were followed. A dependents walk finds the formulas
    reading a cell through every range node whose bounds contain it.
    """
    book = book_dir or dest_dir

    def walk(inputs: TraceInputs) -> TraceDocument:
        return TraceGraph(dest_dir, inputs=inputs).walk(
            origin, direction=direction, depth=depth, range_members=range_members
        )

    for _ in range(TRACE_READ_ATTEMPTS):
        inputs = TraceInputs.capture(dest_dir, book)
        if require:
            require(*inputs.files())
        try:
            return inputs.read_consistently(dest_dir, book, lambda inputs=inputs: walk(inputs))
        except TraceInputsChanged:
            continue
    raise TraceInputsChanged


class TraceGraph:
    """Prepared inputs for multiple walks within one request."""

    def __init__(
        self, dest_dir: Path, *, book_dir: Path | None = None, inputs: TraceInputs | None = None
    ) -> None:
        chosen = inputs or TraceInputs.capture(dest_dir, book_dir or dest_dir)
        if chosen.cells.identity is None:
            raise FileNotFoundError(chosen.cells.path)
        with open_inputs(chosen.cells, chosen.index, chosen.edges):
            cells = {f"{c['sheet']}!{c['addr']}": c for c in read_parquet(chosen.cells.path)}
            index = (
                {row["node_id"]: row for row in read_parquet(chosen.index.path)}
                if chosen.index.identity is not None
                else {}
            )
            edges = read_parquet(chosen.edges.path) if chosen.edges.identity is not None else []

        revised = False
        if chosen.publication.stamp.identity:
            stamp = _marker(chosen.publication.stamp)
            root = chosen.edges.path.parents[1]
            if not chosen.edges.published(stamp, root):
                reconcile_targets(edges)
                revised = True
            if chosen.index.identity and not chosen.index.published(stamp, dest_dir):
                revised = True
        changes = chosen.publication.corrections(chosen.cells, chosen.graph_json)
        self._invalid = set()
        if changes:
            # Never traverse the previous edge, in either direction. Only a
            # direct physical target can be reconstructed without recompiling.
            edges = [edge for edge in edges if edge["source"] not in changes]
            for source, change in changes.items():
                if not change or change.target not in cells:
                    self._invalid.add(source)
                    continue
                cells[source]["formula_template"] = change.template
                local = source.rsplit("!", 1)[0] == change.target.rsplit("!", 1)[0]
                edges.append({
                    "source": source, "target": change.target,
                    "kind": "ref" if local else "cross_sheet",
                })

        fwd: dict[str, list[dict]] = defaultdict(list)
        rev: dict[str, list[dict]] = defaultdict(list)
        for edge in edges:
            if edge.get("unresolved") or edge.get("dangling") or not edge.get("target"):
                continue
            src, tgt = str(edge["source"]), str(edge["target"])
            if (revised or src in changes) and edge.get("kind") in {"ref", "cross_sheet"}:
                # An editable endpoint or period is not a new source formula.
                # Derive annotations from the selected cells in both walks.
                from finance_context.graph.stage import calendar_lag

                source, target = parse_node_id(src), parse_node_id(tgt)
                if source and target:
                    edge["col_offset"] = target[1] - source[1]
                    edge["kind"] = "ref" if source[0] == target[0] else "cross_sheet"
                    a = index.get(src, {}).get("period_id")
                    b = index.get(tgt, {}).get("period_id")
                    edge["period_lag"] = calendar_lag(a, b) if a and b else "unaligned"
            fwd[src].append(edge)
            rev[tgt].append(edge)
        try:
            self._stopped = stop_nodes(chosen.publication.compile, chosen.publication.stops)
        except (OSError, ValueError) as exc:
            raise TraceInputsChanged from exc
        self._cells = cells
        self._index = index
        self._missing_index = chosen.index.identity is None
        self._fwd = fwd
        self._rev = rev
        self._range_nodes = range_nodes(rev)
        self._ranges = (
            _Ranges(self._range_nodes, index, chosen) if self._range_nodes else None
        )
        self._context_path = chosen.context

    def walk(
        self,
        origin: str,
        *,
        direction: str = "precedents",
        depth: int = 8,
        range_members: int = DEFAULT_TRACE_RANGE_MEMBERS,
    ) -> TraceDocument:
        if direction not in {"precedents", "dependents"}:
            direction = "precedents"
        depth = max(1, min(int(depth), 32))
        if self._invalid and direction == "dependents":
            # A new expression may read any origin.
            raise TraceInputsChanged
        cells = self._cells
        index = self._index
        fwd = self._fwd
        rev = self._rev
        nodes_by_id = self._range_nodes
        ranges = self._ranges

        # Пробел в начале имени листа отличает его от соседнего листа.
        address = origin.rstrip() if "!" in origin else origin.strip()
        if self._missing_index and not parse_node_id(address):
            # Labels and row keys cannot be resolved from the raw edges.
            raise TraceInputsChanged
        starts = _resolve_origin(address, index, context_path=self._context_path)
        if not starts and address in cells:
            starts = [address]
        if not starts and ranges is not None and ranges.covers(address):
            # A blank cell inside a range: what reads it is still a fair question.
            starts = [address]
        if not starts:
            return TraceDocument(
                origin=origin,
                direction=direction,  # type: ignore[arg-type]
                depth=depth,
                stopped="empty",
            )

        limit = max(0, int(range_members))
        seen: set[str] = set()
        nodes: list[TraceNode] = []
        used_edges: list[TraceEdge] = []
        queue: deque[tuple[str, int]] = deque((node, 0) for node in starts)
        stopped: str | None = None
        hit_depth = False
        while queue:
            current, level = queue.popleft()
            if current in seen:
                stopped = "cycle"
                continue
            if current in self._invalid:
                raise TraceInputsChanged
            seen.add(current)
            meta = index.get(current) or (ranges.blank_meta(current) if ranges is not None else {})
            nodes.append(_node(current, cells.get(current, {}), meta, level))
            if direction == "precedents" and meta.get("node_type") == "input" and level > 0:
                stopped = "input"
                continue
            if direction == "precedents":
                outgoing = fwd.get(current, ())
                readers: list[tuple[dict, str]] = []
            else:
                outgoing = rev.get(current, ())
                readers = ranges.readers(current, rev) if ranges is not None else []
            if level >= depth:
                if outgoing or readers:
                    hit_depth = True
                continue
            emitted: set[tuple[str, str]] = set()

            for edge in outgoing:
                range_ref = edge.get("range_ref")
                target = str(range_ref) if range_ref else str(edge["target"])
                if direction == "precedents":
                    node = nodes_by_id.get(str(edge["target"]))
                    if node is not None and ranges is not None:
                        if not ranges.has_cells(node):
                            # An expansion of a whole column with no cells had no
                            # edge to report. A bounded block always has cells.
                            continue
                        members = ranges.members(node)
                        shown = members if limit == 0 else members[:limit]
                        _emit(
                            used_edges,
                            emitted,
                            edge,
                            target,
                            members_total=len(members),
                            members_shown=len(shown),
                        )
                        for member in shown:
                            if member in seen:
                                stopped = "cycle"
                                continue
                            queue.append((member, level + 1))
                        continue
                    nxt = str(edge["target"])
                else:
                    nxt = str(edge["source"])
                _emit(used_edges, emitted, edge, target)
                if index.get(nxt, {}).get("node_type") == "empty":
                    continue
                if nxt in seen:
                    stopped = "cycle"
                    continue
                queue.append((nxt, level + 1))

            for edge, reader in readers:
                range_ref = edge.get("range_ref")
                offset, lag = ranges.offset_and_lag(reader, current)  # type: ignore[union-attr]
                _emit(
                    used_edges,
                    emitted,
                    edge,
                    str(range_ref or edge["target"]),
                    period_lag=lag,
                    col_offset=offset,
                )
                if reader in seen:
                    stopped = "cycle"
                    continue
                queue.append((reader, level + 1))

        # A later input, depth limit or cycle cannot make a visited, stopped
        # formula complete. Preserve all known nodes and their cached values.
        if any(node in self._stopped or cells.get(node, {}).get("unparsed") for node in seen):
            stopped = "unparsed"
        elif stopped is None:
            stopped = "depth" if hit_depth else ("leaf" if not used_edges else "complete")
        return TraceDocument(
            origin=origin,
            direction=direction,  # type: ignore[arg-type]
            depth=depth,
            stopped=stopped,
            nodes=nodes,
            edges=_unique_edges(used_edges),
        )


def _emit(
    used_edges: list[TraceEdge],
    emitted: set[tuple[str, str]],
    edge: dict,
    target: str,
    **extra: object,
) -> None:
    key = (str(edge["source"]), target)
    if key in emitted:
        return
    emitted.add(key)
    used_edges.append(
        TraceEdge(
            source=str(edge["source"]),
            target=target,
            kind=edge.get("kind"),
            period_lag=extra.get("period_lag", edge.get("period_lag")),  # type: ignore[arg-type]
            col_offset=extra.get("col_offset", edge.get("col_offset")),  # type: ignore[arg-type]
            members_total=extra.get("members_total"),  # type: ignore[arg-type]
            members_shown=extra.get("members_shown"),  # type: ignore[arg-type]
        )
    )


class _Ranges:
    """Range nodes of one book for a trace: members, covering nodes, blank cells."""

    def __init__(self, nodes_by_id: dict, index: dict[str, dict], inputs: TraceInputs) -> None:
        self._index = index
        self._presence = inputs.presence
        self._layout = inputs.layout
        self._owners: GraphCells | None = None
        self._present: SheetUsage | None = None
        self._grid = None
        if inputs.index.identity is not None:
            self._grid = CellGrid.from_cells(
                node_id for node_id, row in index.items() if row.get("node_type") in _FILLED
            )
        self._cover = CoverIndex(nodes_by_id.values())
        self._members: dict[str, list[str]] = {}

    def _blank_identity(self, sheet: str, row: int, col: int) -> tuple[str | None, str | None]:
        # A compact range edge has no individual index entries for its blanks.
        # Resolve them just like an expanded edge, without guessing on legacy snapshots.
        if self._layout.identity is None:
            return None, None
        if self._owners is None:
            try:
                layout = Layout.model_validate_json(self._layout.read_bytes())
            except (OSError, ValueError):
                return None, None
            self._owners = GraphCells(layout)
        return self._owners.at(sheet, row, col)

    def members(self, node) -> list[str]:
        # Raw edges suffice for direct references, not for expanding a range.
        if self._grid is None:
            raise TraceInputsChanged
        found = self._members.get(node.node_id)
        if found is None:
            found = self._grid.members(node)
            self._members[node.node_id] = found
        return found

    def covering(self, cell: str):
        parsed = parse_node_id(cell)
        if parsed is None or ":" in cell:
            return []
        sheet, col, row = parsed
        found = []
        for node in self._cover.covering(sheet, col, row):
            # A whole column or row holds only the cells that exist, as its
            # expansion did; a bounded rectangle holds its blanks too.
            if whole_axis(node.c1, node.c2, node.r1, node.r2) and not self._exists(sheet, col, row):
                continue
            found.append(node)
        return found

    def _usage(self) -> SheetUsage:
        if self._present is None:
            from finance_context.memory import load_presence, usage_from_presence

            if self._presence.identity is None:
                raise TraceInputsChanged
            with open_inputs(self._presence):
                self._present = usage_from_presence(load_presence(read_path(self._presence.path)))
        return self._present

    def has_cells(self, node) -> bool:
        if not whole_axis(node.c1, node.c2, node.r1, node.r2):
            return True
        return present_count(node, self._usage()) > 0

    def _exists(self, sheet: str, col: int, row: int) -> bool:
        spans = self._usage().rows_by_col.get(sheet, {}).get(col, ())
        return _span_has(spans, row)

    def covers(self, cell: str) -> bool:
        return bool(self.covering(cell))

    def readers(self, cell: str, rev: dict[str, list[dict]]) -> list[tuple[dict, str]]:
        found: list[tuple[dict, str]] = []
        for node in self.covering(cell):
            for edge in rev.get(node.node_id, ()):
                found.append((edge, str(edge["source"])))
        return found

    def period(self, cell: str) -> str | None:
        row = self._index.get(cell)
        if row is not None:
            return row.get("period_id")
        parsed = parse_node_id(cell)
        if parsed is None:
            return None
        return self._blank_identity(parsed[0], parsed[2], parsed[1])[1]

    def offset_and_lag(self, reader: str, cell: str) -> tuple[int | None, str]:
        """The offset and lag of the reader -> cell edge a per-formula expansion had."""
        from finance_context.graph.stage import calendar_lag

        src = parse_node_id(reader)
        tgt = parse_node_id(cell)
        offset = None if src is None or tgt is None else tgt[1] - src[1]
        src_period = self.period(reader)
        tgt_period = self.period(cell)
        if not src_period or not tgt_period:
            return offset, "unaligned"
        return offset, calendar_lag(str(src_period), str(tgt_period))

    def blank_meta(self, cell: str) -> dict:
        parsed = parse_node_id(cell)
        if parsed is None or not self.covers(cell):
            return {}
        sheet, col, row = parsed
        key, period = self._blank_identity(sheet, row, col)
        return {
            "sheet": sheet,
            "addr": cell.rsplit("!", 1)[1],
            "row_key": key,
            "period_id": period,
            "node_type": "empty",
        }


def _resolve_origin(text: str, index: dict[str, dict], *, context_path: FileSnapshot) -> list[str]:
    if not text:
        return []
    if text in index:
        return [text]
    if "|" in text:
        return sorted(nid for nid, row in index.items() if row.get("row_key") == text)
    keys = _row_keys_for_label(context_path, text)
    if not keys:
        return []
    return sorted(nid for nid, row in index.items() if row.get("row_key") in keys)


def _row_keys_for_label(path: FileSnapshot, needle: str) -> set[str]:
    """Row keys whose own label contains needle. A bad context file matches nothing."""
    try:
        loaded = json.loads(path.read_bytes())
    except (OSError, UnicodeError, json.JSONDecodeError):
        return set()
    if not isinstance(loaded, dict):
        return set()
    blocks = loaded.get("blocks")
    if not isinstance(blocks, list):
        return set()
    keys: set[str] = set()
    for block in blocks:
        if not isinstance(block, dict):
            continue
        rows = block.get("rows")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            label = row.get("label")
            key = row.get("row_key")
            if not isinstance(label, str) or not isinstance(key, str) or not key:
                continue
            if own_label_contains(label, needle):
                keys.add(key)
    return keys


def _node(node_id: str, cell: dict, meta: dict, depth: int) -> TraceNode:
    sheet = meta.get("sheet") or cell.get("sheet")
    addr = meta.get("addr") or cell.get("addr")
    cached = cell.get("cached_value")
    return TraceNode(
        node_id=node_id,
        sheet=None if sheet is None else str(sheet),
        addr=None if addr is None else str(addr),
        row_key=meta.get("row_key"),
        period_id=meta.get("period_id"),
        node_type=meta.get("node_type"),
        formula=cell.get("formula_raw"),
        formula_template=cell.get("formula_template"),
        cached_value=None if cached is None else str(cached),
        depth=depth,
    )


def _unique_edges(edges: list[TraceEdge]) -> list[TraceEdge]:
    seen: set[tuple[str, str]] = set()
    out: list[TraceEdge] = []
    for edge in edges:
        key = (edge.source, edge.target)
        if key in seen:
            continue
        seen.add(key)
        out.append(edge)
    return out
