"""上传表格（CSV / Excel）读成文字行的共用入口：资金明细和期初资料都从这里读，限量、认编码、标出公式。

为什么集中一处：两处各写一份解码和限量，漏改一处就一处放过超大文件或公式。
Excel 用已装 openpyxl 只读模式且不取缓存值（data_only=False），公式原样以“=”开头交出，由调用方按非法公式拦；
CSV 先试 UTF-8（含 BOM），再试 GB18030（银行导出常见）。
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 20000
MAX_COLUMNS = 200
MAX_CELLS = 1_000_000
# Excel 是压缩包：打开前先按目录核展开总量和压缩比，挡住“压缩后合规、展开耗尽内存”的文件。
MAX_XLSX_EXPANDED = 64 * 1024 * 1024
MAX_XLSX_ENTRIES = 1000
MAX_XLSX_RATIO = 500
SUMMARY_ROW = re.compile(r"^(合计|总计|汇总|小计|共计|本页|总笔数|#|说明|注[:：]|备注[:：]|导出|-{3,})")
_FORMULA = re.compile(r"^[=@]|^[+\-][A-Za-z(]")


class TableRejected(ValueError):
    """整份表格不能读：超限、打不开或编码认不出。"""


def is_formula(text: str) -> bool:
    """以 = 或 @ 开头、或 +/- 后跟字母括号的单元格当公式（防表格注入）；-5、+3.2 这样的数不算。"""
    return bool(_FORMULA.match(str(text or "").strip()))


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    # 微信账单习惯在单元格前加反引号防科学计数，去掉。
    return str(value).strip().lstrip("`").strip()


def _check_xlsx_budget(content: bytes) -> None:
    import zipfile

    try:
        infos = zipfile.ZipFile(io.BytesIO(content)).infolist()
    except zipfile.BadZipFile as exc:
        raise TableRejected("Excel 打不开") from exc
    if len(infos) > MAX_XLSX_ENTRIES:
        raise TableRejected("Excel 内部条目过多")
    expanded = 0
    for info in infos:
        expanded += info.file_size
        if expanded > MAX_XLSX_EXPANDED:
            raise TableRejected("Excel 展开后过大")
        if info.compress_size and info.file_size / info.compress_size > MAX_XLSX_RATIO:
            raise TableRejected("Excel 压缩比过高，疑似压缩炸弹")


def read_table(content: bytes) -> list[list[str]]:
    if len(content) > MAX_BYTES:
        raise TableRejected("文件超过 10 MB")
    if content[:2] == b"PK":
        from openpyxl import load_workbook

        _check_xlsx_budget(content)
        try:
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        except Exception as exc:  # openpyxl 对坏文件抛的异常类型很多
            raise TableRejected("Excel 打不开") from exc
        try:
            rows, cells = [], 0
            sheet = book.worksheets[0]
            # 只读模式默认按工作表声明的尺寸给每行补齐空格子，声明很宽的稀疏表会拖慢；清掉声明尺寸，
            # 每行只给到实际有格子的位置，再去行尾空格子数列。
            sheet.reset_dimensions()
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= MAX_ROWS:
                    raise TableRejected("行数超过上限")
                if len(row) > MAX_COLUMNS * 5:
                    raise TableRejected("列数超过上限")
                last = max((i for i, value in enumerate(row) if value not in (None, "")), default=-1)
                row = row[:last + 1]
                if len(row) > MAX_COLUMNS:
                    raise TableRejected("列数超过上限")
                cells += len(row)
                if cells > MAX_CELLS:
                    raise TableRejected("单元格总数超过上限")
                rows.append([_cell(value) for value in row])
            return rows
        finally:
            book.close()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise TableRejected("CSV 编码认不出")
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if len(rows) >= MAX_ROWS:
            raise TableRejected("行数超过上限")
        if len(row) > MAX_COLUMNS:
            raise TableRejected("列数超过上限")
        rows.append([_cell(value) for value in row])
    return rows
