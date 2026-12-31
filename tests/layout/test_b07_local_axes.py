"""Local period and group candidates through real B05 reads and saved layouts."""

from datetime import datetime
from functools import cache
from io import BytesIO
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook
from xlsxwriter.utility import xl_rowcol_to_cell as address

from finance_context.excel.a1 import parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.local_axes import local_axes
from finance_context.layout.local_axes_search import discover_local_axes
from finance_context.layout.models import Layout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _pairs(sheet, case):
    sheet.write("E6", "Year")
    sheet.write("E7", "Item")
    years = [2039, 2036, 2040, 2038, 2037] if case == "Moved" else range(2036, 2041)
    for n, year in enumerate(years):
        col = 5 + 2 * n
        if case in ("Repeated", "Missing"):
            sheet.write(5, col, year)
            if case != "Missing" or n != 2:
                sheet.write(5, col + 1, year)
        else:
            sheet.merge_range(5, col, 5, col + 1, year)
        sheet.write_row(6, col, ["EUR", "USD"] if case == "Swap" else ["USD", "EUR"])
    for row, label in enumerate(["Rent", "Water", "Heat"], 7):
        sheet.write(row, 4, label)
        for col in range(5, 15):
            if (row, col) != (8, 10):
                sheet.write(row, col, 16 + col)
    if case == "Hidden":
        sheet.set_column("K:K", 12, None, {"hidden": True})
    if case == "Uncached":
        sheet.write_formula("K9", "=2+2", None, "")
    if case == "EmptyText":
        sheet.write_formula("K9", '=""', None, "EMPTY_TEXT")


def _payments(sheet, left, right):
    if left:
        sheet.merge_range("E5:I5", left)
    sheet.merge_range("J5:L5", right)
    sheet.write_row("F7", ["Статья", 2039, 2040, 2041, 2039, 2040, 2041])
    sheet.write_row("F8", ["Оплата", 17, 21, 41, 16, 21, 44])
    sheet.write_row("F9", ["Аренда", 18, 22, 42, 17, 22, 45])


def _repeat(sheet, width):
    for row, title, size in [(5, "USD", 5), (13, "EUR", width)]:
        sheet.write(f"D{row}", title)
        for n in range(size):
            if row == 13 and n < 5:
                sheet.write_formula(12, 4 + n, "=" + address(4, 4 + n), None, 2036 + n)
            else:
                sheet.write(row - 1, 4 + n, 2036 + n)
        sheet.write_row(f"N{row}", ["янв.20", "фев.20", "мар.20", "апр.20"])
    for row, label in [(14, "Сбор"), (15, "Пошлина")]:
        sheet.write_row(f"D{row}", [label, *([21] * width)])
        sheet.write_row(f"N{row}", [21] * 4)


def _vertical(sheet):
    sheet.write_row("J4", ["Год", "Валюта", "Вода", "Аренда", "Свет"])
    for n, year in enumerate([2047, 2046, 2045, 2044, 2043]):
        row = 5 + 2 * n
        sheet.merge_range(f"J{row}:J{row + 1}", year)
        for i, token in enumerate(["CAD", "CHF"]):
            sheet.write_row(f"K{row + i}", [token, 73, None if n == 2 and i else 73, 73])
    sheet.set_row(7, None, None, {"hidden": True})


def _grid(sheet):
    sheet.write_row("A1", ["Год", "Топливо", "Скидка", "Рег. номер", "Сбор", "Бронь"])
    sheet.write_row("B2", ["млн руб.", "%", None, "GBP", "EUR"])
    sheet.write_column("A3", list(range(2042, 2048)))
    sheet.write_column("B3", [5, 0, 31, 11, None, 12])
    sheet.write_column("C3", [0.1, None, 0.5, None, 0.35, 0.33])
    sheet.write_column("D3", ["выдан", "00018", 31, "—"])
    sheet.write_formula("E4", "=4/0", None, "#DIV/0!")
    sheet.write_formula("E5", "=B5+C5", None, "")
    sheet.write_formula("F6", "=4-4", None, 0)
    sheet.write_formula("F8", '=""', None, "EMPTY_TEXT")
    sheet.set_column("F:F", 11, None, {"hidden": True})
    sheet.set_row(6, None, None, {"hidden": True})
    sheet.merge_range("D7:E7", "")


_GROUPS = {
    "Pay": ("USD", "EUR"),
    "Reverse": ("EUR", "USD"),
    "Short": ("тыс. руб.", "EUR"),
    "Long": ("Командировки по России, тыс. руб.", "Travel abroad, EUR"),
    "Removed": (None, "EUR"),
}


