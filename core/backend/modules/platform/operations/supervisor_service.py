from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import (
    acting_agent,
    business_aware,
    business_iso,
)
from backend.modules.platform.agent_runtime.public import (
    bindings_in_digest_order,
    build_group_agent_runtime_snapshot,
    build_group_image_chain_snapshot,
    installed_agent_host,
)
from backend.timeutils import utc_now
from .erpnext_client import ErpClient
from .supervisor_health_coverage_service import (
    SUPERVISOR_HEALTH_COVERAGE_SCHEMA_VERSION,
    build_supervisor_health_coverage,
    build_supervisor_resident_ai_refs,
)
from .supervisor_policy import supervisor_policy

logger = logging.getLogger(__name__)
SUPERVISOR_SNAPSHOT_MAX_AGE_MINUTES = 15
SUPERVISOR_CRITICAL_PIPELINE_STALE_MINUTES = 30
SUPERVISOR_MESSAGE_GAP_ALERT_MINUTES = 90
SUPERVISOR_PENDING_REVIEW_WARNING_THRESHOLD = 8
SUPERVISOR_UI_FAILURE_LOOKBACK_HOURS = 12
SUPERVISOR_RUNTIME_ERROR_LOOKBACK_HOURS = 12
SUPERVISOR_CHECKER_TIMEOUT_SECONDS = 1.5
SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS = 24
WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION = (
    "wecom_archive_ingest_status.v1"
)
WORK_HOUR_START = 6
WORK_HOUR_END = 19
SUPERVISOR_SESSION_KEY = "primary"
SUPERVISOR_CLIPROXY_BASE_URL = settings.supervisor_cliproxy_base_url.rstrip("/")
SUPERVISOR_CLIPROXY_MODELS_URL = f"{SUPERVISOR_CLIPROXY_BASE_URL}/models"
SUPERVISOR_CLIPROXY_API_KEY = settings.supervisor_cliproxy_api_key
SUPERVISOR_ERROR_CATEGORY_MESSAGES = {
    "network": "总监暂时不可用：模型服务网络异常，请稍后重试。",
    "codex_auth": "总监暂时不可用：模型服务登录已失效，请重新登录后再试。",
    "codex_missing": "总监暂时不可用：CLIProxyAPI / Codex 运行环境缺失或配置不可用。",
    "model_auth": "总监暂时不可用：模型服务授权不可用，请检查服务凭据后再试。",
    "backend_error": "总监暂时不可用：总监后台执行异常，请稍后重试。",
}
SUPERVISOR_IMAGE_CHAIN_LABELS = {
    "growth": "生长图片链",
    "processing": "加工图片链",
    "trade": "采购销售图片链",
}
_supervisor_health_lock = asyncio.Lock()


def _trim_text(value: Any, limit: int = 240) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)]}…"


def _plain_failure_message(value: Any, *, fallback: str) -> str:
    text = _trim_text(value, limit=180)
    if not text:
        return fallback
    replacements = {
        "scheduled wechat pipeline": "企业微信定时采集",
        "wechat pipeline": "企业微信采集链",
        "decrypt refresh": "企微解密刷新",
        "live compatibility endpoint unavailable": "live 兼容入口不可用",
        "pending review": "待人工复核",
        "ingest": "采集入库",
        "failed": "失败",
        "timeout": "超时",
    }
    for raw, readable in replacements.items():
        text = re.sub(re.escape(raw), readable, text, flags=re.IGNORECASE)
    text = text.replace("企微解密刷新 失败", "企微解密刷新失败")
    return re.sub(r"\b[a-z]+_[a-z0-9_]+\b", lambda match: match.group(0).replace("_", " "), text)


def _compact_scheduled_run(payload: dict[str, Any]) -> dict[str, Any]:
    refresh = payload.get("refresh") or {}
    groups = payload.get("groups") or []
    compact_groups: list[dict[str, Any]] = []
    for item in groups[:8]:
        metrics = item.get("metrics") or {}
        preheat = item.get("preheat") or {}
        compact_item: dict[str, Any] = {
            "friend": item.get("friend"),
            "error": _trim_text(item.get("error"), limit=240),
            "imported_images": metrics.get("imported_images"),
            "pending_images_before": metrics.get("pending_images_before"),
            "preheat_ok": preheat.get("ok"),
            "preheat_status": preheat.get("status"),
        }
        compact_groups.append({k: v for k, v in compact_item.items() if v not in (None, "", [])})
    compact_refresh = {
        "ok": refresh.get("ok"),
        "detail": _trim_text(refresh.get("detail") or refresh.get("stderr"), limit=240),
    }
    return {
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "refresh": {k: v for k, v in compact_refresh.items() if v not in (None, "", [])},
        "groups": compact_groups,
    }


def _compact_manual_task(payload: dict[str, Any]) -> dict[str, Any]:
    compact = {
        "task_name": payload.get("task_name"),
        "status": payload.get("status"),
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "detail": _trim_text(payload.get("detail") or payload.get("stderr"), limit=240),
    }
    return {k: v for k, v in compact.items() if v not in (None, "", [])}


def _load_latest_wecom_archive_ingest_run() -> dict[str, Any]:
    status_path = Path(
        os.environ.get(
            "WECOM_ARCHIVE_INGEST_STATUS_PATH",
            str(settings.deploy_path("state", "wecom_archive_ingest_status.json")),
        )
    )
    if status_path.is_file():
        try:
            status_payload = json.loads(
                status_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": f"ingest_status_unreadable:{type(exc).__name__}",
            }
        if (
            not isinstance(status_payload, dict)
            or status_payload.get("schema_version")
            != WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION
        ):
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": "ingest_status_schema_invalid",
            }
        try:
            return {
                "source": "wecom_archive_live_ingest",
                "evidence_contract": (
                    WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION
                ),
                "evidence_source": "backend_state_file",
                "status_path": str(status_path),
                "run_id": status_payload.get("run_id"),
                "recorded_at": status_payload.get("recorded_at"),
                "started_at": status_payload.get("started_at"),
                "finished_at": status_payload.get("finished_at"),
                "status": status_payload.get("status"),
                "ok": bool(status_payload.get("ok")),
                "start_seq": int(
                    status_payload.get("start_seq") or 0
                ),
                "end_seq": int(status_payload.get("end_seq") or 0),
                "fetched_count": int(
                    status_payload.get("fetched_count") or 0
                ),
                "decrypted_count": int(
                    status_payload.get("decrypted_count") or 0
                ),
                "media_downloaded_count": int(
                    status_payload.get("media_downloaded_count") or 0
                ),
                "error_count": int(
                    status_payload.get("error_count") or 0
                ),
                "run_error": _trim_text(
                    status_payload.get("error"),
                    limit=240,
                ),
            }
        except (TypeError, ValueError):
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": "ingest_status_payload_invalid",
            }
    # 收件状态只看收件程序写的状态文件；存档影子库已拿掉（消息块第 1 步），没有状态文件就当还没跑过。
    return {}


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _reconcile_scheduled_with_wecom_ingest(
    latest_scheduled: dict[str, Any],
    latest_ingest: dict[str, Any],
) -> dict[str, Any]:
    ingest_reference = _aware_utc(
        _parse_iso_datetime(latest_ingest.get("finished_at") or latest_ingest.get("started_at"))
    )
    scheduled_reference = _aware_utc(_scheduled_reference_time(latest_scheduled))
    scheduled_refresh = latest_scheduled.get("refresh") if isinstance(latest_scheduled.get("refresh"), dict) else {}
    scheduled_failed = bool(latest_scheduled) and scheduled_refresh.get("ok") is False
    ingest_is_newer = ingest_reference is not None and (
        scheduled_reference is None or ingest_reference > scheduled_reference
    )
    if not ingest_is_newer:
        return latest_scheduled
    ingest_refresh: dict[str, Any] = {}
    if latest_ingest.get("finished_at"):
        ingest_refresh["ok"] = bool(latest_ingest.get("ok"))
    if latest_ingest.get("status"):
        ingest_refresh["status"] = latest_ingest.get("status")
    if latest_ingest.get("run_error"):
        ingest_refresh["detail"] = latest_ingest.get("run_error")
    reconciled = {
        "source": "wecom_archive_live_ingest",
        "started_at": latest_ingest.get("started_at"),
        "finished_at": latest_ingest.get("finished_at"),
        "refresh": ingest_refresh,
        "groups": [],
    }
    if scheduled_failed:
        reconciled["superseded_failure"] = {
            "source": latest_scheduled.get("source") or "scheduled_pipeline",
            "finished_at": latest_scheduled.get("finished_at"),
            "detail": _trim_text(
                scheduled_refresh.get("detail") or scheduled_refresh.get("stderr"),
                limit=160,
            ),
        }
    return reconciled


