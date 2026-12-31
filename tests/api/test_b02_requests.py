"""Check the requested job, the particular walk and each accepted table revision."""

import json
import os
import subprocess
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from tests.api.test_b02_publication import _publish, _source, _unavailable
from tests.api.test_b02_recovery import _book, _replace, _text
from tests.helpers.xlsx import CellSpec as C

from finance_context import cli
from finance_context.app.artifacts import stale_artifacts
from finance_context.store.publication import PUBLICATION

_DOCS = ("context.json", "context.md", "graph.json", "graph.md", "catalog", "summary")


def _blocked(api, url, addr, label, tag):
    plain = url + "observations?q=" + label
    deep = plain + "&precedent_depth=1"
    for match in ("*", tag):
        _unavailable(api, deep, {"If-None-Match": match})
    for ext in ("", ".md"):
        path = url + "graph/trace" + ext
        assert api.get(path, params={"from": addr}).status_code == 409
    assert api.get(plain).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("span,first,total", [("N:N", "N2", 2), ("Dots!21:21", "D21", 2),
                                               ("C12:C19", "C12", 8)])
def test_missing_range_input_is_not_an_empty_grid(tmp_path, stream, span, first, total):
    compact = span == "C12:C19"
    data = _book(tmp_path / "range.xlsx", [
        C("N2", "17"), C("N10", "19"), C("D21", "6"), C("P21", "30"),
        *(C(f"C{i+11}", str(i)) for i in range(1, 9)),
        _text("G6", "Year"), C("H6", "2031"), C("I6", "2032"),
        _text("G7", "Result"), C("H7", "36", f"SUM({span})"), C("I7", "36"),
        _text("G8", "Direct"), C("H8", "36", "I7"), C("I8", "36"),
        _text("G9", "Blank"), C("H9", "0", "SUM(Q:Q)"), C("I9", "0"),
        _text("G10", "Void"), C("H10", "0", "SUM(B12:B19)"), C("I10", "0"),
    ])
    api, dest, book, url = _publish(
        tmp_path, data, stream=stream, threshold=2, trace_range_members=1,
    )
    trace = url + "graph/trace?from=Dots!"
    plain = url + "observations?q=Result"
    deep = plain + "&precedent_depth=1"
    with api:
        assert api.get(trace + "H9").json()["stopped"] == "leaf"
        assert api.get(trace + "H10").json()["edges"][0]["members_total"] == 0
        if compact:
            (dest / "graph/edges.parquet").unlink()
        cold = api.get(trace + "H7").json()
        assert [n["addr"] for n in cold["nodes"]] == ["H7", first]
        assert cold["edges"][0]["members_total"] == total
        before = api.get(deep)
        tag = before.headers["etag"]
        shallow = api.get(plain).headers["etag"]
        path = dest / "graph/index.parquet" if compact else book / "raw/cell_presence.parquet"
        saved = path.rename(tmp_path / "saved")
        _blocked(api, url, "Dots!H7", "Result", tag)
        assert api.get(plain, headers={"If-None-Match": shallow}).status_code == 304
        assert [n["addr"] for n in api.get(trace + "H8").json()["nodes"]] == ["H8", "I7"]
        assert api.get(url + "observations?q=Direct&precedent_depth=1").status_code == 200
        if compact:
            assert api.get(url + "graph/trace?from=Result").status_code == 409
        else:
            assert api.get(trace + first + "&direction=dependents").status_code == 409
            assert api.get(trace + "H10").status_code == 200
            path.write_bytes(b"corrupt presence")
            assert api.get(trace + "H7").status_code == 409
            assert api.get(trace + "H8").status_code == 200
        saved.replace(path)
        assert api.get(trace + "H7").json() == cold
        assert api.get(deep, headers={"If-None-Match": tag}).content == before.content


