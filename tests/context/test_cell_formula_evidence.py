"""A single row template is not the expression at each physical address."""

from copy import deepcopy

import pytest
from tests.context.cell_checks import check_axes, check_complete, check_markdown
from tests.context.cell_controls import graph_control
from tests.context.cell_oracle import formula_template
from tests.context.cell_publication import publish

from finance_context.models.context import ContextDocument
from finance_context.render.markdown import render_markdown


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def varied(request, tmp_path_factory):
    book = publish(tmp_path_factory.mktemp("varied"), request.param, "varied")
    check_complete(book)
    return book


def test_template_votes_include_uncached_formulas_only_among_formula_cells(varied):
    winner, tie = varied.context["blocks"][0]["rows"][:2]
    assert winner["formula"] == "=12+5"
    assert winner["formula_exceptions"] == ["Fleet!AA6", "Fleet!AC6", "Fleet!AD6"]
    assert tie["formula"] == "=8+9"
    assert tie["formula_exceptions"] == ["Fleet!AB7", "Fleet!AC7", "Fleet!AD7", "Fleet!AH7"]
    observations = {o["source"]["cell"]: o for o in varied.full["observations"]}
    assert len(observations) == 48
    for addr, value, expression in (
        ("AE6", None, "12+5"), ("AF6", "0", None), ("AG6", None, None),
        ("AH6", "17", None), ("AH7", None, "1+1"),
    ):
        item = observations[addr]
        assert (item["value"], item["formula"]["text"]) == (value, expression)
    ids = check_axes(varied, {p.axis for p in varied.expected})
    for wrong in ("", "=8+9", "=12+6"):
        text = varied.markdown.replace("| =12+5 |", f"| {wrong} |")
        assert text != varied.markdown
        with pytest.raises(AssertionError, match="Markdown row"):
            check_markdown(varied, ids, text=text)
    # A real warnings section is allowed, a data table under it is not.
    extra = "## Warnings\n\n| A | B |\n| --- | --- |\n| Fuel | 0 [Fleet!AE6] |"
    text = varied.markdown.replace("## Warnings", extra + "\n")
    with pytest.raises(AssertionError, match="Markdown warnings"):
        check_markdown(varied, ids, text=text)


@pytest.mark.parametrize("where", ["row", "series", "both"])
@pytest.mark.parametrize("field", ["formula", "formula_exceptions"])
def test_wrong_summary_even_if_rerendered(varied, where, field):
    book = deepcopy(varied)
    row = book.context["blocks"][0]["rows"][0]
    for name, doc in (("row", row), ("series", row["series"][0])):
        if where in (name, "both"):
            doc[field] = "=8+9" if field == "formula" else ["Fleet!AE6"]
    book.markdown = render_markdown(ContextDocument.model_validate(book.context))
    with pytest.raises(AssertionError, match="Fleet"):
        check_complete(book)


@pytest.mark.parametrize("stage", [
    "raw", "ir", "template", "graph", "trace", "direct", "limited", "full", "all_observations",
])
@pytest.mark.parametrize("wrong", [None, "8+9"])
def test_formula_substitution_or_loss_without_changing_cache(varied, stage, wrong):
    book = deepcopy(varied)
    key = "Fleet", "AE6"
    assert book.source[key].formula == "12+5" and book.source[key].value is None
    if stage in ("raw", "ir"):
        getattr(book, stage)[key]["formula_raw"] = wrong
    elif stage == "template":
        book.ir[key]["formula_template"] = "=" + wrong if wrong else None
    elif stage == "graph":
        link, = (link for link in book.links if link["cell"] == "Fleet!AE6")
        link["formula"] = wrong
    elif stage == "trace":
        book.traces[key][0]["formula"] = wrong
    else:
        for name in ("direct", "limited", "full"):
            if stage in (name, "all_observations"):
                items = getattr(book, name)["observations"]
                item, = (o for o in items if o["source"]["cell"] == "AE6")
                item["formula"]["text"] = wrong
    with pytest.raises(AssertionError, match="AE6"):
        check_complete(book)


