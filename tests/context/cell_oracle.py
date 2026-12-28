"""Small, deterministic XLSX and its source of truth. No builder imports."""

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import xlsxwriter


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

    @property
    def physical(self):
        return self.caption is not None and self.kind is None


@dataclass(frozen=True)
class Axis:
    sheet: str
    header: int
    unit_col: str
    columns: str

    @property
    def id(self):
        return f"{self.sheet}!r{self.header}"


PLAN = Axis("План", 2, "B", "CDE")
LATER = Axis("План", 14, "D", "EFG")
DEPOT = Axis("Depot", 2, "B", "CDE")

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


@dataclass(frozen=True)
class Point:
    sheet: str
    addr: str
    axis: str
    owner: str
    label: str
    year: str
    value: str | None
    status: str
    formula: str | None
    kind: str | None


def expected_points(cells):
    for (axis, row), measure in ROWS.items():
        sheet = axis.sheet
        label = cells[sheet, f"A{row}"]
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
                sheet, addr, axis.id, f"{sheet}|{row}|{axis.id}", label.value, header.value,
                source.value, status, source.formula, measure.kind,
            )


@dataclass(frozen=True)
class Binding:
    roles: tuple[tuple[int, str], ...]
    units: tuple[tuple[str, str, str], ...]
    owner: str | None


def expected_binding(axis, row):
    measure = ROWS[axis, row]
    if measure.caption is None:
        return Binding((), (), None)
    return Binding(
        ((ord(axis.unit_col) - ord("A") + 1, "unit"),),
        ((f"{axis.unit_col}{row}", "unit", measure.caption),),
        f"{axis.sheet}|{row}|{axis.id}",
    )
