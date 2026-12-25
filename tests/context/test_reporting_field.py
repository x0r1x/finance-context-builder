"""Single-year ownership is independent of the business subject and body density."""

from itertools import product

import pytest
from tests.helpers.pipeline_api import published_rows
from tests.helpers.xlsx import CellSpec, SheetSpec


def _text(addr, value):
    return CellSpec(addr, value, type="inlineStr")


def _assert_amount(rows, label, addr, year, value, formula=None, currency="RUB", scale=1000):
    [row] = [observations for item, observations in rows if item["label"] == label]
    [obs] = row
    assert obs["source"] == {"sheet": "Report", "cell": addr}
    assert (obs["period_id"], obs["value"]) == (year, value)
    assert (obs["unit"]["currency"], obs["scale_factor"]) == (currency, scale)
    assert (obs.get("formula") or {}).get("text") == formula


@pytest.mark.parametrize(
    "title",
    [
        "Бухгалтерский баланс за 2032 год",
        "Income statement for 2032",
        "Cash flow statement for 2032",
        "Свод за 2032 г.",
        "План на 2032 год",
        "Бюджет за 2032 год",
        "Ведомость цеха № 17 за 2032 год",
        "Operating costs of Plant 7 for 2032",
        "Финансовая отчётность (IFRS 16) за 2032 год",
        "Оборотный капитал — 2032 год",
        "Unit 5: 2032",
        "Ремонт помещений № 5/7 за 2032 год",
        "План по объектам 03/09 за 2032 год",
        "Building No. 03/09 expenses for 2032",
        "Operating costs of units 03/09 for 2032",
    ],
)
def test_subject_does_not_override_child_reporting_year(tmp_path, title):
    en = title.isascii()
    cells = [
        _text("C2", title),
        _text("I5", "Reporting year" if en else "Отчётный год"),
        _text("D6", "Item" if en else "Статья"),
        _text("E6", "Unit" if en else "Ед. изм."),
        CellSpec("J6", "2032"),
        _text("D7", "Actual" if en else "Факт"),
        CellSpec("J7", "1"),
        _text("D8", "Plan" if en else "План"),
        CellSpec("J8", "0"),
        _text("D10", "EBITDA"),
        _text("E10", "тыс. руб."),
        CellSpec("J10", "732"),
    ]
    rows = published_rows(tmp_path, SheetSpec("Report", cells, merges=["C2:L2", "I5:J5"]))
    _assert_amount(rows, "EBITDA", "J10", "2032", "732")


def _report(variant, *, en=False, swap=False, note=None, flags=True):
    name, unit = ("C", "B") if swap else ("B", "C")
    revenue, costs = ("Revenue", "Costs") if en else ("Выручка", "Расходы")
    measure = "USD" if en else "тыс. руб."
    cells = [
        _text("G3", "Fiscal year" if en else "Отчётный год"),
        _text(name + "4", "Item" if en else "Статья"),
        _text(unit + "4", "Unit" if en else "Ед. изм."),
        CellSpec("G4", "2025"),
    ]
    if flags:
        for r, word in enumerate(("Actual", "Forecast") if en else ("Факт", "Прогноз"), 5):
            cells += [_text(f"{name}{r}", word), CellSpec(f"G{r}", str(6 - r))]
    if note:
        cells += [_text(note + "4", "Comment" if en else "Комментарий"), _text(note + "8", "OK")]
    last = "9" if variant in ("plain", "note", "comment") else "10"
    cells += [
        _text(name + "8", revenue),
        _text(unit + "8", measure),
        CellSpec("G8", "500"),
        _text(name + last, costs),
        _text(unit + last, measure),
        CellSpec("G" + last, "250", formula="G8/2"),
    ]
    if variant == "section":
        cells.append(_text(name + "9", "Debt" if en else "Долг"))
    if variant == "unitless":
        cells += [_text(name + "9", "DSCR"), CellSpec("G9", "1.3")]
    if variant == "dash":
        cells += [_text(name + "9", "CAPEX"), _text(unit + "9", measure), _text("G9", "-")]
    if variant == "note":
        cells.append(_text(name + "11", "Note: provisional" if en else "Примечание к расчёту"))
    return SheetSpec("Report", cells), revenue, costs, "G" + last


@pytest.mark.parametrize(
    "variant,flags,note",
    [("plain", False, None), ("comment", True, "I")]
    + [(v, True, None) for v in ("gap", "section", "unitless", "dash", "note")],
)
def test_variation_does_not_cancel_axis(tmp_path, variant, flags, note):
    book, revenue, costs, addr = _report(variant, flags=flags, note=note)
    rows = published_rows(tmp_path, book)
    _assert_amount(rows, revenue, "G8", "2025", "500")
    _assert_amount(rows, costs, addr, "2025", "250", "G8/2")
    if variant == "unitless":
        [obs] = [o for r, items in rows if r["label"] == "DSCR" for o in items]
        assert (obs["source"]["cell"], obs["period_id"], obs["value"]) == ("G9", "2025", "1.3")
        assert not obs["unit"]["currency"]


