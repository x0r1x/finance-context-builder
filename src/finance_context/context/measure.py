from __future__ import annotations

import logging
import operator
import re
from dataclasses import dataclass
from functools import lru_cache

from finance_context.layout.cells import parse_number
from finance_context.layout.units import (
    annotated_unit_caption,
    is_period_unit,
    is_unit_text,
    unit_parts,
)

_LOGGER = logging.getLogger("finance_context.pipeline")

_CURRENCY_SYM = {"GBP": "£", "EUR": "€", "USD": "$", "RUB": "₽"}
_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "GBP",
        re.compile(
            r"£|\bgbp\b|\bpounds?\b|\bsterling\b|\bфунт(?:ов|а|ы)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "EUR",
        re.compile(
            r"€|\beur\b|\beuros?\b|\bевро\b",
            re.IGNORECASE,
        ),
    ),
    (
        "USD",
        re.compile(
            r"\$|\busd\b|\bdollars?\b|\bus\$|\bдолл(?:ар(?:ов|а|ы)?)?\.?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RUB",
        re.compile(
            r"₽|\brubs?\b|\bруб\.?\b|\bрубл(?:ей|я|ь)?\b|(?<!\w)р\.(?!\w)",
            re.IGNORECASE,
        ),
    ),
)
# Number-format tag `[$₽-419]`: the currency symbol, then an optional locale id.
# `[$-419]` and `[$-F800]` carry only a locale, so they name no currency.
_FORMAT_CURRENCY_TAG = re.compile(r"\[\$([^\]\-]*)(?:-[^\]]*)?\]")
_YEARS_TEXT = re.compile(r"\byears?\b", re.I)
_COUNT_TEXT = re.compile(r"\b(months?|days?|hours?|veh|mw|mwh|count)\b", re.I)
_PER_YEAR = re.compile(r"per year|/year", re.I)
_COUNT_PER = re.compile(r"^\s*(months?|days?|hours?|weeks?)\s+(per|in a|/)\s+", re.I)
_PER_UNIT = re.compile(r"/\s*(mwh|mw|mwp|kwh|kw|gwh|unit|veh|tonne|t|т|bbl|m3)\b", re.I)
_THOUSANDS = re.compile(r"'000(?!')|\b000s\b|\(000\)|\bths\b", re.I)
_MILLIONS = re.compile(r"'000'000|\b(?:mln|mn|mm)\b", re.I)
# ISO codes that are not ordinary English words. RUR is the old rouble code.
# TRY/ALL/PEN and the other word-like codes are recognized only next to a scale.
_SAFE_ISO = (
    "USD|EUR|GBP|RUB|RUR|CHF|JPY|CNY|CNH|CAD|AUD|NZD|SEK|NOK|DKK|PLN|CZK|HUF|"
    "RON|BGN|UAH|KZT|BYN|AZN|AMD|INR|IDR|MYR|THB|VND|PHP|SGD|HKD|TWD|KRW|AED|"
    "SAR|QAR|ILS|EGP|ZAR|BRL|MXN|ARS|CLP|ISK|RSD|XAU|XAG"
)
_SCALED_ISO = _SAFE_ISO + "|TRY|ALL|PEN|COP|GEL|MAD|TOP|SOS|CUP"
# В паре код ограничен разделителем. В старых отчётах встречается также BYR.
_PAIR_ISO = _SCALED_ISO + "|BYR"
_PAIR_CODE = re.compile(_PAIR_ISO, re.I)
# Без «стерлингов» слово может быть весом: цена за фунт верна в обоих чтениях.
_WEIGHT_OR_CURRENCY = re.compile(r"\b(?:фунт(?:ов|а|ы)?|pounds?)$", re.I)
_FX_PAIR = re.compile(rf"(?<!\w)(?:{_PAIR_ISO})\s*/\s*(?:{_PAIR_ISO})(?!\w)", re.I)
# Bare `000` is a number (`1000 USD`), not a scale. The quoted form is `RUB'000`.
_SCALE_TOKEN = r"mln|mn|mm|bn|k|m|'000"
_ISO_SCALED = re.compile(
    rf"(?<![A-Za-z])(?:(?P<pre>{_SCALE_TOKEN})\s*)?(?P<code>{_SCALED_ISO})"
    rf"(?:\s*(?P<post>{_SCALE_TOKEN}))(?![A-Za-z0-9])"
    rf"|(?<![A-Za-z])(?P<pre2>{_SCALE_TOKEN})\s*(?P<code2>{_SCALED_ISO})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# A bare multiplier word names the multiplier row, not a scaled amount.
_MULTIPLIER_WORD = re.compile(
    r"thousands?|millions?|billions?|тысяч[аи]?|милли(?:он|ард)(?:а|ов|ы)?"
)
_LOCAL_MULTIPLIER = rf"(?:(?:тыс|млн|млрд|ths)\.?|{_MULTIPLIER_WORD.pattern})"
_LOCAL_CURRENCY = (
    rf"(?:{_SAFE_ISO}|US\$|(?:российских\s+)?руб(?:лей|\.)?|долл(?:ар(?:ов|а|ы)?)?\.?\s+США)"
)
_LOCAL_SCALED = re.compile(
    rf"{_LOCAL_MULTIPLIER}\s+{_LOCAL_CURRENCY}|{_LOCAL_CURRENCY}(?:,\s*|\s+){_LOCAL_MULTIPLIER}"
    rf"|(?:тыс|млн|млрд)\.{_LOCAL_CURRENCY}",
    re.IGNORECASE,
)
# An entire monetary field may use a preposition, reverse scale order
# or spell out the currency. A measure inside a line name is not enough.
_FIELD_CURRENCY = (
    rf"(?:{_LOCAL_CURRENCY}|[£$€₽]|евро|долл(?:ар(?:ов|а|ы)?)?\.?(?:\s*США)?|"
    r"pounds?|dollars?|euros?)"
)
_FIELD_SCALE = rf"(?:{_LOCAL_MULTIPLIER}|{_SCALE_TOKEN}|(?:тысяч|миллион|миллиард)ах)\.?"
# A count in the description has its own magnitude. Leave monetary
# denominations and standalone scale captions available to the row.
_SCALED_QUANTITY = re.compile(
    rf"(?<=\d)\s*{_LOCAL_MULTIPLIER}(?!\w)(?!\s*{_FIELD_CURRENCY}(?!\w))(?=\s+[^\W\d_])",
    re.I,
)
_NEGATED_SCALE = re.compile(
    rf"\b(?:не\s+(?:в\s+)?|not\s+(?:in\s+)?)(?:{_FIELD_CURRENCY}\s+)?"
    rf"{_FIELD_SCALE}(?:\s*{_FIELD_CURRENCY})?(?!\w)",
    re.I,
)
_MONEY_FIELD = re.compile(
    rf"(?:(?:в|in)\s+)?(?:{_FIELD_SCALE}\s*{_FIELD_CURRENCY}"
    rf"|{_FIELD_CURRENCY}(?:(?:,\s*|\s+)(?:in\s+|в\s+)?{_FIELD_SCALE})?)"
    r"(?:\s+(?:без\s+НДС|ex\.?\s+VAT))?",
    re.IGNORECASE,
)
_ISO_BARE = re.compile(
    rf"(?<![A-Za-z])(?P<code>{_SAFE_ISO})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# "тыс. руб.", "т.р.", "млн ₽", "в тысячах рублей": the multiplier stands before the currency.
# Whole words only: "тысячная доля" and "миллионер" are not a scale.
_RU_THOUSANDS = re.compile(r"\bтыс\b|\bтысяч(?:а|и|ах)?\b|\bт(?:\.\s*|\s+)(?=руб|р\.)", re.I)
_RU_MILLIONS = re.compile(r"\bмлн\b|\bмиллион(?:а|ов|ах|ы)?\b", re.I)
_RU_BILLIONS = re.compile(r"\bмлрд\b|\bмиллиард(?:а|ов|ах|ы)?\b", re.I)
_RATIO_TEXT = re.compile(r"^\s*x\s*$", re.I)
_DATE_TEXT = re.compile(r"^\s*date\s*$", re.I)
# A trailing period marker is not a second unit: "MWh p.a." is the same count as "MWh".
_PER_ANNUM_SUFFIX = re.compile(
    r"(?:\s+(?:p\.?\s*a\.?|pa|per\s+annum)|(?<=\S)p\.a\.)\s*$",
    re.IGNORECASE,
)


# An explicit displayed dimension is a veto for a monetary banner, not a
# published unit on its own. Keep this vocabulary shared by captions and
# numeric formats so a marker does not depend on the language of the label.
# Area and volume share the same grammar across Latin/Cyrillic and
# plain, superscript and caret exponents, as used in ordinary Excel cells.
_METRIC_AREA_VOLUME = (
    r"(?:[mм]\s*(?:[²³]|\^?\s*[23])|"
    r"(?:кв|куб)\.?\s*м|(?:sq|cu)\.?\s*m|"
    r"(?:square|cubic)\s+met(?:er|re)s?)"
)
_PHYSICAL_UNIT = (
    r"(?:ед\.?|единиц[ауы]?|шт\.?|штук[аи]?|"
    rf"units?|pieces?|pcs\.?|count|fte|чел\.?|kg|tonnes?|кг|тонн[аыу]?|{_METRIC_AREA_VOLUME})"
)
_DIMENSION_MARKER = rf"(?:x|×|х|раз(?:а|ов)?|times|ratio|{_PHYSICAL_UNIT})"
_MAGNITUDE_PREFIX = (
    r"(?:(?:тыс\.?|млн\.?|млрд\.?|thousands?|millions?|billions?)\s+)?"
)
_DIMENSION_WITH_MAGNITUDE = rf"{_MAGNITUDE_PREFIX}{_DIMENSION_MARKER}"
_DURATION = r"(?:days?|weeks?|months?|hours?|день|дня|дней|дн\.?|час(?:а|ов)?|мес\.?)"
_DIMENSION_UNIT = re.compile(rf"{_DIMENSION_WITH_MAGNITUDE}|{_DURATION}", re.IGNORECASE)
_PHYSICAL_UNIT_CELL = re.compile(rf"{_MAGNITUDE_PREFIX}{_PHYSICAL_UNIT}", re.IGNORECASE)
_DIMENSION_SUFFIX = re.compile(
    rf"(?:^|[,;]\s*|\(\s*){_DIMENSION_WITH_MAGNITUDE}\s*\)?\s*$", re.IGNORECASE,
)


def is_physical_unit_caption(text: str) -> bool:
    return _PHYSICAL_UNIT_CELL.fullmatch(text.strip()) is not None


def _label_has_dimension_marker(text: str) -> bool:
    return _DIMENSION_SUFFIX.search(text) is not None


@dataclass(frozen=True)
class Measure:
    unit: str | None = None
    currency: str | None = None
    scale: str | None = None
    per: str | None = None

    def display(self) -> str:
        if self.unit == "rate":
            return "%"
        if self.unit == "years":
            return "years"
        if self.unit == "count":
            return "count"
        if self.unit == "ratio":
            return "x"
        if self.unit == "date":
            return "date"
        if self.unit in {"money", "price"}:
            symbol = _CURRENCY_SYM.get(self.currency or "", "")
            prefix = "" if self.scale in (None, "unit") else self.scale
            composed = f"{prefix}{symbol}"
            if self.unit == "price":
                return f"{composed or 'money'}/{self.per or 'unit'}"
            return composed or "money"
        return ""


def parse_measure(
    unit_text: str | None = None,
    label: str | None = None,
    number_formats: list[str] | None = None,
) -> Measure:
    return _combine_measure(unit_text, _parse_text(label or ""), number_formats)


def _combine_measure(
    unit_text: str | None,
    label_measure: Measure,
    number_formats: list[str] | None = None,
) -> Measure:
    """Unit text, one already-parsed label, then number formats.

    The label is the expensive unique string. Callers that compose it twice
    parse it once and pass ``label_measure``.
    """
    measure = Measure()
    measure = _fill(measure, _parse_text(annotated_unit_caption(unit_text) or unit_text or ""))
    measure = _fill(measure, label_measure)
    # Base units only when the unit cell or label names the currency with no multiplier.
    # A number format names the currency, not the scale of the stored amount.
    currency_in_text = measure.currency is not None
    for fmt in number_formats or []:
        measure = _fill(measure, _parse_format(fmt))
    if measure.unit in {"money", "price"} and measure.scale is None and currency_in_text:
        measure = Measure(
            unit=measure.unit,
            currency=measure.currency,
            scale="unit",
            per=measure.per,
        )
    return measure


def _fill(base: Measure, extra: Measure) -> Measure:
    if base.unit == "ratio" and (extra.currency or extra.scale):
        _LOGGER.info("measure_skip reason=ratio")
        return base
    if base.currency and extra.currency and base.currency != extra.currency:
        _LOGGER.info("measure_skip reason=conflicting_currency")
        return base
    if base.unit:
        return Measure(
            unit=base.unit,
            currency=base.currency or extra.currency,
            scale=base.scale or extra.scale,
            per=base.per,
        )
    return Measure(
        unit=extra.unit,
        currency=base.currency or extra.currency,
        scale=base.scale or extra.scale,
        per=extra.per,
    )


def has_currency_pair(text: str | None) -> bool:
    """Само упоминание пары исключает заимствование единицы."""
    return bool(text and (("/" in text and _FX_PAIR.search(text)) or _pair_caption(text)))


def _pair_caption(text: str) -> bool:
    measure = compound_measure(text.strip())
    return measure is not None and measure.unit == "ratio"


def is_currency_pair(text: str) -> bool:
    """Самостоятельная котировка или название курса с пояснением."""
    pair = _FX_PAIR.search(text)
    if not pair:
        return _pair_caption(text)
    before = text[:pair.start()].casefold().strip(" ()[]:.,").split()
    after = text[pair.end():].casefold().strip(" ()[]:.,").split()
    # Метки котировок могут стоять по обе стороны пары.
    modifiers = {"av", "avg", "average", "eop", "bop", "spot"}
    if all(word in modifiers for word in before + after):
        return True
    # Название курса должно быть главным словом, а не упоминанием в середине суммы.
    if not before:
        # После запятой у названия может быть пояснение.
        before = text[pair.end():].casefold().partition(",")[0].strip(" ()[]:.").split()
    if before in (["rate"], ["exchange", "rate"], ["fx", "rate"]):
        return True
    if "курс" not in before:
        return False
    pos = before.index("курс")
    if pos == len(before) - 1:
        return not pos or (pos == 1 and before[0].endswith(("ый", "ий", "ой")))
    # В развёрнутом названии сама котировка бывает пояснением в скобках.
    _, opening, note = text[:pair.start()].rpartition("(")
    return bool(opening and note.strip().casefold() in modifiers)


@lru_cache(maxsize=1024)
def compound_measure(text: str) -> Measure | None:
    """В отдельной единице валюта и масштаб относятся только к числителю."""
    parts = unit_parts(text)
    if not parts:
        return None
    numerator, denominator = parts
    code = _PAIR_CODE.fullmatch(numerator)
    if not code and not is_unit_text(numerator):
        return None
    currency = _normalize_iso(numerator) if code else currency_code_from_text(numerator)
    if not currency:
        return None
    if is_period_unit(denominator):
        return Measure(unit="money", currency=currency, scale=_scale_from(numerator, currency))
    if _PAIR_CODE.fullmatch(denominator) or (
        not _WEIGHT_OR_CURRENCY.search(denominator) and currency_code_from_text(denominator)
    ):
        _LOGGER.info("measure reason=currency_pair")
        return Measure(unit="ratio")
    _LOGGER.info("measure reason=price")
    return Measure(
        unit="price", currency=currency, scale=_scale_from(numerator, currency) or "unit",
        per=_per_label(denominator),
    )


def _parse_text(text: str) -> Measure:
    if not text.strip() or negated_unit(text):
        return Measure()
    if compound := compound_measure(text.strip()):
        return compound
    if has_currency_pair(text):
        if is_currency_pair(text):
            _LOGGER.info("measure reason=currency_pair")
            return Measure(unit="ratio")
        # Валюту вне пары принимаем только как отдельную подпись единицы.
        rest = _FX_PAIR.sub(" ", text).strip()
        caption = re.split(r"[,;:(]", rest)[-1].strip(" )")
        if not is_unit_text(caption):
            _LOGGER.info("measure_skip reason=ambiguous_currency_pair")
            return Measure()
        text = caption
    currency = currency_code_from_text(text)
    scale = _scale_from(text, currency)
    unit = _unit_from(text, currency)
    per = None
    if unit == "money":
        match = _PER_UNIT.search(text)
        if match:
            unit = "price"
            per = _per_label(match.group(1))
    return Measure(unit=unit, currency=currency, scale=scale, per=per)


def _per_label(token: str) -> str:
    upper = {"mwh": "MWh", "mw": "MW", "mwp": "MWp", "kwh": "kWh", "kw": "kW", "gwh": "GWh"}
    return upper.get(token.casefold(), token.casefold())


def _parse_format(fmt: str) -> Measure:
    if not fmt:
        return Measure()
    if _has_percent_operator(fmt):
        return Measure(unit="rate")
    visible = _without_format_spacing(fmt)
    if has_currency_pair(visible):
        _LOGGER.info("measure_format reason=currency_pair")
        return Measure(unit="ratio")
    currency = currency_code_from_text(visible)
    if currency:
        if match := _PER_UNIT.search(visible):
            _LOGGER.info("measure_format reason=price")
            return Measure(unit="price", currency=currency, per=_per_label(match[1]))
        return Measure(unit="money", currency=currency)
    return Measure()


def unit_caption(text: str | None) -> str | None:
    """Unit-cell text with a trailing per-annum marker removed.

    The whole cell ``index`` is kept so callers can read it as a ratio.
    ``Base Index`` is a heading, not this caption. A cell that is only the
    period marker is not a unit.
    """
    blob = (text or "").strip()
    if not blob:
        return None
    if blob.casefold() == "index":
        return blob
    stripped = _PER_ANNUM_SUFFIX.sub("", blob).strip()
    if stripped.endswith("/"):
        return blob  # Keep the denominator in «USD/p.a.».
    if not stripped or stripped.casefold() in {"p.a.", "p.a", "pa", "per annum"}:
        return None
    return stripped


def currency_code_from_text(text: str | None) -> str | None:
    if not text:
        return None
    for symbol in _FORMAT_CURRENCY_TAG.findall(text):
        code = _currency_code(symbol)
        if code:
            return code
    return _currency_code(_FORMAT_CURRENCY_TAG.sub(" ", text))


# Section separators, @ and % count only outside literals, tags and padding.
_FORMAT_PLACEHOLDERS = re.compile(r"[#0?.,]+")
_FORMAT_TOKEN = re.compile(r'"[^"]*"|\[[^\]]*\]|[\\_*].|[;@%]')
_CONDITION = re.compile(
    r"\[(<=|>=|<>|<|>|=)\s*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    r"(?:[Ee][+-]?[0-9]+)?)\s*\]"
)
_COMPARISON = {
    "<=": operator.le, ">=": operator.ge, "<>": operator.ne,
    "<": operator.lt, ">": operator.gt, "=": operator.eq,
}


