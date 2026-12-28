"""Formula limits apply to one cell, including shared formulas and graph evidence."""

import json
import sys
from pathlib import Path

import pytest
from tests.helpers.parquet import load_parquet
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel import parse_workbook
from finance_context.formulas import compile_workbook
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.models import ParsedFormula
from finance_context.settings import Settings


def _shift(parsed: ParsedFormula) -> ParsedFormula:
    return shift_parsed(
        parsed, sheet="Data", from_col=3, from_row=1, to_col=3, to_row=2, sep=",", decimal="."
    )


def _assert_stopped(parsed: ParsedFormula, reason: str) -> None:
    assert parsed.unparsed
    assert parsed.ast is None
    assert parsed.template is None
    assert parsed.edges == []
    assert parsed.reason == reason


@pytest.mark.parametrize("stream", [False, True])
def test_long_if_is_local_and_cannot_prove_a_copy(tmp_path: Path, stream: bool) -> None:
    # Both conditions are true. Even an unused branch must pass the bounds check.
    total = "+".join(["B1"] * 1100)
    formulas = {
        "C1": f"IF(A1=A2,{total},B1)",
        "D1": f"IF(A1=A2,B1,{total})",
        "E1": f"IF({total}>0,B1,0)",
        "F1": "IF(A1=A2,B1,)",
        "G1": "IF(A1=A2,B1,0)",
    }
    caches = {"C1": "2200", "D1": "2", "E1": "2", "F1": "0", "G1": "2"}
    cells = [
        CellSpec("A1", "План", type="str"),
        CellSpec("A2", "План", type="str"),
        CellSpec("B1", "2"),
        *(CellSpec(addr, caches[addr], formula) for addr, formula in formulas.items()),
    ]
    dest = tmp_path / "out"
    source = dest / "source" / "source.xlsx"
    build_xlsx(source, sheets=[SheetSpec("Итог", cells)])
    settings = Settings(
        data_dir=tmp_path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        _env_file=None,
    )
    before = sys.getrecursionlimit()
    Pipeline(settings).run(dest, job_id="synthetic", source_filename=source.name)
    assert sys.getrecursionlimit() == before
    ir = dest / "ir"
    rows = {row["addr"]: row for row in load_parquet(ir / "cells.parquet")}
    assert len(rows) == len(cells)
    for addr, formula in formulas.items():
        row = rows[addr]
        assert row["formula_raw"] == formula
        assert row["cached_value"] == caches[addr]
        assert row["unparsed"] is (addr != "G1")
        if addr != "G1":
            assert row["formula_template"] is None
            assert row["ast_json"] is None
    assert rows["G1"]["formula_template"] == "=IF(R[0]C[-6]=R[1]C[-6],R[0]C[-5],0)"
    assert json.loads(rows["G1"]["ast_json"])["name"] == "IF"
    for name in ("edges", "cell_edges"):
        edges = load_parquet(ir / f"{name}.parquet")
        assert sorted((e["source"], e["target"]) for e in edges) == [
            ("Итог!G1", f"Итог!{addr}") for addr in ("A1", "A2", "B1")
        ]
    graph = json.loads((dest / "graph/graph.json").read_text())
    links = {link["cell"]: link for link in graph["links"]}
    assert links["Итог!G1"]["value_source_cell"] == "Итог!B1"
    for addr in ("C1", "D1", "E1", "F1"):
        link = links.get(f"Итог!{addr}", {})
        assert not link.get("refs")
        assert not link.get("value_source_cell")
    stops = [json.loads(line) for line in (ir / "formula_stops.jsonl").read_text().splitlines()]
    assert stops == [
        {"sheet": "Итог", "addr": addr, "reason": "syntax" if addr == "F1" else "ast_depth"}
        for addr in ("C1", "D1", "E1", "F1")
    ]


