"""Projection contracts for the fully specified, finite A1 graphs in the fixtures."""

import json
import zlib
from collections import Counter, defaultdict, deque
from decimal import Decimal

from tests.context.cell_document import markdown_tables
from tests.context.cell_oracle import column


def node_id(key):
    return "!".join(key)


def check_ast(book, key, cell):
    encoded = cell["ast_json"]
    try:
        if isinstance(encoded, bytes):
            encoded = zlib.decompress(encoded)
        tree = json.loads(encoded, parse_float=Decimal) if encoded is not None else None
    except (ValueError, zlib.error) as exc:
        raise AssertionError(("IR AST", key, encoded)) from exc
    book.compare("IR AST", key, book.truth.formulas.get(key), tree)
    book.compare("IR unparsed", key, False, cell["unparsed"])


def edge_fields(edge, points):
    source, target = points[edge.source], points[edge.target]
    lag = int(target.year) - int(source.year)
    offset = column(target.addr.removesuffix(str(target.row))) - column(
        source.addr.removesuffix(str(source.row))
    )
    return node_id(edge.source), node_id(edge.target), edge.kind, str(lag or "same"), offset


def physical_edges(truth):
    # IR edges keep every operand. Expanded cell edges retain the first anchor per pair.
    distinct = {}
    for e in truth.inputs:
        distinct.setdefault((e.source, e.target, e.kind), e)
    return list(distinct.values())


def check_edges(book, points, edges):
    raw = defaultdict(list)
    for edge in book.truth.inputs:
        raw[node_id(edge.source)].append((node_id(edge.target), edge.kind))
    observed = defaultdict(list)
    for e in book.ir_edges:
        observed[e["source"]].append((e["target"], e["kind"]))
        assert not (e["unresolved"] or e["truncated"] or e["named"]), ("IR edge", e)
    for source in raw.keys() | observed.keys():
        book.compare("IR operands", source.rsplit("!", 1), raw[source], observed[source])

    for layer, rows in (("IR cell_edges", book.cell_edges), ("graph edges", book.graph_edges)):
        expected, actual = Counter(), Counter()
        for e in edges:
            s, t, kind, lag, offset = edge_fields(e, points)
            if rows is book.cell_edges:
                lag = offset = None
            expected[s, t, kind, lag, offset, t, e.abs_col, e.abs_row] += 1
        for row in rows:
            assert not any(
                row.get(k)
                for k in (
                    "unresolved",
                    "truncated",
                    "dangling",
                    "named",
                    "status",
                    "reason",
                    "dangling_reason",
                    "evidence",
                    "abs_col_end",
                    "abs_row_end",
                )
            ), (layer, row)
            actual[
                tuple(
                    row[k]
                    for k in (
                        "source",
                        "target",
                        "kind",
                        "period_lag",
                        "col_offset",
                        "range_ref",
                        "abs_col",
                        "abs_row",
                    )
                )
            ] += 1
        if expected != actual:
            key = next(iter((expected - actual) or (actual - expected)))[0]
            book.compare(layer, key.rsplit("!", 1), expected - actual, actual - expected)


def check_links(book, links, edges):
    refs = defaultdict(list)
    for e in edges:
        refs[e.source].append(node_id(e.target))
    expected = []
    for key, expr in book.truth.formulas.items():
        link = links[node_id(key)]
        book.compare("graph refs", key, refs[key], link["refs"])
        copy = expr["op"] == "ref" or (
            expr["op"] == "unary" and expr["kind"] == "+" and expr["expr"]["op"] == "ref"
        )
        source = refs[key][0] if copy else None
        book.compare("graph value source", key, source, link.get("value_source_cell"))
        expected.append(
            (
                node_id(key),
                link["row_key"],
                link["period_id"],
                link["formula_class"],
                book.source[key].formula,
                ", ".join(refs[key]),
                source or "",
            )
        )
    sections = markdown_tables(book.graph_markdown)
    assert set(k for k, v in sections.items() if v) == {"Links"}, "graph.md sections"
    (table,) = sections["Links"]
    assert table[0] == ("Cell", "Row", "Period", "Class", "Formula", "Refs", "Value source cell")
    actual, wanted = Counter(table[1:]), Counter(expected)
    if actual != wanted:
        cell = next(iter((wanted - actual) or (actual - wanted)))[0]
        book.compare("graph.md links", cell.rsplit("!", 1), wanted - actual, actual - wanted)


