"""Local commit markers for the shared IR and its session projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq

from finance_context.store.fs import file_lock, write_json

COMPILE = "ir/compile.json"
STOPS = "ir/formula_stops.jsonl"
PRESENCE = "raw/cell_presence.parquet"
PROJECTION_VERSION = 3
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

    def digest(self) -> str:
        return _digest(self)

    def has_digest(self, expected: str) -> bool:
        try:
            return self.identity is not None and _digest(self) == expected
        except OSError:
            return False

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
        return self.has_digest(expected)

    @property
    def _revision(self) -> Path:
        return self.path.with_name(f".{self.path.name}.revision")

    def projection(self, stamp: dict, root: Path) -> bool:
        name = self.path.relative_to(root).as_posix()
        saved = stamp.get(name)
        if not self.identity or not isinstance(saved, list) or len(saved) != 5:
            return False
        current = list(self.identity)
        if saved == current:
            return True
        schema = stamp.get(name + ".schema")
        expected = stamp.get(name + ".sha256")
        if not schema or not expected or stamp.get("projection_version") != PROJECTION_VERSION:
            return self.published(stamp, root)
        # Keep the publication immutable for rebuild decisions. Each table
        # has its own checkpoint shared by readers, including other processes.
        receipt = self._revision
        try:
            prior = _latest(receipt)
            if prior.get("base") == saved and prior.get("identity") == current:
                return True
            with file_lock(receipt.with_suffix(".revision.lock")):
                if FileSnapshot.capture(self.path) != self:
                    return False
                prior = _latest(receipt)
                last = prior.get("identity")
                digest = _digest(self)
                if digest != expected:
                    # Without the last checkpoint, only the published bytes
                    # can re-establish the baseline after a partial restore.
                    if prior.get("base") != saved or not isinstance(last, list) or len(last) != 5:
                        return False
                    if current[:2] == last[:2]:
                        if digest != prior.get("sha256"):
                            return False
                    elif (
                        _schema(self) != schema
                        or _structure(self) != stamp.get(name + ".structure")
                    ):
                        return False
                # Even a byte-identical replacement becomes the reference
                # inode for the next request.
                _record(receipt, saved, current, digest)
                return True
        except (OSError, ValueError, pa.ArrowException):
            return False


def _record(receipt: Path, base: list, current: list, digest: str) -> None:
    write_json(receipt, {"base": base, "identity": current, "sha256": digest})
    # Publish the receipt last by identity. A partial restore or an interrupted
    # pair of writes must not make an older inode the reference for a new edit.
    write_json(receipt.with_suffix(".revision.head"), {
        "receipt": FileSnapshot.capture(receipt).identity,
    })


def _latest(receipt: Path) -> dict:
    return _checkpoint(
        FileSnapshot.capture(receipt), FileSnapshot.capture(receipt.with_suffix(".revision.head")),
    )


@lru_cache(maxsize=128)
def _checkpoint(receipt: FileSnapshot, head: FileSnapshot) -> dict:
    if not receipt.identity or not head.identity:
        return {}
    if read_stamp(head.path).get("receipt") != list(receipt.identity):
        return {}
    return read_stamp(receipt.path)


@lru_cache(maxsize=128)
def _structure(part: FileSnapshot) -> str:
    """Pin row membership, including multiplicity, independently of editable values."""
    digest = sha256()
    stopped = frozenset()
    if part.path.name == "cells.parquet":
        book = part.path.parents[1]
        stopped = stop_nodes(
            FileSnapshot.capture(book / COMPILE), FileSnapshot.capture(book / STOPS),
        )
    with pq.ParquetFile(part.path) as table:
        for batch in table.iter_batches(batch_size=8192, use_threads=False):
            # Decode every column before accepting a new revision, even on HEAD.
            batch.validate(full=True)
            if part.path.name == "index.parquet":
                rows = batch.select(["node_id", "node_type", "sheet", "addr", "row_key"])
            elif part.path.name == "cells.parquet":
                rows = batch.select(["sheet", "addr", "row", "col", "formula_raw", "unparsed"])
            else:
                rows = batch.select([
                    "source", "target", "kind", "range_ref", "unresolved", "truncated", "dangling",
                ])
            fields = rows.to_pydict()
            if "formula_raw" in fields:
                # Structural membership only. The reader also checks expressions
                # against its own committed graph before projecting a revision.
                fields["formula_raw"] = [bool(value) for value in fields["formula_raw"]]
            if "target" in fields:
                # Direct links can be retargeted. Preserve target presence and
                # the identity of compact ranges, including empty ones.
                fields["target"] = [
                    target if ":" in (ref or "").rsplit("!", 1)[-1] else bool(target)
                    for target, ref in zip(fields["target"], fields["range_ref"], strict=True)
                ]
            if stopped:
                fields["unparsed"] = [
                    flag or f"{sheet}!{addr}" in stopped
                    for flag, sheet, addr in zip(
                        fields["unparsed"], fields["sheet"], fields["addr"], strict=True,
                    )
                ]
            digest.update(json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode())
    if FileSnapshot.capture(part.path) != part:
        raise OSError("table changed during verification")
    return digest.hexdigest()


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
    for name in names:
        part = FileSnapshot.capture(root / name)
        if not part.published(stamp, root):
            return False
        # POST/CLI reuse can be the first reader of a byte-identical replacement.
        if stamp.get(name + ".schema") and not part.projection(stamp, root):
            return False
    return True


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


@lru_cache(maxsize=128)
def _legacy_xls(context: FileSnapshot) -> bool:
    # A partial restore may leave only the export, without source or owner.
    data = read_stamp(context.path).get("meta")
    return isinstance(data, dict) and str(data.get("source_filename")).lower().endswith(".xls")


def unverified_conversion(dest: Path, book: Path) -> bool:
    # A B0 conversion may have been adopted by mtime. Even matching job IDs
    # in all four documents do not establish which XLS supplied their values.
    return any(
        (root / name).is_file()
        for root in (dest, book) for name in ("source.xls", "source/conversion.json")
    ) or _legacy_xls(FileSnapshot.capture(dest / CONTEXT[0]))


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


@lru_cache(maxsize=16)
def stop_nodes(compile_stamp: FileSnapshot, stops: FileSnapshot) -> frozenset[str]:
    """A committed diagnostic remains evidence even if a cell flag was dropped."""
    if not stops.identity or not read_stamp(compile_stamp.path).get("stops_sha256"):
        return frozenset()
    if not valid_stops(compile_stamp, stops):
        raise ValueError("unverified formula diagnostics")
    nodes = set()
    with stops.path.open("rb") as stream:
        for line in stream:
            record = json.loads(line)
            if not isinstance(record, dict) or not record.get("sheet") or not record.get("addr"):
                raise ValueError("invalid formula diagnostic")
            nodes.add(f"{record['sheet']}!{record['addr']}")
    if FileSnapshot.capture(stops.path) != stops:
        raise OSError("diagnostics changed during verification")
    return frozenset(nodes)


def diagnostics_current(book: Path) -> bool:
    return valid_stops(FileSnapshot.capture(book / COMPILE), FileSnapshot.capture(book / STOPS))


def owns_publication(dest: Path, stamp: dict) -> bool:
    """Moving a complete directory also moves all its recorded file identities."""
    # A pre-v3 pipeline may have committed an unverified XLS conversion.
    # Standalone documents without a pipeline marker use _legacy_documents.
    if stamp.get("projection_version") != PROJECTION_VERSION:
        return False
    release = stamp.get("release")
    if not isinstance(release, str) or len(release) != 32 or any(
        c not in "0123456789abcdef" for c in release
    ):
        return False
    if dest.parent.name != "jobs":
        return True
    if stamp.get("session") != dest.parent.parent.name:
        return False
    if "job_id" in stamp:
        return stamp["job_id"] == dest.name
    # Older markers did not name their owner. Use a pinned JSON document.
    for name in (CONTEXT[0], GRAPH[0]):
        part = FileSnapshot.capture(dest / name)
        if part.published(stamp, dest):
            try:
                return _legacy_owner(part) == dest.name
            except (OSError, ValueError):
                return False
    return False


def job_matches(dest: Path, meta: dict) -> bool:
    """Visibility of a job and reuse of its result share one operation identity."""
    if dest.parent.name == "jobs" and (
        meta.get("job_id", dest.name) != dest.name
        or meta.get("session", dest.parent.parent.name) != dest.parent.parent.name
    ):
        return False
    if meta.get("status") != "succeeded":
        return True
    marker = dest / PUBLICATION
    if not marker.exists():
        return "release" not in meta  # Pre-marker job records.
    stamp = read_stamp(marker)
    if dest.parent.name == "jobs":
        if stamp.get("release") != meta.get("release"):
            return False
    elif stamp.get("job_id") != meta.get("job_id") or stamp.get("session") is not None:
        return False
    return (
        owns_publication(dest, stamp)
        and FileSnapshot.capture(dest / CONTEXT[0]).published(stamp, dest)
        and stamp.get("generation") == meta.get("generation")
        and stamp.get("source_filename") == meta.get("source_filename")
        and meta.get("content_sha256") in (None, stamp.get("source_sha256"))
    )


def next_generation(dest: Path, meta: dict | None) -> int:
    """A restored record from another job cannot advance our generation."""
    stamp = read_stamp(dest / PUBLICATION)
    published = stamp.get("generation") if owns_publication(dest, stamp) else None
    if not isinstance(published, int) or published < 0:
        published = None
    if published is not None and (not meta or not job_matches(dest, meta)):
        return published + 1
    try:
        previous = int((meta or {}).get("generation") or 0)
    except (TypeError, ValueError):
        previous = 0
    return max(previous, published or 0) + 1


def published_documents(dest: Path, *parts: FileSnapshot) -> bool:
    marker = dest / PUBLICATION
    if not marker.is_file():
        return _legacy_documents(dest, parts)
    stamp = read_stamp(marker)
    return owns_publication(dest, stamp) and all(part.published(stamp, dest) for part in parts)


SHARED = ("ir/cells.parquet", "ir/cell_edges.parquet", PRESENCE)


def commit_publication(
    dest: Path, book: Path, job_id: str, provenance: dict, outputs: dict,
    generation: int, source_filename: str | None,
) -> str:
    # compile.json is replaced last by compile_workbook. Its file identity
    # changes even across two runs with identical schemas and edge counts.
    # These identities were captured at the layout boundary. Recapturing
    # them here would legitimize files restored between render and commit.
    parts = dict(provenance)
    parts.update(outputs)
    if set(outputs) != set(GRAPH + CONTEXT) or not all(parts.values()):
        raise FileNotFoundError("incomplete publication")
    if not diagnostics_current(book):
        raise ValueError("invalid formula diagnostics")
    parts["generation"] = generation
    parts["source_filename"] = source_filename
    parts["release"] = uuid4().hex
    parts["job_id"] = job_id
    parts["session"] = dest.parent.parent.name if dest.parent.name == "jobs" else None
    parts["colocated"] = book == dest
    parts["projection_version"] = PROJECTION_VERSION
    for root, names in ((book, SHARED), (dest, GRAPH + CONTEXT)):
        for name in names:
            part = FileSnapshot(root / name, tuple(parts[name]))
            parts[name + ".sha256"] = _digest(part)
            if name.endswith(".parquet"):
                parts[name + ".schema"] = _schema(part)
                if parts[name + ".schema"]:
                    saved = parts[name]
                    parts[name + ".structure"] = _structure(part)
                    _record(part._revision, saved, saved, parts[name + ".sha256"])
    if (
        identities(dest, GRAPH + CONTEXT) != outputs
        or not matches(parts, book, (COMPILE, LAYOUT, *SHARED))
        or not diagnostics_current(book)
    ):
        raise ValueError("inputs changed before publication")
    write_json(dest / PUBLICATION, parts)
    return parts["release"]
