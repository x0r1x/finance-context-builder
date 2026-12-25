"""Пустая позиция аргумента сохраняет место и не порождает ссылок."""

import pytest
from tests.helpers.parquet import load_parquet
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.excel import parse_workbook
from finance_context.formulas import compile_workbook
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.settings import Settings


@pytest.mark.parametrize(
    "locale,formula,ops,targets",
    [
        ("en", "=IF(A1,B1,)", ["ref", "ref", "missing"], ["A1", "B1"]),
        ("en", "=IFERROR(A1,)", ["ref", "missing"], ["A1"]),
        ("en", "=VLOOKUP(A1,B1:C5,2,)", ["ref", "range", "num", "missing"], ["A1", "B1:C5"]),
        ("ru", "=ЕСЛИ(A1;;C1)", ["ref", "missing", "ref"], ["A1", "C1"]),
        ("en", "=IF(,B1,)", ["missing", "ref", "missing"], ["B1"]),
        ("en", "=IF(,,)", ["missing"] * 3, []),
        ("en", '=IF(A1,"",0)', ["ref", "str", "num"], ["A1"]),
        ("en", "=TODAY()", [], []),
    ],
)
def test_omitted_slots(locale, formula, ops, targets):
    result = FormulaEngine(locale).parse(formula, sheet="План", addr="D1")
    assert not result.unparsed
    assert result.ast is not None
    assert [a["op"] for a in result.ast["args"]] == ops
    assert [edge.target for edge in result.edges] == [f"План!{t}" for t in targets]


def test_nested_shared_formula_keeps_separators_and_relative_references():
    parsed = FormulaEngine("en").parse("=IF(A1,,IFERROR(B1,))", sheet="Plan", addr="D1")
    assert parsed.template == "=IF(R[0]C[-3],,IFERROR(R[0]C[-2],))"
    shifted = shift_parsed(
        parsed, sheet="Plan", from_col=4, from_row=1, to_col=5, to_row=2, sep=",", decimal="."
    )
    assert shifted.template == parsed.template
    assert {edge.target for edge in shifted.edges} == {"Plan!B2", "Plan!C2"}


@pytest.mark.parametrize("text", ["=IF(A1,+,)", "=IF(A1,", "=A1,", "={1,,3}", "=SUM(())"])
def test_omissions_do_not_repair_invalid_expressions(text):
    result = FormulaEngine().parse(text, sheet="Plan", addr="D1")
    assert result.unparsed and not result.edges


@pytest.mark.parametrize("streaming", [False, True])
def test_compilation_preserves_excel_cache_and_real_precedents(tmp_path, dest, streaming):
    source = tmp_path / "omitted.xlsx"
    sheet = SheetSpec(
        name="Plan",
        cells=[
            CellSpec(addr="A1", value="1"),
            CellSpec(addr="B1", value="37"),
            CellSpec(addr="C1", value="37", formula="=IF(A1,B1,)"),
        ],
    )
    build_xlsx(source, sheets=[sheet])
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", parse_streaming=streaming)
    parse_workbook(source, dest, settings=settings)
    compile_workbook(dest, settings=settings)
    cells = load_parquet(dest / "ir" / "cells.parquet")
    compiled = next(c for c in cells if c["addr"] == "C1")
    assert compiled["unparsed"] is False
    assert compiled["cached_value"] == "37"
    edges = load_parquet(dest / "ir" / "cell_edges.parquet")
    assert {e["target"] for e in edges if e["source"] == "Plan!C1"} == {"Plan!A1", "Plan!B1"}
