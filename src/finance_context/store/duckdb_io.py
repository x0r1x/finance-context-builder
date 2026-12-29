"""DuckDB reads and writes of one local file. MinIO objects are copied in chunks."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.fs as pafs

from finance_context.observability import log_event
from finance_context.settings import Settings, _duckdb_size_bytes
from finance_context.store.parquet_origin import copy_metadata
from finance_context.store.paths import shared_book_dir
from finance_context.store.read_view import read_path

_LOGGER = logging.getLogger("finance_context.store")
_BATCH_ROWS = 2048
# Not configurable: parquet row-group bytes must stay byte-identical, and memory
# grows per thread while memory_limit does not cover every allocation.
_DUCKDB_THREADS = 1
_DUCK_TYPES = {"VARCHAR": "VARCHAR", "INTEGER": "BIGINT", "BOOLEAN": "BOOLEAN"}

_SHARED = (
    "source/source.xlsx",
    "raw/cells.parquet",
    "raw/cell_presence.parquet",
    "raw/workbook.json",
    "ir/cells.parquet",
    "ir/edges.parquet",
    "ir/cell_edges.parquet",
    "ir/compile.json",
    "layout/layout.json",
)
_SESSION = (
    "graph/index.parquet",
    "graph/edges.parquet",
    "context/context.json",
    "context/context.md",
    "graph/graph.json",
    "graph/graph.md",
    "meta/meta.json",
)
_EXPORT_WARNING = "minio export failed"
_PUBLICATION_UNCERTAIN = "publication_uncertain"
_EXPORT_WARNINGS = frozenset({_EXPORT_WARNING, _PUBLICATION_UNCERTAIN})
# One part. A large context.json stays out of the buffer manager.
_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
_HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\b")
_S3_LINE = re.compile(r"(?m)^([A-Z][A-Za-z0-9]+): ([^\r\n]{1,160})")
# PyArrow prints the AWS SDK error, not DuckDB's ``(HTTP 403)`` essay.
_AWS_NAMED = re.compile(
    r"AWS Error ([A-Za-z][A-Za-z0-9]*) \(HTTP (\d{3})\): ([^\r\n]{1,160})"
)
_AWS_DURING = re.compile(
    r"AWS Error ([A-Z][A-Z0-9_]*) during \S+ operation: ([^\r\n]{1,160})"
)
_AWS_BRACKET = re.compile(r"AWS Error \[code (\d+)\]: ([^\r\n]{1,160})")
# HeadObject has no XML body, so PyArrow reports the status and not the S3 code.
_AWS_HTTP_STATUS = re.compile(
    r"\(HTTP status (\d{3})\) during \S+ operation: ([^\r\n]{1,160})"
)
_AWS_RESPONSE_CODE = re.compile(r"HTTP response code: (\d{3})")
_AWS_NAME_STATUS = {
    "ACCESS_DENIED": 403,
    "FORBIDDEN": 403,
    "SLOW_DOWN": 503,
    "INTERNAL_FAILURE": 500,
    "INTERNAL_ERROR": 500,
    "SERVICE_UNAVAILABLE": 503,
    "NO_SUCH_KEY": 404,
    "NO_SUCH_BUCKET": 404,
    "NOT_FOUND": 404,
    "RESOURCE_NOT_FOUND": 404,
}
_AWS_PUBLIC_NAME = {
    "ACCESS_DENIED": "AccessDenied",
    "FORBIDDEN": "AccessDenied",
    "SLOW_DOWN": "SlowDown",
    "INTERNAL_FAILURE": "InternalError",
    "INTERNAL_ERROR": "InternalError",
    "SERVICE_UNAVAILABLE": "ServiceUnavailable",
    "NO_SUCH_KEY": "NoSuchKey",
    "NO_SUCH_BUCKET": "NoSuchBucket",
    "NOT_FOUND": "NoSuchKey",
    "RESOURCE_NOT_FOUND": "NoSuchKey",
}
_publish_held = threading.local()
# One connection may spill up to 2 GiB. The free-space raise is split across
# max_concurrent_jobs first, so two builds cannot each take a 4 GiB volume.
# A configured floor is never lowered. A 16 GiB temp would fill a memory-backed pod.
_SPILL_CEILING_BYTES = 2 << 30
# Kept free before the cap is raised, so the output file still has room.
_SPILL_RESERVE_BYTES = 1 << 30


# First try plus three repeats. A SlowDown or a dropped connection gets a pause.
# 403 and 404 are not repeated: another attempt would get the same answer.
_EXPORT_ATTEMPTS = 4
_EXPORT_RETRY_PAUSE_SEC = 1.0
_NETWORK_ERROR = re.compile(
    r"NETWORK_CONNECTION|REQUEST_TIMEOUT|Could not connect|Connection refused|"
    r"timed out|Timeout|Temporary failure|Name or service not known",
    re.IGNORECASE,
)


class ObjectStore(Protocol):
    def put(self, local: Path, url: str) -> None: ...

    def delete(self, url: str) -> None: ...

    def get(self, url: str) -> bytes: ...

    def size(self, url: str) -> int: ...


def object_key(prefix: str, job_id: str, relative: str) -> str:
    """Bucket key. ``job_id`` is one path segment. The session id is not in it."""
    tail = relative.strip().lstrip("/")
    head = f"books/{job_id}/{tail}"
    cleaned = prefix.strip().strip("/")
    if cleaned:
        return f"{cleaned}/{head}"
    return head


def _new_export_id() -> str:
    return uuid.uuid4().hex


def _export_object_key(prefix: str, job_id: str, export_id: str, relative: str) -> str:
    """A key no published manifest names yet. The id is one path segment."""
    tail = relative.strip().lstrip("/")
    return object_key(prefix, job_id, f"exports/{export_id}/{tail}")


def _names_relative(key: str, relative: str) -> bool:
    tail = relative.strip().lstrip("/")
    return bool(tail) and key.endswith("/" + tail)


def _keys_for_relative(keys: list[str] | set[str], relative: str) -> list[str]:
    return [key for key in keys if _names_relative(key, relative)]


def _session_file(relative: str) -> bool:
    return relative in _SESSION


def _marker_object_key(settings: Settings, job_id: str, relative: str) -> str:
    """Session documents do not share a manifest with another session of this book."""
    if _session_file(relative):
        session = settings.session_id
        return object_key(settings.minio_prefix, job_id, f"sessions/{session}/_complete.json")
    return object_key(settings.minio_prefix, job_id, "_complete.json")


def _fresh_object_key(settings: Settings, job_id: str, export_id: str, relative: str) -> str:
    tail = relative.strip().lstrip("/")
    if _session_file(relative):
        session = settings.session_id
        return object_key(
            settings.minio_prefix, job_id, f"sessions/{session}/exports/{export_id}/{tail}"
        )
    return _export_object_key(settings.minio_prefix, job_id, export_id, relative)


def object_url(bucket: str, key: str) -> str:
    return f"s3://{bucket}/{key}"


class PublishedFile:
    """A body the API can stream. ``content_length`` is the byte size.

    Chunks are ``_UPLOAD_CHUNK_BYTES``. The handle closes when iteration
    finishes, or when ``close`` runs because the client stopped early.
    """

    def __init__(self, content_length: int, handle: Any, *, owner: Any = None) -> None:
        self.content_length = content_length
        self._handle = handle
        self._owner = owner
        self._pending: bytes | None = None
        self._gate = threading.Condition()
        self._busy = False

    def prime(self) -> None:
        """Read the first chunk before a response is committed."""
        handle = self._handle
        if handle is None:
            self._pending = b""
            return
        block = handle.read(_UPLOAD_CHUNK_BYTES)
        if not block:
            self._pending = b""
            return
        self._pending = block if isinstance(block, bytes) else bytes(block)

    def __iter__(self) -> Iterator[bytes]:
        try:
            pending = self._pending
            self._pending = None
            if pending:
                yield pending
            elif pending is not None:
                return
            while True:
                with self._gate:
                    current = self._handle
                    if current is None:
                        return
                    self._busy = True
                try:
                    block = current.read(_UPLOAD_CHUNK_BYTES)
                finally:
                    with self._gate:
                        self._busy = False
                        self._gate.notify_all()
                if not block:
                    break
                yield block if isinstance(block, bytes) else bytes(block)
        finally:
            self.close()

    def close(self) -> None:
        """Close the handle. A read that is already inside the handle is left to finish.

        Between chunks the iterator is paused, so ``close`` does not wait.
        """
        with self._gate:
            while self._busy:
                self._gate.wait()
            handle = self._handle
            self._handle = None
            self._owner = None
        if handle is not None:
            handle.close()


def stream_local_file(path: Path) -> PublishedFile:
    """Stream one local file. The length is ``stat``, not a read of the body."""
    return PublishedFile(path.stat().st_size, path.open("rb"))


def copy_arrow_parquet(table: pa.Table, dest: Path, *, target: Path | None = None) -> None:
    """Write one Snappy parquet file. DuckDB flushes vectors of 2048 rows."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    groups = max(table.num_rows, 1)
    with limited_connection() as con:
        con.register("batch", table)
        con.execute(
            "COPY (SELECT * FROM batch) TO ? "
            f"(FORMAT parquet, COMPRESSION snappy, ROW_GROUP_SIZE {groups}, "
            f"{copy_metadata(target or dest)}USE_TMP_FILE false)",
            [str(dest)],
        )


