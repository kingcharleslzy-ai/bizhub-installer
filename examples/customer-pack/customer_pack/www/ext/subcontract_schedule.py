from __future__ import annotations

import frappe

from customer_pack.customer_pack.report.subcontract_schedule.subcontract_schedule import (
    ALLOWED_ROLES,
    execute,
)

no_cache = 1


def get_context(context):
    user = str(getattr(frappe.session, "user", "") or "")
    if not user or user == "Guest":
        raise frappe.PermissionError("Login required")
    user_roles = set(frappe.get_roles(user))
    if not (user_roles & ALLOWED_ROLES) or not frappe.has_permission("Purchase Order", "read", user=user):
        raise frappe.PermissionError("Insufficient permission for /ext/subcontract-schedule")

    columns, rows = execute({})
    context.no_cache = 1
    context.page_title = "外协排程看板"
    context.back_href = "/app/"
    context.columns = columns
    context.rows = rows
    context.total_pending_lines = len(rows)
    return context
