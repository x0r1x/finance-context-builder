from __future__ import annotations

from typing import Any

from finance_context.formulas.bounds import MAX_NESTING, FormulaLimit
from finance_context.formulas.scan import FormulaSyntaxError, Token

_PRECEDENCE = {
    "&": 1,
    "=": 2,
    "<>": 2,
    "<": 2,
    ">": 2,
    "<=": 2,
    ">=": 2,
    "+": 3,
    "-": 3,
    "*": 4,
    "/": 4,
    "^": 5,
}
_XL_FUNC_PREFIXES = ("_xlfn.", "_xlws.")


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.i = 0
        self.nesting = 0

    def peek(self) -> Token | None:
        if self.i >= len(self.tokens):
            return None
        return self.tokens[self.i]

    def eat(self, kind: str | None = None) -> Token:
        tok = self.peek()
        if tok is None or (kind is not None and tok.kind != kind):
            raise FormulaSyntaxError("unexpected token")
        self.i += 1
        return tok

    def parse_expr(self) -> dict[str, Any]:
        if self.nesting > MAX_NESTING:
            raise FormulaLimit("nesting")
        self.nesting += 1
        try:
            return self._parse_binary()
        finally:
            self.nesting -= 1

    def _parse_binary(self) -> dict[str, Any]:
        # A group recurses only at a primary, never once per precedence level.
        node = self._parse_unary()
        pending: list[tuple[dict[str, Any], str]] = []
        while (tok := self.peek()) is not None and tok.kind == "OP" and tok.value in _PRECEDENCE:
            op = self.eat().value
            while pending:
                previous = pending[-1][1]
                if _PRECEDENCE[previous] < _PRECEDENCE[op] or previous == op == "^":
                    break
                left, kind = pending.pop()
                node = {"op": "bin", "kind": kind, "left": left, "right": node}
            pending.append((node, op))
            node = self._parse_unary()
        while pending:
            left, kind = pending.pop()
            node = {"op": "bin", "kind": kind, "left": left, "right": node}
        return node

    def _parse_unary(self) -> dict[str, Any]:
        if not (self._op("+") or self._op("-")):
            return self._parse_postfix()
        signs = []
        while self._op("+") or self._op("-"):
            signs.append(self.eat("OP").value)
        node = self._parse_postfix()
        for sign in reversed(signs):
            node = {"op": "unary", "kind": sign, "expr": node}
        return node

    def _parse_postfix(self) -> dict[str, Any]:
        node = self._parse_primary()
        if self._op("%"):
            self.eat("OP")
            node = {"op": "percent", "expr": node}
        return node

    def _parse_primary(self) -> dict[str, Any]:
        tok = self.peek()
        if tok is None:
            raise FormulaSyntaxError("expected value")
        if tok.kind == "NUMBER":
            self.eat()
            return {"op": "num", "value": tok.value}
        if tok.kind == "STRING":
            self.eat()
            return {"op": "str", "value": tok.value}
        if tok.kind in {"NAME", "REF", "ERROR"}:
            self.eat()
            following = self.peek()
            if tok.kind == "NAME" and following and following.kind == "LPAREN":
                return self._parse_call(tok.value)
            node = _operand(tok)
            if following and following.kind == "COLON":
                self.eat("COLON")
                end = _operand(self.eat())
                # A shifted #REF! or an impossible anchored address invalidates
                # the pair. Neither endpoint is an independent precedent.
                points = (node, end)
                if any(p["op"] == "invalid_ref" or p.get("value") == "#REF!" for p in points):
                    return {"op": "invalid_ref"}
                # The scanner handles address pairs. A name on either side
                # needs binding later, while the other end can still move.
                if {node["op"], end["op"]} not in ({"name"}, {"name", "ref"}):
                    raise FormulaSyntaxError("expected named range")
                return {"op": "range", "named": True, "start": node, "end": end}
            return node
        if tok.kind == "LPAREN":
            self.eat()
            node = self.parse_expr()
            self.eat("RPAREN")
            return node
        if tok.kind == "LBRACE":
            return self._parse_array()
        raise FormulaSyntaxError("expected value")

    def _parse_array(self) -> dict[str, Any]:
        """Array constant: `,` between columns, `;` between rows, constants only."""
        self.eat("LBRACE")
        rows: list[list[dict[str, Any]]] = [[self._parse_array_item()]]
        while True:
            tok = self.eat()
            if tok.kind == "SEP":
                rows[-1].append(self._parse_array_item())
            elif tok.kind == "ROWSEP":
                rows.append([self._parse_array_item()])
            elif tok.kind == "RBRACE":
                break
            else:
                raise FormulaSyntaxError("bad array constant")
        if len({len(row) for row in rows}) != 1:
            raise FormulaSyntaxError("ragged array constant")
        return {"op": "array", "rows": rows}

    def _parse_array_item(self) -> dict[str, Any]:
        tok = self.eat()
        if tok.kind == "OP" and tok.value in {"+", "-"}:
            number = self.eat("NUMBER").value
            return self._array_number(-number if tok.value == "-" else number)
        if tok.kind == "NUMBER":
            return self._array_number(tok.value)
        if tok.kind == "STRING":
            return {"op": "str", "value": tok.value}
        if tok.kind == "ERROR":
            return {"op": "err", "value": tok.value}
        if tok.kind == "NAME" and tok.value.upper() in {"TRUE", "FALSE"}:
            return {"op": "name", "value": tok.value.upper()}
        raise FormulaSyntaxError("array constant holds constants only")

    def _array_number(self, value: float) -> dict[str, Any]:
        node: dict[str, Any] = {"op": "num", "value": value}
        if self._op("%"):
            self.eat("OP")
            node = {"op": "percent", "expr": node}
        return node

    def _parse_call(self, name: str) -> dict[str, Any]:
        self.eat("LPAREN")
        args: list[dict[str, Any]] = []
        if self.peek() is not None and self.peek().kind != "RPAREN":
            args.append(self.parse_expr())
            while self.peek() is not None and self.peek().kind == "SEP":
                self.eat("SEP")
                args.append(self.parse_expr())
        self.eat("RPAREN")
        return {"op": "func", "name": _canonical_func_name(name), "args": args}

    def _op(self, value: str) -> bool:
        tok = self.peek()
        return tok is not None and tok.kind == "OP" and tok.value == value


def _operand(tok: Token) -> dict[str, Any]:
    # A qualified name arrives as REF. Keep the qualifier on each endpoint,
    # including an explicitly empty one, until the complete operand is known.
    if tok.kind == "REF":
        return tok.value
    if tok.kind == "NAME":
        return {"op": "name", "value": tok.value}
    if tok.kind == "ERROR":
        return {"op": "err", "value": tok.value}
    raise FormulaSyntaxError("expected reference or name")


def _canonical_func_name(name: str) -> str:
    text = name
    while True:
        lowered = text.lower()
        matched = next((p for p in _XL_FUNC_PREFIXES if lowered.startswith(p)), None)
        if matched is None:
            return text
        text = text[len(matched) :]
