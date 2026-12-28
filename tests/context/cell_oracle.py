"""Small, deterministic XLSX and its source of truth. No builder imports."""

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import xlsxwriter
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


@dataclass(frozen=True)
class Axis:
    """Physical table coordinates, independent of row, block and timeline identifiers."""

    sheet: str
    header: int
    label_col: str
    unit_col: str
    columns: tuple[str, ...]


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
    (DEPOT, 4): Measure("EUR per pallet", "handling price", "price", "EUR", "pallet"),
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


def sample(name):
    if name == "original":
        return workbook(), ROWS
    if name == "adjacent":
        axes = (
            Axis("Склад", 2, "A", "B", ("C", "D", "E")),
            Axis("Склад", 2, "H", "I", ("J", "K", "L")),
        )
        first_rows = [3]
        price = Measure("EUR per pallet", "handling price", "price", "EUR", "pallet")
    else:
        assert name == "wide"
        axes = (
            Axis("Warehouse", 7, "D", "E", ("F", "G", "H")),
            Axis("Warehouse", 7, "Y", "Z", ("AA", "AB", "AC")),
        )
        first_rows = [8, 11, 14]
        price = Measure("USD per crate", "crate price", "price", "USD", "crate")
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
        # All amounts use their stored denomination. Rates are already fractions.
        # The explicit unit caption is separate from the cached numeric value.
        return self.value


def expected_points(cells, rows):
    for (axis, row), measure in rows.items():
        sheet = axis.sheet
        label = cells[sheet, f"{axis.label_col}{row}"]
        assert label.type == "s"
        caption = cells.get((sheet, f"{axis.unit_col}{row}"))
        assert caption == (Cell("s", measure.caption) if measure.caption else None)
        for col in axis.columns:
            addr = f"{col}{row}"
            source = cells[sheet, addr]
            header = cells[sheet, f"{col}{axis.header}"]
            assert header.type == source.type == "n"
            status = {None: "empty", "0": "zero_explicit"}.get(source.value, "cached")
            yield Point(
                axis, row, addr, label.value, header.value,
                source.value, status, source.formula, measure,
            )
