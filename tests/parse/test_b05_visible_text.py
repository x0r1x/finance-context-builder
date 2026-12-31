"""Phonetic annotations must not change physical cell text."""

import json
from zipfile import ZipFile

import pytest
from tests.helpers.parquet import load_cells
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx, write_zip

from finance_context.excel import parse_workbook
from finance_context.excel.models import WorkbookMeta
from finance_context.formulas.stage import compile_workbook
from finance_context.settings import Settings
from finance_context.store.fs import raw_needs_reparse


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


@pytest.mark.parametrize("stream", [False, True])
def test_ir_without_raw_cannot_certify_visible_text(tmp_path, stream):
    raw = tmp_path / "raw"
    assert not raw_needs_reparse(raw)
    source = tmp_path / "source.xlsx"
    build_xlsx(source, sheets=[SheetSpec("Report", [CellSpec("H2", "EU", type="inlineStr")])])
    cfg = Settings(parse_streaming=stream, _env_file=None)
    parse_workbook(source, tmp_path, settings=cfg)
    compile_workbook(tmp_path, settings=cfg)
    assert not raw_needs_reparse(raw)
    raw.rename(tmp_path / "held")
    assert (tmp_path / "ir/cells.parquet").is_file()
    assert raw_needs_reparse(raw)
    (tmp_path / "ir/compile.json").rename(tmp_path / "held/compile.json")
    assert not raw_needs_reparse(raw)


@pytest.mark.parametrize("stream", [False, True])
def test_fresh_raw_does_not_certify_surviving_ir(tmp_path, stream):
    source = tmp_path / "report.xlsx"
    build_xlsx(source, sheets=[SheetSpec("Report", [CellSpec("H2", "EU", type="inlineStr")])])
    cfg = Settings(parse_streaming=stream, _env_file=None)
    raw = tmp_path / "raw"
    meta = raw / "workbook.json"
    parse_workbook(source, tmp_path, settings=cfg)
    original = meta.read_bytes()
    legacy = json.loads(original)
    legacy.pop("visible_text_version")
    meta.write_text(json.dumps(legacy), encoding="utf-8")
    compile_workbook(tmp_path, settings=cfg)
    meta.write_bytes(original)
    assert raw_needs_reparse(raw)

    compile_workbook(tmp_path, settings=cfg)
    assert not raw_needs_reparse(raw)
    manifest = tmp_path / "ir/compile.json"
    current = json.loads(manifest.read_bytes())
    assert current.pop("visible_text_version") == json.loads(original)["visible_text_version"]
    for payload in (current, dict(current, visible_text_version="old"), []):
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        assert raw_needs_reparse(raw)


@pytest.mark.parametrize("stream", [False, True])
def test_only_a_fresh_parse_certifies_visible_text(tmp_path, stream):
    path = tmp_path / "book.xlsx"
    build_xlsx(path, sheets=[SheetSpec("Статьи", [CellSpec("B4", "EUR", type="inlineStr")])])
    cfg = Settings(parse_streaming=stream, _env_file=None)
    parse_workbook(path, tmp_path, settings=cfg)
    raw = tmp_path / "raw"
    meta = raw / "workbook.json"
    assert not raw_needs_reparse(raw)
    legacy = json.loads(meta.read_bytes())
    legacy.pop("visible_text_version", None)
    restored = WorkbookMeta.model_validate(legacy).model_dump_json()
    assert "visible_text_version" not in json.loads(restored)
    for payload in (restored, json.dumps(dict(legacy, visible_text_version="old")), "[]", "{"):
        meta.write_text(payload, encoding="utf-8")
        assert raw_needs_reparse(raw)
    parse_workbook(path, tmp_path, settings=cfg)
    assert not raw_needs_reparse(raw)
