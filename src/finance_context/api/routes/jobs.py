from __future__ import annotations

import errno
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, mkstemp
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from finance_context.api.errors import ApiError
from finance_context.api.http import (
    _ALLOWED,
    _LOGGER,
    _check_job_id,
    _ctx,
    _errors,
)
from finance_context.api.schemas import HealthBody, JobBody, JobListItem, ReadyBody
from finance_context.api.state import AppContext
from finance_context.api.threads import run_blocking
from finance_context.app.artifacts import clear_downstream_artifacts, ensure_upload, stale_artifacts
from finance_context.app.ids import job_id_for, sha256_bytes
from finance_context.app.jobs import list_session_jobs
from finance_context.app.pipeline import mark_job_failed
from finance_context.app.publisher import publisher_changed, publisher_matches, stale_from_meta
from finance_context.app.shared_cache import record_rebuild_stage
from finance_context.errors import ContextError
from finance_context.excel.legacy import XlsConverter, check_legacy_workbook
from finance_context.excel.ole2 import is_ole2
from finance_context.excel.zip_guard import open_xlsx_zip
from finance_context.jobqueue.embedded import embedded_worker_ready
from finance_context.jobqueue.progress import emit_progress
from finance_context.jobqueue.queue import (
    INFLIGHT_STATUSES,
    LOST_STATUSES,
    DuplicateEnqueue,
    QueueUnavailable,
    rq_job_id,
)
from finance_context.jobqueue.spawn import HORSE_FILE, horse_owner_alive, run_lock_busy
from finance_context.models.context import JobStatus
from finance_context.observability import log_event
from finance_context.settings import Settings
from finance_context.store.fs import file_lock, write_json
from finance_context.store.publication import (
    PUBLICATION,
    next_generation,
    pre_stage_evidence,
    read_job_record,
    read_stamp,
)

router = APIRouter()


@router.get("/healthz", response_model=HealthBody, summary="Process is up")
async def healthz() -> dict[str, str]:
    # Async and I/O-free so a full thread pool cannot fail liveness.
    return {"status": "ok"}


