"""A forecast needs both a compatible calendar and a compatible measure."""

import pytest
from tests.context.test_side_table_coverage import _publish
from tests.layout.test_detect_rows import _c

from finance_context.context.observations import build_observations
from finance_context.excel.a1 import parse_addr
from finance_context.graph.ownership import GraphCells


def _report(
    *,
    stub="Статья",
    title=None,
    field=None,
    unit=None,
    field_col="K",
    party=False,
    dates=("2031", "2032"),
    level=4,
    extra=False,
    early=False,
):
    cells = []

    def put(address, text, **kw):
        cells.append(_c("Model", address, text) | kw)

    put("A1", "Бюджет закупок", merge_end_col=14)
    if title:
        put("A2", "Операционные расходы", merge_end_col=5)
        put("G2", title, merge_end_col=14)
    put("A4", "Статья")
    put("B4", "Ед. изм.")
    put("D4", "2028")
    put("E4", "2029")
    put("H4", stub)
    put(f"M{level}", dates[0])
    put(f"N{level}", dates[1])
    if field:
        put(f"{field_col}4", field)
    if extra:
        put("I4", "Вид расхода")
    if early:
        put("A5", "Поставка сырья")
        put("B5", "тыс. руб.")
        put("D5", "350")
        put("E5", "620")
    for row, name, supplier in ((10, "Аренда", "АО Лёд"), (11, "Доставка", "ООО Берег")):
        put(f"A{row}", name)
        put(f"B{row}", "тыс. руб.")
        put(f"D{row}", "900")
        put(f"E{row}", "1200")
        if party:
            put(f"H{row}", supplier)
        if extra:
            put(f"I{row}", "Страхование" if row == 10 else "Ремонт")
        if unit:
            put(f"{field_col}{row}", unit)
        put(f"M{row}", "12", formula_raw=f"=E{row}/100")
        put(f"N{row}", "13", formula_raw=f"=M{row}+1")

    layout, ctx = _publish(cells)
    graph = GraphCells(layout)
    labels = {r.row_key: r.label for b in ctx.blocks for r in b.rows}
    facts = {}
    for key, label in labels.items():
        for o in build_observations(ctx, [], row_keys=[key]).observations:
            addr = o.source.cell
            if o.value is None:
                continue
            assert addr not in facts
            col, row = parse_addr(addr)
            assert graph.at("Model", row, col) == (key, o.period_id)
            facts[addr] = (key, label, o.period_id, o.unit.currency, o.scale_factor, o.value)
    return facts


def _check_shared(facts):
    for row, label in ((10, "Аренда"), (11, "Доставка")):
        key = facts[f"D{row}"][0]
        for col, period, value in (
            ("D", "2028", "900"),
            ("E", "2029", "1200"),
            ("M", "2031", "12"),
            ("N", "2032", "13"),
        ):
            assert facts[f"{col}{row}"] == (key, label, period, "RUB", 1000, value)


@pytest.mark.parametrize(
    "unit,currency",
    [
        ("RUB млн", "RUB"),
        ("руб., млн", "RUB"),
        ("миллионы рублей", "RUB"),
        ("млн российских рублей", "RUB"),
        ("USD mln", "USD"),
        ("US$ million", "USD"),
        ("EUR millions", "EUR"),
    ],
)
def test_explicit_foreign_measure_cannot_borrow_a_name_or_become_one(unit, currency):
    from finance_context.context.measure import parse_measure
    from finance_context.layout.units import is_unit_text

    facts = _report(field="Scale" if currency != "RUB" else "Масштаб", unit=unit)
    assert set(facts) == {"D10", "E10", "D11", "E11"}
    assert is_unit_text(unit)
    measure = parse_measure(unit_text=unit)
    assert (measure.currency, measure.scale) == (currency, "m")