def walk(edges, key, direction, limit):
    """Shortest depths are unique. A second path to a visited cell still owns its edge."""
    reverse = direction == "dependents"
    levels, reached = {key: 0}, []
    queue = deque([key])
    while queue:
        current = queue.popleft()
        if levels[current] == limit:
            continue
        for e in edges:
            start, end = (e.target, e.source) if reverse else (e.source, e.target)
            if current != start:
                continue
            reached.append(e)
            if end not in levels:
                levels[end] = levels[current] + 1
                queue.append(end)
    return levels, reached


def check_trace(book, request, points, edges):
    key, direction, depth = request
    doc = book.walks[request]
    layer = f"HTTP Trace {direction}/{depth}"
    book.compare(
        layer,
        key,
        (node_id(key), direction, depth),
        (doc["origin"], doc["direction"], doc["depth"]),
    )
    levels, reached = walk(edges, *request)
    expected_nodes = []
    for target, level in levels.items():
        src = book.source[target]
        expected_nodes.append(
            (
                node_id(target),
                book.index[target]["row_key"],
                points[target].year,
                "calculated" if src.formula else "input",
                src.value,
                src.formula,
                level,
            )
        )
    nodes = []
    for node in doc["nodes"]:
        target = node["sheet"], node["addr"]
        book.compare(layer + " node", key, node_id(target), node["node_id"])
        book.check_template(layer, target, node["formula_template"])
        nodes.append(
            tuple(
                node[f]
                for f in (
                    "node_id",
                    "row_key",
                    "period_id",
                    "node_type",
                    "cached_value",
                    "formula",
                    "depth",
                )
            )
        )
    book.compare(layer + " nodes", key, Counter(expected_nodes), Counter(nodes))
    wanted = [edge_fields(e, points) for e in reached]
    actual = [
        tuple(e[f] for f in ("source", "target", "kind", "period_lag", "col_offset"))
        for e in doc["edges"]
    ]
    book.compare(layer + " edges", key, Counter(wanted), Counter(actual))
    if depth == 1:
        book.compare(layer + " snapshot", key, doc["nodes"], book.traces[key])
        return
    text = book.trace_markdown[request]
    for name, value in (
        ("Origin", node_id(key)),
        ("Direction", direction),
        ("Stopped", doc["stopped"]),
    ):
        assert text.splitlines().count(f"- {name}: `{value}`") == 1, (layer, key, name)
    assert text.splitlines().count(f"- Depth: {depth}") == 1, (layer, key)
    sections = markdown_tables(text)
    assert sections.keys() == {"Nodes", "Edges"}, (layer, key)
    for title, header, rows in (
        ("Nodes", ("Node", "Row", "Period", "Type", "Value", "Formula", "Depth"), expected_nodes),
        ("Edges", ("Source", "Target", "Kind", "Period lag"), [e[:4] for e in wanted]),
    ):
        (table,) = sections[title]
        assert table[0] == header, (layer, key, title)
        expected = Counter(tuple("" if x is None else str(x) for x in row) for row in rows)
        book.compare(layer + ".md " + title, key, expected, Counter(table[1:]))


def check_paths(book):
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    edges = physical_edges(book.truth)
    check_edges(book, points, edges)
    links = {link["cell"]: link for link in book.links}
    check_links(book, links, edges)
    walks = set(book.truth.walks())
    assert book.walks.keys() == walks, ("Trace requests", walks ^ book.walks.keys())
    assert book.trace_markdown.keys() == {w for w in walks if w[2] == 3}, "Trace.md requests"
    for request in sorted(walks):
        check_trace(book, request, points, edges)


def check_precedents(book, items, depth, owners):
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    edges = physical_edges(book.truth)
    links = {link["cell"]: link for link in book.links}
    for item in items:
        key = item["source"]["sheet"], item["source"]["cell"]
        formula = item["formula"]
        layer = f"Observations/{depth}"
        link = links.get(node_id(key), {})
        book.compare(layer + " class", key, link.get("formula_class"), formula["class"])
        levels, _ = walk(edges, key, "precedents", depth)
        expected = Counter()
        for target, level in levels.items():
            if level:
                p = points[target]
                expected[owners[p.axis, p.row], p.year, p.addr, p.value, level, p.label] += 1
        actual = Counter(
            tuple(
                node[f]
                for f in (
                    "row_key",
                    "period_id",
                    "cell",
                    "value",
                    "depth",
                    "label",
                )
            )
            for node in formula["precedents"]
        )
        book.compare(layer + " total", key, expected.total(), formula["precedents_total"])
        book.compare(layer + " inputs", key, expected, actual)
