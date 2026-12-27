from __future__ import annotations

import pytest

from finance_context.context.measure import (
    _observed_numeric_formats,
    currency_code_from_text,
    parse_measure,
)
from finance_context.layout.params import unit_kind_from_text


def test_label_k_pound_is_money_gbp_thousands() -> None:
    measure = parse_measure(label="Revenue k£")
    assert measure.unit == "money"
    assert measure.currency == "GBP"
    assert measure.scale == "k"
    assert measure.display() == "k£"


def test_unit_cell_k_pound() -> None:
    measure = parse_measure(unit_text="k£", label="Maintenance")
    assert measure.unit == "money"
    assert measure.currency == "GBP"
    assert measure.scale == "k"


def test_dollar_format_is_money_usd_with_unknown_scale() -> None:
    measure = parse_measure(number_formats=['"$"#,##0'])
    assert measure.unit == "money"
    assert measure.currency == "USD"
    # A number format names the currency, not the multiplier of the stored amount.
    assert measure.scale is None


def test_pound_format_is_gbp() -> None:
    measure = parse_measure(number_formats=["[$£-809]#,##0"])
    assert measure.unit == "money"
    assert measure.currency == "GBP"


def test_percent_is_rate_not_years() -> None:
    measure = parse_measure(unit_text="%", label="Inflation per year")
    assert measure.unit == "rate"
    assert measure.display() == "%"


@pytest.mark.parametrize("text", ['Доля, "%"', r"Доля, \%", "Margin, %"])
def test_percent_in_text_labels_remains_a_rate(text: str) -> None:
    assert parse_measure(unit_text=text).unit == "rate"
    assert parse_measure(label=text).unit == "rate"


def test_years_duration() -> None:
    measure = parse_measure(unit_text="years", label="Concession Duration")
    assert measure.unit == "years"


def test_per_year_without_percent_is_rate() -> None:
    measure = parse_measure(label="Inflation per year")
    assert measure.unit == "rate"


def test_cyrillic_rub_aliases_are_rub() -> None:
    for text in ("руб", "РУБ", "руб.", "тыс. руб", "₽"):
        measure = parse_measure(unit_text=text)
        assert measure.unit == "money", text
        assert measure.currency == "RUB", text


def test_gbp_aliases() -> None:
    for text in ("£", "gbp", "GBP", "pound", "фунт", "£/year"):
        measure = parse_measure(unit_text=text)
        assert measure.unit == "money", text
        assert measure.currency == "GBP", text


def test_eur_aliases() -> None:
    for text in ("€", "eur", "EUR", "euro", "евро", "€/year"):
        measure = parse_measure(unit_text=text)
        assert measure.unit == "money", text
        assert measure.currency == "EUR", text


def test_usd_aliases() -> None:
    for text in ("$", "usd", "USD", "dollar", "долл", "доллар", "$/year"):
        measure = parse_measure(unit_text=text)
        assert measure.unit == "money", text
        assert measure.currency == "USD", text


def test_pound_per_year_is_money() -> None:
    measure = parse_measure(unit_text="£/year")
    assert measure.unit == "money"
    assert measure.currency == "GBP"


def test_currency_with_thousands_suffix_is_scaled_money() -> None:
    measure = parse_measure("EUR'000")
    assert (measure.unit, measure.currency, measure.scale) == ("money", "EUR", "k")


def test_scale_token_label_is_not_a_scaled_amount() -> None:
    measure = parse_measure(label="Thousand")
    assert measure.scale is None
    assert parse_measure(label="Million").scale is None
    assert parse_measure(label="Maintenance k£").scale == "k"


