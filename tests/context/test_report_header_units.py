"""Report-unit scope, from XLSX to published row and observation metadata."""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.api.etag import json_bytes, strong_etag
from finance_context.api.http import _content_sha256, _schema_id
from finance_context.app.pipeline import Pipeline
from finance_context.context import observations
from finance_context.graph.trace import ObservationInputs
from finance_context.models.observation import ObservationDocument
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir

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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["split_year", "split_q", "mixed", "gap", "hidden",
             "months", "bare", "roman", "missing", "reversed", "shifted", "annual_quarters"]
)
def test_compound_calendar_publication(
    tmp_path: Path, stream: bool, case: str,
) -> None:
    """Сверяем справочник графа и наблюдения с координатами исходной книги."""
    shifted = case == "shifted"
    top = 10 if shifted else 6
    row = top + 3
    cells = [_text(f"B{row}", "Продажи")]
    merges = []
    expected = {}
    if case in {"gap", "hidden"}:
        cells.extend([CellSpec("E6", "2022"), _text("B7", "Квартал")])
        for i, col in enumerate("EFHI", 1):
            cells.extend([_text(f"{col}7", f"Q{i}"), CellSpec(f"{col}9", str(10 * i))])
            expected[f"{col}9"] = (f"2022Q{i}", str(10 * i))
    elif case in {"split_year", "split_q", "mixed"}:
        quarter = "1 кв. 2025"
        if case == "mixed":
            cells.extend([_text("H6", "2 кв. 2025"), CellSpec("H7", "100"), CellSpec("H9", "53")])
            expected["H9"] = ("2025Q2", "53")
        else:
            quarter = "Q1" if case == "split_q" else "1 кв."
            merges.append("E5:G5")
            cells.append(CellSpec("E5", "2025"))
        for i, month in enumerate(("Jan", "Feb", "Mar")):
            col = "EFG"[i]
            cells.extend([
                _text(f"{col}6", quarter), _text(f"{col}7", month),
                CellSpec(f"{col}9", str(50 + i)),
            ])
            expected[f"{col}9"] = (f"2025-0{i + 1}", str(50 + i))
    elif case == "annual_quarters":
        for i, col in enumerate("EFG"):
            year = 2026 - i
            cells.extend([
                _text(f"{col}{top}", f"3 кв. {year}"),
                CellSpec(f"{col}{row}", str(50 + i)),
            ])
            expected[f"{col}{row}"] = (f"{year}Q3", str(50 + i))
    elif case == "months":
        for i, month in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun")):
            col = "EFGHIJ"[i]
            cells.extend([
                _text(f"{col}{top}", f"{1 + i // 3} кв. 2025"),
                _text(f"{col}{top + 1}", month),
                CellSpec(f"{col}{row}", str(50 + i)),
            ])
            expected[f"{col}{row}"] = (f"2025-{i + 1:02d}", str(50 + i))
    else:
        cells.append(_text(f"B{top + 1}", "Квартал"))
        groups = ("HI", "KL") if shifted else ("EF", "HI")
        years = {
            "missing": (2022, None),
            "reversed": (None, 2022),
            "shifted": (2023, 2022),
        }.get(case, (2022, 2023))
        for group, (cols, year) in enumerate(zip(groups, years, strict=True)):
            if year and case == "roman":
                merges.append(f"{cols[0]}{top}:{cols[1]}{top}")
            for i, col in enumerate(cols):
                if year and (case != "roman" or i == 0):
                    cells.append(CellSpec(f"{col}{top}", str(year)))
                addr = f"{col}{top + 1}"
                if case == "bare":
                    cells.append(CellSpec(addr, str(i + 1)))
                elif case == "roman":
                    cells.append(_text(addr, ("I кв.", "II кв.")[i]))
                else:
                    cells.append(_text(addr, f"Q{i + 1}"))
                value = str(50 + group * 2 + i)
                cells.append(CellSpec(f"{col}{row}", value))
                expected[f"{col}{row}"] = (f"{year}Q{i + 1}" if year else None, value)

    source = build_xlsx(
        tmp_path / "periods.xlsx", sheets=[
            SheetSpec("Plan", cells, merges=merges, hidden_cols=[7] if case == "hidden" else [])
        ]
    )
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False, minio_endpoint="",
        minio_bucket="", minio_access_key="", minio_secret_key=None,
        redis_url=f"unix://{tmp_path}/unused.sock", parse_streaming=stream,
        json_stream=stream, graph_stream=stream, layout_columnar_facts=stream,
    )
    dest = session_job_dir(tmp_path, _JOB)
    shared = shared_book_dir(tmp_path, _JOB)
    book = shared / "source/source.xlsx"
    book.parent.mkdir(parents=True)
    book.write_bytes(source.read_bytes())
    Pipeline(settings).run(dest, job_id=_JOB, source_filename=source.name, shared_dir=shared)
    index = pq.read_table(dest / "graph/index.parquet").to_pylist()
    nodes = [x for x in index if x["sheet"] == "Plan" and x["addr"] in expected]
    assert sorted(x["addr"] for x in nodes) == sorted(expected)
    periods = {x["addr"]: x["period_id"] for x in nodes}
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations", params={"q": "Продажи", "limit": 48}
        )
        response.raise_for_status()
        doc = response.json()
        assert not doc["truncated"]
        items = doc["observations"]
        assert sorted(x["source"]["cell"] for x in items) == sorted(expected)
        for item in items:
            addr = item["source"]["cell"]
            period, value = expected[addr]
            assert item["source"]["sheet"] == "Plan" and item["value"] == value
            if period is None:
                # Только номер квартала не подтверждает год в соседнем блоке.
                assert not re.search(r"\d{4}", item["period_id"])
                assert not re.search(r"\d{4}", periods[addr] or "")
            else:
                assert item["period_id"] == periods[addr] == period


def _workbook(path: Path, copy_formulas: tuple[str | None, ...] = ("D8", "E8", "F8")) -> Path:
    return build_xlsx(
        path,
        cell_xfs=[0, 9, 164, 165, 166, 167, 168, 169, 170],
        num_formats={
            164: '#,##0,',
            165: '0.00 ₽',
            166: '0.00 $',
            167: '0.00 ₽;0.00 $',
            168: '[$₽-419]#,##0.00;[Red]-[$₽-419]#,##0.00;[$₽-419]0.00;@" USD"',
            169: '0.00 ₽" ;";0.00 €;0.00 $',
            170: '[>=1000]0.00 $;[<0]0.00 €;0.00 ₽;@" USD"',
        },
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
                _text("B18", "Показатель"),
                *[
                    CellSpec(f"{col}18", str(year), formula=formula)
                    for col, year, formula in zip(
                        "DEF", range(2023, 2026), copy_formulas, strict=True
                    )
                ],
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
            SheetSpec("Смешанные валюты", [
                _text("E3", "тыс. руб."),
                *_ruler(6, "B", "DEF"),
                *_ruler(6, "J", "LMN"),
                _text("M3", "USDm"),
                _text("C6", "Ед. изм."),
                _text("B7", "Раскрытие А"),
                CellSpec("D7", "2", style=3), CellSpec("E7", "3", style=4),
                CellSpec("F7", "4"),
                _text("B8", "Раскрытие Б"),
                CellSpec("D8", "3", style=4), CellSpec("E8", "2", style=3),
                CellSpec("F8", "4"),
                _text("B9", "Раскрытие В"),
                CellSpec("D9", "2", style=3), CellSpec("E9", "3"),
                CellSpec("F9", "4"),
                *_amount(10, "B", "DEF", "Единица ряда", style=4),
                _text("C10", "млн долл."),
                *_amount(11, "B", "DEF", "Доля рынка", style=1),
                *_amount(12, "B", "DEF", "Масштаб отображения", style=2),
                _text("B13", "Две валюты в формате"),
                CellSpec("D13", "2", style=5), CellSpec("E13", "-3", style=5),
                CellSpec("F13", "4", style=5),
                _text("B14", "Валюта только в текстовой секции"),
                CellSpec("D14", "2", style=6), CellSpec("E14", "3"), CellSpec("F14", "4"),
                *_amount(15, "B", "DEF", "Иная валюта в неактивных секциях", style=7),
                _text("B16", "Активные секции разных валют"),
                CellSpec("D16", "2", style=7), CellSpec("E16", "-3", style=7),
                CellSpec("F16", "0", style=7),
                *_amount(17, "B", "DEF", "Условная секция", style=8),
                _text("B18", "Условный валютный конфликт"),
                CellSpec("D18", "1000", style=8), CellSpec("E18", "-3", style=8),
                CellSpec("F18", "4", style=8),
                _text("B19", "Текстовый ряд"),
                CellSpec("D19", "RUR", type="str", formula="D20", style=1),
                CellSpec("E19", style=1), CellSpec("F19", style=1),
                _text("B20", "Числа без числового формата"),
                _text("D20", "RUR", style=1),
                CellSpec("E20", "3"), CellSpec("F20", "4"),
                *_amount(7, "J", "LMN", "Neighbor loan", style=4),
                *_amount(8, "J", "LMN", "Neighbor reserve"),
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


def test_corner_caption_reaches_a_copied_ruler(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    build_xlsx(
        dest / "source" / "source.xlsx",
        sheets=[SheetSpec("Отчёт", [
            _text("B8", "тыс. руб."),
            *[CellSpec(f"{col}8", str(year)) for year, col in enumerate("DEF", start=2023)],
            _text("B9", "Раздел"),
            _text("B10", "Заём"),
            *[CellSpec(f"{col}10", "2") for col in "DEF"],
            _text("B18", "Показатель"),
            *[
                CellSpec(f"{col}18", str(year), formula=f"={col}8")
                for year, col in enumerate("DEF", start=2023)
            ],
            _text("B19", "Обязательства"),
            *[CellSpec(f"{col}19", "2") for col in "DEF"],
            _text("B20", "Примечание"),
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="corner.xlsx")
    layout = json.loads((dest / "layout" / "layout.json").read_text())
    units_for = {
        row["label"]: block.get("report_units")
        for sheet in layout["sheets"]
        for block in sheet["blocks"]
        for row in block["rows"]
    }
    assert units_for["Заём"] is None
    assert units_for["Раздел"] is None
    assert units_for["Обязательства"] == ["тыс. руб."]
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        row["label"]: row
        for block in published["blocks"]
        for row in block["rows"]
    }
    for label in ("Заём", "Обязательства"):
        row = rows[label]
        assert (row["values"][0], row["normalized_values"][0]) == ("2", "2000"), label
        assert (row["unit"], row["hints"]["currency"], row["scale_factor"]) == (
            "money", "RUB", 1000,
        ), label
    section = rows["Раздел"]
    assert section["kind"] != "fact"
    assert (section["unit"], section["hints"]["currency"], section["scale_factor"]) == (
        "money", "RUB", 1000,
    )
    note = rows["Примечание"]
    assert note["kind"] != "fact"
    assert (note["unit"], note["hints"]["currency"], note["scale_factor"]) == (None, None, None)


def test_corner_banner_conflict_and_unscaled_currency_copy(tmp_path: Path) -> None:
    """A corner banner yields to a named format scale, and a copy keeps bare currency."""
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165],
        num_formats={164: '0.00"млн руб."', 165: '0.00"тыс. руб."'},
        sheets=[
            SheetSpec("Отчёт", [
                _text("B8", "тыс. руб."),
                *[CellSpec(f"{col}8", str(year)) for year, col in enumerate("DEF", start=2023)],
                _text("B9", "Долг"),
                CellSpec("D9", "2", style=1),
                CellSpec("E9", "3"),
                CellSpec("F9", "4"),
                _text("B11", "млн руб."),
                _text("B12", "Выручка секции"),
                CellSpec("D12", "2", style=2),
                CellSpec("E12", "3"),
                CellSpec("F12", "4"),
            ]),
            SheetSpec("Раскрытия", [
                *_ruler(8, "B", "DEF"),
                _text("B9", "Прямая"),
                CellSpec("D9", "2", style=1),
                CellSpec("E9", "3"),
                CellSpec("F9", "4"),
                _text("B10", "Копия"),
                CellSpec("D10", "2", formula="=D9"),
                CellSpec("E10", "3"),
                CellSpec("F10", "4"),
            ]),
        ],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="corner-scale.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        (row["sheet"], row["label"]): row
        for block in published["blocks"]
        for row in block["rows"]
    }
    debt = rows["Отчёт", "Долг"]
    assert (
        debt["unit"], debt["hints"]["currency"], debt["hints"]["scale"], debt["scale_factor"],
    ) == ("money", "RUB", None, None)
    assert debt["normalized_values"] == ["2", "3", "4"]
    section = rows["Отчёт", "Выручка секции"]
    assert (
        section["unit"], section["hints"]["currency"], section["hints"]["scale"],
        section["scale_factor"],
    ) == ("money", "RUB", "m", 1_000_000)
    assert section["normalized_values"][0] == "2000000"
    direct = rows["Раскрытия", "Прямая"]
    copy = rows["Раскрытия", "Копия"]
    assert (direct["unit"], direct["hints"]["currency"], direct["scale_factor"]) == (
        "money", "RUB", None,
    )
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": [direct["row_key"], copy["row_key"]], "limit": 8},
        )
    assert response.status_code == 200, response.text
    found = {
        (item["source"]["sheet"], item["source"]["cell"]): item
        for item in response.json()["observations"]
    }
    copied = found["Раскрытия", "D10"]
    assert (
        copied["value"], copied["unit"]["kind"], copied["unit"]["currency"],
        copied["unit"]["scale"], copied["scale_factor"], copied["normalized_value"],
    ) == ("2", "money", "RUB", None, None, "2")


def test_non_money_corner_keeps_its_unit_when_a_format_names_money(tmp_path: Path) -> None:
    """A units or percent corner is not rewritten as money by a named format."""
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165],
        num_formats={164: '0.00"млн"', 165: '0.00"млн руб."'},
        sheets=[
            SheetSpec("Единицы", [
                _text("B8", "тыс. ед."),
                *[CellSpec(f"{col}8", str(year)) for year, col in enumerate("DEF", start=2023)],
                _text("B9", "Запас"),
                CellSpec("D9", "2", style=1),
                CellSpec("E9", "3"),
                CellSpec("F9", "4"),
            ]),
            SheetSpec("Доли", [
                _text("B8", "%"),
                *[CellSpec(f"{col}8", str(year)) for year, col in enumerate("DEF", start=2023)],
                _text("B9", "Доля"),
                CellSpec("D9", "2", style=2),
                CellSpec("E9", "3"),
                CellSpec("F9", "4"),
            ]),
        ],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="corner-kind.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        (row["sheet"], row["label"]): row
        for block in published["blocks"]
        for row in block["rows"]
    }
    stock = rows["Единицы", "Запас"]
    assert (stock["unit"], stock["hints"]["scale"], stock["scale_factor"]) == (None, "k", 1000)
    assert stock["normalized_values"] == ["2000", "3000", "4000"]
    share = rows["Доли", "Доля"]
    assert (share["unit"], share["hints"]["currency"], share["scale_factor"]) == (
        "rate", "RUB", None,
    )
    assert share["normalized_values"][0] == "2"


@pytest.mark.parametrize(
    ("copy_formulas", "copies"),
    [
        (("D8", "E8", "F8"), True),
        (("+D8", "+$E$8", "+F8"), True),
        ((None, None, None), False),
        (("+D7", "+E8", "+F8"), False),
        (("+E8", "+E8", "+F8"), False),
    ],
)
def test_report_header_money_scope_is_published_by_pipeline(
    tmp_path: Path, copy_formulas: tuple[str | None, ...], copies: bool,
) -> None:
    data = tmp_path / "data"
    settings = Settings(data_dir=data, embedded_worker=False, _env_file=None)
    dest = data / "sessions" / "local" / "jobs" / _JOB
    source = dest / "source" / "source.xlsx"
    _workbook(source, copy_formulas)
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
        ("Обязательства", "money", "RUB", 1000, "2000") if copies
        else ("Обязательства", None, None, None, "2"),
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


@pytest.mark.parametrize(
    ("number_format", "raw_value", "expected"),
    [
        pytest.param('0.00 ₽" 100%"', "2", ("money", "RUB", 1000, "2000"), id="quoted-percent"),
        pytest.param(r"0.00 ₽\%", "2", ("money", "RUB", 1000, "2000"), id="escaped-percent"),
        pytest.param('0.00" ₽"', "2", ("money", "RUB", 1000, "2000"), id="quoted-currency"),
        pytest.param("0.00 ₽_%", "2", ("money", "RUB", 1000, "2000"), id="spacing"),
        pytest.param("0.00 ₽*%", "2", ("money", "RUB", 1000, "2000"), id="fill"),
        pytest.param("0.00_%*%%", "2", ("rate", None, None, "2"), id="operator-after-decoration"),
        pytest.param("0.00%", "2", ("rate", None, None, "2"), id="operator"),
        pytest.param("0.00 ₽;0.00%", "2", ("money", "RUB", 1000, "2000"), id="positive-money"),
        pytest.param("0.00 ₽;0.00%", "-2", ("rate", None, None, "-2"), id="negative-rate"),
        pytest.param("0.00%;0.00 ₽", "-2", ("money", "RUB", 1000, "-2000"), id="negative-money"),
        pytest.param("0.00%;0.00 ₽", "2", ("rate", None, None, "2"), id="positive-rate"),
        pytest.param("0.00 ₽;0.00 ₽;0.00%;@", "0", ("rate", None, None, "0"), id="zero-rate"),
        pytest.param("0.00 ₽;@%", "2", ("money", "RUB", 1000, "2000"), id="text-section"),
    ],
)
def test_percent_operator_in_published_report_observations(
    tmp_path: Path,
    number_format: str,
    raw_value: str,
    expected: tuple[str, str | None, int | None, str],
) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164],
        num_formats={164: number_format},
        sheets=[SheetSpec("Отчёт", [
            _text("E3", "тыс. руб."),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            _text("B7", "Заём"),
            *[CellSpec(f"{col}7", raw_value, style=1) for col in "DEF"],
            _text("B8", "Резерв"),
            _text("C8", "тыс. руб."),
            *[CellSpec(f"{col}8", raw_value, style=1) for col in "DEF"],
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="synthetic.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    row_keys = [
        row["row_key"]
        for block in published["blocks"]
        for row in block["rows"]
        if row["label"] in {"Заём", "Резерв"}
    ]
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": row_keys, "period_id": "2023"},
        )
    assert response.status_code == 200, response.text
    observations = {item["source"]["cell"]: item for item in response.json()["observations"]}
    assert set(observations) == {"D7", "D8"}
    for cell, item in observations.items():
        assert item["value"] == raw_value
        assert (
            item["unit"]["kind"],
            item["unit"]["currency"],
            item["scale_factor"],
            item["normalized_value"],
        ) == expected, cell


@pytest.mark.parametrize("stream", [False, True])
def test_mixed_currency_report_rows_do_not_inherit_the_banner(tmp_path: Path, stream: bool) -> None:
    data = tmp_path / "data"
    settings = Settings(
        data_dir=data, embedded_worker=False, graph_stream=stream, json_stream=stream,
        _env_file=None,
    )
    dest = data / "sessions" / "local" / "jobs" / _JOB
    _workbook(dest / "source" / "source.xlsx")
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="synthetic.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        row["label"]: row
        for block in published["blocks"] if block["sheet"] == "Смешанные валюты"
        for row in block["rows"] if row["kind"] == "fact"
    }
    cases = [
        ("Раскрытие А", ["D7", "E7", "F7"], "money", None, None, ["2", "3", "4"]),
        ("Раскрытие Б", ["D8", "E8", "F8"], "money", None, None, ["3", "2", "4"]),
        ("Раскрытие В", ["D9", "E9", "F9"], "money", "RUB", 1000, ["2", "3", "4"]),
        ("Единица ряда", ["D10", "E10", "F10"], "money", "USD", 1000000, ["2", "3", "4"]),
        ("Доля рынка", ["D11", "E11", "F11"], "rate", None, None, ["2", "3", "4"]),
        ("Масштаб отображения", ["D12", "E12", "F12"], None, None, None, ["2", "3", "4"]),
        ("Две валюты в формате", ["D13", "E13", "F13"], "money", None, None, ["2", "-3", "4"]),
        ("Валюта только в текстовой секции", ["D14", "E14", "F14"],
         "money", "RUB", 1000, ["2", "3", "4"]),
        ("Иная валюта в неактивных секциях", ["D15", "E15", "F15"],
         "money", "RUB", 1000, ["2", "3", "4"]),
        ("Активные секции разных валют", ["D16", "E16", "F16"],
         "money", None, None, ["2", "-3", "0"]),
        ("Условная секция", ["D17", "E17", "F17"], "money", "RUB", 1000, ["2", "3", "4"]),
        ("Условный валютный конфликт", ["D18", "E18", "F18"],
         "money", None, None, ["1000", "-3", "4"]),
        ("Neighbor loan", ["L7", "M7", "N7"], "money", "USD", 1000000, ["2", "3", "4"]),
    ]
    with TestClient(create_app(settings)) as client:
        for label, cells, kind, currency, factor, values in cases:
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations",
                params={"row_key": rows[label]["row_key"]},
            )
            assert response.status_code == 200, response.text
            observed = {item["source"]["cell"]: item for item in response.json()["observations"]}
            assert set(observed) == set(cells), label
            for cell, value in zip(cells, values, strict=True):
                item = observed[cell]
                expected = str(int(value) * factor) if factor is not None else value
                assert (item["value"], item["normalized_value"]) == (value, expected), (label, cell)
                assert (item["unit"]["kind"], item["unit"]["currency"], item["scale_factor"]) == (
                    kind, currency, factor,
                ), (label, cell)

        for label, kind, currency, factor, values in [
            ("Текстовый ряд", "rate", None, None, [("RUR", None), (None, None), (None, None)]),
            ("Числа без числового формата", "money", "RUB", 1000,
             [("RUR", None), ("3", "3000"), ("4", "4000")]),
        ]:
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations",
                params={"row_key": rows[label]["row_key"]},
            )
            assert response.status_code == 200, response.text
            observed = response.json()["observations"]
            assert [(item["value"], item["normalized_value"]) for item in observed] == values
            assert [
                (item["unit"]["kind"], item["unit"]["currency"], item["scale_factor"])
                for item in observed
            ] == [(kind, currency, factor)] * len(values)


