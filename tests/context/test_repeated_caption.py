"""Ownership of plain numbers under repeated calendar stubs."""

from itertools import product

import pytest
from tests.context.test_side_table_coverage import _observations, _publish
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col
from finance_context.graph.ownership import GraphCells


def _panels(gap, width, count, variant):
    right = 4 + width + gap
    cells = []

    def put(col, row, text, **kw):
        cells.append(_c("Model", f"{index_to_col(col)}{row}", text, **kw))

    put(1, 2, "Статья")
    put(2, 2, "Ед. изм.")
    put(right, 2, "Item")
    if variant == "unit":
        put(right + 1, 2, "Unit")
    for i in range(width):
        put(3 + i, 2, str(2031 + i))
        put(right + 2 + i, 2, str((2031 if variant == "overlap" else 2031 + width) + i))
    for row in range(4, 4 + count):
        put(1, row, f"Сборы {row}")
        put(2, row, "млн руб.")
        if variant == "names" or (variant == "partial" and row == 4):
            put(right + 1, row, f"Reserve {row}")
        if variant == "unit":
            put(right + 1, row, "USD")
        for i in range(width):
            put(3 + i, row, str(row + i))
            put(right + 2 + i, row, str(2 * row + i))
    return cells, right + 2


@pytest.mark.parametrize("gap,width,count", list(product((0, 3), (2, 4), (1, 3))))
def test_aligned_amounts_keep_the_same_owner(gap, width, count):
    cells, first = _panels(gap, width, count, "empty")
    layout, ctx = _publish(cells)
    owners = GraphCells(layout)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    for n in range(4, 4 + count):
        row = rows[f"Сборы {n}"]
        expected = []
        for start, year, amount in [(3, 2031, n), (first, 2031 + width, 2 * n)]:
            for i in range(width):
                period = str(year + i)
                expected.append((f"{index_to_col(start + i)}{n}", period, str(amount + i)))
                assert owners.at("Model", n, start + i) == (row.row_key, period)
        assert sorted(_observations(ctx, row)) == sorted(expected)
    assert not ctx.warnings


@pytest.mark.parametrize("variant", ["names", "partial", "unit", "overlap"])
def test_unassigned_amounts_are_reported_without_borrowing_a_name(variant):
    cells, first = _panels(1, 3, 2, variant)
    layout, ctx = _publish(cells)
    graph = GraphCells(layout)
    for n in (4, 5):
        left, _ = graph.at("Model", n, 3)
        assert left
        named = variant == "names" or (variant == "partial" and n == 4)
        for col in range(first, first + 3):
            owner, _ = graph.at("Model", n, col)
            assert owner != left
            assert bool(owner) == named
    if variant == "names":
        assert not ctx.warnings
    else:
        sample = f"Model!{index_to_col(first)}{5 if variant == 'partial' else 4}"
        assert any(sample in warning for warning in ctx.warnings)