@pytest.mark.parametrize(
    "field,unit",
    [
        ("Масштаб", "млн евро"),
        ("Масштаб", "тыс. евро (без НДС)"),
        ("Разрядность", "в миллионах рублей"),
        ("Масштаб", "тыс. долл. без НДС"),
        ("Scale", "USD in millions"),
        ("Scale", "USD million (ex VAT)"),
        ("Ед. изм.", "млн руб. (без НДС)"),
    ],
)
def test_local_amount_description_cannot_supply_a_row_name(field, unit):
    facts = _report(field=field, unit=unit)
    assert set(facts) == {"D10", "E10", "D11", "E11"}
    assert facts["E10"][1:] == ("Аренда", "2029", "RUB", 1000, "1200")


@pytest.mark.parametrize(
    "stub,field,title",
    [
        ("Контрагент:", "Валюта дог.", "Прогноз расходов"),
        ("Наименование контрагента", "Валюта соглашения", "Прогноз, тыс. руб."),
        ("Предприятие-поставщик", "Деноминация договора", "План затрат"),
        ("Поставщик услуг", "Валюта расчётов по договору", "Базовый сценарий"),
        ("Supplier name", "Currency of agreement", "Alternative scenario"),
        ("Contractor", "Contract currency", "Forecast"),
        ("Name of vendor", "Contract currency", "Downside case"),
        ("Name of the supplier", "Contract currency", "Forecast, RUB thousands"),
    ],
)
def test_scenario_attributes_do_not_replace_the_measure(stub, field, title):
    _check_shared(_report(stub=stub, title=title, field=field, unit="USD", party=True))


@pytest.mark.parametrize(
    "dates,title,extra",
    [
        (("2028", "2029"), "К оплате в валюте договора", False),
        (("2027", "2028"), "Прогноз расходов", False),
        (("2029", "2030"), "Alternative scenario", False),
        (("2025", "2026"), "К оплате в валюте договора", False),
        (("2031", "2032"), "Amount payable in contract currency", False),
        (("2031", "2032"), "Прогноз сумм в валюте контракта", False),
        (("2031", "2032"), "Прогноз сумм в валюте поставщика", False),
        (("2031", "2032"), "Forecast in supplier currency", False),
        (("2031", "2032"), "План платежей в валюте расчётов", False),
        (("2031", "2032"), "Alternative scenario", True),
    ],
)
def test_dependency_is_not_ownership_across_separate_tables(dates, title, extra):
    facts = _report(
        stub="Поставщик",
        field="Валюта договора",
        unit="USD",
        party=True,
        dates=dates,
        title=title,
        extra=extra,
    )
    for row, label, supplier in ((10, "Аренда", "АО Лёд"), (11, "Доставка", "ООО Берег")):
        left, right = facts[f"D{row}"][0], facts[f"M{row}"][0]
        assert left != right
        assert facts[f"D{row}"] == (left, label, "2028", "RUB", 1000, "900")
        assert facts[f"E{row}"] == (left, label, "2029", "RUB", 1000, "1200")
        assert facts[f"M{row}"] == (right, supplier, dates[0], "USD", 1, "12")
        assert facts[f"N{row}"] == (right, supplier, dates[1], "USD", 1, "13")


@pytest.mark.parametrize(
    "stub,field,title,expected",
    [
        ("Контрагент", "Валюта договора", "Прогноз, млн руб.", "RUB"),
        ("Name of the supplier", "Contract currency", "Forecast, EUR millions", "EUR"),
        ("Поставщик", "Валюта контракта", "Платежи, млн евро", "EUR"),
        ("Supplier name", "Currency of agreement", "Costs, USD million", "USD"),
    ],
)
def test_independent_amount_title_takes_precedence_over_contract(stub, field, title, expected):
    facts = _report(stub=stub, title=title, field=field, unit="USD", party=True)
    for row in (10, 11):
        assert facts[f"E{row}"][0] != facts[f"M{row}"][0]
        assert facts[f"E{row}"][2:] == ("2029", "RUB", 1000, "1200")
        assert facts[f"M{row}"][2:] == ("2031", expected, 1_000_000, "12")
        assert facts[f"N{row}"][2:] == ("2032", expected, 1_000_000, "13")