@pytest.mark.parametrize(("text", "expected"), [
    ("руб./USD", ("ratio", None, None, None)),
    ("руб/USD", ("ratio", None, None, None)),
    (" РУБ. / uSd ", ("ratio", None, None, None)),
    ("RUB/USD", ("ratio", None, None, None)),
    ("USD/RUB", ("ratio", None, None, None)),
    ("EUR/USD", ("ratio", None, None, None)),
    ("USD/руб.", ("ratio", None, None, None)),
    ("руб./т", ("price", "RUB", "unit", "т")),
    ("тыс. руб./т", ("price", "RUB", "k", "т")),
    ("долл./барр.", ("price", "USD", "unit", "барр.")),
    ("руб. за тонну", ("price", "RUB", "unit", "тонну")),
    ("руб./кВт·ч", ("price", "RUB", "unit", "квт·ч")),
    ("EUR/паллету", ("price", "EUR", "unit", "паллету")),
    ("$/фунт", ("price", "USD", "unit", "фунт")),
    ("USD/pound", ("price", "USD", "unit", "pound")),
    ("USD/£", ("ratio", None, None, None)),
    ("тыс. USD", ("money", "USD", "k", None)),
    ("RUB ths.", ("money", "RUB", "k", None)),
    ("THS EUR", ("money", "EUR", "k", None)),
    ("млн долл.", ("money", "USD", "m", None)),
    ("USD m", ("money", "USD", "m", None)),
    ("руб.", ("money", "RUB", "unit", None)),
    ("руб", ("money", "RUB", "unit", None)),
    ("тыс. руб.", ("money", "RUB", "k", None)),
    ("RUB, млн", ("money", "RUB", "m", None)),
])
def test_currency_unit_cell(text, expected) -> None:
    from finance_context.layout.units import is_unit_text

    measure = parse_measure(text)
    assert (measure.unit, measure.currency, measure.scale, measure.per) == expected
    assert is_unit_text(text)
    assert unit_kind_from_text(text) == expected[0]


@pytest.mark.parametrize(("text", "scale"), [("руб./год", "unit"), ("тыс. руб. в месяц", "k")])
def test_period_amount_keeps_scale(text, scale) -> None:
    measure = parse_measure(text)
    assert (measure.unit, measure.currency, measure.scale) == ("money", "RUB", scale)


@pytest.mark.parametrize("period", [
    "г", "г.", "кв", "кв.", "квартал", "полг.", "полугодие", "сут", "сут.",
    "q", "Qtr", "qtr.", "quarter", "yr.", "month", "год.", "quarter.", "p.a.",
    "кварт.", "кварт", "полуг.", "полугод.", "неделю", "суток", "фин. год",
    "FY", "f.y.", "fiscal year", "mth", "mths.", "half-year", "half‑year",
    "half year", "fortnight", "quarterly", "monthly", "wk.", "декаду", "декады",
    "biweek", "bi-week", "biweekly", "fortnights", "bi‑monthly",
])
def test_period_is_not_a_price_denominator(period) -> None:
    from finance_context.layout.units import is_unit_text

    for numerator, currency, scale in [("тыс. руб.", "RUB", "k"), ("USD", "USD", "unit")]:
        text = f"{numerator}/{period}"
        assert is_unit_text(text)
        assert unit_kind_from_text(text) == "money"
        measure = parse_measure(text)
        assert (measure.unit, measure.currency, measure.scale, measure.per) == (
            "money", currency, scale, None,
        )


@pytest.mark.parametrize("text", [
    "руб./кв. м", "руб./кВт·ч", "USD/sq. m", "EUR/m²", "USD/quarter-pound",
    "тыс. руб./ед. продукции", "EUR per tonne",
])
def test_period_prefix_does_not_consume_a_physical_denominator(text) -> None:
    assert unit_kind_from_text(text) == "price"
    measure = parse_measure(text)
    assert measure.unit == "price" and measure.per