@pytest.mark.parametrize("stream", [False, True])
def test_unpinned_pipeline_tables_require_republication(tmp_path, stream):
    data = _source(tmp_path / "legacy.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data, stream=stream)
    pin = "FCB-Publication"
    with api:
        trace = "graph/trace?from=Budget!F11"
        deep = "observations?q=Copy&precedent_depth=1"
        routes = (*_DOCS, trace, "graph/trace.md?from=Budget!F11", "observations?q=Copy", deep)
        before = {name: api.get(url + name) for name in routes}
        original = before["catalog"].headers[pin]
        assert all(r.status_code == 200 and r.headers[pin] == original for r in before.values())

        # Removing a marker and two tags leaves the session's v3 receipt.
        # It does not recreate an older, standalone document export.
        (dest / PUBLICATION).unlink()
        for path in (dest / "graph/index.parquet", book / "ir/cells.parquet"):
            table = pq.read_table(path).replace_schema_metadata(None)
            pq.write_table(table, path)
        assert json.loads((dest / "meta/meta.json").read_bytes())["release"] == original
        for name in routes:
            assert api.get(url + name).status_code == 409
        for name in ("summary", "catalog", "observations?q=Copy", deep):
            _unavailable(api, url + name, {"If-None-Match": before[name].headers["etag"]})

        again, _, _, _ = _publish(tmp_path, data, generation=2, stream=stream)
        again.close()
        current = api.head(url + "catalog").headers[pin]
        assert current != original
        for name in routes:
            assert api.get(url + name, headers={pin: original}).status_code == 409
            restored = api.get(url + name, headers={pin: current})
            assert restored.status_code == 200 and restored.content == before[name].content
        assert api.get(url + trace).json()["nodes"][1]["cached_value"] == "13"


@pytest.mark.parametrize("stream", [False, True])
def test_move_whole_job_including_publication(tmp_path, stream):
    data = _source(tmp_path / "plan.xlsx", True)
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    _, peer, _, _ = _publish(tmp_path, _source(tmp_path / "peer.xlsx", False), stream=stream)
    other, _, _, _ = _publish(tmp_path, data, "other", stream=stream)
    with api, other:
        for old in (False, True):
            if old:
                for d in (dest, peer):
                    marker = d / PUBLICATION
                    stamp = json.loads(marker.read_bytes())
                    stamp.pop("job_id", None)
                    marker.write_text(json.dumps(stamp))
            cold = {name: api.get(url + name) for name in _DOCS}
            assert all(r.status_code == 200 for r in cold.values())
            held = dest.rename(tmp_path / "held")
            peer.rename(dest)
            assert api.get(url.rstrip("/")).status_code == 404
            for name, original in cold.items():
                assert api.get(url + name).status_code == 409
                if "etag" in original.headers:
                    for tag in ("*", original.headers["etag"]):
                        _unavailable(api, url + name, {"If-None-Match": tag})
                assert other.get(url + name).content == original.content
            dest.rename(peer)
            held.rename(dest)
            for name, original in cold.items():
                assert api.get(url + name).content == original.content


@pytest.mark.parametrize("stream", [False, True])
def test_repeated_atomic_then_in_place_revisions(tmp_path, stream):
    api, dest, book, url = _publish(tmp_path, _source(tmp_path / "year.xlsx", True), stream=stream)
    path = dest / "graph/index.parquet"
    original = path.read_bytes()
    trace = url + "graph/trace?from=Budget!F11"
    deep = url + "observations?q=Copy&precedent_depth=1"

    def rewrite(target, period):
        table = pq.read_table(path)
        rows = table.to_pylist()
        for row in rows:
            if row["node_id"] == "Budget!F10":
                row["period_id"] = period
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), target)

    with api:
        for period in ("2028", "2048"):
            if period == "2028":
                _replace(path, original)
                if stream:
                    assert stale_artifacts(dest, book, api.app.state.ctx.settings) is None
                    rewrite(path, "2059")
                    assert api.get(trace).status_code == 409
                    _replace(path, original)
            else:
                new = path.with_suffix(".new")
                rewrite(new, period)
                new.replace(path)
            assert api.head(deep, headers={"If-None-Match": "*"}).status_code == 304
            before = api.get(deep)
            assert api.get(trace).json()["nodes"][1]["period_id"] == period
            item = before.json()["observations"][0]["formula"]["precedents"][0]
            assert item["period_id"] == period
            accepted = path.read_bytes()
            for year in ("2051", "2052"):
                stat = path.stat()
                rewrite(path, year)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                assert path.stat().st_ino == stat.st_ino
                if year == "2052":
                    assert path.stat().st_size == stat.st_size
                _blocked(api, url, "Budget!F11", "Copy", before.headers["etag"])
            if period == "2028":
                # A new process has no prior file identities in memory.
                check = """
import sys
from pathlib import Path
from finance_context.graph.trace import TraceInputsChanged, trace_graph
try:
    trace_graph(Path(sys.argv[1]), book_dir=Path(sys.argv[2]), origin="Budget!F11")
except TraceInputsChanged:
    sys.exit(0)
sys.exit(1)
"""
                subprocess.run([sys.executable, "-c", check, dest, book], check=True)
            path.write_bytes(accepted)
            assert api.get(deep).content == before.content
        # Losing the checkpoint must not reclassify an edit as a fresh replacement.
        rewrite(path, "2058")
        path.with_name(".index.parquet.revision").unlink()
        assert api.get(trace).status_code == 409
        _replace(path, original)
        assert api.get(trace).json()["nodes"][1]["period_id"] == "2028"


@pytest.mark.parametrize("output", [False, True])
def test_cli_interrupted_after_entering_pipeline(tmp_path, monkeypatch, capsys, output):
    monkeypatch.setenv("SESSION_ID", "local")
    path = tmp_path / "retry.xlsx"
    _source(path, True)
    dest = tmp_path / "export" if output else None
    args = ["build", str(path), "--data-dir", str(tmp_path)]
    if dest:
        args.extend(["-o", str(dest)])
    crash = (
        "import os;from finance_context import cli;from finance_context.app import pipeline;"
        "pipeline.parse_workbook=lambda *a,**kw:os._exit(87);cli.app()"
    )
    assert subprocess.run([sys.executable, "-c", crash, *args]).returncode == 87
    meta = next(tmp_path.rglob("meta/meta.json"))
    before = json.loads(meta.read_bytes())
    assert (before["status"], before["stage"]) == ("running", "parse")
    for status in ("succeeded", "reused"):
        cli.build(path, data_dir=tmp_path, output=dest)
        assert capsys.readouterr().out.strip().endswith(status)
        done = json.loads(meta.read_bytes())
        assert done["generation"] == 2 and "cli_generation" not in done
