"""The scheduled daily report skeleton: bounded reads, health alerts, assembly and length cut.

A deployment registers one ``DailyReportPolicy``: how to read its facts of the
day and which conclusion parts and lines they become. The platform adds the
title, the "异常" section (business anomalies opened that day in the same work
queue as the "异常" page, plus critical runtime alerts), the message length
limit, and keeps one failing read from sinking the whole report.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
REPORT_TOOL_TIMEOUT_SECONDS = 20
REPORT_TEXT_LIMIT = 3800
DEFAULT_REPORT_TITLE = "公司数据库日报"


@dataclass(frozen=True)
class SupervisorDailyReport:
    target_date: date
    generated_at: datetime
    text: str
    facts: dict[str, Any]


@dataclass(frozen=True)
class DailyReportSections:
    """What the deployment's facts of the day become in the report."""

    # Joined with "，" into the one-sentence conclusion right under the title.
    conclusion: list[str] = field(default_factory=list)
    # Reads that failed; listed under "异常" so the owner knows which numbers are missing.
    unavailable: list[str] = field(default_factory=list)
    # Body lines, before the "异常" section.
    lines: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DailyReportPolicy:
    read_facts: Callable[[date], Awaitable[dict[str, Any]]]
    sections: Callable[[dict[str, Any]], DailyReportSections]


def local_today() -> date:
    return datetime.now(LOCAL_TZ).date()


async def read_with_one_retry(read: Callable[[], Awaitable[Any]], *, timeout: float = REPORT_TOOL_TIMEOUT_SECONDS) -> Any:
    """读一次；超时就再读一次，第二次还超时才算没读到。"""
    try:
        return await asyncio.wait_for(read(), timeout=timeout)
    except asyncio.TimeoutError:
        return await asyncio.wait_for(read(), timeout=timeout)


