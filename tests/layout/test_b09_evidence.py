"""Physical sources and read windows, with no oracle or product hints as inputs."""

from datetime import datetime
from functools import cache
from io import BytesIO
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook

from finance_context.excel.a1 import parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.measure_evidence import MeasureArea, Scope
from finance_context.layout.models import Layout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _quotes(book):
    for name, address, merged in (
        ("Covered", "O4", True), ("Adjacent", "N4", True), ("Single", "O4", False),
        ("Absent", None, True),
    ):
        sh = book.add_worksheet(name)
        if address:
            sh.write(address, " Единица расчёта: EUR ")
        sh.write("M7", "Курс валюты")
        if merged:
            sh.merge_range("N7:O7", "EUR")
        else:
            sh.write("N7", "EUR")
        sh.write("P7", 1.04)
        sh.write_row("M9", ["Статья", "Примечание", "Комментарий", 2039, 2040, 2041])
        sh.write_row("M10", ["Выручка", "План", "Начало", 21, 21, 21])
        sh.write_row("M11", ["Налог", "База", "Конец", 4, 5, 6])


def _fields(book):
    for name, obstacle in (
        ("Empty", None), ("Zero", ("=1-1", 0)), ("Error", ("=1/0", "#DIV/0!")),
        ("Missing", ("=3+1", "")), ("Memo", ('="memo"', "memo")),
    ):
        sh = book.add_worksheet(name)
        sh.write_row("Z5", ["Unit", None, "Item", "Actual", "Plan", "Base"])
        if obstacle:
            sh.write_formula("AA5", obstacle[0], None, obstacle[1])
        for row, label in enumerate(["Cost", "Tax", "Rent", "Goods", "Stores"], 6):
            sh.merge_range(f"Z{row}:AA{row}", "CHF")
            sh.write_row(f"AB{row}", [label, 5, 21, 39])


def _groups(book):
    left = "Командировки по России, тыс. руб."
    right = "Travel abroad, EUR"
    for name, titles in [
        ("Pay", ("USD", "EUR")), ("Short", ("тыс. руб.", "EUR")),
        ("Long", (left, right)), ("Swap", (right, left)), ("Removed", (left, "")),
        ("Rent", ("Warehouse rental by site, USD", "EUR")),
        ("Note", ("Справочно: аренда, USD", "EUR")),
        ("Negative", ("Not payable in dollars, USD", "EUR")),
        ("Mention", ("USD budget estimate", "EUR")),
        ("Quote", ("FX quote, USD", "EUR")),
    ]:
        sh = book.add_worksheet(name)
        for rect, text in zip(["E5:I5", "J5:L5"], titles, strict=True):
            sh.merge_range(rect, text)
        sh.write_row("F7", ["Item", 2039, 2040, 2041, 2039, 2040, 2041])
        sh.write_row("F8", ["Оплаты", 15, 21, 27, 12, 21, 39])
        sh.write_row("F9", ["Duty", 8, 9, 10, 11, 12, 13])


def _blocks(book):
    for width, filled in [(4, False), (5, False), (6, False), (5, True)]:
        sh = book.add_worksheet(f"Width{width}{filled}")
        for row, title, size in [(5, "USD", 5), (13, "EUR", width)]:
            sh.write_row(f"D{row}", [title, *range(2036, 2036 + size)])
            sh.write_row(f"N{row}", ["янв.20", "фев.20", "мар.20", "апр.20"])
            if filled or row == 13:
                for i, label in enumerate(["Аренда", "Пошлина"], row + 1):
                    sh.write_row(f"D{i}", [label, *range(20, 20 + size)])
                    sh.write_row(f"N{i}", [20, 21, 22, 23])

    for name in ["Default", "Filled", "Footnote", "Override", "Conflict", "NoReport"]:
        sh = book.add_worksheet(name)
        if name != "NoReport":
            sh.write("D2", "Currency: GBP")
        if name not in {"Default", "Filled"}:
            sh.write("D12", "Справочно: курс GBP здесь не применяется, единицы указаны в заголовке")
        if name == "Conflict":
            sh.write("D11", "Единица измерения: EUR")
        local = "руб." if name in {"Override", "Conflict"} else "Item"
        for row, title in [(5, "USD"), (13, local)]:
            sh.write_row(f"D{row}", [title, 2036, 2037, 2038])
            if row != 5 or name == "Filled":
                sh.write_row(f"D{row+1}", ["Аренда", 21, 21, 21])
                sh.write_row(f"D{row+2}", ["Прочее", 7, 8, 9])


