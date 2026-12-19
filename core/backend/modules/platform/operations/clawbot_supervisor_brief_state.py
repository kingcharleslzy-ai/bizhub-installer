from __future__ import annotations

import json
import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import settings

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
STATE_VERSION = 1
ACK_TEXT_RE = re.compile(r"^(?:收到|收到了|已收到|好的|好|ok|OK|Ok|嗯|嗯嗯)[。.!！\s]*$")


def local_now() -> datetime:
    return datetime.now(LOCAL_TZ)


def is_ack_text(content: str) -> bool:
    compact = str(content or "").strip()
    return bool(ACK_TEXT_RE.fullmatch(compact))


def parse_schedule_time(value: str, *, default: time) -> time:
    try:
        hour_text, minute_text = str(value or "").strip().split(":", 1)
        return time(hour=int(hour_text), minute=int(minute_text), tzinfo=LOCAL_TZ)
    except Exception:
        return default


def brief_due_at(kind: str, target_date: date) -> datetime:
    if kind == "morning":
        due_time = parse_schedule_time(settings.clawbot_morning_brief_time, default=time(8, 30, tzinfo=LOCAL_TZ))
    elif kind == "evening":
        due_time = parse_schedule_time(settings.clawbot_evening_brief_time, default=time(18, 0, tzinfo=LOCAL_TZ))
    else:
        raise ValueError(f"unknown brief kind: {kind}")
    return datetime.combine(target_date, due_time)


def due_briefs(now: datetime) -> list[tuple[str, datetime]]:
    today = now.astimezone(LOCAL_TZ).date()
    items = [(kind, brief_due_at(kind, today)) for kind in ("morning", "evening")]
    return [(kind, due_at) for kind, due_at in items if now >= due_at]


def _state_path(path: str | Path | None = None) -> Path:
    return Path(path or settings.clawbot_push_state_path).expanduser()


def fresh_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "recipients": {}}


def load_push_state(path: str | Path | None = None) -> dict[str, Any]:
    actual_path = _state_path(path)
    if not actual_path.exists():
        return fresh_state()
    data = json.loads(actual_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return fresh_state()
    data.setdefault("version", STATE_VERSION)
    if not isinstance(data.get("recipients"), dict):
        data["recipients"] = {}
    return data


def save_push_state(state: dict[str, Any], path: str | Path | None = None) -> None:
    actual_path = _state_path(path)
    actual_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(actual_path.parent, 0o700)
    tmp_path = actual_path.with_name(f".{actual_path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(actual_path)
    os.chmod(actual_path, 0o600)


def _recipient_state(state: dict[str, Any], recipient_name: str) -> dict[str, Any]:
    recipients = state.setdefault("recipients", {})
    if not isinstance(recipients, dict):
        state["recipients"] = {}
        recipients = state["recipients"]
    value = recipients.get(recipient_name)
    if not isinstance(value, dict):
        value = {}
        recipients[recipient_name] = value
    if not isinstance(value.get("briefs"), dict):
        value["briefs"] = {}
    return value


def update_inbound_state(
    state: dict[str, Any],
    *,
    recipient_name: str,
    now: datetime,
    is_ack: bool,
) -> None:
    recipient = _recipient_state(state, recipient_name)
    recipient["last_inbound_at"] = now.astimezone(LOCAL_TZ).isoformat()
    if is_ack:
        recipient["last_ack_at"] = now.astimezone(LOCAL_TZ).isoformat()


def _brief_key(kind: str, due_at: datetime) -> str:
    return f"{due_at.astimezone(LOCAL_TZ).date().isoformat()}:{kind}"


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TZ)
    return parsed.astimezone(LOCAL_TZ)


def context_window_is_open(state: dict[str, Any], *, recipient_name: str, now: datetime) -> bool:
    recipient = _recipient_state(state, recipient_name)
    last_inbound = _parse_iso(recipient.get("last_inbound_at"))
    if last_inbound is None:
        return False
    return now.astimezone(LOCAL_TZ) - last_inbound <= timedelta(minutes=max(settings.clawbot_context_window_minutes, 1))


def brief_status(
    state: dict[str, Any],
    *,
    recipient_name: str,
    kind: str,
    due_at: datetime,
    now: datetime | None = None,
) -> str | None:
    recipient = _recipient_state(state, recipient_name)
    item = recipient.get("briefs", {}).get(_brief_key(kind, due_at))
    if not isinstance(item, dict) or not item.get("status"):
        return None
    status = str(item.get("status"))
    if status.startswith("sending"):
        updated_at = _parse_iso(item.get("updated_at"))
        actual_now = (now or local_now()).astimezone(LOCAL_TZ)
        if updated_at is not None and actual_now - updated_at > timedelta(minutes=15):
            return None
    return status


def mark_brief(
    state: dict[str, Any],
    *,
    recipient_name: str,
    kind: str,
    due_at: datetime,
    status: str,
    now: datetime,
    error: str | None = None,
) -> None:
    recipient = _recipient_state(state, recipient_name)
    briefs = recipient.setdefault("briefs", {})
    key = _brief_key(kind, due_at)
    item = {
        "kind": kind,
        "date": due_at.astimezone(LOCAL_TZ).date().isoformat(),
        "due_at": due_at.astimezone(LOCAL_TZ).isoformat(),
        "status": status,
        "updated_at": now.astimezone(LOCAL_TZ).isoformat(),
    }
    if error:
        item["error"] = error[:160]
    briefs[key] = item


def latest_pending_due_for_ack(
    state: dict[str, Any],
    *,
    recipient_name: str,
    now: datetime,
) -> tuple[str, datetime] | None:
    candidates: list[tuple[str, datetime]] = []
    for kind, due_at in due_briefs(now):
        if due_at.astimezone(LOCAL_TZ).date() != now.astimezone(LOCAL_TZ).date():
            continue
        status = brief_status(state, recipient_name=recipient_name, kind=kind, due_at=due_at)
        if status in {"skipped_window_expired", "failed_window_expired"}:
            candidates.append((kind, due_at))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[1])
