"""Supplement a sparse layout with candidates from a physical window."""

from __future__ import annotations

from dataclasses import replace

from finance_context.layout.block_roles_text import field, text_role
from finance_context.layout.cell_index import AxisSlot, Candidate, Position


def _year(pos: Position) -> str | None:
    value = (pos.cached_value or "").strip()
    if (
        pos.kind in {"number", "text"}
        and len(value) == 4
        and value.isdecimal()
        and int(value) >= 1900
    ):
        return value
    return None


def proposals(positions: dict[tuple[int, int], Position]):
    """Walk from explicit corners in either direction, never from the requested slots.

    Only propose under actual headers. A blank, unread or date-formatted cell
    cannot supply a year. Keep every B05 pointer unchanged, even if the layout
    reduced a repeated calendar to a single parameter block.
    """
    candidates, labels, refined = {}, {}, set()
    for vertical in (False, True):

        def point(line, slot, vertical=vertical):
            return positions.get((slot, line) if vertical else (line, slot))

        for (row, col), corner in positions.items():
            if corner.kind != "text":
                continue
            line, stub = (col, row) if vertical else (row, col)
            if field(corner) != "label" and (corner.cached_value or "").strip().casefold() not in {
                "year",
                "years",
                "period",
                "год",
                "годы",
                "период",
            }:
                continue
            ruler = []
            while header := point(line, stub + 1 + len(ruler)):
                if not _year(header):
                    # A hole inside a confirmed band is still a physical
                    # position. No extrapolation beyond an unread edge.
                    after = point(line, stub + 2 + len(ruler))
                    if not (ruler and header.kind == "unread" and after and _year(after)):
                        break
                ruler.append(header)
            if len({_year(h) for h in ruler} - {None}) < 2:
                continue
            first = ruler[0].location
            group = f"{first.sheet}!physical:{first.addr}:{'v' if vertical else 'h'}"
            data = line + 1
            while label := point(data, stub):
                if text_role(label) not in {"text", "compound", "mention"}:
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
                    if loc != first and _year(header) == _year(ruler[0]):
                        start = loc
                        local = cell if text_role(cell) in {"text", "compound", "mention"} else None
                    if local is not None:
                        labels[cell.location, loc, label.location] = local
                    axis = AxisSlot(
                        f"{group}:{start.addr}",
                        loc,
                        _year(header),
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
