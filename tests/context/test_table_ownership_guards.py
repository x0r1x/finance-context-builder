"""Boundary evidence is not a business label; field names outrank inferred stubs."""

import pytest
from tests.context.test_side_table_coverage import _observations, _publish
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col
from finance_context.graph.ownership import GraphCells


def _panel(start, idx, *, weak=False, profiled=False, mutation="69"):
    src = []

    def put(col, row, value, **extra):
        cell = _c("Model", f"{index_to_col(start + col)}{row}", value)
        src.append(cell | extra)

    put(0, 2, f"Секция {idx}", merge_end_col=start + 5)
    put(0, 3, "Item")
    put(4, 4, "2028")
    put(5, 4, "2029")
    if not weak:
        if profiled:
            put(1, 3, "Маршрут согласования")
            put(2, 3, "Проектная группа")
        put(3, 3, "Unit")
    for row in (8, 9):
        if not weak:
            put(0, row, f"Сборы {idx}/{row}")
            if profiled:
                put(1, row, f"AB-{row}")
                put(2, row, f"DF-{row}")
            put(3, row, "USD")
        put(4, row, "52")
        put(5, row, mutation)
    return src


@pytest.mark.parametrize("weak", [0, 1, 2])
@pytest.mark.parametrize("mutation", ["69", "996"])
def test_partially_declared_neighbour_cannot_borrow_a_proven_row(weak, mutation):
    cells = [
        cell
        for idx, col in enumerate((1, 11, 21))
        for cell in _panel(col, idx, weak=idx == weak, mutation=mutation if idx == weak else "69")
    ]
    layout, ctx = _publish(cells)
    owners = GraphCells(layout)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    for idx, col in enumerate((1, 11, 21)):
        for row in (8, 9):
            if idx == weak:
                assert owners.at("Model", row, col + 4)[0] is None
                assert owners.at("Model", row, col + 5)[0] is None
            else:
                claim = rows[f"Сборы {idx}/{row}"]
                assert _observations(ctx, claim) == [
                    (f"{index_to_col(col + 4)}{row}", "2028", "52"),
                    (f"{index_to_col(col + 5)}{row}", "2029", "69"),
                ]
                assert owners.at("Model", row, col + 4) == (claim.row_key, "2028")


def test_declared_name_outranks_unknown_metadata_before_unit():
    cells = _panel(1, 0) + _panel(10, 1, profiled=True)
    layout, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    assert not {"AB-8", "AB-9", "DF-8", "DF-9"} & rows.keys()
    for n, start in ((0, 1), (1, 10)):
        row = rows[f"Сборы {n}/8"]
        assert GraphCells(layout).at("Model", 8, start + 4) == (row.row_key, "2028")
        assert len(_observations(ctx, row)) == 2


def test_captioned_memo_and_currency_do_not_create_a_second_table_owner():
    clean = {
        "B3": "Item",
        "C3": "Unit",
        "E3": "2025",
        "F3": "2026",
        "H3": "Документ",
        "I3": "Валюта источника",
        "K3": "2027",
        "L3": "2028",
        "B8": "Расходы",
        "C8": "тыс. руб.",
        "E8": "16",
        "F8": "17",
        "K8": "18",
        "L8": "19",
        "B9": "Доходы",
        "C9": "тыс. руб.",
        "E9": "20",
        "F9": "21",
        "K9": "22",
        "L9": "23",
    }
    memo = clean | {"H8": "Прейскурант", "I8": "USD"}
    results = []
    for source in (clean, memo):
        _, ctx = _publish([_c("Model", a, v) for a, v in source.items()])
        rows = {r.label: r for b in ctx.blocks for r in b.rows}
        assert "Прейскурант" not in rows
        results.append({name: _observations(ctx, rows[name]) for name in ("Расходы", "Доходы")})
    assert results[0] == results[1]
    assert len(results[0]["Расходы"]) == 4


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("left_caption", ["Item", "Сегменты продаж"])
@pytest.mark.parametrize("inset", [0, 1, 2])
def test_merged_report_title_encloses_bespoke_field_and_own_ruler(extra, left_caption, inset):
    source = []
    for label, start, owner, curr in (
        (left_caption, 2, "Экспорт", "USD"),
        ("Источники покрытия", 12, "Овердрафт", "EUR"),
    ):
        label_offset = inset if start == 12 else 0
        for row, offset, val in (
            (1, 0, f"Отчёт / {owner}"),
            (3, label_offset, label),
            (3, 4, "2026"),
            (3, 5, "2027"),
            (6, label_offset, owner),
            (6, 4, "101"),
            (6, 5, "103"),
            (7, label_offset, owner + " 2"),
            (7, 4, "201"),
            (7, 5, "203"),
        ):
            c = _c("Model", f"{index_to_col(start + offset)}{row}", val)
            if row == 1:
                c["merge_end_col"] = start + 5
            source.append(c)
        if extra:
            for row in (6, 7):
                source.append(_c("Model", f"{index_to_col(start + 3)}{row}", curr))
    layout, ctx = _publish(source)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    for n, start in (("Экспорт", 2), ("Овердрафт", 12)):
        row = rows[n]
        assert _observations(ctx, row) == [
            (f"{index_to_col(start + 4)}6", "2026", "101"),
            (f"{index_to_col(start + 5)}6", "2027", "103"),
        ]
        assert GraphCells(layout).at("Model", 6, start + 5) == (row.row_key, "2027")
