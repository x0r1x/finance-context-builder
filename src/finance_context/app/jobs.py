"""Session job list. Use the same operation ownership checks as status and SSE."""

from __future__ import annotations

from pathlib import Path

from finance_context.app.operation import session_meta


def list_session_jobs(
    jobs_root: Path,
    *,
    status: str | None = None,
    q: str | None = None,
) -> list[dict[str, str | None]]:
    """Jobs of one session, sorted by job_id. Unreadable meta is skipped."""
    if not jobs_root.is_dir():
        return []
    needle = (q or "").strip().casefold()
    items: list[dict[str, str | None]] = []
    root = jobs_root.resolve()
    for path in jobs_root.iterdir():
        if not path.is_dir():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved != root.joinpath(path.name):
            continue
        meta = session_meta(path)
        if meta is None:
            continue
        if status is not None and meta.get("status") != status:
            continue
        filename = meta.get("source_filename")
        if needle:
            if not isinstance(filename, str) or needle not in filename.casefold():
                continue
        items.append(
            {
                "job_id": str(meta.get("job_id") or path.name),
                "status": _text(meta.get("status")),
                "stage": _text(meta.get("stage")),
                "source_filename": filename if isinstance(filename, str) else None,
                "content_sha256": _text(meta.get("content_sha256")),
                "schema_version": _text(meta.get("schema_version")),
            }
        )
    items.sort(key=lambda item: item["job_id"] or "")
    return items


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None
