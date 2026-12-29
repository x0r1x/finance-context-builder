"""External operands in defined names and direct dynamic formulas have different edges."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.names import NameIndex
from finance_context.formulas.stage import ir_is_current
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet

_REMOTE = "OFFSET([1]Plan!$B$5,0,0)"


@pytest.mark.parametrize("stream", [False, True], ids=["loaded", "stream"])
def test_external_definition_reaches_ir_and_graph(tmp_path, stream):
    definitions = {
        "RemoteOffset": _REMOTE,
        "RemoteTax": "[1]!TaxRate",
        "RemoteCell": "[1]Plan!$B$5",
        "Курс": """IF(1,-OFFSET('[2]O''Brien план'!$F$8:$F$9,0,0)%,C6)""",
        "TaxRate": "Calc!$B$5",
        "LocalOffset": "OFFSET(Calc!$B$5,0,0)",
        "TextOnly": 'LEN("[1]Plan!$B$5")',
        "QuotedText": 'LEN("Ставка ""[1]!TaxRate""")',
        "Deleted": "[1]Plan!#REF!",
        "TooDeep": _REMOTE + "+0" * 766,
    }
    source = tmp_path / "source/source.xlsx"
    cells = [
        C("B5", "77"),
        C("C6", "5"),
        *(
            C(f"E{n}", "77" if name == "TaxRate" else "6", name)
            for n, name in enumerate(definitions, 11)
        ),
        C("AA25", "6", _REMOTE),
        C("AA26", "6", "[1]!TaxRate"),
        C("AA27", "6", "OFFSET([1]!TaxRate,0,0)"),
        C("AA28", "6", "TooDeep+C6"),
        C("AA29", "6", "C6+1"),
        C("AA30", "6", "RemoteOffset"),
    ]
    build_xlsx(source, sheets=[SheetSpec("Calc", cells)], defined_names=list(definitions.items()))
    settings = Settings(
        data_dir=tmp_path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        _env_file=None,
    )
    Pipeline(settings).run(tmp_path, job_id="external", source_filename=source.name)
    ir = tmp_path / "ir"
    rows = {r["addr"]: r for r in read_parquet(ir / "cells.parquet")}
    edges = read_parquet(ir / "edges.parquet")
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    links = {link["cell"]: link for link in graph["links"]}
    expected = {
        "Calc!E11": _REMOTE,
        "Calc!E12": "[1]!TaxRate",
        "Calc!E13": "[1]Plan!$B$5",
        "Calc!E14": definitions["Курс"],
        "Calc!AA26": "[1]!TaxRate",
        "Calc!AA30": _REMOTE,
    }
    for table in (edges, read_parquet(tmp_path / "graph/edges.parquet")):
        remote = [e for e in table if e["kind"] == "external"]
        assert len(remote) == len(expected)
        assert {e["source"]: e["target"] for e in remote} == expected
    assert all(not e["unresolved"] for e in edges if e["kind"] == "external")
    assert set(graph["external"]["ids"]) == set(expected)
    for cell, target in expected.items():
        assert links[cell]["refs"] == [target]
        assert cell not in graph["unresolved"]["ids"]
    for addr in ("AA25", "AA27"):
        assert [(e["kind"], e["target"]) for e in edges if e["source"] == f"Calc!{addr}"] == [
            ("dynamic", None)
        ]
    assert set(graph["dynamic"]["ids"]) == {"Calc!AA25", "Calc!AA27"}
    assert links["Calc!E15"]["refs"] == ["Calc!B5"]
    assert rows["E15"]["cached_value"] == "77"
    assert links["Calc!AA29"]["refs"] == ["Calc!C6"]
    for i in range(16, 20):
        assert links[f"Calc!E{i}"]["refs"] == [rows[f"E{i}"]["formula_raw"]]
    assert rows["E11"]["cached_value"] == rows["E20"]["cached_value"] == "6"
    assert {a for a, row in rows.items() if row["unparsed"]} == {"E20", "AA28"}
    assert links["Calc!AA28"]["refs"] == ["TooDeep", "Calc!C6"]
    assert [json.loads(line) for line in (ir / "formula_stops.jsonl").read_text().splitlines()] == [
        {"sheet": "Calc", "addr": a, "defined_name": "TooDeep", "reason": "ast_depth"}
        for a in ("E20", "AA28")
    ]
    assert ir_is_current(tmp_path)


