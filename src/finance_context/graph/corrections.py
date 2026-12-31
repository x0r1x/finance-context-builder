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

import pyarrow.parquet as pq

from finance_context.excel.a1 import format_addr, parse_addr
from finance_context.formulas.csr import parse_range_node
from finance_context.formulas.edge_file import iter_formula_edges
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


def _matches_target(target: str, ref: str, kind: str) -> bool:
    if target == ref:
        return True
    # Expanded range members must agree with the actual bounds, even
    # when the retained range_ref still agrees with the graph.
    bounds = parse_range_node(ref) if kind == "range" else None
    if not bounds:
        return False
    sheet, addr = target.rsplit("!", 1)
    col, row = parse_addr(addr)
    return (
        sheet == bounds.sheet and bounds.c1 <= col <= bounds.c2
        and bounds.r1 <= row <= bounds.r2
    )


@lru_cache(maxsize=8)
def legacy_edges_match(
    edges: FileSnapshot, graph: FileSnapshot, operands: FileSnapshot,
) -> bool:
    """Check the physical rows behind a pre-marker graph's formula references."""
    doc = json.loads(graph.read_bytes())
    refs = {link["cell"]: set(link["refs"]) for link in doc["links"]}
    # links.refs loses the role of each operand. The compiler's pre-expansion
    # table preserves it, even when a range and a direct ref share a source.
    with open_inputs(operands):
        expected = {
            (edge.source, edge.kind, edge.target)
            for edge in iter_formula_edges(read_path(operands.path)) if edge.target
        }
    if {(s, ref) for s, _, ref in expected} != {
        (source, ref) for source, targets in refs.items() for ref in targets
    }:
        return False
    covered = set()
    kinds = Counter()
    seen = set()
    with open_inputs(edges), pq.ParquetFile(read_path(edges.path)) as table:
        if table.metadata.num_rows != doc["edges"]:
            return False
        columns = ["source", "target", "kind", "range_ref"]
        for batch in table.iter_batches(columns=columns, use_threads=False):
            values = [c.to_pylist() for c in batch.columns]
            for source, target, kind, ref in zip(*values, strict=True):
                key = source, target, kind
                if (
                    key in seen or (source, kind, ref) not in expected
                    or not _matches_target(target, ref, kind)
                ):
                    return False
                seen.add(key)
                covered.add((source, kind, ref))
                kinds[kind] += 1
    # Expansion deduplicates (source, target, kind). A contained range
    # may own no rows, but each of its members must already be accounted
    # for by a range from this same source, never by a direct reference.
    for source, kind, ref in expected - covered:
        bounds = parse_range_node(ref) if kind == "range" else None
        if not bounds:
            return False
        for col in range(bounds.c1, bounds.c2 + 1):
            for row in range(bounds.r1, bounds.r2 + 1):
                target = f"{bounds.sheet}!{format_addr(col, row)}"
                if (source, target, kind) not in seen:
                    return False
    return dict(kinds) == doc["kinds"]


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
