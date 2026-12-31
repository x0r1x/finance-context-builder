"""Scoped physical evidence from supplied or proposed bands. No owner choice or conversion."""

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
    note_field,
    numeric_format,
)


@dataclass(frozen=True, slots=True)
class Scope:
    """B06 handoff. Only shared regions explicitly certified for this block apply."""

    sheet: str
    values: str
    headings: str
    shared: tuple[str, ...] = ()
    transposed: bool = False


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
    # The physical header is useful even when Layout omitted a slot.
    # It is not a reconstructed period or owner.
    header: Location | None = None
    header_text: str | None = None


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

    def oriented(self, transposed: bool) -> _Box:
        if transposed:
            return _Box(self.top, self.left, self.bottom, self.right)
        return self

    def ref(self) -> str:
        return f"{format_addr(self.left, self.top)}:{format_addr(self.right, self.bottom)}"


def _year(pos: Position) -> bool:
    value = pos.cached_value or ""
    return (pos.kind == "number" and len(value) == 4 and value.isdecimal()
            and 1900 <= int(value) <= 9999)


def _blank(pos: Position) -> bool:
    if pos.kind == "empty":
        return pos.cache_type is None and pos.formula_raw is None
    return pos.cached_value == "" and pos.cache_type in {"str", "inlineStr", "s"}


def _text(pos: Position) -> str:
    return (pos.cached_value or "") if pos.kind == "text" else ""


