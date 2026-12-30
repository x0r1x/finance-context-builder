from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq

from finance_context.app.publisher import STAGE_ORDER, stamped_stages
from finance_context.excel.legacy import LEGACY_SOURCE, SOURCE, conversion_current, source_name
from finance_context.formulas.csr import bind_range_node_min_cells, reset_range_node_min_cells
from finance_context.formulas.stage import COMPILE_FILES, ir_is_current
from finance_context.settings import Settings
from finance_context.store.fs import atomic_write_bytes, file_lock, write_json
from finance_context.store.publication import (
    COMPILE,
    CONTEXT,
    GRAPH,
    LAYOUT,
    PROJECTION_VERSION,
    PUBLICATION,
    SHARED,
    FileSnapshot,
    diagnostics_current,
    identities,
    job_matches,
    matches,
    owns_publication,
    read_stamp,
)
from finance_context.store.read_view import InputChanged, open_inputs, read_path

_PUBLISHED = (*CONTEXT, "context/context.md.renderer")
_GRAPH = (*GRAPH, "graph-edges.json", "graph-dangling.json", "formulas.json")
_RAW = ("cells.parquet", "cell_presence.parquet", "workbook.json")
_RAW_PARTS = tuple(f"raw/{name}" for name in _RAW)
_RAW_STAMP = "raw/inputs.json"
_INPUTS = _RAW_PARTS + (
    COMPILE, *(f"ir/{name}" for name in COMPILE_FILES),
)
_LAYOUT_STAMP = "layout/inputs.json"


def ensure_upload(book: Path, data: bytes, digest: str, *, book_locked: bool = False) -> bool:
    """Repair the shared source before queueing. Never wait on a live compiler."""
    target = book / source_name(data)
    legacy = book / LEGACY_SOURCE
    current = FileSnapshot.capture(target)
    if (target == legacy or not legacy.exists()) and current.has_digest(digest):
        return True
    lock = nullcontext(True) if book_locked else file_lock(book / ".lock", blocking=False)
    with lock as locked:
        if not locked:
            return False
        if not FileSnapshot.capture(target).has_digest(digest):
            atomic_write_bytes(target, data)
            if target == legacy:
                # A converted workbook belongs to the previous OLE source.
                (book / SOURCE).unlink(missing_ok=True)
        if target != legacy:
            legacy.unlink(missing_ok=True)
    return True


def commit_parse(
    book: Path, job_id: str, prepared: FileSnapshot, original: FileSnapshot,
) -> None:
    # A later layout rebuild must never bless unverified parse output.
    inputs = identities(book, _RAW_PARTS)
    inputs[SOURCE] = list(prepared.identity or ())
    if not all(inputs.values()):
        raise FileNotFoundError("incomplete parse")
    inputs["job_id"] = job_id
    inputs["compiler"] = stamped_stages()["compile"]
    inputs["xlsx_sha256"] = prepared.digest()
    inputs["source_sha256"] = original.digest() if original.identity else prepared.digest()
    inputs[LEGACY_SOURCE] = list(original.identity or ())
    write_json(book / _RAW_STAMP, inputs)


def commit_layout(book: Path, settings: Settings) -> None:
    # Do not commit a layout over an incomplete or incompatible compilation.
    required = {"sheet", "addr", "cached_value", "cache_type", "number_format"}
    columns = pq.read_schema(book / "ir/cells.parquet").names
    if not ir_is_current(book) or not diagnostics_current(book) or not required.issubset(columns):
        raise ValueError("incomplete compilation")
    inputs = identities(book, (_RAW_STAMP, *_INPUTS, LAYOUT))
    if not all(inputs.values()):
        raise FileNotFoundError("incomplete layout inputs")
    write_json(book / _LAYOUT_STAMP, {
        **inputs,
        "layout_stage": stamped_stages()["layout"],
        "range_expand_cap": settings.range_expand_cap,
        "range_node_min_cells": settings.range_node_min_cells,
        "projection_version": PROJECTION_VERSION,
    })


def _shared_stale(book: Path, settings: Settings, job_id: str) -> str | None:
    raw = read_stamp(book / _RAW_STAMP)
    uploaded = FileSnapshot.capture(book / LEGACY_SOURCE)
    prepared = FileSnapshot.capture(book / SOURCE)
    if (
        not conversion_current(book)
        or raw.get("job_id") != job_id
        or raw.get("compiler") != stamped_stages()["compile"]
        or raw.get(LEGACY_SOURCE) != list(uploaded.identity or ())
        or not prepared.has_digest(raw.get("xlsx_sha256"))
        or not (uploaded if uploaded.identity else prepared).has_digest(raw.get("source_sha256"))
        or not matches(raw, book, (SOURCE, *_RAW_PARTS))
    ):
        return "parse"
    token = bind_range_node_min_cells(settings.range_node_min_cells)
    try:
        current = ir_is_current(book) and diagnostics_current(book)
    except (TypeError, UnicodeError):
        current = False
    finally:
        reset_range_node_min_cells(token)
    layout = read_stamp(book / _LAYOUT_STAMP)
    if (
        not current or layout.get("range_expand_cap") != settings.range_expand_cap
        or layout.get("projection_version") != PROJECTION_VERSION
        or layout.get("range_node_min_cells") != settings.range_node_min_cells
        or not matches(layout, book, (_RAW_STAMP, *_INPUTS))
    ):
        return "compile"
    if layout.get("layout_stage") != stamped_stages()["layout"] or not matches(
        layout, book, (LAYOUT,)
    ):
        return "layout"
    return None