def _paired(book):
    for name in ("Merged", "Repeated", "Hidden", "Reversed"):
        sh = book.add_worksheet(name)
        sh.write("C6", "Item")
        for n in range(5):
            col = 3 + 2 * n
            if name == "Repeated":
                sh.write_row(4, col, [2040 + n] * 2)
            else:
                sh.merge_range(4, col, 4, col + 1, 2040 + n)
            sh.write_row(5, col, ["EUR", "USD"] if name == "Reversed" else ["USD", "EUR"])
        for row, item in enumerate(["Travel", "Meals", "Materials"], 7):
            sh.write_row(f"C{row}", [item, *[None if (row, c) == (8, 5) else 21
                                           for c in range(4, 14)]])
        if name == "Hidden":
            sh.set_column("F:F", None, None, {"hidden": True})


def _grid(book):
    sh = book.add_worksheet("Sites")
    sh.merge_range("B2:F2", "Командировки, тыс. руб.")
    sh.set_row(6, None, None, {"hidden": True})
    sh.set_column("D:D", None, None, {"hidden": True})
    for row in range(3, 9):
        sh.write_row(f"B{row}", [21] * 5)
    sh.write_formula("C3", "=7+14", None, "")
    sh.write_formula("E4", '=""', None, "EXPLICIT_EMPTY")
    sh.write("B5", 0)
    sh.write("F5", "—")
    sh.write_formula("C6", "=1/0", None, "#DIV/0!")
    sh.write("D7", 45000, book.add_format({"num_format": 17}))
    sh.write("D8", "0024", book.add_format({"num_format": 49}))


def _transfer(book):
    for name in ["Plain", "Formula", "Shifted", "Without"]:
        sh = book.add_worksheet(name)
        if name in {"Plain", "Formula"}:
            sh.write("H2", "  Units: CHF  ")
            sh.write_row("G4", ["FX quote", "CHF", 0.954])
            if name == "Formula":
                sh.write_formula("H4", '="CHF"', None, "CHF")
            sh.write_row("G6", ["Item", "Note", 2032, 2033, 2034])
            sh.write_row("G7", ["Expenses", "base", 12, 16, 21])
            sh.write_row("G8", ["Tax", "plan", 15, 18, 22])
        else:
            if name == "Shifted":
                sh.write("E8", "Units: CAD")
            sh.write_row("B11", ["FX quote", None, None, None, 0.954])
            sh.merge_range("C11:E11", "GBP")
            sh.write_row("B13", ["Item", "Note", "Code", "Remark", 2044, 2045, 2046])
            sh.write_row("B14", ["Storage", "base", "C57", "", 21, 21, 21])
            sh.write_row("B15", ["Penalty", "base", "C58", "", 16, 17, 18])


def _numerals(book):
    sh = book.add_worksheet("Numerals")
    sh.write_row("B4", ["Показатель", "Ед. изм.", 2031, 2032, 2033])
    for row, (unit, raw, fmt) in enumerate([
        ("тыс. руб.", 235, "#,##0"),
        ("RUB ×1", 235000, "#,##0,"),
        ("RUB", 235000, "#,##0,"),
        ("тыс. руб.", 235000, '#,##0, "тыс. руб."'),
        ("USD", 0, '0 "CHF";0 "GBP";0 "USD"'),
        ("EUR", -3, '0 "EUR";0 "GBP"'),
        ("EUR per pallet", 12, None),
        ("руб./кВт·ч", 12, "0.00"),
        ("rub", 21, "0"),
        ("QQQ", 21, "0"),
        ("USD/EUR", 12, "0"),
        ("USD/1", 12, "0"),
        ("тыс. м", 3, "0"),
        ("шт.", 3, "0"),
        ("%", 0.15, "0.0%"),
        ("USD", 235000, None),
        ("kW", 12, None),
    ], 5):
        sh.write_row(f"B{row}", [f"Расходы {row}", unit, raw, raw, raw])
        if fmt:
            sh.write(f"D{row}", raw, book.add_format({"num_format": fmt}))


