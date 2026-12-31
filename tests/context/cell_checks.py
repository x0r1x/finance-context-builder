"""Check each projection against physical rows and local calendars from the workbook."""

from collections import Counter, defaultdict
from decimal import Decimal, localcontext

from tests.context.cell_dependencies import (
    check_ast,
    check_paths,
    check_precedents,
    observation_formula,
    records,
)
from tests.context.cell_document import markdown_tables as markdown_tables
from tests.context.cell_expression import parse, same_tree
from tests.context.cell_oracle import Axis, Point, column, row_formula, row_pattern
from tests.context.cell_physics import check_storage
from tests.context.cell_publication import Publication, catalog_rows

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
    check_storage(book.truth.physics, book.workbook, book.presence, book.raw, book.ir)
    assert book.index.keys() == book.source.keys(), "index addresses"
    for key, src in book.source.items():
        node = book.index[key]
        book.compare("index address", key, key, (node["sheet"], node["addr"]))
        book.compare("index id", key, "!".join(key), node["node_id"])
        kind = "calculated" if src.formula else "input"
        book.compare("index type", key, kind, node["node_type"])
        book.check_template("IR template", key, book.ir[key]["formula_template"])
        check_ast(book, key, book.ir[key])

    assert type(book.traces) is dict, "Trace snapshots"
    links = unique(records(book.links, "graph links"), lambda link: link["cell"])
    assert links.keys() == {"!".join(k) for k, src in book.source.items() if src.formula}
    for key, src in book.source.items():
        if src.formula is None:
            continue
        assert key in book.traces, key
        link = links["!".join(key)]
        book.compare("graph formula", key, src.formula, link["formula"])
        for field in ("row_key", "period_id"):
            assert link[field] == book.index[key][field], (key, field)

    for key, nodes in book.traces.items():
        for node in records(nodes, "Trace nodes"):
            assert type(node["depth"]) is int, ("Trace depth", key, node)
        if key not in book.source:
            assert not nodes, key
            continue
        src = book.source[key]
        if src.formula is None:
            assert len(nodes) == 1, key
        roots = [node for node in nodes if node["depth"] == 0]
        assert len(roots) == 1, key
        node = roots[0]
        assert node["formula"] == src.formula, key
        book.check_template("Trace template", key, node["formula_template"])
        for field in ("node_id", "sheet", "addr", "row_key", "period_id", "node_type"):
            assert node[field] == book.index[key][field], (key, field)
        assert node["cached_value"] == book.source[key].value, key
    check_paths(book)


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
    assert same_tree({}, period.get("flags", {})), (location, "flags")


def markdown_point(p):
    """Expected display for our numeric OOXML caches, including explicit zero and blanks."""
    value = p.value
    if value is None:
        value = "empty"
    elif p.status != "zero_explicit":
        if p.measure.kind == "rate":
            amount = Decimal(value)
            with localcontext() as context:
                context.prec = len(amount.as_tuple().digits) + 2
                percent = format(amount * 100, "f")
            if "." in percent:
                percent = percent.rstrip("0").rstrip(".")
            value = f"{value} ({percent}%)"
        elif p.measure.factor not in (None, 1):
            value = f"{value} ({p.normalized})"
    return f"{value} [{p.axis.sheet}!{p.addr}]"


def markdown_row(points, owner, *, missing_unit=False):
    first = points[0]
    unit = first.measure.caption or ""
    if first.measure.factor not in (None, 1):
        unit += f" ×{first.measure.factor}"
    formula, _ = row_formula(points)
    return (
        first.label, owner, "", "fact", "" if missing_unit else unit, formula or "", "",
        *map(markdown_point, points),
    )


