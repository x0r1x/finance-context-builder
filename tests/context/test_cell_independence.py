"""Transfer to shifted grids. Test coordinated lies all the way to the HTTP reader."""

import json
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import xlsxwriter
from fastapi.testclient import TestClient
from tests.context import cell_publication
from tests.context.cell_checks import check_axes, check_complete, check_markdown
from tests.context.cell_controls import graph_control
from tests.context.cell_dependencies import (
    check_links,
    check_precedents,
    check_totals,
    check_trace,
    physical_edges,
)
from tests.context.cell_oracle import Axis, Measure

from finance_context.api.app import create_app


def yard():
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as wb:
        wb.set_properties({"created": datetime(2025, 2, 1)})
        for title, first, headings, labels in (
            ("Смена", 2040, ("Показатель", "Ед. изм."), ("Ввод", "Ночь", "День", "Объём | итог")),
            ("Yard", 2061, ("Metric", "Unit of measure"), ("Inlet", "Unit A", "Unit B")),
        ):
            axis = Axis(title, 8, "F", "G", ("H", "I", "J"))
            ws = wb.add_worksheet(title)
            ws.write_row("F8", [*headings, first, first + 1, first + 2])
            for n, label in enumerate(labels, 9):
                rows[axis, n] = Measure("MWh", "energy", "count")
                ws.write_row(f"F{n}", [label, "MWh", 13, 13, 13])
            if title == "Смена":
                ws.write_formula("H10", "=H9", None, 13)
                ws.write_formula("H11", "=$H$9", None, 13)
                ws.write_formula("H12", "=SUM(H10,H11,H10,Yard!H9)-39", None, 13)
            else:
                ws.write_formula("I10", "=(6+7)*1", None, 13)
                ws.write_formula("I11", "=(1E3) - 987", None, 13)
    return data.getvalue(), rows


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def yard_publication(request, tmp_path_factory):
    directory = tmp_path_factory.mktemp("yard")
    with patch.object(cell_publication, "sample", return_value=yard()):
        book = cell_publication.publish(directory, request.param, "yard", "yard")
    return directory, request.param, book


@pytest.fixture(scope="module")
def transfer(yard_publication):
    directory, stream, book = yard_publication
    return directory, stream, graph_control(book)


def test_typed_ast_and_relation(transfer):
    _, _, positive = transfer
    key = "Yard", "I10"
    assert positive.source[key].formula == "(6+7)*1"
    assert positive.source[key].value == "13"
    for wrong in (True, "1", 1.0001):
        book = deepcopy(positive)
        tree = json.loads(book.ir[key]["ast_json"])
        assert tree["right"]["value"] == 1
        tree["right"]["value"] = wrong
        book.ir[key]["ast_json"] = json.dumps(tree)
        with pytest.raises(AssertionError, match="IR AST Yard!I10"):
            check_complete(book)
    book = deepcopy(positive)
    (block,) = (b for b in book.context["blocks"] if b["sheet"] == "Смена")
    relative, fixed = sorted(block["relations"], key=lambda r: r["source_row_key"])
    assert fixed["evidence"] == "=R9C8"
    relative["evidence"] = "=(R[-1]C[0])"
    check_complete(book)
    relative["evidence"] = fixed["evidence"]
    with pytest.raises(AssertionError, match="Relations evidence Смена!H10"):
        check_complete(book)


def test_caption_and_visibility_transfer(transfer):
    _, _, book = transfer
    ids = check_axes(book, {p.axis for p in book.expected})
    claim = "Отгрузка 876 [Смена!H12]"
    hidden = '<section style="visibility:hidden"><table><tr><td>876'
    end = "</td></tr></table></section>"
    for extra in (
        "Plant 876",
        "Производство [Смена!H12]",
        "~~~\n" + claim + "\n~~~",
        "&lt;p&gt;" + claim + "&lt;/p&gt;",
        hidden + '<span style="visibility:visible"><i> </i></span>' + end,
    ):
        check_markdown(book, ids, text=book.markdown + "\n\n" + extra)
    for extra in (
        claim,
        "Meter Yard!I10 = 813",
        "Перевалка | 876 | MWh",
        "<aside><b>" + claim + "</b></aside>",
        "<p>Повтор 13 [Смена!H12]</p>",
        "<div>Energy 17 [Yard!I11]</div>",
        hidden + '<span style="visibility:visible"><i>813</i></span>' + end,
        "Relations:",
    ):
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(book, ids, text=book.markdown + "\n\n" + extra)
    with pytest.raises(AssertionError, match="Markdown Relations"):
        check_markdown(book, ids, text=book.markdown.replace("Relations:", "Notes:"))


