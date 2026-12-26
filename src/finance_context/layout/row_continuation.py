"""Identify the owner of amounts under a second calendar.

An empty repeated name field can continue aligned rows with typed amounts.
A populated scenario annotation needs stronger proof: a common parent and
a formula chain back to the same source row.
"""

import re
from itertools import pairwise

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.format_words import searcher
from finance_context.layout.formulas_shape import _ast_for
from finance_context.layout.periods import calendar_position, classify_header
from finance_context.layout.rows import _label_piece
from finance_context.layout.units import (
    contract_currency,
    is_measure_value,
    is_unit_text,
    names_currency,
)

_SCENARIO = searcher(
    (
        "сценарий",
        "прогноз",
        "план",
        "вариант",
        "scenario",
        "projection",
        "forecast",
        "case",
    )
)
_PARTY = searcher(
    (
        "контрагент",
        "поставщик",
        "подрядчик",
        "counterparty",
        "counterparties",
        "supplier",
        "vendor",
        "contractor",
    )
)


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
        elif op == "func" and n["name"].casefold() == "sum" and n["args"]:
            # SUM of explicit operands is addition. Every term still has
            # to pass the same row, sheet and dependency checks.
            stack.extend(n["args"])
        elif op in {"percent", "unary"}:
            stack.append(n["expr"])
        elif op != "num":
            return None
    return cols


def body_name(header, cells, date1904):
    """Use the whole local name span, including indented labels."""
    for cell in cells:
        if cell.get("hidden") or not header.start <= int(cell["col"]) <= header.label_end:
            continue
        label = _label_piece(cell, date1904)
        if label and not is_unit_text(label):
            return label
    return None


def _party_field(text):
    # The party must be the subject of the field. A measure BY party
    # ("Резерв по поставщикам", "Supplier fees") names a different row.
    words = [w for w in re.findall(r"[^\W\d_]+", text.casefold()) if w != "the"]
    for i, word in enumerate(words):
        if not _PARTY.search(word):
            continue
        if word.isascii():
            return words[i + 1 :] in ([], ["name"]) and (not i or words[:i] == ["name", "of"])
        return i == 0 or words[:i] in (["наименование"], ["название"], ["предприятие"])
    return False


def _contract_attributes(header, band, date1904, titles):
    """Only a scenario can treat a supplier and contract currency as annotations.

    A settlement schedule denominated in the contract currency is a separate
    measure, even if calculated from this row of the expense schedule.
    """
    if not header.enclosed or not any(_SCENARIO.search(t) for t in titles):
        return set()
    # A currency named by the table itself (settlement, supplier, contract,
    # etc.) makes the local denomination material to the amount.
    if any(names_currency(t) for t in titles):
        return set()
    captions = {
        int(c["col"]): (_text(c, date1904) or "").strip().casefold()
        for r in range(header.caption_row, header.row + 1)
        for c in band.get(r, ())
        if header.start <= int(c["col"]) < header.values[0] and not c.get("hidden")
    }
    if not _party_field(captions.get(header.label, "")):
        return set()
    return {col for col, text in captions.items() if contract_currency(text)}


def _forward_calendar(left, right, band, date1904):
    """Require ordered, disjoint calendar keys of the same grain, allowing gaps."""
    positions = []
    for h in (left, right):
        cells = {int(c["col"]): c for c in band[h.row]}
        for col in h.values:
            hit = classify_header(_text(cells[col], date1904) or "")
            position = calendar_position(hit.period_key) if hit and hit.kind == "period" else None
            if position is None:
                return False
            positions.append(position)
    return all(a[0] == b[0] and a[1] < b[1] for a, b in pairwise(positions))


def _header_band(left, right, band, rows):
    # Two offset captions may still precede one body. A populated amount
    # under the earlier ruler proves that its own body has already begun.
    early, late = sorted((left, right), key=lambda h: h.row)
    return not any(
        int(c["col"]) in early.values
        and (
            c.get("cached_value") not in (None, "")
            or c.get("formula_raw")
            or c.get("formula_template")
        )
        for r in rows
        if early.row < r <= late.row
        for c in band[r]
    )


