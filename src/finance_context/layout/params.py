from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path

from finance_context.excel.a1 import format_addr, in_grid, index_to_col, parse_addr
from finance_context.layout.cells import LayoutCell, parse_number
from finance_context.layout.format_words import header_role_map, is_entry_instruction
from finance_context.layout.models import Axis, AxisHeader, Block, LayoutRow, RowCell
from finance_context.layout.periods import display_cell_text, period_like_header
from finance_context.layout.units import annotated_unit_caption, is_measure_value, is_unit_text
from finance_context.layout.units import unit_kind_from_text as unit_kind_from_text

# "Parameter / Value / Units / Notes" and "Параметр / Значение / Ед. изм. / Примечание".
_PROSE_MIN = 80
_MIN_VALUE_ROWS = 3
_VALUE_SHARE = 0.6
_NOTE_TEXT_MIN = 24
# The whole caption must be one of these. "code" inside another phrase is not an index.
_INDEX_HEADER = re.compile(
    r"^(?:"
    r"№(?:\s*п\s*/\s*п)?"
    r"|#"
    r"|no\.?"
    r"|код(?:\s+(?:показателя|строки|статьи))?"
    r"|code"
    r"|(?:indicator|line(?:\s+item)?)\s+code"
    r")$",
    re.IGNORECASE,
)
# A trailing index marker on a 1..n run's label. Same closed class as an index column.
_TRAILING_INDEX = re.compile(r"\s*(?:number|no\.?|#|№)\s*$", re.IGNORECASE)
_CHECK = re.compile(r"check|проверк|контроль|tie[- ]?out", re.IGNORECASE)
_CAPS_SECTION = re.compile(r"^[A-Z0-9][A-Z0-9 &/,'-]{2,}$")
_SELECTOR_LABEL = re.compile(
    r"\bscenario\s+(chosen|selected|choice)\b|\b(chosen|selected)\s+scenario\b",
    re.IGNORECASE,
)


def detect_params_block(
    sheet: str,
    by_row: dict[int, list[dict]],
    date1904: bool,
    edges: list | Path | None = None,
    defined_names: list | None = None,
    *,
    bounded: bool = False,
    section: int | None = None,
    metadata: dict[int, str] | None = None,
) -> Block | None:
    if _looks_like_grid(by_row, date1904):
        return _grid_title_block(sheet, by_row, date1904)
    roles = _column_roles(by_row, date1904, sheet, edges or [])
    if metadata:
        # The table header already identified these fields. A numeric
        # majority in a date or index column cannot make it a measure.
        roles.update(metadata)
    if bounded and "label" not in roles.values():
        _amount_fields(by_row, date1904, roles)
    label_col = _label_column(by_row, date1904, roles)
    value_cols = [col for col, role in roles.items() if role == "value"]
    if not value_cols:
        # Numbers under a header that is not a role word stay ``unknown``
        # columns. Context warns about them; dropping the table would be silent.
        numeric = _numeric_columns(by_row, date1904)
        value_cols = [col for col, role in roles.items() if role == "unknown" and numeric[col]]
    if label_col is None or not value_cols:
        return None
    switches = selector_rows(by_row, date1904, defined_names=defined_names, sheet=sheet)
    header_rows, header_row = _header_rows(by_row, date1904, roles, label_col, switches)
    if bounded and header_rows == {min(by_row)}:
        # A table can start directly with an amount and a unit. Under a
        # previous report's index, that first amount is not a caption.
        first = by_row[header_row]
        if not any(_header_role(_text(c, date1904) or "") for c in first) and any(
            roles.get(c["col"]) == "unit" and is_unit_text(_text(c, date1904))
            for c in first
        ) and any(
            c["col"] in value_cols and _is_number(_text(c, date1904) or "")
            for c in first
        ):
            header_rows = set()
    check_table = _is_check_table(by_row, header_rows, date1904)
    body = by_row
    minimum = 2 if bounded else _MIN_VALUE_ROWS
    if section is not None:
        # The whole table established the fields. Only the portion after
        # the reporting window changed has no proven calendar of its own.
        # Start its hierarchy anew, without the preceding annual rows.
        header_row = section
        body = {r: cells for r, cells in by_row.items() if r >= section}
        minimum = 1
    data_rows = _params_data_rows(
        body, date1904, label_col, roles, header_rows, check_table, switches,
        indexed=bool(metadata),
    )
    content_rows = [row for row in data_rows if row.kind in {"fact", "helper"}]
    if len(content_rows) < minimum:
        return None
    headers = _axis_headers(roles, by_row, date1904, header_rows)
    if not headers:
        return None
    return Block(
        block_id=f"{sheet}!r{header_row}",
        label_col=label_col,
        axis=Axis(id=f"{sheet}!r{header_row}", row=header_row, headers=headers),
        rows=data_rows,
        kind="params",
    )


def _amount_fields(by_row, date1904, roles):
    """An untitled list can put the only name after its amount.

    Long item names resemble notes. Require a repeated name/amount/unit
    layout and no declared role for the name before using this evidence.
    """
    pairs = Counter()
    for cells in by_row.values():
        texts = {
            c["col"]: text for c in cells
            if not c.get("hidden") and (text := _text(c, date1904))
        }
        units = {col for col, text in texts.items() if is_unit_text(text)}
        numbers = {col for col, text in texts.items() if _is_number(text)}
        names = texts.keys() - units - numbers
        if units and len(names) == len(numbers) == 1:
            pairs[names.pop(), numbers.pop()] += 1
    if len(pairs) != 1:
        return
    (name, value), count = pairs.most_common(1)[0]
    if count < 2 or _header_role(_column_caption(by_row, name, date1904) or ""):
        return
    roles[name] = "label"
    roles.setdefault(value, "value")


