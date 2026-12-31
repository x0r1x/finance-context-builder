"""Partial restores across shared and session boundaries."""

import json
import shutil
import subprocess
import sys
import time
from hashlib import sha256

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from tests.api.conftest import _app, _wait_for_terminal
from tests.api.test_b02_publication import _publish, _source, _unavailable
from tests.api.test_b02_recovery import _book, _replace, _text
from tests.helpers.xlsx import CellSpec as C

from finance_context import cli
from finance_context.app import pipeline
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy
from finance_context.store.paths import session_job_dir, shared_book_dir
from finance_context.store.publication import PUBLICATION


def _rewrite(path, transform):
    table = pq.read_table(path)
    rows = transform(table.to_pylist())
    temp = path.with_suffix(".next")
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), temp)
    temp.replace(path)


def _rejected(api, url, deep, addr, tag):
    for headers in ({"If-None-Match": "*"}, {"If-None-Match": tag}, {}):
        _unavailable(api, deep, headers)
    for route in ("graph/trace", "graph/trace.md"):
        assert api.get(url + route, params={"from": addr}).status_code == 409
    assert api.get(url + "summary").status_code == 200


@pytest.fixture(params=[False, True])
def worker(request, tmp_path, monkeypatch):
    for name in ("PARSE_STREAMING", "GRAPH_STREAM", "JSON_STREAM"):
        monkeypatch.setenv(name, str(request.param).lower())
    with _app(tmp_path) as client:
        yield client, request.param


def test_worker_repairs_moved_book_and_moved_session(worker, tmp_path, monkeypatch):
    client, stream = worker
    root = tmp_path / "data"
    label = "Копия" if stream else "Copy"

    def model(value):
        return _book(tmp_path / f"{value}.xlsx", [
            _text("D8", "Year"), C("G8", "2040"), C("H8", "2041"),
            _text("D9", "Base"), C("G9", value), C("H9", "12"),
            _text("D10", label), C("G10", value, "G9"), C("H10", "12", "H9"),
        ])

    def wait(job, dest):
        terminal = _wait_for_terminal(client, job)
        for _ in range(200):
            if not run_lock_busy(dest) and (
                client.app.state.ctx.queue.status(rq_job_id("local", job)) not in INFLIGHT_STATUSES
            ):
                return terminal
            time.sleep(0.05)
        pytest.fail("worker still active")

    def post(data, value, *, force=False):
        response = client.post(
            "/v1/context-jobs", params={"rebuild": force}, files={"file": (value + ".xlsx", data)},
        )
        assert response.status_code == 202
        job = response.json()["job_id"]
        dest = session_job_dir(root, job)
        book = shared_book_dir(root, job)
        assert wait(job, dest)["status"] == "succeeded"
        url = f"/v1/context-jobs/{job}/"
        result = client.get(url + f"observations?q={label}&precedent_depth=1")
        row = result.json()["observations"][0]
        source, = row["formula"]["precedents"]
        assert (row["value"], source["cell"], source["value"]) == (value, "G9", value)
        assert (book / "source/source.xlsx").read_bytes() == data
        meta = json.loads((dest / "meta/meta.json").read_bytes())
        owner = json.loads((dest / "owner.json").read_bytes())
        assert owner["content_sha256"] == meta["content_sha256"] == sha256(data).hexdigest()
        return dest, book, url, meta["generation"]

    data = model("331")
    dest, book, url, _ = post(data, "331")
    peer, other, _, _ = post(model("997"), "997")
    book.rename(tmp_path / "original")
    other.rename(book)
    # Preserve another complete set for a later swap during enqueue.
    shutil.copytree(book, tmp_path / "foreign")
    assert client.get(url + "graph/trace?from=Dots!G10").status_code == 409
    assert post(data, "331")[3] == post(data, "331")[3] == 2
    dest.rename(tmp_path / "parked")
    peer.rename(dest)
    assert client.get(url.rstrip("/")).status_code == 404
    assert client.get(url + "events").status_code == 404
    assert client.get("/v1/context-jobs?q=997").json() == []
    post(data, "331")
    (book / "source/source.xlsx").write_bytes(model("992"))
    fixed = post(data, "331", force=True)
    assert post(data, "331") == fixed

    # Restore the wrong *prepared* book between POST and its RQ child.
    queue = client.app.state.ctx.queue
    enqueue = type(queue).enqueue
    (dest / "context/context.md").unlink()

    def swap_before_child(self, payload):
        book.rename(tmp_path / "repaired")
        (tmp_path / "foreign").rename(book)
        return enqueue(self, payload)

    with monkeypatch.context() as patch:
        patch.setattr(type(queue), "enqueue", swap_before_child)
        response = client.post("/v1/context-jobs", files={"file": ("331.xlsx", data)})
        assert response.json()["status"] == "queued"
    assert wait(dest.name, dest)["error"] == "zip_rejected"
    assert client.get(url + "graph/trace?from=Dots!G10").status_code == 409
    repaired = post(data, "331")
    assert post(data, "331") == repaired


