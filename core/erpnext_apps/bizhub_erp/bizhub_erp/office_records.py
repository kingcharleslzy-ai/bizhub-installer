"""Office record identities and fields shared by the ERPNext write and migration paths."""

import json
import re
from hashlib import sha256
from html import escape


ATTENDANCE_STATUS = {
    "正常": "Present", "迟到": "Present", "早退": "Present", "迟到早退": "Present",
    "旷工": "Absent", "缺勤": "Absent", "出勤": "Present", "外勤": "Present",
}


NO_RESULT = ("", "-")


def native_attendance_status(result, has_punch):
    """得力原行记成原生考勤单时的状态；得力原结果另外照原样记在“原考勤结果”栏。

    原结果能对上的照对（正常、迟到 → 出勤；旷工 → 缺勤）；对不上的按最可能的记：打过卡算出勤，
    缺卡、一次卡没打算缺勤。得力没出结果（“-”）又没打卡的（多是休息日）返回 None，不建考勤单——
    记成缺勤会弄错原生出勤统计；报表按导入日补“没打卡”（office_attendance.attendance_rows）。"""
    if not has_punch and str(result or "").strip() in NO_RESULT:
        return None
    return ATTENDANCE_STATUS.get(result) or ("Present" if has_punch else "Absent")


_CLOCK = re.compile(r"\d{1,2}:\d{2}")
_TRAILING_RANGE = re.compile(r"[\s:：/]*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}\s*$")


def deli_shift(text, start, end):
    """得力原班次 → 原生班次主档 Shift Type：{"name", "start_time", "end_time"}；不带上下班时间的返回 None。

    原文另外每一行都照记在“原班次”栏（和“原考勤结果”一个做法），这里只管原生班次栏能不能填。
    名字：原文去掉末尾的时间段和冒号、斜杠，再接“上班-下班”，如“白班: / 08:00-17:15” → “白班 08:00-17:15”；
    起止时间取得力的计划上下班。“免考勤”“-”这类没有上下班时间的，原生班次主档建不成（它必须有起止时间），
    原生班次栏空着。每天写入和整库搬迁都用这一个函数，两边建出来的班次名一字不差。"""
    start, end = str(start or "").strip(), str(end or "").strip()
    if not (_CLOCK.fullmatch(start) and _CLOCK.fullmatch(end)):
        return None
    label = _TRAILING_RANGE.sub("", str(text or "").strip()).strip(" :：/")
    return {"name": f"{label} {start}-{end}".strip(), "start_time": start, "end_time": end}


def ensure_shift_type(shift):
    """原生班次主档缺了就建（和单据在同一个请求、同一个事务里）。"""
    import frappe

    if shift and not frappe.db.exists("Shift Type", shift["name"]):
        frappe.get_doc({"doctype": "Shift Type", **shift}).insert(ignore_permissions=True)


ELECTRICITY = "Electricity Record"
ELECTRICITY_FIELDS = {
    "usage": {field: field for field in (
        "total_usage_kwh", "tip_usage_kwh", "peak_usage_kwh", "flat_usage_kwh", "valley_usage_kwh", "charge_yuan"
    )},
    "balance": {
        "account_balance_yuan": "account_balance_yuan", "amount_due_yuan": "balance_amount_due_yuan",
        "as_of_text": "as_of_text",
    },
    "summary": {
        "total_usage_kwh": "summary_total_usage_kwh", "charge_yuan": "summary_charge_yuan",
        "begin_date": "summary_begin_date", "end_date": "summary_end_date", "meter_read_time": "meter_read_time",
    },
    "bill": {
        **{field: f"bill_{field}" for field in (
            "begin_date", "end_date", "total_usage_kwh", "tip_usage_kwh", "peak_usage_kwh",
            "flat_usage_kwh", "valley_usage_kwh",
        )},
        **{field: field for field in (
            "total_charge_yuan", "year_usage_kwh", "year_charge_yuan", "amount_due_yuan",
            "power_factor_adjustment_yuan", "transformer_loss_usage_kwh", "transformer_loss_charge_yuan",
            "line_items_json",
        )},
    },
}


def electricity_identity(account, kind, day):
    return "electricity:" + sha256(f"{account}\n{kind}\n{day}".encode()).hexdigest()


def electricity_fields(group, row, *, key, collected_at):
    fields = {target: row.get(original) for original, target in ELECTRICITY_FIELDS[group].items()}
    if group == "bill":
        raw = json.loads(row.get("raw_json") or "{}")
        fields["bill_analysis_json"] = json.dumps({
            key: raw[key] for key in ("efficiency_score", "industry_ranking_percent", "analysis_texts") if key in raw
        }, ensure_ascii=False, sort_keys=True)
    return {
        **fields, f"{group}_source_key": key, f"{group}_collected_at": collected_at,
        f"{group}_fields": ",".join(field for field, value in fields.items() if value not in (None, "")),
    }


# 办公日报、考勤批次、电费批次存成原生便笺，一律公开（public=1）：便笺原生只给建单人看，除非公开；
# 系统只有所有者一人用、他要看见全部（总管 11-24 定）。以后真要分人看，换成按角色的单据，不在便笺上补分享。
OFFICE_NOTE_PUBLIC = 1


