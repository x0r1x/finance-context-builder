"""An unchanged cache must not conceal a changed physical fact."""

from copy import deepcopy

import pytest
from tests.context.cell_checks import check_axes, check_complete, check_markdown
from tests.context.cell_controls import graph_control
from tests.context.cell_oracle import formula_template
from tests.context.cell_publication import publication_settings, publish


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def sales(request, tmp_path_factory):
    book = publish(tmp_path_factory.mktemp("sales"), request.param, "scientific")
    return graph_control(book)


def test_visible_descendant(sales):
    ids = check_axes(sales, {p.axis for p in sales.expected})
    table = "<table><tr><td>Rates!O14</td><td>999</td></tr></table>"
    text = sales.markdown + f'\n\n<div style="visibility:hidden">{table}</div>'
    check_markdown(sales, ids, text=text)
    with pytest.raises(AssertionError, match="extra HTML table"):
        check_markdown(
            sales, ids, text=text.replace("<table>", '<table style="visibility:visible">')
        )


@pytest.mark.parametrize("case", ["br", "div", "address"])
def test_document_boundaries(sales, case):
    ids = check_axes(sales, {p.axis for p in sales.expected})
    text = sales.markdown
    if case == "br":
        text = text.replace("2032 (E)", "20<br>32 (E)")
    elif case == "address":
        text = text.replace("Rates!O14", "Rates!O<br>14")
    else:
        text += "\n\n<div>\n| 999 [Rates!O14] |\n</div>"
    assert text != sales.markdown
    with pytest.raises(AssertionError, match="Markdown"):
        check_markdown(sales, ids, text=text)


def test_equal_input_in_another_year(sales):
    book = deepcopy(sales)
    key = "Выручка", "E6"
    root, child = book.traces[key]
    assert child["node_id"] == "Выручка!E3"
    assert child["cached_value"] == book.source["Выручка", "F3"].value == "7"
    child.update(node_id="Выручка!F3", addr="F3", period_id="2033")
    with pytest.raises(AssertionError, match="E6"):
        check_complete(book)


