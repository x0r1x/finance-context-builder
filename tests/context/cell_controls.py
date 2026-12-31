"""Positive graph test doubles for mutation tests. Never change an HTTP publication."""

import re

import pytest
from tests.context.cell_checks import check_complete
from tests.context.cell_dependencies import (
    check_trace,
    formula_class,
    physical_edges,
    stop_reason,
    walk,
)


def graph_control(publication):
    """Isolate B0 exponent and shared-leaf defects after strict rejection of the original."""
    book = publication.positive_copy()
    points = {(p.axis.sheet, p.addr): p for p in book.expected}
    edges = physical_edges(book.truth)
    wrong_classes = set()
    for link in book.links:
        key = tuple(link["cell"].rsplit("!", 1))
        expected = formula_class(book.truth, key, points)
        if link["formula_class"] == expected:
            continue
        assert (expected, link["formula_class"]) == ("hardcoded", "same_period"), key
        assert not link["refs"] and re.search(r"\d[Ee]\d", book.source[key].formula), key
        wrong_classes.add(key)
        link["formula_class"] = expected
        prefix = f"| {link['cell']} |"
        (line,) = (s for s in book.graph_markdown.splitlines() if s.startswith(prefix))
        assert "| same_period |" in line, line
        book.graph_markdown = book.graph_markdown.replace(
            line, line.replace("| same_period |", "| hardcoded |", 1)
        )
    queries = list(book.batches)
    for batches in book.deep.values():
        queries.extend(batches)
    for doc in (book.direct, book.full, book.limited, *(doc for _, doc in queries)):
        for item in doc["observations"]:
            key = item["source"]["sheet"], item["source"]["cell"]
            if key in wrong_classes:
                assert item["formula"]["class"] == "same_period", key
                item["formula"]["class"] = "hardcoded"

    for request, trace in book.walks.items():
        levels, reached = walk(edges, *request)
        expected = stop_reason(book.truth, request, levels, reached, edges)
        if trace["stopped"] == expected:
            continue
        assert expected in {"input", "complete"} and trace["stopped"] == "cycle", request
        assert len(reached) > len(levels) - 1, request
        with pytest.raises(AssertionError, match="Trace .* stopped"):
            check_trace(publication, request, points, edges)
        trace["stopped"] = expected
        text = book.trace_markdown[request]
        assert text.count("- Stopped: `cycle`") == 1
        book.trace_markdown[request] = text.replace(
            "- Stopped: `cycle`", f"- Stopped: `{expected}`"
        )

    if publication.walks == book.walks and not wrong_classes:
        check_complete(publication)
        return publication
    reason = "graph class" if wrong_classes else "Trace .* stopped"
    with pytest.raises(AssertionError, match=reason):
        check_complete(publication)
    check_complete(book)
    return book
