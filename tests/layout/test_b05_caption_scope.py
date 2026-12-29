"""R5. Distinguish the part of a caption row that was read from its physical extent."""

from datetime import datetime
from functools import cache
from io import BytesIO
from random import Random
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook

from finance_context.excel.a1 import parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _table(sheet):
    sheet.write_row("F7", ["Показатель", "Примечание", 2036, 2037, 2038])
    sheet.write_row("F8", ["Выручка", None, 13, 17, 19])
    sheet.write_row("F9", ["Расходы", None, 5, 7, 9])


def _adjacent(book):
    for name, start in (("Touch", 23), ("Apart", 22), ("Cut", 25), ("East edge", 31),
                        ("Unmarked", 23)):
        sheet = book.add_worksheet(name)
        sheet.write_row(4, start, ["Year", "Sales", "Fees", "Tax", "Rent"])
        for i in range(1, 5):
            last = None if i == 3 and name == "Cut" else 44 + i
            sheet.write_row(4 + i, start, [2020 + i, 11 + i, 22 + i, 33 + i, last])
        sheet.write_row("AB11", ["Показатель", "Примечание", 2036, 2037, 2038])
        sheet.write_row("AB12", ["Доход", None, 17, 18, 19])
        sheet.write_row("AB13", ["Расход", None, 8, 9, 10])
        span = "AD8:AE8" if name == "East edge" else "AD8:AF8"
        text = "CHF" if name == "Unmarked" else "  Единица измерения: CHF  "
        sheet.merge_range(span, text)


def _corners(book):
    for axis in ("Across", "Down"):
        for kind in ("Clean", "Rate", "Label", "Amount", "Reversed", "Explicit"):
            sheet = book.add_worksheet(axis + kind)
            corner = "Units: CHF" if kind == "Explicit" else "CHF"
            if axis == "Down":
                sheet.write_row("AB11", [corner, "Rent", "Sales", "Fees"])
                for i in range(4):
                    sheet.write_row(11 + i, 27, [2031 + i, 13 + i, 19 + i, 7 + i])
            else:
                sheet.write_row("AB11", [corner, "FY 2031", "FY 2032", "FY 2033"])
                sheet.write_row("AB12", ["Rent", 13, 14, 15])
                sheet.write_row("AB13", ["Sales", 19, 20, 21])
            if kind in ("Rate", "Label", "Explicit"):
                sheet.write("Q11", "Курс CHF/JPY")
            if kind in ("Rate", "Amount", "Explicit"):
                sheet.write("AS11", 179.25)
            if kind == "Reversed":
                sheet.write("Q11", 179.25)
                sheet.write("AS11", "Spot CHF/JPY")


