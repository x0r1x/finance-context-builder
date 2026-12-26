"""Calendar evidence in titles, inline notes and repeated annual headers."""

import pytest

from finance_context.excel.a1 import format_addr
from finance_context.layout.detect import detect_layout


def _facts(*, title=None, caption=None, inline=False, ruler=None, en=False, number_format=None):
    cells = []
    name, unit = (5, 4) if en else (3, 4)
    period = 11 if en else 8

    def add(col, row, value, *, formula=None, end=None):
        cells.append(
            dict(
                sheet="Cash flows" if en else "Обороты",
                col=col,
                row=row,
                addr=format_addr(col, row),
                cached_value=value,
                formula_raw=formula,
                merge_end_col=end,
                hidden=False,
                number_format=None,
            )
        )

    if title:
        add(2, 2, title, end=period + 1)
    add(period, 5, "Fiscal year" if en else "Отчётный год")
    add(name, 6, "Item" if en else "Статья")
    add(unit, 6, "Unit" if en else "Ед. изм.")
    add(period, 6, "2031")
    for row, label, amount in ((8, "Sales", "2500"), (11, "Rent", "407"), (12, "Fuel", "88")):
        add(name, row, label)
        add(unit, row, "USD" if en else "тыс. руб.")
        add(period, row, amount)
    if caption:
        if inline:
            add(period, 9, caption)
        else:
            add(2, 9, caption, end=period - 1 if en else period + 1)
    if ruler:
        label, formula, measure = ruler
        add(name, 10, label)
        if measure:
            add(unit, 10, measure)
        add(period, 10, "2032", formula=formula)
        cells[-1]["number_format"] = number_format

    sheet = detect_layout(cells).sheets[0]
    return {
        row.row
        for block in sheet.blocks
        if block.kind == "timeline"
        for row in block.rows
        if row.kind == "fact"
    }


@pytest.mark.parametrize(
    "title,annual",
    [
        ("Выручка (01-04 — 30-09) за 2031 год", False),
        ("Receipts 04-01 – 09-30 for 2031", False),
        ("Sales 04-01 through 09-30 for 2031", False),
        ("Загрузка цехов 10-14 за 2031 год", True),
        ("Expenses of units 04-06 for 2031", True),
    ],
)
def test_date_interval_without_a_leading_preposition(title, annual):
    assert _facts(title=title, en=title.isascii()) == ({8, 11, 12} if annual else set())


@pytest.mark.parametrize(
    "caption,inline,continues",
    [
        ("Примечания к консолидированной отчётности за 2032 год", False, False),
        ("Примечания к отчётности за 2032 год, млн руб.", False, False),
        ("Примечания к расчёту за II полугодие 2032 года", False, False),
        ("Справочно: Прогноз на 2032 год", False, False),
        ("Справочно: Свод затрат за 2032 год.", False, False),
        ("Справочно: Свод затрат за IV квартал 2032 года, тыс. руб.", False, False),
        ("Справочно: год открытия 2020", False, True),
        ("Справочно: цены на уровне 2030 года", False, True),
        ("Notes to the statements for fiscal year 2032", False, False),
        ("Notes to the accounts for 2032 (IFRS)", False, False),
        ("Notes to the accounts for the year ended June 30, 2032", False, False),
        ("1) Notes to the accounts for 2032 (USD)", False, False),
        ("Примечание: стоимость в ценах 2030 года", False, True),
        ("2) Примечание: стоимость в ценах 2030 года", True, True),
        ("1) В расчёте учтено изменение с июня 2030 года", True, True),
        ("30.06.2032", True, False),
        ("[3] Note: includes charges for 2030", True, True),
    ],
)
def test_heading_and_note_can_start_with_the_same_word(caption, inline, continues):
    rows = _facts(caption=caption, inline=inline, en=caption.isascii())
    assert rows == ({8, 11, 12} if continues else {8})


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize(
    "caption",
    [
        "Примечание: включена корректировка за 2030 год",
        "1) Примечание: учтены расходы за IV квартал 2030 года",
        "Примечание 2. Учтены затраты за 2030 год",
        "Note: includes expenses for 2030",
        "(2) Notes: excludes fees for the year ended June 30, 2030",
    ],
)
def test_note_position_does_not_change_its_role(caption, inline):
    assert _facts(caption=caption, inline=inline, en=caption.isascii()) == {8, 11, 12}


@pytest.mark.parametrize(
    "label,formula,measure,heading",
    [
        ("Вид платежа", "2032", None, True),
        ("Тип операции", None, None, True),
        ("Service category", "2032", None, True),
        ("Номенклатура", "SUM($H$6:H6)+1", None, True),
        ("Contracts", "MAX('Cash flows'!K6:K6)+1", None, True),
        ("Вид платежа", "2032", "тыс. руб.", False),
        ("Расходы", "2032", None, False),
        ("Maintenance", "SUM(K8:K8)-468", None, False),
        ("Repairs", "SUM(K6:K8)-2499", None, False),
    ],
)
def test_calendar_target_and_literal_need_support(label, formula, measure, heading):
    rows = _facts(ruler=(label, formula, measure), en=label.isascii())
    assert rows == ({8} if heading else {8, 10, 11, 12})


def test_currency_format_is_evidence_against_a_literal_year():
    rows = _facts(ruler=("Группа кредитов", "2032", None), number_format='#,##0 "RUB"')
    assert rows == {8, 10, 11, 12}
