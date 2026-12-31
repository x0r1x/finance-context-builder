"""Projection checks for the same independent physical fixture."""

import json
from copy import deepcopy

import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.context.cell_physics import check_storage, read_physics
from tests.context.cell_publication import build_artifacts, by_address
from tests.context.test_cell_physics import physical_sample, text_sample

from finance_context.api.app import create_app


def physical_publication(tmp_path, stream, data):
    physical = read_physics(data)
    settings, job, _, shared = build_artifacts(tmp_path, stream, data, "geometry")
    meta = json.loads((shared / "raw/workbook.json").read_bytes())
    presence = pq.read_table(shared / "raw/cell_presence.parquet").to_pylist()
    raw = by_address(shared / "raw/cells.parquet")
    ir = by_address(shared / "ir/cells.parquet")
    return settings, job, (physical, meta, presence, raw, ir)


@pytest.mark.parametrize("stream", [False, True])
def test_storage_and_physical_trace(tmp_path, stream):
    settings, job, stages = physical_publication(tmp_path, stream, physical_sample())
    physical, meta, presence, raw, ir = stages
    check_storage(*stages)

    with TestClient(create_app(settings)) as client:
        for key, cell in physical.cells.items():
            res = client.get(
                f"/v1/context-jobs/{job}/graph/trace", params={"from": "!".join(key), "depth": 1}
            )
            res.raise_for_status()
            (node,) = res.json()["nodes"]
            assert (node["sheet"], node["addr"], node["node_id"]) == (*key, "!".join(key))
            assert (node["cached_value"], node["formula"]) == (cell.cached, cell.formula), key
    for field, wrong in (
        ("sheet", "Cost"),
        ("row", 6),
        ("col", 29),
        ("addr", "AC7"),
        ("hidden", False),
        ("cache_type", "str"),
        ("cached_value", "18"),
        ("number_format", None),
    ):
        for stage in (raw, ir):
            changed = deepcopy(stage)
            changed["Объём", "AB7"][field] = wrong
            with pytest.raises(AssertionError, match=field):
                check_storage(
                    physical,
                    meta,
                    presence,
                    changed if stage is raw else raw,
                    changed if stage is ir else ir,
                )
    for field, wrong in (
        ("merges", ["AA3:AB4"]),
        ("hidden_cols", [29]),
        ("hidden_rows", []),
        ("hidden", True),
        ("sheet_id", 2),
    ):
        changed = deepcopy(meta)
        changed["sheets"][0][field] = wrong
        with pytest.raises(AssertionError, match=field):
            check_storage(physical, changed, presence, raw, ir)
    with pytest.raises(AssertionError, match="presence"):
        check_storage(physical, meta, presence[1:], raw, ir)


@pytest.mark.parametrize("stream", [False, True])
def test_text_format_and_storage_agreement(tmp_path, stream):
    _, _, stages = physical_publication(tmp_path, stream, text_sample())
    physical, meta, presence, raw, ir = stages
    check_storage(*stages)
    with pytest.raises(AssertionError, match="sheet order"):
        check_storage(physical, {"sheets": meta["sheets"][::-1]}, presence, raw, ir)
    for key, field, value in (
        (("Парк", "U18"), "cached_value", "kWreading"),
        (("Парк", "U19"), "cache_type", "s"),
        (("Парк", "U20"), "number_format", "@"),
        (("Station", "AB7"), "cached_value", "МВтмегаватт"),
        (("Station", "AB9"), "number_format", "mmm-yy"),
        (("Station", "AB8"), "addr", "AB9"),
    ):
        first, second = deepcopy(raw), deepcopy(ir)
        first[key][field] = second[key][field] = value
        with pytest.raises(AssertionError, match=field):
            check_storage(physical, meta, presence, first, second)
        with pytest.raises(AssertionError, match=field):
            check_storage(physical, meta, presence, raw, second)
