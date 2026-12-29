"""Small, deterministic XLSX and its source of truth. No builder imports."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import xlsxwriter
from tests.context.cell_expression import formula_template as formula_template
from tests.context.cell_expression import parse, references
from xlsxwriter.utility import xl_cell_to_rowcol, xl_col_to_name


def workbook() -> bytes:
    data = BytesIO()
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        percent = book.add_format({"num_format": "0.0%"})
        plan = book.add_worksheet("План")
        plan.write_row("A2", ["Показатель", "Ед. изм.", 2025, 2026, 2027])
        plan.write_row("A3", ["Объём прокладки кабеля", "тыс. м", 12, 12, 12])
        plan.write_row("A4", ["Невыполненные заявки", "т", 12, 12, 12])
        plan.write_row("A5", ["Заявки на отгрузку", "шт.", 12, 12, 12])
        plan.write_row("A6", ["Курс на дату оплаты", "руб./USD", 84, 84, 84])
        plan.write_row("A7", ["Доля предоплаты", "%"])
        plan.write_row("C7", [0.25, 0.25, 0.25], percent)
        plan.write_row("A8", ["Обратная котировка", "USD/руб.", 84, 84, 84])
        plan.write_row("A9", ["Остаток по договору", None, 12, 12, 12])

        # Same label, different local years in column E. Unit moves B -> D.
        plan.write_row("A14", ["Показатель", None, None, "Ед. изм.", 2031, 2032, 2033])
        plan.write_row("A15", ["Объём прокладки кабеля", None, None, "м", 12, 12, 12])
        plan.write_row("A16", ["Невыполненные заявки", None, None, "т", 12, 12, 12])
        plan.write_row("A17", ["Длина трассы", None, None, "тыс. м", 12, 12, 12])
        plan.write_row("A18", ["Курс на дату оплаты", None, None, "руб./USD", 84, 84, 84])

        depot = book.add_worksheet("Depot")
        depot.write_row("A2", ["Metric", "Unit", 2028, 2029, 2030])
        depot.write_row("A3", ["Cold storage consumption", "MWh", 12, 12, 12])
        depot.write_row("A4", ["Pallet handling fee", "EUR per pallet", 12, 12, 12])
        depot.write_row("A5", ["Returned pallets", "pieces"])
        for col, cache in zip("CDE", [12, 0, ""], strict=True):
            depot.write_formula(f"{col}5", "=6+6", None, cache)
    return data.getvalue()


@dataclass(frozen=True)
class Cell:
    type: str
    value: str | None
    formula: str | None = None
    number_format: str | None = None


def read_cells(data: bytes) -> dict[tuple[str, str], Cell]:
    """Read the OOXML subset written above. Keep cache text, even for stale formulae."""
    cells = {}
    with ZipFile(BytesIO(data)) as archive:
        def xml(part):
            return ET.fromstring(archive.read("xl/" + part))

        targets = {r.get("Id"): r.attrib["Target"] for r in xml("_rels/workbook.xml.rels")}
        strings = [
            "".join(t.text or "" for t in item.iterfind(".//{*}t"))
            for item in xml("sharedStrings.xml")
        ]
        styles = xml("styles.xml")
        formats = {"0": None}
        for fmt in styles.findall("{*}numFmts/{*}numFmt"):
            formats[fmt.attrib["numFmtId"]] = fmt.attrib["formatCode"]
        xfs = [formats[xf.attrib["numFmtId"]] for xf in styles.findall("{*}cellXfs/{*}xf")]
        for sheet in xml("workbook.xml").findall("{*}sheets/{*}sheet"):
            rel = next(v for k, v in sheet.items() if k.endswith("}id"))
            for c in xml(targets[rel]).iterfind(".//{*}c"):
                key = sheet.attrib["name"], c.attrib["r"]
                assert key not in cells, key
                kind = c.get("t", "n")
                value = c.findtext("{*}v") or None
                if kind == "s":
                    value = strings[int(value)]
                cells[key] = Cell(kind, value, c.findtext("{*}f"), xfs[int(c.get("s", "0"))])
    return cells


@dataclass(frozen=True)
class Measure:
    caption: str | None
    meaning: str | None
    # No public kind is prescribed for free-standing physical captions.
    kind: str | None = None
    currency: str | None = None
    per: str | None = None
    # A currency alone supplies no evidence of the stored denomination.
    scale: str | None = None

    @property
    def factor(self):
        return {None: None, "unit": 1, "m": 1_000_000, "bn": 1_000_000_000}[self.scale]

    def normalize(self, value):
        if value is None:
            return None
        number = Decimal(value)
        if number.is_zero():
            return "0"
        with localcontext() as ctx:
            ctx.prec = len(number.as_tuple().digits) + len(str(self.factor or 1))
            text = format(number * (self.factor or 1), "f")
        return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class Axis:
    """Physical table coordinates, independent of row, block and timeline identifiers."""

    sheet: str
    header: int
    label_col: str
    unit_col: str
    columns: tuple[str, ...]
    grain: str | None = "year"
    # Only the physical cell may be optional. A present caption must always propagate.
    require_unit_header: bool = True


def column(name: str) -> int:
    return xl_cell_to_rowcol(name + "1")[1] + 1


def address(col: int, row: int) -> str:
    assert col > 0 and row > 0
    return f"{xl_col_to_name(col - 1)}{row}"


PLAN = Axis("План", 2, "A", "B", ("C", "D", "E"))
LATER = Axis("План", 14, "A", "D", ("E", "F", "G"))
DEPOT = Axis("Depot", 2, "A", "B", ("C", "D", "E"))

# Manual annotations by local table and physical row. Never infer from another row,
# a matching number, the builder's hints, or the appearance of a number format.
ROWS = {
    (PLAN, 3): Measure("тыс. м", "thousand metres"),
    (PLAN, 4): Measure("т", "tonnes"),
    (PLAN, 5): Measure("шт.", "pieces"),
    (PLAN, 6): Measure("руб./USD", "RUB per USD", "ratio"),
    (PLAN, 7): Measure("%", "share", "rate"),
    (PLAN, 8): Measure("USD/руб.", "USD per RUB", "ratio"),
    (PLAN, 9): Measure(None, None),
    (LATER, 15): Measure("м", "metres"),
    (LATER, 16): Measure("т", "tonnes"),
    (LATER, 17): Measure("тыс. м", "thousand metres"),
    (LATER, 18): Measure("руб./USD", "RUB per USD", "ratio"),
    (DEPOT, 3): Measure("MWh", "megawatt hours", "count"),
    (DEPOT, 4): Measure("EUR per pallet", "handling price", "price", "EUR", "pallet", scale="unit"),
    (DEPOT, 5): Measure("pieces", "pieces"),
}


def adjacent_workbook(wide: bool) -> bytes:
    """Two calendars on one header row. The English variant exceeds the HTTP cap."""
    data = BytesIO()
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        if wide:
            sheet = book.add_worksheet("Warehouse")
            for start, year in (("D", 2032), ("Y", 2022)):
                sheet.write_row(f"{start}7", ["Metric", "Unit", year, year + 1, year + 2])
                for i, zone in enumerate(("North", "South", "Central")):
                    row = 8 + 3 * i
                    sheet.write_row(f"{start}{row}", [f"{zone} power use", "MWh", 7, 7, 7])
                    sheet.write_row(f"{start}{row+1}", [f"{zone} fee", "USD per crate", 7, 7, 7])
                    sheet.write_row(f"{start}{row+2}", [f"{zone} return share", "%", .2, .2, .2])
        else:
            sheet = book.add_worksheet("Склад")
            for start, year in (("A", 2024), ("H", 2034)):
                sheet.write_row(f"{start}2", ["Показатель", "Ед. изм.", year, year + 1, year + 2])
                sheet.write_row(f"{start}3", ["Потребление", "MWh", 12, 12, 12])
                sheet.write_row(f"{start}4", ["Цена обработки", "EUR per pallet", 12, 12, 12])
                sheet.write_row(f"{start}5", ["Доля брака", "%", 12, 12, 12])
    return data.getvalue()


# Zero-based starting column, year count, row count and first year per table.
PORT_TABLES = {
    "headers": [(4, 3, 3, 2027), (24, 3, 3, 2032)],
    "million": [(4, 3, 3, 2027), (24, 3, 3, 2032)],
    "shared": [(4, 3, 3, 2027), (24, 3, 3, 2027)],
    "six": [(4, 4, 6, 2027)],
    "large": [(4, 4, 14, 2027)],
    "mixed": [(4, 5, 5, 2027), (24, 4, 7, 2028)],
    "numbers": [(4, 5, 5, 2027)],
    "long": [(24, 49, 3, 2027)],
}


def port_sample(name):
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        sheet = book.add_worksheet("Порт")
        for start, width, count, year in PORT_TABLES[name]:
            label, unit, *cols = [xl_col_to_name(i) for i in range(start, start + width + 2)]
            axis = Axis("Порт", 6, label, unit, tuple(cols))
            sheet.write_row(5, start, ["Показатель", "Ед. изм.", *range(year, year + width)])
            for row in range(7, 7 + count):
                measure = Measure("MWh", "energy", "count")
                values = [17] * width
                if name in ("million", "numbers") and row == 8:
                    if unit == "F":
                        measure = Measure("млн руб.", "million roubles", "money", "RUB", scale="m")
                    else:
                        measure = Measure("USD m", "million dollars", "money", "USD", scale="m")
                    values = [17, -2.125, 0, 0.000001, 1.003][:width]
                if name == "numbers" and row == 9:
                    measure = Measure(None, None)
                    values = [0.000001, 0, -1.25, 0.375, 12]
                if name == "numbers" and row == 10:
                    measure = Measure("ящ./смену", "unspecified kind")
                if name == "mixed" and row == 9:
                    values[1] = None
                rows[axis, row] = measure
                values = [f"Выгрузка партии {row}", measure.caption, *values]
                sheet.write_row(row - 1, start, values)
    return data.getvalue(), rows


def transit_sample():
    """Seven nonuniform years. The entire money row is outside the first 48 points."""
    axis = Axis(
        "Transit", 11, "AB", "AC", ("AD", "AE", "AF", "AG", "AH", "AI", "AJ"),
        grain=None,
    )
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        sheet = book.add_worksheet("Transit")
        sheet.write_row("AB11", ["Metric", "Unit", 2022, 2023, 2024, 2026, 2028, 2030, 2034])
        for row in range(12, 19):
            sheet.write_row(f"AB{row}", [f"Terminal power {row}", "MWh", *([17] * 7)])
            rows[axis, row] = Measure("MWh", "energy", "count")
        sheet.write_row(
            "AB19", ["Cargo charges", "USD m", -0.000001, 0, 0.125, 17, 2.001, None, 17],
        )
        rows[axis, 19] = Measure("USD m", "million dollars", "money", "USD", scale="m")
    return data.getvalue(), rows


def flights(regular):
    """Equal labels on two sheets. An irregular sequence has no common cadence."""
    data = BytesIO()
    rows = {}
    years = list(range(2033, 2039)) if regular else [2021, 2022, 2023, 2025, 2027, 2030]
    grain = "year" if regular else None
    tables = (
        (Axis("Рейс", 3, "AD", "AE", ("AF", "AG", "AH", "AI", "AJ", "AK"), grain),
         "Показатель", "Ед. изм.", "Энергия", 4),
        (Axis("Freight", 3, "AJ", "AK", ("AL", "AM", "AN", "AO", "AP", "AQ"), grain),
         "Metric", "Unit", "Energy", 5),
    )
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        for axis, label, unit, metric, count in tables:
            sheet = book.add_worksheet(axis.sheet)
            sheet.write_row(f"{axis.label_col}3", [label, unit, *years])
            for row in range(4, 4 + count):
                sheet.write_row(f"{axis.label_col}{row}", [f"{metric} {row}", "MWh", *([17] * 6)])
                rows[axis, row] = Measure("MWh", "energy", "count")
    return data.getvalue(), rows


def unit_headings(name):
    # Here each caption is mandatory, irrespective of recognition or spelling.
    variants = {
        "header": [("База", "Ед. Изм.")],
        "pipe": [("База|West", "Ед. Изм.")],
        "case": [("Север", "ЕД. ИЗМ."), ("Юг", "ед. изм."), ("Dock", "Unit of measure")],
        "short": [("Gate", "Unit"), ("Pier", "Units"), ("Port", "UNIT")],
    }
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        for title, caption in variants[name]:
            axis = Axis(title, 3, "Y", "Z", ("AA", "AB", "AC"))
            sheet = book.add_worksheet(title)
            label, metric = ("Metric", "Energy") if title.isascii() else ("Показатель", "Энергия")
            sheet.write_row("Y3", [label, caption, 2024, 2025, 2026])
            for row in range(4, 7):
                sheet.write_row(f"Y{row}", [f"{metric} {row}", "MWh", 17, 17, 17])
                rows[axis, row] = Measure("MWh", "energy", "count")
    return data.getvalue(), rows


def cash_sample(precision):
    """Each denomination occurs in the first 24 points and again after point 48."""
    data = BytesIO()
    rows = {}
    axis = Axis("Cash", 3, "Y", "Z", ("AA", "AB", "AC", "AD", "AE", "AF"))
    measures = (
        Measure("млн. руб.", "million roubles", "money", "RUB", scale="m"),
        Measure("USDm", "million dollars", "money", "USD", scale="m"),
        Measure("млрд руб.", "billion roubles", "money", "RUB", scale="bn"),
        Measure("USD bn", "billion dollars", "money", "USD", scale="bn"),
    )
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        sheet = book.add_worksheet("Cash")
        sheet.write_row("Y3", ["Показатель", "Ед. изм.", *range(2021, 2027)])
        for row, measure in enumerate(measures * 3, start=4):
            values = [17, -0.125, -1e-6, 0, 1e-6, 1e-5]
            if precision:
                measure = Measure("USD m", "million dollars", "money", "USD", scale="m")
                values = [1e-17, 0.000000123456789123, 0.123456789012345, 17, 0, -1e-17]
            sheet.write_row(f"Y{row}", [f"Отгрузка {row}", measure.caption, *values])
            rows[axis, row] = measure
    return data.getvalue(), rows


def label_sample(absent):
    """The first column may contain the literal table heading as a data value."""
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        title = "Ship" if absent else "Рейс|East"
        sheet = book.add_worksheet(title)
        axis = Axis(
            title, 13, "Z", "AA", ("AB", "AC", "AD", "AE", "AF"), require_unit_header=not absent,
        )
        unit = None if absent else "Unit of measure"
        sheet.write_row("Z13", ["Metric", unit, 2029, 2030, 2031, 2032, 2033])
        labels = ("Energy use", "Balance", "Supply") if absent else (
            "Label A", "Label", "Груз | Запад",
        )
        for row, label in enumerate(labels, 14):
            rows[axis, row] = Measure("MWh", "energy", "count")
            sheet.write_row(f"Z{row}", [label, "MWh", 17, 0, 18, 19, 20])
    return data.getvalue(), rows


def schedules():
    """Two equal calendars in different columns and a third with a partial overlap."""
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        for title, start, header, first in (
            ("East|Dock", 3, 5, 2027), ("Смена", 27, 8, 2027), ("West", 9, 4, 2034),
        ):
            sheet = book.add_worksheet(title)
            label, unit, *cols = [xl_col_to_name(start + i) for i in range(51)]
            axis = Axis(title, header, label, unit, tuple(cols))
            years = range(first, first + len(cols))
            headings = ("Metric", "Unit of measure") if title.isascii() else ("Статья", "Ед. изм.")
            sheet.write_row(header - 1, start, [*headings, *years])
            labels = ("Label", "Revenue | A", "Label A") if title.isascii() else (
                "Расход энергии", "Выручка | юг", "Метка",
            )
            for offset, text in enumerate(labels, 1):
                n = header + offset
                m = Measure("MWh", "energy", "count")
                if offset == 2:
                    m = Measure("EUR bn", "billion euros", "money", "EUR", scale="bn")
                rows[axis, n] = m
                sheet.write_row(n - 1, start, [text, m.caption])
                for col in cols:
                    if offset == 3:
                        sheet.write_formula(f"{col}{n}", "=8+9", None, 17)
                    else:
                        sheet.write(f"{col}{n}", -0.125 if offset == 2 else 17)
    return data.getvalue(), rows


def fuel_sample(slashes):
    """A literal pipe after zero or more backslashes, or mixed expressions with equal caches."""
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        title = "Топливо" if slashes else "Fleet"
        sheet = book.add_worksheet(title)
        axis = Axis(title, 5, "Y", "Z", tuple(xl_col_to_name(c) for c in range(26, 34)))
        sheet.write_row("Y5", ["Metric", "Unit of measure", *range(2031, 2039)])
        for n in range(6, 12):
            label = "Fuel" + "\\" * (n - 6) + "|East" if slashes else f"Energy {n}"
            sheet.write_row(f"Y{n}", [label, "MWh"])
            rows[axis, n] = Measure("MWh", "energy", "count")
            values = [17] * 8
            if not slashes and n in (6, 7):
                values = [("8+9", 17), ("12+5", 17), ("16+1", 17), ("31-14", 17)]
                values += [("12+5", ""), 0, None, 17] if n == 6 else [None, 17, 0, ("1+1", "")]
            for col, value in zip(axis.columns, values, strict=True):
                if isinstance(value, tuple):
                    sheet.write_formula(f"{col}{n}", "=" + value[0], None, value[1])
                else:
                    sheet.write(f"{col}{n}", value)
    return data.getvalue(), rows


def formula_sample():
    """Copied references, mixed anchoring and more exceptions than the row summary holds."""
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2024, 1, 1)})
        sheet = book.add_worksheet("Склад")
        cols = tuple(xl_col_to_name(c) for c in range(5, 17))
        axis = Axis("Склад", 10, "D", "E", cols)
        sheet.write_row("D10", ["Статья", "Ед. изм.", *range(2028, 2040)])
        for n, label in enumerate((
            "Остаток | север", "Приход", "Отгрузка", "Потери", "Остаток | юг",
        ), 11):
            rows[axis, n] = Measure("MWh", "energy", "count")
            sheet.write_row(f"D{n}", [label, "MWh"])
        for i, col in enumerate(cols):
            sheet.write(f"{col}11", 17)
            sheet.write_formula(f"{col}12", f"={col}11+1", None, 18)
            sheet.write_formula(f"{col}13", f"={col}$11+$F11", None, 34)
            sheet.write_formula(f"{col}14", "=$F$11-17", None, 0)
            sheet.write_formula(f"{col}15", f"={i}+{17-i}", None, 17)
    return data.getvalue(), rows


def scientific_sample(grouped=False):
    """The same cache with different numeral spellings and real references to column E."""
    data = BytesIO()
    rows = {}
    rates = Axis("Rates", 13, "M", "N", tuple("OPQRSTUV"))
    sales = Axis("Выручка", 2, "C", "D", tuple("EFGHIJKL"))
    expressions = {
        (rates, 14): (
            "1E3-993", "1e+03 - 993", "0.1E4-993", "1.25E+2-118",
            "2.5e-1+6.75", "-7.5E1+82", "+70e-1", ".7E1",
        ),
        (sales, 6): (
            "E3+1E3-1000", "1E-3+E3-0.001", "$E3+2e+02-200", "E$3+0.70e1-7",
            "7.000E00", "0.7E+01", "$E$3+1E3-1000", "7e-07+6.9999993",
        ),
    }
    if grouped:
        expressions[rates, 14] = ("(1E3) - 993", *expressions[rates, 14][1:])
        expressions[sales, 6] = ("(E3)+(2.5e2)-250", *expressions[sales, 6][1:])
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2025, 1, 1)})
        for axis, headers, label, measure, first, count in (
            (rates, ("Metric", "Unit of measure"), "Energy", Measure("MWh", "energy", "count"),
             2025, 3),
            (sales, ("Показатель", "Ед. изм."), "Выплаты | отдел",
             Measure("EUR bn", "billion euros", "money", "EUR", scale="bn"), 2032, 4),
        ):
            sheet = book.add_worksheet(axis.sheet)
            years = range(first, first + len(axis.columns))
            sheet.write_row(f"{axis.label_col}{axis.header}", [*headers, *years])
            for n in range(axis.header + 1, axis.header + count + 1):
                rows[axis, n] = measure
                sheet.write_row(f"{axis.label_col}{n}", [f"{label} {n}", measure.caption])
                formulas = expressions.get((axis, n))
                for i, col in enumerate(axis.columns):
                    if formulas:
                        cache = "" if (axis, col) == (sales, "L") else 7
                        sheet.write_formula(f"{col}{n}", "=" + formulas[i], None, cache)
                    else:
                        sheet.write(f"{col}{n}", 7)
    return data.getvalue(), rows


def meter_sample(*, percent=False):
    """Two identical readings, repeated arguments, aliases and a shared predecessor."""
    data = BytesIO()
    rows = {}
    with xlsxwriter.Workbook(data, {"in_memory": True}) as book:
        book.set_properties({"created": datetime(2025, 1, 1)})
        for title, year, labels in (
            ("Meter", 2043, ("Meter", "Handling", "Balance")),
            ("Узел", 2036, ("Meter", "Север", "Юг", "Расход | итог")),
        ):
            axis = Axis(title, 12, "AA", "AB", ("AC", "AD", "AE"))
            sheet = book.add_worksheet(title)
            sheet.write_row("AA12", ["Metric", "Unit of measure", year, year + 1, year + 2])
            for n, label in enumerate(labels, 13):
                sheet.write_row(f"AA{n}", [label, "MWh", 7, 7, 7])
                rows[axis, n] = Measure("MWh", "energy", "count")
            if title == "Узел":
                sheet.write_formula("AC14", "=AC13", None, 7)
                sheet.write_formula("AC15", "=$AC$13", None, 7)
                sheet.write_formula("AC16", "=SUM(AC14,AC15,AC14,Meter!AC13)-21", None, 7)
            else:
                sheet.write_formula("AE14", "=(300+400)%" if percent else "=(2+5)*1", None, 7)
                sheet.write_formula("AD15", "=(7E2)%", None, 7)
    return data.getvalue(), rows


def sample(name):
    if name in ("meter", "percent"):
        return meter_sample(percent=name == "percent")
    if name == "grouped":
        return scientific_sample(grouped=True)
    if name == "scientific":
        return scientific_sample()
    if name in ("slashes", "varied"):
        return fuel_sample(name == "slashes")
    if name == "references":
        return formula_sample()
    if name in ("labels", "absent"):
        return label_sample(name == "absent")
    if name == "schedules":
        return schedules()
    if name in ("flight", "regular"):
        return flights(name == "regular")
    if name in ("header", "pipe", "case", "short"):
        return unit_headings(name)
    if name in ("money", "precision"):
        return cash_sample(name == "precision")
    if name == "transit":
        return transit_sample()
    if name in PORT_TABLES:
        return port_sample(name)
    if name == "original":
        return workbook(), ROWS
    if name == "adjacent":
        axes = (
            Axis("Склад", 2, "A", "B", ("C", "D", "E")),
            Axis("Склад", 2, "H", "I", ("J", "K", "L")),
        )
        first_rows = [3]
        price = Measure("EUR per pallet", "handling price", "price", "EUR", "pallet", scale="unit")
    else:
        assert name == "wide"
        axes = (
            Axis("Warehouse", 7, "D", "E", ("F", "G", "H")),
            Axis("Warehouse", 7, "Y", "Z", ("AA", "AB", "AC")),
        )
        first_rows = [8, 11, 14]
        price = Measure("USD per crate", "crate price", "price", "USD", "crate", scale="unit")
    rows = {}
    for axis in axes:
        for n in first_rows:
            rows[axis, n] = Measure("MWh", "megawatt hours", "count")
            rows[axis, n + 1] = price
            rows[axis, n + 2] = Measure("%", "share", "rate")
    return adjacent_workbook(name == "wide"), rows


@dataclass(frozen=True)
class Point:
    axis: Axis
    row: int
    addr: str
    label: str
    year: str
    value: str | None
    status: str
    formula: str | None
    measure: Measure

    @property
    def normalized(self):
        return self.measure.normalize(self.value)


def expected_points(cells, rows):
    for (axis, row), measure in rows.items():
        sheet = axis.sheet
        label = cells[sheet, f"{axis.label_col}{row}"]
        assert label.type == "s"
        caption = cells.get((sheet, f"{axis.unit_col}{row}"))
        assert caption == (Cell("s", measure.caption) if measure.caption else None)
        for col in axis.columns:
            addr = f"{col}{row}"
            source = cells.get((sheet, addr), Cell("n", None))
            header = cells[sheet, f"{col}{axis.header}"]
            assert header.type == source.type == "n"
            status = "empty"
            if source.value is not None:
                status = "zero_explicit" if Decimal(source.value).is_zero() else "cached"
            yield Point(
                axis, row, addr, label.value, header.value,
                source.value, status, source.formula, measure,
            )


def row_formula(points):
    """A mode over formula cells in physical order. Missing caches still vote."""
    formulas = [
        (f"{p.axis.sheet}!{p.addr}", formula_template(p.addr, p.formula))
        for p in points if p.formula is not None
    ]
    if not formulas:
        return None, []
    counts = Counter(template for _, template in formulas)
    winner = max(counts, key=counts.get)  # first period wins ties
    return winner, [cell for cell, template in formulas if template != winner][:8]


type Key = tuple[str, str]


@dataclass(frozen=True)
class Input:
    source: Key
    target: Key
    abs_col: bool
    abs_row: bool

    @property
    def kind(self):
        return "ref" if self.source[0] == self.target[0] else "cross_sheet"


@dataclass(frozen=True)
class Expectations:
    """All physical claims exist before any product code reads the file."""

    cells: dict[tuple[str, str], Cell]
    points: tuple[Point, ...]
    formulas: dict[Key, dict]
    inputs: tuple[Input, ...]

    def walks(self):
        # All roots have a shallow trace. Also probe the full connected subgraph,
        # including reverse walks from the leaves and from terminal formulas.
        for key in self.formulas:
            yield key, "precedents", 1
        connected = {key for e in self.inputs for key in (e.source, e.target)}
        for key in sorted(connected):
            yield key, "precedents", 3
            yield key, "dependents", 3

    @classmethod
    def from_xlsx(cls, data, annotations):
        cells = read_cells(data)
        formulas = {}
        for key, cell in cells.items():
            if cell.formula is not None:
                try:
                    formulas[key] = parse(key[1], cell.formula)
                except AssertionError as error:
                    raise AssertionError(("OOXML formula", key, cell.formula)) from error
        inputs = []
        for key, tree in formulas.items():
            for operand in references(tree):
                sheet = operand.get("sheet", key[0])
                target = sheet, address(operand["col"], operand["row"])
                assert target in cells, ("unknown physical input", key, target)
                inputs.append(Input(key, target, operand["abs_col"], operand["abs_row"]))
        return cls(cells, tuple(expected_points(cells, annotations)), formulas, tuple(inputs))
