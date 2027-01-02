"""Session operation evidence, independent of the rebuildable report metadata."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from finance_context.app.ids import job_id_for
from finance_context.store.fs import write_json
from finance_context.store.paths import shared_book_dir
from finance_context.store.receipt import readable


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def binding(dest: Path) -> dict | None:
    record = _read(dest / "operation.json")
    if (
        record is not None and record.get("session_id") == dest.parent.parent.name
        and record.get("job_id") == dest.name
        and isinstance(record.get("operation"), str) and record["operation"]
        and type(record.get("generation")) is int and record["generation"] > 0
    ):
        return record
    return None


def reserve(dest: Path, generation: int) -> str:
    token = uuid4().hex
    write_json(dest / "operation.json", {
        "job_id": dest.name, "session_id": dest.parent.parent.name,
        "generation": generation, "operation": token,
    })
    return token


def operation_for(dest: Path, generation: int) -> dict:
    record = binding(dest)
    if record and record["generation"] == generation:
        return {"operation": record["operation"]}
    return {}


def legacy_generation(dest: Path) -> int:
    """Recover the old upload counter, independently of report readability.

    Only pre-operation metadata with a separate matching upload owner may seed
    the counter. An interrupted export or a bare status is not an upload.
    """
    meta = _read(dest / "meta/meta.json")
    if not meta or "operation" in meta or (dest / "operation.json").exists():
        return 0
    if not _legacy_upload(dest, meta):
        return 0
    number = meta.get("generation")
    return number if type(number) is int and number > 0 else 0


def _legacy_upload(dest: Path, meta: dict) -> bool:
    if ("cli_generation" in meta or meta.get("job_id") != dest.name
            or type(meta.get("generation")) is not int or meta["generation"] < 1
            or (dest / "source.xls").exists() or (dest / "source/source.xlsx").exists()):
        return False
    owner = _read(dest / "owner.json")
    digest = meta.get("content_sha256")
    return bool(
        owner and "operation" not in owner and isinstance(digest, str)
        and job_id_for(digest) == dest.name and owner.get("content_sha256") == digest
    )


def session_meta(dest: Path) -> dict | None:
    """Never use exported stage maps as a session operation counter."""
    meta = _read(dest / "meta/meta.json")
    if not meta or "cli_generation" in meta or meta.get("job_id", dest.name) != dest.name:
        return None
    # These witnesses survive deletion of optional fields in the report.
    managed = (
        "stages" in meta or (dest / "owner.json").exists()
        or (dest / "source.xls").exists() or (dest / "source/source.xlsx").exists()
        or ("generation" in meta and "content_sha256" in meta)
    )
    if "operation" in meta or (dest / "operation.json").exists():
        record = binding(dest)
        if (not record or record["operation"] != meta.get("operation")
                or type(meta.get("generation")) is not int
                or record["generation"] != meta["generation"]):
            return None
    # Pre-upgrade uploads kept their owner outside the replaceable meta directory.
    # Bare job snapshots (no workbook or stage map) are still readable.
    elif managed and not _legacy_upload(dest, meta):
        return None
    if meta.get("status") in ("succeeded", "degraded", "needs_input") and (
        managed or ("operation" in meta and meta.get("stage") == "done")
    ):
        digest = meta.get("content_sha256")
        if not isinstance(digest, str) or job_id_for(digest) != dest.name:
            return None
        # Reopening a damaged upload must not announce a successful report
        # on the status, listing or SSE path while the same read is refused.
        book = shared_book_dir(dest.parents[3], dest.name)
        if not readable(dest, book, summary=True):
            return None
    return meta
