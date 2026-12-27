from __future__ import annotations

from typing import Any

from xlrd.formula import func_defs

from finance_context.formulas.scan import FormulaSyntaxError, Token

_XL_FUNC_PREFIXES = ("_xlfn.", "_xlws.")
# xlrd's BIFF signatures use the old 30-argument ceiling for variadic functions.
# A modern worksheet allows up to 255 positions, including omitted ones.
_ARG_COUNTS = {
    name: (minimum, 255 if maximum == 30 else maximum)
    for name, minimum, maximum, *_ in func_defs.values()
}
_ARG_COUNTS.update({
    "IFERROR": (2, 2), "IFNA": (2, 2), "XLOOKUP": (3, 6), "XMATCH": (2, 4),
    "XIRR": (2, 3), "XNPV": (3, 3), "AVERAGEIF": (2, 3),
    # Excel worksheet signatures differ from BIFF even below its argument limit.
    "FIXED": (1, 3),
    "GETPIVOTDATA": (2, 2 + 2 * 126),  # data field, pivot table, field/item pairs
    "RTD": (3, 2 + 253),  # ProgID, server, topics
})
_ALIASES = {
    "ЕСЛИ": "IF", "ЕСЛИОШИБКА": "IFERROR", "ЕСНД": "IFNA",
    "ВПР": "VLOOKUP", "ГПР": "HLOOKUP", "ИНДЕКС": "INDEX", "ПОИСКПОЗ": "MATCH",
    "ОКРУГЛ": "ROUND", "СУММ": "SUM", "СРЗНАЧ": "AVERAGE", "СМЕЩ": "OFFSET",
    "ПЛТ": "PMT", "БС": "FV", "ПС": "PV", "СТАВКА": "RATE",
    "ФИКСИРОВАННЫЙ": "FIXED", "ЗНАЧЕН": "VALUE", "ДРВ": "RTD",
    "ПОЛУЧИТЬ.ДАННЫЕ.СВОДНОЙ.ТАБЛИЦЫ": "GETPIVOTDATA",
}


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.i = 0
        self._has_omissions = False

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
        root = self._parse_concat()
        # A missing slot can be in a sibling or a later operand. Only formulas
        # newly accepted because of omissions need the stricter arity checks.
        if self._has_omissions:
            _validate_calls(root)
        return root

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
        if self._op("^"):
            self.eat("OP")
            node = {"op": "bin", "kind": "^", "left": node, "right": self._parse_pow()}
        return node

    def _parse_unary(self) -> dict[str, Any]:
        if self._op("+") or self._op("-"):
            op = self.eat("OP").value
            return {"op": "unary", "kind": op, "expr": self._parse_unary()}
        return self._parse_postfix()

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
            node = self._parse_concat()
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
            while True:
                token = self.peek()
                if token is not None and token.kind in {"SEP", "RPAREN"}:
                    # A missing slot has a function-specific meaning in Excel.
                    self._has_omissions = True
                    args.append({"op": "missing"})
                else:
                    args.append(self._parse_concat())
                if self.peek() is None or self.peek().kind != "SEP":
                    break
                self.eat("SEP")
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


def _validate_arguments(name: str, args: list[dict[str, Any]]) -> None:
    key = name.upper()
    key = _ALIASES.get(key, key)
    bounds = _ARG_COUNTS.get(key)
    if bounds is None:
        # Unknown wrappers are allowed only when their own slots are filled.
        if any(arg["op"] == "missing" for arg in args):
            raise FormulaSyntaxError(f"invalid omitted argument for {name}")
        return
    if not bounds[0] <= len(args) <= bounds[1]:
        raise FormulaSyntaxError(f"invalid argument count for {name}")

    # A missing slot is distinct from an empty string or a cell with a blank cache.
    if key == "FIXED" and args[0]["op"] == "missing":
        raise FormulaSyntaxError("FIXED requires a number")
    if key == "GETPIVOTDATA":
        if len(args) % 2 or any(arg["op"] == "missing" for arg in args):
            raise FormulaSyntaxError("GETPIVOTDATA requires complete field/item pairs")
    # A local RTD server may be omitted between the ProgID and the first topic.
    if key == "RTD" and (args[0]["op"] == "missing" or args[2]["op"] == "missing"):
        raise FormulaSyntaxError("RTD requires a ProgID and first topic")


def _validate_calls(node: dict[str, Any]) -> None:
    op = node["op"]
    if op == "func":
        args = node["args"]
        _validate_arguments(node["name"], args)
        for arg in args:
            _validate_calls(arg)
    elif op == "bin":
        _validate_calls(node["left"])
        _validate_calls(node["right"])
    elif op in {"unary", "percent"}:
        _validate_calls(node["expr"])


def _canonical_func_name(name: str) -> str:
    text = name
    while True:
        lowered = text.lower()
        matched = next((p for p in _XL_FUNC_PREFIXES if lowered.startswith(p)), None)
        if matched is None:
            return text
        text = text[len(matched) :]
