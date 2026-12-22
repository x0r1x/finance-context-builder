from __future__ import annotations

import pytest

from finance_context.context.assemble import _resolved_hints
from finance_context.layout.models import LayoutRow


@pytest.mark.parametrize("fmt", ['0" руб./т"', '0" USD/RUB"', '0" TRY/GEL"', '0" дней"'])
def test_non_money_format_stops_copy_even_without_a_published_row(fmt: str) -> None:
    from finance_context.context.copy_units import copy_cell_accepts

    cache = {"number_format": fmt, "cached_value": "12"}
    assert not copy_cell_accepts([], cache, "RUB", "k", 1000)
    cache["number_format"] = '0" RUB";' + fmt
    assert copy_cell_accepts([], cache, "RUB", "k", 1000)


@pytest.mark.parametrize("caption", [None, "руб."])
def test_currency_pair_keeps_its_denominator(caption: str | None) -> None:
    hints = _resolved_hints(
        LayoutRow(row=8, label="Курс USD/RUB", kind="fact"),
        caption, unit_from_cell=caption, number_formats=[('0" RUB"', "90")],
        report_unit="тыс. руб.",
    )
    assert (hints.unit, hints.currency, hints.scale) == ("ratio", None, None)


@pytest.mark.parametrize(("cell", "expected"), [
    ("руб./USD", ("ratio", None, None, None)),
    ("руб. за тонну", ("price", "RUB", "unit", "тонну")),
])
def test_local_compound_unit_outranks_money(cell, expected):
    hints = _resolved_hints(
        LayoutRow(row=8, label="Сумма, млн EUR", kind="fact"),
        "тыс. руб.", unit_from_cell=cell, number_formats=[('0" USD"', "90")],
    )
    assert (hints.unit, hints.currency, hints.scale, hints.unit_per) == expected


def test_percent_unit_is_a_rate() -> None:
    row = LayoutRow(row=8, label="Inflation per year (costs) from beginning of concession")
    hints = _resolved_hints(row, "%", unit_from_cell="%")
    assert hints.unit == "rate"


def test_index_unit_is_a_ratio_and_percent_stays_a_rate() -> None:
    index = LayoutRow(row=172, label="CPI", kind="fact")
    index_hints = _resolved_hints(index, "Index", unit_from_cell="Index")
    assert index_hints.unit == "ratio"
    rate = LayoutRow(row=165, label="CPI", kind="fact")
    rate_hints = _resolved_hints(rate, "%", unit_from_cell="%")
    assert rate_hints.unit == "rate"


def test_percent_format_replaces_only_a_money_caption() -> None:
    generation = LayoutRow(row=351, label="Net generation", kind="fact")
    energy = _resolved_hints(
        generation, "MWh p.a.", unit_from_cell="MWh p.a.", number_formats=[("0.00%", "0.1")]
    )
    assert energy.unit == "count"
    revenue = LayoutRow(row=10, label="Revenue", kind="fact")
    money = _resolved_hints(
        revenue, "EUR'000", unit_from_cell="EUR'000", number_formats=[("0.00%", "0.1")]
    )
    assert money.unit == "rate"


def test_named_format_scale_blocks_a_different_report_banner() -> None:
    row = LayoutRow(row=12, label="Отчёт с форматом другого масштаба", kind="fact")
    conflict = _resolved_hints(
        row,
        number_formats=[('0.00"млн руб."', "2"), ("General", "3")],
        report_unit="тыс. руб.",
    )
    assert (conflict.unit, conflict.currency, conflict.scale) == ("money", "RUB", None)
    same = _resolved_hints(
        LayoutRow(row=9, label="Долг", kind="fact"),
        number_formats=[('0.00 "тыс. руб."', "2")],
        report_unit="тыс. руб.",
    )
    assert (same.unit, same.currency, same.scale) == ("money", "RUB", "k")
    bare = _resolved_hints(
        LayoutRow(row=9, label="Долг", kind="fact"),
        number_formats=[("General", "2")],
        report_unit="тыс. руб.",
    )
    assert (bare.unit, bare.currency, bare.scale) == ("money", "RUB", "k")


def test_k_pound_in_label_sets_money_gbp() -> None:
    row = LayoutRow(row=10, label="Revenue k£", kind="fact")
    hints = _resolved_hints(row, unit_from_cell=None)
    assert hints.unit == "money"
    assert hints.currency == "GBP"
    assert hints.scale == "k"



