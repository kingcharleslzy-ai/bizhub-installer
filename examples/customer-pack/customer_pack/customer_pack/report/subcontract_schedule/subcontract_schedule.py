from __future__ import annotations

import frappe

ALLOWED_ROLES = frozenset(
    {
        "Purchase User",
        "Purchase Manager",
        "Stock User",
        "Stock Manager",
        "BizHub 只读查询",
        "BizHub 所有者",
        "System Manager",
    }
)


def _authorized_companies(filters: dict | None) -> list[str]:
    user = str(getattr(frappe.session, "user", "") or "")
    if not user or user == "Guest":
        raise frappe.PermissionError("Login required")
    user_roles = set(frappe.get_roles(user))
    if not (user_roles & ALLOWED_ROLES):
        raise frappe.PermissionError("Insufficient role for Subcontract Schedule")
    if not frappe.has_permission("Purchase Order", "read", user=user):
        raise frappe.PermissionError("Purchase Order read permission required")

    readable_companies = list(frappe.get_list("Company", pluck="name") or [])
    if not readable_companies:
        raise frappe.PermissionError("Company read permission required")

    requested = str((filters or {}).get("company") or "").strip()
    if requested:
        if requested not in readable_companies or not frappe.has_permission(
            "Company", "read", doc=requested, user=user
        ):
            raise frappe.PermissionError("Requested company is outside permitted scope")
        return [requested]
    return readable_companies


def get_columns() -> list[dict]:
    return [
        {
            "fieldname": "purchase_order",
            "label": "采购单号",
            "fieldtype": "Link",
            "options": "Purchase Order",
            "width": 160,
        },
        {
            "fieldname": "supplier_name",
            "label": "往来供应商",
            "fieldtype": "Data",
            "width": 180,
        },
        {
            "fieldname": "item_code",
            "label": "物料编码",
            "fieldtype": "Link",
            "options": "Item",
            "width": 150,
        },
        {
            "fieldname": "item_name",
            "label": "物料名称",
            "fieldtype": "Data",
            "width": 180,
        },
        {
            "fieldname": "schedule_date",
            "label": "要求交期",
            "fieldtype": "Date",
            "width": 120,
        },
        {
            "fieldname": "ordered_qty",
            "label": "订购数量",
            "fieldtype": "Float",
            "width": 110,
        },
        {
            "fieldname": "received_qty",
            "label": "已收数量",
            "fieldtype": "Float",
            "width": 110,
        },
        {
            "fieldname": "pending_qty",
            "label": "待收数量",
            "fieldtype": "Float",
            "width": 110,
        },
        {
            "fieldname": "uom",
            "label": "单位",
            "fieldtype": "Data",
            "width": 80,
        },
    ]


def execute(filters: dict | None = None) -> tuple[list[dict], list[dict]]:
    companies = _authorized_companies(filters)
    # Query Purchase Order through Frappe's ORM list API first so row-level User Permissions
    # (Company, Supplier, if_owner, and permission_query_conditions) are strictly enforced.
    permitted_orders = frappe.get_list(
        "Purchase Order",
        filters={
            "docstatus": 1,
            "company": ["in", companies],
            "status": ["not in", ["Closed", "Completed", "Cancelled"]],
        },
        fields=["name", "supplier_name"],
        order_by="transaction_date asc, name asc",
        limit_page_length=500,
    ) or []
    if not permitted_orders:
        return get_columns(), []
    order_names = [str(order["name"]) for order in permitted_orders if order.get("name")]
    if not order_names:
        return get_columns(), []
    placeholders = ", ".join(["%s"] * len(order_names))
    # Never select protected cost, rate, valuation_rate, or amount columns here.
    rows = frappe.db.sql(
        f"""
        SELECT
            po.name AS purchase_order,
            po.supplier_name AS supplier_name,
            poi.item_code AS item_code,
            poi.item_name AS item_name,
            poi.schedule_date AS schedule_date,
            poi.qty AS ordered_qty,
            IFNULL(poi.received_qty, 0) AS received_qty,
            (poi.qty - IFNULL(poi.received_qty, 0)) AS pending_qty,
            poi.uom AS uom
        FROM `tabPurchase Order` po
        INNER JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
        WHERE po.name IN ({placeholders})
          AND poi.qty > IFNULL(poi.received_qty, 0)
        ORDER BY poi.schedule_date ASC, po.name ASC, poi.idx ASC
        LIMIT 500
        """,
        tuple(order_names),
        as_dict=True,
    )
    return get_columns(), list(rows or [])
