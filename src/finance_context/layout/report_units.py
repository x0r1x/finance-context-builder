"""Attach a monetary report caption to a horizontal ruler's physical table."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass

from finance_context.excel.a1 import index_to_col
from finance_context.layout.cells import _cell_at, _text, parse_number
from finance_context.layout.models import Block, TimeAxis, is_series_column
from finance_context.layout.periods import classify_header, is_calendar_hit
from finance_context.layout.rows import _row_kind
from finance_context.layout.units import contract_currency, is_block_unit_caption

_DECLARATION = re.compile(r"^(?:units?|currency|единиц[аы] (?:расч[её]та|измерения))\s*:\s*", re.I)


@dataclass(slots=True)
class _HeaderBand:
    block: Block
    axes: list[TimeAxis]
    header: int
    bottom: int
    left: int
    right: int


def report_units(
    blocks: list[Block],
    original_axes: dict[str, list[TimeAxis]],
    by_row: dict[int, list[dict]],
    date1904: bool,
) -> None:
    """Use the physical ruler before calendar deduplication.

    A banner belongs to the next ruler in its own column band, outside
    occupied data. Repeated period *labels* aren't evidence of shared units.
    A ruler that links back to another can inherit from it, but a local
    declaration wins and contradictory local declarations stop inheritance.
    A corner caption on the header row stays on that ruler's own path and
    is still what a copied ruler inherits.
    """
    from finance_context.context.measure import Measure, parse_measure

    bands: list[_HeaderBand] = []
    for block in blocks:
        axes = original_axes.get(block.block_id) or []
        if not axes:
            continue
        header_rows = {axis.header_row for axis in axes}
        value_cols = {p.col for axis in axes for p in axis.periods}
        if len(header_rows) != 1 or not value_cols:
            continue
        header = next(iter(header_rows))
        bands.append(_HeaderBand(
            block, axes, header,
            max(header, max((r.row for r in block.rows), default=header)),
            min(block.label_col, min(value_cols)), max(block.label_col, max(value_cols)),
        ))

    if not bands:
        return
    last_header = max(band.header for band in bands)
    row_units = {
        (row.row, cell.col)
        for block in blocks
        for row in block.rows
        for cell in row.cells
        if cell.role == "unit"
    }
    # The few recognized captions are indexed by owner; raw rows do not need to
    # survive the layout stage or be loaded a second time at publication.
    found: dict[str, list[tuple[Measure, str, bool]]] = defaultdict(list)
    for row, cells in by_row.items():
        if row > last_header:
            continue
        for cell in cells:
            if cell.get("hidden") or not (raw := cell.get("cached_value")):
                continue
            # Standalone unit captions only; numeric/date cells can't be one.
            if not isinstance(raw, str) or not raw or raw[0].isdigit():
                continue
            caption = (_text(cell, date1904) or "").strip()
            declaration = _DECLARATION.match(caption)
            if declaration:
                caption = caption[declaration.end():]
            merged = cell.get("merge_end_col")
            standalone = is_block_unit_caption(caption)
            if not standalone and not merged:
                continue
            measure = parse_measure(caption)
            if measure.unit != "money" or not measure.currency or measure.scale is None:
                continue
            col = int(cell["col"])
            if (row, col) in row_units:
                continue
            # Row-specific captions under a ruler belong to that row, not a
            # neighboring report. Do not propagate through occupied rectangles.
            if any(
                band.header < row <= band.bottom and band.left <= col <= band.right
                for band in bands
            ):
                continue
            if merged:
                # A merged amount heading can start in the margin before
                # the label column. Its currency outranks the denomination
                # of an agreement in the stub, including after a panel split.
                enclosed = [
                    band for band in bands
                    if row < band.header and col <= band.left and band.right <= merged
                ]
                if enclosed:
                    header = min(band.header for band in enclosed)
                    nearest = [band for band in enclosed if band.header == header]
                    if len(nearest) == 1 and _contract_notes(
                        nearest[0], row, col, by_row, date1904
                    ):
                        found[nearest[0].block.block_id].append((measure, caption, False))
                        continue
            if not standalone:
                continue
            owners = [
                band for band in bands if band.left <= col <= band.right
                and (row < band.header or (row == band.header and col == band.block.label_col))
            ]
            if not owners:
                continue
            header = min(owner.header for owner in owners)
            nearest = [owner for owner in owners if owner.header == header]
            if len(nearest) != 1:
                continue
            owner = nearest[0]
            on_axis = row == header
            if not on_axis and not declaration and _has_data_value(cells, owner, date1904):
                continue
            found[owner.block.block_id].append((measure, caption, on_axis))

    # On-axis corners stay off the first block's report_units so its
    # non-fact rows keep the header-unit path. A copied ruler still reads them.
    inheritable: dict[str, list[str]] = {}
    for band in sorted(bands, key=lambda item: item.header):
        local = found.get(band.block.block_id, [])
        if local:
            by_measure = {measure: text for measure, text, _on_axis in local}
            texts = list(by_measure.values())
            inheritable[band.block.block_id] = texts
            # A shared calendar points at another physical corner. Carry this
            # ruler's own caption to readers that follow the calendar id.
            shared = any(axis.id not in band.block.axis_ids for axis in band.axes)
            if shared or any(not on_axis for _measure, _text, on_axis in local):
                band.block.report_units = texts
            continue
        if len(band.axes) != 1:
            continue
        predecessors = [
            other for other in bands
            if other.header < band.header
            and other.left == band.left and other.right == band.right
            and len(other.axes) == 1
            and _copies_ruler(band.axes[0], other.axes[0], by_row)
        ]
        if len(predecessors) == 1:
            source = predecessors[0].block
            band.block.report_units = list(
                inheritable.get(source.block_id, source.report_units)
            )

    # Только теперь известна локальная или унаследованная шапка. Снимаем
    # эвристику по числам, сохраняя явные флаги, счётчики и текстовые ряды.
    for band in bands:
        if len(band.block.report_units) == 1 and not any(a.transposed for a in band.axes):
            cols = {p.col for axis in band.axes for p in axis.periods}
            for row in band.block.rows:
                if row.kind in {"flag", "index"} and _row_kind(
                    by_row.get(row.row, []), cols, date1904,
                    label=row.label, check_row=row.check_row, money_report=True,
                ) == "fact":
                    logging.getLogger("finance_context.pipeline").info(
                        "row_kind_change reason=money_report previous=%s row=%s", row.kind, row.row
                    )
                    row.kind = "fact"


def _contract_notes(
    band: _HeaderBand, title: int, start: int, by_row: dict, date1904: bool,
) -> bool:
    """Retain contract currency as metadata under an explicit monetary title."""
    if any(a.transposed for a in band.axes):
        return False
    first = min(p.col for axis in band.axes for p in axis.periods)
    captions = {
        int(c["col"]): text
        for r in sorted(by_row)
        if title < r <= band.header
        for c in by_row[r]
        if start <= int(c["col"]) < first and not c.get("hidden")
        and (text := _text(c, date1904))
    }
    attributes = {col for col, text in captions.items() if contract_currency(text)}
    if not attributes:
        return False
    for row in band.block.rows:
        for cell in row.cells:
            if cell.col in attributes and cell.role == "unit":
                cell.role = "note"
    return True


def _has_data_value(cells: list[dict], band: _HeaderBand, date1904: bool) -> bool:
    """A scalar in this band distinguishes a row unit from a report caption."""
    for cell in cells:
        if not band.left <= int(cell["col"]) <= band.right or cell.get("hidden"):
            continue
        text = _text(cell, date1904)
        if text and parse_number(text) is not None and not is_calendar_hit(classify_header(text)):
            return True
    return False


def _copies_ruler(axis: TimeAxis, other: TimeAxis, by_row: dict[int, list[dict]]) -> bool:
    """Every local period must copy the matching cell, not merely read it."""
    local = {
        p.col: p.period_key for p in axis.periods if is_series_column(p.kind, p.period_key)
    }
    source = {
        p.col: p.period_key for p in other.periods if is_series_column(p.kind, p.period_key)
    }
    if len(local) < 2 or local != source:
        return False
    row = by_row.get(axis.header_row, [])
    for col in local:
        cell = _cell_at(row, col)
        raw = str((cell or {}).get("formula_raw") or "")
        ref = raw.strip().removeprefix("=").strip().removeprefix("+").strip()
        if not re.fullmatch(rf"\$?{index_to_col(col)}\$?{other.header_row}", ref, re.I):
            return False
    return True
