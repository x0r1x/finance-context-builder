from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from finance_context.excel.a1 import (
    CELL_TOKEN,
    COL_RANGE,
    DELETED_AXIS_RANGE,
    MAX_ADDRESS_DIGITS,
    NAME_TOKEN,
    ROW_RANGE,
    col_to_index,
    in_grid,
)
from finance_context.formulas.bounds import FormulaLimit

_ERRORS = (
    "#GETTING_DATA!",
    "#DIV/0!",
    "#VALUE!",
    "#NULL!",
    "#NAME?",
    "#NUM!",
    "#N/A",
    "#REF!",
)


_UNQUOTED_SHEET = re.compile(r"[^\W\d][\w.]*!")


_BRACKET_SHEET = re.compile(r"[\w.]+")


class FormulaSyntaxError(ValueError):
    pass


@dataclass
class Token:
    kind: str
    value: Any
    pos: int


def _tokenize(text: str, decimal: str, sep: str) -> list[Token]:
    tokens: list[Token] = []
    has_deleted_ref = "#REF!" in text
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"' and not text.startswith('""!', i):
            value, i = _scan_string(text, i)
            tokens.append(Token("STRING", value, i))
            continue
        if has_deleted_ref and (broken := DELETED_AXIS_RANGE.match(text, i)):
            # Match the partial AST produced by shifting an axis past the grid.
            tokens.append(Token("REF", {"op": "invalid_ref"}, i))
            i = broken.end()
            continue
        if ch == "#":
            err = next((e for e in _ERRORS if text.startswith(e, i)), None)
            if err is None:
                raise FormulaSyntaxError("bad error token")
            tokens.append(Token("ERROR", err, i))
            i += len(err)
            continue
        if ch.isdigit() and (rows := ROW_RANGE.match(text, i)):
            # Unanchored row ranges (9:10) would otherwise start as a number.
            tokens.append(Token("REF", _axis_range(rows, "row"), i))
            i = rows.end()
            continue
        if ch.isdigit() or (
            ch == decimal and i + 1 < n and text[i + 1].isdigit()
        ):
            value, i = _scan_number(text, i, decimal)
            tokens.append(Token("NUMBER", value, i))
            continue
        if ch in "\"'[$_\\" or ch.isalpha():
            scanned = _scan_reference(text, i)
            if scanned is not None:
                node, j = scanned
                tokens.append(Token("REF", node, i))
                i = j
                continue
            if name := NAME_TOKEN.match(text, i):
                tokens.append(Token("NAME", name.group(), i))
                i = name.end()
                continue
            raise FormulaSyntaxError("unexpected character")
        if ch == sep:
            tokens.append(Token("SEP", ch, i))
            i += 1
            continue
        if ch == ";":
            # en-US array constant row break: {1,2;3,4}.
            tokens.append(Token("ROWSEP", ch, i))
            i += 1
            continue
        if text.startswith("<>", i) or text.startswith("<=", i) or text.startswith(">=", i):
            tokens.append(Token("OP", text[i : i + 2], i))
            i += 2
            continue
        if ch in "+-*/^&=<>%":
            tokens.append(Token("OP", ch, i))
            i += 1
            continue
        if ch == ":":
            tokens.append(Token("COLON", ch, i))
            i += 1
            continue
        if ch == "(":
            tokens.append(Token("LPAREN", ch, i))
            i += 1
            continue
        if ch == ")":
            tokens.append(Token("RPAREN", ch, i))
            i += 1
            continue
        if ch == "{":
            tokens.append(Token("LBRACE", ch, i))
            i += 1
            continue
        if ch == "}":
            tokens.append(Token("RBRACE", ch, i))
            i += 1
            continue
        raise FormulaSyntaxError(f"unexpected {ch!r}")
    return tokens


def _scan_string(text: str, i: int) -> tuple[str, int]:
    j = i + 1
    out: list[str] = []
    while j < len(text):
        if text[j] == '"':
            if j + 1 < len(text) and text[j + 1] == '"':
                out.append('"')
                j += 2
                continue
            return "".join(out), j + 1
        out.append(text[j])
        j += 1
    raise FormulaSyntaxError("unterminated string")


def _scan_number(text: str, i: int, decimal: str) -> tuple[float, int]:
    start = i
    n = len(text)
    while i < n and text[i].isdigit():
        i += 1
    if i < n and text[i] == decimal and i + 1 < n and text[i + 1].isdigit():
        i += 1
        while i < n and text[i].isdigit():
            i += 1
    elif decimal != "." and i < n and text[i] == "." and i + 1 < n and text[i + 1].isdigit():
        i += 1
        while i < n and text[i].isdigit():
            i += 1
    if i < n and text[i] in "eE":
        k = i + 1
        if k < n and text[k] in "+-":
            k += 1
        if k < n and text[k].isdigit():
            i = k
            while i < n and text[i].isdigit():
                i += 1
    raw = text[start:i].replace(decimal, ".")
    return float(raw), i


def _scan_reference(text: str, i: int) -> tuple[dict[str, Any], int] | None:
    qualifier = _qualifier(text, i)
    if qualifier is None:
        return _scan_range_body(text, i)
    external, sheet, j = qualifier
    # Classify before falling back to a name: [2]!XFE6 can be a workbook
    # name, but [2]!XFD6 is a coordinate missing its sheet, even without $.
    body = _scan_range_body(text, j)
    if body is not None and external and not sheet:
        raise FormulaSyntaxError("coordinate requires a sheet")
    if body is None:
        if deleted := _scan_deleted_ref(text, j):
            return deleted
        body = _scan_named_body(text, j)
        if body is None:
            return None
    node, end = body
    if external:
        node["external"] = external
    # An explicitly empty local qualifier must survive until edge collection.
    # A book-only external name ([2]!Rate) has no sheet by design.
    if sheet or not external:
        node["sheet"] = sheet
    return node, end


