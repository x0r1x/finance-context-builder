"""Sparse physical evidence for one sheet. No owner selection or value conversion."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate

from finance_context.excel.a1 import _MAX_COL, format_addr, in_grid, parse_addr
from finance_context.excel.dates import is_date_format
from finance_context.excel.models import SheetInfo
from finance_context.layout.cells import LayoutCell, parse_number
from finance_context.layout.models import Block, LayoutRow, SheetLayout, TimeAxis, is_value_block
from finance_context.layout.report_units import _DECLARATION
from finance_context.layout.resolve import axes_for, time_axis_from_embedded
from finance_context.layout.rows import _caption_role
from finance_context.layout.units import is_block_unit_caption, is_measure_value

_RATE_LABEL = re.compile(
    r"fx(?:\s+(?:rate|quote))?|exchange\s+rate|(?:обменный\s+)?курс(?:\s+валюты?)?", re.I,
)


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

    def blank(self) -> bool:
        """Only verified blanks are transparent. An uncached formula isn't one."""
        if self.value is None:
            return self.formula is None and self.type is None
        return self.type in {"s", "str", "inlineStr"} and not self.value.strip()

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
class _CaptionRow:
    columns: set[int] = field(default_factory=set)
    rate_col: int | None = None


@dataclass(slots=True)
class _Band:
    block: Block
    slots: list[AxisSlot]
    header: int
    bottom: int
    left: int
    right: int
    first_value: int
    series: list[_Line] = field(default_factory=list)
    local_header: bool = True


def _declaration(text: str) -> str | None:
    """A named unit, with a delimiter or a standalone unit after a field name."""
    if match := _DECLARATION.match(text):
        return text[match.end():]
    parts = text.rsplit(maxsplit=1)
    if len(parts) == 2 and _caption_role(parts[0]) == "unit" and is_block_unit_caption(parts[1]):
        return parts[1]
    return None


def _floor(bands: list[_Band], bottoms: list[int], i: int, left: int, right: int) -> int:
    """Last occupied row of an earlier table overlapping the given columns."""
    floor = 0
    for j in range(i - 1, -1, -1):
        if bottoms[j] <= floor:
            break
        other = bands[j]
        if other.header < bands[i].header and other.right >= left and other.left <= right:
            floor = max(floor, other.bottom)
    return floor


@dataclass(slots=True)
class _UnitFields:
    """Disjoint header intervals shared by every line of a block."""

    starts: list[int]
    ends: list[int]
    header: int = 0
    notes: frozenset[int] = frozenset()
    # The source anchor itself must be on the label's side of a gap.
    min_col: int = 0

    def __contains__(self, col: int) -> bool:
        i = bisect_right(self.starts, col) - 1
        return i >= 0 and col <= self.ends[i]


@dataclass(slots=True)
class _Line:
    block_id: str
    label: Location
    slots: dict[int, list[AxisSlot]]
    units: tuple[UnitSource, ...]
    extra: set[int]
    excluded: set[int]
    fields: _UnitFields


class _MergedUnits:
    """One tuple per distinct vertical extent, shared by all covered lines."""

    def __init__(self, groups: dict[tuple[int, int], list[UnitSource]]) -> None:
        self.groups = [
            (top, bottom, tuple(sorted(sources, key=lambda u: u.location.col)))
            for (top, bottom), sources in sorted(groups.items())
        ]
        self.tops = [top for top, _, _ in self.groups]
        self.bottoms = list(accumulate((end for _, end, _ in self.groups), max))

    def at(self, row: int, line: _Line) -> tuple[UnitSource, ...]:
        start = bisect_left(self.bottoms, row)
        stop = bisect_right(self.tops, row)
        if start == stop:
            return line.units
        if stop == start + 1 and not line.units and not line.excluded:
            return self.groups[start][2]
        units = list(line.units)
        for i in range(start, stop):
            _, bottom, sources = self.groups[i]
            if row <= bottom:
                units.extend(s for s in sources if s.location.col not in line.excluded)
        return tuple(sorted(units, key=lambda u: u.location.col))