def _snapshot_health_coverage(module_digests: dict[str, Any]) -> list[dict[str, Any]]:
    payload = module_digests.get("health_coverage") if isinstance(module_digests.get("health_coverage"), dict) else {}
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    return [item for item in items if isinstance(item, dict)]


def _snapshot_resident_ai_refs(module_digests: dict[str, Any]) -> dict[str, Any]:
    payload = (
        module_digests.get("resident_ai_observation_refs")
        if isinstance(module_digests.get("resident_ai_observation_refs"), dict)
        else {}
    )
    return payload


def _serialize_snapshot_payload(payload: dict[str, Any]) -> dict[str, Any]:
    module_digests = dict(payload.get("module_digests") or {})
    return {
        "overall_status": payload.get("overall_status") or "ok",
        "generated_at": payload.get("generated_at"),
        "status_text": payload.get("status_text") or "",
        "alerts": list(payload.get("alerts") or []),
        "checks": dict(payload.get("checks") or {}),
        "module_digests": module_digests,
        "health_coverage": list(payload.get("health_coverage") or _snapshot_health_coverage(module_digests)),
        "resident_ai_observation_refs": dict(
            payload.get("resident_ai_observation_refs") or _snapshot_resident_ai_refs(module_digests)
        ),
    }


def _deserialize_snapshot_row(row: "_StoredSnapshot") -> dict[str, Any]:
    payload, generated_at = row
    payload = payload if isinstance(payload, dict) else {}
    module_digests = dict(payload.get("module_digests") or {})
    alerts = list(payload.get("alerts") or [])
    overall_status = str(payload.get("overall_status") or "warning")
    return {
        "overall_status": overall_status,
        "generated_at": _beijing_iso(generated_at),
        "status_text": _status_text(overall_status, alerts),
        "alerts": alerts,
        "checks": dict(payload.get("checks") or {}),
        "module_digests": module_digests,
        "health_coverage": _snapshot_health_coverage(module_digests),
        "resident_ai_observation_refs": _snapshot_resident_ai_refs(module_digests),
    }


def _build_supervisor_snapshot_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    module_digests = dict(snapshot.get("module_digests") or {})
    return {
        "overall_status": snapshot.get("overall_status") or "ok",
        "generated_at": snapshot.get("generated_at"),
        "status_text": snapshot.get("status_text") or "",
        "alerts": list(snapshot.get("alerts") or []),
        "checks": {},
        "module_digests": module_digests,
        "health_coverage": list(snapshot.get("health_coverage") or _snapshot_health_coverage(module_digests)),
        "resident_ai_observation_refs": dict(
            snapshot.get("resident_ai_observation_refs") or _snapshot_resident_ai_refs(module_digests)
        ),
    }


def _compact_group_agent_for_snapshot(agent_payload: dict[str, Any]) -> dict[str, Any]:
    backoff = dict(agent_payload.get("backoff") or {})
    return {
        "label": agent_payload.get("label"),
        "status": agent_payload.get("status"),
        "summary": _trim_text(agent_payload.get("summary"), limit=240),
        "pending_count": int(agent_payload.get("pending_count") or 0),
        "pending_business_date_count": int(agent_payload.get("pending_business_date_count") or 0),
        "pending_business_dates": list(agent_payload.get("pending_business_dates") or [])[:8],
        "oldest_pending_at": agent_payload.get("oldest_pending_at"),
        "newest_pending_at": agent_payload.get("newest_pending_at"),
        "oldest_pending_minutes": agent_payload.get("oldest_pending_minutes"),
        "latest_queue_activity_at": agent_payload.get("latest_queue_activity_at"),
        "queue_quiet_seconds": agent_payload.get("queue_quiet_seconds"),
        "queue_quiet_remaining_seconds": agent_payload.get("queue_quiet_remaining_seconds"),
        "queue_ready_age_minutes": agent_payload.get("queue_ready_age_minutes"),
        "settling_business_dates": list(agent_payload.get("settling_business_dates") or [])[:8],
        "durable_running_business_dates": list(
            agent_payload.get("durable_running_business_dates") or []
        )[:8],
        "backoff": {
            "consecutive_failures": int(backoff.get("consecutive_failures") or 0),
            "failure_category": backoff.get("failure_category"),
            "first_failed_at": backoff.get("first_failed_at"),
            "next_retry_at": backoff.get("next_retry_at"),
            "last_error": _trim_text(backoff.get("last_error"), limit=240),
            "last_failed_at": backoff.get("last_failed_at"),
            "last_success_at": backoff.get("last_success_at"),
            "failure_duration_seconds": backoff.get("failure_duration_seconds"),
            "model_retryable": bool(backoff.get("model_retryable")),
            "model_alert_after_seconds": backoff.get("model_alert_after_seconds"),
            "alert_eligible": bool(backoff.get("alert_eligible")),
            "circuit_open": bool(backoff.get("circuit_open")),
            "circuit_opened_at": backoff.get("circuit_opened_at"),
            "backoff_active": bool(backoff.get("backoff_active")),
        },
    }


def _group_agent_alert_title(agent_name: str, agent_payload: dict[str, Any]) -> str:
    label = str(agent_payload.get("label") or agent_name)
    backoff = dict(agent_payload.get("backoff") or {})
    if backoff.get("alert_eligible"):
        return f"{label} 持续失败"
    if backoff.get("backoff_active"):
        return f"{label} 正在退避重试"
    return f"{label} 队列阻塞"


