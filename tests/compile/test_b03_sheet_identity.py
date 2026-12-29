"""Range qualifiers must denote one physical sheet in the parsed workbook."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.stage import ir_is_current
from finance_context.graph.trace import trace_graph
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


@pytest.fixture(params=[False, True], ids=["loaded", "stream"])
def settings(tmp_path, request):
    return Settings(
        data_dir=tmp_path / "data",
        parse_streaming=request.param,
        graph_stream=request.param,
        json_stream=request.param,
        _env_file=None,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_physical_sheets_survive_fold_collisions_and_shared_shifts(tmp_path, settings, reverse):
    src = tmp_path / "source/source.xlsx"
    # Equal caches on the two sheets make a value-only comparison insufficient.
    def inputs():
        return [C("C5", "17"), C("D5", "17"), C("E5", "5"), C("F5", "6")]

    first = SheetSpec(
        "Maße",
        inputs() + [
            C("I18", "39", "SUM(C:Masse!D)+E5", shared_si=2, shared_ref="I18:J18"),
            C("J18", "28", shared_si=2),
            C("I19", "39", "SUM('Maße'!C5:'Masse'!D5)+E5"),
            C("I20", "39", "SUM(5:MASSE!5)+E5"),
            C("I21", "39", "SUM(C:MAẞE!D)+E5"),
            C("I22", "39", "SUM(masse!C5:Masse!D5)+E5"),
            C("I23", "39", "SUM(C:D)+E5"),
            C("I24", "39", "Area+E5"),
            C("I25", "39", "Masse!Area+E5"),
            C("I26", "39", "BrokenArea+E5"),
            C("I27", "39", "OFFSET(C:Masse!D,0,0)+E5"),
            C("I28", "6", "E5+1"),
        ],
    )
    second = SheetSpec(
        "Masse",
        inputs() + [C("H12", "39", "SUM(C:Maße!D)+E5"), C("H13", "39", "Area+E5")],
    )
    sheets = [second, first] if reverse else [first, second]
    build_xlsx(
        src,
        sheets=sheets,
        defined_names=[
            ("Area", f"$C$5:'{s.name}'!$D$5", i) for i, s in enumerate(sheets)
        ] + [("BrokenArea", "'Maße'!$C$5:'Masse'!$D$5")],
    )
    Pipeline(settings).run(tmp_path, job_id="sheets", source_filename=src.name)
    rows = {r["sheet"] + "!" + r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    bad = {"Maße!" + a for a in ("I18", "J18", "I19", "I20", "I26", "I27")} | {"Masse!H12"}
    assert {k for k, r in rows.items() if r["unparsed"]} == bad
    stops = (tmp_path / "ir/formula_stops.jsonl").read_text().splitlines()
    assert len(stops) == len(bad)
    assert {
        (s["sheet"] + "!" + s["addr"], s["reason"]) for s in map(json.loads, stops)
    } == {(key, "range_qualifier") for key in bad}
    assert rows["Maße!I18"]["cached_value"] == "39"
    assert rows["Maße!J18"]["formula_raw"] == "SUM(D:Masse!E)+F5"
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    links = {x["cell"]: x for x in graph["links"]}
    for key in bad:
        assert rows[key]["ast_json"] is rows[key]["formula_template"] is None
        assert links[key]["formula_class"] is None
    for path in ("ir/edges.parquet", "ir/cell_edges.parquet", "graph/edges.parquet"):
        for edge in read_parquet(tmp_path / path):
            if edge["source"] in bad:
                assert edge["target"] in {"Maße!E5", "Maße!F5", "Masse!E5", "BrokenArea", None}
    assert links["Maße!I18"]["refs"] == ["Maße!E5"]
    assert links["Maße!J18"]["refs"] == ["Maße!F5"]
    assert links["Maße!I21"]["refs"] == links["Maße!I23"]["refs"] == ["Maße!C:D", "Maße!E5"]
    assert links["Maße!I22"]["refs"] == links["Maße!I25"]["refs"] == ["Masse!C5:D5", "Maße!E5"]
    assert links["Maße!I24"]["refs"] == ["Maße!C5:D5", "Maße!E5"]
    assert links["Masse!H13"]["refs"] == ["Masse!C5:D5", "Masse!E5"]
    assert links["Maße!I28"]["refs"] == ["Maße!E5"]
    assert "| SUM(C:Masse!D)+E5 | Maße!E5 |" in (tmp_path / "graph/graph.md").read_text()
    for key, sources in (
        ("Maße!I18", ["Maße!E5"]),
        ("Masse!H12", ["Masse!E5"]),
        ("Maße!I21", ["Maße!C5", "Maße!D5", "Maße!E5"]),
        ("Maße!I22", ["Masse!C5", "Masse!D5", "Maße!E5"]),
    ):
        trace = trace_graph(tmp_path, origin=key)
        assert {n.node_id for n in trace.nodes} == {key, *sources}
    assert ir_is_current(tmp_path)


def test_exact_names_win_and_ambiguous_aliases_do_not_choose_a_sheet(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    cells = [
        C("D6", "13"),
        C("F9", "14", "SUM(D6:aB!D6)+D6"),
        C("F10", "14", "SUM(D6:AB!D6)+D6"),
        C("F11", "13", "SUM(Ab!D6:Ab!D6)"),
        C("F12", "13", "SUM(aB!D6:aB!D6)"),
    ]
    # Even a hidden sheet without cells is a physical member of the workbook.
    build_xlsx(src, sheets=[SheetSpec("Ab", cells), SheetSpec("aB", [], hidden=True)])
    Pipeline(settings).run(tmp_path, job_id="case", source_filename=src.name)
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    assert {k for k, row in rows.items() if row["unparsed"]} == {"F9", "F10"}
    assert [e["target"] for e in read_parquet(tmp_path / "ir/edges.parquet")] == [
        "Ab!D6", "Ab!D6", "Ab!D6:D6", "aB!D6:D6",
    ]


@pytest.mark.parametrize("first,second", [("Maße", "Masse"), ("Оﬃс", "Оffiс")])
def test_fold_expansion_is_not_evidence_without_a_sheet_index(first, second):
    engine = FormulaEngine()
    for prefix in ("", "[3]"):
        master = engine.parse(
            f"SUM('{prefix}{first}'!$D:'{prefix}{second}'!E)+F6", sheet=first, addr="N9"
        )
        moved = shift_parsed(
            master, sheet=first, from_col=14, from_row=9, to_col=15, to_row=9, sep=",", decimal="."
        )
        for parsed, target in ((master, "F6"), (moved, "G6")):
            assert parsed.unparsed and parsed.reason == "range_qualifier"
            assert [e.target for e in parsed.edges] == [f"{first}!{target}"]


def test_one_qualified_end_and_dynamic_names_follow_their_physical_scope(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    cells = [
        C("D6", "13"),
        C("K12", "15", "OFFSET(D6,Maße!Cap,Masse!Cap)+D6"),
        C("K13", "15", "OFFSET(D6,Masse!Cap,Maße!Cap)+D6"),
        C("K14", "13", "SUM(masse!D6:D6)"),
        C("K15", "13", "RemoteArea"),
        C("K16", "13", "SUM(MAẞE!D6:D6)"),
        C("K17", "13", "masse!D6"),
        C("K18", "13", "MAẞE!D6"),
    ]
    build_xlsx(
        src,
        sheets=[SheetSpec("Maße", cells), SheetSpec("Masse", [C("D6", "13")])],
        defined_names=[
            ("Cap", "1", 0),
            ("Cap", "1" + "+0" * 800, 1),
            ("RemoteArea", "masse!$D$6:Masse!$D$6"),
        ],
    )
    Pipeline(settings).run(tmp_path, job_id="scope", source_filename=src.name)
    stops = (tmp_path / "ir/formula_stops.jsonl").read_text().splitlines()
    assert [(s["addr"], s["defined_name"], s["reason"]) for s in map(json.loads, stops)] == [
        ("K12", "Masse!Cap", "ast_depth"),
        ("K13", "Masse!Cap", "ast_depth"),
    ]
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    refs = {x["cell"]: x["refs"] for x in graph["links"]}
    assert refs["Maße!K12"] == refs["Maße!K13"] == ["Maße!D6"]
    assert refs["Maße!K14"] == refs["Maße!K15"] == ["Masse!D6:D6"]
    assert refs["Maße!K16"] == ["Maße!D6:D6"]
    assert refs["Maße!K17"] == ["Masse!D6"]
    assert refs["Maße!K18"] == ["Maße!D6"]


def test_implicit_end_does_not_turn_a_missing_sheet_into_a_local_one(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    cells = [
        C("A6", "17"),
        C("C6", "3"),
        C("G6", "20", "SUM(Masse!A:A)+C6"),
        C("H6", "20", "SUM(Masse!A:Masse!A)+C6"),
        C("I6", "20", "SUM(Missing!A:A)+C6"),
        C("J6", "20", "SUM(maße!A:A)+C6"),
        C("K6", "20", "SUM(A:MAẞE!A)+C6"),
        C("L6", "20", "Masse!A6+C6"),
        C("M6", "20", "OtherCell+C6"),
    ]
    build_xlsx(src, sheets=[SheetSpec("Maße", cells)], defined_names=[("OtherCell", "Masse!$A$6")])
    Pipeline(settings).run(tmp_path, job_id="aliases", source_filename=src.name)
    rows = read_parquet(tmp_path / "ir/cells.parquet")
    assert {r["addr"] for r in rows if r["unparsed"]} == {"G6", "H6"}
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    refs = {x["cell"]: x["refs"] for x in graph["links"]}
    assert refs["Maße!G6"] == refs["Maße!H6"] == ["Maße!C6"]
    assert refs["Maße!I6"] == ["Missing!A:A", "Maße!C6"]
    assert refs["Maße!J6"] == refs["Maße!K6"] == ["Maße!A:A", "Maße!C6"]
    assert refs["Maße!L6"] == refs["Maße!M6"] == ["Masse!A6", "Maße!C6"]
    for key in ("Maße!L6", "Maße!M6"):
        assert [n.node_id for n in trace_graph(tmp_path, origin=key).nodes] == [key, "Maße!C6"]
