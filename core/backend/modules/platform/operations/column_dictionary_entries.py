"""This module's column display dictionary entries (build-time source data only).

Fields and page tables this module owns, in customer-neutral labels. The generator
collects every enabled module's entries; an enterprise layer only adds its own and
overrides labels key by key (``scripts/architecture/column_dictionary.py:merge_column_entries``);
see ``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.column_dictionary import column_field as _f

# Column keys that are internal ids (hidden from people) in every table the director opens.
COLUMN_INTERNAL_ID_PATTERNS: tuple[str, ...] = ("*_id", "*message_id", "id", "*_ref", "*_sha*", "*_hash")

COLUMN_FIELDS: tuple[dict[str, Any], ...] = (
    _f("group", "分组"),
    _f("order_count", "单数", "int"),
    _f("customer_count", "客户数", "int"),
    # 语义合同维度（SemanticContract.dimensions 中面向业务的列）
    _f("business_date", "业务日期", "date"),
    _f("report_month", "报表月份", "month"),
    _f("customer_party_id", "客户主数据", hidden_by_default=True),
    _f("supplier_party_id", "供应商主数据", hidden_by_default=True),
    _f("movement_type", "流水类型"),
    _f("quantity", "数量", "int"),
    _f("unit", "单位"),
    _f("amount", "金额", "decimal2"),
    _f("status", "状态"),
    _f("severity", "级别"),
    _f("category", "类别"),
    _f("location", "位置"),
    _f("department", "部门"),
    _f("received_at", "收到时间", "datetime"),
    _f("created_at", "创建时间", "datetime"),
    _f("material_item", "物料"),
    _f("source_label", "来源", aliases=["source"]),
    _f("invoice_date", "发票日期", "date"),
    _f("invoice_number", "发票号"),
    _f("item_name", "物品"),
    _f("total_amount", "金额", "decimal2"),
    _f("source_trace.image_message_id", "来源图片", hidden_by_default=True, evidence_kind="wechat_image"),
    _f("basis", "依据"),
    _f("state", "状态"),
    _f("progress", "进度"),
    _f("operator", "操作人"),
    # --- P4-8 异常/待核 ---
    _f("anomaly_date", "异常日期", "date"),
    _f("anomaly_type_label", "异常类型"),
    _f("current_status", "当前状态"),
    _f("detail", "处理要点"),
    _f("anomaly_summary", "异常"),
    # 外部同步字段（W54 起并进运行状态，不再是 DataView 台账）
    _f("display_name", "名称"),
    _f("business_attention", "业务待办"),
    _f("last_data_at", "最近数据", "datetime"),
    _f("last_success_at", "最近成功", "datetime"),
    # --- P4-10 div 行台账 ---
    # 开出 / 取得发票（TaxInvoiceLedger 按月分组）：业务标签、匹配状态、原件按页面显示的文字给出。
    _f("counterparty_legal_name", "往来方"),
    _f("own_company_label", "我方公司", hidden_by_default=True),
    _f("business_tag_label", "业务标签"),
    _f("match_label", "匹配状态"),
    _f("original_label", "原件"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (

)
