"""Evidence tied to the actual local bytes. Conversion, cache and session are
committed separately, under the existing writer locks.
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from finance_context.store.fs import write_json

CONVERSION = "source/conversion.json"
_CACHE = "raw/xls-inputs.json"
_RELEASE = "meta/xls-report.json"
_SHARED = (
    "raw/workbook.json", "raw/cells.parquet", "raw/cell_presence.parquet",
    "ir/cells.parquet", "ir/cell_edges.parquet", "ir/edges.parquet",
    "ir/compile.json", "layout/layout.json",
)
_LOCAL = ("context/context.json", "graph/graph.json", "graph/edges.parquet", "graph/index.parquet")


def _job_id(digest: str) -> str:
    # app also exposes Pipeline, which imports the converter during startup.
    from finance_context.app.ids import job_id_for

    return job_id_for(digest)


def revision(path: Path) -> tuple[int, ...]:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@lru_cache(maxsize=512)
def _digest(path: Path, version: tuple[int, ...]) -> str:
    with path.open("rb") as stream:
        result = hashlib.file_digest(stream, "sha256").hexdigest()
    if revision(path) != version:
        raise OSError("file changed during validation")
    return result


def digest(path: Path) -> str:
    return _digest(path, revision(path))


def _record(path: Path) -> dict:
    obj = json.loads(path.read_bytes())
    if not isinstance(obj, dict):
        raise ValueError("invalid receipt")
    return obj


def conversion(book: Path) -> dict:
    return {"version": 1, "xls": digest(book / "source.xls"),
            "xlsx": digest(book / "source/source.xlsx")}


def converted(book: Path) -> bool:
    try:
        return _record(book / CONVERSION) == conversion(book)
    except (OSError, ValueError):
        return False


def _cache(book: Path) -> dict:
    return conversion(book) | {name: digest(book / name) for name in _SHARED}


def cache_current(book: Path) -> bool:
    try:
        return converted(book) and _record(book / _CACHE) == _cache(book)
    except (OSError, ValueError):
        return False


def _release(dest: Path, book: Path) -> dict:
    return {"job": dest.name, "cache": digest(book / _CACHE),
            "documents": {name: digest(dest / name) for name in _LOCAL}}


def commit_xls(dest: Path, book: Path) -> None:
    if not converted(book):
        raise OSError("unconfirmed workbook conversion")
    write_json(book / _CACHE, _cache(book), stream=False)
    write_json(dest / _RELEASE, _release(dest, book), stream=False)


def xls_ready(dest: Path, book: Path) -> bool:
    try:
        return (cache_current(book)
                and _job_id(digest(book / "source.xls")) == dest.name
                and _record(dest / _RELEASE) == _release(dest, book))
    except (OSError, ValueError):
        return False


def _value_inputs(row: dict, width: int | None = None) -> bool:
    """A derived value needs a raw slot on this row's own period axis."""
    values = row.get("values", [])
    if not isinstance(values, list) or (width is not None and values and len(values) != width):
        return False
    statuses = row.get("value_statuses", [])
    normalized = row.get("normalized_values", [])
    for vector in (statuses, normalized):
        if not isinstance(vector, list) or (vector and len(vector) != len(values)):
            return False
    for i, value in enumerate(values):
        if value is not None and not isinstance(value, str):
            return False
        if statuses and statuses[i] in ("empty", "not_applicable"):
            if normalized and normalized[i] is not None:
                return False
        if not value:
            if normalized and normalized[i] is not None:
                return False
            if statuses and statuses[i] in ("cached", "zero_explicit"):
                return False
    return row.get("numeric_summary") is None or any(v not in (None, "") for v in values)


def _parameter_inputs(block: dict, row: dict, periods: list, series: list) -> bool:
    """With no matching series the observations reader uses the cell cache."""
    if block.get("kind") not in ("params", "key_value", "matrix"):
        return True
    allowed = block.get("axis_ids", [])
    if not isinstance(allowed, list):
        return False
    for item in series:
        if item["axis_id"] == block.get("block_id") or item["axis_id"] in allowed:
            return _value_inputs(item, len(periods))
    normalized = row.get("normalized_values", [])
    if not normalized:
        return True
    cells = row.get("cells", [])
    if not isinstance(cells, list):
        return False
    for cell in cells:
        if not isinstance(cell, dict):
            return False
        if cell.get("role") not in ("value", "unknown"):
            continue
        for index, period in enumerate(periods):
            if isinstance(period, dict) and period.get("col") == cell.get("col"):
                if index < len(normalized) and normalized[index] is not None:
                    if cell.get("cached_value") in (None, ""):
                        return False
                break
    return True


@lru_cache(maxsize=128)
def _valid_json(
    path: Path, version: tuple[int, ...], job: str, summary: bool, source: str | None,
) -> bool:
    doc = _record(path)
    if revision(path) != version:
        return False
    if summary:
        return doc.get("job_id") == job and all(
            type(doc.get(k)) is int and doc[k] >= 0 for k in ("nodes", "edges")
        )
    meta = doc.get("meta")
    if not isinstance(meta, dict) or meta.get("job_id") != job:
        return False
    # An upload cannot become a standalone report by losing its book.
    claimed = meta.get("content_sha256")
    if isinstance(claimed, str) and _job_id(claimed) == job and source != claimed:
        return False
    axes = doc.get("axes", [])
    if not isinstance(axes, list):
        return False
    by_id = {a["id"]: a["periods"] for a in axes if isinstance(a, dict)
             and isinstance(a.get("id"), str) and isinstance(a.get("periods"), list)}
    blocks = doc.get("blocks")
    if not isinstance(blocks, list):
        return False
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("rows"), list):
            return False
        periods = block.get("periods", [])
        if not isinstance(periods, list):
            return False
        for row in block["rows"]:
            if not isinstance(row, dict):
                return False
            series = row.get("series", [])
            if not isinstance(series, list):
                return False
            if not _value_inputs(row, None if series else len(periods)):
                return False
            for part in series:
                if not isinstance(part, dict) or not isinstance(part.get("axis_id"), str):
                    return False
                axis = by_id.get(part["axis_id"], periods)
                if not _value_inputs(part, len(axis)):
                    return False
            if not _parameter_inputs(block, row, periods, series):
                return False
    return True


def readable(dest: Path, book: Path, *, summary: bool = False) -> bool:
    """Check prerequisites before serving a document or accepting a validator."""
    try:
        source = book / "source/source.xlsx"
        if any(p.exists() for p in (book / "source.xls", book / CONVERSION,
                                    book / _CACHE, dest / _RELEASE)):
            if not xls_ready(dest, book):
                return False
            source = book / "source.xls"
        original = digest(source) if source.is_file() else None
        context = dest / "context/context.json"
        if not _valid_json(context, revision(context), dest.name, False, original):
            return False
        if summary:
            graph = dest / "graph/graph.json"
            return _valid_json(graph, revision(graph), dest.name, True, None)
        return True
    except (OSError, ValueError):
        return False
