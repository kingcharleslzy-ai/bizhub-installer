"""通用收件渠道：原生收信、企微、飞书、钉钉统一落到同一收件和幂等入口（三方合议 6.2、第 4 批）。

为什么这样做：
- 渠道只是投件的口子，原件、分号、额度、幂等、读单都走直投那一条（``message_store``），不另立收件表或读单岗位；
- 长连接走官方客户端出站连接，不开公网回调端口；三家各自单独开关、默认关，凭据不全、没给来源额度就不连；
- 先留最小收件（平台消息号和资源键）再按平台协议应答，之后才取原件：应答之前进程崩了，平台会重推，
  同一幂等键不重记；应答之后、取原件之前崩了，重启时按已留的资源键补取（企微原件链接五分钟过期，补不了就如实关单请重发）；
- 发送者、群名、邮箱发件地址都只作证据，不是记账授权（三方合议 4.3）；机器人自己发的、别家企业的、没点名的群一律不收；
- 一个渠道断了、撤权或没配，只记它自己的状态，不影响直投和其他渠道。

渠道状态写在本机数据卷 ``channel-status.json``，总管任务板只读这份文件和配置（见 ``channel_status``）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from backend.config import settings

from . import message_store as store

logger = logging.getLogger(__name__)

CHANNEL_LABELS = {"imap": "邮箱收件", "wecom": "企微收件", "feishu": "飞书收件", "dingtalk": "钉钉收件"}
_SDK_MODULES = {"wecom": "wecom_aibot_sdk", "feishu": "lark_oapi", "dingtalk": "dingtalk_stream"}
STATUS_FILE = "channel-status.json"
IMAP_CURSOR_FILE = "imap-intake-cursor.json"
_RETRY_SECONDS = 30
_PENDING_GRACE_SECONDS = 60          # 刚留的收件正在取原件，补取前先等一会儿
_GIVE_UP_SECONDS = 6 * 3600          # 飞书、钉钉资源键过了这么久还取不到就如实关单
WECOM_URL_TTL_SECONDS = 300          # 企微官方：图片、文件链接五分钟内有效
_FEISHU_ACK_SECONDS = 2.5            # 飞书长连接要求三秒内处理完，否则重推
_status_lock = threading.Lock()


class Ignored(Exception):
    """不收这一条（机器人回声、别家企业、没点名的群、没有原件的消息）。只记日志，按平台协议正常应答。"""


@dataclass
class ChannelItem:
    channel: str
    org: str
    app: str
    conversation: str
    sender: str
    external_id: str
    refs: list[dict[str, Any]]
    note: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    # 不落库的一次性取件参数（企微加密链接和密钥）：链接五分钟过期，没必要也不该长期保存。
    transient: list[dict[str, Any]] = field(default_factory=list)
    close_reason: str = ""  # 只有转写、没有原件时如实关单的原因


def _names(value: str) -> frozenset[str]:
    return frozenset(item.strip() for item in str(value or "").split(",") if item.strip())


def channel_disabled_reason(channel: str) -> str | None:
    """渠道没就绪的原因；就绪返回 None。只看配置、热开关和已装客户端，不连外网。"""
    if not settings.erpnext_site or not settings.erpnext_company:
        return "未配置已禁用"
    has_creds = {
        "imap": bool(_names(settings.imap_intake_accounts) and settings.imap_intake_since.strip()),
        "wecom": bool(settings.wecom_supervisor_bot_id and settings.wecom_supervisor_bot_secret),
        "feishu": bool(settings.feishu_app_id and settings.feishu_app_secret and settings.feishu_tenant_key),
        "dingtalk": bool(settings.dingtalk_client_id and settings.dingtalk_client_secret and settings.dingtalk_corp_id),
    }[channel]
    if not has_creds:
        return "未配置已禁用"
    module = _SDK_MODULES.get(channel)
    if module and importlib.util.find_spec(module) is None:
        return "未装官方客户端"
    if channel not in store.intake_sources():
        return "已手动关闭"
    return None


def enabled_channels() -> list[str]:
    return [channel for channel in CHANNEL_LABELS if channel_disabled_reason(channel) is None]


# ---------- 状态 ----------

def _data_dir() -> Path:
    return Path(settings.deploy_path("data"))


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def report(channel: str, state: str, error: str | None = None) -> None:
    """state: connecting / ready / error。ready 才刷新“上次成功时间”；错误原因不带凭据。"""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with _status_lock:
            path = _data_dir() / STATUS_FILE
            data = _read_json(path)
            entry = data.setdefault(channel, {})
            entry.update(state=state, updated_at=now)
            if state == "ready":
                entry.update(last_success_at=now, error=None)
            elif state == "error":
                entry.update(last_error_at=now, error=_redact(str(error or "连接异常"))[:200])
            _write_json(path, data)
    except OSError:
        # 状态只是给人看的：写不进（数据卷满）只记日志，绝不能让守护以为渠道挂了再起一条同身份连接。
        logger.warning("channel %s status not written", channel, exc_info=True)


def _redact(text: str) -> str:
    for secret in (settings.feishu_app_secret, settings.dingtalk_client_secret, settings.wecom_supervisor_bot_secret):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def channel_status() -> list[dict[str, Any]]:
    """四个渠道各一行：未配置已禁用 / 已授权就绪 / 异常，带上次成功时间。只读本机状态文件和配置。"""
    data = _read_json(_data_dir() / STATUS_FILE)
    rows = []
    for channel, label in CHANNEL_LABELS.items():
        reason = channel_disabled_reason(channel)
        entry = data.get(channel) if isinstance(data.get(channel), dict) else {}
        state = "disabled" if reason else str(entry.get("state") or "connecting")
        if state == "error":
            reason = f"异常：{entry.get('error') or '连接异常'}"
        elif state == "connecting" and not reason:
            reason = "连接中"
        rows.append(dict(channel=channel, label=label, state=state, reason=reason,
                         last_success_at=entry.get("last_success_at"), updated_at=entry.get("updated_at")))
    return rows


# ---------- 各平台消息 → 统一收件 ----------

_MAX_REFS = 10


def _within_limit(refs: list[Any]) -> list[Any]:
    # 截掉多出的原件会让下游以为整批收妥：超过就整条不收，请本人分批发。
    if len(refs) > _MAX_REFS:
        raise ValueError(f"一次最多 {_MAX_REFS} 个原件，请分批发送")
    return refs


def _allowed_conversation(chat_type_single: bool, conversation: str, allow: frozenset[str]) -> bool:
    # 单聊只能是本人投件；群里谁都能发，必须是管理员点名的会话。
    return chat_type_single or conversation in allow


def parse_feishu(payload: dict[str, Any]) -> ChannelItem:
    """飞书 im.message.receive_v1（企业自建应用长连接）。核应用、租户、发送者类型和会话。"""
    header = payload.get("header") or {}
    event = payload.get("event") or {}
    sender = event.get("sender") or {}
    message = event.get("message") or {}
    if (header.get("event_type") != "im.message.receive_v1" or header.get("app_id") != settings.feishu_app_id
            or header.get("tenant_key") != settings.feishu_tenant_key):
        raise PermissionError("应用或租户与本公司配置不符")
    if sender.get("sender_type") != "user":
        raise Ignored("机器人或应用自己发的消息")
    if sender.get("tenant_key") not in (None, "", settings.feishu_tenant_key):
        raise Ignored("别家企业的发送者")
    open_id = ((sender.get("sender_id") or {}).get("open_id") or "").strip()
    chat_id = str(message.get("chat_id") or "")
    if not open_id or not message.get("message_id") or not chat_id:
        raise Ignored("缺发送者、会话或消息号")
    if not _allowed_conversation(message.get("chat_type") == "p2p", chat_id, _names(settings.feishu_intake_chats)):
        raise Ignored("群未点名为收件会话")
    try:
        content = json.loads(message.get("content") or "{}")
    except ValueError as exc:
        raise Ignored("消息内容不是合法格式") from exc
    kind = message.get("message_type")
    refs, texts = [], []
    if kind == "image" and content.get("image_key"):
        refs.append(dict(kind="image", key=content["image_key"]))
    elif kind == "file" and content.get("file_key"):
        refs.append(dict(kind="file", key=content["file_key"], name=str(content.get("file_name") or "")[:140]))
    elif kind == "post":
        body = content if "content" in content else next((v for v in content.values() if isinstance(v, dict)), {})
        texts.append(str(body.get("title") or ""))
        for line in body.get("content") or []:
            for node in line if isinstance(line, list) else []:
                if node.get("tag") == "img" and node.get("image_key"):
                    refs.append(dict(kind="image", key=node["image_key"]))
                elif node.get("tag") == "file" and node.get("file_key"):  # 富文本里夹的文件（官方客户端同样认）
                    refs.append(dict(kind="file", key=node["file_key"], name=str(node.get("file_name") or "")[:140]))
                elif node.get("tag") == "text":
                    texts.append(str(node.get("text") or ""))
    if not refs:
        raise Ignored("没有原件（文字、语音等不进收件）")
    return ChannelItem(channel="feishu", org=settings.feishu_tenant_key, app=settings.feishu_app_id,
                       conversation=chat_id, sender=open_id, external_id=str(message["message_id"]), refs=_within_limit(refs),
                       note=" ".join(t for t in texts if t).strip()[:4000],
                       evidence=dict(event_id=header.get("event_id"), chat_type=message.get("chat_type"),
                                     message_type=kind, create_time=message.get("create_time")))


def parse_dingtalk(data: dict[str, Any], frame_id: str | None) -> ChannelItem:
    """钉钉 Stream 机器人消息。帧号只当证据（重投会换），正文 msgId 才是幂等键；downloadCode 只能用本机器人换取。"""
    if (data.get("chatbotCorpId") != settings.dingtalk_corp_id or data.get("robotCode") != settings.dingtalk_client_id):
        raise PermissionError("企业或机器人与本公司配置不符")
    sender = str(data.get("senderStaffId") or data.get("senderId") or "").strip()
    if not sender or data.get("senderId") == data.get("chatbotUserId"):
        raise Ignored("机器人自己发的消息")
    if data.get("senderCorpId") not in (None, "", settings.dingtalk_corp_id):
        raise Ignored("别家企业的发送者")
    conversation = str(data.get("conversationId") or "")
    if not conversation or not data.get("msgId"):
        raise Ignored("缺会话或消息号")
    if not _allowed_conversation(str(data.get("conversationType")) == "1", conversation,
                                 _names(settings.dingtalk_intake_conversations)):
        raise Ignored("群未点名为收件会话")
    kind, content = data.get("msgtype"), data.get("content") or {}
    refs, texts, close = [], [], ""
    if kind == "picture" and content.get("downloadCode"):
        refs.append(dict(kind="image", code=content["downloadCode"]))
    elif kind == "file" and content.get("downloadCode"):
        refs.append(dict(kind="file", code=content["downloadCode"], name=str(content.get("fileName") or "")[:140]))
    elif kind == "richText":
        for node in content.get("richText") or []:
            if node.get("downloadCode") and node.get("type", "picture") == "picture":
                refs.append(dict(kind="image", code=node["downloadCode"]))
            elif node.get("text"):
                texts.append(str(node["text"]))
    elif kind == "audio" and content.get("recognition"):
        refs.append(dict(kind="transcript"))
        texts.append("【仅转写，未取得原声】" + str(content["recognition"]))
        close = "钉钉语音只收转写文字，请改发原单图片或文件"
    if not refs:
        raise Ignored("没有原件（文字、视频等不进收件）")
    return ChannelItem(channel="dingtalk", org=settings.dingtalk_corp_id, app=settings.dingtalk_client_id,
                       conversation=conversation, sender=sender, external_id=str(data["msgId"]), refs=_within_limit(refs),
                       note=" ".join(texts).strip()[:4000], close_reason=close,
                       evidence=dict(frame_id=frame_id, conversation_type=data.get("conversationType"),
                                     message_type=kind, create_at=data.get("createAt")))


def parse_wecom(frame: dict[str, Any]) -> ChannelItem:
    """企微智能机器人长连接消息。核机器人、会话、发送者和消息号；加密链接和密钥只在本次取件用，不落库。"""
    body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
    if body.get("aibotid") != settings.wecom_supervisor_bot_id:
        raise PermissionError("机器人与本公司配置不符")
    sender = str((body.get("from") or {}).get("userid") or "").strip()
    if not sender or sender == settings.wecom_supervisor_bot_id:
        raise Ignored("缺发送者或机器人自己发的消息")
    single = body.get("chattype") == "single"
    conversation = sender if single else str(body.get("chatid") or "")
    if not body.get("msgid") or not conversation:
        raise Ignored("缺会话或消息号")
    if not _allowed_conversation(single, conversation, _names(settings.wecom_intake_chats)):
        raise Ignored("群未点名为收件会话")
    kind = body.get("msgtype")
    parts = body.get("mixed", {}).get("msg_item", []) if kind == "mixed" else [body]
    transient, texts, close = [], [], ""
    for part in parts:
        part_kind = part.get("msgtype")
        if part_kind in {"image", "file"} and (part.get(part_kind) or {}).get("url"):
            transient.append(dict(kind=part_kind, url=part[part_kind]["url"], aeskey=part[part_kind].get("aeskey")))
        elif part_kind == "text":
            texts.append(str((part.get("text") or {}).get("content") or ""))
    if kind == "voice" and (body.get("voice") or {}).get("content"):
        # 官方：语音只给转换后的文字，没有原声链接。如实注明，不当原件交读单。
        texts.append("【仅转写，未取得原声】" + str(body["voice"]["content"]))
        transient.append(dict(kind="transcript"))
        close = "企微语音只收转写文字，请改发原单图片或文件"
    if not transient:
        raise Ignored("没有原件（文字等仍走问答）")
    return ChannelItem(channel="wecom", org="aibot", app=settings.wecom_supervisor_bot_id, conversation=conversation,
                       sender=sender, external_id=str(body["msgid"]),
                       refs=[dict(kind=item["kind"]) for item in _within_limit(transient)],
                       note=" ".join(texts).strip()[:4000], transient=transient, close_reason=close,
                       evidence=dict(req_id=(frame.get("headers") or {}).get("req_id"), chat_type=body.get("chattype"),
                                     message_type=kind))


# ---------- 取件、补取 ----------

Fetcher = Callable[[dict[str, Any], int], Awaitable[tuple[str, bytes]]]


def guess_filename(raw: bytes, name: str, fallback: str) -> str:
    """平台给了文件名就用；图片按字节认格式（已装 Pillow），认不出就留无后缀名，交上限检查拒收。"""
    if name:
        return name
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            kind = (image.format or "").lower()
    except Exception:  # noqa: BLE001  # 认不出就不是常用图片
        kind = ""
    suffix = {"jpeg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp", "bmp": ".bmp", "tiff": ".tif"}.get(kind)
    return fallback + suffix if suffix else fallback


_in_flight: set[int] = set()


async def deliver(item: ChannelItem, fetch: Fetcher) -> store.SourceMessage | None:
    """留收件 → 取原件 → 挂附件交读单。同一条已收过、已办完或正在取的不再重复。"""
    message, _new = await store.admit_channel_message(
        channel=item.channel, org=item.org, app=item.app, conversation=item.conversation, sender=item.sender,
        external_id=item.external_id, refs=item.refs, note=item.note, evidence=item.evidence)
    return await finish(message, fetch, close_reason=item.close_reason)


async def finish(message: store.SourceMessage, fetch: Fetcher, *, close_reason: str = "") -> store.SourceMessage | None:
    if message.source.get("media_status") != "pending" or message.id in _in_flight:
        return message
    external = str(message.source_message_id)
    if close_reason:
        return await store.close_channel_media(message.id, external, "failed", close_reason)
    _in_flight.add(message.id)
    try:
        if resumed := await _resume_attached(message):
            return resumed
        try:
            files = [await fetch(ref, index) for index, ref in enumerate(message.source.get("refs") or [], 1)]
        except MediaGone as exc:
            return await store.close_channel_media(message.id, external, "expired", str(exc))
        except MediaRefused as exc:
            return await store.close_channel_media(message.id, external, "refused", str(exc))
        except Exception as exc:  # noqa: BLE001  # 平台一时取不到：留着待补取
            raise FetchFailed(_redact(str(exc)) or exc.__class__.__name__) from None
        try:
            # 账本一时写不进原样抛出：收件留着待补取，不当坏件关单。
            return await store.complete_channel_media(message.id, external, files)
        except ValueError as exc:  # 本机一时解析不了在共用解析入口已改抛“暂不可用”，到这里的是原件本身不合格
            return await store.close_channel_media(message.id, external, "refused", str(exc) or "原件损坏或格式不符")
    finally:
        _in_flight.discard(message.id)


class FetchFailed(Exception):
    """平台这次没给原件（网络、限流、撤权未明）：留着待补取，超过时限才如实关单。"""


class MediaGone(Exception):
    """原件已过期或已被撤回：不会再取到，如实关单请重发。"""


class MediaRefused(Exception):
    """原件超出单件上限或格式不收。"""


def _file_limit() -> int:
    return int(store._operations("MAX_FILE_BYTES"))


def _checked(raw: bytes | None) -> bytes:
    if not raw:
        raise MediaGone("原件为空或已失效，请重新发送")
    if len(raw) > _file_limit():
        raise MediaRefused("原件超过单件上限")
    return raw


async def _resume_attached(message: store.SourceMessage) -> store.SourceMessage | None:
    """三家共用（补取、平台重推、首次取件都先过这里）：中断可能发生在原件已挂齐、还没改就绪之间，
    先照账本里已挂的续办，不再去平台重下（平台那边可能已过期）。没挂齐或已挂的不合格就返回 None 照常取。"""
    saved = await store.attached_originals(message)
    if not saved or len(saved) != len(message.source.get("refs") or []):
        return None
    try:
        return await store.complete_channel_media(message.id, str(message.source_message_id), saved)
    except ValueError:
        return None


async def recover_one(message: store.SourceMessage, fetch: Fetcher | None) -> None:
    """断线重连、进程重启后按已留的资源键补取；补不到（企微链接已过期、飞书钉钉超过时限）就如实关单请重发。"""
    try:
        received = datetime.fromisoformat(str(message.source.get("received_at")))
    except ValueError:
        return
    age = (datetime.now(timezone.utc) - received).total_seconds()
    external = str(message.source_message_id)
    if age < _PENDING_GRACE_SECONDS or message.id in _in_flight:
        return
    if await _resume_attached(message):
        return
    if fetch is None:
        if age > WECOM_URL_TTL_SECONDS:
            await store.close_channel_media(message.id, external, "expired", "原件链接已过期，请重新发送")
        return
    try:
        await finish(message, fetch)
    except FetchFailed:
        # 过了时限还要先真取一次，取不到才关单：别把仍有效的原件未试就丢掉。账本写不进不算取不到，只留待下轮。
        if age <= _GIVE_UP_SECONDS:
            raise
        await store.close_channel_media(message.id, external, "failed", "多次未取到原件，请重新发送")


async def sweep(channel: str, fetcher_for: Callable[[store.SourceMessage], Fetcher | None]) -> None:
    """补取一轮。读不到待件列表只记日志、下轮再来，绝不让补取把连接带停（否则守护会再起一条同身份连接）。"""
    try:
        pending = await store.pending_channel_messages(channel)
    except Exception as exc:  # noqa: BLE001
        logger.warning("channel %s pending list unavailable: %s", channel, _redact(str(exc)))
        return
    for message in pending:
        await _guarded(recover_one(message, fetcher_for(message)), channel)


async def _sweep_forever(channel: str, fetcher_for: Callable[[store.SourceMessage], Fetcher | None]) -> None:
    while True:
        await asyncio.sleep(60)
        await sweep(channel, fetcher_for)


def _local_fault(exc: BaseException) -> bool:
    """本机文件权限这类系统错误也是 PermissionError（带错误号）：那是没留住，不是“不收”，要让平台重推。"""
    return isinstance(exc, OSError) and exc.errno is not None


def _not_taken() -> tuple[type[BaseException], ...]:
    """这些情况按协议正常应答、不让平台重推：不收的消息、身份不符、内容不合格。

    额度不够不在其中：额度用完和额度账一时读不到分不开，都按没留住处理（飞书、钉钉回系统异常让平台重推，
    邮箱留着下轮再试），额度恢复后还能收进来。"""
    return Ignored, PermissionError, ValueError


# ---------- 飞书 ----------

_feishu: dict[str, Any] = {}
_seen_events: OrderedDict[str, None] = OrderedDict()


def _first_delivery(key: str | None) -> bool:
    """同一事件号重推时先在内存挡一下，免得反复查账本；真正的防重仍靠收件幂等键。"""
    if not key:
        return True
    if key in _seen_events:
        return False
    _seen_events[key] = None
    while len(_seen_events) > 2000:
        _seen_events.popitem(last=False)
    return True


async def _feishu_fetch(ref: dict[str, Any], index: int, message_id: str) -> tuple[str, bytes]:
    client, request_type = _feishu["client"], _feishu["request"]
    request = (request_type.builder().message_id(message_id).file_key(ref["key"])
               .type("image" if ref["kind"] == "image" else "file").build())
    response = await asyncio.to_thread(client.im.v1.message_resource.get, request)
    if not response.success():
        # 错误码不逐个猜：留着待补取，超过时限由补取如实关单。
        raise RuntimeError(f"飞书取原件失败（{response.code}）")
    raw = _checked(response.file.read() if response.file else None)
    return guess_filename(raw, ref.get("name") or response.file_name or "", f"feishu-{index}"), raw


def _feishu_fetcher(message: store.SourceMessage) -> Fetcher:
    message_id = str(message.source.get("external_id"))
    return lambda ref, index: _feishu_fetch(ref, index, message_id)


async def _feishu_receive(payload: dict[str, Any]) -> None:
    item = parse_feishu(payload)
    message, _new = await store.admit_channel_message(
        channel=item.channel, org=item.org, app=item.app, conversation=item.conversation, sender=item.sender,
        external_id=item.external_id, refs=item.refs, note=item.note, evidence=item.evidence)
    report("feishu", "ready")
    # 先应答（本协程返回后官方客户端才回 200），原件另起任务取，慢下载不触发超时重推。
    _spawn(finish(message, _feishu_fetcher(message)), "feishu")


_background: set[asyncio.Task[Any]] = set()


def _spawn(job: Awaitable[Any], channel: str) -> "asyncio.Task[Any]":
    """本渠道唯一的后台任务入口：应答之后取原件、连接期间的补取循环（出错只记日志，留待补取）。"""
    task = asyncio.get_running_loop().create_task(_guarded(job, channel))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def _guarded(job: Awaitable[Any], channel: str) -> None:
    try:
        await job
    except Exception as exc:  # noqa: BLE001  # 留着待补取，补取循环会再试
        logger.warning("channel %s media fetch failed: %s", channel, _redact(str(exc)))


def build_feishu(main_loop: asyncio.AbstractEventLoop) -> Any:
    """按官方 lark-oapi 建长连接客户端；只能在专用线程里调用（官方客户端首次导入时绑定当前线程的事件循环）。"""
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    _feishu.update(client=lark.Client.builder().app_id(settings.feishu_app_id)
                   .app_secret(settings.feishu_app_secret).build(), request=GetMessageResourceRequest)

    def on_message(data: Any) -> None:
        payload = json.loads(lark.JSON.marshal(data))
        event_id = (payload.get("header") or {}).get("event_id")
        if not _first_delivery(event_id):
            return
        future = asyncio.run_coroutine_threadsafe(_feishu_receive(payload), main_loop)
        try:
            future.result(timeout=_FEISHU_ACK_SECONDS)
        except _not_taken() as exc:
            if _local_fault(exc):
                _seen_events.pop(event_id, None)
                raise
            logger.info("feishu message not taken: %s", exc)
        except Exception:
            # 没留住收件：让官方客户端回 500，飞书按协议重推，同一消息号不会重记。
            _seen_events.pop(event_id, None)
            raise

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()

    class _Client(lark.ws.Client):
        async def _connect(self) -> None:  # 官方 1.9.0 没有首次连上的回调，借连上这一步记状态
            await super()._connect()
            report("feishu", "ready")
            asyncio.run_coroutine_threadsafe(sweep("feishu", _feishu_fetcher), main_loop)

        async def _reconnect(self) -> None:
            # 官方 1.9.0 断线后重连被拒（如连接数超限）只结束后台接收，start() 还一直等着：线程不退，守护就不会重建，
            # 进程活着却不再收件。这里停掉它的事件循环让 start() 退出，交外层守护按退避重建。
            try:
                await super()._reconnect()
            except BaseException as exc:
                report("feishu", "error", f"重连被拒：{exc}")
                asyncio.get_running_loop().stop()
                raise

    client = _Client(settings.feishu_app_id, settings.feishu_app_secret, event_handler=handler,
                     log_level=lark.LogLevel.WARNING)
    client.on_reconnecting = lambda *args: report("feishu", "error", "断线重连中")
    return client


def _hand_back(main_loop: asyncio.AbstractEventLoop, done: "asyncio.Future[None]", error: BaseException | None) -> None:
    # 错误按参数传过去：except 块结束时 Python 会清掉 ``as`` 绑定的名字，延后执行的回调不能再引用它。
    def settle(error: BaseException | None = error) -> None:
        if not done.done():
            done.set_exception(error) if error else done.set_result(None)

    main_loop.call_soon_threadsafe(settle)


def _sdk_thread(main_loop: asyncio.AbstractEventLoop, done: "asyncio.Future[None]", run: Callable[[], Any]) -> None:
    """官方客户端各占一条专用线程和自己的事件循环：它们在建连时同步发请求、没设超时，卡住也只卡自己，
    不拖停主循环上的其他渠道和收件写入。"""
    try:
        run()
    except BaseException as exc:  # noqa: BLE001  # 交回主循环记状态并按退避重连
        _hand_back(main_loop, done, exc)
    else:
        _hand_back(main_loop, done, None)


async def _run_in_thread(channel: str, run: Callable[[], Any], fetcher_for: Callable[[store.SourceMessage], Fetcher],
                         ready: Callable[[], bool]) -> None:
    """连接只在线程退出时才算结束；补取在主循环按分钟跑，出错只记日志，不会让本函数提前返回而重起第二条连接。"""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()
    report(channel, "connecting")
    threading.Thread(target=_sdk_thread, args=(loop, done, run), name=f"{channel}-intake", daemon=True).start()
    while not done.done():
        await asyncio.wait([done], timeout=60)
        if not done.done() and ready():
            await sweep(channel, fetcher_for)
    await done


async def run_feishu() -> None:
    loop = asyncio.get_running_loop()
    await _run_in_thread("feishu", lambda: build_feishu(loop).start(), _feishu_fetcher,
                         lambda: bool(_feishu.get("client")))


# ---------- 钉钉 ----------

# 官方客户端把建连应答（含连接票据）和收到的消息原文打在 INFO/WARNING 日志里：给它单独一个只记错误的日志器。
_DINGTALK_SDK_LOG = logging.getLogger(__name__ + ".dingtalk_sdk")
_DINGTALK_SDK_LOG.setLevel(logging.ERROR)


_DINGTALK_API = "https://api.dingtalk.com"
_dingtalk_token: dict[str, Any] = {}


async def _dingtalk_post(client: Any, path: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    headers = {"x-acs-dingtalk-access-token": token} if token else {}
    response = await client.post(_DINGTALK_API + path, json=body, headers=headers)
    if response.status_code != 200:
        raise RuntimeError(f"钉钉接口返回 {response.status_code}")  # 不带地址和应答正文，免得进日志
    return response.json()


async def _dingtalk_download_url(client: Any, code: str) -> str:
    """按官方接口（与 dingtalk-stream 0.24.3 的 get_image_download_url 同一地址和参数）换下载地址。
    不用官方客户端那一版：它是不设超时的同步请求，卡住会一直占着共用线程。"""
    if not _dingtalk_token or _dingtalk_token["expires"] <= time.monotonic():
        got = await _dingtalk_post(client, "/v1.0/oauth2/accessToken", {
            "appKey": settings.dingtalk_client_id, "appSecret": settings.dingtalk_client_secret})
        _dingtalk_token.update(token=got["accessToken"], expires=time.monotonic() + int(got["expireIn"]) - 300)
    got = await _dingtalk_post(client, "/v1.0/robot/messageFiles/download",
                               {"robotCode": settings.dingtalk_client_id, "downloadCode": code}, _dingtalk_token["token"])
    return str(got.get("downloadUrl") or "")


async def _dingtalk_fetch(_handler: Any, ref: dict[str, Any], index: int) -> tuple[str, bytes]:
    import httpx

    limit = _file_limit()
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
            url = await _dingtalk_download_url(client, ref["code"])
            if not url:
                raise RuntimeError("钉钉未给下载地址（可能撤权或下载码过期）")
            if not url.startswith("https://"):
                raise MediaRefused("下载地址不安全")
            async with client.stream("GET", url) as response:
                if response.status_code in {403, 404, 410}:
                    raise MediaGone("原件已过期，请重新发送")
                if response.status_code != 200:
                    raise RuntimeError(f"钉钉下载返回 {response.status_code}")  # 不带签名地址
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise MediaRefused("原件超过单件上限")
                    chunks.append(chunk)
    except httpx.HTTPError as exc:  # 网络库异常的文字里带完整签名地址：只留类别
        raise RuntimeError(f"钉钉下载失败（{exc.__class__.__name__}）") from None
    raw = _checked(b"".join(chunks))
    return guess_filename(raw, ref.get("name") or "", f"dingtalk-{index}"), raw


async def _dingtalk_take(handler: Any, data: dict[str, Any], frame_id: str | None) -> None:
    """在主循环里留收件（收件写入、额度都在主循环），原件另起任务取。不收的正常返回，没留住的抛出。"""
    try:
        item = parse_dingtalk(data, frame_id)
        message, _new = await store.admit_channel_message(
            channel=item.channel, org=item.org, app=item.app, conversation=item.conversation,
            sender=item.sender, external_id=item.external_id, refs=item.refs, note=item.note,
            evidence=item.evidence)
    except _not_taken() as exc:
        if _local_fault(exc):
            raise
        logger.info("dingtalk message not taken: %s", exc)
        return
    _spawn(finish(message, lambda ref, index: _dingtalk_fetch(handler, ref, index),
                  close_reason=item.close_reason), "dingtalk")


def build_dingtalk(main_loop: asyncio.AbstractEventLoop | None = None) -> tuple[Any, Any]:
    """按官方 dingtalk-stream 建客户端和机器人消息处理器。客户端跑在专用线程时给 ``main_loop``，收件交回主循环做。"""
    import dingtalk_stream

    credential = dingtalk_stream.Credential(settings.dingtalk_client_id, settings.dingtalk_client_secret)

    class _Client(dingtalk_stream.DingTalkStreamClient):
        def open_connection(self):  # 官方客户端连不上只打日志，借这一步记状态
            result = super().open_connection()
            report("dingtalk", "ready" if result else "error", None if result else "取不到连接地址（核对凭据和授权）")
            return result

    class _Handler(dingtalk_stream.ChatbotHandler):
        async def process(self, callback):
            # 官方客户端在本方法返回后才回执：先留收件再返回；没留住回系统异常让钉钉重投，同一 msgId 不重记。
            job = _dingtalk_take(self, callback.data or {}, getattr(callback.headers, "message_id", None))
            try:
                if main_loop is None or main_loop is asyncio.get_running_loop():
                    await job
                else:
                    await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(job, main_loop))
            except Exception:  # noqa: BLE001
                logger.warning("dingtalk intake not persisted", exc_info=True)
                return dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION, "retry"
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"

    client = _Client(credential, logger=_DINGTALK_SDK_LOG)
    handler = _Handler()
    handler.logger = _DINGTALK_SDK_LOG
    client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, handler)
    return client, handler


async def run_dingtalk() -> None:
    client, handler = build_dingtalk(asyncio.get_running_loop())
    await _run_in_thread("dingtalk", lambda: asyncio.run(client.start()),
                         lambda _message: lambda ref, index: _dingtalk_fetch(handler, ref, index), lambda: True)


# ---------- 企微（与问答共用一条连接，见 wecom_supervisor_bot_service） ----------

async def wecom_fetch(client: Any, item: ChannelItem, index: int) -> tuple[str, bytes]:
    part = item.transient[index - 1]
    if not str(part.get("url") or "").startswith("https://"):
        raise MediaRefused("下载地址不安全")
    if not part.get("aeskey"):
        raise MediaGone("未取得解密密钥，请重新发送")
    try:
        result = await client.download_file(part["url"], part["aeskey"])
    except ValueError as exc:  # 解密失败即原件损坏
        raise MediaRefused("原件损坏，无法解密") from exc
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in {403, 404, 410}:
            raise MediaGone("原件链接已过期，请重新发送") from None
        # 超时、限流、服务端一时出错：不当过期关单，留着待补（五分钟内同一消息重推会再取）；文字不带下载地址。
        raise RuntimeError(f"企微下载失败（{status or exc.__class__.__name__}）") from None
    # 已锁的 wecom-aibot-sdk 1.0.6 返回字典；官方 wecom-aibot-python-sdk 返回 (字节, 文件名)。两种都认。
    raw, name = (result["buffer"], result.get("filename")) if isinstance(result, dict) else result
    raw = _checked(raw)
    return guess_filename(raw, str(name or ""), f"wecom-{index}"), raw


# 企微原件链接和密钥只放本进程内存、到期即丢（不落库）：链接有效的五分钟里，一时下载失败由补取再试。
_wecom_links: dict[str, tuple[float, Fetcher]] = {}


def _wecom_fetcher(message: store.SourceMessage) -> Fetcher | None:
    now = time.monotonic()
    for key in [key for key, (expires, _fetch) in _wecom_links.items() if expires <= now]:
        _wecom_links.pop(key, None)
    entry = _wecom_links.get(str(message.source.get("external_id")))
    return entry[1] if entry else None


async def wecom_receive(client: Any, frame: dict[str, Any]) -> str | None:
    """企微媒体消息进收件，回一句不带金额的回执；不收的返回 None（文字仍走原问答）。"""
    if channel_disabled_reason("wecom"):
        return None
    try:
        item = parse_wecom(frame)
    except (Ignored, PermissionError) as exc:
        logger.info("wecom message not taken: %s", exc)
        return None
    except Exception:  # noqa: BLE001
        logger.warning("wecom message not parsed", exc_info=True)
        return None

    async def fetch(_ref: dict[str, Any], index: int) -> tuple[str, bytes]:
        return await wecom_fetch(client, item, index)

    _wecom_links[item.external_id] = (time.monotonic() + WECOM_URL_TTL_SECONDS, fetch)

    try:
        message, _new = await store.admit_channel_message(
            channel=item.channel, org=item.org, app=item.app, conversation=item.conversation, sender=item.sender,
            external_id=item.external_id, refs=item.refs, note=item.note, evidence=item.evidence)
    except _not_taken() as exc:
        if _local_fault(exc):
            raise
        return f"未收件：{exc}" if isinstance(exc, ValueError) else None
    try:
        message = await finish(message, fetch, close_reason=item.close_reason)
    except FetchFailed:
        return "已收件，但原件暂时没取到；几分钟后仍未收妥请重新发送。"
    report("wecom", "ready")
    status = (message.source.get("media_status") if message else None) or "pending"
    if status == "ready":
        return f"已收件（收件号 {message.id}），等待读单。"
    if status == "pending":
        return "已收件，原件还在取，稍后在工作台查看。"
    return f"未收成原件：{message.source.get('reason') or '请重新发送'}"


# ---------- 原生收信（ERPNext Email Account 已收进的往来记录） ----------

_EMAIL_READER_ROLES = frozenset({"Super Email User", "System Manager"})


async def _check_mail_reader(erp: Any) -> None:
    """收件身份要看邮件往来记录，只能靠 ERPNext 自带角色 Super Email User（或系统管理员）。

    为什么不给它绑邮箱：ERPNext 对绑了邮箱的普通账号只放行这几个邮箱的往来记录，直投和长连接新建的
    聊天记录没有邮箱，会一并看不见，直投回读失败、分号卡住。没这个角色就不收信，只记异常，不碰直投。"""
    roles = await erp.read_method("frappe.core.doctype.user.user.get_current_user_roles")
    if not isinstance(roles, list) or not _EMAIL_READER_ROLES & set(roles):
        raise RuntimeError("收件身份缺 ERPNext 自带角色 Super Email User，未收信（不要改绑邮箱，会挡住直投）")


_MAIL_LAG = timedelta(hours=1)          # 往前多看一小时：先建后提交的信晚一点才看得见
_MAIL_RETRY = timedelta(minutes=5)      # 一时读不到原件、额度不够的信，隔几分钟再试
_MAIL_GIVE_UP = timedelta(hours=24)     # 连着一天都收不进来才放弃（额度按天重置，跨天还能进）


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


async def imap_round(limit: int = 50) -> int:
    """读获准邮箱里起收时间之后、还没纳入的原生收信，逐封纳入通用收件。

    只看配置点名的 ERPNext 邮箱账号；收哪些文件夹沿用该邮箱账号自带的 IMAP 文件夹表（ERPNext 只拉那里勾选的，
    往来记录上也不记文件夹）。起收时间之前的旧信一律不补读。

    为什么不按创建时间游标往前推：几个邮箱同时收信时，先建记录的信可能后提交，游标越过去就永远漏掉。
    这里每轮只查“还没收件号”的信，看过的最新创建时间往前留一小时余量；不收的信记进本机跳过名单（只留余量内的），
    一时收不进的（原件读不到、额度不够）过几分钟再试，连着一天不行才放弃。单封失败不挡后面的信。"""
    accounts = sorted(_names(settings.imap_intake_accounts))
    state_path = _data_dir() / IMAP_CURSOR_FILE
    state = _read_json(state_path)
    since = settings.imap_intake_since.strip()
    # 新加了邮箱就从起收时间重扫一遍（已收的、已跳过的照样排除），免得新邮箱起收后的信落在旧进度之前漏掉。
    high = str(state.get("high") or "") if state.get("accounts") == accounts else ""
    now = datetime.now(timezone.utc)
    # 待重试的信一直留在查询范围里，直到收进或满一天放弃（再多留一小时余量后清出名单）。
    failing = {name: entry for name, entry in (state.get("failing") or {}).items()
               if now - datetime.fromisoformat(entry["first"]) <= _MAIL_GIVE_UP + _MAIL_LAG}
    floor = since
    if high:
        floor = max(since, min([_stamp(datetime.fromisoformat(high) - _MAIL_LAG)]
                               + [str(entry["at"]) for entry in failing.values()]))
    skipped = {name: at for name, at in (state.get("skipped") or {}).items() if str(at) >= floor}
    erp = store._ledger()
    taken = 0
    try:
        await _check_mail_reader(erp)
        filters = [["communication_medium", "=", "Email"], ["sent_or_received", "=", "Received"],
                   ["email_account", "in", accounts], ["creation", ">=", floor], ["bizhub_source_key", "is", "not set"]]
        if skipped:
            filters.append(["name", "not in", sorted(skipped)])
        rows = await erp.read_method("frappe.client.get_list", doctype="Communication", fields=[
            "name", "creation", "message_id", "uid", "email_account", "sender", "subject", "content",
            "communication_date"], filters=filters, order_by="creation asc, name asc", limit_page_length=limit)
        if not isinstance(rows, list):
            raise store.MessageStoreUnavailable("收信列表未读全")
        for row in rows:
            name, created = str(row["name"]), str(row["creation"])
            high = max(high, created)
            entry = failing.get(name) or {}
            if entry and now - datetime.fromisoformat(entry["last"]) < _MAIL_RETRY:
                continue
            try:
                if await _adopt_one(erp, row):
                    taken += 1
                else:
                    skipped[name] = created  # 已收过、同件重抓或账号对不上
                failing.pop(name, None)
            except _not_taken() as exc:
                if _local_fault(exc):
                    raise
                logger.warning("imap mail %s not taken: %s", name, exc)
                skipped[name] = created
                failing.pop(name, None)
            except Exception as exc:  # noqa: BLE001  # 一时收不进：记下，过几分钟再试
                first = entry.get("first") or now.isoformat()
                if now - datetime.fromisoformat(first) > _MAIL_GIVE_UP:
                    logger.warning("imap mail %s given up after a day: %s", name, _redact(str(exc)))
                    skipped[name] = created
                    failing.pop(name, None)
                else:
                    logger.info("imap mail %s retry later: %s", name, _redact(str(exc)))
                    failing[name] = {"first": first, "last": now.isoformat(), "at": created}
            _write_json(state_path, {"high": high, "skipped": skipped, "failing": failing, "accounts": accounts})
    finally:
        await erp.close()
    report("imap", "ready")
    return taken


async def _adopt_one(erp: Any, row: dict[str, Any]) -> bool:
    files = await erp.read_method("frappe.client.get_list", doctype="File", fields=[
        "name", "file_name", "file_url", "file_size", "is_private"], filters=[
        ["attached_to_doctype", "=", "Communication"], ["attached_to_name", "=", row["name"]]],
        order_by="creation asc", limit_page_length=_MAX_REFS + 1)
    if not isinstance(files, list):
        raise store.MessageStoreUnavailable("收信附件未读全")
    if not files:
        raise Ignored("没有附件")
    limit = _file_limit()
    # 一封信要么整封收，要么整封不收：只交一部分附件，下游会以为整批收妥。
    if (len(files) > _MAX_REFS or any(item.get("is_private") != 1 or not 0 < int(item.get("file_size") or 0) <= limit
                                      or not str(item.get("file_url") or "").startswith("/private/files/")
                                      for item in files)):
        raise ValueError("附件超过十个、超过单件上限或不是私有附件，整封不收")
    originals = []
    for item in files:
        raw = await erp.read_private_file(item["file_url"])
        if not raw:  # 文件一时读不到（如 404）：不当坏信跳过，留着过几分钟再试，满一天才放弃
            raise RuntimeError("附件原件暂时读不到")
        originals.append((item["name"], str(item.get("file_name") or "")[:140], raw))
    return await store.adopt_native_mail(row, account=str(row["email_account"]), files=originals) is not None


async def run_imap(interval_seconds: int = 60) -> None:
    report("imap", "connecting")
    while True:
        await imap_round()
        await asyncio.sleep(interval_seconds)


async def run_wecom() -> None:
    from .wecom_supervisor_bot_service import run_wecom_supervisor_bot

    report("wecom", "connecting")
    # 企微原件链接不落库：进程中断留下的待取件，过期后如实关单请重发。连接退出时补取一并停，重连不会多出一套。
    sweeper = _spawn(_sweep_forever("wecom", _wecom_fetcher), "wecom")
    try:
        await run_wecom_supervisor_bot(intake=True)
    finally:
        sweeper.cancel()


_RUNNERS: dict[str, Callable[[], Awaitable[None]]] = {
    "imap": run_imap, "wecom": run_wecom, "feishu": run_feishu, "dingtalk": run_dingtalk,
}


async def _supervise(channel: str) -> None:
    """一个渠道一条守护：出错只记它自己的状态，按退避重连，不碰别的渠道和直投。"""
    delay = _RETRY_SECONDS
    while True:
        started = time.monotonic()
        try:
            await _RUNNERS[channel]()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            from .wecom_supervisor_bot_service import WeComTakenOver

            if isinstance(exc, WeComTakenOver):  # 别处接管了同一机器人：让出，不再重建
                report(channel, "error", str(exc))
                return
            logger.warning("channel %s stopped: %s", channel, _redact(str(exc)))
            report(channel, "error", str(exc) or exc.__class__.__name__)
        delay = _RETRY_SECONDS if time.monotonic() - started > 600 else min(delay * 2, 600)
        await asyncio.sleep(delay)


class _SwitchReload(Exception):
    pass


def _dedicated_channel_intake_process() -> bool:
    import sys

    return any(a == "--role=channel_intake" or (i > 0 and sys.argv[i - 1] == "--role" and a == "channel_intake")
               for i, a in enumerate(sys.argv))


async def _watch_switch_changes(initial_non_wecom: frozenset[str], *, wake_on_any: bool = False) -> None:
    while True:
        await asyncio.sleep(3)
        current_all = frozenset(enabled_channels())
        if (current_all - {"wecom"}) != initial_non_wecom:
            if _dedicated_channel_intake_process():
                raise SystemExit(0)
            raise _SwitchReload
        if wake_on_any and current_all:
            return


async def channel_intake_loop() -> None:
    """worker 工种 channel_intake：按配置与热开关起已就绪渠道；零启用渠道时静默休眠待命，飞书/钉钉/邮箱开关变动时干净退出交进程主管重启回收后台线程。"""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    while True:
        channels = enabled_channels()
        non_wecom = frozenset(channels) - {"wecom"}
        if not channels:
            await _watch_switch_changes(non_wecom, wake_on_any=True)
            continue
        group = asyncio.gather(*(_supervise(channel) for channel in channels), _watch_switch_changes(non_wecom))
        try:
            await group
        except _SwitchReload:
            group.cancel()
            await asyncio.gather(group, return_exceptions=True)
            continue
        logger.warning("channel intake idle: all channels yielded (%s)", ", ".join(channels))
        await asyncio.Event().wait()
