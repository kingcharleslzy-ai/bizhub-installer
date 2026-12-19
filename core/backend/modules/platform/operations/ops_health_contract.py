"""Shared operations-health contract helpers.

This module is intentionally pure: it does not call browsers, query the
database, or send notifications. Collectors and pages can use it to translate
one normalized source status into the runtime-health and UI coverage shapes;
coverage names resolve through the enabled external-sync providers' slots.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any


STATUS_WORDS = {
    "ok": "正常",
    "warning": "观察",
    "error": "异常",
    "critical": "严重",
    "blocked": "需人工",
    "unknown": "未知",
}


BUSINESS_TZ = timezone(timedelta(hours=8))
_MAX_SCAN_DAYS = 400


@dataclass(frozen=True)
class SyncSchedule:
    """一个外部同步多久跑一次，以及晚多久算“没按时”、错过几次算“需人工”。

    两种节奏二选一：``times`` 固定时刻（``weekdays`` 限定星期几，0=周一）；或
    ``every_minutes`` 在每天 ``window`` 时段内按整点对齐每隔 N 分钟。``grace_minutes``
    是每次该跑之后允许的完成时间；``overdue_after_missed`` 是连续错过几次就要人处理。
    """

    label: str
    times: tuple[time, ...] = ()
    every_minutes: int = 0
    window: tuple[time, time] = (time(0, 0), time(23, 59))
    weekdays: frozenset[int] = frozenset(range(7))
    grace_minutes: int = 30
    overdue_after_missed: int = 2

    def __post_init__(self) -> None:
        if bool(self.times) == bool(self.every_minutes):
            raise ValueError("sync_schedule_requires_times_or_interval")
        if not self.weekdays or self.overdue_after_missed < 1:
            raise ValueError("sync_schedule_invalid")

    def _day_slots(self, day: date) -> list[datetime]:
        if day.weekday() not in self.weekdays:
            return []
        if self.times:
            clocks = sorted(self.times)
        else:
            start = datetime.combine(day, self.window[0])
            end = datetime.combine(day, self.window[1])
            clocks = []
            while start <= end:
                clocks.append(start.time())
                start += timedelta(minutes=self.every_minutes)
        return [datetime.combine(day, clock, tzinfo=BUSINESS_TZ) for clock in clocks]

    def due_times_before(self, moment: datetime) -> Iterator[datetime]:
        """Scheduled runs at or before ``moment``, newest first."""

        day = moment.astimezone(BUSINESS_TZ).date()
        for offset in range(_MAX_SCAN_DAYS):
            for due in reversed(self._day_slots(day - timedelta(days=offset))):
                if due <= moment:
                    yield due

    def next_run(self, now: datetime) -> datetime | None:
        day = now.astimezone(BUSINESS_TZ).date()
        for offset in range(_MAX_SCAN_DAYS):
            for due in self._day_slots(day + timedelta(days=offset)):
                if due > now:
                    return due
        return None


def sync_freshness(now: datetime, last_success_at: datetime | None, schedule: SyncSchedule) -> dict[str, Any]:
    """One freshness rule for collectors, runtime health and both clients.

    A run is only expected once its scheduled time plus grace has passed, so a
    weekly or after-hours source is fresh until its next due run is missed.
    ``stale`` = missed the latest due run; ``overdue`` = missed
    ``overdue_after_missed`` runs in a row (needs a person); ``unknown`` = no
    success recorded. Interval collectors are not clock-aligned, so a success
    up to one interval before a due slot still covers it.
    """

    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    success = None if last_success_at is None else (
        last_success_at if last_success_at.tzinfo else last_success_at.replace(tzinfo=UTC)
    )
    age = None if success is None else max(0, round((now - success).total_seconds() / 60, 1))
    slack = timedelta(minutes=schedule.every_minutes)
    missed: list[datetime] = []
    if success is not None:
        for due in schedule.due_times_before(now - timedelta(minutes=schedule.grace_minutes)):
            if success >= due - slack or len(missed) >= schedule.overdue_after_missed:
                break
            missed.append(due)
    status = (
        "unknown" if success is None
        else "fresh" if not missed
        else "overdue" if len(missed) >= schedule.overdue_after_missed
        else "stale"
    )
    return {
        "status": status,
        "age_minutes": age,
        "missed_runs": len(missed),
        "missed_due_at": missed[0].isoformat(timespec="seconds") if missed else None,
        "grace_minutes": schedule.grace_minutes,
        "overdue_after_missed": schedule.overdue_after_missed,
    }


FRESHNESS_WORDS = {
    "fresh": "按时",
    "stale": "没按时更新",
    "overdue": "连续多次没同步成功",
    "unknown": "尚无成功记录",
}


def external_sync_runtime_key(source_key: Any) -> str:
    key = str(source_key or "").strip()
    return f"external_sync_{key or 'unknown'}"


def external_sync_coverage_name(source_key: Any, display_name: Any = None) -> str:
    key = str(source_key or "").strip()
    fallback = str(display_name or key or "外部采集").strip()
    if not key:
        return fallback
    from .external_sync_providers import external_sync_sources

    for source in external_sync_sources():
        if source.key == key:
            return source.coverage_name or fallback
    return fallback


def normalize_health_status(value: Any, *, hard_failure: bool = False) -> str:
    if hard_failure:
        return "error"
    text = str(value or "unknown").strip().lower()
    if text in {"ok", "warning", "error", "critical", "blocked"}:
        return "error" if text in {"critical", "blocked"} else text
    return "unknown"


def status_word(value: Any) -> str:
    return STATUS_WORDS.get(str(value or "unknown").strip().lower(), "未知")


def _source_reason(source: dict[str, Any]) -> str:
    display_name = str(source.get("display_name") or external_sync_coverage_name(source.get("source_key"))).strip()
    message = str(source.get("error_message_zh") or "").strip()
    if not message:
        status = str(source.get("status") or source.get("severity") or "unknown").strip()
        message = f"状态={status}"
    return f"{display_name}：{message}"


def external_sync_source_alert_reason(source: dict[str, Any]) -> str:
    reason = str(source.get("alert_reason_zh") or "").strip()
    if reason:
        return reason
    return _source_reason(source)


def external_sync_source_to_runtime_service(source: dict[str, Any]) -> dict[str, Any]:
    hard_failure = bool(source.get("hard_failure"))
    status = normalize_health_status(source.get("severity"), hard_failure=hard_failure)
    reasons: list[str] = []
    if status != "ok":
        reasons.append(external_sync_source_alert_reason(source))
    return {
        "status": status,
        "hard_failure": hard_failure,
        "alert_eligible": bool(source.get("alert_eligible")),
        "source_key": source.get("source_key"),
        "display_name": source.get("display_name"),
        "checked_at": source.get("checked_at"),
        "last_success_at": source.get("last_success_at"),
        "last_data_at": source.get("last_data_at"),
        "freshness": source.get("freshness") or {},
        "error_code": source.get("error_code"),
        "reasons": reasons,
    }


def external_sync_sources_to_runtime_services(sources: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        key = external_sync_runtime_key(source.get("source_key"))
        services[key] = external_sync_source_to_runtime_service(source)
    return services


def _format_optional(label: str, value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return f"{label}：{text.replace('T', ' ')[:16]}"


def external_sync_source_to_health_coverage(source: dict[str, Any]) -> dict[str, Any]:
    hard_failure = bool(source.get("hard_failure"))
    status = normalize_health_status(source.get("severity"), hard_failure=hard_failure)
    source_key = source.get("source_key")
    name = external_sync_coverage_name(source_key, source.get("display_name"))
    freshness = source.get("freshness") if isinstance(source.get("freshness"), dict) else {}
    freshness_text = FRESHNESS_WORDS.get(str(freshness.get("status")), "未更新")
    age = freshness.get("age_minutes")
    if age is not None:
        freshness_text = f"{freshness_text}，约 {age} 分钟"
    parts = [
        f"状态：{status_word('blocked' if source.get('needs_human') else status)}",
        "来源：外部采集中心",
        _format_optional("最近成功", source.get("last_success_at")),
        _format_optional("最近数据", source.get("last_data_at")),
        str((source.get("detail") or {}).get("data_summary_zh") or ""),
        f"数据新鲜度：{freshness_text}",
    ]
    error_message = str(source.get("error_message_zh") or "").strip()
    if error_message:
        parts.append(f"原因：{error_message}")
    human_action = str(source.get("human_action_zh") or "").strip()
    if human_action:
        parts.append(f"动作：{human_action}")
    return {
        "name": name,
        "status": status,
        "detail": "。".join(part for part in parts if part) + "。",
        "source_key": source_key,
        "hard_failure": hard_failure,
        "alert_eligible": bool(source.get("alert_eligible")),
        "checked_at": source.get("checked_at"),
        "last_success_at": source.get("last_success_at"),
        "last_data_at": source.get("last_data_at"),
        "business_page": (source.get("links") or {}).get("business_page") if isinstance(source.get("links"), dict) else None,
    }


def external_sync_sources_to_health_coverage(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [external_sync_source_to_health_coverage(source) for source in sources if isinstance(source, dict)]
