"""Repeated calendars, local row fields and one-time inputs in either column order."""

from itertools import product

import pytest
from tests.context.test_side_table_coverage import _publish
from tests.helpers.pipeline_api import published_rows
from tests.helpers.xlsx import CellSpec, SheetSpec
from tests.layout.test_detect_rows import _c

from finance_context.context.observations import build_observations
from finance_context.excel.a1 import index_to_col, parse_addr
from finance_context.graph.ownership import GraphCells


def _observed(cells):
    layout, doc = _publish(cells)
    owners = GraphCells(layout)
    result = {}
    for block in doc.blocks:
        for row in block.rows:
            for obs in build_observations(doc, [], row_keys=[row.row_key]).observations:
                if obs.value is None:
                    continue
                addr = obs.source.cell
                col, n = parse_addr(addr)
                assert owners.at("Model", n, col) == (row.row_key, obs.period_id)
                assert addr not in result
                result[addr] = row.label, obs
    return result, doc.warnings


def _table(en, swap):
    label, unit = ("B", "A") if swap else ("A", "B")
    src = {
        label + "2": "Item" if en else "Статья",
        unit + "2": "Unit" if en else "Ед. изм.",
        label + "4": "Operating income" if en else "Доход от аренды",
        unit + "4": "USD" if en else "тыс. руб.",
        "C2": "2024",
        "D2": "2025",
        "C4": "36",
        "D4": "42",
    }
    return src


@pytest.mark.parametrize("en,swap,overlap", list(product([False, True], repeat=3)))
def test_local_category_keeps_its_own_amounts(en, swap, overlap):
    data = _table(en, swap)
    name = "Lease reserve" if en else "Резерв на покрытие потерь"
    year = 2024 if overlap else 2026
    data.update(
        {
            "F2": "Class of risk" if en else "Группа рисков",
            "F4": name,
            "G2": str(year),
            "H2": str(year + 1),
            "G4": "14",
            "H4": "23",
        }
    )
    facts, _ = _observed(
        [_c("Model", a, v, formula="=D4/3" if a == "G4" else None) for a, v in data.items()]
    )
    label, obs = facts["G4"]
    assert label == name and obs.row_key != facts["C4"][1].row_key
    assert (obs.value, obs.period_id, obs.unit.currency) == ("14", str(year), None)
    assert facts["H4"][1].row_key == obs.row_key


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("anchor", ["F1", "G1"])
def test_own_currency_above_either_part_of_a_band_blocks_inheritance(en, swap, anchor):
    src = _table(en, swap)
    src.update(
        {
            anchor: "EUR millions" if en else "млн руб.",
            "F2": "Item",
            "G2": "2026",
            "H2": "2027",
            "G4": "35",
            "H4": "38",
        }
    )
    facts, warnings = _observed([_c("Model", a, v) for a, v in src.items()])
    assert set(facts) == {"C4", "D4"}
    assert any("Model!G4" in msg for msg in warnings)


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("variant", ["plain", "own", "cross", "currency", "backward"])
def test_origin_survives_multiple_repeated_fields(en, swap, variant):
    src = _table(en, swap)
    for i, start in enumerate((6, 10, 15)):
        a, b, c = map(index_to_col, (start, start + 1, start + 2))
        src[a + "2"] = "Item" if en else "Показатель"
        src[b + "2"], src[c + "2"] = str(2026 + 2 * i), str(2027 + 2 * i)
        src[b + "4"], src[c + "4"] = str(44 + 4 * i), str(46 + 4 * i)
    if variant == "own":
        src["O4"] = "Other reserve"
    if variant == "currency":
        src["O1"] = "EUR millions"
    if variant == "backward":
        src["P2"] = "2028"
    functions = {
        "G4": "=SUM($D4,2)",
        "H4": "=G4+2",
        "K4": "=SUM(H4,2)",
        "P4": "=SUM(L5,2)" if variant == "cross" else "=SUM(L4,2)",
    }
    facts, warnings = _observed(
        [_c("Model", a, v, formula=functions.get(a)) for a, v in src.items()]
    )
    first = facts["C4"][1]
    for i, col in enumerate("CDGHKLPQ"):
        addr = col + "4"
        if i >= 6 and variant != "plain":
            if variant == "own":
                assert facts[addr][0] == "Other reserve" and facts[addr][1].row_key != first.row_key
            else:
                assert addr not in facts
                assert any("Model!P4" in w for w in warnings)
            continue
        _, ob = facts[addr]
        assert (ob.row_key, ob.period_id, ob.value) == (first.row_key, str(2024 + i), src[addr])
        assert (ob.unit.currency, ob.scale_factor) == (("USD", 1) if en else ("RUB", 1000))


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize(
    "unit,currency,factor",
    [
        ("тыс. руб. (без НДС)", "RUB", 1000),
        ("тыс. руб.", "RUB", 1000),
        ("USD in millions", "USD", 1000000),
        ("USD mn", "USD", 1000000),
    ],
)
def test_once_uses_the_same_declared_measure_as_its_timeline(swap, unit, currency, factor):
    name, u = ("B", "A") if swap else ("A", "B")
    data = {
        name + "2": "Item",
        u + "2": "Unit",
        "D2": "Разово",
        "E2": "2027",
        "F2": "2028",
        name + "4": "Монтаж",
        u + "4": unit,
        "D4": "29",
        name + "5": "Прокат",
        u + "5": unit,
        "E5": "30",
        "F5": "31",
    }
    facts, _ = _observed([_c("Model", a, v) for a, v in data.items()])
    assert facts["D4"][1].period_id == "value"
    for addr in ("D4", "E5", "F5"):
        obs = facts[addr][1]
        assert (obs.unit.currency, obs.scale_factor, obs.normalized_value) == (
            currency,
            factor,
            str(int(data[addr]) * factor),
        )


