"""Positive structural evidence for a shared row across scenario bands.

A single reference is not ownership. The first value in every affected row
must be derived from that same row of the other ruler; every subsequent value
must be rooted there too. Do not reinterpret an explicit second measure stub.
"""

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.formulas_shape import _ast_for
from finance_context.layout.rows import _label_piece
from finance_context.layout.units import is_unit_text


def _direct_columns(node, sheet, row):
    """Only direct, same-sheet same-row references in ordinary arithmetic."""
    if not node:
        return None
    cols = set()
    stack = [node]
    while stack:
        n = stack.pop()
        op = n.get("op")
        if op == "ref":
            if n.get("external") or (n.get("sheet") or sheet) != sheet or n["row"] != row:
                return None
            cols.add(n["col"])
        elif op == "bin" and n.get("kind") in {"+", "-", "*", "/", "^"}:
            stack.extend((n["left"], n["right"]))
        elif op in {"percent", "unary"}:
            stack.append(n["expr"])
        elif op != "num":
            return None
    return cols


def body_name(header, cells, date1904):
    """Use the whole local name span, including indented labels."""
    for cell in cells:
        if cell.get("hidden") or not header.label <= int(cell["col"]) <= header.label_end:
            continue
        label = _label_piece(cell, date1904)
        if label and not is_unit_text(label):
            return label
    return None


def formula_continuation(left, right, band, rows, date1904):
    """Prove continuity only if no independent measurement schema contradicts it."""
    from finance_context.context.measure import parse_measure

    # A conversion or ratio is a dependency, not a continuation of the
    # source measure. A real measurement unit field belongs to this local
    # table; an auxiliary text/currency attribute does not define its units.
    if right.unit_cols:
        return False
    if not left.declared or left.row != right.row or not (right.declared or right.enclosed):
        return False
    # A parent report above both local headings is supporting evidence;
    # arbitrary cross-table dependencies in unrelated tables are not enough.
    if not any(
        not c.get("hidden")
        and isinstance(c.get("cached_value"), str)
        and int(c["col"]) <= left.label
        and (c.get("merge_end_col") or 0) >= right.values[-1]
        for r in rows
        if r < right.row
        for c in band[r]
    ):
        return False
    for r in rows:
        if r >= right.row:
            break
        for c in band[r]:
            start, end = int(c["col"]), c.get("merge_end_col") or 0
            if right.start <= start <= right.label and end >= right.values[-1]:
                title = c.get("cached_value")
                if isinstance(title, str) and parse_measure(label=title).unit:
                    return False
    seen_names = set()
    for r in rows:
        if r <= right.row:
            continue
        by_col = {int(c["col"]): c for c in band[r] if not c.get("hidden")}
        amounts = [
            c
            for col in right.values
            if (c := by_col.get(col))
            and (
                c.get("formula_raw")
                or c.get("formula_template")
                or _is_number(_text(c, date1904) or "")
            )
        ]
        if not amounts:
            continue
        # A repeated name caption can be an empty stub on the next page.
        # Once it names a measured row, even a direct same-row reference
        # expresses a dependency between two independently named measures.
        if right.declared and body_name(right, band[r], date1904):
            return False
        name = body_name(left, band[r], date1904)
        if not name:
            return False  # A standalone body row is evidence for another table.
        rooted = {
            col
            for col in left.values
            if (c := by_col.get(col))
            and (
                c.get("formula_raw")
                or c.get("formula_template")
                or _is_number(_text(c, date1904) or "")
            )
        }
        # Also honour units explicitly declared in the receiving cells'
        # numeric formats or in their own report title (even without Unit).
        # Never infer measure from an arbitrary supplier/contract attribute.
        left_units = [
            str(by_col[c]["cached_value"])
            for c in left.unit_cols
            if c in by_col and by_col[c].get("cached_value")
        ]
        source_unit = parse_measure(
            unit_text=left_units[0] if len(left_units) == 1 else None,
            number_formats=[str(by_col[c].get("number_format") or "") for c in rooted],
        )
        for c in amounts:
            local = parse_measure(number_formats=[str(c.get("number_format") or "")])
            if any(
                getattr(local, k)
                and getattr(source_unit, k)
                and getattr(local, k) != getattr(source_unit, k)
                for k in ("unit", "currency", "per", "scale")
            ):
                return False
            if not c.get("formula_raw") and not c.get("ast_json"):
                return False
            sheet = c["sheet"]
            refs = _direct_columns(_ast_for(c, sheet), sheet, r)
            if not refs or not refs <= rooted:
                return False
            rooted.add(int(c["col"]))
        seen_names.add(name)
    return len(seen_names) > 1
