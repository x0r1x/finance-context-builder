"""Join a physical cell to one local table without expanding rows × columns."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from finance_context.formulas.csr import RangeNode, SheetUsage, whole_axis
from finance_context.graph.refs import parse_node_id
from finance_context.layout.models import (
    Layout,
    is_series_column,
    is_value_block,
    published_row_key,
    shared_horizontal_rows,
)
from finance_context.layout.resolve import axes_for, period_headers

# Keep only recent column prefixes with a small set of distinct periods.
_PREFIX_LIMIT = 32
_PERIOD_LIMIT = 128


@dataclass(slots=True)
class _Line:
    key: str
    # All lines of a table reference the same ruler. None marks a structural column.
    ruler: dict[int, str | None]
    extra: tuple[int, ...] = ()
    excluded: tuple[int, ...] = ()


class GraphCells:
    """Index the rows of horizontal tables and the columns of transposed tables."""

    def __init__(self, layout: Layout):
        self._headers: dict[tuple[str, int, int], str | None] = {}
        self.rows: dict[tuple[str, int], list[_Line]] = {}
        self.columns: dict[tuple[str, int], list[_Line]] = {}
        self._lines: dict[str, list[int]] = {}
        self._prefixes: dict[tuple[str, int, int], tuple[int, set[str]]] = {}
        for sheet in layout.sheets:
            shared = shared_horizontal_rows(sheet.blocks)
            numbers: set[int] = set()
            for block in sheet.blocks:
                horizontal: dict[int, str | None] = {}
                vertical: dict[int, str | None] = {}
                for axis in axes_for(sheet, block):
                    for item in axis.periods:
                        if not is_series_column(item.kind, item.period_key):
                            continue
                        line = item.row or axis.header_row
                        slot_id = sheet.name, line, item.col
                        numbers.add(line)
                        if self._headers.setdefault(slot_id, item.period_key) != item.period_key:
                            self._headers[slot_id] = None
                for header in period_headers(sheet, block):
                    ruler = vertical if header.row else horizontal
                    slot = header.row or header.col
                    value = (
                        header.role in {"value", "unknown"} if is_value_block(block.kind)
                        else is_series_column(header.kind, header.period_key)
                    )
                    period = header.period_key if value else None
                    # Two different interpretations in one block cannot establish a date.
                    if ruler.setdefault(slot, period) != period:
                        ruler[slot] = None
                numbers.update(vertical)
                for row in block.rows:
                    key = published_row_key(
                        sheet.name, row.row, block.block_id, row.value_col,
                        label_col=block.label_col if row.row in shared else None,
                    )
                    if row.value_col:
                        self.columns.setdefault((sheet.name, row.value_col), []).append(
                            _Line(key, vertical)
                        )
                        continue
                    numbers.add(row.row)
                    extra = (block.label_col, row.label_col or block.label_col,
                             *(cell.col for cell in row.cells))
                    self.rows.setdefault((sheet.name, row.row), []).append(
                        _Line(key, horizontal, extra, tuple(row.excluded_cols))
                    )
            self._lines[sheet.name] = sorted(numbers)

    def at(self, sheet: str, row: int, col: int) -> tuple[str | None, str | None]:
        """Leave both fields unset on a collision or outside every table."""
        owner = None
        period = None
        for line in self.rows.get((sheet, row), ()):
            if col in line.excluded or (col not in line.ruler and col not in line.extra):
                continue
            if owner is not None:
                return None, None
            owner, period = line.key, line.ruler.get(col)
        for line in self.columns.get((sheet, col), ()):
            if row not in line.ruler:
                continue
            if owner is not None:
                return None, None
            owner, period = line.key, line.ruler[row]
        if owner is None:
            period = self._headers.get((sheet, row, col))
        return owner, period

    def get(self, node: str) -> str | None:
        parsed = parse_node_id(node)
        if parsed is None:
            return None
        sheet, col, row = parsed
        return self.at(sheet, row, col)[1]

    def member_periods(
        self, node: RangeNode, columns: list[int], usage: SheetUsage
    ) -> set[str]:
        """Only known periods contribute lags. A whole axis uses populated members."""
        lines = self._lines.get(node.sheet, [])
        whole = whole_axis(node.c1, node.c2, node.r1, node.r2)
        present = usage.rows_by_col.get(node.sheet, {})
        result: set[str] = set()
        for col in columns:
            spans = present.get(col, ()) if whole else ((node.r1, node.r2),)
            for start, end in spans:
                # A whole-axis span depends on the caller's populated runs.
                # Only finite rectangles can share an unbroken prefix.
                key = node.sheet, col, start
                previous = None if whole else self._prefixes.pop(key, None)
                right = bisect_right(lines, min(end, node.r2))
                if previous and previous[0] <= right:
                    left, periods = previous
                else:
                    left = bisect_left(lines, max(start, node.r1))
                    periods = result if whole else set()
                for i in range(left, right):
                    period = self.at(node.sheet, lines[i], col)[1]
                    if period:
                        periods.add(period)
                if not whole:
                    result.update(periods)
                    if len(periods) <= _PERIOD_LIMIT:
                        if len(self._prefixes) >= _PREFIX_LIMIT:
                            del self._prefixes[next(iter(self._prefixes))]
                        self._prefixes[key] = right, periods
        return result
