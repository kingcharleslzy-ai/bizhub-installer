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
    _f("usage_date", "用电日期", "date"),
    _f("snapshot_date", "快照日期", "date"),
    _f("display_amount_kind", "类型", enum={"account_balance": "账户余额", "amount_due": "应交金额"}),
    _f("display_amount_yuan", "金额", "decimal2"),
    _f("change_from_previous_yuan", "较上次", "decimal2"),
    _f("as_of_text", "采集时间", "datetime", aliases=["collected_at"]),
    _f("total_usage_kwh", "用电 kWh"),
    _f("valley_usage_kwh", "谷段 kWh"),
    _f("flat_usage_kwh", "平段 kWh"),
    _f("peak_usage_kwh", "峰段 kWh"),
    _f("tip_usage_kwh", "尖段 kWh"),
    _f("charge_yuan", "电费", "decimal2"),
    _f("meter_read_time", "抄表日"),
    _f("total_charge_yuan", "账单电费", "decimal2"),
    _f("power_factor_adjustment_yuan", "力调", "decimal2"),
    _f("transformer_loss_usage_kwh", "变损电量"),
    _f("transformer_loss_charge_yuan", "变损费", "decimal2"),
    _f("efficiency_score", "能效分"),
    _f("amount_due_yuan", "应交", "decimal2"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (

)
