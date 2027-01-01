"""Physical facts from the synthetic OOXML package. No pipeline or layout dependencies."""

import posixpath
import re
from dataclasses import dataclass
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

type Key = tuple[str, str]


def coordinates(addr):
    match = re.fullmatch(r"([A-Z]{1,3})([1-9]\d*)", addr)
    assert match, ("OOXML address", addr)
    col = 0
    for char in match[1]:
        col = col * 26 + ord(char) - ord("A") + 1
    row = int(match[2])
    assert row <= 1048576 and col <= 16384, ("OOXML bounds", addr)
    return row, col


@dataclass(frozen=True)
class Cell:
    type: str
    value: str | None
    formula: str | None = None
    number_format: str | None = None

    @property
    def cached(self):
        if self.type == "b" and self.value is not None:
            return {"0": "FALSE", "false": "FALSE", "1": "TRUE", "true": "TRUE"}[self.value.lower()]
        return self.value


@dataclass(frozen=True)
class Sheet:
    name: str
    sheet_id: int
    state: str
    hidden_rows: frozenset[int]
    hidden_cols: frozenset[int]
    merges: tuple[str, ...]

    def anchor(self, addr):
        """Resolve a header by membership in a rectangle, including blank covered cells."""
        row, col = coordinates(addr)
        for ref in self.merges:
            start, end = ref.split(":")
            r1, c1 = coordinates(start)
            r2, c2 = coordinates(end)
            if r1 <= row <= r2 and c1 <= col <= c2:
                return start
        return addr


@dataclass(frozen=True)
class Site:
    sheet: str
    addr: str
    row: int
    col: int
    hidden: bool
    style: int
    content: Cell

    @property
    def populated(self):
        return self.content.formula is not None or self.content.value is not None


@dataclass(frozen=True)
class Physics:
    sheets: dict[str, Sheet]
    sites: dict[Key, Site]

    @property
    def cells(self):
        return {key: s.content for key, s in self.sites.items() if s.populated}

    def header(self, sheet, addr):
        key = sheet, self.sheets[sheet].anchor(addr)
        return key, self.sites.get(key)


def _geometry(info, xml):
    name = info.attrib["name"]
    rows = frozenset(
        int(row.attrib["r"])
        for row in xml.findall("{*}sheetData/{*}row")
        if row.get("hidden") in {"1", "true"}
    )
    cols = set()
    for col in xml.findall("{*}cols/{*}col"):
        if col.get("hidden") in {"1", "true"}:
            left, right = int(col.attrib["min"]), int(col.attrib["max"])
            assert 1 <= left <= right <= 16384, (name, left, right)
            cols.update(range(left, right + 1))
    merges, rectangles = [], []
    for node in xml.findall("{*}mergeCells/{*}mergeCell"):
        ref = node.attrib["ref"].replace("$", "")
        start, end = ref.split(":")
        top, left = coordinates(start)
        bottom, right = coordinates(end)
        assert top <= bottom and left <= right, (name, ref)
        for t, left_edge, b, r in rectangles:
            assert bottom < t or top > b or right < left_edge or left > r, ("overlap", name, ref)
        rectangles.append((top, left, bottom, right))
        merges.append(ref)
    return Sheet(
        name,
        int(info.attrib["sheetId"]),
        info.get("state", "visible"),
        rows,
        frozenset(cols),
        tuple(merges),
    )


def _text(node):
    """Only base text and rich text runs are displayed. rPh/t is a reading aid."""
    namespace, sep, _ = node.tag.rpartition("}")
    prefix = namespace + sep
    parts = []
    for child in node:
        if child.tag == prefix + "t":
            parts.append(child.text or "")
        elif child.tag == prefix + "r":
            parts.extend(t.text or "" for t in child.findall(prefix + "t"))
    # <is/> has no text payload. <is><t/></is> stores an explicit empty string.
    return "".join(parts) if parts else None


def _content(node, strings, fmt):
    kind = node.get("t", "n")
    formula = node.findtext("{*}f")
    raw = node.find("{*}v")
    value = None if raw is None else raw.text
    if kind == "inlineStr":
        inline = node.find("{*}is")
        value = None if inline is None else _text(inline)
    elif kind == "s":
        assert value is not None and 0 <= int(value) < len(strings), node.attrib
        value = strings[int(value)]
    elif kind == "str" and raw is not None:
        value = value or ""
    return Cell(kind, value, formula, fmt)


