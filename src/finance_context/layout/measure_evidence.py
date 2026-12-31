"""Evidence for one explicitly delimited table. No owner choice or conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from finance_context.excel.a1 import format_addr, in_grid, parse_addr
from finance_context.layout.cell_index import (
    AxisSlot,
    Candidate,
    Location,
    PhysicalCellIndex,
    Position,
)
from finance_context.layout.measure_evidence_units import (
    VERSION,
    Caption,
    Unit,
    caption,
    exclusion,
    field_name,
    numeric_format,
)


@dataclass(frozen=True, slots=True)
class Scope:
    """B06 handoff. Only shared regions explicitly certified for this block apply."""

    sheet: str
    values: str
    headings: str
    shared: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Source:
    location: Location
    text: str
    role: str
    region: str
    path: tuple[Location, ...] = ()
    reading: Caption | None = None
    divisor: int | None = None
    version: str = VERSION


@dataclass(frozen=True, slots=True)
class Limit:
    location: Location
    reason: str


@dataclass(frozen=True, slots=True)
class Fact[T]:
    status: Literal["confirmed", "unknown", "conflict", "not_applicable"]
    value: T | None
    sources: tuple[Source, ...]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class MeasureEvidence:
    scope: Scope
    location: Location
    kind: str
    cached_value: str | None
    cache_type: str | None
    formula_raw: str | None
    number_format: str | None
    block_id: str | None
    label: Location | None
    axis: AxisSlot | None
    sources: tuple[Source, ...]
    limits: tuple[Limit, ...]
    unit: Fact[Unit]
    storage_scale: Fact[int]
    display_divisor: Fact[int]
    version: str = VERSION


@dataclass(frozen=True, slots=True)
class _Box:
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def parse(cls, ref: str) -> _Box:
        start, sep, end = ref.partition(":")
        left, top = parse_addr(start)
        right, bottom = parse_addr(end if sep else start)
        if not (in_grid(left, top) and in_grid(right, bottom) and left <= right and top <= bottom):
            raise ValueError(ref)
        return cls(left, top, right, bottom)

    def contains(self, other: _Box) -> bool:
        return (self.left <= other.left <= other.right <= self.right
                and self.top <= other.top <= other.bottom <= self.bottom)

    def ref(self) -> str:
        return f"{format_addr(self.left, self.top)}:{format_addr(self.right, self.bottom)}"


def _blank(pos: Position) -> bool:
    if pos.kind == "empty":
        return pos.cache_type is None and pos.formula_raw is None
    return pos.cached_value == "" and pos.cache_type in {"str", "inlineStr", "s"}


def _text(pos: Position) -> str:
    return (pos.cached_value or "") if pos.kind == "text" else ""


def _extent(loc: Location) -> _Box:
    return _Box.parse(loc.merge) if loc.merge else _Box(loc.col, loc.row, loc.col, loc.row)


def _quote_between_label_and_rate(row: list[Position], span: _Box) -> bool:
    # In a quote the rate follows the far edge, even if the token spans
    # several columns of the table below. It must be on the same row.
    left = span.left - row[0].location.col - 1
    right = span.right - row[0].location.col + 1
    return (
        left >= 0 and right < len(row)
        and exclusion(_text(row[left])) == "quote"
        and row[right].kind in {"number", "zero"} and not row[right].axes
    )


def _fact[T](proof: list[tuple[T, Source]], missing: str) -> Fact[T]:
    if not proof:
        return Fact("unknown", None, (), missing)
    refs = tuple(dict.fromkeys(s for _, s in proof))
    first = proof[0][0]
    if any(value != first for value, _ in proof):
        return Fact("conflict", None, refs, "incompatible_declarations")
    return Fact("confirmed", first, refs)


_PRIORITY = {"shared": 0, "local": 1, "group": 2, "column": 2, "field": 3}


def _properties(target: Position, sources: tuple[Source, ...], limits: tuple[Limit, ...]):
    if target.kind not in {"zero", "number"}:
        status = "unknown" if target.kind in {"unread", "uncached_formula"} else "not_applicable"
        absent = Fact(status, None, (), target.kind)
        return absent, absent, absent

    formats = [s for s in sources if s.role == "format"]
    display = _fact([(s.divisor, s) for s in formats if s.divisor], "no_active_numeric_mask")
    if limits:
        uncertain = Fact("unknown", None, (), limits[0].reason)
        return uncertain, uncertain, display
    # Do not inherit the scale of an overridden heading, even for the same code.
    declared = [s for s in sources if s.role in _PRIORITY]
    rank = max((_PRIORITY[s.role] for s in declared), default=-1)
    local = [s for s in declared if _PRIORITY[s.role] == rank]
    unit = _fact([(s.reading.unit, s) for s in local + formats if s.reading],
                 "no_scoped_declaration")
    if unit.status != "confirmed":
        return unit, Fact("unknown", None, (), "unit_" + unit.status), display
    # A displayed magnitude could explain the caption. Only explicit storage
    # wording can establish an independent multiplier in that case.
    scales = [(s.reading.scale, s) for s in local if s.reading and s.reading.scale
              and (s.reading.explicit_storage or display.value == 1 or not target.number_format)]
    return unit, _fact(scales, "storage_not_explicit"), display


@dataclass(slots=True)
class _Column:
    col: int
    label_col: int | None
    sources: list[Source] = field(default_factory=list)
    limits: list[Limit] = field(default_factory=list)


class MeasureArea:
    """Read the supplied header bands once. Inspect body cells only on demand."""

    def __init__(self, index: PhysicalCellIndex, scope: Scope):
        self._index = index
        self.scope = scope
        self._body = _Box.parse(scope.values)
        self._header = _Box.parse(scope.headings)
        body, head = self._body, self._header
        if not (head.bottom < body.top and head.left <= body.left and body.right <= head.right):
            raise ValueError("Local headings must precede and cover the value columns")
        self._rows = self._read(head)
        self._fields = [p for p in self._rows[-1] if p.location.col < body.left
                        and field_name(_text(p))]
        self._columns: dict[tuple[int, int | None], _Column] = {}
        self._shared = []
        for ref in sorted(set(scope.shared)):
            box = _Box.parse(ref)
            if box.bottom >= head.top:
                raise ValueError("Shared headings must precede this table")
            self._shared.append((box, self._read(box)))

    def _get(self, col: int, row: int) -> Position:
        pos = self._index.at(format_addr(col, row))
        if pos.location.sheet != self.scope.sheet:
            raise ValueError("Wrong sheet for measure scope")
        return pos

    def _read(self, box: _Box) -> list[list[Position]]:
        return [[self._get(c, r) for c in range(box.left, box.right + 1)]
                for r in range(box.top, box.bottom + 1)]

    def at(self, addr: str) -> tuple[MeasureEvidence, ...]:
        """Keep each physical link separate, including a slot with no owner."""
        col, row = parse_addr(addr)
        if not self._body.contains(_Box(col, row, col, row)):
            raise ValueError("Outside value region")
        target = self._get(col, row)
        return tuple(self._link(target, owner) for owner in target.owners or (None,))

    def _column(self, col: int, label_col: int | None) -> _Column:
        key = col, label_col
        if key not in self._columns:
            out = _Column(col, label_col)
            # Check the claimed boundary against B05. A band containing two
            # physical rulers cannot stand in for a local header.
            cells = [row[col - self._header.left] for row in self._rows]
            rulers = [p for p in cells if p.axes]
            if len(rulers) > 1:
                out.limits.append(Limit(rulers[0].location, "multiple_local_headers"))
            if self._header.bottom + 1 != self._body.top:
                out.limits.append(Limit(cells[-1].location, "disconnected_header"))
            for box, rows in self._shared:
                for row in rows:
                    self._headings(out, row, box, shared=True)
            for row in self._rows:
                self._headings(out, row, self._header, shared=False)
            self._columns[key] = out
        return self._columns[key]

    def _link(self, target: Position, owner: Candidate | None) -> MeasureEvidence:
        loc = target.location
        column = self._column(loc.col, owner.label.col if owner else None)
        sources = column.sources.copy()
        limits = column.limits.copy()
        if target.kind in {"unread", "uncached_formula"}:
            limits.append(Limit(loc, target.kind))
        if owner and owner.axis and not self._header.contains(_extent(owner.axis.header)):
            limits.append(Limit(owner.axis.header, "axis_outside_scope"))
        if owner:
            label = owner.label
            if (self._header.left <= label.col < self._body.left
                    and self._body.top <= label.row <= self._body.bottom):
                pos = self._get(label.col, label.row)
                if pos.kind in {"unread", "uncached_formula", "error"}:
                    limits.append(Limit(label, "label_" + pos.kind))
                elif role := exclusion(_text(pos)):
                    sources.append(Source(label, _text(pos), role, loc.addr))
                    limits.append(Limit(label, "label_" + role))
        for pos in self._fields:
            self._field(loc, owner, pos, sources, limits)

        if target.kind in {"number", "zero"} and target.number_format:
            unit, divisor = numeric_format(target.number_format, target.cached_value)
            sources.append(Source(loc, target.number_format, "format", loc.addr,
                                  reading=Caption(unit) if unit else None, divisor=divisor))
        facts = tuple(sources)
        gaps = tuple(dict.fromkeys(limits))
        return MeasureEvidence(
            self.scope, loc, target.kind, target.cached_value, target.cache_type,
            target.formula_raw, target.number_format, owner.block_id if owner else None,
            owner.label if owner else None, owner.axis if owner else None, facts, gaps,
            *_properties(target, facts, gaps),
        )

    def _headings(self, out: _Column, row: list[Position], box: _Box, *, shared: bool):
        body = self._body
        # The anchor of a merged quote is not a second declaration. Its covered
        # cells also cannot obscure a declaration above that row.
        contextual = next((role for p in row if (role := exclusion(_text(p)))), None)
        has_amount = any(p.kind in {"number", "zero"} and not p.axes for p in row)
        isolated = sum(not _blank(p) for p in row) == 1
        for pos in row:
            loc = pos.location
            span = _extent(loc)
            over = span.left <= out.col <= span.right
            before = span.right < body.left
            # Even a named, shared banner cannot escape its merged group.
            group = loc.merge and span.left <= body.right and not before
            if group and not over:
                continue
            if not (shared or over or before):
                continue
            if not box.contains(span):
                out.limits.append(Limit(loc, "partial_merge"))
                continue
            if pos.kind in {"unread", "uncached_formula", "error"}:
                out.limits.append(Limit(loc, pos.kind))
                continue
            text = _text(pos)
            if not text or (loc.row, loc.col) != (span.top, span.left):
                continue
            if field_name(text) and not shared and loc.row == box.bottom and before:
                continue
            region = self.scope.values
            if over and (not shared or group):
                region = _Box(max(span.left, body.left), body.top,
                              min(span.right, body.right), body.bottom).ref()
            ignored = exclusion(text)
            reading, declared = caption(text)
            if _quote_between_label_and_rate(row, span):
                ignored = "quote"
            elif not ignored and loc.row != self._header.bottom and not declared:
                if before or not loc.merge:
                    ignored = contextual
                if has_amount and not loc.merge:
                    ignored = ignored or "quote"
            if ignored:
                out.sources.append(Source(loc, text, ignored, region))
                continue
            if shared:
                role = "shared"
            elif over:
                role = "group" if loc.merge else "column"
            else:
                role = "local"
            # A bare code at the side is only a corner of this header. A report
            # banner needs either a named field or a span over the value area.
            if shared and not (declared or (loc.merge and over)):
                role = "mention"
            if before and not shared and not declared:
                # A standalone local caption belongs at the label corner or
                # immediately above it, never at another table's corner.
                corner = out.label_col is not None and span.left <= out.label_col <= span.right
                if not corner or not (loc.row == box.bottom or
                                      (isolated and span.bottom == box.bottom - 1)):
                    role = "mention"
            if not reading:
                if declared:
                    out.limits.append(Limit(loc, "unsupported_declaration"))
                role = "mention"
            out.sources.append(Source(loc, text, role, region,
                                      reading=reading if role != "mention" else None))

    def _field(self, target: Location, owner: Candidate | None, header: Position,
               sources: list[Source], limits: list[Limit]):
        col = header.location.col
        label = owner.label.col if owner else self._body.left
        # Prove the path on the field-name row. A merge in the data row
        # cannot certify the cells above it.
        stop = min(max(label, col), self._body.left)
        row = self._rows[-1]
        first = col - self._header.left
        path = row[first:stop - self._header.left + 1]
        for p in path[1:-1]:
            if not _blank(p) or p.location.merge:
                limits.append(Limit(p.location, "unit_path_" + p.kind))
                return
        pos = self._get(col, target.row)
        if _blank(pos) and not pos.location.merge:
            return
        span = _extent(pos.location)
        if (span.left != col or span.right >= self._body.left or span.top < self._body.top
                or span.bottom > self._body.bottom):
            limits.append(Limit(pos.location, "field_outside_scope"))
            return
        if span.top != target.row:
            pos = self._get(col, span.top)
        text = _text(pos)
        reading, _ = caption(text)
        role = exclusion(text) or "field"
        if not reading:
            limits.append(Limit(pos.location, "field_" + (pos.kind if role == "field" else role)))
        region = _Box(self._body.left, span.top, self._body.right, span.bottom).ref()
        sources.append(Source(pos.location, text, role, region,
                              tuple(p.location for p in path), reading))
