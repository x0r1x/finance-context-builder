"""Publication boundaries with one workbook shared by independent sessions."""

import json
import os
import shutil
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.api.app import create_app
from finance_context.api.routes import slices
from finance_context.app import pipeline
from finance_context.app.ids import job_id_for, sha256_bytes
from finance_context.app.shared_cache import record_rebuild_stage
from finance_context.graph.trace import TRACE_READ_ATTEMPTS
from finance_context.settings import Settings
from finance_context.store import publication
from finance_context.store.paths import session_job_dir, shared_book_dir


def _source(path: Path, moved: bool) -> bytes:
    row, columns = (9, "FGH") if moved else (3, "DE")
    labels = ("Item", "Cost", "Copy") if moved else ("Статья", "Расход", "Копия")
    cells = [CellSpec(f"B{row+i}", text, type="inlineStr") for i, text in enumerate(labels)]
    for i, col in enumerate(columns):
        addr = f"{col}{row+1}"
        amount = str(13 + 2 * i)
        cells.extend([
            CellSpec(f"{col}{row}", str(2028 + i)),
            CellSpec(addr, amount),
            CellSpec(f"{col}{row+2}", amount, formula=addr),
        ])
    return build_xlsx(path, sheets=[SheetSpec("Budget" if moved else "Бюджет", cells)]).read_bytes()


def _publish(root, data, session="alpha", *, stream=False, generation=1, threshold=64, **options):
    digest = sha256_bytes(data)
    job = job_id_for(digest)
    book = shared_book_dir(root, job)
    dest = session_job_dir(root, job, session)
    source = book / "source/source.xlsx"
    if not source.exists():
        source.parent.mkdir(parents=True)
        source.write_bytes(data)
    settings = Settings(
        _env_file=None, data_dir=root, session_id=session, embedded_worker=False,
        parse_streaming=stream, graph_stream=stream, json_stream=stream,
        range_node_min_cells=threshold, **options,
    )
    pipeline.Pipeline(settings).run(
        dest, job_id=job, shared_dir=book, generation=generation, content_sha256=digest,
        source_filename="test.xlsx",
    )
    return TestClient(create_app(settings)), dest, book, f"/v1/context-jobs/{job}/"


def _unavailable(client, url, headers):
    for method in (client.head, client.get):
        response = method(url, headers=headers)
        assert response.status_code == 409 and "etag" not in response.headers
        if method == client.get:
            assert response.json()["error"] == "report_not_ready"


@pytest.mark.parametrize("moved", [False, True])
def test_same_total_different_catalog_and_session(tmp_path, moved):
    data = _source(tmp_path / "first.xlsx", moved)
    api, _, _, url = _publish(tmp_path, data, stream=moved)
    other, _, _, _ = _publish(tmp_path, data, "beta", stream=not moved)
    first, second = ("Cost", "Copy") if moved else ("Расход", "Копия")
    with api, other:
        path = url + "catalog?q="
        source = api.get(path + first)
        headers = {"If-None-Match": source.headers["etag"]}
        target = api.get(path + second, headers=headers)
        assert target.status_code == 200
        assert source.json()["total"] == target.json()["total"] == 1
        assert source.json()["rows"] != target.json()["rows"]
        assert other.get(path + first, headers=headers).status_code == 200
        page = api.get(url + "catalog?limit=1")
        next_page = api.get(
            url + "catalog?limit=1&offset=1", headers={"If-None-Match": page.headers["etag"]}
        )
        assert next_page.status_code == 200
        assert page.json()["total"] == next_page.json()["total"] == 2
        assert page.json()["rows"] != next_page.json()["rows"]
        for route in ("catalog?limit=1", "summary", f"observations?q={second}"):
            response = api.get(url + route)
            assert response.status_code == 200
            tag = response.headers["etag"]
            assert api.head(url + route).headers["etag"] == tag
            match = {"If-None-Match": tag}
            for method in (api.get, api.head):
                assert method(url + route, headers=match).status_code == 304
            peer = other.get(url + route, headers=match)
            assert peer.status_code == 200 and peer.content == response.content


