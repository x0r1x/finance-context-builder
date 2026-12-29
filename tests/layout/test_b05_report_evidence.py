"""A report heading needs physical evidence, including the margins of its row."""

from collections import defaultdict
from datetime import datetime
from random import Random

import pytest
from xlsxwriter import Workbook

from finance_context.excel.a1 import format_addr, parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.axes import _axis_candidates
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _book(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2022, 6, 12)})
        for name in (
            "Курс", "Без кода", "A3", "G3", "Пусто", "Число", "Пара", "Ставка",
            "Рядом", "Отдельно", "Объединение", "Граница",
        ):
            sheet = book.add_worksheet(name)
            sheet.write_row("F7", ["Показатель", "Примечание", 2036, 2037, 2038])
            sheet.write_row("F8", ["Выручка", None, 13, 17, 19])
            sheet.write_row("F9", ["Расходы", None, 5, 7, 9])
            if name in ("Курс", "Без кода", "Объединение"):
                sheet.write("A4", "Курс EUR/CHF")
                sheet.write("M4", 0.941)
                if name == "Курс":
                    sheet.write("H4", "EUR")
                if name == "Объединение":
                    sheet.merge_range("H4:J4", "EUR")
            elif name in ("Отдельно", "Граница"):
                sheet.write("H4", "EUR")
                if name == "Граница":
                    sheet.write_row("B4", ["Item", 2021, 2022])
                    sheet.write_row("B5", ["Sales", 14, 15])
                    sheet.write_row("B6", ["Costs", 12, 13])
            else:
                sheet.merge_range("I3:K3", "млн руб." if name == "Рядом" else "EUR")
                if name == "Рядом":
                    sheet.write_row("A1", ["Item", 2021, 2022])
                    sheet.write_row("A2", ["Sales", 14, 15])
                    sheet.write_row("A3", ["Costs", 12, 13])
                    sheet.write("G3", "Черновик сметы")
                if name in ("A3", "G3"):
                    sheet.write(name, "Budget revision — draft")
                if name == "Число":
                    sheet.write("G3", 0.941)
                if name == "Пара":
                    sheet.write("A3", "Средний курс EUR/CHF")
                if name == "Ставка":
                    sheet.write("M3", "0,941")
                    sheet.set_column("M:M", 12, None, {"hidden": True})

        for name in ("Rate", "Price", "Draft", "Declared", "Repeated", "Occupied"):
            sheet = book.add_worksheet(name)
            sheet.write_row("AA8", ["Item", "Note", 2042, 2043, 2044])
            sheet.write_row("AA9", ["Sales", "Plan", 17, 17, 17])
            sheet.write_row("AA10", ["Tax", "Base", 8, 8, 8])
            if name in ("Rate", "Price", "Declared"):
                sheet.write("AJ5", "Exchange rate USD/CAD" if name == "Rate" else "Spot")
                sheet.write_formula("Q5", "=5/4", None, 1.25)
                sheet.write("AC5", "USD")
                if name == "Declared":
                    sheet.write("AB3", "  Units: USD  ")
            else:
                sheet.write("AB5", "Бюджет — уточнённая версия")
                sheet.merge_range("AC5:AD5", "  USD  ")
                sheet.set_row(4, None, None, {"hidden": True})
                if name in ("Repeated", "Occupied"):
                    sheet.merge_range("AC12:AD12", "GBP")
                    if name == "Occupied":
                        sheet.write("AA12", "Данные за период")
                    sheet.write_row("AA14", ["Item", "Note", 2042, 2043, 2044])
                    sheet.write_row("AA15", ["Sales", "Plan", 17, 17, 17])
                    sheet.write_row("AA16", ["Tax", "Base", 8, 8, 8])


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def index(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("report_evidence")
    source = dest / "physical.xlsx"
    _book(source)
    cfg = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(source, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=cfg)
    sheets = {sh.name: sh for sh in layout.sheets}
    infos = {info.name: info for info in meta.sheets}

    def build(name, ranges=("A1:M20",), omit=(), *, original=False, shuffle=False):
        records = cells if cells is not None else _read_layout_sheet(dest, name, meta.model_dump())
        records = [c for c in records if c["sheet"] == name]
        axes = None
        if original:
            by_row = defaultdict(list)
            for cell in records:
                by_row[cell["row"]].append(cell)
            candidates, _ = _axis_candidates(name, by_row, False)
            axes = {axis.id: [axis] for _, axis in candidates}
        if shuffle:
            Random(2037).shuffle(records)
        # Bound fully inspected rows before simulating a partial read.
        # The cropped rows have only their visible cells and read ranges.
        bounds = PhysicalCellIndex.row_bounds(name, records)
        for addr in omit:
            bounds.pop(parse_addr(addr)[1], None)
        return PhysicalCellIndex(
            sheets[name], infos[name],
            (c for c in records if format_addr(c["col"], c["row"]) not in omit),
            read_ranges=ranges, original_axes=axes, row_bounds=bounds,
        )

    return build


def _sources(idx, addr):
    owner, = idx.at(addr).owners
    return [(s.location.addr, s.text, s.location.merge) for s in owner.units]


def test_quote_outside_both_table_edges_is_not_a_declaration(index):
    full = index("Курс")
    assert full.at("I8").cached_value == "17"
    assert full.at("H4").cached_value == "EUR"
    for sheet in (full, index("Без кода"), index("Курс", shuffle=True), index("Объединение")):
        for addr in ("H8", "I8", "J9"):
            assert _sources(sheet, addr) == []
    assert _sources(index("Отдельно"), "I8") == [("H4", "EUR", None)]


def test_removing_either_or_both_quote_flanks_does_not_create_a_unit(index):
    for omit, middle in [
        ({"A4"}, "B4:M4"), ({"M4"}, "A4:L4"), ({"A4", "M4"}, "B4:L4"),
    ]:
        sheet = index("Курс", ["A5:M20", middle, "A1:M3"], omit)
        assert all(sheet.at(a).kind == "unread" for a in omit)
        assert _sources(sheet, "I8") == []


def test_blank_margins_inside_a_crop_are_not_a_physical_boundary(index):
    # Cropping all rows can leave exactly the same evidence on both sheets.
    for rect in ("F1:J20", "B1:L20", "F1:L20", "B1:J20"):
        for name in ("Курс", "Отдельно"):
            assert _sources(index(name, [rect], {"A4", "M4"}), "I8") == []
    # Here the preceding table bounds the visible part of the caption row.
    assert _sources(index("Граница", ["B1:M20"]), "I8") == [("H4", "EUR", None)]


@pytest.mark.parametrize("name", ["G3", "A3", "Пусто"])
def test_neutral_text_cannot_erase_a_merged_banner(index, name):
    sheet = index(name, shuffle=True)
    assert _sources(sheet, "H8") == []
    for addr in ("I8", "J9"):
        assert _sources(sheet, addr) == [("I3", "EUR", "I3:K3")]


@pytest.mark.parametrize("name", ["Число", "Пара", "Ставка"])
def test_data_and_currency_pairs_are_not_annotations(index, name):
    assert _sources(index(name), "I8") == []


def test_separate_table_on_the_same_row_is_a_boundary(index):
    sheet = index("Рядом")
    assert _sources(sheet, "B3") == []
    assert _sources(sheet, "I8") == [("I3", "млн руб.", "I3:K3")]


def test_reversed_quote_and_explicit_declaration_use_different_sources(index):
    for name in ("Rate", "Price", "Declared"):
        sheet = index(name, ["P1:AK20"])
        expected = [("AB3", "  Units: USD  ", None)] if name == "Declared" else []
        assert _sources(sheet, "AD9") == expected


def test_hidden_shifted_banner_obeys_column_coverage(index):
    sheet = index("Draft", ["P1:AK20"])
    assert _sources(sheet, "AD9") == [("AC5", "  USD  ", "AC5:AD5")]
    assert sheet.at("AD9").owners[0].units[0].location.row_hidden
    assert _sources(sheet, "AE9") == []
    gap = index("Draft", ["P1:AK5", "P6:AC6", "AE6:AK6", "P7:AK20"])
    assert gap.at("AD6").kind == "unread"
    assert _sources(gap, "AC9") == [("AC5", "  USD  ", "AC5:AD5")]
    assert _sources(gap, "AD9") == []


def test_original_rulers_keep_neighboring_declarations_separate(index):
    sheet = index("Repeated", ["P1:AK20"], original=True, shuffle=True)
    assert sheet.at("AD9").owners[0].axis.header.addr == "AD8"
    assert sheet.at("AD15").owners[0].axis.header.addr == "AD14"
    assert _sources(sheet, "AD9") == [("AC5", "  USD  ", "AC5:AD5")]
    assert _sources(sheet, "AD15") == [("AC12", "GBP", "AC12:AD12")]

    # With a label in the previous table's stub the layout includes row
    # 12 in that table. Its data cannot become the next table's heading.
    occupied = index("Occupied", ["P1:AK20"], original=True)
    assert occupied.at("AC12").owners[0].block_id == occupied.at("AD9").owners[0].block_id
    assert _sources(occupied, "AD15") == []
