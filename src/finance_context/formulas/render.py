from __future__ import annotations

from typing import Any

from finance_context.excel.a1 import format_addr, in_grid, index_to_col
from finance_context.formulas.identifiers import SheetNames, identifier_key
from finance_context.formulas.models import Edge, ParsedFormula
from finance_context.formulas.parse import _canonical_func_name
from finance_context.formulas.scan import FormulaSyntaxError

_DYNAMIC_FUNCS = {"INDIRECT", "OFFSET"}


def _shift_point(
    point: dict[str, Any], dc: int, dr: int, *, cols: bool, rows: bool
) -> dict[str, Any]:
    out = dict(point)
    if cols and "col" in out and not out.get("abs_col"):
        out["col"] = int(out["col"]) + dc
    if rows and "row" in out and not out.get("abs_row"):
        out["row"] = int(out["row"]) + dr
    if not in_grid(out.get("col", 1), out.get("row", 1)):
        return {"op": "invalid_ref"}
    return out


def _shift_ast(node: dict[str, Any], dc: int, dr: int) -> dict[str, Any]:
    op = node.get("op")
    if op == "ref":
        return _shift_point(node, dc, dr, cols=True, rows=True)
    if op == "range":
        out = dict(node)
        move_cols = not node.get("row_only")
        move_rows = not node.get("col_only")
        for side in ("start", "end"):
            point = node.get(side)
            if isinstance(point, dict) and point.get("op") != "name":
                out[side] = _shift_point(point, dc, dr, cols=move_cols, rows=move_rows)
                if out[side].get("op") == "invalid_ref":
                    return out[side]
        return out
    if op == "func":
        return {**node, "args": [_shift_ast(arg, dc, dr) for arg in node.get("args") or []]}
    if op == "bin":
        return {
            **node,
            "left": _shift_ast(node["left"], dc, dr),
            "right": _shift_ast(node["right"], dc, dr),
        }
    if op in {"unary", "percent"}:
        return {**node, "expr": _shift_ast(node["expr"], dc, dr)}
    return dict(node)


def _collect_edges(
    node: dict[str, Any],
    current_sheet: str,
    source: str,
    parsed: ParsedFormula,
    *,
    suppress: bool,
) -> None:
    op = node["op"]
    if op == "func":
        dynamic = _canonical_func_name(node["name"]).upper() in _DYNAMIC_FUNCS
        if dynamic and not suppress:
            parsed.edges.append(Edge(kind="dynamic", source=source, target=None, unresolved=True))
        for arg in node["args"]:
            _collect_edges(arg, current_sheet, source, parsed, suppress=suppress or dynamic)
        return
    if op == "bin":
        _collect_edges(node["left"], current_sheet, source, parsed, suppress=suppress)
        _collect_edges(node["right"], current_sheet, source, parsed, suppress=suppress)
        return
    if op in {"unary", "percent"}:
        _collect_edges(node["expr"], current_sheet, source, parsed, suppress=suppress)
        return
    # Validate before suppressing dynamic operands or defaulting to the
    # current sheet. Other operands of the expression are still visited.
    if op == "invalid_ref":
        parsed.unparsed = True
        parsed.reason = "address"
        return
    if node.get("sheet") == "" or (
        op == "range" and any(node[point].get("sheet") == "" for point in ("start", "end"))
    ):
        parsed.unparsed = True
        parsed.reason = "empty_qualifier"
        return
    if op == "range":
        if node.get("named"):
            start, end = node["start"], node["end"]
            external = bool(start.get("external") or end.get("external"))
            left = _range_operand(start, start, parsed)
            right = _range_operand(end, start, parsed)
            if not suppress:
                parsed.edges.append(
                    Edge(
                        kind="external" if external else "range",
                        source=source,
                        target=f"{left}:{right}",
                        unresolved=not external,
                        named=True,
                        abs_col=start.get("abs_col"),
                        abs_row=start.get("abs_row"),
                        abs_col_end=end.get("abs_col"),
                        abs_row_end=end.get("abs_row"),
                    )
                )
            return
        sheet = _range_sheet(node, current_sheet, parsed.sheets)
        if sheet is None:
            parsed.unparsed = True
            parsed.reason = "range_qualifier"
        elif not suppress:
            parsed.edges.append(_range_edge(node, sheet, source))
        return
    if suppress:
        if op == "name" and not node.get("external"):
            parsed.note_operand(_sheet_prefix(node) + node["value"])
        return
    if op == "name":
        token = str(node.get("value") or "")
        if token:
            external = bool(node.get("external"))
            parsed.edges.append(
                Edge(
                    kind="external" if external else "ref",
                    source=source,
                    target=_sheet_prefix(node) + token,
                    unresolved=not external,
                    named=True,
                )
            )
        return
    if op == "ref":
        parsed.edges.append(_ref_edge(node, current_sheet, source))


