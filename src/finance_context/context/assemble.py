from __future__ import annotations

import re

from finance_context.context.measure import (
    _NEGATED_SCALE,
    Measure,
    _combine_measure,
    _format_has_dimension_marker,
    _has_percent_operator,
    _label_has_dimension_marker,
    _number_format_currencies,
    _observed_numeric_formats,
    _parse_text,
    compound_measure,
    format_named_scales,
    has_currency_pair,
    is_physical_unit_caption,
    parse_measure,
)
from finance_context.context.series import normalize_series, scale_factor_for, value_status
from finance_context.excel.a1 import value_coord
from finance_context.layout.cells import parse_number
from finance_context.layout.models import LayoutRow, published_row_key
from finance_context.layout.periods import display_cell_text
from finance_context.layout.relations import RowRelation
from finance_context.layout.units import annotated_unit_caption, is_block_unit_caption
from finance_context.models.context import (
    BlockRow,
    NumericSummary,
    RoleCell,
    RowHints,
    RowSeries,
)
from finance_context.vocab import ValueStatus

_SERIES_KINDS = {"fact", "flag", "helper"}
_FORMAT_LITERAL = re.compile(r'"[^"]*"|\[[^\]]*\]|[\\_*].')
_DISPLAY_SCALE = re.compile(r"[0#?],+(?![0#?,.])")

# A report banner is a default for monetary amounts, not evidence against an
# explicit quantity label or a dimensionless ratio. Keep unknown row units
# unchanged rather than adding a new unit classification to published facts.
_QUANTITY_LABEL = re.compile(
    r"^\s*(?:(?:units?\s+(?:sold|produced|shipped)|number\s+of|число|количество|численность)\b|"
    r"(?:total\s+)?head\s*count(?=\s*(?:$|\(|[,;]))|"
    r"средневзвешенное\s+(?:число|количество)\s+(?:[а-яё]+\s+)*акций\b|"
    r"(?:(?:обыкновенные|привилегированные)\s+)?акции\s+в\s+обращении\b|"
    r"days\s+in\s+(?:the\s+)?period\b|"
    r"(?:(?:(?:basic|diluted)\s+)?weighted\s+average\s+(?:number\s+of\s+)?"
    r"(?:(?:basic|diluted)\s+)?(?:(?:ordinary|common|preferred|preference)\s+)?shares|"
    r"(?:(?:ordinary|common|preferred|preference)\s+)?shares\s+outstanding)\b)",
    re.IGNORECASE,
)
_MATURITY_LABEL = re.compile(r"^\s*(?:срок\s+погашения|time\s+to\s+maturity)\b", re.I)
# A maturity label ending in a bounded period names the bucket. Require a
# comparison/range (not just a unit like "in years" or a number in the label).
_MATURITY_NUMBER = (
    r"(?:\d+(?:[.,]\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|одно(?:го)?|один|дв(?:а|ух)|тр(?:и|[её]х)|четыр(?:е|[её]х)|"
    r"пят[ьи]|шест[ьи]|сем[ьи]|восемь|восьми|девят[ьи]|десят[ьи])"
)
_MATURITY_UNIT = (
    r"(?:лет|год(?:а|ов)?|мес(?:яц(?:а|ев)?)?\.?|дн(?:ей|я|\.)|"
    r"years?|yrs?\.?|months?|mos?\.?|days?)"
)
_MATURITY_PREFIX = (
    r"(?:свыше|более|менее|до|не\s+(?:более|менее)|over|under|more\s+than|"
    r"less\s+than|at\s+(?:least|most)|up\s+to|within)\s+|[<>≤≥]=?\s*"
)
_MATURITY_SUFFIX = r"\s+(?:включительно|inclusive)"
_MATURITY_OPEN_END = r"\s+(?:и\s+(?:более|выше|менее)|(?:or|and)\s+(?:more|less|above|over))"
_MATURITY_BUCKET = re.compile(
    rf"\s*(?::|[-–—])?\s*(?:"
    rf"(?:{_MATURITY_PREFIX}){_MATURITY_NUMBER}\s*{_MATURITY_UNIT}(?:{_MATURITY_SUFFIX})?|"
    rf"(?:(?:от|from)\s+)?{_MATURITY_NUMBER}(?:\s*{_MATURITY_UNIT})?"
    rf"\s*(?:до|to|[-–—])\s*{_MATURITY_NUMBER}\s*{_MATURITY_UNIT}(?:{_MATURITY_SUFFIX})?|"
    rf"{_MATURITY_NUMBER}(?:\s*\+\s*{_MATURITY_UNIT}|\s*{_MATURITY_UNIT}{_MATURITY_OPEN_END})"
    rf")\s*",
    re.I,
)
_RATIO_LABEL = re.compile(
    r"^\s*(?:dscr\b|(?:(?:interest|debt\s+service)\s+)?coverage\s+ratio\b|"
    r"коэффициент(?:ы|а|ов)?\b|коэф\.(?=\s|$)|"
    r"(?:(?:net\s+)?debt|(?:чистый\s+|общий\s+)?долг)\s*(?:/|[- ]to[- ])\s*"
    r"(?:ebitda|equity|собственн\w+\s+(?:средств\w*|капитал\w*))\b)",
    re.IGNORECASE,
)
_RATIO_SUFFIX = re.compile(r"\bratio\s*\)?\s*$", re.IGNORECASE)
# Match complete conventional margin/return names, not any occurrence of
# "margin": "Gross margin amount" and "Сумма маржи" can be monetary.
_PROFITABILITY_LABEL = re.compile(
    r"\s*(?:"
    r"(?:валовая|операционная|чистая)\s+маржа|маржа\s+(?:по\s+)?(?:ebitda|ebit)|"
    r"(?:ebitda|ebit|валовая|операционная|чистая)\s+рентабельность|"
    r"рентабельность(?:\s+(?:по\s+)?(?:продаж|активов|собственного\s+капитала|"
    r"инвестированного\s+капитала|инвестиций|ebitda|ebit))?|"
    r"(?:gross|operating|net)(?:\s+profit)?\s+margin|(?:ebitda|ebit)\s+margin|"
    r"return\s+on\s+(?:sales|assets|equity|investments?|(?:invested|employed)\s+capital|"
    r"capital\s+employed)|ro[asei]|ro(?:ce|ic)"
    r")(?:\s*\([^)]*\))?\s*",
    re.IGNORECASE,
)
# Day counts and basic EPS are not a money stock. A trailing day word counts
# only after a comma, so "Выручка за 30 дней" stays monetary. "Прибыль на акцию"
# without the basic/diluted qualifier stays monetary: the banner tests lock it.
_DAY_COUNT_LABEL = re.compile(
    r"^\s*(?:дни\b|.*,\s*дн(?:ей|я|\.)\s*$)",
    re.IGNORECASE,
)
_PER_SHARE_LABEL = re.compile(
    r"^\s*(?:базовая|разводн[её]нная)\s+прибыль\s+на\s+акцию\s*$"
    r"|^\s*(?:basic|diluted)\s+earnings\s+per\s+share\s*$",
    re.IGNORECASE,
)


