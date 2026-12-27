from __future__ import annotations

import re

from finance_context.layout.format_words import searcher

_AGREEMENT = searcher(("договор", "дог", "контракт", "соглашение", "contract", "agreement"))
_CURRENCY = searcher(("валют", "деноминация", "currency", "denomination"))


def names_currency(text: str) -> bool:
    return bool(_CURRENCY.search(text))


def contract_currency(text: str) -> bool:
    return names_currency(text) and bool(_AGREEMENT.search(text))


def is_measure_value(text: str | None) -> bool:
    """Within a measure field, allow annotations such as 'USD in millions'.

    Do not use this to classify arbitrary line labels or report banners:
    a business name can mention the currency too.
    """
    from finance_context.context.measure import is_money_field

    if not text:
        return False
    prefix, marker, annotation = text.strip().partition("(")
    if marker and annotation.endswith(")"):
        text = prefix.strip()
    return is_unit_text(text) or is_money_field(text)


_UNIT_TEXT = re.compile(
    r"^(k?[£$€₽]|gbp|usd|eur|euro|pound|руб\.?|долл\.?|евро|"
    r"%|years?|year|months?|month|days?|day|"
    r"veh/?year|per year|of margin|mw|mwh|£/year|\$/year|€/year|"
    r"text|date|1/2/3|k£)$",
    re.IGNORECASE,
)


_RU_PER_UNIT = (
    r"(?:т|ед(?:иниц[ауы]?)?\.?(?:\s+продукции)?|удел\.?\s+ед\.?|шт\.?"
    r"|(?:кв|куб)\.?\s*м|м[²³23]|[кмг]?вт\s*[-*·]?\s*ч)"
)
_UNIT_TOKEN = re.compile(
    r"^(?:(?:k|m|mn|bn|thousands?|millions?|billions?)\s*)?(?:eur|usd|gbp|rub|chf|[£$€₽])\s*"
    r"(?:'?000|k|m|mn|bn|thousands?|millions?|billions?)?"
    r"(?:\s*/\s*(?:mwh|mw|mwp|kwh|kw|year|yr|month|unit|veh))?(?:\s*p\.?\s*a\.?)?$"
    r"|^%(?:\s*p\.?\s*a\.?)?$|^x$|^#$"
    r"|^(?:mwh|mw|mwp|kwh|kw|gwh)(?:\s*/\s*(?:mw|mwp|kw|year|yr))?$"
    r"|^(?:(?:тыс|млн|млрд)\.?\s*|т(?:\.\s*|\s+)"
    r"|(?:тысяч[аи]?|миллион(?:а|ов)?|миллиард(?:а|ов)?)\s+)?"
    rf"(?:руб(?:\.|лей)?|р\.|₽|долл(?:\.|ар(?:а|ов|ы)?)?)(?:\s*/\s*{_RU_PER_UNIT})?$"
    r"|^(?:тыс|млн|млрд)\.?\s*(?:ед\.?|единиц[аы]?|шт\.?)$",
    re.IGNORECASE,
)


# A timeline caption. It is not the measure of the rows under that header.
_PERIOD_BANNER = re.compile(
    r"^(?:years?|months?|quarters?|weeks?|days?|dates?|год(?:а|ов)?|лет)$",
    re.IGNORECASE,
)
_PERIOD_UNIT = re.compile(
    r"yrs?|[fh]\.?y|q(?:tr)?s?|(?:mon?|mth|wk)s?|annum|p\.?a|fortnights?|semesters?|"
    r"annual(?:ly)?|(?:year|quarter|month|week|fortnight)ly|daily|"
    r"bi[\s‐‑–—-]?(?:week|month)(?:s|ly)?|"
    r"half[\s‐‑–—-]*year(?:s|ly)?|(?:fiscal|financial|calendar)\s+years?|"
    r"г|кв(?:арт|-л)?|полг(?:ода)?|полуг(?:од)?|мес|нед|дн|сут|"
    r"месяц(?:а|ев)?|квартал(?:а|ов)?|полугоди[еяй]|недел[яюиь]|декад(?:[ауые]|ой)?|"
    r"день|дн(?:я|ей)|сут(?:ки|ок)|(?:фин\.?|финансовый|календарный)\s+год",
    re.I,
)
_UNIT_SEPARATOR = re.compile(r"/|(?<=\s)(?:за|per)(?=\s)", re.I)
_DENOMINATOR = re.compile(rf"{_RU_PER_UNIT}|[^\W\d_][\w·*^.-]*|[£$€₽]", re.I)


