from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from typing import Any

from backend.config import settings
from backend.database import async_session
from .ingress_policy import ingress_policy

logger = logging.getLogger(__name__)

MAX_WECOM_REPLY_CHARS = 3800
CHATID_COMMANDS = {"chatid", "/chatid", "会话id", "会话ID"}


class WeComSupervisorBotError(RuntimeError):
    pass


class _SdkLogger:
    def __init__(self, name: str = "wecom-supervisor-bot") -> None:
        self._logger = logging.getLogger(name)

    def debug(self, message: str, *args: Any) -> None:
        self._logger.debug("%s%s", message, _fmt_args(args))

    def info(self, message: str, *args: Any) -> None:
        self._logger.info("%s%s", message, _fmt_args(args))

    def warn(self, message: str, *args: Any) -> None:
        self._logger.warning("%s%s", message, _fmt_args(args))

    def error(self, message: str, *args: Any) -> None:
        self._logger.error("%s%s", message, _fmt_args(args))


def _fmt_args(args: tuple[Any, ...]) -> str:
    safe = " ".join(_redact_text(str(arg)) for arg in args if arg is not None)
    return f" {safe}" if safe else ""


def _redact_text(text: str) -> str:
    secret = settings.wecom_supervisor_bot_secret
    if secret:
        text = text.replace(secret, "[redacted]")
    # 客户端下载出错时把完整地址写进错误：签名参数在有效期内能直接取原件，日志里只留地址不留参数。
    return re.sub(r"(https?://[^\s?\"']+)\?[^\s\"']*", r"\1?[redacted]", text)


_WATCH_SECONDS = 30


class WeComTakenOver(RuntimeError):
    """同一机器人已被别处的新连接接管：本进程让出，不再重连。"""


def _trim_text(text: str, *, limit: int = MAX_WECOM_REPLY_CHARS) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    suffix = "\n\n（回复已截断）"
    if limit <= len(suffix):
        return suffix[:limit]
    return value[: limit - len(suffix)].rstrip() + suffix


def _require_bot_config(*, require_chatid: bool = False, intake: bool = False) -> None:
    from . import message_store as store

    # 通用收件与问答共用同一机器人身份、同一条连接，不另开第二条长连接。
    if not (settings.wecom_supervisor_bot_enabled or intake and ("wecom" in store.intake_sources() or settings.wecom_intake_enabled)):
        raise WeComSupervisorBotError("WECOM_SUPERVISOR_BOT_ENABLED is not enabled")
    if not settings.wecom_supervisor_bot_id or not settings.wecom_supervisor_bot_secret:
        raise WeComSupervisorBotError("WECOM_SUPERVISOR_BOT_ID / WECOM_SUPERVISOR_BOT_SECRET are required")
    if require_chatid and not settings.wecom_supervisor_bot_home_chatid:
        raise WeComSupervisorBotError("WECOM_SUPERVISOR_BOT_HOME_CHATID is required for proactive daily report")


def _load_sdk() -> tuple[Any, Any]:
    try:
        from wecom_aibot_sdk import WSClient, generate_req_id
    except ImportError as exc:
        raise WeComSupervisorBotError("wecom-aibot-sdk is not installed") from exc
    return WSClient, generate_req_id


def _build_client(*, intake: bool = False) -> Any:
    _require_bot_config(intake=intake)
    WSClient, _generate_req_id = _load_sdk()
    return WSClient(
        bot_id=settings.wecom_supervisor_bot_id,
        secret=settings.wecom_supervisor_bot_secret,
        ws_url=settings.wecom_supervisor_bot_ws_url or "",
        logger=_SdkLogger(),
        max_reconnect_attempts=-1,
        request_timeout=30000,
    )


def _extract_text_content(frame: dict[str, Any]) -> str:
    body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
    text_payload = body.get("text")
    if isinstance(text_payload, dict):
        return str(text_payload.get("content") or "").strip()
    if isinstance(text_payload, str):
        return text_payload.strip()
    return str(body.get("content") or "").strip()


def _extract_chatid(frame: dict[str, Any]) -> str:
    body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
    for key in ("chatid", "chat_id", "roomid", "conversation_id"):
        value = body.get(key)
        if value:
            return str(value).strip()
    event = body.get("event")
    if isinstance(event, dict):
        for key in ("chatid", "chat_id", "roomid", "conversation_id"):
            value = event.get(key)
            if value:
                return str(value).strip()
    return ""


