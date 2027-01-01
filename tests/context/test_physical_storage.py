"""Check both stored projections against physical cells in the original OOXML."""

import json
from copy import deepcopy
from hashlib import sha256

import pyarrow.parquet as pq
import pytest
from tests.context.cell_physics import check_storage, read_physics
from tests.context.test_cell_physics import physical_sample, text_sample

from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def by_address(path):
    rows = pq.read_table(path).to_pylist()
    result = {(c["sheet"], c["addr"]): c for c in rows}
    assert len(result) == len(rows), f"duplicate address in {path}"
    return result


def read_storage(root, stream, data):
    source = read_physics(data)
    job = sha256(data).hexdigest()
    cfg = Settings(
        _env_file=None, data_dir=root, session_id="geometry", embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
        layout_columnar_facts=stream,
    )
    shared = shared_book_dir(root, job)
    path = shared / "source/source.xlsx"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    Pipeline(cfg).run(
        session_job_dir(root, job, cfg.session_id), job_id=job,
        source_filename="geometry.xlsx", content_sha256=job, shared_dir=shared,
    )
    workbook = json.loads((shared / "raw/workbook.json").read_bytes())
    presence = pq.read_table(shared / "raw/cell_presence.parquet").to_pylist()
    raw = by_address(shared / "raw/cells.parquet")
    ir = by_address(shared / "ir/cells.parquet")
    check_storage(source, workbook, presence, raw, ir)
    return source, workbook, presence, raw, ir


@pytest.mark.parametrize("stream", [False, True])
def test_independent_addresses_and_types(tmp_path, stream):
    data = physical_sample()
    source, meta, presence, raw, ir = read_storage(tmp_path, stream, data)

    changed = deepcopy(meta)
    changed["sheets"][0]["hidden_rows"] = [7.0]
    with pytest.raises(AssertionError, match="hidden_rows"):
        check_storage(source, changed, presence, raw, ir)
    with pytest.raises(AssertionError, match="presence"):
        check_storage(source, meta, presence[1:], raw, ir)
    for stage in (raw, ir):
        empty = stage["Cost", "AE8"]
        assert empty["cached_value"] == ""
        empty["cached_value"] = None
        with pytest.raises(AssertionError, match="cached_value"):
            check_storage(source, meta, presence, raw, ir)
        empty["cached_value"] = ""

    # Both projections agree and still contain 17, but both use the wrong address.
    moved = read_physics(physical_sample(move=True))
    for stage in (raw, ir):
        for title in source.sheets:
            row = stage.pop((title, "AB7"))
            assert row["cached_value"] == moved.cells[title, "AC7"].cached == "17"
            stage[title, "AC7"] = dict(row, addr="AC7", col=29)
    with pytest.raises(AssertionError, match="addresses"):
        check_storage(source, meta, presence, raw, ir)


@pytest.mark.parametrize("stream", [False, True])
def test_independent_number_formats(tmp_path, stream):
    source, meta, presence, raw, ir = read_storage(tmp_path, stream, text_sample())
    for stage in (raw, ir):
        stage["Парк", "U20"]["number_format"] = "@"
    with pytest.raises(AssertionError, match="number_format"):
        check_storage(source, meta, presence, raw, ir)
