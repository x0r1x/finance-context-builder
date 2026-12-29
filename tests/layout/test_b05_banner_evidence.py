"""Physical evidence above notes and on the axes of non-calendar tables."""

from datetime import datetime
from functools import cache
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

_CASES = ("Cases", "Смета", "Years", "Quote", "Pair", "Number", "Amount", "Outside")


def _notes(book):
    for name, start in (("Touch", 23), ("Shift", 22), ("Single", 23), ("Inside", 24)):
        sheet = book.add_worksheet(name)
        sheet.write_row(4, start, ["Year", "Revenue", "Rent", "Fees", "Tax"])
        for i in range(1, 5):
            last = None if name == "Inside" and i == 3 else 50 + i
            sheet.write_row(4 + i, start, [2020 + i, 11 + i, 22 + i, 33 + i, last])
        if name == "Single":
            sheet.write("AC8", "  Units: CHF  ")
        else:
            sheet.merge_range("AC8:AD8", "  Units: CHF  ")
        sheet.write_row("AB11", ["Item", "Note", "Comment", 2040, 2041, 2042])
        sheet.write_row("AB12", ["Sales", None, None, 17, 21, 23])
        sheet.write_row("AB13", ["Tax", None, None, 7, 9, 11])

    # Only the second column of the merge crosses the intervening table.
    for name, col in (("Край", 13), ("Рядом", 14)):
        sheet = book.add_worksheet(name)
        sheet.merge_range("M9:N9", "  Единица расчёта: CAD  ")
        sheet.write_row(10, col, ["Статья", 2021, 2022, 2023])
        sheet.write_row(11, col, ["Доходы", 41, 42, 43])
        sheet.write_row(12, col, ["Налог", 9, 8, 7])
        sheet.write_row("L16", ["Показатель", "Сноска", "Примечание", 2050, 2051, 2052])
        sheet.write_row("L17", ["Сырьё", None, None, 133, 134, 135])
        sheet.write_row("L18", ["Топливо", None, None, 38, 39, 40])


def _book(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2026, 5, 14)})
        _notes(book)
        for size in (2, 4):
            for name in _CASES:
                sheet = book.add_worksheet(f"{name}{size}")
                headings = ["CHF", "Base", "Worst", "Best"]
                if name == "Смета":
                    headings = ["GBP", "План", "Факт", "Прогноз"]
                elif name == "Years":
                    headings = ["CHF", 2039, 2040, 2041]
                elif name == "Pair":
                    headings[2] = "Spot CHF/JPY"
                elif name == "Number":
                    headings[2] = 0.917
                sheet.write_row("F7", headings)
                labels = ["Сырьё", "Налоги", "Топливо", "Аренда"] if name == "Смета" else [
                    "Inputs", "Tax", "Fuel", "Rent",
                ]
                for i, label in enumerate(labels[:size]):
                    sheet.write_row(7 + i, 5, [label, 15 + i, 17 + i, 21 + i])
                if name == "Quote":
                    sheet.write("B7", "Курс CHF/JPY")
                if name in ("Amount", "Quote"):
                    sheet.write("O7", 172.8)
                if name == "Outside":
                    sheet.write("M7", "Pending review")

        for name, caption in (("Before", "CAD"), ("Ранее", "Единица измерения: CAD")):
            sheet = book.add_worksheet(name)
            sheet.write_row("R10", ["Курс CAD/JPY", 175.06])
            sheet.write_row("R12", [caption, "North", "South", "West", "East"])
            for i, label in enumerate(["Сырьё", "ФОТ", "Логистика", "Страховка", "Резерв"]):
                sheet.write_row(12 + i, 17, [label, 17 + i, 18 + i, 25 + i, 28 + i])

        for name, left, right in (("Direct", "USD", "EUR"), ("Swap", "EUR", "USD"),
                                  ("Equal", "USD", "USD")):
            sheet = book.add_worksheet(name)
            sheet.merge_range("E5:I5", left)
            sheet.merge_range("J5:L5", right)
            sheet.write_row("F7", ["Item", 2039, 2040, 2041, 2039, 2040, 2041])
            sheet.write_row("F8", ["Shipping", 15, 21, 27, 12, 21, 39])
            sheet.write_row("F9", ["Duty", 8, 9, 10, 11, 12, 13])


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def read(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("banners")
    source = dest / "local.xlsx"
    _book(source)
    cfg = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(source, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=cfg)
    sheets = {s.name: (s, info) for s, info in zip(layout.sheets, meta.sheets, strict=True)}

    @cache
    def records(name):
        if cells is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in cells if c["sheet"] == name]

    def build(name, *ranges, proof=True):
        sheet, info = sheets[name]
        full = records(name)
        bounds = PhysicalCellIndex.row_bounds(name, full) if proof else None
        visible = []
        for rect in ranges:
            start, _, end = rect.partition(":")
            left, top = parse_addr(start)
            right, bottom = parse_addr(end or start)
            visible.extend(
                c for c in full if left <= c["col"] <= right and top <= c["row"] <= bottom
            )
        Random(137).shuffle(visible)
        return sheet, PhysicalCellIndex(
            sheet, info, iter(visible), read_ranges=ranges, row_bounds=bounds,
        )

    return build


