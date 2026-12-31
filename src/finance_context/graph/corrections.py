"""Check atomic expression corrections against the committed graph.

The common path only compares file identities. A replaced IR needs a comparison
once per revision, including on a fresh process answering a conditional HEAD.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

import pyarrow as pa
import pyarrow.parquet as pq

from finance_context.excel.a1 import format_addr
from finance_context.formulas.csr import canonical_sheets, parse_range_node, split_sheet_ref
from finance_context.formulas.engine import FormulaEngine
from finance_context.store.publication import FileSnapshot
from finance_context.store.read_view import open_inputs, read_path

# Preserve quoted sheets, external qualifiers, string literals, and operators.
# Only absolute markers on A1 coordinates are immaterial at a fixed cell.
_TOKEN = re.compile(
    r'''"(?:[^"]|"")*"|'(?:[^']|'')*'|\[[^\]]*\]|'''
    r"(?<![\w.$])(?P<cell>\$?[a-zA-Z]{1,3}\$?[1-9][0-9]*)(?![\w.!])"
)


def _fixed(text: str) -> str:
    return _TOKEN.sub(lambda m: m[0].replace("$", "") if m["cell"] else m[0], text)


@dataclass(frozen=True, slots=True)
class Correction:
    formula: str
    target: str
    template: str | None


def _direct(sheet: str, addr: str, before: str, after: str) -> Correction | None:
    # A single physical ref can be projected without running the compiler.
    # Ranges, names, dynamic expressions and external refs require a rebuild.
    engine = FormulaEngine()
    try:
        for text in (before, after):
            parsed = engine.parse(text, sheet=sheet, addr=addr)
            node = parsed.ast
            if not node or node["op"] != "ref" or "external" in node:
                return None
    except (RecursionError, OverflowError):
        return None
    target = f"{node.get('sheet') or sheet}!{format_addr(node['col'], node['row'])}"
    return Correction(after, target, parsed.template)


def reconcile_targets(edges: list[dict]) -> None:
    """Resolve the endpoint before indexing either direction of a revised table.

    The structural receipt pins each source, kind and range_ref, including
    multiplicity. For a single physical reference (even repeated), the
    committed address is definitive until a formula correction supersedes it.
    Multi-input expressions retain their supported per-edge corrections.
    """
    physical = {"ref", "cross_sheet"}
    references: dict[str, set[str]] = {}
    for edge in edges:
        if edge.get("kind") in physical and (ref := edge.get("range_ref")):
            references.setdefault(edge["source"], set()).add(ref)
    for edge in edges:
        ref = edge.get("range_ref")
        target = edge.get("target")
        if not ref or not target or ref == target or edge.get("kind") not in physical:
            continue
        if ":" in ref.rsplit("!", 1)[-1]:
            continue
        if len(references[edge["source"]]) == 1:
            edge["target"] = ref
        else:
            edge["range_ref"] = target


def _legacy_rows(part: FileSnapshot, columns: tuple[str, ...]):
    """Do not let projection silently skip a column or coerce a missing kind to ref."""
    with open_inputs(part), pq.ParquetFile(read_path(part.path)) as table:
        schema = table.schema_arrow
        for name in columns:
            dtype = pa.bool_() if name in {"unresolved", "truncated", "named"} else pa.string()
            if schema.get_field_index(name) < 0 or schema.field(name).type != dtype:
                raise ValueError("invalid legacy edge schema")
        for batch in table.iter_batches(columns=list(columns), use_threads=False):
            yield from zip(*(col.to_pylist() for col in batch.columns), strict=True)


@lru_cache(maxsize=8)
def _sheet_names(cells: FileSnapshot) -> dict[str, str]:
    with open_inputs(cells), pq.ParquetFile(read_path(cells.path)) as table:
        names = set()
        for batch in table.iter_batches(columns=["sheet"], use_threads=False):
            names.update(batch.column(0).unique().to_pylist())
    return canonical_sheets(names)


def _legacy_operands(
    doc: dict, operands: FileSnapshot, cells: FileSnapshot,
) -> dict[str, list[tuple[str, str]]]:
    """Validate every occurrence before graph.refs or physical deduplication."""
    columns = ("source", "kind", "target", "unresolved", "truncated", "named")
    rows: dict[str, list] = {}
    for source, kind, target, unresolved, truncated, named in _legacy_rows(operands, columns):
        rows.setdefault(source, []).append((kind, target, unresolved, truncated, named))

    engine = FormulaEngine()
    checked = {}
    for link in doc["links"]:
        source = link["cell"]
        sheet, addr = source.rsplit("!", 1)
        parsed = engine.parse(link["formula"], sheet=sheet, addr=addr)
        if source in checked or parsed.unparsed:
            raise ValueError("unverified legacy formula")
        # Compilation resolves a sheet alias only when its spelling is
        # unambiguous. Never infer the sheet from the disputed edge itself.
        for edge in parsed.edges:
            if edge.target and not edge.unresolved and edge.kind in {"range", "cross_sheet"}:
                name, body = split_sheet_ref(edge.target)
                canonical = _sheet_names(cells).get(name.casefold(), name)
                edge.target = f"{canonical}!{body}"
        expected = [
            (e.kind, e.target, e.unresolved, e.truncated, e.named) for e in parsed.edges
        ]
        if rows.pop(source, []) != expected:
            raise ValueError("inconsistent legacy operands")
        refs = list(dict.fromkeys(e.target for e in parsed.edges if e.target))
        if refs != link["refs"]:
            raise ValueError("inconsistent legacy references")
        checked[source] = list(dict.fromkeys((e.kind, e.target) for e in parsed.edges if e.target))
    if rows:
        raise ValueError("operand without a formula")
    return checked


def _covers_source(refs: list, physical: dict) -> bool:
    # The writer may store a single range node or expand all its members.
    # In the latter case the first overlapping range owns the shared rows.
    covered = set()
    for kind, ref in refs:
        key = kind, ref
        if kind != "range" or key in physical:
            if physical.get(key) != ref:
                return False
            covered.add(key)
            continue
        bounds = parse_range_node(ref)
        if not bounds or (bounds.c2 - bounds.c1 + 1) * (bounds.r2 - bounds.r1 + 1) > len(physical):
            return False
        for col in range(bounds.c1, bounds.c2 + 1):
            for row in range(bounds.r1, bounds.r2 + 1):
                member = kind, f"{bounds.sheet}!{format_addr(col, row)}"
                if member not in covered and physical.get(member) != ref:
                    return False
                covered.add(member)
    return len(covered) == len(physical)


@lru_cache(maxsize=8)
def legacy_edges_match(
    edges: FileSnapshot, graph: FileSnapshot, operands: FileSnapshot, cells: FileSnapshot,
) -> bool:
    """Verify the old upload's physical projection, including direction and coverage."""
    doc = json.loads(graph.read_bytes())
    expected = _legacy_operands(doc, operands, cells)
    kinds = Counter()
    physical: dict[str, dict] = {}
    for source, target, kind, ref in _legacy_rows(edges, ("source", "target", "kind", "range_ref")):
        targets = physical.setdefault(source, {})
        if (kind, target) in targets:
            return False
        targets[kind, target] = ref
        kinds[kind] += 1
    if kinds.total() != doc["edges"] or dict(kinds) != doc["kinds"]:
        return False
    for source, refs in expected.items():
        if not _covers_source(refs, physical.pop(source, {})):
            return False
    return not physical


@lru_cache(maxsize=8)
def formula_changes(cells: FileSnapshot, graph: FileSnapshot) -> dict[str, Correction | None]:
    links = json.loads(graph.read_bytes())["links"]
    formulas = {link["cell"]: link["formula"] for link in links if link.get("formula")}
    changes: dict[str, Correction | None] = {}
    with open_inputs(cells), pq.ParquetFile(read_path(cells.path)) as table:
        columns = ["sheet", "addr", "formula_raw"]
        for batch in table.iter_batches(columns=columns, use_threads=False):
            for sheet, addr, text in zip(*[c.to_pylist() for c in batch.columns], strict=True):
                if not text:
                    continue
                key = f"{sheet}!{addr}"
                old = formulas.pop(key, None)
                if not old:
                    raise ValueError("formula absent from graph")
                if old != text and _fixed(old) != _fixed(text):
                    changes[key] = _direct(sheet, addr, old, text)
    if formulas or any(FileSnapshot.capture(s.path) != s for s in (cells, graph)):
        raise ValueError("inconsistent formula inputs")
    return changes
