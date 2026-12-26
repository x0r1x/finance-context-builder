from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _upload, _wait_for_terminal
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx


@pytest.mark.parametrize("date1904, date", [(False, "23.06.2023"), (True, "24.06.2027")])
def test_date_style_only_decodes_numeric_caches(
    client: TestClient, tmp_path: Path, date1904: bool, date: str
) -> None:
    cells = [
        CellSpec("A2", "Показатель", type="inlineStr"),
        CellSpec("B2", "Ед. изм.", type="inlineStr"),
        *(CellSpec(f"{col}2", str(year)) for year, col in enumerate("CDEF", 2023)),
        CellSpec("A3", "Поступления", type="inlineStr"),
        *(CellSpec(f"{col}3", str(i)) for i, col in enumerate("CDEF", 11)),
        CellSpec("A7", "Подпись даты", type="inlineStr"),
        CellSpec("C7", "01.02.2024", type="inlineStr", style=1),
        CellSpec("D7", "45100", type="inlineStr", style=1),
        CellSpec("E7", "13"),
        CellSpec("F7", "14"),
        CellSpec("A8", "Reference code", type="inlineStr"),
        CellSpec("C8", "45100", type="s", style=1),
        CellSpec("D8", "1 230,5", type="s", style=1),
        CellSpec("E8", "1 230,5", type="inlineStr"),
        CellSpec("F8", "17"),
        CellSpec("A9", "Контроль", type="inlineStr"),
        CellSpec("C9", "1", formula="1=1", type="b", style=1),
        CellSpec("D9", "#N/A", formula="NA()", type="e", style=1),
        CellSpec("E9", "45100.5", formula="45100+0.5", type="n", style=1),
        CellSpec("F9", "18"),
        CellSpec("A16", "Идентификатор", type="inlineStr"),
        CellSpec("C16", "45100", type="inlineStr"),
        CellSpec("D16", "45100", type="inlineStr", style=1),
        CellSpec("E16", "45100", style=1),
        CellSpec("F16", "45100", formula='"45100"', type="str", style=1),
    ]
    source = build_xlsx(
        tmp_path / "dates.xlsx",
        sheets=[SheetSpec("Смета", cells)],
        shared_strings=["45100", "1 230,5"],
        num_formats={164: "dd.mm.yyyy"},
        cell_xfs=[0, 164],
        date1904=date1904,
    )
    job = _upload(client, source).json()["job_id"]
    assert _wait_for_terminal(client, job)["status"] == "succeeded"
    url = f"/v1/context-jobs/{job}"
    context = client.get(url + "/context.json").json()
    rows = {r["row"]: r for b in context["blocks"] for r in b["rows"]}
    expected = {
        7: ["01.02.2024", "45100", "13", "14"],
        8: ["45100", "1 230,5", "1 230,5", "17"],
        9: ["TRUE", "#N/A", date, "18"],
        16: ["45100", "45100", date, "45100"],
    }
    keys = [("row_key", rows[n]["row_key"]) for n in expected]
    items = client.get(url + "/observations", params=keys).json()["observations"]
    by_addr = {item["source"]["cell"]: item for item in items}
    assert len(items) == len(by_addr) == 16
    for n, values in expected.items():
        assert rows[n]["values"] == values
        for i, col in enumerate("CDEF"):
            item = by_addr[f"{col}{n}"]
            assert item["period_id"] == str(2023 + i)
            assert item["value"] == values[i] and item["value_status"] == "cached"
            assert item["normalized_value"] == rows[n]["normalized_values"][i]
    assert rows[8]["normalized_values"][1:3] == ["1230.5", "1230.5"]
    assert rows[9]["normalized_values"][:3] == [None, None, None]
    assert rows[16]["normalized_values"][2:] == [None, None]