def _book(path):
    data = BytesIO()
    with Workbook(data) as book:
        book.set_properties({"created": datetime(2026, 2, 14)})
        _adjacent(book)
        _corners(book)
        for name, value in (("Blank", None), ("Empty text", "EMPTY_CACHE"), ("Spaces", "  "),
                            ("Uncached", ""), ("Fault", "#DIV/0!"), ("Zero", 0),
                            ("Comment", "Updated"), ("Numeric text", "0.72")):
            sheet = book.add_worksheet(name)
            sheet.write_row("AH15", ["Item", "Note", 2040, 2041, 2042])
            sheet.write_row("AH16", ["Income", None, 11, 17, 19])
            sheet.write_row("AH17", ["Rent", None, 8, 9, 10])
            sheet.merge_range("AJ10:AL10", "CAD")
            if value is not None:
                formula = {"Empty text": '=""', "Uncached": "=2+3", "Fault": "=1/0",
                           "Zero": "=1-1"}.get(name, f'="{value}"')
                sheet.write_formula("AG10", formula, None, value)
        wide = book.add_worksheet("Wide header")
        _table(wide)
        wide.merge_range("H4:AY4", "EUR")
        for name in ("Курс", "Шапка", "Скрыто", "Явно"):
            sheet = book.add_worksheet(name)
            _table(sheet)
            sheet.merge_range("H4:J4", "EUR")
            if name != "Шапка":
                sheet.write("A4", "Курс EUR/CHF")
                sheet.write("M4", 0.941)
            if name == "Скрыто":
                sheet.set_column("M:M", 12, None, {"hidden": True})
            if name == "Явно":
                sheet.write("G2", "  Единица измерения: EUR  ")

        for name in ("Left", "Right", "Both", "Plain", "Wide", "Standalone", "Two merges"):
            sheet = book.add_worksheet(name)
            sheet.write_row("J9", ["Item", "Note", 2042, 2043, 2044, 2045])
            sheet.write_row("J10", ["Sales", None, 17, 18, 19, 20])
            sheet.write_row("J11", ["Rent", None, 6, 7, 8, 9])
            if name not in ("Right", "Plain"):
                sheet.write_row("E6", ["Item", 2021, 2022])
                sheet.write_row("E7", ["Cost", 11, 18])
                sheet.write_row("E8", ["Tax", 15, 19])
            if name in ("Right", "Both", "Two merges"):
                sheet.write_row("R6", ["Item", 2051, 2052])
                sheet.write_row("R7", ["Income", 31, 18])
                sheet.write_row("R8", ["Tax", 15, 19])
            if name == "Wide":
                sheet.merge_range("L6:O6", "GBP")
            elif name == "Two merges":
                sheet.merge_range("L6:M6", "GBP")
                sheet.merge_range("N6:O6", "USD")
            else:
                sheet.write("L6", "GBP")
            if name in ("Left", "Wide"):
                sheet.write("S6", 1.257)
                sheet.write("T6", "Spot GBP/USD")
            if name == "Right":
                sheet.write("A6", "GBP/USD")
                sheet.write("B6", 1.257)

        for name in ("West", "East", "Table", "Text", "Formula", "Number", "Error", "Missing"):
            sheet = book.add_worksheet(name)
            _table(sheet)
            if name in ("West", "East", "Table"):
                sheet.merge_range("I3:K3", "EUR")
                if name == "Table":
                    sheet.write_row("A1", ["Item", 2021, 2022])
                    sheet.write_row("A2", ["Fees", 17, 19])
                    sheet.write_row("A3", ["Rent", 11, 12])
                else:
                    col = 0 if name == "West" else 14
                    sheet.write_row(0, col, ["Year", "Sales", "Rent"])
                    for i in range(1, 5):
                        sheet.write_row(i, col, [2020 + i, 12 * i, 5 * i])
            else:
                sheet.merge_range("I3:K3", "  USD  ")
                note = "Смета уточнена — проект"
                if name == "Text":
                    sheet.write("G3", note)
                elif name == "Formula":
                    sheet.write_formula("G3", f'="{note}"', None, note)
                elif name == "Error":
                    sheet.write_formula("G3", "=1/0", None, "#DIV/0!")
                else:
                    sheet.write_formula("G3", "=3/4", None, "" if name == "Missing" else 0.75)

    # XlsxWriter writes an untyped cache for "". Preserve t="str" with an empty v.
    with ZipFile(data) as source, ZipFile(path, "w") as target:
        for entry in source.infolist():
            target.writestr(entry, source.read(entry).replace(b"<v>EMPTY_CACHE</v>", b"<v/>"))


def _includes(rect, cell):
    start, _, end = rect.partition(":")
    left, top = parse_addr(start)
    right, bottom = parse_addr(end or start)
    return left <= cell["col"] <= right and top <= cell["row"] <= bottom


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def index(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("caption_scope")
    path = dest / "physical.xlsx"
    _book(path)
    cfg = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(path, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=cfg)
    sheets = {s.name: s for s in layout.sheets}
    infos = {s.name: s for s in meta.sheets}

    @cache
    def records(name):
        data = cells if cells is not None else _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in data if c["sheet"] == name]

    def build(name, *ranges, proof=False):
        rows = records(name)
        visible = [c for c in rows if any(_includes(rect, c) for rect in ranges)]
        Random(2043).shuffle(visible)
        kwargs = {}
        if proof:
            kwargs["row_bounds"] = PhysicalCellIndex.row_bounds(name, iter(rows))
        return PhysicalCellIndex(
            sheets[name], infos[name], iter(visible), read_ranges=ranges, **kwargs,
        )

    return build


def _units(index, addr):
    owner, = index.at(addr).owners
    return [(s.location.addr, s.text, s.location.merge) for s in owner.units]


@pytest.mark.parametrize("stream", [False, True], ids=["loaded", "stream"])
def test_two_books_can_have_identical_layout_and_visible_cells(tmp_path, stream):
    fragments = []
    for quote in (True, False):
        dest = tmp_path / str(quote)
        dest.mkdir()
        path = dest / "book.xlsx"
        with Workbook(path) as book:
            sheet = book.add_worksheet("Report")
            _table(sheet)
            sheet.merge_range("H4:J4", "EUR")
            if quote:
                sheet.write("A4", "Rate EUR/CHF")
                sheet.write("M4", 0.941)
        cfg = Settings(parse_streaming=stream, _env_file=None)
        meta = parse_workbook(path, dest, settings=cfg)
        compile_workbook(dest, settings=cfg)
        cells = None if stream else read_parquet(dest / "ir/cells.parquet")
        layout, = layout_workbook(dest, cells=cells, settings=cfg).sheets
        info, = meta.sheets
        records = _read_layout_sheet(dest, info.name, meta.model_dump()) if stream else cells
        crop = [c for c in records if _includes("B1:L20", c)]
        fragments.append((layout, info, crop))
        partial = PhysicalCellIndex(layout, info, crop, read_ranges=["B1:L20"])
        assert _units(partial, "I8") == []
        checked = PhysicalCellIndex(
            layout, info, crop, read_ranges=["B1:L20"],
            row_bounds=PhysicalCellIndex.row_bounds(info.name, records),
        )
        assert _units(checked, "I8") == ([] if quote else [("H4", "EUR", "H4:J4")])
    assert fragments[0] == fragments[1]


