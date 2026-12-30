"""The same physical name must win in IR, selectors and their projections."""

import json

import pytest
from lxml import etree
from tests.helpers.xlsx import CellSpec as C
from tests.helpers.xlsx import SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.excel.a1 import shift_formula
from finance_context.excel.ooxml import _load_names_and_iterate
from finance_context.formulas.engine import FormulaEngine, shift_parsed
from finance_context.formulas.identifiers import SheetNames
from finance_context.formulas.models import Edge
from finance_context.graph.trace import trace_graph
from finance_context.graph.value_sources import value_sources
from finance_context.layout.params import _active_value_col, selector_rows
from finance_context.settings import Settings
from finance_context.store.fs import raw_needs_reparse, read_parquet


def _selectors(token, names, sheet="Ops"):
    rows = {
        r: [
            dict(
                row=r,
                col=4,
                addr=f"D{r}",
                cached_value="1",
                formula_raw=f"INDEX(B{r}:C{r},{token})" if r > 4 else None,
            )
        ]
        for r in (3, 4, 8, 9)
    }
    return selector_rows(rows, False, defined_names=names, sheet=sheet)


@pytest.mark.parametrize("reverse", [False, True])
def test_selector_uses_compiler_scope_and_identity(reverse):
    names = [
        dict(name="Maße", formula="Ops!$D$3"),
        dict(name="Masse", formula="Ops!$D$4"),
    ]
    if reverse:
        names.reverse()
    assert _selectors("MAẞE", names) == {3}
    assert _selectors("MASSE", names) == {4}
    assert _selectors("Ops!$D$3", names) == {3}
    assert _selectors("'Ops'!Maße", [dict(name="Maße", formula="$D$4", sheet="Ops")]) == {4}
    assert _selectors("Maße", names + [dict(name="Maße", formula="$D4", sheet="Ops")]) == set()
    assert (
        _selectors("Maße", names + [dict(name="Maße", formula="Other!$D$3", sheet="Ops")]) == set()
    )


def test_selector_rejects_ambiguous_external_and_foreign_targets():
    names = [
        dict(name="Cap", formula="Ops!$D$3"),
        dict(name="CAP", formula="$D$4", sheet="Ops"),
        dict(name="cap", formula="$D$3", sheet="Ops"),
    ]
    assert not _selectors("Cap", names)
    assert _selectors("CAP", names) == {4}
    assert not _selectors("[2]!CAP", names)
    assert not _selectors("Pick", [dict(name="Pick", formula="Masse!$D$3")], "Maße")
    assert _selectors("Pick", [dict(name="Pick", formula="κοστοσ!$D$3")], "ΚΟΣΤΟΣ") == {3}


def test_only_absent_local_id_enters_workbook_scope():
    xml = etree.fromstring(
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<definedNames><definedName name="Pick">Ops!$D$3</definedName></definedNames>'
        "</workbook>"
    )
    names, _ = _load_names_and_iterate(xml, ["Ops"])
    assert len(names) == 1 and names[0].sheet is None
    for token in ("", "bad", "-1", "1", "0_0", "٠", "9" * 5000):
        xml[0][0].set("localSheetId", token)
        assert not _load_names_and_iterate(xml, ["Ops"])[0]
    xml[0][0].set("localSheetId", "+0000")
    assert _load_names_and_iterate(xml, ["Ops"])[0][0].sheet == "Ops"


def test_named_edges_do_not_vote_for_a_different_physical_sheet():
    for sheet, other in (("Masse", "Maße"), ("A''B", "A'B"), (" Ops", "Ops")):
        edges = [
            Edge(kind="ref", source=f"Ops!A{i}", target=f"{sheet}!D3", named=True) for i in (1, 2)
        ]
        assert _active_value_col(edges, other) is None
        assert _active_value_col(edges, sheet) == 4
        for edge in edges:
            edge.unresolved = True
        assert _active_value_col(edges, sheet) is None


