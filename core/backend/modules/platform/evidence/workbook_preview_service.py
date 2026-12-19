from __future__ import annotations

import json
import re
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.utils import coordinate_to_tuple, get_column_letter, range_boundaries
from openpyxl.xml.functions import iterparse

MAX_WORKBOOK_BYTES = 25 * 1024 * 1024
MAX_SHEETS = 6
MAX_ROWS_PER_SHEET = 250
MAX_COLUMNS_PER_SHEET = 80
MAX_TOTAL_CELLS = 12_000
MAX_COMPLETE_WORKBOOK_CELLS = 500_000


class WorkbookCapacityError(ValueError):
    """工作簿实际单元格范围超出整件读取上限。"""


def workbook_cell_capacity(book: Any) -> int:
    """在只读工作表的 XML 上核实际矩形。WPS 可能漏写维度，普通加载器会提前展开合并区域。"""
    total = 0
    for sheet in book.worksheets:
        height, width = int(sheet.max_row or 0), int(sheet.max_column or 0)
        row = column = 0
        with sheet._get_source() as stream:
            for event, element in iterparse(stream, events=("start", "end")):
                if event == "end":
                    element.clear()
                    continue
                tag = element.tag.rpartition("}")[2]
                if tag == "row":
                    row = int(float(element.get("r", row + 1)))
                    column = 0
                    height = max(height, row)
                elif tag == "c":
                    if "r" in element.attrib:
                        cell_row, column = coordinate_to_tuple(element.attrib["r"])
                    else:
                        cell_row, column = row, column + 1
                    height, width = max(height, cell_row), max(width, column)
                elif tag in {"mergeCell", "hyperlink"}:
                    _, _, last_col, last_row = range_boundaries(element.attrib["ref"])
                    height, width = max(height, last_row or 0), max(width, last_col or 0)
                if total + height * max(1, width) > MAX_COMPLETE_WORKBOOK_CELLS:
                    raise WorkbookCapacityError("document_exceeds_complete_cell_limit")
        total += height * max(1, width)
    return total


def _load_formatted_workbook(path: Path, *, data_only: bool):
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > 4096 or any(info.file_size > 128 * 1024 * 1024 for info in members) or sum(info.file_size for info in members) > 256 * 1024 * 1024:
            raise ValueError("document_workbook_expanded_size_exceeds_limit")
    with path.open("rb") as source:
        readonly = load_workbook(source, read_only=True, keep_links=False)
        try:
            workbook_cell_capacity(readonly)
        finally:
            readonly.close()
        source.seek(0)
        return load_workbook(source, data_only=data_only, keep_links=False)


def _color_css(color: Any) -> str | None:
    if color is None:
        return None
    color_type = str(getattr(color, "type", "") or "")
    value: str | None = None
    if color_type == "rgb":
        value = str(getattr(color, "rgb", "") or "")
    elif color_type == "indexed":
        indexed = getattr(color, "indexed", None)
        if isinstance(indexed, int) and 0 <= indexed < len(COLOR_INDEX):
            value = str(COLOR_INDEX[indexed] or "")
    if not value:
        return None
    value = value[-6:].upper()
    if value in {"000000", "FFFFFF"} and color_type != "rgb":
        return None
    return f"#{value}" if len(value) == 6 else None


def _cell_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _meaningful_fill(cell: Any) -> str | None:
    fill = getattr(cell, "fill", None)
    if fill is None or str(getattr(fill, "fill_type", "") or "") not in {"solid", "pattern", "gray125"}:
        return None
    color = _color_css(getattr(fill, "fgColor", None))
    return color if color not in {None, "#FFFFFF"} else None