def _without_format_spacing(fmt: str) -> str:
    """Skip Excel padding/fill tokens, not visible escaped or quoted symbols."""
    if "_" not in fmt and "*" not in fmt:
        return fmt
    return _FORMAT_TOKEN.sub(
        lambda match: " " if match[0].startswith(("_", "*")) else match[0], fmt,
    )


@lru_cache(maxsize=1024)
def _has_percent_operator(section: str) -> bool:
    return any(token[0] == "%" for token in _FORMAT_TOKEN.finditer(section))


@lru_cache(maxsize=1024)
def _numeric_format_sections(fmt: str) -> tuple[tuple[str, ...], tuple[str | None, ...]]:
    sections = []
    conditions = []
    start = 0
    condition = None
    is_text = False
    for token in _FORMAT_TOKEN.finditer(fmt):
        text = token[0]
        if text == ";":
            sections.append(fmt[start:token.start()])
            conditions.append(condition)
            start = token.end()
            condition = None
            is_text = False
        elif text == "@":
            is_text = True
        elif text.startswith(("[<", "[>", "[=")):
            # Excel allows at most one condition per section.
            condition = text if condition is None else ""
    # Fourth section is text. An explicitly marked final text section can
    # also follow fewer than three numeric sections.
    if len(sections) < 3 and not is_text:
        sections.append(fmt[start:])
        conditions.append(condition)
    return tuple(sections[:3]), tuple(conditions[:3])


