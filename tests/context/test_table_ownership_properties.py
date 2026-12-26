"""Property-style ownership tests use standalone publications as the oracle."""

from collections import Counter

import pytest
from tests.context.test_side_table_coverage import _observations, _publish
from tests.layout.test_detect_rows import _c

from finance_context.excel.a1 import index_to_col
from finance_context.graph.ownership import GraphCells


def _facts(parts):
    layout, ctx = _publish([c for part in parts for c in part])
    return Counter(
        (r.label, cell, p, v)
        for b in ctx.blocks
        for r in b.rows
        for cell, p, v in _observations(ctx, r)
    ), GraphCells(layout)


def _independent(start, width, inset, n, mutate):
    def c(offset, r, v, **kw):
        return _c("Model", index_to_col(start + offset) + str(r), v) | kw

    pnl = [
        c(0, 2, f"Расшифровка {n + 1}", merge_end_col=start + width - 1),
        c(inset, 4, "Наименование" if n == 0 else "Структура раздела " + str(n)),
        c(width - 2, 4, str(2019 + n * 3)),
        c(width - 1, 4, str(2020 + n * 3)),
    ]
    for r in (9, 10):
        pnl.extend(
            [
                c(inset, r, f"Расход {r}" if n != 1 else f"Платёж {r}"),
                c(width - 2, r, str(r * 5)),
                c(width - 1, r, str(r * 7 + mutate)),
            ]
        )
    return pnl


@pytest.mark.parametrize("count", [1, 2, 3])
@pytest.mark.parametrize("gap", [0, 2])
@pytest.mark.parametrize("shift", [0, 1, 2])
def test_independent_regions_equal_standalone_under_coordinate_and_value_transforms(
    count, gap, shift
):
    starts = [2 + n * (7 + gap) for n in range(count)]
    for mutation in (0, 67):
        parts = [
            _independent(start, 7, shift, n, mutation if n == count - 1 else 0)
            for n, start in enumerate(starts)
        ]
        joined, graph = _facts(parts)
        assert joined == sum((_facts([part])[0] for part in parts), Counter())
        for n, start in enumerate(starts):
            for r in (9, 10):
                key, p = graph.at("Model", r, start + 5)
                assert p == str(2019 + 3 * n) and key is not None
                assert graph.at("Model", r, start + 6) == (key, str(2020 + 3 * n))
                assert len({graph.at("Model", r, c + 5)[0] for c in starts}) == count


@pytest.mark.parametrize("memo", ["same", "different", "missing"])
@pytest.mark.parametrize("inset", [0, 1])
def test_shared_formula_bands_preserve_same_row_and_unit_despite_metadata(memo, inset):
    cells = []

    def put(col, row, value, **kwargs):
        cells.append(_c("Model", index_to_col(col) + str(row), value, **kwargs))

    put(2, 1, "Расчёт затрат")
    cells[-1]["merge_end_col"] = 16
    put(2, 2, "Первый сценарий")
    cells[-1]["merge_end_col"] = 7
    put(9, 2, "Другой сценарий")
    cells[-1]["merge_end_col"] = 16
    for col, cap in (
        (2, "Наименование"),
        (3, "Unit"),
        (6, "2024"),
        (7, "2025"),
        (9 + inset, "Контрагент"),
        (12, "Деноминация договора"),
        (15, "2028"),
        (16, "2029"),
    ):
        put(col, 4, cap)
    for idx, r in enumerate((9, 10)):
        put(2, r, ("Аренда", "Транспорт")[idx])
        put(3, r, "тыс. руб.")
        put(6, r, str(11 + idx))
        put(7, r, str(15 + idx))
        if memo != "missing":
            put(9 + inset, r, "АО Один" if idx == 0 or memo == "same" else "АО Другой")
            put(12, r, "RUB")
        put(15, r, str(30 + 2 * idx), formula=f"=G{r}*2")
        put(16, r, str(31 + 2 * idx), formula=f"=O{r}+1")
    layout, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    graph = GraphCells(layout)
    for i, (n, r) in enumerate((("Аренда", 9), ("Транспорт", 10))):
        row = rows[n]
        assert set(_observations(ctx, row)) == {
            (f"F{r}", "2024", str(11 + i)),
            (f"G{r}", "2025", str(15 + i)),
            (f"O{r}", "2028", str(30 + 2 * i)),
            (f"P{r}", "2029", str(31 + 2 * i)),
        }
        assert graph.at("Model", r, 7) == (row.row_key, "2025")
        assert graph.at("Model", r, 15) == (row.row_key, "2028")
    assert not {"АО Один", "АО Другой"} & rows.keys()


