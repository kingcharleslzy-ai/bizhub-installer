"""采购单、库存收货认领和历史采购结算证据登记。

采购的钱 11-19 起只记在 ERPNext；采购单（``procurement_batch``）与收货认领由本通用模块统一登记，
企业专属的特殊物料库存物品类别经 ``procurement_settlement.policy`` 注入。老的采购发票、付款和两种
分摊留作可查的历史凭证，照旧声明字段中文名和展示字段，老记录在单据卡和公司动态里仍能看懂。
"""

from __future__ import annotations

from typing import Any

from backend.kernel.runtime.public import (
    DocumentCatalogContribution,
    DocumentTypeSpec,
    ErpnextMessageRetraction,
    source_document_ref,
)

from .document_owners import MODULE_ID, PROCUREMENT_BATCH, ProcurementBatchOwner, procurement_batch_match_rule
from .erpnext_ledger import Ledger, identity_of
from .ledger_documents import read_migrated_purchase_version
from .procurement_receipt_service import ProcurementReceiptAllocationOwner

PARTY_LINK_FIELDS = (
    ("procurements", "supplier_party_id", PROCUREMENT_BATCH, frozenset({"master_data_status"})),
)
MATERIAL_LINK_FIELDS = (
    ("procurements", "material_item_id", PROCUREMENT_BATCH, frozenset({"master_data_status"})),
)
UNIT_LINK_FIELDS = (
    ("procurements", "quantity_unit_id", PROCUREMENT_BATCH, frozenset({"master_data_status"})),
)
MASTER_DATA_LINK_FIELDS = {"material_item_id", "quantity_unit_id", "master_data_status"}


def _party_submit_fields(doc_type: str) -> frozenset[str]:
    """``allow_on_submit`` 从链接声明派生：引用列与伴随列可提交后改；按行声明再加 row_ref。"""

    fields = {
        field
        for _model, party_attr, declared_type, companions in PARTY_LINK_FIELDS
        if declared_type == doc_type
        for field in (party_attr, *companions)
    }
    for _model, column, declared_type, companions in (*MATERIAL_LINK_FIELDS, *UNIT_LINK_FIELDS):
        if declared_type == doc_type:
            fields |= {column, *companions, "row_ref"}
    return frozenset(fields)


async def _purchase_dates(db, source):
    prefix = source_document_ref(PROCUREMENT_BATCH, source.kind, source.ref) + ":"
    ledger = Ledger.open()
    try:
        days = []
        for doctype, day in (("Purchase Order", "transaction_date"), ("Purchase Invoice", "posting_date")):
            rows = await ledger.erp.list(doctype, fields=["bizhub_source_key", day], filters=[
                ["docstatus", "=", 1], ["bizhub_source_key", "like", prefix + "%"]], live=True)
            days.extend(row[day] for row in rows if row["bizhub_source_key"].startswith(prefix))
        if source.kind == "msg":
            prior = await read_migrated_purchase_version(ledger.erp, source.ref, require_version=True)
            if prior and prior[0]["docstatus"] == 1 and prior[1]["docstatus"] == 1:
                days.append(prior[0]["business_date"])
        return days
    finally:
        await ledger.close()


async def read_native_purchase_source(db, *, doc_type, sources, payload=None):
    """按原消息认回 ERPNext 上已办的采购（含已撤销的），含搬迁时按老采购行登记的单据。

    为什么：12-05 起没声明原生来源读法的单据类型，读单新单在查重时一律回“缺少原生查法”，判成重复身份
    转人工；采购单没声明，群里读出的每一笔采购都被拦下（20696 1000 克铂新料，#3668）。
    查法和写入方一致：本类来源键前缀（``plan_direct_purchase``）加搬迁单的来源消息号。
    """
    ledger = Ledger.open()
    try:
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for source in sources:
            prefix = source_document_ref(doc_type, source.kind, source.ref) + ":"
            for doctype, day in (("Purchase Order", "transaction_date"), ("Purchase Invoice", "posting_date"),
                                 ("Purchase Receipt", "posting_date")):
                rows = await ledger.erp.list(doctype, fields=["name", "docstatus", "bizhub_source_key", day], filters=[
                    ["docstatus", "in", [1, 2]], ["bizhub_source_key", "like", prefix + "%"]], live=True)
                found.update(((doctype, row["name"]), {"doctype": doctype, "name": row["name"],
                              "docstatus": row["docstatus"], "posting_date": row.get(day)})
                             for row in rows if str(row.get("bizhub_source_key") or "").startswith(prefix))
            if source.kind != "msg":
                continue
            for doctype in ("Purchase Invoice", "Purchase Receipt"):
                rows = await ledger.erp.list(doctype, fields=["name", "docstatus", "bizhub_source_key", "posting_date"],
                    filters=[["docstatus", "in", [1, 2]], ["bizhub_source_message", "=", str(source.ref)],
                             ["bizhub_source_key", "like", "opening:%procurements%"]], live=True)
                found.update(((doctype, row["name"]), {"doctype": doctype, "name": row["name"],
                              "docstatus": row["docstatus"], "posting_date": row.get("posting_date")})
                             for row in rows if identity_of(row["bizhub_source_key"]).startswith("bizhub:procurements:"))
        return [found[key] for key in sorted(found)]
    finally:
        await ledger.close()


