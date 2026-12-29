"""Check each projection against physical rows and local calendars from the workbook."""

from collections import Counter, defaultdict

from tests.context.cell_oracle import Axis, Point, address, column
from tests.context.cell_publication import Publication

from finance_context.models.context import ContextDocument
from finance_context.render.markdown import render_markdown


def unique(items, key):
    result = {}
    for item in items:
        value = key(item)
        assert value not in result, ("duplicate", value)
        result[value] = item
    return result


def check_cells(book):
    for stage in (book.raw, book.ir, book.index):
        assert stage.keys() == book.source.keys()
        for key, src in book.source.items():
            cell = stage[key]
            assert (cell["sheet"], cell["addr"]) == key
            if stage is book.index:
                assert cell["node_id"] == "!".join(key)
                assert cell["node_type"] == ("calculated" if src.formula else "input")
                continue
            assert address(cell["col"], cell["row"]) == key[1], key
            assert cell["cache_type"] == (src.type if src.value is not None else None), key
            assert cell["cached_value"] == src.value, key
            assert cell["formula_raw"] == src.formula, key
            assert cell["number_format"] == src.number_format, key

    for key, nodes in book.traces.items():
        if key not in book.source:
            assert not nodes, key
            continue
        assert len(nodes) == 1, key
        node = nodes[0]
        for field in ("node_id", "sheet", "addr", "row_key", "period_id", "node_type"):
            assert node[field] == book.index[key][field], (key, field)
        assert node["cached_value"] == book.source[key].value, key


def physical_years(book, axis):
    return tuple(book.source[axis.sheet, f"{c}{axis.header}"].value for c in axis.columns)


def calendar_groups(book, axes):
    """Only regular annual grids in these samples have a shared calendar."""
    groups = defaultdict(list)
    for a in axes:
        key = (a.grain, physical_years(book, a)) if a.grain == "year" else a
        groups[key].append(a)
    return groups.values()


def check_period(period, year, location):
    # A bare year may be restated as calendar_year. The fixtures declare
    # neither interval bounds, period groups nor event flags.
    assert period.get("calendar_year") in (None, year), (location, "calendar_year", year)
    for field in ("start_date", "end_date", "group_key"):
        assert period.get(field) is None, (location, field, year)
    assert not period.get("flags"), (location, "flags")


def check_markdown(book, ids, *, text=None):
    """Compare complete tables, including the escaped cells of each local grid."""
    def line(*fields):
        return "| " + " | ".join(field.replace("|", r"\|") for field in fields) + " |"

    if text is None:
        text = render_markdown(ContextDocument.model_validate(book.context))
    grid = text.split("## Axes\n", 1)[1].split("\n## ", 1)[0]
    actual = Counter()
    for table in grid.strip().split("\n\n"):
        if table.startswith("| "):
            header, separator, *rows = table.splitlines()
            actual[header, separator, tuple(sorted(rows))] += 1
    expected = Counter()
    for group in calendar_groups(book, ids):
        a = group[0]
        years = physical_years(book, a)
        header = line("Axis" if len(group) > 1 else ids[a], *years)
        separator = line(*(["---"] * (1 + len(years))))
        rows = [line(ids[m], *m.columns) for m in group] if len(group) > 1 else []
        expected[header, separator, tuple(sorted(rows))] += 1
    assert actual == expected, "Markdown calendar"

    for a, axis_id in ids.items():
        heading = f"## {a.sheet} / `{axis_id}`\n"
        assert text.count(heading) == 1, a
        section = text.split(heading)[1].split("\n## ", 1)[0]
        header, = (row for row in section.splitlines() if row.startswith("| Label |"))
        assert header[2:-2].split(" | ")[7:] == [
            f"{y} ({c})" for y, c in zip(physical_years(book, a), a.columns, strict=True)
        ], a


def check_header(book, axis, col, period):
    key = axis.sheet, f"{col}{axis.header}"
    assert key in book.source and key in book.traces, key
    for entry in (book.index[key], book.traces[key][0]):
        assert (entry["row_key"], entry["period_id"]) == (None, period), key


