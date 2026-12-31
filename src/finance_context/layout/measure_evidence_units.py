"""Closed B09 vocabulary. Parse only whole unit expressions, never currency substrings."""

from __future__ import annotations

import re
from dataclasses import dataclass

from finance_context.context.measure import _observed_numeric_formats

VERSION = "fcb.measure/1"
_CODES = {
    "currency": ("USD", "EUR", "RUB", "GBP", "CHF", "CAD", "JPY", "CNY", "AUD"),
    "physical": ("m", "m2", "m3", "kg", "t", "kW", "MW", "kWh", "MWh", "GWh"),
    "count": ("piece", "unit", "pallet", "crate"),
    "one": ("1",),
}
_FAMILY = {code: family for family, codes in _CODES.items() for code in codes}
# Only spelled-out aliases are case insensitive. Symbols and codes are exact.
_ALIASES = {
    "RUB": ("руб", "рубля", "рубль", "рублей", "рублях", "₽"),
    "EUR": ("евро", "€"), "GBP": ("£",),
    "m": ("м", "метр", "метров", "metres", "meters"),
    "m2": ("м2", "м²", "кв. м", "m²"), "m3": ("м3", "м³", "куб. м", "m³"),
    "kg": ("кг",), "t": ("т", "тонн", "тонна", "tonnes"),
    "kW": ("квт",), "MW": ("мвт",), "kWh": ("квт·ч", "квт-ч", "квтч"),
    "MWh": ("мвт·ч", "мвт-ч", "мвтч"), "GWh": ("гвт·ч", "гвтч"),
    "piece": ("шт", "штук", "pieces", "pcs"), "unit": ("ед", "единиц", "units"),
    "pallet": ("pallets", "паллет", "паллету"), "crate": ("crates", "ящик"),
    "1": ("%", "доля", "ratio"),
}
_WORDS = {word: code for code, words in _ALIASES.items() for word in words}


@dataclass(frozen=True, slots=True)
class Code:
    family: str
    code: str

    def __post_init__(self):
        if self.family not in _CODES or self.code not in _CODES[self.family]:
            raise ValueError((self.family, self.code))


@dataclass(frozen=True, slots=True)
class Unit:
    numerator: Code
    denominator: Code | None = None

    def __post_init__(self):
        if self.denominator is not None and (
            self.numerator.family != "currency"
            or self.denominator.family not in {"physical", "count"}
        ):
            raise ValueError("A price requires currency per physical or count unit")


@dataclass(frozen=True, slots=True)
class Caption:
    unit: Unit
    scale: int | None = None
    explicit_storage: bool = False


def _code(token: str) -> Code | None:
    code = token if token in _FAMILY else _WORDS.get(token.casefold().removesuffix("."))
    return Code(_FAMILY[code], code) if code else None


_SCALE = {
    1: r"×\s*1|in units|в единицах|без масштабирования",
    1000: r"тыс\.?|тысяч[аи]?|thousands?|k",
    1_000_000: r"млн\.?|миллион(?:а|ов)?|millions?|mn|m",
    1_000_000_000: r"млрд\.?|миллиард(?:а|ов)?|billions?|bn",
}
_FIELD = re.compile(
    r"(?:ед\.?\s*изм\.?|единиц[аы](?: измерения)?|units?|unit of measure|uom)", re.I
)
_DECLARED = re.compile(
    r"^(?:(?:единиц[аы](?: расч[её]та| измерения)?|ед\.?\s*изм\.?|валюта|"
    r"units?(?: of measure)?|currency|uom)\s*[:=—-]\s*|"
    r"(?P<storage>stored in|хранение в|масштаб хранения:)\s+)", re.I,
)
_NOTE = re.compile(
    r"\b(?:сноск\w*|прим|см(?=\.)|пояснени\w*|примечани\w*|справочно|комментар\w*|"
    r"footnotes?|notes?|memo|comments?|for (?:reference|information)|examples?|"
    r"пример(?:а|ы|ом)?|например)\b", re.I,
)
_NEGATED = re.compile(
    r"\b(?:не|нет|кроме|исключая|за исключением|вместо|not|no|without|except|excluding|"
    r"instead of|other than|без(?! масштабирования))\b", re.I,
)
_QUOTE = re.compile(
    r"\b(?:курс(?:а|у|е|ом|ы|ов|ам|ами|ах)?|котиров\w*|fx|quotes?|exchange rates?|forex)\b",
    re.I,
)
_PER = re.compile(r"\s*/\s*|\s+(?:per|за)\s+", re.I)


