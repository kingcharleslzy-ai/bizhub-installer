from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from datetime import date, datetime, time, timedelta
from pathlib import Path

from backend.kernel.runtime.public import repository_root
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.modules.platform.agent_attention.public import business_history_session
from .clawbot_supervisor_brief_state import (
    LOCAL_TZ,
    brief_status,
    context_window_is_open,
    due_briefs,
    is_ack_text,
    latest_pending_due_for_ack,
    load_push_state,
    local_now,
    mark_brief,
    save_push_state,
    update_inbound_state,
)
from .clawbot_ilink_service import (
    ClawBotCredentialError,
    ClawBotIlinkClient,
    extract_clawbot_message_text,
    load_clawbot_store,
    resolve_clawbot_account,
    resolve_clawbot_recipients,
    resolve_message_target,
    save_clawbot_store,
    split_wechat_text,
    upsert_clawbot_recipient,
)
from .supervisor_policy import supervisor_policy
from .supervisor_service import run_supervisor_chat
from .supervisor_wechat_event_service import (
    delivery_identity,
    find_wechat_events,
    list_open_archive_qa,
    mark_archive_qa,
    safe_record_wechat_event,
    safe_update_wechat_event,
)
from .supervisor_worktool_send_service import send_and_record_worktool_text, worktool_failure_status
from backend.modules.platform.source_ingress.public import (
    send_worktool_text_to_recipient,
    _is_daily_report_request,
    worktool_recipient_is_policy_allowed,
)

logger = logging.getLogger(__name__)
_CLAWBOT_REPLY_TASKS: set[asyncio.Task] = set()
_MORNING_ATTENDANCE_TASKS: dict[str, asyncio.Task] = {}
_CLAWBOT_REPLY_SEMAPHORE = asyncio.Semaphore(2)
_CLAWBOT_BRIEF_STATE_LOCK = asyncio.Lock()
REPO_ROOT = repository_root()

CLAWBOT_ATTENTION_REPLY_SCHEMA_VERSION = "clawbot_resident_attention_reply.v1"
ATTENTION_QUERY_KEYWORDS = (
    "总监建议",
    "关注",
    "异常",
    "告警",
    "报警",
    "风险",
    "有什么问题",
    "有啥问题",
    "哪里有问题",
    "有无问题",
    "重点",
    "要盯",
    "该盯",
    "需要处理",
)
ARCHIVE_QA_RETRY_DELAY_SECONDS = 15
ARCHIVE_QA_RETRY_WINDOW_SECONDS = 600
ARCHIVE_QA_RETRY_BATCH_SIZE = 2
# 没答的私聊问题往回捡多久：进程被停（发布、重启）期间进来或答到一半的，重启后在这个时间内都接着答。
ARCHIVE_QA_RESUME_HOURS = 6
MORNING_ATTENDANCE_READY_DEADLINE = time(8, 45)
MORNING_ATTENDANCE_POLL_SECONDS = 15


class ClawBotSupervisorError(RuntimeError):
    pass


async def send_clawbot_text_to_recipient(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any],
    text: str,
) -> list[str]:
    client = ClawBotIlinkClient(base_url=str(account.get("base_url") or ""), token=str(account.get("token") or ""))
    message_ids: list[str] = []
    for chunk in split_wechat_text(text):
        message_id = await client.send_text(
            to_user_id=str(recipient.get("target_user_id") or ""),
            text=chunk,
            context_token=str(recipient.get("context_token") or "") or None,
        )
        message_ids.append(message_id)
    return message_ids


async def send_supervisor_daily_report_clawbot(
    *,
    target_date: date | None = None,
    recipient_names: list[str] | None = None,
) -> dict[str, Any]:
    """Send one supervisor daily report to configured WeChat ClawBot recipients."""
    from backend.modules.platform.message_operations.public import notification_switch_enabled

    if not notification_switch_enabled("daily_brief_push_enabled"):
        return {"status": "skipped", "reason": "daily_brief_push_disabled", "sent": []}

    builder = supervisor_policy().bot.require("build_supervisor_daily_report")
    store = load_clawbot_store()
    recipients = resolve_clawbot_recipients(store, recipient_names)
    report = await builder(target_date=target_date)

    sent: list[dict[str, Any]] = []
    for recipient in recipients:
        account = resolve_clawbot_account(store, str(recipient.get("account_id") or ""))
        message_ids = await _send_and_record_clawbot_text(
            recipient=recipient,
            account=account,
            text=report.text,
            event_type="manual_daily_report",
            source="manual_daily_report",
            meta={"target_date": report.target_date.isoformat()},
        )
        sent.append(
            {
                "recipient": recipient.get("name"),
                "message_count": len(message_ids),
                "message_ids": message_ids,
            }
        )

    return {
        "status": "ok",
        "target_date": report.target_date.isoformat(),
        "recipients": sent,
    }


async def _build_clawbot_brief_text(kind: str) -> str:
    policy = supervisor_policy().bot
    if kind == "morning":
        if getattr(policy, "build_supervisor_morning_brief", None) is not None:
            return await policy.require("build_supervisor_morning_brief")()
        from .morning_brief import build_generic_morning_brief

        return await build_generic_morning_brief()
    if kind == "evening":
        report = await policy.require("build_supervisor_daily_report")(title_label="晚报")
        return report.text
    raise ValueError(f"unknown ClawBot brief kind: {kind}")


_SCHEDULED_BRIEF_TEXT_LOCK = asyncio.Lock()
_SCHEDULED_BRIEF_TEXT: dict[tuple[str, str], str] = {}


async def _scheduled_brief_text(kind: str, due_at: Any) -> str:
    """同一次定时早报、晚报只做一份，发给每位接收人的原文一样；做不出来下一位再做一次。"""
    key = (kind, due_at.isoformat())
    async with _SCHEDULED_BRIEF_TEXT_LOCK:
        if key not in _SCHEDULED_BRIEF_TEXT:
            text = await _build_clawbot_brief_text(kind)
            _SCHEDULED_BRIEF_TEXT.clear()  # 只留最近这一次的
            _SCHEDULED_BRIEF_TEXT[key] = text
        return _SCHEDULED_BRIEF_TEXT[key]


def _is_attention_question(content: str) -> bool:
    text = str(content or "").strip()
    if not text or _is_daily_report_request(text):
        return False
    return any(keyword in text for keyword in ATTENTION_QUERY_KEYWORDS)


