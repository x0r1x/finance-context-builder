"""A successful operation, an available projection and a repair hint are different claims."""

import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event

import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import (
    _app,
    _job_dir,
    _spawn_worker,
    _stop_workers,
    _upload,
    _wait_for_terminal,
)
from tests.api.test_b02_formulas import _model
from tests.api.test_b02_publication import _publish, _unavailable
from tests.api.test_b02_recovery import _replace
from tests.api.test_b02_restore import _rewrite

from finance_context.api.app import create_app
from finance_context.app import pipeline
from finance_context.jobqueue.progress import events_key, read_events
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, redis_client, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy
from finance_context.store.publication import CONTEXT, GRAPH, PUBLICATION

PIN = "FCB-Publication"
ROOT = "/v1/context-jobs"


def _hidden(api, path):
    assert api.get(path).status_code == 404
    assert api.get(ROOT).json() == []
    assert api.get(path + "/events").status_code == 404


@pytest.mark.parametrize("stream", [False, True])
def test_completed_record_requires_the_whole_release(tmp_path, monkeypatch, stream):
    for flag in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(flag, str(stream))
    source = tmp_path / "input.xlsx"
    _model(source, "M18", "44", "44")
    with _app(tmp_path) as api:
        def complete():
            job = _upload(api, source).json()["job_id"]
            assert _wait_for_terminal(api, job)["status"] == "succeeded"
            _wait_idle(api, _job_dir(tmp_path, job))
            assert api.get(ROOT).json()[0]["job_id"] == job
            assert '"status":"succeeded"' in api.get(f"{ROOT}/{job}/events").text
            return job

        job = complete()
        dest = _job_dir(tmp_path, job)
        path = f"{ROOT}/{job}"
        url = path + "/catalog"
        pin = api.head(url).headers[PIN]
        for name in (*GRAPH, *CONTEXT, PUBLICATION):
            (dest / name).unlink()
            _hidden(api, path)
            _unavailable(api, url, {PIN: pin, "If-None-Match": "*"})
            if name not in ("context/context.json", PUBLICATION):
                free = api.get(url)
                assert free.status_code == 200 and PIN not in free.headers
            assert job == complete()
            assert (dest / name).is_file()
            fresh = api.head(url).headers[PIN]
            assert fresh != pin
            pin = fresh


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("lost", ["compile", "edges"])
def test_old_index_does_not_downgrade_an_incomplete_release(tmp_path, stream, lost):
    data = _model(tmp_path / "input.xlsx", "SUM(M18:M18)", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    index = dest / "graph/index.parquet"
    edges = dest / "graph/edges.parquet"
    old_edges = pq.read_table(edges).replace_schema_metadata(None)
    cells = book / "ir/cells.parquet"
    with api:
        pin = api.head(url + "catalog").headers[PIN]
        _rewrite(cells, lambda rows: [
            dict(r, formula_raw="SUM(M19:M19)") if r["addr"] == "M20" else r for r in rows
        ])
        neighbor = api.get(url + "observations?q=Neighbor")
        assert neighbor.status_code == 200 and PIN not in neighbor.headers
        (dest / PUBLICATION).unlink()
        assert api.get(url + "graph.json").status_code == 409
        pq.write_table(pq.read_table(index).replace_schema_metadata(None), index)
        for name in ("graph.json", "context.json", "graph.md", "context.md",
                     "graph/trace?from=Plan!M20", "graph/trace?from=Plan!M18&direction=dependents"):
            assert api.get(url + name).status_code == 409, name
        for name in ("catalog", "summary", "observations?q=Result&precedent_depth=1"):
            _unavailable(api, url + name, {"If-None-Match": "*"})
            _unavailable(api, url + name, {PIN: pin})
        (dest / "meta/meta.json").unlink()
        assert api.get(url + "context.json").status_code == 409
        assert api.get(url + "graph.json").status_code == 409
        (dest / "owner.json").unlink(missing_ok=True)
        if lost == "compile":
            (book / "ir/compile.json").unlink()
        else:
            for receipt in index.parent.glob(".*.revision*"):
                receipt.unlink()
            (dest / "graph/edges.parquet").unlink()
        assert api.get(url + "graph.json").status_code == 409
        assert api.get(url + "context.json").status_code == 409
        for name in ("summary", "catalog", "observations?q=Result&precedent_depth=1"):
            _unavailable(api, url + name, {"If-None-Match": "*"})

        # Even a bare four-document restore or a fully untagged pair
        # must not validate the old formula against contradictory live IR.
        index_data = index.read_bytes()
        for receipt in index.parent.glob(".*.revision*"):
            receipt.unlink()
        index.unlink()
        edges.unlink(missing_ok=True)
        (book / "ir/compile.json").unlink(missing_ok=True)
        assert api.get(url + "graph.json").status_code == 409
        _unavailable(api, url + "summary", {"If-None-Match": "*"})
        index.write_bytes(index_data)
        pq.write_table(old_edges, edges)
        pq.write_table(pq.read_table(cells).replace_schema_metadata(None), cells)
        assert api.get(url + "graph.json").status_code == 409
        _unavailable(api, url + "summary", {"If-None-Match": "*"})

        again, _, _, _ = _publish(tmp_path, data, stream=stream, generation=2)
        again.close()
        assert api.get(url + "graph.json", headers={PIN: pin}).status_code == 409
        fresh = api.head(url + "summary").headers[PIN]
        assert fresh != pin
        trace = api.get(url + "graph/trace?from=Plan!M20", headers={PIN: fresh})
        assert trace.status_code == 200
        assert any(node["addr"] == "M18" for node in trace.json()["nodes"])


@pytest.mark.parametrize("stream", [False, True])
def test_untagged_export_without_stages_is_not_a_job(tmp_path, stream):
    data = _model(tmp_path / "input.xlsx", "M18", "44", "44")
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    record = dest / "meta/meta.json"
    metadata = json.loads(record.read_bytes())
    for field in ("session", "release", "mode"):
        metadata.pop(field, None)
    metadata.update(generation=9, source_filename="External.xlsx")
    with api:
        complete = dict(metadata)
        for lost in (False, True):
            metadata = dict(complete)
            if lost:
                (dest / PUBLICATION).unlink()
            for stages in (True, False):
                if not stages:
                    metadata.pop("stages", None)
                _replace(record, json.dumps(metadata).encode())
                _hidden(api, url.rstrip("/"))
                assert "External.xlsx" not in api.get(url + "context.json").text


@pytest.mark.parametrize("stream", [False, True])
def test_interrupted_export_cannot_advance_a_session(tmp_path, monkeypatch, stream):
    for flag in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(flag, str(stream))
    source = tmp_path / "source.xlsx"
    data = _model(source, "M18", "44", "44")
    client, dest, _, url = _publish(tmp_path / "data", data, session="local", stream=stream)
    export = tmp_path / "outside"
    (export / "source").mkdir(parents=True)
    (export / "source/source.xlsx").write_bytes(data)
    settings = client.app.state.ctx.settings
    client.close()

    def interrupt(**kwargs):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "build_context", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            pipeline.Pipeline(settings, export=True).run(
                export, job_id=dest.name, generation=9, source_filename="Внешний.xlsx",
                content_sha256=sha256(data).hexdigest(),
            )
    exported = export / "meta/meta.json"
    interrupted = json.loads(exported.read_bytes())
    pipeline.mark_job_failed(export, dest.name, "RuntimeError", 9)
    failed = json.loads(exported.read_bytes())
    assert interrupted["status"] == "running"
    assert failed["status"] == "failed" and "stages" not in failed
    for old in (interrupted, failed):
        old.pop("mode")  # The old exporter did not record its mode.
    partial = dict(failed)
    partial.pop("build_commit")
    partial.pop("schema_version")
    with _app(tmp_path) as api:
        record = dest / "meta/meta.json"
        assert api.get(url.rstrip("/")).json()["status"] == "succeeded"
        marker = dest / PUBLICATION
        saved = marker.read_bytes()
        for lost in (False, True):
            if lost:
                marker.unlink()
            for foreign in (interrupted, failed, partial):
                _replace(record, json.dumps(foreign).encode())
                _hidden(api, url.rstrip("/"))
                assert "Внешний" not in api.get(url + "summary").text
        _replace(marker, saved)
        assert _upload(api, source).status_code == 202
        assert _wait_for_terminal(api, dest.name)["status"] == "succeeded"
        own = json.loads(record.read_bytes())
        assert (own["generation"], own["source_filename"]) == (2, "model.xlsx")
        assert api.get(ROOT).json()[0]["source_filename"] == "model.xlsx"
        assert '"generation":2' in api.get(url + "events").text


def _wait_idle(api, dest):
    ctx = api.app.state.ctx
    for _ in range(200):
        if not run_lock_busy(dest) and ctx.queue.status(
            rq_job_id(ctx.settings.session_id, dest.name)
        ) not in INFLIGHT_STATUSES:
            return
        time.sleep(.05)
    pytest.fail("worker still active")


@pytest.mark.parametrize("stream", [False, True])
def test_lost_directory_does_not_replay_old_terminal(tmp_path, monkeypatch, stream):
    for flag in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(flag, str(stream))
    source = tmp_path / "input.xlsx"
    _model(source, "M18", "44", "44")
    with _app(tmp_path) as first:
        job = _upload(first, source).json()["job_id"]
        dest = _job_dir(tmp_path, job)
        assert _wait_for_terminal(first, job)["status"] == "succeeded"
        _wait_idle(first, dest)
        settings = first.app.state.ctx.settings
    key = events_key(settings, settings.session_id, job)
    with redis_client(settings) as client:
        last, previous = client.xrevrange(key, count=2)
        assert last[1][b"status"] == b"succeeded"
    shutil.rmtree(dest)
    path = ROOT + "/" + job
    released = Event()
    deadline = time.monotonic() + 35

    def observed(*args):
        if time.monotonic() > deadline:
            raise AssertionError("new terminal frame missing")
        rows = read_events(*args)
        released.set()
        return rows

    monkeypatch.setattr("finance_context.api.routes.events.read_events", observed)
    new = settings.model_copy(update={"embedded_worker": False, "job_events_heartbeat_sec": .2})
    with TestClient(create_app(new)) as api, ThreadPoolExecutor(max_workers=1) as pool:
        assert _upload(api, source).status_code == 202
        assert api.get(path).json()["status"] == "queued"
        request = {"Last-Event-ID": previous[0].decode()}
        reply = pool.submit(api.get, path + "/events", headers=request)
        assert released.wait(5)
        api.app.state.test_workers = [_spawn_worker(new)]
        try:
            assert _wait_for_terminal(api, job)["status"] == "succeeded"
            frames = reply.result(timeout=35).text
            assert '"status":"queued"' in frames
            assert "id: " + last[0].decode() + "\n" not in frames
            assert "event: succeeded" in frames
        finally:
            _stop_workers(api)


@pytest.mark.parametrize("stream", [False, True])
def test_context_repair_reads_the_selected_ir(tmp_path, monkeypatch, stream):
    from finance_context.app import pipeline

    data = _model(tmp_path / "input.xlsx", "M19", "51", "51")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    ir = book / "ir"
    other = shutil.copytree(ir, tmp_path / "other")
    _rewrite(other / "cells.parquet", lambda rows: [
        dict(r, cached_value="87") if r["addr"] == "M19" else r for r in rows
    ])
    original = pipeline.build_context
    calls = []

    def swap(**kwargs):
        calls.append(True)
        saved = ir.rename(tmp_path / "saved")
        other.rename(ir)
        try:
            return original(**kwargs)
        finally:
            ir.rename(other)
            saved.rename(ir)

    def read():
        pin = {PIN: api.head(url + "catalog").headers[PIN]}
        row = api.get(url + "observations?q=Доход", headers=pin).json()["observations"][0]
        trace = api.get(url + "graph/trace?from=Plan!M20", headers=pin).json()
        target = next(n for n in trace["nodes"] if n["addr"] == "M19")
        body = api.get(url + "context.json", headers=pin).content
        return row["value"], target["cached_value"], body

    with api:
        good = read()
        assert good[:2] == ("51", "51")
        (dest / "context/context.md").unlink()
        monkeypatch.setattr(pipeline, "build_context", swap)
        api2, _, _, _ = _publish(tmp_path, data, stream=stream, generation=2)
        api2.close()
        assert calls
        assert read() == good