@pytest.mark.parametrize("stream", [False, True])
def test_table_membership_and_page_validation(tmp_path, stream):
    data = _book(tmp_path / "sums.xlsx", [
        C("R2", "70"), C("R8", "5"), *(C(f"A{i}", "25") for i in range(9, 12)),
        _text("C3", "Year"), C("F3", "2031"), C("G3", "2032"),
        _text("C4", "Сумма"), C("F4", "75", "SUM(R:R)"), C("G4", "1"),
        _text("C5", "Total"), C("F5", "75", "SUM(A9:A11)"), C("G5", "1"),
        _text("C6", "Empty"), C("F6", "0", "SUM(S:S)"), C("G6", "0"),
    ])
    api, dest, book, url = _publish(
        tmp_path, data, stream=stream, threshold=2, trace_range_members=1,
    )
    index = dest / "graph/index.parquet"
    edges = dest / "graph/edges.parquet"
    with api:
        for label, addr, members in [
            ("Сумма", "F4", ["R2", "R8"]), ("Total", "F5", ["A9", "A10", "A11"]),
        ]:
            plain = url + "observations?q=" + label
            deep = plain + "&precedent_depth=1"
            cold = api.get(deep)
            tag = cold.headers["etag"]
            trace = url + "graph/trace?from=Dots!" + addr
            assert api.get(trace).json()["edges"][0]["members_total"] == len(members)
            for path, key, removed in [
                (index, "addr", members[:1]), (index, "addr", members),
                (edges, "source", ["Dots!" + addr]),
            ]:
                original = path.read_bytes()
                _rewrite(
                    path, lambda rows, k=key, lost=removed: [r for r in rows if r[k] not in lost],
                )
                _rejected(api, url, deep, "Dots!" + addr, tag)
                assert api.get(plain).status_code == 200
                _replace(path, original)
                assert api.get(deep).content == cold.content
            assert api.get(url + "graph/trace?from=Dots!F6").json()["stopped"] == "leaf"

        for path in (index, edges, book / "ir/cells.parquet", book / "ir/cell_edges.parquet"):
            if path.name == "cell_edges.parquet":
                edges.unlink()
            cold = api.get(deep)
            original = path.read_bytes()
            page = pq.read_metadata(path).row_group(0).column(0).data_page_offset
            _replace(path, original[:page] + bytes(8) + original[page + 8:])
            assert path.stat().st_size == len(original)
            assert pq.read_schema(path).metadata[b"fcb_origin"]
            _rejected(api, url, deep, "Dots!F5", cold.headers["etag"])
            _replace(path, original)
            assert api.get(deep).content == cold.content