def note_field(text: str) -> bool:
    """A column name, as opposed to a complete footnote above a new heading."""
    return _NOTE.fullmatch(text.strip().rstrip(".:")) is not None


def field_name(text: str) -> bool:
    return _FIELD.fullmatch(text.strip()) is not None


def exclusion(text: str) -> str | None:
    for pattern, role in [(_NOTE, "note"), (_NEGATED, "negation"), (_QUOTE, "quote")]:
        if pattern.search(text):
            return role
    # A currency pair can also be the title before a comma or follow a
    # declaration prefix. Its suffix is not an independent denomination.
    for part in re.split(r"[:,;=()]", text):
        pair = _PER.split(part.strip())
        if len(pair) == 2 and all((c := _code(s)) and c.family == "currency" for s in pair):
            return "quote"
    return None


def _magnitude(text: str) -> tuple[str, int | None]:
    for factor, marker in _SCALE.items():
        for expression in (rf"(?:{marker}) (.+)", rf"(.+?) (?:{marker})"):
            if match := re.fullmatch(expression, text, re.I):
                return match[1], factor
    if match := re.fullmatch(r"([A-Z]{3})(k|m|bn)", text):
        return match[1], {"k": 1000, "m": 1_000_000, "bn": 1_000_000_000}[match[2]]
    return text, None


def caption(text: str) -> tuple[Caption | None, bool]:
    """Return a reading and whether the cell explicitly introduces a unit field."""
    text = " ".join(text.split())
    if exclusion(text):
        return None, False
    declaration = _DECLARED.match(text)
    if declaration:
        text = text[declaration.end():]
    elif "," in text:
        # A title may annotate a single unit. Two declarations are not a title.
        title, _, text = text.partition(",")
        if not title.strip() or _code(_magnitude(title.strip())[0]) or "," in text:
            return None, False
        # A currency already mentioned in the title makes a different
        # suffix ambiguous. Do not turn the last of several options into proof.
        names = (_code(word) for word in re.findall(r"\w+|[€£₽]", title))
        codes = {c.code for c in names if c and c.family == "currency"}
        text = text.strip()
        if codes:
            suffix = _code(_magnitude(_PER.split(text)[0])[0])
            if not suffix or codes != {suffix.code}:
                return None, False
    parts = _PER.split(text)
    name, scale = _magnitude(parts[0])
    top = _code(name)
    bottom = _code(parts[1]) if len(parts) == 2 else None
    if not top or len(parts) > 2 or (len(parts) == 2 and not bottom):
        return None, bool(declaration)
    try:
        unit = Unit(top, bottom)
    except ValueError:
        return None, bool(declaration)
    stored = bool(declaration and declaration["storage"])
    if stored and scale is None:
        scale = 1
    return Caption(unit, scale, stored or scale == 1), bool(declaration)


# Use the active numeric section only. Commas inside quotes, padding, escaped
# text and thousands separators in the integer mask are not display divisors.
_TOKEN = re.compile(r'"([^"]*)"|\[\$([^]\-]+)(?:-[^]]*)?\]|\[[^]]*\]|[\\_*].')
_MASK = re.compile(r"[#0?](?:[#0?]|,(?=[#0?]))*(?:\.[#0?]+)?(,{0,4})")


def numeric_format(fmt: str, value: str) -> tuple[Unit | None, int | None]:
    sections = _observed_numeric_formats(fmt, value)
    if len(sections) != 1:
        return None, None
    labels = []

    def literal(match):
        if text := match[1] or match[2]:
            labels.append(text)
        return " "

    section = _TOKEN.sub(literal, sections[0]).strip(" \t+-()")
    if section.endswith("%") and _MASK.fullmatch(section[:-1].rstrip()):
        # A percent operator scales in the other direction.
        return Unit(Code("one", "1")), None
    mask = _MASK.fullmatch(section)
    if not mask:
        return None, None
    reading, _ = caption(" ".join(labels))
    return reading.unit if reading else None, 1000 ** len(mask[1])
