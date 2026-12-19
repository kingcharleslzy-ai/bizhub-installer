from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from datetime import date, datetime
import hmac
import json
import math
from pathlib import Path
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import UploadFile
from backend.config import settings
from backend.modules.platform.operations.public import (
    LedgerError, LedgerUnavailable, LedgerStockShortage, MAX_REQUEST_BYTES, TableRejected, opening_setup,
)
from backend.modules.platform.source_ingress.public import intake_channel_status, message_store
from backend.modules.platform.agent_runtime.public import compile_movement
from backend.modules.trade_core.public import digest_json
from backend.modules.inventory.public import native_stock_report
from backend.modules.finance_evidence.public import einvoice_intake, expense_claims, fund_statement_import, native_funds
from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import get_business_history_session
from .auth import (
    authorize_management_permissions,
    current_authenticated_actor,
    require_auth,
    verified_session_client,
)
from ..schemas.message_platform import (
    MessagePlatformSummaryOut,
    NotificationSwitchSetIn,
    NotificationSwitchesOut,
    WorkItemActionIn,
    SubmissionActionIn,
    FeeEntryIn,
    TransferReconcileIn,
    ExpenseClaimIn,
    ReceiptClaimIn,
)
from backend.modules.platform.message_operations.message_platform_service import (
    read_message_platform_summary,
)
from backend.modules.platform.message_operations.ai_patrol_push_switch import (
    SWITCH_KEYS,
    load_ai_patrol_push_state,
    set_connector_switch,
)

router = APIRouter(prefix="/api/message-platform", tags=["message-platform"])


@router.get("/summary", response_model=MessagePlatformSummaryOut)
async def get_summary():
    return await read_message_platform_summary()


_SWITCH_RESPONSE_KEYS = {
    "wechat_followup": "wechat_push_enabled",
    "runtime_alert": "runtime_alert_enabled",
    "daily_brief": "daily_brief_push_enabled",
}


def _switches_payload(state: dict) -> dict:
    return {
        **{name: bool(state[key]) for name, key in _SWITCH_RESPONSE_KEYS.items()},
        "switches": {key: bool(state[key]) for key in SWITCH_KEYS if key in state},
        "external_connectors": dict(state.get("external_connectors") or {}),
        "updated_at": state.get("updated_at"),
        "updated_by": state.get("updated_by"),
    }


@router.get("/notification-switches", response_model=NotificationSwitchesOut)
async def get_notification_switches():
    return _switches_payload(load_ai_patrol_push_state())


