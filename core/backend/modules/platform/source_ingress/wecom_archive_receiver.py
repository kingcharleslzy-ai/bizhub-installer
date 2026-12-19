"""企业微信存档收件：每轮直接调存档接口拉、解密、下原图，群消息收进 ERPNext 往来记录（消息块读单线，取代影子库）。

- 不再有影子库：每轮从“上次处理到的号”往前回看一个窗口重新拉（回看条数、媒体下限照旧），原始密文不留；
- “上次处理到的号”“媒体下限”和没下成的原图、没解开的消息各试过几次，只放一个小游标文件（状态目录里，原子写入）；
- 原图照旧落在原图目录（路径写法和原来 tencent-live 一样），ERPNext 附件只记原件地址（这个目录 ERPNext 本来就挂着读）；
- 群消息照原来的计划规则（群映射、初始状态、跳过、去重、媒体没就绪先不收）经消息口收；
- 单聊里发给机器人那几个收件人的文字（私聊问答）另建一条往来记录给机器人读，不是群消息、不走消息口的消息号。
撤回的规则在收件入口（``scripts/apply_wecom_shadow_to_live.py``）里，规则不变。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import math
import mimetypes
import os
import re
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from backend.timeutils import utc_now

from . import message_store
from .message_store import MessageStoreUnavailable, SourceMessage, UNKNOWN_SENDER_NAME

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
CURSOR_SCHEMA_VERSION = "wecom_archive_cursor.v1"
INGEST_STATUS_SCHEMA_VERSION = "wecom_archive_ingest_status.v1"
ARCHIVE_SOURCE_PREFIX = "wecom:seq:"
# 私聊问答的来源键，第二条线的机器人按它解析（序号、发件人企业微信号）。
QA_SOURCE_KEY_PREFIX = "wechat_in:inbound_user:info:wecom_archive_qa:"
# 可恢复跳过（媒体未就绪、重试仍在有界预算内）的消息不许被游标越过：每轮把最早一条记成下限，下一轮从下限前起拉（#890/#891）。
# 缺群映射（单聊、映射文件没配的群）不在采集范围，只单列计数（#1015）。
PENDING_DELIVERY_DECISIONS = {"needs_media_download"}
PENDING_DELIVERY_MAX_AGE_DAYS = 7
MAX_APPLIED_REVOKE_SEQS = 2000
_ACK_TEXTS = {"收到", "收到。", "收到！", "收到!", "好的", "好"}
_CONTENT_TYPES = {"text", "image", "file"}


# ---------------------------------------------------------------- 存档接口（企业微信会话存档 C SDK）


@dataclass(frozen=True)
class ArchiveRuntimeConfig:
    corp_id: str
    secret: str
    private_key_path: Path
    sdk_lib_path: Path
    media_root: Path


class WeComFinanceSdk:
    def __init__(self, lib_path: Path, corp_id: str, secret: str):
        self._lib = ctypes.CDLL(str(lib_path))
        self._bind()
        self._sdk = self._lib.NewSdk()
        if not self._sdk:
            raise RuntimeError("NewSdk returned null")
        ret = self._lib.Init(self._sdk, _c(corp_id), _c(secret))
        if ret != 0:
            self.close()
            raise RuntimeError(f"Init failed ret={ret}")

    def close(self) -> None:
        sdk = getattr(self, "_sdk", None)
        if sdk:
            self._lib.DestroySdk(sdk)
            self._sdk = None

    def get_chat_data(self, seq: int, limit: int, timeout: int) -> dict[str, Any]:
        sl = self._lib.NewSlice()
        try:
            ret = self._lib.GetChatData(self._sdk, seq, limit, b"", b"", timeout, sl)
            raw = self._read_slice(sl)
        finally:
            self._lib.FreeSlice(sl)
        if ret != 0:
            raise RuntimeError(f"GetChatData failed ret={ret}")
        return json.loads(raw or "{}")

    def decrypt_data(self, encrypt_key: bytes, encrypt_msg: str) -> dict[str, Any]:
        sl = self._lib.NewSlice()
        try:
            ret = self._lib.DecryptData(encrypt_key, _c(encrypt_msg), sl)
            raw = self._read_slice(sl)
        finally:
            self._lib.FreeSlice(sl)
        if ret != 0:
            raise RuntimeError(f"DecryptData failed ret={ret}")
        return json.loads(raw)

    def download_media(self, sdkfileid: str, target_tmp_path: Path, timeout: int) -> dict[str, Any]:
        target_tmp_path.parent.mkdir(parents=True, exist_ok=True)
        index = b""
        calls = 0
        total = 0
        with target_tmp_path.open("wb") as handle:
            while True:
                media = self._lib.NewMediaData()
                try:
                    ret = self._lib.GetMediaData(self._sdk, index, _c(sdkfileid), b"", b"", timeout, media)
                    calls += 1
                    if ret != 0:
                        raise RuntimeError(f"GetMediaData failed ret={ret}")
                    data_ptr = self._lib.GetData(media)
                    data_len = self._lib.GetDataLen(media)
                    if data_ptr and data_len > 0:
                        chunk = ctypes.string_at(data_ptr, data_len)
                        handle.write(chunk)
                        total += len(chunk)
                    finished = bool(self._lib.IsMediaDataFinish(media))
                    out_ptr = self._lib.GetOutIndexBuf(media)
                    out_len = self._lib.GetIndexLen(media)
                    index = ctypes.string_at(out_ptr, out_len) if out_ptr and out_len > 0 else b""
                finally:
                    self._lib.FreeMediaData(media)
                if finished:
                    break
                if calls > 500:
                    raise RuntimeError("GetMediaData exceeded 500 chunks")
        return {"calls": calls, "bytes": total}

    def _read_slice(self, slice_ptr: int) -> str:
        ptr = self._lib.GetContentFromSlice(slice_ptr)
        length = self._lib.GetSliceLen(slice_ptr)
        if not ptr or length <= 0:
            return ""
        return ctypes.string_at(ptr, length).decode("utf-8", errors="replace")

    def _bind(self) -> None:
        lib = self._lib
        lib.NewSdk.restype = ctypes.c_void_p
        lib.Init.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        lib.Init.restype = ctypes.c_int
        lib.GetChatData.argtypes = [ctypes.c_void_p, ctypes.c_ulonglong, ctypes.c_uint, ctypes.c_char_p,
                                    ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.GetChatData.restype = ctypes.c_int
        lib.DecryptData.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p]
        lib.DecryptData.restype = ctypes.c_int
        lib.DestroySdk.argtypes = [ctypes.c_void_p]
        lib.DestroySdk.restype = None
        lib.NewSlice.restype = ctypes.c_void_p
        lib.FreeSlice.argtypes = [ctypes.c_void_p]
        lib.FreeSlice.restype = None
        lib.GetContentFromSlice.argtypes = [ctypes.c_void_p]
        lib.GetContentFromSlice.restype = ctypes.c_void_p
        lib.GetSliceLen.argtypes = [ctypes.c_void_p]
        lib.GetSliceLen.restype = ctypes.c_int
        lib.NewMediaData.restype = ctypes.c_void_p
        lib.FreeMediaData.argtypes = [ctypes.c_void_p]
        lib.FreeMediaData.restype = None
        lib.GetMediaData.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                                     ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.GetMediaData.restype = ctypes.c_int
        lib.GetOutIndexBuf.argtypes = [ctypes.c_void_p]
        lib.GetOutIndexBuf.restype = ctypes.c_void_p
        lib.GetData.argtypes = [ctypes.c_void_p]
        lib.GetData.restype = ctypes.c_void_p
        lib.GetIndexLen.argtypes = [ctypes.c_void_p]
        lib.GetIndexLen.restype = ctypes.c_int
        lib.GetDataLen.argtypes = [ctypes.c_void_p]
        lib.GetDataLen.restype = ctypes.c_int
        lib.IsMediaDataFinish.argtypes = [ctypes.c_void_p]
        lib.IsMediaDataFinish.restype = ctypes.c_int


def _c(value: str) -> bytes:
    return value.encode("utf-8")


def _first_non_empty(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def resolve_media_root(media_root: str | None = None) -> Path:
    """原图目录：给了就用，否则依次看环境变量、站点前端目录下的存档原图目录、配置项（收件和补历史同一个找法）。"""
    from backend.config import settings
    from backend.kernel.runtime.public import site_config_value

    frontend_root = str(site_config_value("frontend_root") or "")
    media_default = Path(frontend_root, "wecom-archive-shadow", "media") if frontend_root else None
    return Path(_first_non_empty(
        media_root, os.environ.get("WECOM_ARCHIVE_MEDIA_ROOT"), media_default, settings.wecom_archive_media_root))


def resolve_runtime_config(*, config_json: str | None = None, corp_id: str | None = None, secret: str | None = None,
                           private_key: str | None = None, sdk_lib: str | None = None,
                           media_root: str | None = None) -> ArchiveRuntimeConfig:
    from backend.config import settings
    from backend.kernel.runtime.public import site_config_value

    frontend_root = str(site_config_value("frontend_root") or "")
    secret_root = Path(frontend_root, "secrets", "wecom-archive") if frontend_root else None
    config = json.loads(Path(config_json).read_text(encoding="utf-8")) if config_json else {}
    resolved_corp = _first_non_empty(corp_id, os.environ.get("WECOM_ARCHIVE_CORP_ID"), config.get("corp_id"),
                                     settings.wecom_archive_corp_id)
    resolved_secret = _first_non_empty(secret, os.environ.get("WECOM_ARCHIVE_SECRET"), config.get("archive_secret"),
                                       settings.wecom_archive_secret)
    missing = [name for name, value in (("corp_id", resolved_corp), ("secret", resolved_secret)) if not value]
    if missing:
        raise RuntimeError(f"missing config: {', '.join(missing)}")
    return ArchiveRuntimeConfig(
        corp_id=resolved_corp,
        secret=resolved_secret,
        private_key_path=Path(_first_non_empty(
            private_key, os.environ.get("WECOM_ARCHIVE_PRIVATE_KEY_PATH"), config.get("private_key_path"),
            settings.wecom_archive_private_key_path, secret_root and secret_root / "wecom_archive_private.pem")),
        sdk_lib_path=Path(_first_non_empty(
            sdk_lib, os.environ.get("WECOM_ARCHIVE_SDK_LIB_PATH"), settings.wecom_archive_sdk_lib_path,
            secret_root and secret_root / "sdk" / "C_sdk" / "libWeWorkFinanceSdk_C.so")),
        media_root=resolve_media_root(media_root),
    )


def load_private_key(private_key_path: Path):
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(private_key_path.read_bytes(), password=None)


def decrypt_random_key(private_key: Any, encrypted_random_key: str) -> bytes:
    from cryptography.hazmat.primitives.asymmetric import padding

    return private_key.decrypt(base64.b64decode(encrypted_random_key), padding.PKCS1v15())


def _int_or_none(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def archive_row(envelope: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
    """一条解开的存档消息，栏和原来影子库消息表一样（只在内存里）。"""

    msg_type = str(msg.get("msgtype") or "").strip() or "unknown"
    content = sdkfileid = declared_md5 = declared_bytes = None
    if msg_type == "text":
        content = (msg.get("text") if isinstance(msg.get("text"), dict) else {}).get("content")
    elif msg_type in {"image", "file"}:
        payload = msg.get(msg_type) if isinstance(msg.get(msg_type), dict) else {}
        if msg_type == "file":
            content = str(payload.get("filename") or "")
        sdkfileid = payload.get("sdkfileid")
        declared_md5 = payload.get("md5sum") or payload.get("md5")
        declared_bytes = _int_or_none(payload.get("filesize") or payload.get("size"))
    return {
        "seq": int(envelope.get("seq") or 0), "msg_id": str(msg.get("msgid") or envelope.get("msgid") or ""),
        "action": msg.get("action"), "msg_time_ms": msg.get("msgtime"), "room_id": str(msg.get("roomid") or ""),
        "sender_id": str(msg.get("from") or ""), "to_list": [str(item) for item in msg.get("tolist") or [] if item],
        "msg_type": msg_type, "content": content, "sdkfileid": sdkfileid, "declared_media_md5": declared_md5,
        "declared_media_bytes": declared_bytes, "msg": msg,
    }


def pull_window(sdk: WeComFinanceSdk, private_key: Any, *, start_seq: int, last_seq: int, limit: int,
                new_batches: int, timeout: int) -> dict[str, Any]:
    """从 start_seq 之后拉到上次处理到的号，再往后最多拉 new_batches 批新消息；逐条解开（解不开的记下，不留密文）。"""

    rows: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    max_seq = start_seq
    current = start_seq
    batches = math.ceil(max(last_seq - start_seq, 0) / limit) + new_batches
    fetched = 0
    for _ in range(max(batches, 1)):
        payload = sdk.get_chat_data(current, limit, timeout)
        errcode = int(payload.get("errcode") or 0)
        if errcode != 0:
            raise RuntimeError(f"getchatdata errcode={errcode} errmsg={payload.get('errmsg')}")
        batch = payload.get("chatdata") or []
        if not batch:
            break
        fetched += len(batch)
        for envelope in batch:
            seq = int(envelope.get("seq") or 0)
            max_seq = max(max_seq, seq)
            current = max(current, seq)
            try:
                msg = sdk.decrypt_data(decrypt_random_key(private_key, envelope["encrypt_random_key"]),
                                       envelope["encrypt_chat_msg"])
            except Exception as exc:
                failed.append({"seq": seq, "msg_id": envelope.get("msgid"), "error": str(exc)[:300]})
                continue
            rows.append(archive_row(envelope, msg))
        if len(batch) < limit:
            break
    return {"rows": rows, "decrypt_failed": failed, "max_seq": max_seq, "fetched_count": fetched}


def find_envelope_backward(sdk: WeComFinanceSdk, private_key: Any, *, msg_id: str, before_seq: int, limit: int,
                           batches: int, timeout: int) -> dict[str, Any] | None:
    """撤回的原消息不在这一轮窗口里：往前分批找它（信封上的消息号是明文，找到才解开）。"""

    for step in range(1, batches + 1):
        start = max(before_seq - limit * step, 0)
        payload = sdk.get_chat_data(start, limit, timeout)
        if int(payload.get("errcode") or 0) != 0:
            raise RuntimeError(f"getchatdata errcode={payload.get('errcode')} errmsg={payload.get('errmsg')}")
        for envelope in payload.get("chatdata") or []:
            if str(envelope.get("msgid") or "") == msg_id:
                msg = sdk.decrypt_data(decrypt_random_key(private_key, envelope["encrypt_random_key"]),
                                       envelope["encrypt_chat_msg"])
                return archive_row(envelope, msg)
        if start == 0:
            break
    return None


# ---------------------------------------------------------------- 原图


@dataclass(frozen=True)
class MediaMetadata:
    bytes_size: int
    md5: str
    sha256: str
    ext: str
    mime_type: str


def detect_media_metadata(path: str | Path, *, filename: str | None = None) -> MediaMetadata:
    file_path = Path(path)
    filename = filename or file_path.name
    data = file_path.read_bytes()
    ext, mime_type = ".bin", "application/octet-stream"
    if data.startswith(b"\xff\xd8\xff"):
        ext, mime_type = ".jpg", "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        ext, mime_type = ".png", "image/png"
    elif data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        ext, mime_type = ".gif", "image/gif"
    elif data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        ext, mime_type = ".webp", "image/webp"
    elif data.startswith(b"%PDF-"):
        ext, mime_type = ".pdf", "application/pdf"
    elif data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        ext = Path(filename or "source.xls").suffix.lower()
        if ext not in {".xls", ".doc", ".ppt"}:
            ext = ".xls"
        mime_type = {".xls": "application/vnd.ms-excel", ".doc": "application/msword",
                     ".ppt": "application/vnd.ms-powerpoint"}[ext]
    elif data.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(file_path) as archive:
            members = set(archive.namelist())
        if "xl/workbook.xml" in members:
            ext, mime_type = ".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif "word/document.xml" in members:
            ext, mime_type = ".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif "ppt/presentation.xml" in members:
            ext, mime_type = ".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if ext == ".bin" and filename:
        declared_extension = Path(filename).suffix.casefold()
        if declared_extension in {".txt", ".csv", ".html", ".htm", ".xml", ".json", ".rtf"}:
            ext = declared_extension
            mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return MediaMetadata(bytes_size=len(data), md5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
                         sha256=hashlib.sha256(data).hexdigest(), ext=ext, mime_type=mime_type)


def media_integrity_status(*, declared_md5: Any, declared_bytes: Any, actual: MediaMetadata) -> tuple[str, str]:
    declared = str(declared_md5 or "").strip().lower()
    checks, mismatches = [], []
    if declared_bytes is not None:
        checks.append("filesize")
        if int(declared_bytes) != actual.bytes_size:
            mismatches.append(f"filesize declared={declared_bytes} actual={actual.bytes_size}")
    if declared:
        checks.append("md5sum")
        if declared != actual.md5.lower():
            mismatches.append(f"md5sum declared={declared} actual={actual.md5.lower()}")
    if mismatches:
        return "mismatch", "; ".join(mismatches)
    if checks:
        return "verified", ",".join(checks)
    return "unverified_no_declaration", "wecom message did not declare filesize/md5sum"


def media_date_dir(media_root: Path, row: dict[str, Any]) -> Path:
    try:
        when = datetime.fromtimestamp(int(row.get("msg_time_ms")) / 1000, tz=UTC)
    except (TypeError, ValueError):
        when = datetime.now(UTC)
    return media_root / when.strftime("%Y-%m-%d")


def media_stem(row: dict[str, Any]) -> str:
    digest = base64.urlsafe_b64encode(str(row.get("msg_id") or "").encode("utf-8")).decode("ascii").rstrip("=")[:16]
    return f"seq{int(row.get('seq') or 0):012d}_{digest or 'msg'}"


def existing_media(media_root: Path, row: dict[str, Any]) -> Path | None:
    """这条消息的原图已经落盘就直接用（文件名带内容摘要，下成了才改名成正式名）。"""

    found = sorted(path for path in media_date_dir(media_root, row).glob(f"{media_stem(row)}_*")
                   if path.is_file() and path.suffix != ".download")
    return found[0] if found else None


def download_media(sdk: WeComFinanceSdk, row: dict[str, Any], *, media_root: Path, timeout: int) -> Path:
    target_dir = media_date_dir(media_root, row)
    stem = media_stem(row)
    tmp_path = target_dir / f"{stem}.download"
    if tmp_path.exists():
        tmp_path.unlink()
    sdk.download_media(str(row.get("sdkfileid") or ""), tmp_path, timeout)
    metadata = detect_media_metadata(tmp_path, filename=(row["msg"].get("file") or {}).get("filename"))
    final_path = target_dir / f"{stem}_{metadata.sha256[:12]}{metadata.ext}"
    if final_path.exists():
        tmp_path.unlink()
    else:
        tmp_path.replace(final_path)
    final_path.chmod(0o600)
    return final_path


def legacy_media_url_prefix() -> str:
    """ERPNext 挂载原图目录的地址，和整库搬迁写的老图同一种地址。账本编排（deploy/erpnext/compose.yml）把站点前端目录下的
    wecom-archive-shadow/media 挂到 legacy/media/<前端目录名>/wecom-archive-shadow/media，所以按企业配置的前端目录推出来，
    通用代码里不写死企业目录名（第五期 5.1）；已有原图的地址照旧不变。"""
    from backend.kernel.runtime.public import site_config_value

    frontend_root = str(site_config_value("frontend_root") or "").rstrip("/")
    folder = f"{Path(frontend_root).name}/" if frontend_root else ""
    return f"/private/files/legacy/media/{folder}wecom-archive-shadow/media/"


def media_file_url(media_root: Path, path: str | Path) -> str | None:
    try:
        relative = Path(path).resolve().relative_to(media_root.resolve())
    except ValueError:
        return None
    return legacy_media_url_prefix() + relative.as_posix()


# ---------------------------------------------------------------- 群映射和计划规则（规则照旧）


def _mapping_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("group_name", "sender_name", "display_name", "name", "wechat_name"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
    return ""


def _ignored_room_reason(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("reason", "note", "evidence", "name"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
    return ""


def _ignored_rooms_from(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(key): _ignored_room_reason(raw) for key, raw in value.items() if str(key).strip()}
    if isinstance(value, list):
        return {str(item): "" for item in value if str(item).strip()}
    return {}


def load_mapping(path: str | Path | None) -> dict[str, dict[str, str]]:
    if not path:
        return {"rooms": {}, "senders": {}, "ignored_rooms": {}}
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rooms_raw: dict[str, Any] = {}
    senders_raw: dict[str, Any] = {}
    ignored_rooms: dict[str, str] = {}
    for key in ("rooms", "room_id_to_name", "room_names", "groups"):
        if isinstance(payload.get(key), dict):
            rooms_raw.update(payload[key])
    for key in ("senders", "sender_id_to_name", "sender_names", "members"):
        if isinstance(payload.get(key), dict):
            senders_raw.update(payload[key])
    for key in ("ignored_rooms", "ignore_rooms", "ignored_room_ids"):
        ignored_rooms.update(_ignored_rooms_from(payload.get(key)))
    return {
        "rooms": {str(key): name for key, value in rooms_raw.items() if (name := _mapping_value(value))},
        "senders": {str(key): name for key, value in senders_raw.items() if (name := _mapping_value(value))},
        "ignored_rooms": ignored_rooms,
    }


def source_message_id(seq: int) -> str:
    return f"{ARCHIVE_SOURCE_PREFIX}{int(seq):012d}"


def wecom_time_to_beijing(msg_time_ms: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(msg_time_ms) / 1000, tz=timezone.utc).astimezone(BEIJING_TZ)
    except (TypeError, ValueError, OSError):
        return None


def format_wechat_timestamp(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds") if dt else None


def route_for_group(group_name: str, msg_type: str, content: str | None = None) -> tuple[str | None, str, dict[str, Any] | None]:
    text = "".join(str(content or "").strip().split())
    from backend.config import settings
    if settings.runtime_profile_id == "generic":
        from backend.modules.platform.agent_runtime.public import binding_for_group

        binding = binding_for_group(group_name)
        if binding is None:
            return None, "pending", None
        spec = binding.runtime_spec
        return spec.queue_parsed_type, spec.pending_parse_status, None
    if "采购" in group_name or "销售" in group_name or "发货" in group_name or "下单" in group_name:
        return "trade_ledger_agent_queue", "agent_pending", None
    if "加工" in group_name:
        return "processing_chain_agent_queue", "agent_pending", None
    if "生长" in group_name:
        return "growth_image_agent_queue", "agent_pending", None
    if msg_type == "text" and text in _ACK_TEXTS:
        return None, "skipped", {"reason": "acknowledgement_text", "content": text}
    return None, "pending", None


def _image_identity_tokens(image_paths: list[str], *, media_sha256: str | None = None) -> tuple[set[str], set[str]]:
    """原图文件名末尾是校验过的内容摘要前 12 位；老链路的根目录可能不同，所以按文件名和摘要比，不按路径比。"""

    basenames: set[str] = set()
    hash_tokens: set[str] = set()
    normalized = str(media_sha256 or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", normalized):
        hash_tokens.add(normalized)
    for raw_path in image_paths:
        basename = re.split(r"[\\\\/]", str(raw_path or ""))[-1].strip().lower()
        if not basename:
            continue
        basenames.add(basename)
        suffix = basename.rsplit(".", 1)[0].rsplit("_", 1)[-1]
        if re.fullmatch(r"[0-9a-f]{12,64}", suffix):
            hash_tokens.add(suffix)
    return basenames, hash_tokens


def same_image_identity(*, candidate_paths: list[str], candidate_media_sha256: str | None,
                        existing_paths: list[str]) -> bool:
    candidate_names, candidate_hashes = _image_identity_tokens(candidate_paths, media_sha256=candidate_media_sha256)
    existing_names, existing_hashes = _image_identity_tokens([str(item) for item in existing_paths])
    if candidate_names & existing_names:
        return True
    return any(candidate.startswith(existing) or existing.startswith(candidate)
               for candidate in candidate_hashes for existing in existing_hashes)


def recall_events(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    events = []
    for row in rows:
        if row["msg_type"] != "revoke" or str(row.get("action") or "").lower() != "recall":
            continue
        revoke = row["msg"].get("revoke") if isinstance(row["msg"].get("revoke"), dict) else {}
        original = str(revoke.get("pre_msgid") or "").strip()
        if original:
            events.append({
                "revoke_seq": int(row["seq"]), "revoke_wecom_msg_id": row["msg_id"],
                "recalled_at": format_wechat_timestamp(wecom_time_to_beijing(row["msg_time_ms"])),
                "original_wecom_msg_id": original, "reason": "wecom_message_recalled",
            })
    return events


def _old_chain_match(candidates: list[SourceMessage], *, sender: str | None, msg_type: str, content: str | None,
                     image_paths: list[str], media_sha256: str | None, wechat_dt: datetime | None,
                     tolerance: int) -> SourceMessage | None:
    """老链路兼容匹配只认非存档来源（#889）；多个候选分不清对应哪一条，按不匹配处理。"""

    if wechat_dt is None:
        return None
    local = wechat_dt.replace(tzinfo=None)
    matches = []
    for row in candidates:
        if (row.msg_type != msg_type or row.wechat_timestamp is None
                or str(row.source_message_id or "").startswith(ARCHIVE_SOURCE_PREFIX)
                or row.wechat_timestamp.date() != local.date()
                or abs((row.wechat_timestamp - local).total_seconds()) > tolerance):
            continue
        if sender and row.sender != sender:
            continue
        if msg_type == "text" and (row.content or "") != (content or ""):
            continue
        if msg_type == "image" and (not row.image_paths or not same_image_identity(
                candidate_paths=image_paths, candidate_media_sha256=media_sha256, existing_paths=row.image_paths)):
            continue
        matches.append(row)
    return matches[0] if len(matches) == 1 else None