def block_label_col(
    layout_row: LayoutRow, share_label: bool, label_col: int | None
) -> int | None:
    """Label column only when this sheet row also belongs to another block."""
    if layout_row.value_col or not share_label:
        return None
    if label_col is not None:
        return label_col
    return layout_row.label_col


def _row_for_layout(
    *,
    sheet_name: str,
    block_id: str,
    layout_row: LayoutRow,
    layout_row_parent: str | None,
    headers: list,
    value_headers: list,
    by_addr: dict[tuple[str, int, int], dict],
    date1904: bool,
    label_path: list[str],
    neighbors: list[str],
    formula: str | None,
    neighbor_ranges: list[str] | None = None,
    formula_exceptions: list[str],
    numeric_summary: NumericSummary | None,
    hints: RowHints,
    role_cells: list[RoleCell],
    series_unit: str | None,
    series: list[RowSeries] | None = None,
    share_label: bool = False,
    label_col: int | None = None,
) -> BlockRow:
    row_num = layout_row.row
    shared_col = block_label_col(layout_row, share_label, label_col)
    row_key = published_row_key(
        sheet_name, row_num, block_id, layout_row.value_col, label_col=shared_col
    )
    keep_cols = {header.col for header in value_headers}
    values: list[str | None] = []
    statuses: list[ValueStatus] = []
    for header in headers:
        if header.col not in keep_cols:
            values.append(None)
            statuses.append("not_applicable")
            continue
        col, line = value_coord(
            layout_row.value_col,
            getattr(header, "row", None),
            int(header.col),
            row_num,
        )
        cell = by_addr.get((sheet_name, line, col))
        cached = None if cell is None else cell.get("cached_value")
        fmt = None if cell is None else cell.get("number_format")
        displayed = display_cell_text(
            cached if cached is not None else None,
            fmt,
            date1904=date1904,
        )
        if displayed is not None:
            cached = displayed
        text = None if cached in (None, "") else str(cached)
        values.append(text)
        structural = layout_row.kind not in _SERIES_KINDS and text is None
        statuses.append(value_status(text, applicable=not structural))
    unit = hints.unit or series_unit
    factor = scale_factor_for(hints.scale)
    if series:
        # ``_series_numbers`` already normalized these values with this factor.
        values = list(series[0].values)
        statuses = list(series[0].value_statuses)
        normalized = list(series[0].normalized_values)
    else:
        normalized = normalize_series(values, factor)
    return BlockRow(
        row_key=row_key,
        sheet=sheet_name,
        row=row_num,
        value_col=layout_row.value_col,
        label=layout_row.label,
        parent_label=layout_row_parent,
        unit=unit,
        scale_factor=factor,
        values=values,
        value_statuses=statuses,
        normalized_values=normalized,
        series=list(series or []),
        kind=layout_row.kind,
        indent=layout_row.indent,
        hidden=layout_row.hidden,
        check_row=layout_row.check_row,
        label_path=label_path,
        neighbors=neighbors,
        neighbor_ranges=list(neighbor_ranges or []),
        formula=formula,
        formula_exceptions=formula_exceptions,
        numeric_summary=numeric_summary,
        hints=hints,
        cells=role_cells,
    )


