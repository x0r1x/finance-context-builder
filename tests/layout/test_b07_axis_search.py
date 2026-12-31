"""Search a physical window without passing reference coordinates to discovery."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook

from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.local_axes import local_axes
from finance_context.layout.local_axes_search import discover_local_axes
from finance_context.layout.models import Layout
from finance_context.layout.stage import layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet

_WINDOW = "A1:AP24"
_VARIANTS = {
    "Pay": ("USD", "EUR"),
    "Hide": ("USD", "EUR"),
    "Other": ("USD", "GBP"),
    "Swap": ("EUR", "USD"),
    "Same": ("USD", "USD"),
    "Missing": ("USD", None),
    "Table": ("USD", "EUR"),
    "Quote": ("USD", "Курс EUR/USD"),
    "Declare": ("USD", "Валюта: EUR"),
    "Zero": ("USD", "EUR"),
}


def _write(path, epoch):
    with Workbook(path, {"date_1904": epoch}) as book:
        book.set_properties({"created": datetime(2026, 12, 12)})
        fmt = book.add_format({"num_format": "dd/mm/yyyy"})
        for name, (left, right) in _VARIANTS.items():
            sh = book.add_worksheet(name)
            sh.merge_range("E5:I5", left)
            if right:
                sh.merge_range("J5:L5", right)
            sh.write_row("F7", ["Статья", *([2039, 2040, 2041] * 2)])
            sh.write_row("F8", ["Оплата", 17, 21, 41, 16, 21, 44])
            sh.write_row("F9", ["Аренда", 18, 22, 42, 17, 22, 45])
            if name == "Hide":
                sh.set_column("K:K", 10, None, {"hidden": True})
            if name == "Table":
                sh.write("J8", "Отгрузка")
            if name == "Zero":
                sh.write("H6", 0)
        for name in ("Shown", "Edge", "Cross", "Dates", "Partial", "First"):
            sh = book.add_worksheet(name)
            sh.write("D7", "Год")
            years = [2039, 2040, 2041] * 2
            if name == "Partial":
                years[4] = 2042
            for col, year in enumerate(years, 4):
                if name == "Cross":
                    sh.merge_range(6, col, 7, col, year)
                else:
                    sh.write(6, col, year, fmt if name == "Dates" and col == 5 else None)
            sh.write_row("D9", ["Платёж за сырьё", *([21] * 6)])
            sh.write_row("D10", ["Расходы", *([22] * 6)])
            if name == "First":
                sh.set_column("E:E", 11, None, {"hidden": True})
            if name in {"Edge", "Partial"}:
                sh.set_column("F:F", 11, None, {"hidden": True})
        for name in ("Down", "Across"):
            sh = book.add_worksheet(name)
            sh.write_row("AA6", ["Year", None, "Freight", "Rent"])
            for row, year in enumerate([2054, 2053, 2052, 2051] * 2, 6):
                if name == "Across":
                    sh.merge_range(row, 26, row, 27, year)
                else:
                    sh.write(row, 26, year)
                sh.write_row(row, 28, [71, 71])
            sh.set_row(6, None, None, {"hidden": True})
        sh = book.add_worksheet("Separate")
        for label, first in [("Payments", 5), ("Shipments", 14)]:
            sh.write_row(6, first, ["Year", 2039, 2040, 2041])
            sh.write_row(7, first, [label, 17, 21, 41])


def _xml(source):
    with ZipFile(source) as z:
        strings = [
            "".join(n.itertext()) for n in ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
        ]
        wb = ElementTree.fromstring(z.read("xl/workbook.xml"))
        for i, sheet in enumerate(wb.findall(".//{*}sheet"), 1):
            root = ElementTree.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
            values = {}
            for cell in root.findall(".//{*}c"):
                raw = cell.findtext("{*}v")
                values[cell.get("r")] = strings[int(raw)] if cell.get("t") == "s" else raw
            yield sheet.get("name"), (root, values)


@pytest.fixture(scope="module", params=[(False, False), (True, False), (False, True), (True, True)])
def data(tmp_path_factory, request):
    stream, epoch = request.param
    dest = tmp_path_factory.mktemp("axis_search")
    source = dest / "window.xlsx"
    _write(source, epoch)
    xml = dict(_xml(source))
    cfg = Settings(
        _env_file=None,
        parse_streaming=stream,
        layout_columnar_facts=stream,
        graph_stream=stream,
        json_stream=stream,
    )
    meta = parse_workbook(source, dest, settings=cfg)
    assert meta.date1904 == epoch
    compile_workbook(dest, settings=cfg)
    cells = read_parquet(dest / "ir/cells.parquet")
    live = layout_workbook(dest, cells=None if stream else cells, settings=cfg)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())

    def search(name, *, omit=None, ranges=(_WINDOW,), manual=None, system=epoch, window=_WINDOW):
        info = next(s for s in meta.sheets if s.name == name)
        records = [c for c in cells if c["sheet"] == name and c["addr"] != omit]
        results = []
        for layout in (live, saved):
            sheet = next(s for s in layout.sheets if s.name == name)
            if layout is saved:
                records.reverse()
                sheet = sheet.model_copy(
                    update={"axes": sheet.axes[::-1], "blocks": sheet.blocks[::-1]}
                )
            index = PhysicalCellIndex(
                sheet,
                info,
                records,
                read_ranges=ranges,
                row_bounds=PhysicalCellIndex.row_bounds(name, cells),
            )
            if manual:
                results.append(list(local_axes(index, date1904=system, **manual)))
            else:
                results.append(discover_local_axes(index, window=window, date1904=system))
        assert results[0] == results[1]
        return results[0]

    return search, xml, epoch


def _points(result):
    points = [p for proposal in result.proposals for p in proposal.points]
    by_address = {p.position.location.addr: p for p in points}
    assert len(by_address) == len(points)
    return by_address


@pytest.mark.parametrize("name", _VARIANTS)
def test_physical_window(data, name):
    search, xml, _ = data
    root, values = xml[name]
    result = search(name)
    assert not result.issues
    assert result.window == _WINDOW
    assert {r.periods for r in result.proposals} == {"G7:L7"}
    hidden = root.findall(".//{*}col[@hidden='1']")
    assert [(c.get("min"), c.get("max")) for c in hidden] == (
        [("11", "11")] if name == "Hide" else []
    )
    points = _points(result)
    expected = {c + r for c in "GHIJKL" for r in "89"}
    if name == "Table":
        expected.remove("J8")
    assert set(points) == expected
    for addr, point in points.items():
        assert point.position.cached_value == values[addr]
        assert point.period_key == values[addr[0] + "7"]
        assert point.header.location.addr == addr[0] + "7"
        assert point.slot == "GHIJKL".index(addr[0]) % 3
        assert point.position.location.col_hidden == (name == "Hide" and addr[0] == "K")
    assert points["K8"].label.location.addr == ("J8" if name == "Table" else "F8")
    assert points["K8"].label.cached_value == ("Отгрузка" if name == "Table" else "Оплата")
    merges = {el.get("ref") for el in root.findall(".//{*}mergeCell")}
    for addr, source in [("H8", "E5"), ("K8", "J5")]:
        p = points[addr]
        assert p.position.cached_value == "21" and p.period_key == "2040"
        if source in values:
            assert p.group.location.addr == source
            assert p.group.cached_value == values[source]
            assert p.group.location.merge in merges
        else:
            assert p.group.location.addr == addr[0] + "5"
            assert p.group.cached_value is None and "missing_group" in p.issues
    assert ("blocked_group" in points["H8"].issues) == (name == "Zero")
    assert not points["K8"].issues or name == "Missing"


@pytest.mark.parametrize("name", ["Shown", "Edge", "Cross", "First"])
def test_reset_survives_hidden_column_and_cross_merge(data, name):
    search, xml, _ = data
    points = _points(search(name))
    assert len(points) == 12
    assert [points[c + "9"].slot for c in "EFGHIJ"] == [0, 1, 2] * 2
    assert points["I9"].period_key == xml[name][1]["I7"] == "2040"
    assert points["I9"].axis_start.addr == "H7"
    if name == "Cross":
        manual = search(name, manual=dict(periods="E7:J7", labels="D9", group_line=8))
        assert [p.slot for p in manual] == [0, 1, 2] * 2
    if name == "First":
        assert points["E9"].position.location.col_hidden
    if name == "Edge":
        assert points["F9"].position.location.col_hidden


@pytest.mark.parametrize("name", ["Down", "Across"])
def test_transpose_and_width(data, name):
    search, xml, _ = data
    found = search(name)
    assert all(r.transposed for r in found.proposals)
    points = _points(found)
    assert len(points) == 16
    for i in range(8):
        for col in ["AC", "AD"]:
            p = points[f"{col}{7 + i}"]
            assert p.slot == i % 4
            assert p.period_key == xml[name][1][f"AA{7 + i}"]
            assert p.axis_start.addr == ("AA7" if i < 4 else "AA11")
            assert p.position.location.row_hidden == (i == 0)
    if name == "Across":
        manual = search(
            name, manual=dict(periods="AA7:AA14", labels="AC6", transposed=True, group_line=28)
        )
        assert [p.slot for p in manual] == list(range(4)) * 2


def test_serial_is_not_a_year(data):
    search, xml, epoch = data
    assert xml["Dates"][1]["F7"] == "2040"
    point = _points(search("Dates"))["F9"]
    origin = date(1904, 1, 1) if epoch else date(1899, 12, 30)
    assert point.header.kind == "date"
    assert point.period_key == (origin + timedelta(days=2040)).isoformat()
    assert _points(search("Shown"))["F9"].period_key == "2040"
    unknown = search("Dates", system=None)
    assert "unknown_date_system" in unknown.issues
    assert _points(unknown)["F9"].period_key is None


def test_unknown_read_and_local_tables(data):
    search, _, _ = data
    result = search("Hide", omit="K7", ranges=("A1:AP6", "A7:J7", "L7:AP7", "A8:AP24"))
    assert result.unread == ("K7",) and "incomplete_window" in result.issues
    points = _points(result)
    assert points["K8"].period_key is None and "unread_period" in points["K8"].issues
    assert points["H8"].slot == 1
    assert _points(search("Hide"))["K8"].period_key == "2040"
    separate = _points(search("Separate"))
    assert separate["H8"].label.cached_value == "Payments"
    assert separate["Q8"].label.cached_value == "Shipments"
    assert separate["H8"].slot == separate["Q8"].slot == 1


def test_no_restart_on_one_matching_key(data):
    search, _, _ = data
    points = _points(search("Partial"))
    assert points["I9"].period_key == "2042"
    assert points["I9"].slot == 4


def test_equal_numbers_need_their_own_sources(data):
    search, xml, _ = data
    actual = _points(search("Same"))
    left, right = actual["H8"], actual["K8"]
    assert (
        left.period_key == right.period_key and left.group.cached_value == right.group.cached_value
    )
    assert left.position.cached_value == right.position.cached_value

    def matches(point):
        col = point.position.location.addr[0]
        return (
            point.header.location.addr == col + "7"
            and point.group.location.addr == ("E5" if col == "H" else "J5")
            and point.period_key == xml["Same"][1][col + "7"]
        )

    assert matches(left) and matches(right)
    assert not matches(replace(left, group=right.group))
    assert not matches(replace(right, header=left.header))


def test_window_limits_and_missing_edge(data):
    search, _, _ = data
    result = search("Hide", omit="G7", ranges=("A1:AP6", "A7:F7", "H7:AP7", "A8:AP24"))
    assert result.unread == ("G7",)
    points = _points(result)
    assert points["G8"].slot is points["G8"].period_key is None
    assert points["H8"].slot != 0
    assert points["K8"].slot == 1
    assert search("Pay", window="A1:XFD1048576").issues == ("window_too_large",)
    assert "no_supported_ruler" in search("Pay", window="A1:AP6").issues
    clipped = search("Pay", window="H7:L9")
    assert not clipped.proposals and "missing_series_label" in clipped.issues
    assert "ruler_at_window_edge" in search("Pay", window="A1:K15").issues
    unanchored = search("Pay", omit="J5", ranges=("A1:AP4", "A5:I5", "K5:AP5", "A6:AP24"))
    assert unanchored.unread == ("J5",)
    points = _points(unanchored)
    assert points["H8"].group.cached_value == "USD"
    assert points["K8"].group.location.addr == "J5"
    assert "unread_group" in points["K8"].issues
