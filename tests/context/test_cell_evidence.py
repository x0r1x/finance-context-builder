"""Cell identity and the public projection. See also diagnose_cell_units.py."""

from collections import Counter
from dataclasses import replace
from string import ascii_uppercase

import pytest
from tests.context.cell_oracle import DEPOT, LATER, PLAN, ROWS, Cell, expected_binding
from tests.context.cell_publication import observation, publish, unit_evidence


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def book(tmp_path_factory, request):
    return publish(tmp_path_factory.mktemp("evidence"), request.param)


def test_ooxml_caches_and_styles(book):
    assert book.source["План", "C7"] == Cell("n", "0.25", number_format="0.0%")
    assert book.source["Depot", "D5"] == Cell("n", "0", "6+6")
    assert book.source["Depot", "E5"] == Cell("n", None, "6+6")
    for stage in (book.raw, book.ir):
        assert stage.keys() == book.source.keys()
        for key, src in book.source.items():
            cell = stage[key]
            assert cell["cache_type"] == (src.type if src.value is not None else None), key
            assert cell["cached_value"] == src.value, key
            assert cell["formula_raw"] == src.formula, key
            assert cell["number_format"] == src.number_format, key


def test_local_axes_owners_and_values(book):
    # Compare physical columns, not ordinal positions from the first axis on the sheet.
    expected = {(p.sheet, p.addr, p.axis): p for p in book.expected}
    for p in book.expected:
        node = book.index[p.sheet, p.addr]
        assert (node["row_key"], node["period_id"]) == (p.owner, p.year), p

    layout_keys = []
    for sheet in book.layout["sheets"]:
        for block in sheet["blocks"]:
            axis = block["axis"]
            for row in block["rows"]:
                assert row["label_col"] == 1
                for header in axis["headers"]:
                    col = ascii_uppercase[header["col"] - 1]
                    key = sheet["name"], f"{col}{row['row']}", axis["id"]
                    layout_keys.append(key)
                    p = expected[key]
                    assert (row["label"], row["kind"]) == (p.label, "fact")
                    assert (header["period_key"], header["kind"]) == (p.year, "period")

    assert Counter(layout_keys) == Counter(expected.keys())
    axes = {a["id"]: a for a in book.context["axes"]}
    seen = []
    for block in book.context["blocks"]:
        for row in block["rows"]:
            series, = row["series"]
            axis = axes[series["axis_id"]]
            assert axis["sheet"] == row["sheet"] == block["sheet"]
            assert block["label_col"] == 1
            assert row["kind"] == "fact"
            for field in ("values", "normalized_values", "value_statuses"):
                assert row[field] == series[field]
                assert len(series[field]) == len(axis["periods"])
            for i, period in enumerate(axis["periods"]):
                col = ascii_uppercase[period["col"] - 1]
                key = (row["sheet"], f"{col}{row['row']}", axis["id"])
                p = expected[key]
                seen.append(key)
                assert (row["row_key"], row["label"], period["period_key"]) == (
                    p.owner, p.label, p.year,
                )
                assert series["values"][i] == p.value
                assert series["value_statuses"][i] == p.status
                if p.kind is not None:
                    assert series["normalized_values"][i] == p.value
    assert Counter(seen) == Counter(expected.keys())


def test_caption_trace_and_binding(book):
    for (axis, row), measure in ROWS.items():
        addr = f"{axis.unit_col}{row}"
        key = axis.sheet, addr
        actual = unit_evidence(book, axis, row)
        expected = expected_binding(axis, row)
        if measure.caption is None:
            assert key not in book.index
            assert not book.traces[key]
            assert actual == expected
            continue

        node, = book.traces[key]
        assert (node["sheet"], node["addr"]) == key
        assert node["cached_value"] == measure.caption
        assert node["row_key"] == book.index[key]["row_key"]
        # Never accept a wrong unit, even for partially supported dimensions.
        # diagnose_cell_units.py additionally requires completeness for every row.
        if actual.roles or actual.units or actual.owner:
            assert actual == expected, key


