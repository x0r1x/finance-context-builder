from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from finance_context.excel.a1 import format_addr
from finance_context.formulas.models import as_edge
from finance_context.layout.axes import (
    _axis_candidates,
    _series_row_above,
    _table_groups,
    is_labeled_model_year,
    local_model_year_regions,
)
from finance_context.layout.cells import (
    _cell_at,
    _is_number,
    _text,
    bind_row_index,
    clear_row_index,
)
from finance_context.layout.coverage import (
    _disambiguate_ids,
    _without_taken,
    chart_note,
    coverage_blocks,
)
from finance_context.layout.date_fallbacks import DateFallbacks
from finance_context.layout.format_words import is_entry_instruction
from finance_context.layout.local_tables import local_table_blocks
from finance_context.layout.models import (
    Axis,
    AxisHeader,
    Block,
    Layout,
    LayoutRow,
    RowCell,
    SheetLayout,
    TimeAxis,
)
from finance_context.layout.one_time import declared_field, split_one_time_rows
from finance_context.layout.params import (
    _header_slug,
    attach_orphan_switches,
    carve_params_regions,
    detect_params_block,
)
from finance_context.layout.periods import classify_header
from finance_context.layout.regions import report_regions
from finance_context.layout.report_units import report_units
from finance_context.layout.reporting_indexes import indexed_tables, parameter_regions
from finance_context.layout.resolve import period_headers, project_axis
from finance_context.layout.rows import (
    _NAME_COLUMN_SKIP,
    _SERVICE_MARK,
    _band_title,
    _bare_year_values,
    _column_headers,
    _data_rows,
    _is_banner_gap,
    _is_empty_row,
    _label_piece,
    _label_span,
    _ordered_year_header,
    _year_label_section,
    _year_run_is_header,
)
from finance_context.layout.sensitivity import sensitivity_blocks
from finance_context.layout.single_period import single_report_axis
from finance_context.layout.snapshots import snapshot_blocks, snapshot_units
from finance_context.layout.timelines import _share_repeated_axes, link_workbook_timelines
from finance_context.layout.units import is_unit_text


def detect_layout(
    cells: list[dict],
    *,
    date1904: bool = False,
    edges: list | Path | None = None,
    hidden_sheets: set[str] | None = None,
    hidden_columns: dict[str, set[int]] | None = None,
    hidden_rows: dict[str, set[int]] | None = None,
    summary_below: dict[str, bool] | None = None,
    defined_names: list | None = None,
    name_headers: tuple[str, ...] | None = None,
) -> Layout:
    hidden = hidden_sheets or set()
    columns = hidden_columns or {}
    below = summary_below or {}
    if not isinstance(edges, Path):
        edges = None if edges is None else [as_edge(edge) for edge in edges]
    by_sheet: dict[str, list[dict]] = {}
    order: list[str] = []
    fallbacks = DateFallbacks()
    for cell in cells:
        fallbacks.add(cell)
        name = cell["sheet"]
        bucket = by_sheet.get(name)
        if bucket is None:
            bucket = []
            by_sheet[name] = bucket
            order.append(name)
        bucket.append(cell)
    sources = fallbacks.source_rows()
    for name, sheet_cells in by_sheet.items():
        if wanted := sources.get(name.casefold()):
            for cell in sheet_cells:
                if int(cell["row"]) in wanted:
                    fallbacks.add_source(cell)
    sheets = [
        _sheet_layout(
            name,
            by_sheet[name],
            fallbacks=fallbacks,
            date1904=date1904,
            edges=edges,
            hidden_sheets=hidden,
            hidden_columns=columns,
            hidden_rows=hidden_rows,
            summary_below=below,
            defined_names=defined_names,
            name_headers=name_headers,
        )
        for name in order
    ]
    layout = Layout(sheets=sheets)
    link_workbook_timelines(layout, cells, date1904)
    return layout


def _sheet_layout(
    name: str,
    sheet_cells: list[dict],
    *,
    fallbacks: DateFallbacks | None = None,
    date1904: bool,
    edges: list | Path | None,
    hidden_sheets: set[str],
    hidden_columns: dict[str, set[int]],
    hidden_rows: dict[str, set[int]] | None,
    summary_below: dict[str, bool],
    defined_names: list | None,
    name_headers: tuple[str, ...] | None = None,
) -> SheetLayout:
    """Blocks for one sheet. The caller drops ``sheet_cells`` before the next sheet."""
    row_ids = None if hidden_rows is None else set(hidden_rows.get(name, ()))
    blocks, axes, notes = _blocks_for_sheet(
        name,
        sheet_cells,
        date1904,
        edges,
        fallbacks=fallbacks,
        hidden_cols=set(hidden_columns.get(name, ())),
        hidden_row_ids=row_ids,
        summary_below=summary_below.get(name, True),
        defined_names=defined_names,
        name_headers=name_headers,
    )
    chart = chart_note(name)
    if chart:
        notes.append(chart)
    return SheetLayout(
        name=name, blocks=blocks, axes=axes, hidden=name in hidden_sheets, notes=notes
    )