@pytest.mark.parametrize("caption", ["тыс. руб.", "RUBm", None])
def test_report_scale_respects_dimensions_and_mixed_active_sections(
    tmp_path: Path, caption: str | None,
) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    cases = [
        ("Продажи товара, ед.", None, ["2", "3", "4"], False),
        ("Поставки (шт.)", None, ["2", "3", "4"], False),
        ("Units sold", None, ["2", "3", "4"], False),
        ("DSCR включая резерв", None, ["2", "3", "4"], False),
        ("Interest coverage ratio", None, ["2", "3", "4"], False),
        ("Чистый долг / EBITDA", None, ["2", "3", "4"], False),
        ("Долг / Собственные средства", None, ["2", "3", "4"], False),
        ("Коэффициент оборачиваемости", None, ["2", "3", "4"], False),
        ("Current ratio", None, ["2", "3", "4"], False),
        ("Current ratio (x)", 2, ["2", "3", "4"], False),
        ("Liquidity covenant", 2, ["2", "3", "4"], False),
        ("Ликвидность, раз", 3, ["2", "3", "4"], False),
        ("Покрытие долговой нагрузки", 3, ["2", "3", "4"], False),
        ("Численность сотрудников", 4, ["2", "3", "4"], False),
        ("Складские поставки", 4, ["2", "3", "4"], False),
        ("Headcount", None, ["2", "3", "4"], False),
        ("Количество выпущенных изделий", None, ["2", "3", "4"], False),
        ("Объём отгрузки (units)", None, ["2", "3", "4"], False),
        ("Число обыкновенных акций", None, ["2", "3", "4"], False),
        ("Обыкновенные акции в обращении", None, ["2", "3", "4"], False),
        ("Число акций, шт.", None, ["2", "3", "4"], False),
        ("Средневзвешенное число обыкновенных акций", None, ["2", "3", "4"], False),
        (
            "Средневзвешенное количество обыкновенных акций в обращении",
            None, ["2", "3", "4"], False,
        ),
        ("Weighted average shares outstanding", None, ["2", "3", "4"], False),
        ("Number of ordinary shares issued", None, ["2", "3", "4"], False),
        ("Число дней в периоде", None, ["2", "3", "4"], False),
        ("Days in the period", None, ["2", "3", "4"], False),
        ("Рентабельность продаж", None, ["2", "3", "4"], False),
        ("Return on sales", None, ["2", "3", "4"], False),
        ("Срок погашения", None, ["2", "3", "4"], False),
        ("Срок погашения, дней", None, ["2", "3", "4"], False),
        ("Time to maturity", None, ["2", "3", "4"], False),
        ("Заемное финансирование", None, ["2", "3", "4"], True),
        ("Валовая прибыль", None, ["2", "3", "4"], True),
        ("Валовая маржа (факт)", None, ["2", "3", "4"], False),
        ("Дни просрочки", None, ["2", "3", "4"], False),
        ("Оборачиваемость запасов, дней", None, ["2", "3", "4"], False),
        ("Выручка за 30 дней", None, ["2", "3", "4"], True),
        ("Прибыль дня", None, ["2", "3", "4"], True),
        ("Базовая прибыль на акцию", None, ["2", "3", "4"], False),
        ("Сумма маржи", None, ["2", "3", "4"], True),
        ("Валовая маржа, тыс. руб.", None, ["2", "3", "4"], True),
        ("Погашение долга", None, ["2", "3", "4"], True),
        ("Debt maturity repayments", None, ["2", "3", "4"], True),
        ("Прибыль на акцию", None, ["2", "3", "4"], True),
        ("Стоимость обыкновенных акций в обращении", None, ["2", "3", "4"], True),
        ("Earnings per share", None, ["2", "3", "4"], True),
        ("Shares issued", None, ["2", "3", "4"], True),
        ("Fair value of weighted average shares outstanding", None, ["2", "3", "4"], True),
        ("Costs of staffing", None, ["2", "3", "4"], True),
        ("Экономия на оплате труда", 5, ["2", "3", "4"], True),
        ("Доля В", 1, ["2", "2", "-2"], False),
        ("Доля Б", 1, ["-2", "2", "2"], False),
        ("Проценты к уплате", None, ["2", "3", "4"], True),
        ("Резерв на обслуживание долга", None, ["2", "3", "4"], True),
    ]
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165, 166, 167, 168],
        num_formats={
            164: '0.00" ₽";0.00%',
            165: '0.00"x"',
            166: '0.00" раз"',
            167: '0.00 "шт."',
            168: '0.00_%',
        },
        sheets=[SheetSpec("Данные", [
            *([_text("E3", caption)] if caption else []),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            *[
                cell
                for row, (label, style, values, _) in enumerate(cases, 7)
                for cell in [
                    _text(f"B{row}", label),
                    *[
                        CellSpec(f"{col}{row}", value, style=style)
                        for col, value in zip("DEF", values, strict=True)
                    ],
                ]
            ],
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="dimensions.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    keys = {row["label"]: row["row_key"] for b in published["blocks"] for row in b["rows"]}
    banner_factor = {"тыс. руб.": 1000, "RUBm": 1_000_000}.get(caption or "")
    with TestClient(create_app(settings)) as client:
        for label, _, values, monetary in cases:
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys[label]},
            )
            assert response.status_code == 200, response.text
            observed = response.json()["observations"]
            assert [item["value"] for item in observed] == values, label
            factor = (
                1000 if label == "Валовая маржа, тыс. руб."
                else banner_factor if monetary else None
            )
            kind = "money" if factor else ("count" if label == "Days in the period" else None)
            for item, value in zip(observed, values, strict=True):
                assert (
                    item["unit"]["kind"], item["unit"]["currency"],
                    item["scale_factor"], item["normalized_value"],
                ) == (
                    kind, "RUB" if factor else None,
                    factor, str(int(value) * factor) if factor else value,
                ), label


@pytest.mark.parametrize("caption", ["тыс. руб.", None])
@pytest.mark.parametrize(
    ("marker_format", "rate_label", "expected_kind"),
    [
        pytest.param('0.00_$"%"', "Доля проекта", "rate", id="layout-currency"),
        pytest.param('0.00*₽"%"', "Доля проекта", "rate", id="fill-currency"),
        pytest.param('0.00" ₽"', "Доля проекта, %", "rate", id="explicit-label"),
        pytest.param('0.00" ₽"', "Доля проекта", None, id="unresolved-conflict"),
    ],
)
def test_format_spacing_and_explicit_rate_in_published_observations(
    tmp_path: Path, caption: str | None, marker_format: str,
    rate_label: str, expected_kind: str | None,
) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165],
        num_formats={164: "0.00%", 165: marker_format},
        sheets=[SheetSpec("Модель", [
            *([_text("E3", caption)] if caption else []),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            _text("B7", rate_label),
            CellSpec("D7", "2", style=1),
            CellSpec("E7", "3", style=2),
            CellSpec("F7", "4", style=1),
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="rate.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    [key] = [r["row_key"] for b in published["blocks"] for r in b["rows"]
             if r["label"] == rate_label]
    with TestClient(create_app(settings)) as client:
        response = client.get(f"/v1/context-jobs/{_JOB}/observations", params={"row_key": key})
    assert response.status_code == 200, response.text
    observations = response.json()["observations"]
    assert [item["value"] for item in observations] == ["2", "3", "4"]
    for item in observations:
        assert item["normalized_value"] == item["value"]
        assert item["scale_factor"] is None
        assert item["unit"]["kind"] == expected_kind
        assert item["unit"]["currency"] is None


@pytest.mark.parametrize("caption", ["тыс. руб.", None])
def test_currency_conflicts_independent_of_report_scale_eligibility(
    tmp_path: Path, caption: str | None,
) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    cases = [
        ("Раскрытие А", [1, 2, 3], None, None),
        ("Раскрытие Б", [2, 1, 3], None, None),
        ("Раскрытие В", [1, 3, 0], None, None),
        ("Раскрытие Г", [1, 2, 0], "money", None),
        ("Подтверждённый заём", [1, 0, 0], "money", "RUB"),
    ]
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165, 166],
        num_formats={164: '0.00" ₽"', 165: '0.00" $"', 166: '0.00 "шт."'},
        sheets=[SheetSpec("Модель", [
            *([_text("E3", caption)] if caption else []),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            *[
                cell
                for row, (label, styles, _, _) in enumerate(cases, 7)
                for cell in [
                    _text(f"B{row}", label),
                    *[
                        CellSpec(f"{col}{row}", "2", style=style)
                        for col, style in zip("DEF", styles, strict=True)
                    ],
                ]
            ],
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="mixed.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    keys = {row["label"]: row["row_key"] for b in published["blocks"] for row in b["rows"]}
    with TestClient(create_app(settings)) as client:
        for label, _, kind, currency in cases:
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys[label]},
            )
            assert response.status_code == 200, response.text
            observations = response.json()["observations"]
            assert [item["value"] for item in observations] == ["2"] * 3, label
            factor = 1000 if currency == "RUB" and caption else None
            for item in observations:
                assert (
                    item["unit"]["kind"], item["unit"]["currency"], item["scale_factor"],
                    item["normalized_value"],
                ) == (kind, currency, factor, "2000" if factor else "2"), label


@pytest.mark.parametrize("caption", ["тыс. руб.", None])
@pytest.mark.parametrize("stream", [False, True])
def test_explicit_row_unit_survives_lower_priority_format_conflicts(
    tmp_path: Path, caption: str | None, stream: bool,
) -> None:
    settings = Settings(
        data_dir=tmp_path, embedded_worker=False, graph_stream=stream, json_stream=stream,
        _env_file=None,
    )
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    # Styles: RUB, USD, real %, physical quantity, literal %, conditional-currency sections.
    cases = [
        ("Долг с единицей слева", "млн руб.", (1, 2, 0), ("money", "RUB", 1_000_000)),
        ("Раскрытие с обратным порядком", "млн руб.", (2, 1, 0), ("money", "RUB", 1_000_000)),
        ("Итог заимствований (млн руб.)", None, (2, 1, 0), ("money", "RUB", 1_000_000)),
        ("Outstanding loan, USDm", None, (1, 2, 0), ("money", "USD", 1_000_000)),
        ("Прямые расходы, тыс. руб.", "млн руб.", (1, 2, 0), ("money", "RUB", 1_000_000)),
        ("Valuation, USD bn", "руб.", (2, 1, 0), ("money", "RUB", 1)),
        ("Плата в долларах, млрд долл.", "EUR", (1, 2, 0), ("money", "EUR", 1)),
        ("Проектный заём", "млн руб.", (1, 3, 4), ("money", "RUB", 1_000_000)),
        ("Резерв, млн руб.", None, (4, 3, 1), ("money", "RUB", 1_000_000)),
        ("Доля заёмных средств", "%", (2, 4, 1), ("rate", None, None)),
        ("Discount rate, %", None, (4, 1, 2), ("rate", None, None)),
        ("Доля расходов (тыс. руб.), %", None, (1, 3, 2), ("rate", None, None)),
        ("Мощность", "MWh", (1, 3, 2), ("count", None, None)),
        ("Площадь объектов с арендой в USD", "м²", (1, 2, 0), (None, None, None)),
        ("Количество заказов по договорам в USD", "шт.", (2, 1, 0), (None, None, None)),
        ("Персонал проектов в USD", "чел.", (3, 3, 3), (None, None, None)),
        ("Площадь объектов по контрактам в USD", "м²", (2, 2, 0), (None, None, None)),
        ("Мощность проектов в USD", "MWh", (1, 2, 3), ("count", None, None)),
        ("Годовая выработка, MWh", None, (2, 4, 1), ("count", None, None)),
        ("Доля резерва, %", "млн руб.", (1, 2, 0), ("money", "RUB", 1_000_000)),
        ("Прочие обязательства", None, (1, 2, 0), ("money", None, None)),
        ("Прочие активы", None, (2, 1, 0), ("money", None, None)),
        ("Оценка состава", None, (3, 4, 0), (None, None, None)),
        ("Вспомогательный ряд", None, (4, 3, 0), (None, None, None)),
        ("Оценка остатка", None, (3, 1, 4), (None, None, None)),
        ("Корректировка расходов", None, (4, 1, 3), (None, None, None)),
        ("Средства без конфликта", None, (5, 6, 1),
         ("money", "RUB", 1_000 if caption else None)),
        ("Доля с оформлением", "млн руб.", (3, 3, 3), ("rate", None, None)),
    ]
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165, 166, 167, 168, 169],
        num_formats={
            164: '0.00" ₽"',
            165: '0.00" $"',
            166: '0.00%',
            167: '0.00" шт."',
            168: '0.00 ₽" 100%"',
            169: '0.00 ₽;0.00 $;0.00%;@" USD"',
        },
        sheets=[SheetSpec("Балансы", [
            *([_text("E3", caption)] if caption else []),
            _text("M3", "USDm"),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            *_ruler(6, "J", "LMN"),
            *[
                cell
                for row, (label, own_unit, styles, _) in enumerate(cases, 7)
                for cell in [
                    _text(f"B{row}", label),
                    *([_text(f"C{row}", own_unit)] if own_unit else []),
                    *[
                        CellSpec(f"{col}{row}", str(i), style=style)
                        for i, (col, style) in enumerate(zip("DEF", styles, strict=True), 2)
                    ],
                ]
            ],
            *_amount(7, "J", "LMN", "Neighbor borrowing", style=2),
            *_amount(8, "J", "LMN", "Neighbor reserve", style=2),
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="precedence.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    keys = {
        line["label"]: line["row_key"] for block in published["blocks"] for line in block["rows"]
    }
    with TestClient(create_app(settings)) as client:
        for row, (label, _, _, (kind, currency, factor)) in enumerate(cases, 7):
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys[label]},
            )
            assert response.status_code == 200, response.text
            observed = response.json()["observations"]
            assert [item["source"]["cell"] for item in observed] == [f"{c}{row}" for c in "DEF"]
            assert [item["period_id"] for item in observed] == ["2023", "2024", "2025"]
            for i, item in enumerate(observed, 2):
                assert item["value"] == str(i), label
                assert item["normalized_value"] == str(i * (factor or 1)), label
                assert (item["unit"]["kind"], item["unit"]["currency"], item["scale_factor"]) == (
                    kind, currency, factor,
                ), label
        neighbor = client.get(
            f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys["Neighbor borrowing"]},
        )
        assert neighbor.status_code == 200, neighbor.text
        assert [
            (item["source"]["cell"], item["unit"]["currency"], item["scale_factor"])
            for item in neighbor.json()["observations"]
        ] == [(f"{col}7", "USD", 1_000_000) for col in "LMN"]