@pytest.mark.parametrize(
    "en,swap,note", list(product([False, True], [False, True], ["A", "E", "H"]))
)
def test_reorder_stubs_with_comment_and_no_flags(tmp_path, en, swap, note):
    book, revenue, costs, addr = _report("section", en=en, swap=swap, note=note, flags=False)
    rows = published_rows(tmp_path, book)
    currency, scale = ("USD", 1) if en else ("RUB", 1000)
    _assert_amount(rows, revenue, "G8", "2025", "500", None, currency, scale)
    _assert_amount(rows, costs, addr, "2025", "250", "G8/2", currency, scale)


@pytest.mark.parametrize(
    "conflict",
    [
        "Год договора",
        "Год открытия",
        "Год выпуска",
        "Year of issue",
        "Year",
        "План на 2026 год",
        "Итоги за 9 месяцев 2025 года",
        "March results for 2025",
        "Q3 results for 2025",
        "Год открытия за 2025 год",
        "Contract date for 2025",
        "Остатки на 31-12-2025",
        "Sales 01/06 for 2025",
        "Sales through 09-30 for 2025",
        "Продажи с 01-01 по 30-09 за 2025 год",
        "Остатки на 30-09 за 2025 год",
        "План по объектам 01/06 на 30-09 за 2025 год",
        "value",
        "formula",
        "year",
        "second_header",
    ],
)
def test_unproven_or_conflicting_year(tmp_path, conflict):
    book, *_ = _report("plain", flags=False, note="I")
    if conflict in ("formula", "value"):
        book.cells.append(
            CellSpec("I9", "20") if conflict == "value" else CellSpec("I9", formula="G8+1")
        )
    elif conflict == "second_header":
        book.cells += [
            _text("B11", "Item"),
            _text("C11", "Unit"),
            CellSpec("G11", "2031"),
            _text("B12", "Sales"),
            _text("C12", "USD"),
            CellSpec("G12", "900"),
        ]
    elif conflict == "year":
        book.cells.append(CellSpec("E4", "2022"))
    elif "202" in conflict:
        book.cells.append(_text("A1", conflict))
        book.merges = ["A1:J1"]
    else:
        book.cells[0].value = conflict
    rows = published_rows(tmp_path, book)
    assert not [o for _, items in rows for o in items if o["period_id"] == "2025"]


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("boundary", ["partial", "dated", "remote"])
def test_following_block_cannot_inherit_year(tmp_path, en, boundary):
    book, revenue, *_ = _report("plain", flags=en, en=en)
    if boundary == "partial":
        book.cells += [_text("B11", "Item" if en else "Статья"), CellSpec("G11", "2031")]
    if boundary == "dated":
        book.cells.append(_text("B11", "Limits for 2031" if en else "Лимиты на 2031 год"))
    start = 80 if boundary == "remote" else 12
    book.cells += [_text(f"B{start}", "Rent"), CellSpec(f"G{start}", "407")]
    rows = published_rows(tmp_path, book)
    assert not [
        o
        for _, items in rows
        for o in items
        if o["source"]["cell"] == "G11"
        or (o["source"]["cell"] == f"G{start}" and o["period_id"] == "2025")
    ]
    _assert_amount(
        rows, revenue, "G8", "2025", "500", None, *(("USD", 1) if en else ("RUB", 1000))
    )


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("offset", [0, 1])
def test_aligned_amounts_with_whitespace_and_value_column_footer(tmp_path, en, offset):
    book, revenue, costs, _ = _report("plain", flags=False, en=en)
    for cell in book.cells:
        if cell.addr.endswith("8"):
            cell.addr = cell.addr[0] + str(8 + offset)
        elif cell.addr.endswith("9"):
            cell.addr = cell.addr[0] + str(12 + offset)
        if cell.formula:
            cell.formula = f"G{8 + offset}/2"
    book.cells.append(_text("G15", "Note: provisional" if en else "Примечание: до аудита"))
    rows = published_rows(tmp_path, book)
    currency, scale = ("USD", 1) if en else ("RUB", 1000)
    _assert_amount(rows, revenue, f"G{8 + offset}", "2025", "500", None, currency, scale)
    _assert_amount(
        rows, costs, f"G{12 + offset}", "2025", "250", f"G{8 + offset}/2", currency, scale
    )
    assert all(o["source"]["cell"] != "G15" for _, items in rows for o in items)


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize(
    "boundary", ["linked", "constant_formula", "merged", "stub", "custom", "uncached", "unit"]
)
def test_calendar_boundary_uses_effective_value_and_span(tmp_path, en, swap, boundary):
    book, revenue, *_ = _report("plain", flags=False, en=en, swap=swap)
    name, unit = ("C", "B") if swap else ("B", "C")
    if boundary in ("merged", "stub"):
        book.cells.append(_text("A10", "Limits for 2031" if en else "Лимиты на 2031 год"))
        book.merges = ["A10:H10" if boundary == "merged" else "A10:D10"]
    else:
        label = "Item" if en else "Статья"
        if boundary in ("custom", "uncached"):
            label = "Expense category" if en else "Вид расходов"
        if boundary == "unit":
            book.cells.append(_text(unit + "10", "Unit" if en else "Ед. изм."))
        book.cells += [
            _text(name + "10", label),
            CellSpec(
                "G10",
                None if boundary == "uncached" else "2031",
                formula="2031" if boundary == "constant_formula" else "$G$4+6",
            ),
        ]
    for r in (11, 12):
        book.cells.extend(
            [
                _text(f"{name}{r}", f"Rent {r}"),
                _text(f"{unit}{r}", "USD" if en else "тыс. руб."),
                CellSpec(f"G{r}", str(12 * r)),
            ]
        )
    rows = published_rows(tmp_path, book)
    assert not any(
        o["source"]["cell"] == "G10"
        or (o["source"]["cell"] in {"G11", "G12"} and o["period_id"] == "2025")
        for _, obs in rows
        for o in obs
    )
    _assert_amount(
        rows, revenue, "G8", "2025", "500", None, *(("USD", 1) if en else ("RUB", 1000))
    )


