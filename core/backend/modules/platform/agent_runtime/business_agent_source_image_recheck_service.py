"""Fresh blind read of one exact field from an original WeChat image source."""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from .original_source_read import SourceMessage, list_source_messages, load_source_message
from .business_agent_manual_review import (
    BusinessAgentManualReviewError,
    manual_wechat_agent_name,
)
from .business_agent_semantic_group_runtime import (
    _resolved_media,
    build_semantic_group_manifest,
    semantic_group_model_config,
    snapshot_semantic_source_message,
)
from .business_agent_semantic_visual import (
    party_alias_canonical_map_for_visual,
    semantic_visual_model_config,
)
from .business_agent_source_manifest import source_catalog_from_manifest
from .agent_model_routing import routed_visual_model_config
from .business_agent_visual_views import create_role_verification_views
from .business_agent_visual_verifier import (
    BusinessAgentVisualVerificationError,
    normalize_field_path,
    verify_business_agent_visual_fields,
)
from .public import binding_for_agent
from .source_cluster_store import get_clusters, list_members


SOURCE_IMAGE_RECHECK_VERSION = "business_agent_source_image_recheck.v1"
SOURCE_METADATA_VERSION = "business_agent_source_metadata.v1"
_INDEXED_FIELD_RE = re.compile(
    r"^(?P<prefix>[A-Za-z_][A-Za-z0-9_]*)\[(?P<index>\d+)\]\.(?P<leaf>[A-Za-z_][A-Za-z0-9_]*)$"
)
_SAFE_SUBJECT_RE = re.compile(r"^[\w.\-:/]{1,120}$", re.UNICODE)


def normalize_source_recheck_target(field: Any, item_index: Any) -> tuple[str, int | None]:
    """Canonicalize a scalar or one exact collection slot; never infer a row."""
    raw = str(field or "").strip()
    indexed = _INDEXED_FIELD_RE.fullmatch(raw)
    if indexed:
        embedded_index = int(indexed["index"])
        if item_index is not None and item_index != embedded_index:
            raise ValueError("source_image_recheck_item_index_conflict")
        if item_index is None:
            item_index = embedded_index
    elif not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]*(?:\[\]\.[A-Za-z_][A-Za-z0-9_]*|(?:\.[A-Za-z_][A-Za-z0-9_]*)*)",
        raw,
    ):
        raise ValueError("source_image_recheck_target_invalid")
    if item_index is not None and (
        isinstance(item_index, bool) or not isinstance(item_index, int) or not 0 <= item_index <= 500
    ):
        raise ValueError("source_image_recheck_item_index_invalid")
    return normalize_field_path(raw), item_index
_SAFE_GROWTH_STAGE_LOCATORS = frozenset(
    {"化料", "搅拌", "二次搅拌", "封炉", "饱和点", "执行降温", "下种", "生长", "停炉", "提炉"}
)


class BusinessAgentSourceImageRecheckError(RuntimeError):
    pass


def source_image_recheck_time_limit_seconds() -> int:
    """核一处原图最长要多久：一次主读加最多一次局部重读，每次按读单模型的单次时限（不低于 30 秒）和重试次数。

    线上转发按这个数等，不另写一个数：原来转发写死 180 秒，模型单次却允许 360 秒，模型还没答完转发就先断了。"""
    per_call = max(30, int(settings.business_agent_semantic_request_timeout_seconds))
    attempts = max(1, int(settings.business_agent_semantic_transport_max_attempts))
    return 2 * per_call * attempts


def _adapter_for_agent(agent_name: str):
    binding = binding_for_agent(agent_name)
    return binding.adapter if binding is not None else None


def _independent_visual_locator(
    *,
    record_type: str,
    field: str,
    subject_ref: str,
) -> str:
    """Return only registered row labels that cannot reveal the disputed value."""

    if (
        record_type == "growth_daily_log"
        and field == "entries[].furnace_nos"
        and subject_ref in _SAFE_GROWTH_STAGE_LOCATORS
    ):
        return subject_ref
    return ""


def _is_single_finite_number(value: Any) -> bool:
    """One complete finite number only: no bool, list, dict, units or multi-value text."""

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            return math.isfinite(float(value.strip()))
        except ValueError:
            return False
    return False


