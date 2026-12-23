"""A declared one-time input beside a calendar does not belong to a prior ruler."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.models import Axis, AxisHeader, Block, RowCell
from finance_context.layout.rows import _caption_role
from finance_context.layout.units import is_unit_text

# A semantic type for a value column rather than a word in a metric name.
_SCALAR_HEADERS = frozenset(
    {"единожды", "единовременно", "однократно", "разово", "once", "one-off", "one-time"}
)


def assign_one_time_values(sheet, blocks, found, by_row, date1904):
    """Only explicit scalar columns in a proven local multi-period header.

    Limit the declaration to the next ruler. Only move an existing, uniquely
    named row whose sole measured input is in that column and whose period
    cells are empty. Other tables' inputs, text currency fields, and rows
    with real period values keep their original owners.
    """
    timelines = defaultdict(list)
    for _, axis in found:
        if not axis.transposed:
            timelines[axis.header_row].append({p.col for p in axis.periods})
    declarations = []
    for h, axes in timelines.items():
        # Do not union distinct calendars on a shared header row: the
        # neighbour's units and values cannot disqualify a local scalar.
        lanes = []
        for columns in sorted((c for c in axes if c), key=min):
            if lanes and min(columns) <= max(lanes[-1]):
                lanes[-1].update(columns)
            else:
                lanes.append(set(columns))
        floor = 0
        for cols in lanes:
            stub = [
                c for c in by_row[h] if not c.get("hidden") and floor < int(c["col"]) < min(cols)
            ]
            marks = [
                (int(c["col"]), c["cached_value"].strip())
                for c in stub
                if isinstance(c.get("cached_value"), str)
                and c["cached_value"].strip().casefold() in _SCALAR_HEADERS
            ]
            if len(cols) >= 2 and len(marks) == 1:
                units = {
                    int(c["col"]): c["cached_value"].strip()
                    for c in stub
                    if isinstance(c.get("cached_value"), str)
                    and _caption_role(c["cached_value"]) == "unit"
                }
                end = min(
                    (
                        other
                        for other, following in timelines.items()
                        if other > h and any(cols & axis for axis in following)
                    ),
                    default=float("inf"),
                )
                declarations.append((h, end, floor, cols, *marks[0], units))
            floor = max(cols)
    if not declarations:
        return
    owners = defaultdict(list)
    for block in blocks:
        for row in block.rows:
            owners[row.row].append((block, row))
    moved = defaultdict(list)
    emptied = set()
    for h, end, floor, periods, col, title, unit_schema in declarations:
        for n, candidates in owners.items():
            if not h < n < end:
                continue
            xs = [
                (b, r)
                for b, r in candidates
                if b.kind == "timeline" and floor < (r.label_col or b.label_col) < col
            ]
            if len(xs) != 1:
                continue
            block, row = xs[0]
            label_col = row.label_col or block.label_col
            if not row.label:
                continue
            existing = {int(c["col"]): c for c in by_row[n] if not c.get("hidden")}
            raw = existing.get(col)
            if raw is None or not _is_number(_text(raw, date1904) or ""):
                continue
            # No other data/metadata between this name and the end of its local
            # calendar may be mistaken for another business name or a period.
            if any(
                k != col
                and label_col < k <= max(periods)
                and (c.get("formula_raw") or c.get("formula_template") or _text(c, date1904))
                and (k in periods or not is_unit_text(_text(c, date1904)))
                for k, c in existing.items()
            ):
                continue
            local_units = {
                c.col: c
                for c in row.cells
                if c.role == "unit" and label_col < c.col < min(periods) and c.col != col
            }
            declared_units = {k: v for k, v in unit_schema.items() if label_col < k}
            if declared_units:
                # A neighbouring classification may also look like a currency.
                # Its value cannot override the explicitly named unit field.
                local_units = {}
            for unit_col, caption in declared_units.items():
                if (
                    label_col < unit_col
                    and unit_col != col
                    and unit_col in existing
                    and is_unit_text(_text(existing[unit_col], date1904))
                ):
                    local_units[unit_col] = RowCell(col=unit_col, role="unit", header=caption)
            moved[h, col, title, label_col].append(
                replace(
                    row,
                    cells=[local_units[k] for k in sorted(local_units)]
                    + [RowCell(col=col, role="value", header=title)],
                    excluded_cols=[],
                    kind="fact",
                )
            )
            block.rows.remove(row)
            if not block.rows:
                emptied.add(id(block))
    for (h, col, title, label_col), rows in moved.items():
        identity = f"{sheet}!once{h}c{col}l{label_col}"
        blocks.append(
            Block(
                block_id=identity,
                label_col=label_col,
                kind="params",
                axis=Axis(
                    id=identity,
                    row=h,
                    headers=[AxisHeader(col=col, text=title, role="value", period_key="value")],
                ),
                rows=rows,
            )
        )
    if emptied:
        blocks[:] = [b for b in blocks if id(b) not in emptied]
