"""Representative references and visible facts on shifted, equal-valued grids."""

from copy import deepcopy
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

import pytest
import xlsxwriter
from tests.context import cell_publication
from tests.context.cell_checks import check_axes, check_complete, check_markdown
from tests.context.cell_document import markdown_tables
from tests.context.cell_oracle import Axis, Measure


def copy_rows(kind):
    assert kind in {"alias", "roll_forward", "both"}
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as wb:
        wb.set_properties({"created": datetime(2025, 2, 1)})
        for axis, first, fixed, labels in (
            (Axis("Парк", 16, "P", "Q", tuple("RSTU")), 2024, "T",
             ("Показатель", "Ед. изм.", "Выработка", "Отгрузка", "Резерв")),
            (Axis("Port", 5, "X", "Y", ("Z", "AA", "AB", "AC")), 2041, "Z",
             ("Metric", "Unit of measure", "Output", "Dispatch", "Reserve")),
        ):
            ws = wb.add_worksheet(axis.sheet)
            ws.write_row(f"{axis.label_col}{axis.header}", [*labels[:2], *range(first, first + 4)])
            base = axis.header + 1
            for row, label in enumerate(labels[2:], base):
                rows[axis, row] = Measure("MWh", "energy", "count")
                ws.write_row(f"{axis.label_col}{row}", [label, "MWh", 21, 21, 21, 21])
            if kind != "roll_forward":
                for col in axis.columns[:-1]:
                    target = f"${col}${base}" if col == fixed else f"{col}{base}"
                    ws.write_formula(f"{col}{base + 1}", "=" + target, None, 21)
            if kind != "alias":
                for prev, col in zip(axis.columns[:-1], axis.columns[1:], strict=True):
                    ws.write_formula(f"{col}{base + 2}", f"={prev}{base}", None, 21)
    return data.getvalue(), rows


def published_rows(root, stream, kind):
    with patch.object(cell_publication, "sample", return_value=copy_rows(kind)):
        return cell_publication.publish(root, stream, "copies", "copies")


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def copies(request, tmp_path_factory):
    return published_rows(tmp_path_factory.mktemp("copy"), request.param, "alias")


def test_owner_evidence_uses_the_dominant_reference(copies):
    check_complete(copies)
    for sheet, exception, absolute in (("Парк", "T18", "=R17C20"), ("Port", "Z7", "=R6C26")):
        book = deepcopy(copies)
        block = next(b for b in book.context["blocks"] if b["sheet"] == sheet)
        (relation,) = block["relations"]
        assert relation["kind"] == "alias"
        assert relation["evidence"] == block["rows"][1]["formula"] == "=R[-1]C[0]"
        assert block["rows"][1]["formula_exceptions"] == [f"{sheet}!{exception}"]
        relation["evidence"] = "=(R[-1]C[0])"
        check_complete(book)
        relation["evidence"] = absolute
        with pytest.raises(AssertionError, match=f"Relations evidence {sheet}!"):
            check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_prior_column_on_the_same_sheet(tmp_path, stream):
    book = published_rows(tmp_path, stream, "roll_forward")
    check_complete(book)
    for block in book.context["blocks"]:
        (relation,) = block["relations"]
        assert relation["kind"] == "roll_forward"
        assert relation["evidence"] == "=R[-2]C[-1]"
        relation["evidence"] = "=R[-2]C[0]"
        with pytest.raises(AssertionError, match="Relations evidence"):
            check_complete(book)
        relation["evidence"] = "=R[-2]C[-1]"


@pytest.mark.parametrize("sheet,addr", [("Парк", "U18"), ("Port", "AC7")])
def test_inline_boundaries_and_captions(copies, sheet, addr):
    ids = check_axes(copies, {p.axis for p in copies.expected})
    cite = f"[{sheet}!{addr}]"
    amount = f"21 {cite}"
    assert amount in copies.markdown
    for digits in ('2<span style="display:inline">1</span>', '2<span hidden>9</span>1'):
        text = copies.markdown.replace(amount, f"{digits} {cite}")
        check_markdown(copies, ids, text=text)
    for digits in (
        '2<span style="display:flow-root">1</span>',
        '2<span style="display:grid">1</span>',
        '<span style="display:inline-grid"><b>2</b><b>1</b></span>',
    ):
        text = copies.markdown.replace(amount, f"{digits} {cite}")
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(copies, ids, text=text)
    table = f"<tr><td>7E3 {cite}</td></tr>"
    h = '<div style="visibility:hidden">'
    for caption in (
        f"Обзор за 2024 год, ссылка {cite}",
        f"Report for 2025, see {cite}",
        f"<table hidden>{table}</table>",
        f'<table hidden style="visibility:visible">{table}</table>',
        f'<table hidden style="display:table;display:none">{table}</table>',
        h + '<table><tr><td>21<span style="visibility:visible"></span></td></tr></table></div>',
    ):
        check_markdown(copies, ids, text=copies.markdown + "\n\n" + caption)
    for extra in (
        f"Сумма 7E3 {cite}",
        f"Output {sheet}!{addr} = -7e+03",
        f"<section><b>7e3</b> {cite}</section>",
        f'<table hidden style="display:table;visibility:visible">{table}</table>',
        h + f'<table hidden style="display:table;visibility:visible">{table}</table></div>',
    ):
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(copies, ids, text=copies.markdown + "\n\n" + extra)


def test_document_wrappers_and_separate_projections(copies):
    ids = check_axes(copies, {p.axis for p in copies.expected})
    assert markdown_tables("<!-- <body>7E3 [Port!AC7]</body> -->") == {}
    for tag in ("body", "html", "section"):
        start = f'<{tag} hidden'
        end = f"\n\n{copies.markdown}\n\n</{tag}>"
        check_markdown(copies, ids, text=start + ' style="display:block">' + end)
        with pytest.raises(AssertionError, match="Markdown"):
            check_markdown(copies, ids, text=start + ">" + end)
    for layer in ("graph", "trace", "context"):
        book = deepcopy(copies)
        claim = "\n\n<aside>Output 7E3 [Port!AC7]</aside>"
        if layer == "graph":
            book.graph_markdown += claim
        elif layer == "trace":
            book.trace_markdown[("Port", "AA7"), "precedents", 3] += claim
        else:
            book.markdown += claim
        with pytest.raises(AssertionError, match="orphan row"):
            check_complete(book)
