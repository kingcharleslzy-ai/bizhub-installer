"""This module's column display dictionary entries (build-time source data only).

Fields and page tables this module owns, in customer-neutral labels. The generator
collects every enabled module's entries; an enterprise layer only adds its own and
overrides labels key by key (``scripts/architecture/column_dictionary.py:merge_column_entries``);
see ``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.column_dictionary import column_field as _f

# 异常等级（页面 formatSeverityLabel）；物流异常页有自己的叫法，在 dataset 里覆盖。
_SEVERITY = {"critical": "严重", "warning": "待复核", "info": "提示", "ok": "正常"}

COLUMN_FIELDS: tuple[dict[str, Any], ...] = (
    _f("crystal_id", "序列号", hidden_by_default=False),
    _f("furnace_no", "批号"),
    _f("period_month", "期间月份", "month"),
    # 杂项库存（InventoryMiscView 当前结存 / 历史月结 / 入库记录）
    _f("baseline_period_month", "基准月", "month"),
    _f("running_formula", "运行公式"),
    _f("current_balance", "当前结存", "decimal2"),
    _f("opening_qty", "期初", "decimal2"),
    _f("purchase_qty", "购入", "decimal2"),
    _f("usage_qty", "用量", "decimal2"),
    _f("closing_qty", "结存", "decimal2"),
    _f("receipt_date", "入库日期", "date"),
    _f("supplier_name", "供应商"),
    _f("profile_hint", "档案"),
    _f("evidence_summary", "核查数据"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (
    # --- P4-8 异常/待核 ---
    # 异常页的当前异常表；“来源”列沿用页面自己的原图按钮（不再加 DataView 原图列），
    # 操作列（转为关注 / 确认私人发货）在页面插槽里。
    {
        "dataset_id": "inventory.anomalies.current",
        "title": "库存当前异常",
        "fields": [
            "severity", "anomaly_type_label", "crystal_id", "business_date", "detail", "evidence_summary", "source_label",
            "profile_hint", "furnace_no",
        ],
        "overrides": {
            "severity": {"label": "等级", "enum": _SEVERITY},
            "anomaly_type_label": {"label": "类型"},
            "crystal_id": {"label": "序列号/批号"},
            "business_date": {"label": "日期"},
            "profile_hint": {"label": "链路"},
            "furnace_no": {"hidden_by_default": True},
        },
    },
)
