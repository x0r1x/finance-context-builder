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
        if key not in ("display", "visibility", "opacity") or not value:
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
    # A transparent box still occupies space. Unlike visibility, opacity
    # applies to the composited subtree, including explicitly visible children.
    if re.fullmatch(r"[+-]?(?:0+\.?0*|\.0+)%?", style.get("opacity", "")):
        node.text = " " if node.text_content() else None
        return False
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


def pieces(node, *, outside=False, boundary="\n", metadata=()):
    """Keep breaks between boxes distinct from literal text and explicit br tags."""
    if outside:
        # Only whole headings and warnings independently derived from OOXML
        # are metadata. The same words in ordinary prose still count.
        if node.tag in {"table", "pre"} or (
            node.tag in {"h2", "li"} and (node.tag, "".join(pieces(node)).strip()) in metadata
        ):
            yield "\n"
            return
        if node.tag == "code":
            yield " "
            return
    if node.tag == "br":
        yield " " if outside else "\n"
        return
    display = set(styles(node).get("display", "").split())
    # Atomic inline boxes have an outer boundary too. Only normal inline
    # flow and display:contents may join adjacent digits into one token.
    if not display or display in ({"revert"}, {"revert-layer"}):
        block = node.tag in _BREAKS
    else:
        block = display == {"flow"} or bool(
            display - {"inline", "flow", "contents", "initial", "unset"}
        )
    items = display & {"grid", "inline-grid", "flex", "inline-flex"}
    # CSS layout must separate tokens without detaching the unit or citation
    # from its claim. Distinct paragraphs and list entries remain independent.
    paragraph = node.tag in {"p", "li"} or (not display and node.tag in _BREAKS)
    edge = "\n" if outside and paragraph else boundary
    if block:
        yield edge
    text = node.text or ""
    yield text.replace("\n", " ") if outside else text
    for child in node:
        if items:
            yield boundary
        yield from pieces(child, outside=outside, boundary=boundary, metadata=metadata)
        if items:
            yield boundary
        tail = child.tail or ""
        yield tail.replace("\n", " ") if outside else tail
    if block:
        yield edge


def field_text(node):
    """A box at the edge of a cell adds no content. Never join two tokens across it."""
    result = []
    separated = False
    for part in pieces(node, boundary=None):
        if part is None:
            separated = True
        elif part:
            if separated and result:
                # Delimiters already separate a boxed citation. Keep a box
                # boundary *inside* an address, value or identifier observable.
                left, right = result[-1][-1], part[0]
                if not (left.isspace() or right.isspace() or left == "[" or right == "]"):
                    result.append(" ")
            result.append(part)
            separated = False
    return "".join(result)


def addresses(sheets):
    # Bare names with spaces are only known from the physical workbook.
    names = "|".join([*map(re.escape, sheets), r"[\w.]+"])
    cell = r"!\$?[A-Za-z]{1,3}\$?[1-9]\d*"
    return re.compile(rf"\[[^\[\]\n]+{cell}\]|(?<!\w)(?:{names}){cell}\b")


_ADDRESS = addresses(())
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
# A preposition alone ("прирост на 2037") cannot identify a calendar.
# Consume just the dated caption, leaving other numbers on the same line.
_CALENDAR = re.compile(
    r"\b(?:[12]\d{3}\s+(?:г|год(?:а|у|ом)?|year)\b(?!\s*[/·⋅*])|"
    r"(?:(?:план|прогноз|обзор|отч[её]т|данные|сводка|итоги|результаты)(?:\s+(?:на|за|в))?|год|период|"
    r"(?:report|overview|summary|results|forecast|plan)(?:\s+for)?|in|year|fy)"
    r"[\s:]+[12]\d{3}(?=\s*(?:$|[.,;:!?](?!\d))))", re.I,
)
_CITED_VALUE = re.compile(rf"(?<!\w)(?:{_NUMBER}|empty\b)")
_LITERAL_EXAMPLE = re.compile(r"<([a-z][\w-]*)\b[^>]*>.*?</\1\s*>", re.I)


def orphan(line, address=_ADDRESS):
    # Escaped tags survive as literal text. Actual tags have already become DOM nodes.
    line = _LITERAL_EXAMPLE.sub("", line)
    # Identifiers can contain both numbers and units. Inspect only the prose
    # around them, on either side, without guessing the vocabulary of a unit.
    prose, citations = address.subn(" ", line)
    if prose.lstrip().startswith("|") or _QUANTITY.search(prose):
        return True
    if any(_AMOUNT.fullmatch(field.strip()) for field in prose.split("|")[1:]):
        return True
    return bool(citations and _CITED_VALUE.search(_CALENDAR.sub(" ", prose)))


def markdown_tables(text, *, relations=None, bullets=None, metadata=(), sheets=()):
    parser = MarkdownIt().enable("table")
    tokens = parser.parse(text)
    root = visible_document(tokens, parser)
    if bullets is not None:
        bullets.extend("".join(pieces(item)).strip() for item in root.iter("li"))
    lines = text.splitlines()
    sections = {}
    section = None
    # Raw HTML blocks, tails and generated paragraphs are all visible to the reader.
    address = addresses(sheets)
    visible = pieces(root, outside=True, boundary=" ", metadata=metadata)
    for line in "".join(visible).splitlines():
        assert not orphan(line, address), ("Markdown header or orphan row", line)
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
