"""A sheet-wide cut needs evidence from all affected physical lanes."""

from collections import defaultdict

import pytest
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col
from finance_context.layout.regions import report_regions


def _regions(entries):
    by_row = defaultdict(list)
    for col, row, value in entries:
        addr = f"{index_to_col(col)}{row}"
        by_row[row].append(_c("Test", addr, str(value)))
    return [
        {c["addr"] for cells in view.values() for c in cells}
        for view, _, _ in report_regions(by_row, False)
    ]


@pytest.mark.parametrize("lanes", [2, 3])
@pytest.mark.parametrize("active", [0, 1])
def test_resuming_one_lane_below_its_neighbours_does_not_cut_its_header(lanes, active):
    entries = []
    for i in range(lanes):
        col = 1 + 7 * i
        entries += [
            (col, 4, "Item"), (col + 2, 4, 2025), (col + 3, 4, 2026),
            (col, 5, f"Charge {i}"), (col + 2, 5, 14), (col + 3, 5, 18),
        ]
    start = 1 + active * 7
    entries += [
        (start, 10, "Item"), (start + 2, 10, 2025), (start + 3, 10, 2026),
        (start, 11, "New charge"), (start + 2, 11, 3), (start + 3, 11, 4),
    ]
    col = index_to_col(start + 2)
    (owner,) = [r for r in _regions(entries) if f"{col}11" in r]
    assert f"{col}4" in owner
    assert all(f"{index_to_col(3 + k * 7)}5" not in owner for k in range(lanes) if k != active)


@pytest.mark.parametrize("count", [1, 2, 4])
def test_aligned_generic_value_does_not_strand_one_row_or_absorb_an_independent_list(count):
    entries = [
        (2, 4, "Item"), (4, 4, 2025), (5, 4, 2026),
        (2, 5, "Revenue"), (4, 5, 11), (5, 5, 13),
        (2, 11, "Parameter"), (4, 11, "Value"),
    ]
    for i in range(count):
        entries.extend([(2, 12 + i, f"Assumption {i}"), (4, 12 + i, "1 234,5")])
    (owner,) = [r for r in _regions(entries) if "D12" in r]
    assert ("D4" in owner) is (count == 1)


def test_multicolumn_value_matrix_is_not_a_single_scalar():
    entries = [
        (2, 4, "Item"), (4, 4, 2025), (5, 4, 2026), (6, 4, 2027), (7, 4, 2028),
        (2, 5, "Revenue"), (4, 5, 11), (5, 5, 13), (6, 5, 16), (7, 5, 18),
        (2, 11, "Parameter"), (4, 11, "Value"), (5, 11, "Value"), (6, 11, "Value"),
        (2, 12, "Quotes"), (4, 12, 3), (5, 12, 5), (6, 12, 6),
    ]
    (owner,) = [r for r in _regions(entries) if "D12" in r]
    assert "D4" not in owner