def _target_region_hint(*, field: str, visual_locator: str, item_index: int | None) -> str:
    leaf = field.rsplit(".", 1)[-1].replace("[]", "")
    if visual_locator:
        return f"原图中 {visual_locator} 行的 {leaf} 字段"
    if item_index is not None:
        return f"原图中从0开始的结构位置 {item_index} 对应标签或明细行的 {leaf} 字段"
    return f"原图中唯一可见的 {leaf} 字段"


async def read_source_metadata(db: AsyncSession, *, message_id: int) -> dict[str, Any]:
    """Read one source by primary key through the same canonical media resolver.

    No SQL, candidate catalog, field aliases or caller-supplied source attributes
    can participate in this attestation. Incomplete media cannot exempt a source.
    """
    if message_id <= 0:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_message_id_invalid")
    message = await load_source_message(db, message_id)
    if message is None:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_message_not_found")
    complete = True
    try:
        raw_paths = json.loads(message.image_paths_json or "[]")
        parsed = json.loads(message.parsed_data_json or "{}")
        complete = isinstance(raw_paths, (list, str)) and isinstance(parsed, dict)
    except (TypeError, ValueError):
        complete, raw_paths, parsed = False, None, {}
    with tempfile.TemporaryDirectory(prefix="bizhub-source-metadata-") as raw_dir:
        media = await _resolved_media(
            snapshot_semantic_source_message(message), role="source",
            visual_view_dir=Path(raw_dir), include_derived_views=False,
        )
    hashes: list[str] = []
    for item in media:
        try:
            if item.get("status_hint") or not item.get("path"):
                complete = False
                continue
            hashes.append(hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest())
        except OSError:
            complete = False
    kind = str(message.msg_type or "").strip().lower()
    # Storage paths and parsed projections can change during replay without
    # changing the source. Bind visual evidence to message content and bytes.
    identity = {
        "message_id": message.id, "source_message_id": message.source_message_id,
        "msg_type": kind, "content": message.content,
        "image_sha256": hashes,
    }
    version = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {
        "schema_version": SOURCE_METADATA_VERSION,
        "status": "read",
        "source_message_id": message_id,
        "source_ref": f"wechat:{message_id}",
        "source_version": version,
        "msg_type": kind,
        "has_media": bool(media or raw_paths or not complete or kind in {"image", "mixed"}),
        "media_complete": complete,
        "source_image_sha256": hashes,
        "evidence_ref": f"bizhub://source-metadata/wechat/{message_id}?version={version}",
        **({"companion_image_message_ids": await _companion_image_message_ids(db, message_id)}
           if kind not in {"image", "mixed"} else {}),
    }


async def _companion_image_message_ids(db: AsyncSession, message_id: int) -> list[int]:
    """文字来源同一组（SourceCluster）里配的图：记录挂在文字上时，原图在这几条消息里。"""

    # 原来按清单里带这条来源去搜：来源在清单的部分里出现，就是这一批的成员，按成员反查所在批次（走索引）。
    cluster_ids = {member.cluster_id for member in await list_members(source_refs=[f"wechat:{int(message_id)}"])}
    rows = [cluster.manifest_json for cluster in (await get_clusters(cluster_ids, blobs=("manifest_json",))).values()]
    found: set[int] = set()
    for raw in rows:
        try:
            parts = json.loads(raw or "{}").get("parts") or []
        except (TypeError, ValueError):
            continue
        if not any(part.get("source_ref") == f"wechat:{message_id}" for part in parts if isinstance(part, dict)):
            continue
        for part in parts:
            ref = str(part.get("source_ref") or "") if isinstance(part, dict) else ""
            if part.get("kind") == "image" and ref.startswith("wechat:") and ref[7:].isdigit():
                found.add(int(ref[7:]))
    found.discard(int(message_id))
    return sorted(found)


