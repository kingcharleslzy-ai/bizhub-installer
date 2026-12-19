"""微信消息采集 API — 来源更正与原图流式读取."""

import base64
import asyncio
import hashlib
import json
import mimetypes
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import get_business_history_session
from ..schemas.wechat import (
    BusinessSourceCorrectionPreviewAction,
    BusinessSourceCorrectionPreviewOut,
    BusinessSourceCorrectionApplyAction,
    BusinessSourceCorrectionApplyOut,
)
from ..config import settings
from backend.modules.platform.agent_runtime.local_image_normalize_service import (
    convert_hevc_bytes_to_jpeg_bytes,
    maybe_convert_wxgf_base64_to_jpeg_base64,
)
from backend.kernel.runtime.cache_invalidation_service import invalidate_business_read_caches
from backend.modules.platform.evidence.public import media_delivery_policy
from backend.modules.platform.evidence.image_preview_cache_service import load_cached_preview, prepare_browser_preview, store_cached_preview
from backend.modules.platform.evidence.live_media_resolver import resolve_live_media_path_async
from ..kernel.runtime.public import DocumentKernelError, resolve_runtime_path, stable_runtime_data_root
from backend.modules.platform.source_ingress.public import message_store
from backend.modules.platform.source_ingress.message_image_local_cache_service import MESSAGE_IMAGE_CACHE_DIR
from backend.modules.platform.source_ingress.public import SourceMessage
from backend.modules.platform.source_ingress.wechat_workbench_service import (
    ensure_workbench_review,
    refresh_wechat_presentations_for_sources_safely,
)
from .auth import (
    current_authenticated_actor,
    require_media_auth_from_request,
)
from backend.modules.platform.agent_runtime.business_agent_source_correction_service import (
    BusinessAgentSourceCorrectionError,
    apply_source_correction,
    preview_source_correction,
)
from backend.modules.platform.agent_runtime.public import review_todo_store


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/wechat", tags=["wechat"])

# 独立 router：图片端点自行处理认证（Authorization header 或 HttpOnly cookie）
_security = HTTPBearer(auto_error=False)
_ORIGINAL_IMAGE_CACHE_CONTROL = "private, max-age=604800, immutable"
_REPO_ROOT = Path(__file__).resolve().parents[2]


image_router = APIRouter(prefix="/api/wechat", tags=["wechat"])


async def _check_media_request_auth(
    *,
    request: Request,
    cred: HTTPAuthorizationCredentials | None,
) -> None:
    await require_media_auth_from_request(
        request=request,
        cred=cred,
        required_permissions=("messages.review",),
    )


def _configured_media_roots() -> tuple[Path, ...]:
    runtime_data_root = stable_runtime_data_root(
        repo_root=_REPO_ROOT,
        live_media_cache_root=settings.live_media_cache_root,
    )
    raw_roots = (
        MESSAGE_IMAGE_CACHE_DIR,
        Path(settings.live_media_cache_root),
        Path(settings.wecom_archive_media_root),
        _REPO_ROOT / "data" / "manual_source_images",
        runtime_data_root / "manual_source_images",
        Path(settings.live_media_manifest_path).parent,
    )
    roots: list[Path] = []
    for raw_root in raw_roots:
        resolved = resolve_runtime_path(
            raw_root,
            repo_root=_REPO_ROOT,
            data_root=runtime_data_root,
        )
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _safe_media_path(raw_path: str | Path | None) -> Path | None:
    raw_text = str(raw_path or "").strip()
    if not raw_text:
        return None
    source = Path(raw_text).expanduser()
    if ".." in source.parts:
        return None
    if not source.is_absolute():
        source = resolve_runtime_path(
            source,
            repo_root=_REPO_ROOT,
            data_root=stable_runtime_data_root(
                repo_root=_REPO_ROOT,
                live_media_cache_root=settings.live_media_cache_root,
            ),
        )
    try:
        candidate = source.resolve()
    except OSError:
        return None
    for root in _configured_media_roots():
        if candidate == root or root in candidate.parents:
            return candidate
    return None


