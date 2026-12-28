"""Sparse physical evidence for one sheet. No owner selection or value conversion."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate

from finance_context.excel.a1 import format_addr, in_grid, parse_addr
from finance_context.excel.dates import is_date_format
from finance_context.excel.models import SheetInfo
from finance_context.layout.cells import LayoutCell, parse_number
from finance_context.layout.models import Block, SheetLayout, TimeAxis, is_value_block
from finance_context.layout.report_units import _DECLARATION
from finance_context.layout.resolve import axes_for
from finance_context.layout.rows import _caption_role
from finance_context.layout.units import is_block_unit_caption, is_measure_value


@dataclass(frozen=True, slots=True)
class Location:
    sheet: str
    row: int
    col: int
    sheet_hidden: bool
    row_hidden: bool
    col_hidden: bool
    merge: str | None

    @property
    def addr(self) -> str:
        return format_addr(self.col, self.row)


@dataclass(frozen=True, slots=True)
class UnitSource:
    location: Location
    text: str


@dataclass(frozen=True, slots=True)
class AxisSlot:
    axis_id: str
    header: Location
    period_key: str | None
    hidden: bool
    role: str


@dataclass(frozen=True, slots=True)
class Candidate:
    block_id: str
    label: Location
    axis: AxisSlot | None
    units: tuple[UnitSource, ...]


@dataclass(frozen=True, slots=True)
class Position:
    location: Location
    kind: str
    cached_value: str | None
    cache_type: str | None
    formula_raw: str | None
    number_format: str | None
    owners: tuple[Candidate, ...]
    axes: tuple[AxisSlot, ...]


@dataclass(frozen=True, slots=True)
class _Rect:
    ref: str
    top: int
    left: int
    bottom: int
    right: int

    @classmethod
    def parse(cls, ref: str) -> _Rect:
        start, separator, end = ref.partition(":")
        left, top = parse_addr(start)
        right, bottom = parse_addr(end if separator else start)
        if not (in_grid(left, top) and in_grid(right, bottom) and top <= bottom and left <= right):
            raise ValueError(ref)
        return cls(ref, top, left, bottom, right)

    def contains(self, row: int, col: int) -> bool:
        return self.top <= row <= self.bottom and self.left <= col <= self.right


@dataclass(frozen=True, slots=True)
class _Cache:
    value: str | None
    type: str | None
    formula: str | None
    fmt: str | None

    def kind(self) -> str:
        if self.value is None:
            return "uncached_formula" if self.formula is not None else "empty"
        if self.type == "e":
            return "error"
        if self.type == "b":
            return "boolean"
        if self.type == "d":
            return "date"
        text = self.value.strip()
        if text in {"-", "–", "—", "−"}:
            return "dash"
        # Keep numeric-looking strings as text. Flag explicit identifier
        # patterns and zero-padded display masks without rewriting the cache.
        if self.type in {"s", "inlineStr", "str"}:
            if re.fullmatch(r"0[0-9]+|[^\W\d_]+-[0-9]+", text):
                return "code"
            return "text"
        number = parse_number(text)
        if number is None:
            return "text"
        if is_date_format(self.fmt):
            return "date"
        if self.fmt and re.fullmatch(r"0{2,}", self.fmt.partition(";")[0]):
            return "code"
        return "zero" if number == 0 else "number"


@dataclass(slots=True)
class _Line:
    block_id: str
    label: Location
    slots: dict[int, list[AxisSlot]]
    units: tuple[UnitSource, ...]
    extra: set[int]
    excluded: set[int]


class PhysicalCellIndex:
    """Index one sheet's IR or layout cells, accepting an iterator over a whole book.

    Each read range certifies that *all* its populated cells were supplied.
    Elsewhere only explicit records are known. Neither ranges nor merges are
    expanded. A line shares its block's slots even when the line has no cache.

    For stacked tables pass detect's original_block_axes before calendar
    deduplication. The saved layout alone may only retain the first header.
    """

    def __init__(
        self,
        sheet: SheetLayout,
        info: SheetInfo,
        cells: Iterable[dict | LayoutCell],
        *,
        read_ranges: Iterable[str],
        original_axes: Mapping[str, Sequence[TimeAxis]] | None = None,
    ) -> None:
        if info.name != sheet.name:
            raise ValueError("Sheet metadata and layout must refer to the same sheet")
        self._sheet = sheet.name
        self._hidden = info.hidden or sheet.hidden
        self._hidden_rows = set(info.hidden_rows)
        self._hidden_cols = set(info.hidden_cols)
        self._read = [_Rect.parse(ref) for ref in read_ranges]
        self._merges = sorted((_Rect.parse(ref) for ref in info.merges), key=lambda m: m.top)
        self._tops = [span.top for span in self._merges]
        self._bottoms = list(accumulate((span.bottom for span in self._merges), max))
        self._cells: dict[tuple[int, int], _Cache] = {}
        self._by_col: dict[int, list[int]] = defaultdict(list)
        for cell in cells:
            if cell["sheet"] != sheet.name:
                continue
            row, col = int(cell["row"]), int(cell["col"])
            self._cells[row, col] = _Cache(
                cell.get("cached_value"), cell.get("cache_type"),
                cell.get("formula_raw"), cell.get("number_format"),
            )
            self._by_col[col].append(row)
        for rows in self._by_col.values():
            rows.sort()

        self._banners: dict[tuple[str, str], tuple[UnitSource, ...]] = {}
        self._merged_banners: dict[tuple[str, AxisSlot], UnitSource] = {}
        self._headers: dict[tuple[int, int], list[AxisSlot]] = defaultdict(list)
        self._rows: dict[int, list[_Line]] = defaultdict(list)
        self._cols: dict[int, list[_Line]] = defaultdict(list)
        local = original_axes or {}
        for block in sheet.blocks:
            axes = local.get(block.block_id)
            self._add_block(block, axes if axes is not None else axes_for(sheet, block))
        self._by_col.clear()

    def __len__(self) -> int:
        """Count stored records, independent of coverage and lookups."""
        return len(self._cells)

    def _merge(self, row: int, col: int) -> _Rect | None:
        # Skip spans starting below this row or already finished above it.
        start = bisect_left(self._bottoms, row)
        stop = bisect_right(self._tops, row)
        for i in range(start, stop):
            if self._merges[i].contains(row, col):
                return self._merges[i]
        return None

    def _location(self, row: int, col: int) -> Location:
        span = self._merge(row, col)
        return Location(
            self._sheet, row, col, self._hidden, row in self._hidden_rows,
            col in self._hidden_cols, span.ref if span else None,
        )

    def _unit(
        self, row: int, col: int, *, banner: bool = False, declared: bool = False,
    ) -> UnitSource | None:
        if span := self._merge(row, col):
            row, col = span.top, span.left
        cell = self._cells.get((row, col))
        if not cell or not cell.value or cell.type in {"e", "b", "d"}:
            return None
        text = cell.value.strip()
        if declared:
            # The field heading establishes provenance even for vocabulary
            # unknown to the measure parser. Keep the exact source string.
            if not text or cell.type == "n" or cell.kind() not in {"text", "code"}:
                return None
            return UnitSource(self._location(row, col), cell.value)
        caption = _DECLARATION.sub("", text)
        if banner and caption == text and not is_block_unit_caption(text):
            return None
        if not is_measure_value(caption):
            return None
        return UnitSource(self._location(row, col), cell.value)

    def _above(self, row: int, col: int) -> int:
        """Closest occupied row, including a caption anchored in the margin."""
        rows = self._by_col.get(col, ())
        i = bisect_left(rows, row)
        nearest = rows[i - 1] if i else 0
        for i in range(bisect_left(self._tops, row) - 1, -1, -1):
            span = self._merges[i]
            if span.top <= nearest:
                break
            if span.left <= col <= span.right:
                return span.top
        return nearest

    def _index_banners(self, block: Block, slots: list[AxisSlot]) -> None:
        # A merge may start outside the table. Follow its actual span. An
        # unmerged token above a column can be a previous table's row unit,
        # so require corroboration from this block's report declarations.
        header = slots[0].header.row
        common = []
        if corner := self._unit(header, block.label_col, banner=True):
            common.append(corner)
        merged = {}
        for col in sorted({block.label_col, *(slot.header.col for slot in slots)}):
            row = self._above(header, col)
            if not row or not (unit := self._unit(row, col, banner=True)):
                continue
            if unit.location.merge:
                merged[col] = unit
            elif _DECLARATION.sub("", unit.text.strip()) in block.report_units:
                common.append(unit)
        if common:
            self._banners[block.block_id, slots[0].axis_id] = tuple(common)
        for slot in slots:
            if local := merged.get(slot.header.col):
                self._merged_banners[block.block_id, slot] = local

    def _slot(
        self, axis_id: str, row: int, col: int, key: str | None, hidden: bool, role: str,
    ) -> AxisSlot:
        header = self._location(row, col)
        hidden = hidden or header.row_hidden or header.col_hidden
        slot = AxisSlot(axis_id, header, key, hidden, role)
        headers = self._headers[row, col]
        if slot not in headers:
            headers.append(slot)
        return slot

    def _unit_fields(self, block: Block, slots: dict[int, list[AxisSlot]]) -> set[int]:
        """Explicit fields in this table's stub, bounded by its first value."""
        if is_value_block(block.kind):
            return {col for col, items in slots.items() if any(s.role == "unit" for s in items)}
        headers = {slot.header.row for items in slots.values() for slot in items}
        if len(headers) != 1:
            return set()
        header, = headers
        first = min(slots)
        return {
            col for col in self._by_col
            if block.label_col < col < first
            and (cell := self._cells.get((header, col)))
            and _caption_role(cell.value or "") == "unit"
        }

    def _add_block(self, block: Block, axes: Sequence[TimeAxis]) -> None:
        # A shared timeline id or even a repeated year within this block
        # cannot identify the physical header. Keep all local alternatives.
        horizontal: dict[int, list[AxisSlot]] = defaultdict(list)
        vertical: dict[int, list[AxisSlot]] = defaultdict(list)
        if is_value_block(block.kind) and block.axis:
            for head in block.axis.headers:
                horizontal[head.col].append(self._slot(
                    block.axis.id, block.axis.row, head.col, None,
                    head.hidden, head.role or "unknown",
                ))
        for axis in axes:
            for period in axis.periods:
                slots = vertical if period.row else horizontal
                slots[period.row or period.col].append(self._slot(
                    axis.id, period.row or axis.header_row, period.col,
                    period.period_key, period.hidden, period.kind,
                ))

        by_axis = defaultdict(list)
        for slots in horizontal.values():
            for slot in slots:
                by_axis[slot.axis_id].append(slot)
        for slots in by_axis.values():
            self._index_banners(block, slots)
        fields = self._unit_fields(block, horizontal)
        first = min(vertical, default=0)
        corner_row = self._above(first, block.label_col) if first else 0
        corner = self._unit(corner_row, block.label_col, banner=True) if corner_row else None
        for row in block.rows:
            col = row.value_col or row.label_col or block.label_col
            label = self._location(row.row, col)
            units = []
            if row.value_col:
                # A transposed line records the label row. Look for unit
                # evidence between that label and the first physical period.
                above = self._above(first, col)
                if row.row < above and (source := self._unit(above, col)):
                    units.append(source)
                if corner and corner_row >= row.row and corner not in units:
                    units.append(corner)
                self._cols[col].append(_Line(
                    block.block_id, label, vertical, tuple(units), set(), set(),
                ))
                continue
            unit_cols = fields | {item.col for item in row.cells if item.role == "unit"}
            for field in sorted(unit_cols.difference(row.excluded_cols)):
                if source := self._unit(row.row, field, declared=field in fields):
                    units.append(source)
            extra = {block.label_col, col, *fields, *(item.col for item in row.cells)}
            self._rows[row.row].append(_Line(
                block.block_id, label, horizontal, tuple(units), extra, set(row.excluded_cols),
            ))

    def _candidates(self, row: int, col: int) -> Iterator[Candidate]:
        for line in self._cols.get(col, ()):
            for slot in line.slots.get(row, ()):
                yield Candidate(line.block_id, line.label, slot, line.units)
        for line in self._rows.get(row, ()):
            if col in line.excluded:
                continue
            if col in line.extra and col not in line.slots:
                yield Candidate(line.block_id, line.label, None, line.units)
            for slot in line.slots.get(col, ()):
                units = line.units + self._banners.get((line.block_id, slot.axis_id), ())
                if local := self._merged_banners.get((line.block_id, slot)):
                    units += (local,)
                yield Candidate(line.block_id, line.label, slot, tuple(dict.fromkeys(units)))

    def at(self, addr: str) -> Position:
        col, row = parse_addr(addr)
        if not in_grid(col, row):
            raise ValueError(addr)
        cell = self._cells.get((row, col))
        if cell is None:
            kind = "empty" if any(rect.contains(row, col) for rect in self._read) else "unread"
            cell = _Cache(None, None, None, None)
        else:
            kind = cell.kind()
        return Position(
            self._location(row, col), kind, cell.value, cell.type, cell.formula, cell.fmt,
            tuple(self._candidates(row, col)), tuple(self._headers.get((row, col), ())),
        )