class DuckDBBatch:
    """One DuckDB file, one table, flushed in chunks of 2048 rows.

    Rows are appended, then ``finish`` copies them to parquet. ``abort`` deletes
    the build files and leaves a parquet that was not replaced.
    """

    def __init__(self, db_path: Path, columns: Sequence[tuple[str, str]]) -> None:
        self._db = Path(db_path)
        self._partial: Path | None = None
        self._con: Any = None
        self._closed = False
        self._delete_build_files()
        self._db.parent.mkdir(parents=True, exist_ok=True)
        import duckdb

        self._con = duckdb.connect(str(self._db))
        temp = Path(str(self._db) + ".tmp")
        _set_duckdb_limits(self._con, str(temp), anchor=temp)
        specs = ", ".join(f"{_quote_ident(name)} {_DUCK_TYPES[dtype]}" for name, dtype in columns)
        self._con.execute(f"CREATE TABLE t ({specs})")

    def add_rows(self, rows: Sequence[Sequence[Any]]) -> None:
        """Append ``rows`` in chunks. An empty sequence does nothing."""
        if not rows:
            return
        con = self._require_open()
        for start in range(0, len(rows), _BATCH_ROWS):
            chunk = list(rows[start : start + _BATCH_ROWS])
            with con.appender("t", action="insert") as appender:
                appender.append_rows(chunk)

    def set_formulas(
        self, sheet: str, addrs: Sequence[str], formulas: Sequence[str | None]
    ) -> None:
        """Write one formula per address. Lengths must match. Empty is a no-op."""
        if len(addrs) != len(formulas):
            raise ValueError("addrs and formulas differ in length")
        if not addrs:
            return
        self._require_open().execute(
            """
            UPDATE t SET formula_raw = u.formula
            FROM (
                SELECT unnest(?::VARCHAR[]) AS addr, unnest(?::VARCHAR[]) AS formula
            ) AS u
            WHERE t.sheet = ? AND t.addr = u.addr
            """,
            [list(addrs), list(formulas), sheet],
        )

    @property
    def n_rows(self) -> int:
        row = self._require_open().execute("SELECT count(*) FROM t").fetchone()
        return 0 if row is None else int(row[0])

    def finish(self, parquet_path: Path, row_group_rows: int) -> None:
        """Copy the table to ``parquet_path`` and delete the build database."""
        if self._closed or self._con is None:
            raise RuntimeError("batch is closed")
        parquet_path = Path(parquet_path)
        count = self.n_rows
        if row_group_rows <= 0 or count == 0:
            groups = count
        else:
            groups = max(row_group_rows, _BATCH_ROWS)
        if groups <= 0:
            groups = _BATCH_ROWS
        partial = parquet_path.with_name(parquet_path.name + ".partial")
        self._partial = partial
        parquet_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # The row chunks that filled this table are gone. Return that heap
            # before DuckDB allocates its own 256MB, or the two stack.
            from finance_context.memory import trim_process_heap

            trim_process_heap()
            self._con.execute(
                "COPY (SELECT * FROM t) TO ? ("
                "FORMAT parquet, COMPRESSION snappy, "
                f"ROW_GROUP_SIZE {int(groups)}, "
                f"{copy_metadata(parquet_path)}PRESERVE_ORDER true, USE_TMP_FILE false)",
                [str(partial)],
            )
            self._close_connection()
            from finance_context.store.fs import atomic_replace

            atomic_replace(partial, parquet_path)
            self._partial = None
            self._closed = True
            self._delete_build_files()
        except Exception:
            self.abort()
            raise

    def abort(self) -> None:
        """Drop the database, its sidecars, and a partial parquet."""
        self._close_connection()
        self._delete_build_files()
        partial = self._partial
        self._partial = None
        if partial is not None and partial.is_file():
            partial.unlink()
        self._closed = True

    def __enter__(self) -> DuckDBBatch:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if not self._closed:
            self.abort()

    def _require_open(self) -> Any:
        if self._closed or self._con is None:
            raise RuntimeError("batch is closed")
        return self._con

    def _close_connection(self) -> None:
        con = self._con
        self._con = None
        if con is not None:
            con.close()

    def _delete_build_files(self) -> None:
        self._db.unlink(missing_ok=True)
        Path(str(self._db) + ".wal").unlink(missing_ok=True)
        tmp = Path(str(self._db) + ".tmp")
        if tmp.is_dir():
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            tmp.unlink(missing_ok=True)