def _range_operand(point: dict, start: dict, parsed: ParsedFormula) -> str:
    """Keep an inherited qualifier and record diagnostics only for names."""
    owner = point if "sheet" in point or point.get("external") else start
    prefix = _sheet_prefix(owner)
    if point["op"] == "ref":
        return prefix + format_addr(point["col"], point["row"])
    token = prefix + point["value"]
    if not owner.get("external"):
        parsed.note_operand(token)
    return token


def _range_sheet(
    node: dict[str, Any], current_sheet: str, sheets: SheetNames | None
) -> str | None:
    """An implicit end inherits the start. Explicit ends need the same book and sheet."""
    start = node.get("sheet") or current_sheet
    end = node["end"]
    if "sheet" not in end:
        if node.get("sheet") and not node.get("external") and sheets is not None:
            return sheets.range_start(start)
        return start
    if node.get("external") != end.get("external"):
        return None
    if node.get("external") or sheets is None:
        # Standalone parsing and external books have no local sheet index.
        return start if identifier_key(start) == identifier_key(end["sheet"]) else None
    first = sheets.resolve(start)
    return first if first == sheets.resolve(end["sheet"]) else None


def _ref_edge(node: dict[str, Any], current_sheet: str, source: str) -> Edge:
    sheet = node.get("sheet") or current_sheet
    target = f"{sheet}!{index_to_col(node['col'])}{node['row']}"
    abs_col = bool(node.get("abs_col"))
    abs_row = bool(node.get("abs_row"))
    if node.get("external"):
        spec = node["external"]
        return Edge(
            kind="external",
            source=source,
            target=f"[{spec}]{target}",
            abs_col=abs_col,
            abs_row=abs_row,
        )
    kind: str = "cross_sheet" if node.get("sheet") and node["sheet"] != current_sheet else "ref"
    return Edge(
        kind=kind,  # type: ignore[arg-type]
        source=source,
        target=target,
        abs_col=abs_col,
        abs_row=abs_row,
    )


def _range_target(node: dict[str, Any], sheet: str) -> str:
    if node.get("col_only"):
        c1 = index_to_col(node["start"]["col"])
        c2 = index_to_col(node["end"]["col"])
        return f"{sheet}!{c1}:{c2}"
    if node.get("row_only"):
        return f"{sheet}!{node['start']['row']}:{node['end']['row']}"
    a = f"{index_to_col(node['start']['col'])}{node['start']['row']}"
    b = f"{index_to_col(node['end']['col'])}{node['end']['row']}"
    return f"{sheet}!{a}:{b}"


def _range_edge(node: dict[str, Any], sheet: str, source: str) -> Edge:
    target = _range_target(node, sheet)
    start = node.get("start") or {}
    end = node.get("end") or {}
    anchors = {
        "abs_col": start.get("abs_col"),
        "abs_row": start.get("abs_row"),
        "abs_col_end": end.get("abs_col"),
        "abs_row_end": end.get("abs_row"),
    }
    if node.get("external"):
        return Edge(
            kind="external",
            source=source,
            target=f"[{node['external']}]{target}",
            **anchors,
        )
    return Edge(kind="range", source=source, target=target, **anchors)


def _r1c1(col: int, row: int, abs_col: bool, abs_row: bool, ocol: int, orow: int) -> str:
    r = f"R{row}" if abs_row else f"R[{row - orow}]"
    c = f"C{col}" if abs_col else f"C[{col - ocol}]"
    return r + c