@pytest.mark.parametrize(("unit", "label", "scale"), [
    ("руб.", "Оплата за 13 тыс. упаковок", "unit"),
    ("USD", "Settlement for 4 million shares", "unit"),
    ("млн руб.", "Взнос за 6 тыс. ед.", "m"),
    ("EUR thousands", "Delivery of 3 billion parts", "k"),
    (None, "Расходы на 7 млн изделий, тыс. руб.", "k"),
    (None, "Orders for 3 billion pieces, USD millions", "m"),
    (None, "Баланс на 2027 тыс. руб.", "k"),
    (None, "Cost allocation, thousands", "k"),
])
def test_quantity_in_label_does_not_set_the_amount_scale(unit, label, scale):
    assert parse_measure(unit, label).scale == scale


@pytest.mark.parametrize("text", ["руб./", "н/д", "Доход USD / расходы", "Продажи за год"])
def test_incomplete_or_non_unit_cell(text) -> None:
    from finance_context.layout.units import is_unit_text

    assert not is_unit_text(text)
    assert parse_measure(text).unit not in {"ratio", "price"}


@pytest.mark.parametrize("text", ["RUB months", "USD thsX", "ths."])
def test_thousands_abbreviation_needs_currency_and_whole_word(text) -> None:
    from finance_context.layout.units import is_unit_text

    assert not is_unit_text(text)
    assert parse_measure(text).scale != "k"


def test_currency_per_energy_is_a_price() -> None:
    measure = parse_measure("EUR/MWh")
    assert (measure.unit, measure.currency, measure.per) == ("price", "EUR", "MWh")
    assert measure.display() == "€/MWh"


def test_multiple_and_date_units() -> None:
    assert parse_measure("x").unit == "ratio"
    assert parse_measure("Date").unit == "date"
    assert parse_measure("#").unit == "count"
    assert parse_measure("№").unit == "count"
    assert unit_kind_from_text("#") == "count"
    assert unit_kind_from_text("№") == "count"


def test_months_per_year_is_a_count_not_a_rate() -> None:
    assert parse_measure(None, "Months per year").unit == "count"


def test_index_and_per_annum_captions_are_cell_units() -> None:
    from finance_context.layout.params import is_unit_text

    assert is_unit_text("MWh p.a.")
    assert is_unit_text("MWh pa")
    assert is_unit_text("MWh per annum")
    assert is_unit_text("%p.a.")
    assert is_unit_text("Index")
    assert is_unit_text("INDEX")
    assert not is_unit_text("Base Index")
    assert not is_unit_text("p.a.")
    assert parse_measure("MWh p.a.").unit == "count"
    assert parse_measure("EUR p.a.").unit == "money"
    assert parse_measure("% p.a.").unit == "rate"
    assert parse_measure("Index").unit == "ratio"
    assert parse_measure("Base Index").unit is None
    assert parse_measure("MWh p.a.", number_formats=["0.00%"]).unit == "count"
    assert unit_kind_from_text("MWh p.a.") == "count"
    assert unit_kind_from_text("Index") == "ratio"
    assert unit_kind_from_text("years") == "count"
    assert parse_measure("EUR/MWh").unit == "price"
    assert parse_measure("#").unit == "count"


@pytest.mark.parametrize(
    ("unit_text", "scale"),
    [
        ("тыс. руб.", "k"),
        ("тыс.руб.", "k"),
        ("млн руб.", "m"),
        ("млн. руб.", "m"),
        ("млрд руб.", "bn"),
        ("руб.", "unit"),
        ("₽", "unit"),
        ("тыс. ₽", "k"),
        ("млн ₽", "m"),
        ("тыс.р.", "k"),
        ("млн.р.", "m"),
        ("т. руб.", "k"),
        ("т.р.", "k"),
        ("тысячи руб.", "k"),
        ("тысяч рублей", "k"),
        ("р.", "unit"),
    ],
)
def test_rub_unit_cell_is_money_with_its_scale(unit_text: str, scale: str) -> None:
    measure = parse_measure(unit_text=unit_text, label="Выручка")
    assert (measure.unit, measure.currency, measure.scale) == ("money", "RUB", scale)


