from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date
from functools import cache, lru_cache

from finance_context.excel.a1 import format_addr
from finance_context.excel.dates import is_date_format, serial_to_date
from finance_context.formulas.engine import FormulaEngine

_EXCEL_EPOCH_YEAR = 1900
_FORMULAS = FormulaEngine(locale_hint="en")
_Address = tuple[str, int, int]
_Header = tuple[int, date]
_MAX_SOURCE_DEPTH = 72
_ERRORS = {"#VALUE!", "#REF!", "#NUM!", "#N/A", "#DIV/0!", "#NAME?", "#NULL!"}
_HELPERS = {
    "month": r"(?:служебный |отчетный )?(?:номер )?месяц(?:а)?|month(?: number)?",
    "year": r"(?:служебный |отчетный )?(?:номер )?год(?:а)?|year(?: number)?",
    "flag": r"(?:признак|флаг) (?:отчетности|отчета)|reporting flag",
    "status": r"статус (?:отчетности|отчета)|reporting status",
}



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
        self._read_row = cache(lambda sheet, row: {
            col: (value, fmt, formula) for col, value, fmt, formula in read_row(sheet, row)
        })
        self._names = {name.casefold(): name for name in sheet_names}
        self._dates: dict[tuple[str, int], dict[int, tuple[date, str]]] = {}
        self._epoch_end: dict[tuple[str, int], int] = {}

    def _load_row(self, sheet: str, row: int) -> None:
        dates = {}
        for col, (value, fmt, formula) in self._read_row(sheet, row).items():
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

    def computed_scaffold(self, sheet: str, row: int, headers: tuple[_Header, ...]) -> bool:
        """Require a common erroneous date seed and two neighbouring calendar controls.

        A direct copy or an INDEX can lead to the source controls even if the copy
        itself sits over business-looking inputs. The source and selected cells
        keep their cached values; this method only decides period ownership.
        """
        if headers[0][1].year >= _EXCEL_EPOCH_YEAR + _MAX_SOURCE_DEPTH:
            return False
        seen = set()
        while (sheet, row) not in seen and len(seen) < _MAX_SOURCE_DEPTH:
            columns = [col for col, _ in headers]
            if len(set(columns)) < len(columns):
                return False
            if self._calendar_controls(sheet, row, columns):
                seeds = {
                    self._seed((sheet, row, col), day, set()) for col, day in headers
                }
                if len(seeds) == 1 and None not in seeds:
                    return True
            seen.add((sheet, row))
            destinations = [self._copy((sheet, row, col), day) for col, day in headers]
            if not all(destinations):
                return False
            matches = [addr for addr in destinations if addr is not None]
            if len({addr[:2] for addr in matches}) != 1:
                return False
            sheet, row = matches[0][:2]
            headers = tuple((addr[2], old[1]) for addr, old in zip(matches, headers, strict=True))
        return False

    def _calendar_controls(self, sheet: str, row: int, columns: list[int]) -> bool:
        roles = set()
        for offset in (1, 2):
            cells = self._read_row(sheet, row + offset)
            values = [cells[col][0] for col in columns if col in cells and cells[col][0]]
            if len(values) < 2:
                return False
            labels = [
                re.sub(r"[\s:().-]+", " ", value.casefold().replace("ё", "е")).strip()
                for col, (value, _, formula) in cells.items()
                if col < min(columns) and value and not formula
            ]
            matches = {
                role for role, pattern in _HELPERS.items()
                if any(re.fullmatch(pattern, label) for label in labels)
            }
            if not labels:
                displayed = [col for col in columns if col in cells and cells[col][0]]
                for role, name in (("month", "MONTH"), ("year", "YEAR")):
                    if all(
                        _has_func(_ast(sheet, row + offset, col, cells[col][2] or ""), name)
                        for col in displayed
                    ):
                        matches.add(role)
            if len(matches) != 1:
                return False
            role = matches.pop()
            if role == "flag" and not all(value in {"0", "1", "TRUE", "FALSE"} for value in values):
                return False
            roles.add(role)
        if roles not in ({"month", "year"}, {"flag", "status"}):
            return False
        # A real financial timeline may have MONTH/YEAR helpers too. A labelled
        # value row immediately below them is positive evidence for keeping it.
        for offset in (3, 4):
            cells = self._read_row(sheet, row + offset)
            values = [cells[col] for col in columns if col in cells and cells[col][0]]
            if sum(is_date_format(fmt) for _, fmt, _ in values) >= 2:
                break  # A new ruler starts; do not read its body as ours.
            if len(values) >= 2 and any(value and col < min(columns)
                                        for col, (value, _, _) in cells.items()):
                return False
        return True

    def _cell(self, addr: _Address) -> tuple[str | None, str | None, str | None]:
        sheet, row, col = addr
        name = self._names.get(sheet.casefold())
        cells = self._read_row(name, row) if name else {}
        return cells.get(col, (None, None, None))

    def _copy(self, addr: _Address, day: date) -> _Address | None:
        _, _, formula = self._cell(addr)
        if not formula or not (source := _formula_range(*addr, formula)):
            return None
        name, row, first, last = source
        canonical = self._names.get(name.casefold())
        if not canonical:
            return None
        matches = [
            (canonical, row, col)
            for col, (value, fmt, form) in self._read_row(canonical, row).items()
            if first <= col <= last and value and form and is_date_format(fmt)
            and serial_to_date(value) == day
        ]
        return matches[0] if len(matches) == 1 else None

    def _seed(self, addr: _Address, day: date, trail: set[_Address]) -> _Address | None:
        if addr in trail or len(trail) >= _MAX_SOURCE_DEPTH:
            return None
        value, _, formula = self._cell(addr)
        if not value or not formula or serial_to_date(value) != day:
            return None
        node = _ast(*addr, formula)
        if (
            _EXCEL_EPOCH_YEAR <= day.year <= _EXCEL_EPOCH_YEAR + 2
            and (day.month, day.day) == (1, 1) and _has_func(node, "DATE")
            and any(self._is_fallback(ref) for ref in _date_refs(node, addr[0]))
        ):
            return addr
        seen = trail | {addr}
        if mirror := self._copy(addr, day):
            return self._seed(mirror, day, seen)
        dates = []
        for ref in _date_refs(node, addr[0]):
            raw, fmt, form = self._cell(ref)
            if not raw or not form:
                continue
            source = serial_to_date(raw)
            if (
                source and source <= day and source.year >= day.year - 1
                and (is_date_format(fmt) or _has_func(_ast(*ref, form), "DATE"))
            ):
                dates.append((ref, source))
        if len(dates) != 1:
            return None
        ref, source = dates[0]
        return self._seed(ref, source, seen)

    def _is_fallback(self, addr: _Address) -> bool:
        value, _, formula = self._cell(addr)
        if value != "0" or not formula or not (node := _ast(*addr, formula)):
            return False
        if node.get("name") != "IFERROR" or len(args := node["args"]) != 2:
            return False
        return args[1].get("op") == "num" and args[1]["value"] == 0 and any(
            self._cell(ref)[0] in _ERRORS for ref in _refs(args[0], addr[0])
        )

    def has_later_calendar(self, last: int) -> bool:
        years, literal_years = self._years()
        return not any(_EXCEL_EPOCH_YEAR <= year <= last for year in literal_years) and any(
            year > last and year + 1 in years and year + 2 in years for year in years
        )


