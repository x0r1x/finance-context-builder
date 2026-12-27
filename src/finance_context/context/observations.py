"""Observation slice. Joins a row, one period, and the matching formula link."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from pathlib import Path

from finance_context.context.assemble import _mixed_display, _resolved_hints, _section_unit
from finance_context.context.copy_units import (
    _proven_sources,
    accepts_quote,
    apply_local_scale,
    cached_cells,
    copy_caches,
    copy_cell_accepts,
    declared_storage,
    inherit_copy_unit,
)
from finance_context.context.measure import has_currency_pair, parse_measure
from finance_context.context.series import excludes_measure, normalize_value, scale_factor_for
from finance_context.excel.a1 import format_addr, parse_addr, value_coord
from finance_context.graph.models import FormulaLink
from finance_context.graph.value_sources import matching_numeric_caches, populated_caches_agree
from finance_context.labels import own_label_contains
from finance_context.layout.models import Layout, is_series_column
from finance_context.layout.resolve import axes_for
from finance_context.layout.units import is_block_unit_caption
from finance_context.models.context import BlockRow, ContextDocument, ContextPeriod, FinancialBlock
from finance_context.models.observation import (
    Observation,
    ObservationDocument,
    ObservationFormula,
    ObservationPrecedent,
    ObservationSource,
    ObservationTimeline,
    ObservationUnit,
)
from finance_context.vocab import ValueStatus

PrecedentLookup = Callable[[str, int], Sequence[ObservationPrecedent]]
_VALUE_ROLES = frozenset({"value", "unknown"})


def build_observations(
    context: ContextDocument,
    links: Sequence[FormulaLink],
    *,
    row_keys: Sequence[str] | None = None,
    q: str | None = None,
    period_ids: Sequence[str] | None = None,
    precedent_depth: int = 0,
    limit: int = 24,
    precedents: PrecedentLookup | None = None,
    cell_cache: Path | None = None,
) -> ObservationDocument:
    """One observation per selected row × period. Raises ValueError without a selector."""
    needle = (q or "").strip()
    keys = set(row_keys or [])
    if not keys and not needle:
        raise ValueError("selector_required")
    periods = set(period_ids or [])
    by_cell = _links_by_cell(links)
    axes = {axis.id: axis for axis in context.axes}
    found: list[tuple[Observation, BlockRow]] = []
    for block in context.blocks:
        for row in block.rows:
            if _selected(row, keys, needle):
                found.extend(
                    (item, row) for item in _row_observations(block, row, axes, by_cell, periods)
                )
    selected = found[:limit]
    if cell_cache is not None:
        _apply_report_scales(context, axes, selected, cell_cache)
        _inherit_copy_units(context, axes, selected, by_cell.values(), cell_cache)
        local = [
            (item, units[0]) for item, row in selected
            if item.scale_factor is None and item.normalized_value is not None
            and item.unit.kind in {"money", "price"} and item.unit.currency
            and len(units := [c.cached_value for c in row.cells if c.role == "unit"
                              and c.cached_value]) == 1
        ]
        if local:
            caches = cached_cells(cell_cache, [_cell_id(item) for item, _ in local])
            by_addr = {f"{c['sheet']}!{c['addr']}": c for c in caches}
            for item, caption in local:
                if cache := by_addr.get(_cell_id(item)):
                    apply_local_scale(item, caption, cache)
        # В смешанном ряду единица строки относится только к числовым соседям.
        ambiguous = [
            item for item, _ in selected
            if item.value is not None and item.normalized_value is None
            and (item.unit.kind is not None or item.scale_factor is not None)
        ]
        if ambiguous:
            rows = cached_cells(cell_cache, [_cell_id(item) for item in ambiguous])
            protected = {
                f"{r['sheet']}!{r['addr']}" for r in rows if excludes_measure(r)
            }
            for item in ambiguous:
                if _cell_id(item) in protected:
                    logging.getLogger("finance_context.pipeline").info(
                        "observation_unit_skip reason=non_numeric_cache"
                    )
                    item.unit = ObservationUnit()
                    item.scale_factor = None
    kept = [item for item, _row in selected]
    if precedent_depth > 0 and precedents is not None:
        labels = _row_labels(context)
        for item in kept:
            if item.value_status == "not_applicable":
                continue
            origin = _cell_id(item)
            walked = [
                node for node in precedents(origin, precedent_depth) if node.depth >= 1
            ]
            item.formula.precedents_total = len(walked)
            item.formula.precedents = [_with_label(node, labels) for node in walked]
    return ObservationDocument(truncated=len(found) > limit, observations=kept)


def _row_observations(
    block: FinancialBlock,
    row: BlockRow,
    axes: dict,
    by_cell: dict[str, FormulaLink],
    periods: set[str],
) -> list[Observation]:
    if block.kind in {"params", "key_value", "matrix"}:
        return _params_row(block, row, by_cell, periods=periods)
    return _timeline_row(block, row, axes, by_cell, periods=periods)


def _cell_id(item: Observation) -> str:
    return f"{item.source.sheet}!{item.source.cell}"


def _apply_report_scales(context, axes, selected, cell_cache: Path) -> None:
    """A mixed display has no row-wide factor. Recover the physical banner.

    Check the whole local axis even for a one-period request. Equal numbers
    (including zeros) cannot tell us which denomination was declared.
    """
    wanted = {
        row.row_key for item, row in selected
        if item.unit.kind == "money" and item.unit.currency and row.kind == "fact"
        and item.scale_factor is None and item.normalized_value is not None and item.timeline
        and not any(c.role == "unit" and c.cached_value for c in row.cells)
    }
    if not wanted:
        return
    rows = {
        row.row_key: (block, row) for block in context.blocks for row in block.rows
        if row.row_key in wanted
    }
    points = {
        key: [_cell_id(o) for o in _row_observations(block, row, axes, {}, set())]
        for key, (block, row) in rows.items()
    }
    corners = {
        key: [f"{row.sheet}!{format_addr(block.label_col, axes[a].header_row)}"
              for a in block.axis_ids if a in axes]
        for key, (block, row) in rows.items()
    }
    refs = [ref for key in rows for ref in (*points[key], *corners[key])]
    caches = {f"{c['sheet']}!{c['addr']}": c for c in cached_cells(cell_cache, refs)}
    formats = {
        key: [(c.get("number_format"), c.get("cached_value")) for ref in addresses
              if (c := caches.get(ref)) and not excludes_measure(c)]
        for key, addresses in points.items()
    }
    mixed = {key for key in rows if _mixed_display(formats[key])}
    if not mixed:
        return
    try:
        layout = Layout.model_validate_json(
            (cell_cache.parent.parent / "layout" / "layout.json").read_bytes()
        )
    except (OSError, ValueError):
        return  # An older or partial publication may lack layout evidence.
    blocks = {(s.name, b.block_id): (s, b) for s in layout.sheets for b in s.blocks}
    captions = {}
    for key in mixed:
        owner, row = rows[key]
        match = blocks.get((row.sheet, owner.block_id))
        if not match:
            continue
        sheet, block = match
        local = [r for r in block.rows if (r.row, r.value_col) == (row.row, row.value_col)]
        if len(local) != 1 or local[0].label != row.label or local[0].unresolved_scale:
            continue
        periods = [(a.id, p.col, p.row, p.period_key) for a in axes_for(sheet, block)
                   for p in a.periods if is_series_column(p.kind, p.period_key)]
        if periods != [(a, p.col, p.row, p.period_key) for a in owner.axis_ids if a in axes
                       for p in axes[a].periods]:
            continue
        section = None
        for candidate in block.rows:
            if candidate is local[0]:
                break
            section = _section_unit(candidate, section)
        units = ([section] if section else block.report_units) or [
            text for ref in corners[key] if (text := caches.get(ref, {}).get("cached_value"))
            and is_block_unit_caption(text)
        ]
        if len(set(units)) == 1 and _resolved_hints(
            local[0], section, report_unit=None if section else units[0],
            number_formats=formats[key],
        ) == row.hints:
            captions[key] = units[0]
    for item, row in selected:
        if (caption := captions.get(row.row_key)) and (cache := caches.get(_cell_id(item))):
            apply_local_scale(item, caption, cache)


def _inherit_copy_units(
    context: ContextDocument,
    axes: dict,
    selected: Sequence[tuple[Observation, BlockRow]],
    links: Collection[FormulaLink],
    cell_cache: Path,
) -> None:
    targets = {
        _cell_id(item) for item, _row in selected
        if item.value is not None and item.unit.kind in (None, "money", "price")
        and (item.scale_factor is None or item.unit.currency is None)
    }
    if not targets:
        return
    source_of = {
        link.cell: link.value_source_cell for link in links if link.value_source_cell
    }
    needed = set(targets)
    pending = list(targets)
    while pending:
        parent = source_of.get(pending.pop())
        if parent and parent not in needed:
            needed.add(parent)
            pending.append(parent)
    # A self-copy is absent from value_source_cell. Re-prove it from the formula
    # already stored on this snapshot so inheritance does not stop on it as if
    # it were an independent source. An unselected IF branch is not re-proved.
    proof_links = [
        link for link in links
        if link.cell in needed and (link.value_source_cell or link.formula)
    ]
    cells, confirmed = copy_caches(cell_cache, proof_links)
    proven = {
        link.cell: link.value_source_cell for link in proof_links
        if link.value_source_cell is not None
        and confirmed.get(link.cell) == link.value_source_cell
        and populated_caches_agree(
            str(cells.get(link.cell, {}).get("cached_value") or ""),
            str(cells.get(link.value_source_cell, {}).get("cached_value") or ""),
        )
    }
    for cell, target in confirmed.items():
        if target == cell and cell in needed:
            proven[cell] = cell
    if not proven:
        return
    chains = {
        target: chain for target in targets if (chain := _proven_sources(target, proven))
    }
    if not chains:
        return
    origins = {cell for chain in chains.values() for cell in chain}
    source_views = _copy_source_views(context, axes, origins)
    for item, row in selected:
        target_id = _cell_id(item)
        chain = chains.get(target_id)
        if chain is None:
            continue
        origin = _money_context_origin(chain, source_views, cells)
        if origin is not None and origin in cells and target_id in cells:
            inherit_copy_unit(
                item, row, cells[target_id], source_views.get(origin, ()), cells[origin]
            )


def _published_unit(
    views: dict[str, list[tuple[Observation, BlockRow]]], cell: str,
) -> tuple | None:
    """One published measurement, or an empty tuple when the row has none.

    ``None`` means the views disagree, so the chain cannot choose a unit.
    """
    units = {
        (source.unit.kind, source.unit.currency, source.unit.scale, source.scale_factor)
        for source, _row in views.get(cell, ())
        if source.value is not None
    }
    if len(units) > 1:
        return None
    if not units:
        return ()
    return next(iter(units))


def _money_context_origin(
    chain: Sequence[str],
    views: dict[str, list[tuple[Observation, BlockRow]]],
    cells: dict,
) -> str | None:
    """Context cell whose money unit a copy may use.

    A currency with no scale does not hide a later cell that has the same
    currency and a scale, when every cell in front of it accepts that scale.
    Two different explicit units, or a format that rejects the scale, block
    the chain. When nothing further has a scale, the currency is copied and
    the multiplier stays unset.
    """
    candidate: str | None = None
    partial: str | None = None
    partial_currency: str | None = None
    spec: tuple[str, str, int] | None = None
    for cell in chain:
        unit = _published_unit(views, cell)
        if unit is None:
            return None
        if unit == ():
            continue
        kind, currency, scale, factor = unit
        # A mixed row has no common hints. Check the physical hops back
        # to the declaration instead of borrowing a neighboring unit.
        if kind in {"ratio", "price"}:
            return _quote_origin(chain, views, cells)
        complete = (
            kind == "money" and currency is not None and scale is not None
            and factor is not None and scale_factor_for(scale) == factor
        )
        if complete:
            found = (currency, scale, factor)
            if spec is None:
                spec = found
                candidate = cell
            elif spec != found:
                return None
            continue
        if any(has_currency_pair(source.label) for source, _ in views.get(cell, ())):
            logging.getLogger("finance_context.pipeline").info(
                "copy_unit_skip reason=incomplete_currency_pair_unit"
            )
            return None
        bare_currency = (
            kind == "money" and currency is not None and scale is None and factor is None
        )
        if bare_currency:
            if partial_currency not in (None, currency) or (spec and currency != spec[0]):
                logging.getLogger("finance_context.pipeline").info(
                    "copy_unit_skip reason=conflicting_currencies"
                )
                return None
            partial_currency = currency
            partial = partial or cell
            continue
        if (kind, currency, scale, factor) != (None, None, None, None):
            return None
    if candidate is None or spec is None:
        return partial
    currency, scale, factor = spec
    for cell in chain:
        if cell == candidate:
            break
        cache = cells.get(cell) or {}
        rows = [row for _source, row in views.get(cell, ())]
        if not copy_cell_accepts(rows, cache, currency, scale, factor):
            return None
    return candidate


def _quote_origin(chain: Sequence[str], views: dict, cells: dict) -> str | None:
    expected = None
    displays = []
    for cell in chain:
        sources = views.get(cell, ())
        if len(sources) != 1:
            return None
        point, row = sources[0]
        cache = cells.get(cell) or {}
        raw = str(cache.get("cached_value") or "")
        if not matching_numeric_caches(raw, point.value or ""):
            return None
        if point.unit.kind in {"ratio", "price"}:
            units = [c.cached_value for c in row.cells if c.role == "unit" and c.cached_value]
            if len(units) > 1:
                return None
            if (
                units or has_currency_pair(row.label)
                or parse_measure(label=row.label).unit == "price"
            ):
                text = units[0] if units else None
                measure = declared_storage(row, text, cache, None)
                if not measure and point.unit.kind == "price":
                    # A mixed display has no common factor. Verify each
                    # declared hop against the actual origin, including zeros.
                    displays.append((row, text, cache, point.normalized_value))
                    continue
                if not measure or measure.unit != point.unit.kind:
                    return None
                if any(
                    declared_storage(hop, caption, saved, measure) != measure
                    or normalized != normalize_value(raw, point.scale_factor)
                    for hop, caption, saved, normalized in displays
                ):
                    return None
                if expected and expected != (point.unit, point.scale_factor, row.hints.unit_per):
                    return None
                return cell
            spec = (point.unit, point.scale_factor, row.hints.unit_per)
            if expected is not None and expected != spec:
                return None
            expected = spec
        elif point.unit.kind or point.unit.currency or point.scale_factor is not None:
            return None
        if any(c.role == "unit" for c in row.cells) or not accepts_quote(row.label, cache):
            return None
    return None


def _copy_source_views(
    context: ContextDocument, axes: dict, origins: set[str],
) -> dict[str, list[tuple[Observation, BlockRow]]]:
    # Build physical views only for row/column coordinates implicated by the
    # selected copies, not every observation in the workbook.
    coordinates: dict[str, list[tuple[int, int]]] = {}
    for ref in origins:
        sheet, addr = ref.rsplit("!", 1)
        coordinates.setdefault(sheet, []).append(parse_addr(addr))
    found: dict[str, list[tuple[Observation, BlockRow]]] = {}
    for block in context.blocks:
        for row in block.rows:
            if not any(
                row.value_col == col if row.value_col else row.row == line
                for col, line in coordinates.get(row.sheet, ())
            ):
                continue
            for item in _row_observations(block, row, axes, {}, set()):
                ref = _cell_id(item)
                if ref in origins:
                    found.setdefault(ref, []).append((item, row))
    return found


def _row_labels(context: ContextDocument) -> dict[str, str]:
    labels: dict[str, str] = {}
    for block in context.blocks:
        for row in block.rows:
            labels.setdefault(row.row_key, row.label)
    return labels


def _with_label(
    precedent: ObservationPrecedent, labels: dict[str, str]
) -> ObservationPrecedent:
    key = precedent.row_key or ""
    label = labels.get(key) if key else None
    if precedent.label == label:
        return precedent
    return precedent.model_copy(update={"label": label})


def _selected(row: BlockRow, keys: set[str], needle: str) -> bool:
    if keys and row.row_key not in keys:
        return False
    if needle and not own_label_contains(row.label, needle):
        return False
    return True


def _links_by_cell(links: Sequence[FormulaLink]) -> dict[str, FormulaLink]:
    """A repeated period can contain both a formula and a manual value.

    Join on the full physical address even for older graphs with a stale period.
    A contradictory graph cannot prove which expression belongs to a cell.
    """
    unique: dict[str, FormulaLink] = {}
    conflicts: set[str] = set()
    for link in links:
        if link.cell in conflicts:
            continue
        if unique.setdefault(link.cell, link) != link:
            conflicts.add(link.cell)
            del unique[link.cell]
    return unique


def _formula(
    row: BlockRow,
    cell: str,
    status: ValueStatus,
    by_cell: dict[str, FormulaLink],
) -> ObservationFormula:
    link = by_cell.get(f"{row.sheet}!{cell}")
    if link is None or status == "not_applicable":
        return ObservationFormula()
    return ObservationFormula(text=link.formula, formula_class=link.formula_class)


def _unit(row: BlockRow) -> ObservationUnit:
    hints = row.hints
    return ObservationUnit(
        kind=hints.unit,
        currency=hints.currency,
        scale=hints.scale,
    )


def _cache(text: str | None, status: str | None) -> tuple[str | None, ValueStatus]:
    if status in {"cached", "empty", "zero_explicit", "not_applicable"}:
        resolved: ValueStatus = status
    else:
        resolved = "empty" if text in (None, "") else "cached"
    if resolved in {"empty", "not_applicable"}:
        return None, resolved
    if text in (None, ""):
        return None, resolved
    return str(text), resolved


def _at[T](items: Sequence[T], index: int) -> T | None:
    if index < 0 or index >= len(items):
        return None
    return items[index]


def _timeline_row(
    block: FinancialBlock,
    row: BlockRow,
    axes: dict,
    by_cell: dict[str, FormulaLink],
    *,
    periods: set[str],
) -> list[Observation]:
    series_for = {item.axis_id: item for item in row.series}
    axis_ids = list(block.axis_ids) or list(series_for)
    out: list[Observation] = []
    used_fallback = False
    for axis_id in axis_ids:
        axis = axes.get(axis_id)
        if axis is None:
            continue
        series = series_for.get(axis_id)
        if series is None:
            if row.series or used_fallback:
                continue
            used_fallback = True
            values: Sequence[str | None] = row.values
            statuses: Sequence[str] = row.value_statuses
            normalized: Sequence[str | None] = row.normalized_values
        else:
            values = series.values
            statuses = series.value_statuses
            normalized = series.normalized_values
        for index, period in enumerate(axis.periods):
            if periods and period.period_key not in periods:
                continue
            out.append(
                _timeline_observation(
                    row,
                    axis_id,
                    period,
                    by_cell,
                    text=_at(values, index),
                    status=_at(statuses, index),
                    normalized=_at(normalized, index),
                )
            )
    return out


def _timeline_observation(
    row: BlockRow,
    axis_id: str,
    period: ContextPeriod,
    by_cell: dict[str, FormulaLink],
    *,
    text: str | None,
    status: str | None,
    normalized: str | None,
) -> Observation:
    value, value_status = _cache(text, status)
    col, line = value_coord(row.value_col, period.row, period.col, row.row)
    cell = format_addr(col, line)
    return Observation(
        row_key=row.row_key,
        label=row.label,
        period_id=period.period_key,
        value=value,
        value_status=value_status,
        normalized_value=None if normalized is None else str(normalized),
        scale_factor=row.scale_factor,
        unit=_unit(row),
        formula=_formula(row, cell, value_status, by_cell),
        source=ObservationSource(sheet=row.sheet, cell=cell),
        timeline=ObservationTimeline(
            axis_id=axis_id,
            start_date=period.start_date,
            end_date=period.end_date,
            group_key=period.group_key,
            flags=dict(period.flags),
        ),
    )


def _params_row(
    block: FinancialBlock,
    row: BlockRow,
    by_cell: dict[str, FormulaLink],
    *,
    periods: set[str],
) -> list[Observation]:
    cells = sorted(
        (cell for cell in row.cells if cell.role in _VALUE_ROLES),
        key=lambda cell: cell.col,
    )
    series = next(
        (
            item
            for item in row.series
            if item.axis_id == block.block_id or item.axis_id in block.axis_ids
        ),
        None,
    )
    out: list[Observation] = []
    for cell in cells:
        period_id = _params_period_id(block, cell)
        if periods and period_id not in periods:
            continue
        # series.values lines up with block.periods. A row that fills only
        # the later column still stores that column's value there, not at
        # the index of the filled cell.
        index = _period_index(block, cell.col)
        if series is not None and index is not None:
            text = _at(series.values, index)
            status = _at(series.value_statuses, index)
            normalized = _at(series.normalized_values, index)
        else:
            text = cell.cached_value
            status = None
            normalized = _at(row.normalized_values, index) if index is not None else None
        value, value_status = _cache(
            None if text is None else str(text),
            None if status is None else str(status),
        )
        addr = cell.addr or format_addr(cell.col, row.row)
        out.append(
            Observation(
                row_key=row.row_key,
                label=row.label,
                period_id=period_id,
                value=value,
                value_status=value_status,
                normalized_value=None if normalized is None else str(normalized),
                scale_factor=row.scale_factor,
                scenario=cell.header or None if cell.role == "value" else None,
                unit=_unit(row),
                formula=_formula(row, addr, value_status, by_cell),
                source=ObservationSource(sheet=row.sheet, cell=addr),
            )
        )
    return out


def _period_index(block: FinancialBlock, col: int) -> int | None:
    for index, period in enumerate(block.periods):
        if isinstance(period, dict) and period.get("col") == col:
            return index
    return None


def _params_period_id(block: FinancialBlock, cell) -> str:
    for period in block.periods:
        if not isinstance(period, dict) or period.get("col") != cell.col:
            continue
        key = period.get("period_key")
        if key:
            return str(key)
    if cell.header:
        return cell.header
    return cell.addr or format_addr(cell.col, 0)