def _extent(loc: Location) -> _Box:
    return _Box.parse(loc.merge) if loc.merge else _Box(loc.col, loc.row, loc.col, loc.row)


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
        self._body = self._box(scope.values)
        self._header = self._box(scope.headings)
        body, head = self._body, self._header
        if not (head.bottom < body.top and head.left <= body.left and body.right <= head.right):
            raise ValueError("Local headings must precede and cover the value columns")
        self._rows = self._read(head)
        # A supplied rectangle can also be wider than a single stub. An
        # earlier annual band wholly to the side cannot license local sources.
        width = body.left - head.left
        boundary = max((i + 1 for row in self._rows[:-1] for i in range(1, width)
                        if _year(row[i - 1]) and _year(row[i])
                        and not _year(row[width])), default=0)
        if boundary:
            self._header = _Box(head.left + boundary, head.top, head.right, head.bottom)
            self._rows = [row[boundary:] for row in self._rows]
        self._fields = [p for p in self._rows[-1] if self._span(p.location).left < body.left
                        and field_name(_text(p))]
        self._columns: dict[tuple[int, int | None], _Column] = {}
        self._breaks: dict[int, tuple[int, Limit] | None] = {}
        self._shared = []
        for ref in sorted(set(scope.shared)):
            box = self._box(ref)
            if box.bottom >= head.top:
                raise ValueError("Shared headings must precede this table")
            self._shared.append((box, self._read(box)))

    def _box(self, ref: str) -> _Box:
        return _Box.parse(ref).oriented(self.scope.transposed)

    def _span(self, loc: Location) -> _Box:
        return _extent(loc).oriented(self.scope.transposed)

    def _coords(self, loc: Location) -> tuple[int, int]:
        return (loc.row, loc.col) if self.scope.transposed else (loc.col, loc.row)

    def _region(self, box: _Box) -> str:
        return box.oriented(self.scope.transposed).ref()

    def _get(self, col: int, row: int) -> Position:
        if self.scope.transposed:
            col, row = row, col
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
        if self.scope.transposed:
            col, row = row, col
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
            if not any(s.role in _PRIORITY for s in out.sources):
                # Locate an empty part of an otherwise declared band. A gap
                # in one series does not erase evidence for another series.
                for line, cell in zip(self._rows, cells, strict=True):
                    if not cell.location.merge and _blank(cell) and any(
                        p.location.merge and self._span(p.location).right >= self._body.left
                        and caption(_text(p))[0] for p in line
                    ):
                        out.limits.append(Limit(cell.location, "missing_group_caption"))
            self._columns[key] = out
        return self._columns[key]

    def _link(self, target: Position, owner: Candidate | None) -> MeasureEvidence:
        loc = target.location
        col, row = self._coords(loc)
        column = self._column(col, self._coords(owner.label)[0] if owner else None)
        sources = column.sources.copy()
        limits = column.limits.copy()
        if target.kind in {"unread", "uncached_formula"}:
            limits.append(Limit(loc, target.kind))
        if owner and owner.axis and not self._header.contains(self._span(owner.axis.header)):
            limits.append(Limit(owner.axis.header, "axis_outside_scope"))
        if owner:
            label = owner.label
            label_col, label_row = self._coords(label)
            if (self._header.left <= label_col < self._body.left
                    and self._body.top <= label_row <= self._body.bottom):
                pos = self._get(label_col, label_row)
                if pos.kind in {"unread", "uncached_formula", "error"}:
                    limits.append(Limit(label, "label_" + pos.kind))
                elif role := exclusion(_text(pos)):
                    sources.append(Source(label, _text(pos), role, loc.addr))
                    limits.append(Limit(label, "label_" + role))
            else:
                limits.append(Limit(label, "label_outside_scope"))
        if boundary := self._row_boundary(row, col):
            limits.append(boundary)
        for pos in self._fields:
            self._field(loc, owner, pos, sources, limits)
        # A self-contained matrix can be described by its exact full-width
        # title. Other merged declarations require a physical line candidate.
        if not owner and any(
            s.role == "field" or (s.role in _PRIORITY and s.location.merge
                                  and not self._matrix_title(s)) for s in sources
        ):
            limits.append(Limit(loc, "missing_owner"))

        if target.kind in {"number", "zero"} and target.number_format:
            unit, divisor = numeric_format(target.number_format, target.cached_value)
            sources.append(Source(loc, target.number_format, "format", loc.addr,
                                  reading=Caption(unit) if unit else None, divisor=divisor))
        header = self._rows[-1][col - self._header.left]
        facts = tuple(sources)
        gaps = tuple(dict.fromkeys(limits))
        return MeasureEvidence(
            self.scope, loc, target.kind, target.cached_value, target.cache_type,
            target.formula_raw, target.number_format, owner.block_id if owner else None,
            owner.label if owner else None, owner.axis if owner else None, facts, gaps,
            *_properties(target, facts, gaps),
            header=header.location, header_text=header.cached_value,
        )

    def _matrix_title(self, source: Source) -> bool:
        span = self._span(source.location)
        body = self._body
        return (self._header.left == body.left == span.left
                and body.right == span.right and span.bottom + 1 == body.top
                and self._header.top == span.top)

    def _row_boundary(self, row: int, col: int) -> Limit | None:
        # A label inside a proposed value run can start a different table.
        # Cache the first break rather than rescanning prefixes for each amount.
        if row not in self._breaks:
            self._breaks[row] = None
            for i in range(self._body.left, self._body.right + 1):
                p = self._get(i, row)
                if p.kind == "unread" or (p.kind == "text" and not _blank(p)):
                    self._breaks[row] = (i, Limit(p.location, "body_" + p.kind))
                    break
        boundary = self._breaks[row]
        return boundary[1] if boundary and boundary[0] < col else None

    def _headings(self, out: _Column, row: list[Position], box: _Box, *, shared: bool):
        body = self._body
        # The anchor of a merged quote is not a second declaration. Its covered
        # cells also cannot obscure a declaration above that row.
        has_amount = any(p.kind in {"number", "zero"} and not p.axes for p in row)
        isolated = sum(not _blank(p) for p in row) == 1
        for pos in row:
            loc = pos.location
            span = self._span(loc)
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
            if not text or self._coords(loc) != (span.left, span.top):
                continue
            if field_name(text) and not shared and span.top == box.bottom and before:
                continue
            region = self.scope.values
            if over and (not shared or group):
                region = self._region(_Box(max(span.left, body.left), body.top,
                                          min(span.right, body.right), body.bottom))
            ignored = exclusion(text)
            reading, declared = caption(text)
            if not ignored and reading:
                ignored = self._context(out, row, box, span, declared)
            if not ignored and span.top != self._header.bottom and not declared:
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
            path = ()
            if before and not shared and not declared:
                # Only the label corner can support a bare side code. A gap
                # above it must be physically blank all the way to the ruler.
                corner = out.label_col is not None and span.left <= out.label_col <= span.right
                if not corner or (span.top != box.bottom and not isolated):
                    role = "mention"
                elif reading and span.top < box.bottom:
                    path = self._path(out, span, corner=True)
            if not reading:
                if declared:
                    out.limits.append(Limit(loc, "unsupported_declaration"))
                role = "mention"
            if reading and over and role in {"group", "column"}:
                path = self._path(out, span)
            out.sources.append(Source(loc, text, role, region, path,
                                      reading=reading if role != "mention" else None))

    def _edge(self, row: list[Position], box: _Box, col: int) -> Position | None:
        """A covered cell has no text of its own. Consult its physical anchor."""
        if box.left <= col <= box.right:
            pos = row[col - box.left]
        else:
            # A quote can end beyond the last calendar slot. Check only
            # the immediate physical neighbour, never import its unit.
            _, n = self._coords(row[0].location)
            if not (in_grid(n, col) if self.scope.transposed else in_grid(col, n)):
                return None
            pos = self._get(col, n)
        if not pos.location.merge:
            return pos
        band = self._span(pos.location)
        return self._get(band.left, band.top)

    def _separate_series(self, edge: Position, span: _Box) -> bool:
        # With repeated calendars the next group's unread title cannot be
        # required to prove this one. Compare the underlying slots, not codes.
        if not edge.location.merge:
            return False
        other = self._span(edge.location)
        body = self._body
        a, b = sorted((span, other), key=lambda s: s.left)
        if not body.left <= a.right < b.left <= body.right:
            return False

        def years(region: _Box):
            return [self._rows[-1][c - self._header.left]
                    for c in range(max(region.left, body.left), min(region.right, body.right) + 1)]

        first, second = years(a), years(b)
        return (len(first) == len(second) >= 2
                and all(_year(x) and _year(y) and x.cached_value == y.cached_value
                        for x, y in zip(first, second, strict=True)))

    def _context(self, out: _Column, row: list[Position], box: _Box,
                 span: _Box, declared: bool) -> str | None:
        left = self._edge(row, box, span.left - 1)
        right = self._edge(row, box, span.right + 1)
        for marker, operand in ((left, right), (right, left)):
            if not marker:
                continue
            text = _text(marker)
            role = exclusion(text)
            if not role or (marker is right and role != "quote"):
                continue
            if "," in text and caption(text.rsplit(",", 1)[1])[0]:
                # A self-contained note or rejected title qualifies only itself.
                continue
            if role == "note" and span.top == box.bottom and marker.axes:
                continue
            if role == "quote" and operand and operand.kind in {"unread", "uncached_formula"}:
                out.limits.append(Limit(operand.location, "quote_" + operand.kind))
            return role
        if box == self._header and span.top > box.top:
            above = self._rows[span.top - box.top - 1][span.left - box.left]
            if not above.location.merge and note_field(_text(above)):
                return "note"
        if declared:
            return None
        for edge, opposite in ((left, right), (right, left)):
            if not edge:
                continue
            if edge.kind in {"unread", "uncached_formula", "error"}:
                if self._separate_series(edge, span):
                    continue
                # A proven pair of local groups needs no empty padding
                # beyond the scope. An in-band gap still needs its own proof.
                if (edge.kind == "unread" and not edge.location.merge
                        and not box.contains(self._span(edge.location))
                        and opposite and self._separate_series(opposite, span)):
                    continue
                out.limits.append(Limit(edge.location, "context_" + edge.kind))
            if edge.kind in {"number", "zero"} and not edge.axes and not _year(edge):
                return "quote"
        return None

    def _path(self, out: _Column, span: _Box, *, corner: bool = False) -> tuple[Location, ...]:
        path = []
        col = out.label_col if corner else out.col
        stop = self._header.bottom if corner else self._header.bottom + 1
        for n in range(span.bottom + 1, stop):
            pos = self._rows[n - self._header.top][col - self._header.left]
            path.append(pos.location)
            if pos.location.merge:
                band = self._span(pos.location)
                if not self._header.contains(band):
                    continue  # partial_merge already recorded
                anchor = self._rows[band.top - self._header.top][band.left - self._header.left]
                if anchor.location != pos.location:
                    path.append(anchor.location)
                pos = anchor
            # Physical rulers are destinations, not intervening observations.
            ruler = _year(pos) or (pos.axes and pos.kind in {"date", "number"})
            if _blank(pos) or (not corner and ruler):
                continue
            out.limits.append(Limit(pos.location, "header_path_" + pos.kind))
        return tuple(path)

    def _field(self, target: Location, owner: Candidate | None, header: Position,
               sources: list[Source], limits: list[Limit]):
        col, _ = self._coords(header.location)
        _, target_row = self._coords(target)
        label = self._coords(owner.label)[0] if owner else self._body.left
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
        pos = self._get(col, target_row)
        if _blank(pos) and not pos.location.merge:
            return
        span = self._span(pos.location)
        if (span.left != col or span.right >= self._body.left or span.top < self._body.top
                or span.bottom > self._body.bottom):
            limits.append(Limit(pos.location, "field_outside_scope"))
            return
        if span.top != target_row:
            pos = self._get(col, span.top)
        text = _text(pos)
        reading, _ = caption(text)
        role = exclusion(text) or "field"
        if not reading:
            limits.append(Limit(pos.location, "field_" + (pos.kind if role == "field" else role)))
        region = self._region(_Box(self._body.left, span.top, self._body.right, span.bottom))
        sources.append(Source(pos.location, text, role, region,
                              tuple(p.location for p in path), reading))


