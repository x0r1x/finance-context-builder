"""Independent grammar for the synthetic books. Reject unconsumed or unknown syntax."""

import re
from decimal import Decimal

from xlsxwriter.utility import xl_cell_to_rowcol

_NUMBER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_STRING = re.compile(r'"(?:[^"]|"")*"')
_CALL = re.compile(r"([A-Za-z_]\w*)\s*\(")
_SHEET = re.compile(r"('(?:[^']|'')+'|[\w.]+)!")
_A1 = re.compile(r"(\$?)([a-zA-Z]{1,3})(\$?)([1-9]\d*)")
_RC = re.compile(r"R(\[-?\d+\]|[1-9]\d*)C(\[-?\d+\]|[1-9]\d*)", re.I)
_BINARY = {"&": 1, "+": 2, "-": 2, "*": 3, "/": 3, "^": 4}


def same_tree(expected, actual):
    """An AST number may serialize as 1 or 1.0. JSON true is a different type."""
    if isinstance(expected, Decimal) and type(actual) is int:
        return expected == Decimal(actual)
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(
            same_tree(value, actual[k]) for k, value in expected.items()
        )
    if isinstance(expected, (list, tuple)):
        return len(expected) == len(actual) and all(
            same_tree(a, b) for a, b in zip(expected, actual, strict=True)
        )
    return expected == actual


class _Expression:
    def __init__(self, addr, text, template):
        self.origin = xl_cell_to_rowcol(addr)
        self.text = text
        self.pos = 0
        self.template = template

    def take(self, pattern):
        while self.text[self.pos : self.pos + 1].isspace():
            self.pos += 1
        if match := pattern.match(self.text, self.pos):
            self.pos = match.end()
            return match
        return None

    def accept(self, char):
        return self.take(re.compile(re.escape(char))) is not None

    def operand(self):
        if self.accept("("):
            expr = self.expression()
            assert self.accept(")"), self.text
            return expr
        if self.accept("+") or self.accept("-"):
            sign = self.text[self.pos - 1]
            return dict(op="unary", kind=sign, expr=self.operand())
        if m := self.take(_STRING):
            return dict(op="str", value=m[0][1:-1].replace('""', '"'))
        if m := self.take(_CALL):
            args = [self.expression()]
            while self.accept(","):
                args.append(self.expression())
            assert self.accept(")"), self.text
            return dict(op="func", name=m[1].upper(), args=args)
        sheet = self.take(_SHEET)
        if not sheet and (m := self.take(_NUMBER)):
            return dict(op="num", value=Decimal(m[0]))
        ref = self.take(_RC if self.template else _A1)
        assert ref, ("unsupported operand", self.text, self.pos)
        if self.template:

            def coordinate(token, origin):
                relative = token.startswith("[")
                return (origin + 1 + int(token[1:-1]) if relative else int(token), not relative)

            row, ar = coordinate(ref[1], self.origin[0])
            col, ac = coordinate(ref[2], self.origin[1])
        else:
            row = int(ref[4])
            col = xl_cell_to_rowcol(ref[2].upper() + "1")[1] + 1
            ar, ac = bool(ref[3]), bool(ref[1])
            assert col <= 16384 and row <= 1048576, ref[0]
        node = dict(op="ref", col=col, row=row, abs_col=ac, abs_row=ar)
        if sheet:
            title = sheet[1]
            node["sheet"] = title[1:-1].replace("''", "'") if title.startswith("'") else title
        return node

    def expression(self, minimum=1):
        left = self.operand()
        while self.accept("%"):
            left = dict(op="percent", expr=left)
        while (op := self.text[self.pos : self.pos + 1]) in _BINARY and _BINARY[op] >= minimum:
            self.pos += 1
            right = self.expression(_BINARY[op] + 1)
            left = dict(op="bin", kind=op, left=left, right=right)
        return left


def parse(addr, text, *, template=False):
    if text is None:
        return None
    if template:
        assert isinstance(text, str) and text.startswith("="), ("missing template prefix", text)
        text = text[1:]
    reader = _Expression(addr, text.strip(), template)
    tree = reader.expression()
    assert reader.pos == len(reader.text), ("trailing formula input", text, reader.pos)
    return tree


def references(tree):
    """Yield occurrences, in operand order and before deduplication."""
    if tree["op"] == "ref":
        yield tree
    for key in ("left", "right", "expr"):
        if key in tree:
            yield from references(tree[key])
    for arg in tree.get("args", []):
        yield from references(arg)


def _number(value):
    if not value:
        return "0"
    if value.adjusted() < -4:
        mantissa, exponent = format(value, "e").split("e")
        if "." in mantissa:
            mantissa = mantissa.rstrip("0").rstrip(".")
        return f"{mantissa}e{int(exponent):+03}"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def formula_template(addr, expression):
    """Canonical row vote, computed without evaluating the formula or using floats."""
    if expression is None:
        return None
    row, col = xl_cell_to_rowcol(addr)

    def render(node, parent=0):
        op = node["op"]
        if op == "ref":
            r = node["row"] if node["abs_row"] else f"[{node['row'] - row - 1}]"
            c = node["col"] if node["abs_col"] else f"[{node['col'] - col - 1}]"
            sheet = node.get("sheet", "")
            if sheet and not re.fullmatch(r"[\w.]+", sheet):
                sheet = "'" + sheet.replace("'", "''") + "'"
            return (sheet + "!" if sheet else "") + f"R{r}C{c}"
        if op == "num":
            return _number(node["value"])
        if op == "str":
            return '"' + node["value"].replace('"', '""') + '"'
        if op == "func":
            return node["name"] + "(" + ",".join(map(render, node["args"])) + ")"
        if op == "percent":
            prec = 5
            text = render(node["expr"], prec) + "%"
        elif op == "unary":
            prec = 6
            text = node["kind"] + render(node["expr"], prec)
        else:
            prec = _BINARY[node["kind"]]
            text = render(node["left"], prec) + node["kind"] + render(node["right"], prec + 1)
        return "(" + text + ")" if prec < parent else text

    return "=" + render(parse(addr, expression))
