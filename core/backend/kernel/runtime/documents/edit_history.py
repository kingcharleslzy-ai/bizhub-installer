"""单据留痕的只读历史（旧 SQLite 单据版本表已封存，保留最小空返回接口供调用方兼容）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

RECENT_EDIT_DAYS = 30
RECENT_EDIT_LIMIT = 500


@dataclass(frozen=True)
class DocumentEditHistoryChange:
    """一处字段改动。"""

    field: str
    before: Any
    after: Any
    row: tuple[str, int] | None = None


@dataclass(frozen=True)
class DocumentEditHistoryRecord:
    """一次人工修改（单据更正或提交后改字段）。"""

    doc_type: str
    document_id: int
    at: datetime
    actor: str
    reason: str
    kind: str
    changes: tuple[DocumentEditHistoryChange, ...]
    batch_ids: tuple[str, ...] = ()
    po_numbers: tuple[str, ...] = ()
    row_refs: tuple[tuple[str, int], ...] = ()
    patch_keys: tuple[str, ...] = ()


async def document_edit_history(
    db: AsyncSession, *, days: int = RECENT_EDIT_DAYS, limit: int = RECENT_EDIT_LIMIT,
    row_refs: set[tuple[str, int]] | None = None,
    batch_ids: set[str] | None = None,
    po_numbers: set[str] | None = None,
) -> tuple[DocumentEditHistoryRecord, ...]:
    """最近 ``days`` 天的人工修改记录（旧 SQLite 单据版本表已封存，返回空元组）。"""
    _ = (db, days, limit, row_refs, batch_ids, po_numbers)
    return ()


__all__ = [
    "DocumentEditHistoryChange",
    "DocumentEditHistoryRecord",
    "RECENT_EDIT_DAYS",
    "RECENT_EDIT_LIMIT",
    "document_edit_history",
]
