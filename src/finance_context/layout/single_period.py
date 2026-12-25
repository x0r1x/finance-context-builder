"""Recognize a standalone, explicitly marked, single-period report.

A lone calendar-looking number is not a ruler. Do not loosen the general
two-period requirement. A local reporting field or complementary scenario
flags can establish the calendar role of a single aligned value column.
"""

from __future__ import annotations

import re
from enum import Enum, auto
from typing import NamedTuple

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.format_words import (
    HALF_WORDS,
    MONTH_LABEL_WORDS,
    QUARTER_WORDS,
    STUB_WORDS,
    accepts,
    month_numbers,
)
from finance_context.layout.models import AxisPeriod, TimeAxis
from finance_context.layout.periods import classify_atom, normalize_header
from finance_context.layout.rows import _caption_role, _is_bare_year_text, _label_piece
from finance_context.layout.units import is_unit_text

_ACTUAL = {"actual", "факт"}
_FORECAST = {"forecast", "plan", "прогноз", "план"}
# A caption directly governing the numeric field has higher priority than
# its four-digit shape. Recognize explicit calendar semantics, not ID keywords.
# A subordinate "year" alone could be the vintage/cohort, not the period of
# the measure. Only explicit reporting semantics can resolve an unknown banner.
_REPORTING = {"reporting year", "fiscal year", "financial year", "отчетный год", "финансовый год"}
_YEAR_WORD = re.compile(r"\b(?:years?|fy|год(?:а|у|ы|ов|ом)?)\b", re.IGNORECASE)
_DATE_ROLE = re.compile(r"\b(?:dates?|periods?|дат(?:а|ы|у|е|ой)|период(?:а|ы|у|ов|ом)?)\b")
_CALENDAR_NUMBER = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# Check the time qualifier independently of the subject of the report.
_ANNUAL_FRAME = re.compile(
    r"(?P<title>.+?)\s*"
    r"(?:(?:\bза |\bна |(?<!\d)-\s*|[:–—]\s*)(?:19|20)\d{2}"
    r"(?: (?:(?:отчетный |финансовый )?год|г\.?))?"
    r"|\bfor (?:(?:the )?(?:(?:fiscal |financial |reporting |calendar )?year|fy) )?(?:19|20)\d{2})"
)
_MONTH_ADJECTIVE = re.compile(
    r"(?P<stem>[а-я]+?)(?:ов)?ск(?:ий|ая|ое|ие|их|ой|ую|им|ими|ого|ому|ом)"
)
_YEAR_CAPTIONS = _REPORTING | {
    "year",
    "calendar year",
    "fy",
    "год",
    "календарный год",
}


def _year_caption(cell, date1904):
    text = normalize_header(_text(cell, date1904)) or ""
    caption = text.casefold()
    if not (_formula(cell) or cell.get("hidden")) and caption in _YEAR_CAPTIONS:
        return caption
    return None


def _formula(cell):
    return cell.get("formula_raw") or cell.get("formula_template")


def _content(cells):
    return {c["col"]: c for c in cells if _formula(c) or c.get("cached_value") not in ("", None)}


def _columns(cells, date1904):
    # Only metadata may accompany the three required fields. Resolve roles
    # before comparing positions so notes may be on either side of the year.
    if len(cells) < 3:
        return None
    columns = {}
    for col, cell in cells.items():
        if cell.get("hidden") or cell.get("merge_end_col") or _formula(cell):
            return None
        text = _text(cell, date1904) or ""
        role = _caption_role(text)
        if role == "note":
            continue
        if len(text) == 4 and _is_bare_year_text(text):
            if (cell.get("number_format") or "").casefold() not in {
                "",
                "general",
                "0",
                "0000",
                "@",
            }:
                return None
            role = "year"
        if role not in {"label", "unit", "year"} or role in columns:
            return None
        columns[role] = col
    if len(columns) != 3:
        return None
    name, unit, period = columns["label"], columns["unit"], columns["year"]
    if period <= max(name, unit):
        return None
    return name, unit, period, _text(cells[period], date1904)


class _Evidence(Enum):
    NEEDS_FLAGS = auto()
    REPORTING_FIELD = auto()


class _Heading(NamedTuple):
    row: int
    anchor: int
    end: int
    caption: str | None

    @property
    def is_year(self):
        return self.caption is not None


def _selected_window(text):
    # Existing FCB period atoms, calendar-language terms and month names.
    # "Quarterly accounts" describes a report series; unlike "first quarter"
    # it does not select a quarter. An ordinal/dated window must never be
    # silently promoted to a calendar year because a child field says "Year".
    for token in re.findall(r"[^\W_]+", text):
        atom = classify_atom(token)
        if atom and any(v is not None for v in (atom.quarter, atom.half, atom.month, atom.day)):
            return True
        if (
            accepts(QUARTER_WORDS + HALF_WORDS + MONTH_LABEL_WORDS + STUB_WORDS, token)
            or token in month_numbers()
            or token in {"ttm", "ltm", "ytd", "qtd", "mtd"}
            or re.fullmatch(r"\d{1,2}[mм]", token)
        ):
            return True
        adjective = _MONTH_ADJECTIVE.fullmatch(token)
        if adjective and any(
            adjective["stem"] + suffix in month_numbers() for suffix in ("", "ь", "й")
        ):
            return True
    return False


