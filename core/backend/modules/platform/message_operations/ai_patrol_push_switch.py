"""Runtime on/off switches for inbound channels, outbound notifications, and external connectors."""

from __future__ import annotations

from collections.abc import Iterable
import json
import os
import uuid
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.timeutils import utc_now

STATE_VERSION = 2

OUTBOUND_SWITCH_KEYS = ("wechat_push_enabled", "runtime_alert_enabled", "daily_brief_push_enabled")
INBOUND_SWITCH_KEYS = ("wecom_intake", "feishu_intake", "dingtalk_intake", "imap_intake", "office_folder_sync")
SWITCH_KEYS = (*OUTBOUND_SWITCH_KEYS, *INBOUND_SWITCH_KEYS)


def _state_path() -> Path:
    return Path(settings.ai_patrol_push_state_path).expanduser()


def _default_switch_value(key: str) -> bool:
    has_imap = bool(any(s.strip() for s in str(settings.imap_intake_accounts or "").split(",")) and settings.imap_intake_since.strip())
    return {
        "wechat_push_enabled": False,  # 微信追问默认关闭，重开须所有者本人明确确认（owner-decisions）
        "wecom_intake": bool(settings.wecom_intake_enabled),
        "feishu_intake": bool(settings.feishu_intake_enabled),
        "dingtalk_intake": bool(settings.dingtalk_intake_enabled),
        "imap_intake": has_imap,
    }.get(key, True)


def fresh_push_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, **{k: _default_switch_value(k) for k in SWITCH_KEYS}, "external_connectors": {}}


def _raw_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_ai_patrol_push_state() -> dict[str, Any]:
    data, state = _raw_state(), fresh_push_state()
    for k, v in data.items():
        if k not in state and k not in ("updated_by", "updated_at", "version", "external_connectors"):
            state[k] = v
    for k in SWITCH_KEYS:
        if isinstance(data.get(k), bool):
            state[k] = data[k]
    if isinstance(data.get("external_connectors"), dict):
        state["external_connectors"] = {str(k): bool(v) for k, v in data["external_connectors"].items() if isinstance(v, bool)}
    for k in ("updated_by", "updated_at"):
        if data.get(k) is not None:
            state[k] = data[k]
    return state


def connector_switch_enabled(key: str, state: dict[str, Any] | None = None) -> bool:
    """Check one built-in or external (`ext:<source_key>`) connector switch."""
    current = state if state is not None else load_ai_patrol_push_state()
    if key.startswith("ext:"):
        return bool((current.get("external_connectors") or {}).get(key[4:].strip(), True))
    if key not in SWITCH_KEYS:
        raise ValueError(f"unknown switch key: {key}")
    return bool(current[key])


def notification_switch_enabled(key: str) -> bool:
    return connector_switch_enabled(key)


def set_connector_switch(*, key: str, enabled: bool, actor: str, allowed_external_keys: Iterable[str] = ()) -> dict[str, Any]:
    """Persist one built-in or external connector switch decision atomically."""
    state = load_ai_patrol_push_state()
    if key.startswith("ext:"):
        ext_key, allowed = key[4:].strip(), set(allowed_external_keys)
        if not ext_key or (allowed and ext_key not in allowed):
            raise ValueError(f"unknown external connector switch key: {key}")
        state["external_connectors"] = {**(state.get("external_connectors") or {}), ext_key: bool(enabled)}
    elif key in SWITCH_KEYS:
        state[key] = bool(enabled)
    else:
        raise ValueError(f"unknown switch key: {key}")
    state.update(version=STATE_VERSION, updated_by=str(actor or "").strip()[:80] or "management_user", updated_at=utc_now().isoformat())
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)
    os.chmod(path, 0o600)
    return state


def set_notification_switch(*, key: str, enabled: bool, actor: str) -> dict[str, Any]:
    return set_connector_switch(key=key, enabled=enabled, actor=actor)