def attach_stub_cells(
    row: LayoutRow,
    row_cells: list[dict],
    *,
    label_span: list[int],
    period_cols: set[int],
    date1904: bool,
    by_row: dict[int, list[dict]] | None = None,
    floor_row: int | None = None,
    name_cols: set[int] | None = None,
    note_cols: set[int] | None = None,
    index_cols: set[int] | None = None,
    unit_cols: set[int] | None = None,
) -> LayoutRow:
    if not period_cols:
        return row
    left_edge = min(period_cols)
    named = name_cols or set()
    notes = note_cols or set()
    indexes = index_cols or set()
    # Hierarchy columns may straddle a code or a note.
    hierarchy = set(label_span)
    tagged: list[RowCell] = []
    for cell in row_cells:
        col = int(cell["col"])
        if col in named or col >= left_edge:
            continue
        if col in notes:
            if _text(cell, date1904) or cell.get("formula_raw") or cell.get("formula_template"):
                tagged.append(RowCell(col=col, role="note"))
            continue
        if col in hierarchy:
            continue
        role = _stub_role(cell, row.row, date1904)
        if (
            role is None and unit_cols and col in unit_cols
            and is_measure_value(_text(cell, date1904))
        ):
            role = "unit"
        header = None
        if by_row is not None and floor_row is not None:
            header = column_header_text(
                by_row, col, row.row, floor_row, date1904, label_col=row.label_col
            )
        if col in indexes or (header and _is_index_header(header)):
            if role is None and not _text(cell, date1904) and not cell.get("formula_template"):
                continue
            role = "index"
        if role is None:
            continue
        tagged.append(RowCell(col=col, role=role, header=header))  # type: ignore[arg-type]
    if tagged:
        row.cells = tagged
    return row


def _unit_text_hides_title(text: str) -> bool:
    """A fact unit in a cell is not a value-column title. ``Index`` names the column."""
    stripped = text.strip()
    return bool(stripped) and stripped.casefold() != "index" and is_unit_text(stripped)


def column_header_text(
    by_row: dict[int, list[dict]],
    col: int,
    row: int,
    floor_row: int,
    date1904: bool,
    label_col: int | None = None,
) -> str | None:
    """Nearest short caption above `row` in the same column, not a number, unit, or date.

    The search stops at a section title left of `label_col`: a caption above it
    belongs to another table.
    """
    for row_n in range(row - 1, floor_row - 1, -1):
        cells = by_row.get(row_n, [])
        cell = _cell_at(cells, col)
        text = _text(cell, date1904)
        caption = _caption(cell, text)
        if caption is not None:
            return caption
        if label_col is not None and _opens_section(cells, label_col, date1904):
            return None
    return None


def _caption(cell: dict | None, text: str | None) -> str | None:
    if not text:
        return None
    stripped = text.strip()
    if _is_number(stripped) or _unit_text_hides_title(stripped) or len(stripped) > 24:
        return None
    if cell is not None and cell.get("formula_raw"):
        return None
    if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{2,4}", stripped):
        return None
    return stripped


def _opens_section(cells: list[dict], label_col: int, date1904: bool) -> bool:
    for cell in sorted(cells, key=lambda item: int(item["col"])):
        text = _text(cell, date1904)
        if text and not _is_number(text):
            return int(cell["col"]) < label_col
    return False


def carve_params_regions(
    sheet: str,
    rows: list[LayoutRow],
    by_row: dict[int, list[dict]],
    date1904: bool,
    period_cols: set[int],
    label_col: int,
) -> tuple[list[LayoutRow], list[Block]]:
    """Split scenario and constant tables out of a timeline block.

    A short contiguous run ``1..n`` inside the period columns is a case table, not
    years. Rows above it with values only left of the ruler are a constants table.
    """
    header = _case_run(rows, by_row, date1904, period_cols)
    if header is None:
        return rows, []
    header_row, span = header
    span_max = max(span)
    static = [
        not _has_value_right_of(by_row[row.row], period_cols, span_max, date1904) for row in rows
    ]
    index = next(i for i, row in enumerate(rows) if row.row == header_row.row)
    start = index
    while start > 0 and static[start - 1]:
        start -= 1
    end = index
    while end + 1 < len(rows) and static[end + 1]:
        end += 1
    while end > index and rows[end].kind == "abstract":
        end -= 1
    region = rows[start : end + 1]
    split = _scenario_section_start(region, header_row)
    constants = region[:split]
    scenarios = region[split:]
    blocks: list[Block] = []
    block = _constants_block(sheet, constants, by_row, date1904, label_col)
    if block is not None:
        blocks.append(block)
    else:
        scenarios = [*constants, *scenarios]
    blocks.append(
        _scenario_block(sheet, scenarios, header_row, span, by_row, date1904, label_col)
    )
    carved = {row.row for block in blocks for row in block.rows} | {header_row.row}
    return [row for row in rows if row.row not in carved], blocks


def _case_run(
    rows: list[LayoutRow],
    by_row: dict[int, list[dict]],
    date1904: bool,
    period_cols: set[int],
) -> tuple[LayoutRow, list[int]] | None:
    """A contiguous ``1, 2, 3…`` inside the period columns, shorter than the axis."""
    for row in rows:
        run: list[int] = []
        for cell in sorted(by_row[row.row], key=lambda item: int(item["col"])):
            col = int(cell["col"])
            text = _text(cell, date1904)
            if col not in period_cols or not text:
                continue
            value = parse_number(text)
            if value is None:
                continue
            if value == len(run) + 1 and (not run or col == run[-1] + 1):
                run.append(col)
            else:
                break
        if len(run) >= 3 and len(run) <= 0.6 * len(period_cols):
            return row, run
    return None


def _has_value_right_of(
    row_cells: list[dict], period_cols: set[int], span_max: int, date1904: bool
) -> bool:
    return any(
        int(cell["col"]) in period_cols
        and int(cell["col"]) > span_max
        and (_text(cell, date1904) or cell.get("formula_raw"))
        for cell in row_cells
    )


def _scenario_section_start(region: list[LayoutRow], header_row: LayoutRow) -> int:
    """Index of the outermost section header that opens the scenario table."""
    position = next(i for i, row in enumerate(region) if row.row == header_row.row)
    sections = [
        (i, row) for i, row in enumerate(region[:position]) if row.kind == "abstract"
    ]
    if not sections:
        return 0
    outer = min(row.label_col or 0 for _i, row in sections)
    candidates = [i for i, row in sections if (row.label_col or 0) == outer]
    return candidates[-1]


