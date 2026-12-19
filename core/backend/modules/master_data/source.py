"""Read master data from ERPNext via the active ``ErpnextNativeSource`` context."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

# 全量历史站这一段读写用的取数口：直接按条件问 ERPNext 的 ``erpnext_source.ErpnextNativeSource``。
_ERP_SOURCE: ContextVar[Any] = ContextVar("erpnext_master_source", default=None)


def master_source(connection: Any = None) -> Any:
    _ = connection
    source = _ERP_SOURCE.get()
    if source is None:
        from .public import MasterDataError

        raise MasterDataError("master_data_erpnext_required", "主档读写已切至 ERPNext，老 SQLite 取数已退役")
    return source
