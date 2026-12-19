from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from backend.config import settings


class WorktoolBridgeError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorktoolRecipient:
    alias: str
    title: str
    room_type: int


def _trim(value: Any) -> str:
    return str(value or "").strip()


def worktool_title_is_wechat_interop(title: Any) -> bool:
    text = _trim(title)
    return bool(text) and ("＠微信" in text or "@微信" in text or "微信" in text)


def worktool_title_is_confirmed_wechat(title: Any) -> bool:
    text = _trim(title)
    if not text:
        return False
    return text in set(settings.worktool_supervisor_confirmed_wechat_title_list)


def worktool_title_is_wechat_target(title: Any) -> bool:
    return worktool_title_is_wechat_interop(title) or worktool_title_is_confirmed_wechat(title)


def _base_url() -> str:
    return settings.worktool_bridge_url.rstrip("/")


def _read_token() -> str:
    token = _trim(settings.worktool_bridge_token)
    if token:
        return token
    token_file = _trim(settings.worktool_bridge_token_file)
    if not token_file:
        raise WorktoolBridgeError("WORKTOOL_BRIDGE_TOKEN_FILE is required")
    try:
        token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise WorktoolBridgeError(f"cannot read WorkTool bridge token file: {token_file}") from exc
    if not token:
        raise WorktoolBridgeError(f"WorkTool bridge token file is empty: {token_file}")
    return token


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_read_token()}"}


