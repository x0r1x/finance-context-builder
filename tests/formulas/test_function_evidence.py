from __future__ import annotations

import json
import zlib
from dataclasses import asdict, replace

import pytest

from finance_context.excel.a1 import parse_addr
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.function_evidence import Control, function_evidence
from finance_context.formulas.models import IrCell


def _cell(formula, *, sheet="Sales", addr="H4", locale="en", cache="7"):
    engine = FormulaEngine(locale)
    parsed = engine.parse(formula, sheet=sheet, addr=addr)
    col, row = parse_addr(addr)
    return IrCell(
        sheet,
        row,
        col,
        addr,
        formula_raw=formula,
        unparsed=parsed.unparsed,
        ast_json=json.dumps(parsed.ast) if parsed.ast else None,
        cached_value=cache,
        cache_type="n" if cache is not None else None,
    )


def _inspect(cell, facts=None, version="v1"):
    # In-memory compressed AST and reloaded plain IR must give identical evidence.
    saved = IrCell(**json.loads(json.dumps(asdict(cell))))
    if cell.ast_json:
        cell = replace(cell, ast_json=zlib.compress(cell.ast_json.encode()))
    result = function_evidence(cell, version=version, values=facts or {})
    assert result == function_evidence(saved, version=version, values=facts or {})
    assert (result.cached_value, result.cache_type) == (saved.cached_value, saved.cache_type)
    return result


@pytest.mark.parametrize("shift", [False, True])
def test_fn1_same_destination(shift):
    cell = _cell("FIXED($B4,2)")
    if shift:
        master = FormulaEngine().parse("FIXED($B3,2)", sheet="Sales", addr="G3")
        parsed = shift_parsed(
            master, sheet="Sales", from_col=7, from_row=3, to_col=8, to_row=4, sep=",", decimal="."
        )
        assert parsed.ast == json.loads(cell.ast_json)
        cell = replace(cell, ast_json=json.dumps(parsed.ast))
    got = _inspect(cell)
    assert (got.source, got.version, got.function) == ("Sales!H4", "v1", "FIXED")
    assert [(o.at, o.kind, o.target) for o in got.static] == [((0,), "ref", "Sales!B4")]
    assert got.path == (0, 1) and got.gap is None and got.control is None
    missing = _inspect(cell, version=None)
    assert (
        missing.static == got.static and missing.path is None and missing.gap == "missing_version"
    )
    assert _inspect(cell, version="v2") == replace(got, version="v2")


@pytest.mark.parametrize("tail, valid", [("2,0", True), ("2,0,A1", False)])
def test_fn2_arity(tail, valid):
    got = _inspect(_cell(f"FIXED(A1,{tail})"))
    assert got.arity_ok is valid
    assert got.path == ((0, 1, 2) if valid else None)
    assert got.gap == (None if valid else "invalid_arity")
    assert [(o.at, o.target) for o in got.static] == (
        [((0,), "Sales!A1")] if valid else [((0,), "Sales!A1"), ((3,), "Sales!A1")]
    )


def test_fn2_empty_text_is_not_an_omitted_slot():
    empty = _cell('FIXED(A1,"",0)')
    assert _inspect(empty).slots == ("ref", "str", "num")
    skipped = replace(empty, formula_raw="FIXED(A1,,0)", unparsed=True, ast_json=None)
    assert _inspect(skipped).gap == "unparsed"
    # B03 contract example. The base parser cannot supply a skipped slot yet.
    tree = json.loads(empty.ast_json)
    tree["args"][1] = {"op": "missing"}
    got = _inspect(replace(skipped, unparsed=False, ast_json=json.dumps(tree)))
    assert got.slots == ("ref", "missing", "num") and got.arity_ok is True
    tree["args"][0] = {"op": "missing"}
    assert _inspect(replace(empty, ast_json=json.dumps(tree))).gap == "missing_argument"


@pytest.mark.parametrize("flag, chosen", [(True, 1), (False, 2), (None, None)])
def test_fn3_equal_branches(flag, chosen):
    cell = _cell("IF(A1,B1,C1)")
    facts = {"Sales!B1": 7, "Sales!C1": 7}
    if flag is not None:
        facts["Sales!A1"] = flag
    got = _inspect(cell, facts)
    assert [(o.at, o.target) for o in got.static] == [
        ((0,), "Sales!A1"),
        ((1,), "Sales!B1"),
        ((2,), "Sales!C1"),
    ]
    assert got.path == ((0, chosen) if chosen else None)
    assert got.gap == ("unknown_condition" if chosen is None else None)
    assert got.control is None


