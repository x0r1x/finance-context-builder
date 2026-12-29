"""Run explicitly with uv run pytest -s tests/context/diagnose_cell_units.py.

Use the unmodified publication, never the positive copy from the mutation tests.
"""

import pytest
from tests.context.cell_checks import check_complete
from tests.context.cell_publication import publish


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", [
    "original", "numbers", "short", "transit", "wide", "flight", "regular",
])
def test_every_explicit_unit_is_attached(tmp_path, stream, name):
    book = publish(tmp_path, stream, name)
    for point in book.expected:
        a = point.axis
        if point.addr != f"{a.columns[0]}{point.row}":
            continue
        key = a.sheet, f"{a.unit_col}{point.row}"
        print(
            f"{key} expected={point.measure.meaning} raw={book.raw.get(key)}"
            f" index={book.index.get(key)} trace={book.traces[key]}"
        )
    for block in book.context["blocks"]:
        for row in block["rows"]:
            item = next(o for o in book.direct["observations"] if o["row_key"] == row["row_key"])
            print(
                f"{row['sheet']}!{item['source']['cell']} {row['label']} {item['period_id']}"
                f" value={item['value']} normalized={item['normalized_value']}"
                f" cells={row['cells']} hints={row['hints']} observation={item['unit']}"
            )
    check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_exact_normalization(tmp_path, stream):
    book = publish(tmp_path, stream, "precision")
    row = book.context["blocks"][0]["rows"][0]
    first = [p for p in book.expected if p.row == 4]
    for point, normalized in zip(first, row["normalized_values"], strict=True):
        item, = (o for o in book.full["observations"] if o["source"]["cell"] == point.addr)
        print(
            f"Cash!{point.addr} cache={point.value} expected={point.normalized} "
            f"context={normalized} http={item['normalized_value']}"
        )
    check_complete(book)
