"""Stable physical identity tokens for message images."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import TypedDict

from . import message_store
from .message_store import SourceMessage
from backend.modules.platform.evidence.public import resolve_live_media_path


class MessageImageMetadata(TypedDict):
    exists: bool
    is_original: bool | None
    size: int | None
    sha256: str | None


def _archive_original_declaration(message: SourceMessage, raw_path: str, index: int):
    """Only one exact archive source/selected path can certify an original.

    A filename, old source-identity hash, or an absent thumbnail flag proves
    nothing. The archive's image download must have a verified declaration:
    the receiver records path, sha256 and size of each verified original on the
    message itself (formerly the WeCom archive shadow store).
    """
    if re.fullmatch(r"wecom:seq:(\d{1,18})", str(message.source_message_id or "")) is None or index != 0:
        return None
    if str(message.msg_type or "").strip().casefold() != "image":
        return None
    for item in message.media:
        if (str(item.get("path") or "").replace("\\", "/") == raw_path.replace("\\", "/")
                and item.get("integrity_status") == "verified"
                and re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256") or ""))
                and isinstance(item.get("bytes"), int) and item["bytes"] >= 1):
            return item["sha256"], item["bytes"]
    return None


async def inspect_message_image_metadata(db, *, message_id: int, index: int = 0) -> MessageImageMetadata:
    """One source-index projection; no image fetch, attach, cache or DB write."""
    import asyncio
    from backend.modules.platform.evidence.public import MediaInspectionError, inspect_existing_media_bytes

    if type(message_id) is not int or not 1 <= message_id <= 2**31 - 1:
        raise MediaInspectionError("media_message_id_invalid")
    if type(index) is not int or not 0 <= index < 24:
        raise MediaInspectionError("media_index_invalid")
    message = await message_store.get_message(message_id)
    if message is None:
        raise MediaInspectionError("media_message_not_found")
    if len(message.image_paths_json or "") > 100000 or len(message.parsed_data_json or "") > 2 * 1024 * 1024:
        raise MediaInspectionError("media_reference_too_large")
    try:
        paths = json.loads(message.image_paths_json or "[]")
    except (ValueError, TypeError):
        raise MediaInspectionError("media_reference_invalid") from None
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or len(paths) > 24 or any(not isinstance(p, str) for p in paths):
        raise MediaInspectionError("media_reference_invalid")
    if not paths and index == 0:
        return {"exists": False, "is_original": None, "size": None, "sha256": None}
    if index >= len(paths):
        raise MediaInspectionError("media_index_not_found")
    selected = paths[index]
    if len(selected) > 4096:
        raise MediaInspectionError("media_reference_invalid")
    result = await asyncio.to_thread(inspect_existing_media_bytes, selected)
    original = None
    if result["exists"]:
        try:
            parsed = json.loads(message.parsed_data_json or "{}")
        except (ValueError, TypeError):
            parsed = {}
        thumbnail = isinstance(parsed, dict) and (
            str(parsed.get("image_tier") or "").lower() == "thumbnail" or parsed.get("is_thumbnail") is True)
        declaration = await asyncio.to_thread(_archive_original_declaration, message, selected, index)
        if declaration is not None:
            digest, size = declaration
            if result["sha256"] != digest or result["size"] != size:
                raise MediaInspectionError("media_original_integrity_mismatch")
        original = False if thumbnail else True if declaration is not None else None
    return {"exists": result["exists"], "is_original": original,
            "size": result["size"], "sha256": result["sha256"]}


IMAGE_IDENTITY_TOKEN_RE = re.compile(r"(?i)^[0-9a-f]{12,64}$")


def message_image_identity_tokens(message: SourceMessage) -> set[str]:
    try:
        raw_paths = json.loads(message.image_paths_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        raw_paths = []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    if not isinstance(raw_paths, list):
        return set()

    tokens: set[str] = set()
    for raw_path in raw_paths:
        path_text = str(raw_path or "").strip()
        if not path_text:
            continue
        path = Path(path_text)
        for token in re.split(r"[_\\.-]+", path.stem):
            if IMAGE_IDENTITY_TOKEN_RE.fullmatch(token):
                tokens.add(token.lower())
        resolved = resolve_live_media_path([path_text])
        if resolved is None:
            continue
        try:
            tokens.add(hashlib.sha256(resolved.read_bytes()).hexdigest())
        except OSError:
            continue
    return tokens
