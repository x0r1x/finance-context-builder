"""A single row template is not the expression at each physical address."""

from copy import deepcopy

import pytest
from tests.context.cell_checks import check_axes, check_complete, check_markdown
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