def _blocks_for_sheet(
    sheet: str,
    cells: list[dict],
    date1904: bool,
    edges: list | Path | None = None,
    hidden_cols: set[int] | None = None,
    hidden_row_ids: set[int] | None = None,
    summary_below: bool = True,
    defined_names: list | None = None,
    name_headers: tuple[str, ...] | None = None,
    fallbacks: DateFallbacks | None = None,
) -> tuple[list[Block], list[TimeAxis], list[str]]:
    by_row: dict[int, list[dict]] = defaultdict(list)
    for cell in cells:
        by_row[int(cell["row"])].append(cell)
    check_ownership: set[tuple[int, int]] = set()
    regions = report_regions(by_row, date1904, name_headers, check_ownership=check_ownership)
    publications = []
    try:
        for region, inherited, shared_rulers in regions:
            bind_row_index(region)
            publications.append(_blocks_indexed(
                sheet, region, date1904, edges, hidden_cols, hidden_row_ids, summary_below,
                defined_names, name_headers, fallbacks, inherited, shared_rulers, check_ownership,
            ))
    finally:
        clear_row_index()
    if len(publications) == 1:
        return publications[0]
    # Independent regions may start on one physical row. Use the same column
    # suffix as two horizontal axes detected in a single ordinary report.
    ids = Counter(axis.id for _, axes, _ in publications for axis in axes)
    all_blocks, all_axes, all_notes = [], [], []
    for blocks, axes, notes in publications:
        renamed = {
            axis.id: f"{axis.id}c{axis.periods[0].col}"
            for axis in axes if ids[axis.id] > 1
        }
        for axis in axes:
            axis.id = renamed.get(axis.id, axis.id)
        for block in blocks:
            if block.axis_ids:
                block.axis_ids = [renamed.get(key, key) for key in block.axis_ids]
                block.block_id = renamed.get(block.block_id, block.block_id)
                if block.axis is not None:
                    block.axis.id = renamed.get(block.axis.id, block.axis.id)
        all_blocks.extend(blocks)
        all_axes.extend(axes)
        all_notes.extend(notes)
    _disambiguate_ids(all_blocks)
    if check_ownership:
        layout = SheetLayout(name=sheet, blocks=all_blocks, axes=all_axes)
        if warning := _unowned_amount_warning(layout, check_ownership):
            all_notes.append(warning)
    return all_blocks, all_axes, list(dict.fromkeys(all_notes))


def _unowned_amount_warning(sheet: SheetLayout, candidates: set[tuple[int, int]]) -> str | None:
    """Check the actual rows, including later scalar and transposed owners."""
    pending = defaultdict(set)
    for r, c in candidates:
        pending[r].add(c)
    for block in sheet.blocks:
        headers = period_headers(sheet, block)
        cols = {h.col for h in headers if not h.row}
        for row in block.rows:
            if row.value_col:
                for h in headers:
                    if h.row in pending:
                        pending[h.row].discard(row.value_col)
            elif row.row in pending:
                pending[row.row].difference_update(cols.difference(row.excluded_cols))
    count = sum(map(len, pending.values()))
    if not count:
        return None
    r, c = min((r, min(cols)) for r, cols in pending.items() if cols)
    return (
        f"{count} value cell(s) without a row owner under a separate calendar "
        f"(e.g. {sheet.name}!{format_addr(c, r)})"
    )


