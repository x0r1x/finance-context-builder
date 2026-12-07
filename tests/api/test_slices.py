from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.api.conftest import _job_dir, _upload, _wait_for_terminal
from tests.helpers.slice_book import REVENUE, write_slice_job
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.api.etag import etag_matches, strong_etag
from finance_context.graph import trace
from finance_context.settings import Settings

_JOB = "a" * 64
_OTHER = "b" * 64


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(
        data_dir=tmp_path / "data",
        _env_file=None,
    )
    return TestClient(create_app(settings))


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
    read_parquet = trace.read_parquet

    def count_reads(path: Path):
        parquet_reads[path.name] += 1
        return read_parquet(path)

    monkeypatch.setattr(trace, "read_parquet", count_reads)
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

    # An older job may only have the shared raw formula edges. Loading a new
    # HTTP request must not reuse the rich graph prepared for the first request.
    graph_dir = _job_dir(tmp_path, job_id) / "graph"
    (graph_dir / "index.parquet").unlink()
    (graph_dir / "edges.parquet").unlink()
    parquet_reads.clear()
    legacy = client.get(f"{job}/observations", params={**selector, "precedent_depth": 1})
    assert legacy.status_code == 200
    assert parquet_reads == {"cells.parquet": 1, "cell_edges.parquet": 1}
    first_legacy = legacy.json()["observations"][0]["formula"]["precedents"]
    assert {(item["cell"], item["value"]) for item in first_legacy} == {("D6", "10"), ("D6", "2")}
    assert all(item["row_key"] is None for item in first_legacy)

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
