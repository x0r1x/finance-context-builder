import json

import pytest
from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

from finance_context.app.pipeline import Pipeline
from finance_context.settings import Settings


@pytest.mark.parametrize('stream', [False, True])
def test_graph_publishes_the_selected_value_source(tmp_path, stream):
    book = build_xlsx(tmp_path / 'references.xlsx', sheets=[
        SheetSpec(name='Раскрытия', cells=[
            CellSpec('A1', 'РСБУ', type='str'), CellSpec('A2', 'РСБУ', type='str'),
            CellSpec('A3', 'МСФО', type='str'),
            CellSpec('C1', '42', formula="'Отчёт'!$B$3"),
            CellSpec('C2', '42', formula="IF(A1=A2,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('C3', '42', formula="IF(A1=A3,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('C4', '42', formula="IF(A1=A4,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('C5', '84', formula="IF(A1=A2,'Отчёт'!B3*2,'Отчёт'!D7)"),
            CellSpec('A6', 'Æ', type='str'), CellSpec('A7', 'AE', type='str'),
            CellSpec('C6', '42', formula="IF(A6=A7,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('A8', 'рсбу', type='str'),
            CellSpec('C7', '42', formula="IF(A1=A8,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('A9', 'RUB', type='str'), CellSpec('A10', 'rub', type='str'),
            CellSpec('C8', '42', formula="IF(A9=A10,'Отчёт'!B3,'Отчёт'!D7)"),
            CellSpec('C9', '42', formula="IF(A6=A7,'Отчёт'!B3,'Отчёт'!$B$3)"),
            CellSpec('C10', '42', formula="IF(A6=A11,'Отчёт'!B3,'Отчёт'!$B$3)"),
        ]),
        SheetSpec(name='Отчёт', cells=[CellSpec('B3', '42'), CellSpec('D7', '42')]),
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
    assert links['Раскрытия!C1']['value_source_cell'] == 'Отчёт!B3'
    assert links['Раскрытия!C2']['value_source_cell'] == 'Отчёт!B3'
    assert links['Раскрытия!C3']['value_source_cell'] == 'Отчёт!D7'
    assert links['Раскрытия!C4'].get('value_source_cell') is None
    assert links['Раскрытия!C5'].get('value_source_cell') is None
    assert links['Раскрытия!C6'].get('value_source_cell') is None
    assert links['Раскрытия!C7']['value_source_cell'] == 'Отчёт!B3'
    assert links['Раскрытия!C8']['value_source_cell'] == 'Отчёт!B3'
    assert links['Раскрытия!C9']['value_source_cell'] == 'Отчёт!B3'
    assert links['Раскрытия!C10'].get('value_source_cell') is None
