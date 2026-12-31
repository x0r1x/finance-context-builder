"""Local period and series candidates for a bounded physical table.

The caller supplies the extent of a ruler and the series labels, never a list
of observed numbers. A parallel group line can hold banners or subheadings.
Everything else comes from PhysicalCellIndex, including gaps and merge spans.
A point is a candidate for this region. Its original owners remain available
to the caller, including alternatives from other regions. No measure is chosen.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from finance_context.excel.a1 import format_addr, in_grid, parse_addr
from finance_context.excel.dates import serial_to_date
from finance_context.layout.cell_index import Location, PhysicalCellIndex, Position
from finance_context.layout.models import is_series_column
from finance_context.layout.periods import classify_header, is_calendar_hit


@dataclass(frozen=True, slots=True)
class LocalPoint:
    """One physical intersection. Offsets count hidden and blank places too.

    offset is relative to the supplied ruler, slot to the local axis start.
    Both are zero-based. A missing slot does not erase the physical position.
    header, label and group retain their actual anchor text and geometry.
    group is a candidate heading, including when its text is a note or quote.
    It never adds to position.owners or to any candidate's unit evidence.
    """

    position: Position
    label: Position
    header: Position
    group: Position | None
    period_key: str | None
    axis_start: Location | None
    slot: int | None
    offset: int
    issues: tuple[str, ...]


def _line(ref: str, vertical: bool) -> tuple[int, range]:
    start, separator, end = ref.partition(":")
    first, last = parse_addr(start), parse_addr(end if separator else start)
    if not in_grid(*first) or not in_grid(*last):
        raise ValueError(ref)
    low, line = first[::-1] if vertical else first
    high, other = last[::-1] if vertical else last
    if line != other or high < low:
        raise ValueError(ref)
    return line, range(low, high + 1)


def _anchor(index: PhysicalCellIndex, cell: Position) -> Position:
    if ref := cell.location.merge:
        addr = ref.partition(":")[0]
        if addr != cell.location.addr:
            return index.at(addr)
    return cell


def _problem(cell: Position, role: str) -> str | None:
    if cell.kind == "unread":
        return f"unread_{role}"
    if cell.kind == "uncached_formula":
        return f"uncached_{role}"
    if cell.kind == "empty":
        return f"missing_{role}"
    if cell.kind == "error":
        return f"error_{role}"
    if not (cell.cached_value or "").strip():
        return f"empty_text_{role}"
    return None


def _period(header: Position, date1904: bool | None) -> tuple[str | None, str | None]:
    if problem := _problem(header, "period"):
        return None, problem
    # A serial can look exactly like a four-digit year, even in a saved axis.
    if header.kind == "date":
        raw = header.cached_value or ""
        if header.cache_type == "d":
            try:
                day = date.fromisoformat(raw.partition("T")[0])
            except ValueError:
                return None, "invalid_date"
        elif date1904 is None:
            return None, "unknown_date_system"
        else:
            day = serial_to_date(raw, date1904=date1904)
        if day is None:
            return None, "invalid_date"
        return day.isoformat(), None
    # Only a projection attached to this physical header may contribute a key.
    # Keep full Layout keys (including variants and composed dates).
    keys = {
        axis.period_key for axis in header.axes
        if axis.period_key and is_series_column(axis.role, axis.period_key)
    }
    if len(keys) > 1:
        return None, "ambiguous_period"
    if keys:
        return next(iter(keys)), None
    if any(axis.period_key for axis in header.axes):
        return None, "non_period"
    # A year above several subcolumns may only have produced a params block.
    # Its visible anchor still supplies the year, even with no projected slot.
    hit = classify_header(header.cached_value)
    if hit and is_calendar_hit(hit):
        return hit.period_key, None
    return None, "unknown_period"


def _absent(header: Position, group: Position | None, value: Position) -> bool:
    """A verified gap with no physical or projected slot, unlike an empty value."""
    return (
        header.kind == value.kind == "empty"
        and not (header.axes or value.owners or header.location.merge or value.location.merge)
        and (group is None or (group.kind == "empty" and not group.location.merge))
    )


def _banner(group: Position | None, transposed: bool) -> str | None:
    """Only a span along the ruler can partition its places."""
    if group and (ref := group.location.merge):
        start, end = ref.split(":")
        dim = int(transposed)
        if parse_addr(start)[dim] != parse_addr(end)[dim]:
            return ref
    return None


@dataclass(slots=True)
class _Run:
    """Track geometry separately from the availability of a period's text."""

    start: Location | None = None
    first: int = 0
    previous_id: str | None = None
    span: str | None = None
    opening: tuple[str, str] | None = None
    previous: str | None = None

    def advance(
        self, offset: int, site: Location, header: Position, span: str | None,
        problem: str | None, key: str | None, following: str | None,
    ) -> str | None:
        ids = {a.axis_id for a in header.axes if a.period_key}
        # IDs may recur on distant rulers. Only transitions on this line
        # delimit local axes. A new merged banner can also split a ruler.
        changed = ids and self.previous_id is not None and self.previous_id not in ids
        # A hidden edge can remove all Layout IDs. Require two distinct
        # consecutive keys to restart, not a lone return or paired subcolumns.
        pair = (key, following) if key and following and key != following else None
        repeated = pair and pair == self.opening and self.previous != key
        if offset == 0 or span != self.span or changed or repeated:
            self.start, self.first = site, offset
            self.opening = pair
        self.previous = key
        self.span = span
        if len(ids) > 1:
            self.start = self.previous_id = None
            return problem or "ambiguous_axis"
        if ids:
            self.previous_id, = ids
        elif problem:
            # No evidence of continuity through this place. Keep the global
            # offset, and wait for an independently established local start.
            self.start = None
        if self.start is None:
            return problem or "unknown_start"
        return problem


