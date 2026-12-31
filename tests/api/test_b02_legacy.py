"""Evidence needed to serve a report or claim an operation before v3."""

import json
from hashlib import sha256

import pyarrow.parquet as pq
import pytest
from tests.api.conftest import _upload
from tests.api.test_b02_formulas import _model
from tests.api.test_b02_publication import _publish, _unavailable
from tests.api.test_b02_restore import _rewrite

from finance_context.app import pipeline
from finance_context.graph.trace import TraceInputsChanged, trace_graph
from finance_context.store.publication import PUBLICATION


def _drop_tables(dest):
    for part in ("graph/index.parquet", "graph/edges.parquet"):
        (dest / part).unlink()
    for receipt in (dest / "graph").glob(".*.revision*"):
        receipt.unlink()


@pytest.mark.parametrize("stream", [False, True])
def test_residual_edges_disagree_despite_equal_values(tmp_path, stream):
    data = _model(tmp_path / "old.xlsx", "SUM(M18:M18)", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    cells = book / "ir/cells.parquet"
    edges = book / "ir/cell_edges.parquet"
    saved = cells.read_bytes()
    with api:
        previous = api.get(url + "summary")
        pin = {"FCB-Publication": previous.headers["FCB-Publication"]}
        for file in (dest / PUBLICATION, dest / "meta/meta.json",
                     book / "ir/compile.json"):
            file.unlink()
        _drop_tables(dest)
        for receipt in edges.parent.glob(".*.revision*"):
            receipt.unlink()
        for ref in ("Plan!M18:M18", "Plan!M19:M19"):
            _rewrite(edges, lambda rows, ref=ref: [
                dict(row, target="Plan!M19", range_ref=ref) if row["source"] == "Plan!M20"
                else row for row in rows
            ])
            cells.unlink()
            for restore in (False, True):
                if restore:
                    cells.write_bytes(saved)
                _unavailable(api, url + "summary", {"If-None-Match": "*"})
                _unavailable(api, url + "summary", pin)
                assert api.get(url + "graph.json").status_code == 409
                assert api.get(url + "graph/trace?from=Plan!M20").status_code == 409
        # A bare job record does not authorize a direct IR read either.
        (book / "raw/workbook.json").unlink()
        (book / "layout/layout.json").unlink()
        (dest / "meta/meta.json").write_text(json.dumps({"job_id": dest.name}))
        with pytest.raises(TraceInputsChanged):
            trace_graph(dest, origin="Plan!M20", book_dir=book)


@pytest.mark.parametrize("stream", [False, True])
def test_pre_marker_catalog_does_not_depend_on_graph(tmp_path, stream):
    data = _model(tmp_path / "old.xlsx", "AVERAGE(M18:M18)", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    cells = book / "ir/cells.parquet"
    with api:
        pin = api.get(url + "summary").headers["FCB-Publication"]
        for file in (dest / PUBLICATION, dest / "meta/meta.json",
                     book / "ir/compile.json", book / "raw/inputs.json",
                     book / "layout/inputs.json"):
            file.unlink()
        for path in (dest / "graph/index.parquet", dest / "graph/edges.parquet",
                     cells, book / "ir/cell_edges.parquet"):
            pq.write_table(pq.read_table(path).replace_schema_metadata(None), path)
            for receipt in path.parent.glob(".*.revision*"):
                receipt.unlink()
        catalog = url + "catalog?q=Neighbor"
        before = api.get(catalog)
        assert before.status_code == 200 and before.json()["total"] == 1
        (dest / "graph/graph.json").unlink()
        for lose_cells in (False, True):
            if lose_cells:
                cells.unlink()
            response = api.get(catalog)
            assert response.status_code == 200 and response.content == before.content
            assert "FCB-Publication" not in response.headers
            conditional = {"If-None-Match": before.headers["etag"]}
            assert api.head(catalog, headers=conditional).status_code == 304
            _unavailable(api, catalog, {"FCB-Publication": pin})
            assert api.get(url + "context.json").status_code == 409
            _unavailable(api, url + "summary", {"If-None-Match": "*"})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("phase", ["queued", "early", "late", "timeout", "interrupted"])
def test_export_claim_is_not_a_session_operation(tmp_path, stream, phase):
    source = tmp_path / "export.xlsx"
    data = _model(source, "M18", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    (dest / PUBLICATION).unlink()
    assert not (dest / "owner.json").exists()
    _drop_tables(dest)
    record = dest / "meta/meta.json"
    claim = {
        "rebuild_from": "layout", "status": "queued", "stage": "queued",
        "generation": 5, "cli_generation": 5,
    }
    if phase != "queued":
        claim.pop("cli_generation")
        claim.update(job_id=dest.name, status="failed", stage="failed", error="RuntimeError")
    if phase in ("late", "timeout", "interrupted"):
        # After stage entry the export names the input. Even without the
        # shared book a matching digest cannot authorize the operation.
        book.rename(tmp_path / "parked")
        claim.pop("rebuild_from")
        claim.update(source_filename=source.name, content_sha256=sha256(data).hexdigest())
        if phase == "timeout":
            claim["error"] = "TimeoutError"
        if phase == "interrupted":
            stamps = {stage: "stamp" for stage in ("compile", "layout", "graph", "publish")}
            claim.update(status="running", stage="build", stages=stamps, error=None)
    raw = json.dumps(claim).encode()
    record.write_bytes(raw)
    with api:
        assert api.get("/v1/context-jobs").json() == []
        assert api.get(url[:-1]).status_code == 404
        assert api.get(url + "events").status_code == 404
        assert record.read_bytes() == raw
        assert _upload(api, source).status_code == 202
        own = json.loads(record.read_bytes())
        assert own["generation"] == 1 and own["source_filename"] == "model.xlsx"


@pytest.mark.parametrize("stream", [False, True])
def test_operand_cannot_take_another_role(tmp_path, stream):
    data = _model(tmp_path / "pair.xlsx", "MAX(M18:M18)+M19", "44", "88")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    for path in (dest / PUBLICATION, dest / "meta/meta.json", book / "ir/compile.json"):
        path.unlink()
    _drop_tables(dest)
    edges = book / "ir/cell_edges.parquet"
    saved = edges.read_bytes()
    with api:
        tag = api.get(url + "summary").headers["etag"]
        for ref in ("Plan!M18:M18", "Plan!M19"):
            _rewrite(edges, lambda rows, ref=ref: [
                dict(r, target="Plan!M19", range_ref=ref) if r["kind"] == "range" else r
                for r in rows
            ])
            for route in ("context.json", "graph.json", "graph/trace?from=Plan!M20"):
                assert api.get(url + route).status_code == 409
            _unavailable(api, url + "summary", {"If-None-Match": tag})
            edges.write_bytes(saved)
            assert api.get(url + "summary").status_code == 200


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("expr,cached", [
    ("SUM(M18:M19)+SUM(M19:M19)", "132"), ("'ИТОГ'!M19+M18", "88"),
])
def test_legacy_operands_follow_compiler_projection(tmp_path, stream, expr, cached):
    data = _model(tmp_path / "shared.xlsx", expr, "44", cached)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    for path in (dest / PUBLICATION, dest / "meta/meta.json", book / "ir/compile.json"):
        path.unlink()
    _drop_tables(dest)
    with api:
        assert api.get(url + "summary").status_code == 200
        assert api.get(url + "graph.json").status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_reduced_receipt_cannot_reuse_partial_pipeline(tmp_path, stream):
    src = tmp_path / "done.xlsx"
    api, dest, _, url = _publish(tmp_path, _model(src, "M18", "44", "44"), stream=stream)
    record = dest / "meta/meta.json"
    saved = json.loads(record.read_bytes())
    (dest / PUBLICATION).unlink()
    _drop_tables(dest)
    record.write_text(json.dumps({k: saved[k] for k in ("status", "stage", "publisher")}))
    with api:
        assert api.get(url[:-1]).status_code == 404
        assert api.get(url + "events").status_code == 404
        assert api.get("/v1/context-jobs").json() == []
        _unavailable(api, url + "catalog", {"If-None-Match": "*"})
        for _ in range(2):
            assert _upload(api, src).json()["status"] == "queued"


@pytest.mark.parametrize("stream", [False, True])
def test_parse_reads_the_selected_zip_across_parent_swap(tmp_path, stream, monkeypatch):
    source = _model(tmp_path / "original.xlsx", "M19", "57", "57")
    other = _model(tmp_path / "other.xlsx", "M19", "83", "83")
    original = pipeline.parse_workbook

    def swap(selected, book, **kwargs):
        folder = book / "source"
        folder.rename(tmp_path / "saved")
        folder.mkdir()
        (folder / "source.xlsx").write_bytes(other)
        try:
            return original(selected, book, **kwargs)
        finally:
            folder.rename(tmp_path / "foreign")
            (tmp_path / "saved").rename(folder)

    monkeypatch.setattr(pipeline, "parse_workbook", swap)
    api, _, book, url = _publish(tmp_path, source, stream=stream)
    with api:
        assert (book / "source/source.xlsx").read_bytes() == source
        pin = {"FCB-Publication": api.head(url + "catalog").headers["FCB-Publication"]}
        response = api.get(url + "observations?q=Result&precedent_depth=1", headers=pin)
        row = response.json()["observations"][0]
        assert row["value"] == "57"
        assert [(p["cell"], p["value"]) for p in row["formula"]["precedents"]] == [("M19", "57")]


@pytest.mark.parametrize("stream", [False, True])
def test_operand_occurrences_and_schema_before_conditional_read(tmp_path, stream):
    data = _model(tmp_path / "twice.xlsx", "M18+M18", "44", "88")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    for path in (dest / PUBLICATION, dest / "meta/meta.json", book / "ir/compile.json"):
        path.unlink()
    _drop_tables(dest)
    operands = book / "ir/edges.parquet"
    table = pq.read_table(operands)
    assert table["source"].to_pylist() == ["Plan!M20", "Plan!M20", "Plan!M21"]
    with api:
        tag = api.get(url + "summary").headers["etag"]
        for broken in (table.slice(1), table.drop(["kind"]), table.take([0, 2, 2])):
            pq.write_table(broken, operands)
            _unavailable(api, url + "summary", {"If-None-Match": tag})
            assert api.get(url + "graph.json").status_code == 409
            assert api.get(url + "context.json").status_code == 409
            _unavailable(api, url + "observations?q=Result", {"If-None-Match": "*"})
            pq.write_table(table, operands)
            assert api.get(url + "summary").status_code == 200
        graph = dest / "graph/graph.json"
        saved = graph.read_bytes()
        graph.write_text("{}")
        _unavailable(api, url + "summary", {"If-None-Match": "*"})
        graph.unlink()
        _unavailable(api, url + "summary", {})
        graph.write_bytes(saved)
        assert api.head(url + "summary").status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_partial_range_cannot_borrow_another_member(tmp_path, stream):
    formula = "SUM(M18:M19)+SUM(N18:N19)"
    data = _model(tmp_path / "range.xlsx", formula, "44", "179")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    for path in (dest / PUBLICATION, dest / "meta/meta.json", book / "ir/compile.json"):
        path.unlink()
    _drop_tables(dest)
    edges = book / "ir/cell_edges.parquet"
    saved = edges.read_bytes()
    with api:
        tag = api.get(url + "summary").headers["etag"]
        # Keep both range references and the physical row count. One member
        # is lost and another is replaced by a node for its entire range.
        _rewrite(edges, lambda rows: [
            dict(r, target="Plan!N18:N19", range_ref="Plan!N18:N19")
            if r["target"] == "Plan!M19" else r for r in rows
        ])
        _unavailable(api, url + "summary", {"If-None-Match": tag})
        edges.write_bytes(saved)
        assert api.get(url + "summary").status_code == 200
