from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from fastapi import APIRouter, HTTPException, Query, Request, Response

from backend.config import settings
from .wecom_callback_crypto import (
    WeComCallbackError,
    decrypt_callback_payload,
    verify_callback_signature,
)


router = APIRouter(prefix="/wecom/archive", tags=["wecom-archive"])


def _configured() -> bool:
    return bool(settings.wecom_archive_callback_token and settings.wecom_archive_encoding_aes_key)


def _decrypt_verified_payload(
    *,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    encrypted: str,
) -> str:
    if not _configured():
        raise HTTPException(status_code=503, detail="wecom archive callback is not configured")
    try:
        verify_callback_signature(
            token=settings.wecom_archive_callback_token,
            timestamp=timestamp,
            nonce=nonce,
            encrypted=encrypted,
            msg_signature=msg_signature,
        )
        return decrypt_callback_payload(
            encoding_aes_key=settings.wecom_archive_encoding_aes_key,
            encrypted=encrypted,
            expected_receive_id=settings.wecom_archive_corp_id,
        )
    except WeComCallbackError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _write_archive_callback_wake(*, nonce: str, timestamp: str) -> None:
    path_text = str(settings.wecom_archive_callback_wake_path or "").strip()
    if not path_text:
        return
    path = Path(path_text).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "wecom_archive_callback_wake.v1",
            "event": "archive_callback_received",
            "timestamp": str(timestamp or ""),
            "nonce": str(nonce or ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # The callback must still acknowledge WeCom after successful signature
        # verification; the minute timer remains the fallback if wake signaling fails.
        pass


@router.get("/callback")
async def verify_archive_callback(
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
) -> Response:
    plain = _decrypt_verified_payload(
        msg_signature=msg_signature,
        timestamp=timestamp,
        nonce=nonce,
        encrypted=echostr,
    )
    return Response(content=plain, media_type="text/plain")


@router.post("/callback")
async def receive_archive_event(
    request: Request,
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
) -> Response:
    body = await request.body()
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise HTTPException(status_code=400, detail="invalid callback xml") from exc

    encrypted = root.findtext("Encrypt")
    if not encrypted:
        raise HTTPException(status_code=400, detail="missing Encrypt")
    _decrypt_verified_payload(
        msg_signature=msg_signature,
        timestamp=timestamp,
        nonce=nonce,
        encrypted=encrypted,
    )
    _write_archive_callback_wake(nonce=nonce, timestamp=timestamp)
    return Response(content="success", media_type="text/plain")
