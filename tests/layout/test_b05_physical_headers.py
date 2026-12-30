"""The saved layout must retain physical coordinates independently of calendar sharing."""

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
from finance_context.layout.models import Layout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _book(path):
    buf = BytesIO()
    with Workbook(buf) as book:
        book.set_properties({"created": datetime(2026, 9, 1)})
        for name in ("Empty", "Filled", "Different"):
            sheet = book.add_worksheet(name)
            sheet.write_row("G6", ["USD", 2036, 2037, 2038])
            if name == "Filled":
                sheet.write_row("G7", ["Rent", 11, 13, 21])
                sheet.write_row("G8", ["Tax", 5, 8, 14])
            year = 2044 if name == "Different" else 2036
            sheet.write_row("G13", ["EUR", year, year + 1, year + 2])
            sheet.write_row("G14", ["Rent", 11, 13, 21])
            sheet.write_row("G15", ["Tax", 5, 8, 14])

        sheet = book.add_worksheet("TwoCalendars")
        for row, unit in ((6, "USD"), (13, "EUR")):
            sheet.write_row(f"A{row}", [unit, 2039, 2040, 2041])
            sheet.write_row(f"H{row}", ["янв.20", "фев.20", "мар.20", "апр.20"])
        for row, label in ((14, "Сборы"), (15, "Прокат")):
            sheet.write_row(f"A{row}", [label, 11, 21, 22, None, None, None, 11, 21, 22, 23])

        for code in ("CHF", "EUR"):
            other = "CHF" if code == "EUR" else "EUR"
            for case, token in (("Same", code), ("Other", other), ("Pair", "CHF/EUR"),
                                ("Alone", None), ("Bare", code)):
                sheet = book.add_worksheet(code + case)
                if case != "Bare":
                    sheet.write("H2", f"  Units: {code}  ")
                if token:
                    sheet.write_row("G4", ["FX quote", token, 0.954])
                sheet.write_row("G6", ["Item", "Note", 2032, 2033, 2034])
                sheet.write_row("G7", ["Cost", "base", 10, 11, 21])
                sheet.write_row("G8", ["Tax", "plan", 8, 9, 13])

            sheet = book.add_worksheet(code + "Plan")
            sheet.write("B2", "Единица расчёта: CHF")
            sheet.write_row("A4", ["Курс", code, 0.954])
            sheet.write_row("A6", ["Item", "Note", "Base", "Plan", "Forecast"])
            for i in range(5):
                sheet.write_row(6 + i, 0, [f"Tax {i}", 3, 10, 11, 21])

        for n in (2, 5):
            for case, cols in (
                ("Years", [2031, 2032, 2033, 2034]),
                ("Names", ["Base", "Plan", "Forecast", "Actual"]),
                ("Поля", ["База", "План", "Прогноз", "Факт"]),
            ):
                sheet = book.add_worksheet(f"{case}{n}")
                sheet.merge_range("K6:L6", "Units CHF")
                sheet.write_row("J10", ["Item", "Note", "Comment", *cols])
                for i in range(n):
                    sheet.write_row(10 + i, 9, [f"Cost {i}", 7 + i, None, 11 + i, 17, 21, 28])

        for name, formula, result in (
            ("Gap", None, None), ("Cached", '=""', "BLANK_TEXT"), ("Zero", "=1-1", 0),
            ("Missing", "=2+3", ""), ("Error", "=1/0", "#DIV/0!"), ("Text", '="memo"', "memo"),
        ):
            sheet = book.add_worksheet(name)
            sheet.write("AA1", "Редакция")
            sheet.write_row("Z5", ["Ед. изм.", None, "Статья", 2037, 2038, 2039])
            if formula:
                sheet.write_formula("AA5", formula, None, result)
            sheet.write_row("Z6", ["  тюк/сезон  ", None, "Аренда", 15, 21, 22])
            sheet.write_row("Z7", ["шт.", None, "Резерв", 13, 8, 16])
    with ZipFile(buf) as src, ZipFile(path, "w") as out:
        for entry in src.infolist():
            out.writestr(entry, src.read(entry).replace(b"<v>BLANK_TEXT</v>", b"<v/>"))


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def read(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("headers")
    src = dest / "headers.xlsx"
    _book(src)
    settings = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(src, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    live = layout_workbook(dest, cells=cells, settings=settings)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())
    sheets = {s.name: (s, t, i) for s, t, i in zip(live.sheets, saved.sheets, meta.sheets,
                                                   strict=True)}

    @cache
    def records(name):
        if cells is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in cells if c["sheet"] == name]

    def build(name, *ranges):
        current, stored, info = sheets[name]
        full = records(name)
        subset = []
        for rect in ranges:
            lo, _, hi = rect.partition(":")
            left, top = parse_addr(lo)
            right, bottom = parse_addr(hi or lo)
            subset.extend(
                c for c in full if left <= c["col"] <= right and top <= c["row"] <= bottom
            )
        for sheet in (current, stored):
            yield sheet, PhysicalCellIndex(
                sheet, info, reversed(subset), read_ranges=ranges,
                row_bounds=PhysicalCellIndex.row_bounds(name, full),
            )

    return build


