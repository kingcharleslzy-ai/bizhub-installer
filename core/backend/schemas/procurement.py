"""采购模块 schemas."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel

from .source_trace import BusinessEditMetaOut, SourceTraceOut


class ProcurementEntryCreate(BaseModel):
    seq_no: int | None = None
    supplier: str | None = None
    supplier_party_id: int | None = None
    workshop: str | None = None
    item_name: str
    material_item_id: int | None = None
    unit: str | None = None
    quantity_unit_id: int | None = None
    master_data_status: Literal["resolved", "partial", "unresolved"] = "unresolved"
    unit_price: Decimal | None = None
    quantity: Decimal | None = None
    total_amount: Decimal | None = None
    is_taxed: bool = False
    purchase_date: date | None = None
    goods_received_date: date | None = None
    invoice_date: date | None = None
    invoice_expectation: Literal["unknown", "expected", "not_available"] = "unknown"
    invoice_expectation_note: str = ""
    notes: str | None = None
    source_kind: str | None = None
    source_detail: str | None = None


class ProcurementEntryOut(ProcurementEntryCreate):
    id: str | int
    line_ref: str | None = None
    procurement_id: int | None = None
    supplier_card_ref: str | None = None
    card_ref: str | None = None
    batch_id: int | None = None
    business_date: date | None = None
    effective_date: date | None = None
    source_wechat_message_id: int | None = None
    source_message_id: str | None = None
    source_group_name: str | None = None
    reported_date_text: str | None = None
    supplier_canonical_name: str | None = None
    material_canonical_name: str | None = None
    quantity_unit_code: str | None = None
    receipt_status: Literal["not_required", "pending", "partial", "received", "unresolved"] = "unresolved"
    received_quantity: Decimal | None = None
    receipt_allocation_count: int = 0
    source_trace: SourceTraceOut | None = None
    edit_meta: BusinessEditMetaOut | None = None
    # 采购 Owner 的显示口径（procurement_workspace_service.procurement_display_fields）：页面与卡片共用。
    display_unit: str = ""
    category: str = "other"
    created_at: datetime

    model_config = {"from_attributes": True}


class ProcurementBatchOut(BaseModel):
    id: int
    business_date: date | None = None
    source_wechat_message_id: int | None = None
    source_message_id: str | None = None
    source_group_name: str | None = None
    sender: str | None = None
    batch_kind: str | None = None
    reported_date_text: str | None = None
    summary: str | None = None
    notes: str | None = None
    entry_count: int = 0
    entry_total_amount: float | None = None
    entries: list[ProcurementEntryOut] = []
    source_trace: SourceTraceOut | None = None
    created_at: datetime


class ProcurementOverviewOut(BaseModel):
    year_scope: int = 2026
    date_mode: str = "wechat_message_date_only"
    latest_business_date: str | None = None
    summary: dict[str, Any] = {}
    trend: list[dict[str, Any]] = []
    breakdown: dict[str, Any] = {}
    highlights: dict[str, Any] = {}
    feed: list[dict[str, Any]] = []


class ProcurementHistoryOverviewOut(BaseModel):
    source_kind: str = "excel_legacy"
    year_options: list[int] = []
    latest_business_date: str | None = None
    summary: dict[str, Any] = {}
    trend: list[dict[str, Any]] = []
    breakdown: dict[str, Any] = {}
    feed: list[dict[str, Any]] = []


class ProcurementWorkspaceEntryOut(ProcurementEntryOut):
    effective_date: date
    canonical_record_id: str | int
    duplicate_record_ids: list[int] = []
    duplicate_count: int = 1
    arrival_status: Literal["pending", "received"]
    invoice_status: str = "unregistered"
    invoiced_amount: Decimal = Decimal("0")
    invoice_allocation_count: int = 0
    payment_status: str = "unregistered"
    paid_amount: Decimal = Decimal("0")
    payment_allocation_count: int = 0
    remaining_payable: Decimal | None = None


class ProcurementWorkspaceMonthOut(BaseModel):
    month: str
    label: str
    item_count: int
    total_amount: float = 0
    pending_count: int = 0
    items: list[ProcurementWorkspaceEntryOut] = []


class ProcurementWorkspaceOut(BaseModel):
    references: dict[str, Any] | None = None
    year_scope: int = 2026
    current_month: str
    search: str | None = None
    item_count: int = 0
    raw_record_count: int = 0
    duplicate_suppressed_count: int = 0
    total_amount: float = 0
    pending_count: int = 0
    invoice_derived_candidate_count: int = 0
    invoice_derived_ready_count: int = 0
    groups: list[ProcurementWorkspaceMonthOut] = []


class ProcurementArrivalRequest(BaseModel):
    received: bool
    received_date: date | None = None


class ProcurementArrivalOut(BaseModel):
    canonical_record_id: str | int
    updated_record_ids: list[str | int] = []
    goods_received_date: date | None = None
    arrival_status: Literal["pending", "received"]


class ProcurementReceiptAllocationCreate(BaseModel):
    receipt_event_id: int
    allocated_quantity: Decimal
    quantity_unit_id: int
    notes: str = ""


class ProcurementReceiptAllocationReverse(BaseModel):
    notes: str = ""


class ProcurementInvoiceCreate(BaseModel):
    invoice_number: str = ""
    supplier_party_id: int
    invoice_date: date
    total_amount: Decimal
    supplier_legal_name: str = ""
    supplier_tax_id: str = ""
    buyer_legal_name: str = ""
    buyer_tax_id: str = ""
    source_ref: str = ""
    notes: str = ""


class ProcurementInvoiceAllocationCreate(BaseModel):
    invoice_number: str = ""
    purchase_line_ref: str = ""
    procurement_id: str | int | None = None
    allocated_amount: Decimal
    invoice_line_key: str = ""
    source_ref: str = ""
    notes: str = ""


class ProcurementTaxInvoiceAllocationCreate(BaseModel):
    procurement_id: str | int
    allocated_amount: Decimal
    invoice_line_key: str = ""


class ProcurementInvoiceAllocationAmend(BaseModel):
    allocated_amount: Decimal
    invoice_date: date | None = None
    notes: str = ""


class ProcurementPaymentCreate(BaseModel):
    supplier_party_id: int
    business_date: date | None = None
    amount: Decimal
    payment_method: Literal[
        "bank_transfer", "bank_acceptance", "cash", "other", "unknown"
    ] = "unknown"
    reference_no: str = ""
    payer_legal_name: str = ""
    payer_tax_id: str = ""
    source_ref: str = ""
    notes: str = ""


class ProcurementPaymentAllocationCreate(BaseModel):
    procurement_id: str | int
    allocated_amount: Decimal
    source_ref: str = ""
    notes: str = ""


class ProcurementPaymentAllocationAmend(BaseModel):
    allocated_amount: Decimal
    business_date: date | None = None
    notes: str = ""


class ProcurementSettlementReverse(BaseModel):
    reason: str = ""
    notes: str = ""


class ProcurementInvoiceExpectationUpdate(BaseModel):
    invoice_expectation: Literal["unknown", "expected", "not_available"]
    note: str = ""


class ProcurementInvoiceDerivedResolution(BaseModel):
    action: Literal[
        "linked_existing",
        "created_procurement",
        "ignored",
        "non_procurement",
        "routed_platinum",
        "routed_processing",
        "classified_ordinary",
        "rejected_for_procurement",
        "restore",
    ]
    procurement_id: int | None = None
    notes: str = ""


class ProcurementInvoiceBusinessClassificationUpdate(BaseModel):
    classification: Literal[
        "unclassified",
        "ordinary",
        "expense",
        "platinum",
        "processing",
    ]