def _is_daily_report_request(content: str) -> bool:
    compact = content.strip()
    return any(token in compact for token in ("日报", "日总结", "每日总结", "今日总结", "今天总结", "工作总结"))


async def _bound_owner(frame: dict[str, Any]) -> str:
    # 群名、群主、转发原话及定时推送目的地都不是主动查账授权。
    body = frame.get("body") or {}
    sender = body.get("from") or {}
    if (body.get("chattype") != "single" or not isinstance(sender, dict)
            or body.get("aibotid") != settings.wecom_supervisor_bot_id or not settings.erpnext_company):
        return ""
    binding = settings.wecom_supervisor_private_bindings.get(str(sender.get("userid") or ""))
    token = settings.wecom_supervisor_private_tokens.get(binding)
    if not binding or not token or binding in {"Administrator", "Guest"}:
        return ""
    from backend.architecture.profile_registry import get_runtime_registry
    client_cls = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient")
    erp = client_cls.from_settings()
    caller = client_cls(base_url=settings.erpnext_base_url, site=settings.erpnext_site, token=token)
    try:
        user = await erp.get("User", binding, live=True)
        if (not user.get("enabled") or user.get("name") != binding
                or settings.erpnext_owner_role not in {r.get("role") for r in user.get("roles", [])}):
            return ""
        if await caller.read_method_get("frappe.auth.get_logged_user") != binding:
            return ""
        companies = await caller.read_method("frappe.client.get_list", doctype="Company",
                                          fields=["name"], limit_page_length=2)
        restrictions = await erp.read_method("frappe.client.get_list", doctype="User Permission", fields=["name"],
                                            filters=[["user", "=", binding]], limit_page_length=1)
        if restrictions == [] and companies == [{"name": settings.erpnext_company}]:
            return binding
        return ""
    finally:
        await caller.close()
        await erp.close()


async def _connect_and_wait_authenticated(client: Any, *, timeout_seconds: float = 15.0) -> None:
    authenticated = asyncio.Event()
    client.on("authenticated", lambda: authenticated.set())
    await client.connect()
    await asyncio.wait_for(authenticated.wait(), timeout=timeout_seconds)


async def _answer_text_message(client: Any, frame: dict[str, Any]) -> None:
    _WSClient, generate_req_id = _load_sdk()
    content = _extract_text_content(frame)
    stream_id = generate_req_id("bizhub_supervisor")
    receipt = "收到消息。请登录工作台查看业务资料。"
    try:
        user = await _bound_owner(frame)
        if not user or not content:
            reply = receipt
        else:
            # The operations shell owns the supervisor chat Owner; resolve it as
            # a declared Profile capability so the ingress shell keeps no import
            # edge into ``platform.operations``.  A missing provider fails closed.
            from backend.modules.platform.agent_runtime.public import installed_agent_host

            run_supervisor_chat = installed_agent_host().registry.resolve_capability(
                "operations.supervisor_chat.platform.operations",
                "run_supervisor_chat",
            )
            async with async_session() as session:
                payload = await asyncio.wait_for(
                    run_supervisor_chat(db=session, content=content, bound_user=user),
                    timeout=float(settings.wecom_supervisor_bot_reply_timeout_seconds),
                )
            assistant = payload.get("assistant_message") if isinstance(payload, dict) else {}
            reply = str((assistant or {}).get("content") or "结论：总监没有返回有效回答。")
        if user and await _bound_owner(frame) != user:
            reply = receipt
    except Exception:
        logger.warning("wecom supervisor private reply unavailable")
        reply = receipt
    await client.reply_stream(frame, stream_id, _trim_text(reply), finish=True)


async def _answer_enter_chat(client: Any, frame: dict[str, Any]) -> None:
    chatid = _extract_chatid(frame)
    if chatid and not settings.wecom_supervisor_bot_home_chatid:
        logger.info("wecom supervisor bot entered chatid=%s", chatid)
    await client.reply_welcome(
        frame,
        {
            "msgtype": "text",
            "text": {
                "content": "请登录工作台查看业务资料。",
            },
        },
    )


async def _receive_media(client: Any, frame: dict[str, Any]) -> None:
    """图片、文件、图文混排和语音（仅转写）进通用收件；回一句不带金额的回执。不收的不回话。"""
    from .channel_intake import wecom_receive

    try:
        receipt = await wecom_receive(client, frame)
    except Exception:  # noqa: BLE001  # 结果没核实：可能没留住，也可能已收妥只是回读失败，不能直接叫人重发
        logger.warning("wecom intake failed", exc_info=True)
        receipt = "收件结果暂未核实，请先在工作台查看；没有这一件再重发。"
    if receipt:
        _WSClient, generate_req_id = _load_sdk()
        await client.reply_stream(frame, generate_req_id("bizhub_intake"), _trim_text(receipt), finish=True)