@pytest.mark.parametrize("en", [False, True])
def test_typed_forecast_and_sum_are_owned_without_inventing_a_formula(tmp_path, en):
    source = _table(en, swap=en)
    for start, title, first in (("F", "Item", 2026), ("J", "Показатель", 2028)):
        source[start + "2"] = title
        for i in range(2):
            source[chr(ord(start) + 1 + i) + "2"] = str(first + i)
    source.update({"G4": "-25", "H4": "-22", "K4": "-19", "L4": "-16"})
    formulas = {"H4": "G4+3", "K4": "SUM($H4,3)", "L4": "K4+3"}
    cells = [
        CellSpec(a, value, formula=formulas.get(a))
        if value.lstrip("-").isdigit()
        else CellSpec(a, value, type="inlineStr")
        for a, value in sorted(source.items(), key=lambda pair: parse_addr(pair[0])[::-1])
    ]
    rows = published_rows(tmp_path, SheetSpec("Schedule", cells))
    expected = {
        (col + "4", str(2024 + i), source[col + "4"], formulas.get(col + "4"))
        for i, col in enumerate("CDGHKL")
    }
    assert {
        (o["source"]["cell"], o["period_id"], o["value"], (o.get("formula") or {}).get("text"))
        for _, items in rows
        for o in items
    } == expected
    assert len({item["row_key"] for item, _ in rows}) == 1


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("widths", [(2, 3), (3, 2), (2, 2, 3), (4, 2, 3), (2, 4, 2, 3)])
def test_shared_calendars_do_not_compete_on_width(en, widths):
    source = _table(en, swap=en)
    periods, formulas = {}, {}
    for i, width in enumerate(widths):
        start = 3 + 6 * i
        if i:
            source[index_to_col(start - 2) + "2"] = "Item" if en else "Показатель"
        for col in range(start, start + width):
            letter = index_to_col(col)
            source[letter + "2"] = str(2024 + len(periods))
            source[letter + "4"] = str(36 + 6 * len(periods))
            if i and col == start:
                formulas[letter + "4"] = f"=SUM({next(reversed(periods))},6)"
            periods[letter + "4"] = source[letter + "2"]
    facts, warnings = _observed(
        [_c("Model", a, v, formula=formulas.get(a)) for a, v in source.items()]
    )
    assert {addr: o.period_id for addr, (_, o) in facts.items()} == periods
    assert len({o.row_key for _, o in facts.values()}) == 1
    assert not warnings


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("note", ["before", "after", "filled", "none"])
@pytest.mark.parametrize("role", ["category", "partial", "partial_forward", "attribute"])
def test_notes_do_not_decide_ownership(en, role, note):
    src = _table(en, swap=en)
    attribute = role == "attribute"
    forward = attribute or role == "partial_forward"
    field = ("Forecast method" if en else "Методика прогноза") if attribute else (
        "Provision type" if en else "Вид резерва"
    )
    name = ("Indexation" if en else "Индексация") if attribute else (
        "Mortgage provision" if en else "Резерв по ипотеке"
    )
    src.update({
        "A5": "USD" if en else "Аренда",
        "B5": "Rent" if en else "тыс. руб.",
        "C5": "12",
        "D5": "20",
        "E2" if note == "before" else "G2": "Comment" if en else "Примечание",
        "F2": field,
        "F4": name,
        "H2": "2026" if forward else "2024",
        "I2": "2027" if forward else "2025",
        "H4": "45",
        "I4": "49",
        "H5": "23",
        "I5": "27",
    })
    if note == "none":
        del src["G2"]
    if role == "category":
        src["F5"] = "Tax provision" if en else "Резерв по налогам"
    if note == "filled":
        src["G4"] = "Approved" if en else "Согласовано"
    formulas = {"H4": "=D4+3", "H5": "=D5+3", "I4": "=H4+4", "I5": "=H5+4"}
    facts, warnings = _observed(
        [_c("Model", a, v, formula=formulas.get(a)) for a, v in src.items()]
    )
    for r in ("4", "5"):
        if role.startswith("partial") and r == "5":
            assert "H5" not in facts and "I5" not in facts
            assert any("Model!H5" in w for w in warnings)
            continue
        left, first = facts["C" + r]
        for col in "HI":
            label, obs = facts[col + r]
            assert label == (left if attribute else src["F" + r])
            assert (obs.row_key == first.row_key) == attribute
            assert obs.period_id == src[col + "2"]
            assert obs.unit.currency == (first.unit.currency if attribute else None)