@dataclass
class MediaPolicy:
    """原图怎么拿：dry_run 不下；没下成的按条计次，超过次数就是永久失败；每轮重试条数有上限。"""

    media_root: Path
    fetch: Callable[[dict[str, Any]], Path] | None
    attempts: dict[str, dict[str, Any]]
    retry_limit: int
    max_attempts: int
    downloaded: int = 0
    retried: int = 0
    failed: int = 0

    def ready(self, row: dict[str, Any], errors: list[dict[str, Any]]) -> tuple[Path | None, str]:
        found = existing_media(self.media_root, row)
        if found is not None:
            self.attempts.pop(str(row["seq"]), None)
            return found, "downloaded"
        if not row.get("sdkfileid"):
            return None, "not_applicable"
        entry = self.attempts.get(str(row["seq"])) or {}
        count = int(entry.get("count") or 0)
        if count >= self.max_attempts:
            return None, "permanent_failed"
        if self.fetch is None:
            return None, "pending"
        if count > 0:
            if self.retried >= self.retry_limit:
                return None, "pending"
            self.retried += 1
        try:
            path = self.fetch(row)
        except Exception as exc:
            self.failed += 1
            self.attempts[str(row["seq"])] = {"stage": "media", "count": count + 1,
                                              "first_seen_at": entry.get("first_seen_at") or _now_iso(),
                                              "error": str(exc)[:300]}
            errors.append({"seq": row["seq"], "stage": "media", "error": str(exc)[:300]})
            return None, "permanent_failed" if count + 1 >= self.max_attempts else "failed"
        self.downloaded += 1
        self.attempts.pop(str(row["seq"]), None)
        return path, "downloaded"