@pytest.mark.parametrize("caption", ["тыс. руб.", "USDm"])
def test_report_money_does_not_override_general_format_noncurrency_dimensions(
    tmp_path: Path, caption: str,
) -> None:
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    dimensionless = [
        "Маржа EBITDA", "Валовая маржа", "EBITDA рентабельность",
        "Рентабельность активов", "Рентабельность собственного капитала (ROE)",
        "Gross margin", "EBITDA margin", "Operating profit margin", "ROA",
        "Return on invested capital (ROIC)", "Число магазинов", "Number of outlets",
        "Площадь торговых помещений, м2", "Площадь, кв. м", "Площадь, м^2",
        "Retail area (m²)", "Retail area, sq. m", "Retail area, sqm",
        "Объём продаж, куб. м", "Продажи, м3", "Volume (m³)", "Storage, cu. m",
        "Срок погашения", "Срок погашения кредита",
        "Time to maturity", "Time to maturity of the notes",
        "Срок погашения, лет", "Time to maturity (in years)",
        "Diluted weighted average number of shares",
        "Basic weighted average number of ordinary shares",
        "Weighted average number of diluted shares",
        "Weighted average number of basic ordinary shares",
    ]
    money = [
        "Сумма маржи по контрактам", "Gross margin amount", "EBITDA margin contribution",
        "Затраты на 1 м2", "Стоимость площади", "Выручка", "Borrowing balance",
        "Сумма к погашению", "Amount due at maturity",
        "Срок погашения: свыше 5 лет", "Time to maturity: over 60 mo.",
        "Time to maturity: more than 5 years", "Срок погашения: от 1 до 5 лет",
        "Срок погашения: до одного года", "Срок погашения: до 1 года включительно",
        "Срок погашения: 5 лет и более", "Time to maturity: within one year",
        "Time to maturity: from one to five years",
        "Срок погашения: от одного года до пяти лет",
        "Time to maturity: 60 months or more", "Time to maturity: 12+ months",
        "Fair value of diluted weighted average number of shares",
        "Fair value of weighted average number of diluted shares",
        "Earnings per weighted average number of diluted shares",
    ]
    cases = [
        *[(label, None, 0) for label in dimensionless],
        *[(label, None, 0) for label in money],
        ("Gross margin, USD bn", None, 0),
        ("Operating margin, standalone", "тыс. руб.", 0),
        ("Срок погашения займа", "тыс. руб.", 0),
        ("Рентабельность продаж, %", None, 0),
        ("Другой показатель", None, 1),
        ("Отгрузка", None, 2),
        ("Объём отгрузки", None, 3),
        ("Площадь", None, 4),
        ("Storage volume", None, 5),
    ]
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165, 166, 167, 168],
        num_formats={
            164: '0.00"m2"', 165: '0.00" куб. м"', 166: '0.00" тыс. шт."',
            167: '0.00" тыс. м²"', 168: '0.00" million cubic meters"',
        },
        sheets=[SheetSpec("Модель", [
            _text("E3", caption),
            *_ruler(6, "B", "DEF"),
            _text("C6", "Ед. изм."),
            *[
                cell
                for row, (label, own_unit, style) in enumerate(cases, 7)
                for cell in [
                    _text(f"B{row}", label),
                    *([_text(f"C{row}", own_unit)] if own_unit else []),
                    *[CellSpec(f"{c}{row}", value, style=style)
                      for c, value in zip("DEF", ("3", "5", "7"), strict=True)],
                ]
            ],
        ])],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="dimensions.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    keys = {r["label"]: r["row_key"] for b in published["blocks"] for r in b["rows"]}
    assert set(keys) == {label for label, _, _ in cases}
    currency, factor = ("RUB", 1000) if caption.startswith("тыс.") else ("USD", 1_000_000)
    expected = {
        **{label: (None, None, None) for label in dimensionless},
        **{label: ("money", currency, factor) for label in money},
        "Gross margin, USD bn": ("money", "USD", 1_000_000_000),
        "Operating margin, standalone": ("money", "RUB", 1000),
        "Срок погашения займа": ("money", "RUB", 1000),
        "Рентабельность продаж, %": ("rate", None, None),
        "Time to maturity (in years)": ("years", None, None),
        "Другой показатель": (None, None, None),
        "Отгрузка": (None, None, None),
        "Объём отгрузки": (None, None, None),
        "Площадь": (None, None, None),
        "Storage volume": (None, None, None),
    }
    with TestClient(create_app(settings)) as client:
        for label, _, _ in cases:
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": keys[label]},
            )
            assert response.status_code == 200, response.text
            observations = response.json()["observations"]
            assert [item["value"] for item in observations] == ["3", "5", "7"]
            for item in observations:
                assert (
                    item["unit"]["kind"], item["unit"]["currency"], item["scale_factor"],
                ) == expected[label], label
                factor = expected[label][2] or 1
                assert item["normalized_value"] == str(int(item["value"]) * factor), label


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("depth", [0, 1])
def test_money_copy_inherits_per_physical_cell(
    tmp_path: Path, stream: bool, depth: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        data_dir=tmp_path, embedded_worker=False, graph_stream=stream, json_stream=stream,
        _env_file=None,
    )
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    book = shared_book_dir(tmp_path, _JOB) if depth else dest
    build_xlsx(
        book / "source" / "source.xlsx",
        cell_xfs=[0, 9, 164, 165, 166, 167, 168, 169, 170, 171, 172, 173],
        num_formats={
            164: '0.00 $', 165: '0.00 "м²"',
            166: '0.00"млн руб."', 167: '0.00 "RUB million"',
            168: '0.00 "RUB\'000"',
            169: '0.00 "тыс. руб.";0.00 "млн руб."',
            170: '0.00 "RUB million / RUB thousand"',
            171: '0.00"млн"',
            172: '0.00 "thousand"',
            173: '0.00 "million"',
        },
        sheets=[
            SheetSpec("Отчёт", [
                _text("E3", "тыс. руб."),
                *_ruler(8, "B", "DEF"),
                _text("C8", "Ед. изм."),
                *_amount(9, "B", "DEF", "Долг"),
                _text("B10", "Другой долг"),
                _text("C10", "руб."),
                *[CellSpec(f"{col}10", "2") for col in "DEF"],
                _text("B11", "Источник текста"),
                _text("D11", "Closed"),
                _text("B12", "Отчёт с форматом другого масштаба"),
                CellSpec("D12", "2", style=5),
                CellSpec("E12", "3"),
                CellSpec("F12", "4"),
                _text("B13", "Номинал источника без валюты"),
                CellSpec("D13", "2", style=9),
                CellSpec("E13", "3"),
                CellSpec("F13", "4"),
            ]),
            SheetSpec("Раскрытия", [
                *_ruler(8, "B", "DEF"),
                _text("C8", "Ед. изм."),
                _text("B9", "Заём"),
                CellSpec("D9", "2", formula="'Отчёт'!D9"),
                CellSpec("E9", "2", formula="'Отчёт'!E10"),
                CellSpec("F9", "5", formula="'Отчёт'!F9"),
                _text("B10", "Валюта раскрытия"),
                CellSpec("D10", "2", formula="'Отчёт'!D9", style=2),
                CellSpec("E10", "3", formula="'Отчёт'!E9"),
                CellSpec("F10", "4"),
                _text("B11", "Ставка"),
                CellSpec("D11", "2", formula="'Отчёт'!D9", style=1),
                CellSpec("E11", "3", formula="'Отчёт'!E9"),
                CellSpec("F11", "4", style=2),
                _text("B12", "Единица раскрытия"),
                _text("C12", "млн руб."),
                CellSpec("D12", "2", formula="'Отчёт'!D9"),
                CellSpec("E12", "3"),
                CellSpec("F12", "4"),
                _text("B13", "Площадь раскрытия"),
                _text("C13", "м²"),
                CellSpec("D13", "2", formula="'Отчёт'!D9", style=3),
                CellSpec("E13", "3"),
                CellSpec("F13", "4"),
                _text("B14", "Параметр хранилища"),
                _text("B15", "Статус"),
                _text("D14", "Closed"),
                _text("D15", "Closed"),
                _text("B16", "Условная копия"),
                CellSpec("D16", "2", formula="IF(D14=D15,'Отчёт'!D9,'Отчёт'!D10)"),
                CellSpec("E16", "3", formula="+IF(D14=D15,'Отчёт'!D11,'Отчёт'!E9)"),
                CellSpec("F16", "4", formula="'Отчёт'!F9+0"),
                _text("B17", "Номинал из активного формата"),
                CellSpec("D17", "2", formula="'Отчёт'!D9", style=4),
                CellSpec("E17", "3", formula="'Отчёт'!E9", style=6),
                CellSpec("F17", "4", formula="'Отчёт'!F9", style=7),
                _text("B18", "Номинал в источнике"),
                CellSpec("D18", "2", formula="'Отчёт'!D12"),
                CellSpec("E18", "3", formula="'Отчёт'!E9", style=8),
                CellSpec("F18", "4", formula="'Отчёт'!F9", style=5),
                _text("B19", "Номинал копии без валюты"),
                CellSpec("D19", "2", formula="'Отчёт'!D9", style=9),
                CellSpec("E19", "3", formula="'Отчёт'!E9", style=10),
                CellSpec("F19", "4", formula="'Отчёт'!F9", style=11),
                _text("B20", "Копия источника без валюты"),
                CellSpec("D20", "2", formula="'Отчёт'!D13"),
                CellSpec("E20", "3", formula="'Отчёт'!E9"),
                CellSpec("F20", "4", formula="'Отчёт'!F9"),
                _text("B21", "Вторая копия"),
                CellSpec("D21", "2", formula="D9"),
                CellSpec("E21", "2", formula="E9"),
                CellSpec("F21", "4"),
            ]),
        ],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="synthetic.xlsx", shared_dir=book)
    context = json.loads((dest / "context" / "context.json").read_text())
    rows = [
        r["row_key"] for block in context["blocks"] for r in block["rows"]
        if r["sheet"] == "Раскрытия" and r["row"] in {9, 10, 11, 12, 13, 16, 17, 18, 19, 20, 21}
    ]
    assert len(rows) == 11
    uri = f"/v1/context-jobs/{_JOB}/observations"
    params = {"row_key": rows, "limit": 48, "precedent_depth": depth}
    with TestClient(create_app(settings)) as client:
        response = client.get(uri, params=params)
        head = client.head(uri, params=params)
        cached = client.get(
            uri, params=params, headers={"If-None-Match": head.headers["etag"]}
        )
        source = client.get(uri, params={"q": "Отчёт с форматом другого масштаба"})
    assert source.status_code == 200, source.text
    original = next(
        item for item in source.json()["observations"] if item["source"]["cell"] == "D12"
    )
    # The active format names millions and the banner names thousands.
    assert (
        original["unit"]["kind"], original["unit"]["currency"], original["unit"]["scale"],
        original["scale_factor"], original["normalized_value"],
    ) == ("money", "RUB", None, None, "2")
    assert response.status_code == 200, response.text
    assert head.headers["etag"] == response.headers["etag"]
    assert cached.status_code == 304
    values = {item["source"]["cell"]: item for item in response.json()["observations"]}
    if depth:
        assert [item["cell"] for item in values["D9"]["formula"]["precedents"]] == ["D9"]
    expected = {
        "D9": ("2", "RUB", 1000, "2000"),
        "E9": ("2", "RUB", 1, "2"),
        "F9": ("5", None, None, "5"),
        "D10": ("2", "USD", None, "2"),
        "E10": ("3", "USD", None, "3"),
        "D11": ("2", None, None, "2"),
        "E11": ("3", "RUB", 1000, "3000"),
        "D12": ("2", "RUB", 1000000, "2000000"),
        "D13": ("2", None, None, "2"),
        "D16": ("2", "RUB", 1000, "2000"),
        "E16": ("3", None, None, "3"),
        "F16": ("4", None, None, "4"),
        "D17": ("2", "RUB", None, "2"),
        "E17": ("3", "RUB", 1000, "3000"),
        "F17": ("4", "RUB", 1000, "4000"),
        "D18": ("2", "RUB", None, "2"),
        "E18": ("3", "RUB", None, "3"),
        "F18": ("4", "RUB", None, "4"),
        "D19": ("2", None, None, "2"),
        "E19": ("3", "RUB", 1000, "3000"),
        "F19": ("4", None, None, "4"),
        # D13 is RUB with the banner scale unset. The copy keeps that currency.
        "D20": ("2", "RUB", None, "2"),
        "E20": ("3", "RUB", 1000, "3000"),
        "D21": ("2", "RUB", 1000, "2000"),
        "E21": ("2", "RUB", 1, "2"),
    }
    assert {
        addr: (
            values[addr]["value"], values[addr]["unit"]["currency"],
            values[addr]["scale_factor"], values[addr]["normalized_value"],
        )
        for addr in expected
    } == expected
    graph = json.loads((dest / "graph/graph.json").read_text())
    links = {item["cell"]: item for item in graph["links"]}
    assert links["Раскрытия!D9"]["value_source_cell"] == "Отчёт!D9"
    assert links["Раскрытия!D16"]["value_source_cell"] == "Отчёт!D9"
    assert links["Раскрытия!D21"]["value_source_cell"] == "Раскрытия!D9"
    assert "value_source_cell" not in links["Раскрытия!E16"]

    # A changed IR cache invalidates the old HTTP representation, even at
    # precedent_depth=0 and without changing the graph or context stamp.
    cells = book / "ir/cells.parquet"
    original = pq.read_table(cells)
    changed = original.to_pylist()
    for cell in changed:
        if (cell["sheet"], cell["addr"]) == ("Отчёт", "D9"):
            cell["cached_value"] = "8"
        elif (cell["sheet"], cell["addr"]) == ("Раскрытия", "E9"):
            cell["formula_raw"] = "'Отчёт'!D10"
    replacement = cells.with_name("next-cells.parquet")
    pq.write_table(pa.Table.from_pylist(changed, schema=original.schema), replacement)
    copy_caches = observations.copy_caches
    reads = 0

    def replace_during_projection(path, links):
        nonlocal reads
        found = copy_caches(path, links)
        reads += 1
        if reads == 1:
            replacement.replace(cells)
        return found

    monkeypatch.setattr(observations, "copy_caches", replace_during_projection)
    with TestClient(create_app(settings)) as client:
        raced = client.get(uri, params=params)
        assert reads == 2  # First body was discarded, then rebuilt from the new snapshot.
        # An old validator must miss; a new one and HEAD need only file metadata.
        after = client.get(
            uri, params=params, headers={"If-None-Match": response.headers["etag"]}
        )
        after_head = client.head(uri, params=params)
        refreshed = client.get(uri, params=params, headers={"If-None-Match": after.headers["etag"]})
    assert reads == 3
    assert refreshed.status_code == 304 and not refreshed.content
    assert raced.headers["etag"] == after.headers["etag"] and raced.content == after.content
    assert after.status_code == 200
    assert after.headers["etag"] == after_head.headers["etag"] != response.headers["etag"]
    copies = {item["source"]["cell"]: item for item in after.json()["observations"]}
    assert copies["D9"]["normalized_value"] == "2"
    assert copies["D9"]["scale_factor"] is None
    assert copies["D9"]["unit"]["currency"] is None
    assert copies["E9"]["scale_factor"] is None  # Old graph still points to E10.
    assert copies["D21"]["scale_factor"] is None
    assert copies["D21"]["normalized_value"] == "2"