def _edge_cases(book):
    for name, gap in [
        ("Clean", None), ("String", "EXPLICIT_EMPTY"), ("Space", " "),
        ("Unknown", ""), ("Blocked", 0),
    ]:
        sh = book.add_worksheet(name)
        sh.write_row("B8", ["Ед. изм.", None, "Статья", 2042, 2043, 2044])
        if gap is not None:
            sh.write_formula("C8", '=""' if gap == "EXPLICIT_EMPTY" else "=0", None, gap)
        for row, label in enumerate(["Оплата", "Доставка", "Налоги"], 9):
            sh.merge_range(f"B{row}:C{row}", "тыс. руб.")
            sh.write_row(f"D{row}", [label, 10, 21, 14])

    for name, title in [("Own", "руб."), ("OwnNote", "Примечание, руб."),
                        ("OwnNot", "Не в евро, EUR"), ("OwnFX", "Курс ЦБ, EUR")]:
        sh = book.add_worksheet(name)
        sh.write("D2", "Units: CHF")
        sh.write("D8", title)
        sh.write_row("D9", ["Item", 2042, 2043, 2044])
        sh.write_row("D10", ["Taxes", 2, 3, 4])
        sh.write_row("D11", ["Wages", 17, 21, 31])

    sh = book.add_worksheet("Split")
    sh.merge_range("C2:E2", "Units: USD")
    sh.merge_range("F2:H2", "Units: EUR")
    sh.write_row("B5", ["Metric", 2040, 2041, 2042, 2040, 2041, 2042])
    sh.write_row("B6", ["Storage", 5, 21, 10, 5, 21, 10])
    sh.write_row("B7", ["Delivery", 6, 9, 10, 4, 15, 11])

    sh = book.add_worksheet("Double")
    sh.write("B3", "Units: USD ×1")
    sh.write("B4", "Units: USD thousands")
    sh.write_row("B5", ["Item", 2041, 2042, 2043])
    sh.write_row("B6", ["Rent", 21, 22, 23])
    sh.write_row("B7", ["Tax", 10, 13, 17])

    sh = book.add_worksheet("Foreign")
    sh.write("B2", "Units: USD")
    for row in (4, 9):
        sh.write_row(f"B{row}", ["Label", 2041, 2042, 2043])
        sh.write_row(f"B{row+1}", ["Sales", 21, 21, 21])
        sh.write_row(f"B{row+2}", ["Taxes", 4, 4, 4])

    sh = book.add_worksheet("Context")
    sh.write_row("B3", ["Metric", "Unit", 2046, 2047, 2048])
    for row, label in enumerate(["Delivery", "FX quote", "Примечание", "Не применяется"], 4):
        sh.write_row(f"B{row}", [label, "CHF", 21, 21, 21])

    sh = book.add_worksheet("Across")
    sh.write("B2", "Units: EUR")
    sh.write("B4", "FX quote")
    sh.merge_range("C4:D4", "GBP")
    sh.write("E4", 1.25)
    sh.write_row("B6", ["Item", 2046, 2047, 2048])
    sh.write_row("B7", ["Travel", 21, 21, 21])
    sh.write_row("B8", ["Rental", 12, 18, 10])


