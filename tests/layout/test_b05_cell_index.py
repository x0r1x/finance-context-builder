"""Local physical evidence from a fresh workbook, independent of published timeline ids."""

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest
from xlsxwriter import Workbook

from finance_context.context.build import build_context
from finance_context.excel.models import SheetInfo
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.graph.ownership import GraphCells
from finance_context.layout.axes import _axis_candidates
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.cells import LayoutCell
from finance_context.layout.detect import detect_layout
from finance_context.layout.models import (
    AxisPeriod,
    Block,
    LayoutRow,
    RowCell,
    SheetLayout,
    TimeAxis,
)
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _book(path: Path) -> None:
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2020, 1, 1)})
        sheet = book.add_worksheet("Поток")
        sheet.write_row("A1", ["Год", "Отгрузка", "Маржа", "Заявки", "Резерв", "Расходы"])
        sheet.write_row("B2", ["млн руб.", "%", None, "EUR", "USD"])
        sheet.write_column("A3", list(range(2035, 2041)))
        sheet.write_column("B3", [6, 0, 17, 18, None, 20])
        sheet.write_column("C3", [0.2, None, 0.25, None, 0.5, 0.15])
        sheet.write_column("D3", ["задержка", "00017", 17, "—", None, None])
        date = book.add_format({"num_format": "dd.mm.yyyy"})
        sheet.write_datetime("E3", datetime(2037, 1, 3), date)
        sheet.write_formula("E4", "=1/0", None, "#DIV/0!")
        sheet.write_formula("E5", "=B5+2", None, "")
        sheet.write_formula("F6", "=1-1", None, 0)
        sheet.set_column("F:F", 10, None, {"hidden": True})
        sheet.set_row(6, None, None, {"hidden": True})

        sheet = book.add_worksheet("Monthly")
        sheet.write_row("A1", ["Item", "Unit", *range(2035, 2041)])
        sheet.write_row("A2", ["Deliveries", "EUR", 6, 0, 17, 18, None, 20])
        sheet.write_row("A3", ["Margin", "%", 0.2, None, 0.25, None, 0.5, 0.15])
        sheet.write_row("A4", ["Requests", None, 5, 6, 17, 18, None, 20])

        sheet = book.add_worksheet("Shift")
        sheet.merge_range("C3:G3", "Units: USD")
        sheet.merge_range("H3:J3", "Единица измерения: млн руб.")
        sheet.set_row(2, None, None, {"hidden": True})
        sheet.write_row("D5", ["Item", 2036, 2037, 2038, 2036, 2037, 2038])
        sheet.write_row("D6", ["Invoices", 3, 17, 5, 16, 17, 18])
        sheet.write_row("D7", ["Transfers", 9, 8, 7, 6, 5, 4])


def _sources(owner):
    return [(unit.location.addr, unit.text) for unit in owner.units]


def _grid(index):
    # All 30 addresses, including the gaps on hidden row 7 and hidden column F.
    expected = [
        "number number text date empty",
        "zero empty code error empty",
        "number number number uncached_formula empty",
        "number empty dash empty zero",
        "empty number empty empty empty",
        "number number empty empty empty",
    ]
    result = {}
    for row, kinds in enumerate(expected, 3):
        for col, kind in zip("BCDEF", kinds.split(), strict=True):
            addr = f"{col}{row}"
            cell = index.at(addr)
            result[addr] = cell
            assert cell.kind == kind, addr
            assert (cell.location.sheet, cell.location.addr) == ("Поток", addr)
            assert cell.location.row_hidden == (row == 7)
            assert cell.location.col_hidden == (col == "F")
            owner, = cell.owners
            assert owner.label.addr == f"{col}1"
            assert owner.axis.header.addr == f"A{row}"
            assert owner.axis.period_key == str(2032 + row)
            assert owner.axis.hidden == (row == 7)
    assert len(result) == 30
    assert result["D4"].cached_value == "00017"
    assert result["E3"].cached_value == "50043"
    assert result["E4"].cached_value == "#DIV/0!"
    assert result["E5"].cached_value is None and result["E5"].formula_raw == "B5+2"
    assert result["F6"].cached_value == "0" and result["F6"].formula_raw == "1-1"
    assert result["B5"].cached_value == result["D5"].cached_value == "17"
    owner = result["B5"].owners[0]
    assert owner.axis.axis_id == "Поток!c1r3"
    assert _sources(owner) == [("B2", "млн руб.")]
    assert _sources(result["C5"].owners[0]) == [("C2", "%")]
    assert _sources(result["D5"].owners[0]) == []
    assert result["F6"].owners[0].units[0].location.col_hidden
    assert index.at("A5").axes == (owner.axis,)
    return result