def _observed_numeric_formats(fmt: str, cached: str | None) -> tuple[str, ...]:
    """Format evidence for the numeric cache, not for other signs or text."""
    value = parse_number(cached) if cached is not None else None
    if value is None:
        return ()
    sections, conditions = _numeric_format_sections(fmt)
    if not sections:
        return ()
    if all(condition is None for condition in conditions):
        index = 1 if value < 0 and len(sections) >= 2 else (
            2 if value == 0 and len(sections) == 3 else 0
        )
        return (sections[index],)
    # Conditional sections precede at most one unconditional fallback.
    # When we cannot interpret the sequence, keep numeric evidence rather
    # than guessing that a potentially incompatible currency is inactive.
    if None in conditions[:-1] or conditions[2:3] not in ((), (None,)):
        return sections
    rules = []
    for condition in conditions:
        if condition is None:
            rules.append(None)
        else:
            match = _CONDITION.fullmatch(condition)
            if match is None or (limit := parse_number(match[2])) is None:
                return sections
            rules.append((_COMPARISON[match[1]], limit))
    for section, rule in zip(sections, rules, strict=True):
        if rule is None or rule[0](value, rule[1]):
            return (section,)
    return ()


@lru_cache(maxsize=1024)
def _number_format_currencies(fmt: str) -> frozenset[str]:
    """All currencies named by a number format, ignoring locale-only tags."""
    if fmt == "General":
        return frozenset()
    fmt = _without_format_spacing(fmt)
    codes = {
        code
        for symbol in _FORMAT_CURRENCY_TAG.findall(fmt)
        if (code := _currency_code(symbol)) is not None
    }
    text = _FORMAT_CURRENCY_TAG.sub(" ", fmt)
    codes.update(code for code, pattern in _CURRENCY_PATTERNS if pattern.search(text))
    codes.update(
        _normalize_iso(match.group("code") or match.group("code2"))
        for match in _ISO_SCALED.finditer(text)
    )
    codes.update(_normalize_iso(match.group("code")) for match in _ISO_BARE.finditer(text))
    return frozenset(codes)