def test_missing_input_with_matching_counts(yard_publication, tmp_path):
    """Remove one input everywhere downstream. Raw/IR and all equal caches stay intact."""
    import shutil

    directory, stream, positive = yard_publication
    book = deepcopy(positive)
    root = tmp_path / "copy"
    shutil.copytree(directory, root)
    (job,) = (root / "sessions/yard/jobs").iterdir()
    key = "Смена", "H12"
    source, lost = "Смена!H12", "Yard!H9"
    path = job / "graph/edges.parquet"
    table = pq.read_table(path)
    rows = [e for e in table.to_pylist() if e["target"] != lost]
    assert len(rows) == table.num_rows - 1
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    graph = book.graph
    (link,) = (x for x in graph["links"] if x["cell"] == source)
    link["refs"].remove(lost)
    graph["edges"] -= 1
    assert graph["kinds"].pop("cross_sheet") == 1
    book.context["graph"]["edges"] -= 1
    (job / "context/context.json").write_text(json.dumps(book.context))
    (job / "graph/graph.json").write_text(json.dumps(graph))
    md = book.graph_markdown.replace(", " + lost, "").replace("- cross_sheet: 1\n", "")
    md = md.replace(f"- Edges: {table.num_rows}", f"- Edges: {len(rows)}")
    (job / "graph/graph.md").write_text(md)
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    owners = {(p.axis, p.row): book.index[k]["row_key"] for k, p in points.items()}
    edges = physical_edges(book.truth)
    settings = cell_publication.publication_settings(root, "yard", stream)
    with TestClient(create_app(settings)) as client:

        def get(route, **params):
            res = client.get(f"/v1/context-jobs/{job.name}/{route}", params=params)
            res.raise_for_status()
            return res.text if route.endswith(".md") else res.json()

        book.graph = get("graph.json")
        book.graph_markdown = get("graph.md")
        book.context = get("context.json")
        book.links = book.graph["links"]
        assert len(rows) == book.graph["edges"] == book.context["graph"]["edges"]
        assert f"- Edges: {len(rows)}" in book.graph_markdown
        assert link["formula"] in book.graph_markdown
        assert ", " + lost not in book.graph_markdown and lost not in link["refs"]
        with pytest.raises(AssertionError, match="edges"):
            check_totals(book, edges)
        with pytest.raises(AssertionError, match="graph refs"):
            check_links(book, {x["cell"]: x for x in book.links}, edges, points)
        for start, direction in ((key, "precedents"), (("Yard", "H9"), "dependents")):
            request = start, direction, 3
            params = {"from": "!".join(start), "direction": direction, "depth": 3}
            book.walks[request] = get("graph/trace", **params)
            book.trace_markdown[request] = get("graph/trace.md", **params)
            assert f"| {source} | {lost} |" not in book.trace_markdown[request]
            with pytest.raises(AssertionError, match="Trace"):
                check_trace(book, request, points, edges)
        for depth in (0, 1, 3):
            doc = get(
                "observations", row_key=link["row_key"], period_id="2040", precedent_depth=depth
            )
            (item,) = doc["observations"]
            assert item["value"] == "13" and item["formula"]["text"] == book.source[key].formula
            assert item["formula"]["precedents_total"] == {0: 0, 1: 2, 3: 3}[depth]
            if depth:
                with pytest.raises(AssertionError, match="Observations"):
                    check_precedents(book, [item], depth, owners)
            else:
                check_precedents(book, [item], depth, owners)
    book.graph_edges = pq.read_table(path).to_pylist()
    with pytest.raises(AssertionError, match="graph edges"):
        check_complete(book)
