"""慢报表用 ERPNext 自带的“预先生成报表”（Prepared Report）：后台算好存着，页面只读结果。

自带的已经有：报表上的 prepared_report 开关、后台 long 队列算、结果按“谁看＋筛选原文”存成附件、
run 读最近一次结果、make_prepared_report 排队、get_reports_in_queued_state 查排队。
这里只补自带没有的四点：
1. 定时重算：自带只在有人点“重新生成”时才算，结果不会过期（get_last_processed_prepared_report 不看时间）。
   这里每 5 分钟给最近在用的人，把他近两小时看过、已经旧了的那几种查法重算一遍。
2. 只留最新一份：自带每算一次留一份（日志清理默认 14 天才删），这里算完就删同一查法的旧结果（每次最多几份，见 CLEANUP_PER_RUN）。
3. 后台算完不往右上角铃铛里发“报表已生成”（页面自己读结果）；算错了照样记错误日志。
4. 结果只给算它的那个人：行是按那个人的权限筛过的，自带的权限只看报表权限，凭单号能读到别人的结果。
"""

import frappe

FRESH_MINUTES = 5
RECENT_HOURS = 2
ACTIVE_MINUTES = 15
# 一轮最多重算几种查法，防止筛选点得多时把后台队列堆满。
MAX_PER_RUN = 20
# 算完一份最多顺手删几份同一查法的旧结果。自带的删单子每删一份（连它的附件）就往默认队列排一个清关联任务，
# 11-29 第一次清理碰上攒了几百份旧结果，一次排了上千个，顶满自带 500 个排队上限，别的后台任务排不进去。
# 每次只删最旧的几份，剩下的留给下一次算完再删，几轮就清完；平时同一查法只多出一份，不受影响。
CLEANUP_PER_RUN = 5


def report_names():
    return frappe.get_hooks("bizhub_prepared_reports")


def __getattr__(name):
    # Preserve the import used by the already-recorded inline entry in patches.txt.
    if name == "REPORTS":
        return report_names()
    raise AttributeError(name)


def refresh_recent():
    """给最近在用的人重算他近两小时看过、已经旧了的查法。"""
    job = getattr(frappe, "job", None)
    if job and job.get("frequency") == "Cron":
        # 定时任务吞掉异常；换到后台队列跑，出错能进 RQ 和错误日志。
        frappe.enqueue(refresh_recent, job_id="bizhub_refresh_prepared_reports", deduplicate=True)
        return

    from frappe.core.doctype.prepared_report.prepared_report import make_prepared_report
    from frappe.utils import add_to_date

    registered_reports = report_names()
    if not registered_reports:
        return

    reports = frappe.get_all("Report", filters={"name": ["in", registered_reports], "prepared_report": 1, "disabled": 0},
                             pluck="name")
    users = frappe.get_all("User", filters={
        "enabled": 1, "user_type": "System User", "last_active": [">=", add_to_date(minutes=-ACTIVE_MINUTES)],
    }, pluck="name")
    if not reports or not users:
        return
    seen, todo = set(), []
    for row in frappe.get_all(
        "Prepared Report", fields=["report_name", "filters", "owner", "status", "creation"],
        filters={"report_name": ["in", reports], "owner": ["in", users],
                 "creation": [">=", add_to_date(hours=-RECENT_HOURS)]},
        order_by="creation desc",
    ):
        key = (row.report_name, row.filters, row.owner)
        if key in seen:
            continue
        seen.add(key)
        # 最新一份还新鲜，或者已经在排队／在算（30 分钟内，丢了的任务不挡后面），就不重算。
        fresh = row.creation >= add_to_date(minutes=-FRESH_MINUTES, as_datetime=True)
        pending = row.status in ("Queued", "Started") and row.creation >= add_to_date(minutes=-30, as_datetime=True)
        if not fresh and not pending:
            todo.append(key)
    original_user = frappe.session.user
    try:
        for report_name, filters, user in todo[:MAX_PER_RUN]:
            # 结果按排队的人的权限算（自带：结果归排队的人，后台以他的身份跑）。
            frappe.set_user(user)
            try:
                make_prepared_report(report_name, filters)
            except frappe.PermissionError:
                continue
    finally:
        frappe.set_user(original_user)


class PreparedReportMixin:
    def after_insert(self):
        if self.report_name not in report_names():
            return super().after_insert()

        from frappe.core.doctype.prepared_report.prepared_report import REPORT_TIMEOUT
        from frappe.utils.background_jobs import enqueue

        # 和自带 PreparedReport.after_insert 同一个队列、同一个提交边界，只换成下面这个包了一层的算法。
        timeout = frappe.get_value("Report", self.report_name, "timeout")
        enqueue(
            generate,
            queue="long",
            prepared_report=self.name,
            timeout=timeout or REPORT_TIMEOUT,
            enqueue_after_commit=True,
            at_front_when_starved=True,
        )


def generate(prepared_report):
    from frappe.core.doctype.prepared_report.prepared_report import generate_report

    frappe.flags.bizhub_prepared_report = prepared_report
    try:
        generate_report(prepared_report)
    finally:
        frappe.flags.bizhub_prepared_report = None

    doc = frappe.db.get_value("Prepared Report", prepared_report,
                              ["status", "error_message", "report_name", "filters", "owner", "creation"], as_dict=True)
    if doc.status == "Error":
        # 自带只把错误记在这份结果上；再记一条错误日志，运维看得到。
        frappe.log_error(title=f"{doc.report_name} 预先生成失败", message=doc.error_message,
                         reference_doctype="Prepared Report", reference_name=prepared_report)
        return
    if doc.status != "Completed":
        return
    # 原生生成已保存结果和附件。先一起提交，再清同一查法中严格早于本份的结果。
    frappe.db.commit()
    try:
        for name in frappe.get_all("Prepared Report", pluck="name", filters={
            "report_name": doc.report_name, "filters": doc.filters, "owner": doc.owner,
            "status": ["in", ["Completed", "Error"]], "creation": ["<", doc.creation],
        }, order_by="creation asc", limit=CLEANUP_PER_RUN):
            frappe.delete_doc("Prepared Report", name, ignore_permissions=True, delete_permanently=True)
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        frappe.log_error(title=f"{doc.report_name} 清理旧结果失败",
                         reference_doctype="Prepared Report", reference_name=prepared_report)


class PreparedReportNotificationMixin:
    def insert(self, *args, **kwargs):
        prepared = frappe.flags.bizhub_prepared_report
        if (
            prepared and self.type == "Alert" and self.document_type == "Report"
            and self.document_name in report_names() and f"prepared_report_name={prepared}" in (self.link or "")
        ):
            return self
        return super().insert(*args, **kwargs)


def has_permission(doc, user=None, ptype=None):
    if doc.report_name not in report_names():
        return True
    user = user or frappe.session.user
    return user == "Administrator" or (doc.owner == user and ptype != "share")


def list_conditions(user=None):
    user = user or frappe.session.user
    reports = report_names()
    if user == "Administrator" or not reports:
        return None
    names = ", ".join(frappe.db.escape(name) for name in reports)
    return (
        f"(`tabPrepared Report`.report_name not in ({names})"
        f" OR `tabPrepared Report`.owner = {frappe.db.escape(user)})"
    )
