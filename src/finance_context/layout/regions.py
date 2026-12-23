"""Partition separately labelled report regions before interpreting calendars.

A period-looking token only locates a possible data column; it is NOT an
axis. Calendar and parameter validation run unchanged on the resulting cells.
A gutter alone, or a second ruler under a shared name, does not split a table.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import lru_cache
from itertools import pairwise
from typing import NamedTuple

from finance_context.layout.cells import _is_number, _text
from finance_context.layout.periods import classify_header
from finance_context.layout.rows import (
    _DEFAULT_NAME_HEADERS,
    _caption_role,
    _is_name_header,
    _label_piece,
)
from finance_context.layout.units import is_unit_text


class _Heading(NamedTuple):
    row: int
    start: int
    label: int
    values: tuple[int, ...]


@lru_cache(maxsize=2048)
def _role(text: str) -> str | None:
    return _caption_role(text)


def _named(cell, headers):
    raw = cell.get("cached_value")
    if cell.get("hidden") or cell.get("formula_raw") or cell.get("formula_template"):
        return False
    if not isinstance(raw, str) or not raw or not raw[0].isalpha():
        return False
    return _role(raw) == "label" or _is_name_header(raw, headers)


def _headings(by_row, date1904, name_headers):
    result = []
    for row, cells in by_row.items():
        labels = {int(c["col"]) for c in cells if _named(c, name_headers)}
        # A local name does not have to occur in the configured dictionary:
        # a descriptive stub before an explicit unit heading is structural
        # evidence too. Its aligned data row is checked separately below.
        units = {
            int(c["col"])
            for c in cells
            if isinstance(c.get("cached_value"), str)
            and c.get("cached_value")
            and c["cached_value"][0].isalpha()
            and not c.get("hidden")
            and _role(c["cached_value"]) == "unit"
        }
        if not labels and not units:
            continue
        ordered = sorted((c for c in cells if _populated(c)), key=lambda c: int(c["col"]))
        for left, right in pairwise(ordered):
            if int(right["col"]) in units and int(left["col"]) not in labels:
                raw = left.get("cached_value")
                if (
                    isinstance(raw, str)
                    and raw
                    and raw[0].isalpha()
                    and not left.get("hidden")
                    and _role(raw) is None
                    and not classify_header(raw)
                    and not left.get("formula_raw")
                    and not left.get("formula_template")
                ):
                    labels.add(int(left["col"]))
        start = label = None
        values = []
        previous = None
        for c in ordered:
            col = int(c["col"])
            if col in labels:
                if values:
                    result.append(_Heading(row, start, label, tuple(values)))
                label = start = col
                values = []
                # A unit stub can precede its name; do not give it to its neighbour.
                if previous and _role(_text(previous, date1904) or "") == "unit":
                    start = int(previous["col"])
            elif label is not None and not c.get("hidden"):
                text = _text(c, date1904) or ""
                hit = classify_header(text)
                if (hit and hit.kind == "period") or _role(text) == "value":
                    values.append(col)
            previous = c
        if values:
            result.append(_Heading(row, start, label, tuple(values)))
    return sorted(result)


def _populated(c):
    return (
        c.get("cached_value") not in (None, "") or c.get("formula_raw") or c.get("formula_template")
    )


def _body(header, by_row, rows, end, date1904, *, after=0):
    for i in range(bisect_right(rows, max(header.row, after)), bisect_left(rows, end)):
        r = rows[i]
        cells = by_row[r]
        if not any(int(c["col"]) == header.label and _label_piece(c, date1904) for c in cells):
            continue
        if any(
            int(c["col"]) in header.values
            and (
                c.get("formula_raw")
                or c.get("formula_template")
                or _is_number(_text(c, date1904) or "")
            )
            for c in cells
        ):
            return True
    return False


def _implicit_stubs(head, by_row, rows, end, date1904):
    """A repeated, aligned name–unit–amount tuple can identify a neighbouring
    pane even when its name/units headings were left blank. A calendar gap,
    note or unaccompanied unit does not establish another owner."""
    gaps = {right: (left, right) for left, right in pairwise(head.values) if right - left >= 3}
    if not gaps:
        return [head]
    owners = defaultdict(set)
    for i in range(bisect_right(rows, head.row), bisect_left(rows, end)):
        cells = sorted(by_row[rows[i]], key=lambda c: int(c["col"]))
        by_col = {int(c["col"]): c for c in cells if _populated(c)}
        name = by_col.get(head.label)
        if not name or not _label_piece(name, date1904):
            continue
        for right, (left, _) in gaps.items():
            if left not in by_col or right not in by_col:
                continue
            if not all(
                _is_number(_text(by_col[c], date1904) or "")
                or by_col[c].get("formula_raw")
                or by_col[c].get("formula_template")
                for c in (left, right)
            ):
                continue
            interior = [c for col, c in by_col.items() if left < col < right]
            if len(interior) != 2:
                continue
            stub, unit = interior
            label = _label_piece(stub, date1904)
            if label and not is_unit_text(label) and is_unit_text(_text(unit, date1904)):
                owners[right].add(int(stub["col"]))
    result = []
    start, label, values = head.start, head.label, []
    for col in head.values:
        if len(owners[col]) == 1:
            result.append(_Heading(head.row, start, label, tuple(values)))
            start = label = next(iter(owners[col]))
            values = []
        values.append(col)
    result.append(_Heading(head.row, start, label, tuple(values)))
    return result


def _slices(by_row, headers, cuts, horizontal):
    result = [defaultdict(list) for _ in range(len(cuts) + 1)]
    inherited = [defaultdict(list) for _ in result]
    for r, cells in by_row.items():
        for c in cells:
            pos = int(c["col"]) if horizontal else r
            slot = bisect_right(cuts, pos)
            result[slot][r].append(c)
            if horizontal and _populated(c) and (end := c.get("merge_end_col")):
                # Keep one physical cell. An overlapping heading (or an
                # ambiguous merged data field) must still constrain the
                # neighbouring annual proof without becoming its own fact.
                for other in range(slot + 1, bisect_right(cuts, end) + 1):
                    inherited[other][r].append(c)
    grouped = [[] for _ in result]
    for h in headers:
        grouped[bisect_right(cuts, h.start if horizontal else h.row)].append(h)
    return list(zip(result, grouped, inherited, strict=True))


def report_regions(by_row, date1904, name_headers=None):
    """Sparse coordinate views, preserving source addresses and heading ancestry."""
    heads = _headings(
        by_row, date1904, _DEFAULT_NAME_HEADERS if name_headers is None else name_headers
    )
    if not heads:
        return [(by_row, {})]
    rows = sorted(r for r, cells in by_row.items() if any(_populated(c) for c in cells))
    discovered = []
    header_rows = sorted({h.row for h in heads})
    for h in heads:
        next_header = bisect_right(header_rows, h.row)
        end = header_rows[next_header] if next_header < len(header_rows) else float("inf")
        discovered.extend(_implicit_stubs(h, by_row, rows, end, date1904))
    heads = sorted(discovered)
    if len(heads) < 2:
        return [(by_row, {})]
    # Distinguish truly stacked tables from offset horizontal headers. Only
    # split at a vacant row AFTER an aligned body, not between heading levels.
    row_cuts = []
    for a, b in pairwise(heads):
        if a.row == b.row or (a.start, a.values) == (b.start, b.values):
            continue
        if (a.values[-1] < b.start or b.values[-1] < a.start) and _body(
            a, by_row, rows, float("inf"), date1904, after=b.row
        ):
            continue  # Staggered: the first panel still has its own body below the second header.
        if not _body(b, by_row, rows, float("inf"), date1904):
            continue
        window = rows[bisect_right(rows, a.row - 1) : bisect_right(rows, b.row)]
        for last, following in reversed(list(pairwise(window))):
            if following - last > 1 and _body(a, by_row, rows, last + 1, date1904):
                row_cuts.append(following)
                break
    regions = []
    for band, headers, _ in (
        _slices(by_row, heads, row_cuts, False) if row_cuts else [(by_row, heads, {})]
    ):
        starts = sorted({h.start for h in headers})
        if len(starts) < 2:
            regions.append((band, {}))
            continue
        # Every named pane must have its own aligned values and its ruler
        # must end before the next label. Overlapping rulers cannot prove a seam.
        band_rows = sorted(band)
        cuts = starts[1:]
        if any(
            bisect_right(cuts, h.start) != bisect_right(cuts, h.values[-1])
            or not _body(h, band, band_rows, float("inf"), date1904)
            for h in headers
        ):
            regions.append((band, {}))
            continue
        regions.extend(
            (local, inherited) for local, _, inherited in _slices(band, headers, cuts, True)
        )
    return regions
