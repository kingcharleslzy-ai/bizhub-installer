"""This module's column display dictionary entries (build-time source data only).

Fields and page tables this module owns, in customer-neutral labels. The generator
collects every enabled module's entries; an enterprise layer only adds its own and
overrides labels key by key (``scripts/architecture/column_dictionary.py:merge_column_entries``);
see ``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.column_dictionary import column_field as _f

COLUMN_FIELDS: tuple[dict[str, Any], ...] = (
    _f("workshop", "车间", enum={
        "workshop_1": "1车间", "workshop_2": "2车间", "small_workshop": "小车间",
        "inner_workshop": "1楼里车间", "outer_workshop": "1楼外车间",
    }),
    _f("invoice_status", "开票状态"),
    _f("payment_status", "回款状态"),
    # 采购流水（含往年）/ 外加工（ProcurementProcessingView）
    _f("effective_date", "日期", "date"),
    _f("supplier", "供应方"),
    _f("supplier_label", "供应方"),
    _f("arrival_status", "到货状态", enum={"received": "已到货", "pending": "未到货"}),
    _f("subject", "对象"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = ()
