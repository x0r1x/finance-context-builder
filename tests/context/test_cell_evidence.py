"""Physical evidence and mutation controls. Run diagnose_cell_units.py for open defects."""

from copy import deepcopy
from dataclasses import replace
from html import escape

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from lxml import html
from markdown_it import MarkdownIt
from tests.context.cell_checks import (
    check_axes,
    check_complete,
    check_markdown,
    check_projections,
    physical_years,
)
from tests.context.cell_oracle import Cell, Measure, address, column
from tests.context.cell_publication import publish

from finance_context.api.app import create_app
from finance_context.models.context import ContextDocument
from finance_context.render import markdown
from finance_context.render.markdown import render_markdown
from finance_context.settings import Settings


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def stream(request):
    return request.param


@pytest.fixture(scope="module")
def original(tmp_path_factory, stream):
    return publish(tmp_path_factory.mktemp("evidence"), stream)


@pytest.fixture(scope="module", params=["adjacent", "wide"])
def tables(tmp_path_factory, request, stream):
    name = request.param
    root = tmp_path_factory.mktemp(name)
    session = "local" if name == "adjacent" else "check-42"
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SESSION_ID", "another-session")
        result = publish(root, stream, name, session)
    return header_control(result)


def row_at(book, sheet, number, label_col=1):
    row, = (
        r for b in book.context["blocks"] if b["sheet"] == sheet and b["label_col"] == label_col
        for r in b["rows"] if r["row"] == number
    )
    return row


def item_at(doc, sheet, addr):
    item, = (o for o in doc["observations"] if o["source"] == {"sheet": sheet, "cell": addr})
    return item


def test_original_publication(original):
    assert original.source["План", "C7"] == Cell("n", "0.25", number_format="0.0%")
    assert original.source["Depot", "D5"] == Cell("n", "0", "6+6")
    assert original.source["Depot", "E5"] == Cell("n", None, "6+6")
    assert original.source["План", "C6"] == original.source["План", "C8"] == Cell("n", "84")
    assert len(original.expected) == 42
    # Exact attachment and header completeness are checked separately on this same
    # unmodified publication in diagnose_cell_units.py. Protect existing bindings here.
    check_projections(original)
    for sheet, addr in (
        ("План", "B5"), ("План", "B6"), ("План", "B7"), ("План", "B8"),
        ("План", "D18"), ("Depot", "B3"), ("Depot", "B4"), ("Depot", "B5"),
    ):
        assert original.index[sheet, addr]["row_key"]


def header_control(publication):
    """Check the real outputs first. Supply missing headers only on a positive test double."""
    issues = check_projections(publication)
    assert all("missing unit header" in issue for issue in issues), issues
    if not issues:
        return publication
    with pytest.raises(AssertionError, match="missing unit header"):
        check_complete(publication)
    book = publication.positive_copy()
    for sheet in book.layout["sheets"]:
        for block in sheet["blocks"]:
            header = block["axis"]["row"]
            for row in block["rows"]:
                published = row_at(book, sheet["name"], row["row"], block["label_col"])
                for cells in (row["cells"], published["cells"]):
                    for cell in cells:
                        if cell.get("header") is None:
                            key = sheet["name"], address(cell["col"], header)
                            if key in book.source:
                                cell["header"] = book.source[key].value
    check_complete(book)
    return book


@pytest.fixture(scope="module")
def complete(original):
    """Positive control only. Fill the missing caption links in a deep copy.

    Keep every original key, axis, point and measure. Never pass this copy off
    as a pipeline result. A mutation test must first pass the full strict check.
    """
    book = original.positive_copy()
    plan, = (s for s in book.layout["sheets"] if s["name"] == "План")
    for block in plan["blocks"]:
        header = block["axis"]["row"]
        col, letter = (2, "B") if header == 2 else (4, "D")
        for layout in block["rows"]:
            number = layout["row"]
            addr = f"{letter}{number}"
            if ("План", addr) not in book.source:
                continue
            row = row_at(book, "План", number)
            cell = {"role": "unit", "header": "Ед. изм.", "col": col}
            layout["cells"] = [cell]
            row["cells"] = [dict(cell, addr=addr, cached_value=book.source["План", addr].value)]
            book.index["План", addr]["row_key"] = row["row_key"]
            book.traces["План", addr][0]["row_key"] = row["row_key"]
    book.markdown = render_markdown(ContextDocument.model_validate(book.context))
    return header_control(book)


def test_regressions_also_fail_before_filling_the_known_gaps(original):
    # Keep the original gaps present. These assertions must catch an independent
    # corruption even without asking the strict check to reject those gaps.
    check_projections(original)
    for change in ("owners", "deleted", "column", "normalized"):
        book = deepcopy(original)
        if change == "owners":
            a, b = (book.index["План", addr] for addr in ("A3", "A15"))
            a["row_key"], b["row_key"] = b["row_key"], a["row_key"]
        elif change == "deleted":
            del book.index["План", "A3"]
        elif change == "column":
            row_at(book, "План", 6)["cells"][0]["col"] = 4
        else:
            for doc in (book.direct, book.limited, book.full):
                item_at(doc, "План", "F15")["normalized_value"] = "777"
        with pytest.raises(AssertionError):
            check_projections(book)


def test_adjacent_tables_and_limit(tables):
    if ("Склад", "A2") in tables.source:
        assert len(tables.full["observations"]) == 18
        assert item_at(tables.full, "Склад", "C3")["period_id"] == "2024"
        assert item_at(tables.full, "Склад", "J3")["period_id"] == "2034"
    else:
        assert len(tables.direct["observations"]) == 54
        assert [len(d["observations"]) for _, d in tables.batches] == [48, 6]
        assert item_at(tables.batches[-1][1], "Warehouse", "AC16")["period_id"] == "2024"


