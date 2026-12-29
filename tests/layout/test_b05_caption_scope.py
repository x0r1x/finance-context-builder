"""R5. Distinguish the part of a caption row that was read from its physical extent."""

from datetime import datetime
from random import Random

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


def _book(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2026, 2, 14)})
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

    def build(name, *ranges, proof=False):
        data = cells if cells is not None else _read_layout_sheet(dest, name, meta.model_dump())
        rows = [c for c in data if c["sheet"] == name]
        visible = [c for c in rows if any(_includes(rect, c) for rect in ranges)]
        Random(2043).shuffle(visible)
        kwargs = {}
        if proof:
            kwargs["row_bounds"] = PhysicalCellIndex.row_bounds(name, iter(data))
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
