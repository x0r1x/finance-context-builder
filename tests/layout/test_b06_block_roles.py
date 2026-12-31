"""B06 on real B05 inputs, including reloaded Layout and incomplete reads."""

from datetime import datetime
from io import BytesIO
from zipfile import ZipFile

import pytest
from xlsxwriter import Workbook
from xlsxwriter.utility import xl_cell_to_rowcol, xl_rowcol_to_cell

from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.models import Layout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _groups(book):
    for name, left, right in (
        ("Pay", "USD", "EUR"),
        ("Short", "тыс. руб.", "EUR"),
        ("Domestic", "Командировки по России, тыс. руб.", "EUR"),
        ("Long", "Командировки по России, тыс. руб.", "Travel abroad, EUR"),
        ("Swap", "Travel abroad, EUR", "Командировки по России, тыс. руб."),
        ("Removed", "", "Travel abroad, EUR"),
        ("Unequal", "Командировки по России, тыс. руб.", "Travel abroad, EUR"),
        ("Shift", "Travel abroad, EUR", "Командировки по России, тыс. руб."),
        ("Сдвиг", "Travel abroad, EUR", "Командировки по России, тыс. руб."),
    ):
        ru = name == "Сдвиг"
        row, col = (12, 24) if name in {"Shift", "Сдвиг"} else (4, 5)
        sheet = book.add_worksheet(name)
        sheet.merge_range(row, col - 1, row, col + 3, left)
        sheet.merge_range(row, col + 4, row, col + 6, right)
        sheet.write_row(row + 2, col, ["Показатель" if ru else "Item", *([2039, 2040, 2041] * 2)])
        other = 37 if name == "Unequal" else 21
        sheet.write_row(row + 3, col, ["Оплата" if ru else "Shipping", 15, 21, 27, 12, other, 39])
        sheet.write_row(row + 4, col, ["Пошлина" if ru else "Duty", 8, 9, 10, 11, 12, 13])


def _rulers(book):
    for width in (4, 5, 6):
        for body in (False, True):
            sheet = book.add_worksheet(f"Grid{width}{body}")
            for row, currency, size in ((5, "USD", 5), (13, "EUR", width)):
                sheet.write(f"D{row}", currency)
                for i in range(size):
                    if row == 13 and i < 5:
                        link = "=" + xl_rowcol_to_cell(4, 4 + i)
                        sheet.write_formula(row - 1, 4 + i, link, None, 2036 + i)
                    else:
                        sheet.write(row - 1, 4 + i, 2036 + i)
                sheet.write_row(f"N{row}", ["янв.20", "фев.20", "мар.20", "апр.20"])
                if body or row == 13:
                    for j, label in enumerate(("Аренда", "Пошлина")):
                        sheet.write_row(row + j, 3, [label, *range(20, 20 + size)])
                        sheet.write_row(row + j, 13, [20, 21, 22, 23])


def _stubs(book):
    for name in ("Stub", "Перенос", "Оплата"):
        sheet = book.add_worksheet(name)
        row, col = (4, 2) if name == "Stub" else (10, 20)
        header = ("№", "Примечание", "Показатель") if name != "Оплата" else ("Code", "Note", "Item")
        sheet.write_row(row, col, [*header, 2036, 2037, 2038, 2039])
        for i, prefix in enumerate(
            (
                (23, "   ", "Сборы"),
                ("001", "FX rate", "Rent"),
                (1, "Курс GBP", "Охрана"),
                (4, "", "Курс EUR/USD"),
                (5, "", "Note: pending review"),
            ),
            1,
        ):
            sheet.write_row(row + i, col, [*prefix, 21, 21, 21, 21])


def _misleading_labels(book):
    for name, prefix in (
        ("Code", ("AB-17", "FX rate")),
        ("Whitespace", ("   ", "Курс USD")),
        ("Currency", ("FX quote", "USD")),
        ("Ambiguous", ("FX quote", "Misc")),
    ):
        sheet = book.add_worksheet(name)
        sheet.write_row("F5", [2035, 2036, 2037, 2038])
        for i, label in enumerate(("Пошлина", "Transport")):
            sheet.write_row(5 + i, 2, [*prefix, label, 21, 21, 21, 21])

    for name, fields in (
        ("Memo", ["No.", "Memo", "Description"]),
        ("Сноска", ["№", "Комм.", "Расходы"]),
        ("NoFields", [None] * 3),
    ):
        sheet = book.add_worksheet(name)
        sheet.write_row("C5", [*fields, 2035, 2036, 2037, 2038])
        for i, label in enumerate(("Пошлина", "Transport")):
            sheet.write_row(5 + i, 2, ["0021", "fee", label, 21, 21, 21, 21])


