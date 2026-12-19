"""审核字段、原始证据与历史确认记录的撤回。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now
from .business_agent_review_experience import HUMAN_CONFIRMATION_PREFIXES
from .business_agent_source_manifest import (
    SOURCE_IDENTITY_HASH_VERSION,
    SourceManifestError,
    persisted_manifest_source_hashes_v2,
)
from . import review_experience_store as experience_store
from .review_experience_store import ReviewExperienceEvent
from .source_cluster_store import BLOB_FIELDS, list_clusters, list_members
from .read_decision_store import get_decision


EVENT_SCHEMA_VERSION = "business_agent_review_experience_event.v1"
TRUTH_GATE_VERSION = "business_agent_review_truth_gate.v1"

_MAX_CONFIRMED_FIELDS = 100
_MAX_FIELD_VALUE_JSON_BYTES = 16_384
_MAX_COLLECTION_ITEMS = 100
_MAX_VALUE_DEPTH = 5
_MAX_VALUE_TEXT = 2_000
_REASON_CODE_PATTERN = re.compile(r"^[^\s]{1,120}$")


class ReviewExperienceEventError(ValueError):
    pass


class ReviewExperienceTruthGateError(ReviewExperienceEventError):
    pass


class ReviewExperienceIdempotencyConflict(ReviewExperienceEventError):
    pass


@dataclass(frozen=True)
class ConfirmedFieldEvidence:
    """Server-derived, bounded field truth for one human resolution."""

    resolution_kind: str
    confirmed_fields: tuple[str, ...]
    confirmed_values: dict[str, Any]
    source_original_values: dict[str, Any]


_MISSING = object()


def _flatten_field_values(value: Any, *, path: str = "") -> dict[str, Any]:
    """Flatten a bounded JSON-like payload into stable leaf field paths."""

    if isinstance(value, Mapping):
        if not value and path:
            return {path: {}}
        flattened: dict[str, Any] = {}
        for raw_key in sorted(value, key=lambda item: str(item)):
            key = str(raw_key)
            child = f"{path}.{key}" if path else key
            flattened.update(_flatten_field_values(value[raw_key], path=child))
        return flattened
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if not value and path:
            return {path: []}
        flattened = {}
        for index, item in enumerate(value):
            child = f"{path}[{index}]" if path else f"[{index}]"
            flattened.update(_flatten_field_values(item, path=child))
        return flattened
    return {path: value} if path else {}


def _field_pattern_matches(pattern: str, field: str) -> bool:
    escaped = re.escape(str(pattern).strip()).replace(r"\[\]", r"\[\d+\]")
    if not escaped:
        return False
    return bool(
        re.fullmatch(escaped, field) or re.match(rf"^{escaped}(?:\.|\[)", field)
    )


def derive_confirmed_field_evidence(
    *,
    original_payload: Mapping[str, Any] | None,
    final_payload: Mapping[str, Any] | None,
    confirmation_paths: Sequence[Any] | None = None,
) -> ConfirmedFieldEvidence | None:
    """Derive exact corrected fields, or narrowly confirmed risk fields.

    The server compares the persisted proposed Owner payload with the final
    normalized Owner payload.  A changed leaf is a correction.  If nothing
    changed, only explicit Review risk/minimum-edit paths are confirmation
    candidates; approving a whole payload never silently confirms every field.
    """

    if not isinstance(original_payload, Mapping) or not isinstance(
        final_payload, Mapping
    ):
        return None
    original = _flatten_field_values(original_payload)
    final = _flatten_field_values(final_payload)
    changed = sorted(
        field
        for field in set(original) | set(final)
        if original.get(field, _MISSING) != final.get(field, _MISSING)
    )
    if changed:
        fields = changed
        resolution_kind = "field_corrected"
        values = {
            field: final.get(field) if field in final else None for field in fields
        }
        originals = {
            field: original.get(field) if field in original else None
            for field in fields
        }
    else:
        patterns = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in (confirmation_paths or ())
                if str(item).strip()
            )
        )
        fields = sorted(
            field
            for field in final
            if any(_field_pattern_matches(pattern, field) for pattern in patterns)
        )
        if not fields:
            return None
        resolution_kind = "field_confirmed"
        values = {field: final[field] for field in fields}
        originals = {}

    if len(fields) > _MAX_CONFIRMED_FIELDS:
        return None
    if any(not field or len(field) > 240 for field in fields):
        return None
    try:
        normalized_values = {
            field: _normalize_json_value(value) for field, value in values.items()
        }
        normalized_originals = {
            field: _normalize_json_value(value)
            for field, value in originals.items()
        }
    except ReviewExperienceEventError:
        return None
    if (
        len(_stable_json(normalized_values).encode("utf-8"))
        + len(_stable_json(normalized_originals).encode("utf-8"))
        > _MAX_FIELD_VALUE_JSON_BYTES
    ):
        return None
    return ConfirmedFieldEvidence(
        resolution_kind=resolution_kind,
        confirmed_fields=tuple(fields),
        confirmed_values=normalized_values,
        source_original_values=normalized_originals,
    )


def _result_has_any_decision(result_json: str | None, decision_ids: set[str]) -> bool:
    try:
        payload = json.loads(result_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    return any(
        isinstance(item, dict)
        and str(item.get("decision_id") or "") in decision_ids
        for item in payload.get("executions") or ()
    )


async def load_source_cluster_experience_evidence(
    db: AsyncSession,
    *,
    agent_name: str,
    decision_id: str | None,
    source_refs: Sequence[Any] | None,
) -> tuple[dict[str, str], str | None, str | None, str | None]:
    """Resolve one exact SourceCluster evidence shape through Decision lineage."""

    refs = tuple(dict.fromkeys(str(item) for item in source_refs or () if str(item)))
    current_decision_id = str(decision_id or "").strip()
    if not refs or not current_decision_id:
        return {}, None, None, None
    lineage: set[str] = set()
    for _ in range(100):
        if not current_decision_id or current_decision_id in lineage:
            break
        lineage.add(current_decision_id)
        decision = await get_decision(current_decision_id)
        if decision is None:
            break
        current_decision_id = str(decision.supersedes_decision_id or "").strip()

    matching_cluster_ids = {
        member.cluster_id for member in await list_members(source_refs=refs)
    }
    rows = await list_clusters(
        ids=matching_cluster_ids,
        blobs=BLOB_FIELDS,
        agent_name=str(agent_name),
        newest_first=True,
        limit=100,
    ) if matching_cluster_ids else []
    exact = [row for row in rows if _result_has_any_decision(row.result_json, lineage)]
    if not exact:
        return {}, None, None, None
    cluster_row_ids = [int(row.id) for row in exact]
    members = await list_members(cluster_ids=cluster_row_ids)
    members_by_cluster: dict[int, dict[str, str]] = {}
    for member in members:
        members_by_cluster.setdefault(int(member.cluster_id), {})[
            str(member.source_ref)
        ] = str(member.source_sha256)

    evidence_shapes: dict[
        tuple[str, str, str, tuple[tuple[str, str], ...]],
        tuple[dict[str, str], str, str, str | None],
    ] = {}
    expected = set(refs)
    for row in exact:
        catalog = members_by_cluster.get(int(row.id), {})
        if not expected.issubset(catalog):
            continue
        hashes = {source_ref: catalog[source_ref] for source_ref in refs}
        try:
            manifest_payload = json.loads(row.manifest_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(manifest_payload, dict):
            continue
        identity_version = str(
            manifest_payload.get("source_identity_hash_version") or ""
        ).strip() or None
        if identity_version != SOURCE_IDENTITY_HASH_VERSION:
            try:
                hashes = persisted_manifest_source_hashes_v2(
                    manifest_payload,
                    source_refs=refs,
                )
            except SourceManifestError:
                continue
            identity_version = SOURCE_IDENTITY_HASH_VERSION
        signature = (
            identity_version or "",
            str(row.cluster_id),
            str(row.manifest_hash),
            tuple(sorted(hashes.items())),
        )
        evidence_shapes[signature] = (
            hashes,
            str(row.manifest_hash),
            str(row.cluster_id),
            identity_version,
        )
    if len(evidence_shapes) != 1:
        return {}, None, None, None
    return next(iter(evidence_shapes.values()))


async def load_source_cluster_experience_manifest(db, *, agent_name, decision_id, source_refs):
    """Read the sole immutable manifest already proven by Decision lineage."""
    hashes, manifest_hash, cluster_id, version = await load_source_cluster_experience_evidence(
        db, agent_name=agent_name, decision_id=decision_id, source_refs=source_refs)
    if not manifest_hash or not cluster_id:
        return {}, None, None
    manifests = [
        row.manifest_json
        for row in await list_clusters(
            agent_name=agent_name,
            cluster_id=cluster_id,
            manifest_hash=manifest_hash,
            blobs=("manifest_json",),
        )
    ]
    identities = {}
    for raw in manifests:
        try:
            manifest = json.loads(raw)
            if not isinstance(manifest, dict):
                return {}, None, None
            full_hashes = persisted_manifest_source_hashes_v2(manifest)
        except (TypeError, ValueError, SourceManifestError):
            return {}, None, None
        if any(full_hashes.get(ref) != value for ref, value in hashes.items()):
            return {}, None, None
        identities[tuple(sorted(full_hashes.items()))] = (full_hashes, manifest)
    if len(identities) != 1:
        return {}, None, None
    full_hashes, manifest = next(iter(identities.values()))
    return full_hashes, version, manifest


def _stable_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _content_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()


def _event_id(event_key: str) -> str:
    suffix = hashlib.sha256(event_key.encode("utf-8")).hexdigest()[:48]
    return f"bare1_{suffix}"


def _bounded_text(
    name: str,
    value: Any,
    *,
    maximum: int,
    required: bool = True,
) -> str | None:
    if value is None:
        if required:
            raise ReviewExperienceEventError(f"{name}_required")
        return None
    cleaned = str(value).strip()
    if not cleaned:
        if required:
            raise ReviewExperienceEventError(f"{name}_required")
        return None
    if len(cleaned) > maximum:
        raise ReviewExperienceEventError(f"{name}_too_long")
    return cleaned


def _normalize_json_value(value: Any, *, depth: int = 0) -> Any:
    if depth > _MAX_VALUE_DEPTH:
        raise ReviewExperienceEventError("confirmed_value_too_deep")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReviewExperienceEventError("confirmed_value_non_finite")
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, str):
        if len(value) > _MAX_VALUE_TEXT:
            raise ReviewExperienceEventError("confirmed_value_text_too_long")
        return value
    if isinstance(value, Mapping):
        if len(value) > _MAX_COLLECTION_ITEMS:
            raise ReviewExperienceEventError("confirmed_value_mapping_too_large")
        normalized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(_bounded_text("confirmed_value_key", raw_key, maximum=240))
            if key in normalized:
                raise ReviewExperienceEventError("confirmed_value_key_duplicate")
            normalized[key] = _normalize_json_value(item, depth=depth + 1)
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if len(value) > _MAX_COLLECTION_ITEMS:
            raise ReviewExperienceEventError("confirmed_value_sequence_too_large")
        return [_normalize_json_value(item, depth=depth + 1) for item in value]
    raise ReviewExperienceEventError("confirmed_value_type_invalid")


def _normalize_reason_code(value: Any) -> str | None:
    cleaned = _bounded_text(
        "resolution_reason_code",
        value,
        maximum=120,
        required=False,
    )
    if cleaned is not None and _REASON_CODE_PATTERN.fullmatch(cleaned) is None:
        raise ReviewExperienceEventError("resolution_reason_code_invalid")
    return cleaned


def _authenticated_actor_is_valid(value: str | None) -> bool:
    return bool(
        value
        and any(
            value.startswith(prefix) and len(value) > len(prefix)
            for prefix in HUMAN_CONFIRMATION_PREFIXES
        )
    )


async def _insert_idempotent_event(
    db: AsyncSession,
    *,
    values: dict[str, Any],
) -> ReviewExperienceEvent:
    """先按防重键查有没有，没有才记，再按防重键回读核内容指纹（同一个防重键、同一份内容只算一条）。

    一条只能被撤回一次：撤回别人已撤回过的那条，按老表撞唯一约束一样当冲突。"""
    material = {
        key: value
        for key, value in values.items()
        if key not in {"confirmed_at", "created_at", "content_hash"}
    }
    expected_hash = _content_hash(material)
    insert_values = {**values, "content_hash": expected_hash}
    target_id = insert_values.get("invalidates_event_id")
    row = await experience_store.find_by_key(insert_values["event_key"])
    if row is None:
        prior = (await experience_store.find_invalidations([target_id])).get(target_id) if target_id else None
        if prior is None:
            await experience_store.append({**insert_values, "created_at": utc_now()})
            row = await experience_store.find_by_key(insert_values["event_key"])
            if row is not None and target_id:
                first = (await experience_store.find_invalidations([target_id])).get(target_id)
                if first is not None and first.event_key != row.event_key:
                    row = None
    if row is None:
        raise ReviewExperienceIdempotencyConflict(
            "review_experience_event_unique_identity_conflict"
        )
    if row.content_hash != expected_hash:
        raise ReviewExperienceIdempotencyConflict(
            "review_experience_event_key_payload_conflict"
        )
    return row


async def invalidate_review_experience_event(
    db: AsyncSession,
    *,
    event_key: str,
    target_event_id: str,
    authenticated_actor: str,
    resolution_reason_code: str,
) -> ReviewExperienceEvent:
    """Append one report-only retraction that invalidates confirmed field truth."""

    normalized_event_key = str(
        _bounded_text("event_key", event_key, maximum=240)
    )
    normalized_target_id = str(
        _bounded_text("target_event_id", target_event_id, maximum=64)
    )
    normalized_actor = str(
        _bounded_text(
            "authenticated_actor",
            authenticated_actor,
            maximum=160,
        )
    )
    if not _authenticated_actor_is_valid(normalized_actor):
        raise ReviewExperienceTruthGateError(
            "review_experience_invalidation_authenticated_actor_required"
        )
    normalized_reason_code = _normalize_reason_code(resolution_reason_code)
    if normalized_reason_code is None:
        raise ReviewExperienceEventError(
            "review_experience_invalidation_reason_code_required"
        )
    target = await experience_store.find_by_event_id(normalized_target_id)
    if target is None:
        raise ReviewExperienceEventError(
            "review_experience_invalidation_target_missing"
        )
    if target.truth_status != "confirmed":
        raise ReviewExperienceEventError(
            "review_experience_invalidation_target_not_confirmed"
        )
    existing = (await experience_store.find_invalidations([target.event_id])).get(target.event_id)
    if existing is not None:
        if existing.event_key != normalized_event_key:
            raise ReviewExperienceIdempotencyConflict(
                "review_experience_event_already_invalidated"
            )

    values = {
        "event_id": _event_id(normalized_event_key),
        "event_key": normalized_event_key,
        "schema_version": EVENT_SCHEMA_VERSION,
        "truth_gate_version": TRUTH_GATE_VERSION,
        "source_kind": target.source_kind,
        "source_refs_json": target.source_refs_json,
        "source_identity_hash_version": target.source_identity_hash_version,
        "source_sha256_json": target.source_sha256_json,
        "source_manifest_hash": target.source_manifest_hash,
        "source_cluster_id": target.source_cluster_id,
        "agent_name": target.agent_name,
        "record_type": target.record_type,
        "review_kind": target.review_kind,
        "review_id": target.review_id,
        "resolution_kind": "retracted",
        "resolution_reason_code": normalized_reason_code,
        "truth_status": "report_only",
        "experience_category": target.experience_category,
        "original_decision_id": None,
        "human_decision_id": None,
        "human_decision_consumed": False,
        "owner_command_hash": None,
        "owner_readback_hash": None,
        "owner_readback_verified": False,
        "field_diff_verified": False,
        "suggested_payload_hash": None,
        "final_payload_hash": None,
        "confirmed_fields_json": "[]",
        "confirmed_values_json": "{}",
        "source_original_values_json": "{}",
        "applicability_boundary_json": target.applicability_boundary_json,
        "truth_gate_reasons_json": "[]",
        "authenticated_actor": normalized_actor,
        "confirmed_at": None,
        "invalidates_event_id": target.event_id,
    }
    return await _insert_idempotent_event(db, values=values)