def test_merge_cannot_certify_a_cropped_quote(index):
    for name in ("Курс", "Шапка", "Скрыто"):
        part = index(name, "B1:L20")
        assert part.at("A4").kind == part.at("M4").kind == "unread"
        assert part.at("H4").cached_value == "EUR"
        assert _units(part, "I8") == []
    assert _units(index("Явно", "B1:L20"), "I8") == [
        ("G2", "  Единица измерения: EUR  ", None),
    ]


def test_independent_bounds_distinguish_identical_crops_without_reading_more_cells(index):
    for name in ("Курс", "Скрыто", "Шапка"):
        expected = [("H4", "EUR", "H4:J4")] if name == "Шапка" else []
        for rect in ("A1:M20", "B1:L20"):
            sheet = index(name, rect, proof=True)
            assert _units(sheet, "I8") == expected
            if rect == "B1:L20":
                assert sheet.at("A4").kind == sheet.at("M4").kind == "unread"
        lost = index(name, "A1:G20", "I1:M20", proof=True)
        assert lost.at("H4").kind == "unread"
        assert _units(lost, "I8") == []


def test_only_the_implicit_caption_row_needs_both_margins(index):
    partial = ("F5:J9", "H4:J4")
    assert _units(index("Шапка", *partial), "I8") == []
    for name, expected in [("Курс", []), ("Шапка", [("H4", "EUR", "H4:J4")])]:
        checked = index(name, *partial, "K4:XFD4", "A4:G4")
        assert _units(checked, "I8") == expected
        assert checked.at("A5").kind == "unread"
        assert checked.at("A4").kind == ("text" if name == "Курс" else "empty")


@pytest.mark.parametrize("name", ["Left", "Wide", "Right"])
def test_one_neighbor_or_one_sheet_edge_is_not_enough(index, name):
    ranges = ("D1:U20", "D1:XFD20") if name == "Right" else ("E1:R20", "A1:R20")
    for rect in ranges:
        sheet = index(name, rect)
        assert sheet.at("B6" if name == "Right" else "S6").kind == "unread"
        assert _units(sheet, "M10") == []
    assert _units(index(name, "A1:XFD20"), "M10") == []
    assert _units(index(name, "A1:U20", proof=True), "M10") == []


@pytest.mark.parametrize("name", ["Both", "Two merges"])
def test_only_gaps_between_the_two_tables_matter(index, name):
    merged = name == "Two merges"
    for ranges in [("H1:Q20",), ("D1:U5", "H6:Q6", "D7:U20", "A6", "Z6")]:
        sheet = index(name, *ranges)
        assert _units(sheet, "M10") == [("L6", "GBP", "L6:M6" if merged else None)]
        if merged:
            assert _units(sheet, "O10") == [("N6", "USD", "N6:O6")]
    for proof in (False, True):
        gap = index(name, "D1:U5", "D6:H6", "J6:U6", "D7:U20", proof=proof)
        assert gap.at("I6").kind == "unread"
        assert _units(gap, "M10") == []


@pytest.mark.parametrize("name", ["West", "East", "Table"])
def test_non_overlapping_panel_does_not_own_or_invalidate_a_caption(index, name):
    sheet = index(name, "A1:XFD20")
    assert _units(sheet, "I8") == [("I3", "EUR", "I3:K3")]
    assert _units(sheet, "H8") == []
    assert _units(sheet, "P3" if name == "East" else "B3") == []
    checked = index(name, "A1:U20", proof=True)
    assert _units(checked, "I8") == _units(sheet, "I8")


def test_note_depends_on_the_cache_not_its_origin(index):
    for name in ("Text", "Formula"):
        sheet = index(name, "A1:XFD20")
        assert sheet.at("G3").cached_value == "Смета уточнена — проект"
        assert _units(sheet, "I8") == [("I3", "  USD  ", "I3:K3")]
    for name in ("Number", "Error", "Missing"):
        assert _units(index(name, "A1:XFD20"), "I8") == []


@pytest.mark.parametrize("name", ["Plain", "Standalone"])
def test_another_rows_coverage_does_not_change_the_declaration(index, name):
    for extra in [(), ("Z21",), ("A16:XFD16",)]:
        assert _units(index(name, "A1:U20", *extra, proof=True), "M10") == [
            ("L6", "GBP", None),
        ]
        assert _units(index(name, "A1:U20", *extra), "M10") == []


