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
    put(budget, left + 2, 15, tr("Согласовано", "Approved"))
    put(budget, left + 2, 17, tr("Платёж в мае", "Due in May"))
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


@pytest.mark.parametrize("en,shift", [(False, 0), (True, 4)])
@pytest.mark.parametrize("columns", ["lnou", "lonu", "luno", "ulno", "unlo"])
def test_note_is_local_to_its_own_field_on_a_formula_row(en, shift, columns):
    def addr(key, n):
        return index_to_col(9 + shift + columns.index(key)) + str(n + shift)

    unit = "RUB thousands" if en else "тыс. руб."
    label = "Warehouse launch" if en else "Ввод склада"
    cells = []
    for key, title, payment, rent in (
        ("l", "Branch costs" if en else "Расходы сети", label, "Rent" if en else "Аренда"),
        ("u", "Unit" if en else "Ед. изм.", unit, unit),
        ("n", "Comments" if en else "Прим.", "Agreed" if en else "Согласовано", None),
        ("o", "Once" if en else "Единовременно", "101", None),
    ):
        cells.append(_c("Model", addr(key, 5), title))
        cells.append(_c("Model", addr(key, 7), payment, formula="=99+2" if key == "o" else None))
        if rent:
            cells.append(_c("Model", addr(key, 8), rent))
    for i in range(3):
        col = index_to_col(13 + shift + i)
        cells.append(_c("Model", col + str(5 + shift), str(2031 + i)))
        cells.append(_c("Model", col + str(8 + shift), str(40 + i)))
    facts = _facts(cells)
    assert facts[addr("o", 7)] == (label, "value", "101", "101000", "RUB", 1000)
    assert len(facts) == 4
    other = [
        _c("Model", col + str(row + shift), text)
        for row, values in [
            (5, ("Item", "Unit", "2026", "2027")),
            (7, ("Delivery", "EUR", "25", "26")),
            (8, ("Transport", "EUR", "31", "32")),
        ]
        for col, text in zip("ABCD", values, strict=True)
    ]
    assert _facts(other + cells) == _facts(other) | facts


@pytest.mark.parametrize(
    "extra",
    [
        _c("Model", "B4", "0"),
        _c("Model", "B4", None, formula="=F3"),
        _c("Model", "D4", "Не согласовано"),
        _c("Model", "E4", "11"),
        _c("Model", "F4", None, formula="=G4", hidden=True),
    ],
)
def test_a_declared_note_does_not_exempt_another_input(extra):
    from finance_context.layout.one_time import OneTimeField

    field = OneTimeField(2, 3, "Разово", frozenset({6, 7}), (), frozenset({2}))
    row = [_c("Model", "A4", "Подключение"), _c("Model", "C4", "48")]
    if extra["col"] != 2:
        row.append(_c("Model", "B4", "Оплата в мае"))
    assert not field.single_value([*row, extra], 1, False)


def _linked_calendars(en, shift, fields, filled):
    def addr(col, row):
        return index_to_col(col + shift) + str(row + shift)

    cells = []
    unit, rub = ("Units", "RUB thousands") if en else ("Ед. изм.", "тыс. руб.")
    names = ("Sales", "Rent") if en else ("Выручка", "Аренда")
    for col, title in (
        (1, "Item" if en else "Статья"), (2, unit), (3, "2025"), (4, "2026"),
        (7, "Forecast method" if en else "Методика прогноза"),
        (8, "Note" if en else "Примечание"), (11, "2027"), (12, "2028"),
    ):
        cells.append(_c("Model", addr(col, 3), title))
    if fields in ("once", "both"):
        cells.append(_c("Model", addr(9, 3), "One-off" if en else "Разово"))
    if fields in ("unit", "both"):
        cells.append(_c("Model", addr(10, 3), unit))
    for row, name in enumerate(names, 5):
        value = 35 if row == 5 else 18
        cells.extend([
            _c("Model", addr(1, row), name),
            _c("Model", addr(2, row), rub),
            _c("Model", addr(3, row), str(value)),
            _c("Model", addr(4, row), str(value + 3)),
            _c("Model", addr(11, row), str(value + 5), formula=f"={addr(4, row)}+2"),
            _c("Model", addr(12, row), str(value + 9), formula=f"={addr(11, row)}+4"),
        ])
    cells.append(_c("Model", addr(7, 5), "Indexation" if en else "Индексация"))
    if filled:
        cells.append(_c("Model", addr(7, 6), "Contractual" if en else "По договору"))
    return cells, names, addr