def _units(index, addr):
    return [(u.location.addr, u.text) for owner in index.at(addr).owners for u in owner.units]


@pytest.mark.parametrize("name", ["Empty", "Filled", "Different"])
def test_calendar_alias_is_not_a_physical_header(read, name):
    for sheet, idx in read(name, "A1:XFD15"):
        top, bottom = sheet.blocks
        assert bool(top.rows) == (name == "Filled")
        assert (top.axis_ids == bottom.axis_ids) == (name != "Different")
        owner, = idx.at("J14").owners
        assert owner.axis.header.addr == "J13"
        assert owner.axis in idx.at("J13").axes
        assert idx.at("J6").axes
        assert _units(idx, "J14") == [("G13", "EUR")]
        # Calendar consumers read report_units before the shared corner.
        if top.axis_ids == bottom.axis_ids:
            assert bottom.report_units == ["EUR"]
    for _, idx in read(name, "G6:J8", "G14:J15"):
        assert idx.at("G13").kind == "unread"
        assert idx.at("J14").owners[0].axis.header.addr == "J13"
        assert _units(idx, "J14") == []


def test_two_calendars_keep_their_own_columns_on_a_repeated_header(read):
    for sheet, idx in read("TwoCalendars", "A13:K15"):
        first, second = sheet.blocks
        assert len(first.axis_ids) == 2 and first.axis_ids == second.axis_ids
        for col, key in zip("CI", second.axis_ids, strict=True):
            owner, = idx.at(col + "14").owners
            assert owner.axis.axis_id == key
            assert owner.axis.header.addr == col + "13"
            assert _units(idx, col + "14") == [("A13", "EUR")]


@pytest.mark.parametrize("code", ["CHF", "EUR"])
def test_quote_in_front_of_a_scenario_table(read, code):
    for sheet, idx in read(code + "Plan", "A1:E11"):
        assert sheet.blocks[0].kind == "params"
        assert _units(idx, "E7") == [("B2", "Единица расчёта: CHF")]
    for _, idx in read(code + "Plan", "A4:E11"):
        assert _units(idx, "E7") == []


@pytest.mark.parametrize("code", ["CHF", "EUR"])
@pytest.mark.parametrize("case", ["Same", "Other", "Pair", "Alone", "Bare"])
def test_quote_neither_supplies_nor_cancels_a_declaration(read, code, case):
    for ranges in [("A1:XFD8",), ("G4:I5", "H2:H3", "G6:K8")]:
        for _, idx in read(code + case, *ranges):
            expected = [] if case == "Bare" else [("H2", f"  Units: {code}  ")]
            assert _units(idx, "K7") == expected
    for _, idx in read(code + case, "G4:K8"):
        assert _units(idx, "K7") == []


@pytest.mark.parametrize("n", [2, 5])
@pytest.mark.parametrize("case", ["Names", "Поля", "Years"])
def test_numeric_note_does_not_start_the_amount_columns(read, case, n):
    for sheet, idx in read(f"{case}{n}", "K6:L9", "J10:P15"):
        kind = "timeline" if case == "Years" else {2: "matrix", 5: "params"}[n]
        assert sheet.blocks[0].kind == kind
        assert idx.at("K11").cached_value == "7"
        assert _units(idx, "K11") == []
        for col in "MNOP":
            assert _units(idx, col + "11") == [("K6", "Units CHF")]


@pytest.mark.parametrize("case", ["Gap", "Cached", "Zero", "Missing", "Error", "Text"])
def test_unit_field_spacer_depends_only_on_the_read_header(read, case):
    for ranges in [("A1:XFD7",), ("Z5:AE7",)]:
        for _, idx in read(case, *ranges):
            if case == "Cached":
                cell = idx.at("AA5")
                assert (cell.cache_type, cell.cached_value, cell.formula_raw) == ("str", "", '""')
            expected = [("Z6", "  тюк/сезон  ")] if case in ("Gap", "Cached") else []
            assert _units(idx, "AD6") == expected
    for _, idx in read(case, "Z5", "AB5:AE5", "Z6:AE7"):
        assert idx.at("AA5").kind == "unread"
        assert _units(idx, "AD6") == []