def check_relations(book, axis, axis_id, tables):
    """One owner, one row vote. Only members of the winning pattern supply evidence."""
    rows = defaultdict(list)
    for point in book.expected:
        if point.axis == axis:
            rows[point.row].append(point)
    refs = {
        e.source: e.target
        for e in book.truth.inputs
        if book.truth.formulas[e.source]["op"] == "ref"
    }
    expected = {}
    for points in rows.values():
        _, voters, _ = row_pattern(points)
        keys = [(axis.sheet, p.addr) for p in voters]
        if not keys or keys[0] not in refs:
            continue
        identities = set()
        for key in keys:
            target = refs[key]
            src, dst = book.truth.physics.sites[key], book.truth.physics.sites[target]
            if (src.sheet, src.row) == (dst.sheet, dst.row):
                continue
            prior = src.sheet == dst.sheet and src.col == dst.col + 1
            kind = "roll_forward" if prior else "alias"
            identities.add((kind, book.index[key]["row_key"], book.index[target]["row_key"], ""))
        if identities:
            assert len(identities) == 1, ("ambiguous physical relation", keys, identities)
            identity, = identities
            assert identity not in expected, ("duplicate relation owner", identity)
            expected[identity] = keys
    block, = (b for b in book.context["blocks"] if b["axis_ids"] == [axis_id])
    relations = Counter((
        r["kind"], r["source_row_key"], r.get("target_row_key") or "",
        ", ".join(r.get("member_row_keys", [])),
    ) for r in block["relations"])
    assert relations == Counter(expected.keys()), ("Context Relations", axis, expected, relations)
    for relation in block["relations"]:
        assert relation.get("member_row_keys", []) == [], ("Context Relations members", relation)
        identity = relation["kind"], relation["source_row_key"], relation["target_row_key"], ""
        for key in expected[identity]:
            book.check_template("Context Relations evidence", key, relation.get("evidence"))
    assert len(tables) == 1 + bool(expected), ("Markdown header or extra table", axis)
    if expected:
        header, *rows = tables[1]
        assert header == ("Kind", "Source", "Target", "Members"), ("Markdown Relations", axis)
        assert Counter(rows) == relations, ("Markdown Relations", axis, expected, rows)


def check_summary(layer, point, expected, actual):
    key = point.axis.sheet, point.addr
    if isinstance(actual, str):
        assert "\n" not in actual and "\r" not in actual, (layer, key, expected, actual)
    try:
        tree = parse(point.addr, actual, template=True)
    except (AssertionError, ValueError) as exc:
        raise AssertionError((layer, key, expected, actual)) from exc
    assert same_tree(parse(point.addr, expected, template=True), tree), (
        layer, key, expected, actual,
    )


def check_markdown(book, ids, *, text=None, missing_units=()):
    """Verify the grids and the full value tables independently of the FCB renderer."""
    if text is None:
        # The published document and a fresh render are separate observations.
        text = book.markdown
        rendered = render_markdown(ContextDocument.model_validate(book.context))
        if rendered != text:
            check_markdown(book, ids, text=rendered, missing_units=missing_units)
    headings = {a: f"{a.sheet} / `{axis_id}`" for a, axis_id in ids.items()}
    relations = {heading for a, heading in headings.items() if any(
        b["relations"] for b in book.context["blocks"] if b["axis_ids"] == [ids[a]]
    )}
    metadata = {("h2", h.replace("`", "")) for h in headings.values()}
    # The count in a cache warning describes cells, not a financial value.
    # These fixtures have no not-applicable formulas. The sample is capped at three.
    missing = ["!".join(k) for k in book.truth.formulas if book.source[k].value is None]
    if missing:
        sample = ", ".join(missing[:3])
        warning = f"{len(missing)} formula cell(s) missing cached values (e.g. {sample})"
        metadata.add(("li", warning))
    sections = markdown_tables(
        text, relations=relations, sheets=book.truth.physics.sheets, metadata=metadata,
    )
    if book.context["warnings"]:
        assert sections.pop("Warnings", None) == [], "Markdown warnings"
    assert sections.keys() == {"Axes", *headings.values()}, ("Markdown sections", sections.keys())
    actual = Counter((header, tuple(sorted(rows))) for header, *rows in sections["Axes"])
    expected = Counter()
    for group in calendar_groups(book, ids):
        a = group[0]
        years = physical_years(book, a)
        header = ("Axis" if len(group) > 1 else ids[a], *years)
        rows = [(ids[m], *m.columns) for m in group] if len(group) > 1 else []
        expected[header, tuple(sorted(rows))] += 1
    assert actual == expected, "Markdown calendar"

    groups = defaultdict(list)
    for point in book.expected:
        groups[point.axis, point.row].append(point)
    for a, heading in headings.items():
        tables = sections[heading]
        check_relations(book, a, ids[a], tables)
        header, *rows = tables[0]
        years = physical_years(book, a)
        names = [f"{y} ({c})" for y, c in zip(years, a.columns, strict=True)]
        fields = ("Label", "Row", "Path", "Kind", "Unit", "Formula", "Cells", *names)
        assert header == fields, ("Markdown header", a)
        remaining = {row[1]: row for row in rows}
        assert len(remaining) == len(rows), ("Markdown row duplicate", a)
        for (axis, n), points in groups.items():
            if axis != a:
                continue
            owner = book.index[a.sheet, f"{a.label_col}{n}"]["row_key"]
            wanted = markdown_row(points, owner)
            got = remaining.pop(owner, None)
            assert got is not None, ("Markdown row", a.sheet, n, wanted, got)
            if not got[4] and (axis, n) in missing_units:
                wanted = markdown_row(points, owner, missing_unit=True)
            check_summary("Markdown row formula", points[0], wanted[5] or None, got[5] or None)
            assert got[:5] + got[6:] == wanted[:5] + wanted[6:], (
                "Markdown row", a.sheet, points[0].addr, wanted, got,
            )
        assert not remaining, ("extra Markdown rows", a, remaining)


