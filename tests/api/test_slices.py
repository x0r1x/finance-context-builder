from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _book_dir, _job_dir, _upload, _wait_for_terminal
from tests.helpers.slice_book import OTHER, REVENUE, write_slice_job
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.api.etag import etag_matches, strong_etag
from finance_context.api.routes import slices
from finance_context.app.artifacts import clear_downstream_artifacts
from finance_context.graph import trace
from finance_context.settings import Settings

_JOB = "a" * 64
_OTHER = "b" * 64


def _client(tmp_path: Path, *, raise_server_exceptions: bool = True) -> TestClient:
    settings = Settings(
        data_dir=tmp_path / "data",
        _env_file=None,
    )
    return TestClient(create_app(settings), raise_server_exceptions=raise_server_exceptions)


def test_etag_match_is_strong(tmp_path: Path) -> None:
    path = tmp_path / "context.json"
    path.write_text("{}", encoding="utf-8")
    tag = strong_etag("catalog-2", "abc", path)
    assert etag_matches("*", tag)
    assert etag_matches(tag, tag)
    assert etag_matches(f" {tag} , \"other\"", tag)
    assert not etag_matches(f"W/{tag}", tag)
    assert not etag_matches(None, tag)


def test_list_finds_a_book_by_filename(tmp_path: Path) -> None:
    write_slice_job(tmp_path / "data", _JOB)
    other = write_slice_job(tmp_path / "data", _OTHER)
    meta = json.loads((other / "meta" / "meta.json").read_text(encoding="utf-8"))
    meta["source_filename"] = "notes.xlsx"
    (other / "meta" / "meta.json").parent.mkdir(parents=True, exist_ok=True)
    (other / "meta" / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (other / "context" / "context.json").parent.mkdir(parents=True, exist_ok=True)
    (other / "context" / "context.json").write_text("{not json", encoding="utf-8")
    with _client(tmp_path) as client:
        response = client.get("/v1/context-jobs", params={"q": "RVI"})
    assert response.status_code == 200
    body = response.json()
    assert [item["job_id"] for item in body] == [_JOB]
    assert body[0]["source_filename"] == "rvi-project-finance.xlsx"
    assert body[0]["schema_version"] == "1.15.0"
    assert "warnings" not in body[0]


def test_catalog_etag_head_and_rewrite(tmp_path: Path) -> None:
    dest = write_slice_job(tmp_path / "data", _JOB)
    with _client(tmp_path) as client:
        first = client.get(f"/v1/context-jobs/{_JOB}/catalog")
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert etag.startswith('"catalog-2:')
        assert "values" not in first.text
        head = client.head(f"/v1/context-jobs/{_JOB}/catalog")
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["etag"] == etag
        cached = client.get(
            f"/v1/context-jobs/{_JOB}/catalog",
            headers={"If-None-Match": etag},
        )
        assert cached.status_code == 304
        assert cached.content == b""
        assert cached.headers["etag"] == etag
        context = json.loads((dest / "context" / "context.json").read_text(encoding="utf-8"))
        context["warnings"] = ["rewritten catalog stamp for the etag test"]
        (dest / "context" / "context.json").parent.mkdir(parents=True, exist_ok=True)
        (dest / "context" / "context.json").write_text(json.dumps(context), encoding="utf-8")
        second = client.get(f"/v1/context-jobs/{_JOB}/catalog")
        assert second.status_code == 200
        assert second.headers["etag"] != etag


def test_observations_selector_limit_and_unknown_row(tmp_path: Path) -> None:
    write_slice_job(tmp_path / "data", _JOB)
    with _client(tmp_path) as client:
        missing = client.get(f"/v1/context-jobs/{_JOB}/observations")
        assert missing.status_code == 400
        assert missing.json()["error"] == "selector_required"
        assert "etag" not in missing.headers
        unknown = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": "missing"},
        )
        assert unknown.status_code == 200
        assert unknown.json() == {
            "schema_version": "observation-2",
            "truncated": False,
            "observations": [],
        }
        limited = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params=[("row_key", REVENUE), ("row_key", "Operation|11|Operation!r8"), ("limit", "1")],
        )
        assert limited.status_code == 200
        assert limited.json()["truncated"] is True
        assert len(limited.json()["observations"]) == 1
        revenue = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": REVENUE},
        )
        observation = revenue.json()["observations"][0]
        assert observation["source"]["cell"] == "H10"
        assert observation["formula"]["class"] == "cross_period"
        assert observation["value"] == "1234.56"
        assert "scenario" not in observation
        invalid = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": REVENUE, "limit": 0},
        )
        assert invalid.status_code == 422
        deep = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"row_key": REVENUE, "precedent_depth": 4},
        )
        assert deep.status_code == 422