def test_session_from_environment_and_wrong_reader(tmp_path, monkeypatch, stream):
    monkeypatch.setenv("SESSION_ID", "nonlocal_17")
    book = publish(tmp_path, stream, "adjacent")
    check_complete(book)
    job, = (tmp_path / "sessions/nonlocal_17/jobs").iterdir()
    settings = Settings(
        session_id="local", data_dir=tmp_path, embedded_worker=False,
        redis_url=f"unix://{tmp_path}/unused.sock", _env_file=None,
    )
    with TestClient(create_app(settings)) as other:
        assert other.get(f"/v1/context-jobs/{job.name}/context.json").status_code == 404


def rename_keys(book, mapping):
    def rename(obj):
        if isinstance(obj, dict):
            return {k: rename(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [rename(v) for v in obj]
        return mapping.get(obj, obj)

    # Relabel only the outputs. OOXML and manual annotations remain untouched.
    for name in ("context", "catalog", "index", "layout", "traces", "direct", "limited",
                 "full", "limited_query", "full_query", "batches", "links"):
        setattr(book, name, rename(getattr(book, name)))
    book.markdown = render_markdown(ContextDocument.model_validate(book.context))


def test_opaque_keys_can_change_without_changing_meaning(tables):
    book = deepcopy(tables)
    tokens = [r["row_key"] for r in book.catalog["rows"]] + [a["id"] for a in book.context["axes"]]
    rename_keys(book, {token: f"opaque-{i}" for i, token in enumerate(tokens)})
    assert book.catalog["rows"][0]["row_key"] == "opaque-0"
    check_complete(book)


def change_catalog_year(book):
    # Locate both observations from the annotated physical tables, regardless
    # of the order of either catalog axes or returned observations.
    left, right = dict.fromkeys(p.axis for p in book.expected)
    ids = check_axes(book, {left, right})
    axis, = (a for a in book.catalog["axes"] if a["id"] == ids[left])
    period = axis["periods"][0]
    before = period["period_key"]
    period["period_key"] = book.source[right.sheet, f"{right.columns[0]}{right.header}"].value
    assert period["period_key"] != before


def test_reordered_catalog_year(tables):
    book = deepcopy(tables)
    book.catalog["axes"].reverse()
    check_complete(book)
    change_catalog_year(book)
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("change", ["owner", "axis", "year", "label", "duplicate", "missing"])
def test_same_keys_cannot_hide_changed_evidence(tables, change):
    book = deepcopy(tables)
    left, right = book.context["blocks"]
    points = book.direct["observations"]
    a, b = points[0], points[len(points) // 2]
    assert a["value"] == b["value"] and a["label"] == b["label"]
    assert a["period_id"] != b["period_id"]
    if change == "owner":
        a["row_key"] = b["row_key"]
    elif change == "axis":
        left["rows"][0]["series"][0]["axis_id"] = right["axis_ids"][0]
    elif change == "year":
        change_catalog_year(book)
    elif change == "label":
        left["label_col"] = right["label_col"]
    elif change == "duplicate":
        book.full["observations"][1] = book.full["observations"][0]
    else:
        book.limited["observations"].pop()
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("change", ["tail", "group", "truncation", "coordinate"])
def test_past_z_and_past_http_cap(tables, change):
    book = deepcopy(tables)
    if book.batches:
        query, doc = book.batches[-1]
        keys = query["row_key"]
    else:
        keys, doc = book.catalog["rows"], book.full
    if change == "tail":
        doc["observations"][-1]["normalized_value"] = "777"
    elif change == "group":
        keys[-1] = keys[0]
    elif change == "truncation":
        book.full["truncated"] = not book.full["truncated"]
    else:
        doc["observations"][-1]["source"]["cell"] = "A1"
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("change", [
    "swap_labels", "missing_label", "foreign_owner", "unit_col", "raw_col", "unit_address",
    "duplicate_unit", "missing_unit", "foreign_header", "quote", "axis", "label_trace",
    "all_links_lost", "timeline", "data_owner", "data_year", "unit_role",
])
def test_label_and_unit_coordinates(complete, change):
    book = deepcopy(complete)
    first, later = (book.index["План", a] for a in ("A3", "A15"))
    row = row_at(book, "План", 6)
    cell = row["cells"][0]
    if change == "swap_labels":
        first["row_key"], later["row_key"] = later["row_key"], first["row_key"]
        for addr in ("A3", "A15"):
            book.traces["План", addr][0]["row_key"] = book.index["План", addr]["row_key"]
    elif change == "missing_label":
        del book.index["План", "A3"]
    elif change == "foreign_owner":
        book.index["План", "B3"]["row_key"] = later["row_key"]
        book.traces["План", "B3"][0]["row_key"] = later["row_key"]
    elif change == "unit_col":
        cell["col"] = 4
    elif change == "raw_col":
        book.raw["План", "B6"]["col"] = 4
    elif change == "unit_address":
        cell["addr"] = "B8"
    elif change == "duplicate_unit":
        row["cells"].append(cell)
    elif change == "missing_unit":
        row_at(book, "План", 3)["cells"].clear()
    elif change == "all_links_lost":
        book.index["План", "B3"]["row_key"] = None
        book.traces["План", "B3"][0]["row_key"] = None
        row_at(book, "План", 3)["cells"].clear()
        book.layout["sheets"][0]["blocks"][0]["rows"][0]["cells"].clear()
    elif change == "timeline":
        book.layout["sheets"][0]["blocks"][0]["timeline_ids"] = ["foreign"]
    elif change == "data_owner":
        book.index["План", "C3"]["row_key"] = later["row_key"]
    elif change == "data_year":
        book.index["План", "C3"]["period_id"] = "2031"
    elif change == "unit_role":
        cell["role"] = "value"
    elif change == "foreign_header":
        cell["header"] = "т"
    elif change == "quote":
        cell["cached_value"] = "USD/руб."
    elif change == "axis":
        book.layout["sheets"][0]["axes"][0]["periods"][1]["col"] = 6
    else:
        book.traces["План", "A3"][0]["cached_value"] = "Итого"
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("projection", ["unit", "hints", "catalog", "direct", "full"])
def test_equal_values_with_different_measures(complete, projection):
    book = deepcopy(complete)
    if projection in ("unit", "hints", "catalog"):
        rows = [row_at(book, "Depot", n) for n in (3, 4)]
        if projection == "catalog":
            rows = [r for r in book.catalog["rows"] if r["sheet"] == "Depot"]
        a, b = rows[:2]
        key = "unit" if projection == "unit" else "hints"
    else:
        doc = getattr(book, projection)
        a, b = (item_at(doc, "Depot", addr) for addr in ("C3", "C4"))
        assert a["value"] == b["value"]
        key = "unit"
    assert a[key] != b[key]
    a[key], b[key] = b[key], a[key]
    with pytest.raises(AssertionError):
        check_complete(book)


def test_limited_measure_swap(tables):
    # Depot is outside the first 24. Put the same conflict inside the default limit.
    book = deepcopy(tables)
    items = book.limited["observations"]
    a, b = items[0], items[3]
    assert a["value"] == b["value"] and a["unit"] != b["unit"]
    a["unit"], b["unit"] = b["unit"], a["unit"]
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("change", ["currency", "denominator", "factor", "scale"])
def test_price_cannot_be_reinterpreted(complete, change):
    book = deepcopy(complete)
    row = row_at(book, "Depot", 4)
    if change == "denominator":
        row["hints"]["unit_per"] = "crate"
    elif change == "scale":
        row["hints"]["scale"] = "m"
    elif change == "currency":
        row["hints"]["currency"] = "USD"
    else:
        row["scale_factor"] = 2
        for doc in (book.direct, book.full):
            item_at(doc, "Depot", "C4")["scale_factor"] = 2
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("projection", [
    "unit", "hints", "catalog", "direct", "limited", "full", "all",
])
def test_no_rate_borrowed_from_another_row(complete, projection):
    book = deepcopy(complete)
    row = row_at(book, "План", 9)
    if projection in ("unit", "all"):
        row["unit"] = "rate"
    if projection in ("hints", "all"):
        row["hints"]["unit"] = "rate"
    if projection in ("catalog", "all"):
        entry, = (r for r in book.catalog["rows"] if r["row_key"] == row["row_key"])
        entry["hints"]["unit"] = "rate"
    for name in ("direct", "limited", "full"):
        if projection in (name, "all"):
            item_at(getattr(book, name), "План", "C9")["unit"]["kind"] = "rate"
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("projection", [
    "row", "series", "direct", "limited", "full", "all_http_and_direct", "all",
])
def test_normalization_against_source(complete, projection):
    book = deepcopy(complete)
    row = row_at(book, "План", 15)
    if projection in ("row", "all"):
        row["normalized_values"][1] = "777"
    if projection in ("series", "all"):
        row["series"][0]["normalized_values"][1] = "777"
    for name in ("direct", "limited", "full"):
        if projection in (name, "all_http_and_direct", "all"):
            item = item_at(getattr(book, name), "План", "F15")
            assert item["normalized_value"] == "12"
            item["normalized_value"] = "777"
    with pytest.raises(AssertionError):
        check_complete(book)


def test_calendar_swap_reaches_markdown(tables):
    book = deepcopy(tables)
    first, second = book.context["axes"]
    ids = check_axes(book, {p.axis for p in book.expected})
    check_markdown(book, ids)
    first["timeline_id"] = second["id"]
    book.layout["sheets"][0]["blocks"][0]["timeline_ids"] = [second["id"]]
    with pytest.raises(AssertionError, match="foreign calendar"):
        check_complete(book)
    with pytest.raises(AssertionError, match="Markdown calendar"):
        check_markdown(book, ids)


@pytest.fixture(scope="module")
def shared(tmp_path_factory, stream):
    book = publish(tmp_path_factory.mktemp("shared"), stream, "shared")
    check_complete(book)
    return book


def test_shared_calendar_keeps_both_local_grids(shared):
    book = deepcopy(shared)
    a, b = book.context["axes"]
    assert a["timeline_id"] == b["timeline_id"]
    assert a["id"] != b["id"]
    assert item_at(book.full, "Порт", "AA7")["period_id"] == "2027"
    b["periods"][0]["col"] = a["periods"][0]["col"]
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.fixture(scope="module")
def money(tmp_path_factory, stream):
    book = publish(tmp_path_factory.mktemp("money"), stream, "million")
    check_complete(book)
    return book


@pytest.mark.parametrize("col,unit,addr,currency", [
    (5, "F8", "G8", "RUB"), (25, "Z8", "AA8", "USD"),
])
def test_millions_in_each_currency(money, col, unit, addr, currency):
    row = row_at(money, "Порт", 8, col)
    assert row["normalized_values"] == ["17000000", "-2125000", "0"]
    assert row["cells"][0]["addr"] == unit
    item = item_at(money.full, "Порт", addr)
    assert item["unit"] == {"kind": "money", "currency": currency, "scale": "m"}
    assert (item["value"], item["normalized_value"]) == ("17", "17000000")
    text = render_markdown(ContextDocument.model_validate(money.context))
    assert f"17 (17000000) [Порт!{addr}]" in text


@pytest.mark.parametrize("change", ["scale", "amount", "both"])
def test_consistent_money_corruption(money, change):
    book = deepcopy(money)
    for col in (5, 25):
        row = row_at(book, "Порт", 8, col)
        key = row["row_key"]
        entry, = (r for r in book.catalog["rows"] if r["row_key"] == key)
        if change != "amount":
            row["hints"]["scale"] = entry["hints"]["scale"] = "unit"
            row["scale_factor"] = 1
        if change != "scale":
            for projection in (row, row["series"][0]):
                projection["normalized_values"] = projection["values"][:]
        for doc in (book.direct, book.limited, book.full):
            for item in doc["observations"]:
                if item["row_key"] == key:
                    if change != "amount":
                        item["scale_factor"] = 1
                        item["unit"]["scale"] = "unit"
                    if change != "scale":
                        item["normalized_value"] = item["value"]
    with pytest.raises(AssertionError):
        check_complete(book)


def test_decimal_lexemes_and_unknown_measure(tmp_path, stream):
    book = publish(tmp_path, stream, "numbers")
    # The diagnostic checks attachment of the free-form caption separately.
    check_projections(book)
    for addr, value in (("J8", "1"), ("G9", "0.000001")):
        assert book.source["Порт", addr].value == "1E-06"
        assert item_at(book.full, "Порт", addr)["normalized_value"] == value
    assert row_at(book, "Порт", 9, 5)["normalized_values"] == [
        "0.000001", "0", "-1.25", "0.375", "12",
    ]
    assert book.source["Порт", "F10"].value == "ящ./смену"
    unknown = item_at(book.full, "Порт", "G10")
    assert unknown["unit"] == {"kind": None, "currency": None, "scale": None}
    unknown["scale_factor"] = 1_000_000
    with pytest.raises(AssertionError):
        check_projections(book)


def test_decimal_precision_does_not_depend_on_float_or_default_context():
    m = Measure("USD m", "million dollars", "money", "USD", scale="m")
    assert m.normalize("-0.000000") == "0"
    assert m.normalize("-1.235E-07") == "-0.1235"
    assert m.normalize("12345678901234567890123456789.012345") == (
        "12345678901234567890123456789012345"
    )


@pytest.mark.parametrize("change", ["missing", "duplicate", "swapped", "owner", "year"])
def test_header_and_block_ownership(money, change):
    book = deepcopy(money)
    for blocks in (book.context["blocks"], book.layout["sheets"][0]["blocks"]):
        left, right = blocks
        if change == "missing":
            left["rows"][0]["cells"][0]["header"] = None
        elif change == "duplicate":
            left["block_id"] = right["block_id"]
        elif change == "swapped":
            left["block_id"], right["block_id"] = right["block_id"], left["block_id"]
    if change in ("owner", "year"):
        key = "Порт", "F6"
        for node in (book.index[key], book.traces[key][0]):
            if change == "owner":
                node["row_key"] = book.index["Порт", "Z7"]["row_key"]
            else:
                node["period_id"] = "2028"
    with pytest.raises(AssertionError):
        check_complete(book)


def test_foreign_header_binding_reaches_trace(tmp_path, stream):
    book = publish(tmp_path, stream, "headers", "port-01")
    check_complete(book)
    key = "Порт", "F6"
    owner = book.index["Порт", "Z7"]["row_key"]
    assert owner and book.traces[key][0]["row_key"] is None
    assert book.traces[key][0]["period_id"] is None

    # Corrupt only this temporary job, then read the consumer again over HTTP.
    job, = (tmp_path / "sessions/port-01/jobs").iterdir()
    path = job / "graph/index.parquet"
    table = pq.read_table(path)
    nodes = table.to_pylist()
    header, = (n for n in nodes if (n["sheet"], n["addr"]) == key)
    header.update(row_key=owner, period_id="2028")
    pq.write_table(pa.Table.from_pylist(nodes, schema=table.schema), path)
    settings = Settings(
        data_dir=tmp_path, session_id="port-01", embedded_worker=False,
        redis_url=f"unix://{tmp_path}/unused.sock", _env_file=None,
    )
    with TestClient(create_app(settings)) as client:
        trace = client.get(
            f"/v1/context-jobs/{job.name}/graph/trace", params={"from": "Порт!F6", "depth": 1},
        )
        trace.raise_for_status()
        book.traces[key] = trace.json()["nodes"]
    node, = book.traces[key]
    assert (node["row_key"], node["period_id"]) == (owner, "2028")
    book.index[key] = header
    with pytest.raises(AssertionError, match="F6"):
        check_complete(book)


def check_split_requests(book):
    for batch, offset, first, last in ((0, 0, "AA7", "BW7"), (4, -1, "BV9", "BW9")):
        broken = deepcopy(book)
        (q1, d1), (q2, d2) = broken.batches[batch:batch + 2]
        assert q1["row_key"] == q2["row_key"]
        a, b = d1["observations"], d2["observations"]
        assert a[offset]["source"]["cell"] == first and b[0]["source"]["cell"] == last
        assert a[offset]["period_id"] in q1["period_id"]
        assert b[0]["period_id"] == "2075" and q2["period_id"] == ["2075"]
        a[offset], b[0] = b[0], a[offset]
        with pytest.raises(AssertionError, match="foreign observation"):
            check_complete(broken)

    # Each individual request and response still agree here. Only their union is wrong.
    for change in ("omitted", "repeated"):
        broken = deepcopy(book)
        if change == "omitted":
            broken.batches.pop()
        else:
            broken.batches.append(broken.batches[-1])
        with pytest.raises(AssertionError):
            check_complete(broken)


@pytest.mark.parametrize("name,total", [("six", 24), ("large", 56), ("mixed", 53), ("long", 147)])
def test_http_coverage_at_different_widths(tmp_path, stream, name, total):
    book = publish(tmp_path, stream, name, f"check-{name}")
    check_complete(book)
    assert len(book.expected) == total
    assert len(book.full["observations"]) == min(total, 48)
    assert book.full["truncated"] == (total > 48)
    if name == "six":
        assert not book.limited["truncated"]
        assert item_at(book.limited, "Порт", "J12")["period_id"] == "2030"
    else:
        tail = book.batches[-1][1]
        assert sum(len(d["observations"]) for _, d in book.batches) == total
        if name == "large":
            assert item_at(tail, "Порт", "J20")["period_id"] == "2030"
        elif name == "mixed":
            for addr in ("H9", "AB9"):
                assert ("Порт", addr) not in book.source
                assert item_at(book.full, "Порт", addr)["value_status"] == "empty"
        else:
            assert item_at(tail, "Порт", "BW9")["period_id"] == "2075"
            check_split_requests(book)
        for change in ("omission", "duplicate", "truncated"):
            broken = deepcopy(book)
            last = broken.batches[-1][1]
            if change == "omission":
                last["observations"].pop()
            elif change == "duplicate":
                # Keep the owner valid even for the 49th point of a single row.
                source = broken.batches[-2][1] if name == "long" else last
                last["observations"][-1] = source["observations"][0]
            else:
                last["truncated"] = True
            with pytest.raises(AssertionError):
                check_complete(broken)

    duplicate = deepcopy(book)
    duplicate.full["observations"][-1] = duplicate.full["observations"][0]
    with pytest.raises(AssertionError):
        check_complete(duplicate)

    # Removing the same year everywhere cannot shorten a physical calendar.
    sheet = book.layout["sheets"][0]
    for doc in (sheet, book.context, book.catalog):
        doc["axes"][0]["periods"].pop()
    sheet["blocks"][0]["axis"]["headers"].pop()
    with pytest.raises(AssertionError):
        check_complete(book)


def test_irregular_calendar_and_money_beyond_cap(tmp_path, stream):
    actual = publish(tmp_path, stream, "transit", "transit-7")
    book = header_control(actual)
    assert book.source["Transit", "AC11"].value == "Unit"
    for replacement in (None, "Foreign"):
        broken = deepcopy(book)
        for doc in (broken.layout["sheets"][0], broken.context):
            cell, = doc["blocks"][0]["rows"][-1]["cells"]
            assert cell["col"] == 29 and cell["header"] == "Unit"
            cell["header"] = replacement
        with pytest.raises(AssertionError, match="AC19"):
            check_complete(broken)
    assert len(book.expected) == 56
    assert row_at(book, "Transit", 19, 28)["normalized_values"] == [
        "-1", "0", "125000", "17000000", "2001000", None, "17000000",
    ]
    tail = book.batches[-1][1]
    item = item_at(tail, "Transit", "AJ19")
    assert (item["period_id"], item["normalized_value"]) == ("2034", "17000000")
    item["normalized_value"] = "17"
    item["unit"]["scale"] = "unit"
    item["scale_factor"] = 1
    with pytest.raises(AssertionError):
        check_complete(book)


@pytest.mark.parametrize("representative", ["G", "AA"])
@pytest.mark.parametrize("layer", [
    "layout", "context", "catalog", "direct", "limited", "full", "synchronized", "year",
])
def test_shared_dates_belong_to_each_physical_period(shared, representative, layer):
    book = deepcopy(shared)
    ids = check_axes(book, {p.axis for p in book.expected})
    by_col = {a.columns[0]: i for a, i in ids.items()}
    sheet, = book.layout["sheets"]
    for axis in book.context["axes"]:
        axis["timeline_id"] = by_col[representative]
    for block in sheet["blocks"]:
        block["timeline_ids"] = [by_col[representative]]
    # Moving the representative also moves the required local column map.
    for block in book.context["blocks"]:
        axis, = (a for a, i in ids.items() if i == block["block_id"])
        block["periods"] = [] if axis.columns[0] == representative else [
            {"col": column(c), "text": year, "period_key": year}
            for c, year in zip(axis.columns, physical_years(book, axis), strict=True)
        ]
    book.markdown = render_markdown(ContextDocument.model_validate(book.context))
    check_complete(book)

    def period(doc):
        axis, = (a for a in doc["axes"] if a["id"] == by_col["AA"])
        p = axis["periods"][0]
        assert p["period_key"] == "2027"
        return p

    if layer == "year":
        target = period(book.context)
        target["calendar_year"] = "2027"
        check_complete(book)
        target["calendar_year"] = "2091"
    else:
        dates = {"start_date": "2091-01-01", "end_date": "2091-12-31"}
        for name, doc in (("layout", sheet), ("context", book.context), ("catalog", book.catalog)):
            if layer in (name, "synchronized"):
                period(doc).update(dates)
        for name in ("direct", "limited", "full"):
            if layer in (name, "synchronized"):
                for row in range(7, 10):
                    item = item_at(getattr(book, name), "Порт", f"AA{row}")
                    assert item["period_id"] == "2027"
                    item["timeline"].update(dates)
    with pytest.raises(AssertionError, match="calendar_year|start_date"):
        check_complete(book)


@pytest.mark.parametrize("name", ["flight", "regular"])
def test_cross_sheet_grids_require_a_common_cadence(tmp_path, stream, name):
    book = header_control(publish(tmp_path, stream, name))
    assert len(book.expected) == 54
    ids = check_axes(book, {p.axis for p in book.expected})
    axes = {a["sheet"]: a for a in book.context["axes"]}
    left, right = axes["Рейс"], axes["Freight"]
    assert (left["timeline_id"] == right["timeline_id"]) == (name == "regular")
    end = item_at(book.batches[-1][1], "Freight", "AQ8")
    assert end["period_id"] == ("2038" if name == "regular" else "2030")

    for sheet in book.layout["sheets"]:
        axis = axes[sheet["name"]]
        root = left["id"] if name == "flight" else axis["id"]
        axis["timeline_id"] = root
        sheet["blocks"][0]["timeline_ids"] = [root]
    with pytest.raises(AssertionError, match="foreign calendar"):
        check_complete(book)
    with pytest.raises(AssertionError, match="Markdown calendar"):
        check_markdown(book, ids)


@pytest.mark.parametrize("name", ["header", "pipe", "case"])
def test_mandatory_captions_and_escaped_axes(tmp_path, stream, name):
    book = publish(tmp_path, stream, name)
    check_complete(book)
    if name == "pipe":
        axis, = book.context["axes"]
        assert axis["sheet"] == "База|West"
        rename_keys(book, {axis["id"]: "port|B"})
        check_complete(book)
        ids = check_axes(book, {p.axis for p in book.expected})
        text = render_markdown(ContextDocument.model_validate(book.context))
        assert r"| port\|B | 2024 |" in text
        wrong = text.replace(r"| port\|B | 2024 |", r"| port\|B | 2091 |")
        with pytest.raises(AssertionError, match="Markdown calendar"):
            check_markdown(book, ids, text=wrong)
    for sheet in book.layout["sheets"]:
        broken = deepcopy(book)
        title = sheet["name"]
        layout, = (s for s in broken.layout["sheets"] if s["name"] == title)
        context, = (b for b in broken.context["blocks"] if b["sheet"] == title)
        for block in (layout["blocks"][0], context):
            cell, = block["rows"][0]["cells"]
            assert cell["col"] == 26 and cell["header"] == book.source[title, "Z3"].value
            cell["header"] = None
        with pytest.raises(AssertionError, match="missing unit header"):
            check_complete(broken)


def test_scale_is_independent_of_currency_and_caption():
    assert Measure("USD", "currency only", "money", "USD").factor is None
    assert Measure("ящ./смену", "unknown").factor is None
    assert Measure("USD m", "unverified").normalize("1E-06") == "0.000001"
    explicit = Measure("€ millions", "million euros", "money", "EUR", scale="m")
    assert explicit.normalize("1E-06") == "1"
    assert explicit.normalize("-1.25E+2") == "-125000000"


@pytest.fixture(scope="module")
def cash(tmp_path_factory, stream):
    book = publish(tmp_path_factory.mktemp("cash"), stream, "money")
    check_complete(book)
    return book


@pytest.mark.parametrize("row,caption,currency,scale,factor", [
    (4, "млн. руб.", "RUB", "m", 1_000_000),
    (5, "USDm", "USD", "m", 1_000_000),
    (6, "млрд руб.", "RUB", "bn", 1_000_000_000),
    (7, "USD bn", "USD", "bn", 1_000_000_000),
])
def test_explicit_orders_of_magnitude(cash, row, caption, currency, scale, factor):
    values = {
        "m": ["17000000", "-125000", "-1", "0", "1", "10"],
        "bn": ["17000000000", "-125000000", "-1000", "0", "1000", "10000"],
    }
    for n, doc in ((row, cash.limited), (row + 8, cash.batches[-1][1])):
        assert cash.source["Cash", f"Z{n}"].value == caption
        actual = row_at(cash, "Cash", n, 25)
        assert actual["values"] == ["17", "-0.125", "-1E-06", "0", "1E-06", "1E-05"]
        assert actual["normalized_values"] == values[scale]
        first = item_at(doc, "Cash", f"AA{n}")
        assert first["unit"] == {"kind": "money", "currency": currency, "scale": scale}
        assert first["scale_factor"] == factor


@pytest.mark.parametrize("layer", [
    "row", "series", "catalog", "direct", "limited", "full", "batches", "tail", "all",
])
def test_downgrade_money_including_batches(cash, layer):
    book = deepcopy(cash)
    # Changing the scale also changes the canonical decimal spelling of exponents.
    unit = Measure(None, None, scale="unit")
    for row in book.context["blocks"][0]["rows"]:
        if layer in ("row", "all"):
            row["hints"]["scale"] = "unit"
            row["scale_factor"] = 1
            row["normalized_values"] = [unit.normalize(v) for v in row["values"]]
        if layer in ("series", "all"):
            series, = row["series"]
            series["normalized_values"] = [unit.normalize(v) for v in series["values"]]
    if layer in ("catalog", "all"):
        for entry in book.catalog["rows"]:
            entry["hints"]["scale"] = "unit"
    docs = [("direct", book.direct), ("limited", book.limited), ("full", book.full)]
    docs.extend(("batches", doc) for _, doc in book.batches)
    for name, doc in docs:
        if layer in (name, "all") or (layer == "tail" and doc is book.batches[-1][1]):
            for item in doc["observations"]:
                item["unit"]["scale"] = "unit"
                item["scale_factor"] = 1
                item["normalized_value"] = unit.normalize(item["value"])
    if layer in ("batches", "tail", "all"):
        assert item_at(book.batches[-1][1], "Cash", "AA12")["normalized_value"] == "17"
    with pytest.raises(AssertionError):
        check_complete(book)


def test_only_the_last_http_period_has_a_foreign_end_date(cash):
    book = deepcopy(cash)
    item = item_at(book.batches[-1][1], "Cash", "AF15")
    assert item["period_id"] == "2026"
    item["timeline"]["end_date"] = "2037-12-31"
    with pytest.raises(AssertionError, match="end_date"):
        check_complete(book)


@pytest.mark.parametrize("change", [
    "text", "period_key", "col", "order", "missing", "duplicate", "cleared", "all_fields",
    "shared_text", "shared_period_key", "shared_col",
])
def test_local_period_map_cannot_hide_behind_the_axis(shared, change):
    book = deepcopy(shared)
    block, = (b for b in book.context["blocks"] if b["periods"])
    periods = block["periods"]
    assert periods[0] == {"text": "2027", "period_key": "2027", "col": 27}
    if change == "order":
        periods.reverse()
    elif change == "missing":
        periods.pop()
    elif change == "duplicate":
        periods[1] = periods[0]
    elif change == "cleared":
        periods.clear()
    elif change == "all_fields":
        periods[0].update(text="2091", period_key="2091", col=7)
    else:
        field = change.removeprefix("shared_")
        value = {"text": "2091", "period_key": "", "col": 7}[field]
        periods[0][field] = value
        if change.startswith("shared_"):
            sheet, = book.layout["sheets"]
            for doc in (sheet, book.context, book.catalog):
                axis, = (a for a in doc["axes"] if a["id"] == block["block_id"])
                if field in axis["periods"][0]:
                    axis["periods"][0][field] = value
            layout, = (b for b in sheet["blocks"] if b["block_id"] == block["block_id"])
            layout["axis"]["headers"][0][field] = value
    # The preferred fallback label can still be correct when the other field is wrong.
    book.markdown = render_markdown(ContextDocument.model_validate(book.context))
    with pytest.raises(AssertionError):
        check_complete(book)


def test_value_rows_are_not_table_headers(tmp_path, stream):
    book = publish(tmp_path, stream, "labels")
    check_complete(book)
    assert len(book.expected) == 15
    assert book.source["Рейс|East", "Z15"].value == "Label"
    assert r"| Груз \| Запад |" in book.markdown
    ids = check_axes(book, {p.axis for p in book.expected})
    lines = book.markdown.splitlines()
    first = next(i for i, row in enumerate(lines) if row.startswith("| Label A |"))
    lines[first], lines[first + 1] = lines[first + 1], lines[first]
    check_markdown(book, ids, text="\n".join(lines))
    # Even when the source cell is optional, an existing header must be propagated.
    optional = deepcopy(book)
    optional.truth = replace(book.truth, points=tuple(
        replace(p, axis=replace(p.axis, require_unit_header=False)) for p in book.expected
    ))
    check_complete(optional)
    for doc in (optional.layout["sheets"][0], optional.context):
        doc["blocks"][0]["rows"][0]["cells"][0]["header"] = None
    with pytest.raises(AssertionError, match="missing unit header"):
        check_complete(optional)
    # A row called Label cannot replace the header or its separator.
    for index in (first - 2, first - 1):
        broken = lines.copy()
        broken[index] = lines[first]
        with pytest.raises(AssertionError, match="Markdown header"):
            check_markdown(book, ids, text="\n".join(broken))


def test_optional_source_header_is_absent_everywhere(tmp_path, stream):
    book = publish(tmp_path, stream, "absent")
    check_complete(book)
    key = "Ship", "AA13"
    assert key not in book.source and not book.traces[key]
    assert len(book.expected) == len(book.full["observations"]) == 15
    required = deepcopy(book)
    required.truth = replace(book.truth, points=tuple(
        replace(p, axis=replace(p.axis, require_unit_header=True)) for p in book.expected
    ))
    with pytest.raises(AssertionError, match="AA13"):
        check_complete(required)
    for stage in ("layout", "context", "both", "trace"):
        broken = deepcopy(book)
        if stage == "trace":
            broken.traces[key] = broken.traces["Ship", "Z13"]
        else:
            for name, doc in (("layout", broken.layout["sheets"][0]), ("context", broken.context)):
                if stage in (name, "both"):
                    doc["blocks"][0]["rows"][1]["cells"][0]["header"] = "Units"
        with pytest.raises(AssertionError, match="AA13|invented unit header"):
            check_complete(broken)


@pytest.mark.parametrize("change", ["amount", "address", "both", "factor", "omission", "duplicate"])
def test_markdown_rows_against_physical_points(money, change):
    ids = check_axes(money, {p.axis for p in money.expected})
    line, = (row for row in money.markdown.splitlines() if "[Порт!AA8]" in row)
    wrong = line
    if change in ("amount", "both"):
        wrong = wrong.replace("(17000000)", "(17)")
    if change in ("address", "both"):
        wrong = wrong.replace("[Порт!AA8]", "[Порт!G8]")
    if change == "factor":
        wrong = wrong.replace("×1000000", "×1")
    if change == "omission":
        wrong = ""
    if change == "duplicate":
        wrong = line + "\n" + line
    assert wrong != line
    with pytest.raises(AssertionError, match="Markdown"):
        check_markdown(money, ids, text=money.markdown.replace(line, wrong))


def test_tables_are_counted_across_the_entire_document(money):
    ids = check_axes(money, {p.axis for p in money.expected})
    text = money.markdown
    section, = (s for s in text.split("\n## ") if "[Порт!AA8]" in s)
    table, = (t for t in section.split("\n\n") if "[Порт!AA8]" in t)
    wrong = table.replace("[Порт!AA8]", "[Порт!ZZ99]")
    assert wrong != table
    for extra in (table, wrong, "## Копия\n\n" + wrong, "## " + section):
        for duplicate in (extra + "\n\n" + text, text + "\n\n" + extra):
            with pytest.raises(AssertionError, match="Markdown"):
                check_markdown(money, ids, text=duplicate)
    # A reader would silently discard a trailing cell past the header width.
    line, = (line for line in table.splitlines() if "[Порт!AA8]" in line)
    with pytest.raises(AssertionError, match="Markdown row width"):
        check_markdown(money, ids, text=text.replace(line, line + " 84 [Порт!AA8] |"))


@pytest.mark.parametrize("extra_table", [False, True])
def test_shared_renderer_error_reaches_http(tmp_path, stream, monkeypatch, extra_table):
    original_line = markdown._row_line
    good = "17 (17000000) [Порт!AA8]"
    wrong = "99001 [Порт!AA8]" if extra_table else "17 (17) [Порт!G8]"

    def corrupt(*args, **kwargs):
        line = original_line(*args, **kwargs)
        if not extra_table:
            return line.replace(good, wrong)
        if "[Порт!AA9]" in line:
            line += f"\n\n## Appendix\n\n| Label | Observation |\n| --- | --- |\n| Copy | {wrong} |"
        return line

    monkeypatch.setattr(markdown, "_row_line", corrupt)
    book = publish(tmp_path, stream, "million")
    assert book.markdown == render_markdown(ContextDocument.model_validate(book.context))
    assert wrong in book.markdown and (good in book.markdown) == extra_table
    assert item_at(book.full, "Порт", "AA8")["normalized_value"] == "17000000"
    reason = "Markdown sections" if extra_table else "Markdown row"
    with pytest.raises(AssertionError, match=reason):
        check_complete(book)


def test_visible_html_table_from_shared_renderer_reaches_http(tmp_path, stream, monkeypatch):
    original_line = markdown._row_line

    def corrupt(*args, **kwargs):
        line = original_line(*args, **kwargs)
        if "[Fleet!AH11]" in line:
            line += (
                "\n\n### Reconciliation\n\n"
                "<table><tr><td>Fleet!AA6</td><td>999</td></tr></table>"
            )
        return line

    monkeypatch.setattr(markdown, "_row_line", corrupt)
    book = publish(tmp_path, stream, "varied")
    assert item_at(book.full, "Fleet", "AA6")["value"] == "17"
    rendered = html.fromstring(MarkdownIt().enable("table").render(book.markdown))
    assert "17 [Fleet!AA6]" in rendered.xpath("//td/text()")
    assert rendered.xpath("//table[last()]/tr/td/text()") == ["Fleet!AA6", "999"]
    with pytest.raises(AssertionError, match="extra HTML table"):
        check_complete(book)


def test_html_markup_and_examples_inside_and_outside_blocks(money):
    ids = check_axes(money, {p.axis for p in money.expected})
    text = money.markdown
    extra = '<TaBlE class="copy"><tr><td>Порт!AA8</td><td><b>888</b></td></tr></TaBlE>'
    inside = text.index("| Label |")
    for fragment in (extra, f"<div>{extra}</div>", f"Итого {extra}"):
        for index in (0, inside, len(text)):
            changed = text[:index] + "\n\n" + fragment + "\n\n" + text[index:]
            with pytest.raises(AssertionError, match="extra HTML table"):
                check_markdown(money, ids, text=changed)

    nested = text.replace("[Порт!AA8]", "[Порт!AA8]" + extra)
    with pytest.raises(AssertionError, match="extra HTML table"):
        check_markdown(money, ids, text=nested)

    # The source can mention identical tags without exposing another table to the reader.
    for fragment in (
        escape(extra), f"`{extra}`", f"~~~html\n{extra}\n~~~", f"<!--\n{extra}\n-->",
        f"<template>{extra}</template>", f"<div hidden>{extra}</div>",
        f'<div style="color: red; DISPLAY: none !important">{extra}</div>',
        f'<section style="visibility:hidden">{extra}</section>',
        "~~~markdown\n| Label | Value |\n| --- | --- |\n| Порт!AA8 | 888 |\n~~~",
    ):
        changed = text[:inside] + fragment + "\n\n" + text[inside:]
        check_markdown(money, ids, text=changed)

    # Hidden content cannot stand in for a required visible table or a visible amount.
    hidden = text[:inside] + "<div hidden>\n\n" + text[inside:].split("\n\n", 1)[0]
    hidden += "\n\n</div>\n\n" + text[inside:].split("\n\n", 1)[1]
    with pytest.raises(AssertionError, match="Markdown header"):
        check_markdown(money, ids, text=hidden)
    amount = "17 (17000000) [Порт!AA8]"
    concealed = text.replace(amount, f"<span hidden>{amount}</span>")
    with pytest.raises(AssertionError, match="Markdown row"):
        check_markdown(money, ids, text=concealed)


def test_three_long_axes_with_distinct_queries(tmp_path, stream):
    book = publish(tmp_path, stream, "schedules")
    check_complete(book)
    assert len(book.expected) == 3 * 3 * 49
    assert len(book.batches) == 18
    ids = check_axes(book, {p.axis for p in book.expected})
    assert len(ids) == 3
    for axis in ids:
        years = physical_years(book, axis)
        assert len(years) == 49
        key = book.index[axis.sheet, f"{axis.label_col}{axis.header + 1}"]["row_key"]
        broken = deepcopy(book)
        (q1, d1), (q2, d2) = [
            (q, d) for q, d in broken.batches if q["row_key"] == [key]
        ]
        assert q1["period_id"] != q2["period_id"]
        first, last = d1["observations"], d2["observations"]
        assert first[0]["period_id"] == years[0] and last[-1]["period_id"] == years[-1]
        first[0], last[-1] = last[-1], first[0]
        with pytest.raises(AssertionError, match="foreign observation"):
            check_complete(broken)

    for old, new in (("=8+9", "=9+9"), ("(-125000000)", "(-125000)"),
                     (r"Выручка \| юг", "Выручка"), ("×1000000000", "×1000000")):
        text = book.markdown.replace(old, new, 1)
        assert text != book.markdown
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(book, ids, text=text)

    local, = (b["periods"] for b in book.context["blocks"] if b["periods"])
    assert len(local) == 49 and local[-1]["text"] == "2075"
    local[-1]["text"] = "2076"
    with pytest.raises(AssertionError, match="local period"):
        check_complete(book)


def test_visible_backslashes_before_pipes(tmp_path, stream):
    # Supply known-good encodings independently of the renderer. The strict diagnostic
    # exercises the unmodified HTTP publication, even if it loses a literal backslash.
    book = publish(tmp_path, stream, "slashes")
    ids = check_axes(book, {p.axis for p in book.expected})
    lines = book.markdown.splitlines()
    positions = []
    for n in range(6, 12):
        label = book.source["Топливо", f"Y{n}"].value
        assert label == "Fuel" + "\\" * (n - 6) + "|East"
        assert item_at(book.full, "Топливо", f"AA{n}")["label"] == label
        i, = (i for i, line in enumerate(lines) if f"[Топливо!AA{n}]" in line)
        positions.append(i)
        _, rest = lines[i].split(" | ", 1)
        escaped = label.replace("\\", "&#92;").replace("|", r"\|")
        lines[i] = f"| {escaped} | {rest}"
    check_markdown(book, ids, text="\n".join(lines))
    for i in positions:
        broken = lines.copy()
        if "&#92;" in lines[i]:
            broken[i] = lines[i].replace("&#92;", "", 1)
        else:
            broken[i] = lines[i].replace(r"\|East", "|East")
        assert broken[i] != lines[i]
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(book, ids, text="\n".join(broken))