def _chain_cell(
    row: int,
    cache: str | None,
    formula: str,
    *,
    style: int | None = None,
    empty: bool = False,
    error: bool = False,
    text: bool = False,
) -> CellSpec:
    if empty:
        return CellSpec(f"D{row}", formula=formula, empty_cache=True)
    if error:
        return CellSpec(f"D{row}", "#N/A", type="e", formula=formula)
    if text:
        return CellSpec(f"D{row}", cache, type="str", formula=formula)
    return CellSpec(f"D{row}", cache, formula=formula, style=style)


@pytest.mark.parametrize("stream", [False, True])
def test_second_copy_keeps_a_compatible_scale_and_stops_on_conflict(
    tmp_path: Path, stream: bool,
) -> None:
    """A currency-only middle cell can see the banner. A conflict cannot."""
    settings = Settings(
        data_dir=tmp_path, embedded_worker=False, graph_stream=stream, json_stream=stream,
        _env_file=None,
    )
    dest = tmp_path / "sessions" / "local" / "jobs" / _JOB
    hops = [
        (9, "Совместимая", "2", "'Отчёт'!D9", 1, False, False, False),
        (10, "Конфликт кэша", "7", "'Отчёт'!D9", None, False, False, False),
        (11, "Миллионы", "2", "'Отчёт'!D9", 2, False, False, False),
        (12, "Отображение", "2", "'Отчёт'!D9", 3, False, False, False),
        (13, "Своя единица", "2", "'Отчёт'!D9", None, False, False, False),
        (14, "Группировка", "2", "'Отчёт'!D9", 4, False, False, False),
        (15, "Общая", "2", "'Отчёт'!D9", None, False, False, False),
        (16, "Пустой кэш", None, "'Отчёт'!D9", None, True, False, False),
        (17, "Ошибка", None, "'Отчёт'!D9", None, False, True, False),
        (18, "Текст", "2,00", "'Отчёт'!D9", None, False, False, True),
        (19, "Десятичный кэш", "2.00", "'Отчёт'!D9", None, False, False, False),
        (20, "Европейская копия", "2", "'Отчёт'!D10", 5, False, False, False),
        (21, "Американская копия", "2", "'Отчёт'!D11", 6, False, False, False),
    ]
    build_xlsx(
        dest / "source" / "source.xlsx",
        cell_xfs=[0, 164, 165, 166, 167, 168, 169],
        num_formats={
            164: '0.00 "RUB"',
            165: '0.00"млн"',
            166: "0.0,",
            167: "#,##0.00",
            168: '0.00 "EUR"',
            169: '0.00 "USD"',
        },
        sheets=[
            SheetSpec("Отчёт", [
                _text("E3", "тыс. руб."),
                *_ruler(8, "B", "D"),
                _text("C8", "Ед. изм."),
                _text("B9", "Долг"),
                CellSpec("D9", "2"),
                _text("B10", "Долг EUR"),
                _text("C10", "EURk"),
                CellSpec("D10", "2"),
                _text("B11", "Долг USD"),
                _text("C11", "USDk"),
                CellSpec("D11", "2"),
            ]),
            SheetSpec("Раскрытие", [
                *_ruler(8, "B", "D"),
                _text("C8", "Ед. изм."),
                *[
                    cell
                    for row, label, cache, formula, style, empty, error, text in hops
                    for cell in [
                        _text(f"B{row}", label),
                        *([_text(f"C{row}", "EURm")] if label == "Своя единица" else []),
                        _chain_cell(
                            row, cache, formula, style=style, empty=empty, error=error, text=text,
                        ),
                    ]
                ],
            ]),
            SheetSpec("Сверка", [
                *_ruler(8, "B", "D"),
                *[
                    cell
                    for row, label, *_rest in hops
                    for cell in [
                        _text(f"B{row}", label),
                        CellSpec(f"D{row}", "2", formula=f"Раскрытие!D{row}"),
                    ]
                ],
            ]),
        ],
    )
    Pipeline(settings).run(dest, job_id=_JOB, source_filename="copy-chain.xlsx")
    published = json.loads((dest / "context" / "context.json").read_text())
    rows = {
        (row["sheet"], row["label"]): row
        for block in published["blocks"]
        for row in block["rows"]
    }
    own = rows["Раскрытие", "Своя единица"]
    assert (own["unit"], own["hints"]["currency"], own["scale_factor"]) == (
        "money", "EUR", 1_000_000,
    )
    # The inherited multiplier stays off context.json.
    assert rows["Сверка", "Общая"]["scale_factor"] is None
    keys = [row["row_key"] for row in rows.values() if row["label"] in {hop[1] for hop in hops}]
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": keys, "limit": 48},
        )
    assert response.status_code == 200, response.text
    found = {
        (item["source"]["sheet"], item["label"]): (
            item["value"], item["unit"]["currency"], item["scale_factor"], item["normalized_value"],
        )
        for item in response.json()["observations"]
    }
    inherited = ("2", "RUB", 1000, "2000")
    raw = ("2", None, None, "2")
    expected = {
        ("Раскрытие", "Совместимая"): inherited,
        ("Сверка", "Совместимая"): inherited,
        ("Раскрытие", "Конфликт кэша"): ("7", None, None, "7"),
        ("Сверка", "Конфликт кэша"): raw,
        ("Сверка", "Миллионы"): raw,
        ("Сверка", "Отображение"): raw,
        ("Сверка", "Своя единица"): raw,
        ("Раскрытие", "Группировка"): inherited,
        ("Сверка", "Группировка"): inherited,
        ("Раскрытие", "Общая"): inherited,
        ("Сверка", "Общая"): inherited,
        ("Сверка", "Пустой кэш"): raw,
        ("Сверка", "Ошибка"): raw,
        ("Сверка", "Текст"): raw,
        ("Раскрытие", "Десятичный кэш"): ("2.00", "RUB", 1000, "2000"),
        ("Сверка", "Десятичный кэш"): inherited,
        ("Раскрытие", "Европейская копия"): ("2", "EUR", 1000, "2000"),
        ("Сверка", "Европейская копия"): ("2", "EUR", 1000, "2000"),
        ("Раскрытие", "Американская копия"): ("2", "USD", 1000, "2000"),
        ("Сверка", "Американская копия"): ("2", "USD", 1000, "2000"),
    }
    assert {key: found[key] for key in expected} == expected
    middle_millions = found["Раскрытие", "Миллионы"]
    assert middle_millions[2] != 1000 and middle_millions[3] != "2000"
    assert found["Раскрытие", "Своя единица"][1:] == ("EUR", 1_000_000, "2000000")
    graph = json.loads((dest / "graph" / "graph.json").read_text())
    links = {item["cell"]: item for item in graph["links"]}
    assert links["Раскрытие!D9"]["value_source_cell"] == "Отчёт!D9"
    assert links["Раскрытие!D19"]["value_source_cell"] == "Отчёт!D9"
    assert links["Раскрытие!D16"]["value_source_cell"] == "Отчёт!D9"
    assert "Отчёт!D9" in links["Раскрытие!D10"]["refs"]
    assert "value_source_cell" not in links["Раскрытие!D10"]
    assert "value_source_cell" not in links["Сверка!D10"]
    assert "value_source_cell" not in links["Раскрытие!D17"]
    assert "value_source_cell" not in links["Раскрытие!D18"]


@pytest.fixture(scope="module", params=["cycle", "independent"])
def copy_chain_book(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest,
) -> tuple[Path, bool]:
    cyclic = request.param == "cycle"
    path = tmp_path_factory.mktemp("copy-chain") / "source.xlsx"
    rows = [
        ("LoopAnchor", "Циклический долг (тыс. руб.)", "LoopMid!D9" if cyclic else None),
        ("LoopMid", "Заём в цикле", "LoopAnchor!D9"),
        ("LoopTail", "Долг после цикла", "LoopMid!D9"),
        ("LocalCurrency", "Долг по выписке", "LoopMid!D9"),
        ("SelfCopy", "Самоссылка", "SelfCopy!D9"),
    ]
    build_xlsx(path, cell_xfs=[0, 164], num_formats={164: '0.00 "RUB"'}, sheets=[
        SheetSpec(sheet, [
            *_ruler(8, "B", "DEF"),
            _text("B9", label),
            CellSpec("D9", "2", formula=formula, style=1 if sheet == "LocalCurrency" else None),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ])
        for sheet, label, formula in rows
    ])
    return path, cyclic


