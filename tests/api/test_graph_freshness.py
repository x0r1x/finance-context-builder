"""A graph must match this session's effective compile policy, even after a restart."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _upload
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app import pipeline
from finance_context.app.ids import job_id_for, sha256_bytes
from finance_context.app.pipeline import Pipeline
from finance_context.formulas import stage
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet
from finance_context.store.paths import session_job_dir, shared_book_dir

_MEMBERS = ["C3", "D3", "E3", "C4", "D4", "E4"]


@pytest.fixture
def ranges(tmp_path: Path) -> tuple[Path, str, Path]:
    cells = [
        CellSpec("A2", "Item", type="inlineStr"),
        CellSpec("A3", "Base", type="inlineStr"),
        CellSpec("A4", "Extra", type="inlineStr"),
        CellSpec("A5", "Total", type="inlineStr"),
        CellSpec("C5", "71", formula="SUM(C3:E4)"),
        CellSpec("D5", "23", formula="D3"),
    ]
    for col, year in zip("CDE", range(2023, 2026), strict=True):
        cells.append(CellSpec(f"{col}2", str(year)))
    for addr, value in zip(_MEMBERS, (11, 23, 14, 5, 8, 10), strict=True):
        cells.append(CellSpec(addr, str(value)))
    source = build_xlsx(tmp_path / "sum.xlsx", sheets=[SheetSpec("Budget", cells)])
    job = job_id_for(sha256_bytes(source.read_bytes()))
    book = shared_book_dir(tmp_path, job)
    (book / "source").mkdir(parents=True)
    (book / "source" / "source.xlsx").write_bytes(source.read_bytes())
    return source, job, book


def _run(ranges, settings, *, generation=1, progress=None):
    source, job, book = ranges
    dest = session_job_dir(settings.data_dir, job, settings.session_id)
    Pipeline(settings).run(
        dest,
        shared_dir=book,
        job_id=job,
        source_filename=source.name,
        generation=generation,
        progress=progress,
    )
    return dest


def _check_edges(book, dest, expected):
    for path in (book / "ir/cell_edges.parquet", dest / "graph/edges.parquet"):
        rows = read_parquet(path)
        assert [r["target"] for r in rows if r["source"] == "Budget!C5"] == [
            f"Budget!{addr}" for addr in expected
        ]
        assert [r["target"] for r in rows if r["source"] == "Budget!D5"] == ["Budget!D3"]


@pytest.mark.parametrize(
    "previous",
    [
        # Both stamps matched before whole-formula checks and before XLSX signatures.
        "174c9d86ad534805b6ebb260264add97a5d98afe8768e7a9d8dc0deea801f287",
        "36e24300fce9275d48328e5875a5a8dfc9ebf52617e6860b7d292eb30294000b",
    ],
)
def test_previous_omission_schema_replaces_finished_graph(tmp_path, ranges, previous):
    _, _, book = ranges
    settings = Settings(data_dir=tmp_path, _env_file=None)
    dest = _run(ranges, settings)
    stamps = (book / "ir/compile.json", dest / "graph/inputs.json")
    for path in stamps:
        stamp = json.loads(path.read_bytes())
        stamp["schema_id"] = previous
        path.write_text(json.dumps(stamp), encoding="utf-8")
    assert not stage.ir_is_current(book, settings)
    _run(ranges, settings, generation=2)
    for path in stamps:
        assert json.loads(path.read_bytes())["schema_id"] == stage.compile_schema_id(settings)
    _check_edges(book, dest, _MEMBERS)


@pytest.mark.parametrize("first,last", [(2, 64), (64, 2)])
def test_changed_cap_replaces_finished_snapshot(tmp_path, ranges, first, last):
    source, job, book = ranges
    settings = Settings(
        data_dir=tmp_path, range_expand_cap=first, embedded_worker=False, _env_file=None
    )
    dest = _run(ranges, settings)
    _check_edges(book, dest, _MEMBERS[:first])
    url = f"/v1/context-jobs/{job}/"
    with TestClient(create_app(settings)) as client:
        old = client.get(url + "summary").headers["etag"]
    changed = settings.model_copy(update={"range_expand_cap": last})
    with TestClient(create_app(changed)) as client:
        # No worker is running. The new POST must enqueue instead of serving the old graph.
        assert _upload(client, source).json()["status"] == "queued"
        headers = {"If-None-Match": old}
        for method in (client.get, client.head):
            assert method(url + "summary", headers=headers).status_code == 409
        _run(ranges, changed, generation=2)
        _check_edges(book, dest, _MEMBERS[:last])
        summary = client.get(url + "summary", headers=headers)
        assert summary.status_code == 200 and summary.headers["etag"] != old
        assert summary.json()["edges"] == len(_MEMBERS[:last]) + 1
        assert summary.json()["truncated"]["count"] == int(last == 2)
        trace = client.get(url + "graph/trace", params={"from": "Budget!C5"}).json()
        assert [n["addr"] for n in trace["nodes"] if n["depth"]] == _MEMBERS[:last]
        assert client.head(url + "summary", headers=headers).status_code == 200
        _run(ranges, changed, generation=2)
        for method in (client.get, client.head):
            cached = method(url + "summary", headers={"If-None-Match": summary.headers["etag"]})
            assert cached.status_code == 304 and not cached.content


@pytest.mark.parametrize("first,last", [(64, 2), (2, 64), (64, 64)])
def test_resume_after_another_session_recompiled_ir(tmp_path, ranges, first, last):
    class Stop:
        def progress(self, stage):
            if stage == "build":
                raise RuntimeError("after graph")

    _, job, book = ranges
    seed = Settings(
        data_dir=tmp_path, session_id="seed", range_node_min_cells=first, _env_file=None
    )
    _run(ranges, seed)
    alpha = seed.model_copy(update={"session_id": "alpha"})
    with pytest.raises(RuntimeError, match="after graph"):
        _run(ranges, alpha, progress=Stop())
    dest = session_job_dir(tmp_path, job, "alpha")
    graph = dest / "graph/edges.parquet"
    before = graph.stat().st_mtime_ns
    changed = alpha.model_copy(update={"range_node_min_cells": last})
    beta = _run(ranges, changed.model_copy(update={"session_id": "beta"}))
    expected = ["C3:E4"] if last == 2 else _MEMBERS
    _check_edges(book, beta, expected)
    _run(ranges, changed, generation=2)
    _check_edges(book, dest, expected)
    assert (before == graph.stat().st_mtime_ns) == (first == last)
    # A direct pipeline repeat must also check settings before returning a completed context.
    _run(ranges, alpha, generation=3)
    _check_edges(book, dest, ["C3:E4"] if first == 2 else _MEMBERS)


def test_crash_before_graph_stamp_does_not_certify_old_files(tmp_path, ranges, monkeypatch):
    _, job, book = ranges
    settings = Settings(data_dir=tmp_path, range_expand_cap=2, _env_file=None)
    dest = _run(ranges, settings)
    changed = settings.model_copy(update={"range_expand_cap": 64})

    def stop(*args):
        raise RuntimeError("before stamp")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "commit_graph_inputs", stop)
        with pytest.raises(RuntimeError, match="before stamp"):
            _run(ranges, changed, generation=2)
    assert not (dest / "graph/inputs.json").exists()
    assert not (dest / "context/context.json").exists()
    (dest / "graph/graph.json").write_text("partial", encoding="utf-8")
    _run(ranges, changed, generation=3)
    _check_edges(book, dest, _MEMBERS)
    inputs = json.loads((dest / "graph/inputs.json").read_bytes())
    assert inputs["job_id"] == job
    assert inputs["schema_id"] == json.loads((book / "ir/compile.json").read_bytes())["schema_id"]


def test_crash_before_ir_stamp_cannot_reuse_partial_replacement(tmp_path, ranges, monkeypatch):
    _, _, book = ranges
    settings = Settings(data_dir=tmp_path, range_expand_cap=2, _env_file=None)
    dest = _run(ranges, settings)

    def stop(*args, **kwargs):
        raise RuntimeError("before compile stamp")

    with monkeypatch.context() as patch:
        patch.setattr(stage, "write_json", stop)
        with pytest.raises(RuntimeError, match="before compile stamp"):
            _run(ranges, settings.model_copy(update={"range_expand_cap": 64}), generation=2)
    assert not stage.ir_is_current(book, settings)
    assert not stage.ir_is_current(book, settings.model_copy(update={"range_expand_cap": 64}))
    # Reverting to the old policy must not bless the replacement parquet.
    _run(ranges, settings, generation=3)
    _check_edges(book, dest, _MEMBERS[:2])


def test_legacy_fallback_refuses_uncommitted_shared_replacement(tmp_path, ranges, monkeypatch):
    _, job, book = ranges
    alpha = Settings(
        data_dir=tmp_path,
        session_id="alpha",
        range_expand_cap=64,
        embedded_worker=False,
        _env_file=None,
    )
    beta = alpha.model_copy(update={"session_id": "beta", "range_expand_cap": 2})
    dest = _run(ranges, alpha)
    (dest / "graph/inputs.json").unlink()
    stamp = book / "ir/compile.json"
    legacy = json.loads(stamp.read_bytes())
    del legacy["graph_inputs_required"]
    stamp.write_text(json.dumps(legacy), encoding="utf-8")
    edges = dest / "graph/edges.parquet"
    parked = edges.rename(tmp_path / "alpha.parquet")
    url = f"/v1/context-jobs/{job}/"
    params = {"q": "Total", "period_id": "2023", "precedent_depth": 1}

    def stop(*args, **kwargs):
        raise RuntimeError("before compile stamp")

    with TestClient(create_app(alpha)) as client:
        before = client.get(url + "observations", params=params)
        assert len(before.json()["observations"][0]["formula"]["precedents"]) == 6
        with monkeypatch.context() as patch:
            patch.setattr(stage, "write_json", stop)
            with pytest.raises(RuntimeError, match="before compile stamp"):
                _run(ranges, beta)
        rows = read_parquet(book / "ir/cell_edges.parquet")
        assert len([r for r in rows if r["source"] == "Budget!C5"]) == 2
        for retry in (False, True):
            if retry:
                _run(ranges, beta, generation=2)
            assert client.get(url + "graph/trace", params={"from": "Budget!C5"}).status_code == 409
            for method in (client.get, client.head):
                headers = {"If-None-Match": before.headers["etag"]}
                response = method(url + "observations", params=params, headers=headers)
                assert response.status_code == 409 and "etag" not in response.headers
        parked.replace(edges)
        assert client.get(url + "observations", params=params).json() == before.json()


@pytest.mark.parametrize("first,last", [(2, 64), (64, 2)])
def test_fallback_cannot_cross_session_range_policy(tmp_path, ranges, first, last):
    _, job, _ = ranges
    alpha = Settings(
        data_dir=tmp_path,
        session_id="alpha",
        range_expand_cap=first,
        embedded_worker=False,
        _env_file=None,
    )
    dest = _run(ranges, alpha)
    edges = dest / "graph/edges.parquet"
    url = f"/v1/context-jobs/{job}/"
    params = {"q": "Total", "period_id": "2023", "precedent_depth": 1}
    trace = {"from": "Budget!C5", "depth": 1, "range_members": 0}
    with TestClient(create_app(alpha)) as client:

        def check_sources():
            response = client.get(url + "observations", params=params)
            item = response.json()["observations"][0]
            assert [r["cell"] for r in item["formula"]["precedents"]] == _MEMBERS[:first]
            nodes = client.get(url + "graph/trace", params=trace).json()["nodes"]
            assert [n["addr"] for n in nodes if n["depth"]] == _MEMBERS[:first]
            return {"If-None-Match": response.headers["etag"]}

        local = check_sources()
        parked = edges.rename(tmp_path / "parked.parquet")
        matching = check_sources()
        assert matching != local
        for method in (client.get, client.head):
            cached = method(url + "observations", params=params, headers=matching)
            assert cached.status_code == 304 and not cached.content
        parked.replace(edges)
        _run(ranges, alpha.model_copy(update={"session_id": "beta", "range_expand_cap": last}))
        check_sources()
        edges.rename(parked)
        assert client.get(url + "graph/trace", params=trace).status_code == 409
        assert client.get(url + "observations", params={"q": "Total"}).status_code == 200
        for method in (client.get, client.head):
            for headers in (matching, {"If-None-Match": "*"}):
                response = method(url + "observations", params=params, headers=headers)
                assert response.status_code == 409 and "etag" not in response.headers
        parked.replace(edges)
        check_sources()


def test_shared_edge_fallback_distinguishes_legacy_from_incomplete_stamps(tmp_path, ranges):
    _, job, book = ranges
    settings = Settings(data_dir=tmp_path, embedded_worker=False, _env_file=None)
    dest = _run(ranges, settings)
    (dest / "graph/edges.parquet").unlink()
    graph_stamp = dest / "graph/inputs.json"
    ir_stamp = book / "ir/compile.json"
    original = json.loads(ir_stamp.read_bytes())
    url = f"/v1/context-jobs/{job}/graph/trace"
    with TestClient(create_app(settings)) as client:

        def status():
            return client.get(url, params={"from": "Budget!C5"}).status_code

        ir_stamp.unlink()
        assert status() == 409
        ir_stamp.write_text(json.dumps(original), encoding="utf-8")
        assert status() == 200
        graph_stamp.write_text("partial", encoding="utf-8")
        assert status() == 409
        graph_stamp.unlink()
        assert status() == 409
        del original["graph_inputs_required"]
        ir_stamp.write_text(json.dumps(original), encoding="utf-8")
        assert status() == 200
        ir_stamp.unlink()
        assert status() == 200


@pytest.mark.parametrize("streaming", [False, True])
def test_missing_if_branch_keeps_structural_refs_but_only_proven_units(tmp_path, streaming):
    cells = [
        CellSpec("A2", "Показатель", type="inlineStr"),
        CellSpec("B2", "Ед. изм.", type="inlineStr"),
        CellSpec("A3", "Взносы", type="inlineStr"),
        CellSpec("B3", "тыс. руб.", type="inlineStr"),
        CellSpec("A4", "Выбор тарифа", type="inlineStr"),
        CellSpec("A5", "Компенсация", type="inlineStr"),
        CellSpec("C5", "11", formula="IF(C4=D4,C3,)"),
        CellSpec("D5", "11", formula="IF(C4=E4,C3,)"),
        CellSpec("E5", "11", formula="IF(C4=F4,C3,)"),
        CellSpec("F5", "99", formula="IF(C4=D4,C3,)"),
        # Matching caches do not prove a copy through a conversion.
        CellSpec("G5", "11", formula="IFERROR(VALUE(FIXED(C3)),)", shared_si=0, shared_ref="G5:H5"),
        CellSpec("H5", "12", shared_si=0),
        CellSpec("I5", "13", formula="IFERROR(VALUE(FIXED(E3,2,0,1)),)"),
    ]
    for i, (col, choice) in enumerate(zip("CDEF", ["План", "ПЛАН", "Факт", "?"], strict=True)):
        cells.extend(
            [
                CellSpec(col + "2", str(2023 + i)),
                CellSpec(col + "3", str(11 + i)),
                CellSpec(col + "4", choice, type="inlineStr"),
            ]
        )
    cells.extend([CellSpec("G2", "2027"), CellSpec("H2", "2028"), CellSpec("I2", "2029")])
    source = build_xlsx(tmp_path / "if.xlsx", sheets=[SheetSpec("Смета", cells)])
    job = job_id_for(sha256_bytes(source.read_bytes()))
    book = shared_book_dir(tmp_path, job)
    (book / "source").mkdir(parents=True)
    (book / "source" / "source.xlsx").write_bytes(source.read_bytes())
    settings = Settings(
        data_dir=tmp_path,
        embedded_worker=False,
        parse_streaming=streaming,
        graph_stream=streaming,
        json_stream=streaming,
        _env_file=None,
    )
    dest = _run((source, job, book), settings)
    links = json.loads((dest / "graph/graph.json").read_bytes())["links"]
    by_cell = {link["cell"]: link for link in links}
    for col, condition in zip("CDEF", "DEFD", strict=True):
        link = by_cell[f"Смета!{col}5"]
        assert set(link["refs"]) == {"Смета!C4", f"Смета!{condition}4", "Смета!C3"}
        assert link.get("value_source_cell") == ("Смета!C3" if col == "C" else None)
    for addr, refs in (("G5", ["Смета!C3"]), ("H5", ["Смета!D3"]), ("I5", [])):
        link = by_cell[f"Смета!{addr}"]
        assert link["refs"] == refs
        assert link.get("value_source_cell") is None
    with TestClient(create_app(settings)) as client:
        url = f"/v1/context-jobs/{job}/observations"
        response = client.get(url, params={"q": "Компенсация"})
        traced = client.get(url, params={"q": "Компенсация", "precedent_depth": 1})
    rows = {item["source"]["cell"]: item for item in response.json()["observations"]}
    assert rows["C5"]["value"] == "11"
    assert rows["C5"]["normalized_value"] == "11000"
    assert rows["C5"]["unit"] == {"kind": "money", "currency": "RUB", "scale": "k"}
    traced_rows = {item["source"]["cell"]: item for item in traced.json()["observations"]}
    for addr, value, refs in (("G5", "11", ["C3"]), ("H5", "12", ["D3"]), ("I5", "13", [])):
        assert rows[addr]["value"] == traced_rows[addr]["value"] == value
        assert [p["cell"] for p in traced_rows[addr]["formula"]["precedents"]] == refs
    for addr in ("D5", "E5", "F5", "G5", "H5", "I5"):
        assert rows[addr]["normalized_value"] == rows[addr]["value"]
