"""Volcengine bigmodel streaming ASR (sauc) binary protocol client.

Frames are a 4-byte header followed by a big-endian payload size and the
payload. Only the protocol lives here so it can be exercised against a fake
upstream; audio is forwarded as-is and never written to disk or logs.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from collections.abc import Sequence
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

_FULL_CLIENT_REQUEST = 0b0001
_AUDIO_ONLY_REQUEST = 0b0010
_FULL_SERVER_RESPONSE = 0b1001
_SERVER_ERROR = 0b1111
_FLAG_SEQUENCE = 0b0001
_FLAG_LAST = 0b0010
_JSON = 0b0001
_GZIP = 0b0001
# websockets dumps handshake headers (X-Api-Key included) at DEBUG; pin the
# upstream connection logger above DEBUG so the key never reaches any handler.
_UPSTREAM_LOGGER = logging.getLogger(__name__ + ".upstream")
_UPSTREAM_LOGGER.setLevel(logging.INFO)
_LOGGER = logging.getLogger(__name__)


class VolcAsrError(Exception):
    """A client-safe ASR failure: ``code`` is stable, ``message`` is redacted."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def _frame(message_type: int, flags: int, serialization: int, payload: bytes) -> bytes:
    header = bytes([0x11, (message_type << 4) | flags, serialization << 4, 0x00])
    return header + len(payload).to_bytes(4, "big") + payload


def encode_full_request(payload: dict[str, Any]) -> bytes:
    return _frame(_FULL_CLIENT_REQUEST, 0, _JSON, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def encode_audio(chunk: bytes, last: bool) -> bytes:
    return _frame(_AUDIO_ONLY_REQUEST, _FLAG_LAST if last else 0, 0, bytes(chunk))


def decode_server_frame(data: bytes) -> dict[str, Any]:
    if len(data) < 4:
        raise ValueError("frame too short")
    header_size = (data[0] & 0x0F) * 4
    message_type, flags = data[1] >> 4, data[1] & 0x0F
    serialization, compression = data[2] >> 4, data[2] & 0x0F
    body = data[header_size:]
    if message_type == _SERVER_ERROR:
        code = int.from_bytes(body[0:4], "big")
        size = int.from_bytes(body[4:8], "big")
        raw = body[8 : 8 + size]
        if compression == _GZIP:
            raw = gzip.decompress(raw)
        return {"type": "error", "code": code, "message": raw.decode("utf-8", errors="replace")}
    if message_type != _FULL_SERVER_RESPONSE:
        raise ValueError(f"unexpected message type {message_type}")
    sequence = None
    if flags & _FLAG_SEQUENCE:
        sequence = int.from_bytes(body[0:4], "big", signed=True)
        body = body[4:]
    size = int.from_bytes(body[0:4], "big")
    raw = body[4 : 4 + size]
    if compression == _GZIP:
        raw = gzip.decompress(raw)
    payload: Any = json.loads(raw) if serialization == _JSON and raw else {}
    return {"type": "response", "sequence": sequence, "last": bool(flags & _FLAG_LAST), "payload": payload}


def build_request_payload(
    *,
    uid: str,
    hotwords: Sequence[str],
    context_sentences: Sequence[str] = (),
    enable_nonstream: bool = True,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model_name": "bigmodel",
        "enable_itn": True,
        "enable_punc": True,
        "show_utterances": True,
        "result_type": "full",
        # 火山豆包 2.0 官方默认判停窗口 800ms：开启 enable_nonstream=True 时，原 5000ms 会锁死
        # 按住期间的二遍精修导致屏幕长挂毛坯错字；改为 800ms 后停顿 0.8s 即刷新 definite=True
        # 二遍精修真字，且 result_type="full" 双分句不断流、松手出字耗时大幅缩短。
        "end_window_size": 800,
    }
    if enable_nonstream:
        # 火山豆包 2.0 双向流式优化端点（bigmodel_async）开启二遍精修：按住说话期间照常流式出字，
        # 停顿或松手尾包触发云端非流式大模型重算整句纠偏，兼顾低延迟与行业术语准确度。
        request["enable_nonstream"] = True
    context: dict[str, Any] = {}
    if hotwords:
        context["hotwords"] = [{"word": word} for word in hotwords]
    if context_sentences:
        context["context_type"] = "dialog_ctx"
        context["context_data"] = [{"text": sentence} for sentence in context_sentences]
    if context:
        request["corpus"] = {"context": json.dumps(context, ensure_ascii=False)}
    return {
        "user": {"uid": uid},
        "audio": {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1},
        "request": request,
    }


def _result_text(payload: Any) -> str:
    result = payload.get("result") if isinstance(payload, dict) else None
    return str(result.get("text") or "") if isinstance(result, dict) else ""


async def _receive_final(ws: Any, api_key: str, on_partial: Callable[[str], Awaitable[None]]) -> str:
    last_text = ""
    while True:
        try:
            data = await ws.recv()
        except ConnectionClosed as exc:
            raise VolcAsrError("upstream_closed", "识别服务提前断开") from exc
        if not isinstance(data, bytes):
            continue
        try:
            frame = decode_server_frame(data)
        except (ValueError, OSError) as exc:
            raise VolcAsrError("upstream_protocol", "识别服务返回无法解析的数据") from exc
        if frame["type"] == "error":
            raise VolcAsrError("upstream_error", redact(f"识别服务错误 {frame['code']}：{frame['message']}", api_key))
        text = _result_text(frame["payload"])
        if frame["last"]:
            return text
        if text and text != last_text:
            last_text = text
            await on_partial(text)


async def stream_recognize(
    audio_iter: AsyncIterator[tuple[bytes, bool]],
    *,
    api_key: str,
    resource_id: str,
    url: str,
    hotwords: Sequence[str],
    context_sentences: Sequence[str] = (),
    enable_nonstream: bool = True,
    on_partial: Callable[[str], Awaitable[None]],
    final_timeout: float = 5.0,
    request_id: str | None = None,
    uid: str = "bizhub-director",
    open_timeout: float = 5.0,
) -> str:
    """Forward ``(chunk, last)`` audio pieces upstream and return the final text.

    Why: connect to Volcengine and send the full initialization frame (with the
    company's ``voice_hotwords`` and ``voice_context_sentences``) immediately on
    entry instead of blocking on ``anext(audio_iter)`` first, overlapping the
    upstream TLS/WebSocket handshake with client microphone spin-up.
    """

    completed = ""
    payload = build_request_payload(
        uid=uid,
        hotwords=hotwords,
        context_sentences=context_sentences,
        enable_nonstream=enable_nonstream,
    )

    async def partial(text: str) -> None:
        await on_partial(completed + text)

    frame: tuple[bytes, bool] | None = None
    while True:
        ws = await _connect_retrying(url, api_key, resource_id, request_id, open_timeout)
        text, pending = await _recognize_segment(ws, api_key, payload, frame, audio_iter, partial, final_timeout)
        completed += text
        if pending is None:
            return completed
        frame = pending
        # A completed segment leaves the current unsent frame for the next stream.
        while not frame[1] and not any(frame[0]):
            try:
                frame = await anext(audio_iter)
            except StopAsyncIteration:
                return completed
        if frame[1] and not frame[0]:
            return completed
        request_id = None


async def _recognize_segment(
    ws: Any, api_key: str, payload: dict[str, Any], initial_frame: tuple[bytes, bool] | None,
    audio_iter: AsyncIterator[tuple[bytes, bool]], on_partial: Callable[[str], Awaitable[None]],
    final_timeout: float,
) -> tuple[str, tuple[bytes, bool] | None]:
    async with ws:
        await ws.send(encode_full_request(payload))
        receiver = asyncio.create_task(_receive_final(ws, api_key, on_partial))
        sent_audio = False
        try:
            if initial_frame is None:
                try:
                    frame = await anext(audio_iter)
                except StopAsyncIteration:
                    return "", None
            else:
                frame = initial_frame
            while True:
                chunk, last = frame
                if receiver.done():
                    if not sent_audio:
                        return await asyncio.wait_for(receiver, final_timeout), (None if last and not chunk else frame)
                    break
                if not sent_audio and last and not chunk:
                    return "", None
                try:
                    await ws.send(encode_audio(chunk, last))
                    sent_audio = True
                except ConnectionClosed:
                    break
                if last:
                    return await asyncio.wait_for(receiver, final_timeout), None
                try:
                    frame = await anext(audio_iter)
                except StopAsyncIteration:
                    return await asyncio.wait_for(receiver, final_timeout), None
            return await asyncio.wait_for(receiver, final_timeout), frame
        except TimeoutError as exc:
            raise VolcAsrError("final_timeout", "等待最终识别结果超时") from exc
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)


