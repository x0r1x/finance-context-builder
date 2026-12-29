"""Observe a fresh pipeline publication through storage and the actual ASGI routes."""

import json
import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pyarrow.parquet as pq
from fastapi.testclient import TestClient
from tests.context.cell_oracle import Point, expected_points, read_cells, sample

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.context.observations import build_observations
from finance_context.graph.models import FormulaLink
from finance_context.models.context import ContextDocument
from finance_context.render.markdown import render_markdown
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
    limited_query: dict
    full_query: dict
    batches: list[tuple[dict, dict]]
    markdown: str
    links: list[dict]


def observation_batches(get, keys, expected):
    # No offset. Bound each query even for different widths or a single very long row.
    width = max(len(p.axis.columns) for p in expected)
    if width <= 48:
        size = 48 // width
        for start in range(0, len(keys), size):
            selected = keys[start:start + size]
            yield get(row_key=selected, limit=48)
    else:
        years = sorted({p.year for p in expected})
        for key in keys:
            for start in range(0, len(years), 48):
                yield get(row_key=[key], period_id=years[start:start + 48], limit=48)


def publish(
    root: Path, stream: bool, name: str = "original", session: str | None = None,
) -> Publication:
    data, rows = sample(name)
    source = read_cells(data)
    expected = list(expected_points(source, rows))
    job = sha256(data).hexdigest()
    print(f"XLSX sha256={job} stream={stream}")
    session = session if session is not None else os.getenv("SESSION_ID", "local")
    settings = Settings(
        session_id=session,
        data_dir=root, _env_file=None, embedded_worker=False, redis_url=f"unix://{root}/unused.sock",
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        parse_streaming=stream, graph_stream=stream,
        json_stream=stream, layout_columnar_facts=stream,
    )
    dest = session_job_dir(root, job, settings.session_id)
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
    with TestClient(create_app(settings)) as client:
        def get(route, **params):
            response = client.get(f"/v1/context-jobs/{job}/{route}", params=params)
            response.raise_for_status()
            return response.json()

        assert get("context.json") == context
        assert get("graph.json") == graph
        markdown = client.get(f"/v1/context-jobs/{job}/context.md")
        markdown.raise_for_status()
        assert markdown.content == (dest / "context/context.md").read_bytes()
        assert markdown.text == render_markdown(ContextDocument.model_validate(context))
        catalog = get("catalog")
        # Use opaque keys only as selectors. Expectations predate the pipeline run.
        keys = [r["row_key"] for r in catalog["rows"]]

        def observations(**params):
            response = client.get(f"/v1/context-jobs/{job}/observations", params=params)
            response.raise_for_status()
            sent = response.request.url.params
            # Preserve repeated selectors from the actual request, including period_id.
            query = {key: sent.get_list(key) for key in sent}
            return query, response.json()

        limited_query, limited = observations(row_key=keys)
        full_query, full = observations(row_key=keys, limit=48)
        batches = []
        if len(expected) > 48:
            batches = list(observation_batches(observations, keys, expected))
        addresses = {
            (a.sheet, f"{col}{row}") for a, row in rows for col in (a.label_col, a.unit_col)
        }
        addresses.update(
            (a.sheet, f"{col}{a.header}") for a, _ in rows
            for col in (a.label_col, a.unit_col, *a.columns)
        )
        addresses.update(key for key, cell in source.items() if cell.formula is not None)
        traces = {}
        for sheet, addr in sorted(addresses):
            traces[sheet, addr] = get(
                "graph/trace", **{"from": f"{sheet}!{addr}", "depth": 1}
            )["nodes"]

    direct = build_observations(
        ContextDocument.model_validate(context),
        [FormulaLink.model_validate(link) for link in graph["links"]],
        row_keys=keys, limit=len(expected), cell_cache=shared / "ir/cells.parquet",
    )
    return Publication(
        source, expected, by_address(shared / "raw/cells.parquet"),
        by_address(shared / "ir/cells.parquet"),
        json.loads((shared / "layout/layout.json").read_bytes()),
        by_address(dest / "graph/index.parquet"), context,
        direct.model_dump(mode="json", by_alias=True), catalog, limited, full, traces,
        limited_query, full_query, batches, markdown.text, graph["links"],
    )
