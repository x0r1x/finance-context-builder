"""Evidence for one observation that copies an amount, FX quote or price."""

import logging
from collections.abc import Sequence
from pathlib import Path

from finance_context.context.assemble import (
    _display_divisor,
    _display_scales,
    _non_monetary_row_label,
    _resolved_hints,
)
from finance_context.context.measure import (
    Measure,
    _format_has_dimension_marker,
    _has_percent_operator,
    _number_format_currencies,
    _observed_numeric_formats,
    _parse_format,
    format_named_scales,
    has_currency_pair,
    is_physical_unit_caption,
    negated_unit,
    parse_measure,
)
from finance_context.context.series import excludes_measure, normalize_value, scale_factor_for
from finance_context.excel.dates import is_date_format
from finance_context.graph.models import FormulaLink
from finance_context.graph.value_sources import matching_numeric_caches, value_sources
from finance_context.layout.models import LayoutRow
from finance_context.layout.units import annotated_unit_caption
from finance_context.models.context import BlockRow
from finance_context.models.observation import Observation, ObservationUnit
from finance_context.store.fs import cache_columns, read_parquet_dicts

_LOGGER = logging.getLogger("finance_context.pipeline")


def _proven_sources(start: str, proven: dict[str, str]) -> list[str] | None:
    """Return the full confirmed path, or None if it enters a cycle."""
    seen = {start}
    chain: list[str] = []
    current = proven.get(start)
    while current is not None:
        if current in seen:
            return None
        seen.add(current)
        chain.append(current)
        current = proven.get(current)
    return chain


def cached_cells(path: Path, refs: Sequence[str]) -> list[dict]:
    """Читаем только выбранные физические позиции, включая тип в новых публикациях."""
    wanted: dict[str, set[str]] = {}
    for ref in refs:
        sheet, sep, addr = ref.rpartition("!")
        if sep:
            wanted.setdefault(sheet, set()).add(addr)
    if not wanted:
        return []
    where = " OR ".join("(sheet = ? AND addr = ANY(?))" for _ in wanted)
    params = [item for sheet, addrs in wanted.items() for item in (sheet, sorted(addrs))]
    return read_parquet_dicts(
        path,
        cache_columns(path, ["sheet", "addr", "cached_value", "number_format", "formula_raw"]),
        where=where,
        params=params,
    )


def copy_caches(path: Path, links: Sequence[FormulaLink]) -> tuple[dict, dict[str, str]]:
    """Повторно проверяем происхождение, в том числе у старых публикаций."""
    rows = cached_cells(path, [ref for link in links for ref in (link.cell, *link.refs)])
    by_cell = {f"{row['sheet']}!{row['addr']}": row for row in rows}
    confirmed = value_sources(
        path.parent.parent,
        (
            (link.cell, link.formula, link.refs)
            for link in links
            if (
                link.formula is not None
                and by_cell.get(link.cell, {}).get("formula_raw") == link.formula
            )
        ),
        cells=rows,
        include_self=True,
    )
    return by_cell, confirmed


def _format_conflicts(
    fmt: str, cached: str, currency: str, scale: str | None, *, display_only: bool = False,
) -> bool:
    sections = _observed_numeric_formats(fmt, cached)
    if len(sections) != 1:
        return True  # No applicable section, or no proof of which one is active.
    for section in sections:
        if _parse_format(section).unit in {"ratio", "price"}:
            _LOGGER.info(
                "copy_unit_skip reason=non_monetary_format"
            )
            return True
        codes = _number_format_currencies(section)
        scales = format_named_scales(section, currency)
        if (
            (codes and codes != {currency})
            or (scales and scales != {scale})
            or _has_percent_operator(section)
            or is_date_format(section)
            or _format_has_dimension_marker(section)
            or (_display_scales(section) and not display_only)
        ):
            return True
    return False


def accepts_quote(label: str, cache: dict) -> bool:
    """A blank unit cell can pass a quote through a general monetary header."""
    fmt = cache.get("number_format") or "General"
    raw = str(cache.get("cached_value") or "")
    return (
        not excludes_measure(cache) and not _non_monetary_row_label(label)
        and not has_currency_pair(label) and parse_measure(label=label) == Measure()
        and not _format_conflicts(fmt, raw, "", None)
    )


def matches_display(fmt: str, raw: str, scale: str | None, factor: int | None) -> bool:
    """A scaled display can name either the stored or the displayed denomination."""
    nominal = scale_factor_for(scale)
    if not factor or nominal in (None, 1):
        return False
    divisors = {_display_divisor(f) for f in _observed_numeric_formats(fmt, raw)}
    return len(divisors) == 1 and 1 not in divisors and nominal in (
        factor, factor * divisors.pop(),
    )


