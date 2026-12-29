"""The release belongs to the actual inputs, including during partial restores."""

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event

import pytest
from tests.api.test_b02_formulas import _model
from tests.api.test_b02_publication import _publish, _unavailable
from tests.api.test_b02_recovery import _replace
from tests.api.test_b02_restore import _rewrite

from finance_context import cli
from finance_context.api.publication import PublicationRead
from finance_context.api.routes import documents
from finance_context.app.pipeline import Pipeline
from finance_context.graph import trace
from finance_context.store.publication import PUBLICATION

PIN = "FCB-Publication"


def _during_request(monkeypatch, issue, path, substitute):
    """Pause the real request at two barriers. Only the writer changes bytes."""
    entered, changed, ready, restored = (Event() for _ in range(4))
    original = path.read_bytes()
    start, finish = PublicationRead.__init__, PublicationRead.finish

    def pause(self, *args):
        start(self, *args)
        entered.set()
        assert changed.wait(10)

    def resume(self, response):
        ready.set()
        assert restored.wait(10)
        return finish(self, response)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(PublicationRead, "__init__", pause)
        patch.setattr(PublicationRead, "finish", resume)
        reader = pool.submit(issue)
        assert entered.wait(10)
        try:
            _replace(path, substitute)
            changed.set()
            reader.add_done_callback(lambda _: ready.set())
            assert ready.wait(10)
        finally:
            _replace(path, original)
            restored.set()
        return reader.result(timeout=10)


