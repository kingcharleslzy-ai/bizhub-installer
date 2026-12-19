"""Generic audited edit endpoints for business pages."""

from typing import Any
from dataclasses import replace
import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import begin_write_transaction
from backend.modules.platform.agent_attention.public import get_business_history_session
from ..schemas.source_trace import (
    BusinessEditImpactOut,
    BusinessEditApplyOut,
    BusinessEditApplyRequest,
    BusinessEditPreviewOut,
    BusinessEditPreviewRequest,
)
from backend.modules.platform.evidence.business_edit_service import (
    BusinessEditError,
    apply_business_edit,
    edit_dataset_specs,
    preview_business_edit,
    resolve_edit_dataset_key,
    _owner_create, _validate_patch, is_refusal, own_refs, refusal_reason, row_key_for,
)
from ..config import settings
from .auth import _VERIFIED_EDIT, permits_target, MANAGEMENT_PERMISSIONS, authorize_management_permissions, current_authenticated_actor, require_auth

router = APIRouter(prefix="/api/business-edits", tags=["business-edits"])


class BusinessEditVoidablePreviewRequest(BusinessEditPreviewRequest):
    # 作废这一行（补丁须为空）：有单据的生成作废版本，交 Owner 的由 Owner 作废，其余预览就拦。
    void: bool = False
    create: bool = False


class BusinessEditSaveRequest(BusinessEditApplyRequest):
    # 预览返回的原值（original_row），保存时原样回传；原值变了由编辑 Owner 拒收。
    expected_original: dict[str, Any]
    void: bool = False
    create: bool = False

def business_edit_write_permissions(dataset_key: str) -> tuple[str, ...]:
    """页面编辑一个数据集要有的写权限，取自数据集自己的登记（空：不可编辑）。"""

    resolved = resolve_edit_dataset_key(str(dataset_key))
    spec = edit_dataset_specs().get(resolved)
    return tuple(spec.write_permissions) if spec is not None else ()


def authorize_business_edit(claims: dict[str, object], dataset_key: str) -> None:
    permissions = business_edit_write_permissions(dataset_key)
    if not permissions:
        raise HTTPException(status_code=403, detail="该业务数据集尚未登记写权限")
    authorize_management_permissions(claims, *permissions)


@router.get("/permissions")
async def edit_permissions(claims: dict[str, object] = Depends(require_auth)) -> dict[str, list[str]]:
    """每类可更正数据要有的写权限（取自数据集自己的登记，页面修改框按它判断能不能改）。"""

    _ = claims
    return {key: list(spec.write_permissions) for key, spec in sorted(edit_dataset_specs().items())}


@router.get("/summary", deprecated=True)
async def edit_summary(
    claims: dict[str, object] = Depends(require_auth),
):
    """旧人工覆盖计数已退役。"""

    # 全局汇总只供完整管理权限；逐项核对，不能把多个权限按“任一”放行。
    for permission in MANAGEMENT_PERMISSIONS:
        authorize_management_permissions(claims, permission)
    raise HTTPException(410, "人工覆盖汇总已退役。可更正的数据见统一更正目录，修改记录请查看 ERPNext 原生单据的审计历史。")