def workbook(path):
    buf = BytesIO()
    with Workbook(buf) as book:
        book.set_properties({"created": datetime(2026, 2, 12)})
        _quotes(book)
        _fields(book)
        _groups(book)
        _blocks(book)
        _paired(book)
        _grid(book)
        _transfer(book)
        _numerals(book)
        _edge_cases(book)
    with ZipFile(buf) as source, ZipFile(path, "w") as dest:
        for entry in source.infolist():
            data = source.read(entry).replace(b"<v>EXPLICIT_EMPTY</v>", b"<v/>")
            if entry.filename == "xl/sharedStrings.xml":
                phonetic = b'<rPh sb="0" eb="2"><t>reading</t></rPh>'
                data = data.replace(b"<t>kW</t>", b"<t>kW</t>" + phonetic)
            dest.writestr(entry, data)


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def indexes(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("measure")
    path = dest / "measures.xlsx"
    workbook(path)
    settings = Settings(parse_streaming=request.param, layout_columnar_facts=request.param,
                        _env_file=None)
    meta = parse_workbook(path, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    data = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, settings=settings, cells=data)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())
    sheets = {s.name: (s, t, info) for s, t, info in
              zip(layout.sheets, saved.sheets, meta.sheets, strict=True)}

    @cache
    def records(name):
        if data is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in data if c["sheet"] == name]

    def build(name, *ranges):
        current, stored, info = sheets[name]
        full = records(name)
        cropped = []
        for rect in ranges or ("A1:AZ50",):
            start, _, end = rect.partition(":")
            left, top = parse_addr(start)
            right, bottom = parse_addr(end or start)
            cropped.extend(c for c in full if top <= c["row"] <= bottom
                           and left <= c["col"] <= right)
        for sheet, cells in ((current, cropped), (stored, reversed(cropped))):
            yield PhysicalCellIndex(
                sheet, info, cells, read_ranges=ranges or ("A1:AZ50",),
                row_bounds=PhysicalCellIndex.row_bounds(name, full),
            )

    return build


def _area(index, sheet, values, headings, shared=()):
    return MeasureArea(index, Scope(sheet, values, headings, shared))


def _basis(fact):
    return [(s.location.addr, s.text) for s in fact.sources]


def test_declaration_behind_a_merged_quote(indexes):
    for name, addr in [("Covered", "O4"), ("Adjacent", "N4"), ("Single", "O4")]:
        for idx in indexes(name):
            target = idx.at("R10")
            assert target.owners[0].axis.header.addr == "R9"
            assert idx.at(addr).cached_value == " Единица расчёта: EUR "
            item, = _area(idx, name, "P10:R11", "M4:R9").at("R10")
            assert item.unit.value.numerator.code == "EUR"
            assert _basis(item.unit) == [(addr, " Единица расчёта: EUR ")]
            assert ("N7", "quote") in {(s.location.addr, s.role) for s in item.sources}
            assert item.storage_scale.status == "unknown"
    for name, ranges in [("Covered", ("M5:R11",)), ("Absent", ())]:
        for idx in indexes(name, *ranges):
            item, = _area(idx, name, "P10:R11", "M4:R9").at("R10")
            assert item.unit.status == "unknown" and item.unit.value is None
            if ranges:
                assert ("O4", "unread") in {(e.location.addr, e.reason) for e in item.limits}


def test_a_merge_cannot_shortcut_the_header_path(indexes):
    for name in ["Empty", "Zero", "Error", "Missing", "Memo"]:
        for idx in indexes(name):
            assert idx.at("Z6").location.merge == "Z6:AA6"
            item, = _area(idx, name, "AC6:AE10", "Z5:AE5").at("AD6")
            if name == "Empty":
                assert _basis(item.unit) == [("Z6", "CHF")]
                assert [p.addr for p in item.unit.sources[0].path] == ["Z5", "AA5", "AB5"]
            else:
                assert item.unit.status == "unknown" and item.unit.value is None
                assert any(e.location.addr == "AA5" for e in item.limits)
    for idx in indexes("Empty", "Z5", "AB5:AE5", "Z6:AE10"):
        assert idx.at("AA5").kind == "unread"
        item, = _area(idx, "Empty", "AC6:AE10", "Z5:AE5").at("AD6")
        assert item.unit.status == "unknown" and item.unit.value is None


def _check(item):
    assert item.version == "fcb.measure/1"
    for fact in (item.unit, item.storage_scale, item.display_divisor):
        if fact.status == "confirmed":
            assert fact.value is not None and fact.sources
        else:
            assert fact.value is None and fact.reason
        if fact.status == "conflict":
            assert len({s.location for s in fact.sources}) >= 2
        for source in fact.sources:
            assert source.location.sheet == item.location.sheet and source.text
            assert source.version == item.version and source.region and source in item.sources
            assert source.role not in {"mention", "negation", "note", "quote"}