def _group_agent_alert_message(agent_payload: dict[str, Any]) -> str:
    pending_count = int(agent_payload.get("pending_count") or 0)
    backoff = dict(agent_payload.get("backoff") or {})
    failures = int(backoff.get("consecutive_failures") or 0)
    next_retry_at = str(backoff.get("next_retry_at") or "").strip()
    last_error = _plain_failure_message(backoff.get("last_error"), fallback="")
    parts: list[str] = []
    if backoff.get("alert_eligible"):
        duration_minutes = round(
            float(backoff.get("failure_duration_seconds") or 0) / 60,
            1,
        )
        parts.append(
            f"当前还有 {pending_count} 条待消费，连续失败 {failures} 次，"
            f"已持续 {duration_minutes} 分钟。"
        )
    elif backoff.get("backoff_active"):
        parts.append(f"当前还有 {pending_count} 条待消费，连续失败 {failures} 次，正在等待下一轮自动重试。")
    else:
        summary = _plain_failure_message(agent_payload.get("summary"), fallback="")
        parts.append(summary or f"当前还有 {pending_count} 条待消费，已超过阻塞阈值。")
    if next_retry_at:
        parts.append(f"下次重试时间：{next_retry_at}。")
    if last_error:
        parts.append(f"最近错误：{last_error}")
    return "".join(parts)


def _without_retired_wechat_probe(payload: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(payload or {})
    cleaned.pop("legacy_live_probe", None)
    cleaned.pop("live_probe", None)
    return cleaned


async def _build_group_agents_digest(db: AsyncSession) -> dict[str, Any]:
    try:
        from backend.modules.platform.agent_runtime.public import bindings_in_digest_order

        return await build_group_agent_runtime_snapshot(
            db=db,
            specs=[
                (binding.runtime_spec, binding.resolve_business_date)
                for binding in bindings_in_digest_order()
            ],
        )
    except Exception as exc:
        logger.exception("failed to build group agent digest")
        return {
            "status": "warning",
            "summary": f"群 agent 运行快照暂时不可用：{_trim_text(exc, limit=160)}",
            "blocked_agents": [],
            "queued_agents": [],
            "running_agents": [],
            "total_pending_count": 0,
            "agents": {},
        }


async def _build_image_chains_digest(db: AsyncSession) -> dict[str, Any]:
    try:
        from backend.modules.platform.agent_runtime.public import bindings_in_digest_order

        return await build_group_image_chain_snapshot(
            db=db,
            specs=[
                binding.runtime_spec
                for binding in bindings_in_digest_order()
            ],
            lookback_hours=SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS,
        )
    except Exception as exc:
        logger.exception("failed to build image chain digest")
        return {
            "status": "warning",
            "summary": f"图片链快照暂时不可用：{_trim_text(exc, limit=160)}",
            "lookback_hours": SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS,
            "total_issue_count": 0,
            "error_agents": [],
            "warning_agents": [],
            "agents": {},
        }


class SupervisorAgentRuntimeError(RuntimeError):
    def __init__(self, category: str, detail: str):
        self.category = category
        self.detail = detail
        super().__init__(detail)


def _is_work_hours(now: datetime | None = None) -> bool:
    current = now or datetime.now()
    return WORK_HOUR_START <= current.hour < WORK_HOUR_END
SUPERVISOR_BUSINESS_TZ = timezone(timedelta(hours=8))


def _beijing_iso(value: datetime | None) -> str | None:
    """总监表里存的世界时（``utc_now``，不带时区）交给页面：经内核统一出口带 +08:00（全站北京时间口径，#3880）。"""
    return business_iso(value, naive="utc")


def _iso(value: Any) -> str | None:
    # 巡检快照里的时刻都交给页面：不带时区的是程序记的世界时，经内核统一出口带 +08:00；群消息时间这类
    # 北京时间先用 business_aware 带上时区再进来（全站北京时间口径，#3880）。
    if value is None:
        return None
    if isinstance(value, datetime):
        return business_iso(value, naive="utc")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _status_text(overall_status: str, alerts: list[dict[str, Any]]) -> str:
    critical_count = sum(1 for item in alerts if item.get("severity") == "critical")
    warning_count = sum(1 for item in alerts if item.get("severity") == "warning")
    if critical_count:
        return f"当前有 {critical_count} 个关键异常，优先处理红色报警。"
    if warning_count:
        return f"当前有 {warning_count} 个待关注项。"
    return "当前主链运行正常。"


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _scheduled_reference_time(latest_scheduled: dict[str, Any]) -> datetime | None:
    for key in ("finished_at", "started_at"):
        parsed = _parse_iso_datetime(latest_scheduled.get(key))
        if parsed is not None:
            return parsed
    return None


async def _build_growth_daily_image_digest(
    db: AsyncSession, *, latest_scheduled: dict[str, Any], now: datetime | None = None,
) -> dict[str, Any]:
    builder = supervisor_policy().chat.build_growth_daily_image_digest
    if builder is None:
        return {}
    return await builder(db, latest_scheduled=latest_scheduled, now=now)


def _resolve_cliproxy_executable(value: str) -> str:
    candidate = Path(value)
    if candidate.is_file():
        return str(candidate.resolve())
    resolved = shutil.which(value)
    if resolved:
        return resolved
    raise SupervisorAgentRuntimeError("codex_missing", f"CLIProxyAPI executable not found: {value}")


def _probe_supervisor_cliproxy_sync() -> bool:
    try:
        with httpx.Client(
            timeout=httpx.Timeout(
                connect=float(settings.supervisor_cliproxy_connect_timeout_seconds),
                read=5.0,
                write=5.0,
                pool=5.0,
            ),
            trust_env=False,
        ) as client:
            response = client.get(
                SUPERVISOR_CLIPROXY_MODELS_URL,
                headers={
                    "Authorization": f"Bearer {SUPERVISOR_CLIPROXY_API_KEY}",
                    "Accept": "application/json",
                },
            )
        if response.status_code != 200:
            return False
        payload = response.json()
        return bool(payload.get("data"))
    except Exception:
        return False


async def _probe_supervisor_cliproxy() -> bool:
    return await asyncio.to_thread(_probe_supervisor_cliproxy_sync)


@contextlib.asynccontextmanager
async def _state_client():
    # Web、总监线程、后台巡检和一次性同步必须使用同一个私有 Note 所有者。
    with acting_agent(None):
        erp = ErpClient.from_settings()
    try:
        yield erp
    finally:
        await erp.close()


def _record(values):
    return SimpleNamespace(**{key: datetime.fromisoformat(value) if key.endswith("_at") and value else value
                              for key, value in values.items()})


def _runtime_key(session_key):
    return "bizhub:supervisor-runtime-state:" + session_key


async def _runtime_note(change=None):
    async with _state_client() as erp:
        note = await erp.private_note_state(_runtime_key(SUPERVISOR_SESSION_KEY), "总监运行状态", change)
    return _record(note["row"]) if note else None


def _initial_runtime(note):
    if "row" not in note:
        now = utc_now().isoformat()
        note["row"] = dict(session_key=SUPERVISOR_SESSION_KEY, runtime_status="uninitialized", codex_thread_id=None,
                           knowledge_fingerprint=None, last_ready_at=None, last_used_at=None, last_error_at=None,
                           last_error_category=None, last_error_detail=None, deep_turn_count=0, slow_start_streak=0,
                           last_first_visible_ms=None, created_at=now, updated_at=now)


async def _get_supervisor_runtime_state(*, db: AsyncSession | None = None, create: bool = True):
    return await _runtime_note(_initial_runtime if create else None)


async def _update_runtime(previous, transition, **kwargs):
    def change(note):
        _initial_runtime(note)
        row = _record(note["row"])
        # A probe only closes the incident it actually observed.
        if transition is _mark_runtime_state_probe_recovered and row.last_error_at != previous.last_error_at:
            return
        if transition(row, **kwargs) is False:
            return
        row.updated_at = utc_now()
        note["row"] = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in vars(row).items()}
    return await _runtime_note(change)