def _canonical_fingerprint_value(value: Any) -> Any:
    """统一 100.0 与 100 的 JSON 指纹表示，避免浏览器把整数金额回传成整数后误触发 409。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {str(k): _canonical_fingerprint_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_fingerprint_value(v) for v in value]
    return value


async def _create_preview(db, data, *, rehearse=False):
    """新建的预览：先把外部账本的号对回自己的号、核栏位；``rehearse`` 再交负责方在保存点里真建一遍（外部账本只试不写）后撤回。
    指纹只按核过的内容算，执行时不再预演，同一份内容指纹不变。"""
    resolved_key = resolve_edit_dataset_key(str(data.dataset_key))
    spec = edit_dataset_specs().get(resolved_key)
    if spec is None or spec.owner_create is None or not spec.allow_manual_create:
        raise HTTPException(409, "该数据不支持新建")
    if data.void:
        raise HTTPException(400, "不能同时新建和作废")
    try:
        _row, values = await own_refs(db, spec, "", data.patch)
    except BusinessEditError as exc:
        raise HTTPException(409, refusal_reason(exc)) from exc
    fields = spec.create_fields or spec.allowed_fields
    checked = replace(spec, allowed_fields=fields,
                      required_fields=(spec.required_fields | spec.create_required_fields) & fields,
                      field_exceptions={})
    normalized, impacts = _validate_patch(checked, values, {})
    if rehearse and not any(item.level == "block" for item in impacts):
        try:
            await _owner_create(db, dataset_key=resolved_key, values=normalized, reason=data.reason or "页面新建预览",
                                actor="preview", rehearse=True, request_ref=data.row_key)
        except Exception as exc:
            if not is_refusal(exc):
                raise
            impacts.append(BusinessEditImpactOut(level="block", code=str(getattr(exc, "code", "") or "create_rehearsal_blocked")[:80],
                                                 message=f"试建被负责方拦下：{refusal_reason(exc)}"))
    fingerprint = hashlib.sha256(json.dumps(
        _canonical_fingerprint_value({
            "dataset_key": resolved_key,
            "row_key": data.row_key,
            "patch": normalized,
            "reason": data.reason or "",
        }),
        sort_keys=True, default=str,
    ).encode()).hexdigest()
    return BusinessEditPreviewOut(dataset_key=resolved_key, row_key=data.row_key,
        can_apply=not any(item.level == "block" for item in impacts), impacts=impacts,
        normalized_patch=normalized, original_row={"create_fingerprint": fingerprint})


async def preview_business_edit_create(
    db: AsyncSession,
    *,
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any],
    reason: str = "",
    rehearse: bool = False,
) -> BusinessEditPreviewOut:
    """内部只读预演新建入口（供总管安全确认卡复用，严格走与 ``/api/business-edits/preview`` 同一口径）。"""
    req = BusinessEditVoidablePreviewRequest(
        dataset_key=dataset_key, row_key=row_key, patch=dict(patch), reason=reason, create=True,
    )
    return await _create_preview(db, req, rehearse=rehearse)


async def _authorize_target(claims, data):
    from .auth import verified_document_change
    authorize_business_edit(claims, data.dataset_key)
    key = resolve_edit_dataset_key(str(data.dataset_key))
    spec = edit_dataset_specs().get(key)
    if spec and spec.requires_content_digest:
        allowed = await permits_target(claims, "System Settings", "System Settings", "write")
    elif key == "erpnext.document":
        doctype, _, name = str(data.row_key).partition(":")
        if data.create:
            doctype, name = str(data.patch.get("doctype") or ""), ""
        fields = data.patch.get("fields", data.patch)
        allowed = (isinstance(fields, dict) and fields.get("company", settings.erpnext_company) == settings.erpnext_company
                   and data.patch.get("doctype", doctype) == doctype
                   and await verified_document_change(claims, doctype, name, data.patch,
                                                      create=data.create, void=data.void))
    else:
        allowed = await permits_target(claims, "Company", settings.erpnext_company, "write")
    if not allowed:
        raise HTTPException(403, "无权处理此目标或所属公司")


@router.post("/preview", response_model=BusinessEditPreviewOut)
async def preview_edit(
    data: BusinessEditVoidablePreviewRequest,
    db: AsyncSession = Depends(get_business_history_session),
    claims: dict[str, object] = Depends(require_auth),
):
    await _authorize_target(claims, data)
    if data.create:
        return await _create_preview(db, data, rehearse=True)
    return await preview_business_edit(
        db,
        dataset_key=data.dataset_key,
        row_key=data.row_key,
        patch=data.patch,
        void=data.void,
    )


@router.post("/apply", response_model=BusinessEditApplyOut)
async def apply_edit(
    data: BusinessEditSaveRequest,
    db: AsyncSession = Depends(get_business_history_session),
    claims: dict[str, object] = Depends(require_auth),
):
    await _authorize_target(claims, data)
    if not data.expected_original:
        raise HTTPException(409, "缺少原预览，请重新确认")
    _VERIFIED_EDIT.set(str(claims["jti"]))
    # 单据内核更正在保存点里落正式行：先开真事务，失败时整段一起回滚（#884 首写保存点缺口）。
    await begin_write_transaction(db)
    if data.create:
        preview = await _create_preview(db, data)
        if not preview.can_apply or data.expected_original != preview.original_row:
            raise HTTPException(409, "新建内容已变化，请重新预览")
        actor = current_authenticated_actor()
        try:
            spec, normalized, row_id, _readback = await _owner_create(
                db, dataset_key=preview.dataset_key, values=preview.normalized_patch,
                reason=data.reason or "页面新建", actor=actor, rehearse=False, request_ref=data.row_key)
            row_key = row_key_for(spec, row_id)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            if not is_refusal(exc):
                raise
            raise HTTPException(409, refusal_reason(exc)) from exc
        from backend.schemas.source_trace import BusinessEditMetaOut
        from backend.timeutils import utc_now
        return BusinessEditApplyOut(dataset_key=preview.dataset_key, row_key=row_key, saved=True,
            live_saved_at=utc_now(), preview=preview,
            edit_meta=BusinessEditMetaOut(dataset_key=preview.dataset_key, row_key=row_key,
                                         editor=actor, reason=data.reason))
    try:
        result = await apply_business_edit(
            db,
            dataset_key=data.dataset_key,
            row_key=data.row_key,
            patch=data.patch,
            # 预览给出的原值随保存回传，原值变了由编辑 Owner 拒收。
            expected_original=data.expected_original,
            reason=data.reason,
            # 经办人始终来自本次登录，页面或模型不能指定身份。
            editor=current_authenticated_actor(),
            acknowledge_warnings=data.acknowledge_warnings,
            void=data.void,
        )
    except Exception as exc:
        if not is_refusal(exc):
            raise
        await db.rollback()
        preview = await preview_business_edit(
            db,
            dataset_key=data.dataset_key,
            row_key=data.row_key,
            patch=data.patch,
            expected_original=data.expected_original,
            void=data.void,
        )
        raise HTTPException(status_code=409, detail={"message": refusal_reason(exc), "preview": preview.model_dump(mode="json")}) from exc
    return result