@pytest.mark.parametrize("count", [511, 512, 513, 767, 768, 769])
def test_depth_limit_before_shift_edges_render_and_json(count: int) -> None:
    formula = "+".join(["A1"] * count)
    parsed = FormulaEngine().parse(formula, sheet="Data", addr="C1")
    shifted = _shift(parsed)
    if count > 768:
        _assert_stopped(parsed, "ast_depth")
        _assert_stopped(shifted, "ast_depth")
        return
    for row, result in enumerate((parsed, shifted), 1):
        assert not result.unparsed
        assert [(e.source, e.target) for e in result.edges] == [
            (f"Data!C{row}", f"Data!A{row}")
        ] * count
        assert result.template == "=" + "+".join(["R[0]C[-2]"] * count)
        tree = json.loads(json.dumps(result.ast))
        for _ in range(count - 1):
            assert tree["right"]["row"] == row
            tree = tree["left"]
        assert tree["row"] == row


def test_shift_checks_an_independent_tree_before_copying() -> None:
    ast = {"op": "num", "value": 1}
    for _ in range(1100):
        ast = {"op": "unary", "kind": "-", "expr": ast}
    _assert_stopped(_shift(ParsedFormula(ast, None, False)), "ast_depth")


@pytest.mark.parametrize(
    ("formula", "reason"),
    [
        ("(" * 129 + "B2" + ")" * 129, "nesting"),
        ("SUM(" * 1100 + "A1" + ")" * 1100, "nesting"),
        ("-" * 1100 + "A1", "ast_depth"),
        ("^".join(["2"] * 1100), "ast_depth"),
        ("SUM(" + ",".join(["1"] * 8192) + ")", "ast_nodes"),
        ("{" + ",".join(["1"] * 8192) + "}", "ast_nodes"),
        ('"' + "a" * 32767 + '"', "length"),
        ("A1+1e999", "numeric_overflow"),
        ("IF(A1=A2,B1,C1)+", "syntax"),
        ('A1+"broken', "syntax"),
    ],
    ids=[
        "groups",
        "calls",
        "signs",
        "power",
        "args",
        "array",
        "text",
        "overflow",
        "trailing",
        "quote",
    ],
)
def test_distinct_stops_do_not_leak_edges(formula: str, reason: str) -> None:
    engine = FormulaEngine()
    _assert_stopped(engine.parse(formula, sheet="Data", addr="C1"), reason)
    assert engine.parse("=B1+1", sheet="Data", addr="C1").template == "=R[0]C[-1]+1"


def test_wide_and_nested_at_the_limit_and_localized_control() -> None:
    engine = FormulaEngine()
    for formula in (
        "(" * 64 + "B2" + ")" * 64,
        "(" * 65 + "B2" + ")" * 65,
        "SUM(" * 128 + "B2" + ")" * 128,
        "SUM(" + ",".join(["1"] * 8190) + ")",
        '="' + "a" * 32766 + '"',
    ):
        assert not engine.parse(formula, sheet="Data", addr="C1").unparsed
    # The function's argument list is a serialized container too.
    wide = "SUM(" + ",".join(["1"] * 8191) + ")"
    _assert_stopped(engine.parse(wide, sheet="Data", addr="C1"), "ast_nodes")
    ru = FormulaEngine("ru")
    total = "+".join(["$B7"] * 1100)
    long = ru.parse(f"ЕСЛИ(D7>0;1,5;{total})", sheet="Итог", addr="E7")
    _assert_stopped(long, "ast_depth")
    short = ru.parse("ЕСЛИ(D7>0;1,5;$B7)", sheet="Итог", addr="E7")
    assert short.template == "=ЕСЛИ(R[0]C[-1]>0;1,5;R[0]C2)"
    assert [e.target for e in short.edges] == ["Итог!D7", "Итог!B7"]