def confirmed_storage(nominal: Measure, source: Measure | None, cache: dict) -> Measure | None:
    """Only a checked incoming edge can explain the divisor in a display caption."""
    if not (
        source and source.unit == nominal.unit and source.currency == nominal.currency
        and source.per == nominal.per and nominal.currency
    ):
        return None
    fmt = cache.get("number_format") or "General"
    raw = str(cache.get("cached_value") or "")
    if matches_display(fmt, raw, nominal.scale, scale_factor_for(source.scale)) and not (
        _format_conflicts(fmt, raw, nominal.currency, nominal.scale, display_only=True)
    ):
        return source
    return None


def declared_storage(
    row: LayoutRow | BlockRow, text: str | None, cache: dict, source: Measure | None,
) -> Measure | None:
    """Local evidence that can be transmitted to another physical cell.

    Resolve the caption as for publication, without report defaults. A display
    section can veto the transfer but cannot declare a storage unit by itself.
    """
    if excludes_measure(cache):
        return None
    hints = _resolved_hints(row, text, unit_from_cell=text)
    measure = Measure(hints.unit, hints.currency, hints.scale, hints.unit_per)
    fmt = cache.get("number_format") or "General"
    raw = str(cache.get("cached_value") or "")
    if measure.unit == "ratio":
        caption = annotated_unit_caption(text) or text
        pair = caption if has_currency_pair(caption) else row.label
        sections = _observed_numeric_formats(fmt, raw)
        if not has_currency_pair(pair) or len(sections) != 1:
            return None
        active = sections[0]
        if (
            _display_scales(active) or _has_percent_operator(active) or is_date_format(active)
            or _format_has_dimension_marker(active)
            or _parse_format(active).unit == "price"
            or (_number_format_currencies(active) | _number_format_currencies(caption or ""))
            - _number_format_currencies(pair)
        ):
            return None
        return measure
    if measure.unit not in {"money", "price"} or not measure.currency:
        return None
    if _format_conflicts(fmt, raw, measure.currency, measure.scale):
        return confirmed_storage(measure, source, cache)
    return measure


def _compatible(
    row: BlockRow, cache: dict, currency: str, scale: str | None, factor: int | None,
) -> bool:
    hints = row.hints
    if (
        hints.unit not in (None, "money")
        or hints.currency not in (None, currency)
        or row.scale_factor not in (None, factor)
        or _non_monetary_row_label(row.label)
    ):
        return False
    number_format = cache.get("number_format") or "General"
    raw = str(cache.get("cached_value") or "")
    for cell in row.cells:
        if cell.role != "unit" or not cell.cached_value:
            continue
        measure = parse_measure(cell.cached_value)
        if (
            negated_unit(cell.cached_value)
            or is_physical_unit_caption(
                annotated_unit_caption(cell.cached_value) or cell.cached_value
            )
            or measure.unit not in (None, "money")
            or measure.currency not in (None, currency)
            or scale_factor_for(measure.scale) not in (None, factor)
        ):
            return False
    return not _format_conflicts(number_format, raw, currency, scale)


def copy_cell_accepts(
    rows: Sequence[BlockRow],
    cache: dict,
    currency: str,
    scale: str | None,
    factor: int | None,
) -> bool:
    """True when this hop can sit in front of a later money unit."""
    if excludes_measure(cache):
        logging.getLogger("finance_context.pipeline").info("copy_skip reason=non_numeric_hop")
        return False
    if rows:
        return all(_compatible(row, cache, currency, scale, factor) for row in rows)
    return not _format_conflicts(
        cache.get("number_format") or "General",
        str(cache.get("cached_value") or ""),
        currency,
        scale,
    )


def apply_local_scale(item: Observation, unit: str, cache: dict) -> None:
    """A local denomination can apply in just the unscaled display sections."""
    if excludes_measure(cache) or not matching_numeric_caches(
        str(cache.get("cached_value") or ""), item.value or "",
    ):
        return
    measure = parse_measure(unit)
    factor = scale_factor_for(measure.scale)
    if (
        factor in (None, 1) or measure.unit != item.unit.kind
        or measure.currency != item.unit.currency
        or normalize_value(item.value, factor) != item.normalized_value
        or _format_conflicts(
            cache.get("number_format") or "General", item.value or "",
            measure.currency or "", measure.scale,
        )
    ):
        return
    item.unit.scale = measure.scale
    item.scale_factor = factor


