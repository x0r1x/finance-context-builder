"""Evidence needed to serve a report or claim an operation before v3."""

import json

import pyarrow.parquet as pq
import pytest
from tests.api.conftest import _upload
from tests.api.test_b02_formulas import _model
from tests.api.test_b02_publication import _publish, _unavailable
from tests.api.test_b02_restore import _rewrite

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
def test_early_export_claim_is_not_a_session_operation(tmp_path, stream):
    source = tmp_path / "export.xlsx"
    data = _model(source, "M18", "44", "44")
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    (dest / PUBLICATION).unlink()
    assert not (dest / "owner.json").exists()
    _drop_tables(dest)
    # Old build -o stopped before execute_job for the fifth time.
    record = dest / "meta/meta.json"
    raw = json.dumps({
        "rebuild_from": "layout", "status": "queued", "stage": "queued",
        "generation": 5, "cli_generation": 5,
    }).encode()
    record.write_bytes(raw)
    with api:
        assert api.get("/v1/context-jobs").json() == []
        assert api.get(url[:-1]).status_code == 404
        assert api.get(url + "events").status_code == 404
        assert record.read_bytes() == raw
        assert _upload(api, source).status_code == 202
        own = json.loads(record.read_bytes())
        assert own["generation"] == 1 and own["source_filename"] == "model.xlsx"