@pytest.mark.parametrize("external", [False, True])
def test_fn4_equal_cache(external):
    operand = "'[Book.xlsx]Sales'!B1" if external else "B1"
    got = _inspect(_cell(f"SUM({operand})"), {"Sales!B1": 7})
    assert got.cached_value == "7" and got.control is None
    assert [(o.kind, o.target) for o in got.static] == [
        ("external", "[Book.xlsx]Sales!B1") if external else ("ref", "Sales!B1")
    ]
    assert got.path == (None if external else (0,))
    assert got.gap == ("external" if external else None)


@pytest.mark.parametrize(
    "span, damaged, other, target",
    [
        ("$1048575:$1048576", "1048576:#REF!", "F7", "1048575:1048576"),
        ("$XFC:XFD", "$XFC:#REF!", "G6", "XFC:XFD"),
    ],
)
def test_fn5_local_damage(span, damaged, other, target):
    valid = _inspect(_cell(f"SUM({span})+{other}"))
    assert [(o.kind, o.target) for o in valid.static] == [
        ("range", "Sales!" + target),
        ("ref", "Sales!" + other),
    ]
    assert valid.path == (0, 1) and valid.gap is None
    raw = _cell(f"SUM({damaged})+{other}")
    lost = _inspect(replace(raw, unparsed=True, ast_json=None))
    assert lost.gap == "unparsed" and lost.path is None and not lost.static
    # A normalized B03 error operand must preserve the independent term.
    local = _cell(f"SUM(#REF!)+{other}")
    got = _inspect(replace(raw, ast_json=local.ast_json, unparsed=False))
    assert got.gap == "#REF!" and got.path is None
    assert [(o.at, o.kind, o.target) for o in got.static] == [
        ((0, 0), "err", None),
        ((1,), "ref", "Sales!" + other),
    ]
    assert got.control is None


_WEIGHTED = "SUMPRODUCT(B1:B2,C1:C2)/SUM(C1:C2)"


@pytest.mark.parametrize("price, weighted, simple", [(7, "7", "7"), (11, "10", "9")])
def test_fn6_two_different_controls(price, weighted, simple):
    facts = {"Sales!B1": 7, "Sales!B2": price, "Sales!C1": 1, "Sales!C2": 3}
    got = _inspect(_cell(_WEIGHTED, cache=weighted), facts)
    assert got.function == "/" and got.slots == ("SUMPRODUCT", "SUM")
    assert got.control == Control(weighted, "matches")
    assert [(o.at, o.target) for o in got.static] == [
        ((0, 0), "Sales!B1:B2"),
        ((0, 1), "Sales!C1:C2"),
        ((1, 0), "Sales!C1:C2"),
    ]
    mean = _inspect(_cell("AVERAGE(B1:B2)", cache=simple), facts)
    assert mean.control == Control(simple, "matches")
    assert len(mean.static) == 1 and mean.static[0].target == "Sales!B1:B2"


@pytest.mark.parametrize("cache, state", [("9", "mismatch"), (None, "absent"), ("0", "mismatch")])
def test_fn6_preserves_cache(cache, state):
    facts = {"Sales!B1": 7, "Sales!B2": 11, "Sales!C1": 1, "Sales!C2": 3}
    cell = _cell(_WEIGHTED, cache=cache)
    assert _inspect(cell, facts).control == Control("10", state)
    assert _inspect(replace(cell, cache_type="str", cached_value="10"), facts).control == Control(
        "10", "non_numeric"
    )


def test_fn6_no_proof_for_zero_missing_or_wrong_denominator():
    facts = {"Sales!B1": 7, "Sales!B2": 11, "Sales!C1": 1, "Sales!C2": -1}
    got = _inspect(_cell(_WEIGHTED), facts)
    assert got.gap == "zero_denominator" and got.control is None
    facts.pop("Sales!C2")
    missing = _inspect(_cell(_WEIGHTED), facts)
    assert missing.gap == "incomplete_weights" and missing.control is None
    facts.update({"Sales!C2": 3, "Sales!D1": 1, "Sales!D2": 3})
    swapped = _inspect(_cell("SUMPRODUCT(B1:B2,C1:C2)/SUM(D1:D2)"), facts)
    assert swapped.gap == "unverified_weights" and swapped.control is None
    assert swapped.static[-1].target == "Sales!D1:D2"