def _qualifier(text: str, i: int) -> tuple[str | None, str, int] | None:
    """Read the same book and sheet syntax on either side of a colon."""
    if i >= len(text):
        return None
    if text[i] == "'":
        return _quoted_qualifier(text, i)
    # The empty string followed by ! is also a malformed qualifier.
    # Keep it local to this operand, without interpreting quoted text as a sheet.
    if text.startswith('""!', i):
        return None, "", i + 3
    if text[i] == "[":
        close = text.find("]", i)
        if close <= i + 1:
            return None
        external = text[i + 1 : close]
        j = close + 1
        sheet_match = _BRACKET_SHEET.match(text, j)
        sheet = sheet_match.group() if sheet_match else ""
        j += len(sheet)
        if not text.startswith("!", j):
            return None
        return external, sheet, j + 1
    if match := _UNQUOTED_SHEET.match(text, i):
        return None, match.group()[:-1], match.end()
    return None


def _quoted_qualifier(text: str, i: int) -> tuple[str | None, str, int] | None:
    j = i + 1
    buf: list[str] = []
    while j < len(text):
        if text[j] == "'" and j + 1 < len(text) and text[j + 1] == "'":
            buf.append("'")
            j += 2
            continue
        if text[j] == "'":
            j += 1
            break
        buf.append(text[j])
        j += 1
    else:
        return None
    if j >= len(text) or text[j] != "!":
        return None
    j += 1
    quoted = "".join(buf)
    if quoted.startswith("["):
        close = quoted.find("]")
        if close <= 1:
            return None
        return quoted[1:close], quoted[close + 1 :], j
    return None, quoted, j


def _scan_named_body(text: str, start: int) -> tuple[dict[str, Any], int] | None:
    match = NAME_TOKEN.match(text, start)
    if match is None:
        return None
    return {"op": "name", "value": match.group()}, match.end()


def _scan_deleted_ref(text: str, i: int) -> tuple[dict[str, Any], int] | None:
    """Sheet-qualified ``#REF!`` is the same error operand as a bare ``#REF!``.

    The sheet and any external-book prefix are only how Excel spells a deleted
    cell. They are not a reference, so the node carries no sheet and no edges.
    """
    token = "#REF!"
    if text.startswith(token, i):
        return {"op": "err", "value": token}, i + len(token)
    return None


def _cell_node(match: re.Match[str]) -> dict[str, Any]:
    return {
        "op": "ref",
        "col": col_to_index(match.group("col")),
        "row": int(match.group("row")),
        "abs_col": bool(match.group("abscol")),
        "abs_row": bool(match.group("absrow")),
    }


def _scan_cell(text: str, i: int) -> tuple[dict[str, Any], int] | None:
    """Only grid coordinates are cells. Leave XFE6 and A1048577 for name binding."""
    cell = CELL_TOKEN.match(text, i)
    if not cell:
        return None
    if len(cell.group("row")) > MAX_ADDRESS_DIGITS:
        raise FormulaLimit("address")
    node = _cell_node(cell)
    if in_grid(node["col"], node["row"]):
        return node, cell.end()
    if node["abs_col"] or node["abs_row"]:
        # A dollar sign rules out a name. Only this operand is invalid.
        return {"op": "invalid_ref"}, cell.end()
    return None


def _scan_range_body(text: str, i: int) -> tuple[dict[str, Any], int] | None:
    cell = _scan_cell(text, i)
    if cell:
        start, j = cell
        if start["op"] == "ref" and j < len(text) and text[j] == ":":
            qualifier = _qualifier(text, j + 1)
            k = qualifier[2] if qualifier else j + 1
            cell2 = _scan_cell(text, k)
            if cell2 and cell2[0]["op"] == "ref":
                end, pos = cell2
                if qualifier:
                    _qualify_end(end, qualifier)
                return {"op": "range", "start": start, "end": end}, pos
        return cell
    cols = COL_RANGE.match(text, i)
    if cols and in_grid(col_to_index(cols.group(2))) and in_grid(col_to_index(cols.group(5))):
        return _axis_range(cols, "col"), cols.end()
    if rows := ROW_RANGE.match(text, i):
        return _axis_range(rows, "row"), rows.end()
    return None


def _axis_range(pair: re.Match[str], axis: str) -> dict[str, Any]:
    def point(anchor: str, coord: str) -> dict[str, Any]:
        if axis == "row":
            if len(coord) > MAX_ADDRESS_DIGITS or not in_grid(1, int(coord)):
                raise FormulaLimit("address")
            value = int(coord)
        else:
            value = col_to_index(coord)
        return {axis: value, f"abs_{axis}": bool(anchor)}

    start = point(*pair.group(1, 2))
    end = point(*pair.group(4, 5))
    if pair.group(3):
        qualifier = _qualifier(pair.string, pair.start(3))
        if qualifier is None or qualifier[2] != pair.end(3):
            raise FormulaSyntaxError("invalid axis qualifier")
        _qualify_end(end, qualifier)
    return {"op": "range", f"{axis}_only": True, "start": start, "end": end}


def _qualify_end(end: dict[str, Any], qualifier: tuple[str | None, str, int]) -> None:
    external, sheet, _ = qualifier
    if external and not sheet:
        raise FormulaSyntaxError("range end requires a sheet")
    end["sheet"] = sheet
    if external:
        end["external"] = external
