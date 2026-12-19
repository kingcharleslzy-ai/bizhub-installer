from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.config import settings
from backend.routers.auth import permits_target, require_auth
from .erpnext_client import LedgerError, PrivateNoteOwnershipError
from backend.schemas.supervisor import (
    SupervisorAlertsOut,
    SupervisorBootstrapOut,
    SupervisorTodayBriefOut,
    SupervisorWechatBootstrapOut,
    SupervisorWechatEventsOut,
)
from . import agent_team_service
from .supervisor_service import (
    get_supervisor_alerts_payload,
    get_supervisor_bootstrap_payload,
    refresh_supervisor_bootstrap_payload,
)
from .supervisor_wechat_event_service import (
    count_wechat_events,
    get_wechat_bootstrap_payload,
    list_wechat_events,
)

router = APIRouter(prefix="/api/supervisor", tags=["supervisor"])


@router.get("/bootstrap", response_model=SupervisorBootstrapOut)
async def get_supervisor_bootstrap(
    force_refresh: bool = Query(default=False, deprecated=True),
):
    # Backward-compatible query acceptance: GET is always pure read now.
    # Call POST /bootstrap/refresh for an explicit derived snapshot write.
    _ = force_refresh
    payload = await get_supervisor_bootstrap_payload(db=None)
    return SupervisorBootstrapOut(**payload)


@router.get("/today-brief", response_model=SupervisorTodayBriefOut)
async def get_supervisor_today_brief(day: date | None = Query(default=None, alias="date")):
    from .morning_brief import today_brief

    return await today_brief(day)


@router.post("/bootstrap/refresh", response_model=SupervisorBootstrapOut)
async def refresh_supervisor_bootstrap(
    force: bool = Query(default=True),
):
    payload = await refresh_supervisor_bootstrap_payload(force=force)
    return SupervisorBootstrapOut(**payload)


@router.get("/alerts", response_model=SupervisorAlertsOut)
async def get_supervisor_alerts():
    payload = await get_supervisor_alerts_payload()
    return SupervisorAlertsOut(**payload)


# 智能助手页：读口对已登录的管理账号开放；改主备模型、手动测速只认所有者账号（只读账号在路由依赖里已被挡）。
class AgentRouteVersion(BaseModel):
    expected_digest: str = Field(pattern="^[a-f0-9]{64}$")


class AgentRouteIn(AgentRouteVersion):
    primary_model: str = Field(min_length=1, max_length=80)
    fallback_model: str | None = Field(default=None, max_length=80)
    # 思考等级：按所选模型实际支持档位（none/low/medium/high/xhigh/max）；不带这一项就保留原来定的。
    reasoning_effort: str | None = Field(default=None, max_length=12)


def _require_owner(claims: dict[str, object]) -> str:
    if claims.get("role") != "admin" or claims.get("read_only") is True:
        raise HTTPException(status_code=403, detail="只有所有者账号能改模型调度")
    return str(claims.get("account_name") or claims.get("erpnext_user") or "所有者")


@router.get("/agent-team")
async def get_agent_team():
    return await agent_team_service.agent_team_overview()


@router.get("/agent-team/board")
async def get_agent_team_board(claims: dict[str, object] = Depends(require_auth)):
    """总管任务板（读单员、值班台各一行），团队页和总管问答同一口径；只给有处理待办权限的人。"""
    return await agent_team_service.team_job_board(None, claims)


@router.get("/agent-team/templates")
async def get_agent_team_templates(claims: dict[str, object] = Depends(require_auth)):
    return agent_team_service.role_templates(claims)


@router.get("/agent-team/activity")
async def get_agent_team_activity():
    return agent_team_service.agent_activity()


@router.get("/agent-team/usage")
async def get_agent_team_usage(days: int = Query(default=7, ge=1, le=31)):
    return agent_team_service.usage_report(days)


@router.get("/agent-team/channels")
async def get_agent_team_channels():
    return await agent_team_service.channel_status()


@router.post("/agent-team/channels/probe")
async def probe_agent_team_channels(claims: dict[str, object] = Depends(require_auth)):
    _require_owner(claims)
    return await agent_team_service.channel_status(force=True)


@router.get("/agent-team/agents/{agent_id}")
async def get_agent_team_agent(agent_id: str):
    try:
        return await agent_team_service.agent_profile(agent_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="没有这位助手") from exc


