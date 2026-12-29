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
STOPS = "ir/formula_stops.jsonl"
PRESENCE = "raw/cell_presence.parquet"
PROJECTION_VERSION = 2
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
        # new file with the original build inputs, role and schema can qualify.
        # An in-place edit must always pass the byte comparison above.
        name = self.path.relative_to(root).as_posix()
        saved = stamp.get(name)
        if not self.identity or not isinstance(saved, list) or len(saved) != 5:
            return False
        if saved[:2] == list(self.identity[:2]):
            return False
        if stamp.get("projection_version") != PROJECTION_VERSION:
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


@lru_cache(maxsize=128)
def _legacy_owner(part: FileSnapshot) -> str | None:
    """Read the embedded identity once per revision of a standalone export."""
    if part.path.suffix == ".md":
        with part.path.open("rb") as stream:
            for line in stream.read(1024).splitlines()[:6]:
                if line.startswith(b"- Job: "):
                    return line.removeprefix(b"- Job: ").strip(b"`").decode()
        return None  # Early standalone Markdown had no Job header.
    data = json.loads(part.path.read_bytes())
    if not isinstance(data, dict):
        return ""
    if not data and part.path.name == "graph.json":
        return None  # A legacy report may include an empty graph placeholder.
    if part.path.name == "context.json":
        data = data.get("meta")
        if not isinstance(data, dict):
            return ""
    return data.get("job_id") or ""


def _legacy_documents(dest: Path, parts: tuple[FileSnapshot, ...]) -> bool:
    meta = read_stamp(dest / "meta/meta.json")
    if dest.parent.name != "jobs":
        # Direct trace_graph callers may have just an IR in an arbitrary path.
        return "stages" not in meta
    if meta.get("job_id", dest.name) != dest.name:
        return False
    context = FileSnapshot.capture(dest / CONTEXT[0])
    graph = FileSnapshot.capture(dest / GRAPH[0])
    try:
        # A table carrying our provenance tag requires a commit marker even
        # when meta.json was lost too. Older pipelines had stages but no tag.
        index = FileSnapshot.capture(dest / "graph/index.parquet")
        if index.identity:
            if _schema(index) is not None:
                return False
        elif "stages" in meta:
            return False
        if not context.identity and not graph.identity:
            # During legacy invalidation a direct trace can still use the
            # raw edges. There is no document or label to resolve in this case.
            return meta.get("job_id") == dest.name and not any(p.identity for p in parts)
        if not context.identity or _legacy_owner(context) != dest.name:
            return False
        placeholder = graph.identity and _legacy_owner(graph) is None
        if graph.identity and not placeholder and _legacy_owner(graph) != dest.name:
            return False
        for part in parts:
            if part.path.suffix == ".md" and _legacy_owner(part) != dest.name:
                if part.path.name != "graph.md" or not placeholder or _legacy_owner(part):
                    return False
        return True
    except (OSError, ValueError):
        return False


@lru_cache(maxsize=128)
def valid_stops(compile_stamp: FileSnapshot, stops: FileSnapshot) -> bool:
    """Legacy compilers omit the key. Explicit null commits the absence of a file."""
    fields = read_stamp(compile_stamp.path)
    if "stops_sha256" not in fields:
        return bool(fields)
    expected = fields["stops_sha256"]
    if expected is None:
        return stops.identity is None
    try:
        return bool(stops.identity) and _digest(stops) == expected
    except OSError:
        return False


def diagnostics_current(book: Path) -> bool:
    return valid_stops(FileSnapshot.capture(book / COMPILE), FileSnapshot.capture(book / STOPS))


def published_documents(dest: Path, *parts: FileSnapshot) -> bool:
    marker = dest / PUBLICATION
    if not marker.is_file():
        return _legacy_documents(dest, parts)
    stamp = read_stamp(marker)
    return all(part.published(stamp, dest) for part in parts)


def commit_publication(dest: Path, book: Path) -> None:
    # compile.json is replaced last by compile_workbook. Its file identity
    # changes even across two runs with identical schemas and edge counts.
    shared = ("ir/cells.parquet", "ir/cell_edges.parquet", PRESENCE)
    parts = identities(book, (COMPILE, LAYOUT, *shared))
    parts.update(identities(dest, GRAPH + CONTEXT))
    if not all(parts.values()) or not diagnostics_current(book):
        raise FileNotFoundError("incomplete publication")
    parts["projection_version"] = PROJECTION_VERSION
    for root, names in ((book, shared), (dest, GRAPH + CONTEXT)):
        for name in names:
            part = FileSnapshot(root / name, tuple(parts[name]))
            parts[name + ".sha256"] = _digest(part)
            if name.endswith(".parquet"):
                parts[name + ".schema"] = _schema(part)
    write_json(dest / PUBLICATION, parts)