@lru_cache(maxsize=1024)
def _format_has_dimension_marker(section: str) -> bool:
    """Read visible unit literals, excluding padding, fill and currency tags."""
    has_marker = any(
        token[0].startswith(('"', "\\"))
        and _DIMENSION_UNIT.fullmatch(
            (token[0][1:-1] if token[0][0] == '"' else token[0][1:]).strip()
        )
        for token in _FORMAT_TOKEN.finditer(section)
    )
    # Currency plus a dimension literal can express a price per unit. That is
    # not evidence that the numbers in this section are dimensionless.
    return has_marker and not _number_format_currencies(section)


def _currency_code(text: str) -> str | None:
    for code, pattern in _CURRENCY_PATTERNS:
        if pattern.search(text):
            return code
    scaled = _ISO_SCALED.search(text)
    if scaled:
        return _normalize_iso(scaled.group("code") or scaled.group("code2") or "")
    bare = _ISO_BARE.search(text)
    if bare:
        return _normalize_iso(bare.group("code"))
    return None


def _normalize_iso(code: str) -> str:
    upper = code.upper()
    if upper == "RUR":
        return "RUB"
    return upper


def bare_currency_matches(text: str | None, currency: str | None) -> bool:
    """Шапку дополняет только код той же валюты без своего масштаба."""
    match = _ISO_BARE.fullmatch((text or "").strip())
    return match is not None and _normalize_iso(match["code"]) == currency


