"""Identical labels and numbers in independent tables must retain distinct physical owners."""

import pytest
from tests.context.test_side_table_coverage import _observations, _publish
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col
from finance_context.graph.ownership import GraphCells


@pytest.mark.parametrize("col,start", [(10, 4), (10, 6), (2, 19), (2, 4)])
@pytest.mark.parametrize("is_year", [True, False])
@pytest.mark.parametrize("caption", ["Item", "Состав финансирования"])
def test_local_ownership(col, start, is_year, caption):
    first = 14 if (col, start) == (2, 4) else 2
    cells = []

    def put(c, r, v):
        cells.append(_c("Model", f"{index_to_col(c)}{r}", v))

    for dc, r, v in (
        (4, 3, "Отчётный год" if is_year else "Номер договора"),
        (0, 4, "Показатель"),
        (1, 4, "Ед. изм."),
        (4, 4, "2025"),
        (0, 6, "Факт"),
        (4, 6, "1"),
        (0, 7, "Прогноз"),
        (4, 7, "0"),
        (0, 10, "Комиссии"),
        (1, 10, "тыс. руб."),
        (4, 10, "47"),
    ):
        put(first + dc, r, v)
    for dc, dr, v in (
        (0, 0, caption),
        (1, 0, "Unit"),
        (3, 0, "2026"),
        (4, 0, "2027"),
        (0, 6, "Комиссии"),
        (1, 6, "USD"),
        (3, 6, "47"),
        (4, 6, "37"),
    ):
        put(col + dc, start + dr, v)
    layout, ctx = _publish(cells)
    g = GraphCells(layout)
    rows = [r for b in ctx.blocks for r in b.rows if r.label == "Комиссии"]
    assert len(rows) == len({r.row_key for r in rows}) == 2
    right, period = g.at("Model", start + 6, col + 3)
    assert period == "2026"
    assert _observations(ctx, next(r for r in rows if r.row_key == right)) == [
        (f"{index_to_col(col + dc)}{start + 6}", p, v)
        for dc, p, v in [(3, "2026", "47"), (4, "2027", "37")]
    ]
    left, period = g.at("Model", 10, first + 4)
    assert left in {r.row_key for r in rows} - {right}
    assert period == ("2025" if is_year else "value")
    if is_year:
        assert _observations(ctx, next(r for r in rows if r.row_key == left)) == [
            (f"{index_to_col(first + 4)}10", "2025", "47")
        ]


def test_parameter_tables_keep_local_value_columns_even_without_any_calendar():
    cells = [
        _c("Model", cell, value)
        for cell, value in [
            ("B4", "Наименование"),
            ("C4", "Ед. изм."),
            ("E4", "Значение"),
            ("G4", "Item"),
            ("H4", "Unit"),
            ("I4", "Value"),
            ("B5", "Комиссия за выдачу"),
            ("C5", "тыс. руб."),
            ("E5", "47"),
            ("G5", "Комиссия за гарантию"),
            ("H5", "USD"),
            ("I5", "47"),
        ]
    ]
    # The ordinary params detector itself requires three value rows.
    for row, (left_label, right_label) in enumerate([("Тариф", "Маржа"), ("Платёж", "Ставка")], 6):
        for c, v in (
            ("B", left_label),
            ("C", "тыс. руб."),
            ("E", "21"),
            ("G", right_label),
            ("H", "USD"),
            ("I", "5"),
        ):
            cells.append(_c("Model", f"{c}{row}", v))
    layout, context = _publish(cells)
    owners = GraphCells(layout)
    rows = {r.label: r.row_key for b in context.blocks for r in b.rows}
    left = owners.at("Model", 5, 5)[0]
    right = owners.at("Model", 5, 9)[0]
    assert left == rows["Комиссия за выдачу"] and right == rows["Комиссия за гарантию"]
    assert left != right


def test_uncaptioned_neighbor_requires_its_own_body_name_unit_and_values():
    facts = [
        ("A4", "Показатель"),
        ("B4", "Ед. изм."),
        ("D4", "2025"),
        ("I4", "2026"),
        ("J4", "2027"),
        ("A6", "Факт"),
        ("D6", "1"),
        ("A7", "План"),
        ("D7", "0"),
        ("A8", "Издержки"),
        ("B8", "тыс. руб."),
        ("D8", "11"),
        ("F8", "Сборы"),
        ("G8", "USD"),
        ("I8", "12"),
        ("J8", "13"),
    ]
    layout, ctx = _publish([_c("Model", addr, value) for addr, value in facts])
    owned = GraphCells(layout)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    assert owned.at("Model", 8, 4) == (rows["Издержки"].row_key, "2025")
    assert _observations(ctx, rows["Сборы"]) == [("I8", "2026", "12"), ("J8", "2027", "13")]


@pytest.mark.parametrize("title,is_year", [("Группа операций", True), ("Первый квартал", False)])
def test_spanning_title_is_shared_for_validation_not_for_facts(title, is_year):
    cell = _c("Model", "A1", title)
    cell["merge_end_col"] = 14
    cells = [cell] + [
        _c("Model", a, v)
        for a, v in [
            ("A4", "Item"),
            ("B4", "Unit"),
            ("C4", "2027"),
            ("D4", "2028"),
            ("A10", "Кредиты"),
            ("B10", "USD"),
            ("C10", "6"),
            ("D10", "7"),
            ("H4", "Показатель"),
            ("I4", "Ед. изм."),
            ("N3", "Отчётный год"),
            ("N4", "2025"),
            ("H6", "Факт"),
            ("N6", "1"),
            ("H7", "Прогноз"),
            ("N7", "0"),
            ("H10", "Сборы"),
            ("I10", "тыс. руб."),
            ("N10", "101"),
        ]
    ]
    layout, ctx = _publish(cells)
    owners = GraphCells(layout)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    assert _observations(ctx, rows["Кредиты"]) == [("C10", "2027", "6"), ("D10", "2028", "7")]
    key, period = owners.at("Model", 10, 14)
    assert key == rows["Сборы"].row_key and period == ("2025" if is_year else "value")