@pytest.mark.parametrize(
    ("label", "scale"),
    [
        ("Выручка, тыс. руб.", "k"),
        ("Выручка (млн руб.)", "m"),
        ("Выручка, млрд ₽", "bn"),
        ("Выручка, руб.", "unit"),
    ],
)
def test_rub_label_is_money_with_its_scale(label: str, scale: str) -> None:
    measure = parse_measure(label=label)
    assert (measure.unit, measure.currency, measure.scale) == ("money", "RUB", scale)


def test_rub_unit_cell_scale_beats_a_plain_label() -> None:
    measure = parse_measure(unit_text="тыс. руб.", label="Выручка, руб.")
    assert measure.scale == "k"


@pytest.mark.parametrize(
    ("fmt", "code"),
    [
        ("[$₽-419]# ##0", "RUB"),
        ("# ##0,00 [$руб.-419]", "RUB"),
        ("[$RUB] #,##0", "RUB"),
        ("[$USD] #,##0", "USD"),
        ("[$$-409]#,##0", "USD"),
        ("[$£-809]#,##0", "GBP"),
        ("[$€-x-euro2] #,##0", "EUR"),
        ('"$"#,##0', "USD"),
        ('#,##0.00"р."', "RUB"),
        ("[$-419]# ##0", None),
        ("[$-F800]dddd, mmmm dd, yyyy", None),
    ],
)
def test_currency_code_reads_the_symbol_of_a_format_tag(fmt: str, code: str | None) -> None:
    assert currency_code_from_text(fmt) == code


def test_locale_only_format_tag_is_not_money() -> None:
    measure = parse_measure(number_formats=["[$-419]# ##0"])
    assert (measure.unit, measure.currency) == (None, None)


@pytest.mark.parametrize("label", ["Тысяча", "Миллион", "Миллиард"])
def test_russian_multiplier_label_is_not_a_scaled_amount(label: str) -> None:
    assert parse_measure(label=label).scale is None


@pytest.mark.parametrize("label", ["тысячная доля", "миллиардный", "миллионер", "Стоимость труб"])
def test_word_built_on_a_multiplier_is_not_a_scale(label: str) -> None:
    assert parse_measure(label=label).scale is None


@pytest.mark.parametrize("label", [
    "Выручка, не в тыс. руб.", "В рублях (не в тысячах)", "Revenue, USD not in thousands",
    "Income, not in RUB ths.", "В долларах, не в млн долл.",
])
def test_negated_denomination_does_not_multiply(label) -> None:
    from finance_context.layout.units import is_measure_value

    assert parse_measure(label=label).scale in {None, "unit"}
    assert not is_measure_value(label)


@pytest.mark.parametrize("cell", [
    "не в тыс. руб.", "not in thousands", "не в тыс.руб.", "не в тысячах (без НДС)",
    "not in thousands (ex. VAT)",
])
def test_negated_scale_is_only_a_veto_in_a_unit_field(cell) -> None:
    from finance_context.layout.units import is_measure_value, is_unit_text

    assert is_measure_value(cell)
    assert not is_unit_text(cell)
    assert parse_measure(cell).scale is None


def test_rub_label_in_thousands_phrase_is_scaled() -> None:
    measure = parse_measure(label="Выручка, в тысячах рублей")
    assert (measure.unit, measure.currency, measure.scale) == ("money", "RUB", "k")