def _intake_status(state: str, error: str | None = None) -> None:
    from .channel_intake import report

    report("wecom", state, error)


async def run_wecom_supervisor_bot(*, intake: bool = False) -> None:
    """Run the persistent WeCom AI Bot long-connection service.

    ``intake`` 由通用收件工种打开：同一身份一条连接，文字照旧走问答，图片、文件、图文混排和语音转写进收件。"""

    client = _build_client(intake=intake)
    client.on("connected", lambda: logger.info("wecom supervisor bot websocket connected"))
    client.on("authenticated", lambda: logger.info("wecom supervisor bot authenticated"))
    client.on("disconnected", lambda reason: logger.warning("wecom supervisor bot disconnected: %s", reason))
    client.on("reconnecting", lambda attempt: logger.warning("wecom supervisor bot reconnecting: attempt=%s", attempt))
    client.on("error", lambda error: logger.error("wecom supervisor bot sdk error: %s", _redact_text(str(error))))
    if settings.wecom_supervisor_bot_enabled:
        # 只开收件、关着问答时不挂问答：别让收件开关把已关掉的查账问答又打开。
        client.on("message.text", lambda frame: _answer_text_message(client, frame))
        client.on("event.enter_chat", lambda frame: _answer_enter_chat(client, frame))
    if intake or settings.wecom_supervisor_bot_enabled:
        if intake:
            client.on("authenticated", lambda: _intake_status("ready"))
            client.on("disconnected", lambda reason: _intake_status("error", f"连接断开：{reason}"))
        # 媒体入口内按 wecom_intake 热开关即时决定是否收件，关闭收件绝不中断同一连接上的总管问答。
        for kind in ("image", "file", "mixed", "voice"):
            client.on(f"message.{kind}", lambda frame: _receive_media(client, frame))
    taken_over = asyncio.Event()
    # 同一机器人在别处建了新连接时，平台通知旧端让出；客户端随即停止重连。这时不能再去抢回来，否则两端来回顶。
    client.on("event.disconnected_event", lambda _frame: taken_over.set())
    await client.connect()
    # 锁定版客户端在平台正常关闭连接时只是静静停收，不报断线也不重连：连着三分钟没连上就交给外层守护重建。
    lost = 0
    while True:
        await asyncio.sleep(_WATCH_SECONDS)
        if taken_over.is_set():
            try:
                await client.disconnect()
            finally:
                raise WeComTakenOver("企微机器人已在别处建立新连接，本进程让出，不再重连")
        lost = 0 if client.is_connected else lost + 1
        if lost * _WATCH_SECONDS >= 180:
            try:
                await client.disconnect()
            finally:
                raise ConnectionError("企微连接已断开且未自动重连")


def _daily_brief_push_enabled() -> bool:
    import json
    from pathlib import Path

    try:
        data = json.loads(Path(settings.ai_patrol_push_state_path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    val = data.get("daily_brief_push_enabled") if isinstance(data, dict) else None
    return val if isinstance(val, bool) else True


async def send_supervisor_daily_report(
    *,
    chatid: str | None = None,
    target_date: date | None = None,
) -> dict[str, Any]:
    """Send one proactive daily report over the WeCom WebSocket channel."""
    if not _daily_brief_push_enabled():
        return {"status": "skipped", "reason": "daily_brief_push_disabled"}

    _require_bot_config(require_chatid=chatid is None)
    actual_chatid = chatid or settings.wecom_supervisor_bot_home_chatid
    build_report = ingress_policy().require("build_supervisor_daily_report")
    client = _build_client()
    try:
        await _connect_and_wait_authenticated(client)
        report = await build_report(target_date=target_date)
        frame = await client.send_message(
            actual_chatid,
            {
                "msgtype": "markdown",
                "markdown": {"content": _trim_text(report.text)},
            },
        )
        return {
            "status": "ok",
            "chatid": actual_chatid,
            "target_date": report.target_date.isoformat(),
            "response": {
                "errcode": frame.get("errcode"),
                "errmsg": frame.get("errmsg"),
            } if isinstance(frame, dict) else {},
        }
    finally:
        try:
            await client.disconnect()
        except Exception:
            logger.exception("failed to disconnect wecom supervisor bot client")
