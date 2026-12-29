"""Shared references and stopped definitions keep their meaning across raw chunks."""

import hashlib
import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel import parse_workbook
from finance_context.excel.a1 import index_to_col, shift_formula
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.stage import compile_workbook, ir_is_current
from finance_context.graph.trace import trace_graph
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


@pytest.fixture(params=[False, True], ids=["loaded", "stream"])
def settings(request, tmp_path):
    return Settings(
        data_dir=tmp_path / "data",
        parse_streaming=request.param,
        graph_stream=request.param,
        json_stream=request.param,
        _env_file=None,
    )


def _pad(count):
    # Keep the filler outside every observed column, including Z and AA.
    return [C(index_to_col(100 + i) + "1", str(i)) for i in range(count)]


def _book(dest, settings, cells, names=None, *, pipeline=False):
    source = dest / "source/source.xlsx"
    build_xlsx(source, sheets=[SheetSpec("Ops", cells)], defined_names=names)
    if pipeline:
        Pipeline(settings).run(dest, job_id="bounds", source_filename=source.name)
    else:
        parse_workbook(source, dest, settings)
        compile_workbook(dest, settings=settings)
    assert ir_is_current(dest)
    raw = read_parquet(dest / "raw/cells.parquet")
    rows = {r["addr"]: r for r in read_parquet(dest / "ir/cells.parquet")}
    edges = read_parquet(dest / "ir/edges.parquet")
    return raw, rows, edges


def _links(dest):
    graph = json.loads((dest / "graph/graph.json").read_bytes())
    return {link["cell"]: link for link in graph["links"]}


def _stops(dest):
    path = dest / "ir/formula_stops.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("position", [2047, 2048, 2049, 4096])
def test_column_group_at_chunk_boundary(tmp_path, settings, position):
    cells = _pad(position - 3) + [
        C("Z6", "5"),
        C("AA6", "6"),
        C("AC6", "5", "SUM(Z:Z)", shared_si=2, shared_ref="AC6:AD6"),
        C("AD6", "6", shared_si=2),
        C("AE6", "7", "AD6+1"),
    ]
    raw, rows, edges = _book(tmp_path, settings, cells, pipeline=position == 2048)
    assert raw[position - 1]["addr"] == "AC6"
    assert raw[position]["formula_raw"] == rows["AD6"]["formula_raw"] == "SUM(AA:AA)"
    arg = json.loads(rows["AD6"]["ast_json"])["args"][0]
    assert arg["col_only"] and arg["start"]["col"] == arg["end"]["col"] == 27
    assert [e["target"] for e in edges] == ["Ops!Z:Z", "Ops!AA:AA", "Ops!AD6"]
    if position == 2048:
        assert _links(tmp_path)["Ops!AD6"]["refs"] == ["Ops!AA:AA"]
        trace = trace_graph(tmp_path, origin="Ops!AE6")
        assert [(n.addr, n.cached_value) for n in trace.nodes] == [
            ("AE6", "7"),
            ("AD6", "6"),
            ("AA6", "6"),
        ]


@pytest.mark.parametrize("padding", [2045, 2046])
def test_shift_cannot_bind_an_outside_name(tmp_path, settings, padding):
    cells = _pad(padding) + [
        C("B5", "77"),
        C("AC6", "5", "XFD6", shared_si=3, shared_ref="AC6:AD6"),
        C("AD6", "#REF!", type="e", shared_si=3),
        C("AE6", "77", "XFE6"),
        C("XFD6", "5"),
    ]
    raw, rows, edges = _book(
        tmp_path, settings, cells, [("XFE6", "Ops!$B$5")], pipeline=padding == 2046
    )
    assert raw[padding + 2]["formula_raw"] == rows["AD6"]["formula_raw"] == "#REF!"
    assert rows["AD6"]["unparsed"] and rows["AD6"]["ast_json"] is None
    assert rows["AD6"]["cached_value"] == "#REF!" and rows["AD6"]["cache_type"] == "e"
    assert _stops(tmp_path) == [{"sheet": "Ops", "addr": "AD6", "reason": "address"}]
    assert [(e["source"], e["target"]) for e in edges] == [
        ("Ops!AC6", "Ops!XFD6"),
        ("Ops!AE6", "Ops!B5"),
    ]
    if padding == 2046:
        links = _links(tmp_path)
        assert links["Ops!AD6"]["refs"] == [] and links["Ops!AD6"]["formula_class"] is None
        assert links["Ops!AE6"]["refs"] == ["Ops!B5"]
        assert [n.addr for n in trace_graph(tmp_path, origin="Ops!AE6").nodes] == ["AE6", "B5"]


