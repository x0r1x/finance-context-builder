from pathlib import Path

import pytest

from finance_context.graph.trace import ObservationInputs, TraceInputsChanged


@pytest.mark.parametrize("with_trace", [False, True])
@pytest.mark.parametrize("colocated", [False, True])
def test_observation_validator_tracks_layout_of_selected_cells(
    tmp_path: Path, with_trace: bool, colocated: bool,
) -> None:
    dest, book = tmp_path / "report", tmp_path / "shared"
    owner = dest if colocated else book
    cells = owner / "ir" / "cells.parquet"
    cells.parent.mkdir(parents=True)
    cells.touch()
    layout = owner / "layout" / "layout.json"
    layout.parent.mkdir()

    def capture() -> ObservationInputs:
        return ObservationInputs.capture(dest, book, with_trace=with_trace)

    missing = capture()
    layout.write_text("{}", encoding="utf-8")
    before = capture()
    assert before.cache_key() != missing.cache_key()
    assert before.read_consistently(dest, book, capture) == before
    replacement = layout.with_suffix(".tmp")
    replacement.write_text("[]", encoding="utf-8")
    with pytest.raises(TraceInputsChanged):
        before.read_consistently(dest, book, lambda: replacement.replace(layout))
    assert capture().cache_key() != before.cache_key()
    layout.unlink()
    assert capture().cache_key() == missing.cache_key()
