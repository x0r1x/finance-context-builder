"""One reported year is legitimate only when the workbook identifies its column."""

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import index_to_col, parse_addr
from finance_context.layout.detect import detect_layout
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def _book(en):
    col, row, period = (4, 12, 13) if en else (2, 4, 7)
    name, unit, year = (index_to_col(c) for c in (col, col + 1, period))
    if en:
        name, unit = unit, name
    sheet = "Report B" if en else "Отчёт подразделения"
    labels = (
        ["Item", "Unit", "Actual", "Forecast"] if en else ["Статья", "Ед. изм.", "Факт", "Прогноз"]
    )
    body = (
        ["Uncached", "Formula zero", "Physical zero", "No amount", "Linked"]
        if en
        else ["Без кеша", "Ноль в формуле", "Введённый ноль", "Нет суммы", "По ссылке"]
    )
    cells = [
        CellSpec(f"{name}{row}", labels[0], type="inlineStr"),
        CellSpec(f"{unit}{row}", labels[1], type="inlineStr"),
        CellSpec(f"{year}{row}", "2032"),
    ]
    for i, flag in enumerate(labels[2:], 1):
        cells += [
            CellSpec(f"{name}{row + i}", flag, type="inlineStr"),
            CellSpec(f"{year}{row + i}", str(int((i == 1) != en))),
        ]
    keys = []
    for i, label in enumerate(body, 4):
        addr = f"{year}{row + i}"
        keys.append(addr)
        cells += [
            CellSpec(f"{name}{row + i}", label, type="inlineStr"),
            CellSpec(f"{unit}{row + i}", "тыс. руб.", type="inlineStr"),
        ]
        if i == 4:
            cells.append(CellSpec(addr, formula="12-12"))
        elif i == 5:
            cells.append(CellSpec(addr, "0", formula="12-12"))
        elif i == 6:
            cells.append(CellSpec(addr, "0"))
        elif i == 8:
            cells.append(CellSpec(addr, "0", formula=keys[2]))
    return SheetSpec(sheet, list(reversed(cells)) if en else cells), body, keys


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("en", [False, True])
def test_reported_period_preserves_source_cache_and_lineage(tmp_path, stream, en):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        embedded_worker=False,
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
    )
    job = "b" * 64
    dest, work = session_job_dir(tmp_path, job), shared_book_dir(tmp_path, job)
    book, labels, cells = _book(en)
    build_xlsx(work / "source/source.xlsx", sheets=[book])
    Pipeline(settings).run(dest, job_id=job, shared_dir=work, source_filename="report.xlsx")
    base = f"/v1/context-jobs/{job}/"
    with TestClient(create_app(settings)) as api:
        observations = []
        for label, addr in zip(labels, cells, strict=True):
            response = api.get(base + "catalog", params={"q": label})
            response.raise_for_status()
            rows = [r for r in response.json()["rows"] if r["label"] == label]
            assert len(rows) == 1, (label, response.json())
            response = api.get(base + "observations", params={"row_key": rows[0]["row_key"]})
            response.raise_for_status()
            [obs] = response.json()["observations"]
            assert obs["source"] == {"sheet": book.name, "cell": addr}
            assert obs["period_id"] == "2032"
            assert obs["unit"]["currency"] == "RUB"
            assert obs["scale_factor"] == 1000
            observations.append(obs)
        assert [(o["value"], o["value_status"]) for o in observations] == [
            (None, "empty"),
            ("0", "zero_explicit"),
            ("0", "zero_explicit"),
            (None, "not_applicable"),
            ("0", "zero_explicit"),
        ]
        assert [(o.get("formula") or {}).get("text") for o in observations] == [
            "12-12",
            "12-12",
            None,
            None,
            cells[2],
        ]
        for i, predecessor in [(0, None), (4, cells[2])]:
            origin = observations[i]["source"]
            addr = f"{origin['sheet']}!{origin['cell']}"
            response = api.get(
                base + "graph/trace",
                params={
                    "from": addr,
                    "direction": "precedents",
                    "depth": 1,
                },
            )
            response.raise_for_status()
            nodes = {n["node_id"] for n in response.json()["nodes"]}
            assert nodes == ({addr, f"{book.name}!{predecessor}"} if predecessor else {addr})


@pytest.mark.parametrize(
    "variant",
    [
        "amount_not_header",
        "missing_flags",
        "flags_conflict",
        "neighbor",
        "untagged",
        "quarter_axis",
        "detached_year",
        "ordinary_year",
        "hidden_period",
        "remote_data",
        "money_format",
    ],
)
def test_no_unwarranted_single_period(variant):
    book, _, _ = _book(False)
    spec = {c.addr: c for c in book.cells}
    if variant == "amount_not_header":
        spec["C4"].value = "Значение"
    elif variant == "missing_flags":
        del spec["B5"]
    elif variant == "flags_conflict":
        spec["G6"].value = "1"
    elif variant == "neighbor":
        spec["K4"] = CellSpec("K4", "Левый остаток", type="inlineStr")
    elif variant == "untagged":
        spec = {k: v for k, v in spec.items() if k in {"G4", "B8", "G8"}}
    elif variant == "ordinary_year":
        spec["G4"].value = "Итого"
        spec["G9"].value = "2032"
        spec["G9"].formula = None
    elif variant == "quarter_axis":
        spec["G5"] = CellSpec("G5", "1 кв. 2032")
        spec["H5"] = CellSpec("H5", "2 кв. 2032")
        spec["H8"] = CellSpec("H8", "10")
        spec["H9"] = CellSpec("H9", "20")
    elif variant == "detached_year":
        spec["K4"] = CellSpec("K4", "2026")
        spec["L4"] = CellSpec("L4", "2027")
        spec["K8"] = CellSpec("K8", "10")
        spec["L8"] = CellSpec("L8", "20")
    cells = []
    for addr, c in spec.items():
        col, row = parse_addr(addr)
        if variant == "remote_data" and row >= 8:
            row += 200
            addr = f"{index_to_col(col)}{row}"
        cells.append(
            dict(
                sheet=book.name,
                col=col,
                row=row,
                addr=addr,
                cached_value=c.value,
                number_format='#,##0 "RUB"' if variant == "money_format" and addr == "G4" else None,
                formula_raw=c.formula,
                hidden=False,
            )
        )
    axes = (
        detect_layout(
            cells, hidden_columns={book.name: {7}} if variant == "hidden_period" else None
        )
        .sheets[0]
        .axes
    )
    assert not any(len(a.periods) == 1 and a.periods[0].period_key == "2032" for a in axes)