def check_axes(book: Publication, axes: set[Axis]):
    """Resolve opaque IDs by coordinates, then verify every copy of the calendar."""
    physical = {
        (a.sheet, a.header, tuple(map(column, a.columns))): a for a in axes
    }
    ids = {}
    for doc in book.context["axes"]:
        key = doc["sheet"], doc["header_row"], tuple(p["col"] for p in doc["periods"])
        assert key in physical, key
        a = physical.pop(key)
        assert doc["id"] and doc["id"] not in ids.values()
        ids[a] = doc["id"]
    assert not physical, physical

    sheets = unique(book.layout["sheets"], lambda s: s["name"])
    assert sheets.keys() == {a.sheet for a in axes}
    layout = unique(
        ((s["name"], a) for s in sheets.values() for a in s["axes"]), lambda pair: pair[1]["id"]
    )
    catalog = unique(book.catalog["axes"], lambda a: a["id"])
    context = unique(book.context["axes"], lambda a: a["id"])
    assert layout.keys() == catalog.keys() == context.keys()
    for group in calendar_groups(book, axes):
        members = {ids[a] for a in group}
        roots = {context[i]["timeline_id"] for i in members}
        assert len(roots) == 1 and roots <= members, ("foreign calendar", members, roots)
    for a, axis_id in ids.items():
        sheet, axis = layout[axis_id]
        assert sheet == catalog[axis_id]["sheet"] == a.sheet
        assert axis["header_row"] == a.header
        years = list(physical_years(book, a))
        for col in (a.label_col, a.unit_col):
            check_header(book, a, col, None)
        for doc in (axis, context[axis_id], catalog[axis_id]):
            assert doc["grain"] == a.grain, a
            periods = doc["periods"]
            assert [p["period_key"] for p in periods] == years, a
            for period, year in zip(periods, years, strict=True):
                check_period(period, year, a)
            if doc is not catalog[axis_id]:
                assert [p["col"] for p in periods] == list(map(column, a.columns)), a
                assert [p["text"] for p in periods] == years, a
        indices = [p["index"] for p in context[axis_id]["periods"]]
        assert indices == list(range(1, len(years) + 1)), a
        assert all(p["kind"] == "period" for p in axis["periods"])
        for col, year in zip(a.columns, years, strict=True):
            check_header(book, a, col, year)
    return ids


def check_blocks(book, ids):
    layout = unique(
        ((s["name"], b) for s in book.layout["sheets"] for b in s["blocks"]),
        lambda pair: tuple(pair[1]["axis_ids"]),
    )
    context = unique(book.context["blocks"], lambda b: tuple(b["axis_ids"]))
    assert layout.keys() == context.keys() == {(i,) for i in ids.values()}
    layout_rows, rows = {}, {}
    for a, axis_id in ids.items():
        sheet, block = layout[axis_id,]
        published = context[axis_id,]
        assert sheet == published["sheet"] == a.sheet
        assert block["label_col"] == published["label_col"] == column(a.label_col)
        # Each fixture block owns exactly one axis and carries its opaque ID.
        assert block["block_id"] == published["block_id"] == axis_id, ("block owner", a)
        calendar, = (doc for doc in book.context["axes"] if doc["id"] == axis_id)
        assert block["timeline_ids"] == [calendar["timeline_id"]]
        axis = block["axis"]
        assert (axis["id"], axis["row"]) == (axis_id, a.header)
        assert len(axis["headers"]) == len(a.columns)
        for c, h in zip(a.columns, axis["headers"], strict=True):
            year = book.source[sheet, f"{c}{a.header}"].value
            check_period(h, year, (sheet, c, a.header))
            assert (h["col"], h["period_key"], h["text"], h["kind"]) == (
                column(c), year, year, "period",
            )
        for dest, source in ((layout_rows, block), (rows, published)):
            for row in source["rows"]:
                key = a, row["row"]
                assert key not in dest, key
                dest[key] = row
    return layout_rows, rows


def check_binding(book, p, owner, layout, row):
    """Return missing bindings and foreign headers for the explicit strict diagnostic."""
    a, n = p.axis, p.row
    label = a.sheet, f"{a.label_col}{n}"
    key = a.sheet, f"{a.unit_col}{n}"
    assert label in book.traces and key in book.traces
    assert layout["label_col"] == column(a.label_col)
    node = book.index[label]
    assert (node["row_key"], node["period_id"]) == (owner, None), label
    if p.measure.caption is None:
        assert key not in book.index and not layout["cells"] and not row["cells"], key
        return []

    problems = []
    indexed = book.index[key]
    assert indexed["period_id"] is None, key
    # Partial loss at a later stage must fail independently of the diagnostic.
    assert bool(layout["cells"]) == bool(row["cells"]) == bool(indexed["row_key"]), key
    if indexed["row_key"] is None:
        problems.append(f"{key} index: no owner for {p.measure.caption}")
    else:
        assert indexed["row_key"] == owner, key
    header = book.source[a.sheet, f"{a.unit_col}{a.header}"].value
    for stage, cells in (("layout", layout["cells"]), ("context", row["cells"])):
        if not cells:
            problems.append(f"{key} {stage}: missing unit {p.measure.caption}")
            continue
        assert len(cells) == 1, (key, stage)
        cell = cells[0]
        assert (cell["col"], cell["role"]) == (column(a.unit_col), "unit"), (key, stage)
        if stage == "context":
            assert (cell["addr"], cell["cached_value"]) == (key[1], p.measure.caption), key
        if a.require_unit_header:
            assert cell.get("header") is not None, (key, stage, "missing unit header", header)
        if cell.get("header") not in (None, header):
            problems.append(f"{key} {stage}: header {cell['header']!r} instead of {header!r}")
    if layout["cells"]:
        assert layout["cells"][0].get("header") == row["cells"][0].get("header"), key
    return problems


