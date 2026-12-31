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


def _book(path):
    with Workbook(path) as book:
        book.set_properties({"created": datetime(2026, 4, 1)})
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
