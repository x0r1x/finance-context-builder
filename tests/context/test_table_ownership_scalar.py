"""A typed one-time field belongs to one table, not a spreadsheet column."""

import pytest
from tests.context.test_side_table_coverage import _publish
from tests.layout.test_detect_rows import _c

from finance_context.context.observations import build_observations
from finance_context.excel.a1 import index_to_col, parse_addr
from finance_context.graph.ownership import GraphCells


@pytest.mark.parametrize("first_col", [7, 9, 12])
@pytest.mark.parametrize("identifier,caption", [(731, "Код проекта"), (831, "Шифр класса")])
def test_new_calendar_never_inherits_a_scalar_schema(first_col, identifier, caption):
    before = {
        "B3": "Бюджет",
        "E3": "Разово",
        "F3": "Ед. изм.",
        "G3": "2027",
        "H3": "2028",
        "I3": "2029",
        "B5": "Подключение",
        "E5": "120",
        "F5": "тыс. руб.",
        "B6": "Аренда",
        "G6": "99",
        "H6": "103",
        "I6": "112",
    }
    after = {"B14": "Исполнение бюджета", "C14": "Ед. изм.", "E14": caption}
    expected = {}
    for j in range(3):
        c = index_to_col(first_col + j)
        after[c + "14"] = str(2032 + j)
        for n, label, num in [(16, "Затраты на реконструкцию", 125), (17, "Фонд оплаты труда", 51)]:
            after.update(
                {"B" + str(n): label, "C" + str(n): "тыс. руб.", "E" + str(n): str(identifier + n)}
            )
            value = str(num + j * 4)
            after[c + str(n)] = value
            expected[c + str(n)] = (label, str(2032 + j), value, str(int(value) * 1000))

    def read(data):
        layout, ctx = _publish([_c("Model", a, v) for a, v in data.items()])
        g = GraphCells(layout)
        result = {}
        for b in ctx.blocks:
            for r in b.rows:
                if r.label not in {v[0] for v in expected.values()} | {"Подключение"}:
                    continue
                observations = build_observations(ctx, [], row_keys=[r.row_key]).observations
                for o in observations:
                    if o.value is None:
                        continue
                    assert o.unit.currency == "RUB" and o.scale_factor == 1000
                    assert o.source.cell not in result
                    cell = o.source.cell
                    col, row = parse_addr(cell)
                    assert g.at("Model", row, col) == (r.row_key, o.period_id)
                    result[cell] = (r.label, o.period_id, o.value, o.normalized_value)
        return result

    assert read(after) == expected
    assert read(before | after) == {**expected, "E5": ("Подключение", "value", "120", "120000")}


@pytest.mark.parametrize("forecast_col", [13, 15, 18])
@pytest.mark.parametrize("first_period_present", [False, True])
def test_populated_second_ruler_and_scalar_are_conserved(forecast_col, first_period_present):
    """A single business row can own both the one-time source and a later forecast."""
    from collections import defaultdict

    cells = []

    def add(col, r, value, **extra):
        cells.append(_c("Model", index_to_col(col) + str(r), str(value)) | extra)

    add(2, 4, "Показатель")
    add(5, 4, "Разово")
    add(6, 4, "Ед. изм.")
    add(7, 3, "Факт", merge_end_col=9)
    add(forecast_col, 3, "План", merge_end_col=forecast_col + 2)
    for offset in range(3):
        add(7 + offset, 4, 2025 + offset)
        add(forecast_col + offset, 4, 2030 + offset)
        add(7 + offset, 9, 20 + offset)
        add(forecast_col + offset, 9, 29 + offset)
        add(7 + offset, 10, 41 + offset)
        add(forecast_col + offset, 10, 52 + offset)
    for r, label, unit in [
        (8, "Надбавка", "тыс. руб."),
        (9, "Ремонт", "тыс. руб."),
        (10, "Сетевая плата", "USD"),
    ]:
        add(2, r, label)
        add(6, r, unit)
    add(5, 8, 12)
    add(forecast_col + 1, 8, 37)
    if first_period_present:
        add(7, 8, 19)
    layout, ctx = _publish(cells)
    graph = GraphCells(layout)
    actual = defaultdict(list)
    for block in ctx.blocks:
        for row in block.rows:
            if row.label != "Надбавка":
                continue
            for o in build_observations(ctx, [], row_keys=[row.row_key]).observations:
                if o.value is not None:
                    actual[o.source.cell].append((row.row_key, o))
    future = index_to_col(forecast_col + 1) + "8"
    assert set(actual) == ({"E8", future, "G8"} if first_period_present else {"E8", future})
    for cell, expected in [("E8", ("12", "12000")), (future, ("37", "37000"))]:
        ((key, o),) = actual[cell]
        assert (o.value, o.normalized_value) == expected
        assert o.unit.currency == "RUB" and o.scale_factor == 1000
        assert o.period_id in {"разово", "value"} if cell == "E8" else o.period_id == "2031"
        col, n = parse_addr(cell)
        assert graph.at("Model", n, col) == (key, o.period_id)


@pytest.mark.parametrize(
    "extra",
    [
        {"cached_value": 0, "hidden": True},
        {"cached_value": None, "formula_raw": "=SUM(A1:A2)", "hidden": True},
        {"cached_value": None, "formula_template": "=R[-1]C"},
    ],
)
def test_one_time_does_not_discard_a_hidden_zero_or_uncached_formula(extra):
    from finance_context.layout.one_time import OneTimeField

    field = OneTimeField(4, 5, "Разово", frozenset({7, 8, 15, 16}), ())
    assert not field.single_value([{"col": 5, "cached_value": 12}, {"col": 15, **extra}], 2, False)
