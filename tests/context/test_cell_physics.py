"""The physical source contract runs without the pipeline or its parsers."""

from datetime import datetime
from io import BytesIO
from zipfile import ZipFile

import pytest
import xlsxwriter
from tests.context.cell_physics import read_cells, read_physics


def physical_sample(*, merge=True, hidden=True, move=False):
    out = BytesIO()
    with xlsxwriter.Workbook(out, {"in_memory": True}) as wb:
        wb.set_properties({"created": datetime(2025, 1, 1)})
        fmt = wb.add_format({"num_format": "0.0000"})
        for title in ("Объём", "Cost"):
            ws = wb.add_worksheet(title)
            if title == "Cost":
                ws.hide()
            if merge:
                ws.merge_range("AA3:AC4", title)
            else:
                ws.write("AA3", title)
            ws.write("AC7" if move else "AB7", 17, fmt)
            ws.write("AC8", 0)
            ws.write_formula("AD8", "=6+11", None, "")
            ws.write_formula("AE8", '=""', None, "")
            ws.write_blank("AF8", None, fmt)
            ws.write_boolean("AG8", False)
            if hidden:
                ws.set_column("AC:AD", None, None, {"hidden": True})
                ws.set_row(6, None, None, {"hidden": True})
    # XlsxWriter emits a numeric missing cache for "". Mark the text result explicitly.
    return replace_xml(out.getvalue(), b'<c r="AE8">', b'<c r="AE8" t="str">')


def replace_xml(data, before, after, part="xl/worksheets/sheet"):
    out = BytesIO()
    with ZipFile(BytesIO(data)) as src, ZipFile(out, "w") as dest:
        for name in src.namelist():
            content = src.read(name)
            if name.startswith(part):
                assert before in content
                content = content.replace(before, after)
            dest.writestr(src.getinfo(name), content)
    return out.getvalue()


@pytest.mark.parametrize("change", [{"merge": False}, {"hidden": False}, {"move": True}])
def test_physical_distinctions(change):
    expected = read_physics(physical_sample())
    actual = read_physics(physical_sample(**change))
    assert expected != actual


def test_explicit_empty_text():
    cells = read_cells(physical_sample())
    assert cells["Объём", "AD8"].value is None
    assert cells["Cost", "AE8"].value == ""


def test_reject_foreign_row():
    data = replace_xml(physical_sample(), b'r="AB7"', b'r="AB8"')
    with pytest.raises(AssertionError, match="AB8"):
        read_cells(data)


def test_manual_coordinates_and_header_anchors():
    source = read_physics(physical_sample())
    assert list(source.sheets) == ["Объём", "Cost"]
    for i, title in enumerate(("Объём", "Cost"), 1):
        sheet = source.sheets[title]
        assert (sheet.sheet_id, sheet.state) == (i, "visible" if i == 1 else "hidden")
        assert sheet.hidden_rows == {7} and sheet.hidden_cols == {29, 30}
        assert sheet.merges == ("AA3:AC4",)
        for addr in ("AA3", "AB3", "AC3", "AA4", "AB4", "AC4"):
            key, anchor = source.header(title, addr)
            assert key == (title, "AA3")
            assert anchor.content.value == title
        for addr in ("Z3", "AD4", "AC5", "AB2"):
            assert source.header(title, addr) == ((title, addr), None)
        point = source.sites[title, "AB7"]
        assert (point.sheet, point.row, point.col, point.addr) == (title, 7, 28, "AB7")
        assert point.hidden and point.content.number_format == "0.0000"
        assert (point.content.type, point.content.value) == ("n", "17")
        assert source.sites[title, "AC8"].hidden and source.cells[title, "AC8"].value == "0"
        assert source.cells[title, "AD8"].formula == "6+11"
        assert source.cells[title, "AE8"].type == "str" and not source.sites[title, "AE8"].hidden
        assert not source.sites[title, "AF8"].populated and (title, "AF8") not in source.cells
        assert source.cells[title, "AG8"].type == "b" and source.cells[title, "AG8"].value == "0"


@pytest.mark.parametrize(
    "before,after",
    [
        (b"AA3:AC4", b"AA3:AB4"),
        (b"<v>17</v>", b"<v>18</v>"),
        (b'<c r="AB7"', b'<c t="str" r="AB7"'),
        (b'<c r="AB7" s="1"', b'<c r="AB7" s="0"'),
        (b'<v>0</v></c><c r="AD8"', b'<v></v></c><c r="AD8"'),
    ],
)
def test_physical_mutations(before, after):
    original = physical_sample()
    assert read_physics(original) != read_physics(replace_xml(original, before, after))


def text_sample(*, phonetics=False, formats=(17, 49), explicit_empty=False):
    """Same display text in shared and inline strings, on two unrelated grids."""
    out = BytesIO()
    grids = (("Парк", "U", 18, "kW", "reading"), ("Station", "AB", 6, "МВт", "мегаватт"))
    with xlsxwriter.Workbook(out, {"in_memory": True}) as wb:
        wb.set_properties({"created": datetime(2025, 1, 1)})
        styles = [wb.add_format({"num_format": code}) for code in formats]
        for name, col, row, unit, _ in grids:
            ws = wb.add_worksheet(name)
            ws.write(f"{col}{row}", unit)
            # Replace numeric placeholders so the shared-string count stays exact.
            ws.write(f"{col}{row + 1}", 0)
            for offset, style in enumerate(styles, 2):
                ws.write(f"{col}{row + offset}", 45137, style)
            ws.write(f"{col}{row + 5}", 0)
    data = out.getvalue()
    for index, (_, col, row, unit, reading) in enumerate(grids):
        part = f"xl/worksheets/sheet{index + 1}.xml"
        note = f'<rPh sb="0" eb="{len(unit)}"><t>{reading}</t></rPh>' if phonetics else ""
        if note:
            text = f"<t>{unit}</t>"
            data = replace_xml(data, text.encode(), (text + note).encode(), "xl/sharedStrings.xml")
        runs = f"<r><t>{unit[0]}</t></r><r><t>{unit[1:]}</t></r>"
        for offset, content in ((1, runs + note), (5, "<t/>" if explicit_empty else "")):
            start = f'<c r="{col}{row + offset}"'
            before = f"{start}><v>0</v></c>"
            after = f'{start} t="inlineStr"><is>{content}</is></c>'
            data = replace_xml(data, before.encode(), after.encode(), part)
    return data


@pytest.mark.parametrize("code,expected", [(14, "mm-dd-yy"), (17, "mmm-yy"), (49, "@")])
def test_builtin_codes(code, expected):
    cells = read_cells(text_sample(formats=(code,)))
    for key in (("Парк", "U20"), ("Station", "AB8")):
        cell = cells[key]
        assert (cell.type, cell.cached, cell.number_format) == ("n", "45137", expected)


@pytest.mark.parametrize("phonetics", [False, True])
def test_display_runs_and_empty_inline(phonetics):
    source = read_physics(text_sample(phonetics=phonetics, formats=()))
    for name, col, row, unit in (("Парк", "U", 18, "kW"), ("Station", "AB", 6, "МВт")):
        for offset, kind in enumerate(("s", "inlineStr")):
            cell = source.cells[name, f"{col}{row + offset}"]
            assert (cell.type, cell.cached) == (kind, unit)
        blank = name, f"{col}{row + 5}"
        assert source.sites[blank].content.type == "inlineStr"
        assert blank not in source.cells and (name, f"{col}{row + 4}") not in source.sites
    explicit = read_physics(text_sample(formats=(), explicit_empty=True))
    assert explicit.cells["Парк", "U23"].cached == ""
