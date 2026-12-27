"""An explicit reporting year can share its stub with row numbers and line codes."""

import pytest
from tests.helpers.pipeline_api import published_rows
from tests.helpers.xlsx import CellSpec, SheetSpec, col_row

from finance_context.layout.detect import detect_layout
from finance_context.layout.reporting_indexes import indexed_tables, parameter_regions


def _text(addr, value):
    return CellSpec(addr, value, type="inlineStr")


def _report(en, col=None, *, numbers=False, year_codes=False):
    item, unit = ("Item", "Unit") if en else ("Статья", "Ед. изм.")
    labels = ["Sales", "Expenses"] if en else ["Выручка", "Расходы"]
    amounts = ["137", "59"]
    codes = ["1", "2"] if numbers else ["2110", "2120"]
    if year_codes:
        codes = ["2022", "2023", "2024"]
        labels.append("Rent" if en else "Аренда")
        amounts.append("73")
    cells = [
        _text("G4", "Reporting year" if en else "Отчётный год"),
        _text("C5", item),
        _text("D5", unit),
        CellSpec("H5", "2025"),
    ]
    if col:
        caption = ("No." if en else "№ п/п") if numbers else ("Line code" if en else "Код строки")
        cells.append(_text(col + "5", caption))
    for r, (label, amount, code) in enumerate(zip(labels, amounts, codes, strict=True), 6):
        cells += [
            _text(f"C{r}", label),
            _text(f"D{r}", "USD" if en else "тыс. руб."),
            CellSpec(f"H{r}", amount),
        ]
        if col:
            cells.append(CellSpec(f"{col}{r}", code))
    return SheetSpec("Report", cells, merges=["G4:H4"])


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize(
    "col,numbers", [(None, False), ("B", True), ("E", True), ("B", False), ("E", False)]
)
def test_index_keeps_only_reported_amounts(tmp_path, en, col, numbers):
    rows = published_rows(tmp_path, _report(en, col, numbers=numbers))
    currency, scale = ("USD", 1) if en else ("RUB", 1000)
    assert len(rows) == 2
    facts = []
    for row, observations in rows:
        [obs] = observations
        assert row["label"] == obs["label"]
        assert obs["source"]["sheet"] == "Report"
        assert obs["period_id"] == "2025"
        assert (obs["unit"]["currency"], obs["scale_factor"]) == (currency, scale)
        facts.append((obs["source"]["cell"], row["label"], obs["value"], obs["normalized_value"]))
    assert sorted(facts) == [
        ("H6", "Sales" if en else "Выручка", "137", str(137 * scale)),
        ("H7", "Expenses" if en else "Расходы", "59", str(59 * scale)),
    ]