def test_copy_proof_uses_whole_book_even_when_only_one_edge_is_available(tmp_path):
    sheets = SheetNames(["Ops", "ΚΟΣΤΟΣ", "Maße", "Masse", "Ab", "aB"])
    engine = FormulaEngine(sheets=sheets)
    cases = [
        ("κοστοσ!$D$3", "ΚΟΣΤΟΣ!D3"),
        ("κοστος!D3", "ΚΟΣΤΟΣ!D3"),
        ("Maße!D3", "Maße!D3"),
        ("Masse!D3", "Masse!D3"),
        ("Ab!$D3", "Ab!D3"),
        ("aB!D$3", "aB!D3"),
        ("AB!D3", None),
        ("Missing!D3", None),
    ]
    for formula, expected in cases:
        ast = engine.parse(formula, sheet="Ops", addr="A1").ast
        assert sheets.cell_reference(ast, "Ops") == expected
    formulas = [
        ("Ops!A1", "κοστοσ!$D$3", ["ΚΟΣΤΟΣ!D3"]),
        ("Ops!A2", "AB!D3", ["Ab!D3"]),
        ("Ops!A3", "aB!D3", ["Ab!D3"]),
        ("Ops!A4", "Maße!D3", ["Masse!D3"]),
        ("Ops!A5", "Masse!D3", ["Masse!D3"]),
    ]
    cells = [
        dict(sheet=sheet, addr="D3", cached_value="17")
        for sheet in ("ΚΟΣΤΟΣ", "Ab", "Masse", "Maße")
    ]
    assert value_sources(tmp_path, formulas, cells, sheet_names=sheets) == {
        "Ops!A1": "ΚΟΣΤΟΣ!D3",
        "Ops!A5": "Masse!D3",
    }


@pytest.mark.parametrize("name", [r"\Y7", r"Cost\Y7", r"Y7\Cost"])
def test_name_is_one_token_during_shift_and_reparse(name):
    engine = FormulaEngine()
    text = f"{name}+Ops!{name}+G10"
    parsed = engine.parse(text, sheet="Ops", addr="AE13")
    assert shift_formula(text, 31, 13, 32, 13) == f"{name}+Ops!{name}+H10"
    assert not parsed.unparsed
    moved = shift_parsed(
        parsed, sheet="Ops", from_col=31, from_row=13, to_col=32, to_row=13, sep=",", decimal="."
    )
    assert [e.target for e in moved.edges] == [name, f"Ops!{name}", "Ops!H10"]
    assert moved == engine.parse(f"{name}+Ops!{name}+H10", sheet="Ops", addr="AF13")


@pytest.mark.parametrize(
    "pair",
    [
        "''!firstRate:lastRate",
        'firstRate:""!lastRate',
        "firstRate:''!lastRate",
        "'Ops'!firstRate:''!lastRate",
        '""!firstRate:Ops!lastRate',
    ],
)
def test_empty_qualifier_on_either_name_preserves_independent_edges(pair):
    engine = FormulaEngine()
    for call in ("SUM({})", "OFFSET(C5,0,{})"):
        text = call.format(pair) + "+F6"
        parsed = engine.parse(text, sheet="Ops", addr="D12")
        assert parsed.unparsed and parsed.reason == "empty_qualifier"
        assert parsed.ast is parsed.template is None
        assert [e.target for e in parsed.edges if e.target] == ["Ops!F6"]
        moved = shift_parsed(
            parsed, sheet="Ops", from_col=4, from_row=12, to_col=5, to_row=15, sep=",", decimal="."
        )
        assert [e.target for e in moved.edges if e.target] == ["Ops!G9"]
        assert moved == engine.parse(
            call.format(pair).replace("C5", "D8") + "+G9", sheet="Ops", addr="E15"
        )


