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
