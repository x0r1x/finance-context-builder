"""Only local, supported header cells own calendar periods."""

from __future__ import annotations

from datetime import date

import pytest

from finance_context.excel.a1 import format_addr
from finance_context.layout.detect import detect_layout


def _cell(row, col, value, formula=None, sheet="План"):
    return {
        "sheet": sheet,
        "row": row,
        "col": col,
        "addr": format_addr(col, row),
        "cached_value": str(value) if value is not None else None,
        "formula_raw": formula,
        "formula_template": None,
        "hidden": False,
        "number_format": None,
        "comment": None,
        "unparsed": False,
    }


@pytest.mark.parametrize("caption", ["Показатель", "Year", "Metric"])
@pytest.mark.parametrize(
    "years",
    [
        [2024, 2025, 2026, 2027, 2028, 2029],
        [2029, 2028, 2027, 2026, 2025, 2024],
        [2029, 2028, 2026, 2025, 2024],
        [2024, 2025, 2026, 2028, 2029],
    ],
)
def test_ordered_years_keep_physical_columns(caption, years):
    cells = [_cell(4, 2, caption), _cell(4, 3, "Ед. изм."), _cell(13, 2, "EBITDA")]
    for col, year in enumerate(years, 4):
        cells.extend(
            [
                _cell(3, col, "Факт" if year == 2024 else "Прогноз"),
                _cell(4, col, year),
                _cell(13, col, 990 + col),
            ]
        )
    sheet = detect_layout(cells).sheets[0]
    assert [[(p.col, p.period_key) for p in a.periods] for a in sheet.axes] == [
        [(col, str(year)) for col, year in enumerate(years, 4)]
    ]
    assert [r.row for r in sheet.blocks[0].rows if r.label == "EBITDA"] == [13]


@pytest.mark.parametrize(
    ("caption", "values"),
    [
        ("Item", [2024, 2026, 2025]),
        ("Год ввода", [2027, 2026, 2025]),
        ("Costs", [2025, 2024, 2023]),
    ],
)
def test_reordered_or_data_years_do_not_create_calendar(caption, values):
    cells = [_cell(1, 1, caption), _cell(2, 1, "Выручка")]
    for col, value in enumerate(values, 2):
        cells.extend([_cell(1, col, value), _cell(2, col, col)])
    assert not detect_layout(cells).sheets[0].axes


