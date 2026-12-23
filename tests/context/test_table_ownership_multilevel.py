"""Independent table owners survive offsets, subfields, and partial neighbours."""

import pytest
from tests.context.test_side_table_coverage import _observations, _publish
from tests.layout.test_detect_rows import _c

from finance_context.graph.ownership import GraphCells


@pytest.mark.parametrize("form", ["merged", "indented", "tiered", "tiered_code"])
@pytest.mark.parametrize("neighbour", ["41", "409"])
def test_body_owns_name_band_not_only_caption_anchor(form, neighbour):
    source = {
        "A3": "Показатель",
        "B3": "Ед. изм.",
        "D2": "Отчётный год",
        "D3": "2030",
        "A4": "Факт",
        "D4": "1",
        "A5": "План",
        "D5": "0",
        "A7": "Выплаты",
        "B7": "тыс. руб.",
        "D7": "35",
        "G3": "Item",
        "J3": "Unit",
        "K3": "2028",
        "L3": "2029",
        "H7": "Сборы",
        "J7": "USD",
        "K7": "35",
        "L7": neighbour,
    }
    if form.startswith("tiered"):
        source["G2"] = source.pop("G3")
        source["J2"] = source.pop("J3")
        if form == "tiered_code":
            source["I2"] = "Код статьи"
            source["I7"] = "А-44"
    cells = [_c("Model", addr, v) for addr, v in source.items()]
    if form == "merged":
        next(c for c in cells if c["addr"] == "G3")["merge_end_col"] = 8
    layout, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    assert _observations(ctx, rows["Выплаты"]) == [("D7", "2030", "35")]
    assert _observations(ctx, rows["Сборы"]) == [("K7", "2028", "35"), ("L7", "2029", neighbour)]
    owners = GraphCells(layout)
    assert owners.at("Model", 7, 4) == (rows["Выплаты"].row_key, "2030")
    assert owners.at("Model", 7, 12) == (rows["Сборы"].row_key, "2029")


def test_independent_seam_survives_third_unresolved_panel():
    source = {
        "A3": "Показатель",
        "B3": "Ед. изм.",
        "D2": "Отчётный год",
        "D3": "2030",
        "A4": "Факт",
        "D4": "1",
        "A5": "План",
        "D5": "0",
        "A7": "Выплаты",
        "B7": "тыс. руб.",
        "D7": "35",
        "G3": "Item",
        "J3": "Unit",
        "K3": "2028",
        "L3": "2029",
        "H7": "Сборы",
        "J7": "USD",
        "K7": "35",
        "L7": "23",
        "N3": "Item",
        "O3": "Unit",
        "P3": "2026",
        "Q3": "2027",
        # A value alone cannot borrow the nearest known owner's name.
        "Q7": "459",
    }
    layout, ctx = _publish([_c("Model", addr, v) for addr, v in source.items()])
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    assert _observations(ctx, rows["Выплаты"]) == [("D7", "2030", "35")]
    assert _observations(ctx, rows["Сборы"]) == [("K7", "2028", "35"), ("L7", "2029", "23")]
    assert GraphCells(layout).at("Model", 7, 17)[0] not in {
        rows["Выплаты"].row_key,
        rows["Сборы"].row_key,
    }