@pytest.mark.parametrize("stream", [False, True])
def test_shared_groups_keep_the_reason_and_the_complete_shallow_sum(tmp_path: Path, stream: bool):
    # Same 1100 terms, different shape: the grouped expression fits the depth budget.
    group = "+".join(["B7"] * 100)
    flat = "+".join([group] * 11)
    grouped = "+".join([f"({group})"] * 11)
    source = tmp_path / "shared.xlsx"
    cells = [
        CellSpec("B7", "1"),
        CellSpec("B8", "2"),
        CellSpec("C7", "1100", flat, shared_si=1, shared_ref="C7:C8"),
        CellSpec("C8", "2200", shared_si=1),
        CellSpec("D7", "1100", grouped, shared_si=2, shared_ref="D7:D8"),
        CellSpec("D8", "2200", shared_si=2),
    ]
    build_xlsx(source, sheets=[SheetSpec("Data", cells)])
    dest = tmp_path / "out"
    settings = Settings(parse_streaming=stream, graph_stream=stream, _env_file=None)
    parse_workbook(source, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    ir = dest / "ir"
    rows = {row["addr"]: row for row in load_parquet(ir / "cells.parquet")}
    stops = [json.loads(line) for line in (ir / "formula_stops.jsonl").read_text().splitlines()]
    assert stops == [
        {"sheet": "Data", "addr": addr, "reason": "ast_depth"} for addr in ("C7", "C8")
    ]
    edges = load_parquet(ir / "edges.parquet")
    assert len(edges) == 2200
    for row, cache in ((7, "1100"), (8, "2200")):
        stopped, accepted = rows[f"C{row}"], rows[f"D{row}"]
        assert stopped["unparsed"] and not accepted["unparsed"]
        assert stopped["cached_value"] == accepted["cached_value"] == cache
        assert accepted["formula_raw"] == grouped.replace("B7", f"B{row}")
        assert accepted["formula_template"].count("R[0]C[-2]") == 1100
        assert json.loads(accepted["ast_json"])["op"] == "bin"
        assert [e["target"] for e in edges if e["source"] == f"Data!D{row}"] == [
            f"Data!B{row}"
        ] * 1100


def test_serialization_failure_discards_evidence_and_recompile_clears_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "cache.xlsx"
    cells = [CellSpec("A1", "2"), CellSpec("B1", "2", "A1"), CellSpec("C1", "3", "A1+1")]
    build_xlsx(source, sheets=[SheetSpec("Data", cells)])
    dest = tmp_path / "out"
    parse_workbook(source, dest)
    ir = dest / "ir"
    stops = ir / "formula_stops.jsonl"
    dumps = json.dumps

    def fail_ref(obj, **kwargs):
        if isinstance(obj, dict) and obj.get("op") == "ref":
            raise RecursionError
        return dumps(obj, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("finance_context.formulas.stage.json.dumps", fail_ref)
        compile_workbook(dest)
    assert json.loads(stops.read_text()) == {
        "sheet": "Data",
        "addr": "B1",
        "reason": "serialization",
    }
    rows = {row["addr"]: row for row in load_parquet(ir / "cells.parquet")}
    assert rows["B1"]["cached_value"] == "2"
    assert rows["B1"]["unparsed"]
    assert rows["B1"]["formula_template"] is None and rows["B1"]["ast_json"] is None
    assert not rows["C1"]["unparsed"]
    for name in ("edges", "cell_edges"):
        assert [e["source"] for e in load_parquet(ir / f"{name}.parquet")] == ["Data!C1"]
    compile_workbook(dest)
    assert not stops.exists()
    assert len(load_parquet(ir / "edges.parquet")) == 2


def test_power_and_unary_order_is_preserved() -> None:
    parsed = FormulaEngine().parse("=-+A1%^2^3", sheet="Data", addr="C1")
    assert parsed.template == "=-+R[0]C[-2]%^2^3"
    ast = parsed.ast
    assert ast["right"]["kind"] == "^"
    assert ast["left"]["kind"] == "-"
    assert ast["left"]["expr"]["kind"] == "+"
    assert ast["left"]["expr"]["expr"]["op"] == "percent"