def test_real_stop_and_name_literals(tmp_path, settings):
    names = [
        (name, f'Ops!$B$5+LEN("{lit}")' + "+0" * n)
        for name, lit, n in [
            ("Alpha", "[", 800),
            ("Bravo", "#REF!", 800),
            ("Delta", "a", 800),
            ("Расчёт", 'он сказал ""[#REF!]""', 800),
            ("Short", "[", 0),
            ("Текст", 'он сказал ""#REF!""', 0),
        ]
    ] + [
        ("Outside", "'[1]Plan 2'!$B$5"),
        ("Deleted", "Ops!#REF!"),
        ("ExternalSum", 'SUM([2]Ops!$C$1:$C$4)+LEN("#REF!")'),
    ]
    cells = [
        C("B5", "5"),
        C("C6", "7"),
        C("D11", "7", "1+6"),
        C("D15", "7", "IF(1,C6" + "+0" * 820 + ",0)"),
        C("D16", "7", "D15"),
        C("D17", "7", "D16+C18-7"),
        C("C18", "7"),
        C("F7", "13", "Alpha+C6"),
        C("G7", "7", "C6"),
        C("A1", "План", type="str"),
        C("A2", "План", type="str"),
        C("F8", "7", "IF(A1=A2,C6,Bravo)"),
        C("F9", "7", "IF(A1=A2,C6,0)"),
        *(C(f"D{i}", "6", name) for i, (name, _) in enumerate(names[:4], 7)),
        *(C(f"E{i}", "6", name) for i, (name, _) in enumerate(names[4:], 7)),
    ]
    _, rows, edges = _book(tmp_path, settings, cells, names, pipeline=True)
    expected = {f"D{i}": name for i, (name, _) in enumerate(names[:4], 7)}
    expected.update(F7="Alpha", F8="Bravo", D15=None)
    stops = _stops(tmp_path)
    assert len(stops) == len(expected)
    assert all(s["sheet"] == "Ops" and s["reason"] == "ast_depth" for s in stops)
    assert {s["addr"]: s.get("defined_name") for s in stops} == expected
    assert {a for a, r in rows.items() if r["unparsed"]} == set(expected)
    links = _links(tmp_path)
    for addr in expected:
        assert links["Ops!" + addr]["formula_class"] is None
        assert rows[addr]["cached_value"] is not None
        assert rows[addr]["ast_json"] is None and rows[addr]["formula_template"] is None
        assert not links["Ops!" + addr].get("value_source_cell")
    assert links["Ops!F9"]["value_source_cell"] == "Ops!C6"
    assert links["Ops!D11"]["formula_class"] == "hardcoded"
    assert links["Ops!G7"]["refs"] == ["Ops!C6"]
    assert links["Ops!D17"]["refs"] == ["Ops!D16", "Ops!C18"]
    assert links["Ops!F7"]["refs"] == ["Alpha", "Ops!C6"]
    assert [(e["source"], e["target"]) for e in edges if e["kind"] == "external"] == [
        ("Ops!E9", "'[1]Plan 2'!$B$5"),
        ("Ops!E11", 'SUM([2]Ops!$C$1:$C$4)+LEN("#REF!")'),
    ]
    assert {e["target"] for e in edges if e["unresolved"]} == {
        "Alpha",
        "Bravo",
        "Delta",
        "Расчёт",
        "Short",
        "Текст",
        "Deleted",
    }
    path = tmp_path / "ir/formula_stops.jsonl"
    original = path.read_bytes()
    stamp = json.loads((tmp_path / "ir/compile.json").read_bytes())
    assert stamp["stops_sha256"] == hashlib.sha256(original).hexdigest()
    path.unlink()
    assert not ir_is_current(tmp_path)
    compile_workbook(tmp_path, settings=settings)
    assert path.read_bytes() == original and ir_is_current(tmp_path)