def _blocks_indexed(
    sheet: str,
    by_row: dict[int, list[dict]],
    date1904: bool,
    edges: list | Path | None,
    hidden_cols: set[int] | None,
    hidden_row_ids: set[int] | None,
    summary_below: bool,
    defined_names: list | None,
    name_headers: tuple[str, ...] | None = None,
    fallbacks: DateFallbacks | None = None,
    ancestors: dict[int, list[dict]] | None = None,
    shared_rulers: dict[tuple[int, int], tuple[int, int]] | None = None,
    calendar_cells: set[tuple[int, int]] | None = None,
) -> tuple[list[Block], list[TimeAxis], list[str]]:
    grids, grid_cells = sensitivity_blocks(sheet, by_row, date1904)
    if grid_cells:
        by_row = _without_taken(by_row, grid_cells)
        bind_row_index(by_row)
    snapshot_rows = by_row
    snapshots, snapshot_axes, reserved, groups_for_units = snapshot_blocks(sheet, by_row, date1904)
    if reserved:
        by_row = _without_taken(by_row, reserved)
        bind_row_index(by_row)
    tables = indexed_tables(by_row, date1904)
    codes = {pos for table in tables for pos in table.codes}
    found, axis_notes = _axis_candidates(sheet, by_row, date1904, hidden_cols, shared_rulers, codes)
    single_body = None
    single_ruler = None
    new_section = None
    if not found and not (grids or snapshots):
        single_rows = by_row
        if ancestors:
            single_rows = dict(by_row)
            for row, ancestors_here in ancestors.items():
                single_rows[row] = [*by_row.get(row, ()), *ancestors_here]
        single = single_report_axis(
            sheet, single_rows, date1904, set(hidden_cols or ()),
            {table.header: table.last for table in tables},
        )
        if single is not None:
            single_body, single_ruler, new_section, axis = single
            found.append(([axis.header_row], axis))
    if fallbacks:
        found = [(band, a) for band, a in found if not fallbacks.rejects(sheet, a, by_row)]
    horizontal_headers = sorted({axis.header_row for _band, axis in found if not axis.transposed})
    panels, panel_cells, schedules = local_table_blocks(
        sheet, by_row, date1904, horizontal_headers, hidden_cols, edges, defined_names,
        hidden_row_ids=hidden_row_ids,
    )
    if panel_cells:
        by_row = _without_taken(by_row, panel_cells)
        bind_row_index(by_row)
    local_claims: dict[int, set[int]] = defaultdict(set)
    for row, col in grid_cells | panel_cells | reserved:
        local_claims[row].add(col)
    row_ids = sorted(by_row)
    vertical = [
        item for item in found if item[1].transposed
        and not any((period.row, period.col) in panel_cells for period in item[1].periods)
    ]
    candidates = [item for item in found if not item[1].transposed]
    groups = _table_groups(candidates, shared_rulers)
    groups = _split_side_tables(groups, by_row, row_ids, date1904, shared_rulers)
    blocks: list[Block] = []
    params_blocks: list[Block] = []
    scalar_blocks: list[Block] = []
    axes: list[TimeAxis] = []
    header_rows: set[int] = set()
    group_cols = [_group_columns(group) for group in groups]
    starts, ends = _group_bounds(groups, group_cols, row_ids)
    limits = _side_limits(
        groups, group_cols, starts, ends, by_row, row_ids, date1904, shared_rulers
    )
    local_rows = [_table_cells(by_row, low, high) for low, high in limits]
    title_owners = _section_title_owners(groups, group_cols, local_rows, starts, date1904)
    group_headers = [{axis.header_row for _band, axis in group} for group in groups]
    raw_bodies = [
        _group_body(index, group_cols, row_ids, starts, ends, title_owners)
        for index in range(len(groups))
    ]
    if single_body is not None:
        raw_bodies = [[r for r in body if r in single_body] for body in raw_bodies]
    reveal_rows = [
        {row for row, owners in title_owners.items() if index in owners}
        for index in range(len(groups))
    ]
    captions = [
        _column_headers(local, group[0][0], reveal, columns, date1904)
        for local, group, reveal, columns in zip(
            local_rows, groups, reveal_rows, group_cols, strict=True
        )
    ]
    fields = [
        declared_field(group, cols, local)
        for group, cols, local in zip(groups, group_cols, local_rows, strict=True)
    ]
    scalar_rows = _group_scalar_rows(
        fields, raw_bodies, groups, local_rows, group_cols, limits, captions, date1904
    )
    bodies = _assign_overlapping_rows(
        raw_bodies, groups, group_cols, by_row, local_rows, limits, captions, date1904, scalar_rows
    )
    side_taken: set[tuple[int, int]] = set()
    if single_ruler is not None:
        # The following header must not reappear as an unperiodized amount.
        side_taken.add(single_ruler)
    sparse_params: list[Block] = []
    for index, group in enumerate(groups):
        group_axes = [axis for _, axis in group]
        axes.extend(group_axes)
        body_rows = bodies[index]
        period_cols = group_cols[index]
        local = local_rows[index]
        table_headers, column_roles = captions[index]
        if ancestors and "label" in column_roles.values():
            # A separate panel may have an empty name column and a
            # local unit. Only body cells determine the field contents.
            units = set()
            other = set()
            for r in body_rows:
                if r in table_headers:
                    continue
                for cell in local.get(r, ()):
                    col = int(cell["col"])
                    if col in column_roles or col >= min(period_cols) or cell.get("hidden"):
                        continue
                    if text := _label_piece(cell, date1904):
                        (units if is_unit_text(text) else other).add(col)
            column_roles.update(dict.fromkeys(units - other, "unit"))
        header_rows.update(table_headers)
        if limits[index][0]:
            body_rows, dropped = _keep_side_series(
                body_rows, local, period_cols, table_headers, date1904
            )
            for row in dropped:
                side_taken.update((row, int(cell["col"])) for cell in local.get(row, []))
        label_col, span = _label_span(
            local,
            body_rows,
            table_headers,
            period_cols,
            date1904,
            col_floor=limits[index][0],
            column_roles=column_roles,
            name_headers=name_headers,
        )
        axis = group_axes[0]
        # Only the row whose year filled these quarter keys. Another 2024
        # below that banner is a value.
        section = _quarter_year_row(local, axis, period_cols, date1904)
        if section is not None:
            body_rows = [row_n for row_n in body_rows if row_n != section.row]
        seed = _section_seed(local, axis, span, period_cols, date1904)
        if seed is None and limits[index][0]:
            seed = _side_title(local, starts[index], period_cols, date1904)
        data_rows = _data_rows(
            local,
            body_rows,
            table_headers,
            span,
            date1904,
            period_cols,
            seed=seed,
            reveal_rows=reveal_rows[index],
            summary_below=summary_below,
            hidden_row_ids=hidden_row_ids,
            column_roles=column_roles,
            name_headers=name_headers,
            intervening_rulers=sorted({
                header
                for other, columns in enumerate(group_cols)
                if other != index and period_cols & columns
                for header in group_headers[other]
            }),
        )
        data_rows, one_time = split_one_time_rows(
            sheet, fields[index], data_rows, local, label_col, date1904, scalar_rows[index]
        )
        scalar_blocks.extend(one_time)
        data_rows, carved = carve_params_regions(
            sheet, data_rows, local, date1904, period_cols, label_col
        )
        for row in data_rows:
            row.excluded_cols = sorted(period_cols & local_claims.get(row.row, set()))
        params_blocks.extend(carved)
        for ruler in group_axes:
            extra = _sparse_parameters(
                ruler, period_cols, data_rows, local, label_col, date1904, side_taken
            )
            if extra:
                sparse_params.append(extra)
        if len(group_axes) == 1:
            block_id = group_axes[0].id
        else:
            block_id = f"{sheet}!r{group_axes[0].header_row}"
        blocks.append(
            Block(
                block_id=block_id,
                label_col=label_col,
                axis=project_axis(group_axes[0]) if len(group_axes) == 1 else None,
                axis_ids=[axis.id for axis in group_axes],
                rows=data_rows,
                kind="timeline",
            )
        )
    physical_axes = {axis.id: axis for axis in axes}
    original_block_axes = {
        block.block_id: [physical_axes[axis_id] for axis_id in block.axis_ids]
        for block in blocks
    }
    blocks, axes = _share_repeated_axes(blocks, axes, by_row, date1904)
    turned_blocks, turned_axes = _transposed_blocks(sheet, by_row, date1904, vertical)
    for region, scheduled_axes in schedules:
        scheduled_blocks, local_axes = _transposed_blocks(
            sheet, region, date1904, scheduled_axes
        )
        turned_blocks.extend(scheduled_blocks)
        turned_axes.extend(local_axes)
    blocks = [*blocks, *turned_blocks]
    axes = [*axes, *turned_axes]
    if params_blocks:
        blocks = sorted(
            [*blocks, *params_blocks],
            key=lambda block: min((row.row for row in block.rows), default=0),
        )
    timeline_rows = {int(axis.header_row) for axis in axes}
    year_blocks = _local_year_blocks(
        sheet,
        local_model_year_regions(
            by_row, date1904, set(hidden_cols or ()), timeline_rows
        ),
        by_row,
        date1904,
    )
    if year_blocks:
        blocks = [*blocks, *year_blocks]
    if not blocks or (tables and single_body is not None):
        timeline_header = axes[0].header_row if axes and single_body is not None else None
        metadata = {table.header: table.metadata for table in tables}
        for region in parameter_regions(by_row, tables):
            section = None
            if timeline_header in region:
                if new_section not in region:
                    continue
                section = new_section
            extra = detect_params_block(
                sheet, region, date1904, edges, defined_names,
                bounded=bool(tables), section=section,
                metadata=next((metadata[r] for r in region if r in metadata), None),
            )
            if extra is not None:
                blocks.append(extra)
    parameters = _parameters_above_model_years(sheet, blocks, axes, by_row, date1904)
    if parameters:
        blocks = sorted(
            [*blocks, *parameters],
            key=lambda block: min((row.row for row in block.rows), default=0),
        )
    attach_orphan_switches(sheet, blocks, by_row, date1904, defined_names)
    for block in blocks:
        axis = block.axis
        if axis is not None and axis.row:
            header_rows.add(int(axis.row))
    # The coverage pass sees all occupied sources, including typed scalars.
    # Publish the supplemental blocks after the original timeline/catalog
    # to keep existing block ordering stable.
    covered, notes = coverage_blocks(
        sheet,
        by_row,
        date1904,
        [*blocks, *scalar_blocks] if scalar_blocks else blocks,
        header_rows,
        hidden_cols,
        # Even without a row name these amounts have a calendar. Do not
        # let fallback coverage invent a generic matrix named e.g. "USD".
        taken=_vertical_period_cells(axes) | side_taken | (calendar_cells or set()) | codes,
        axes=axes,
    )
    if covered or grids or panels or sparse_params or snapshots:
        axes.extend(snapshot_axes)
        local = [*covered, *grids, *panels, *snapshots]
        _disambiguate_ids(local)
        blocks = sorted(
            [*blocks, *local, *sparse_params],
            key=lambda block: min((row.row for row in block.rows), default=0),
        )
    blocks.extend(scalar_blocks)
    report_units(blocks, original_block_axes, by_row, date1904)
    snapshot_units(sheet, snapshot_rows, groups_for_units, blocks, original_block_axes, date1904)
    return blocks, axes, [*axis_notes, *notes]


