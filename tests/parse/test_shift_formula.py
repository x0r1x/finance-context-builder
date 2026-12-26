from __future__ import annotations

import pytest

from finance_context.excel.a1 import shift_formula


@pytest.mark.parametrize(
    ("formula", "shifted"),
    [
        ("LOG10(A1)", "LOG10(B2)"),
        ("_xlfn.LOG10(A1)", "_xlfn.LOG10(B2)"),
        ("ATAN2(A1,B1)", "ATAN2(B2,C2)"),
        ("DEC2HEX(A1)", "DEC2HEX(B2)"),
        ("Table1[Col]+A1", "Table1[Col]+B2"),
        ("Rate1*A1", "Rate1*B2"),
        ("Rate_A1+A1", "Rate_A1+B2"),
        ("1E5*A1", "1E5*B2"),
        ("XFE1+A1", "XFE1+B2"),
        ("Table1[Q1]+A1", "Table1[Q1]+B2"),
        ("Table1[[#This Row],[FY2025]]*A1", "Table1[[#This Row],[FY2025]]*B2"),
        ("'A1 Plan'!Rate1+A1", "'A1 Plan'!Rate1+B2"),
        ("SUM('Q1 2025'!A:A)+A1", "SUM('Q1 2025'!B:B)+B2"),
    ],
)
def test_shift_moves_cells_and_keeps_names_that_look_like_cells(
    formula: str, shifted: str
) -> None:
    assert shift_formula(formula, 2, 2, 3, 3) == shifted


@pytest.mark.parametrize(
    ("formula", "shifted"),
    [
        ("$A$1+A1", "$A$1+B2"),
        ("A$1+$A1", "B$1+$A2"),
        ("SUM(A1:B2)", "SUM(B2:C3)"),
        ("Лист1!A1+'My Sheet'!B2", "Лист1!B2+'My Sheet'!C3"),
        ("Q1_план!A1", "Q1_план!B2"),
        ("[1]Sheet!A1", "[1]Sheet!B2"),
        ("'It''s'!A1", "'It''s'!B2"),
        ("SUM('Q1 2025'!A1:'Q1 2025'!B1)", "SUM('Q1 2025'!B2:'Q1 2025'!C2)"),
        ('IF(A1>0,"A1",B1)', 'IF(B2>0,"A1",C2)'),
    ],
)
def test_shift_keeps_moving_real_references(formula: str, shifted: str) -> None:
    assert shift_formula(formula, 2, 2, 3, 3) == shifted


@pytest.mark.parametrize(
    ("formula", "shifted"),
    [
        ("SUM($Z:AA,B:$D,$C:$C)", "SUM($Z:AC,D:$D,$C:$C)"),
        ("SUM(3:$5,$2:7,$1:$1)", "SUM(6:$5,$2:10,$1:$1)"),
        ("SUM(Q1!C:C,План!4:5,C3:D$4)", "SUM(Q1!E:E,План!7:8,E6:F$4)"),
        ("SUM([1]Q1!$A:B,'[2]O''Brien'!1:2)", "SUM([1]Q1!$A:D,'[2]O''Brien'!4:5)"),
        ('IF(A1,"C:C ""3:3""",SUM(C:C))', 'IF(C4,"C:C ""3:3""",SUM(E:E))'),
        ("SUM(Table1[[C:C]:[3:3]],C:C)", "SUM(Table1[[C:C]:[3:3]],E:E)"),
        ("SUM(Table1[Cost'] C:C],D:D)", "SUM(Table1[Cost'] C:C],F:F)"),
        ("SUM(XFE:A,A:XFE,0:2,2:1048577)", "SUM(XFE:A,A:XFE,0:2,2:1048577)"),
        ("SUM(Rate_A:B,A:B.Налог,A:C!A:A)", "SUM(Rate_A:B,A:B.Налог,A:C!C:C)"),
        ("SUM(A : B,1 : $4,LOG10(A1))", "SUM(C : D,4 : $4,LOG10(C4))"),
    ],
)
def test_shared_formula_moves_only_whole_axis_references(formula: str, shifted: str) -> None:
    assert shift_formula(formula, 2, 2, 4, 5) == shifted


def test_shared_formula_moves_backwards_with_independent_anchors() -> None:
    assert shift_formula("SUM(AA:$AB,$2:5,D7)", 4, 5, 2, 2) == "SUM(Y:$AB,$2:2,B4)"


@pytest.mark.parametrize("separator", [":", " :", ": ", " : "])
@pytest.mark.parametrize(
    ("endpoint", "shifted"),
    [("C$2", "D$2"), ("$C$2", "$C$2"), ("$C2", "$C3"), ("C2", "D3"),
     ("Long_Name", "Long_Name"), ("XFE", "XFE"), ("C.План", "C.План")],
)
def test_axis_match_does_not_consume_part_of_a_cell_or_name(
    separator: str, endpoint: str, shifted: str
) -> None:
    formula = f"SUM(Net{separator}{endpoint})+SUM(План!C:C)"
    assert shift_formula(formula, 2, 2, 3, 3) == f"SUM(Net{separator}{shifted})+SUM(План!D:D)"
