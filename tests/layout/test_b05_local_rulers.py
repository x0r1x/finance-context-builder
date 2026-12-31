"""A shared calendar must not change a table's physical footprint or unit evidence."""

from datetime import datetime
from functools import cache
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from xlsxwriter import Workbook
from xlsxwriter.utility import xl_rowcol_to_cell

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import parse_addr
from finance_context.excel.stage import parse_workbook
from finance_context.formulas.stage import compile_workbook
from finance_context.graph.ownership import GraphCells
from finance_context.layout.cell_index import PhysicalCellIndex
from finance_context.layout.models import Layout, SheetLayout
from finance_context.layout.stage import _read_layout_sheet, layout_workbook
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet
from finance_context.store.paths import session_job_dir, shared_book_dir

_GAPS = {
    "Absent": None, "Empty": ('=""', "EMPTY_TEXT"), "Zero": ("=1-1", 0),
    "Fault": ("=1/0", "#DIV/0!"), "Missing": ("=3+1", ""), "Memo": ('="memo"', "memo"),
}


def _tables(book, width, references=True, filled=False):
    name = f"{'Links' if references else 'Values'}{width}{'Full' if filled else ''}"
    sheet = book.add_worksheet(name)
    for row, currency, size in [(5, "USD", 5), (13, "EUR", width)]:
        sheet.write(f"D{row}", currency)
        for i in range(size):
            if references and row == 13 and i < 5:
                formula = "=" + xl_rowcol_to_cell(4, 4 + i)
                sheet.write_formula(row - 1, 4 + i, formula, None, 2036 + i)
            else:
                sheet.write(row - 1, 4 + i, 2036 + i)
        sheet.write_row(f"N{row}", ["янв.20", "фев.20", "мар.20", "апр.20"])
        if filled or row == 13:
            for j, label in enumerate(["Аренда", "Пошлина"]):
                sheet.write_row(row + j, 3, [label, *range(20 + j, 20 + j + size)])
                sheet.write_row(row + j, 13, range(20 + j, 24 + j))
    return name


