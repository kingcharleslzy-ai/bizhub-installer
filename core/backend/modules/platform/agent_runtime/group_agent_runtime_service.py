from __future__ import annotations

import asyncio
import inspect
import json
import re
import logging
import random
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Sequence
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import decode_comment_payload
from backend.kernel.runtime.public import business_iso, business_now, utc_time
from backend.timeutils import utc_now
from backend.modules.platform.evidence.public import resolve_live_media_path_async
from backend.modules.platform.agent_runtime.local_image_normalize_service import pick_best_agent_image_source_async
from .original_source_read import (
    SourceMessage,
    list_messages_on_dates,
    list_source_messages,
    save_parse_state,
)
from .parse_failure_record import ParseAttempt
from .source_cluster_store import inventory_waiting_clusters, list_clusters


BusinessDateResolver = Callable[[SourceMessage], str | None]
RunnerFactory = Callable[..., Awaitable[dict[str, Any]]]
logger = logging.getLogger(__name__)

IMAGE_CHAIN_ERROR_TYPES = {
    "known_limitation_missing_image_data": "missing_image_data",
    "unknown": "unknown_result",
}
IMAGE_CHAIN_WARNING_TYPES = {
    "known_limitation_thumbnail_expired": "thumbnail_only",
}
IMAGE_CHAIN_ISSUE_LABELS = {
    "parse_failed": "解析失败",
    "missing_image_data": "缺少图片数据",
    "unknown_result": "agent 未返回正式结果",
    "thumbnail_only": "只拿到缩略图",
}


SEMANTIC_GROUP_AGENT_OWNER = "business_agent_semantic_runtime.v1"


@dataclass(frozen=True)
class GroupAgentRuntimeSpec:
    name: str
    label: str
    owner: str
    group_names: tuple[str, ...]
    queue_parsed_type: str
    pending_parse_status: str
    consumer_interval_seconds: int
    consumer_lock: asyncio.Lock
    queue_quiet_seconds: int = 0


@dataclass
class GroupAgentBackoffState:
    consecutive_failures: int = 0
    failure_category: str | None = None
    first_failed_at: datetime | None = None
    next_retry_at: datetime | None = None
    last_error: str | None = None
    last_failed_at: datetime | None = None
    circuit_opened_at: datetime | None = None
    last_success_at: datetime | None = None


_BACKOFF_STATES: dict[str, GroupAgentBackoffState] = {}
MODEL_RETRYABLE_FAILURE_CATEGORIES = frozenset(
    {
        "model_auth_unavailable",
        "model_overloaded",
        "model_rate_limited",
        "model_transport",
    }
)


