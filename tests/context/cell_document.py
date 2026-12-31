"""Read the static document in the fixture dialect, preserving visible boundaries."""

import re

from lxml import etree, html
from markdown_it import MarkdownIt

_BREAKS = {"p", "div", "section", "article", "li", "hr", "pre", "blockquote"}


def styles(node):
    """Inline declarations only. Later declarations win at equal priority."""
    declarations = {}
    css = re.sub(r"/\*.*?\*/", "", node.get("style", ""), flags=re.S)
    for part in css.lower().split(";"):
        key, _, value = part.partition(":")
        key = key.strip()
        important = re.search(r"!\s*important\s*$", value)
        if important:
            value = value[: important.start()]
        value = value.strip()
        if key not in ("display", "visibility") or not value:
            continue
        if important or not declarations.get(key, (False,))[0]:
            declarations[key] = (bool(important), value)
    return {key: value for key, (_, value) in declarations.items()}


def suppressed(node):
    if not isinstance(node.tag, str) or node.tag in {"head", "script", "template", "style"}:
        return True
    display = styles(node).get("display")
    # The browser's [hidden] rule supplies a default display:none. An author
    # display overrides it, while visibility alone cannot undo display:none.
    if "hidden" in node.attrib and display in (None, "revert", "revert-layer"):
        return True
    return display == "none"


def project(node, inherited=True):
    style = styles(node)
    visibility = style.get("visibility", "inherit")
    if visibility in {"hidden", "collapse"}:
        visible = False
    elif visibility in {"visible", "initial"}:
        visible = True
    else:
        assert visibility in {"inherit", "unset"}, ("unknown visibility", visibility)
        visible = inherited
    if not visible:
        node.text = " " if node.text else None
    for child in list(node):
        if not visible:
            child.tail = " " if child.tail else None
        if suppressed(child):
            child.drop_tree()
            continue
        # visibility can be reset even below a hidden table or row.
        if not project(child, visible):
            # Unlike display:none, invisible glyphs still occupy space.
            if child.text or child.tag == "br":
                child.tail = " " + (child.tail or "")
            child.drop_tree()
    # A visible but empty span cannot reveal the invisible table around it.
    return visible or bool(node.text_content().strip())


def visible_document(tokens, parser):
    for i, token in enumerate(tokens):
        if token.nesting == 1 and token.tag in ("h2", "table"):
            token.attrSet("data-md-token", str(i))
        for part in token.children or [token]:
            if part.type in {"html_inline", "html_block"}:
                assert "data-md-token" not in part.content.lower(), "reserved Markdown marker"
    rendered = parser.renderer.render(tokens, parser.options, {})
    # Fragment parsing discards attributes on the html and body wrappers.
    root = html.Element("main")
    document = etree.HTML(rendered, parser=html.HTMLParser())
    if document is not None:  # empty and comment-only input have no document element
        root.append(document)
    project(root)
    return root


def pieces(node, *, outside=False, boundary="\n"):
    """Keep breaks between boxes distinct from literal text and explicit br tags."""
    if outside and node.tag in {"table", "pre", "code"}:
        yield boundary
        return
    if node.tag == "br":
        yield "\n"
        return
    # Outer display separates this box from its siblings. Inner display
    # separates grid/flex items, even for an inline-level container.
    display = set(styles(node).get("display", "").split())
    if display:
        block = "inline" not in display and bool(display & {
            "block", "list-item", "flex", "grid", "flow", "flow-root",
            "table", "table-row", "table-cell",
        })
    else:
        block = node.tag in _BREAKS
    items = display & {"grid", "inline-grid", "flex", "inline-flex"}
    if block:
        yield boundary
    yield node.text or ""
    for child in node:
        if items:
            yield boundary
        yield from pieces(child, outside=outside, boundary=boundary)
        if items:
            yield boundary
        yield child.tail or ""
    if block:
        yield boundary


def field_text(node):
    """A box at the edge of a cell adds no content. Never join two tokens across it."""
    result = []
    separated = False
    for part in pieces(node, boundary=None):
        if part is None:
            separated = True
        elif part:
            if separated and result and not (result[-1][-1].isspace() or part[0].isspace()):
                result.append(" ")
            result.append(part)
            separated = False
    return "".join(result)


