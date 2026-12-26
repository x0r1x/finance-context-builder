from __future__ import annotations

import logging
import posixpath
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from lxml import etree

from finance_context.errors import ContextError
from finance_context.excel.a1 import ColumnNames, format_addr, parse_addr, shift_formula
from finance_context.excel.models import (
    BOOLEAN_CACHES,
    CellPresence,
    DefinedName,
    RawCell,
    SheetInfo,
    WorkbookMeta,
)
from finance_context.excel.zip_guard import MAX_PART_BYTES, read_part

NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_R_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"

PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    dtd_validation=False,
    load_dtd=False,
    huge_tree=False,
)

BUILTIN_FORMATS: dict[int, str] = {
    0: "General",
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    14: "mm-dd-yy",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "m/d/yy h:mm",
    37: "#,##0 ;(#,##0)",
    38: "#,##0 ;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mmss.0",
    49: "@",
}


@dataclass
class Rel:
    rid: str
    type: str
    target: str
    external: bool = False


@dataclass
class _PendingCell:
    addr: str
    col: int
    row: int
    formula: str | None
    shared_si: int | None
    cached: str | None
    cache_type: str | None
    hidden: bool
    number_format: str | None
    comment: str | None
    style_indent: int = 0
    outline_level: int = 0
    col_outline_level: int = 0


@dataclass
class _SheetParse:
    info: SheetInfo
    part: str
    macrosheet: bool
    cells: list[RawCell] = field(default_factory=list)


def local_name(tag: str) -> str:
    if tag.startswith("{"):
        return tag.rsplit("}", 1)[-1]
    return tag


def parse_xml(data: bytes) -> etree._Element:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return etree.fromstring(data, PARSER)
    except etree.XMLSyntaxError as exc:
        raise ContextError("zip_rejected", "invalid xml") from exc


def children(el: etree._Element, name: str) -> list[etree._Element]:
    return [child for child in el if local_name(child.tag) == name]


def find_child(el: etree._Element, name: str) -> etree._Element | None:
    for child in el:
        if local_name(child.tag) == name:
            return child
    return None


def iter_local(el: etree._Element, name: str) -> list[etree._Element]:
    return [node for node in el.iter() if local_name(node.tag) == name]


def rel_id(el: etree._Element) -> str | None:
    return (
        el.get(f"{{{NS_R}}}id")
        or el.get(f"{{{NS_R_STRICT}}}id")
        or el.get("id")
    )


def as_bool(value: str | None) -> bool:
    return value in {"1", "true", "True"}


def resolve_target(source_part: str, target: str) -> str:
    if target.startswith("/"):
        out = posixpath.normpath(target.lstrip("/"))
    else:
        base = posixpath.dirname(source_part)
        out = posixpath.normpath(posixpath.join(base, target) if base else target)
    if ".." in out.split("/"):
        raise ContextError("zip_rejected", "zip-slip")
    return out


def source_part_for_rels(rels_part: str) -> str:
    dirname, name = posixpath.split(rels_part)
    if posixpath.basename(dirname) != "_rels":
        return posixpath.dirname(rels_part)
    parent = posixpath.dirname(dirname)
    source_name = name.removesuffix(".rels")
    if source_name in {"", "."}:
        return parent
    return posixpath.join(parent, source_name) if parent else source_name


def rels_path_for(part: str) -> str:
    dirname, name = posixpath.split(part)
    if dirname:
        return f"{dirname}/_rels/{name}.rels"
    return f"_rels/{name}.rels"


def zip_member(zf: zipfile.ZipFile, posix: str) -> str | None:
    wanted = posix.replace("\\", "/")
    for name in zf.namelist():
        if name.replace("\\", "/") == wanted:
            return name
    return None


def parse_rels(zf: zipfile.ZipFile, rels_part: str) -> dict[str, Rel]:
    member = zip_member(zf, rels_part)
    if member is None:
        return {}
    root = parse_xml(read_part(zf, member))
    source = source_part_for_rels(rels_part)
    out: dict[str, Rel] = {}
    for node in children(root, "Relationship"):
        rid = node.get("Id")
        typ = node.get("Type") or ""
        target = node.get("Target") or ""
        if not rid or not target:
            continue
        external = (node.get("TargetMode") or "") == "External"
        out[rid] = Rel(
            rid=rid,
            type=typ,
            target=target if external else resolve_target(source, target),
            external=external,
        )
    return out


