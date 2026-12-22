"""Series values on a layout row.

`values` stays a flat list of cached strings. Status and scale sit beside
that list. They are not a second cell catalog.
"""

from __future__ import annotations

import logging
import math

from finance_context.layout.cells import parse_number
from finance_context.vocab import ValueStatus

SCALE_FACTORS: dict[str, int] = {
    "unit": 1,
    "k": 1_000,
    "m": 1_000_000,
    "bn": 1_000_000_000,
}


def scale_factor_for(scale: str | None) -> int | None:
    if scale is None:
        return None
    return SCALE_FACTORS.get(scale)


def value_status(text: str | None, *, applicable: bool) -> ValueStatus:
    if not applicable:
        return "not_applicable"
    if text in (None, ""):
        return "empty"
    if _is_zero(text):
        return "zero_explicit"
    return "cached"


def normalize_value(text: str | None, factor: int | None) -> str | None:
    """Canonical decimal. Scale multiplies only when the factor is not 1.

    `factor is None` still parses scientific notation and float residue.
    A date or other non-number stays `None`. The cached `values[]` string
    is left unchanged by the caller. A finite cache times `k` / `m` / `bn`
    that leaves the float range is `None` too: an empty string would later
    be read as magnitude 0.
    """
    if text in (None, ""):
        return None
    number = _parse_number(text)
    if number is None:
        return None
    multiplier = 1 if factor in (None, 1) else factor
    scaled = number * multiplier
    if not math.isfinite(scaled):
        return None
    return format_number(scaled)


def excludes_measure(cell: dict, *, allow_plain_text: bool = False) -> bool:
    """Флаги, ошибки и числоподобные строки не подтверждают размерность суммы."""
    kind = cell.get("cache_type")
    # Введённые как текст числа проходят штатный разбор групп и запятой.
    if allow_plain_text and kind in ("s", "inlineStr"):
        logging.getLogger("finance_context.pipeline").info("cache_parse reason=unscaled_input")
        return False
    if kind in (None, "n"):
        return False
    return kind in ("b", "e") or _parse_number(cell.get("cached_value") or "") is not None


def normalize_series(values: list[str | None], factor: int | None) -> list[str | None]:
    """Normalize each cache independently so other periods cannot erase small amounts."""
    return [normalize_value(value, factor) for value in values]


def _is_zero(text: str) -> bool:
    number = _parse_number(text)
    return number is not None and number == 0.0


def _parse_number(text: str) -> float | None:
    """Same number as layout: a comma is the decimal mark, grouping spaces drop.

    A trailing percent sign is the unit, not part of the number.
    """
    cleaned = text.strip()
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return None
    return parse_number(cleaned)


def format_number(number: float) -> str:
    if not math.isfinite(number):
        return ""
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.10f}".rstrip("0").rstrip(".")