def test_observation_precedents_match_graph_trace(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = build_xlsx(
        tmp_path / "precedents.xlsx",
        sheets=[
            SheetSpec(
                name="Отчёт",
                cells=[
                    CellSpec("B5", "Показатель", type="inlineStr"),
                    CellSpec("D5", "2026"),
                    CellSpec("E5", "2027"),
                    CellSpec("B6", "Выручка", type="inlineStr"),
                    CellSpec("D6", "10"),
                    CellSpec("E6", "12"),
                    CellSpec("B7", "Поступления", type="inlineStr"),
                    CellSpec("D7", "8", formula="D6-Assumptions!D6"),
                    CellSpec("E7", "9", formula="E6-Assumptions!E6"),
                ],
            ),
            SheetSpec(
                name="Assumptions",
                cells=[
                    CellSpec("B5", "Item", type="inlineStr"),
                    CellSpec("D5", "2026"),
                    CellSpec("E5", "2027"),
                    CellSpec("B6", "Discount", type="inlineStr"),
                    CellSpec("D6", "2"),
                    CellSpec("E6", "3"),
                ],
            ),
        ],
    )
    created = _upload(client, source)
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    assert _wait_for_terminal(client, job_id)["status"] == "succeeded"
    job = f"/v1/context-jobs/{job_id}"

    parquet_reads: Counter[str] = Counter()
    json_reads: Counter[str] = Counter()
    read_parquet = trace.read_parquet
    read_json = slices._read_json

    def count_reads(path: Path):
        parquet_reads[path.name] += 1
        return read_parquet(path)

    def count_json_reads(path: Path):
        json_reads[path.name] += 1
        return read_json(path)

    monkeypatch.setattr(trace, "read_parquet", count_reads)
    monkeypatch.setattr(slices, "_read_json", count_json_reads)
    selector = {"q": "Поступления", "limit": 2}
    plain = client.get(f"{job}/observations", params=selector)
    assert not parquet_reads
    observed = client.get(f"{job}/observations", params={**selector, "precedent_depth": 1})
    assert parquet_reads == {"cells.parquet": 1, "index.parquet": 1, "edges.parquet": 1}
    traced = client.get(
        f"{job}/graph/trace",
        params={"from": "Отчёт!D7", "direction": "precedents", "depth": 1},
    )
    assert plain.status_code == observed.status_code == traced.status_code == 200
    original = plain.json()["observations"][0]
    enriched = observed.json()["observations"][0]
    assert original["source"]["cell"] == enriched["source"]["cell"] == "D7"
    assert original["formula"]["precedents"] == []
    assert enriched["formula"]["precedents_total"] == 2

    # Inputs even share the same physical address on their respective sheets.
    expected = {
        "Отчёт!D6": ("Выручка", "10"),
        "Assumptions!D6": ("Discount", "2"),
    }
    nodes = {node["node_id"]: node for node in traced.json()["nodes"] if node["depth"] == 1}
    assert set(nodes) == set(expected)
    by_row = {item["row_key"]: item for item in enriched["formula"]["precedents"]}
    assert len(by_row) == 2
    for node_id, (label, value) in expected.items():
        node = nodes[node_id]
        assert node["row_key"]
        assert node["period_id"] == "2026"
        assert by_row[node["row_key"]] == {
            "row_key": node["row_key"],
            "period_id": node["period_id"],
            "value": value,
            "cell": "D6",
            "depth": 1,
            "label": label,
        }

    later = observed.json()["observations"][1]
    assert later["source"]["cell"] == "E7"
    assert {
        (item["cell"], item["period_id"], item["label"], item["value"])
        for item in later["formula"]["precedents"]
    } == {("E6", "2027", "Выручка", "12"), ("E6", "2027", "Discount", "3")}

    path = f"{job}/observations"
    enriched_selector = {**selector, "precedent_depth": 1}
    summary = client.get(f"{job}/summary")
    graph_dir = _job_dir(tmp_path, job_id) / "graph"
    index = graph_dir / "index.parquet"
    edges = graph_dir / "edges.parquet"
    published = {"cells.parquet": 1, "index.parquet": 1, "edges.parquet": 1}
    shared = _book_dir(tmp_path, job_id) / "ir"
    fallback = shared / "cell_edges.parquet"
    cells = shared / "cells.parquet"

    def refresh(before, *, reads):
        stale = {"If-None-Match": before.headers["etag"]}
        parquet_reads.clear()
        json_reads.clear()
        head = client.head(path, params=enriched_selector, headers=stale)
        assert head.status_code == 200 and head.content == b""
        assert not parquet_reads and not json_reads
        current = client.get(path, params=enriched_selector, headers=stale)
        assert current.status_code == 200
        assert current.headers["etag"] == head.headers["etag"] != before.headers["etag"]
        assert current.content != before.content
        assert parquet_reads == reads
        assert json_reads == {"context.json": 1, "graph.json": 1}
        parquet_reads.clear()
        json_reads.clear()
        matched = {"If-None-Match": current.headers["etag"]}
        for method in (client.get, client.head):
            cached = method(path, params=enriched_selector, headers=matched)
            assert cached.status_code == 304 and cached.content == b""
            assert cached.headers["etag"] == current.headers["etag"]
        assert not parquet_reads and not json_reads
        return current

    def inputs(response):
        return response.json()["observations"][0]["formula"]["precedents"]

    def replace(path: Path, column: str, *, predicate, value: str):
        table = pq.read_table(path)
        rows = table.to_pylist()
        for row in rows:
            if predicate(row):
                row[column] = value
        temp = tmp_path / f"{path.name}.new"
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), temp)
        temp.replace(path)

    # Emulate a legacy job whose index has not been published yet.
    parked_index = index.rename(tmp_path / "parked-index.parquet")
    parked_edges = edges.rename(tmp_path / "parked-edges.parquet")
    parquet_reads.clear()
    legacy = client.get(path, params=enriched_selector)
    assert legacy.status_code == 200
    assert parquet_reads == {"cells.parquet": 1, "cell_edges.parquet": 1}
    assert {(item["cell"], item["value"]) for item in inputs(legacy)} == {
        ("D6", "10"), ("D6", "2"),
    }
    assert all(item["row_key"] is None and item["period_id"] is None for item in inputs(legacy))

    parked_index.replace(index)
    indexed = refresh(
        legacy, reads={"cells.parquet": 1, "cell_edges.parquet": 1, "index.parquet": 1},
    )
    assert inputs(indexed) == inputs(observed)
    full_get = client.get(path, params=enriched_selector)
    assert full_get.status_code == 200
    assert full_get.content == indexed.content
    assert full_get.headers["etag"] == indexed.headers["etag"]
    parked_edges.replace(edges)

    # Replacement alone must invalidate a cached answer, independently of edge selection.
    indexed = client.get(path, params=enriched_selector)
    replace(index, "period_id", predicate=lambda row: row["node_id"] == "Assumptions!D6",
            value="2026-corrected")
    replaced = refresh(indexed, reads=published)
    traced = client.get(
        f"{job}/graph/trace", params={"from": "Отчёт!D7", "direction": "precedents", "depth": 1},
    )
    assert traced.status_code == 200
    by_row = {item["row_key"]: item for item in inputs(replaced)}
    for node in traced.json()["nodes"]:
        if node["depth"] == 1:
            item = by_row[node["row_key"]]
            assert (item["cell"], item["period_id"], item["value"]) == (
                node["addr"], node["period_id"], node["cached_value"],
            )
    assert any(
        item["label"] == "Discount" and item["period_id"] == "2026-corrected"
        for item in inputs(replaced)
    )

    # A raw-edge replacement is irrelevant while the job has its enriched edges.
    for edge_path in (fallback, edges):
        replace(
            edge_path, "target",
            predicate=lambda row: row["source"] == "Отчёт!D7"
            and row["target"] == "Assumptions!D6",
            value="Assumptions!E6",
        )
        if edge_path == fallback:
            parquet_reads.clear()
            unchanged = client.get(
                path, params=enriched_selector, headers={"If-None-Match": replaced.headers["etag"]},
            )
            assert unchanged.status_code == 304 and not parquet_reads
    changed_edge = refresh(replaced, reads=published)
    assert {item["cell"] for item in inputs(changed_edge)} == {"D6", "E6"}

    # Switch to the raw file, whose next replacement changes the published answer.
    replace(
        fallback, "target",
        predicate=lambda row: row["source"] == "Отчёт!D7"
        and row["target"] == "Assumptions!E6",
        value="Assumptions!D6",
    )
    parked_edges = edges.rename(tmp_path / "parked-edges.parquet")
    raw_reads = {"cells.parquet": 1, "cell_edges.parquet": 1, "index.parquet": 1}
    raw = refresh(changed_edge, reads=raw_reads)
    assert inputs(raw) == inputs(replaced)
    replace(
        fallback, "target",
        predicate=lambda row: row["source"] == "Отчёт!D7"
        and row["target"] == "Assumptions!D6",
        value="Assumptions!E6",
    )
    changed_raw = refresh(raw, reads=raw_reads)
    assert inputs(changed_raw) == inputs(changed_edge)
    replace(
        fallback, "target",
        predicate=lambda row: row["source"] == "Отчёт!D7"
        and row["target"] == "Assumptions!E6",
        value="Assumptions!D6",
    )
    raw = refresh(changed_raw, reads=raw_reads)
    parked_edges.replace(edges)
    restored = refresh(raw, reads=published)
    assert inputs(restored) == inputs(changed_edge)

    # At depth zero, trace-only index/edge changes do not invalidate the response.
    parquet_reads.clear()
    for method in (client.get, client.head):
        cached = method(path, params=selector, headers={"If-None-Match": plain.headers["etag"]})
        assert cached.status_code == 304 and cached.headers["etag"] == plain.headers["etag"]
    assert not parquet_reads

    replace(
        cells, "cached_value",
        predicate=lambda row: row["sheet"] == "Assumptions" and row["addr"] == "E6",
        value="4",
    )
    changed_cell = refresh(restored, reads=published)
    assert any(item["cell"] == "E6" and item["value"] == "4" for item in inputs(changed_cell))

    # The non-trace projection can now verify monetary copies against IR cells.
    parquet_reads.clear()
    new_plain = client.get(path, params=selector, headers={"If-None-Match": plain.headers["etag"]})
    assert new_plain.status_code == 200 and new_plain.headers["etag"] != plain.headers["etag"]
    assert new_plain.content == plain.content
    for method in (client.get, client.head):
        cached = method(path, params=selector, headers={"If-None-Match": new_plain.headers["etag"]})
        assert cached.status_code == 304 and cached.headers["etag"] == new_plain.headers["etag"]
    current_summary = client.get(f"{job}/summary")
    assert current_summary.content == summary.content
    assert current_summary.headers["etag"] == summary.headers["etag"]
    assert not parquet_reads


