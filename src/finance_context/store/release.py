"""Commit a local file set once, then read only verified private copies."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from uuid import uuid4

from finance_context.store.fs import write_json
from finance_context.store.receipt import (
    _CACHE,
    _LOCAL,
    _RELEASE,
    _SHARED,
    CONVERSION,
    digest,
    readable,
)

MANIFEST = "meta/read-set.json"
_SESSION_FILES = (
    *_LOCAL, _RELEASE, "context/context.md", "graph/graph.md", "meta/meta.json",
    "ir/cells.parquet",
)
_BOOK_FILES = (*_SHARED, _CACHE, CONVERSION, "source/source.xlsx", "source.xls")


def _files(dest: Path, book: Path) -> dict[str, Path]:
    return {
        f"{area}/{name}": root / name
        for area, root, names in (
            ("session", dest, _SESSION_FILES), ("book", book, _BOOK_FILES),
        )
        for name in names if (root / name).is_file()
    }


def _scope(dest: Path) -> str:
    return hashlib.sha256(str(dest.resolve()).encode()).hexdigest()


def seal(dest: Path, book: Path, publisher: str) -> None:
    """Only the writer may certify a set, never an opportunistic read or reuse."""
    files = {key: digest(path) for key, path in _files(dest, book).items()}
    write_json(dest / MANIFEST, {
        "format": "local-1", "edition": uuid4().hex, "scope": _scope(dest),
        "publisher": publisher, "files": files,
    }, stream=False)


def capture(
    dest: Path, book: Path, copy: Path, shared: Path, publisher: str, range_limit: int,
    expected: str | None,
) -> str:
    """The manifest fixes every allowed path, including absence of optional inputs."""
    from finance_context.app.ids import job_id_for

    marker = dest / MANIFEST
    data = marker.read_bytes()
    record = json.loads(data)
    token = hashlib.sha256(data + b":" + str(range_limit).encode()).hexdigest()
    if (
        (expected is not None and token != expected)
        or not isinstance(record, dict) or record.get("format") != "local-1"
        or record.get("scope") != _scope(dest) or record.get("publisher") != publisher
        or not isinstance(record.get("edition"), str) or not record["edition"]
    ):
        raise ValueError("wrong publication")
    source = _files(dest, book)
    entries = record.get("files")
    if not isinstance(entries, dict) or source.keys() != entries.keys():
        raise ValueError("incomplete publication")
    for key, path in source.items():
        area, name = key.split("/", 1)
        target = (copy if area == "session" else shared) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        if digest(target) != entries[key]:
            raise ValueError("changed artifact")
    meta = json.loads((copy / "meta/meta.json").read_bytes())
    original = entries.get("book/source.xls", entries.get("book/source/source.xlsx"))
    if (
        not isinstance(original, str) or job_id_for(original) != dest.name
        or not isinstance(meta, dict) or meta.get("job_id") != dest.name
        or meta.get("status") not in ("succeeded", "degraded", "needs_input")
        or meta.get("content_sha256") != original or meta.get("publisher") != publisher
        or not readable(copy, shared, summary=True) or marker.read_bytes() != data
    ):
        raise ValueError("unconfirmed publication")
    return token