@pytest.mark.parametrize(
    ("text", "currency", "scale"),
    [
        ("RURm", "RUB", "m"),
        ("rurm", "RUB", "m"),
        ("RUR", "RUB", "unit"),
        ("RUBm", "RUB", "m"),
        ("mRUB", "RUB", "m"),
        ("RUB m", "RUB", "m"),
        ("RUB mn", "RUB", "m"),
        ("RUB'000", "RUB", "k"),
        ("USDm", "USD", "m"),
        ("USD bn", "USD", "bn"),
        ("mUSD", "USD", "m"),
        ("GBPm", "GBP", "m"),
        ("EURk", "EUR", "k"),
        ("EUR k", "EUR", "k"),
        ("CHF", "CHF", "unit"),
        ("TRYm", "TRY", "m"),
        ("mTRY", "TRY", "m"),
    ],
)
def test_iso_currency_with_scale_suffix_or_prefix(text: str, currency: str, scale: str) -> None:
    measure = parse_measure(unit_text=text)
    assert (measure.unit, measure.currency, measure.scale) == ("money", currency, scale)


@pytest.mark.parametrize(
    "text",
    [
        "from",
        "summary",
        "margin",
        "% Margin",
        "try again",
        "CAPEX",
        "Value upside",
        "all",
        "pen",
        "cup",
        "top",
        "mad",
        "gel",
        "sos",
        "cop",
        "Cash Flow Summary",
        "CF from Operations",
        "CF from Investing Activities",
    ],
)
def test_ordinary_words_are_not_iso_currencies(text: str) -> None:
    measure = parse_measure(label=text)
    assert measure.currency is None
    assert measure.scale is None


def test_margin_after_a_currency_code_is_not_a_millions_suffix() -> None:
    measure = parse_measure(label="RUB margin")
    assert (measure.currency, measure.scale) == ("RUB", "unit")


def test_a_number_glued_to_a_currency_code_is_not_a_thousands_scale() -> None:
    measure = parse_measure(unit_text="1000 USD")
    assert (measure.currency, measure.scale) == ("USD", "unit")


def test_currency_is_read_once_for_a_label(monkeypatch: pytest.MonkeyPatch) -> None:
    import finance_context.context.measure as measure

    calls: list[str | None] = []
    original = measure.currency_code_from_text

    def spy(text: str | None) -> str | None:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(measure, "currency_code_from_text", spy)
    plain = parse_measure(label="Maintenance cost line")
    assert plain.unit is None
    assert plain.currency is None
    scaled = parse_measure(label="Total EUR mn")
    assert (scaled.unit, scaled.currency, scaled.scale) == ("money", "EUR", "m")
    assert calls == ["Maintenance cost line", "Total EUR mn"]


def test_iso_unit_caption_is_unit_text() -> None:
    from finance_context.layout.units import is_unit_text, unit_kind_from_text

    assert is_unit_text("RURm")
    assert is_unit_text("RUR")
    assert is_unit_text("USD bn")
    assert is_unit_text("mRUB")
    assert unit_kind_from_text("RURm") == "money"
    assert not is_unit_text("Cash Flow Summary")
    assert not is_unit_text("% Margin")
    assert not is_unit_text("try again")


@pytest.mark.parametrize(
    ("code", "cached", "expected"),
    [
        (r'0.00 ₽\;;0.00 $;@" USD"', "0", (r"0.00 ₽\;",)),
        ('0.00 ₽" @ ";"0.00 $";0.00 €', "-1", ('"0.00 $"',)),
        ('0.00 ₽;@" USD"', "-1", ("0.00 ₽",)),
        ('0.00 ₽;@', "текст", ()),
        ('@', "1", ()),
        ('0.00 ₽;0.00 $;', "0", ("",)),
        ('[>=1E3]0.00 $;[<0]0.00 €;0.00 ₽', "1000", ("[>=1E3]0.00 $",)),
        ('[>=1E3]0.00 $;[<0]0.00 €;0.00 ₽', "999", ("0.00 ₽",)),
        ('[>100]0.00 $;0.00 ₽', "2", ("0.00 ₽",)),
        ('[$₽-419]0.00', None, ()),
    ],
)
def test_only_applicable_numeric_format_sections_are_evidence(
    code: str, cached: str | None, expected: tuple[str, ...]
) -> None:
    assert _observed_numeric_formats(code, cached) == expected
