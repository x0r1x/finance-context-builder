from __future__ import annotations

import json
from pathlib import Path

from finance_context.app.publisher import STAGE_ORDER, stamped_stages
from finance_context.formulas.stage import compile_schema_id, ir_is_current
from finance_context.settings import Settings
from finance_context.store.fs import write_json

_PUBLISHED = (
    "context/context.json",
    "context/context.md",
    "context/context.md.renderer",
)
_GRAPH_INPUTS = "graph/inputs.json"
GRAPH_FILES = (
    "graph/graph.json",
    "graph/graph.md",
    "graph/index.parquet",
    "graph/edges.parquet",
)
_GRAPH = (
    _GRAPH_INPUTS,
    *GRAPH_FILES,
    "graph-edges.json",
    "graph-dangling.json",
    "formulas.json",
)
_FORMULA_IR = ("cells.parquet", "edges.parquet", "cell_edges.parquet", "compile.json")
_RAW = ("cells.parquet", "cell_presence.parquet", "workbook.json")


def _graph_inputs(job_id: str, settings: Settings) -> dict[str, str]:
    stages = stamped_stages()
    return {
        "job_id": job_id,
        "schema_id": compile_schema_id(settings),
        "compile": stages["compile"],
        "layout": stages["layout"],
    }


def commit_graph_inputs(dest: Path, job_id: str, settings: Settings) -> None:
    """Local to the session. Only commit after all graph files have been written."""
    write_json(dest / _GRAPH_INPUTS, _graph_inputs(job_id, settings))


def graph_is_current(dest: Path, book: Path, job_id: str, settings: Settings) -> bool:
    """Another session can refresh shared IR while this session is interrupted."""
    try:
        inputs = json.loads((dest / _GRAPH_INPUTS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        inputs == _graph_inputs(job_id, settings)
        and all((dest / name).is_file() for name in GRAPH_FILES)
        and ir_is_current(book, settings)
    )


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
    if reached("layout"):
        removed |= _unlink(book / "layout" / "layout.json")
    ir = book / "ir"
    drop_formula = reached("compile") or not (book / "source" / "source.xlsx").is_file()
    if drop_formula:
        for name in _FORMULA_IR:
            removed |= _unlink(ir / name)
    if reached("compile"):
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