@pytest.mark.parametrize("stream", [False, True])
def test_copied_references_and_exceptions_beyond_the_first_page(tmp_path, stream):
    book = publish(tmp_path, stream, "references")
    check_complete(book)
    _, relative, mixed, fixed, different = book.context["blocks"][0]["rows"]
    assert relative["formula"] == "=R[-1]C[0]+1" and relative["formula_exceptions"] == []
    assert mixed["formula"] == "=R11C[0]+R[-2]C6"
    assert fixed["formula"] == "=R11C6-17"
    assert different["formula"] == "=0+17"
    assert different["formula_exceptions"] == [f"Склад!{c}15" for c in "GHIJKLMN"]
    assert [len(d["observations"]) for _, d in book.batches] == [48, 12]
    page = book.batches[-1][1]["observations"]
    last, = (o for o in page if o["source"]["cell"] == "Q15")
    assert last["formula"]["text"] == "11+6" and last["value"] == "17"
    last["formula"]["text"] = "10+7"
    with pytest.raises(AssertionError, match="Q15"):
        check_complete(book)


@pytest.mark.parametrize("expression, expected", [
    ("1E3-993", "=1000-993"),
    ("1e+03-993", "=1000-993"),
    ("E3 + 1.5E+03 - 1500", "=R[-11]C[-10]+1500-1500"),
    ('1E3&" E3 1E3 "', '=1000&" E3 1E3 "'),
    ("-1.25E+2+132", "=-125+132"),
    ("+.7e1", "=+7"),
    ("7.000E00", "=7"),
    ("7E-7+6.9999993", "=7e-07+6.9999993"),
    ("E3+1E3-1000", "=R[-11]C[-10]+1000-1000"),
    ("1E-3+E3-0.001", "=0.001+R[-11]C[-10]-0.001"),
    ("$E3+E$3-$E$3", "=R[-11]C5+R3C[-10]-R3C5"),
    ("1.25e2-e3", "=125-R[-11]C[-10]"),
])
def test_numeric_operands_and_references(expression, expected):
    assert formula_template("O14", expression) == expected


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "streaming"])
def scientific_publication(request, tmp_path_factory):
    return publish(tmp_path_factory.mktemp("scientific"), request.param, "scientific")


@pytest.fixture(scope="module")
def scientific(scientific_publication):
    return graph_control(scientific_publication)


def test_exponents_survive_publication_without_creating_a_reference(scientific_publication):
    book = scientific_publication
    key = "Rates", "O14"
    assert book.source[key].formula == "1E3-993" and book.source[key].value == "7"
    for cell in (book.ir[key], book.traces[key][0]):
        assert cell["formula_template"] == "=1000-993"
    assert "| =1000-993 |  | 7 [Rates!O14]" in book.markdown
    first = {o["source"]["cell"]: o for o in book.full["observations"]}
    assert first["O14"]["formula"]["text"] == "1E3-993"
    assert first["P14"]["formula"]["text"] == "1e+03 - 993"
    assert [len(d["observations"]) for _, d in book.batches] == [48, 8]
    page = {o["source"]["cell"]: o for o in book.batches[-1][1]["observations"]}
    assert page["E6"]["formula"]["text"] == "E3+1E3-1000"
    assert book.ir["Выручка", "E6"]["formula_template"] == "=R[-3]C[0]+1000-1000"
    assert page["L6"]["formula"]["text"] == "7e-07+6.9999993"
    assert page["L6"]["value_status"] == "empty"


@pytest.mark.parametrize("stage", ["ir", "trace", "summary", "markdown", "http", "reference"])
def test_wrong_exponent_or_reference_with_same_cached_value(scientific, stage):
    book = deepcopy(scientific)
    key = "Rates", "O14"
    false_link = "=1R[-11]C[-10]-993"
    if stage == "ir":
        book.ir[key]["formula_template"] = false_link
    elif stage == "trace":
        book.traces[key][0]["formula_template"] = false_link
    elif stage == "summary":
        block, = (b for b in book.context["blocks"] if b["sheet"] == "Rates")
        row, = (r for r in block["rows"] if r["row"] == 14)
        row["formula"] = row["series"][0]["formula"] = false_link
        book.markdown = render_markdown(ContextDocument.model_validate(book.context))
    elif stage == "markdown":
        book.markdown = book.markdown.replace("=1000-993", false_link)
        assert book.markdown != scientific.markdown
    elif stage == "http":
        # An equivalent numeric spelling is still the wrong physical formula.
        item, = (o for o in book.full["observations"] if o["source"]["cell"] == "O14")
        item["formula"]["text"] = "1000-993"
    else:
        page = book.batches[-1][1]["observations"]
        item, = (o for o in page if o["source"]["cell"] == "E6")
        item["formula"]["text"] = "7+1E3-1000"
    with pytest.raises(AssertionError, match="E6" if stage == "reference" else "Rates"):
        check_complete(book)