def provenance(book: Path, settings: Settings, job_id: str) -> dict:
    """Bind the session output to the exact verified shared build."""
    shared = identities(book, (_LAYOUT_STAMP, COMPILE, LAYOUT, *SHARED))
    if _shared_stale(book, settings, job_id):
        raise ValueError("shared inputs changed during build")
    raw = read_stamp(book / _RAW_STAMP)
    return {
        **shared,
        "source_sha256": raw["source_sha256"],
        "xlsx_sha256": raw["xlsx_sha256"],
        "stages": stamped_stages(),
        "range_expand_cap": settings.range_expand_cap,
        "range_node_min_cells": settings.range_node_min_cells,
    }


@contextmanager
def projection_book(book: Path, inputs: dict) -> Iterator[Path]:
    """Give graph and context readers one view of the verified layout inputs.

    Readers use both Arrow and DuckDB, some opening the same table many
    times. Private links to open descriptions preserve the selected files
    across a directory exchange. Keep spill space on the book filesystem.
    """
    receipt = FileSnapshot(book / _LAYOUT_STAMP, tuple(inputs[_LAYOUT_STAMP]))
    layout = read_stamp(receipt)
    parts = []
    for name in (*_INPUTS, LAYOUT):
        selected = FileSnapshot.capture(book / name)
        if not selected.identity or not selected.published(layout, book):
            raise InputChanged(name)
        if name in inputs and list(selected.identity) != inputs[name]:
            raise InputChanged(name)
        parts.append(selected)
    with open_inputs(*parts), TemporaryDirectory(dir=book, prefix=".view-") as directory:
        view = Path(directory)
        for part in parts:
            link = view / part.path.relative_to(book)
            link.parent.mkdir(exist_ok=True)
            link.symlink_to(read_path(part.path))
        yield view


def stale_artifacts(
    dest: Path, book: Path, settings: Settings, *, job_id: str | None = None, export: bool = False,
) -> str | None:
    """Check persisted dependencies independently of queue status."""
    job_id = job_id or dest.name
    if stage := _shared_stale(book, settings, job_id):
        return stage
    published = read_stamp(dest / PUBLICATION)
    stages = published.get("stages")
    if (
        not owns_publication(dest, published, export=export) or published.get("job_id") != job_id
        or published.get("projection_version") != PROJECTION_VERSION
        or not published.get("release") or not isinstance(stages, dict)
        or stages.get("graph") != stamped_stages()["graph"]
        or not matches(published, book, (_LAYOUT_STAMP,))
    ):
        return "graph"
    if not matches(published, book, (COMPILE, LAYOUT)) or not matches(published, dest, GRAPH):
        return "graph"
    if (
        stages != stamped_stages() or not matches(published, dest, CONTEXT)
        or not job_matches(dest, read_stamp(dest / "meta/meta.json"), export=export)
    ):
        return "publish"
    return None


def clear_downstream_artifacts(
    dest: Path,
    stale_from: str | None = "layout",
    *,
    shared: Path | None = None,
    drop_meta: bool = True,
) -> None:
    """Drop artifacts from the first stale stage downward. Parse bytes in source.xlsx stay.

    ``dest`` holds the session publication. ``shared`` holds source, raw, formula IR, and
    layout. When ``shared`` is omitted both live in ``dest``. ``stale_from=None`` leaves
    the directories alone. A missing stage map uses ``layout``, which keeps formula IR.
    ``compile`` also drops the parsed raw sheets. ``.lock`` is never removed.
    ``drop_meta`` keeps ``meta.json`` when POST still has to record generation.
    """
    if stale_from is None:
        return
    book = shared or dest
    normalized = _normalize_stage(stale_from)
    rank = STAGE_ORDER.index(normalized)

    def reached(stage: str) -> bool:
        return rank <= STAGE_ORDER.index(stage)

    if reached("publish"):
        for name in _PUBLISHED:
            (dest / name).unlink(missing_ok=True)
    if reached("graph"):
        for name in _GRAPH:
            (dest / name).unlink(missing_ok=True)
    clear_shared_artifacts(book, normalized)
    if drop_meta:
        (dest / "meta" / "meta.json").unlink(missing_ok=True)


def clear_shared_artifacts(book: Path, stale_from: str | None) -> bool:
    """Drop shared ``layout.json``, formula IR, and ``raw/`` from ``stale_from`` down.

    The caller holds ``book / ".lock"``. Source bytes and ``.lock`` stay. Returns
    True when a file that was present is removed. ``None`` leaves the tree alone.
    A missing ``source.xlsx`` also drops formula IR, matching a book that has not
    been converted yet.
    """
    if stale_from is None:
        return False
    normalized = _normalize_stage(stale_from)
    rank = STAGE_ORDER.index(normalized)

    def reached(stage: str) -> bool:
        return rank <= STAGE_ORDER.index(stage)

    removed = False
    drop_formula = reached("compile") or not (book / "source" / "source.xlsx").is_file()
    if drop_formula:
        removed |= _unlink(book / COMPILE)
        removed |= _unlink(book / _LAYOUT_STAMP)
    if reached("layout"):
        removed |= _unlink(book / LAYOUT)
    ir = book / "ir"
    if drop_formula:
        for name in COMPILE_FILES:
            removed |= _unlink(ir / name)
    if reached("compile"):
        removed |= _unlink(book / _RAW_STAMP)
        raw = book / "raw"
        for name in _RAW:
            removed |= _unlink(raw / name)
    return removed


def _normalize_stage(stale_from: str) -> str:
    if stale_from not in STAGE_ORDER:
        return "layout"
    return stale_from


def _unlink(path: Path) -> bool:
    if not path.is_file():
        return False
    path.unlink()
    return True