def office_daily_content(day, group, source_time):
    return escape(" · ".join(value for value in (day, group, source_time) if value))


# 来源栏（总管 11-25）：只记“这一行出自哪份原件、什么时候来的”，不是业务事实（来源键之外按单据类型登记，
# 电费按这次同步的那一组）。认到已有的单以后，只有业务栏变了才改写（考勤是作废重建）；业务栏一样、只是
# 来源新了（更新的一份导出、更新的一次快照），单子一栏不动，只补挂新原件。办公三类同一条规矩，只在这里登记。
OFFICE_SOURCE_FIELDS = {
    "Attendance": ("bizhub_attendance_batch", "bizhub_attendance_imported_at"),
    ELECTRICITY: ("{group}_source_key", "{group}_collected_at"),
}


def office_source_fields(action):
    return {"bizhub_source_key", *(
        field.format(group=action.get("group")) for field in OFFICE_SOURCE_FIELDS.get(action["doctype"], ())
    )}


def office_target(action, *, lock=False):
    import frappe

    doctype, values = action["doctype"], action["doc"]
    key = values.get("bizhub_source_key", "")
    if doctype == ELECTRICITY:
        kind, day, account = action["kind"], action["date"], action["account"]["company_key"]
        group = action["group"]
        if kind not in ("Daily", "Monthly") or group not in (
            ("usage", "balance") if kind == "Daily" else ("summary", "bill")
        ):
            frappe.throw("用电同步的账号、日期或来源键不一致")
        key = electricity_identity(account, kind, day)
        values = {
            **{field: action["account"].get(field) for field in (
                "company_key", "account_name", "account_label_masked", "user_id_tail"
            )},
            "bizhub_source_key": key, "record_key": key, "record_kind": kind, "record_date": day,
            "source": "sgcc_95598",
            **electricity_fields(group, action["row"], key=action["source"], collected_at=action["collected_at"]),
        }
        filters = {"record_key": key}
    elif doctype == "Note" and key.startswith("office-daily:msg:"):
        source = str(values.get("bizhub_office_message") or "")
        if not source.isdecimal() or key != f"office-daily:msg:{source}" or values.get("public") != OFFICE_NOTE_PUBLIC:
            frappe.throw("办公日报必须按来源消息写入公开便笺")
        filters = {"bizhub_office_message": source}
    elif doctype == "Note" and key.startswith("attendance-batch:deli:") and values.get("public") == OFFICE_NOTE_PUBLIC:
        filters = {"bizhub_attendance_source_sha256": key.rsplit(":", 1)[-1]}
    elif doctype == "Note" and key.startswith("electricity-batch:sgcc:") and values.get("public") == OFFICE_NOTE_PUBLIC:
        filters = {"bizhub_electricity_snapshot_sha256": values["bizhub_electricity_snapshot_sha256"]}
    elif doctype == "Attendance" and key.startswith("attendance:deli:") and action.get("attendance_source"):
        shift = deli_shift(*(action.get("deli_shift") or (None, None, None)))
        action["shift_type"] = shift
        values = {**values, "shift": shift["name"] if shift else None, "status": native_attendance_status(
            values["bizhub_attendance_result"], values.get("in_time") or values.get("out_time")
        )}
        filters = {"employee": values["employee"], "attendance_date": values["attendance_date"], "docstatus": 1}
    elif doctype == "Employee Checkin" and key.startswith("checkin:deli:"):
        filters = {"employee": values["employee"], "time": values["time"], "log_type": values["log_type"]}
        punch_field = "in_time" if values["log_type"] == "IN" else "out_time"
        current = frappe.db.get_value("Attendance", {
            "employee": values["employee"], "attendance_date": str(values["time"])[:10], "docstatus": 1,
            punch_field: values["time"],
        }, "name")
        if current:
            values = {**values, "attendance": current}
    else:
        frappe.throw("办公同步单据类型或来源键无效")
    names = frappe.get_all(doctype, filters=filters, pluck="name", limit=2)
    if len(names) > 1:
        frappe.throw("办公同步找到多张现有单，须先核对来源")
    doc = frappe.get_doc(doctype, names[0], for_update=lock) if names else None
    if doc:
        if not doc.get("bizhub_source_key"):
            frappe.throw("已存在人工录入的单据，须先核对")
        values = {**values, "bizhub_source_key": doc.bizhub_source_key}
    return doc, values