@pytest.mark.parametrize("name,left,right", [
    ("Pay", "USD", "EUR"), ("Short", "RUB", "EUR"), ("Long", "RUB", "EUR"),
    ("Swap", "EUR", "RUB"), ("Removed", "RUB", None), ("Rent", "USD", "EUR"),
    ("Negative", None, "EUR"), ("Mention", None, "EUR"), ("Note", None, "EUR"),
    ("Quote", None, "EUR"),
])
def test_independent_groups(indexes, name, left, right):
    for idx in indexes(name):
        area = _area(idx, name, "G8:L9", "E5:L7")
        for col, expected, merge, region in [
            ("H", left, "E5:I5", "G8:I9"), ("K", right, "J5:L5", "J8:L9"),
        ]:
            for row in ("8", "9"):
                item, = area.at(col + row)
                _check(item)
                assert item.label.addr == "F" + row
                assert item.axis.header.addr == col + "7" and item.axis.period_key == "2040"
                assert item.cached_value == ("21" if row == "8" else "9" if col == "H" else "12")
                if not expected:
                    assert item.unit.status == "unknown" and not item.unit.sources
                    continue
                assert item.unit.value.numerator.code == expected
                source, = item.unit.sources
                anchor = merge.split(":")[0]
                assert (source.location.merge, source.region) == (merge, region)
                assert _basis(item.unit) == [(anchor, idx.at(anchor).cached_value)]
                assert item.storage_scale.value == (1000 if expected == "RUB" else None)


def test_only_explicitly_shared_evidence_can_cross_tables(indexes):
    for name in ["Default", "Filled", "Footnote", "Override", "Conflict", "NoReport"]:
        for idx in indexes(name):
            shared = ("D2:G2",)
            first, = _area(idx, name, "E6:G7", "D5:G5", shared).at("F6")
            later, = _area(idx, name, "E14:G15", "D10:G13", shared).at("F14")
            _check(first)
            _check(later)
            if name == "Filled":
                assert _basis(first.unit) == [("D5", "USD")]
            else:
                assert first.kind == "empty" and first.unit.status == "not_applicable"
            if name == "Conflict":
                assert later.unit.status == "conflict"
                assert _basis(later.unit) == [("D11", "Единица измерения: EUR"), ("D13", "руб.")]
            elif name == "NoReport":
                assert later.unit.status == "unknown"
            elif name == "Override":
                assert _basis(later.unit) == [("D13", "руб.")]
            else:
                assert _basis(later.unit) == [("D2", "Currency: GBP")]
                alone, = _area(idx, name, "E14:G15", "D10:G13").at("F14")
                assert alone.unit.status == "unknown"
            assert not any(s.location.addr == "D12" for s in later.unit.sources)


def test_physical_rulers_without_currency_from_the_previous_table(indexes):
    for width, filled in [(4, False), (5, False), (6, False), (5, True)]:
        name = f"Width{width}{filled}"
        for idx in indexes(name):
            area = _area(idx, name, "E14:Q15", "D13:Q13")
            for key, header in [("F14", "F13"), ("O14", "O13")]:
                item, = area.at(key)
                assert item.axis.header.addr == header
                assert _basis(item.unit) == [("D13", "EUR")]
            if width == 4:
                for key in ("I14", "I15"):
                    item, = area.at(key)
                    assert item.kind == "empty" and item.block_id is None and item.axis is None
                    assert item.unit.value is None
            if width == 6:
                item, = area.at("J14")
                assert (item.axis.header.addr, item.axis.period_key) == ("J13", "2041")
                assert _basis(item.unit) == [("D13", "EUR")]
        for idx in indexes(name, "D5:Q7", "D14:Q15"):
            item, = _area(idx, name, "E14:Q15", "D13:Q13").at("F14")
            assert item.unit.status == "unknown" and not item.unit.sources
            assert any(e.location.addr == "D13" and e.reason == "unread" for e in item.limits)