def _relations_for_block(relations: list[RowRelation], block_id: str) -> list[dict]:
    out: list[dict] = []
    for rel in relations:
        keys = [rel.source_row_key, rel.target_row_key, *rel.member_row_keys]
        if any(key and key.endswith(f"|{block_id}") for key in keys):
            out.append(rel.model_dump(mode="json"))
    return out


def _non_monetary_row_label(label: str) -> bool:
    maturity = _MATURITY_LABEL.match(label)
    return bool(
        _label_has_dimension_marker(label) or _QUANTITY_LABEL.match(label)
        or _NEGATED_SCALE.search(label)
        or (maturity and not _MATURITY_BUCKET.fullmatch(label[maturity.end():]))
        or _RATIO_LABEL.match(label) or _RATIO_SUFFIX.search(label)
        or _PROFITABILITY_LABEL.fullmatch(label)
        or _DAY_COUNT_LABEL.match(label) or _PER_SHARE_LABEL.match(label)
    )


def _display_scales(fmt: str) -> bool:
    return bool(_DISPLAY_SCALE.search(_FORMAT_LITERAL.sub("", fmt)))


def _display_divisor(fmt: str) -> int:
    """Each trailing comma divides by 1000. Supported storage scales end at bn."""
    match = _DISPLAY_SCALE.search(_FORMAT_LITERAL.sub("", fmt))
    return 1000 ** min(len(match[0]) - 1, 4) if match else 1


def _section_unit(row: LayoutRow, current: str | None) -> str | None:
    """A unit inside a block applies only until the next section."""
    if is_block_unit_caption(row.label) and not has_currency_pair(row.label):
        return row.label.strip()
    return None if row.kind == "abstract" else current


def _mixed_display(samples) -> bool:
    """An unstyled numeric cell uses General. Blanks are not evidence."""
    divisions = set()
    for fmt, cached in samples:
        sections = _observed_numeric_formats(fmt or "General", cached)
        if len(sections) == 1:
            divisions.add(_display_scales(sections[0]))
        if len(divisions) == 2:
            return True
    return False


def _storage_hints(hints: RowHints, formats: list[str]) -> RowHints:
    # A caption can describe the displayed thousands. It cannot by itself
    # prove that the stored numbers need another multiplier.
    if (
        hints.unit in {"money", "price"} and hints.scale not in (None, "unit")
        and any(_display_scales(fmt) for fmt in formats)
    ):
        hints.scale = None
    return hints