@pytest.fixture(scope="module")
def reordered_copy_chain_book(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def cells(label: str, *specs: CellSpec) -> list[CellSpec]:
        return [*_ruler(12, "C", "GHI"), _text("C13", label), *specs, CellSpec("I13", "4")]

    return build_xlsx(
        tmp_path_factory.mktemp("reordered-copy-chain") / "source.xlsx",
        cell_xfs=[0, 164],
        num_formats={164: '0.00 "RUB"'},
        sheets=[
            SheetSpec("Result", cells(
                "Долг по договорам", CellSpec("G13", "2", formula="Bridge!G13"),
                CellSpec("H13", "2", formula="Bridge!H13"),
            )),
            SheetSpec("Second", cells(
                "Заём к возврату", CellSpec("G13", "2", formula="First!G13"),
            )),
            SheetSpec("Independent", [
                *cells("Outstanding debt (USD thousands)", CellSpec("H13", "2")),
                _text("D12", "Unit"), _text("D13", "USDk"),
            ]),
            SheetSpec("Bridge", cells(
                "Долг к выплате", CellSpec("G13", "2", formula="Disclosure!G13"),
                CellSpec("H13", "2", formula="Independent!H13"),
            )),
            SheetSpec("FormatCopy", cells(
                "Раскрытие по формату", CellSpec("G13", "2", formula="FormatOrigin!G13"),
            )),
            SheetSpec("Disclosure", cells(
                "Долг по балансу (тыс. руб.)", CellSpec("G13", "2", formula="First!G13"),
                CellSpec("H13", "2"),
            )),
            SheetSpec("First", cells(
                "Заём к погашению", CellSpec("G13", "2", formula="Second!G13"),
            )),
            SheetSpec("FormatOrigin", cells("Долг по первичке", CellSpec("G13", "2", style=1))),
        ],
    )


def _publish_copy_chain(
    tmp_path: Path, source: Path, stream: bool, *, columnar: bool | None = None,
) -> tuple[Settings, Path]:
    settings = Settings(
        data_dir=tmp_path, embedded_worker=False, _env_file=None,
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        layout_columnar_facts=stream if columnar is None else columnar,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
        redis_url=f"unix://{tmp_path}/unused.sock",
    )
    dest = session_job_dir(tmp_path, _JOB)
    shared = shared_book_dir(tmp_path, _JOB)
    book = shared / "source" / "source.xlsx"
    book.parent.mkdir(parents=True)
    book.write_bytes(source.read_bytes())
    Pipeline(settings).run(dest, job_id=_JOB, source_filename=source.name, shared_dir=shared)
    return settings, dest


@pytest.mark.parametrize("stream", [False, True])
def test_unit_like_row_names_keep_period_values(tmp_path: Path, stream: bool) -> None:
    labels = ["USD (ЦБ)", "млн USD (факт)", "% (план)", "EUR/USD, прогноз", "USD/RUB (ЦБ)"]
    cells = [
        *_ruler(8, "B", "DEF"),
        _text("C8", "Ед. изм."),
        *_amount(9, "B", "DEF", "Доход"),
        _text("B10", "тыс. руб."),
        _text("B11", "USD (справочно)"),
    ]
    for row, label in enumerate(labels, 12):
        cells.append(_text(f"B{row}", label))
        cells.extend(CellSpec(f"{col}{row}", str(n)) for n, col in enumerate("DEF", row))
    cells.extend(_amount(17, "B", "DEF", "Расход"))
    cells.append(_text("C17", "млн USD (факт)"))
    source = build_xlsx(tmp_path / "labels.xlsx", sheets=[SheetSpec("Plan", cells)])
    _, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    doc = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    facts = [r for b in doc["blocks"] for r in b["rows"] if r["kind"] == "fact"]
    assert [r["label"] for r in facts] == ["Доход", *labels, "Расход"]
    for row, fact in enumerate(facts[1:-1], 12):
        assert fact["values"] == [str(row), str(row + 1), str(row + 2)]


@pytest.mark.parametrize("currencies", [("USD", "RUB"), ("RUB", "USD"), ("USD", "USD")])
def test_partial_units_require_consensus(currencies):
    from finance_context.models.observation import Observation, ObservationUnit

    chain = ["First!D9", "Last!D9"]
    views = {
        cell: [(Observation.model_construct(
            label="Сумма", value="12", unit=ObservationUnit(kind="money", currency=currency),
        ), None)]
        for cell, currency in zip(chain, currencies, strict=True)
    }
    expected = chain[0] if currencies[0] == currencies[1] else None
    assert observations._money_context_origin(chain, views, {}) == expected


def test_proven_sources_rejects_a_self_copy() -> None:
    assert observations._proven_sources("Debt!D9", {"Debt!D9": "Debt!D9"}) is None


def _debt_units(item: dict) -> tuple:
    assert item["value"] == "2"
    assert item["value_status"] == "cached"
    unit = item["unit"]
    return (
        unit["kind"], unit["currency"], unit["scale"],
        item["scale_factor"], item["normalized_value"],
    )


@pytest.mark.parametrize("stream", [False, True], ids=["ordinary", "streaming"])
def test_copy_cycle_preserves_local_units_and_formula_trace(
    tmp_path: Path, copy_chain_book: tuple[Path, bool], stream: bool,
) -> None:
    source, cyclic = copy_chain_book
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    full_rub = ("money", "RUB", "k", 1000, "2000")
    unscaled = (None, None, None, None, "2")
    local_rub = ("money", "RUB", None, None, "2")
    expected = {
        "LoopAnchor": ("Циклический долг (тыс. руб.)", full_rub),
        "LoopMid": ("Заём в цикле", unscaled if cyclic else full_rub),
        "LoopTail": ("Долг после цикла", unscaled if cyclic else full_rub),
        "LocalCurrency": ("Долг по выписке", local_rub if cyclic else full_rub),
        "SelfCopy": ("Самоссылка", unscaled),
    }
    copy_refs = {"LoopTail!D9": "LoopMid!D9", "LoopMid!D9": "LoopAnchor!D9"}
    if cyclic:
        copy_refs["LoopAnchor!D9"] = "LoopMid!D9"
    graph = json.loads((dest / "graph" / "graph.json").read_text(encoding="utf-8"))
    links = {link["cell"]: link for link in graph["links"]}
    for addr, source in copy_refs.items():
        assert links[addr]["refs"] == [source]
        assert links[addr]["value_source_cell"] == source
    assert "value_source_cell" not in links["SelfCopy!D9"]
    context = json.loads((dest / "context" / "context.json").read_text(encoding="utf-8"))
    local_units = {
        row["sheet"]: (row["unit"], row["hints"].get("currency"), row["scale_factor"])
        for block in context["blocks"] for row in block["rows"] if row["sheet"] in expected
    }
    assert local_units["LoopAnchor"] == ("money", "RUB", 1000)
    assert local_units["LoopMid"] == local_units["LoopTail"] == (None, None, None)

    endpoint = f"/v1/context-jobs/{_JOB}"
    uri = f"{endpoint}/observations"
    with TestClient(create_app(settings)) as client:
        for sheet, (label, unit) in expected.items():
            for depth in (0, 3):
                response = client.get(uri, params={"q": label, "precedent_depth": depth})
                assert response.status_code == 200, response.text
                payload = response.json()
                assert payload["schema_version"] == "observation-2"
                item, = [
                    item for item in payload["observations"]
                    if item["source"] == {"sheet": sheet, "cell": "D9"}
                    and item["period_id"] == "2023"
                ]
                assert item["label"] == label
                assert _debt_units(item) == unit
                if sheet == "LoopTail":
                    assert item["formula"]["text"] == "LoopMid!D9"
                    precedents = [
                        (p["row_key"], p["cell"], p["period_id"], p["value"], p["label"])
                        for p in item["formula"]["precedents"]
                    ]
                    assert precedents == ([
                        (f"{parent}|9|{parent}!r8", "D9", "2023", "2", expected[parent][0])
                        for parent in ("LoopMid", "LoopAnchor")
                    ] if depth else [])
                    assert item["formula"]["precedents_total"] == len(precedents)
        trace = client.get(f"{endpoint}/graph/trace", params={"from": "LoopTail!D9"})
        assert trace.status_code == 200, trace.text
    traced = trace.json()
    assert [(node["node_id"], node["depth"]) for node in traced["nodes"]] == [
        ("LoopTail!D9", 0), ("LoopMid!D9", 1), ("LoopAnchor!D9", 2),
    ]
    assert {(edge["source"], edge["target"]) for edge in traced["edges"]} == set(copy_refs.items())
    if cyclic:
        assert traced["stopped"] == "cycle"


@pytest.mark.parametrize("stream", [False, True], ids=["ordinary", "streaming"])
def test_copy_cycle_checks_past_money_label_and_keeps_independent_period(
    tmp_path: Path, reordered_copy_chain_book: Path, stream: bool,
) -> None:
    settings, _ = _publish_copy_chain(tmp_path, reordered_copy_chain_book, stream)
    uri = f"/v1/context-jobs/{_JOB}/observations"
    with TestClient(create_app(settings)) as client:
        response = client.get(uri, params={"q": "Долг по договорам"})
        assert response.status_code == 200, response.text
        results = {
            (item["source"]["sheet"], item["source"]["cell"], item["period_id"]): _debt_units(item)
            for item in response.json()["observations"]
            if item["period_id"] in ("2023", "2024")
        }
        assert results == {
            ("Result", "G13", "2023"): (None, None, None, None, "2"),
            ("Result", "H13", "2024"): ("money", "USD", "k", 1000, "2000"),
        }
        response = client.get(uri, params={"q": "Раскрытие по формату", "period_id": "2023"})
        assert response.status_code == 200, response.text
        item, = response.json()["observations"]
        assert item["source"] == {"sheet": "FormatCopy", "cell": "G13"}
        assert item["period_id"] == "2023"
        assert _debt_units(item) == ("money", "RUB", None, None, "2")


def _cyclic_copy_book(path: Path) -> Path:
    """A=B, B=A, C=B. The copied D9 caches are 2, and A is labeled «тыс. руб.»."""
    rows = (
        ("LoopAnchor", "Циклический долг (тыс. руб.)", "LoopMid!D9"),
        ("LoopMid", "Заём в цикле", "LoopAnchor!D9"),
        ("LoopTail", "Долг после цикла", "LoopMid!D9"),
    )
    return build_xlsx(path, sheets=[
        SheetSpec(sheet, [
            *_ruler(8, "B", "DEF"),
            _text("B9", label),
            CellSpec("D9", "2", formula=formula),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ])
        for sheet, label, formula in rows
    ])


def _legacy_observation_validator(
    dest: Path,
    book: Path,
    settings: Settings,
    *,
    row_key: list[str] | None,
    q: str | None,
    period_id: list[str] | None,
    limit: int,
    precedent_depth: int,
    representation_version: int | None = None,
) -> tuple[str, ObservationInputs]:
    """Observation ETag for this snapshot using a fixed route tuple.

    ``representation_version=None`` is main ``4c279736``: selector, limit,
    depth, ``trace_range_members`` and ``ObservationInputs.cache_key()``.
    ``1`` is the tuple on ``ed8572c``. Neither follows the tuple the route
    builds now.
    """
    inputs = ObservationInputs.capture(dest, book, with_trace=bool(precedent_depth))
    key = (
        *((representation_version,) if representation_version is not None else ()),
        row_key,
        q,
        period_id,
        limit,
        precedent_depth,
        settings.trace_range_members,
        inputs.cache_key(),
    )
    variant = sha256(json_bytes(key)).hexdigest()
    etag = strong_etag(
        _schema_id(ObservationDocument), _content_sha256(dest), variant=variant,
    )
    return etag, inputs


@pytest.mark.parametrize("stream", [False, True], ids=["ordinary", "streaming"])
def test_copy_cycle_rejects_stale_observation_etag(tmp_path: Path, stream: bool) -> None:
    source = tmp_path / "incoming" / "cycle.xlsx"
    source.parent.mkdir()
    settings, dest = _publish_copy_chain(tmp_path, _cyclic_copy_book(source), stream)
    book = shared_book_dir(tmp_path, _JOB)
    depth = 0
    limit = 24
    params = {
        "q": "Долг после цикла",
        "period_id": "2023",
        "precedent_depth": depth,
        "limit": limit,
    }
    legacy, before = _legacy_observation_validator(
        dest, book, settings,
        row_key=None,
        q="Долг после цикла",
        period_id=["2023"],
        limit=limit,
        precedent_depth=depth,
    )
    uri = f"/v1/context-jobs/{_JOB}/observations"
    with TestClient(create_app(settings)) as client:
        response = client.get(uri, params=params, headers={"If-None-Match": legacy})
        assert response.status_code == 200, response.text
        current = response.headers["etag"]
        assert current.startswith('"') and not current.startswith("W/")
        assert current != legacy
        item, = response.json()["observations"]
        assert item["source"] == {"sheet": "LoopTail", "cell": "D9"}
        assert item["period_id"] == "2023"
        assert item["value"] == "2"
        assert item["normalized_value"] == "2"
        assert item["unit"]["currency"] is None
        assert item["scale_factor"] is None
        cached = client.get(uri, params=params, headers={"If-None-Match": current})
    assert cached.status_code == 304
    assert cached.headers["etag"] == current
    assert not cached.content
    after = ObservationInputs.capture(dest, book, with_trace=bool(depth))
    assert after == before


def _self_copy_book(path: Path) -> Path:
    """Direct self-copy, two hops, and one IF selecting either branch."""
    def sheet(name: str, label: str, formula: str | None) -> SheetSpec:
        return SheetSpec(name, [
            *_ruler(8, "B", "DEF"),
            _text("B9", label),
            CellSpec("D9", "2", formula=formula),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ])

    return build_xlsx(path, sheets=[
        sheet("Договоры", "Остаток (тыс. руб.)", "D9"),
        sheet("Выписка", "Сумма по выписке", "Договоры!D9"),
        sheet("Реестр", "Строка реестра", "Выписка!D9"),
        sheet("Источник", "Независимый долг (тыс. руб.)", None),
        sheet("Прямая", "Прямая копия", "Источник!D9"),
        SheetSpec("Признаки", [
            CellSpec("B9", "Да", type="str"), CellSpec("C9", "Да", type="str"),
            CellSpec("B10", "Да", type="str"), CellSpec("C10", "Нет", type="str"),
        ]),
        sheet(
            "ВыборСамо", "Выбор самоссылки",
            "IF(Признаки!B9=Признаки!C9,Договоры!D9,Источник!D9)",
        ),
        sheet(
            "ВыборИсточник", "Выбор источника",
            "IF(Признаки!B10=Признаки!C10,Договоры!D9,Источник!D9)",
        ),
    ])


@pytest.mark.parametrize("stream", [False, True], ids=["ordinary", "streaming"])
def test_self_copy_does_not_lend_its_scale(tmp_path: Path, stream: bool) -> None:
    source = tmp_path / "incoming" / "self.xlsx"
    source.parent.mkdir()
    settings, dest = _publish_copy_chain(tmp_path, _self_copy_book(source), stream)
    book = shared_book_dir(tmp_path, _JOB)
    full_rub = ("money", "RUB", "k", 1000, "2000")
    unscaled = (None, None, None, None, "2")
    expected = {
        "Договоры": full_rub,
        "Выписка": unscaled,
        "Реестр": unscaled,
        "Источник": full_rub,
        "Прямая": full_rub,
        "ВыборСамо": unscaled,
        "ВыборИсточник": full_rub,
    }
    graph = json.loads((dest / "graph" / "graph.json").read_text(encoding="utf-8"))
    links = {link["cell"]: link for link in graph["links"]}
    assert links["Договоры!D9"]["formula"] == "D9"
    assert links["Договоры!D9"]["refs"] == ["Договоры!D9"]
    assert "value_source_cell" not in links["Договоры!D9"]
    assert links["Выписка!D9"]["value_source_cell"] == "Договоры!D9"
    assert links["Реестр!D9"]["value_source_cell"] == "Выписка!D9"
    assert links["ВыборСамо!D9"]["value_source_cell"] == "Договоры!D9"
    assert links["ВыборИсточник!D9"]["value_source_cell"] == "Источник!D9"
    assert "Договоры!D9" in links["ВыборИсточник!D9"]["refs"]
    uri = f"/v1/context-jobs/{_JOB}/observations"
    with TestClient(create_app(settings)) as client:
        for depth in (0, 3):
            for label, unit in (
                ("Остаток (тыс. руб.)", expected["Договоры"]),
                ("Сумма по выписке", expected["Выписка"]),
                ("Строка реестра", expected["Реестр"]),
                ("Независимый долг (тыс. руб.)", expected["Источник"]),
                ("Прямая копия", expected["Прямая"]),
                ("Выбор самоссылки", expected["ВыборСамо"]),
                ("Выбор источника", expected["ВыборИсточник"]),
            ):
                params = {
                    "q": label, "period_id": "2023",
                    "precedent_depth": depth, "limit": 24,
                }
                response = client.get(uri, params=params)
                assert response.status_code == 200, response.text
                item, = [
                    item for item in response.json()["observations"]
                    if item["source"]["cell"] == "D9" and item["period_id"] == "2023"
                ]
                assert _debt_units(item) == unit
        params = {
            "q": "Сумма по выписке", "period_id": "2023",
            "precedent_depth": 0, "limit": 24,
        }
        legacy, before = _legacy_observation_validator(
            dest, book, settings,
            row_key=None, q="Сумма по выписке", period_id=["2023"],
            limit=24, precedent_depth=0, representation_version=1,
        )
        stale = client.get(uri, params=params, headers={"If-None-Match": legacy})
        assert stale.status_code == 200, stale.text
        current = stale.headers["etag"]
        assert current.startswith('"') and not current.startswith("W/")
        assert current != legacy
        item, = stale.json()["observations"]
        assert item["value"] == "2"
        assert item["normalized_value"] == "2"
        assert item["unit"]["currency"] is None
        assert item["scale_factor"] is None
        head = client.head(uri, params=params)
        assert head.status_code == 200
        assert head.headers["etag"] == current
        cached = client.get(uri, params=params, headers={"If-None-Match": current})
    assert cached.status_code == 304
    assert cached.headers["etag"] == current
    assert not cached.content
    after = ObservationInputs.capture(dest, book, with_trace=False)
    assert after == before
    trace_settings = settings
    with TestClient(create_app(trace_settings)) as client:
        trace = client.get(
            f"/v1/context-jobs/{_JOB}/graph/trace", params={"from": "Выписка!D9"},
        )
    assert trace.status_code == 200, trace.text
    traced = trace.json()
    assert traced["stopped"] == "cycle"
    assert ["Выписка!D9", "Договоры!D9"] in [
        [edge["source"], edge["target"]] for edge in traced["edges"]
    ]
    assert ["Договоры!D9", "Договоры!D9"] in [
        [edge["source"], edge["target"]] for edge in traced["edges"]
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("shift", [False, True])
def test_local_currency_captions_override_report(tmp_path: Path, stream: bool, shift: bool) -> None:
    cases = [
        ("Выручка", "млн USD", "USD", 10**6),
        ("Выручка экспорт", "USD mn", "USD", 10**6),
        ("Выручка (млн USD)", None, "USD", 10**6),
        ("Выручка розницы", "млн долл. США", "USD", 10**6),
        ("Выручка опта", "млрд EUR", "EUR", 10**9),
        ("Выручка местная", "тыс. RUB", "RUB", 1000),
        ("Выручка общая", None, "RUB", 1000),
        ("Выручка (млн руб.)", "USD", "USD", 1),
    ]
    name, unit, cols, first = ("D", "E", "FGH", 12) if shift else ("B", "C", "DEF", 9)
    if shift:
        cases.reverse()
    cells = [_text(f"{cols[1]}{first - 6}", "тыс. руб."), _text(f"{name}{first - 1}", "Год")]
    cells.extend(_ruler(first - 1, name, cols)[1:])
    for line, (label, caption, _, _) in enumerate(cases, first):
        cells.append(_text(f"{name}{line}", label))
        if caption:
            cells.append(_text(f"{unit}{line}", caption))
        cells.extend(CellSpec(f"{col}{line}", "12") for col in cols)
    source = build_xlsx(tmp_path / "money.xlsx", sheets=[SheetSpec("Plan", cells)])
    settings, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    ctx = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    rows = {r["row"]: r for b in ctx["blocks"] for r in b["rows"]}
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations", params={"q": "Выручка", "limit": 48}
        )
        response.raise_for_status()
        doc = response.json()
        assert not doc["truncated"]
        assert len(doc["observations"]) == len(cases) * 3
        items = {x["source"]["cell"]: x for x in doc["observations"]}
        for line, (label, caption, currency, factor) in enumerate(cases, first):
            assert rows[line]["label"] == label
            if caption:
                assert (f"{unit}{line}", "unit", caption) in [
                    (c["addr"], c["role"], c["cached_value"]) for c in rows[line]["cells"]
                ]
            for col in cols:
                item = items[f"{col}{line}"]
                assert item["value"] == "12"
                assert item["unit"]["currency"] == currency
                assert item["scale_factor"] == factor
                assert item["normalized_value"] == str(12 * factor)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("other", ["EUR bn", "USD bn", "млн USD"])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_unit_columns_have_no_winner(
    tmp_path: Path, stream: bool, other: str, reverse: bool,
):
    units = ("USD mn", other)
    if reverse:
        units = units[::-1]
    source = build_xlsx(tmp_path / "mixed.xlsx", sheets=[SheetSpec("Report", [
        _text("F3", "тыс. руб."), *_ruler(8, "A", "EFG"), _text("A9", "Продажи"),
        _text("B8", "Ед. изм."), _text("C8", "Ед. изм."),
        _text("B9", units[0]), _text("C9", units[1]),
        *[CellSpec(f"{col}9", "12") for col in "EFG"],
    ])])
    _, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    doc = json.loads((dest / "context" / "context.json").read_text(encoding="utf-8"))
    row, = [r for b in doc["blocks"] for r in b["rows"] if r["label"] == "Продажи"]
    assert {c["addr"] for c in row["cells"] if c["role"] == "unit"} == {"B9", "C9"}
    assert row["hints"]["currency"] == (None if other == "EUR bn" else "USD")
    assert row["scale_factor"] == (10**6 if other == "млн USD" else None)
    assert row["values"] == ["12"] * 3
    assert row["normalized_values"] == ["12000000" if other == "млн USD" else None] * 3


@pytest.mark.parametrize("stream", [False, True])
def test_active_dimensions_veto_money_banner(tmp_path: Path, stream: bool):
    cases = [
        ("Срок", '0" дней"', "30", None),
        ("Отсрочка", '0" days";0" RUB"', "12", None),
        ("Поставка", '0" RUB";0" шт."', "-5", None),
        ("Остаток", '0" RUB";0" RUB";0" units"', "0", None),
        ("Партия", '[>=10]0" units";0" RUB"', "12", None),
        ("Выручка за 30 дней", '0" RUB";0" days"', "30", "money"),
        ("Ставка", "0%", "0.5", "rate"),
        ("Поступления", r"0\%", "30", "money"),
        ("Курс USD/RUB", "General", "90", "ratio"),
        ("Стоимость", '0" руб./т"', "50", "price"),
    ]
    cells = [_text("E3", "тыс. руб."), *_ruler(8, "B", "DEF")]
    formats = {}
    for i, (label, fmt, value, _) in enumerate(cases, 1):
        formats[163 + i] = fmt
        cells.append(_text(f"B{10 + i}", label))
        cells.extend(CellSpec(f"{col}{10 + i}", value, style=i) for col in "DEF")
    source = build_xlsx(
        tmp_path / "formats.xlsx", sheets=[SheetSpec("Plan", cells)],
        num_formats=formats, cell_xfs=[0, *formats],
    )
    _, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    doc = json.loads((dest / "context" / "context.json").read_text(encoding="utf-8"))
    rows = {r["label"]: r for b in doc["blocks"] for r in b["rows"]}
    for label, _, value, kind in cases:
        row = rows[label]
        assert row["unit"] == kind
        if kind == "money":
            assert row["scale_factor"] == 1000
        else:
            assert row["normalized_values"][0] == value
            assert row["scale_factor"] is None
            if kind != "price":
                assert row["hints"]["currency"] is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", [
    "exact", "fold", "cycle", "self", "mismatch", "space", "if", "else", "usd", "own",
    "missing", "error", "unknown", "leading",
])
def test_sheet_spelling_in_proven_copy_chain(
    tmp_path: Path, case: str, stream: bool, reverse: bool,
):
    name = {"space": "Data Set ", "leading": " Data Set"}.get(case, "Data Set")
    spelling = name if case == "exact" else name.swapcase()
    anchor = "'mID'!D9" if case == "cycle" else None
    if case == "self":
        anchor = "'data set'!D9"
    middle = f"'{spelling}'!D9"
    if case in {"if", "else", "unknown"}:
        middle = f'IF(taIL!B2=tail!B3,{middle},tail!D9)'
    origin = "13" if case == "cycle" else "2"
    value = "7" if case == "mismatch" else origin
    cache = {"missing": None, "error": "#N/A"}.get(case, value)
    test = CellSpec("B2", "2") if case == "unknown" else _text("B2", "Да")
    sheets = [
        SheetSpec(name, [
            *_ruler(8, "B", "DEF"), _text("B9", "Долг (тыс. руб.)"),
            CellSpec("D9", origin, formula=anchor),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ]),
        SheetSpec("Mid", [
            *_ruler(8, "B", "DEF"), _text("B9", "Обязательства"),
            CellSpec("D9", cache, formula=middle, style=1 if case == "usd" else None,
                     type="e" if case == "error" else None),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ]),
        SheetSpec("Tail", [
            test, _text("B3", "Нет" if case == "else" else "Да"),
            *_ruler(8, "B", "DEF"), _text("B9", "Копия долга"),
            CellSpec("D9", value, formula="Mid!D9" if case == "exact" else "mid!D9",
                     style=1 if case == "own" else None),
            CellSpec("E9", "3"), CellSpec("F9", "4"),
        ]),
    ]
    if case in {"space", "leading"}:
        sheets.append(SheetSpec("Data Set", [CellSpec("D9", "9")]))
    source = build_xlsx(
        tmp_path / "chain.xlsx", sheets=sheets[::-1] if reverse else sheets,
        cell_xfs=[0, 164], num_formats={164: '0.00 "USD"'},
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    context = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    units = {
        row["sheet"]: (row["hints"].get("currency"), row["scale_factor"])
        for block in context["blocks"] for row in block["rows"] if row["row"] == 9
    }
    assert units[name] == ("RUB", 1000)
    assert units["Mid"] == ("USD" if case == "usd" else None, None)
    assert units["Tail"] == ("USD" if case == "own" else None, None)
    graph = json.loads((dest / "graph" / "graph.json").read_text(encoding="utf-8"))
    links = {item["cell"]: item for item in graph["links"]}
    assert links["Mid!D9"]["formula"] == middle
    assert f"{name}!D9" in links["Mid!D9"]["refs"]
    assert links["Tail!D9"]["refs"] == ["Mid!D9"]
    assert links["Tail!D9"].get("value_source_cell") == (None if case == "error" else "Mid!D9")
    expected = {
        "mismatch": None, "else": "Tail!D9", "error": None, "unknown": None,
    }.get(case, f"{name}!D9")
    assert links["Mid!D9"].get("value_source_cell") == expected
    if case == "self":
        assert links[f"{name}!D9"].get("value_source_cell") is None
    with TestClient(create_app(settings)) as client:
        trace = client.get(f"/v1/context-jobs/{_JOB}/graph/trace", params={"from": "Tail!D9"})
        trace.raise_for_status()
        edges = {(edge["source"], edge["target"]) for edge in trace.json()["edges"]}
        assert {("Tail!D9", "Mid!D9"), ("Mid!D9", f"{name}!D9")} <= edges
        if case in {"space", "leading", "exact"}:
            route = f"/v1/context-jobs/{_JOB}/graph/trace"
            for addr, target in (("Mid!D9", f"{name}!D9"), (f"{name}!D9", "Mid!D9")):
                direction = "precedents" if addr == "Mid!D9" else "dependents"
                params = {"from": addr + "  ", "direction": direction}
                result = client.get(route, params=params)
                result.raise_for_status()
                assert target in {node["node_id"] for node in result.json()["nodes"]}
                markdown = client.get(route + ".md", params=params)
                markdown.raise_for_status()
                assert target in markdown.text
        if case in {"space", "leading"}:
            back = client.get(
                f"/v1/context-jobs/{_JOB}/graph/trace",
                params={"from": f"{name}!D9", "direction": "dependents"},
            )
            back.raise_for_status()
            assert {node["node_id"] for node in back.json()["nodes"]} == {
                f"{name}!D9", "Mid!D9", "Tail!D9",
            }
        route = f"/v1/context-jobs/{_JOB}/observations"
        params = {"q": "Копия долга", "precedent_depth": 3, "limit": 24}
        headers = {}
        if case == "leading":
            stale, _ = _legacy_observation_validator(
                dest, shared_book_dir(tmp_path, _JOB), settings, row_key=None, period_id=None,
                representation_version=3, **params,
            )
            headers = {"If-None-Match": stale}
        response = client.get(route, params=params, headers=headers)
        assert response.status_code == 200, response.text
        assert not response.json()["truncated"]
        if case == "leading":
            headers = {"If-None-Match": response.headers["etag"]}
            for request in (client.get, client.head):
                assert request(route, params=params, headers=headers).status_code == 304
        item, = [x for x in response.json()["observations"] if x["source"]["cell"] == "D9"]
        assert item["value"] == value
        assert item["period_id"] == "2023"
        assert item["formula"]["text"] == ("Mid!D9" if case == "exact" else "mid!D9")
        if case == "own":
            assert item["unit"]["currency"] == "USD"
            assert item["scale_factor"] is None and item["normalized_value"] == value
        elif case in {"cycle", "self", "mismatch", "else", "usd", "missing", "error", "unknown"}:
            assert item["normalized_value"] == value
            assert item["unit"]["currency"] is None and item["scale_factor"] is None
        else:
            assert item["normalized_value"] == "2000"
            assert item["unit"]["currency"] == "RUB" and item["scale_factor"] == 1000


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("date1904", [False, True])
def test_boolean_caches_never_become_amounts(tmp_path: Path, stream: bool, date1904: bool):
    from xml.etree import ElementTree
    from zipfile import ZipFile

    serials = ("0", "59", "60", "61", "61.5")
    dates = SheetSpec("Dates", [
        CellSpec(f"{col}{row}", value, type="n", style=style)
        for row, value in enumerate(serials, 1)
        for style, col in enumerate("ABC")
    ])
    source = build_xlsx(tmp_path / "flags.xlsx", date1904=date1904, sheets=[
        SheetSpec("Plan", [
            _text("E3", "тыс. руб."), *_ruler(8, "B", "DEFG"),
            _text("B9", "Продажи в регионе"),
            CellSpec("D9", "1", type="b"), CellSpec("E9", "0", type="b"),
            CellSpec("F9", "1", formula="1=1", type="b"),
            CellSpec("G9", "0", formula="1=2", type="b"),
            _text("B10", "Продажи оптом"),
            CellSpec("D10", "1", formula="2-1", type="n"),
            CellSpec("E10", "0", formula="1-1", type="n"),
            CellSpec("G10", "#N/A", formula="NA()", type="e"),
            _text("B11", "Продажи в розницу"),
            CellSpec("D11", "0", formula="1=2", type="b"),
            CellSpec("E11", "1", type="n"), CellSpec("F11", "0", type="n"),
            _text("B12", "Продажи за период"),
            CellSpec("D12", "0", type="n"), CellSpec("E12", "1", type="n"),
            _text("B13", "Продажи flag"),
            CellSpec("D13", "1"), CellSpec("E13", "0"),
            _text("B14", "Продажи всего"), CellSpec("D14", "12", type="n"),
            _text("B15", "Продажи номер периода"),
            CellSpec("D15", "0"), CellSpec("E15", "1"),
            _text("B16", "Продажи по коду"),
            CellSpec("D16", "1", formula='"1"', type="str"),
            CellSpec("E16", "0", formula='"0"', type="str"),
            CellSpec("F16", formula='""', type="str", empty_cache=True),
            CellSpec("G16", formula="D10"),
            _text("B17", "Продажи по ссылке"),
            CellSpec("D17", "1", formula="D10", type="str"),
            CellSpec("E17", "1", formula="D9", type="b"),
            CellSpec("F17", "1", formula="D10", type="n"),
            CellSpec("G17", "0", formula="E10", type="n"),
            _text("B18", "Продажи по коду текстом"),
            _text("D18", "0"), CellSpec("E18", "1", type="n"),
            CellSpec("F18", "0", formula="D18", type="str"),
            CellSpec("G18", "0", formula="F18", type="str"),
        ]),
        dates,
    ], num_formats={164: "yyyy-mm-dd", 165: "[>=61]yyyy-mm-dd;0"}, cell_xfs=[0, 164, 165])
    with ZipFile(source) as book:
        xml = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
    cells = {c.get("r"): c for c in xml.iterfind(".//{*}c")}
    for addr, typ, raw, formula in [
        ("D9", "b", "1", None), ("E9", "b", "0", None),
        ("F9", "b", "1", "1=1"), ("G9", "b", "0", "1=2"),
        ("D10", "n", "1", "2-1"), ("E10", "n", "0", "1-1"),
        ("G10", "e", "#N/A", "NA()"), ("D11", "b", "0", "1=2"),
        ("E11", "n", "1", None), ("F11", "n", "0", None),
        ("D12", "n", "0", None), ("E12", "n", "1", None),
        ("D14", "n", "12", None),
        ("D16", "str", "1", '"1"'), ("E16", "str", "0", '"0"'),
        ("F16", "str", "", '""'), ("G16", None, None, "D10"),
        ("D17", "str", "1", "D10"), ("E17", "b", "1", "D9"),
        ("F17", "n", "1", "D10"), ("G17", "n", "0", "E10"),
    ]:
        cell = cells[addr]
        assert (cell.get("t"), cell.findtext("{*}v"), cell.findtext("{*}f")) == (typ, raw, formula)
    settings, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    shared = shared_book_dir(tmp_path, _JOB)
    context = json.loads((dest / "context" / "context.json").read_text(encoding="utf-8"))
    row, = [r for b in context["blocks"] for r in b["rows"] if r["label"] == "Продажи в регионе"]
    assert row["scale_factor"] is None
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations", params={"q": "Продажи", "limit": 48}
        )
        response.raise_for_status()
        items = {x["source"]["cell"]: x for x in response.json()["observations"]}
    for addr in ("D9", "E9", "F9", "G9", "D11"):
        item = items[addr]
        assert item["value"] == ("TRUE" if addr in ("D9", "F9") else "FALSE")
        assert item["value_status"] == "cached"
        assert item["normalized_value"] is None
        assert item["scale_factor"] is None and item["unit"]["currency"] is None
    assert items["F9"]["formula"]["text"] == "1=1"
    for addr, value in (("D16", "1"), ("E16", "0"), ("D17", "1"),
                        ("D18", "0"), ("F18", "0"), ("G18", "0")):
        item = items[addr]
        assert item["value"] == value and item["value_status"] == "cached"
        assert item["normalized_value"] is None
        assert item["scale_factor"] is None and item["unit"]["currency"] is None
    for addr in ("F16", "G16"):
        assert items[addr]["value_status"] == "empty"
        assert items[addr]["formula"]["text"] is not None
    assert items["G10"]["scale_factor"] is None
    assert items["E17"]["value"] == "TRUE" and items["E17"]["scale_factor"] is None
    assert items["F17"]["normalized_value"] == items["E18"]["normalized_value"] == "1000"
    graph = json.loads((dest / "graph" / "graph.json").read_text(encoding="utf-8"))
    links = {item["cell"]: item for item in graph["links"]}
    assert "Plan!D10" in links["Plan!D17"]["refs"]
    assert links["Plan!D17"].get("value_source_cell") is None
    assert links["Plan!E17"]["value_source_cell"] == "Plan!D9"
    assert links["Plan!F17"]["value_source_cell"] == "Plan!D10"
    assert links["Plan!F18"]["value_source_cell"] == "Plan!D18"
    assert links["Plan!G18"]["value_source_cell"] == "Plan!F18"
    assert links["Plan!G16"]["value_source_cell"] == "Plan!D10"
    assert not response.json()["truncated"]
    assert len(items) == len(response.json()["observations"])
    assert items["D13"]["scale_factor"] is None
    assert items["D15"]["scale_factor"] is None
    assert items["D14"]["normalized_value"] == "12000"
    for addr in ("D10", "E11", "E12"):
        assert items[addr]["normalized_value"] == "1000"
        assert items[addr]["unit"]["currency"] == "RUB"
    for addr in ("E10", "F11", "D12"):
        assert items[addr]["value_status"] == "zero_explicit"
        assert items[addr]["normalized_value"] == "0"
        assert items[addr]["scale_factor"] == 1000
    assert items["F10"]["value_status"] == "empty"
    assert items["G10"]["value"] == "#N/A"
    from finance_context.layout.stage import _load_layout_sheet_cells

    _, sheets = _load_layout_sheet_cells(shared)
    for stage in ("raw", "ir"):
        records = pq.read_table(shared / stage / "cells.parquet").to_pylist()
        dates_by_cell = {
            r["addr"]: (r["cache_type"], r["cached_value"]) for r in records
            if r["sheet"] == "Dates"
        }
        assert dates_by_cell == {
            f"{col}{row}": ("n", value)
            for row, value in enumerate(serials, 1) for col in "ABC"
        }
    for records in (
        pq.read_table(shared / "raw" / "cells.parquet").to_pylist(),
        pq.read_table(shared / "ir" / "cells.parquet").to_pylist(),
        sheets["Plan"],
    ):
        typed = {
            r["addr"]: (r["cache_type"], r["cached_value"]) for r in records
            if r["sheet"] == "Plan"
        }
        assert typed["D9"] == typed["F9"] == ("b", "TRUE")
        assert typed["E9"] == typed["G9"] == ("b", "FALSE")
        assert typed["D10"] == ("n", "1") and typed["E10"] == ("n", "0")
        assert typed["G10"] == ("e", "#N/A")
        assert typed["D16"] == ("str", "1") and typed["E16"] == ("str", "0")
        assert typed["F16"] == ("str", "") and typed["G16"] == (None, None)


