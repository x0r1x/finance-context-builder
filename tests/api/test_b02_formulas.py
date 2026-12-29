"""A cache value is never proof of the identity of a precedent."""

import pytest
from tests.api.test_b02_publication import _publish, _unavailable
from tests.api.test_b02_recovery import _replace, _text
from tests.api.test_b02_restore import _rewrite
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx


def _model(path, expression, amount, cached):
    cells = [
        _text("B17", "Period"), C("M17", "2030"), C("N17", "2031"),
        _text("B18", "Долг"), C("M18", "44"), C("N18", "45"),
        _text("B19", "Доход"), C("M19", amount), C("N19", "46"),
        _text("B20", "Result"), C("M20", cached, expression), C("N20", "50"),
        _text("B21", "Neighbor"), C("M21", "44", "M18"), C("N21", "45"),
    ]
    return build_xlsx(path, sheets=[
        SheetSpec("Plan", cells),
        SheetSpec("Итог", [C("M18", "44"), C("M19", amount)]),
    ]).read_bytes()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("old,new,amount,cached", [
    ("SUM(M18:M18)", "SUM(M19:M19)", "44", "44"),
    ("M18", "M19", "44", "44"),
    ("SUM(M18:N18)", "SUM(M19:N19)", "91", None),
    ("'Итог'!M18", "'Итог'!M19", "71", None),
    ("SUM('Итог'!M18:M18)", "SUM('Итог'!M19:M19)", "44", "44"),
])
def test_formula_and_edges_change_together(tmp_path, stream, old, new, amount, cached):
    data = _model(tmp_path / "original.xlsx", old, amount, cached)
    api, _, book, url = _publish(tmp_path, data, stream=stream)
    path = book / "ir/cells.parquet"
    saved = path.read_bytes()
    query = url + "observations?q=Result"
    trace = url + "graph/trace?from=Plan!M20"

    def edit(text):
        _rewrite(path, lambda rows: [
            dict(r, formula_raw=text) if r["addr"] == "M20" else r for r in rows
        ])

    with api:
        deep = query + "&precedent_depth=1"
        cold = api.get(deep)
        assert cold.json()["observations"][0]["formula"]["precedents"][0]["cell"] == "M18"
        edit(old.replace("M18", "$M$18"))
        assert api.get(deep).status_code == api.get(trace).status_code == 200
        tag = api.get(deep).headers["etag"]
        edit(new)
        if new.startswith("SUM"):
            for route in (query, deep):
                for condition in ({}, {"If-None-Match": tag}, {"If-None-Match": "*"}):
                    _unavailable(api, route, condition)
            assert api.get(trace).status_code == 409
            assert api.get(trace.replace("trace?", "trace.md?")).status_code == 409
        else:
            result = api.get(deep, headers={"If-None-Match": tag})
            assert result.status_code == 200
            item = result.json()["observations"][0]
            assert item["formula"]["text"] == new
            assert [p["cell"] for p in item["formula"]["precedents"]] == ["M19"]
            target = "Итог!M19" if "!" in new else "Plan!M19"
            assert [e["target"] for e in api.get(trace).json()["edges"]] == [target]
        for document in ("graph.json", "graph.md", "context.json", "context.md"):
            assert api.get(url + document).status_code == 409
        assert api.get(url + "observations?q=Neighbor&precedent_depth=1").status_code == 200
        assert api.get(url + "graph/trace?from=Plan!M21").status_code == 200
        _replace(path, saved)
        assert api.get(deep).content == cold.content
        updated = _model(tmp_path / "updated.xlsx", new, amount, cached)
        _, _, _, other = _publish(tmp_path, updated, stream=stream)
        assert other != url
        current = api.get(deep.replace(url, other)).json()["observations"][0]
        assert current["formula"]["text"] == new
        assert current["formula"]["precedents"][0]["cell"] == "M19"