@router.post("/notification-switches", response_model=NotificationSwitchesOut)
async def set_notification_switch_route(payload: NotificationSwitchSetIn):
    from backend.modules.platform.operations.external_sync_service import allowed_external_connector_keys

    resolved_key = _SWITCH_RESPONSE_KEYS.get(payload.key, payload.key)
    try:
        state = set_connector_switch(
            key=resolved_key,
            enabled=payload.enabled,
            actor=current_authenticated_actor() or "management_user",
            allowed_external_keys=allowed_external_connector_keys(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="未登记的连接器开关") from exc
    return _switches_payload(state)


@router.post("/work-items/actions/preview")
async def preview_work_item_action_route(
    payload: WorkItemActionIn, db: AsyncSession = Depends(get_business_history_session),
):
    """待办处理预览（只读）：网页卡片、总监对话等所有渠道共用。"""

    from backend.modules.platform.agent_runtime.public import WorkItemActionError, preview_work_item_action

    try:
        return await preview_work_item_action(
            db, item_key=payload.item_key, action_id=payload.action_id, note=payload.note,
        )
    except WorkItemActionError as exc:
        raise HTTPException(status_code=409 if exc.code.endswith(("not_open", "mismatch")) else 400,
                            detail={"code": exc.code, "message": exc.message}) from exc


@router.post("/work-items/actions/apply")
async def apply_work_item_action_route(payload: WorkItemActionIn, db: AsyncSession = Depends(get_business_history_session)):
    """待办处理执行：带回预览指纹，写库由各类待办自己的 Owner 完成并回读。"""

    from backend.modules.platform.agent_runtime.public import WorkItemActionError, apply_work_item_action

    try:
        return await apply_work_item_action(
            db, item_key=payload.item_key, action_id=payload.action_id, note=payload.note,
            expected_preview_hash=payload.expected_preview_hash or "",
            actor=current_authenticated_actor() or "management_user", source="message_platform_web",
        )
    except WorkItemActionError as exc:
        raise HTTPException(status_code=409 if exc.code.endswith(("not_open", "mismatch")) else 400,
                            detail={"code": exc.code, "message": exc.message}) from exc
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@asynccontextmanager
async def _personal(claims, *, read_only=False, allow_api_key=False):
    if not settings.generic_runtime:
        raise HTTPException(404, "本档案未启用通用收件")
    is_api_key = allow_api_key and claims.get("credential_kind") == "api_key"
    if claims.get("credential_kind") != "session" and not is_api_key:
        raise HTTPException(403, "请本人登录操作")
    try:
        if is_api_key and (_STATUS_DIR / "access.json").exists() and not _active_lease_verified():
            raise PermissionError("请先完成异地加密备份与恢复验通解锁正式账本")
        erp = await verified_session_client(claims, read_only=read_only, allow_api_key=allow_api_key)
        try:
            if not read_only or is_api_key:
                companies = await erp.read_method_get("frappe.client.get_list", doctype="Company",
                                                       fields='["name"]', limit_page_length=2)
                if not isinstance(companies, list) or len(companies) != 1 or companies[0].get("name") != settings.erpnext_company:
                    raise PermissionError("请先核实唯一获授权的收件公司")
            yield erp
        finally:
            await erp.close()
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, LedgerStockShortage, message_store.OriginalMismatch) as exc:
        raise HTTPException(409, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(403 if exc.status_code in (401, 403) else 409, str(exc)) from exc
    except (LedgerUnavailable, message_store.MessageStoreUnavailable, TimeoutError) as exc:
        raise HTTPException(503, "未取得完整回执，请用原请求号核查") from exc


@router.post("/submissions")
async def submit_originals(request: Request, claims=Depends(require_auth)):
    async with _personal(claims):
        length = request.headers.get("content-length", "")
        if not length.isdecimal() or int(length) > MAX_REQUEST_BYTES + 65536:
            raise HTTPException(413, "请提供长度明确的原件，整批不超过 12 MB")
        async with request.form(max_files=10, max_fields=3, max_part_size=16384) as form:
            if set(form) - {"request_id", "files", "note"} or len(form.getlist("request_id")) != 1:
                raise HTTPException(422, "请提供请求号和原件")
            files = form.getlist("files")
            if not all(isinstance(file, UploadFile) for file in files):
                raise HTTPException(422, "只收文件，不接收链接")
            return await message_store.submit_originals(
                sender=claims["erpnext_user"], request_id=str(form["request_id"]), note=str(form.get("note", "")),
                files=[(file.filename or "", await file.read()) for file in files])


@router.post("/submissions/{request_id}/recall")
async def recall_submission(request_id: str, claims=Depends(require_auth)):
    async with _personal(claims):
        return await message_store.submit_originals(sender=claims["erpnext_user"], request_id=request_id,
                                                    files=[], recall=True)


async def _evidence(erp, receipt, claims):
    row = await message_store.get_message(receipt)
    if (not row or not message_store.ready_for_reader(row) or not row.source
            or row.source.get("sender") != claims["erpnext_user"]
            or row.source.get("tenant") != settings.erpnext_company or row.source.get("connection") != settings.erpnext_site):
        raise PermissionError("原件未齐、已撤回或无权使用")
    doc = await erp.get("Communication", row.name, live=True)
    if (doc.get("bizhub_source_key") != message_store.source_key(receipt)
            or doc.get("reference_doctype") != "Company" or doc.get("reference_name") != settings.erpnext_company):
        raise PermissionError("往来记录与原件不一致")
    return row


@router.get("/submissions/{receipt}")
async def submission_detail(receipt: int, claims=Depends(require_auth)):
    async with _personal(claims, read_only=True) as erp:
        row = await _evidence(erp, receipt, claims)
        return dict(receipt=receipt, communication=row.name, source=row.source, status=row.parse_status,
                    result=json.loads(row.parsed_data_json or "{}"))


# 补证待办不走统一入口（12-18 第二期核过）：这里用员工本人会话，统一入口的同步只认接口写账账号。
async def _attach_receipt(erp, row, target, name, user, originals):
    # 账已成立。补证失败只能留待办，重入仍按原业务键找到该单。
    todo_key = f"fulfillment:{target}:{name}:{row.id}"
    try:
        for entry, raw in originals:
            await message_store.attach_verified(erp, target, name, entry, raw)
    except (LedgerError, LedgerUnavailable, message_store.MessageStoreUnavailable, PermissionError, ValueError):
        try:
            pending = await erp.read_method("frappe.client.get_list", doctype="ToDo",
                filters={"bizhub_todo_key": todo_key}, fields=["name"], limit_page_length=1)
            if not pending:
                await erp.insert("ToDo", dict(allocated_to=user, reference_type=target, reference_name=name,
                    bizhub_todo_key=todo_key, description=f"已提交，请补挂收件 {row.id} 的原件"))
            return "pending_evidence"
        except (LedgerError, LedgerUnavailable):
            return "pending_evidence_and_todo"
    return "attached"


async def _movement(payload, claims, *, apply):
    async with _personal(claims) as erp:
        action, request = compile_movement(payload.movement, receipt=payload.receipt)
        authorize_management_permissions(claims, "procurement.write" if action.target == "Purchase Receipt" else "sales.write")
        for permission in ("create", "submit"):
            grant = await erp.read_method_get("frappe.client.has_permission", doctype=action.target, docname="",
                                              perm_type=permission)
            if not grant or not grant.get("has_permission"):
                raise PermissionError("没有原生制单或提交权限")
        # 同机单写，确认与撤回互斥。重查原单版本、余量、业务凭证及本人原件。
        async with message_store.ingress_lock() if apply else nullcontext():
            row = await _evidence(erp, payload.receipt, claims)
            originals = [(entry, await message_store.read_original(erp, "Communication", row.name, entry))
                         for entry in request.evidence(row.source["media"])]
            preview, mapped = await action.preview(erp, request, settings.erpnext_company)
            proof = digest_json([claims["jti"], row.name, row.source, request.canonical(), preview])
            if not apply:
                return {**preview, "receipt": row.id, "preview_hash": proof, "movement": request.canonical()}
            if not hmac.compare_digest(payload.expected_preview_hash or "", proof):
                raise HTTPException(409, detail={"message": "原单、凭证或余量有变化，请重新确认", "current": preview})
            name = preview.get("document") or await action.submit(erp, mapped, preview, request)
            attached = await _attach_receipt(erp, row, action.target, name, claims["erpnext_user"], originals)
            return dict(status="recorded", document=name, doctype=action.target, evidence=attached,
                        already_recorded=mapped is None)


@router.post("/fulfillment/preview")
async def preview_movement(payload: SubmissionActionIn, claims=Depends(require_auth)):
    return await _movement(payload, claims, apply=False)


@router.post("/fulfillment/apply")
async def confirm_movement(payload: SubmissionActionIn, claims=Depends(require_auth)):
    return await _movement(payload, claims, apply=True)


@router.get("/stock/{report}")
async def stock(report: str, from_date: date, to_date: date, warehouse: str = "", item_code: str = "",
                claims=Depends(require_auth)):
    if report not in {"balance", "ledger"}:
        raise HTTPException(404, "未登记的库存报表")
    authorize_management_permissions(claims, "inventory.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_stock_report(erp, company=settings.erpnext_company, ledger=report == "ledger",
                                         from_date=from_date, to_date=to_date, warehouse=warehouse, item_code=item_code)


def _business_today() -> date:
    from datetime import datetime
    from backend.modules.platform.operations.public import BUSINESS_TZ
    return datetime.now(BUSINESS_TZ).date()


@router.get("/figures")
async def five_figures(month: str, claims=Depends(require_auth)):
    """老板五数：各格独立状态，缺权、未开账、排队、读错都不写成 0。"""
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_funds.five_figures(erp, company=settings.erpnext_company, month=month,
                                               today=_business_today(), stock_reader=native_stock_report)


@router.get("/figures/documents")
async def document_lines(doctype: str, amount_field: str, filters: str = "[]", offset: int = 0, limit: int = 10,
                         snapshot: str = "", version: str = "", claims=Depends(require_auth)):
    """所选期间单据金额同条件分页，翻到最后一笔，合计同筛选。"""
    authorize_management_permissions(claims, "sales.read", "procurement.read")
    async with _personal(claims, read_only=True) as erp:
        try:
            return await native_funds.document_lines(erp, company=settings.erpnext_company, doctype=doctype,
                                                     amount_field=amount_field, filters=filters,
                                                     offset=offset, limit=limit, snapshot=snapshot,
                                                     version=version)
        except json.JSONDecodeError as exc:
            raise HTTPException(422, "筛选不是有效清单") from exc


@router.get("/figures/{figure}/lines")
async def figure_lines(figure: str, month: str, offset: int = 0, limit: int = 10, snapshot: str = "",
                       version: str = "", claims=Depends(require_auth)):
    if figure not in native_funds.FIGURES:
        raise HTTPException(404, "未登记的经营数字")
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_funds.figure_lines(erp, company=settings.erpnext_company, figure=figure, month=month,
                                               today=_business_today(), offset=offset, limit=limit,
                                               snapshot=snapshot, version=version)


async def _funds(claims, payload, *, apply, plan, execute):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        # 同机单写，确认前重读科目、流水和原单再比对预览。
        async with native_funds.funds_lock() if apply else nullcontext():
            preview, prepared = await plan(erp)
            proof = digest_json([claims["jti"], preview])
            if not apply:
                return {**preview, "preview_hash": proof}
            if not hmac.compare_digest(payload.expected_preview_hash or "", proof):
                raise HTTPException(409, detail={"message": "科目、流水或原单有变化，请重新确认", "current": preview})
            return await execute(erp, preview, prepared)


def _fee(payload: FeeEntryIn, claims, apply):
    async def plan(erp):
        preview = await native_funds.fee_entry_preview(
            erp, company=settings.erpnext_company, fee_account=payload.fee_account,
            bank_transaction=payload.bank_transaction, posting_date=payload.posting_date)
        return preview, None

    async def execute(erp, preview, _prepared):
        return await native_funds.fee_entry_apply(erp, preview)
    return _funds(claims, payload, apply=apply, plan=plan, execute=execute)


@router.post("/funds/fee/preview")
async def preview_fee(payload: FeeEntryIn, claims=Depends(require_auth)):
    return await _fee(payload, claims, False)


@router.post("/funds/fee/apply")
async def confirm_fee(payload: FeeEntryIn, claims=Depends(require_auth)):
    return await _fee(payload, claims, True)


def _transfer(payload: TransferReconcileIn, claims, apply):
    async def plan(erp):
        preview = await native_funds.transfer_preview(erp, company=settings.erpnext_company,
                                                      payment_entry=payload.payment_entry,
                                                      transactions=payload.bank_transactions)
        return preview, None

    async def execute(erp, preview, _prepared):
        return await native_funds.transfer_apply(erp, preview, user=claims["erpnext_user"])
    return _funds(claims, payload, apply=apply, plan=plan, execute=execute)


@router.post("/funds/transfer/preview")
async def preview_transfer(payload: TransferReconcileIn, claims=Depends(require_auth)):
    return await _transfer(payload, claims, False)


@router.post("/funds/transfer/apply")
async def confirm_transfer(payload: TransferReconcileIn, claims=Depends(require_auth)):
    return await _transfer(payload, claims, True)


# —— Wave 4 通用财税与开箱：数电票收件、资金明细导入、期初官方工具预览续办、不装人事模块的费用报销（合议 6.1、6.4）。
# 全部本人账本会话，先预览、带预览摘要确认后才写；写入同机串行（沿用资金单写锁），确认前重读再比预览。

_OPENING_KINDS = {*opening_setup.MASTER_SPECS, "stock", "sales_invoices", "purchase_invoices", "balance", "zero"}


async def _form(request: Request, *, fields: set[str], max_files: int):
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or int(length) > MAX_REQUEST_BYTES + 65536:
        raise HTTPException(413, "请提供长度明确的文件，整批不超过 12 MB")
    form = await request.form(max_files=max_files, max_fields=len(fields) + 1, max_part_size=16384)
    if set(form) - fields - {"files"}:
        raise HTTPException(422, "表单只收约定的栏位和文件")
    files = form.getlist("files")
    if not files or not all(isinstance(file, UploadFile) for file in files):
        raise HTTPException(422, "请上传文件")
    loaded = [(file.filename or "", await file.read()) for file in files]
    await form.close()
    return form, loaded


async def _confirm(claims, *, apply: bool, expected: str, plan, execute, lock: bool = True):
    """预览给摘要；确认时重算预览，对不上就请重新确认，对上了才执行。"""
    async with native_funds.funds_lock() if apply and lock else nullcontext():
        preview = await plan()
        proof = digest_json([claims["jti"], preview])
        if not apply:
            return {**preview, "preview_hash": proof}
        if not hmac.compare_digest(expected or "", proof):
            raise HTTPException(409, detail={"message": "账上或文件有变化，请重新确认", "current": preview})
        return await execute(preview)


# —— 数电票 ——

@router.post("/einvoice/preview")
async def einvoice_preview(request: Request, claims=Depends(require_auth)):
    """一批票据原件：按票归并、核账上现状、红票找原票、列候选；只读。"""
    authorize_management_permissions(claims, "sales.read", "procurement.read")
    async with _personal(claims, read_only=True) as erp:
        _, files = await _form(request, fields=set(), max_files=20)
        return await einvoice_intake.intake_preview(erp, company=settings.erpnext_company, files=files)


async def _attach(request: Request, claims, apply: bool):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        form, files = await _form(request, fields={"vat_invoice", "expected_preview_hash"}, max_files=20)
        vat_invoice = str(form.get("vat_invoice") or "")

        async def plan():
            result = await einvoice_intake.intake_preview(erp, company=settings.erpnext_company, files=files)
            # 整批都得是这张已记税票的同票原件：夹带需补件、拒收或重复的文件整批不收，免得把没确认的材料挂上去。
            if (result["needs_supplement"] or result["duplicate_files"] or len(result["tickets"]) != 1
                    or result["tickets"][0].get("vat_invoice") != vat_invoice
                    or result["tickets"][0]["status"] != "recorded"):
                raise HTTPException(409, "这批文件不全是这张已记税票的同票原件，不能补挂")
            return {"vat_invoice": vat_invoice, "files": sorted(c["sha256"] for c in result["tickets"][0]["carriers"])}

        async def execute(preview):
            import hashlib

            approved = set(preview["files"])
            chosen = [(name, data) for name, data in files if hashlib.sha256(data).hexdigest() in approved]
            return await einvoice_intake.attach_carriers_apply(erp, vat_invoice=vat_invoice, files=chosen)
        return await _confirm(claims, apply=apply, expected=str(form.get("expected_preview_hash") or ""),
                              plan=plan, execute=execute)


@router.post("/einvoice/attach/preview")
async def einvoice_attach_preview(request: Request, claims=Depends(require_auth)):
    return await _attach(request, claims, False)


@router.post("/einvoice/attach/apply")
async def einvoice_attach_apply(request: Request, claims=Depends(require_auth)):
    return await _attach(request, claims, True)


@router.get("/einvoice/match")
async def einvoice_match(direction: str, claims=Depends(require_auth)):
    """有票无账、有账未配票、已全额分配；应收应付余额另列，不互相推断。"""
    authorize_management_permissions(claims, "sales.read", "procurement.read")
    async with _personal(claims, read_only=True) as erp:
        return await einvoice_intake.tax_match_status(erp, company=settings.erpnext_company, direction=direction)


# —— 资金明细 ——

async def _statement(request: Request, claims, apply: bool):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        form, files = await _form(request, fields={"bank_account", "currency", "expected_preview_hash"}, max_files=1)
        name, content = files[0]

        async def plan():
            try:
                return await fund_statement_import.statement_preview(
                    erp, company=settings.erpnext_company, bank_account=str(form.get("bank_account") or ""),
                    currency=str(form.get("currency") or ""), file_name=name, content=content)
            except TableRejected as exc:
                raise HTTPException(422, str(exc)) from exc

        async def execute(preview):
            return await fund_statement_import.statement_apply(erp, preview, user=claims["erpnext_user"])
        return await _confirm(claims, apply=apply, expected=str(form.get("expected_preview_hash") or ""),
                              plan=plan, execute=execute)


@router.post("/funds/statement/preview")
async def statement_preview(request: Request, claims=Depends(require_auth)):
    return await _statement(request, claims, False)


@router.post("/funds/statement/apply")
async def statement_apply(request: Request, claims=Depends(require_auth)):
    return await _statement(request, claims, True)


@router.post("/funds/receipt-claim")
async def receipt_claim(payload: ReceiptClaimIn, claims=Depends(require_auth)):
    """回单声称的一笔对正式流水和付款单；``record_todo`` 为真时差额留原生待办，从不建款。"""
    authorize_management_permissions(claims, "sales.write" if payload.record_todo else "sales.read")
    async with _personal(claims, read_only=not payload.record_todo) as erp:
        return await fund_statement_import.receipt_claim_check(
            erp, company=settings.erpnext_company, bank_account=payload.bank_account, currency=payload.currency,
            reference=payload.reference, direction=payload.direction, amount=payload.amount,
            user=claims["erpnext_user"], record_todo=payload.record_todo)


# —— 开箱与期初 ——

_STATUS_DIR = Path("/run/bizhub")


def _offsite_verified() -> bool:
    """只认安装器只读挂载的独立恢复证明和有效租约，演练样本不能开通正式使用。"""
    try:
        backup = json.loads((_STATUS_DIR / "backup.json").read_bytes())
        access = json.loads((_STATUS_DIR / "access.json").read_bytes())
        if not isinstance(backup, dict) or not isinstance(access, dict):
            return False
        expires = access.get("expires")
        point = backup.get("recovery_point")
        return (backup.get("status") == "ok" and isinstance(point, str) and bool(point.strip())
                and backup.get("rehearsal") is False and backup.get("offsite_verified") is True
                and isinstance(expires, (int, float)) and math.isfinite(expires) and expires > time.time())
    except (OSError, ValueError, OverflowError):
        return False


def _active_lease_verified() -> bool:
    """核对当前宿主机正式访问租约有效（拒绝演练样本态，允许租约有效期内正常办理）。"""
    try:
        access = json.loads((_STATUS_DIR / "access.json").read_bytes())
        if not isinstance(access, dict) or access.get("synthetic") is True:
            return False
        expires = access.get("expires")
        return isinstance(expires, (int, float)) and not isinstance(expires, bool) and math.isfinite(expires) and expires > time.time()
    except (OSError, ValueError, OverflowError):
        return False


def _duty_ready() -> bool:
    # 安装器将值班身份隔离在工种容器，网页服务只挂探活摘要。沿用该容器的健康口径。
    if not settings.cloud_duty_desk_enabled:
        return bool(settings.erpnext_duty_task_user)
    from backend.modules.platform.agent_runtime.public import read_cloud_duty_status

    status = read_cloud_duty_status()
    try:
        probe = datetime.fromisoformat(status["last_probe_at"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False
    return (status.get("enabled") is True and status.get("track") == settings.duty_desk_track
            and status.get("status") in ("ok", "idle", "idle_patrol_checked")
            and status.get("auth_expired") is False and status.get("consecutive_failures") == 0
            and 0 <= time.time() - probe < 900)


async def _runtime_facts(sender: str) -> dict:
    """只有就绪渠道算已接通，进度页仅展示状态，不转发外部异常原文。"""
    ready, details = [], []
    if (settings.generic_runtime and settings.erpnext_company and settings.erpnext_site
            and message_store.verified_sender(sender) and "direct" in message_store.intake_sources()):
        try:
            await message_store.verify_ingress_user()
        except (PermissionError, LedgerError, LedgerUnavailable, TimeoutError, ValueError):
            details.append("直投身份未核实")
        else:
            ready.append("直投")
            details.append("直投已就绪")
    else:
        details.append("直投未启用")
    labels = {"ready": "已就绪", "disabled": "未配置或已停用", "connecting": "连接中", "error": "异常"}
    for row in intake_channel_status():
        if row["state"] == "ready":
            ready.append(row["label"])
        details.append(row["label"] + labels.get(row["state"], "待核实"))
    return {"model": bool(settings.agent_model), "duty": _duty_ready(), "backup": _offsite_verified(),
            "channels": ready, "channel_details": details}


@router.get("/opening/progress")
async def opening_progress(claims=Depends(require_auth)):
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True, allow_api_key=True) as erp:
        return await opening_setup.setup_progress(erp, company=settings.erpnext_company, today=_business_today(),
                                                  runtime=await _runtime_facts(claims["erpnext_user"]))


@router.get("/opening/{kind}/template")
async def opening_template(kind: str, claims=Depends(require_auth)):
    from fastapi.responses import Response

    authorize_management_permissions(claims, "dashboard.read", "sales.read", "procurement.read")
    async with _personal(claims, read_only=True, allow_api_key=True):
        try:
            filename, csv_text = opening_setup.blank_template_csv(kind)
        except opening_setup.OpeningRefused as exc:
            raise HTTPException(404, str(exc)) from exc
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


async def _opening(kind: str, request: Request, claims, apply: bool):
    if kind not in _OPENING_KINDS:
        raise HTTPException(404, "未登记的期初资料")
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims, read_only=not apply, allow_api_key=True) as erp:
        company = settings.erpnext_company
        if kind == "zero":
            expected = ""
            content_type = (request.headers.get("content-type") or "").lower()
            if "application/json" in content_type:
                body = await request.json()
                if not isinstance(body, dict) or set(body) - {"expected_preview_hash"}:
                    raise HTTPException(422, "零期初确认只收预览摘要参数")
                expected = str(body.get("expected_preview_hash") or "")
            elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
                form = await request.form(max_files=0, max_fields=1, max_part_size=4096)
                expected = str(form.get("expected_preview_hash") or "")
                await form.close()
            return await _confirm(
                claims,
                apply=apply,
                expected=expected,
                plan=lambda: opening_setup.zero_opening_preview(erp, company=company),
                execute=lambda preview: opening_setup.zero_opening_apply(erp, preview, user=str(claims["erpnext_user"])),
            )
        form, files = await _form(request, fields={"cutoff", "expected_preview_hash"}, max_files=1)
        content = files[0][1]
        try:
            cutoff = date.fromisoformat(str(form.get("cutoff") or "")) if kind in {"stock", "sales_invoices",
                                                                                    "purchase_invoices", "balance"} else None
        except ValueError as exc:
            raise HTTPException(422, "期初截止日写成 YYYY-MM-DD") from exc

        async def plan():
            try:
                if kind in opening_setup.MASTER_SPECS:
                    return await opening_setup.master_preview(erp, company=company, kind=kind, content=content)
                if kind == "stock":
                    return await opening_setup.opening_stock_preview(erp, company=company, cutoff=cutoff, content=content)
                if kind == "balance":
                    return await opening_setup.opening_balance_preview(erp, company=company, cutoff=cutoff, content=content)
                return await opening_setup.opening_invoice_preview(
                    erp, company=company, cutoff=cutoff, content=content,
                    invoice_type="Sales" if kind == "sales_invoices" else "Purchase")
            except TableRejected as exc:
                raise HTTPException(422, str(exc)) from exc

        async def execute(preview):
            if kind in opening_setup.MASTER_SPECS:
                return await opening_setup.master_apply(erp, preview)
            if kind == "stock":
                return await opening_setup.opening_stock_apply(erp, preview)
            if kind == "balance":
                return await opening_setup.opening_balance_apply(erp, preview)
            return await opening_setup.opening_invoice_apply(erp, preview)
        return await _confirm(claims, apply=apply, expected=str(form.get("expected_preview_hash") or ""),
                              plan=plan, execute=execute)


@router.post("/opening/{kind}/preview")
async def opening_preview(kind: str, request: Request, claims=Depends(require_auth)):
    return await _opening(kind, request, claims, False)


@router.post("/opening/{kind}/apply")
async def opening_apply(kind: str, request: Request, claims=Depends(require_auth)):
    return await _opening(kind, request, claims, True)


# —— 费用报销（不装人事模块） ——

async def _expense(payload: ExpenseClaimIn, claims, apply: bool):
    authorize_management_permissions(claims, "procurement.write")
    async with _personal(claims) as erp:
        request = expense_claims.request_from_payload(payload.model_dump())

        async def plan():
            return await expense_claims.expense_preview(erp, company=settings.erpnext_company, request=request,
                                                        today=_business_today())

        async def execute(preview):
            return await expense_claims.expense_apply(erp, preview, user=claims["erpnext_user"])
        return await _confirm(claims, apply=apply, expected=payload.expected_preview_hash or "", plan=plan,
                              execute=execute)


@router.post("/expense/preview")
async def expense_preview(payload: ExpenseClaimIn, claims=Depends(require_auth)):
    return await _expense(payload, claims, False)


@router.post("/expense/apply")
async def expense_apply(payload: ExpenseClaimIn, claims=Depends(require_auth)):
    return await _expense(payload, claims, True)
