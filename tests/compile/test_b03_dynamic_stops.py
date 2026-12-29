"""A dynamic operand can stop a cell without becoming a static dependency."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel import parse_workbook
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.stage import compile_workbook, ir_is_current
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


@pytest.fixture(params=[False, True], ids=["loaded", "stream"])
def settings(request, tmp_path):
    return Settings(
        data_dir=tmp_path / "data",
        parse_streaming=request.param,
        graph_stream=request.param,
        json_stream=request.param,
        _env_file=None,
    )


def _stops(dest):
    path = dest / "ir/formula_stops.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_dynamic_operands_keep_definition_stops_and_independent_edges(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    formulas = {
        "J13": "BudgetCap+$F$8",
        "J14": "OFFSET($G$12,0,BudgetCap)+$F$8",
        "J15": "OFFSET(BudgetCap,1,0)",
        "J16": "OFFSET(G12,-SUM(budgetcap)%,1)",
        "J17": "_xlfn.INDIRECT(IF(1,OFFSET(G12,0,BudgetCap),0))",
        "J18": 'OFFSET(G12,0,LEN("Код ""BudgetCap"""))',
        "J19": "OFFSET(G12,0,ShortCap)",
        "J20": "OFFSET(G12,0,[2]!BudgetCap)",
        "J21": "OFFSET(G12,0,'План затрат'!BudgetCap)",
        "J22": "F8+1",
        "J23": "OFFSET(G12,0,Missing)",
        "J24": "INDIRECT(Лимит)",
    }
    cells = [C("F8", "5"), C("G12", "9")]
    cells.extend(C(addr, str(i), formula) for i, (addr, formula) in enumerate(formulas.items(), 33))
    plan = [
        C("D7", "2"),
        C("AA19", "11", "OFFSET(D7,0,BudgetCap)"),
        C("AB20", "12", "OFFSET(D7,Лимит,0)+D7"),
        C("AC21", "13", "INDIRECT('План затрат'!Лимит)"),
    ]
    deep = "1" + "+0" * 800
    build_xlsx(
        src,
        sheets=[SheetSpec("Ops", cells), SheetSpec("План затрат", plan)],
        defined_names=[
            ("BudgetCap", deep),
            ("BudgetCap", "$D$7", 1),
            ("ShortCap", "Ops!$F$8"),
            ("Лимит", "1"),
            ("Лимит", deep, 1),
        ],
    )
    Pipeline(settings).run(tmp_path, job_id="caps", source_filename=src.name)
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    expected = [
        {"sheet": "Ops", "addr": a, "defined_name": name, "reason": "ast_depth"}
        for a, name in zip(
            ("J13", "J14", "J15", "J16", "J17"),
            ("BudgetCap", "BudgetCap", "BudgetCap", "budgetcap", "BudgetCap"),
            strict=True,
        )
    ] + [
        {"sheet": "План затрат", "addr": a, "defined_name": name, "reason": "ast_depth"}
        for a, name in (("AB20", "Лимит"), ("AC21", "План затрат!Лимит"))
    ]
    assert _stops(tmp_path) == expected
    assert {a for a, r in rows.items() if r["unparsed"]} == {s["addr"] for s in expected}
    assert ir_is_current(tmp_path)
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    links = {link["cell"]: link for link in graph["links"]}
    for s in expected:
        row = rows[s["addr"]]
        assert row["ast_json"] is row["formula_template"] is None
        link = links[s["sheet"] + "!" + s["addr"]]
        assert link["formula_class"] is None
        assert row["formula_raw"] == link["formula"]
    assert rows["J14"]["cached_value"] == "34" and rows["AB20"]["cached_value"] == "12"
    assert links["Ops!J14"]["refs"] == links["Ops!J22"]["refs"] == ["Ops!F8"]
    assert links["План затрат!AB20"]["refs"] == ["План затрат!D7"]
    dynamic = {"Ops!" + a for a in formulas if a not in {"J13", "J22"}}
    dynamic.update({"План затрат!AA19", "План затрат!AB20", "План затрат!AC21"})
    assert set(graph["dynamic"]["ids"]) == dynamic
    assert graph["unresolved"]["ids"] == ["Ops!J13"]
    assert not graph["external"]["ids"]
    edges = read_parquet(tmp_path / "ir/edges.parquet")
    dynamic_edges = [e for e in edges if e["kind"] == "dynamic"]
    assert sorted(e["source"] for e in dynamic_edges) == sorted(dynamic)
    assert all(e["target"] is None and e["unresolved"] for e in dynamic_edges)
    for table in (edges, read_parquet(tmp_path / "graph/edges.parquet")):
        assert [
            (e["source"], e["target"])
            for e in table
            if e["source"] in dynamic and e["kind"] != "dynamic"
        ] == [("Ops!J14", "Ops!F8"), ("План затрат!AB20", "План затрат!D7")]
    md = (tmp_path / "graph/graph.md").read_text()
    assert f"| Ops!J14 |  |  |  | {formulas['J14']} | Ops!F8 |" in md


def test_definition_limits_once_per_definition_across_cells(tmp_path, settings, monkeypatch):
    src = tmp_path / "limits.xlsx"
    good = "1" + "+0" * 767
    bad = good + "+0"
    repeated = "OFFSET(A1,SUM(" + ",".join(["Cap", "CAP"] * 128) + "),Cap)"
    cells = [
        C("A1", "9"),
        C("B2", "1", repeated, shared_si=1, shared_ref="B2:C2"),
        C("C2", "2", shared_si=1),
        C("D3", "3", "OFFSET(A1,0,Valid)"),
        C("E4", "4", "INDIRECT(Cap)+Cap"),
        C("F5", "5", "OFFSET(A1,Cap,TooLong)"),
        C("G6", "6", "INDIRECT(Invalid)"),
        C("H7", "7", "OFFSET(A1,0,FxWindow)"),
        C("I8", "8", "OFFSET(Valid:Cap,0,0)"),
        C("J9", "9", "OFFSET(A1,0,0,Cap,Invalid)"),
        C("K10", "10", "SUM(Cap:Valid)"),
    ]
    build_xlsx(
        src,
        sheets=[SheetSpec("Plan", cells)],
        defined_names=[
            ("Cap", bad),
            ("Valid", good),
            ("TooLong", "1" + "+0" * 16384),
            ("Invalid", "1+"),
            ("FxWindow", "FxAnchor"),
            ("FxAnchor", bad),
        ],
    )
    parse_workbook(src, tmp_path, settings)
    calls = []
    parse = FormulaEngine.parse

    def counted(self, formula, **kwargs):
        if formula.removeprefix("=") in (good, bad):
            calls.append(formula.removeprefix("="))
        return parse(self, formula, **kwargs)

    monkeypatch.setattr(FormulaEngine, "parse", counted)
    compile_workbook(tmp_path, settings=settings)
    assert sorted(calls) == [good, bad]
    assert [(s["addr"], s["defined_name"], s["reason"]) for s in _stops(tmp_path)] == [
        ("B2", "Cap", "ast_depth"),
        ("C2", "Cap", "ast_depth"),
        ("E4", "Cap", "ast_depth"),
        ("F5", "Cap", "ast_depth"),
        ("F5", "TooLong", "length"),
        ("G6", "Invalid", "syntax"),
        ("I8", "Cap", "ast_depth"),
        ("J9", "Cap", "ast_depth"),
        ("J9", "Invalid", "syntax"),
        ("K10", "Cap", "ast_depth"),
    ]
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    assert rows["C2"]["formula_raw"] == repeated.replace("A1", "B1")
    assert not rows["D3"]["unparsed"] and not rows["H7"]["unparsed"]