def _shifted(index):
    left, right = index.at("F6"), index.at("I6")
    assert left.cached_value == right.cached_value == "17"
    first, = left.owners
    second, = right.owners
    assert first.axis.period_key == second.axis.period_key == "2037"
    assert first.axis.axis_id != second.axis.axis_id
    assert (first.axis.header.addr, second.axis.header.addr) == ("F5", "I5")
    assert _sources(first) == [("C3", "Units: USD")]
    assert _sources(second) == [("H3", "Единица измерения: млн руб.")]
    assert second.units[0].location.row_hidden
    assert second.units[0].location.merge == "H3:J3"
    assert index.at("I3").location.merge == "H3:J3"
    assert index.at("I3").cached_value is None
    return left, right


def _legacy(dest, meta, layout, loaded):
    build_context(
        job_id="probe", workbook_meta=meta.model_dump(), layout=layout,
        book_dir=dest, cells=loaded, context_dir=dest / "context",
    )
    graph = GraphCells(layout)
    return (
        (dest / "context/context.json").read_bytes(),
        graph.at("Поток", 5, 2), graph.at("Monthly", 2, 5),
        graph.at("Shift", 6, 6), graph.at("Shift", 6, 9),
    )


def test_physical_positions_and_legacy_output(tmp_path):
    source = tmp_path / "axis.xlsx"
    _book(source)
    results = []
    for streaming in (False, True):
        dest = tmp_path / str(streaming)
        settings = Settings(parse_streaming=streaming, _env_file=None)
        meta = parse_workbook(source, dest, settings=settings)
        compile_workbook(dest, settings=settings)
        cells = read_parquet(dest / "ir/cells.parquet")
        loaded = None if streaming else cells
        layout = layout_workbook(dest, cells=loaded, settings=settings)

        before = _legacy(dest, meta, layout, loaded)
        assert before[1] == ("Поток|1|c2|Поток!c1r3", "2037")
        assert before[3] == before[4] == ("Shift|6|Shift!r5", "2037")
        snapshot = deepcopy((cells, meta, layout))
        vertical, horizontal, shifted = [
            PhysicalCellIndex(
                sheet, info,
                _read_layout_sheet(dest, sheet.name, meta.model_dump())
                if streaming else iter(cells),
                read_ranges=["A1:J8"],
            )
            for sheet, info in zip(layout.sheets, meta.sheets, strict=True)
        ]
        grid = _grid(vertical)
        partial = PhysicalCellIndex(
            layout.sheets[0], meta.sheets[0], (c for c in cells if c["col"] < 6),
            read_ranges=["A1:E8"],
        )
        for addr, cell in grid.items():
            observed = partial.at(addr)
            if addr.startswith("F"):
                assert observed.kind == "unread" and observed.cached_value is None
            else:
                assert observed == cell
        item, = horizontal.at("E2").owners
        assert item.axis.axis_id == "Monthly!r1" and item.axis.header.addr == "E1"
        assert item.axis.period_key == "2037"
        assert _sources(item) == [("B2", "EUR")]
        assert item.units[0].location.sheet == "Monthly"
        assert _sources(horizontal.at("E4").owners[0]) == []
        results.append((grid, item, _shifted(shifted), before))
        assert (cells, meta, layout) == snapshot
        assert _legacy(dest, meta, layout, loaded) == before
    assert results[0] == results[1]


