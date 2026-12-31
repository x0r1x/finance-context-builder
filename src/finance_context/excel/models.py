from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_serializer

BOOLEAN_CACHES = {"1": "TRUE", "0": "FALSE", "true": "TRUE", "false": "FALSE"}
# Old parsers included OOXML phonetic runs in shared and inline strings.
VISIBLE_TEXT_VERSION = "1"


class SheetInfo(BaseModel):
    name: str
    sheet_id: int
    hidden: bool = False
    hidden_rows: list[int] = Field(default_factory=list)
    outline_hidden_rows: list[int] = Field(default_factory=list)
    hidden_cols: list[int] = Field(default_factory=list)
    # Excel's default: the group summary sits below the detail rows.
    summary_below: bool = True
    # Horizontal merge spans, "B1:D1". Empty stays out of workbook.json.
    merges: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if data.get("summary_below", True):
            data.pop("summary_below", None)
        if not data.get("merges"):
            data.pop("merges", None)
        if not data.get("outline_hidden_rows"):
            data.pop("outline_hidden_rows", None)
        return data


class DefinedName(BaseModel):
    name: str
    formula: str
    hidden: bool = False
    # Sheet the name is local to. Workbook-scoped names omit it. Context publishes
    # it so two names with the same title stay distinct. Layout uses it for a switch.
    sheet: str | None = None

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if not data.get("sheet"):
            data.pop("sheet", None)
        return data


class WorkbookMeta(BaseModel):
    sheets: list[SheetInfo]
    # Only a fresh parse can certify the text in the associated raw cells.
    visible_text_version: str | None = None
    has_vba: bool = False
    has_xlm: bool = False
    externals: list[str] = Field(default_factory=list)
    locale_hint: str | None = None
    iterate: bool = False
    date1904: bool = False
    defined_names: list[DefinedName] = Field(default_factory=list)
    # One line per sheet whose cells are not strictly increasing in file order.
    # Empty stays out of workbook.json, so an ordered book keeps the same bytes.
    cell_order_warnings: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _slim(self, handler):
        data = handler(self)
        if data.get("visible_text_version") is None:
            data.pop("visible_text_version", None)
        if not data.get("cell_order_warnings"):
            data.pop("cell_order_warnings", None)
        return data


class CellPresence(BaseModel):
    sheet: str
    addr: str
    presence: Literal["populated", "styled_blank"]
    # Inclusive end row. Equal to the address row for one cell. A longer run is
    # consecutive styled blanks down one column.
    row_end: int | None = None


class RawCell(BaseModel):
    sheet: str
    row: int
    col: int
    addr: str
    formula_raw: str | None = None
    cached_value: str | None = None
    cache_type: str | None = None
    hidden: bool = False
    number_format: str | None = None
    comment: str | None = None
    shared_si: int | None = None
    shared_master: bool = False
    style_indent: int = 0
    outline_level: int = 0
    col_outline_level: int = 0