@pytest.mark.parametrize("route", ["catalog", "summary", "observations?q=Расход"])
def test_delayed_304_rechecks_inputs(tmp_path, monkeypatch, route):
    api, dest, _, url = _publish(tmp_path, _source(tmp_path / "race.xlsx", False))
    context = dest / "context/context.json"
    original = slices.not_modified

    def replace_after_match(tag):
        response = original(tag)
        before = context.stat()
        changed = context.with_suffix(".new")
        changed.write_bytes(context.read_bytes().replace("Расход".encode(), "Приход".encode()))
        os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
        changed.replace(context)
        return response

    with api:
        tag = api.get(url + route).headers["etag"]
        monkeypatch.setattr(slices, "not_modified", replace_after_match)
        response = api.get(url + route, headers={"If-None-Match": tag})
        assert response.status_code == 409 and "etag" not in response.headers


def test_read_retries_are_bounded(tmp_path, monkeypatch):
    api, dest, _, url = _publish(tmp_path, _source(tmp_path / "changing.xlsx", True))
    with api:
        count = 0
        original = slices.not_modified

        def change(tag):
            nonlocal count
            count += 1
            (dest / "context/context.json").touch()
            return original(tag)

        monkeypatch.setattr(slices, "not_modified", change)
        response = api.head(url + "catalog", headers={"If-None-Match": "*"})
        assert response.status_code == 409 and "etag" not in response.headers
        assert 1 <= count <= TRACE_READ_ATTEMPTS


@pytest.mark.parametrize("stream", [True, False])
def test_shared_compile_failure_and_recovery(tmp_path, monkeypatch, stream):
    data = _source(tmp_path / "shared.xlsx", False)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    _, beta, _, _ = _publish(tmp_path, data, "beta", stream=not stream)
    cold = _documents(dest)
    plain = url + "observations?q=Копия"
    deep = plain + "&precedent_depth=1"
    trace = url + "graph/trace?from=Бюджет!"
    with api:
        assert len(api.get(trace + "D5").json()["edges"]) == 1
        assert api.get(trace + "D4").json()["edges"] == []
        tags = {p: api.get(p).headers["etag"] for p in (plain, deep, url + "summary")}

        def check():
            for p in (plain, deep):
                _unavailable(api, p, {"If-None-Match": tags[p]})
            for cell in ("D5", "D4"):
                assert api.get(trace + cell).status_code == 409
            assert api.get(url + "summary").headers["etag"] == tags[url + "summary"]

        compile_book = pipeline.compile_workbook

        def fail(*args, **kwargs):
            check()
            compile_book(*args, **kwargs)
            check()
            raise RuntimeError("after IR")

        record_rebuild_stage(beta, "compile", generation=2)
        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "compile_workbook", fail)
            with pytest.raises(RuntimeError, match="after IR"):
                _publish(tmp_path, data, "beta", stream=stream, generation=2)
        check()
        _publish(tmp_path, data, "beta", stream=stream, generation=2)
        check()
        compiled = (book / "ir/compile.json").stat()
        _publish(tmp_path, data, stream=stream, generation=2)
        assert (book / "ir/compile.json").stat() == compiled
        assert _documents(dest) == cold
        assert api.get(deep).json()["observations"][0]["formula"]["precedents"][0]["cell"] == "D4"
        assert api.get(plain).headers["etag"] != tags[plain]


def _documents(dest):
    return {p: (dest / p).read_bytes() for p in (
        "context/context.json", "context/context.md", "graph/graph.json", "graph/graph.md",
        "graph/index.parquet", "graph/edges.parquet",
    )}