def _sparse_parameters(
    axis: TimeAxis,
    period_cols: set[int],
    rows: list[LayoutRow],
    local: dict[int, list[dict]],
    label_col: int,
    date1904: bool,
    taken: set[tuple[int, int]],
) -> Block | None:
    """Keep observed values on both sides of a sparse calendar.

    A blank heading gives a neutral local key. Only the row's own label,
    other rulers and an independent line name limit the search.
    """
    cols = [p.col for p in axis.periods]
    source = local.get(axis.header_row, [])
    if len(cols) < 2:
        return None
    stride = cols[1] - cols[0]
    sparse = (
        axis.grain in {"quarter", "year"} and len(cols) >= 3 and stride > 1
        and all(b - a == stride for a, b in zip(cols, cols[1:], strict=False))
    )
    if not sparse:
        # A missing heading can split a reversed year row into two dense
        # rulers. A value in the gap belongs to neither of them.
        if not all(len(p.period_key) == 4 and p.period_key.isdigit() for p in axis.periods):
            return None
        years = _bare_year_values(source, date1904)
        if _year_run_is_header(years) or not _ordered_year_header(years, source, date1904):
            return None
    left = max((c for c in period_cols if c < cols[0]), default=0)
    right = min((c for c in period_cols if c > cols[-1]), default=None)
    body: list[LayoutRow] = []
    used: set[int] = set()
    for row in rows:
        if row.row <= axis.header_row:
            continue
        floor = max(left, row.label_col or label_col)
        stubs = {c.col: c.role for c in row.cells}
        selected: list[RowCell] = []
        for cell in sorted(local[row.row], key=lambda c: int(c["col"])):
            col = int(cell["col"])
            if col <= floor or cols[0] <= col <= cols[-1]:
                continue
            if right is not None and col >= right:
                break
            if col < cols[0] and stubs.get(col) != "value":
                continue
            if not _value_cell(cell, date1904):
                if _name_cell(cell, date1904):
                    break
                continue
            if (row.row, col) in taken:
                continue
            header = _cell_at(source, col)
            text = _text(header, date1904) if header else None
            selected.append(RowCell(col=col, role="value", header=text))
            taken.add((row.row, col))
            used.add(col)
        if selected:
            moved = {c.col for c in selected}
            row.cells = [c for c in row.cells if c.col not in moved]
            units = [c for c in row.cells if c.role == "unit"]
            body.append(replace(row, cells=[*units, *selected], kind="fact"))
    if not body:
        return None
    headers: list[AxisHeader] = []
    keys: set[str] = set()
    for col in sorted(used):
        cell = _cell_at(source, col)
        text = (_text(cell, date1904) if cell else None) or ""
        hit = classify_header(text)
        key = hit.period_key if hit and hit.period_key[:4].isdigit() else _header_slug(text)
        if not key or key in keys:
            key = f"c{col}"
        keys.add(key)
        headers.append(AxisHeader(col=col, text=text, role="value", period_key=key))
    block_id = f"{axis.id}c{headers[0].col}"
    return Block(
        block_id=block_id,
        kind="params",
        label_col=label_col,
        axis=Axis(id=block_id, row=axis.header_row, headers=headers),
        rows=body,
    )


def _local_year_blocks(
    sheet: str,
    regions: list[tuple[int, int | None, list[tuple[int, str]], list[int]]],
    by_row: dict[int, list[dict]],
    date1904: bool,
) -> list[Block]:
    """Publish an unconfirmed ``Year N`` header with every column still in the series."""
    blocks: list[Block] = []
    for header_row, label_col, columns, body_rows in regions:
        if label_col is None or not body_rows:
            continue
        headers = [
            AxisHeader(col=col, text=text, role="unknown", period_key=f"c{col}")
            for col, text in columns
        ]
        rows: list[LayoutRow] = []
        for row_n in body_rows:
            cells = by_row.get(row_n) or []
            label_cell = _cell_at(cells, label_col)
            label = _text(label_cell, date1904) if label_cell else None
            if not label or _is_number(label):
                continue
            tagged = [
                RowCell(col=col, role="unknown")
                for col, _caption in columns
                if _year_value_cell(_cell_at(cells, col), date1904)
            ]
            if not tagged:
                continue
            rows.append(
                LayoutRow(
                    row=row_n,
                    label=label.strip(),
                    kind="fact",
                    label_col=label_col,
                    cells=tagged,
                )
            )
        if not rows:
            continue
        block_id = f"{sheet}!r{header_row}c{columns[0][0]}"
        blocks.append(
            Block(
                block_id=block_id,
                label_col=label_col,
                axis=Axis(id=block_id, row=header_row, headers=headers),
                rows=rows,
                kind="params",
            )
        )
    return blocks


def _year_value_cell(cell: dict | None, date1904: bool) -> bool:
    if cell is None:
        return False
    text = _text(cell, date1904)
    return bool(
        cell.get("formula_raw")
        or cell.get("formula_template")
        or (text and _is_number(text))
    )


