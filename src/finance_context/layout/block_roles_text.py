"""Syntactic roles of physical captions. No currency or scale is assigned here."""

import re

from finance_context.context.measure import currency_code_from_text, has_currency_pair
from finance_context.layout.cell_index import Position
from finance_context.layout.rows import _caption_role
from finance_context.layout.units import is_block_unit_caption, is_unit_text

_NAMED = re.compile(
    r"^(?:units?(?: of measure)?|currency|валюта|ед\.?\s*изм\.?|"
    r"единиц[аы](?: измерения| расч[её]та)?)\s*[:=]\s*(.+)$",
    re.I,
)
_NOTE = re.compile(
    r"^(?:прим(?:ечани[ея])?|комментарий|справочно|для справки|"
    r"notes?|memo|comments?|for (?:reference|information)|reference only|fyi)\b",
    re.I,
)
_FOOTNOTE = re.compile(r"^(?:примечани[ея]|сноск[аи]|footnotes?)\b", re.I)
_DENIAL = re.compile(
    r"\b(?:не|нет|без|исключая|not|no|without|excluding|excluded|never)\b|n['’]t\b",
    re.I,
)
# An exclusion can qualify the basis of a monetary line, not its existence.
_TAX = re.compile(
    r"\b(?:без(?: уч[её]та)?|за вычетом|исключая) (?:ндс|налога на добавленную стоимость)\b"
    r"|\bне облагаем(?:ая|ые|ый|ое|ых|ой|ую|ого|ым) (?:ндс|налогом на добавленную стоимость)\b"
    r"|\b(?:excluding|without|excl\.?|net of|not subject to) (?:vat|sales tax)\b",
    re.I,
)
_QUOTE = re.compile(
    r"\b(?:курс(?:а|ы|у|ом|ов)?|котировк\w*|обменный курс|fx|exchange rates?|"
    r"currency rates?|quotes?|quotation)\b",
    re.I,
)
_SUFFIX = re.compile(r"(?:[,;:]|\s+[-–—])\s*([^,;:]+)$|\(([^()]+)\)\s*$")
_CODE = re.compile(r"(?:№|#)?\s*\d+(?:[.-]\d+)*\.?")


def field(position: Position) -> str | None:
    """Field names only have this significance in a structural header."""
    caption = (position.cached_value or "").strip()
    role = _caption_role(caption)
    if role:
        return role
    if caption.casefold() in {
        "номер",
        "порядковый номер",
        "номер строки",
        "№ строки",
        "number",
        "line number",
        "id",
    }:
        return "index"
    if caption.casefold() == "description":
        return "label"
    if _FOOTNOTE.match(caption):
        return "note"
    if _NOTE.match(caption) or caption.casefold() in {"комм", "комм.", "сноска"}:
        return "note"
    if _QUOTE.search(caption):
        return "quote"
    return None


def named(position: Position) -> bool:
    return bool(_NAMED.fullmatch((position.cached_value or "").strip()))


def _standalone(text: str) -> bool:
    return is_block_unit_caption(text) or (
        is_unit_text(text) and text.casefold() not in {"index", "date", "text", "year", "years"}
    )


def text_role(position: Position) -> str:
    """Preserve the original string on Position. Only match on a whitespace-normalized copy."""
    if position.kind != "text":
        return position.kind
    text = " ".join((position.cached_value or "").split())
    if not text:
        return "empty_text"
    if _CODE.fullmatch(text):
        return "code"
    if _FOOTNOTE.match(text):
        return "note"
    if _DENIAL.search(_TAX.sub("", text)):
        return "negation"
    if _NOTE.match(text):
        return "note"
    if _QUOTE.search(text) or has_currency_pair(text):
        return "quote"
    declaration = _NAMED.fullmatch(text)
    if _standalone(declaration[1] if declaration else text):
        return "declaration"
    suffix = _SUFFIX.search(text)
    if suffix and _standalone((suffix[1] or suffix[2]).strip()):
        return "compound"
    if currency_code_from_text(text):
        return "mention"
    return "text"