def _book(path):
    buf = BytesIO()
    with Workbook(buf) as book:
        book.set_properties({"created": datetime(2026, 12, 7)})
        for width in (4, 5, 6):
            for refs in (False, True):
                for filled in (False, True):
                    _tables(book, width, refs, filled)
        for name, token in (("Literal", "CHF"), ("Formula", "CHF"), ("Other", "EUR"),
                            ("Pair", "CHF/EUR"), ("Absent", None), ("Bare", "CHF")):
            sheet = book.add_worksheet(name)
            if name != "Bare":
                sheet.write("H2", "  Units: CHF  ")
            if token:
                sheet.write_row("G4", ["FX quote", None, 0.954])
                if name == "Literal":
                    sheet.write("H4", token)
                else:
                    sheet.write_formula("H4", f'="{token}"', None, token)
            sheet.write_row("G6", ["Item", "Note", 2032, 2033, 2034])
            sheet.write_row("G7", ["Expenses", "base", 12, 16, 21])
            sheet.write_row("G8", ["Tax", "plan", 15, 18, 22])
        for name in ("Right", "Left", "Quoted", "OtherCode", "NoTitle"):
            sheet = book.add_worksheet(name)
            if name != "NoTitle":
                sheet.write("N4" if name == "Left" else "O4", "  Units: CHF  ")
            sheet.write("M7", "FX quote")
            sheet.merge_range("N7:O7", "EUR" if name == "OtherCode" else "CHF")
            if name == "Quoted":
                sheet.write_formula("N7", '="CHF"', None, "CHF")
            sheet.write("P7", 0.954)
            sheet.write_row("N9", ["Item", "Note", 2032, 2033, 2034])
            sheet.write_row("N10", ["Rent", "base", 12, 16, 21])
            sheet.write_row("N11", ["Tax", "plan", 15, 18, 21])
        for end in "OPQ":
            for side, code in (("N", "CHF"), ("O", "EUR")):
                sheet = book.add_worksheet("Wide" + end + side)
                sheet.write(side + "4", "Units: " + code)
                sheet.write("M7", "FX quote")
                sheet.merge_range("N7:" + end + "7", "CHF")
                if side == "O":
                    sheet.write_formula("N7", '="CHF"', None, "CHF")
                sheet.write("S7", 0.954)
                sheet.write_row("N9", ["Item", "Note", 2032, 2033, 2034])
                sheet.write_row("N10", ["Rent", "base", 21, 21, 21])
                sheet.write_row("N11", ["Tax", "plan", 21, 21, 21])
        for name, caption in (("LocalHeading", "EUR"), ("Draft", "Budget"),
                              ("Rate", "Курс валют"), ("FX", "FX quote")):
            sheet = book.add_worksheet(name)
            sheet.write("O4", "Units: CHF")
            sheet.merge_range("N7:Q7", caption)
            if name != "LocalHeading":
                sheet.write("S7", 73)
            sheet.write_row("N9", ["Статья", "Примечание", 2042, 2043, 2044])
            sheet.write_row("N10", ["Сбор", "База", 21, 21, 21])
            sheet.write_row("N11", ["Налог", "План", 21, 21, 21])
        for label in ("Курс валют", "Exchange rate", "PairInMerge", "PairOutside"):
            sheet = book.add_worksheet(label)
            sheet.write("O4", "Units: CHF")
            caption = {"PairInMerge": "CAD/JPY", "PairOutside": "CAD"}.get(label, label)
            sheet.merge_range("N7:Q7", caption)
            sheet.write_formula("N7", f'="{caption}"', None, caption)
            sheet.write("S7", "CAD/JPY" if label == "PairOutside" else 0.87)
            if label.startswith("Pair"):
                sheet.write("M7", "FX quote")
            sheet.write_row("N9", ["Item", "Note", 2032, 2033, 2034])
            sheet.write_row("N10", ["Rent", "base", 21, 21, 21])
            sheet.write_row("N11", ["Tax", "plan", 21, 21, 21])
        for side in ("AA", "AH"):
            for gap, pair in _GAPS.items():
                sheet = book.add_worksheet(side + gap)
                sheet.write("AC4", "Units: CHF")
                sheet.merge_range("AB7:AE7", "CHF")
                sheet.write("AG7", 0.87)
                if pair:
                    sheet.write_formula(side + "7", pair[0], None, pair[1])
                sheet.write_row("AB9", ["Item", "Note", 2032, 2033, 2034])
                sheet.write_row("AB10", ["Rent", "base", 21, 21, 21])
                sheet.write_row("AB11", ["Tax", "plan", 21, 21, 21])
        for kind, names in (("Params", ["Actual", "Plan", "Base"]), ("Years", [2037, 2038, 2039])):
            for gap, pair in _GAPS.items():
                for prefix in ("", "Span"):
                    sheet = book.add_worksheet(prefix + kind + gap)
                    sheet.write_row("Z5", ["Unit", None, "Item", *names])
                    if pair:
                        sheet.write_formula("AA5", pair[0], None, pair[1])
                    for i, label in enumerate(["Cost", "Tax", "Rent", "Storage", "Transport"]):
                        if prefix:
                            sheet.merge_range(5 + i, 25, 5 + i, 26, "CHF")
                        else:
                            sheet.write(5 + i, 25, "CHF")
                        sheet.write_row(5 + i, 27, [label, 5 + i, 21 + i, 39 + i])
    with ZipFile(buf) as src, ZipFile(path, "w") as out:
        for entry in src.infolist():
            out.writestr(entry, src.read(entry).replace(b"<v>EMPTY_TEXT</v>", b"<v/>"))


