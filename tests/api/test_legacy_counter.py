"""A pre-operation upload is identified independently of the report stages."""

import json

import pytest

from finance_context.app.ids import job_id_for
from finance_context.app.operation import legacy_generation, session_meta


@pytest.mark.parametrize("defect", [
    "lost", "wrong", "tagged", "export", "source.xls", "source/source.xlsx", "broken",
])
def test_only_matching_prior_upload_seeds_generation(tmp_path, defect):
    digest = "d" * 64
    dest = tmp_path / job_id_for(digest)
    meta = dest / "meta/meta.json"
    meta.parent.mkdir(parents=True)
    row = dict(job_id=dest.name, generation=7, content_sha256=digest, status="running")
    meta.write_text(json.dumps(row))
    owner = dest / "owner.json"
    owner.write_text(json.dumps(dict(content_sha256=digest, source_filename="a.xls")))
    assert legacy_generation(dest) == 7
    assert session_meta(dest) == row

    if defect == "lost":
        owner.unlink()
    elif defect == "wrong":
        owner.write_text(json.dumps(dict(content_sha256="a" * 64)))
    elif defect == "tagged":
        owner.write_text(json.dumps(dict(content_sha256=digest, operation="new")))
    elif defect == "export":
        meta.write_text(json.dumps(dict(row, cli_generation=9)))
    elif defect == "broken":
        (dest / "operation.json").write_text("{")
    else:
        (dest / defect).parent.mkdir(exist_ok=True)
        (dest / defect).touch()
    assert legacy_generation(dest) == 0
    assert session_meta(dest) is None


@pytest.mark.parametrize("number", [True, "4", 8.5, -2, None])
def test_malformed_generation_is_not_a_counter(tmp_path, number):
    digest = "a" * 64
    dest = tmp_path / job_id_for(digest)
    (dest / "meta").mkdir(parents=True)
    (dest / "owner.json").write_text(json.dumps(dict(content_sha256=digest)))
    row = dict(job_id=dest.name, generation=number, content_sha256=digest)
    (dest / "meta/meta.json").write_text(json.dumps(row))
    assert legacy_generation(dest) == 0