async def build_plan(rows: list[dict[str, Any]], *, mapping: dict[str, dict[str, str]], media: MediaPolicy,
                     extra_recall_targets: dict[str, dict[str, Any]], recall_target_seqs: dict[str, int],
                     since_seq: int | None, state_floor: int | None, time_tolerance_seconds: int = 3,
                     pending_floor_max_age_days: int = PENDING_DELIVERY_MAX_AGE_DAYS,
                     skip_expired_deliveries: bool = False) -> dict[str, Any]:
    """按原来的计划规则给这一轮窗口里的每条群消息定去向（照旧：群映射、初始状态、跳过、去重、媒体没就绪先不收）。

    ``extra_recall_targets``：窗口外、这一轮往前找到的撤回原消息；``recall_target_seqs``：以前找到过的撤回原消息的号。
    """

    events = recall_events(rows)
    recalled_by_original = {str(event["original_wecom_msg_id"]): event for event in events}
    content = {row["seq"]: row for row in rows if row["msg_type"] in _CONTENT_TYPES}
    for row in extra_recall_targets.values():
        content.setdefault(row["seq"], row)
    window_msg_ids = {row["msg_id"] for row in content.values()}
    remembered = {msg_id: seq for msg_id, seq in recall_target_seqs.items()
                  if msg_id in recalled_by_original and msg_id not in window_msg_ids and seq > 0}
    source_ids = [source_message_id(seq) for seq in [*content, *remembered.values()]]
    existing = {message.source_message_id: message
                for message in await message_store.list_messages(source_message_ids=source_ids)} if source_ids else {}

    # 老链路兼容匹配：只给这一轮还没收的、配了群的消息查一次，按群和时间段一起取。
    unmatched = [row for row in content.values()
                 if source_message_id(row["seq"]) not in existing and mapping["rooms"].get(row["room_id"])]
    old_candidates: list[SourceMessage] = []
    stamps = [dt for row in unmatched if (dt := wecom_time_to_beijing(row["msg_time_ms"])) is not None]
    if stamps:
        old_candidates = await message_store.list_messages(
            groups={mapping["rooms"][row["room_id"]] for row in unmatched},
            since=(min(stamps) - timedelta(seconds=time_tolerance_seconds)).replace(tzinfo=None),
            until=(max(stamps) + timedelta(seconds=time_tolerance_seconds + 1)).replace(tzinfo=None),
        )
    old_by_group: dict[str, list[SourceMessage]] = defaultdict(list)
    for message in old_candidates:
        old_by_group[message.group_name].append(message)

    details: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    by_decision: Counter[str] = Counter()
    by_group: dict[str, Counter[str]] = defaultdict(Counter)
    blockers: Counter[str] = Counter()
    pending_cutoff = datetime.now(timezone.utc) - timedelta(days=pending_floor_max_age_days)
    pending_seqs: list[int] = []
    from backend.config import settings
    generic = settings.runtime_profile_id == "generic"
    # 未识别或同名发送者不能共用一份额度，也不能进入同一批次。
    sender_counts = Counter(message_store.verified_sender(v) for v in mapping["senders"].values()) if generic else {}
    pending_media = expired_pending = out_of_scope = 0

    for seq in sorted(content):
        row = content[seq]
        msg_type = row["msg_type"]
        source_id = source_message_id(seq)
        recall = recalled_by_original.get(row["msg_id"])
        room_id, sender_id = row["room_id"], row["sender_id"]
        group_name = mapping["rooms"].get(room_id, "")
        ignored_room = room_id in mapping["ignored_rooms"]
        sender = mapping["senders"].get(sender_id, "")
        sender_fallback = False
        if not sender and group_name:
            sender, sender_fallback = UNKNOWN_SENDER_NAME, True
        wechat_dt = wecom_time_to_beijing(row["msg_time_ms"])
        if recall:
            parsed_type, parse_status, parsed_data = "ignore", "recalled", {"_source_recall": recall}
        elif generic and group_name and (not sender_id or not message_store.verified_sender(sender)
                                        or sender_counts.get(message_store.verified_sender(sender)) != 1):
            parsed_type, parse_status, parsed_data = None, "pending_review", {"reason": "sender_unverified"}
        elif group_name:
            parsed_type, parse_status, parsed_data = route_for_group(group_name, msg_type, row["content"])
        else:
            parsed_type, parse_status, parsed_data = None, "pending", None
        duplicate = existing.get(source_id)
        old_match = None if duplicate or not group_name else _old_chain_match(
            old_by_group.get(group_name, []), sender=sender, msg_type=msg_type, content=row["content"],
            image_paths=[], media_sha256=None, wechat_dt=wechat_dt, tolerance=time_tolerance_seconds)
        expired = bool(skip_expired_deliveries and wechat_dt is not None and wechat_dt < pending_cutoff)

        image_paths: list[str] = []
        media_status = "not_applicable"
        media_blocked = integrity_mismatch = False
        media_info: dict[str, Any] | None = None
        wants_media = (msg_type in {"image", "file"} and not ignored_room and not recall
                       and group_name and not duplicate and not old_match)
        if wants_media:
            path, media_status = (existing_media(media.media_root, row), "downloaded") if expired else media.ready(row, errors)
            if path is None:
                media_status = "pending" if expired else media_status
                media_blocked = True
                blockers["image_not_downloaded"] += 1
            else:
                metadata = detect_media_metadata(path, filename=(row["msg"].get("file") or {}).get("filename"))
                integrity, detail = media_integrity_status(declared_md5=row["declared_media_md5"],
                                                           declared_bytes=row["declared_media_bytes"], actual=metadata)
                media_info = {"path": str(path), "sha256": metadata.sha256, "bytes": metadata.bytes_size,
                              "mime_type": metadata.mime_type, "integrity_status": integrity,
                              "integrity_detail": detail}
                if integrity == "mismatch":
                    media_blocked = integrity_mismatch = True
                    blockers["media_integrity_mismatch"] += 1
                else:
                    image_paths.append(str(path))
                    if msg_type == "image" and not old_match:
                        old_match = _old_chain_match(
                            old_by_group.get(group_name, []), sender=sender, msg_type=msg_type,
                            content=row["content"], image_paths=image_paths, media_sha256=metadata.sha256,
                            wechat_dt=wechat_dt, tolerance=time_tolerance_seconds)
        if not group_name and not ignored_room and not recall:
            blockers["missing_room_mapping"] += 1

        # 撤回认精确来源（存档号命中）或唯一老链路候选（#889）；0 个或多个候选时不撤回任何一条。
        if recall and (duplicate or old_match):
            decision = "would_mark_recalled"
        elif recall:
            decision = "recalled_before_live_apply"
        elif ignored_room:
            decision = "ignored_room"
        elif duplicate:
            decision = "would_skip_source_duplicate"
        elif old_match:
            decision = "already_matching_old_chain"
        elif not group_name:
            decision = "needs_mapping"
        elif media_blocked:
            decision = "needs_media_integrity_fix" if msg_type == "image" and integrity_mismatch else "needs_media_download"
        elif expired:
            # 自动收件不补投超出待投递窗口的老消息；人工恢复不带这个开关。
            decision = "expired_beyond_delivery_window"
        else:
            decision = "would_insert"

        if decision == "needs_mapping":
            out_of_scope += 1
        elif decision in PENDING_DELIVERY_DECISIONS and media_status != "permanent_failed":
            # 永久失败的原图不再压住下限，由健康计数里的永久失败暴露。
            if wechat_dt is None or wechat_dt >= pending_cutoff:
                pending_seqs.append(seq)
                pending_media += 1
            else:
                expired_pending += 1

        match = duplicate or old_match
        details.append({
            "decision": decision, "seq": seq, "wecom_msg_id": row["msg_id"], "room_id": room_id or None,
            "sender_id": sender_id or None, "sender_mapping_fallback": sender_fallback, "msg_type": msg_type,
            "wechat_timestamp": format_wechat_timestamp(wechat_dt), "recall": recall,
            "media_status": media_status, "media": media_info,
            "planned_wechat_message": {
                "source_message_id": source_id, "group_name": group_name or None, "sender": sender or None,
                "msg_type": msg_type, "content": row["content"] if msg_type in {"text", "file"} else None,
                "image_paths": image_paths, "wechat_timestamp": wechat_dt.replace(tzinfo=None) if wechat_dt else None,
                "parsed_type": parsed_type,
                "parsed_data_json": json.dumps(parsed_data, ensure_ascii=False) if parsed_data else None,
                "parse_status": parse_status,
            },
            "existing_match": {"id": match.id, "name": match.name, "source_message_id": match.source_message_id,
                               "parsed_type": match.parsed_type, "parse_status": match.parse_status,
                               "msg_type": match.msg_type, "image_paths": match.image_paths} if match else None,
        })
        by_decision[decision] += 1
        group_key = group_name or (f"ignored:{room_id or 'empty'}" if ignored_room else f"unmapped:{room_id or 'empty'}")
        by_group[group_key][decision] += 1

    # 以前找到过、窗口里已经没有原消息的撤回：按存档号认 ERPNext 里那条（规则同上）。
    for msg_id, seq in remembered.items():
        duplicate = existing.get(source_message_id(seq))
        decision = "would_mark_recalled" if duplicate else "recalled_before_live_apply"
        details.append({"decision": decision, "seq": seq, "wecom_msg_id": msg_id, "recall": recalled_by_original[msg_id],
                        "existing_match": {"id": duplicate.id, "name": duplicate.name} if duplicate else None})
        by_decision[decision] += 1

    floor_candidates = list(pending_seqs)
    # 本轮窗口没覆盖到的旧下限不擅自抬高或清空（人工指定起点补投时保底）。
    if state_floor is not None and since_seq is not None and since_seq > state_floor:
        floor_candidates.append(state_floor)
    return {
        "details": details, "errors": errors,
        "summary": {
            "window_rows": len(content), "scoped_recall_events": len(events),
            "recalled_original_rows": sum(1 for detail in details if detail.get("recall")),
            "by_decision": dict(sorted(by_decision.items())),
            "by_group": {group: dict(sorted(counter.items())) for group, counter in sorted(by_group.items())},
            "blockers": dict(sorted(blockers.items())),
            "pending_delivery": {"floor_seq": min(floor_candidates) if floor_candidates else None,
                                 "pending_media": pending_media, "expired_beyond_window": expired_pending,
                                 "out_of_scope": out_of_scope},
        },
    }