@router.post("/agent-team/agents/{agent_id}/route")
async def post_agent_team_route(agent_id: str, data: AgentRouteIn, claims: dict[str, object] = Depends(require_auth)):
    actor = _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="无权配置本公司的助手")
    try:
        effort = {"reasoning_effort": data.reasoning_effort} if "reasoning_effort" in data.model_fields_set else {}
        return await agent_team_service.save_agent_route(
            agent_id, expected_digest=data.expected_digest, primary_model=data.primary_model, fallback_model=data.fallback_model, actor=actor, **effort)
    except agent_team_service.routing.AgentRouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/agent-team/agents/{agent_id}/route/reset")
async def reset_agent_team_route(agent_id: str, data: AgentRouteVersion, claims: dict[str, object] = Depends(require_auth)):
    _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="无权配置本公司的助手")
    try:
        return await agent_team_service.reset_agent_route(agent_id, expected_digest=data.expected_digest)
    except agent_team_service.routing.AgentRouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ---------------------------------------------------------------- 每家公司一份配置（三方合议 4.4）
# 读：有查看权的人看生效摘要；所有者还能看全文和历史版本。预演、试跑、采用只认所有者本人登录（路由依赖已挡只读号）。
class CompanySettingsIn(BaseModel):
    config: dict = Field(default_factory=dict)
    expected_digest: str = Field(pattern="^[a-f0-9]{64}$")


class CompanySettingsAdoptIn(CompanySettingsIn):
    preview_hash: str = Field(pattern="^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=500)


class TrialRunIn(BaseModel):
    message_ids: list[int] = Field(min_length=1, max_length=5)
    instructions: str = Field(default="", max_length=2000)
    confirm_token: str = Field(default="", max_length=64)
    sample: int = Field(default=3, ge=0, le=5)


def _settings_error(exc: Exception) -> HTTPException:
    from .company_settings import CompanySettingsError

    if isinstance(exc, CompanySettingsError):
        return HTTPException(status_code=409 if exc.code in {"stale_digest", "preview_changed"} else 422,
                             detail={"code": exc.code, "message": exc.message})
    return HTTPException(status_code=422, detail=str(exc))


async def _validated(data: CompanySettingsIn, claims: dict[str, object]) -> tuple[dict, dict, dict]:
    from . import company_settings as cs

    current = await cs.read_company_settings()
    if data.expected_digest != current["digest"]:
        raise cs.CompanySettingsError("stale_digest", "配置刚被改过，请按最新内容重新起草")
    context = await cs.site_context(cs.tool_permitted(claims))
    normalized = cs.validate(data.config, **context)
    return current, normalized, context


def _settings_preview_hash(current: dict, normalized: dict, actor: str) -> str:
    import hashlib
    import json

    from .company_settings import digest

    return hashlib.sha256(json.dumps([current["digest"], current.get("version") or "", digest(normalized), actor]).encode()).hexdigest()


async def _require_company_read(claims: dict[str, object]) -> None:
    """本公司配置只给对本公司有原生读权的人看（同站别家公司的账号看不到）。"""
    if not await permits_target(claims, "Company", settings.erpnext_company, "read"):
        raise HTTPException(status_code=403, detail="无权查看本公司配置")


@router.get("/company-settings")
async def get_company_settings(claims: dict[str, object] = Depends(require_auth)):
    from . import company_settings as cs

    await _require_company_read(claims)
    try:
        current = await cs.read_company_settings()
    except (LedgerError, PrivateNoteOwnershipError) as exc:
        # 配置便笺这个账号读不到（还没建、别人建的私有便笺、或账本拒绝）：照实回“读不到”，不报 500（通用站首日真机，12-12）。
        if isinstance(exc, LedgerError) and exc.status_code not in (401, 403, 404, 417):
            raise
        return {"digest": cs.digest({}), "exists": False, "unreadable": True, "summary": cs.summary({})}
    owner = claims.get("role") == "admin" and claims.get("read_only") is False
    return {"digest": current["digest"], "exists": current["exists"], "summary": cs.summary(current["config"]),
            **({"config": current["config"]} if owner else {})}


@router.get("/company-settings/history")
async def get_company_settings_history(claims: dict[str, object] = Depends(require_auth)):
    from . import company_settings as cs

    _require_owner(claims)
    await _require_company_read(claims)
    return {"versions": await cs.history()}


@router.post("/company-settings/preview")
async def preview_company_settings(data: CompanySettingsIn, claims: dict[str, object] = Depends(require_auth)):
    """只读：校验、逐栏对比，给出采用时要带回的预演指纹。回退＝把历史版本的配置原样送来预演。"""
    from . import company_settings as cs

    actor = _require_owner(claims)
    await _require_company_read(claims)
    try:
        current, normalized, _ = await _validated(data, claims)
    except (cs.CompanySettingsError, ValueError) as exc:
        raise _settings_error(exc) from exc
    return {"diff": cs.diff(current["config"], normalized), "config": normalized, "base_digest": current["digest"],
            "new_digest": cs.digest(normalized), "preview_hash": _settings_preview_hash(current, normalized, actor)}


@router.post("/company-settings/adopt")
async def adopt_company_settings(data: CompanySettingsAdoptIn, claims: dict[str, object] = Depends(require_auth)):
    """本人点采用：服务身份按旧摘要保存并回读，再由本人会话在审批待办下记经办人、原因和前后摘要；后一步失败报未闭合。"""
    from backend.routers.auth import verified_session_client

    from . import company_settings as cs

    actor = _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="无权配置本公司")
    try:
        erp = await verified_session_client(claims)  # 先核本人会话还有效、权限没变（撤权即拒）
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    try:
        current, normalized, _ = await _validated(data, claims)
        if _settings_preview_hash(current, normalized, actor) != data.preview_hash:
            raise cs.CompanySettingsError("preview_changed", "和预演时的内容不一样，请重新预演")
        saved = await cs.save_company_settings(normalized, expected_digest=current["digest"])
        note = (f"公司配置已采用：经办人 {actor}；原因：{data.reason}；"
                f"摘要 {current['digest'][:12]} → {saved['digest'][:12]}")
        try:
            if normalized.get("approval_ref"):
                await erp.insert("Comment", dict(reference_doctype="ToDo", reference_name=normalized["approval_ref"],
                                                  comment_type="Comment", content=note))
            else:
                await erp.insert("ToDo", dict(allocated_to=claims.get("erpnext_user"), status="Closed",
                                               description=note))
            closed = True
        except Exception:  # noqa: BLE001  # 配置已存好，经办记录没记上：照实报未闭合，不回滚、不冒充
            closed = False
    except (cs.CompanySettingsError, ValueError) as exc:
        raise _settings_error(exc) from exc
    finally:
        await erp.close()
    return {"status": "adopted" if closed else "adopted_unclosed", "digest": saved["digest"],
            "summary": cs.summary(saved["config"]),
            **({} if closed else {"message": "配置已保存，但经办记录没记上，请在审批待办下补一句"})}