def parse_ooxml(
    zf: zipfile.ZipFile,
) -> tuple[list[RawCell], WorkbookMeta, list[CellPresence]]:
    root_rels = parse_rels(zf, "_rels/.rels")
    wb_part = next(
        (rel.target for rel in root_rels.values() if rel.type.endswith("/officeDocument")),
        "xl/workbook.xml",
    )
    wb_member = zip_member(zf, wb_part)
    if wb_member is None:
        raise ContextError("zip_rejected", "missing workbook")
    wb_root = parse_xml(read_part(zf, wb_member))
    wb_rels = parse_rels(zf, rels_path_for(wb_part))

    sst = _load_sst(zf, wb_rels)
    formats, indents = _load_styles(zf, wb_rels)
    externals = _load_externals(zf, wb_rels, wb_root)
    names, iterate = _load_names_and_iterate(wb_root, _sheet_names(wb_root))
    date1904 = False
    workbook_pr = find_child(wb_root, "workbookPr")
    if workbook_pr is not None:
        date1904 = as_bool(workbook_pr.get("date1904"))

    nameset = {name.replace("\\", "/") for name in zf.namelist()}
    has_vba = any(path.endswith("vbaProject.bin") for path in nameset)

    sheets: list[_SheetParse] = []
    has_xlm = False
    sheets_el = find_child(wb_root, "sheets")
    if sheets_el is not None:
        for sheet_el in children(sheets_el, "sheet"):
            name = sheet_el.get("name") or "Sheet"
            sheet_id = int(sheet_el.get("sheetId") or "0")
            hidden = (sheet_el.get("state") or "visible") != "visible"
            rid = rel_id(sheet_el)
            if rid is None or rid not in wb_rels:
                continue
            rel = wb_rels[rid]
            macrosheet = "macrosheet" in rel.type.lower() or "macrosheets/" in rel.target
            has_xlm = has_xlm or macrosheet
            sheets.append(
                _SheetParse(
                    info=SheetInfo(name=name, sheet_id=sheet_id, hidden=hidden),
                    part=rel.target,
                    macrosheet=macrosheet,
                )
            )

    has_xlm = has_xlm or any("/macrosheets/" in path for path in nameset)

    cells: list[RawCell] = []
    presence: list[CellPresence] = []
    order = _CellOrder()
    columns = ColumnNames((item.name, item.sheet) for item in names)
    for sheet in sheets:
        parsed, sheet_presence = _parse_sheet(
            zf, sheet, sst, formats, indents, order, columns.on_sheet(sheet.info.name)
        )
        cells.extend(parsed)
        presence.extend(sheet_presence)

    meta = WorkbookMeta(
        sheets=[sheet.info for sheet in sheets],
        has_vba=has_vba,
        has_xlm=has_xlm,
        externals=externals,
        # OOXML stores every formula in en-US whatever the Excel UI locale was.
        # A `;` there is an array-constant row break, not a ru argument separator.
        locale_hint="en",
        iterate=iterate,
        date1904=date1904,
        defined_names=names,
        cell_order_warnings=order.warnings(),
    )
    return cells, meta, presence


