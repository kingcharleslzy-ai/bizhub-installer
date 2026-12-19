"""Push-to-talk ASR proxy for the Director Dock (WebSocket, management only).

Client protocol: optional text frame ``{"type":"context","page_title":...}``
may arrive before ``mic_ready`` / audio to enrich ``dialog_ctx`` (old clients that omit it or
still send ``recent_context`` keep working unchanged; ``recent_context`` is ignored to prevent
unverified chat turns from poisoning ASR); binary frames are raw PCM16 / 16 kHz / mono chunks; the text
frame ``{"type":"end"}`` marks release. The server sends ``partial``,
``final`` (then closes) or ``error`` (then closes). A page signed in to ERPNext
offers its ERPNext CSRF token as the ``bizhub-csrf.<token>`` subprotocol (the
browser sends the ERPNext ``sid`` cookie; ERPNext itself checks the token).
Nothing travels in the query string. Audio is never written to disk or logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from time import monotonic
from typing import Any, AsyncIterator
from uuid import uuid4

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from backend.config import settings
from backend.routers.auth import (
    authenticate_erpnext_websocket,
    authorize_management_permissions,
)

from .volc_asr_client import VolcAsrError, redact, stream_recognize

router = APIRouter(prefix="/api/supervisor", tags=["supervisor"])
logger = logging.getLogger(__name__)

CSRF_SUBPROTOCOL_PREFIX = "bizhub-csrf."
PROTOCOL_NAME = "bizhub-asr"
PCM_BYTES_PER_SECOND = 16000 * 2
# Why: mobile 4G/5G jitter easily exceeds 200ms; injecting 200ms of hard zeros
# after 0.2s chopped continuous words in two. Wait 1.5s of genuine pause before
# sending a lightweight 100ms silence keepalive frame so thinking pauses stay
# connected without ever splitting normal speech.
KEEPALIVE_IDLE_SECONDS = 1.5
KEEPALIVE_SILENCE_BYTES = PCM_BYTES_PER_SECOND // 10
# Local character budget. Keeping the hotword list to ~500 chars (~150 core
# domain terms) preserves high signal-to-noise weighting in Volcengine Seed-ASR
# 2.0 streaming/nonstream decoding (1500 chars diluted priority terms with
# route aliases and punctuation).
MAX_HOTWORD_CHARS = 500
MAX_CONTEXT_PAGE_TITLE_CHARS = 40
MAX_DIALOG_CTX_SENTENCES = 20
_HOTWORD_ACRONYM_RE = re.compile(r"^[A-Z]{2,5}$")
_HOTWORD_ZH_RE = re.compile(r"^(?=.*[\u4e00-\u9fff])[\u4e00-\u9fffA-Z]{2,8}$")
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_DISABLED = 4404


def voice_enabled() -> bool:
    return bool(settings.director_voice_enabled)


# Command words every BizHub voice user says, ahead of the company's own words.
# Why: 12-07 on the TV remote "页面" came back as "叶面" and "订单" as "计划定",
# so "打开生产页面" could not open anything. These are product words, not company
# names, so they live here rather than in a company's catalog.
PRODUCT_HOTWORDS: tuple[str, ...] = ("页面", "大屏", "订单", "打开", "返回")


def _is_valid_hotword(word: str) -> bool:
    """Allow only clean ASR hotwords matching Volcengine's rules: 2-8 char Chinese
    (or Chinese + uppercase product-code acronym) or 2-5 char uppercase acronyms
    (such as product model abbreviations). Reject punctuation, whitespace, pure digits,
    and lowercase English route aliases.
    """

    return bool(_HOTWORD_ACRONYM_RE.fullmatch(word) or _HOTWORD_ZH_RE.fullmatch(word))


def catalog_hotwords(catalog: dict[str, Any], budget: int = MAX_HOTWORD_CHARS) -> list[str]:
    """Product command words, then the catalog's priority ``voice_hotwords``, then
    catalog spoken names, within ``budget`` characters.

    A word that would exceed the budget is skipped so later shorter words still fit.
    """

    candidates: list[Any] = [*PRODUCT_HOTWORDS, *(catalog.get("voice_hotwords") or [])]
    for view in catalog.get("views") or []:
        candidates.extend([view.get("title"), *(view.get("aliases") or [])])
        for param in view.get("params") or []:
            candidates.extend(dict(param.get("aliases") or {}).keys())
    words: list[str] = []
    used = 0
    for candidate in candidates:
        word = str(candidate or "").strip()
        if not _is_valid_hotword(word) or word in words or used + len(word) > budget:
            continue
        words.append(word)
        used += len(word)
    return words


def _clean_context_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split()).strip()
    return cleaned[:limit].strip() if cleaned else ""


def _extract_session_context(control: dict[str, Any]) -> list[str]:
    """Sanitize optional client ``context`` frame into bounded ``dialog_ctx`` lines.

    Why: PR #4065 forwarded raw recent chat turns (``recent_context``) into
    ``dialog_ctx``; once a turn misrecognized a word, subsequent holds repeated
    the error from the very first partial frame. Only keep the clean current page
    title and ignore ``recent_context`` for backwards compatibility with older
    clients.
    """

    title = _clean_context_text(control.get("page_title"), MAX_CONTEXT_PAGE_TITLE_CHARS)
    return [f"当前页面：{title}"] if title else []


def _merge_context_sentences(dynamic: list[str], static: list[str]) -> list[str]:
    # Why: company standard example sentences must always precede dynamic page
    # titles so a single dynamic line never crowds out domain sentences.
    merged: list[str] = []
    for sentence in (*static, *dynamic):
        text = str(sentence or "").strip()
        if not text or text in merged:
            continue
        merged.append(text)
        if len(merged) >= MAX_DIALOG_CTX_SENTENCES:
            break
    return merged


def _voice_corpus() -> tuple[list[str], list[str]]:
    from .view_catalog_router import load_view_catalog

    try:
        catalog = load_view_catalog()
        return catalog_hotwords(catalog), catalog.get("voice_context_sentences") or []
    except HTTPException:
        return [], []


class _VoiceSessionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _authenticate(websocket: WebSocket, csrf_token: str | None) -> dict[str, Any] | None:
    try:
        # Same grant as /chat/stream (read: asking only investigates), from the ERPNext session this page is signed in with.
        if not csrf_token:
            raise HTTPException(status_code=401, detail="未登录")
        # 录单账号（只有录入权限）也能用“按住说”把话转成文字填录入页（事项 #225，方案 1.3）；其余照旧要查看权限。
        claims = await authenticate_erpnext_websocket(websocket.headers, websocket.cookies, csrf_token, allow_entry=True)
        authorize_management_permissions(claims, "alerts.read", "entry.write")
    except HTTPException as exc:
        await websocket.close(code=CLOSE_FORBIDDEN if exc.status_code == 403 else CLOSE_UNAUTHORIZED)
        return None
    return claims


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    try:
        await websocket.send_json({"type": "error", "code": code, "message": message})
        await websocket.close(code=1000)
    except (RuntimeError, WebSocketDisconnect):
        pass


@router.websocket("/voice/asr")
async def voice_asr(websocket: WebSocket) -> None:
    offered = list(websocket.scope.get("subprotocols") or [])
    csrf_token = next((p[len(CSRF_SUBPROTOCOL_PREFIX):] for p in offered if p.startswith(CSRF_SUBPROTOCOL_PREFIX)), None)
    # Echo the plain protocol name so the token never returns in a response header.
    selected = PROTOCOL_NAME if PROTOCOL_NAME in offered else next(iter(offered), None)
    await websocket.accept(subprotocol=selected)
    if not voice_enabled():
        await websocket.close(code=CLOSE_DISABLED)
        return
    claims = await _authenticate(websocket, csrf_token)
    if claims is None:
        return
    api_key = settings.volcengine_asr_api_key
    if not api_key:
        await _send_error(websocket, "not_configured", "语音识别未配置")
        return

    await _recognize_hold(websocket, api_key, entry_only=claims.get("role") == "entry")


async def _recognize_hold(websocket: WebSocket, api_key: str, *, entry_only: bool = False) -> None:
    request_id = str(uuid4())
    started = monotonic()
    total_bytes = 0
    ended_at: float | None = None
    code = "ok"
    queue: asyncio.Queue[tuple[bytes, bool]] = asyncio.Queue()
    # 录单账号只给通用产品词（方案 1.3）：企业页面名和例句来自页面目录，录单账号本来看不到那些页面。
    hotwords, sentences = (list(PRODUCT_HOTWORDS), []) if entry_only else _voice_corpus()
    session_context: list[str] = []

    async def audio_iter() -> AsyncIterator[tuple[bytes, bool]]:
        item = await queue.get()
        while True:
            yield item
            if item[1]:
                return
            try:
                item = await asyncio.wait_for(queue.get(), KEEPALIVE_IDLE_SECONDS)
            except TimeoutError:
                item = (bytes(KEEPALIVE_SILENCE_BYTES), False)

    async def on_partial(text: str) -> None:
        await websocket.send_json({"type": "partial", "text": text})

    async def recognize() -> str:
        return await stream_recognize(
            audio_iter(),
            api_key=api_key,
            resource_id=settings.volcengine_asr_resource_id,
            url=settings.volcengine_asr_url,
            hotwords=hotwords,
            context_sentences=_merge_context_sentences(session_context, sentences),
            enable_nonstream=bool(settings.volcengine_asr_enable_nonstream),
            on_partial=on_partial,
            final_timeout=float(settings.director_voice_final_timeout_seconds),
            request_id=request_id,
        )

    # Why: authenticate and preload company hotwords immediately on WebSocket open,
    # but wait until {"type":"mic_ready"} or the first PCM frame arrives before
    # dialing Volcengine so a first-time OS microphone permission dialog (often 5-10s)
    # never leaves the upstream ASR socket idle to be kicked off early.
    asr: asyncio.Task[str] | None = None
    max_seconds = int(settings.director_voice_max_seconds)
    max_bytes = max_seconds * PCM_BYTES_PER_SECOND
    deadline = started + max_seconds

    def ensure_asr_started() -> None:
        nonlocal asr, deadline
        if asr is None:
            deadline = monotonic() + max_seconds
            asr = asyncio.create_task(recognize())

    try:
        while ended_at is None:
            try:
                message = await asyncio.wait_for(websocket.receive(), max(0.0, deadline - monotonic()))
            except TimeoutError:
                raise _VoiceSessionError("too_long", f"录音超过 {max_seconds} 秒") from None
            if asr is not None and asr.done():
                asr.result()
            if message["type"] == "websocket.disconnect":
                code = "client_closed"
                return
            chunk = message.get("bytes")
            if chunk is not None:
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise _VoiceSessionError("too_long", f"录音超过 {max_seconds} 秒")
                if chunk:
                    ensure_asr_started()
                    queue.put_nowait((chunk, False))
                continue
            try:
                control = json.loads(message.get("text") or "")
            except ValueError:
                control = None
            if not isinstance(control, dict):
                continue
            control_type = control.get("type")
            if control_type == "context":
                # Optional dynamic context (current page title only); never dials upstream early.
                if asr is None:
                    session_context = _extract_session_context(control)
            elif control_type == "mic_ready":
                ensure_asr_started()
            elif control_type == "end":
                ended_at = monotonic()
                if asr is not None:
                    queue.put_nowait((b"", True))
        text = await asr if asr is not None else ""
        await websocket.send_json({
            "type": "final",
            "text": text,
            "duration_ms": total_bytes * 1000 // PCM_BYTES_PER_SECOND,
            "asr_ms": int((monotonic() - ended_at) * 1000),
        })
        await websocket.close(code=1000)
    except (VolcAsrError, _VoiceSessionError) as exc:
        code = exc.code
        # Stop recognition first so no late partial follows the error frame.
        if asr is not None:
            asr.cancel()
            await asyncio.gather(asr, return_exceptions=True)
        await _send_error(websocket, exc.code, redact(exc.message, api_key))
    except (WebSocketDisconnect, RuntimeError):
        # Sending after the client went away; nothing left to tell it.
        code = "client_closed"
    finally:
        if asr is not None:
            if not asr.done():
                asr.cancel()
            await asyncio.gather(asr, return_exceptions=True)
        logger.info(
            "director voice asr request_id=%s code=%s audio_ms=%d bytes=%d elapsed_ms=%d",
            request_id, code, total_bytes * 1000 // PCM_BYTES_PER_SECOND, total_bytes,
            int((monotonic() - started) * 1000),
        )