def _physical_axes(sheet: SheetLayout, block: Block) -> list[TimeAxis] | None:
    """Recover a repeated ruler without changing the calendar consumers use."""
    ruler = block.axis
    if not ruler or not block.axis_ids or ruler.id in block.axis_ids or is_value_block(block.kind):
        return None
    local = time_axis_from_embedded(ruler)
    if len(block.axis_ids) == 1:
        return [local]
    # Older snapshots can reference a wider or narrower calendar. Partition
    # only the local slots. An unmatched or ambiguous slot keeps its own ruler.
    owners = {}
    for calendar in axes_for(sheet, block):
        for period in calendar.periods:
            key = period.col, period.period_key
            owners[key] = calendar.id if key not in owners else local.id
    groups = defaultdict(list)
    for period in local.periods:
        groups[owners.get((period.col, period.period_key), local.id)].append(period)
    return [local.model_copy(update={"id": key, "periods": periods})
            for key, periods in groups.items()]


class PhysicalCellIndex:
    """Index one sheet's IR or layout cells, accepting an iterator over a whole book.

    Each read range certifies that *all* its populated cells were supplied.
    Elsewhere only explicit records are known. Neither ranges nor merges are
    expanded. A line shares its block's slots even when the line has no cache.
    The layout defines table boundaries independently of the supplied subset.
    A missing declaration cannot be reconstructed from a matching currency.
    Vertically merged measures share one source per physical anchor.
    For an unprefixed caption, including an axis corner, verify both sides
    of the row. Pass row_bounds from the uncropped source to certify the
    first and last occupied columns.
    Without that evidence the read must reach an independent table or the
    sheet edge on each side. Bounds never make an unread position readable.

    A block's embedded ruler is physical, even when its calendar is shared.
    Explicit original_axes also support older layouts without local rulers.
    """

    @staticmethod
    def row_bounds(
        sheet: str, complete_cells: Iterable[dict | LayoutCell],
    ) -> dict[int, tuple[int, int]]:
        """Summarize full physical rows before filtering or projecting cells.

        The caller may also supply these bounds from a separate presence
        index. Missing rows carry no proof. Do not infer bounds from a crop.
        """
        bounds: dict[int, tuple[int, int]] = {}
        for cell in complete_cells:
            if cell["sheet"] != sheet:
                continue
            row, col = int(cell["row"]), int(cell["col"])
            left, right = bounds.get(row, (col, col))
            bounds[row] = min(left, col), max(right, col)
        return bounds

    def __init__(
        self,
        sheet: SheetLayout,
        info: SheetInfo,
        cells: Iterable[dict | LayoutCell],
        *,
        read_ranges: Iterable[str],
        original_axes: Mapping[str, Sequence[TimeAxis]] | None = None,
        row_bounds: Mapping[int, tuple[int, int]] | None = None,
    ) -> None:
        if info.name != sheet.name:
            raise ValueError("Sheet metadata and layout must refer to the same sheet")
        self._sheet = sheet.name
        self._hidden = info.hidden or sheet.hidden
        self._hidden_rows = set(info.hidden_rows)
        self._hidden_cols = set(info.hidden_cols)
        self._read = sorted(map(_Rect.parse, read_ranges), key=lambda rect: rect.top)
        self._merges = sorted((_Rect.parse(ref) for ref in info.merges), key=lambda m: m.top)
        self._leftmost_merge = min((m.left for m in self._merges), default=0)
        self._rightmost_merge = max((m.right for m in self._merges), default=0)
        self._anchors = {(m.top, m.left): m for m in self._merges}
        self._tops = [span.top for span in self._merges]
        self._bottoms = list(accumulate((span.bottom for span in self._merges), max))
        self._cells: dict[tuple[int, int], _Cache] = {}
        self._by_col: dict[int, list[int]] = defaultdict(list)
        self._text_cols: dict[int, list[int]] = defaultdict(list)
        for cell in cells:
            if cell["sheet"] != sheet.name:
                continue
            row, col = int(cell["row"]), int(cell["col"])
            cache = _Cache(
                cell.get("cached_value"), cell.get("cache_type"),
                cell.get("formula_raw"), cell.get("number_format"),
            )
            self._cells[row, col] = cache
            # Physical records (and their bounds) survive even when they
            # should not stop a search for evidence along either axis.
            if cache.blank():
                continue
            self._by_col[col].append(row)
            if cache.value and cache.type not in {"n", "e", "b", "d"}:
                self._text_cols[row].append(col)
        for rows in self._by_col.values():
            rows.sort()
        self._occupied = sorted(self._by_col)

        self._banners: dict[tuple[str, AxisSlot], tuple[UnitSource, ...]] = {}
        self._merged_units: dict[str, _MergedUnits] = {}
        self._headers: dict[tuple[int, int], list[AxisSlot]] = defaultdict(list)
        self._rows: dict[int, list[_Line]] = defaultdict(list)
        self._cols: dict[int, list[_Line]] = defaultdict(list)
        local = original_axes or {}
        # Older layouts may only retain the first ruler. Never borrow its
        # captions for a later table, even if the first body was empty.
        first_end: dict[str, int] = {}
        for block in sheet.blocks:
            if block.axis_ids:
                header = block.axis.row if block.axis else 0
                end = max((row.row for row in block.rows), default=header)
                for key in block.axis_ids:
                    first_end[key] = min(first_end.get(key, end), end)
        bands = []
        for block in sheet.blocks:
            axes = local.get(block.block_id)
            shared = set()
            if axes is None:
                axes = _physical_axes(sheet, block)
            if axes is None:
                axes = axes_for(sheet, block)
                start = min((row.row for row in block.rows), default=0)
                shared = {a.id for a in axes if first_end.get(a.id, start) < start}
            bands.extend(self._add_block(block, axes, shared))
        # Layout order need not be geometric. Earlier physical tables are
        # barriers even when their records are absent from a partial read.
        bands.sort(key=lambda band: band.header)
        bottoms = list(accumulate((band.bottom for band in bands), max))
        bounds = row_bounds or {}
        for i, band in enumerate(bands):
            # A headerless matrix can be a second reading of one period
            # of a vertical table. Its inferred label in the margin does
            # not extend that table across an unrelated merged heading.
            if band.block.kind == "matrix" and band.header == band.bottom:
                for j in range(bisect_left(bottoms, band.header), i):
                    other = bands[j]
                    if (
                        other.series and band.header in other.series[0].slots
                        and {slot.header.col for slot in band.slots}
                        <= {line.label.col for line in other.series}
                    ):
                        band.left = band.first_value
                        break
        for i, band in enumerate(bands):
            if band.local_header:
                self._index_banners(bands, bottoms, i, bounds)
        self._by_col.clear()
        self._occupied.clear()
        self._text_cols.clear()
        self._anchors.clear()

    def __len__(self) -> int:
        """Count stored records, independent of coverage and lookups."""
        return len(self._cells)

    def _row_merges(self, row: int) -> Iterator[_Rect]:
        # Skip spans starting below this row or already finished above it.
        start = bisect_left(self._bottoms, row)
        stop = bisect_right(self._tops, row)
        for i in range(start, stop):
            span = self._merges[i]
            if span.bottom >= row:
                yield span

    def _merge(self, row: int, col: int) -> _Rect | None:
        if not self._leftmost_merge <= col <= self._rightmost_merge:
            return None
        if anchor := self._anchors.get((row, col)):
            return anchor
        for span in self._row_merges(row):
            if span.left <= col <= span.right:
                return span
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
        caption = (_declaration(text) or text) if banner else _DECLARATION.sub("", text)
        if banner:
            from finance_context.context.measure import has_currency_pair

            if (caption == text and not is_block_unit_caption(text)) or has_currency_pair(caption):
                return None
        if not is_measure_value(caption):
            return None
        return UnitSource(self._location(row, col), cell.value)

    def _blank(self, row: int, col: int) -> bool:
        cell = self._cells.get((row, col))
        if cell is not None:
            return cell.blank()
        return any(rect.contains(row, col) for rect in self._read)

    def _above(self, row: int, col: int) -> int:
        """Closest barrier, including a caption anchored in the margin."""
        rows = self._by_col.get(col, ())
        i = bisect_left(rows, row)
        nearest = rows[i - 1] if i else 0
        for i in range(bisect_left(self._tops, row) - 1, -1, -1):
            span = self._merges[i]
            if span.top <= nearest:
                break
            if span.left <= col <= span.right:
                if self._blank(span.top, span.left):
                    continue
                return span.top
        return nearest

    def _connected(self, row: int, header: int, col: int) -> bool:
        """Every intervening position must have been read, even if empty."""
        cursor = row + 1
        for rect in self._read:
            if cursor >= header or rect.top > cursor:
                break
            if rect.contains(cursor, col):
                cursor = rect.bottom + 1
        return cursor >= header

    def _last_unread(self, row: int, right: int) -> int:
        """Rightmost uncovered position at or before right, or zero at the sheet edge."""
        intervals = ((r.right, r.left) for r in self._read if r.top <= row <= r.bottom)
        for end, start in sorted(intervals, reverse=True):
            if end < right:
                break
            right = min(right, start - 1)
        return right

    def _caption_row(
        self, row: int, bands: list[_Band], bottoms: list[int], i: int,
        bounds: Mapping[int, tuple[int, int]],
    ) -> _CaptionRow:
        """Find possible unprefixed captions in this table's part of a row."""
        from finance_context.context.measure import has_currency_pair

        # A crop of a quote can look identical to a legitimate caption.
        # Even a merged caption needs evidence on both sides of its span.
        band = bands[i]
        left, right = bounds.get(row, (1, _MAX_COL))
        periods = set()
        # The occupied interval can be narrower than the table below.
        # At an axis corner a neighbour may start on this very row.
        for j in range(bisect_left(bottoms, row), len(bands)):
            other = bands[j]
            if other.header > row:
                break
            if other.block is band.block:
                # Repeated calendars in one block share the corner.
                if row == other.header:
                    periods.update(s.header.col for s in other.slots if s.period_key)
                continue
            if other.bottom < row:
                continue
            if other.right < band.left or (row < band.header and other.left <= band.left):
                left = max(left, other.right + 1)
            if other.left > band.right or (row < band.header and other.right >= band.right):
                right = min(right, other.left - 1)

        complete = left == right and (row, left) in self._cells
        complete = complete or self._last_unread(row, right) < left
        if not complete and row in bounds:
            return _CaptionRow()

        # Both transposed series and non-calendar value fields have
        # their own names. Still check these cells for a quote below.
        series = {line.label.col for line in band.series}
        if row == band.header:
            series.update(slot.header.col for slot in band.slots if slot.role == "value")
        candidates = set()
        plain = []
        rate = None
        label = None
        for col in self._columns(left, right):
            if col in periods:
                continue
            cell = self._cells.get((row, col))
            if not cell or cell.blank():
                continue
            text = (cell.value or "").strip()
            if cell.value is None or cell.type in {"e", "b", "d"}:
                return _CaptionRow()
            if parse_number(text) is not None or has_currency_pair(text):
                rate = col
                continue
            if cell.type == "n":
                return _CaptionRow()
            if _RATE_LABEL.fullmatch(text):
                label = col
            if col in series:
                continue
            role = _caption_role(text)
            if (
                band.slots and row == band.header and band.left <= col < band.first_value
                and role in {"note", "index", "unit"}
            ):
                continue
            if (row, col) in self._anchors and self._unit(row, col, banner=True):
                candidates.add(col)
            elif text and role != "label":
                plain.append(col)

        # Without physical bounds only a contiguous, explicitly labelled
        # quote can establish its own extent. Never infer a caption from it.
        if not complete and (
            label is None or rate is None
            or self._last_unread(row, max(label, rate)) >= min(label, rate)
        ):
            return _CaptionRow()
        if rate is not None:
            return _CaptionRow(rate_col=rate)

        # A merge physically connects a caption to its columns even next
        # to free text. An unmerged caption still needs to stand alone.
        if len(plain) == 1:
            candidates.update(plain)
        return _CaptionRow(candidates)

    def _columns(self, left: int, right: int) -> Iterator[int]:
        start = bisect_left(self._occupied, left)
        for j in range(start, bisect_right(self._occupied, right)):
            yield self._occupied[j]

    def _report_sources(
        self, bands: list[_Band], bottoms: list[int], i: int,
        is_declaration: Callable[[UnitSource], bool],
        caption_row: Callable[[int], _CaptionRow],
    ) -> Iterator[UnitSource]:
        """Find declarations above the stub, independently of the axis type."""
        from finance_context.context.measure import (
            has_currency_pair,
            is_currency_pair,
            is_iso_unit_caption,
        )

        band = bands[i]
        reports = band.block.report_units
        # Layout can also name a single report cell above a calendar.
        right = band.right if reports else band.first_value - 1
        for col in self._columns(band.left, right):
            rows = self._by_col[col]
            if rows[0] >= band.header:
                continue
            floor = _floor(bands, bottoms, i, col, col)
            row = self._above(band.header, col)
            while row > floor and self._connected(row, band.header, col):
                span = self._merge(row, col)
                if span and row <= _floor(bands, bottoms, i, span.left, span.right):
                    break
                # Read a merged quote at its anchor, but keep looking up
                # the original column. Only the anchor can emit a caption.
                anchor = span.left if span else col
                cell = self._cells.get((row, anchor))
                if not cell:
                    break
                text = (cell.value or "").strip()
                caption = _declaration(text)
                quote = (
                    is_iso_unit_caption(text) or has_currency_pair(text)
                    or _RATE_LABEL.fullmatch(text) is not None
                )
                # A heading covering values belongs only to those columns.
                # Cross it only with evidence of a quote in this table.
                covers_values = span is not None and span.right >= band.first_value
                if covers_values and (caption or not quote):
                    break
                if not covers_values and (caption or text in reports):
                    # Without Layout confirmation require a visible, named
                    # declaration over the stub, never just a nearby currency.
                    explicit = (
                        caption and col < band.first_value
                        and row not in self._hidden_rows and anchor not in self._hidden_cols
                    )
                    if (caption or text) in reports or explicit:
                        unit = self._unit(row, anchor, banner=True)
                        if unit and is_declaration(unit):
                            if anchor == col:
                                yield unit
                            break
                    if caption:
                        break
                # An unconfirmed currency on a quote row is not a declaration
                # or a reason to discard an independent report above it.
                if cell.kind() != "text" or parse_number(text) is not None:
                    break
                # A quoted currency has the same role whether its text was
                # typed or cached. Other computations still stop the search.
                if quote:
                    # A standalone pair proves itself within its own span.
                    # A separate rate requires evidence from the whole row.
                    rate = anchor if is_currency_pair(text) else caption_row(row).rate_col
                    if rate is None:
                        break
                    end = span.right if span else col
                    if self._last_unread(row, max(end, rate)) >= min(anchor, rate):
                        break
                elif not reports or cell.formula is not None:
                    break
                row = self._above(row, col)

    def _index_banners(
        self, bands: list[_Band], bottoms: list[int], i: int,
        bounds: Mapping[int, tuple[int, int]],
    ) -> None:
        band = bands[i]
        captions: dict[int, _CaptionRow] = {}

        def caption_row(row: int) -> _CaptionRow:
            if row not in captions:
                captions[row] = self._caption_row(row, bands, bottoms, i, bounds)
            return captions[row]

        def is_declaration(source: UnitSource) -> bool:
            if _DECLARATION.match(source.text.strip()):
                return True
            return source.location.col in caption_row(source.location.row).columns

        block, slots, header = band.block, band.slots, band.header
        if not slots:
            first = band.first_value
            col = block.label_col
            above = self._above(first, col)
            corner = self._unit(above, col, banner=True) if above else None
            if (
                corner and corner.location.row >= header
                and self._connected(corner.location.row, first, col) and is_declaration(corner)
            ):
                for line in band.series:
                    if corner.location.row >= line.label.row and corner not in line.units:
                        line.units += (corner,)
            return

        common = []
        corner = self._unit(header, block.label_col, banner=True)
        if corner and corner.location.row == header and is_declaration(corner):
            common.append(corner)
        common.extend(self._report_sources(bands, bottoms, i, is_declaration, caption_row))

        # Both common and merged captions apply to value slots only.
        # A merge reaching a value column applies only within its span.
        shared = tuple(common)
        merged = {}
        for slot in slots:
            if is_value_block(block.kind) and slot.role != "value":
                continue
            if shared:
                self._banners[block.block_id, slot] = shared
            col = slot.header.col
            row = self._above(header, col)
            if not row:
                continue
            span = self._merge(row, col)
            if not span or not self._connected(span.top, header, col):
                continue
            # The anchor may be above an earlier table even when the slot
            # itself is outside it. Check the full span, including its margin.
            if span not in merged:
                merged[span] = None
                if span.top > _floor(bands, bottoms, i, span.left, span.right):
                    unit = self._unit(span.top, span.left, banner=True)
                    if unit and is_declaration(unit):
                        merged[span] = unit
            if unit := merged[span]:
                self._banners[block.block_id, slot] = shared + (unit,)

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

    def _unit_fields(
        self, block: Block, slots: dict[int, list[AxisSlot]], shared: set[str],
    ) -> _UnitFields:
        """Keep whole headings in the table's stub on either side of the label."""
        value_fields = is_value_block(block.kind) and block.axis is not None
        if value_fields:
            # A declaration above a note can influence the inferred column
            # role. The note heading itself is not a literal Unit field.
            notes = frozenset(h.col for h in block.axis.headers if _caption_role(h.text) == "note")
            header = block.axis.row
            fields = _UnitFields([], [], header, notes)
            first = block.label_col
        else:
            headers = {
                slot.header.row for items in slots.values() for slot in items
                if slot.axis_id not in shared
            }
            if len(headers) != 1:
                return _UnitFields([], [])
            header, = headers
            fields = _UnitFields([], [], header)
            first = min(slots)
        # All unit paths, including inferred row roles, must stay on the
        # label's side of a barrier. A missing record is only blank in a read.
        if header and first >= block.label_col:
            fields.min_col = self._last_unread(header, block.label_col - 1)
        spans = {
            span.left: span for span in self._row_merges(header)
            if not self._blank(span.top, span.left)
        }
        headings = spans.keys() | {
            c for c in self._columns(fields.min_col, first - 1)
            if (header, c) in self._cells and not self._blank(header, c)
        }
        for col in sorted(headings, reverse=True):
            span = spans.get(col)
            end = span.right if span else col
            if end >= first or col == block.label_col:
                continue
            if end < fields.min_col:
                break
            cell = self._cells.get((span.top if span else header, col))
            role = _caption_role(cell.value or "") if cell else None
            if col < block.label_col and (
                role not in {"unit", "note", "index"} or end >= block.label_col
            ):
                fields.min_col = end
                break
            if not value_fields and role == "unit":
                fields.starts.append(col)
                fields.ends.append(end)
        if value_fields:
            cols = sorted(
                h.col for h in block.axis.headers
                if h.role == "unit" and h.col not in fields.notes and h.col >= fields.min_col
            )
            fields.starts = fields.ends = cols
            return fields
        fields.starts.reverse()
        fields.ends.reverse()
        return fields

    def _row_units(
        self, row: LayoutRow, label: Location, fields: _UnitFields,
    ) -> Iterator[UnitSource]:
        # Visit sparse records and merge anchors, never all fields for every row.
        # A row's inferred role and a physical Unit field share the same
        # lower bound. Neither can be used above the defining header.
        if row.row < fields.header:
            return
        cols = {item.col for item in row.cells if item.role == "unit"}
        if fields.starts:
            cols.update(c for c in self._text_cols.get(row.row, ()) if c in fields)
        for col in sorted(cols.difference(row.excluded_cols, fields.notes)):
            declared = col in fields
            if declared and (span := self._merge(row.row, col)) and span.bottom > span.top:
                continue  # Indexed once for the entire merge below.
            source = self._unit(row.row, col, declared=declared)
            if not source or source.location.row < fields.header:
                continue
            if source.location.col < fields.min_col:
                continue
            if declared and source.location.col != col:
                continue
            # A label can move into a Unit column or cover it in a merge.
            if source.location == label or (label.merge and label.merge == source.location.merge):
                continue
            yield source

    def _index_vertical_merges(
        self, block_id: str, header: int, bottom: int, fields: _UnitFields, labels: set[str],
    ) -> None:
        # A title in a unit field remains a title on every row of its merge.
        # Inspect only physical anchors within this block, never a grid of
        # projected (row, field) pairs.
        groups = defaultdict(list)
        start = bisect_right(self._tops, header)
        stop = bisect_right(self._tops, bottom)
        for i in range(start, stop):
            span = self._merges[i]
            if (
                span.bottom == span.top or span.left < fields.min_col
                or span.left not in fields or span.ref in labels
            ):
                continue
            if source := self._unit(span.top, span.left, declared=True):
                groups[span.top, span.bottom].append(source)
        if groups:
            self._merged_units[block_id] = _MergedUnits(groups)

    def _add_block(
        self, block: Block, axes: Sequence[TimeAxis], shared: set[str],
    ) -> list[_Band]:
        # A shared timeline id or even a repeated year within this block
        # cannot identify the physical header. Keep all local alternatives.
        horizontal: dict[int, list[AxisSlot]] = defaultdict(list)
        vertical: dict[int, list[AxisSlot]] = defaultdict(list)
        if is_value_block(block.kind) and block.axis:
            for head in block.axis.headers:
                # Numbers in a Note column may have inferred a value slot.
                # Its physical heading still bounds the report's stub.
                role = head.role or "unknown"
                if role == "value" and (heading := _caption_role(head.text)) in {"note", "index"}:
                    role = heading
                horizontal[head.col].append(self._slot(
                    block.axis.id, block.axis.row, head.col, None,
                    head.hidden, role,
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
        fields = self._unit_fields(block, horizontal, shared)
        bands = []
        bottom = max((row.row for row in block.rows), default=0)
        # Use stable layout roles for table bounds. Losing a physical header
        # must never turn a previous row's unit into an external declaration.
        stub = {block.label_col}
        stub.update(item.col for row in block.rows for item in row.cells if item.role == "unit")
        for slots in by_axis.values():
            header = slots[0].header.row
            cols = stub | {slot.header.col for slot in slots}
            # Notes and unit columns are part of the table footprint but
            # do not mark the beginning of its values.
            first_value = min(
                (s.header.col for s in slots if s.role == "value"), default=min(horizontal),
            )
            bands.append(_Band(
                block, slots, header, max(header, bottom), min(cols), max(cols), first_value,
                local_header=slots[0].axis_id not in shared,
            ))
        first = min(vertical, default=0)
        if vertical:
            # A transposed table occupies its calendar column and all its
            # series, from their labels down through the last period. It
            # bounds adjacent captions without acquiring horizontal slots.
            cols = {slot.header.col for items in vertical.values() for slot in items}
            cols.update(r.value_col for r in block.rows if r.value_col)
            top = min((r.row for r in block.rows if r.value_col), default=first)
            bands.append(_Band(
                block, [], min(top, first), max(vertical), min(cols), max(cols), first,
            ))
        label_merges = set()
        for row in block.rows:
            col = row.value_col or row.label_col or block.label_col
            label = self._location(row.row, col)
            if row.value_col:
                units = []
                # A transposed line records the label row. Look for unit
                # evidence between that label and the first physical period.
                above = self._above(first, col)
                if (
                    row.row < above and (source := self._unit(above, col))
                    and row.row < source.location.row
                    and self._connected(source.location.row, first, col)
                ):
                    units.append(source)
                line = _Line(
                    block.block_id, label, vertical, tuple(units), set(), set(), fields,
                )
                self._cols[col].append(line)
                if vertical:
                    bands[-1].series.append(line)
                continue
            if label.merge:
                label_merges.add(label.merge)
            extra = {block.label_col, col}
            extra.update(item.col for item in row.cells if item.col not in fields)
            sources = tuple(dict.fromkeys(self._row_units(row, label, fields)))
            self._rows[row.row].append(_Line(
                block.block_id, label, horizontal, sources,
                extra, set(row.excluded_cols), fields,
            ))
        if bands and fields.starts and self._merges:
            self._index_vertical_merges(
                block.block_id, fields.header, bottom, fields, label_merges,
            )
        return bands

    def _candidates(self, row: int, col: int) -> Iterator[Candidate]:
        for line in self._cols.get(col, ()):
            for slot in line.slots.get(row, ()):
                yield Candidate(line.block_id, line.label, slot, line.units)
        for line in self._rows.get(row, ()):
            if col in line.excluded:
                continue
            slots = line.slots.get(col)
            if not slots and col not in line.extra and col not in line.fields:
                continue
            merged = self._merged_units.get(line.block_id)
            row_units = merged.at(row, line) if merged else line.units
            if not slots:
                yield Candidate(line.block_id, line.label, None, row_units)
                continue
            for slot in slots:
                banners = self._banners.get((line.block_id, slot), ())
                # Layout may include data above the field names. Keep its
                # owner and slot, but a later caption cannot apply backwards.
                if banners and row < slot.header.row:
                    banners = tuple(u for u in banners if u.location.row <= row)
                units = tuple(dict.fromkeys(row_units + banners)) if banners else row_units
                yield Candidate(line.block_id, line.label, slot, units)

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
