"""员工手动录入接口 ``/api/entry/*``（事项 #220）。只做转一手：认人、判权、交负责方、回读；规则写在 service 和负责方里。

挂载在 ``management:entry``：只认带“录入”权限的人（录单账号；开了录入时的所有者）。录单账号除这里和本人资料外
一律 403（``backend/routers/auth.py`` 的 ``entry_request_allowed``）。所有读写都用本人账本会话，ERPNext 按本人角色判。
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.config import settings
from backend.routers.auth import require_auth, verified_session_client

from . import expense, prefill, service

router = APIRouter(prefix="/api/entry", tags=["entry"])
logger = logging.getLogger(__name__)
_SESSION_ROLES = frozenset({"admin", "entry"})


@asynccontextmanager
async def _session(claims, *, read_only: bool = False):
    from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable, LedgerStockShortage

    if not settings.manual_entry_enabled:
        raise HTTPException(404, "本站没有开员工录入")
    if claims.get("credential_kind") != "session":
        raise HTTPException(403, "请本人登录操作")
    try:
        erp = await verified_session_client(claims, read_only=read_only, allow_roles=_SESSION_ROLES)
        try:
            yield erp
        finally:
            await erp.close()
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, LedgerStockShortage) as exc:
        raise HTTPException(409, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(403 if exc.status_code in (401, 403) else 409, str(exc)) from exc
    except (LedgerUnavailable, TimeoutError) as exc:
        raise HTTPException(503, "账本暂时连不上，结果待核，请稍后在列表里核对") from exc


async def _supervisors(erp, claims) -> list[dict]:
    """交主管可选的人（本人登录搜，见 service.supervisors）。读不到回空，“交主管”退化成只存草稿，主管在“待入账”里照样看得到。"""
    try:
        return await service.supervisors(erp, claims["erpnext_user"])
    except Exception:
        logger.warning("entry supervisors lookup failed", exc_info=True)
        return []


def _proof(claims, *parts: Any) -> str:
    return service._digest([claims["jti"], *parts], length=32)


class ItemDetailsIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    doctype: str = Field(max_length=40)
    item_code: str = Field(min_length=1, max_length=140)
    party: str = Field(default="", max_length=140)
    qty: float = Field(default=1, gt=0)
    uom: str = Field(default="", max_length=140)
    warehouse: str = Field(default="", max_length=140)
    transaction_date: str = Field(default="", max_length=10)
    price_list: str = Field(default="", max_length=140)
    currency: str = Field(default="", max_length=10)


class OrderDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    doctype: str = Field(max_length=40)
    doc: dict[str, Any]
    request_id: str = Field(default="", max_length=40)
    name: str = Field(default="", max_length=140)
    expected_modified: str = Field(default="", max_length=40)


class DocRefIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    doctype: str = Field(max_length=40)
    name: str = Field(min_length=1, max_length=140)


class AssignIn(DocRefIn):
    assign_to: str = Field(min_length=1, max_length=140)


class OrderApplyIn(DocRefIn):
    expected_preview_hash: str = Field(min_length=1, max_length=64)
    acknowledge_warnings: bool = False


class MovementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    movement: dict[str, Any]
    expected_preview_hash: str = Field(default="", max_length=64)


class FulfillmentRefIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    record_type: str = Field(max_length=40)
    name: str = Field(min_length=1, max_length=140)
    expected_preview_hash: str = Field(default="", max_length=64)


def _action(record_type: str):
    if record_type not in service.FULFILLMENT_TARGET:
        raise HTTPException(404, "录入只办从订单发货和到货入库")
    from backend.modules.procurement.public import native_actions as receiving
    from backend.modules.sales.public import native_actions as fulfillment

    actions = {action.record_type: action for action in (*fulfillment(), *receiving())}
    return actions[record_type]


def _movement(raw: dict[str, Any]):
    from backend.modules.trade_core.public import Movement

    if raw.get("media_indices"):
        raise HTTPException(422, "录入页的原件另行上传挂单")
    try:
        return Movement.model_validate({**raw, "media_indices": []})
    except ValueError as exc:
        raise HTTPException(422, "请核对原单、凭证号和本次数量") from exc


# —— 本人、场景 ——

@router.get("/boot")
async def entry_boot(claims=Depends(require_auth)):
    """录入页启动：本人、公司、每个场景能不能建和入账、能入账的人（交主管用）。"""
    async with _session(claims, read_only=True) as erp:
        scenes = await service.scene_grants(erp)
        names = await _supervisors(erp, claims)
        expense_open = not await expense.hrms_installed(erp)
    # 预填：零模型的票据、表格总能用；拍照、语音、贴文字的模型识别看 model（不能用就页面不出入口，方案 3.4）。
    # 语音看本站开没开、配没配识别钥匙（不通时页面灰掉“按住说”、切打字）。
    return {"user": claims["erpnext_user"], "account_name": claims.get("account_name"), "role": claims.get("role"),
            "company": settings.erpnext_company, "scenes": scenes, "supervisors": names,
            "strip_taxes": bool(settings.manual_entry_strip_taxes), "request_id": service.new_request_id(),
            "prefill": {"model": not prefill.model_unavailable(), "rate_limit": prefill.RATE_LIMIT},
            "voice": bool(settings.director_voice_enabled and str(settings.volcengine_asr_api_key or "").strip()),
            "expense": expense_open}


@router.post("/item-details")
async def entry_item_details(payload: ItemDetailsIn, claims=Depends(require_auth)):
    """选货品带价、单位、仓库、可卖余量（官方取价，去掉进价和估价）。"""
    async with _session(claims) as erp:
        return await service.item_details(erp, company=settings.erpnext_company, **payload.model_dump())


# —— 快速预填（拍照、语音文字、贴文字、数电票、表格；不写账本） ——

_PREFILL_SCENES = {"sales_order": "Sales Order", "purchase_order": "Purchase Order", "expense": "expense"}


@router.post("/prefill")
async def entry_prefill(request: Request, claims=Depends(require_auth)):
    """表单字段：scene（sales_order / purchase_order / expense）、text（可选）、file（可选，一份）。"""
    form = await request.form()
    doctype = _PREFILL_SCENES.get(str(form.get("scene") or ""))
    if not doctype:
        raise HTTPException(422, "这类单据不做预填")
    upload = form.get("file")
    content, file_name, media_type = None, "", ""
    if upload is not None and hasattr(upload, "read"):
        content = await upload.read(prefill.MAX_FILE_BYTES + 1)
        file_name, media_type = str(upload.filename or ""), str(upload.content_type or "").split(";")[0].strip().lower()
    try:
        prefill.rate_check(str(claims["erpnext_user"]))
    except prefill.PrefillRefused as exc:
        raise HTTPException(429, str(exc)) from exc
    async with _session(claims, read_only=True) as erp:
        try:
            return await prefill.prefill(erp, company=settings.erpnext_company, doctype=doctype,
                                         text=str(form.get("text") or ""), file_name=file_name, content=content,
                                         media_type=media_type)
        except prefill.PrefillRefused as exc:
            raise HTTPException(422, str(exc)) from exc


# —— 员工报销（只生成待审批待办，不记账） ——

class ExpenseIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: str = Field(min_length=1, max_length=40)
    amount: str = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=1, max_length=200)
    approver: str = Field(min_length=1, max_length=140)
    posting_date: str = Field(default="", max_length=10)
    payee: str = Field(default="", max_length=140)


@router.post("/expense")
async def entry_expense(payload: ExpenseIn, claims=Depends(require_auth)):
    async with _session(claims) as erp:
        allowed = [row["user"] for row in await _supervisors(erp, claims)]
        return await expense.submit(erp, company=settings.erpnext_company, user=claims["erpnext_user"],
                                    account_name=str(claims.get("account_name") or ""), allowed=allowed,
                                    **payload.model_dump())


# —— 订单（接客户订单、采购下单） ——

@router.post("/order/draft")
async def entry_order_draft(payload: OrderDraftIn, claims=Depends(require_auth)):
    async with _session(claims) as erp:
        return await service.save_order_draft(erp, company=settings.erpnext_company, doctype=payload.doctype,
                                              doc=payload.doc, request_id=payload.request_id, name=payload.name,
                                              expected_modified=payload.expected_modified)


@router.post("/assign")
async def entry_assign(payload: AssignIn, claims=Depends(require_auth)):
    """存好交主管：官方派单（ToDo），只当通知；“待入账”列表按草稿状态取。"""
    async with _session(claims) as erp:
        allowed = [row["user"] for row in await _supervisors(erp, claims)]
        return await service.assign_draft(erp, doctype=payload.doctype, name=payload.name,
                                          assign_to=payload.assign_to, allowed=allowed)


@router.post("/discard")
async def entry_discard(payload: DocRefIn, claims=Depends(require_auth)):
    async with _session(claims) as erp:
        return await service.discard_draft(erp, doctype=payload.doctype, name=payload.name,
                                           actor=claims["erpnext_user"])


@router.post("/order/preview")
async def entry_order_preview(payload: DocRefIn, claims=Depends(require_auth)):
    async with _session(claims, read_only=True) as erp:
        preview = await service.order_preview(erp, company=settings.erpnext_company, doctype=payload.doctype,
                                              name=payload.name)
    return {**preview, "preview_hash": _proof(claims, preview)}


@router.post("/order/apply")
async def entry_order_apply(payload: OrderApplyIn, claims=Depends(require_auth)):
    async with _session(claims) as erp:
        preview = await service.order_preview(erp, company=settings.erpnext_company, doctype=payload.doctype,
                                              name=payload.name)
        if not hmac.compare_digest(payload.expected_preview_hash, _proof(claims, preview)):
            raise HTTPException(409, detail={"message": "草稿或账上情况在预览之后有变化，请重新预览", "current": preview})
        if preview["blockers"]:
            raise HTTPException(409, detail={"message": "；".join(preview["blockers"]), "current": preview})
        if preview["warnings"] and not payload.acknowledge_warnings:
            raise HTTPException(409, detail={"message": "可能重复，请确认后再入账", "current": preview})
        return await service.order_apply(erp, preview=preview, user=claims["erpnext_user"])


# —— 发货出库、到货入库（仓内现成负责方） ——

@router.post("/fulfillment/preview")
async def entry_fulfillment_preview(payload: MovementIn, claims=Depends(require_auth)):
    request = _movement(payload.movement)
    action = _action(request.record_type)
    async with _session(claims) as erp:
        preview, _mapped = await action.preview(erp, request, settings.erpnext_company, drafts=True)
    return {**preview, "movement": request.canonical(), "preview_hash": _proof(claims, request.canonical(), preview)}


@router.post("/fulfillment/draft")
async def entry_fulfillment_draft(payload: MovementIn, claims=Depends(require_auth)):
    request = _movement(payload.movement)
    action = _action(request.record_type)
    async with _session(claims) as erp:
        preview, mapped = await action.preview(erp, request, settings.erpnext_company, drafts=True)
        if not hmac.compare_digest(payload.expected_preview_hash or "", _proof(claims, request.canonical(), preview)):
            raise HTTPException(409, detail={"message": "原单余量或凭证有变化，请重新核对", "current": preview})
        if preview["status"] == "recorded":
            return {"status": "recorded", "doctype": action.target, "name": preview["document"]}
        draft = await action.save_draft(erp, mapped, preview)
    return {"status": "draft", **service.draft_summary(draft)}


@router.post("/fulfillment/review")
async def entry_fulfillment_review(payload: FulfillmentRefIn, claims=Depends(require_auth)):
    """主管核对员工存的发货、收货草稿：重新映射、逐行比对，只读。"""
    action = _action(payload.record_type)
    async with _session(claims, read_only=True) as erp:
        draft = await erp.get(action.target, payload.name, live=True)
        if int(draft.get("docstatus") or 0) != 0:
            raise HTTPException(409, "这张单已入账或作废")
        request = _movement(service.movement_from_draft(action, draft))
        preview, mapped = await action.preview(erp, request, settings.erpnext_company, drafts=True)
        problems = action.draft_differences(draft, mapped) if mapped is not None else []
        if preview.get("draft") and preview["draft"] != payload.name:
            problems.append("凭证号对应的是另一张草稿")
    result = {**preview, "name": payload.name, "draft_modified": draft.get("modified"), "problems": problems,
              "movement": request.canonical()}
    return {**result, "preview_hash": _proof(claims, result)}


@router.post("/fulfillment/apply")
async def entry_fulfillment_apply(payload: FulfillmentRefIn, claims=Depends(require_auth)):
    action = _action(payload.record_type)
    async with _session(claims) as erp:
        draft = await erp.get(action.target, payload.name, live=True)
        if int(draft.get("docstatus") or 0) != 0:
            raise HTTPException(409, "这张单已入账或作废")
        request = _movement(service.movement_from_draft(action, draft))
        preview, mapped = await action.preview(erp, request, settings.erpnext_company, drafts=True)
        problems = action.draft_differences(draft, mapped) if mapped is not None else []
        if preview.get("draft") and preview["draft"] != payload.name:
            problems.append("凭证号对应的是另一张草稿")
        current = {**preview, "name": payload.name, "draft_modified": draft.get("modified"), "problems": problems,
                   "movement": request.canonical()}
        if not hmac.compare_digest(payload.expected_preview_hash or "", _proof(claims, current)):
            raise HTTPException(409, detail={"message": "草稿或原单在预览之后有变化，请重新预览", "current": current})
        if problems:
            raise HTTPException(409, detail={"message": "；".join(problems[:5]), "current": current})
        grant = await erp.read_method_get("frappe.client.has_permission", doctype=action.target, docname=payload.name,
                                          perm_type="submit")
        if not (isinstance(grant, dict) and grant.get("has_permission")):
            raise HTTPException(403, "这个账号没有这类单据的入账权限")
        name, _ = await action.submit_draft(erp, request, settings.erpnext_company, draft_name=payload.name,
                                            expected_modified=str(draft.get("modified")))
        try:
            await erp.call("frappe.desk.form.assign_to.close", doctype=action.target, name=payload.name,
                           assign_to=claims["erpnext_user"])
        except Exception:
            pass
    return {"status": "recorded", "doctype": action.target, "name": name}


# —— 开通录单角色（开箱流程一步，系统管理员本人） ——

@router.post("/roles/preview")
async def entry_roles_preview(claims=Depends(require_auth)):
    if claims.get("role") != "admin":
        raise HTTPException(403, "只有管理员能开通录单角色")
    from backend.modules.platform.operations.public import opening_setup

    async with _session(claims, read_only=True) as erp:
        preview = await opening_setup.entry_roles_preview(erp)
    return {**preview, "preview_hash": _proof(claims, preview)}


class RolesApplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_preview_hash: str = Field(min_length=1, max_length=64)


@router.post("/roles/apply")
async def entry_roles_apply(payload: RolesApplyIn, claims=Depends(require_auth)):
    if claims.get("role") != "admin":
        raise HTTPException(403, "只有管理员能开通录单角色")
    from backend.modules.platform.operations.public import opening_setup

    async with _session(claims) as erp:
        preview = await opening_setup.entry_roles_preview(erp)
        if not hmac.compare_digest(payload.expected_preview_hash, _proof(claims, preview)):
            raise HTTPException(409, detail={"message": "权限在预览之后有变化，请重新预览", "current": preview})
        try:
            return await opening_setup.entry_roles_apply(erp, preview)
        except opening_setup.OpeningRefused as exc:
            raise HTTPException(409, str(exc)) from exc


# —— 手机扫码办事（第四期 4.1）：查状态、移库、报工、质检。全挂在本人登录会话和录入开关后面。 ——

async def _scan_direct(claims) -> bool:
    from backend.modules.platform.operations.public import read_session_profile_pack

    return service.scan_direct_submit(await read_session_profile_pack(claims))


async def _scan_supervisors(erp, claims) -> list[dict]:
    """扫码草稿可指派的人：仓管或主管，去掉所有者账号（所有者 12-18：扫码草稿不推老板）。"""
    owner = str(settings.erpnext_reminder_user or "").strip()
    return [row for row in await _supervisors(erp, claims) if row["user"] not in {owner, "Administrator"}]


async def _scan_assign(erp, claims, result: dict, assign_to: str) -> dict:
    if not assign_to or result.get("status") not in ("draft", "logged") or result.get("docstatus") != 0:
        return result
    allowed = [row["user"] for row in await _scan_supervisors(erp, claims)]
    await service.assign_draft(erp, doctype=result["doctype"], name=result["name"], assign_to=assign_to, allowed=allowed)
    return {**result, "assigned_to": assign_to}


class ScanCodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(min_length=1, max_length=200)


class ScanWriteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(default="", max_length=40)
    expected_preview_hash: str = Field(default="", max_length=64)
    submit: bool = False
    assign_to: str = Field(default="", max_length=140)


class TransferIn(ScanWriteIn):
    item_code: str = Field(min_length=1, max_length=140)
    batch_no: str = Field(default="", max_length=140)
    source: str = Field(min_length=1, max_length=140)
    target: str = Field(min_length=1, max_length=140)
    qty: str = Field(min_length=1, max_length=20)


class JobCardIn(ScanWriteIn):
    job_card: str = Field(min_length=1, max_length=140)
    employee: str = Field(min_length=1, max_length=140)
    from_time: str = Field(min_length=1, max_length=32)
    to_time: str = Field(min_length=1, max_length=32)
    completed_qty: str = Field(default="0", max_length=20)
    loss_qty: str = Field(default="0", max_length=20)
    finish: bool = False


class QualityIn(ScanWriteIn):
    reference_type: str = Field(min_length=1, max_length=40)
    reference_name: str = Field(min_length=1, max_length=140)
    item_code: str = Field(min_length=1, max_length=140)
    batch_no: str = Field(default="", max_length=140)
    sample_size: str = Field(default="1", max_length=20)
    status: str = Field(default="Accepted", max_length=20)
    readings: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    remarks: str = Field(default="", max_length=500)


_SCAN_WRITE_FIELDS = {"request_id", "expected_preview_hash", "submit", "assign_to"}


def _scan_args(payload: ScanWriteIn) -> dict:
    return payload.model_dump(exclude=_SCAN_WRITE_FIELDS)


def _check_preview(claims, payload: ScanWriteIn, preview: dict, proof_view: dict) -> None:
    if not hmac.compare_digest(payload.expected_preview_hash or "", _proof(claims, proof_view)):
        raise HTTPException(409, detail={"message": "账上情况在核对之后有变化，请重新核对", "current": preview})
    if preview["blockers"]:
        raise HTTPException(409, detail={"message": "；".join(preview["blockers"]), "current": preview})


@router.get("/scan/boot")
async def scan_boot(claims=Depends(require_auth)):
    """扫码页启动：本人、三件事各能不能建和提交、企业开没开直提、本人的员工档案、可指派的人。"""
    async with _session(claims, read_only=True) as erp:
        scenes = await service.scene_grants(erp, service.SCAN_SCENES)
        employee = await service.my_employee(erp, claims["erpnext_user"])
        names = await _scan_supervisors(erp, claims)
    return {"user": claims["erpnext_user"], "company": settings.erpnext_company, "scenes": scenes,
            "direct_submit": await _scan_direct(claims), "employee": employee, "supervisors": names,
            "request_id": service.new_request_id()}


@router.post("/scan/lookup")
async def scan_lookup(payload: ScanCodeIn, claims=Depends(require_auth)):
    """查状态（只读）：认码，货品或批次再列各仓现有量。"""
    async with _session(claims, read_only=True) as erp:
        return await service.scan_lookup(erp, company=settings.erpnext_company, code=payload.code)


@router.post("/scan/transfer/preview")
async def scan_transfer_preview(payload: TransferIn, claims=Depends(require_auth)):
    async with _session(claims, read_only=True) as erp:
        preview = await service.transfer_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
    return {**preview, "preview_hash": _proof(claims, preview)}


@router.post("/scan/transfer/apply")
async def scan_transfer_apply(payload: TransferIn, claims=Depends(require_auth)):
    direct = payload.submit and await _scan_direct(claims)
    async with _session(claims) as erp:
        # 断线重发：这个请求号已经建过单就认回同一张，不再比预览（提交后余量本来就变了）；还是草稿且这次要直提就接着交。
        existing = await service.existing_scan(erp, "Stock Entry", payload.request_id)
        preview = await service.transfer_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
        if not existing:
            _check_preview(claims, payload, preview, preview)
        result = await service.transfer_apply(erp, company=settings.erpnext_company, preview=preview, request_id=payload.request_id,
                                              user=claims["erpnext_user"], submit=direct)
        return await _scan_assign(erp, claims, result, payload.assign_to)


def _job_proof(preview: dict) -> dict:
    return {key: value for key, value in preview.items() if key != "already"}


@router.post("/scan/job-card/preview")
async def scan_job_card_preview(payload: JobCardIn, claims=Depends(require_auth)):
    async with _session(claims, read_only=True) as erp:
        preview = await service.job_card_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
    return {**preview, "preview_hash": _proof(claims, _job_proof(preview))}


@router.post("/scan/job-card/apply")
async def scan_job_card_apply(payload: JobCardIn, claims=Depends(require_auth)):
    direct = payload.submit and await _scan_direct(claims)
    async with _session(claims) as erp:
        preview = await service.job_card_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
        if not preview["already"]:  # 断线重发：同员工同起止时间同完成数已记上，就认回这一条
            _check_preview(claims, payload, preview, _job_proof(preview))
        result = await service.job_card_apply(erp, preview=preview, user=claims["erpnext_user"], submit=direct)
        return await _scan_assign(erp, claims, result, payload.assign_to)


@router.post("/scan/quality/preview")
async def scan_quality_preview(payload: QualityIn, claims=Depends(require_auth)):
    async with _session(claims, read_only=True) as erp:
        preview = await service.quality_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
    return {**preview, "preview_hash": _proof(claims, preview)}


@router.post("/scan/quality/apply")
async def scan_quality_apply(payload: QualityIn, claims=Depends(require_auth)):
    direct = payload.submit and await _scan_direct(claims)
    async with _session(claims) as erp:
        existing = await service.existing_scan(erp, "Quality Inspection", payload.request_id)
        preview = await service.quality_preview(erp, company=settings.erpnext_company, **_scan_args(payload))
        if not existing:
            _check_preview(claims, payload, preview, preview)
        result = await service.quality_apply(erp, company=settings.erpnext_company, preview=preview, request_id=payload.request_id,
                                             user=claims["erpnext_user"], submit=direct)
        return await _scan_assign(erp, claims, result, payload.assign_to)