def document_catalog_contribution(registry: Any = None) -> DocumentCatalogContribution:
    item_kinds: frozenset[str] = frozenset()
    if registry is not None:
        from .policy import assemble_procurement_settlement_policy

        item_kinds = frozenset(assemble_procurement_settlement_policy(registry).purchase_batch_item_kinds)
    return DocumentCatalogContribution(
        module_id=MODULE_ID,
        specs=(
            DocumentTypeSpec(
                doc_type="procurement_batch",
                source_business_dates=_purchase_dates,
                owner_module=MODULE_ID,
                header_model="ProcurementBatch",
                source_kinds=frozenset({"msg", "page", "legacy"}),
                item_kinds=item_kinds,
                match=procurement_batch_match_rule,
                native_source_reader=read_native_purchase_source,
                allow_on_submit=_party_submit_fields("procurement_batch") | frozenset({"invoice_expectation", "invoice_expectation_note"}),
                cutover="kernel",
                owner=ProcurementBatchOwner(),
                label_zh="采购单",
                preserve_on_message_reclassification=True,
                field_labels_zh={
                    "business_date": "业务日期",
                    "purchase_date": "采购日期",
                    "goods_received_date": "到货日期",
                    "invoice_date": "开票日期",
                    "workshop": "车间",
                    "supplier": "供应方",
                    "supplier_party_id": "供应商",
                    "item_name": "物料",
                    "unit": "单位",
                    "unit_price": "单价",
                    "quantity": "数量",
                    "total_amount": "总金额",
                    "is_taxed": "是否含税",
                    "inventory_effect": "库存影响",
                    "notes": "备注",
                },
                display_fields=("supplier", "item_name", "quantity", "unit", "total_amount"),
                display_numeric_units={"quantity": "", "total_amount": "元"},
            ),
            DocumentTypeSpec(
                doc_type="procurement_invoice",
                owner_module="procurement_settlement",
                header_model="ProcurementInvoice",
                source_kinds=frozenset({"msg", "taxinv", "page", "legacy"}),
                label_zh="采购发票",
                activity_kind="evidence",
                preserve_on_message_reclassification=True,
                field_labels_zh={"normalized_invoice_number": "发票号（规整后）", "supplier_party_id": "供应方（编号）",
                    "invoice_number": "发票号",
                    "invoice_date": "开票日期",
                    "total_amount": "金额",
                    "currency": "币种",
                    "supplier_legal_name": "供应商",
                    "buyer_legal_name": "购方",
                },
                display_fields=("invoice_number", "total_amount", "currency", "supplier_legal_name", "buyer_legal_name", "invoice_date"),
                display_numeric_units={"total_amount": ""},
            ),
            DocumentTypeSpec(
                doc_type="procurement_payment",
                owner_module="procurement_settlement",
                header_model="ProcurementPayment",
                source_kinds=frozenset({"msg", "bank", "page", "legacy"}),
                # 群里撤回付款消息：按来源消息号把 ERPNext 那笔付款原生作废（共用撤回入口读这一行）。
                erpnext_message_retraction=ErpnextMessageRetraction(
                    "Payment Entry", {"payment_type": "Pay", "party_type": "Supplier"},
                ),
                label_zh="采购付款",
                activity_kind="evidence",
                activity_tag_zh="付款",
                preserve_on_message_reclassification=True,
                field_labels_zh={
                    "payer_name": "付款单位",
                    "supplier": "收款供应商",
                    "status": "状态",
                    "business_date": "业务日期",
                    "amount": "金额",
                    "payment_method": "付款方式",
                    "reference_no": "流水号",
                    "currency": "币种",
                    "supplier_party_id": "供应商编号",
                    "payer_legal_name": "付款方",
                },
                display_fields=("amount", "currency", "supplier_party_id", "payer_legal_name", "business_date", "payment_method", "reference_no", "payer_name", "supplier", "status"),
                display_numeric_units={"amount": ""},
            ),
            DocumentTypeSpec(
                doc_type="procurement_invoice_allocation",
                owner_module="procurement_settlement",
                header_model=None,
                source_kinds=frozenset({"alloc", "legacy"}),
                label_zh="采购开票分摊",
                activity_kind="evidence",
                activity_tag_zh="开票分摊",
                preserve_on_message_reclassification=True,
                field_labels_zh={"invoice_id": "发票（编号）", "procurement_id": "采购行（编号）",
                                 "invoice_line_key": "票面行", "allocated_amount": "分摊金额"},
                display_fields=("invoice_id", "procurement_id", "allocated_amount"),
                display_numeric_units={"allocated_amount": "元"},
            ),
            DocumentTypeSpec(
                doc_type="procurement_payment_allocation",
                owner_module="procurement_settlement",
                header_model=None,
                source_kinds=frozenset({"alloc", "legacy"}),
                label_zh="采购付款分摊",
                activity_kind="evidence",
                activity_tag_zh="付款分摊",
                preserve_on_message_reclassification=True,
                field_labels_zh={"payment_id": "付款（编号）", "procurement_id": "采购行（编号）",
                                 "allocated_amount": "分摊金额"},
                display_fields=("payment_id", "procurement_id", "allocated_amount"),
                display_numeric_units={"allocated_amount": "元"},
            ),
            DocumentTypeSpec(
                doc_type="procurement_receipt_allocation",
                owner_module="procurement_settlement",
                header_model=None,
                source_kinds=frozenset({"alloc"}),
                cutover="kernel",
                owner=ProcurementReceiptAllocationOwner(),
                label_zh="采购收货认领",
            ),
        ),
    )