# ---------------------------------------------------------------- 写进 ERPNext


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _erp_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


async def _erp_call(action: Callable[[Any], Any]) -> Any:
    try:
        erp = _operations("ErpClient").from_settings()
        try:
            return await action(erp)
        finally:
            await erp.close()
    except _erp_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 读写不通：{exc}") from exc


async def receive_message(detail: dict[str, Any]) -> tuple[SourceMessage, bool]:
    """经消息口收一条群消息；返回（这条消息, 是不是这次新建的）。存档号收过的消息口直接返回原来那条。"""

    planned = detail["planned_wechat_message"]
    candidate = SourceMessage(
        id=0, source_message_id=planned["source_message_id"], group_name=planned["group_name"] or "",
        sender=planned["sender"] or "", msg_type=planned["msg_type"], content=planned["content"],
        image_paths_json=json.dumps(planned["image_paths"], ensure_ascii=False) if planned["image_paths"] else None,
        wechat_timestamp=planned["wechat_timestamp"], collected_at=utc_now(),
        parsed_type=planned["parsed_type"], parsed_data_json=planned["parsed_data_json"],
        parse_status=planned["parse_status"],
        media=[detail["media"]] if isinstance(detail.get("media"), dict) else [],
    )
    received = await message_store.insert_message(candidate)
    return received, received is candidate


