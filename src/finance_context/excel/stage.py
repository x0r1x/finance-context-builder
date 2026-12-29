from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq

from finance_context.excel.models import WorkbookMeta
from finance_context.excel.ooxml import parse_ooxml, parse_ooxml_columns
from finance_context.excel.zip_guard import open_xlsx_zip
from finance_context.settings import Settings
from finance_context.store.duckdb_io import DuckDBBatch
from finance_context.store.fs import (
    RAW_CELL_TYPES,
    write_cells_parquet,
    write_json,
    write_parquet,
)

PRESENCE_COLUMNS = (
    ("sheet", "VARCHAR"),
    ("addr", "VARCHAR"),
    ("presence", "VARCHAR"),
    ("row_end", "INTEGER"),
)


# A shared member is materialized in raw, before formula IR is compiled.
# Bump this when the text produced by shift_formula changes.
_SHARED_FORMULA_VERSION = "qualified-axes-1"


def shared_formulas_need_reparse(cells: pq.ParquetFile, meta: Path) -> bool:
    """An older writer is harmless if it never expanded a shared formula."""
    try:
        data = json.loads(meta.read_bytes())
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    if data.get("shared_formula_version") == _SHARED_FORMULA_VERSION:
        return False
    # Check all row groups using only the footer. Without proof that shared_si
    # is entirely null, regenerate from the source instead of using stale text.
    if "shared_si" not in cells.schema.names:
        return True
    index = cells.schema.names.index("shared_si")
    for i in range(cells.num_row_groups):
        group = cells.metadata.row_group(i)
        stats = group.column(index).statistics
        if stats is None or stats.null_count != group.num_rows:
            return True
    return False


def parse_workbook(
    source: Path, dest_dir: Path, settings: Settings | None = None
) -> WorkbookMeta:
    chosen = settings if isinstance(settings, Settings) else Settings()
    zf = open_xlsx_zip(source, streaming=chosen.parse_streaming)
    if chosen.parse_streaming:
        cells_path = dest_dir / "raw" / "cells.parquet"
        presence_path = dest_dir / "raw" / "cell_presence.parquet"
        cells = DuckDBBatch(Path(str(cells_path) + ".build.duckdb"), RAW_CELL_TYPES)
        presence = DuckDBBatch(Path(str(presence_path) + ".build.duckdb"), PRESENCE_COLUMNS)
        try:
            try:
                meta = parse_ooxml_columns(zf, cells, presence)
            finally:
                zf.close()
            # One row group is held whole under duckdb_memory_limit while it is
            # written, so a large book is split like the IR parquet.
            cells.finish(cells_path, chosen.parquet_row_group_rows)
            presence.finish(presence_path, chosen.parquet_row_group_rows)
        except Exception:
            cells.abort()
            presence.abort()
            raise
    else:
        try:
            cells, meta, presence_rows = parse_ooxml(zf)
        finally:
            zf.close()
        write_cells_parquet(
            dest_dir / "raw" / "cells.parquet",
            [cell.model_dump() for cell in cells],
        )
        write_parquet(
            dest_dir / "raw" / "cell_presence.parquet",
            PRESENCE_COLUMNS,
            [
                (row.sheet, row.addr, row.presence, row.row_end)
                for row in presence_rows
            ],
            row_group_rows=0,
        )
    write_json(
        dest_dir / "raw" / "workbook.json",
        {**meta.model_dump(mode="json"), "shared_formula_version": _SHARED_FORMULA_VERSION},
        stream=chosen.json_stream,
    )
    return meta