@pytest.mark.parametrize("en,col", [(True, "B"), (False, "E")])
def test_year_like_codes_are_not_a_vertical_ruler(tmp_path, en, col):
    book = _report(en, col, year_codes=True)
    rows = published_rows(tmp_path, book)
    assert sorted(
        (o["source"]["cell"], o["period_id"], o["value"]) for _, obs in rows for o in obs
    ) == [("H6", "2025", "137"), ("H7", "2025", "59"), ("H8", "2025", "73")]


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("prefix", ["section", "flags"])
def test_index_header_reaches_past_unnumbered_rows(tmp_path, en, prefix):
    book = _report(en, "B", year_codes=True)
    start = 7 if prefix == "section" else 8
    for cell in book.cells:
        _, row = col_row(cell.addr)
        if row >= 6:
            cell.addr = cell.addr[0] + str(row + start - 6)
    if prefix == "section":
        book.cells.append(_text("C6", "Operations" if en else "Операционная деятельность"))
    else:
        book.cells += [
            _text("C6", "Actual" if en else "Факт"),
            CellSpec("H6", "1"),
            _text("C7", "Forecast" if en else "План"),
            CellSpec("H7", "0"),
        ]
    rows = published_rows(tmp_path, book)
    expected = [(f"H{r}", "2025", v) for r, v in enumerate(["137", "59", "73"], start)]
    if prefix == "flags":
        expected += [("H6", "2025", "1"), ("H7", "2025", "0")]
    else:
        expected.append(("H6", "2025", None))
    assert sorted(
        (o["source"]["cell"], o["period_id"], o["value"]) for _, obs in rows for o in obs
    ) == sorted(expected)


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("index", [True, False])
def test_title_over_the_code_field_does_not_make_codes_amounts(tmp_path, en, index):
    book = _report(en, "B")
    book.cells += [
        _text("B2", "For Q2 2025" if en else "Итоги за 9 месяцев"),
        CellSpec("B8", "2130"),
        _text("C8", "Rent" if en else "Аренда"),
        _text("D8", "USD" if en else "тыс. руб."),
        CellSpec("H8", "73"),
    ]
    if not index:
        next(c for c in book.cells if c.addr == "B5").value = "Amount" if en else "Сумма"
    rows = published_rows(tmp_path, book)
    facts = [o for _, obs in rows for o in obs if o["source"]["cell"][1:] in {"6", "7", "8"}]
    assert all(o["period_id"] != "2025" for o in facts)
    scale = 1 if en else 1000
    expected = [(f"H{r}", v) for r, v in enumerate((137, 59, 73), 6)]
    if not index:
        expected.extend((f"B{r}", v) for r, v in enumerate((2110, 2120, 2130), 6))
    assert sorted((o["source"]["cell"], o["normalized_value"]) for o in facts) == sorted(
        (addr, str(v * scale)) for addr, v in expected
    )


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("section", ["note", "title", "quarter"])
def test_service_field_under_a_section_title(tmp_path, en, section):
    book = _report(en, "B", year_codes=True)
    for c in book.cells:
        col, row = col_row(c.addr)
        if row >= 6:
            c.addr = c.addr[0] + str(row + 1)
            if col == 2 and section == "quarter":
                c.value = str(2100 + 10 * (row - 6))
    title = "Service fees" if en else "Сервисные платежи"
    if section == "note":
        book.cells += [
            _text("C6", title),
            _text("F5", "Note" if en else "Примечание"),
            _text("F6", "See appendix" if en else "См. приложение"),
        ]
    else:
        book.cells.append(_text("B6", title))
        if en:
            book.merges.append("B6:H6")
    if section == "quarter":
        quarter = "Statement for Q2 2025" if en else "Отчёт за II квартал 2025 года"
        book.cells.append(CellSpec("B2", quarter, formula=f'"{quarter}"', type="str"))
    rows = published_rows(tmp_path, book)
    amounts = sorted(
        (o["source"]["cell"], o["period_id"], o["normalized_value"])
        for _, obs in rows for o in obs if o["normalized_value"] is not None
    )
    period = "value" if section == "quarter" else "2025"
    assert amounts == [
        (f"H{r}", period, str(v if en else v * 1000)) for r, v in enumerate((137, 59, 73), 7)
    ]


def _axes(book, formats=None):
    cells = []
    for cell in book.cells:
        col, row = col_row(cell.addr)
        cells.append(
            dict(
                sheet=book.name,
                col=col,
                row=row,
                addr=cell.addr,
                cached_value=cell.value,
                number_format=(formats or {}).get(cell.addr),
                formula_raw=cell.formula,
                merge_end_col=8 if cell.addr == "G4" else None,
            )
        )
    return detect_layout(cells).sheets[0].axes


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize(
    "conflict",
    ["date", "money", "formula", "fraction", "amount", "short", "other_code", "year", "serial"],
)
def test_index_is_not_permission_to_ignore_competing_evidence(en, conflict):
    book = _report(en, "E")
    spec = {c.addr: c for c in book.cells}
    formats = {}
    if conflict == "date":
        spec["E5"].value = "Date" if en else "Дата"
        spec["E6"].value, spec["E7"].value = "2023", "2024"
    if conflict == "money":
        formats["E6"] = '#,##0 "USD"'
    if conflict == "formula":
        spec["E7"].formula = "H7*2"
    if conflict == "fraction":
        spec["E6"].value = "127.50"
    if conflict == "amount":
        book.cells += [CellSpec("J6", "120"), CellSpec("J7", "52")]
    if conflict == "short":
        book.cells.append(_text("A2", "Q3 results" if en else "Итоги за 9 месяцев"))
    if conflict == "other_code":
        spec["E5"].value = "Currency code" if en else "Код валюты"
    if conflict == "year":
        spec["G4"].value = "Year" if en else "Год"
    if conflict == "serial":
        book.cells.append(CellSpec("F6", "45300"))
        formats["F6"] = "dd.mm.yyyy"
    assert not any(p.period_key == "2025" for a in _axes(book, formats) for p in a.periods)