def _parameters_above_model_years(
    sheet: str,
    blocks: list[Block],
    axes: list[TimeAxis],
    by_row: dict[int, list[dict]],
    date1904: bool,
) -> list[Block]:
    """Keep the parameter rows and their heading above a ``Year N`` header."""
    owned = {row.row for block in blocks for row in block.rows}
    found: list[Block] = []
    for axis in axes:
        if axis.grain != "model_year" or not axis.periods:
            continue
        if not all(is_labeled_model_year(period.text) for period in axis.periods):
            continue
        cols = {period.col for period in axis.periods}
        left = min(cols)
        picked: list[tuple[int, dict, list[dict]]] = []
        for row_n in range(axis.header_row - 1, 0, -1):
            if row_n in owned:
                break
            cells = by_row.get(row_n)
            if not cells or _is_empty_row(cells, date1904):
                if picked:
                    break
                continue
            label = _label_left_of(cells, left, date1904)
            scalars = _scalars_in_columns(cells, cols, date1904)
            if label is not None and not scalars:
                if picked:
                    break
                continue
            if label is None or not scalars or _year_caption_row(scalars, date1904):
                break
            picked.append((row_n, label, scalars))
        if not picked:
            continue
        picked.reverse()
        block = _parameter_block(sheet, picked, date1904)
        title = _title_above_parameters(by_row, block.rows[0].row, block.label_col, owned, date1904)
        if title is not None:
            block.rows.insert(0, title)
        owned.update(row.row for row in block.rows)
        found.append(block)
    return found


def _title_above_parameters(
    by_row: dict[int, list[dict]],
    first_row: int,
    label_col: int,
    owned: set[int],
    date1904: bool,
) -> LayoutRow | None:
    """Look through blank rows for a standalone heading aligned with the parameters."""
    for row_n in range(first_row - 1, 0, -1):
        if row_n in owned:
            break
        cells = by_row.get(row_n, [])
        if any(cell.get("formula_raw") or cell.get("formula_template") for cell in cells):
            break
        populated = [(cell, text) for cell in cells if (text := _text(cell, date1904))]
        if not populated:
            continue
        if len(populated) != 1:
            break
        cell, text = populated[0]
        if (
            int(cell["col"]) != label_col
            or cell.get("hidden")
            or _is_number(text)
            or is_unit_text(text)
        ):
            break
        return LayoutRow(row=row_n, label=text.strip(), kind="abstract", label_col=label_col)
    return None


def _label_left_of(cells: list[dict], left: int, date1904: bool) -> dict | None:
    found: dict | None = None
    for cell in cells:
        if cell.get("hidden"):
            continue
        col = int(cell["col"])
        if col >= left:
            continue
        text = _text(cell, date1904)
        if not text or _is_number(text):
            continue
        if found is None or col < int(found["col"]):
            found = cell
    return found


def _scalars_in_columns(
    cells: list[dict], cols: set[int], date1904: bool
) -> list[dict]:
    found: list[dict] = []
    for cell in sorted(cells, key=lambda item: int(item["col"])):
        if int(cell["col"]) not in cols or cell.get("hidden"):
            continue
        text = _text(cell, date1904)
        if cell.get("formula_raw") or cell.get("formula_template") or text:
            found.append(cell)
    return found


def _year_caption_row(cells: list[dict], date1904: bool) -> bool:
    captions = [
        cell
        for cell in cells
        if is_labeled_model_year(_text(cell, date1904)) and not cell.get("formula_raw")
    ]
    return len(captions) >= 2


def _parameter_block(
    sheet: str,
    rows: list[tuple[int, dict, list[dict]]],
    date1904: bool,
) -> Block:
    label_col = int(rows[0][1]["col"])
    columns = sorted({int(cell["col"]) for _row, _label, scalars in rows for cell in scalars})
    single = len(columns) == 1
    headers = [
        AxisHeader(
            col=col,
            text="",
            role="value",
            period_key="value" if single else f"c{col}",
        )
        for col in columns
    ]
    first = rows[0][0]
    block_id = f"{sheet}!r{first}"
    layout_rows = [
        LayoutRow(
            row=row_n,
            label=str(_text(label, date1904) or "").strip(),
            kind="fact",
            label_col=int(label["col"]),
            cells=[RowCell(col=int(cell["col"]), role="value") for cell in scalars],
        )
        for row_n, label, scalars in rows
    ]
    return Block(
        block_id=block_id,
        label_col=label_col,
        axis=Axis(id=block_id, row=first, headers=headers),
        rows=layout_rows,
        kind="params",
    )


def _vertical_period_cells(axes: list[TimeAxis]) -> set[tuple[int, int]]:
    """Cells of a vertical ruler. The rest of those rows can still be a list."""
    taken: set[tuple[int, int]] = set()
    for axis in axes:
        if not axis.transposed:
            continue
        for period in axis.periods:
            if period.row:
                taken.add((int(period.row), int(period.col)))
    return taken


def _group_columns(group: list[tuple[list[int], TimeAxis]]) -> set[int]:
    return {period.col for _band, axis in group for period in axis.periods}


def _group_bounds(
    groups: list[list[tuple[list[int], TimeAxis]]],
    group_cols: list[set[int]],
    row_ids: list[int],
) -> tuple[list[int], list[int]]:
    """An axis ends at the next ruler that replaces its columns."""
    starts = [min(group[0][0]) for group in groups]
    ends = [
        min(
            (
                later for later, columns in zip(starts, group_cols, strict=True)
                if later > start and _axis_replaces(current, columns)
            ),
            default=row_ids[-1] + 1 if row_ids else start + 1,
        )
        for start, current in zip(starts, group_cols, strict=True)
    ]
    return starts, ends


def _split_side_tables(groups, by_row, row_ids, date1904, shared_rulers=None):
    """Keep common-name series together and split runs with their own row names."""
    if all(len(group) == 1 for group in groups):
        return groups
    separate = [[item] for group in groups for item in group]
    _starts, ends = _group_bounds(separate, [_group_columns(g) for g in separate], row_ids)
    result = []
    slot = 0
    for group in groups:
        part = [group[0]]
        for left, right in zip(group, group[1:], strict=False):
            floor = max(_group_columns([left]))
            cols = _group_columns([right])
            slot += 1
            if _side_label_col(
                by_row, row_ids, right[0], ends[slot], cols, floor, date1904, shared_rulers
            ):
                result.append(part)
                part = []
            part.append(right)
        result.append(part)
        slot += 1
    return result