def _normalize_preview_image_bytes(img_b64: str, img_format: str | None) -> tuple[bytes, str]:
    raw = base64.b64decode(img_b64)
    normalized_format = (img_format or "").lower()
    if raw[:4] == b"wxgf":
        converted_b64 = maybe_convert_wxgf_base64_to_jpeg_base64(
            img_b64
        )
        return base64.b64decode(converted_b64), "image/jpeg"
    if normalized_format in {"hevc", "h265"}:
        return convert_hevc_bytes_to_jpeg_bytes(raw), "image/jpeg"
    if normalized_format == "png":
        return raw, "image/png"
    if normalized_format in {"jpg", "jpeg"}:
        return raw, "image/jpeg"
    return raw, f"image/{normalized_format}" if normalized_format else "image/jpeg"


def _streamable_image_media_type(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".png":
        return "image/png"
    if suffix == ".gif":
        return "image/gif"
    if suffix == ".webp":
        return "image/webp"
    return None


def _image_delivery_headers(media_type: str) -> dict[str, str]:
    # This endpoint already resolves/normalizes image format; a CAS/hash path
    # is storage identity, not the original image name. Preserve its cache contract.
    policy = media_delivery_policy(f"image{mimetypes.guess_extension(media_type) or ''}", media_type)
    return {key: value for key, value in policy.headers.items() if key != "Cache-Control"}


def _original_image_headers(*, is_thumbnail: bool, original: bool = True, media_type: str = "image/jpeg") -> dict[str, str]:
    return {
        **_image_delivery_headers(media_type),
        "Cache-Control": _ORIGINAL_IMAGE_CACHE_CONTROL,
        "X-Accel-Buffering": "no",
        "X-Image-Thumbnail": "true" if is_thumbnail else "false",
        "X-Image-Original": "true" if original else "false",
        "X-Image-Preview-Resized": "false",
        "X-Preview-Cache": "bypass",
    }


def _original_file_response(path: Path, *, is_thumbnail: bool) -> FileResponse | None:
    media_type = _streamable_image_media_type(path)
    if media_type is None:
        return None
    return FileResponse(path, media_type=media_type, headers=_original_image_headers(is_thumbnail=is_thumbnail, media_type=media_type))


def _message_image_is_thumbnail(message: SourceMessage, raw_path: str | None = None) -> bool:
    path_name = Path(str(raw_path or "")).name.lower()
    if path_name.endswith("_t.dat") or "_thumb" in path_name:
        return True
    if not message.parsed_data_json:
        return False
    try:
        parsed = json.loads(message.parsed_data_json)
    except (json.JSONDecodeError, ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    return str(parsed.get("image_tier") or "").lower() == "thumbnail" or bool(parsed.get("is_thumbnail"))


# 微信图片消息专用预览缓存命名空间。旧 "messages/<id>" 键不区分 index，
# 多图请求会互相覆盖成脏缓存，因此本路由不再读写旧命名空间。
_WECHAT_MESSAGE_IMAGE_PREVIEW_NAMESPACE = "wechat_message_images"


def _message_image_preview_cache_key(message_id: int, index: int, source_identity: str | None) -> str:
    # 键包含消息 ID、index 与来源路径身份；路径身份取哈希摘要，
    # 不把原始路径直接拼进缓存文件名，避免路径分隔符造成可遍历文件名。
    digest = hashlib.sha256((source_identity or "").encode("utf-8", "replace")).hexdigest()[:16]
    return f"{int(message_id)}_i{int(index)}_{digest}"


async def _path_exists_async(path: Path) -> bool:
    return await asyncio.to_thread(path.exists)


async def _read_path_bytes_async(path: Path) -> bytes:
    return await asyncio.to_thread(path.read_bytes)


async def _read_path_base64_async(path: Path) -> str:
    return base64.b64encode(await _read_path_bytes_async(path)).decode()


async def _open_source_correction_review(db: AsyncSession, message_id: int, record_type: str, reason: str) -> None:
    await ensure_workbench_review(
        db, message_id=message_id, suggested_type=record_type,
        suggested_data_json=json.dumps({"_review_reason": reason, "source_message_ids": [message_id]},
                                       ensure_ascii=False),
    )


@router.post(
    "/source-corrections/preview",
    response_model=BusinessSourceCorrectionPreviewOut,
)
async def preview_business_source_correction(
    action: BusinessSourceCorrectionPreviewAction,
    db: AsyncSession = Depends(get_business_history_session),
):
    """Preview a source correction and refer a native permission denial to the workbench."""

    try:
        result = await preview_source_correction(
            db,
            message_id=action.source_message_id,
            record_type=action.record_type,
            edited_payload=action.edited_payload,
            reviewer=current_authenticated_actor() or "admin",
        )
    except BusinessAgentSourceCorrectionError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except DocumentKernelError as exc:
        if exc.code != "migrated_document_permission_denied":
            raise
        await db.rollback()
        await _open_source_correction_review(db, action.source_message_id, action.record_type, exc.detail)
        raise HTTPException(400, detail=exc.detail) from exc
    return BusinessSourceCorrectionPreviewOut(**result)


@router.post(
    "/source-corrections/apply",
    response_model=BusinessSourceCorrectionApplyOut,
)
async def apply_business_source_correction(
    action: BusinessSourceCorrectionApplyAction,
    db: AsyncSession = Depends(get_business_history_session),
):
    """Consume one fresh preview token, then apply and read back the Owner."""

    try:
        result = await apply_source_correction(
            db,
            correction_token=action.correction_token,
            authenticated_actor=current_authenticated_actor() or "admin",
        )
    except BusinessAgentSourceCorrectionError as exc:
        await db.rollback()
        if exc.review_source is not None:
            message_id, record_type = exc.review_source
            await _open_source_correction_review(db, message_id, record_type, str(exc))
        raise HTTPException(409, detail=str(exc)) from exc
    await db.commit()
    invalidate_business_read_caches()
    await refresh_wechat_presentations_for_sources_safely(
        db,
        source_ids=[int(result.get("source_message_id") or 0)],
    )
    return BusinessSourceCorrectionApplyOut(**result)


@image_router.get("/messages/{message_id}/image", summary="获取图片消息的原图")
async def get_message_image(
    message_id: int,
    thumbnail: bool = Query(False, description="是否返回缩略图"),
    original: bool = Query(False, description="是否返回未缩放原始媒体"),
    index: int = Query(0, ge=0, description="多图消息中的图片序号，从 0 开始"),
    request: Request = None,
    cred: HTTPAuthorizationCredentials | None = Depends(_security),
):
    """返回图片二进制内容，可直接用于 <img src>。

    认证：必须提供 Authorization header 或同站 HttpOnly cookie。
    """
    original_requested = original is True

    await _check_media_request_auth(request=request, cred=cred)

    # --- 查消息口 ---
    msg = await message_store.get_message(message_id)
    if not msg:
        raise HTTPException(404, "消息不存在")
    if msg.msg_type != "image":
        raise HTTPException(400, "该消息不是图片消息")

    # --- 先解析图片路径并校验 index，再读缓存 ---
    path_candidates: list[str] = []
    if msg.image_paths_json:
        try:
            paths = json.loads(msg.image_paths_json)
        except (json.JSONDecodeError, ValueError):
            paths = []
        if isinstance(paths, str):
            paths = [paths]
        path_candidates = [str(item) for item in paths if str(item or "").strip()] if isinstance(paths, list) else []

    if path_candidates:
        if index >= len(path_candidates):
            raise HTTPException(404, "图片序号不存在")
    elif index > 0:
        # 无有效图片路径的消息只有 index=0 的恢复路径；非零索引直接 404，
        # 不得进入消息级、审核或 smart-image 回退（会返回索引 0 的图片）。
        raise HTTPException(404, "图片序号不存在")

    multi_image = len(path_candidates) > 1
    selected_raw_path = path_candidates[index] if path_candidates else None
    if multi_image:
        # 多图请求（含 index=0）只绑定选中条目；选中路径不可用时不得
        # 回退到消息级、审核或 smart-image 的其他图片（会串图）。
        path_candidates = [selected_raw_path]

    preview_cache_key = _message_image_preview_cache_key(message_id, index, selected_raw_path)
    cached = None if original_requested else load_cached_preview(_WECHAT_MESSAGE_IMAGE_PREVIEW_NAMESPACE, preview_cache_key)
    if cached is not None:
        content, media_type = cached
        return Response(
            content=content,
            media_type=media_type,
            headers={
                **_image_delivery_headers(media_type),
                "Cache-Control": "private, max-age=3600",
                "X-Image-Thumbnail": "true" if _message_image_is_thumbnail(msg, selected_raw_path) else "false",
                "X-Image-Original": "false",
                "X-Preview-Cache": "hit",
            },
        )

    # --- 获取图片 ---
    img_b64 = None
    is_thumbnail = False
    img_format = "jpeg"

    # 策略1：本机已缓存原图（多图已收敛为选中条目）
    if path_candidates:
        for raw_path in path_candidates:
            path = _safe_media_path(raw_path)
            if path is None:
                continue
            if await _path_exists_async(path):
                is_thumbnail = _message_image_is_thumbnail(msg, raw_path)
                if original_requested:
                    stream_response = _original_file_response(path, is_thumbnail=is_thumbnail)
                    if stream_response is not None:
                        return stream_response
                img_b64 = await _read_path_base64_async(path)
                img_format = path.suffix.lstrip(".").lower() or "jpeg"
                break
        if not img_b64 and path_candidates:
            live_media_path = await resolve_live_media_path_async(path_candidates)
            live_media_path = _safe_media_path(live_media_path)
            if live_media_path is not None and await _path_exists_async(live_media_path):
                is_thumbnail = any(_message_image_is_thumbnail(msg, raw_path) for raw_path in path_candidates)
                if original_requested:
                    stream_response = _original_file_response(live_media_path, is_thumbnail=is_thumbnail)
                    if stream_response is not None:
                        return stream_response
                img_b64 = await _read_path_base64_async(live_media_path)
                img_format = live_media_path.suffix.lstrip(".").lower() or "jpeg"

    if multi_image and not img_b64:
        # 多图选中条目（含 live-media 回退）不可用：直接 404，
        # 不进入消息级 parsed_data 或审核回退。
        raise HTTPException(404, "图片获取失败")

    # 策略2：synthetic / review payload 里的 local_path
    if not img_b64 and msg.parsed_data_json:
        try:
            parsed = json.loads(msg.parsed_data_json)
        except (json.JSONDecodeError, ValueError, TypeError):
            parsed = {}
        local_path = parsed.get("local_path")
        if local_path:
            path = _safe_media_path(str(local_path))
            if path is not None and await _path_exists_async(path):
                if original_requested:
                    stream_response = _original_file_response(path, is_thumbnail=False)
                    if stream_response is not None:
                        return stream_response
                img_b64 = await _read_path_base64_async(path)
                img_format = path.suffix.lstrip(".").lower() or "jpeg"

    if not img_b64:
        latest_review = await review_todo_store.latest_review("wechat", source_ids=[message_id])
        if latest_review:
            for raw_json in (latest_review.final_data_json, latest_review.suggested_data_json):
                if not raw_json:
                    continue
                try:
                    parsed = json.loads(raw_json)
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
                local_path = parsed.get("local_path")
                if not local_path:
                    continue
                path = _safe_media_path(str(local_path))
                if path is None:
                    continue
                if await _path_exists_async(path):
                    if original_requested:
                        stream_response = _original_file_response(path, is_thumbnail=False)
                        if stream_response is not None:
                            return stream_response
                    img_b64 = await _read_path_base64_async(path)
                    img_format = path.suffix.lstrip(".").lower() or "jpeg"
                    break

    if not img_b64:
        raise HTTPException(404, "图片获取失败")

    # --- 返回二进制图片 ---
    img_bytes, media_type = _normalize_preview_image_bytes(img_b64, img_format)
    if original_requested:
        return Response(
            content=img_bytes,
            media_type=media_type,
            headers=_original_image_headers(is_thumbnail=is_thumbnail, media_type=media_type),
        )

    img_bytes, media_type, resized_preview = prepare_browser_preview(img_bytes, media_type)

    store_cached_preview(_WECHAT_MESSAGE_IMAGE_PREVIEW_NAMESPACE, preview_cache_key, img_bytes, media_type)
    return Response(
        content=img_bytes,
        media_type=media_type,
        headers={
            **_image_delivery_headers(media_type),
            "Cache-Control": "private, max-age=3600",
            "X-Image-Thumbnail": "true" if is_thumbnail else "false",
            "X-Image-Original": "false",
            "X-Image-Preview-Resized": "true" if resized_preview else "false",
            "X-Preview-Cache": "miss",
        },
    )
