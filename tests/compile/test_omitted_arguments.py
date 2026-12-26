"""Пустая позиция аргумента сохраняет место и не порождает ссылок."""

import pytest
from tests.helpers.parquet import load_parquet
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.excel import parse_workbook
from finance_context.formulas import compile_workbook
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.names import resolve_defined_name_edges
from finance_context.settings import Settings


@pytest.mark.parametrize(
    "locale,formula,ops,targets",
    [
        ("en", "=IF(A1,B1,)", ["ref", "ref", "missing"], ["A1", "B1"]),
        ("en", "=IF(A1,B1,C1)", ["ref"] * 3, ["A1", "B1", "C1"]),
        ("en", "=SUM(A1,B1,C1,)", ["ref"] * 3 + ["missing"], ["A1", "B1", "C1"]),
        ("en", "=ROUND(B1,)", ["ref", "missing"], ["B1"]),
        ("en", "=INDEX(B1:C5,,1)", ["range", "missing", "num"], ["B1:C5"]),
        ("en", "=PMT(A1,B1,,C1)", ["ref", "ref", "missing", "ref"], ["A1", "B1", "C1"]),
        ("en", "=_xlfn.IFNA(A1,)", ["ref", "missing"], ["A1"]),
        ("en", "=Custom(A1,B1)", ["ref", "ref"], ["A1", "B1"]),
        ("ru", "=СУММ(A1;;C1;)", ["ref", "missing", "ref", "missing"], ["A1", "C1"]),
        ("ru", "=ГПР(A1;B1:C5;2;)", ["ref", "range", "num", "missing"], ["A1", "B1:C5"]),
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


@pytest.mark.parametrize(
    "locale,text",
    [
        ("en", "=IF(A1,B1,C1,)"),
        ("en", "=_xlfn.if(A1,,C1,D1)"),
        ("en", "=IFERROR(A1,B1,)"),
        ("en", "=VLOOKUP(A1,B1:C5,2,FALSE,)"),
        ("en", "=ROUND(A1,0,)"),
        ("en", "=ABS(B1,)"),
        ("en", "=IFNA(A1,B1,)"),
        ("en", "=_xlfn.IFNA(A1,B1,)"),
        ("en", "=HLOOKUP(A1,B1:C5,1,FALSE,)"),
        ("en", "=IF(A1,ROUND(B1,0,),C1)"),
        ("en", "=IF(A1,B1,C1,IF(A1,,B1))"),
        ("en", "=IFERROR(IF(B1,C1,),A1,C1)"),
        ("en", "=ABS(IF(B1,C1,),A1)"),
        ("en", "=ROUND(A1,SUM(C1,,B1),0)"),
        ("en", "=IF(A1,B1,C1,1+Custom(IFERROR(C1,)))"),
        ("ru", "=ЕСЛИ(A1;B1;C1;1+ЕСЛИОШИБКА(C1;))"),
        ("en", "=Custom(A1,)"),
        ("en", "=PMT(A1,)"),
        ("ru", "=ОКРУГЛ(A1;0;)"),
        ("ru", "=ЕСЛИ(A1;B1;C1;)"),
    ],
)
def test_extra_argument_is_not_an_omission(locale, text):
    result = FormulaEngine(locale).parse(text, sheet="План", addr="E1")
    assert result.unparsed and not result.edges


@pytest.mark.parametrize(
    "locale,text",
    [
        ("en", "=IF(A1,IF(A1,B1,C1,D1),)"),
        ("ru", "=ЕСЛИ(A1;;ОКРУГЛ(B1;0;C1))"),
        ("en", "=SUM(ROUND(B1),IF(A1,C1,))"),
        ("ru", "=СУММ(ЕСЛИ(A1;C1;);ОКРУГЛ(B1))"),
        ("en", "=ABS(B1,C1)+IF(A1,B1,)"),
        ("en", "=IF(A1,B1,)+ABS(B1,C1)"),
        ("en", "=IFERROR(-Custom(_xlfn.IFNA(B1))%,)"),
        ("ru", "=ЕСЛИ(A1;B1;)+ВПР(C1;D1:E9;2;0;F1)"),
    ],
)
def test_omission_requires_valid_calls_throughout_the_formula(locale, text):
    parsed = FormulaEngine(locale).parse(text, sheet="Расчёт", addr="G8")
    assert parsed.unparsed and parsed.ast is None and parsed.template is None
    assert not parsed.edges


@pytest.mark.parametrize(
    "locale,text",
    [
        ("en", "=IF(A1,IF(B1,C1),)"),
        ("ru", "=ЕСЛИ(A1;ЕСЛИ(B1;C1;0);)"),
        ("en", "=IF(A1,Custom(B1,C1),)"),
        ("ru", "=СУММ(ЕСЛИ(A1;B1;);ОКРУГЛ(C1;0))"),
        ("en", "=ABS(C1)+IF(A1,B1,)"),
        # Existing formulas without omissions keep their permissive parse.
        ("en", "=IF(A1,ABS(B1,C1),0)"),
        ("ru", '=ЕСЛИ(A1;ОКРУГЛ(B1);C1)&";;"'),
    ],
)
def test_other_calls_keep_their_references(locale, text):
    parsed = FormulaEngine(locale).parse(text, sheet="Расчёт", addr="G8")
    assert not parsed.unparsed
    assert {e.target for e in parsed.edges} == {"Расчёт!A1", "Расчёт!B1", "Расчёт!C1"}


@pytest.mark.parametrize(
    "text",
    [
        "=IF(A1,B1,IF(A1,,B1))",
        "=IFERROR(IF(B1,C1,),A1)",
        "=ABS(IF(B1,C1,))",
        "=SUM(IF(A1,B1,),IFERROR(C1,))",
        "=Custom(1+IFERROR(A1,),B1)",
    ],
)
def test_nested_omissions_do_not_create_missing_slots_in_outer_calls(text):
    result = FormulaEngine().parse(text, sheet="Plan", addr="D1")
    assert not result.unparsed and result.edges


def test_omitted_position_counts_against_modern_variadic_limit():
    for count in (31, 255, 256):
        text = "=SUM(" + "A1," * (count - 1) + ")"
        parsed = FormulaEngine().parse(text, sheet="Plan", addr="C1")
        assert parsed.unparsed == (count > 255)


def test_boolean_literal_does_not_hide_a_declared_or_qualified_name():
    engine = FormulaEngine("ru")
    parsed = engine.parse("=ЕСЛИ(false;;Ставка)", sheet="План", addr="D1")
    assert not parsed.unparsed
    resolve_defined_name_edges(parsed.edges)
    assert [(e.target, e.unresolved) for e in parsed.edges] == [("Ставка", True)]
    parsed = engine.parse("=ЕСЛИ(True;Другой!FALSE;)", sheet="План", addr="D1")
    assert not parsed.unparsed
    resolve_defined_name_edges(
        parsed.edges, [{"name": "TRUE", "sheet": "План", "formula": "$B$2"}]
    )
    assert [(e.target, e.unresolved) for e in parsed.edges] == [
        ("План!B2", False),
        ("Другой!FALSE", True),
    ]


@pytest.mark.parametrize("streaming", [False, True])
def test_compilation_preserves_excel_cache_and_real_precedents(tmp_path, dest, streaming):
    source = tmp_path / "omitted.xlsx"
    sheet = SheetSpec(
        name="Plan",
        cells=[
            CellSpec(addr="A1", value="1"),
            CellSpec(addr="B1", value="37"),
            CellSpec(addr="C1", value="37", formula="=IF(A1,B1,)"),
            CellSpec(addr="D1", value="37", formula="=IF(A1=TRUE,B1,)"),
            CellSpec(addr="E1", value="37", formula="=IF(A1,VLOOKUP(B1,C1:D1,2,FALSE),)"),
            CellSpec(addr="F1", value="37", formula="=IF(A1,B1,C1,)"),
            CellSpec(addr="G1", value="37", formula="=IF(A1,IF(A1,B1,C1,D1),)"),
            CellSpec(addr="H1", value="37", formula="=IF(A1,IF(A1,B1,C1),)"),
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
    for addr in ("F1", "G1"):
        invalid = next(c for c in cells if c["addr"] == addr)
        assert invalid["unparsed"] and invalid["cached_value"] == "37"
        assert not any(e["source"] == f"Plan!{addr}" for e in edges)
    assert {e["target"] for e in edges if e["source"] == "Plan!H1"} == {
        "Plan!A1", "Plan!B1", "Plan!C1"
    }
    assert {e["target"] for e in edges if e["source"] == "Plan!C1"} == {"Plan!A1", "Plan!B1"}
    assert {e["target"] for e in edges if e["source"] == "Plan!D1"} == {"Plan!A1", "Plan!B1"}
    # Compilation expands the short lookup range into its two physical cells.
    assert {e["target"] for e in edges if e["source"] == "Plan!E1"} == {
        "Plan!A1", "Plan!B1", "Plan!C1", "Plan!D1"
    }