@pytest.mark.parametrize("en,shift", [(False, 0), (True, 4)])
@pytest.mark.parametrize("fields", ["once", "unit", "both", "none"])
@pytest.mark.parametrize("filled", [False, True])
def test_inferred_annotation_preserves_linked_calendars(en, shift, fields, filled):
    cells, names, addr = _linked_calendars(en, shift, fields, filled)
    title = next(c for c in cells if c["addr"] == addr(7, 3))
    if fields == "both":
        title["cached_value"] = "Estimation approach" if en else "Способ расчёта"
    elif fields == "unit" and not filled:
        title["cached_value"] = "Pricing basis" if en else "База для индексации"
    facts, warnings = _observed(cells)
    assert not warnings and len(facts) == 8
    for row, name in enumerate(names, 5):
        first = facts[addr(3, row)][1]
        values = (35, 38, 40, 44) if row == 5 else (18, 21, 23, 27)
        for i, col in enumerate((3, 4, 11, 12)):
            label, o = facts[addr(col, row)]
            assert (label, o.row_key, o.period_id) == (name, first.row_key, str(2025 + i))
            assert (o.value, o.normalized_value, o.unit.currency, o.scale_factor) == (
                str(values[i]), str(1000 * values[i]), "RUB", 1000,
            )


@pytest.mark.parametrize("en,shift", [(False, 0), (True, 2)])
@pytest.mark.parametrize(
    "variant",
    ["names", "label", "category", "unit", "payment", "backward", "cross", "typed", "single"],
)
def test_independent_calendar_keeps_its_local_names(en, shift, variant):
    cells, _, addr = _linked_calendars(en, shift, "both", True)
    source = {c["addr"]: c for c in cells}
    title = "Forecast method" if en else "Методика прогноза"
    names = ("Rent provision", "Tax provision") if en else ("Резерв аренды", "Резерв по налогам")
    if variant == "names":
        title = "Provisions" if en else "Резервы"
    elif variant == "label":
        title = "Item" if en else "Статья"
    elif variant == "category":
        title = "Provision type" if en else "Вид резерва"
    elif variant == "unit":
        for row in (5, 6):
            cells.append(_c("Model", addr(10, row), "EUR"))
    elif variant == "payment":
        cells.append(_c("Model", addr(7, 8), "Deposit" if en else "Депозит"))
        cells.append(_c("Model", addr(9, 8), "22"))
    elif variant == "backward":
        for col, year in [(11, "2022"), (12, "2023")]:
            source[addr(col, 3)]["cached_value"] = year
    elif variant == "cross":
        source[addr(11, 6)]["formula_raw"] = f"={addr(4, 5)}-15"
    elif variant == "typed":
        source[addr(11, 6)]["formula_raw"] = None
    elif variant == "single":
        cells = [c for c in cells if c["row"] != 6 + shift]
    source[addr(7, 3)]["cached_value"] = title
    for row, name in enumerate(names, 5):
        source[addr(7, row)]["cached_value"] = name
    facts, _ = _observed(cells)
    for row in (5,) if variant == "single" else (5, 6):
        for col in (11, 12):
            label, o = facts[addr(col, row)]
            assert label == names[row - 5]
            assert o.row_key != facts[addr(3, row)][1].row_key
            assert o.period_id == source[addr(col, 3)]["cached_value"]
            assert o.unit.currency == ("EUR" if variant == "unit" else None)
    if variant == "payment":
        assert facts[addr(9, 8)][1].period_id == "value"


@pytest.mark.parametrize("en,shift", [(False, 1), (True, 7)])
@pytest.mark.parametrize(
    "ru,english,continues",
    [
        ("Комиссии по способам оплаты", "Fees by payment method", False),
        ("Комиссии по каналам оплаты", "Fees by payment channel", False),
        ("Сборы по методам оценки", "Fees by valuation method", False),
        ("Тарифы по формулам расчёта", "Tariffs by calculation formula", False),
        ("Не формула прогноза", "Not a forecast formula", False),
        ("Метод расчётов", "Settlement method", False),
        ("Формула прогноза", "Forecast formula", True),
        ("Методика прогноза", "Forecast method", True),
        ("Правило расчета", "Calculation rule", True),
        ("Подход к оценке", "Valuation approach", True),
    ],
)
def test_field_subject_separates_dimensions_from_calculations(en, shift, ru, english, continues):
    # Keep both the formula and the populated fields identical when changing
    # the heading. A dependency alone does not carry the unit across the gap.
    cells, names, addr = _linked_calendars(en, shift, "none", True)
    right_names = ("Fixed", "Variable") if en else ("Фиксированный", "Переменный")
    source = {c["addr"]: c for c in cells}
    source[addr(7, 3)]["cached_value"] = english if en else ru
    for row, name in enumerate(right_names, 5):
        source[addr(7, row)]["cached_value"] = name
    facts, warnings = _observed(cells)
    assert not warnings
    assert set(facts) == {addr(c, r) for c in (3, 4, 11, 12) for r in (5, 6)}
    for row, values in enumerate(((35, 38, 40, 44), (18, 21, 23, 27)), 5):
        first = facts[addr(3, row)][1]
        right = facts[addr(11, row)][1]
        assert (first.row_key == right.row_key) is continues
        for i, col in enumerate((3, 4, 11, 12)):
            label, obs = facts[addr(col, row)]
            original = i < 2 or continues
            assert label == (names if original else right_names)[row - 5]
            assert obs.row_key == (first if original else right).row_key
            assert obs.timeline.axis_id == f"Model!r{3 + shift}c{(3 if i < 2 else 11) + shift}"
            assert (obs.period_id, obs.value, obs.value_status) == (
                str(2025 + i), str(values[i]), "cached",
            )
            assert (obs.unit.currency, obs.scale_factor, obs.normalized_value) == (
                ("RUB", 1000, str(1000 * values[i])) if original else (None, None, str(values[i]))
            )