def _write_trace_artifacts(tmp_path: Path) -> tuple[Path, Path]:
    dest = write_slice_job(tmp_path / "data", _JOB)
    book = _book_dir(tmp_path, _JOB)
    source = book / "source" / "source.xlsx"
    source.parent.mkdir(parents=True)
    source.touch()
    ir = book / "ir"
    ir.mkdir()
    pq.write_table(pa.Table.from_pylist([
        {"sheet": "Operation", "addr": "H10", "cached_value": "1234.56"},
        {"sheet": "Operation", "addr": "H11", "cached_value": "765.44"},
    ]), ir / "cells.parquet")
    edges = pa.Table.from_pylist([{"source": "Operation!H10", "target": "Operation!H11"}])
    pq.write_table(edges, ir / "cell_edges.parquet")
    pq.write_table(edges, dest / "graph" / "edges.parquet")
    pq.write_table(pa.Table.from_pylist([{
        "node_id": "Operation!H11",
        "sheet": "Operation",
        "addr": "H11",
        "row_key": OTHER,
        "period_id": "Y5",
        "node_type": "input",
    }]), dest / "graph" / "index.parquet")
    return dest, book


@pytest.mark.parametrize("route", ["graph/trace", "observations"])
@pytest.mark.parametrize("full_invalidation", [False, True])
def test_trace_recovers_when_graph_is_invalidated_during_cells_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, full_invalidation: bool,
) -> None:
    dest, book = _write_trace_artifacts(tmp_path)
    read_parquet = trace.read_parquet
    invalidated = False

    def read_and_invalidate(path: Path):
        nonlocal invalidated
        result = read_parquet(path)
        if path.name == "cells.parquet" and not invalidated:
            invalidated = True
            if full_invalidation:
                clear_downstream_artifacts(
                    dest, stale_from="graph", shared=book, drop_meta=False,
                )
            else:
                (dest / "graph" / "index.parquet").unlink()
                (dest / "graph" / "edges.parquet").unlink()
        return result

    monkeypatch.setattr(trace, "read_parquet", read_and_invalidate)
    params = (
        {"from": "Operation!H10", "depth": 1} if route == "graph/trace"
        else {"row_key": REVENUE, "precedent_depth": 1}
    )
    with _client(tmp_path, raise_server_exceptions=False) as client:
        response = client.get(f"/v1/context-jobs/{_JOB}/{route}", params=params)
    assert invalidated
    if route == "observations" and full_invalidation:
        assert response.status_code == 409 and "etag" not in response.headers
        assert response.json()["error"] == "report_not_ready"
        return
    assert response.status_code == 200
    if route == "graph/trace":
        [item] = [node for node in response.json()["nodes"] if node["depth"] == 1]
        assert (item["node_id"], item["cached_value"]) == ("Operation!H11", "765.44")
    else:
        [item] = response.json()["observations"][0]["formula"]["precedents"]
        assert (item["cell"], item["value"]) == ("H11", "765.44")
    assert item["row_key"] is None


