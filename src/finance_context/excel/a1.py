from __future__ import annotations

import re

_MAX_COL = 16_384  # XFD
_MAX_ROW = 1_048_576

# Longer digit sequences cannot denote an Excel row or even fit a defined name.
MAX_ADDRESS_DIGITS = 255
# Backslash is a name character, even before an apparent A1 address.
# Keep name boundaries identical for whole axes and individual coordinates.
NAME_TOKEN = re.compile(r"(?:[^\W\d]|\\)[\w.\\]*")
_START = r"(?<![\w.\\])"
_END = r"(?![\w.\\(\[])"
_SHEET = re.compile(_START + r"[\w.]+!")
# Match the whole pair for both the scanner and shared-formula shifts. The
# qualifier on a second axis (E:Ops!G) must move with neither coordinate.
_AXIS_QUALIFIER = r"""((?:'(?:[^']|'')*'|""|(?:\[[^\]]+\])?[\w.]+)!)?"""
COL_RANGE = re.compile(
    _START + r"(\$?)([A-Za-z]{1,3}):" + _AXIS_QUALIFIER + r"(\$?)([A-Za-z]{1,3})(?![\w.\\(!\[])"
)
ROW_RANGE = re.compile(
    _START + r"(\$?)([0-9]+):" + _AXIS_QUALIFIER + r"(\$?)([0-9]+)(?![\w.\\!])"
)
# A deleted endpoint leaves a bare row or column on the other side.
# Recognize the pair before the row becomes a number or the column a name.
# A following $ starts an anchored row, so leave the whole cell for CELL_TOKEN.
_AXIS_POINT = r"\$?(?:[0-9]+|[A-Za-z]{1,3})"
DELETED_AXIS_RANGE = re.compile(
    _START + _AXIS_QUALIFIER
    + rf"(?:{_AXIS_POINT}\s*:\s*{_AXIS_QUALIFIER}#REF!"
    + rf"|#REF!\s*:\s*{_AXIS_QUALIFIER}{_AXIS_POINT}(?![\w.\\(!\[$]))"
)

CELL_ADDRESS = re.compile(r"\$?([A-Za-z]+)\$?([0-9]+)")
# A cell in formula text is not part of a longer token: not after a word character or
# a dot (`Rate_A1`, `1E5`, `_xlfn.LOG10`), not before one or `(` / `[` (`LOG10(`,
# `DEC2HEX`, `Table1[`).
# Use the same token in the scanner and shifter. Unicode IGNORECASE also
# accepts non-column letters in names (for example İ6), but the surrounding
# word boundaries must remain Unicode-aware.
CELL_TOKEN = re.compile(
    _START + r"(?P<abscol>\$)?(?P<col>[A-Za-z]{1,3})(?P<absrow>\$)?(?P<row>[0-9]+)" + _END
)


def col_to_index(col: str) -> int:
    n = 0
    for ch in col.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def in_grid(col: int, row: int = 1) -> bool:
    """Inside an Excel 2007+ sheet, A1 to XFD1048576. `Rate1` and `XFE1` are names."""
    return 1 <= col <= _MAX_COL and 1 <= row <= _MAX_ROW


# A sheet repeats a handful of columns on every row. The alphabet walk is not.
_COL_LETTERS: dict[int, str] = {}


def index_to_col(n: int) -> str:
    n = max(n, 1)
    found = _COL_LETTERS.get(n)
    if found is not None:
        return found
    chars: list[str] = []
    value = n
    while value:
        value, rem = divmod(value - 1, 26)
        chars.append(chr(65 + rem))
    found = "".join(reversed(chars))
    _COL_LETTERS[n] = found
    return found


def parse_addr(addr: str) -> tuple[int, int]:
    match = CELL_ADDRESS.fullmatch(addr)
    if match is None:
        raise ValueError(addr)
    return col_to_index(match.group(1)), int(match.group(2))


def format_addr(col: int, row: int) -> str:
    return f"{index_to_col(col)}{row}"


def value_coord(
    value_col: int | None,
    period_row: int | None,
    period_col: int,
    line_row: int,
) -> tuple[int, int]:
    """Column and row of one period's value.

    A transposed line reads ``(value_col, period_row)``. A horizontal line
    reads ``(period_col, line_row)``.
    """
    if value_col and period_row:
        return int(value_col), int(period_row)
    return int(period_col), int(line_row)