def _value_cols(rows: list[LayoutRow]) -> list[int]:
    return sorted({cell.col for row in rows for cell in row.cells if cell.role == "value"})


def _restate_static_kind(row: LayoutRow) -> LayoutRow:
    has_value = any(cell.role in {"value", "total"} for cell in row.cells)
    if row.kind == "abstract" and has_value:
        in_check = row.check_row or any(_CHECK.search(label) for label in row.section_path)
        row.kind = "helper" if in_check else "fact"
    return row


def _constants_block(
    sheet: str,
    rows: list[LayoutRow],
    by_row: dict[int, list[dict]],
    date1904: bool,
    label_col: int,
) -> Block | None:
    rows = [_restate_static_kind(row) for row in rows]
    if sum(1 for row in rows if row.kind in {"fact", "helper"}) < _MIN_VALUE_ROWS:
        return None
    first = rows[0].row
    headers = [
        AxisHeader(
            col=col,
            text=_header_name(by_row, col, rows, date1904) or index_to_col(col),
            role="value",
            period_key=f"value-{index_to_col(col).lower()}",
        )
        for col in _value_cols(rows)
    ]
    return Block(
        block_id=f"{sheet}!r{first}",
        label_col=label_col,
        axis=Axis(id=f"{sheet}!r{first}", row=first, headers=headers),
        rows=rows,
        kind="params",
    )


def _header_name(
    by_row: dict[int, list[dict]], col: int, rows: list[LayoutRow], date1904: bool
) -> str | None:
    first = rows[0].row
    for row in rows:
        if any(cell.col == col for cell in row.cells):
            return column_header_text(
                by_row, col, row.row, first, date1904, label_col=row.label_col
            )
    return None


def _scenario_block(
    sheet: str,
    rows: list[LayoutRow],
    header_row: LayoutRow,
    span: list[int],
    by_row: dict[int, list[dict]],
    date1904: bool,
    label_col: int,
) -> Block:
    body = [_restate_static_kind(row) for row in rows if row.row != header_row.row]
    headers: list[AxisHeader] = []
    for cell in sorted(by_row[header_row.row], key=lambda item: int(item["col"])):
        col = int(cell["col"])
        text = _text(cell, date1904)
        if col <= max(label_col, header_row.label_col or 0) or col >= min(span):
            continue
        if text and not _is_number(text) and not _unit_text_hides_title(text):
            headers.append(
                AxisHeader(col=col, text=text.strip(), role="value", period_key="value")
            )
    used = {header.period_key for header in headers}
    for place, col in enumerate(span, start=1):
        # The number in the cell is a value. The header is the row label.
        text = _run_column_name(header_row.label, place)
        key = _header_slug(text)
        if not key or key in used:
            key = f"value-{index_to_col(col).lower()}"
        used.add(key)
        headers.append(AxisHeader(col=col, text=text, role="value", period_key=key))
    captions = {header.col: header.text for header in headers if header.role == "value"}
    for row in body:
        for item in row.cells:
            if item.header is None and item.col in captions:
                item.header = captions[item.col]
    return Block(
        block_id=f"{sheet}!r{header_row.row}",
        label_col=label_col,
        axis=Axis(id=f"{sheet}!r{header_row.row}", row=header_row.row, headers=headers),
        rows=body,
        kind="params",
    )


def is_scenario_selector_label(text: str | None) -> bool:
    """Tie-break hint for a chosen-scenario control row.

    The row itself comes from :func:`selector_rows`. This phrase only picks
    among several constants that formulas use as an index.
    """
    blob = re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip()
    return bool(blob and _SELECTOR_LABEL.search(blob))


_INDEX_CALL = re.compile(r"\bINDEX\s*\(([^()]*)\)", re.IGNORECASE)
_CHOOSE_CALL = re.compile(r"\bCHOOSE\s*\(([^()]*)\)", re.IGNORECASE)
_OFFSET_CALL = re.compile(r"\bOFFSET\s*\(([^()]*)\)", re.IGNORECASE)
_SWITCH_CELL = re.compile(r"^\$?[A-Z]{1,3}\$?\d+$", re.IGNORECASE)
# A defined name: a letter or underscore, then letters, digits, ``.`` and ``_``.
_NAME_ARG = re.compile(r"^(?:\\|[^\W\d])[\w.\\]*$")
# One cell, optionally on a sheet. A range, an external book, or an error is not this.
_DEFINED_CELL = re.compile(
    r"^(?:(?:'(?P<quoted>(?:[^']|'')*)'|(?P<bare>[^'!]+))!)?(?P<cell>\$?[A-Z]{1,3}\$?\d+)$",
    re.IGNORECASE,
)


def selector_rows(
    by_row: dict[int, list[dict]],
    date1904: bool,
    defined_names: list | None = None,
    sheet: str | None = None,
) -> set[int]:
    """Rows whose constant cell other rows use to pick a column.

    The cell is an argument of ``INDEX``, ``CHOOSE``, or ``OFFSET``, it is not
    itself a formula, and at least two other rows reference it. A defined name
    that points at one cell on this sheet counts as that cell. A workbook name
    and a sheet-local name of the same spelling: the local name wins on its
    sheet. A same-row ``OFFSET``, or an ``IF`` that merely mentions a driver,
    is not a switch. When more than one row qualifies, a selector label keeps
    its row.
    """
    names = _names_on_sheet(defined_names, sheet) if sheet else {}
    referenced: dict[str, set[int]] = defaultdict(set)
    for row_n, cells in by_row.items():
        for cell in cells:
            formula = cell.get("formula_raw")
            if not formula:
                continue
            text = str(formula)
            if not _switch_call(text):
                continue
            for addr in _switch_args(text, names):
                referenced[addr].add(row_n)
    # No switch reads an address. A dense sheet has none, and formatting every
    # cell here rebuilt the string ``_kept_addr`` had just dropped.
    if not referenced:
        return set()
    by_addr = _selector_addrs(by_row, referenced)
    candidates: set[int] = set()
    for addr, rows in referenced.items():
        found = by_addr.get(addr)
        if found is None:
            continue
        target_row, target = found
        if target.get("formula_raw"):
            continue
        if len(rows - {target_row}) < 2:
            continue
        candidates.add(target_row)
    if len(candidates) < 2:
        return candidates
    labeled = {
        row
        for row in candidates
        if is_scenario_selector_label(_left_text(by_row.get(row, []), date1904))
    }
    return labeled or candidates