@pytest.mark.parametrize("text", ["[1]!TaxRate", "[17]Plan!TaxRate", "[2]!Ставка_НДС"])
def test_external_name_keeps_its_qualifier(text):
    parsed = FormulaEngine().parse(text, sheet="Calc", addr="F12")
    assert parsed.template == "=" + text
    assert parsed.ast["op"] == "name" and parsed.ast["external"] == text[1 : text.index("]")]
    (edge,) = parsed.edges
    assert (edge.kind, edge.target, edge.unresolved) == ("external", text, False)


def test_definition_budgets_apply_before_classification():
    # OFFSET contributes three levels and five containers. SUM adds two containers.
    full = "SUM(" + _REMOTE + ",0" * 8185 + ")"
    for text, reason in [
        (_REMOTE + "+0" * 765, None),
        (_REMOTE + "+0" * 766, "ast_depth"),
        (full, None),
        (full[:-1] + ",0)", "ast_nodes"),
        ("(" * 127 + _REMOTE + ")" * 127, None),
        ("(" * 128 + _REMOTE + ")" * 128, "nesting"),
        (_REMOTE.ljust(32768), None),
        (_REMOTE.ljust(32769), "length"),
        (_REMOTE + "+", "syntax"),
    ]:
        index = NameIndex([{"name": "Alias", "formula": text}])
        (edge,) = FormulaEngine().parse("Alias", sheet="Ops", addr="Y7").edges
        assert index.apply(edge) == reason
        if reason is None:
            assert (edge.kind, edge.target, edge.unresolved) == ("external", text, False)
        else:
            assert (edge.kind, edge.target, edge.unresolved) == ("ref", "Alias", True)


@pytest.mark.parametrize(
    "definition, external",
    [
        ("OFFSET('[3]'!TaxRate,1,0)", True),
        ("_xlfn.INDIRECT(IF(C6,[7]!Курс,0))", True),
        ('OFFSET([4]Data!B2,0,LEN("#REF!"))', True),
        ('INDIRECT("[4]Data!B2")', False),
        ('OFFSET(B2,0,LEN("""[4]Data!B2"""))', False),
        ("OFFSET('[3]Data'!#REF!,1,0)", False),
    ],
)
def test_dynamic_edges_do_not_classify_the_definition(definition, external):
    engine = FormulaEngine()
    direct = engine.parse(definition, sheet="Stats", addr="AB11")
    assert [(e.kind, e.target) for e in direct.edges] == [("dynamic", None)]
    index = NameIndex([{"name": "Alias", "formula": "=" + definition}])
    (edge,) = engine.parse("Alias", sheet="Stats", addr="AC11").edges
    assert index.apply(edge) is None
    if external:
        assert (edge.kind, edge.target, edge.unresolved) == ("external", definition, False)
    else:
        assert (edge.kind, edge.target, edge.unresolved) == ("ref", "Alias", True)


@pytest.mark.parametrize("bad", ["[]!TaxRate", "'[]'!TaxRate", "[1]!", "[1]!TaxRate+"])
def test_malformed_external_reference_never_binds_to_a_local_name(bad):
    parsed = FormulaEngine().parse(bad, sheet="Calc", addr="G11")
    assert parsed.reason == "syntax" and not parsed.edges


@pytest.mark.parametrize(
    "text",
    [
        "[2]!$G$12",
        "'[2]'!G12",
        "[9]!xfd1048576",
        "[2]G12",
        "[3]!A1:$Z$22",
        "'[4]'!$D:G",
        "[2]!1:8",
        "OFFSET([2]!A1,0,1)",
        "SUM('[5]Plan'!A1:'[5]'!B2)",
    ],
)
def test_coordinate_requires_an_external_sheet(text):
    result = FormulaEngine().parse(text, sheet="Ops", addr="M9")
    assert result.reason == "syntax" and result.unparsed
    assert result.ast is result.template is None and not result.edges