def test_repair_index_and_old_compile_preserves_copies(tmp_path):
    data = _source(tmp_path / "moved.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data, stream=True)
    cold = _documents(dest)
    index = dest / "graph/index.parquet"
    layout = book / "layout/layout.json"
    stamp = book / "ir/compile.json"
    plain = url + "observations?q=Copy"
    trace = url + "graph/trace?from=Budget!F11"
    with api:
        match = {"If-None-Match": api.get(plain).headers["etag"]}
        index.write_bytes(b"broken")
        assert api.get(plain, headers=match).status_code == 304
        _unavailable(api, plain + "&precedent_depth=1", {"If-None-Match": "*"})
        assert api.get(trace).status_code == 409
        old = layout.stat()
        _publish(tmp_path, data, stream=True)
        assert layout.stat() == old
        assert _documents(dest) == cold
        assert api.get(trace).json()["nodes"][1]["node_id"] == "Budget!F10"
        stamp.write_text('{"schema_id":"old"}')
        _unavailable(api, plain, {"If-None-Match": "*"})
        _publish(tmp_path, data, stream=True)
        assert layout.stat() != old
        assert _documents(dest) == cold
        graph = (dest / "graph/graph.json").stat()
        record_rebuild_stage(dest, "publish")
        _publish(tmp_path, data, stream=True)
        assert (dest / "graph/graph.json").stat() == graph
        assert _documents(dest) == cold
        link = json.loads(cold["graph/graph.json"])["links"][0]
        assert link["value_source_cell"] == "Budget!F10"


def test_post_checks_parts_and_deduplicates_repair(tmp_path):
    data = _source(tmp_path / "post.xlsx", True)
    api, dest, _, _ = _publish(tmp_path, data, threshold=19)
    meta = dest / "meta/meta.json"
    with api:
        def post():
            response = api.post("/v1/context-jobs", files={"file": ("test.xlsx", data)})
            assert response.status_code == 202
            return response.json()["status"]

        assert post() == "succeeded"
        assert json.loads(meta.read_bytes())["generation"] == 1
        (dest / "graph/index.parquet").unlink()
        assert post() == post() == "queued"
        assert json.loads(meta.read_bytes())["generation"] == 2


@pytest.mark.parametrize("depth", [0, 1])
def test_compile_replaced_during_304_even_when_schema_is_unchanged(tmp_path, monkeypatch, depth):
    data = _source(tmp_path / "same.xlsx", True)
    api, _, book, url = _publish(tmp_path, data)
    stamp = book / "ir/compile.json"
    original = slices.not_modified

    def replace_compile(tag):
        response = original(tag)
        replacement = stamp.with_suffix(".next")
        replacement.write_bytes(stamp.read_bytes())
        replacement.replace(stamp)
        return response

    with api:
        path = url + f"observations?q=Copy&precedent_depth={depth}"
        match = {"If-None-Match": api.get(path).headers["etag"]}
        monkeypatch.setattr(slices, "not_modified", replace_compile)
        _unavailable(api, path, match)
        assert api.get(url + "catalog").status_code == 200


def test_failure_between_render_and_commit_does_not_publish(tmp_path, monkeypatch):
    data = _source(tmp_path / "render.xlsx", True)
    api, dest, _, url = _publish(tmp_path, data)
    cold = _documents(dest)
    record_rebuild_stage(dest, "publish", generation=2)

    def fail(*args):
        raise RuntimeError("before commit")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "commit_publication", fail)
        with pytest.raises(RuntimeError, match="before commit"):
            _publish(tmp_path, data, generation=2)
    pipeline.mark_job_failed(dest, dest.name, "process_lost", 2)
    with api:
        for p in ("catalog", "summary", "observations?q=Copy"):
            _unavailable(api, url + p, {"If-None-Match": "*"})
        for name in ("context.json", "context.md", "graph.json", "graph.md"):
            assert api.get(url + name).status_code == 409
        _publish(tmp_path, data, generation=3)
        assert _documents(dest) == cold
        assert api.get(url + "observations?q=Copy").status_code == 200