def _selector_addrs(
    by_row: dict[int, list[dict]],
    referenced: dict[str, set[int]],
) -> dict[str, tuple[int, dict]]:
    """Plain address to the last cell that wears it, for referenced cells only.

    A derived address is ``format_addr(col, row)`` and is not stored. The
    referenced set already is that form, so the cell is the one at that
    coordinate. An address that was stored is matched by its text, which is
    how ``$B$2`` on a different column still resolves.
    """
    wanted: dict[tuple[int, int], str] = {}
    for addr in referenced:
        col, row = parse_addr(addr)
        wanted[(row, col)] = addr
    by_addr: dict[str, tuple[int, dict]] = {}
    for row_n, cells in by_row.items():
        for cell in cells:
            plain = _selector_plain_addr(cell, wanted)
            if plain:
                by_addr[plain] = (row_n, cell)
    return by_addr


def _selector_plain_addr(cell: dict, wanted: dict[tuple[int, int], str]) -> str | None:
    if isinstance(cell, LayoutCell):
        stored = cell.addr
        if stored is None:
            row = cell.row
            col = cell.col
            if row is None or col is None:
                return None
            return wanted.get((int(row), int(col)))
        plain = str(stored).replace("$", "").upper()
        return plain or None
    plain = str(cell.get("addr") or "").replace("$", "").upper()
    return plain or None


def _switch_call(formula: str) -> bool:
    """True when ``_switch_args`` might name a cell. Other formulas cannot."""
    return bool(
        _INDEX_CALL.search(formula)
        or _CHOOSE_CALL.search(formula)
        or _OFFSET_CALL.search(formula)
    )


def _switch_args(formula: str, names: dict[str, str]) -> set[str]:
    found: set[str] = set()
    for pattern, skip in ((_INDEX_CALL, 1), (_CHOOSE_CALL, 0), (_OFFSET_CALL, 1)):
        for match in pattern.finditer(formula):
            parts = [part.strip() for part in match.group(1).split(",")]
            for part in parts[skip:]:
                addr = _plain_addr(part)
                if addr:
                    found.add(addr)
                    continue
                if _NAME_ARG.match(part):
                    named = names.get(part.casefold())
                    if named:
                        found.add(named)
    return found


def _names_on_sheet(defined_names: list | None, sheet: str) -> dict[str, str]:
    """Casefolded name to one cell on ``sheet``. A local name hides a workbook name."""
    workbook: dict[str, str] = {}
    local: dict[str, str] = {}
    for item in defined_names or []:
        fields = _defined_fields(item)
        if fields is None:
            continue
        name, formula, scope = fields
        if scope is not None and scope.casefold() != sheet.casefold():
            continue
        addr = _cell_on_sheet(formula, sheet, local=scope is not None)
        if addr is None:
            continue
        bucket = local if scope is not None else workbook
        bucket[name.casefold()] = addr
    workbook.update(local)
    return workbook


def _defined_fields(item: object) -> tuple[str, str, str | None] | None:
    if isinstance(item, dict):
        name = item.get("name")
        formula = item.get("formula")
        scope = item.get("sheet")
    else:
        name = getattr(item, "name", None)
        formula = getattr(item, "formula", None)
        scope = getattr(item, "sheet", None)
    if not name or formula is None:
        return None
    return str(name), str(formula), str(scope) if scope else None


def _cell_on_sheet(formula: str, sheet: str, *, local: bool) -> str | None:
    """A defined-name formula that is one cell on ``sheet``.

    A range, an external workbook, or another sheet's cell is not a switch.
    An unqualified cell belongs only to a name that is local to this sheet.
    """
    text = formula.strip()
    if text.startswith("="):
        text = text[1:].strip()
    if any(ch in text for ch in ":[#"):
        return None
    match = _DEFINED_CELL.match(text)
    if match is None:
        return None
    target = (match.group("quoted") or match.group("bare") or "").replace("''", "'")
    if target:
        if target.casefold() != sheet.casefold():
            return None
    elif not local:
        return None
    return _plain_addr(match.group("cell"))


def _plain_addr(token: str) -> str | None:
    if not _SWITCH_CELL.match(token):
        return None
    try:
        col, row = parse_addr(token.replace("$", ""))
    except ValueError:
        return None
    if not in_grid(col, row):
        return None
    return format_addr(col, row)


def attach_orphan_switches(
    sheet: str,
    blocks: list[Block],
    by_row: dict[int, list[dict]],
    date1904: bool,
    defined_names: list | None,
) -> None:
    """Publish a switch that no table owns as its own one-row params block.

    The constant is still the control other rows pass to ``INDEX``, ``CHOOSE``,
    or ``OFFSET``. The row is a flag. Its name is the caption above that cell.
    """
    if not blocks:
        return
    switches = selector_rows(by_row, date1904, defined_names=defined_names, sheet=sheet)
    placed = {row.row for block in blocks for row in block.rows}
    for row_n in sorted(switches - placed):
        item = _orphan_switch_row(by_row, row_n, date1904, defined_names, sheet)
        if item is None or not item.cells:
            continue
        col = item.cells[0].col
        blocks.insert(
            _block_insert(blocks, row_n),
            Block(
                block_id=f"{sheet}!r{row_n}",
                label_col=item.label_col if item.label_col is not None else col,
                axis=Axis(
                    id=f"{sheet}!r{row_n}",
                    row=row_n,
                    headers=[
                        AxisHeader(col=col, text=item.label, role="value", period_key="value")
                    ],
                ),
                rows=[item],
                kind="params",
            ),
        )


def _block_insert(blocks: list[Block], row_n: int) -> int:
    index = 0
    while index < len(blocks):
        rows = blocks[index].rows
        if rows and min(row.row for row in rows) > row_n:
            break
        index += 1
    return index


