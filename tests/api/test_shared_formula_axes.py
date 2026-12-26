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


def test_shared_axes_and_short_defined_names(client: TestClient, tmp_path: Path) -> None:
    cases = [
        ("SUM(Net:C$2)", "SUM(Net:D$2)", []),
        ("SUM(Net:$C$2)+SUM(План!C:C)", "SUM(Net:$C$2)+SUM(План!D:D)", []),
        ("SUM(B : C)", "SUM(C : D)", ["Report!C:D"]),
        ("SUM(План!B :C)", "SUM(План!C :D)", ["План!C:D"]),
        ("SUM(План!$B: C)", "SUM(План!$B: D)", ["План!B:D"]),
        ("SUM(nET : Tax)", "SUM(nET : Tax)", ["nET:Tax"]),
        ("SUM(Net:Tail)", "SUM(Net:Tail)", ["Net:Tail"]),
    ]
    cells = [CellSpec("B2", "1"), CellSpec("C2", "2"), CellSpec("D2", "3")]
    report = cells.copy()
    for n, (master, _, _) in enumerate(cases, 10):
        report.extend([
            CellSpec(f"P{n}", "0", master, shared_si=n, shared_ref=f"P{n}:Q{n}"),
            CellSpec(f"Q{n}", "0", shared_si=n),
        ])
    report.extend([
        CellSpec("N40", "6", "SUM(2 : 2)", shared_si=40, shared_ref="N40:N41"),
        CellSpec("N41", "0", shared_si=40),
    ])
    source = build_xlsx(
        tmp_path / "names.xlsx",
        sheets=[SheetSpec("Report", report), SheetSpec("План", cells)],
        defined_names=[("Net", "Report!$B$2"), ("Tax", "$C$2", 0), ("Tail", "Report!$D$2")],
    )
    job = _upload(client, source).json()["job_id"]
    assert _wait_for_terminal(client, job)["status"] == "succeeded"
    url = f"/v1/context-jobs/{job}/graph.json"
    links = {link["cell"]: link for link in client.get(url).json()["links"]}
    for n, (master, text, refs) in enumerate(cases, 10):
        assert links[f"Report!P{n}"]["formula"] == master
        child = links[f"Report!Q{n}"]
        assert (child["formula"], child["refs"]) == (text, refs)
    assert links["Report!N41"]["formula"] == "SUM(3 : 3)"
    assert links["Report!N41"]["refs"] == ["Report!3:3"]
