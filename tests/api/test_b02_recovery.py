"""Partial restores against the HTTP and CLI readers, using only synthetic books."""

import json
import shutil
import subprocess
import sys
from hashlib import sha256

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import typer
from fastapi.testclient import TestClient
from tests.api.test_b02_publication import _publish, _source, _unavailable
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context import cli
from finance_context.api.app import create_app
from finance_context.app import pipeline
from finance_context.app.ids import job_id_for
from finance_context.jobqueue.queue import rq_job_id
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir
from finance_context.store.publication import diagnostics_current


def _text(addr, value):
    return C(addr, value, type="inlineStr")


def _book(path, cells):
    return build_xlsx(path, sheets=[SheetSpec("Dots", cells)]).read_bytes()


def _replace(path, data):
    temp = path.with_suffix(".new")
    temp.write_bytes(data)
    temp.replace(path)


@pytest.mark.parametrize("stream", [False, True])
def test_restored_documents_require_the_requested_job(tmp_path, stream):
    data = _source(tmp_path / "a.xlsx", stream)
    other = _source(tmp_path / "b.xlsx", not stream)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    _, peer, _, _ = _publish(tmp_path, other, stream=stream)
    label = "Copy" if stream else "Копия"
    documents = ("context.json", "context.md", "graph.json", "graph.md")
    plain = f"observations?q={label}"
    slices = ("catalog", "summary", plain, plain + "&precedent_depth=1")
    with api:
        cold = {name: api.get(url + name).content for name in documents + slices}
        tags = {name: api.get(url + name).headers["etag"] for name in slices}
        (dest / "meta/publication.json").unlink()
        (dest / "meta/meta.json").unlink()
        for name in documents:
            path = name.split(".")[0] + "/" + name
            shutil.copyfile(peer / path, dest / path)
        assert (book / "source/source.xlsx").read_bytes() == data
        for name in documents:
            assert api.get(url + name).status_code == 409
        for name in slices:
            for tag in ("*", tags[name]):
                _unavailable(api, url + name, {"If-None-Match": tag})
        assert api.get(url + "graph/trace?from=Budget!F11").status_code == 409
        _publish(tmp_path, data, stream=stream, generation=2)
        for name, body in cold.items():
            assert api.get(url + name).content == body
        assert api.get(url + "context.json").json()["meta"]["job_id"] == dest.name

        # A standalone four-document export, without pipeline receipts or IR.
        legacy = session_job_dir(tmp_path, dest.name, "legacy")
        for name in documents:
            path = legacy / name.split(".")[0] / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(cold[name])
        settings = api.app.state.ctx.settings.model_copy(update={"session_id": "legacy"})
        with TestClient(create_app(settings)) as old:
            for name in (*documents, "catalog", "summary"):
                assert old.get(url + name).content == cold[name]
            assert old.head(url + "catalog", headers={"If-None-Match": "*"}).status_code == 304
            for name in ("graph.md", "context.json", "graph.json"):
                rel = name.split(".")[0] + "/" + name
                shutil.copyfile(peer / rel, legacy / rel)
                assert old.get(url + name).status_code == 409
                (legacy / rel).write_bytes(cold[name])


