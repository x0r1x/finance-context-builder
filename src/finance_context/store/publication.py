"""Local commit markers for the shared IR and its session projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4
from zipfile import is_zipfile

import pyarrow as pa
import pyarrow.parquet as pq

from finance_context.store.fs import file_lock, write_json
from finance_context.store.paths import job_id_for, job_session, shared_book_dir
from finance_context.store.read_view import identity, open_inputs, read_path, verify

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
        return cls(path, identity(stat))

    def read_bytes(self) -> bytes:
        try:
            with self.path.open("rb") as stream:
                verify(self, stream.fileno())
                data = stream.read()
                verify(self, stream.fileno())
                return data
        except OSError as exc:
            raise OSError("input changed during read") from exc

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
    if read_stamp(head).get("receipt") != list(receipt.identity):
        return {}
    return read_stamp(receipt)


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
    with open_inputs(part), pq.ParquetFile(read_path(part.path)) as table:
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
    with open_inputs(part):
        schema = pq.read_schema(read_path(part.path))
    if not (schema.metadata or {}).get(b"fcb_origin"):
        return None
    if FileSnapshot.capture(part.path) != part:
        raise OSError("table changed during verification")
    return sha256(schema.serialize()).hexdigest()


@lru_cache(maxsize=128)
def _digest(part: FileSnapshot) -> str:
    """Cache only the digest, keyed by path and full stat including ctime."""
    with part.path.open("rb") as stream:
        verify(part, stream.fileno())
        digest = file_digest(stream, "sha256").hexdigest()
        verify(part, stream.fileno())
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


def read_stamp(path: Path | FileSnapshot) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=128)
def _legacy_owner(part: FileSnapshot, *, summary: bool = False) -> str | None:
    """Read the embedded identity once per revision of a standalone export."""
    if part.path.suffix == ".md":
        with part.path.open("rb") as stream:
            verify(part, stream.fileno())
            for line in stream.read(1024).splitlines()[:6]:
                if line.startswith(b"- Job: "):
                    return line.removeprefix(b"- Job: ").strip(b"`").decode()
        return None  # Early standalone Markdown had no Job header.
    data = json.loads(part.read_bytes())
    if not isinstance(data, dict):
        return ""
    if not data and part.path.name == "graph.json":
        return None  # A legacy report may include an empty graph placeholder.
    if summary:
        # Model defaults are not measurements. Preserve explicit zero counts.
        for field in ("nodes", "edges"):
            count = data.get(field)
            if type(count) is not int or count < 0:
                return ""
    if part.path.name == "context.json":
        if not _direct_values(data):
            return ""
        data = data.get("meta")
        if not isinstance(data, dict):
            return ""
    return data.get("job_id") or ""


@lru_cache(maxsize=128)
def _original_zip(part: FileSnapshot, job_id: str) -> bool:
    # A restored OLE file can have the correct digest even at the ZIP path.
    if job_id_for(part.digest()) != job_id:
        return False
    with open_inputs(part), read_path(part.path).open("rb") as stream:
        return stream.read(4) == b"PK\x03\x04" and is_zipfile(stream)


@dataclass(frozen=True, slots=True)
class LegacySources:
    upload: bool
    evidence: tuple[FileSnapshot, ...]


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
        if not value:
            if normalized and normalized[i] is not None:
                return False
            if statuses and statuses[i] in ("cached", "zero_explicit"):
                return False
    return row.get("numeric_summary") is None or any(v not in (None, "") for v in values)


def _inline_block(block: dict) -> bool:
    """A row must resolve its values locally, even after all axis IDs are lost."""
    if not isinstance(block, dict) or block.get("axis_ids"):
        return False
    periods, rows = block.get("periods"), block.get("rows")
    if not isinstance(rows, list) or not isinstance(periods, list):
        return False
    if not all(isinstance(p, dict) and p.get("col") and p.get("period_key") for p in periods):
        return False
    for row in rows:
        if not isinstance(row, dict) or row.get("series"):
            return False
        if not _value_inputs(row, len(periods)):
            return False
    return True


@lru_cache(maxsize=128)
def _early_context(context: FileSnapshot, *, receipt: bool) -> bool:
    """Recognize the self-contained format, independently of missing sidecars."""
    report = json.loads(context.read_bytes())
    if receipt and report == {}:
        return True  # Empty pre-stage completion receipt, POST only.
    if not isinstance(report, dict) or set(report) != {"meta", "workbook", "blocks"}:
        return False
    blocks = report["blocks"]
    return (
        report["meta"] == {
            "job_id": context.path.parents[1].name, "stage": "done", "status": "succeeded",
        }
        and isinstance(report["workbook"], dict) and isinstance(blocks, list)
        and all(_inline_block(block) for block in blocks)
    )


def _pipeline_files(dest: Path, book: Path) -> tuple[FileSnapshot, ...]:
    paths = [dest / PUBLICATION, dest / "owner.json"]
    for root in {book, dest}:
        paths.extend(root / name for name in (
            "stages.json", "source.xls", "source/conversion.json", "raw/workbook.json",
            "raw/inputs.json", "layout/inputs.json", COMPILE, LAYOUT, "ir/edges.parquet",
        ))
        for name in (*GRAPH[2:], *SHARED, "raw/cells.parquet"):
            path = root / name
            revision = path.with_name(f".{path.name}.revision")
            paths.extend((path, revision, revision.with_suffix(".revision.head")))
    return tuple(FileSnapshot.capture(path) for path in paths)


def pre_stage_evidence(
    dest: Path, book: Path, *, receipt: bool = False,
) -> tuple[FileSnapshot, ...] | None:
    """The original standalone format predates pipeline tables and stage receipts.

    The renderer may refresh context.md on read. Its stamp alone cannot
    identify a pipeline, but the original graph Markdown has no job header.
    """
    parts = _pipeline_files(dest, book)
    if any(part.identity for part in parts):
        return None
    graph, markdown = (FileSnapshot.capture(dest / name) for name in GRAPH[:2])
    context = FileSnapshot.capture(dest / CONTEXT[0])
    try:
        if not context.identity or not _early_context(context, receipt=receipt):
            return None
        if not graph.identity or _legacy_owner(graph) is not None:
            return None
        if markdown.identity and _legacy_owner(markdown) is not None:
            return None
    except (OSError, ValueError):
        return None
    return (*parts, context, graph, markdown)


def _direct_values(report: dict) -> bool:
    """A direct publisher can retain the row and each series separately."""
    blocks = report.get("blocks", [])
    if not isinstance(blocks, list):
        return False
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("rows", []), list):
            return False
        for row in block.get("rows", []):
            if not isinstance(row, dict) or not _value_inputs(row):
                return False
            series = row.get("series", [])
            if not isinstance(series, list) or not all(
                isinstance(item, dict) and _value_inputs(item) for item in series
            ):
                return False
    return True


@lru_cache(maxsize=128)
def _unversioned_report(
    context: FileSnapshot, record: FileSnapshot, job_id: str,
) -> LegacySources | None:
    """Require a recognizable direct publisher, even after loss of an entire book."""
    meta = read_stamp(record)
    if any(k in meta for k in ("generation", "publisher", "stages", "build_commit")):
        return None
    report = read_stamp(context)
    embedded = report.get("meta")
    if context.identity:
        if not isinstance(embedded, dict) or embedded.get("job_id") != job_id:
            return None
    # Direct publishers assigned their own ids. Their mutable ETag record
    # can differ from the document. Neither digest may identify an upload.
    # During invalidation the record alone can still identify a raw trace.
    if meta.get("job_id") != job_id:
        return None
    for fields in ((meta, embedded) if context.identity else (meta,)):
        digest = fields.get("content_sha256")
        if not isinstance(digest, str) or not digest or job_id_for(digest) == job_id:
            return None
        if str(fields.get("source_filename")).lower().endswith(".xls"):
            return None
    # A raw trace can reselect IR after the context disappears. Validate the
    # document at the point of use instead of pinning it to the whole request.
    return LegacySources(False, (record,))


def legacy_sources(dest: Path, book: Path) -> LegacySources | None:
    """Select a verified original ZIP or a positively identified direct report."""
    try:
        roots = {dest, book}
        conversion = tuple(
            FileSnapshot.capture(root / name)
            for root in roots for name in ("source.xls", "source/conversion.json")
        )
        if any(part.identity for part in conversion):
            return None
        if not job_session(dest):
            return LegacySources(False, conversion)
        sources = tuple(FileSnapshot.capture(root / "source/source.xlsx") for root in roots)
        present = [part for part in sources if part.identity and part.identity[2]]
        if present:
            # Old builds may have accepted a newer ZIP from a different XLS.
            # Its actual bytes, not the report's filename, must identify the job.
            if not all(_original_zip(part, dest.name) for part in present):
                return None
            return LegacySources(True, conversion + sources)
        pipeline = (dest / "owner.json", book / COMPILE, book / "raw/workbook.json")
        if any(path.exists() for path in pipeline):
            return None
        record = FileSnapshot.capture(dest / "meta/meta.json")
        if record.identity:
            context = FileSnapshot.capture(dest / CONTEXT[0])
            return _unversioned_report(context, record, dest.name)
        evidence = pre_stage_evidence(dest, book)
        if evidence is None:
            return None
        return LegacySources(False, (record,) + evidence + sources)
    except (OSError, ValueError):
        return None


def _pre_marker_table(part: FileSnapshot) -> bool:
    receipt = part._revision
    return (
        not receipt.exists() and not receipt.with_suffix(".revision.head").exists()
        and (not part.identity or _schema(part) is None)
    )


def _legacy_documents(
    dest: Path, parts: tuple[FileSnapshot, ...], *, summary: bool,
) -> bool:
    meta = read_stamp(dest / "meta/meta.json")
    if job_session(dest) is None:
        # Direct trace_graph callers may have just an IR in an arbitrary path.
        return "stages" not in meta
    if meta.get("job_id", dest.name) != dest.name or any(
        key in meta for key in ("release", "session", "operation", "mode")
    ):
        return False
    context = FileSnapshot.capture(dest / CONTEXT[0])
    graph = FileSnapshot.capture(dest / GRAPH[0])
    try:
        # A pre-marker pipeline wrote a pair of untagged tables. Losing
        # compile.json cannot make a surviving revision or tag disappear.
        tables = tuple(FileSnapshot.capture(dest / name) for name in GRAPH[2:])
        if not all(_pre_marker_table(part) for part in tables):
            return False
        if any(part.identity for part in tables):
            if not all(part.identity for part in tables):
                return False
            book = shared_book_dir(dest.parents[3], dest.name)
            if not all(
                _pre_marker_table(FileSnapshot.capture(root / name))
                for root in {book, dest} for name in ("ir/cells.parquet", "ir/cell_edges.parquet")
            ):
                return False
        elif "stages" in meta or "publisher" in meta or (dest / "owner.json").exists():
            return False
        if not context.identity and not graph.identity:
            # During legacy invalidation a direct trace can still use the
            # raw edges. There is no document or label to resolve in this case.
            return meta.get("job_id") == dest.name and not any(p.identity for p in parts)
        if any(p.path == context.path and p != context for p in parts):
            return False
        if not context.identity or _legacy_owner(context) != dest.name:
            return False
        owner = _legacy_owner(graph, summary=summary) if graph.identity else None
        placeholder = graph.identity and owner is None
        # A placeholder can be downloaded, but cannot establish summary counts.
        # Check the actual graph supplied by the reader, including HEAD and 304.
        if summary and (not graph.identity or graph not in parts or placeholder):
            return False
        if graph.identity and not placeholder and owner != dest.name:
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
    fields = read_stamp(compile_stamp)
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
    if not stops.identity or not read_stamp(compile_stamp).get("stops_sha256"):
        return frozenset()
    if not valid_stops(compile_stamp, stops):
        raise ValueError("unverified formula diagnostics")
    nodes = set()
    with stops.path.open("rb") as stream:
        verify(stops, stream.fileno())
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


def owns_publication(dest: Path, stamp: dict, *, export: bool = False) -> bool:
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
    session = None if export else job_session(dest)
    if session is None:
        return stamp.get("session") is None
    if stamp.get("session") != session:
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


def _legacy_operation(dest: Path, meta: dict, marker: FileSnapshot) -> bool:
    """Recognize pre-session queue records before interpreting status or generation."""
    if marker.identity or any(k in meta for k in (
        "operation", "release", "build_commit", "cli_generation", "mode",
    )):
        return False
    if "generation" in meta and ("schema_version" in meta or "questions" in meta):
        return False
    book = shared_book_dir(dest.parents[3], dest.name)
    if any(part.identity for part in _pipeline_files(dest, book)):
        return False
    if meta.get("status") == "failed":
        # The CLI also writes job_id, name and digest, and can raise TimeoutError.
        # Only queue-specific failure codes independently identify an old worker.
        return (
            meta.get("stage") == "failed" and "rebuild_from" not in meta
            and meta.get("error") in ("process_lost", "queue_lost", "oom_killed")
        )
    if meta.get("status") in ("queued", "running"):
        # An old queue may retain a repair hint, but a full set of pipeline
        # stamps cannot identify the session of an interrupted stage.
        stages = meta.get("stages") or {}
        return (
            isinstance(stages, dict)
            and not {"compile", "layout", "graph", "publish"} <= stages.keys()
            and bool(meta.get("stage")) and meta.get("error") is None
        )
    return meta.get("status") in ("succeeded", "degraded", "needs_input")


def job_matches(
    dest: Path, meta: dict, *, export: bool = False, for_rebuild: bool = False,
    marker: FileSnapshot | None = None,
) -> bool:
    """A lost output invalidates visibility, but not its owner's stage map."""
    session = None if export else job_session(dest)
    marker = marker or FileSnapshot.capture(dest / PUBLICATION)
    if session:
        # Neither a directory name nor an interrupted CLI counter claims
        # an HTTP job. Only the CLI can adopt its own early claim under lock.
        if meta.get("job_id") != dest.name or meta.get("mode") == "export":
            return False
        if "session" in meta:
            if meta["session"] != session:
                return False
        elif not _legacy_operation(dest, meta, marker):
            return False
    if meta.get("status") not in {"succeeded", "degraded", "needs_input"}:
        return True
    if not marker.identity:
        # Old standalone exports also omitted the random release for
        # reproducibility. They are never evidence of a completed session.
        if session and ("source_filename" in meta or "content_sha256" in meta) and (
            "generation" in meta or "publisher" in meta
        ):
            return False
        return not any(
            k in meta for k in ("release", "stages", "session", "operation", "mode", "build_commit")
        )
    stamp = read_stamp(marker)
    if session:
        if not meta.get("release") or stamp.get("release") != meta.get("release"):
            return False
    elif stamp.get("job_id") != meta.get("job_id") or stamp.get("session") is not None:
        return False
    return (
        owns_publication(dest, stamp, export=export)
        and (for_rebuild or FileSnapshot.capture(dest / CONTEXT[0]).published(stamp, dest))
        and stamp.get("operation") == meta.get("operation")
        and stamp.get("generation") == meta.get("generation")
        and stamp.get("source_filename") == meta.get("source_filename")
        and meta.get("content_sha256") in (None, stamp.get("source_sha256"))
    )