def read_physics(data: bytes) -> Physics:
    """Resolve sheet parts by relationship. Retain styled blanks and exact cache text."""
    sheets, sites = {}, {}
    with ZipFile(BytesIO(data)) as archive:

        def xml(part):
            return ET.fromstring(archive.read(part))

        rels = xml("xl/_rels/workbook.xml.rels")
        parts = {
            r.attrib["Id"]: posixpath.normpath(posixpath.join("/xl", r.attrib["Target"]))[1:]
            for r in rels
            if r.get("TargetMode") != "External"
        }
        strings, formats = [], [None]
        for rel in rels:
            kind = rel.attrib["Type"].rsplit("/", 1)[-1]
            if kind == "sharedStrings":
                table = xml(parts[rel.attrib["Id"]])
                strings = [_text(item) for item in table.findall("{*}si")]
            if kind == "styles":
                styles = xml(parts[rel.attrib["Id"]])
                codes = {
                    0: None,
                    1: "0",
                    2: "0.00",
                    3: "#,##0",
                    4: "#,##0.00",
                    9: "0%",
                    10: "0.00%",
                    11: "0.00E+00",
                    14: "mm-dd-yy",
                    17: "mmm-yy",
                    49: "@",
                }
                for fmt in styles.findall("{*}numFmts/{*}numFmt"):
                    codes[int(fmt.attrib["numFmtId"])] = fmt.attrib["formatCode"]
                formats = []
                for xf in styles.findall("{*}cellXfs/{*}xf"):
                    fid = int(xf.get("numFmtId", "0"))
                    assert fid in codes, ("unsupported OOXML number format", fid)
                    formats.append(codes[fid])
        for info in xml("xl/workbook.xml").findall("{*}sheets/{*}sheet"):
            rel = next(v for k, v in info.items() if k.endswith("}id"))
            sheet = xml(parts[rel])
            geom = _geometry(info, sheet)
            assert geom.name not in sheets, geom.name
            sheets[geom.name] = geom
            for row in sheet.findall("{*}sheetData/{*}row"):
                for node in row.findall("{*}c"):
                    addr = node.attrib["r"]
                    r, c = coordinates(addr)
                    key = geom.name, addr
                    assert r == int(row.attrib["r"]), ("OOXML row", key, row.attrib["r"])
                    assert key not in sites, ("duplicate OOXML cell", key)
                    style = int(node.get("s", "0"))
                    assert 0 <= style < len(formats), (key, style)
                    sites[key] = Site(
                        geom.name,
                        addr,
                        r,
                        c,
                        r in geom.hidden_rows or c in geom.hidden_cols,
                        style,
                        _content(node, strings, formats[style]),
                    )
    return Physics(sheets, sites)


def read_cells(data):
    return read_physics(data).cells


def check_storage(source: Physics, metadata, presence, raw, ir):
    """Compare each storage projection with the package. No formula or DOM checks."""
    from collections import Counter

    observed = metadata["sheets"]
    assert [s["name"] for s in observed] == list(source.sheets), "raw sheet order"
    for sheet in observed:
        name = sheet["name"]
        expected = source.sheets[name]
        for field, value in (
            ("sheet_id", expected.sheet_id),
            ("hidden", expected.state != "visible"),
            ("hidden_rows", sorted(expected.hidden_rows)),
            ("hidden_cols", sorted(expected.hidden_cols)),
            ("merges", list(expected.merges)),
        ):
            actual = sheet.get(field, [] if field == "merges" else None)
            assert (
                type(value) is type(actual)
                and value == actual
                and (not isinstance(value, list) or all(
                    type(a) is type(b) for a, b in zip(value, actual, strict=True)
                ))
            ), (
                "raw workbook",
                name,
                field,
                value,
                actual,
            )

    wanted = Counter(
        (s.sheet, s.row, s.col, "populated" if s.populated else "styled_blank")
        for s in source.sites.values()
    )
    actual = Counter()
    for run in presence:
        start, col = coordinates(run["addr"])
        end = run["row_end"]
        assert type(end) is int and start <= end < start + len(source.sites), ("presence", run)
        assert run["presence"] == "styled_blank" or start == end, ("presence", run)
        for row in range(start, end + 1):
            actual[run["sheet"], row, col, run["presence"]] += 1
    assert wanted == actual, ("raw presence", wanted - actual, actual - wanted)
    cells = source.cells
    for layer, stage in (("raw", raw), ("IR", ir)):
        assert stage.keys() == cells.keys(), (layer, "addresses", stage.keys() ^ cells.keys())
        for key, content in cells.items():
            site = source.sites[key]
            for field, value in (
                ("sheet", site.sheet),
                ("addr", site.addr),
                ("row", site.row),
                ("col", site.col),
                ("hidden", site.hidden),
                ("cache_type", content.type if content.value is not None else None),
                ("cached_value", content.cached),
                ("formula_raw", content.formula),
                ("number_format", content.number_format),
            ):
                actual = stage[key][field]
                assert type(actual) is type(value) and actual == value, (
                    layer,
                    "!".join(key),
                    field,
                    value,
                    actual,
                )
