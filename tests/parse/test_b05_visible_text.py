"""Phonetic annotations must not change physical cell text."""

from zipfile import ZipFile

import pytest
from tests.helpers.parquet import load_cells
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx, write_zip

from finance_context.excel import parse_workbook
from finance_context.settings import Settings


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["s", "inlineStr"])
def test_only_visible_text_reaches_raw_cells(tmp_path, stream, kind):
    path = tmp_path / "readings.xlsx"
    cells = [
        CellSpec("H2", "short", type=kind),
        CellSpec("H3", "rich", type=kind),
        CellSpec("H4", "  Расходы  ", type=kind),
        CellSpec("H5", "EUR", formula='"EUR"', type="str"),
    ]
    build_xlsx(
        path,
        sheets=[SheetSpec("Units", cells)],
        shared_strings=["short", "rich", "  Расходы  "] if kind == "s" else [],
    )
    with ZipFile(path) as book:
        parts = {key: book.read(key) for key in book.namelist()}
    part = "xl/sharedStrings.xml" if kind == "s" else "xl/worksheets/sheet1.xml"
    phonetic = b'<rPh sb="7" eb="9"><t>R</t></rPh>'
    parts[part] = parts[part].replace(b"<t>short</t>", b"<t>Units: EU</t>" + phonetic)
    parts[part] = parts[part].replace(
        b"<t>rich</t>",
        b'<r><rPr><b/></rPr><t xml:space="preserve">Units: </t></r>'
        b'<r><t xml:space="preserve">EUR  </t></r>' + phonetic,
    )
    write_zip(path, parts)
    original = path.read_bytes()
    parse_workbook(path, tmp_path, settings=Settings(parse_streaming=stream, _env_file=None))
    raw = {
        c["addr"]: (c["cached_value"], c["cache_type"], c["formula_raw"])
        for c in load_cells(tmp_path)
    }
    assert raw == {
        "H2": ("Units: EU", kind, None),
        "H3": ("Units: EUR  ", kind, None),
        "H4": ("  Расходы  ", kind, None),
        "H5": ("EUR", "str", '"EUR"'),
    }
    assert path.read_bytes() == original
