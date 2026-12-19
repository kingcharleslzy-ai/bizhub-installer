"""Prepare ERPNext's custom permission rows for the BizHub fixtures."""

import frappe
from frappe.permissions import add_permission, setup_custom_perms


def prepare_custom_permissions(doctype, role_fixtures):
    if not frappe.db.exists("DocType", doctype):
        return  # Fresh install: the app's DocType is synced before after_install.

    # Frappe replaces the whole default permission table once any custom row exists.
    setup_custom_perms(doctype)
    # Fixtures match by name, but the old patch assigned a random name.
    for role, fixture_name in role_fixtures:
        for old_name in frappe.get_all("Custom DocPerm", filters={
            "parent": doctype, "role": role, "permlevel": 0, "if_owner": 0,
            "name": ["!=", fixture_name],
        }, pluck="name"):
            frappe.delete_doc("Custom DocPerm", old_name, ignore_permissions=True)


def prepare_fixtures():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    def field(name, label, kind="Data", **options):
        return {"fieldname": f"bizhub_{name}", "label": label, "fieldtype": kind,
                "read_only": 1, "no_copy": 1, "module": "BizHub ERP", **options}

    fields = {"Note": [
        field("office_date", "日报日期", "Date", search_index=1),
        field("office_title", "日报标题"),
        field("office_message", "来源消息", unique=1),
        field("office_group", "来源群"),
        field("office_sender", "发送人"),
        field("office_voided", "日报归档已撤回", "Check"),
        field("office_source_time", "报送时间", "Datetime"),
        field("attendance_date", "考勤导入日期", "Date", search_index=1),
        field("attendance_original_id", "原考勤批次编号"),
        field("attendance_source_sha256", "考勤源文件摘要"),
        field("attendance_row_count", "考勤导入行数", "Int"),
        field("attendance_source_time", "考勤导出时间", "Datetime"),
        field("electricity_checked_at", "国网同步采集时间", "Datetime", search_index=1),
        field("electricity_snapshot_sha256", "国网同步源摘要"),
        field("electricity_batch_status", "国网同步状态"),
        field("electricity_batch_ok", "国网同步成功", "Check"),
        field("electricity_company_count", "国网本次同步账号数", "Int"),
        field("electricity_daily_count", "国网本次同步日读数", "Int"),
        field("electricity_month_count", "国网本次同步月汇总数", "Int"),
    ]}
    # HRMS is optional for ordinary ERPNext sites.
    if "hrms" in frappe.get_installed_apps():
        fields["Employee Checkin"] = [field("source_key", "来源键", unique=1, hidden=1)]
        fields["Attendance"] = [
            field("source_key", "来源键", unique=1, hidden=1),
            field("attendance_identity", "原考勤员工标识"),
            field("attendance_result", "原考勤结果"),
            field("department", "原部门"),
            field("shift_name", "原班次"),
            field("morning_late_minutes", "上班迟到分钟", "Int"),
            field("late_minutes", "原迟到分钟", "Int"),
            field("early_leave_minutes", "原早退分钟", "Int"),
            field("leave_hours", "请假小时", "Float"),
            field("leave_type", "原请假类型"),
            field("attendance_imported_at", "考勤来源时间", "Datetime", search_index=1),
            field("attendance_batch", "导入源文件摘要"),
        ]
    if frappe.db.exists("Module Def", "BizHub ERP"):
        create_custom_fields(fields, update=False)
    if frappe.db.exists("Accounting Dimension", "Payer Entity") and not frappe.db.has_column("GL Entry", "payer_entity"):
        from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
            make_dimension_in_accounting_doctypes,
        )
        make_dimension_in_accounting_doctypes(doc=frappe.get_doc("Accounting Dimension", "Payer Entity"))
    # 考勤导入、后台考勤读数（大屏、早报、同步状态）用写账接口账号直接读员工、考勤、班次；
    # 写入走一次办完的口子，那里本来不查单据权限，所以只给“读”。人事模块装了才加（和上面考勤栏一样）。
    # 用 Frappe 自带 add_permission：先把标准权限复制成自定义行，已有同角色这一行就不动，重跑不重复。
    if "hrms" in frappe.get_installed_apps() and frappe.db.exists("Role", "BizHub Ledger Writer"):
        for doctype in ("Employee", "Attendance", "Shift Type"):
            add_permission(doctype, "BizHub Ledger Writer", 0)

    writer_doctypes = (
        "Workstation", "Workstation Type", "Plant Floor", "BOM", "Stock Entry", "Stock Entry Type",
        "Stock Reconciliation", "Comment", "File", "Production Run", "Account", "Batch", "Bin",
        "DocType", "Item", "Property Setter", "Sales Invoice", "Serial and Batch Bundle",
        "Stock Ledger Entry", "System Settings", "UOM", "Warehouse", "Shipment",
    )
    counter_doctypes = (
        "Batch", "Bin", "Item", "Serial and Batch Bundle", "Stock Ledger Entry",
        "Stock Reconciliation", "UOM", "Warehouse",
    )
    for doctype in dict.fromkeys((*writer_doctypes, *counter_doctypes)):
        prepare_custom_permissions(doctype, (
            (role, f"{prefix}-{frappe.scrub(doctype)}")
            for role, prefix, doctypes in (
                ("BizHub Ledger Writer", "bizhub-ledger-writer", writer_doctypes),
                ("BizHub 盘点员", "bizhub-stock-counter", counter_doctypes),
            )
            if doctype in doctypes
        ))

    # Keep standard permissions on fresh installs and any existing custom rows on upgrades.
    for doctype, name, filters in (
        ("Custom DocPerm", "bizhub-stock-balance-report-stock_ledger_entry", {
            "parent": "Stock Ledger Entry", "role": "BizHub 库存结存报表只读", "permlevel": 0, "if_owner": 0,
        }),
        ("Custom Role", "bizhub-stock-balance-report", {"report": "Stock Balance"}),
    ):
        for old_name in frappe.get_all(doctype, filters={**filters, "name": ["!=", name]}, pluck="name"):
            frappe.delete_doc(doctype, old_name, ignore_permissions=True)


def sync_stocktake_check_permissions():
    """Keep site-specific read roles when standard stocktake permissions change."""
    doctype = "BizHub Stocktake Check"
    if not frappe.db.exists("Custom DocPerm", {"parent": doctype}):
        return

    for standard in frappe.get_doc("DocType", doctype).permissions:
        filters = {"parent": doctype, "role": standard.role,
                   "permlevel": standard.permlevel, "if_owner": standard.if_owner}
        name = frappe.db.get_value("Custom DocPerm", filters)
        custom = frappe.get_doc("Custom DocPerm", name) if name else frappe.new_doc("Custom DocPerm")
        rights = {key: standard.get(key) for key in ("read", "write", "create", "report")}
        if not name or any(custom.get(key) != value for key, value in rights.items()):
            custom.update({**filters, **rights, "parenttype": "DocType", "parentfield": "permissions"})
            custom.save()
