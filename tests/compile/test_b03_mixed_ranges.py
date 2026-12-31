"""Keep selector roles and mixed range endpoints at their physical addresses."""

import json

import pytest
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec as S
from tests.helpers.xlsx import build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.context.build import _switch_rows
from finance_context.excel.a1 import shift_formula
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.identifiers import SheetNames
from finance_context.formulas.names import NameIndex
from finance_context.graph.trace import trace_graph
from finance_context.layout.params import selector_rows
from finance_context.settings import Settings
from finance_context.store.fs import read_parquet


def _build(path, stream, cells, definitions):
    src = build_xlsx(
        path / "source/source.xlsx", sheets=[S("Names", cells)], defined_names=definitions
    )
    settings = Settings(
        data_dir=path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        embedded_worker=False,
        _env_file=None,
    )
    Pipeline(settings).run(path, job_id="mixed", source_filename=src.name)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("numbered", [None, "{}", "{}E0", "+{}E0", "1.{}"])
def test_selector_tie_uses_caption_and_keeps_both_calendar_series(
    tmp_path, stream, reverse, numbered
):
    # A visually blank cell before the caption must not hide it in the projection.
    cells = [C("B5", "Indicator", type="str")]
    if numbered:
        cells.append(C("A5", "№", type="str"))
        cells.extend(C(f"A{i}", numbered.format(i - 5)) for i in range(6, 13))
    else:
        cells.append(C("A6", " \t\u00a0", type="str"))
    cells += [C(col + "5", str(year)) for year, col in enumerate("DEFG", 2030)]
    for i, label in enumerate(["Scenario Chosen", "Base rate", "Neighbor"], 6):
        cells.append(C(f"B{i}", label, type="str"))
        cells.extend(C(f"{col}{i}", "17" if i == 8 else "1") for col in "DEFG")
    for i, token in enumerate(("Maße", "Masse", "Maße", "Masse"), 9):
        cells += [
            C(f"B{i}", f"Revenue {i}", type="str"),
            C(f"D{i}", "17", f"INDEX(H{i}:I{i},{token})"),
            C(f"H{i}", "17"),
            C(f"I{i}", "17"),
        ]
    defs = [("Maße", "Names!$D$6"), ("Masse", "Names!$D$7")]
    _build(tmp_path, stream, cells, defs[::-1] if reverse else defs)
    layout = json.loads((tmp_path / "layout/layout.json").read_text())
    ctx = json.loads((tmp_path / "context/context.json").read_text())
    for blocks in [layout["sheets"][0]["blocks"], ctx["blocks"]]:
        rows = {r["row"]: r for b in blocks for r in b["rows"]}
        assert [rows[i]["kind"] for i in (6, 7, 8)] == ["flag", "fact", "fact"]
    for i in (6, 7, 8):
        assert rows[i]["values"] == ["17" if i == 8 else "1"] * 4
        assert rows[i]["value_statuses"] == ["cached"] * 4
    assert [p["flags"] for p in ctx["axes"][0]["periods"]] == [{"scenario chosen": True}] * 4
    md = (tmp_path / "context/context.md").read_text()
    for i in (6, 7):
        assert all(f"1 [Names!{col}{i}]" in md for col in "DEFG")
    index = NameIndex.from_workbook(json.loads((tmp_path / "raw/workbook.json").read_text()))
    selected = _switch_rows(tmp_path / "ir/cells.parquet", index)
    assert selector_rows(selected["Names"], False, index, "Names") == {6}
    for i, consumers in [(6, {"D9", "D11"}), (7, {"D10", "D12"})]:
        trace = trace_graph(tmp_path, origin=f"Names!D{i}", direction="dependents")
        assert {n.addr for n in trace.nodes} == {f"D{i}", *consumers}


