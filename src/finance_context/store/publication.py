"""Local commit markers for the shared IR and its session projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

import pyarrow.parquet as pq

from finance_context.store.fs import write_json

COMPILE = "ir/compile.json"
LAYOUT = "layout/layout.json"
PUBLICATION = "meta/publication.json"
GRAPH = ("graph/graph.json", "graph/graph.md", "graph/index.parquet", "graph/edges.parquet")
CONTEXT = ("context/context.json", "context/context.md")


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    path: Path
    identity: tuple[int, ...] | None

    @classmethod
    def capture(cls, path: Path) -> FileSnapshot:
        try:
            stat = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return cls(path, None)
        if not S_ISREG(stat.st_mode):
            return cls(path, None)
        # Inode and change time catch replacement even at equal length and mtime.
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        return cls(path, identity)

    def published(self, stamp: dict, dest: Path) -> bool:
        # JSON is published by rename. A timestamp-only touch does not
        # change its generation, but still invalidates the HTTP validator.
        saved = stamp.get(self.path.relative_to(dest).as_posix())
        return (
            self.identity is not None and isinstance(saved, list)
            and saved[:3] == list(self.identity[:3])
        )


def identities(root: Path, names: tuple[str, ...]) -> dict:
    return {name: list(FileSnapshot.capture(root / name).identity or ()) for name in names}


def matches(stamp: dict, root: Path, names: tuple[str, ...]) -> bool:
    parts = identities(root, names)
    return all(value and stamp.get(name) == value for name, value in parts.items())


def read_stamp(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def published_documents(dest: Path, *parts: FileSnapshot) -> bool:
    marker = dest / PUBLICATION
    if not marker.is_file():
        # Older standalone documents have no pipeline stage metadata.
        return "stages" not in read_stamp(dest / "meta/meta.json")
    stamp = read_stamp(marker)
    return all(part.published(stamp, dest) for part in parts)


def commit_publication(dest: Path, book: Path) -> None:
    # compile.json is replaced last by compile_workbook. Its file identity
    # changes even across two runs with identical schemas and edge counts.
    parts = identities(book, (COMPILE, LAYOUT, "ir/cells.parquet"))
    parts.update(identities(dest, GRAPH + CONTEXT))
    if not all(parts.values()):
        raise FileNotFoundError("incomplete publication")
    write_json(dest / PUBLICATION, parts)


def valid_columns(path: Path, names: set[str]) -> bool:
    try:
        return names.issubset(pq.read_schema(path).names)
    except (OSError, ValueError):
        return False
