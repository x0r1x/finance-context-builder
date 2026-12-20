"""Check scaled amounts against their own XLSX caches through the public API."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir


def _workbook(path: Path) -> Path:
    return build_xlsx(path, sheets=[
        SheetSpec("План", [
            CellSpec("E3", "тыс. руб.", type="inlineStr"),
            CellSpec("B8", "Год", type="inlineStr"),
            CellSpec("D8", "2023"), CellSpec("E8", "2024"), CellSpec("F8", "2025"),
            CellSpec("B9", "Выручка", type="inlineStr"),
            CellSpec("D9", "10"), CellSpec("E9", "100000000000000"), CellSpec("F9", "0"),
            CellSpec("B10", "Возвраты", type="inlineStr"),
            CellSpec("D10", "-10"), CellSpec("F10", "-100000000000000"),
        ]),
        SheetSpec("Budget", [
            CellSpec("I5", "RUB'000", type="inlineStr"),
            CellSpec("F10", "Year", type="inlineStr"),
            CellSpec("H10", "2024"), CellSpec("I10", "2025"), CellSpec("J10", "2026"),
            CellSpec("F11", "Revenue", type="inlineStr"),
            CellSpec("H11", "100000000000000"), CellSpec("I11", "0.000125"), CellSpec("J11", "10"),
        ]),
        SheetSpec("Summary", [
            CellSpec("B1", "Year", type="inlineStr"),
            CellSpec("C1", "2023"), CellSpec("D1", "2024"), CellSpec("E1", "2025"),
            CellSpec("B2", "Revenue", type="inlineStr"),
            CellSpec("C2", "10", formula="'План'!D9"),
            CellSpec("D2", "20"), CellSpec("E2", "30"),
        ]),
    ])


@pytest.mark.parametrize("stream", [False, True])
def test_scaled_amounts_and_direct_copy(tmp_path: Path, stream: bool) -> None:
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
    )
    job = "a" * 64
    dest = session_job_dir(tmp_path, job)
    _workbook(dest / "source/source.xlsx")
    Pipeline(settings).run(dest, job_id=job, source_filename="sample.xlsx")
    graph = json.loads((dest / "graph/graph.json").read_text())
    [link] = graph["links"]
    assert (link["cell"], link["value_source_cell"]) == ("Summary!C2", "План!D9")

    with TestClient(create_app(settings)) as client:
        items = []
        for label in ("Выручка", "Возвраты", "Revenue"):
            response = client.get(
                f"/v1/context-jobs/{job}/observations", params={"q": label, "limit": 48},
            )
            response.raise_for_status()
            assert not response.json()["truncated"]
            items.extend(response.json()["observations"])
    actual = {
        (item["source"]["sheet"], item["source"]["cell"]): (
            item["period_id"], item["value"], item["value_status"], item["normalized_value"],
            item["unit"]["currency"], item["scale_factor"],
        )
        for item in items
    }
    assert len(actual) == len(items) == 12
    assert actual["План", "D9"] == ("2023", "10", "cached", "10000", "RUB", 1000)
    assert actual["План", "F9"] == ("2025", "0", "zero_explicit", "0", "RUB", 1000)
    assert actual["План", "D10"] == ("2023", "-10", "cached", "-10000", "RUB", 1000)
    assert actual["План", "E10"] == ("2024", None, "empty", None, "RUB", 1000)
    assert actual["Budget", "I11"] == ("2025", "0.000125", "cached", "0.125", "RUB", 1000)
    assert actual["Budget", "J11"] == ("2026", "10", "cached", "10000", "RUB", 1000)
    assert actual["Summary", "C2"] == actual["План", "D9"]