def _quarters(start_row, start_col, count, *, linked=False):
    cells = [_cell(start_row + 3, start_col - 3, "Выручка")]
    if linked:
        cells.append(_cell(start_row + 1, start_col - 3, "Прогноз продаж"))
    for i in range(count):
        col = start_col + 2 * i
        end = date(2018 + i // 4, (i % 4 + 1) * 3, (31, 30, 30, 31)[i % 4])
        addr = format_addr(col, 5)
        cells.append(_cell(start_row, col, end, f"=Dates!{addr}" if linked else None))
        cells.append(_cell(start_row + 3, col, 101 + 10 * i))
        if linked:
            cells.append(_cell(5, col, end, sheet="Dates"))
    return cells


@pytest.mark.parametrize("linked", [True, False])
def test_quarter_end_dates_cross_empty_spacers(linked):
    sheet = detect_layout(_quarters(8, 5, 39, linked=linked)).sheets[0]
    assert len(sheet.axes) == 1
    axis = sheet.axes[0]
    assert axis.grain == "quarter"
    assert [(p.col, p.period_key) for p in axis.periods] == [
        (5 + 2 * i, f"{2018 + i // 4}Q{i % 4 + 1}") for i in range(39)
    ]
    assert all(p.start_date is None and p.end_date is None for p in axis.periods)


@pytest.mark.parametrize(("row", "col"), [(8, 5), (15, 8), (20, 40)])
def test_isolated_date_and_scenarios_remain_local(row, col):
    cells = _quarters(row, col, 3)
    for offset, name in enumerate(["31.03.2020", "Base Case", "Стресс"], 3):
        cells.extend(
            [
                _cell(row, col + 2 * offset, name),
                _cell(row + 3, col + 2 * offset, 101 + 10 * offset),
            ]
        )
    sheet = detect_layout(cells).sheets[0]
    assert [[p.period_key for p in a.periods] for a in sheet.axes] == [
        ["2018Q1", "2018Q2", "2018Q3"]
    ]
    assert [b.kind for b in sheet.blocks] == ["timeline", "params"]
    local = sheet.blocks[1]
    assert [(h.col, h.period_key) for h in local.axis.headers] == [
        (col + 6, "2020-03-31"),
        (col + 8, "base-case"),
        (col + 10, "стресс"),
    ]
    assert [(r.row, r.label, [c.col for c in r.cells]) for r in local.rows] == [
        (row + 3, "Выручка", [col + 6, col + 8, col + 10])
    ]


@pytest.mark.parametrize("first", [1901, 1961])
def test_literal_historical_years_are_not_filtered_by_century(first):
    cells = [_cell(8, 2, "Год"), _cell(11, 2, "Выручка")]
    for i in range(5):
        cells.extend([_cell(8, 5 + 2 * i, date(first + i, 12, 31)), _cell(11, 5 + 2 * i, 100 + i)])
    sheet = detect_layout(cells).sheets[0]
    assert [p.period_key for p in sheet.axes[0].periods] == [str(first + i) for i in range(5)]


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("lookup", [False, True])
def test_unconfirmed_annual_formula_ladder_stays_local(archive, lookup):
    cells = [_cell(11, 2, "Коэффициент"), _cell(5, 2, "Настройки", sheet="Шкала")]
    for i in range(5):
        col = 5 + 2 * i
        d = date(1900 + i, 12, 31)
        ref = f"'Шкала'!{format_addr(col, 5)}"
        formula = f"=INDEX({ref},1)" if lookup else f"={ref}"
        cells.extend(
            [
                _cell(5, col, d, f"=DATE({d.year},12,31)", "Шкала"),
                _cell(14, col, date(2020 + i, 12, 31), sheet="Шкала"),
                _cell(8, col, d, formula),
                _cell(11, col, 10 + i),
            ]
        )
    if archive:
        cells.append(_cell(20, 26, date(1902, 7, 1), sheet="Архив"))
    plan = next(s for s in detect_layout(cells).sheets if s.name == "План")
    assert not plan.axes
    assert [c.col for b in plan.blocks for r in b.rows if r.row == 11 for c in r.cells] == [
        5,
        7,
        9,
        11,
        13,
    ]


@pytest.mark.parametrize(
    "labels",
    [
        ("Начало периода", "Конец периода", "Выручка"),
        ("Period start", "Period end", "Revenue"),
    ],
)
@pytest.mark.parametrize("cumulative_first", [False, True])
def test_quarter_and_ytd_with_common_ends_are_distinct(labels, cumulative_first):
    cells = []
    for top, cumulative in [(3, cumulative_first), (9, not cumulative_first)]:
        cells.extend(_cell(top + i, 2, label) for i, label in enumerate(labels))
        for i, (start, end) in enumerate(
            zip(["01.01", "01.04", "01.07"], ["31.03", "30.06", "30.09"], strict=True)
        ):
            col = i + 4
            cells.extend(
                [
                    _cell(top, col, ("01.01" if cumulative else start) + ".2024"),
                    _cell(top + 1, col, end + ".2024"),
                    _cell(top + 2, col, 310 if cumulative else 110),
                ]
            )
    sheet = detect_layout(cells).sheets[0]
    assert len(sheet.axes) == 2
    assert [b.axis_ids for b in sheet.blocks] == [[a.id] for a in sheet.axes]
    assert [a.periods[1].start_date for a in sheet.axes] == (
        ["2024-01-01", "2024-04-01"] if cumulative_first else ["2024-04-01", "2024-01-01"]
    )
    assert all(a.periods[1].end_date == "2024-06-30" for a in sheet.axes)


@pytest.mark.parametrize(
    "caption,tokens",
    [
        ("Квартал", ["1", "2"]),
        ("Period", ["Q1", "Q2"]),
        ("Период", ["I кв.", "II кв."]),
    ],
)
def test_quarter_groups_do_not_fill_missing_periods(caption, tokens):
    cells = [_cell(6, 2, "Год"), _cell(7, 2, caption), _cell(9, 2, "Продажи")]
    for i, col in enumerate([5, 6, 8, 9]):
        cells.extend(
            [
                _cell(6, col, 2022 + i // 2),
                _cell(7, col, tokens[i % 2]),
                _cell(9, col, 111 + i),
            ]
        )
    sheet = detect_layout(cells).sheets[0]
    assert [(p.col, p.period_key) for axis in sheet.axes for p in axis.periods] == [
        (5, "2022Q1"),
        (6, "2022Q2"),
        (8, "2023Q1"),
        (9, "2023Q2"),
    ]


@pytest.mark.parametrize("sparse_first", [True, False])
def test_side_table_has_its_own_name_and_periods(sparse_first):
    sparse, dense = (5, 40) if sparse_first else (40, 5)
    cells = _quarters(8, sparse, 3)
    cells.extend([_cell(8, dense - 3, "Item"), _cell(11, dense - 3, "Costs")])
    for i, year in enumerate([2022, 2023, 2024]):
        cells.extend([_cell(8, dense + i, year), _cell(11, dense + i, 10 + i)])
    sheet = detect_layout(cells).sheets[0]
    assert {
        r.label: [(h.col, h.period_key) for h in b.axis.headers]
        for b in sheet.blocks
        if b.kind == "timeline"
        for r in b.rows
        if r.row == 11
    } == {
        "Выручка": [(sparse + 2 * i, f"2018Q{i + 1}") for i in range(3)],
        "Costs": [(dense + i, str(2022 + i)) for i in range(3)],
    }


@pytest.mark.parametrize("shift", [0, 35])
@pytest.mark.parametrize(
    ("sides", "expected"),
    [
        ({1: None, 2: "База"}, ["", "база"]),
        ({2: "31.03.2023", 3: "Base Case"}, ["2023-03-31", "base-case"]),
        ({-2: "31.03.2023", -1: "Base Case"}, ["2023-03-31", "base-case"]),
        ({-1: "База", 1: None, 2: "Стресс"}, ["база", "", "стресс"]),
    ],
)
def test_local_values_on_either_side_survive_blank_headers_and_spacers(shift, sides, expected):
    first = 9 + shift
    cells = _quarters(8, first, 3)
    cells[0] = _cell(11, 2 + shift, "Выручка")
    positions = []
    for offset, caption in sides.items():
        col = (first if offset < 0 else first + 4) + 2 * offset
        positions.append(col)
        if caption:
            cells.append(_cell(8, col, caption))
        cells.append(_cell(11, col, 100 + offset))
    sheet = detect_layout(cells).sheets[0]
    timeline, params = sheet.blocks
    assert timeline.kind == "timeline" and params.kind == "params"
    assert [p.period_key for p in sheet.axes[0].periods] == ["2018Q1", "2018Q2", "2018Q3"]
    assert [(h.col, h.period_key) for h in params.axis.headers] == [
        (col, key or f"c{col}") for col, key in zip(positions, expected, strict=True)
    ]
    assert [cell.col for cell in params.rows[0].cells] == positions
    assert not {cell.col for cell in timeline.rows[0].cells} & set(positions)


def test_value_under_blank_between_descending_headers_stays_local():
    cells = [
        _cell(4, 2, "Показатель"),
        _cell(4, 3, "Ед. изм."),
        _cell(9, 2, "Оборот"),
        _cell(9, 3, "млн руб."),
    ]
    for i, year in enumerate([2031, 2030, None, 2028, 2027]):
        if year is not None:
            cells.append(_cell(4, 4 + i, year))
        cells.append(_cell(9, 4 + i, 201 + i))
    sheet = detect_layout(cells).sheets[0]
    assert [p.period_key for a in sheet.axes for p in a.periods] == ["2031", "2030", "2028", "2027"]
    params = [b for b in sheet.blocks if b.kind == "params"]
    assert len(params) == 1
    assert [(h.col, h.period_key) for h in params[0].axis.headers] == [(6, "c6")]
    assert [c.col for c in params[0].rows[0].cells if c.role == "value"] == [6]


def _conditional_dates(copy, error):
    source = "План" if copy == "direct" else "Источник"
    cells = [_cell(11, 2, "Шаг расчёта"), _cell(17, 2, "Год"), _cell(20, 2, "Продажи")]
    # The same dates and an unrelated error on another sheet cannot change
    # the classification of a valid calendar.
    cells.append(_cell(2, 4, "#DIV/0!", "=1/0", sheet="Архив"))
    for i, end in enumerate([date(2021, 3, 31), date(2021, 6, 30), date(2021, 9, 30)]):
        col = 5 + 2 * i
        cells += [
            _cell(11, col, 100 + i),
            _cell(17, col, date(2025 + i, 12, 31)),
            _cell(20, col, 200 + i),
            _cell(8, col, end, sheet="Архив"),
        ]
        formula = f"=IFERROR(DATE($D$2,{end.month},{end.day}),DATE(2021,{end.month},{end.day}))"
        serial = (end - date(1899, 12, 30)).days
        cells.append(dict(_cell(8, col, serial, formula, source), number_format="dd.mm.yyyy"))
        if copy != "direct":
            formula = f"='Источник'!{format_addr(col, 8)}"
            if copy in {"lookup", "lookup_twin"}:
                formula = f"=INDEX('Источник'!$E$8:$J$8,1,MATCH({i + 1},'Источник'!$E$7:$J$7,0))"
                # MATCH selects a literal twin in the same source range.
                # An identical date outside the array must not affect it.
                twin = copy == "lookup_twin"
                cells.append(_cell(7, col + int(twin), i + 1, sheet=source))
                other = col + 1 if twin else col + 10
                cells.append(
                    dict(_cell(8, other, f"{serial}.0", sheet=source), number_format="dd.mm.yyyy")
                )
            cells.append(dict(_cell(8, col, serial, formula), number_format="dd.mm.yyyy"))
    cells.append(_cell(2, 4, "#DIV/0!" if error else "2021", "=1/0" if error else "=2021", source))
    return cells


@pytest.mark.parametrize("copy", ["direct", "link", "lookup", "lookup_twin"])
@pytest.mark.parametrize("error", [True, False])
def test_conditional_dates_need_a_real_error_in_the_referenced_input(copy, error):
    cells = _conditional_dates(copy, error)
    sheet = next(s for s in detect_layout(cells).sheets if s.name == "План")
    rejected = error and copy != "lookup_twin"
    assert [a.header_row for a in sheet.axes] == ([17] if rejected else [8, 17])
    if rejected:
        assert [c.col for b in sheet.blocks for r in b.rows if r.row == 11 for c in r.cells] == [
            5,
            7,
            9,
        ]


@pytest.mark.parametrize("error", [True, False])
def test_split_parquet_date_evidence(tmp_path, monkeypatch, error):
    from tests.context.test_report_header_units import _JOB, _publish_copy_chain
    from tests.helpers.xlsx import CellSpec, SheetSpec, build_xlsx

    from finance_context.layout import stage
    from finance_context.layout.models import Layout
    from finance_context.store.paths import shared_book_dir

    sheets = {name: SheetSpec(name) for name in ("Ссылка", "Индекс", "Источник")}
    for mode, name in (("link", "Ссылка"), ("lookup", "Индекс")):
        for cell in _conditional_dates(mode, error):
            sheet = cell["sheet"]
            if sheet == "Архив" or (sheet == "Источник" and mode == "link"):
                continue
            value = cell["cached_value"]
            formula = (cell["formula_raw"] or "").removeprefix("=") or None
            kind = "e" if value.startswith("#") else None
            style = 1 if cell["number_format"] else None
            if cell["row"] == 17 and cell["col"] != 2:
                value = str((date.fromisoformat(value) - date(1899, 12, 30)).days)
                style = 1
            if cell["col"] == 2:
                kind = "inlineStr"
            sheets[name if sheet == "План" else sheet].cells.append(
                CellSpec(cell["addr"], value, formula=formula, type=kind, style=style)
            )
    source = build_xlsx(
        tmp_path / "calendar.xlsx", sheets=list(sheets.values()),
        cell_xfs=[0, 164], num_formats={164: "dd.mm.yyyy"},
    )
    batches = []
    write = stage._SheetSpill.write_batch

    def track(spill, batch):
        if any(c["sheet"] == "Источник" and c["row"] == 8 for c in batch.to_pylist()):
            batches.append(batch.num_rows)
        write(spill, batch)

    monkeypatch.setattr(stage._SheetSpill, "write_batch", track)
    results = []
    for stream in (False, True):
        root = tmp_path / str(stream)
        if stream:
            monkeypatch.setattr(stage, "_PARQUET_BATCH", 2)
        batches.clear()
        _publish_copy_chain(root, source, stream)
        if stream:
            assert len(batches) > 1 and max(batches) <= 2
        else:
            assert len(batches) == 1
        path = shared_book_dir(root, _JOB) / "layout/layout.json"
        layout = Layout.model_validate_json(path.read_bytes())
        results.append({
            s.name: [a.header_row for a in s.axes] for s in layout.sheets if s.name != "Источник"
        })
    rows = [17] if error else [8, 17]
    assert results[0] == results[1] == {"Ссылка": rows, "Индекс": rows}
