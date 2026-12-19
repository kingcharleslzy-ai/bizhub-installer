from __future__ import annotations

import base64
import json
import re

from .message_store import SourceMessage
from backend.kernel.runtime.public import repository_root


MESSAGE_IMAGE_CACHE_DIR = repository_root() / "data" / "message_image_cache"


def _normalize_suffix(img_format: str | None) -> str:
    normalized = str(img_format or "").strip().lower()
    if normalized in {"jpg", "jpeg"}:
        return ".jpg"
    if normalized == "png":
        return ".png"
    if normalized == "hevc":
        return ".hevc"
    if normalized == "h265":
        return ".h265"
    if normalized == "dat":
        return ".dat"
    return f".{normalized}" if normalized else ".jpg"


def _message_cache_key(message: SourceMessage) -> str:
    source = str(getattr(message, "source_message_id", "") or "").strip()
    if not source:
        return f"msg_{getattr(message, 'id', 'unknown')}"
    return re.sub(r"[^A-Za-z0-9._-]+", "_", source)


def cache_message_image_bytes(
    message: SourceMessage,
    img_b64: str,
    img_format: str | None,
) -> str:
    raw = base64.b64decode(img_b64)
    directory = MESSAGE_IMAGE_CACHE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_message_cache_key(message)}{_normalize_suffix(img_format)}"
    path.write_bytes(raw)
    return str(path)


def attach_cached_image_path(message: SourceMessage, path: str) -> None:
    existing: list[str] = []
    if message.image_paths_json:
        try:
            existing = [str(item) for item in (json.loads(message.image_paths_json) or []) if str(item or "").strip()]
        except (TypeError, ValueError, json.JSONDecodeError):
            existing = []
    normalized = str(path).strip()
    if normalized:
        existing = [item for item in existing if item != normalized] + [normalized]
    message.image_paths_json = json.dumps(existing[:3], ensure_ascii=False) if existing else None