def test_partial_read_and_overlapping_candidates():
    # The vertical and horizontal views share a value, not their sources or axes.
    def block(name, row):
        label = 1 if row.value_col else 5
        return Block(block_id=name, label_col=label, rows=[row], axis_ids=[name])

    vertical = LayoutRow(row=1, label="Sales", value_col=2)
    horizontal = LayoutRow(row=2, label="Costs", cells=[RowCell(col=3, role="unit")])
    axes = [
        TimeAxis(id="V", header_row=2, transposed=True, periods=[
            AxisPeriod(row=2, col=1, text="2037", period_key="2037"),
        ]),
        TimeAxis(id="H", header_row=1, periods=[
            AxisPeriod(col=2, text="2038", period_key="2038", hidden=True),
            AxisPeriod(col=4, text="2039", period_key="2039"),
        ]),
    ]
    sheet = SheetLayout(name="S", axes=axes, blocks=[block("V", vertical), block("H", horizontal)])
    info = SheetInfo(name="S", sheet_id=1, merges=["C2:C8"])
    cells = [
        LayoutCell("S", 1, 1, "A1", cached_value="GBP", cache_type="s"),
        LayoutCell("S", 2, 2, "B2", cached_value="0", cache_type="n"),
        LayoutCell("S", 2, 3, "C2", cached_value="%", cache_type="s"),
    ]
    bounds = PhysicalCellIndex.row_bounds(sheet.name, cells)
    index = PhysicalCellIndex(
        sheet, info, cells, read_ranges=["A1:C8", "F3:F8"], row_bounds=bounds,
    )
    assert index.at("D2").kind == "unread" and index.at("D2").owners
    assert index.at("C7").location.merge == "C2:C8"
    assert index.at("F8").kind == "empty"
    assert index.at("E8").kind == "unread"
    owners = {item.block_id: item for item in index.at("B2").owners}
    assert owners["V"].axis.period_key == "2037"
    assert owners["H"].axis.hidden
    assert _sources(owners["V"]) == [("A1", "GBP")]
    assert _sources(owners["H"]) == [("C2", "%")]
    horizontal.excluded_cols = [2]
    partial = PhysicalCellIndex(sheet, info, cells, read_ranges=[])
    assert partial.at("B2").owners[0].units == ()
    updated = PhysicalCellIndex(sheet, info, cells, read_ranges=[], row_bounds=bounds)
    assert updated.at("B2").owners == (owners["V"],)


def test_full_sheet_ranges_do_not_allocate_empty_positions():
    sheet = SheetLayout(name="S", blocks=[])
    info = SheetInfo(name="S", sheet_id=1, merges=["B2:XFD1048576"], hidden=True)
    index = PhysicalCellIndex(sheet, info, [], read_ranges=["A1:XFD1048576"])
    for addr in ("B2", "XFD1048576"):
        cell = index.at(addr)
        assert cell.kind == "empty" and not cell.owners
        assert cell.location.sheet_hidden and cell.location.merge == "B2:XFD1048576"
    assert len(index) == 0


@pytest.mark.parametrize(("value", "cache_type", "fmt", "formula", "kind"), [
    ("0", "s", None, None, "text"),
    ("17", "n", "000000", None, "code"),
    ("ПР-007", "s", None, None, "code"),
    ("#DIV/0!", "inlineStr", None, None, "text"),
    ("FALSE", "b", None, None, "boolean"),
    ("", "str", None, '""', "text"),
    ("2037-01-01", "d", None, None, "date"),
    ("-0.00", "n", None, None, "zero"),
])
def test_cache_evidence(value, cache_type, fmt, formula, kind):
    sheet = SheetLayout(name="S", blocks=[])
    info = SheetInfo(name="S", sheet_id=1)
    cell = LayoutCell(
        "S", 2, 3, "C2", cached_value=value, cache_type=cache_type,
        number_format=fmt, formula_raw=formula,
    )
    found = PhysicalCellIndex(sheet, info, [cell], read_ranges=[]).at("C2")
    assert found.kind == kind
    assert found.cached_value == value and found.cache_type == cache_type