@router.post("/company-settings/trial-run")
async def trial_run_company_settings(data: TrialRunIn, claims: dict[str, object] = Depends(require_auth)):
    """同类已办旧单只读试跑：不给候选说明就按存下的读数核，给了就先报额度、点头才真重读；什么都不写。"""
    from backend.modules.platform.agent_runtime.public import trial_reread

    actor = _require_owner(claims)

    from backend.routers.auth import verified_session_client

    async def can_read(message) -> bool:
        return bool(message.name) and await permits_target(claims, "Communication", message.name, "read")

    async def open_erp():
        # 本人登录会话（接口钥匙不行）；读单试跑的取数全走这条，权限按本人。
        return await verified_session_client(claims)

    if claims.get("credential_kind") != "session":
        raise HTTPException(status_code=403, detail="请本人登录后试跑")
    try:
        return await trial_reread(message_ids=data.message_ids, actor=actor, can_read=can_read, open_erp=open_erp,
                                  instructions=data.instructions, confirm_token=data.confirm_token, sample=data.sample)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/wechat", response_model=SupervisorWechatBootstrapOut)
async def get_supervisor_wechat():
    payload = await get_wechat_bootstrap_payload()
    return SupervisorWechatBootstrapOut(**payload)


@router.get("/wechat/events", response_model=SupervisorWechatEventsOut)
async def get_supervisor_wechat_events(
    before_id: str | None = Query(default=None, max_length=140),
    limit: int = Query(default=50, ge=1, le=100),
    event_type: str | None = Query(default=None),
    recipient_name: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    date: str | None = Query(default=None),
):
    events, next_before_id = await list_wechat_events(
        before_id=before_id,
        limit=limit,
        event_type=event_type,
        recipient_name=recipient_name,
        severity=severity,
        date_text=date,
    )
    total = await count_wechat_events(
        event_type=event_type, recipient_name=recipient_name, severity=severity, date_text=date
    )
    return SupervisorWechatEventsOut(events=events, next_before_id=next_before_id, total=total)
