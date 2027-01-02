"""Loss of metadata cannot promote an export or change the active operation."""

import json
import shutil
import time
from hashlib import sha256

from fastapi.testclient import TestClient
from tests.api.conftest import _job_dir, _upload, _wait_for_terminal, _xlsx
from tests.api.test_job_events import _settings
from typer.testing import CliRunner

from finance_context.api.app import create_app
from finance_context.app.ids import job_id_for
from finance_context.cli import app
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, DuplicateEnqueue, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy
from finance_context.store.paths import session_job_dir

_ROOT = "/v1/context-jobs"


def _hidden(client, job):
    url = f"{_ROOT}/{job}"
    assert client.get(url).status_code == 404
    assert job not in client.get(_ROOT).text
    assert client.get(url + "/events").status_code == 404


def test_losing_export_fields_does_not_establish_session(tmp_path):
    cfg = _settings(tmp_path, embedded_worker=False)
    path = _xlsx(tmp_path / "sheet.xlsx")
    job = job_id_for(sha256(path.read_bytes()).hexdigest())
    dest = session_job_dir(cfg.data_dir, job)
    result = CliRunner().invoke(app, ["build", str(path), "-o", str(dest)])
    assert result.exit_code == 0, result.output
    meta = dest / "meta/meta.json"
    data = json.loads(meta.read_bytes())
    with TestClient(create_app(cfg)) as client:
        for missing in ("generation", "content_sha256", "stages"):
            reduced = {k: v for k, v in data.items() if k not in ("stages", missing)}
            meta.write_text(json.dumps(reduced))
            _hidden(client, job)
        meta.write_text(json.dumps(data))
        _hidden(client, job)
        assert _upload(client, path).status_code == 202
        assert json.loads(meta.read_bytes())["generation"] == 1


def test_omitted_digest_cannot_bypass_terminal_readability(client, tmp_path):
    job = _upload(client, _xlsx(tmp_path / "sales.xlsx")).json()["job_id"]
    assert _wait_for_terminal(client, job)["status"] == "succeeded"
    dest = _job_dir(tmp_path, job)
    ctx = client.app.state.ctx
    key = rq_job_id(ctx.settings.session_id, job)
    deadline = time.monotonic() + 15
    while run_lock_busy(dest) or ctx.queue.status(key) in INFLIGHT_STATUSES:
        assert time.monotonic() < deadline
        time.sleep(0.03)
    meta = dest / "meta/meta.json"
    doc = dest / "context/context.json"
    old, original = meta.read_bytes(), doc.read_bytes()
    doc.write_bytes(b"{}")
    _hidden(client, job)
    obj = json.loads(old)
    obj.pop("content_sha256")
    meta.write_text(json.dumps(obj))
    _hidden(client, job)
    doc.write_bytes(original)
    meta.write_bytes(old)
    assert client.get(f"{_ROOT}/{job}").json()["status"] == "succeeded"


def test_uncertain_active_owner_is_not_a_repeat(tmp_path):
    cfg = _settings(tmp_path, embedded_worker=False)
    path = _xlsx(tmp_path / "plan.xlsx")
    with TestClient(create_app(cfg)) as client:
        job = _upload(client, path).json()["job_id"]
        dest = session_job_dir(cfg.data_dir, job)
        queue = client.app.state.ctx.queue
        key = rq_job_id(cfg.session_id, job)
        first = tmp_path / "first"
        shutil.copytree(dest, first)
        assert _upload(client, path).status_code == 202
        queue.delete(key)
        assert _upload(client, path).status_code == 202
        payload = queue._queue.fetch_job(key).args[0]
        assert payload["generation"] == 2
        second = tmp_path / "second"
        dest.rename(second)
        first.rename(dest)
        for generation in (1, 2):
            for name in ("operation.json", "meta/meta.json"):
                file = dest / name
                obj = json.loads(file.read_bytes())
                obj["generation"] = generation
                file.write_text(json.dumps(obj))
            assert _upload(client, path).status_code == 503
            assert queue._queue.fetch_job(key).args[0] == payload
            _hidden(client, job)
        dest.rename(first)
        second.rename(dest)
        assert _upload(client, path).status_code == 202
        assert queue._queue.fetch_job(key).args[0] == payload


def test_duplicate_after_admission_compares_active_token(tmp_path, monkeypatch):
    cfg = _settings(tmp_path, embedded_worker=False)
    path = _xlsx(tmp_path / "late.xlsx")
    job = job_id_for(sha256(path.read_bytes()).hexdigest())
    with TestClient(create_app(cfg)) as client:
        queue = client.app.state.ctx.queue
        enqueue = queue.enqueue

        def concurrent(payload):
            enqueue({**payload, "operation": "different"})
            raise DuplicateEnqueue(rq_job_id(cfg.session_id, job))

        monkeypatch.setattr(queue, "enqueue", concurrent)
        assert _upload(client, path).status_code == 503
        assert queue._queue.fetch_job(rq_job_id(cfg.session_id, job)).args[0][
            "operation"
        ] == "different"
        _hidden(client, job)
