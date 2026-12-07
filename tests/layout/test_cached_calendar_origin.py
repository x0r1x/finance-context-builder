from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.context.observations import build_observations
from finance_context.excel.a1 import index_to_col
from finance_context.models.context import ContextDocument
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _dated(addr: str, day: date, formula: str | None = None) -> CellSpec:
    return CellSpec(addr, str((day-date(1899, 12, 30)).days), formula=formula, style=1)


def _text(addr: str, value: str) -> CellSpec:
    return CellSpec(addr, value, type="inlineStr")


def _scenario(
    root: Path, source: str, start_col: int, top: int, *,
    financial: bool = False, financial_after_helpers: bool = False,
    starts: bool = False,
) -> ContextDocument:
    col = index_to_col(start_col)
    left = index_to_col(start_col - 1)
    first, second = top + 11, top + 16
    end_col = index_to_col(start_col + 8)
    cells = [
        CellSpec(f"{left}{top}", "1"),
        CellSpec(f"{col}{top+2}", "#VALUE!", formula="=1/0", type="e"),
        CellSpec(f"{col}{top+4}", "0", formula=f"=IFERROR(YEAR({col}{top+2})-1900,0)"),
        _dated(f"{col}{top}", date(1901, 1, 1), f"=DATE({col}{top+4}+{left}{top},1,1)"),
        _text(f"{left}{first+1}", "Выручка" if financial else "Номер месяца"),
        _text(f"{left}{first+2}", "Расходы" if financial else "Номер года"),
        _text(f"{left}{second+1}", "Остаток" if financial else "Признак отчётности"),
        _text(f"{left}{second+2}", "Денежный поток" if financial else "Статус отчётности"),
    ]
    if financial_after_helpers:
        cells.append(_text(f"{left}{first+3}", "Капитальные затраты"))
    live = [_text(f"{left}{top+1}", "Операционная выручка")]
    history = [_text(f"{left}{top+1}", "Историческая выручка")]
    direct = [_text(f"{left}{top+2}", "Параметр сценария")]
    indexed = [_text(f"{left}{top+2}", "Допущение сценария")]
    for i in range(5):
        here = index_to_col(start_col+2*i)
        prior = f"{index_to_col(start_col+2*i-2)}{first}" if i else f"{col}{top}"
        increment = "+1" if i else ""
        day = date(1901+i, 1, 1) if starts else date(1901+i, 12, 31)
        month_day = "1,1" if starts else "12,31"
        if financial_after_helpers:
            cells.append(CellSpec(f"{here}{first+3}", str(750+i)))
        month_expr = None if financial else f"=MONTH({here}{first})"
        year_expr = None if financial else f"=YEAR({here}{first})-1900"
        cells.extend([
            _dated(f"{here}{first}", day, f"=DATE(YEAR({prior}){increment},{month_day})"),
            CellSpec(f"{here}{first+1}", "145" if financial else str(day.month),
                     formula=month_expr),
            CellSpec(f"{here}{first+2}", "72" if financial else str(i+1), formula=year_expr),
            _dated(f"{here}{second}", day, f"={here}{first}"),
            CellSpec(f"{here}{second+1}", "19" if financial else str(i % 2)),
            CellSpec(f"{here}{second+2}", "15") if financial else
            _text(f"{here}{second+2}", "не готово"),
        ])
        month, last = ((3, 31), (6, 30), (9, 30), (12, 31))[i % 4]
        year = 2022 + i//4
        live.extend([
            _dated(f"{here}{top}", date(year, month, last), f"=DATE({year},{month},{last})"),
            CellSpec(f"{here}{top+1}", str(100+i)),
        ])
        history.extend([_dated(f"{here}{top}", day), CellSpec(f"{here}{top+1}", str(200+i))])
        direct.extend([
            _dated(f"{here}{top}", day, f"='{source}'!{here}{first}"),
            CellSpec(f"{here}{top+2}", str(40+i)),
        ])
        data_range = f"'{source}'!${col}${first}:${end_col}${first}"
        indexed.extend([
            _dated(f"{here}{top}", day, f"=INDEX({data_range},1,{2*i+1})"),
            CellSpec(f"{here}{top+2}", str(50+i)),
        ])
    sheets = [SheetSpec(source, cells), SheetSpec("Финплан", live)]
    sheets += [SheetSpec("Архив", history)] if financial else [
        SheetSpec("Параметры", direct), SheetSpec("Индексы", indexed),
    ]
    book = root/"source"/"source.xlsx"
    build_xlsx(book, sheets=sheets, num_formats={164: "yyyy-mm-dd"}, cell_xfs=[0, 164])
    Pipeline(Settings(data_dir=root.parent/"data", _env_file=None)).run(
        root, job_id="calendar", source_filename=book.name,
    )
    return ContextDocument.model_validate_json((root/"context"/"context.json").read_bytes())


