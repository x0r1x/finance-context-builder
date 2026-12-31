"""Evidence for one compiled cell. No workbook access, execution or publication.

B03 owns the normalized AST (including shifts). A local error is an err
operand and a skipped slot is missing. Never reconstruct either from text.
B02 must supply a verified version covering both the cell and the typed
input facts keyed by Sheet!A1. A cache is an observation, never an input.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Literal

from finance_context.excel.a1 import format_addr, in_grid
from finance_context.formulas.models import IrCell, ast_json_text
from finance_context.formulas.render import _range_edge, _ref_edge

type Facts = Mapping[str, bool | int | float]


@dataclass(frozen=True, slots=True)
class Occurrence:
    at: tuple[int, ...]  # zero-based path through argument slots, including repeats
    kind: str
    target: str | None
    gap: str | None = None


@dataclass(frozen=True, slots=True)
class Control:
    """Exact ratio on supplied numeric facts only. No Excel rounding or coercion."""

    result: str
    comparison: Literal["matches", "mismatch", "absent", "non_numeric"]


@dataclass(frozen=True, slots=True)
class FunctionEvidence:
    source: str
    version: str | None
    function: str | None
    slots: tuple[str, ...]
    arity_ok: bool | None
    static: tuple[Occurrence, ...]
    path: tuple[int, ...] | None  # required top-level slots, not proof of a result
    gap: str | None
    cached_value: str | None
    cache_type: str | None
    control: Control | None


# Match the numeric cache syntax used by graph.value_sources. Decimal alone
# also accepts separators and non-ASCII digits that are not Excel numbers.
_NUMERIC_CACHE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")

_ARITY = {
    "FIXED": (1, 3),
    "IF": (2, 3),
    "SUM": (1, 255),
    "AVERAGE": (1, 255),
    "SUMPRODUCT": (1, 255),
}


def _name(node: dict) -> str:
    return node["name"].upper() if node["op"] == "func" else ""


def _children(node: dict) -> tuple[dict, ...]:
    match node["op"]:
        case "func":
            return tuple(node["args"])
        case "bin":
            return node["left"], node["right"]
        case "percent" | "unary":
            return (node["expr"],)
    return ()


def _static(node: dict, cell: IrCell, at: tuple[int, ...] = ()) -> Iterator[Occurrence]:
    op = node["op"]
    if op in ("ref", "range") and not node.get("named"):
        points = (node,) if op == "ref" else (node["start"], node["end"])
        if any(
            p.get("op") == "err"
            or not in_grid(
                1 if node.get("row_only") else p.get("col", 0),
                1 if node.get("col_only") else p.get("row", 0),
            )
            for p in points
        ):
            yield Occurrence(at, op, None, "invalid_reference")
            return
        edge = _ref_edge if op == "ref" else _range_edge
        item = edge(node, cell.sheet, f"{cell.sheet}!{cell.addr}")
        yield Occurrence(
            at, item.kind, item.target, "external" if item.kind == "external" else None
        )
    elif op == "err":
        yield Occurrence(at, op, None, node["value"])
    elif op in ("name", "range"):
        target = node["value"] if op == "name" else f"{node['start_name']}:{node['end_name']}"
        if sheet := node.get("sheet"):
            target = f"{sheet}!{target}"
        yield Occurrence(at, op, target, "unresolved_name")
    elif op in ("func", "bin", "percent", "unary"):
        for i, child in enumerate(_children(node)):
            yield from _static(child, cell, (*at, i))
    elif op not in ("num", "str", "missing"):
        yield Occurrence(at, op, None, "unsupported_operand")


def _vector(node: dict, sheet: str, values: Facts) -> list[Fraction] | None:
    """Only complete, ascending one-dimensional local ranges, bounded by supplied facts."""
    if node["op"] != "range" or node.get("row_only") or node.get("col_only"):
        return None
    start, end = node["start"], node["end"]
    x, y = start["col"], start["row"]
    dx, dy = end["col"] - x, end["row"] - y
    if min(dx, dy) != 0 or max(dx, dy) >= len(values):
        return None
    out = []
    for i in range(max(dx, dy) + 1):
        addr = format_addr(x + (i if dx else 0), y + (i if dy else 0))
        value = values.get(f"{node.get('sheet') or sheet}!{addr}")
        if type(value) not in (int, float) or not (-math.inf < value < math.inf):
            return None
        out.append(Fraction(str(value)))
    return out


def _control(cell: IrCell, result: Fraction) -> Control:
    if cell.cached_value is None:
        return Control(str(result), "absent")
    if cell.cache_type == "n" and _NUMERIC_CACHE.fullmatch(cell.cached_value):
        try:
            cached = Decimal(cell.cached_value)
        except InvalidOperation:
            pass
        else:
            if cached.is_finite():
                return Control(str(result), "matches" if cached == result else "mismatch")
    return Control(str(result), "non_numeric")


def _mean(cell: IrCell, args: tuple[dict, ...], values: Facts) -> tuple[Control | None, str | None]:
    prices = _vector(args[0], cell.sheet, values)
    if prices is None:
        return None, "incomplete_prices"
    if len(args) == 1:
        return _control(cell, sum(prices) / len(prices)), None
    weights = _vector(args[1], cell.sheet, values)
    if weights is None or len(weights) != len(prices):
        return None, "incomplete_weights"
    prices_horizontal = args[0]["start"]["row"] == args[0]["end"]["row"]
    weights_horizontal = args[1]["start"]["row"] == args[1]["end"]["row"]
    if prices_horizontal != weights_horizontal:
        return None, "shape_mismatch"
    total = sum(weights)
    if not total:
        return None, "zero_denominator"
    weighted = sum(p * w for p, w in zip(prices, weights, strict=True))
    return _control(cell, weighted / total), None


def function_evidence(cell: IrCell, *, version: str | None, values: Facts) -> FunctionEvidence:
    """Inspect the compiled tree only. With no tree, even a known formula
    text or cached value cannot establish an independent operand.
    """
    text = ast_json_text(cell.ast_json)
    node = json.loads(text) if text else None
    name = (_name(node) or node.get("kind")) if node else None
    args = _children(node) if node else ()
    static = tuple(_static(node, cell)) if node else ()
    bounds = (2, 2) if node and node["op"] == "bin" else _ARITY.get(name)
    arity = bounds[0] <= len(args) <= bounds[1] if bounds else None

    def evidence(
        gap: str | None = None, path: tuple[int, ...] | None = None, control: Control | None = None
    ) -> FunctionEvidence:
        return FunctionEvidence(
            source=f"{cell.sheet}!{cell.addr}",
            version=version,
            function=name,
            slots=tuple(_name(arg) or arg["op"] for arg in args),
            arity_ok=arity,
            static=static,
            path=path,
            gap=gap,
            cached_value=cell.cached_value,
            cache_type=cell.cache_type,
            control=control,
        )

    if cell.unparsed:
        return evidence("unparsed")
    if not node:
        return evidence("missing_ast")
    if not isinstance(version, str) or not version.strip():
        return evidence("missing_version")
    if arity is False:
        return evidence("invalid_arity")
    path = tuple(range(len(args)))
    if name == "IF":
        condition = next((o for o in static if o.at == (0,)), None)
        if condition and condition.gap:
            return evidence(condition.gap)
        flag = (
            values.get(condition.target)
            if condition and condition.kind in ("ref", "cross_sheet")
            else None
        )
        if type(flag) is not bool:
            return evidence("unknown_condition")
        branch = 1 if flag else 2
        path = (0, branch) if branch < len(args) else (0,)
    for item in static:
        if item.gap and (not item.at or item.at[0] in path):
            return evidence(item.gap)
    if any(args[i]["op"] == "missing" and (name != "FIXED" or i == 0) for i in path):
        return evidence("missing_argument")
    if (
        name == "/"
        and node["op"] == "bin"
        and _name(args[0]) == "SUMPRODUCT"
        and _name(args[1]) == "SUM"
    ):
        factors = _children(args[0])
        # Anchors affect shifts, not the identity of the resulting range.
        # Compare the two direct slots, including sheet and ordered endpoints.
        ranges = {item.at: item.target for item in static if item.kind == "range"}
        if (
            len(factors) != 2
            or len(_children(args[1])) != 1
            or (0, 1) not in ranges
            or ranges[(0, 1)] != ranges.get((1, 0))
        ):
            return evidence("unverified_weights")
        control, gap = _mean(cell, factors, values)
        return evidence(gap, path, control)
    if name == "AVERAGE" and len(args) == 1 and args[0]["op"] == "range":
        control, gap = _mean(cell, args, values)
        return evidence(gap, path, control)
    if name == "+" and node["op"] == "bin":
        for aggregate, independent in (args, args[::-1]):
            if (
                _name(aggregate) == "SUM"
                and len(aggregate["args"]) == 1
                and aggregate["args"][0]["op"] == "range"
                and independent["op"] == "ref"
            ):
                return evidence(path=path)
    if _name(node) not in _ARITY or any(
        args[i]["op"] in ("func", "bin", "unary", "percent") for i in path
    ):
        return evidence("unsupported_expression")
    return evidence(path=path)