@pytest.mark.parametrize("name", ["Merged", "Repeated", "Hidden", "Reversed"])
def test_paired_columns(indexes, name):
    for idx in indexes(name):
        area = _area(idx, name, "D7:M9", "C5:M6")
        items = [area.at(f"{col}{row}")[0] for row in range(7, 10) for col in "DEFGHIJKLM"]
        assert len(items) == 30
        assert [i.location.addr for i in items if i.kind == "empty"] == ["E8"]
        for item in items:
            _check(item)
            col = item.location.col
            hidden = name == "Hidden" and col == 6
            assert item.location.col_hidden == hidden
            if item.kind == "empty":
                assert item.unit.value is None
                continue
            source, = item.unit.sources
            assert source.location.col == col and source.location.row == 6
            assert source.location.col_hidden == hidden
            assert source.text == ("EUR" if (col % 2 == 1) != (name == "Reversed") else "USD")
            assert item.unit.value.numerator.code == source.text and item.cached_value == "21"


def test_slots_and_external_header(indexes):
    for idx in indexes("Sites"):
        area = _area(idx, "Sites", "B3:F8", "B2:F2")
        addresses = [f"{c}{r}" for r in range(3, 9) for c in "BCDEF"]
        items = {addr: area.at(addr)[0] for addr in addresses}
        assert len({i.location for i in items.values()}) == len(items) == 30
        assert items["C3"].kind == "uncached_formula" and items["C3"].formula_raw == "7+14"
        assert items["E4"].kind == "text" and items["E4"].cached_value == ""
        assert items["F5"].kind == "dash" and items["C6"].kind == "error"
        assert items["D7"].location.row_hidden and items["D7"].location.col_hidden
        assert (items["D7"].number_format, items["D8"].number_format) == ("mmm-yy", "@")
        assert items["B5"].kind == "zero" and items["B5"].cached_value == "0"
        for item in items.values():
            _check(item)
            if item.kind in {"number", "zero"}:
                assert _basis(item.unit) == [("B2", "Командировки, тыс. руб.")]
                assert item.storage_scale.value == 1000
            else:
                assert item.unit.value is None
        with pytest.raises(ValueError):
            area.at("G8")
        with pytest.raises(ValueError):
            _area(idx, "Other", "B3:F8", "B2:F2")
    for idx in indexes("Sites", "B2:F7", "B8:E8"):
        item, = _area(idx, "Sites", "B3:F8", "B2:F2").at("F8")
        assert item.kind == "unread" and item.unit.status == "unknown"
    for idx in indexes("Sites", "C2:F8", "B3:B8"):
        item, = _area(idx, "Sites", "B3:F8", "B2:F2").at("F8")
        assert item.unit.status == "unknown"


def test_quote_transfers_to_a_different_column_and_language(indexes):
    for name in ["Plain", "Formula"]:
        for idx in indexes(name):
            item, = _area(idx, name, "I7:K8", "G2:K6").at("K7")
            assert _basis(item.unit) == [("H2", "  Units: CHF  ")]
            assert any(s.location.addr == "H4" and s.role == "quote" for s in item.sources)
    for name in ["Shifted", "Without"]:
        for idx in indexes(name):
            item, = _area(idx, name, "F14:H15", "B8:H13").at("G14")
            assert _basis(item.unit) == ([("E8", "Units: CAD")] if name == "Shifted" else [])
            assert item.unit.status == ("confirmed" if name == "Shifted" else "unknown")


def test_raw_storage_and_active_display_section(indexes):
    for idx in indexes("Numerals"):
        area = _area(idx, "Numerals", "D5:F21", "B4:F4")
        rows = {r: area.at("D" + str(r))[0] for r in range(5, 22)}
        for item in rows.values():
            _check(item)
        for r, expected in [
            (5, ("235", 1000, 1)), (6, ("235000", 1, 1000)), (7, ("235000", None, 1000)),
            (8, ("235000", None, 1000)), (20, ("235000", None, None)),
        ]:
            item = rows[r]
            actual = item.cached_value, item.storage_scale.value, item.display_divisor.value
            assert actual == expected
        for r in (5, 6):
            assert rows[r].storage_scale.sources[0].location.addr == f"C{r}"
            assert rows[r].display_divisor.sources[0].location.addr == f"D{r}"
        assert rows[9].unit.value.numerator.code == "USD"
        assert rows[10].unit.status == "conflict"
        assert rows[11].unit.value.denominator.family == "count"
        assert rows[12].unit.value.denominator.family == "physical"
        assert rows[12].unit.value.denominator.code == "kWh"
        for r in range(13, 17):
            assert rows[r].unit.status == "unknown"
        assert rows[17].unit.value.numerator.family == "physical"
        assert rows[18].unit.value.numerator.family == "count"
        assert rows[19].unit.value.numerator.family == "one"
        assert rows[19].display_divisor.value is None
        assert _basis(rows[21].unit) == [("C21", "kW")]


