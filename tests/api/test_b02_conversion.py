"""The converted ZIP is a derived input, even when newer than the upload."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pyarrow.parquet as pq
import pytest
import xlwt
from fastapi.testclient import TestClient
from tests.api.conftest import _app, _book_dir, _job_dir, _wait_for_terminal
from tests.api.test_b02_publication import _unavailable
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context import cli
from finance_context.api.app import create_app
from finance_context.excel.legacy import CONVERSION, SOURCE
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy
from finance_context.settings import Settings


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


@pytest.mark.parametrize("stream", [False, True])
def test_markerless_xls_requires_a_verified_rebuild(tmp_path, models, stream, monkeypatch, capsys):
    for key in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(key, str(stream))
    a, b = models
    root = tmp_path / "data"

    def build(status):
        cli.build(a, data_dir=root)
        assert capsys.readouterr().out.strip().endswith(status)

    build("succeeded")
    dest = next((root / "sessions/local/jobs").iterdir())
    book = _book_dir(tmp_path, dest.name)
    url = f"/v1/context-jobs/{dest.name}/"
    with TestClient(create_app(Settings(data_dir=root, embedded_worker=False))) as api:
        paths = ["catalog", "summary", "observations?q=Долг"]
        tags = {name: api.get(url + name).headers["etag"] for name in paths}
        for stripped in (False, True):
            # Preserve A's identity even inside the report, as the old pipeline
            # did when it consumed B's converted file at A's path.
            for name in ("context.json", "context.md"):
                path = dest / "context" / name
                assert b"331" in path.read_bytes()
                path.write_bytes(path.read_bytes().replace(b"331", b"997"))
            shutil.copyfile(b.with_suffix(".xlsx"), book / SOURCE)
            (book / CONVERSION).unlink()
            (dest / "meta/publication.json").unlink()
            if stripped:
                (dest / "meta/meta.json").unlink()
                (dest / "graph/index.parquet").unlink()
            else:
                index = dest / "graph/index.parquet"
                pq.write_table(pq.read_table(index).replace_schema_metadata(None), index)
            for name in ("context.json", "context.md", "graph.json", "graph.md",
                         "graph/trace?from=Plan!B2"):
                response = api.get(url + name)
                assert response.status_code == 409 and b"997" not in response.content
            for name in paths:
                for headers in ({}, {"If-None-Match": "*"}, {"If-None-Match": tags[name]}):
                    _unavailable(api, url + name, headers)
            build("succeeded")
            pin = api.head(url + "catalog").headers["FCB-Publication"]
            build("reused")
            response = api.get(url + paths[-1], headers={"FCB-Publication": pin})
            assert response.json()["observations"][0]["value"] == "331"
            assert (book / "source.xls").read_bytes() == a.read_bytes()


@pytest.mark.parametrize("stream", [False, True])
def test_legacy_conversion_without_original_or_extension(tmp_path, models, stream, monkeypatch):
    for key in ("PARSE_STREAMING", "JSON_STREAM", "GRAPH_STREAM"):
        monkeypatch.setenv(key, str(stream))
    a, b = models
    renamed = a.with_suffix(".renamed.xlsx")
    renamed.write_bytes(a.read_bytes())
    root = tmp_path / "data"
    cli.build(renamed, data_dir=root)
    dest = next((root / "sessions/local/jobs").iterdir())
    book = _book_dir(tmp_path, dest.name)
    url = f"/v1/context-jobs/{dest.name}/"
    with TestClient(create_app(Settings(data_dir=root, embedded_worker=False))) as api:
        assert api.get(url + "observations?q=Долг").json()["observations"][0]["value"] == "331"
        for name in ("context.json", "context.md"):
            p = dest / "context" / name
            p.write_bytes(p.read_bytes().replace(b"331", b"997"))
        index = dest / "graph/index.parquet"
        legacy_index = pq.read_table(index).replace_schema_metadata(None)
        for part in ("meta/publication.json", "meta/meta.json", "graph/index.parquet"):
            (dest / part).unlink()
        (book / CONVERSION).unlink()
        shutil.copyfile(b.with_suffix(".xlsx"), book / SOURCE)
        (book / "source.xls").unlink()
        for lost in (False, True):
            if lost:
                (book / SOURCE).unlink()
                pq.write_table(legacy_index, index)
            assert api.get(url + "context.json").status_code == 409
            _unavailable(api, url + "catalog", {"If-None-Match": "*"})
        # Lose the entire shared directory and the last records of a
        # pipeline. Even the matching digest of an OLE file at the ZIP
        # path cannot prove that this was an original ZIP.
        book.rename(tmp_path / "saved")
        (dest / "owner.json").unlink()
        edges = dest / "graph/edges.parquet"
        pq.write_table(pq.read_table(edges).replace_schema_metadata(None), edges)
        for receipt in index.parent.glob(".*.revision*"):
            receipt.unlink()
        legacy_edges = edges.read_bytes()
        for remove in (False, True):
            if remove:
                index.unlink()
                edges.unlink()
            for name in ("context.json", "context.md", "graph.json", "graph.md",
                         "graph/trace?from=Plan!B2"):
                assert api.get(url + name).status_code == 409
            for name in ("catalog", "summary", "observations?q=Долг"):
                _unavailable(api, url + name, {"If-None-Match": "*"})
        context = dest / "context/context.json"
        original = context.read_bytes()
        doc = json.loads(original)
        for fields, key in ((doc["meta"], "content_sha256"), (doc["meta"], "source_filename"),
                            (doc["meta"], "schema_version"), (doc, "schema_version")):
            del fields[key]
            context.write_text(json.dumps(doc), encoding="utf-8")
            assert api.get(url + "context.json").status_code == 409
            _unavailable(api, url + "catalog", {"If-None-Match": "*"})
            _unavailable(api, url + "observations?q=Долг", {})
        # Stripping the upload down to the shape of a direct report
        # cannot disown the original graph tables or its Markdown.
        graph = dest / "graph/graph.json"
        saved = graph.read_bytes()
        minimal = {
            "meta": {k: doc["meta"][k] for k in ("job_id", "status", "stage")},
            "blocks": doc["blocks"], "workbook": {},
        }
        context.write_text(json.dumps(minimal))
        graph.write_text("{}")
        pq.write_table(legacy_index, index)
        edges.write_bytes(legacy_edges)
        for lose_tables in (False, True):
            if lose_tables:
                index.unlink()
                edges.unlink()
            assert api.get(url + "context.json").status_code == 409
            _unavailable(api, url + "catalog", {"If-None-Match": "*"})
        leftovers = ("graph/graph.md", "context/context.md.renderer", "context/context.md")
        for path in leftovers:
            (dest / path).rename(tmp_path / Path(path).name)
            assert api.get(url + "context.json").status_code == 409
        # Removing axis_ids cannot make external axes or unbound values inline.
        minimal["axes"] = doc["axes"]
        for field in ("axis_ids", "axes", "series"):
            if field == "axes":
                minimal.pop(field)
            for block in minimal["blocks"]:
                if field == "axis_ids":
                    block.pop(field, None)
                if field == "series":
                    for row in block["rows"]:
                        row.pop(field, None)
            context.write_text(json.dumps(minimal))
            _unavailable(api, url + "observations?q=Долг", {"If-None-Match": "*"})
            assert api.get(url + "context.json").status_code == 409
        for path in leftovers:
            (tmp_path / Path(path).name).rename(dest / path)
        graph.write_bytes(saved)
        context.write_bytes(original)
        (book / SOURCE).parent.mkdir(parents=True)
        shutil.copyfile(renamed, book / SOURCE)
        assert api.get(url + "context.json").status_code == 409
        cli.build(renamed, data_dir=root)
        assert api.get(url + "observations?q=Долг").json()["observations"][0]["value"] == "331"
