"""A one-time value is a typed field of a particular physical calendar header."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.models import Axis, AxisHeader, Block, RowCell
from finance_context.layout.rows import _caption_role
from finance_context.layout.units import is_unit_text

_SCALAR_HEADERS = frozenset(
    {"единожды", "единовременно", "однократно", "разово", "once", "one-off", "one-time"}
)


@dataclass(frozen=True)
class OneTimeField:
    header: int
    column: int
    title: str
    periods: frozenset[int]
    units: tuple[tuple[int, str], ...]

    def single_value(self, cells, label_col, date1904):
        """The field is populated; the named row has no other input in its own lane."""
        if not 0 < label_col < self.column:
            return False
        present = False
        for cell in cells:
            k = int(cell["col"])
            if not label_col < k <= max(self.periods):
                continue
            if k in self.periods and (
                cell.get("cached_value") not in (None, "")
                or cell.get("formula_raw")
                or cell.get("formula_template")
            ):
                # Hidden periods and formulas lacking a cache are not empty
                # cells. Preserve the ordinary timeline and its evidence.
                return False
            if cell.get("hidden"):
                continue
            value = _text(cell, date1904)
            if k == self.column:
                present = _is_number(value or "")
            elif (value or cell.get("formula_raw") or cell.get("formula_template")) and (
                k in self.periods or not is_unit_text(value)
            ):
                return False
        return present

    def value_row(self, row, cells, label_col, date1904):
        if not row.label or not self.single_value(cells, label_col, date1904):
            return None
        declared = {k: title for k, title in self.units if k > label_col}
        if declared:
            units = [
                RowCell(col=k, role="unit", header=declared[k])
                for c in cells
                if (k := int(c["col"])) in declared
                and not c.get("hidden")
                and is_unit_text(_text(c, date1904))
            ]
        else:
            units = [
                c
                for c in row.cells
                if c.role == "unit"
                and label_col < c.col < min(self.periods)
                and c.col != self.column
            ]
        return replace(
            row,
            cells=[
                *sorted(units, key=lambda c: c.col),
                RowCell(col=self.column, role="value", header=self.title),
            ],
            excluded_cols=[],
            kind="fact",
        )


def declared_field(group, columns, local):
    """Only an unambiguous declaration in this group's own physical header."""
    headers = {a.header_row for _, a in group}
    if len(headers) != 1 or len(columns) < 2:
        return None
    (h,) = headers
    stub = {
        int(c["col"]): c["cached_value"].strip()
        for c in local.get(h, ())
        if not c.get("hidden")
        and int(c["col"]) < min(columns)
        and isinstance(c.get("cached_value"), str)
    }
    marks = [(k, v) for k, v in stub.items() if v.casefold() in _SCALAR_HEADERS]
    if len(marks) != 1:
        return None
    col, mark = marks[0]
    units = tuple((k, v) for k, v in stub.items() if _caption_role(v) == "unit")
    # Every actual/forecast ruler attached to this owner has a claim.
    # A scalar-only projection may never remove a populated period on a
    # later ruler. Independent tables have already been partitioned.
    return OneTimeField(h, col, mark, frozenset(columns), units)


def split_one_time_rows(sheet, field, data_rows, local, default_label, date1904, permitted):
    """Project only proven rows of the already selected group, before axis sharing."""
    if field is None:
        return data_rows, []
    retained = []
    typed = defaultdict(list)
    for row in data_rows:
        label_col = row.label_col or default_label
        scalar = (
            field.value_row(row, local.get(row.row, ()), label_col, date1904)
            if row.row in permitted
            else None
        )
        if scalar is None:
            retained.append(row)
        else:
            typed[label_col].append(scalar)
    blocks = []
    for label_col, rows in typed.items():
        # A scalar block cannot inherit a hierarchy edge to a row in a
        # different calendar block; in particular two peer assumptions are
        # not parent/child merely because the timeline parser nested them.
        member_rows = {row.row for row in rows}
        rows = [
            replace(row, parent_row=None, section_path=[])
            if row.parent_row is not None and row.parent_row not in member_rows
            else row
            for row in rows
        ]
        ident = f"{sheet}!once{field.header}c{field.column}l{label_col}"
        blocks.append(
            Block(
                block_id=ident,
                label_col=label_col,
                kind="params",
                rows=rows,
                axis=Axis(
                    id=ident,
                    row=field.header,
                    headers=[
                        AxisHeader(
                            col=field.column, text=field.title, role="value", period_key="value"
                        )
                    ],
                ),
            )
        )
    return retained, blocks