@pytest.mark.parametrize("keep_replacing", [False, True])
def test_observations_etag_cannot_describe_different_cells_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_replacing: bool,
) -> None:
    _, book = _write_trace_artifacts(tmp_path)
    cells_path = book / "ir" / "cells.parquet"
    read_parquet = trace.read_parquet
    path = f"/v1/context-jobs/{_JOB}/observations"
    params = {"row_key": REVENUE, "precedent_depth": 1}
    replacements = 0

    def read_replaced_cells(artifact: Path):
        nonlocal replacements
        if artifact == cells_path and (keep_replacing or not replacements):
            replacements += 1
            before = artifact.stat()
            table = pq.read_table(artifact)
            rows = table.to_pylist()
            rows[1]["cached_value"] = "765.45" if replacements % 2 else "765.46"
            replacement = artifact.with_suffix(".tmp")
            pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), replacement)
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            replacement.replace(artifact)
        return read_parquet(artifact)

    with _client(tmp_path) as client:
        original = client.get(path, params=params)
        assert original.status_code == 200
        monkeypatch.setattr(trace, "read_parquet", read_replaced_cells)
        changed = client.get(path, params=params)
        assert replacements
        if keep_replacing:
            assert changed.status_code == 409 and "etag" not in changed.headers
            assert changed.json()["error"] == "report_not_ready"
            return
        assert changed.status_code == 200
        assert changed.headers["etag"] != original.headers["etag"]
        [item] = changed.json()["observations"][0]["formula"]["precedents"]
        assert item["value"] == "765.45"
        assert client.head(path, params=params).headers["etag"] == changed.headers["etag"]
        cached = client.get(path, params=params, headers={"If-None-Match": changed.headers["etag"]})
        assert cached.status_code == 304 and not cached.content


