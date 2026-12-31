"""Window-wide proposals and local evidence under incomplete reads."""

import pytest
from tests.layout.test_b06_window import _reader, _sources
from xlsxwriter import Workbook


def _write(path):
    with Workbook(path) as book:
        for name, corner in (("Visible", None), ("Hidden", None), ("Other", "Статья расходов")):
            sheet = book.add_worksheet(name)
            sheet.merge_range("D5:H5", "USD")
            sheet.merge_range("I5:K5", "EUR")
            if name != "Visible":
                sheet.set_column("K:K", None, None, {"hidden": True})
            sheet.write_row("E7", [corner, *([2039, 2040, 2041] * 2)])
            sheet.write_row("M7", ["Item", 2039, 2040, 2041])
            for r in (8, 9):
                sheet.write_row(f"E{r}", ["Оплата", *([21] * 6)])
                sheet.write_row(f"M{r}", ["Freight", 21, 21, 21])

        for name, middle in (("Common", 21), ("Split", "Shipping")):
            sheet = book.add_worksheet(name)
            sheet.write_row("F7", ["Item", *([2039, 2040, 2041] * 2)])
            sheet.write_row("F8", ["Payments", 21, 21, 21, middle, 21, 21])
            sheet.write_row("F9", ["Duty", 21, 21, 21, 21, 21, 21])

        for name, top in (("Single", None), ("Overlap", "B2"), ("Separate", "M2"), ("Short", "D2")):
            sheet = book.add_worksheet(name)
            sheet.write("D1", "USD")
            if top:
                values = [2038] if name == "Short" else [2038, 2039]
                sheet.write_row(top, ["Item", *values])
                sheet.write_row(top.replace("2", "3"), ["Sales", *([21] * len(values))])
            sheet.write_row("D6", ["Item", 2039, 2040, 2041])
            sheet.write_row("D7", ["Freight", 21, 21, 21])
            sheet.write_row("D8", ["Rent", 21, 21, 21])

        for name, additions in (
            ("Plain", {}),
            ("Near", {"I4": 1.26}),
            ("Far", {"K4": 1.26}),
            ("Marker", {"E4": "Курс валюты"}),
            ("Comment", {"F4": "Примечание"}),
            ("Wide", {"L4": 1.26}),
            ("WidePlain", {}),
            ("Neighbor", {"K4": "Item", "L4": 2039, "M4": 2040}),
        ):
            sheet = book.add_worksheet(name)
            if name in {"Wide", "WidePlain"}:
                sheet.merge_range("H4:J4", "EUR")
            else:
                sheet.write("H4", "EUR")
            for addr, value in additions.items():
                sheet.write(addr, value)
            sheet.write_row("H7", ["Item", 2039, 2040, 2041])
            for row, label in enumerate(
                (
                    "Fuel",
                    "Сумма, не облагаемая НДС",
                    "Amount not subject to VAT",
                    "Примечание: не включать",
                    "Footnote",
                    "Расходы не подтверждены",
                ),
                8,
            ):
                sheet.write_row(f"H{row}", [label, 21, 21, 21])

        for name, fields in (
            ("English", ["No.", "Code", "Footnote"]),
            ("Russian", ["Номер", "Код", "Сноска"]),
            ("Lines", ["Line number", "Code", "Footnote 1"]),
        ):
            sheet = book.add_worksheet(name)
            sheet.write_row("D4", ["Year", *fields, "Expenses"])
            for row, year in enumerate([2039, 2040, 2041] * 2, 5):
                sheet.write_row(f"D{row}", [year, 21, 21, 21, 21])

        sheet = book.add_worksheet("LocalFields")
        sheet.write_row("D4", ["Year", "Freight", "Wages", "Tax", "Rent"])
        for row, year in enumerate([2039, 2040, 2041] * 2, 5):
            values = ["№", "Код", "Сноска", "Расходы"] if row == 8 else [21] * 4
            sheet.write_row(f"D{row}", [year, *values])