def _captions(book):
    for name, text in (
        ("Warehouse", "Warehouse rental by site, USD"),
        ("Bare", "USD"),
        ("Negative", "Warehouse rental not in use, USD"),
        ("Comment", "Note: Warehouse rental by site, USD"),
        ("Context", "Warehouse rental invoiced in USD"),
        ("Neighbor", "Warehouse rental by site, USD"),
        ("Blocked", "Warehouse rental by site, USD"),
        ("Uncached", "Warehouse rental by site, USD"),
        ("EmptyText", "Warehouse rental by site, USD"),
        ("Adjacent", "Warehouse rental by site, USD"),
    ):
        sheet = book.add_worksheet(name)
        sheet.merge_range("G3:I3", text)
        if name in ("Uncached", "EmptyText"):
            sheet.write_formula("H4", '=""', None, "" if name == "Uncached" else "EMPTY_TEXT")
        if name == "Adjacent":
            sheet.write("J4", "FX quote EUR/USD")
        if name == "Blocked":
            sheet.merge_range("H4:I4", "Курс EUR/USD")
        if name == "Neighbor":
            sheet.merge_range("J3:L3", "FX quote EUR/USD")
        sheet.write_row("F5", ["Item", 2039, 2040, 2041, 2039, 2040, 2041])
        sheet.write_row("F6", ["Shipping", 15, 21, 27, 12, 21, 39])
        sheet.write_row("F7", ["Duty", 8, 9, 10, 11, 12, 13])


def _reports(book):
    for body in (False, True):
        for case in ("Plain", "Note", "Local", "Conflict", "Absent", "Quote", "Mention"):
            sheet = book.add_worksheet(f"{case}{body}")
            if case != "Absent":
                sheet.write("D2", "Units: USD")
            for start in (5, 13):
                sheet.write_row(f"D{start}", ["Показатель", 2036, 2037, 2038, 2039])
                if body or start == 13:
                    for i, label in enumerate(("Доставка", "Резерв")):
                        sheet.write_row(start + i, 3, [label, 11, 21, 23, 33])
            if case != "Plain":
                sheet.write(
                    "D10", "Справочно: курс GBP здесь не применяется, единицы указаны в заголовке"
                )
            if case in ("Local", "Conflict"):
                sheet.write("D12", "руб.")
            if case == "Conflict":
                sheet.write("D11", "EUR")
            if case == "Quote":
                sheet.write_row("C11", ["FX rate", "GBP", 1.5])
            if case == "Mention":
                sheet.write("D12", "Payments in EUR abroad")

    for name, local in (("ShiftNote", None), ("ShiftLocal", "EUR")):
        sheet = book.add_worksheet(name)
        sheet.write("AB9", "Единица расчёта: USD")
        for start in (12, 20):
            sheet.write_row(f"AB{start}", ["Item", 2036, 2037, 2038, 2039])
        sheet.write("AB17", "Note: GBP rate is not used. See heading.")
        sheet.write_row("AB21", ["Delivery", 11, 21, 23, 33])
        sheet.write_row("AB22", ["Reserve", 11, 21, 23, 33])
        if local:
            sheet.write("AB19", local)


def _pairs(book):
    for merged in (False, True):
        for swap, hide, gap in (
            (False, True, True),
            (True, True, True),
            (False, False, True),
            (False, False, False),
        ):
            sheet = book.add_worksheet(f"Pairs{merged}{swap}{hide}{gap}")
            sheet.write("B4", "Item")
            for i in range(5):
                col = 2 + 2 * i
                if merged:
                    sheet.merge_range(3, col, 3, col + 1, 2030 + i)
                else:
                    sheet.write_row(3, col, [2030 + i, 2030 + i])
                sheet.write_row(4, col, ["EUR", "USD"] if swap else ["USD", "EUR"])
            for i, label in enumerate(("Rent", "Fees", "Fuel")):
                values = [None if gap and (i, j) == (1, 3) else 21 for j in range(10)]
                sheet.write_row(5 + i, 1, [label, *values])
            if hide:
                sheet.set_column("D:D", 12, None, {"hidden": True})


