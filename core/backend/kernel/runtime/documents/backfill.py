"""单据 Owner 认来源的小工具：消息号、``前缀:号`` 引用、找不到来源的老行各自成什么来源。

原来这里还有“历史单据与台账回填”决策包（``document_ledger_backfill``）和影子比对的分组，老库封存后
没有任何调用方，12-10 随搬迁遗留清理删掉（#4076 第 5 条）。
"""

from __future__ import annotations

from typing import Any, Mapping

from .contracts import SourceKey

LEGACY_SOURCE_KIND = "legacy"
# 来源引用文本 ``<前缀>:<正整数>`` → 来源种类。
DEFAULT_REF_KINDS: Mapping[str, str] = {
    "wechat_message": "msg",
    "wechat": "msg",
    "message": "msg",
    "bank_transaction": "bank",
    "tax-invoice": "taxinv",
}


# ------------------------------------------------------------------ Owner helpers


def message_source(message_id: Any) -> SourceKey | None:
    try:
        value = int(message_id)
    except (TypeError, ValueError):
        return None
    return SourceKey("msg", str(value)) if value > 0 else None


def ref_source(ref: Any, kinds: Mapping[str, str] = DEFAULT_REF_KINDS) -> SourceKey | None:
    """``wechat_message:123`` / ``bank_transaction:9`` 这类引用 → 来源；其他形状返回空。"""

    prefix, _, rest = str(ref or "").strip().partition(":")
    kind = kinds.get(prefix)
    if kind is None or not rest.isdigit() or int(rest) <= 0:
        return None
    return SourceKey(kind, str(int(rest)))


def legacy_source(row: Any) -> SourceKey:
    """找不到来源的行（或表头）：``legacy:<table>:<id>``；表头的明细行沿用表头的这个来源。"""

    return SourceKey(LEGACY_SOURCE_KIND, f"{row.__table__.name}:{int(row.id)}")


__all__ = ["DEFAULT_REF_KINDS", "LEGACY_SOURCE_KIND", "legacy_source", "message_source", "ref_source"]
