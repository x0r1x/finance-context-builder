"""Only an exact sheet and cell prove that a formula belongs to an observation."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.slice_book import REVENUE, sample_context, sample_links
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.api.routes import slices
from finance_context.app.pipeline import Pipeline
from finance_context.context.observations import build_observations
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def _example(label, copy, repeat):
    years = ("2022", "2023", "2023", "2024") if repeat else ("2022", "2023", "2024", "2025")
    cells = [
        CellSpec("A1", "Показатель", type="inlineStr"),
        CellSpec("A2", "Выручка", type="inlineStr"),
        CellSpec("A3", label, type="inlineStr"),
        CellSpec("A4", "Shared", type="inlineStr"),
        CellSpec("C4", "22", formula="C2", shared_si=7, shared_ref="C4:D4"),
        CellSpec("D4", "44", shared_si=7),
    ]
    for col, year, value in zip("BCDE", years, ("11", "22", "44", "66"), strict=True):
        cells.extend([CellSpec(f"{col}1", year), CellSpec(f"{col}2", value)])
        if col in "CD":
            cells.append(CellSpec(f"{col}3", value, formula=f"{col}2" if col == copy else None))
    return SheetSpec(label, cells)


@pytest.mark.parametrize("stream", [False, True])
def test_manual_and_shifted_formulas_by_address(tmp_path: Path, stream: bool, monkeypatch):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
    )
    job = "b" * 64
    dest = session_job_dir(tmp_path, job)
    book = shared_book_dir(tmp_path, job)
    cases = [
        ("Доходы", "D", True), ("Sales", "C", True),
        ("Поступления", "C", False), ("Receipts", "D", False),
    ]
    sheets = [_example(*case) for case in cases]
    build_xlsx(book / "source/source.xlsx", sheets=sheets)
    Pipeline(settings).run(dest, job_id=job, shared_dir=book, source_filename="book.xlsx")
    context = json.loads((dest / "context/context.json").read_text())
    keys = {
        (row["sheet"], row["row"]): row["row_key"]
        for block in context["blocks"] for row in block["rows"]
    }
    links = {item["cell"]: item for item in json.loads(
        (dest / "graph/graph.json").read_text()
    )["links"]}
    url = f"/v1/context-jobs/{job}/observations"
    with TestClient(create_app(settings)) as client:
        for sheet, copy, repeat in cases:
            manual = "D" if copy == "C" else "C"
            assert f"{sheet}!{manual}3" not in links
            assert links[f"{sheet}!{copy}3"]["value_source_cell"] == f"{sheet}!{copy}2"
            for selector in ({"q": sheet}, {"row_key": keys[sheet, 3]}):
                for depth in range(4):
                    response = client.get(url, params={**selector, "precedent_depth": depth})
                    response.raise_for_status()
                    selected = {
                        item["source"]["cell"]: item for item in response.json()["observations"]
                        if item["value"] is not None
                    }
                    assert set(selected) == {"C3", "D3"}
                    assert selected["C3"]["value"] == "22" and selected["D3"]["value"] == "44"
                    assert selected["C3"]["period_id"] == "2023"
                    assert selected["D3"]["period_id"] == ("2023" if repeat else "2024")
                    assert selected[manual + "3"]["formula"] == {
                        "text": None, "class": None, "precedents_total": 0, "precedents": []
                    }
                    actual = selected[copy + "3"]["formula"]
                    assert actual["text"] == f"{copy}2"
                    assert [p["cell"] for p in actual["precedents"]] == (
                        [f"{copy}2"] if depth else []
                    )
            shared = client.get(url, params={"row_key": keys[sheet, 4]})
            assert {
                item["source"]["cell"]: item["formula"]["text"]
                for item in shared.json()["observations"] if item["value"] is not None
            } == {"C4": "C2", "D4": "D2"}

        selector = {"q": "Доходы"}
        with monkeypatch.context() as old:
            old.setattr(slices, "_OBSERVATION_REPRESENTATION_VERSION", 2)
            stale = client.get(url, params=selector).headers["etag"]
        response = client.get(url, params=selector, headers={"If-None-Match": stale})
        assert response.status_code == 200
        assert response.json()["schema_version"] == "observation-2"
        for request in (client.head, client.get):
            match = {"If-None-Match": response.headers["etag"]}
            assert request(url, params=selector, headers=match).status_code == 304


def test_conflicting_links_and_another_sheet_cannot_prove_a_formula():
    context = sample_context()
    correct = sample_links()[0]
    other = correct.model_copy(update={"cell": "Other!H10"})
    conflict = correct.model_copy(update={"formula": "A1"})
    for links in ([], [other], [correct, conflict], [conflict, correct]):
        [item] = build_observations(context, links, row_keys=[REVENUE]).observations
        assert item.formula.text is None
        assert item.formula.formula_class is None
