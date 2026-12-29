"""Provenance of atomically replaced projection tables.

The HTTP and CLI job id is derived from the uploaded bytes. In-process
publishers are responsible for assigning a distinct id to each workbook.
This tag survives Arrow rewrites. It identifies the owning book, build inputs
and table. It does not authenticate writes by someone with access to the store.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path

_BOOK: ContextVar[tuple[str, str] | None] = ContextVar("parquet_book", default=None)
_TABLES = {
    "ir/cells.parquet", "ir/cell_edges.parquet", "graph/index.parquet", "graph/edges.parquet",
}


@contextmanager
def parquet_book(
    job_id: str, stages: dict[str, str], range_expand_cap: int, range_node_min_cells: int,
) -> Iterator[None]:
    # Session counters differ across readers of one shared compilation. Bind
    # a projection to the inputs that determine its contents, so an equivalent
    # rebuild stays byte-identical but a different expansion cannot be replayed.
    compile_key = f"{job_id}/{stages['compile']}/{range_expand_cap}/{range_node_min_cells}"
    token = _BOOK.set((compile_key, f"{compile_key}/{stages['layout']}/{stages['graph']}"))
    try:
        yield
    finally:
        _BOOK.reset(token)


def origin(path: Path) -> str | None:
    book = _BOOK.get()
    name = f"{path.parent.name}/{path.name}"
    if not book or name not in _TABLES:
        return None
    key = book[0] if path.parent.name == "ir" else book[1]
    return sha256(f"{key}/{name}".encode()).hexdigest()


def copy_metadata(path: Path) -> str:
    # Only the hex digest enters the COPY options.
    value = origin(path)
    return f"KV_METADATA {{fcb_origin: '{value}'}}, " if value else ""
