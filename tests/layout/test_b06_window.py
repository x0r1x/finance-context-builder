"""Autonomous physical proposals, before owner selection."""

from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook
from xlsxwriter.utility import xl_cell_to_rowcol

from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.block_roles import scan_block_roles
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.models import Layout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _write(path):
    with Workbook(path) as book:
        for name in ("Plain", "Quote", "Rate", "VAT"):
            sheet = book.add_worksheet(name)
            sheet.write("H4", "EUR")
            if name in {"Quote", "Rate"}:
                sheet.write("I4", 1.25)
            if name == "Quote":
                sheet.write("G4", "Курс")
            sheet.write_row("H7", ["Item", 2039, 2040, 2041])
            for row, label in enumerate(("Стоимость без НДС", "Expenses excluding VAT"), 8):
                sheet.write_row(f"H{row}", [label if name == "VAT" else "Fuel", 21, 21, 21])
        for name in ("Overlap", "Local"):
            sheet = book.add_worksheet(name)
            sheet.merge_range("D1:H1", "Freight, USD")
            if name == "Overlap":
                sheet.write_row("G2", ["Category", 2038, 2039, 2040])
                sheet.write_row("G3", ["Revenue", 21, 21, 21])
                sheet.write_row("G4", ["Tax", 21, 21, 21])
            sheet.write_row("D6", ["Item", 2035, 2036, 2037, 2038, 2039])
            sheet.write_row("D7", ["Expenses", 21, 21, 21, 21, 21])
            sheet.write_row("D8", ["Costs", 21, 21, 21, 21, 21])

        sheet = book.add_worksheet("Stub")
        sheet.write_row("J12", ["Item", "Description", 2038, 2039, 2040, 2041])
        sheet.write_row("J13", ["EUR", "Доставка", 21, 21, 21, 21])
        for row in range(14, 18):
            sheet.write_row(f"K{row}", ["Costs", 21, 21, 21, 21])

        sheet = book.add_worksheet("Units")
        sheet.write_row("J9", ["Item", "Unit", 2038, 2039, 2040])
        sheet.merge_range("K10:K11", "EUR")
        for row, label in enumerate(("Fuel", "Transport", "Wages"), 10):
            sheet.write(f"J{row}", label)
            sheet.write_row(f"L{row}", [21, 21, 21])

        for name, headers in (
            ("Fields", ["№", "Код", "Сноска"]),
            ("FieldsEN", ["No.", "Code", "Footnote"]),
        ):
            sheet = book.add_worksheet(name)
            sheet.write_row("D4", ["Year", *headers, "Costs"])
            for row in range(5, 9):
                sheet.write_row(f"D{row}", [2030 + row, 21, 21, 21, 21])

        for name in (
            "Pay",
            "Hidden",
            "Split",
            "Swap",
            "Equal",
            "Gap",
            "Zero",
            "Vertical",
            "Edge",
            "Right",
            "Independent",
        ):
            sheet = book.add_worksheet(name)
            vertical = name == "Vertical"
            left = "EUR" if name == "Swap" else "USD"
            right = "USD" if name in {"Swap", "Equal"} else "EUR"
            sheet.merge_range("E5:E9" if vertical else "E5:I5", left)
            if name == "Right":
                right = "CHF"
            if name != "Gap":
                sheet.merge_range("E10:E12" if vertical else "J5:L5", right)
            if name == "Zero":
                sheet.write("H6", 0)
            if name == "Edge":
                sheet.set_column("L:L", None, None, {"hidden": True})
            if name == "Independent":
                sheet.write_row("F7", ["Item", 2039, 2040, 2041, "Item", 2040, 2041])
                sheet.write_row("F8", ["Payments", 15, 21, 27, "Shipping", 21, 39])
                sheet.write_row("F9", ["Duty", 8, 9, 10, "Fuel", 12, 13])
                continue
            if name == "Hidden":
                sheet.set_column("K:K", None, None, {"hidden": True})
            if vertical:
                sheet.set_row(10, None, None, {"hidden": True})
            write = sheet.write_column if vertical else sheet.write_row
            write("G6" if vertical else "F7", ["Item", 2039, 2040, 2041, 2039, 2040, 2041])
            write(
                "H6" if vertical else "F8",
                ["Payments", 15, 21, 27, "Shipping" if name == "Split" else 12, 21, 39],
            )
            write(
                "I6" if vertical else "F9",
                ["Duty", 8, 9, 10, "Fuel" if name == "Split" else 11, 12, 13],
            )

        sheet = book.add_worksheet("FieldsAbove")
        sheet.merge_range("B2:G2", "CHF")
        sheet.merge_range("H2:K2", "EUR")
        sheet.set_column("K:K", None, None, {"hidden": True})
        sheet.write_row("C4", ["Description", *([2051, 2052, 2053, 2054] * 2)])
        sheet.write_row("C5", ["Costs", *([37] * 8)])
        sheet.write_row("C6", ["Duty", *([37] * 8)])


