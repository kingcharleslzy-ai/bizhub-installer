"""Work queue, rule map and read-only change notifications."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import anyio
from sse_starlette.sse import EventSourceResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import SUMMARY, register_read_model
from backend.modules.platform.agent_attention.public import get_business_history_session
from backend.routers.auth import (
    ManagementRoutePolicy,
    authorize_management_permissions,
    require_auth,
    require_management_route_access,
)
from backend.schemas.dashboard import DashboardWorkQueue

router = APIRouter(prefix="/api", tags=["attention"])
# 重启后先给存着的上一份（#3693：每次发版重启后电脑端要等 5～14 秒现算）。
WORK_QUEUE_READ = register_read_model(
    "dashboard.work_queue", kind=SUMMARY,
    invalidated_by="本进程办完待办即作废；ERPNext 待办、评论、沟通变动后有人看时后台补算，至多半分钟一次",
    survives_restart=True, value_type=DashboardWorkQueue)
company_operations_router = APIRouter(
    prefix="/api/dashboard", tags=["dashboard"],
    dependencies=[Depends(require_management_route_access(
        ManagementRoutePolicy(("dashboard.read", "messages.review"), ("dashboard.write",))))],
)


@company_operations_router.get("/work-queue", response_model=DashboardWorkQueue)
async def work_queue(
    offset: int = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=200),
    # 单类别或 "+" 连接的多类别（如 business_anomaly+retained_attention）：
    # 多类别时按来源更新时间统一倒序做服务端分页。
    category: str | None = Query(
        None,
        pattern="^(business_anomaly|processing_blocked|retained_attention|progress)"
                r"(\+(business_anomaly|processing_blocked|retained_attention|progress))*$",
    ),
    requires_judgment: bool | None = None,
    item_key: str | None = Query(None, max_length=240),
    execution_status: str = Query("open", pattern="^(open|closed|all)$"),
    db: AsyncSession = Depends(get_business_history_session),
):
    """Return the read-only unified work queue for the dashboard and director advice."""

    # 值班台需要当前待办及待审，按登录权限在共用读口筛选。
    from backend.kernel.runtime.public import read_summary
    from backend.modules.platform.agent_attention.public import allowed_read_modules, read_work_queue
    from backend.routers.auth import current_authenticated_actor, current_management_permissions

    allowed = allowed_read_modules()

    async def compute(session):
        return await read_work_queue(session, offset=offset, limit=limit, allowed_modules=allowed,
                                     category=category, requires_judgment=requires_judgment, item_key=item_key,
                                     execution_status=execution_status)

    if item_key:
        # 办事前按事项号核对：现场核对，每次现读。
        return await compute(db)
    # 给人看的队列（导航角标、值班台、消息页轮询）：先给最近算好的一份，后台补算。
    key = (current_authenticated_actor(), current_management_permissions(), allowed, offset, limit, category,
           requires_judgment, execution_status)
    from .control_room import erpnext_change_marker

    return await read_summary(WORK_QUEUE_READ, key, compute, db=db, marker=erpnext_change_marker())


def _can_read(claims: dict[str, object]) -> Callable[[str], bool]:
    def can_read(permission: str) -> bool:
        try:
            authorize_management_permissions(claims, permission)
        except HTTPException:
            return False
        return True

    return can_read


@router.get("/attention/rule-map")
async def get_attention_rule_map(claims: dict[str, object] = Depends(require_auth)) -> dict[str, object]:
    """The rule map page: the rules in force, read straight from their four homes (see ``rule_map_view``)."""

    from .rule_map_view import build_rule_map

    return await build_rule_map(can_read=_can_read(claims))


@router.get("/attention/version")
async def get_attention_version(
    claims: dict[str, object] = Depends(require_auth),
    db: AsyncSession = Depends(get_business_history_session),
) -> dict[str, object]:
    """Polling fallback for the stream: the list's content version."""

    from backend.modules.platform.agent_attention.public import (
        attention_stream_version,
    )

    return {
        "contract": "attention.version.v1",
        "version": await attention_stream_version(db),
    }


@router.get("/attention/stream")
async def get_attention_stream(
    request: Request,
    claims: dict[str, object] = Depends(require_auth),
) -> EventSourceResponse:
    """Server-sent events: one ``attention_changed`` chunk per version move."""

    from backend.modules.platform.agent_attention.public import (
        attention_stream_events,
    )

    shutdown_event = anyio.Event()

    async def encoded_events():
        # The existing generator emits complete SSE frames. Bytes preserve retry,
        # event names and heartbeat framing rather than serializing them as data.
        async for event in attention_stream_events(
            is_disconnected=request.is_disconnected,
            shutdown_event=shutdown_event,
        ):
            yield event.encode("utf-8")

    return EventSourceResponse(
        encoded_events(),
        shutdown_event=shutdown_event,
        # Only this pure read subscription may be cancelled after the existing
        # SQLite busy timeout. Owner/chat response tasks are never enrolled.
        shutdown_grace_period=30,
        ping=20,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/data-versions")
async def get_data_versions(
    claims: dict[str, object] = Depends(require_auth),
    db: AsyncSession = Depends(get_business_history_session),
) -> dict[str, object]:
    """Management-only polling of the committed global business revision."""
    from backend.modules.platform.agent_attention.public import read_business_data_version

    return await read_business_data_version(db)