def read_parquet_table(path: Path) -> pa.Table:
    with limited_connection(path) as con:
        # Relation.to_arrow_table avoids the DB-API copy warning in DuckDB 2.0.
        address = str(read_path(path))
        return con.sql("SELECT * FROM read_parquet(?)", params=[address]).to_arrow_table()


def read_parquet_rows(path: Path) -> list[dict[str, Any]]:
    return read_parquet_table(path).to_pylist()


def read_parquet_column_tuples(path: Path, columns: list[str]) -> list[tuple[Any, ...]]:
    selected = ", ".join(_quote_ident(name) for name in columns)
    with limited_connection(path) as con:
        rows = con.execute(
            f"SELECT {selected} FROM read_parquet(?)",
            [str(read_path(path))],
        ).fetchall()
    return [tuple(row) for row in rows]


# One fetch chunk. Not a row cap: the scan continues until the file ends.
_PARQUET_FETCH_ROWS = 65536
# Last value of these columns is reused per col. The maps stay sheet-width.
_COLUMN_SHARE = ("formula_template", "number_format")


def _iter_parquet_rows(
    path: Path,
    columns: list[str],
    *,
    where: str | None = None,
    params: list[Any] | None = None,
) -> Iterator[tuple[list[str], list[tuple[Any, ...]]]]:
    """Stream named columns. Equal sheet/row and per-column templates share objects.

    Cells are stored row by row, so the previous sheet and row are the values
    to reuse. ``formula_template`` and ``number_format`` repeat down a column.
    """
    selected = ", ".join(_quote_ident(name) for name in columns)
    sql = f"SELECT {selected} FROM read_parquet(?)"
    bind: list[Any] = [str(read_path(path))]
    if where:
        sql = f"{sql} WHERE {where}"
        bind.extend(params or [])
    with limited_connection(path) as con:
        cursor = con.execute(sql, bind)
        names = [item[0] for item in cursor.description]
        pos = {name: index for index, name in enumerate(names)}
        sheet_i = pos.get("sheet")
        row_i = pos.get("row")
        col_i = pos.get("col")
        cached = [pos[name] for name in _COLUMN_SHARE if name in pos]
        last_sheet = None
        last_row = None
        last_by: dict[int, dict[Any, Any]] = {index: {} for index in cached}
        while True:
            fetched = cursor.fetchmany(_PARQUET_FETCH_ROWS)
            if not fetched:
                break
            batch: list[tuple[Any, ...]] = []
            for record in fetched:
                vals = list(record)
                if sheet_i is not None:
                    value = vals[sheet_i]
                    if value == last_sheet:
                        vals[sheet_i] = last_sheet
                    else:
                        last_sheet = value
                if row_i is not None:
                    value = vals[row_i]
                    if value == last_row:
                        vals[row_i] = last_row
                    else:
                        last_row = value
                if col_i is not None:
                    col = vals[col_i]
                    for index in cached:
                        value = vals[index]
                        if value is None:
                            continue
                        column_cache = last_by[index]
                        previous = column_cache.get(col)
                        if previous == value:
                            vals[index] = previous
                        else:
                            column_cache[col] = value
                batch.append(tuple(vals))
            del fetched
            yield names, batch


