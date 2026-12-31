"""Observe a fresh pipeline publication through storage and the actual ASGI routes."""

import json
import os
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pyarrow.parquet as pq
from fastapi.testclient import TestClient
from tests.context.cell_dependencies import records, trace_nodes
from tests.context.cell_expression import parse, same_tree
from tests.context.cell_oracle import Expectations, sample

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
    truth: Expectations
    workbook: dict
    presence: list[dict]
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
    graph: dict
    links: list[dict]
    ir_edges: list[dict]
    cell_edges: list[dict]
    graph_edges: list[dict]
    graph_markdown: str
    walks: dict
    trace_markdown: dict
    deep: dict
    provenance: str = "HTTP publication"

    @property
    def expected(self):
        return self.truth.points

    @property
    def source(self):
        return self.truth.cells

    def check_template(self, layer, key, actual):
        try:
            tree = parse(key[1], actual, template=True)
        except (AssertionError, ValueError) as error:
            raise AssertionError(
                f"{self.provenance} {layer} {'!'.join(key)} invalid template {actual!r}"
            ) from error
        self.compare(layer, key, self.truth.formulas.get(key), tree)

    def positive_copy(self):
        control = deepcopy(self)
        control.provenance = "positive test double"
        return control

    def compare(self, layer, key, expected, actual):
        if not same_tree(expected, actual):
            raise AssertionError(
                f"{self.provenance} {layer} {'!'.join(key)} "
                f"expected={expected!r} actual={actual!r}"
            )


def catalog_rows(doc):
    """The fixture requests the whole catalog without filters or pagination."""
    assert type(doc) is dict, "catalog object"
    assert doc.get("schema_version") == "catalog-2", "catalog schema_version"
    assert same_tree(0, doc.get("offset")), "catalog offset"
    assert "limit" in doc and doc["limit"] is None, "catalog limit"
    rows = records(doc.get("rows"), "catalog rows")
    assert same_tree(len(rows), doc.get("total")), "catalog total"
    for row in rows:
        assert type(row.get("row_key")) is str and row["row_key"], "catalog row_key"
        assert type(row.get("has_formula")) is bool, ("catalog has_formula", row["row_key"])
        records(row.get("label_path"), "catalog label_path", str)
        records(row.get("axis_ids"), "catalog axis_ids", str)
    for axis in records(doc.get("axes"), "catalog axes"):
        assert type(axis.get("id")) is str and axis["id"], "catalog axis id"
        records(axis.get("periods"), "catalog periods")
    return rows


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


def publication_settings(root, session, stream):
    return Settings(
        session_id=session,
        data_dir=root, _env_file=None, embedded_worker=False, redis_url=f"unix://{root}/unused.sock",
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        parse_streaming=stream, graph_stream=stream,
        json_stream=stream, layout_columnar_facts=stream,
    )


def build_artifacts(root, stream, data, session):
    job = sha256(data).hexdigest()
    print(f"XLSX sha256={job} stream={stream}")
    session = session if session is not None else os.getenv("SESSION_ID", "local")
    settings = publication_settings(root, session, stream)
    dest = session_job_dir(root, job, settings.session_id)
    shared = shared_book_dir(root, job)
    path = shared / "source/source.xlsx"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    Pipeline(settings).run(
        dest, job_id=job, source_filename="cell-evidence.xlsx", content_sha256=job,
        shared_dir=shared,
    )
    return settings, job, dest, shared


def publish(
    root: Path, stream: bool, name: str = "original", session: str | None = None,
) -> Publication:
    data, rows = sample(name)
    truth = Expectations.from_xlsx(data, rows)
    expected = truth.points
    settings, job, dest, shared = build_artifacts(root, stream, data, session)
    context = json.loads((dest / "context/context.json").read_bytes())
    graph = json.loads((dest / "graph/graph.json").read_bytes())
    with TestClient(create_app(settings)) as client:
        def get(route, **params):
            response = client.get(f"/v1/context-jobs/{job}/{route}", params=params)
            response.raise_for_status()
            return response.json()

        def text(route, **params):
            response = client.get(f"/v1/context-jobs/{job}/{route}", params=params)
            response.raise_for_status()
            return response.text

        graph_markdown = text("graph.md")
        assert graph_markdown == (dest / "graph/graph.md").read_text()
        assert same_tree(context, get("context.json")), "HTTP context.json"
        assert same_tree(graph, get("graph.json")), "HTTP graph.json"
        markdown = client.get(f"/v1/context-jobs/{job}/context.md")
        markdown.raise_for_status()
        assert markdown.content == (dest / "context/context.md").read_bytes()
        catalog = get("catalog")
        # Use opaque keys only as selectors. Expectations predate the pipeline run.
        keys = [r["row_key"] for r in catalog_rows(catalog)]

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
        deep = {}
        if truth.formulas:
            for depth in (1, 3):
                deep[depth] = list(observation_batches(
                    lambda depth=depth, **kw: observations(precedent_depth=depth, **kw),
                    keys, expected,
                ))
        walks, trace_markdown = {}, {}
        for key, direction, depth in truth.walks():
            params = {"from": "!".join(key), "direction": direction, "depth": depth}
            walk = key, direction, depth
            walks[walk] = get("graph/trace", **params)
            if depth == 3:
                trace_markdown[walk] = text("graph/trace.md", **params)
        addresses = {
            (a.sheet, f"{col}{row}") for a, row in rows for col in (a.label_col, a.unit_col)
        }
        addresses.update(
            (a.sheet, f"{col}{a.header}") for a, _ in rows
            for col in (a.label_col, a.unit_col, *a.columns)
        )
        traces = {
            key: trace_nodes(walks[key, "precedents", 1], f"HTTP Trace {key}")
            for key in truth.formulas
        }
        for sheet, addr in sorted(addresses):
            trace = get("graph/trace", **{"from": f"{sheet}!{addr}", "depth": 1})
            traces[sheet, addr] = trace_nodes(trace, f"HTTP Trace {sheet}!{addr}")
            assert trace["edges"] == [], ("Trace header edges", sheet, addr)

    direct = build_observations(
        ContextDocument.model_validate(context),
        [FormulaLink.model_validate(link) for link in graph["links"]],
        row_keys=keys, limit=len(expected), cell_cache=shared / "ir/cells.parquet",
    )
    return Publication(
        truth=truth,
        workbook=json.loads((shared / "raw/workbook.json").read_bytes()),
        presence=pq.read_table(shared / "raw/cell_presence.parquet").to_pylist(),
        raw=by_address(shared / "raw/cells.parquet"),
        ir=by_address(shared / "ir/cells.parquet"),
        layout=json.loads((shared / "layout/layout.json").read_bytes()),
        index=by_address(dest / "graph/index.parquet"),
        context=context,
        direct=direct.model_dump(mode="json", by_alias=True),
        catalog=catalog,
        limited=limited,
        full=full,
        traces=traces,
        limited_query=limited_query,
        full_query=full_query,
        batches=batches,
        markdown=markdown.text,
        graph=graph,
        links=graph["links"],
        ir_edges=pq.read_table(shared / "ir/edges.parquet").to_pylist(),
        cell_edges=pq.read_table(shared / "ir/cell_edges.parquet").to_pylist(),
        graph_edges=pq.read_table(dest / "graph/edges.parquet").to_pylist(),
        graph_markdown=graph_markdown,
        walks=walks,
        trace_markdown=trace_markdown,
        deep=deep,
    )
