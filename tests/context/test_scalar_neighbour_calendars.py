"""A one-time amount before Unit must not hide either neighbouring calendar."""

import pytest
from tests.context.test_local_calendar_fields import _observed
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col


def _facts(cells):
    observations, _ = _observed(cells)  # Checks unique physical addresses and graph owners.
    return {
        addr: (label, o.period_id, o.value, o.normalized_value, o.unit.currency, o.scale_factor)
        for addr, (label, o) in observations.items()
    }


@pytest.mark.parametrize("english,shift", [(False, 0), (True, 3)])
@pytest.mark.parametrize(
    "reverse,history,repeat",
    [(False, True, False), (False, False, False), (True, True, False), (False, False, True)],
)
@pytest.mark.parametrize("year,currency", [(2033, "EUR"), (2030, "GBP")])
def test_parallel_calendars_match_isolated_tables(
    english, shift, reverse, history, repeat, year, currency
):
    def tr(ru, en):
        return en if english else ru

    def addr(col, row):
        return index_to_col(col + shift) + str(row + shift)

    expected = {}
    border, budget, suppliers = [], [], []
    left, right = (11, 2) if reverse else (2, 11)
    units = tr("Ед. изм.", "Units")
    rub = tr("тыс. руб.", "RUB thousands")

    def put(panel, col, row, *values):
        for offset, value in enumerate(values):
            panel.append(_c("Model", addr(col + offset, row), str(value)))

    def amounts(panel, col, row, label, first_year, unit, *values):
        put(panel, col, row, *values)
        code, factor = ("RUB", 1000) if unit == rub else (unit, 1)
        for offset, value in enumerate(values):
            period = str(first_year + offset) if first_year else "value"
            expected[addr(col + offset, row)] = (
                label, period, str(value), str(value * factor), code, factor,
            )

    if history:
        sales = tr("Продажи сети", "Network sales")
        put(border, 2, 3, tr("Показатель", "Metric"), units, 2023, 2024, 2025, 2026)
        put(border, 2, 6, sales, rub)
        amounts(border, 4, 6, sales, 2023, rub, 80, 84, 91, 97)
        security = tr("Охрана зданий", "Building security")
        put(border, 2, 21, tr("Исполнение", "Execution"), units)
        put(border, 5, 21, 2030, 2031, 2032)
        put(border, 2, 23, security, rub)
        amounts(border, 5, 23, security, 2030, rub, 66, 68, 70)

    title = tr("Смета по районам", "Regional costs") if reverse else tr("Бюджет", "Budget")
    field = tr("Единовременно", "One-time") if reverse else tr("Разово", "One-off")
    put(budget, left, 13, title)
    put(budget, left + 3, 13, field, units, 2027, 2028, 2029)
    for row, label, unit, value in [
        (15, tr("Подключение сети", "Connection fee"), rub, 120),
        (17, tr("Лицензия", "Licence"), "USD", 40),
    ]:
        put(budget, left, row, label)
        amounts(budget, left + 3, row, label, None, unit, value)
        put(budget, left + 4, row, unit)
    rent = tr("Аренда залов", "Hall rental")
    put(budget, left, 16, rent)
    put(budget, left + 4, 16, rub)
    amounts(budget, left + 5, 16, rent, 2027, rub, 99, 103, 112)
    assert _facts(border + budget) == expected

    # A panel can use the same word over its row names as the other
    # panel uses over its one-time amounts.
    supplier_title = field if repeat else tr("Контрагент / показатель", "Supplier / metric")
    put(suppliers, right, 13, supplier_title, units)
    put(suppliers, right + 5, 13, year, year + 1)
    for row, label, value in [
        (15, tr("Субсидии на хранение", "Storage subsidies"), 38),
        (16, tr("Расходы перевозчика", "Freight costs"), 48),
    ]:
        put(suppliers, right, row, label, currency)
        amounts(suppliers, right + 5, row, label, year, currency, value, value + 1)
    assert _facts(suppliers) == {
        cell["addr"]: expected[cell["addr"]] for cell in suppliers if cell["addr"] in expected
    }
    assert _facts(border + budget + suppliers) == expected
    put(budget, left + 2, 13, tr("Примечание", "Note"))
    if repeat:
        put(budget, left + 2, 16, tr("Договор аренды", "Lease signed"))
    isolated = _facts(border + budget) | _facts(suppliers)
    assert _facts(border + budget + suppliers) == isolated == expected


@pytest.mark.parametrize("english,shift", [(False, 0), (True, 6)])
def test_one_time_caption_over_business_names_can_own_a_calendar(english, shift):
    def tr(ru, en):
        return en if english else ru

    def addr(col, row):
        return index_to_col(col + shift) + str(row + (11 if english else 0))

    unit, rub = tr("Ед. изм.", "Units"), tr("тыс. руб.", "RUB thousands")
    cells, expected = [], {}
    once = tr("Подключение", "Connection fee"), tr("Пусконаладка", "Commissioning")
    vendor = tr("Монтаж", "Installation"), tr("Обслуживание", "Support")
    for start, first, year, code, names, amounts in [
        (2, 4, 2022, rub, once, ((17, 28, 45), (33, 34, 35))),
        (11, 16, 2035, "EUR", vendor, ((27, 28), (49, 50))),
    ]:
        cells.append(_c("Model", addr(start + 1, 13), unit))
        for i in range(len(amounts[0])):
            cells.append(_c("Model", addr(first + i, 13), str(year + i)))
        for row, (label, values) in enumerate(zip(names, amounts, strict=True), 15):
            cells.append(_c("Model", addr(start, row), label))
            cells.append(_c("Model", addr(start + 1, row), code))
            currency, factor = ("RUB", 1000) if code == rub else ("EUR", 1)
            for i, value in enumerate(values):
                a = addr(first + i, row)
                cells.append(_c("Model", a, str(value)))
                expected[a] = (
                    label, str(year + i), str(value), str(value * factor), currency, factor,
                )
    cells.append(_c("Model", addr(11, 13), tr("Субподрядчики", "Subcontractors")))
    for title in (tr("Ежегодно", "Recurring"), tr("Разово", "One-off")):
        assert _facts([_c("Model", addr(2, 13), title), *cells]) == expected


@pytest.mark.parametrize(
    "title,field,unit", [("Прогноз", "Разово", "Ед. изм."), ("Forecast", "One-off", "Unit")]
)
def test_empty_fields_alone_do_not_split_a_continuing_row(title, field, unit):
    data = {
        "A2": "Item", "B2": unit, "C2": "2024", "D2": "2025",
        "G2": title, "I2": field, "J2": unit, "K2": "2026", "L2": "2027",
        "A6": "Rent", "B6": "USD", "C6": "11", "D6": "12", "K6": "13", "L6": "14",
    }
    observations, _ = _observed([
        _c("Model", a, v, formula="=K6+1" if a == "L6" else None) for a, v in data.items()
    ])
    assert len({o.row_key for _, o in observations.values()}) == 1
    actual = {
        addr: (o.period_id, o.value, o.unit.currency) for addr, (_, o) in observations.items()
    }
    assert actual == {
        col + "6": (str(2024 + i), str(11 + i), "USD") for i, col in enumerate("CDKL")
    }
