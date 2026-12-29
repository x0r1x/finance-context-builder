"""Publication identity across pages, workers and independent publishers."""

import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from tests.api.test_b02_publication import _publish, _source, _unavailable
from tests.api.test_b02_recovery import _book, _text
from tests.helpers.xlsx import CellSpec as C

from finance_context.api.app import create_app
from finance_context.api.publication import HEADER
from finance_context.api.routes import slices
from finance_context.app import pipeline
from finance_context.app.shared_cache import record_rebuild_stage
from finance_context.store.publication import PUBLICATION


def _pin(api, url):
    response = api.head(url + "catalog?limit=1000")
    assert response.status_code == 200
    return {HEADER: response.headers[HEADER]}


@pytest.mark.parametrize("stream", [False, True])
def test_pin_catalog_and_observation_across_unit_change(tmp_path, stream, monkeypatch):
    cells = [_text("B3", "Item"), _text("C3", "Unit"), C("D3", "2030"), C("E3", "2031")]
    for i in range(4, 1010):
        cells.extend([
            _text(f"B{i}", f"Доход {i}"), _text(f"C{i}", "RUB"),
            C(f"D{i}", "44"), C(f"E{i}", "45"),
        ])
    data = _book(tmp_path / "pages.xlsx", cells)
    api, dest, _, url = _publish(tmp_path, data, stream=stream)
    page = url + "catalog?limit=1000"
    tail = page + "&offset=1000"
    obs = url + "observations?q=Доход%201009"

    def operation(pin, currency):
        first, last = [api.get(path, headers=pin) for path in (page, tail)]
        assert first.json()["total"] == last.json()["total"] == 1006
        assert [len(r.json()["rows"]) for r in (first, last)] == [1000, 6]
        assert all(row["hints"]["currency"] == currency
                   for r in (first, last) for row in r.json()["rows"])
        response = api.get(obs, headers=pin)
        item = response.json()["observations"][0]
        assert (item["source"]["cell"], item["value"], item["unit"]["currency"]) == (
            "D1009", "44", currency,
        )
        for r in (first, last, response):
            assert r.headers[HEADER] == pin[HEADER]
        return last.headers["etag"]

    build = pipeline.build_context

    def changed_publisher(**kwargs):
        # Simulate a new unit policy during publishing, before render and commit.
        doc = build(**kwargs)
        path = kwargs["context_dir"] / "context.json"
        path.write_bytes(path.read_bytes().replace(b"RUB", b"USD"))
        return doc

    with api:
        one = _pin(api, url)
        tag = operation(one, "RUB")
        assert api.get(page, headers=one).status_code == 200
        record_rebuild_stage(dest, "publish", generation=2)
        monkeypatch.setattr(pipeline, "build_context", changed_publisher)
        _publish(tmp_path, data, stream=stream, generation=2)
        for path in (page, tail, obs, url + "summary"):
            for match in (tag, "*"):
                _unavailable(api, path, {**one, "If-None-Match": match})
        for name in ("context.json", "graph.json", "context.md", "graph.md",
                     "graph/trace?from=Dots!D1009", "graph/trace.md?from=Dots!D1009"):
            assert api.get(url + name, headers=one).status_code == 409
        # A legacy reader still follows latest. A new operation gets all P2.
        assert api.get(tail).json()["rows"][0]["hints"]["currency"] == "USD"
        two = _pin(api, url)
        assert two != one and operation(two, "USD") != tag


def test_persisted_identity_and_same_bytes_different_publishers(tmp_path):
    data = _source(tmp_path / "one.xlsx", True)
    api, dest, _, url = _publish(tmp_path / "one", data)
    other, peer, _, _ = _publish(tmp_path / "two", data)
    settings = api.app.state.ctx.settings
    for path in (dest, peer):
        assert json.loads((path / "meta/meta.json").read_bytes())["generation"] == 1
    with api, other, TestClient(create_app(settings)) as restarted:
        pin = _pin(api, url)
        assert pin == _pin(restarted, url) != _pin(other, url)
        for name in ("context.json", "graph.json", "graph.md", "context.md",
                     "graph/trace?from=Budget!F11", "graph/trace.md?from=Budget!F11",
                     "observations?q=Copy&precedent_depth=1", "summary", "catalog"):
            current = restarted.get(url + name, headers=pin)
            assert current.status_code == 200 and current.headers[HEADER] == pin[HEADER]
            assert current.content == other.get(url + name).content
            assert other.get(url + name, headers=pin).status_code == 409
            if "etag" in current.headers:
                for method in (api.head, api.get):
                    cached = method(url + name, headers={
                        **pin, "If-None-Match": current.headers["etag"],
                    })
                    assert cached.status_code == 304 and cached.headers[HEADER] == pin[HEADER]
        _publish(tmp_path / "one", data)
        assert pin == _pin(api, url)
        check = """
import sys
from fastapi.testclient import TestClient
from finance_context.api.app import create_app
from finance_context.settings import Settings
settings = Settings(data_dir=sys.argv[1], session_id='alpha', embedded_worker=False)
with TestClient(create_app(settings)) as client:
    assert client.head(sys.argv[2]).headers['FCB-Publication'] == sys.argv[3]
"""
        subprocess.run([sys.executable, "-c", check, settings.data_dir, url + "catalog",
                        pin[HEADER]], check=True)


