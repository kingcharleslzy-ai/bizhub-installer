"""采购正式关系候选的企业扩展声明。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class ProcurementRelationExtension:
    """一家企业在标准采购明细上登记的扩展：多读的扩展列、扩展参数与一条明细的扩展字段。"""

    line_columns: tuple[str, ...] = ()
    filter_keys: frozenset[str] = frozenset()
    filters: Callable[[Mapping[str, Any]], list[Any]] | None = None
    fields: Callable[[Any], Mapping[str, Any]] | None = None
    equality_columns: tuple[str, ...] = ()


__all__ = ["ProcurementRelationExtension"]