@pytest.mark.parametrize("stream", [False, True])
def test_pair_publication(tmp_path: Path, stream: bool, monkeypatch: pytest.MonkeyPatch):
    from tests.context.test_hints import PAIR_CASES

    from finance_context.api.routes import slices

    cells = [_text("E3", "тыс. руб."), *_ruler(8, "B", "DEF"), _text("C8", "Ед. изм.")]
    expected = {}

    def add(label, kind, currency=None, factor=None, *, unit=None, style=None):
        row = 9 + len(expected)
        cells.append(_text(f"B{row}", label))
        if unit:
            cells.append(_text(f"C{row}", unit))
        for col in "DEF":
            formula = f"{col}9" if row > 9 else None
            cells.append(CellSpec(f"{col}{row}", "90", formula=formula, style=style))
        expected[label] = kind, currency, factor

    add("Источник", "money", "RUB", 1000)
    add("Котировка", "ratio", unit="руб./USD", style=1)
    add("Сумма, млн EUR", "ratio", unit="USD/руб.")
    add("Тариф", "price", "RUB", 1, unit="руб./кВт·ч")
    add("Цена", "price", "USD", 1000, unit="тыс. долл./барр.")
    add("Аренда", "price", "RUB", 1, unit="руб./кв. м")
    add("Выручка", "money", "RUB", 1000, unit="тыс. руб./кв.")
    add("Income", "money", "USD", 1, unit="USD/q")
    add("Fuel price", "price", "EUR", 1, unit="EUR/MWh")
    add("Other income", "money", "RUB", 1000, unit="RUB ths.")
    add("Выручка за месяц", "money", "RUB", 1000, unit="тыс. руб. в месяц")
    add("Annual expenses", "money", "USD", 1, unit="USD per annum")
    add("Maintenance costs", "money", "USD", 1, unit="USD/p.a.")
    add("Аванс", "money", "RUB", 1, unit="руб., не в тыс. руб.")
    add("Other cost", "money", "USD", 1, unit="USD, not in thousands")
    add("Close", "ratio", unit="RUB per USD (closing)")
    for label, kind in PAIR_CASES:
        add(label, kind)
    add("Соседняя сумма", "money", "RUB", 1000)
    add("Переоценка USD/RUB, тыс. руб.", "money", "RUB", 1000)
    add("Позиция CAD/JPY", "money", "USD", 10**6, unit="млн USD")
    add("Позиция AUD/NZD", "money", "RUB", style=1)
    middle = 8 + len(expected)
    copy = SheetSpec("Copy", [
        *_ruler(8, "B", "DEF"), _text("B9", "Перенос"),
        *[CellSpec(f"{col}9", "90", formula=f"Plan!{col}{middle}") for col in "DEF"],
        _text("B10", "Копия котировки"),
        *[CellSpec(f"{col}10", "90", formula=f"Plan!{col}10") for col in "DEF"],
        _text("B11", "Перепродажа"),
        CellSpec("D11", "90", formula="Plan!D13"),
        CellSpec("E11", "91", formula="Plan!E13"),
        CellSpec("F11", "90", formula="Plan!F13+0"),
        _text("B12", "Purchase price"),
        *[CellSpec(f"{col}12", "90", formula=f"Plan!{col}17") for col in "DEF"],
        _text("B13", "Other amount"),
        *[CellSpec(f"{col}13", "90", formula=f"Plan!{col}17", style=1) for col in "DEF"],
        _text("B14", "Closing rate"),
        *[CellSpec(f"{col}14", "90", formula=f"Plan!{col}24") for col in "DEF"],
    ])
    rate = SheetSpec("Rates", [
        *_ruler(8, "A", "EFG"), _text("A9", "Курс EUR/CHF"),
        _text("B8", "Ед. изм."), _text("C8", "Ед. изм."),
        _text("B9", "EUR"), _text("C9", "CHF"),
        *[CellSpec(f"{col}9", "90") for col in "EFG"],
    ])
    expected["Курс EUR/CHF"] = "ratio", None, None
    source = build_xlsx(
        tmp_path / "pairs.xlsx", sheets=[SheetSpec("Plan", cells), copy, rate],
        num_formats={164: '0" RUB"'}, cell_xfs=[0, 164],
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    doc = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    rows = {r["label"]: r for b in doc["blocks"] for r in b["rows"]}
    assert expected.keys() <= rows.keys()
    assert rows["Тариф"]["hints"]["unit_per"] == "квт·ч"
    assert rows["Цена"]["hints"]["unit_per"] == "барр."
    markdown = (dest / "context/context.md").read_text(encoding="utf-8")
    assert "| руб./USD |" in markdown
    assert "| руб./кВт·ч |" in markdown
    with TestClient(create_app(settings)) as client:
        for label, (kind, currency, factor) in expected.items():
            row = rows[label]
            normalized = None if kind is None else str(90 * (factor or 1))
            assert row["normalized_values"] == [normalized] * 3, label
            response = client.get(
                f"/v1/context-jobs/{_JOB}/observations", params={"row_key": row["row_key"]},
            )
            response.raise_for_status()
            items = response.json()["observations"]
            assert len(items) == 3
            for item in items:
                assert item["value"] == "90"
                assert item["normalized_value"] == normalized, label
                assert item["scale_factor"] == factor, label
                assert item["unit"]["kind"] == kind, label
                assert item["unit"]["currency"] == currency, label
        response = client.get(f"/v1/context-jobs/{_JOB}/observations", params={"q": "Перенос"})
        response.raise_for_status()
        copies = response.json()["observations"]
        assert len(copies) == 3
        assert all(item["scale_factor"] is None for item in copies)
        key = rows["Копия котировки"]["row_key"]
        uri = f"/v1/context-jobs/{_JOB}/observations"
        params = {"row_key": key}
        for version in (15, 17, 18):
            with monkeypatch.context() as old:
                old.setattr(slices, "_OBSERVATION_REPRESENTATION_VERSION", version)
                previous = client.get(uri, params=params).headers["etag"]
            stale = {"If-None-Match": previous}
            response = client.get(uri, params=params, headers=stale)
            assert response.status_code == 200
            current = response.headers["etag"]
            assert current != previous
            head = client.head(uri, params=params, headers=stale)
            assert (head.status_code, head.headers["etag"], head.content) == (200, current, b"")
            for method in (client.get, client.head):
                repeat = method(uri, params=params, headers={"If-None-Match": current})
                assert repeat.status_code == 304
        copies = response.json()["observations"]
        assert len(copies) == 3
        for item in copies:
            assert item["unit"]["kind"] == "ratio"
            assert item["unit"]["currency"] is None
            assert item["scale_factor"] is None
        keys = [rows[name]["row_key"] for name in ("Перепродажа", "Purchase price", "Other amount")]
        keys.append(rows["Closing rate"]["row_key"])
        response = client.get(uri, params={"row_key": keys})
        response.raise_for_status()
        points = {o["source"]["cell"]: o for o in response.json()["observations"]}
        assert points["D11"]["unit"] == {"kind": "price", "currency": "USD", "scale": "k"}
        assert points["D11"]["normalized_value"] == "90000"
        assert points["D11"]["scale_factor"] == 1000
        assert points["E11"]["unit"]["kind"] is None
        assert points["F11"]["unit"]["kind"] is None
        assert points["D12"]["unit"] == {"kind": "price", "currency": "EUR", "scale": "unit"}
        assert points["D13"]["unit"]["currency"] == "RUB"
        assert points["D13"]["unit"]["kind"] == "money"
        assert points["D14"]["unit"]["kind"] == "ratio"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("currency", "caption"), [("RUB", "тыс. руб."), ("USD", "USD thousand")])
