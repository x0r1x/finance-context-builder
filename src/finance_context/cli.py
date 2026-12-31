from __future__ import annotations

import json
import os
import signal
from contextlib import ExitStack
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

from finance_context.adapters.disk_store import DiskStore
from finance_context.app.artifacts import ensure_upload, stale_artifacts
from finance_context.app.ids import job_id_for, sha256_bytes
from finance_context.app.pipeline import Pipeline, execute_job, mark_job_failed
from finance_context.app.publisher import publisher_matches, stale_from_meta
from finance_context.app.shared_cache import record_rebuild_stage
from finance_context.errors import ContextError
from finance_context.jobqueue.embedded import start_for_serve, stop_for_serve
from finance_context.jobqueue.parents import arm_embedded_parent
from finance_context.jobqueue.pool import serve_workers, worker_check
from finance_context.jobqueue.queue import LOST_STATUSES, QueueUnavailable, RQJobQueue, rq_job_id
from finance_context.jobqueue.spawn import RUN_LOCK, horse_lock_held
from finance_context.memory import MEMORY_ERROR_DETAIL, out_of_memory
from finance_context.observability import configure_logging
from finance_context.settings import DEFAULT_DATA_DIR, Settings
from finance_context.store.filesystem import ensure_data_dir_local
from finance_context.store.fs import file_lock, write_json
from finance_context.store.publication import job_matches, next_generation

app = typer.Typer(no_args_is_help=True, add_completion=False)


def _read_meta(dest: Path) -> dict | None:
    meta_path = dest / "meta" / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return meta if isinstance(meta, dict) else None


def _read_owner(dest: Path) -> dict:
    path = dest / "owner.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _first_cli_claim(meta: dict) -> bool:
    # Before the first stage older CLIs wrote only these fields. A POST
    # already had a job id and source fields when it released .lock.
    initial = {"status": "queued", "stage": "queued", "rebuild_from": "compile", "generation": 1}
    return meta == initial or meta == {**initial, "cli_generation": 1}


def _interrupted_build(
    meta: dict, same_source: bool, job_id: str, settings: Settings,
) -> bool:
    """Identify a CLI claim under .lock. RUN_LOCK still fences a live CLI."""
    if meta.get("generation") and meta.get("cli_generation") == meta["generation"]:
        return meta.get("status") in {"queued", "running"}
    if (
        same_source and meta.get("status") == "running" and meta.get("job_id") == job_id
        and meta.get("generation") and "cli_generation" not in meta
    ):
        # Pre-claim CLIs lost the marker on entering parse. With all file
        # locks held, apply the same queue-loss test as a status request.
        try:
            queue = RQJobQueue.from_settings(settings, connect_timeout=True)
            return queue.status(rq_job_id(settings.session_id, job_id)) in LOST_STATUSES
        except QueueUnavailable:
            return False
    return same_source and _first_cli_claim(meta)