@pytest.mark.parametrize(
    ("label", "caption", "unit_cell", "formats", "expected"),
    [
        ("Capital expenditure, thousands", None, None, ["0.00 $"], ("money", "USD", "k", None)),
        ("Generation tariff, £/MWh", None, None, ["0.00 £"], ("price", "GBP", "unit", "MWh")),
        ("Выручка, руб.", "млн руб.", None, ["0.00 ₽"], ("money", "RUB", "m", None)),
        ("Выручка, руб.", "млн руб.", "млн руб.", ["0.00 ₽"], ("money", "RUB", "m", None)),
        ("Инфляция, RUB", "%", "%", ["General"], ("rate", "RUB", None, None)),
        ("Operating costs", "млн руб.", None, ["0.00%"], ("rate", None, None, None)),
        ("Выручка, USDm", "тыс. руб.", None, ["0.00 $", "0.00 ₽"], ("money", "USD", "m", None)),
        ("Generation tariff, £/MWh", "USDm", None, ["0.00 £", "0.00 $"],
         ("price", "GBP", "unit", "MWh")),
        ("Выручка, USDm", "руб.", "руб.", ["0.00 $", "0.00 ₽"], ("money", "RUB", "unit", None)),
    ],
)
def test_row_authority_preserves_compatible_composition(
    label: str,
    caption: str | None,
    unit_cell: str | None,
    formats: list[str],
    expected: tuple[str, str | None, str | None, str | None],
) -> None:
    hints = _resolved_hints(
        LayoutRow(row=15, label=label, kind="fact"),
        caption,
        unit_from_cell=unit_cell,
        number_formats=[(fmt, "2") for fmt in formats],
    )
    assert (hints.unit, hints.currency, hints.scale, hints.unit_per) == expected


PAIR_CASES = [
    ("USD/RUB", "ratio"), ("Обменный курс EUR / USD", "ratio"),
    ("USD/CHF average", "ratio"), ("Exchange rate CHF/USD", "ratio"),
    ("Курс USD/RUB на конец периода", "ratio"), ("USD/RUB на конец года", None),
    ("Средний курс USD/RUB за год", "ratio"), ("Курс USD/RUB, прогноз", "ratio"),
    ("USD/RUB (ЦБ)", None), ("Валютный курс USD/RUB", "ratio"),
    ("Прогноз курса USD/RUB", None), ("EUR/USD forecast", None),
    ("USD/RUB exchange rate, end of period", "ratio"),
    ("Расчётный курс CAD / JPY на дату выдачи", "ratio"),
    ("Курс рубля к доллару (eop USD/BYR)", "ratio"), ("TRY/JPY", "ratio"),
    ("Резерв по USD/BYR", None), ("Корректировка CHF/GEL", None),
    ("FX rate GBP/CHF", "ratio"), ("Переоценка USD/RUB", None),
    ("Доход по EUR / USD за год", None), ("USD/CHF valuation", None),
    ("Exchange rate differences USD/RUB", None), ("Доход за курс USD/RUB", None),
    ("USD/RUB exchange rate differences", None), ("Маржа EUR/GBP (FX)", None),
    ("Резерв по CNY/KZT", None), ("AUD/NZD hedge", None),
]


@pytest.mark.parametrize(("label", "kind"), PAIR_CASES)
@pytest.mark.parametrize("banner", [None, "млн EUR"])
def test_pair_requires_local_evidence(label, kind, banner):
    hints = _resolved_hints(
        LayoutRow(row=8, label=label, kind="fact"), banner, report_unit="тыс. руб.",
    )
    assert (hints.unit, hints.currency, hints.scale) == (kind, None, None)


@pytest.mark.parametrize(("suffix", "cell", "fmt", "currency", "scale"), [
    (", тыс. руб.", None, "General", "RUB", "k"),
    ("", "млн USD", "General", "USD", "m"),
    ("", None, '0" EUR"', "EUR", None),
])
def test_local_pair_amount(suffix, cell, fmt, currency, scale):
    hints = _resolved_hints(
        LayoutRow(row=8, label="Переоценка USD/RUB" + suffix, kind="fact"),
        cell or "млрд руб.", unit_from_cell=cell, number_formats=[(fmt, "90")],
        report_unit="тыс. руб.",
    )
    assert (hints.unit, hints.currency, hints.scale) == ("money", currency, scale)