def test_unit_bindings_for_counts_prices_percentages_and_quotes(book):
    for axis, row in (
        (PLAN, 5), (PLAN, 6), (PLAN, 7), (PLAN, 8), (LATER, 18),
        (DEPOT, 3), (DEPOT, 4), (DEPOT, 5),
    ):
        assert unit_evidence(book, axis, row) == expected_binding(axis, row)


def test_direction_is_in_the_caption_even_when_the_ratios_are_equal(book):
    forward = unit_evidence(book, PLAN, 6)
    reverse = unit_evidence(book, PLAN, 8)
    assert book.source["План", "C6"] == book.source["План", "C8"] == Cell("n", "84")
    assert forward == expected_binding(PLAN, 6)
    assert reverse == expected_binding(PLAN, 8)
    swapped = replace(forward, units=(("B6", "unit", reverse.units[0][2]),))
    assert swapped != expected_binding(PLAN, 6)


def test_context_measure_and_catalog(book):
    rows = [r for b in book.context["blocks"] for r in b["rows"]]
    assert book.catalog["total"] == len(ROWS)
    assert Counter(
        (r["row_key"], r["label"], tuple(r["axis_ids"])) for r in book.catalog["rows"]
    ) == Counter({(p.owner, p.label, (p.axis,)) for p in book.expected})
    for (axis, number), measure in ROWS.items():
        row, = (r for r in rows if r["sheet"] == axis.sheet and r["row"] == number)
        hints = row["hints"]
        assert hints["currency"] == measure.currency
        assert hints["unit_per"] == measure.per
        if measure.physical:
            assert hints["unit"] not in {"money", "price", "rate", "ratio"}
        else:
            assert hints["unit"] == measure.kind
            assert hints["scale"] == ("unit" if measure.currency else None)
            assert row["scale_factor"] == (1 if measure.currency else None)
        for item in book.full["observations"]:
            if item["row_key"] != row["row_key"]:
                continue
            assert item["unit"] == {
                "kind": hints["unit"], "currency": hints["currency"], "scale": hints["scale"],
            }
            assert item["scale_factor"] == row["scale_factor"]
            if not measure.physical:
                assert item["normalized_value"] == item["value"]


def compare(expected, actual):
    # Compare multiplicity before indexing, including identical duplicates.
    def key(p):
        return p.sheet, p.addr, p.axis

    actual = list(actual)
    assert Counter(map(key, actual)) == Counter(map(key, expected))
    by_key = {key(p): p for p in actual}
    assert len(by_key) == len(expected)
    physical = {
        (axis.id, f"{col}{row}") for (axis, row), measure in ROWS.items()
        if measure.physical for col in axis.columns
    }
    for p in expected:
        got = by_key[key(p)]
        if (p.axis, p.addr) in physical:
            # Check exact physical captions via Binding, independently of the coarse kind.
            assert got.kind not in {"money", "price", "rate", "ratio"}
            got = replace(got, kind=None)
        assert got == p


def test_observations_and_http_limit(book):
    assert book.limited["truncated"]
    assert len(book.limited["observations"]) == 24
    assert book.limited["observations"] == book.full["observations"][:24]
    assert not book.full["truncated"]
    assert book.direct == book.full
    compare(book.expected, map(observation, book.full["observations"]))


def test_equal_values_do_not_mask_corruption(book):
    points = [observation(item) for item in book.full["observations"]]
    compare(book.expected, points)
    a, b = [p for p in points if p.sheet == "Depot" and p.addr in {"C3", "C4"}]
    assert a.value == b.value == "12"
    rest = [p for p in points if p != a]
    for broken in (
        [replace(a, owner=b.owner)],
        [replace(a, year="2029")],
        [replace(a, axis="План!r14")],
        [replace(a, kind=b.kind)],
        [],
        [a, a],
    ):
        with pytest.raises(AssertionError):
            compare(book.expected, rest + broken)
