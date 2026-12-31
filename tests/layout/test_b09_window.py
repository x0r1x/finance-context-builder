"""Physical-window checks. Only the test oracle knows the expected table addresses."""

from datetime import datetime
from functools import cache
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook
from xlsxwriter.utility import xl_cell_to_rowcol

from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.measure_evidence import MeasureArea, MeasureWindow, Scope
from finance_context.layout.measure_evidence_units import caption, exclusion
from finance_context.layout.models import Layout, SheetLayout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _independent_tables(book):
    for name in ("Remote", "Local", "Alone", "Shift", "Bare", "Broken"):
        sheet = book.add_worksheet(name)
        if name != "Alone":
            sheet.merge_range("B2:E2", "Currency: USD")
            sheet.write_row("B4", ["Item", 2039, 2040, 2041])
            sheet.write_row("B5", ["Freight", 18, 21, 22])
            sheet.write_row("B6", ["Fees", 10, 11, 12])
        if name == "Shift":
            sheet.write("N3", "Units: CAD")
            sheet.write_row("N5", ["Expense", 2047, 2048, 2049, 2050])
            sheet.write_row("N6", ["Travel", 21, 21, 21, 21])
            sheet.write_row("N7", ["Tax", 10, 11, 12, 13])
        else:
            if name in {"Bare", "Broken"}:
                sheet.write("H9", "EUR")
                if name == "Broken":
                    sheet.write("H10", "Конец отчёта")
            elif name != "Remote":
                sheet.write("H9", "Валюта: EUR")
            sheet.write_row("H11", ["Статья", 2039, 2040, 2041])
            sheet.write_row("H12", ["Платежи", 18, 21, 22])
            sheet.write_row("H13", ["Доставка", 10, 11, 12])


def _merged_context(book):
    for name in ("Rate", "Direct", "Obstacle", "Barrier", "Operand"):
        sheet = book.add_worksheet(name)
        if name == "Rate":
            sheet.merge_range("E4:G4", "FX quote")
        if name in ("Rate", "Operand"):
            sheet.merge_range("K4:L4", 1.17)
        sheet.merge_range("H4:J4", "CHF")
        if name in ("Obstacle", "Barrier"):
            sheet.merge_range("I6:J6", "Другой расчёт" if name == "Obstacle" else 0)
        sheet.write_row("G7", ["Item", 2039, 2040, 2041, 2042, 2043])
        sheet.write_row("G8", ["Freight", 18, 21, 22, 10, 11])
        sheet.write_row("G9", ["Fees", 10, 11, 12, 15, 16])

    for name in ("Reverse", "Control"):
        sheet = book.add_worksheet(name)
        if name == "Reverse":
            sheet.merge_range("M9:O9", 0.91)
            sheet.merge_range("T9:U9", "Курс на дату расчёта")
        sheet.merge_range("P9:S9", "CAD")
        sheet.write_row("O12", ["Затраты", *range(2046, 2052)])
        sheet.write_row("O13", ["Объём закупки", 14, 21, 22, 23, 24, 25])
        sheet.write_row("O14", ["Доставка", 1, 2, 3, 4, 5, 6])

    for name, middle in [
        ("Between", "Примечание, EUR"), ("Excluded", "Not applicable, EUR"),
        ("Choice", "USD или GBP, EUR"), ("EnglishChoice", "USD or GBP, EUR"),
    ]:
        sheet = book.add_worksheet(name)
        sheet.write_row("R8", ["USD", middle, "CHF"])
        sheet.write_row("Q10", ["Item", 2040, 2041, 2042])
        sheet.write_row("Q11", ["Revenue", 21, 21, 21])
        sheet.write_row("Q12", ["Tax", 3, 4, 5])


