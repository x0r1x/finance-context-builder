from __future__ import annotations

from typing import Any

from finance_context.formulas.bounds import MAX_NESTING, FormulaLimit
from finance_context.formulas.scan import FormulaSyntaxError, Token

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
            return self._parse_concat()
        finally:
            self.nesting -= 1

    def _parse_concat(self) -> dict[str, Any]:
        node = self._parse_compare()
        while self._op("&"):
            self.eat("OP")
            node = {"op": "bin", "kind": "&", "left": node, "right": self._parse_compare()}
        return node

    def _parse_compare(self) -> dict[str, Any]:
        node = self._parse_add()
        while True:
            tok = self.peek()
            compares = {"=", "<>", "<", ">", "<=", ">="}
            if tok is None or tok.kind != "OP" or tok.value not in compares:
                return node
            op = self.eat("OP").value
            node = {"op": "bin", "kind": op, "left": node, "right": self._parse_add()}

    def _parse_add(self) -> dict[str, Any]:
        node = self._parse_mul()
        while self._op("+") or self._op("-"):
            op = self.eat("OP").value
            node = {"op": "bin", "kind": op, "left": node, "right": self._parse_mul()}
        return node

    def _parse_mul(self) -> dict[str, Any]:
        node = self._parse_pow()
        while self._op("*") or self._op("/"):
            op = self.eat("OP").value
            node = {"op": "bin", "kind": op, "left": node, "right": self._parse_pow()}
        return node

    def _parse_pow(self) -> dict[str, Any]:
        node = self._parse_unary()
        if not self._op("^"):
            return node
        # Fold from the right to preserve the grammar without recursive calls.
        operands = [node]
        while self._op("^"):
            self.eat("OP")
            operands.append(self._parse_unary())
        node = operands.pop()
        while operands:
            node = {"op": "bin", "kind": "^", "left": operands.pop(), "right": node}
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
        if tok.kind == "ERROR":
            self.eat()
            return {"op": "err", "value": tok.value}
        if tok.kind == "REF":
            self.eat()
            return tok.value
        if tok.kind == "NAME":
            self.eat()
            if self.peek() is not None and self.peek().kind == "LPAREN":
                return self._parse_call(tok.value)
            if self.peek() is not None and self.peek().kind == "COLON":
                return self._parse_named_range(tok.value)
            return {"op": "name", "value": tok.value}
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

    def _parse_named_range(self, start: str) -> dict[str, Any]:
        self.eat("COLON")
        tok = self.peek()
        if tok is None or tok.kind != "NAME":
            raise FormulaSyntaxError("expected name after :")
        end = self.eat("NAME").value
        return {"op": "range", "named": True, "start_name": start, "end_name": end}

    def _op(self, value: str) -> bool:
        tok = self.peek()
        return tok is not None and tok.kind == "OP" and tok.value == value


def _canonical_func_name(name: str) -> str:
    text = name
    while True:
        lowered = text.lower()
        matched = next((p for p in _XL_FUNC_PREFIXES if lowered.startswith(p)), None)
        if matched is None:
            return text
        text = text[len(matched) :]