def is_iso_unit_caption(text: str | None) -> bool:
    """Вся подпись обозначает валюту, возможно с масштабом на русском или английском."""
    blob = (text or "").strip()
    if not blob:
        return False
    return bool(
        _ISO_SCALED.fullmatch(blob) or _ISO_BARE.fullmatch(blob) or _LOCAL_SCALED.fullmatch(blob)
        or _FX_PAIR.fullmatch(blob)
    )


def negated_unit(text: str) -> bool:
    """A denial may have a note, just like an affirmative unit field."""
    prefix, marker, note = text.strip().partition("(")
    return bool((not marker or note.endswith(")")) and _NEGATED_SCALE.fullmatch(prefix.strip()))


def is_money_field(text: str) -> bool:
    # A denial in a dedicated unit field still belongs to that field.
    # Keep it available to block the banner without asserting a new unit.
    amount, comma, denial = text.partition(",")
    if comma and negated_unit(denial):
        text = amount
    return bool(_MONEY_FIELD.fullmatch(text.strip()) or negated_unit(text))


def _iso_scale(text: str) -> str | None:
    match = _ISO_SCALED.search(text)
    if match is None:
        return None
    token = (
        match.group("pre") or match.group("post") or match.group("pre2") or ""
    ).casefold()
    if token in {"m", "mn", "mm", "mln"}:
        return "m"
    if token in {"k", "'000", "000"}:
        return "k"
    if token == "bn":
        return "bn"
    return None


