"""A confirmed copy has the same amount in both public projections."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.context.test_report_header_units import _JOB, _publish_copy_chain, _ruler, _text
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app


@pytest.mark.parametrize("stream", [False, True])
def test_chosen_amount_uses_its_own_cache(tmp_path: Path, stream: bool):
    cells = [
        *_ruler(2, "A", "CDEF"), _text("B2", "Ед. изм."),
        _text("A3", "Взносы"), _text("B3", "тыс. руб."),
        CellSpec("C3", "11"), CellSpec("D3", "23"), CellSpec("E3", "35"), CellSpec("F3", "49"),
        _text("A8", "Выбор тарифа"), _text("C8", "План"), _text("D8", "ПЛАН"),
        _text("E8", "Факт"), _text("F8", "План"),
        _text("A9", "Компенсация"),
        CellSpec("C9", "11", formula="IF(C8=D8,C3,D3)"),
        CellSpec("D9", "23", formula="IF(C8=E8,C3,D3)"),
        CellSpec("E9", "11", formula="IF(C8=D8,C3,)"),
        CellSpec("F9", "999", formula="F3"),
    ]
    source = build_xlsx(tmp_path / "copy.xlsx", sheets=[SheetSpec("Смета", cells)])
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    doc = json.loads((dest / "context/context.json").read_bytes())
    row, = [r for b in doc["blocks"] for r in b["rows"] if r["row"] == 9]
    with TestClient(create_app(settings)) as client:
        reply = client.get(f"/v1/context-jobs/{_JOB}/observations", params={"q": "Компенсация"})
        reply.raise_for_status()
    items = reply.json()["observations"]
    expected = ["11000", "23000", "11000", "999"]
    assert [i["source"]["cell"] for i in items] == ["C9", "D9", "E9", "F9"]
    assert [i["scale_factor"] for i in items] == [1000, 1000, 1000, None]
    assert [i["normalized_value"] for i in items] == expected
    assert row["values"] == ["11", "23", "11", "999"]
    assert row["scale_factor"] is None
    assert row["series"][0]["normalized_values"] == expected
    assert row["normalized_values"] == expected