@pytest.mark.parametrize("right_caption,shift_ref", [("Item", False), ("Линии займа", True)])
def test_dependency_between_actual_tables_does_not_make_one_owner(right_caption, shift_ref):
    cells = []

    def put(c, r, v, **kw):
        cells.append(_c("Model", index_to_col(c) + str(r), v, **kw))

    put(1, 1, "Общий реестр")
    cells[-1]["merge_end_col"] = 13
    for start, cap in [(1, "Наименование"), (8, right_caption)]:
        put(start, 2, "Раздел " + str(start))
        cells[-1]["merge_end_col"] = start + 5
        put(start, 4, cap)
        put(start + 4, 4, str(2020 + start))
        put(start + 5, 4, str(2021 + start))
        for r in (9, 10):
            put(start, r, ("Поступления " if start == 1 else "Финансирование ") + str(r))
            if start == 1:
                put(5, r, str(r))
                put(6, r, str(r + 1))
            else:
                rr = 19 - r if shift_ref else r
                put(12, r, str(2 * (rr + 1)), formula=f"=F{rr}*2")
                put(13, r, str(2 * (rr + 1) + 1), formula=f"=L{r}+1")
    layout, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    graph = GraphCells(layout)
    for r in (9, 10):
        a, b = rows[f"Поступления {r}"], rows[f"Финансирование {r}"]
        assert (
            a.row_key != b.row_key and len(_observations(ctx, a)) == len(_observations(ctx, b)) == 2
        )
        assert graph.at("Model", r, 6) == (a.row_key, "2022")
        assert graph.at("Model", r, 12) == (b.row_key, "2028")


@pytest.mark.parametrize("declaration", ["column", "title", "numeric_format"])
def test_right_measure_is_not_renamed_for_referencing_foreign_units(declaration):
    cells = []

    def put(c, r, v, **kw):
        cells.append(_c("Model", index_to_col(c) + str(r), v, **kw))

    put(2, 1, "Аналитический обзор")
    cells[-1]["merge_end_col"] = 16
    put(2, 2, "Договоры портфеля")
    cells[-1]["merge_end_col"] = 7
    put(9, 2, "Оценка резервов, тыс. руб." if declaration == "title" else "Оценка резервов")
    cells[-1]["merge_end_col"] = 16
    for c, v in [
        (2, "Наименование"),
        (3, "Unit"),
        (6, "2023"),
        (7, "2024"),
        (9, "Разрез начисления"),
        (15, "2027"),
        (16, "2028"),
    ]:
        put(c, 4, v)
    if declaration == "column":
        put(12, 4, "Ед. изм.")
    for r in (9, 10):
        put(2, r, f"Договор {r}")
        put(3, r, "USD")
        put(6, r, "85")
        put(7, r, "100")
        put(9, r, f"Резерв под обязательство {r}")
        if declaration == "column":
            put(12, r, "тыс. руб.")
        fmt = '0.00 "RUB"' if declaration == "numeric_format" else None
        put(15, r, "9", formula=f"=G{r}*90/1000", number_format=fmt)
        put(16, r, "10", formula=f"=O{r}+1", number_format=fmt)
    layout, ctx = _publish(cells)
    rows = {x.label: x for b in ctx.blocks for x in b.rows}
    graph = GraphCells(layout)
    for r in (9, 10):
        first = rows[f"Договор {r}"]
        second = rows[f"Резерв под обязательство {r}"]
        assert first.row_key != second.row_key
        assert graph.at("Model", r, 7) == (first.row_key, "2024")
        assert graph.at("Model", r, 15) == (second.row_key, "2027")
        assert len(_observations(ctx, first)) == len(_observations(ctx, second)) == 2