@pytest.mark.parametrize("en,shift", [(False, 0), (True, 5)])
@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("separate", [False, True])
def test_title_scope_over_partly_filled_calculation_field(en, shift, merged, separate):
    cells, names, addr = _linked_calendars(en, shift, "both", False)
    title = "Forecast" if en else "Прогноз"
    if separate:
        title += " of provisions" if en else " резервов"
    banner = _c("Model", addr(7, 1), title)
    if merged:
        banner["merge_end_col"] = 12 + shift
    facts, warnings = _observed([banner, *cells])
    expected = {addr(c, r) for c in (3, 4, 11, 12) for r in (5, 6)}
    if separate:
        # No row name in the second line of the separate report.
        expected -= {addr(11, 6), addr(12, 6)}
        assert any("Model!" + addr(11, 6) in warning for warning in warnings)
    else:
        assert not warnings
    assert set(facts) == expected
    for row in (5,) if separate else (5, 6):
        for col, year in ((11, 2027), (12, 2028)):
            label, obs = facts[addr(col, row)]
            assert (obs.row_key == facts[addr(3, row)][1].row_key) is not separate
            assert obs.period_id == str(year)
            if separate:
                assert label == ("Indexation" if en else "Индексация")
                assert obs.unit.currency is None
            else:
                assert label == names[row - 5] and obs.scale_factor == 1000


@pytest.mark.parametrize("en,shift", [(False, 3), (True, 0)])
@pytest.mark.parametrize("fields", ["none", "both"])
@pytest.mark.parametrize("method", [False, True])
def test_partial_breakdown_does_not_lend_the_source_unit_to_an_unnamed_row(
    en, shift, fields, method
):
    cells, _, addr = _linked_calendars(en, shift, fields, False)
    source = {c["addr"]: c for c in cells}
    field = "Collections by channel" if en else "Сборы по каналам"
    if method:
        field = "Collections by settlement method" if en else "Сборы по способам расчётов"
    label = "Online transfers" if en else "Онлайн-переводы"
    source[addr(7, 3)]["cached_value"] = field
    source[addr(7, 5)]["cached_value"] = label
    facts, warnings = _observed(cells)
    assert set(facts) == {addr(c, r) for c in (3, 4) for r in (5, 6)} | {addr(11, 5), addr(12, 5)}
    assert any("Model!" + addr(11, 6) in warning for warning in warnings)
    for col, value in ((11, "40"), (12, "44")):
        name, obs = facts[addr(col, 5)]
        assert name == label and obs.row_key != facts[addr(3, 5)][1].row_key
        assert (obs.value, obs.normalized_value, obs.unit.currency) == (value, value, None)


@pytest.mark.parametrize("en,shift", [(False, 8), (True, 2)])
@pytest.mark.parametrize("filled", [False, True])
@pytest.mark.parametrize(
    "ru,english",
    [
        ("Формула расчета показателя", "Calculation formula for the metric"),
        ("Порядок расчёта", "Calculation procedure"),
        ("Алгоритм прогнозирования затрат", "Cost forecasting algorithm"),
        ("Методика расчёта на следующий год", "Methodology for calculating next year's amount"),
        ("Ежегодное правило индексации", "Annual indexation rule"),
    ],
)
def test_calculation_field_can_describe_its_target_and_scenario(en, shift, filled, ru, english):
    cells, names, addr = _linked_calendars(en, shift, "both", filled)
    source = {c["addr"]: c for c in cells}
    source[addr(7, 3)]["cached_value"] = english if en else ru
    for title in (
        None,
        "Forecast scenario" if en else "Прогнозный сценарий",
        "Downside case" if en else "Пессимистичный сценарий",
    ):
        banner = [_c("Model", addr(7, 1), title)] if title else []
        facts, warnings = _observed([*banner, *cells])
        assert not warnings and len(facts) == 8
        for row, values in enumerate(((40, 44), (23, 27)), 5):
            left = facts[addr(3, row)][1]
            for offset, value in enumerate(values):
                label, obs = facts[addr(11 + offset, row)]
                assert (label, obs.row_key, obs.period_id) == (
                    names[row - 5], left.row_key, str(2027 + offset),
                )
                assert (obs.value, obs.normalized_value, obs.unit.currency) == (
                    str(value), str(1000 * value), "RUB",
                )