def _serialize_runtime_state(row: SimpleNamespace | None) -> dict[str, Any]:
    if row is None:
        return {
            "session_key": SUPERVISOR_SESSION_KEY,
            "runtime_status": "uninitialized",
            "thread_ready": False,
            "codex_thread_id": None,
            "last_ready_at": None,
            "last_used_at": None,
            "last_error_at": None,
            "last_error_category": None,
            "knowledge_fingerprint": None,
            "deep_turn_count": 0,
            "slow_start_streak": 0,
            "last_first_visible_ms": None,
        }
    return {
        "session_key": row.session_key,
        "runtime_status": row.runtime_status,
        "thread_ready": bool(row.codex_thread_id),
        "codex_thread_id": row.codex_thread_id,
        "last_ready_at": _iso(row.last_ready_at),
        "last_used_at": _iso(row.last_used_at),
        "last_error_at": _iso(row.last_error_at),
        "last_error_category": row.last_error_category,
        "knowledge_fingerprint": row.knowledge_fingerprint,
        "deep_turn_count": int(row.deep_turn_count or 0),
        "slow_start_streak": int(row.slow_start_streak or 0),
        "last_first_visible_ms": row.last_first_visible_ms,
    }


def _build_effective_runtime_state_view(
    runtime_state: dict[str, Any],
    *,
    cliproxy_ready: bool = False,
    cliproxy_bin_found: bool = True,
) -> dict[str, Any]:
    effective = dict(runtime_state)
    deepseek_required = "deepseek" in {
        settings.supervisor_tool_planner_provider,
        settings.supervisor_final_answer_provider,
    }
    effective.update(
        {
            "configured_tool_planner_provider": settings.supervisor_tool_planner_provider,
            "configured_final_answer_provider": settings.supervisor_final_answer_provider,
            "configured_model": (
                settings.supervisor_deepseek_model
                if deepseek_required
                else settings.agent_model
            ),
            "deepseek_required": deepseek_required,
            "deepseek_configured": bool(str(settings.deepseek_api_key or "").strip()),
            "provider_config_ready": (
                not deepseek_required or bool(str(settings.deepseek_api_key or "").strip())
            ),
            "technical_fallback_enabled": settings.supervisor_deepseek_fallback_enabled,
        }
    )
    if cliproxy_ready:
        effective["runtime_status"] = "ready"
        effective["last_error_at"] = None
        effective["last_error_category"] = None
        effective["thread_ready"] = False
        return effective
    runtime_status = str(effective.get("runtime_status") or "uninitialized").strip().lower()
    if not cliproxy_bin_found and runtime_status == "ready":
        effective["runtime_status"] = "stale"
        effective["thread_ready"] = False
    return effective


def _build_runtime_error_summary(
    runtime_state_row: SimpleNamespace | None,
    *,
    cliproxy_ready: bool = False,
    cliproxy_bin_found: bool = True,
) -> dict[str, Any] | None:
    if cliproxy_ready:
        return None
    runtime_is_error = bool(
        runtime_state_row and str(runtime_state_row.runtime_status or "").strip().lower() == "error"
    )
    if not runtime_is_error:
        return None
    if not cliproxy_bin_found:
        detected_at = runtime_state_row.last_error_at or runtime_state_row.last_used_at or utc_now()
        return {
            "category": "codex_missing",
            "message": _error_text_for_category("codex_missing"),
            "detected_at": _iso(detected_at),
        }

    if (
        runtime_state_row.last_error_at
        and runtime_state_row.last_error_at >= utc_now() - timedelta(hours=SUPERVISOR_RUNTIME_ERROR_LOOKBACK_HOURS)
    ):
        return {
            "category": runtime_state_row.last_error_category,
            "message": _error_text_for_category(str(runtime_state_row.last_error_category or "backend_error")),
            "detected_at": _iso(runtime_state_row.last_error_at),
        }
    return {
        "category": runtime_state_row.last_error_category or "backend_error",
        "message": _error_text_for_category(str(runtime_state_row.last_error_category or "backend_error")),
        "detected_at": _iso(runtime_state_row.last_error_at or runtime_state_row.last_used_at or utc_now()),
    }


def _build_supervisor_channel_digest(
    runtime_state: dict[str, Any],
    *,
    runtime_error: dict[str, Any] | None,
) -> dict[str, Any]:
    """Summarize the active WeChat supervisor answer path without sending messages."""

    runtime_status = str(runtime_state.get("runtime_status") or "uninitialized").strip().lower()
    thread_ready = bool(runtime_state.get("thread_ready"))
    cold_start_expected = not thread_ready and runtime_status in {"ready", "uninitialized"}
    payload = {
        "status": "ok",
        "transport": "clawbot_ilink",
        "summary": "ClawBot 微信总监问答链路未发现总监 runtime 错误。",
        "runtime_status": runtime_state.get("runtime_status"),
        "thread_ready": thread_ready,
        "cold_start_expected": cold_start_expected,
        "last_ready_at": runtime_state.get("last_ready_at"),
        "last_used_at": runtime_state.get("last_used_at"),
        "last_error_at": runtime_state.get("last_error_at"),
        "last_error_category": runtime_state.get("last_error_category"),
        "slow_start_streak": int(runtime_state.get("slow_start_streak") or 0),
        "last_first_visible_ms": runtime_state.get("last_first_visible_ms"),
        "configured_tool_planner_provider": runtime_state.get(
            "configured_tool_planner_provider"
        ),
        "configured_final_answer_provider": runtime_state.get(
            "configured_final_answer_provider"
        ),
        "configured_model": runtime_state.get("configured_model"),
        "provider_config_ready": runtime_state.get("provider_config_ready"),
        "technical_fallback_enabled": runtime_state.get(
            "technical_fallback_enabled"
        ),
        "health_decision": "read_only_runtime_state_only",
    }
    if runtime_error:
        payload.update(
            {
                "status": "error",
                "summary": runtime_error.get("message") or "总监 runtime 最近一次调用失败，微信问答可能返回异常。",
            }
        )
    elif runtime_status not in {"ready", "uninitialized"}:
        payload.update(
            {
                "status": "watch",
                "summary": f"总监 runtime 当前状态为 {runtime_status}，下一次微信问答可能需要冷启动或人工检查。",
            }
        )
    elif cold_start_expected:
        payload["summary"] = "ClawBot 微信总监问答链路为冷启动状态；健康巡检不主动唤醒线程，下一次用户提问时再初始化。"
    return payload