def test_local_display_denomination_does_not_rescale_copy(
    tmp_path: Path, stream: bool, currency: str, caption: str,
) -> None:
    cells = [_text("E3", caption), *_ruler(8, "B", "DEF"), _text("C8", "Ед. изм.")]
    raw = ["1234567", "-2345678", "3456789"]
    for n, name, local, style in [
        (9, "Поступления", currency, None),
        (10, "Заголовок", None, 1),
        (11, "Отчётная сумма", caption, 1),
        (12, "Пересчёт", caption, None),
        (13, "Полный номинал", currency, 1),
        (14, "Stored thousands", caption, 2),
        (15, "Copied thousands", caption, 3),
        (16, "Stale cache", caption, 1),
        (17, "Mixed display", caption, None),
        (18, "Исключение", "не в тыс. руб." if currency == "RUB" else "not in thousands", None),
        (19, "Налог", "не в тысячах (без НДС)" if currency == "RUB"
         else "not in thousands (ex. VAT)", None),
        (20, "Смешанное хранение", caption, None),
        (21, "Different sources", caption, None),
        (22, "Displayed thousands", caption, 1),
    ]:
        cells.append(_text(f"B{n}", name))
        if local:
            cells.append(_text(f"C{n}", local))
        for col, value in zip("DEF", raw, strict=True):
            formula = f"{col}9"
            if n == 9:
                formula = None
            if n == 12:
                formula += "/1000"
                value = str(int(value) / 1000)
            if n in {14, 15, 22}:
                formula = None if n == 14 else f"{col}14"
                value = "123"
            if n == 16:
                value = "7"
            if n == 19:
                formula = f"{col}14"
                value = "123"
            if n == 17:
                style = 1 if col == "D" else None
            if n in {20, 21}:
                style = 1 if col == ("D" if currency == "RUB" else "E") else None
                if not style and n == 20:
                    formula += "/1000"
                    value = str(int(value) / 1000)
                elif not style:
                    formula = f"{col}14"
                    value = "123"
            cells.append(CellSpec(f"{col}{n}", value, formula=formula, style=style))
    source = build_xlsx(
        tmp_path / "display.xlsx", sheets=[SheetSpec("Test", cells)],
        num_formats={164: "#,##0,;[Red](#,##0,)", 165: '0",";0,', 166: r"0\,"},
        cell_xfs=[0, 164, 165, 166],
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    doc = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    rows = {r["row"]: r for b in doc["blocks"] for r in b["rows"]}
    for n in [9, 10, 11, 12, 13, 17, 20]:
        assert rows[n]["normalized_values"] == raw
        assert rows[n]["series"][0]["normalized_values"] == raw
    assert rows[11]["values"] == raw
    assert rows[11]["scale_factor"] is None
    assert rows[11]["hints"]["currency"] == currency
    assert rows[12]["scale_factor"] == 1000
    assert rows[13]["scale_factor"] == 1
    for n in [14, 15]:
        assert rows[n]["normalized_values"] == ["123000"] * 3
        assert rows[n]["scale_factor"] == 1000
    md = (dest / "context/context.md").read_text(encoding="utf-8")
    line, = [line for line in md.splitlines() if "Отчётная сумма" in line]
    assert "1234567" in line and "1234567000" not in line and "×1000" not in line
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": [rows[n]["row_key"] for n in range(9, 23)], "limit": 48},
        )
        response.raise_for_status()
        points = {o["source"]["cell"]: o for o in response.json()["observations"]}
    for col, value in zip("DEF", raw, strict=True):
        for n in [9, 10, 11, 12, 13, 17, 20]:
            assert points[f"{col}{n}"]["normalized_value"] == value
        item = points[f"{col}11"]
        assert item["formula"]["text"] == f"{col}9"
        assert item["value"] == value
        assert item["unit"] == {"kind": "money", "currency": currency, "scale": "unit"}
        assert item["scale_factor"] == 1
        assert points[f"{col}15"]["normalized_value"] == "123000"
        assert points[f"{col}16"]["scale_factor"] is None
        assert rows[18]["scale_factor"] is None
        assert points[f"{col}18"]["scale_factor"] is None
        assert points[f"{col}18"]["normalized_value"] == value
        assert points[f"{col}19"]["scale_factor"] is None
        assert points[f"{col}19"]["normalized_value"] == "123"
        displayed = col == ("D" if currency == "RUB" else "E")
        for n in (20, 21):
            assert points[f"{col}{n}"]["scale_factor"] == (1 if displayed else 1000)
        expected = value if displayed else "123000"
        assert points[f"{col}21"]["normalized_value"] == expected
        assert rows[21]["normalized_values"]["DEF".index(col)] == expected
        assert points[f"{col}22"]["normalized_value"] == "123000"
        assert points[f"{col}22"]["scale_factor"] == 1000
        assert rows[22]["normalized_values"]["DEF".index(col)] == "123000"


