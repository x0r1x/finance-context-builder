"""A dated group of measures and a separate currency list among side tables."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import index_to_col
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def _example(swap, *, closed=True):
    # Move both tables and put the summary on the opposite side.
    left, right = (15, 5) if swap else (3, 12)
    top = 7 if swap else 4
    cells = []

    def ref(col, row):
        return f"{index_to_col(col)}{top + row}"

    def add(col, row, value, formula=None):
        cells.append(CellSpec(
            ref(col, row), str(value), formula=formula,
            type="inlineStr" if isinstance(value, str) and not formula else None,
        ))

    add(left - 1, -2, "тыс. руб.")
    for start, year, title in [
        (left, 2019, "Поступления"), (right, 2030 if swap else 2026, "Plan" if swap else "Fact")
    ]:
        add(start - 2, 0, "Year")
        for i in (1, 2):
            add(start - 2, i, f"{title} {i}")
        for i in range(4):
            add(start + i, 0, year + i if start == left else f"{i + 1} кв. {year}")
            add(start + i, 1, 110 + i)
            add(start + i, 2, 120 + i)

    amount, detail, total = left + 3, left + 4, right + 3
    add(amount, 5, 2022, ref(amount, 0))
    add(left - 2, 6, "Долг")
    add(amount, 6, "Carrying amount")
    add(detail, 6, "Стоимость портфеля")
    add(right - 2, 6, "Примечание к оценке долга")
    for i, name in enumerate(("Облигации", "Займы", "Кредиты"), 7):
        add(left - 2, i, name)
        add(amount - 1, i, "RUR")
        if i < 9:
            add(amount, i, i)
            add(detail, i, i, ref(amount, i))
            add(right, i, "Section total" if i == 7 else "Other debt")
            add(total - 1, i, "USD" if swap else "RUB")
            add(total, i, 15, f"SUM({ref(amount, 7)}:{ref(amount, 8)})")
        else:
            add(right, i, "Контроль")
            add(total - 1, i, "USD" if swap else "RUB")
            add(total, i, 0, f"{ref(total, 7)}-{ref(total, 8)}")
    merges = [f"{ref(right - 2, 6)}:{ref(total, 6)}"]
    if closed:
        merges.append(f"{ref(amount, 5)}:{ref(detail, 5)}")
    return SheetSpec("Книга", cells, merges=merges), ref, amount, detail, total


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize(("field", "unit", "currency"), [
    ("Стоимость портфеля", "RUR", "RUB"),
    ("USD/RUB", "RUR", None),
    ("руб./USD", "RUR", None),
    ("млн USD", "RUR", None),
    ("тыс. USD", "USDm", None),
    ("тыс. RUB", "RUBm", "RUB"),
    ("млн RUB", "RUR", "RUB"),
])
def test_merged_snapshot_and_local_amounts(tmp_path: Path, stream, swap, field, unit, currency):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
    )
    job = "a" * 64
    dest = session_job_dir(tmp_path, job)
    book = shared_book_dir(tmp_path, job)
    sheet, ref, amount, detail, total = _example(swap)
    cells = {c.addr: c for c in sheet.cells}
    cells[ref(detail, 6)].value = field
    for i in (7, 8):
        cells[ref(amount - 1, i)].value = unit
    build_xlsx(book / "source/source.xlsx", sheets=[sheet])
    Pipeline(settings).run(dest, job_id=job, shared_dir=book, source_filename="book.xlsx")
    context = json.loads((dest / "context/context.json").read_text())
    graph = json.loads((dest / "graph/graph.json").read_text())
    links = {link["cell"]: link for link in graph["links"]}
    with TestClient(create_app(settings)) as client:
        rows = {}
        facts = {}
        for block in context["blocks"]:
            for row in block["rows"]:
                key = row["row_key"]
                rows[key] = row
                response = client.get(
                    f"/v1/context-jobs/{job}/observations",
                    params={"row_key": key, "limit": 48, "precedent_depth": 1},
                )
                response.raise_for_status()
                assert not response.json()["truncated"]
                for item in response.json()["observations"]:
                    if item["value"] is None:
                        continue
                    addr = item["source"]["cell"]
                    assert addr not in facts
                    facts[addr] = item
    for i, label in enumerate(("Облигации", "Займы"), 7):
        a, b, c = ref(amount, i), ref(detail, i), ref(total, i)
        assert {a, b, c} <= facts.keys()
        assert field in rows[facts[b]["row_key"]]["label_path"]
        if field != "Стоимость портфеля":
            assert facts[a]["scale_factor"] == (1000 if unit == "RUR" else 10**6)
            assert facts[b]["value"] == str(i)
            assert facts[b]["unit"]["currency"] == currency
            assert facts[b]["scale_factor"] is None
            assert facts[b]["normalized_value"] is None
            continue
        for addr in (a, b):
            item = facts[addr]
            assert item["value"] == str(i)
            assert item["period_id"] == "2022"
            assert item["label"] == label
            assert item["unit"]["currency"] == "RUB"
            assert item["scale_factor"] == 1000
        assert ref(amount - 1, i) not in facts
        assert "scenario" not in facts[b]
        assert links[f"Книга!{b}"]["value_source_cell"] == f"Книга!{a}"
        assert facts[b]["formula"]["precedents"][0]["row_key"] == facts[a]["row_key"]
        assert facts[c]["period_id"] == f"c{total}"
        assert facts[c]["label"] == ("Section total" if i == 7 else "Other debt")
        assert facts[c]["unit"]["currency"] == ("USD" if swap else "RUB")
        assert facts[c]["value"] == "15"
        assert facts[c]["scale_factor"] == (1 if swap else 1000)
        for addr in (b, c):
            link = links[f"Книга!{addr}"]
            assert link["row_key"] == facts[addr]["row_key"]
            assert link["period_id"] == facts[addr]["period_id"]
    assert ref(detail, 9) not in facts
    assert ref(total, 9) not in facts
    assert facts[ref(total, 1)]["period_id"] == ("2030Q4" if swap else "2026Q4")


@pytest.mark.parametrize("ambiguous", ["unmerged", "scenario", "duplicate", "missing_unit"])
def test_single_date_cannot_give_unrelated_cells_a_period(ambiguous):
    from collections import defaultdict

    from tests.layout.test_detect_rows import _c

    from finance_context.layout.snapshots import snapshot_blocks

    spec, ref, amount, detail, _ = _example(False, closed=ambiguous != "unmerged")
    by_row = defaultdict(list)
    for item in spec.cells:
        if ambiguous == "missing_unit" and item.addr == ref(amount - 1, 8):
            continue
        if item.addr == ref(detail, 6):
            if ambiguous == "scenario":
                item.value = "Факт"
            if ambiguous == "duplicate":
                item.value = "Carrying amount"
        cell = _c("Книга", item.addr, item.value, formula=item.formula)
        if ambiguous != "unmerged" and item.addr == ref(amount, 5):
            cell["merge_end_col"] = detail
        by_row[cell["row"]].append(cell)
    blocks, axes, taken, _ = snapshot_blocks("Книга", by_row, False)
    assert (blocks, axes, taken) == ([], [], set())


@pytest.mark.parametrize(("override", "expected"), [
    ("rate_cell", [None, None]),
    ("price_cell", [1, 1]),
    ("pair", [1, 1]),
    ("corner", [1000000, 1000000]),
    ("unit_heading", [1000000, 1000000]),
    ("unit", [1000000, 1000000]),
    ("local_usd", [1000000, 1000000]),
    ("local_rub", [1000000, 1000000]),
    ("field", [1000000, 1000]),
    ("label", [1000000, 1000000]),
    ("other_currency", [1, 1]),
    ("conflict", [1, 1]),
    ("competing", [1, 1]),
])
def test_local_measurements_outrank_a_copied_date(override, expected):
    from tests.helpers.published import published_context
    from tests.layout.test_detect_rows import _c

    from finance_context.context.observations import build_observations
    from finance_context.layout.detect import detect_layout

    spec, ref, amount, detail, _ = _example(False)
    cells = [_c("Книга", c.addr, c.value, formula=c.formula) for c in spec.cells]
    by_addr = {c["addr"]: c for c in cells}
    by_addr[ref(amount, 5)]["merge_end_col"] = detail
    if override == "rate_cell":
        by_addr[ref(amount - 1, 7)]["cached_value"] = "руб./USD"
    if override == "price_cell":
        by_addr[ref(amount - 1, 7)]["cached_value"] = "руб. за тонну"
    if override == "pair":
        by_addr[ref(1, 7)]["cached_value"] = "Облигации USD/RUB"
    if override in {"corner", "conflict", "pair"}:
        cells.append(_c("Книга", ref(1, 5), "млн руб."))
    if override == "conflict":
        cells.append(_c("Книга", ref(2, 5), "тыс. руб."))
    if override == "unit_heading":
        cells.append(_c("Книга", ref(amount - 1, 6), "RUBm"))
    if override == "unit":
        by_addr[ref(amount - 1, 7)]["cached_value"] = "RUBm"
    if override in ("local_usd", "local_rub"):
        by_addr[ref(amount - 1, 7)]["cached_value"] = f"млн {override[-3:].upper()}"
    if override == "field":
        by_addr[ref(amount, 6)]["cached_value"] = "Carrying amount (RUBm)"
    if override == "label":
        by_addr[ref(1, 7)]["cached_value"] = "Облигации, млн руб."
    if override == "other_currency":
        by_addr[ref(amount - 1, 7)]["cached_value"] = "USD"
    if override == "competing":
        cells.extend(_c("Книга", ref(amount - i, 3), str(2032 - i)) for i in range(4))
        cells.extend([_c("Книга", ref(1, 4), "Резерв"), _c("Книга", ref(amount, 4), "29")])

    layout = detect_layout(cells)
    context = published_context(
        job_id="local-scale", workbook_meta={"sheets": [{"name": "Книга"}]},
        cells=cells, layout=layout,
    )
    found = build_observations(context, [], q="Облигации")
    selected = {o.source.cell: o for o in found.observations}
    pair = [selected[ref(col, 7)] for col in (amount, detail)]
    assert [o.scale_factor for o in pair] == expected
    if override == "rate_cell":
        assert all(o.unit.kind == "ratio" and o.unit.currency is None for o in pair)
        return
    if override == "price_cell":
        assert all(o.unit.kind == "price" for o in pair)
    currency = "USD" if override in ("other_currency", "local_usd") else "RUB"
    assert all(o.unit.currency == currency for o in pair)


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize(("formula", "cached", "local"), [
    ("{s}*1000", "15000", False),
    ("IF(1=0,{s},{s}*1000)", "15000", False),
    ("{s}+IF(1=1,0,Z25)", "15", False),
    ("SUM(Other!{span})", "15", False),
    ("Z25", "15", False),
    ("{s}/1000", "0.015", True),
])
def test_amount_scale_needs_its_own_evidence(swap, formula, cached, local):
    from tests.helpers.published import published_context
    from tests.layout.test_detect_rows import _c

    from finance_context.context.observations import build_observations
    from finance_context.layout.detect import detect_layout
    from finance_context.layout.models import Layout

    spec, ref, amount, detail, total = _example(swap)
    cells = [_c("Книга", c.addr, c.value, formula=c.formula) for c in spec.cells]
    index = {cell["addr"]: cell for cell in cells}
    index[ref(amount, 5)]["merge_end_col"] = detail
    heading = index[ref(total - 5, 6)]
    heading["merge_end_col"] = total
    if local:
        heading["cached_value"] = "Other loans (RUBm)" if swap else "Другие долги, млн руб."
    for i in (7, 8):
        index[ref(total - 1, i)]["cached_value"] = "RUB"
    # Move the unproved amount before the simple total as well as after it.
    plain, changed = (8, 7) if swap else (7, 8)
    span = f"{ref(amount, 7)}:{ref(amount, 8)}"
    index[ref(total, changed)].update(
        formula_raw=formula.format(s=f"SUM({span})", span=span), cached_value=cached,
    )
    if local:
        index[ref(total, plain)].update(formula_raw=None, cached_value="3")
    if formula == "Z25":
        label = index[ref(total - 3, changed)]
        label["cached_value"] += " (RUBk)" if swap else ", тыс. руб."
    layout = Layout.model_validate_json(detect_layout(cells).model_dump_json())
    context = published_context(
        job_id="local-list", workbook_meta={"sheets": [{"name": "Книга"}]},
        cells=cells, layout=layout,
    )
    facts = {
        o.source.cell: o
        for label in ("Section total", "Other debt")
        for o in build_observations(context, [], q=label).observations
    }
    before, after = (facts[ref(total, i)] for i in (plain, changed))
    assert before.scale_factor == (1_000_000 if local else 1000)
    assert before.normalized_value == ("3000000" if local else "15000")
    assert after.value == cached
    assert after.period_id == f"c{total}"
    assert after.unit.currency == "RUB"
    if formula == "Z25":
        assert (after.scale_factor, after.normalized_value) == (1000, "15000")
    else:
        assert after.scale_factor == (1_000_000 if local else None)
        assert after.normalized_value == ("15000" if local else None)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("swap", [False, True])
def test_unknown_denomination_survives_copy(tmp_path: Path, stream: bool, swap: bool):
    from tests.context.test_report_header_units import (
        _JOB,
        _legacy_observation_validator,
        _publish_copy_chain,
        _ruler,
        _text,
    )

    spec, ref, amount, _, total = _example(swap)
    spec.name = "Report"
    cells = {c.addr: c for c in spec.cells}
    for i in (7, 8):
        cells[ref(total - 1, i)].value = "RUB"
    plain, changed = (8, 7) if swap else (7, 8)
    subtotal = f"SUM({ref(amount, 7)}:{ref(amount, 8)})"
    origin = ref(total, changed)
    cells[origin].formula = f"IF(1=0,{subtotal},{subtotal}*1000)"
    cells[origin].value = "15000"
    mirror = SheetSpec("Copy", [
        *_ruler(8, "B", "DEF"), _text("B9", "Перенос"),
        CellSpec("D9", "15000", formula=f"Report!{origin}"),
        CellSpec("E9", "7"), CellSpec("F9", "8"),
    ])
    source = build_xlsx(tmp_path / "copy.xlsx", sheets=[spec, mirror])
    settings, dest = _publish_copy_chain(tmp_path, source, stream, columnar=stream)
    url = f"/v1/context-jobs/{_JOB}/observations"
    context = json.loads((dest / "context/context.json").read_text())
    copy, = [r for b in context["blocks"] for r in b["rows"] if r["label"] == "Перенос"]
    assert copy["values"] == ["15000", "7", "8"]
    assert copy["normalized_values"] == [None, "7", "8"]
    assert copy["series"][0]["normalized_values"] == copy["normalized_values"]
    assert copy["series"][0]["local_normalized_values"] == {"0": "15000"}
    keys = [r["row_key"] for b in context["blocks"] for r in b["rows"]
            if r["label"] in ("Section total", "Other debt")]
    assert len(keys) == 2
    with TestClient(create_app(settings)) as client:
        response = client.get(url, params={"row_key": keys})
        response.raise_for_status()
        assert not response.json()["truncated"]
        rows = {r["source"]["cell"]: r for r in response.json()["observations"]}
        assert rows[ref(total, plain)]["normalized_value"] == "15000"
        assert rows[ref(total, plain)]["scale_factor"] == 1000
        stale, _ = _legacy_observation_validator(
            dest, shared_book_dir(tmp_path, _JOB), settings, row_key=None, q="Перенос",
            period_id=None, limit=24, precedent_depth=0, representation_version=3,
        )
        params = {"q": "Перенос"}
        fresh = client.get(url, params=params)
        fresh.raise_for_status()
        assert not fresh.json()["truncated"]
        copies = {r["source"]["cell"]: r for r in fresh.json()["observations"]}
        assert copies["E9"]["normalized_value"] == "7"
        for item in (rows[origin], copies["D9"]):
            assert item["value"] == "15000"
            assert item["unit"] == {"kind": "money", "currency": "RUB", "scale": None}
            assert item["scale_factor"] is None
            assert item["normalized_value"] is None
        for request in (client.get, client.head):
            headers = {"If-None-Match": stale}
            assert request(url, params=params, headers=headers).status_code == 200
            headers = {"If-None-Match": fresh.headers["etag"]}
            assert request(url, params=params, headers=headers).status_code == 304