async def attach_media(messages: list[SourceMessage], *, media_root: Path) -> dict[str, int]:
    """给每张原图在 ERPNext 建一条只记地址的私有附件挂到往来记录上；已挂过的跳过，建不成记一条【读单出错】评论，不挡收消息。

    经统一写账口的“补挂附件”建（和整库搬迁挂老原图同一种写法：只记原图目录里的地址、不复制原件）。
    ERPNext 自带的建附件接口给了地址也会把原件读出来另存一份，所以不直接调它。"""

    wanted = [(message, path) for message in messages if message.name for path in message.image_paths]
    if not wanted:
        return {"attached": 0, "attach_failed": 0}
    names = sorted({message.name for message, _ in wanted})
    rows = await _erp_call(lambda erp: erp.list("File", fields=["attached_to_name", "file_url"], live=True, filters=[
        ["attached_to_doctype", "=", message_store.DOCTYPE], ["attached_to_name", "in", names]]))
    present = {(str(row.get("attached_to_name")), str(row.get("file_url"))) for row in rows}
    attached = failed = 0
    for message, path in wanted:
        url = media_file_url(media_root, path)
        if url and (message.name, url) in present:
            continue
        try:
            if url is None:
                raise ValueError(f"原图不在原图目录里：{path}")
            await _erp_call(lambda erp: erp.apply(
                [{"op": "attach", "doctype": message_store.DOCTYPE, "name": message.name, "attachments": ["original"]}],
                files={"original": {"file_name": Path(path).name, "file_url": url}}))
            present.add((message.name, url))
            attached += 1
        except (MessageStoreUnavailable, ValueError) as exc:
            failed += 1
            try:
                await message_store.comment_on_message(
                    message, f"【读单出错】原图没挂上附件：{Path(path).name}\n原因：{str(exc)[:300]}\n下一轮收件再挂")
            except MessageStoreUnavailable:
                pass
    return {"attached": attached, "attach_failed": failed}