def _mark_runtime_state_probe_recovered(row: SimpleNamespace) -> bool:
    """Close a persisted runtime incident after the current backend probe recovers.

    A health probe is not a user invocation, so it must not advance
    ``last_used_at`` or ``last_ready_at``.  It only closes the error occurrence
    that the current probe has disproved.  A later foreground request failure
    can open a new occurrence through ``_mark_runtime_state_error``.
    """

    if str(row.runtime_status or "").strip().lower() != "error":
        return False
    row.runtime_status = "ready"
    row.codex_thread_id = None
    row.last_error_at = None
    row.last_error_category = None
    row.last_error_detail = None
    return True


async def _overdue_wechat_messages(groups: Mapping[str, Any]) -> list[int]:
    """近一天内读单真没跑完的群消息号（“群消息没读完”异常按它报，100% 只读）：没进批次排队超时、
    批次停在没跑完或整批技术隔离超时的才算，判法只在消息口 ``unresolved_open_messages`` 一处（事项 #404）。"""
    from backend.modules.platform.agent_runtime.public import source_cluster_store
    from backend.modules.platform.source_ingress.public import message_store

    now_utc = utc_now()
    site_now = datetime.now(SUPERVISOR_BUSINESS_TZ).replace(tzinfo=None)
    group_quiet_seconds: dict[str, int] = {}
    group_agent_names: dict[str, str] = {}
    group_business_date_resolvers: dict[str, Any] = {}
    for binding in bindings_in_digest_order():
        spec = binding.runtime_spec
        for group_name in spec.group_names:
            group_quiet_seconds[group_name] = int(getattr(spec, "queue_quiet_seconds", 0) or 0)
            group_agent_names[group_name] = str(spec.label)
            group_business_date_resolvers[group_name] = binding.resolve_business_date
    active_clusters = await source_cluster_store.list_clusters(
        statuses=("running", "promotion_running"),
        blobs=(),
    )
    active_agent_names = {
        str(cluster.agent_name)
        for cluster in active_clusters
        if cluster.lease_expires_at is not None
        and (
            cluster.lease_expires_at.astimezone(timezone.utc).replace(tzinfo=None)
            if cluster.lease_expires_at.tzinfo is not None
            else cluster.lease_expires_at
        ) > now_utc
    }
    overdue = await message_store.unresolved_open_messages(
        groups=groups,
        received_since=site_now - timedelta(days=1),
        now_utc=now_utc,
        group_quiet_seconds=group_quiet_seconds,
        group_agent_names=group_agent_names,
        group_business_date_resolvers=group_business_date_resolvers,
        active_agent_names=active_agent_names,
    )
    if not overdue:
        return overdue
    # 批次正按排定时间等库存的消息不是没读完：到点它会转值班台（那时由值班待办接管）；排定时间过了没人领的照常报。
    waiting = {
        str(member.source_ref)
        for cluster in await source_cluster_store.inventory_waiting_clusters(now_utc=now_utc, members=True)
        for member in cluster.members
    }
    return [number for number in overdue if f"wechat:{number}" not in waiting]


async def _build_wechat_ops_digest(db: AsyncSession, *, force_live_probe: bool = False) -> dict[str, Any]:
    _ = force_live_probe  # Compatibility parameter; legacy bridge live probing is retired.
    from backend.modules.platform.source_ingress.public import message_store

    async def latest_at(groups: list[str] | None = None) -> datetime | None:
        # 消息时间是北京时间、不带时区，带上时区再交出去：下面“消息断档”判断和值班页都把不带时区的当世界时（#3880）。
        newest = await message_store.list_messages(groups=groups, newest_first=True, limit=1)
        return business_aware(newest[0].occurred_at) if newest else None

    latest_message_at = await latest_at()
    from backend.modules.platform.agent_runtime.public import review_todo_store

    pending_reviews = await review_todo_store.count_reviews(review_todo_store.WECHAT, statuses=["pending"])
    group_latest: dict[str, str | None] = {}
    for group_name in dict.fromkeys(
        name for binding in bindings_in_digest_order() for name in binding.runtime_spec.group_names
    ):
        group_latest[group_name] = _iso(await latest_at([group_name]))
    overdue = await _overdue_wechat_messages(group_latest)
    # 小电脑图片补跑链 11-10 退役，不再有“最近一次图片链运行”记录（线上状态文件早已不存在）。
    latest_scheduled = _compact_scheduled_run({})
    latest_wecom_archive_ingest = _load_latest_wecom_archive_ingest_run()
    latest_scheduled = _reconcile_scheduled_with_wecom_ingest(
        latest_scheduled,
        latest_wecom_archive_ingest,
    )
    latest_manual = _compact_manual_task({})
    growth_daily_images = await _build_growth_daily_image_digest(db, latest_scheduled=latest_scheduled)
    async with _state_client() as erp:
        failures = await erp.private_note_state("bizhub:wechat-ui-failures", "微信界面故障")
    cutoff = utc_now() - timedelta(hours=SUPERVISOR_UI_FAILURE_LOOKBACK_HOURS)
    recent_ui_failures = sorted((row for row in map(_record, failures.values()) if row.created_at >= cutoff),
                                key=lambda row: (row.created_at, row.id), reverse=True)[:5]
    return {
        "latest_message_at": _iso(latest_message_at),
        "pending_reviews": int(pending_reviews),
        "overdue_message_ids": overdue,
        "groups": group_latest,
        "latest_scheduled_run": latest_scheduled,
        "latest_wecom_archive_ingest_run": latest_wecom_archive_ingest,
        "latest_manual_task": latest_manual,
        "growth_daily_images": growth_daily_images,
        "recent_ui_failures": [
            {
                "target_chat": row.target_chat,
                "final_status": row.final_status,
                "event_type": row.event_type,
                "detail": _trim_text(row.detail, limit=240),
                "created_at": _iso(row.created_at),
            }
            for row in recent_ui_failures
        ],
    }


async def _build_dashboard_digest(db: AsyncSession) -> dict[str, Any]:
    return await supervisor_policy().chat.require_digest("dashboard")(db)


