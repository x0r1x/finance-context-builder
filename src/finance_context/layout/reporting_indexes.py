"""Locate literal line codes within one explicitly headed table."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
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


def _fields(cells, date1904):
    # Avoid decoding dates and classifying every number on wide sheets.
    if not any(
        isinstance(raw := c.get("cached_value"), str)
        and not raw.lstrip()[:1].isdigit()
        and _is_index_header(raw)
        for c in cells
    ):
        return None
    roles = {
        c["col"]: _caption_role(text)
        for c in cells
        if not (c.get("hidden") or c.get("formula_raw") or c.get("formula_template"))
        and (text := _text(c, date1904))
    }
    indexes = {col for col, role in roles.items() if role == "index"}
    names = {col for col, role in roles.items() if role == "label"}
    values = {col for col, role in roles.items() if role in {None, "value"}}
    notes = {col for col, role in roles.items() if role == "note"}
    if indexes and len(names) == 1 and values:
        return indexes, names.pop(), values, notes
    return None


def indexed_tables(by_row: dict[int, list[dict]], date1904: bool) -> list[IndexedTable]:
    """A gap or a section does not change the fields of a continuing report.

    Use the occupied name and measure slots to prove continuation. A number
    in the former code slot alone is not evidence that it is still a code.
    """
    tables = []
    active = None
    for row in sorted(by_row):
        cells = by_row[row]
        fields = _fields(cells, date1904)
        if fields:
            indexes, name, values, notes = fields
            active = IndexedTable(row, row, set())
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
        if not numeric:
            # A replacement stub or a new series header ends this table.
            captions = [
                text for col, c in content.items()
                if col not in notes and not c.get("hidden")
                and (text := _text(c, date1904)) and not is_unit_text(text)
            ]
            if len(captions) > 1 or any(_caption_role(t) == "label" for t in captions):
                active = None
            continue
        if name not in content or not _label_piece(content[name], date1904):
            active = None
            continue
        if not values.intersection(numeric):
            active = None
            continue
        active.last = row
        active.codes.update(
            (row, col) for col in indexes.intersection(content)
            if _index_value(content[col], date1904)
        )
    return [table for table in tables if table.codes]


def parameter_regions(by_row, tables, timeline_header):
    """A params block has one role per column. Split before inferring them."""
    boundaries = sorted({r for t in tables for r in (t.header, t.last + 1)})
    for _, rows in groupby(sorted(by_row), key=lambda row: bisect_right(boundaries, row)):
        region = {row: by_row[row] for row in rows}
        if timeline_header not in region:
            yield region
