"""A graph node takes both identifiers from its own table."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import index_to_col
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