def _orphan_switch_row(
    by_row: dict[int, list[dict]],
    row_n: int,
    date1904: bool,
    defined_names: list | None,
    sheet: str,
) -> LayoutRow | None:
    names = _names_on_sheet(defined_names, sheet)
    referenced: set[str] = set()
    for row_cells in by_row.values():
        for cell in row_cells:
            formula = str(cell.get("formula_raw") or "")
            if formula:
                referenced |= _switch_args(formula, names)
    targets = [
        cell
        for cell in by_row.get(row_n, [])
        if (addr := _plain_addr(str(cell.get("addr") or "")))
        and addr in referenced
        and not cell.get("formula_raw")
    ]
    if not targets:
        return None
    target = min(targets, key=lambda cell: int(cell["col"]))
    label, label_col = _switch_caption(by_row, row_n, int(target["col"]), date1904)
    if not label:
        return None
    return LayoutRow(
        row=row_n,
        label=label,
        kind="flag",
        label_col=label_col,
        cells=[RowCell(col=int(target["col"]), role="value")],
    )


def _switch_caption(
    by_row: dict[int, list[dict]], row_n: int, col: int, date1904: bool
) -> tuple[str | None, int]:
    """Caption above the constant. A formula result on the switch row is not a name."""
    for above in range(row_n - 1, 0, -1):
        cell = _cell_at(by_row.get(above, []), col)
        if cell is None or cell.get("formula_raw"):
            continue
        text = _text(cell, date1904)
        if text and not _is_number(text):
            return text.strip(), col
        if text:
            break
    for cell in sorted(by_row.get(row_n, []), key=lambda item: int(item["col"])):
        if cell.get("formula_raw"):
            continue
        text = _text(cell, date1904)
        if text and not _is_number(text):
            return text.strip(), int(cell["col"])
    return None, col


def _run_column_name(label: str, place: int) -> str:
    """Header of one column in a ``1..n`` run.

    The row label is the header. A trailing index marker is not part of the name.
    ``place`` is the column's position in the run, not the number stored in the cell.
    """
    stem = _TRAILING_INDEX.sub("", label.strip()).strip()
    if not stem:
        stem = label.strip()
    return f"{stem} {place}" if stem else str(place)


def _looks_like_grid(by_row: dict[int, list[dict]], date1904: bool) -> bool:
    for cells in by_row.values():
        if _text_captions(cells, date1904) >= 3:
            return False
    numeric_labels = 0
    numeric_bodies = 0
    for _row_n, cells in by_row.items():
        visible = [cell for cell in cells if not cell.get("hidden")]
        label = _left_text(visible, date1904)
        if not label or not _is_number(label):
            continue
        label_col = min(
            int(cell["col"]) for cell in visible if _text(cell, date1904) == label
        )
        right = [
            cell
            for cell in visible
            if _is_number(_text(cell, date1904) or "") and int(cell["col"]) > label_col
        ]
        if len(right) >= 3:
            numeric_labels += 1
            numeric_bodies += 1
    return numeric_labels >= 3 and numeric_bodies >= 3


def _text_captions(cells: list[dict], date1904: bool) -> int:
    count = 0
    for cell in cells:
        if cell.get("hidden"):
            continue
        text = _text(cell, date1904)
        if text and not _is_number(text):
            count += 1
    return count


def _grid_title_block(
    sheet: str, by_row: dict[int, list[dict]], date1904: bool
) -> Block | None:
    title_row = None
    title = None
    for row_n in sorted(by_row):
        text = _left_text(by_row[row_n], date1904)
        if not text or _is_number(text):
            continue
        if len(text) < 8:
            continue
        title_row = row_n
        title = text
        break
    if title_row is None or title is None:
        return None
    return Block(
        block_id=f"{sheet}!r{title_row}",
        label_col=1,
        axis=Axis(id=f"{sheet}!r{title_row}", row=title_row, headers=[]),
        rows=[
            LayoutRow(
                row=title_row,
                label=title,
                kind="abstract",
                label_col=1,
            )
        ],
        kind="params",
    )


def _column_roles(
    by_row: dict[int, list[dict]],
    date1904: bool,
    sheet: str,
    edges: list | Path | None,
) -> dict[int, str]:
    header_votes: dict[int, Counter[str]] = defaultdict(Counter)
    numeric_counts: Counter[int] = Counter()
    text_counts: Counter[int] = Counter()
    for _row_n, cells in by_row.items():
        for cell in cells:
            if cell.get("hidden"):
                continue
            col = int(cell["col"])
            text = _text(cell, date1904)
            if not text:
                continue
            role = _header_role(text)
            if role:
                header_votes[col][role] += 1
            # A formula counts only when the cached text is numeric.
            if _is_number(text):
                numeric_counts[col] += 1
            elif len(text) <= 24:
                text_counts[col] += 1
    hinted = {col: votes.most_common(1)[0][0] for col, votes in header_votes.items()}
    roles: dict[int, str] = {}
    # ``№`` names an index. The digits under it are not a value column.
    for col in set(hinted) | set(numeric_counts):
        caption = _column_caption(by_row, col, date1904)
        if caption and _is_index_header(caption):
            roles[col] = "index"
    for col, texts in _column_bodies(by_row, date1904).items():
        if roles.get(col) == "index":
            continue
        kind = _content_column_kind(texts)
        if kind is None:
            continue
        # Row names can be long prose. The label hint keeps that stub column.
        if kind in {"unit", "note"} and hinted.get(col) == "label":
            continue
        if kind == "value" and _period_like_caption(by_row, col, date1904):
            roles[col] = "unknown"
        else:
            roles[col] = kind
    for col, count in numeric_counts.items():
        if count < _MIN_VALUE_ROWS or col in roles:
            continue
        # A label hint is the stub. A note or unit hint keeps a mixed column.
        # Numbers with no other body text are already ``value`` from content.
        if hinted.get(col) in {"label", "note", "unit"}:
            continue
        # Cached numbers the content pass did not take. Text formulas stay out.
        if _period_like_caption(by_row, col, date1904):
            roles[col] = "unknown"
        else:
            roles[col] = "value"
    for col, role in hinted.items():
        if col not in roles:
            roles[col] = role
    for cells in by_row.values():
        visible = [cell for cell in cells if not cell.get("hidden")]
        if not any(_header_role(_text(cell, date1904) or "") for cell in visible):
            continue
        for cell in visible:
            col = int(cell["col"])
            if col in roles:
                continue
            text = _text(cell, date1904)
            if not text or _is_number(text):
                continue
            named = _named_column_role(text)
            if named is not None:
                roles[col] = named
            elif len(text) <= 24:
                roles[col] = "unknown"
    graph_col = _active_value_col(edges, sheet)
    if graph_col is not None and _column_caption(by_row, graph_col, date1904):
        roles[graph_col] = "value"
    return roles


