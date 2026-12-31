"""Physical roles for a bounded B05 window. Independent of publication and ownership.

Call scan_block_roles(index, area, context=...) on a freshly built index. Include
the local heading bands in context when the area only contains values. Context
never certifies a read. Only Position.kind does. B05 pointers to physical cells
(labels, axis headers, units and merge anchors) may lie outside the window.

Cells keep all B05 candidates. An amount is a possible numeric observation,
not a selected owner or a converted value. Evidence describes the syntax and
extent of a caption. Only a later measure stage can validate its meaning.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from finance_context.excel.a1 import format_addr, in_grid, parse_addr
from finance_context.layout.block_roles_text import field, named, text_role
from finance_context.layout.cell_index import (
    AxisSlot,
    Candidate,
    Location,
    PhysicalCellIndex,
    Position,
)

_DECLARATIONS = {"declaration", "compound"}
_COMMENTARY = {"note", "negation", "quote"}
_LABELS = {"text", "compound", "mention"}
_FIELDS = {"note", "index", "unit", "label"}
type _Key = tuple[str, int, bool]


@dataclass(frozen=True, slots=True)
class Evidence:
    position: Position
    role: str
    scope: Literal["report", "block", "group", "column", "row"]
    limitation: str | None = None


@dataclass(frozen=True, slots=True)
class RoleCandidate:
    """One interpretation per B05 candidate. The label path ends at the row/series label."""

    source: Candidate
    role: str
    row_role: str
    expected: bool
    labels: tuple[Position, ...]
    evidence: tuple[Evidence, ...]
    reasons: tuple[str, ...]

    @property
    def declarations(self) -> tuple[Evidence, ...]:
        """All supported alternatives, including conflicts. Never choose between them."""
        if self.row_role != "data":
            return ()
        return tuple(e for e in self.evidence if e.role in _DECLARATIONS and not e.limitation)


@dataclass(frozen=True, slots=True)
class CellRole:
    position: Position
    role: str
    candidates: tuple[RoleCandidate, ...]
    headers: tuple[Position, ...]

    @property
    def reasons(self) -> tuple[str, ...]:
        limits = [reason for c in self.candidates for reason in c.reasons]
        if len(self.candidates) > 1:
            limits.append("multiple_candidates")
        if self.headers and not any(c.source.axis for c in self.candidates):
            limits.append("no_axis_candidate")
        if self.position.kind == "unread":
            limits.append("unread_position")
        return tuple(dict.fromkeys(limits))

    @property
    def expected(self) -> bool:
        return any(c.expected for c in self.candidates) or bool(self.headers)


@dataclass(frozen=True, slots=True)
class BlockSpan:
    """Only slots with a B05 axis. Shared calendars retain their local headers."""

    axis_id: str
    vertical: bool
    headers: tuple[Location, ...]
    slots: tuple[Location, ...]
    block_ids: tuple[str, ...]

    @property
    def bounds(self) -> str:
        """Envelope of the ruler and its expected positions, excluding shared stubs."""
        cells = self.headers + self.slots
        start = format_addr(min(p.col for p in cells), min(p.row for p in cells))
        end = format_addr(max(p.col for p in cells), max(p.row for p in cells))
        return f"{start}:{end}"


@dataclass(frozen=True, slots=True)
class _Area:
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def parse(cls, ref: str) -> _Area:
        start, sep, end = ref.partition(":")
        left, top = parse_addr(start)
        right, bottom = parse_addr(end if sep else start)
        if not (in_grid(left, top) and in_grid(right, bottom) and left <= right and top <= bottom):
            raise ValueError(ref)
        return cls(left, top, right, bottom)

    def contains(self, row: int, col: int) -> bool:
        return self.top <= row <= self.bottom and self.left <= col <= self.right

    def coordinates(self):
        for row in range(self.top, self.bottom + 1):
            for col in range(self.left, self.right + 1):
                yield row, col


@dataclass(frozen=True, slots=True)
class BlockRoles:
    cells: tuple[CellRole, ...]
    blocks: tuple[BlockSpan, ...]
    unread: tuple[Location, ...]
    _area: _Area

    @property
    def complete(self) -> bool:
        """Physical coverage of the requested area, independent of evidence sufficiency."""
        return not self.unread

    @property
    def expected_slots(self) -> tuple[CellRole, ...]:
        """Include physical fields even when the detected axis omits that column."""
        return tuple(c for c in self.cells if c.expected)

    def at(self, addr: str) -> CellRole:
        col, row = parse_addr(addr)
        a = self._area
        if not a.contains(row, col):
            raise KeyError(addr)
        return self.cells[(row - a.top) * (a.right - a.left + 1) + col - a.left]


def _vertical(loc: Location, owner: Candidate) -> bool:
    return bool(
        owner.axis
        and owner.axis.header.row == loc.row
        and owner.axis.header.col != loc.col
        and owner.label.col == loc.col
        and owner.label.row != loc.row
    )


def _key(axis: AxisSlot, vertical: bool) -> _Key:
    return axis.axis_id, axis.header.col if vertical else axis.header.row, vertical


class _Window:
    def __init__(self, index: PhysicalCellIndex, context: _Area):
        self.index = index
        self.context = context
        self.positions = {}
        self.kinds = {}
        self.headers = defaultdict(dict)
        self.first = {}
        self.header_rows = defaultdict(set)
        self.label_sites = set()
        self.stops = defaultdict(set)
        self.paths = {}
        self.banners = {}
        self.vertical = set()
        self.headings = set()
        body = defaultdict(set)
        for row, col in context.coordinates():
            pos = self.get(row, col)
            for owner in pos.owners:
                if not (axis := owner.axis):
                    continue
                h = axis.header
                vertical = _vertical(pos.location, owner)
                self.headers[_key(axis, vertical)][h.addr] = h
                if vertical:
                    self.vertical.add((axis.axis_id, h.col))
                else:
                    self.header_rows[owner.block_id].add(h.row)
                    key = owner.block_id, h.row
                    self.first[key] = min(col, self.first.get(key, col))
                    if row > h.row:
                        self.stops[col].add(row)
                        if self.kind(self.anchor(owner.label.row, owner.label.col)) in _LABELS:
                            body[h.row, h.col].add(row)
                        self.headings.add(self.get(h.row, owner.label.col).location)
        # Even an empty table has a ruler. Its physical headers form a barrier.
        for pos in tuple(self.positions.values()):
            for axis in pos.axes:
                h = axis.header
                vertical = (axis.axis_id, h.col) in self.vertical
                self.headers[_key(axis, vertical)][h.addr] = h
                if not vertical:
                    self.stops[h.col].add(h.row)
        self.tiers = self._tiers(body)
        # A recovered label may not itself have a B05 owner. Locate it before
        # emitting any cells so that the output is independent of traversal order.
        for pos in tuple(self.positions.values()):
            for owner in pos.owners:
                if owner.axis and self.context.contains(pos.location.row, pos.location.col):
                    labels, _ = self.labels(owner, _vertical(pos.location, owner))
                    self.label_sites.update(p.location for p in labels)

    def _tiers(self, body):
        """Join physical superheaders to their fields, never copy a period or owner.

        A merged heading can leave valid fields outside the detected axis. Require
        a contiguous header strip and a B05 row in that same strip. Only those
        rows have expected positions, independent of cached numbers or gaps.
        """
        tiers = {}
        for row in range(self.context.top, self.context.bottom):
            strip = {}
            for col in range(self.context.left, self.context.right + 2):
                if col <= self.context.right:
                    upper = self.anchor(row, col)
                    lower = self.get(row + 1, col)
                    if (
                        (upper.axes or upper.location.merge)
                        and upper.kind in {"number", "date"}
                        and self.kind(lower) in _DECLARATIONS
                        and not any(o.axis for o in lower.owners)
                    ):
                        strip[col] = (upper, lower)
                        continue
                if len(strip) >= 2:
                    rows = set()
                    for c in strip:
                        rows.update(body.get((row, c), ()))
                        rows.update(body.get((row + 1, c), ()))
                    for r in rows:
                        if r > row + 1:
                            for c, path in strip.items():
                                tiers[r, c] = path
                                self.headings.add(self.get(row, c).location)
                strip.clear()
        return tiers

    def get(self, row: int, col: int) -> Position:
        key = row, col
        if key not in self.positions:
            self.positions[key] = self.index.at(format_addr(col, row))
        return self.positions[key]

    def anchor(self, row: int, col: int) -> Position:
        pos = self.get(row, col)
        if pos.location.merge:
            left, top = parse_addr(pos.location.merge.partition(":")[0])
            return self.get(top, left)
        return pos

    def kind(self, pos: Position) -> str:
        key = pos.location.row, pos.location.col
        if key not in self.kinds:
            self.kinds[key] = text_role(pos)
        return self.kinds[key]

    def labels(self, owner: Candidate, vertical: bool) -> tuple[tuple[Position, ...], str | None]:
        loc = owner.label
        primary = self.anchor(loc.row, loc.col)
        rows = self.header_rows[owner.block_id]
        if vertical or (not owner.axis and not rows):
            return ((primary,) if self.kind(primary) in _LABELS else ()), None
        if not owner.axis and len(rows) > 1:
            return (), "ambiguous_header"
        header = owner.axis.header.row if owner.axis else next(iter(rows))
        if loc.row <= header:
            return (), None
        key = owner.block_id, header, loc
        if key not in self.paths:
            first = self.first[owner.block_id, header]
            self.paths[key] = self._stub(owner, primary, header, first)
        return self.paths[key]

    def _stub(self, owner: Candidate, primary: Position, header: int, first: int):
        """Prefer a declared label field. Repair an invalid pointer only if unique."""
        loc = owner.label
        if self.kind(primary) == "unread":
            return (), "unread_label"
        if loc.col < self.context.left:
            return ((primary,) if self.kind(primary) in _LABELS else ()), None
        explicit, possible = {}, {}
        gap = False
        for col in range(self.context.left, first):
            cell = self.anchor(loc.row, col)
            hint = self.anchor(header, col)
            if cell.owners and all(x.block_id != owner.block_id for x in cell.owners):
                if col >= loc.col:
                    break
                continue
            if col >= loc.col and ("unread" in {cell.kind, hint.kind}):
                gap = True
            role = field(hint)
            if role:
                self.headings.add(hint.location)
            if self.kind(cell) not in _LABELS:
                continue
            if role == "label":
                explicit[cell.location] = cell
            elif col >= loc.col and role not in {"index", "unit", "note", "quote"}:
                possible[cell.location] = cell
        if not explicit and len(possible) == 1 and primary.location in possible:
            return (primary,), None
        if gap:
            return (), "unread_label_path"
        choices = explicit or possible
        if len(choices) > 1:
            return (), "ambiguous_label"
        if not choices:
            return (), None
        (label,) = choices.values()
        return (label,), "label_pointer_disagrees" if label != primary else None

    def _above(self, header: Location, stub: int, first: int):
        """A wider repeated ruler must stop at the preceding narrower table too."""
        col = header.col
        stops = self.stops[col] | self.stops[first]
        prior = [r for r in stops if r < header.row]
        floor = max(prior, default=0)
        blocked = set()
        # A named preamble above the first ruler can be shared. A previous
        # table's own corner, row field or merged heading never is.
        first_header = min(stops, default=header.row)
        for row in range(header.row, self.context.top - 1, -1):
            for c in dict.fromkeys((stub, col)):
                if c in blocked:
                    continue
                if row <= floor and c != stub:
                    continue
                pos = self.anchor(row, c)
                loc = pos.location
                kind = self.kind(pos)
                if kind in {"unread", "uncached_formula", "empty_text", "error"}:
                    blocked.add(c)
                    issue = "unread_path" if kind == "unread" else kind
                    yield Evidence(pos, kind, "block" if c == stub else "column", issue)
                    continue
                if c == stub and not loc.merge and row < first_header and named(pos):
                    yield Evidence(pos, kind, "report")
                    continue
                if loc.row <= floor:
                    continue
                if c == col:
                    if kind == "quote":
                        blocked.add(c)
                        yield Evidence(
                            pos, kind, "group" if loc.merge else "column", "quote_on_path"
                        )
                    elif loc.merge and row < header.row:
                        role = "header" if kind in {"number", "text", "date"} else kind
                        yield Evidence(pos, role, "group")
                    elif (
                        row == header.row - 1
                        and kind == "number"
                        and (self.kind(self.get(header.row, col)) in _DECLARATIONS)
                    ):
                        yield Evidence(pos, "header", "column")
                    continue
                if loc.merge or kind not in _DECLARATIONS | _COMMENTARY | {"mention"}:
                    continue
                yield Evidence(pos, kind, "block")

    def evidence(self, owner: Candidate, vertical: bool, label: Position) -> tuple[Evidence, ...]:
        axis = owner.axis
        if axis is None:
            return ()
        h = axis.header
        header = self.anchor(h.row, h.col)
        kind = self.kind(header)
        role = kind if kind in _DECLARATIONS | _COMMENTARY else "header"
        result = [Evidence(header, role, "column", "unread_header" if kind == "unread" else None)]
        if not vertical:
            key = h, label.location.col, self.first[owner.block_id, h.row]
            if key not in self.banners:
                self.banners[key] = tuple(self._above(*key))
            result.extend(self.banners[key])
            # A repeated year may be the axis header with a second tier
            # underneath, or the second tier itself may be B05's header.
            tiers = self.tiers.get((owner.label.row, h.col))
            if tiers and tiers[0] == header:
                below = tiers[1]
                result.append(Evidence(below, self.kind(below), "column"))
        if self.kind(label) == "compound":
            result.append(Evidence(label, "compound", "row"))
        for unit in owner.units:
            loc = unit.location
            if any(e.position.location == loc for e in result):
                continue
            if not vertical and loc.row != owner.label.row:
                continue
            pos = self.anchor(loc.row, loc.col)
            original = self.anchor(owner.label.row, owner.label.col)
            limited = "commentary_prefix" if self.kind(original) in _COMMENTARY else None
            result.append(Evidence(pos, self.kind(pos), "column" if vertical else "row", limited))
        return tuple(dict.fromkeys(result))

    def candidate(self, pos: Position, owner: Candidate) -> RoleCandidate:
        loc, axis = pos.location, owner.axis
        primary = self.anchor(owner.label.row, owner.label.col)
        vertical = _vertical(loc, owner)
        labels, label_issue = self.labels(owner, vertical)
        label = labels[-1] if labels else primary
        evidence = self.evidence(owner, vertical, label)
        reasons = [e.limitation for e in evidence if e.limitation]
        if label_issue:
            reasons.append(label_issue)
        if labels:
            groups = tuple(
                e.position
                for e in reversed(evidence)
                if e.scope == "group"
                and e.role in {"compound", "header"}
                and e.position.kind == "text"
                and not e.limitation
            )
            labels = groups + labels
        row_role = "data" if labels else self.kind(primary)
        if not labels and not label_issue:
            reasons.append("unread_label" if row_role == "unread" else "no_label")
        if axis and axis.role in _FIELDS:
            row_role = "code" if axis.role == "index" else axis.role
        expected = (
            axis is not None
            and axis.role not in _FIELDS
            and (vertical or loc.row > axis.header.row)
            and row_role not in _COMMENTARY | {"header", "declaration"}
        )
        kind = self.kind(pos)
        role = kind
        if kind == "unread":
            reasons.append("unread_position")
        elif pos.axes:
            role = "header"
        elif pos in labels:
            role = "label"
        elif axis and axis.role in _FIELDS:
            role = row_role
        elif row_role in _COMMENTARY:
            role = row_role
        elif not axis:
            rows = self.header_rows[owner.block_id]
            hint = field(self.anchor(next(iter(rows)), loc.col)) if len(rows) == 1 else None
            if hint in {"note", "quote"} and kind in {"text", "number", "zero", "mention"}:
                role = hint
            elif self.kind(primary) in _COMMENTARY and kind in _DECLARATIONS:
                role = self.kind(primary)
            elif kind in {"number", "zero"}:
                role = "code" if hint == "index" or loc.col < label.location.col else "unassigned"
        elif kind in {"number", "zero"}:
            role = "amount" if expected and labels and "unread_header" not in reasons else "unknown"
        if kind in {"empty_text", "uncached_formula", "dash", "error"}:
            reasons.append(kind)
        return RoleCandidate(owner, role, row_role, expected, labels, evidence, tuple(reasons))

    def scan(self, area: _Area) -> BlockRoles:
        slots = defaultdict(dict)
        block_ids = defaultdict(set)
        cells, unread = [], []
        for row, col in self.context.coordinates():
            pos = self.get(row, col)
            loc = pos.location
            candidates = tuple(self.candidate(pos, owner) for owner in pos.owners)
            for claim in candidates:
                owner = claim.source
                if owner.axis and claim.expected:
                    key = _key(owner.axis, _vertical(loc, owner))
                    slots[key][loc.addr] = loc
                    block_ids[key].add(owner.block_id)
            if not area.contains(row, col):
                continue
            roles = {c.role for c in candidates}
            if pos.kind == "unread":
                unread.append(loc)
                role = "unread"
            elif pos.axes or (
                loc in self.headings and self.kind(pos) in {"text", "number", "date", "empty"}
            ):
                role = "header"
            elif loc in self.label_sites and not candidates:
                role = "label"
            elif roles:
                role = next(iter(roles)) if len(roles) == 1 else "ambiguous"
            else:
                role = self.kind(pos)
            path = self.tiers.get((row, col), ())
            if not path:
                path = tuple(
                    dict.fromkeys(
                        self.anchor(c.source.axis.header.row, c.source.axis.header.col)
                        for c in candidates
                        if c.expected and c.source.axis
                    )
                )
            cells.append(CellRole(pos, role, candidates, path))
        blocks = []
        for key, headers in self.headers.items():
            ordered = sorted(headers.values(), key=lambda h: (h.row, h.col))
            blocks.append(
                BlockSpan(
                    key[0],
                    key[2],
                    tuple(ordered),
                    tuple(slots[key].values()),
                    tuple(sorted(block_ids[key])),
                )
            )
        blocks.sort(key=lambda b: (b.headers[0].row, b.headers[0].col, b.axis_id))
        return BlockRoles(tuple(cells), tuple(blocks), tuple(unread), area)


def scan_block_roles(
    index: PhysicalCellIndex,
    area: str,
    *,
    context: str | None = None,
) -> BlockRoles:
    """Inspect a bounded A1 rectangle, keeping every cell in row-major order.

    The optional context rectangle must enclose area. Include the full stub,
    the relevant caption rows and earlier rulers to distinguish report and
    block scope. Block spans cover context, while complete, cells and
    expected_slots describe only area. No workbook or store access occurs.
    """
    target = _Area.parse(area)
    window = _Area.parse(context) if context else target
    if not (
        window.contains(target.top, target.left) and window.contains(target.bottom, target.right)
    ):
        raise ValueError("Context must contain the requested area")
    return _Window(index, window).scan(target)
