from __future__ import annotations

import asyncio
import json
import logging
import hashlib
import os
import stat
import subprocess
import time
import uuid
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator

from backend.config import settings
from backend.kernel.runtime.public import (
    repository_root,
    stable_runtime_data_root,
)


logger = logging.getLogger(__name__)
_REPO_ROOT = repository_root()

MAX_MEDIA_INSPECTION_BYTES = 32 * 1024 * 1024


class MediaInspectionError(ValueError):
    """A bounded metadata read failed; messages never contain filesystem paths."""


def _normalize_source_path(value: str | None) -> str:
    return str(value or "").strip().replace("/", "\\").lower()


def _safe_cache_path(*, cache_root: Path, cos_key: str) -> Path | None:
    normalized_key = str(cos_key or "").strip().replace("\\", "/").lstrip("/")
    if not normalized_key.startswith("bizhub/live-media/"):
        return None
    parts = PurePosixPath(normalized_key).parts
    if any(part in {"", ".", ".."} for part in parts):
        return None
    relative_parts = parts[2:]
    if not relative_parts:
        return None
    return cache_root.joinpath(*relative_parts)


def _configured_direct_media_root_aliases() -> tuple[Path, ...]:
    runtime_data_root = stable_runtime_data_root(
        repo_root=_REPO_ROOT,
        live_media_cache_root=settings.live_media_cache_root,
    )
    raw_roots = (
        _REPO_ROOT / "data" / "message_image_cache",
        Path(settings.live_media_cache_root),
        Path(settings.wecom_archive_media_root),
        _REPO_ROOT / "data" / "manual_source_images",
        runtime_data_root / "manual_source_images",
        Path(settings.live_media_manifest_path).parent,
    )
    roots: list[Path] = []
    for raw_root in raw_roots:
        raw_root = raw_root.expanduser()
        # Keep trusted configuration aliases so a configured data-root symlink
        # is allowed, while links *inside* that root can still be refused.
        parts = raw_root.parts
        resolved = (runtime_data_root.joinpath(*parts[1:])
                    if not raw_root.is_absolute() and parts and parts[0] == "data"
                    else raw_root if raw_root.is_absolute() else _REPO_ROOT / raw_root)
        resolved = resolved.absolute()
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _configured_direct_media_roots() -> tuple[Path, ...]:
    return tuple(dict.fromkeys(root.resolve() for root in _configured_direct_media_root_aliases()))


def _existing_inspection_candidates(raw_path: str) -> Iterator[Path]:
    """Only local paths and already-cached manifest objects; never fetch media."""
    if not raw_path or "\x00" in raw_path or any(
        ".." in path.parts for path in (PurePosixPath(raw_path), PureWindowsPath(raw_path))
    ):
        raise MediaInspectionError("media_path_rejected")
    source = Path(raw_path).expanduser()
    if not PureWindowsPath(raw_path).drive:
        if not source.is_absolute():
            data_root = stable_runtime_data_root(
                repo_root=_REPO_ROOT, live_media_cache_root=settings.live_media_cache_root)
            source = (data_root.joinpath(*source.parts[1:]) if source.parts[:1] == ("data",)
                      else _REPO_ROOT / source)
        yield source.absolute()
    # The normal resolver can download or unlink. Read only its existing
    # mapping format, fresh and bounded, without invoking that execution path.
    manifest_path = Path(settings.live_media_manifest_path)
    try:
        fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise MediaInspectionError("media_manifest_not_regular_file")
            if info.st_size > 8 * 1024 * 1024:
                raise MediaInspectionError("media_manifest_too_large")
            raw = stream.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise MediaInspectionError("media_manifest_too_large")
        payload = json.loads(raw)
    except FileNotFoundError:
        payload = {}
    except (OSError, ValueError) as exc:
        if isinstance(exc, MediaInspectionError):
            raise
        raise MediaInspectionError("media_manifest_unreadable") from None
    items = payload.get("items", []) if isinstance(payload, dict) else []
    if not isinstance(items, list) or len(items) > 20000:
        raise MediaInspectionError("media_manifest_invalid")
    matched = [item for item in items if isinstance(item, dict)
               and _normalize_source_path(item.get("source_path")) == _normalize_source_path(raw_path)]
    if len(matched) > 1:
        raise MediaInspectionError("media_manifest_ambiguous")
    if matched:
        mapped = _safe_cache_path(cache_root=Path(settings.live_media_cache_root),
                                  cos_key=matched[0].get("target_cos_key"))
        if mapped is None:
            raise MediaInspectionError("media_manifest_invalid")
        yield mapped.absolute()


