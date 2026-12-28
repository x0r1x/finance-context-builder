"""Regressions for physical unit sources, including missing input and shared fields."""

from datetime import datetime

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
        book.set_properties({"created": datetime(2020, 4, 2)})
        labels = book.add_worksheet("Labels")
        labels.write_row("A1", ["Item", "Unit", 2035, 2036, 2037])
        labels.merge_range("A2:B2", "Net proceeds")
        labels.write_row("C2", [17, 17, 17])
        labels.write_row("A3", ["Fees", "USD", 17, 17, 17])
        labels.write_row("B4", ["Balance", 17, 17, 17])

        for name in ("Merged", "Plain", "Gap"):
            sheet = book.add_worksheet(name)
            if name == "Gap":
                sheet.merge_range("A1:D1", "Units: GBP")
                sheet.write_row("A2", ["Item", 2035, 2036, 2037])
                sheet.write_row("A3", ["Rent", 17, 17, 17])
                sheet.write_row("A4", ["Tax", 17, 17, 17])
                header = 6
            else:
                sheet.write_row("A2", ["Item", "Unit", None, 2035, 2036, 2037])
                sheet.write("A3", "Sales")
                if name == "Merged":
                    sheet.merge_range("B3:C3", "USD")
                else:
                    sheet.write("B3", "USD")
                sheet.write_row("D3", [17, 17, 17])
                header = 5
            sheet.write_row(header - 1, 0, ["Item", 2041, 2042, 2043])
            sheet.write_row(header, 0, ["Volume", 17, 17, 17])
            sheet.write_row(header + 1, 0, ["Cost", 17, 17, 17])

        left = book.add_worksheet("Тара")
        left.write_row("AB7", ["Ед. изм.", "Показатель", 2040, 2041, 2042])
        left.write_row("AB8", ["  ящ.-компл.  ", "Отгрузка", 8, 8, 8])
        left.write_row("AB9", ["шт.", "Брак", 8, 8, 8])
        left.write_row("AC10", ["Остаток", 8, 8, 8])

        offset = book.add_worksheet("Offset")
        offset.write_row("A1", ["Unit", "Note", "Item", 2035, 2036, 2037])
        offset.write_row("A2", ["  crates.X  ", "plan", "Orders", 17, 17, 17])
        offset.write_row("A3", ["USD", "base", "Sales", 17, 17, 17])
        offset.write_row("A4", [None, "plan", "Cost", 17, 17, 17])

        fields = book.add_worksheet("Stock")
        fields.write("A1", "Item")
        fields.merge_range("B1:C1", "Unit")
        fields.write_row("D1", [2031, 2032, 2033])
        fields.write_row("A2", ["Packs", None, "  coil.z  ", 5, 5, 5])
        fields.write_row("A3", ["Output", "EUR", None, 5, 5, 5])
        fields.write_row("A4", ["Margin", None, None, 5, 5, 5])

        shifted = book.add_worksheet("Бюджет")
        shifted.write_row("AA2", ["Показатель", "Ед. изм.", None, 2031, 2032, 2033])
        shifted.merge_range("AA3:AC3", "Прибыль от продаж")
        shifted.write_row("AD3", [17, 17, 17])
        shifted.write("AA4", "Налог")
        shifted.merge_range("AB4:AC4", "USD")
        shifted.write_row("AD4", [17, 17, 17])
        shifted.write("AB6", "  Единица измерения: EUR  ")
        shifted.write("AB7", "Расходы периода")
        shifted.write_row("AA8", ["Показатель", "Примечание", 2040, 2041, 2042])
        shifted.write_row("AA9", ["Транспорт", "план", 17, 17, 17])
        shifted.write_row("AA10", ["Аренда", "план", 17, 17, 17])

        notes = book.add_worksheet("Notes")
        notes.write_row("A1", ["Notes", "Item", "Notes", None, 2031, 2032, 2033])
        notes.merge_range("C1:D1", "Notes")
        notes.write_row("A2", ["  rope.xyz  ", "Stock", None, "  coil.xt  ", 5, 5, 5])
        notes.write_row("A3", ["plan", "Sales", None, "base", 5, 5, 5])
        notes.write_row("A4", ["plan", "Debt", None, "base", 5, 5, 5])

        banner = book.add_worksheet("Заголовок")
        banner.merge_range("Z3:AE3", "Единица измерения: GBP")
        banner.write_row("AB6", ["Показатель", 2040, 2041, 2042])
        banner.write_row("AB7", ["Оплата", 17, 17, 17])
        banner.write_row("AB8", ["Отгрузка", 17, 17, 17])

        for name in ("Direct", "Section", "Other", "Uncertain"):
            sheet = book.add_worksheet(name)
            sheet.write("B1", "No units: EUR" if name == "Other" else "Units: EUR")
            if name == "Section":
                sheet.write("B2", "Operating costs")
            row = 1 if name == "Direct" else 2
            sheet.write_row(row, 0, ["Item", "Note", 2035, 2036, 2037])
            sheet.write_row(row + 1, 0, ["Intake", "plan", 17, 17, 17])
            sheet.write_row(row + 2, 0, ["Stock", "base", 17, 17, 17])
            sheet.write_row("A7", ["Item", "Note", 2041, 2042, 2043])
            sheet.write_row("A8", ["Moves", "plan", 17, 17, 17])
            sheet.write_row("A9", ["Closing", "base", 17, 17, 17])


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def index(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("physical_units")
    path = dest / "table.xlsx"
    _write(path)
    settings = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(path, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=settings)
    sheets = {sheet.name: sheet for sheet in layout.sheets}
    infos = {info.name: info for info in meta.sheets}

    def build(name, ranges=("A1:AF10",), rows=None):
        records = cells
        if records is None:
            records = _read_layout_sheet(dest, name, meta.model_dump())
        return PhysicalCellIndex(
            sheets[name], infos[name],
            (cell for cell in records if rows is None or cell["row"] in rows),
            read_ranges=ranges,
        )

    return build


def _units(index, addr):
    owner, = index.at(addr).owners
    return [(unit.location.addr, unit.text) for unit in owner.units]


def test_labels_do_not_become_units(index):
    labels = index("Labels")
    assert labels.at("C2").owners[0].label.merge == "A2:B2"
    assert _units(labels, "C2") == []
    assert _units(labels, "C3") == [("B3", "USD")]
    assert labels.at("C4").owners[0].label.addr == "B4"
    assert _units(labels, "C4") == []


@pytest.mark.parametrize("name", ["Merged", "Plain"])
def test_row_measure_stops_at_its_table(index, name):
    sheet = index(name)
    assert _units(sheet, "D3") == [("B3", "USD")]
    for addr in ("B6", "C6", "B7", "C7", "D7"):
        assert _units(sheet, addr) == [], addr


def test_prior_banner_across_a_hole(index):
    full = index("Gap", ["A1:D8"])
    tail = index("Gap", ["A6:D8"], {6, 7, 8})
    split = index("Gap", ["A1:D1", "A6:D8"], {1, 6, 7, 8})
    assert _units(full, "C3") == [("A1", "Units: GBP")]
    assert tail.at("A1").kind == split.at("C4").kind == "unread"
    for sheet in (full, tail, split):
        assert _units(sheet, "C7") == []


def test_literal_units_before_label_and_under_merged_caption(index):
    left = index("Тара")
    assert _units(left, "AD8") == [("AB8", "  ящ.-компл.  ")]
    assert _units(left, "AD9") == [("AB9", "шт.")]
    assert _units(left, "AD10") == []
    stock = index("Stock")
    assert _units(stock, "D2") == [("C2", "  coil.z  ")]
    assert _units(stock, "D3") == [("B3", "EUR")]
    assert _units(stock, "D4") == []
    assert _units(index("Notes"), "E2") == []


def test_shifted_blocks_preserve_only_local_sources(index):
    shifted = index("Бюджет")
    assert _units(shifted, "AF3") == []
    assert _units(shifted, "AF4") == [("AB4", "USD")]
    for addr in ("AC9", "AD9", "AE10"):
        assert _units(shifted, addr) == [("AB6", "  Единица измерения: EUR  ")]


def test_note_between_unit_and_label(index):
    offset = index("Offset")
    assert offset.at("D2").owners[0].label.addr == "C2"
    assert _units(offset, "D2") == [("A2", "  crates.X  ")]
    assert _units(offset, "D3") == [("A3", "USD")]
    assert _units(offset, "D4") == []


@pytest.mark.parametrize(("name", "addr"), [("Direct", "C3"), ("Section", "D4")])
def test_external_declaration_over_notes(index, name, addr):
    sheet = index(name)
    assert _units(sheet, addr) == [("B1", "Units: EUR")]
    assert _units(sheet, "D8") == []
    assert _units(index("Other"), "C4") == []


def test_unread_gap_without_a_known_table(index):
    full = index("Uncertain", ["A3:E9", "A1:E2"])
    split = index("Uncertain", ["A1:E1", "A3:E9"], {1, *range(3, 10)})
    assert _units(full, "C4") == [("B1", "Units: EUR")]
    assert split.at("B2").kind == "unread"
    assert _units(split, "C4") == []


def test_merged_caption_needs_continuous_coverage_in_the_value_column(index):
    sheet = index("Заголовок", ["Z3:AE4", "Z5:AC5", "Z6:AE8"])
    assert sheet.at("AC5").kind == "empty"
    assert sheet.at("AD5").kind == "unread"
    assert _units(sheet, "AC7") == [("Z3", "Единица измерения: GBP")]
    assert _units(sheet, "AD7") == []


@pytest.mark.parametrize("width", [64, 128, 256])
def test_empty_unit_fields_are_shared_across_lines(width):
    first = width + 2
    axis = TimeAxis(id="A", header_row=1, periods=[
        AxisPeriod(col=first, text="2035", period_key="2035"),
    ])
    lines = [LayoutRow(row=r, label=f"Line {r}") for r in range(2, 102)]
    block = Block(block_id="Wide", label_col=1, axis_ids=["A"], rows=lines)
    sheet = SheetLayout(name="S", axes=[axis], blocks=[block])
    cells = [
        dict(sheet="S", row=1, col=c, cached_value="Unit", cache_type="s")
        for c in range(2, first)
    ]
    cells.append(dict(sheet="S", row=50, col=first - 1, cached_value="packs-x", cache_type="s"))
    index = PhysicalCellIndex(
        sheet, SheetInfo(name="S", sheet_id=1), cells,
        read_ranges=[f"A1:{format_addr(first, 101)}"],
    )
    assert _units(index, format_addr(first, 50)) == [(format_addr(first - 1, 50), "packs-x")]
    assert _units(index, format_addr(first, 51)) == []
    assert index.at(format_addr(first - 1, 51)).owners
    stored = [line for group in index._rows.values() for line in group]
    assert sum(len(line.extra) for line in stored) <= 2 * len(lines)
    assert len({id(line.fields) for line in stored}) == 1
