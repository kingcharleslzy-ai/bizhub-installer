from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from backend.config import settings

logger = logging.getLogger(__name__)

DEFAULT_STORE: dict[str, Any] = {"accounts": {}, "recipients": []}
USER_MESSAGE_TYPE = 1
BOT_MESSAGE_TYPE = 2
FINISH_MESSAGE_STATE = 2
TEXT_ITEM_TYPE = 1


class ClawBotIlinkError(RuntimeError):
    pass


class ClawBotCredentialError(ClawBotIlinkError):
    pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store_path(path: str | Path | None = None) -> Path:
    return Path(path or settings.clawbot_credentials_path).expanduser()


def _fresh_store() -> dict[str, Any]:
    return {"accounts": {}, "recipients": []}


def load_clawbot_store(path: str | Path | None = None) -> dict[str, Any]:
    actual_path = _store_path(path)
    if not actual_path.exists():
        return _fresh_store()
    data = json.loads(actual_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ClawBotCredentialError(f"invalid ClawBot credential store: {actual_path}")
    accounts = data.get("accounts")
    recipients = data.get("recipients")
    if not isinstance(accounts, dict):
        data["accounts"] = {}
    if not isinstance(recipients, list):
        data["recipients"] = []
    return data


def save_clawbot_store(store: dict[str, Any], path: str | Path | None = None) -> None:
    actual_path = _store_path(path)
    actual_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(actual_path.parent, 0o700)
    tmp_path = actual_path.with_name(f".{actual_path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(actual_path)
    os.chmod(actual_path, 0o600)


def upsert_clawbot_account(
    store: dict[str, Any],
    *,
    account_id: str,
    token: str,
    base_url: str | None = None,
    user_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    if not account_id:
        raise ClawBotCredentialError("account_id is required")
    if not token:
        raise ClawBotCredentialError("token is required")
    accounts = store.setdefault("accounts", {})
    if not isinstance(accounts, dict):
        accounts = {}
        store["accounts"] = accounts
    existing = accounts.get(account_id) if isinstance(accounts.get(account_id), dict) else {}
    account = {
        **existing,
        "account_id": account_id,
        "name": name or existing.get("name") or account_id,
        "token": token,
        "base_url": base_url or existing.get("base_url") or settings.clawbot_ilink_base_url,
        "user_id": user_id or existing.get("user_id") or "",
        "updated_at": _utc_now_iso(),
    }
    accounts[account_id] = account
    return account


def resolve_clawbot_account(store: dict[str, Any], account_ref: str | None = None) -> dict[str, Any]:
    accounts = store.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise ClawBotCredentialError("no ClawBot account is configured; run scripts/clawbot_login.py first")
    if account_ref:
        if isinstance(accounts.get(account_ref), dict):
            return accounts[account_ref]
        for account in accounts.values():
            if isinstance(account, dict) and account.get("name") == account_ref:
                return account
        raise ClawBotCredentialError(f"ClawBot account not found: {account_ref}")
    if len(accounts) == 1:
        only = next(iter(accounts.values()))
        if isinstance(only, dict):
            return only
    raise ClawBotCredentialError("multiple ClawBot accounts exist; specify --account")


def upsert_clawbot_recipient(
    store: dict[str, Any],
    *,
    name: str,
    account_id: str,
    target_user_id: str,
    context_token: str | None = None,
    chat_type: str = "direct",
    last_text: str = "",
) -> dict[str, Any]:
    if not name:
        raise ClawBotCredentialError("recipient name is required")
    if not account_id:
        raise ClawBotCredentialError("recipient account_id is required")
    if not target_user_id:
        raise ClawBotCredentialError("recipient target_user_id is required")
    recipients = store.setdefault("recipients", [])
    if not isinstance(recipients, list):
        recipients = []
        store["recipients"] = recipients
    recipient = {
        "name": name,
        "account_id": account_id,
        "target_user_id": target_user_id,
        "context_token": context_token or "",
        "chat_type": chat_type,
        "last_text": last_text,
        "updated_at": _utc_now_iso(),
    }
    for idx, existing in enumerate(recipients):
        if isinstance(existing, dict) and existing.get("name") == name:
            recipients[idx] = {**existing, **recipient}
            return recipients[idx]
    recipients.append(recipient)
    return recipient


def resolve_clawbot_recipients(store: dict[str, Any], names: list[str] | None = None) -> list[dict[str, Any]]:
    recipients = store.get("recipients")
    if not isinstance(recipients, list) or not recipients:
        raise ClawBotCredentialError("no ClawBot recipients are configured; run scripts/clawbot_bind_recipient.py first")
    selected_names = names if names is not None else settings.clawbot_recipient_list
    if selected_names:
        by_name = {str(item.get("name")): item for item in recipients if isinstance(item, dict)}
        missing = [name for name in selected_names if name not in by_name]
        if missing:
            raise ClawBotCredentialError(f"ClawBot recipient not found: {', '.join(missing)}")
        return [by_name[name] for name in selected_names]
    raise ClawBotCredentialError("CLAWBOT_SUPERVISOR_RECIPIENTS is required for proactive sends")


def extract_clawbot_message_text(message: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in message.get("item_list") or []:
        if not isinstance(item, dict):
            continue
        text_item = item.get("text_item")
        if isinstance(text_item, dict) and text_item.get("text"):
            parts.append(str(text_item.get("text")).strip())
    return "\n".join(part for part in parts if part).strip()


def resolve_message_target(message: dict[str, Any]) -> tuple[str, str]:
    group_id = str(message.get("group_id") or "").strip()
    if group_id:
        return group_id, "group"
    return str(message.get("from_user_id") or "").strip(), "direct"


def split_wechat_text(text: str, *, limit: int = 3500) -> list[str]:
    value = str(text or "").strip()
    if not value:
        return [""]
    if len(value) <= limit:
        return [value]
    chunks: list[str] = []
    current = ""
    for paragraph in value.split("\n\n"):
        part = paragraph.strip()
        if not part:
            continue
        candidate = f"{current}\n\n{part}".strip() if current else part
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(part) > limit:
            chunks.append(part[:limit].rstrip())
            part = part[limit:].lstrip()
        current = part
    if current:
        chunks.append(current)
    return chunks or [value[:limit]]


class ClawBotIlinkClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        app_id: str | None = None,
        client_version: int | None = None,
        channel_version: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or settings.clawbot_ilink_base_url).rstrip("/")
        self.token = token or ""
        self.app_id = app_id or settings.clawbot_ilink_app_id
        self.client_version = int(client_version or settings.clawbot_ilink_client_version)
        self.channel_version = channel_version or settings.clawbot_ilink_channel_version
        self._http_client = http_client

    def _headers(self, *, body: str | None = None, token: str | None = None) -> dict[str, str]:
        headers = {
            "iLink-App-Id": self.app_id,
            "iLink-App-ClientVersion": str(self.client_version),
        }
        actual_token = token if token is not None else self.token
        if body is not None:
            headers.update(
                {
                    "Content-Type": "application/json",
                    "AuthorizationType": "ilink_bot_token",
                    "Content-Length": str(len(body.encode("utf-8"))),
                    "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode("utf-8")).decode("ascii"),
                }
            )
            if actual_token:
                headers["Authorization"] = f"Bearer {actual_token}"
        return headers

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.request(method, url, **kwargs)
        async with httpx.AsyncClient(timeout=kwargs.pop("timeout", 30.0)) as client:
            return await client.request(method, url, **kwargs)

    async def fetch_qr_code(self, *, bot_type: str | None = None) -> dict[str, Any]:
        actual_bot_type = bot_type or settings.clawbot_ilink_bot_type
        url = f"{self.base_url}/ilink/bot/get_bot_qrcode?bot_type={actual_bot_type}"
        response = await self._request("GET", url, headers=self._headers(), timeout=30.0)
        response.raise_for_status()
        return response.json()

    async def poll_qr_status(self, qrcode: str, *, base_url: str | None = None) -> dict[str, Any]:
        if not qrcode:
            raise ClawBotIlinkError("qrcode is required")
        actual_base_url = (base_url or self.base_url).rstrip("/")
        url = f"{actual_base_url}/ilink/bot/get_qrcode_status"
        response = await self._request(
            "GET",
            url,
            params={"qrcode": qrcode},
            headers=self._headers(),
            timeout=35.0,
        )
        response.raise_for_status()
        return response.json()

    async def wait_for_login(self, qrcode: str, *, timeout_seconds: int = 480) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + max(timeout_seconds, 1)
        polling_base_url = self.base_url
        while asyncio.get_running_loop().time() < deadline:
            payload = await self.poll_qr_status(qrcode, base_url=polling_base_url)
            status = str(payload.get("status") or "")
            if status == "scaned_but_redirect" and payload.get("redirect_host"):
                polling_base_url = f"https://{payload['redirect_host']}"
            elif status == "confirmed":
                if not payload.get("bot_token") or not payload.get("ilink_bot_id"):
                    raise ClawBotIlinkError("login confirmed but bot token or account id is missing")
                return {
                    "connected": True,
                    "bot_token": payload.get("bot_token"),
                    "account_id": payload.get("ilink_bot_id"),
                    "base_url": payload.get("baseurl") or polling_base_url,
                    "user_id": payload.get("ilink_user_id") or "",
                }
            elif status == "expired":
                raise ClawBotIlinkError("QR code expired")
            await asyncio.sleep(1)
        raise ClawBotIlinkError("login timed out")

    async def get_updates(self, *, cursor: str = "", timeout_seconds: float = 40.0) -> dict[str, Any]:
        body = json.dumps(
            {
                "get_updates_buf": cursor or "",
                "base_info": {"channel_version": self.channel_version},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        response = await self._request(
            "POST",
            f"{self.base_url}/ilink/bot/getupdates",
            content=body,
            headers=self._headers(body=body),
            timeout=timeout_seconds,
        )
        response.raise_for_status()
        return response.json()

    async def send_text(
        self,
        *,
        to_user_id: str,
        text: str,
        context_token: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> str:
        if not self.token:
            raise ClawBotIlinkError("ClawBot token is required for send_text")
        if not to_user_id:
            raise ClawBotIlinkError("to_user_id is required for send_text")
        client_id = f"bizhub-clawbot-{uuid.uuid4().hex}"
        msg: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": BOT_MESSAGE_TYPE,
            "message_state": FINISH_MESSAGE_STATE,
            "item_list": [{"type": TEXT_ITEM_TYPE, "text_item": {"text": text or ""}}],
        }
        if context_token:
            msg["context_token"] = context_token
        body = json.dumps(
            {
                "msg": msg,
                "base_info": {"channel_version": self.channel_version},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        response = await self._request(
            "POST",
            f"{self.base_url}/ilink/bot/sendmessage",
            content=body,
            headers=self._headers(body=body),
            timeout=timeout_seconds,
        )
        response.raise_for_status()
        if response.content:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            if isinstance(payload, dict) and int(payload.get("ret") or payload.get("errcode") or 0) != 0:
                raise ClawBotIlinkError(f"sendmessage failed: {payload.get('errmsg') or payload}")
        return client_id