def read_parquet_dicts(
    path: Path,
    columns: list[str],
    *,
    where: str | None = None,
    params: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Read named columns. ``where`` is SQL with ``?`` placeholders, not cell text."""
    found: list[dict[str, Any]] = []
    for names, batch in _iter_parquet_rows(path, columns, where=where, params=params):
        found.extend(dict(zip(names, row, strict=True)) for row in batch)
    return found


def read_blob_bytes(uri: str, settings: Settings | None = None) -> bytes:
    if not uri.startswith("s3://"):
        return Path(uri).read_bytes()
    with limited_connection() as con:
        _configure_s3(con, settings)
        row = con.execute("SELECT content FROM read_blob(?)", [uri]).fetchone()
    if row is None or row[0] is None:
        raise OSError(f"missing object {uri}")
    payload = row[0]
    if isinstance(payload, bytes):
        return payload
    return bytes(payload)


def read_published_file(
    settings: Settings, local: Path, job_id: str, relative: str
) -> PublishedFile:
    """Return the bucket object when the completion marker lists it.

    A missing marker, an empty key list, a recorded export warning, or a
    failed bucket read uses the local file. An object left by a copy that
    did not finish is not served. A settled local book with no marker is
    copied once, then read from the bucket. The body is a stream of 8 MiB
    chunks, so a large ``context.json`` is not held in the API process.
    """
    if not settings.minio_configured() or _export_warning_recorded(local, relative):
        return stream_local_file(local)
    dest = _session_dest(local, relative)
    if dest is not None and publish_generation_pending(dest):
        _ensure_published_book(settings, local, job_id, relative)
    opened = _open_while_publish_idle(settings, local, job_id, relative)
    if opened is not None:
        return opened
    # The shared lock is released before a copy. The copy takes the exclusive one.
    _ensure_published_book(settings, local, job_id, relative)
    opened = _open_while_publish_idle(settings, local, job_id, relative)
    if opened is not None:
        return opened
    return stream_local_file(local)


def _open_while_publish_idle(
    settings: Settings, local: Path, job_id: str, relative: str
) -> PublishedFile | None:
    """Open the listed object, or the local file when a copy holds the lock.

    ``None`` means the marker does not list this file and no copy is running.
    The lock covers the marker check and the first chunk, then the body streams
    without it. A live export holds the exclusive lock, so this read stays local
    until that copy finishes.
    """
    from finance_context.store.fs import file_lock

    lock_path = _publish_lock_path(settings, job_id, local, relative)
    with file_lock(lock_path, blocking=False, shared=True) as locked:
        if not locked:
            return stream_local_file(local)
        dest = _session_dest(local, relative)
        if dest is not None and (
            publish_generation_pending(dest) or _export_warning_recorded(local, relative)
        ):
            return stream_local_file(local)
        state, keys = _load_marker(settings, job_id, relative)
        if state == "unread":
            return stream_local_file(local)
        if state != "ok":
            return None
        matches = _keys_for_relative(keys, relative)
        if len(matches) == 1:
            return _read_bucket_or_local(settings, local, relative, matches[0])
        if len(matches) > 1:
            return stream_local_file(local)
        return None


def _read_bucket_or_local(
    settings: Settings, local: Path, relative: str, key: str
) -> PublishedFile:
    url = object_url(settings.minio_bucket, key)
    opened: PublishedFile | None = None
    try:
        opened = _open_published_object(settings, url)
        opened.prime()
        return opened
    except Exception as exc:
        if opened is not None:
            opened.close()
        # Same rule as an export failure: memory text, or one HTTP line.
        # Anything else can carry a credential essay.
        _log_export_failure(
            "minio read failed for %s",
            relative,
            detail=_s3_failure(exc)[1] or _export_error_detail(exc),
        )
    return stream_local_file(local)


def _open_published_object(settings: Settings, url: str) -> PublishedFile:
    """Open one bucket object. The length comes from the object info, not the body."""
    filesystem = _s3_filesystem(settings)
    path = _s3_object_path(url)
    info = filesystem.get_file_info(path)
    if info.type != pafs.FileType.File or info.size is None:
        raise OSError(f"missing object {url}")
    return PublishedFile(int(info.size), filesystem.open_input_stream(path), owner=filesystem)


def _ensure_published_book(settings: Settings, local: Path, job_id: str, relative: str) -> None:
    """Copy a finished local book when the marker does not list it."""
    dest = _session_dest(local, relative)
    if dest is None or not _job_is_settled(dest):
        return
    if not _local_book_complete(settings, job_id, dest):
        return
    book = shared_book_dir(settings.data_dir, job_id)
    # The pipeline holds book/.lock across the rebuild and then this publish lock.
    # Take the book lock first so the two never wait on each other.
    from finance_context.store.fs import file_lock

    with file_lock(book / ".lock", blocking=False) as held:
        if not held:
            return
        with _publish_lock(book / ".minio-publish.lock"):
            if _export_warning_recorded(local, relative) or not _job_is_settled(dest):
                return
            pending = publish_generation_pending(dest)
            state, keys = _load_marker(settings, job_id, relative)
            if state == "unread":
                return
            if state == "missing" or pending:
                warning = export_succeeded_book(settings, job_id=job_id, book=book, dest=dest)
                if warning:
                    _set_export_warning(dest, warning)
                else:
                    record_published_generation(dest)
                return
            if _keys_for_relative(keys, relative):
                return
            try:
                republish_file(settings, local, job_id, relative)
            except Exception as exc:
                detail = _export_error_detail(exc)
                if detail is None:
                    _LOGGER.warning("minio export failed for %s", relative)
                else:
                    _LOGGER.warning("minio export failed for %s: %s", relative, detail)


def _session_dest(local: Path, relative: str) -> Path | None:
    parts = Path(relative).parts
    if not parts:
        return None
    try:
        return local.parents[len(parts) - 1]
    except IndexError:
        return None


def _job_is_settled(dest: Path) -> bool:
    meta_path = dest / "meta" / "meta.json"
    try:
        stored = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(stored, dict):
        return False
    return stored.get("status") not in {None, "queued", "running"}


def _local_book_complete(settings: Settings, job_id: str, dest: Path) -> bool:
    book = shared_book_dir(settings.data_dir, job_id)
    shared_ready = all((book / name).is_file() for name in _SHARED)
    session_ready = all((dest / name).is_file() for name in _SESSION)
    return shared_ready and session_ready


def publish_generation_pending(dest: Path) -> bool:
    """True when this session's meta generation is not the one last published."""
    stored = _export_meta(dest)
    if _publication_uncertain(stored):
        return True
    return "generation" in stored and stored.get("minio_published_generation") != stored.get(
        "generation"
    )


def _export_meta(dest: Path) -> dict:
    try:
        stored = json.loads((dest / "meta" / "meta.json").read_bytes())
    except (OSError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def _publication_uncertain(stored: dict) -> bool:
    warnings = stored.get("warnings")
    return isinstance(warnings, list) and _PUBLICATION_UNCERTAIN in warnings


def record_published_generation(dest: Path) -> None:
    """Remember that the current meta generation reached the bucket."""
    from finance_context.store.fs import update_json

    def mutate(stored: dict) -> dict:
        generation = stored.get("generation")
        warnings = stored.get("warnings")
        items = list(warnings) if isinstance(warnings, list) else []
        cleaned = [item for item in items if not _is_export_warning(item)]
        published = (
            generation is not None and stored.get("minio_published_generation") == generation
        )
        if published and cleaned == items:
            return stored
        updated = dict(stored)
        if generation is not None:
            updated["minio_published_generation"] = generation
        if cleaned != items:
            updated["warnings"] = cleaned
        return updated

    path = dest / "meta" / "meta.json"
    if path.is_file():
        update_json(path, mutate)


def _set_export_warning(dest: Path, warning: str) -> None:
    from finance_context.store.fs import update_json

    def mutate(stored: dict) -> dict:
        warnings = stored.get("warnings")
        items = list(warnings) if isinstance(warnings, list) else []
        if warning in items:
            return stored
        return {**stored, "warnings": [*items, warning]}

    path = dest / "meta" / "meta.json"
    if path.is_file():
        update_json(path, mutate)


@contextmanager
def _publish_lock(path: Path) -> Iterator[None]:
    """One writer for this marker file. The same thread may enter the same path again."""
    held = getattr(_publish_held, "paths", None)
    if held is None:
        held = set()
        _publish_held.paths = held
    key = str(path)
    if key in held:
        yield
        return
    from finance_context.store.fs import file_lock

    with file_lock(path):
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)


def republish_file(
    settings: Settings,
    local: Path,
    job_id: str,
    relative: str,
    store: ObjectStore | None = None,
) -> None:
    """Copy one local file to a new key. No MinIO settings is a no-op.

    The manifest names that key only after the size check and a second hash.
    A failed copy leaves the previous key in place.
    """
    if not settings.minio_configured():
        return
    with _publish_lock(_publish_lock_path(settings, job_id, local, relative)):
        _republish_body(settings, local, job_id, relative, store)


def _republish_body(
    settings: Settings,
    local: Path,
    job_id: str,
    relative: str,
    store: ObjectStore | None,
) -> None:
    target = store if store is not None else DuckDBObjectStore(settings)
    digest = _sha256_file(local)
    key = _fresh_object_key(settings, job_id, _new_export_id(), relative)
    url = object_url(settings.minio_bucket, key)
    _put_and_check(target, local, url)
    if _sha256_file(local) != digest:
        raise OSError(f"changed during upload {relative}")
    if not _mark_published_key(
        target,
        settings,
        job_id,
        relative,
        present=True,
        digest=digest,
        published_key=key,
    ):
        raise OSError("minio export failed for _complete.json")


def export_succeeded_book(
    settings: Settings,
    *,
    job_id: str,
    book: Path,
    dest: Path,
    store: ObjectStore | None = None,
) -> str | None:
    """Copy a finished book into the bucket. ``None`` means nothing to report.

    Empty MinIO settings return immediately. Changed bytes are written to a new
    key. The previous object stays until ``_complete.json`` names the new key.
    A matching hash and size keeps the previous key. A missing local file is
    skipped. The returned warning keeps reads on the local files.
    """
    if not settings.minio_configured():
        return None
    with _publish_lock(book / ".minio-publish.lock"), tempfile.TemporaryDirectory() as temp:
        meta = _published_meta(dest, Path(temp))
        warning = _export_body(
            settings, job_id=job_id, book=book, dest=dest, store=store, meta=meta
        )
        if warning and _publication_uncertain(_export_meta(dest)):
            warning = _PUBLICATION_UNCERTAIN
        if warning == _PUBLICATION_UNCERTAIN:
            _set_export_warning(dest, warning)
        return warning


def _published_meta(dest: Path, scratch: Path) -> Path:
    path = dest / "meta" / "meta.json"
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return path
    if not isinstance(payload, dict):
        return path
    warning = payload.get("warnings")
    generation = payload.get("generation")
    if generation is None and not (isinstance(warning, list) and _has_export_warning(warning)):
        return path
    if generation is not None:
        payload["minio_published_generation"] = generation
    if isinstance(warning, list):
        payload["warnings"] = [item for item in warning if not _is_export_warning(item)]
    prepared = scratch / "meta.json"
    prepared.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return prepared


class _MarkerPlan:
    def __init__(
        self,
        existed: bool,
        listed: list[str],
        digests: dict[str, str],
        marker: str,
    ) -> None:
        self.existed = existed
        self.listed = listed
        self.digests = digests
        self.marker = marker
        self.final: list[str] = []
        self.final_digests: dict[str, str] = {}


def _export_body(
    settings: Settings,
    *,
    job_id: str,
    book: Path,
    dest: Path,
    store: ObjectStore | None,
    meta: Path,
) -> str | None:
    target = store if store is not None else DuckDBObjectStore(settings)
    pairs = [(book / name, name) for name in _SHARED]
    pairs.extend((meta if name == "meta/meta.json" else dest / name, name) for name in _SESSION)
    log_event(
        _LOGGER,
        logging.INFO,
        "export_start",
        "minio export started",
        objects=len(pairs),
    )
    started = time.monotonic()
    warning: str | None = None
    failing: str | None = "_complete.json"
    ready = 0
    replaced: list[tuple[str, bytes | None, str]] = []
    try:
        plans: dict[bool, _MarkerPlan] = {}
        for session in (False, True):
            sample = _SESSION[0] if session else _SHARED[0]
            marker_key = _marker_object_key(settings, job_id, sample)
            plans[session] = _MarkerPlan(
                *_read_marker_keys(target, settings, marker_key),
                marker_key,
            )
        export_id = _new_export_id()
        uploads: list[tuple[Path, str, str]] = []
        for local, relative in pairs:
            failing = relative
            plan = plans[_session_file(relative)]
            if not local.is_file():
                _LOGGER.warning("minio export skipped missing %s", relative)
                for key in _keys_for_relative(plan.listed, relative):
                    plan.final.append(key)
                    if key in plan.digests:
                        plan.final_digests[key] = plan.digests[key]
                continue
            digest = _sha256_file(local)
            current = _keys_for_relative(plan.listed, relative)
            published = current[0] if len(current) == 1 else None
            if published is not None and _same_published_file(
                target,
                local,
                object_url(settings.minio_bucket, published),
                plan.digests.get(published),
                digest,
            ):
                plan.final.append(published)
                plan.final_digests[published] = digest
                ready += 1
                continue
            key = _fresh_object_key(settings, job_id, export_id, relative)
            uploads.append((local, relative, key))
            plan.final.append(key)
            plan.final_digests[key] = digest
        for local, relative, key in uploads:
            failing = relative
            url = object_url(settings.minio_bucket, key)

            def upload(local: Path = local, url: str = url) -> None:
                _put_and_check(target, local, url)

            _call_with_retry(upload)
            ready += 1
        failing = "_complete.json"
        shared = {"keys": plans[False].final, "sha256": plans[False].final_digests}
        for session in (False, True):
            plan = plans[session]
            changed = not plan.existed or plan.final != plan.listed or any(
                plan.digests.get(key) != plan.final_digests.get(key) for key in plan.final
            )
            url = object_url(settings.minio_bucket, plan.marker)
            if not changed and not session:
                continue
            previous = _call_with_retry(lambda url=url: target.get(url)) if plan.existed else None
            if (
                not changed
                and previous is not None
                and json.loads(previous).get("shared") == shared
            ):
                continue
            replaced.append((url, previous, "session" if session else "shared"))

            def publish(plan: _MarkerPlan = plan, session: bool = session) -> None:
                _put_marker(
                    target,
                    settings.minio_bucket,
                    plan.marker,
                    plan.final,
                    plan.final_digests,
                    shared=shared if session else None,
                )

            _call_with_retry(publish)
        failing = None
    except Exception as exc:
        rollback_failed = False
        for url, previous, marker in reversed(replaced):
            if not _restore_marker(target, url, previous):
                rollback_failed = True
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "export_rollback_failed",
                    "MinIO marker rollback could not be verified",
                    job_id=job_id,
                    marker=marker,
                )
        detail = _s3_failure(exc)[1]
        local_bytes = 0
        if failing is not None and failing != "_complete.json":
            local_bytes = next(
                (
                    path.stat().st_size
                    for path, name in pairs
                    if name == failing and path.is_file()
                ),
                0,
            )
        _log_export_failure(
            "minio export failed for job %s at %s (%s bytes)",
            job_id,
            failing or "-",
            local_bytes,
            detail=detail or _export_error_detail(exc),
        )
        # Restore mutable pointers where possible. Session readers can use the
        # shared snapshot embedded in their marker independently of that rollback.
        warning = _PUBLICATION_UNCERTAIN if rollback_failed else _EXPORT_WARNING
    log_event(
        _LOGGER,
        logging.INFO,
        "export_done",
        "minio export done",
        duration_ms=int((time.monotonic() - started) * 1000),
        objects=ready,
        ok=warning is None,
    )
    return warning