def parse_worktool_recipients(raw: str | None = None) -> dict[str, WorktoolRecipient]:
    recipients: dict[str, WorktoolRecipient] = {}
    for item in str(raw if raw is not None else settings.worktool_supervisor_recipients or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        alias, target = entry.split("=", 1) if "=" in entry else (entry, entry)
        alias = alias.strip()
        target = target.strip()
        title = target
        room_type = 1
        if ":" in target:
            maybe_title, maybe_type = target.rsplit(":", 1)
            try:
                room_type = int(maybe_type.strip())
                title = maybe_title.strip()
            except ValueError:
                title = target
        if not alias or not title:
            continue
        recipient = WorktoolRecipient(alias=alias, title=title, room_type=room_type)
        recipients[alias] = recipient
        recipients.setdefault(title, recipient)
    return recipients


def resolve_worktool_recipient(name: str) -> WorktoolRecipient:
    key = _trim(name)
    if not key:
        raise WorktoolBridgeError("WorkTool recipient name is required")
    recipients = parse_worktool_recipients()
    recipient = recipients.get(key)
    if recipient is None:
        raise WorktoolBridgeError(f"WorkTool recipient is not configured: {key}")
    return recipient


def worktool_recipient_is_policy_allowed(recipient_name: str) -> tuple[bool, str]:
    try:
        recipient = resolve_worktool_recipient(recipient_name)
    except WorktoolBridgeError as exc:
        return False, str(exc)
    allowed_aliases = set(settings.worktool_supervisor_allowed_recipient_alias_list)
    if not allowed_aliases:
        return False, "recipient_alias_policy_empty"
    if recipient.alias not in allowed_aliases:
        return False, f"recipient_alias_not_allowed:{recipient.alias}"
    allowed_room_types = set(settings.worktool_supervisor_allowed_room_type_list)
    if not allowed_room_types:
        return False, "room_type_policy_empty"
    if recipient.room_type not in allowed_room_types:
        return False, f"room_type_not_allowed:{recipient.room_type}"
    if recipient.room_type == 2 and not worktool_title_is_wechat_target(recipient.title):
        return False, "external_wechat_title_required"
    return True, "allowed"


def enforce_worktool_send_policy(*, recipient_name: str, event_type: str) -> WorktoolRecipient:
    recipient = resolve_worktool_recipient(recipient_name)
    allowed_aliases = set(settings.worktool_supervisor_allowed_recipient_alias_list)
    if not allowed_aliases:
        raise WorktoolBridgeError("WorkTool send blocked by recipient policy: no_allowed_recipients")
    if recipient.alias not in allowed_aliases:
        raise WorktoolBridgeError(f"WorkTool send blocked by recipient policy: alias={recipient.alias}")
    allowed_room_types = set(settings.worktool_supervisor_allowed_room_type_list)
    if not allowed_room_types:
        raise WorktoolBridgeError("WorkTool send blocked by room policy: no_allowed_room_types")
    if recipient.room_type not in allowed_room_types:
        raise WorktoolBridgeError(f"WorkTool send blocked by room policy: alias={recipient.alias} room_type={recipient.room_type}")
    if recipient.room_type == 2 and not worktool_title_is_wechat_target(recipient.title):
        raise WorktoolBridgeError(
            f"WorkTool send blocked by recipient policy: external_wechat_title_required alias={recipient.alias}"
        )
    normalized_event_type = _trim(event_type)
    allowed_event_types = set(settings.worktool_supervisor_allowed_event_type_list)
    if not allowed_event_types:
        raise WorktoolBridgeError("WorkTool send blocked by event policy: no_allowed_event_types")
    if normalized_event_type not in allowed_event_types:
        raise WorktoolBridgeError(
            f"WorkTool send blocked by event policy: alias={recipient.alias} event_type={normalized_event_type or 'missing'}"
        )
    return recipient


def _message_id_from_payload(payload: dict[str, Any]) -> str:
    message_id = _trim(payload.get("messageId") or payload.get("message_id"))
    if not message_id:
        raise WorktoolBridgeError("WorkTool bridge response has no messageId")
    return message_id


def _bridge_meta(value: Any | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _event_payload(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {}
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else {}


def _event_matches_message(event: dict[str, Any], message_id: str) -> bool:
    payload = _event_payload(event)
    candidates = [
        event.get("messageId"),
        event.get("message_id"),
        payload.get("messageId"),
        payload.get("message_id"),
        payload.get("rawMsg"),
        payload.get("raw_msg"),
    ]
    for item in payload.get("list") or []:
        if isinstance(item, dict):
            candidates.extend([item.get("messageId"), item.get("message_id"), item.get("rawMsg"), item.get("raw_msg")])
    return any(_trim(item) == message_id for item in candidates)


def _execution_items(event: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _event_payload(event)
    rows = payload.get("list")
    if isinstance(rows, list):
        return [item for item in rows if isinstance(item, dict)]
    return [payload] if payload else []


def execution_result_success(event: dict[str, Any]) -> bool:
    for item in _execution_items(event):
        error_code = item.get("errorCode", item.get("error_code"))
        success_list = item.get("successList", item.get("success_list"))
        fail_list = item.get("failList", item.get("fail_list"))
        if str(error_code) == "0" and isinstance(success_list, list) and success_list and not fail_list:
            return True
    return False


def execution_result_success_for_title(event: dict[str, Any], expected_title: str) -> bool:
    expected = _trim(expected_title)
    if not expected:
        return False
    for item in _execution_items(event):
        error_code = item.get("errorCode", item.get("error_code"))
        success_list = item.get("successList", item.get("success_list"))
        fail_list = item.get("failList", item.get("fail_list"))
        if str(error_code) != "0" or not isinstance(success_list, list) or fail_list:
            continue
        if any(_trim(title) == expected for title in success_list):
            return True
    return False


class WorktoolBridgeClient:
    def __init__(self, *, base_url: str | None = None, robot_id: str | None = None, http_client: httpx.AsyncClient | None = None) -> None:
        self.base_url = (base_url or _base_url()).rstrip("/")
        self.robot_id = _trim(robot_id or settings.worktool_robot_id)
        self._http_client = http_client

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.base_url}{path}"
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(_headers())
        if self._http_client is not None:
            response = await self._http_client.request(method, url, headers=headers, **kwargs)
            response.raise_for_status()
            return response
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            response = await client.request(method, url, headers=headers, **kwargs)
            response.raise_for_status()
            return response

    async def check_health(self) -> dict[str, Any]:
        response = await self._request("GET", "/health")
        payload = response.json()
        if not isinstance(payload, dict):
            raise WorktoolBridgeError("WorkTool bridge health response is not an object")
        return payload

    async def require_ready(self) -> dict[str, Any]:
        payload = await self.check_health()
        if not payload.get("worktoolReady"):
            warnings = payload.get("warnings") if isinstance(payload.get("warnings"), list) else []
            raise WorktoolBridgeError(f"WorkTool bridge is not ready: {warnings}")
        return payload

    async def send_text(
        self,
        *,
        recipient: WorktoolRecipient,
        content: str,
        meta: Any | None = None,
        idempotency_key: str | None = None,
        allow_duplicate: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "robotId": self.robot_id,
            "title": recipient.title,
            "roomType": recipient.room_type,
            "content": content,
            "meta": _bridge_meta(meta),
        }
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        if allow_duplicate:
            body["allowDuplicate"] = True
        response = await self._request("POST", "/api/send-text", json=body, timeout=20.0)
        payload = response.json()
        if not isinstance(payload, dict):
            raise WorktoolBridgeError("WorkTool bridge send response is not an object")
        if not payload.get("delivered"):
            raise WorktoolBridgeError(f"WorkTool bridge did not deliver to tablet: {payload}")
        _message_id_from_payload(payload)
        return payload

    async def events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        response = await self._request("GET", f"/events?robotId={self.robot_id}&limit={limit}")
        payload = response.json()
        if not isinstance(payload, list):
            raise WorktoolBridgeError("WorkTool bridge events response is not a list")
        return [item for item in payload if isinstance(item, dict)]

    async def wait_execution_result(
        self,
        message_id: str,
        *,
        timeout_seconds: float | None = None,
        expected_title: str | None = None,
    ) -> dict[str, Any]:
        timeout = float(timeout_seconds or settings.worktool_execution_timeout_seconds)
        poll_interval = max(float(settings.worktool_event_poll_interval_seconds or 1.0), 0.2)
        deadline = asyncio.get_running_loop().time() + max(timeout, 1.0)
        while asyncio.get_running_loop().time() <= deadline:
            for event in reversed(await self.events(limit=200)):
                if str(event.get("kind") or "") != "execution_result":
                    continue
                if _event_matches_message(event, message_id):
                    if execution_result_success(event):
                        if expected_title and not execution_result_success_for_title(event, expected_title):
                            raise WorktoolBridgeError(
                                f"WorkTool execution_result target mismatch: expected_title={expected_title}"
                            )
                        return event
                    raise WorktoolBridgeError(f"WorkTool execution_result failed: {_event_payload(event)}")
            await asyncio.sleep(poll_interval)
        raise WorktoolBridgeError(f"WorkTool execution_result timed out: {message_id}")

    async def send_text_and_wait(
        self,
        *,
        recipient: WorktoolRecipient,
        content: str,
        meta: Any | None = None,
        idempotency_key: str | None = None,
        allow_duplicate: bool = False,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        health = await self.require_ready()
        send_payload = await self.send_text(
            recipient=recipient,
            content=content,
            meta=meta,
            idempotency_key=idempotency_key,
            allow_duplicate=allow_duplicate,
        )
        message_id = _message_id_from_payload(send_payload)
        execution_event = await self.wait_execution_result(
            message_id,
            timeout_seconds=timeout_seconds,
            expected_title=recipient.title,
        )
        return {
            "status": "ok",
            "message_id": message_id,
            "recipient": {
                "alias": recipient.alias,
                "title": recipient.title,
                "room_type": recipient.room_type,
                "is_wechat_interop_target": worktool_title_is_wechat_target(recipient.title),
            },
            "health": {"worktoolReady": bool(health.get("worktoolReady")), "warnings": health.get("warnings") or []},
            "send_response": send_payload,
            "execution_result": execution_event,
        }


async def send_worktool_text_to_recipient(
    *,
    recipient_name: str,
    content: str,
    event_type: str,
    meta: Any | None = None,
    idempotency_key: str | None = None,
    allow_duplicate: bool = False,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    recipient = enforce_worktool_send_policy(recipient_name=recipient_name, event_type=event_type)
    client = WorktoolBridgeClient()
    return await client.send_text_and_wait(
        recipient=recipient,
        content=content,
        meta=meta,
        idempotency_key=idempotency_key,
        allow_duplicate=allow_duplicate,
        timeout_seconds=timeout_seconds,
    )