@app.command()
def build(
    source: Path,
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    data_dir: Annotated[Path, typer.Option("--data-dir")] = DEFAULT_DATA_DIR,
) -> None:
    """Parse an Excel workbook and write context and graph as JSON and Markdown."""
    settings = Settings(data_dir=data_dir)
    configure_logging(level=settings.log_level, json_output=False)
    ensure_data_dir_local(
        settings.data_dir,
        allow_network=settings.data_dir_allow_network_fs,
    )
    data = source.read_bytes()
    digest = sha256_bytes(data)
    job_id = job_id_for(digest)
    store = DiskStore(data_dir, session_id=settings.session_id)
    export = output is not None
    if output is None:
        dest = store.dest_dir(job_id)
        shared: Path | None = store.shared_dir(job_id)
    else:
        dest = output
        shared = None
    dest.mkdir(parents=True, exist_ok=True)
    book = shared or dest
    book.mkdir(parents=True, exist_ok=True)
    published = (
        dest / "context" / "context.json",
        dest / "context" / "context.md",
        dest / "graph" / "graph.json",
        dest / "graph" / "graph.md",
    )
    # POST and queue-loss detection observe this same lock between
    # recording a generation and taking the pipeline's session lock.
    with ExitStack() as run:
        with file_lock(dest / ".lock", blocking=False) as locked:
            meta = _read_meta(dest) or {}
            source_changed = _read_owner(dest).get("content_sha256") != digest
            busy = meta.get("status") in {"queued", "running"}
            if (
                not locked or horse_lock_held(dest) is not False
                or not run.enter_context(file_lock(dest / RUN_LOCK, blocking=False))
                or (busy and not _interrupted_build(meta, not source_changed, job_id, settings))
            ):
                raise typer.BadParameter("job is already queued or running")
            if not ensure_upload(book, data, digest, book_locked=shared is None):
                raise typer.BadParameter("shared book is busy")
            if (
                not source_changed and meta.get("status") == "succeeded"
                and publisher_matches(meta)
                and stale_artifacts(dest, book, settings, job_id=job_id, export=export) is None
            ):
                for path in published:
                    typer.echo(path)
                typer.echo("reused")
                return
            write_json(
                dest / "owner.json",
                {"content_sha256": digest, "source_filename": source.name},
            )
            # A crash before the first stage leaves only this claim. Scope
            # it as strictly as the eventual result, including for -o.
            claim = {
                "job_id": job_id, "source_filename": source.name, "content_sha256": digest,
                **({"mode": "export"} if export else {"session": settings.session_id}),
            }
            # Recover the first CLI generation under both locks only. An
            # unscoped record never establishes session ownership for HTTP.
            if not source_changed and _first_cli_claim(meta):
                meta = {**meta, **claim}
            if not source_changed and job_matches(dest, meta, export=export, for_rebuild=True):
                for key in ("publisher", "stages"):
                    if key in meta:
                        claim[key] = meta[key]
            stale = "compile" if source_changed else stale_from_meta(claim)
            generation = next_generation(dest, meta, export=export)
            record_rebuild_stage(dest, stale, generation=generation, cli=True, claim=claim)
        try:
            doc = execute_job(
                Pipeline(settings, export=export),
                dest,
                job_id=job_id,
                source_filename=source.name,
                content_sha256=digest,
                shared_dir=shared,
                generation=generation,
            )
        except ContextError as exc:
            mark_job_failed(dest, job_id, exc.code, generation, detail=exc.detail or None)
            typer.echo(f"failed: {exc}", err=True)
            raise typer.Exit(code=1) from None
        except Exception as exc:
            if not out_of_memory(exc):
                mark_job_failed(dest, job_id, type(exc).__name__, generation)
                raise
            mark_job_failed(
                dest, job_id, "workbook_too_large", generation, detail=MEMORY_ERROR_DETAIL
            )
            typer.echo(f"failed: workbook_too_large: {MEMORY_ERROR_DETAIL}", err=True)
            raise typer.Exit(code=1) from None
        for path in published:
            typer.echo(path)
        typer.echo(doc.meta.status)


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8080,
    data_dir: Annotated[Path | None, typer.Option("--data-dir")] = None,
) -> None:
    """Serve the API. The RQ pool starts as a child unless EMBEDDED_WORKER is false."""
    if data_dir is not None:
        os.environ["DATA_DIR"] = str(data_dir)
    settings = Settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)
    # The child has to be up before the socket accepts traffic. workers=1 keeps
    # this process, and the supervisor flag, in the process that serves /readyz.
    supervisor = start_for_serve(settings)
    # uvicorn restores the previous handler and re-raises SIGTERM after the
    # socket closes, which skips a finally. Stop the child from that handler.
    previous_term = signal.getsignal(signal.SIGTERM)
    previous_int = signal.getsignal(signal.SIGINT)

    def _stop_child(signum: int, frame: object) -> None:
        del frame
        stop_for_serve(supervisor)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, _stop_child)
    signal.signal(signal.SIGINT, _stop_child)
    try:
        uvicorn.run(
            "finance_context.api.app:app_from_env",
            host=host,
            port=port,
            factory=True,
            workers=1,
        )
    finally:
        stop_for_serve(supervisor)
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


@app.command()
def worker(
    data_dir: Annotated[Path | None, typer.Option("--data-dir")] = None,
    check: Annotated[bool, typer.Option("--check")] = False,
) -> None:
    """Run the shared job queue, or check Redis and DATA_DIR and exit."""
    if data_dir is not None:
        os.environ["DATA_DIR"] = str(data_dir)
    settings = Settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)
    if os.environ.get("FINANCE_CONTEXT_EMBEDDED_WORKER") == "1":
        arm_embedded_parent(settings.job_parent_watch_interval_sec)
    if check:
        raise typer.Exit(code=worker_check(settings))
    serve_workers(settings)


if __name__ == "__main__":
    app()
