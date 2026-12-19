"""Read-only control-plane status for external collectors.

By design this module never starts collectors, triggers imports, or writes
business facts. It only assembles the per-source status branches contributed by
the enabled modules into a small status payload for the operations page.
"""

from __future__ import annotations

from backend.config import settings
from backend.kernel.runtime.public import business_iso
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .ops_health_contract import (
    SyncSchedule,
    sync_freshness,
    external_sync_coverage_name,
    external_sync_runtime_key,
    external_sync_source_alert_reason,
)

from .external_sync_providers import ExternalSyncContext, external_sync_sources

EXTERNAL_SYNC_STATUS_DIR_ENV = "BIZHUB_EXTERNAL_SYNC_STATUS_DIR"
EXTERNAL_SYNC_BROWSER_TABS_PATH_ENV = "BIZHUB_EXTERNAL_SYNC_BROWSER_TABS_PATH"

DEFAULT_TENCENT_LOCAL_HEALTH_DIR = settings.deploy_path("data", "local-health")
# 采集器跑在 Mac 上时写状态的根目录，只作“没配专门路径、本机 local-health 也没有”时的最后一个候选；
# 正式机读 data/local-health，不走这里。目录名不写死在通用代码里：用 BIZHUB_MAC_STATE_ROOT 指定，默认通用名 bizhub
# （第五期 5.1 公开前清私有词；企业沿用老目录的在环境里写老目录即可）。
MAC_STATE_ROOT = Path(
    os.environ.get("BIZHUB_MAC_STATE_ROOT") or Path.home() / "Library" / "Application Support" / "bizhub"
).expanduser()
DEFAULT_MAC_EXTERNAL_BROWSER_STATE_DIR = MAC_STATE_ROOT / "external-sync-browser"

OK_STATUSES = {"ok", "unchanged", "imported"}


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    # 交给页面的时刻经内核统一出口带 +08:00；不带时区的按世界时（和 _parse_datetime 同口径，#3880）。
    return business_iso(value, naive="utc")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_stat_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        return None


