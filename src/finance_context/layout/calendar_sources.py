from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date
from functools import cache

from finance_context.excel.a1 import format_addr
from finance_context.excel.dates import is_date_format, serial_to_date
from finance_context.formulas.engine import FormulaEngine

_EXCEL_EPOCH_YEAR = 1900
_FORMULAS = FormulaEngine(locale_hint="en")


def calendar_years(
    cells: Iterable[tuple[str | None, str | None, str | None]], date1904: bool
) -> tuple[set[int], set[int]]:
    years: set[int] = set()
    literal_years: set[int] = set()
    for value, number_format, formula in cells:
        if value is None or not is_date_format(number_format):
            continue
        day = serial_to_date(value, date1904=date1904)
        if day is not None:
            years.add(day.year)
            if not formula:
                literal_years.add(day.year)
    return years, literal_years


class CalendarSources:
    """Read only the upstream rows needed to identify copied calendar scaffolds."""

    def __init__(
        self,
        years: Callable[[], tuple[set[int], set[int]]],
        read_row: Callable[[str, int], Iterable[tuple[int, str | None, str | None, str | None]]],
        sheet_names: Iterable[str],
    ) -> None:
        self._years = cache(years)
        self._read_row = read_row
        self._names = {name.casefold(): name for name in sheet_names}
        self._dates: dict[tuple[str, int], dict[int, tuple[date, str]]] = {}
        self._epoch_end: dict[tuple[str, int], int] = {}

    def _load_row(self, sheet: str, row: int) -> None:
        dates = {}
        for col, value, fmt, formula in self._read_row(sheet, row):
            if formula and value is not None and is_date_format(fmt):
                day = serial_to_date(value)
                if day is not None and (day.month, day.day) == (12, 31):
                    dates[col] = (day, formula)
        years = {day.year for day, _ in dates.values()}
        end = _EXCEL_EPOCH_YEAR - 1
        while end + 1 in years:
            end += 1
        self._dates[sheet, row] = dates
        self._epoch_end[sheet, row] = end if end >= _EXCEL_EPOCH_YEAR + 2 else 0

    def epoch_origin(
        self, sheet: str, row: int, col: int, formula: str, day: date,
    ) -> tuple[str, int] | None:
        """Follow a reference or an INDEX's data range, checking the cached date at each hop."""
        visited = {(sheet, row, col)}
        while source := _formula_range(sheet, row, col, formula):
            name, source_row, first, last = source
            source_sheet = self._names.get(name.casefold())
            if source_sheet is None:
                return None
            key = (source_sheet, source_row)
            if key not in self._dates:
                self._load_row(*key)
            matches = [
                (source_col, source_formula)
                for source_col, (source_day, source_formula) in self._dates[key].items()
                if first <= source_col <= last and source_day == day
            ]
            if not matches:
                return None
            if day.year <= self._epoch_end[key]:
                return key
            if len(matches) != 1:
                return None
            col, formula = matches[0]
            sheet, row = key
            if (sheet, row, col) in visited:
                return None
            visited.add((sheet, row, col))
        return None

    def has_later_calendar(self, last: int) -> bool:
        years, literal_years = self._years()
        return not any(_EXCEL_EPOCH_YEAR <= year <= last for year in literal_years) and any(
            year > last and year + 1 in years and year + 2 in years for year in years
        )


def _formula_range(
    sheet: str, row: int, col: int, formula: str,
) -> tuple[str, int, int, int] | None:
    node = _FORMULAS.parse(formula, sheet=sheet, addr=format_addr(col, row)).ast
    if not node:
        return None
    if node["op"] == "ref" and not node.get("external"):
        return node.get("sheet", sheet), node["row"], node["col"], node["col"]
    if node["op"] != "func" or node["name"] != "INDEX" or not node["args"]:
        return None
    source = node["args"][0]
    if source["op"] != "range" or source.get("external"):
        return None
    start, end = source.get("start", {}), source.get("end", {})
    row = start.get("row")
    if row is None or row != end.get("row") or "col" not in start or "col" not in end:
        return None
    return source.get("sheet", sheet), row, start["col"], end["col"]