def test_partial_report_does_not_promote_the_codes_to_a_calendar():
    book = _report(False, "B", year_codes=True)
    book.cells.append(_text("B3", "Итоги за 9 месяцев"))
    assert not _axes(book)


def test_vertical_dates_survive_an_index_caption_without_matching_body():
    book = _report(True, "B", year_codes=True)
    formats = {c.addr: "dd.mm.yyyy" for c in book.cells if c.addr in {"B6", "B7", "B8"}}
    for c in book.cells:
        if c.addr in formats:
            c.value = {"B6": "44562", "B7": "44927", "B8": "45292"}[c.addr]
    [axis] = _axes(book, formats)
    assert axis.transposed
    assert [p.period_key for p in axis.periods] == ["2022", "2023", "2024"]


def test_real_vertical_calendar_outside_report_keeps_its_periods():
    book = _report(True, "B", year_codes=True)
    book.cells += [_text("B21", "Date"), _text("C21", "Revenue")]
    for r in range(22, 25):
        book.cells += [CellSpec(f"B{r}", str(2000 + r)), CellSpec(f"C{r}", "140")]
    [axis] = _axes(book)
    assert axis.transposed
    assert [(p.row, p.period_key) for p in axis.periods] == [
        (22, "2022"), (23, "2023"), (24, "2024")
    ]


def test_new_series_names_end_the_index_field():
    book = _report(True, "B", year_codes=True)
    book.cells += [_text("B3", "Line code"), _text("C3", "Item")]
    for cell in book.cells:
        if cell.addr == "B5":
            cell.value = ""
        if cell.addr == "C5":
            cell.value = "Revenue"
        if cell.addr == "D5":
            cell.value = "Expenses"
    [axis] = _axes(book)
    assert axis.transposed
    assert [p.period_key for p in axis.periods] == ["2022", "2023", "2024"]


def test_text_only_prior_table_cannot_supply_a_year():
    book = _report(False, "B")
    book.cells += [
        _text("C1", "Статья"),
        _text("D1", "Ед. изм."),
        CellSpec("H1", "2019"),
        _text("C2", "Прочие"),
        _text("D2", "руб."),
        _text("H2", "Нет данных"),
    ]
    assert not any(p.period_key == "2019" for a in _axes(book) for p in a.periods)


@pytest.mark.parametrize(
    "en,heading,partial",
    [(False, "merged", True), (True, "named", True),
     (False, "none", False), (True, "title", False)],
)
def test_amount_column_reusing_a_line_code_is_local(tmp_path, en, heading, partial):
    book = _report(en, "B")
    unit, scale = ("USD", 1) if en else ("тыс. руб.", 1000)
    if partial:
        book.cells.append(_text("B2", "Results for Q3" if en else "Итоги за 9 мес."))
    # A title can be in the old code field, span the table, or be absent.
    if heading == "named":
        book.cells.extend([_text("C18", "Item"), _text("B18", "Amount"), _text("D18", "Unit")])
    elif heading != "none":
        title = "Service fees, USD" if en else "Стоимость услуг, тыс. руб."
        book.cells.append(_text("A18" if heading == "merged" else "B18", title))
        if heading == "merged":
            book.merges.append("A18:D18")
    for r, amount in enumerate((311, 312, 313), 19):
        name = ("Commission" if en else "Комиссия по договору") + f" №{r}"
        book.cells.extend([CellSpec(f"B{r}", str(amount)), _text(f"C{r}", name),
                           _text(f"D{r}", unit)])
    rows = published_rows(tmp_path, book)
    facts = sorted(
        (o["source"]["cell"], o["period_id"], o["normalized_value"])
        for _, obs in rows for o in obs if o["normalized_value"] is not None
    )
    assert facts == [
        (f"B{r}", "value", str(amount * scale)) for r, amount in enumerate((311, 312, 313), 19)
    ] + [
        ("H6", "value" if partial else "2025", str(137 * scale)),
        ("H7", "value" if partial else "2025", str(59 * scale)),
    ]


