"""Both ends must identify one sheet before we can publish a range edge."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import index_to_col, shift_formula
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.names import NameIndex
from finance_context.formulas.stage import compile_schema_id, ir_is_current
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet

_OLD_SCHEMA = "09cb24be58b8af844eed237a85507206bf843c39f26c0f9efced86e78a59a9a8"


@pytest.mark.parametrize(
    "body",
    [
        "H9:'[1]Rates'!J11",
        "H9:Rates!J11",
        "Ops!H9:Rates!J11",
        "'[1]Rates'!H9:'[2]Rates'!J11",
        "[1]Rates!H9:[2]Rates!J11",
        "[1]Rates!H9:Rates!J11",
        "[1]Rates!H9:[1]Other!J11",
        "'O''Brien'!$B$5:'O''Brien 2'!C$8",
        "E:'[3]Курс'!$G",
        "Ops!E:USD!G",
        "'[1]Rates'!$9:[2]Rates!11",
        "9:'План 2'!11",
    ],
)
def test_conflicting_endpoints_stop_only_the_bad_range(body):
    text = f"SUM({body})+$F8"
    engine = FormulaEngine()
    master = engine.parse(text, sheet="Ops", addr="Q19")
    moved = shift_parsed(
        master, sheet="Ops", from_col=17, from_row=19, to_col=18, to_row=20, sep=",", decimal="."
    )
    for parsed, target in ((master, "Ops!F8"), (moved, "Ops!F9")):
        assert parsed.unparsed and parsed.reason == "range_qualifier"
        assert parsed.template is parsed.ast is None
        assert [(e.kind, e.target) for e in parsed.edges] == [("ref", target)]


@pytest.mark.parametrize(
    "body, shifted, target",
    [
        ("H9:J11", "I10:K12", "Ops!I10:K12"),
        ("H9:Ops!J11", "I10:Ops!K12", "Ops!I10:K12"),
        ("'[1]Rates'!H9:J11", "'[1]Rates'!I10:K12", "[1]Rates!I10:K12"),
        ("[1]Rates!H9:[1]Rates!J11", "[1]Rates!I10:[1]Rates!K12", "[1]Rates!I10:K12"),
        ("Ops!$E:Ops!G", "Ops!$E:Ops!H", "Ops!E:H"),
        ("'O''Brien'!9:'O''Brien'!$11", "'O''Brien'!10:'O''Brien'!$11", "O'Brien!10:11"),
        ("[2]План!F:'[2]план'!G", "[2]План!G:'[2]план'!H", "[2]План!G:H"),
        ("[1]Q1!$9:[1]Q1!11", "[1]Q1!$9:[1]Q1!12", "[1]Q1!9:12"),
    ],
)
def test_qualified_shift_matches_reparse(body, shifted, target):
    engine = FormulaEngine()
    raw = shift_formula(body, 17, 19, 18, 20)
    assert raw == shifted
    master = engine.parse(body, sheet="Ops", addr="Q19")
    moved = shift_parsed(
        master, sheet="Ops", from_col=17, from_row=19, to_col=18, to_row=20, sep=",", decimal="."
    )
    assert not moved.unparsed
    assert moved == engine.parse(shifted, sheet="Ops", addr="R20")
    (edge,) = moved.edges
    assert edge.target == target
    assert edge.kind == ("external" if target.startswith("[") else "range")
    if "!" in body.split(":")[1]:
        assert moved.ast["end"]["sheet"]
        assert moved.template.count("!") == body.count("!")


@pytest.fixture(params=[False, True], ids=["loaded", "stream"])
def settings(tmp_path, request):
    return Settings(
        data_dir=tmp_path / "data",
        parse_streaming=request.param,
        graph_stream=request.param,
        json_stream=request.param,
        _env_file=None,
    )


def test_mixed_ranges_keep_cache_and_independent_edges_across_chunks(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    bad = "SUM(H9:'[1]Rates'!J11)"
    cells = [C(index_to_col(i + 100) + "1", str(i)) for i in range(2043)]
    cells.extend(
        [
            C("F8", "5"),
            C("G8", "6"),
            C("H9", "2"),
            C("J11", "3"),
            C("Q19", "59", bad + "+F8", shared_si=5, shared_ref="Q19:R19"),
            C("R19", "60", shared_si=5),
            C("S19", "61", bad),
            C("T19", "62", "SUM('[1]Rates'!H9:'[2]Rates'!J11)"),
            C("U19", "63", "SUM(H9:J11)"),
            C("V19", "64", "SUM('[1]Rates'!H9:J11)"),
            C("W19", "65", "Mix+F8"),
            C("X19", "66", "LocalArea"),
            C("Y19", "67", "LEN(\"H9:'[1]Rates'!J11\")"),
            C("Z19", "68", "OFFSET(H9:Rates!J11,0,0)"),
            C("AA19", "69", "SUM([3]Q1!H9:'[3]Q1'!J11)"),
            C("AB19", "70", "SUM(Ops!E:USD!G)+F8", shared_si=6, shared_ref="AB19:AC19"),
            C("AC19", "71", shared_si=6),
            C("AD19", "72", "SUM(Ops!E:Ops!G)", shared_si=7, shared_ref="AD19:AE19"),
            C("AE19", "73", shared_si=7),
        ]
    )
    build_xlsx(
        src,
        sheets=[SheetSpec("Ops", cells)],
        defined_names=[
            ("Mix", "Ops!$H$9:'[1]Rates'!$J$11"),
            ("LocalArea", "Ops!$H$9:Ops!$J$11"),
        ],
    )
    Pipeline(settings).run(tmp_path, job_id="ranges", source_filename=src.name)
    raw = read_parquet(tmp_path / "raw/cells.parquet")
    assert [r["addr"] for r in raw[2047:2049]] == ["Q19", "R19"]
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    assert rows["R19"]["formula_raw"] == "SUM(I9:'[1]Rates'!K11)+G8"
    stopped = {"Q19", "R19", "S19", "T19", "W19", "Z19", "AB19", "AC19"}
    assert {a for a, r in rows.items() if r["unparsed"]} == stopped
    stops = [
        json.loads(line) for line in (tmp_path / "ir/formula_stops.jsonl").read_text().splitlines()
    ]
    assert len(stops) == len(stopped)
    assert {s["addr"] for s in stops} == stopped
    assert all(s["reason"] == "range_qualifier" for s in stops)
    assert [s.get("defined_name") for s in stops if s["addr"] == "W19"] == ["Mix"]
    doc = json.loads((tmp_path / "graph/graph.json").read_bytes())
    links = {item["cell"]: item for item in doc["links"]}
    for i in range(17, 32):
        a = index_to_col(i) + "19"
        assert rows[a]["cached_value"] == str(i + 42)
        if a in stopped:
            assert rows[a]["ast_json"] is rows[a]["formula_template"] is None
            assert links["Ops!" + a]["formula_class"] is None
    assert rows["AC19"]["formula_raw"] == "SUM(Ops!F:USD!H)+G8"
    assert rows["AE19"]["formula_raw"] == "SUM(Ops!F:Ops!H)"
    assert links["Ops!AC19"]["refs"] == ["Ops!G8"]
    assert links["Ops!AE19"]["refs"] == ["Ops!F:H"]
    assert links["Ops!Q19"]["refs"] == ["Ops!F8"]
    assert links["Ops!R19"]["refs"] == ["Ops!G8"]
    assert links["Ops!U19"]["refs"] == links["Ops!X19"]["refs"] == ["Ops!H9:J11"]
    assert links["Ops!W19"]["refs"] == ["Mix", "Ops!F8"]
    assert links["Ops!V19"]["refs"] == ["[1]Rates!H9:J11"]
    assert links["Ops!AA19"]["refs"] == ["[3]Q1!H9:J11"]
    for a in ("S19", "T19", "Y19", "Z19"):
        assert links["Ops!" + a]["refs"] == []
    for path in ("ir/edges.parquet", "ir/cell_edges.parquet", "graph/edges.parquet"):
        for e in read_parquet(tmp_path / path):
            if e["source"].split("!")[-1] in stopped:
                assert e["target"] in {"Ops!F8", "Ops!G8", "Mix", None}
    md = (tmp_path / "graph/graph.md").read_text()
    assert f"| Ops!Q19 |  |  |  | {bad}+F8 | Ops!F8 |" in md
    assert ir_is_current(tmp_path)


def test_upgrade_rejects_previous_formula_ir_without_stage_metadata(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    cells = [
        C("F8", "5"),
        C("G12", "6"),
        C("K17", "9", "OFFSET(G12,0,Cap)+F8"),
        C("K18", "7", "[2]!$G$12"),
        C("K19", "6", "F8+1"),
    ]
    build_xlsx(src, sheets=[SheetSpec("Ops", cells)], defined_names=[("Cap", "1" + "+0" * 800)])
    pipeline = Pipeline(settings)
    pipeline.run(tmp_path, job_id="upgrade", source_filename=src.name)
    stamp = tmp_path / "ir/compile.json"
    data = json.loads(stamp.read_bytes())
    assert ir_is_current(tmp_path)
    # A valid digest of the old compiler's diagnostics is insufficient.
    data["schema_id"] = _OLD_SCHEMA
    stamp.write_text(json.dumps(data))
    (tmp_path / "meta/meta.json").unlink()
    assert not ir_is_current(tmp_path)
    pipeline.run(tmp_path, job_id="upgrade", source_filename=src.name)
    assert ir_is_current(tmp_path)
    assert json.loads(stamp.read_bytes())["schema_id"] == compile_schema_id() != _OLD_SCHEMA
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    assert {a for a, r in rows.items() if r["unparsed"]} == {"K17", "K18"}
    path = tmp_path / "ir/formula_stops.jsonl"
    assert [(s["addr"], s["reason"]) for s in map(json.loads, path.read_text().splitlines())] == [
        ("K17", "ast_depth"),
        ("K18", "syntax"),
    ]
    assert [e["target"] for e in read_parquet(tmp_path / "ir/edges.parquet")] == [
        None,
        "Ops!F8",
        "Ops!F8",
    ]
    previous = stamp.stat().st_mtime_ns
    pipeline.run(tmp_path, job_id="upgrade", source_filename=src.name)
    assert stamp.stat().st_mtime_ns == previous


@pytest.mark.parametrize("sheets", [("Ops", "Резерв"), ("Резерв", "Ops")])
def test_local_definition_uses_its_home_sheet_for_an_implicit_start(sheets):
    index = NameIndex(
        [{"name": "Area", "sheet": sheet, "formula": "$H$9:Ops!$J$11"} for sheet in sheets]
    )
    for sheet in sheets:
        (edge,) = FormulaEngine().parse("Area", sheet=sheet, addr="L15").edges
        reason = index.apply(edge)
        if sheet == "Ops":
            assert reason is None
            assert (edge.kind, edge.target, edge.unresolved) == ("range", "Ops!H9:J11", False)
        else:
            assert reason == "range_qualifier"
            assert edge.unresolved and edge.target == "Area"