@pytest.mark.parametrize(
    "note",
    [
        "Примечание: в ценах 2024 года",
        "Справочно: переоценка в июне",
        "* в редакции от 30.09.2025",
        "Note: includes accruals from 2023",
        "Source: June 2025 forecast",
    ],
)
def test_date_in_note_does_not_restart_calendar(tmp_path, note):
    book, _, costs, addr = _report("gap", flags=False)
    book.cells.append(_text("G9", note))
    rows = published_rows(tmp_path, book)
    assert all(o["source"]["cell"] != "G9" for _, obs in rows for o in obs)
    _assert_amount(rows, costs, addr, "2025", "250", "G8/2")


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("unit", [False, True])
def test_amount_that_looks_like_year_is_still_a_fact(tmp_path, en, unit):
    book, _, costs, _ = _report("gap", en=en, flags=False)
    book.cells.extend(
        [_text("B9", "Repairs" if en else "Ремонт"), CellSpec("G9", "2026", formula="G8+1526")]
    )
    if unit:
        book.cells.append(_text("C9", "USD" if en else "тыс. руб."))
    rows = published_rows(tmp_path, book)
    [amount] = [o for _, obs in rows for o in obs if o["source"]["cell"] == "G9"]
    assert (amount["period_id"], amount["value"]) == ("2025", "2026")
    _assert_amount(
        rows, costs, "G10", "2025", "250", "G8/2", *(("USD", 1) if en else ("RUB", 1000))
    )


@pytest.mark.parametrize("en,swap", list(product([False, True], repeat=2)))
@pytest.mark.parametrize("note", ["inline", "placeholder", "ratio"])
def test_report_continuity_with_sparse_text_and_ranges(tmp_path, en, swap, note):
    book, revenue, costs, _ = _report("gap", flags=False, en=en, swap=swap)
    name, unit = ("C", "B") if swap else ("B", "C")
    currency, scale = ("USD", 1) if en else ("RUB", 1000)
    book.cells.append(_text("A1", "Plants 4-8 for 2025" if en else "План цехов 4-8 за 2025 год"))
    book.merges = ["A1:H1"]
    if note == "ratio":
        book.cells = [c for c in book.cells if c.addr != unit + "8"]
        next(c for c in book.cells if c.addr == name + "8").value = "DSCR"
        next(c for c in book.cells if c.addr == "G8").value = "1.4"
        next(c for c in book.cells if c.addr == "G10").formula = None
    else:
        book.cells.append(_text("G9", "Pending" if en else "Нет данных"))
        if note == "placeholder":
            book.cells += [_text(name + "9", "Budget"), _text(unit + "9", currency)]
    rows = published_rows(tmp_path, book)
    if note == "ratio":
        [o] = [o for r, obs in rows if r["label"] == "DSCR" for o in obs]
        assert (o["source"]["cell"], o["period_id"], o["value"]) == ("G8", "2025", "1.4")
        assert not o["unit"]["currency"]
    else:
        _assert_amount(rows, revenue, "G8", "2025", "500", None, currency, scale)
        assert not [o for _, obs in rows for o in obs if o["source"]["cell"] == "G9"]
    _assert_amount(
        rows, costs, "G10", "2025", "250", None if note == "ratio" else "G8/2", currency, scale
    )