def _compatible_group(text, year):
    text = (normalize_header(text) or "").casefold()
    years = _CALENDAR_NUMBER.findall(text)
    if (
        _selected_window(text)
        or _DATE_ROLE.search(text)
        or re.search(r"\b\d{1,2}(?:[./]\d{1,2}\b|-\d{1,2}-\d{4}\b)", text)
    ):
        return False
    if not years and not _YEAR_WORD.search(text):
        return True  # An undated group still needs a separately typed leaf.
    if years != [year]:
        return False
    frame = _ANNUAL_FRAME.fullmatch(text)
    # Example: "cohort year for FY 2025" has two time roles, not one.
    return frame is not None and not _YEAR_WORD.search(frame["title"])


def _year_evidence(by_row, order, header, name, unit, period, year, date1904):
    """Check only ancestors of this value column. Overlap alone is not ancestry."""
    owner = None
    needs_reporting_field = False
    for row in order:
        if row == header:
            break
        for start, cell in _content(by_row[row]).items():
            end = cell.get("merge_end_col") or start
            if not start <= period <= end:
                continue
            caption = _year_caption(cell, date1904)
            heading = _Heading(row, start, end, caption)
            # A plain caption may be a group above the *whole* table. Within
            # the value area it names a field instead (e.g. a contract ID);
            # a later "year" is not authority to relabel that field.
            if not heading.is_year:
                text = _text(cell, date1904) or ""
                if heading.anchor > min(name, unit) or not _compatible_group(text, year):
                    # The group may itself name another time dimension. Do not
                    # select *either* year when their relationship is unknown.
                    return None
                needs_reporting_field = True
            if owner and (
                owner.row == row
                or start < owner.anchor
                or end > owner.end
                or (start == owner.anchor and end == owner.end and heading.is_year != owner.is_year)
            ):
                return None
            owner = heading
    if owner is None:
        return _Evidence.NEEDS_FLAGS
    if not owner.is_year or owner.anchor <= max(name, unit) or header - owner.row > 3:
        return None
    if owner.caption in _REPORTING:
        return _Evidence.REPORTING_FIELD
    # A generic "Year" below another dimension might refer to a cohort.
    return None if needs_reporting_field else _Evidence.NEEDS_FLAGS


def _body_rows(by_row, rows, header, columns, evidence, date1904):
    """Collect local rows, leaving textual value slots out of the calendar."""
    name, unit, period, year = columns
    flags = {}
    saw_value = False
    local = set()
    previous = header
    for row in rows:
        cells = _content(by_row[row])
        if not cells:
            continue
        # Distance only bounds the search. Aligned ratios need neither
        # a unit nor a formula, just like the other rows in this band.
        if row - previous - 1 > 4:
            break
        value = cells.get(period)
        # Textual section titles and footnotes are not extra measures.
        # A numeric neighbour or even an uncached formula is a rival source.
        if any(
            _formula(c) or _is_number(_text(c, date1904) or "")
            for col, c in cells.items()
            if col != period
        ):
            return None
        label_text = _text(cells.get(name, {}), date1904) or ""
        text = _text(value, date1904) if value else None
        text = text or ""
        if not value or (not _formula(value) and not _is_number(text)):
            # The anchor of a merged heading may be outside the stub.
            # Check its coverage before treating it as a section or note.
            captions = [
                _text(c, date1904) or ""
                for col, c in cells.items()
                if col == name or col <= period <= (c.get("merge_end_col") or col)
            ]
            if any(
                (_CALENDAR_NUMBER.search(t) or _selected_window(t.casefold()))
                and not _compatible_group(t, year)
                for t in captions
            ):
                break
            if not value or text in {"-", "–", "—"}:
                local.add(row)
            previous = row
            continue
        # A repeated ruler is structural even if a formula supplied the
        # displayed year. Ordinary four-digit amounts retain their labels.
        if _is_bare_year_text(text) and _caption_role(label_text) == "label":
            return None
        local.add(row)
        label = _label_piece(cells[name], date1904) if name in cells else None
        if not label:
            return None
        previous = row
        word = label.strip().casefold()
        if not saw_value and unit not in cells and word in _ACTUAL | _FORECAST:
            role = "actual" if word in _ACTUAL else "forecast"
            if (
                role in flags
                or text not in {"0", "1"}
                or text in flags.values()
                or _formula(value)
                or value.get("hidden")
                or cells[name].get("hidden")
            ):
                return None
            flags[role] = text
            continue
        if unit in cells:
            unit_text = _text(cells[unit], date1904) or ""
            if not (is_unit_text(unit_text) or _caption_role(unit_text) == "unit"):
                return None
        saw_value = True
    if saw_value and (evidence is _Evidence.REPORTING_FIELD or len(flags) == 2):
        return local
    return None


def single_report_axis(sheet, by_row, date1904, hidden_cols):
    ordered = sorted(by_row)
    for index, header in enumerate(ordered):
        cells = _content(by_row[header])
        columns = _columns(cells, date1904)
        if not columns:
            if not all(
                _year_caption(c, date1904) or _label_piece(c, date1904) for c in cells.values()
            ):
                return None
            continue
        name, unit, period, year = columns
        if {name, unit, period} & hidden_cols:
            return None
        evidence = _year_evidence(by_row, ordered, header, name, unit, period, year, date1904)
        if evidence is None:
            return None
        body = _body_rows(by_row, ordered[index + 1 :], header, columns, evidence, date1904)
        if body is None:
            return None
        return body, TimeAxis(
            id=f"{sheet}!r{header}",
            grain="year",
            header_row=header,
            periods=[AxisPeriod(col=period, text=year, period_key=year)],
        )
    return None
