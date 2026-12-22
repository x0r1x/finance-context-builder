"""A graph node takes both identifiers from its own table."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import index_to_col
from finance_context.formulas.csr import RangeNode, SheetUsage
from finance_context.graph.ownership import GraphCells
from finance_context.layout.models import Axis, AxisHeader, Block, Layout, LayoutRow, SheetLayout
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet
from finance_context.store.paths import session_job_dir, shared_book_dir


def _table(cells, col, row, year, amount, label, copy):
    cells.extend([
        CellSpec(f"{index_to_col(col - 1)}{row}", "Год", type="inlineStr"),
        CellSpec(f"{index_to_col(col - 1)}{row+1}", label, type="inlineStr"),
        CellSpec(f"{index_to_col(col - 1)}{row+2}", copy, type="inlineStr"),
    ])
    for i in range(3):
        letter = index_to_col(col + i)
        source = f"{letter}{row + 1}"
        cells.extend([
            CellSpec(f"{letter}{row}", str(year + i)),
            CellSpec(source, str(amount + i)),
            CellSpec(f"{letter}{row + 2}", str(amount + i), formula=source),
        ])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("move", [False, True])
def test_stacked_tables_through_trace(tmp_path: Path, move: bool, stream: bool):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
    )
    job = "a" * 64
    dest = session_job_dir(tmp_path, job)
    cells = []
    col = 7 if move else 4
    first, second = (17, 5) if move else (5, 17)
    tables = [
        (col, first, 2019, 50, "Выручка", "Оборот"),
        (col, second, 2024, 170, "Sales", "Revenue"),
    ]
    if move:
        tables.append((col + 6, first, 2030, 280, "Бюджет", "Поступления"))
    for table in tables:
        _table(cells, *table)
    book = shared_book_dir(tmp_path, job)
    build_xlsx(book / "source/source.xlsx", sheets=[SheetSpec("CF", cells)])
    Pipeline(settings).run(dest, job_id=job, shared_dir=book, source_filename="book.xlsx")
    index = {node["addr"]: node for node in read_parquet(dest / "graph/index.parquet")}
    links = {link["cell"]: link for link in json.loads(
        (dest / "graph/graph.json").read_text()
    )["links"]}
    url = f"/v1/context-jobs/{job}"

    def request(path, **params):
        response = client.get(f"{url}/{path}", params=params)
        response.raise_for_status()
        return response.json()

    with TestClient(create_app(settings)) as client:
        for left, header, start, amount, label, copy in tables:
            letter = index_to_col(left + 1)
            source, target = f"{letter}{header + 1}", f"{letter}{header + 2}"
            year, value = str(start + 1), str(amount + 1)
            [original] = request("observations", q=label, period_id=year)["observations"]
            assert (original["source"]["cell"], original["value"]) == (source, value)
            key = original["row_key"]
            assert (index[source]["row_key"], index[source]["period_id"]) == (key, year)
            for depth in (1, 3):
                [item] = request(
                    "observations", q=copy, period_id=year, precedent_depth=depth
                )["observations"]
                assert (item["source"]["cell"], item["value"]) == (target, value)
                link = links[f"CF!{target}"]
                assert (link["row_key"], link["period_id"]) == (item["row_key"], year)
                assert link["value_source_cell"] == f"CF!{source}"
                assert item["formula"]["precedents"] == [{
                    "cell": source, "row_key": key, "period_id": year, "label": label,
                    "value": value, "depth": 1,
                }]
                for origin, direction in ((target, "precedents"), (source, "dependents")):
                    trace = request("graph/trace", **{
                        "from": f"CF!{origin}", "direction": direction, "depth": depth
                    })
                    assert {
                        n["node_id"]: (n["row_key"], n["period_id"], n["cached_value"])
                        for n in trace["nodes"]
                    } == {
                        f"CF!{source}": (key, year, value),
                        f"CF!{target}": (item["row_key"], year, value),
                    }
                    assert [edge["period_lag"] for edge in trace["edges"]] == ["same"]


def _range_layout():
    sheets = []
    for name, label, year in (("ДДС", "Выручка", 2010), ("CF", "Sales", 2025)):
        blocks = []
        for i, start in enumerate((3, 48, 110)):
            key = f"{name}!{start}"
            headers = [
                AxisHeader(col=col, text=str(y), period_key=str(y))
                for col, y in enumerate((year + 2 * i, year + 2 * i + 1), 4)
            ]
            blocks.append(Block(
                block_id=key, label_col=2, axis=Axis(id=key, row=start, headers=headers),
                rows=[LayoutRow(row=start + j, label=label) for j in range(1, 40)],
            ))
        sheets.append(SheetLayout(name=name, blocks=blocks))
    return Layout(sheets=sheets)


def test_growing_ranges_visit_only_new_members():
    class Counted(GraphCells):
        visits = 0

        def at(self, *args):
            self.visits += 1
            return super().at(*args)

    cells = Counted(_range_layout())
    usage = SheetUsage({}, {})
    for end in range(1, 160):
        for sheet in ("ДДС", "CF"):
            node = RangeNode("r", sheet, 4, 5, 1, end)
            periods = cells.member_periods(node, [4, 5], usage)
            periods.clear()  # A caller must never mutate the cached prefix.
    assert cells.visits == 2 * 2 * 3 * 40
    assert cells.member_periods(node, [4], usage) == {"2025", "2027", "2029"}


def test_range_prefixes_match_full_lookup_with_shifts_and_holes():
    layout = _range_layout()
    cells, reference = GraphCells(layout), GraphCells(layout)
    usage = SheetUsage({"ДДС": {4: ((6, 8), (118, 119)), 5: ((56, 60),)}}, {})
    for start, end in [(1, 121), (1, 45), (48, 86), (48, 119), (7, 125), (1, 126)]:
        for sheet in ("CF", "ДДС"):
            for columns in ([5], [4, 5], [4]):
                node = RangeNode("r", sheet, min(columns), max(columns), start, end)
                expected = {
                    period for col in columns for row in range(start, end + 1)
                    if (period := reference.at(sheet, row, col)[1])
                }
                assert cells.member_periods(node, columns, usage) == expected
        whole = RangeNode("ДДС!D:E", "ДДС", 4, 5, 1, 1_048_576)
        assert cells.member_periods(whole, [4, 5], usage) == {"2010", "2013", "2014"}