@pytest.mark.parametrize("en,col", [(True, "B"), (False, "E")])
def test_continuing_codes_after_gap_and_noted_section(tmp_path, en, col):
    book = _report(en, col, year_codes=True)
    for cell in book.cells:
        _, row = col_row(cell.addr)
        if row >= 6:
            cell.addr = cell.addr[0] + str(row + 25)
    book.cells.extend([
        _text("F5", "Note" if en else "Примечание"),
        _text("C6", "Actual" if en else "Факт"),
        CellSpec("H6", "1"),
        _text("C7", "Forecast" if en else "План"),
        CellSpec("H7", "0"),
        _text(col + "30", "Rental income" if en else "Доходы от сдачи в аренду"),
        _text("F30", "See appendix" if en else "См. приложение"),
    ])
    if col == "B":
        book.merges.append("B30:D30")
    rows = published_rows(tmp_path, book)
    assert sorted(
        (o["source"]["cell"], o["period_id"], o["value"])
        for _, obs in rows for o in obs if o["value"] is not None
    ) == sorted([
        ("H6", "2025", "1"), ("H7", "2025", "0"), ("H31", "2025", "137"),
        ("H32", "2025", "59"), ("H33", "2025", "73"),
    ])


@pytest.mark.parametrize(
    "en,position,title",
    [
        (False, "B8", "Отчёт за II квартал 2025 года"),
        (True, "B8", "Statement for Q2 2025"),
        (False, "C8", "Результаты за 9 мес."),
        (True, "C8", "Results for 2026"),
    ],
)
def test_new_window_ends_the_year_and_keeps_the_amount(tmp_path, en, position, title):
    book = _report(en, "B")
    book.cells.extend([
        _text("F5", "Note" if en else "Примечание"),
        _text(position, title), _text("F8", "See notes" if en else "См. приложение"),
        CellSpec("B9", "2130"), _text("C9", "Rent" if en else "Аренда"),
        _text("D9", "USD" if en else "тыс. руб."), CellSpec("H9", "83"),
    ])
    rows = published_rows(tmp_path, book)
    facts = [o for _, obs in rows for o in obs if o["normalized_value"] is not None]
    assert sorted((o["source"]["cell"], o["period_id"]) for o in facts) == [
        ("H6", "2025"), ("H7", "2025"), ("H9", "value"),
    ]
    [last] = [o for o in facts if o["source"]["cell"] == "H9"]
    assert (last["label"], last["normalized_value"], last["unit"]["currency"]) == (
        ("Rent", "83", "USD") if en else ("Аренда", "83000", "RUB")
    )


@pytest.mark.parametrize("en", [False, True])
def test_indexed_parameters_keep_titles_and_textual_values(tmp_path, en):
    titles = ("Credit terms", "Borrower options") if en else ("Условия кредита", "Опции заёмщика")
    cells = [
        _text("E1", titles[0]), _text("F3", titles[1]),
        _text("A5", "No." if en else "№ п/п"),
        _text("B5", "Group" if en else "Группа"),
        _text("C5", "Item" if en else "Показатель"),
        _text("E5", "Note" if en else "Примечание"),
        _text("G5", "Base" if en else "Базовый"),
        _text("J5", "Alternative" if en else "Альтернативный"),
    ]
    labels = (
        ["Drawdown", "Limit", "Interest", "Term", "Rate basis", "Repayment"]
        if en else ["Выдача", "Лимит", "Проценты", "Срок", "Вид ставки", "Погашение"]
    )
    choices = ("Fixed", "Bullet") if en else ("Фикс.", "В конце срока")
    merges = ["E1:J1", "F3:H3"]
    for i, label in enumerate(labels):
        r = 6 + i * 2
        merges.append(f"A{r}:A{r + 1}")
        cells.extend([CellSpec(f"A{r}", str(i + 1)), _text(f"B{r}", "A"), _text(f"C{r}", label)])
        for col in ("G", "J"):
            addr = f"{col}{r}"
            if i < 4:
                cells.append(CellSpec(addr, str(100 + i)))
            else:
                cells.append(_text(addr, choices[i - 4]))
    rows = published_rows(tmp_path, SheetSpec("Options", cells, merges=merges))
    assert {row["label"] for row, _ in rows}.issuperset([*titles, *labels])
    assert sorted(
        (o["source"]["cell"], o["value"])
        for _, obs in rows for o in obs if o["source"]["cell"] in {"G14", "G16", "J14", "J16"}
    ) == [
        ("G14", choices[0]), ("G16", choices[1]), ("J14", choices[0]), ("J16", choices[1]),
    ]


