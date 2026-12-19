"""Public notification providers."""

import hashlib

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.notification"


def ai_patrol_notification_key(*, lifecycle_key: str, event_key: str) -> str:
    """Return the stable send-once identity for one actionable patrol state.

    Model-written text, transient processing/outcome state, runtime commits,
    and Resident refresh hashes are deliberately excluded. Only a formal
    successor event is a new notification state.
    """

    parts = tuple(str(value or "").strip() for value in (lifecycle_key, event_key))
    if not all(parts):
        raise ValueError("AI patrol notification identity is incomplete")
    raw = "ai_patrol_wechat.v1\n" + "\n".join(parts)
    return "ai-patrol:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def legacy_ai_patrol_notification_key_v1(
    *, lifecycle_key: str, event_key: str, outcome: str
) -> str:
    """Recognize the short-lived v1 key only for silent upgrade adoption."""

    parts = tuple(str(value or "").strip() for value in (lifecycle_key, event_key, outcome))
    if not all(parts):
        raise ValueError("legacy AI patrol notification identity is incomplete")
    raw = "ai_patrol_wechat.v1\n" + "\n".join(parts)
    return "ai-patrol:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()


__all__ = [
    "MODULE_ID",
    "ai_patrol_notification_key",
    "legacy_ai_patrol_notification_key_v1",
    "module_is_enabled",
]


# Read-only symbols resolvable through "platform.notification.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
