"""Partition separately labelled report regions before interpreting calendars.

A period-looking token only locates a possible data column; it is NOT an
axis. Calendar and parameter validation run unchanged on the resulting cells.
A gutter alone, or a second ruler under a shared name, does not split a table.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import lru_cache
from itertools import groupby, islice, pairwise
from typing import NamedTuple

from finance_context.layout.cells import _is_number, _populated, _text
from finance_context.layout.one_time import is_one_time_header
from finance_context.layout.periods import classify_header
from finance_context.layout.row_continuation import (
    _forward_calendar,
    body_name,
    needs_owner_check,
    row_continuation,
)
from finance_context.layout.rows import (
    _DEFAULT_NAME_HEADERS,
    _caption_role,
    _is_name_header,
    _label_piece,
)
from finance_context.layout.units import contract_currency, is_measure_value, is_unit_text


class _Heading(NamedTuple):
    row: int
    start: int
    label: int
    label_end: int
    values: tuple[int, ...]
    declared: bool
    enclosed: bool
    unit_cols: tuple[int, ...]
    caption_row: int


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


def _value_header(c, date1904):
    if c.get("hidden"):
        return False
    text = _text(c, date1904) or ""
    hit = classify_header(text)
    return bool((hit and hit.kind == "period") or _role(text) == "value")


def _caption_candidate(c, date1904):
    raw = c.get("cached_value")
    return (
        not c.get("hidden")
        and not c.get("formula_raw")
        and not c.get("formula_template")
        and isinstance(raw, str)
        and raw[:1].isalpha()
        and _role(raw) is None
        and not contract_currency(raw)
        and not classify_header(_text(c, date1904) or "")
    )


def _captions(cells, name_headers, date1904, enclosed):
    labels = {int(c["col"]) for c in cells if _named(c, name_headers)} | set(enclosed)
    units, scalars, notes = set(), set(), set()
    for cell in cells:
        text = cell.get("cached_value")
        if not isinstance(text, str) or cell.get("hidden"):
            continue
        role = _role(text) if text[:1].isalpha() else None
        if role == "unit":
            units.add(int(cell["col"]))
        elif role == "note":
            notes.add(int(cell["col"]))
        elif is_one_time_header(text):
            scalars.add(int(cell["col"]))
    fields = units | scalars
    if not labels and not fields:
        return []
    ordered = sorted((c for c in cells if _populated(c)), key=lambda c: int(c["col"]))
    # An existing name declaration governs ALL structural fields up to its
    # first value. Do not promote an arbitrary code/project field before
    # Unit to another name. Past a value, a new name–unit stub may begin.
    active_name = False
    # Notes can intervene between the row name and its fields. Skip them
    # only for adjacency; keep the physical cells when bounding the name.
    notes.difference_update(labels)
    for left, right in pairwise(c for c in ordered if int(c["col"]) not in notes):
        col = int(left["col"])
        if col in labels:
            active_name = True
        elif active_name:
            text = _text(left, date1904) or ""
            hit = classify_header(text)
            if (hit and hit.kind == "period") or _role(text) == "value":
                active_name = False
        # With a prior name, One-off is a value field. Without one it
        # can head a category of expenses before Unit. Like other inferred
        # names it must still have named rows with amounts to prove a cut.
        if not active_name and int(right["col"]) in fields:
            if _caption_candidate(left, date1904):
                labels.add(col)
                active_name = True
    groups = []
    for index, c in enumerate(ordered):
        if int(c["col"]) in labels:
            # Keep a leading unit or contract currency with its name even
            # across a note. A note alone cannot move the table boundary.
            preceding = index
            while preceding and int(ordered[preceding - 1]["col"]) in notes:
                preceding -= 1
            if preceding and (
                int(ordered[preceding - 1]["col"]) in units
                or contract_currency(_text(ordered[preceding - 1], date1904) or "")
            ):
                preceding -= 1
            else:
                preceding = index
            groups.append((preceding, index))
    return [
        (ordered[begin : (groups[n + 1][0] if n + 1 < len(groups) else len(ordered))], ordered[idx])
        for n, (begin, idx) in enumerate(groups)
    ]


def _headings(by_row, date1904, name_headers):
    result = []
    pending = {}
    open_panel = False
    previous = None
    enclosures = {}
    for row in sorted(by_row):
        cells = by_row[row]
        if not any(_populated(c) for c in cells):
            continue
        # Stacked header levels: inherit physical stubs from an unfinished
        # neighbouring header, never its values. Occupied cells below them
        # supersede the old captions. A stub beside a completed ruler has
        # its own local whitespace: the neighbour may already have data.
        # Across blank rows only a calendar can complete that open stub.
        defer = open_panel and not any(
            int(c["col"]) >= min(pending) and _populated(c) for c in cells
        )
        if pending and not defer and (
            row == previous + 1 or open_panel and any(
                int(c["col"]) > max(pending) and _value_header(c, date1904) for c in cells
            )
        ):
            joined = dict(pending)
            joined.update((int(c["col"]), c) for c in cells if _populated(c))
            cells = joined.values()
        if not defer:
            pending = {}
            open_panel = False
        # A merged report title can give a bespoke field name its own
        # scope, without any dictionary or unit column. The title must
        # cover the name stub AND a value header, not just a calendar.
        # Only unresolved headers remain active, never earlier data bands.
        by_col = {int(c["col"]): c for c in cells if _populated(c)} if enclosures else {}
        positions = sorted(by_col)
        enclosed = {}
        done = set()
        for start, stop in enclosures.items():
            # The merged title bounds an interval, not a required label
            # coordinate. Leading whitespace/indentation is permitted.
            lo, hi = bisect_left(positions, start), bisect_right(positions, stop)
            domain = [by_col[col] for col in positions[lo:hi]]
            value_cols = {int(c["col"]) for c in domain if _value_header(c, date1904)}
            body = any(
                _is_number(_text(c, date1904) or "") and int(c["col"]) not in value_cols
                for c in domain
            )
            if value_cols or not body:
                # A named measure and its numbers must both lie inside
                # this enclosure. Never use captions in the ruler itself.
                edge = min(value_cols, default=stop + 1)
                stubs = [c for c in domain if int(c["col"]) < edge]
                stub = next((c for c in stubs if _named(c, name_headers)), None)
                if stub is None:
                    # Prefer the local field over an inherited section title
                    # that also spans this ruler.
                    stub = next(
                        (
                            c for c in stubs
                            if (c.get("merge_end_col") or 0) < edge
                            and _caption_candidate(c, date1904)
                        ),
                        None,
                    )
                if stub is not None:
                    col = int(stub["col"])
                    # Overlapping decorative titles do not extend a more
                    # specific inner title across another table.
                    if col not in enclosed or stop - start < enclosed[col][1] - enclosed[col][0]:
                        enclosed[col] = (start, stop)
            if value_cols or body:
                done.add(start)
        for group, label in _captions(cells, name_headers, date1904, enclosed):
            name = int(label["col"])
            fields = [c for c in group if int(c["col"]) > name]
            values = [int(c["col"]) for c in fields if _value_header(c, date1904)]
            if not values:
                if not defer and all(
                    not c.get("formula_raw")
                    and not c.get("formula_template")
                    and not _is_number(_text(c, date1904) or "")
                    for c in group
                ):
                    pending.update((int(c["col"]), c) for c in group)
                    open_panel = bool(
                        result and result[-1].row == row and result[-1].values[-1] < min(pending)
                    )
                continue
            # A name can govern an indented body cell in its own stub
            # area; code/unit/note/value headings delimit that area. Honour
            # a narrower explicit merge: never borrow an unrelated field.
            end = int(fields[0]["col"]) - 1
            end = min(end, label.get("merge_end_col") or end)
            boundary = enclosed.get(name)
            if boundary and not boundary[0] <= name < values[0] <= boundary[1]:
                boundary = None
            result.append(
                _Heading(
                    row,
                    min(int(group[0]["col"]), boundary[0]) if boundary else int(group[0]["col"]),
                    name,
                    max(name, end),
                    tuple(values),
                    _named(label, name_headers),
                    boundary is not None,
                    tuple(
                        int(c["col"])
                        for c in group
                        if int(c["col"]) < values[0] and _role(_text(c, date1904) or "") == "unit"
                    ),
                    int(label["row"]),
                )
            )
        for start in done:
            del enclosures[start]
        for c in by_row[row]:
            stop = c.get("merge_end_col")
            start = int(c["col"])
            if stop and stop > start and isinstance(c.get("cached_value"), str) and _populated(c):
                if (
                    not c.get("hidden")
                    and not c.get("formula_raw")
                    and not _value_header(c, date1904)
                ):
                    enclosures[start] = stop
        if not defer:
            previous = row
    return sorted(result)


def _measure_rows(header, by_row, rows, end, date1904, *, after=0):
    for i in range(bisect_right(rows, max(header.row, after)), bisect_left(rows, end)):
        r = rows[i]
        cells = by_row[r]
        if any(
            int(c["col"]) in header.values
            and (
                c.get("formula_raw")
                or c.get("formula_template")
                or _is_number(_text(c, date1904) or "")
            )
            for c in cells
        ):
            yield r


def _body_rows(header, by_row, rows, end, date1904, *, after=0):
    for r in _measure_rows(header, by_row, rows, end, date1904, after=after):
        if body_name(header, by_row[r], date1904):
            yield r


def _body(header, by_row, rows, end, date1904, *, after=0):
    return next(_body_rows(header, by_row, rows, end, date1904, after=after), None) is not None


def _calendar_stubs(head, captioned, by_row, rows, end, date1904):
    """Find a single row field between two independently usable calendars."""
    periods = {
        col for col in head.values
        if col in captioned
        and (hit := classify_header(_text(captioned[col], date1904) or ""))
        and hit.kind == "period"
    }
    runs = [list(group) for _, group in groupby(sorted(captioned), key=periods.__contains__)]
    for left, gap, right in zip(runs, runs[1:], runs[2:], strict=False):
        if left[0] not in periods or min(len(left), len(right)) < 2:
            continue
        # Notes do not take part in the choice of a name. Multiple other
        # attributes (e.g. supplier and contract currency) are ambiguous.
        fields = [
            col for col in gap if _role(_text(captioned[col], date1904) or "") != "note"
        ]
        if len(fields) != 1:
            continue
        col = fields[0]
        cell = captioned[col]
        if not _caption_candidate(cell, date1904) or is_measure_value(_text(cell, date1904)):
            continue
        probe = head._replace(start=col, label=col, label_end=col, values=tuple(right))
        # A sporadic annotation in a continuing calendar does not define
        # its rows. If periods restart, missing names must not cause a
        # second amount to be silently attached to the original period.
        prior = head._replace(values=tuple(left))
        # A named dimension and a possible calculation field both need
        # the same ownership check for a sparse or a complete body.
        if needs_owner_check(_text(cell, date1904) or "") or not _forward_calendar(
            prior, probe, by_row, date1904
        ):
            if _body(probe, by_row, rows, end, date1904):
                yield right[0], col
            continue
        names = (
            body_name(probe, by_row[row], date1904)
            for row in _measure_rows(probe, by_row, rows, end, date1904)
        )
        if next(names, None) and all(names):
            yield right[0], col


def _implicit_stubs(head, by_row, rows, end, date1904):
    """A local name field can be declared by structure or inferred from the body."""
    gaps = {right: (left, right) for left, right in pairwise(head.values) if right - left >= 2}
    if not gaps:
        return [head]
    captioned = {int(c["col"]): c for c in by_row[head.row] if _populated(c)}
    owners = defaultdict(set)
    for right, col in _calendar_stubs(head, captioned, by_row, rows, end, date1904):
        owners[right].add(col)
    # A genuinely uncaptioned field also needs a unit beside the name.
    for i in range(bisect_right(rows, head.row), bisect_left(rows, end)):
        cells = sorted(by_row[rows[i]], key=lambda c: int(c["col"]))
        by_col = {int(c["col"]): c for c in cells if _populated(c)}
        if not body_name(head, by_col.values(), date1904):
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
            names = []
            saw_unit = False
            for c in interior:
                if is_unit_text(_text(c, date1904)):
                    saw_unit = True
                elif int(c["col"]) not in captioned and _label_piece(c, date1904):
                    names.append(int(c["col"]))
            if saw_unit and len(names) == 1:
                owners[right].add(names[0])
    result = []
    start, label, label_end, values = head.start, head.label, head.label_end, []
    declared, enclosed = head.declared, head.enclosed
    for col in head.values:
        if len(owners[col]) == 1:
            result.append(
                _Heading(
                    head.row,
                    start,
                    label,
                    label_end,
                    tuple(values),
                    declared,
                    enclosed,
                    head.unit_cols if start == head.start else (),
                    head.caption_row,
                )
            )
            start = label = label_end = next(iter(owners[col]))
            declared = enclosed = False
            values = []
        values.append(col)
    result.append(
        _Heading(
            head.row,
            start,
            label,
            label_end,
            tuple(values),
            declared,
            enclosed,
            head.unit_cols if start == head.start else (),
            head.caption_row,
        )
    )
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


def _same_calendar(a, b, by_row, date1904):
    """The same multi-period ruler at the same physical columns.

    This is only a veto on one proposed vertical cut. Existing calendar
    detection still separates changes of grain, new years and side panels.
    Unlike an arbitrary field before Unit, real calendar cells have a
    classified period and identical ordered identities in both sections.
    """
    if len(a.values) < 2 or a.values != b.values:
        return False

    def ruler(h):
        cells = {int(c["col"]): c for c in by_row[h.row]}
        return tuple(
            classify_header(_text(cells[c], date1904) or "") if c in cells else None
            for c in h.values
        )

    left, right = ruler(a), ruler(b)
    return all(x is not None and x.kind == "period" for x in left) and left == right


def _continuous_lane(a, b, by_row, rows, end, date1904):
    """A full-width row cut must not sever any continuing physical lane."""
    if (a.start, a.values) == (b.start, b.values) or _same_calendar(a, b, by_row, date1904):
        return True
    # A compact column of explicitly labelled values within the same stub
    # and old value columns is not a competing owner. Leave admission and
    # the shapes of these rows to the existing report/parameter parsers.
    if a.start != b.start or a.label != b.label or len(b.values) != 1:
        return False
    col = b.values[0]
    if col not in a.values:
        return False
    cells = {int(c["col"]): c for c in by_row[b.row]}
    if col not in cells or _role(_text(cells[col], date1904) or "") != "value":
        return False
    # Two named value rows are an actual list, even under the old ruler.
    # A singleton scalar is not a standalone table (coverage.py).
    body = _body_rows(b, by_row, rows, end, date1904)
    return next(islice(body, 1, 2), None) is None


def _unnamed_amounts(headers, band, rows, date1904):
    """Candidate losses at a cut. A later layout pass may still claim them."""
    for i, h in enumerate(headers):
        if len(h.values) < 2:
            continue
        stop = headers[i + 1].caption_row if i + 1 < len(headers) else float("inf")
        values = set(h.values)
        columns = {
            int(c["col"])
            for c in band[h.row]
            if int(c["col"]) in values
            and (hit := classify_header(_text(c, date1904) or ""))
            and hit.kind == "period"
        }
        if len(columns) < 2:
            continue
        for idx in range(bisect_right(rows, h.row), bisect_left(rows, stop)):
            row = rows[idx]
            if body_name(h, band[row], date1904):
                continue
            for cell in band[row]:
                col = int(cell["col"])
                if col in columns and not cell.get("hidden") and (
                    cell.get("formula_raw")
                    or cell.get("formula_template")
                    or _is_number(_text(cell, date1904) or "")
                ):
                    yield row, col


def report_regions(by_row, date1904, name_headers=None, *, check_ownership=None):
    """Sparse coordinate views, preserving source addresses and heading ancestry."""
    heads = _headings(
        by_row, date1904, _DEFAULT_NAME_HEADERS if name_headers is None else name_headers
    )
    if not heads:
        return [(by_row, {}, {})]
    rows = sorted(r for r, cells in by_row.items() if any(_populated(c) for c in cells))
    discovered = []
    header_rows = sorted({h.row for h in heads})
    for h in heads:
        next_header = bisect_right(header_rows, h.row)
        end = header_rows[next_header] if next_header < len(header_rows) else float("inf")
        discovered.extend(_implicit_stubs(h, by_row, rows, end, date1904))
    heads = sorted(discovered)
    if len(heads) < 2:
        return [(by_row, {}, {})]
    # Distinguish truly stacked tables from offset horizontal headers. Only
    # split at a vacant row AFTER an aligned body, not between heading levels.
    row_cuts = []
    levels = defaultdict(list)
    for h in heads:
        levels[h.row].append(h)
    for n, (above, below) in enumerate(pairwise(levels.values()), start=1):
        # A boundary applies to the whole row, not just the last stub on
        # the upper level and the first on the lower. A neighbouring panel
        # ending earlier does not detach a repeated ruler from its source.
        end = header_rows[n + 1] if n + 1 < len(header_rows) else float("inf")
        if any(_continuous_lane(a, b, by_row, rows, end, date1904) for a in above for b in below):
            continue
        a, b = above[-1], below[0]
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
            regions.append((band, {}, {}))
            continue
        # Prove each boundary independently: one unresolved far-away
        # panel is not a reason to undo a demonstrated boundary elsewhere.
        # Adjacent caption fields without aligned facts are not two owners.
        band_rows = sorted(band)
        groups = defaultdict(list)
        for h in headers:
            groups[h.start].append(h)
        # Region ownership and admissibility of a row are independent. A
        # declared name field with its own ruler establishes a boundary
        # even when its rows have no usable business labels or currencies.
        # Undeclared stubs still need an aligned body; a ruler crossing the
        # candidate seam preserves the original shared header.
        owners = {
            start
            for start, group in groups.items()
            if any(
                h.declared or h.enclosed or _body(h, band, band_rows, float("inf"), date1904)
                for h in group
            )
        }
        cuts = []
        shared = {}
        predecessors = {}
        # An inferred caption without named amounts (e.g. a one-time
        # field after a note) cannot hide the next established owner.
        # Keep every ruler, including unconfirmed ones, in the seam veto.
        for left, right in pairwise(sorted(owners)):
            if any(h.start < right <= h.values[-1] for h in headers):
                continue
            joined = False
            for b in groups[right]:
                for a in groups[left]:
                    previous = predecessors.get(a, ())
                    if row_continuation(a, b, band, band_rows, date1904, previous=previous):
                        predecessors[b] = (*previous, a)
                        shared[b.row, b.values[0]] = (a.row, a.values[0])
                        joined = True
            if not joined:
                cuts.append(right)
                if check_ownership is not None:
                    check_ownership.update(
                        _unnamed_amounts(groups[right], band, band_rows, date1904)
                    )
        if cuts:
            regions.extend(
                (local, inherited, shared)
                for local, _, inherited in _slices(band, headers, cuts, True)
            )
        else:
            regions.append((band, {}, shared))
    return regions
