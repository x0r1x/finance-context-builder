"""Per-formula budgets. No dependence on the process-wide recursion setting."""

from math import isfinite
from typing import Any

# Bound the scanner's allocations even for a single token. Allow space for
# expanded shared formulas and OOXML prefixes beyond Excel's 8192 characters.
MAX_CHARS = 32_768
MAX_NODES = 8192
# Groups and calls use up to six parser frames each. Binary operators use
# an explicit stack. Leave headroom above 512 operations for the enclosing
# expression, and below Python's default stack for layout and JSON readers.
MAX_NESTING = 128
MAX_DEPTH = 768


class FormulaLimit(ValueError):
    """The argument is a stable local diagnostic code, never workbook text."""


def too_long(formula: str) -> bool:
    return len(formula) - int(formula.startswith("=")) > MAX_CHARS


def check_ast(root: dict[str, Any]) -> None:
    """Count JSON containers, including argument lists, array rows and range points."""
    pending = [(root, 1)]
    discovered = 1
    while pending:
        node, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise FormulaLimit("ast_depth")
        if isinstance(node, dict):
            if node.get("op") == "num" and not isfinite(node["value"]):
                raise FormulaLimit("numeric_overflow")
            children = node.values()
        else:
            children = node
        for child in children:
            if isinstance(child, (dict, list)):
                discovered += 1
                if discovered > MAX_NODES:
                    raise FormulaLimit("ast_nodes")
                pending.append((child, depth + 1))
