"""Recognize a standalone, explicitly marked, single-period report.

A lone calendar-looking number is not a ruler. Do not loosen the general
two-period requirement. A local reporting field or complementary scenario
flags can establish the calendar role of a single aligned value column.
"""

from __future__ import annotations

import re
from enum import Enum, auto
from typing import NamedTuple

from finance_context.excel.a1 import format_addr
from finance_context.formulas.engine import FormulaEngine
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
from finance_context.layout.params import _index_section, _index_value
from finance_context.layout.periods import classify_atom, normalize_header
from finance_context.layout.rows import (
    _calendar_caption,
    _caption_role,
    _is_bare_year_text,
    _is_category_field,
    _label_piece,
)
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
_YEAR_FORMATS = {"", "general", "0", "0000", "@"}
_DATE_PAIR = re.compile(r"\b\d{1,2}([./‐‑–-])\d{1,2}(?:\1\d{2,4})?\b")
_INTERVAL_LINK = re.compile(r"\s*(?:[‐‑‒–—−-]|to|through|thru|until|по|до)\s*")
_DATE_PREPOSITION = re.compile(
    r"\b(?:с|со|по|на|к|до|от|за|from|to|at|through|thru|until|by|as of|on|ending|ended)\s*$"
)
# NFKC turns the numero sign into No. Identifiers can look like month/day.
_IDENTIFIER = re.compile(
    r"(?:[#№]|\b(?:no\.?|id|number|номер|код|объект(?:ы|а|ов|ам)?|"
    r"units?|sites?|plants?|buildings?|projects?))\s*$"
)
_LIST_MARKER = re.compile(r"^(?:\d+\.(?=\s)|\d+\)|\[\d+\]|\(\d+\))\s*")
_NOTE_START = re.compile(
    r"^(?:[*†‡]|(?:прим|примечани[ея]|комментари[ий]|источник|"
    r"(?:foot)?notes?|comments?|sources?)\b)"
)
_NOTES_SECTION = re.compile(r"^(?:примечания (?:к|по|за)|notes (?:to|on|for))\b")
_REFERENCE = re.compile(r"^справочно\b")
_TIME_QUALIFIER = re.compile(r"\b(?:за|на|с|по|for|as of|through)\s+")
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
    # before comparing positions so indexes and notes may move with the stub.
    if len(cells) < 3:
        return None
    columns = {}
    for col, cell in cells.items():
        if cell.get("hidden") or cell.get("merge_end_col") or _formula(cell):
            return None
        text = _text(cell, date1904) or ""
        role = _caption_role(text)
        if role in {"note", "index"}:
            continue
        if len(text) == 4 and _is_bare_year_text(text):
            if (cell.get("number_format") or "").casefold() not in _YEAR_FORMATS:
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
    if re.search(r"\b\d{1,2}\s*(?:мес|mos?)\b", text):
        return True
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


def _dated_window(text):
    previous_end = None
    for pair in _DATE_PAIR.finditer(text):
        before = text[: pair.start()]
        if _IDENTIFIER.search(before):
            previous_end = None
            continue
        # Two endpoints joined into an interval are evidence even without
        # a preposition, including a window in parentheses after a title.
        if previous_end is not None and _INTERVAL_LINK.fullmatch(before[previous_end:]):
            return True
        previous_end = pair.end()
        # A hyphen also denotes a range of numbers. A time preposition
        # or a third date component resolves the ambiguity.
        sep = pair[1]
        if sep in "./" or pair[0].count(sep) > 1 or _DATE_PREPOSITION.search(before):
            return True
    return False


def _compatible_group(text, year):
    text = (normalize_header(text) or "").casefold()
    years = _CALENDAR_NUMBER.findall(text)
    if _selected_window(text) or _DATE_ROLE.search(text) or _dated_window(text):
        return False
    if not years and not _YEAR_WORD.search(text):
        return True  # An undated group still needs a separately typed leaf.
    if years != [year]:
        return False
    frame = _ANNUAL_FRAME.fullmatch(text)
    # Example: "cohort year for FY 2025" has two time roles, not one.
    return frame is not None and not _YEAR_WORD.search(frame["title"])


