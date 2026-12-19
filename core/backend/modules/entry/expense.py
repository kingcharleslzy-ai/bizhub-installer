"""员工交报销（事项 #225，方案 FINAL-PLAN 2.1“日常费用、报销”）：只开一条待审批的 ERPNext 自带待办，不记任何凭证。

为什么这样做：
- 报销的负责方是 ``finance_evidence.expense_claims``（交 → 批 → 付三段）。它“交”这一段本来就只开待办、不动现金和账；
  批准、付款两段要建日记账，必须由有权的人走现有报销流程（``/api/message-platform/expense``）办。员工在录入页只做“交”
  （所有者拍板四：员工报销只生成待办，不直接记账）。
- 这里不调负责方：财务凭证模块按规划暂不进通用版（``generate_cp1c_generic_kernel.py``：结算模块和依赖它的财务凭证
  “等自己的发布”），通用的录入模块不能依赖它；它的预览还要读职工档案和已装应用，录单角色没有这两样读权。
  所以录入页只做负责方“交”那段同样的事：开一条待审批待办，待办编号放在报销同一类（``expense-claim:``）下，
  值班和待办分类按报销认；审批人记账时照待办里的报销编号走现有报销流程，办完关掉这条待办。
- 待办用本人会话建（ERPNext 自带 ToDo 的权限是“所有人能建”，自己建的自己看得到），指给本人可选的审批人
  （和“交主管”同一份名单）；同一个请求号重发认回同一条，不会建两条。原件照片由页面经官方上传挂在这条待办上（私有附件）。
- 已装人事模块（HRMS）的站，报销走官方报销单（Expense Claim），这里拒办，免得两条路都付（负责方同一口径）。
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from .service import EntryRefused, _decimal

_CENT = Decimal("0.01")


async def hrms_installed(erp) -> bool:
    """站里有没有官方报销单（Expense Claim）。读单据定义不要求读权限；读不到就当没有。"""
    try:
        await erp.doctype_meta("Expense Claim")
    except Exception:
        return False
    return True


async def _employee(erp, user: str) -> str:
    """本人对应的职工档案；录单角色多半读不到职工表，读不到就留空，由审批人记账时选（不凭登录名编造）。"""
    try:
        rows = await erp.read_method_get("frappe.client.get_list", doctype="Employee", fields=json.dumps(["name"]),
                                         filters=json.dumps([["user_id", "=", user], ["status", "=", "Active"]]),
                                         limit_page_length=2)
    except Exception:
        return ""
    return str(rows[0]["name"]) if isinstance(rows, list) and len(rows) == 1 else ""


async def _todo(erp, key: str) -> dict | None:
    rows = await erp.read_method_get("frappe.client.get_list", doctype="ToDo",
                                     fields=json.dumps(["name", "status", "allocated_to"]),
                                     filters=json.dumps([["bizhub_todo_key", "=", key]]), limit_page_length=2)
    return rows[0] if isinstance(rows, list) and rows else None


async def submit(erp, *, company: str, user: str, account_name: str, request_id: str, amount: Any, reason: str,
                 approver: str, allowed: list[str], posting_date: str = "", payee: str = "") -> dict:
    try:
        request = str(uuid.UUID(str(request_id)))
    except ValueError as exc:
        raise EntryRefused("请求号不对，请刷新页面重试") from exc
    money = _decimal(amount, "金额").quantize(_CENT)
    if money <= 0:
        raise EntryRefused("报销金额要大于 0")
    reason = " ".join(str(reason or "").split())[:140]
    if not reason:
        raise EntryRefused("写一句报销事由")
    if approver not in allowed:
        raise EntryRefused("请选审批人")
    day = str(posting_date or "").strip() or date.today().isoformat()
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError as exc:
        raise EntryRefused("日期不对") from exc
    if await hrms_installed(erp):
        raise EntryRefused("本站装了人事模块，报销请在 ERPNext 报销单里交")
    claim_ref = f"entry:{request}"
    todo_key = f"expense-claim:{claim_ref}"
    existing = await _todo(erp, todo_key)
    if existing:
        return {"status": "already_submitted", "todo": existing["name"], "claim_ref": claim_ref,
                "approver": existing.get("allocated_to")}
    employee = await _employee(erp, user)
    who = account_name or user
    description = (f"费用报销待审批：{money} 元（{day}），{who}：{reason}"
                   + (f"；收款方 {payee.strip()[:60]}" if payee and payee.strip() else "")
                   + f"。报销编号 {claim_ref}")
    doc = {"doctype": "ToDo", "allocated_to": approver, "description": description, "bizhub_todo_key": todo_key,
           "bizhub_source_key": f"manual_entry:expense:{request}",
           "date": day, "priority": "Medium", "status": "Open"}
    if employee:
        doc.update(reference_type="Employee", reference_name=employee)
    # 不走统一入口同步待办（12-18 第二期核过）：这里用员工本人会话，统一入口的同步只认接口写账账号。
    try:
        await erp.call("frappe.client.insert", doc=doc)
    except Exception:
        if not await _todo(erp, todo_key):
            raise
    saved = await _todo(erp, todo_key)
    if not saved:
        raise EntryRefused("报销结果待核，请刷新后再看")
    return {"status": "pending_approval", "todo": saved["name"], "claim_ref": claim_ref, "approver": approver,
            "amount": str(money), "employee": employee}
