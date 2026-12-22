import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx, write_zip

from finance_context.app.pipeline import Pipeline
from finance_context.graph.value_sources import value_sources
from finance_context.settings import Settings


@pytest.mark.parametrize('stream', [False, True])
def test_graph_publishes_the_selected_value_source(tmp_path, stream):
    book = build_xlsx(tmp_path / 'references.xlsx', sheets=[
        SheetSpec(name='Раскрытия', cells=[
            CellSpec('A1', 'РСБУ', type='str'), CellSpec('A2', 'РСБУ', type='str'),
            CellSpec('A3', 'МСФО', type='str'),
            CellSpec('C1', '42', formula="'Отчёт|итог'!$B$3"),
            CellSpec('C2', '42', formula="IF(A1=A2,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('C3', '42', formula="IF(A1=A3,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('C4', '42', formula="IF(A1=A4,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('C5', '84', formula="IF(A1=A2,'Отчёт|итог'!B3*2,'Отчёт|итог'!D7)"),
            CellSpec('A6', 'Æ', type='str'), CellSpec('A7', 'AE', type='str'),
            CellSpec('C6', '42', formula="IF(A6=A7,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('A8', 'рсбу', type='str'),
            CellSpec('C7', '42', formula="IF(A1=A8,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('A9', 'RUB', type='str'), CellSpec('A10', 'rub', type='str'),
            CellSpec('C8', '42', formula="IF(A9=A10,'Отчёт|итог'!B3,'Отчёт|итог'!D7)"),
            CellSpec('C9', '42', formula="IF(A6=A7,'Отчёт|итог'!B3,'Отчёт|итог'!$B$3)"),
            CellSpec('C10', '42', formula="IF(A6=A11,'Отчёт|итог'!B3,'Отчёт|итог'!$B$3)"),
            CellSpec('C11', '42', formula="+$K$92"),
            CellSpec('K92', '42'),
            CellSpec('A12', '2'), CellSpec('A13', '3'),
            CellSpec('C12', '42', formula="IF(A12=A13,K92,K92)"),
            CellSpec('A14', 'Счёт', type='str'), CellSpec('A15', 'счёт', type='str'),
            CellSpec('C13', '42', formula="IF(A14=A15,K92,'Отчёт|итог'!D7)"),
            CellSpec('C14', '42', formula="+C14"),
            CellSpec('C15', '42', formula="+[Other.xlsx]Sheet1!K92"),
            CellSpec('C16', '43', formula="K92+1"),
            CellSpec('C17', '42', formula="+IF(A14=A15,K92,'Отчёт|итог'!D7)"),
            CellSpec('C18', '42', formula="+IF(A1=A3,K92,'Отчёт|итог'!D7)"),
            CellSpec('C19', '42', formula="+IF(A12=A13,K92,K92)"),
            CellSpec('A20', '#N/A', type='e'),
            CellSpec('A21', '#DIV/0!', type='e'),
            CellSpec('C20', '#N/A', type='e', formula="IF(A20=A3,K92,K92)"),
            CellSpec('C21', '#DIV/0!', type='e', formula="IF(A1=A21,K92,K92)"),
            CellSpec('C22', '#VALUE!', type='e', formula="IF(A12=A13,K92,K92)"),
            CellSpec('C23', '42', formula="IF(A20=A3,K92,K92)"),
            CellSpec('C24', '#N/A', type='e', formula="IF(A1=A2,K92,'Отчёт|итог'!D7)"),
            CellSpec('C25', '#N/A', type='e', formula="+IF(A1=A2,K92,K92)"),
            CellSpec('D26', '#N/A', type='e'),
            CellSpec('C26', '42', formula="+IF(A1=A3,K92,D26)"),
            CellSpec('C27', '43', formula="+IF(A1=A2,K92,K92)"),
            CellSpec('C28', '43', formula="IF(A1=A2,K92,'Отчёт|итог'!D7)"),
            CellSpec('C29', '4.20E+1', formula="IF(A1=A2,K92,'Отчёт|итог'!D7)"),
            CellSpec('C30', None, formula="+IF(A1=A2,K92,D26)"),
            CellSpec('C31', '42', formula="+IF(A1=A2,K92,D26)"),
            CellSpec('D32', None, formula="K92"),
            CellSpec('C32', '42', formula="+IF(A1=A2,D32,D26)"),
            CellSpec('D33', '#N/A', type='e', formula="D26"),
            CellSpec('C33', '42', formula="+IF(A1=A2,D33,K92)"),
            CellSpec('D34', 'Closed', type='str'),
            CellSpec('C34', '42', formula="IF(A1=A2,D34,K92)"),
            CellSpec('C35', '42', formula="+IF(A1=A2,D34,K92)"),
            CellSpec('C36', 'Closed', type='str', formula="IF(A1=A2,D34,K92)"),
            CellSpec('C37', 'Open', type='str', formula="IF(A1=A2,D34,K92)"),
            CellSpec('C38', 'Closed', type='str', formula="+IF(A1=A2,D34,K92)"),
            CellSpec('D39', '2'),
            CellSpec('C39', '7', formula='D39'),
            CellSpec('C40', '2.00', formula='D39'),
        ]),
        SheetSpec(name='Отчёт|итог', cells=[CellSpec('B3', '42'), CellSpec('D7', '42')]),
    ])
    dest = tmp_path / 'out'
    source = dest / 'source' / 'source.xlsx'
    source.parent.mkdir(parents=True)
    source.write_bytes(book.read_bytes())
    settings = Settings(
        data_dir=tmp_path / 'data', graph_stream=stream, json_stream=stream, _env_file=None
    )
    Pipeline(settings).run(dest, job_id='synthetic', source_filename=book.name)
    graph = json.loads((dest / 'graph' / 'graph.json').read_text(encoding='utf-8'))
    links = {link['cell']: link for link in graph['links']}
    expected = {
        "C1": "Отчёт|итог!B3",
        "C2": "Отчёт|итог!B3",
        "C3": "Отчёт|итог!D7",
        "C4": None,
        "C5": None,
        "C6": None,
        "C7": "Отчёт|итог!B3",
        "C8": "Отчёт|итог!B3",
        "C9": "Отчёт|итог!B3",
        "C10": "Отчёт|итог!B3",
        "C11": "Раскрытия!K92",
        "C12": "Раскрытия!K92",
        "C13": "Раскрытия!K92",
        "C14": None,
        "C15": None,
        "C16": None,
        "C17": "Раскрытия!K92",
        "C18": "Отчёт|итог!D7",
        "C19": "Раскрытия!K92",
        "C20": None,
        "C21": None,
        "C22": None,
        "C23": None,
        "C24": None,
        "C25": None,
        "C26": None,
        "C27": None,
        "C28": None,
        "C29": "Раскрытия!K92",
        "C30": "Раскрытия!K92",
        "C31": "Раскрытия!K92",
        "C32": "Раскрытия!D32",
        "C33": None,
        "C34": None,
        "C35": None,
        "C36": "Раскрытия!D34",
        "C37": None,
        "C38": "Раскрытия!D34",
        "C39": None,
        "C40": "Раскрытия!D39",
    }
    assert {
        addr: links.get(f"Раскрытия!{addr}", {}).get("value_source_cell") for addr in expected
    } == expected


def test_self_copy_is_unpublished_and_unselected_if_branch_is_not_a_cycle() -> None:
    cells = [
        {"sheet": "Договоры", "addr": "D9", "cached_value": "2"},
        {"sheet": "Признаки", "addr": "B9", "cached_value": "Да"},
        {"sheet": "Признаки", "addr": "C9", "cached_value": "Да"},
        {"sheet": "Признаки", "addr": "B10", "cached_value": "Да"},
        {"sheet": "Признаки", "addr": "C10", "cached_value": "Нет"},
        {"sheet": "Источник", "addr": "D9", "cached_value": "2"},
        {"sheet": "Сам", "addr": "D9", "cached_value": "2"},
    ]
    refs = [
        "Признаки!B9", "Признаки!C9", "Признаки!B10", "Признаки!C10",
        "Договоры!D9", "Источник!D9", "Сам!D9",
    ]
    formulas = [
        ("Договоры!D9", "D9", ["Договоры!D9"]),
        ("ВыборСамо!D9", "IF(Признаки!B9=Признаки!C9,Договоры!D9,Источник!D9)", refs),
        ("ВыборИсточник!D9", "IF(Признаки!B10=Признаки!C10,Договоры!D9,Источник!D9)", refs),
        ("Сам!D9", "IF(Признаки!B9=Признаки!C9,D9,Источник!D9)", refs),
        ("СамНет!D9", "IF(Признаки!B10=Признаки!C10,D9,Источник!D9)", refs),
    ]
    published = value_sources(Path("."), formulas, cells)
    confirmed = value_sources(Path("."), formulas, cells, include_self=True)
    assert published == {
        "ВыборСамо!D9": "Договоры!D9",
        "ВыборИсточник!D9": "Источник!D9",
        "СамНет!D9": "Источник!D9",
    }
    assert confirmed == {
        **published,
        "Договоры!D9": "Договоры!D9",
        "Сам!D9": "Сам!D9",
    }


@pytest.mark.parametrize('stream', [False, True])
def test_graph_markdown_publishes_value_source(tmp_path, stream):
    dest = tmp_path / 'out'
    build_xlsx(dest / 'source' / 'source.xlsx', sheets=[
        SheetSpec(name='Source|data', cells=[CellSpec('B3', '42')]),
        SheetSpec(name='Model', cells=[
            CellSpec('C1', '42', formula="'Source|data'!B3"),
            CellSpec('C2', '43', formula="'Source|data'!B3+1"),
        ]),
    ])
    settings = Settings(data_dir=tmp_path / 'data', graph_stream=stream, _env_file=None)
    Pipeline(settings).run(dest, job_id='synthetic', source_filename='references.xlsx')
    graph = json.loads((dest / 'graph' / 'graph.json').read_text(encoding='utf-8'))
    markdown = (dest / 'graph' / 'graph.md').read_text(encoding='utf-8').splitlines()
    assert any(line.endswith('| Refs | Value source cell |') for line in markdown)
    for link in graph['links']:
        line = next(line for line in markdown if line.startswith(f"| {link['cell']} |"))
        source = link.get('value_source_cell', '').replace('|', r'\|')
        assert line.removesuffix(' |').rsplit(' | ', 1)[-1] == source


def test_case_ambiguous_sheet_is_not_chosen_by_order():
    from finance_context.formulas.csr import sheet_usage

    for names in (["Ab", "aB"], ["aB", "Ab"]):
        usage = sheet_usage([f"{name}!D9" for name in names])
        assert usage.sheet_name("AB") == "AB"
        assert usage.sheet_name("Ab") == "Ab"
        assert usage.sheet_name("ab ") == "ab "


@pytest.mark.parametrize("stream", [False, True])
def test_shared_and_array_refs_use_only_known_local_sheets(tmp_path: Path, stream: bool):
    dest = tmp_path / "out"
    book = build_xlsx(dest / "source/source.xlsx", sheets=[
        SheetSpec("Model", [
            CellSpec("G13", "2", formula="data!G13", shared_si=7, shared_ref="G13:H13"),
            CellSpec("H13", "4", shared_si=7),
            CellSpec("G14", "2", formula="DATA!G13"),
            CellSpec("G15", "2", formula="[Other.xlsx]data!G13"),
            CellSpec("G16", "2", formula="'Data '!G13"),
            CellSpec("G17", "2", formula="'it''s!here'!G13"),
            CellSpec("G18", "2", formula="AB!G13"),
            CellSpec("G19", "2", formula="SUM(data!G13:G13)"),
        ]),
        SheetSpec("Data", [CellSpec("G13", "2"), CellSpec("H13", "4")]),
        SheetSpec("It's!Here", [CellSpec("G13", "2")]),
        SheetSpec("aB", [CellSpec("G13", "2")]),
        SheetSpec("Ab", [CellSpec("G13", "2")]),
    ])
    with zipfile.ZipFile(book) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    sheet = "xl/worksheets/sheet1.xml"
    members[sheet] = members[sheet].replace(
        b"<f>DATA!G13</f>", b'<f t="array" ref="G14">DATA!G13</f>',
    )
    write_zip(book, members)
    xml = ElementTree.fromstring(members[sheet])
    cells = {cell.get("r"): cell for cell in xml.iterfind(".//{*}c")}
    assert cells["G14"].find("{*}f").get("t") == "array"
    assert cells["G14"].findtext("{*}v") == "2"
    assert cells["H13"].find("{*}f").get("t") == "shared"
    assert cells["H13"].findtext("{*}v") == "4"
    settings = Settings(
        _env_file=None, data_dir=tmp_path, embedded_worker=False,
        parse_streaming=stream, json_stream=stream, graph_stream=stream,
        layout_columnar_facts=stream, parquet_row_group_rows=3,
        minio_endpoint="", minio_bucket="", minio_access_key="", minio_secret_key=None,
        redis_url=f"unix://{tmp_path}/unused.sock",
    )
    Pipeline(settings).run(dest, job_id="synthetic", source_filename=book.name)
    graph = json.loads((dest / "graph/graph.json").read_text(encoding="utf-8"))
    links = {item["cell"]: item for item in graph["links"]}
    for cell, target in {
        "G13": "Data!G13", "H13": "Data!H13", "G14": "Data!G13", "G17": "It's!Here!G13",
    }.items():
        link = links[f"Model!{cell}"]
        assert link["refs"] == [target]
        assert link["value_source_cell"] == target
    for cell in ("G15", "G16", "G18", "G19"):
        assert "value_source_cell" not in links[f"Model!{cell}"]
    assert links["Model!G15"]["refs"] == ["[Other.xlsx]data!G13"]
    assert links["Model!G16"]["refs"] == ["Data !G13"]
    assert links["Model!G18"]["refs"] == ["AB!G13"]
    assert links["Model!G19"]["refs"] == ["Data!G13:G13"]
