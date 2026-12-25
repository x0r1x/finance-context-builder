"""One-level resolution of defined names into formula edges."""

from __future__ import annotations

from typing import Any

from finance_context.excel.a1 import format_addr
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.models import Edge


class NameIndex:
    """Workbook names and sheet-local names, built once and reused for every chunk.

    A name on the formula's sheet hides the workbook name. A later definition
    replaces an earlier one only inside the same scope.
    """

    def __init__(self, defined_names: list[Any] | None) -> None:
        self._local: dict[tuple[str, str], tuple[str, str]] = {}
        self._workbook: dict[str, str] = {}
        self._engine: FormulaEngine | None = None
        self._parsed: dict[str, dict[str, Any] | None] = {}
        for item in defined_names or []:
            fields = _defined_fields(item)
            if fields is None:
                continue
            name, formula, scope = fields
            key = name.casefold()
            if scope:
                self._local[(scope.casefold(), key)] = (formula, scope)
            else:
                self._workbook[key] = formula

    def is_boolean_literal(self, edge: Edge) -> bool:
        """Only bare TRUE/FALSE without a visible definition are literals."""
        if not _is_open_name(edge) or str(edge.target).upper() not in {"TRUE", "FALSE"}:
            return False
        return self._formula(str(edge.target), _source_sheet(edge.source), local_only=False) is None

    def apply(self, edge: Edge) -> None:
        if not _is_open_name(edge):
            return
        sheet, qualified, name = str(edge.target).rpartition("!")
        home = sheet if qualified else _source_sheet(edge.source)
        found = self._formula(name, home, local_only=bool(qualified))
        if found is None:
            return
        formula, home = found
        if "#REF!" in formula:
            return
        if "[" in formula:
            edge.kind = "external"
            edge.target = formula[1:] if formula.startswith("=") else formula
            edge.unresolved = False
            return
        ast = self._ast(formula)
        if ast is None:
            return
        _apply_formula(edge, ast, home=home)

    def _formula(self, name: str, sheet: str, *, local_only: bool) -> tuple[str, str | None] | None:
        key = name.casefold()
        if sheet:
            local = self._local.get((sheet.casefold(), key))
            if local is not None:
                return local
        if local_only:
            return None
        workbook = self._workbook.get(key)
        if workbook is not None:
            return workbook, None
        return None

    def _ast(self, formula: str) -> dict[str, Any] | None:
        if formula in self._parsed:
            return self._parsed[formula]
        if self._engine is None:
            self._engine = FormulaEngine()
        text = formula if formula.startswith("=") else f"={formula}"
        parsed = self._engine.parse(text, sheet="_", addr="A1")
        ast = parsed.ast
        if parsed.unparsed or not isinstance(ast, dict) or ast.get("external"):
            self._parsed[formula] = None
            return None
        self._parsed[formula] = ast
        return ast


def resolve_defined_name_edges(
    edges: list[Edge],
    defined_names: list[Any] | None = None,
    *,
    index: NameIndex | None = None,
) -> None:
    """Point a name edge at its local cell or range, or mark an external / broken name.

    The formula text is left unchanged. Another name, a column-only range, or a
    formula that is not one cell or one range stays an unresolved name token.
    ``index`` is the book-wide table; without it the names are indexed for this call.
    """
    chosen = index if index is not None else NameIndex(defined_names)
    # The parser keeps boolean tokens as names until workbook scopes are known.
    # Compact in place so a large workbook needs no second list of edges.
    kept = 0
    for edge in edges:
        if edge.named and chosen.is_boolean_literal(edge):
            continue
        chosen.apply(edge)
        edges[kept] = edge
        kept += 1
    del edges[kept:]


def _defined_fields(item: object) -> tuple[str, str, str | None] | None:
    if isinstance(item, dict):
        name = item.get("name")
        formula = item.get("formula")
        scope = item.get("sheet")
    else:
        name = getattr(item, "name", None)
        formula = getattr(item, "formula", None)
        scope = getattr(item, "sheet", None)
    if not name or formula is None:
        return None
    return str(name), str(formula), str(scope) if scope else None


def _source_sheet(source: str) -> str:
    sheet, sep, _addr = source.rpartition("!")
    if not sep:
        return ""
    return sheet


def _is_open_name(edge: Edge) -> bool:
    target = edge.target or ""
    return bool(
        edge.named
        and edge.unresolved
        and edge.kind == "ref"
        and target
        and ":" not in target
    )


def _apply_formula(edge: Edge, ast: dict[str, Any], *, home: str | None) -> None:
    if ast.get("op") == "ref":
        if not (ast.get("abs_col") and ast.get("abs_row")):
            return
        sheet = ast.get("sheet") or home
        if not sheet or "col" not in ast or "row" not in ast:
            return
        edge.kind = "ref"
        edge.target = f"{sheet}!{format_addr(int(ast['col']), int(ast['row']))}"
        edge.unresolved = False
        edge.abs_col = bool(ast.get("abs_col"))
        edge.abs_row = bool(ast.get("abs_row"))
        return
    if ast.get("op") != "range" or ast.get("named"):
        return
    sheet = ast.get("sheet") or home
    start = ast.get("start")
    end = ast.get("end")
    if (
        not sheet
        or not isinstance(start, dict)
        or not isinstance(end, dict)
        or "col" not in start
        or "row" not in start
        or "col" not in end
        or "row" not in end
        or not all(point.get(flag) for point in (start, end) for flag in ("abs_col", "abs_row"))
    ):
        return
    edge.kind = "range"
    edge.target = (
        f"{sheet}!{format_addr(int(start['col']), int(start['row']))}"
        f":{format_addr(int(end['col']), int(end['row']))}"
    )
    edge.unresolved = False
    edge.named = True
    edge.abs_col = bool(start.get("abs_col"))
    edge.abs_row = bool(start.get("abs_row"))
    edge.abs_col_end = bool(end.get("abs_col"))
    edge.abs_row_end = bool(end.get("abs_row"))