@pytest.mark.parametrize("name", ["Touch", "Apart", "Cut", "East edge", "Unmarked"])
def test_only_a_table_crossing_the_actual_banner_is_a_barrier(index, name):
    span = "AD8:AE8" if name == "East edge" else "AD8:AF8"
    text = "CHF" if name == "Unmarked" else "  Единица измерения: CHF  "
    expected = [] if name == "Cut" else [("AD8", text, span)]
    for proof in (False, True):
        for ranges in [("A1:XFD13",), ("AB8:AF13",), ("AD8:AF8", "AB9:AF13")]:
            sheet = index(name, *ranges, proof=proof)
            value = sheet.at("AE12")
            owner, = value.owners
            assert (value.cached_value, owner.label.addr) == ("18", "AB12")
            assert (owner.axis.header.addr, owner.axis.period_key) == ("AE11", "2037")
            if name == "Unmarked" and ranges[0] != "A1:XFD13":
                # AC8 between the other table and the anchor is inside the row bounds.
                assert _units(sheet, "AE12") == (expected if proof and len(ranges) == 1 else [])
            else:
                assert _units(sheet, "AE12") == expected
            if name == "East edge":
                assert _units(sheet, "AF12") == []
        gap = index(name, "AD8:AF8", "AB10:AF13", proof=proof)
        assert gap.at("AE9").kind == "unread"
        assert _units(gap, "AE12") == []


@pytest.mark.parametrize("name", ["Шапка", "Wide header", "Курс"])
def test_row_bounds_can_prove_the_unread_margin_is_unoccupied(index, name):
    span = "H4:AY4" if name == "Wide header" else "H4:J4"
    expected = [] if name == "Курс" else [("H4", "EUR", span)]
    for window in ("H4", "H4:J4", span, "F4:J4"):
        checked = index(name, window, "F5:J9", proof=True)
        assert _units(checked, "I8") == expected
        assert _units(index(name, window, "F5:J9"), "I8") == []
        if window != "F4:J4":
            assert checked.at("G4").kind == "unread"
        assert checked.at("A4").kind == "unread"
        assert checked.at("M4").kind == ("empty" if window == "H4:AY4" else "unread")
    assert _units(index(name, "I4:J4", "F5:J9", proof=True), "I8") == []


@pytest.mark.parametrize(("name", "kind", "value", "allowed"), [
    ("Blank", "empty", None, True),
    ("Empty text", "text", "", True),
    ("Spaces", "text", "  ", True),
    ("Comment", "text", "Updated", True),
    ("Uncached", "uncached_formula", None, False),
    ("Fault", "error", "#DIV/0!", False),
    ("Zero", "zero", "0", False),
    ("Numeric text", "text", "0.72", False),
])
def test_formula_result_and_missing_cache_are_distinct(index, name, kind, value, allowed):
    expected = [("AJ10", "CAD", "AJ10:AL10")] if allowed else []
    for ranges, proof in [(("A1:XFD17",), False), (("AG10:AL17",), True),
                          (("AG10:AJ10", "AH11:AL17"), True)]:
        sheet = index(name, *ranges, proof=proof)
        cache = sheet.at("AG10")
        assert (cache.kind, cache.cached_value) == (kind, value)
        if name == "Empty text":
            assert cache.cache_type == "str" and cache.formula_raw == '""'
        assert _units(sheet, "AK16") == expected
    cropped = index(name, "AJ10:AL10", "AH11:AL17", proof=True)
    assert cropped.at("AG10").kind == "unread"
    assert _units(cropped, "AK16") == (expected if name == "Blank" else [])


@pytest.mark.parametrize("axis", ["Across", "Down"])
@pytest.mark.parametrize("kind", ["Clean", "Rate", "Label", "Amount", "Reversed", "Explicit"])
def test_axis_corner_requires_evidence_beyond_the_series_labels(index, axis, kind):
    expected = {
        "Clean": [("AB11", "CHF", None)], "Explicit": [("AB11", "Units: CHF", None)],
    }.get(kind, [])
    name = axis + kind
    for proof in (False, True):
        full = index(name, "A1:XFD18", proof=proof)
        owner, = full.at("AC12").owners
        assert owner.axis.period_key == "2031"
        assert owner.axis.header.addr == ("AB12" if axis == "Down" else "AC11")
        assert _units(full, "AC12") == expected
        for ranges in [("AA10:AE18",), ("AB11:AE11", "AA12:AE18")]:
            part = index(name, *ranges, proof=proof)
            assert part.at("Q11").kind == part.at("AS11").kind == "unread"
            item, = part.at("AC12").owners
            assert item.block_id == owner.block_id
            assert (item.label, item.axis) == (owner.label, owner.axis)
            assert _units(part, "AC12") == (expected if proof or kind == "Explicit" else [])