def check_header(book, axis, col, period):
    key = axis.sheet, f"{col}{axis.header}"
    assert key in book.traces, key
    if key not in book.source:
        assert col == axis.unit_col and not axis.require_unit_header, key
        assert key not in book.index and book.traces[key] == [], key
        return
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
        assert same_tree(list(range(1, len(years) + 1)), indices), ("Context period index", a)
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
    physical = {axis_id: a for a, axis_id in ids.items()}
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
        # Only an identical column map can reuse the representative's coordinates.
        local = published.get("periods")
        assert isinstance(local, list), ("local periods", a)
        representative = physical[calendar["timeline_id"]]
        if local or a.columns != representative.columns:
            assert len(local) == len(a.columns), ("local periods", a)
            for c, period in zip(a.columns, local, strict=True):
                location = sheet, f"{c}{a.header}"
                year = book.source[location].value
                assert period == {"col": column(c), "text": year, "period_key": year}, (
                    "local period", location, period,
                )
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
    source = book.source.get((a.sheet, f"{a.unit_col}{a.header}"))
    header = source.value if source else None
    for stage, cells in (("layout", layout["cells"]), ("context", row["cells"])):
        if not cells:
            problems.append(f"{key} {stage}: missing unit {p.measure.caption}")
            continue
        assert len(cells) == 1, (key, stage)
        cell = cells[0]
        assert (cell["col"], cell["role"]) == (column(a.unit_col), "unit"), (key, stage)
        if stage == "context":
            assert (cell["addr"], cell["cached_value"]) == (key[1], p.measure.caption), key
        if header is None:
            assert cell.get("header") is None, (key, stage, "invented unit header")
        elif cell.get("header") is None:
            problems.append(f"{key} {stage}: missing unit header {header!r}")
        elif cell["header"] != header:
            problems.append(f"{key} {stage}: header {cell['header']!r} instead of {header!r}")
    if layout["cells"]:
        assert layout["cells"][0].get("header") == row["cells"][0].get("header"), key
    return problems


def check_row(points, axis_id, layout, row, catalog):
    p = points[0]
    m = p.measure
    assert row["sheet"] == catalog["sheet"] == p.axis.sheet
    assert catalog["has_formula"] is any(x.formula is not None for x in points), (
        "catalog has_formula", p.axis.sheet, p.row,
    )
    # Inspect the JSON before model validation can coerce numbers and flags.
    for field, expected_type in (("hidden", bool), ("check_row", bool), ("indent", int)):
        assert type(row.get(field)) is expected_type, ("Context row", field, p.axis.sheet, p.row)
    path = records(row.get("label_path"), "Context label_path", str)
    assert catalog["label_path"] == path, ("catalog label_path", p.axis.sheet, p.row)
    assert catalog["axis_ids"] == [axis_id]
    for item in (layout, row, catalog):
        assert (item["label"], item["kind"]) == (p.label, "fact"), (p.axis, p.row)
    hints = {"unit": m.kind, "currency": m.currency, "scale": m.scale}
    assert catalog["hints"] == hints, p
    assert row["unit"] == m.kind, p
    assert row["hints"] == dict(hints, unit_per=m.per), p
    assert same_tree(m.factor, row["scale_factor"]), ("Context scale_factor", p)
    assert len(row["series"]) == 1
    series = row["series"][0]
    assert series["axis_id"] == axis_id
    formula, exceptions = row_formula(points)
    for projection in (row, series):
        check_summary("Context formula", p, formula, projection["formula"])
        assert projection["formula_exceptions"] == exceptions, (p.axis.sheet, p.row, exceptions)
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
    assert type(doc) is dict, "Observations object"
    items = records(doc["observations"], "Observations")
    assert doc["truncated"] is (len(expected) > limit), ("Observations truncated", doc["truncated"])
    assert len(items) == min(limit, len(expected))
    for item in items:
        for field in ("source", "timeline", "unit"):
            assert type(item[field]) is dict, ("Observations", field)
        formula = observation_formula(item, "Observations")
        key = item["source"]["sheet"], item["source"]["cell"]
        assert key in expected, ("duplicate or foreign observation", key)
        p = expected.pop(key)
        m = p.measure
        assert item["timeline"]["axis_id"] == ids[p.axis], key
        check_period(item["timeline"], p.year, key)
        assert item["row_key"] == owners[p.axis, p.row], key
        assert item["label"] == p.label and item["period_id"] == p.year, key
        assert (item["value"], item["value_status"]) == (p.value, p.status), key
        assert formula["text"] == p.formula, key
        assert item["unit"] == {
            "kind": m.kind, "currency": m.currency, "scale": m.scale,
        }, key
        assert same_tree(m.factor, item["scale_factor"]), ("Observations scale_factor", key)
        assert item["normalized_value"] == p.normalized, key
    return items