def is_derived_addr(addr: str, col: int, row: int) -> bool:
    """True when ``addr`` is exactly ``format_addr(col, row)``."""
    letters = index_to_col(col)
    width = len(letters)
    if len(addr) <= width or not addr.startswith(letters):
        return False
    tail = addr[width:]
    if not tail.isascii() or not tail.isdigit() or (len(tail) > 1 and tail[0] == "0"):
        return False
    return int(tail) == row


def shift_formula(formula: str, from_col: int, from_row: int, to_col: int, to_row: int) -> str:
    dc = to_col - from_col
    dr = to_row - from_row
    if dc == 0 and dr == 0:
        return formula
    out: list[str] = []
    i = 0
    in_quote = False
    while i < len(formula):
        ch = formula[i]
        if ch == '"':
            in_quote = not in_quote
            out.append(ch)
            i += 1
            continue
        if in_quote:
            out.append(ch)
            i += 1
            continue
        if ch in "['":
            # A table column or book index (`Table1[Q1]`, `[1]`) and a quoted sheet name
            # (`'Q1 2025'!`) are copied as is; only the cell after them moves.
            end = _segment_end(formula, i)
            out.append(formula[i:end])
            i = end
            continue
        # Consume the qualifier separately: Q1 in Q1!A:A is a sheet,
        # even though it would also be a valid cell address.
        if sheet := _SHEET.match(formula, i):
            out.append(sheet.group())
            i = sheet.end()
            continue
        if cols := COL_RANGE.match(formula, i):
            first, last = (col_to_index(c) for c in cols.group(2, 5))
            if in_grid(first) and in_grid(last):
                start = _shift_col(cols.group(1), first, dc)
                end = _shift_col(cols.group(4), last, dc)
                out.append(start + ":" + (cols.group(3) or "") + end)
            else:
                out.append(cols.group())  # Pair of names, not grid columns.
            i = cols.end()
            continue
        rows = ROW_RANGE.match(formula, i) if ch == "$" or ch.isdigit() else None
        if rows:
            start = _shift_row(*rows.group(1, 2), dr)
            end = _shift_row(*rows.group(4, 5), dr)
            out.append(start + ":" + (rows.group(3) or "") + end)
            i = rows.end()
            continue
        match = CELL_TOKEN.match(formula, i)
        if match is None:
            out.append(ch)
            i += 1
            continue
        col = col_to_index(match.group("col"))
        digits = match.group("row")
        if len(digits) > MAX_ADDRESS_DIGITS:
            # Preserve the bad token for the cell-level diagnostic in compile.
            out.append(match.group(0))
            i = match.end()
            continue
        row = int(digits)
        if not in_grid(col, row):
            out.append(match.group(0))
            i = match.end()
            continue
        if not match.group("abscol"):
            col += dc
        if not match.group("absrow"):
            row += dr
        abscol = "$" if match.group("abscol") else ""
        absrow = "$" if match.group("absrow") else ""
        # In particular, never turn XFD6 into a defined name XFE6.
        out.append(f"{abscol}{index_to_col(col)}{absrow}{row}" if in_grid(col, row) else "#REF!")
        i = match.end()
    return "".join(out)


def _shift_col(anchor: str, col: int, dc: int) -> str:
    if not anchor:
        col += dc
    return anchor + index_to_col(col) if in_grid(col) else "#REF!"


def _shift_row(anchor: str, digits: str, dr: int) -> str:
    if anchor or len(digits) > MAX_ADDRESS_DIGITS:
        return anchor + digits
    row = int(digits)
    if not in_grid(1, row):
        return digits
    return str(row + dr) if in_grid(1, row + dr) else "#REF!"


def _segment_end(formula: str, i: int) -> int:
    """End of the `[...]` or `'...'` segment at `i`. `''` inside quotes is one quote."""
    if formula[i] == "[":
        close = formula.find("]", i + 1)
        return len(formula) if close < 0 else close + 1
    j = i + 1
    while j < len(formula):
        if formula[j] == "'":
            if formula[j + 1 : j + 2] == "'":
                j += 2
                continue
            return j + 1
        j += 1
    return len(formula)