def test_observations_etag_tracks_whole_column_presence(client: TestClient, tmp_path: Path) -> None:
    source = build_xlsx(
        tmp_path / "presence.xlsx",
        sheets=[
            SheetSpec(
                name="Report",
                cells=[
                    CellSpec("B5", "Item", type="inlineStr"),
                    CellSpec("D5", "2026"),
                    CellSpec("E5", "2027"),
                    CellSpec("B6", "Cash", type="inlineStr"),
                    CellSpec("D6", "5"),
                    CellSpec("E6", "7"),
                    CellSpec("B7", "Total", type="inlineStr"),
                    CellSpec("D7", "5", formula="SUM(D:D)-D7"),
                    CellSpec("E7", "7", formula="SUM(E:E)-E7"),
                ],
            ),
        ],
    )
    created = _upload(client, source)
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    assert _wait_for_terminal(client, job_id)["status"] == "succeeded"
    path = f"/v1/context-jobs/{job_id}/observations"
    params = {"q": "Total", "period_id": "2026", "precedent_depth": 1}
    first = client.get(path, params=params)
    assert first.status_code == 200
    [observation] = first.json()["observations"]
    assert any(item["cell"] == "D6" for item in observation["formula"]["precedents"])

    path_presence = _book_dir(tmp_path, job_id) / "raw" / "cell_presence.parquet"
    parked = path_presence.rename(tmp_path / "parked-presence.parquet")
    # A missing presence map cannot prove that D6 disappeared from the column.
    match = {"If-None-Match": first.headers["etag"]}
    for method in (client.head, client.get):
        missing = method(path, params=params, headers=match)
        assert missing.status_code == 409 and "etag" not in missing.headers
    parked.replace(path_presence)
    second = client.get(path, params=params, headers=match)
    assert second.status_code == 200 and second.headers["etag"] != first.headers["etag"]
    assert second.content == first.content
    cached = client.get(path, params=params, headers={"If-None-Match": second.headers["etag"]})
    assert cached.status_code == 304