async def recheck_source_image_fact(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    field: str,
    subject_ref: str = "",
    item_index: int | None = None,
    source_text_only: bool = False,
) -> dict[str, Any]:
    """Blind-read a field without sending stored OCR or formal candidate values."""

    if message_id <= 0:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_message_id_invalid")
    normalized_record_type = str(record_type or "").strip()
    if source_text_only:
        if field or subject_ref or item_index is not None:
            raise BusinessAgentSourceImageRecheckError("source_text_read_does_not_accept_owner_field_or_row")
        normalized_field = "source_text"
    else:
        try:
            normalized_field, item_index = normalize_source_recheck_target(field, item_index)
        except ValueError as exc:
            raise BusinessAgentSourceImageRecheckError(str(exc)) from exc
    normalized_subject = str(subject_ref or "").strip()
    if not normalized_record_type:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_target_invalid")
    if normalized_subject and not _SAFE_SUBJECT_RE.fullmatch(normalized_subject):
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_subject_invalid")
    visual_locator = _independent_visual_locator(
        record_type=normalized_record_type,
        field=normalized_field,
        subject_ref=normalized_subject,
    )
    # A collection field addresses exactly one row: either a registered safe
    # row label or a structural item_index. A disputed candidate subject id is
    # not a locator, so without one of these the whole-image read would be a
    # blind guess over every row and must not reach the model at all.
    if "[]" in normalized_field and not visual_locator and item_index is None:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_locator_required")

    source_metadata = await read_source_metadata(db, message_id=message_id)
    if not source_metadata["media_complete"]:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_media_unavailable")
    message = await load_source_message(db, message_id)
    if message is None:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_message_not_found")
    if str(message.msg_type or "").strip().casefold() not in {"image", "mixed"}:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_source_not_image")
    try:
        agent_name = manual_wechat_agent_name(
            record_type=normalized_record_type,
            group_name=str(message.group_name or ""),
        )
    except BusinessAgentManualReviewError as exc:
        raise BusinessAgentSourceImageRecheckError(str(exc)) from exc
    adapter = _adapter_for_agent(agent_name)
    if adapter is None:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_agent_unsupported")

    business_date = (
        message.wechat_timestamp.date().isoformat()
        if message.wechat_timestamp is not None
        else "unknown"
    )
    source_ref = f"wechat:{message_id}"
    with tempfile.TemporaryDirectory(prefix="bizhub-source-image-recheck-") as raw_dir:
        view_dir = Path(raw_dir)
        manifest = await build_semantic_group_manifest(
            [snapshot_semantic_source_message(message)],
            adapter=adapter,
            business_date=business_date,
            visual_view_dir=view_dir,
            include_derived_views=False,
        )
        source_catalog = source_catalog_from_manifest(manifest)
        source = source_catalog.get(source_ref) or {}
        image_paths = [
            Path(str(value))
            for value in (source.get("image_paths") or [])
            if str(value or "").strip()
        ]
        image_paths = [path for path in image_paths if path.is_file()]
        if not image_paths:
            raise BusinessAgentSourceImageRecheckError("source_image_recheck_media_unavailable")
        source_sha256 = [hashlib.sha256(path.read_bytes()).hexdigest() for path in image_paths]
        # A focused recheck carries item_index separately from the [] field.
        # It has no total label count. Reuse complete original-image windows
        # so small label strokes are not read only from the overview thumbnail.
        if item_index is not None and normalized_field.rsplit(".", 1)[-1] in {
            "crystal_id", "weight_g",
        }:
            source["image_views"] = create_role_verification_views(
                role=adapter.role,
                source_path=image_paths[0],
                output_dir=view_dir / "label-windows",
                output_stem=f"source-{message_id}",
                max_crops=2,
                complete_label_manifest=True,
            )
        target_ref = (
            f"source-recheck:{message_id}:{normalized_field}:"
            f"{item_index if item_index is not None else 'only'}"
        )
        observation = {
            "observations": [],
            "extraction_targets": [
                {
                    "target_ref": target_ref,
                    "target_kind": "extract_missing",
                    "source_ref": source_ref,
                    "field": normalized_field,
                    "semantic_field": normalized_field.rsplit(".", 1)[-1],
                    "item_ref": visual_locator or None,
                    "item_index": item_index,
                    "record_type": normalized_record_type,
                    "record_context": {},
                    "source_text_only": source_text_only,
                    "page_role": "exact original WeChat business image",
                    "region_hint": _target_region_hint(
                        field=normalized_field,
                        visual_locator=visual_locator,
                        item_index=item_index,
                    ),
                }
            ],
        }
        try:
            visual = await verify_business_agent_visual_fields(
                agent_name=agent_name,
                observation=observation,
                source_catalog=source_catalog,
                model_config=routed_visual_model_config(semantic_visual_model_config(
                    semantic_group_model_config(adapter),
                    route="primary",
                )),
                request_id=f"source-image-recheck-{message_id}",
                source_role=adapter.role,
                visual_view_dir=view_dir / "targeted",
                party_alias_canonical_map=(
                    await party_alias_canonical_map_for_visual(db)
                ),
            )
        except BusinessAgentVisualVerificationError as exc:
            raise BusinessAgentSourceImageRecheckError(
                f"source_image_recheck_visual_failed:{exc.category}:{exc}"
            ) from exc

    if visual.technical_failures:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_visual_failed:technical_failure")
    if not visual.performed or not visual.blind_reads or visual.model_call_count < 1:
        raise BusinessAgentSourceImageRecheckError("source_image_recheck_not_performed")

    reads = [dict(item) for item in visual.blind_reads]
    current_metadata = await read_source_metadata(db, message_id=message_id)
    same_source = (
        source_metadata["source_version"] == current_metadata["source_version"]
        and source_metadata["media_complete"]
        and source_sha256 == source_metadata["source_image_sha256"]
    )
    # Verified means exactly one readable read that answers this one target.
    # A multi-row response, a read for another target/field/source, or a
    # weight_g value that is not one complete finite number proves nothing
    # about the disputed item and must stay unverified (blind_reads kept).
    single_read = reads[0] if len(reads) == 1 else {}
    verified = bool(
        same_source and visual.performed and len(reads) == 1
        and not visual.risks and not visual.technical_failures
        and single_read.get("readability") == "readable"
        and single_read.get("read_value") not in (None, "", [])
        and single_read.get("target_ref") == target_ref
        and single_read.get("source_ref") == source_ref
        and single_read.get("field") == normalized_field
        and (
            normalized_field.rsplit(".", 1)[-1].replace("[]", "") != "weight_g"
            or _is_single_finite_number(single_read.get("read_value"))
        )
    )
    status = "stale_source" if not same_source else "verified" if verified else "unreadable"
    evidence_ref = (
        f"bizhub://source-image-recheck/wechat/{message_id}"
        f"?field={normalized_field}&sha256={source_sha256[0]}"
    )
    claim = {
        "source_message_id": message_id,
        "record_type": normalized_record_type,
        "field": normalized_field,
        # Only a registered safe row label may be echoed as proof; a caller
        # subject that was not accepted as a locator is dropped so it can
        # never read back as if the image had confirmed that candidate id.
        "subject_ref": visual_locator or None,
        "item_index": item_index,
        "source_version": source_metadata["source_version"],
        "status": status,
        "read_values": [
            value if isinstance(value := item["read_value"], str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for item in reads
        ] if verified else [],
        "evidence_ref": evidence_ref,
    }
    return {
        "schema_version": SOURCE_IMAGE_RECHECK_VERSION,
        **({"read_mode": "source_text", "owner_field_mapping": {}} if source_text_only else {}),
        "status": status,
        "source_ref": source_ref,
        "source_message_id": message_id,
        "record_type": normalized_record_type,
        "field": normalized_field,
        "subject_ref": visual_locator or None,
        "item_index": item_index,
        "source_image_sha256": source_sha256,
        "source_metadata": current_metadata,
        "verification_claim": claim,
        "blind_reads": reads,
        "risks": [dict(item) for item in visual.risks],
        "technical_failures": [dict(item) for item in visual.technical_failures],
        "model_routes": [dict(item) for item in visual.model_routes],
        "model_call_count": int(visual.model_call_count),
        "evidence_ref": evidence_ref,
        "stored_ocr_values_used_as_visual_truth": False,
        "candidate_subject_used_as_visual_truth": False,
        "business_fact_write_enabled": False,
    }


SOURCE_IMAGE_BATCH_VERSION = "business_agent_source_image_batch.v1"
SOURCE_IMAGE_BATCH_MAX_NEIGHBORS = 20
SOURCE_IMAGE_BATCH_MAX_IMAGES = 30
_BATCH_IMAGE_MAX_DIMENSION = 2048


def _model_view_jpeg(path: Path) -> bytes:
    """Return a whole-page JPEG, using the existing archive decoder if needed."""

    from io import BytesIO

    from PIL import Image, ImageOps, UnidentifiedImageError

    from .local_image_normalize_service import prepare_agent_image_local_path

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except ImportError:
        pass
    try:
        raw_image = Image.open(path)
    except UnidentifiedImageError:
        with tempfile.TemporaryDirectory() as directory:
            converted = prepare_agent_image_local_path(path, output_dir=directory, output_stem="source")
            if not converted or Path(converted) == path:
                raise
            with Image.open(converted) as decoded:
                raw_image = decoded.copy()
    with raw_image:
        image = ImageOps.exif_transpose(raw_image)
        image.thumbnail((_BATCH_IMAGE_MAX_DIMENSION, _BATCH_IMAGE_MAX_DIMENSION))
        if image.mode != "RGB":
            image = image.convert("RGB")
        output = BytesIO()
        image.save(output, format="JPEG", quality=85)
        return output.getvalue()


SOURCE_IMAGE_BATCH_NEIGHBOR_WINDOW = timedelta(days=30)


async def _neighbour_message_ids(
    db: AsyncSession, anchor: SourceMessage, *, before: int, after: int,
) -> tuple[list[int], list[int]]:
    """同群里排在这条之前、之后的各几条（按消息时间、消息号；前后各看 30 天，没时间的消息不算）。"""

    def key(message: SourceMessage) -> tuple[Any, int]:
        return (message.occurred_at, int(message.id))

    anchor_time = anchor.occurred_at
    if anchor_time is None:
        return [], []
    pool = [
        message
        for message in await list_source_messages(
            db, groups=(anchor.group_name,),
            since=anchor_time - SOURCE_IMAGE_BATCH_NEIGHBOR_WINDOW,
            until=anchor_time + SOURCE_IMAGE_BATCH_NEIGHBOR_WINDOW,
        )
        if int(message.id) != int(anchor.id)
    ]
    anchor_key = key(anchor)
    earlier = sorted((m for m in pool if key(m) < anchor_key), key=key)
    later = sorted((m for m in pool if key(m) > anchor_key), key=key)
    return [int(m.id) for m in earlier[len(earlier) - before:]] if before else [], [int(m.id) for m in later[:after]]


async def read_source_image_batch(
    db: AsyncSession, *, message_id: int, before: int = 8, after: int = 8,
    file_issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One source message plus its neighbours in the same business group, with their original images.

    Images are returned as in-memory base64 JPEG for the calling model to look at
    itself; converted files use temporary storage only. Internal callers can
    collect file diagnostics separately from the model response.
    Only the company's own archived business-group messages (wechat_messages)
    are readable, and only through the canonical live media resolver.
    """

    import asyncio
    import base64

    if type(message_id) is not int or message_id <= 0:
        raise BusinessAgentSourceImageRecheckError("source_image_batch_message_id_invalid")
    for value in (before, after):
        if type(value) is not int or not 0 <= value <= SOURCE_IMAGE_BATCH_MAX_NEIGHBORS:
            raise BusinessAgentSourceImageRecheckError("source_image_batch_window_invalid")
    anchor = await load_source_message(db, message_id)
    if anchor is None:
        raise BusinessAgentSourceImageRecheckError("source_image_batch_message_not_found")
    earlier, later = await _neighbour_message_ids(db, anchor, before=before, after=after)
    ids = [*earlier, anchor.id, *later]
    # Anchor first, then outwards, so the image budget always covers the item itself.
    priority = sorted(ids, key=lambda value: (value != anchor.id, abs(ids.index(value) - ids.index(anchor.id))))
    budget = SOURCE_IMAGE_BATCH_MAX_IMAGES
    images_by_message: dict[int, list[dict[str, Any]]] = {}
    notes_by_message: dict[int, str] = {}
    messages: dict[int, SourceMessage] = {}
    for current_id in priority:
        message = anchor if current_id == anchor.id else await load_source_message(db, current_id)
        if message is None:
            continue
        messages[current_id] = message
        if str(message.msg_type or "").strip().casefold() not in {"image", "mixed"}:
            continue
        media = await _resolved_media(
            snapshot_semantic_source_message(message), role="source",
            visual_view_dir=Path("/nonexistent-derived-views-disabled"), include_derived_views=False,
        )
        rows: list[dict[str, Any]] = []
        for item in media:
            if budget <= 0:
                notes_by_message[current_id] = "image budget reached; ask again with this message as anchor"
                break
            if item.get("status_hint") or not item.get("path"):
                notes_by_message[current_id] = "original image unavailable"
                if file_issues is not None:
                    file_issues.append({"path": item.get("source_path") or item.get("path"),
                                        "reason": "来源文件缺失或无法定位"})
                continue
            try:
                jpeg = await asyncio.to_thread(_model_view_jpeg, Path(item["path"]))
            except Exception:  # noqa: BLE001 - one unreadable image must not hide the others.
                notes_by_message[current_id] = "original image unreadable"
                if file_issues is not None:
                    file_issues.append({"path": item["path"], "reason": "来源文件无法读取或解码"})
                continue
            budget -= 1
            rows.append({"mime_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")})
        images_by_message[current_id] = rows
    items = []
    for current_id in ids:
        message = messages.get(current_id)
        if message is None:
            continue
        timestamp = message.occurred_at
        items.append({
            "message_id": message.id,
            "is_anchor": message.id == anchor.id,
            "time": timestamp.isoformat(sep=" ", timespec="seconds") if timestamp else None,
            "sender": message.sender,
            "msg_type": message.msg_type,
            "text": (message.content or "")[:500] or None,
            "images": images_by_message.get(message.id, []),
            **({"note": notes_by_message[message.id]} if message.id in notes_by_message else {}),
        })
    return {
        "schema_version": SOURCE_IMAGE_BATCH_VERSION,
        "group_name": anchor.group_name,
        "anchor_message_id": anchor.id,
        "messages": items,
    }


async def read_source_message_originals(
    db: AsyncSession, *, message_id: int, file_issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """这一条群消息里的原图文件，字节原样（不缩、不转方向、不去拍摄信息），给单据挂原件用。

    和 ``read_source_image_batch`` 同一个媒体定位入口（只认原图、不认派生视图），只是不转成给模型看的 JPEG。
    返回 ``{"time": 消息时间, "files": [{"suffix": 原扩展名, "content": 原字节}]}``；读不到的记进 ``file_issues``。"""

    import asyncio

    if type(message_id) is not int or message_id <= 0:
        raise BusinessAgentSourceImageRecheckError("source_image_batch_message_id_invalid")
    message = await load_source_message(db, message_id)
    if message is None:
        raise BusinessAgentSourceImageRecheckError("source_image_batch_message_not_found")
    timestamp = message.occurred_at
    result: dict[str, Any] = {
        "time": timestamp.isoformat(sep=" ", timespec="seconds") if timestamp else None, "files": [],
    }
    if str(message.msg_type or "").strip().casefold() not in {"image", "mixed"}:
        return result
    media = await _resolved_media(
        snapshot_semantic_source_message(message), role="source",
        visual_view_dir=Path("/nonexistent-derived-views-disabled"), include_derived_views=False,
    )
    for item in media:
        if item.get("status_hint") or not item.get("path"):
            if file_issues is not None:
                file_issues.append({"path": item.get("source_path") or item.get("path"),
                                    "reason": "来源文件缺失或无法定位"})
            continue
        path = Path(item["path"])
        try:
            content = await asyncio.to_thread(path.read_bytes)
        except OSError:
            if file_issues is not None:
                file_issues.append({"path": str(path), "reason": "来源文件无法读取"})
            continue
        result["files"].append({"suffix": path.suffix.lower() or ".jpg", "content": content})
    return result
