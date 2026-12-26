"""Exercise both publishers against the very same OOXML input."""

from fastapi.testclient import TestClient
from tests.helpers.xlsx import build_xlsx

from finance_context.api.app import create_app
from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings
from finance_context.store.paths import session_job_dir, shared_book_dir


def published_rows(tmp_path, sheet):
    source = build_xlsx(tmp_path / "input.xlsx", sheets=[sheet]).read_bytes()
    job = "e" * 64
    results = []
    for mode in (False, True):
        root = tmp_path / str(mode)
        settings = Settings(
            _env_file=None,
            data_dir=root,
            embedded_worker=False,
            parse_streaming=mode,
            graph_stream=mode,
            json_stream=mode,
        )
        shared = shared_book_dir(root, job)
        path = shared / "source/source.xlsx"
        path.parent.mkdir(parents=True)
        path.write_bytes(source)
        Pipeline(settings).run(session_job_dir(root, job), job_id=job, shared_dir=shared)
        prefix = f"/v1/context-jobs/{job}/"
        rows = []
        with TestClient(create_app(settings)) as api:
            catalog = api.get(prefix + "catalog")
            catalog.raise_for_status()
            for row in catalog.json()["rows"]:
                obs = api.get(prefix + "observations", params={"row_key": row["row_key"]})
                obs.raise_for_status()
                assert not obs.json()["truncated"]
                rows.append((row, obs.json()["observations"]))
        results.append(rows)
    assert results[0] == results[1]
    return results[0]
