"""Physical evidence and mutation controls. Run diagnose_cell_units.py for open defects."""

from copy import deepcopy

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.context.cell_checks import check_axes, check_complete, check_markdown, check_projections
from tests.context.cell_oracle import Cell, Measure
from tests.context.cell_publication import publish

from finance_context.api.app import create_app
from finance_context.models.context import ContextDocument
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
    check_complete(result)
    return result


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


@pytest.fixture(scope="module")
def complete(original):
    """Positive control only. Fill the missing caption links in a deep copy.

    Keep every original key, axis, point and measure. Never pass this copy off
    as a pipeline result. A mutation test must first pass the full strict check.
    """
    book = deepcopy(original)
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
    check_complete(book)
    return book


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


def test_opaque_keys_can_change_without_changing_meaning(tables):
    book = deepcopy(tables)
    tokens = [r["row_key"] for r in book.catalog["rows"]] + [a["id"] for a in book.context["axes"]]
    mapping = {token: f"opaque-{i}" for i, token in enumerate(tokens)}

    def rename(obj):
        if isinstance(obj, dict):
            return {k: rename(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [rename(v) for v in obj]
        return mapping.get(obj, obj)

    # Relabel only the outputs. OOXML and manual annotations remain untouched.
    for name in ("context", "catalog", "index", "layout", "traces", "direct", "limited",
                 "full", "batches"):
        setattr(book, name, rename(getattr(book, name)))
    assert book.catalog["rows"][0]["row_key"] == "opaque-0"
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
        book.catalog["axes"][0]["periods"][0]["period_key"] = b["period_id"]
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
        keys, doc = book.batches[-1]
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


def test_shared_calendar_keeps_both_local_grids(tmp_path, stream):
    book = publish(tmp_path, stream, "shared")
    check_complete(book)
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
    m = Measure("USD m", "million dollars", "money", "USD")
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
    book = publish(tmp_path, stream, "transit", "transit-7")
    check_complete(book)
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
