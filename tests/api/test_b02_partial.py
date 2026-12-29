"""Cross-checks at HTTP boundaries after partial restores, including real RQ jobs."""

import json
import time
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _app, _job_dir, _wait_for_terminal
from tests.api.test_b02_formulas import _model
from tests.api.test_b02_publication import _publish, _source, _unavailable
from tests.api.test_b02_recovery import _replace
from tests.api.test_b02_restore import _rewrite

from finance_context.api.app import create_app
from finance_context.app.ids import job_id_for
from finance_context.app.pipeline import Pipeline
from finance_context.jobqueue.queue import INFLIGHT_STATUSES, rq_job_id
from finance_context.jobqueue.spawn import run_lock_busy
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir
from finance_context.store.publication import PUBLICATION


@pytest.mark.parametrize("stream", [False, True])
def test_session_and_operation_own_the_name_and_generation(tmp_path, stream, monkeypatch):
    for key in ("PARSE_STREAMING", "GRAPH_STREAM", "JSON_STREAM"):
        monkeypatch.setenv(key, str(stream))
    data = _source(tmp_path / "model.xlsx", stream)
    digest = sha256(data).hexdigest()
    job = job_id_for(digest)
    root = "/v1/context-jobs"
    path = root + "/" + job
    dest = _job_dir(tmp_path, job)
    meta = dest / "meta/meta.json"
    owner = dest / "owner.json"
    original, foreign = "Смета.xlsx", "Forecast.xlsx"

    # Same session name on another publisher, then a different session.
    def peer(session):
        base = tmp_path / session
        settings = Settings(
            data_dir=base, session_id=session, parse_streaming=stream,
            graph_stream=stream, json_stream=stream, embedded_worker=False,
        )
        book = shared_book_dir(base, job)
        other = session_job_dir(base, job, session)
        (book / "source").mkdir(parents=True)
        (book / "source/source.xlsx").write_bytes(data)
        Pipeline(settings).run(
            other, job_id=job, shared_dir=book, generation=7,
            source_filename=foreign, content_sha256=digest,
        )
        with TestClient(create_app(settings)) as alt:
            assert alt.get(root).json()[0]["source_filename"] == foreign
            assert '"generation":7' in alt.get(path + "/events").text
        return (other / "meta/meta.json").read_bytes()

    def verify(name, generation):
        assert api.get(root).json()[0]["source_filename"] == name
        assert api.get(path).json()["status"] == "succeeded"
        assert f'"generation":{generation},' in api.get(path + "/events").text
        doc = api.get(path + "/context.json").json()
        assert doc["meta"]["source_filename"] == name
        assert json.loads(meta.read_bytes())["generation"] == generation
        return api.head(path + "/catalog").headers["FCB-Publication"]

    def post(name, generation, force=False):
        response = api.post(
            root, params={"rebuild": force}, files={"file": (name, data)},
        )
        assert response.status_code == 202
        assert _wait_for_terminal(api, job)["status"] == "succeeded"
        for _ in range(200):
            if not run_lock_busy(dest) and (
                api.app.state.ctx.queue.status(rq_job_id("local", job)) not in INFLIGHT_STATUSES
            ):
                break
            time.sleep(0.05)
        else:
            pytest.fail("worker still active")
        return verify(name, generation)

    with _app(tmp_path) as api:
        first = post(original, 1)
        assert post(original, 1) == first
        for generation, session in enumerate(("local", "beta"), 2):
            _replace(meta, peer(session))
            _replace(owner, json.dumps({
                "content_sha256": digest, "source_filename": foreign,
            }).encode())
            assert api.get(root).json() == []
            assert api.get(path).status_code == api.get(path + "/events").status_code == 404
            assert foreign not in api.get(path + "/context.json").text
            assert foreign not in api.get(path + "/summary").text
            name = f"План-{generation}.xlsx"
            current = post(name, generation, force=generation == 3)
            assert json.loads(owner.read_bytes())["source_filename"] == name
            assert first != current == post(name, generation)
            first = current

        # An old export can have the same book digest and no random release.
        # Losing the commit must not adopt its name or generation on POST.
        export = tmp_path / "export"
        (export / "source").mkdir(parents=True)
        (export / "source/source.xlsx").write_bytes(data)
        Pipeline(api.app.state.ctx.settings).run(
            export, job_id=job, generation=7, source_filename=foreign, content_sha256=digest,
        )
        for generation, force in ((4, False), (5, True)):
            _replace(meta, (export / "meta/meta.json").read_bytes())
            (dest / PUBLICATION).unlink()
            assert api.get(root).json() == []
            assert api.get(path + "/events").status_code == 404
            assert api.get(path + "/context.md").status_code == 409
            name = f"Repaired-{generation}.xlsx"
            current = post(name, generation, force=force)
            assert first != current == post(name, generation)
            first = current


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_direct_reference_after_independent_restores(tmp_path, stream, fallback):
    sheet = "Итог" if fallback else "Plan"
    prefix = "'Итог'!" if fallback else ""
    original = prefix + ("$M$18" if stream else "M18")
    updated = prefix + "M19"
    data = _model(tmp_path / "links.xlsx", original, "44", None if stream else "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    cells = book / "ir/cells.parquet"
    edges = dest / "graph/edges.parquet"
    if fallback:
        edges.unlink()
        edges = book / "ir/cell_edges.parquet"
    saved_cells, saved_edges = cells.read_bytes(), edges.read_bytes()
    query = url + "observations?q=Result&precedent_depth=1"
    trace = url + "graph/trace?from="
    origin = "Plan!M20"

    def check(text, address):
        target = f"{sheet}!{address}"
        doc = api.get(trace + origin).json()
        assert doc["nodes"][0]["formula"] == text
        assert doc["nodes"][1]["node_id"] == doc["edges"][0]["target"] == target
        for addr in ("M18", "M19"):
            rev = api.get(trace + sheet + "!" + addr + "&direction=dependents").json()
            assert any(n["node_id"] == origin for n in rev["nodes"]) == (addr == address)
        response = api.get(query)
        item = response.json()["observations"][0]["formula"]
        assert item["text"] == text
        assert [ref["cell"] for ref in item["precedents"]] == [address]
        headers = {"If-None-Match": response.headers["etag"]}
        for method in (api.head, api.get):
            assert method(query, headers=headers).status_code == 304

    def move_cells():
        _rewrite(cells, lambda rows: [
            dict(r, formula_raw=updated) if r["addr"] == "M20" else r for r in rows
        ])

    def move_edges():
        _rewrite(edges, lambda rows: [
            dict(r, target=sheet + "!M19") if r["source"] == origin else r for r in rows
        ])

    with api:
        check(original, "M18")
        move_cells()
        check(updated, "M19")
        move_edges()
        check(updated, "M19")
        _replace(cells, saved_cells)
        check(original, "M18")
        _replace(edges, saved_edges)
        move_edges()
        check(original, "M18")
        move_cells()
        _replace(edges, saved_edges)
        check(updated, "M19")


@pytest.mark.parametrize("stream", [False, True])
def test_missing_graph_cannot_clear_a_formula_conflict(tmp_path, stream):
    data = _model(tmp_path / "ranges.xlsx", "SUM(M18:M18)", "44", "44")
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    cells = book / "ir/cells.parquet"
    graph = dest / "graph/graph.json"
    original = cells.read_bytes()
    query = url + "observations?q=Result"
    with api:
        reports = {p: api.get(url + p).content for p in ("context.json", "context.md")}
        tag = api.get(query).headers["etag"]
        pin = api.head(url + "catalog").headers["FCB-Publication"]
        _rewrite(cells, lambda rows: [
            dict(r, formula_raw="SUM(M19:M19)") if r["addr"] == "M20" else r for r in rows
        ])
        for absent in (False, True, False):
            if absent:
                graph.rename(tmp_path / "saved")
            for name in reports:
                assert api.get(url + name).status_code == 409
            for condition in (tag, "*"):
                _unavailable(api, query, {"If-None-Match": condition})
            assert api.head(url + "catalog", headers={"FCB-Publication": pin}).status_code == 409
            assert api.get(url + "catalog?q=Neighbor").json()["total"] == 1
            if absent:
                (tmp_path / "saved").rename(graph)
            else:
                assert api.get(url + "observations?q=Neighbor").status_code == 200
        _replace(cells, original)
        for name, body in reports.items():
            assert api.get(url + name).content == body
        assert api.get(query).json()["observations"][0]["formula"]["text"] == "SUM(M18:M18)"
        assert (dest / PUBLICATION).is_file()


@pytest.mark.parametrize("stream", [False, True])
def test_repeated_reference_cannot_gain_a_different_target(tmp_path, stream):
    data = _model(tmp_path / "repeat.xlsx", "M18+M18", "44", None)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    path = dest / "graph/edges.parquet"
    with api:
        query = url + "observations?q=Result&precedent_depth=1"
        expected = api.get(query).json()
        for table in (path, book / "ir/cell_edges.parquet"):
            if table != path:
                path.unlink()
            cold = api.get(query)
            _rewrite(table, lambda rows: [
                dict(r, target="Plan!M19") if r["source"] == "Plan!M20" else r for r in rows
            ])
            response = api.get(query, headers={"If-None-Match": cold.headers["etag"]})
            assert response.status_code == 200 and response.json() == expected
            trace = api.get(url + "graph/trace?from=Plan!M20").json()
            assert {e["target"] for e in trace["edges"]} == {"Plan!M18"}
            assert {n["node_id"] for n in trace["nodes"]} == {"Plan!M20", "Plan!M18"}