@lru_cache(maxsize=1024)
def _ast(sheet: str, row: int, col: int, formula: str) -> dict | None:
    return _FORMULAS.parse(formula, sheet=sheet, addr=format_addr(col, row)).ast


def _children(node: dict) -> list[dict]:
    return [value for value in node.values() if isinstance(value, dict)] + [
        value for value in node.get("args", []) if isinstance(value, dict)
    ]


def _has_func(node: dict | None, name: str) -> bool:
    return bool(node and (node.get("name") == name or any(
        _has_func(child, name) for child in _children(node)
    )))


def _refs(node: dict | None, sheet: str) -> set[_Address]:
    if not node or node.get("external") or node["op"] == "range":
        return set()
    if node["op"] == "ref" and "col" in node and "row" in node:
        return {(node.get("sheet", sheet), node["row"], node["col"])}
    return set().union(*(_refs(child, sheet) for child in _children(node)))


def _date_refs(node: dict | None, sheet: str) -> set[_Address]:
    if not node or node["op"] != "func":
        return set()
    name, args = node["name"], node["args"]
    if name in {"DATE", "EDATE", "EOMONTH"} and args:
        return _refs(args[0], sheet)
    if name == "IF" and len(args) == 3:
        return _date_refs(args[1], sheet) | _date_refs(args[2], sheet)
    if name == "IFERROR" and len(args) == 2:
        return _date_refs(args[0], sheet) | _date_refs(args[1], sheet)
    return set()


def _formula_range(
    sheet: str, row: int, col: int, formula: str,
) -> tuple[str, int, int, int] | None:
    node = _ast(sheet, row, col, formula)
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
