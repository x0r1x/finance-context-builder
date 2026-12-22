from __future__ import annotations

import pytest

from finance_context.context.assemble import _resolved_hints
from finance_context.layout.models import LayoutRow


@pytest.mark.parametrize("fmt", ['0" руб./т"', '0" USD/RUB"', '0" дней"'])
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


@pytest.mark.parametrize("label", [
    "Переоценка USD/RUB", "Доход по EUR / USD за год", "USD/CHF valuation",
    "Exchange rate differences USD/RUB", "Доход за курс USD/RUB",
])
def test_pair_inside_amount_does_not_name_its_currency(label):
    hints = _resolved_hints(
        LayoutRow(row=8, label=label, kind="fact"), None, report_unit="тыс. руб.",
    )
    assert (hints.unit, hints.currency, hints.scale) == ("money", "RUB", "k")


@pytest.mark.parametrize("label", [
    "USD/RUB", "Обменный курс EUR / USD", "USD/CHF average", "Exchange rate CHF/USD",
])
def test_rate_caption_with_currency_pair(label):
    hints = _resolved_hints(
        LayoutRow(row=8, label=label, kind="fact"), None, report_unit="тыс. руб.",
    )
    assert (hints.unit, hints.currency, hints.scale) == ("ratio", None, None)
