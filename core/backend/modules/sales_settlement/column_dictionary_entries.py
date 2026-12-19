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
    _f("spec", "规格"),
    _f("customer_name", "客户"),
    _f("product_name", "产品"),
    _f("product", "产品"),
    # 销售流水（今年与往年共用）、待发货
    _f("requested_delivery_date", "交期", "date"),
    _f("fulfillment_text", "已发 / 计划"),
    _f("customer", "客户"),
    _f("physical", "数量 / 重量"),
    _f("receivable_effect", "应收影响", "decimal2"),
    _f("kind", "类型", enum={"sale": "销售", "return": "退货", "quality_reject": "扣重"}),
    _f("order_no", "订单号"),
    # 客户主页全部客户（SalesCustomersView）
    _f("sales_amount", "销售金额", "decimal2"),
    _f("paid_amount", "已付款金额", "decimal2"),
    _f("total_outstanding_amount", "欠款金额", "decimal2"),
    _f("unbilled_amount", "未开票金额", "decimal2"),
    _f("latest_business_date", "最后一次交易", "date"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (
    # 销售流水：今年（首页活动接口）与往年（正式销售单）同一行形状，按月一张表。
    # 往年行带正式销售单的来源图（原销售历史页的原图），今年首页活动接口不带，该行无原图按钮。
    # 待发货：已发/计划是页面显示的文字；订单日期、订单号、状态默认隐藏（总监筛选仍可用）。
    {
        "dataset_id": "sales.plans.orders",
        "title": "待发货",
        "fields": [
            "requested_delivery_date", "customer_name", "product_name", "fulfillment_text", "source_label",
            "business_date", "order_no", "status",
        ],
        "overrides": {
            "product_name": {"label": "要的货"},
            "business_date": {"label": "订单日期", "hidden_by_default": True},
            "order_no": {"hidden_by_default": True},
            "status": {"hidden_by_default": True, "enum": {
                "pending": "待发货", "partial": "部分发货", "scheduled": "未到交期", "fulfilled": "已发货",
                "closed": "已关闭", "cancelled": "已取消",
            }},
        },
    },
    # --- P4-10 div 行台账 ---
    # 发票原件是税局 PDF（业务卡片内查看），不是微信图 / 邮件附件编号，故不声明 evidence；
    # 两个方向同一行形状，只是往来方叫法与匹配口径不同，各一个 dataset。每月一张表。
    # 客户：页面默认按欠款降序，可切到按最近交易（接口给的最近销售顺序）。
)