def _resolved_hints(
    layout_row: LayoutRow | BlockRow,
    unit_text: str | None = None,
    *,
    unit_from_cell: str | None = None,
    number_formats: list[tuple[str | None, str | None]] | None = None,
    report_unit: str | None = None,
) -> RowHints:
    """Retain row text evidence when active number formats disagree.

    unit_text may be inherited, while unit_from_cell is strictly local.
    Conflicting formats cannot author a row-wide measurement. Keep
    the established percent-format override for a monetary caption when
    the active formats do not disagree on dimension. A named scale in
    those sections blocks the banner multiplier unless it is exactly
    the banner's own scale.
    """
    # A dedicated dimension marker is stronger evidence than a currency
    # mentioned in the caption or inherited from styles. Do not use the
    # report's monetary multiplier or invent a new published unit.
    caption = annotated_unit_caption(unit_from_cell) or unit_from_cell
    if caption and is_physical_unit_caption(caption):
        return _measure_hints(parse_measure(unit_from_cell))
    label = layout_row.label or ""
    label_measure = _parse_text(label)
    compound = compound_measure(caption.strip()) if caption else None
    if compound and compound.unit == "ratio":
        return _measure_hints(compound)
    # Валюта котировки в отдельной колонке не превращает курс в сумму.
    if has_currency_pair(label) and (not compound or compound.unit == "money"):
        if label_measure.unit == "ratio":
            return _measure_hints(label_measure)
        unit_text = unit_from_cell
        report_unit = None
    maturity = _MATURITY_LABEL.match(label)
    maturity_bucket = maturity and _MATURITY_BUCKET.fullmatch(label[maturity.end():])
    if maturity_bucket and label_measure.unit in ("years", "count"):
        # In a maturity band the time bounds describe the bucket, not
        # the unit of the values on the row.
        label_measure = Measure()
    use_report_unit = (
        report_unit and label_measure == Measure() and not unit_from_cell and not unit_text
        and not _non_monetary_row_label(label)
    )
    samples = number_formats or []
    # Text-only rows still carry legacy format hints (e.g. a unit marker
    # in a percentage-styled series). Numeric rows use active sections only.
    numeric = any(value is not None and parse_number(value) is not None for _fmt, value in samples)
    if numeric:
        formats = [
            section for fmt, value in samples if fmt
            for section in _observed_numeric_formats(fmt, value)
        ]
    else:
        formats = [fmt for fmt, _value in samples if fmt]
    if compound and compound.unit == "price":
        return _storage_hints(_measure_hints(compound), formats)
    currencies = {
        code for fmt in formats if not _has_percent_operator(fmt)
        for code in _number_format_currencies(fmt)
    }
    dimension_marker = any(map(_format_has_dimension_marker, formats))
    has_percent = any(map(_has_percent_operator, formats))
    mixed_dimensions = numeric and sum((bool(currencies), dimension_marker, has_percent)) > 1
    mixed_currencies = (numeric or bool(report_unit)) and len(currencies) > 1

    if mixed_dimensions or mixed_currencies:
        # Do not backfill a resolved unit cell with parts of an incompatible
        # label. Both are row-level evidence, unlike a caption or format.
        explicit = parse_measure(unit_from_cell)
        if explicit.unit is None:
            explicit = _combine_measure(unit_from_cell, label_measure)
        if explicit.unit is not None:
            return _storage_hints(_measure_hints(explicit), formats)
        if mixed_dimensions:
            return RowHints()

    hinted = _combine_measure(unit_text, label_measure, formats)
    if mixed_currencies and hinted.unit == "money":
        # A common monetary dimension is known, not a currency or multiplier.
        return RowHints(unit="money")
    if use_report_unit and not dimension_marker:
        report = parse_measure(report_unit)
        named_scales = frozenset(
            scale
            for fmt in formats
            for scale in format_named_scales(fmt, report.currency or "")
        )
        # One row has one scale. A displayed denomination that is not the
        # banner's scale leaves the multiplier unset instead of picking either.
        scale_conflict = bool(named_scales) and named_scales != {report.scale}
        if (
            hinted.unit in (None, "money")
            and (not currencies or currencies == {report.currency})
            # Excel display-only thousands may explain the banner without
            # changing the stored numbers. Do not apply the scale twice.
            # Mixed displays retain the currency only. Resolve each
            # storage multiplier against its own active section below.
            and (not any(map(_display_scales, formats)) or _mixed_display(samples))
        ):
            hinted = (
                Measure(unit="money", currency=report.currency, per=hinted.per)
                if scale_conflict
                else report
            )
    if hinted.unit == "money" and _percent_formatted(formats):
        hinted = Measure(unit="rate")
    # Preserve the existing composition when styles agree. It can combine
    # partial evidence, such as a label's scale and a format's currency.
    row_measure = (
        Measure(unit="rate") if hinted.unit == "rate"
        else _combine_measure(unit_from_cell, label_measure)
    )
    return _storage_hints(RowHints(
        unit=row_measure.unit or hinted.unit,
        unit_per=hinted.per or row_measure.per,
        currency=hinted.currency or row_measure.currency,
        scale=hinted.scale or row_measure.scale,
    ), formats)


def _measure_hints(measure: Measure) -> RowHints:
    if measure.unit == "rate":
        return RowHints(unit="rate")
    return RowHints(
        unit=measure.unit,
        unit_per=measure.per,
        currency=measure.currency,
        scale=measure.scale,
    )


def _percent_formatted(formats: list[str]) -> bool:
    percents = sum(1 for fmt in formats if _has_percent_operator(fmt))
    return percents > 0 and percents * 2 >= len(formats)