@pytest.mark.parametrize("stream", [False, True])
def test_report_display_is_local_even_for_zero_or_filtered_periods(tmp_path: Path, stream: bool):
    cells = [_text("G2", "тыс. руб."), *_ruler(5, "D", "FGHI"), _text("E5", "Ед. изм.")]
    raw = ["0", "0.002", "83000", "-83"]
    for n, label in [(6, "Арендные платежи"), (7, "Взносы"), (8, "Чистые поступления")]:
        cells.append(_text(f"D{n}", label))
        for col, amount in zip("FGHI", raw, strict=True):
            style = 1 if col == "H" and n == 6 else 2 if n == 7 else None
            cells.append(CellSpec(f"{col}{n}", amount, style=style))
    source = build_xlsx(
        tmp_path / "presentation.xlsx", sheets=[SheetSpec("Accounts", cells)],
        cell_xfs=[0, 164, 165], num_formats={164: "#,##0,", 165: "0.00;0.00,;0.00"},
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    document = json.loads((dest / "context/context.json").read_bytes())
    rows = {row["row"]: row for block in document["blocks"] for row in block["rows"]}
    expected = {6: ["0", "2", "83000", "-83000"], 7: ["0", "2", "83000000", "-83"],
                8: ["0", "2", "83000000", "-83000"]}
    uri = f"/v1/context-jobs/{_JOB}/observations"
    params = {"row_key": [rows[n]["row_key"] for n in expected]}
    with TestClient(create_app(settings)) as client:
        data = client.get(uri, params=params).json()
        assert not data["truncated"] and len(data["observations"]) == 12
        points = {o["source"]["cell"]: o for o in data["observations"]}
        assert set(points) == {f"{c}{n}" for n in expected for c in "FGHI"}
        for n, values in expected.items():
            assert rows[n]["values"] == raw
            assert rows[n]["normalized_values"] == values
            assert rows[n]["series"][0]["normalized_values"] == values
            assert rows[n]["scale_factor"] == (1000 if n == 8 else None)
            assert rows[n]["hints"]["scale"] == ("k" if n == 8 else None)
            for i, c in enumerate("FGHI"):
                addr = f"{c}{n}"
                item = points[addr]
                assert item["unit"]["currency"] == "RUB"
                assert item["value_status"] == ("zero_explicit" if i == 0 else "cached")
                assert item["normalized_value"] == values[i]
                assert item["scale_factor"] == (None if addr in {"H6", "I7"} else 1000)

        query = {"row_key": rows[6]["row_key"], "period_id": "2023"}
        first = client.get(uri, params=query)
        assert first.json()["observations"] == [points["F6"]]
        layout = shared_book_dir(tmp_path, _JOB) / "layout/layout.json"
        original = json.loads(layout.read_bytes())
        original["sheets"][0]["axes"][0]["periods"][0]["col"] += 1
        layout.write_text(json.dumps(original), encoding="utf-8")
        for invalid in ("axis", "old", "absent"):
            if invalid == "old":
                layout.write_text("{}", encoding="utf-8")
            if invalid == "absent":
                layout.unlink()
            headers = {"If-None-Match": first.headers["etag"]}
            changed = client.get(uri, params=query, headers=headers)
            assert changed.status_code == 200
            assert changed.json()["observations"][0]["scale_factor"] is None


@pytest.mark.parametrize("stream", [False, True])
def test_copied_quotes_and_prices_under_a_money_banner(tmp_path: Path, stream: bool) -> None:
    cells = [_text("F3", "тыс. руб."), *_ruler(7, "C", "EFG"), _text("D7", "Ед. изм.")]
    for row, label, unit, origin in [
        (8, "Котировка", None, 12),
        (9, "Fuel price", None, 13),
        (10, "Договор", "EUR", 13),
        (11, "Доля", None, 12),
        (12, "Исходный курс", "руб./USD (ЦБ)", None),
        (13, "Contract tariff", "USD per pallet", None),
    ]:
        cells.append(_text(f"C{row}", label))
        if unit:
            cells.append(_text(f"D{row}", unit))
        for col in "EFG":
            cells.append(CellSpec(
                f"{col}{row}", "87", formula=f"{col}" + str(origin) if origin else None,
                style=1 if row == 11 else None,
            ))
    source = build_xlsx(
        tmp_path / "quotes.xlsx", sheets=[SheetSpec("Rates", cells)], cell_xfs=[0, 9],
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    doc = json.loads((dest / "context/context.json").read_text(encoding="utf-8"))
    rows = {r["row"]: r for b in doc["blocks"] for r in b["rows"]}
    assert rows[9]["hints"]["unit_per"] == "pallet"
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": [rows[n]["row_key"] for n in range(8, 12)]},
        )
        response.raise_for_status()
    points = {o["source"]["cell"]: o for o in response.json()["observations"]}
    for n, kind, currency in [
        (8, "ratio", None), (9, "price", "USD"), (10, "money", "EUR"), (11, "rate", None),
    ]:
        assert rows[n]["hints"]["unit"] == kind
        assert rows[n]["normalized_values"] == ["87"] * 3
        for col in "EFG":
            point = points[f"{col}{n}"]
            assert point["normalized_value"] == "87"
            assert point["unit"]["kind"] == kind
            assert point["unit"]["currency"] == currency


@pytest.mark.parametrize("stream", [False, True])
def test_graph_confirmed_measurement(tmp_path: Path, stream: bool) -> None:
    def header() -> list[CellSpec]:
        return [*_ruler(2, "A", "CDE"), _text("B2", "Ед. изм.")]

    raw = ["1234", "-4321", "0"]
    fx, negative, ledger = header(), header(), header()
    for cells, row, label, unit, formula, style in [
        (fx, 3, "Margin", None, None, None),
        (fx, 4, "Closing price", "USD thousands/barrel", None, None),
        (negative, 3, "Тариф", "тыс. руб./т", None, None),
        (negative, 4, "Справочно", "руб./USD", None, None),
        (ledger, 3, "Поправка", None, "-FX!@3", None),
        (ledger, 4, "Цена", None, "'-FX'!@3", None),
        (ledger, 5, "Котировка", "тыс. руб./т", "IF($A$3=$A$3,@6,@4)", None),
        (ledger, 6, "Цикл", None, "@5", None),
        (ledger, 7, "Итого", None, "@5", None),
        (ledger, 8, "Oil tariff", "USD thousands/barrel", "IF($A$3=$A$3,FX!@4,@9)", None),
        (ledger, 9, "Quoted tariff", None, "@8", None),
        (ledger, 10, "Ставка", "руб./USD", "IF($A$3=$A$3,@10,@4)", None),
        (ledger, 11, "Итоговая ставка", None, "@10", None),
        (ledger, 12, "Выручка", "тыс. руб.", None, None),
        (ledger, 13, "Выручка за год", "млн руб.", "@12", 1),
        (ledger, 14, "Reported price", "USD millions/barrel", "FX!@4", 1),
        (ledger, 15, "Capital", "USD millions", None, None),
        (ledger, 16, "Invested capital", "USD billions", "@15", 1),
        (ledger, 17, "Несовместимый масштаб", "млрд руб.", "@12", 1),
        (ledger, 18, "Сопоставимый масштаб", "млрд руб.", "@12", 2),
    ]:
        cells.append(_text(f"A{row}", label))
        if unit:
            cells.append(_text(f"B{row}", unit))
        for col, value in zip("CDE", raw, strict=True):
            cells.append(CellSpec(
                f"{col}{row}", str(-int(value)) if cells is fx and row == 3 else value,
                formula=formula.replace("@", col) if formula else None, style=style,
            ))
    source = build_xlsx(
        tmp_path / "units.xlsx",
        sheets=[SheetSpec("Ledger", ledger), SheetSpec("FX", fx), SheetSpec("-FX", negative)],
        num_formats={164: "#,##0.000,;[Red](#,##0.000,)", 165: "0.00,,"},
        cell_xfs=[0, 164, 165],
    )
    settings, dest = _publish_copy_chain(tmp_path, source, stream)
    path = dest / "context/context.json"
    graph = dest / "graph/graph.json"
    stamp = graph.stat().st_mtime_ns
    first = json.loads(path.read_bytes())["blocks"]
    path.unlink()
    Pipeline(settings).run(
        dest, job_id=_JOB, source_filename=source.name, shared_dir=shared_book_dir(tmp_path, _JOB),
    )
    assert graph.stat().st_mtime_ns == stamp
    assert first == json.loads(path.read_bytes())["blocks"]
    rows = {r["row"]: r for b in first for r in b["rows"] if r["sheet"] == "Ledger"}
    cases = {
        3: (None, None), 4: ("price", 1000), 6: (None, None), 7: (None, None),
        9: ("price", 1000), 11: (None, None), 13: ("money", 1000), 14: ("price", 1000),
        16: ("money", 1000000), 17: ("money", None), 18: ("money", 1000),
    }
    with TestClient(create_app(settings)) as client:
        response = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": [rows[n]["row_key"] for n in cases], "limit": 48},
        )
        response.raise_for_status()
    points = {o["source"]["cell"]: o for o in response.json()["observations"]}
    for n, (kind, factor) in cases.items():
        expected = [str(int(v) * (factor or 1)) for v in raw]
        assert rows[n]["normalized_values"] == expected, n
        assert rows[n]["series"][0]["normalized_values"] == expected, n
        for col, value in zip("CDE", expected, strict=True):
            item = points[f"{col}{n}"]
            assert item["normalized_value"] == value, (col, n)
            assert item["unit"]["kind"] == kind, (col, n)
            assert item["scale_factor"] == factor, (col, n)
