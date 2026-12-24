"""Public evidence for split calendars and cross-table dependencies."""

from itertools import product

import pytest
from tests.helpers.pipeline_api import published_rows
from tests.helpers.xlsx import CellSpec, SheetSpec

from finance_context.excel.a1 import parse_addr


def _text(addr, value):
    return CellSpec(addr, value, type="inlineStr")


def _bands(en, swap, variant):
    item, unit = ("Item", "Unit") if en else ("Показатель", "Ед. изм.")
    labels = ("Revenue", "Expenses") if en else ("Выручка", "Расходы")
    name, measure = ("C", "B") if swap else ("B", "C")
    cells = [
        _text("B1", "Operating costs" if en else "Расчёт затрат"),
        _text(name + "3", item),
        _text(measure + "3", unit),
        CellSpec("E3", "2025"),
        CellSpec("F3", "2026"),
        _text("I3", item),
        CellSpec("L3", "2027"),
        CellSpec("M3", "2028"),
    ]
    merges = ["B1:M1"]
    if variant == "local_unit":
        cells.append(_text("K3", unit))
    if variant == "nested":
        cells += [_text("B2", "Actual"), _text("I2", "Projection")]
        merges += ["B2:F2", "I2:M2"]
    for row, label in enumerate(labels, 5):
        ref = 11 - row if variant == "cross" else row
        formula = f"$F{ref}+$F{ref}" if swap else f"F{ref}*2"
        cells += [
            _text(f"{name}{row}", label),
            _text(f"{measure}{row}", "USD" if en else "тыс. руб."),
            CellSpec(f"E{row}", str(10 + row - 5)),
            CellSpec(f"F{row}", str(20 + row - 5)),
            CellSpec(f"L{row}", str(2 * (15 + ref)), formula=formula),
            CellSpec(f"M{row}", str(2 * (15 + ref) + 1), formula=f"L{row}+1"),
        ]
        if variant in ("local_unit", "indented", "named"):
            col = "J" if variant == "indented" else "I"
            cells.append(_text(f"{col}{row}", f"Reserve {row}"))
        if variant == "local_unit":
            cells.append(_text(f"K{row}", "тыс. руб." if en else "USD"))
    return SheetSpec("Plan", cells, merges=merges), labels


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("variant", ["shared", "nested", "named", "indented", "local_unit"])
def test_row_sources_and_owners(tmp_path, en, swap, variant):
    book, labels = _bands(en, swap, variant)
    rows = published_rows(tmp_path, book)
    shared = variant in ("shared", "nested")
    # Section titles can have their own empty slots. Include every observation
    # on either business row, even empty, mislabelled or duplicate sources.
    rows = [
        (item, obs)
        for item, obs in rows
        if any(parse_addr(o["source"]["cell"])[1] in (5, 6) for o in obs)
    ]
    actual = [
        (
            o["source"]["sheet"],
            o["source"]["cell"],
            item["label"],
            o["period_id"],
            o["value"],
            (o.get("formula") or {}).get("text"),
        )
        for item, observations in rows
        for o in observations
    ]
    expected = []
    for row, label in enumerate(labels, 5):
        right = label if shared else f"Reserve {row}"
        first = f"$F{row}+$F{row}" if swap else f"F{row}*2"
        expected += [
            ("Plan", f"E{row}", label, "2025", str(5 + row), None),
            ("Plan", f"F{row}", label, "2026", str(15 + row), None),
            ("Plan", f"L{row}", right, "2027", str(30 + row * 2), first),
            ("Plan", f"M{row}", right, "2028", str(31 + row * 2), f"L{row}+1"),
        ]
    assert sorted(actual) == sorted(expected)
    assert len({item["row_key"] for item, _ in rows}) == (2 if shared else 4)
    for item, observations in rows:
        if item["label"] in labels or variant == "local_unit":
            usd = en if item["label"] in labels else not en
            assert {(o["unit"]["currency"], o["scale_factor"]) for o in observations} == {
                ("USD", 1) if usd else ("RUB", 1000)
            }


def test_different_row_reference_cannot_supply_a_name(tmp_path):
    book, labels = _bands(False, False, "cross")
    rows = published_rows(tmp_path, book)
    assert sorted(
        o["source"]["cell"]
        for item, observations in rows
        if item["label"] in labels
        for o in observations
    ) == ["E5", "E6", "F5", "F6"]