def inspect_existing_media_bytes(raw_path: str) -> dict[str, Any]:
    """Hash one existing selected file through no-follow directory descriptors.

    Paths come from the source Owner, never from an MCP path argument. This
    proves only current bytes, not whether they are original media.
    """
    roots = _configured_direct_media_root_aliases()
    roots = tuple(dict.fromkeys((*roots, *(root.resolve() for root in roots))))
    allowed = False
    for candidate in _existing_inspection_candidates(raw_path):
        root = next((root for root in roots if root in candidate.parents), None)
        if root is None:
            continue
        allowed = True
        descriptors: list[int] = []
        try:
            # Root aliases are trusted configuration; all descendants are
            # opened relative to a held fd, rejecting links and FIFO/devices.
            descriptors.append(os.open(root.resolve(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
            parts = candidate.relative_to(root).parts
            for part in parts[:-1]:
                descriptors.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                           dir_fd=descriptors[-1]))
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=descriptors[-1])
            descriptors.append(fd)
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise MediaInspectionError("media_not_regular_file")
            if before.st_size > MAX_MEDIA_INSPECTION_BYTES:
                raise MediaInspectionError("media_too_large")
            digest, size, deadline = hashlib.sha256(), 0, time.monotonic() + 5
            while chunk := os.read(fd, 1024 * 1024):
                size += len(chunk)
                if size > MAX_MEDIA_INSPECTION_BYTES:
                    raise MediaInspectionError("media_too_large")
                if time.monotonic() > deadline:
                    raise MediaInspectionError("media_read_timeout")
                digest.update(chunk)
            after = os.fstat(fd)
            signature = lambda value: (value.st_dev, value.st_ino, value.st_size,
                                        value.st_mtime_ns, value.st_ctime_ns)
            if size != before.st_size or signature(before) != signature(after):
                raise MediaInspectionError("media_changed_during_read")
            return {"exists": True, "size": size, "sha256": digest.hexdigest()}
        except FileNotFoundError:
            continue
        except OSError:
            raise MediaInspectionError("media_path_unreadable_or_rejected") from None
        finally:
            for fd in reversed(descriptors):
                os.close(fd)
    if not allowed and not PureWindowsPath(raw_path).drive:
        raise MediaInspectionError("media_path_rejected")
    return {"exists": False, "size": None, "sha256": None}


def _resolve_direct_media_path(raw_path: str) -> Path | None:
    """Resolve a current live-archive path without widening filesystem access."""

    source = Path(str(raw_path or "").strip()).expanduser()
    if not source.is_absolute() or ".." in source.parts:
        return None
    try:
        candidate = source.resolve()
    except OSError:
        return None
    if not candidate.is_file():
        return None
    return next((candidate for root in _configured_direct_media_roots() if candidate == root or root in candidate.parents), None)


@lru_cache(maxsize=1)
def _load_manifest(path_text: str) -> dict[str, dict[str, Any]]:
    path = Path(path_text)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("failed to load live media manifest %s: %s", path, exc)
        return {}
    items = payload.get("items")
    if not isinstance(items, list):
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        source_path = _normalize_source_path(str(item.get("source_path") or ""))
        target_key = str(item.get("target_cos_key") or "").strip()
        if not source_path or not target_key:
            continue
        mapping[source_path] = item
    return mapping


def _download_cos_object(*, cos_key: str, target_path: Path, expected_size: int | None) -> bool:
    coscmd = Path(settings.live_media_coscmd_path)
    if not coscmd.exists():
        logger.warning("live media coscmd missing: %s", coscmd)
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    command = [str(coscmd), "download", "-f", "-y", cos_key, str(tmp_path)]
    try:
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("failed to download live media %s: %s", cos_key, exc)
        if tmp_path.exists():
            tmp_path.unlink()
        return False
    if expected_size is not None and tmp_path.stat().st_size != expected_size:
        logger.warning(
            "live media download size mismatch for %s: expected=%s actual=%s",
            cos_key,
            expected_size,
            tmp_path.stat().st_size,
        )
        tmp_path.unlink()
        return False
    tmp_path.replace(target_path)
    return True


def resolve_live_media_path(source_paths: list[str]) -> Path | None:
    """Resolve current archive paths first, then legacy paths through the COS manifest."""

    for raw_path in source_paths:
        direct_path = _resolve_direct_media_path(raw_path)
        if direct_path is not None:
            return direct_path

    manifest = _load_manifest(settings.live_media_manifest_path)
    if not manifest:
        return None
    cache_root = Path(settings.live_media_cache_root)
    for raw_path in source_paths:
        item = manifest.get(_normalize_source_path(raw_path))
        if not item:
            continue
        cos_key = str(item.get("target_cos_key") or "").strip()
        target_path = _safe_cache_path(cache_root=cache_root, cos_key=cos_key)
        if target_path is None:
            continue
        expected_size = item.get("size")
        expected_size_int = int(expected_size) if isinstance(expected_size, int) or str(expected_size).isdigit() else None
        if target_path.exists():
            if expected_size_int is None or target_path.stat().st_size == expected_size_int:
                return target_path
            logger.warning("live media cache size mismatch, redownloading: %s", target_path)
            target_path.unlink()
        if _download_cos_object(cos_key=cos_key, target_path=target_path, expected_size=expected_size_int):
            return target_path
    return None


async def resolve_live_media_path_async(source_paths: list[str]) -> Path | None:
    """Async-safe wrapper for COS manifest lookup and possible coscmd download."""

    return await asyncio.to_thread(resolve_live_media_path, source_paths)
