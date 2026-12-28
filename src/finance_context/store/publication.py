"""Local commit markers for the shared IR and its session projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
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
        name = self.path.relative_to(dest).as_posix()
        saved = stamp.get(name)
        if self.identity is None or not isinstance(saved, list):
            return False
        if saved == list(self.identity):
            return True
        # The renderer and Parquet writers may atomically restore identical
        # bytes. Generation fences (compile, layout) never use a digest.
        expected = stamp.get(name + ".sha256")
        replaceable = name == "context/context.md" or name.endswith(".parquet")
        if not expected or len(saved) != 5 or saved[2] != self.identity[2]:
            return False
        if not replaceable and saved[:2] != list(self.identity[:2]):
            return False
        try:
            return _digest(self) == expected
        except OSError:
            return False

    def projection(self, stamp: dict, root: Path) -> bool:
        if self.published(stamp, root):
            return True
        # The existing projection API supports atomic table revisions. Only a
        # new file with the original owner, table role and schema can qualify.
        # An in-place edit must always pass the byte comparison above.
        name = self.path.relative_to(root).as_posix()
        saved = stamp.get(name)
        if not self.identity or not isinstance(saved, list) or len(saved) != 5:
            return False
        if saved[:2] == list(self.identity[:2]):
            return False
        expected = stamp.get(name + ".schema")
        try:
            return bool(expected) and _schema(self) == expected
        except (OSError, ValueError):
            return False


@lru_cache(maxsize=128)
def _schema(part: FileSnapshot) -> str | None:
    schema = pq.read_schema(part.path)
    if not (schema.metadata or {}).get(b"fcb_origin"):
        return None
    if FileSnapshot.capture(part.path) != part:
        raise OSError("table changed during verification")
    return sha256(schema.serialize()).hexdigest()


@lru_cache(maxsize=128)
def _digest(part: FileSnapshot) -> str:
    """Cache only the digest, keyed by path and full stat including ctime."""
    with part.path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    if FileSnapshot.capture(part.path) != part:
        raise OSError("document changed during verification")
    return digest


def identities(root: Path, names: tuple[str, ...]) -> dict:
    return {name: list(FileSnapshot.capture(root / name).identity or ()) for name in names}


def matches(stamp: dict, root: Path, names: tuple[str, ...]) -> bool:
    return all(FileSnapshot.capture(root / name).published(stamp, root) for name in names)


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
    shared = ("ir/cells.parquet", "ir/cell_edges.parquet")
    parts = identities(book, (COMPILE, LAYOUT, *shared))
    parts.update(identities(dest, GRAPH + CONTEXT))
    if not all(parts.values()):
        raise FileNotFoundError("incomplete publication")
    for root, names in ((book, shared), (dest, GRAPH + CONTEXT)):
        for name in names:
            part = FileSnapshot(root / name, tuple(parts[name]))
            parts[name + ".sha256"] = _digest(part)
            if name.endswith(".parquet"):
                parts[name + ".schema"] = _schema(part)
    write_json(dest / PUBLICATION, parts)