def test_only_a_referenced_caption_breaks_a_tie():
    rows = {
        i: [
            dict(row=i, col=3, addr=f"C{i}", cached_value=label),
            dict(row=i, col=8, addr=f"H{i}", cached_value="1"),
        ]
        for i, label in enumerate(["Базовая ставка", "Выбор сценария", "Scenario Chosen"], 12)
    }
    for i, ref in enumerate([12, 13, 12, 13, 14], 20):
        rows[i] = [dict(row=i, col=8, addr=f"H{i}", formula_raw=f"INDEX(I{i}:J{i},$H${ref})")]
    assert selector_rows(rows, False, sheet="План") == {13}
    rows[12][0]["cached_value"], rows[13][0]["cached_value"] = (
        rows[13][0]["cached_value"],
        rows[12][0]["cached_value"],
    )
    assert selector_rows(rows, False, sheet="План") == {12}
    for i in (12, 13):
        rows[i].append(dict(row=i, col=1, addr=f"A{i}", cached_value=f"№\u00a0{i}."))
        rows[i].append(dict(row=i, col=10, addr=f"J{i}", cached_value="Выбор сценария"))
    rows[13][0]["cached_value"] = None
    assert selector_rows(rows, False, sheet="План") == {12}
    rows[12][2]["cached_value"] = "№ 4.2.3"
    assert selector_rows(rows, False, sheet="План") == {12}
    for ordinal in ("№ +1.2", "+.1E1", "+1.E+0", "+1,0e-0"):
        rows[12][2]["cached_value"] = ordinal
        assert selector_rows(rows, False, sheet="План") == {12}
    rows[12][2]["cached_value"] = "4.2 Выручка"
    assert selector_rows(rows, False, sheet="План") == {12, 13}


@pytest.mark.parametrize("stream", [False, True])
def test_mixed_ranges_keep_only_verified_precedents(tmp_path, stream):
    cells = [C("C6", "17"), C("D6", "17"), C("F6", "5")]
    pairs = [
        "''!firstRate:D6",
        "C6:''!lastRate",
        "'Names'!firstRate:D6",
        "$C$6:Names!lastRate",
        "firstRate:lastRate",
        "C6:D6",
        "Missing!firstRate:D6",
        "C6:Missing!lastRate",
    ]
    for i, pair in enumerate(pairs, 10):
        cells.append(C(f"J{i}", None if i % 2 else "39", f"SUM({pair})+F6"))
    _build(tmp_path, stream, cells, [("firstRate", "$C$6", 0), ("lastRate", "$D$6", 0)])
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    for i in range(10, 18):
        addr = f"J{i}"
        valid = 12 <= i <= 15
        expect = {addr, "F6"}
        if valid:
            expect.update(("C6", "D6"))
            assert not rows[addr]["unparsed"]
        assert rows[addr]["cached_value"] == (None if i % 2 else "39")
        assert {n.addr for n in trace_graph(tmp_path, origin="Names!" + addr).nodes} == expect
    trace = trace_graph(tmp_path, origin="Names!C6", direction="dependents")
    assert {n.addr for n in trace.nodes} == {"C6", "J12", "J13", "J14", "J15"}


@pytest.mark.parametrize("stream", [False, True])
def test_grid_boundary_name_is_symmetric_and_local(tmp_path, stream):
    pairs = [
        "C6:XFE6",
        "XFE6:C6",
        "$C$6:A1048577",
        "C6:D6",
        "C6:XFE7",  # No definition.
        "C6:''!XFE6",
        "C6:$XFE$6",  # An anchored coordinate cannot be a name.
        "$A$1048577:C6",
    ]
    cells = [C(addr, "17") for addr in ("C6", "D6", "F6")]
    cells += [C(f"J{i}", None, f"SUM({pair})+F6") for i, pair in enumerate(pairs, 10)]
    _build(tmp_path, stream, cells, [("A1048577", "$D$6", 0), ("XFE6", "$D$6", 0)])
    edges = read_parquet(tmp_path / "ir/edges.parquet")
    for i in range(10, 18):
        source = f"Names!J{i}"
        actual = [e["target"] for e in edges if e["source"] == source and not e["unresolved"]]
        area = "Names!D6:C6" if i == 11 else "Names!C6:D6"
        assert actual == ([area] if i < 14 else []) + ["Names!F6"]
        assert sorted(n.addr for n in trace_graph(tmp_path, origin=source).nodes) == (
            (["C6", "D6"] if i < 14 else []) + ["F6", f"J{i}"]
        )


@pytest.mark.parametrize(
    "pair", ["XFC6:XFD6", "A1048575:A1048576", "XFD6:B$5", "XFD6:$B$5", "B$5:XFD6"]
)
def test_shift_past_last_cell_loses_only_its_own_range(pair):
    engine = FormulaEngine()
    text = f"SUM({pair})+F6"
    master = engine.parse(text, sheet="Names", addr="J15")
    assert not master.edges[0].named and master.edges[0].target == "Names!" + pair.replace("$", "")
    copy = shift_parsed(
        master, sheet="Names", from_col=10, from_row=15, to_col=11, to_row=16, sep=",", decimal="."
    )
    direct = engine.parse(shift_formula(text, 10, 15, 11, 16), sheet="Names", addr="K16")
    assert copy == direct
    assert copy.reason == "address" and copy.ast is None and copy.template is None
    assert [edge.target for edge in copy.edges] == ["Names!G7"]


