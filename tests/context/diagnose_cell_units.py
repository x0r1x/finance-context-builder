"""Run explicitly with uv run pytest -s tests/context/diagnose_cell_units.py.

Use the unmodified publication, never the positive copy from the mutation tests.
"""

import pytest
from tests.context.cell_checks import check_complete, markdown_tables
from tests.context.cell_dependencies import formula_class, physical_edges, stop_reason, walk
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


@pytest.mark.parametrize("stream", [False, True])
def test_visible_label_matches_source(tmp_path, stream):
    book = publish(tmp_path, stream, "slashes")
    sections = markdown_tables(book.markdown)
    block, = book.context["blocks"]
    table, = sections[f"{block['sheet']} / `{block['block_id']}`"]
    labels = {row[1]: row[0] for row in table[1:]}
    for row in block["rows"]:
        key = block["sheet"], f"Y{row['row']}"
        print(
            f"{key} OOXML={book.source[key].value!r} context={row['label']!r} "
            f"visible={labels[row['row_key']]!r}"
        )
    check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_numeric_exponent_is_not_a_period_reference(tmp_path, stream):
    """Graph classifier. A numeric operand cannot supply a physical period."""
    book = publish(tmp_path, stream, "scientific")
    graph = {link["cell"]: link for link in book.links}
    readings = {o["source"]["cell"]: o for o in book.full["observations"]}
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    for addr in ("P14", "O14"):
        key = "Rates", addr
        link = graph["!".join(key)]
        assert not link["refs"]
        actual = link["formula_class"], readings[addr]["formula"]["class"]
        expected = formula_class(book.truth, key, points)
        assert expected == "hardcoded", key
        book.compare("graph and Observations class", key, (expected, expected), actual)


@pytest.mark.parametrize("stream", [False, True])
def test_shared_input_does_not_establish_a_cycle(tmp_path, stream):
    """Trace. The two paths of this acyclic diamond share a leaf."""
    book = publish(tmp_path, stream, "meter")
    edges = physical_edges(book.truth)
    errors = []
    for key, direction in ((("Узел", "AC16"), "precedents"), (("Узел", "AC13"), "dependents")):
        request = key, direction, 3
        levels, reached = walk(edges, *request)
        expected = stop_reason(book.truth, request, levels, reached, edges)
        assert expected in {"input", "complete"}
        actual = book.walks[request]["stopped"]
        if actual != expected:
            errors.append((book.provenance, "Trace", key, direction, expected, actual))
    assert not errors, errors


@pytest.mark.parametrize("stream", [False, True])
def test_percent_preserves_grouping(tmp_path, stream):
    """Formula renderer. (300+400)% and 300+400% are different operations."""
    book = publish(tmp_path, stream, "percent")
    key = "Meter", "AE14"
    assert book.source[key].formula == "(300+400)%" and book.source[key].value == "7"
    check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["phonetics", "explicit_empty"])
def test_inline_and_shared_projection(tmp_path, stream, case):
    """Compare untouched product storage and Trace with the physical text payload."""
    from fastapi.testclient import TestClient
    from tests.context.cell_physics import check_storage
    from tests.context.test_cell_physics import text_sample
    from tests.context.test_physical_publication import physical_publication

    from finance_context.api.app import create_app

    data = text_sample(**{case: True})
    settings, job, stages = physical_publication(tmp_path, stream, data)
    source, _, _, raw, ir = stages
    lost = []
    with TestClient(create_app(settings)) as client:
        for key, cell in source.cells.items():
            if cell.type not in ("s", "inlineStr"):
                continue
            addr = "!".join(key)
            res = client.get(
                f"/v1/context-jobs/{job}/graph/trace", params={"from": addr, "depth": 1}
            )
            res.raise_for_status()
            values = [s.get(key, {}).get("cached_value") for s in (raw, ir)]
            trace = [node["cached_value"] for node in res.json()["nodes"]]
            print(addr, cell.type, repr(cell.cached), "raw/IR", values, "Trace", trace)
            if trace != [cell.cached]:
                lost.append((addr, cell.cached, trace))
    check_storage(*stages)
    assert not lost, ("Trace text", lost)


@pytest.mark.parametrize("stream", [False, True])
def test_consecutive_rows_keep_their_own_evidence(tmp_path, stream):
    from tests.context.test_cell_rows import published_rows

    book = published_rows(tmp_path, stream, "both")
    for block in book.context["blocks"]:
        row = block["rows"][1]
        print(block["sheet"], row["formula"], row["formula_exceptions"], block["relations"])
    check_complete(book)