_ADDRESS = re.compile(
    r"(?:\[[^\[\]\n]+!\$?[A-Za-z]{1,3}\$?[1-9]\d*\]|"
    r"(?<!\w)[\w.]+!\$?[A-Za-z]{1,3}\$?[1-9]\d*\b)"
)
_NUMBER = r"[-+−]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][-+−]?\d+)?%?"
_AMOUNT = re.compile(rf"(?<!\w)(?:{_NUMBER}(?:\s+\({_NUMBER}\))?|empty)(?!\w)")
# A trailing comma or full stop before a word is prose punctuation.
_UNIT_NUMBER = rf"(?<!\w){_NUMBER}(?<![.,])"
# Measured quantities are visible claims even when markup puts the
# citation in another box. A caption year or an isolated number isn't one.
_QUANTITY = re.compile(
    rf"{_UNIT_NUMBER}\s*(?:(?:тыс|млн|млрд)\.?\s*)?"
    r"(?:[kmgt]?j|[кмгт]?дж|[kmgt]?w(?:[·⋅* ]?h)?|[кмгт]?вт(?:[·⋅* ]?ч)?|руб\.?|шт\.?|т|м|pieces|"
    r"usd|eur|gbp|rub|chf|[$€₽£])(?!\w)",
    re.I,
)
# With a citation, accept arbitrary unit symbols and ratios as evidence of
# another claim. Do not need to resolve the unit or trust the published unit.
_SYMBOL = r"(?:[^\W\d_][^\W_]*\.?|[€$£₽%])"
_CITED_QUANTITY = re.compile(
    rf"{_UNIT_NUMBER}\s*(?:(?:тыс|млн|млрд|million|billion)\.?\s+)?"
    # Allow a qualified numerator (kg CO2e/kWh) without treating a pair of
    # ordinary words after a year as a compound measure.
    rf"{_SYMBOL}(?:\s+{_SYMBOL}(?=\s*[/·⋅*]))?"
    rf"(?:(?:\s*[/·⋅*]\s*|\s+(?:per|на)\s+){_SYMBOL})*$",
    re.I,
)
_YEAR_CAPTION = re.compile(r"\d{4}\s+(?:г\.?|год(?:а|у|ом)?|year)", re.I)
# A year needs an explicit calendar cue. A four-digit amount with a citation
# is still evidence, even if it could also denote a year.
_YEAR_PREFIX = re.compile(
    r"\b(?:за|на|в|год|период|обзор|отч[её]т|данные|сводка|"
    r"for|in|year|report|overview|summary|fy)"
    r"[\s:]+[12]\d{3}$", re.I,
)
_LITERAL_EXAMPLE = re.compile(r"<([a-z][\w-]*)\b[^>]*>.*?</\1\s*>", re.I)


def orphan(line):
    # Escaped tags survive as literal text. Actual tags have already become DOM nodes.
    line = _LITERAL_EXAMPLE.sub("", line)
    if line.lstrip().startswith("|") or _QUANTITY.search(line):
        return True
    if any(_AMOUNT.fullmatch(field.strip()) for field in line.split("|")[1:]):
        return True
    # Allow captions and address mentions. A value with its citation is another fact,
    # even after a label or inside a raw HTML block without Markdown source positions.
    for address in _ADDRESS.finditer(line):
        # Strip separators only at the citation boundary, after DOM projection.
        # Decimal punctuation and operators inside a unit remain significant.
        before = line[:address.start()].rstrip().rstrip(" :=—|,.;")
        after = line[address.end():].lstrip(" :=—|")
        if _AMOUNT.match(after):
            return True
        if _YEAR_PREFIX.search(before):
            continue
        if any(m.end() == len(before) for m in _AMOUNT.finditer(before)):
            return True
        measured = _CITED_QUANTITY.search(before)
        if measured and not _YEAR_CAPTION.fullmatch(measured[0]):
            return True
    return False


def markdown_tables(text, *, relations=None, bullets=None):
    parser = MarkdownIt().enable("table")
    tokens = parser.parse(text)
    root = visible_document(tokens, parser)
    if bullets is not None:
        bullets.extend("".join(pieces(item)).strip() for item in root.iter("li"))
    lines = text.splitlines()
    sections = {}
    section = None
    # Raw HTML blocks, tails and generated paragraphs are all visible to the reader.
    for line in "".join(pieces(root, outside=True)).splitlines():
        assert not orphan(line), ("Markdown header or orphan row", line)
    captions = set()
    for node in root.iter("h2", "p", "table"):
        if node.tag == "p":
            caption = "".join(pieces(node, outside=True)).strip()
            if relations is not None and caption == "Relations:":
                assert section in relations and section not in captions, (
                    "Markdown Relations",
                    section,
                )
                assert len(sections[section]) == 1, ("Markdown Relations order", section)
                captions.add(section)
            continue
        source = node.get("data-md-token")
        if node.tag == "h2":
            assert source is not None, "extra Markdown section"
            section = tokens[int(source) + 1].content
            assert "".join(pieces(node)) == section.replace("`", ""), (
                "Markdown section",
                section,
            )
            assert section not in sections, ("duplicate Markdown section", section)
            sections[section] = []
            continue
        assert source is not None, ("extra HTML table in Markdown", section, node.text_content())
        assert section is not None, "orphan Markdown table"
        table = [
            tuple(field_text(cell) for cell in row.iterchildren("th", "td"))
            for row in node.xpath("./thead/tr | ./tbody/tr | ./tfoot/tr | ./tr")
        ]
        assert table and table[0], ("Markdown header", section)
        width = len(table[0])
        assert all(len(row) == width for row in table), ("Markdown row width", section)
        start, stop = tokens[int(source)].map
        assert lines[start + 1] == "| " + " | ".join(["---"] * width) + " |", (
            "Markdown header",
            section,
        )
        # A Markdown reader can silently pad a short row or discard surplus cells.
        for line in lines[start:stop]:
            assert len(re.findall(r"(?<!\\)\|", line)) == width + 1, (
                "Markdown row width",
                section,
                line,
            )
        sections[section].append(table)
    if relations is not None:
        assert captions == relations, ("Markdown Relations captions", relations, captions)
    return sections