async def safe_report_read(name: str, read: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    try:
        return await read_with_one_retry(read)
    except Exception as exc:
        return {
            "status": "error",
            "tool": name,
            "params": {},
            "summary": {},
            "rows": [],
            "sources": [],
            "message": str(exc),
        }


def report_read_status(payload: dict[str, Any]) -> str:
    return str(payload.get("status") or "unknown")


def report_read_summary(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload.get("summary")
    return value if isinstance(value, dict) else {}


def fmt_report_int(value: Any) -> str:
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return "0"


def fmt_report_specs(specs: Any, *, limit: int = 5, unit: str = "") -> str:
    if isinstance(specs, dict):
        items = [{"spec": key, "quantity": value} for key, value in specs.items()]
    elif isinstance(specs, list):
        items = [item for item in specs if isinstance(item, dict)]
    else:
        items = []
    parts: list[str] = []
    for item in items[:limit]:
        spec = str(item.get("spec") or "未标规格")
        quantity = item.get("quantity")
        if quantity is None:
            quantity = item.get("count")
        parts.append(f"{spec} {fmt_report_int(quantity)}{unit}")
    return "，".join(parts) if parts else "暂无规格明细"


def fmt_report_counter(counter: Any, *, limit: int = 5) -> str:
    if not isinstance(counter, dict):
        return ""
    parts = [f"{key} {value}" for key, value in list(counter.items())[:limit] if value]
    return "，".join(parts)


ANOMALY_LINE_LIMIT = 3
ANOMALY_PAGE_LABEL = "异常"


def _opened_local_date(item: dict[str, Any]) -> str:
    """待办在 ERPNext 里开出来的那天（站点本地时间）。"""
    return str((item.get("source_identity") or {}).get("opened_at") or "")[:10]


def new_anomaly_lines(queue: dict[str, Any] | None, *, target_date: date) -> list[str] | None:
    """这一天新出的业务异常（和“异常”页同一份工作队列），同一规则合成一条；交给开发、程序在修的不算。

    读不到返回 None。"""
    if not queue or queue.get("total") is None:
        return None
    from .morning_brief import owner_facing_text

    day = target_date.isoformat()
    fresh = [row for row in queue.get("items") or []
             if row.get("category") == "business_anomaly" and not row.get("duty_handoff")
             and _opened_local_date(row) == day]
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in fresh:
        label = owner_facing_text(row.get("rule_label_zh") or row.get("family_label_zh"), limit=30)
        groups.setdefault(label or owner_facing_text(row.get("title")) or "新的异常", []).append(row)
    lines = []
    for label, rows in groups.items():
        subjects = [text for row in rows
                    if (text := owner_facing_text(row.get("subject_label"), limit=20, require_chinese=False))]
        if subjects and subjects[0] != label:
            more = f"等 {len(rows)} 件" if len(rows) > 3 else ""
            lines.append(f"· {label}：{'、'.join(subjects[:3])}{more}")
        else:
            reason = owner_facing_text(rows[0].get("reason"), limit=60)
            lines.append(f"· {label}" + (f"：{reason}" if reason and reason != label else "")
                         + (f"（{len(rows)} 件）" if len(rows) > 1 else ""))
    return lines


def system_problem_lines(snapshot: dict[str, Any]) -> list[str]:
    """运行检查里真正停摆的（严重级）；一般提醒不进晚报。"""
    from .morning_brief import owner_facing_text

    lines = []
    for alert in snapshot.get("alerts") or []:
        if not isinstance(alert, dict) or alert.get("severity") != "critical":
            continue
        text = owner_facing_text(alert.get("title"), limit=20)
        detail = owner_facing_text(alert.get("message"), limit=60)
        lines.append(f"· 系统：{text + '，' if text else ''}{detail}" if detail or text else "· 系统出了故障，请看运行状态页")
    return lines


def format_anomaly_section(anomalies: list[str] | None, system: list[str], unavailable: list[str]) -> list[str]:
    lines = [*system, *(anomalies or [])]
    if unavailable:
        lines.append(f"· 有几个数这会儿没读到：{'、'.join(unavailable)}，以页面为准")
    if anomalies is None:
        lines.append(f"· 异常清单这会儿没读到，请到“{ANOMALY_PAGE_LABEL}”页看")
    if not lines:
        return ["异常：无"]
    shown = lines[:ANOMALY_LINE_LIMIT + len(system)]
    rest = len(lines) - len(shown)
    return ["异常：", *shown, *([f"另有 {rest} 条在“{ANOMALY_PAGE_LABEL}”页。"] if rest else [])]


def _trim_report_text(text: str, *, limit: int = REPORT_TEXT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 24].rstrip() + "\n\n（日报已按企微消息长度截断）"


def format_daily_report(
    policy: DailyReportPolicy,
    *,
    target_date: date,
    generated_at: datetime,
    facts: dict[str, Any],
    title_label: str = DEFAULT_REPORT_TITLE,
) -> str:
    sections = policy.sections(facts)
    anomalies = facts.get("new_anomalies")
    health = facts.get("health_snapshot") or {}
    system = system_problem_lines(health)
    unavailable = list(sections.unavailable)
    if health.get("status") == "unavailable":
        unavailable.append("运行告警")
    problem_count = len(system) + len(anomalies or [])
    conclusion = "，".join(part for part in sections.conclusion if part) or "今天没有生产和出货记录"
    conclusion += (f"；新出异常 {problem_count} 条，见最后" if problem_count
                   else "；没有新出的异常" if anomalies is not None and not unavailable else "")

    title_text = str(title_label or "").strip() or DEFAULT_REPORT_TITLE
    lines = [
        f"{title_text}｜{target_date.month}月{target_date.day}日",
        f"{conclusion}。",
        "",
        *sections.lines,
        "",
        *format_anomaly_section(anomalies, system, unavailable),
    ]
    return _trim_report_text("\n".join(lines))


async def _new_anomalies(target_date: date) -> list[str] | None:
    from backend.modules.platform.agent_attention.public import read_work_queue

    try:
        queue = await read_with_one_retry(lambda: read_work_queue(None, category="business_anomaly"))
    except Exception:
        return None
    return new_anomaly_lines(queue, target_date=target_date)


async def _recorded_health(target_date: date) -> dict[str, Any]:
    """截至业务日最后一次运行通知。恢复通知为普通级，同一故障发给多人只取最后一份。"""
    from .supervisor_wechat_event_service import find_wechat_events

    until = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=LOCAL_TZ)
    events = await find_wechat_events(direction="outbound", event_type="runtime_alert",
                                     source_prefix="runtime_health_alert", until=until, limit=1)
    alerts = []
    if events and events[0]["severity"] == "critical":
        heading = str(events[0]["content"]).splitlines()
        title = heading[0].removeprefix("BizHub告警：") if heading else ""
        alerts.append({"severity": "critical", "title": title or "最近一次运行检查有告警"})
    return {"source": "Communication", "coverage": "最近一次已登记的运行通知",
            "recorded_at": events[0]["created_at"] if events else None,
            "status": "ok" if events else "unavailable", "alerts": alerts}


async def build_daily_report(
    policy: DailyReportPolicy,
    *,
    target_date: date | None = None,
    title_label: str = DEFAULT_REPORT_TITLE,
) -> SupervisorDailyReport:
    actual_date = target_date or local_today()
    generated_at = datetime.now(LOCAL_TZ)

    facts = dict(await policy.read_facts(actual_date))
    try:
        facts["health_snapshot"] = await read_with_one_retry(lambda: _recorded_health(actual_date))
    except Exception:
        facts["health_snapshot"] = {"source": "Communication", "status": "unavailable", "alerts": []}
    facts["new_anomalies"] = await _new_anomalies(actual_date)
    return SupervisorDailyReport(
        target_date=actual_date,
        generated_at=generated_at,
        facts=facts,
        text=format_daily_report(
            policy,
            target_date=actual_date,
            generated_at=generated_at,
            facts=facts,
            title_label=title_label,
        ),
    )