@pytest.mark.parametrize("prior", [{"formula_template": "=RC[-1]"}, {"cached_value": 0}])
def test_previous_formula_or_amount_keeps_its_own_region(prior):
    by_row = {1: [dict(col=4, **prior)]}
    for r, fields in enumerate([("No.", "Item", "Value"), ("1", "Fees", "80")], start=3):
        by_row[r] = [dict(col=c, cached_value=v) for c, v in enumerate(fields, start=1)]
    regions = parameter_regions(by_row, indexed_tables(by_row, False))
    assert [sorted(region) for region in regions] == [[1], [3, 4]]


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("missing,marker", [(13, None), (13, "–"), (14, None), (17, None)])
def test_incomplete_line_does_not_end_a_report_or_extend_it_to_new_amounts(
    tmp_path, en, missing, marker,
):
    code, unit = ("G", "C") if en else ("C", "G")
    currency, scale = ("USD", 1) if en else ("RUB", 1000)
    money = "USD" if en else "тыс. руб."
    cells = [
        _text("L11", "Fiscal year" if en else "Отчетный год"),
        _text(code + "12", "Indicator code" if en else "Код статьи"),
        _text("E12", "Item" if en else "Показатель"),
        _text(unit + "12", "Unit" if en else "Ед. изм."),
        _text("I12", "Note" if en else "Примечание"),
        CellSpec("L12", "2037"),
    ]
    labels = (
        ["Receipts", "VAT refunds", "Insurance", "Land rent", "Property tax"]
        if en else ["Поступления", "Возмещение НДС", "Страхование", "Аренда", "Налог на имущество"]
    )
    expected = []
    for r, label in enumerate(labels, 13):
        cells.extend([
            CellSpec(code + str(r), str(1990 + r)), _text(f"E{r}", label),
            _text(unit + str(r), money),
        ])
        if r == missing:
            cells.append(_text(f"I{r}", "See appendix" if en else "См. расчёт"))
            if marker:
                cells.append(_text(f"L{r}", marker))
            continue
        value = 2023 if r == 15 else r * 2
        cells.append(CellSpec(f"L{r}", str(value), formula="2000+23" if r == 15 else None))
        expected.append((f"L{r}", label, "2037", str(value), str(value * scale), currency))
    # The former index contains amounts. Its unit and label still line up.
    for r, value in enumerate((2023, 117, 508), 24):
        label = ("Rent payment " if en else "Арендный платёж ") + str(r)
        cells.extend([
            CellSpec(code + str(r), str(value)), _text(f"E{r}", label),
            _text(unit + str(r), money),
        ])
        expected.append((code + str(r), label, "value", str(value), str(value * scale), currency))
    rows = published_rows(tmp_path, SheetSpec("Schedule", cells))
    obs = [o for _, series in rows for o in series]
    assert len({o["source"]["cell"] for o in obs}) == len(obs)
    assert sorted(
        (
            o["source"]["cell"], o["label"], o["period_id"], o["value"],
            o["normalized_value"], o["unit"]["currency"],
        )
        for o in obs if o["normalized_value"] is not None
    ) == sorted(expected)
    for o in obs:
        if o["source"]["cell"] == f"L{missing}":
            assert o["value"] == marker and o["normalized_value"] is None
        else:
            assert o["value_status"] == "cached"


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize(
    "ru,english,amount",
    [
        ("Дата", "Date", False),
        ("Дата погашения", "Repayment date", False),
        ("Ожидаемая дата расчёта", "Invoice due date", False),
        ("Дата выдачи", "Date of disbursement", False),
        ("Сумма на дату", "Amount as of date", True),
        ("Начислено с даты оплаты", "Accrued since the payment date", True),
    ],
)
def test_competing_date_is_metadata_and_year_like_amount_is_money(
    tmp_path, en, ru, english, amount,
):
    book = _report(en, "E", year_codes=True)
    book.cells.append(_text("J5", english if en else ru))
    for r in range(6, 9):
        book.cells.append(CellSpec(f"J{r}", str(2017 + r)))
    next(c for c in book.cells if c.addr == "H6").value = "2023"
    rows = published_rows(tmp_path, book)
    scale = 1 if en else 1000
    obs = [o for _, series in rows for o in series]
    expected = [(f"H{r}", str(value * scale)) for r, value in enumerate((2023, 59, 73), 6)]
    if amount:
        expected.extend((f"J{r}", str((2017 + r) * scale)) for r in range(6, 9))
    assert sorted(
        (o["source"]["cell"], o["normalized_value"]) for o in obs
    ) == [("G4", None), *expected]
    assert all(o["period_id"] == "value" for o in obs if o["source"]["cell"].startswith("H"))


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("missing_name", [False, True])
def test_numeric_note_or_missing_label_cannot_reclassify_the_next_line(
    tmp_path, en, missing_name,
):
    book = _report(en, "E", year_codes=True)
    book.cells.append(_text("F5", "Note" if en else "Примечание"))
    if missing_name:
        book.cells = [c for c in book.cells if c.addr != "C7"]
    else:
        book.cells.append(CellSpec("F7", "7"))
    rows = published_rows(tmp_path, book)
    assert sorted(
        (o["source"]["cell"], o["period_id"], o["value"])
        for _, series in rows for o in series
    ) == [
        (f"H{r}", "2025", value) for r, value in enumerate(("137", "59", "73"), 6)
        if r != 7 or not missing_name
    ]


