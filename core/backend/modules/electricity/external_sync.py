"""国家电网用电 external-sync source provider.

The source declares its schedule and reports run facts (last success, real
failures); lateness and "需人工" are judged once by the platform
``_source_status``.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from backend.modules.platform.operations.public import (
    BUSINESS_TZ,
    MAC_STATE_ROOT,
    ExternalSyncContext,
    ExternalSyncContribution,
    ExternalSyncSource,
    SyncSchedule,
    _browser_tab_detail,
    _first_existing,
    _parse_datetime,
    _safe_int,
    _safe_stat_mtime,
    _source_status,
)

logger = logging.getLogger(__name__)

SGCC_ELECTRICITY_STATUS_PATH_ENV = "BIZHUB_SGCC_ELECTRICITY_STATUS_PATH"
DEFAULT_MAC_SGCC_STATE_DIR = MAC_STATE_ROOT / "sgcc-95598-sync"
SGCC_SCHEDULE = SyncSchedule(
    label="每日 08:05 后最多一次；掉线恢复每日最多一次",
    times=(time(8, 5),),
    grace_minutes=90,
)
# 数据断档阈值：最新一天离今天超过 3 个自然日标黄，超过 4 天标红。
# 国网网站的日用电本来就晚两天才出（08:05 采到的最新是前天），零点到 08:05 之间正常就差 3 天，不算断数；
# 少采一次（差 4 天）才标黄。（所有者 2026-11-28“修掉”：原来超过 2 天就黄，每天早上都误报。）
SGCC_DATA_GAP_WARNING_DAYS = 3
SGCC_DATA_GAP_ERROR_DAYS = 4
SGCC_HARD_FAILURE_STATUSES = {
    "login_failed",
    "security_check_required",
    "import_failed",
    "browser_version_mismatch",
    "browser_unavailable",
    "webdriver_start_failed",
}


async def _sgcc_latest_data_dates(db: Any) -> dict[str, date | None]:
    """Formal-table data freshness: the dates of the newest imported rows.

    The collector heartbeat can stay ``ok`` while the page silently stops
    receiving data (2026-09-11..09-23 余额断数 13 天), so the runtime status
    also judges the actual data, not only the collector snapshot.
    """

    dates: dict[str, date | None] = {"usage_date": None, "balance_date": None}
    try:
        from .erpnext_records import read_points

        _, points = await read_points(groups=("usage", "balance"))
        dates["usage_date"] = points["usage"][0].usage_date if points["usage"] else None
        dates["balance_date"] = points["balance"][0].snapshot_date if points["balance"] else None
    except Exception:
        logger.exception("failed to read sgcc latest data dates for runtime status")
    return dates


def _sgcc_data_gap(
    now: datetime,
    latest_dates: dict[str, date | None],
) -> dict[str, Any] | None:
    """Return ``{"days", "kind_label", "latest"} `` when imported data is overdue.

    ``None`` means no judgement (never imported yet, or fresh). Yellow past
    ``SGCC_DATA_GAP_WARNING_DAYS`` natural days, red past
    ``SGCC_DATA_GAP_ERROR_DAYS`` (the thresholds already include SGCC's normal
    two-day publication delay for daily usage); a dataset that never imported
    at all is reported by the collector branches instead.
    """

    today = now.astimezone(BUSINESS_TZ).date()
    gap: dict[str, Any] | None = None
    for key, kind_label in (("balance_date", "余额快照"), ("usage_date", "日用电")):
        latest = latest_dates.get(key)
        if latest is None:
            continue
        lag_days = (today - latest).days
        if lag_days <= SGCC_DATA_GAP_WARNING_DAYS:
            continue
        if gap is None or lag_days > gap["days"]:
            gap = {"days": lag_days, "kind_label": kind_label, "latest": latest}
    return gap


def _sgcc_electricity_status(
    now: datetime,
    *,
    local_health_dir: Path,
    browser_tabs: dict[str, Any] | None = None,
    latest_data_dates: dict[str, date | None] | None = None,
) -> dict[str, Any]:
    configured_path = os.environ.get(SGCC_ELECTRICITY_STATUS_PATH_ENV)
    candidates = [Path(configured_path).expanduser()] if configured_path else [
        local_health_dir / "sgcc_electricity_sync.json",
        DEFAULT_MAC_SGCC_STATE_DIR / "sgcc_electricity_sync.json",
    ]
    source_path, payload = _first_existing(candidates)
    links = {
        "business_page": "/ops/electricity",
        "contract": "docs/current-contracts/external-sync-center.md",
        "runbook": "docs/current-contracts/external-sync-center.md#国网",
    }
    if not payload:
        return _source_status(
            now=now,
            source_key="sgcc_electricity",
            display_name="国家电网用电",
            ok=False,
            status="warning",
            severity="warning",
            stage="collect",
            checked_at=now,
            schedule=SGCC_SCHEDULE,
            links=links,
            error_code="not_connected",
            error_message_zh="国网状态快照缺失，电力业务页只能显示已入库历史数据",
            needs_human=False,
            human_action_zh="检查共享外部采集 supervisor 的国网每日同步状态",
            detail={
                "expected_paths": [str(item) for item in candidates],
                "browser": _browser_tab_detail(browser_tabs or {}, "sgcc_electricity"),
            },
        )
    checked_at = _parse_datetime(payload.get("checked_at")) or _safe_stat_mtime(source_path)
    last_success_at = _parse_datetime(payload.get("last_success_at"))
    status = str(payload.get("status") or ("ok" if payload.get("ok") else "warning"))
    ok = payload.get("ok") is True
    severity = "ok" if ok else "warning"
    needs_human = bool(payload.get("needs_human")) if not ok else False
    error_code = None if ok else str(payload.get("error_code") or status)
    error_message = None if ok else payload.get("error_message_zh") or "国网状态快照异常"
    hard_failure = bool(
        not ok
        and (
            needs_human
            or _safe_int(payload.get("consecutive_failures"), 0) >= 2
            or status in SGCC_HARD_FAILURE_STATUSES
        )
    )
    if hard_failure:
        severity = "error"
    data_gap = _sgcc_data_gap(now, latest_data_dates or {})
    human_action: str | None = None
    if data_gap is not None and not hard_failure:
        # 采集器心跳正常但正式表没有新数据：运行状态按断数标黄/红，不触发推送。
        ok = False
        status = "data_gap"
        severity = "error" if data_gap["days"] > SGCC_DATA_GAP_ERROR_DAYS else "warning"
        error_code = "sgcc_data_gap"
        error_message = (
            f"国网用电断数 {data_gap['days']} 天：{data_gap['kind_label']}最新 {data_gap['latest'].isoformat()}"
        )
        if severity == "error":
            human_action = "检查国网采集浏览器是否仍能取到数据，必要时手动补采并核对导入"
    return _source_status(
        now=now,
        source_key="sgcc_electricity",
        display_name="国家电网用电",
        ok=ok,
        status=status,
        severity=severity,
        stage=str(payload.get("stage") or "collect"),
        checked_at=checked_at,
        last_success_at=last_success_at,
        last_data_at=_parse_datetime(payload.get("last_data_at")) or last_success_at,
        schedule=SGCC_SCHEDULE,
        consecutive_failures=_safe_int(payload.get("consecutive_failures"), 0),
        first_failed_at=_parse_datetime(payload.get("first_failed_at")),
        error_code=error_code,
        error_message_zh=error_message,
        needs_human=needs_human,
        human_action_zh=human_action
        or (
            payload.get("human_action_zh")
            if isinstance(payload.get("human_action_zh"), str)
            else ("检查共享外部采集 supervisor 的国网每日同步和登录恢复状态" if hard_failure else None)
        ),
        hard_failure=hard_failure,
        counts=payload.get("counts") if isinstance(payload.get("counts"), dict) else {},
        freshness=(
            {
                "data_gap_days": data_gap["days"],
                "data_gap_kind": data_gap["kind_label"],
                "latest_balance_date": (latest_data_dates or {}).get("balance_date"),
                "latest_usage_date": (latest_data_dates or {}).get("usage_date"),
            }
            if data_gap is not None
            else {}
        ),
        links=links,
        detail={
            "source_path": str(source_path) if source_path else None,
            "company_keys": payload.get("company_keys") if isinstance(payload.get("company_keys"), list) else [],
            "companies": payload.get("companies") if isinstance(payload.get("companies"), list) else [],
            "collector": payload.get("collector") if isinstance(payload.get("collector"), dict) else {},
            "remote_import": payload.get("remote_import") if isinstance(payload.get("remote_import"), dict) else {},
            "login_recovery": payload.get("login_recovery") if isinstance(payload.get("login_recovery"), dict) else {},
            "browser": _browser_tab_detail(browser_tabs or {}, "sgcc_electricity"),
        },
    )


async def _sgcc_electricity_source_status(context: ExternalSyncContext) -> dict[str, Any]:
    latest_data_dates = await _sgcc_latest_data_dates(context.db)
    return _sgcc_electricity_status(
        context.now,
        local_health_dir=context.local_health_dir,
        browser_tabs=context.browser_tabs,
        latest_data_dates=latest_data_dates,
    )


def external_sync_contribution() -> ExternalSyncContribution:
    return ExternalSyncContribution(
        module_id="electricity",
        sources=(
            ExternalSyncSource(
                key="sgcc_electricity",
                order=40,
                status=_sgcc_electricity_source_status,
                coverage_name="国家电网用电",
            ),
        ),
    )
