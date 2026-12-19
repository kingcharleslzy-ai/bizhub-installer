from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..public import (
    require_logistics_module_enabled,
)
from backend.routers.auth import require_auth
from backend.schemas.logistics import (
    LogisticsAnomalyOut,
    LogisticsManualDeliveredConfirmRequest,
    LogisticsManualDeliveredResult,
    LogisticsManualDeliveredRevokeRequest,
    LogisticsNonBusinessMarkRequest,
    LogisticsNonBusinessMarkResult,
)
from backend.schemas.pagination import PaginatedResponse
from backend.modules.material_inventory.public import logistics_policy
from backend.modules.logistics.logistics_service import (
    build_logistics_anomalies,
    confirm_logistics_shipment_delivered,
    mark_logistics_shipment_non_business,
    revoke_logistics_shipment_delivered,
    shipments_out,
)
from backend.modules.platform.agent_attention.public import get_business_history_session, normalize_attention_occurrence

logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/logistics",
    tags=["logistics"],
    dependencies=[Depends(lambda: require_logistics_module_enabled())],
)


@router.get(
    "/anomalies",
    response_model=PaginatedResponse[LogisticsAnomalyOut],
    dependencies=[Depends(require_auth)],
)
async def list_logistics_anomalies(
    match_window_hours: int = Query(24, ge=1, le=168),
    include_wechat_missing_sf: bool = True,
    page: int = 1,
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_business_history_session),
):
    items = await build_logistics_anomalies(
        db,
        match_window_hours=match_window_hours,
        include_wechat_missing_sf=include_wechat_missing_sf,
    )
    items = [normalize_attention_occurrence(dict(item), owner_module="logistics") for item in items]
    total = len(items)
    start = max(0, page - 1) * page_size
    page_items = items[start:start + page_size]
    severity_counts: dict[str, int] = {}
    for item in items:
        severity = str(item.get("severity") or "info")
        severity_counts[severity] = severity_counts.get(severity, 0) + 1
    return {
        "items": page_items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "summary": {
            "since": logistics_policy().anomaly_start,
            "match_window_hours": match_window_hours,
            "severity_counts": severity_counts,
        },
    }


@router.post(
    "/shipments/{shipment_id}/mark-non-business",
    response_model=LogisticsNonBusinessMarkResult,
    dependencies=[Depends(require_auth)],
)
async def mark_shipment_non_business(
    shipment_id: str,
    payload: LogisticsNonBusinessMarkRequest | None = None,
):
    action = payload or LogisticsNonBusinessMarkRequest()
    result = await mark_logistics_shipment_non_business(
        None,
        shipment_id=shipment_id,
        scope=action.scope,
        reason=action.reason,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="物流运单不存在")
    shipment = result["shipment"]
    from backend.modules.platform.agent_attention.public import read_native_attention, resolve_native_todo

    for todo in await read_native_attention():
        if todo["module"] == "logistics" and todo["subject"] == shipment.waybill_no:
            await resolve_native_todo(todo["key"], outcome="close",
                                      note=action.reason or "运单已确认不属于公司业务",
                                      opened_at=todo["opened_at"])
    logger.info(
        "marked logistics shipment non-business shipment_id=%s waybill_no=%s changed=%s reviewer=%s",
        shipment.id,
        shipment.waybill_no,
        result["changed"],
        action.reviewer,
    )
    return {
        "shipment_id": shipment.id,
        "waybill_no": shipment.waybill_no,
        "changed": result["changed"],
        "markers": result["markers"],
        "route_remark": result["route_remark"],
        "shipment": (await shipments_out(None, [shipment]))[0],
    }


async def _manual_delivered_readback(
    db: AsyncSession,
    shipment,
    result: dict,
) -> dict:
    return {
        "shipment_id": shipment.id,
        "waybill_no": shipment.waybill_no,
        "changed": result["changed"],
        "manual_delivered": result["manual_delivered"],
        "manual_delivered_at": result["manual_delivered_at"],
        "delivery_confirmed_by": result["delivery_confirmed_by"],
        "route_remark": result["route_remark"],
        "shipment": (await shipments_out(db, [shipment]))[0],
    }


@router.post(
    "/shipments/{shipment_id}/confirm-delivered",
    response_model=LogisticsManualDeliveredResult,
    dependencies=[Depends(require_auth)],
)
async def confirm_shipment_delivered(
    shipment_id: str,
    payload: LogisticsManualDeliveredConfirmRequest | None = None,
):
    action = payload or LogisticsManualDeliveredConfirmRequest()
    try:
        result = await confirm_logistics_shipment_delivered(
            None,
            shipment_id=shipment_id,
            delivered_date=action.delivered_date,
            note=action.note,
            confirmed_by=action.confirmed_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="收到日期格式应为 YYYY-MM-DD") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="物流运单不存在")
    shipment = result["shipment"]
    response = await _manual_delivered_readback(None, shipment, result)
    logger.info(
        "confirmed logistics shipment delivered shipment_id=%s waybill_no=%s changed=%s delivered_at=%s confirmed_by=%s",
        shipment.id,
        shipment.waybill_no,
        result["changed"],
        result["manual_delivered_at"],
        action.confirmed_by,
    )
    return response


@router.post(
    "/shipments/{shipment_id}/confirm-delivered/revoke",
    response_model=LogisticsManualDeliveredResult,
    dependencies=[Depends(require_auth)],
)
async def revoke_shipment_delivered_confirmation(
    shipment_id: str,
    payload: LogisticsManualDeliveredRevokeRequest | None = None,
):
    action = payload or LogisticsManualDeliveredRevokeRequest()
    result = await revoke_logistics_shipment_delivered(
        None,
        shipment_id=shipment_id,
        revoked_by=action.revoked_by,
        reason=action.reason,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="物流运单不存在")
    shipment = result["shipment"]
    response = await _manual_delivered_readback(None, shipment, result)
    logger.info(
        "revoked logistics shipment delivered confirmation shipment_id=%s waybill_no=%s changed=%s revoked_by=%s",
        shipment.id,
        shipment.waybill_no,
        result["changed"],
        action.revoked_by,
    )
    return response
