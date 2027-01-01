"""Legacy readers must have the inputs for the particular representation they serve."""

import json

import pytest
from fastapi.testclient import TestClient
from tests.helpers.slice_book import write_slice_job

from finance_context.api.app import create_app
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir


def _client(root, stream):
    cfg = Settings(
        _env_file=None, data_dir=root, session_id="local", embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
    )
    return TestClient(create_app(cfg), raise_server_exceptions=False)


def _refused(client, url, tag):
    for method in (client.get, client.head):
        for headers in ({}, {"If-None-Match": tag}, {"If-None-Match": "*"}):
            response = method(url, headers=headers)
            assert response.status_code == 409, (url, headers, response.status_code)
            assert "etag" not in response.headers


@pytest.mark.parametrize("stream", [False, True])
def test_standalone_values_need_local_periods_and_raw_inputs(tmp_path, stream):
    key, peer = "b" * 64, "d" * 64
    write_slice_job(tmp_path, peer)
    dest = session_job_dir(tmp_path, key)
    path = dest / "context/context.json"
    path.parent.mkdir(parents=True)
    graph = dest / "graph/graph.json"
    graph.parent.mkdir()
    graph.write_text("{}")
    url = f"/v1/context-jobs/{key}/"
    row = {
        "row_key": "Plan|7|Plan!r2", "label": "Долг", "sheet": "Plan",
        "row": 7, "kind": "fact", "values": ["0"], "value_statuses": ["cached"],
        "normalized_values": ["0"],
    }
    block = {
        "block_id": "Plan!r2", "sheet": "Plan", "label_col": 1, "rows": [row],
        "periods": [{"col": 4, "period_key": "2048", "text": "2048"}],
    }
    doc = {
        "meta": {"job_id": key, "stage": "done", "status": "succeeded"},
        "workbook": {}, "blocks": [block],
    }
    original = json.dumps(doc)
    path.write_text(original)
    with _client(tmp_path, stream) as client:
        catalog = client.get(url + "catalog")
        assert catalog.status_code == 200
        assert client.get(url + "context.json").json()["blocks"][0]["rows"][0]["values"] == ["0"]
        tag = catalog.headers["etag"]
        assert client.head(url + "catalog", headers={"If-None-Match": tag}).status_code == 304
        # An empty period and a true zero each still have a local slot.
        for value, status in ((None, "empty"), ("0", "zero_explicit")):
            block["rows"] = [dict(
                row, values=[value], value_statuses=[status], normalized_values=[value],
            )]
            path.write_text(json.dumps(doc))
            assert client.get(url + "catalog").status_code == 200
            observed = client.get(url + "context.json").json()["blocks"][0]["rows"][0]
            assert observed["values"] == [value]
        for fields in (
            {"normalized_values": ["73"]},
            {"values": [False], "normalized_values": ["73"]},
            {"values": [], "normalized_values": ["0"]},
            {"values": [None], "normalized_values": ["0"]},
            {"value_statuses": ["cached"]},
            {"numeric_summary": {"n": 1, "first": "73"}},
            {"values": ["0"], "normalized_values": ["0", "73"]},
            {"values": ["0"], "value_statuses": ["cached", "cached"]},
        ):
            broken = {k: v for k, v in row.items() if k not in (
                "values", "normalized_values", "value_statuses",
            )}
            block["rows"] = [broken | fields]
            path.write_text(json.dumps(doc))
            assert client.get(url + "context.json").status_code == 409, fields
            _refused(client, url + "catalog", tag)
            _refused(client, url + "observations?q=Долг", tag)
            assert client.get(f"/v1/context-jobs/{peer}/summary").status_code == 200

        block["rows"] = [row]
        block["periods"] = []
        path.write_text(json.dumps(doc))
        _refused(client, url + "catalog", tag)
        path.write_text(original)
        assert client.get(url + "catalog").content == catalog.content


@pytest.mark.parametrize("stream", [False, True])
def test_direct_report_placeholder_is_not_a_summary(tmp_path, stream):
    key = "c" * 64
    path = write_slice_job(tmp_path, key) / "graph/graph.json"
    saved = path.read_bytes()
    url = f"/v1/context-jobs/{key}/"
    with _client(tmp_path, stream) as client:
        good = client.get(url + "summary")
        assert good.status_code == 200
        for change in (b"{}", None):
            if change is None:
                path.unlink()
            else:
                path.write_bytes(change)
            _refused(client, url + "summary", good.headers["etag"])
            assert client.get(url + "catalog").status_code == 200
        path.write_bytes(saved)
        fresh = client.get(url + "summary")
        assert fresh.content == good.content
        for request in (client.get, client.head):
            response = request(url + "summary", headers={"If-None-Match": fresh.headers["etag"]})
            assert response.status_code == 304