def release_inputs(
    dest: Path, book: Path, stamp: dict,
) -> tuple[dict[Path, FileSnapshot], bool]:
    """The same set must back a completed status and a pinnable response.

    Keep the selection even when incomplete. Independent unpinned reads
    can still prove their own inputs. A repair can use the owner's stage map.
    """
    shared = (COMPILE, LAYOUT, *SHARED)
    roots = ((dest, GRAPH + CONTEXT), (book, shared))
    parts = {
        root / name: FileSnapshot.capture(root / name)
        for root, names in roots for name in names
    }
    parts[book / STOPS] = FileSnapshot.capture(book / STOPS)
    ready = (
        stamp.get("job_id") == dest.name
        and all(parts[root / n].published(stamp, root) for root, names in roots for n in names)
        and valid_stops(parts[book / COMPILE], parts[book / STOPS])
    )
    return parts, ready


def _ready_record(dest: Path, marker: FileSnapshot) -> bool:
    stamp = read_stamp(marker)
    book = dest if stamp.get("colocated") else shared_book_dir(dest.parents[3], dest.name)
    parts, ready = release_inputs(dest, book, stamp)
    return ready and all(FileSnapshot.capture(path) == part for path, part in parts.items())


def read_job_record(dest: Path, *, for_rebuild: bool = False) -> dict | None:
    """One job observation for list, status, SSE, fast POST and validators."""
    record = FileSnapshot.capture(dest / "meta/meta.json")
    if record.identity is None:
        return None
    marker = FileSnapshot.capture(dest / PUBLICATION)
    meta = read_stamp(record)
    try:
        if (
            meta and meta.get("job_id", dest.name) == dest.name
            and meta.get("mode") != "export"
            and job_matches(dest, meta, for_rebuild=for_rebuild, marker=marker)
            and (
                for_rebuild or not marker.identity or job_session(dest) is None
                or meta.get("status") not in {"succeeded", "degraded", "needs_input"}
                or _ready_record(dest, marker)
            )
            and FileSnapshot.capture(record.path) == record
            and FileSnapshot.capture(marker.path) == marker
        ):
            return meta
    except OSError:
        pass
    return None


