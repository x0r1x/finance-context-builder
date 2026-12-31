"""Physical roles at merge anchors and stable evidence under partial reads."""

from datetime import datetime
from random import Random

import pytest
from xlsxwriter import Workbook

from finance_context.excel.a1 import format_addr
from finance_context.excel.models import SheetInfo
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.models import AxisPeriod, Block, LayoutRow, SheetLayout, TimeAxis
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _write(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2021, 5, 10)})
        for name, col in (("LabelB", "B"), ("LabelC", "C"), ("Measure", "C")):
            sheet = book.add_worksheet(name)
            sheet.write("A1", "Item")
            sheet.merge_range("B1:C1", "Unit")
            sheet.write_row("D1", [2031, 2032, 2033])
            is_unit = name == "Measure"
            sheet.merge_range(f"{col}2:{col}3", "  case-x  " if is_unit else "Net receipts")
            if is_unit:
                sheet.write("A2", "Intake")
            sheet.write("A3", "Returns")
            sheet.write_row("A4", ["Income", "EUR"])
            for row in range(2, 5):
                sheet.write_row(f"D{row}", [17, 18, 19])
            sheet.write_row("A6", ["Product", 2040, 2041])
            sheet.write_row("A7", ["Fees", 17, 17])
            sheet.write_row("A8", ["Cost", 17, 17])

        for name in ("Note", "Spacer"):
            sheet = book.add_worksheet(name)
            note = "Note" if name == "Note" else None
            sheet.write_row("B1", ["Unit", note, "Item", 2031, 2032, 2033])
            sheet.merge_range("B2:C2", "USD")
            sheet.write_row("D2", ["Sales", 17, 18, 19])
            sheet.write_row("D3", ["Cost", 17, 18, 19])
            sheet.write_row("A5", ["Item", 2041, 2042])
            sheet.write_row("A6", ["Orders", 17, 18])
            sheet.write_row("A7", ["Returns", 17, 18])

        shifted = book.add_worksheet("Panels")
        shifted.merge_range("D1:F1", "GBP")
        shifted.write_row("A2", ["Item", 2031, 2032, 2033])
        shifted.write_row("A3", ["Sales", 17, 18, 19])
        shifted.write_row("A4", ["Tax", 11, 12, 13])
        shifted.write_row("D6", ["Unit", "Item", 2041, 2042, 2043])
        shifted.write_row("E7", ["Volume", 17, 18, 19])
        shifted.write_row("E8", ["Fees", 17, 18, 19])

        rulers = book.add_worksheet("Два периода")
        rulers.write("A1", "Показатель")
        rulers.merge_range("B1:D1", "USD")
        rulers.merge_range("E1:G1", "EUR")
        rulers.write_row("A2", ["Показатель", 2031, 2032, 2033, 2031, 2032, 2033])
        rulers.write_row("A3", ["Выручка", 17, 17, 17, 17, 17, 17])
        rulers.write_row("A4", ["Расходы", 12, 12, 12, 12, 12, 12])

        for name in ("Quote", "OnlyQuote", "Stub", "Bare"):
            sheet = book.add_worksheet(name)
            if name == "Stub":
                sheet.merge_range("B1:C1", "  Units: EUR  ")
                sheet.write_row("A4", ["Item", "Note", "Note", 2031, 2032, 2033])
                sheet.write_row("A5", ["Sales", "plan", "audit", 17, 18, 19])
                sheet.write_row("A6", ["Tax", "base", "audit", 17, 18, 19])
            else:
                if name == "Bare":
                    sheet.write("D1", "EUR")
                else:
                    if name == "Quote":
                        sheet.write("D1", "Units: EUR")
                    sheet.write_row("A2", ["FX quote", "EUR", 0.966])
                sheet.write_row("A4", ["Item", "Note", 2031, 2032, 2033])
                sheet.write_row("A5", ["Sales", "plan", 17, 18, 19])
                sheet.write_row("A6", ["Tax", "base", 17, 18, 19])
            sheet.write_row("A8", ["Item", 2040, 2041])
            sheet.write_row("A9", ["Orders", 17, 18])
            sheet.write_row("A10", ["Returns", 17, 18])

        for name, heading in (("Тюки", "Ед. изм."), ("Сноска", "Примечание"), ("Bales", "Unit")):
            sheet = book.add_worksheet(name)
            english = name == "Bales"
            sheet.write_row("Z5", [heading, None, "Item" if english else "Показатель",
                                   2031, 2032, 2033])
            sheet.write_row("Z6", ["  batch/t  " if english else "  тюк/сезон  ", None,
                                   "Sales" if english else "Отгрузка", 17, 18, 19])
            sheet.write_row("Z7", ["pcs" if english else "шт.", None,
                                   "Orders" if english else "Сбор", 17, 18, 19])
            sheet.write_row("AB8", ["Returns" if english else "Возврат", 17, 18, 19])


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def index(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("boundaries")
    path = dest / "physical.xlsx"
    _write(path)
    cfg = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(path, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=cfg)
    sheets = {sheet.name: sheet for sheet in layout.sheets}
    infos = {info.name: info for info in meta.sheets}

    def build(name, ranges=("A1:AE10",), missing=(), *, shuffle=False):
        records = cells if cells is not None else _read_layout_sheet(dest, name, meta.model_dump())
        subset = [
            c for c in records if c["sheet"] == name
            and format_addr(c["col"], c["row"]) not in missing
        ]
        if shuffle:
            Random(2042).shuffle(subset)
        return PhysicalCellIndex(
            sheets[name], infos[name], subset, read_ranges=ranges,
            row_bounds=PhysicalCellIndex.row_bounds(name, records),
        )

    return build


def _units(idx, addr):
    owner, = idx.at(addr).owners
    return [(u.location.addr, u.text, u.location.merge) for u in owner.units]


@pytest.mark.parametrize("col", ["B", "C"])
def test_label_anchor_is_excluded_for_the_whole_merge(index, col):
    sheet = index("Label" + col)
    assert sheet.at("D2").owners[0].label.addr == col + "2"
    assert _units(sheet, "D2") == _units(sheet, "D3") == []
    assert _units(sheet, "D4") == [("B4", "EUR", None)]
    assert _units(sheet, "C7") == []


def test_genuine_measure_covers_both_rows(index):
    sheet = index("Measure", shuffle=True)
    assert _units(sheet, "D2") == _units(sheet, "E3") == [("C2", "  case-x  ", "C2:C3")]
    assert _units(sheet, "D4") == [("B4", "EUR", None)]
    assert _units(sheet, "C7") == []


@pytest.mark.parametrize("name", ["Note", "Spacer"])
def test_partial_stub_never_reclassifies_a_row_source_as_a_banner(index, name):
    full = index(name)
    ranges = ["A1:B1", "D1:G1", "A2:G7"]
    hole = index(name, ranges, {"C1"}, shuffle=True)
    split = index(name, [*ranges, "C1"], shuffle=True)
    assert full.at("C1").kind == ("text" if name == "Note" else "empty")
    assert hole.at("C1").kind == "unread"
    # The merged row still contains USD. It cannot certify the header gap.
    assert hole.at("B2").cached_value == "USD"
    assert hole.at("F2").owners[0].label.addr == "D2"
    assert _units(hole, "F2") == []
    for sheet in (full, split):
        assert _units(sheet, "F2") == [("B2", "USD", "B2:C2")]
    for sheet in (full, split, hole):
        for addr in ("B6", "C6", "B7", "C7"):
            assert _units(sheet, addr) == []


def test_previous_merged_banner_does_not_follow_a_shifted_panel(index):
    partial = index("Panels", ["A1:H5", "A6:C6", "E6:H6", "A7:H8"], {"D6"})
    assert partial.at("D6").kind == "unread"
    for panel in (index("Panels"), partial):
        assert _units(panel, "D3") == [("D1", "GBP", "D1:F1")]
        assert _units(panel, "F7") == []
        assert _units(panel, "F8") == []


def test_quote_does_not_substitute_for_a_report_declaration(index):
    full = index("Quote")
    no_declaration = index("Quote", ["A2:E10"], {"D1"})
    no_rate = index("Quote", ["A1:E1", "A2:B2", "D2:E2", "A3:E10"], {"C2"})
    no_quote = index("Quote", ["A1:E1", "B2", "D2:E2", "A3:E10"], {"A2", "C2"})
    for sheet in (full, no_rate, no_quote):
        assert _units(sheet, "C5") == [("D1", "Units: EUR", None)]
        assert _units(sheet, "C9") == []
    assert _units(no_declaration, "C5") == []
    assert _units(index("OnlyQuote"), "C5") == []
    assert _units(index("Bare"), "C5") == [("D1", "EUR", None)]


def test_parallel_merged_currencies_stay_on_their_own_periods(index):
    sheet = index("Два периода")
    assert _units(sheet, "C3") == [("B1", "USD", "B1:D1")]
    assert _units(sheet, "F3") == [("E1", "EUR", "E1:G1")]
    assert sheet.at("C3").owners[0].axis.period_key == sheet.at("F3").owners[0].axis.period_key


def test_merged_declaration_over_notes_keeps_the_physical_span(index):
    sheet = index("Stub", shuffle=True)
    for addr in ("D5", "E5", "F6"):
        assert _units(sheet, addr) == [("B1", "  Units: EUR  ", "B1:C1")]
    assert _units(sheet, "C9") == []


@pytest.mark.parametrize(("name", "literal", "known"), [
    ("Тюки", "  тюк/сезон  ", "шт."), ("Bales", "  batch/t  ", "pcs"),
])
def test_read_spacer_before_the_label_preserves_literal_measures(index, name, literal, known):
    sheet = index(name)
    assert sheet.at("AD6").owners[0].label.addr == "AB6"
    assert _units(sheet, "AD6") == [("Z6", literal, None)]
    assert _units(sheet, "AD7") == [("Z7", known, None)]
    assert _units(sheet, "AD8") == []
    assert _units(index("Сноска"), "AD6") == []
    partial = index(name, ["Z5", "AB5:AE5", "Z6:AE8"])
    assert partial.at("AA5").kind == "unread"
    assert _units(partial, "AD6") == []


def test_shared_measures_have_one_physical_source_each():
    width, height = 256, 128
    col = width + 2
    axis = TimeAxis(id="A", header_row=1, periods=[
        AxisPeriod(col=col, text="2037", period_key="2037"),
    ])
    rows = [LayoutRow(row=r, label=f"Item {r}") for r in range(2, height + 2)]
    block = Block(block_id="B", axis_ids=["A"], label_col=1, rows=rows)
    layout = SheetLayout(name="S", axes=[axis], blocks=[block])
    spans = [format_addr(c, 2) + ":" + format_addr(c, height + 1) for c in range(2, col)]
    cells = [
        dict(sheet="S", row=r, col=c, cached_value=v, cache_type="s")
        for c in range(2, col) for r, v in [(1, "Unit"), (2, f"pack {c}")]
    ]
    idx = PhysicalCellIndex(
        layout, SheetInfo(name="S", sheet_id=1, merges=spans), reversed(cells),
        read_ranges=["A1:" + format_addr(col, height + 1)],
    )
    first, = idx.at(format_addr(col, 2)).owners
    assert [s.location.merge for s in first.units] == spans
    for r in range(3, height + 2):
        owner, = idx.at(format_addr(col, r)).owners
        assert owner.units is first.units


def test_overlapping_row_intervals_keep_local_units_and_exclusions():
    axis = TimeAxis(id="A", header_row=1, periods=[
        AxisPeriod(col=5, text="2037", period_key="2037"),
    ])
    rows = [LayoutRow(row=r, label=f"Entry {r}") for r in range(2, 9)]
    rows[2].excluded_cols = [2]
    block = Block(block_id="B", axis_ids=["A"], label_col=1, rows=rows)
    sheet = SheetLayout(name="S", axes=[axis], blocks=[block])
    info = SheetInfo(name="S", sheet_id=1, merges=["B2:B6", "D3:D4", "D6:D7"])
    cells = [
        dict(sheet="S", row=r, col=c, cached_value=text, cache_type="s")
        for r, c, text in [
            (1, 2, "Unit"), (1, 3, "Unit"), (1, 4, "Unit"),
            (2, 2, "EUR"), (3, 4, "pack"), (5, 3, "Local"), (6, 4, "lot"),
        ]
    ]
    idx = PhysicalCellIndex(sheet, info, reversed(cells), read_ranges=["A1:E8"])
    for row, anchors in enumerate([
        ["B2"], ["B2", "D3"], ["D3"], ["B2", "C5"], ["B2", "D6"], ["D6"], [],
    ], 2):
        assert [s[0] for s in _units(idx, f"E{row}")] == anchors


@pytest.mark.parametrize("divider", ["Item", "Amount", "2030"])
def test_field_beyond_another_panel_is_not_a_local_measure(divider):
    axis = TimeAxis(id="A", header_row=1, periods=[
        AxisPeriod(col=5, text="2037", period_key="2037"),
    ])
    block = Block(block_id="B", axis_ids=["A"], label_col=4,
                  rows=[LayoutRow(row=2, label="Sales")])
    sheet = SheetLayout(name="S", axes=[axis], blocks=[block])
    cells = [
        dict(sheet="S", row=1, col=1, cached_value="Unit", cache_type="s"),
        dict(sheet="S", row=1, col=2, cached_value=divider,
             cache_type="n" if divider.isdigit() else "s"),
        dict(sheet="S", row=2, col=1, cached_value="  crate-z  ", cache_type="s"),
    ]
    idx = PhysicalCellIndex(sheet, SheetInfo(name="S", sheet_id=1), cells, read_ranges=["A1:E2"])
    assert _units(idx, "E2") == []
