from __future__ import annotations

import hashlib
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
_SHARED_FORMULA_VERSION = "shared-refs-3"
_NAME_SCOPE_VERSION = 1


def _may_have_shared_formulas(cells: pq.ParquetFile) -> bool:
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


def _cells_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def shared_formulas_need_reparse(cells: pq.ParquetFile, raw: Path) -> bool:
    """The shift version applies only to the table written by that parser."""
    try:
        data = json.loads((raw / "workbook.json").read_bytes())
        if not isinstance(data, dict):
            return True
        # Old readers silently promoted malformed local names to workbook
        # scope. The original localSheetId cannot be recovered from that JSON.
        if data.get("defined_names") and data.get("name_scope_version") != _NAME_SCOPE_VERSION:
            return True
        if "shared_formula_cells_sha256" not in data:
            return _may_have_shared_formulas(cells)
        return (
            data.get("shared_formula_version") != _SHARED_FORMULA_VERSION
            or data["shared_formula_cells_sha256"] != _cells_digest(raw / "cells.parquet")
        )
    except (OSError, ValueError):
        return True


def parse_workbook(
    source: Path, dest_dir: Path, settings: Settings | None = None
) -> WorkbookMeta:
    chosen = settings if isinstance(settings, Settings) else Settings()
    zf = open_xlsx_zip(source, streaming=chosen.parse_streaming)
    cells_path = dest_dir / "raw" / "cells.parquet"
    if chosen.parse_streaming:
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
            cells_path,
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
    payload = meta.model_dump(mode="json")
    payload["shared_formula_version"] = _SHARED_FORMULA_VERSION
    payload["name_scope_version"] = _NAME_SCOPE_VERSION
    with pq.ParquetFile(cells_path) as table:
        if _may_have_shared_formulas(table):
            payload["shared_formula_cells_sha256"] = _cells_digest(cells_path)
    write_json(
        dest_dir / "raw" / "workbook.json",
        payload,
        stream=chosen.json_stream,
    )
    return meta