class MeasureWindow:
    """Propose annual bands within a finite physical window, without selecting a link.

    A window certifies neither a table nor a complete read. Keep every position
    even when there is no usable ruler. This is a narrow fallback for the B06
    handoff, not a reconstruction of periods or owners.
    """

    def __init__(self, index: PhysicalCellIndex, sheet: str, window: str):
        self.sheet = sheet
        self.window = window
        box = _Box.parse(window)
        rows = [[index.at(format_addr(c, r)) for c in range(box.left, box.right + 1)]
                for r in range(box.top, box.bottom + 1)]
        if rows[0][0].location.sheet != sheet:
            raise ValueError("Wrong sheet for measure window")
        self.positions = {p.location.addr: p for row in rows for p in row}
        gaps = [Limit(p.location, "unread") for p in self.positions.values()
                if p.kind == "unread"]
        self.areas = tuple(
            MeasureArea(index, scope)
            for transposed in (False, True)
            for scope in self._proposals(
                box.oriented(transposed), list(zip(*rows, strict=True)) if transposed else rows,
                transposed,
            )
        )
        if not self.areas:
            gaps.append(Limit(rows[0][0].location, "no_annual_band"))
        self.limits = tuple(gaps)

    def _proposals(self, box: _Box, rows, transposed: bool):
        # Keep repeated runs together, including hidden physical slots. A
        # separate text column on the ruler starts a new stub.
        previous_end = {}
        for n, row in enumerate(rows[:-1]):
            i = stub = 0
            while i < len(row):
                if not _year(row[i]):
                    i += 1
                    continue
                start = i
                while i < len(row) and _year(row[i]):
                    i += 1
                if i - start < 2:
                    continue
                top = max(previous_end.get(c, 0) for c in range(start, i))
                end = n + 1
                while end < len(rows):
                    line = rows[end][start:i]
                    if all(_blank(p) for p in line) or all(_year(p) for p in line):
                        break
                    end += 1
                if end == n + 1:
                    continue
                left, right = box.left + start, box.left + i - 1
                # A previous ruler to the side is not the stub of this one.
                # Stop at a physical gutter even if the other calendar was
                # cropped. Include the full extent of local merged captions.
                local = start
                while local > stub:
                    c = local - 1
                    if previous_end.get(c, 0) > top:
                        break
                    if all(_blank(rows[k][c]) and not rows[k][c].location.merge
                           for k in range(top, end)):
                        break
                    local = c
                head = _Box(box.left + local, box.top + top, right, box.top + n)
                body = _Box(left, box.top + n + 1, right, box.top + end - 1)
                yield Scope(self.sheet, body.oriented(transposed).ref(),
                            head.oriented(transposed).ref(), transposed=transposed)
                stub = i
                for c in range(start, i):
                    previous_end[c] = end

    def at(self, addr: str) -> tuple[MeasureEvidence, ...]:
        if addr not in self.positions:
            raise ValueError("Outside physical window")
        point = _Box.parse(addr)
        return tuple(item for area in self.areas
                     if _Box.parse(area.scope.values).contains(point)
                     for item in area.at(addr))
