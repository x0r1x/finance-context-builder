import re
from collections.abc import Iterable, Iterator
from pathlib import Path

from finance_context.excel.a1 import format_addr
from finance_context.formulas.engine import FormulaEngine


def _ref(node: dict, sheet: str) -> str | None:
    if node['op'] != 'ref' or node.get('external'):
        return None
    return f"{node.get('sheet') or sheet}!{format_addr(node['col'], node['row'])}"


def _copy_ref(node: dict, sheet: str) -> str | None:
    if node["op"] == "unary" and node["kind"] == "+":
        node = node["expr"]
    return _ref(node, sheet)


def _cached_text(rows: Iterable[dict], wanted: set[str]) -> dict[str, str]:
    # IR stores the cache as text and does not distinguish numbers from text
    # that looks numeric. Restrict equality to unambiguous alphabetic labels.
    found = {}
    for row in rows:
        value = row.get('cached_value')
        if not isinstance(value, str) or not value.isalpha():
            continue
        if value.casefold() in {'true', 'false', 'inf', 'infinity', 'nan', 'snan'}:
            continue
        cell = f"{row['sheet']}!{row['addr']}"
        if cell in wanted:
            found[cell] = value
    return found


_SIMPLE_TEXT = (re.compile(r"[A-Za-z]+"), re.compile(r"[А-Яа-яЁё]+"))


def _condition_equals(left: str, right: str) -> bool | None:
    if left == right:
        return True
    # Excel collation is not Unicode casefold (e.g. a ligature can compare
    # equal to two letters). Without proof of the branch, omit the source.
    if any(pattern.fullmatch(left) and pattern.fullmatch(right) for pattern in _SIMPLE_TEXT):
        return left.casefold() == right.casefold()
    return None


def _cache_rows(book: Path) -> Iterator[dict]:
    import pyarrow.parquet as pq

    path = book / 'ir' / 'cells.parquet'
    if path.is_file():
        for batch in pq.ParquetFile(path).iter_batches(columns=['sheet', 'addr', 'cached_value']):
            yield from batch.to_pylist()


def value_sources(
    book: Path, formulas: Iterable[tuple[str, str, list[str]]], cells: Iterable[dict] | None = None
) -> dict[str, str]:
    """Prove a single-cell copy from the formula shape and saved condition operands."""
    engine = FormulaEngine()
    direct = {}
    conditional = {}
    wanted = set()
    for cell, formula, refs in formulas:
        if not refs or (len(refs) != 1 and not formula.lstrip('= ').upper().startswith('IF')):
            continue
        sheet, addr = cell.rsplit('!', 1)
        ast = engine.parse(formula, sheet=sheet, addr=addr).ast
        if ast is None:
            continue
        if (target := _copy_ref(ast, sheet)) in refs and target != cell:
            direct[cell] = target
            continue
        if ast['op'] != 'func' or ast['name'].upper() != 'IF' or len(ast['args']) != 3:
            continue
        condition, yes, no = ast['args']
        if condition['op'] != 'bin' or condition['kind'] != '=':
            continue
        left = _ref(condition['left'], sheet)
        right = _ref(condition['right'], sheet)
        if left is None or right is None:
            continue
        targets = (_copy_ref(yes, sheet), _copy_ref(no, sheet))
        choices = tuple(target if target in refs and target != cell else None for target in targets)
        if choices[0] is not None and choices[0] == choices[1]:
            direct[cell] = choices[0]
            continue
        if any(choices):
            conditional[cell] = (left, right, choices)
            wanted.update((left, right))
    if not wanted:
        return direct
    cached = _cached_text(cells if cells is not None else _cache_rows(book), wanted)
    for cell, (left, right, (yes, no)) in conditional.items():
        if left not in cached or right not in cached:
            continue
        equal = _condition_equals(cached[left], cached[right])
        if equal is None:
            continue
        target = yes if equal else no
        if target is not None:
            direct[cell] = target
    return direct
