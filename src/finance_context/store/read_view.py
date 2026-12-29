"""Read a selected set of local artifacts through verified open descriptions.

DuckDB accepts file names, and can reopen a Parquet file many times. A procfs
descriptor path keeps those opens on the selected inode even after a rename.
The logical paths are still used for selection, receipts and cache keys.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from finance_context.store.publication import FileSnapshot


class InputChanged(OSError):
    """The open file does not belong to the selected snapshot."""


def identity(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def verify(part: FileSnapshot, descriptor: int) -> None:
    if identity(os.fstat(descriptor)) != part.identity:
        raise InputChanged(part.path)


_ACTIVE: ContextVar[dict[Path, Path] | None] = ContextVar("active_files", default=None)


def read_path(path: Path) -> Path:
    selected = _ACTIVE.get()
    return selected.get(path, path) if selected else path


@contextmanager
def open_inputs(*parts: FileSnapshot) -> Iterator[None]:
    """Open the entire read set before decoding. No handles escape this scope."""
    with ExitStack() as stack:
        files = {}
        paths = dict(_ACTIVE.get() or {})
        for part in parts:
            if not part.identity:
                continue
            try:
                handle = stack.enter_context(part.path.open("rb"))
            except OSError as exc:
                raise InputChanged(part.path) from exc
            descriptor = handle.fileno()
            verify(part, descriptor)
            paths[part.path] = Path(f"/proc/self/fd/{descriptor}")
            files[part] = descriptor
        token = _ACTIVE.set(paths)
        try:
            yield
            for part, descriptor in files.items():
                verify(part, descriptor)
        finally:
            _ACTIVE.reset(token)
