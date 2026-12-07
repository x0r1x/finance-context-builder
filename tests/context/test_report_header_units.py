"""Report-unit scope, from XLSX to published row and observation metadata."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings

_JOB = "a" * 64


def _text(address: str, text: str, **kwargs) -> CellSpec:
    return CellSpec(address, text, type="inlineStr", **kwargs)


def _ruler(row: int, label: str, values: str, *, from_row: int | None = None) -> list[CellSpec]:
    return [
        _text(f"{label}{row}", "Показатель"),
        *[
            CellSpec(f"{col}{row}", str(year), formula=f"{col}{from_row}" if from_row else None)
            for year, col in enumerate(values, start=2023)
        ],
    ]


def _amount(
    row: int, label: str, values: str, name: str, *, style: int | None = None
) -> list[CellSpec]:
    return [
        _text(f"{label}{row}", name),
        *[CellSpec(f"{col}{row}", str(i), style=style) for i, col in enumerate(values, 2)],
    ]


def _workbook(path: Path) -> Path:
    return build_xlsx(
        path,
        cell_xfs=[0, 9, 164],
        num_formats={164: '#,##0,'},
        sheets=[
            SheetSpec("Отчёт", [
                _text("B2", "Ввод финансовой отчётности"),
                _text("E4", "тыс. руб."),
                _text("M4", "RUBm"),
                *_ruler(8, "B", "DEF"),
                _text("C8", "Ед. изм."),
                *_ruler(8, "J", "LMN"),
                *_amount(9, "B", "DEF", "Заём"),
                *_amount(9, "J", "LMN", "Second loan"),
                *_amount(10, "B", "DEF", "Раскрытие с единицей"),
                _text("C10", "млн руб."),
                *_amount(11, "B", "DEF", "Прямые расходы, руб."),
                *_amount(12, "B", "DEF", "Темп роста", style=1),
                *_amount(13, "B", "DEF", "Доля, %"),
                *_amount(14, "B", "DEF", "Резерв"),
                _text("C14", "%"),
                *_amount(15, "B", "DEF", "Масштаб только в формате", style=2),
                *_ruler(18, "B", "DEF", from_row=8),
                *_amount(19, "B", "DEF", "Обязательства"),
                *_amount(20, "B", "DEF", "Другой заём"),
                _text("E23", "млн руб."),
                *_ruler(26, "B", "DEF", from_row=8),
                *_amount(27, "B", "DEF", "Миллионы"),
                *_amount(28, "B", "DEF", "Итого"),
                _text("E30", "руб."),
                *_ruler(32, "B", "DEF", from_row=26),
                *_amount(33, "B", "DEF", "Рубли"),
                *_amount(34, "B", "DEF", "Запас"),
            ]),
            SheetSpec("Противоречие", [
                _text("E1", "тыс. руб."),
                _text("F2", "млн руб."),
                *_ruler(4, "C", "DEF"),
                *_amount(5, "C", "DEF", "Сумма"),
                *_amount(6, "C", "DEF", "Вторая сумма"),
                _text("E8", "тыс. руб."),
                _text("F9", "руб."),
                *_ruler(11, "C", "DEF", from_row=4),
                *_amount(12, "C", "DEF", "Займы с противоречием"),
            ]),
            SheetSpec("English", [
                _text("F3", "RUB'000"),
                *_ruler(6, "B", "DEF"),
                *_amount(7, "B", "DEF", "English loan"),
            ]),
            SheetSpec("Копии оси", [
                _text("F3", "тыс. руб."),
                *_ruler(6, "B", "DEFGH"),
                *_amount(7, "B", "DEFGH", "Первый ряд"),
                *_amount(8, "B", "DEFGH", "Второй ряд"),
                *_ruler(12, "B", "DEFG", from_row=6),
                CellSpec("H12", "2027"),
                *_amount(13, "B", "DEFGH", "Независимое начало"),
                *_amount(14, "B", "DEFGH", "Независимый ряд"),
                _text("B18", "Показатель"),
                *[
                    CellSpec(f"{col}18", str(year), formula=f"English!{col}6")
                    for year, col in enumerate("DEFGH", start=2023)
                ],
                *_amount(19, "B", "DEFGH", "Календарь другого листа"),
                *_amount(20, "B", "DEFGH", "Ещё строка"),
            ]),
            SheetSpec("Нет подписи", [
                *_ruler(7, "B", "DEF"),
                *_amount(8, "B", "DEF", "Соседняя форма"),
                *_amount(9, "B", "DEF", "Другая строка"),
                _text("H3", "млн руб."),
                _text("E4", "RUR"),
                CellSpec("F4", "200000"),
            ]),
        ],
    )


def test_report_header_money_scope_is_published_by_pipeline(tmp_path: Path) -> None:
    data = tmp_path / "data"
    settings = Settings(data_dir=data, embedded_worker=False, _env_file=None)
    dest = data / "sessions" / "local" / "jobs" / _JOB
    source = dest / "source" / "source.xlsx"
    _workbook(source)
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="synthetic.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        row["label"]: row
        for block in published["blocks"] if block["kind"] == "timeline"
        for row in block["rows"] if row["kind"] == "fact"
    }

    for label, unit, currency, factor, value in [
        ("Заём", "money", "RUB", 1000, "2000"),
        ("Second loan", "money", "RUB", 1000000, "2000000"),
        ("English loan", "money", "RUB", 1000, "2000"),
        ("Миллионы", "money", "RUB", 1000000, "2000000"),
        ("Обязательства", "money", "RUB", 1000, "2000"),
        ("Раскрытие с единицей", "money", "RUB", 1000000, "2000000"),
        ("Прямые расходы, руб.", "money", "RUB", 1, "2"),
        ("Сумма", None, None, None, "2"),
        ("Рубли", "money", "RUB", 1, "2"),
        ("Займы с противоречием", None, None, None, "2"),
        ("Масштаб только в формате", None, None, None, "2"),
        ("Первый ряд", "money", "RUB", 1000, "2000"),
        ("Независимое начало", None, None, None, "2"),
        ("Календарь другого листа", None, None, None, "2"),
        ("Соседняя форма", None, None, None, "2"),
    ]:
        row = rows[label]
        assert (row["values"][0], row["normalized_values"][0]) == ("2", value), label
        assert (row["unit"], row["hints"]["currency"], row["scale_factor"]) == (
            unit, currency, factor,
        ), label

    for label in ("Темп роста", "Доля, %", "Резерв"):
        row = rows[label]
        assert (row["unit"], row["hints"]["currency"], row["scale_factor"]) == (
            "rate", None, None,
        ), label

    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": rows["Заём"]["row_key"], "period_id": "2023"},
        )
    assert response.status_code == 200, response.text
    [observation] = response.json()["observations"]
    assert observation["source"]["cell"] == "D9"
    assert observation["unit"]["currency"] == "RUB"
    assert observation["scale_factor"] == 1000
    assert observation["normalized_value"] == "2000"