def test_slice_etags_use_job_metadata(tmp_path: Path) -> None:
    dest = write_slice_job(tmp_path / "data", _JOB)
    meta_path = dest / "meta" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.update(content_sha256="e" * 64, source_filename="job.xlsx")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    with _client(tmp_path) as client:
        for kind, schema, params in (
            ("summary", "summary-2", {}),
            ("observations", "observation-2", {"row_key": REVENUE}),
        ):
            path = f"/v1/context-jobs/{_JOB}/{kind}"
            response = client.get(path, params=params)
            assert response.status_code == 200
            etag = response.headers["etag"]
            assert etag.startswith(f'"{schema}:{meta["content_sha256"]}:')
            head = client.head(path, params=params)
            assert head.status_code == 200
            assert head.content == b""
            assert head.headers["etag"] == etag
            cached = client.get(path, params=params, headers={"If-None-Match": etag})
            assert cached.status_code == 304
            assert cached.headers["etag"] == etag
            assert cached.content == b""


def test_summary_cache_uses_published_snapshot(tmp_path: Path) -> None:
    dest = write_slice_job(tmp_path / "data", _JOB)
    meta_path = dest / "meta" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    # The graph and context have been published, but the worker has not yet
    # made its final update to the mutable job status file.
    meta.update(status="running", stage="render")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    with _client(tmp_path) as client:
        path = f"/v1/context-jobs/{_JOB}/summary"
        first = client.get(path)
        assert first.status_code == 200
        assert (first.json()["status"], first.json()["stage"]) == ("succeeded", "done")
        meta.update(status="succeeded", stage="done")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        second = client.get(path)
        assert second.status_code == 200
        assert second.content == first.content
        assert second.headers["etag"] == first.headers["etag"]
        cached = client.get(path, headers={"If-None-Match": first.headers["etag"]})
        assert cached.status_code == 304


def test_summary_has_counters_without_links(tmp_path: Path) -> None:
    write_slice_job(tmp_path / "data", _JOB)
    with _client(tmp_path) as client:
        response = client.get(f"/v1/context-jobs/{_JOB}/summary")
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == "summary-2"
    assert body["missing_cached_values"] == 17
    assert body["unresolved"]["count"] == 2
    assert "links" not in body
    assert "1234.56" not in response.text
    assert response.headers["etag"].startswith('"summary-2:')


def test_missing_graph_and_unknown_job(tmp_path: Path) -> None:
    dest = write_slice_job(tmp_path / "data", _JOB)
    (dest / "graph" / "graph.json").unlink()
    with _client(tmp_path) as client:
        not_ready = client.get(
            f"/v1/context-jobs/{_JOB}/observations",
            params={"q": "revenue"},
        )
        assert not_ready.status_code == 409
        assert not_ready.json()["error"] == "report_not_ready"
        assert "etag" not in not_ready.headers
        summary = client.get(f"/v1/context-jobs/{_JOB}/summary")
        assert summary.status_code == 409
        assert "etag" not in summary.headers
        missing = client.get(f"/v1/context-jobs/{'c' * 64}/catalog")
        assert missing.status_code == 404
        assert client.get("/v1/context-jobs/not-a-hash/catalog").status_code == 404