def next_generation(dest: Path, meta: dict | None, *, export: bool = False) -> int:
    """A restored record from another job cannot advance our generation."""
    stamp = read_stamp(dest / PUBLICATION)
    owned = owns_publication(dest, stamp, export=export)
    published = stamp.get("generation") if owned else None
    if not isinstance(published, int) or published < 0:
        published = None
    # A lost commit invalidates reuse. A matching session claim can still
    # fence an older worker during recovery, independently of visibility.
    own_claim = (
        not stamp and meta and not export and meta.get("mode") != "export"
        and meta.get("session") == dest.parent.parent.name
        and meta.get("job_id") == dest.name and meta.get("release")
    )
    if not own_claim and (not meta or not job_matches(dest, meta, export=export)):
        return (published or 0) + 1
    try:
        previous = int((meta or {}).get("generation") or 0)
    except (TypeError, ValueError):
        previous = 0
    return max(previous, published or 0) + 1


def published_documents(dest: Path, *parts: FileSnapshot, summary: bool = False) -> bool:
    marker = dest / PUBLICATION
    if not marker.is_file():
        return _legacy_documents(dest, parts, summary=summary)
    stamp = read_stamp(FileSnapshot.capture(marker))
    return owns_publication(dest, stamp) and all(part.published(stamp, dest) for part in parts)


SHARED = ("ir/cells.parquet", "ir/cell_edges.parquet", PRESENCE)


def commit_publication(
    dest: Path, book: Path, job_id: str, provenance: dict, outputs: dict,
    generation: int, source_filename: str | None, session: str | None,
    operation: str | None = None,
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
    parts["session"] = session
    if operation:
        parts["operation"] = operation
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