def inherit_copy_unit(
    target: Observation,
    target_row: BlockRow,
    target_cache: dict,
    sources: Sequence[tuple[Observation, BlockRow]],
    source_cache: dict,
) -> None:
    """Apply one checked source measurement, leaving the raw observation intact."""
    if has_currency_pair(target_row.label):
        _LOGGER.info("copy_skip reason=currency_pair_requires_local_unit")
        return
    if target.normalized_value is None and any(c.role == "unit" for c in target_row.cells):
        _LOGGER.info("copy_skip reason=unresolved_target_unit")
        return
    if excludes_measure(target_cache) or excludes_measure(source_cache):
        logging.getLogger("finance_context.pipeline").info("copy_skip reason=non_numeric_cache")
        return
    raw = target_cache.get("cached_value")
    original = source_cache.get("cached_value")
    if not (
        raw and original and matching_numeric_caches(raw, original)
        and target.value and matching_numeric_caches(raw, target.value)
    ):
        return
    # Multiple layout views of one physical cell must agree. Never choose the
    # first match when one view is unscaled or identifies a different unit.
    viewed = [(source, row) for source, row in sources if source.value is not None]
    if any(not matching_numeric_caches(source.value or "", original) for source, _ in viewed):
        return
    units = {
        (source.unit.kind, source.unit.currency, source.unit.scale, source.scale_factor)
        for source, _ in viewed
    }
    if len(units) != 1:
        return
    kind, currency, scale, factor = next(iter(units))
    if (
        kind in {"money", "price"} and kind == target.unit.kind
        and currency and currency == target.unit.currency
        and factor and factor == scale_factor_for(scale) and target.scale_factor is None
        and not _non_monetary_row_label(target_row.label)
    ):
        captions = [c.cached_value for c in target_row.cells if c.role == "unit" and c.cached_value]
        if len(captions) <= 1 and not any(negated_unit(text) for text in captions):
            nominal = parse_measure(captions[0] if captions else None, target_row.label)
            source = Measure(kind, currency, scale, nominal.per)
            if (
                confirmed_storage(nominal, source, target_cache)
                and (kind != "price" or (
                    nominal.per and all(row.hints.unit_per == nominal.per for _, row in viewed)
                ))
                and target.normalized_value == normalize_value(raw, factor)
                and all(o.normalized_value == target.normalized_value for o, _ in viewed)
            ):
                target.unit.scale = scale
                target.scale_factor = factor
                return
    if kind in {"ratio", "price"}:
        # A price needs one denominator across all layout views. A bare
        # ratio (e.g. an index) is not evidence of an exchange rate.
        if kind == "price":
            denominators = {row.hints.unit_per for _, row in viewed}
            if (
                len(denominators) != 1 or not all(denominators)
                or not currency or factor is None or scale_factor_for(scale) != factor
            ):
                return
        elif any(
            not has_currency_pair(row.label)
            and not any(
                c.role == "unit"
                and has_currency_pair(annotated_unit_caption(c.cached_value) or c.cached_value)
                for c in row.cells
            )
            for _, row in viewed
        ):
            return
        if (
            target.unit.kind or target.unit.currency or target.scale_factor is not None
            or any(c.role == "unit" and c.cached_value for c in target_row.cells)
            or not accepts_quote(target_row.label, target_cache)
        ):
            return
        normalized = normalize_value(raw, factor)
        if normalized is not None and all(o.normalized_value == normalized for o, _ in viewed):
            target.unit = ObservationUnit(kind=kind, currency=currency, scale=scale)
            target.scale_factor = factor
            target.normalized_value = normalized
        return
    if kind != "money" or currency is None:
        return
    # Currency without a scale. Keep it and leave the multiplier unset.
    # The source cell's own format is why the scale is missing, so only the
    # copy's row is checked. Do not walk on and do not apply a factor.
    if scale is None and factor is None:
        if target.scale_factor is not None or target.unit.currency not in (None, currency):
            return
        if not _compatible(target_row, target_cache, currency, None, None):
            return
        target.unit = ObservationUnit(kind="money", currency=currency)
        # У итога может быть известна валюта без номинала. Копия такого
        # кэша не подтверждает, что сам кэш выражен в базовых единицах.
        if any(source.normalized_value is None for source, _ in viewed):
            _LOGGER.info("copy_normalization_skip reason=source_not_normalized")
            target.normalized_value = None
        return
    if scale is None or factor is None or scale_factor_for(scale) != factor:
        return
    if not (
        all(_compatible(row, source_cache, currency, scale, factor) for _, row in viewed)
        and _compatible(target_row, target_cache, currency, scale, factor)
    ):
        return
    if target.scale_factor is not None and target.unit.currency is not None:
        return  # Its own confirmed measurement already wins.
    normalized = normalize_value(raw, factor)
    if normalized is not None:
        target.unit = ObservationUnit(kind="money", currency=currency, scale=scale)
        target.scale_factor = factor
        target.normalized_value = normalized
