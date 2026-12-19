"""Complete, hash-stable source manifests and bounded semantic windows."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import mimetypes
from pathlib import Path
from typing import Any, Iterable

from backend.modules.platform.agent_runtime.local_image_normalize_service import (
    prepare_agent_semantic_overview_local_path,
)
from backend.kernel.runtime.public import repository_root
from .source_contract import (
    BUSINESS_BURST_WINDOW_TEXT_CHARS,
    DEFAULT_TEXT_PART_CHARS,
    DEFAULT_WINDOW_IMAGES,
    DEFAULT_WINDOW_SOURCES,
    DEFAULT_WINDOW_TEXT_CHARS,
    PRIOR_CONTEXT_VERSION,
    PriorContextV1,
    SEMANTIC_CLUSTER_VERSION,
    SEMANTIC_EPISODE_GAP_SECONDS,
    SOURCE_IDENTITY_HASH_VERSION,
    SOURCE_MANIFEST_VERSION,
    SOURCE_WINDOW_VERSION,
    SourceEventV1,
    SourceManifestError,
    SourceManifestV1,
    SourcePartV1,
    SourceWindowV1,
    _assert_window_part_refs,
    _chunk_text,
    _clean_text,
    _digest,
    _location_only_metadata_key,
    _part_ref,
    _text_parts,
    assert_manifest_window_coverage,
    assert_manifest_window_partition,
    persisted_manifest_source_hashes_v2,
    source_catalog_from_manifest,
    stable_json
)


# Generic manifests keep long mail bodies bounded. Group runtimes explicitly
# opt into the larger business-burst text budget below so an ordinary WeChat
# conversation is still read as one complete semantic unit.
# Six semantic overviews were not reliable inside the observed request
# deadline. Five keeps one coherent image+caption episode bounded. Distinct
# episodes are never packed together merely to save a request: the real
# 16903-16909 replay showed that doing so can carry a K26 batch identity into
# the following K8 labels even when physical coverage remains complete.
SEMANTIC_OVERVIEW_CACHE_DIR = (
    repository_root()
    / "scratch"
    / "business-agent-semantic-overviews"
)








def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
















def build_prior_context(
    manifest: SourceManifestV1,
    *,
    max_images: int = DEFAULT_WINDOW_IMAGES,
    overview_cache_dir: Path = SEMANTIC_OVERVIEW_CACHE_DIR,
) -> PriorContextV1:
    """Build a bounded prior-source view without changing manifest coverage."""

    image_limit = max(0, int(max_images))
    available_images = [
        part
        for part in manifest.parts
        if part.is_image and part.local_path
    ]
    selected_image_refs = (
        {part.part_ref for part in available_images[-image_limit:]}
        if image_limit
        else set()
    )
    image_paths: list[Path] = []
    parts_by_source: dict[str, list[SourcePartV1]] = {
        source_ref: [] for source_ref in manifest.source_refs
    }
    for part in manifest.parts:
        parts_by_source[part.source_ref].append(part)
    source_rows: list[dict[str, Any]] = []
    for source in manifest.sources:
        source_parts = parts_by_source[source.source_ref]
        images: list[dict[str, Any]] = []
        for part in source_parts:
            if part.part_ref not in selected_image_refs or not part.local_path:
                continue
            prepared = prepare_agent_semantic_overview_local_path(
                part.local_path,
                output_dir=overview_cache_dir,
                output_stem=f"prior-{part.sha256 or part.part_ref}",
            )
            transport_path = Path(prepared or part.local_path)
            if not transport_path.is_file():
                continue
            image_paths.append(transport_path)
            images.append(
                {
                    "part_ref": part.part_ref,
                    "sha256": part.sha256,
                    "role": part.role,
                    "context_image_order": len(image_paths),
                }
            )
        source_rows.append(
            {
                **source.to_payload(),
                "source_sha256": manifest.source_sha256(source.source_ref),
                "visible_text": [
                    str(part.prompt_text)
                    for part in source_parts
                    if part.kind == "text" and part.prompt_text
                ],
                "images": images,
                "omitted_available_image_count": max(
                    0,
                    sum(part.is_image for part in source_parts) - len(images),
                ),
            }
        )
    context_hash = _digest(
        {
            "contract": PRIOR_CONTEXT_VERSION,
            "source_refs": list(manifest.source_refs),
            "source_hashes": {
                source_ref: manifest.source_sha256(source_ref)
                for source_ref in manifest.source_refs
            },
            "selected_image_part_refs": [
                image["part_ref"]
                for row in source_rows
                for image in row["images"]
            ],
        }
    )
    return PriorContextV1(
        context_hash=context_hash,
        source_refs=manifest.source_refs,
        sources=tuple(source_rows),
        image_paths=tuple(image_paths),
    )


def _source_timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    text = _clean_text(value)
    return text or None






def _media_part(
    *,
    source_ref: str,
    raw: dict[str, Any],
    ordinal: int,
) -> SourcePartV1:
    kind = _clean_text(raw.get("kind")) or "attachment"
    if kind not in {"image", "attachment"}:
        raise SourceManifestError(f"source_part_kind_invalid:{kind}")
    role = _clean_text(raw.get("role")) or kind
    path_text = _clean_text(raw.get("path"))
    path = Path(path_text) if path_text else None
    available = bool(path is not None and path.is_file())
    mime_type = _clean_text(raw.get("mime_type")) or (
        mimetypes.guess_type(str(path))[0] if path is not None else None
    )
    return SourcePartV1(
        part_ref=_part_ref(source_ref, kind=kind, ordinal=ordinal),
        source_ref=source_ref,
        ordinal=ordinal,
        kind=kind,
        role=role,
        text=None,
        local_path=str(path) if path is not None else None,
        sha256=_file_sha256(path) if available and path is not None else "",
        size_bytes=path.stat().st_size if available and path is not None else 0,
        mime_type=mime_type or None,
        status="available" if available else "unavailable",
        metadata={
            key: value
            for key, value in raw.items()
            if key not in {"path"}
        },
    )


def build_source_manifest(
    *,
    agent_name: str,
    business_date: str,
    scope: str,
    source_events: list[dict[str, Any]],
    text_part_chars: int = DEFAULT_TEXT_PART_CHARS,
) -> SourceManifestV1:
    if not source_events:
        raise SourceManifestError("source_manifest_empty")
    sources: list[SourceEventV1] = []
    parts: list[SourcePartV1] = []
    seen_sources: set[str] = set()
    for source_ordinal, raw in enumerate(source_events):
        source_ref = _clean_text(raw.get("source_ref"))
        if not source_ref or source_ref in seen_sources:
            raise SourceManifestError(
                f"source_manifest_source_ref_invalid:{source_ref}"
            )
        seen_sources.add(source_ref)
        source_parts = _text_parts(
            source_ref=source_ref,
            text_blocks=[
                dict(item)
                for item in raw.get("text_blocks") or []
                if isinstance(item, dict)
            ],
            start_ordinal=0,
            max_chars=text_part_chars,
        )
        next_ordinal = len(source_parts)
        for media in raw.get("media") or []:
            if not isinstance(media, dict):
                continue
            source_parts.append(
                _media_part(
                    source_ref=source_ref,
                    raw=media,
                    ordinal=next_ordinal,
                )
            )
            next_ordinal += 1
        # A source with no visible text or media is still explicit and must be
        # classified as unavailable instead of disappearing from coverage.
        if not source_parts:
            source_parts.append(
                SourcePartV1(
                    part_ref=_part_ref(source_ref, kind="text", ordinal=0),
                    source_ref=source_ref,
                    ordinal=0,
                    kind="text",
                    role="empty_source",
                    text=None,
                    local_path=None,
                    sha256="",
                    size_bytes=0,
                    mime_type=None,
                    status="unavailable",
                    metadata={"reason": "source_has_no_text_or_media"},
                )
            )
        parts.extend(source_parts)
        sources.append(
            SourceEventV1(
                source_ref=source_ref,
                source_kind=_clean_text(raw.get("source_kind")) or "unknown",
                ordinal=source_ordinal,
                sender=_clean_text(raw.get("sender")) or None,
                occurred_at=_source_timestamp(raw.get("occurred_at")),
                context={
                    str(key): value
                    for key, value in (raw.get("context") or {}).items()
                },
                part_refs=tuple(item.part_ref for item in source_parts),
            )
        )
    core = {
        "agent_name": agent_name,
        "business_date": business_date,
        "scope": scope,
        "sources": [item.to_payload() for item in sources],
        "parts": [item.to_identity_payload() for item in parts],
    }
    manifest_hash = _digest(core)
    cluster_id = "bac_" + _digest(
        {
            "agent_name": agent_name,
            "scope": scope,
            "source_refs": [item.source_ref for item in sources],
            "manifest_hash": manifest_hash,
        }
    )[:24]
    return SourceManifestV1(
        agent_name=agent_name,
        business_date=business_date,
        cluster_id=cluster_id,
        scope=scope,
        sources=tuple(sources),
        parts=tuple(parts),
        manifest_hash=manifest_hash,
    )


def _window_prompt_payload(
    *,
    manifest: SourceManifestV1,
    window_ref: str,
    ordinal: int,
    parts: list[SourcePartV1],
    overview_cache_dir: Path,
) -> tuple[dict[str, Any], tuple[Path, ...]]:
    image_paths: list[Path] = []
    part_payloads: list[dict[str, Any]] = []
    for part in parts:
        image_order: int | None = None
        transport_path: Path | None = None
        if part.is_image and part.local_path:
            prepared = prepare_agent_semantic_overview_local_path(
                part.local_path,
                output_dir=overview_cache_dir,
                output_stem=part.sha256 or part.part_ref,
            )
            transport_path = Path(prepared or part.local_path)
            image_paths.append(transport_path)
            image_order = len(image_paths)
        # prompt_visible=False is a persistent audit/source part, not model
        # input. Its part_ref remains in SourceWindowV1 for exact coverage and
        # retry accounting, while the raw text and its metadata stay outside
        # the model prompt entirely.
        if part.kind == "text" and part.prompt_text is None:
            continue
        part_payload = part.to_prompt_payload(image_order=image_order)
        if (
            transport_path is not None
            and Path(str(part.local_path)).resolve()
            != transport_path.resolve()
        ):
            part_payload["transport_view"] = "semantic_overview"
            part_payload["transport_size_bytes"] = (
                transport_path.stat().st_size
                if transport_path.is_file()
                else None
            )
        part_payloads.append(part_payload)
    source_refs = tuple(dict.fromkeys(item.source_ref for item in parts))
    source_index = {item.source_ref: item for item in manifest.sources}
    prompt_part_refs = {
        str(item.get("part_ref") or "") for item in part_payloads
    }
    window_source_payloads: list[dict[str, Any]] = []
    for source_ref in source_refs:
        payload = source_index[source_ref].to_payload()
        source_window_parts = [
            item for item in parts if item.source_ref == source_ref
        ]
        payload["part_refs"] = [
            item.part_ref
            for item in source_window_parts
            if item.part_ref in prompt_part_refs
        ]
        audit_only_count = sum(
            item.kind == "text" and item.prompt_text is None
            for item in source_window_parts
        )
        if audit_only_count:
            payload["audit_only_part_count"] = audit_only_count
        window_source_payloads.append(payload)
    return (
        {
            "contract": SOURCE_WINDOW_VERSION,
            "cluster_id": manifest.cluster_id,
            "manifest_hash": manifest.manifest_hash,
            "window_ref": window_ref,
            "window_ordinal": ordinal,
            "window_count_known_after_planning": True,
            "cluster_source_refs": list(manifest.source_refs),
            "window_sources": window_source_payloads,
            "parts": part_payloads,
        },
        tuple(image_paths),
    )


def plan_source_windows(
    manifest: SourceManifestV1,
    *,
    max_images: int = DEFAULT_WINDOW_IMAGES,
    max_sources: int = DEFAULT_WINDOW_SOURCES,
    max_text_chars: int = DEFAULT_WINDOW_TEXT_CHARS,
    overview_cache_dir: Path = SEMANTIC_OVERVIEW_CACHE_DIR,
) -> tuple[SourceWindowV1, ...]:
    grouped = _episode_aware_part_groups(
        manifest,
        max_images=max_images,
        max_sources=max_sources,
        max_text_chars=max_text_chars,
    )
    windows = _build_source_windows(
        manifest=manifest,
        grouped=grouped,
        overview_cache_dir=overview_cache_dir,
    )
    assert_manifest_window_coverage(manifest, windows)
    return windows


def _parsed_timestamp(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _part_group_size(parts: Iterable[SourcePartV1]) -> tuple[int, int, int]:
    rows = list(parts)
    return (
        sum(item.is_image for item in rows),
        sum(len(item.prompt_text or "") for item in rows),
        len({item.source_ref for item in rows}),
    )


def _group_exceeds_limits(
    parts: Iterable[SourcePartV1],
    *,
    max_images: int,
    max_sources: int,
    max_text_chars: int,
) -> bool:
    images, text_chars, sources = _part_group_size(parts)
    return bool(
        images > max(1, int(max_images))
        or text_chars > max(500, int(max_text_chars))
        or sources > max(1, int(max_sources))
    )


def _semantic_episodes(manifest: SourceManifestV1) -> list[list[SourcePartV1]]:
    """Keep obvious image/caption episodes whole before transport paging.

    This is deliberately not a business router. It never assigns a record
    type or drops a source. A long timestamp gap starts a new episode; a text
    source that follows one or more images closes the current episode. Text
    that arrives before the first image stays with the following images.
    """

    parts_by_source: dict[str, list[SourcePartV1]] = {
        source_ref: [] for source_ref in manifest.source_refs
    }
    for part in manifest.parts:
        parts_by_source[part.source_ref].append(part)
    episodes: list[list[SourcePartV1]] = []
    current: list[SourcePartV1] = []
    current_has_image = False
    previous_time: datetime | None = None
    for source in manifest.sources:
        source_parts = parts_by_source[source.source_ref]
        occurred_at = _parsed_timestamp(source.occurred_at)
        gap_seconds = (
            abs((occurred_at - previous_time).total_seconds())
            if occurred_at is not None and previous_time is not None
            else None
        )
        if (
            current
            and gap_seconds is not None
            and gap_seconds > SEMANTIC_EPISODE_GAP_SECONDS
        ):
            episodes.append(current)
            current = []
            current_has_image = False
        current.extend(source_parts)
        current_has_image = current_has_image or any(
            item.is_image for item in source_parts
        )
        source_has_text = any(
            bool(item.prompt_text) for item in source_parts
        )
        source_has_image = any(item.is_image for item in source_parts)
        if current_has_image and source_has_text and not source_has_image:
            episodes.append(current)
            current = []
            current_has_image = False
        previous_time = occurred_at
    if current:
        episodes.append(current)
    return episodes


def _episode_aware_part_groups(
    manifest: SourceManifestV1,
    *,
    max_images: int,
    max_sources: int,
    max_text_chars: int,
) -> list[list[SourcePartV1]]:
    """Emit one semantic episode per window, splitting only oversized ones."""

    output: list[list[SourcePartV1]] = []
    for episode in _semantic_episodes(manifest):
        if _group_exceeds_limits(
            episode,
            max_images=max_images,
            max_sources=max_sources,
            max_text_chars=max_text_chars,
        ):
            output.extend(
                _bounded_part_groups(
                    episode,
                    max_images=max_images,
                    max_sources=max_sources,
                    max_text_chars=max_text_chars,
                )
            )
            continue
        output.append(list(episode))
    return output


def _bounded_part_groups(
    parts: list[SourcePartV1],
    *,
    max_images: int,
    max_sources: int,
    max_text_chars: int,
) -> list[list[SourcePartV1]]:
    """Page by whole source units; split only an oversized single source."""

    source_units: list[list[SourcePartV1]] = []
    current_unit: list[SourcePartV1] = []
    current_source_ref = ""
    for part in parts:
        if current_unit and part.source_ref != current_source_ref:
            source_units.append(current_unit)
            current_unit = []
        current_unit.append(part)
        current_source_ref = part.source_ref
    if current_unit:
        source_units.append(current_unit)

    grouped: list[list[SourcePartV1]] = []
    current: list[SourcePartV1] = []
    for unit in source_units:
        if _group_exceeds_limits(
            unit,
            max_images=max_images,
            max_sources=max_sources,
            max_text_chars=max_text_chars,
        ):
            if current:
                grouped.append(current)
                current = []
            grouped.extend(
                _bounded_raw_part_groups(
                    unit,
                    max_images=max_images,
                    max_sources=max_sources,
                    max_text_chars=max_text_chars,
                )
            )
            continue
        prospective = [*current, *unit]
        if current and _group_exceeds_limits(
            prospective,
            max_images=max_images,
            max_sources=max_sources,
            max_text_chars=max_text_chars,
        ):
            grouped.append(current)
            current = list(unit)
        else:
            current = prospective
    if current:
        grouped.append(current)
    return grouped


def _bounded_raw_part_groups(
    parts: list[SourcePartV1],
    *,
    max_images: int,
    max_sources: int,
    max_text_chars: int,
) -> list[list[SourcePartV1]]:
    image_limit = max(1, int(max_images))
    source_limit = max(1, int(max_sources))
    text_limit = max(500, int(max_text_chars))
    grouped: list[list[SourcePartV1]] = []
    current: list[SourcePartV1] = []
    current_images = 0
    current_text = 0
    current_sources: set[str] = set()
    for part in parts:
        part_images = 1 if part.is_image else 0
        part_text = len(part.prompt_text or "")
        prospective_sources = current_sources | {part.source_ref}
        exceeds = bool(
            current
            and (
                current_images + part_images > image_limit
                or current_text + part_text > text_limit
                or len(prospective_sources) > source_limit
            )
        )
        if exceeds:
            grouped.append(current)
            current = []
            current_images = 0
            current_text = 0
            current_sources = set()
        current.append(part)
        current_images += part_images
        current_text += part_text
        current_sources.add(part.source_ref)
    if current:
        grouped.append(current)
    return grouped


def _build_source_windows(
    *,
    manifest: SourceManifestV1,
    grouped: list[list[SourcePartV1]],
    overview_cache_dir: Path,
) -> tuple[SourceWindowV1, ...]:
    windows: list[SourceWindowV1] = []
    for ordinal, parts in enumerate(grouped):
        window_ref = f"{manifest.cluster_id}:window:{ordinal + 1:03d}"
        prompt_payload, image_paths = _window_prompt_payload(
            manifest=manifest,
            window_ref=window_ref,
            ordinal=ordinal,
            parts=parts,
            overview_cache_dir=overview_cache_dir,
        )
        prompt_payload["window_count"] = len(grouped)
        source_refs = tuple(dict.fromkeys(item.source_ref for item in parts))
        windows.append(
            SourceWindowV1(
                window_ref=window_ref,
                cluster_id=manifest.cluster_id,
                ordinal=ordinal,
                source_refs=source_refs,
                part_refs=tuple(item.part_ref for item in parts),
                prompt_payload=prompt_payload,
                image_paths=image_paths,
                text_chars=sum(len(item.prompt_text or "") for item in parts),
            )
        )
    return tuple(windows)
