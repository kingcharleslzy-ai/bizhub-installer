"""财务证据模块的单据目录片段（``document.catalog.finance_evidence``）。

T5 税票归档：一张税票一张单据，来源是税票导入的来源引用（``taxinv:<source_ref>``），见 ``document_owner``。
"""

from __future__ import annotations

from backend.kernel.runtime.public import DocumentCatalogContribution, DocumentTypeSpec

from .document_owner import MODULE_ID, TaxInvoiceArchiveOwner, tax_invoice_match_rule


def document_catalog_contribution() -> DocumentCatalogContribution:
    return DocumentCatalogContribution(
        module_id=MODULE_ID,
        specs=(
            # Read-only bank import projection; no document lifecycle writer is added.
            DocumentTypeSpec(
                doc_type="bank_transaction", owner_module=MODULE_ID,
                header_model="BankTransaction", source_kinds=frozenset({"bank"}),
                label_zh="银行流水",
                field_labels_zh={"counterparty_name": "对方名称", "direction": "收支方向",
                                 "amount": "金额", "currency": "币种", "summary": "摘要"},
                display_fields=("counterparty_name", "direction", "amount", "currency", "summary"),
                display_numeric_units={"amount": ""},
            ),
            DocumentTypeSpec(
                doc_type="tax_invoice_archive",
                owner_module=MODULE_ID,
                header_model="TaxInvoice",
                source_kinds=frozenset({"taxinv", "legacy"}),
                match=tax_invoice_match_rule,
                cutover="kernel",
                owner=TaxInvoiceArchiveOwner(),
                label_zh="税票",
                field_labels_zh={"own_company_tax_id": "本公司税号", "direction": "进项/销项", "normalized_invoice_number": "发票号（规整后）", "positive_flag": "红蓝字",
                    "currency": "币种",
                    "invoice_number": "发票号",
                    "invoice_date": "开票日期",
                    "opening_settled": "期初已结清",
                    "shipment_coverage_json": "发货覆盖范围",
                    "line_items_json": "发票明细",
                    "seller_legal_name": "销方",
                    "buyer_legal_name": "购方",
                    "amount_without_tax": "不含税金额",
                    "tax_amount": "税额",
                    "total_amount": "价税合计",
                },
                display_fields=('invoice_number', 'seller_legal_name', 'buyer_legal_name', 'amount_without_tax', 'tax_amount', 'total_amount', 'currency', 'invoice_date'),
                display_numeric_units={'amount_without_tax': '', 'tax_amount': '', 'total_amount': ''},
            ),
        ),
    )


__all__ = ["document_catalog_contribution"]