def _records(rows):
    return [
        LayoutCell(
            "Local", r, c, None, cached_value=str(value),
            cache_type="s" if isinstance(value, str) else "n",
        )
        for r, values in enumerate(rows, 1)
        for c, value in enumerate(values, 1) if value is not None
    ]


def _local(rows):
    cells = _records(rows)
    sheet, = detect_layout(cells).sheets
    info = SheetInfo(name=sheet.name, sheet_id=1)
    return PhysicalCellIndex(
        sheet, info, cells, read_ranges=["A1:J12"],
        row_bounds=PhysicalCellIndex.row_bounds(sheet.name, cells),
    )


def test_report_caption_above_labels_and_no_leak_from_another_table():
    table = [
        ["Item", 2037, 2038, 2039],
        ["Proceeds", 9, 10, 11],
        ["Returns", 8, 9, 10],
    ]
    banner = _local([["Units: EUR"], [], *table])
    assert _sources(banner.at("B4").owners[0]) == [("A1", "Units: EUR")]
    offset = _local([[None, "Units: GBP"], [], *table])
    assert _sources(offset.at("D4").owners[0]) == [("B1", "Units: GBP")]
    separate = _local([
        ["Product", "Units", 2035, 2036, 2037],
        ["Cash", "USD", 6, 7, 9],
        [],
        *table,
    ])
    assert _sources(separate.at("E2").owners[0]) == [("B2", "USD")]
    assert _sources(separate.at("B5").owners[0]) == []


def test_corner_uses_all_periods_but_no_amounts_beyond_them():
    for extra in ([], [None, 0.929]):
        index = _local([
            ["CHF", "Note", *(["FY 2036", "FY 2037", "FY 2038"] * 2), *extra],
            ["Rent", None, 13, 14, 15, 16, 17, 18],
            ["Sales", None, 31, 32, 33, 34, 35, 36],
        ])
        for addr, header in (("D2", "D1"), ("G2", "G1")):
            owner, = index.at(addr).owners
            assert owner.axis.header.addr == header
            assert owner.axis.period_key == "2037"
            assert _sources(owner) == ([] if extra else [("A1", "CHF")])


def test_vertical_corner_and_shifted_units():
    values = [[2037, 8, 9], [2038, 9, 10], [2039, 10, 11]]
    first = _local([["EUR", "Billings", "Payments"], *values])
    owner, = first.at("B2").owners
    assert owner.axis.period_key == "2037" and owner.axis.header.addr == "A2"
    assert _sources(owner) == [("A1", "EUR")]
    other = _local([
        [], [], [None, None, "Год", "Оплата", "Налоги"],
        [None, None, "млн руб."],
        *[[None, None, *row] for row in values],
    ])
    shifted, = other.at("D5").owners
    assert shifted.axis.period_key == "2037" and shifted.axis.header.addr == "C5"
    assert _sources(shifted) == [("C4", "млн руб.")]


def test_repeated_tables_keep_their_pre_sharing_axes():
    table = [["Item", 2037, 2038, 2039], ["Sales", 1, 2, 3], ["Returns", 4, 5, 6]]
    cells = _records([["Units: USD"], *table, [], ["Units: EUR"], *table])
    sheet, = detect_layout(cells).sheets
    assert sheet.blocks[0].axis_ids == sheet.blocks[1].axis_ids
    by_row = defaultdict(list)
    for cell in cells:
        by_row[cell.row].append(cell)
    # These are the local axes available before _share_repeated_axes in detect.
    found, _ = _axis_candidates(sheet.name, by_row, False)
    index = PhysicalCellIndex(
        sheet, SheetInfo(name=sheet.name, sheet_id=1), cells, read_ranges=["A1:D9"],
        original_axes={axis.id: [axis] for _, axis in found},
    )
    top, = index.at("B3").owners
    bottom, = index.at("B8").owners
    assert top.axis.period_key == bottom.axis.period_key == "2037"
    assert (top.axis.header.addr, bottom.axis.header.addr) == ("B2", "B7")
    assert _sources(top) == [("A1", "Units: USD")]
    assert _sources(bottom) == [("A6", "Units: EUR")]