def check_projections(book: Publication):
    """Check all projections and collect caption gaps for the strict binding test."""
    check_cells(book)
    grouped: dict[tuple[Axis, int], list[Point]] = defaultdict(list)
    for point in book.expected:
        grouped[point.axis, point.row].append(point)
    catalog = unique(catalog_rows(book.catalog), lambda r: r["row_key"])
    ids = check_axes(book, {axis for axis, _ in grouped})
    layout, rows = check_blocks(book, ids)
    assert rows.keys() == layout.keys() == grouped.keys()
    owners = {key: row["row_key"] for key, row in rows.items()}
    assert all(owners.values()) and len(set(owners.values())) == len(owners)
    assert catalog.keys() == set(owners.values())
    issues = []
    missing_units = set()
    for key, points in grouped.items():
        owner = owners[key]
        check_row(points, ids[key[0]], layout[key], rows[key], catalog[owner])
        issues.extend(check_binding(book, points[0], owner, layout[key], rows[key]))
        if points[0].measure.caption and not rows[key]["cells"]:
            missing_units.add(key)
        for p in points:
            if (p.axis.sheet, p.addr) not in book.source:
                assert p.status == "empty", p
                continue
            node = book.index[p.axis.sheet, p.addr]
            assert (node["row_key"], node["period_id"]) == (owner, p.year), p

    check_markdown(book, ids, text=book.markdown, missing_units=missing_units)
    assert book.markdown == render_markdown(ContextDocument.model_validate(book.context)), (
        "HTTP Markdown differs from the current render",
    )
    direct = check_response(book.direct, book.expected, ids, owners, len(book.expected))
    check_precedents(book, direct, 0, owners)
    assert book.limited_query.keys() == {"row_key"}
    assert book.full_query.keys() == {"row_key", "limit"} and book.full_query["limit"] == ["48"]
    for query, doc, limit in (
        (book.limited_query, book.limited, 24), (book.full_query, book.full, 48),
    ):
        keys = records(query["row_key"], "Observations row_key", str)
        assert Counter(keys) == Counter(owners.values())
        http = check_response(doc, book.expected, ids, owners, limit)
        assert same_tree(direct[:limit], http), ("Observations HTTP", limit)
    if len(direct) <= 48:
        assert book.batches == [] and same_tree(book.direct, book.full), "Observations full"
    else:
        check_batches(book, ids, owners, book.batches, 0)
    assert type(book.deep) is dict and all(type(k) is int for k in book.deep), "Observations depths"
    assert set(book.deep) == ({1, 3} if book.truth.formulas else set()), "Observations depths"
    for depth, batches in book.deep.items():
        check_batches(book, ids, owners, batches, depth)
    return issues


def check_batches(book, ids, owners, batches, depth):
    """Validate each requested subset first, then the union of actual addresses."""
    received = Counter()
    assert type(batches) is list, "Observations batches"
    for sent, doc in batches:
        assert type(doc) is dict and type(sent) is dict, "Observations batch"
        query = sent.copy()
        if depth:
            assert query.pop("precedent_depth", None) == [str(depth)], sent
        assert {"row_key", "limit"} <= query.keys() <= {"row_key", "period_id", "limit"}
        assert query["limit"] == ["48"], query
        assert doc["truncated"] is False, ("Observations truncated", query)
        keys = records(query["row_key"], "Observations row_key", str)
        assert keys and len(set(keys)) == len(keys) and set(keys) <= set(owners.values())
        years = query.get("period_id")
        if years is not None:
            records(years, "Observations period_id", str)
            assert years and len(set(years)) == len(years)
            assert set(years) <= {p.year for p in book.expected}
        selected = [
            p for p in book.expected
            if owners[p.axis, p.row] in keys and (years is None or p.year in years)
        ]
        items = check_response(doc, selected, ids, owners, 48)
        check_precedents(book, items, depth, owners)
        received.update((o["source"]["sheet"], o["source"]["cell"]) for o in items)
    assert received == Counter((p.axis.sheet, p.addr) for p in book.expected)


def check_complete(book):
    try:
        issues = check_projections(book)
        assert not issues, "\n" + "\n".join(issues)
    except AssertionError as error:
        error.add_note(book.provenance)
        raise