def _year_evidence(by_row, order, header, name, unit, period, year, date1904):
    """Ownership requires coverage. A conflicting title only needs to be in the header."""
    owner = None
    needs_reporting_field = False
    for row in order:
        cells = _content(by_row[row])
        for start, cell in cells.items():
            end = cell.get("merge_end_col") or start
            text = _text(cell, date1904) or ""
            if _is_number(text) and not _is_bare_year_text(text):
                continue  # A preceding amount cannot be a field caption.
            if not start <= period <= end:
                # An offset heading can constrain the time window, but
                # cannot declare the field's role without covering it.
                if not cell.get("hidden") and _new_heading(text, year, side=start > period):
                    return None
                continue
            caption = _year_caption(cell, date1904)
            heading = _Heading(row, start, end, caption)
            # A plain caption may be a group above the *whole* table. Within
            # the value area it names a field instead (e.g. a contract ID);
            # a later "year" is not authority to relabel that field.
            if not heading.is_year:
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


def _new_heading(text, year, *, inline=False, side=False):
    text = (normalize_header(text) or "").casefold()
    marker = _LIST_MARKER.match(text)
    if marker:
        text = text[marker.end() :]
    # "Note: ..." still explains a calculation when merged across the table.
    # "Notes to ..." introduces a section. Its period can conflict with the
    # current one without supplying a valid annual title for a new axis.
    if (_NOTE_START.match(text) or (marker and inline)) and not _NOTES_SECTION.match(text):
        return False
    window = _selected_window(text) or _dated_window(text)
    # "Справочно" qualifies either an aside (e.g. an issue year) or a
    # section with its own time frame. "на уровне" does not select a year.
    if _REFERENCE.match(text):
        if not any(
            window or _CALENDAR_NUMBER.match(text, qualifier.end())
            for qualifier in _TIME_QUALIFIER.finditer(text)
        ):
            return False
    # A role (e.g. "Year chosen") can qualify a neighbour to the right.
    # A specific year or window is meaningful even outside the label field.
    timed = _CALENDAR_NUMBER.search(text) or (
        not (side or inline) and (_YEAR_WORD.search(text) or _DATE_ROLE.search(text))
    )
    return window or bool(timed and not _compatible_group(text, year))


def _repeated_ruler(value, text, label, unit, header, date1904):
    if not (_is_bare_year_text(text) or (not text and _formula(value))):
        return False
    # An actual unit marks a measure even when the amount resembles a year.
    if unit:
        return _caption_role(_text(unit, date1904) or "") == "unit"
    if _caption_role(label) == "label":
        return True
    category = (
        value.get("number_format") or ""
    ).casefold() in _YEAR_FORMATS and _is_category_field(label)
    if not value.get("formula_raw"):
        return category and _is_bare_year_text(text)
    # Custom stubs need no vocabulary when the formula derives the new
    # heading from the year itself. An unrelated body formula is not evidence.
    sheet = value["sheet"]
    source = format_addr(value["col"], header)
    target = f"{sheet}!{source}".casefold()
    single_cell = f"{target}:{source.casefold()}"
    addr = format_addr(value["col"], value["row"])
    parsed = FormulaEngine().parse(value["formula_raw"], sheet=sheet, addr=addr)
    if category and parsed.ast and parsed.ast.get("op") == "num":
        return _is_bare_year_text(str(parsed.ast["value"]))
    return bool(parsed.edges) and all(
        not e.unresolved and (e.target or "").casefold() in {target, single_cell}
        for e in parsed.edges
    )


