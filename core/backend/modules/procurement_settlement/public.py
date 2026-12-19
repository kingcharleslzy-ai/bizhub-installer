"""采购直写、读单候选、发票分类与收货认领接口。"""

from __future__ import annotations

from . import procurement_money
from .document_catalog import MATERIAL_LINK_FIELDS, PARTY_LINK_FIELDS, UNIT_LINK_FIELDS
from .document_owners import BATCH_SHAPE, PROCUREMENT_BATCH, ProcurementBatchOwner, procurement_batch_match_rule
from .edit_datasets import edit_datasets
from .policy import ProcurementSettlementPolicy, procurement_settlement_policy
from .procurement_settlement_service import (
    ProcurementSettlementError,
    _normalized_item_name,
    _normalized_procurement_unit,
    _procurement_package_regexes,
    build_procurement_invoice_reconciliation_plan,
    list_invoice_derived_candidates,
    manual_business_classification_actions,
    normalize_procurement_invoice_number,
    normalize_procurement_payment_reference,
    parse_procurement_money,
    parse_procurement_signed_money,
    parse_received_invoice_lines,
    procurement_amount_candidates,
    set_received_tax_invoice_business_classification,
    validate_received_tax_invoice_business_classification,
)
from .ledger_documents import (
    direct_purchase_invoice,
    ledger_identities,
    ledger_purchase_lines,
    ledger_purchase_names,
    load_supplier_card_projection,
    match_direct_purchase,
    native_uom,
    party_name,
    plan_direct_purchase,
    purchase_material,
    purchase_source_rows,
    purchase_source_snapshot,
    read_ledger_line_candidates,
    read_migrated_purchase_version,
    received_vat_allocations,
    resolve_ledger_purchase,
    supplement_ledger_purchase,
)
from .procurement_receipt_service import (
    ProcurementReceiptError,
    create_procurement_receipt_allocation,
    procurement_receipt_candidates,
    procurement_receipt_reversal_blockers,
    reverse_procurement_receipt_allocation,
    receipt_allocations_for_events,
)
from .subcontract_fees import (
    RECONCILE_LABELS,
    BILLING_BASES,
    StatementLine,
    SubcontractFeePolicy,
    SubcontractOrder,
    SubcontractStatement,
    subcontract_fee_findings,
    subcontract_fee_policy,
    subcontract_fee_relation,
    subcontract_fee_states,
)
from .erpnext_ledger import (
    Ledger, LedgerError, LedgerUnavailable, legacy_line_identity, migrated_purchase_record,
    payment_identity, require_distinct_supplier_payment, source_revised,
)


from .trade_ledger_apply import (
    apply_procurement_batch_payload,
    apply_procurement_invoice_payload,
    apply_procurement_payment_evidence_payload,
    preview_procurement_batch_payload,
    preview_procurement_invoice_payload,
    preview_procurement_payment_evidence_payload,
)


def document_catalog_contribution(registry=None):
    """本模块登记的单据类型（``document.catalog.procurement_settlement``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide(registry)


__all__ = [name for name in dir() if not name.startswith("__") and name != "annotations"]