def _short_attention_text(value: Any, *, limit: int = 120) -> str:
    text = " ".join(str(value or "").split()).strip()
    return text if len(text) <= limit else f"{text[: limit - 1]}..."


def _format_attention_item(item: dict[str, Any], *, index: int) -> str:
    label = str(item.get("lifecycle_label") or "").strip()
    title = _short_attention_text(item.get("title"), limit=48) or "关注项"
    fact = _short_attention_text(item.get("fact_text"), limit=90)
    action = _short_attention_text(item.get("suggested_action"), limit=80)
    prefix = f"{index}. {title}"
    if label:
        prefix = f"{prefix}（{label}）"
    parts = [prefix]
    if fact:
        parts.append(fact)
    if action:
        parts.append(f"建议：{action}")
    return "；".join(parts)


def _attention_module_context_meta(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in items[:5]:
        context = item.get("module_context") if isinstance(item.get("module_context"), dict) else {}
        owner = context.get("owner") if isinstance(context.get("owner"), dict) else {}
        module_drift = item.get("module_drift") if isinstance(item.get("module_drift"), dict) else {}
        drift_summary = module_drift.get("summary") if isinstance(module_drift.get("summary"), dict) else {}
        owner_preview = item.get("owner_preview") if isinstance(item.get("owner_preview"), dict) else {}
        rows.append(
            {
                "observation_key": str(item.get("observation_key") or ""),
                "module": str(item.get("module") or ""),
                "module_id": str(context.get("module_id") or ""),
                "owner": str(owner.get("module_owner") or ""),
                "primary_route": str((item.get("suggested_recheck") or {}).get("primary_route") or item.get("route") or ""),
                "module_drift_status": str(module_drift.get("status") or ""),
                "module_drift_count": int(drift_summary.get("drift_count") or 0),
                "drift_resolved": bool(item.get("drift_resolved") or module_drift.get("drift_resolved")),
                "drift_remaining": int(item.get("drift_remaining") or module_drift.get("drift_remaining") or 0),
                "evidence_readback_plan_count": len(item.get("evidence_readback_plans") or []),
                "bounded_readback_preview_count": len(item.get("bounded_readback_preview") or []),
                "action_preview_decision": str((item.get("action_preview") or {}).get("decision") or ""),
                "owner_preview_status": str(owner_preview.get("status") or ""),
                "owner_preview_missing_count": len(item.get("owner_preview_missing") or []),
                "missing_context_count": len(item.get("missing_context") or []),
            }
        )
    return rows


async def build_clawbot_attention_reply(db: AsyncSession, *, content: str) -> dict[str, Any] | None:
    """Read bounded formal company work through the Profile policy, without lifecycle writes."""

    policy = supervisor_policy().bot
    if not _is_attention_question(content):
        return None
    if policy.build_company_operations_context is None:
        return {"text": "结论：当前部署未配置公司事项查询能力。", "meta": {"status": "unconfigured"}}
    attention_context = await policy.build_company_operations_context(db)
    attention_items = [item for item in attention_context.get("attention_items") or [] if isinstance(item, dict)]
    attention_keys = {str(item.get("observation_key") or "") for item in attention_items}
    recent_context_items = [
        item
        for item in attention_context.get("context_items") or []
        if isinstance(item, dict)
        and str(item.get("observation_key") or "") not in attention_keys
        and str(item.get("status") or "") == "resolved"
    ]
    if not attention_items and not recent_context_items and attention_context.get("partial"):
        text = "结论：当前来源暂不可读，尚无法确认总监事项。"
    elif not attention_items and not recent_context_items:
        text = "结论：当前没有结构化的总监关注项。主链是否正常仍以正式页面和实时接口为准。"
    else:
        lines = ["结论：当前总监关注先看这些结构化事项："]
        lines.extend(_format_attention_item(item, index=index) for index, item in enumerate(attention_items[:5], start=1))
        if recent_context_items:
            resolved_titles = "；".join(
                _short_attention_text(item.get("title"), limit=42) for item in recent_context_items[:2]
            )
            if resolved_titles:
                lines.append(f"最近已处理/复查背景：{resolved_titles}。")
        text = "\n".join(line for line in lines if line)
    if attention_context.get("truncated"):
        text += f"\n当前展示前 {min(len(attention_items), 5)} 项；完整事项数：{attention_context.get('attention_total') if attention_context.get('attention_total') is not None else '未知'}。"
    if attention_context.get("data_as_of"):
        text += f"\n截至：{attention_context['data_as_of']}。"
    if attention_context.get("partial"):
        text += "\n部分来源暂不可读，数量未知；以上为已确认的范围。"
    return {
        "text": text,
        "meta": {
            "schema_version": CLAWBOT_ATTENTION_REPLY_SCHEMA_VERSION,
            "source": attention_context.get("source") or "erpnext_todo",
            "attention_count": attention_context.get("attention_total", len(attention_items)),
            "known_attention_count": attention_context.get("known_attention_total", len(attention_items)),
            "item_keys": [item.get("item_key") for item in attention_items[:5]],
            "data_as_of": attention_context.get("data_as_of"),
            "completeness": attention_context.get("completeness"),
            "category_counts": attention_context.get("category_counts"),
            "truncated": attention_context.get("truncated", False),
            "recent_context_count": len(recent_context_items),
            "observation_keys": [str(item.get("observation_key") or "") for item in attention_items[:5]],
            "module_contexts": _attention_module_context_meta(attention_items),
        },
    }


async def build_supervisor_wechat_reply(
    *,
    content: str,
    inbound_event_id: str | None = None,
) -> dict[str, Any]:
    text = str(content or "").strip()
    outbound_event_type = "outbound_reply"
    related_supervisor_message_id: int | None = None
    extra_meta: dict[str, Any] = {}
    if not text:
        reply = "结论：我没有收到可识别的文本问题。"
    elif _is_daily_report_request(text):
        builder = supervisor_policy().bot.build_supervisor_daily_report
        if builder is None:
            reply = "结论：当前部署未配置总监日报能力。"
            extra_meta = {"status": "unconfigured"}
        else:
            report = await builder()
            reply = report.text
        outbound_event_type = "manual_daily_report"
    else:
        async with business_history_session() as session:
            attention_reply = await build_clawbot_attention_reply(session, content=text)
            if attention_reply is not None:
                reply = str(attention_reply.get("text") or "结论：当前没有结构化的总监关注项。")
                outbound_event_type = "resident_ai_attention_reply"
                extra_meta = attention_reply.get("meta") if isinstance(attention_reply.get("meta"), dict) else {}
            else:
                try:
                    payload = await asyncio.wait_for(
                        run_supervisor_chat(db=session, content=text),
                        timeout=float(settings.clawbot_reply_timeout_seconds),
                    )
                    assistant = payload.get("assistant_message") if isinstance(payload, dict) else {}
                    reply = str((assistant or {}).get("content") or "结论：总监没有返回有效回答。")
                    related_supervisor_message_id = int((assistant or {}).get("id") or 0) or None
                except ValueError as exc:
                    if str(exc) != "当前部署未配置总监问答能力":
                        raise
                    reply = "结论：当前部署未配置总监问答能力。"
                    extra_meta = {"status": "unconfigured"}

    return {
        "text": reply,
        "event_type": outbound_event_type,
        "related_supervisor_message_id": related_supervisor_message_id,
        "meta": extra_meta,
    }


def _send_failure_status(exc: Exception) -> str:
    message = str(exc)
    if "-2" in message or "ret=-2" in message:
        return "failed_window_expired"
    return "failed_send"


def _proactive_send_channel() -> str:
    return "worktool_bridge" if settings.worktool_supervisor_send_enabled else "clawbot_ilink"


def _proactive_failure_status(exc: Exception) -> str:
    return worktool_failure_status(exc) if settings.worktool_supervisor_send_enabled else _send_failure_status(exc)


def _scheduled_recipient_aliases() -> list[str]:
    aliases = settings.clawbot_recipient_list or settings.worktool_supervisor_allowed_recipient_alias_list or ["wx-a"]
    if settings.worktool_supervisor_send_enabled:
        allowed_aliases = set(settings.worktool_supervisor_allowed_recipient_alias_list)
        aliases = [alias for alias in aliases if alias in allowed_aliases]
    return aliases


def _brief_event_type(kind: str) -> str:
    return "morning_brief" if kind == "morning" else "evening_brief"


async def _send_and_record_clawbot_text(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any],
    text: str,
    event_type: str,
    source: str,
    severity: str = "info",
    status_success: str = "sent",
    due_at: Any | None = None,
    related_supervisor_message_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> list[str]:
    event_id = await safe_record_wechat_event(
        event_type=event_type,
        direction="outbound",
        recipient_name=str(recipient.get("name") or "") or None,
        severity=severity,
        status="sending",
        content=text,
        source=source,
        due_at=due_at,
        related_supervisor_message_id=related_supervisor_message_id,
        meta=meta or {},
    )
    try:
        message_ids = await send_clawbot_text_to_recipient(recipient=recipient, account=account, text=text)
    except Exception as exc:
        await safe_update_wechat_event(event_id, status=_send_failure_status(exc), error=str(exc))
        raise
    await safe_update_wechat_event(
        event_id,
        status=status_success,
        sent_at=local_now(),
        external_message_ids=message_ids,
    )
    return message_ids


async def _send_and_record_proactive_text(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    text: str,
    event_type: str,
    source: str,
    severity: str = "info",
    status_success: str = "sent",
    due_at: Any | None = None,
    related_supervisor_message_id: int | None = None,
    meta: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> list[str]:
    recipient_name = str(recipient.get("name") or "")
    if settings.worktool_supervisor_send_enabled:
        return await send_and_record_worktool_text(
            recipient_name=recipient_name,
            text=text,
            event_type=event_type,
            source=source,
            severity=severity,
            status_success=status_success,
            due_at=due_at,
            related_supervisor_message_id=related_supervisor_message_id,
            meta={**(meta or {}), "legacy_recipient": recipient_name},
            idempotency_key=idempotency_key,
        )
    if account is None:
        raise ClawBotSupervisorError("ClawBot account is required for proactive ClawBot send")
    return await _send_and_record_clawbot_text(
        recipient=recipient,
        account=account,
        text=text,
        event_type=event_type,
        source=source,
        severity=severity,
        status_success=status_success,
        due_at=due_at,
        related_supervisor_message_id=related_supervisor_message_id,
        meta={**(meta or {}), "send_channel": "clawbot_ilink"},
    )


def _parse_archive_qa_sender_recipients(raw: str | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in str(raw if raw is not None else settings.wecom_supervisor_archive_qa_sender_recipients or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        if "=" in entry:
            sender_id, recipient_alias = entry.split("=", 1)
        elif ":" in entry:
            sender_id, recipient_alias = entry.split(":", 1)
        else:
            continue
        sender_id = sender_id.strip()
        recipient_alias = recipient_alias.strip()
        if sender_id and recipient_alias:
            mapping[sender_id] = recipient_alias
    return mapping


def _archive_qa_state_path() -> Path:
    return Path(settings.wecom_supervisor_archive_qa_state_path).expanduser()


def _load_archive_qa_state() -> dict[str, Any]:
    path = _archive_qa_state_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.exception("failed to load WeCom archive QA state: %s", path)
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_archive_qa_state(state: dict[str, Any]) -> None:
    path = _archive_qa_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _archive_qa_wake_path() -> Path | None:
    path_text = str(settings.wecom_archive_callback_wake_path or "").strip()
    return Path(path_text).expanduser() if path_text else None


def _archive_qa_wake_mtime() -> float:
    path = _archive_qa_wake_path()
    if path is None:
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _archive_qa_wake_ingest_script_path() -> Path:
    raw = Path(str(settings.wecom_supervisor_archive_qa_wake_ingest_script or "scripts/run_wecom_archive_live_ingest.sh"))
    return raw.expanduser() if raw.is_absolute() else REPO_ROOT / raw


def _run_archive_qa_wake_ingest_sync() -> dict[str, Any]:
    script = _archive_qa_wake_ingest_script_path()
    if not script.exists():
        return {"status": "error", "detail": f"wake ingest script missing: {script}"}
    timeout = max(int(settings.wecom_supervisor_archive_qa_wake_ingest_timeout_seconds or 20), 5)
    try:
        result = subprocess.run(
            [str(script)],
            cwd=str(REPO_ROOT),
            env=os.environ.copy(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {"status": "timeout", "detail": str(exc)}
    detail = (result.stderr or result.stdout or "").strip()
    return {
        "status": "ok" if result.returncode == 0 else "error",
        "returncode": result.returncode,
        "detail": detail[-500:],
    }


async def _maybe_run_archive_qa_wake_ingest(state: dict[str, Any]) -> dict[str, Any]:
    if not settings.wecom_supervisor_archive_qa_wake_ingest_enabled:
        return state
    marker_mtime = _archive_qa_wake_mtime()
    if marker_mtime <= 0:
        return state
    try:
        last_seen_mtime = float(state.get("last_wake_mtime") or 0)
    except (TypeError, ValueError):
        last_seen_mtime = 0.0
    if marker_mtime <= last_seen_mtime:
        return state
    result = await asyncio.to_thread(_run_archive_qa_wake_ingest_sync)
    now_text = local_now().isoformat()
    updated = {
        **state,
        "schema_version": "wecom_archive_supervisor_qa_state.v1",
        "last_wake_mtime": marker_mtime,
        "last_wake_ingest_at": now_text,
        "last_wake_ingest_status": result.get("status"),
        "last_wake_ingest_returncode": result.get("returncode"),
    }
    detail = str(result.get("detail") or "").strip()
    if detail:
        updated["last_wake_ingest_detail"] = detail[-500:]
    if result.get("status") != "ok":
        logger.warning("WeCom archive QA wake ingest did not complete cleanly: %s", result)
    return updated


def _archive_qa_recipient_for_row(row: dict[str, Any]) -> tuple[str | None, str]:
    # 单聊、文字、发给机器人这三条由存档收件程序收的时候就筛过（只有这种才建私聊问题往来记录）。
    content = str(row.get("content") or "").strip()
    if not content:
        return None, "empty_text"
    sender_id = str(row.get("sender_id") or "").strip()
    if sender_id in set(settings.wecom_supervisor_archive_qa_to_user_id_list):
        return None, "self_message"
    mapping = _parse_archive_qa_sender_recipients()
    recipient = mapping.get(sender_id)
    if not recipient:
        return None, "sender_not_allowed"
    policy_allowed, policy_reason = worktool_recipient_is_policy_allowed(recipient)
    if not policy_allowed:
        return None, f"recipient_not_allowed:{policy_reason}"
    return recipient, "eligible"


async def _send_archive_qa_reply(
    *,
    recipient_name: str,
    text: str,
    event_type: str,
    source: str,
    related_supervisor_message_id: int | None,
    meta: dict[str, Any],
    idempotency_key: str,
) -> list[str]:
    primary_error: Exception | None = None
    if settings.worktool_supervisor_send_enabled:
        try:
            return await send_and_record_worktool_text(
                recipient_name=recipient_name,
                text=text,
                event_type=event_type,
                source=source,
                related_supervisor_message_id=related_supervisor_message_id,
                meta={**meta, "primary_send_channel": "worktool_bridge"},
                idempotency_key=idempotency_key,
            )
        except Exception as exc:
            primary_error = exc
            logger.exception("WeCom archive QA WorkTool reply failed recipient=%s", recipient_name)
    if not settings.wecom_supervisor_archive_qa_clawbot_fallback_enabled:
        if primary_error is not None:
            raise primary_error
        raise ClawBotSupervisorError("WorkTool supervisor send is disabled and ClawBot fallback is disabled")
    store = load_clawbot_store()
    recipients = resolve_clawbot_recipients(store, [recipient_name])
    recipient = recipients[0]
    account = resolve_clawbot_account(store, str(recipient.get("account_id") or ""))
    return await _send_and_record_clawbot_text(
        recipient=recipient,
        account=account,
        text=text,
        event_type=event_type,
        source=f"{source}_clawbot_fallback",
        related_supervisor_message_id=related_supervisor_message_id,
        meta={
            **meta,
            "primary_send_channel": "worktool_bridge",
            "fallback_send_channel": "clawbot_ilink",
            "primary_error": str(primary_error) if primary_error else "worktool_disabled",
        },
    )


async def _handle_archive_qa_row(row: dict[str, Any], *, recipient_name: str) -> None:
    seq = int(row.get("seq") or 0)
    msg_id = str(row.get("msg_id") or "")
    content = str(row.get("content") or "").strip()
    sender_id = str(row.get("sender_id") or "").strip()
    inbound_event_id = row.get("communication")  # 收件程序已记成往来记录，这里只读
    try:
        reply_payload = await build_supervisor_wechat_reply(
            content=content,
            inbound_event_id=inbound_event_id,
        )
    except TimeoutError:
        logger.exception("WeCom archive QA supervisor reply timed out seq=%s", seq)
        reply_payload = {
            "text": "结论：总监这轮查库超时了，未写任何业务表。请稍后重试，或把问题拆短一点。",
            "event_type": "outbound_reply",
            "related_supervisor_message_id": None,
            "meta": {"failure": "timeout"},
        }
    except Exception:
        logger.exception("WeCom archive QA supervisor reply failed seq=%s", seq)
        reply_payload = {
            "text": "结论：总监机器人处理失败，未写任何业务表。",
            "event_type": "outbound_reply",
            "related_supervisor_message_id": None,
            "meta": {"failure": "exception"},
        }
    text = str(reply_payload.get("text") or "")
    event_type = str(reply_payload.get("event_type") or "outbound_reply")
    reply_key = f"wecom_archive_qa:{seq}:{event_type}"
    try:
        await _send_archive_qa_reply(
            recipient_name=recipient_name,
            text=text,
            event_type=event_type,
            source="wecom_archive_qa",
            related_supervisor_message_id=reply_payload.get("related_supervisor_message_id"),
            meta={
                "wecom_archive_seq": seq,
                "wecom_archive_msg_id": msg_id,
                "sender_id": sender_id,
                **(reply_payload.get("meta") if isinstance(reply_payload.get("meta"), dict) else {}),
            },
            idempotency_key=reply_key,
        )
    except Exception as exc:
        # 两条发送路都不通：答案照样记成这一问的回复往来记录（排着重发），问题随后标成已答，不再重答。
        logger.exception("WeCom archive QA delivery failed seq=%s recipient=%s", seq, recipient_name)
        await _record_archive_qa_delivery_failed(
            recipient_name=recipient_name, text=text, event_type=event_type, idempotency_key=reply_key, exc=exc
        )


def _archive_qa_error_reason(exc: Exception, *, limit: int = 500) -> str:
    text = " ".join(str(exc or "").split()).strip()
    if not text:
        text = exc.__class__.__name__
    return text if len(text) <= limit else text[:limit]


async def _record_archive_qa_delivery_failed(
    *, recipient_name: str, text: str, event_type: str, idempotency_key: str, exc: Exception
) -> None:
    # 和发送函数记的是同一条（同键同来源）：已有就更新成“排着重发”，没有就新建，保证“答没答”有据可查。
    await safe_record_wechat_event(
        event_type=event_type,
        direction="outbound",
        recipient_name=recipient_name,
        status="retry_pending",
        content=text,
        source="wecom_archive_qa",
        error=_archive_qa_error_reason(exc),
        idempotency_key=idempotency_key,
    )


async def _retry_failed_archive_qa_deliveries() -> int:
    """发送失败、记成“排着重发”的私聊回复：从往来记录里捡（不靠内存），十分钟内重发，过了改成“重发用完”。"""

    now = local_now()
    rows = await find_wechat_events(direction="outbound", source_prefix="wecom_archive_qa",
                                    since=now - timedelta(seconds=ARCHIVE_QA_RETRY_WINDOW_SECONDS * 2), limit=50)
    due = [row for row in rows if row["status"] == "retry_pending"]
    retried = 0
    for row in sorted(due, key=lambda item: str(item.get("updated_at") or ""))[:ARCHIVE_QA_RETRY_BATCH_SIZE]:
        created = datetime.fromisoformat(str(row["created_at"])) if row.get("created_at") else now
        updated = datetime.fromisoformat(str(row["updated_at"])) if row.get("updated_at") else now
        if (now - created).total_seconds() > ARCHIVE_QA_RETRY_WINDOW_SECONDS:
            await safe_update_wechat_event(row["id"], status="retry_exhausted")
            continue
        if (now - updated).total_seconds() < ARCHIVE_QA_RETRY_DELAY_SECONDS:
            continue
        try:
            message_ids = await send_worktool_text_to_recipient(
                recipient_name=str(row.get("recipient_name") or ""), content=str(row.get("content") or ""),
                event_type=str(row.get("event_type") or "outbound_reply"),
                meta={"source": "wecom_archive_qa_retry", "retry_of_event_id": row["id"]},
                idempotency_key=f"wecom_archive_qa_retry:{row['id']}:{int(now.timestamp())}",
            )
        except Exception as exc:
            await safe_update_wechat_event(row["id"], status="retry_pending", error=_archive_qa_error_reason(exc))
            continue
        await safe_update_wechat_event(row["id"], status="retry_sent", sent_at=local_now(),
                                       external_message_ids=[str(message_ids.get("message_id") or "")])
        retried += 1
    return retried


async def _run_archive_qa_tick() -> int:
    """捡还没答的私聊问题（往来记录状态 Open）挨个答；答完记 Replied、不用答的记 Closed。

    “答没答”只看往来记录，不看内存和本地游标：发布或重启时答到一半的，重启后仍是 Open，接着答。
    """

    if settings.worktool_supervisor_send_enabled:
        try:
            retried = await _retry_failed_archive_qa_deliveries()
            if retried:
                logger.info("WeCom archive supervisor QA delivery retries sent=%s", retried)
        except Exception:
            logger.exception("WeCom archive supervisor QA delivery retry scan failed")
    state = await _maybe_run_archive_qa_wake_ingest(_load_archive_qa_state())
    rows = await list_open_archive_qa(since=local_now() - timedelta(hours=ARCHIVE_QA_RESUME_HOURS))
    processed = 0
    for row in rows:
        seq = int(row.get("seq") or 0)
        recipient, reason = _archive_qa_recipient_for_row(row)
        if not recipient:
            await mark_archive_qa(row["communication"], "Closed")
            state = {**state, "last_seq": seq, "last_reason": reason}
            continue
        reply_key = f"wecom_archive_qa:{seq}:outbound_reply"
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            # 回复已记下（上一个进程答完、还没来得及标记就停了），不重答；没送到的由上面的重发捡。
            await mark_archive_qa(row["communication"], "Replied")
            continue
        await _handle_archive_qa_row(row, recipient_name=recipient)
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            await mark_archive_qa(row["communication"], "Replied")
        processed += 1
        state = {**state, "last_seq": seq, "last_reason": "eligible", "last_processed_seq": seq}
    now_text = local_now().isoformat()
    state = {**state, "schema_version": "wecom_archive_supervisor_qa_state.v2", "last_check_at": now_text,
             "updated_at": now_text}
    await asyncio.to_thread(_save_archive_qa_state, state)
    return processed


async def _wecom_archive_qa_loop() -> None:
    logger.info("WeCom archive supervisor QA loop starting")
    poll_seconds = max(int(settings.wecom_supervisor_archive_qa_poll_seconds or 10), 2)
    last_wake_mtime = _archive_qa_wake_mtime()
    while True:
        try:
            processed = await _run_archive_qa_tick()
            if processed:
                logger.info("WeCom archive supervisor QA processed=%s", processed)
        except Exception:
            logger.exception("WeCom archive supervisor QA loop failed")
            await asyncio.sleep(10)
        deadline = asyncio.get_running_loop().time() + poll_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                last_wake_mtime = _archive_qa_wake_mtime()
                break
            await asyncio.sleep(min(1.0, remaining))
            current_wake_mtime = _archive_qa_wake_mtime()
            if current_wake_mtime > last_wake_mtime:
                last_wake_mtime = current_wake_mtime
                break


def _brief_is_configured(kind: str) -> bool:
    if kind == "morning":
        return True
    slot = {"evening": "build_supervisor_daily_report"}.get(kind)
    return slot is not None and getattr(supervisor_policy().bot, slot) is not None


async def _send_brief_and_mark(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    kind: str,
    due_at: Any,
    success_status: str,
) -> None:
    if not _brief_is_configured(kind):
        return
    try:
        event_type = _brief_event_type(kind)
        message_ids = []
        if not await _scheduled_already_sent(event_type, recipient_name=str(recipient.get("name") or ""), due_at=due_at):
            text = await _scheduled_brief_text(kind, due_at)
            message_ids = await _send_and_record_proactive_text(
                recipient=recipient,
                account=account,
                text=text,
                event_type=event_type,
                source="scheduled_brief",
                status_success=success_status,
                due_at=due_at,
                meta={"brief_kind": kind, "send_channel": _proactive_send_channel()},
                idempotency_key=f"scheduled_brief:{recipient.get('name') or ''}:{kind}:{due_at.isoformat()}",
            )
    except Exception as exc:
        logger.exception("supervisor scheduled brief failed recipient=%s kind=%s", recipient.get("name"), kind)
        async with _CLAWBOT_BRIEF_STATE_LOCK:
            state = load_push_state()
            mark_brief(
                state,
                recipient_name=str(recipient.get("name") or ""),
                kind=kind,
                due_at=due_at,
                status=_proactive_failure_status(exc),
                now=local_now(),
                error=str(exc),
            )
            save_push_state(state)
        return
    async with _CLAWBOT_BRIEF_STATE_LOCK:
        state = load_push_state()
        mark_brief(
            state,
            recipient_name=str(recipient.get("name") or ""),
            kind=kind,
            due_at=due_at,
            status=success_status,
            now=local_now(),
        )
        save_push_state(state)
    logger.info(
        "supervisor scheduled brief sent recipient=%s kind=%s channel=%s message_count=%s",
        recipient.get("name"),
        kind,
        _proactive_send_channel(),
        len(message_ids),
    )
    if kind == "morning":
        _schedule_morning_attendance_followup(recipient=recipient, account=account, due_at=due_at)


def _schedule_morning_attendance_followup(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    due_at: datetime,
) -> None:
    policy = supervisor_policy().bot
    if policy.attendance_module_is_enabled is None or policy.build_morning_attendance_brief_result is None:
        return
    if not policy.attendance_module_is_enabled():
        return
    task_key = f"{recipient.get('name') or ''}:{due_at.isoformat()}"
    existing = _MORNING_ATTENDANCE_TASKS.get(task_key)
    if existing is not None and not existing.done():
        return

    task = asyncio.create_task(
        _ensure_morning_attendance_followup(recipient=recipient, account=account, due_at=due_at)
    )
    _MORNING_ATTENDANCE_TASKS[task_key] = task

    def _cleanup(completed: asyncio.Task) -> None:
        if _MORNING_ATTENDANCE_TASKS.get(task_key) is completed:
            _MORNING_ATTENDANCE_TASKS.pop(task_key, None)

    task.add_done_callback(_cleanup)


async def _scheduled_already_sent(event_type: str, *, recipient_name: str, due_at: datetime) -> bool:
    from .supervisor_wechat_event_service import due_identity

    rows = await find_wechat_events(
        direction="outbound", event_type=event_type,
        identity=due_identity(event_type, recipient_name, due_at), limit=1,
    )
    return any(row["status"] == "sent" for row in rows)


async def _ensure_morning_attendance_followup(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    due_at: datetime,
) -> None:
    if supervisor_policy().bot.build_morning_attendance_brief_result is None:
        return
    recipient_name = str(recipient.get("name") or "")
    try:
        already_sent = await _scheduled_already_sent(
            "morning_attendance",
            recipient_name=recipient_name,
            due_at=due_at,
        )
    except Exception:
        logger.exception(
            "supervisor morning attendance history check failed recipient=%s",
            recipient_name,
        )
        return
    if not already_sent:
        await _send_morning_attendance_followup(recipient=recipient, account=account, due_at=due_at)
        return
    async with _CLAWBOT_BRIEF_STATE_LOCK:
        state = load_push_state()
        mark_brief(
            state,
            recipient_name=recipient_name,
            kind="morning_attendance",
            due_at=due_at,
            status="sent",
            now=local_now(),
        )
        save_push_state(state)


async def _send_morning_attendance_followup(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    due_at: Any,
) -> None:
    builder = supervisor_policy().bot.build_morning_attendance_brief_result
    if builder is None:
        return
    try:
        target_date = due_at.astimezone(LOCAL_TZ).date()
        deadline = datetime.combine(target_date, MORNING_ATTENDANCE_READY_DEADLINE, tzinfo=LOCAL_TZ)
        while True:
            result = await builder(target_date=target_date)
            now = local_now()
            if result.ready or now >= deadline:
                break
            remaining_seconds = max((deadline - now).total_seconds(), 0)
            await asyncio.sleep(min(MORNING_ATTENDANCE_POLL_SECONDS, remaining_seconds))
        await _send_and_record_proactive_text(
            recipient=recipient,
            account=account,
            text=result.text,
            event_type="morning_attendance",
            source="scheduled_brief",
            severity="info" if result.ready else "warning",
            due_at=due_at,
            meta={
                "brief_kind": "morning_attendance",
                "send_channel": _proactive_send_channel(),
                "attendance_ready": result.ready,
                "ready_deadline": deadline.isoformat(),
            },
            idempotency_key=f"scheduled_brief:{recipient.get('name') or ''}:morning_attendance:{due_at.isoformat()}",
        )
    except Exception as exc:
        logger.exception("supervisor morning attendance follow-up failed recipient=%s", recipient.get("name"))
        async with _CLAWBOT_BRIEF_STATE_LOCK:
            state = load_push_state()
            mark_brief(
                state,
                recipient_name=str(recipient.get("name") or ""),
                kind="morning_attendance",
                due_at=due_at,
                status=_proactive_failure_status(exc),
                now=local_now(),
                error=str(exc),
            )
            save_push_state(state)
        return
    async with _CLAWBOT_BRIEF_STATE_LOCK:
        state = load_push_state()
        mark_brief(
            state,
            recipient_name=str(recipient.get("name") or ""),
            kind="morning_attendance",
            due_at=due_at,
            status="sent",
            now=local_now(),
        )
        save_push_state(state)


async def _record_inbound_and_handle_ack(
    *,
    store: dict[str, Any],
    account: dict[str, Any],
    recipient: dict[str, Any],
    content: str,
) -> bool:
    recipient_name = str(recipient.get("name") or "")
    if not recipient_name:
        return False
    ack = is_ack_text(content)
    pending: tuple[str, Any] | None = None
    async with _CLAWBOT_BRIEF_STATE_LOCK:
        now = local_now()
        state = load_push_state()
        update_inbound_state(state, recipient_name=recipient_name, now=now, is_ack=ack)
        if ack:
            pending = latest_pending_due_for_ack(state, recipient_name=recipient_name, now=now)
            if pending is not None and not _brief_is_configured(pending[0]):
                pending = None
            if pending is not None:
                kind, due_at = pending
                mark_brief(
                    state,
                    recipient_name=recipient_name,
                    kind=kind,
                    due_at=due_at,
                    status="sending_after_ack",
                    now=now,
                )
        save_push_state(state)
    if not ack:
        return False
    await safe_record_wechat_event(
        event_type="ack",
        direction="inbound",
        recipient_name=recipient_name,
        severity="info",
        status="received",
        content=content,
        source="clawbot_poll",
        received_at=local_now(),
        meta={"has_pending_due_brief": pending is not None},
    )
    save_clawbot_store(store)
    if pending is not None:
        kind, due_at = pending
        await _send_brief_and_mark(
            recipient=recipient,
            account=account,
            kind=kind,
            due_at=due_at,
            success_status="sent_after_ack",
        )
    return True


async def _run_scheduled_brief_tick() -> None:
    now = local_now()
    due_items = [item for item in due_briefs(now) if _brief_is_configured(item[0])]
    if not due_items:
        return
    # If the service was down earlier today, do not dump several missed briefs
    # at once. The current due brief is the only proactive candidate.
    due_items = [max(due_items, key=lambda item: item[1])]
    store: dict[str, Any] = {}
    if settings.worktool_supervisor_send_enabled:
        recipients = [{"name": name} for name in _scheduled_recipient_aliases()]
    else:
        store = load_clawbot_store()
        recipients = resolve_clawbot_recipients(store, None)
    for recipient in recipients:
        recipient_name = str(recipient.get("name") or "")
        if not recipient_name:
            continue
        account = None if settings.worktool_supervisor_send_enabled else resolve_clawbot_account(
            store,
            str(recipient.get("account_id") or ""),
        )
        for kind, due_at in due_items:
            should_send = False
            async with _CLAWBOT_BRIEF_STATE_LOCK:
                state = load_push_state()
                existing_status = brief_status(state, recipient_name=recipient_name, kind=kind, due_at=due_at)
                if existing_status:
                    attendance_status = brief_status(
                        state,
                        recipient_name=recipient_name,
                        kind="morning_attendance",
                        due_at=due_at,
                    )
                    if kind == "morning" and existing_status in {"sent", "sent_after_ack"} and attendance_status != "sent":
                        _schedule_morning_attendance_followup(
                            recipient=recipient,
                            account=account,
                            due_at=due_at,
                        )
                    continue
                if not settings.worktool_supervisor_send_enabled and not context_window_is_open(state, recipient_name=recipient_name, now=now):
                    mark_brief(
                        state,
                        recipient_name=recipient_name,
                        kind=kind,
                        due_at=due_at,
                        status="skipped_window_expired",
                        now=now,
                    )
                    save_push_state(state)
                    await safe_record_wechat_event(
                        event_type=_brief_event_type(kind),
                        direction="outbound",
                        recipient_name=recipient_name,
                        severity="warning",
                        status="skipped_window_expired",
                        content="24 小时微信 context 窗口已过，本次主动简报未发送。",
                        source="scheduled_brief",
                        due_at=due_at,
                        meta={"brief_kind": kind, "send_channel": "clawbot_ilink"},
                    )
                    logger.info("supervisor scheduled brief skipped recipient=%s kind=%s reason=window_expired", recipient_name, kind)
                    continue
                mark_brief(
                    state,
                    recipient_name=recipient_name,
                    kind=kind,
                    due_at=due_at,
                    status="sending",
                    now=now,
                )
                save_push_state(state)
                should_send = True
            if should_send:
                await _send_brief_and_mark(
                    recipient=recipient,
                    account=account,
                    kind=kind,
                    due_at=due_at,
                    success_status="sent",
                )


async def _scheduled_brief_loop() -> None:
    logger.info("clawbot scheduled brief loop starting")
    while True:
        try:
            await _run_scheduled_brief_tick()
        except Exception:
            logger.exception("clawbot scheduled brief loop tick failed")
        await asyncio.sleep(max(int(settings.clawbot_scheduled_brief_poll_seconds), 10))


def _known_recipient_for_message(store: dict[str, Any], *, account_id: str, message: dict[str, Any]) -> dict[str, Any] | None:
    target_id, _chat_type = resolve_message_target(message)
    for recipient in store.get("recipients") or []:
        if not isinstance(recipient, dict):
            continue
        if recipient.get("account_id") == account_id and recipient.get("target_user_id") == target_id:
            return recipient
    return None


async def bind_next_clawbot_message(
    *,
    account_ref: str | None,
    recipient_name: str,
    credential_path: str | None = None,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Bind the next inbound user message as a named supervisor recipient."""

    store = load_clawbot_store(credential_path)
    account = resolve_clawbot_account(store, account_ref)
    account_id = str(account.get("account_id") or "")
    client = ClawBotIlinkClient(base_url=str(account.get("base_url") or ""), token=str(account.get("token") or ""))
    cursor = str(account.get("get_updates_buf") or "")
    deadline = asyncio.get_running_loop().time() + max(timeout_seconds, 1)

    while asyncio.get_running_loop().time() < deadline:
        payload = await client.get_updates(cursor=cursor)
        cursor = str(payload.get("get_updates_buf") or cursor)
        account["get_updates_buf"] = cursor
        messages = payload.get("msgs") or []
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict) or int(message.get("message_type") or 0) != 1:
                    continue
                target_id, chat_type = resolve_message_target(message)
                if not target_id:
                    continue
                text = extract_clawbot_message_text(message)
                recipient = upsert_clawbot_recipient(
                    store,
                    name=recipient_name,
                    account_id=account_id,
                    target_user_id=target_id,
                    context_token=str(message.get("context_token") or ""),
                    chat_type=chat_type,
                    last_text=text,
                )
                save_clawbot_store(store, credential_path)
                return {
                    "status": "ok",
                    "recipient": {
                        "name": recipient.get("name"),
                        "account_id": recipient.get("account_id"),
                        "target_user_id": recipient.get("target_user_id"),
                        "chat_type": recipient.get("chat_type"),
                        "last_text": recipient.get("last_text"),
                    },
                }
        save_clawbot_store(store, credential_path)
        await asyncio.sleep(1)
    raise ClawBotCredentialError("timed out waiting for an inbound ClawBot message")


async def _answer_clawbot_message(
    *,
    store: dict[str, Any],
    account: dict[str, Any],
    recipient: dict[str, Any],
    message: dict[str, Any],
) -> None:
    content = extract_clawbot_message_text(message)
    if message.get("context_token"):
        recipient["context_token"] = str(message.get("context_token") or "")
    if await _record_inbound_and_handle_ack(store=store, account=account, recipient=recipient, content=content):
        return
    inbound_message_id = message.get("msgid") or message.get("id") or message.get("message_id")
    inbound_event_id = await safe_record_wechat_event(
        event_type="inbound_user",
        direction="inbound",
        recipient_name=str(recipient.get("name") or "") or None,
        severity="info",
        status="received",
        content=content,
        source="clawbot_poll",
        received_at=local_now(),
        meta={"message_id": inbound_message_id},
    )
    reply_payload = await build_supervisor_wechat_reply(
        content=content,
        inbound_event_id=inbound_event_id,
    )
    await _send_and_record_clawbot_text(
        recipient=recipient,
        account=account,
        text=str(reply_payload.get("text") or ""),
        event_type=str(reply_payload.get("event_type") or "outbound_reply"),
        source="wechat_chat",
        related_supervisor_message_id=reply_payload.get("related_supervisor_message_id"),
        meta={
            "inbound_message_id": inbound_message_id,
            **(reply_payload.get("meta") if isinstance(reply_payload.get("meta"), dict) else {}),
        },
    )
    save_clawbot_store(store)


async def _answer_clawbot_message_from_store(*, account_id: str, message: dict[str, Any]) -> None:
    async with _CLAWBOT_REPLY_SEMAPHORE:
        message_id = message.get("msgid") or message.get("id") or message.get("message_id") or ""
        started_at = asyncio.get_running_loop().time()
        store = load_clawbot_store()
        account = resolve_clawbot_account(store, account_id)
        recipient = _known_recipient_for_message(store, account_id=account_id, message=message)
        if recipient is None:
            target_id, chat_type = resolve_message_target(message)
            logger.info("clawbot supervisor skipped unbound reply task %s target=%s", chat_type, target_id)
            return
        logger.info("clawbot supervisor answering message_id=%s", message_id)
        try:
            await _answer_clawbot_message(store=store, account=account, recipient=recipient, message=message)
        except TimeoutError:
            logger.exception("clawbot supervisor reply timed out message_id=%s", message_id)
            await _send_and_record_clawbot_text(
                recipient=recipient,
                account=account,
                event_type="outbound_reply",
                source="wechat_chat",
                severity="critical",
                text="结论：总监这轮查库超时了，未写任何业务表。请稍后重试，或把问题拆短一点。",
                meta={"failure": "timeout", "inbound_message_id": message_id},
            )
        except Exception:
            logger.exception("clawbot supervisor failed to answer message_id=%s", message_id)
            await _send_and_record_clawbot_text(
                recipient=recipient,
                account=account,
                event_type="outbound_reply",
                source="wechat_chat",
                severity="critical",
                text="结论：总监机器人处理失败，未写任何业务表。",
                meta={"failure": "exception", "inbound_message_id": message_id},
            )
        finally:
            elapsed_ms = int((asyncio.get_running_loop().time() - started_at) * 1000)
            logger.info("clawbot supervisor answer finished message_id=%s elapsed_ms=%s", message_id, elapsed_ms)


def _schedule_clawbot_reply(*, account_id: str, message: dict[str, Any]) -> None:
    task = asyncio.create_task(_answer_clawbot_message_from_store(account_id=account_id, message=dict(message)))
    _CLAWBOT_REPLY_TASKS.add(task)
    task.add_done_callback(_CLAWBOT_REPLY_TASKS.discard)


CLAWBOT_POLL_HEARTBEAT_SECONDS = 60.0
CLAWBOT_EMPTY_POLL_PAUSE_SECONDS = 1.0


async def _poll_account_loop(account_id: str) -> None:
    logger.info("clawbot supervisor poller starting account_id=%s", account_id)
    polls_since_heartbeat = 0
    last_heartbeat = 0.0
    while True:
        try:
            store = load_clawbot_store()
            account = resolve_clawbot_account(store, account_id)
            client = ClawBotIlinkClient(base_url=str(account.get("base_url") or ""), token=str(account.get("token") or ""))
            cursor = str(account.get("get_updates_buf") or "")
            payload = await client.get_updates(cursor=cursor)
            account["get_updates_buf"] = str(payload.get("get_updates_buf") or cursor)
            messages = payload.get("msgs") or []
            # One heartbeat per minute replaces the per-poll httpx line; the
            # runtime health probe keys on "getupdates" + "200 OK".
            polls_since_heartbeat += 1
            loop_now = asyncio.get_running_loop().time()
            if loop_now - last_heartbeat >= CLAWBOT_POLL_HEARTBEAT_SECONDS:
                logger.info(
                    "clawbot supervisor getupdates 200 OK account_id=%s polls=%s",
                    account_id,
                    polls_since_heartbeat,
                )
                last_heartbeat = loop_now
                polls_since_heartbeat = 0
            if isinstance(messages, list):
                for message in messages:
                    if not isinstance(message, dict) or int(message.get("message_type") or 0) != 1:
                        continue
                    recipient = _known_recipient_for_message(store, account_id=account_id, message=message)
                    if recipient is None:
                        target_id, chat_type = resolve_message_target(message)
                        logger.info("clawbot supervisor ignored unbound %s target=%s", chat_type, target_id)
                        continue
                    _schedule_clawbot_reply(account_id=account_id, message=message)
            save_clawbot_store(store)
            if not messages:
                # iLink returns immediately on an empty cursor; pace the loop
                # instead of spinning ten requests per second.
                await asyncio.sleep(CLAWBOT_EMPTY_POLL_PAUSE_SECONDS)
        except Exception:
            logger.exception("clawbot supervisor poller failed account_id=%s", account_id)
            await asyncio.sleep(10)


async def run_clawbot_supervisor_bot() -> None:
    """Run lightweight iLink long-polling for bound ClawBot recipients."""

    tasks: list[asyncio.Task] = []
    try:
        store = load_clawbot_store()
        recipients = resolve_clawbot_recipients(store, None)
        account_ids = sorted({str(item.get("account_id") or "") for item in recipients if item.get("account_id")})
    except Exception:
        account_ids = []
        logger.exception("ClawBot supervisor recipients unavailable; continuing with enabled non-ClawBot channels")
    tasks.extend(asyncio.create_task(_poll_account_loop(account_id)) for account_id in account_ids)
    if settings.clawbot_scheduled_briefs_enabled:
        tasks.append(asyncio.create_task(_scheduled_brief_loop()))
    if settings.wecom_supervisor_archive_qa_enabled:
        tasks.append(asyncio.create_task(_wecom_archive_qa_loop()))
    if not tasks:
        raise ClawBotSupervisorError("no supervisor WeChat channel is enabled")
    await asyncio.gather(*tasks)