def test_deleted_endpoint_cannot_take_the_column_of_a_mixed_cell():
    engine = FormulaEngine()
    text = "SUM(A5:B$5)+G6"
    master = engine.parse(text, sheet="Names", addr="K8")
    assert [e.target for e in master.edges] == ["Names!A5:B5", "Names!G6"]
    explicit = "SUM(#REF!:A$5)+F7"
    assert shift_formula(text, 11, 8, 10, 9) == explicit
    direct = engine.parse(explicit, sheet="Names", addr="J9")
    assert direct == shift_parsed(
        master, sheet="Names", from_col=11, from_row=8, to_col=10, to_row=9, sep=",", decimal="."
    )
    assert direct.reason == "address" and direct.ast is None and direct.template is None
    assert [e.target for e in direct.edges] == ["Names!F7"]


@pytest.mark.parametrize(
    "axis,broken,neighbor",
    [
        ("1048575:1048576", "1048576:#REF!", "F7"),
        ("1048576:1048575", "#REF!:1048576", "F7"),
        ("$XFC:XFD", "$XFC:#REF!", "G6"),
        ("XFD:$XFC", "#REF!:$XFC", "G6"),
        ("'План 2'!$7:1048576", "'План 2'!$7:#REF!", "F7"),
        ("Names!XFD:Names!$B", "Names!#REF!:Names!$B", "G6"),
    ],
)
def test_deleted_axis_matches_an_explicit_copy(axis, broken, neighbor):
    engine = FormulaEngine()
    text = f"SUM({axis})+F6"
    master = engine.parse(text, sheet="Names", addr="J15")
    assert [e.kind for e in master.edges] == ["range", "ref"]
    col, row, addr = (10, 16, "J16") if neighbor == "F7" else (11, 15, "K15")
    explicit = f"SUM({broken})+{neighbor}"
    assert shift_formula(text, 10, 15, col, row) == explicit
    copy = shift_parsed(
        master,
        sheet="Names",
        from_col=10,
        from_row=15,
        to_col=col,
        to_row=row,
        sep=",",
        decimal=".",
    )
    assert copy == engine.parse(explicit, sheet="Names", addr=addr)
    assert copy.reason == "address" and copy.ast is None and copy.template is None
    assert [e.target for e in copy.edges] == ["Names!" + neighbor]


@pytest.mark.parametrize(
    "pair,shifted,target",
    [
        ("Names!firstRate:D6", "Names!firstRate:E9", "Names!C6:E9"),
        ("Names!$C6:lastRate", "Names!$C9:lastRate", "Names!C9:D6"),
        ("Names!$C6:XFE6", "Names!$C9:XFE6", "Names!C9:D6"),
        ("Names!$C6:A1048577", "Names!$C9:A1048577", "Names!C9:D6"),
        ('""!firstRate:$D$6', '""!firstRate:$D$6', None),
        ("C$6:''!lastRate", "D$6:''!lastRate", None),
    ],
)
def test_shift_mixed_pair_like_an_explicit_copy(pair, shifted, target):
    sheets = SheetNames(["Names", "View"])
    names = NameIndex(
        [
            dict(sheet="Names", name="firstRate", formula="$C$6"),
            dict(sheet="Names", name="lastRate", formula="$D$6"),
            dict(sheet="Names", name="XFE6", formula="$D$6"),
            dict(sheet="Names", name="A1048577", formula="$D$6"),
        ],
        sheets=sheets,
    )
    engine = FormulaEngine(sheets=sheets)
    text = f"SUM({pair})+F6"
    master = engine.parse(text, sheet="View", addr="J15")
    assert shift_formula(text, 10, 15, 11, 18) == f"SUM({shifted})+G9"
    copy = shift_parsed(
        master, sheet="View", from_col=10, from_row=15, to_col=11, to_row=18, sep=",", decimal="."
    )
    assert copy == engine.parse(f"SUM({shifted})+G9", sheet="View", addr="K18")
    assert copy.reason == (None if target else "empty_qualifier")
    for edge in copy.edges:
        names.apply(edge)
    assert [e.target for e in copy.edges] == ([target] if target else []) + ["View!G9"]
    if target:
        area = copy.edges[0]
        assert (area.abs_col, area.abs_row, area.abs_col_end, area.abs_row_end) == (
            (True, True, False, False) if "firstRate" in pair else (True, False, True, True)
        )