@pytest.mark.parametrize(
    "text,dc,dr,want",
    [
        ("SUM(Z:$AA,$Z:AA,$Z:$AA)", 1, 1, "SUM(AA:$AA,$Z:AB,$Z:$AA)"),
        ("SUM('План 1'!AA:AB,Ops!B:$C)", -1, 1, "SUM('План 1'!Z:AA,Ops!A:$C)"),
        ("SUM(9:10,$1:9,9:$10,$2:$8)", -1, 1, "SUM(10:11,$1:10,10:$10,$2:$8)"),
        ("SUM(Q1!AA:$AB)", -1, 1, "SUM(Q1!Z:$AB)"),
        ("SUM(Ops!10:11,3:$5)", 1, -1, "SUM(Ops!9:10,2:$5)"),
        ("SUM($B2:AA$9,$C$4)", -1, -1, "SUM($B1:Z$9,$C$4)"),
        ('LEN("a""Z:Z 9:10")+SUM(Z:Z)', 1, 1, 'LEN("a""Z:Z 9:10")+SUM(AA:AA)'),
        ("SUM(XFE:XFF)+XFE6", 1, 1, "SUM(XFE:XFF)+XFE6"),
        ("SUM($A:A)", -1, 0, None),
        ("SUM(XFC:XFD)", 1, 0, None),
        ("SUM(1:4)", 0, -1, None),
        ("SUM($1:1048576)", 0, 1, None),
        ("SUM(A3:$B$8)", -1, 0, None),
        ("SUM(A1:XFD3)", 1, 0, None),
        ("A6", -1, 0, None),
        ("A1", 0, -1, None),
        ("B1048576", 0, 1, None),
        ("$A$1+$XFD$1048576", -1, -1, "$A$1+$XFD$1048576"),
    ],
)
def test_text_and_ast_shift_agree(text, dc, dr, want):
    engine = FormulaEngine()
    master = engine.parse(text, sheet="Ops", addr="D4")
    assert not master.unparsed
    raw = shift_formula(text, 4, 4, 4 + dc, 4 + dr)
    shifted = shift_parsed(
        master,
        sheet="Ops",
        from_col=4,
        from_row=4,
        to_col=4 + dc,
        to_row=4 + dr,
        sep=",",
        decimal=".",
    )
    if want is None:
        assert "#REF!" in raw
        assert shifted.reason == "address" and not shifted.edges
    else:
        assert raw == want
        direct = engine.parse(raw, sheet="Ops", addr=f"{index_to_col(4 + dc)}{4 + dr}")
        assert not direct.unparsed and shifted == direct


def test_reversed_groups_and_row_limits(tmp_path, settings):
    cells = _pad(2047) + [
        C("B6", "#REF!", type="e", shared_si=1),
        C("C6", "5", "A6", shared_si=1, shared_ref="B6:C6"),
        C("D6", "6", shared_si=2),
        C("E6", "7", "SUM(AA:AA)", shared_si=2, shared_ref="D6:E6"),
        C("F6", "#REF!", type="e", shared_si=3),
        C("G6", "5", "A1048576", shared_si=4, shared_ref="G6:G7"),
        C("H6", "5", "SUM(9:10)", shared_si=5, shared_ref="H6:H7"),
        C("F7", "5", "A1", shared_si=3, shared_ref="F6:F7"),
        C("G7", "#REF!", type="e", shared_si=4),
        C("H7", "5", shared_si=5),
    ]
    _, rows, edges = _book(tmp_path, settings, cells)
    assert {(s["addr"], s["reason"]) for s in _stops(tmp_path)} == {
        (a, "address") for a in ("B6", "F6", "G7")
    }
    assert rows["D6"]["formula_raw"] == "SUM(Z:Z)"
    assert rows["H7"]["formula_raw"] == "SUM(10:11)"
    assert {e["source"]: e["target"] for e in edges} == {
        f"Ops!{a}": f"Ops!{b}"
        for a, b in [
            ("C6", "A6"),
            ("D6", "Z:Z"),
            ("E6", "AA:AA"),
            ("G6", "A1048576"),
            ("H6", "9:10"),
            ("F7", "A1"),
            ("H7", "10:11"),
        ]
    }


def test_explicit_error_is_not_a_shift_failure(tmp_path, settings):
    cells = _pad(2047) + [
        C("F5", "#REF!", '#REF!+LEN("#REF!")+A1', type="e", shared_si=5, shared_ref="F5:G5"),
        C("G5", "#REF!", type="e", shared_si=5),
    ]
    _, rows, edges = _book(tmp_path, settings, cells)
    assert not rows["G5"]["unparsed"]
    assert [e["target"] for e in edges] == ["Ops!A1", "Ops!B1"]
    assert not (tmp_path / "ir/formula_stops.jsonl").exists()


def test_shorter_member_can_still_be_outside_grid(tmp_path, settings):
    cells = _pad(100) + [
        C("B9", "1", "XFD1048576" + " " * 32759, shared_si=4, shared_ref="B9:C9"),
        C("C9", "#REF!", type="e", shared_si=4),
    ]
    _, rows, edges = _book(tmp_path, settings, cells)
    assert len(rows["C9"]["formula_raw"]) < 32768
    assert [(s["addr"], s["reason"]) for s in _stops(tmp_path)] == [
        ("B9", "length"),
        ("C9", "address"),
    ]
    assert not edges