def _book(path):
    buf = BytesIO()
    with Workbook(buf) as book:
        book.set_properties({"created": datetime(2026, 12, 21)})
        for name in ("Merged", "Hidden", "Repeated", "Missing", "Moved", "Swap",
                     "Uncached", "EmptyText"):
            _pairs(book.add_worksheet(name), name)
        for name, captions in _GROUPS.items():
            _payments(book.add_worksheet(name), *captions)
        for width in (4, 5, 6):
            _repeat(book.add_worksheet(f"Table{width}"), width)
        _vertical(book.add_worksheet("Вниз"))
        _grid(book.add_worksheet("Площадка"))
    with ZipFile(buf) as source, ZipFile(path, "w") as out:
        for part in source.infolist():
            out.writestr(part, source.read(part).replace(b"<v>EMPTY_TEXT</v>", b"<v/>"))


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def read(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("axes")
    source = dest / "axes.xlsx"
    _book(source)
    stream = request.param
    cfg = Settings(_env_file=None, parse_streaming=stream, layout_columnar_facts=stream)
    meta = parse_workbook(source, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    data = None if stream else read_parquet(dest / "ir/cells.parquet")
    live = layout_workbook(dest, cells=data, settings=cfg)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())

    @cache
    def records(name):
        if data is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in data if c["sheet"] == name]

    def indexes(name, *ranges):
        info = next(s for s in meta.sheets if s.name == name)
        cells = records(name)
        subset = []
        for ref in ranges or ("A1:XFD20",):
            lo, _, hi = ref.partition(":")
            x, y = parse_addr(lo)
            u, v = parse_addr(hi or lo)
            subset.extend(c for c in cells if x <= c["col"] <= u and y <= c["row"] <= v)
        for layout in (live, saved):
            sheet = next(s for s in layout.sheets if s.name == name)
            if layout is saved:
                sheet = sheet.model_copy(update={"blocks": sheet.blocks[::-1],
                                                 "axes": sheet.axes[::-1]})
            yield PhysicalCellIndex(
                sheet, info, reversed(subset) if layout is saved else subset,
                read_ranges=ranges or ("A1:XFD20",),
                row_bounds=PhysicalCellIndex.row_bounds(name, cells),
            )

    return indexes


def _points(read, name, *ranges, **area):
    live, saved = (list(local_axes(i, **area)) for i in read(name, *ranges))
    assert live == saved
    return {p.position.location.addr: p for p in live}


_PAIRS = dict(periods="F6:O6", labels="E8:E10", group_line=7)


