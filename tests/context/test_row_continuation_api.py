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


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("variant", ["stacked", "custom", "outdent", "scale", "currency", "banner"])
def test_local_stub_and_calendar_depth(tmp_path, en, swap, variant):
    book, labels = _bands(en, swap, "shared")
    if variant == "stacked":
        for c in book.cells:
            if c.addr in ("L3", "M3"):
                c.addr = c.addr[0] + "4"
    elif variant in ("custom", "outdent"):
        book.cells.append(_text("H2", "Provisions" if en else "Резервирование"))
        book.merges.append("H2:M2")
        if variant == "custom":
            if swap:
                book.cells.extend([_text("K3", "Comment"), _text("K5", "Provisional")])
            next(c for c in book.cells if c.addr == "I3").value = (
                "Reserve category" if en else "Виды резервов"
            )
        col = "I" if variant == "custom" else "H"
        for r in (5, 6):
            book.cells.append(_text(f"{col}{r}", f"Reserve {r}"))
    else:
        foreign = ("RUB" if en else "USD") if variant == "currency" else "млн руб."
        if variant == "banner":
            book.cells.append(_text("L2", foreign))
            book.merges.append("L2:M2")
        else:
            for r in (5, 6):
                book.cells.append(_text(f"K{r}", foreign))
    rows = published_rows(tmp_path, book)
    facts = [(o["source"]["cell"], item, o) for item, obs in rows for o in obs]
    for r, label in enumerate(labels, 5):
        for col, year in zip("EFLM", range(2025, 2029), strict=True):
            matches = [(item, o) for addr, item, o in facts if addr == f"{col}{r}"]
            if col in "LM" and variant in ("currency", "scale", "banner"):
                # A conversion with no local row owner must not inherit a measure.
                assert not matches
                continue
            [(item, o)] = matches
            shared = col in "EF" or variant == "stacked"
            assert item["label"] == (label if shared else f"Reserve {r}")
            assert o["period_id"] == str(year)
            if col in "LM":
                assert o["formula"]["text"] == (
                    f"L{r}+1" if col == "M" else (f"$F{r}+$F{r}" if swap else f"F{r}*2")
                )
            if shared:
                assert (o["unit"]["currency"], o["scale_factor"]) == (
                    ("USD", 1) if en else ("RUB", 1000)
                )
            else:
                assert not o["unit"].get("currency")


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("variant", ["scale", "currency", "offset", "reserve", "past", "party"])
def test_measure_and_name_evidence_are_independent(tmp_path, en, swap, variant):
    book, labels = _bands(en, swap, "shared")
    shared = variant in {"offset", "party"}
    header = {c.addr: c for c in book.cells}
    if variant == "offset":
        for col in "ILM":
            header[col + "3"].addr = col + "4"
    else:
        if variant in {"reserve", "party", "past"}:
            party = variant == "party"
            book.cells += [
                _text("B2", "Base scenario" if en else "Базовый сценарий"),
                _text("H2", "Alternative scenario" if party else "Reserves"),
            ]
            book.merges += ["B2:F2", "H2:M2"]
            header["I3"].value = (
                ("Counterparty" if en else "Контрагент")
                if party
                else ("Reserve category" if en else "Виды резервов")
            )
            caption = "Contract currency" if en else "Валюта договора"
            measure = ("EUR" if en else "USD") if party else ("USD" if en else "RUB")
            for r in (5, 6):
                book.cells.append(_text(f"I{r}", f"Company {r}" if party else f"Reserve {r}"))
            if variant == "past":
                header["L3"].value, header["M3"].value = "2019", "2020"
            elif swap:
                header["L3"].addr, header["M3"].addr = "L4", "M4"
        elif variant == "currency":
            caption, measure = ("Currency", "EUR") if en else ("Валюта", "USD")
        else:
            caption, measure = ("Scale", "million USD") if en else ("Масштаб", "млн руб.")
        book.cells.append(_text("K3", caption))
        book.cells.extend(_text(f"K{r}", measure) for r in (5, 6))
    rows = published_rows(tmp_path, book)
    for r, label in enumerate(labels, 5):
        for col, year in zip("EFLM", (2025, 2026, 2027, 2028), strict=True):
            matches = [(i, o) for i, obs in rows for o in obs if o["source"]["cell"] == f"{col}{r}"]
            if col in "LM" and variant in {"currency", "scale"}:
                assert not matches
                continue
            [(item, o)] = matches
            own = col in "LM" and not shared
            assert item["label"] == (f"Reserve {r}" if own else label)
            assert o["period_id"] == str(year - 8 if own and variant == "past" else year)
            if not own:
                assert (o["unit"]["currency"], o["scale_factor"]) == (
                    ("USD", 1) if en else ("RUB", 1000)
                )
            elif not en:
                assert o["scale_factor"] != 1000


@pytest.mark.parametrize("title", [False, True])
@pytest.mark.parametrize("mode", ["values", "formulas", "mixed"])
@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
def test_empty_repeated_caption_keeps_the_whole_series(tmp_path, title, mode, en, swap):
    item, unit = ("Item", "Unit") if en else ("Показатель", "Ед. изм.")
    name, measure = ("C", "B") if swap else ("B", "C")
    labels = ("Revenue", "Costs") if en else ("Выручка", "Расходы")
    cols = "DEFIJK"
    cells = [
        _text(name + "3", item),
        _text(measure + "3", unit),
        _text("H3", item),
        *(CellSpec(col + "3", str(year)) for year, col in enumerate(cols, 2023)),
    ]
    heading = "Operating plan" if en else "План продаж"
    if title:
        cells.append(_text("B1", heading))
    expected = []
    for r, label in enumerate(labels, 4):
        cells.extend(
            [_text(f"{name}{r}", label), _text(f"{measure}{r}", "USD" if en else "тыс. руб.")]
        )
        for i, value in enumerate((100, 110, 120, 130, 131, 132)):
            addr = cols[i] + str(r)
            formula = None
            if i >= 3 and (mode == "formulas" or mode == "mixed" and i != 4):
                formula = f"$F{r}+10" if i == 3 else f"{cols[i - 1]}{r}+1"
            amount = str(value + (r - 4) * 20)
            cells.append(CellSpec(addr, amount, formula=formula))
            expected.append((addr, label, str(2023 + i), amount, formula))
    cells.sort(key=lambda cell: parse_addr(cell.addr)[::-1])
    book = SheetSpec("Plan", cells, merges=["B1:K1"] if title else [])
    rows = published_rows(tmp_path, book)
    # An optional title can also have empty observations on its own row.
    if title:
        assert all(
            o["value"] is None for item, obs in rows if item["label"] == heading for o in obs
        )
        rows = [(item, obs) for item, obs in rows if item["label"] != heading]
    assert sorted(
        (
            o["source"]["cell"],
            item["label"],
            o["period_id"],
            o["value"],
            (o.get("formula") or {}).get("text"),
        )
        for item, obs in rows
        for o in obs
    ) == sorted(expected)
    assert len({item["row_key"] for item, _ in rows}) == 2
    assert {(o["unit"]["currency"], o["scale_factor"]) for _, obs in rows for o in obs} == {
        ("USD", 1) if en else ("RUB", 1000)
    }
