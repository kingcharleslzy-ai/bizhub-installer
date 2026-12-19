"""销售计划、日报、装箱单证据，以及历史销售资金单据的只读登记。

本模块自己登记七类单据：收款、开票、收款分摊、开票分摊、无销售日报、销售计划、装箱单证据。
企业只经 :mod:`.policy` 交阈值与口径，不再各自登记一遍。
"""

from __future__ import annotations

from backend.kernel.runtime.public import (
    DocumentCatalogContribution, DocumentTypeSpec, ErpnextMessageRetraction,
)

from .settlement_document_owners import (
    ALLOCATION_SOURCE_KIND,
    SALES_INVOICE_ALLOCATION,
    SALES_PAYMENT_ALLOCATION,
    NoSalesOwner,
    PackingSlipEvidenceOwner,
    SalesPlanOwner,
    no_sales_match_rule,
    sales_plan_match_rule,
)

MODULE_ID = "sales_settlement"


def document_catalog_contribution() -> DocumentCatalogContribution:
    return DocumentCatalogContribution(
        module_id=MODULE_ID,
        specs=(
            DocumentTypeSpec(
                doc_type="sales_payment",
                owner_module=MODULE_ID,
                header_model="SalesPayment",
                source_kinds=frozenset({"msg", "bank", "page", "legacy"}),
                erpnext_message_retraction=ErpnextMessageRetraction(
                    "Payment Entry", {"payment_type": "Receive", "party_type": "Customer"},
                ),
                label_zh="收款",
                activity_kind="evidence",
                field_labels_zh={
                    "currency": "币种",
                    "customer_party_id": "客户编号",
                    "business_date": "业务日期",
                    "amount": "金额",
                    "payment_method": "收款方式",
                    "reference_no": "流水号",
                },
                display_fields=('amount', 'currency', 'customer_party_id', 'business_date', 'payment_method', 'reference_no'),
                display_numeric_units={'amount': ''},
            ),
            DocumentTypeSpec(
                doc_type="sales_invoice",
                owner_module=MODULE_ID,
                header_model="SalesInvoice",
                source_kinds=frozenset({"msg", "page", "taxinv", "legacy"}),
                label_zh="开票",
                field_labels_zh={"normalized_invoice_number": "发票号（规整后）", "customer_party_id": "客户（编号）",
                    "currency": "币种",
                    "customer_legal_name": "客户",
                    "invoice_number": "发票号",
                    "issuer_legal_name": "开票方",
                    "invoice_date": "开票日期",
                    "total_amount": "金额",
                    "tax_rate": "税率",
                },
                display_fields=('invoice_number', 'total_amount', 'currency', 'customer_legal_name', 'issuer_legal_name', 'invoice_date'),
                display_numeric_units={'total_amount': ''},
            ),
            DocumentTypeSpec(
                doc_type=SALES_PAYMENT_ALLOCATION,
                owner_module=MODULE_ID,
                header_model=None,
                source_kinds=frozenset({ALLOCATION_SOURCE_KIND, "legacy"}),
                label_zh="收款分摊",
                field_labels_zh={"payment_id": "收款（编号）", "sales_order_id": "销售订单（编号）",
                                 "allocated_amount": "分摊金额"},
                display_fields=("payment_id", "sales_order_id", "allocated_amount"),
                display_numeric_units={"allocated_amount": "元"},
            ),
            DocumentTypeSpec(
                doc_type=SALES_INVOICE_ALLOCATION,
                owner_module=MODULE_ID,
                header_model=None,
                source_kinds=frozenset({ALLOCATION_SOURCE_KIND, "legacy"}),
                label_zh="开票分摊",
                field_labels_zh={"invoice_id": "发票（编号）", "sales_order_id": "销售订单（编号）",
                                 "allocated_amount": "分摊金额"},
                display_fields=("invoice_id", "sales_order_id", "allocated_amount"),
                display_numeric_units={"allocated_amount": "元"},
            ),
            DocumentTypeSpec(
                doc_type="no_sales",
                owner_module=MODULE_ID,
                header_model=None,
                source_kinds=frozenset({"msg"}),
                match=no_sales_match_rule,
                cutover="kernel",
                owner=NoSalesOwner(),
                label_zh="无销售日报",
                activity_kind="evidence",
                field_labels_zh={
                    "business_date": "业务日期",
                },
                display_fields=('business_date',),
                display_numeric_units={},
            ),
            DocumentTypeSpec(
                doc_type="sales_plan",
                owner_module=MODULE_ID,
                header_model=None,
                source_kinds=frozenset({"msg", "mail"}),
                match=sales_plan_match_rule,
                cutover="kernel",
                owner=SalesPlanOwner(),
                label_zh="销售计划",
                activity_kind="plan",
                field_labels_zh={
                    "business_date": "交货日期",
                    "customer_name": "客户",
                    "product_name": "品名",
                    "spec_hint": "规格",
                    "planned_quantity": "计划数量",
                    "planned_unit": "计划单位",
                    "order_no": "订单号",
                },
                display_fields=('customer_name', 'product_name', 'spec_hint', 'planned_quantity', 'planned_unit', 'business_date'),
                display_numeric_units={'planned_quantity': ''},
            ),
            DocumentTypeSpec(
                doc_type="packing_slip_evidence",
                owner_module=MODULE_ID,
                header_model="BusinessEvidenceDocument",
                source_kinds=frozenset({"msg", "pack", "legacy"}),
                cutover="kernel",
                owner=PackingSlipEvidenceOwner(),
                label_zh="装箱单证据",
                activity_kind="evidence",
                field_labels_zh={"document_key": "装箱单号", "document_kind": "文件类型", "content_sha256": "文件指纹",
                    "title": "标题",
                },
                display_fields=('title',),
                display_numeric_units={},
            ),
        ),
    )


__all__ = ["document_catalog_contribution"]
