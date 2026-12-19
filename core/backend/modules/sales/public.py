"""Stable facade for generic sales helpers, pricing, returns, and relation reads."""

from __future__ import annotations

from . import return_origin, return_writes
from .contracts import InvoiceShipmentCoverage
from .relation_reads import (
    SalesRelationExtension,
    plan_settled,
    read_latest_capacity_sale,
    read_order_by_external_item,
    read_order_preview,
    read_order_relation_candidates,
    read_return_case_candidates,
)
from .return_origin import returned_quantity
from .return_receipts import match_receipt_groups
from .return_todos import ATTENTION_FIELDS as RETURN_TODO_ATTENTION_FIELDS, return_todo_attention
from .segmented_pricing import calculate_segmented_pricing

__all__ = [
    "InvoiceShipmentCoverage",
    "RETURN_TODO_ATTENTION_FIELDS",
    "SalesRelationExtension",
    "calculate_segmented_pricing",
    "match_receipt_groups",
    "plan_settled",
    "read_latest_capacity_sale",
    "read_order_by_external_item",
    "read_order_preview",
    "read_order_relation_candidates",
    "read_return_case_candidates",
    "return_origin",
    "return_todo_attention",
    "return_writes",
    "returned_quantity",
]


def native_actions():
    from backend.modules.trade_core.public import NativeAction
    return (
        NativeAction("delivery", "Sales Order", "Delivery Note",
                     "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note", "so_detail", "delivered_qty"),
        NativeAction("sales_return", "Delivery Note", "Delivery Note",
                     "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return", "dn_detail"),
        NativeAction("allowance", "Sales Invoice", "Sales Invoice",
                     "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_sales_return", "sales_invoice_item"),
    )


__all__.append("native_actions")