def _named_scales(
    text: str, currency: str | None, *, is_amount_format: bool = False,
) -> tuple[str, ...]:
    text = _NEGATED_SCALE.sub(" ", text)
    if not is_amount_format:
        text = _SCALED_QUANTITY.sub(" ", text)
    blob = text.casefold().strip()
    # The row *is* the multiplier (`Thousand` = 1000), not a scaled amount.
    if not is_amount_format and _MULTIPLIER_WORD.fullmatch(blob):
        return ()
    scales = []
    if (
        re.search(r"\bbn\b|\bbillion", blob) or "bn£" in blob or "£bn" in blob
        or _RU_BILLIONS.search(blob)
    ):
        scales.append("bn")
    if (
        re.search(r"\bmillion", blob) or re.search(r"m[£$€₽]|[£$€₽]m\b", blob)
        or _RU_MILLIONS.search(blob) or (currency and _MILLIONS.search(text))
    ):
        scales.append("m")
    if (
        re.search(r"\bthousands?\b|(^|[^a-z])k[£$€₽]|[£$€₽]k\b", blob)
        or _RU_THOUSANDS.search(blob) or (currency and _THOUSANDS.search(text))
    ):
        scales.append("k")
    if (iso_scale := _iso_scale(text)) and iso_scale not in scales:
        scales.append(iso_scale)
    return tuple(scales)


