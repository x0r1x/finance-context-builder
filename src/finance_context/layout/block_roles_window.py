"""Supplement a sparse layout with candidates from a physical window."""

from __future__ import annotations

from dataclasses import replace

from finance_context.layout.block_roles_text import field, text_role
from finance_context.layout.cell_index import AxisSlot, Candidate, Position


def year(pos: Position) -> str | None:
    value = (pos.cached_value or "").strip()
    if (
        pos.kind in {"number", "text"}
        and len(value) == 4
        and value.isdecimal()
        and int(value) >= 1900
    ):
        return value
    return None


def _missing_last(ruler: list[Position]) -> bool:
    years = [year(p) for p in ruler]
    if None in years or years[0] not in years[1:]:
        return False
    width = years.index(years[0], 1)
    return width > 1 and (len(years) + 1) % width == 0 and years[width:] == years[:-width]


def _series(pos: Position, vertical: bool) -> bool:
    return text_role(pos) in {"text", "compound", "mention"} or (
        vertical and field(pos) in {"index", "note", "unit"}
    )


def proposals(positions: dict[tuple[int, int], Position]):
    """Walk from physical rulers in either direction, never from the requested slots.

    Only propose under actual headers. A blank, unread or date-formatted cell
    cannot supply a year. Keep every B05 pointer unchanged, even if the layout
    reduced a repeated calendar to a single parameter block.
    """
    candidates, labels, refined = {}, {}, set()
    for vertical in (False, True):

        def point(line, slot, vertical=vertical):
            return positions.get((slot, line) if vertical else (line, slot))

        for (row, col), corner in positions.items():
            if corner.kind not in {"text", "empty"} or year(corner):
                continue
            line, stub = (col, row) if vertical else (row, col)
            first_header = point(line, stub + 1)
            if not first_header or not year(first_header):
                continue
            ruler = []
            while header := point(line, stub + 1 + len(ruler)):
                if not year(header):
                    if header.kind != "unread":
                        break
                    after = point(line, stub + 2 + len(ruler))
                    if not after or not year(after):
                        # A hidden last slot of a repeated ruler can be
                        # proposed without assigning the unread year.
                        hidden = (
                            header.location.row_hidden if vertical else header.location.col_hidden
                        )
                        if hidden and _missing_last(ruler):
                            ruler.append(header)
                        break
                ruler.append(header)
            years = [year(h) for h in ruler]
            if len(set(years) - {None}) < 2:
                continue
            # A repeated run is structural evidence even when the corner
            # is blank or has an unfamiliar caption. Stop at a blank header.
            explicit = field(corner) == "label" or (
                corner.cached_value or ""
            ).strip().casefold() in {
                "year",
                "years",
                "period",
                "год",
                "годы",
                "период",
            }
            if not explicit and not any(
                years[i : i + 2] == years[:2] for i in range(2, len(years) - 1)
            ):
                continue
            first = ruler[0].location
            group = f"{first.sheet}!physical:{first.addr}:{'v' if vertical else 'h'}"
            data = line + 1
            while label := point(data, stub):
                if not _series(label, vertical) and text_role(label) not in {
                    "note",
                    "negation",
                    "quote",
                }:
                    break
                band = [point(data, stub + i + 1) for i in range(len(ruler))]
                if any(p.axes for p in band):
                    break
                if not any(p.kind in {"number", "zero"} or p.formula_raw for p in band):
                    break
                known = {
                    owner.block_id
                    for cell in band
                    for owner in cell.owners
                    if owner.label == label.location and owner.axis
                }
                block = next(iter(known)) if len(known) == 1 else group
                local = None
                start = first
                for header, cell in zip(ruler, band, strict=True):
                    loc = header.location
                    if loc != first and year(header) == year(ruler[0]):
                        start = loc
                        # The first position may introduce a local series.
                        # An unread position cannot prove a shared stub.
                        local = cell if cell.kind == "unread" or _series(cell, vertical) else None
                    if local is not None:
                        labels[cell.location, loc, label.location] = local
                    axis = AxisSlot(
                        f"{group}:{start.addr}",
                        loc,
                        year(header),
                        loc.col_hidden or loc.row_hidden,
                        "period",
                    )
                    # A parameter or currency field can point at this series
                    # without representing its calendar. Refine that pointer
                    # once, keeping the original on Position.owners.
                    owners = list(candidates.get(cell.location, cell.owners))
                    for i, owner in enumerate(owners):
                        if owner.label != label.location or not owner.axis:
                            continue
                        if owner.axis.role in {"value", "unknown"} and not owner.axis.period_key:
                            refined.add(owner.axis)
                            owners[i] = replace(owner, axis=axis)
                    if not any(c.axis and c.axis.header == loc for c in owners):
                        owners.append(Candidate(block, label.location, axis, ()))
                    candidates[cell.location] = tuple(owners)
                data += 1
    return candidates, labels, refined
