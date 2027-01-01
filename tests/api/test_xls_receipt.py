import os
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from tests.helpers.converter import FakeConverter
from tests.helpers.ole2 import XLS_STREAMS, write_ole2
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.app.ids import job_id_for
from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def _book(path, amount):
    return build_xlsx(path, sheets=[SheetSpec("Budget", [
        CellSpec("D4", "Item", type="inlineStr"), CellSpec("E4", "2058"),
        CellSpec("F4", "2059"), CellSpec("D5", "Debt", type="inlineStr"),
        CellSpec("E5", str(amount)), CellSpec("F5", "11"),
    ])])


@pytest.mark.parametrize("stream", [False, True])
def test_xls_must_own_its_conversion_and_report(tmp_path, stream):
    source = write_ole2(tmp_path / "plan.xls", XLS_STREAMS)
    digest = sha256(source.read_bytes()).hexdigest()
    job = job_id_for(digest)
    book = shared_book_dir(tmp_path, job)
    dest = session_job_dir(tmp_path, job)
    target = book / "source/source.xlsx"
    target.parent.mkdir(parents=True)
    (book / "source.xls").write_bytes(source.read_bytes())
    foreign = _book(tmp_path / "other.xlsx", 844).read_bytes()
    target.write_bytes(foreign)
    converter = FakeConverter(_book(tmp_path / "own.xlsx", 322))
    cfg = Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False,
                   parse_streaming=stream, graph_stream=stream, json_stream=stream)
    pipeline = Pipeline(cfg, converter=converter)

    def build():
        return pipeline.run(dest, job_id=job, content_sha256=digest,
                            source_filename="book.xls", shared_dir=book)

    prefix = f"/v1/context-jobs/{job}/"
    build()
    with TestClient(create_app(cfg)) as client:
        url = prefix + "observations?q=Debt"

        def check():
            value = client.get(url)
            assert value.status_code == 200
            assert value.json()["observations"][0]["value"] == "322"
            return value.headers["etag"]

        tag = check()
        build()
        assert len(converter.calls) == 1
        for path in (target, dest / "context/context.json", book / "source/conversion.json"):
            old = path.stat()
            path.write_bytes(foreign if path == target else b"{}")
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            for route in (url, prefix + "catalog", prefix + "summary"):
                for method in (client.get, client.head):
                    for headers in ({}, {"If-None-Match": tag}, {"If-None-Match": "*"}):
                        bad = method(route, headers=headers)
                        assert bad.status_code == 409 and "etag" not in bad.headers
            assert client.get(prefix + "context.json").status_code == 409
            build()
            tag = check()
        assert len(converter.calls) == 3
