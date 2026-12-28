"""Per-formula budgets. No dependence on the process-wide recursion setting."""

from itertools import chain
from math import isfinite
from typing import Any

# Bound the scanner's allocations even for a single token. Allow space for
# expanded shared formulas and OOXML prefixes beyond Excel's 8192 characters.
MAX_CHARS = 32_768
MAX_NODES = 8192
# Each nested call/group takes several recursive-descent frames. Flat operator
# chains are parsed iteratively, but their trees also reach recursive layout
# consumers, template rendering and the JSON encoder/decoder.
MAX_NESTING = 64
MAX_DEPTH = 512


class FormulaLimit(ValueError):
    """The argument is a stable local diagnostic code, never workbook text."""


def check_ast(root: dict[str, Any]) -> None:
    """Check the whole tree iteratively before any recursive walk or edge emission."""
    pending = [(root, 1)]
    discovered = 1
    while pending:
        node, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise FormulaLimit("ast_depth")
        op = node["op"]
        if op == "bin":
            children = (node["right"], node["left"])
        elif op in {"unary", "percent"}:
            children = (node["expr"],)
        elif op == "func":
            children = node["args"]
        elif op == "array":
            children = chain.from_iterable(node["rows"])
        elif op == "num" and not isfinite(node["value"]):
            raise FormulaLimit("numeric_overflow")
        else:
            continue
        for child in children:
            discovered += 1
            if discovered > MAX_NODES:
                raise FormulaLimit("ast_nodes")
            pending.append((child, depth + 1))
