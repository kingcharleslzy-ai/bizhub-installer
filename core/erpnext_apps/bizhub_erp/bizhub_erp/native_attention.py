"""Same-transaction ToDo guards (cancellation closure, tagging) and shared helpers."""

import re
from datetime import date, timedelta
from html import escape

import frappe
from frappe.utils import sanitize_html

from bizhub_erp.attention_keys import todo_key
from bizhub_erp.ledger_apply import _sync_todos


def attention_paused():
    return bool(frappe.flags.in_import)


def settings_for(scope):
    return (frappe.conf.get("bizhub_profile_pack") or {}).get("nativeAttention", {}).get(scope, {})


def is_opening_record(doc):
    sources = tuple(source for source in settings_for("processing").get("openingPickupSources", ()) if source)
    return doc is not None and any(
        str(doc.get(field) or "").startswith(sources) for field in ("bizhub_source_key", "bizhub_source")
    )


def day(value):
    return date.fromisoformat(str(value)[:10]) if value else None


def first_day(config):
    return min(day(rule["from"]) for rule in config["rules"].values())


def event_day(doc):
    return day(doc.get("posting_date") or doc.get("business_date") or doc.get("transaction_date")
               or doc.get("start_date"))


def close_cancelled_document_todos(doc, method=None):
    """Close numbered ToDos in the same transaction as the cancellation."""
    escaped_name = doc.name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    names = frappe.db.get_values("ToDo", {
        "status": "Open", "bizhub_todo_key": ["like", "%:%:" + escaped_name + "%"],
    }, "name", pluck=True, order_by="name", for_update=True)
    for name in names:
        todo = frappe.get_doc("ToDo", name, for_update=True)
        subject = (todo.bizhub_todo_key or "").split(":", 2)[-1]
        if todo.status == "Open" and (subject == doc.name or subject.startswith(doc.name + ":")):
            todo.status = "Closed"
            todo.description = f"{todo.description or ''}<br>关闭原因：单据已作废。"
            todo.save(ignore_permissions=True)


def finding_rows(scope, doc, config, assessed, *, subject=None, dates=None, details=None):
    """Build uniform key and sanitized description rows for ToDo sync."""
    subject = subject or doc.name
    for code, reason in assessed.items():
        rule = config.get("rules", {}).get(code)
        date_of_event = dates.get(code, event_day(doc)) if dates is not None else event_day(doc)
        if not rule or (reason and (not date_of_event or date_of_event < day(rule["from"]))):
            continue
        description = None
        if reason:
            lines = [(rule["label"], reason)]
            if details:
                lines = [*details.items(), ("异常类型", code), ("类别", rule["kind"]),
                         ("业务时间", date_of_event), ("原因", reason)]
            description = sanitize_html("<br>".join(f"{escape(label)}：{escape(str(value))}"
                                                    for label, value in lines), linkify=True)
        yield {
            "key": todo_key(scope, code, subject), "doctype": doc.doctype, "document": doc.name,
            "subject": subject, "code": code, "kind": rule["kind"], "event_date": date_of_event,
            "description": description,
        }


def sync(scope, doc, assessed, *, subject=None, dates=None, due_dates=None, details=None):
    """Synchronize numbered ToDos for one document (used by private document checks)."""
    if doc.get("docstatus") == 2 or attention_paused():
        return
    config = settings_for(scope)
    if not assessed or not config.get("roles"):
        return
    findings = list(finding_rows(scope, doc, config, assessed, subject=subject, dates=dates, details=details))
    due_dates = due_dates or {}
    event_dates = {row["key"]: due_dates.get(row["code"]) or row["event_date"] for row in findings}
    if findings:
        from frappe.utils import nowdate

        today = day(nowdate())
        days = (frappe.conf.get("bizhub_profile_pack") or {}).get("attentionDailyLookbackDays")
        default_window = (today - timedelta(days=days - 1), today) if days and days > 0 else None
        filtered = []
        for row in findings:
            rule = config["rules"][row["code"]]
            window = (day(rule["from"]), today) if rule.get("unlimitedLookback") is True else default_window
            if (not row["description"] or row["kind"] == "拦" or not window
                    or ((ev := event_dates[row["key"]]) and window[0] <= ev <= window[1])):
                filtered.append(row)
        findings = filtered
    if not findings:
        return
    items = [{"key": row["key"], "description": row["description"],
              "reference_doctype": row["doctype"], "reference_name": row["document"]}
             for row in findings if row["description"]]
    alerts = [row["key"] for row in findings if row["description"] and row["kind"] == "异常"
              and config["rules"][row["code"]].get("push")]
    new_event_dates = {row["key"]: event_dates[row["key"]].isoformat() for row in findings if row["description"]}
    _sync_todos({"scope": scope, "roles": config["roles"], "keys": [row["key"] for row in findings],
                 "items": items, "alert_keys": alerts, "priority": config.get("priority", "Medium"),
                 "reopen_closed": False, "reopen_after": new_event_dates}, execute=True)


# 编号待办的分类标签：ERPNext 自带没有“建待办时按规则自动打标签”的组件（分配规则只管派给谁，不打标签），
# 所以在待办自己的保存事件里打。分类名单是企业包里的 ``todoKinds``，由后端各模块的关注登记生成（唯一出处在后端），
# 这里只照读；没写的算“异常”，“转为关注”那栏有字一律算“关注”。分类失败必须中止本次业务写入，否则会留下无人看见的待办。
#
# 标签什么时候改（所有者 2026-12-01 定，工作台“关注 ⇄ 异常”双向秒切）：建待办时打一次；之后只有两种情况再动——
# 所有者在工作台改分类（``ledger_apply._resolve_todo``：转为关注写“关注”、转为异常写“异常”），已关闭／作废的待办被重开
# 回到规则默认（就在 ``tag_todo`` 里认，哪条路重开都一样）。巡检同步、改说明、换收件人都不碰已有的分类标签，
# 所有者手动升成的“异常”不会被刷回“关注”。
TODO_KINDS = ("异常", "关注", "待审")