@pytest.fixture(scope="module", params=[False, True])
def window(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("physical")
    path = root / "window.xlsx"
    _write(path)
    with ZipFile(path) as book:
        sheets = ElementTree.fromstring(book.read("xl/workbook.xml")).findall(".//{*}sheet")
        hidden = next(s for s in sheets if s.get("name") == "Hidden")
        xml = ElementTree.fromstring(book.read(f"xl/worksheets/sheet{hidden.get('sheetId')}.xml"))
        assert xml.find(".//{*}col[@min='11']").get("hidden") == "1"
        strings = [
            "".join(s.itertext()) for s in ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
        ]
        values = {}
        for cell in xml.findall(".//{*}c"):
            value = cell.findtext("{*}v")
            values[cell.get("r")] = strings[int(value)] if cell.get("t") == "s" else value
        assert (values["H7"], values["K7"], values["H8"], values["K8"]) == (
            "2040",
            "2040",
            "21",
            "21",
        )
        assert (values["E5"], values["J5"]) == ("USD", "EUR")
        assert {e.get("ref") for e in xml.findall(".//{*}mergeCell")} == {"E5:I5", "J5:L5"}
    return _reader(path, root, request.param)


def _reader(path, root, mode):
    settings = Settings(parse_streaming=mode, graph_stream=mode, json_stream=mode, _env_file=None)
    meta = parse_workbook(path, root, settings=settings)
    compile_workbook(root, settings=settings)
    cells = None if mode else read_parquet(root / "ir/cells.parquet")
    live = layout_workbook(root, settings=settings, cells=cells)
    saved = Layout.model_validate_json((root / "layout/layout.json").read_bytes())

    def scan(name, bounds="A1:O18", ranges=None):
        i = next(i for i, s in enumerate(meta.sheets) if s.name == name)
        full = (
            _read_layout_sheet(root, name, meta.model_dump())
            if cells is None
            else [c for c in cells if c["sheet"] == name]
        )
        selected = []
        for ref in ranges or [bounds]:
            top, left = xl_cell_to_rowcol(ref.split(":")[0])
            bottom, right = xl_cell_to_rowcol(ref.split(":")[-1])
            selected.extend(
                c for c in full if top <= c["row"] - 1 <= bottom and left <= c["col"] - 1 <= right
            )

        def report(layout, data):
            index = PhysicalCellIndex(
                layout.sheets[i],
                meta.sheets[i],
                data,
                read_ranges=ranges or [bounds],
                row_bounds=PhysicalCellIndex.row_bounds(name, full),
            )
            return scan_block_roles(index, bounds)

        result = report(live, selected)
        assert result == report(saved, reversed(selected))
        return result

    return scan


def _sources(report, addr):
    (candidate,) = report.at(addr).candidates
    return [(e.position.location.addr, e.position.cached_value) for e in candidate.declarations]


def test_quote_context(window):
    assert _sources(window("Plain"), "I8") == [("H4", "EUR")]
    for name in ("Quote", "Rate"):
        assert not _sources(window(name), "I8")
        assert window(name).at("H4").role == "quote"


def test_overlapping_rulers(window):
    assert _sources(window("Local"), "F7") == [("D1", "Freight, USD")]
    (claim,) = window("Overlap").at("F7").candidates
    assert not claim.declarations and [p.location.addr for p in claim.labels] == ["D7"]


def test_unread_alternative(window):
    assert window("Stub").at("L13").role == "amount"
    partial = window("Stub", "I12:O17", ["I12:O12", "K13:O17"])
    assert "unread_label_path" in partial.at("L13").reasons
    assert partial.at("L13").role != "amount"


def test_excluded_tax_is_not_a_negated_declaration(window):
    for addr in ("I8", "I9"):
        assert window("VAT").at(addr).role == "amount"


def test_merged_unit_extent(window):
    report = window("Units")
    assert _sources(report, "L10") == _sources(report, "L11") == [("K10", "EUR")]
    assert not _sources(report, "L12")


def test_vertical_fields(window):
    for name in ("Fields", "FieldsEN"):
        report = window(name)
        assert [report.at(f"{col}6").role for col in "EFGH"] == ["code", "code", "note", "amount"]
        assert all(not report.at(f"{col}6").expected for col in "EFG")


@pytest.mark.parametrize("name", ["Pay", "Hidden", "Edge", "Vertical"])
def test_physical_proposals(window, name):
    report = window(name)
    vertical = name == "Vertical"
    addresses = [
        f"{col}{row}"
        for row in (range(7, 13) if vertical else (8, 9))
        for col in ("HI" if vertical else "GHIJKL")
    ]
    assert [p.position.location.addr for p in report.expected_slots] == addresses
    for addr in addresses:
        assert report.at(addr).role == "amount"
        assert len(report.at(addr).candidates) == 1
    for addr, header, anchor, currency in [
        ("H8", "G8" if vertical else "H7", "E5", "USD"),
        (
            "H11" if vertical else "K8",
            "G11" if vertical else "K7",
            "E10" if vertical else "J5",
            "EUR",
        ),
    ]:
        (claim,) = report.at(addr).candidates
        assert claim.source.axis.header.addr == header
        assert [(p.location.addr, p.cached_value) for p in report.at(addr).headers] == [
            (header, "2040")
        ]
        assert claim.source.axis.period_key == "2040"
        assert _sources(report, addr) == [(anchor, currency)]
        assert report.at(addr).position.cached_value == "21"


def test_local_series_and_evidence_paths(window):
    split = window("Split")
    assert split.at("K8").candidates[0].labels[-1].location.addr == "J8"
    assert split.at("J8").role == "label"
    for name, left, right in [
        ("Swap", "EUR", "USD"),
        ("Equal", "USD", "USD"),
        ("Right", "USD", "CHF"),
    ]:
        report = window(name)
        assert _sources(report, "H8") == [("E5", left)]
        assert _sources(report, "K8") == [("J5", right)]
    gap = window("Gap")
    assert not _sources(gap, "K8")
    assert [
        e.position.location.addr
        for e in gap.at("K8").candidates[0].evidence
        if e.limitation == "missing_group_caption"
    ] == ["J5"]
    assert _sources(gap, "H8") == [("E5", "USD")]
    zero = window("Zero")
    assert not _sources(zero, "H8")
    assert _sources(zero, "K8") == [("J5", "EUR")]
    partial = window("Pay", ranges=["A1:O4", "A5:I5", "A6:O18"])
    assert not _sources(partial, "K8") and "unread_path" in partial.at("K8").reasons


def test_independent_table(window):
    report = window("Independent")
    assert report.at("K8").candidates[0].labels[-1].location.addr == "J8"
    assert _sources(report, "K8") == [("J5", "EUR")]
    assert report.at("H8").candidates[0].labels[-1].location.addr == "F8"


def test_partial_quote(window):
    partial = window("Rate", ranges=["A1:O3", "A4:H4", "J4:O4", "A5:O18"])
    assert not _sources(partial, "I8")
    assert "unread_path" in partial.at("I8").reasons


def test_parameter_fields_above_physical_years(window):
    report = window("FieldsAbove")
    assert len(report.expected_slots) == 16
    assert not report.at("F4").expected and report.at("F4").role == "header"
    for addr, currency in [("F5", "CHF"), ("J5", "EUR"), ("K6", "EUR")]:
        point = report.at(addr)
        assert point.role == "amount"
        assert _sources(report, addr) == [("B2" if currency == "CHF" else "H2", currency)]
        assert point.headers[0].location.addr == addr[0] + "4"


def test_unread_hidden_header_retains_a_gap_not_a_year(window):
    report = window("Hidden", ranges=["A1:O6", "A7:J7", "L7:O7", "A8:O18"])
    assert not report.complete and len(report.expected_slots) == 12
    assert report.at("H8").role == "amount"
    for addr in ("K8", "K9"):
        cell = report.at(addr)
        assert cell.role == "unknown" and "unread_header" in cell.reasons
        (claim,) = cell.candidates
        assert claim.source.axis.period_key is None and not claim.declarations