def _book(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2026, 4, 1)})
        _independent_tables(book)
        _merged_context(book)
        for name in ("Pay", "Hidden", "Swap", "Same", "Missing", "Changed", "Separate",
                     "Zero", "Quote", "Declare", "Blank"):
            sh = book.add_worksheet(name)
            if name in {"Quote", "Declare"}:
                if name == "Quote":
                    sh.write("G4", "Курс валюты")
                    sh.write("K4", 1.15)
                sh.merge_range("H4:J4", "CHF")
            else:
                sh.merge_range("E5:I5", "EUR" if name == "Swap" else "USD")
                if name != "Missing":
                    right = {"Changed": "GBP", "Swap": "USD", "Same": "USD"}.get(name, "EUR")
                    sh.merge_range("J5:L5", right)
            if name == "Hidden":
                sh.set_column("K:K", None, None, {"hidden": True})
            if name in ("Zero", "Blank"):
                sh.merge_range("H6:I6", 0 if name == "Zero" else "")
            sh.write_row("F7", ["Статья", 2039, 2040, 2041, 2039, 2040, 2041])
            sh.write_row("F8", ["Оплаты", 15, 21, 27, 12, 21, 39])
            sh.write_row("F9", ["Доставка", 8, 9, 10, 11, 12, 13])
            if name == "Separate":
                sh.write("J8", "Отгрузки")
        for name, role in [("Note", "Примечание"), ("Footnote", "Footnote"),
                           ("Negative", "Not applicable"), ("Actual", "Currency"),
                           ("Above", None)]:
            sh = book.add_worksheet(name)
            sh.write("R6", "Units: CAD")
            if name == "Above":
                sh.write("S7", "Примечание")
            sh.write_row("R8", [role, "Currency: EUR"])
            sh.write_row("R10", ["Expenses", "Details", 2042, 2043, 2044, 2045])
            sh.write_row("R11", ["Fees", "Base", 21, 21, 21, 21])
            sh.write_row("R12", ["Rent", "Base", 11, 21, 11, 21])
        for name in ("Across", "Down", "DownZero"):
            sh = book.add_worksheet(name)
            if name == "Across":
                sh.write("S8", "Примечание, USD")
                sh.merge_range("T8:W8", "Travel, GBP")
                sh.merge_range("X8:AA8", "Meals, CAD")
                sh.write_row("S10", ["Item", *list(range(2042, 2046)) * 2])
                sh.write_row("S11", ["Expenses", *[21] * 8])
                sh.write_row("S12", ["Refunds", *[13] * 8])
            else:
                sh.merge_range("R11:R14", "Travel, GBP")
                sh.merge_range("R15:R18", "Meals, CAD")
                if name == "DownZero":
                    sh.write("S12", 0)
                sh.write_row("T10", ["Year", "Expenses", "Refunds"])
                for n in range(8):
                    sh.write_row(f"T{11+n}", [2042 + n % 4, 21, 13])


def _xml_values(path):
    with ZipFile(path) as z:
        strings = ["".join(x.itertext()) for x in ET.fromstring(z.read("xl/sharedStrings.xml"))]
        sheets = ET.fromstring(z.read("xl/workbook.xml")).find("{*}sheets")
        for number, sheet in enumerate(sheets, 1):
            doc = ET.fromstring(z.read(f"xl/worksheets/sheet{number}.xml"))
            values = {}
            for c in doc.iterfind(".//{*}c"):
                value = c.findtext("{*}v")
                values[c.get("r")] = strings[int(value)] if c.get("t") == "s" else value
            yield sheet.get("name"), values


