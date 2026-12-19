"""Shared original-file reading for message, mail and employee evidence channels."""
from __future__ import annotations

from functools import partial
from io import BytesIO
import json
import hashlib
from html.parser import HTMLParser
import re
from pathlib import Path
import shutil
import subprocess
import sys
from threading import BoundedSemaphore
import tempfile
from typing import Any

from openpyxl import load_workbook
if __name__ == "__main__":
    # 解析子进程不导入后端配置、站点环境或账本客户端。
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from workbook_preview_service import MAX_WORKBOOK_BYTES, WorkbookCapacityError, load_workbook_sheets, workbook_cell_capacity
else:
    from backend.kernel.runtime.public import repository_root
    from .workbook_preview_service import MAX_WORKBOOK_BYTES, WorkbookCapacityError, load_workbook_sheets, workbook_cell_capacity

stable_json = partial(json.dumps, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
VISION_SOURCE = (Path() if __name__ == "__main__" else repository_root()) / "scripts" / "office_archive_vision_ocr.swift"
DEFAULT_VISION_TOOL = (Path() if __name__ == "__main__" else Path(tempfile.gettempdir())) / "bizhub-source-file-vision-ocr"
TEXT_EXTENSIONS = {".csv", ".htm", ".html", ".json", ".txt", ".xml"}
IMAGE_EXTENSIONS = {".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
DOCUMENT_EXTENSIONS = TEXT_EXTENSIONS | {".doc", ".docx", ".xls", ".xlsm", ".xlsx", ".pdf", ".ppt", ".pptx", ".rtf", ".wps", ".ofd"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | DOCUMENT_EXTENSIONS | {".wav"}


def _mail_html_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


class _MailHtmlTableParser(HTMLParser):
    """Extract Outlook narrative and complete row/cell structure."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.narrative: list[str] = []
        self.tables: list[list[list[str]]] = []
        self._body_depth = 0
        self._suppressed_depth = 0
        self._table_depth = 0
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(
        self,
        tag: str,
        _attrs: list[tuple[str, str | None]],
    ) -> None:
        name = tag.casefold()
        if name == "body":
            self._body_depth += 1
        if name in {"head", "style", "script"}:
            self._suppressed_depth += 1
            return
        if name == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._table = []
            return
        if self._table_depth == 1 and name == "tr":
            self._row = []
            return
        if (
            self._table_depth == 1
            and name in {"td", "th"}
            and self._row is not None
        ):
            self._cell = []
            return
        if name == "br":
            if self._cell is not None:
                self._cell.append(" ")
            elif self._body_depth and not self._table_depth:
                self.narrative.append("\n")
        elif (
            name in {"p", "div", "li"}
            and self._body_depth
            and not self._table_depth
        ):
            self.narrative.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.casefold()
        if name in {"head", "style", "script"}:
            self._suppressed_depth = max(0, self._suppressed_depth - 1)
            return
        if (
            self._table_depth == 1
            and name in {"td", "th"}
            and self._cell is not None
            and self._row is not None
        ):
            self._row.append(_mail_html_text("".join(self._cell)))
            self._cell = None
            return
        if self._table_depth == 1 and name == "tr" and self._row is not None:
            if any(self._row):
                assert self._table is not None
                self._table.append(self._row)
            self._row = None
            self._cell = None
            return
        if name == "table" and self._table_depth:
            if self._table_depth == 1:
                if self._table:
                    self.tables.append(self._table)
                self._table = None
                self._row = None
                self._cell = None
            self._table_depth -= 1
            return
        if name == "body":
            self._body_depth = max(0, self._body_depth - 1)
        elif (
            name in {"p", "div", "li"}
            and self._body_depth
            and not self._table_depth
        ):
            self.narrative.append("\n")

    def handle_data(self, data: str) -> None:
        if self._suppressed_depth:
            return
        if self._cell is not None:
            self._cell.append(data)
        elif self._body_depth and not self._table_depth:
            self.narrative.append(data)


def read_mail_body(content: str) -> tuple[str, list[list[list[str]]]]:
    """读完整邮件（包括引用）；表格按行列保留空单元格，叙述和表格只各取一次。"""
    parser = _MailHtmlTableParser()
    parser.feed("<body>" + content + "</body>")
    parser.close()
    return _mail_html_text("".join(parser.narrative)), parser.tables


class SourceFileReadError(ValueError):
    def __init__(self, message: str, *, category: str = "source_manifest", retryable: bool = False):
        super().__init__(message)
        self.category, self.retryable = category, retryable

MAX_TEXT_ATTACHMENT_BYTES = 5 * 1024 * 1024
# Hard budgets for the bounded supervisor window reads; an explicit window may
# never widen past these, and windowed workbooks additionally pass the ZIP
# expansion pre-check before openpyxl materializes shared strings/styles.
PDF_WINDOW_MAX_PAGES = 10
WORKBOOK_WINDOW_MAX_ROWS = 200
WORKBOOK_WINDOW_MAX_COLUMNS = 64
# Merged-range metadata is coordinates only, but still bounded in entry count
# so a sheet with thousands of window-intersecting merges cannot grow the
# window read without limit.
WORKBOOK_WINDOW_MERGED_RANGE_MAX = 64
WORKBOOK_WINDOW_MEMBER_COUNT_MAX = 4096
WORKBOOK_WINDOW_MEMBER_UNCOMPRESSED_MAX = 128 * 1024 * 1024
WORKBOOK_WINDOW_TOTAL_UNCOMPRESSED_MAX = 256 * 1024 * 1024

def _complete_workbook_text(path: Path) -> tuple[str, dict[str, Any]]:
    """Serialize whole-workbook rows; oversize inputs fail instead of truncate.

    The business agent's whole-workbook contract (all sheets, every row,
    formula sources, 500k-cell capacity refusal) lives here unchanged; the
    bounded supervisor window read is :func:`_workbook_window_text`.
    """

    if path.stat().st_size > MAX_WORKBOOK_BYTES:
        raise SourceFileReadError(
            "source_file_workbook_exceeds_safe_file_limit",
            category="source_manifest",
            retryable=False,
        )
    _workbook_zip_window_budget_error(path)
    workbook = load_workbook(
        BytesIO(path.read_bytes()),
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    lines: list[str] = []
    total_cells = 0
    total_rows = 0
    try:
        sheet_shapes = [
            {
                "name": worksheet.title,
                "rows": int(worksheet.max_row or 0),
                "columns": int(worksheet.max_column or 0),
            }
            for worksheet in workbook.worksheets
        ]
        try:
            total_cells = workbook_cell_capacity(workbook)
        except WorkbookCapacityError as exc:
            raise SourceFileReadError("source_file_workbook_exceeds_complete_cell_limit") from exc
        lines.append(
            stable_json(
                {
                    "schema_version": "source_file_workbook_complete_rows.v1",
                    "filename": path.name,
                    "sheet_count": len(sheet_shapes),
                    "sheets": sheet_shapes,
                    "truncated": False,
                }
            )
        )
        for worksheet, shape in zip(workbook.worksheets, sheet_shapes, strict=True):
            worksheet.reset_dimensions()
            shape["rows"], shape["columns"] = 0, 0
            for row_index, row in enumerate(
                worksheet.iter_rows(),
                start=1,
            ):
                shape["rows"] = row_index
                shape["columns"] = max(shape["columns"], len(row))
                cells = [
                    {
                        "column": cell.column_letter,
                        "value": cell.value,
                    }
                    for cell in row
                    if cell.value not in (None, "")
                ]
                # Row ordinals are retained even for blank rows; semantic
                # windows may split the resulting line stream without losing
                # table order.
                lines.append(
                    stable_json(
                        {
                            "sheet": shape["name"],
                            "row": row_index,
                            "cells": cells,
                        }
                    )
                )
                total_rows += 1
    finally:
        workbook.close()
    if not lines:
        raise SourceFileReadError(
            "source_file_workbook_has_no_worksheets",
            category="source_manifest",
            retryable=False,
        )
    lines[0] = stable_json({"schema_version": "source_file_workbook_complete_rows.v1", "filename": path.name, "sheet_count": len(sheet_shapes), "sheets": sheet_shapes, "truncated": False})
    return "\n".join(lines), {
        "preview_status": "workbook_complete_rows",
        "preview_truncated": False,
        "source_sheet_count": len(sheet_shapes),
        "source_row_count": total_rows,
        "source_cell_capacity": total_cells,
    }

def _validate_window_bounds(start: int, end: int, *, limit: int, unit: str) -> None:
    """Hard window contract: explicit ranges validate, they are never widened."""

    if start < 1 or end < start:
        raise ValueError(
            f"窗口起止无效：需要 1<=start<=end（收到 {start}..{end}）。"
        )
    if end - start + 1 > limit:
        raise ValueError(
            f"窗口跨度超过上限：{start}..{end} 共 {end - start + 1} {unit}，"
            f"单次最多 {limit} {unit}；请缩小范围分次读取。"
        )

def _workbook_zip_window_budget_error(path: Path) -> None:
    """Refuse window reads whose ZIP expands past the fixed budgets.

    openpyxl materializes shared strings and styles before any worksheet row
    is iterated, so a small compressed workbook can still exhaust memory;
    the member sizes are checked from the ZIP directory instead.
    """

    import zipfile

    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > WORKBOOK_WINDOW_MEMBER_COUNT_MAX:
                raise SourceFileReadError(
                    "source_file_workbook_member_count_exceeds_window_limit:"
                    f"{len(members)}>{WORKBOOK_WINDOW_MEMBER_COUNT_MAX}",
                    category="source_manifest",
                    retryable=False,
                )
            total = 0
            for info in members:
                size = int(info.file_size or 0)
                if size > WORKBOOK_WINDOW_MEMBER_UNCOMPRESSED_MAX:
                    raise SourceFileReadError(
                        "source_file_workbook_member_exceeds_window_limit:"
                        f"{info.filename}:{size}",
                        category="source_manifest",
                        retryable=False,
                    )
                total += size
    except zipfile.BadZipFile as exc:
        raise SourceFileReadError(
            f"source_file_workbook_not_a_zip:{type(exc).__name__}",
            category="source_manifest",
            retryable=False,
        ) from exc
    if total > WORKBOOK_WINDOW_TOTAL_UNCOMPRESSED_MAX:
        raise SourceFileReadError(
            "source_file_workbook_expanded_size_exceeds_window_limit:"
            f"{total}>{WORKBOOK_WINDOW_TOTAL_UNCOMPRESSED_MAX}",
            category="source_manifest",
            retryable=False,
        )

def _workbook_merged_range_metadata(
    path: Path,
    sheet_xml_member: str,
    *,
    row_start: int,
    row_end: int,
) -> tuple[list[dict[str, Any]], int]:
    """Bounded merged-range coordinates read straight from the sheet XML.

    Read-only worksheets never materialize merged cells — that coordinate
    expansion is exactly what this window read refuses — so the ranges
    intersecting the window are taken from the ZIP member itself: coordinate
    metadata only, a bounded number of entries, and no cell object is ever
    created for the covered area. One huge range stays one bounded entry.
    """

    import zipfile
    from xml.etree.ElementTree import iterparse

    from openpyxl.utils import range_boundaries

    entries: list[dict[str, Any]] = []
    relevant = 0
    try:
        with zipfile.ZipFile(path) as archive:
            with archive.open(sheet_xml_member) as sheet_stream:
                for _event, element in iterparse(sheet_stream, events=("end",)):
                    if element.tag.rpartition("}")[2] == "mergeCell":
                        ref = str(element.get("ref") or "")
                        try:
                            min_col, min_row, _max_col, max_row = range_boundaries(ref)
                        except ValueError:
                            pass
                        else:
                            if not (max_row < row_start or min_row > row_end):
                                relevant += 1
                                if len(entries) < WORKBOOK_WINDOW_MERGED_RANGE_MAX:
                                    entries.append({
                                        "range": ref,
                                        "anchor_row": int(min_row),
                                        "anchor_column_index": int(min_col),
                                    })
                    element.clear()
    except (zipfile.BadZipFile, KeyError, RuntimeError, OSError) as exc:
        raise SourceFileReadError(
            f"source_file_workbook_sheet_xml_unavailable:{type(exc).__name__}",
            category="source_manifest",
            retryable=False,
        ) from exc
    return entries, relevant

def _workbook_window_text(
    path: Path,
    *,
    sheet: str | None,
    row_start: int,
    row_end: int,
) -> tuple[str, dict[str, Any]]:
    """One bounded single-sheet window with its merged-range annotations.

    The workbook stays ``read_only``: openpyxl's normal loader instantiates a
    MergedCell for every coordinate of every merged range, so one small XML
    carrying ``A1:XFD1048576`` — on the selected sheet or any other — would
    exhaust memory before any row budget could act. Merged ranges that
    intersect the window come from the sheet XML as bounded coordinate
    metadata instead, and keep their anchor value even when the anchor row
    sits before the requested start, so a window on rows 2-4 still shows the
    D1 remark that governs those rows.
    """

    from openpyxl.utils import get_column_letter

    if path.stat().st_size > MAX_WORKBOOK_BYTES:
        raise SourceFileReadError(
            "source_file_workbook_exceeds_safe_file_limit",
            category="source_manifest",
            retryable=False,
        )
    _workbook_zip_window_budget_error(path)
    workbook = load_workbook(
        BytesIO(path.read_bytes()),
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    try:
        sheet_shapes = [
            {
                "name": worksheet.title,
                "rows": int(worksheet.max_row or 0),
                "columns": int(worksheet.max_column or 0),
            }
            for worksheet in workbook.worksheets
        ]
        total_cells = sum(item["rows"] * item["columns"] for item in sheet_shapes)
        if sheet is not None:
            selected = [
                (worksheet, shape)
                for worksheet, shape in zip(workbook.worksheets, sheet_shapes, strict=True)
                if shape["name"] == sheet
            ]
            if not selected:
                raise SourceFileReadError(
                    f"source_file_workbook_sheet_not_found:{sheet}",
                    category="source_manifest",
                    retryable=False,
                )
        else:
            # A row window without a sheet is the first sheet plus the small
            # roster above; never the same span on every sheet at once.
            selected = [(workbook.worksheets[0], sheet_shapes[0])] if sheet_shapes else []
        if not selected:
            raise SourceFileReadError(
                "source_file_workbook_has_no_worksheets",
                category="source_manifest",
                retryable=False,
            )
        worksheet, shape = selected[0]
        merged_entries, merged_relevant = _workbook_merged_range_metadata(
            path, worksheet._worksheet_path, row_start=row_start, row_end=row_end,
        )
        wanted_anchors = {
            (entry["anchor_row"], entry["anchor_column_index"])
            for entry in merged_entries
        }
        anchor_values: dict[tuple[int, int], Any] = {}
        # Read at most the capped anchor cells, never the sparse rows/columns
        # between an early remark and a distant requested window.
        for anchor_row, anchor_col in (coord for coord in wanted_anchors if coord[0] < row_start):
            anchor_values[(anchor_row, anchor_col)] = worksheet.cell(row=anchor_row, column=anchor_col).value
        row_lines: list[str] = []
        total_rows = 0
        nonempty_rows = 0
        cells_beyond_column_budget = 0
        for row_index, row in enumerate(
            worksheet.iter_rows(min_row=row_start, max_row=row_end),
            start=row_start,
        ):
            cells = []
            for cell in row:
                if cell.value in (None, ""):
                    continue
                coord = (cell.row, cell.column)
                if coord in wanted_anchors:
                    anchor_values[coord] = cell.value
                if cell.column > WORKBOOK_WINDOW_MAX_COLUMNS:
                    cells_beyond_column_budget += 1
                    continue
                cells.append({"column": cell.column_letter, "value": cell.value})
            row_lines.append(stable_json({
                "sheet": shape["name"],
                "row": row_index,
                "cells": cells,
            }))
            total_rows += 1
            if cells:
                nonempty_rows += 1
    finally:
        workbook.close()
    sheet_max_row = int(shape["rows"])
    merged_ranges = [
        {
            "range": entry["range"],
            "anchor_row": entry["anchor_row"],
            "anchor_column": get_column_letter(entry["anchor_column_index"]),
            "anchor_value": anchor_values.get(
                (entry["anchor_row"], entry["anchor_column_index"]),
            ),
        }
        for entry in merged_entries
    ]
    merged_anchor_nonempty_count = sum(
        1 for item in merged_ranges if item["anchor_value"] not in (None, "")
    )
    # One completeness truth shared by the text header and the summary: every
    # way this window did NOT cover the sheet is listed, and ``truncated`` is
    # exactly "some coverage exists beyond this window".
    coverage = {
        "unread_rows_before_window": max(0, min(row_start - 1, sheet_max_row)),
        "rows_beyond_window": max(0, sheet_max_row - row_end),
        "other_sheet_count": max(0, len(sheet_shapes) - 1),
        "cells_beyond_column_budget": cells_beyond_column_budget,
        "merged_ranges_capped": merged_relevant > len(merged_entries),
    }
    truncated = any(bool(value) for value in coverage.values())
    lines = [stable_json({
        "schema_version": "source_file_workbook_complete_rows.v1",
        "filename": path.name,
        "sheet_count": len(sheet_shapes),
        "sheets": sheet_shapes,
        "truncated": truncated,
        "selected_sheet": shape["name"],
        "row_window": {"start": row_start, "end": row_end},
        "merged_ranges": merged_ranges,
        **coverage,
    })]
    lines.extend(row_lines)
    return "\n".join(lines), {
        "preview_status": "workbook_window_rows",
        "preview_truncated": truncated,
        "source_sheet_count": len(sheet_shapes),
        "selected_sheet": shape["name"],
        "sheet_max_row": sheet_max_row,
        "row_window": {"start": row_start, "end": row_end},
        "returned_row_count": total_rows,
        "returned_nonempty_row_count": nonempty_rows,
        "merged_range_count": merged_relevant,
        "merged_anchor_nonempty_count": merged_anchor_nonempty_count,
        "source_cell_capacity": total_cells,
        **coverage,
    }

def read_pdf_text(
    path: Path,
    *,
    page_window: tuple[int, int] | None = None,
    page_markers: bool = True,
) -> tuple[str, dict[str, Any]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        return "", {"preview_error": f"pypdf_missing:{exc}"}
    try:
        reader = PdfReader(BytesIO(path.read_bytes()))
    except Exception as exc:
        return "", {"preview_error": f"pdf_open:{type(exc).__name__}:{exc}"}
    total_pages = len(reader.pages)
    if page_window is None:
        window_start, window_end = 1, total_pages
    else:
        window_start = max(1, int(page_window[0]))
        window_end = min(total_pages, int(page_window[1]))
    pages: list[str] = []
    errors: list[int] = []
    pages_with_text: list[int] = []
    pages_without_text: list[int] = []
    blank_pages: list[int] = []
    for index, page in enumerate(reader.pages, start=1):
        if index < window_start or index > window_end:
            continue
        try:
            extracted = page.extract_text() or ""
            if extracted.strip():
                pages_with_text.append(index)
            else:
                pages_without_text.append(index)
                contents = page.get_contents()
                if not page.get("/Annots") and (contents is None or not contents.operations):
                    blank_pages.append(index)
            pages.append(f"[page {index}]\n{extracted}" if page_markers else extracted)
        except Exception:
            errors.append(index)
            pages.append(f"[page {index}]\n[unavailable]")
    return "\n\n".join(pages), {
        "page_count": total_pages,
        "unavailable_pages": errors,
        # Structured page outcomes: callers judge evidence from these, not
        # from whether marker strings survive in the joined text.
        "pages_with_text": pages_with_text,
        "pages_without_text": pages_without_text,
        "blank_pages": blank_pages,
        **({"page_window": {"start": window_start, "end": window_end}} if page_window is not None else {}),
    }

def ensure_vision_tool(tool: Path) -> None:
    if tool.is_file() and tool.stat().st_mtime_ns >= VISION_SOURCE.stat().st_mtime_ns:
        return
    tool.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["swiftc", "-O", "-framework", "Vision", str(VISION_SOURCE), "-o", str(tool)],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "swiftc failed")[-1500:])

def run_vision_ocr(
    entries: list[dict[str, Any]], tool: Path = DEFAULT_VISION_TOOL, timeout_seconds: int = 900,
) -> dict[int, dict[str, Any]]:
    if not entries:
        return {}
    ensure_vision_tool(tool)
    with tempfile.TemporaryDirectory(prefix="office-evidence-ocr-") as temp_name:
        temp = Path(temp_name)
        input_path = temp / "input.json"
        output_path = temp / "output.jsonl"
        input_path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            [str(tool), str(input_path), str(output_path)],
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "Vision OCR failed")[-1500:])
        return {
            int(payload["archive_file_id"]): payload
            for payload in (
                json.loads(line)
                for line in output_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        }

def decode_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")

def extract_docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    lines = [paragraph.text for paragraph in doc.paragraphs if paragraph.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            lines.append(" | ".join(cell.text.strip().replace("\n", " ") for cell in row.cells))
    return "\n".join(lines)

def extract_pptx(path: Path) -> str:
    from pptx import Presentation

    presentation = Presentation(str(path))
    lines: list[str] = []
    for index, slide in enumerate(presentation.slides, 1):
        lines.append(f"## 幻灯片 {index}")
        for shape in slide.shapes:
            if hasattr(shape, "text") and str(shape.text).strip():
                lines.append(str(shape.text).strip())
    return "\n".join(lines)

def _find_soffice(explicit: str | None = None) -> str | None:
    candidates = (explicit, shutil.which("soffice"), shutil.which("libreoffice"), "/opt/homebrew/bin/soffice",
                  "/Applications/LibreOffice.app/Contents/MacOS/soffice", "/usr/bin/soffice", "/usr/bin/libreoffice")
    return next((str(c) for c in candidates if c and Path(c).is_file()), None)


def convert_with_soffice(path: Path, extension: str, destination: Path, soffice: str) -> Path:
    target_format = {".xls": "xlsx", ".xlsx": "xlsx", ".xlsm": "xlsx", ".ppt": "pptx", ".pptx": "pptx",
                     ".wps": "docx", ".doc": "docx", ".docx": "docx", ".rtf": "docx"}[extension]
    profile_dir, out_dir = destination / "lo_profile", destination / "lo_out"
    profile_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [soffice, "--headless", "--norestore", f"-env:UserInstallation=file://{profile_dir.as_posix()}",
           "--convert-to", target_format, "--outdir", str(out_dir), str(path)]
    proc = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=30)
    candidates = sorted(out_dir.glob(f"*.{target_format}"))
    if proc.returncode != 0 or not candidates:
        raise RuntimeError((proc.stderr or proc.stdout or "soffice conversion failed")[-500:])
    return candidates[0]


def extract_ofd(path: Path) -> str:
    import zipfile
    from defusedxml import ElementTree

    lines: list[str] = []
    with zipfile.ZipFile(path) as archive:
        pages = sorted(n for n in archive.namelist() if n.casefold().endswith(".xml") and "/pages/" in f"/{n.casefold()}")
        for idx, member in enumerate(pages, 1):
            root = ElementTree.fromstring(archive.read(member), forbid_dtd=True, forbid_entities=True, forbid_external=True)
            tokens = [str(el.text).strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "TextCode" and str(el.text or "").strip()]
            if tokens:
                lines.append(f"[page {idx}]\n" + " ".join(tokens))
    return "\n\n".join(lines)

_PARSERS = BoundedSemaphore(2)


def _restrict_parser() -> None:
    import resource

    for key, bound in ((resource.RLIMIT_CPU, 12), (resource.RLIMIT_FSIZE, 32 << 20),
                       (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(key, (bound, bound))
    if sys.platform == "darwin":  # 外层 sandbox-exec 在启动解释器前即生效。
        return
    if sys.platform != "linux":
        raise SourceFileReadError("系统不支持受限解析")
    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
    import ctypes as c

    sec = c.CDLL("libseccomp.so.2")
    sec.seccomp_init.restype = c.c_void_p
    ctx = c.c_void_p(sec.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not ctx:
        raise SourceFileReadError("无法隔离解析器")
    try:
        for name in ("socket", "socketpair", "connect", "execve", "execveat", "clone", "clone3",
                     "ptrace", "process_vm_readv", "io_uring_setup"):
            number = sec.seccomp_syscall_resolve_name(name.encode())
            if number < 0 or sec.seccomp_rule_add(ctx, 0x50001, number, 0):  # SCMP_ACT_ERRNO(EPERM)
                raise SourceFileReadError("无法限制解析器外联")
        if sec.seccomp_load(ctx):
            raise SourceFileReadError("无法限制解析器外联")
    finally:
        sec.seccomp_release(ctx)


MAX_IMAGE_PIXELS = 100_000_000
_ALLOWED_IMAGE_FORMATS = frozenset({"BMP", "GIF", "HEIF", "JPEG", "MPO", "PNG", "TIFF", "WEBP"})


def _check_xml(raw: bytes) -> None:
    from defusedxml import ElementTree

    depth = 0
    for event, elem in ElementTree.iterparse(BytesIO(raw), events=("start", "end"),
                                              forbid_dtd=True, forbid_entities=True, forbid_external=True):
        if event == "start":
            depth += 1
            if depth > 128:
                raise SourceFileReadError("文档层数超限")
        else:
            depth -= 1
            elem.clear()


_SAFE_PDF_ATTACHMENT_EXTS = frozenset({".xml", ".ofd", ".txt", ".json", ".csv", ".pdf"})
_FORBIDDEN_PDF_KEYS = frozenset({"/JavaScript", "/JS", "/Launch", "/SubmitForm", "/ImportData", "/RichMedia"})
_FORBIDDEN_PDF_ACTIONS = _FORBIDDEN_PDF_KEYS | frozenset({"/GoToE", "/GoToR"})


def _pdf_has_active_content(reader: Any) -> bool:
    def deref(obj: Any) -> Any:
        return obj.get_object() if hasattr(obj, "get_object") else obj

    def dangerous(obj: Any, seen: set[int], depth: int = 0) -> bool:
        target = deref(obj)
        if depth > 12 or id(target) in seen:
            return depth > 12
        seen.add(id(target))
        if isinstance(target, dict):
            if (_FORBIDDEN_PDF_KEYS.intersection(target)
                    or str(target.get("/S") or "") in _FORBIDDEN_PDF_ACTIONS
                    or str(target.get("/Subtype") or "") == "/RichMedia"):
                return True
            return any(dangerous(v, seen, depth + 1) for k, v in target.items()
                       if k in {"/OpenAction", "/AA", "/A", "/Next", "/Names", "/AcroForm", "/Fields", "/JavaScript", "/JS"})
        return isinstance(target, (list, tuple)) and any(dangerous(x, seen, depth + 1) for x in target[:256])

    try:
        if any(Path(str(n)).suffix.casefold() not in _SAFE_PDF_ATTACHMENT_EXTS for n in (reader.attachments or {})):
            return True
        seen: set[int] = set()
        root = deref(getattr(reader, "root_object", None))
        if isinstance(root, dict) and ({"/OpenAction", "/AA"}.intersection(root) or dangerous(root, seen)):
            return True
        for page in reader.pages:
            po = deref(page)
            if not isinstance(po, dict):
                continue
            annots = deref(po.get("/Annots"))
            if "/AA" in po or (isinstance(annots, (list, tuple)) and any(
                    isinstance(ao := deref(a), dict) and ("/AA" in ao or dangerous(ao.get("/A"), seen)) for a in annots)):
                return True
    except Exception:  # noqa: BLE001
        return True
    return False


def _check_original(path: Path) -> None:
    import zipfile
    from PIL import Image

    ext = path.suffix.casefold()
    with path.open("rb") as stream:
        magic = stream.read(16)
    if ext == ".wav":
        import wave
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            if (not frames or frames > 600 * audio.getframerate() or audio.getnchannels() > 2
                    or len(audio.readframes(frames)) != frames * audio.getnchannels() * audio.getsampwidth()):
                raise SourceFileReadError("录音不完整或超过十分钟")
    elif ext in IMAGE_EXTENSIONS:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(path) as image:
            if (image.format not in _ALLOWED_IMAGE_FORMATS
                    or image.width * image.height * getattr(image, "n_frames", 1) > MAX_IMAGE_PIXELS):
                raise SourceFileReadError("图像格式不符或像素超限")
            image.verify()
    elif ext == ".xls":
        from xlrd.compdoc import CompDoc
        if not magic.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
            raise SourceFileReadError("旧工作簿格式不符")
        compound = CompDoc(path.read_bytes())
        if (not any(entry.name in ("Workbook", "Book") for entry in compound.dirlist)
                or any(entry.name.casefold() in {"vba", "_vba_project_cur", "macros", "objectpool"}
                       for entry in compound.dirlist)):
            raise SourceFileReadError("旧工作簿含宏或嵌入对象")
    elif ext in {".docx", ".pptx", ".xlsx", ".ofd"}:
        _workbook_zip_window_budget_error(path)
        with zipfile.ZipFile(path) as archive:
            main = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml",
                    ".pptx": "ppt/presentation.xml", ".ofd": "OFD.xml"}[ext]
            if main not in archive.namelist() or len(set(archive.namelist())) != len(archive.infolist()):
                raise SourceFileReadError("压缩包结构异常")
            for item in archive.infolist():
                name = item.filename.casefold()
                if (item.flag_bits & 1 or item.file_size > max(item.compress_size * 300, 8 << 20)
                        or name.startswith("/") or ".." in Path(name).parts or len(Path(name).parts) > 16
                        or any(x in name for x in ("vbaproject", "xl/macrosheets/", "activex/", "oleobject"))
                        or name.endswith((".vba", ".ole", ".zip", ".exe", ".dll", ".jar"))):
                    raise SourceFileReadError("含宏、嵌套包或解压超限")
                data = archive.read(item)
                if data.startswith(b"PK\x03\x04"):
                    raise SourceFileReadError("拒绝嵌套压缩包")
                if name.endswith((".xml", ".rels")):
                    _check_xml(data)
    elif ext == ".pdf":
        from pypdf import PdfReader
        if not magic.startswith(b"%PDF-"):
            raise SourceFileReadError("文件类型不符")
        reader = PdfReader(path)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise SourceFileReadError("PDF 加密或页数超限")
        if _pdf_has_active_content(reader):
            raise SourceFileReadError("PDF 含活动内容")
        for page in reader.pages:
            if float(page.mediabox.width) * float(page.mediabox.height) > 16_000_000:
                raise SourceFileReadError("PDF 页面过大")
    elif ext in TEXT_EXTENSIONS:
        if path.stat().st_size > MAX_TEXT_ATTACHMENT_BYTES:
            raise SourceFileReadError("文本过大")
        raw = path.read_bytes()
        if ext == ".xml":
            _check_xml(raw)
        elif ext == ".json":
            json.loads(raw)
        elif b"\x00" in raw or magic.startswith((b"PK", b"%PDF-", b"MZ")):
            raise SourceFileReadError("文件类型不符")
    else:
        raise SourceFileReadError("请补交无宏的标准文件或清晰截图")


def read_source_file(path: Path | bytes, *, filename: str | None = None, **options: Any) -> tuple[str, dict[str, Any]]:
    """只解析受限副本，原件的持久化与授权仍由来源入口负责。"""
    if not isinstance(path, (bytes, Path)) or (isinstance(path, Path) and (
            path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_WORKBOOK_BYTES)):
        raise SourceFileReadError("只接受本地原件，禁止远程地址")
    filename = filename or (path.name if isinstance(path, Path) else "source.pdf")
    if (not filename or Path(filename).name != filename or ":" in filename or "\\" in filename
            or Path(filename).suffix.lower() not in SUPPORTED_EXTENSIONS):
        raise SourceFileReadError("请核实文件名和类型")
    if not _PARSERS.acquire(timeout=15):
        raise SourceFileReadError("解析繁忙，请稍后重试")
    try:
        with tempfile.TemporaryDirectory(prefix="source-isolated-") as tmp:
            data = path if isinstance(path, bytes) else path.read_bytes()
            if not data or len(data) > MAX_WORKBOOK_BYTES:
                raise SourceFileReadError("文件为空或过大")
            ext, magic, orig_digest = Path(filename).suffix.casefold(), data[:8], hashlib.sha256(data).hexdigest()
            is_ole2, is_zip, converted_via = magic.startswith(bytes.fromhex("d0cf11e0a1b11ae1")), magic.startswith(b"PK\x03\x04"), None
            if ext == ".xls" and is_zip:
                target = Path(tmp, "input.xlsx")
                target.write_bytes(data)
            elif ext in {".doc", ".wps", ".rtf", ".ppt"} or (ext == ".xls" and not is_ole2) or (ext in {".docx", ".xlsx", ".xlsm", ".pptx"} and not is_zip):
                soffice_bin = _find_soffice(options.get("soffice"))
                if not soffice_bin:
                    raise SourceFileReadError("缺少 LibreOffice 转换组件")
                raw_target = Path(tmp, "raw_input" + ext)
                raw_target.write_bytes(data)
                converted = convert_with_soffice(raw_target, ext, Path(tmp), soffice_bin)
                target = Path(tmp, "input" + converted.suffix.casefold())
                converted.replace(target)
                converted_via = "soffice"
            else:
                target = Path(tmp, "input" + ext)
                target.write_bytes(data)
            allowed = {k: v for k, v in options.items() if k in {"page_start", "page_end", "row_start", "row_end", "sheet", "pdf_page_markers"}}
            cmd = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
            if sys.platform == "darwin":
                cmd[:0] = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)(deny process-fork)(deny file-write*)"]
            result = subprocess.run(cmd, cwd=tmp, env={"TMPDIR": tmp, "OPENBLAS_NUM_THREADS": "1"},
                                    input=json.dumps([target.name, allowed]).encode(), stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=20, check=True)
            text, meta = json.loads(result.stdout)
            if ext == ".ofd":
                try:
                    from backend.architecture.profile_registry import get_runtime_registry
                    reg = get_runtime_registry()
                    carrier = reg.resolve_capability("platform.operations.composition", "read_carrier")(filename, data)
                    if getattr(carrier, "face", None) is not None:
                        face_json = stable_json(reg.resolve_capability("platform.operations.composition", "face_dict")(carrier.face))
                        text, meta["parser"] = f"{face_json}\n\n{text}".strip(), "einvoice_ofd"
                except Exception:  # noqa: BLE001
                    pass
            meta.update(filename=filename, sha256=orig_digest, source_file_ref=f"file:{orig_digest}", size_bytes=len(data),
                        **({"converted_via": converted_via} if converted_via else {}))
            return text, meta
    except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as exc:
        raise SourceFileReadError("文件格式、活动内容或解析资源超出限制，请补交安全原件") from exc
    finally:
        _PARSERS.release()


def _read_snapshot(
    path: Path | bytes, *, filename: str | None = None,
    page_start: int | None = None, page_end: int | None = None,
    sheet: str | None = None, row_start: int | None = None, row_end: int | None = None,
    soffice: str | None = None, vision_tool: Path | None = None,
    max_pdf_ocr_pages: int | None = None, vision_timeout_seconds: int = 900,
    pdf_page_markers: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Read one source original, with explicit bounded windows or complete coverage."""
    if not isinstance(path, bytes) and (not path.is_file() or path.stat().st_size > MAX_WORKBOOK_BYTES):
        raise SourceFileReadError("source_file_unavailable_or_too_large")
    if isinstance(path, bytes) or (filename and path.name != Path(filename).name):
        content = path if isinstance(path, bytes) else path.read_bytes()
        if len(content) > MAX_WORKBOOK_BYTES:
            raise SourceFileReadError("source_file_unavailable_or_too_large")
        with tempfile.TemporaryDirectory(prefix="source-file-snapshot-") as tmp:
            snapshot = Path(tmp) / Path(filename or "source.pdf").name
            snapshot.write_bytes(content)
            return read_source_file(snapshot, filename=filename, page_start=page_start, page_end=page_end,
                sheet=sheet, row_start=row_start, row_end=row_end, soffice=soffice, vision_tool=vision_tool,
                max_pdf_ocr_pages=max_pdf_ocr_pages, vision_timeout_seconds=vision_timeout_seconds,
                pdf_page_markers=pdf_page_markers)
    extension = Path(filename or path.name).suffix.casefold()
    with path.open("rb") as original:
        digest = hashlib.file_digest(original, "sha256").hexdigest()
    metadata: dict[str, Any] = {
        "source_file_version": "bizhub.source_file.v1", "source_file_ref": f"file:{digest}",
        "sha256": digest, "size_bytes": path.stat().st_size,
        "filename": filename or path.name, "media_kind": "attachment", "role": "source_attachment",
    }
    if extension == ".wav":
        return "", {**metadata, "media_kind": "audio", "preview_status": "pending", "preview_error": "请补充语音文字"}
    if extension == ".ofd":
        text = extract_ofd(path)
        return text, {**metadata, "preview_status": "document_text", "parser": "ofd_xml"}
    if extension in IMAGE_EXTENSIONS:
        metadata.update(media_kind="image", role="source_image", preview_status="image_original", parser="original_image")
        if vision_tool is None:
            return "", metadata
        result = run_vision_ocr([{"archive_file_id": 1, "local_path": str(path)}], vision_tool, vision_timeout_seconds).get(1, {})
        if result.get("error"):
            raise SourceFileReadError(str(result["error"]))
        return str(result.get("text") or ""), {**metadata, "parser": "apple_vision"}
    if extension in {".xlsx", ".xlsm", ".xls"}:
        with path.open("rb") as original:
            is_ooxml = original.read(8) != bytes.fromhex("d0cf11e0a1b11ae1")
        if row_start is not None or row_end is not None:
            start, end = int(row_start or 1), int(row_end or row_start or 1)
            _validate_window_bounds(start, end, limit=WORKBOOK_WINDOW_MAX_ROWS, unit="行")
            if is_ooxml:
                text, info = _workbook_window_text(path, sheet=sheet, row_start=start, row_end=end)
                return text, {**metadata, **info, "parser": "openpyxl"}
        elif is_ooxml:
            text, info = _complete_workbook_text(path)
            return text, {**metadata, **info, "parser": "openpyxl"}
        sheets, datemode = load_workbook_sheets(path, data_only=False)
        if sum(len(row) for rows in sheets.values() for row in rows) > 500_000:
            raise SourceFileReadError("工作簿单元格超限")
        shapes = [{"name": name, "max_row": len(rows), "max_column": max(map(len, rows), default=0)} for name, rows in sheets.items()]
        lines = [stable_json({"schema_version": "source_file_workbook_complete_rows.v1", "filename": filename or path.name, "sheets": shapes, "excel_datemode": datemode, "truncated": False})]
        windowed = row_start is not None or row_end is not None
        chosen_name = (sheet if sheet and sheet in sheets else next(iter(sheets), "")) if windowed else ""
        if windowed and sheet and sheet not in sheets:
            raise SourceFileReadError(f"工作表不存在: {sheet}（可选: {list(sheets)}）")
        selected = sheets if not windowed else ({chosen_name: sheets[chosen_name]} if chosen_name else {})
        returned_rows = 0
        nonempty_rows = 0
        for name, rows in selected.items():
            for index, values in enumerate(rows, 1):
                if windowed and not (start <= index <= end):
                    continue
                returned_rows += 1
                if any(v not in (None, "") for v in values):
                    nonempty_rows += 1
                lines.append(stable_json({"sheet": name, "row": index, "values": values}))
        extra_meta = {}
        if windowed and chosen_name:
            max_r = len(sheets[chosen_name])
            extra_meta = {
                "selected_sheet": chosen_name,
                "sheet_max_row": max_r,
                "row_window": {"start": start, "end": min(end, max(max_r, start))},
                "returned_row_count": returned_rows,
                "returned_nonempty_row_count": nonempty_rows,
                "rows_beyond_window": max(0, max_r - end),
                "unread_rows_before_window": max(0, start - 1),
                "other_sheet_count": max(0, len(sheets) - 1),
                "sheets": shapes,
            }
        return "\n".join(lines), {**metadata, **extra_meta, "preview_status": "workbook_complete_rows" if not windowed else "workbook_window_rows", "preview_truncated": False, "source_sheet_count": len(sheets), "source_row_count": sum(map(len, sheets.values())), "parser": "xlrd"}
    if extension == ".pdf":
        window = None
        if page_start is not None or page_end is not None:
            start, end = int(page_start or 1), int(page_end or page_start or 1)
            _validate_window_bounds(start, end, limit=PDF_WINDOW_MAX_PAGES, unit="页")
            window = (start, end)
        text, info = read_pdf_text(path, page_window=window, page_markers=pdf_page_markers)
        unread_pages = set(info.get("pages_without_text", [])) - set(info.get("blank_pages", []))
        if window is None and (info.get("preview_error") or info.get("unavailable_pages") or unread_pages):
            if vision_tool is None:
                raise SourceFileReadError("source_file_pdf_requires_visual_read")
            count = int(info.get("page_count") or 0)
            if not count or (max_pdf_ocr_pages is not None and max_pdf_ocr_pages < count):
                raise SourceFileReadError("source_file_pdf_exceeds_complete_ocr_page_limit")
            with tempfile.TemporaryDirectory(prefix="source-file-pdf-") as tmp:
                converter = shutil.which("pdftoppm") or "/opt/homebrew/bin/pdftoppm"
                subprocess.run([converter, "-png", "-r", "180", str(path), str(Path(tmp) / "page")], capture_output=True, check=True, timeout=300)
                pages = sorted(Path(tmp).glob("page-*.png"))
                if len(pages) != count:
                    raise SourceFileReadError("source_file_pdf_page_coverage_incomplete")
                results = run_vision_ocr([{"archive_file_id": index, "local_path": str(page)} for index, page in enumerate(pages, 1)], vision_tool, vision_timeout_seconds)
                if len(results) != count or any(row.get("error") for row in results.values()):
                    raise SourceFileReadError("source_file_pdf_ocr_incomplete")
                text = "\n\n".join(f"[page {index}]\n{results[index].get('text') or ''}" for index in range(1, count + 1))
                info.update(pages_with_text=[index for index in results if str(results[index].get("text") or "").strip()], pages_without_text=[index for index in results if not str(results[index].get("text") or "").strip()], unavailable_pages=[])
        return text, {**metadata, **info, "preview_status": "pdf_text", "parser": "pypdf"}
    if extension in TEXT_EXTENSIONS:
        if path.stat().st_size > MAX_TEXT_ATTACHMENT_BYTES:
            raise SourceFileReadError("source_file_text_too_large")
        return decode_text(path), {**metadata, "preview_status": "text_attachment", "parser": "plain_text"}
    if extension in {".docx", ".pptx"}:
        _workbook_zip_window_budget_error(path)
    if extension == ".docx":
        return extract_docx(path), {**metadata, "preview_status": "document_text", "parser": "python_docx"}
    if extension == ".pptx":
        return extract_pptx(path), {**metadata, "preview_status": "document_text", "parser": "python_pptx"}
    raise SourceFileReadError(f"source_file_format_unavailable:{extension}")


if __name__ == "__main__":
    _restrict_parser()
    leaf, options = json.loads(sys.stdin.buffer.read())
    original = Path(leaf)
    from contextlib import redirect_stdout
    from io import StringIO
    # 旧版 Excel 阅读器可能打印诊断，子进程标准输出只允许返回结果。
    with redirect_stdout(StringIO()):
        _check_original(original)
        value = stable_json(_read_snapshot(original, **options)).encode()
    if len(value) > 12 * 1024 * 1024:
        raise SourceFileReadError("解析结果超限")
    sys.stdout.buffer.write(value)