@pytest.mark.parametrize("stream", [False, True], ids=["loaded", "stream"])
def test_external_book_alone_only_qualifies_names(tmp_path, stream):
    src = tmp_path / "source/source.xlsx"
    formulas = {
        "N7": "[2]!$G$12",
        "N8": "[2]!TaxRate",
        "N9": "[2]Rates!$G$12",
        "N10": "'[5]O''Brien План'!$C$3:D8",
        "N11": "OFFSET('[2]'!$G$12,0,1)",
        "N12": "OFFSET([2]Rates!$G$12,0,1)",
        "N13": 'LEN("""[2]!$G$12""")',
        "N14": "BadAlias",
        "N15": "TaxRate",
        "N16": "[2]!XFE6",
        "N17": "'[7]'!A1048577",
        "N18": "SUM([2]Rates!$G:H)",
        "N19": "[2]!G12_ставка",
    }
    cells = [C("G12", "9")]
    cells.extend(C(addr, str(i), expr) for i, (addr, expr) in enumerate(formulas.items(), 61))
    build_xlsx(
        src,
        sheets=[SheetSpec("Ops", cells)],
        defined_names=[("TaxRate", "Ops!$G$12"), ("BadAlias", "[2]!$G$12")],
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        _env_file=None,
    )
    Pipeline(settings).run(tmp_path, job_id="names", source_filename=src.name)
    ir = tmp_path / "ir"
    rows = {r["addr"]: r for r in read_parquet(ir / "cells.parquet")}
    assert {a for a, r in rows.items() if r["unparsed"]} == {"N7", "N11", "N14"}
    assert rows["N7"]["cached_value"] == "61" and rows["N11"]["cached_value"] == "65"
    assert [json.loads(line) for line in (ir / "formula_stops.jsonl").read_text().splitlines()] == [
        {"sheet": "Ops", "addr": "N7", "reason": "syntax"},
        {"sheet": "Ops", "addr": "N11", "reason": "syntax"},
        {"sheet": "Ops", "addr": "N14", "reason": "syntax", "defined_name": "BadAlias"},
    ]
    expected = {
        "Ops!N8": "[2]!TaxRate",
        "Ops!N9": "[2]Rates!G12",
        "Ops!N10": "[5]O'Brien План!C3:D8",
        "Ops!N16": "[2]!XFE6",
        "Ops!N17": "[7]!A1048577",
        "Ops!N18": "[2]Rates!G:H",
        "Ops!N19": "[2]!G12_ставка",
    }
    for path in ("ir/edges.parquet", "graph/edges.parquet"):
        edges = read_parquet(tmp_path / path)
        assert not any(e["source"] in {"Ops!N7", "Ops!N11"} for e in edges)
        external = [e for e in edges if e["kind"] == "external"]
        assert {e["source"]: e["target"] for e in external} == expected
        assert all(e["unresolved"] == path.startswith("graph/") for e in external)
    graph = json.loads((tmp_path / "graph/graph.json").read_bytes())
    assert set(graph["external"]["ids"]) == set(expected)
    assert graph["unresolved"]["ids"] == ["Ops!N14"]
    assert graph["dynamic"]["ids"] == ["Ops!N12"]
    links = {link["cell"]: link for link in graph["links"]}
    for cell, target in expected.items():
        assert links[cell]["refs"] == [target]
    assert links["Ops!N15"]["refs"] == ["Ops!G12"]
    assert links["Ops!N14"]["refs"] == ["BadAlias"]
    for addr in ("N7", "N11", "N12", "N13"):
        assert links["Ops!" + addr]["refs"] == []
    md = (tmp_path / "graph/graph.md").read_text()
    assert "[2]Ops!" not in md
    assert "| Ops!N7 |  |  |  | [2]!$G$12 |  |" in md
    assert all(target in md for target in expected.values())
    assert ir_is_current(tmp_path)