async def build_supervisor_health_snapshot(
    db: AsyncSession | None, *, force_live_probe: bool = False, confirm_channel_failures: bool = False,
) -> dict[str, Any]:
    now = datetime.now()
    now_utc = datetime.now(timezone.utc)
    alerts: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}

    bindings = bindings_in_digest_order()
    wechat_enabled = bool(bindings)
    wechat_ops = _without_retired_wechat_probe(
        await _build_wechat_ops_digest(db, force_live_probe=force_live_probe)
    ) if wechat_enabled else {}
    dashboard_digest = await _build_dashboard_digest(db) if "dashboard" in supervisor_policy().chat.domain_digests else {}
    group_agents = await _build_group_agents_digest(db) if bindings else {}
    image_chains = await _build_image_chains_digest(db) if bindings else {}
    if "supervisor-agent" in installed_agent_host().contracts.query_policies or bool(settings.supervisor_cliproxy_base_url):
        runtime_state_row = await _get_supervisor_runtime_state(db=db, create=False)
        cliproxy_bin_found = True
        try:
            _resolve_cliproxy_executable(settings.supervisor_cliproxy_bin)
        except SupervisorAgentRuntimeError:
            cliproxy_bin_found = False
        runtime_status_is_error = bool(
            runtime_state_row and str(runtime_state_row.runtime_status or "").strip().lower() == "error"
        )
        cliproxy_ready = False
        if runtime_status_is_error or not cliproxy_bin_found:
            try:
                cliproxy_ready = await asyncio.wait_for(
                    _probe_supervisor_cliproxy(),
                    timeout=min(SUPERVISOR_CHECKER_TIMEOUT_SECONDS, 1.2),
                )
            except Exception:
                cliproxy_ready = False
        if cliproxy_ready and runtime_state_row is not None and runtime_state_row.runtime_status == "error":
            runtime_state_row = await _update_runtime(runtime_state_row, _mark_runtime_state_probe_recovered)
        runtime_state = _serialize_runtime_state(runtime_state_row)
        runtime_state = _build_effective_runtime_state_view(
            runtime_state,
            cliproxy_ready=cliproxy_ready,
            cliproxy_bin_found=cliproxy_bin_found,
        )
        runtime_error = _build_runtime_error_summary(
            runtime_state_row,
            cliproxy_ready=cliproxy_ready,
            cliproxy_bin_found=cliproxy_bin_found,
        )
        if not runtime_state.get("provider_config_ready", True):
            runtime_error = {
                "category": "configuration",
                "message": "总监已选择 DeepSeek，但服务端没有配置 DeepSeek API 授权。",
                "detected_at": _iso(now),
            }
        supervisor_channel = _build_supervisor_channel_digest(runtime_state, runtime_error=runtime_error)
    else:
        runtime_state = {"runtime_status": "unconfigured"}
        runtime_error = {}
        supervisor_channel = {"status": "disabled", "summary": "当前部署未配置总监问答能力。"}

    latest_scheduled = wechat_ops.get("latest_scheduled_run") or {}
    latest_scheduled_at = _scheduled_reference_time(latest_scheduled)
    stale_minutes: float | None = None
    if latest_scheduled_at is not None:
        aware_scheduled = latest_scheduled_at
        if aware_scheduled.tzinfo is None:
            aware_scheduled = aware_scheduled.replace(tzinfo=timezone.utc)
        stale_minutes = round((now_utc - aware_scheduled.astimezone(timezone.utc)).total_seconds() / 60, 1)

    checks["wechat_ops"] = wechat_ops
    checks["dashboard"] = dashboard_digest
    checks["group_agents"] = group_agents
    checks["image_chains"] = image_chains
    checks["supervisor_runtime"] = runtime_state
    checks["supervisor_channel"] = supervisor_channel

    unrecovered_failures = [
        item for item in wechat_ops.get("recent_ui_failures") or [] if str(item.get("final_status") or "") != "recovered"
    ]

    if wechat_enabled and _is_work_hours(now):
        pipeline_stale = latest_scheduled_at is None or (
            stale_minutes is not None and stale_minutes >= SUPERVISOR_CRITICAL_PIPELINE_STALE_MINUTES
        )
        latest_ingest = wechat_ops.get("latest_wecom_archive_ingest_run") or {}
        ingest_probe_unavailable = bool(latest_ingest.get("error"))
        latest_message_at = _parse_iso_datetime(wechat_ops.get("latest_message_at"))
        if latest_message_at is not None and latest_message_at.tzinfo is None:
            latest_message_at = latest_message_at.replace(tzinfo=timezone.utc)
        message_gap = False
        if latest_message_at is None:
            message_gap = True
        else:
            message_gap = (
                (now_utc - latest_message_at.astimezone(timezone.utc)).total_seconds() / 60
                >= SUPERVISOR_MESSAGE_GAP_ALERT_MINUTES
            )
        if (
            pipeline_stale
            and message_gap
            and not ingest_probe_unavailable
        ):
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "疑似微信掉线",
                    "message": (
                        "工作时段长时间无新消息，且企业微信定时采集已停更，疑似微信掉线；请检查云主机上的企微会话存档采集入库。"
                        if latest_scheduled_at
                        else "工作时段长时间无新消息，且企业微信定时采集没有最近运行记录，疑似微信掉线；请检查云主机上的企微会话存档采集入库。"
                    ),
                    "detected_at": _iso(latest_message_at) or _iso(latest_scheduled_at) or _iso(now),
                }
            )
        elif pipeline_stale and not ingest_probe_unavailable:
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "微信主链停更",
                    "message": (
                        "企业微信定时采集长时间没有更新，疑似主链停住。"
                        if latest_scheduled_at
                        else "企业微信定时采集当前没有任何最近运行记录。"
                    ),
                    "detected_at": _iso(latest_scheduled_at) or _iso(now),
                }
            )
        elif (
            latest_message_at is None
            and not ingest_probe_unavailable
        ):
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "微信链异常",
                    "message": "工作时段内没有检测到任何最近消息，疑似微信掉线；请检查云主机上的企微会话存档采集入库。",
                    "detected_at": _iso(now),
                }
            )

    refresh_ok = bool((latest_scheduled.get("refresh") or {}).get("ok", True))
    if latest_scheduled and not refresh_ok:
        alerts.append(
            {
                "severity": "critical",
                "module": "wechat_ops",
                "title": "企微解密刷新失败",
                "message": _plain_failure_message(
                    (latest_scheduled.get("refresh") or {}).get("detail")
                    or (latest_scheduled.get("refresh") or {}).get("stderr"),
                    fallback="企微解密刷新失败，请查看健康证据里的失败详情。",
                ),
                "detected_at": _iso(latest_scheduled_at) or _iso(now),
            }
        )

    growth_daily_images = wechat_ops.get("growth_daily_images") or {}
    if bool(growth_daily_images.get("should_alert")):
        alerts.append(
            {
                "severity": "warning",
                "module": "wechat_ops",
                "title": "生长群今日图片未入库",
                "message": str(
                    growth_daily_images.get("message")
                    or "生长群按规则每日应有图，但今天图片还没有进入解密或图片链。"
                ),
                "detected_at": growth_daily_images.get("settle_after") or _iso(now),
            }
        )

    if unrecovered_failures:
        sample = unrecovered_failures[0]
        alerts.append(
            {
                "severity": "critical",
                "module": "wechat_ops",
                "title": "微信界面故障未恢复",
                "message": f"{sample.get('target_chat') or '微信界面'} 最近出现 {sample.get('event_type') or '异常'}，请检查微信并重新登录。",
                "detected_at": sample.get("created_at"),
            }
        )

    # 群消息超时没读完不在这里报一般告警：它是“群消息没读完”异常，由系统问题同步按 overdue_message_ids 报（所有者 12-07）。

    if int(wechat_ops.get("pending_reviews") or 0) >= SUPERVISOR_PENDING_REVIEW_WARNING_THRESHOLD:
        alerts.append(
            {
                "severity": "warning",
                "module": "wechat_ops",
                "title": "待审消息堆积",
                "message": f"当前待人工复核消息已到 {int(wechat_ops.get('pending_reviews') or 0)} 条，需要人工处理。",
                "detected_at": _iso(now),
            }
        )

    if runtime_error:
        alerts.append(
            {
                "severity": "critical",
                "module": "supervisor",
                "title": "总监自身异常",
                "message": runtime_error.get("message") or "总监最近一次调用失败。",
                "detected_at": runtime_error.get("detected_at"),
            }
        )
    if supervisor_channel.get("status") == "error":
        alerts.append(
            {
                "severity": "critical",
                "module": "supervisor_channel",
                "title": "微信总监问答链路异常",
                "message": str(supervisor_channel.get("summary") or "ClawBot 微信总监问答链路当前不可用。"),
                "detected_at": supervisor_channel.get("last_error_at") or _iso(now),
            }
        )

    for agent_name in group_agents.get("blocked_agents") or []:
        agent_payload = (group_agents.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "critical",
                "module": agent_name,
                "title": _group_agent_alert_title(agent_name, agent_payload),
                "message": _group_agent_alert_message(agent_payload),
                "detected_at": agent_payload.get("oldest_pending_at") or _iso(now),
            }
        )

    for agent_name in image_chains.get("error_agents") or []:
        agent_payload = (image_chains.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "critical",
                "module": agent_name,
                "title": f"{SUPERVISOR_IMAGE_CHAIN_LABELS.get(agent_name, agent_name)}异常",
                "message": _plain_failure_message(agent_payload.get("summary"), fallback="图片链异常"),
                "detected_at": agent_payload.get("oldest_issue_at") or _iso(now),
            }
        )

    for agent_name in image_chains.get("warning_agents") or []:
        agent_payload = (image_chains.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "warning",
                "module": agent_name,
                "title": f"{SUPERVISOR_IMAGE_CHAIN_LABELS.get(agent_name, agent_name)}待关注",
                "message": _plain_failure_message(agent_payload.get("summary"), fallback="图片链待关注"),
                "detected_at": agent_payload.get("oldest_issue_at") or _iso(now),
            }
        )

    overall_status = "ok"
    if any(item.get("severity") == "critical" for item in alerts):
        overall_status = "critical"
    elif alerts:
        overall_status = "warning"

    payload = {
        "overall_status": overall_status,
        "generated_at": _iso(now),
        "status_text": _status_text(overall_status, alerts),
        "alerts": alerts,
        "checks": checks,
        "module_digests": {
            "wechat_ops": {
                "latest_message_at": wechat_ops.get("latest_message_at"),
                "pending_reviews": wechat_ops.get("pending_reviews"),
                "growth_daily_images": growth_daily_images,
            },
            "supervisor_channel": supervisor_channel,
            "group_agents": {
                "status": group_agents.get("status"),
                "summary": group_agents.get("summary"),
                "total_pending_count": group_agents.get("total_pending_count"),
                "blocked_agents": group_agents.get("blocked_agents") or [],
                "queued_agents": group_agents.get("queued_agents") or [],
                "running_agents": group_agents.get("running_agents") or [],
                "retrying_agents": group_agents.get("retrying_agents") or [],
                "agents": {
                    name: _compact_group_agent_for_snapshot(payload)
                    for name, payload in (group_agents.get("agents") or {}).items()
                },
            },
            "image_chains": {
                "status": image_chains.get("status"),
                "summary": image_chains.get("summary"),
                "lookback_hours": image_chains.get("lookback_hours"),
                "total_issue_count": image_chains.get("total_issue_count"),
                "error_agents": image_chains.get("error_agents") or [],
                "warning_agents": image_chains.get("warning_agents") or [],
            },
            "dashboard": dashboard_digest,
        },
    }
    if not wechat_enabled:
        for key in ("wechat_ops", "group_agents", "image_chains"):
            payload["checks"].pop(key, None)
            payload["module_digests"].pop(key, None)
    if not dashboard_digest:
        payload["checks"].pop("dashboard", None)
        payload["module_digests"].pop("dashboard", None)
    health_coverage = await build_supervisor_health_coverage(
        db,
        payload,
        latest_wecom_ingest_loader=_load_latest_wecom_archive_ingest_run,
        confirm_channel_failures=confirm_channel_failures,
    )
    resident_ai_refs = await build_supervisor_resident_ai_refs(db)
    payload["health_coverage"] = health_coverage
    payload["resident_ai_observation_refs"] = resident_ai_refs
    payload["module_digests"]["health_coverage"] = {
        "schema_version": SUPERVISOR_HEALTH_COVERAGE_SCHEMA_VERSION,
        "source": "supervisor_health_coverage_service",
        "items": health_coverage,
    }
    payload["module_digests"]["resident_ai_observation_refs"] = resident_ai_refs
    return payload
SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY = "supervisor_health_snapshot"
_StoredSnapshot = tuple[dict[str, Any], datetime]


async def _load_latest_snapshot_row() -> _StoredSnapshot | None:
    from backend.kernel.runtime.public import read_shared_cache

    stored = read_shared_cache(SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY)
    if stored is None or not isinstance(stored[0], dict):
        return None
    return stored[0], stored[1].astimezone(timezone.utc).replace(tzinfo=None)


async def _log_snapshot_refresh_error(exc: Exception) -> None:
    from .erpnext_client import ErpClient

    try:
        erp = ErpClient.from_settings()
        try:
            await erp.insert("Error Log", {"method": "运行快照刷新失败", "error": _trim_text(repr(exc), limit=4000)})
        finally:
            await erp.close()
    except Exception:
        logger.exception("failed to write ERPNext error log for supervisor snapshot refresh")


def _missing_supervisor_snapshot_payload() -> dict[str, Any]:
    return _serialize_snapshot_payload(
        {
            "overall_status": "warning",
            "generated_at": None,
            "status_text": "总监健康快照尚未生成，后台健康任务会自动刷新。",
            "alerts": [
                {
                    "severity": "warning",
                    "module": "supervisor",
                    "title": "健康快照尚未生成",
                    "message": "当前只返回只读占位状态；如需立即刷新，请调用显式刷新接口。",
                    "detected_at": _iso(utc_now()),
                }
            ],
            "checks": {},
            "module_digests": {},
        }
    )


async def read_latest_supervisor_health_snapshot() -> dict[str, Any]:
    """Read the latest persisted snapshot without creating or refreshing one."""

    latest = await _load_latest_snapshot_row()
    if latest is None:
        return _missing_supervisor_snapshot_payload()
    return _deserialize_snapshot_row(latest)


