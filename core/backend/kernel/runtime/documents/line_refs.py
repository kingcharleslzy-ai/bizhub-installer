"""单据行引用：跨模块、跨系统认“哪一张单的哪一行”的统一写法。

记账搬到外部账本（第一块采购应付起，后面销售订单行、发货行同一种）以后，新行在咱们库里没有整数行号，
读单候选、挂接、页面都用这个字符串认行：

- 新行：``bos:<单据类型>:src:<来源>:<行键>``；整张单（如一笔付款）：``bos:<单据类型>:src:<来源>``。来源是单据的
  来源（如 ``msg:123``，编码后不含冒号）：同一来源同一类单据只有一张有效单，本地回滚后单据号被复用也认不错。
- 切换前写进咱们表的老行：``bizhub:<表名>:<行号>``。老行的整数行号照旧可用，换成引用只是拼上表名。

引用只认行，不带内容；外部账本里同一行改来改去（作废重开）引用不变。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, unquote

FORMAL_PREFIX = "bos"
LEGACY_PREFIX = "bizhub"


def document_ref(doc_type: str, document_id: int) -> str:
    return f"{FORMAL_PREFIX}:{doc_type}:doc:{int(document_id)}"


def document_line_ref(doc_type: str, document_id: int, line_key: str) -> str:
    return f"{document_ref(doc_type, document_id)}:{line_key}"


def source_document_ref(doc_type: str, source_kind: str, source_ref: str) -> str:
    return f"{FORMAL_PREFIX}:{doc_type}:src:{quote(f'{source_kind}:{source_ref}', safe='')}"


def source_line_ref(doc_type: str, source_kind: str, source_ref: str, line_key: str) -> str:
    return f"{source_document_ref(doc_type, source_kind, source_ref)}:{line_key}"


def legacy_row_ref(table: str, row_id: int) -> str:
    return f"{LEGACY_PREFIX}:{table}:{int(row_id)}"


@dataclass(frozen=True)
class LineRef:
    legacy: bool
    name: str                 # 新行是单据类型，老行是表名
    number: int               # 老行是行号；按单据号的新行是单据号；按来源的新行是 0
    line_key: str | None = None
    source_kind: str | None = None   # 按来源的新行：单据的来源
    source_ref: str | None = None


def parse_line_ref(ref: str) -> LineRef:
    parts = str(ref or "").split(":")
    if len(parts) == 3 and parts[0] == LEGACY_PREFIX and parts[2].isdigit():
        return LineRef(True, parts[1], int(parts[2]))
    if len(parts) >= 4 and parts[0] == FORMAL_PREFIX and parts[2] == "src":
        kind, _, ref_text = unquote(parts[3]).partition(":")
        return LineRef(False, parts[1], 0, ":".join(parts[4:]) or None, kind, ref_text)
    if len(parts) >= 4 and parts[0] == FORMAL_PREFIX and parts[2] == "doc" and parts[3].isdigit():
        return LineRef(False, parts[1], int(parts[3]), ":".join(parts[4:]) or None)
    raise ValueError(f"line_ref_invalid:{ref}")


__all__ = ["FORMAL_PREFIX", "LEGACY_PREFIX", "LineRef", "document_line_ref", "document_ref", "legacy_row_ref",
           "parse_line_ref", "source_document_ref", "source_line_ref"]