@pytest.mark.parametrize("stream", [False, True])
def test_rolled_back_revision_does_not_authorize_in_place_edits(tmp_path, stream):
    api, dest, book, url = _publish(tmp_path, _source(tmp_path / "year.xlsx", True), stream=stream)
    index = dest / "graph/index.parquet"
    receipt = index.with_name(".index.parquet.revision")
    initial = index.read_bytes()
    deep = url + "observations?q=Copy&precedent_depth=1"

    def revision(year):
        return lambda rows: [
            dict(r, period_id=year) if r["node_id"] == "Budget!F10" else r for r in rows
        ]

    with api:
        for period in ("2051", "2052"):
            old = receipt.read_bytes()
            _rewrite(index, revision(period))
            response = api.get(deep)
            item = response.json()["observations"][0]["formula"]["precedents"][0]
            assert item["period_id"] == period
            table = pq.read_table(index)
            rows = revision("2099")(table.to_pylist())
            pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), index)
            assert api.get(deep).status_code == 409
            _replace(receipt, old)
            _rejected(api, url, deep, "Budget!F11", response.headers["etag"])
            check = """
import sys
from pathlib import Path
from finance_context.graph.trace import TraceInputsChanged, trace_graph
try:
    trace_graph(Path(sys.argv[1]), origin="Budget!F11", book_dir=Path(sys.argv[2]))
except TraceInputsChanged:
    sys.exit(0)
sys.exit(1)
"""
            subprocess.run([sys.executable, "-c", check, dest, book], check=True)
            _replace(index, initial)
            assert api.get(deep).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_legacy_restore_without_pipeline_records(tmp_path, stream):
    api, dest, book, url = _publish(tmp_path, _source(tmp_path / "old.xlsx", True), stream=stream)
    (dest / PUBLICATION).unlink()
    (dest / "meta/meta.json").unlink()
    (book / "ir/compile.json").unlink()
    index = dest / "graph/index.parquet"
    pq.write_table(pq.read_table(index).replace_schema_metadata(None), index)
    path = book / "ir/cells.parquet"
    table = pq.read_table(path).replace_schema_metadata(None)
    rows = table.to_pylist()
    for row in rows:
        if row["addr"] == "F10":
            row["cached_value"] = "999"
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    damaged = path.read_bytes()
    with api:
        routes = ("context.json", "graph.json", "context.md", "graph.md", "catalog", "summary")
        # The remaining tags and receipts still identify an incomplete v3.
        for route in routes:
            assert api.get(url + route).status_code == 409
        # Model the pre-marker table pair and IR, neither of which had
        # table provenance or revision records. Keep the real original ZIP.
        for part in (dest / "graph/edges.parquet", book / "ir/cell_edges.parquet"):
            pq.write_table(pq.read_table(part).replace_schema_metadata(None), part)
        for folder in (dest / "graph", book / "ir"):
            for receipt in folder.glob(".*.revision*"):
                receipt.unlink()
        for stage in ("raw", "layout"):
            (book / stage / "inputs.json").unlink()
        for route in routes:
            response = api.get(url + route)
            assert response.status_code == 200 and "FCB-Publication" not in response.headers
        assert api.head(url + "summary", headers={"If-None-Match": "*"}).status_code == 304
        assert api.get(url + "graph/trace?from=Budget!F11").status_code == 409
        deep = url + "observations?q=Copy&precedent_depth=1"
        _unavailable(api, deep, {"If-None-Match": "*"})
        assert path.read_bytes() == damaged and not (dest / PUBLICATION).exists()
        _publish(tmp_path, (book / "source/source.xlsx").read_bytes(), stream=stream, generation=2)
        row = api.get(deep).json()["observations"][0]
        assert row["formula"]["precedents"][0]["value"] == "13"