def test_interrupted_build_and_two_concurrent_retries(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SESSION_ID", "local")
    file = tmp_path / "new.xlsx"
    job = job_id_for(sha256(_source(file, True)).hexdigest())
    meta = session_job_dir(tmp_path, job) / "meta/meta.json"
    args = ["build", str(file), "--data-dir", str(tmp_path)]
    crash = (
        "import os;from finance_context import cli;"
        "cli.execute_job=lambda *a,**kw:os._exit(81);cli.app()"
    )
    assert subprocess.run([sys.executable, "-c", crash, *args]).returncode == 81
    queued = json.loads(meta.read_bytes())
    assert (queued["generation"], queued["status"]) == (1, "queued")
    assert (queued["session"], queued["job_id"], queued["source_filename"]) == (
        "local", job, file.name,
    )
    execute = cli.execute_job

    def overlap(*args, **kwargs):
        # The second CLI is live in precisely the window where the first one died.
        before = meta.read_bytes()
        with pytest.raises(typer.BadParameter):
            cli.build(file, data_dir=tmp_path)
        assert meta.read_bytes() == before
        return execute(*args, **kwargs)

    monkeypatch.setattr(cli, "execute_job", overlap)
    cli.build(file, data_dir=tmp_path)
    assert capsys.readouterr().out.strip().endswith("succeeded")
    done = json.loads(meta.read_bytes())
    assert (done["generation"], done["status"]) == (2, "succeeded")
    cli.build(file, data_dir=tmp_path)
    assert capsys.readouterr().out.strip().endswith("reused")
    assert json.loads(meta.read_bytes()) == done


@pytest.mark.parametrize("with_counter", [False, True])
def test_first_cli_claim_survives_an_upgrade(tmp_path, monkeypatch, capsys, with_counter):
    monkeypatch.setenv("SESSION_ID", "local")
    file = tmp_path / "first.xlsx"
    digest = sha256(_source(file, True)).hexdigest()
    dest = session_job_dir(tmp_path, job_id_for(digest))
    record = dest / "meta/meta.json"
    record.parent.mkdir(parents=True)
    (dest / "owner.json").write_text(json.dumps({
        "content_sha256": digest, "source_filename": file.name,
    }))
    initial = {"stage": "queued", "status": "queued", "generation": 1, "rebuild_from": "compile"}
    if with_counter:
        initial["cli_generation"] = 1
    record.write_text(json.dumps(initial))
    for expected in ("succeeded", "reused"):
        cli.build(file, data_dir=tmp_path)
        assert capsys.readouterr().out.strip().endswith(expected)
        done = json.loads(record.read_bytes())
        assert (done["generation"], done["session"]) == (2, "local")


def test_cli_cannot_take_a_real_queued_job(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_ID", "local")
    path = tmp_path / "pending.xlsx"
    data = _source(path, False)
    settings = Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False)
    with TestClient(create_app(settings)) as api:
        job = api.post("/v1/context-jobs", files={"file": (path.name, data)}).json()["job_id"]
        meta = session_job_dir(tmp_path, job) / "meta/meta.json"
        before = meta.read_bytes()
        assert api.app.state.ctx.queue.status(rq_job_id("local", job)) == "queued"
        with pytest.raises(typer.BadParameter):
            cli.build(path, data_dir=tmp_path)
        assert meta.read_bytes() == before


@pytest.mark.parametrize("stream", [False, True])
def test_whole_axis_presence_is_bound_before_conditional_read(tmp_path, stream):
    label = "Итого" if stream else "Result"

    def source(col):
        return _book(tmp_path / f"{col}.xlsx", [
            C(col + "3", "-19"), C(col + "9", "76"),
            _text("I4", "Year"), C("J4", "2028"), C("K4", "2029"),
            _text("I5", label), C("J5", "57", "SUM(E:E)"), C("K5", "9"),
        ])

    data = source("E")
    api, _, book, url = _publish(tmp_path, data, stream=stream, trace_range_members=1)
    _, _, peer, _ = _publish(tmp_path, source("D"), stream=stream)
    name = "raw/cell_presence.parquet"
    raw = book / name
    trace = url + "graph/trace"
    params = {"from": "Dots!J5", "range_members": 1}
    plain = url + f"observations?q={label}"
    deep = plain + "&precedent_depth=1"
    with api:
        cold = api.get(trace, params=params).json()
        assert [(n["addr"], n["cached_value"]) for n in cold["nodes"]] == [
            ("J5", "57"), ("E3", "-19"),
        ]
        assert cold["edges"][0]["members_total"] == 2
        before = api.get(deep)
        assert before.json()["observations"][0]["formula"]["precedents"][0]["cell"] == "E3"
        tag = {"If-None-Match": before.headers["etag"]}
        shallow = {"If-None-Match": api.get(plain).headers["etag"]}
        _replace(raw, (peer / name).read_bytes())
        for _ in range(2):
            for path in (trace, trace + ".md"):
                assert api.get(path, params=params).status_code == 409
            _unavailable(api, deep, tag)
            assert api.get(plain, headers=shallow).status_code == 304
        _publish(tmp_path, data, generation=2, stream=stream)
        assert api.get(trace, params=params).json() == cold
        after = api.get(deep, headers=tag)
        assert after.status_code == 200 and after.content == before.content
        assert api.head(deep, headers={"If-None-Match": after.headers["etag"]}).status_code == 304


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("first,last", [
    ((2, 64), (2000, 64)), ((2000, 64), (2, 64)),
    ((2000, 64), (2000, 2)), ((2000, 2), (2000, 64)),
    ((2, 2), (2000, 2)), ((2000, 2), (2, 2)),
])
def test_old_edges_of_same_workbook(tmp_path, stream, first, last):
    data = _book(tmp_path / "bounds.xlsx", [
        *(C(f"B{i+11}", str(i)) for i in range(1, 9)),
        _text("I6", "Year"), C("J6", "2027"), C("K6", "2028"),
        _text("I7", "Result"), C("J7", "36", "SUM(B12:B19)"), C("K7", "36"),
    ])

    def publish(session, params, generation):
        cap, threshold = params
        return _publish(
            tmp_path, data, session, stream=stream, generation=generation,
            threshold=threshold, range_expand_cap=cap, trace_range_members=1,
        )

    _, dest, book, url = publish("alpha", first, 1)
    edges = dest / "graph/edges.parquet"
    prior = edges.read_bytes()
    raw = book / "ir/cell_edges.parquet"
    prior_raw = raw.read_bytes()
    other, peer, _, _ = publish("beta", first, 1)
    api, _, _, _ = publish("alpha", last, 2)
    trace = url + "graph/trace?from=Dots!J7&range_members=1"
    plain = url + "observations?q=Result"
    deep = plain + "&precedent_depth=1"
    shown = 1 if last[1] == 2 else min(8, last[0])
    expected = [f"B{i+12}" for i in range(shown)]
    with api, other:
        assert other.get(trace).status_code == 409
        publish("beta", last, 2)
        current = edges.read_bytes()
        cold = api.get(deep)
        sources = cold.json()["observations"][0]["formula"]["precedents"]
        assert [n["cell"] for n in sources] == expected
        match = {"If-None-Match": cold.headers["etag"]}

        def check(client):
            doc = client.get(trace).json()
            assert doc["nodes"][0]["cached_value"] == "36"
            assert [n["addr"] for n in doc["nodes"][1:]] == expected
            if last[1] == 2:
                assert doc["edges"][0]["members_total"] == 8

        check(api)
        check(other)
        for _ in range(2):
            _replace(edges, prior)
            assert api.get(trace).status_code == 409
            _unavailable(api, deep, match)
            assert api.get(plain).status_code == 200
            check(other)
            _replace(edges, current)
            check(api)
        assert api.get(deep, headers=match).content == cold.content
        edges.unlink()
        check(api)
        _replace(raw, prior_raw)
        assert api.get(trace).status_code == 409
        _unavailable(api, deep, {"If-None-Match": "*"})
        publish("alpha", last, 3)
        check(api)
        assert (peer / "graph/edges.parquet").is_file()


def test_compilation_diagnostic_states(tmp_path):
    ir = tmp_path / "ir"
    ir.mkdir()
    stamp = ir / "compile.json"
    stops = ir / "formula_stops.jsonl"
    data = b'{"sheet":"Data","addr":"D3","reason":"address"}\n'
    stamp.write_text('{"schema_id":"legacy"}')
    assert diagnostics_current(tmp_path)
    stamp.write_text('{"stops_sha256":null}')
    assert diagnostics_current(tmp_path)
    stops.write_bytes(b"")
    assert not diagnostics_current(tmp_path)
    stops.write_bytes(data)
    assert not diagnostics_current(tmp_path)
    stamp.write_text(json.dumps({"stops_sha256": sha256(data).hexdigest()}))
    assert diagnostics_current(tmp_path)
    stops.write_bytes(data.replace(b"D3", b"D2"))
    assert not diagnostics_current(tmp_path)
    stops.unlink()
    assert not diagnostics_current(tmp_path)
    stamp.write_text('{"stops_sha256":""}')
    assert not diagnostics_current(tmp_path)


@pytest.mark.parametrize("stream", [False, True])
def test_explicit_no_stops_on_ordinary_book(tmp_path, monkeypatch, stream):
    cells = [
        _text("A1", "Item"), C("B1", "2025"), C("C1", "2026"), C("D1", "2027"),
        _text("A2", "Volume"), C("B2", "1"), C("C2", "2"), C("D2", "3"), C("D3", "4", "D2+1"),
    ]
    data = build_xlsx(tmp_path / "volume.xlsx", sheets=[SheetSpec("Data", cells)]).read_bytes()
    original = pipeline.compile_workbook

    def no_stops(book, **kwargs):
        result = original(book, **kwargs)
        stamp = book / "ir/compile.json"
        fields = json.loads(stamp.read_bytes())
        fields["stops_sha256"] = None
        (book / "ir/formula_stops.jsonl").unlink(missing_ok=True)
        stamp.write_text(json.dumps(fields))
        return result

    monkeypatch.setattr(pipeline, "compile_workbook", no_stops)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    sidecar = book / "ir/formula_stops.jsonl"
    trace = url + "graph/trace?from=Data!D3"
    plain = url + "observations?q=Volume"
    deep = plain + "&precedent_depth=1"
    files = {"file": ("volume.xlsx", data)}
    with api:
        cold = api.get(trace).json()
        assert [(n["addr"], n["cached_value"]) for n in cold["nodes"]] == [
            ("D3", "4"), ("D2", "3"),
        ]
        tag = {"If-None-Match": api.get(deep).headers["etag"]}
        assert api.head(deep, headers=tag).status_code == 304
        assert api.post("/v1/context-jobs", files=files).json()["status"] == "succeeded"
        sidecar.write_bytes(b'{"sheet":"Data","addr":"D3","reason":"address"}\n')
        _unavailable(api, deep, tag)
        assert api.get(trace).status_code == 409
        assert api.get(url + "graph/trace.md?from=Data!D3").status_code == 409
        assert api.get(plain).status_code == 200
        sidecar.unlink()
        assert api.get(deep, headers=tag).status_code == 304
        sidecar.touch()
        _unavailable(api, deep, {"If-None-Match": "*"})
        assert api.post("/v1/context-jobs", files=files).json()["status"] == "queued"
        _publish(tmp_path, data, stream=stream, generation=2)
        assert json.loads((dest / "meta/meta.json").read_bytes())["generation"] == 2
        assert not sidecar.exists()
        assert api.get(trace).json() == cold
        assert api.get(deep, headers=tag).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_stopped_formula_in_mixed_trace_and_lost_diagnostic(tmp_path, stream, monkeypatch, capsys):
    """Exercise the B03 disk contract even with a compiler that parses this IF."""
    path = tmp_path / "test.xlsx"
    cells = [
        _text("B10", "Year"), C("D10", "2027"), C("E10", "2028"), C("C6", "12"), C("C18", "8"),
    ]
    for row, label, value, formula in (
        (11, "Control", "7", "1+6"),
        (15, "Failure", "12", "IF(1,C6" + "+0" * 820 + ",0)"),
        (16, "Copy", "12", "D15"),
        (17, "Mixed", "13", "D16+C18-7"),
    ):
        cells.extend([_text(f"B{row}", label), C(f"D{row}", value, formula), C(f"E{row}", value)])
    data = _book(path, cells)
    original = pipeline.compile_workbook
    diagnostic = b'{"sheet":"Dots","addr":"D15","reason":"ast_depth"}\n'

    def with_stop(book, **kwargs):
        result = original(book, **kwargs)
        ir = book / "ir"
        for name in ("cells", "cell_edges"):
            part = ir / f"{name}.parquet"
            table = pq.read_table(part)
            rows = table.to_pylist()
            if name == "cells":
                for row in rows:
                    if row["addr"] == "D15":
                        row.update(unparsed=True, ast_json=None)
            else:
                rows = [r for r in rows if r["source"] != "Dots!D15"]
            pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), part)
        if isinstance(result.cell_edges, list):
            result.cell_edges[:] = [e for e in result.cell_edges if e.source != "Dots!D15"]
        (ir / "formula_stops.jsonl").write_bytes(diagnostic)
        stamp = ir / "compile.json"
        fields = json.loads(stamp.read_bytes())
        fields["stops_sha256"] = sha256(diagnostic).hexdigest()
        stamp.write_text(json.dumps(fields))
        return result

    monkeypatch.setattr(pipeline, "compile_workbook", with_stop)
    monkeypatch.setenv("SESSION_ID", "alpha")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    trace = url + "graph/trace"
    control = url + "observations?q=Control&precedent_depth=3"
    sidecar = book / "ir/formula_stops.jsonl"
    with api:
        for addr, label, value in (
            ("D15", "Failure", "12"), ("D16", "Copy", "12"), ("D17", "Mixed", "13"),
        ):
            params = {"from": "Dots!" + addr}
            doc = api.get(trace, params=params).json()
            assert doc["stopped"] == "unparsed"
            assert doc["nodes"][0]["cached_value"] == value
            if addr == "D17":
                assert {n["addr"] for n in doc["nodes"]} == {"D17", "D16", "D15", "C18"}
            assert "Stopped: `unparsed`" in api.get(trace + ".md", params=params).text
            plain = url + "observations?q=" + label
            assert api.get(plain).json()["observations"][0]["value"] == value
            for headers in ({"If-None-Match": "*"}, {}):
                _unavailable(api, plain + "&precedent_depth=3", headers)
        assert api.get(plain + "&precedent_depth=1").status_code == 200
        clean = api.get(trace, params={"from": "Dots!D11"}).json()
        assert clean["stopped"] == "leaf" and clean["nodes"][0]["cached_value"] == "7"
        # Both Control and Copy match. Only Copy visits the stopped formula.
        mixed = url + "observations?q=o"
        selected = api.get(mixed).json()["observations"]
        assert {"D11", "D16"} <= {item["source"]["cell"] for item in selected}
        for headers in ({"If-None-Match": "*"}, {}):
            _unavailable(api, mixed + "&precedent_depth=3", headers)
        tag = {"If-None-Match": api.get(control).headers["etag"]}
        assert api.get(control, headers=tag).status_code == 304
        files = {"file": (path.name, data)}
        assert api.post("/v1/context-jobs", files=files).json()["status"] == "succeeded"
        sidecar.write_bytes(diagnostic.replace(b"D15", b"D11"))
        _unavailable(api, control, tag)
        sidecar.write_bytes(diagnostic)
        assert api.head(control, headers=tag).status_code == 304
        sidecar.unlink()
        _unavailable(api, control, tag)
        assert api.get(plain).status_code == 200
        for suffix in ("", ".md"):
            assert api.get(trace + suffix, params=params).status_code == 409
        if stream:
            status = api.post("/v1/context-jobs", files=files).json()
            assert status["status"] == "queued"
            _publish(tmp_path, data, stream=stream, generation=2)
        else:
            cli.build(path, data_dir=tmp_path)
            assert capsys.readouterr().out.strip().endswith("succeeded")
        assert json.loads((dest / "meta/meta.json").read_bytes())["generation"] == 2
        assert sidecar.read_bytes() == diagnostic
        assert api.get(trace, params=params).json()["stopped"] == "unparsed"
        assert api.get(control, headers=tag).status_code == 200