@pytest.fixture(scope="module", params=[False, True])
def read(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("coverage")
    path = root / "local.xlsx"
    _write(path)
    reader = _reader(path, root, request.param)
    return lambda name, ranges=None, bounds="A1:R16": reader(name, bounds, ranges)


def test_hidden_edge_and_independent_table(read):
    for name in ("Visible", "Hidden", "Other"):
        full = read(name)
        assert full == read(name, ["L1:R16", "A1:K7", "A8:K16"])
        assert len(full.expected_slots) == 18
        for r in (8, 9):
            for col in "FGHIJK":
                cell = full.at(f"{col}{r}")
                assert cell.role == "amount" and cell.position.cached_value == "21"
                (claim,) = cell.candidates
                assert claim.labels[-1].location.addr == f"E{r}"
                assert claim.source.axis.header.addr == f"{col}7"
            assert _sources(full, f"K{r}") == [("I5", "EUR")]
            assert full.at(f"O{r}").candidates[0].labels[-1].location.addr == f"M{r}"
            assert not _sources(full, f"O{r}")


def test_missing_local_label_cannot_confirm_shared_label(read):
    split = read("Split")
    assert split.at("K8").candidates[0].labels[-1].location.addr == "J8"
    partial = read("Split", ["A1:R7", "A8:I8", "K8:R8", "A9:R16"])
    p = partial.at("K8")
    assert p.expected and p.role == "unknown" and "unread_label_path" in p.reasons
    assert not p.candidates[0].labels and not p.candidates[0].declarations
    assert p.candidates[0].source.label.addr == "J8"
    assert p.position.owners[0].label.addr == "F8"
    assert partial.at("H8") == split.at("H8")
    assert partial.at("K9") == split.at("K9")
    assert read("Common").at("K8").candidates[0].labels[-1].location.addr == "F8"
    assert read("Split") == split


def test_preceding_table_touches_only_the_stub(read):
    for name in ("Single", "Separate"):
        assert _sources(read(name), "F7") == [("D1", "USD")]
    for name in ("Overlap", "Short"):
        assert not _sources(read(name), "F7")


def test_caption_extent_and_coverage(read):
    for name in ("Plain", "WidePlain", "Neighbor"):
        assert _sources(read(name), "I8") == [("H4", "EUR")]
    for name in ("Near", "Far", "Marker", "Wide", "Comment"):
        report = read(name)
        assert not _sources(report, "I8")
        assert report.at("H4").role == ("note" if name == "Comment" else "quote")
    for name in ("Far", "Wide"):
        partial = read(name, ["A1:R3", "A4:J4", "A5:R16"])
        assert not _sources(partial, "I8") and "unread_path" in partial.at("I8").reasons


def test_qualifiers_and_notes(read):
    report = read("Plain")
    assert [report.at(f"I{r}").role for r in range(8, 14)] == [
        "amount",
        "amount",
        "amount",
        "note",
        "note",
        "negation",
    ]


def test_repeated_vertical_fields_are_local(read):
    for name in ("English", "Russian", "Lines", "LocalFields"):
        report = read(name)
        assert [report.at(f"{col}9").role for col in "EFGH"] == ["code", "code", "note", "amount"]
        assert all(not report.at(f"{col}9").expected for col in "EFG")
        assert report.at("H9").candidates[0].labels[-1].location.addr == (
            "H8" if name == "LocalFields" else "H4"
        )
        assert report.at("H6").role == "amount"


def test_crop_before_quote_end(read):
    for name in ("Far", "Wide", "Marker"):
        cropped = read(name, bounds="H4:J13")
        assert cropped.complete
        assert "unread_path" in cropped.at("I8").reasons
        assert not _sources(cropped, "I8")
    assert _sources(read("Plain", bounds="H4:J13"), "I8") == [("H4", "EUR")]


def test_missing_edge_preserves_slot_and_certified_neighbor(read):
    full = read("Hidden")
    partial = read("Hidden", ["A1:J16", "L1:R16"])
    right = read("Hidden", ["L1:R16"])
    assert not partial.complete and len(partial.expected_slots) == 18
    for row in (8, 9):
        edge = partial.at(f"K{row}")
        assert edge.expected and edge.role == "unread" and "unread_header" in edge.reasons
        assert edge.candidates[0].source.axis.period_key is None
        assert not edge.candidates[0].declarations
        for col in "NOP":
            addr = f"{col}{row}"
            assert right.at(addr) == partial.at(addr) == full.at(addr)
    assert read("Hidden") == full
