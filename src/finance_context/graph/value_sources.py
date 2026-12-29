import logging
import re
from collections.abc import Iterable, Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path

from finance_context.excel.a1 import format_addr
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.identifiers import identifier_key, unique_aliases
from finance_context.store.fs import cache_columns

_LOGGER = logging.getLogger("finance_context.pipeline")


def _ref(node: dict, sheet: str, names: dict[str, str]) -> str | None:
    if node['op'] != 'ref' or node.get('external'):
        return None
    name = node.get("sheet") or sheet
    resolved = names.get(identifier_key(name), name)
    return f"{resolved}!{format_addr(node['col'], node['row'])}"


def _copy_ref(node: dict, sheet: str, names: dict[str, str]) -> str | None:
    if node["op"] == "unary" and node["kind"] == "+":
        node = node["expr"]
    return _ref(node, sheet, names)


# Старые публикации не хранят тип. Строки, похожие на ошибки, не доказывают копию.
_EXCEL_ERROR_CACHE = {
    "#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A",
    "#GETTING_DATA", "#GETTING_DATA!", "#SPILL!", "#CALC!", "#FIELD!", "#BLOCKED!",
    "#UNKNOWN!", "#CONNECT!", "#BUSY!", "#PYTHON!",
}


def _cached_values(
    rows: Iterable[dict], wanted: set[str],
) -> tuple[dict[str, str], set[str], dict[str, str]]:
    found = {}
    sheets = set()
    types = {}
    for row in rows:
        sheets.add(row["sheet"])
        value = row.get("cached_value")
        cell = f"{row['sheet']}!{row['addr']}"
        if cell in wanted and isinstance(value, str):
            found[cell] = value
            kind = row.get("cache_type")
            if kind:
                types[cell] = "str" if kind in {"inlineStr", "s"} else kind
    return found, sheets, types


def _is_condition_text(value: str) -> bool:
    # У старых публикаций тип не известен, условие доказываем только по словам.
    return value.isalpha() and value.casefold() not in {
        "true", "false", "inf", "infinity", "nan", "snan",
    }


def _is_error_cache(value: str) -> bool:
    return value.strip().upper() in _EXCEL_ERROR_CACHE


_NUMERIC_CACHE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def matching_numeric_caches(left: str, right: str) -> bool:
    """Equal finite decimal caches, without display conversion or tolerance."""
    if not (_NUMERIC_CACHE.fullmatch(left) and _NUMERIC_CACHE.fullmatch(right)):
        return False
    try:
        return Decimal(left) == Decimal(right)
    except InvalidOperation:
        return False


def populated_caches_agree(result: str, source: str) -> bool:
    """Both caches are present, not Excel errors, and equal as numbers or text."""
    if not result or not source or _is_error_cache(result) or _is_error_cache(source):
        return False
    return result == source or matching_numeric_caches(result, source)


def _cache_conflicts(result: str, source: str) -> bool:
    if _is_error_cache(source) or _is_error_cache(result):
        return True
    # A missing cache is not contrary evidence for the graph. But two
    # populated caches must agree, including across the text/number boundary.
    return bool(
        result and source and result != source and not matching_numeric_caches(result, source)
    )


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
        fields = cache_columns(path, ["sheet", "addr", "cached_value"])
        for batch in pq.ParquetFile(path).iter_batches(columns=fields):
            yield from batch.to_pylist()


def value_sources(
    book: Path,
    formulas: Iterable[tuple[str, str, list[str]]],
    cells: Iterable[dict] | None = None,
    *,
    include_self: bool = False,
) -> dict[str, str]:
    """Prove a single-cell copy from the formula shape and saved condition operands.

    A self-reference is not a published source. ``include_self`` keeps it for
    inheritance, which must not treat that cell as an independent chain end.
    An unselected ``IF`` branch is not a cycle: only the proved branch is returned.
    """
    engine = FormulaEngine()
    direct = {}
    conditional = {}
    wanted = set()
    for cell, formula, refs in formulas:
        if not refs or (
            len(refs) != 1 and not formula.lstrip('=+ (\t\r\n').upper().startswith('IF')
        ):
            continue
        sheet, addr = cell.rsplit('!', 1)
        ast = engine.parse(formula, sheet=sheet, addr=addr).ast
        if ast is None:
            continue
        # Имена берём из уже разрешённых рёбер, в том числе при повторной проверке копии.
        names = unique_aliases(ref.rpartition("!")[0] for ref in refs)
        target = _copy_ref(ast, sheet, names)
        if target in refs:
            direct[cell] = target
            wanted.update((cell, target))
            continue
        while ast['op'] == 'unary' and ast['kind'] == '+':
            ast = ast['expr']
        if ast['op'] != 'func' or ast['name'].upper() != 'IF' or len(ast['args']) != 3:
            continue
        condition, yes, no = ast['args']
        if condition['op'] != 'bin' or condition['kind'] != '=':
            continue
        left = _ref(condition['left'], sheet, names)
        right = _ref(condition['right'], sheet, names)
        if left not in refs or right not in refs:
            _LOGGER.info("copy_source_skip reason=unresolved_condition")
            continue
        targets = (_copy_ref(yes, sheet, names), _copy_ref(no, sheet, names))
        choices = tuple(target if target in refs else None for target in targets)
        if any(choices):
            conditional[cell] = (left, right, choices)
            wanted.update((cell, left, right))
            wanted.update(target for target in choices if target is not None)
    if not wanted:
        return direct
    rows = cells if cells is not None else _cache_rows(book)
    cached, sheets, types = _cached_values(rows, wanted)
    for cell, (left, right, (yes, no)) in conditional.items():
        a, b = cached.get(left, ""), cached.get(right, "")
        result = cached.get(cell, "")
        if any(types.get(ref) == "e" for ref in (left, right, cell)):
            logging.getLogger("finance_context.pipeline").info("source_skip reason=error_cache")
            continue
        if any(_is_error_cache(value) for value in (result, a, b)):
            continue
        if yes is not None and yes == no:
            target = yes
        else:
            if not (_is_condition_text(a) and _is_condition_text(b)):
                continue
            equal = _condition_equals(a, b)
            if equal is None:
                continue
            target = yes if equal else no
        if target is not None:
            direct[cell] = target
        else:
            _LOGGER.info("copy_source_skip reason=unresolved_choice")
    # Пропуск кэша допустим для структурной копии. Но если само имя листа
    # не подтверждено в IR, то ссылка может быть ошибочной или неоднозначной.
    proven = {}
    for cell, target in direct.items():
        if target.rpartition("!")[0] not in sheets:
            _LOGGER.info("copy_source_skip reason=unconfirmed_sheet")
            continue
        kind, origin = types.get(cell), types.get(target)
        if "e" in (kind, origin) or (kind and origin and kind != origin):
            logging.getLogger("finance_context.pipeline").info("source_skip reason=cache_type")
            continue
        result, source = cached.get(cell, ""), cached.get(target, "")
        if kind == origin == "str" and result != source:
            logging.getLogger("finance_context.pipeline").info("source_skip reason=cache_text")
            continue
        if _cache_conflicts(result, source):
            _LOGGER.info("copy_source_skip reason=conflicting_caches")
            continue
        proven[cell] = target
    if include_self:
        return proven
    return {cell: target for cell, target in proven.items() if target != cell}
