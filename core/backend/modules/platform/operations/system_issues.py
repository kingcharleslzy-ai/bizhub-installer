"""系统自己出问题，一律落成 ERPNext 编号待办上的“异常”或“关注”（所有者 2026-12-06 定，正本 owner-decisions 第十节）。

所有者原话：“所有的系统出问题 都要弹异常或关注（关注值班台不处理 但是值班台可以决定哪些是关注 或者改异常为关注），
这个要统一一套口径和规则，而且尽量走 erpnext 官方的方法”。

只用 ERPNext 自带的东西，不另建表、不加扩展包口子：
- 一件事 = 一条编号待办（ToDo），编号 ``system:<类型>:<对象>``，走统一写入口现成的 ``sync_todos``；
  异常还是关注照规则登记打自带标签（异常进值班台，关注值班台不领、所有者看得到），
  值班台、所有者都能把异常转为关注（原因记在待办上），所有者能转回异常——和业务异常同一套。
- 程序报错的堆栈写进自带的报错日志（Error Log），待办关联那条报错日志；待办上只写人话。
- 定时任务用自带的定时任务记录（Scheduled Job Log）判失败。

几种“系统出问题”各从哪来（都在这一个文件里登记和判断，别处只调这里）：
- 程序报错：工具调用、网页接口、后台常驻任务里没接住的程序错误，出事当场报（``report_program_error``）；
  发了新版、新版上没再出就自动关，再出再开。
- 系统故障／系统告警（含正式机运行告警已确认的严重故障）、外部来源断了／滞后、
  定时任务失败、排队卡住、本机（Mac）每小时任务没报心跳、群消息没读完：
  健康巡检每轮（工作时间 10 分钟一轮）按当前情况整份同步（``sync_system_issues``），好了自动关。

关注不推、不进值班台；异常进值班台按四级办（第十节）。私有内容不出这家企业：待办和报错日志都在本企业自己的账本里。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from backend.config import settings

logger = logging.getLogger(__name__)

MODULE_ID = "platform.operations"
SCOPE = "system"

PROGRAM_ERROR = "program_error"
HEALTH_CRITICAL = "health_critical"
HEALTH_WARNING = "health_warning"
SOURCE_DOWN = "source_down"
SOURCE_LAGGING = "source_lagging"
JOB_FAILED = "job_failed"
JOB_STUCK = "job_stuck"
JOB_QUEUED = "job_queued"
MAC_JOB_SILENT = "mac_job_silent"
READ_OVERDUE = "read_overdue"
WATCH_STALE = "watch_stale"
PER_USE_CAPPED = "per_use_capped"

_HINT = ("这是系统自己出的问题，不是业务数据错。先用只读工具查清原因：数据或 ERPNext 设置能自己改的按第 1 级办；"
         "要改程序的按四级交开发写清依据；查下来不影响业务、只需留意的，finish outcome=watch 降为关注并写明原因。")

# 规则清单：(类型, 中文名, 类, 类中文名, 对象, 默认通知等级, 怎样算解决)。同一类“系统”合成一组展示。
RULE_CATALOG_ROWS = (
    (PROGRAM_ERROR, "程序报错", "system", "系统出问题", "程序位置", "dashboard_only",
     "发了新版、新版上没再出就自动结束；再出会重新打开。"),
    (HEALTH_CRITICAL, "系统故障", "system", "系统出问题", "运行项", "dashboard_only",
     "健康巡检读到恢复就自动结束。"),
    (HEALTH_WARNING, "系统告警", "system", "系统出问题", "运行项", "dashboard_only",
     "健康巡检读到恢复就自动结束。"),
    (SOURCE_DOWN, "外部来源断了", "system", "系统出问题", "外部来源", "dashboard_only",
     "采集恢复成功就自动结束。"),
    (SOURCE_LAGGING, "外部来源滞后", "system", "系统出问题", "外部来源", "dashboard_only",
     "采集恢复正常就自动结束。"),
    (JOB_FAILED, "定时任务失败", "system", "系统出问题", "定时任务", "dashboard_only",
     "这项定时任务下一次跑成功就自动结束。"),
    (JOB_STUCK, "排队卡住", "system", "系统出问题", "排队请求", "dashboard_only",
     "请求开始跑或被撤下就自动结束。"),
    # 前面有请求在跑、队伍在动，只是排得久：关注，不交值班台（所有者 12-06“异常变多了”）。
    (JOB_QUEUED, "排队等得久", "system", "系统出问题", "排队请求", "dashboard_only",
     "轮到开始跑或被撤下就自动结束；前面那件卡住了会另报“排队卡住”。"),
    # 群消息收到后过了静默窗口还没读完：业务事实没入账，算异常不算一般告警（所有者 12-07：“这种没读单或读单失败为什么不报异常”）。
    (READ_OVERDUE, "群消息没读完", "system", "系统出问题", "群消息", "dashboard_only",
     "这些消息读完（入账、转待审或确认不用记）就自动结束。"),
    # 默认归关注的系统问题挂了 6 小时还没自己好：多半是判法或链条有毛病，交值班台查（所有者 12-06：值班台要自理）。
    (WATCH_STALE, "系统关注挂久了没自己好", "system", "系统出问题", "关注项", "dashboard_only",
     "原来那条关注自己好了（关掉）就自动结束；值班台查下来确实只需留意的，转为关注写明原因。"),
    # 按量兜底每天 5 美元上限（所有者 12-08 原话“每天 5 美元 是我的原话”）：到了就停兜底，主通道多半一直在坏，交值班台查。
    (PER_USE_CAPPED, "按量兜底到了每天上限", "system", "系统出问题", "模型通道", "dashboard_only",
     "第二天花费从零算、自动恢复兜底，就自动结束。"),
    # 本机定时任务停了值班台多半也办不了，所以推给所有者（立即提醒）。
    (MAC_JOB_SILENT, "本机定时任务停了", "system", "系统出问题", "定时任务", "urgent_attention",
     "这项任务重新报上心跳就自动结束。"),
)
_WATCH_BY_DEFAULT = (HEALTH_WARNING, SOURCE_LAGGING, JOB_QUEUED)
NATIVE_RULE_BEHAVIOR = {
    **{code: {"duty_case_hint": _HINT} for code, *_ in RULE_CATALOG_ROWS if code not in _WATCH_BY_DEFAULT},
    **{code: {"native_kind": "关注"} for code in _WATCH_BY_DEFAULT},
}

# 程序错误：没接住的这几类异常是程序本身的错（属性、类型、名字、取值越界这类），不是业务上“不能这样办”。
# 业务拒绝在本仓库一律是 ValueError／PermissionError（含工具的 BizhubMcpError），不算。
PROGRAM_ERROR_TYPES: tuple[type[BaseException], ...] = (
    AttributeError, TypeError, NameError, KeyError, IndexError, AssertionError, ArithmeticError,
    ImportError, NotImplementedError, RecursionError,
)
_REPORT_INTERVAL_SECONDS = 600  # 同一个错在本进程里 10 分钟只写一次报错日志
_recent_reports: dict[str, float] = {}
_recent_lock = threading.Lock()
_REPLAY_WAIT_MINUTES = 60
_REPLAY_RUN_HOURS = 6  # 一件回放跑了这么久还没完，算它卡住
_KEY_SUBJECT = re.compile(r"[^0-9A-Za-z_.-]+")


def _parse_instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def attention_policy_contribution():
    from backend.modules.platform.agent_attention.public import (
        AttentionModule,
        AttentionPolicyContribution,
        rule_catalog,
    )

    return AttentionPolicyContribution(
        module_id=MODULE_ID,
        rules=rule_catalog(SCOPE, RULE_CATALOG_ROWS, NATIVE_RULE_BEHAVIOR),
        attention_modules=(AttentionModule(SCOPE, "系统", "/messages/attention?m=system"),),
    )


def is_program_error(exc: BaseException) -> bool:
    return isinstance(exc, PROGRAM_ERROR_TYPES)


def _key(code: str, subject: str) -> str:
    text = _KEY_SUBJECT.sub("-", subject).strip("-")[:60]
    digest = hashlib.sha256(subject.encode()).hexdigest()[:12]
    return f"{SCOPE}:{code}:{text}-{digest}" if text else f"{SCOPE}:{code}:{digest}"


def _description(**lines: Any) -> str:
    """待办说明：一行一项“名：值”（读口按“对象、原因、业务时间”认），给人看的只写人话。"""
    from html import escape

    return "<br>".join(f"{escape(name)}：{escape(str(value))}" for name, value in lines.items()
                       if value not in (None, ""))


def _now_text() -> str:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(settings.business_timezone)).strftime("%Y-%m-%d %H:%M:%S")


def _roles() -> list[str]:
    role = str(settings.erpnext_owner_role or "").strip()
    return [role] if role else ["System Manager"]


def _code_version() -> str:
    from backend.modules.platform.agent_runtime.public import semantic_runtime_code_version

    try:
        return semantic_runtime_code_version()
    except Exception:  # noqa: BLE001 - 读不到版本只影响“发了新版自动关”
        return ""


def _where_in_code(exc: BaseException) -> tuple[str, str]:
    """出错的那一行在我们自己代码里的位置（文件:行 函数），和用来认“同一个错”的位置（文件:函数，不含行号）。"""
    frames = traceback.extract_tb(exc.__traceback__)
    ours = [frame for frame in frames if "/backend/" in frame.filename or "/erpnext_apps/" in frame.filename]
    frame = (ours or frames or [None])[-1]
    if frame is None:
        return "", ""
    path = frame.filename.split("/backend/", 1)[-1] if "/backend/" in frame.filename else Path(frame.filename).name
    return f"{path}:{frame.lineno} {frame.name}", f"{path}:{frame.name}"


def _program_error_key(where: str, exc: BaseException) -> str:
    _, identity = _where_in_code(exc)
    return _key(PROGRAM_ERROR, f"{where}|{type(exc).__name__}|{identity}")


async def _apply(actions: list[dict[str, Any]]) -> None:
    from .erpnext_client import ErpClient

    erp = ErpClient.from_settings()
    try:
        await erp.apply(actions)
    finally:
        await erp.close()


async def report_program_error(where: str, exc: BaseException) -> str | None:
    """程序报错：堆栈写一条自带报错日志，开（或保持）一条“程序报错”异常待办关联它。返回待办编号；10 分钟内报过的跳过。

    ``where`` 用人话写在哪出的错，如“工具 duty_board”“接口 /api/xxx”“后台任务 health”。报不出去只记本机日志，不再抛。
    """
    from .erpnext_client import ErpClient

    if not is_program_error(exc) or not settings.erpnext_base_url:
        return None
    key = _program_error_key(where, exc)
    now = time.monotonic()
    with _recent_lock:
        if now - _recent_reports.get(key, -_REPORT_INTERVAL_SECONDS) < _REPORT_INTERVAL_SECONDS:
            return None
        _recent_reports[key] = now
    location, _ = _where_in_code(exc)
    stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        erp = ErpClient.from_settings()
        try:
            log = await erp.insert("Error Log", {"method": f"程序报错：{where}"[:140], "error": stack[-60000:]})
            item = {"key": key, "reference_doctype": "Error Log", "reference_name": log["name"],
                    "description": _description(
                        对象=where, 原因=f"{type(exc).__name__}: {exc}"[:300], 出错位置=location,
                        程序版本=_code_version(), 业务时间=_now_text(), 报错记录=log["name"])}
            await erp.apply([{"op": "sync_todos", "scope": SCOPE, "roles": _roles(), "keys": [key],
                              "items": [item], "reopen_closed": True}])
        finally:
            await erp.close()
    except Exception:  # noqa: BLE001 - 报错本身出错不能再把原来的事搅了
        logger.exception("could not report program error for %s", where)
        with _recent_lock:
            _recent_reports.pop(key, None)
        return None
    return key


def report_program_error_soon(where: str, exc: BaseException) -> None:
    """同步代码里报：另起一个线程跑（调用方可能已在事件循环里），最多等 5 秒，不抛。"""
    if not is_program_error(exc) or not settings.erpnext_base_url:
        return
    worker = threading.Thread(target=lambda: asyncio.run(report_program_error(where, exc)),
                              name="bizhub-system-issue", daemon=True)
    worker.start()
    worker.join(timeout=5)


# ------------------------------------------------------------------ 健康巡检每轮整份同步


def _health_items(snapshot: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """运行快照里的告警：严重的算“系统故障”（异常），一般的算“系统告警”（关注）。第二项：快照本身没刷新成（只开不关）。"""
    items: dict[str, list[dict[str, Any]]] = {HEALTH_CRITICAL: [], HEALTH_WARNING: []}
    partial = False
    for alert in snapshot.get("alerts") or ():
        if not isinstance(alert, dict):
            continue
        title = str(alert.get("title") or "").strip()
        if not title:
            continue
        if title.startswith("总监健康快照刷新失败") or title == "健康快照尚未生成":
            partial = True
        code = HEALTH_CRITICAL if alert.get("severity") == "critical" else HEALTH_WARNING
        items[code].append({"key": _key(code, f"{alert.get('module') or ''}|{title}"), "description": _description(
            对象=title, 原因=str(alert.get("message") or "")[:500], 来源="健康巡检",
            业务时间=str(alert.get("detected_at") or "")[:19].replace("T", " "))})
    return items, partial


def _source_items(snapshot: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """外部来源（顺丰、考勤、邮件、电力等外部采集）：确认断了算异常，滞后、要人看一眼算关注。"""
    items: dict[str, list[dict[str, Any]]] = {SOURCE_DOWN: [], SOURCE_LAGGING: []}
    partial = False
    for row in snapshot.get("health_coverage") or ():
        if not isinstance(row, dict):
            continue
        if not row.get("source_key"):
            partial = partial or (row.get("name") == "外部采集中心" and row.get("status") != "ok")
            continue
        status = str(row.get("status") or "ok")
        if status == "ok" and not row.get("hard_failure"):
            continue
        code = SOURCE_DOWN if row.get("hard_failure") else SOURCE_LAGGING
        items[code].append({"key": _key(code, str(row["source_key"])), "description": _description(
            对象=row.get("name") or row["source_key"], 原因=str(row.get("detail") or "")[:500], 来源="外部采集中心",
            业务时间=str(row.get("checked_at") or "")[:19].replace("T", " "))})
    return items, partial


def _read_overdue_items(snapshot: dict[str, Any]) -> list[dict[str, Any]] | None:
    """健康快照里“收到超过 20 分钟、还开着、没有待审单”的群消息（含读坏了的），合成一件异常。快照没读到这一项返回 None（只开不关）。"""
    wechat = (snapshot.get("checks") or {}).get("wechat_ops")
    if not isinstance(wechat, dict) or "overdue_message_ids" not in wechat:
        return None
    overdue = [str(number) for number in wechat.get("overdue_message_ids") or ()]
    if not overdue:
        return []
    return [{"key": _key(READ_OVERDUE, "wechat"), "description": _description(
        对象="群消息没读完", 原因=f"近一天收到的群消息有 {len(overdue)} 条超过 20 分钟还没读完，也没有待审单；"
                             f"消息号 {'、'.join(overdue[:10])}{'等' if len(overdue) > 10 else ''}",
        来源="健康巡检", 业务时间=_now_text())}]


async def _failed_job_items() -> list[dict[str, Any]] | None:
    """ERPNext 自带定时任务记录：近两天失败过、失败以后还没跑成过的定时任务，算“定时任务失败”。
    只查失败的那几行，再按项数一下失败后跑成的次数（不把整两天的运行记录拉回来）。读不到返回 None（只开不关）。"""
    from .erpnext_client import ErpClient

    since = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        erp = ErpClient.from_settings()
        try:
            failed = await erp.list("Scheduled Job Log", fields=["name", "scheduled_job_type", "creation"],
                                    filters=[["creation", ">=", since], ["status", "=", "Failed"]],
                                    order_by="creation desc", live=True)
            latest: dict[str, dict[str, Any]] = {}
            for row in failed:
                latest.setdefault(str(row.get("scheduled_job_type") or ""), row)
            items = []
            for job, row in latest.items():
                if not job:
                    continue
                recovered = await erp.read_method("frappe.client.get_count", doctype="Scheduled Job Log", filters=[
                    ["scheduled_job_type", "=", job], ["status", "=", "Complete"], ["creation", ">", row["creation"]]])
                if not recovered:
                    items.append({"key": _key(JOB_FAILED, job), "reference_doctype": "Scheduled Job Log",
                                  "reference_name": row["name"], "description": _description(
                                      对象=job, 原因="最近一次运行失败，详情看定时任务记录和报错日志",
                                      来源="ERPNext 定时任务记录", 业务时间=str(row.get("creation") or "")[:19])})
            return items
        finally:
            await erp.close()
    except Exception as exc:  # noqa: BLE001 - 没权限或账本不通：这一项这轮不判
        logger.warning("scheduled job log unreadable: %s", exc)
        return None


def _replay_queue_items(now: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """副本回放排队，返回（卡住，排得久）。队列不在这台机器上就都不判。

    - 前面有请求在跑（队伍在动），排着的超过一小时只算“排队等得久”（关注）；
    - 正在跑的那件跑了 6 小时还没完，或者没有在跑的、排着的超过一小时没开始（发版、内存、磁盘挡着），算“排队卡住”（异常）。
    """
    root = Path(settings.replay_queue_root)
    incoming = root / "requests" / "incoming"
    if not incoming.is_dir():
        return [], []
    now = now or datetime.now(timezone.utc)

    def status_of(request_id: str) -> dict[str, Any]:
        try:
            return json.loads((root / "results" / request_id / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def local(instant: datetime) -> str:
        from zoneinfo import ZoneInfo

        return instant.astimezone(ZoneInfo(settings.business_timezone)).strftime("%Y-%m-%d %H:%M:%S")

    stuck, queued = [], []
    running = sorted((root / "requests" / "running").glob("*.json"))
    for path in running:
        started = _parse_instant(status_of(path.stem).get("at"))
        if started and now - started > timedelta(hours=_REPLAY_RUN_HOURS):
            stuck.append({"key": _key(JOB_STUCK, f"replay-{path.stem}"), "description": _description(
                对象=f"副本回放请求 {path.stem}",
                原因=f"开始跑了 {int((now - started).total_seconds() // 3600)} 小时还没完，后面的都在等它",
                来源="副本回放排队", 业务时间=local(started))})
    for path in sorted(incoming.glob("*.json")):
        try:
            submitted = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except OSError:
            continue
        waited = now - submitted
        if waited < timedelta(minutes=_REPLAY_WAIT_MINUTES):
            continue
        minutes = int(waited.total_seconds() // 60)
        if running:
            queued.append({"key": _key(JOB_QUEUED, f"replay-{path.stem}"), "description": _description(
                对象=f"副本回放请求 {path.stem}", 原因=f"排了 {minutes} 分钟还没轮到，前面有请求在跑",
                来源="副本回放排队", 业务时间=local(submitted))})
            continue
        why = str(status_of(path.stem).get("why") or "没有请求在跑，队列也没开始它")
        stuck.append({"key": _key(JOB_STUCK, f"replay-{path.stem}"), "description": _description(
            对象=f"副本回放请求 {path.stem}", 原因=f"排了 {minutes} 分钟没开始：{why}"[:500],
            来源="副本回放排队", 业务时间=local(submitted))})
    return stuck, queued


def _runtime_alert_items(now: datetime | None = None) -> list[dict[str, Any]] | None:
    """正式机运行告警（``runtime_health_alert.py`` 每 5 分钟写的决定文件）：已确认的严重故障开一件“系统故障”；
    决定文件超过 30 分钟没更新，说明告警定时器自己停了，也算一件。这台机器上没有这个文件就不判；读坏了返回 None（只开不关）。"""
    path = settings.deploy_path("state", "runtime-alert-decision.json")
    if not settings.deploy_root or not path.is_file():
        return []
    try:
        decision = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    evaluated = _parse_instant(decision.get("evaluated_at"))
    if evaluated is None or now - evaluated > timedelta(minutes=30):
        return [{"key": _key(HEALTH_CRITICAL, "runtime-alert-timer"), "description": _description(
            对象="正式机运行告警没在跑", 原因=f"告警决定最后更新于 {decision.get('evaluated_at') or '（读不到）'}，超过 30 分钟",
            来源="正式机运行告警", 业务时间=_now_text())}]
    if decision.get("lifecycle_status") != "open":
        return []
    title = str(decision.get("title") or "系统严重故障").removeprefix("BizHub 系统告警：")
    return [{"key": _key(HEALTH_CRITICAL, f"runtime-{decision.get('incident_seq') or title}"), "description": _description(
        对象=title, 原因=str(decision.get("body") or "")[:500], 来源="正式机运行告警",
        业务时间=str(decision.get("incident_started_at") or "")[:19].replace("T", " "))}]


# 本机每小时任务：多久没报心跳算停了（每小时一轮，留两轮余量）。值班台自己的心跳由正式机运行告警判（60 分钟）。
# 所有者 12-06 关了修复工，卸掉后不再盯它的心跳；以后重开再加回。
_MAC_JOBS_SILENT_AFTER = {"dev_handoffs": timedelta(hours=3)}
_MAC_JOB_LABELS = {"dev_handoffs": "交开发转议题"}


async def _mac_job_items(now: datetime | None = None) -> list[dict[str, Any]] | None:
    """本机（Mac）每小时任务的心跳：报过但超时没再报，算“本机定时任务停了”（Mac 关机、断网、登录失效）。从没报过的不判。"""
    from backend.modules.platform.agent_runtime.public import read_job_heartbeats

    now = now or datetime.now(timezone.utc)
    try:
        beats = await read_job_heartbeats()  # 一次读回各项的心跳（同一条心跳待办下的评论）
    except Exception as exc:  # noqa: BLE001 - 读不到这轮不判
        logger.warning("mac job heartbeats unreadable: %s", exc)
        return None
    items = []
    for job, limit in _MAC_JOBS_SILENT_AFTER.items():
        last = (beats.get(job) or {}).get("last_success_at")
        if last is None:
            continue
        last = last.replace(tzinfo=timezone.utc)
        if now - last > limit:
            from zoneinfo import ZoneInfo

            local = last.astimezone(ZoneInfo(settings.business_timezone)).strftime("%Y-%m-%d %H:%M")
            items.append({"key": _key(MAC_JOB_SILENT, job), "description": _description(
                对象=f"本机定时任务：{_MAC_JOB_LABELS[job]}",
                原因=f"最后一次跑成是 {local}，超过 {int(limit.total_seconds() // 3600)} 小时没再报；看本机是否关机、断网或登录失效",
                来源="本机心跳", 业务时间=local)})
    return items


# 业务提醒巡检（委外、库存销售盘点、加工、生产四类，洁净核心 3C 从账本扩展包搬到后端健康巡检里跑）连续几轮没跑成才报：
# 发版重启那一两轮读不到账本是常事，不为它惊动值班台。为什么要报（#4269）：以前某一类出错只写日志，这一类提醒会静悄悄停掉。
_PATROL_FAIL_ROUNDS = 3


def _soft_attention_patrol_items() -> list[dict[str, Any]] | None:
    """业务提醒巡检某一类连续几轮没跑成，算“定时任务失败”；下一轮跑成自动关。状态读不到这轮不判。"""
    from backend.modules.platform.agent_attention.public import read_external_soft_attention_patrol_state

    try:
        state = read_external_soft_attention_patrol_state()
    except Exception as exc:  # noqa: BLE001
        logger.warning("soft attention patrol state unreadable: %s", exc)
        return None
    from zoneinfo import ZoneInfo

    def local(value: Any) -> str:
        instant = _parse_instant(value)
        return instant.astimezone(ZoneInfo(settings.business_timezone)).strftime("%Y-%m-%d %H:%M") if instant else ""

    items = []
    for name, row in state.items():
        failures = int(row.get("consecutive_failures") or 0)
        if failures < _PATROL_FAIL_ROUNDS:
            continue
        last = local(row.get("last_success_at"))
        items.append({"key": _key(JOB_FAILED, f"soft_attention_{name}"), "description": _description(
            对象=f"业务提醒巡检：{row.get('label') or name}",
            原因=(f"连续 {failures} 轮没跑成（{row.get('last_error') or '原因没记到'}）；"
                  f"{'最后一次跑成是 ' + last if last else '还没跑成过'}，这一类提醒在跑成之前不会更新，跑成后自动从那时起补查"),
            来源="健康巡检", 业务时间=local(row.get("first_failed_at")) or _now_text())})
    return items


def _per_use_capped_items() -> list[dict[str, Any]] | None:
    """今天按量付费模型花费到了每天上限（兜底已停）。读不到用量这轮不判。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing

    try:
        reached, spent = agent_model_routing.per_use_cap_reached()
    except Exception as exc:  # noqa: BLE001 - 读不到这轮不判
        logger.warning("per-use model spend unreadable: %s", exc)
        return None
    if not reached:
        return []
    day = agent_model_routing.business_day()
    cap = agent_model_routing.server_per_use_cap_usd()
    return [{"key": _key(PER_USE_CAPPED, day), "description": _description(
        对象="模型通道：按量付费钥匙",
        原因=(f"今天按量兜底已花约 {spent:.2f} 美元，到了每天 {cap:g} 美元上限，今天不再转按量；"
            "主模型这么多次失败，先查主通道（美国网关会员池）为什么一直不通"),
        来源="模型用量", 业务时间=day)}]