def test_parameter_value_keeps_unit_without_inventing_a_year():
    index = _local([
        ["Parameter", "Unit", "Value"],
        ["Limit", "USD", 10],
        ["Rate", "%", 0.1],
        ["Fee", "EUR", 7],
        ["Sales", "USD", 300],
    ])
    rate, = index.at("C3").owners
    assert rate.axis.period_key is None and rate.axis.role == "value"
    assert rate.axis.header.addr == "C1" and _sources(rate) == [("B3", "%")]


def test_declared_unit_field_preserves_literal_evidence(tmp_path):
    cases = [
        ("Склад", "Ед. изм.", "т"),
        ("Контроль", "Ед. изм.", "тонны"),
        ("Длина", "Ед. изм.", "м"),
        ("Отрезки", "Единицы измерения", "тыс. м"),
        ("Неизвестная", "Ед. изм.", "  пак.-эл.  "),
        ("Stock", "Unit", "t"),
        ("Orders", "Units", "m"),
        ("Shipments", "Unit of measure", "bundle-z"),
        ("Picks", "UoM", "thousand m"),
    ]
    path = tmp_path / "warehouse.xlsx"
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2020, 3, 4)})
        for name, heading, unit in cases:
            sheet = book.add_worksheet(name)
            english = name.isascii()
            sheet.write_row("A4", ["Item" if english else "Показатель", None, heading, 2035, 2036])
            labels = (
                ("Unfilled orders", "Ready to ship", "Balance") if english else
                ("Неисполненные заявки", "Заказы к отгрузке", "Остаток")
            )
            sheet.write_column("A5", labels)
            sheet.write_column("C5", [unit, "pcs" if english else "шт."])
            for addr in ("D5", "D6", "D7"):
                sheet.write_row(addr, [17, 17])
    for streaming in (False, True):
        dest = tmp_path / str(streaming)
        settings = Settings(parse_streaming=streaming, _env_file=None)
        meta = parse_workbook(path, dest, settings=settings)
        compile_workbook(dest, settings=settings)
        cells = None if streaming else read_parquet(dest / "ir/cells.parquet")
        layout = layout_workbook(dest, cells=cells, settings=settings)
        for sheet, info, (name, _, unit) in zip(layout.sheets, meta.sheets, cases, strict=True):
            assert sheet.name == name
            records = cells if cells is not None else _read_layout_sheet(dest, name, None)
            index = PhysicalCellIndex(sheet, info, records, read_ranges=["A4:E7"])
            for col in "DE":
                value = index.at(f"{col}5")
                owner, = value.owners
                assert value.cached_value == "17" and owner.label.addr == "A5"
                assert owner.axis.header.addr == f"{col}4"
                assert _sources(owner) == [("C5", unit)], name
                assert _sources(index.at(f"{col}6").owners[0]) == [
                    ("C6", "pcs" if name.isascii() else "шт.")
                ]
                assert _sources(index.at(f"{col}7").owners[0]) == []


@pytest.mark.parametrize(("heading", "text"), [
    ("Пометка", "пак.-эл."), ("Custom", "bundle-z"), ("Notes", "m"),
    ("Unit", "  "), ("Ед. изм.", "—"), ("Unit", 17),
])
def test_no_unit_from_other_fields_or_missing_text(heading, text):
    index = _local([
        ["Item", heading, 2035, 2036],
        ["In transit", text, 17, 17],
        ["Ready", "pcs", 17, 17],
        ["Balance", None, 17, 17],
    ])
    assert _sources(index.at("C2").owners[0]) == []
