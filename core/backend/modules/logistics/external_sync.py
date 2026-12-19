"""顺丰 LaaS external-sync source provider.

The source declares its schedule and reports run facts (last success, real
failures); lateness and "需人工" are judged once by the platform
``_source_status``.
"""

from __future__ import annotations

import os
from datetime import datetime, time
from pathlib import Path
from typing import Any

from backend.modules.material_inventory.public import logistics_policy
from backend.modules.platform.operations.public import (
    MAC_STATE_ROOT,
    OK_STATUSES,
    ExternalSyncContext,
    ExternalSyncContribution,
    ExternalSyncSource,
    SyncSchedule,
    _browser_tab_detail,
    _confirmed_failure,
    _first_existing,
    _iso,
    _parse_datetime,
    _safe_int,
    _safe_stat_mtime,
    _source_status,
)

SF_LAAS_ROUTE_SYNC_PATH_ENV = "BIZHUB_SF_LAAS_ROUTE_SYNC_PATH"
SF_LAAS_LOGIN_HEALTH_PATH_ENV = "BIZHUB_SF_LAAS_LOGIN_HEALTH_PATH"
DEFAULT_MAC_SF_STATE_DIR = MAC_STATE_ROOT / "sf-laas-sync"
# 上班时段 08:00–18:30 每 10 分钟；连续错过 6 次（约 1 小时）要人处理。
SF_ROUTE_SCHEDULE = SyncSchedule(
    label="工作时段每 10 分钟；CDP 每 180 秒",
    every_minutes=10,
    window=(time(8, 0), time(18, 30)),
    grace_minutes=20,
    overdue_after_missed=6,
)
SF_ROUTE_HARD_FAILURE_STATUSES = {"login_required", "security_check_required"}
SF_ROUTE_HARD_FAILURE_MIN_CONSECUTIVE = 2
SF_ROUTE_FIRST_FAILURE_GRACE_MINUTES = 15


def _sf_laas_supervisor_detail(*, local_health_dir: Path) -> dict[str, Any]:
    configured_path = os.environ.get(SF_LAAS_LOGIN_HEALTH_PATH_ENV)
    candidates = [Path(configured_path).expanduser()] if configured_path else [
        local_health_dir / "sf_laas_login_health.json",
        DEFAULT_MAC_SF_STATE_DIR / "sf_laas_login_health.json",
    ]
    source_path, payload = _first_existing(candidates)
    if not payload:
        return {
            "status": "missing",
            "ok": False,
            "source_path": None,
            "expected_paths": [str(item) for item in candidates],
            "cutover_mode": "unknown",
            "cutover_status": "supervisor_health_missing",
            "cutover_message_zh": "supervisor 健康快照缺失，不能判断顺丰迁移状态",
        }

    checked_at = _parse_datetime(payload.get("checked_at"))
    shadow = payload.get("sf_route_shadow") if isinstance(payload.get("sf_route_shadow"), dict) else {}
    sync = payload.get("sf_route_sync") if isinstance(payload.get("sf_route_sync"), dict) else {}
    shadow_enabled = bool(shadow.get("enabled"))
    sync_enabled = bool(sync.get("enabled"))
    if sync_enabled:
        cutover_mode = "supervisor_active"
        cutover_status = "cutover_applied"
        message = "顺丰正式采集已由 external-sync supervisor 执行"
    elif shadow_enabled:
        cutover_mode = "shadow_observation"
        cutover_status = "waiting_shadow_audit"
        message = "顺丰迁移处于 shadow 观察中，旧顺丰后台仍负责正式采集"
    else:
        cutover_mode = "legacy_only"
        cutover_status = "shadow_disabled"
        message = "顺丰正式采集仍由旧 LaunchAgent 执行，supervisor shadow 未开启"

    return {
        "status": payload.get("status"),
        "ok": bool(payload.get("ok")),
        "source_path": str(source_path) if source_path else None,
        "checked_at": _iso(checked_at),
        "cutover_mode": cutover_mode,
        "cutover_status": cutover_status,
        "cutover_message_zh": message,
        "shadow_enabled": shadow_enabled,
        "shadow_status": shadow.get("status"),
        "shadow_next_due_after": shadow.get("next_due_after"),
        "sync_enabled": sync_enabled,
        "sync_status": sync.get("status"),
    }