def _numeric_columns(by_row: dict[int, list[dict]], date1904: bool) -> Counter[int]:
    """Visible cells per column that hold a number or a formula."""
    counts: Counter[int] = Counter()
    for cells in by_row.values():
        for cell in cells:
            if cell.get("hidden"):
                continue
            text = _text(cell, date1904)
            if cell.get("formula_raw") or (text and _is_number(text)):
                counts[int(cell["col"])] += 1
    return counts


def _period_like_caption(
    by_row: dict[int, list[dict]], col: int, date1904: bool
) -> bool:
    caption = _column_caption(by_row, col, date1904)
    return bool(caption and period_like_header(caption))


def _column_bodies(
    by_row: dict[int, list[dict]], date1904: bool
) -> dict[int, list[str]]:
    bodies: dict[int, list[str]] = defaultdict(list)
    seen: set[int] = set()
    for row_n in sorted(by_row):
        for cell in by_row[row_n]:
            if cell.get("hidden"):
                continue
            text = _text(cell, date1904)
            if not text:
                continue
            col = int(cell["col"])
            if col not in seen and not _is_number(text):
                seen.add(col)
                continue
            if col in seen:
                bodies[col].append(text)
    return bodies


def _content_column_kind(texts: list[str]) -> str | None:
    """Role of a column from its cells. ``None`` when the column is empty or sparse.

    Numbers are ``value``. Short measure tokens are ``unit``. Free-form text of
    at least 24 characters is ``note``, including when the same text repeats.
    Short tokens never reach ``note``. A header word is not an input here.
    """
    if len(texts) < 2:
        return None
    total = len(texts)
    numeric = sum(1 for text in texts if _is_number(text))
    if numeric >= _MIN_VALUE_ROWS and numeric / total >= _VALUE_SHARE:
        return "value"
    units = sum(1 for text in texts if _is_measure_token(text))
    if units >= 2 and units / total >= _VALUE_SHARE:
        return "unit"
    notes = sum(1 for text in texts if _is_free_text(text))
    if notes >= 2 and notes / total >= _VALUE_SHARE:
        return "note"
    return None


def _is_measure_token(text: str) -> bool:
    """A whole-cell unit token. A unit word inside a longer label is not a measure."""
    if _is_number(text) or _is_free_text(text):
        return False
    return is_unit_text(text)


def _is_free_text(text: str) -> bool:
    """Long prose. A row label with a space is not a note."""
    if _is_number(text) or is_unit_text(text):
        return False
    return " " in text and len(text) >= _NOTE_TEXT_MIN


def _named_column_role(text: str) -> str | None:
    """Index is the one caption that names its role. Other captions stay verbatim."""
    if _is_index_header(text):
        return "index"
    return None


def _is_index_header(text: str) -> bool:
    compact = re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()
    return bool(_INDEX_HEADER.fullmatch(compact))


def _index_value(cell: dict, date1904: bool) -> bool:
    """An index caption only exempts literal, unscaled whole numbers."""
    fmt = (cell.get("number_format") or "").casefold()
    return (
        not cell.get("formula_raw")
        and not cell.get("formula_template")
        and not cell.get("merge_end_col")
        and cell.get("cache_type") not in {"b", "e"}
        and (fmt in {"", "general", "@"} or re.fullmatch("0+", fmt))
        and re.fullmatch(r"\d+(?:\.0+)?", (_text(cell, date1904) or "").strip()) is not None
    )


def _index_section(cell, cells, roles, date1904: bool) -> bool:
    """A standalone title can start in the index column, merged or not."""
    text = _text(cell, date1904) or ""
    return (
        cell.get("cache_type") not in {"b", "e", "d"}
        and not _is_number(text)
        and any(ch.isalpha() for ch in text)
        and not _header_role(text)
        and not any(
            c["col"] != cell["col"]
            and roles.get(c["col"]) != "note"
            and not (roles.get(c["col"]) == "unit" and is_unit_text(_text(c, date1904)))
            and (_text(c, date1904) or c.get("formula_raw") or c.get("formula_template"))
            for c in cells
        )
    )


def _column_caption(
    by_row: dict[int, list[dict]], col: int, date1904: bool
) -> str | None:
    for row_n in sorted(by_row):
        cell = _cell_at(by_row[row_n], col)
        if cell is None or cell.get("hidden"):
            continue
        text = _text(cell, date1904)
        if text and not _is_number(text):
            return text
    return None


def _label_column(
    by_row: dict[int, list[dict]], date1904: bool, roles: dict[int, str]
) -> int | None:
    explicit = [col for col, role in roles.items() if role == "label"]
    if explicit:
        return min(explicit)
    counts: Counter[int] = Counter()
    for cells in by_row.values():
        for cell in sorted(cells, key=lambda item: int(item["col"])):
            if cell.get("hidden"):
                continue
            text = _text(cell, date1904)
            col = int(cell["col"])
            if roles.get(col) in {"value", "unit", "note", "unknown", "index"}:
                continue
            if not text or _is_number(text) or len(text) > _PROSE_MIN:
                continue
            counts[col] += 1
            break
    if not counts:
        return None
    return min(counts, key=lambda col: (-counts[col], col))