def _rectangle(book):
    sheet = book.add_worksheet("Участок")
    sheet.write_row("A1", ["Год", "Платёж", "Запас", "Заявки", "Расходы", "Отгрузка"])
    sheet.write_row("B2", ["млн руб.", "%", None, "EUR", "USD"])
    sheet.write_column("A3", list(range(2035, 2041)))
    sheet.write_column("B3", [6, 0, 17, 18, None, 20])
    sheet.write_column("C3", [0.2, None, 0.25, None, 0.5, 0.15])
    sheet.write_formula("D3", '=""', None, "EMPTY_TEXT")
    sheet.write_column("D4", ["00017", 17, "—"])
    sheet.write_formula("E4", "=1/0", None, "#DIV/0!")
    sheet.write_formula("E5", "=B5+2", None, "")
    sheet.write_formula("F6", "=1-1", None, 0)
    sheet.set_column("F:F", 10, None, {"hidden": True})
    sheet.set_row(6, None, None, {"hidden": True})


def _workbook(path):
    data = BytesIO()
    with Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2026, 1, 1)})
        _groups(book)
        _rulers(book)
        _stubs(book)
        _reports(book)
        _misleading_labels(book)
        _captions(book)
        _pairs(book)
        _rectangle(book)
    with ZipFile(data) as src, ZipFile(path, "w") as out:
        for entry in src.infolist():
            out.writestr(entry, src.read(entry).replace(b"<v>EMPTY_TEXT</v>", b"<v/>"))


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "streaming"])
def records(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("b06")
    path = root / "roles.xlsx"
    _workbook(path)
    settings = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(path, root, settings=settings)
    compile_workbook(root, settings=settings)
    cells = None if request.param else read_parquet(root / "ir/cells.parquet")
    live = layout_workbook(root, settings=settings, cells=cells)
    saved = Layout.model_validate_json((root / "layout/layout.json").read_bytes())
    sheets = {
        s.name: (s, t, i) for s, t, i in zip(live.sheets, saved.sheets, meta.sheets, strict=True)
    }

    def read(name, *ranges):
        first, second, info = sheets[name]
        if cells is None:
            full = _read_layout_sheet(root, name, meta.model_dump())
        else:
            full = [c for c in cells if c["sheet"] == name]
        bounds = PhysicalCellIndex.row_bounds(name, full)
        ranges = ranges or ("A1:XFD50",)
        subset = []
        for ref in ranges:
            start, _, end = ref.partition(":")
            top, left = xl_cell_to_rowcol(start)
            bottom, right = xl_cell_to_rowcol(end or start)
            subset.extend(c for c in full if top < c["row"] <= bottom and left < c["col"] <= right)
        for sheet, rows in ((first, subset), (second, reversed(subset))):
            yield PhysicalCellIndex(sheet, info, rows, read_ranges=ranges, row_bounds=bounds)

    return read


def _roles(index, area, **options):
    from finance_context.layout.block_roles import scan_block_roles

    return scan_block_roles(index, area, **options)


def _candidate(report, addr):
    (candidate,) = report.at(addr).candidates
    return candidate


def _sources(candidate):
    return [(e.position.location.addr, e.position.cached_value) for e in candidate.declarations]


def test_equal_payments_have_separate_header_paths(records):
    for name in ("Pay", "Short", "Domestic", "Long", "Swap", "Removed", "Unequal"):
        for idx in records(name):
            report = _roles(idx, "E5:L9")
            assert report.at("F8").role == "label"
            for addr, year, anchor in (("H8", "H7", "E5"), ("K8", "K7", "J5")):
                claim = _candidate(report, addr)
                assert claim.source.axis.period_key == "2040"
                assert report.at(addr).position.cached_value == (
                    "37" if addr == "K8" and name == "Unequal" else "21"
                )
                assert claim.source.axis.header.addr == year
                assert report.at(year).role == "header"
                assert claim.role == "amount"
                assert claim.labels[-1].location.addr == "F8"
                expected = idx.at(anchor)
                assert _sources(claim) == (
                    [(anchor, expected.cached_value)] if expected.cached_value else []
                )
                if claim.declarations:
                    assert claim.declarations[0].position.location.merge == expected.location.merge


@pytest.mark.parametrize("width", [4, 5, 6])
@pytest.mark.parametrize("filled", [False, True])
def test_local_boundaries_after_sharing(records, width, filled):
    name = f"Grid{width}{filled}"
    for idx in records(name):
        report = _roles(idx, "D5:Q15")
        assert len(report.blocks) == 4
        upper, monthly, lower, other = report.blocks
        assert bool(upper.slots) == bool(monthly.slots) == filled
        assert lower.bounds == f"E13:{'HIJ'[width - 4]}15"
        assert len(lower.slots) == 2 * width and len(other.slots) == 8
        for addr, header in (("F14", "F13"), ("O14", "O13")):
            claim = _candidate(report, addr)
            assert claim.role == "amount" and claim.source.axis.header.addr == header
            assert claim.labels[-1].location.addr == "D14"
            assert claim.labels[-1].cached_value == "Аренда"
            assert _sources(claim) == [("D13", "EUR")]
        if width == 4:
            assert all(not report.at(a).candidates for a in ("I14", "I15"))
        if width == 6:
            claim = _candidate(report, "J14")
            assert _sources(claim) == [("D13", "EUR")]
            assert (claim.source.axis.header.addr, claim.source.axis.period_key) == ("J13", "2041")
    for idx in records(name, "D5:Q7", "D14:Q15"):
        report = _roles(idx, "D13:Q15", context="D5:Q15")
        assert not report.complete
        assert "unread_header" in _candidate(report, "F14").reasons
        assert not _sources(_candidate(report, "F14"))


@pytest.mark.parametrize("name,label", [("Shift", "Shipping"), ("Сдвиг", "Оплата")])
def test_shifted_headers(records, name, label):
    for idx in records(name):
        report = _roles(idx, "Z16:AE17", context="X13:AE17")
        for addr, header, anchor in (("AA16", "AA15", "X13"), ("AD16", "AD15", "AC13")):
            item = _candidate(report, addr)
            assert item.source.axis.header.addr == header
            assert [(p.location.addr, p.cached_value) for p in item.labels] == [
                (anchor, idx.at(anchor).cached_value),
                ("Y16", label),
            ]
            assert _sources(item) == [(anchor, idx.at(anchor).cached_value)]
            assert item.source.axis.period_key == "2040"
            assert report.at(addr).position.cached_value == "21"


@pytest.mark.parametrize("filled", [True, False])
def test_common_and_local_evidence(records, filled):
    for case in ("Plain", "Note", "Local", "Conflict", "Absent", "Quote", "Mention"):
        for idx in records(f"{case}{filled}"):
            report = _roles(idx, "C1:H15")
            claim = _candidate(report, "F14")
            expected = set() if case == "Absent" else {("D2", "report")}
            if case in {"Local", "Conflict"}:
                expected.add(("D12", "block"))
            if case == "Conflict":
                expected.add(("D11", "block"))
            assert {(e.position.location.addr, e.scope) for e in claim.declarations} == expected
            assert claim.labels[-1].location.addr == "D14"
            if filled:
                assert _sources(_candidate(report, "F6")) == (
                    [] if case == "Absent" else [("D2", "Units: USD")]
                )
            if case != "Plain":
                assert report.at("D10").role == "negation"
            if case == "Quote":
                assert report.at("D11").role == "quote"
            if case == "Mention":
                assert report.at("D12").role == "mention"


@pytest.mark.parametrize(
    "name,area,stub,first",
    [
        ("Stub", "C5:I10", "E", "F"),
        ("Перенос", "U11:AA16", "W", "X"),
        ("Оплата", "U11:AA16", "W", "X"),
    ],
)
def test_label_is_not_a_counter_space_or_quote(records, name, area, stub, first):
    for idx in records(name):
        report = _roles(idx, area)
        row, col = xl_cell_to_rowcol(area.split(":")[0])
        for k, text in enumerate(("Сборы", "Rent", "Охрана"), row + 2):
            label = f"{stub}{k}"
            assert report.at(label).role == "label"
            assert report.at(xl_rowcol_to_cell(k - 1, col)).role == "code"
            item = _candidate(report, f"{first}{k}")
            assert item.role == "amount"
            assert [(p.location.addr, p.cached_value) for p in item.labels] == [(label, text)]
        for k, role in enumerate(("quote", "note"), row + 5):
            cell = report.at(f"{first}{k}")
            assert cell.role == role and not cell.expected


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize(
    "swap,hide,gap",
    [
        (False, True, True),
        (True, True, True),
        (False, False, True),
        (False, False, False),
    ],
)
def test_physical_slot_headers(records, merged, swap, hide, gap):
    for idx in records(f"Pairs{merged}{swap}{hide}{gap}"):
        report = _roles(idx, "C6:L8", context="B4:L8")
        assert report.complete
        assert len(report.cells) == len(report.expected_slots) == 30
        assert sum(c.position.kind == "number" for c in report.cells) == 30 - int(gap)
        assert (report.at("F7").role == "empty") == gap
        for cell in report.cells:
            loc = cell.position.location
            assert cell.expected, loc
            assert loc.col_hidden == (hide and loc.col == 4)
            year, currency = cell.headers
            assert year.location.col == (loc.col - (loc.col - 3) % 2 if merged else loc.col)
            assert year.location.row == 4 and bool(year.location.merge) == merged
            assert currency.location.row == 5 and currency.location.col == loc.col
            assert currency.cached_value == ("USD" if (loc.col % 2) != swap else "EUR")
            assert tuple(c.source for c in cell.candidates) == cell.position.owners
            if not any(c.source.axis for c in cell.candidates):
                assert "no_axis_candidate" in cell.reasons
                assert cell.role != "amount"


def test_thirty_positions_including_a_read_gap(records):
    for idx in records("Участок"):
        report = _roles(idx, "B3:F8")
        assert len(report.cells) == 30 and report.complete
        assert all(c.expected for c in report.cells)
        for addr, role, kind in (
            ("D3", "empty_text", "text"),
            ("D4", "code", "code"),
            ("B4", "amount", "zero"),
            ("D6", "dash", "dash"),
            ("E4", "error", "error"),
            ("B7", "empty", "empty"),
            ("E5", "uncached_formula", "uncached_formula"),
        ):
            cell = report.at(addr)
            assert (cell.role, cell.position.kind) == (role, kind)
        assert report.at("E5").position.formula_raw == "B5+2"
        assert report.at("D3").position.cached_value == ""
        assert report.at("F7").position.location.row_hidden
        assert report.at("F7").position.location.col_hidden
        item = _candidate(report, "B3")
        assert item.labels[-1].location.addr == "B1" and item.source.axis.header.addr == "A3"
    for idx in records("Участок", "A1:F6", "A7:C7", "E7:F7", "A8:F8"):
        report = _roles(idx, "B3:F8")
        assert not report.complete and len(report.cells) == 30
        assert [p.addr for p in report.unread] == ["D7"]
        assert report.at("D7").role == "unread" and report.at("D7").expected
        assert report.at("B7").role == "empty"


def test_unreliable_label_pointer_and_its_limit(records):
    for name in ("Code", "Whitespace", "Currency"):
        for idx in records(name):
            report = _roles(idx, "C5:I7")
            for i, label in enumerate(("Пошлина", "Transport"), 6):
                item = _candidate(report, f"F{i}")
                assert item.source == idx.at(f"F{i}").owners[0]
                assert item.labels[-1].location.addr == f"E{i}" and item.role == "amount"
                assert report.at(f"E{i}").role == "label"
                assert item.labels[-1].cached_value == label
                assert not item.declarations
        for idx in records(name, "C5:I5", "C6:D7", "F6:I7"):
            report = _roles(idx, "C5:I7")
            assert not report.complete and report.at("F6").role != "amount"


def test_a_merged_caption_must_have_local_claim_syntax(records):
    for name, role in (
        ("Warehouse", "compound"),
        ("Bare", "declaration"),
        ("Negative", "negation"),
        ("Comment", "note"),
        ("Context", "mention"),
        ("Neighbor", "compound"),
    ):
        for idx in records(name):
            report = _roles(idx, "F3:L7")
            left, right = _candidate(report, "H6"), _candidate(report, "K6")
            assert not right.declarations
            assert report.at("G3").role == role
            assert bool(left.declarations) == (name in {"Warehouse", "Bare", "Neighbor"})
            if left.declarations:
                assert left.declarations[0].position == idx.at("G3")
            if role == "compound":
                assert [p.location.addr for p in left.labels] == ["G3", "F6"]
            assert [p.location.addr for p in right.labels] == ["F6"]


def test_a_quote_only_interrupts_the_intersecting_path(records):
    for idx in records("Blocked"):
        report = _roles(idx, "F3:L7")
        assert _sources(_candidate(report, "G6")) == [("G3", "Warehouse rental by site, USD")]
        for addr in ("H6", "I6"):
            claim = _candidate(report, addr)
            assert "quote_on_path" in claim.reasons
            assert not claim.declarations
            assert any(
                e.position.location.addr == "H4" and e.role == "quote" for e in claim.evidence
            )
        assert "quote_on_path" not in _candidate(report, "K6").reasons
    for idx in records("Warehouse", "F3:L3", "F5:L7"):
        report = _roles(idx, "G6:I7", context="F3:L7")
        assert report.complete
        claim = _candidate(report, "H6")
        assert not claim.declarations and "unread_path" in claim.reasons


def test_multiple_possible_replacements_remain_unresolved(records):
    for idx in records("Ambiguous"):
        report = _roles(idx, "C5:I7")
        claim = _candidate(report, "F6")
        assert claim.role != "amount" and not claim.labels
        assert "ambiguous_label" in claim.reasons


def test_a_cache_without_a_visible_value_is_not_a_blank_path(records):
    for case, problem in (("Uncached", "uncached_formula"), ("EmptyText", "empty_text")):
        for idx in records(case):
            report = _roles(idx, "F3:L7")
            assert report.at("H4").role == problem
            assert not _candidate(report, "H6").declarations
            assert problem in _candidate(report, "H6").reasons
            assert _candidate(report, "G6").declarations and _candidate(report, "I6").declarations
    for idx in records("Adjacent"):
        report = _roles(idx, "F3:L7")
        assert _candidate(report, "I6").declarations
        assert report.at("J4").role == "quote"


def test_window_and_sources_are_distinct(records):
    for idx in records("Pay", "F8:L8"):
        report = _roles(idx, "H8", context="E5:L9")
        assert report.complete
        item = _candidate(report, "H8")
        assert not item.declarations and "unread_header" in item.reasons
        assert item.role != "amount"
        with pytest.raises(KeyError):
            report.at("H7")
        with pytest.raises(ValueError):
            _roles(idx, "E5:L9", context="H8")


def test_two_intersecting_views_keep_their_own_labels_and_headers():
    from finance_context.excel.models import SheetInfo
    from finance_context.layout.cells import LayoutCell
    from finance_context.layout.models import AxisPeriod, Block, LayoutRow, SheetLayout, TimeAxis

    horizontal = TimeAxis(
        id="rows", header_row=3, periods=[AxisPeriod(col=5, text="2031", period_key="2031")]
    )
    vertical = TimeAxis(
        id="columns",
        header_row=5,
        transposed=True,
        periods=[AxisPeriod(row=5, col=3, text="2030", period_key="2030")],
    )
    series = Block(
        block_id="series",
        label_col=3,
        axis_ids=["columns"],
        rows=[LayoutRow(row=2, label="Cost", value_col=5)],
    )
    line = Block(
        block_id="line", label_col=2, axis_ids=["rows"], rows=[LayoutRow(row=5, label="Tax")]
    )
    cells = []
    for addr, text, kind in (
        ("B5", "Tax", "s"),
        ("E2", "Cost", "s"),
        ("C5", "2030", "n"),
        ("E3", "2031", "n"),
        ("E5", "21", "n"),
    ):
        row, col = xl_cell_to_rowcol(addr)
        cells.append(
            LayoutCell("Table", row + 1, col + 1, addr, cached_value=text, cache_type=kind)
        )
    for blocks in ([series, line], [line, series]):
        layout = SheetLayout(name="Table", axes=[horizontal, vertical], blocks=blocks)
        index = PhysicalCellIndex(
            layout, SheetInfo(name="Table", sheet_id=1), cells, read_ranges=["B2:E5"]
        )
        point = _roles(index, "E5", context="B2:E5").at("E5")
        assert "multiple_candidates" in point.reasons
        assert {
            (c.labels[-1].location.addr, c.source.axis.header.addr) for c in point.candidates
        } == {("B5", "E3"), ("E2", "C5")}


def test_an_ordinary_word_in_a_note_field_does_not_replace_the_label(records):
    for name in ("Memo", "Сноска", "NoFields"):
        for idx in records(name):
            report = _roles(idx, "C5:I7")
            item = _candidate(report, "F6")
            if name == "NoFields":
                assert not item.labels and "ambiguous_label" in item.reasons
                assert item.role != "amount"
            else:
                assert item.labels[-1].location.addr == "E6"
                assert report.at("D6").role == "note"
                assert report.at("E6").role == "label"


def test_shifted_report_and_empty_table(records):
    for case in ("ShiftNote", "ShiftLocal"):
        for idx in records(case):
            report = _roles(idx, "AB9:AF22")
            assert report.at("AB17").role == "negation"
            claim = _candidate(report, "AD21")
            assert claim.source.axis.header.addr == "AD20"
            assert claim.labels[-1].location.addr == "AB21"
            wanted = [("AB9", "Единица расчёта: USD")]
            if case == "ShiftLocal":
                wanted.insert(0, ("AB19", "EUR"))
            assert _sources(claim) == wanted