def _confirmed_failure(
    *,
    now: datetime,
    checked_at: datetime | None,
    first_failed_at: datetime | None,
    consecutive_failures: int,
    min_consecutive: int,
    grace_minutes: int,
) -> bool:
    if consecutive_failures >= min_consecutive:
        return True
    first_seen = first_failed_at or checked_at
    if first_seen is None:
        return False
    return (now - first_seen.astimezone(UTC)).total_seconds() / 60 >= grace_minutes


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _local_health_dir() -> Path:
    configured = os.environ.get(EXTERNAL_SYNC_STATUS_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_TENCENT_LOCAL_HEALTH_DIR


def _first_existing(candidates: list[Path]) -> tuple[Path | None, dict[str, Any]]:
    for candidate in candidates:
        if candidate.is_file():
            payload = _read_json_file(candidate)
            if payload:
                return candidate, payload
    return None, {}


def _browser_tabs_payload(*, local_health_dir: Path) -> tuple[Path | None, dict[str, Any]]:
    configured_path = os.environ.get(EXTERNAL_SYNC_BROWSER_TABS_PATH_ENV)
    candidates = [Path(configured_path).expanduser()] if configured_path else [
        local_health_dir / "external_sync_browser_tabs.json",
        DEFAULT_MAC_EXTERNAL_BROWSER_STATE_DIR / "external_sync_browser_tabs.json",
    ]
    return _first_existing(candidates)


def _browser_tab_detail(payload: dict[str, Any], source_key: str) -> dict[str, Any]:
    tabs = payload.get("tabs") if isinstance(payload.get("tabs"), dict) else {}
    tab = tabs.get(source_key) if isinstance(tabs.get(source_key), dict) else {}
    observed_missing = payload.get("observed_missing_tabs") if isinstance(payload.get("observed_missing_tabs"), list) else []
    return {
        "browser_status": payload.get("status"),
        "browser_checked_at": payload.get("checked_at"),
        "browser_tab_present": bool(tab.get("present")) if tab else None,
        "browser_tab_created": bool(tab.get("created")) if tab else None,
        "browser_tab_required": bool(tab.get("required", True)) if tab else None,
        "browser_tab_observed_missing": source_key in observed_missing,
        "browser_tab_target": tab.get("target") if isinstance(tab.get("target"), dict) else None,
    }


_FAILED_SEVERITIES = frozenset({"error", "critical", "blocked"})


def _source_status(
    *,
    now: datetime,
    source_key: str,
    display_name: str,
    ok: bool,
    status: str,
    severity: str,
    stage: str,
    checked_at: datetime | None,
    schedule: SyncSchedule,
    links: dict[str, Any],
    last_success_at: datetime | None = None,
    last_data_at: datetime | None = None,
    consecutive_failures: int = 0,
    first_failed_at: datetime | None = None,
    error_code: str | None = None,
    error_message_zh: str | None = None,
    needs_human: bool = False,
    human_action_zh: str | None = None,
    counts: dict[str, Any] | None = None,
    freshness: dict[str, Any] | None = None,
    detail: dict[str, Any] | None = None,
    hard_failure: bool = False,
    alert_eligible: bool | None = None,
    alert_reason_zh: str | None = None,
) -> dict[str, Any]:
    """The one place that judges lateness and whether a person is needed.

    Adapters declare their schedule and report run facts: the last success,
    and ``needs_human`` / ``hard_failure`` only for a run that really failed and
    will not recover by itself. Lateness is never an adapter decision: missing
    the latest due run turns the source yellow; missing
    ``schedule.overdue_after_missed`` runs in a row also needs a person.
    """

    freshness = {**(freshness or {}), **sync_freshness(now, last_success_at, schedule)}
    late = freshness["status"] in {"stale", "overdue"}
    if severity == "ok" and freshness["status"] != "fresh":
        ok, severity = False, "warning"
        if late:
            status = freshness["status"]
            error_code = error_code or f"sync_{status}"
            missed_at = datetime.fromisoformat(freshness["missed_due_at"]).strftime("%m-%d %H:%M")
            error_message_zh = error_message_zh or (
                f"{missed_at} 该同步的还没有新数据" if status == "stale"
                else f"已连续 {freshness['missed_runs']} 次没同步成功，最近一次该在 {missed_at}"
            )
        else:
            status = "never_succeeded"
            error_code = error_code or "sync_never_succeeded"
            error_message_zh = error_message_zh or "尚无成功同步记录"
    needs_human = bool(
        needs_human
        or hard_failure
        or severity in _FAILED_SEVERITIES
        or freshness["status"] == "overdue"
    )
    if needs_human and not human_action_zh:
        human_action_zh = f"检查{display_name}的采集任务是否还在按时运行"
    item = {
        "source_key": source_key,
        "display_name": display_name,
        "category": "external_sync",
        "runtime_service_key": external_sync_runtime_key(source_key),
        "coverage_name": external_sync_coverage_name(source_key, display_name),
        "ok": ok,
        "status": status,
        "severity": severity,
        "stage": stage,
        "checked_at": _iso(checked_at),
        "last_success_at": _iso(last_success_at),
        "last_data_at": _iso(last_data_at),
        "next_run_at": _iso(schedule.next_run(now)),
        "schedule_label": schedule.label,
        "consecutive_failures": consecutive_failures,
        "first_failed_at": _iso(first_failed_at),
        "error_code": error_code,
        "error_message_zh": error_message_zh,
        "needs_human": needs_human,
        "human_action_zh": human_action_zh if needs_human else None,
        "hard_failure": bool(hard_failure),
        "alert_eligible": bool(hard_failure) if alert_eligible is None else bool(alert_eligible),
        "counts": counts or {},
        "freshness": freshness,
        "links": links,
        "detail": detail or {},
    }
    item["alert_reason_zh"] = alert_reason_zh or (external_sync_source_alert_reason(item) if item["alert_eligible"] else None)
    return item


def _latest_file_time(paths: list[Path]) -> datetime | None:
    values = [_safe_stat_mtime(path) for path in paths if path.is_file()]
    return max(values) if values else None


def _office_sync_result(logs: Path) -> tuple[str, str, datetime | None]:
    # 唯一定时入口分别追加轮次摘要和失败记录，手投也会改索引，不能用文件时间证明同步成功。
    def last(stream: str) -> dict:
        try:
            with (logs / f"sync.{stream}.log").open("rb") as file:
                file.seek(max(0, file.seek(0, 2) - 65536))
                row = json.loads(file.read().splitlines()[-1])
                return row if isinstance(row, dict) else {}
        except (OSError, ValueError, IndexError):
            return {}

    summary, error = last("stdout"), last("stderr")
    finished = _parse_datetime(summary.get("finished"))
    if error.get("started") and error["started"] >= str(summary.get("started") or ""):
        return ("部分失败" if error.get("failures") else "同步失败", "error",
                _parse_datetime(error.get("finished") or error["started"]))
    states = {r.get("status") for r in summary.get("sources") or [] if isinstance(r, dict)}
    if not states or not finished:
        return "暂无定时结果", "info", None
    if "offline_skipped" in states:
        return "来源离线", "notice", finished
    if states != {"synced"} or any((summary.get("counts") or {}).get(k) for k in ("batch_failed", "item_failed")):
        return "部分失败", "error", finished
    return "上轮成功", "done", finished


def _overall_status(sources: list[dict[str, Any]]) -> str:
    severities = {str(item.get("severity") or "") for item in sources}
    if "blocked" in severities:
        return "blocked"
    if "error" in severities:
        return "error"
    if "warning" in severities:
        return "warning"
    return "ok"


def _summary(sources: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(sources),
        "ok": sum(1 for item in sources if item.get("severity") == "ok"),
        "warning": sum(1 for item in sources if item.get("severity") == "warning"),
        "error": sum(1 for item in sources if item.get("severity") == "error"),
        "blocked": sum(1 for item in sources if item.get("severity") == "blocked"),
        "needs_human": sum(1 for item in sources if item.get("needs_human")),
        "hard_failure": sum(1 for item in sources if item.get("hard_failure")),
        "alert_eligible": sum(1 for item in sources if item.get("alert_eligible")),
        "stale": sum(1 for item in sources if (item.get("freshness") or {}).get("status") in {"stale", "overdue"}),
    }


_NEEDS_HUMAN_SEVERITIES = frozenset({"critical", "error", "blocked"})
_NEEDS_HUMAN_STATUSES = frozenset({
    "blocked",
    "login_required",
    "security_check_required",
    "collector_unavailable",
    "login_failed",
    "import_failed",
})


def external_sync_needs_human_count(payload: dict[str, Any]) -> int:
    """Sources that currently need a person (login, blocked, hard failure)."""

    sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
    source_count = sum(
        1
        for item in sources
        if isinstance(item, dict)
        and (
            bool(item.get("needs_human"))
            or str(item.get("severity") or "").lower() in _NEEDS_HUMAN_SEVERITIES
            or str(item.get("status") or "").lower() in _NEEDS_HUMAN_STATUSES
        )
    )
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    return max(source_count, int(summary.get("needs_human") or 0))


_UNREADABLE_SCHEDULE = SyncSchedule(label="—", every_minutes=24 * 60)


async def _status_or_unreadable(source: Any, context: ExternalSyncContext) -> dict[str, Any]:
    """一项的运行记录读不到（账本拒绝、连不上）：这一项照实标“读不到”，不拖垮整页状态（通用站首日真机 500，12-12）。"""
    from .erpnext_client import LedgerError, LedgerUnavailable

    try:
        return await source.status(context)
    except (LedgerError, LedgerUnavailable, PermissionError) as exc:
        logging.getLogger(__name__).warning("external sync source %s unreadable: %s", source.key, type(exc).__name__)
        return _source_status(
            now=context.now, source_key=source.key, display_name=source.coverage_name or source.key, ok=False,
            status="unreadable", severity="warning", stage="read", checked_at=context.now,
            schedule=_UNREADABLE_SCHEDULE, links={}, error_code="status_unreadable",
            error_message_zh="这一项的运行记录暂时读不到", alert_eligible=False,
        )


# 回包里的服务器本机绝对路径（状态文件位置、采集器写进快照的浏览器目录、报表目录、命令输出里的路径）
# 一律只留文件名：路径里有用户主目录、部署目录和仓库名，登录用户都看得到，通用站空白机录包时也被安装器扫描挡下（#4385）。
# 各采集来源只管照实读，脱敏在这一个汇总出口做一次；"/ops/electricity" 这类页面链接不以这些系统目录开头，不受影响。
_LOCAL_ABSOLUTE_PATH_RE = re.compile(
    r"(?<![\w.:/-])/(?:home|Users|root|opt|srv|var|private|tmp|Volumes|mnt|Library)/[^\"'\n\r\t<>|]*"
)


def _strip_local_paths(value: Any) -> Any:
    if isinstance(value, str):
        return _LOCAL_ABSOLUTE_PATH_RE.sub(lambda match: os.path.basename(match.group(0).rstrip("/")), value)
    if isinstance(value, dict):
        return {key: _strip_local_paths(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip_local_paths(item) for item in value]
    return value


def _wecom_archive_ingest_path() -> Path:
    return settings.deploy_path("state", "wecom_archive_ingest_status.json")


def allowed_external_connector_keys() -> list[str]:
    from backend.architecture.platform_module_public import module_is_enabled

    keys = [source.key for source in external_sync_sources()]
    if module_is_enabled("finance_evidence") and "tax_bundle" not in keys:
        keys.append("tax_bundle")
    if _wecom_archive_ingest_path().is_file() and "wecom_archive" not in keys:
        keys.append("wecom_archive")
    return keys


def _clean_note(text: Any) -> str:
    raw = str(text or "").strip()
    return "" if not raw or raw == "—" else raw.replace("status=", "状态：").replace("CDP ", "浏览器探活")


def _hub_row(key: str, label: str, enabled: bool, status_zh: str, meaning: str, note_zh: str = "",
             *, last_success_at: str | None = None, always_on: bool = False, **extra: Any) -> dict[str, Any]:
    return {"key": key, "label": label, "always_on": always_on, "enabled": enabled, "status_zh": status_zh,
            "meaning": meaning, "last_success_at": last_success_at, "note_zh": note_zh, **extra}


def build_connector_hub_payload(*, sources: list[dict[str, Any]], local_health_dir: Path | None = None) -> dict[str, Any]:
    """统一连接器中心汇总（网页设置页与总管任务板同源读取，零客户私有词）。"""
    from backend.architecture.platform_module_public import module_is_enabled
    from backend.modules.platform.evidence.public import DEFAULT_STIGNORE_TEMPLATE
    from backend.modules.platform.message_operations.public import connector_switch_enabled, load_ai_patrol_push_state
    from backend.modules.platform.source_ingress.public import intake_channel_status

    health_dir = local_health_dir or _local_health_dir()
    sw = load_ai_patrol_push_state()
    inbound = [_hub_row("direct", "网页与手机直投", True, "常开就绪", "done",
                        "电脑网页与手机端随时拍照、上传文件直投记账", always_on=True)]
    for ch in intake_channel_status():
        key = f"{ch.get('channel')}_intake"
        on, st, reason = connector_switch_enabled(key, sw), str(ch.get("state") or "disabled"), _clean_note(ch.get("reason"))
        unconfigured = reason in {"未配置已禁用", "未装官方客户端"}
        if unconfigured:
            sz, mn, note = "未配置", "info", ("尚未安装通道客户端" if "客户端" in reason else "填妥平台应用凭据后即可启用")
        elif not on:
            sz, mn, note = "已关闭", "info", "已在连接器中心暂停收件"
        elif st == "ready":
            sz, mn, note = "运行正常", "done", "已接通自动收件"
        elif st == "connecting":
            sz, mn, note = "连接中", "plan", "后台正在建立连接"
        else:
            sz, mn, note = "连接异常", "error", "连接中断，请核对应用授权与网络"
        raw_label = str(ch.get("label") or "消息收件")
        label = raw_label if raw_label.endswith("收件") else f"{raw_label}收件"
        inbound.append(_hub_row(key, label, False if unconfigured else on, sz, mn, note,
                                last_success_at=_iso(_parse_datetime(ch.get("last_success_at"))), unconfigured=unconfigured))

    off_on = connector_switch_enabled("office_folder_sync", sw)
    office = settings.deploy_path("data", "office-sync")
    activity = _latest_file_time([health_dir / "office_folder_sync.json", office / "index/office_sync_v2_state.sqlite",
                                  office / "index/office_folder_inbox.sqlite"])
    status, meaning, finished = _office_sync_result(office / "logs")
    inbound.append(_hub_row("office_folder_sync", "办公文件夹同步", off_on,
                            status if off_on else "已关闭", meaning if off_on else "info",
                            "支持只读同步镜像目录与下方一次性文件批量投递" if off_on else "已暂停自动扫描与网页投递",
                            last_success_at=_iso(finished) if meaning == "done" else None,
                            last_run_at=_iso(finished), last_activity_at=_iso(activity)))
    outbound = [
        _hub_row(key, label, bool(sw.get(key)), "已开启" if sw.get(key) else "已关闭",
                 "done" if sw.get(key) else "info", on_note if sw.get(key) else off_note,
                 confirm_reopen=confirm, on_note_zh=on_note, off_note_zh=off_note)
        for key, label, confirm, on_note, off_note in (
            ("wechat_push_enabled", "微信追问", True, "AI 读单有疑问时发到群里追问；重新打开须所有者本人确认", "关闭后 AI 新的追问不再发微信，重新打开也不会补发"),
            ("runtime_alert_enabled", "运行严重告警", False, "后台连续故障或外部通道中断时发送运行告警", "关闭后运行告警暂停外发，问题持续时重开会恢复提醒"),
            ("daily_brief_push_enabled", "早晚报推送", False, "按排班定时推送经营早晚报摘要", "关闭后早晚报暂停定时外发"),
        )
    ]

    packs = []
    for src in sources:
        key, on, sev = f"ext:{src.get('source_key')}", connector_switch_enabled(f"ext:{src.get('source_key')}", sw), str(src.get("severity") or "")
        sched, err = _clean_note(src.get("schedule_label")), _clean_note(src.get("error_message_zh") or src.get("human_action_zh"))
        if not on:
            sz, mn, note = "已关闭", "info", "已暂停该项外部采集"
        elif sev == "ok":
            sz, mn, note = "运行正常", "done", f"排班：{sched}" if sched else "按排班正常同步"
        elif sev == "warning":
            sz, mn, note = "待留意", "notice", err or "最近一轮尚未更新"
        elif sev in _FAILED_SEVERITIES:
            sz, mn, note = "需要处理", "error", err or "采集遇到异常，请检查登录或网络"
        else:
            sz, mn, note = "待核对", "info", err or "尚无同步记录"
        packs.append(_hub_row(key, str(src.get("display_name") or "外部采集"), on, sz, mn, note,
                              last_success_at=src.get("last_success_at")))
    if module_is_enabled("finance_evidence"):
        tax_on = connector_switch_enabled("ext:tax_bundle", sw)
        packs.append(_hub_row("ext:tax_bundle", "电子税票批量导入", tax_on, "按需导入" if tax_on else "已关闭",
                              "done" if tax_on else "info",
                              "上传税务发票压缩包或版式原件自动验真归档" if tax_on else "已暂停电子税票批量导入"))
    if _wecom_archive_ingest_path().is_file():
        ing = _read_json_file(_wecom_archive_ingest_path())
        arc_on, arc_ok = connector_switch_enabled("ext:wecom_archive", sw), bool(ing.get("ok"))
        packs.append(_hub_row(
            "ext:wecom_archive", "企业微信会话存档", arc_on,
            ("运行正常" if arc_ok else "需要处理") if arc_on else "已关闭",
            ("done" if arc_ok else "error") if arc_on else "info",
            ("企业微信工作群与单聊会话存档增量拉取" if arc_ok else "最近一轮会话存档拉取异常") if arc_on else "已暂停会话存档拉取",
            last_success_at=_iso(_parse_datetime(ing.get("finished_at") or ing.get("recorded_at"))),
        ))
    return {"inbound": inbound, "outbound": outbound, "external_packs": packs,
            "stignore_template": DEFAULT_STIGNORE_TEMPLATE, "updated_at": sw.get("updated_at"), "updated_by": sw.get("updated_by")}


async def build_external_sync_status_payload(
    db: AsyncSession | None = None,
    *,
    now: datetime | None = None,
    local_health_dir: Path | None = None,
) -> dict[str, Any]:
    current = now or _now()
    health_dir = local_health_dir or _local_health_dir()
    browser_tabs_path, browser_tabs = _browser_tabs_payload(local_health_dir=health_dir)
    context = ExternalSyncContext(
        db=db,
        now=current,
        local_health_dir=health_dir,
        browser_tabs=browser_tabs,
    )
    sources = [await _status_or_unreadable(source, context) for source in external_sync_sources()]
    return _strip_local_paths({
        "checked_at": _iso(current),
        "status": _overall_status(sources),
        "summary": _summary(sources),
        "sources": sources,
        "connector_hub": build_connector_hub_payload(sources=sources, local_health_dir=health_dir),
        "contract": {
            "path": "docs/current-contracts/external-sync-center.md",
            "phase": "phase-1-to-3-control-plane",
            "read_only": True,
            "browser_tabs_path": str(browser_tabs_path) if browser_tabs_path else None,
        },
    })