def _header_rows(
    by_row: dict[int, list[dict]],
    date1904: bool,
    roles: dict[int, str],
    label_col: int | None = None,
    switches: set[int] | None = None,
) -> tuple[set[int], int]:
    chosen = switches or set()
    hits: list[int] = []
    for row_n in sorted(by_row):
        if row_n in chosen:
            continue
        named = 0
        scenario_names = 0
        numeric_cells = 0
        for cell in by_row[row_n]:
            if cell.get("hidden"):
                continue
            text = _text(cell, date1904)
            if not text:
                continue
            if _is_number(text):
                numeric_cells += 1
                continue
            if _header_role(text):
                named += 1
            elif roles.get(int(cell["col"])) == "value" and not _is_number(text):
                scenario_names += 1
        # A data row can carry several short texts. It is a header only when it
        # has no numbers, the way a scenario-name row does.
        if named >= 1 or (scenario_names >= 2 and numeric_cells == 0):
            hits.append(row_n)
    first = min(by_row)
    if not hits:
        outside = 0
        for cell in by_row[first]:
            if cell.get("hidden"):
                continue
            if label_col is not None and int(cell["col"]) == label_col:
                continue
            text = _text(cell, date1904)
            if text and not _is_number(text):
                outside += 1
        if outside >= 1:
            return {first}, first
        return set(), first
    return set(hits), max(hits)


def _params_data_rows(
    by_row: dict[int, list[dict]],
    date1904: bool,
    label_col: int,
    roles: dict[int, str],
    header_rows: set[int],
    check_table: bool = False,
    switches: set[int] | None = None,
    *,
    indexed: bool = False,
) -> list[LayoutRow]:
    chosen = switches or set()
    out: list[LayoutRow] = []
    section_stack: list[LayoutRow] = []
    for row_n in sorted(by_row):
        if row_n in header_rows:
            continue
        cells = by_row[row_n]
        row_hidden = bool(cells) and all(cell.get("hidden") for cell in cells)
        label_cell = _cell_at(cells, label_col)
        label = _text(label_cell, date1904) if label_cell else _left_text(cells, date1904)
        if not label:
            continue
        if _is_number(label):
            continue
        tagged = _row_cells(cells, roles, label_col, date1904, include_hidden=row_hidden)
        numeric_value = False
        for item in tagged:
            if item.role not in {"value", "unknown"}:
                continue
            cell = _cell_at(cells, item.col)
            text = _text(cell, date1904) if cell else None
            if cell and cell.get("formula_raw"):
                numeric_value = True
                break
            if text and _is_number(text):
                numeric_value = True
                break
        check_row = bool(_CHECK.search(label)) or check_table
        if row_n in chosen:
            kind = "flag"
        elif (
            indexed and not numeric_value
            and any(roles.get(c["col"]) == "index" and _index_value(c, date1904) for c in cells)
            and any(
                roles.get(c["col"]) == "unit" and is_unit_text(_text(c, date1904))
                for c in cells
            )
        ):
            # A missing amount on a coded line must not turn its label
            # into a section title for the following measures.
            kind = "helper" if check_row else "fact"
        elif _is_section_label(label, numeric_value):
            kind = "abstract"
        elif not numeric_value:
            if len(label) >= _PROSE_MIN:
                continue
            kind = "abstract"
        else:
            kind = "helper" if check_row else "fact"
        indent = 1 if kind != "abstract" and section_stack else 0
        if kind == "abstract":
            section_stack = [LayoutRow(row=row_n, label=label.strip(), kind="abstract")]
            indent = 0
        parent_row = section_stack[-1].row if section_stack and kind != "abstract" else None
        item = LayoutRow(
            row=row_n,
            label=label.strip(),
            parent_row=parent_row,
            indent=indent,
            check_row=check_row and kind != "abstract",
            hidden=row_hidden,
            kind=kind,
            section_path=[section_stack[-1].label] if section_stack and kind != "abstract" else [],
            label_col=int(label_cell["col"]) if label_cell else label_col,
            cells=tagged,
        )
        out.append(item)
    return out


def _row_cells(
    cells: list[dict],
    roles: dict[int, str],
    label_col: int,
    date1904: bool,
    *,
    include_hidden: bool = False,
) -> list[RowCell]:
    tagged: list[RowCell] = []
    for cell in cells:
        if cell.get("hidden") and not include_hidden:
            continue
        col = int(cell["col"])
        if col == label_col:
            continue
        role = roles.get(col)
        text = _text(cell, date1904)
        formula = cell.get("formula_raw")
        if role is None:
            if not text and not formula:
                continue
            if text and len(text) >= _PROSE_MIN:
                role = "note"
            elif text and is_unit_text(text):
                role = "unit"
            elif formula or (text and (_is_number(text) or len(text) <= 24)):
                role = "value"
            else:
                continue
        if role == "note" and text and len(text) < 4:
            continue
        tagged.append(RowCell(col=col, role=role))  # type: ignore[arg-type]
    return tagged


def _axis_headers(
    roles: dict[int, str],
    by_row: dict[int, list[dict]],
    date1904: bool,
    header_rows: set[int],
) -> list[AxisHeader]:
    names: dict[int, str] = {}
    for row_n in sorted(header_rows):
        for cell in by_row[row_n]:
            if cell.get("hidden"):
                continue
            col = int(cell["col"])
            text = _text(cell, date1904)
            if not text or _is_number(text):
                continue
            if _header_role(text) in {None, "label"} and roles.get(col) not in {
                "value",
                "unit",
                "note",
                "unknown",
                "index",
                "stub",
            }:
                continue
            names[col] = text
    headers: list[AxisHeader] = []
    for col, role in sorted(roles.items()):
        if role in {"label"}:
            continue
        text = names.get(col)
        if not text:
            if role != "value":
                continue
            text = ""
        headers.append(
            AxisHeader(
                col=col,
                text=text,
                role=role,  # type: ignore[arg-type]
                period_key=role,
            )
        )
    return _separate_value_keys(headers)


def _stub_role(cell: dict, row: int, date1904: bool) -> str | None:
    text = _text(cell, date1904)
    formula = str(cell.get("formula_raw") or "")
    template = str(cell.get("formula_template") or "")
    if _is_same_row_total(formula, template, row):
        return "total"
    if text and (is_unit_text(text) or annotated_unit_caption(text)):
        return "unit"
    if text and is_entry_instruction(text):
        return "note"
    if text and len(text) <= 8 and not _is_number(text) and not formula:
        if any(ch in text for ch in "%£$€₽/"):
            return "unit"
    if formula or (text and _is_number(text)):
        return "value"
    if text and len(text) >= _PROSE_MIN:
        return "note"
    return None


