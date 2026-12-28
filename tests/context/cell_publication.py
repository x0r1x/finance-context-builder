"""Observe a fresh pipeline publication through storage and the actual ASGI routes."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pyarrow.parquet as pq
from fastapi.testclient import TestClient
from tests.context.cell_oracle import ROWS, Binding, Point, expected_points, read_cells, workbook

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.context.observations import build_observations
from finance_context.graph.models import FormulaLink
from finance_context.models.context import ContextDocument
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def by_address(path):
    rows = pq.read_table(path).to_pylist()
    result = {(c["sheet"], c["addr"]): c for c in rows}
    assert len(result) == len(rows), f"duplicate address in {path.name}"
    return result


@dataclass
class Publication:
    source: dict
    expected: list[Point]
    raw: dict
    ir: dict
    layout: dict
    index: dict
    context: dict
    direct: dict
    catalog: dict
    limited: dict
    full: dict
    traces: dict


def publish(root: Path, stream: bool) -> Publication:
    data = workbook()
    source = read_cells(data)
    expected = list(expected_points(source))
    job = sha256(data).hexdigest()
    print(f"XLSX sha256={job} stream={stream}")
    settings = Settings(
        data_dir=root, _env_file=None, embedded_worker=False, redis_url=f"unix://{root}/unused.sock",
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        parse_streaming=stream, graph_stream=stream,
        json_stream=stream, layout_columnar_facts=stream,
    )
    dest = session_job_dir(root, job)
    shared = shared_book_dir(root, job)
    path = shared / "source/source.xlsx"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    Pipeline(settings).run(
        dest, job_id=job, source_filename="cell-evidence.xlsx", content_sha256=job,
        shared_dir=shared,
    )
    context = json.loads((dest / "context/context.json").read_bytes())
    graph = json.loads((dest / "graph/graph.json").read_bytes())
    keys = sorted({p.owner for p in expected})
    direct = build_observations(
        ContextDocument.model_validate(context),
        [FormulaLink.model_validate(link) for link in graph["links"]],
        row_keys=keys, limit=48, cell_cache=shared / "ir/cells.parquet",
    )
    with TestClient(create_app(settings)) as client:
        def get(route, **params):
            response = client.get(f"/v1/context-jobs/{job}/{route}", params=params)
            response.raise_for_status()
            return response.json()

        assert get("context.json") == context
        catalog = get("catalog")
        limited = get("observations", row_key=keys)
        full = get("observations", row_key=keys, limit=48)
        traces = {}
        for axis, row in ROWS:
            addr = f"{axis.unit_col}{row}"
            traces[axis.sheet, addr] = get(
                "graph/trace", **{"from": f"{axis.sheet}!{addr}", "depth": 1}
            )["nodes"]

    return Publication(
        source, expected, by_address(shared / "raw/cells.parquet"),
        by_address(shared / "ir/cells.parquet"),
        json.loads((shared / "layout/layout.json").read_bytes()),
        by_address(dest / "graph/index.parquet"), context,
        direct.model_dump(mode="json", by_alias=True), catalog, limited, full, traces,
    )


def observation(item):
    source = item["source"]
    unit = item["unit"]
    return Point(
        source["sheet"], source["cell"], item["timeline"]["axis_id"], item["row_key"],
        item["label"], item["period_id"], item["value"], item["value_status"],
        item["formula"]["text"], unit["kind"],
    )


def unit_evidence(book, axis, row):
    sheet, addr = axis.sheet, f"{axis.unit_col}{row}"
    layout, = (
        r for s in book.layout["sheets"] if s["name"] == sheet
        for b in s["blocks"] if axis.id in b["axis_ids"]
        for r in b["rows"] if r["row"] == row
    )
    context, = (
        r for b in book.context["blocks"] if b["sheet"] == sheet and axis.id in b["axis_ids"]
        for r in b["rows"] if r["row"] == row
    )
    roles = tuple((c["col"], c["role"]) for c in layout["cells"])
    units = tuple((c["addr"], c["role"], c["cached_value"]) for c in context["cells"])
    owner = book.index.get((sheet, addr), {}).get("row_key")
    return Binding(roles, units, owner)
