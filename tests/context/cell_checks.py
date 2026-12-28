"""Check each projection against physical rows and local calendars from the workbook."""

from collections import Counter, defaultdict

from tests.context.cell_oracle import Axis, Point, address, column
from tests.context.cell_publication import Publication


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
    for a, axis_id in ids.items():
        sheet, axis = layout[axis_id]
        assert sheet == catalog[axis_id]["sheet"] == a.sheet
        assert axis["header_row"] == a.header
        years = [book.source[a.sheet, f"{c}{a.header}"].value for c in a.columns]
        for doc in (axis, context[axis_id], catalog[axis_id]):
            assert doc["grain"] == "year"
            periods = doc["periods"]
            assert [p["period_key"] for p in periods] == years, a
            if doc is not catalog[axis_id]:
                assert [p["col"] for p in periods] == list(map(column, a.columns)), a
                assert [p["text"] for p in periods] == years, a
        assert [p["index"] for p in context[axis_id]["periods"]] == [1, 2, 3]
        assert all(p["kind"] == "period" for p in axis["periods"])
        for col, year in zip(a.columns, years, strict=True):
            entry = book.index[a.sheet, f"{col}{a.header}"]
            assert (entry["row_key"], entry["period_id"]) == (None, year)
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
        assert block["block_id"] == published["block_id"]
        calendar, = (doc for doc in book.context["axes"] if doc["id"] == axis_id)
        assert block["timeline_ids"] == [calendar["timeline_id"]]
        axis = block["axis"]
        assert (axis["id"], axis["row"]) == (axis_id, a.header)
        assert len(axis["headers"]) == len(a.columns)
        for c, h in zip(a.columns, axis["headers"], strict=True):
            year = book.source[sheet, f"{c}{a.header}"].value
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
        if cell["header"] not in (None, header):
            problems.append(f"{key} {stage}: header {cell['header']!r} instead of {header!r}")
    return problems


def check_row(points, axis_id, layout, row, catalog):
    p = points[0]
    m = p.measure
    assert row["sheet"] == catalog["sheet"] == p.axis.sheet
    assert catalog["has_formula"] == any(x.formula is not None for x in points)
    assert catalog["axis_ids"] == [axis_id]
    for item in (layout, row, catalog):
        assert (item["label"], item["kind"]) == (p.label, "fact"), (p.axis, p.row)
    hints = {"unit": m.kind, "currency": m.currency, "scale": "unit" if m.currency else None}
    assert catalog["hints"] == hints, p
    assert row["unit"] == m.kind, p
    assert row["hints"] == dict(hints, unit_per=m.per), p
    assert row["scale_factor"] == (1 if m.currency else None), p
    assert len(row["series"]) == 1
    series = row["series"][0]
    assert series["axis_id"] == axis_id
    for projection in (row, series):
        assert projection["values"] == [x.value for x in points], p
        assert projection["value_statuses"] == [x.status for x in points], p
        assert projection["normalized_values"] == [x.normalized for x in points], p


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
        assert item["row_key"] == owners[p.axis, p.row], key
        assert item["label"] == p.label and item["period_id"] == p.year, key
        assert (item["value"], item["value_status"]) == (p.value, p.status), key
        assert item["formula"]["text"] == p.formula, key
        assert item["unit"] == {
            "kind": m.kind, "currency": m.currency, "scale": "unit" if m.currency else None,
        }, key
        assert item["scale_factor"] == (1 if m.currency else None), key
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
            node = book.index[p.axis.sheet, p.addr]
            assert (node["row_key"], node["period_id"]) == (owner, p.year), p

    direct = check_response(book.direct, book.expected, ids, owners, len(book.expected))
    for doc, limit in ((book.limited, 24), (book.full, 48)):
        assert check_response(doc, book.expected, ids, owners, limit) == direct[:limit]
    if len(direct) <= 48:
        assert book.full == book.direct
    else:
        assert Counter(k for keys, _ in book.batches for k in keys) == Counter(owners.values())
        for keys, doc in book.batches:
            selected = [p for p in book.expected if owners[p.axis, p.row] in keys]
            assert not doc["truncated"]
            check_response(doc, selected, ids, owners, 48)
    return issues


def check_complete(book):
    issues = check_projections(book)
    assert not issues, "\n" + "\n".join(issues)