@pytest.mark.parametrize("stream", [False, True])
def test_release_covers_actual_read(tmp_path, monkeypatch, stream):
    data = _model(tmp_path / "plan.xlsx", "M18", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    path = book / "ir/cells.parquet"
    query = url + "observations?q=Result&precedent_depth=1"
    with api:
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        good = api.get(query, headers=pin)
        assert good.json()["observations"][0]["formula"]["text"] == "M18"
        saved = path.read_bytes()
        _rewrite(path, lambda rows: [
            dict(r, formula_raw="M19") if r["addr"] == "M20" else r for r in rows
        ])
        bad = path.read_bytes()
        assert api.get(query, headers=pin).status_code == 409
        assert api.get(query).json()["observations"][0]["formula"]["text"] == "M19"
        _replace(path, saved)
        response = _during_request(monkeypatch, lambda: api.get(query, headers=pin), path, bad)
        if response.status_code != 409:
            assert response.headers[PIN] == pin[PIN]
            assert response.json()["observations"][0]["formula"]["text"] == "M18"
            assert response.content == good.content


@pytest.mark.parametrize("stream", [False, True])
def test_loss_of_release_does_not_create_a_legacy_export(tmp_path, stream):
    data = _model(tmp_path / "plan.xlsx", "SUM(M18:M18)", "44", None)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    cells = book / "ir/cells.parquet"
    before = cells.read_bytes()
    missing = [dest / p for p in ("graph/graph.json", PUBLICATION, "meta/meta.json",
                                  "graph/index.parquet")]
    if stream:
        missing.reverse()
    with api:
        good = api.get(url + "context.json")
        assert good.status_code == 200
        _rewrite(cells, lambda rows: [
            dict(r, formula_raw="SUM(M19:M19)") if r["addr"] == "M20" else r for r in rows
        ])
        backup = {}
        for path in missing:
            backup[path] = path.read_bytes()
            path.unlink()
            for name in ("context.json", "context.md"):
                assert api.get(url + name).status_code == 409, path
            _unavailable(api, url + "observations?q=Result", {"If-None-Match": "*"})
        for path in reversed(missing):
            path.write_bytes(backup[path])
            assert api.get(url + "context.json").status_code == 409
        _replace(cells, before)
        _publish(tmp_path, data, stream=stream, generation=2)
        assert api.get(url + "context.json").content == good.content


@pytest.mark.parametrize("stream", [False, True])
def test_export_meta_is_not_session_state(tmp_path, stream):
    data = _model(tmp_path / "plan.xlsx", "M18", "44", None)
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    export = tmp_path / "out"
    (export / "source").mkdir(parents=True)
    (export / "source/source.xlsx").write_bytes(data)
    Pipeline(api.app.state.ctx.settings).run(
        export, job_id=dest.name, generation=7, content_sha256=sha256(data).hexdigest(),
        source_filename="Чужая.xlsx",
    )
    meta = "meta/meta.json"
    with api:
        assert api.get(url.rstrip("/")).json()["status"] == "succeeded"
        _replace(dest / meta, (export / meta).read_bytes())
        for lost in (False, True):
            if lost:
                (dest / PUBLICATION).unlink()
            assert api.get("/v1/context-jobs").json() == []
            assert api.get(url.rstrip("/")).status_code == 404
            assert api.get(url + "events").status_code == 404
            doc = api.get(url + "context.json")
            assert doc.status_code == (409 if lost else 200) and "Чужая" not in doc.text


@pytest.mark.parametrize("stream", [False, True])
def test_explicit_output_mode_is_not_a_directory_name(tmp_path, capsys, stream, monkeypatch):
    for flag in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(flag, str(stream))
    source = tmp_path / "model.xlsx"
    _model(source, "M18", "44", "44")
    releases, records = set(), set()
    for location in ("exports/one", "jobs/one", "Jobs/one", "sub/jobs/маржа"):
        dest = tmp_path / location
        cli.build(source, output=dest, data_dir=tmp_path)
        capsys.readouterr()
        first = json.loads((dest / PUBLICATION).read_bytes())
        records.add((dest / "meta/meta.json").read_bytes())
        releases.add(first["release"])
        cli.build(source, output=dest, data_dir=tmp_path)
        assert capsys.readouterr().out.strip().endswith("reused"), location
        assert json.loads((dest / PUBLICATION).read_bytes()) == first
        assert first["generation"] == 1 and first["session"] is None
        assert (dest / "meta/meta.json").read_bytes() in records
    assert len(releases) == 4 and len(records) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_edge_revision_does_not_inherit_period_metadata(tmp_path, stream):
    data = _model(tmp_path / "plan.xlsx", "M18+N18", "44", None)
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    edges = dest / "graph/edges.parquet"
    saved = edges.read_bytes()
    with api:
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        trace = url + "graph/trace?from=Plan!"
        cold = api.get(trace + "M20", headers=pin)
        assert cold.status_code == 200
        for target, offset, lag in (("M19", 0, "same"), ("N19", 1, "1")):
            _rewrite(edges, lambda rows, target=target: [
                dict(r, target="Plan!" + target)
                if r["source"] == "Plan!M20" and r["target"] == "Plan!M18" else r
                for r in rows
            ])
            assert api.get(trace + "M20", headers=pin).status_code == 409
            for q in ("M20", target + "&direction=dependents"):
                response = api.get(trace + q)
                assert response.status_code == 200 and PIN not in response.headers
                assert response.headers["FCB-Projection"] == "revised"
                doc = response.json()
                assert next(n for n in doc["nodes"] if n["addr"] == "M20")["formula"] == "M18+N18"
                edge = next(e for e in doc["edges"] if e["target"] == "Plan!" + target)
                assert (edge["col_offset"], edge["period_lag"]) == (offset, lag)
                assert next(n for n in doc["nodes"] if n["addr"] == target)["period_id"] == (
                    "2031" if offset else "2030"
                )
            _replace(edges, saved)
            assert api.get(trace + "M20", headers=pin).content == cold.content
            assert api.get(trace + "M20").content == cold.content


@pytest.mark.parametrize("stream", [False, True])
def test_temporary_period_cannot_authenticate_an_answer(tmp_path, monkeypatch, stream):
    data = _model(tmp_path / "years.xlsx", "$M$18", "44", None if stream else "44")
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    path = dest / "graph/index.parquet"
    trace = url + "graph/trace?from=Plan!M20"
    obs = url + "observations?q=Result&precedent_depth=1"
    with api:
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        cold = api.get(obs, headers=pin)
        assert cold.json()["observations"][0]["formula"]["precedents"][0]["period_id"] == "2030"
        saved = path.read_bytes()
        _rewrite(path, lambda rows: [
            dict(r, period_id="2091") if r["node_id"] == "Plan!M18" else r for r in rows
        ])
        changed = path.read_bytes()
        revised = api.get(obs)
        assert PIN not in revised.headers
        assert revised.json()["observations"][0]["formula"]["precedents"][0]["period_id"] == "2091"
        _unavailable(api, obs, {**pin, "If-None-Match": "*"})
        _replace(path, saved)
        # Exercise a warm validator of the revision, as well as the original.
        for condition in (None, "*", cold.headers["etag"], revised.headers["etag"]):
            headers = pin if not condition else {**pin, "If-None-Match": condition}
            for method in (api.get, api.head):
                def issue(method=method, headers=headers):
                    return method(obs, headers=headers)

                response = _during_request(monkeypatch, issue, path, changed)
                assert response.status_code == 409
                assert "etag" not in response.headers and PIN not in response.headers
        for route in (trace, trace.replace("trace?", "trace.md?"), obs):
            for headers in (pin, {}):
                def read(route=route, headers=headers):
                    return api.get(route, headers=headers)

                result = _during_request(monkeypatch, read, path, changed)
                assert result.status_code == 409 or (
                    result.status_code == 200 and result.content == api.get(route).content
                )
        assert api.get(obs, headers=pin).content == cold.content


@pytest.mark.parametrize("stream", [False, True])
def test_stream_owns_its_bytes_after_response_headers(tmp_path, monkeypatch, stream):
    data = _model(tmp_path / "source.xlsx", "M18", "44", "44")
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    with api:
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        for name in ("context.json", "context.md", "graph.json", "graph.md"):
            part = dest / name.split(".")[0] / name
            original = part.read_bytes()
            next_chunk = documents._next_chunk
            swapped = False

            def after_headers(iterator, path=part, data=original, read=next_chunk):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    path.write_bytes(b"x" * len(data))
                return read(iterator)

            with monkeypatch.context() as patch:
                patch.setattr(documents, "_next_chunk", after_headers)
                result = api.get(url + name, headers=pin)
            assert swapped and result.status_code == 200
            assert result.headers[PIN] == pin[PIN] and result.content == original
            part.write_bytes(original)


@pytest.mark.parametrize("stream", [False, True])
def test_swapping_parent_during_parquet_decode(tmp_path, monkeypatch, stream):
    """A directory round trip leaves even inode and ctime of its files intact."""
    data = _model(tmp_path / "plan.xlsx", "M18", "44", "44")
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    live = dest / "graph"
    alternate = shutil.copytree(live, tmp_path / "alternate")
    _rewrite(alternate / "index.parquet", lambda rows: [
        dict(r, period_id="2091") if r["node_id"] == "Plan!M18" else r for r in rows
    ])
    query = url + "observations?q=Result&precedent_depth=1"
    with api, ThreadPoolExecutor(max_workers=1) as pool:
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        good = api.get(query, headers=pin)
        assert good.json()["observations"][0]["formula"]["precedents"][0]["period_id"] == "2030"
        opened, shifted, read, restored = (Event() for _ in range(4))
        original = trace.read_parquet

        def decode(path):
            if path.name != "index.parquet":
                return original(path)
            opened.set()
            assert shifted.wait(10)
            try:
                return original(path)
            finally:
                read.set()
                assert restored.wait(10)

        monkeypatch.setattr(trace, "read_parquet", decode)
        reader = pool.submit(api.get, query, headers=pin)
        assert opened.wait(10)
        previous = live.rename(tmp_path / "saved")
        try:
            alternate.rename(live)
            shifted.set()
            assert read.wait(10)
        finally:
            live.rename(alternate)
            previous.rename(live)
            restored.set()
        answer = reader.result(timeout=10)
        assert answer.status_code == 409 or (
            answer.content == good.content and answer.headers["etag"] == good.headers["etag"]
        )