@pytest.mark.parametrize("stream", [False, True])
def test_physical_switch_scope_and_neighbor_survive_to_markdown(tmp_path, stream):
    src = tmp_path / "source/source.xlsx"
    cells = [C("F2", "Base Case", type="str"), C("G2", "Scenario 2", type="str")]
    for i in (3, 4):
        cells += [
            C(f"B{i}", f"Choice {i}", type="str"),
            C(f"D{i}", "1"),
            C(f"F{i}", "1"),
            C(f"G{i}", "2"),
        ]
    cells += [
        C("C5", "Units", type="str"),
        C("D5", "Values", type="str"),
        C("F6", "5"),
        C("G6", "2"),
    ]
    for i in (8, 9, 10):
        cells += [
            C(f"B{i}", f"Revenue {i}", type="str"),
            C(f"C{i}", "USD", type="str"),
            C(f"D{i}", "17", f"INDEX(F{i}:G{i},Maße)"),
            C(f"F{i}", "17"),
            C(f"G{i}", "19"),
        ]
    cells += [
        C("D14", "6", "InvalidScope+F6"),
        C("D15", "6", "GoodGlobal+F6"),
        C("D16", "6", r"\Y7+F6"),
        C("D17", "6", "SUM(''!First:Last)+F6"),
        C("D18", "6", "LocalRate+F6"),
        C("D19", "7", "SUM('Ops'!LocalRate:NextRate)+F6"),
        C("D20", "6", "SUM(Missing!LocalRate:NextRate)+F6"),
        C("D21", "6", r"\Y7+F6", shared_si=1, shared_ref="D21:E21"),
        C("E21", None, shared_si=1),
        C("E22", "3", r"\Y7+G6"),
    ]
    build_xlsx(
        src,
        sheets=[SheetSpec("Ops", cells)],
        defined_names=[
            ("Maße", "Ops!$D$3"),
            ("Masse", "Ops!$D$4"),
            ("InvalidScope", "Ops!$D$4", 12),
            ("GoodGlobal", "Ops!$D$4"),
            (r"\Y7", "$D$3", 0),
            ("LocalRate", "$D$3", 0),
            ("NextRate", "$D$4", 0),
        ],
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        parse_streaming=stream,
        graph_stream=stream,
        json_stream=stream,
        _env_file=None,
    )
    Pipeline(settings).run(tmp_path, job_id="selectors", source_filename=src.name)
    layout = json.loads((tmp_path / "layout/layout.json").read_bytes())
    context = json.loads((tmp_path / "context/context.json").read_bytes())
    for blocks in [layout["sheets"][0]["blocks"], context["blocks"]]:
        rows = {r["row"]: r["kind"] for b in blocks for r in b["rows"]}
        assert (rows[3], rows[4]) == ("flag", "fact")
    md = (tmp_path / "context/context.md").read_text()
    assert any(
        "Choice 3" in line and "flag" in line and "[Ops!D3]" in line for line in md.splitlines()
    )
    assert {d["name"] for d in context["workbook"]["defined_names"]} == {
        "Maße",
        "Masse",
        "GoodGlobal",
        r"\Y7",
        "LocalRate",
        "NextRate",
    }
    for address, expected in {
        "D8": {"D3", "F8", "G8"},
        "D14": {"F6"},
        "D15": {"D4", "F6"},
        "D16": {"D3", "F6"},
        "D17": {"F6"},
        "D18": {"D3", "F6"},
        "D19": {"D3", "D4", "F6"},
        "D20": {"F6"},
        "E21": {"D3", "G6"},
        "E22": {"D3", "G6"},
    }.items():
        assert {n.addr for n in trace_graph(tmp_path, origin=f"Ops!{address}").nodes} == {
            address,
            *expected,
        }
    rows = {r["addr"]: r for r in read_parquet(tmp_path / "ir/cells.parquet")}
    assert rows["D17"]["cached_value"] == "6" and rows["D17"]["unparsed"]
    assert rows["E21"]["formula_raw"] == rows["E22"]["formula_raw"] == r"\Y7+G6"
    assert rows["E21"]["cached_value"] is None
    raw = tmp_path / "raw"
    assert not raw_needs_reparse(raw)
    path = raw / "workbook.json"
    meta = json.loads(path.read_bytes())
    del meta["name_scope_version"]
    path.write_text(json.dumps(meta))
    assert raw_needs_reparse(raw)
