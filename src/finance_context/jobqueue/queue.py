"""RQ adapter. Callers talk to ``JobQueue`` and do not import RQ."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, TypeVar
from urllib.parse import urlsplit

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, Retry
from rq.command import send_stop_job_command
from rq.exceptions import DuplicateJobError, InvalidJobOperation, NoSuchJobError
from rq.job import Job, JobStatus, parse_job_id
from rq.registry import DeferredJobRegistry, ScheduledJobRegistry, StartedJobRegistry
from rq.serializers import JSONSerializer

from finance_context.observability import log_event
from finance_context.settings import Settings

_LOGGER = logging.getLogger("finance_context.jobqueue")
_T = TypeVar("_T")

_BOOK_ID = re.compile(r"^[0-9a-f]{64}$")
_EXECUTE = "finance_context.jobqueue.jobs.execute_job"

# Queued, running, or waiting for a delayed retry. These hold a session slot.
INFLIGHT_STATUSES = frozenset(
    {
        JobStatus.QUEUED.value,
        JobStatus.STARTED.value,
        JobStatus.DEFERRED.value,
        JobStatus.SCHEDULED.value,
    }
)
# meta.json is queued or running, the run lock is free, and RQ looks like this:
# the job is gone. ``stopped`` is not here: the horse may still be exiting.
LOST_STATUSES = frozenset(
    {
        None,
        JobStatus.FAILED.value,
        JobStatus.CANCELED.value,
        JobStatus.FINISHED.value,
    }
)


class QueueUnavailable(Exception):
    """Redis cannot be reached. The API maps this to 503."""


class OperationMismatch(QueueUnavailable):
    """A live RQ job cannot be attributed to the operation on disk."""


class DuplicateEnqueue(Exception):
    """A job with this id is already in Redis. The caller decides dedup or replace."""

    def __init__(self, rq_id: str) -> None:
        super().__init__(rq_id)
        self.rq_id = rq_id


class JobQueue(Protocol):
    def enqueue(self, payload: dict[str, object]) -> str: ...

    def status(self, rq_id: str) -> str | None: ...

    def previous_generation(self, session: str, job_id: str) -> int: ...

    def session_inflight(self, session_id: str) -> int: ...

    def request_stop(self, rq_id: str) -> None: ...

    def delete(self, rq_id: str) -> None: ...

    def health(self) -> bool: ...


def rq_job_id(session_id: str, job_id: str) -> str:
    """``{SESSION_ID}--{job_id}``. The book id is 64 hex characters."""
    if _BOOK_ID.fullmatch(job_id) is None:
        raise ValueError("job_id must be 64 hex characters")
    return f"{session_id}--{job_id}"


def job_belongs(session_id: str, rq_id: str) -> bool:
    """True when ``rq_id`` is this session's book.

    A session may itself contain ``--``, so a prefix check is not enough.
    The remainder after ``{session}--`` has to be exactly 64 hex characters.
    """
    prefix = f"{session_id}--"
    if not rq_id.startswith(prefix):
        return False
    return _BOOK_ID.fullmatch(rq_id[len(prefix) :]) is not None


def redis_client(settings: Settings, **kwargs: float | str) -> Redis:
    """One Redis client for the API, the worker, and ``worker --check``.

    Credential kwargs are omitted when both settings are empty, so a
    credential-less URL does not send AUTH.
    """
    url, credentials = settings.redis_from_url_args()
    kwargs.update(credentials)
    return Redis.from_url(url, **kwargs)


def redis_target(url: str) -> dict[str, object]:
    """Scheme, host, port, and db. The userinfo, which may be a password, is dropped."""
    parts = urlsplit(url)
    if parts.scheme == "unix":
        return {"redis_scheme": "unix", "path": parts.path}
    db = parts.path.lstrip("/")
    fields: dict[str, object] = {
        "redis_scheme": parts.scheme,
        "redis_host": parts.hostname,
        "redis_port": parts.port,
    }
    if db:
        fields["redis_db"] = db
    return fields


class RQJobQueue:
    """One shared RQ queue. The session lives in the job id and the payload."""

    def __init__(self, settings: Settings, *, timeout: float | None = None) -> None:
        self._settings = settings
        self._serializer = JSONSerializer
        kwargs: dict[str, float] = {}
        if timeout is not None:
            kwargs["socket_connect_timeout"] = timeout
            kwargs["socket_timeout"] = timeout
        self._redis = redis_client(settings, **kwargs)
        self._queue = Queue(
            settings.queue_name,
            connection=self._redis,
            serializer=self._serializer,
        )

    @classmethod
    def from_settings(cls, settings: Settings, *, connect_timeout: bool = False) -> RQJobQueue:
        timeout = settings.redis_connect_timeout_sec if connect_timeout else None
        return cls(settings, timeout=timeout)

    def enqueue(self, payload: dict[str, object]) -> str:
        session_id = str(payload["session_id"])
        job_id = str(payload["job_id"])
        rq_id = rq_job_id(session_id, job_id)
        settings = self._settings
        retry = None
        if settings.job_retry_on_lost > 0:
            # interval 0 requeues the same job object. enqueue_in drops unique (rq#2499).
            retry = Retry(max=settings.job_retry_on_lost, interval=0)
        ttl = settings.queue_job_ttl_sec or None

        def _enqueue() -> Job:
            return self._queue.enqueue(
                _EXECUTE,
                payload,
                job_id=rq_id,
                unique=True,
                job_timeout=settings.queue_job_timeout_sec(),
                result_ttl=settings.queue_result_ttl_sec,
                failure_ttl=settings.queue_failure_ttl_sec,
                ttl=ttl,
                retry=retry,
            )

        try:
            job = self._guard(_enqueue)
        except DuplicateJobError as exc:
            raise DuplicateEnqueue(rq_id) from exc
        raw_name = payload.get("source_filename")
        log_event(
            _LOGGER,
            logging.INFO,
            "job_enqueued",
            "job enqueued",
            job_id=job_id,
            rq_job_id=job.id,
            session_id=session_id,
            queue=settings.queue_name,
            generation=payload.get("generation"),
            source_filename=raw_name if isinstance(raw_name, str) and raw_name else None,
        )
        return job.id

    def status(self, rq_id: str) -> str | None:
        def _status() -> str | None:
            try:
                job = Job.fetch(rq_id, connection=self._redis, serializer=self._serializer)
            except (NoSuchJobError, InvalidJobOperation):
                return None
            current = job.get_status()
            return str(current.value)

        return self._guard(_status)

    def previous_generation(self, session: str, job_id: str) -> int:
        """Read the actual RQ payload before deleting or replacing a finished job."""
        rq_id = rq_job_id(session, job_id)

        def previous() -> int:
            try:
                job = Job.fetch(rq_id, connection=self._redis, serializer=self._serializer)
            except NoSuchJobError:
                return 0
            args = job.args
            payload = args[0] if len(args) == 1 and isinstance(args[0], dict) else {}
            generation = payload.get("generation")
            root = payload.get("data_dir")
            if (
                job.origin != self._queue.name or job.func_name != _EXECUTE
                or payload.get("session_id") != session or payload.get("job_id") != job_id
                or not isinstance(root, str) or not root
                or Path(root).resolve() != self._settings.data_dir.resolve()
                or type(generation) is not int or generation < 1
            ):
                raise OperationMismatch("cannot confirm previous session job")
            if job.get_status(refresh=False) in INFLIGHT_STATUSES:
                from finance_context.app.operation import binding, session_meta
                from finance_context.store.paths import session_job_dir

                dest = session_job_dir(self._settings.data_dir, job_id, session)
                record = binding(dest)
                if "operation" in payload or (dest / "operation.json").exists():
                    if (not record or record["generation"] != generation
                            or record["operation"] != payload.get("operation")):
                        raise OperationMismatch("different active operation")
                else:
                    # Pre-token RQ jobs carry session, root, job and generation.
                    # During a rebuild meta can temporarily disappear. The live
                    # queue still proves activity, never a completed publication.
                    meta = session_meta(dest)
                    if meta is not None and meta.get("generation") != generation:
                        raise OperationMismatch("different legacy generation")
            return generation

        return self._guard(previous)

    def session_inflight(self, session_id: str) -> int:
        def _count() -> int:
            ids: set[str] = set()
            for raw in self._queue.get_job_ids():
                ids.add(_text(raw))
            for registry_cls in (
                StartedJobRegistry,
                ScheduledJobRegistry,
                DeferredJobRegistry,
            ):
                registry = registry_cls(
                    name=self._queue.name,
                    connection=self._redis,
                    serializer=self._serializer,
                )
                for raw in registry.get_job_ids(cleanup=False):
                    ids.add(parse_job_id(_text(raw)))
            return sum(1 for rq_id in ids if job_belongs(session_id, rq_id))

        return self._guard(_count)

    def request_stop(self, rq_id: str) -> None:
        """Cancel a queued job, or tell the worker to stop a started one."""

        def _stop() -> None:
            current = self.status(rq_id)
            if current is None:
                return
            if current == JobStatus.STARTED:
                try:
                    send_stop_job_command(self._redis, rq_id, serializer=self._serializer)
                except (InvalidJobOperation, NoSuchJobError):
                    return
                return
            if current not in {
                JobStatus.QUEUED,
                JobStatus.SCHEDULED,
                JobStatus.DEFERRED,
                JobStatus.CREATED,
            }:
                return
            try:
                job = Job.fetch(rq_id, connection=self._redis, serializer=self._serializer)
                job.cancel()
            except (InvalidJobOperation, NoSuchJobError):
                return

        self._guard(_stop)

    def delete(self, rq_id: str) -> None:
        """Drop the Redis record so unique=True does not block a real rerun.

        ``Job.delete`` does not remove a STARTED id from ``StartedJobRegistry``
        (it only drops execution keys it can still see). Sweep the inflight
        registries first, then delete the hash, then sweep again so a member
        written during ``delete`` does not keep the id.
        """

        def _delete() -> None:
            self._drop_inflight_membership(rq_id)
            try:
                job = Job.fetch(rq_id, connection=self._redis, serializer=self._serializer)
            except NoSuchJobError:
                return
            try:
                job.delete()
            except (InvalidJobOperation, NoSuchJobError):
                return
            self._drop_inflight_membership(rq_id)

        self._guard(_delete)

    def _drop_inflight_membership(self, rq_id: str) -> None:
        """Remove ``rq_id`` from the queue list and every inflight registry."""
        self._redis.lrem(self._queue.key, 0, rq_id)
        for registry_cls in (
            StartedJobRegistry,
            ScheduledJobRegistry,
            DeferredJobRegistry,
        ):
            registry = registry_cls(
                name=self._queue.name,
                connection=self._redis,
                serializer=self._serializer,
            )
            members = self._redis.zrange(registry.key, 0, -1)
            doomed = [raw for raw in members if _registry_member_is(raw, rq_id)]
            if doomed:
                self._redis.zrem(registry.key, *doomed)

    def health(self) -> bool:
        def _ping() -> bool:
            return bool(self._redis.ping())

        return self._guard(_ping)

    def _guard(self, fn: Callable[[], _T]) -> _T:
        try:
            return fn()
        except DuplicateJobError:
            raise
        except (RedisError, TimeoutError, ConnectionError, OSError) as exc:
            raise QueueUnavailable("Redis is unavailable") from exc


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


def _registry_member_is(raw: object, rq_id: str) -> bool:
    """True for a bare id or an RQ execution key ``{id}:{execution}``."""
    member = _text(raw)
    return member == rq_id or member.startswith(f"{rq_id}:")