def _observed(doc: ContextDocument, sheet: str, label: str):
    keys = [row.row_key for block in doc.blocks for row in block.rows
            if row.sheet == sheet and row.label == label]
    assert keys, (sheet, label)
    return build_observations(doc, [], row_keys=keys).observations


@pytest.mark.parametrize(("source", "first", "top"), [("Модель", 5, 9), ("Сводка входов", 10, 27)])
def test_cached_foreign_origin_and_its_mirrors_are_local(
    tmp_path: Path, source: str, first: int, top: int,
) -> None:
    root = tmp_path/"job"
    starts = first != 5
    doc = _scenario(root, source, first, top, starts=starts)
    col = index_to_col(first)
    ir = {(r["sheet"], r["addr"]): r for r in read_parquet(root/"ir"/"cells.parquet")}
    assert [ir[source, f"{col}{row}"]["cached_value"] for row in (top, top+2, top+4)] == [
        "367", "#VALUE!", "0",
    ]
    assert ir[source, f"{col}{top+11}"]["formula_raw"].lstrip("=") == (
        f"DATE(YEAR({col}{top}),{'1,1' if starts else '12,31'})"
    )
    edges = {(e["source"], e["target"]) for e in read_parquet(root/"graph"/"edges.parquet")}
    assert (f"{source}!{col}{top+11}", f"{source}!{col}{top}") in edges
    assert (f"{source}!{col}{top+12}", f"{source}!{col}{top+11}") in edges
    assert [a.id for a in doc.axes] == [f"Финплан!r{top}"]
    for sheet, name, offset in (
        ("Параметры", "Параметр сценария", 40), ("Индексы", "Допущение сценария", 50),
    ):
        actual = _observed(doc, sheet, name)
        assert [(o.source.cell, o.value) for o in actual] == [
            (f"{index_to_col(first+2*i)}{top+2}", str(offset+i)) for i in range(5)
        ]
        assert not any(item.period_id.startswith("190") for item in actual)
    assert [(o.period_id, o.value) for o in _observed(doc, "Финплан", "Операционная выручка")] == [
        (period, str(100+i))
        for i, period in enumerate(["2022Q1", "2022Q2", "2022Q3", "2022Q4", "2023Q1"])
    ]


def test_early_real_financial_axes_and_working_computed_quarters_survive(tmp_path: Path) -> None:
    doc = _scenario(tmp_path/"job", "Данные", 5, 9, financial=True)
    for sheet, label, cell, expected in [
        ("Данные", "Выручка", "E21", "145"), ("Архив", "Историческая выручка", "E10", "200"),
    ]:
        actual = _observed(doc, sheet, label)
        assert [o.period_id for o in actual] == [str(1901+i) for i in range(5)]
        assert (actual[0].source.cell, actual[0].value) == (cell, expected)
    actual = _observed(doc, "Финплан", "Операционная выручка")
    assert [o.period_id for o in actual] == ["2022Q1", "2022Q2", "2022Q3", "2022Q4", "2023Q1"]


def test_helpers_do_not_demote_a_financial_series_in_the_same_span(tmp_path: Path) -> None:
    doc = _scenario(tmp_path/"job", "Смета", 5, 9, financial_after_helpers=True)
    actual = _observed(doc, "Смета", "Капитальные затраты")
    assert [o.period_id for o in actual] == [str(1901+i) for i in range(5)]
    assert [o.value for o in actual] == [str(750+i) for i in range(5)]
