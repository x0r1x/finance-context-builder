"""Propose physical rulers and labelled series inside a caller's read window.

This is an autonomous consumer of B05. A window is a search budget, not a
table boundary or proof of coverage. The index and workbook epoch must come
from one snapshot. No use of an expected axis, value, owner or measure.
"""

from collections.abc import Iterator
from dataclasses import dataclass, replace

from finance_context.excel.a1 import format_addr, in_grid, parse_addr
from finance_context.layout.cell_index import PhysicalCellIndex, Position
from finance_context.layout.local_axes import LocalPoint, _anchor, _period, local_axes

_MAX_WINDOW_CELLS = 262_144
_VALUE_KINDS = {"number", "zero", "error", "uncached_formula"}


@dataclass(frozen=True, slots=True)
class AxisProposal:
    periods: str
    label: str
    group_line: int | None
    transposed: bool
    points: tuple[LocalPoint, ...]


@dataclass(frozen=True, slots=True)
class AxisSearch:
    window: str
    proposals: tuple[AxisProposal, ...]
    unread: tuple[str, ...]
    issues: tuple[str, ...]


def _caption(cell: Position) -> bool:
    return cell.kind == "text" and bool((cell.cached_value or "").strip())


class _Scan:
    """Use the same geometry in either direction. Places advance along time."""

    def __init__(
        self,
        index: PhysicalCellIndex,
        places: range,
        lines: range,
        transposed: bool,
        date1904: bool | None,
    ):
        self.index = index
        self.places = places
        self.lines = lines
        self.transposed = transposed
        self.date1904 = date1904
        self.unread: list[str] = []
        self.issues: set[str] = set()

    def addr(self, place: int, line: int) -> str:
        return format_addr(line, place) if self.transposed else format_addr(place, line)

    def cell(self, place: int, line: int) -> Position:
        return _anchor(self.index, self.index.at(self.addr(place, line)))

    def line_of(self, cell: Position) -> int:
        return cell.location.col if self.transposed else cell.location.row

    def rulers(self, line: int) -> Iterator[tuple[range, int]]:
        """Return the extent and the number of physically supported period sites."""
        first = last = None
        keys = set()
        support = 0
        for place in self.places:
            addr = self.addr(place, line)
            site = self.index.at(addr)
            if not self.transposed and site.kind == "unread":
                self.unread.append(addr)
            header = _anchor(self.index, site)
            if self.line_of(header) == line:
                key, issue = _period(header, self.date1904)
                if issue in {"unknown_date_system", "invalid_date"}:
                    self.issues.add(issue)
                if key or header.kind == "date":
                    if last and place > last + 1 and self.separator(line, last, place):
                        if len(keys) >= 2:
                            yield range(first, last + 1), support
                        first = None
                        keys.clear()
                        support = 0
                    first = first or place
                    last = place
                    if key:
                        keys.add(key)
                        support += 1
                    continue
                if header.kind in {"unread", "empty"}:
                    continue
            # A merge crossing the line is not another calendar anchor.
            if len(keys) >= 2:
                yield range(first, last + 1), support
            first = last = None
            keys.clear()
            support = 0
        if len(keys) >= 2:
            yield range(first, last + 1), support

    def separator(self, ruler: int, left: int, right: int) -> bool:
        # Inspect the body, skipping subheadings and continuations of
        # merged years. A missing period above a value is still a slot.
        for line in range(ruler + 1, self.lines.stop):
            edge = self.cell(right, line)
            if self.line_of(edge) != line or _caption(edge):
                continue
            gap = [self.cell(p, line) for p in range(left + 1, right)]
            if any(_caption(c) for c in gap):
                return True
            if any(c.kind in _VALUE_KINDS for c in gap):
                return False
            if edge.kind in _VALUE_KINDS:
                # A gutter may include an unread label. Do not borrow
                # one from across it, even if the adjacent value is blank.
                return True
        return False

    def banner(self, ruler: int, places: range) -> int | None:
        for line in range(ruler - 1, self.lines.start - 1, -1):
            cells = [self.cell(p, line) for p in places]
            if any(_period(c, self.date1904)[0] for c in cells):
                break
            if any(_caption(c) for c in cells):
                return line
            if all(c.kind in _VALUE_KINDS for c in cells):
                break
        return None

    def stub(self, line: int, first: int, ruler: int) -> int | None:
        # A local label can be separated from the data by a unit or
        # whitespace. Do not borrow one across values or unread cells.
        stub = None
        for p in range(first - 1, self.places.start - 1, -1):
            if _period(self.cell(p, ruler), self.date1904)[0]:
                break
            cell = self.cell(p, line)
            if _caption(cell):
                stub = p
            elif cell.kind != "empty" or stub is not None:
                break
        return stub

    def group_paths(self, ruler: int, group: int | None, places: range) -> dict[int, str]:
        # Every series below this ruler has the same intervening strip.
        issues = {}
        if group is not None:
            for place in places:
                for line in range(group + 1, ruler):
                    kind = self.cell(place, line).kind
                    if kind != "empty":
                        issues[place] = "unread_group_path" if kind == "unread" else "blocked_group"
                        break
        return issues

    def series(
        self, ruler: int, places: range, amounts: set[str]
    ) -> Iterator[AxisProposal]:
        group = self.banner(ruler, places)
        started = False
        paths = self.group_paths(ruler, group, places)
        for line in range(ruler + 1, self.lines.stop):
            cells = [self.cell(p, line) for p in places]
            if all(self.line_of(c) == ruler for c in cells):
                continue
            if all(c.kind in {"empty", "unread"} for c in cells):
                if started:
                    break
                continue
            # A few amounts can spell years. A replacement calendar
            # must explain the numeric strip, not just a prefix of it.
            fresh = [c for c in cells if self.line_of(c) == line]
            calendar = {
                c.location.addr: key for c in fresh if (key := _period(c, self.date1904)[0])
            }
            if len(set(calendar.values())) >= 2 and all(
                c.location.addr in calendar or c.kind not in _VALUE_KINDS for c in fresh
            ):
                break
            if not any(c.kind in _VALUE_KINDS for c in fresh):
                if not started and any(_caption(c) for c in fresh):
                    group = line
                    paths = {}
                continue
            # Even a missing row label must not turn the amounts into
            # another header if this table has a labelled neighbour.
            amounts.update(calendar)
            # A partially read leading header still has a place when
            # the body establishes its extent, but no inferred period.
            first = places.start
            while (
                first > self.places.start
                and self.cell(first - 1, ruler).kind == "unread"
                and self.cell(first - 1, line).kind in _VALUE_KINDS
            ):
                first -= 1
            last = places.stop
            while (
                last < self.places.stop
                and self.cell(last, ruler).kind == "unread"
                and self.cell(last, line).kind in _VALUE_KINDS
            ):
                last += 1
            stub = self.stub(line, first, ruler)
            if stub is None:
                self.issues.add("missing_series_label")
                continue
            if last == self.places.stop:
                self.issues.add("ruler_at_window_edge")
            extent = range(first, last)
            started = True
            # A local stub embedded in the row starts a distinct series.
            # Keep the original slot numbers on the common physical ruler.
            periods = f"{self.addr(first, ruler)}:{self.addr(last - 1, ruler)}"
            points = local_axes(
                self.index,
                periods=periods,
                labels=self.addr(stub, line),
                group_line=group,
                transposed=self.transposed,
                date1904=self.date1904,
            )
            label = self.cell(stub, line)
            series = []
            for p, point in zip(extent, points, strict=True):
                if _caption(point.position) and point.slot == 0 and p != first:
                    if series:
                        yield AxisProposal(
                            periods, label.location.addr, group, self.transposed, tuple(series)
                        )
                    label = point.position
                    series = []
                    continue
                if p in paths:
                    point = replace(point, issues=(*point.issues, paths[p]))
                series.append(replace(point, label=label))
            if series:
                yield AxisProposal(
                    periods, label.location.addr, group, self.transposed, tuple(series)
                )


