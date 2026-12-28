"""Physical evidence and mutation controls. Run diagnose_cell_units.py for open defects."""

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from tests.context.cell_checks import check_complete, check_projections
from tests.context.cell_oracle import Cell
from tests.context.cell_publication import publish

from finance_context.api.app import create_app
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
