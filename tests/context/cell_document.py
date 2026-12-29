"""Read the static document in the fixture dialect, preserving visible boundaries."""

import re

from lxml import html
from markdown_it import MarkdownIt

_BREAKS = {"br", "p", "div", "section", "article", "li", "hr", "pre", "blockquote"}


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
        if (
            not isinstance(child.tag, str)
            or child.tag in {"script", "template", "style"}
            or "hidden" in child.attrib
            or styles(child).get("display") == "none"
        ):
            child.drop_tree()
            continue
        # visibility can be reset even below a hidden table or row.
        if not project(child, visible):
            # Unlike display:none, invisible glyphs still occupy space.
            if child.text or child.tag == "br":
                child.tail = " " + (child.tail or "")
            child.drop_tree()
    return visible or bool(len(node))


def visible_document(tokens, parser):
    for i, token in enumerate(tokens):
        if token.nesting == 1 and token.tag in ("h2", "table"):
            token.attrSet("data-md-token", str(i))
        for part in token.children or [token]:
            if part.type in {"html_inline", "html_block"}:
                assert "data-md-token" not in part.content.lower(), "reserved Markdown marker"
    rendered = parser.renderer.render(tokens, parser.options, {})
    root = html.fragment_fromstring(rendered, create_parent="main")
    project(root)
    return root


def pieces(node, *, outside=False):
    """Keep hard breaks, including ones inside addresses. Inline emphasis adds no break."""
    if outside and node.tag in {"table", "pre", "code"}:
        yield "\n"
        return
    block = node.tag in _BREAKS or styles(node).get("display") in {"block", "list-item", "flex"}
    if block:
        yield "\n"
    yield node.text or ""
    for child in node:
        yield from pieces(child, outside=outside)
        yield child.tail or ""
    if block and node.tag != "br":
        yield "\n"


def markdown_tables(text):
    parser = MarkdownIt().enable("table")
    tokens = parser.parse(text)
    root = visible_document(tokens, parser)
    lines = text.splitlines()
    sections = {}
    section = None
    # Raw HTML blocks, tails and generated paragraphs are all visible to the reader.
    for line in "".join(pieces(root, outside=True)).splitlines():
        assert not re.search(r"^\s*\||(?:\||^\s*[-+\d]).*\[[^]]+![A-Za-z]+\d+\]", line), (
            "Markdown header or orphan row",
            line,
        )
    for node in root.iter("h2", "table"):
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
            tuple("".join(pieces(cell)) for cell in row.iterchildren("th", "td"))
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
    return sections