def todo_kind(key, watch_reason=None):
    if watch_reason:
        return "关注"
    kinds = (frappe.conf.get("bizhub_profile_pack") or {}).get("todoKinds") or {}
    scope, _, rest = str(key or "").partition(":")
    code, _, subject = rest.partition(":")
    if not subject:
        # 和后端读待办同一个认法：只有两段的编号（如 ``growth-watch:<摘要>``、``sales-return-case:<案号>``）按常驻关注认类型。
        code = "resident_attention"
    return kinds.get(f"{scope}:{code}") or kinds.get(scope) or "异常"


class _TagLinkTitle:
    """交给自带 ``update_tags`` 的待办：标签关联表的标题栏最长 140 字，待办标题就是它的说明（常常更长，
    自带写法会报“Value too big”打不上），这里只把标题截成 140 字以内的纯文字，别的照原待办。"""

    def __init__(self, doc):
        self.doctype, self.name, self._doc = doc.doctype, doc.name, doc

    def check_permission(self, ptype):
        return self._doc.check_permission(ptype)

    def get_title(self):
        from frappe.utils import strip_html_tags

        return " ".join(strip_html_tags(self._doc.get_title() or "").split())[:140]


def validate_todo_assignment(key, user, *, for_update=True):
    # 和外层同样允许两段编号。角色预查与保存之间账号还可能被停用，落库时再锁定核实。
    if (not isinstance(key, str) or len(key) > 140 or key.strip() != key
            or not re.fullmatch(r"[\w-]+:[^:\s].*", key) or key.endswith(":")):
        frappe.throw("待办须有可追溯的范围和业务编号")
    if (not isinstance(user, str) or not user.strip() or user in ("Administrator", "Guest")
            or not frappe.db.get_value("User", user, "enabled", for_update=for_update)):
        frappe.throw("待办必须分派给已启用的经办人")


def tag_todo(doc, method=None):
    """新建、重开编号待办时核验归属和分类。个人待办和历史结案不受影响。"""
    if doc.status != "Open" or doc.flags.get("bizhub_tagging"):
        return
    key = doc.get("bizhub_todo_key")
    before = doc.get_doc_before_save()
    reopened = before is not None and before.status in ("Closed", "Cancelled")
    def business(record):
        return record and (record.get("bizhub_todo_key") or record.get("bizhub_source_key"))

    if not business(doc) and not business(before):
        return
    opening = before is None or reopened
    if opening or any(doc.get(field) != before.get(field)
                      for field in ("bizhub_todo_key", "bizhub_source_key", "allocated_to")):
        validate_todo_assignment(key, doc.get("allocated_to"))
    elif not key:
        return
    if reopened and doc.get("bizhub_watch_reason"):
        frappe.db.set_value("ToDo", doc.name, "bizhub_watch_reason", None, update_modified=False)
        doc.bizhub_watch_reason = None
    if not opening and len(todo_kind_tags(frappe.db.get_value("ToDo", doc.name, "_user_tags"))) == 1:
        return
    write_todo_kind(doc, todo_kind(key, doc.get("bizhub_watch_reason")))


def todo_kind_tags(tags):
    """``_user_tags`` 里已有的分类标签（去掉别的标签）；空的是还没打过。"""
    return [tag for tag in str(tags or "").split(",") if tag in TODO_KINDS]


def todo_kind_tag(tags):
    """待办现在的分类：和页面 ``kindOf`` 同一认法，按“异常、关注、待审”取第一个命中的；没打过返回空。"""
    return next((kind for kind in TODO_KINDS if kind in str(tags or "").split(",")), "")


def write_todo_kind(doc, want):
    """把待办的分类标签改成 ``want``（别的标签照留），同步自带的标签关联表。"""
    from frappe.desk.doctype.tag.tag import update_tags

    current = [tag for tag in (frappe.db.get_value("ToDo", doc.name, "_user_tags") or "").split(",") if tag]
    others = [tag for tag in current if tag not in TODO_KINDS]
    tags = ",".join([*others, want])
    if want not in TODO_KINDS:
        frappe.throw("待办分类须为异常、关注或待审")
    doc.flags.bizhub_tagging = True
    try:
        # 照自带 DocTags.add / update 的写法：先建标签本身，再写 _user_tags（不动修改时间），再同步标签关联表。
        if not frappe.db.exists("Tag", want):
            frappe.get_doc({"doctype": "Tag", "name": want}).insert(ignore_permissions=True)
        frappe.db.set_value("ToDo", doc.name, "_user_tags", tags, update_modified=False)
        update_tags(_TagLinkTitle(doc), tags)
        # 分类与待办同成同败。不得只回滚标签后继续提交空分类待办。
        stored = frappe.db.get_value("ToDo", doc.name, "_user_tags", for_update=True)
        links = frappe.db.get_values("Tag Link", {"document_type": "ToDo", "document_name": doc.name,
                                      "tag": ["in", TODO_KINDS]}, "tag", pluck=True, for_update=True)
        if todo_kind_tags(stored) != [want] or links != [want]:
            frappe.throw("待办分类未完整保存，请重试")
    finally:
        doc.flags.bizhub_tagging = False