def _scale_from(text: str, currency: str | None) -> str | None:
    return next(iter(_named_scales(text, currency)), None)


@lru_cache(maxsize=1024)
def format_named_scales(section: str, currency: str) -> frozenset[str]:
    """Denominations explicitly displayed in one active monetary format section.

    A visible "млн руб." can contradict a report banner. Bare currency symbols
    say nothing about the scale, and a padding/fill token or condition is not
    displayed denomination evidence. An explicit nominal such as "млн"
    need not repeat the independently confirmed monetary currency.
    """

    def visible(match: re.Match[str]) -> str:
        token = match[0]
        if tag := _FORMAT_CURRENCY_TAG.fullmatch(token):
            return tag[1]
        if token.startswith(("[", "_", "*")):
            return " "
        if token.startswith('"'):
            return token[1:-1]
        if token.startswith("\\"):
            return token[1:]
        return token

    parts = []
    start = 0
    for token in _FORMAT_TOKEN.finditer(section):
        parts.extend((_FORMAT_PLACEHOLDERS.sub(" ", section[start:token.start()]), visible(token)))
        start = token.end()
    parts.append(_FORMAT_PLACEHOLDERS.sub(" ", section[start:]))
    text = "".join(parts)
    return frozenset(_named_scales(text, currency, is_amount_format=True))


def _unit_from(text: str, currency: str | None) -> str | None:
    caption = unit_caption(text)
    if caption is None:
        return None
    if caption.casefold() == "index":
        return "ratio"
    text = caption
    if text.strip() in {"#", "№"}:
        return "count"
    if "%" in text or "percent" in text.casefold():
        return "rate"
    if _RATIO_TEXT.match(text):
        return "ratio"
    if _DATE_TEXT.match(text):
        return "date"
    if currency or re.search(r"[£$€₽]", text):
        return "money"
    if _COUNT_PER.match(text):
        return "count"
    if re.search(r"\bper year\b|\bof margin\b", text, re.I):
        return "rate"
    if _COUNT_TEXT.search(text) and _PER_YEAR.search(text):
        return "count"
    if _YEARS_TEXT.search(text) and not _PER_YEAR.search(text):
        return "years"
    if _COUNT_TEXT.search(text):
        return "count"
    return None