def test_late_worker_cannot_invalidate_the_next_generation(tmp_path):
    data = _source(tmp_path / "queued.xlsx", False)
    _, dest, book, _ = _publish(tmp_path, data, generation=2)
    record_rebuild_stage(dest, "compile", generation=3)
    before = (dest / "meta/meta.json").read_bytes()
    stamp = (book / "ir/compile.json").stat()
    with pytest.raises(pipeline._SupersededRun):
        _publish(tmp_path, data, generation=2)
    assert (dest / "meta/meta.json").read_bytes() == before
    assert (book / "ir/compile.json").stat() == stamp


@pytest.mark.parametrize("stream", [False, True])
def test_touch_and_same_size_edit_are_distinct(tmp_path, stream, monkeypatch):
    data = _source(tmp_path / "edited.xlsx", False)
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    path = dest / "context/context.json"
    cold = _documents(dest)
    query = url + "observations?q=Расход"
    reads = []
    digest = publication.file_digest

    def count(file, algorithm):
        reads.append(Path(file.name))
        return digest(file, algorithm)

    monkeypatch.setattr(publication, "file_digest", count)
    with api:
        original = api.get(query)
        assert original.json()["observations"][0]["value"] == "13"
        assert not reads
        path.touch()
        fresh = api.get(query, headers={"If-None-Match": original.headers["etag"]})
        assert fresh.status_code == 200 and fresh.content == original.content
        headers = {"If-None-Match": fresh.headers["etag"]}
        assert api.head(query, headers=headers).status_code == 304
        assert api.get(query, headers=headers).status_code == 304
        response = api.post("/v1/context-jobs", files={"file": ("test.xlsx", data)})
        assert response.json()["status"] == "succeeded"
        assert json.loads((dest / "meta/meta.json").read_bytes())["generation"] == 1

        assert reads == [path]
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b'"13"', b'"18"'))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
            before.st_ino, before.st_size, before.st_mtime_ns,
        )
        _unavailable(api, query, headers)
        for route in ("catalog", "summary", "observations?q=Расход&precedent_depth=1"):
            _unavailable(api, url + route, {"If-None-Match": "*"})
        assert api.get(url + "context.json").status_code == 409
        assert api.get(url + "graph.json").status_code == 200
        assert reads == [path, path]
        _publish(tmp_path, data, stream=stream, generation=2)
        assert _documents(dest) == cold
        repaired = api.get(query, headers=headers)
        assert repaired.status_code == 200 and repaired.content == original.content
        current = {"If-None-Match": repaired.headers["etag"]}
        assert api.head(query, headers=current).status_code == 304


@pytest.mark.parametrize("copy", [False, True])
def test_unbound_publication_needs_rebuild(tmp_path, copy):
    root = tmp_path / "original"
    data = _source(tmp_path / "unbound.xlsx", True)
    _, dest, _, url = _publish(root, data)
    cold = _documents(dest)
    if copy:
        root = shutil.copytree(root, tmp_path / "copy")
    else:
        (dest / "meta/publication.json").unlink()
    settings = Settings(_env_file=None, data_dir=root, session_id="alpha", embedded_worker=False)
    with TestClient(create_app(settings)) as api:
        path = url + "observations?q=Copy"
        _unavailable(api, path, {"If-None-Match": "*"})
        _, repaired, _, _ = _publish(root, data, generation=2)
        assert _documents(repaired) == cold
        assert api.get(path).json()["observations"][0]["value"] == "13"