def _side_label_col(by_row, row_ids, band, end, cols, floor, date1904, shared_rulers=None):
    # Respect positively established row continuity, also in the later
    # ordinary axis grouping step. Metadata cannot acquire a new owner.
    if shared_rulers and any((r, min(cols)) in shared_rulers for r in band):
        return None
    if floor >= min(cols) - 1:
        return None
    _, roles = _column_headers(by_row, band, set(), cols, date1904)
    # An arbitrary field caption between rulers might describe a source or
    # code. With a common declared row name its text is not enough to create
    # another table. Conversely, local amounts *and* a local name on a row
    # where the common table has neither are independent ownership evidence.
    common = {col for col, role in roles.items() if col <= floor and role == "label"}
    ambiguous = {
        int(c["col"])
        for r in band for c in by_row.get(r, ())
        if common and floor < int(c["col"]) < min(cols)
        and int(c["col"]) not in roles and _text(c, date1904)
    }
    found = []
    for row in row_ids[bisect_left(row_ids, max(band) + 1):bisect_left(row_ids, end)]:
        cells = by_row[row]
        names = _local_names(cells, cols, floor, roles, date1904)
        if not names or not any(
            int(cell["col"]) in cols and _value_cell(cell, date1904) for cell in cells
        ):
            continue
        shared_row = ambiguous and any(
            (int(c["col"]) in common and _name_cell(c, date1904))
            or (min(common) < int(c["col"]) <= floor and _value_cell(c, date1904))
            for c in cells
        )
        found.extend(
            int(c["col"]) for c in names if not shared_row or int(c["col"]) not in ambiguous
        )
    return min(found, default=None)


def _side_limits(groups, group_cols, starts, ends, by_row, row_ids, date1904, shared_rulers=None):
    """Bound an independent table by the preceding ruler and its neighbour's name."""
    limits = [(0, None) for _ in groups]
    for i, cols in enumerate(group_cols):
        left = [
            j for j, other in enumerate(group_cols)
            if max(other) < min(cols) and starts[j] < ends[i] and starts[i] < ends[j]
        ]
        if not left:
            continue
        floor = max(max(group_cols[j]) for j in left)
        name = _side_label_col(
            by_row, row_ids, groups[i][0][0], ends[i], cols, floor, date1904, shared_rulers
        )
        if name is None:
            continue
        limits[i] = (floor, limits[i][1])
        for j in left:
            low, high = limits[j]
            limits[j] = (low, name if high is None else min(high, name))
    return limits


def _table_cells(by_row, floor, ceiling):
    if not floor and ceiling is None:
        return by_row
    return {
        row: [
            cell for cell in cells
            if int(cell["col"]) > floor and (ceiling is None or int(cell["col"]) < ceiling)
        ]
        for row, cells in by_row.items()
    }


def _group_body(index, group_cols, row_ids, starts, ends, title_owners):
    start, end = starts[index], ends[index]
    body = [
        row for row in row_ids[bisect_left(row_ids, start):bisect_left(row_ids, end)]
        if not title_owners.get(row)
        or index in title_owners[row]
        or all(not group_cols[index] & group_cols[owner] for owner in title_owners[row])
    ]
    above = sorted(row for row, owners in title_owners.items() if index in owners and row < start)
    return above + body


def _axis_replaces(current: set[int], later: set[int]) -> bool:
    """True when ``later`` covers this axis and is at least as wide."""
    if not current or not later:
        return True
    overlap = len(current & later)
    return overlap >= 0.6 * len(current) and len(later) >= len(current)


def _group_scalar_rows(fields, bodies, groups, locals_, columns, limits, captions, date1904):
    """Bind each numeric input to an active, local header field.

    A newer calendar claiming the same stub supersedes the old declaration,
    including when its dates are in entirely different columns. Independent
    horizontal lanes do not supersede one another. A scalar never competes
    for another group's populated calendar series.
    """
    allowed = [{} for _ in groups]
    if not any(fields):
        return allowed
    headers = [max(a.header_row for _, a in group) for group in groups]
    for i, field in enumerate(fields):
        if field is None:
            continue
        # Simultaneous side-by-side groups have separately bounded stubs.
        # A later ruler that encompasses this stub and redefines its label
        # or the field itself starts a new schema, independent of date overlap.
        stops = []
        for j, h in enumerate(headers):
            if h <= field.header:
                continue
            same_stub = limits[j][0] < field.column < min(columns[j]) and any(
                limits[i][0] < int(c["col"]) <= field.column
                and isinstance(c.get("cached_value"), str)
                and c["cached_value"].strip()
                for c in locals_[j].get(h, ()) if not c.get("hidden")
            )
            if field.column in columns[j] or same_stub:
                stops.append(h)
        end = min(stops, default=float("inf"))
        for n in bodies[i]:
            if not field.header < n < end or n in captions[i][0]:
                continue
            cells = locals_[i].get(n, ())
            names = _local_names(cells, columns[i], limits[i][0], captions[i][1], date1904)
            if names and field.single_value(cells, min(int(c["col"]) for c in names), date1904):
                allowed[i][n] = field.column
    return allowed


