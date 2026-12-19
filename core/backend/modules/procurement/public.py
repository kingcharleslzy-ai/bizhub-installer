"""Stable facade for generic procurement pure helpers and extension contracts."""

from __future__ import annotations

from . import receipt_writes
from .relation_reads import ProcurementRelationExtension


def settlement_state(settled, expected) -> str:
    """委外加工费的纯数值状态；采购金额与还欠由账本负责。"""
    return (
        "unregistered" if settled == 0
        else "allocated_amount_pending" if expected is None
        else "partial" if settled < expected
        else "settled" if settled == expected
        else "prepayment"
    )


__all__ = [
    "ProcurementRelationExtension",
    "attention_policy_contribution",
    "receipt_writes",
    "settlement_state",
]


def native_actions():
    from backend.modules.trade_core.public import NativeAction
    return (NativeAction("purchase_receipt", "Purchase Order", "Purchase Receipt",
                         "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt",
                         "purchase_order_item", "received_qty"),)


__all__.append("native_actions")


def attention_policy_contribution():
    from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

    # 采购原文金额已照记，数量乘单价对不上时，在同一张采购单上留异常供核对。
    return AttentionPolicyContribution(
        module_id="procurement",
        rules=rule_catalog("procurement", [
            ("line_amount_mismatch", "采购行数量乘单价与金额不符", "", "", "采购单", "dashboard_only"),
        ]),
    )