@pytest.mark.parametrize("other_calendar", [False, True])
def test_repeated_calendar_not_split_by_changed_section_stub(other_calendar):
    from collections import defaultdict

    from finance_context.layout.regions import report_regions

    cells = []
    for start, stub, yr in ((4, "B", 2020), (13, "D", 2030 if other_calendar else 2020)):
        for col, value in [
            (stub, "Структура раздела"),
            ("E", "Unit"),
            ("G", str(yr)),
            ("H", str(yr + 1)),
        ]:
            cells.append(_c("Model", f"{col}{start}", value))
        for r in (start + 1, start + 2):
            for col, value in (
                (stub, f"Расход {r}"),
                ("E", "USD"),
                ("G", str(r)),
                ("H", str(r * 2)),
            ):
                cells.append(_c("Model", f"{col}{r}", value))
    by = defaultdict(list)
    for c in cells:
        by[c["row"]].append(c)
    views = report_regions(by, False)
    assert len(views) == (2 if other_calendar else 1)


@pytest.mark.parametrize("mode", ["Единожды", "One-off"])
def test_one_time_scalar_is_not_a_past_quarter_or_blank_future(mode):
    data = [
        ("B4", "Статья"),
        ("E4", "2020Q4"),
        ("F4", "2021Q1"),
        ("G4", "2021Q2"),
        ("H4", "2021Q3"),
        ("B6", "Историческая выручка"),
        ("E6", "18"),
        ("F6", "20"),
        ("G6", "21"),
        ("H6", "24"),
        ("B12", "План затрат"),
        ("E12", mode),
        ("G12", "2027Q1"),
        ("H12", "2027Q2"),
        ("I12", "2027Q3"),
        ("J12", "2027Q4"),
        ("B14", "Ставка сбора, %"),
        ("E14", "0.2"),
        ("B15", "Плановые продажи"),
        ("G15", "47"),
        ("H15", "61"),
        ("B20", "Следующая таблица"),
        ("E20", "2028Q1"),
        ("F20", "2028Q2"),
        ("G20", "2028Q3"),
        ("B22", "Сумма сбора"),
        ("E22", "53"),
        ("F22", "67"),
    ]
    cells = [_c("Model", a, v) for a, v in data]
    layout, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    owner = GraphCells(layout)
    from finance_context.context.observations import build_observations

    scalar = build_observations(ctx, [], row_keys=[rows["Ставка сбора, %"].row_key])
    assert not scalar.truncated
    assert [(v.source.cell, v.period_id, v.value) for v in scalar.observations] == [
        ("E14", "value", "0.2")
    ]
    assert owner.at("Model", 14, 5) == (rows["Ставка сбора, %"].row_key, "value")
    assert ("G15", "2027Q1", "47") in _observations(ctx, rows["Плановые продажи"])
    assert ("E22", "2028Q1", "53") in _observations(ctx, rows["Сумма сбора"])


