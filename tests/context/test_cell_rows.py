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


def copy_rows(kind, names=("Парк", "Port")):
    assert kind in {"alias", "roll_forward", "both"}
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as wb:
        wb.set_properties({"created": datetime(2025, 2, 1)})
        for axis, first, fixed, labels in (
            (Axis(names[0], 16, "P", "Q", tuple("RSTU")), 2024, "T",
             ("Показатель", "Ед. изм.", "Выработка", "Отгрузка", "Резерв")),
            (Axis(names[1], 5, "X", "Y", ("Z", "AA", "AB", "AC")), 2041, "Z",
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


@pytest.mark.parametrize("layer", ["context", "graph", "trace"])
def test_cited_quantity_outside_the_table(copies, layer):
    request = ("Парк", "R18"), "precedents", 3
    cite = "[Парк!U18]"
    assert f"21 {cite}" in copies.markdown
    for extra, valid in (
        (f"Обзор за 2024 год, ссылка {cite}", True),
        (f"<span hidden>876 MWh {cite}</span>", True),
        (f'<span style="display:none">876 MWh {cite}</span>', True),
        (f'<span hidden style="display:block grid">876 MWh {cite}</span>', False),
        (f"876 MWh {cite}", False),
        (f"94 кг {cite}", False),
        (f"876 GJ, {cite}", False),
        (f"<b>876</b> <i>GJ</i>, {cite}", False),
        (f"37,5 ГДж / м³, {cite}", False),
        (f"37 GJ per tonne, {cite}", False),
        (f"37,5 кг CO₂/т, {cite}", False),
        (f"37.5 kg CO2e/kWh, {cite}", False),
        (f"37 ящ. на смену, {cite}", False),
        (f"<b>Summary 2048.</b> {cite}", True),
        (f"Report for <b>2048</b>. {cite}", True),
        (f"<i>Обзор за</i> 2037. {cite}", True),
        (f"Обзор за 2037 год. {cite}", True),
        (f"2037 GJ, {cite}", False),
        (f"2048 {cite}", False),
        (f"3.25 GJ {cite}", False),
        (f"76 ящ./смену {cite}", False),
        (f"План на 2026 год {cite}", True),
        (f"Report for 2025, see {cite}", True),
        (f"394,5 МВт·ч {cite}", False),
        (f"876 {cite}", False),
        (f"7E3 {cite}", False),
        (f"7E3 <i>МВт·ч</i> {cite}", False),
    ):
        book = deepcopy(copies)
        fragment = f"\n\n<div>Выработка {extra}</div>"
        if layer == "context":
            book.markdown += fragment
        elif layer == "graph":
            book.graph_markdown += fragment
        else:
            book.trace_markdown[request] += fragment
        # Comparing two identical renders is insufficient evidence of a valid document.
        with patch("tests.context.cell_checks.render_markdown", return_value=book.markdown):
            if valid:
                check_complete(book)
            else:
                with pytest.raises(AssertionError, match="orphan row"):
                    check_complete(book)


@pytest.mark.parametrize("display", ["block grid", "block flow-root", "grid"])
def test_one_box_and_two_fragments(copies, display):
    ids = check_axes(copies, {p.axis for p in copies.expected})
    claim = "21 [Парк!U18]"
    box = f'<span style="display:{display}">{{}}</span>'
    for correct in (box.format(claim), box.format("21") + " [Парк!U18]"):
        text = copies.markdown.replace(claim, correct)
        assert text != copies.markdown
        check_markdown(copies, ids, text=text)
    split = "2" + box.format("1") + " [Парк!U18]"
    with pytest.raises(AssertionError, match="Markdown row"):
        check_markdown(copies, ids, text=copies.markdown.replace(claim, split))


@pytest.mark.parametrize("field", [
    "edges", "precedents", "truncated", "cycles", "dangling_classes", "iterate",
    "neighbors", "precedents_total", "circularity_hints", "depth", "formula",
])
def test_json_types_before_iteration_or_comparison(copies, field):
    book = deepcopy(copies)
    leaf = book.walks[("Парк", "R17"), "precedents", 3]
    first = next(
        x for x in book.deep[1][0][1]["observations"]
        if x["source"] == {"sheet": "Парк", "cell": "R17"}
    )
    reserve = next(
        r for b in book.context["blocks"] if b["sheet"] == "Парк"
        for r in b["rows"] if r["row"] == 19
    )
    target, correct, invalid = {
        "edges": (leaf, [], {}),
        "precedents": (first["formula"], [], {}),
        "truncated": (book.full, False, 0),
        "cycles": (book.graph, [], {}),
        "dangling_classes": (book.graph, {}, []),
        "iterate": (book.graph, False, 0),
        "neighbors": (reserve, [], {}),
        "circularity_hints": (book.graph, [], {}),
        "depth": (leaf["nodes"][0], 0, False),
        "formula": (
            first, {"text": None, "class": None, "precedents": [], "precedents_total": 0}, [],
        ),
        "precedents_total": (book.limited["observations"][0]["formula"], 0, False),
    }[field]
    assert type(target[field]) is type(correct) and target[field] == correct
    target[field] = invalid
    with pytest.raises(AssertionError, match=field):
        check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_extra_quantity_in_both_shared_render_and_published_http(tmp_path, stream, monkeypatch):
    from finance_context.models.context import ContextDocument
    from finance_context.render import markdown

    render_row = markdown._row_line
    claim = "Выработка 876 MWh [Парк!U18]"

    def changed(*args, **kwargs):
        line = render_row(*args, **kwargs)
        if "[Парк!U19]" in line:
            line += f"\n\n<aside>{claim}</aside>"
        return line

    monkeypatch.setattr(markdown, "_row_line", changed)
    book = published_rows(tmp_path, stream, "alias")
    assert book.markdown == markdown.render_markdown(ContextDocument.model_validate(book.context))
    assert claim in book.markdown and "21 [Парк!U18]" in book.markdown
    assert book.source["Парк", "U18"].value == "21"
    with pytest.raises(AssertionError, match="orphan row"):
        check_complete(book)


def test_wire_shapes_on_other_origins_and_depths(copies):
    for depth in (1, 3):
        book = deepcopy(copies)
        doc = book.deep[depth][0][1]
        doc["truncated"] = 0
        with pytest.raises(AssertionError, match="truncated"):
            check_complete(book)
        doc["truncated"] = False
        item = next(
            x for x in doc["observations"] if x["source"] == {"sheet": "Port", "cell": "Z6"}
        )
        assert item["formula"]["precedents"] == []
        item["formula"]["precedents"] = {}
        with pytest.raises(AssertionError, match="precedents"):
            check_complete(book)
    # Reverse leaf walk, same value, different source and period.
    book = deepcopy(copies)
    doc = book.walks[("Port", "AA7"), "dependents", 3]
    assert doc["edges"] == []
    doc["edges"] = {}
    with pytest.raises(AssertionError, match="edges"):
        check_complete(book)


def test_projection_collections_fail_at_their_boundary(copies):
    for layer in ("traces", "walks", "trace_markdown", "deep"):
        book = deepcopy(copies)
        setattr(book, layer, [])
        with pytest.raises(AssertionError, match="Trace|Observations"):
            check_complete(book)
    for field, wrong in (("nodes", {}), ("edges", [[]]), ("depth", True)):
        book = deepcopy(copies)
        book.walks[("Port", "AA7"), "dependents", 3][field] = wrong
        with pytest.raises(AssertionError, match=field):
            check_complete(book)
    for field, wrong in (("observations", {}), ("observations", [[]]), ("truncated", None)):
        book = deepcopy(copies)
        book.limited[field] = wrong
        with pytest.raises(AssertionError, match="Observations"):
            check_complete(book)


@pytest.mark.parametrize("flag", [False, True])
def test_catalog_formula_flag_is_boolean(copies, flag):
    book = deepcopy(copies)
    row = next(r for r in book.catalog["rows"] if r["has_formula"] is flag)
    row["has_formula"] = int(flag)
    with pytest.raises(AssertionError, match="has_formula"):
        check_complete(book)


def test_catalog_and_graph_metadata(copies):
    check_complete(copies)
    for key, value in (
        ("label_path", {}), ("label_path", [False]), ("label_path", ["foreign"]),
        ("offset", False), ("contract", []), ("artifacts", []),
        ("edges", "ir/edges.parquet"), ("cell_edges", 0),
    ):
        book = deepcopy(copies)
        target = {
            "label_path": book.catalog["rows"][0],
            "offset": book.catalog,
            "edges": book.graph["contract"],
            "cell_edges": book.graph["artifacts"],
        }.get(key, book.graph)
        assert key in target
        target[key] = value
        with pytest.raises(AssertionError, match=key):
            check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_measured_sheet_names_are_identifiers(tmp_path, stream):
    names = "Линия 12 ГДж", "Line 12 GJ"
    with patch.object(cell_publication, "sample", return_value=copy_rows("alias", names)):
        book = cell_publication.publish(tmp_path, stream, session="names")
    check_complete(book)
    ids = check_axes(book, {p.axis for p in book.expected})
    for sheet, addr in zip(names, ("R18", "AA7"), strict=True):
        assert book.source[sheet, addr].value == "21"
        cite = f"[{sheet}!{addr}]"
        assert f"21 {cite}" in book.markdown
        check_markdown(book, ids, text=book.markdown + f"\n\nSee {cite}")
        with pytest.raises(AssertionError, match="orphan row"):
            check_markdown(book, ids, text=book.markdown + f"\n\n876 kg CO₂e {cite}")
        with pytest.raises(AssertionError, match="orphan row"):
            check_markdown(book, ids, text=book.markdown + f"\n\n{sheet}")


@pytest.mark.parametrize("layer", ["context", "graph", "precedents", "dependents"])
def test_visible_claim_roles(copies, layer):
    cite = "[Парк!R18]"
    for fragment, valid in (
        ("Обзор за 2037 год. План на 2037.", True),
        ("Обзор за 2037 год. Прирост на 2037", False),
        ("Report for 2048. Increase by 2048", False),
        ("876&nbsp;кг CO₂-экв./т", False),
        ("876 kg of steam per hour,", False),
        ("876 kg/t,\n", False),
        ("Прирост на 2037 г/т", False),
        ('876 <div style="display:grid">kg/t</div>', False),
        ('<span style="opacity:0"><b style="visibility:visible">876 kg/t</b></span>', True),
        ('876 <span style="display:block">kg/t</span>', False),
        ('<span style="display:grid"><b>876</b><i>kg/t</i></span>', False),
        ('<span style="visibility:hidden">876 kg CO₂e</span>', True),
        ('<span hidden>Прирост на 2037</span>', True),
        ('<span hidden style="display:inline-block">876 kg CO₂e</span>', False),
    ):
        book = deepcopy(copies)
        extra = f"\n\n<aside>{fragment} {cite}</aside>"
        if layer == "context":
            book.markdown += extra
        elif layer == "graph":
            book.graph_markdown += extra
        else:
            book.trace_markdown[("Парк", "R18"), layer, 3] += extra
        with patch("tests.context.cell_checks.render_markdown", return_value=book.markdown):
            if valid:
                check_complete(book)
            else:
                with pytest.raises(AssertionError, match="orphan row"):
                    check_complete(book)


def test_atomic_inline_boxes(copies):
    ids = check_axes(copies, {p.axis for p in copies.expected})
    claim = "21 [Port!AA7]"
    assert claim in copies.markdown
    for display in ("inline-block", "inline flow-root", "inline-flex", "inline-grid",
                    "inline-table", "inline grid", "table-caption"):
        box = f'<span style="display:{display}">{{}}</span>'
        check_markdown(copies, ids, text=copies.markdown.replace(claim, box.format(claim)))
        wrapped = "21 [" + box.format("Port!AA7") + "]"
        check_markdown(copies, ids, text=copies.markdown.replace(claim, wrapped))
        broken = "21 [Port!AA" + box.format("7") + "]"
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(copies, ids, text=copies.markdown.replace(claim, broken))
        split = "2" + box.format("1") + " [Port!AA7]"
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(copies, ids, text=copies.markdown.replace(claim, split))


def test_context_row_and_period_types(copies):
    for key, wrong in (("hidden", 0), ("check_row", 0), ("indent", False), ("index", True)):
        book = deepcopy(copies)
        target = (
            book.context["axes"][0]["periods"][0] if key == "index"
            else book.context["blocks"][0]["rows"][0]
        )
        assert target[key] == wrong and type(target[key]) is not type(wrong)
        target[key] = wrong
        with pytest.raises(AssertionError, match=key):
            check_complete(book)


def test_cache_warning_is_not_a_measurement():
    warning = "1 formula cell(s) missing cached values (e.g. Линия 12 ГДж!U18)"
    metadata = {("li", warning)}
    assert markdown_tables("- " + warning, metadata=metadata) == {}
    for altered in (warning.replace("1 formula", "2 formula"), warning.replace("U18", "U19")):
        with pytest.raises(AssertionError, match="orphan row"):
            markdown_tables("- " + altered, metadata=metadata)
