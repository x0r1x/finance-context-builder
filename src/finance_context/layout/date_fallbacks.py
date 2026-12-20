"""Local evidence for rejecting a sparse ladder of error-fallback dates."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation

from finance_context.excel.a1 import format_addr
from finance_context.excel.dates import is_date_format
from finance_context.formulas.engine import FormulaEngine
from finance_context.layout.cells import _cell_at
from finance_context.layout.models import TimeAxis
from finance_context.layout.rows import _EXCEL_ERROR

_ENGINE = FormulaEngine(locale_hint="en")
_Position = tuple[str, int, int]


def _cache(value: object) -> Decimal | str:
    """Excel serial dates can be stored as either 44000 or 44000.0."""
    text = str(value or "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    return number if number.is_finite() else text


def _ref(node: dict, sheet: str) -> _Position | None:
    if node.get("op") != "ref" or node.get("external"):
        return None
    return (node.get("sheet") or sheet).casefold(), node["row"], node["col"]


def _formula(cell: dict, sheet: str) -> dict:
    return (
        _ENGINE.parse(
            str(cell.get("formula_raw") or ""),
            sheet=sheet,
            addr=format_addr(int(cell["col"]), int(cell["row"])),
        ).ast
        or {}
    )


class DateFallbacks:
    """Collect only reported errors and possible IFERROR(DATE(...)) cells.

    Sheet order does not matter. Neither timestamps elsewhere in the book
    nor the apparent age of the dates are evidence about these formulas.
    """

    def __init__(self):
        self._errors: set[_Position] = set()
        self._dates: dict[_Position, tuple[str, set[_Position]]] = {}
        self._columns: dict[tuple[str, int, Decimal | str], set[int]] = defaultdict(set)

    def add(self, cell: dict) -> None:
        formula = cell.get("formula_raw")
        if not formula:
            return
        value = str(cell.get("cached_value") or "")
        if value.startswith("#") and _EXCEL_ERROR.fullmatch(value):
            self._errors.add((str(cell["sheet"]).casefold(), int(cell["row"]), int(cell["col"])))
            return
        if "IFERROR" not in str(formula).upper() or not is_date_format(cell.get("number_format")):
            return
        sheet = str(cell["sheet"]).casefold()
        node = _formula(cell, sheet)
        if node.get("name", "").upper() != "IFERROR" or len(node["args"]) != 2:
            return
        first = node["args"][0]
        if first.get("name", "").upper() != "DATE":
            return
        refs = {ref for arg in first["args"] if (ref := _ref(arg, sheet))}
        if refs:
            self._dates[sheet, int(cell["row"]), int(cell["col"])] = value, refs

    def source_rows(self) -> dict[str, set[int]]:
        """Only rows with a confirmed error need a duplicate-cache check."""
        rows: dict[str, set[int]] = defaultdict(set)
        for (name, row, _), (_, inputs) in self._dates.items():
            if inputs & self._errors:
                rows[name].add(row)
        return rows

    def add_source(self, cell: dict) -> None:
        value = str(cell.get("cached_value") or "")
        if value:
            key = str(cell["sheet"]).casefold(), int(cell["row"]), _cache(value)
            self._columns[key].add(int(cell["col"]))

    def rejects(self, sheet: str, axis: TimeAxis, by_row: dict[int, list[dict]]) -> bool:
        if not self._errors or not self._dates or axis.transposed or len(axis.periods) < 3:
            return False
        cols = [p.col for p in axis.periods]
        if axis.grain not in {"quarter", "year"} or cols[1] - cols[0] <= 1:
            return False
        # Require a complete fallback ladder. A single bad parameter does
        # not invalidate a neighbouring or partly literal calendar.
        cells = by_row[axis.header_row]
        return all(self._fallback(_cell_at(cells, col), sheet.casefold()) for col in cols)

    def _fallback(self, cell: dict | None, sheet: str) -> bool:
        if not cell or not cell.get("formula_raw"):
            return False
        value = str(cell.get("cached_value") or "")
        own = sheet, int(cell["row"]), int(cell["col"])
        node = _formula(cell, sheet)
        target = _ref(node, sheet) or own
        if target in self._dates:
            cached, inputs = self._dates[target]
            return _cache(cached) == _cache(value) and bool(inputs & self._errors)
        if node.get("name", "").upper() != "INDEX" or not node["args"]:
            return False
        # The lookup key is not a data source. Only consider the actual
        # array, and only an error-backed matching cache within that row.
        area = node["args"][0]
        if area.get("op") != "range" or area.get("external") or area.get("named"):
            return False
        start, end = area["start"], area["end"]
        if "col" not in start or "row" not in start or start["row"] != end["row"]:
            return False
        source = (area.get("sheet") or sheet).casefold()
        # Equal dates can be supplied by a literal and a fallback inside
        # the same array. A cached result does not identify the selected
        # column in that case. Do not attempt to evaluate MATCH.
        matches = [
            col
            for col in self._columns.get((source, start["row"], _cache(value)), ())
            if start["col"] <= col <= end["col"]
        ]
        if len(matches) != 1:
            return False
        candidate = self._dates.get((source, start["row"], matches[0]))
        return bool(candidate and candidate[1] & self._errors)
