"""Recognize a standalone, explicitly marked, single-period report.

A lone calendar-looking number is not a ruler. Do not loosen the general
two-period requirement: this fallback needs the name/unit header, two
complementary actual/forecast flags, and an aligned body on the same sheet.
"""

from __future__ import annotations

import re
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
# A specified period and a confirmed reporting field are independent evidence.
# This bounded grammar recognizes report roles (not arbitrary two-word subjects).
# A named statement may have modifiers and a short "of/on/о" subject.
_WORD = r"[^\W\d_]+"
_REPORT_SUBJECT = re.compile(
    rf"(?:(?:(?:consolidated|financial|annual|management|operating) )*"
    rf"(?:reports?|statements?|results?|summaries|summary|disclosures?|accounts)"
    rf"(?: (?:of|on) {_WORD}(?: {_WORD}){{0,3}})?"
    rf"|(?:(?:финансов[а-я]+|консолидированн[а-я]+|управленческ[а-я]+|операционн[а-я]+"
    rf"|годов[а-я]+) )*"
    rf"(?:отчет(?:ы|ность)?|результаты|итоги|свод(?:ка)?)"
    rf"(?: (?:о|об) {_WORD}(?: {_WORD}){{0,3}})?"
    rf"|(?:total|annual|итогов[а-я]+|суммарн[а-я]+|годов[а-я]+) {_WORD})"
)
_ANNUAL_FRAME = re.compile(
    rf"(?P<title>{_WORD}(?: {_WORD})*) "
    r"(?:за (?:19|20)\d{2}(?: (?:отчетный |финансовый )?год)?"
    r"|for (?:(?:the )?(?:(?:fiscal |financial |reporting |calendar )?year|fy) )?(?:19|20)\d{2})"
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
    if _selected_window(text):
        return False
    if not years and not _YEAR_WORD.search(text):
        return True  # An undated group still needs a separately typed leaf.
    if years != [year]:
        return False
    frame = _ANNUAL_FRAME.fullmatch(text)
    # Example: "cohort year for FY 2025" has two time roles, not one.
    return (
        frame is not None
        and _REPORT_SUBJECT.fullmatch(frame["title"]) is not None
        and not _YEAR_WORD.search(frame["title"])
        and not _DATE_ROLE.search(frame["title"])
    )


def _owns_year(by_row, order, header, name, unit, period, year, date1904):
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
                    return False
                needs_reporting_field = True
            if owner and (
                owner.row == row
                or start < owner.anchor
                or end > owner.end
                or (start == owner.anchor and end == owner.end and heading.is_year != owner.is_year)
            ):
                return False
            owner = heading
    if owner is None:
        return True  # Nothing labels the bare year; the flags/body must still prove it.
    # A group title alone cannot decide the meaning of a field. A local,
    # explicit leaf below it can; never borrow one from the next panel.
    return (
        owner.is_year
        and (not needs_reporting_field or owner.caption in _REPORTING)
        and owner.anchor > max(name, unit)
        and header - owner.row <= 3
    )


def single_report_axis(sheet, by_row, date1904, hidden_cols):
    # Titles may precede this stand-alone table. A second region, or another
    # value next to a title, makes ownership ambiguous: leave normal detection alone.
    flags = {}
    saw_value = False
    header = None
    last_body = None
    previous = None
    ordered = sorted(by_row)
    for row in ordered:
        cells = _content(by_row[row])
        if not cells:
            continue
        if header is None:
            columns = _columns(cells, date1904)
            if columns:
                name, unit, period, year = columns
                if {name, unit, period} & hidden_cols or not _owns_year(
                    by_row, ordered, row, name, unit, period, year, date1904
                ):
                    return None
                header = previous = row
            elif not all(
                _year_caption(cell, date1904) or _label_piece(cell, date1904)
                for cell in cells.values()
            ):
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