def is_period_unit(text: str) -> bool:
    """Только весь знаменатель. В «руб./кв. м» указана площадь."""
    text = text.strip().removesuffix(".")
    return bool(_PERIOD_BANNER.fullmatch(text) or _PERIOD_UNIT.fullmatch(text))


def unit_parts(text: str) -> tuple[str, str] | None:
    from finance_context.context.measure import is_physical_unit_caption

    parts = _UNIT_SEPARATOR.split(text, maxsplit=1)
    if len(parts) != 2:
        # «в месяц» задаёт период, «в рублях» не является ценой за рубль.
        parts = re.split(r"\s+в\s+", text, maxsplit=1, flags=re.I)
        if len(parts) != 2 or not is_period_unit(parts[1].strip()):
            return None
    numerator, denominator = (part.strip() for part in parts)
    if not numerator or not (
        _DENOMINATOR.fullmatch(denominator)
        or is_period_unit(denominator)
        or is_physical_unit_caption(denominator)
    ):
        return None
    return numerator, denominator


# A scale marker or a symbol. A bare word such as ``Euro`` or ``Year`` is a line item.
_UNIT_BANNER = re.compile(r"[£$€₽%#]|'000|\d|тыс|млн|млрд|руб", re.IGNORECASE)


def is_block_unit_caption(text: str | None) -> bool:
    """A caption that sets the measure for the following rows.

    ``RURm``, ``RUR``, ``k£``, ``EUR'000`` and ``тыс. руб.`` do. The header
    word ``Year`` and a currency list line ``Euro`` do not.
    """
    from finance_context.context.measure import (
        is_iso_unit_caption,
        is_physical_unit_caption,
        unit_caption,
    )

    caption = unit_caption(text)
    if caption is None or _PERIOD_BANNER.fullmatch(caption):
        return False
    # Newly recognized physical unit cells are not scale banners. Keep the
    # legacy standalone captions, e.g. «тыс. ед.», on their existing path.
    if is_physical_unit_caption(caption) and not _UNIT_TOKEN.fullmatch(caption):
        return False
    if is_iso_unit_caption(caption):
        return True
    if not is_unit_text(caption):
        return False
    return _UNIT_BANNER.search(caption) is not None


def is_unit_text(text: str | None) -> bool:
    from finance_context.context.measure import (
        compound_measure,
        is_iso_unit_caption,
        is_physical_unit_caption,
        unit_caption,
    )

    caption = unit_caption(text)
    if caption is None:
        return False
    if caption.casefold() == "index":
        return True
    if _UNIT_TEXT.fullmatch(caption) or _UNIT_TOKEN.fullmatch(caption):
        return True
    return (
        is_iso_unit_caption(caption) or is_physical_unit_caption(caption)
        or compound_measure(caption) is not None
    )


def annotated_unit_caption(text: str | None) -> str | None:
    """Return the unit in a cell such as `тыс. руб. (указывается со знаком '+')`."""
    prefix, marker, annotation = (text or "").strip().partition("(")
    caption = prefix.strip()
    if marker and annotation.endswith(")") and is_unit_text(caption):
        return caption
    return None


def unit_kind_from_text(text: str | None) -> str | None:
    from finance_context.context.measure import (
        compound_measure,
        currency_code_from_text,
        unit_caption,
    )

    caption = unit_caption(text)
    if caption is None:
        return None
    blob = caption.casefold()
    if blob == "index":
        return "ratio"
    if blob in {"#", "№"}:
        return "count"
    if "%" in blob or blob in {"per year", "of margin"}:
        return "rate"
    if compound := compound_measure(caption):
        return compound.unit
    if currency_code_from_text(caption):
        return "money"
    if any(token in blob for token in ("year", "month", "day", "veh", "mw", "count")):
        return "count"
    if blob in {"text", "date"}:
        return None
    if _UNIT_TEXT.fullmatch(blob):
        return "count"
    return None
