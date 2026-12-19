from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..schemas.external_sync import (
    ExternalSyncBusinessAttentionOut,
    ExternalSyncStatusPayloadOut,
)
from backend.modules.platform.agent_attention.public import build_dashboard_anomaly_summary
from backend.modules.platform.operations.team_accounts import router as team_accounts_router
from backend.modules.platform.operations.external_sync_service import (
    build_external_sync_status_payload,
)
from backend.modules.platform.workflow.public import summarize_workflow_runs

router = APIRouter(prefix="/api/ops", tags=["ops"])
# 设置页“团队成员与岗位”（事项 #241）：挂在运维口下，沿用 management:operations 的认人和读写权，各接口另核原生系统管理员。
router.include_router(team_accounts_router)
logger = logging.getLogger(__name__)


class ClientPerformanceMetricIn(BaseModel):
    route: str = Field(max_length=160)
    route_name: str | None = Field(default=None, max_length=120)
    navigation: dict[str, Any] = Field(default_factory=dict)
    paint: dict[str, Any] = Field(default_factory=dict)
    resources: dict[str, Any] = Field(default_factory=dict)
    main_thread: dict[str, Any] = Field(default_factory=dict)
    viewport: dict[str, Any] = Field(default_factory=dict)
    sampled_at: str | None = Field(default=None, max_length=80)


@router.get("/external-sync/status", response_model=ExternalSyncStatusPayloadOut)
async def get_external_sync_status():
    return await build_external_sync_status_payload()


@router.get("/workflow/summary")
async def get_workflow_summary() -> dict[str, Any]:
    """只读：流程账本执行次数和证据条数。"""

    return await summarize_workflow_runs(None)


@router.get(
    "/external-sync/business-attention",
    response_model=ExternalSyncBusinessAttentionOut,
)
async def get_external_sync_business_attention():
    summary = await build_dashboard_anomaly_summary(db=None)
    return {
        "contract": "external-sync.business-attention.v1",
        "modules": [row for row in summary["modules"] if row["key"] == "logistics"],
    }


@router.post("/client-performance")
async def record_client_performance(payload: ClientPerformanceMetricIn):
    logger.info(
        "client_performance route=%s route_name=%s fcp_ms=%s lcp_ms=%s api_count=%s transfer_kb=%s long_tasks=%s viewport=%sx%s",
        payload.route,
        payload.route_name or "",
        payload.paint.get("fcp_ms"),
        payload.paint.get("lcp_ms"),
        payload.resources.get("api_count"),
        payload.resources.get("same_origin_transfer_kb"),
        payload.main_thread.get("long_task_count"),
        payload.viewport.get("width"),
        payload.viewport.get("height"),
    )
    return {"ok": True}


def _office_inbox_profile():
    from backend.architecture.profile_registry import RuntimeRegistryError, get_runtime_registry
    from backend.config import settings
    from backend.modules.platform.evidence.public import OfficeArchiveProfile

    try:
        return get_runtime_registry().resolve_capability("office.archive.sync_profile", "office_sync_profile")()
    except RuntimeRegistryError:
        root = settings.deploy_path("data", "office-sync")
        return OfficeArchiveProfile(root, "", root, (), Decimal("0.01"), 5, r"$^", {})


@router.post("/office-drop")
async def upload_office_drop_batch(
    files: list[UploadFile] = File(...),
    claims: dict = Depends(__import__("backend.routers.auth", fromlist=["require_auth"]).require_auth),
) -> dict[str, Any]:
    from backend.config import settings
    from backend.modules.platform.agent_runtime.public import agent_model_routing
    from backend.modules.platform.evidence.public import FolderInboxTransport
    from backend.modules.platform.message_operations.public import connector_switch_enabled
    from backend.modules.platform.operations.public import apply_attachment_classifications, attachment_classification
    from .auth import verified_session_client

    if not connector_switch_enabled("office_folder_sync"):
        raise HTTPException(409, "办公文件夹同步开关当前已关闭，请先开启后再投递")
    if not files or len(files) > 32:
        raise HTTPException(400, "单次最多投递 32 份办公文件")
    batch: list[tuple[str, bytes]] = []
    for item in files:
        body = await item.read(25 * 1024 * 1024 + 1)
        if len(body) > 25 * 1024 * 1024:
            raise HTTPException(413, f"文件《{item.filename or '未命名'}》超过 25MB 上限")
        batch.append((item.filename or "file", body))
    profile = _office_inbox_profile()
    inbox = FolderInboxTransport(mirror_root=settings.deploy_path("data", "office-mirror"),
                                 drop_root=settings.deploy_path("data", "office-drop"),
                                 state_db=profile.root / "index" / "office_folder_inbox.sqlite")
    services = SimpleNamespace(
        call_model=lambda **kw: agent_model_routing.call_routed_cliproxy_responses(
            "office-archive", base_url=settings.supervisor_cliproxy_base_url, api_key=settings.supervisor_cliproxy_api_key,
            model=settings.agent_model, metadata={"agent_id": "office-archive"}, **kw),
        attachment_classification=attachment_classification, apply_attachment_classifications=apply_attachment_classifications)
    try:
        erp = await verified_session_client(claims)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    try:
        results = await inbox.ingest_drop_batch(batch, profile, erp, services=services)
    finally:
        await erp.close()
    failed = sum(1 for row in results if row.get("status") in {"batch_failed", "item_failed"})
    return {"ok": failed == 0, "received": len(batch), "processed": len(results), "failed": failed}