@pytest.mark.parametrize("method", ["get", "head"])
def test_no_delayed_304_or_pin_after_switch(tmp_path, monkeypatch, method):
    data = _source(tmp_path / "race.xlsx", False)
    api, dest, book, url = _publish(tmp_path, data)
    path = url + "catalog"
    original = slices.not_modified

    def switch(tag):
        response = original(tag)
        record_rebuild_stage(dest, "publish", generation=2)
        _publish(tmp_path, data, generation=2)
        return response

    with api:
        pin = _pin(api, url)
        etag = api.get(path, headers=pin).headers["etag"]
        monkeypatch.setattr(slices, "not_modified", switch)
        result = getattr(api, method)(path, headers={**pin, "If-None-Match": etag})
        assert result.status_code == 409 and "etag" not in result.headers
        assert HEADER not in result.headers
        assert api.head(path, headers=pin).status_code == 409
        new = _pin(api, url)
        assert new != pin
        (book / "ir/compile.json").unlink()
        assert api.head(path, headers=new).status_code == 409
        independent = api.get(path)
        assert independent.status_code == 200 and HEADER not in independent.headers


def test_migration_and_session_scope(tmp_path):
    data = _source(tmp_path / "plan.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data)
    other, peer, _, _ = _publish(tmp_path, data, "beta")
    with api, other:
        pin = _pin(api, url)
        assert other.head(url + "catalog", headers=pin).status_code == 409
        saved = peer.rename(tmp_path / "saved")
        dest.rename(peer)
        assert other.get(url + "graph.json").status_code == 409
        peer.rename(dest)
        saved.rename(peer)
        # Missing stage maps must not bless a foreign compiler.
        (dest / "meta/meta.json").unlink()
        (book / "stages.json").unlink()
        (dest / PUBLICATION).unlink()
        raw = book / "raw/inputs.json"
        fields = json.loads(raw.read_bytes())
        fields["compiler"] = "older"
        raw.write_text(json.dumps(fields))
        assert api.head(url + "catalog", headers=pin).status_code == 409
        _publish(tmp_path, data, generation=2)
        restored = json.loads((dest / PUBLICATION).read_bytes())
        assert restored["source_sha256"] == restored["xlsx_sha256"]
        assert restored["stages"]["compile"] == json.loads(raw.read_bytes())["compiler"]
        assert restored["stages"]["compile"] != "older"
        assert pin != _pin(api, url)


@pytest.mark.parametrize("part", ["ir/cells.parquet", "graph/graph.json"])
def test_restore_between_render_and_commit_is_not_adopted(tmp_path, monkeypatch, part):
    data = _source(tmp_path / "budget.xlsx", True)
    api, dest, book, url = _publish(tmp_path, data)
    commit = pipeline.commit_publication
    root = book if part.startswith("ir/") else dest
    path = root / part

    def restore(*args):
        temp = path.with_suffix(".new")
        temp.write_bytes(b"incomplete")
        temp.replace(path)
        commit(*args)

    with api:
        pin = _pin(api, url)
        record_rebuild_stage(dest, "publish", generation=2)
        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "commit_publication", restore)
            with pytest.raises((OSError, ValueError)):
                _publish(tmp_path, data, generation=2)
        assert json.loads((dest / PUBLICATION).read_bytes()) == {}
        _unavailable(api, url + "catalog", {"If-None-Match": "*"})
        _publish(tmp_path, data, generation=3)
        assert pin != _pin(api, url)
        assert api.get(url + "graph/trace?from=Budget!F11").json()["edges"][0]["target"] == (
            "Budget!F10"
        )