@pytest.mark.parametrize("en", [False, True])
def test_missing_amount_in_partial_report_is_not_a_section(tmp_path, en):
    book = _report(en, "B", year_codes=True)
    book.cells = [c for c in book.cells if c.addr != "H7"]
    book.cells.append(_text("A2", "Q3 results" if en else "Итоги за 9 месяцев"))
    rows = published_rows(tmp_path, book)
    labels = ("Sales", "Expenses", "Rent") if en else ("Выручка", "Расходы", "Аренда")
    facts = {row["label"]: row for row, _ in rows if row["label"] in labels}
    assert facts[labels[1]]["kind"] == "fact"
    assert facts[labels[2]]["label_path"] == facts[labels[0]]["label_path"]
    assert sorted(
        (o["source"]["cell"], o["period_id"], o["value"])
        for _, series in rows for o in series if o["normalized_value"] is not None
    ) == [("H6", "value", "137"), ("H8", "value", "73")]


@pytest.mark.parametrize("en", [False, True])
@pytest.mark.parametrize("amount", [False, True])
def test_competing_field_role_is_independent_of_the_index(tmp_path, en, amount):
    book = _report(en, year_codes=True)
    field = "Payment date" if en else "Дата платежа"
    if amount:
        field = "Amount to date" if en else "Сумма на дату"
    book.cells.append(_text("J5", field))
    for r in range(6, 9):
        book.cells.append(CellSpec(f"J{r}", str(2017 + r)))
    next(c for c in book.cells if c.addr == "H6").value = "2023"
    rows = published_rows(tmp_path, book)
    scale = 1 if en else 1000
    expected = [(f"H{r}", str(value * scale)) for r, value in enumerate((2023, 59, 73), 6)]
    if amount:
        expected.extend((f"J{r}", str((2017 + r) * scale)) for r in range(6, 9))
    assert sorted(
        (o["source"]["cell"], o["normalized_value"])
        for _, series in rows for o in series if o["normalized_value"] is not None
    ) == expected


@pytest.mark.parametrize("en", [False, True])
def test_dates_can_be_the_only_value_of_a_separate_table(en):
    name, date = ("Item", "Date") if en else ("Статья", "Дата")
    header = [name, date]
    rows = [header, ["A", "2022"], ["B", "2023"], ["C", "2024"]]
    by_row = {
        r: [dict(col=c, row=r, cached_value=v) for c, v in enumerate(items, 1)]
        for r, items in enumerate(rows, 1)
    }
    assert not indexed_tables(by_row, False)
    # A generic metric and a date can coexist without an index or unit field.
    by_row[1].append(dict(col=5, row=1, cached_value="Value" if en else "Значение"))
    for r in range(2, 5):
        by_row[r].append(dict(col=5, row=r, cached_value=str(r * 15)))
    [table] = indexed_tables(by_row, False)
    assert table.metadata[2] == "stub" and table.measures == {5}