def _load_sst(zf: zipfile.ZipFile, wb_rels: dict[str, Rel]) -> list[str]:
    """Shared strings by index. The XML tree is not kept beside the list."""
    part = next(
        (rel.target for rel in wb_rels.values() if rel.type.endswith("/sharedStrings")),
        "xl/sharedStrings.xml",
    )
    member = zip_member(zf, part)
    if member is None:
        return []
    out: list[str] = []
    with zf.open(member) as raw_handle:
        handle = _CappedReader(_StripBom(raw_handle), MAX_PART_BYTES)
        context = etree.iterparse(
            handle,
            events=("end",),
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        try:
            for _event, el in context:
                if local_name(el.tag) != "si":
                    continue
                out.append(_shared_text(el))
                parent = el.getparent()
                el.clear()
                if parent is not None:
                    while el.getprevious() is not None:
                        del parent[0]
        except etree.XMLSyntaxError as exc:
            raise ContextError("zip_rejected", "invalid xml") from exc
    return out


def _shared_text(el: etree._Element) -> str:
    return "".join(node.text or "" for node in iter_local(el, "t"))


def _load_styles(
    zf: zipfile.ZipFile, wb_rels: dict[str, Rel]
) -> tuple[list[str | None], list[int]]:
    part = next(
        (rel.target for rel in wb_rels.values() if rel.type.endswith("/styles")),
        "xl/styles.xml",
    )
    member = zip_member(zf, part)
    if member is None:
        return [], []
    root = parse_xml(read_part(zf, member))
    custom = dict(BUILTIN_FORMATS)
    num_fmts = find_child(root, "numFmts")
    if num_fmts is not None:
        for node in children(num_fmts, "numFmt"):
            fid = int(node.get("numFmtId") or "0")
            custom[fid] = node.get("formatCode") or custom.get(fid, "")
    xfs_parent = find_child(root, "cellXfs")
    if xfs_parent is None:
        return [], []
    formats: list[str | None] = []
    indents: list[int] = []
    for xf in children(xfs_parent, "xf"):
        fid = int(xf.get("numFmtId") or "0")
        code = custom.get(fid)
        formats.append(None if not code or code == "General" else code)
        alignment = find_child(xf, "alignment")
        raw_indent = alignment.get("indent") if alignment is not None else None
        try:
            indents.append(int(raw_indent or 0))
        except ValueError:
            indents.append(0)
    return formats, indents


def _load_externals(
    zf: zipfile.ZipFile, wb_rels: dict[str, Rel], wb_root: etree._Element
) -> list[str]:
    targets: list[str] = []
    for rel in wb_rels.values():
        if not rel.type.endswith("/externalLink"):
            continue
        link_rels = parse_rels(zf, rels_path_for(rel.target))
        for child in link_rels.values():
            if child.external:
                targets.append(child.target)
    # Fall back to raw r:id order if the link part is missing.
    refs = find_child(wb_root, "externalReferences")
    if refs is not None and not targets:
        for ref in children(refs, "externalReference"):
            rid = rel_id(ref)
            if rid and rid in wb_rels:
                targets.append(wb_rels[rid].target)
    return targets


def _sheet_names(wb_root: etree._Element) -> list[str]:
    """Workbook sheet order. ``localSheetId`` is an index into this list."""
    sheets_el = find_child(wb_root, "sheets")
    if sheets_el is None:
        return []
    return [(node.get("name") or "Sheet") for node in children(sheets_el, "sheet")]


def _load_names_and_iterate(
    wb_root: etree._Element, sheet_names: list[str]
) -> tuple[list[DefinedName], bool]:
    names: list[DefinedName] = []
    defined = find_child(wb_root, "definedNames")
    if defined is not None:
        for node in children(defined, "definedName"):
            name = node.get("name")
            if not name:
                continue
            names.append(
                DefinedName(
                    name=name,
                    formula=(node.text or "").strip(),
                    hidden=as_bool(node.get("hidden")),
                    sheet=_local_sheet(node.get("localSheetId"), sheet_names),
                )
            )
    iterate = False
    calc = find_child(wb_root, "calcPr")
    if calc is not None:
        iterate = as_bool(calc.get("iterate")) or as_bool(calc.get("iterateEnabled"))
    return names, iterate


def _local_sheet(local_sheet_id: str | None, sheet_names: list[str]) -> str | None:
    if local_sheet_id is None or not str(local_sheet_id).isdigit():
        return None
    index = int(local_sheet_id)
    if index >= len(sheet_names):
        return None
    return sheet_names[index]


class _CellOrder:
    """Last ``(row, col)`` of each sheet, in the order ``<c>`` elements are read.

    Streaming and DOM both walk ``sheetData/row`` and then ``c`` in document
    order. They do not sort. A kept cell is appended in that same order. A
    styled blank is read here and is not stored as a cell. A ``<c>`` that is
    not inside a row is not read. One pair per sheet, plus up to three samples.
    """

    def __init__(self) -> None:
        self._last: dict[str, tuple[int, int]] = {}
        self._counts: dict[str, int] = {}
        self._samples: dict[str, list[str]] = {}

    def see(self, sheet: str, col: int, row: int, addr: str) -> None:
        previous = self._last.get(sheet)
        self._last[sheet] = (row, col)
        if previous is None or (row, col) > previous:
            return
        self._counts[sheet] = self._counts.get(sheet, 0) + 1
        samples = self._samples.setdefault(sheet, [])
        if len(samples) < 3:
            samples.append(f"{sheet}!{addr}")

    def warnings(self) -> list[str]:
        lines: list[str] = []
        for sheet, count in self._counts.items():
            sample = ", ".join(self._samples[sheet])
            lines.append(
                f"{count} cell(s) out of order or repeated on sheet {sheet} "
                f"(e.g. {sample}); duplicate formula edges possible"
            )
        return lines


def _parse_sheet(
    zf: zipfile.ZipFile,
    sheet: _SheetParse,
    sst: list[str],
    formats: list[str | None],
    indents: list[int],
    order: _CellOrder,
    column_names: frozenset[str],
) -> tuple[list[RawCell], list[CellPresence]]:
    member = zip_member(zf, sheet.part)
    if member is None:
        raise ContextError("zip_rejected", f"missing sheet {sheet.part}")
    root = parse_xml(read_part(zf, member))
    comments = _load_comments(zf, sheet.part)
    hidden_cols = _hidden_cols(root)
    col_outline = _col_outline_spans(root)
    sheet.info.summary_below = _summary_below(root)
    hidden_rows: list[int] = []
    outline_rows: dict[int, tuple[int, bool, bool]] = {}
    pending: list[_PendingCell] = []
    presence: list[CellPresence] = []
    runs = _BlankRuns()
    masters: dict[int, tuple[int, int, str]] = {}

    def add_presence(col: int, start: int, end: int, kind: str) -> None:
        presence.append(
            CellPresence(
                sheet=sheet.info.name,
                addr=format_addr(col, start),
                presence="populated" if kind == "populated" else "styled_blank",
                row_end=end,
            )
        )

    sheet_data = find_child(root, "sheetData")
    if sheet_data is not None:
        for row_el in children(sheet_data, "row"):
            row_hidden, row_outline = _read_row_visibility(row_el, hidden_rows, outline_rows)
            for cell_el in children(row_el, "c"):
                built, cell_presence = _pending_from_cell(
                    cell_el,
                    sst=sst,
                    formats=formats,
                    indents=indents,
                    comments=comments,
                    hidden_cols=hidden_cols,
                    row_hidden=row_hidden,
                    row_outline=row_outline,
                    col_outline=col_outline,
                )
                if cell_presence is not None:
                    addr, kind = cell_presence
                    col, row = parse_addr(addr)
                    order.see(sheet.info.name, col, row, addr)
                    for item in _presence_events(runs, col, row, kind):
                        add_presence(*item)
                if built is None:
                    continue
                pending.append(built)
                if built.shared_si is not None and built.formula:
                    masters[built.shared_si] = (built.col, built.row, built.formula)
        for item in _presence_events(runs, 0, 0, "finish"):
            add_presence(*item)

    cells: list[RawCell] = []
    for item in pending:
        formula = item.formula
        is_master = item.shared_si is not None and formula is not None
        if item.shared_si is not None and not formula and item.shared_si in masters:
            mcol, mrow, mformula = masters[item.shared_si]
            formula = shift_formula(mformula, mcol, mrow, item.col, item.row, names=column_names)
        cells.append(
            RawCell(
                sheet=sheet.info.name,
                row=item.row,
                col=item.col,
                addr=item.addr,
                formula_raw=formula or None,
                cached_value=item.cached,
                cache_type=item.cache_type,
                hidden=item.hidden,
                number_format=item.number_format,
                comment=item.comment,
                shared_si=item.shared_si,
                shared_master=is_master,
                style_indent=item.style_indent,
                outline_level=item.outline_level,
                col_outline_level=item.col_outline_level,
            )
        )
    sheet.info.hidden_rows = hidden_rows
    sheet.info.outline_hidden_rows = _outline_hidden_rows(outline_rows, sheet.info.summary_below)
    sheet.info.hidden_cols = sorted(hidden_cols)
    sheet.info.merges = _merge_refs(root)
    return cells, presence


def _merge_refs(root: etree._Element) -> list[str]:
    """Horizontal merge spans. The anchor cell keeps the text; layout reads the span."""
    node = find_child(root, "mergeCells")
    if node is None:
        return []
    found: list[str] = []
    for child in children(node, "mergeCell"):
        ref = child.get("ref") or ""
        if ":" not in ref:
            continue
        found.append(ref.replace("$", ""))
    return found


def _summary_below(root: etree._Element) -> bool:
    """Excel default is true: the group summary row sits under the detail.

    The flag is ``sheetPr/outlinePr@summaryBelow``. A producer that hangs
    ``outlinePr`` under ``sheetFormatPr`` is read the same way.
    """
    for parent_name in ("sheetPr", "sheetFormatPr"):
        parent = find_child(root, parent_name)
        if parent is None:
            continue
        outline = find_child(parent, "outlinePr")
        if outline is not None and outline.get("summaryBelow") is not None:
            return as_bool(outline.get("summaryBelow"))
    return True


def _read_row_visibility(
    element: etree._Element,
    hidden_rows: list[int],
    outline_rows: dict[int, tuple[int, bool, bool]],
) -> tuple[bool, int]:
    hidden = as_bool(element.get("hidden"))
    level = _int_attr(element.get("outlineLevel"))
    collapsed = as_bool(element.get("collapsed"))
    if hidden or level or collapsed:
        row = _int_attr(element.get("r"))
        if row:
            if hidden:
                hidden_rows.append(row)
            if level or collapsed:
                outline_rows[row] = (level, hidden, collapsed)
    return hidden, level


def _outline_hidden_rows(
    rows: dict[int, tuple[int, bool, bool]], summary_below: bool
) -> list[int]:
    """From each collapsed summary, walk toward the deeper detail rows."""
    if not any(collapsed for _, _, collapsed in rows.values()):
        return []
    hidden_rows: list[int] = []
    group_level: int | None = None
    previous = 0
    step = -1 if summary_below else 1
    for row in sorted(rows, reverse=summary_below):
        level, hidden, collapsed = rows[row]
        if row != previous + step or (group_level is not None and level <= group_level):
            group_level = None
        if group_level is not None and hidden:
            hidden_rows.append(row)
        if collapsed and group_level is None:
            group_level = level
        previous = row
    return sorted(hidden_rows)


def _col_outline_spans(root: etree._Element) -> list[tuple[int, int, int]]:
    spans: list[tuple[int, int, int]] = []
    cols = find_child(root, "cols")
    if cols is None:
        return spans
    for col in children(cols, "col"):
        level = _int_attr(col.get("outlineLevel"))
        if level <= 0:
            continue
        start = int(col.get("min") or "1")
        end = int(col.get("max") or start)
        spans.append((start, end, level))
    return spans


def _outline_at(col: int, spans: list[tuple[int, int, int]]) -> int:
    for start, end, level in spans:
        if start <= col <= end:
            return level
    return 0


def _int_attr(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _hidden_cols(root: etree._Element) -> set[int]:
    hidden: set[int] = set()
    cols = find_child(root, "cols")
    if cols is None:
        return hidden
    for col in children(cols, "col"):
        if not as_bool(col.get("hidden")):
            continue
        start = int(col.get("min") or "1")
        end = int(col.get("max") or start)
        hidden.update(range(start, end + 1))
    return hidden


def _load_comments(zf: zipfile.ZipFile, sheet_part: str) -> dict[str, str]:
    rels = parse_rels(zf, rels_path_for(sheet_part))
    part = next((rel.target for rel in rels.values() if rel.type.endswith("/comments")), None)
    if part is None:
        return {}
    member = zip_member(zf, part)
    if member is None:
        return {}
    root = parse_xml(read_part(zf, member))
    out: dict[str, str] = {}
    for node in iter_local(root, "comment"):
        ref = node.get("ref")
        if not ref:
            continue
        out[ref] = "".join(t.text or "" for t in iter_local(node, "t"))
    return out


def _pending_from_cell(
    cell_el: etree._Element,
    *,
    sst: list[str],
    formats: list[str | None],
    indents: list[int],
    comments: dict[str, str],
    hidden_cols: set[int],
    row_hidden: bool,
    row_outline: int,
    col_outline: list[tuple[int, int, int]],
) -> tuple[_PendingCell | None, tuple[str, str] | None]:
    addr = cell_el.get("r")
    if not addr:
        return None, None
    try:
        col, row = parse_addr(addr)
    except ValueError:
        return None, None
    addr = format_addr(col, row)
    f_el = find_child(cell_el, "f")
    formula: str | None = None
    shared_si: int | None = None
    if f_el is not None:
        f_text = "".join(f_el.itertext())
        formula = f_text if f_text else None
        if f_el.get("t") == "shared":
            si_raw = f_el.get("si")
            if si_raw is not None:
                shared_si = int(si_raw)
    cached = _cached_value(cell_el, sst)
    comment = comments.get(cell_el.get("r") or addr)
    if formula is None and cached is None and comment is None and shared_si is None:
        return None, (addr, "styled_blank")
    style = cell_el.get("s")
    number_format = None
    style_indent = 0
    if style is not None:
        idx = int(style)
        if 0 <= idx < len(formats):
            number_format = formats[idx]
        if 0 <= idx < len(indents):
            style_indent = indents[idx]
    # A hidden sheet stays in the workbook. Only a hidden row or column hides cells.
    hidden = row_hidden or col in hidden_cols
    return (
        _PendingCell(
            addr=addr,
            col=col,
            row=row,
            formula=formula,
            shared_si=shared_si,
            cached=cached,
            cache_type=(cell_el.get("t") or "n") if cached is not None else None,
            hidden=hidden,
            number_format=number_format,
            comment=comment,
            style_indent=style_indent,
            outline_level=row_outline,
            col_outline_level=_outline_at(col, col_outline),
        ),
        (addr, "populated"),
    )


def _cached_value(cell_el: etree._Element, sst: list[str]) -> str | None:
    cell_type = cell_el.get("t")
    if cell_type == "inlineStr":
        is_el = find_child(cell_el, "is")
        if is_el is None:
            return None
        text = "".join(node.text or "" for node in iter_local(is_el, "t"))
        return text or None
    v_el = find_child(cell_el, "v")
    if v_el is None:
        return None
    if v_el.text is None:
        # Пустая строка формулы отличается от отсутствующего результата.
        if cell_type == "str":
            logging.getLogger("finance_context.pipeline").debug("cache_read reason=empty_string")
            return ""
        return None
    raw = v_el.text
    if cell_type == "b":
        # Только тип XML позволяет отличить логический кэш от денежного нуля.
        value = BOOLEAN_CACHES.get(raw.strip().casefold())
        if value is None:
            logging.getLogger("finance_context.pipeline").warning(
                "cache_skip reason=invalid_boolean"
            )
            return None
        logging.getLogger("finance_context.pipeline").debug("cache_read reason=boolean")
        return value
    if cell_type == "s":
        try:
            idx = int(raw)
        except ValueError:
            return raw
        if 0 <= idx < len(sst):
            return sst[idx]
        return raw
    return raw


class _StripBom:
    """Drop a leading UTF-8 BOM. iterparse does not."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self._first = True

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        if self._first:
            self._first = False
            if data.startswith(b"\xef\xbb\xbf"):
                data = data[3:]
        return data


class _BlankRuns:
    """Vertical runs of styled blanks.

    shortcut: only consecutive rows in one column collapse, upgrade when a
    checkerboard of blanks has to shrink too.
    """

    def __init__(self) -> None:
        self._open: dict[int, list[int]] = {}

    def blank(self, col: int, row: int) -> list[tuple[int, int, int]]:
        run = self._open.get(col)
        if run is None:
            self._open[col] = [row, row]
            return []
        if row == run[1] + 1:
            run[1] = row
            return []
        if run[0] <= row <= run[1]:
            return []
        closed = [(col, run[0], run[1])]
        self._open[col] = [row, row]
        return closed

    def occupied(self, col: int, row: int) -> list[tuple[int, int, int]]:
        run = self._open.get(col)
        if run is None or row <= run[1]:
            return []
        del self._open[col]
        return [(col, run[0], run[1])]

    def finish(self) -> list[tuple[int, int, int]]:
        closed = [(col, run[0], run[1]) for col, run in self._open.items()]
        closed.sort()
        self._open.clear()
        return closed


def _presence_events(
    runs: _BlankRuns, col: int, row: int, kind: str
) -> list[tuple[int, int, int, str]]:
    """Closed runs, then this cell when it is populated. ``finish`` ends the sheet."""
    if kind == "finish":
        return [(item_col, start, end, "styled_blank") for item_col, start, end in runs.finish()]
    if kind == "styled_blank":
        closed = runs.blank(col, row)
    else:
        closed = runs.occupied(col, row)
    out = [(item_col, start, end, "styled_blank") for item_col, start, end in closed]
    if kind != "styled_blank":
        out.append((col, row, row, "populated"))
    return out


class _CappedReader:
    """File-like wrapper that enforces the part-size cap while streaming."""

    def __init__(self, handle: Any, limit: int) -> None:
        self._handle = handle
        self._left = limit

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 1 << 16
        data = self._handle.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise ContextError("zip_rejected", "part too large")
        return data


class _CellBatch(Protocol):
    def add_rows(self, rows: Sequence[Sequence[Any]]) -> None: ...

    def set_formulas(
        self, sheet: str, addrs: Sequence[str], formulas: Sequence[str | None]
    ) -> None: ...


_FLUSH_ROWS = 2048


def parse_ooxml_columns(
    zf: zipfile.ZipFile,
    cells: _CellBatch,
    presence: _CellBatch,
) -> WorkbookMeta:
    """Same cells as parse_ooxml. Each sheet is flushed to ``cells`` and ``presence``."""
    root_rels = parse_rels(zf, "_rels/.rels")
    wb_part = next(
        (rel.target for rel in root_rels.values() if rel.type.endswith("/officeDocument")),
        "xl/workbook.xml",
    )
    wb_member = zip_member(zf, wb_part)
    if wb_member is None:
        raise ContextError("zip_rejected", "missing workbook")
    wb_root = parse_xml(read_part(zf, wb_member))
    wb_rels = parse_rels(zf, rels_path_for(wb_part))
    sst = _load_sst(zf, wb_rels)
    formats, indents = _load_styles(zf, wb_rels)
    externals = _load_externals(zf, wb_rels, wb_root)
    names, iterate = _load_names_and_iterate(wb_root, _sheet_names(wb_root))
    date1904 = False
    workbook_pr = find_child(wb_root, "workbookPr")
    if workbook_pr is not None:
        date1904 = as_bool(workbook_pr.get("date1904"))
    nameset = {name.replace("\\", "/") for name in zf.namelist()}
    has_vba = any(path.endswith("vbaProject.bin") for path in nameset)
    sheets: list[_SheetParse] = []
    has_xlm = False
    sheets_el = find_child(wb_root, "sheets")
    if sheets_el is not None:
        for sheet_el in children(sheets_el, "sheet"):
            name = sheet_el.get("name") or "Sheet"
            sheet_id = int(sheet_el.get("sheetId") or "0")
            hidden = (sheet_el.get("state") or "visible") != "visible"
            rid = rel_id(sheet_el)
            if rid is None or rid not in wb_rels:
                continue
            rel = wb_rels[rid]
            macrosheet = "macrosheet" in rel.type.lower() or "macrosheets/" in rel.target
            has_xlm = has_xlm or macrosheet
            sheets.append(
                _SheetParse(
                    info=SheetInfo(name=name, sheet_id=sheet_id, hidden=hidden),
                    part=rel.target,
                    macrosheet=macrosheet,
                )
            )
    has_xlm = has_xlm or any("/macrosheets/" in path for path in nameset)
    order = _CellOrder()
    columns = ColumnNames((item.name, item.sheet) for item in names)
    for sheet in sheets:
        _parse_sheet_stream(
            zf, sheet, sst, formats, indents, cells, presence, order,
            columns.on_sheet(sheet.info.name),
        )
    return WorkbookMeta(
        sheets=[sheet.info for sheet in sheets],
        has_vba=has_vba,
        has_xlm=has_xlm,
        externals=externals,
        locale_hint="en",
        iterate=iterate,
        date1904=date1904,
        defined_names=names,
        cell_order_warnings=order.warnings(),
    )


def _parse_sheet_stream(
    zf: zipfile.ZipFile,
    sheet: _SheetParse,
    sst: list[str],
    formats: list[str | None],
    indents: list[int],
    cells: _CellBatch,
    presence: _CellBatch,
    order: _CellOrder,
    column_names: frozenset[str],
) -> None:
    member = zip_member(zf, sheet.part)
    if member is None:
        raise ContextError("zip_rejected", f"missing sheet {sheet.part}")
    comments = _load_comments(zf, sheet.part)
    name = sheet.info.name
    hidden_rows: list[int] = []
    outline_rows: dict[int, tuple[int, bool, bool]] = {}
    batch: list[tuple[Any, ...]] = []
    presence_batch: list[tuple[str, str, str, int]] = []
    runs = _BlankRuns()
    # si -> indexes still in ``batch``, and rows already handed to ``cells``.
    unresolved: dict[int, list[int]] = {}
    pending_flushed: dict[int, list[tuple[str, str, int, int]]] = {}
    masters: dict[int, tuple[int, int, str]] = {}
    hidden_cols: set[int] | None = None
    col_outline: list[tuple[int, int, int]] = []
    root: etree._Element | None = None

    def flush_cells() -> None:
        for si, indexes in unresolved.items():
            held = pending_flushed.setdefault(si, [])
            for index in indexes:
                row = batch[index]
                held.append((row[0], row[3], row[2], row[1]))
        unresolved.clear()
        if batch:
            cells.add_rows(batch)
            batch.clear()

    def flush_presence() -> None:
        if presence_batch:
            presence.add_rows(presence_batch)
            presence_batch.clear()

    with zf.open(member) as raw_handle:
        handle = _CappedReader(raw_handle, MAX_PART_BYTES)
        context = etree.iterparse(
            handle,
            events=("start", "end"),
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        try:
            for event, el in context:
                if root is None and event == "start":
                    root = el
                    continue
                if event != "end" or local_name(el.tag) != "row":
                    continue
                parent = el.getparent()
                if parent is None or local_name(parent.tag) != "sheetData":
                    continue
                if hidden_cols is None:
                    hidden_cols = _hidden_cols(root)
                    col_outline = _col_outline_spans(root)
                row_hidden, row_outline = _read_row_visibility(el, hidden_rows, outline_rows)
                for cell_el in children(el, "c"):
                    built, cell_presence = _pending_from_cell(
                        cell_el,
                        sst=sst,
                        formats=formats,
                        indents=indents,
                        comments=comments,
                        hidden_cols=hidden_cols,
                        row_hidden=row_hidden,
                        row_outline=row_outline,
                        col_outline=col_outline,
                    )
                    if cell_presence is not None:
                        addr, kind = cell_presence
                        col, row = parse_addr(addr)
                        order.see(name, col, row, addr)
                        for item_col, start, end, item_kind in _presence_events(
                            runs, col, row, kind
                        ):
                            presence_batch.append(
                                (name, format_addr(item_col, start), item_kind, end)
                            )
                        if len(presence_batch) >= _FLUSH_ROWS:
                            flush_presence()
                    if built is None:
                        continue
                    own = built.formula or None
                    formula = own
                    si = built.shared_si
                    if si is not None and own is None and si in masters:
                        master_col, master_row, master_formula = masters[si]
                        formula = (
                            shift_formula(
                                master_formula, master_col, master_row, built.col, built.row,
                                names=column_names,
                            )
                            or None
                        )
                    is_master = si is not None and own is not None
                    batch.append(
                        (
                            name,
                            built.row,
                            built.col,
                            built.addr,
                            formula,
                            built.cached,
                            built.hidden,
                            built.number_format,
                            built.comment,
                            si,
                            is_master,
                            built.style_indent,
                            built.outline_level,
                            built.col_outline_level,
                            built.cache_type,
                        )
                    )
                    if si is not None and own is None and si not in masters:
                        unresolved.setdefault(si, []).append(len(batch) - 1)
                    if is_master and formula is not None:
                        masters[si] = (built.col, built.row, formula)
                        for index in unresolved.pop(si, []):
                            old = batch[index]
                            shifted = (
                                shift_formula(
                                    formula, built.col, built.row, old[2], old[1],
                                    names=column_names,
                                )
                                or None
                            )
                            batch[index] = (*old[:4], shifted, *old[5:])
                        flushed = pending_flushed.pop(si, [])
                        if flushed:
                            cells.set_formulas(
                                name,
                                [item[1] for item in flushed],
                                [
                                    shift_formula(
                                        formula, built.col, built.row, item[2], item[3],
                                        names=column_names,
                                    )
                                    or None
                                    for item in flushed
                                ],
                            )
                    if len(batch) >= _FLUSH_ROWS:
                        flush_cells()
                el.clear()
                while el.getprevious() is not None:
                    del parent[0]
        except etree.XMLSyntaxError as exc:
            raise ContextError("zip_rejected", "invalid xml") from exc
    if root is None:
        raise ContextError("zip_rejected", "invalid xml")
    if hidden_cols is None:
        hidden_cols = _hidden_cols(root)
    for item_col, start, end, item_kind in _presence_events(runs, 0, 0, "finish"):
        presence_batch.append((name, format_addr(item_col, start), item_kind, end))
    flush_cells()
    flush_presence()
    sheet.info.summary_below = _summary_below(root)
    sheet.info.hidden_rows = hidden_rows
    sheet.info.outline_hidden_rows = _outline_hidden_rows(outline_rows, sheet.info.summary_below)
    sheet.info.hidden_cols = sorted(hidden_cols)
    sheet.info.merges = _merge_refs(root)
