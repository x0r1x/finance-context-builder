"""An RQ payload and a restored CLI report have different owners."""
import json
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _xlsx
from tests.api.test_job_events import _JOB, _meta, _publish, _settings
from tests.api.test_queue_decisions import _accept_upload, _ctx, _Queue

from finance_context.api.app import create_app
from finance_context.app.ids import job_id_for
from finance_context.app.operation import binding, reserve, session_meta
from finance_context.jobqueue.queue import rq_job_id
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir


@pytest.mark.parametrize("stream", [False, True])
def test_export_without_its_last_marker_is_not_an_upload(tmp_path, stream):
    cfg = Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False,
                   parse_streaming=stream, graph_stream=stream, json_stream=stream)
    data = _xlsx(tmp_path / "sample.xlsx").read_bytes()
    digest = sha256(data).hexdigest()
    job = job_id_for(digest)
    root = "/v1/context-jobs"
    dest = session_job_dir(tmp_path, job)
    path = dest / "meta/meta.json"
    path.parent.mkdir(parents=True)
    stages = dict.fromkeys(("compile", "layout", "graph", "publish"), "old")
    meta = dict(job_id=job, stages=stages, content_sha256=digest, generation=8,
                stage="render", status="running")
    # From full to partial to full, and then remove the entire map.
    with TestClient(create_app(cfg)) as client:
        for missing in (None, "layout", "publish", None, "all"):
            row = dict(meta, stages={k: v for k, v in stages.items() if k != missing})
            if missing == "all":
                row.pop("stages")
            path.write_text(json.dumps(row))
            assert client.get(f"{root}/{job}").status_code == 404
            assert client.get(f"{root}/{job}/events").status_code == 404
            assert job not in client.get(root).text
            assert row == json.loads(path.read_bytes())
        response = client.post(root, files={"file": ("План.xlsx", data)})
        assert response.status_code == 202
        task = client.app.state.ctx.queue._queue.fetch_job(rq_job_id(cfg.session_id, job))
        launch = session_meta(dest)
        assert launch["generation"] == task.args[0]["generation"] == 1
        assert launch["operation"] == task.args[0]["operation"]
        assert "stages" not in launch


def test_saved_redis_counter_survives_interrupted_enqueue(tmp_path):
    class Queue(_Queue):
        def previous_generation(self, session, job_id):
            return 7

        def delete(self, rq_id):
            assert binding(dest)["generation"] == 7
            super().delete(rq_id)
            raise InterruptedError

    queue = Queue("finished")
    ctx = _ctx(tmp_path, queue)
    job = "8" * 64
    dest = ctx.store.dest_dir(job)
    with pytest.raises(InterruptedError):
        _accept_upload(ctx, "Plan.xlsx", b"PK", job, job)
    _accept_upload(ctx, "Plan.xlsx", b"PK", job, job)
    assert session_meta(dest)["generation"] == 8
    assert queue.enqueued == 1


def test_snapshot_owner_and_terminal_event_must_match_current_run(tmp_path):
    cfg = _settings(tmp_path)
    dest = session_job_dir(cfg.data_dir, _JOB)
    dest.mkdir(parents=True)
    token = reserve(dest, 4)
    _meta(cfg, generation=4, operation=token)
    first = _publish(cfg, generation=3)
    _publish(cfg, event="succeeded", status="succeeded", generation=3)
    _publish(cfg, event="failed", status="failed", generation=4)
    with TestClient(create_app(cfg)) as client:
        path = f"/v1/context-jobs/{_JOB}/events"
        r = client.get(path, headers={"Last-Event-ID": first})
        assert "event: failed" in r.text and "succeeded" not in r.text
        _meta(cfg, generation=4, operation="other")
        assert client.get(path).status_code == 404
        _meta(cfg, generation=4, operation=token, status="succeeded")
        assert client.get(path).status_code == 200

def test_status_and_stream_cannot_confirm_an_unreadable_upload(tmp_path):
    cfg = _settings(tmp_path, embedded_worker=False)
    digest = sha256(b"budget").hexdigest()
    job = job_id_for(digest)
    dest = session_job_dir(cfg.data_dir, job)
    dest.mkdir(parents=True)
    token = reserve(dest, 2)
    _meta(cfg, job, status="succeeded", stage="done", generation=2,
          operation=token, content_sha256=digest)
    root = "/v1/context-jobs"
    with TestClient(create_app(cfg)) as client:
        assert client.get(f"{root}/{job}").status_code == 404
        assert client.get(f"{root}/{job}/events").status_code == 404
        assert job not in client.get(root).text
        assert client.head(f"{root}/{job}/catalog").status_code == 409


def test_active_record_from_another_data_root_is_not_our_repeat(tmp_path):
    cfg = _settings(tmp_path, embedded_worker=False)
    other = _settings(tmp_path / "second", embedded_worker=False)
    data = _xlsx(tmp_path / "model.xlsx").read_bytes()
    files = {"file": ("Plan.xlsx", data)}
    root = "/v1/context-jobs"
    with TestClient(create_app(cfg)) as owner, TestClient(create_app(other)) as peer:
        job = owner.post(root, files=files).json()["job_id"]
        previous = binding(session_job_dir(cfg.data_dir, job))
        assert peer.post(root, files=files).status_code == 503
        assert peer.get(f"{root}/{job}").status_code == 404
        assert owner.post(root, files=files).status_code == 202
        assert binding(session_job_dir(cfg.data_dir, job)) == previous
