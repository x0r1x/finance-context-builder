"""A confirmed copy has the same amount in both public projections."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.context.test_report_header_units import (
    _JOB,
    _legacy_observation_validator,
    _publish_copy_chain,
    _ruler,
    _text,
)
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.context import observations
from finance_context.context.build import build_context, read_streamed_context
from finance_context.context.observations import build_observations
from finance_context.layout.models import (
    AxisPeriod,
    Block,
    Layout,
    LayoutRow,
    SheetLayout,
    TimeAxis,
)
from finance_context.models.context import ContextDocument
from finance_context.render.markdown import render_markdown
from finance_context.store.paths import shared_book_dir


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
    path = dest / "context/context.json"
    published = path.read_bytes()
    doc = json.loads(published)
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
    assert row["series"][0]["local_normalized_values"] == {"0": "11", "1": "23", "2": "11"}
    assert "local_normalized_values" not in row
    assert [i["period_id"] for i in items] == ["2023", "2024", "2025", "2026"]
    assert [i["value_status"] for i in items] == row["value_statuses"] == ["cached"] * 4
    assert [i["value"] for i in items] == row["values"]
    context = ContextDocument.model_validate(doc)
    assert (dest / "context/context.md").read_text() == render_markdown(context)
    assert "11 (11000)" in render_markdown(context)
    snapshot = build_observations(context, [], q="Компенсация")
    assert [o.normalized_value for o in snapshot.observations] == expected
    assert doc["schema_version"] == doc["meta"]["schema_version"] == "1.16.0"
    assert all(
        "local_normalized_values" not in series for b in doc["blocks"]
        for other in b["rows"] if other["row"] != 9 for series in other["series"]
    )

    # An unchanged 1.15 snapshot is still projected with its checked cache.
    # Serve its original JSON verbatim until an explicit rebuild.
    doc["schema_version"] = doc["meta"]["schema_version"] = "1.15.0"
    row["normalized_values"] = row["values"]
    row["series"][0]["normalized_values"] = row["values"]
    del row["series"][0]["local_normalized_values"]
    path.write_text(json.dumps(doc))
    base = f"/v1/context-jobs/{_JOB}"
    uri = base + "/observations"
    params = {"q": "Компенсация"}
    shared = shared_book_dir(tmp_path, _JOB)
    stale, _ = _legacy_observation_validator(
        dest, shared, settings, row_key=None, q=params["q"], period_id=None,
        limit=24, precedent_depth=0, representation_version=16,
    )
    with TestClient(create_app(settings)) as client:
        assert client.get(base + "/context.json").json() == doc
        response = client.get(uri, params=params, headers={"If-None-Match": stale})
        assert response.status_code == 200
        assert response.json()["observations"] == items
        old = response.headers["etag"]
        assert old != stale
        assert client.head(uri, params=params).headers["etag"] == old
        assert client.get(uri, params=params, headers={"If-None-Match": old}).status_code == 304
        graph = dest / "graph/graph.json"
        stamp = graph.stat().st_mtime_ns
        path.unlink()
        Pipeline(settings).run(dest, job_id=_JOB, source_filename=source.name, shared_dir=shared)
        assert graph.stat().st_mtime_ns == stamp
        assert client.get(base + "/context.json").content == published
        fresh = client.get(uri, params=params, headers={"If-None-Match": old})
        assert fresh.status_code == 200 and fresh.headers["etag"] != old
        assert fresh.json()["observations"] == items
        assert client.head(uri, params=params).headers["etag"] == fresh.headers["etag"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("forward", [False, True])
def test_cross_sheet_mixed_scales_and_unproved_neighbors(
    tmp_path: Path, stream: bool, forward: bool,
):
    def header():
        return [*_ruler(6, "B", "DEFGHI"), _text("C6", "Unit")]

    raw = "1.234567890123"
    ledger = SheetSpec("Cash Flow", [
        *header(),
        _text("B7", "Revenue"), _text("C7", "USD thousand"),
        CellSpec("D7", raw), CellSpec("E7", "0"), CellSpec("F7", "-3"),
        _text("B8", "Closing balance"), _text("C8", "USD million"),
        CellSpec("D8", "12"), CellSpec("E8", "13"), CellSpec("F8", "14"),
    ])
    target = SheetSpec("Budget", [
        *header(),
        _text("B7", "Reimbursement"),
        CellSpec("D7", raw, formula="Bridge!F10"),
        CellSpec("E7", "12", formula="'Cash Flow'!D8"),
        CellSpec("F7", "0", formula="'Cash Flow'!E7"),
        CellSpec("G7", "-3", formula="'Cash Flow'!F7"),
        CellSpec("H7", "13", formula="IF(D7>0,'Cash Flow'!E8,0)"),
        CellSpec("I7", "14"),
        _text("B8", "Empty input"),
        CellSpec("D8", formula="Bridge!F10", empty_cache=True),
        CellSpec("E8", "13", formula="'Cash Flow'!E8"),
        CellSpec("G8", "7"),
    ])
    mid = SheetSpec("Bridge", [
        *header(), _text("B10", "Net proceeds"),
        CellSpec("D10", "8"), CellSpec("E10", "9"),
        CellSpec("F10", raw, formula="'Cash Flow'!D7"),
    ])
    sheets = [target, mid, ledger]
    source = build_xlsx(tmp_path / "plan.xlsx", sheets=sheets if forward else sheets[::-1])
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    doc = json.loads((dest / "context/context.json").read_bytes())
    rows = {r["label"]: r for b in doc["blocks"] for r in b["rows"]}
    line = rows["Reimbursement"]
    assert line["values"] == [raw, "12", "0", "-3", "13", "14"]
    expected = ["1234.567890123", "12000000", "0", "-3000", "13", "14"]
    assert rows["Net proceeds"]["normalized_values"][2] == expected[0]
    assert line["normalized_values"] == line["series"][0]["normalized_values"] == expected
    assert line["series"][0]["local_normalized_values"] == {
        "0": "1.2345678901", "1": "12", "3": "-3",
    }
    assert line["value_statuses"][2] == "zero_explicit"
    assert line["scale_factor"] is None and line["hints"]["currency"] is None
    empty = rows["Empty input"]
    assert empty["normalized_values"][:3] == [None, "13000000", None]
    assert empty["value_statuses"][:3] == ["empty", "cached", "empty"]
    params = {"row_key": [line["row_key"], empty["row_key"]]}
    with TestClient(create_app(settings)) as client:
        reply = client.get(f"/v1/context-jobs/{_JOB}/observations", params=params)
        reply.raise_for_status()
    items = {o["source"]["cell"]: o for o in reply.json()["observations"]}
    copies = [items[f"{c}7"] for c in "DEFGHI"]
    assert [o["normalized_value"] for o in copies] == expected
    assert [o["scale_factor"] for o in copies] == [1000, 1000000, 1000, 1000, None, None]
    assert [o["value_status"] for o in copies] == line["value_statuses"]
    assert items["D8"]["value_status"] == "empty" and items["D8"]["normalized_value"] is None


@pytest.mark.parametrize("other_unit", ["тыс. руб.", "млн руб."])
def test_multiple_views_and_repeated_periods(tmp_path: Path, other_unit: str):
    # Two views refer to the same physical source. Its target has two
    # axes with equal keys and distinct columns, and a transposed series.
    def axis(name, col, row=None):
        return TimeAxis(
            id=name, header_row=2, transposed=row is not None,
            periods=[AxisPeriod(col=col, row=row, text="2027", period_key="2027")],
        )

    axes = [axis("first", 3), axis("second", 5), axis("vertical", 2, 10)]
    blocks = [
        Block(block_id="horizontal", label_col=1, axis_ids=["first", "second"], rows=[
            LayoutRow(row=4, label="Получено"),
            LayoutRow(row=5, label="Выплачено", excluded_cols=[5]),
        ]),
        Block(block_id="down", label_col=2, axis_ids=["vertical"], rows=[
            LayoutRow(row=8, value_col=7, label="Выдано"),
        ]),
        *[
            Block(block_id=f"view-{n}", label_col=1, axis_ids=["first"], rows=[
                LayoutRow(row=3, label=f"Поступления ({unit})"),
            ])
            for n, unit in enumerate(["тыс. руб.", other_unit])
        ],
    ]
    doc = build_context(
        job_id=_JOB, workbook_meta={"sheets": [{"name": "План"}]},
        layout=Layout(sheets=[SheetLayout(name="План", axes=axes, blocks=blocks)]),
        cells=[
            {"sheet": "План", "row": row, "col": col, "cached_value": "7"}
            for row, col in [(3, 3), (4, 3), (4, 5), (5, 3), (5, 5), (10, 7)]
        ],
        copy_sources={f"План!{c}": "План!C3" for c in ["E4", "C5", "E5", "G10"]},
        context_dir=tmp_path,
    )
    assert all(not b.rows for b in doc.blocks)
    loaded = read_streamed_context(doc)
    first, second = loaded.blocks[0].rows
    expected = ["7000"] if other_unit == "тыс. руб." else ["7"]
    assert first.normalized_values == first.series[0].normalized_values == ["7"]
    assert first.series[1].normalized_values == expected
    assert second.normalized_values == second.series[0].normalized_values == expected
    assert second.series[1].normalized_values == [None]
    assert second.series[1].value_statuses == ["not_applicable"]
    assert loaded.blocks[1].rows[0].normalized_values == expected


@pytest.mark.parametrize("reversed_rows", [False, True])
def test_verified_chain_keeps_format_and_currency_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reversed_rows: bool,
):
    axis = TimeAxis(
        id="years", header_row=2, periods=[AxisPeriod(col=3, text="2029", period_key="2029")],
    )
    sheet = "Plan"
    rows = [LayoutRow(row=3, label="Sales (USD thousand)")]
    rows.extend(LayoutRow(row=n, label="Reimbursement") for n in range(4, 44))
    rows.extend([
        LayoutRow(row=44, label="Balance (EUR million)"),
        LayoutRow(row=45, label="Carry forward"),
        LayoutRow(row=46, label="Displayed"),
        LayoutRow(row=47, label="Copied display"),
    ])
    cells = [
        {
            "sheet": sheet, "row": n, "col": 3, "cached_value": "9",
            "number_format": "0.0," if n == 46 else "General",
        } for n in range(3, 48)
    ]
    original = {f"Plan!C{n}": f"Plan!C{n - 1}" for n in range(4, 48)}
    original["Plan!C46"] = "Plan!C43"
    links = original.copy()
    block = Block(
        block_id="sales", label_col=1, axis_ids=[axis.id],
        rows=list(reversed(rows)) if reversed_rows else rows,
    )
    checks = 0
    check = observations.copy_cell_accepts

    def count(*args, **kwargs):
        nonlocal checks
        checks += 1
        return check(*args, **kwargs)

    monkeypatch.setattr(observations, "copy_cell_accepts", count)
    doc = build_context(
        job_id=_JOB, workbook_meta={"sheets": [{"name": sheet}]},
        layout=Layout(sheets=[SheetLayout(name=sheet, axes=[axis], blocks=[block])]),
        cells=cells, copy_sources=links, context_dir=tmp_path,
    )
    amounts = {r.row: r.normalized_values[0] for r in read_streamed_context(doc).blocks[0].rows}
    assert all(amounts[n] == "9000" for n in range(3, 44))
    assert amounts[44] == "9000000"
    assert amounts[45] == amounts[46] == amounts[47] == "9"
    assert links == original
    assert 0 < checks < 3 * len(links)


@pytest.mark.parametrize("stream", [False, True])
def test_empty_block_before_published_copies(tmp_path: Path, stream: bool):
    first = SheetSpec("Отчёт", [
        *_ruler(2, "A", "CDEF"), _text("B2", "Ед. изм."),
        _text("A3", "Выручка"), _text("B3", "тыс. руб."),
        CellSpec("C3", "11"), CellSpec("D3", "12"), CellSpec("E3", "13"), CellSpec("F3", "14"),
        _text("A16", "Остаток на дату"),
        CellSpec("D16", "45100", style=1),
        CellSpec("E16", "45101", style=1),
        CellSpec("F16", "45102", style=1),
    ])
    second = SheetSpec("Fees", [
        *_ruler(5, "B", "DEF"), _text("B6", "External fee"),
        CellSpec("D6", "11", formula="'Отчёт'!C3"), CellSpec("E6", "8"), CellSpec("F6", "9"),
    ])
    source = build_xlsx(
        tmp_path / "empty-block.xlsx", sheets=[first, second],
        cell_xfs=[0, 164], num_formats={164: "dd.mm.yyyy"},
    )
    _, dest = _publish_copy_chain(tmp_path, source, stream)
    doc = ContextDocument.model_validate_json((dest / "context/context.json").read_bytes())
    empty, following = doc.blocks[-2:]
    assert empty.sheet == "Отчёт" and empty.axis_ids and not empty.rows
    assert following.sheet == "Fees" and following.rows[0].normalized_values[0] == "11000"
    assert (dest / "context/context.md").read_text() == render_markdown(doc)


@pytest.mark.parametrize("reverse", [False, True])
def test_unitless_suffix_is_visited_once_and_does_not_hide_a_new_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool,
):
    class Links(dict):
        reads = 0

        def get(self, *args):
            self.reads += 1
            return super().get(*args)

    # A row can have a local amount while itself pointing to a long path
    # with no units. A display conflict on the first copy must not prevent
    # a compatible sibling from using that same immediate source.
    anchor = 130
    rows = [
        LayoutRow(row=n, label="Sales (USD thousand)" if n == anchor else f"Line {n}")
        for n in range(3, anchor + 4)
    ]
    links = Links({f"Plan!C{n}": f"Plan!C{n - 1}" for n in range(4, anchor + 4)})
    links[f"Plan!C{anchor + 2}"] = f"Plan!C{anchor}"
    cells = [
        {
            "sheet": "Plan", "row": row.row, "col": 3, "cached_value": "9",
            "number_format": "0.0," if row.row == anchor + 1 else "General",
        } for row in rows
    ]
    axis = TimeAxis(
        id="fy", header_row=2, periods=[AxisPeriod(col=3, text="2031", period_key="2031")],
    )
    block = Block(
        block_id="cash", label_col=1, axis_ids=[axis.id], rows=rows[::-1] if reverse else rows,
    )
    checked = Links()
    original = observations.CopyResolver.__init__

    def count(self, sources, cells):
        original(self, sources, cells)
        checked.update(self.proven)
        self.proven = checked

    monkeypatch.setattr(observations.CopyResolver, "__init__", count)
    doc = build_context(
        job_id=_JOB, workbook_meta={"sheets": [{"name": "Plan"}]},
        layout=Layout(sheets=[SheetLayout(name="Plan", axes=[axis], blocks=[block])]),
        cells=cells, copy_sources=links, context_dir=tmp_path,
    )
    amounts = {r.row: r.normalized_values[0] for r in read_streamed_context(doc).blocks[0].rows}
    assert all(amounts[n] == "9" for n in range(3, anchor))
    assert [amounts[n] for n in range(anchor, anchor + 4)] == ["9000", "9", "9000", "9000"]
    assert 0 < links.reads < 4 * len(links)
    assert 0 < checked.reads < 8 * len(links)