def _runner_accepts_param(runner: RunnerFactory, name: str, *, default: bool = True) -> bool:
    try:
        parameters = inspect.signature(runner).parameters.values()
    except (TypeError, ValueError):
        return default
    return any(
        parameter.name == name or parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _runner_accepts_bundle_name(runner: RunnerFactory) -> bool:
    return _runner_accepts_param(runner, "bundle_name", default=True)


async def execute_semantic_source_clusters(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    runner: RunnerFactory,
    business_date: str | None,
    runner_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run semantic discovery without acquiring the retired date claim.

    Business date is only a bounded discovery partition.  Each actual work
    unit is persisted and atomically leased by its read batch (读单批次)
    inside the semantic runner.
    """

    kwargs: dict[str, Any] = {
        key: value for key, value in (runner_kwargs or {}).items() if value is not None
    }
    kwargs["db"] = db
    if business_date is not None:
        kwargs["business_date"] = business_date
    # 不带日期的恢复（review_id / source_cluster_row_id）不给默认产物目录：由 runner 解析出
    # 业务日期后按 <role>-<日期> 命名，避免不同恢复共用一个目录、互相覆盖证据。
    if business_date is not None and _runner_accepts_bundle_name(runner) and not kwargs.get("bundle_name"):
        kwargs["bundle_name"] = f"{spec.name}-semantic-{business_date}"
    result = dict(await runner(**kwargs))
    result["agent_claim"] = {
        "status": "source_cluster_owned",
        "date_claim_used": False,
    }
    return result


async def run_group_agent_business_date(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    runner: RunnerFactory,
    business_date: str | None,
    runner_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """网页 run-date、定时任务与 MCP 跑某一天的唯一入口，三处共用同一把占位。

    占位是读单批次（SourceCluster）原子认领（runner 内按批次认领、带租约），同一批次
    不会被并发的两次运行各做一遍。调用方不自选锁；只支持语义读单程序。
    """

    if spec.owner != SEMANTIC_GROUP_AGENT_OWNER:
        raise RuntimeError(f"unsupported_group_agent_runtime_owner:{spec.owner}")
    return await execute_semantic_source_clusters(
        db=db, spec=spec, runner=runner, business_date=business_date, runner_kwargs=runner_kwargs,
    )


def _runtime_state_key(spec_or_name: GroupAgentRuntimeSpec | str) -> str:
    if isinstance(spec_or_name, GroupAgentRuntimeSpec):
        return spec_or_name.name
    return str(spec_or_name)


def _backoff_state_for(spec_or_name: GroupAgentRuntimeSpec | str) -> GroupAgentBackoffState:
    key = _runtime_state_key(spec_or_name)
    state = _BACKOFF_STATES.get(key)
    if state is None:
        state = GroupAgentBackoffState()
        _BACKOFF_STATES[key] = state
    return state


def classify_group_agent_failure(exc: BaseException) -> str:
    explicit_category = str(getattr(exc, "category", "") or "").strip()
    if explicit_category in MODEL_RETRYABLE_FAILURE_CATEGORIES:
        return explicit_category
    if explicit_category:
        return "runtime_hard_failure"
    detail = str(exc or "").lower()
    if "auth_unavailable" in detail or "no auth available" in detail:
        return "model_auth_unavailable"
    if "server_is_overloaded" in detail or "overloaded" in detail:
        return "model_overloaded"
    if "429" in detail or "rate_limit" in detail or "rate limit" in detail:
        return "model_rate_limited"
    if any(
        token in detail
        for token in (
            "cliproxyapi http 502",
            "cliproxyapi http 503",
            "cliproxyapi http 504",
            "transport failed",
            "connecterror",
            "connecttimeout",
            "readtimeout",
            "timed out",
            "timeout",
        )
    ):
        return "model_transport"
    return "runtime_hard_failure"


async def load_group_agent_backoff_state(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
) -> GroupAgentBackoffState:
    """群读单的退避和熔断状态只在进程内存里（重启后从零开始退避），不再存表。"""
    return _backoff_state_for(spec)


async def persist_group_agent_backoff_state(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    state: GroupAgentBackoffState,
) -> None:
    """退避状态放进程内存：``_mark_group_agent_*`` 已改好内存里那份，这里只认它。"""
    _BACKOFF_STATES[spec.name] = state


DUTY_DESK_CONSUMER_AGENT_NAME = "duty_desk_consumer"
# 值班台心跳记在值班台自己那条待办上的一条评论里（照值班台评论的隐藏标记写法），只留最新一条：
# 每次心跳改写这一条。待办建成“已关”，不进值班台任务板。
DUTY_DESK_HEARTBEAT_TODO_KEY = "duty:desk:consumer-heartbeat"
DUTY_DESK_HEARTBEAT_TAG = "consumer_heartbeat"
_DUTY_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')


class DutyDeskHeartbeatUnavailable(RuntimeError):
    """ERPNext 读写不通，值班台心跳记不上或读不到。"""


def _duty_ledger(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


async def _duty_heartbeat_call(work):
    """值班台心跳一律用值班台那把钥匙读写（同值班台待办）。"""
    from backend.kernel.runtime.public import acting_agent

    errors = (_duty_ledger("LedgerError"), _duty_ledger("LedgerUnavailable"))
    try:
        if settings.generic_runtime:
            from backend.architecture.profile_registry import get_runtime_registry
            erp = get_runtime_registry().resolve_capability("platform.message_operations.composition", "task_client")()
        else:
            with acting_agent("duty_desk"):
                erp = _duty_ledger("ErpClient").from_settings()
        try:
            if settings.generic_runtime and await erp.read_method_get("frappe.auth.get_logged_user") != settings.erpnext_duty_task_user:
                raise PermissionError("任务身份不符")
            return await work(erp)
        finally:
            await erp.close()
    except errors as exc:
        raise DutyDeskHeartbeatUnavailable(f"ERPNext 值班台心跳读写不通：{exc}") from exc


def _heartbeat_instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=None) if instant.tzinfo is None else instant.astimezone(timezone.utc).replace(tzinfo=None)


async def _latest_heartbeat(erp: Any, job: str = DUTY_DESK_CONSUMER_AGENT_NAME) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    name = await _heartbeat_todo_name(erp)
    if not name:
        return None, {}
    filters = {"reference_doctype": "ToDo", "reference_name": name, "comment_type": "Comment"}
    if settings.generic_runtime:
        filters["owner"] = settings.erpnext_duty_task_user
    else:
        filters["content"] = ["like", f'%data-bizhub-duty-tag="{DUTY_DESK_HEARTBEAT_TAG}"%']
    rows = await erp.read_method("frappe.client.get_list", doctype="Comment", fields=["name", "content", "creation"],
                                 filters=filters, order_by="creation desc, name desc", limit_page_length=20)
    for row in rows:
        match = _DUTY_MARK.search(str(row.get("content") or ""))
        if not match:
            continue
        try:
            meta = decode_comment_payload(match.group(1))
        except ValueError:
            continue
        # 一项本机定时任务一条心跳评论；早先只有值班台那条，不带 job。
        if (isinstance(meta, dict) and meta.get("t") == DUTY_DESK_HEARTBEAT_TAG
                and meta.get("job", DUTY_DESK_CONSUMER_AGENT_NAME) == job):
            return row, meta
    return None, {}


# 本机（Mac）定时任务的心跳：值班台每 2 分钟，交开发转议题、修复工每小时（所有者 12-06：Mac 关机、断网、登录失效都要报出来）。
HEARTBEAT_JOB_LABELS = {DUTY_DESK_CONSUMER_AGENT_NAME: "值班台", "dev_handoffs": "交开发转议题", "private_fix": "修复工", "generic_reader": "通用读单"}


def _heartbeat_body(state: dict[str, Any], text: str, job: str = DUTY_DESK_CONSUMER_AGENT_NAME) -> str:
    from html import escape

    extra = {} if job == DUTY_DESK_CONSUMER_AGENT_NAME else {"job": job}
    payload = escape(json.dumps({"t": DUTY_DESK_HEARTBEAT_TAG, "id": uuid4().hex, "at": utc_now().isoformat(),
                                 **extra, **state}, ensure_ascii=False), quote=True)
    return (f'<p data-bizhub-duty-tag="{DUTY_DESK_HEARTBEAT_TAG}" data-bizhub-duty="{payload}">'
            f"{HEARTBEAT_JOB_LABELS.get(job, job)}心跳：{escape(text)}</p>")


async def _heartbeat_todo(erp: Any) -> str | None:
    if settings.generic_runtime:
        filters = {"allocated_to": settings.erpnext_duty_task_user, "bizhub_todo_key": DUTY_DESK_HEARTBEAT_TODO_KEY}
        rows = await erp.read_method("frappe.client.get_list", doctype="ToDo", fields=["name"],
                                     filters=filters, limit_page_length=1)
        if rows:
            return rows[0]["name"]
        todo = await erp.insert("ToDo", dict(filters, status="Closed", description="后台任务心跳"))
        return todo["name"]
    rows = await erp.list("ToDo", fields=["name"], filters=[["bizhub_todo_key", "=", DUTY_DESK_HEARTBEAT_TODO_KEY]],
                          order_by="creation asc, name asc", live=True)
    if rows:
        return str(rows[0]["name"])
    role = str(settings.erpnext_duty_desk_role or "").strip()
    await erp.apply([{"op": "sync_todos", "scope": "duty", "roles": [role] if role else [],
                      "keys": [DUTY_DESK_HEARTBEAT_TODO_KEY], "reopen_closed": False,
                      "items": [{"key": DUTY_DESK_HEARTBEAT_TODO_KEY, "status": "Closed",
                                 "description": "值班台心跳（程序自己记的，不用处理）"}]}])
    rows = await erp.list("ToDo", fields=["name"], filters=[["bizhub_todo_key", "=", DUTY_DESK_HEARTBEAT_TODO_KEY]],
                          order_by="creation asc, name asc", live=True)
    return str(rows[0]["name"]) if rows else None


async def read_duty_desk_consumer_heartbeat(job: str = DUTY_DESK_CONSUMER_AGENT_NAME) -> dict[str, Any] | None:
    """值班台（或 ``job`` 那项本机定时任务）最近一次心跳（服务器时刻，世界时、不带时区）；从没记过是 None。"""

    async def read(erp: Any) -> dict[str, Any] | None:
        row, meta = await _latest_heartbeat(erp, job)
        if row is None:
            return None
        return {
            "agent_name": job,
            "consecutive_failures": max(0, int(meta.get("consecutive_failures") or 0)),
            "failure_category": meta.get("failure_category") or None,
            "first_failed_at": _heartbeat_instant(meta.get("first_failed_at")),
            "last_success_at": _heartbeat_instant(meta.get("last_success_at")),
            "last_failed_at": _heartbeat_instant(meta.get("last_failed_at")),
            "last_error": meta.get("last_error") or None,
            "updated_at": _heartbeat_instant(meta.get("at")),
        }

    return await _duty_heartbeat_call(read)


async def read_job_heartbeats() -> dict[str, dict[str, Any]]:
    """各项本机定时任务最近一次心跳，一次查回（键是 job；值同 ``read_duty_desk_consumer_heartbeat``）。"""

    async def read(erp: Any) -> dict[str, dict[str, Any]]:
        rows = await erp.list("Comment", fields=["name", "content", "creation"], filters=[
            ["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
            ["content", "like", f'%data-bizhub-duty-tag="{DUTY_DESK_HEARTBEAT_TAG}"%']],
            order_by="creation desc, name desc", live=True)
        beats: dict[str, dict[str, Any]] = {}
        for row in rows:
            match = _DUTY_MARK.search(str(row.get("content") or ""))
            try:
                meta = decode_comment_payload(match.group(1)) if match else None
            except ValueError:
                continue
            if not isinstance(meta, dict) or meta.get("t") != DUTY_DESK_HEARTBEAT_TAG:
                continue
            job = str(meta.get("job") or DUTY_DESK_CONSUMER_AGENT_NAME)
            beats.setdefault(job, {
                "agent_name": job,
                "consecutive_failures": max(0, int(meta.get("consecutive_failures") or 0)),
                "last_success_at": _heartbeat_instant(meta.get("last_success_at")),
                "updated_at": _heartbeat_instant(meta.get("at")),
            })
        return beats

    return await _duty_heartbeat_call(read)


async def record_duty_desk_consumer_heartbeat(
    db: AsyncSession,
    *,
    succeeded: bool,
    failure_category: str | None = None,
    error: str | None = None,
    job: str = DUTY_DESK_CONSUMER_AGENT_NAME,
) -> dict[str, Any]:
    """Record one Mac duty-desk discovery cycle as the duty desk's heartbeat comment.

    Times come from this server, never from the reporting Mac. A failed cycle
    never refreshes ``last_success_at``. The comment is rewritten in place
    (only the latest heartbeat is kept); ``db`` is unused.
    """

    now = utc_now()

    if job not in HEARTBEAT_JOB_LABELS:
        raise ValueError(f"job 只能是 {sorted(HEARTBEAT_JOB_LABELS)} 之一")

    async def write(erp: Any) -> dict[str, Any]:
        row, meta = await _latest_heartbeat(erp, job)
        state = {key: meta.get(key) for key in (
            "consecutive_failures", "failure_category", "first_failed_at", "last_success_at", "last_failed_at",
            "last_error")}
        failures = max(0, int(state.get("consecutive_failures") or 0))
        if succeeded:
            state.update(consecutive_failures=0, failure_category=None, first_failed_at=None, last_error=None,
                         last_success_at=now.isoformat())
            text = "这一轮正常"
        else:
            if not failures:
                state["first_failed_at"] = now.isoformat()
            state.update(consecutive_failures=failures + 1,
                         failure_category=str(failure_category or "discovery_failed")[:40],
                         last_failed_at=now.isoformat(), last_error=str(error or "")[:1000] or None)
            text = f"连续第 {failures + 1} 轮出错（{state['failure_category']}）"
        content = _heartbeat_body(state, text, job)
        if row is not None:
            await erp.update("Comment", str(row["name"]), {"content": content})
        else:
            todo = await _heartbeat_todo(erp)
            if todo is None:
                raise DutyDeskHeartbeatUnavailable("值班台心跳没有待办可挂（值班台角色下没有在用的账号）")
            if settings.generic_runtime:
                await erp.insert("Comment", dict(reference_doctype="ToDo", reference_name=todo,
                                                  comment_type="Comment", content=content))
            else:
                await erp.apply([{"op": "comment", "doctype": "ToDo", "name": todo, "note": content}])
        if settings.generic_runtime:
            _, saved = await _latest_heartbeat(erp, job)
            if not saved or saved.get("last_success_at") != state["last_success_at"] or saved.get("consecutive_failures") != state["consecutive_failures"]:
                raise DutyDeskHeartbeatUnavailable("本轮心跳未回读")
        return {
            "agent_name": job,
            "succeeded": succeeded,
            "consecutive_failures": state["consecutive_failures"],
            "recorded_at": now.isoformat(),
        }

    return await _duty_heartbeat_call(write)


# 暂停或恢复值班（三方合议 6.3“总管怎样查看和调度”）：目标状态和真实签发人记在值班心跳那条待办下的一条控制评论里，
# 和心跳一样只留一条、原地改写，最近几次改动留在评论里。只有后台用值班钥匙写（签发人是服务端核过的登录人），
# 通用值班调度每次领新件前读它；读不到就按暂停处理（fail-closed），不删任务、不杀进程、在途的照常收尾。
DUTY_CONTROL_TAG = "duty_control"
DUTY_CONTROL_STATES = ("running", "paused")
_DUTY_CONTROL_HISTORY = 10


def _control_version(meta: Mapping[str, Any]) -> str:
    import hashlib

    basis = {key: meta.get(key) for key in ("state", "signer", "at", "reason")}
    return hashlib.sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16] if meta else "none"


async def _latest_control(erp: Any) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    todo = await _heartbeat_todo_name(erp)
    if todo is None:
        return None, {}
    rows = await erp.read_method("frappe.client.get_list", doctype="Comment", fields=["name", "content", "owner"],
                                 filters={"reference_doctype": "ToDo", "reference_name": todo, "comment_type": "Comment",
                                          # 作者在查询里就限定成值班钥匙：别人仿写的再多也挤不掉真正那条。
                                          "owner": settings.erpnext_duty_task_user,
                                          "content": ["like", f'%data-bizhub-duty-tag="{DUTY_CONTROL_TAG}"%']},
                                 order_by="creation desc", limit_page_length=5)
    for row in rows:
        match = _DUTY_MARK.search(str(row.get("content") or ""))
        try:
            meta = decode_comment_payload(match.group(1)) if match else None
        except ValueError:
            continue
        # 只认后台用值班钥匙写的那条：别人在待办下仿写的标记不算数。
        if (isinstance(meta, dict) and meta.get("t") == DUTY_CONTROL_TAG
                and row.get("owner") == settings.erpnext_duty_task_user and meta.get("state") in DUTY_CONTROL_STATES):
            return row, meta
    if rows:
        # 有值班钥匙写的开关记录却一条都认不出：照读不到处理（调用方停领新件），不当成“照常”。
        raise DutyDeskHeartbeatUnavailable("值班开关记录认不出")
    return None, {}


async def _heartbeat_todo_name(erp: Any) -> str | None:
    filters = {"bizhub_todo_key": DUTY_DESK_HEARTBEAT_TODO_KEY}
    if settings.generic_runtime:
        filters["allocated_to"] = settings.erpnext_duty_task_user
    rows = await erp.read_method("frappe.client.get_list", doctype="ToDo", fields=["name"],
                                 filters=filters, order_by="creation asc, name asc", limit_page_length=1)
    return str(rows[0]["name"]) if rows else None


async def read_duty_control() -> dict[str, Any]:
    """值班现在该不该领新件：``{state, signer, at, reason, version, recorded}``。从没记过算“照常”。

    只在通用档案下有意义（企业档案的 7×24 单消费者不读它）；读不通照实抛 ``DutyDeskHeartbeatUnavailable``，由调用方按暂停处理。"""

    async def read(erp: Any) -> dict[str, Any]:
        _, meta = await _latest_control(erp)
        return {"state": meta.get("state") or "running", "signer": meta.get("signer"), "at": meta.get("at"),
                "reason": meta.get("reason"), "version": _control_version(meta), "recorded": bool(meta)}

    if not settings.generic_runtime:
        raise DutyDeskHeartbeatUnavailable("本档案的值班不经这里暂停")
    return await _duty_heartbeat_call(read)


async def write_duty_control(*, state: str, signer: str, reason: str, expected_version: str) -> dict[str, Any]:
    """记一次暂停或恢复：先核记录没被别人改过（``expected_version``），写完回读。签发人由调用方取服务端核过的登录人。"""

    if state not in DUTY_CONTROL_STATES:
        raise ValueError("只能暂停或恢复")
    clean_signer = str(signer or "").strip()[:140]
    if not clean_signer:
        raise PermissionError("没有核过的签发人")
    if not settings.generic_runtime:
        raise DutyDeskHeartbeatUnavailable("本档案的值班不经这里暂停")

    async def write(erp: Any) -> dict[str, Any]:
        from html import escape

        row, meta = await _latest_control(erp)
        if _control_version(meta) != expected_version:
            raise ValueError("值班开关刚被改过，请刷新后再确认")
        at = utc_now().isoformat()
        history = [{key: meta.get(key) for key in ("state", "signer", "at", "reason")}, *(meta.get("history") or [])] if meta else []
        payload = {"t": DUTY_CONTROL_TAG, "state": state, "signer": clean_signer, "at": at,
                   "reason": str(reason or "").strip()[:500], "history": history[:_DUTY_CONTROL_HISTORY]}
        text = f"值班{'暂停领新件' if state == 'paused' else '恢复领件'}（{clean_signer}）"
        content = (f'<p data-bizhub-duty-tag="{DUTY_CONTROL_TAG}" '
                   f'data-bizhub-duty="{escape(json.dumps(payload, ensure_ascii=False), quote=True)}">{escape(text)}</p>')
        if row is not None:
            await erp.update("Comment", str(row["name"]), {"content": content})
        else:
            todo = await _heartbeat_todo(erp)
            if todo is None:
                raise DutyDeskHeartbeatUnavailable("值班控制没有待办可挂")
            await erp.insert("Comment", dict(reference_doctype="ToDo", reference_name=todo,
                                              comment_type="Comment", content=content))
        _, saved = await _latest_control(erp)
        if saved.get("state") != state or saved.get("at") != at:
            raise DutyDeskHeartbeatUnavailable("值班开关未回读")
        return {"state": state, "signer": clean_signer, "at": at, "version": _control_version(saved)}

    async with _DUTY_CONTROL_LOCK:  # 本进程里两人同时确认：先核版本再写，第二个必然看到版本变了
        return await _duty_heartbeat_call(write)


_DUTY_CONTROL_LOCK = asyncio.Lock()


async def group_agent_backoff_snapshot(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
) -> dict[str, Any]:
    """Return the durable retry state without consuming queue work."""

    await load_group_agent_backoff_state(db=db, spec=spec)
    payload = _backoff_payload(spec)
    next_retry_at = _backoff_state_for(spec).next_retry_at
    payload["retry_after_seconds"] = (
        max(0.0, (next_retry_at - utc_now()).total_seconds())
        if next_retry_at is not None
        else 0.0
    )
    return payload


async def record_group_agent_attempt(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    error: BaseException | None,
) -> dict[str, Any]:
    """Persist one success/failure for any role using the shared policy."""

    state = (
        _mark_group_agent_success(spec)
        if error is None
        else _mark_group_agent_failure(spec, error)
    )
    await persist_group_agent_backoff_state(
        db=db,
        spec=spec,
        state=state,
    )
    return await group_agent_backoff_snapshot(db=db, spec=spec)


def _backoff_delay_seconds(failure_count: int) -> int:
    base_seconds = max(1, int(settings.group_agent_backoff_base_seconds))
    max_seconds = max(base_seconds, int(settings.group_agent_backoff_max_seconds))
    multiplier = 2 ** max(0, int(failure_count) - 1)
    ceiling = min(max_seconds, base_seconds * multiplier)
    jitter_ratio = max(
        0.0,
        min(1.0, float(settings.group_agent_backoff_jitter_ratio or 0.0)),
    )
    floor = max(
        base_seconds,
        int(round(ceiling * (1.0 - jitter_ratio))),
    )
    return random.randint(floor, ceiling)


def _circuit_open_failure_threshold() -> int:
    return max(1, int(settings.group_agent_circuit_open_failures))


def _is_backoff_active(state: GroupAgentBackoffState, now: datetime | None = None) -> bool:
    if state.next_retry_at is None:
        return False
    now = now or utc_now()
    return now < state.next_retry_at


def _mark_group_agent_success(spec: GroupAgentRuntimeSpec) -> GroupAgentBackoffState:
    state = _backoff_state_for(spec)
    state.consecutive_failures = 0
    state.failure_category = None
    state.first_failed_at = None
    state.next_retry_at = None
    state.last_error = None
    state.last_failed_at = None
    state.circuit_opened_at = None
    state.last_success_at = utc_now()
    return state


def _mark_group_agent_failure(spec: GroupAgentRuntimeSpec, exc: BaseException) -> GroupAgentBackoffState:
    state = _backoff_state_for(spec)
    state.consecutive_failures += 1
    now = utc_now()
    if state.first_failed_at is None:
        state.first_failed_at = now
    state.failure_category = classify_group_agent_failure(exc)
    state.last_failed_at = now
    state.last_error = str(exc)[:500]
    state.next_retry_at = now + timedelta(seconds=_backoff_delay_seconds(state.consecutive_failures))
    if state.consecutive_failures >= _circuit_open_failure_threshold() and state.circuit_opened_at is None:
        state.circuit_opened_at = now
    return state


def _backoff_payload(spec: GroupAgentRuntimeSpec) -> dict[str, Any]:
    state = _backoff_state_for(spec)
    now = utc_now()
    failure_duration_seconds = (
        max(0.0, (now - state.first_failed_at).total_seconds())
        if state.first_failed_at is not None
        else 0.0
    )
    model_retryable = state.failure_category in MODEL_RETRYABLE_FAILURE_CATEGORIES
    model_alert_after_seconds = max(
        60,
        int(settings.group_agent_model_alert_after_seconds),
    )
    alert_eligible = bool(
        state.consecutive_failures
        and (
            not model_retryable
            or failure_duration_seconds >= model_alert_after_seconds
        )
    )
    return {
        "consecutive_failures": state.consecutive_failures,
        "failure_category": state.failure_category,
        "first_failed_at": business_iso(state.first_failed_at, naive="utc"),
        "next_retry_at": business_iso(state.next_retry_at, naive="utc"),
        "last_error": state.last_error,
        "last_failed_at": business_iso(state.last_failed_at, naive="utc"),
        "last_success_at": business_iso(state.last_success_at, naive="utc"),
        "failure_duration_seconds": round(failure_duration_seconds, 1),
        "model_retryable": model_retryable,
        "model_alert_after_seconds": model_alert_after_seconds,
        "alert_eligible": alert_eligible,
        "circuit_open": state.consecutive_failures >= _circuit_open_failure_threshold(),
        "circuit_opened_at": business_iso(state.circuit_opened_at, naive="utc"),
        "backoff_active": _is_backoff_active(state, now),
    }


def parse_group_agent_json_blob(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _collect_group_agent_image_candidates(message: SourceMessage) -> list[str | None]:
    candidates: list[str | None] = []
    payload = parse_group_agent_json_blob(message.parsed_data_json)
    local_path = str(payload.get("local_path") or "").strip()
    if local_path:
        candidates.append(local_path)
    raw_paths = message.image_paths_json
    if raw_paths:
        try:
            parsed = json.loads(raw_paths)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = []
        if isinstance(parsed, list):
            candidates.extend(str(item or "").strip() for item in parsed if str(item or "").strip())
    return candidates


async def load_group_agent_primary_local_path_async(message: SourceMessage) -> str | None:
    candidates = _collect_group_agent_image_candidates(message)
    resolved_live_path = await resolve_live_media_path_async([str(item) for item in candidates if str(item or "").strip()])
    if resolved_live_path is not None:
        candidates.append(str(resolved_live_path))
    return await pick_best_agent_image_source_async(candidates)


def build_group_agent_queue_payload(
    *,
    queue_parsed_type: str,
    business_date: str | None,
    local_path: str | None,
    image_format: str | None,
    image_tier: str | None,
    source_message_id: str | None,
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "kind": queue_parsed_type,
        "business_date": business_date,
        "local_path": local_path,
        "image_format": image_format,
        "image_tier": image_tier,
        "queued_at": utc_now().isoformat(),
        "source_message_id": source_message_id,
    }
    if extra_payload:
        payload.update(extra_payload)
    return payload


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


_TARGETED_REPROCESS_QUEUE_REASONS = frozenset({
    "business_agent_semantic_persisted_cluster_reprocess",
    "business_agent_semantic_source_set_reprocess",
    "deterministic_trivial_acknowledgement_recovery",
})


def _is_targeted_reprocess_message(message: SourceMessage) -> bool:
    """已锁定批次范围的重排消息不必陪新消息静默合并窗口（#4161 / #4210）：
    含带有效 reprocess_audit（duty-board、owner_via_agent:*、company-agent-orchestrator、runtime 等）
    的持久化批次/指定来源重排，以及撤回后同批重排（source_recall_cluster_reprocess）。"""

    payload = parse_group_agent_json_blob(message.parsed_data_json)
    queue_reason = str(payload.get("queue_reason") or "").strip()
    if queue_reason == "source_recall_cluster_reprocess":
        return True
    if queue_reason not in _TARGETED_REPROCESS_QUEUE_REASONS:
        return False
    audit = payload.get("reprocess_audit")
    return isinstance(audit, dict) and bool(str(audit.get("actor") or "").strip())


def _quiet_stream_key(message: SourceMessage, business_date: str) -> tuple[str, str, str]:
    """静默合并计时键，与 cluster_semantic_messages 的切簇边界严格一致（#4210）：
    不同群或不同发送人的消息绝不拼进同一簇，因此各自独立计算静默期，互不饿死。"""
    return (
        business_date,
        str(message.group_name or ""),
        str(message.sender or ""),
    )


def _resolve_queue_time(message: SourceMessage) -> datetime | None:
    payload = parse_group_agent_json_blob(message.parsed_data_json)
    queued_at = _parse_iso_datetime(payload.get("queued_at"))
    if queued_at is not None:
        return queued_at
    if message.collected_at is not None:
        return message.collected_at
    # 这里比的都是世界时；消息时间是北京时间，兜底时先换（#3880）。
    return utc_time(message.wechat_timestamp)


async def queue_group_agent_message(
    *,
    message: SourceMessage,
    db: AsyncSession,
    parser_version: str,
    queue_parsed_type: str,
    pending_parse_status: str,
    payload: dict[str, Any],
    confidence: float = 1.0,
) -> ParseAttempt:
    raw_json = json.dumps(payload, ensure_ascii=False)
    # 排进读单队列算成功的读单尝试：成功的不再记，只把这次的结果交回调用方。
    task = ParseAttempt(
        wechat_message_id=message.id,
        parser_version=parser_version,
        status="success",
        raw_output_json=raw_json,
        parsed_type=queue_parsed_type,
        parsed_data_json=raw_json,
        confidence=confidence,
    )
    await save_parse_state(
        message,
        pending_parse_status,
        parsed_type=queue_parsed_type,
        parsed_data_json=raw_json,
        parse_confidence=confidence,
    )
    return task


async def _pending_queue_messages(db: AsyncSession, spec: GroupAgentRuntimeSpec) -> list[SourceMessage]:
    """这个读单程序排队待读的群消息（读单状态、群名交给消息口，读出的类型在这里筛），按消息时间、消息号排。"""
    return [
        message
        for message in await list_source_messages(
            db, groups=spec.group_names, states=(spec.pending_parse_status,),
        )
        if message.parsed_type == spec.queue_parsed_type and message.wechat_timestamp is not None
    ]


# 各读单岗上次把“被替换批次的成员”重算到的时刻（世界时）。进程刚起来或上次没算成时空着，下一轮补近一天：
# 替换多发生在发布重启前后，替换完、重算前进程没了，或替换后重算断线，都还能补上。
_RESTATED_SUPERSEDED_SINCE: dict[str, datetime] = {}


async def _pending_group_agent_dispatch_plan(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    business_date_resolver: BusinessDateResolver,
) -> list[tuple[str, list[int] | None]]:
    from .agent_runtime_bindings import GENERIC_READER
    if settings.generic_runtime and spec.name == GENERIC_READER:
        # 通用岗按收件逐件交给只读模型。不能把同天不同人的原件拼成一个上下文。
        from .original_source_read import source_message_store
        store = source_message_store()
        pending = await store.list_messages(groups=spec.group_names, states=[spec.pending_parse_status],
                                             parsed_type=spec.queue_parsed_type, limit=50)
        return [(day, [row.id]) for row in pending if store.ready_for_reader(row)
                and (day := business_date_resolver(row))]
    promotion_dates: list[str] = []
    reactivation_dates: list[str] = []
    if spec.owner == SEMANTIC_GROUP_AGENT_OWNER:
        from .business_agent_decision_v2_service import (
            business_agent_decision_mode,
        )
        from .business_agent_registry import runtime_fingerprint
        from backend.modules.platform.agent_runtime.public import semantic_sdk_runtime
        from .business_agent_source_cluster_service import (
            supersede_stale_unfinished_source_clusters,
        )

        from .original_source_read import source_message_store
        from .simple_reader import simple_reader_fingerprint

        sdk = semantic_sdk_runtime()
        reader_fingerprint = simple_reader_fingerprint(spec.label)
        since = _RESTATED_SUPERSEDED_SINCE.pop(spec.label, None)
        swept_at = utc_now()
        if await supersede_stale_unfinished_source_clusters(
            db,
            agent_name=spec.label,
            runtime_fingerprint=runtime_fingerprint(),
            additional_inference_fingerprints=(reader_fingerprint,),
        ) or since is None:
            # 批次被替换后，它的群消息按唯一判定口重算一次状态：被替换的批次不再参与判定，没带进新批次、
            # 已另外审结的消息（12-17 消息 21045，#4577）不会停在“没读完”（事项 #356）。
            superseded = await list_clusters(statuses=("superseded",), agent_name=spec.label, members=True,
                                             blobs=(), completed_since=since or swept_at - timedelta(days=1))
            await source_message_store().restate_messages(
                int(member.source_id) for cluster in superseded for member in cluster.members
                if member.source_kind == "wechat" and str(member.source_id).isdecimal())
            since = swept_at
        _RESTATED_SUPERSEDED_SINCE[spec.label] = since
        # 写账写到一半进程没了留下的“写入中”决定：作废并把来源重排（见函数说明），和清过期批次同一时机。
        from .business_agent_semantic_queue import recover_abandoned_decision_applies

        try:
            await recover_abandoned_decision_applies(db, agent_name=spec.label)
        except Exception:  # noqa: BLE001 - 接不上这轮不领活也照常，下一轮再接
            logger.exception("abandoned decision apply recovery failed: %s", spec.label)

        if business_agent_decision_mode() == "enforced":
            promotion_now = utc_now()
            promotion_dates = [
                cluster.business_date
                for cluster in await list_clusters(
                    agent_name=spec.label,
                    statuses=("awaiting_owner_apply", "promotion_running"),
                    order="created",
                    blobs=(),
                )
                if (cluster.next_retry_at is None or cluster.next_retry_at <= promotion_now)
                and (
                    cluster.status == "awaiting_owner_apply"
                    or cluster.lease_expires_at is None
                    or cluster.lease_expires_at <= promotion_now
                )
            ]
        quarantined_messages = [
            message
            for message in await list_source_messages(
                db, groups=spec.group_names, states=("semantic_quarantined",),
            )
            if message.wechat_timestamp is not None
        ]
        due_refs = await sdk.quarantined_sources_due_for_registered_executor(
            db, agent_name=spec.label,
            source_refs=tuple(f"wechat:{message.id}" for message in quarantined_messages),
            sdk_fingerprint=reader_fingerprint,
            single_source_retry=True,
            include_provider_outage=True,
        )
        reactivation_dates = [
            business_date
            for message in quarantined_messages
            if f"wechat:{message.id}" in due_refs
            and (business_date := business_date_resolver(message))
        ]
    rows = await _pending_queue_messages(db, spec)
    targeted_ids_by_date: dict[str, list[int]] = {}
    if spec.queue_quiet_seconds > 0:
        now = utc_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        pending_dates: set[str] = set()
        pending_streams: set[tuple[str, str, str]] = set()
        newest_activity_time_by_stream: dict[tuple[str, str, str], datetime] = {}
        for row in rows:
            business_date = business_date_resolver(row)
            queue_time = _resolve_queue_time(row)
            if not business_date or queue_time is None:
                continue
            pending_dates.add(business_date)
            if _is_targeted_reprocess_message(row):
                continue
            stream_key = _quiet_stream_key(row, business_date)
            pending_streams.add(stream_key)
            if queue_time.tzinfo is None:
                queue_time = queue_time.replace(tzinfo=timezone.utc)
            else:
                queue_time = queue_time.astimezone(timezone.utc)
            current = newest_activity_time_by_stream.get(stream_key)
            if current is None or queue_time > current:
                newest_activity_time_by_stream[stream_key] = queue_time
        if pending_streams:
            context_rows = await list_messages_on_dates(
                db, groups=spec.group_names, business_dates=pending_dates,
            )
            for row in context_rows:
                business_date = business_date_resolver(row)
                if business_date not in pending_dates:
                    continue
                if _is_targeted_reprocess_message(row):
                    continue
                stream_key = _quiet_stream_key(row, business_date)
                if stream_key not in pending_streams:
                    continue
                activity_time = _resolve_queue_time(row)
                if activity_time is None:
                    continue
                if activity_time.tzinfo is None:
                    activity_time = activity_time.replace(tzinfo=timezone.utc)
                else:
                    activity_time = activity_time.astimezone(timezone.utc)
                current = newest_activity_time_by_stream.get(stream_key)
                if current is None or activity_time > current:
                    newest_activity_time_by_stream[stream_key] = activity_time
        ready_streams = {
            stream_key
            for stream_key, newest_activity_time in newest_activity_time_by_stream.items()
            if (now - newest_activity_time).total_seconds() >= spec.queue_quiet_seconds
        }
        # 同一发送人流待处理的全是纯确认语时不必陪静默窗口（确定性 ignore、不调模型）；
        # 部分发送人流已满静默期或存在锁定重排批次、而当日其他发送人仍在静默期时，
        # 按已就绪消息号精准放行，既不跨发送人空等，也绝不提前消费仍在静默期的其他发送人消息（#4210）。
        pending_rows_by_date: dict[str, list[SourceMessage]] = {}
        pending_rows_by_stream: dict[tuple[str, str, str], list[SourceMessage]] = {}
        for row in rows:
            business_date = business_date_resolver(row)
            if not business_date:
                continue
            pending_rows_by_date.setdefault(business_date, []).append(row)
            if not _is_targeted_reprocess_message(row):
                pending_rows_by_stream.setdefault(_quiet_stream_key(row, business_date), []).append(row)
        for stream_key, stream_rows in pending_rows_by_stream.items():
            if stream_key in ready_streams:
                continue
            if all(
                is_trivial_acknowledgement_message(
                    content=row.content, image_paths_json=row.image_paths_json
                )
                for row in stream_rows
            ):
                ready_streams.add(stream_key)
        ready_dates: set[str] | None = set()
        for business_date, date_rows in pending_rows_by_date.items():
            has_targeted = any(_is_targeted_reprocess_message(row) for row in date_rows)
            ready_ids = [
                int(row.id)
                for row in date_rows
                if _is_targeted_reprocess_message(row)
                or _quiet_stream_key(row, business_date) in ready_streams
            ]
            # 只要当日包含锁定重排消息，或仅部分发送人流就绪，就必须按精确 message_ids 放行，
            # 绝不扩大成 (business_date, None) 整日消费，免得派发与执行间隙新到的普通图片被提前读走（#4210）。
            if ready_ids and len(ready_ids) == len(date_rows) and not has_targeted:
                ready_dates.add(business_date)
            elif ready_ids:
                targeted_ids_by_date[business_date] = ready_ids
    else:
        ready_dates = None
    plan: list[tuple[str, list[int] | None]] = []
    seen: set[str] = set()
    for business_date in promotion_dates:
        if business_date and business_date not in seen:
            seen.add(business_date)
            plan.append((business_date, None))
    for business_date in reactivation_dates:
        if business_date and business_date not in seen:
            seen.add(business_date)
            plan.append((business_date, None))
    for row in rows:
        business_date = business_date_resolver(row)
        if not business_date or business_date in seen:
            continue
        if ready_dates is None or business_date in ready_dates:
            seen.add(business_date)
            plan.append((business_date, None))
        elif business_date in targeted_ids_by_date:
            seen.add(business_date)
            plan.append((business_date, targeted_ids_by_date[business_date]))
    return plan


async def list_pending_group_agent_business_dates(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    business_date_resolver: BusinessDateResolver,
) -> list[str]:
    plan = await _pending_group_agent_dispatch_plan(
        db=db,
        spec=spec,
        business_date_resolver=business_date_resolver,
    )
    return [business_date for business_date, _message_ids in plan]


async def consume_pending_group_agent_queue_once(
    *,
    spec: GroupAgentRuntimeSpec,
    session_factory,
    business_date_resolver: BusinessDateResolver,
    runner: RunnerFactory,
    max_dates: int | None = None,
) -> dict[str, Any]:
    if spec.owner == SEMANTIC_GROUP_AGENT_OWNER:
        from backend.modules.platform.agent_runtime.business_agent_semantic_gate import (
            assert_business_agent_semantic_fingerprints,
        )

        assert_business_agent_semantic_fingerprints(role=spec.name)
    elif spec.owner.startswith("business_agent_"):
        raise RuntimeError(
            f"unsupported_formal_business_agent_runtime:{spec.owner}"
        )
    async with session_factory() as db:
        await load_group_agent_backoff_state(db=db, spec=spec)
    if spec.consumer_lock.locked():
        return {"status": "skipped_locked", "processed_dates": [], "results": [], **_backoff_payload(spec)}
    state = _backoff_state_for(spec)
    if _is_backoff_active(state):
        return {"status": "backoff", "processed_dates": [], "results": [], **_backoff_payload(spec)}
    async with spec.consumer_lock:
        async with session_factory() as db:
            state = await load_group_agent_backoff_state(db=db, spec=spec)
        if _is_backoff_active(state):
            return {"status": "backoff", "processed_dates": [], "results": [], **_backoff_payload(spec)}
        async with session_factory() as db:
            dispatch_plan = await _pending_group_agent_dispatch_plan(
                db=db,
                spec=spec,
                business_date_resolver=business_date_resolver,
            )
        accepts_message_ids = _runner_accepts_param(runner, "message_ids", default=False)
        dispatch_plan = [
            (business_date, message_ids)
            for business_date, message_ids in dispatch_plan
            if message_ids is None or accepts_message_ids
        ]
        if max_dates is not None:
            dispatch_plan = dispatch_plan[: max(0, int(max_dates))]
        results: list[dict[str, Any]] = []
        processed_dates: list[str] = []
        for business_date, message_ids in dispatch_plan:
            try:
                async with session_factory() as db:
                    result = await run_group_agent_business_date(
                        db=db,
                        spec=spec,
                        runner=runner,
                        business_date=business_date,
                        runner_kwargs={"message_ids": message_ids} if message_ids is not None else None,
                    )
                results.append(result)
                processed_dates.append(business_date)
            except Exception as exc:
                logger.exception("%s consumer failed for business_date=%s: %s", spec.name, business_date, exc)
                state = _mark_group_agent_failure(spec, exc)
                try:
                    async with session_factory() as db:
                        await persist_group_agent_backoff_state(
                            db=db,
                            spec=spec,
                            state=state,
                        )
                except Exception:
                    logger.exception(
                        "%s failed to persist durable backoff state",
                        spec.name,
                    )
                results.append(
                    {
                        "business_date": business_date,
                        "status": "error",
                        "error": str(exc),
                    }
                )
                return {
                    "status": "partial_error",
                    "processed_dates": processed_dates,
                    "failed_business_date": business_date,
                    "results": results,
                    **_backoff_payload(spec),
                }
        if processed_dates:
            state = _mark_group_agent_success(spec)
            async with session_factory() as db:
                await persist_group_agent_backoff_state(
                    db=db,
                    spec=spec,
                    state=state,
                )
        return {"status": "ok", "processed_dates": processed_dates, "results": results, **_backoff_payload(spec)}


async def group_agent_consumer_loop(
    *,
    label: str,
    interval_seconds: int,
    initial_delay_seconds: int,
    consume_once: Callable[[], Awaitable[dict[str, Any]]],
    logger: logging.Logger | None = None,
    review_agent_name: str | None = None,
) -> None:
    await asyncio.sleep(initial_delay_seconds)
    if logger is not None:
        logger.info("%s consumer loop started, interval=%ss", label, interval_seconds)
    from .review_case_explanation import schedule_review_explanation_backfill
    explanation_task = None
    try:
        while True:
            if review_agent_name:
                explanation_task = schedule_review_explanation_backfill(explanation_task, agent_name=review_agent_name)
            try:
                outcome = await consume_once()
                processed_dates = outcome.get("processed_dates") or []
                if logger is not None and processed_dates:
                    logger.info("%s auto-consumed business dates: %s", label, ", ".join(processed_dates))
                status = str(outcome.get("status") or "")
                if logger is not None and status in {"backoff", "partial_error", "error"}:
                    logger.warning(
                        "%s consumer status=%s failures=%s retry_at=%s error=%s",
                        label,
                        status,
                        outcome.get("consecutive_failures"),
                        outcome.get("next_retry_at"),
                        outcome.get("last_error"),
                    )
            except Exception as exc:
                if logger is not None:
                    logger.exception("%s consumer loop error: %s", label, exc)
            await asyncio.sleep(interval_seconds)
    finally:
        if explanation_task is not None:
            explanation_task.cancel()
            await asyncio.gather(explanation_task, return_exceptions=True)


# 纯确认语（"收到/好的/OK"）：文字消息且无图片。语义层和队列门都用同一判定。
TRIVIAL_ACKNOWLEDGEMENT_RE = re.compile(
    r"^(?:收到|收到了|已收到|好的|好|ok|嗯|嗯嗯)[。.!！\s]*$",
    re.IGNORECASE,
)


def is_trivial_acknowledgement_message(*, content: Any, image_paths_json: Any) -> bool:
    """Recognize only a complete, text-only acknowledgement source."""

    text = str(content or "").strip()
    if not text or TRIVIAL_ACKNOWLEDGEMENT_RE.fullmatch(text) is None:
        return False
    try:
        media = json.loads(image_paths_json or "[]")
    except (TypeError, ValueError):
        return False
    return isinstance(media, list) and not media


def _pending_age_seconds(now_utc: datetime, pending_at: datetime | None) -> float | None:
    if pending_at is None:
        return None
    aware = pending_at if pending_at.tzinfo is not None else pending_at.replace(tzinfo=timezone.utc)
    return max(0.0, (now_utc - aware.astimezone(timezone.utc)).total_seconds())


def _as_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _latest_queue_activity_by_date(
    *,
    rows: Sequence[SourceMessage],
    business_date_resolver: BusinessDateResolver,
    pending_dates: Sequence[str],
) -> dict[str, datetime]:
    pending_date_set = set(pending_dates)
    latest_by_date: dict[str, datetime] = {}
    for row in rows:
        business_date = business_date_resolver(row)
        activity_time = _resolve_queue_time(row)
        if business_date not in pending_date_set or activity_time is None:
            continue
        current = latest_by_date.get(business_date)
        if current is None or _as_utc_aware(activity_time) > _as_utc_aware(current):
            latest_by_date[business_date] = activity_time
    return latest_by_date


async def _load_active_group_agent_business_dates(
    *,
    db: AsyncSession,
    spec: GroupAgentRuntimeSpec,
    business_dates: Sequence[str],
    now_utc: datetime,
) -> set[str]:
    if not business_dates:
        return set()
    now_naive = now_utc.astimezone(timezone.utc).replace(tzinfo=None)
    dates = sorted(set(business_dates))
    active_dates = {
        cluster.business_date
        for cluster in await list_clusters(
            agent_name=spec.label,
            business_dates=dates,
            statuses=("running", "promotion_running"),
            blobs=(),
        )
        if cluster.lease_expires_at is not None and cluster.lease_expires_at > now_naive
    }
    # 正按排定时间等库存的批次也算队伍在动（缺货短等，到点转值班台），不报队列阻塞；排定时间过了没人领的不在此列。
    active_dates.update(
        cluster.business_date
        for cluster in await inventory_waiting_clusters(agent_name=spec.label, business_dates=dates, now_utc=now_utc)
    )
    return active_dates


def _distinct_business_dates(
    *,
    rows: Sequence[SourceMessage],
    business_date_resolver: BusinessDateResolver,
) -> list[str]:
    seen: set[str] = set()
    dates: list[str] = []
    for row in rows:
        business_date = business_date_resolver(row)
        if not business_date or business_date in seen:
            continue
        seen.add(business_date)
        dates.append(business_date)
    return dates


def _build_single_group_agent_status(
    *,
    spec: GroupAgentRuntimeSpec,
    rows: Sequence[SourceMessage],
    business_date_resolver: BusinessDateResolver,
    now_utc: datetime | None = None,
    latest_activity_by_date: Mapping[str, datetime] | None = None,
    durable_running_business_dates: Sequence[str] = (),
) -> dict[str, Any]:
    now_utc = now_utc or datetime.now(timezone.utc)
    pending_dates = _distinct_business_dates(rows=rows, business_date_resolver=business_date_resolver)
    oldest_pending_at = rows[0].wechat_timestamp if rows else None
    newest_pending_at = rows[-1].wechat_timestamp if rows else None
    # wechat_timestamp is a naive Asia/Shanghai business timestamp. collected_at
    # is the UTC-compatible ingress clock and is authoritative for queue age.
    oldest_pending_collected_at = rows[0].collected_at if rows else None
    pending_count = len(rows)
    oldest_age_seconds = _pending_age_seconds(
        now_utc,
        oldest_pending_collected_at or oldest_pending_at,
    )
    queue_activity_by_date = dict(
        latest_activity_by_date
        or _latest_queue_activity_by_date(
            rows=rows,
            business_date_resolver=business_date_resolver,
            pending_dates=pending_dates,
        )
    )
    quiet_remaining_by_date: dict[str, float] = {}
    ready_age_by_date: dict[str, float] = {}
    for business_date in pending_dates:
        activity_age_seconds = _pending_age_seconds(
            now_utc,
            queue_activity_by_date.get(business_date),
        )
        if activity_age_seconds is None:
            continue
        quiet_remaining_by_date[business_date] = max(
            0.0,
            float(spec.queue_quiet_seconds) - activity_age_seconds,
        )
        ready_age_by_date[business_date] = max(
            0.0,
            activity_age_seconds - float(spec.queue_quiet_seconds),
        )
    blocked_threshold_seconds = max(spec.consumer_interval_seconds * 3, 900)
    lock_locked = spec.consumer_lock.locked()
    durable_running_dates = sorted(
        set(pending_dates).intersection(durable_running_business_dates)
    )
    settling_dates = sorted(
        business_date
        for business_date, remaining in quiet_remaining_by_date.items()
        if remaining > 0
    )
    blocked_dates = sorted(
        business_date
        for business_date, ready_age in ready_age_by_date.items()
        if ready_age >= blocked_threshold_seconds
        and business_date not in durable_running_dates
    )
    latest_queue_activity_at = max(queue_activity_by_date.values(), default=None)
    quiet_remaining_seconds = min(
        (quiet_remaining_by_date[item] for item in settling_dates),
        default=0.0,
    )
    max_ready_age_seconds = max(ready_age_by_date.values(), default=0.0)
    backoff = _backoff_payload(spec)
    alert_eligible = bool(backoff["alert_eligible"])
    model_retryable = bool(backoff["model_retryable"])
    consecutive_failures = int(backoff["consecutive_failures"] or 0)
    if pending_count == 0:
        status = "idle"
        summary = "当前无待消费队列。"
    elif consecutive_failures and (alert_eligible or not model_retryable):
        status = "blocked"
        duration_minutes = round(float(backoff["failure_duration_seconds"] or 0) / 60, 1)
        summary = (
            f"待消费 {pending_count} 条，agent 连续失败 {consecutive_failures} 次，"
            f"已持续 {duration_minutes} 分钟。"
        )
    elif durable_running_dates or lock_locked:
        status = "running"
        summary = f"当前正在消费，队列里还有 {pending_count} 条。"
    elif consecutive_failures and model_retryable:
        status = "retrying"
        summary = (
            f"待消费 {pending_count} 条，模型服务短暂不可用，正在自动重试；"
            f"持续满 {round(int(backoff['model_alert_after_seconds']) / 60)} 分钟才报警。"
        )
    elif settling_dates and len(settling_dates) == len(pending_dates):
        status = "settling"
        summary = (
            f"队列里有 {pending_count} 条，正在等待群消息静默聚合；"
            f"约 {round(quiet_remaining_seconds / 60, 1)} 分钟后可消费。"
        )
    elif blocked_dates:
        status = "blocked"
        summary = (
            f"待消费 {pending_count} 条，静默聚合结束后仍等待了"
            f" {round(max_ready_age_seconds / 60, 1)} 分钟。"
        )
    else:
        status = "queued"
        summary = f"队列里有 {pending_count} 条待消费，尚未到阻塞阈值。"
    return {
        "name": spec.name,
        "label": spec.label,
        "owner": spec.owner,
        "status": status,
        "summary": summary,
        "pending_count": pending_count,
        "pending_business_dates": pending_dates,
        "pending_business_date_count": len(pending_dates),
        "oldest_pending_at": business_iso(oldest_pending_at),
        "newest_pending_at": business_iso(newest_pending_at),
        "oldest_pending_collected_at": business_iso(oldest_pending_collected_at, naive="utc"),
        "oldest_pending_minutes": round(oldest_age_seconds / 60, 1) if oldest_age_seconds is not None else None,
        "latest_queue_activity_at": business_iso(latest_queue_activity_at, naive="utc"),
        "queue_quiet_seconds": spec.queue_quiet_seconds,
        "queue_quiet_remaining_seconds": round(quiet_remaining_seconds, 1),
        "queue_ready_age_minutes": round(max_ready_age_seconds / 60, 1),
        "settling_business_dates": settling_dates,
        "durable_running_business_dates": durable_running_dates,
        "consumer_interval_seconds": spec.consumer_interval_seconds,
        "blocked_threshold_seconds": blocked_threshold_seconds,
        "lock_locked": lock_locked,
        "backoff": backoff,
    }


async def build_group_agent_runtime_snapshot(
    *,
    db: AsyncSession,
    specs: Sequence[tuple[GroupAgentRuntimeSpec, BusinessDateResolver]],
) -> dict[str, Any]:
    agents: dict[str, Any] = {}
    blocked_agents: list[str] = []
    running_agents: list[str] = []
    queued_agents: list[str] = []
    retrying_agents: list[str] = []
    settling_agents: list[str] = []
    total_pending = 0

    for spec, business_date_resolver in specs:
        await load_group_agent_backoff_state(db=db, spec=spec)
        rows = await _pending_queue_messages(db, spec)
        pending_dates = _distinct_business_dates(
            rows=rows,
            business_date_resolver=business_date_resolver,
        )
        activity_rows: Sequence[SourceMessage] = rows
        if pending_dates and spec.queue_quiet_seconds > 0:
            activity_rows = await list_messages_on_dates(
                db, groups=spec.group_names, business_dates=pending_dates,
            )
        latest_activity_by_date = _latest_queue_activity_by_date(
            rows=activity_rows,
            business_date_resolver=business_date_resolver,
            pending_dates=pending_dates,
        )
        now_utc = datetime.now(timezone.utc)
        durable_running_business_dates = (
            await _load_active_group_agent_business_dates(
                db=db,
                spec=spec,
                business_dates=pending_dates,
                now_utc=now_utc,
            )
        )
        item = _build_single_group_agent_status(
            spec=spec,
            rows=rows,
            business_date_resolver=business_date_resolver,
            now_utc=now_utc,
            latest_activity_by_date=latest_activity_by_date,
            durable_running_business_dates=durable_running_business_dates,
        )
        agents[spec.name] = item
        total_pending += int(item["pending_count"] or 0)
        if item["status"] == "blocked":
            blocked_agents.append(spec.name)
        elif item["status"] == "running":
            running_agents.append(spec.name)
        elif item["status"] == "queued":
            queued_agents.append(spec.name)
        elif item["status"] == "retrying":
            retrying_agents.append(spec.name)
        elif item["status"] == "settling":
            settling_agents.append(spec.name)

    overall_status = "ok"
    summary = "三个群 agent 当前都空闲或正常。"
    if blocked_agents:
        overall_status = "error"
        labels = "、".join(agents[name]["label"] for name in blocked_agents)
        summary = f"{labels} 当前存在队列阻塞。"
    elif queued_agents or running_agents or retrying_agents:
        overall_status = "warning"
        labels = "、".join(
            agents[name]["label"]
            for name in (retrying_agents + running_agents + queued_agents)
        )
        summary = f"{labels} 当前仍有待消费队列或正在重试。"
    elif settling_agents:
        labels = "、".join(agents[name]["label"] for name in settling_agents)
        summary = f"{labels} 正在等待群消息静默聚合，属于正常队列节奏。"

    return {
        "status": overall_status,
        "summary": summary,
        "total_pending_count": total_pending,
        "blocked_agents": blocked_agents,
        "running_agents": running_agents,
        "queued_agents": queued_agents,
        "retrying_agents": retrying_agents,
        "settling_agents": settling_agents,
        "healthy_agent_count": sum(
            1
            for item in agents.values()
            if item["status"] in {"idle", "running", "retrying", "settling"}
        ),
        "agents": agents,
    }


def _classify_image_chain_issue(message: SourceMessage) -> str | None:
    parsed_type = str(message.parsed_type or "").strip()
    parse_status = str(message.parse_status or "").strip()
    if parse_status == "failed":
        return "parse_failed"
    if parsed_type == "unknown" and parse_status in {"skipped", "reviewed", "imported"}:
        return None
    if parsed_type in IMAGE_CHAIN_ERROR_TYPES:
        return IMAGE_CHAIN_ERROR_TYPES[parsed_type]
    if parsed_type in IMAGE_CHAIN_WARNING_TYPES:
        return IMAGE_CHAIN_WARNING_TYPES[parsed_type]
    return None


def _build_single_group_image_chain_status(
    *,
    spec: GroupAgentRuntimeSpec,
    rows: Sequence[SourceMessage],
    lookback_hours: int,
) -> dict[str, Any]:
    issue_counts = Counter()
    sample_message_ids: list[int] = []
    sample_source_message_ids: list[str] = []
    oldest_issue_at = rows[0].wechat_timestamp if rows else None
    newest_issue_at = rows[-1].wechat_timestamp if rows else None
    for row in rows:
        issue_kind = _classify_image_chain_issue(row)
        if issue_kind is None:
            continue
        issue_counts[issue_kind] += 1
        if len(sample_message_ids) < 5:
            sample_message_ids.append(int(row.id))
            sample_source_message_ids.append(str(row.source_message_id or ""))

    parse_failed_count = int(issue_counts.get("parse_failed") or 0)
    missing_image_data_count = int(issue_counts.get("missing_image_data") or 0)
    unknown_result_count = int(issue_counts.get("unknown_result") or 0)
    thumbnail_only_count = int(issue_counts.get("thumbnail_only") or 0)
    total_issue_count = sum(issue_counts.values())

    status = "ok"
    summary = f"最近 {lookback_hours} 小时图片链正常。"
    if parse_failed_count or missing_image_data_count or unknown_result_count:
        status = "error"
        parts: list[str] = []
        if parse_failed_count:
            parts.append(f"{parse_failed_count} 条解析失败")
        if missing_image_data_count:
            parts.append(f"{missing_image_data_count} 条缺少图片数据")
        if unknown_result_count:
            parts.append(f"{unknown_result_count} 条 agent 未返回正式结果")
        summary = f"最近 {lookback_hours} 小时出现 {'，'.join(parts)}。"
    elif thumbnail_only_count:
        status = "warning"
        summary = f"最近 {lookback_hours} 小时有 {thumbnail_only_count} 条只拿到缩略图。"

    return {
        "name": spec.name,
        "label": spec.label,
        "owner": spec.owner,
        "status": status,
        "summary": summary,
        "total_issue_count": total_issue_count,
        "issue_counts": dict(sorted(issue_counts.items())),
        "oldest_issue_at": business_iso(oldest_issue_at),
        "newest_issue_at": business_iso(newest_issue_at),
        "sample_message_ids": sample_message_ids,
        "sample_source_message_ids": sample_source_message_ids,
    }


async def build_group_image_chain_snapshot(
    *,
    db: AsyncSession,
    specs: Sequence[GroupAgentRuntimeSpec],
    lookback_hours: int = 24,
) -> dict[str, Any]:
    agents: dict[str, Any] = {}
    error_agents: list[str] = []
    warning_agents: list[str] = []
    total_issue_count = 0
    # 按消息时间（北京时间）筛，起点也取北京时间的现在往回推；原来用世界时，回看窗口少 8 小时（#3880）。
    cutoff = business_now() - timedelta(hours=max(1, int(lookback_hours)))

    for spec in specs:
        issue_types = set(IMAGE_CHAIN_ERROR_TYPES) | set(IMAGE_CHAIN_WARNING_TYPES)
        rows = [
            message
            for message in await list_source_messages(db, groups=spec.group_names, since=cutoff)
            if message.msg_type == "image"
            and message.wechat_timestamp is not None
            and (message.parse_status == "failed" or message.parsed_type in issue_types)
        ]
        item = _build_single_group_image_chain_status(
            spec=spec,
            rows=rows,
            lookback_hours=lookback_hours,
        )
        agents[spec.name] = item
        total_issue_count += int(item["total_issue_count"] or 0)
        if item["status"] == "error":
            error_agents.append(spec.name)
        elif item["status"] == "warning":
            warning_agents.append(spec.name)

    overall_status = "ok"
    summary = f"最近 {lookback_hours} 小时图片链正常。"
    if error_agents:
        overall_status = "error"
        labels = "、".join(agents[name]["label"] for name in error_agents)
        summary = f"{labels} 最近 {lookback_hours} 小时出现图片链异常。"
    elif warning_agents:
        overall_status = "warning"
        labels = "、".join(agents[name]["label"] for name in warning_agents)
        summary = f"{labels} 最近 {lookback_hours} 小时出现图片链待关注项。"

    return {
        "status": overall_status,
        "summary": summary,
        "lookback_hours": int(lookback_hours),
        "total_issue_count": total_issue_count,
        "error_agents": error_agents,
        "warning_agents": warning_agents,
        "agents": agents,
    }