@pytest.mark.parametrize("name", ["Merged", "Repeated", "Hidden", "Swap", "Moved"])
def test_shared_year_has_two_physical_groups(read, name):
    points = _points(read, name, **_PAIRS)
    assert points == _points(read, name, "F6:O6", "E8:O10", "F7:O7", **_PAIRS)
    assert len(points) == 30
    assert sum(p.position.kind == "number" for p in points.values()) == 29
    years = [2039, 2036, 2040, 2038, 2037] if name == "Moved" else range(2036, 2041)
    for i, (addr, p) in enumerate(points.items()):
        row, col = divmod(i, 10)
        left = 5 + col // 2 * 2
        assert addr == address(7 + row, 5 + col)
        assert p.label.location.addr == f"E{8 + row}"
        assert p.period_key == str(years[col // 2])
        assert p.header.location.addr == address(5, 5 + col if name == "Repeated" else left)
        merge = f"{address(5, left)}:{address(5, left + 1)}"
        assert p.header.location.merge == (None if name == "Repeated" else merge)
        assert p.group.location.addr == address(6, 5 + col)
        codes = ("EUR", "USD") if name == "Swap" else ("USD", "EUR")
        assert p.group.cached_value == codes[col % 2]
        assert p.position.kind == ("empty" if i == 15 else "number")
        assert p.position.location.col_hidden == (name == "Hidden" and col == 5)
        assert p.slot == p.offset == col and not p.issues


@pytest.mark.parametrize("name", _GROUPS)
def test_adjacent_groups_keep_local_slots_and_their_own_caption(read, name):
    area = dict(periods="G7:L7", labels="F8:F9", group_line=5)
    points = _points(read, name, **area)
    assert points == _points(read, name, "F7:L9", "E5:L5", "G6:L6", **area)
    partial = _points(read, name, "F7:L9", "E5:L5", "H6", "K6", **area)
    for n, col in enumerate("HK"):
        point = points[col + "8"]
        assert point == partial[col + "8"]
        assert point.position.cached_value == "21" and point.period_key == "2040"
        assert point.axis_start.addr == ("G7", "J7")[n]
        assert point.slot == 1 and point.offset == 1 + n * 3
        assert point.header.location.addr == col + "7"
        assert point.group.cached_value == _GROUPS[name][n]
        if name == "Removed" and n == 0:
            assert point.issues == ("missing_group",)
        else:
            assert point.group.location.addr == ("E5", "J5")[n]
            assert point.group.location.merge == ("E5:I5", "J5:L5")[n]
    # The group's geometry is still readable at G8, but G6 is unknown.
    # The axis cannot manufacture the evidence withheld by the index.
    assert points["G8"].group == partial["G8"].group
    assert not partial["G8"].position.owners[0].units
    if name == "Pay":
        assert points["G8"].position.owners[0].units[0].location.addr == "E5"


def test_transposed_pairs_keep_their_addresses_and_hidden_place(read):
    area = dict(periods="J5:J14", labels="L4:N4", group_line=11, transposed=True)
    points = _points(read, "Вниз", **area)
    assert points == _points(read, "Вниз", "J5:K14", "L4:N14", **area)
    assert len(points) == 30
    assert sum(p.position.kind == "number" for p in points.values()) == 29
    for i, (addr, point) in enumerate(points.items()):
        series, offset = divmod(i, 10)
        assert addr == address(4 + offset, 11 + series)
        assert point.position.location.row_hidden == (offset == 3)
        assert point.period_key == str(2047 - offset // 2)
        assert point.header.location.addr == f"J{5 + 2 * (offset // 2)}"
        assert point.group.location.addr == f"K{5 + offset}"
        assert point.group.cached_value == ("CAD", "CHF")[offset % 2]
        assert point.label.location.addr == address(3, 11 + series)
        assert point.slot == offset


@pytest.mark.parametrize("width", [4, 5, 6])
def test_reused_calendar_does_not_extend_or_shorten_a_local_axis(read, width):
    area = dict(periods="E13:Q13", labels="D14:D15")
    name = f"Table{width}"
    points = _points(read, name, **area)
    assert points == _points(read, name, "D14:Q15", "D13:Q13", **area)
    for addr, period, first in [("F14", "2037", "E13"), ("O14", "2020-02", "N13")]:
        point = points[addr]
        assert point.header.location.addr == addr[0] + "13"
        assert point.slot == 1 and point.axis_start.addr == first
        assert point.period_key == period
        owner, = point.position.owners
        assert [u.location.addr for u in owner.units] == ["D13"]
    if width == 4:
        for addr in ("I14", "I15"):
            assert not points[addr].position.owners
            assert points[addr].slot is points[addr].period_key is None
            assert points[addr].issues == ("absent_slot",)
    if width == 6:
        assert points["J14"].header.location.addr == "J13"
        assert points["J14"].period_key == "2041" and points["J14"].slot == 5
    clipped = _points(read, name, "D5:Q5", "D14:Q15", **area)
    assert clipped["F14"].period_key is None and "unread_period" in clipped["F14"].issues


def test_absent_period_unread_region_and_cache_distinctions(read):
    missing = _points(read, "Missing", **_PAIRS)["K8"]
    assert missing.position.cached_value == "26" and missing.slot is missing.period_key is None
    assert missing.header.location.addr == "K6" and "missing_period" in missing.issues
    assert missing.group.location.addr == "K7"
    partial = _points(read, "Merged", "E8:J10", "L8:O10", "F6:O7", **_PAIRS)
    assert partial["K9"].position.kind == "unread"
    assert partial["K9"].issues == ("unread_value",)
    assert partial["K9"].period_key == "2038" and partial["L9"].slot == 6
    no_anchor = _points(read, "Merged", "E7:O10", "K6:O6", **_PAIRS)["K8"]
    assert no_anchor.header.location.addr == "J6" and no_anchor.period_key is None
    assert "unread_period" in no_anchor.issues
    no_group = _points(read, "Merged", "E8:O10", "F6:O6", **_PAIRS)["G8"]
    assert no_group.group.kind == "unread" and "unread_group" in no_group.issues
    for name, issue in (("Uncached", "uncached_value"), ("EmptyText", "empty_text_value")):
        point = _points(read, name, **_PAIRS)["K9"]
        assert point.issues == (issue,) and point.period_key == "2038" and point.slot == 5


def test_calendar_ids_alone_do_not_supply_unread_headers(read):
    area = dict(periods="G7:L7", labels="F8")
    complete = _points(read, "Pay", **area)
    assert complete["H8"].slot == complete["K8"].slot == 1
    assert complete["H8"].axis_start != complete["K8"].axis_start
    partial = _points(read, "Pay", "F8:L8", "I7:L7", **area)
    assert partial["H8"].position.owners[0].axis.period_key == "2040"
    assert partial["H8"].slot is partial["H8"].period_key is None
    assert "unread_period" in partial["H8"].issues
    assert partial["K8"].period_key == "2040" and partial["K8"].slot == 1
    # A visible header keeps its physical slot when the preceding one
    # is not read but the same axis still identifies both places.
    sparse = _points(read, "Pay", "F8:L8", "H7", "K7", **area)
    for col in "HK":
        assert sparse[col + "8"].slot == 1
    for col in "GJ":
        assert sparse[col + "8"].slot is sparse[col + "8"].period_key is None


def test_external_labels_in_a_vertical_grid(read):
    area = dict(periods="A3:A8", labels="B1:F1", transposed=True)
    grid = _points(read, "Площадка", **area)
    assert len(grid) == 30
    assert grid == _points(read, "Площадка", "B3:F8", "A1:F2", "A3:A8", **area)
    crop = _points(read, "Площадка", "B3:F8", **area)
    for addr, p in grid.items():
        col, row = addr
        assert p.label.location.addr == col + "1"
        assert p.period_key == str(2039 + int(row)) and p.slot == int(row) - 3
        assert p.header.location.addr == "A" + row
        assert p.position.location.row_hidden == (row == "7")
        assert p.position.location.col_hidden == (col == "F")
        assert crop[addr].period_key is None and "unread_label" in crop[addr].issues
    assert grid["D7"].position.location.merge == grid["E7"].position.location.merge == "D7:E7"
    assert grid["E5"].issues == ("uncached_value",)
    assert grid["F8"].issues == ("empty_text_value",)
    assert [grid[a].position.kind for a in ("B4", "E4", "D6")] == ["zero", "error", "dash"]


@pytest.mark.parametrize("other", ["2040", "2052"])
def test_ambiguous_projections_retain_both_candidates(other):
    from finance_context.excel.models import SheetInfo
    from finance_context.layout.cells import LayoutCell
    from finance_context.layout.models import AxisPeriod, Block, LayoutRow, SheetLayout, TimeAxis

    cells = [LayoutCell("S", r, c, a, cached_value=v, cache_type=t) for r, c, a, v, t in (
        (2, 3, "C2", "2040", "n"), (3, 2, "B3", "Freight", "s"), (3, 3, "C3", "8", "n"),
    )]
    for order in (("a", "b"), ("b", "a")):
        blocks, axes = [], []
        for name in order:
            key = "2040" if name == "a" else other
            period = AxisPeriod(col=3, text="2040", period_key=key)
            axes.append(TimeAxis(id=name, header_row=2, periods=[period]))
            blocks.append(Block(block_id=name, axis_ids=[name], label_col=2,
                                rows=[LayoutRow(row=3, label="Freight")]))
        sheet = SheetLayout(name="S", blocks=blocks, axes=axes)
        index = PhysicalCellIndex(sheet, SheetInfo(name="S", sheet_id=1), cells,
                                  read_ranges=["B2:C3"])
        point, = local_axes(index, periods="C2", labels="B3")
        assert {o.block_id for o in point.position.owners} == {"a", "b"}
        assert point.slot is point.axis_start is None
        if other == "2040":
            assert point.period_key == "2040" and "ambiguous_axis" in point.issues
        else:
            assert point.period_key is None and "ambiguous_period" in point.issues


@pytest.mark.parametrize("periods, labels, group_line", [
    ("G7:", "F8", None), ("G7:L8", "F8", None), ("G7:L7", "F8:G8", None),
    ("G7:L7", "H8", None), ("G7:L7", "F8", 8), ("G7:L7", "F8", 7),
])
def test_region_requires_two_disjoint_straight_lines(read, periods, labels, group_line):
    index = next(read("Pay"))
    with pytest.raises(ValueError):
        list(local_axes(index, periods=periods, labels=labels, group_line=group_line))


@pytest.mark.parametrize(
    "name", ["Merged", "Repeated", "Moved", "Swap", "Hidden", "Вниз", "Площадка"]
)
def test_discovery_preserves_physical_rectangles(read, name):
    window = "A1:U20"
    live, saved = [discover_local_axes(i, window=window) for i in read(name, window)]
    assert live == saved
    assert not live.issues
    points = [p for proposal in live.proposals for p in proposal.points]
    assert len(points) == len({p.position.location.addr for p in points}) == 30
    if name == "Площадка":
        assert all(p.label.location.row == 1 for p in points)
        assert {p.position.location.addr for p in points} == {
            f"{col}{row}" for col in "BCDEF" for row in range(3, 9)
        }
    else:
        assert sum(p.position.kind == "number" for p in points) == 29
        for p in points:
            assert p.slot == p.offset
            assert p.header.cached_value == p.period_key
            assert p.group.cached_value in {"USD", "EUR", "CAD", "CHF"}