_WATCH_STALE_HOURS = 6


def _stale_watch_items(todos: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """规则默认归关注的系统问题（告警、来源滞后、排队等得久……）挂了 6 小时还开着、也没人写过关注原因：
    本该自己好却没好，多半是判法或链条有毛病（12-06“群消息没读完”误报就是这样），另开一条异常交值班台查。
    原来那条关掉，这条下一轮跟着关；值班台或所有者写过关注原因的（认定只需留意）不再升。"""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(settings.business_timezone)
    now = (now or datetime.now(timezone.utc)).astimezone(zone).replace(tzinfo=None)
    items = []
    for todo in todos:
        if todo["module"] != SCOPE or todo["kind"] != "attention" or todo["watch_reason"] or todo["code"] == WATCH_STALE:
            continue
        try:
            opened = datetime.fromisoformat(str(todo["opened_at"])[:19])
        except ValueError:
            continue
        hours = (now - opened).total_seconds() / 3600
        if hours < _WATCH_STALE_HOURS:
            continue
        items.append({"key": _key(WATCH_STALE, todo["key"]), "reference_doctype": "ToDo",
                      "reference_name": todo["rows"][0]["name"], "description": _description(
                          对象=f"关注：{todo['label']}",
                          原因=f"挂了 {int(hours)} 小时没自己好：{todo['reason']}"[:500],
                          来源="健康巡检", 业务时间=str(todo["opened_at"])[:19])})
    return items


async def _close_fixed_program_errors(todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """开着的“程序报错”：记下的程序版本和现在跑的不一样（发了新版），新版上又没再报，就关掉。"""
    version = _code_version()
    if not version:
        return []
    actions = []
    for todo in todos:
        if todo["module"] != SCOPE or todo["code"] != PROGRAM_ERROR:
            continue
        from html import unescape

        text = unescape(re.sub(r"<[^>]*>", "\n", str(todo["rows"][0].get("description") or "")))
        recorded = next((line.split("：", 1)[1].strip() for line in text.splitlines() if line.startswith("程序版本：")), "")
        if recorded and recorded != version:
            description = str(todo["rows"][0].get("description") or "")
            actions.append({"op": "sync_todos", "scope": SCOPE, "roles": _roles(), "keys": [todo["key"]],
                            "items": [{"key": todo["key"], "status": "Closed",
                                       "description": f"{description}<br>关闭原因：已发新版，新版上没再出；再出会重新打开。"}]})
    return actions


def _projection(code: str, items: Iterable[dict[str, Any]], *, partial: bool) -> dict[str, Any] | None:
    """一类整份同步：清单里没有的开着的就关（好了）；只读到一部分时只开不关。"""
    items = list(items)
    action = {"op": "sync_todos", "scope": SCOPE, "key_prefix": f"{SCOPE}:{code}:", "roles": _roles(), "items": items}
    if partial:
        if not items:
            return None
        action.update(keys=[item["key"] for item in items], reopen_closed=True)
    return action


async def sync_system_issues(snapshot: dict[str, Any]) -> dict[str, int]:
    """健康巡检每轮调一次：把当前的系统问题整份同步成编号待办，好了的自动关。返回各类开着的件数。"""
    if not settings.erpnext_base_url:
        return {}
    health, health_partial = _health_items(snapshot)
    sources, sources_partial = _source_items(snapshot)
    jobs = await _failed_job_items()
    runtime = _runtime_alert_items()
    mac_jobs = await _mac_job_items()
    replay_stuck, replay_queued = _replay_queue_items()
    read_overdue = _read_overdue_items(snapshot)
    per_use = _per_use_capped_items()
    patrols = _soft_attention_patrol_items()
    plan: list[tuple[str, list[dict[str, Any]], bool]] = [
        (HEALTH_CRITICAL, health[HEALTH_CRITICAL] + (runtime or []), health_partial or runtime is None),
        (HEALTH_WARNING, health[HEALTH_WARNING], health_partial),
        *((code, rows, sources_partial) for code, rows in sources.items()),
        (JOB_FAILED, (jobs or []) + (patrols or []), jobs is None or patrols is None),
        (JOB_STUCK, replay_stuck, False),
        (JOB_QUEUED, replay_queued, False),
        (MAC_JOB_SILENT, mac_jobs or [], mac_jobs is None),
        (READ_OVERDUE, read_overdue or [], read_overdue is None),
        (PER_USE_CAPPED, per_use or [], per_use is None),
    ]
    # 开着的系统待办一轮只读一次，“程序报错发新版后关”和“关注挂久了升异常”共用。
    from backend.modules.platform.agent_attention.public import read_native_attention

    try:
        todos = [todo for todo in await read_native_attention() if todo["module"] == SCOPE]
    except Exception as exc:  # noqa: BLE001 - 读不到这轮这两项不判
        logger.warning("system todos unreadable: %s", exc)
        todos = None
    stale = _stale_watch_items(todos) if todos is not None else None
    plan.append((WATCH_STALE, stale or [], stale is None))
    actions = [action for code, rows, partial in plan if (action := _projection(code, rows, partial=partial))]
    actions.extend(await _close_fixed_program_errors(todos or []))
    # 整轮一次写（统一写入口一次事务），不逐类各调一次，免得给正式站加负担；写不进去这轮跳过，下一轮照当时情况再同步。
    try:
        await _apply(actions)
    except Exception:  # noqa: BLE001
        logger.exception("system issue sync failed")
    return {code: len(rows) for code, rows, _ in plan}


__all__ = [
    "MODULE_ID", "PROGRAM_ERROR", "RULE_CATALOG_ROWS", "attention_policy_contribution", "is_program_error",
    "report_program_error", "report_program_error_soon", "sync_system_issues",
]
