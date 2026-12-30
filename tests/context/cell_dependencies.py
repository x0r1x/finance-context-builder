"""Projection contracts for the fully specified, finite A1 graphs in the fixtures."""

import json
import re
import zlib
from collections import Counter, defaultdict, deque
from decimal import Decimal

from tests.context.cell_document import markdown_tables
from tests.context.cell_expression import same_tree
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
            assert all(type(row[k]) is bool for k in ("abs_col", "abs_row")), (layer, row)
            if rows is book.graph_edges:
                assert type(row["col_offset"]) is int, (layer, row)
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


def formula_class(truth, key, points, *, published=False):
    """Classify the arithmetic subset from operators, physical years and references."""
    if key not in truth.formulas:
        return None
    expr = truth.formulas[key]

    def operators(tree):
        if tree["op"] == "func":
            yield tree["name"]
        if tree["op"] == "bin":
            yield tree["kind"]
        for child in ("left", "right", "expr"):
            if child in tree:
                yield from operators(tree[child])
        for arg in tree.get("args", []):
            yield from operators(arg)

    ops = set(operators(expr))
    if ops & {"IF", "IFS", "SWITCH"}:
        return "conditional"
    if ops & {"SUM", "SUMPRODUCT", "COUNT", "AVERAGE", "MIN", "MAX"}:
        return "aggregation"
    targets = [e.target for e in truth.inputs if e.source == key]
    if not targets:
        # The B0 classifier mistakes unsigned exponents for cell references.
        # Diagnose the semantic discrepancy separately on the real publication.
        if published and re.search(r"(?<=\d)[Ee]\d", truth.cells[key].formula):
            return "same_period"
        return "hardcoded"
    lags = {int(points[t].year) - int(points[key].year) for t in targets} - {0}
    if not lags:
        return "same_period"
    if lags == {-1} and not ops & {"*", "/"}:
        return "rollforward"
    return "cross_period"


def check_totals(book, edges):
    # All fixture edges resolve to a physical cell. No ranges or cyclic components.
    kinds = Counter(e.kind for e in edges)
    counts = {"nodes": len(book.source), "edges": len(edges)}
    graph = book.graph
    for label, data in (("graph.json", graph), ("Context graph", book.context["graph"])):
        for field, expected in counts.items():
            assert type(data[field]) is int and data[field] == expected, (
                label,
                field,
                expected,
                data[field],
            )
    assert same_tree(dict(kinds), graph["kinds"]), ("graph kinds", kinds, graph["kinds"])
    assert not graph["cycles"] and not graph["dangling_classes"], "graph cycles or dangling"
    for name in ("unresolved", "truncated", "dangling", "external", "dynamic"):
        assert same_tree({"count": 0, "ids": []}, graph[name]), ("graph", name, graph[name])
    for field in (
        "unresolved",
        "dangling",
        "cycles_iterative",
        "cycles_unexpected",
        "empty_range_members",
    ):
        assert same_tree(0, book.context["graph"][field]), ("Context graph", field)
    assert graph["links"] == book.links, "graph links"
    workbook = book.context["workbook"]
    for field, value in (
        ("sheets", list(book.truth.physics.sheets)),
        ("sheet_count", len(book.truth.physics.sheets)),
        ("cell_count", len(book.source)),
        ("formula_count", len(book.truth.formulas)),
        ("missing_cached_values", sum(book.source[k].value is None for k in book.truth.formulas)),
        ("unparsed_formulas", 0),
    ):
        assert same_tree(value, workbook[field]), (
            "Context workbook",
            field,
            value,
            workbook[field],
        )
    return {
        "Nodes": len(book.source),
        "Edges": len(edges),
        "Links": len(book.truth.formulas),
        "Unresolved": 0,
        "Dangling": 0,
        **kinds,
    }