def test_colocated_ir_is_selected_only_for_its_own_publication(tmp_path):
    data = _source(tmp_path / "colocated.xlsx", True)
    job = job_id_for(sha256_bytes(data))
    settings = Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False)
    dest = session_job_dir(tmp_path, job)
    source = dest / "source/source.xlsx"
    source.parent.mkdir(parents=True)
    source.write_bytes(data)
    pipeline.Pipeline(settings).run(dest, job_id=job, source_filename="test.xlsx")
    # A separate session also has a shared compilation for the same job.
    _, _, shared, url = _publish(tmp_path, data, "beta")
    trace = url + "graph/trace?from=Budget!F11"
    plain = url + "observations?q=Copy"
    with TestClient(create_app(settings)) as api:
        for route in (plain, plain + "&precedent_depth=1"):
            response = api.get(route)
            assert response.status_code == 200, response.text
            assert response.json()["observations"][0]["value"] == "13"
            tag = response.headers["etag"]
            assert api.head(route, headers={"If-None-Match": tag}).status_code == 304
        assert api.get(trace).json()["edges"][0]["target"] == "Budget!F10"
        (dest / "ir/compile.json").unlink()
        assert (shared / "ir/compile.json").is_file()
        _unavailable(api, plain, {"If-None-Match": "*"})
        assert api.get(trace).status_code == 409


