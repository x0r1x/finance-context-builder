"""Standalone reporting fields are local to the table they govern."""

import pytest
from tests.helpers.pipeline_api import published_rows
from tests.helpers.xlsx import CellSpec, SheetSpec

from finance_context.excel.a1 import parse_addr


def _text(addr, value):
    return CellSpec(addr, value, type="inlineStr")


def _publish(tmp_path, extra, *, en=False, generic=False, flags=False, merged=False):
    item, unit = ("E", "D") if en else ("D", "E")
    label, measure = ("Item", "Unit") if en else ("Статья", "Ед. изм.")
    caption = ("Year" if en else "Год") if generic else ("Reporting year" if en else "Отчётный год")
    cells = [
        _text("I5", caption),
        _text(item + "6", label),
        _text(unit + "6", measure),
        CellSpec("J6", "2032"),
        _text(item + "10", "Sales" if en else "Выручка"),
        _text(unit + "10", "USD" if en else "тыс. руб."),
        CellSpec("J10", "732"),
        _text(item + "13", "Rent" if en else "Аренда"),
        CellSpec("J13", "366", formula="J10/2"),
        *extra,
    ]
    if flags:
        cells.extend(
            [
                _text(item + "7", "Actual" if en else "Факт"),
                _text(item + "8", "Plan" if en else "Прогноз"),
                CellSpec("J7", "1"),
                CellSpec("J8", "0"),
            ]
        )
    cells.sort(key=lambda cell: parse_addr(cell.addr)[::-1])
    merges = ["I5:J5"] + (["C2:L2"] if merged else [])
    rows = published_rows(tmp_path, SheetSpec("Report", cells, merges=merges))
    return {
        o["source"]["cell"]: (
            row["label"],
            o["value"],
            o["unit"].get("currency"),
            o["scale_factor"],
            (o.get("formula") or {}).get("text"),
        )
        for row, obs in rows
        for o in obs
        if o["period_id"] == "2032" and o["value"] is not None
    }


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize(
    "prefix", ["count", "amount", "unqualified", "old_measure", "dash", "dated_label"]
)
def test_continue_after_unproven_header(tmp_path, en, prefix):
    extra = [CellSpec("J1" if prefix == "amount" else "A1", "100")]
    if prefix not in {"count", "amount"}:
        extra = [
            _text("D1", "Item"),
            _text("E1", "Unit"),
            CellSpec("J1", "2019"),
            _text("D2", "Расходы за июнь" if prefix == "dated_label" else "Legacy"),
            _text("E2", "USD"),
            _text("J2", "—")
            if prefix == "dash"
            else CellSpec("J2", "2010" if prefix == "old_measure" else "900"),
        ]
    facts = _publish(tmp_path, extra, en=en)
    assert facts["J10"] == (
        ("Sales", "732", "USD", 1, None) if en else ("Выручка", "732", "RUB", 1000, None)
    )
    assert facts["J13"][-1] == "J10/2"
    assert "J2" not in facts


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize(
    "title",
    [
        "Results for Q1 2032",
        "Итоги за 9 месяцев 2032 года",
        "June sales",
        "Результаты за 9 мес.",
        "Revenue for 6 mos.",
        "TTM",
        "Баланс за 2030 год",
        "Год открытия",
        "Year of issue",
        "01.01–30.06",
    ],
)
def test_temporal_scope_is_independent_of_merge(tmp_path, title, merged):
    facts = _publish(
        tmp_path,
        [_text("C2", title)],
        en=title.isascii(),
        flags=True,
        generic=title in ("Год открытия", "Year of issue"),
        merged=merged,
    )
    assert "J10" not in facts


@pytest.mark.parametrize("cell", ["C11", "D11", "G11", "K11"])
@pytest.mark.parametrize(
    "title,stop",
    [
        ("Q2 results", True),
        ("Итоги за полугодие", True),
        ("Примечание: сумма за II квартал", False),
    ],
)
def test_new_section_outside_the_name_field(tmp_path, cell, title, stop):
    facts = _publish(tmp_path, [_text(cell, title)], en=title.isascii())
    assert "J10" in facts
    assert ("J13" not in facts) == stop


@pytest.mark.parametrize("addr", ["B2", "G2", "K2"])
def test_standalone_quarter_at_an_offset(tmp_path, addr):
    facts = _publish(tmp_path, [_text(addr, "Q3 2032")])
    assert "J10" not in facts


def test_two_proven_years_are_not_a_standalone_report(tmp_path):
    extra = [
        _text("J1", "Reporting year"),
        _text("D2", "Item"),
        _text("E2", "Unit"),
        CellSpec("J2", "2029"),
        _text("D3", "Fees"),
        CellSpec("J3", "101"),
    ]
    assert not _publish(tmp_path, extra)


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize(
    "title,stop",
    [
        ("1) Q2 results", True),
        ("1. Итоги за II квартал 2032", True),
        ("Справочно: Прогноз на 2033 год", True),
        ("Результаты за 6 мес.", True),
        ("[1] Note: closing rate for Q2", False),
    ],
)
def test_section_with_unit_outside_label_column(tmp_path, title, stop, en):
    unit = _text("D11" if en else "E11", "USD" if en else "тыс. руб.")
    facts = _publish(tmp_path, [_text("C11", title), unit], en=en)
    assert "J10" in facts
    assert ("J13" not in facts) == stop


@pytest.mark.parametrize("caption,annual", [("Year chosen", True), ("Q3 results", False)])
def test_side_field_and_selected_window(tmp_path, caption, annual):
    facts = _publish(tmp_path, [_text("L4", caption), _text("B4", "Plan")])
    assert ("J10" in facts) == annual