@pytest.fixture(scope="module", params=[False, True])
def windows(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("window")
    path = dest / "scope.xlsx"
    _book(path)
    xml = dict(_xml_values(path))
    stream = request.param
    cfg = Settings(_env_file=None, parse_streaming=stream, graph_stream=stream,
                   layout_columnar_facts=stream, json_stream=stream)
    meta = parse_workbook(path, dest, settings=cfg)
    compile_workbook(dest, settings=cfg)
    records = None if stream else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, settings=cfg, cells=records)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())
    sheets = {a.name: (a, b, info) for a, b, info in
              zip(layout.sheets, saved.sheets, meta.sheets, strict=True)}

    @cache
    def load(name):
        if stream:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in records if c["sheet"] == name]

    def read(name, *ranges, ownerless=False):
        original, stored, info = sheets[name]
        full = load(name)
        ranges = ranges or ("A1:AC20",)
        cropped = []
        for ref in ranges:
            first, _, last = ref.partition(":")
            r, c = xl_cell_to_rowcol(first)
            y, x = xl_cell_to_rowcol(last or first)
            cropped.extend(p for p in full if r < p["row"] <= y+1 and c < p["col"] <= x+1)
        for layout, cells in ((original, cropped), (stored, reversed(cropped))):
            if ownerless:
                layout = SheetLayout(name=name, blocks=[])
            idx = PhysicalCellIndex(layout, info, cells, read_ranges=ranges,
                                    row_bounds=PhysicalCellIndex.row_bounds(name, full))
            window = MeasureWindow(idx, name, "C2:AC20")
            for addr, pos in window.positions.items():
                if pos.kind != "unread":
                    assert pos.cached_value == xml[name].get(addr)
            yield idx, window

    return read


def _sources(item):
    return [(s.location.addr, s.text) for s in item.unit.sources]


@pytest.mark.parametrize("name,left,right", [
    ("Pay", "USD", "EUR"), ("Swap", "EUR", "USD"), ("Same", "USD", "USD"),
    ("Changed", "USD", "GBP"), ("Blank", "USD", "EUR"), ("Missing", "USD", None),
    ("Zero", None, "EUR"), ("Separate", "USD", None),
])
def test_local_paths(windows, name, left, right):
    for idx, window in windows(name):
        area, = window.areas
        assert area.scope.values == "G8:L9"
        manual = MeasureArea(idx, Scope(name, "G8:L9", "E4:L7"))
        for addr, code, source in [("H8", left, "E5"), ("K8", right, "J5")]:
            item, = window.at(addr)
            ref, = manual.at(addr)
            assert item.cached_value == "21"
            assert item.sources == ref.sources and item.limits == ref.limits
            assert window.positions[addr[0]+"7"].cached_value == "2040"
            if code:
                assert _sources(item) == [(source, code)]
                assert item.unit.value.numerator.code == code
            else:
                assert item.unit.status == "unknown" and not item.unit.sources
        if name == "Missing":
            assert ("K5", "missing_group_caption") in {
                (g.location.addr, g.reason) for g in item.limits
            }
        if name == "Zero":
            assert _sources(window.at("G8")[0]) == [("E5", "USD")]
            assert window.at("I8")[0].unit.status == "unknown"
            assert ("H6", "header_path_zero") in {
                (g.location.addr, g.reason) for g in window.at("H8")[0].limits
            }
        if name == "Separate":
            assert any(g.location.addr == "J8" for g in item.limits)
            assert _sources(window.at("K9")[0]) == [("J5", "EUR")]


def test_merged_quote_cannot_gain_trust_when_the_rate_disappears(windows):
    for ranges in [(), ("C2:AC3", "C4:J4", "L4:AC4", "C5:AC20")]:
        for _, window in windows("Quote", *ranges):
            item, = window.at("H8")
            assert item.unit.status == "unknown"
            assert ("H4", "quote") in {(s.location.addr, s.role) for s in item.sources}
            if ranges:
                assert any(g.location.addr == "K4" for g in item.limits)
    for _, window in windows("Declare"):
        assert _sources(window.at("H8")[0]) == [("H4", "CHF")]


def test_hidden_and_unread_are_different(windows):
    for _, w in windows("Hidden"):
        items = [w.at(f"{c}{r}")[0] for c in "GHIJKL" for r in (8, 9)]
        assert len({i.location for i in items}) == 12
        assert {i.location.addr for i in items if i.location.col_hidden} == {"K8", "K9"}
        assert w.positions["H7"].cached_value == "2040"
        for item in items:
            assert item.header.addr == item.location.addr[0] + "7"
            assert item.header_text == w.positions[item.header.addr].cached_value
        assert _sources(w.at("H8")[0]) == [("E5", "USD")]
        for i in w.at("K8"):
            assert any(s.location.addr == "J5" for s in i.sources)
            if i.label is None:
                assert i.unit.status == "unknown"
                assert any(g.reason == "missing_owner" for g in i.limits)
    for _, w in windows("Pay", "C2:AC4", "C6:AC20"):
        assert w.limits and w.at("H8")[0].unit.status == "unknown"
    for _, w in windows("Pay", "C8:AC20"):
        assert not w.areas and w.limits[-1].reason == "no_annual_band"
        assert w.positions["K8"].cached_value == "21"