@pytest.mark.parametrize("level", [4, 6])
@pytest.mark.parametrize(
    "stub,field,title,currency,scale",
    [
        ("Контрагент", "Валюта договора", "Прогноз, млн руб.", "RUB", 1_000_000),
        ("Контрагент", "Валюта договора", "План в валюте расчётов", "USD", 1),
        ("Name of the supplier", "Contract currency", "Forecast, EUR millions", "EUR", 1_000_000),
        ("Supplier name", "Contract currency", "Forecast, RUB thousands", "RUB", 1000),
    ],
)
def test_contract_before_name_preserves_owner_and_measure(
    level, stub, field, title, currency, scale
):
    facts = _report(
        stub=stub,
        title=title,
        field=field,
        field_col="G",
        unit="USD",
        party=True,
        level=level,
    )
    if scale == 1000:
        _check_shared(facts)
        return
    for row, supplier in ((10, "АО Лёд"), (11, "ООО Берег")):
        key = facts[f"M{row}"][0]
        assert key != facts[f"E{row}"][0]
        assert facts[f"M{row}"] == (key, supplier, "2031", currency, scale, "12")
        assert facts[f"N{row}"] == (key, supplier, "2032", currency, scale, "13")


@pytest.mark.parametrize(
    "name,currency,scale",
    [
        ("Капвложения, тыс. руб.", "RUB", 1000),
        ("Погашение долга, млн евро", "EUR", 1_000_000),
        ("Provisions (USD)", "USD", 1),
        ("Debt repayments in EUR", "EUR", 1),
    ],
)
def test_business_label_in_unit_column_can_include_its_measure(name, currency, scale):
    facts = _report(field="Ед. изм.", unit=name)
    for row in (10, 11):
        key = facts[f"M{row}"][0]
        assert key != facts[f"E{row}"][0]
        assert facts[f"M{row}"] == (key, name, "2031", currency, scale, "12")
        assert facts[f"N{row}"] == (key, name, "2032", currency, scale, "13")


@pytest.mark.parametrize(
    "unit,currency,scale",
    [
        ("млн евро", "EUR", 1_000_000),
        ("в тыс. долл. США", "USD", 1000),
        ("USD in millions", "USD", 1_000_000),
        ("USD, mln", "USD", 1_000_000),
    ],
)
def test_measure_alone_needs_a_separate_name(unit, currency, scale):
    empty = _report(field="Unit", unit=unit)
    assert set(empty) == {"D10", "E10", "D11", "E11"}
    named = _report(field="Unit", unit=unit, party=True)
    assert named["M10"][1:] == ("АО Лёд", "2031", currency, scale, "12")


@pytest.mark.parametrize("stub", ["Резерв по поставщикам", "Supplier fees"])
def test_measure_named_after_party_is_still_a_measure(stub):
    facts = _report(
        stub=stub,
        title="Forecast",
        field="Contract currency",
        unit="USD",
        party=True,
    )
    assert facts["E10"][0] != facts["M10"][0]
    assert facts["M10"][2:] == ("2031", "USD", 1, "12")


@pytest.mark.parametrize("level", [6, 8])
@pytest.mark.parametrize("stub", ["Статья", "Item"])
def test_only_dates_move_down_across_empty_header_rows(stub, level):
    _check_shared(_report(stub=stub, level=level))


def test_a_started_body_is_not_empty_header_space():
    facts = _report(level=7, early=True)
    assert facts["E5"][1:] == ("Поставка сырья", "2029", "RUB", 1000, "620")
    assert facts["E10"][1:] == ("Аренда", "2029", "RUB", 1000, "1200")
    assert "M10" not in facts or facts["M10"][0] != facts["E10"][0]
