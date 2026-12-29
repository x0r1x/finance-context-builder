from __future__ import annotations

from finance_context.excel.a1 import format_addr, parse_addr
from finance_context.formulas.bounds import FormulaLimit, check_ast, too_long
from finance_context.formulas.identifiers import SheetNames
from finance_context.formulas.models import ParsedFormula
from finance_context.formulas.parse import _Parser
from finance_context.formulas.render import _collect_edges, _render, _shift_ast
from finance_context.formulas.scan import FormulaSyntaxError as FormulaSyntaxError
from finance_context.formulas.scan import _tokenize


class FormulaEngine:
    def __init__(
        self, locale_hint: str | None = None, *, sheets: SheetNames | None = None
    ) -> None:
        self.sheets = sheets
        hint = (locale_hint or "en").lower()
        self.locale = "ru" if hint.startswith("ru") else "en"
        self.decimal = "," if self.locale == "ru" else "."
        self.sep = ";" if self.locale == "ru" else ","

    def parse(self, formula: str, *, sheet: str, addr: str) -> ParsedFormula:
        if too_long(formula):
            return ParsedFormula.stopped("length")
        text = formula.removeprefix("=")
        try:
            tokens = _tokenize(text, self.decimal, self.sep)
            parser = _Parser(tokens)
            ast = parser.parse_expr()
            if parser.peek() is not None:
                raise FormulaSyntaxError("trailing tokens")
            check_ast(ast)
            origin_col, origin_row = parse_addr(addr)
            return _from_ast(
                ast, sheet, addr, origin_col, origin_row, self.sep, self.decimal, self.sheets
            )
        except FormulaLimit as exc:
            return ParsedFormula.stopped(str(exc))
        except RecursionError:
            return ParsedFormula.stopped("recursion")
        except ValueError:
            return ParsedFormula.stopped("syntax")


def shift_parsed(
    parsed: ParsedFormula,
    *,
    sheet: str,
    from_col: int,
    from_row: int,
    to_col: int,
    to_row: int,
    sep: str,
    decimal: str,
) -> ParsedFormula:
    """Move a parsed master onto another cell of the same shared group."""
    tree = parsed.partial_ast if parsed.unparsed else parsed.ast
    if tree is None:
        return ParsedFormula.stopped(parsed.reason or "syntax")
    try:
        check_ast(tree)
        dc = to_col - from_col
        dr = to_row - from_row
        ast = tree if dc == 0 and dr == 0 else _shift_ast(tree, dc, dr)
        addr = format_addr(to_col, to_row)
        return _from_ast(ast, sheet, addr, to_col, to_row, sep, decimal, parsed.sheets)
    except FormulaLimit as exc:
        return ParsedFormula.stopped(str(exc))
    except RecursionError:
        return ParsedFormula.stopped("recursion")


def _from_ast(
    ast: dict,
    sheet: str,
    addr: str,
    col: int,
    row: int,
    sep: str,
    decimal: str,
    sheets: SheetNames | None,
) -> ParsedFormula:
    parsed = ParsedFormula(ast=ast, template=None, unparsed=False, sheets=sheets)
    _collect_edges(ast, sheet, f"{sheet}!{addr}", parsed, suppress=False)
    if parsed.unparsed:
        parsed.partial_ast, parsed.ast = ast, None
    else:
        parsed.template = "=" + _render(ast, col, row, sep, decimal)
    return parsed
