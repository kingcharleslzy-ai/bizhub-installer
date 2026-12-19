"""Thin FastAPI endpoints for the generic enterprise Agno v3 Team + Official AG-UI backend.

- ``GET /api/bots/catalog``：返回总管目录、引擎协议与可选 ACP 插槽状态；
- ``POST /api/bots/agui``：官方 AG-UI 流式协议入口（复用 Agno ``run_entity`` + ``EventEncoder``，零手写 SSE）；
- ``POST /api/bots/mcp``：无状态 Streamable HTTP MCP 入口（复用 ``FastMCP``，按登录角色隔离只读/SQL/预演卡，零静默写账）；
- ``GET /api/bots/session`` / ``POST /api/bots/session/reset``：按登录人读写/重置唯一主窗口持久会话；
- ``GET /api/bots/runs``：列出当前登录人的后台在办与已完成 Team 任务；
- ``POST /api/bots/todo-lease`` / ``DELETE /api/bots/todo-lease``：ERPNext 原生 10 分钟多窗口待办交互租约（#4118）；
- ``GET /api/bots/workbuddy-plugin.zip``：同源导出通用 WorkBuddy 插件 zip（100% 无密钥）；
- ``GET /api/bots/support-bundle.json``：导出经 Gate-B 强脱敏扫描零命中的一键故障诊断包。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from ag_ui.core import RunAgentInput
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.modules.platform.agent_attention.public import get_business_history_session
from backend.modules.platform.agent_runtime.public import agent_model_routing as routing
from backend.modules.platform.message_operations.public import (
    acquire_interactive_chat_lease,
    release_interactive_chat_lease,
)
from backend.modules.platform.operations.public import (
    channel_status,
    get_supervisor_alerts_payload,
    scrub_support_bundle,
    usage_report,
)
from backend.routers.auth import (
    current_management_authorization,
    permits_target,
    require_auth,
)

from .acp_cli_slot import acp_slot_status
from .bot_cluster_catalog import export_workbuddy_plugin_zip_bytes, load_bot_catalog
from .bot_cluster_team import (
    BotRuntimeConfigError,
    ModelChoiceRejected,
    can_preview_tool,
    can_switch_supervisor_model,
    get_supervisor_session,
    list_supervisor_runs,
    reset_supervisor_session,
    resolve_bot_route_configs,
    resolve_supervisor_model_choice,
    stream_supervisor_agui,
    supervisor_switch_options,
)
from .bot_mcp_http import PUBLIC_MCP_PREVIEW_TOOLS, handle_public_bot_mcp_request

router = APIRouter(prefix="/api/bots", tags=["bots"])


class BotTodoLeaseIn(BaseModel):
    todo_name: str = Field(..., min_length=1, max_length=140)
    lease_id: str | None = Field(default=None, max_length=128)


@router.get("/catalog")
async def get_bot_cluster_catalog(
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """只读：返回通用企业总管团队目录、Agno+AG-UI 引擎声明与可选 ACP 插槽状态。"""
    claims = await _scoped_claims(claims)
    current_management_authorization("alerts.read")
    catalog = load_bot_catalog()
    payload = catalog.catalog_payload(acp_slot=acp_slot_status())
    for bot in payload["bots"]:
        bot["tool_surface"] = [name for name in bot["tool_surface"]
                               if name not in PUBLIC_MCP_PREVIEW_TOOLS or can_preview_tool(claims, name)]
    try:
        primary, _ = resolve_bot_route_configs(catalog.default_bot_id)
        payload["chinese_reasoning"] = routing.model_spec(primary.model).chinese_reasoning
    except BotRuntimeConfigError:
        # 未配置可用模型时目录仍可读。
        payload["chinese_reasoning"] = False
    # 换模型的可选单只给老板、管理员本人（12-13 拍板）；别的账号目录里根本没有这一项，页面也就不出控件。
    if can_switch_supervisor_model(claims):
        payload["model_switch"] = supervisor_switch_options()
    return payload


async def _scoped_claims(claims):
    from backend.routers.auth import verified_session_client
    from .bot_cluster_catalog import PREVIEW_EDIT_TOOL, PREVIEW_THRESHOLD_TOOL, PREVIEW_WORK_ITEM_TOOL

    company = settings.erpnext_company.strip()
    if not await permits_target(claims, "Company", company, "read"):
        raise HTTPException(403, "无法核实本公司访问权限")
    claims = {**claims, "verified_company": company, "preview_tools": ()}
    if claims.get("read_only") or claims.get("credential_kind") != "session":
        return claims
    tools = []
    try:
        erp = await verified_session_client(claims)
        try:
            probes = ((PREVIEW_WORK_ITEM_TOOL, "ToDo", ""),
                      (PREVIEW_THRESHOLD_TOOL, "System Settings", "System Settings"),
                      (PREVIEW_EDIT_TOOL, "Company", company))
            # 三道写权限互不依赖，一起问（原先一道等一道，所有者每问多等两三个来回）。
            grants = await asyncio.gather(*(
                erp.read_method_get("frappe.client.has_permission", doctype=dt, docname=name, perm_type="write")
                for _tool, dt, name in probes))
            tools.extend(tool for (tool, _dt, _name), grant in zip(probes, grants)
                         if grant and grant.get("has_permission"))
        finally:
            await erp.close()
    except Exception:
        return claims
    return {**claims, "verified_company": company, "preview_tools": tuple(tools)}


@router.post("/agui")
async def post_bot_cluster_agui(
    run_input: RunAgentInput,
    db: AsyncSession = Depends(get_business_history_session),
    claims: dict[str, object] = Depends(require_auth),
):
    """只读查账与安全壳预演官方 AG-UI 流式入口（绑定登录人持久会话，绝不静默落账）。"""
    current_management_authorization("alerts.read")
    try:
        # 强安全与费用防线（#4164）：严禁从请求 forwarded_props 接受 provider/model/reasoning_effort 覆盖，
        # 防止只读/电视/外部账号绕过服务端设备间主备路由与按量备用每日花费上限。
        resolve_bot_route_configs("supervisor")
    except BotRuntimeConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    claims = await _scoped_claims(claims)
    model_choice = _checked_model_choice(run_input, claims)
    stream = stream_supervisor_agui(
        run_input,
        claims=claims,
        db=db,
        catalog=load_bot_catalog(),
        model_choice=model_choice,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _checked_model_choice(run_input: RunAgentInput, claims: Mapping[str, Any]) -> tuple[str, str] | None:
    """这一问换不换模型：页面只能传 forwarded_props.model_choice = {option_id, reasoning_effort}。

    带了就必须是老板、管理员本人（否则 403），编号和思考档必须在设备间白名单里（否则 400），不就近替换、不静默忽略。"""
    forwarded = run_input.forwarded_props if isinstance(run_input.forwarded_props, Mapping) else {}
    raw = forwarded.get("model_choice")
    if raw is None:
        return None
    if not can_switch_supervisor_model(claims):
        raise HTTPException(403, "只有老板或管理员本人能换模型")
    if not isinstance(raw, Mapping):
        raise HTTPException(400, "换模型的参数不对")
    try:
        return resolve_supervisor_model_choice(raw.get("option_id"), raw.get("reasoning_effort"))
    except ModelChoiceRejected as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/mcp")
async def post_bot_cluster_mcp(
    request: Request,
    db: AsyncSession = Depends(get_business_history_session),
    claims: dict[str, object] = Depends(require_auth),
) -> Response:
    """三端工具合一：公网认证无状态 Streamable HTTP MCP（按角色隔离只读/SQL/预演卡，物理无静默落账）。"""
    current_management_authorization("alerts.read")
    return await handle_public_bot_mcp_request(request, claims=await _scoped_claims(claims), db=db)


@router.get("/session")
async def get_bot_cluster_session(
    last_n_runs: int | None = Query(default=None, ge=1, le=100),
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """只读：读取当前登录人在服务端 SQLite 持久化的唯一主窗口会话历史。"""
    current_management_authorization("alerts.read")
    return await get_supervisor_session(claims=await _scoped_claims(claims), last_n_runs=last_n_runs)


@router.post("/session/reset")
async def post_bot_cluster_session_reset(
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """清空当前登录人自己的主窗口历史会话，开启新一轮连续对话（只影响本人会话，不触及账本）。"""
    current_management_authorization("alerts.read")
    return await reset_supervisor_session(claims=claims)


@router.get("/runs")
async def get_bot_cluster_runs(
    limit: int = Query(default=20, ge=1, le=100),
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """只读：查询当前登录人的后台在办与已完成 Team 任务列表。"""
    current_management_authorization("alerts.read")
    return await list_supervisor_runs(claims=await _scoped_claims(claims), limit=limit)


@router.post("/todo-lease")
async def post_bot_todo_lease(
    data: BotTodoLeaseIn,
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """为指定待办与窗口申请/续期 10 分钟交互避让租约（需 alerts.write 且拒收只读账号）。"""
    current_management_authorization("alerts.write")
    actor = str(claims.get("account_name") or claims.get("erpnext_user") or "用户").strip()
    return await acquire_interactive_chat_lease(data.todo_name, actor=actor, lease_id=data.lease_id)


@router.delete("/todo-lease")
async def delete_bot_todo_lease(
    todo_name: str | None = Query(default=None, max_length=140),
    lease_id: str | None = Query(default=None, max_length=128),
    data: BotTodoLeaseIn | None = Body(default=None),
    claims: dict[str, object] = Depends(require_auth),
) -> dict[str, Any]:
    """释放指定窗口的待办交互租约，不影响其他仍打开窗口的 10 分钟避让。"""
    current_management_authorization("alerts.write")
    resolved_name = str(todo_name or (data.todo_name if data else "") or "").strip()
    resolved_lease_id = str(lease_id or (data.lease_id if data else "") or "").strip() or None
    actor = str(claims.get("account_name") or claims.get("erpnext_user") or "用户").strip()
    return await release_interactive_chat_lease(resolved_name, actor=actor, lease_id=resolved_lease_id)


async def build_redacted_support_bundle(*, extra_diagnostics: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """汇总当前系统健康、脱敏模型渠道/路由与近期错误码摘要，并经 Gate-B 强扫描确认零敏感词命中。"""
    now_iso = datetime.now(ZoneInfo(settings.business_timezone)).isoformat(timespec="seconds")
    try:
        alerts_payload = await get_supervisor_alerts_payload()
    except Exception:  # noqa: BLE001
        alerts_payload = {"overall_status": "unknown", "critical_count": 0, "warning_count": 0, "alerts": []}

    try:
        channels_payload = await channel_status()
    except Exception:  # noqa: BLE001
        channels_payload = {"checked_at": None, "channels": []}

    try:
        report = usage_report(7)
    except Exception:  # noqa: BLE001
        report = {"today": now_iso[:10], "today_total": {}, "period_total": {}}

    recent_errors: list[dict[str, Any]] = []
    for item in (alerts_payload.get("alerts") or [])[:30]:
        if not isinstance(item, Mapping):
            continue
        recent_errors.append({
            "severity": str(item.get("severity") or "info"),
            "module": str(item.get("module") or "system"),
            "code": str(item.get("code") or item.get("alert_key") or item.get("status") or "alert"),
            "detected_at": item.get("detected_at"),
        })

    channels_summary = [
        {
            "channel_id": str(row.get("channel_id") or ""),
            "region": str(row.get("region") or ""),
            "configured": bool(row.get("configured")),
            "status": str(row.get("status") or "unknown"),
            "latency_ms": row.get("latency_ms"),
            "listed_model_count": int(row.get("listed_model_count") or 0),
        }
        for row in (channels_payload.get("channels") or [])
        if isinstance(row, Mapping)
    ]

    routes_summary = []
    for spec in routing.AGENT_ROUTES:
        if spec.agent_id == "director":
            continue
        route = routing.effective_route(spec.agent_id)
        routes_summary.append({
            "agent_id": spec.agent_id,
            "primary_model": route.get("primary_model"),
            "fallback_model": route.get("fallback_model"),
            "reasoning_effort": route.get("reasoning_effort"),
            "customized": bool(route.get("customized")),
            "fallback_paused": bool(route.get("fallback_paused")),
        })

    raw_bundle: dict[str, Any] = {
        "schema_version": "bizhub.support-bundle.v1",
        "generated_at": now_iso,
        "health": {
            "overall_status": str(alerts_payload.get("overall_status") or "unknown"),
            "critical_count": int(alerts_payload.get("critical_count") or 0),
            "warning_count": int(alerts_payload.get("warning_count") or 0),
            "recent_error_codes": recent_errors,
        },
        "channels": {
            "checked_at": channels_payload.get("checked_at"),
            "items": channels_summary,
        },
        "routes": routes_summary,
        "usage": {
            "today": report.get("today"),
            "today_total": report.get("today_total") or {},
            "period_total": report.get("period_total") or {},
        },
        "acp_slot": acp_slot_status(),
    }
    if extra_diagnostics:
        raise HTTPException(400, "诊断不接收外部内容")

    scrubbed, remaining, redacted_count = scrub_support_bundle(raw_bundle)
    if remaining:
        raise HTTPException(status_code=500, detail="脱敏诊断包复扫未通过，已阻断导出")
    scrubbed["redaction"] = {
        "gate": "gate_b",
        "findings_count": 0,
        "redacted_count": redacted_count,
    }
    return scrubbed


@router.get("/workbuddy-plugin.zip")
async def get_workbuddy_plugin_zip(
    workspace_url: str | None = Query(default=None, max_length=256),
    claims: dict[str, object] = Depends(require_auth),
) -> Response:
    """只读：同源打包下载通用外部助手插件包（WorkBuddy zip，100% 无密钥）。"""
    del claims
    current_management_authorization("alerts.read")
    if workspace_url:
        raise HTTPException(400, "通用模板不接受外部站点地址")
    zip_bytes = export_workbuddy_plugin_zip_bytes()
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="bizhub-workbuddy-plugin.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/support-bundle.json")
async def get_support_bundle_json(
    claims: dict[str, object] = Depends(require_auth),
) -> Response:
    """只读：导出经 Gate-B 强脱敏扫描零命中的一键故障诊断包（JSON）。"""
    if claims.get("role") != "admin" or not (await _scoped_claims(claims)).get("verified_company"):
        raise HTTPException(403, "无权导出诊断信息")
    current_management_authorization("operations.write")
    bundle = await build_redacted_support_bundle()
    content = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return Response(
        content=content,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="bizhub-support-bundle.json"',
            "Cache-Control": "no-store",
        },
    )