@pytest.mark.parametrize("stream", [False, True])
def test_diagnostic_survives_lost_flag(tmp_path, stream, monkeypatch):
    data = _book(tmp_path / "stopped.xlsx", [
        _text("D4", "Год"), C("G4", "2035"), C("H4", "2036"),
        _text("D5", "Обрыв"), C("G5", "99", "IF(1,H5+,0)"), C("H5", "99"),
        _text("D6", "Копия"), C("G6", "99", "G5"), C("H6", "88"),
        _text("D7", "Чистый"), C("G7", "4", "2+2"), C("H7", "3"),
        _text("D8", "Смешанный"), C("G8", "103", "G6+G7"), C("H8", "3"),
    ])
    compile_book = pipeline.compile_workbook

    def stopped(book, **kwargs):
        result = compile_book(book, **kwargs)
        side = b'{"sheet":"Dots","addr":"G5","reason":"syntax"}\n'
        (book / "ir/formula_stops.jsonl").write_bytes(side)
        stamp = book / "ir/compile.json"
        fields = json.loads(stamp.read_bytes())
        fields["stops_sha256"] = sha256(side).hexdigest()
        stamp.write_text(json.dumps(fields))
        return result

    monkeypatch.setattr(pipeline, "compile_workbook", stopped)
    api, _, book, url = _publish(tmp_path, data, stream=stream)
    path = book / "ir/cells.parquet"
    with api:
        assert api.get(url + "graph/trace?from=Dots!G6").json()["stopped"] == "unparsed"
        _rewrite(path, lambda rows: [dict(r, unparsed=False) for r in rows])
        for addr, label in (("G5", "Обрыв"), ("G6", "Копия"), ("G8", "Смешанный")):
            query = url + "observations?q=" + label
            _unavailable(api, query + "&precedent_depth=3", {"If-None-Match": "*"})
            assert api.get(query).status_code == 200
            params = {"from": "Dots!" + addr}
            assert api.get(url + "graph/trace", params=params).json()["stopped"] == "unparsed"
            assert "Stopped: `unparsed`" in api.get(url + "graph/trace.md", params=params).text
        mixed = url + "observations?q=и"
        selected = api.get(mixed).json()["observations"]
        assert {"G6", "G7"} <= {item["source"]["cell"] for item in selected}
        for headers in ({"If-None-Match": "*"}, {}):
            _unavailable(api, mixed + "&precedent_depth=3", headers)
        assert api.get(url + "graph/trace?from=Dots!G7").json()["stopped"] == "leaf"
        assert api.get(url + "observations?q=Чистый&precedent_depth=3").status_code == 200


def test_pre_claim_cli_retry_after_parse(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SESSION_ID", "local")
    path = tmp_path / "crash.xlsx"
    _source(path, True)
    cli.build(path, data_dir=tmp_path)
    capsys.readouterr()
    meta = next(tmp_path.rglob("meta/meta.json"))
    state = json.loads(meta.read_bytes())
    state.update(status="running", stage="parse")
    assert "cli_generation" not in state
    meta.write_text(json.dumps(state))
    for status in ("succeeded", "reused"):
        cli.build(path, data_dir=tmp_path)
        assert capsys.readouterr().out.strip().endswith(status)
        assert json.loads(meta.read_bytes())["generation"] == 2


@pytest.mark.parametrize("stream", [False, True])
def test_atomic_formula_correction_preserves_formula_membership(tmp_path, stream):
    api, _, book, url = _publish(tmp_path, _source(tmp_path / "edit.xlsx", True), stream=stream)
    cells = book / "ir/cells.parquet"
    original = cells.read_bytes()
    query = url + "observations?q=Copy&precedent_depth=1"

    def change_formula(text):
        def change(rows):
            for row in rows:
                if row["addr"] == "F11":
                    row["formula_raw"] = text
            return rows

        _rewrite(cells, change)

    with api:
        cold = api.get(query)
        stale = {"If-None-Match": cold.headers["etag"]}
        change_formula("$F$10")
        corrected = api.get(query, headers=stale)
        assert corrected.status_code == 200
        assert corrected.headers["etag"] != cold.headers["etag"]
        assert corrected.json()["observations"][0]["formula"]["precedents"][0]["cell"] == "F10"
        current = {"If-None-Match": corrected.headers["etag"]}
        assert api.head(query, headers=current).status_code == 304
        change_formula(None)
        _unavailable(api, query, current)
        _unavailable(api, query, {"If-None-Match": "*"})
        _replace(cells, original)
        assert api.get(query).content == cold.content