def sync_office_record(action, files, *, write=False, preview=False):
    import frappe
    from frappe.utils import get_datetime

    from bizhub_erp.ledger_apply import _attach, _fresh_key, _has_attachment, _refs

    doctype = action["doctype"]
    doc, values = office_target(action, lock=write)
    meta = frappe.get_meta(doctype)
    for key in values:
        if not meta.get_field(key) or meta.get_field(key).fieldtype in ("Table", "Table MultiSelect"):
            frappe.throw(f"办公同步字段无效 {doctype}.{key}")
    refs = _refs(action, files)
    stamp_field = f"{action['group']}_collected_at" if doctype == ELECTRICITY else (
        "bizhub_attendance_imported_at" if doctype == "Attendance" else None
    )
    previous = doc.get(stamp_field) if doc and stamp_field else None
    supplied = values.get(stamp_field) if stamp_field else None
    stale = previous and (not supplied or get_datetime(previous) > get_datetime(supplied))
    if doctype == "Attendance" and supplied:
        # 只和这天“别的”导出比：同一份原表的批次便笺就是它自己，库里存的旧时刻不能让它显得比自己旧。
        latest_batch = frappe.get_all("Note", filters={
            "bizhub_attendance_date": values["attendance_date"],
            "bizhub_attendance_source_sha256": ["!=", values.get("bizhub_attendance_batch") or ""],
        }, fields=["bizhub_attendance_source_time"], order_by="bizhub_attendance_source_time desc", limit=1)
        if latest_batch and latest_batch[0].bizhub_attendance_source_time:
            stale = stale or get_datetime(latest_batch[0].bizhub_attendance_source_time) > get_datetime(supplied)
        if stale and doc is None:
            return "", [], False
    if doctype == "Attendance" and not values.get("status"):
        # 得力最新一份说这天没出结果又没打卡：不留考勤单（报表按导入日补“没打卡”）；
        # 之前按旧一份建过的，作废掉，免得旧结论留在原生统计里。
        if doc and not stale:
            if not write:
                return None, [], False
            doc.flags.ignore_permissions = True
            doc.cancel()
        return "", [], False
    source_fields = office_source_fields(action)
    changed = doc is None or (not stale and any(
        not same_office_value(doc.get(key), value, meta.get_field(key))
        for key, value in values.items() if key not in source_fields
    ))
    if doctype == ELECTRICITY and supplied and (not previous or get_datetime(supplied) > get_datetime(previous)):
        changed = True
    has_files = doc is not None and all(_has_attachment(doctype, doc.name, files[ref]) for ref in refs)
    if not write:
        return doc.name if doc and not changed and has_files else None, [], False
    if changed:
        if doc and doctype == "Attendance":
            doc.flags.ignore_permissions = True
            doc.cancel()
            doc = None
        if doc is None:
            if doctype == "Attendance":
                values["bizhub_source_key"] = _fresh_key(doctype, values["bizhub_source_key"].split("~", 1)[0])
                shift = action.get("shift_type")
                if (shift or {}).get("name") != values.get("shift"):
                    frappe.throw("考勤单的班次和班次主档不一致")
                ensure_shift_type(shift)
            initial = dict(values, doctype=doctype)
            attendance = initial.pop("attendance", None) if doctype == "Employee Checkin" else None
            doc = frappe.get_doc(initial)
            doc.flags.bizhub_office_sync = True
            doc.insert(ignore_permissions=True)
            if doctype == "Attendance":
                doc.submit()
                link_attendance_checkins(doc)
            if attendance:
                doc.attendance = attendance
                doc.save(ignore_permissions=True)
        else:
            doc.update(values)
            doc.flags.bizhub_office_sync = True
            doc.save(ignore_permissions=True)
    attached = [] if preview else _attach(doctype, doc.name, refs, files)
    if not preview:
        current = frappe.get_doc(doctype, doc.name)
        if (changed and not all(
            same_office_value(current.get(key), value, meta.get_field(key)) for key, value in values.items()
        )) or not all(_has_attachment(doctype, doc.name, files[ref]) for ref in refs):
            frappe.throw("办公单据回读和执行要求不一致")
    return doc.name, attached, changed



def link_attendance_checkins(doc):
    """新考勤单的上下班打卡挂到这张单上（和 office_target 认打卡挂哪张单同一条：同人、同时刻）。

    原生作废考勤单时会把这天的打卡和旧单脱钩；而同一批里打卡动作是开办前就判过“已是目标样子”的，
    不会再跑。所以重建考勤单时在这里就地挂回，免得下一轮导入再去补挂、显得已有打卡被改过。"""
    import frappe

    for field, log_type in (("in_time", "IN"), ("out_time", "OUT")):
        if not doc.get(field):
            continue
        for checkin in frappe.get_all("Employee Checkin", fields=["name", "attendance"], filters={
            "employee": doc.employee, "time": doc.get(field), "log_type": log_type,
        }):
            if checkin.attendance != doc.name:
                frappe.db.set_value("Employee Checkin", checkin.name, "attendance", doc.name)


def same_office_value(current, expected, field):
    from frappe.utils import flt, get_datetime, sanitize_html

    if not field:
        return False
    if field.fieldtype == "Datetime" and current and expected:
        return get_datetime(current) == get_datetime(expected)
    if field.fieldtype in ("Float", "Currency", "Int", "Check"):
        precision = int(field.precision) if field.precision else None
        return flt(current, precision) == flt(expected, precision)
    if field.fieldtype == "Text Editor" and expected:
        expected = sanitize_html(expected, always_sanitize=True)
    return str(current or "") == str(expected or "")