@pytest.fixture(scope="module", params=[False, True], ids=["loaded", "stream"])
def read(tmp_path_factory, request):
    dest = tmp_path_factory.mktemp("rulers")
    src = dest / "rulers.xlsx"
    _book(src)
    settings = Settings(parse_streaming=request.param, _env_file=None)
    meta = parse_workbook(src, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    data = None if request.param else read_parquet(dest / "ir/cells.parquet")
    live = layout_workbook(dest, settings=settings, cells=data)
    saved = Layout.model_validate_json((dest / "layout/layout.json").read_bytes())
    sheets = {s.name: (s, t, i) for s, t, i in zip(live.sheets, saved.sheets, meta.sheets,
                                                   strict=True)}

    @cache
    def records(name):
        if data is None:
            return _read_layout_sheet(dest, name, meta.model_dump())
        return [c for c in data if c["sheet"] == name]

    def build(name, *ranges, legacy=False, bounds=True):
        current, stored, info = sheets[name]
        full = records(name)
        subset = []
        for rect in ranges:
            lo, _, hi = rect.partition(":")
            left, top = parse_addr(lo)
            right, bottom = parse_addr(hi or lo)
            subset.extend(
                c for c in full if left <= c["col"] <= right and top <= c["row"] <= bottom
            )
        for sh in (current, stored):
            if legacy:
                # Older snapshots retained the local projection but attached
                # the first calendar's ids to a narrower or wider block.
                upper, lower = sh.blocks
                lower = lower.model_copy(update={"axis_ids": upper.axis_ids})
                sh = sh.model_copy(update={"blocks": [upper, lower], "axes": [
                    axis for axis in sh.axes if axis.id in upper.axis_ids
                ]})
            yield sh, PhysicalCellIndex(
                sh, info, reversed(subset), read_ranges=ranges,
                row_bounds=PhysicalCellIndex.row_bounds(name, full) if bounds else None,
            )

    return build


def _units(index, addr):
    return [(u.location.addr, u.text) for o in index.at(addr).owners for u in o.units]


def _check_ruler(idx, width):
    for addr, header, key in [("F14", "F13", "2037"), ("O14", "O13", "2020-02")]:
        pos = idx.at(addr)
        owner, = pos.owners
        assert pos.cached_value == "21" and owner.label.addr == "D14"
        assert owner.axis.header.addr == header
        assert owner.axis.period_key == key and owner.axis in idx.at(header).axes
        assert _units(idx, addr) == [("D13", "EUR")]
    if width == 4:
        assert not idx.at("I14").owners and not idx.at("I15").owners
    if width == 6:
        owner, = idx.at("J14").owners
        assert owner.axis.header.addr == "J13" and owner.axis.period_key == "2041"
        assert _units(idx, "J14") == [("D13", "EUR")]


@pytest.mark.parametrize("width", [4, 5, 6])
@pytest.mark.parametrize("mode", ["Links", "Values"])
@pytest.mark.parametrize("body", ["", "Full"])
def test_local_columns_bound_calendar_sharing(read, width, mode, body):
    name = f"{mode}{width}{body}"
    for ranges in [("A1:XFD15",), ("D14:Q15", "D13:Q13")]:
        for sheet, idx in read(name, *ranges):
            first, second = sheet.blocks
            assert bool(first.rows) == bool(body)
            _check_ruler(idx, width)
            assert len(set(first.axis_ids) & set(second.axis_ids)) == (2 if width == 5 else 1)
            graph = GraphCells(Layout(sheets=[sheet]))
            if width == 4:
                assert graph.at(name, 14, 9) == graph.at(name, 15, 9) == (None, None)
            if width == 6:
                assert graph.at(name, 14, 10)[1] == "2041"
    for _, idx in read(name, "D5:Q7", "D14:Q15"):
        assert idx.at("D13").kind == "unread"
        assert _units(idx, "F14") == _units(idx, "O14") == []


@pytest.mark.parametrize("width", [4, 6])
def test_old_projection_beats_a_mismatched_calendar(read, width):
    for sheet, idx in read(f"Links{width}", "A1:XFD15", legacy=True):
        _check_ruler(idx, width)
        # A projected copy can recover individual cells, but its calendar
        # ids must not reach either consumer through a persisted layout.
        with pytest.raises(ValueError, match="rebuild"):
            SheetLayout.model_validate_json(sheet.model_dump_json())
        with pytest.raises(ValueError, match="rebuild"):
            Layout.model_validate({"sheets": [sheet.model_dump()]})


@pytest.mark.parametrize("name", ["Literal", "Formula", "Other", "Pair", "Absent", "Bare"])
def test_quote_cache_is_not_an_announcement(read, name):
    for ranges in [("A1:XFD8",), ("G4:K8", "H2:H3")]:
        for _, idx in read(name, *ranges):
            expected = [] if name == "Bare" else [("H2", "  Units: CHF  ")]
            assert _units(idx, "K7") == expected
    for _, idx in read(name, "G4:K8"):
        assert _units(idx, "K7") == []


@pytest.mark.parametrize("name", ["Right", "Left", "Quoted", "OtherCode", "NoTitle"])
def test_report_above_either_side_of_a_merged_quote(read, name):
    source = "N4" if name == "Left" else "O4"
    for ranges in [("A1:XFD11",), ("N4:O6", "M7:R11")]:
        for _, idx in read(name, *ranges):
            assert idx.at("O7").location.merge == "N7:O7"
            assert _units(idx, "R10") == (
                [] if name == "NoTitle" else [(source, "  Units: CHF  ")]
            )
    for _, idx in read(name, "N4:O6", "O7:R7", "M8:R11"):
        assert idx.at("N7").kind == "unread"
        assert _units(idx, "R10") == []


@pytest.mark.parametrize("end", "OPQ")
@pytest.mark.parametrize("side,code", [("N", "CHF"), ("O", "EUR")])
def test_quote_over_value_columns_preserves_local_source(read, end, side, code):
    name = "Wide" + end + side
    for ranges, bounds in [(("A1:XFD11",), True), (("M7:S11", "N4:O6"), False)]:
        for _, idx in read(name, *ranges, bounds=bounds):
            for col in "PQR":
                addr = col + "10"
                owner, = idx.at(addr).owners
                assert owner.axis.header.addr == col + "9"
                assert _units(idx, addr) == [(side + "4", "Units: " + code)]
    for _, idx in read(name, "M7:S11"):
        assert _units(idx, "R10") == []
    if end in "PQ":
        for _, idx in read(name, "M4:O7", "Q7:S7", "M8:S11", bounds=False):
            assert idx.at("P7").kind == "unread"
            assert _units(idx, "R10") == []


def test_local_heading_without_quote_is_not_transparent(read):
    for _, idx in read("LocalHeading", "M4:S11"):
        assert _units(idx, "P10") == _units(idx, "Q10") == [("N7", "EUR")]
        assert _units(idx, "R10") == []
    for _, idx in read("Draft", "M4:S11"):
        assert _units(idx, "R10") == []
    for name in ("Rate", "FX", "Курс валют", "Exchange rate"):
        for _, idx in read(name, "M4:S11"):
            assert _units(idx, "R10") == [("O4", "Units: CHF")]
        for _, idx in read(name, "M4:O7", "Q7:S7", "M8:S11"):
            assert _units(idx, "R10") == []


@pytest.mark.parametrize("side", ["AA", "AH"])
@pytest.mark.parametrize("gap", _GAPS)
def test_rate_requires_both_edges_of_the_same_row(read, side, gap):
    name = side + gap
    expected = [] if gap in ("Fault", "Missing") else [("AC4", "Units: CHF")]
    for _, idx in read(name, "A1:XFD11"):
        assert _units(idx, "AF10") == expected
    for _, idx in read(name, "AA4:AH6", "AB7:AG7", "AA8:AH11"):
        assert idx.at(side + "7").kind == "unread"
        owner, = idx.at("AF10").owners
        assert (owner.axis.header.addr, idx.at("AF10").cached_value) == ("AF9", "21")
        assert _units(idx, "AF10") == (expected if gap == "Absent" else [])
    for _, idx in read(name, "AA4:AH6", "AA7:AC7", "AE7:AH7", "AA8:AH11"):
        assert idx.at("AD7").kind == "unread"
        assert _units(idx, "AF10") == []


@pytest.mark.parametrize("name", ["PairInMerge", "PairOutside"])
def test_only_a_self_contained_pair_can_be_read_without_its_flanks(read, name):
    expected = [("O4", "Units: CHF")]
    for _, idx in read(name, "M4:S11"):
        assert _units(idx, "R10") == expected
    for _, idx in read(name, "N4:O6", "N7:Q7", "N8:R11"):
        assert _units(idx, "R10") == (expected if name == "PairInMerge" else [])
    for _, idx in read(name, "N4:O6", "N7:O7", "Q7:S7", "N8:R11"):
        assert _units(idx, "R10") == []


@pytest.mark.parametrize("kind", ["Params", "Years", "SpanParams", "SpanYears"])
@pytest.mark.parametrize("gap", _GAPS)
def test_inferred_row_unit_cannot_bypass_a_header_gap(read, kind, gap):
    name = kind + gap
    for ranges in [("A1:XFD10",), ("Z5:AE5", "Z6:AE10")]:
        for sheet, idx in read(name, *ranges):
            if kind.endswith("Params"):
                assert sheet.blocks[0].kind == "params"
            elif gap != "Zero":
                assert sheet.blocks[0].kind == "timeline"
            if kind.startswith("Span"):
                assert idx.at("Z6").location.merge == "Z6:AA6"
            expected = [("Z6", "CHF")] if gap in ("Absent", "Empty") else []
            assert _units(idx, "AD6") == expected
            assert idx.at("AD6").cached_value == "21"
    for _, idx in read(name, "Z5", "AB5:AE5", "Z6:AE10"):
        assert idx.at("AA5").kind == "unread"
        assert _units(idx, "AD6") == []


@pytest.mark.parametrize("stream", [False, True])
def test_observations_follow_local_width(tmp_path, stream):
    job = "e" * 64
    settings = Settings(
        data_dir=tmp_path, embedded_worker=False, _env_file=None,
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        redis_url=f"unix://{tmp_path}/unused.sock", parse_streaming=stream,
        graph_stream=stream, layout_columnar_facts=stream, json_stream=stream,
    )
    dest, shared = session_job_dir(tmp_path, job), shared_book_dir(tmp_path, job)
    path = shared / "source/source.xlsx"
    path.parent.mkdir(parents=True)
    with Workbook(path) as book:
        names = {n: _tables(book, n) for n in (4, 5, 6)}
    Pipeline(settings).run(dest, job_id=job, source_filename="rulers.xlsx", shared_dir=shared)
    layout = Layout.model_validate_json((shared / "layout/layout.json").read_bytes())
    graph = GraphCells(layout)
    with TestClient(create_app(settings)) as client:
        for width, name in names.items():
            for row in (14, 15):
                key, _ = graph.at(name, row, 6)
                response = client.get(
                    f"/v1/context-jobs/{job}/observations", params={"row_key": key},
                )
                response.raise_for_status()
                doc = response.json()
                assert not doc["truncated"]
                items = doc["observations"]
                expected = {f"{c}{row}": str(2036 + i) for i, c in enumerate("EFGHIJ"[:width])}
                expected.update({f"{c}{row}": f"2020-0{i}" for i, c in enumerate("NOPQ", 1)})
                assert len(items) == len(expected)
                for item in items:
                    assert item["row_key"] == key and item["source"]["sheet"] == name
                    assert item["period_id"] == expected.pop(item["source"]["cell"])
                    assert item["unit"]["currency"] == "EUR" and item["value"] is not None
                assert not expected
