"""A declared one-time input beside a calendar does not belong to a prior ruler."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import replace

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.models import Axis, AxisHeader, Block, RowCell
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
    periods = defaultdict(set)
    for _, axis in found:
        if not axis.transposed:
            periods[axis.header_row].update(p.col for p in axis.periods)
    headers = sorted(periods)
    if not headers:
        return
    declarations = {}
    for h in headers:
        cols = periods[h]
        if len(cols) < 2:
            continue
        # If another calendar occupies the column on the same header it
        # cannot be a neutral scalar. Scope has already been partitioned.
        candidates = [
            (int(c["col"]), str(c["cached_value"]).strip())
            for c in by_row[h]
            if not c.get("hidden")
            and isinstance(c.get("cached_value"), str)
            and c["cached_value"].strip().casefold() in _SCALAR_HEADERS
            and int(c["col"]) < min(cols)
        ]
        if len(candidates) == 1:
            declarations[h] = candidates[0]
    if not declarations:
        return
    owners = defaultdict(list)
    for block in blocks:
        for row in block.rows:
            owners[row.row].append((block, row))
    moved = defaultdict(list)
    emptied = set()
    for n, candidates in owners.items():
        i = bisect_right(headers, n) - 1
        if i < 0 or headers[i] == n or headers[i] not in declarations:
            continue
        h = headers[i]
        col, title = declarations[h]
        xs = [
            (b, r)
            for b, r in candidates
            if b.kind == "timeline" and (r.label_col or b.label_col) < col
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
            and label_col < k <= max(periods[h])
            and (c.get("formula_raw") or c.get("formula_template") or _text(c, date1904))
            and (k in periods[h] or not is_unit_text(_text(c, date1904)))
            for k, c in existing.items()
        ):
            continue
        moved[h, col, title, label_col].append(
            replace(
                row,
                cells=[c for c in row.cells if c.role == "unit" and c.col != col]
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