def test_currency_reference_left_of_active_ruler_is_not_a_historical_amount():
    from finance_context.context.observations import build_observations

    data = [
        ("B4", "Статья"),
        ("E4", "2020Q4"),
        ("F4", "2021Q1"),
        ("G4", "2021Q2"),
        ("H4", "2021Q3"),
        ("B6", "Историческая выручка"),
        ("E6", "18"),
        ("F6", "20"),
        ("G6", "21"),
        ("H6", "24"),
        ("B12", "План затрат"),
        ("E12", "Ежеквартально"),
        ("G12", "2027Q1"),
        ("H12", "2027Q2"),
        ("I12", "2027Q3"),
        ("J12", "2027Q4"),
        ("B13", "Заём"),
        ("F13", "USD"),
        ("G13", "17"),
        ("H13", "21"),
        ("B14", "Другой заём"),
    ]
    cells = [_c("Model", a, v) for a, v in data] + [_c("Model", "F14", "USD", formula="=F13")]
    _, ctx = _publish(cells)
    row = next(r for b in ctx.blocks for r in b.rows if r.label == "Другой заём")
    obs = build_observations(ctx, [], row_keys=[row.row_key])
    assert all(
        v.value is None and v.source.cell != "F14" and v.period_id.startswith("2027")
        for v in obs.observations
    )


@pytest.mark.parametrize("unit_col", ["C", "F"])
def test_scalar_preserves_row_unit_on_either_side_of_value(unit_col):
    from finance_context.context.observations import build_observations

    cells = [
        _c("Model", a, v)
        for a, v in [
            ("B4", "План"),
            ("E4", "Разово"),
            (unit_col + "4", "Ед. изм."),
            ("G4", "2027Q1"),
            ("H4", "2027Q2"),
            ("B6", "Подключение сети"),
            ("E6", "120"),
            (unit_col + "6", "тыс. руб."),
            ("B7", "Продажи"),
            ("G7", "17"),
            ("H7", "23"),
            (unit_col + "7", "тыс. руб."),
            ("B8", "Лицензия"),
            ("E8", "40"),
            (unit_col + "8", "USD"),
            ("M4", "Наименование"),
            ("N4", "Ед. изм."),
            ("P4", "2030"),
            ("Q4", "2031"),
            ("M6", "Топливо"),
            ("N6", "EUR"),
            ("P6", "30"),
            ("Q6", "40"),
        ]
    ]
    _, ctx = _publish(cells)
    rows = {r.label: r for b in ctx.blocks for r in b.rows}
    for label, cell, amount, currency, scale, factor in [
        ("Подключение сети", "E6", "120", "RUB", "k", 1000),
        ("Лицензия", "E8", "40", "USD", "unit", 1),
    ]:
        result = build_observations(ctx, [], row_keys=[rows[label].row_key])
        (o,) = result.observations
        assert (
            o.source.cell,
            o.period_id,
            o.value,
            o.unit.kind,
            o.unit.currency,
            o.unit.scale,
            o.scale_factor,
        ) == (cell, "value", amount, "money", currency, scale, factor)


@pytest.mark.parametrize("caption,both", [("Категория", False), ("Ед. изм.", True)])
def test_scalar_does_not_treat_currency_like_metadata_as_its_unit(caption, both):
    from finance_context.context.observations import build_observations

    cells = [
        _c("Model", a, v)
        for a, v in [
            ("B4", "План"),
            ("E4", "Разово"),
            ("C4", caption),
            ("F4", "Unit"),
            ("G4", "2027Q1"),
            ("H4", "2027Q2"),
            ("B6", "Подключение сети"),
            ("E6", "120"),
            ("C6", "USD"),
            ("F6", "тыс. руб."),
            ("B7", "Продажи"),
            ("G7", "17"),
            ("H7", "23"),
            ("C7", "USD"),
            ("F7", "тыс. руб."),
        ]
    ]
    _, ctx = _publish(cells)
    row = next(r for b in ctx.blocks for r in b.rows if r.label == "Подключение сети")
    (o,) = build_observations(ctx, [], row_keys=[row.row_key]).observations
    assert o.source.cell == "E6" and o.value == "120" and o.period_id == "value"
    if both:
        assert o.unit.currency is None and o.normalized_value is None
    else:
        assert (o.unit.currency, o.scale_factor, o.normalized_value) == ("RUB", 1000, "120000")