def test_grouping_and_exponent():
    assert formula_template("O14", "1E3-993") == "=1000-993"
    assert formula_template("O14", "(1E3) - 993") == "=1000-993"


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def meter_publication(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("meter")
    book = publish(root, request.param, "meter", "meters")
    return root, request.param, book


@pytest.fixture(scope="module")
def meter(meter_publication):
    root, stream, book = meter_publication
    return root, stream, graph_control(book)


def test_transfer_visibility_relations_and_duplicate(meter):
    _, _, book = meter
    ids = check_axes(book, {p.axis for p in book.expected})
    (row,) = [line for line in book.markdown.splitlines() if "7 [Узел!AC16]" in line]
    wrong = row.replace("7 [Узел!AC16]", "923 [Узел!AC16]")
    tab = '<table><tr><td style="visibility:visible">923 [Узел!AC16]</td></tr></table>'
    for fragment in (
        f'<div style="display:none">{tab}</div>',
        f"<div hidden>{tab}</div>",
        f"~~~\n{wrong}\n~~~",
        f"<!--{wrong}-->",
    ):
        check_markdown(book, ids, text=book.markdown + "\n\n" + fragment)
    for fragment in (
        f'<article style="visibility:hidden"><section>{tab}</section></article>',
        f"<div>\n{row}\n</div>",
        f"<div><p>{wrong}</p></div>",
        f"<div><span hidden>ignored</span>{wrong}</div>",
    ):
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(book, ids, text=book.markdown + "\n\n" + fragment)
    for inline in ('20<b>36</b>', '20<span style="display:none">9</span>36'):
        text = book.markdown.replace("2036 (AC)", inline + " (AC)", 1)
        assert text != book.markdown
        check_markdown(book, ids, text=text)
    assert "Relations:" in book.markdown
    for before, after in (
        ("| alias |", "| aggregate |"),
        ("AC16]", "AC<br>16]"),
        ("2036 (AC)", "20<br>36 (AC)"),
        ("2036 (AC)", '20<span style="visibility:hidden">9</span>36 (AC)'),
        ("2036 (AC)", '20<span style="display:block">36</span> (AC)'),
    ):
        text = book.markdown.replace(before, after, 1)
        assert text != book.markdown
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(book, ids, text=text)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["line", "table", "row", "caption", "empty", "override", "power", "grid"]
)
def test_corrupt_renderer_and_http_agree(tmp_path, stream, case, monkeypatch):
    from finance_context.render import markdown

    original = markdown._row_line
    false = "876 [Fleet!AA6]" if case == "caption" else "999 [Fleet!AA6]"

    if case == "power":
        false = "7E3 [Fleet!AA6]"
    split = '<span style="display:grid">7</span>' if case == "grid" else "<br>7"

    def changed(*args, **kwargs):
        line = original(*args, **kwargs)
        if case in {"line", "grid"}:
            return line.replace("17 [Fleet!AA6]", f"1{split} [Fleet!AA6]")
        if "[Fleet!AH11]" in line:
            if case in {"caption", "power"}:
                line += f"\n\n<div>Energy <b>{false}</b></div>"
            elif case == "override":
                line += (
                    '\n\n<section style="visibility:hidden">'
                    '<table hidden style="display:table;visibility:visible">'
                    f"<tr><td>{false}</td></tr></table></section>"
                )
            elif case == "empty":
                line += "\n\nОбзор за 2024 год, ссылка [Fleet!AA6]"
                line += (
                    '\n\n<div style="visibility:hidden"><table><tr><td>'
                    f'{false}<span style="visibility:visible"></span></td></tr></table></div>'
                )
            elif case == "table":
                line += (
                    '\n\n<div style="visibility:hidden"><section>'
                    f'<table style="visibility:visible"><tr><td>{false}</td></tr>'
                    "</table></section></div>"
                )
            else:
                line += f"\n\n<div>\n| Energy | {false} |\n</div>"
        return line

    monkeypatch.setattr(markdown, "_row_line", changed)
    book = publish(tmp_path, stream, "varied")
    assert (f"1{split}" if case in {"line", "grid"} else false) in book.markdown
    assert book.source["Fleet", "AA6"].value == "17"
    if case == "empty":
        check_complete(book)
        return
    with pytest.raises(AssertionError, match="Markdown"):
        check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_exact_expression_and_canonical_vote(tmp_path, stream):
    book = graph_control(publish(tmp_path, stream, "grouped"))
    for key, raw, template in (
        (("Rates", "O14"), "(1E3) - 993", "=1000-993"),
        (("Выручка", "E6"), "(E3)+(2.5e2)-250", "=R[-3]C[0]+250-250"),
    ):
        assert book.source[key].formula == raw
        assert book.ir[key]["formula_template"] == template
    row = next(
        r
        for b in book.context["blocks"]
        if b["sheet"] == "Rates"
        for r in b["rows"]
        if r["row"] == 14
    )
    assert "Rates!O14" not in row["formula_exceptions"]
    book.ir["Rates", "O14"]["formula_template"] = "=(1000.0)-993"
    check_complete(book)
    book.ir["Rates", "O14"]["formula_raw"] = "1E3-993"
    with pytest.raises(AssertionError, match="Rates!O14"):
        check_complete(book)


@pytest.mark.parametrize(
    "addr,wrong",
    [
        ("AE14", "=2+5*1"),
        ("AE14", "=(5+2)*1"),
        ("AE14", "=(2+5)/1"),
        ("AD15", "=700"),
        ("AD15", "=700.00000000000000001%"),
    ],
)
def test_unchanged_cache_cannot_mask_another_tree(meter, addr, wrong):
    _, _, original = meter
    book = deepcopy(original)
    key = "Meter", addr
    book.ir[key]["formula_template"] = wrong
    with pytest.raises(AssertionError, match="IR template.*" + addr):
        check_complete(book)


def test_decimal_and_references():
    from tests.context.cell_expression import parse

    assert formula_template("A1", "1.00000000000000001E3") == "=1000.00000000000001"
    assert formula_template("A1", "(300+400)%") == "=(300+400)%"
    assert formula_template("E6", '("E3")&(.7E1)') == '="E3"&7'
    raw = "'South Bay'!$E3+E$3-$E$3"
    template = "='South Bay'!R[-3]C5+R3C[0]-R3C5"
    assert parse("E6", raw) == parse("E6", template, template=True)
    with pytest.raises(AssertionError):
        formula_template("E6", "1E3E3")