def _qa_sender_recipients() -> dict[str, str]:
    from backend.config import settings

    mapping: dict[str, str] = {}
    for item in str(settings.wecom_supervisor_archive_qa_sender_recipients or "").split(","):
        entry = item.strip()
        separator = "=" if "=" in entry else ":" if ":" in entry else ""
        if not separator:
            continue
        sender_id, recipient = (part.strip() for part in entry.split(separator, 1))
        if sender_id and recipient:
            mapping[sender_id] = recipient
    return mapping


def private_qa_reason(row: dict[str, Any]) -> str:
    """单聊里发给机器人那几个收件人的纯文字才算私聊问答（判法和机器人那头的收件规则一样，读同一份配置）。"""

    from backend.config import settings

    if row["room_id"].strip():
        return "not_direct_chat"
    if row["msg_type"] != "text":
        return "not_text"
    if not str(row.get("content") or "").strip():
        return "empty_text"
    robot_users = set(settings.wecom_supervisor_archive_qa_to_user_id_list)
    if row["sender_id"].strip() in robot_users:
        return "self_message"
    if robot_users and not (set(row["to_list"]) & robot_users):
        return "not_to_supervisor_user"
    if not _qa_sender_recipients().get(row["sender_id"].strip()):
        return "sender_not_allowed"
    return "eligible"