def _assign_overlapping_rows(
    bodies: list[list[int]],
    groups: list[list[tuple[list[int], TimeAxis]]],
    group_cols: list[set[int]],
    by_row: dict[int, list[dict]],
    local_rows: list[dict[int, list[dict]]],
    limits: list[tuple[int, int | None]],
    captions: list[tuple[set[int], dict[int, str]]],
    date1904: bool,
    scalar_rows=None,
) -> list[list[int]]:
    """Resolve competing rulers by coverage and allow independent named rows."""
    owners: dict[int, list[int]] = defaultdict(list)
    for index, rows in enumerate(bodies):
        for row_n in rows:
            owners[row_n].append(index)
    chosen: list[set[int]] = [set() for _ in groups]
    for row_n, indexes in owners.items():
        if len(indexes) == 1:
            chosen[indexes[0]].add(row_n)
            continue
        last_label_edge = max(min(group_cols[i]) for i in indexes)
        occupied = _occupied_cols(by_row[row_n], last_label_edge, date1904)
        if not any(
            limits[right][0] and max(group_cols[left]) <= limits[right][0]
            for right in indexes for left in indexes
        ):
            typed = [i for i in indexes if scalar_rows and row_n in scalar_rows[i]]
            # Only override an older ruler for the same physical input.
            # Explicit period values of a competing table take precedence.
            if len(typed) == 1:
                i = typed[0]
                header = max(a.header_row for _, a in groups[i])
                scalar_col = scalar_rows[i][row_n]
                if all(
                    not (occupied & group_cols[j])
                    or (max(a.header_row for _, a in groups[j]) <= header
                        and occupied & group_cols[j] == {scalar_col})
                    for j in indexes
                ):
                    chosen[i].add(row_n)
                    continue
            chosen[_prefer_axis(row_n, indexes, groups, group_cols, occupied)].add(row_n)
            continue
        eligible = [i for i in indexes if row_n not in captions[i][0]]
        if not eligible:
            continue
        names = {
            i: _local_names(
                local_rows[i][row_n], group_cols[i], limits[i][0], captions[i][1], date1904
            )
            for i in eligible
        }
        filled = [i for i in eligible if occupied & group_cols[i]]
        named = [i for i in eligible if names[i]]
        if filled and not any(names[i] for i in filled):
            # A common name can still identify the only filled table on the row.
            winner = _prefer_axis(row_n, filled, groups, group_cols, occupied)
            if limits[winner][0] and named:
                common = min(
                    (cell for i in named for cell in names[i]), key=lambda cell: cell["col"]
                )
                local_rows[winner][row_n] = [common, *local_rows[winner][row_n]]
            chosen[winner].add(row_n)
            continue
        while named:
            winner = _prefer_axis(row_n, named, groups, group_cols, occupied)
            chosen[winner].add(row_n)
            named = [
                i for i in named
                if i != winner and not group_cols[i] & group_cols[winner]
            ]
        if not filled and not any(names.values()):
            chosen[_prefer_axis(row_n, eligible, groups, group_cols, occupied)].add(row_n)
    return [[row for row in rows if row in chosen[i]] for i, rows in enumerate(bodies)]


def _prefer_axis(
    row_n: int,
    indexes: list[int],
    groups: list[list[tuple[list[int], TimeAxis]]],
    group_cols: list[set[int]],
    occupied: set[int],
) -> int:
    """Prefer the nested ruler when the row fits entirely inside it."""
    best = indexes[0]
    best_key: tuple[int, int, int, int] | None = None
    for index in indexes:
        header = max(axis.header_row for _band, axis in groups[index])
        cols = group_cols[index]
        if not occupied:
            key = (0, 0, header, 0)
        else:
            covered = len(occupied & cols)
            outside = len(occupied - cols)
            width = max(cols) - min(cols) if cols else 0
            if covered == 0:
                key = (-1, -outside, header, -width)
            else:
                key = (int(outside == 0), covered - outside, header, -width)
        if best_key is None or key > best_key:
            best_key = key
            best = index
    return best


def _occupied_cols(cells: list[dict], label_edge: int, date1904: bool) -> set[int]:
    occupied = {
        int(cell["col"])
        for cell in cells
        if _value_cell(cell, date1904)
        and (int(cell["col"]) >= label_edge or not _name_cell(cell, date1904))
    }
    if occupied and max(occupied) < label_edge:
        # A row containing *only* the new table's unit metadata carries no
        # old-period amount. Do not override the ordinary coverage test for
        # actual numeric rows, even when they also contain a currency code.
        if all(is_unit_text(_text(c, date1904)) for c in cells if int(c["col"]) in occupied):
            return set()
    return occupied


def _value_cell(cell, date1904):
    return bool(
        cell.get("formula_raw") or cell.get("formula_template")
        or _is_number(_text(cell, date1904) or "")
    )


def _name_cell(cell, date1904):
    text = _label_piece(cell, date1904)
    return bool(
        text and not is_unit_text(text) and not is_entry_instruction(text)
        and not _SERVICE_MARK.fullmatch(text.strip())
    )


def _keep_side_series(rows, by_row, period_cols, header_rows, date1904):
    """One number beside prose is a check. A heading stays only with a series under it."""
    shape = [
        "skip"
        if row in header_rows
        else _side_row_shape(by_row.get(row, []), period_cols, date1904)
        for row in rows
    ]
    keep = [kind in {"series", "skip"} for kind in shape]
    for index, kind in enumerate(shape):
        if kind != "header":
            continue
        nxt = next(
            (item for item in range(index + 1, len(shape)) if shape[item] == "header"),
            len(shape),
        )
        if any(shape[item] == "series" for item in range(index + 1, nxt)):
            keep[index] = True
    kept = [row for row, ok in zip(rows, keep, strict=True) if ok]
    dropped = [row for row, ok in zip(rows, keep, strict=True) if not ok]
    return kept, dropped


def _side_row_shape(cells, period_cols, date1904):
    numbers = 0
    prose = False
    for cell in cells:
        if int(cell["col"]) not in period_cols:
            continue
        if _is_number(_text(cell, date1904) or ""):
            numbers += 1
        elif _name_cell(cell, date1904):
            prose = True
    if prose and numbers < 2:
        return "drop"
    return "series" if numbers else "header"


def _local_names(cells, cols, floor, roles, date1904):
    left = min(cols)
    return [
        cell for cell in cells
        if floor < int(cell["col"]) < left
        and roles.get(int(cell["col"])) not in _NAME_COLUMN_SKIP
        and _name_cell(cell, date1904)
    ]


def _transposed_blocks(
    sheet: str,
    by_row: dict[int, list[dict]],
    date1904: bool,
    vertical: list[tuple[list[int], TimeAxis]],
) -> tuple[list[Block], list[TimeAxis]]:
    blocks: list[Block] = []
    axes: list[TimeAxis] = []
    for band_rows, axis in vertical:
        col = axis.periods[0].col if axis.periods else 0
        rows = _transposed_items(by_row, date1904, col, band_rows)
        if not rows:
            continue
        axes.append(axis)
        blocks.append(
            Block(
                block_id=axis.id,
                label_col=col,
                axis=project_axis(axis),
                axis_ids=[axis.id],
                rows=rows,
                kind="timeline",
            )
        )
    return blocks, axes