def _sf_laas_status(now: datetime, *, local_health_dir: Path, browser_tabs: dict[str, Any] | None = None) -> dict[str, Any]:
    configured_path = os.environ.get(SF_LAAS_ROUTE_SYNC_PATH_ENV)
    candidates = [Path(configured_path).expanduser()] if configured_path else [
        local_health_dir / "sf_laas_route_sync.json",
        DEFAULT_MAC_SF_STATE_DIR / "sf_laas_route_sync.json",
    ]
    source_path, payload = _first_existing(candidates)
    links = {
        "business_page": "/logistics",
        "contract": "docs/current-contracts/logistics.md",
        "runbook": "docs/current-contracts/logistics.md#cdp-存活探测",
    }
    supervisor_detail = _sf_laas_supervisor_detail(local_health_dir=local_health_dir)
    if not payload:
        return _source_status(
            now=now,
            source_key="sf_laas",
            display_name="顺丰物流",
            ok=False,
            status="collector_unavailable",
            severity="warning",
            stage="liveness",
            checked_at=now,
            schedule=SF_ROUTE_SCHEDULE,
            links=links,
            error_code="snapshot_missing",
            error_message_zh="顺丰业务采集状态快照缺失",
            needs_human=False,
            human_action_zh=logistics_policy().sync_health_hint,
            detail={
                "expected_paths": [str(item) for item in candidates],
                "supervisor": supervisor_detail,
                "browser": _browser_tab_detail(browser_tabs or {}, "sf_laas"),
            },
        )

    checked_at = _parse_datetime(payload.get("checked_at"))
    last_success_at = _parse_datetime(payload.get("last_success_at"))
    collected_at = _parse_datetime(payload.get("collected_at"))
    raw_status = str(payload.get("status") or "").strip()
    status = raw_status if raw_status in OK_STATUSES else raw_status or "warning"
    severity = "ok" if raw_status in OK_STATUSES and payload.get("ok") is not False else "warning"
    error_code = None
    error_message = None
    needs_human = False
    human_action = None
    hard_failure = False
    consecutive_failures = _safe_int(payload.get("consecutive_failures"), 0)
    login_recovery_attempted = payload.get("login_recovery_attempted") is True
    awaiting_retry_confirmation = False
    if raw_status in SF_ROUTE_HARD_FAILURE_STATUSES:
        first_failed_at = _parse_datetime(payload.get("first_failed_at"))
        awaiting_retry_confirmation = (
            login_recovery_attempted
            and consecutive_failures < SF_ROUTE_HARD_FAILURE_MIN_CONSECUTIVE
        )
        if not awaiting_retry_confirmation:
            hard_failure = _confirmed_failure(
                now=now,
                checked_at=checked_at,
                first_failed_at=first_failed_at,
                consecutive_failures=consecutive_failures,
                min_consecutive=SF_ROUTE_HARD_FAILURE_MIN_CONSECUTIVE,
                grace_minutes=SF_ROUTE_FIRST_FAILURE_GRACE_MINUTES,
            )
        severity = "error" if hard_failure else "warning"
        error_code = raw_status
        if awaiting_retry_confirmation:
            error_message = "顺丰自动登录恢复未完成，等待冷却后的下一次真实重试确认"
        elif raw_status == "login_required":
            error_message = "顺丰专用浏览器需要重新登录" if hard_failure else "顺丰首次采集疑似需要重新登录，等待下一轮确认"
        else:
            error_message = "顺丰页面需要手动完成安全验证" if hard_failure else "顺丰首次采集疑似安全验证，等待下一轮确认"
        needs_human = hard_failure
        human_action = "打开顺丰专用 Chrome profile 检查登录或安全验证"
    elif payload.get("ok") is False and error_code is None:
        status = "warning"
        severity = "warning"
        error_code = str(payload.get("error") or "collector_failed")
        error_message = "顺丰业务采集失败，等待下一轮确认"

    return _source_status(
        now=now,
        source_key="sf_laas",
        display_name="顺丰物流",
        ok=severity == "ok",
        status=status,
        severity=severity,
        stage="collect",
        checked_at=checked_at or _safe_stat_mtime(source_path) or now,
        last_success_at=last_success_at,
        last_data_at=collected_at or last_success_at,
        schedule=SF_ROUTE_SCHEDULE,
        consecutive_failures=consecutive_failures,
        first_failed_at=_parse_datetime(payload.get("first_failed_at")),
        error_code=error_code,
        error_message_zh=error_message,
        needs_human=needs_human,
        human_action_zh=human_action,
        hard_failure=hard_failure,
        counts={
            "records_collected": _safe_int(payload.get("collected_orders"), 0),
            "records_imported": _safe_int((payload.get("import_result") or {}).get("imported"), 0)
            if isinstance(payload.get("import_result"), dict) else 0,
        },
        links=links,
        detail={
            "source_path": str(source_path) if source_path else None,
            "raw_status": raw_status,
            "status_counts": payload.get("status_counts") or {},
            "monthly_account_counts": payload.get("monthly_account_counts") or {},
            "skipped_import": payload.get("skipped_import"),
            "skipped_import_reason": payload.get("skipped_import_reason"),
            "login_recovery_attempted": login_recovery_attempted,
            "awaiting_retry_confirmation": awaiting_retry_confirmation,
            "supervisor": supervisor_detail,
            "browser": _browser_tab_detail(browser_tabs or {}, "sf_laas"),
        },
    )


async def _sf_laas_source_status(context: ExternalSyncContext) -> dict[str, Any]:
    return _sf_laas_status(
        context.now,
        local_health_dir=context.local_health_dir,
        browser_tabs=context.browser_tabs,
    )


def external_sync_contribution() -> ExternalSyncContribution:
    return ExternalSyncContribution(
        module_id="logistics",
        sources=(
            ExternalSyncSource(key="sf_laas", order=10, status=_sf_laas_source_status, coverage_name="顺丰物流同步"),
        ),
    )