async def refresh_supervisor_health_snapshot(
    *, db: AsyncSession | None = None, force: bool = False, confirm_channel_failures: bool = False,
) -> dict[str, Any]:
    latest = await _load_latest_snapshot_row()
    if latest:
        age_seconds = (utc_now() - latest[1]).total_seconds()
        if not force and (
            age_seconds < SUPERVISOR_SNAPSHOT_MAX_AGE_MINUTES * 60 or _supervisor_health_lock.locked()
        ):
            return _deserialize_snapshot_row(latest)
        if force and _supervisor_health_lock.locked():
            cached = _deserialize_snapshot_row(latest)
            cached["status_text"] = (
                f"{cached.get('status_text') or '当前正在刷新总监快照。'} 当前已有一轮刷新在进行，先返回最近快照。"
            ).strip()
            return cached

    async with _supervisor_health_lock:
        latest = await _load_latest_snapshot_row()
        if latest and not force:
            age_seconds = (utc_now() - latest[1]).total_seconds()
            if age_seconds < SUPERVISOR_SNAPSHOT_MAX_AGE_MINUTES * 60:
                return _deserialize_snapshot_row(latest)
        try:
            payload = await build_supervisor_health_snapshot(
                db, force_live_probe=force, confirm_channel_failures=confirm_channel_failures)
        except Exception as exc:
            logger.exception("failed to refresh supervisor health snapshot")
            await _log_snapshot_refresh_error(exc)
            if latest is not None:
                cached = _deserialize_snapshot_row(latest)
                alerts = list(cached.get("alerts") or [])
                alerts.append(
                    {
                        "severity": "warning",
                        "module": "supervisor",
                        "title": "总监健康快照刷新失败",
                        "message": f"本轮健康快照刷新失败，已沿用最近一次快照：{_trim_text(exc, limit=160)}",
                        "detected_at": _iso(utc_now()),
                    }
                )
                cached["alerts"] = alerts
                cached["overall_status"] = "critical" if any(item.get("severity") == "critical" for item in alerts) else "warning"
                cached["status_text"] = _status_text(cached["overall_status"], alerts)
                return cached
            now = utc_now()
            return _serialize_snapshot_payload(
                {
                    "overall_status": "warning",
                    "generated_at": _iso(now),
                    "status_text": "总监健康快照刷新失败，当前只返回最小可用状态。",
                    "alerts": [
                        {
                            "severity": "warning",
                            "module": "supervisor",
                            "title": "总监健康快照刷新失败",
                            "message": f"本轮健康快照刷新失败：{_trim_text(exc, limit=160)}",
                            "detected_at": _iso(now),
                        }
                    ],
                    "checks": {},
                    "module_digests": {},
                }
            )
        from backend.kernel.runtime.public import write_shared_cache

        written_at = write_shared_cache(SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY, {
            key: payload[key] for key in ("overall_status", "alerts", "checks", "module_digests")
        })
        payload["generated_at"] = written_at
        return _serialize_snapshot_payload(payload)


async def _run_supervisor_health_tick() -> None:
    # Only a chat request should start the supervisor thread.
    # 后台巡检才确认微信几项的一时抖动（见 supervisor_health_coverage_service 的 WECHAT_CHANNEL_CONFIRM_PROBES）。
    snapshot = await refresh_supervisor_health_snapshot(force=True, confirm_channel_failures=True)
    # 系统自己出的问题（故障、告警、外部来源、定时任务、排队、规则对不上）整份同步成编号待办上的异常或关注。
    from .system_issues import sync_system_issues

    try:
        await sync_system_issues(snapshot)
    except Exception as exc:
        logger.exception("system issue sync failed: %s", exc)
    # 通用财务证据满期关注巡检（如银行转账满 90 天未补流水或凭证自动转关注、补齐后自动关）：
    # 复用已有健康巡检轮次与 attention_policy.sync_attention_todos 槽位，不另起定时循环。
    from backend.modules.platform.agent_attention.public import (
        sync_attention_todos,
        sync_external_soft_attention_todos,
    )

    try:
        await sync_attention_todos(None, module="finance_evidence")
    except Exception as exc:
        logger.warning("finance evidence attention todo sync failed: %s", exc)
    # 洁净核心第 3 步（3C）：原账本扩展包非阻断软提醒巡检（委外/库存/加工/生产）迁至外部健康巡检轮次，
    # 全部走有界分页只读接口＋sync_todos 落单，彻底消除 ERPNext 容器内 RQ 队列过载。
    try:
        erp = ErpClient.from_settings()
    except Exception:
        erp = None
    if erp is not None:
        try:
            await sync_external_soft_attention_todos(None, client=erp)
        except Exception as exc:
            logger.warning("external soft attention todo sync failed: %s", exc)
        finally:
            await erp.close()
    from backend.modules.platform.workflow.public import abandon_stale_workflow_runs

    try:
        abandoned = await abandon_stale_workflow_runs(None)
    except Exception as exc:
        logger.warning("stale workflow run sweep failed: %s", exc)
        return
    if abandoned:
        logger.info("stale workflow run sweep closed %d abandoned runs", abandoned)


async def supervisor_health_loop() -> None:
    await asyncio.sleep(15)
    while True:
        try:
            await _run_supervisor_health_tick()
        except Exception as exc:
            logger.exception("Supervisor health loop failed: %s", exc)
        await asyncio.sleep(600 if _is_work_hours() else 3600)


def _error_text_for_category(category: str) -> str:
    return SUPERVISOR_ERROR_CATEGORY_MESSAGES.get(category, SUPERVISOR_ERROR_CATEGORY_MESSAGES["backend_error"])


def _supervisor_bootstrap_payload(
    *,
    snapshot: dict[str, Any],
    messages: list[dict[str, Any]],
    next_before_id: int | None,
) -> dict[str, Any]:
    return {
        "snapshot": _build_supervisor_snapshot_view(snapshot),
        "messages": messages,
        "next_before_id": next_before_id,
    }


async def get_supervisor_bootstrap_payload(*, db: AsyncSession | None = None) -> dict[str, Any]:
    snapshot = await read_latest_supervisor_health_snapshot()
    messages, next_before_id = await list_recent_supervisor_messages(db=db)
    return _supervisor_bootstrap_payload(
        snapshot=snapshot,
        messages=messages,
        next_before_id=next_before_id,
    )


async def refresh_supervisor_bootstrap_payload(
    *,
    db: AsyncSession | None = None,
    force: bool = True,
) -> dict[str, Any]:
    snapshot = await refresh_supervisor_health_snapshot(db=db, force=force)
    messages, next_before_id = await list_recent_supervisor_messages(db=db)
    return _supervisor_bootstrap_payload(
        snapshot=snapshot,
        messages=messages,
        next_before_id=next_before_id,
    )


async def get_supervisor_alerts_payload() -> dict[str, Any]:
    snapshot = await read_latest_supervisor_health_snapshot()
    critical_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "critical")
    warning_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "warning")
    return {
        "overall_status": snapshot.get("overall_status") or "ok",
        "generated_at": snapshot.get("generated_at"),
        "critical_count": critical_count,
        "warning_count": warning_count,
        "alerts": snapshot.get("alerts") or [],
    }


async def list_recent_supervisor_messages(*, db: AsyncSession | None = None, limit: int = 50):
    del db, limit
    return [], None


async def run_supervisor_chat(
    *,
    db: AsyncSession | None = None,
    content: str,
    task_id: str | None = None,
    authorization: Any = None,
    session_id: str | None = None,
    bound_user: str = "",
) -> dict[str, Any]:
    """薄转发壳：将企微机器人/外部问答入口无缝转交新版 Agno v3 总管团队（只读、零静默写账）。"""
    del task_id, authorization
    question = str(content or "").strip()
    if not question:
        raise ValueError("问题不能为空")

    from backend.architecture.profile_registry import get_runtime_registry

    try:
        run_team = get_runtime_registry().resolve_capability(
            "platform.agent_interface.read",
            "run_supervisor_team_reply",
        )
    except Exception as exc:
        raise ValueError("当前部署未配置总监问答能力") from exc

    reply_text = await run_team(
        question,
        db=db,
        session_id=session_id,
        **({"user_id": "wecom:" + bound_user, "claims": {
            "erpnext_user": bound_user, "credential_kind": "wecom",
            "verified_company": settings.erpnext_company,
        }} if bound_user else {}),
    )
    return {
        "assistant_message": {
            "id": 0,
            "role": "assistant",
            "content": str(reply_text or "").strip() or "结论：总管没有返回有效回答。",
        }
    }