def test_ownerless_caption_remains_evidence(windows):
    for _, w in windows("Pay", ownerless=True):
        item, = w.at("K8")
        assert item.label is None and item.unit.status == "unknown"
        assert item.unit.value is None and item.storage_scale.value is None
        assert any(s.location.addr == "J5" and s.location.merge == "J5:L5"
                   and s.text == "EUR" for s in item.sources)
        assert any(g.reason == "missing_owner" for g in item.limits)


@pytest.mark.parametrize("name,role", [
    ("Note", "note"), ("Footnote", "note"), ("Negative", "negation"), ("Above", "note"),
])
def test_note_does_not_override_a_local_declaration(windows, name, role):
    for _, w in windows(name):
        item, = w.at("U11")
        assert _sources(item) == [("R6", "Units: CAD")]
        assert ("S8", role) in {(s.location.addr, s.role) for s in item.sources}
    for _, w in windows("Actual"):
        item, = w.at("U11")
        assert item.unit.status == "conflict"
        assert {s.location.addr for s in item.unit.sources} == {"S8", "R6"}


def test_shifted_and_transposed(windows):
    for name, addr, anchor in [
        ("Across", "U11", "T8"), ("Across", "Y11", "X8"),
        ("Down", "U12", "R11"), ("Down", "U16", "R15"),
        ("DownZero", "U12", "R11"), ("DownZero", "U16", "R15"),
    ]:
        for _, w in windows(name):
            item, = w.at(addr)
            assert item.cached_value == "21"
            assert any(s.location.addr == anchor and s.role == "group" for s in item.sources)
            if name == "DownZero" and addr == "U12":
                assert any(g.location.addr == "S12" for g in item.limits)
                assert item.unit.status == "unknown"
            elif item.label:
                assert item.unit.sources[0].location.addr == anchor
            else:
                assert item.unit.status == "unknown"
                assert any(g.reason == "missing_owner" for g in item.limits)
            if name == "Across":
                assert any(s.location.addr == "S8" and s.role == "note" for s in item.sources)
                assert item.unit.status == "confirmed"
            else:
                assert item.scope.transposed and item.header_text == "2043"


@pytest.mark.parametrize("text,role", [
    ("По сноске, CHF", "note"), ("Footnote 4, EUR", "note"),
    ("USD/EUR, CHF", "quote"), ("Курс руб./USD, EUR", "quote"),
    ("Вместо отчётной валюты, GBP", "negation"), ("Instead of euros, CAD", "negation"),
])
def test_disqualified_titles(text, role):
    assert exclusion(text) == role
    assert caption(text)[0] is None


def _evidence(item):
    return (item.location, item.cached_value, item.block_id, item.label,
            item.axis, item.header, item.header_text, item.unit, item.limits)


