"""Follow physical copies only while each link preserves the measurement."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.context.test_report_header_units import _JOB, _publish_copy_chain, _ruler, _text
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app


def _read_rows(tmp_path: Path, source: Path, stream: bool, sheet: str, numbers: list[int]):
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    doc = json.loads((dest / "context/context.json").read_bytes())
    rows = {r["row"]: r for b in doc["blocks"] for r in b["rows"] if r["sheet"] == sheet}
    points = {}
    with TestClient(create_app(settings)) as client:
        for i in range(0, len(numbers), 8):
            keys = [rows[n]["row_key"] for n in numbers[i:i + 8]]
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys},
            )
            response.raise_for_status()
            assert not response.json()["truncated"]
            for item in response.json()["observations"]:
                points[item["source"]["cell"]] = item
    return rows, points


@pytest.mark.parametrize("stream", [False, True])
def test_forward_copies_through_a_different_sheet_keep_the_declared_unit(
    tmp_path: Path, stream: bool,
) -> None:
    # Reverse the row order, swap the fields and shift the time axis twice.
    report = [_text("E1", "EUR millions"), *_ruler(4, "B", "EFG"), _text("A4", "Unit")]
    mid = [_text("C1", "тыс. руб."), *_ruler(2, "A", "CDE"), _text("B2", "Ед. изм.")]
    inputs = [*_ruler(8, "C", "FGH"), _text("D8", "Ед. изм.")]
    raw = ["73", "-81", "0"]
    for number, label, unit, precedent in [
        (5, "Closing quote", None, "@7"),
        (6, "Export tariff", None, "@8"),
        (7, "Quoted rate", None, "Mid!#3"),
        (8, "Contract price", None, "Mid!#4"),
        (9, "Total payroll for fiscal year", "USD/FY", None),
        (10, "Monthly payments", "USD thousands/mth", None),
        (11, "Лизинговые платежи за квартал", "руб./кварт.", None),
        (12, "Премия за полугодие", "тыс. руб./полуг.", None),
        (13, "Цена аренды", "руб./кв. м", None),
        (14, "Курс USD/JPY", None, None),
        (15, "Резервный курс", None, "@14"),
        (16, "Расчётный курс", None, "@15"),
        (17, "Fuel, GBP/MWh", None, None),
        (18, "Turbine tariff", None, "@17"),
    ]:
        report.append(_text(f"B{number}", label))
        if unit:
            report.append(_text(f"A{number}", unit))
        for col, src, value in zip("EFG", "CDE", raw, strict=True):
            formula = precedent.replace("@", col).replace("#", src) if precedent else None
            report.append(CellSpec(f"{col}{number}", value, formula=formula))
    for n, label, unit in [(3, "Котировка", "руб./USD"), (4, "Тариф", "USD thousands/barrel")]:
        mid.append(_text(f"A{n}", label))
        inputs.extend([_text(f"C{n + 6}", label), _text(f"D{n + 6}", unit)])
        for col, src, value in zip("CDE", "FGH", raw, strict=True):
            mid.append(CellSpec(f"{col}{n}", value, formula=f"Inputs!{src}{n + 6}"))
            inputs.append(CellSpec(f"{src}{n + 6}", value))
    source = build_xlsx(tmp_path / "forward.xlsx", sheets=[
        SheetSpec("Report", report), SheetSpec("Mid", mid), SheetSpec("Inputs", inputs),
    ])
    rows, points = _read_rows(tmp_path, source, stream, "Report", list(range(5, 19)))
    for n, kind, code, factor, per in [
        (5, "ratio", None, None, None), (6, "price", "USD", 1000, "barrel"),
        (7, "ratio", None, None, None), (8, "price", "USD", 1000, "barrel"),
        (9, "money", "USD", 1, None), (10, "money", "USD", 1000, None),
        (11, "money", "RUB", 1, None), (12, "money", "RUB", 1000, None),
        (13, "price", "RUB", 1, "кв. м"), (14, "ratio", None, None, None),
        (15, "ratio", None, None, None), (16, "ratio", None, None, None),
        (17, "price", "GBP", 1, "MWh"), (18, "price", "GBP", 1, "MWh"),
    ]:
        assert rows[n]["hints"]["unit"] == kind, n
        assert rows[n]["hints"]["unit_per"] == per, n
        expected = [str(int(value) * (factor or 1)) for value in raw]
        assert rows[n]["series"][0]["normalized_values"] == expected, n
        for col, value, normalized in zip("EFG", raw, expected, strict=True):
            point = points[f"{col}{n}"]
            assert (point["value"], point["normalized_value"]) == (value, normalized)
            assert (point["unit"]["kind"], point["unit"]["currency"]) == (kind, code)
            assert point["scale_factor"] == factor


@pytest.mark.parametrize("stream", [False, True])
def test_copy_checks_each_hop_and_each_physical_period(tmp_path: Path, stream: bool) -> None:
    cells = [*_ruler(2, "A", "CDE"), _text("B2", "Ед. изм.")]
    raw = ["83", "-87", "0"]
    for n, label, unit, formula, style in [
        (3, "Котировка", "руб./USD", None, None),
        (4, "Тариф", "тыс. долл./т", None, None),
        (5, "Применяемый курс", None, "@3", None),
        (6, "Курс на конец года", None, "@5", None),
        (7, "Стоимость поставки", None, "@4", 1),
        (8, "Данные поставки", None, "@7", None),
        (9, "Оплата", "EUR", "@5", None),
        (10, "Оплата по договору", None, "@9", None),
        (11, "Ставка", None, "@3", 2),
        (12, "Показатель ставки", None, "@11", None),
        (13, "Итог", None, "@4+0", None),
        (14, "Итог справочно", None, "@13", None),
        (15, "Заявка", None, "@4", None),
        (16, "Заявка на дату", None, "@15", None),
        (17, "Курс сделки", "USD/EUR", "@18", None),
        (18, "Расчёт", None, "@17", None),
        (19, "Сводный расчёт", None, "@18", None),
        (20, "Опорное значение", None, "@4", None),
        (21, "Оценка", None, "@20", None),
        (22, "Ведомость", None, "@4", 3),
        (23, "Выписка", None, "@22", None),
        (26, "Price list", None, "@4", 4),
        (27, "Contract tariff", None, "@26", None),
        (28, "Rounded display", None, "@4", 5),
        (29, "Delivered price", None, "@28", None),
    ]:
        cells.append(_text(f"A{n}", label))
        if unit:
            cells.append(_text(f"B{n}", unit))
        for col, value in zip("CDE", raw, strict=True):
            if n in (15, 16):
                value = "72"  # Matches the immediate copy, but not the origin.
            if n == 20:
                value = None  # Equal endpoints do not prove the missing hop.
            cells.append(CellSpec(
                f"{col}{n}", value, formula=formula.replace("@", col) if formula else None,
                style=style,
            ))
    for n in (24, 25):
        cells.extend([
            _text(f"A{n}", f"Дополнительные данные {n}"),
            CellSpec(f"C{n}", "83", formula="C5" if n == 24 else "C24"),
            CellSpec(f"D{n}", "-87", formula=None if n == 24 else "D24"),
            CellSpec(f"E{n}", "83", formula="C4" if n == 24 else "E24"),
        ])
    source = build_xlsx(
        tmp_path / "mixed.xlsx", sheets=[SheetSpec("Ledger", cells)],
        cell_xfs=[0, 164, 9, 165, 166, 167],
        num_formats={164: '0" EUR"', 165: "0.00;0.00%;0.00", 166: '0;0" GBP";0', 167: "0,"},
    )
    blocked = [8, 10, 12, 14, 16, 18, 19, 21, 29]
    rows, points = _read_rows(tmp_path, source, stream, "Ledger", [6, 23, 25, 27, *blocked])
    for col in "CDE":
        assert points[f"{col}6"]["unit"]["kind"] == "ratio"
        for n in blocked:
            assert rows[n]["hints"]["unit"] not in ("ratio", "price")
            assert points[f"{col}{n}"]["unit"]["kind"] not in ("ratio", "price"), (n, col)
    for n in (23, 27):
        assert rows[n]["normalized_values"] == ["83000", "-87", "0"]
        assert [points[f"{col}{n}"]["unit"]["kind"] for col in "CDE"] == ["price", None, "price"]
    assert rows[25]["normalized_values"] == ["83", "-87", "83000"]
    assert [points[f"{col}25"]["unit"]["kind"] for col in "CDE"] == ["ratio", None, "price"]
    assert points["E25"]["normalized_value"] == "83000"
