"""One-level resolution of defined names into formula edges."""

from __future__ import annotations

from typing import Any, NamedTuple

from finance_context.excel.a1 import format_addr
from finance_context.formulas.bounds import too_long
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.identifiers import IdentifierIndex, SheetNames
from finance_context.formulas.models import Edge


class _Binding(NamedTuple):
    scope: str | None
    name: str
    formula: str | None  # None means that the spelling cannot identify a unique target.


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

    A local definition shadows the workbook namespace. An ambiguous match in
    that scope cannot select either the last definition or a global fallback.
    """

    def __init__(
        self,
        defined_names: list[Any] | None,
        *,
        sheets: SheetNames | None = None,
        locale_hint: str | None = None,
    ) -> None:
        self.engine = FormulaEngine(locale_hint, sheets=sheets)
        self._parsed: dict[tuple[str, str | None], _Definition] = {}
        self._entries: dict[str | None, dict[str, str | None]] = {}
        for item in defined_names or []:
            fields = _defined_fields(item)
            if fields is None:
                continue
            name, formula, scope = fields
            entries = self._entries.setdefault(scope, {})
            if entries.setdefault(name, formula) != formula:
                entries[name] = None
        self._names = {scope: IdentifierIndex(entries) for scope, entries in self._entries.items()}
        self._scopes = sheets or SheetNames(scope for scope in self._entries if scope)

    @classmethod
    def from_workbook(cls, meta: dict) -> NameIndex:
        """Use the physical book, including hidden and empty sheets, in every projection."""
        return cls(
            meta.get("defined_names"),
            sheets=SheetNames.from_workbook(meta),
            locale_hint=meta.get("locale_hint"),
        )

    def cell_reference(self, node: dict, current: str) -> str | None:
        """Project a selector operand using exactly the compiler's binding rules."""
        if node["op"] != "name":
            return self._scopes.cell_reference(node, current)
        if node.get("external") or node.get("sheet") == "":
            return None
        name = node["value"]
        if "sheet" in node:
            name = f"{node['sheet']}!{name}"
        return self._named_cell(name, current)

    def _named_cell(self, name: str, current: str) -> str | None:
        found = self._binding(name, current)
        if found is None or found.formula is None:
            return None
        definition = self._definition(found.formula, found.scope)
        cell = _absolute_cell(definition.ast, found.scope)
        if cell is None:
            return None
        sheet, addr = cell
        physical = self._scopes.resolve(sheet)
        return f"{physical}!{addr}" if physical is not None else None

    def _range_cell(self, token: str, current: str, anchor: bool | None) -> str | None:
        # A parsed address has explicit True/False anchors, even when relative.
        # Only a name has no anchors until its definition has been resolved.
        if anchor is None:
            return self._named_cell(token, current)
        sheet, qualified, addr = token.rpartition("!")
        physical = self._scopes.resolve(sheet if qualified else current)
        return f"{physical}!{addr}" if physical is not None else None

    def apply(self, edge: Edge) -> str | None:
        """Resolve one edge and retain the reason a definition could not be parsed."""
        if edge.named and edge.kind == "range" and edge.unresolved and edge.target:
            # Both endpoints must identify cells on the same physical sheet.
            left, sep, right = edge.target.partition(":")
            if sep:
                current = _source_sheet(edge.source)
                first = self._range_cell(left, current, edge.abs_col)
                last = self._range_cell(right, current, edge.abs_col_end)
                if first and last and _source_sheet(first) == _source_sheet(last):
                    edge.target = f"{first}:{last.rpartition('!')[2]}"
                    if edge.abs_col is None:
                        edge.abs_col = edge.abs_row = True
                    if edge.abs_col_end is None:
                        edge.abs_col_end = edge.abs_row_end = True
                    edge.unresolved = False
            return None
        if not _is_open_name(edge):
            return
        found = self._binding(str(edge.target), _source_sheet(edge.source))
        if found is None:
            return
        home, _, formula = found
        if formula is None:
            return "ambiguous_name"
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
        found = self._binding(target, source_sheet)
        if found is None:
            return None
        if found.formula is None:
            return "ambiguous_name"
        return self._definition(found.formula, found.scope).reason

    def diagnostic_key(self, target: str, source_sheet: str) -> tuple[str | None, str]:
        """Deduplicate aliases only after binding to a physical definition."""
        found = self._binding(target, source_sheet)
        return (found.scope, found.name) if found else (None, target)

    def _binding(self, target: str, source_sheet: str) -> _Binding | None:
        sheet, qualified, name = target.rpartition("!")
        if not qualified:
            sheet = source_sheet
        home = self._scopes.resolve(sheet)
        if qualified and home is None:
            if self._scopes.collides(sheet):
                return _Binding(sheet, name, None)
            return None
        scopes = (home,) if qualified or home is None else (home, None)
        collision = None
        for scope in scopes:
            index = self._names.get(scope)
            if index is None:
                continue
            spelling = index.resolve(name)
            if spelling is not None:
                return _Binding(scope, spelling, self._entries[scope][spelling])
            if index.ambiguous(name):
                return _Binding(scope, name, None)
            # A full-fold collision is not a definition in this scope. A
            # genuinely matching workbook name can still be visible.
            if index.collides(name):
                collision = _Binding(scope, name, None)
        return collision

    def _definition(self, formula: str, home: str | None) -> _Definition:
        if too_long(formula):
            return _Definition(None, "length", False)
        # A range with only its end qualified depends on the definition's
        # home sheet. Reuse other expressions across scopes as before.
        key = (formula, home if ":" in formula and "!" in formula else None)
        if key in self._parsed:
            return self._parsed[key]
        text = formula if formula.startswith("=") else f"={formula}"
        parsed = self.engine.parse(text, sheet=home or "", addr="A1")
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
    if not name or formula is None or scope == "":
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


def _absolute_cell(ast: dict | None, home: str | None) -> tuple[str, str] | None:
    """One-level definitions require a fixed local cell, even in a selector or pair."""
    if not ast or ast.get("op") != "ref" or ast.get("external"):
        return None
    sheet = ast.get("sheet", home)
    if not sheet or not (ast.get("abs_col") and ast.get("abs_row")):
        return None
    return sheet, format_addr(ast["col"], ast["row"])


def _apply_formula(edge: Edge, ast: dict[str, Any], *, home: str | None) -> None:
    if cell := _absolute_cell(ast, home):
        sheet, addr = cell
        edge.kind = "ref"
        edge.target = f"{sheet}!{addr}"
        edge.unresolved = False
        edge.abs_col = edge.abs_row = True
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
