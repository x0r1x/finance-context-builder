from pathlib import Path

from fastapi.testclient import TestClient
from tests.api.conftest import _upload, _wait_for_terminal
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx


def test_shared_formula_text_matches_graph_targets_and_caches(
    client: TestClient, tmp_path: Path
) -> None:
    cells = [
        CellSpec("C12", "2040", "SUM(Rates!C:C)", shared_si=4, shared_ref="C12:D12"),
        CellSpec("D12", "2043", shared_si=4),
        CellSpec("C16", "6", "SUM(Data!3:3)", shared_si=5, shared_ref="C16:C17"),
        CellSpec("C17", "15", shared_si=5),
        CellSpec("C18", "5", "SUM(Data!$C:$C)", shared_si=7, shared_ref="C18:D18"),
        CellSpec("D18", "5", shared_si=7),
        CellSpec("C19", "5", "SUM(Data!C3:C4)", shared_si=8, shared_ref="C19:D19"),
        CellSpec("D19", "7", shared_si=8),
        CellSpec("C20", "12", "SUM('Отчёт О''Брайена'!$C:D)", shared_si=9, shared_ref="C20:D20"),
        CellSpec("D20", "21", shared_si=9),
        CellSpec("C21", "21", "SUM(Data!3:$4)", shared_si=10, shared_ref="C21:C22"),
        CellSpec("C22", "15", shared_si=10),
    ]
    data = [
        CellSpec(addr, str(i))
        for i, addr in enumerate(("C3", "D3", "E3", "C4", "D4", "E4"), 1)
    ]
    rates = [
        CellSpec("C2", "2023"), CellSpec("D2", "2024"),
        CellSpec("C3", "17"), CellSpec("D3", "19"),
    ]
    source = build_xlsx(
        tmp_path / "shared.xlsx",
        sheets=[
            SheetSpec("Свод", cells), SheetSpec("Rates", rates),
            SheetSpec("Data", data), SheetSpec("Отчёт О'Брайена", data),
        ],
    )
    job = _upload(client, source).json()["job_id"]
    assert _wait_for_terminal(client, job)["status"] == "succeeded"
    url = f"/v1/context-jobs/{job}"
    links = {link["cell"]: link for link in client.get(url + "/graph.json").json()["links"]}
    for addr, expression, target, cached in (
        ("C12", "Rates!C:C", "Rates!C:C", "2040"),
        ("D12", "Rates!D:D", "Rates!D:D", "2043"),
        ("C16", "Data!3:3", "Data!3:3", "6"),
        ("C17", "Data!4:4", "Data!4:4", "15"),
        ("D18", "Data!$C:$C", "Data!C:C", "5"),
        ("D19", "Data!D3:D4", "Data!D3:D4", "7"),
        ("D20", "'Отчёт О''Брайена'!$C:E", "Отчёт О'Брайена!C:E", "21"),
        ("C22", "Data!4:$4", "Data!4:4", "15"),
    ):
        cell = f"Свод!{addr}"
        assert links[cell]["refs"] == [target]
        assert links[cell]["formula"] == f"SUM({expression})"
        trace = client.get(url + "/graph/trace", params={"from": cell}).json()
        root = next(node for node in trace["nodes"] if node["depth"] == 0)
        assert root["formula"] == links[cell]["formula"]
        assert root["cached_value"] == cached