def test_russian_unit_field_requires_a_certified_blank(indexes):
    for name in ["Clean", "String", "Unknown", "Space", "Blocked"]:
        for idx in indexes(name):
            item, = _area(idx, name, "E9:G11", "B8:G8").at("F9")
            _check(item)
            if name in {"Clean", "String"}:
                assert _basis(item.unit) == [("B9", "тыс. руб.")]
                assert item.storage_scale.value == 1000
            else:
                assert item.unit.status == "unknown"
                assert any(x.location.addr == "C8" for x in item.limits)


def test_local_banner_and_same_unit_scale_conflict(indexes):
    for name in ["Own", "OwnNote", "OwnNot", "OwnFX"]:
        for idx in indexes(name):
            item, = _area(idx, name, "E10:G11", "D8:G9", ("D2:G2",)).at("F10")
            assert _basis(item.unit) == ([("D8", "руб.")] if name == "Own" else
                                         [("D2", "Units: CHF")])
    for idx in indexes("Double"):
        item, = _area(idx, "Double", "C6:E7", "B3:E5").at("D6")
        _check(item)
        assert item.unit.value.numerator.code == "USD"
        assert item.storage_scale.status == "conflict"


def test_even_shared_merged_sources_respect_column_geometry(indexes):
    for idx in indexes("Split"):
        area = _area(idx, "Split", "C6:H7", "B5:H5", ("C2:H2",))
        left, = area.at("D6")
        right, = area.at("G6")
        assert _basis(left.unit) == [("C2", "Units: USD")]
        assert _basis(right.unit) == [("F2", "Units: EUR")]
        assert left.unit.sources[0].region == "C6:E7"
        assert right.unit.sources[0].region == "F6:H7"


def test_cropped_or_crossed_ruler_cannot_lend_its_currency(indexes):
    for idx in indexes("Foreign"):
        first, = _area(idx, "Foreign", "C5:E6", "B2:E4").at("D5")
        assert _basis(first.unit) == [("B2", "Units: USD")]
        for band in ("B9:E9", "B2:E4", "B2:E9"):
            second, = _area(idx, "Foreign", "C10:E11", band).at("D10")
            assert second.unit.status == "unknown" and second.unit.value is None
            assert second.axis.header.addr == "D9"


def test_unknown_anchor_does_not_change_the_other_group(indexes):
    for idx in indexes("Pay", "F5:L9", "E6:E9"):
        area = _area(idx, "Pay", "G8:L9", "E5:L7")
        left, = area.at("H8")
        right, = area.at("K8")
        assert left.unit.status == "unknown"
        assert _basis(right.unit) == [("J5", "EUR")]


def test_field_in_a_quote_or_note_is_not_an_amount_declaration(indexes):
    for idx in indexes("Context"):
        area = _area(idx, "Context", "D4:F7", "B3:F3")
        cost, = area.at("E4")
        assert _basis(cost.unit) == [("C4", "CHF")]
        for row in [5, 6, 7]:
            item, = area.at(f"E{row}")
            assert item.unit.status == "unknown" and item.unit.value is None


def test_merged_quote_over_a_value_column_is_still_a_quote(indexes):
    for idx in indexes("Across"):
        area = _area(idx, "Across", "C7:E8", "B2:E6")
        for address in ["C7", "D7", "E7"]:
            item, = area.at(address)
            assert _basis(item.unit) == [("B2", "Units: EUR")]