@pytest.mark.parametrize(
    "change",
    [
        "ast",
        "occurrence",
        "extra",
        "missing",
        "lag",
        "class",
        "reverse",
        "node",
        "sheet",
        "trace_md",
        "graph_md",
        "target",
        "refs",
        "zero",
        "one",
        "three",
        "anchor",
    ],
)
def test_physical_graph_projections(meter, change):
    _, _, original = meter
    book = deepcopy(original)
    root = "Узел", "AC16"
    forward = root, "precedents", 3
    back = ("Узел", "AC13"), "dependents", 3
    assert sum(e["source"] == "Узел!AC16" for e in book.ir_edges) == 4
    assert len(book.walks[forward]["edges"]) == 5
    assert len(book.walks[back]["edges"]) == 4
    assert len(book.traces[root]) == 4
    if change == "ast":
        book.ir[root]["ast_json"] = book.ir["Узел", "AC14"]["ast_json"]
    elif change == "occurrence":
        book.ir_edges.pop(
            next(i for i, e in enumerate(book.ir_edges) if e["source"] == "Узел!AC16")
        )
    elif change == "extra":
        book.cell_edges.append(book.cell_edges[0])
    elif change == "missing":
        book.graph_edges.pop()
    elif change == "lag":
        book.graph_edges[-1]["period_lag"] = "99"
    elif change == "anchor":
        book.ir["Узел", "AC15"]["formula_template"] = "=R[-2]C[0]"
    elif change == "reverse":
        book.walks[back]["edges"].pop()
    elif change == "node":
        book.traces[root].append(deepcopy(book.traces[root][-1]))
    elif change == "sheet":
        (foreign,) = [n for n in book.traces[root] if n["sheet"] == "Meter"]
        foreign.update(book.traces["Узел", "AC14"][1])
    elif change == "trace_md":
        book.trace_markdown[forward] = book.trace_markdown[forward].replace(
            "Meter!AC13", "Meter!AD13"
        )
    elif change == "graph_md":
        book.graph_markdown = book.graph_markdown.replace("Meter!AC13", "Meter!AD13")
    elif change in {"target", "refs"}:
        (link,) = [x for x in book.links if x["cell"] == "Узел!AC16"]
        if change == "refs":
            link["refs"].append("Узел!AC14")
        else:
            link["refs"][-1] = "Meter!AD13"
    else:
        depth = {"zero": 0, "one": 1, "three": 3, "class": 1}[change]
        doc = book.direct if depth == 0 else book.deep[depth][0][1]
        (item,) = [x for x in doc["observations"] if x["source"]["cell"] == "AC16"]
        formula = item["formula"]
        assert formula["precedents_total"] == {0: 0, 1: 3, 3: 4}[depth]
        if change == "class":
            formula["class"] = "hardcoded"
        elif depth == 0:
            formula["precedents_total"] = 1
        elif depth == 1:
            formula["precedents"][0]["period_id"] = "2090"
        else:
            formula["precedents"].pop()
            formula["precedents_total"] -= 1
    with pytest.raises(AssertionError):
        check_complete(book)


def test_replaced_edge_reaches_http(meter, meter_publication, tmp_path):
    """Keep the original raw, IR, graph.json and caches. Change one physical edge."""
    import shutil

    import pyarrow as pa
    import pyarrow.parquet as pq
    from fastapi.testclient import TestClient
    from tests.context.cell_dependencies import check_precedents

    from finance_context.api.app import create_app

    directory, stream, positive = meter
    book = deepcopy(positive)
    root = tmp_path / "changed"
    shutil.copytree(directory, root)
    (job,) = (root / "sessions/meters/jobs").iterdir()
    path = job / "graph/edges.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    (edge,) = (e for e in rows if e["source"] == "Узел!AC16" and e["target"] == "Meter!AC13")
    edge.update(target="Meter!AD13", range_ref="Meter!AD13", col_offset=1, period_lag="8")
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    settings = publication_settings(root, "meters", stream)
    (link,) = (x for x in book.links if x["cell"] == "Узел!AC16")
    with TestClient(create_app(settings)) as client:

        def get(route, **params):
            res = client.get(f"/v1/context-jobs/{job.name}/{route}", params=params)
            res.raise_for_status()
            return res.text if route.endswith(".md") else res.json()

        assert get("graph.json")["links"] == meter_publication[2].links
        for target in ("Meter!AC13", "Meter!AD13"):
            doc = get("graph/trace", **{"from": target, "direction": "dependents", "depth": 3})
            assert ("Узел!AC16" in {n["node_id"] for n in doc["nodes"]}) == (target == "Meter!AD13")
        params = {"from": "Узел!AC16", "direction": "precedents", "depth": 3}
        doc = get("graph/trace", **params)
        assert "Meter!AD13" in get("graph/trace.md", **params)
        request = ("Узел", "AC16"), "precedents", 3
        book.walks[request] = doc
        with pytest.raises(AssertionError, match="Trace.*AC16"):
            check_complete(book)
        owners = {
            (p.axis, p.row): book.index[p.axis.sheet, p.addr]["row_key"] for p in book.expected
        }
        for depth in (0, 1, 3):
            response = get(
                "observations", row_key=link["row_key"], period_id="2036", precedent_depth=depth
            )
            (item,) = response["observations"]
            assert item["value"] == "7" and item["formula"]["text"] == link["formula"]
            if depth:
                assert any(
                    x["cell"] == "AD13" and x["period_id"] == "2044" and x["value"] == "7"
                    for x in item["formula"]["precedents"]
                )
                with pytest.raises(AssertionError, match="Observations.*AC16"):
                    check_precedents(book, [item], depth, owners)
            else:
                check_precedents(book, [item], depth, owners)
    book.graph_edges = pq.read_table(path).to_pylist()
    with pytest.raises(AssertionError, match="graph edges.*AC16"):
        check_complete(book)