def _transposed_items(
    by_row: dict[int, list[dict]],
    date1904: bool,
    period_col: int,
    period_rows: list[int],
) -> list[LayoutRow]:
    """One line item per labelled column to the right of a vertical ruler."""
    if not period_rows:
        return []
    label_row = _series_row_above(by_row, period_col, min(period_rows), date1904)
    labels: dict[int, str] = {}
    if label_row is not None and label_row in by_row:
        for cell in by_row[label_row]:
            col = int(cell["col"])
            if col <= period_col:
                continue
            text = _text(cell, date1904)
            if (
                text
                and classify_header(text) is None
                and not _is_number(text)
                and not is_unit_text(text)
            ):
                labels[col] = text.strip()
    value_cols: set[int] = set()
    for row_n in period_rows:
        for cell in by_row.get(row_n, []):
            col = int(cell["col"])
            if col <= period_col:
                continue
            shown = _text(cell, date1904)
            if cell.get("formula_raw") or (shown and _is_number(shown)):
                value_cols.add(col)
    items: list[LayoutRow] = []
    prev: int | None = None
    anchor = label_row if label_row is not None and label_row >= 1 else min(period_rows)
    for col in sorted(set(labels) | value_cols):
        # Two empty columns end the ruler. One empty column does not.
        if prev is not None and col - prev >= 3:
            break
        label = labels.get(col)
        if not label:
            prev = col
            continue
        items.append(
            LayoutRow(
                row=anchor,
                label=label,
                kind="fact",
                label_col=col,
                value_col=col,
            )
        )
        prev = col
    return items


def _quarter_year_row(by_row, axis, period_cols, date1904):
    """The labelled year that was borrowed into this quarter ruler.

    Quarters that already name a year (``1 кв. 2024``) did not borrow the row
    below. ``Год ввода`` there is a fact, not the section that filled the keys.
    """
    if axis.grain != "quarter":
        return None
    for cell in by_row.get(axis.header_row, []):
        if int(cell["col"]) not in period_cols:
            continue
        hit = classify_header(_text(cell, date1904))
        if hit is not None and hit.period_key[:4].isdigit():
            return None
    years = {
        period.period_key[:4]
        for period in axis.periods
        if period.period_key[:4].isdigit()
    }
    return _year_label_section(by_row, axis.header_row, period_cols, date1904, years)


def _section_seed(by_row, axis, span, period_cols, date1904):
    """Band title, or the word beside the year that filled a quarter ruler."""
    header = axis.header_row
    seed = _band_title(by_row, header, span, period_cols, date1904)
    if seed is not None or axis.grain != "quarter":
        return seed
    years = {
        period.period_key[:4]
        for period in axis.periods
        if period.period_key[:4].isdigit()
    }
    return _year_label_section(by_row, header, period_cols, date1904, years)


def _side_title(by_row, start, period_cols, date1904):
    """A short banner above a side ruler can start its section."""
    for row in range(start - 1, max(0, start - 3), -1):
        cells = by_row.get(row, [])
        if _is_empty_row(cells, date1904):
            continue
        if _is_banner_gap(cells, period_cols, date1904):
            named = [cell for cell in cells if _name_cell(cell, date1904)]
            if len(named) == 1:
                cell = named[0]
                return LayoutRow(
                    row=row, label=_text(cell, date1904).strip(), kind="abstract",
                    label_col=int(cell["col"]),
                )
        break
    return None


def _section_title_owners(
    groups: list[list[tuple[list[int], TimeAxis]]],
    group_cols: list[set[int]],
    local_rows: list[dict[int, list[dict]]],
    starts: list[int],
    date1904: bool,
) -> dict[int, set[int]]:
    """A label above a ruler belongs to that table, including beside another table."""
    owners: dict[int, set[int]] = defaultdict(set)
    for index, group in enumerate(groups):
        by_row = local_rows[index]
        start = starts[index]
        earlier = [other for other in starts if other < start]
        floor = max(earlier) if earlier else 0
        axis = group[0][1]
        period_cols = group_cols[index]
        years = {
            period.period_key[:4]
            for period in axis.periods
            if period.period_key[:4].isdigit()
        }
        section = (
            _year_label_section(by_row, axis.header_row, period_cols, date1904, years)
            if axis.grain == "quarter"
            else None
        )
        for row_n in _label_rows_above(by_row, start, period_cols, date1904, floor):
            # A note between the named year and the quarters is not the section.
            if section is not None and section.row < row_n < start:
                continue
            owners[row_n] = {
                owner for owner in owners[row_n] if not group_cols[owner] & period_cols
            }
            owners[row_n].add(index)
    return owners


def _label_rows_above(
    by_row: dict[int, list[dict]],
    header_row: int,
    period_cols: set[int],
    date1904: bool,
    floor: int,
) -> list[int]:
    if not period_cols:
        return []
    found: list[int] = []
    # A single text banner stacked on the header used to sit inside the band,
    # so titles above that banner belong here. A banner with a title already
    # between it and the header is the previous table's boundary.
    can_skip_banner = True
    for row_n in range(header_row - 1, floor, -1):
        cells = by_row.get(row_n)
        if not cells or _is_empty_row(cells, date1904):
            continue
        if can_skip_banner and _is_banner_gap(cells, period_cols, date1904):
            can_skip_banner = False
            continue
        can_skip_banner = False
        if not _is_label_only_row(cells, period_cols, date1904):
            break
        found.append(row_n)
    return found


def _is_label_only_row(
    cells: list[dict], period_cols: set[int], date1904: bool
) -> bool:
    left = min(period_cols)
    has_label = False
    for cell in cells:
        if cell.get("formula_raw"):
            return False
        text = _text(cell, date1904)
        if not text:
            continue
        col = int(cell["col"])
        if col in period_cols or _is_number(text):
            return False
        if col < left:
            has_label = True
    return has_label