def row_continuation(left, right, band, rows, date1904, *, previous=()):
    """Prove continuity only if no independent measurement schema contradicts it."""
    from finance_context.context.measure import parse_measure

    # A conversion or ratio is a dependency, not a continuation of the
    # source measure. A real measurement unit field belongs to this local
    # table; an auxiliary text/currency attribute does not define its units.
    # The immediate neighbour establishes adjacency and calendar order.
    # The first band retains the row name and unit across repeated stubs.
    owner = previous[0] if previous else left
    if right.unit_cols:
        return False
    if not left.declared or not (right.declared or right.enclosed):
        return False
    if not _header_band(left, right, band, rows) or not _forward_calendar(
        left, right, band, date1904
    ):
        return False
    titles = []
    for r in rows:
        if r >= right.row:
            break
        for c in band[r]:
            start, end = int(c["col"]), c.get("merge_end_col") or int(c["col"])
            # Above the local field, an unmerged unit caption can govern
            # the whole panel. A common title starting to the left cannot.
            if right.start <= start <= right.values[-1] and (
                r < right.caption_row or end >= right.values[0]
            ):
                title = c.get("cached_value")
                if isinstance(title, str) and not c.get("hidden"):
                    titles.append(title)
    attributes = _contract_attributes(right, band, date1904, titles)
    # For an ordinary repeated stub the evidence is in the body. A
    # separate local title or a bespoke field needs the stronger proof.
    aligned = right.declared and not attributes and (
        not right.enclosed or any(_SCENARIO.search(t) for t in titles)
    )
    if not aligned and not any(
        not c.get("hidden")
        and isinstance(c.get("cached_value"), str)
        and int(c["col"]) <= owner.label
        and (c.get("merge_end_col") or 0) >= right.values[-1]
        for r in rows
        if r < min(left.caption_row, right.caption_row)
        for c in band[r]
    ):
        return False
    measures = [parse_measure(label=t) for t in titles]
    if not attributes and any(m.unit for m in measures):
        return False
    seen_names = set()
    for r in rows:
        if r <= max(left.row, right.row):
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
        local_name = body_name(right, band[r], date1904)
        if local_name and not attributes:
            return False
        # A caption does not turn currency or scale into neutral metadata.
        # Only a scoped contract currency can belong to the counterparty.
        party_seen = False
        for col, c in by_col.items():
            if not right.start <= col < right.values[0]:
                continue
            text = _text(c, date1904)
            if col in attributes and local_name and text:
                currency = parse_measure(unit_text=text)
                if currency.unit != "money" or currency.scale != "unit" or not is_unit_text(text):
                    return False
            elif is_measure_value(text):
                return False
            elif attributes and _label_piece(c, date1904):
                # Allow indentation within the named field, but not a
                # second populated field alongside the party.
                if party_seen or not right.label <= col <= right.label_end:
                    return False
                party_seen = True
        name = body_name(owner, band[r], date1904)
        if not name:
            return False  # A standalone body row is evidence for another table.
        rooted = {
            col
            for panel in (*previous, left)
            for col in panel.values
            if (c := by_col.get(col))
            and (
                c.get("formula_raw")
                or c.get("formula_template")
                or _is_number(_text(c, date1904) or "")
            )
        }
        if rooted.isdisjoint(owner.values):
            return False
        # Also honour units explicitly declared in the receiving cells'
        # numeric formats or in their own report title (even without Unit).
        # Never infer measure from an arbitrary supplier/contract attribute.
        left_units = [
            str(by_col[c]["cached_value"])
            for c in owner.unit_cols
            if c in by_col and by_col[c].get("cached_value")
        ]
        source_unit = parse_measure(
            unit_text=left_units[0] if len(left_units) == 1 else None,
            number_formats=[str(by_col[c].get("number_format") or "") for c in rooted],
        )
        if any(
            getattr(m, k) and getattr(m, k) != getattr(source_unit, k)
            for m in measures
            for k in ("unit", "currency", "per", "scale")
        ):
            return False
        for c in amounts:
            local = parse_measure(number_formats=[str(c.get("number_format") or "")])
            if any(
                getattr(local, k)
                and getattr(source_unit, k)
                and getattr(local, k) != getattr(source_unit, k)
                for k in ("unit", "currency", "per", "scale")
            ):
                return False
            # A typed forecast can itself feed later periods. A cached
            # formula still has to belong to this row, even in a mixed run.
            if c.get("formula_raw") or c.get("formula_template") or c.get("ast_json"):
                sheet = c["sheet"]
                refs = _direct_columns(_ast_for(c, sheet), sheet, r)
                if not refs or not refs <= rooted:
                    return False
            elif not aligned:
                return False
            rooted.add(int(c["col"]))
        seen_names.add(name)
    return bool(seen_names) if aligned else len(seen_names) > 1