def test_empty_visible_descendant(meter):
    _, _, book = meter
    ids = check_axes(book, {p.axis for p in book.expected})
    hidden = (
        '<div style="visibility:hidden"><table><tr><td>923'
        '<span style="visibility:visible"></span></td></tr></table></div>'
    )
    check_markdown(book, ids, text=book.markdown + "\n\n" + hidden)


@pytest.mark.parametrize("change", ["typed", "evidence", "class", "stop", "members", "count",
                                    "hidden", "caption"])
def test_independent_claims(meter, change):
    import json

    _, _, positive = meter
    book = deepcopy(positive)
    key = "Meter", "AE14"
    request = (("Узел", "AC16"), "precedents", 3)
    if change == "typed":
        tree = json.loads(book.ir[key]["ast_json"])
        tree["right"]["value"] = True
        book.ir[key]["ast_json"] = json.dumps(tree)
    elif change == "evidence":
        block = next(b for b in book.context["blocks"] if b["sheet"] == "Узел")
        block["relations"][0]["evidence"] = "=R[-7]C[0]"
    elif change == "class":
        for link in book.links:
            if link["cell"] == "Узел!AC16":
                link["formula_class"] = "hardcoded"
        book.graph_markdown = book.graph_markdown.replace("aggregation", "hardcoded")
        deep = [doc for batches in book.deep.values() for _, doc in batches]
        for doc in (book.direct, book.full, book.limited, *deep):
            for item in doc["observations"]:
                if item["source"]["cell"] == "AC16":
                    item["formula"]["class"] = "hardcoded"
    elif change == "stop":
        doc = book.walks[request]
        book.trace_markdown[request] = book.trace_markdown[request].replace(doc["stopped"], "empty")
        doc["stopped"] = "empty"
    elif change == "members":
        book.walks[request]["edges"][0].update(members_total=77, members_shown=1)
    elif change == "count":
        book.graph["edges"] += 1
        book.context["graph"]["edges"] += 1
        book.graph_markdown = book.graph_markdown.replace("- Edges: 5", "- Edges: 6")
    elif change == "hidden":
        book.raw[key]["hidden"] = book.ir[key]["hidden"] = True
    else:
        ids = check_axes(book, {p.axis for p in book.expected})
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(book, ids, text=book.markdown + "\n\n<div>Расход 876 [Узел!AC16]</div>")
        return
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("root,direction,expected", [
    ("AC16", "precedents", "input"),
    ("AC13", "dependents", "complete"),
])
def test_shared_leaf_stopping_condition(meter, root, direction, expected):
    _, _, control = meter
    request = ("Узел", root), direction, 3
    assert control.walks[request]["stopped"] == expected
    book = deepcopy(control)
    book.walks[request]["stopped"] = "cycle"
    book.trace_markdown[request] = book.trace_markdown[request].replace(
        f"Stopped: `{expected}`", "Stopped: `cycle`"
    )
    with pytest.raises(AssertionError, match="Trace .* stopped"):
        check_complete(book)


@pytest.mark.parametrize("layer,field,value", [
    ("ir_edges", "named", 0),
    ("cell_edges", "abs_col_end", False),
    ("graph_edges", "dangling", 0),
    ("graph_edges", "col_offset", False),
    ("graph_edges", "kind", "range"),
])
def test_edge_field_types(meter, layer, field, value):
    book = deepcopy(meter[2])
    getattr(book, layer)[0][field] = value
    with pytest.raises(AssertionError, match="IR edge|IR cell_edges|graph edges"):
        check_complete(book)