def _prec(node: dict[str, Any]) -> int:
    op = node.get("op")
    if op == "bin":
        return {
            "^": 5,
            "*": 4,
            "/": 4,
            "+": 3,
            "-": 3,
            "=": 2,
            "<>": 2,
            "<": 2,
            ">": 2,
            "<=": 2,
            ">=": 2,
            "&": 1,
        }.get(node.get("kind", ""), 0)
    if op == "unary":
        return 6
    if op == "percent":
        return 7
    return 8


def _paren(child: dict[str, Any], text: str, parent_prec: int, *, right: bool, op: str) -> str:
    child_prec = _prec(child)
    if child_prec < parent_prec:
        return f"({text})"
    if right and child_prec == parent_prec and op in {"-", "/", "*"}:
        return f"({text})"
    return text


def _render(node: dict[str, Any], ocol: int, orow: int, sep: str, decimal: str) -> str:
    op = node["op"]
    if op == "num":
        value = node["value"]
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        text = str(value)
        if decimal == ",":
            return text.replace(".", ",")
        return text
    if op == "str":
        inner = node["value"].replace('"', '""')
        return f'"{inner}"'
    if op == "err":
        return node["value"]
    if op == "name":
        return _sheet_prefix(node) + node["value"]
    if op == "ref":
        return _render_ref(node, ocol, orow)
    if op == "range":
        if node.get("named"):
            a = _render(node["start"], ocol, orow, sep, decimal)
            b = _render(node["end"], ocol, orow, sep, decimal)
            return f"{a}:{b}"
        return _render_range(node, ocol, orow)
    if op == "unary":
        inner = _render(node["expr"], ocol, orow, sep, decimal)
        if _prec(node["expr"]) < _prec(node):
            inner = f"({inner})"
        return node["kind"] + inner
    if op == "percent":
        return _render(node["expr"], ocol, orow, sep, decimal) + "%"
    if op == "bin":
        left = _render(node["left"], ocol, orow, sep, decimal)
        right = _render(node["right"], ocol, orow, sep, decimal)
        prec = _prec(node)
        left = _paren(node["left"], left, prec, right=False, op=node["kind"])
        right = _paren(node["right"], right, prec, right=True, op=node["kind"])
        return left + node["kind"] + right
    if op == "func":
        args = sep.join(_render(a, ocol, orow, sep, decimal) for a in node["args"])
        return f"{node['name']}({args})"
    if op == "array":
        rows = (
            sep.join(_render(item, ocol, orow, sep, decimal) for item in row)
            for row in node["rows"]
        )
        return "{" + ";".join(rows) + "}"
    raise FormulaSyntaxError("cannot render")


def _sheet_prefix(node: dict[str, Any]) -> str:
    extra = ""
    if node.get("external"):
        extra = f"[{node['external']}]"
    sheet = node.get("sheet")
    if sheet:
        return f"{extra}{sheet}!"
    if extra and node.get("op") == "name":
        return extra + "!"
    return extra


def _render_ref(node: dict[str, Any], ocol: int, orow: int) -> str:
    body = _r1c1(
        node["col"],
        node["row"],
        node.get("abs_col", False),
        node.get("abs_row", False),
        ocol,
        orow,
    )
    return _sheet_prefix(node) + body


def _render_range(node: dict[str, Any], ocol: int, orow: int) -> str:
    prefix = _sheet_prefix(node)
    end_prefix = _sheet_prefix(node["end"])
    if node.get("col_only"):
        c1 = _r1c1(node["start"]["col"], 1, node["start"].get("abs_col", False), False, ocol, orow)
        c2 = _r1c1(node["end"]["col"], 1, node["end"].get("abs_col", False), False, ocol, orow)
        return prefix + c1[c1.index("C") :] + ":" + end_prefix + c2[c2.index("C") :]
    if node.get("row_only"):
        r1 = _r1c1(1, node["start"]["row"], False, node["start"].get("abs_row", False), ocol, orow)
        r2 = _r1c1(1, node["end"]["row"], False, node["end"].get("abs_row", False), ocol, orow)
        return prefix + r1[: r1.index("C")] + ":" + end_prefix + r2[: r2.index("C")]
    a = _render_ref(node["start"], ocol, orow)
    b = _render_ref(node["end"], ocol, orow)
    return prefix + a + ":" + b
