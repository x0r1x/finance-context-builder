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


def replace_xml(data, before, after):
    out = BytesIO()
    with ZipFile(BytesIO(data)) as src, ZipFile(out, "w") as dest:
        for name in src.namelist():
            content = src.read(name)
            if name.startswith("xl/worksheets/sheet"):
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
