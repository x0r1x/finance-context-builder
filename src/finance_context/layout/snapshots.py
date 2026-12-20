"""Local measures under a single merged date, beside undated amount lists."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from finance_context.excel.a1 import index_to_col
from finance_context.layout.cells import _cell_at, _is_number, _text
from finance_context.layout.format_words import is_entry_instruction
from finance_context.layout.models import (
    Axis,
    AxisHeader,
    AxisPeriod,
    Block,
    LayoutRow,
    RowCell,
    TimeAxis,
)
from finance_context.layout.periods import calendar_position, classify_header, is_calendar_hit
from finance_context.layout.resolve import project_axis
from finance_context.layout.rows import (
    _CHECK,
    _SERVICE_MARK,
    _aggregate_ast,
    _label_piece,
    _vertical_aggregate_rows,
)
from finance_context.layout.units import is_unit_text


def _name(cell, date1904):
    text = _label_piece(cell, date1904) if cell else None
    if (
        not text or is_unit_text(text) or is_entry_instruction(text)
        or _SERVICE_MARK.fullmatch(text.strip())
        or _CHECK.search(text)
    ):
        return None
    return text


def _number(cell, date1904):
    return cell and _is_number(_text(cell, date1904) or "")


def _measures(by_row, heading, first, last, date1904):
    """Require distinct captions, a section, and repeated name / unit / amount rows."""
    captions = by_row.get(heading, [])
    fields = [
        _name(_cell_at(captions, col), date1904)
        for col in range(first, last + 1)
    ]
    if not all(fields) or len({s.casefold() for s in fields}) != len(fields):
        return None
    title = max(
        (c for c in captions if int(c["col"]) < first and _text(c, date1904)),
        key=lambda c: int(c["col"]), default=None,
    )
    section = _name(title, date1904)
    if not section:
        return None
    label_col = int(title["col"])
    body = []
    complete = 0
    n = heading + 1
    while n in by_row:
        cells = by_row[n]
        label = _cell_at(cells, label_col)
        text = _name(label, date1904)
        unit = _cell_at(cells, first - 1)
        if not text or not unit or not is_unit_text(_text(unit, date1904)):
            break
        if any(label_col < int(c["col"]) < first - 1 and _text(c, date1904) for c in cells):
            break
        data = [c for c in cells if first <= int(c["col"]) <= last and _text(c, date1904)]
        if any(not _number(c, date1904) for c in data):
            break
        complete += int(len(data) == len(fields))
        body.append(LayoutRow(
            row=n, label=text, label_col=label_col, hidden=bool(label.get("hidden")),
            cells=[RowCell(col=first - 1, role="unit")],
        ))
        n += 1
    if complete < 2 or len({row.label for row in body}) < 2:
        return None
    return label_col, section, fields, body


def _amount_lists(sheet, by_row, heading, body, first, last, date1904):
    """A separate merged caption can cover text, codes and an aligned unit/amount pair.

    Require two different named amounts. Controls stay in the graph only.
    """
    for banner in by_row[heading]:
        left = int(banner["col"])
        right = int(banner.get("merge_end_col") or left)
        if right - left < 2 or not (right < first or left > last):
            continue
        text = _text(banner, date1904)
        if not text or _is_number(text) or is_calendar_hit(classify_header(text)):
            continue
        groups = defaultdict(list)
        for line in body:
            cells = sorted(
                (cell for cell in by_row[line.row]
                 if left <= int(cell["col"]) <= right and _text(cell, date1904)),
                key=lambda c: int(c["col"]),
            )
            if len(cells) < 3:
                continue
            label, unit, amount = cells[-3:]
            if not _number(amount, date1904) or not is_unit_text(_text(unit, date1904)):
                continue
            if any(_number(c, date1904) for c in cells[:-1]):
                continue
            cols = int(label["col"]), int(unit["col"]), int(amount["col"])
            if _name(label, date1904) or _CHECK.search(_text(label, date1904) or ""):
                groups[cols].append((line.row, label))
        for (stub, unit_col, col), pairs in groups.items():
            rows = [
                LayoutRow(
                    row=n, label=name, label_col=stub, hidden=bool(label.get("hidden")),
                    cells=[RowCell(col=unit_col, role="unit"), RowCell(col=col, role="value")],
                )
                for n, label in pairs if (name := _name(label, date1904))
            ]
            if len({r.label for r in rows}) < 2:
                continue
            key = f"{sheet}!c{rows[0].row}l{stub}"
            header = AxisHeader(
                col=col, text=index_to_col(col), period_key=f"c{col}", role="value",
            )
            yield Block(
                block_id=key, label_col=stub, kind="key_value", rows=rows,
                axis=Axis(id=key, row=heading, headers=[header]),
            ), {(n, c) for n, _ in pairs for c in (stub, unit_col, col)}


def snapshot_blocks(sheet, by_row, date1904):
    """Reserve only the cells proved by the merged date and its own caption row."""
    blocks, axes, taken, groups = [], [], set(), []
    for n, cells in by_row.items():
        for anchor in cells:
            if not anchor.get("merge_end_col"):
                continue
            first, last = int(anchor["col"]), int(anchor["merge_end_col"])
            if last <= first or last - first >= len(by_row.get(n + 1, [])):
                continue
            date = _text(anchor, date1904)
            hit = classify_header(date or "")
            if not is_calendar_hit(hit) or hit.variant or not calendar_position(hit.period_key):
                continue
            # A row of several dates is already a calendar, with its own markers.
            if any(
                c is not anchor and is_calendar_hit(classify_header(_text(c, date1904) or ""))
                for c in cells
            ):
                continue
            found = _measures(by_row, n + 1, first, last, date1904)
            if not found:
                continue
            stub, title, captions, rows = found
            positions = {(n, first)} | {(n + 1, col) for col in range(first, last + 1)}
            for row in rows:
                # A label without values still belongs to the source table.
                if any(_number(_cell_at(by_row[row.row], c), date1904)
                       for c in range(first, last + 1)):
                    positions.add((row.row, stub))
                positions.update((row.row, col) for col in range(first - 1, last + 1))
            if taken & positions:
                continue
            taken.update(positions)
            start = len(blocks)
            grain = calendar_position(hit.period_key)[0]
            for col, caption in enumerate(captions, first):
                key = f"{sheet}!r{n}c{col}"
                period = AxisPeriod(col=col, text=date, period_key=hit.period_key)
                axis = TimeAxis(
                    id=key, grain="half_year" if grain == "half" else grain,
                    header_row=n, periods=[period],
                )
                axes.append(axis)
                blocks.append(Block(
                    block_id=key, label_col=stub, axis=project_axis(axis), axis_ids=[key],
                    rows=[
                        replace(row, section_path=[title, caption],
                                cells=[replace(c) for c in row.cells])
                        for row in rows
                        if _number(_cell_at(by_row[row.row], col), date1904)
                    ],
                ))
            for block, positions in _amount_lists(
                sheet, by_row, n + 1, rows, first, last, date1904
            ):
                if not positions & taken:
                    blocks.append(block)
                    taken.update(positions)
            if anchor.get("formula_raw"):
                groups.append((anchor, blocks[start:]))
    return blocks, axes, taken, groups


def snapshot_units(sheet, by_row, groups, blocks, physical_axes, date1904):
    """A date copied directly from this report can carry its amount declaration.

    Require the same section band, column, date and currency. An undated list
    also needs a vertical aggregate of the dated amounts in this group.
    """
    from finance_context.context.measure import is_iso_unit_caption, parse_measure

    for anchor, measures in groups:
        ref = _aggregate_ast(anchor["formula_raw"], sheet) or {}
        if (
            ref.get("op") != "ref" or ref.get("external")
            or ref.get("sheet", sheet) != sheet or ref.get("col") != anchor["col"]
        ):
            continue
        first = measures[0]
        candidates = [
            block for block in blocks
            if block.label_col == first.label_col
            for axis in physical_axes.get(block.block_id, ())
            if axis.header_row == ref["row"] and axis.header_row < first.axis.row
            and any(
                p.col == ref["col"] and p.period_key == first.axis.headers[0].period_key
                for p in axis.periods
            )
        ]
        if len(candidates) != 1 or len(candidates[0].report_units) != 1:
            continue
        caption = candidates[0].report_units[0]
        report = parse_measure(caption)
        for block in measures:
            if block.kind != "timeline" and not _includes_group(sheet, by_row, first, block):
                continue
            for row in block.rows:
                unit = row.cells[0]
                cell = _cell_at(by_row[row.row], unit.col)
                text = _text(cell, date1904) or ""
                if (
                    is_iso_unit_caption(text) and text.strip().isalpha()
                    and parse_measure(text).currency == report.currency
                ):
                    unit.header = caption
                    block.report_units = [caption]


def _includes_group(sheet, by_row, first, block):
    amount = first.axis.headers[0].col
    for row in block.rows:
        cell = _cell_at(by_row[row.row], block.axis.headers[0].col)
        formula = cell.get("formula_raw") if cell else None
        if formula:
            spans = _vertical_aggregate_rows(formula, row.row, sheet, amount).spans
            if any(lo <= first.rows[0].row and first.rows[-1].row <= hi for lo, hi in spans):
                return True
    return False