def _is_same_row_total(formula: str, template: str, row: int) -> bool:
    blob = f"{formula} {template}".upper()
    if "SUM(" not in blob:
        return False
    if re.search(rf"SUM\([A-Z]+\${row}:[A-Z]+\${row}\)", formula, re.I):
        return True
    if re.search(rf"SUM\([A-Z]+{row}:[A-Z]+{row}\)", formula, re.I):
        return True
    if "SUM(" in template.upper() and "R[" not in template.upper().replace("RC", "C"):
        return True
    return False


def _active_value_col(edges: list | Path | None, sheet: str) -> int | None:
    from finance_context.formulas.edge_file import iterate_edges

    counts: Counter[int] = Counter()
    prefix = sheet.casefold()
    for edge in iterate_edges(edges):
        target = str(edge.target or "")
        source = str(edge.source or "")
        parsed_t = _parse_sheet_addr(target)
        parsed_s = _parse_sheet_addr(source)
        if parsed_t is None or parsed_s is None:
            continue
        t_sheet, col, _row = parsed_t
        s_sheet, _s_col, _s_row = parsed_s
        if t_sheet.casefold() != prefix:
            continue
        if s_sheet.casefold() == prefix:
            continue
        counts[col] += 1
    if not counts:
        return None
    col, n = counts.most_common(1)[0]
    return col if n >= 2 else None


def _parse_sheet_addr(ref: str) -> tuple[str, int, int] | None:
    if "!" not in ref:
        return None
    sheet, addr = ref.rsplit("!", 1)
    sheet = sheet.strip().strip("'").replace("''", "'")
    addr = addr.split(":")[0].replace("$", "")
    try:
        col, row = parse_addr(addr)
    except ValueError:
        return None
    return sheet, col, row


def _is_check_table(
    by_row: dict[int, list[dict]], header_rows: set[int], date1904: bool
) -> bool:
    for row_n in header_rows:
        for cell in by_row[row_n]:
            text = (_text(cell, date1904) or "").casefold().strip()
            if text in {"check", "result"}:
                return True
    return False


_HEADER_QUALIFIER_WORDS = 2
_HEADER_QUALIFIER_WORD_CHARS = 20


def _header_role(text: str) -> str | None:
    """Header-word hint for a column whose cells do not decide the role.

    An exact normalized caption wins. Otherwise the first word may carry the role
    when at most two short qualifiers follow it (``Комментарии КП``,
    ``Источник информации``, ``Source of information``). The qualifier is not
    classified: ``Значение базовое`` stays a value column and keeps its text.
    A clear content signal ignores this hint.
    """
    folded = text.replace("Ё", "Е").replace("ё", "е")
    n = re.sub(r"[\W_]+", " ", folded.casefold()).strip()
    roles = header_role_map()
    if n in roles:
        return roles[n]
    parts = n.split()
    if len(parts) < 2 or len(parts) > _HEADER_QUALIFIER_WORDS + 1:
        return None
    role = roles.get(parts[0])
    if role is None:
        return None
    tail = parts[1:]
    if any(len(word) > _HEADER_QUALIFIER_WORD_CHARS for word in tail):
        return None
    return role


def _is_section_label(label: str, has_value: bool) -> bool:
    if has_value:
        return False
    stripped = label.strip()
    if re.match(r"^[A-Z]\.\s", stripped) and len(stripped) <= 48:
        return True
    if _CAPS_SECTION.match(stripped) and not _is_number(stripped):
        return True
    if stripped.endswith(":") and len(stripped) <= 40:
        return True
    return stripped.isupper() and len(stripped.split()) <= 8


def _left_text(cells: list[dict], date1904: bool) -> str | None:
    for cell in sorted(cells, key=lambda item: int(item["col"])):
        if cell.get("hidden"):
            continue
        text = _text(cell, date1904)
        if text:
            return text
    return None


def _cell_at(cells: list[dict], col: int) -> dict | None:
    for cell in cells:
        if int(cell["col"]) == col:
            return cell
    return None


def _text(cell: dict | None, date1904: bool) -> str | None:
    if cell is None:
        return None
    return display_cell_text(
        cell.get("cached_value") if cell.get("cached_value") is not None else None,
        cell.get("number_format"),
        date1904=date1904,
    )


def _is_number(text: str) -> bool:
    return parse_number(text) is not None


def _separate_value_keys(headers: list[AxisHeader]) -> list[AxisHeader]:
    """Several value columns need distinct keys. One value column stays ``value``.

    A header the closed list already calls a value (``Значение``, ``Value``)
    keeps ``value``. Any other header takes a slug of its own text, so ``Base``
    and ``Upside``, and ``Базовый`` and ``Стресс``, do not collapse onto one
    observation. The slug keeps Unicode letters. ``ё`` folds to ``е``.
    A slug with no letter is not a name, so the first such column keeps
    ``value`` and a repeated one becomes ``value-<column>``. A repeated name
    becomes ``value-<column>`` too.
    """
    if sum(1 for header in headers if header.role == "value") < 2:
        return headers
    used: set[str] = set()
    separated: list[AxisHeader] = []
    for header in headers:
        if header.role != "value":
            separated.append(header)
            continue
        if _header_role(header.text) == "value":
            key = "value"
        else:
            key = _header_slug(header.text) or "value"
        if key in used:
            key = f"value-{index_to_col(header.col).lower()}"
        used.add(key)
        separated.append(header.model_copy(update={"period_key": key}))
    return separated


def _slug(text: str) -> str:
    """Casefolded header slug. Unicode letters stay. ``ё`` folds to ``е``."""
    parts: list[str] = []
    token: list[str] = []
    for char in text.casefold().replace("ё", "е"):
        if char.isalpha() or "0" <= char <= "9":
            token.append(char)
        elif token:
            parts.append("".join(token))
            token = []
    if token:
        parts.append("".join(token))
    return "-".join(parts)


def _header_slug(text: str) -> str:
    """Slug of a header name. A slug with no letter is not a name."""
    slug = _slug(text)
    if not any(char.isalpha() for char in slug):
        return ""
    return slug