def test_fn3_inactive_external_branch_does_not_block_the_local_path():
    cell = _cell("IF(A1,B1,[1]Sales!B1)")
    local = _inspect(cell, {"Sales!A1": True})
    foreign = _inspect(cell, {"Sales!A1": False})
    assert local.static == foreign.static and local.static[2].gap == "external"
    assert local.path == (0, 1) and local.gap is None
    assert foreign.path is None and foreign.gap == "external"


@pytest.mark.parametrize(
    "span, other, dc, dr",
    [
        ("A1048575:A1048576", "F6", 0, 1),
        ("$XFC:XFD", "F6", 1, 0),
    ],
)
def test_fn5_shift_beyond_grid_is_local(span, other, dc, dr):
    master = FormulaEngine().parse(f"SUM({span})+{other}", sheet="Sales", addr="H4")
    shifted = shift_parsed(
        master,
        sheet="Sales",
        from_col=8,
        from_row=4,
        to_col=8 + dc,
        to_row=4 + dr,
        sep=",",
        decimal=".",
    )
    cell = _cell("SUM(#REF!)+G6" if dc else "SUM(#REF!)+F7", addr="I4" if dc else "H5")
    got = _inspect(replace(cell, ast_json=json.dumps(shifted.ast)))
    assert got.static[0].target is None and got.gap in ("invalid_reference", "#REF!")
    assert got.static[1].target == ("Sales!G6" if dc else "Sales!F7")
    assert got.path is None


def test_transfer_transposed_ru_new_origin_and_order():
    cell = _cell("IF(J12;K12;I12)", sheet="Платежи", addr="N12", locale="ru")
    facts = {"Платежи!I12": 7, "Платежи!K12": 7, "Платежи!J12": False}
    got = _inspect(cell, facts)
    assert got.path == (0, 2) and got.static[2].target == "Платежи!I12"
    assert _inspect(cell, {**facts, "Платежи!J12": "False"}).gap == "unknown_condition"
    mean = _cell(
        "SUMPRODUCT(K9:L9;K8:L8)/SUM(K8:L8)", sheet="Счёт", addr="Q8", locale="ru", cache="13"
    )
    values = {"Счёт!K9": 11, "Счёт!L9": 17, "Счёт!K8": 2, "Счёт!L8": 1}
    assert _inspect(mean, values).control == Control("13", "matches")
    values["Счёт!K8"] = True
    assert _inspect(mean, values).gap == "incomplete_weights"


@pytest.mark.parametrize(
    "prices, weights, denominator",
    [
        ("$B$1:$B$2", "C1:C2", "$C$1:$C$2"),
        ("B$1:$B2", "$C1:C$2", "C$1:$C2"),
        ("'Sales'!$B1:B$2", "Sales!C1:C2", "C1:C2"),
        ("B1:B2", "C1:C2", "'Sales'!$C1:$C2"),
    ],
)
def test_fn6_range_identity_across_anchor_and_sheet_spellings(prices, weights, denominator):
    facts = {
        "Sales!B1": 7,
        "Sales!B2": 11,
        "Sales!C1": 1,
        "Sales!C2": 3,
        "Other!C1": 1,
        "Other!C2": 3,
    }
    mean = _inspect(_cell(f"AVERAGE({prices})", cache="9"), facts)
    assert mean.control == Control("9", "matches")
    assert mean.static[0].target == "Sales!B1:B2"

    def weighted(divisor):
        formula = f"SUMPRODUCT({prices},{weights})/SUM({divisor})"
        return _inspect(_cell(formula, cache="10"), facts)

    good = weighted(denominator)
    assert good.control == Control("10", "matches") and good.gap is None
    assert [(o.at, o.target) for o in good.static] == [
        ((0, 0), "Sales!B1:B2"),
        ((0, 1), "Sales!C1:C2"),
        ((1, 0), "Sales!C1:C2"),
    ]
    other = weighted("Other!C1:C2")
    assert other.gap == "unverified_weights" and other.control is None
    assert other.static[-1].target == "Other!C1:C2"
    assert weighted(denominator) == good


@pytest.mark.parametrize("bad", ["1_0", "１０", "10 ", "1e+_1"])
def test_fn6_only_numeric_cache_syntax_can_match(bad):
    facts = {"Sales!B1": 7, "Sales!B2": 11, "Sales!C1": 1, "Sales!C2": 3}
    cell = _cell(_WEIGHTED, cache="1.0E+1")
    valid = _inspect(cell, facts)
    assert valid.control == Control("10", "matches")
    changed = _inspect(replace(cell, cached_value=bad), facts)
    assert changed == replace(valid, cached_value=bad, control=Control("10", "non_numeric"))
    assert _inspect(cell, facts) == valid


