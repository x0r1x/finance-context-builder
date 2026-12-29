"""One-level resolution of defined names into formula edges."""

from __future__ import annotations

from typing import Any, NamedTuple

from finance_context.excel.a1 import format_addr
from finance_context.formulas.bounds import too_long
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.models import Edge, SheetNames


class _Definition(NamedTuple):
    ast: dict[str, Any] | None
    reason: str | None
    external: bool


def _has_external_operand(ast: dict[str, Any] | None) -> bool:
    """Inspect the validated tree, including operands hidden by dynamic edges."""
    pending: list[dict[str, Any] | list] = [ast] if ast is not None else []
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if node.get("op") in {"ref", "range", "name"} and node.get("external"):
                return True
            children = node.values()
        else:
            children = node
        pending.extend(child for child in children if isinstance(child, (dict, list)))
    return False


class NameIndex:
    """Workbook names and sheet-local names, built once and reused for every chunk.

    A name on the formula's sheet hides the workbook name. A later definition
    replaces an earlier one only inside the same scope.
    """

    def __init__(
        self, defined_names: list[Any] | None, *, sheets: SheetNames | None = None
    ) -> None:
        self._local: dict[tuple[str, str], tuple[str, str]] = {}
        self._workbook: dict[str, str] = {}
        self._engine = FormulaEngine(sheets=sheets)
        self._parsed: dict[tuple[str, str | None], _Definition] = {}
        for item in defined_names or []:
            fields = _defined_fields(item)
            if fields is None:
                continue
            name, formula, scope = fields
            key = name.casefold()
            if scope:
                self._local[(scope, key)] = (formula, scope)
            else:
                self._workbook[key] = formula
        self._scopes = sheets or SheetNames(scope for scope, _ in self._local)

    def apply(self, edge: Edge) -> str | None:
        """Resolve one edge and retain the reason a definition could not be parsed."""
        if not _is_open_name(edge):
            return
        found = self._formula(str(edge.target), _source_sheet(edge.source))
        if found is None:
            return
        formula, home = found
        # A bracket or #REF! inside an Excel string is just text. Parse first
        # so every definition goes through the same budgets and tokenization.
        ast, reason, external = self._definition(formula, home)
        if ast is None:
            return reason
        if external:
            edge.kind = "external"
            edge.target = formula[1:] if formula.startswith("=") else formula
            edge.unresolved = False
            return
        _apply_formula(edge, ast, home=home)

    def operand_stop(self, target: str, source_sheet: str) -> str | None:
        """Check the same one-level definition without constructing a dependency."""
        found = self._formula(target, source_sheet)
        return self._definition(*found).reason if found is not None else None

    def _formula(self, target: str, source_sheet: str) -> tuple[str, str | None] | None:
        sheet, qualified, name = target.rpartition("!")
        if not qualified:
            sheet = source_sheet
        key = name.casefold()
        if sheet and (scope := self._scopes.resolve(sheet)):
            local = self._local.get((scope, key))
            if local is not None:
                return local
        if qualified:
            return None
        workbook = self._workbook.get(key)
        if workbook is not None:
            return workbook, None
        return None

    def _definition(self, formula: str, home: str | None) -> _Definition:
        if too_long(formula):
            return _Definition(None, "length", False)
        # A range with only its end qualified depends on the definition's
        # home sheet. Reuse other expressions across scopes as before.
        key = (formula, home if ":" in formula and "!" in formula else None)
        if key in self._parsed:
            return self._parsed[key]
        text = formula if formula.startswith("=") else f"={formula}"
        parsed = self._engine.parse(text, sheet=home or "", addr="A1")
        self._parsed[key] = _Definition(
            parsed.ast, parsed.reason, _has_external_operand(parsed.ast)
        )
        return self._parsed[key]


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
    for edge in edges:
        chosen.apply(edge)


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
