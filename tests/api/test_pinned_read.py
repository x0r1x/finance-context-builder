"""The publication condition precedes the HTTP validator and the body."""

import json

import pytest
from tests.api.conftest import _job_dir, _upload, _wait_for_terminal, _xlsx

from finance_context.api.routes import slices

_HEADER = "FCB-Publication"


@pytest.fixture
def released(client, tmp_path):
    key = _upload(client, _xlsx(tmp_path / "sales.xlsx")).json()["job_id"]
    assert _wait_for_terminal(client, key)["status"] == "succeeded"
    return f"/v1/context-jobs/{key}", _job_dir(tmp_path, key)


def test_publication_before_conditional(client, released):
    url, dest = released
    headers = {_HEADER: "another", "If-None-Match": "*"}
    for path in ("/catalog", "/summary", "/observations?q=Revenue"):
        for method in (client.get, client.head):
            refused = method(url + path, headers=headers)
            assert refused.status_code == 409
            assert "etag" not in refused.headers and _HEADER not in refused.headers
    first = client.head(url + "/catalog")
    assert first.status_code == 200
    pin = {_HEADER: first.headers[_HEADER]}
    duplicate = [(_HEADER, pin[_HEADER])] * 2
    assert client.head(url + "/catalog", headers=duplicate).status_code == 409
    for path in ("/catalog", "/summary", "/observations?q=Revenue"):
        body = client.get(url + path, headers=pin)
        assert body.status_code == 200
        assert body.headers[_HEADER] == pin[_HEADER]
        valid = dict(pin, **{"If-None-Match": body.headers["etag"]})
        for method in (client.get, client.head):
            hit = method(url + path, headers=valid)
            assert hit.status_code == 304 and not hit.content
            assert hit.headers[_HEADER] == pin[_HEADER]
            assert hit.headers["etag"] == body.headers["etag"]
    for suffix in ("trace", "trace.md"):
        trace = url + "/graph/" + suffix
        params = {"from": "P&L!B2"}
        assert client.get(trace, params=params, headers=headers).status_code == 409
        answer = client.get(trace, params=params, headers=pin)
        assert answer.status_code == 200 and answer.headers[_HEADER] == pin[_HEADER]
    for name in ("context.json", "graph.json", "context.md", "graph.md"):
        path = url + "/" + name
        assert client.get(path, headers=headers).status_code == 409
        doc = client.get(path, headers=pin)
        assert doc.headers[_HEADER] == pin[_HEADER]
        assert doc.content == (dest / name.split(".")[0] / name).read_bytes()


def test_equal_numbers_different_label_during_projection(client, released, monkeypatch):
    url, dest = released
    pin = {_HEADER: client.head(url + "/catalog").headers[_HEADER]}
    original = slices._read_json
    path = dest / "context/context.json"
    old = path.read_bytes()
    changed = json.dumps(json.loads(old)).replace("Revenue", "Expense").encode()
    assert b"Expense" in changed
    seen = []

    def mid_read(captured):
        path.write_bytes(changed)
        try:
            seen.append(captured)
            return original(captured)
        finally:
            path.write_bytes(old)

    monkeypatch.setattr(slices, "_read_json", mid_read)
    data = client.get(url + "/catalog", headers=pin)
    assert seen and data.status_code == 200
    assert "Revenue" in data.text and "Expense" not in data.text
    path.write_bytes(changed)
    stale = dict(pin, **{"If-None-Match": "*"})
    assert client.head(url + "/catalog", headers=stale).status_code == 409
    assert client.get(url + "/context.json", headers=pin).status_code == 409
    path.write_bytes(old)
    assert client.get(url + "/catalog", headers=pin).content == data.content


def test_copy_validated_before_wildcard_and_recovery(client, released, monkeypatch):
    from finance_context.store import release

    url, dest = released
    path = dest / "graph/graph.json"
    data = path.read_bytes()
    catalog = url + "/catalog"
    pin = client.head(catalog).headers[_HEADER]
    cached = {_HEADER: pin, "If-None-Match": "*"}
    copy = release.shutil.copyfile

    def switch(source, target):
        if source != path:
            return copy(source, target)
        path.write_bytes(data + b" ")
        try:
            return copy(source, target)
        finally:
            path.write_bytes(data)

    with monkeypatch.context() as patch:
        patch.setattr(release.shutil, "copyfile", switch)
        assert client.head(catalog, headers=cached).status_code == 409
    assert client.head(catalog, headers=cached).status_code == 304
    marker = dest / release.MANIFEST
    record = marker.read_bytes()
    marker.unlink()
    assert client.get(catalog, headers=cached).status_code == 409
    assert _HEADER not in client.head(catalog).headers
    marker.write_bytes(record)
    assert client.get(catalog, headers=cached).status_code == 304