def _sources(owner):
    return [(u.location.addr, u.text, u.location.merge) for u in owner.units]


@pytest.mark.parametrize("name", ["Touch", "Shift", "Single", "Inside"])
def test_notes_banner_checks_its_own_columns(read, name):
    merge = None if name == "Single" else "AC8:AD8"
    expected = [] if name == "Inside" else [("AC8", "  Units: CHF  ", merge)]
    for proof in (False, True):
        for ranges in [("A1:XFD13",), ("AB8:AG13",), ("AC8:AD8", "AB9:AG13")]:
            sheet, idx = read(name, *ranges, proof=proof)
            owner, = idx.at("AF12").owners
            block = next(b for b in sheet.blocks if b.block_id == owner.block_id)
            assert block.report_units == ["CHF"]
            assert (owner.label.addr, owner.axis.header.addr, owner.axis.period_key) == (
                "AB12", "AF11", "2041",
            )
            assert _sources(owner) == expected
            assert _sources(idx.at("AG13").owners[0]) == expected
    for ranges, missing in [(("AD8:AG13",), "AC8"), (("AC8:AD8", "AB10:AG13"), "AC9")]:
        _, idx = read(name, *ranges)
        assert idx.at(missing).kind == "unread"
        assert idx.at("AF12").owners[0].units == ()


@pytest.mark.parametrize("name", ["Край", "Рядом"])
def test_intervening_table_can_block_a_merge_away_from_its_anchor(read, name):
    for ranges in [("A1:XFD18",), ("M9:M15", "L16:Q18")]:
        sheet, idx = read(name, *ranges)
        owner, = idx.at("P17").owners
        block = next(b for b in sheet.blocks if b.block_id == owner.block_id)
        assert block.report_units == ["CAD"]
        assert _sources(owner) == (
            [] if name == "Край" else [("M9", "  Единица расчёта: CAD  ", "M9:N9")]
        )


@pytest.mark.parametrize(("size", "kind"), [(2, "matrix"), (4, "params")])
@pytest.mark.parametrize("case", _CASES)
def test_own_value_headings_do_not_count_as_external_evidence(read, size, kind, case):
    name = f"{case}{size}"
    unit = {"Cases": "CHF", "Смета": "GBP", "Years": "CHF"}.get(case)
    expected = [("F7", unit, None)] if unit else []
    for proof in (False, True):
        for ranges in [("A1:XFD12",), ("F7:I12",), ("F7:G7", "H7:I7", "F8:I12")]:
            sheet, idx = read(name, *ranges, proof=proof)
            value = idx.at("I8")
            owner, = value.owners
            block = next(b for b in sheet.blocks if b.block_id == owner.block_id)
            assert (value.cached_value, owner.label.addr, owner.axis.header.addr) == (
                "21", "F8", "I7",
            )
            if case == "Years":
                assert owner.axis.period_key == "2041"
            else:
                assert block.kind == kind
                assert owner.axis.period_key is None and owner.axis.role == "value"
            if ranges[0] != "A1:XFD12":
                assert idx.at("B7").kind == idx.at("O7").kind == "unread"
            assert _sources(owner) == (expected if proof or ranges[0] == "A1:XFD12" else [])
    for ranges in [("G7:I12",), ("F7", "H7:I7", "F8:I12")]:
        _, idx = read(name, *ranges)
        assert idx.at("I8").owners[0].units == ()


@pytest.mark.parametrize(("name", "text"), [("Before", "CAD"), ("Ранее", "Единица измерения: CAD")])
def test_later_heading_does_not_supply_a_unit_to_an_earlier_quote(read, name, text):
    for ranges in [("A1:XFD17",), ("R10:V17",), ("S10", "R12:V17")]:
        _, idx = read(name, *ranges)
        quote, amount = idx.at("S10"), idx.at("S13")
        earlier, = quote.owners
        later, = amount.owners
        assert (quote.cached_value, amount.cached_value) == ("175.06", "17")
        assert earlier.block_id == later.block_id
        assert earlier.axis.header.addr == later.axis.header.addr == "S12"
        assert _sources(earlier) == []
        assert _sources(later) == [("R12", text, None)]


@pytest.mark.parametrize(("name", "left", "right"), [
    ("Direct", "USD", "EUR"), ("Swap", "EUR", "USD"), ("Equal", "USD", "USD"),
])
def test_equal_values_and_years_retain_both_physical_sources(read, name, left, right):
    for ranges in [("A1:XFD9",), ("E5:I5", "J5:L5", "F6:L9")]:
        _, idx = read(name, *ranges)
        first, second = idx.at("H8"), idx.at("K8")
        a, = first.owners
        b, = second.owners
        assert first.cached_value == second.cached_value == "21"
        assert a.axis.period_key == b.axis.period_key == "2040"
        assert a.axis.axis_id != b.axis.axis_id
        assert (a.axis.header.addr, b.axis.header.addr) == ("H7", "K7")
        assert _sources(a) == [("E5", left, "E5:I5")]
        assert _sources(b) == [("J5", right, "J5:L5")]
