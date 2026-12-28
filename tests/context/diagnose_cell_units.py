"""Explicit strict check: uv run pytest -s tests/context/diagnose_cell_units.py

Report every missing binding, including when the cell can still be read by address.
This is intentionally separate from the default suite until the loss is fixed.
"""

import pytest
from tests.context.cell_oracle import ROWS, expected_binding
from tests.context.cell_publication import publish, unit_evidence


@pytest.mark.parametrize("stream", [False, True])
def test_every_explicit_unit_is_attached(tmp_path, stream):
    book = publish(tmp_path, stream)
    assert book.direct == book.full
    assert not book.full["truncated"]
    problems = []
    for (axis, row), measure in ROWS.items():
        key = axis.sheet, f"{axis.unit_col}{row}"
        owner = f"{axis.sheet}|{row}|{axis.id}"
        actual = unit_evidence(book, axis, row)
        wanted = expected_binding(axis, row)
        point = next(p for p in book.expected if p.owner == owner)
        item, = (o for o in book.full["observations"] if o["row_key"] == owner
                 and o["source"]["cell"] == point.addr)
        context, = (r for b in book.context["blocks"] for r in b["rows"] if r["row_key"] == owner)
        header = book.source[axis.sheet, f"{axis.unit_col}{axis.header}"].value
        for cell in context["cells"]:
            if cell["role"] == "unit" and cell["header"] not in (None, header):
                problems.append(f"{key} unexpected unit header {cell['header']!r}, see {header!r}")
        print(
            f"{axis.sheet}!{key[1]} {measure.meaning}"
            f" raw={book.raw.get(key, {}).get('cached_value')}"
            f" layout={actual.roles} context={actual.units} index={actual.owner}"
            f" trace={book.traces[key]} {point.addr}/{point.year}={item['value']}"
            f" hints={context['hints']} HTTP={item['unit']}"
        )
        for stage, got, expected in (
            ("layout", actual.roles, wanted.roles),
            ("context", actual.units, wanted.units),
            ("index", actual.owner, wanted.owner),
        ):
            if got != expected:
                problems.append(f"{key} {stage}: expected {expected}, got {got}")
    assert not problems, "\n" + "\n".join(problems)