@router.get(
    "/readyz",
    response_model=ReadyBody,
    summary="Process can accept work",
    responses={503: {"model": ReadyBody}},
)
async def readyz(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    settings = ctx.settings
    # A fresh cache is memory only. The probe runs on a cache miss.
    cached = _cached_ready(request, settings.readyz_cache_ttl_sec)
    if cached is None:
        ready, jobs = await run_blocking(ctx, _probe_ready, ctx)
        cached = _ReadyCache(at=time.monotonic(), ready=ready, jobs=jobs)
        request.app.state.ready_cache = cached
    # None: this process is not supervising a worker (tests, or EMBEDDED_WORKER=false).
    # False: the child is down, including the restart backoff. The poll is not
    # part of the Redis and disk cache, so a dead child is not ready for the
    # rest of READYZ_CACHE_TTL_SEC.
    worker_up = embedded_worker_ready()
    ready = cached.ready and worker_up is not False
    body = {
        "status": "ready" if ready else "unavailable",
        "queue": settings.queue_name,
        "jobs": cached.jobs,
    }
    return JSONResponse(body, status_code=200 if ready else 503)


_JobStatusQuery = Annotated[
    JobStatus | None,
    Query(description="Keep jobs with this status."),
]
_JobQuery = Annotated[
    str | None,
    Query(description="Case-insensitive substring of source_filename."),
]


@router.get(
    "/v1/context-jobs",
    response_model=list[JobListItem],
    summary="List session jobs",
)
async def list_jobs(
    request: Request,
    status: _JobStatusQuery = None,
    q: _JobQuery = None,
) -> list[dict[str, str | None]]:
    ctx = _ctx(request)
    return await run_blocking(ctx, _list_jobs, ctx, status, q)


@dataclass
class _ReadyCache:
    at: float
    ready: bool
    jobs: int


def _cached_ready(request: Request, ttl: float) -> _ReadyCache | None:
    cached = getattr(request.app.state, "ready_cache", None)
    if not isinstance(cached, _ReadyCache):
        return None
    if time.monotonic() - cached.at >= ttl:
        return None
    return cached


def _list_jobs(
    ctx: AppContext,
    status: JobStatus | None,
    q: str | None,
) -> list[dict[str, str | None]]:
    jobs_root = ctx.store.dest_dir("_").parent
    return list_session_jobs(jobs_root, status=status, q=q)


def _probe_ready(ctx: AppContext) -> tuple[bool, int]:
    """DATA_DIR writability and a Redis ping.

    The usual probe leaves no directory entry. A filesystem that rejects
    ``O_TMPFILE`` creates a short-lived ``.ready-`` file and unlinks it.
    ``jobs`` is this session's inflight count, or 0 when Redis does not answer.
    Ready requires both checks.
    """
    writable = _data_dir_writable(ctx.settings.data_dir)
    try:
        redis_ok = ctx.queue.health()
        jobs = ctx.queue.session_inflight(ctx.settings.session_id) if redis_ok else 0
    except QueueUnavailable:
        redis_ok = False
        jobs = 0
    return writable and redis_ok, jobs


# Kernels and filesystems that do not implement O_TMPFILE. A real write
# failure (ENOSPC, EACCES, EROFS) is not in this set.
_TMPFILE_UNSUPPORTED = frozenset(
    {
        errno.EINVAL,
        errno.EISDIR,
        errno.ENOSYS,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
    }
)


def _data_dir_writable(path: Path) -> bool:
    """True when ``path`` is a directory the process can create a file in.

    ``mkdir`` on an existing directory does not add a file. A path that is
    already a file fails here. The probe opens an unnamed inode with
    ``O_TMPFILE`` and writes one byte, so a full disk is not reported as
    writable and the scrape leaves no name in the directory. Filesystems
    that reject the flag create a short-lived ``.ready-`` file, write one
    byte, and unlink it.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    try:
        if not path.is_dir():
            return False
    except OSError:
        return False
    tmpfile = getattr(os, "O_TMPFILE", 0)
    if tmpfile:
        try:
            fd = os.open(path, tmpfile | os.O_WRONLY, 0o600)
        except OSError as exc:
            if exc.errno not in _TMPFILE_UNSUPPORTED:
                return False
        else:
            try:
                os.write(fd, b"x")
            except OSError:
                return False
            finally:
                os.close(fd)
            return True
    return _named_write_probe(path)


def _named_write_probe(path: Path) -> bool:
    """Create, write, and unlink a ``.ready-`` file. Used only without ``O_TMPFILE``."""
    try:
        fd, probe = mkstemp(prefix=".ready-", dir=path)
    except OSError:
        return False
    try:
        os.write(fd, b"x")
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe)
            except OSError:
                return False
    return True


@router.post(
    "/v1/context-jobs",
    status_code=202,
    response_model=JobBody,
    summary="Upload a workbook and start or reuse its job",
    responses=_errors(400, 409, 413, 422, 429, 503),
)
async def post_job(
    request: Request,
    file: Annotated[UploadFile | None, File()] = None,
    rebuild: Annotated[bool, Query()] = False,
) -> JSONResponse:
    ctx = _ctx(request)
    if file is None:
        raise ContextError("empty_file")
    filename = Path(file.filename or "upload.xlsx").name
    data = await file.read()
    await run_blocking(
        ctx,
        _validate_upload,
        filename,
        data,
        ctx.max_upload_bytes,
        ctx.pipeline.converter,
        ctx.settings.parse_streaming,
    )
    digest, job_id = await run_blocking(ctx, _digest_job, data)
    # Fsync, the publisher hash, and the enqueue share one worker thread.
    body = await run_blocking(
        ctx, _accept_upload, ctx, filename, data, digest, job_id, rebuild
    )
    if isinstance(body, dict) and isinstance(body.get("job_id"), str):
        body = dict(body)
        body["events_url"] = f"/v1/context-jobs/{body['job_id']}/events"
    return JSONResponse(body, status_code=202)


_READY_ARTIFACTS = (
    "context/context.json",
    "context/context.md",
    "graph/graph.json",
    "graph/graph.md",
)


def _running_body(job_id: str, dest: Path) -> dict[str, object]:
    meta = _load_meta(dest)
    if meta and meta.get("stage"):
        return {
            "job_id": job_id,
            "status": meta.get("status") or "running",
            "stage": meta.get("stage"),
        }
    return {"job_id": job_id, "status": "running", "stage": "running"}


def _disk_generation(meta: dict | None) -> int:
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("generation") or 0)
    except (TypeError, ValueError):
        return 0


def _digest_job(data: bytes) -> tuple[str, str]:
    digest = sha256_bytes(data)
    return digest, job_id_for(digest)


def _load_meta(dest: Path) -> dict | None:
    # meta.json is published with os.replace, so a reader does not take a flock.
    return read_job_record(dest)


def _retry_after(ctx: AppContext) -> dict[str, str]:
    return {"Retry-After": str(ctx.settings.job_retry_after_sec)}


class _JobStillRunning(Exception):
    """The previous id is still in flight. Do not enqueue over it."""


def _accept_upload(
    ctx: AppContext,
    filename: str,
    data: bytes,
    digest: str,
    job_id: str,
    rebuild: bool = False,
) -> dict[str, object]:
    """Fsync the book, hash the publisher, and enqueue. One thread.

    Dedup and stop run before ``dest/.lock``. The pipeline child holds that
    lock for the whole run, so a blocking acquire would wait until the book
    finished and could neither dedup nor cancel.
    """
    dest = ctx.store.dest_dir(job_id)
    shared = ctx.store.shared_dir(job_id)
    dest.mkdir(parents=True, exist_ok=True)
    shared.mkdir(parents=True, exist_ok=True)
    try:
        early = _inflight_response(ctx, job_id, dest, rebuild=rebuild)
        if early is not None:
            return early
        with file_lock(dest / ".lock", blocking=False) as locked:
            if not locked or run_lock_busy(dest):
                if rebuild:
                    raise _JobStillRunning
                return _dedup(ctx, job_id, dest)
            if not ensure_upload(shared, data, digest):
                raise _JobStillRunning
            return _enqueue_or_reuse(
                ctx, filename, digest, job_id, dest, shared, rebuild=rebuild
            )
    except _JobStillRunning as exc:
        raise ApiError(
            409,
            "job_still_running",
            headers=_retry_after(ctx),
        ) from exc
    except QueueUnavailable as exc:
        raise ApiError(
            503,
            "queue_unavailable",
            headers=_retry_after(ctx),
        ) from exc


def _retry_state(dest: Path, status: str | None) -> dict | None:
    """An old timeout can fence a started horse, never name or number a job."""
    stored = _load_meta(dest)
    if stored is not None or status != "started":
        return stored
    timeout = read_stamp(dest / "meta/meta.json")
    if (
        timeout.get("job_id") == dest.name and timeout.get("status") == "failed"
        and timeout.get("stage") == "failed" and timeout.get("error") == "TimeoutError"
        and set(timeout) <= {"job_id", "stage", "status", "error", "generation"}
    ):
        # Only the horse record can bind a generation to this queue.
        return {
            "status": "failed", "error": "TimeoutError",
            "generation": _disk_generation(read_stamp(dest / HORSE_FILE)),
        }
    return None


def _inflight_response(
    ctx: AppContext,
    job_id: str,
    dest: Path,
    *,
    rebuild: bool = False,
) -> dict[str, object] | None:
    """Return the current job, or None when the caller may enqueue.

    A ``started`` hash with a free run lock is abandoned after one recheck:
    the worker that would run ``on_horse_killed`` is already gone, and RQ
    keeps the hash until a later maintenance pass.

    A ``failed`` / ``queue_lost`` meta with that same inflight id is a corpse
    left when the worker died before ``on_horse_killed``. A dead horse is
    deleted and enqueued again. A held horse lock is still running (409).
    ``horse_owner_alive`` returning None is unknown, not dead.
    """
    settings = ctx.settings
    rq_id = rq_job_id(settings.session_id, job_id)
    status = ctx.queue.status(rq_id)
    stored = _retry_state(dest, status)
    corpse = _rechecked_queue_lost(ctx, rq_id, dest, stored, status)
    if corpse is True:
        return None
    if corpse is False:
        raise _JobStillRunning
    if _abandoned_started(ctx, rq_id, dest, stored, status):
        return None
    # meta.json is already failed, but RQ stays ``started`` until the horse
    # returns from perform_job. Dedup would hand that stale failure back.
    # Wait until the id leaves the inflight registries, then relaunch. A horse
    # that is still holding its lock after the grace is a live run.
    if _recorded_failure(stored) and _still_inflight(status, dest):
        if _wait_until_clear(ctx, rq_id, dest) or _recorded_failure_clear(dest, stored, status):
            return None
        raise _JobStillRunning
    if not _still_inflight(status, dest):
        return None
    if stored is None and status == "started" and not run_lock_busy(dest):
        # The child can finish before RQ releases the id. If its output
        # has already been lost, dedup would acknowledge a repair that
        # nobody will perform. Wait outside the job lock for that id only.
        repair = read_job_record(dest, for_rebuild=True)
        if repair and repair.get("status") in {"succeeded", "degraded", "needs_input"}:
            if _wait_until_clear(ctx, rq_id, dest):
                return None
            raise _JobStillRunning
    if rebuild:
        raise _JobStillRunning
    if not publisher_changed(stored):
        return _dedup(ctx, job_id, dest)
    ctx.queue.request_stop(rq_id)
    if not _wait_until_clear(ctx, rq_id, dest):
        raise _JobStillRunning
    return None


def _still_inflight(status: str | None, dest: Path) -> bool:
    return status in INFLIGHT_STATUSES or run_lock_busy(dest)


def _failed_queue_lost(stored: dict | None) -> bool:
    return (
        isinstance(stored, dict)
        and stored.get("status") == "failed"
        and stored.get("error") == "queue_lost"
    )


def _recorded_failure(stored: dict | None) -> bool:
    """The horse already stored a terminal failure other than ``queue_lost``.

    ``queue_lost`` is written by GET and keeps the corpse rules. Any other
    ``failed`` meta means the work has stopped. An RQ id that is still
    ``started`` is that horse leaving ``perform_job``, not a live run.
    """
    return (
        isinstance(stored, dict)
        and stored.get("status") == "failed"
        and stored.get("error") != "queue_lost"
    )


def _recorded_failure_clear(dest: Path, stored: dict | None, status: str | None) -> bool:
    """True when a recorded failure can be deleted and enqueued again.

    The run lock and the horse lock must be free. A held horse lock is the
    worker that just wrote the failure and may still save the RQ hash.
    """
    if not _recorded_failure(stored) or run_lock_busy(dest):
        return False
    if status not in INFLIGHT_STATUSES:
        return True
    return horse_owner_alive(dest, _disk_generation(stored)) is False


def _queue_lost_corpse(dest: Path, stored: dict | None, status: str | None) -> bool | None:
    """True when an inflight RQ id is a dead ``queue_lost`` record.

    False when the run lock or the horse lock is held. None when this is not
    a ``queue_lost`` failure, or the horse cannot be inspected. None is not
    a dead horse: a missing record and an unreadable lock both stay None.
    """
    if status not in INFLIGHT_STATUSES or not _failed_queue_lost(stored):
        return None
    if run_lock_busy(dest):
        return False
    alive = horse_owner_alive(dest, _disk_generation(stored))
    if alive is None:
        return None
    if alive:
        return False
    return True


def _rechecked_queue_lost(
    ctx: AppContext,
    rq_id: str,
    dest: Path,
    stored: dict | None,
    status: str | None,
) -> bool | None:
    """Second read so RQ's own abandoned-job cleanup can win the race.

    The first look only decides whether a recheck is worth doing. Redis down
    on the second read is ``QueueUnavailable``, not a relaunch.
    """
    if _queue_lost_corpse(dest, stored, status) is None:
        return None
    again = ctx.queue.status(rq_id)
    return _queue_lost_corpse(dest, _load_meta(dest), again)


def _started_without_child(status: str | None, dest: Path, stored: dict | None) -> bool:
    if status != "started" or run_lock_busy(dest):
        return False
    if not isinstance(stored, dict):
        return False
    return stored.get("status") in {"queued", "running"}


def _abandoned_started(
    ctx: AppContext,
    rq_id: str,
    dest: Path,
    stored: dict | None,
    status: str | None,
) -> bool:
    """True when the horse that owns this generation has exited.

    ``started`` plus a free run lock is not enough. The child takes the lock
    only after spawn, and that import can outlast
    ``JOB_PARENT_WATCH_INTERVAL_SEC``. The horse holds ``.horse.lock`` on the
    shared volume for the whole call. A held lock is still starting or
    finishing. No record yet is not a dead worker. PIDs are not compared:
    the API and the worker do not share a PID namespace.
    A second status read drops a horse that just returned and left ``started``.
    Redis down on that read is not abandoned.
    """
    if not _started_without_child(status, dest, stored):
        return False
    if horse_owner_alive(dest, _disk_generation(stored)) is not False:
        return False
    try:
        again = ctx.queue.status(rq_id)
    except QueueUnavailable:
        return False
    reloaded = _load_meta(dest)
    if not _started_without_child(again, dest, reloaded):
        return False
    return horse_owner_alive(dest, _disk_generation(reloaded)) is False


def _book_filename(dest: Path, *candidates: object) -> str | None:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
        if isinstance(candidate, dict):
            name = candidate.get("source_filename")
            if isinstance(name, str) and name:
                return name
    owner = dest / "owner.json"
    if not owner.is_file():
        return None
    try:
        payload = json.loads(owner.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    name = payload.get("source_filename")
    if isinstance(name, str) and name:
        return name
    return None


def _dedup(ctx: AppContext, job_id: str, dest: Path) -> dict[str, object]:
    stored = _load_meta(dest)
    log_event(
        _LOGGER,
        logging.INFO,
        "job_dedup",
        "duplicate post dropped",
        job_id=job_id,
        session_id=ctx.settings.session_id,
        queue=ctx.settings.queue_name,
        rq_job_id=rq_job_id(ctx.settings.session_id, job_id),
        status=None if stored is None else stored.get("status"),
        source_filename=_book_filename(dest, stored),
    )
    return _running_body(job_id, dest)


def _enqueue_or_reuse(
    ctx: AppContext,
    filename: str,
    digest: str,
    job_id: str,
    dest: Path,
    shared: Path,
    *,
    rebuild: bool = False,
) -> dict[str, object]:
    settings = ctx.settings
    queue = ctx.queue
    rq_id = rq_job_id(settings.session_id, job_id)
    status = queue.status(rq_id)
    stored = _retry_state(dest, status)
    # Re-check under the lock. Do not wait here: the pipeline child needs
    # this same lock, and a wait would deadlock a stop.
    # A queue_lost corpse is deleted below and enqueued as the same id.
    corpse = _queue_lost_corpse(dest, stored, status)
    if corpse is False:
        raise _JobStillRunning
    busy = run_lock_busy(dest) or (
        status in INFLIGHT_STATUSES and not _started_without_child(status, dest, stored)
    )
    if corpse is not True and busy and not _recorded_failure_clear(dest, stored, status):
        if rebuild or publisher_changed(stored):
            raise _JobStillRunning
        return _dedup(ctx, job_id, dest)
    ready = _ready_meta(dest, shared, settings)
    if ready and (
        ready.get("job_id", job_id) != job_id or ready.get("content_sha256", digest) != digest
    ):
        ready = None
    if ready is not None and not rebuild:
        owner = {"content_sha256": digest, "source_filename": ready.get("source_filename")}
        if "job_id" in ready and read_stamp(dest / "owner.json") != owner:
            write_json(dest / "owner.json", owner)
        log_event(
            _LOGGER,
            logging.INFO,
            "job_reuse",
            "finished job reused",
            job_id=job_id,
            status=ready.get("status"),
            stage=ready.get("stage"),
            source_filename=_book_filename(dest, filename, ready),
        )
        return {
            "job_id": job_id,
            "status": ready.get("status"),
            "stage": ready.get("stage"),
        }
    if status is not None:
        queue.delete(rq_id)
    if queue.session_inflight(settings.session_id) >= settings.job_queue_max_per_session:
        raise ApiError(429, "too_many_jobs", headers=_retry_after(ctx))
    # The horse is a lower bound on already used queue generations even
    # when both the last release and its status have been lost. Reusing an
    # earlier number can replay an old terminal event under the new claim.
    generation = max(
        next_generation(dest, stored), _disk_generation(read_stamp(dest / HORSE_FILE)) + 1,
        # Even a lost disk record cannot erase the job already observed in RQ.
        2 if status is not None else 1,
    )
    write_json(dest / "owner.json", {"content_sha256": digest, "source_filename": filename})
    # Session publications only. Keep meta so the stage map and generation
    # survive. Shared files stay until the child holds shared/books/{job_id}/.lock.
    # Physical damage is evaluated again under the book lock. Do not
    # force a second shared compile if another session has repaired it.
    shared.mkdir(parents=True, exist_ok=True)
    # A missing session document hides the job, but does not make a
    # verified shared layout stale. Only the stage decision may use an
    # incomplete operation. The worker checks the book under its lock.
    stages = stored or read_job_record(dest, for_rebuild=True)
    stale = "compile" if rebuild else stale_from_meta(stages)
    session_clear = stale if stale is not None else "layout"
    clear_downstream_artifacts(dest, stale_from=session_clear, drop_meta=False)
    operation = uuid4().hex
    # Publish owner, operation and repair hint in a single replacement.
    # A reader must never see a new queued operation with the old name.
    claim = {
        "job_id": job_id,
        "session": settings.session_id,
        "source_filename": filename,
        "content_sha256": digest,
        "operation": operation,
    }
    if stages:
        for field in ("publisher", "stages"):
            if field in stages:
                claim[field] = stages[field]
    record_rebuild_stage(dest, stale, generation=generation, claim=claim)
    if stale is not None:
        log_event(
            _LOGGER,
            logging.INFO,
            "snapshot_invalidated",
            "stale session artifacts invalidated",
            job_id=job_id,
            stale_from=stale,
        )

    payload = {
        "session_id": settings.session_id,
        "job_id": job_id,
        "data_dir": str(settings.data_dir),
        "generation": generation,
        "operation": operation,
        "source_filename": filename,
    }
    try:
        queue.enqueue(payload)
    except DuplicateEnqueue:
        log_event(
            _LOGGER,
            logging.INFO,
            "job_dedup",
            "duplicate post dropped",
            job_id=job_id,
            session_id=settings.session_id,
            queue=settings.queue_name,
            rq_job_id=rq_id,
            source_filename=filename or None,
        )
        return _running_body(job_id, dest)
    emit_progress(
        settings,
        session_id=settings.session_id,
        job_id=job_id,
        event="queued",
        operation=operation,
        status="queued",
        stage="queued",
        generation=generation,
    )
    return {"job_id": job_id, "status": "queued", "stage": "queued"}


def _wait_until_clear(ctx: AppContext, rq_id: str, dest: Path) -> bool:
    """True when the id is gone and the run lock is free.

    False when the grace expires and the id is still in flight. The caller
    must not delete that id or enqueue another generation over it.
    """
    settings = ctx.settings
    deadline = time.monotonic() + settings.job_terminate_grace_sec + settings.job_kill_grace_sec
    while True:
        status = ctx.queue.status(rq_id)
        if status not in INFLIGHT_STATUSES and not run_lock_busy(dest):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _queue_lost(ctx: AppContext, job_id: str, dest: Path, meta: dict) -> bool:
    if meta.get("status") not in {"queued", "running"}:
        return False
    if run_lock_busy(dest):
        return False
    rq_id = rq_job_id(ctx.settings.session_id, job_id)
    try:
        status = ctx.queue.status(rq_id)
    except QueueUnavailable:
        return False
    if status in LOST_STATUSES:
        return True
    return _abandoned_started(ctx, rq_id, dest, meta, status)


def _ready_meta(dest: Path, book: Path, settings: Settings) -> dict | None:
    if not all((dest / name).is_file() for name in _READY_ARTIFACTS):
        return None
    meta = _load_meta(dest)
    if meta is None:
        # A pre-stage POST could leave just a completion receipt for
        # these four files. It can satisfy a repeat upload under lock,
        # never identify a queue operation or supply a generation.
        receipt = read_stamp(dest / "meta/meta.json")
        if (
            set(receipt) != {"status", "stage", "publisher"}
            or receipt["status"] != "succeeded" or receipt["stage"] != "done"
            or pre_stage_evidence(dest, book, receipt=True) is None
        ):
            return None
        meta = receipt
    if meta.get("status") in {"queued", "running", "failed", None}:
        return None
    if not publisher_matches(meta):
        return None
    # Pre-stage snapshots have only the four exported documents.
    staged = (
        "stages" in meta or "generation" in meta or (dest / PUBLICATION).exists()
        or (dest / "graph/index.parquet").exists() or (book / "source.xls").exists()
    )
    if staged and stale_artifacts(dest, book, settings):
        return None
    return meta


@router.get(
    "/v1/context-jobs/{job_id}",
    response_model=JobBody,
    summary="Job status",
    responses={202: {"model": JobBody}, **_errors(404)},
)
async def get_job(request: Request, job_id: str) -> JSONResponse:
    _check_job_id(job_id)
    ctx = _ctx(request)
    # meta.json is read without a flock. The run lock, the horse lock, and
    # every RQ call inside _read_job use the API thread limiter.
    meta = await run_blocking(ctx, _read_job, ctx, job_id)
    if meta is None or meta.get("job_id", job_id) != job_id:
        raise ApiError(404, "not_found")
    # A missing meta.json during a live run is still working, same as 202 on POST.
    code = 202 if meta.pop("_inflight_without_meta", None) else 200
    return JSONResponse(_job_body(job_id, meta), status_code=code)


def _read_job(ctx: AppContext, job_id: str) -> dict | None:
    dest = ctx.store.dest_dir(job_id)
    if not dest.exists():
        return None
    meta = _load_meta(dest)
    if meta and meta.get("job_id", job_id) != job_id:
        return None
    if meta is None:
        # The child unlinks meta.json while it rebuilds. A missing or
        # unreadable file is the live run, not an HTTP 500 and not a loss.
        return _inflight_without_meta(ctx, job_id, dest)
    # The lost probe stays outside dest/.lock. The pipeline child holds that
    # lock for the whole run, and the write below must not wait on it.
    if not _queue_lost(ctx, job_id, dest, meta):
        return meta
    # POST writes queued meta and enqueues under this same lock. Marking
    # lost in that window would report failed for a job that is about to run.
    # A busy lock means that window, or the pipeline, is in progress.
    with file_lock(dest / ".lock", blocking=False) as locked:
        if not locked:
            return _load_meta(dest) or meta
        current = _load_meta(dest)
        if current is None or not _lost_now(ctx, job_id, dest, current):
            return current
        generation = _disk_generation(current)
        mark_job_failed(dest, job_id, "queue_lost", generation)
        log_event(
            _LOGGER,
            logging.WARNING,
            "job_queue_lost",
            "queued job is missing from the queue",
            job_id=job_id,
            session_id=ctx.settings.session_id,
            queue=ctx.settings.queue_name,
            generation=generation,
            error_code="queue_lost",
        )
        reloaded = _load_meta(dest)
        return reloaded if reloaded is not None else current


def _inflight_without_meta(ctx: AppContext, job_id: str, dest: Path) -> dict | None:
    """A live queue job whose meta.json is gone for a moment.

    ``scheduled`` and ``deferred`` are the shared-cache wait. They stay
    queued. Redis down is a 404, not a 500 and not ``queue_lost``.
    """
    running = run_lock_busy(dest)
    try:
        status = ctx.queue.status(rq_job_id(ctx.settings.session_id, job_id))
    except QueueUnavailable:
        status = "started" if running else None
    if not running and status not in INFLIGHT_STATUSES:
        return None
    live = "running" if running or status == "started" else "queued"
    return {
        "job_id": job_id,
        "status": live,
        "stage": live,
        "_inflight_without_meta": True,
    }


def _lost_now(ctx: AppContext, job_id: str, dest: Path, meta: dict) -> bool:
    """Same as ``_queue_lost`` without the abandoned-job pause.

    The caller already waited once. This is the check under ``dest/.lock``.
    """
    if meta.get("status") not in {"queued", "running"}:
        return False
    if run_lock_busy(dest):
        return False
    try:
        status = ctx.queue.status(rq_job_id(ctx.settings.session_id, job_id))
    except QueueUnavailable:
        return False
    if status in LOST_STATUSES:
        return True
    # A started job is lost only when its horse lock is free. A held lock
    # means the horse is still importing the child. The check is a flock on
    # the shared volume, not a PID in this container.
    return (
        _started_without_child(status, dest, meta)
        and horse_owner_alive(dest, _disk_generation(meta)) is False
    )


# Short sentences this process writes itself. Converter stderr and workbook
# paths stay in the log and in meta.json, not in the job response.
_PUBLIC_DETAIL = frozenset({"workbook_too_large", "shared_cache_busy"})


def _job_body(job_id: str, meta: dict) -> dict:
    body = {
        "job_id": job_id,
        "status": meta.get("status"),
        "stage": meta.get("stage"),
        "warnings": meta.get("warnings") or [],
        "error": meta.get("error"),
    }
    detail = meta.get("detail")
    if detail and meta.get("error") in _PUBLIC_DETAIL:
        body["detail"] = detail
    if meta.get("status") not in {"queued", "running", None}:
        body["context_json_url"] = f"/v1/context-jobs/{job_id}/context.json"
        body["context_md_url"] = f"/v1/context-jobs/{job_id}/context.md"
        body["graph_json_url"] = f"/v1/context-jobs/{job_id}/graph.json"
        body["graph_md_url"] = f"/v1/context-jobs/{job_id}/graph.md"
    return body


def _validate_upload(
    filename: str, data: bytes, max_bytes: int, converter: XlsConverter, streaming: bool = True
) -> None:
    suffix = Path(filename).suffix.lower()
    if suffix not in _ALLOWED:
        raise ContextError("unsupported_media_type", suffix or "missing")
    if not data:
        raise ContextError("empty_file")
    if len(data) > max_bytes:
        raise ContextError("file_too_large")
    legacy = is_ole2(data)
    if suffix == ".xls" and not legacy and not data.startswith(b"PK"):
        raise ContextError("unsupported_media_type", "not an Excel workbook")
    with NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        if legacy:
            # Converted in the job process; refuse here what cannot be converted.
            check_legacy_workbook(Path(tmp.name), converter)
            return
        zf = open_xlsx_zip(Path(tmp.name), streaming=streaming)
        zf.close()
