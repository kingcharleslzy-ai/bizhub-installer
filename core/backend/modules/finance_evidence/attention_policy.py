"""Finance-evidence provider for the generic on-duty attention slots."""

from __future__ import annotations

from backend.kernel.runtime.public import VAT_SOURCE_CONFLICT
from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

from .bank_payment_proof_attention import (
    BANK_PAYMENT_PROOF_OVERDUE,
    sync_bank_payment_proof_attention_todos,
)

MODULE_ID = "finance_evidence"

# 同一张增值税发票后到的说法和已记的对不上：扩展包写口当场留原票、开一条待审（money_common._keep_recorded_vat），
# 编号是 procurement|sales:vat_invoice_source_conflict:原票单号:说法指纹，进“要你处理”。哪家企业都会遇到，
# 规则由通用增值税发票模块登记。
# 银行转账类收付款满期（通用可配天数与起算日，默认 90 天）仍无银行流水、清账日期或真实银行回单号：
# 通用底座自动转入“关注”，补齐后自动关闭（所有者 2026-12-10 拍板，见 owner-decisions 第四节）。
_FINANCE_EVIDENCE_BEHAVIOR = {
    VAT_SOURCE_CONFLICT: {"native_kind": "待审"},
    BANK_PAYMENT_PROOF_OVERDUE: {"native_kind": "关注"},
}
_FINANCE_EVIDENCE_RULES = {
    "procurement": (
        (VAT_SOURCE_CONFLICT, "同一张进项票两边对不上", "", "", "增值税发票", "dashboard_only"),
        (
            BANK_PAYMENT_PROOF_OVERDUE,
            "银行付款满期未补流水或凭证",
            "",
            "",
            "付款单",
            "dashboard_only",
            "补齐银行流水、清账日期或真实银行回单号后自动关闭。",
        ),
    ),
    "sales": (
        (VAT_SOURCE_CONFLICT, "同一张销项票两边对不上", "", "", "增值税发票", "dashboard_only"),
        (
            BANK_PAYMENT_PROOF_OVERDUE,
            "银行收款满期未补流水或凭证",
            "",
            "",
            "收款单",
            "dashboard_only",
            "补齐银行流水、清账日期或真实银行回单号后自动关闭。",
        ),
    ),
}


def attention_policy_contribution() -> AttentionPolicyContribution:
    from .tax_invoice_service import (
        _exact_sales_invoice_rows,
        _issued_tax_invoice_resolution_map,
        get_tax_invoice_detail,
    )

    return AttentionPolicyContribution(
        module_id=MODULE_ID,
        exact_sales_invoice_rows=_exact_sales_invoice_rows,
        issued_tax_invoice_resolution_map=_issued_tax_invoice_resolution_map,
        get_tax_invoice_detail=get_tax_invoice_detail,
        sync_attention_todos=sync_bank_payment_proof_attention_todos,
        rules={
            rule_id: rule
            for scope, rows in _FINANCE_EVIDENCE_RULES.items()
            for rule_id, rule in rule_catalog(scope, rows, _FINANCE_EVIDENCE_BEHAVIOR).items()
        },
    )