async def _connect_retrying(url: str, api_key: str, resource_id: str, request_id: str | None, open_timeout: float) -> Any:
    """Connect, retrying once when the upstream handshake fails.

    Why: 12-07 four held-to-talk sentences on the TV were lost whole because the
    handshake to the ASR service timed out once (``upstream_unavailable`` after
    ~5 s) while the next press connected fine. Audio waits in the caller's queue
    until the socket opens, so one retry loses nothing. Auth refusals are not
    retried. The retry uses a fresh request id.
    """

    try:
        return await _connect(url, api_key, resource_id, request_id, open_timeout)
    except VolcAsrError as exc:
        if exc.code != "upstream_unavailable":
            raise
        _LOGGER.warning("volc asr connect failed, retrying once: %s", type(exc.__cause__).__name__)
    return await _connect(url, api_key, resource_id, None, open_timeout)


async def _connect(url: str, api_key: str, resource_id: str, request_id: str | None, open_timeout: float) -> Any:
    headers = {
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": request_id or str(uuid4()),
        "X-Api-Connect-Id": str(uuid4()),
    }
    try:
        return await connect(
            url, additional_headers=headers, open_timeout=open_timeout, proxy=None, compression=None,
            logger=_UPSTREAM_LOGGER,
        )
    except InvalidStatus as exc:
        status = exc.response.status_code
        code = "upstream_auth" if status in (401, 403) else "upstream_unavailable"
        raise VolcAsrError(code, f"识别服务拒绝连接（HTTP {status}）") from exc
    except (OSError, TimeoutError, WebSocketException) as exc:
        raise VolcAsrError("upstream_unavailable", "识别服务连接失败") from exc


async def probe(*, api_key: str, resource_id: str, url: str, open_timeout: float = 5.0) -> None:
    """只握手不发声音：服务商认这把钥匙就能连上，随即关掉；不认就抛 ``upstream_auth``。"""

    ws = await _connect(url, api_key, resource_id, None, open_timeout)
    await ws.close()
