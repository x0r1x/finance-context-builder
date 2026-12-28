"""Provenance of atomically replaced projection tables.

The HTTP and CLI job id is derived from the uploaded bytes. In-process
publishers are responsible for assigning a distinct id to each workbook.
This tag survives Arrow rewrites. It identifies the owning book and table,
and does not authenticate writes by someone with access to the data store.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path

_BOOK: ContextVar[str | None] = ContextVar("parquet_book", default=None)
_TABLES = {
    "ir/cells.parquet", "ir/cell_edges.parquet", "graph/index.parquet", "graph/edges.parquet",
}


@contextmanager
def parquet_book(job_id: str) -> Iterator[None]:
    token = _BOOK.set(job_id)
    try:
        yield
    finally:
        _BOOK.reset(token)


def origin(path: Path) -> str | None:
    book = _BOOK.get()
    name = f"{path.parent.name}/{path.name}"
    if not book or name not in _TABLES:
        return None
    return sha256(f"{book}/{name}".encode()).hexdigest()


def copy_metadata(path: Path) -> str:
    # Only the hex digest enters the COPY options.
    value = origin(path)
    return f"KV_METADATA {{fcb_origin: '{value}'}}, " if value else ""
