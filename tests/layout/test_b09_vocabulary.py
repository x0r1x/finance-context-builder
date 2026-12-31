"""The producer version binds codes, exact spelling and the price grammar."""

import pytest

from finance_context.layout.measure_evidence_units import (
    VERSION,
    Code,
    Unit,
    caption,
    numeric_format,
)


@pytest.mark.parametrize("text,family,code,scale", [
    ("USD", "currency", "USD", None),
    ("  ЕДИНИЦА расчета: тыс. руб.  ", "currency", "RUB", 1000),
    ("Стоимость, млн. руб.", "currency", "RUB", 1_000_000),
    ("Платежи, млрд рублей", "currency", "RUB", 1_000_000_000),
    ("Stored in CHF", "currency", "CHF", 1),
    ("USD in units", "currency", "USD", 1),
    ("EUR ×1", "currency", "EUR", 1),
    ("CADm", "currency", "CAD", 1_000_000),
    ("т", "physical", "t", None),
    ("кВт-ч", "physical", "kWh", None),
    ("кв. м", "physical", "m2", None),
    ("тыс. шт.", "count", "piece", 1000),
    ("pallets", "count", "pallet", None),
    ("%", "one", "1", None),
])
def test_versioned_spelling(text, family, code, scale):
    assert VERSION == "fcb.measure/1"
    parsed, _ = caption(text)
    assert parsed.unit == Unit(Code(family, code))
    assert parsed.scale == scale


@pytest.mark.parametrize("text", [
    "usd", "Usd", "ABC", "XYZ", "RUR", "USDT", "kwh", "mwh", "USD/CHF",
    "USD/1", "kg/m2", "piece/kg", "EUR/GBP/kg", "USD/", "/piece",
    "USD, EUR", "тыс. руб., EUR", "Price in USD", "about GBP", "Q3USD",
    "Note: amounts, EUR", "примечание — итого, руб.", "Справочно: USD",
    "Not in use, GBP", "Без учёта пошлины, EUR", "Налог не начислен, тыс. руб.",
    "Котировка, RUB", "FX quote, USD", "Exchange rate, EUR", "Курсом ЦБ, руб.",
])
def test_no_false_reading(text):
    assert caption(text)[0] is None


def test_families_and_price_operands():
    for family, code in [("physical", "USD"), ("currency", "usd"), ("currency", "AAA"),
                         ("count", "m"), ("one", "%"), ("price", "USD")]:
        with pytest.raises(ValueError):
            Code(family, code)
    currency = Code("currency", "EUR")
    energy = Code("physical", "MWh")
    count = Code("count", "crate")
    one = Code("one", "1")
    assert caption("EUR per crate")[0].unit == Unit(currency, count)
    assert caption("EUR / МВт·ч")[0].unit == Unit(currency, energy)
    for top in [one, currency, energy, count]:
        for bottom in [one, currency, energy, count]:
            if top == currency and bottom in {count, energy}:
                continue
            with pytest.raises(ValueError):
                Unit(top, bottom)


@pytest.mark.parametrize("fmt,value,code,divisor", [
    ('[>=1000]#,##0, "USD";0 "EUR"', "1000", "USD", 1000),
    ('[>=1000]#,##0, "USD";0 "EUR"', "999", "EUR", 1),
    ('[$GBP-809]#,##0.0,,', "-1", "GBP", 1_000_000),
    ('[Blue]0,,,"RUB"', "35", "RUB", 1_000_000_000),
    ('0 "USD";[Red](0, "CAD");0 "CHF"', "-21", "CAD", 1000),
    ('0 "USD";[Red](0, "CAD");0 "CHF"', "0", "CHF", 1),
    ('0 "usd"', "1", None, 1),
    ('0 "Note: USD"', "21", None, 1),
    ('0 "foo, bar"', "21", None, 1),
    ('0 ","', "3", None, 1),
    (r"0\,", "3", None, 1),
    ("0%", "0.25", "1", None),
    ("General", "2", None, None),
    ("@", "42", None, None),
    ("0,,,,", "2", None, 1_000_000_000_000),
    ("0,,,,,", "2", None, None),
])
def test_only_active_format_evidence(fmt, value, code, divisor):
    unit, actual = numeric_format(fmt, value)
    assert actual == divisor
    assert (unit.numerator.code if unit else None) == code
