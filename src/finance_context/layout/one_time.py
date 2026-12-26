"""A one-time value is a typed field of a particular physical calendar header."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace

from finance_context.layout.cells import _is_number, _populated, _text
from finance_context.layout.models import Axis, AxisHeader, Block, RowCell
from finance_context.layout.rows import _caption_role, _outline_level
from finance_context.layout.units import is_measure_value, is_unit_text

_SCALAR_HEADERS = frozenset(
    {"единожды", "единовременно", "однократно", "разово", "once", "one-off", "one-time"}
)


def is_one_time_header(text: str) -> bool:
    return text.strip().casefold() in _SCALAR_HEADERS


@dataclass(frozen=True)
class OneTimeField:
    header: int
    column: int
    title: str
    periods: frozenset[int]
    units: tuple[tuple[int, str], ...]
    notes: frozenset[int] = frozenset()

    def single_value(self, cells, label_col, date1904):
        """The field is populated; the named row has no other input in its own lane."""
        if not 0 < label_col < self.column:
            return False
        declared = dict(self.units)
        present = False
        for cell in cells:
            k = int(cell["col"])
            if k not in declared and not label_col < k <= max(self.periods):
                continue
            if k in self.periods and _populated(cell):
                # Hidden periods and formulas lacking a cache are not empty
                # cells. Preserve the ordinary timeline and its evidence.
                return False
            if cell.get("hidden"):
                continue
            value = _text(cell, date1904)
            if k == self.column:
                present = _is_number(value or "")
            elif k in self.notes and value and not _is_number(str(cell["cached_value"])):
                # A text note in this table is neither a second input nor
                # a measure. Numeric cells and uncached formulas still veto.
                continue
            elif value or cell.get("formula_raw") or cell.get("formula_template"):
                # Only an explicit unit field can qualify a longer description.
                if not (is_measure_value(value) if k in declared else is_unit_text(value)):
                    return False
        return present

    def value_row(self, row, cells, label_col, date1904):
        if not row.label or not self.single_value(cells, label_col, date1904):
            return None
        declared = dict(self.units)
        if declared:
            units = [
                RowCell(col=k, role="unit", header=declared[k])
                for c in cells
                if (k := int(c["col"])) in declared
                and not c.get("hidden")
                and is_measure_value(_text(c, date1904))
            ]
        else:
            units = [
                c
                for c in row.cells
                if c.role == "unit"
                and label_col < c.col < min(self.periods)
                and c.col != self.column
                and c.col not in self.notes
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
    marks = [(k, v) for k, v in stub.items() if is_one_time_header(v)]
    if len(marks) != 1:
        return None
    col, mark = marks[0]
    roles = {k: _caption_role(v) for k, v in stub.items()}
    units = tuple((k, stub[k]) for k, role in roles.items() if role == "unit")
    notes = frozenset(k for k, role in roles.items() if role == "note")
    # Every actual/forecast ruler attached to this owner has a claim.
    # A scalar-only projection may never remove a populated period on a
    # later ruler. Independent tables have already been partitioned.
    return OneTimeField(h, col, mark, frozenset(columns), units, notes)


def _physical_scope(row, rows, local, field, own):
    """Retain verifiable local section ancestors of a split supplemental value.

    Layout parent ids refer to physical sheet rows, not list indices in the
    supplemental block. The regular layout may infer an abstract predecessor
    from empty amounts alone. Require positive hierarchy or heading geometry,
    not mere adjacency, when crossing from one block to another.
    """
    child = row
    ancestors = []
    seen = {row.row}
    while child.parent_row is not None and child.parent_row not in seen:
        parent = rows.get(child.parent_row)
        if parent is None:
            break
        seen.add(parent.row)
        sources = local.get(parent.row, ())
        name = next((c for c in sources if int(c["col"]) == parent.label_col), {})
        child_name = next(
            (c for c in local.get(child.row, ()) if int(c["col"]) == child.label_col), {}
        )
        band = name.get("merge_end_col") or 0
        explicitly_grouped = (
            int(band) >= field.column > (parent.label_col or 0)
            or parent.indent < child.indent
            or _outline_level(name) < _outline_level(child_name)
        )
        measured = any(
            (int(c["col"]) in field.periods or int(c["col"]) == field.column)
            and _populated(c)
            for c in sources
        )
        if parent.row in own or (parent.kind == "abstract" and explicitly_grouped and not measured):
            ancestors.append(parent)
        child = parent
    path = [p.label for p in reversed(ancestors) if p.label in row.section_path]
    return replace(row, parent_row=ancestors[0].row if ancestors else None, section_path=path)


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
        original = {row.row: row for row in data_rows}
        members = {row.row for row in rows}
        rows = [_physical_scope(row, original, local, field, members) for row in rows]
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
