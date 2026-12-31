from __future__ import annotations

from collections import Counter
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from pydantic.dataclasses import dataclass

# Params-block column roles and non-period cells. Not a period classification.
ColumnRole = Literal[
    "stub",
    "total",
    "relative",
    "label",
    "value",
    "unit",
    "note",
    "index",
    "unknown",
]
# Internal period-column classification. Not written to context.json.
ColumnKind = Literal["period", "total", "stub", "relative"]
RowKind = Literal["fact", "abstract", "index", "helper", "flag"]
BlockKind = Literal["timeline", "params", "key_value", "matrix"]
# Blocks whose columns are values, not a period axis. Timeline code must not
# read them as years.
VALUE_BLOCK_KINDS = frozenset({"params", "key_value", "matrix"})

SERIES_KINDS = frozenset({"period", "stub", "relative"})
STRUCTURAL_PERIOD_KEYS = frozenset({"total", "stub"})


def is_value_block(kind: str | None) -> bool:
    """True for a block that publishes value columns instead of a period axis."""
    return kind in VALUE_BLOCK_KINDS


def is_series_column(kind: str | None, period_key: str) -> bool:
    """A timeline value column, not a total or a stub."""
    return kind in SERIES_KINDS and period_key not in STRUCTURAL_PERIOD_KEYS


def published_row_key(
    sheet: str,
    row: int,
    block_id: str,
    value_col: int | None = None,
    *,
    label_col: int | None = None,
) -> str:
    """Context row key. A transposed line adds its value column.

    Several lines share the label row, so the column keeps their keys apart.
    A horizontal row that also belongs to another block adds its label column
    for the same reason. A row in one block keeps ``sheet|row|block``.
    """
    if value_col:
        return f"{sheet}|{row}|c{int(value_col)}|{block_id}"
    if label_col is not None:
        return f"{sheet}|{row}|c{int(label_col)}|{block_id}"
    return f"{sheet}|{row}|{block_id}"


def shared_horizontal_rows(blocks: list) -> set[int]:
    """Sheet rows that sit in two horizontal blocks at once."""
    counts: dict[int, int] = {}
    for block in blocks:
        seen: set[int] = set()
        for row in block.rows:
            if row.value_col or row.row in seen:
                continue
            seen.add(row.row)
            counts[row.row] = counts.get(row.row, 0) + 1
    return {row for row, count in counts.items() if count > 1}


class PeriodHit(BaseModel):
    # Shared from the classification cache, so callers cannot change it.
    model_config = ConfigDict(frozen=True)

    kind: ColumnKind
    period_key: str
    # Marker text after normalize_header (suffix letter or marker word).
    variant: str | None = None
    explicit_role: bool = False


class AxisHeader(BaseModel):
    col: int
    # Sheet row of a transposed period. Horizontal headers leave this empty.
    row: int | None = None
    text: str
    # Params columns only (value/unit/note/...). Period columns leave this empty.
    role: str | None = None
    kind: ColumnKind | None = None
    variant: str | None = Field(default=None, exclude=True)
    period_key: str
    explicit_role: bool = False
    hidden: bool = False

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("hidden"):
            data.pop("hidden", None)
        if data.get("role") is None:
            data.pop("role", None)
        if data.get("kind") is None:
            data.pop("kind", None)
        if data.get("row") is None:
            data.pop("row", None)
        return data


class Axis(BaseModel):
    id: str
    row: int
    headers: list[AxisHeader]


class AxisPeriod(BaseModel):
    col: int
    # Sheet row when the period runs down a column. Horizontal periods omit it.
    row: int | None = None
    text: str
    kind: ColumnKind = "period"
    variant: str | None = Field(default=None, exclude=True)
    period_key: str
    explicit_role: bool = False
    group_key: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    hidden: bool = False

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("hidden"):
            data.pop("hidden", None)
        if data.get("row") is None:
            data.pop("row", None)
        return data


class TimeAxis(BaseModel):
    """One period axis on a sheet. Tables reference it; they do not own a copy."""

    id: str
    grain: str | None = None
    header_row: int
    # Periods run down a column and line items run across.
    transposed: bool = False
    periods: list[AxisPeriod]
    # Ambiguous-marker warnings. Not a context-schema field. Empty notes are
    # omitted; a reused layout.json still carries a note that was raised.
    notes: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("notes"):
            data.pop("notes", None)
        if not data.get("transposed"):
            data.pop("transposed", None)
        return data


@dataclass(slots=True)
class RowCell:
    col: int
    role: ColumnRole
    header: str | None = None


@dataclass(slots=True)
class LayoutRow:
    row: int
    label: str
    parent_row: int | None = None
    indent: int = 0
    check_row: bool = False
    hidden: bool = False
    kind: RowKind = "fact"
    section_path: list[str] = Field(default_factory=list)
    label_col: int | None = None
    # Column of a transposed line item. Horizontal rows leave this empty.
    value_col: int | None = None
    cells: list[RowCell] = Field(default_factory=list)
    excluded_cols: list[int] = Field(default_factory=list)
    # A currency code is known but the stored amount's denomination is ambiguous.
    unresolved_scale: bool = False

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if data.get("value_col") is None:
            data.pop("value_col", None)
        if not data.get("excluded_cols"):
            data.pop("excluded_cols", None)
        if not data.get("unresolved_scale"):
            data.pop("unresolved_scale", None)
        return data


class Block(BaseModel):
    block_id: str
    label_col: int
    axis: Axis | None = None
    axis_ids: list[str] = Field(default_factory=list)
    # Published timeline ids, parallel to axis_ids. Local columns stay on axis_ids.
    timeline_ids: list[str] = Field(default_factory=list)
    rows: list[LayoutRow]
    kind: BlockKind = "timeline"
    # Internal evidence from the physical report header; two values conflict.
    report_units: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("report_units"):
            data.pop("report_units", None)
        return data


class SheetLayout(BaseModel):
    name: str
    hidden: bool = False
    axes: list[TimeAxis] = Field(default_factory=list)
    blocks: list[Block]
    # Coverage remarks. Empty on a sheet whose blocks are unchanged.
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_shared_calendars(self) -> Self:
        # Old layouts could alias a partial copy to an entire calendar.
        # A flattened projection cannot restore the separate calendar ids.
        # Reject it before the index and graph can disagree on ownership.
        by_id = {axis.id: axis for axis in self.axes}
        for block in self.blocks:
            ruler = block.axis
            if block.kind != "timeline" or not ruler or ruler.id in block.axis_ids:
                continue
            shared = [by_id[key] for key in block.axis_ids if key in by_id]
            if not shared:
                continue  # Both consumers use the embedded ruler alone.
            local = Counter((h.row, h.col, h.period_key) for h in ruler.headers)
            slots = Counter((p.row, p.col, p.period_key) for a in shared for p in a.periods)
            if local != slots:
                raise ValueError(f"Incompatible calendar for {block.block_id}, rebuild layout")
        return self

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("notes"):
            data.pop("notes", None)
        return data


class Layout(BaseModel):
    sheets: list[SheetLayout]
