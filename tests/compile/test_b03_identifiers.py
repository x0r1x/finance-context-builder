"""Resolution must agree before and after shifting, compiling and reopening."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec as S
from tests.helpers.xlsx import build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel import parse_workbook
from finance_context.excel.a1 import index_to_col, shift_formula
from finance_context.formulas.csr import sheet_usage
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.names import NameIndex
from finance_context.graph.trace import trace_graph
from finance_context.graph.value_sources import value_sources
from finance_context.settings import Settings
from finance_context.store.fs import raw_needs_reparse, read_parquet, write_cells_parquet


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scope", [None, "Plan"])
def test_exact_name_wins_in_its_scope_regardless_of_order(scope, reverse):
    items = [
        {"name": "Maße", "formula": "One!$C$5", "sheet": scope},
        {"name": "Masse", "formula": "Two!$D$5", "sheet": scope},
        {"name": "Debt", "formula": "Plan!$B$5"},
    ]
    index = NameIndex(items[::-1] if reverse else items)
    for text in ("Maße+Masse", "MAẞE+MASSE"):
        parsed = FormulaEngine().parse(text + "+Debt+E5", sheet="Plan", addr="I18")
        for edge in parsed.edges:
            assert index.apply(edge) is None
        assert [e.target for e in parsed.edges] == ["One!C5", "Two!D5", "Plan!B5", "Plan!E5"]


def test_ambiguous_local_name_never_falls_back_to_a_global_or_last_entry():
    idx = NameIndex([
        {"name": "Cap", "formula": "Other!$G$4"},
        {"name": "CAP", "formula": "$A$4", "sheet": "Ops"},
        {"name": "cap", "formula": "$B$4", "sheet": "Ops"},
    ])
    edges = FormulaEngine().parse("Cap+CAP+cap+E5", sheet="Ops", addr="I18").edges
    assert [idx.apply(e) for e in edges] == ["ambiguous_name", None, None, None]
    assert edges[0].unresolved
    assert [e.target for e in edges] == ["Cap", "Ops!A4", "Ops!B4", "Ops!E5"]


def test_expansion_is_not_a_match_or_a_reason_to_hide_a_real_global_name():
    local = {"name": "Maße", "sheet": "Ops", "formula": "$A$4"}
    workbook = {"name": "Masse", "formula": "Other!$B$4"}
    edge = FormulaEngine().parse("Masse", sheet="Ops", addr="G6").edges[0]
    assert NameIndex([local]).apply(edge) == "ambiguous_name"
    assert edge.unresolved
    assert NameIndex([local, workbook]).apply(edge) is None
    assert edge.target == "Other!B4"


def test_copy_proof_does_not_merge_a_missing_sheet_with_a_different_physical_sheet(tmp_path):
    formulas = [
        ("Plan!H6", "Masse!C5", ["Maße!C5"]),
        ("Plan!I6", "MAẞE!C5", ["Maße!C5"]),
    ]
    cells = [{"sheet": "Maße", "addr": "C5", "cached_value": "17"}]
    assert value_sources(tmp_path, formulas, cells) == {"Plan!I6": "Maße!C5"}


@pytest.mark.parametrize("name", ["İ6", "ı6", "ſ6", "K6"])
def test_shift_and_scanner_agree_on_which_letters_can_be_a_column(name):
    text = f"{name}+Plan!{name}+E5"
    engine = FormulaEngine()
    master = engine.parse(text, sheet="Ops", addr="AC8")
    shifted = shift_formula(text, 29, 8, 30, 8)
    assert shifted == f"{name}+Plan!{name}+F5"
    assert shift_parsed(
        master, sheet="Ops", from_col=29, from_row=8, to_col=30, to_row=8, sep=",", decimal="."
    ) == engine.parse(shifted, sheet="Ops", addr="AD8")


def test_sheet_case_uses_single_character_equivalence_and_exact_spelling():
    usage = sheet_usage(["ΚΟΣΤΟΣ!C6", "Maße!C6", "Masse!C6"])
    assert usage.sheet_name("κοστοσ") == usage.sheet_name("κοστος") == "ΚΟΣΤΟΣ"
    assert usage.sheet_name("MAẞE") == "Maße"
    assert usage.sheet_name("MASSE") == "Masse"
    for order in (["ΚΟΣΤΟΣ", "κοστος"], ["κοστος", "ΚΟΣΤΟΣ"]):
        usage = sheet_usage([s + "!D6" for s in order])
        assert [usage.sheet_name(s) for s in order] == order
        assert usage.sheet_name("κοστοσ") == "κοστοσ"


@pytest.mark.parametrize("bad", [
    "''!LocalRate", '""!LocalRate', "''!D5", "''!C:D", "C6:''!D6", 'C:""!D', "6:''!7",
    "OFFSET(E5,0,''!LocalRate)",
])
def test_empty_qualifier_suppresses_only_its_operand(bad):
    engine = FormulaEngine()
    parsed = engine.parse(bad + "+F6", sheet="Plan", addr="I18")
    assert parsed.unparsed and parsed.reason == "empty_qualifier"
    assert [e.target for e in parsed.edges if e.target] == ["Plan!F6"]
    assert parsed.ast is parsed.template is None
    moved = shift_parsed(
        parsed, sheet="Plan", from_col=9, from_row=18, to_col=10, to_row=18, sep=",", decimal="."
    )
    assert moved.reason == "empty_qualifier"
    assert [e.target for e in moved.edges if e.target] == ["Plan!G6"]


@pytest.mark.parametrize("stream", [False, True])
def test_only_unverifiable_operands_stop_in_a_combined_expression(tmp_path, stream):
    src = tmp_path / "source/source.xlsx"
    cells = [
        C("C6", "17"), C("D6", "17"), C("F6", "5"),
        C("I18", "56", "SUM(κοστοσ!C6:D6)+Cap+F6"),
        C("I19", "56", "SUM(κοστος!C6:D6)+''!Cap+F6"),
        C("I20", "56", "SUM(ΚΟΣΤΟΣ!C6:D6)+'Plan'!CAP+F6"),
        C("I21", "22", "OFFSET(C6,Maße,Masse)+F6"),
    ]
    build_xlsx(
        src,
        sheets=[S("Plan", cells), S("ΚΟΣΤΟΣ", [C("C6", "17"), C("D6", "17")])],
        defined_names=[
            ("CAP", "$C$6", 0), ("cap", "$D$6", 0),
            ("Maße", "Plan!$C$6"), ("Masse", "+".join(["1"] * 1100)),
        ],
    )
    settings = Settings(
        data_dir=tmp_path / "data", parse_streaming=stream, graph_stream=stream,
        json_stream=stream, _env_file=None,
    )
    Pipeline(settings).run(tmp_path, job_id="mixed", source_filename=src.name)
    stops = (tmp_path / "ir/formula_stops.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in stops] == [
        {"sheet": "Plan", "addr": "I18", "reason": "ambiguous_name", "defined_name": "Cap"},
        {"sheet": "Plan", "addr": "I19", "reason": "empty_qualifier"},
        {"sheet": "Plan", "addr": "I21", "reason": "ast_depth", "defined_name": "Masse"},
    ]
    for address in ("I18", "I19", "I20", "I21"):
        origin = "Plan!" + address
        expected = {origin, "Plan!F6"}
        if address != "I21":
            expected.update({"ΚΟΣΤΟΣ!C6", "ΚΟΣΤΟΣ!D6"})
        if address == "I20":
            expected.add("Plan!C6")
        assert {n.node_id for n in trace_graph(tmp_path, origin=origin).nodes} == expected


@pytest.mark.parametrize("stream", [False, True])
def test_fresh_workbook_json_cannot_certify_an_old_shared_table(tmp_path, stream):
    src = tmp_path / "source/source.xlsx"
    build_xlsx(src, sheets=[S("Ops", [
        C("Z6", "17"), C("AA6", "17"),
        C("AC6", "17", "SUM('Ops'!Z:'Ops'!Z)", shared_si=1, shared_ref="AC6:AD6"),
        C("AD6", "17", shared_si=1), C("AE6", "18", "AD6+1"),
    ])])
    settings = Settings(data_dir=tmp_path / "data", parse_streaming=stream, _env_file=None)
    parse_workbook(src, tmp_path, settings)
    raw = tmp_path / "raw"
    path = raw / "cells.parquet"
    assert not raw_needs_reparse(raw)
    rows = read_parquet(path)
    assert rows[3]["formula_raw"] == "SUM('Ops'!AA:'Ops'!AA)"
    rows[3]["formula_raw"] = rows[2]["formula_raw"]
    write_cells_parquet(path, rows)
    assert raw_needs_reparse(raw)
    write_cells_parquet(path, rows[:2])
    assert raw_needs_reparse(raw)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("position", [2047, 2048])
def test_shared_name_and_explicit_cell_across_batches(tmp_path, stream, position):
    src = tmp_path / "source/source.xlsx"
    cells = [C(index_to_col(i + 100) + "1", str(i)) for i in range(position - 5)]
    cells += [
        C("C5", "17"), C("E5", "5"), C("F5", "6"), C("IG6", "17"),
        C("AC8", "22", "İ6+E5", shared_si=1, shared_ref="AC8:AD8"),
        C("AD8", "23", shared_si=1), C("AE8", "23", "İ6+F5"), C("AF8", "23", "IG6+F5"),
    ]
    build_xlsx(src, sheets=[S("Ops", cells)], defined_names=[("İ6", "Ops!$C$5")])
    settings = Settings(
        data_dir=tmp_path / "data", parse_streaming=stream, graph_stream=stream,
        json_stream=stream, _env_file=None,
    )
    Pipeline(settings).run(tmp_path, job_id="shared", source_filename=src.name)
    for stage in ("raw", "ir"):
        rows = read_parquet(tmp_path / stage / "cells.parquet")
        assert rows[position - 1]["addr"] == "AC8"
        assert rows[position]["formula_raw"] == rows[position + 1]["formula_raw"] == "İ6+F5"
        assert rows[position]["cached_value"] == "23"
    links = json.loads((tmp_path / "graph/graph.json").read_bytes())["links"]
    refs = {item["cell"]: item["refs"] for item in links}
    assert refs["Ops!AD8"] == refs["Ops!AE8"] == ["Ops!C5", "Ops!F5"]
    assert refs["Ops!AF8"] == ["Ops!IG6", "Ops!F5"]
    assert {n.addr for n in trace_graph(tmp_path, origin="Ops!AD8").nodes} == {"AD8", "C5", "F5"}