def _export_retryable(exc: BaseException) -> bool:
    """Network, HTTP 5xx, and SlowDown. A 403 or 404 does not change on retry."""
    if isinstance(exc, (MemoryError, FileNotFoundError, ValueError)):
        return False
    if type(exc).__name__ == "OutOfMemoryException":
        return False
    text = str(exc)
    if "size mismatch" in text:
        return False
    status, detail = _s3_failure(exc)
    if status in {403, 404}:
        return False
    if (detail and "SlowDown" in detail) or "SlowDown" in text or "SLOW_DOWN" in text:
        return True
    if status is not None and status >= 500:
        return True
    if status is not None:
        return False
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if type(exc).__name__ in {"IOException", "ArrowIOError"}:
        return True
    return _NETWORK_ERROR.search(text) is not None


def _call_with_retry(action: Any) -> Any:
    attempt = 1
    while True:
        try:
            return action()
        except Exception as exc:
            if attempt >= _EXPORT_ATTEMPTS or not _export_retryable(exc):
                raise
            time.sleep(_EXPORT_RETRY_PAUSE_SEC)
            attempt += 1


def _is_missing_object(exc: BaseException) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    status, _detail = _s3_failure(exc)
    if status == 404:
        return True
    text = str(exc)
    return "NoSuchKey" in text or "HTTP 404" in text