def check_links(book, links, edges, points):
    refs = defaultdict(list)
    for e in edges:
        refs[e.source].append(node_id(e.target))
    expected = []
    for key, expr in book.truth.formulas.items():
        link = links[node_id(key)]
        book.compare("graph refs", key, refs[key], link["refs"])
        kind = formula_class(book.truth, key, points, published=True)
        book.compare("graph class", key, kind, link["formula_class"])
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
                kind,
                book.source[key].formula,
                ", ".join(refs[key]),
                source or "",
            )
        )
    totals = check_totals(book, edges)
    bullets = []
    sections = markdown_tables(book.graph_markdown, bullets=bullets)
    counts = Counter(line for line in bullets if not line.startswith(("Schema:", "Job:")))
    expected_counts = Counter(f"{name}: {value}" for name, value in totals.items())
    expected_counts["Iterate: false"] = 1
    assert counts == expected_counts, ("graph.md counts", expected_counts, counts)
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


def stop_reason(truth, request, levels, reached, edges, *, published=False):
    """Bounded walks over the acyclic fixture graphs, independent of the Trace result."""
    _, direction, limit = request
    if not reached:
        return "leaf"
    reverse = direction == "dependents"
    ends = [e.source if reverse else e.target for e in reached]
    if published and len(ends) != len(set(ends)):
        # B0 reports a cycle for a shared final vertex. The strict diagnostic
        # compares the unmodified result with the DAG contract below.
        return "cycle"
    if not reverse and any(t not in truth.formulas for t in ends):
        return "input"
    starts = {e.target if reverse else e.source for e in edges}
    if any(level == limit and node in starts for node, level in levels.items()):
        return "depth"
    return "complete"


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
    stop = stop_reason(book.truth, request, levels, reached, edges, published=True)
    assert type(doc["depth"]) is int, (layer, key, doc["depth"])
    book.compare(layer + " stopped", key, stop, doc["stopped"])
    for edge in doc["edges"]:
        assert type(edge["col_offset"]) is int, (layer, key, edge)
        for field in ("members_total", "members_shown"):
            book.compare(layer + " " + field, key, None, edge[field])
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
        assert type(node["depth"]) is int, (layer, key, node)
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
    bullets = []
    sections = markdown_tables(text, bullets=bullets)
    expected = [
        f"Origin: {node_id(key)}",
        f"Direction: {direction}",
        f"Depth: {depth}",
        f"Stopped: {stop}",
    ]
    book.compare(layer + ".md metadata", key, Counter(expected), Counter(bullets))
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
    neighbors = defaultdict(set)
    for edge in edges:
        left = edge.source[0], points[edge.source].row
        right = edge.target[0], points[edge.target].row
        if left != right:
            neighbors[left].add(f"{right[0]}!{right[1]}")
            neighbors[right].add(f"{left[0]}!{left[1]}")
    for block in book.context["blocks"]:
        for row in block["rows"]:
            key = block["sheet"], row["row"]
            assert Counter(row["neighbors"]) == Counter(neighbors[key]), (
                "Context neighbors",
                key,
                neighbors[key],
                row["neighbors"],
            )
    links = {link["cell"]: link for link in book.links}
    check_links(book, links, edges, points)
    walks = set(book.truth.walks())
    assert book.walks.keys() == walks, ("Trace requests", walks ^ book.walks.keys())
    assert book.trace_markdown.keys() == {w for w in walks if w[2] == 3}, "Trace.md requests"
    for request in sorted(walks):
        check_trace(book, request, points, edges)


def check_precedents(book, items, depth, owners):
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    edges = physical_edges(book.truth)
    for item in items:
        key = item["source"]["sheet"], item["source"]["cell"]
        formula = item["formula"]
        layer = f"Observations/{depth}"
        kind = formula_class(book.truth, key, points, published=True)
        book.compare(layer + " class", key, kind, formula["class"])
        levels, _ = walk(edges, key, "precedents", depth)
        expected = Counter()
        for entry in formula["precedents"]:
            assert type(entry["depth"]) is int, (layer, key, entry)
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
