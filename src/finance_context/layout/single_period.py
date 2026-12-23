"""Recognize a standalone, explicitly marked, single-period report.

A lone calendar-looking number is not a ruler. Do not loosen the general
two-period requirement: this fallback needs the name/unit header, two
complementary actual/forecast flags, and an aligned body on the same sheet.
"""

from __future__ import annotations

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.models import AxisPeriod, TimeAxis
from finance_context.layout.rows import _caption_role, _is_bare_year_text, _label_piece
from finance_context.layout.units import is_unit_text

_ACTUAL = {"actual", "факт"}
_FORECAST = {"forecast", "plan", "прогноз", "план"}


def _formula(cell):
    return cell.get("formula_raw") or cell.get("formula_template")


def _content(cells):
    return {c["col"]: c for c in cells if _formula(c) or c.get("cached_value") not in ("", None)}


def _columns(cells, date1904):
    if len(cells) != 3:
        return None
    left, right, period = sorted(cells)
    columns = {_caption_role(_text(cells[c], date1904) or ""): c for c in (left, right)}
    year = _text(cells[period], date1904) or ""
    fmt = cells[period].get("number_format")
    if (
        set(columns) != {"label", "unit"}
        or len(year) != 4
        or not _is_bare_year_text(year)
        or (fmt or "").casefold() not in {"", "general", "0", "0000", "@"}
        or any(c.get("hidden") or c.get("merge_end_col") or _formula(c) for c in cells.values())
    ):
        return None
    return columns["label"], columns["unit"], period, year


def single_report_axis(sheet, by_row, date1904, hidden_cols):
    # Titles may precede this stand-alone table. A second region, or another
    # value next to a title, makes ownership ambiguous: leave normal detection alone.
    flags = {}
    saw_value = False
    header = None
    last_body = None
    previous = None
    for row in sorted(by_row):
        cells = _content(by_row[row])
        if not cells:
            continue
        if header is None:
            columns = _columns(cells, date1904)
            if columns:
                name, unit, period, year = columns
                if {name, unit, period} & hidden_cols:
                    return None
                header = previous = row
            elif len(cells) != 1 or not _label_piece(next(iter(cells.values())), date1904):
                return None
            continue
        # A distant row cannot borrow the report label or its period.
        if row - previous > 3:
            return None
        previous = row
        if len(flags) < 2:
            if set(cells) != {name, period} or any(
                _formula(c) or c.get("hidden") for c in cells.values()
            ):
                return None
            word = (_text(cells[name], date1904) or "").strip().casefold()
            role = "actual" if word in _ACTUAL else "forecast" if word in _FORECAST else ""
            bit = _text(cells[period], date1904)
            if not role or role in flags or bit not in {"0", "1"} or bit in flags.values():
                return None
            flags[role] = bit
            continue
        # No other block after the body; a second group after a blank is not
        # implicitly owned by the year. A formula counts even without cached value.
        if last_body is not None and row != last_body + 1:
            return None
        if set(cells) not in ({name, unit}, {name, unit, period}):
            return None
        unit_text = _text(cells[unit], date1904) or ""
        if not _label_piece(cells[name], date1904) or not (
            is_unit_text(unit_text) or _caption_role(unit_text) == "unit"
        ):
            return None
        if value := cells.get(period):
            if not (_formula(value) or _is_number(_text(value, date1904) or "")):
                return None
            saw_value = True
        last_body = row
    if not saw_value:
        return None
    return [header], TimeAxis(
        id=f"{sheet}!r{header}",
        grain="year",
        header_row=header,
        periods=[AxisPeriod(col=period, text=year, period_key=year)],
    )
