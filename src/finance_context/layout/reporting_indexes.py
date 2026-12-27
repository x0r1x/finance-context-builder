"""Locate codes and date fields within one explicitly headed table."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from itertools import groupby

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.params import _index_value, _is_index_header
from finance_context.layout.rows import _caption_role, _label_piece
from finance_context.layout.units import is_unit_text


@dataclass
class IndexedTable:
    header: int
    last: int
    codes: set[tuple[int, int]]
    measures: set[int] = field(default_factory=set)
    metadata: dict[int, str] = field(default_factory=dict)


def _date_field(text: str) -> bool:
    """A date is the head of the caption, not a qualifier of a measure."""
    words = re.findall(r"[^\W_]+", text.casefold())
    if not words:
        return False
    # Russian dates take a following genitive and may have an adjective.
    # «Ожидаемая дата оплаты» names a date, «Сумма на дату» does not.
    for word in words:
        if word in {"дата", "даты"}:
            return True
        if not word.endswith(("ая", "яя", "ые", "ие")):
            break
    if words[0] in {"date", "dates"} and words[1:2] == ["of"]:
        return True
    # "Invoice due date" versus "balance as of the due date".
    prepositions = {"as", "at", "by", "for", "from", "of", "on", "since", "through", "to", "until"}
    return words[-1] in {"date", "dates"} and prepositions.isdisjoint(words)


def _field_role(text: str) -> str | None:
    # The date still competes with the report's single year.
    if _date_field(text):
        return "stub"
    return _caption_role(text)


def _may_declare_metadata(raw: str) -> bool:
    if _is_index_header(raw):
        return True
    folded = raw.casefold()
    return ("дат" in folded or "date" in folded) and _date_field(raw)


def _fields(cells, date1904):
    # Avoid decoding dates and classifying every number on wide sheets.
    if not any(
        isinstance(raw := c.get("cached_value"), str)
        and not raw.lstrip()[:1].isdigit()
        and _may_declare_metadata(raw)
        for c in cells
    ):
        return None
    roles = {
        c["col"]: _field_role(text)
        for c in cells
        if not (c.get("hidden") or c.get("formula_raw") or c.get("formula_template"))
        and (text := _text(c, date1904))
    }
    indexes = {col for col, role in roles.items() if role == "index"}
    names = {col for col, role in roles.items() if role == "label"}
    values = {col for col, role in roles.items() if role in {None, "value"}}
    if (indexes or "stub" in roles.values()) and len(names) == 1 and values:
        return indexes, names.pop(), values, roles
    return None


def indexed_tables(by_row: dict[int, list[dict]], date1904: bool) -> list[IndexedTable]:
    """A gap or a section does not change the fields of a continuing report.

    An incomplete line may precede the first amount. Keep its codes tentative
    until the declared fields resume. Otherwise a later list of amounts in
    the old index column would be lost.
    """
    tables = []
    active = None
    pending: set[tuple[int, int]] = set()
    for row in sorted(by_row):
        cells = by_row[row]
        fields = _fields(cells, date1904)
        if fields:
            indexes, name, values, roles = fields
            notes = {col for col, role in roles.items() if role == "note"}
            units = {col for col, role in roles.items() if role == "unit"}
            dates = {col for col, role in roles.items() if role == "stub"}
            metadata = {col: roles[col] for col in indexes | units | dates | notes | {name}}
            active = IndexedTable(row, row, set(), metadata=metadata)
            pending.clear()
            tables.append(active)
            continue
        if active is None:
            continue
        content = {
            c["col"]: c for c in cells
            if c.get("cached_value") not in ("", None)
            or c.get("formula_raw") or c.get("formula_template")
        }
        numeric = {
            col for col, c in content.items()
            if _is_number(_text(c, date1904) or "")
            or ((c.get("formula_raw") or c.get("formula_template"))
                and not c.get("cached_value"))
        }
        if not numeric and not dates.intersection(content):
            # A replacement stub or a new series header ends this table.
            captions = [
                text for col, c in content.items()
                if col not in notes and not c.get("hidden")
                and (text := _text(c, date1904)) and not is_unit_text(text)
            ]
            if len(captions) > 1 or any(_caption_role(t) == "label" for t in captions):
                active = None
            continue
        amounts = values.intersection(numeric)
        for col in notes & numeric:
            if not _index_value(content[col], date1904):
                # A computed or formatted amount under a note caption
                # still needs the ordinary content-based classification.
                active.metadata.pop(col, None)
        codes = {
            (row, col) for col in indexes.intersection(content)
            if _index_value(content[col], date1904)
        }
        named = name in content and bool(_label_piece(content[name], date1904))
        if not named or not amounts:
            # A literal code and the surviving fields must agree. A formula
            # or currency-formatted number in its place is a competing value.
            unit_fields = units.intersection(content)
            if (
                not (codes or (named and dates.intersection(content)))
                or numeric - (indexes | notes | dates | values)
                or any((row, col) not in codes for col in numeric & indexes)
                or any(not is_unit_text(_text(content[c], date1904)) for c in unit_fields)
                or (not named and (name in content or not amounts or not unit_fields))
            ):
                active = None
                continue
            # A trailing blank in a contiguous set of labelled, unit-bearing
            # lines still has a confirmed field layout. Beyond a break, only
            # a later matching measure can establish continuity.
            if not named or not (
                active.measures.intersection(content)
                or (active.measures and row == active.last + 1 and unit_fields)
            ):
                pending.update(codes)
                continue
        active.codes.update(pending)
        pending.clear()
        active.codes.update(codes)
        active.measures.update(amounts)
        active.last = row
    # A date is a neighbouring field only when the table has an independent
    # measure. A schedule whose sole value is a date keeps that value.
    return [
        table for table in tables
        if table.codes or (table.measures and "stub" in table.metadata.values())
    ]


def _prior_field(cell, protected):
    if cell.get("formula_raw") or cell.get("formula_template"):
        return True
    if cell.get("cached_value") in (None, ""):
        return False
    # A merged title occupies its anchor in the column classifier. Its
    # horizontal span over the data fields does not populate those fields.
    return _is_number(str(cell["cached_value"])) or cell["col"] in protected


def parameter_regions(by_row, tables):
    """A params block has one role per column. Split before inferring them."""
    if not tables:
        yield by_row
        return
    cuts = {r for t in tables for r in (t.header, t.last + 1)}
    first = tables[0]
    # Introductory text outside the index and measure fields still
    # belongs to the table. Earlier amounts need independent roles.
    protected = first.measures | {col for _, col in first.codes}
    if not any(
        _prior_field(c, protected)
        for row, cells in by_row.items() if row < first.header
        for c in cells
    ):
        cuts.discard(first.header)
    boundaries = sorted(cuts)
    for _, rows in groupby(sorted(by_row), key=lambda row: bisect_right(boundaries, row)):
        yield {row: by_row[row] for row in rows}
