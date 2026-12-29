"""An IR rebuild alone cannot correct a stale shared-formula member in raw."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel import ooxml, parse_workbook
from finance_context.excel.a1 import index_to_col
from finance_context.formulas.stage import compile_workbook, ir_is_current
from finance_context.graph.trace import trace_graph
from finance_context.settings import Settings
from finance_context.store.fs import raw_needs_reparse, read_parquet


def _remove_version(book):
    path = book / "raw/workbook.json"
    meta = json.loads(path.read_bytes())
    meta.pop("shared_formula_version", None)
    path.write_text(json.dumps(meta))


@pytest.mark.parametrize("stream", [False, True])
def test_update_old_shared_raw_without_either_stage_map(tmp_path, monkeypatch, stream):
    book = tmp_path / "book"
    session = tmp_path / "session"
    src = book / "source/source.xlsx"
    formula = "SUM('Ops'!Z:'Ops'!Z)"
    cells = [C(index_to_col(i + 100) + "1", str(i)) for i in range(2045)] + [
        C("Z6", "17"),
        C("AA6", "17"),
        C("AC6", "17", formula, shared_si=1, shared_ref="AC6:AD6"),
        C("AD6", "17", shared_si=1),
        C("AE6", "18", "AD6+1"),
    ]
    build_xlsx(src, sheets=[SheetSpec("Ops", cells)])
    settings = Settings(
        data_dir=tmp_path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        parquet_row_group_rows=1024,
        _env_file=None,
    )
    # Legacy parsers copied the master text for qualified whole-column pairs.
    with monkeypatch.context() as patch:
        patch.setattr(ooxml, "shift_formula", lambda text, *args: text)
        parse_workbook(src, book, settings=settings)
    _remove_version(book)
    path = book / "raw/cells.parquet"
    raw = read_parquet(path)
    assert [r["addr"] for r in raw[2047:2049]] == ["AC6", "AD6"]
    assert raw[2048]["formula_raw"] == formula
    compile_workbook(book, settings=settings)
    assert raw_needs_reparse(book / "raw")

    def unexpected_parse(*args, **kwargs):
        pytest.fail("a compatible raw book should be reused")

    pipeline = Pipeline(settings)
    for repeat in (False, True):
        if repeat:
            monkeypatch.setattr("finance_context.app.pipeline.parse_workbook", unexpected_parse)
        pipeline.run(session, shared_dir=book, job_id="upgrade", source_filename=src.name)
        assert ir_is_current(book)
        assert not raw_needs_reparse(book / "raw")
        for stage in ("raw", "ir"):
            row = read_parquet(book / stage / "cells.parquet")[2048]
            assert row["formula_raw"] == "SUM('Ops'!AA:'Ops'!AA)"
            assert row["cached_value"] == "17"
        graph = json.loads((session / "graph/graph.json").read_bytes())
        links = {item["cell"]: item for item in graph["links"]}
        assert links["Ops!AD6"]["refs"] == ["Ops!AA:AA"]
        assert links["Ops!AD6"]["formula"] == "SUM('Ops'!AA:'Ops'!AA)"
        trace = trace_graph(session, book_dir=book, origin="Ops!AE6")
        assert [n.node_id for n in trace.nodes] == ["Ops!AE6", "Ops!AD6", "Ops!AA6"]


def test_legacy_raw_without_shared_references_stays_compatible(tmp_path):
    src = tmp_path / "source/source.xlsx"
    build_xlsx(src, sheets=[SheetSpec("План", [C("J6", "18", "SUM('План'!D:'План'!D)")])])
    parse_workbook(src, tmp_path, settings=Settings(data_dir=tmp_path / "data", _env_file=None))
    _remove_version(tmp_path)
    assert not raw_needs_reparse(tmp_path / "raw")