def test_fn3_local_names_keep_scope_without_resolving_from_equal_values():
    cell = _cell("IF(A1,'Север'!Тариф,'Юг'!Тариф)")
    facts = {"Север!Тариф": 7, "Юг!Тариф": 7}
    unknown = _inspect(cell, facts)
    assert [(o.at, o.target) for o in unknown.static] == [
        ((0,), "Sales!A1"),
        ((1,), "Север!Тариф"),
        ((2,), "Юг!Тариф"),
    ]
    assert unknown.path is None and unknown.gap == "unknown_condition"
    for flag in (True, False):
        active = _inspect(cell, {**facts, "Sales!A1": flag})
        assert active.static == unknown.static and active.gap == "unresolved_name"
        assert active.path is None and active.control is None
    local = _cell("IF(A1,B1,'Юг'!Тариф)")
    assert _inspect(local, {"Sales!A1": True}).path == (0, 1)
    assert _inspect(local, {"Sales!A1": False}).gap == "unresolved_name"


def test_fn5_lost_tree_is_not_a_failed_parse_or_an_independent_operand():
    cell = _cell("F7+SUM(#REF!)")
    known = _inspect(cell, {"Sales!F7": 7})
    assert known.static[0].target == "Sales!F7" and known.gap == "#REF!"
    released = replace(cell, ast_json=None)
    missing = _inspect(released, {"Sales!F7": 7})
    assert missing.gap == "missing_ast"
    failed = _inspect(replace(released, unparsed=True))
    assert failed.gap == "unparsed"
    for result in (missing, failed):
        assert not result.static and result.path is None and result.control is None
        assert result.cached_value == "7"
    assert _inspect(cell, {"Sales!F7": 7}) == known


def test_fn6_transfer_from_qualified_horizontal_ranges():
    cell = _cell(
        "SUMPRODUCT('План цен'!K$8:M$8;'Веса'!$K9:$M9)/SUM(Веса!K9:M9)",
        sheet="Итог",
        addr="Q21",
        locale="ru",
        cache="12",
    )
    facts = {
        "План цен!K8": 6,
        "План цен!L8": 15,
        "План цен!M8": 12,
        "Веса!K9": 1,
        "Веса!L9": 2,
        "Веса!M9": 1,
    }
    got = _inspect(cell, facts)
    assert got.control == Control("12", "matches")
    assert [o.target for o in got.static] == ["План цен!K8:M8", "Веса!K9:M9", "Веса!K9:M9"]
    del facts["Веса!L9"]
    missing = _inspect(cell, {**facts, "Итог!L9": 2})
    assert missing.control is None and missing.gap == "incomplete_weights"


@pytest.mark.parametrize("divisor", ["C1:C2,0", "SUM(C1:C2)", "C2:C1", "C1:C3"])
def test_fn6_denominator_requires_one_direct_range_in_order(divisor):
    facts = {"Sales!B1": 7, "Sales!B2": 11, "Sales!C1": 1, "Sales!C2": 3, "Sales!C3": 0}
    formula = f"SUMPRODUCT(B1:B2,C1:C2)/SUM({divisor})"
    got = _inspect(_cell(formula, cache="10"), facts)
    assert got.control is None and got.gap == "unverified_weights"


def test_fn6_anchors_still_matter_when_the_formula_moves():
    engine = FormulaEngine()
    formula = "SUMPRODUCT(B1:B2,C1:C2)/SUM($C$1:$C$2)"
    facts = {"Sales!B1": 7, "Sales!B2": 11, "Sales!C1": 1, "Sales!C2": 3}
    assert _inspect(_cell(formula, cache="10"), facts).control == Control("10", "matches")
    shifted = shift_parsed(
        engine.parse(formula, sheet="Sales", addr="H4"),
        sheet="Sales",
        from_col=8,
        from_row=4,
        to_col=8,
        to_row=6,
        sep=",",
        decimal=".",
    )
    moved = _cell("SUMPRODUCT(B3:B4,C3:C4)/SUM($C$1:$C$2)", addr="H6", cache="10")
    assert shifted.ast == json.loads(moved.ast_json)
    facts.update({"Sales!B3": 7, "Sales!B4": 11, "Sales!C3": 1, "Sales!C4": 3})
    got = _inspect(moved, facts)
    assert [o.target for o in got.static] == ["Sales!B3:B4", "Sales!C3:C4", "Sales!C1:C2"]
    assert got.gap == "unverified_weights" and got.control is None
