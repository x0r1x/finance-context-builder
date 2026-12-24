"""A broad report caption cannot choose an axis; a narrower, typed field can."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import format_addr
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir

# (row band, first column, last column, caption); physical table = D/E/J.
# None and a number with a time-related name are not authorization to use a year.
_PARENT = (2, 3, 12, "Управленческая отчётность")
_SECTION = (3, 4, 11, "Затраты проекта")
_FIELD = (5, 9, 10, "Отчётный год")
_ID = (5, 9, 10, "Номер раздела")
_SIDE = (5, 12, 13, "Номер раздела")
_CASES = [
    ([_PARENT, _SECTION, _FIELD, _SIDE], True),
    ([_PARENT, _FIELD, (5, 6, 8, "Выбрать сценарий")], True),
    ([_PARENT, (4, 10, 10, "Fiscal year")], True),
    ([_PARENT, (4, 10, 10, "Financial year"), (5, 12, 13, "Year chosen")], True),
    ([_PARENT, _SECTION, _ID], False),
    ([(2, 3, 12, "Свод за 2037"), _FIELD], True),
    ([(2, 3, 12, "Свод за 2037 год"), _FIELD], True),
    ([(2, 3, 12, "Statements for 2037"), _FIELD], True),
    ([(2, 3, 12, "Statements for fiscal year 2037"), _FIELD], True),
    ([(2, 3, 12, "Balances for fiscal year 2037"), _FIELD], True),
    ([(2, 3, 12, "Balances for fiscal year 2038"), _FIELD], False),
    ([(2, 3, 12, "Financial disclosures for FY 2037"), _FIELD], True),
    ([(2, 3, 12, "Financial position for FY 2037"), _FIELD], True),
    ([(2, 3, 12, "Financial position for FY 2038"), _FIELD], False),
    ([(2, 3, 12, "Операционный отчёт за 2037 год"), _FIELD], True),
    ([(2, 3, 12, "Отчёт о движении денежных средств за 2037 год"), _FIELD], True),
    ([(2, 3, 12, "Consolidated financial statements for FY 2037"), _FIELD], True),
    ([(2, 3, 12, "Annual income for fiscal year 2037"), _FIELD], True),
    ([(2, 3, 12, "Total revenue for fiscal year 2037"), _FIELD], True),
    ([(2, 3, 12, "December revenue for fiscal year 2037"), _FIELD], False),
    ([(2, 3, 12, "Октябрьская выручка за 2037 год"), _FIELD], False),
    ([(2, 3, 12, "Первое полугодие за 2037 год"), _FIELD], False),
    ([(2, 3, 12, "First quarter for fiscal year 2037"), _FIELD], False),
    ([(2, 3, 12, "Summary of June revenue for FY 2037"), _FIELD], False),
    ([(2, 3, 12, "Отчёт о мартовской выручке за 2037 год"), _FIELD], False),
    ([(2, 3, 12, "Results for 9M 2037"), _FIELD], False),
    ([(2, 3, 12, "Results for 2037-10-01"), _FIELD], False),
    ([(2, 3, 12, "TTM"), _FIELD], False),
    ([(2, 3, 12, "Результаты Q1"), _FIELD], False),
    ([(2, 3, 12, "Итоги за полугодие"), _FIELD], False),
    ([(2, 3, 12, "June revenue"), _FIELD], False),
    ([(2, 3, 12, "Quarterly accounts"), _FIELD], True),
    ([(2, 3, 12, "Свод за 2040 год"), _FIELD], False),
    ([(2, 3, 12, "Свод за 2037 год"), (5, 10, 10, "Год")], False),
    ([(2, 3, 12, "Balances for FY 2037"), (5, 10, 10, "Year")], False),
    ([(2, 3, 12, "Свод за 2037 год по году открытия 2037"), _FIELD], False),
    ([(2, 3, 12, "Balances for 2037 by vintage 2037"), _FIELD], False),
    ([(2, 3, 12, "Cohort year for fiscal year 2037"), _FIELD], False),
    ([(2, 3, 12, "Год выпуска за 2037"), _FIELD], False),
    ([(2, 3, 12, "Дата выдачи за 2037"), _FIELD], False),
    ([(2, 3, 12, "Opening date for fiscal year 2037"), _FIELD], False),
    (
        [(2, 3, 12, "Balances for FY 2037"), (3, 8, 11, "Financial year"), (5, 10, 10, "Year")],
        False,
    ),
    ([(2, 3, 12, "Balances for FY 2037 by vintage"), _FIELD], False),
    ([(2, 3, 12, "Свод за 2037 год"), _SIDE], False),
    ([(2, 3, 12, "Cost for FY 2040 by commissioning year"), (5, 10, 10, "Year")], False),
    ([(2, 3, 12, "Расходы за 2040 год по году выдачи"), (5, 10, 10, "Год")], False),
    ([(2, 3, 12, "Код группы"), (5, 10, 10, "Календарный год")], False),
    ([(2, 3, 12, "Выручка подразделений"), (5, 10, 10, "Год")], False),
    ([(2, 3, 12, "Разбивка сделок"), (5, 10, 10, "Reporting year")], True),
    ([(2, 3, 12, "FY 2040 revenue"), (5, 10, 10, "Reporting year")], False),
    ([(2, 3, 12, "Год ввода актива"), (5, 10, 10, "Отчётный год")], False),
    ([(2, 3, 12, "Отчётный год"), (5, 10, 10, "Год")], True),
    ([_PARENT, (5, 9, 10, "Reporting year", "hidden")], False),
    ([_PARENT, (5, 9, 10, "Дата паспорта проекта")], False),
    ([_PARENT, (5, 11, 13, "Отчётный год")], False),
    ([_PARENT, (4, 8, 11, "Код транша"), _FIELD], False),
    ([_PARENT, (3, 9, 10, "Reporting year"), (5, 9, 10, "Год погашения")], False),
    ([(2, 4, 12, "Cash flow"), (3, 3, 11, "Reporting group"), _FIELD], False),
    ([_PARENT, (3, 10, 12, "Year"), (5, 9, 10, "Fiscal year")], False),
]


@pytest.mark.parametrize(("bands", "expected"), _CASES)
@pytest.mark.parametrize("stream", [False, True])
def test_scoped_title_ownership(tmp_path: Path, bands, expected, stream):
    # Reverse stubs, translate labels, shift all coordinates in the second layout.
    shift = 3 if stream else 0
    offset = 5 if stream else 0
    name_col, unit_col = (5, 4) if stream else (4, 5)

    def addr(col, row):
        return format_addr(col + shift, row + offset)

    def text(col, row, value):
        return CellSpec(addr(col, row), value=value, type="inlineStr")

    def number(col, row, value):
        return CellSpec(addr(col, row), value=str(value))

    sheet_name = "Income statement" if stream else "Свод по группе"
    label = "Operating cash flow" if stream else "Операционный результат"
    header = 6
    cells = [
        text(name_col, header, "Item" if stream else "Статья"),
        text(unit_col, header, "Unit" if stream else "Ед. изм."),
        number(10, header, 2037),
        text(name_col, header + 1, "Actual" if stream else "Факт"),
        number(10, header + 1, 0),
        text(name_col, header + 2, "Forecast" if stream else "План"),
        number(10, header + 2, 1),
        text(name_col, header + 4, label),
        text(unit_col, header + 4, "тыс. руб."),
        number(10, header + 4, 732),
    ]
    merges = []
    hidden_rows = []
    for row, start, end, caption, *visibility in bands:
        if visibility:
            assert visibility == ["hidden"]
            hidden_rows.append(row + offset)
        cells.append(text(start, row, caption))
        if start < end:
            merges.append(f"{addr(start, row)}:{addr(end, row)}")
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        embedded_worker=False,
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
    )
    job = "d" * 64
    work = shared_book_dir(tmp_path, job)
    build_xlsx(
        work / "source/source.xlsx",
        sheets=[SheetSpec(sheet_name, cells, merges=merges, hidden_rows=hidden_rows)],
    )
    Pipeline(settings).run(session_job_dir(tmp_path, job), job_id=job, shared_dir=work)
    prefix = f"/v1/context-jobs/{job}/"
    with TestClient(create_app(settings)) as api:
        catalog = api.get(prefix + "catalog", params={"q": label})
        catalog.raise_for_status()
        hits = []
        for r in catalog.json()["rows"]:
            obs = api.get(prefix + "observations", params={"row_key": r["row_key"]})
            obs.raise_for_status()
            hits.extend(
                (
                    o["source"]["sheet"],
                    o["source"]["cell"],
                    o["value"],
                    o["unit"]["currency"],
                    o["scale_factor"],
                )
                for o in obs.json()["observations"]
                if o["period_id"] == "2037"
            )
    assert hits == ([(sheet_name, addr(10, header + 4), "732", "RUB", 1000)] if expected else [])