def discover_local_axes(
    index: PhysicalCellIndex,
    *,
    window: str,
    date1904: bool | None = None,
) -> AxisSearch:
    """Scan a bounded rectangle, returning alternatives before owner selection.

    Requires two distinct calendar keys and a labelled line with value evidence.
    Prefer a supported ruler over a shorter fragment of its own values. Ties
    remain candidates. An unmerged caption covers only its physical position.
    The index supplies hidden cells, merge anchors and coverage of empty sites.
    For serial dates, pass the workbook's date1904 flag. A larger window than
    262144 positions needs smaller overlapping reads on the same snapshot.
    Missing coverage must be expanded on the same snapshot before treating the
    proposal set as exhaustive. There is no inferred sheet-wide completeness.
    """
    start, _, end = window.partition(":")
    left, top = parse_addr(start)
    right, bottom = parse_addr(end)
    if not (in_grid(left, top) and in_grid(right, bottom) and left <= right and top <= bottom):
        raise ValueError(window)
    cols, rows = range(left, right + 1), range(top, bottom + 1)
    if len(cols) * len(rows) > _MAX_WINDOW_CELLS:
        return AxisSearch(window, (), (), ("window_too_large",))
    scans = [_Scan(index, cols, rows, False, date1904), _Scan(index, rows, cols, True, date1904)]
    candidates = [
        (scan, ruler, span, count)
        for scan in scans
        for ruler in scan.lines
        for span, count in scan.rulers(ruler)
    ]
    # A short calendar fragment inside a stronger labelled table can form
    # a spurious ruler in either direction. Compare both orientations before
    # assigning roles. Equal support leaves alternatives for the caller.
    body = {}
    accepted = {}
    for i in sorted(range(len(candidates)), key=lambda i: -candidates[i][3]):
        scan, ruler, span, count = candidates[i]
        if any(body.get(scan.addr(p, ruler), 0) > count for p in span):
            continue
        amounts = set()
        found = list(scan.series(ruler, span, amounts))
        if found:
            accepted[i] = found
            for addr in amounts:
                body.setdefault(addr, count)
    proposals = [item for i in sorted(accepted) for item in accepted[i]]
    unread = tuple(scans[0].unread)
    issues = scans[0].issues | scans[1].issues
    if unread:
        issues.add("incomplete_window")
    if not proposals:
        issues.add("no_supported_ruler")
    return AxisSearch(window, tuple(proposals), unread, tuple(sorted(issues)))