@pytest.mark.parametrize("stream", [False, True])
def test_raw_replacement_reparses_only_untrusted_inputs(tmp_path, monkeypatch, stream):
    data = _source(tmp_path / "first.xlsx", False)
    foreign = _source(tmp_path / "second.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    _, _, other, _ = _publish(tmp_path, foreign, stream=stream)
    cold = _documents(dest)
    raw = book / "raw/cells.parquet"
    shutil.copyfile(other / "raw/cells.parquet", raw)
    calls = []
    parse = pipeline.parse_workbook

    def track(source, *args, **kwargs):
        calls.append(source.read_bytes())
        return parse(source, *args, **kwargs)

    monkeypatch.setattr(pipeline, "parse_workbook", track)
    _publish(tmp_path, data, stream=stream, generation=2)
    assert calls == [data] and _documents(dest) == cold
    with api:
        assert api.get(url + "observations?q=Расход").json()["observations"][0]["value"] == "13"
    (book / "ir/cells.parquet").write_bytes(b"broken")
    _publish(tmp_path, data, stream=stream, generation=3)
    _publish(tmp_path, data, stream=stream, generation=3)
    assert calls == [data] and _documents(dest) == cold
    shutil.copyfile(other / "raw/cells.parquet", raw)
    (book / "source/source.xlsx").write_bytes(foreign)
    with pytest.raises(pipeline.ContextError):
        _publish(tmp_path, data, stream=stream, generation=4)
    assert calls == [data]


@pytest.mark.parametrize("stream", [False, True])
def test_foreign_parquet_cannot_supply_a_copy_or_trace(tmp_path, stream):
    from tests.helpers.xlsx import CellSpec as C

    def model(path, foreign):
        cells = [
            C(f"C{row}", label, type="inlineStr")
            for row, label in enumerate(("Item", "Sales", "Cost", "Copy"), 6)
        ]
        for i, col in enumerate("EFG"):
            value = str(120 + 600 * foreign + i)
            cells.extend([
                C(col + "6", str(2027 + foreign + i)),
                C(col + "7", value), C(col + "8", value),
                C(col + "9", value, col + ("8" if foreign else "7")),
            ])
        return build_xlsx(path, sheets=[SheetSpec("Plan", cells)]).read_bytes()

    data = model(tmp_path / "sales.xlsx", False)
    other = model(tmp_path / "cost.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    _, peer, shared, _ = _publish(tmp_path, other, stream=stream)
    cold = _documents(dest)
    plain = url + "observations?q=Copy"
    deep = plain + "&precedent_depth=1"
    trace = url + "graph/trace?from=Plan!E9"
    with api:
        for name in ("graph/index.parquet", "graph/edges.parquet", "ir/cells.parquet", "format"):
            original = api.get(deep)
            [source] = original.json()["observations"][0]["formula"]["precedents"]
            assert (source["period_id"], source["cell"], source["value"]) == ("2027", "E7", "120")
            graph = name.startswith("graph/")
            path = dest / name if graph else book / "ir/cells.parquet"
            stat = path.stat()
            temp = path.with_suffix(".new")
            if name == "format":
                pq.write_table(pq.read_table(path).drop(["number_format"]), temp)
            else:
                shutil.copyfile((peer if graph else shared) / name, temp)
            os.utime(temp, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            if graph:
                assert temp.stat().st_size == stat.st_size
            temp.replace(path)
            match = {"If-None-Match": original.headers["etag"]}
            for headers in ({}, match, {"If-None-Match": "*"}):
                _unavailable(api, deep, headers)
            assert api.get(plain).status_code == (200 if graph else 409)
            assert api.get(trace).status_code == 409
            _publish(tmp_path, data, stream=stream)
            assert _documents(dest) == cold
            assert api.get(deep).content == original.content
            assert api.get(trace).json()["edges"][0]["target"] == "Plan!E7"


def test_markdown_with_current_renderer_must_match_publication(tmp_path, monkeypatch):
    data = _source(tmp_path / "report.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data)
    path = dest / "context/context.md"
    cold = path.read_bytes()
    compiled = publication.FileSnapshot.capture(book / "ir/compile.json")
    count = []
    digest = publication.file_digest

    def record(file, algorithm):
        count.append(Path(file.name))
        return digest(file, algorithm)

    monkeypatch.setattr(publication, "file_digest", record)
    with api:
        assert api.get(url + "context.md").content == cold
        assert not count
        before = path.stat()
        path.write_bytes(cold.replace(b"Cost", b"Lost"))
        assert path.read_bytes() != cold
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        for _ in range(2):
            response = api.get(url + "context.md")
            assert response.status_code == 409 or response.content == cold
        assert count == [path]
        assert api.get(url + "context.json").status_code == 200
        _publish(tmp_path, data, generation=2)
        assert path.read_bytes() == cold
        assert publication.FileSnapshot.capture(book / "ir/compile.json") == compiled
        assert api.get(url + "context.md").content == cold


def test_cli_migrates_http_generation_and_respects_busy_jobs(tmp_path, capsys, monkeypatch):
    import typer

    from finance_context.cli import build
    from finance_context.jobqueue.spawn import RUN_LOCK
    from finance_context.store.fs import file_lock

    monkeypatch.setenv("SESSION_ID", "alpha")
    file = tmp_path / "test.xlsx"
    data = _source(file, True)
    api, dest, book, url = _publish(tmp_path, data, generation=4)
    meta = dest / "meta/meta.json"
    (dest / "meta/publication.json").unlink()
    (book / "layout/inputs.json").unlink()
    old = json.loads(meta.read_bytes())
    old.update(publisher="previous", build_commit="previous")
    meta.write_text(json.dumps(old))
    with file_lock(dest / RUN_LOCK), pytest.raises(typer.BadParameter):
        build(file, data_dir=tmp_path)
    assert json.loads(meta.read_bytes()) == old
    build(file, data_dir=tmp_path)
    assert capsys.readouterr().out.strip().endswith("succeeded")
    stored = json.loads(meta.read_bytes())
    assert (stored["status"], stored["stage"], stored["generation"]) == ("succeeded", "done", 5)
    assert stored["build_commit"] == pipeline.build_commit()
    build(file, data_dir=tmp_path)
    assert capsys.readouterr().out.strip().endswith("reused")
    with api:
        assert api.get(url.rstrip("/")).json()["status"] == "succeeded"
        assert api.get(url + "observations?q=Copy").status_code == 200
        assert api.post("/v1/context-jobs", files={"file": ("test.xlsx", data)}).json()[
            "status"
        ] == "succeeded"
    assert json.loads(meta.read_bytes()) == stored
    record_rebuild_stage(dest, "graph", generation=6)
    queued = meta.read_bytes()
    with pytest.raises(typer.BadParameter):
        build(file, data_dir=tmp_path)
    assert meta.read_bytes() == queued


def test_parquet_provenance_and_repeated_reads(tmp_path, monkeypatch):
    data = _source(tmp_path / "plan.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data)
    path = dest / "graph/index.parquet"
    query = url + "observations?q=Copy&precedent_depth=1"
    trace = url + "graph/trace?from=Budget!F11"
    reads = []
    digest = publication.file_digest

    def record(file, algorithm):
        reads.append(Path(file.name))
        return digest(file, algorithm)

    monkeypatch.setattr(publication, "file_digest", record)
    with api:
        match = {"If-None-Match": api.get(query).headers["etag"]}
        assert api.head(query, headers=match).status_code == 304
        assert not reads
        path.touch()
        changed = api.head(query, headers=match)
        assert changed.status_code == 200
        for _ in range(2):
            headers = {"If-None-Match": changed.headers["etag"]}
            assert api.get(query, headers=headers).status_code == 304
        assert reads == [path]
        table = pq.read_table(path)
        assert table.schema.metadata[b"fcb_origin"]
        tmp = path.with_suffix(".next")
        pq.write_table(table.replace_schema_metadata(None), tmp)
        tmp.replace(path)
        _unavailable(api, query, {"If-None-Match": "*"})
        assert api.get(trace).status_code == 409
        _publish(tmp_path, data)
        assert api.get(trace).status_code == 200
        # The fallback edge table is independently bound to this compilation.
        (dest / "graph/edges.parquet").unlink()
        assert api.get(trace).status_code == 200
        fallback = book / "ir/cell_edges.parquet"
        pq.write_table(pq.read_table(fallback).replace_schema_metadata(None), tmp)
        tmp.replace(fallback)
        _unavailable(api, query, match)
        assert api.get(trace).status_code == 409


def test_repost_cannot_publish_another_books_raw_cells(client, tmp_path):
    import time

    from tests.api.conftest import _wait_for_terminal

    from finance_context.jobqueue.queue import INFLIGHT_STATUSES, rq_job_id
    from finance_context.jobqueue.spawn import run_lock_busy

    def workbook(value):
        cells = [
            CellSpec("A1", "Показатель", type="inlineStr"),
            CellSpec("B1", "Ед. изм.", type="inlineStr"),
            CellSpec("A2", "Выручка", type="inlineStr"),
            CellSpec("B2", "руб.", type="inlineStr"),
        ]
        for year, column, amount in zip(range(2027, 2030), "CDE", (value, 180, 240), strict=True):
            cells.extend([CellSpec(column + "1", str(year)), CellSpec(column + "2", str(amount))])
        return build_xlsx(
            tmp_path / f"{value}.xlsx", sheets=[SheetSpec("План", cells)]
        ).read_bytes()

    def post(data, expected, generation, *, force=False):
        response = client.post(
            "/v1/context-jobs", params={"rebuild": force}, files={"file": ("plan.xlsx", data)},
        )
        assert response.status_code == 202
        job = response.json()["job_id"]
        dest = session_job_dir(tmp_path / "data", job)
        assert _wait_for_terminal(client, job)["status"] == "succeeded"
        for _ in range(200):
            status = client.app.state.ctx.queue.status(rq_job_id("local", job))
            if status not in INFLIGHT_STATUSES and not run_lock_busy(dest):
                break
            time.sleep(0.05)
        else:
            pytest.fail("worker still active")
        assert json.loads((dest / "meta/meta.json").read_bytes())["generation"] == generation
        result = client.get(f"/v1/context-jobs/{job}/observations?q=Выручка")
        first = result.json()["observations"][0]
        assert (first["source"]["cell"], first["value"]) == ("C2", expected)
        return shared_book_dir(tmp_path / "data", job)

    data = workbook(120)
    book = post(data, "120", 1)
    other = post(workbook(720), "720", 1)
    path = book / "raw/cells.parquet"
    before = path.stat()
    cold = path.read_bytes()
    shutil.copyfile(other / "raw/cells.parquet", path)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size and path.read_bytes() != cold
    post(data, "120", 2)
    assert path.read_bytes() == cold
    post(data, "120", 2)
    post(data, "120", 3, force=True)