def _read_marker_keys(
    store: ObjectStore, settings: Settings, marker_key: str
) -> tuple[bool, list[str], dict[str, str]]:
    """``False`` means the marker object is absent. The key order is kept."""
    url = object_url(settings.minio_bucket, marker_key)

    def read() -> tuple[list[str], dict[str, str]]:
        parsed = json.loads(store.get(url))
        keys = parsed.get("keys") if isinstance(parsed, dict) else None
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ValueError("marker")
        digests = _marker_digests(parsed) if isinstance(parsed, dict) else {}
        return list(keys), digests

    try:
        keys, digests = _call_with_retry(read)
    except ValueError:
        # Truncated or non-object JSON. Treat it as absent so this export rewrites it.
        return False, [], {}
    except Exception as exc:
        if _is_missing_object(exc):
            return False, [], {}
        raise
    return True, keys, digests


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(_UPLOAD_CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _marker_digests(parsed: dict[str, object]) -> dict[str, str]:
    raw = parsed.get("sha256")
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def _same_published_file(
    store: ObjectStore, local: Path, url: str, listed_digest: str | None, digest: str
) -> bool:
    """True when the marker hash and the bucket size both match this file."""
    if not listed_digest or listed_digest != digest:
        return False
    return _remote_size_matches(store, local, url)


def _remote_size_matches(store: ObjectStore, local: Path, url: str) -> bool:
    def probe() -> int:
        return store.size(url)

    try:
        remote = _call_with_retry(probe)
    except Exception as exc:
        if _is_missing_object(exc):
            return False
        raise
    return remote == local.stat().st_size


def _export_warning_recorded(local: Path, relative: str) -> bool:
    parts = Path(relative).parts
    if not parts:
        return False
    warnings = _export_meta(local.parents[len(parts) - 1]).get("warnings")
    return isinstance(warnings, list) and _has_export_warning(warnings)


def _has_export_warning(warnings: list) -> bool:
    return any(_is_export_warning(item) for item in warnings)


def _is_export_warning(item: object) -> bool:
    return isinstance(item, str) and item in _EXPORT_WARNINGS


class DuckDBObjectStore:
    """One S3 filesystem for every object copied from one book."""

    def __init__(self, settings: Settings, *, filesystem: Any | None = None) -> None:
        self._settings = settings
        self._fs = filesystem

    def put(self, local: Path, url: str) -> None:
        path = _s3_object_path(url)
        with local.open("rb") as source, self._filesystem().open_output_stream(path) as dest:
            while True:
                chunk = source.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                dest.write(chunk)

    def delete(self, url: str) -> None:
        self._filesystem().delete_file(_s3_object_path(url))

    def get(self, url: str) -> bytes:
        filesystem = self._filesystem()
        path = _s3_object_path(url)
        info = filesystem.get_file_info(path)
        if info.type != pafs.FileType.File or info.size is None:
            raise FileNotFoundError(f"missing object {url}")
        handle = filesystem.open_input_stream(path)
        try:
            payload = handle.read()
        finally:
            handle.close()
        if not payload:
            return b""
        return payload if isinstance(payload, bytes) else bytes(payload)

    def size(self, url: str) -> int:
        info = self._filesystem().get_file_info(_s3_object_path(url))
        if info.type != pafs.FileType.File or info.size is None:
            raise FileNotFoundError(f"missing object {url}")
        return int(info.size)

    def _filesystem(self) -> Any:
        if self._fs is None:
            self._fs = _s3_filesystem(self._settings)
        return self._fs


def _put_and_check(store: ObjectStore, local: Path, url: str) -> None:
    store.put(local, url)
    if store.size(url) != local.stat().st_size:
        raise OSError(f"size mismatch for {url}")


def _load_marker(settings: Settings, job_id: str, relative: str) -> tuple[str, set[str]]:
    """``missing`` is no object. ``unread`` is a failed or unusable read."""
    marker_key = _marker_object_key(settings, job_id, relative)
    url = object_url(settings.minio_bucket, marker_key)
    try:
        parsed = json.loads(read_blob_bytes(url, settings))
    except OSError:
        return "missing", set()
    except Exception as exc:
        if _http_404(exc):
            return "missing", set()
        _LOGGER.warning("minio read failed for _complete.json")
        return "unread", set()
    keys = parsed.get("keys") if isinstance(parsed, dict) else None
    if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
        return "unread", set()
    return "ok", set(keys)


def _http_404(exc: Exception) -> bool:
    """DuckDB 2 reports a missing object as HTTPException, not OSError."""
    import duckdb

    return isinstance(exc, duckdb.HTTPException) and "HTTP 404" in str(exc)


def _s3_failure(exc: BaseException) -> tuple[int | None, str | None]:
    """HTTP status and one ``Code: message`` line. The client essay stays out."""
    text = str(exc)
    status_match = _HTTP_STATUS.search(text)
    if status_match is not None:
        status = int(status_match.group(1))
        for code, message in _S3_LINE.findall(text):
            if code == "HTTP":
                continue
            return status, f"HTTP {status} {code}: {message.strip()}"
        return status, f"HTTP {status}"
    return _pyarrow_s3_failure(text)


def _pyarrow_s3_failure(text: str) -> tuple[int | None, str | None]:
    """One HTTP line from a PyArrow S3 error. Unknown text is not logged."""
    named = _AWS_NAMED.search(text)
    if named:
        code = named.group(1)
        status = int(named.group(2))
        message = named.group(3).strip()
        return status, f"HTTP {status} {code}: {message}"
    during = _AWS_DURING.search(text)
    if during:
        token = during.group(1)
        status = _AWS_NAME_STATUS.get(token)
        if status is None:
            return None, None
        message = during.group(2).strip()
        return status, f"HTTP {status} {_AWS_PUBLIC_NAME.get(token, token)}: {message}"
    http_status = _AWS_HTTP_STATUS.search(text)
    if http_status:
        status = int(http_status.group(1))
        return status, f"HTTP {status}: {http_status.group(2).strip()}"
    response = _AWS_RESPONSE_CODE.search(text)
    if response is None:
        return None, None
    status = int(response.group(1))
    bracket = _AWS_BRACKET.search(text)
    if bracket is None:
        return status, f"HTTP {status}"
    return status, f"HTTP {status} S3: {bracket.group(2).strip()}"


def _export_error_detail(exc: BaseException) -> str | None:
    """First line of a memory error. Other text can carry a credential essay."""
    if isinstance(exc, MemoryError) or type(exc).__name__ == "OutOfMemoryException":
        lines = str(exc).strip().splitlines()
        head = lines[0][:300] if lines else ""
        return f"{type(exc).__name__}: {head}"
    return None


def _log_export_failure(template: str, *args: object, detail: str | None) -> None:
    if detail is None:
        _LOGGER.warning(template, *args)
        return
    _LOGGER.warning(template + ": %s", *args, detail)


def _publish_lock_path(settings: Settings, job_id: str, local: Path, relative: str) -> Path:
    """Same content hash shares one bucket prefix, so the lock is the shared book."""
    book = shared_book_dir(settings.data_dir, job_id)
    if book.is_dir():
        return book / ".minio-publish.lock"
    dest = _session_dest(local, relative)
    root = dest if dest is not None else local.parent
    return root / ".minio-publish.lock"


def _mark_published_key(
    store: ObjectStore,
    settings: Settings,
    job_id: str,
    relative: str,
    *,
    present: bool,
    digest: str | None = None,
    published_key: str | None = None,
) -> bool:
    marker_key = _marker_object_key(settings, job_id, relative)
    url = object_url(settings.minio_bucket, marker_key)
    try:
        parsed = json.loads(read_blob_bytes(url, settings))
    except Exception:
        _LOGGER.warning("minio export failed for _complete.json")
        return False
    keys = parsed.get("keys") if isinstance(parsed, dict) else None
    if not isinstance(keys, list) or not isinstance(parsed, dict):
        return False
    digests = _marker_digests(parsed)
    wanted = published_key or object_key(settings.minio_prefix, job_id, relative)
    if present:
        updated = [key for key in keys if key == wanted or not _names_relative(key, relative)]
        if wanted not in updated:
            updated.append(wanted)
        if digest:
            digests[wanted] = digest
    else:
        updated = [key for key in keys if not _names_relative(key, relative)]
        for key in keys:
            if _names_relative(key, relative):
                digests.pop(key, None)
    kept = {key: value for key, value in digests.items() if key in set(updated)}
    if updated == keys and kept == _marker_digests(parsed):
        return True
    try:
        _put_marker(
            store, settings.minio_bucket, marker_key, updated, kept, shared=parsed.get("shared")
        )
    except Exception:
        _LOGGER.warning("minio export failed for _complete.json")
        return False
    return True


def _restore_marker(store: ObjectStore, url: str, previous: bytes | None) -> bool:
    def current() -> bytes | None:
        try:
            return _call_with_retry(lambda: store.get(url))
        except Exception as exc:
            if _is_missing_object(exc):
                return None
            raise

    try:
        if current() == previous:
            return True
    except Exception:
        pass
    try:
        if previous is None:
            _call_with_retry(lambda: store.delete(url))
        else:
            _call_with_retry(lambda: _put_bytes(store, url, previous))
    except Exception:
        # A write can succeed even if its acknowledgement is lost.
        pass
    try:
        return current() == previous
    except Exception:
        return False


def _put_bytes(store: ObjectStore, url: str, payload: bytes) -> None:
    with tempfile.NamedTemporaryFile(prefix=".complete.", suffix=".json") as handle:
        handle.write(payload)
        handle.flush()
        path = Path(handle.name)
        store.put(path, url)
        if store.size(url) != len(payload):
            raise OSError(f"size mismatch for {url}")


def _put_marker(
    store: ObjectStore,
    bucket: str,
    key: str,
    uploaded: list[str],
    digests: dict[str, str] | None = None,
    *,
    shared: dict | None = None,
) -> None:
    body: dict[str, object] = {"keys": uploaded}
    if digests:
        body["sha256"] = {name: digests[name] for name in uploaded if name in digests}
    if shared is not None:
        body["shared"] = shared
    payload = (json.dumps(body, indent=2) + "\n").encode("utf-8")
    url = object_url(bucket, key)
    _put_bytes(store, url, payload)
    if store.get(url) != payload:
        raise OSError("MinIO marker read-back mismatch")


# Image build installs httpfs here. The process only loads that file.
_IMAGE_HTTPFS = Path("/app/.duckdb/extensions")


def _s3_object_path(url: str) -> str:
    """``s3://bucket/key`` without the scheme. That is the path PyArrow addresses."""
    if not url.startswith("s3://"):
        raise ValueError(f"not an s3 url: {url}")
    return url[len("s3://") :]


def _s3_filesystem(settings: Settings | None) -> pafs.S3FileSystem:
    """The same endpoint, region, keys, and path-style as ``_configure_s3``."""
    if settings is None or not settings.minio_configured():
        raise RuntimeError("MINIO settings are empty")
    endpoint, use_ssl = _endpoint(settings.minio_endpoint)
    secret = ""
    if settings.minio_secret_key is not None:
        secret = settings.minio_secret_key.get_secret_value()
    # One SDK attempt. A 403 must surface here; the export loop decides what to repeat.
    retry = _s3_retry_once()
    kwargs: dict[str, Any] = {
        "access_key": settings.minio_access_key,
        "secret_key": secret,
        "region": settings.minio_region,
        "scheme": "https" if use_ssl else "http",
        "endpoint_override": endpoint,
        # Path-style. Virtual-hosted turns the host into ``bucket.host``.
        "force_virtual_addressing": False,
        # A background queue would hold every part of a large object.
        "background_writes": False,
    }
    if retry is not None:
        kwargs["retry_strategy"] = retry
    return pafs.S3FileSystem(**kwargs)


def _s3_retry_once() -> Any:
    strategy = getattr(pafs, "AwsDefaultS3RetryStrategy", None)
    if strategy is None:
        return None
    try:
        return strategy(max_attempts=1)
    except TypeError:
        return None


def _configure_s3(con: Any, settings: Settings | None) -> None:
    if settings is None or not settings.minio_configured():
        raise RuntimeError("MINIO settings are empty")
    endpoint, use_ssl = _endpoint(settings.minio_endpoint)
    secret = ""
    if settings.minio_secret_key is not None:
        secret = settings.minio_secret_key.get_secret_value()
    # Autoload would download a missing httpfs. The image already has the file.
    con.execute("SET autoinstall_known_extensions=false")
    con.execute("SET autoload_known_extensions=false")
    if _IMAGE_HTTPFS.is_dir():
        con.execute("SET extension_directories=[" + _sql_literal(str(_IMAGE_HTTPFS)) + "]")
    con.execute("LOAD httpfs")
    con.execute(
        """
        CREATE OR REPLACE SECRET (
            TYPE s3,
            KEY_ID ?,
            SECRET ?,
            REGION ?,
            ENDPOINT ?,
            URL_STYLE 'path',
            USE_SSL ?
        )
        """,
        [settings.minio_access_key, secret, settings.minio_region, endpoint, use_ssl],
    )


def _endpoint(value: str) -> tuple[str, bool]:
    token = value.strip()
    if "://" not in token:
        return token, False
    from urllib.parse import urlsplit

    parts = urlsplit(token)
    return parts.netloc, parts.scheme == "https"


def _spill_job_slots() -> int:
    """How many builds may spill at once. The setting, not whoever has started."""
    return max(1, Settings().max_concurrent_jobs)


def _spill_limit_bytes(anchor: Path, floor: int, slots: int | None = None) -> int:
    """How many bytes one connection may spill beside ``anchor``.

    ``floor`` is ``duckdb_max_temp_directory_size``. A large sort hits that cap
    while the buffer manager is still inside ``duckdb_memory_limit``. When the
    volume can hold the spill and still keep 1 GiB free, the cap rises, at most
    to 2 GiB, and that free space is shared across ``slots`` jobs. A configured
    cap above 2 GiB stays as configured. A tighter volume, a share below the
    floor, or a volume that cannot be measured, keeps the setting.
    """
    ceiling = max(floor, _SPILL_CEILING_BYTES)
    jobs = _spill_job_slots() if slots is None else max(1, slots)
    probe = anchor if anchor.is_dir() else anchor.parent
    if not probe.exists():
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return floor
    if free < floor:
        return floor
    roomy = free - _SPILL_RESERVE_BYTES
    if roomy < floor:
        return floor
    share = roomy // jobs
    if share < floor:
        return floor
    return min(ceiling, share)


def _spill_limit_setting(
    anchor: Path, floor_text: str, floor: int, slots: int | None = None
) -> str:
    size = _spill_limit_bytes(anchor, floor, slots)
    if size == floor:
        return floor_text
    gibibyte = 1 << 30
    mebibyte = 1 << 20
    if size % gibibyte == 0:
        rounded = size
        text = f"{size // gibibyte}GiB"
    else:
        rounded = (size // mebibyte) * mebibyte
        text = f"{size // mebibyte}MiB"
    # ``1GB`` is 1e9 bytes. Rounding the byte cap down to a whole MiB can
    # land under that floor and fail a sort the setting already allowed.
    if rounded < floor:
        return floor_text
    return text


@contextmanager
def limited_connection(anchor: Path | None = None) -> Iterator[Any]:
    """One DuckDB connection with the configured caps and a private temp directory.

    ``memory_limit`` is the per-connection buffer-manager ceiling from
    ``duckdb_memory_limit``. It is not process RSS. Spill files sit next to
    ``anchor`` when the scan has a local file, so a memory-backed ``/tmp`` is
    not the cap. The temp directory is removed when the connection closes.
    """
    import duckdb

    if anchor is None:
        base = Path(tempfile.gettempdir())
    else:
        base = Path(anchor)
        base = base if base.is_dir() else base.parent
        base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="duckdb-scan-", dir=base))
    con = None
    try:
        con = duckdb.connect()
        _set_duckdb_limits(con, str(tmp), anchor=anchor)
        yield con
    finally:
        if con is not None:
            con.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _set_duckdb_limits(con: Any, temp_directory: str, *, anchor: Path | None = None) -> None:
    settings = Settings()
    temp_cap = settings.duckdb_max_temp_directory_size
    if anchor is not None:
        floor = _duckdb_size_bytes(temp_cap)
        if floor is not None:
            temp_cap = _spill_limit_setting(anchor, temp_cap, floor)
    con.execute(f"SET memory_limit={_sql_literal(settings.duckdb_memory_limit)}")
    con.execute(f"SET temp_directory={_sql_literal(temp_directory)}")
    con.execute(f"SET max_temp_directory_size={_sql_literal(temp_cap)}")
    con.execute(f"SET threads={_DUCKDB_THREADS}")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
