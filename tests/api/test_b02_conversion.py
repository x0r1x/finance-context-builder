"""The converted ZIP is a derived input, even when newer than the upload."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import xlwt
from tests.api.conftest import _app, _book_dir, _job_dir, _wait_for_terminal
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.excel.legacy import CONVERSION, SOURCE
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy


def _pair(root, amount):
    xls = root / f"{amount}.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("Plan")
    cells = []
    for i, row in enumerate([["Item", 2030, 2031], ["Долг", amount, 19]]):
        for j, value in enumerate(row):
            sheet.write(i, j, value)
            addr = f"{'ABC'[j]}{i + 1}"
            cells.append(CellSpec(addr, str(value), type="inlineStr" if j == 0 else "n"))
    book.save(str(xls))
    build_xlsx(xls.with_suffix(".xlsx"), sheets=[SheetSpec("Plan", cells)])
    return xls


@pytest.fixture
def models(tmp_path, monkeypatch):
    a, b = _pair(tmp_path, 331), _pair(tmp_path, 997)
    script = tmp_path / "soffice"
    script.write_text("""#!/bin/sh
set -eu
root=$(dirname "$0")
while [ "$1" != --outdir ]; do shift; done
for id in 331 997; do
    if cmp -s "$3" "$root/$id.xls"; then
        cp "$root/$id.xlsx" "$2/book.xlsx"
        exit 0
    fi
done
exit 1
""")
    script.chmod(0o755)
    monkeypatch.setenv("SOFFICE_BIN", str(script))
    return a, b


def test_cli_recovers_conversion_across_processes(tmp_path, models, monkeypatch):
    a, b = models

    def build(path, status):
        dest = path.with_suffix(".out")
        result = subprocess.run(
            [Path(sys.executable).with_name("finance-context"), "build", path, "-o", dest,
             "--data-dir", tmp_path], capture_output=True, text=True,
        )
        if status == "unsupported_media_type":
            assert result.returncode == 1 and status in result.stderr
        else:
            assert result.returncode == 0 and result.stdout.strip().endswith(status)
            context = json.loads((dest / "context/context.json").read_bytes())
            row = context["blocks"][0]["rows"][0]
            assert row["label"] == "Долг" and row["values"][0] == path.stem
        return dest

    original = build(a, "succeeded")
    foreign = build(b, "succeeded")
    target = original / SOURCE
    expected = target.read_bytes()
    assert expected != (foreign / SOURCE).read_bytes()
    # Orphan after rename but before conversion receipt, with converter offline.
    (original / CONVERSION).unlink()
    shutil.copyfile(foreign / SOURCE, target)
    with monkeypatch.context() as patch:
        patch.setenv("SOFFICE_BIN", str(tmp_path / "absent"))
        build(a, "unsupported_media_type")
    assert (original / "source.xls").read_bytes() == a.read_bytes()
    build(a, "succeeded")
    build(a, "reused")


@pytest.mark.parametrize("stream", [True, False])
def test_worker_never_adopts_another_conversion(tmp_path, models, stream, monkeypatch):
    for key in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(key, str(stream))
    a, b = models

    def publish(path, force=False):
        response = api.post("/v1/context-jobs", params={"rebuild": force},
                            files={"file": (path.name, path.read_bytes())})
        assert response.status_code == 202, response.text
        job = response.json()["job_id"]
        dest = _job_dir(tmp_path, job)
        assert _wait_for_terminal(api, job)["status"] == "succeeded"
        for _ in range(200):
            if not run_lock_busy(dest) and (
                api.app.state.ctx.queue.status(rq_job_id("local", job)) not in INFLIGHT_STATUSES
            ):
                break
            time.sleep(0.05)
        else:
            pytest.fail("worker still active")
        query = f"/v1/context-jobs/{job}/observations?q=Долг"
        row = api.get(query)
        assert row.json()["observations"][0]["value"] == path.stem
        headers = {"If-None-Match": row.headers["etag"]}
        assert api.head(query, headers=headers).status_code == 304
        assert api.get(query, headers=headers).status_code == 304
        return _book_dir(tmp_path, job), json.loads((dest / "meta/meta.json").read_bytes())

    with _app(tmp_path) as api:
        original, state = publish(a)
        foreign, _ = publish(b)
        for offset in (1, 0, -1):
            target = original / SOURCE
            shutil.copyfile(foreign / SOURCE, target)
            stamp = (original / "source.xls").stat().st_mtime_ns + offset * 10**9
            os.utime(target, ns=(stamp, stamp))
            _, repaired = publish(a, force=offset < 0)
            assert repaired["generation"] == state["generation"] + 1
            assert (original / "source.xls").read_bytes() == a.read_bytes()
            _, state = publish(a)
            assert state["generation"] == repaired["generation"]
