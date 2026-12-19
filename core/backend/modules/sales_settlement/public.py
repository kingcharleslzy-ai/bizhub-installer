"""收款、开票、分摊的对外接口；客户规则经 :mod:`.policy` 注入。"""

from __future__ import annotations

from . import settlement_document_owners
from .erpnext_orders import delivery_rows
from .policy import SalesSettlementPolicy, settlement_policy
from .erpnext_ledger import Ledger, SalesAllocationConflict, payment_identity, require_distinct_customer_receipt
from .erpnext_ledger import item_code as sales_item_code  # 销售货品编码（品名＋单位），全系统同一种写法
from . import sales_money  # 销售的钱直写口子（读单、值班台、统一更正调它）
from .erpnext_ledger import identity_of as sales_identity_of  # 来源键 → 销售单身份（新旧两种写法同一认法）
from .price_candidates import sales_price_candidates  # 消息没写价时摆给读单模型的价格候选
from .vat_invoices import all_issued_invoices, issued_vat_invoice_actions, issued_vat_faces
from .opening_receivables import (
    OPENING_PACK_VERSION,
    apply_opening_pack,
    derive_opening_pack,
    preview_opening_pack,
    readback_opening,
)
from .buyer_prices import (
    CUSTOMER_PRICES_PACK_VERSION,
    CustomerPriceChange,
    apply_customer_price_change,
    apply_customer_prices_pack,
    customer_item_prices,
    derive_customer_prices_pack,
    item_price_is_valid,
    preview_customer_prices_pack,
    readback_customer_prices,
    selling_price_list,
)
from .buyer_settings import (
    CUSTOMER_SETTINGS_PACK_VERSION,
    apply_customer_settings_pack,
    derive_customer_settings_pack,
    preview_customer_settings_pack,
    readback_customer_settings,
)
from .ledger_documents import (
    AllocationResolver,
    SALES_MONEY_FIELDS,
    party_name,
    read_sales_ledger_workspace,
    read_sales_customer_financials,
    read_erpnext_sales_month,
    read_erpnext_sales_receipts,
    read_sales_order_invoice_links,
    read_shipment_invoice_totals,
    shipment_invoices,
    read_sales_invoice_matches,
    customer_merge_references,
    customer_payment_count,
    erpnext_money_links,
    apply_sales_pricing_patch,
    guard_sales_customer_change,
    item_pricing_changed,
    item_pricing_snapshot,
    materialize_sales_money,
    shipment_prices,
    refresh_sales_money,
    receivable_change,
    sales_money_view,
    sales_money_views,
    sales_pricing_changed,
    sales_ref_for_order,
    sales_row_id_for_ref,
    read_ledger_line_candidates,
    read_sales_order_rough_lines,
    read_sales_shipment_candidates,
)
from .sales_allocation_amendment_service import (
    parse_money,
    parse_sales_money,
)
from .sales_invoice_detail_allocation import issued_tax_invoice_is_allocated
from .sales_payment_service import (
    SalesPaymentError,
    normalize_sales_payment_reference,
    sales_payment_write_date,
)
from .delivery_note_correction import delivery_logistics_requirement, delivery_note_needs_no_waybill  # 发货单说明栏里记的物流要求；不该有运单号的发货单
from .sales_waybills import (
    DELIVERY_NOTE_ORIGIN,
    SalesWaybill,
    SalesWaybillUnavailable,
    delivery_note_logistics_rows,
    delivery_note_shipped_at,
    sales_waybills,
)
from .plan_orders import (
    order_identity as plan_order_identity,
    read_order_fulfilment,
    read_short_delivery_tolerances,
)
from .sales_plan_source import (
    apply_sales_plan,
    load_sales_plan_lines,
    sales_plan_documents_by_source,
    sales_plan_order_batch_taken,
)
from .sales_settlement_service import (
    SalesSettlementError,
    _active_invoice_allocated_total as active_invoice_allocated_total,
    normalize_invoice_number,
    resolve_own_company_identity,
)
from .settlement_document_owners import (
    ALLOCATION_SOURCE_KIND,
    PACKING_SLIP_SHAPE,
    SALES_INVOICE_ALLOCATION,
    SALES_PAYMENT_ALLOCATION,
    SalesPlanOwner,
    sales_batch_match_rule,
)

from .statement_reconciliation import read_statement_sheet, compare_reference_statement_sheet
from .source_contracts import customer_statement_spec
from .edit_datasets import edit_datasets
# 读单收款、读单开票：读单落账总口按清单登记的写口取（预览就是写口带“只预览”）。
from .trade_ledger_apply import apply_customer_order_payload, apply_sales_invoice_payload, apply_sales_payment_command



def document_catalog_contribution():
    """本模块登记的单据类型（``document.catalog.sales_settlement``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide()


__all__ = [name for name in dir() if not name.startswith("_") and name != "annotations"]