def private_qa_source_key(row: dict[str, Any]) -> str:
    return f"{QA_SOURCE_KEY_PREFIX}{int(row['seq'])}@{row['sender_id'].strip()}"


def private_qa_doc(*, seq: int, sender_id: str, sender: str, content: Any, when: datetime | None) -> dict[str, Any]:
    """一条私聊问题记成的往来记录（收件和补历史同一种写法）；``when`` 是北京时间。"""
    return {
        "communication_type": "Communication", "communication_medium": "Chat", "sent_or_received": "Received",
        "subject": f"私聊问答 {sender}"[:140], "sender_full_name": sender,
        "content": escape(str(content)).replace("\n", "<br>"),
        "communication_date": when.replace(tzinfo=None).isoformat(sep=" ") if when else None,
        "message_id": source_message_id(seq),
        "bizhub_source_key": private_qa_source_key({"seq": seq, "sender_id": sender_id}),
    }


async def receive_private_qa(rows: list[dict[str, Any]], *, mapping: dict[str, dict[str, str]],
                             apply: bool) -> dict[str, Any]:
    eligible = [row for row in rows if private_qa_reason(row) == "eligible"]
    if not eligible:
        return {"eligible": 0, "created": 0}
    keys = {private_qa_source_key(row): row for row in eligible}
    found = await _erp_call(lambda erp: erp.list(message_store.DOCTYPE, fields=["bizhub_source_key"], live=True,
                                                 filters=[["bizhub_source_key", "in", sorted(keys)]]))
    done = {str(row.get("bizhub_source_key")) for row in found}
    created = 0
    for key, row in sorted(keys.items(), key=lambda item: item[1]["seq"]):
        if key in done or not apply:
            continue
        sender = mapping["senders"].get(row["sender_id"]) or row["sender_id"]
        doc = private_qa_doc(seq=row["seq"], sender_id=row["sender_id"], sender=sender, content=row["content"],
                             when=wecom_time_to_beijing(row["msg_time_ms"]))
        try:
            await _erp_call(lambda erp: erp.insert(message_store.DOCTYPE, {k: v for k, v in doc.items() if v}))
        except MessageStoreUnavailable as exc:
            if "Duplicate entry" in str(exc) and "bizhub_source_key" in str(exc):
                continue  # 唯一约束挡住了重复
            raise
        created += 1
    return {"eligible": len(eligible), "already": len(done), "created": created}


