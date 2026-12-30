"""Physical workbook identifiers. A case alias must not expand one letter into several."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from finance_context.excel.a1 import format_addr


def identifier_key(text: str) -> str:
    """Use context-free case pairs (including both sigmas), without ligature expansion."""
    folded = text.casefold()
    if len(folded) == len(text):
        return folded
    # Full folding maps ß and ẞ to ss. A one-letter lowercase mapping can
    # still link the two spellings without merging either one with ss.
    return "".join(_single_letter(c) for c in text)


def _single_letter(c: str) -> str:
    folded = c.casefold()
    if len(folded) == 1:
        return folded
    lower = c.lower()
    return lower if len(lower) == 1 else c


def _aliases(names: Iterable[str]) -> tuple[dict[str, str], set[str]]:
    unique = {}
    ambiguous = set()
    for name in names:
        key = identifier_key(name)
        if unique.setdefault(key, name) != name:
            ambiguous.add(key)
    for key in ambiguous:
        del unique[key]
    return unique, ambiguous


def unique_aliases(names: Iterable[str]) -> dict[str, str]:
    return _aliases(names)[0]


class IdentifierIndex:
    """Index one namespace. Exact spellings survive ambiguous aliases."""

    def __init__(self, names: Iterable[str]) -> None:
        self._exact = set(names)
        self.aliases, self._ambiguous = _aliases(self._exact)
        self._folded = {name.casefold() for name in self._exact}

    def resolve(self, name: str) -> str | None:
        if name in self._exact:
            return name
        return self.aliases.get(identifier_key(name))

    def ambiguous(self, name: str) -> bool:
        return name not in self._exact and identifier_key(name) in self._ambiguous

    def collides(self, name: str) -> bool:
        """Full folding can flag a suspect missing spelling, never select a target."""
        return name.casefold() in self._folded


class SheetNames(IdentifierIndex):
    def __init__(self, names: Iterable[str]) -> None:
        super().__init__(names)
        if self._ambiguous:
            logging.getLogger("finance_context.pipeline").warning(
                "sheet_alias_skip reason=ambiguous_case"
            )

    @classmethod
    def from_workbook(cls, meta: dict) -> SheetNames:
        return cls(
            str(s["name"] if isinstance(s, dict) else s.name) for s in meta.get("sheets") or []
        )

    def cell_reference(self, node: dict, current: str) -> str | None:
        """One physical cell at this position. Anchors affect shifts, not identity."""
        if node.get("op") != "ref" or node.get("external"):
            return None
        sheet = self.resolve(node.get("sheet", current))
        if sheet is None:
            return None
        return f"{sheet}!{format_addr(node['col'], node['row'])}"

    def range_start(self, name: str) -> str | None:
        # Keep ordinary dangling references, but diagnose an ambiguous
        # qualifier even when the second endpoint inherits it.
        if self.collides(name):
            return self.resolve(name)
        return name