@pytest.mark.parametrize("name,expected", [
    ("Remote", []), ("Local", [("H9", "Валюта: EUR")]), ("Alone", [("H9", "Валюта: EUR")]),
    ("Shift", [("N3", "Units: CAD")]), ("Bare", [("H9", "EUR")]), ("Broken", []),
])
def test_widening_is_not_permission_to_share_a_caption(windows, name, expected):
    if name == "Shift":
        addr, label, year, local, body, head = "P6", "N6", "2048", "N2:R8", "O6:R7", "N3:R5"
    else:
        addr, label, year, local, body, head = "J12", "H12", "2040", "H8:L15", "I12:K13", "H9:K11"
    for ranges in [(), ("A1:AC1", "A2", "C2:AC2", "A3:AC20"), ()]:
        for idx, _ in windows(name, *ranges):
            wide = MeasureWindow(idx, name, "A1:AC20")
            short = MeasureWindow(idx, name, local)
            manual = MeasureArea(idx, Scope(name, body, head))
            actual, = wide.at(addr)
            assert _evidence(actual) == _evidence(short.at(addr)[0])
            assert _evidence(actual) == _evidence(manual.at(addr)[0])
            assert actual.label.addr == label and actual.header_text == year
            assert actual.cached_value == "21" and _sources(actual) == expected
            assert actual.unit.status == ("confirmed" if expected else "unknown")
            assert not any(s.location.addr == "B2" for s in actual.sources)
            if name != "Alone" and not ranges:
                supplied = MeasureArea(idx, Scope(name, body, "A1:" + head.split(":")[1]))
                assert _evidence(actual) == _evidence(supplied.at(addr)[0])
                assert _sources(wide.at("D5")[0]) == [("B2", "Currency: USD")]


@pytest.mark.parametrize("name,addr,anchor,operand,edge,year", [
    ("Rate", "I8", "H4", "K4", ("C2:AC3", "C4:J4", "L4:AC4", "C5:AC20"), "2040"),
    ("Reverse", "Q13", "P9", "M9", ("C2:AC8", "C9:L9", "N9:AC9", "C10:AC20"), "2047"),
])
def test_both_edges_of_a_merged_quote(windows, name, addr, anchor, operand, edge, year):
    for ranges in [(), edge, ()]:
        for idx, window in windows(name, *ranges):
            item, = window.at(addr)
            assert item.header_text == year and item.cached_value == "21"
            assert item.unit.status == "unknown"
            assert (anchor, "quote") in {(s.location.addr, s.role) for s in item.sources}
            if ranges:
                assert idx.at(operand).kind == "unread"
                limits = {(g.location.addr, g.reason) for g in item.limits}
                assert (operand, "quote_unread") in limits
            else:
                assert not item.limits
            if name == "Rate":
                manual = MeasureArea(idx, Scope(name, "H8:L9", "E4:L7"))
                assert _evidence(item) == _evidence(manual.at(addr)[0])
    control, code = ("Direct", "CHF") if name == "Rate" else ("Control", "CAD")
    for _, window in windows(control):
        item, = window.at(addr)
        assert _sources(item) == [(anchor, code)] and not item.limits


def test_coverage_and_obstacles_are_specific_to_the_path(windows):
    for name, reason in [("Obstacle", "header_path_text"), ("Barrier", "header_path_zero")]:
        for _, window in windows(name):
            assert _sources(window.at("H8")[0]) == [("H4", "CHF")]
            for addr in ("I8", "J8"):
                item, = window.at(addr)
                assert item.unit.status == "unknown"
                assert ("I6", reason) in {(g.location.addr, g.reason) for g in item.limits}
    for _, window in windows("Operand", "C2:AC3", "C4:J4", "L4:AC4", "C5:AC20"):
        item, = window.at("I8")
        assert item.unit.status == "unknown"
        assert any(g.location.addr == "K4" for g in item.limits)
    for _, window in windows("Pay", "C2:AC4", "C5:I5", "K5:AC5", "C6:AC20"):
        assert _sources(window.at("H8")[0]) == [("E5", "USD")]
        item, = window.at("K8")
        assert item.unit.status == "unknown" and item.header_text == "2040"
        assert any(g.location.addr == "J5" for g in item.limits)


@pytest.mark.parametrize("name", ["Between", "Excluded", "Choice", "EnglishChoice"])
def test_rejected_middle_title_is_not_a_row_wide_qualifier(windows, name):
    for _, window in windows(name):
        assert _sources(window.at("R11")[0]) == [("R8", "USD")]
        assert _sources(window.at("T11")[0]) == [("T8", "CHF")]
        assert window.at("S11")[0].unit.status == "unknown"