async def latest_received_seq() -> int | None:
    """游标文件第一次建：取 ERPNext 里最新一条存档群消息的号接着收。"""

    rows = await _erp_call(lambda erp: erp.list(message_store.DOCTYPE, fields=["message_id"], live=True, filters=[
        ["bizhub_source_key", "like", message_store.KEY_PREFIX + "%"],
        ["message_id", "like", ARCHIVE_SOURCE_PREFIX + "%"]]))
    seqs = [int(text[len(ARCHIVE_SOURCE_PREFIX):]) for row in rows
            if (text := str(row.get("message_id") or "")).startswith(ARCHIVE_SOURCE_PREFIX)
            and text[len(ARCHIVE_SOURCE_PREFIX):].isdigit()]
    return max(seqs) if seqs else None


# ---------------------------------------------------------------- 游标文件和健康文件


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


class CursorUnreadable(RuntimeError):
    """游标文件在但读不出：这一轮停下，不当成 0 把全部历史重扫一遍（10/19 翻出 5 条旧撤回）。"""


def load_cursor(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CursorUnreadable(f"cannot read cursor {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != CURSOR_SCHEMA_VERSION \
            or not isinstance(payload.get("last_seq"), int):
        raise CursorUnreadable(f"cursor {path} is not {CURSOR_SCHEMA_VERSION}")
    return payload


def save_cursor(path: Path, *, last_seq: int, floor_seq: int | None, attempts: dict[str, dict[str, Any]],
                recall_targets: dict[str, dict[str, int]], window_start: int,
                applied_revoke_seqs: dict[str, str] | None = None) -> None:
    """只记游标：上次处理到的号、媒体下限、没下成的原图和没解开的消息各试过几次、撤回原消息的号（窗口以前的丢掉），
    以及有界的已执行撤回事件幂等账（applied_revoke_seqs，保留最近 2000 条 revoke_seq -> original_msg_id，#4210）。"""

    cutoff = datetime.now(UTC) - timedelta(days=PENDING_DELIVERY_MAX_AGE_DAYS)
    kept_attempts = {}
    for seq, entry in attempts.items():
        seen = entry.get("first_seen_at")
        try:
            old = seen and datetime.fromisoformat(str(seen)) < cutoff
        except ValueError:
            old = False
        if int(seq) > window_start or not old:
            kept_attempts[seq] = entry
    raw_revokes = [
        (int(seq), str(msg_id or ""))
        for seq, msg_id in (applied_revoke_seqs or {}).items()
        if str(seq).isdigit()
    ]
    raw_revokes.sort(key=lambda item: item[0])
    bounded_revokes = {str(seq): msg_id for seq, msg_id in raw_revokes[-MAX_APPLIED_REVOKE_SEQS:]}
    _atomic_write_json(path, {
        "schema_version": CURSOR_SCHEMA_VERSION, "updated_at": _now_iso(), "last_seq": int(last_seq),
        "pending_floor_seq": floor_seq, "attempts": dict(sorted(kept_attempts.items(), key=lambda item: int(item[0]))),
        # 撤回事件滑出回看窗口以后不会再被读到，它找到的原消息号也就不用记了。
        "recall_targets": {msg_id: target for msg_id, target in sorted(recall_targets.items())
                           if int(target.get("revoke_seq") or 0) > window_start},
        "applied_revoke_seqs": bounded_revokes,
    })


def write_ingest_status(path: Path, payload: dict[str, Any]) -> None:
    """健康文件（运行状态页读）：格式照旧。"""

    pending_media = int(payload.get("pending_media") or 0)
    pending_expired = int(payload.get("pending_expired") or 0)
    permanent_failed = int(payload.get("permanent_failed") or 0)
    warnings = [text for text, value in (("pending_media", pending_media),
                                         ("pending_expired_beyond_window", pending_expired),
                                         ("permanent_failed", permanent_failed)) if value
                for text in (f"{text}={value}",)]
    _atomic_write_json(path, {
        "schema_version": INGEST_STATUS_SCHEMA_VERSION, "source": "wecom_archive_live_ingest",
        "recorded_at": _now_iso(), "ok": bool(payload.get("ok")), "status": str(payload.get("status") or "failed"),
        "warnings": warnings, "run_id": None, "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"), "start_seq": payload.get("start_seq"),
        "end_seq": payload.get("end_seq"), "fetched_count": int(payload.get("fetched_count") or 0),
        "decrypted_count": int(payload.get("decrypted_count") or 0),
        "media_downloaded_count": int(payload.get("media_downloaded_count") or 0),
        "error_count": int(payload.get("error_count") or 0), "pending_media": pending_media,
        "out_of_scope": int(payload.get("out_of_scope") or 0), "pending_expired": pending_expired,
        "permanent_failed": permanent_failed, "error": str(payload.get("error") or "")[:500] or None,
    })