def check_row(points, axis_id, layout, row, catalog):
    p = points[0]
    m = p.measure
    assert row["sheet"] == catalog["sheet"] == p.axis.sheet
    assert catalog["has_formula"] == any(x.formula is not None for x in points)
    assert catalog["axis_ids"] == [axis_id]
    for item in (layout, row, catalog):
        assert (item["label"], item["kind"]) == (p.label, "fact"), (p.axis, p.row)
    hints = {"unit": m.kind, "currency": m.currency, "scale": m.scale}
    assert catalog["hints"] == hints, p
    assert row["unit"] == m.kind, p
    assert row["hints"] == dict(hints, unit_per=m.per), p
    assert row["scale_factor"] == m.factor, p
    assert len(row["series"]) == 1
    series = row["series"][0]
    assert series["axis_id"] == axis_id
    for projection in (row, series):
        assert projection["values"] == [x.value for x in points], p
        assert projection["value_statuses"] == [x.status for x in points], p
        assert len(projection["normalized_values"]) == len(points), p
        for point, amount in zip(points, projection["normalized_values"], strict=True):
            assert amount == point.normalized, (
                "Context", point.axis.sheet, point.addr, point.value, amount, point.normalized,
            )


def check_response(doc, points, ids, owners, limit):
    """No duplicate can hide a missing address, even inside a truncated response."""
    expected = unique(points, lambda p: (p.axis.sheet, p.addr))
    items = doc["observations"]
    assert doc["truncated"] == (len(expected) > limit)
    assert len(items) == min(limit, len(expected))
    for item in items:
        key = item["source"]["sheet"], item["source"]["cell"]
        assert key in expected, ("duplicate or foreign observation", key)
        p = expected.pop(key)
        m = p.measure
        assert item["timeline"]["axis_id"] == ids[p.axis], key
        check_period(item["timeline"], p.year, key)
        assert item["row_key"] == owners[p.axis, p.row], key
        assert item["label"] == p.label and item["period_id"] == p.year, key
        assert (item["value"], item["value_status"]) == (p.value, p.status), key
        assert item["formula"]["text"] == p.formula, key
        assert item["unit"] == {
            "kind": m.kind, "currency": m.currency, "scale": m.scale,
        }, key
        assert item["scale_factor"] == m.factor, key
        assert item["normalized_value"] == p.normalized, key
    return items


def check_projections(book: Publication):
    """Check all projections and collect caption gaps for the strict binding test."""
    check_cells(book)
    grouped: dict[tuple[Axis, int], list[Point]] = defaultdict(list)
    for point in book.expected:
        grouped[point.axis, point.row].append(point)
    ids = check_axes(book, {axis for axis, _ in grouped})
    layout, rows = check_blocks(book, ids)
    check_markdown(book, ids)
    assert rows.keys() == layout.keys() == grouped.keys()
    owners = {key: row["row_key"] for key, row in rows.items()}
    assert all(owners.values()) and len(set(owners.values())) == len(owners)
    catalog = unique(book.catalog["rows"], lambda r: r["row_key"])
    assert book.catalog["total"] == len(owners)
    assert catalog.keys() == set(owners.values())
    issues = []
    for key, points in grouped.items():
        owner = owners[key]
        check_row(points, ids[key[0]], layout[key], rows[key], catalog[owner])
        issues.extend(check_binding(book, points[0], owner, layout[key], rows[key]))
        for p in points:
            if (p.axis.sheet, p.addr) not in book.source:
                assert p.status == "empty", p
                continue
            node = book.index[p.axis.sheet, p.addr]
            assert (node["row_key"], node["period_id"]) == (owner, p.year), p

    direct = check_response(book.direct, book.expected, ids, owners, len(book.expected))
    assert book.limited_query.keys() == {"row_key"}
    assert book.full_query.keys() == {"row_key", "limit"} and book.full_query["limit"] == ["48"]
    for query, doc, limit in (
        (book.limited_query, book.limited, 24), (book.full_query, book.full, 48),
    ):
        assert Counter(query["row_key"]) == Counter(owners.values())
        assert check_response(doc, book.expected, ids, owners, limit) == direct[:limit]
    if len(direct) <= 48:
        assert not book.batches and book.full == book.direct
    else:
        check_batches(book, ids, owners)
    return issues


def check_batches(book, ids, owners):
    """Validate each requested subset first, then the union of actual addresses."""
    received = Counter()
    for query, doc in book.batches:
        assert {"row_key", "limit"} <= query.keys() <= {"row_key", "period_id", "limit"}
        assert query["limit"] == ["48"] and not doc["truncated"], query
        keys = query["row_key"]
        assert keys and len(set(keys)) == len(keys) and set(keys) <= set(owners.values())
        years = query.get("period_id")
        if years is not None:
            assert years and len(set(years)) == len(years)
            assert set(years) <= {p.year for p in book.expected}
        selected = [
            p for p in book.expected
            if owners[p.axis, p.row] in keys and (years is None or p.year in years)
        ]
        items = check_response(doc, selected, ids, owners, 48)
        received.update((o["source"]["sheet"], o["source"]["cell"]) for o in items)
    assert received == Counter((p.axis.sheet, p.addr) for p in book.expected)


def check_complete(book):
    issues = check_projections(book)
    assert not issues, "\n" + "\n".join(issues)
