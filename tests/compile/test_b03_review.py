"""Regression cases for formula budgets across compile, shared groups and consumers."""

import json
import sys

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.api.routes.trace import _precedents
from finance_context.app.pipeline import Pipeline
from finance_context.context.observations import build_observations
from finance_context.excel import parse_workbook
from finance_context.excel.a1 import index_to_col
from finance_context.formulas.engine import FormulaEngine
from finance_context.formulas.stage import compile_workbook, ir_is_current
from finance_context.graph.models import GraphDocument
from finance_context.graph.trace import TraceInputs, trace_graph
from finance_context.models.context import ContextDocument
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
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _compile(dest, settings, cells, names=None):
    src = dest / "test.xlsx"
    build_xlsx(src, sheets=[SheetSpec("Plan", cells)], defined_names=names)
    parse_workbook(src, dest, settings)
    compile_workbook(dest, settings=settings)
    return {r["addr"]: r for r in read_parquet(dest / "ir/cells.parquet")}


def test_paths_keep_their_sources_in_graph_and_observations(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    formulas = {
        "D7": "C6" + "+0" * 512,
        "D8": "(" * 65 + "C6" + ")" * 65,
        "D9": "D7",
        "D12": "D8",
        "D13": "C6" + "+0" * 511,
        "D14": "(" * 64 + "C6" + ")" * 64,
        "D15": "(" * 65 + "Alpha" + ")" * 65,
        "D16": "(" * 64 + "Bravo" + ")" * 64,
        "D17": "-" * 1100 + "C6",
        "D18": "D17",
        "D19": "1+6",
    }
    cells = [C("B5", "Показатель", type="str"), C("C5", "2034"), C("D5", "2035"), C("E5", "2036")]
    for row in range(6, 20):
        label = "План" if row < 17 else "Контроль"
        cells.extend(
            [
                C(f"B{row}", f"{label} {row}", type="str"),
                C(f"C{row}", "7"),
                C(f"D{row}", "7", formulas.get(f"D{row}")),
                C(f"E{row}", "7"),
            ]
        )
    build_xlsx(
        src,
        sheets=[SheetSpec("Расчёт", cells)],
        defined_names=[("Alpha", "Расчёт!$C$6"), ("Bravo", "Расчёт!$C$6")],
    )
    Pipeline(settings).run(tmp_path, job_id="review", source_filename=src.name)
    ctx = ContextDocument.model_validate_json((tmp_path / "context/context.json").read_bytes())
    graph = GraphDocument.model_validate_json((tmp_path / "graph/graph.json").read_bytes())
    links = {link.cell: link for link in graph.links}
    for row in (7, 8, 13, 14, 15, 16):
        link = links[f"Расчёт!D{row}"]
        assert link.refs == ["Расчёт!C6"]
        assert link.formula_class == "rollforward"
    assert links["Расчёт!D19"].formula_class == "hardcoded"
    assert links["Расчёт!D17"].formula_class is None
    assert links["Расчёт!D17"].refs == []
    assert _stops(tmp_path) == [{"sheet": "Расчёт", "addr": "D17", "reason": "ast_depth"}]
    doc = build_observations(
        ctx,
        graph.links,
        q="План",
        limit=100,
        precedent_depth=4,
        precedents=_precedents(tmp_path, TraceInputs.capture(tmp_path, tmp_path), 0),
    )
    by_addr = {item.source.cell: item for item in doc.observations}
    assert {a for a in by_addr if a.startswith("D")} == {f"D{n}" for n in range(6, 17)}
    for row, via in [(9, 7), (12, 8)]:
        addr = f"D{row}"
        trace = trace_graph(tmp_path, origin=f"Расчёт!{addr}")
        assert [n.addr for n in trace.nodes] == [addr, f"D{via}", "C6"]
        assert [p.cell for p in by_addr[addr].formula.precedents] == [f"D{via}", "C6"]
        assert by_addr[addr].formula.formula_class == "same_period"
        assert by_addr[f"D{via}"].formula.formula_class == "rollforward"
        assert by_addr[addr].value == "7"

    # D17 stops and D18 depends on it. Check the published values without
    # requesting a complete dependency walk through either formula.
    controls = build_observations(ctx, graph.links, q="Контроль", limit=100, precedent_depth=0)
    control = {item.source.cell: item for item in controls.observations}
    assert {a for a in control if a.startswith("D")} == {"D17", "D18", "D19"}
    assert links["Расчёт!D18"].refs == ["Расчёт!D17"]
    assert control["D17"].formula.formula_class is None
    assert control["D18"].formula.formula_class == "same_period"
    assert control["D19"].formula.formula_class == "hardcoded"
    for addr in ("D17", "D18", "D19"):
        assert control[addr].value == "7"
        assert control[addr].formula.text == formulas[addr]


def _shared(formula):
    return [
        C("C9", "7"),
        C("D9", "7", formula, shared_si=1, shared_ref="D9:D10"),
        C("C10", "8"),
        C("D10", "8", shared_si=1),
        C("E10", "9", "C10+1"),
    ]


@pytest.mark.parametrize("size", [32767, 32768, 32769])
def test_shift_length_is_checked_on_the_actual_member(tmp_path, settings, size):
    pad = [C(index_to_col(i) + "1", "1") for i in range(1, 2047)]
    rows = _compile(tmp_path, settings, pad + _shared("C9" + " " * (size - 2)))
    assert [r["addr"] for r in read_parquet(tmp_path / "raw/cells.parquet")][2047] == "D9"
    for addr, length in [("D9", size), ("D10", size + 1)]:
        row = rows[addr]
        assert len(row["formula_raw"]) == length
        assert row["unparsed"] is (length > 32768)
        assert (row["ast_json"] is None) is (length > 32768)
    assert [(s["addr"], s["reason"]) for s in _stops(tmp_path)] == [
        (addr, "length") for addr, n in [("D9", size), ("D10", size + 1)] if n > 32768
    ]
    assert [(e["source"], e["target"]) for e in read_parquet(tmp_path / "ir/edges.parquet")] == [
        (f"Plan!{a}", f"Plan!{t}")
        for a, t in [("D9", "C9"), ("D10", "C10"), ("E10", "C10")]
        if a == "E10" or size + (a == "D10") <= 32768
    ]


def test_container_budget_counts_range_points_lists_and_rows():
    engine = FormulaEngine()

    def parse(text):
        return engine.parse(text, sheet="Data", addr="D2")

    # 1 function + 1 argument list + 2730 * (range + start + end).
    args = ",".join(["A1:B1"] * 2730)
    assert len(parse(f"SUM({args})").edges) == 2730
    assert parse(f"SUM({args},C1)").reason == "ast_nodes"
    assert parse(f"SUM({args},C1:D1)").reason == "ast_nodes"
    for expr, depth in [("A1:B1", 2), ("SUM(A1)", 3), ("{1}", 4), ("SUM({1%})", 7)]:
        assert not parse("-" * (768 - depth) + expr).unparsed
        assert parse("-" * (769 - depth) + expr).reason == "ast_depth"


def test_bad_shared_numeric_references_are_local(tmp_path, settings):
    limits = (sys.getrecursionlimit(), sys.get_int_max_str_digits())
    cells = [C("C9", "7"), C("C10", "8")]
    for col, formula in enumerate(
        (
            "A" + "9" * 4301,
            "SUM($1:" + "9" * 4300 + ")",
            "SUM(A1:A" + "9" * 4299 + ")",
            "A" + "9" * 4300,
        ),
        4,
    ):
        letter = index_to_col(col)
        cells.extend(
            [
                C(letter + "9", "7", formula, shared_si=col, shared_ref=f"{letter}9:{letter}10"),
                C(letter + "10", "8", shared_si=col),
            ]
        )
    cells.append(C("H10", "9", "C10+1"))
    rows = _compile(tmp_path, settings, cells)
    assert (sys.getrecursionlimit(), sys.get_int_max_str_digits()) == limits
    assert {s["addr"] for s in _stops(tmp_path)} == {
        col + row for col in "DEFG" for row in ("9", "10")
    }
    for s in _stops(tmp_path):
        row = rows[s["addr"]]
        assert s["reason"] == "address"
        assert row["cached_value"] == ("7" if s["addr"].endswith("9") else "8")
        assert row["unparsed"]
        assert row["formula_raw"] and row["ast_json"] is None
    assert [e["source"] for e in read_parquet(tmp_path / "ir/edges.parquet")] == ["Plan!H10"]
    assert rows["H10"]["cached_value"] == "9" and not rows["H10"]["unparsed"]


def test_shift_of_range_end_checks_grid(tmp_path, settings):
    rows = _compile(tmp_path, settings, _shared("SUM(A1:A1048576)"))
    assert not rows["D9"]["unparsed"] and rows["D10"]["unparsed"]
    assert rows["D10"]["cached_value"] == "8" and rows["E10"]["cached_value"] == "9"
    assert _stops(tmp_path) == [{"sheet": "Plan", "addr": "D10", "reason": "address"}]
    assert not any(e["source"] == "Plan!D10" for e in read_parquet(tmp_path / "ir/edges.parquet"))


def test_defined_name_limit_and_required_diagnostics(tmp_path, settings):
    cells = [
        C("C6", "7"),
        C("D7", "7", "Cap"),
        C("D8", "8", "Cap+1"),
        C("D9", "7", "Good"),
        C("D10", "7", "Missing"),
    ]
    names = [("Cap", "Plan!$C$6" + "+0" * 16384), ("Good", "Plan!$C$6")]
    _compile(tmp_path, settings, cells, names)
    assert _stops(tmp_path) == [
        {"sheet": "Plan", "addr": a, "defined_name": "Cap", "reason": "length"}
        for a in ("D7", "D8")
    ]
    edges = read_parquet(tmp_path / "ir/edges.parquet")
    assert [(e["target"], e["unresolved"]) for e in edges] == [
        ("Cap", True),
        ("Cap", True),
        ("Plan!C6", False),
        ("Missing", True),
    ]
    assert ir_is_current(tmp_path)
    path = tmp_path / "ir/formula_stops.jsonl"
    original = path.read_bytes()
    path.write_bytes(original.replace(b"Cap", b"Tax"))
    assert not ir_is_current(tmp_path)
    path.unlink()
    assert not ir_is_current(tmp_path)
    compile_workbook(tmp_path, settings=settings)
    assert path.read_bytes() == original and ir_is_current(tmp_path)


def test_row_range_and_cached_name_diagnostics(tmp_path, settings):
    cells = _shared("SUM($1:9)") + [C("H9", "7", "Ставка"), C("H10", "7", "Ставка")]
    rows = _compile(tmp_path, settings, cells, [("Ставка", "Plan!$C$9" + "+0" * 1100)])
    assert rows["D10"]["formula_raw"] == "SUM($1:10)"
    assert json.loads(rows["D10"]["ast_json"])["args"][0]["end"]["row"] == 10
    assert _stops(tmp_path) == [
        {"sheet": "Plan", "addr": a, "defined_name": "Ставка", "reason": "ast_depth"}
        for a in ("H9", "H10")
    ]


def test_diagnostics_required_on_ir_reuse(tmp_path, settings):
    src = tmp_path / "source/source.xlsx"
    build_xlsx(src, sheets=[SheetSpec("Data", [C("A4", "0", "1+"), C("B4", "1", "1")])])
    pipeline = Pipeline(settings)
    pipeline.run(tmp_path, job_id="cache", source_filename=src.name)
    stops = tmp_path / "ir/formula_stops.jsonl"
    original = stops.read_bytes()
    assert ir_is_current(tmp_path)
    stops.unlink()
    assert not ir_is_current(tmp_path)
    # Exercise IR reuse independently of the earlier finished-document shortcut.
    (tmp_path / "context/context.json").unlink()
    pipeline.run(tmp_path, job_id="cache", source_filename=src.name)
    assert ir_is_current(tmp_path)
    assert stops.read_bytes() == original
    stamp = tmp_path / "ir/compile.json"
    data = json.loads(stamp.read_text())
    data.pop("stops_sha256")
    stamp.write_text(json.dumps(data))
    assert not ir_is_current(tmp_path)


def test_horizontal_shift_can_shrink_an_oversized_master(tmp_path, settings):
    # A member before its master is valid after AA -> Z, even in the same chunk.
    cells = [
        # Varied values keep the synthetic XML below the ordinary zip ratio limit.
        *(C(index_to_col(i) + "1", str(i * i)) for i in range(1, 75)),
        C("Z4", "4"),
        C("AA4", "5"),
        C("AC4", "4", shared_si=2),
        C("AD4", "5", "AA4" + " " * 32766, shared_si=2, shared_ref="AC4:AD4"),
    ]
    rows = _compile(tmp_path, settings, cells)
    assert _stops(tmp_path) == [{"sheet": "Plan", "addr": "AD4", "reason": "length"}]
    assert not rows["AC4"]["unparsed"]
    assert rows["AC4"]["formula_raw"] == "Z4" + " " * 32766
    assert [e["target"] for e in read_parquet(tmp_path / "ir/edges.parquet")] == ["Plan!Z4"]