def build_workbook_preview(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    if resolved.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("该附件不是可预览的 Excel 工作簿")
    if not resolved.is_file() or resolved.stat().st_size > MAX_WORKBOOK_BYTES:
        raise ValueError("Excel 附件不存在或文件过大")

    workbook = _load_formatted_workbook(resolved, data_only=False)
    sheets: list[dict[str, Any]] = []
    total_cells = 0
    try:
        for worksheet in workbook.worksheets[:MAX_SHEETS]:
            max_row = min(max(int(worksheet.max_row or 1), 1), MAX_ROWS_PER_SHEET)
            max_column = min(max(int(worksheet.max_column or 1), 1), MAX_COLUMNS_PER_SHEET)
            remaining = MAX_TOTAL_CELLS - total_cells
            if remaining <= 0:
                break
            max_column = min(max_column, remaining)
            max_row = min(max_row, remaining // max_column)
            total_cells += max_row * max_column

            columns = []
            for column_index in range(1, max_column + 1):
                letter = get_column_letter(column_index)
                dimension = worksheet.column_dimensions.get(letter)
                width = float(dimension.width or 10.0) if dimension else 10.0
                columns.append({"index": column_index, "width_px": max(52, min(280, int(width * 7.2 + 12))), "hidden": bool(dimension.hidden) if dimension else False})

            rows: list[dict[str, Any]] = []
            highlighted_rows: list[int] = []
            for row_index in range(1, max_row + 1):
                row_cells: list[dict[str, Any]] = []
                row_highlighted = False
                for column_index in range(1, max_column + 1):
                    cell = worksheet.cell(row=row_index, column=column_index)
                    fill = _meaningful_fill(cell)
                    row_highlighted = row_highlighted or bool(fill)
                    row_cells.append(
                        {
                            "value": _cell_value(cell.value),
                            "fill": fill,
                            "font_color": _color_css(getattr(cell.font, "color", None)),
                            "bold": bool(cell.font.bold),
                            "italic": bool(cell.font.italic),
                            "align": str(cell.alignment.horizontal or "general"),
                            "vertical_align": str(cell.alignment.vertical or "bottom"),
                            "wrap": bool(cell.alignment.wrap_text),
                            "number_format": str(cell.number_format or "General"),
                        }
                    )
                if row_highlighted:
                    highlighted_rows.append(row_index)
                row_dimension = worksheet.row_dimensions.get(row_index)
                rows.append({"index": row_index, "height_px": max(22, min(120, int((row_dimension.height or 15) * 1.34))) if row_dimension else 22, "hidden": bool(row_dimension.hidden) if row_dimension else False, "cells": row_cells})

            merges = []
            for merged in worksheet.merged_cells.ranges:
                if merged.min_row <= max_row and merged.min_col <= max_column:
                    merges.append(str(merged))
            sheets.append(
                {
                    "name": worksheet.title,
                    "source_rows": int(worksheet.max_row or 0),
                    "source_columns": int(worksheet.max_column or 0),
                    "preview_rows": max_row,
                    "preview_columns": max_column,
                    "columns": columns,
                    "rows": rows,
                    "highlighted_rows": highlighted_rows,
                    "merged_ranges": merges,
                    "freeze_panes": str(worksheet.freeze_panes or ""),
                    "auto_filter_ref": str(worksheet.auto_filter.ref or ""),
                    "table_refs": [str(table.ref) for table in worksheet.tables.values()],
                    "truncated": max_row < int(worksheet.max_row or 0) or max_column < int(worksheet.max_column or 0),
                }
            )
    finally:
        workbook.close()
    if not sheets:
        raise ValueError("Excel 附件没有可预览的工作表")
    return {"filename": resolved.name, "sheet_count": len(sheets), "sheets": sheets}


def _fill_merged_dates(rows: list[list[Any]], ranges: list[tuple[int, int, int, int]]) -> None:
    date_columns = {i for row in rows[:15] for i, value in enumerate(row) if "日期" in re.sub(r"[（(].*?[）)]", "", str(value or "")).replace(" ", "")}
    for start, stop, column, end_column in ranges:
        if end_column != column + 1 or column not in date_columns or start >= len(rows):
            continue
        value = rows[start][column]
        for row in rows[start + 1:stop]:
            if column < len(row):
                row[column] = value


def load_workbook_sheets(path: Path, *, data_only: bool = True, visible_only: bool = False, expand_merged_dates: bool = True) -> tuple[dict[str, list[list[Any]]], int]:
    """只读打开 canonical 原件，返回 (sheet 名 → 行列表, datemode)。"""

    if path.stat().st_size > MAX_WORKBOOK_BYTES:
        raise ValueError("document_exceeds_safe_file_limit")
    with path.open("rb") as source:
        is_legacy = source.read(8) == bytes.fromhex("d0cf11e0a1b11ae1")
    if is_legacy:
        import xlrd

        book = xlrd.open_workbook(str(path), formatting_info=True, ragged_rows=True, on_demand=True)
        try:
            if sum(sheet.nrows * sheet.ncols for sheet in book.sheets()) > MAX_COMPLETE_WORKBOOK_CELLS:
                raise ValueError("document_exceeds_complete_cell_limit")
            sheets = {
                sheet.name: [
                    [xlrd.xldate_as_datetime(cell.value, book.datemode) if cell.ctype == xlrd.XL_CELL_DATE else cell.value for cell in sheet.row(row)]
                    + [""] * (sheet.ncols - sheet.row_len(row))
                    for row in range(sheet.nrows)
                ]
                for sheet in book.sheets()
            }
            for name, rows in sheets.items():
                if expand_merged_dates:
                    _fill_merged_dates(rows, book.sheet_by_name(name).merged_cells)
                if visible_only:
                    info = book.sheet_by_name(name).rowinfo_map
                    sheets[name] = [row for index, row in enumerate(rows) if not getattr(info.get(index), "hidden", False)]
            return sheets, int(book.datemode)
        finally:
            book.release_resources()
    book = _load_formatted_workbook(path, data_only=data_only)
    try:
        sheets = {
            name: [list(row) for row in book[name].iter_rows(values_only=True)]
            for name in book.sheetnames
        }
        for name, rows in sheets.items():
            if expand_merged_dates:
                _fill_merged_dates(rows, [(r.min_row - 1, r.max_row, r.min_col - 1, r.max_col) for r in book[name].merged_cells.ranges])
            if visible_only:
                sheets[name] = [row for index, row in enumerate(rows, 1) if not book[name].row_dimensions[index].hidden]
        return sheets, int(book.epoch.year == 1904)
    finally:
        book.close()
