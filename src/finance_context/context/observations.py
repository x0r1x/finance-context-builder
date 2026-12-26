"""Observation slice. Joins a row, one period, and the matching formula link."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from pathlib import Path

from finance_context.context.copy_units import (
    CopyPoint,
    _proven_sources,
    apply_local_scale,
    cached_cells,
    copy_caches,
    copy_cell_accepts,
    inherit_copy_unit,
    source_path_contains,
)
from finance_context.context.measure import has_currency_pair
from finance_context.context.series import excludes_measure, scale_factor_for
from finance_context.excel.a1 import format_addr, parse_addr, value_coord
from finance_context.graph.models import FormulaLink
from finance_context.graph.value_sources import populated_caches_agree
from finance_context.labels import own_label_contains
from finance_context.models.context import (
    BlockRow,
    ContextDocument,
    ContextPeriod,
    FinancialBlock,
    RowSeries,
)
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
                    (item, row) for item in _row_observations(
                        block, row, axes, by_cell, periods, local=cell_cache is not None,
                    )
                )
    selected = found[:limit]
    if cell_cache is not None:
        _inherit_copy_units(context, axes, selected, by_cell.values(), cell_cache)
        local = [
            (item, row) for item, row in selected
            if item.scale_factor is None and item.normalized_value is not None
            and item.unit.kind in {"money", "price"} and item.unit.currency
            and sum(1 for c in row.cells if c.role == "unit" and c.cached_value) == 1
        ]
        if local:
            caches = cached_cells(cell_cache, [_cell_id(item) for item, _ in local])
            by_addr = {f"{c['sheet']}!{c['addr']}": c for c in caches}
            for item, row in local:
                if cache := by_addr.get(_cell_id(item)):
                    apply_local_scale(item, row, cache)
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
    *,
    local: bool = False,
) -> list[Observation]:
    if block.kind in {"params", "key_value", "matrix"}:
        return _params_row(block, row, by_cell, periods=periods, local=local)
    return _timeline_row(block, row, axes, by_cell, periods=periods, local=local)


def _cell_id(item: Observation) -> str:
    return f"{item.source.sheet}!{item.source.cell}"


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
    }
    for cell, target in confirmed.items():
        if target == cell and cell in needed:
            proven[cell] = cell
    if not proven:
        return
    resolver = CopyResolver(proven, cells)
    for block in context.blocks:
        for row in block.rows:
            resolver.record(block, row, axes)
    for item, row in selected:
        resolver.apply(_cell_id(item), item, row)


class CopyResolver:
    """Resolve a physical copy using only the original, local measurements.

    Both the publisher and the slice use this index. Source views are
    independent of row order and never contain a previously inherited result.
    """

    def __init__(self, sources: dict[str, str], cells: dict):
        self.cells = cells
        self.proven = {
            cell: source for cell, source in sources.items()
            if cell == source or populated_caches_agree(
                str(cells.get(cell, {}).get("cached_value") or ""),
                str(cells.get(source, {}).get("cached_value") or ""),
            )
        }
        self.origins = set(self.proven.values())
        self.rows = set()
        self.cols = set()
        for ref in self.origins:
            sheet, addr = ref.rsplit("!", 1)
            col, line = parse_addr(addr)
            self.rows.add((sheet, line))
            self.cols.add((sheet, col))
        self.views: dict[str, list[tuple[CopyPoint, BlockRow]]] = {}
        self._verified: dict[str, str] = {}
        self._has_candidate: dict[str, bool] = {}

    def record(self, block: FinancialBlock, row: BlockRow, axes: dict) -> None:
        if row.value_col:
            if (row.sheet, row.value_col) not in self.cols:
                return
        elif (row.sheet, row.row) not in self.rows:
            return
        # Retain the row label and its unit cells, never its arrays of
        # values, formulas, neighbors, other role cells or timeline objects.
        view = BlockRow(
            row_key=row.row_key, sheet=row.sheet, row=row.row, label=row.label, kind=row.kind,
            cells=[c for c in row.cells if c.role == "unit"], hints=row.hints,
            scale_factor=row.scale_factor,
        )
        unit = _unit(row)
        for item in _row_observations(block, row, axes, {}, set(), local=True):
            ref = _cell_id(item)
            if ref in self.origins:
                point = CopyPoint(
                    row.label, item.value, item.normalized_value, unit, row.scale_factor,
                )
                self.views.setdefault(ref, []).append((point, view))

    def _candidate(self, ref: str) -> bool:
        return any(
            point.value is not None and point.unit.kind in {"money", "ratio", "price"}
            for point, _ in self.views.get(ref, ())
        )

    def apply(self, cell: str, item: Observation | CopyPoint, row: BlockRow) -> None:
        if not (
            item.value is not None and item.unit.kind in (None, "money", "price")
            and (item.scale_factor is None or item.unit.currency is None)
        ):
            return
        # Views are complete before the first lookup. Cache only whether a
        # candidate exists, never a refusal specific to this target or format.
        source = self.proven.get(cell)
        if source is None or not source_path_contains(
            source, self.proven, self._candidate, self._has_candidate,
        ):
            return
        chain = _proven_sources(cell, self.proven, verified=self._verified)
        if not chain:
            return
        origin = _money_context_origin(chain, self.views, self.cells)
        if origin is not None and origin in self.cells and cell in self.cells:
            # The suffix has already passed the full currency, scale, cache,
            # format and cycle checks. Only a complete money unit proves that
            # every hop up to it accepts the same denomination. Keep checking
            # the immediate source, the origin itself and everything after it.
            if origin != chain[0]:
                unit = _published_unit(self.views, origin)
                if unit and unit[0] == "money" and unit[3] is not None:
                    for hop in chain:
                        if hop == origin:
                            break
                        self._verified[hop] = origin
            inherit_copy_unit(
                item, row, self.cells[cell], self.views.get(origin, ()), self.cells[origin],
            )

    def publish(self, block: FinancialBlock, row: BlockRow, axes: dict) -> None:
        """Publish checked numbers in-place, without spreading a unit to other periods."""
        if row.scale_factor is not None and row.hints.currency is not None:
            return
        for series in row.series:
            for i, raw in enumerate(series.values):
                if raw is None:
                    continue
                if block.kind in {"params", "key_value", "matrix"}:
                    col, line = block.periods[i]["col"], row.row
                else:
                    period = axes[series.axis_id].periods[i]
                    col, line = value_coord(row.value_col, period.row, period.col, row.row)
                cell = f"{row.sheet}!{format_addr(col, line)}"
                if cell not in self.proven:
                    continue
                before = series.normalized_values[i]
                point = CopyPoint(row.label, raw, before, _unit(row), row.scale_factor)
                self.apply(cell, point, row)
                if point.normalized_value != before:
                    series.local_normalized_values[i] = before
                    series.normalized_values[i] = point.normalized_value
        if row.series:
            row.normalized_values = list(row.series[0].normalized_values)


def _published_unit(
    views: dict[str, list[tuple[CopyPoint, BlockRow]]], cell: str,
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
    views: dict[str, list[tuple[CopyPoint, BlockRow]]],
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
        # A direct copy can use its source's own quote or price. Never
        # infer a denominator through an intervening monetary amount.
        if cell == chain[0] and kind in {"ratio", "price"}:
            return cell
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


def _normalized(series: RowSeries, index: int, *, local: bool) -> str | None:
    if local and index in series.local_normalized_values:
        return series.local_normalized_values[index]
    return _at(series.normalized_values, index)


def _timeline_row(
    block: FinancialBlock,
    row: BlockRow,
    axes: dict,
    by_cell: dict[str, FormulaLink],
    *,
    periods: set[str],
    local: bool = False,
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
        else:
            values = series.values
            statuses = series.value_statuses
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
                    normalized=(
                        _normalized(series, index, local=local) if series is not None
                        else _at(row.normalized_values, index)
                    ),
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
    local: bool = False,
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
            normalized = _normalized(series, index, local=local)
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