def local_axes(
    index: PhysicalCellIndex, *, periods: str, labels: str, group_line: int | None = None,
    transposed: bool = False, date1904: bool | None = None,
) -> Iterator[LocalPoint]:
    """Walk each series in sheet order without expanding the sheet or its merges.

    periods and labels are perpendicular A1 ranges of the full local region,
    independent of which cells were read. group_line is a one-based row number
    parallel to periods (column number for transposed tables). For example,
    periods="C4:L4", labels="B6:B8", group_line=5 describes three series
    across ten places. Never pass the clipped window as the ruler extent.
    """
    ruler, places = _line(periods, transposed)
    stub, lines = _line(labels, not transposed)
    if stub in places or ruler in lines:
        raise ValueError("The ruler and labels must be outside the body")
    if group_line is not None:
        valid = in_grid(group_line, 1) if transposed else in_grid(1, group_line)
        if not valid or group_line in lines or group_line == ruler:
            raise ValueError("The group line must be distinct from the ruler and body")

    def read(place: int, line: int) -> Position:
        addr = format_addr(line, place) if transposed else format_addr(place, line)
        return index.at(addr)

    # Keep a one-place lookahead. In particular, do not materialize every
    # intersection of a large region just to recognize a repeated calendar.
    def headings():
        for place in places:
            site = read(place, ruler)
            header = _anchor(index, site)
            yield site, header, *_period(header, date1904)

    for line in lines:
        label = _anchor(index, read(stub, line))
        run = _Run()
        heads = headings()
        current = next(heads)
        for offset, place in enumerate(places):
            site, header, key, problem = current
            current = next(heads, None)
            group = _anchor(index, read(place, group_line)) if group_line else None
            position = read(place, line)
            problem = run.advance(
                offset, site.location, header, _banner(group, transposed), problem, key,
                current[2] if current else None,
            )
            if _absent(header, group, position):
                problem = "absent_slot"
            issues = (
                problem,
                _problem(label, "label"),
                _problem(group, "group") if group else None,
                _problem(position, "value") if position.kind != "empty" else None,
            )
            yield LocalPoint(
                position=position, label=label, header=header, group=group, period_key=key,
                axis_start=None if problem else run.start,
                slot=None if problem else offset - run.first,
                offset=offset, issues=tuple(reason for reason in issues if reason),
            )
