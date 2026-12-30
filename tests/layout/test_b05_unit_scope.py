"""Local scope of physical unit evidence, including partial worksheet reads."""

from collections import defaultdict
from datetime import datetime
from functools import cache
from io import BytesIO
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook

from finance_context.excel.a1 import parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.axes import _axis_candidates
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet

_CAPTION = "  Units: CHF  "
_CACHES = {
    "Absent": None, "Empty": ('=""', "EMPTY_TEXT"), "Zero": ("=1-1", 0),
    "Missing": ("=2+3", ""), "Error": ("=1/0", "#DIV/0!"), "Text": ('="memo"', "memo"),
}


def _book(path):
    data = BytesIO()
    with Workbook(data) as book:
        book.set_properties({"created": datetime(2026, 6, 17)})
        for name, early in (("Early", "Revision A"), ("Сверка", "Сверено"), ("Blank", None)):
            sheet = book.add_worksheet(name)
            sheet.write_row("R10", ["Revised", early, 76])
            sheet.write_row("R12", ["Item", "Unit", "Base", "Plan", "Forecast"])
            for i, label in enumerate(["Rent", "Sales", "Tax", "Freight", "Fuel"]):
                sheet.write_row(12 + i, 17, [label, "CHF", 17 + i, 20, 21])

        for n in (2, 5):
            for name, fields in (
                ("Years", [2040, 2041, 2042]), ("Names", ["Base", "Plan", "Forecast"]),
                ("Поля", ["База", "План", "Прогноз"]),
            ):
                sheet = book.add_worksheet(f"{name}{n}")
                sheet.merge_range("G4:H4", _CAPTION)
                sheet.write_row("F7", ["Item", "Note", "Comment", *fields])
                for i in range(n):
                    sheet.write_row(7 + i, 5, [f"Sales {i}", None, None, 17 + i, 18, 19])

        for name, text in (
            ("Plain", "Units CHF"), ("Denied", "No units: CHF"), ("Pair", "Spot CHF/JPY"),
            ("Cash", "CHF"), ("Across", "  Единица измерения: CAD  "),
            ("Ratio", "Units: CHF/JPY"), ("Hidden", _CAPTION),
        ):
            sheet = book.add_worksheet(name)
            sheet.merge_range("N9:R9" if name == "Across" else "N9:P9", text)
            if name == "Hidden":
                sheet.set_row(8, None, None, {"hidden": True})
            if name == "Cash":
                sheet.write("D9", "Курс CHF/JPY")
                sheet.write("X9", 174.03)
            sheet.write_row("M16", ["Показатель", "Примечание", "Комментарий", "Note",
                                    "База", "План", "Прогноз", "Итоговый"])
            for i, label in enumerate(["Оклад", "Фонд", "Сбор", "Аренда", "Доставка"]):
                sheet.write_row(16 + i, 12, [label, "Сверено", None, None, 38 + i, 41, 42, 43])

        for variant in ("Repeated", "Same", "Span", "Corner"):
            sheet = book.add_worksheet(variant)
            for r, currency in ((3, "USD"), (8, "USD" if variant == "Same" else "EUR")):
                text = "Units: " + currency
                if variant == "Span":
                    sheet.merge_range(f"AA{r}:AD{r}", text)
                elif variant != "Corner":
                    sheet.write(f"AA{r}", text)
                label = currency if variant == "Corner" else "Item"
                sheet.write_row(f"AA{r+1}", [label, 2037, 2038, 2039])
                sheet.write_row(f"AA{r+2}", ["Rent", 17, 18, 19])
                sheet.write_row(f"AA{r+3}", ["Tax", 7, 8, 9])

        sheet = book.add_worksheet("Field")
        for r, field, text in ((4, "Unit", "CHF"), (9, "Note", "Revision A")):
            sheet.write_row(f"Z{r}", ["Item", field, 2037, 2038, 2039])
            sheet.write_row(f"Z{r+1}", ["Rent", text, 17, 18, 19])
            sheet.write_row(f"Z{r+2}", ["Tax", text, 7, 8, 9])

        for case, result in _CACHES.items():
            sheet = book.add_worksheet(case + "Stub")
            sheet.merge_range("G4:H4", _CAPTION)
            sheet.write_row("F7", ["Item", "Note", "Comment", 2040, 2041, 2042])
            sheet.write_row("F8", ["Sales", None, None, 14, 16, 12])
            sheet.write_row("F9", ["Tax", None, None, 7, 8, 9])
            if result:
                sheet.write_formula("G6", result[0], None, result[1])
            for col in ("H", "K"):
                sheet = book.add_worksheet(case + col)
                sheet.merge_range("E5:I5", "USD")
                sheet.merge_range("J5:L5", "EUR")
                sheet.write_row("F7", ["Item", 2039, 2040, 2041, 2039, 2040, 2041])
                sheet.write_row("F8", ["Freight", 15, 21, 27, 12, 21, 39])
                sheet.write_row("F9", ["Duty", 8, 9, 10, 11, 12, 13])
                if result:
                    sheet.write_formula(col + "6", result[0], None, result[1])
    # Keep t="str" and a present, empty <v/> distinct from an absent cache.
    with ZipFile(data) as raw, ZipFile(path, "w") as target:
        for entry in raw.infolist():
            target.writestr(entry, raw.read(entry).replace(b"<v>EMPTY_TEXT</v>", b"<v/>"))


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def read(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("scope")
    src = dest / "scope.xlsx"
    _book(src)
    settings = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(src, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    cells = None if request.param else read_parquet(dest / "ir/cells.parquet")
    layout = layout_workbook(dest, cells=cells, settings=settings)
    sheets = {s.name: (s, info) for s, info in zip(layout.sheets, meta.sheets, strict=True)}

    @cache
    def records(name):
        if cells is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in cells if c["sheet"] == name]

    def build(name, *ranges, original=False, legacy=False):
        sheet, info = sheets[name]
        if legacy:
            # Layouts saved before physical rulers were retained copied the
            # first projection over every subsequent instance of the calendar.
            first, second = sheet.blocks
            second = second.model_copy(update={"axis": first.axis})
            sheet = sheet.model_copy(update={"blocks": [first, second]})
        full = records(name)
        visible = []
        for rect in ranges:
            lo, _, hi = rect.partition(":")
            left, top = parse_addr(lo)
            right, bottom = parse_addr(hi or lo)
            visible.extend(
                c for c in full if left <= c["col"] <= right and top <= c["row"] <= bottom
            )
        axes = {}
        if original:
            by_row = defaultdict(list)
            for cell in full:
                by_row[cell["row"]].append(cell)
            found, _ = _axis_candidates(name, by_row, False)
            axes = {axis.id: [axis] for _, axis in found}
        return sheet, PhysicalCellIndex(
            sheet, info, reversed(visible), read_ranges=ranges,
            original_axes=axes,
            row_bounds=PhysicalCellIndex.row_bounds(name, full),
        )

    return build


def _sources(index, addr):
    return [
        (u.location.addr, u.text, u.location.merge) for o in index.at(addr).owners for u in o.units
    ]


@pytest.mark.parametrize("name", ["Early", "Сверка", "Blank"])
def test_unit_field_does_not_relabel_an_earlier_note(read, name):
    for ranges in [("A1:XFD17",), ("R10:T10", "R12:V17"), ("S10:T10", "S13:T13")]:
        _, idx = read(name, *ranges)
        early, = idx.at("T10").owners
        later, = idx.at("T13").owners
        assert early.axis.header.addr == later.axis.header.addr == "T12"
        assert _sources(idx, "T13") == [("S13", "CHF", None)]
        assert _sources(idx, "T10") == []


@pytest.mark.parametrize("n", [2, 5])
@pytest.mark.parametrize("name", ["Names", "Поля", "Years"])
def test_declaration_over_notes_covers_the_value_fields_only(read, n, name):
    for ranges in [("A1:XFD12",), ("G4:H6", "F7:K12")]:
        sheet, idx = read(f"{name}{n}", *ranges)
        kind = "timeline" if name == "Years" else {2: "matrix", 5: "params"}[n]
        assert sheet.blocks[0].kind == kind
        assert _sources(idx, "G8") == _sources(idx, "H8") == []
        for col in "IJK":
            assert _sources(idx, col + "8") == [("G4", _CAPTION, "G4:H4")]
    _, gap = read(f"{name}{n}", "G4:H4", "F6:K12")
    assert gap.at("G5").kind == "unread"
    assert _sources(gap, "K8") == []


@pytest.mark.parametrize("name", ["Plain", "Denied", "Pair", "Cash", "Across", "Ratio", "Hidden"])
def test_shifted_declaration_is_not_a_note_or_quote(read, name):
    for ranges in [("A1:XFD21",), ("N9:T15", "M16:T21")]:
        _, idx = read(name, *ranges)
        assert idx.at("N17").cached_value == "Сверено"
        for col in "QRST":
            owner, = idx.at(col + "17").owners
            assert owner.axis.role == "value"
            expected = []
            if name == "Plain":
                expected = [("N9", "Units CHF", "N9:P9")]
            elif name == "Across" and col in "QR":
                expected = [("N9", "  Единица измерения: CAD  ", "N9:R9")]
            assert _sources(idx, col + "17") == expected


@pytest.mark.parametrize("name", ["Repeated", "Same", "Span", "Corner"])
def test_shared_calendar_is_not_evidence_of_a_shared_caption(read, name):
    for ranges in [("A1:XFD11",), ("AA8:AD11", "AA3:AD6")]:
        sheet, saved = read(name, *ranges)
        assert sheet.blocks[0].axis_ids == sheet.blocks[1].axis_ids
        _, local = read(name, *ranges, original=True)
        assert saved.at("AB10").cached_value == local.at("AB10").cached_value == "17"
        assert local.at("AB10").owners[0].axis.header.addr == "AB9"
        assert _sources(saved, "AB5") == _sources(local, "AB5")
        for row, currency in ((3, "USD"), (8, "USD" if name == "Same" else "EUR")):
            if name == "Corner":
                expected = (f"AA{row+1}", currency, None)
            else:
                merge = f"AA{row}:AD{row}" if name == "Span" else None
                expected = (f"AA{row}", "Units: " + currency, merge)
            assert _sources(local, f"AB{row+2}") == [expected]
        assert saved.at("AB10") == local.at("AB10")
        _, legacy = read(name, *ranges, legacy=True)
        assert legacy.at("AB10").cached_value == "17"
        assert _sources(legacy, "AB10") == []


def test_shared_calendar_does_not_share_a_unit_field(read):
    for original in (True, False):
        sheet, idx = read("Field", "Z4:AD11", original=original)
        assert sheet.blocks[0].axis_ids == sheet.blocks[1].axis_ids
        assert _sources(idx, "AB5") == [("AA5", "CHF", None)]
        assert _sources(idx, "AB10") == []


@pytest.mark.parametrize("case", _CACHES)
def test_report_metadata_cannot_bypass_an_intervening_cache(read, case):
    sheet, idx = read(case + "Stub", "F4:K9")
    assert sheet.blocks[0].report_units == ["CHF"]
    expected = [("G4", _CAPTION, "G4:H4")] if case in {"Absent", "Empty"} else []
    assert _sources(idx, "I8") == expected


@pytest.mark.parametrize("col", ["H", "K"])
@pytest.mark.parametrize("case", _CACHES)
def test_only_a_known_blank_is_transparent_between_merge_and_axis(read, case, col):
    for ranges in [("A1:XFD9",), ("E5:L5", "F6:L9")]:
        _, idx = read(case + col, *ranges)
        if case == "Empty":
            cell = idx.at(col + "6")
            assert (cell.kind, cell.formula_raw, cell.cache_type, cell.cached_value) == (
                "text", '""', "str", "",
            )
        for target, source in [("H", ("E5", "USD", "E5:I5")), ("K", ("J5", "EUR", "J5:L5"))]:
            assert idx.at(target + "8").cached_value == "21"
            allowed = target != col or case in {"Empty", "Absent"}
            assert _sources(idx, target + "8") == ([source] if allowed else [])
    _, gap = read(case + col, "E5:L5", "F7:L9")
    assert gap.at(col + "6").kind == "unread"
    assert _sources(gap, col + "8") == []