def _body_rows(by_row, rows, header, columns, evidence, date1904, indexed_end):
    """Collect local rows, leaving textual value slots out of the calendar."""
    name, unit, period, year = columns
    roles = {c["col"]: _caption_role(_text(c, date1904) or "") for c in by_row[header]}
    flags = {}
    saw_value = False
    local = set()
    ruler = None
    new_section = None
    previous = header
    for row in rows:
        cells = _content(by_row[row])
        if not cells:
            continue
        # Distance only bounds the search. Aligned ratios need neither
        # a unit nor a formula, just like the other rows in this band.
        if indexed_end is not None:
            if row > indexed_end:
                break
        elif row - previous - 1 > 4:
            break
        value = cells.get(period)
        text = (_text(value, date1904) or "") if value else ""
        measure = bool(value and (_formula(value) or _is_number(text)))
        indexed = False
        # Textual section titles and footnotes are not extra measures.
        # A numeric neighbour or even an uncached formula is a rival source.
        for col, cell in cells.items():
            if col == period:
                continue
            if roles.get(col) == "index":
                if _index_section(cell, cells.values(), roles, date1904):
                    continue
                if not _index_value(cell, date1904):
                    return None
                indexed = indexed_end is not None
                if name not in cells and not indexed:
                    return None
                continue
            if (
                indexed_end is not None and roles.get(col) == "note"
                and _index_value(cell, date1904)
            ):
                continue
            other = _text(cell, date1904) or ""
            if _formula(cell) or _is_number(other):
                return None
            if measure and not roles.get(col) and _calendar_caption(other):
                return None
        label_text = _text(cells.get(name, {}), date1904) or ""
        if indexed and name not in cells:
            # Keep a gap in the published series. Neither a unit nor a
            # code supplies the missing name of this particular measure.
            previous = row
            continue
        if not measure:
            # Section headings can be indented independently of the row
            # label, with a unit or note beside them. Numbered inline text
            # in the value slot can instead be a footnote.
            if any(
                _new_heading(
                    _text(c, date1904),
                    year,
                    inline=col == period,
                )
                for col, c in cells.items()
                if roles.get(col) != "note" and not c.get("hidden")
                and not (roles.get(col) == "index" and _index_value(c, date1904))
            ):
                # A different reporting window ends the year, even when
                # the same item, unit and amount fields continue below.
                if indexed_end is not None:
                    new_section = row
                break
            if not value or text in {"-", "–", "—"}:
                local.add(row)
            previous = row
            continue
        if _repeated_ruler(value, text, label_text, cells.get(unit), header, date1904):
            ruler = (row, period)
            break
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
        return local, ruler, new_section
    return None


def _after_measures(by_row, ordered, start, end, columns, date1904):
    """Rows of an earlier rejected table cannot be captions of the next one."""
    name, unit, period, _ = columns
    for i in range(end - 1, start - 1, -1):
        cells = _content(by_row[ordered[i]])
        value = cells.get(period)
        if not value or name not in cells or not _label_piece(cells[name], date1904):
            continue
        text = _text(value, date1904) or ""
        if _formula(value) or _is_number(text) or text in {"-", "–", "—"}:
            if unit not in cells or is_unit_text(_text(cells[unit], date1904)):
                return i + 1
    return start


def single_report_axis(sheet, by_row, date1904, hidden_cols, indexed_ends):
    ordered = sorted(by_row)
    # A failed candidate is a local boundary. Do not let its amounts,
    # headings or scenario flags qualify the next table.
    candidates = [
        (index, columns)
        for index, row in enumerate(ordered)
        if len(by_row[row]) >= 3 and (columns := _columns(_content(by_row[row]), date1904))
    ]
    start = 0
    for i, (index, columns) in enumerate(candidates):
        header = ordered[index]
        if i:
            start = _after_measures(by_row, ordered, start, index, candidates[i - 1][1], date1904)
        ancestors = ordered[start:index]
        start = index + 1
        name, unit, period, year = columns
        if {name, unit, period} & hidden_cols:
            continue
        evidence = _year_evidence(by_row, ancestors, header, name, unit, period, year, date1904)
        if evidence is None:
            continue
        end = candidates[i + 1][0] if i + 1 < len(candidates) else len(ordered)
        body = _body_rows(
            by_row, ordered[start:end], header, columns, evidence, date1904,
            indexed_ends.get(header),
        )
        if body is None:
            continue
        if end < len(ordered):
            return None  # A proved report followed by a competing ruler is not standalone.
        rows, ruler, new_section = body
        return (
            rows,
            ruler,
            new_section,
            TimeAxis(
                id=f"{sheet}!r{header}",
                grain="year",
                header_row=header,
                periods=[AxisPeriod(col=period, text=year, period_key=year)],
            ),
        )
    return None
