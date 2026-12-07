from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from finance_context.vocab import FormulaClass

GRAPH_SCHEMA_VERSION = "1.7.0"
CycleClass = Literal["iterative_ok", "unexpected"]
ID_CAP = 32


class CycleRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    members: list[str]
    class_: CycleClass = Field(alias="class")
    breakers: list[str] = Field(default_factory=list)


class CircularityHint(BaseModel):
    sheet: str
    row: int
    label: str
    cell_ids: list[str] = Field(default_factory=list)


class IdCount(BaseModel):
    count: int = 0
    ids: list[str] = Field(default_factory=list)


class FormulaLink(BaseModel):
    """One formula cell. A range stays one ref.

    `row_key` and `period_id` join the cell to a context row and its axis.
    Both are null when the cell is outside layout.
    """

    cell: str
    formula: str | None = None
    formula_class: FormulaClass | None = None
    refs: list[str] = Field(default_factory=list)
    row_key: str | None = None
    period_id: str | None = None
    value_source_cell: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.value_source_cell is None:
            data.pop("value_source_cell", None)
        return data


class GraphContract(BaseModel):
    source_of_truth: str = "parquet"
    edges: str = "ir/cell_edges.parquet"
    formulas: str = "ir/cells.parquet"


class GraphDocument(BaseModel):
    schema_version: str = GRAPH_SCHEMA_VERSION
    job_id: str
    iterate: bool = False
    nodes: int = 0
    edges: int = 0
    kinds: dict[str, int] = Field(default_factory=dict)
    contract: GraphContract = Field(default_factory=GraphContract)
    unresolved: IdCount = Field(default_factory=IdCount)
    dynamic: IdCount = Field(default_factory=IdCount)
    external: IdCount = Field(default_factory=IdCount)
    truncated: IdCount = Field(default_factory=IdCount)
    dangling: IdCount = Field(default_factory=IdCount)
    dangling_classes: dict[str, int] = Field(default_factory=dict)
    cycles: list[CycleRecord] = Field(default_factory=list)
    circularity_hints: list[CircularityHint] = Field(default_factory=list)
    links: list[FormulaLink] = Field(default_factory=list)
    artifacts: dict[str, str] = Field(
        default_factory=lambda: {
            "cells": "ir/cells.parquet",
            "edges": "ir/edges.parquet",
            "cell_edges": "ir/cell_edges.parquet",
            "graph_edges": "graph/edges.parquet",
            "index": "graph/index.parquet",
        }
    )


class TraceNode(BaseModel):
    node_id: str
    sheet: str | None = None
    addr: str | None = None
    row_key: str | None = None
    period_id: str | None = None
    node_type: str | None = None
    formula: str | None = None
    formula_template: str | None = None
    cached_value: str | None = None
    depth: int = 0


class TraceEdge(BaseModel):
    source: str
    target: str
    kind: str | None = None
    period_lag: str | None = None
    col_offset: int | None = None
    # Set on a precedents edge into a large range: filled cells in the range and
    # how many of them the walk followed. Shown < total means the rest were left
    # out on purpose (TRACE_RANGE_MEMBERS or the range_members query).
    members_total: int | None = None
    members_shown: int | None = None


class TraceDocument(BaseModel):
    origin: str
    direction: Literal["precedents", "dependents"]
    depth: int
    stopped: str | None = None
    nodes: list[TraceNode] = Field(default_factory=list)
    edges: list[TraceEdge] = Field(default_factory=list)
