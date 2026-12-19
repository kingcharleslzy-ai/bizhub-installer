"""Preview/apply one confirmed source correction through the formal Owner."""

from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import DocumentKernelError
from .original_source_read import SourceMessage, load_source_message
from backend.timeutils import utc_now
from .business_agent_correction_trace import CORRECTION_TRACE_VERSION
from .business_agent_decision_v2_service import (
    decision_row_payload,
)
from .business_agent_manual_review import (
    BusinessAgentManualReviewError,
    apply_human_candidate_once,
    manual_wechat_agent_name,
    manual_wechat_sources,
)
from .business_agent_owner import (
    BusinessAgentOwnerStateChanged,
    preview_owner_command,
)
from .business_agent_review_v2_service import (
    project_business_agent_review_v2,
)
from .business_agent_typed_command_compiler import (
    OWNER_COMMAND_VERSION,
    BusinessAgentCompileError,
    CompiledCandidateV1,
    compile_human_review_edit,
)
from .business_agent_registry import runtime_fingerprint, stable_json
from .business_agent_registry import get_runtime_record_spec
from .read_decision_store import get_decision, list_decisions
from .review_todo_store import WechatReview, insert_review, list_wechat_reviews


SOURCE_CORRECTION_TOKEN_TTL_SECONDS = 15 * 60
SOURCE_CORRECTION_TOKEN_VERSION = "business_source_correction_token.v1"
SOURCE_CORRECTION_AUDIT_VERSION = "business_source_correction_audit.v1"
SOURCE_CORRECTION_APPLICABLE_PREVIEW_STATUSES = frozenset({
    "ready",
    "context_reconcile_ready",
})


class BusinessAgentSourceCorrectionError(RuntimeError):
    def __init__(self, message: str, *, review_source: tuple[int, str] | None = None):
        super().__init__(message)
        self.review_source = review_source


async def pending_review_source_correction(
    db: AsyncSession, *, review_payload: dict[str, Any], reviewer: str,
    human_field_updates: dict[str, Any],
) -> tuple[CompiledCandidateV1, dict[str, Any]]:
    """Select the unique persisted re-identification; callers supply no command.

    The existing source manifest loader proves the whole immutable source and
    its Decision linkage. The domain Owner proves the business object, in both
    directions, before its new source facts can become an editable baseline.
    """
    from .business_agent_review_experience_event_service import load_source_cluster_experience_manifest
    from .source_contract import SOURCE_IDENTITY_HASH_VERSION

    original = await get_decision(str(review_payload.get("decision_id") or ""))
    if original is None:
        raise BusinessAgentSourceCorrectionError("source_correction_original_decision_missing")
    original_payload = decision_row_payload(original)
    old_command = original_payload.get("owner_command") or {}
    def formal_identity_command(payload):
        command = payload.get("owner_command") or {}
        preview = payload.get("owner_preview") or {}
        normalized = preview.get("normalized_command") or {}
        command_hash = payload.get("owner_command_hash")
        if (not command_hash or command_hash != command.get("command_hash")
                or command_hash != preview.get("command_hash")
                or command_hash != normalized.get("command_hash")
                or any(normalized.get(key) != command.get(key) for key in (
                    "record_type", "source_key", "source_refs",
                ))):
            raise BusinessAgentSourceCorrectionError("source_correction_formal_preview_unbound")
        return normalized
    refs = tuple(old_command.get("source_refs") or ())
    spec = get_runtime_record_spec(original.record_type, agent_name=original.agent_name)
    compare = spec.owner_review_identity_matches if spec else None
    if not refs or spec is None:
        raise BusinessAgentSourceCorrectionError("source_correction_owner_identity_unavailable")
    hashes, version, manifest = await load_source_cluster_experience_manifest(
        db, agent_name=original.agent_name, decision_id=original.decision_id, source_refs=refs)
    def complete_parts(value):
        if not isinstance(value, dict):
            return None
        parts, sources = value.get("parts") or [], value.get("sources") or []
        actual = [part.get("part_ref") for part in parts]
        expected = [ref for source in sources for ref in source.get("part_refs") or []]
        if (not parts or not sources or len(actual) != len(set(actual))
                or len(expected) != len(set(expected)) or set(actual) != set(expected)
                or any(not source.get("part_refs") for source in sources)
                or any(part.get("status") != "available" or part.get("kind") not in {"text", "image", "attachment"}
                       for part in parts)):
            return None
        return [(part.get("source_ref"), part.get("part_ref"), part.get("sha256"), part.get("kind"),
                 part.get("ordinal"), part.get("size_bytes"), part.get("mime_type"), part.get("role")) for part in parts]
    original_parts = complete_parts(manifest)
    if version != SOURCE_IDENTITY_HASH_VERSION or not original_parts:
        raise BusinessAgentSourceCorrectionError("source_correction_original_manifest_missing")
    async def identity_payload(command):
        # The original receipt's fields are equal on both sides; formal Owner
        # normalization still decides dates, quantities, and object relations.
        from .answered_review_execution_service import _apply_answered_field_updates

        edited = deepcopy(command.get("payload") or {})
        # The normalized date is the Owner's source date, not a new edit.
        edited["business_date"] = command["business_date"]
        _apply_answered_field_updates(edited, original.record_type, human_field_updates)
        candidate = compile_human_review_edit(
            agent_name=original.agent_name, record_type=original.record_type,
            business_date=str(edited.get("business_date") or command.get("business_date") or ""),
            source_key=command["source_key"], source_refs=refs, original_command=command,
            edited_payload=edited, reviewer=reviewer, answered_review_field_updates=human_field_updates,
        )
        preview = await preview_owner_command(db, candidate=candidate)
        return preview.normalized_command["payload"]
    old_identity = await identity_payload(formal_identity_command(original_payload))
    async def same_object(command, target_identity):
        identity = await identity_payload(command)
        same_identity = await compare(db, identity, target_identity) if compare else identity == target_identity
        if same_identity:
            return True
        # Object selection does not inherit the previous answer's authority.
        # The domain's existing source-change contract may admit the same
        # ordered object while retaining changed facts for a fresh Review.
        source_change = spec.owner_source_change_review
        return source_change is not None and await source_change(db, identity, target_identity) is not None
    # 作废时刻为空这一条 ERPNext 这边不筛，取回来在程序里筛，再截前 101 张。
    rows = [row for row in await list_decisions(
        agent_name=original.agent_name, record_type=original.record_type, source_kind="wechat",
        source_ids=[ref.split(":", 1)[1] for ref in refs], states=("current", "review_pending"),
    ) if row.invalidated_at is None][:101]
    if len(rows) > 100:
        raise BusinessAgentSourceCorrectionError("source_correction_candidate_scope_too_large")
    matches = []
    for row in rows:
        payload = decision_row_payload(row)
        command = payload.get("owner_command") or {}
        evidence = command.get("evidence") or {}
        # A previous answer/correction is not another source inference.
        if any(evidence.get(key) for key in (
            "human_override", "answered_review_resolution", "agent_correction", "source_correction",
        )) or tuple(command.get("source_refs") or ()) != refs:
            continue
        new_hashes, new_version, new_manifest = await load_source_cluster_experience_manifest(
            db, agent_name=row.agent_name, decision_id=row.decision_id, source_refs=refs)
        if (new_version != version or new_hashes != hashes or not new_manifest
                or complete_parts(new_manifest) != original_parts):
            continue
        normalized = formal_identity_command(payload)
        if await same_object(normalized, old_identity):
            matches.append((row, normalized, payload))
    if len(matches) != 1:
        raise BusinessAgentSourceCorrectionError("source_correction_candidate_not_unique")
    selected, source_command, source_payload = matches[0]
    selected_identity = await identity_payload(formal_identity_command(source_payload))
    old_rows = await list_wechat_reviews(
        source_ids=[int(ref.split(":", 1)[1]) for ref in refs],
        types=(original.record_type,), statuses=("pending",),
    )
    reverse_matches = []
    for row in old_rows:
        try:
            projection = json.loads(row.suggested_data_json or "{}")
        except (TypeError, ValueError):
            continue
        decision = await get_decision(str(projection.get("decision_id") or ""))
        # A replay may already have replaced the Review's Decision. Its own
        # current inference is still a source candidate and the same Review
        # must participate in the reverse uniqueness proof.
        if decision is None or (decision.decision_id == selected.decision_id
                                and selected.decision_id != original.decision_id):
            continue
        command = decision_row_payload(decision).get("owner_command") or {}
        old_hashes, old_version, old_manifest = await load_source_cluster_experience_manifest(
            db, agent_name=decision.agent_name, decision_id=decision.decision_id,
            source_refs=tuple(command.get("source_refs") or ()))
        if (old_version == version and old_hashes == hashes and complete_parts(old_manifest) == original_parts
                and await same_object(formal_identity_command(decision_row_payload(decision)), selected_identity)):
            reverse_matches.append(decision.decision_id)
    if reverse_matches != [original.decision_id]:
        raise BusinessAgentSourceCorrectionError("source_correction_original_object_not_unique")
    baseline = deepcopy(formal_identity_command(original_payload))
    baseline["evidence"] = deepcopy(source_command.get("evidence") or {})
    baseline["formal_context"] = deepcopy(source_command.get("formal_context") or [])
    baseline["evidence"]["correction_original_authority"] = {
        "authority": "same_source_persisted_decision",
        "original_decision_id": original.decision_id,
        "source_decision_id": selected.decision_id,
        "source_command_hash": source_command.get("command_hash"),
        "source_identity_hash_version": version,
        "source_hashes": hashes,
        "manifest_hash": manifest.get("manifest_hash"),
    }
    source_facts = deepcopy(source_command["payload"])
    source_facts["business_date"] = source_command["business_date"]
    candidate = compile_human_review_edit(
        agent_name=original.agent_name, record_type=original.record_type,
        business_date=source_command["business_date"], source_key=original.source_key,
        source_refs=refs, original_command=baseline,
        edited_payload=source_facts, reviewer=reviewer,
        override_kind="source_correction",
    )
    from .record_contract import SOURCE_RISKS
    # Owner risks are recomputed against the combined command below. Source
    # uncertainties remain independent of the old answer and cannot be lost.
    candidate = replace(candidate, business_risks=tuple(
        risk for risk in source_payload.get("business_risks") or () if risk.get("code") in SOURCE_RISKS))
    return candidate, source_payload


def _correction_cipher() -> Fernet:
    secret = str(
        settings.secret_key or "bizhub-source-correction-development-key"
    ).encode("utf-8")
    key = hashlib.sha256(
        b"bizhub-business-source-correction:v1:" + secret
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _encrypt_token(payload: dict[str, Any]) -> str:
    return _correction_cipher().encrypt(
        stable_json(payload).encode("utf-8")
    ).decode("ascii")


def _decrypt_token(token: str) -> dict[str, Any]:
    try:
        raw = _correction_cipher().decrypt(
            str(token or "").encode("ascii"),
            ttl=SOURCE_CORRECTION_TOKEN_TTL_SECONDS,
        )
        payload = json.loads(raw)
    except (
        InvalidToken,
        TypeError,
        ValueError,
        UnicodeError,
        json.JSONDecodeError,
    ) as exc:
        raise BusinessAgentSourceCorrectionError(
            "source_correction_token_invalid_or_expired"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != (
        SOURCE_CORRECTION_TOKEN_VERSION
    ):
        raise BusinessAgentSourceCorrectionError(
            "source_correction_token_contract_invalid"
        )
    return payload


async def _source_message(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
) -> SourceMessage:
    message = await load_source_message(db, int(message_id))
    if message is None:
        raise BusinessAgentSourceCorrectionError(
            "source_correction_message_not_found"
        )
    return message


async def exact_source_owner_commands(
    db: AsyncSession,
    *,
    message_id: int,
    agent_name: str,
    record_type: str | None = None,
    require_verified_readback: bool = False,
) -> list[dict[str, Any]]:
    # A consumed multi-source command owns every explicitly listed source,
    # including attachments whose ID differs from the canonical source_id.
    # 决定内容里带这个来源（ERPNext 按文字包含先缩小；是不是真在 owner_command.source_refs 里，下面逐张核）。
    expected_ref = f"wechat:{message_id}"
    rows = await list_decisions(
        source_kind="wechat", agent_name=agent_name, action="write", state="consumed",
        record_type=record_type or None, json_contains=json.dumps(expected_ref), newest_first=True,
    )
    commands: list[dict[str, Any]] = []
    for row in rows:
        decision = decision_row_payload(row)
        if require_verified_readback:
            from .business_agent_terminal_state_service import verified_consumed_owner_decision

            if not verified_consumed_owner_decision({**decision, "state": row.state}):
                continue
        command = decision.get("owner_command")
        if not isinstance(command, dict):
            continue
        if expected_ref not in {
            str(item) for item in command.get("source_refs") or []
        }:
            continue
        if not isinstance(command.get("payload"), dict):
            continue
        result = deepcopy(command)
        evidence = result.setdefault("evidence", {})
        if isinstance(evidence, dict):
            evidence["correction_original_authority"] = {
                "authority": "exact_prior_consumed_decision",
                "decision_id": str(row.decision_id),
            }
            if require_verified_readback:
                evidence["correction_original_authority"]["documents"] = (
                    (decision["readback"].get("owner_result") or {}).get("documents") or []
                )
        commands.append(result)
    return commands


async def exact_source_human_review_commands(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str | None = None,
    business_date: str,
    source_key: str,
    source_refs: tuple[str, ...],
    source_catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    """Recover an exact prior human payload for pre-Decision sources.

    This compatibility path accepts only a final payload that a human already
    approved or modified for the same source and record type.  It never treats
    the newly edited payload as the old value.
    """

    rows = await list_wechat_reviews(
        source_ids=(message_id,), statuses=("approved", "modified"),
        final_types=(record_type,) if record_type else None, newest_first=True,
    )
    commands: list[dict[str, Any]] = []
    seen_types: set[str] = set()
    for row in rows:
        row_type = str(row.final_type or "")
        if not row_type or row_type in seen_types:
            continue
        try:
            payload = json.loads(str(row.final_data_json or ""))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        authority = {
            "authority": "exact_prior_human_review",
            "review_id": int(row.id),
            "review_status": str(row.review_status or ""),
            "reviewer": str(row.reviewer or ""),
            "reviewed_at": (
                row.reviewed_at.isoformat()
                if row.reviewed_at is not None
                else None
            ),
        }
        command_hash = hashlib.sha256(
            stable_json(
                {
                    "message_id": message_id,
                    "record_type": row_type,
                    "payload": payload,
                    "authority": authority,
                }
            ).encode("utf-8")
        ).hexdigest()
        commands.append({
            "schema_version": OWNER_COMMAND_VERSION,
            "record_type": row_type,
            "business_date": business_date,
            "source_key": (
                source_key
                if record_type
                else f"{source_key}:{row_type}:{row.id}"
            ),
            "source_refs": list(source_refs),
            "source_message_ids": [message_id],
            "observation_key": source_key,
            "idempotency_key": source_key,
            "payload": deepcopy(payload),
            "evidence": {
                "source_refs": list(source_refs),
                "source_catalog": deepcopy(source_catalog),
                "field_evidence": [],
                "correction_original_authority": authority,
            },
            "formal_context": [],
            "runtime_fingerprint": runtime_fingerprint(),
            "command_hash": command_hash,
        })
        seen_types.add(row_type)
    return commands


async def _compile_source_correction(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
) -> tuple[SourceMessage, CompiledCandidateV1]:
    if not isinstance(edited_payload, dict):
        raise BusinessAgentSourceCorrectionError(
            "source_correction_payload_not_object"
        )
    message = await _source_message(db, message_id=message_id, record_type=record_type)
    try:
        agent_name = manual_wechat_agent_name(
            record_type=record_type,
            group_name=str(message.group_name or ""),
        )
        source_refs, source_catalog = await manual_wechat_sources(
            db,
            message=message,
            edited_payload=edited_payload,
            agent_name=agent_name,
        )
    except BusinessAgentManualReviewError as exc:
        raise BusinessAgentSourceCorrectionError(str(exc)) from exc
    business_date = str(
        edited_payload.get("business_date")
        or edited_payload.get("event_date")
        or edited_payload.get("date")
        or (
            message.wechat_timestamp.date().isoformat()
            if message.wechat_timestamp is not None
            else ""
        )
    ).strip()
    if not business_date:
        raise BusinessAgentSourceCorrectionError(
            "source_correction_business_date_missing"
        )
    source_key = f"source-correction:{message.id}:{record_type}"
    original_commands = await exact_source_owner_commands(
        db,
        message_id=int(message.id),
        agent_name=agent_name,
        record_type=record_type,
    )
    original_command = original_commands[0] if original_commands else None
    if original_command is None:
        review_commands = await exact_source_human_review_commands(
            db,
            message_id=int(message.id),
            record_type=record_type,
            business_date=business_date,
            source_key=source_key,
            source_refs=source_refs,
            source_catalog=source_catalog,
        )
        original_command = review_commands[0] if review_commands else None
    if original_command is None:
        raise BusinessAgentSourceCorrectionError(
            "source_correction_original_state_unavailable"
        )
    try:
        candidate = compile_human_review_edit(
            agent_name=agent_name,
            record_type=record_type,
            business_date=business_date,
            source_key=source_key,
            source_refs=source_refs,
            original_command=original_command,
            edited_payload=edited_payload,
            reviewer=reviewer,
            override_kind="source_correction",
        )
    except BusinessAgentCompileError as exc:
        raise BusinessAgentSourceCorrectionError(str(exc)) from exc
    return message, candidate


async def _inventory_delta(
    db: AsyncSession,
    *,
    message: SourceMessage,
    candidate: CompiledCandidateV1,
    normalized_payload: dict[str, Any],
) -> dict[str, Any]:
    """The stock quantities this correction moves, as its record type's module computes them."""

    spec = get_runtime_record_spec(candidate.record_type)
    reader = spec.source_correction_inventory_delta if spec is not None else None
    if reader is None:
        return {}
    return await reader(
        db,
        message_id=int(message.id),
        record_type=candidate.record_type,
        normalized_payload=normalized_payload,
    )


async def preview_source_correction(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
) -> dict[str, Any]:
    message, candidate = await _compile_source_correction(
        db,
        message_id=message_id,
        record_type=record_type,
        edited_payload=edited_payload,
        reviewer=reviewer,
    )
    preview = await preview_owner_command(db, candidate=candidate)
    normalized_payload = deepcopy(
        preview.normalized_command.get("payload") or {}
    )
    token = _encrypt_token(
        {
            "schema_version": SOURCE_CORRECTION_TOKEN_VERSION,
            "message_id": int(message.id),
            "record_type": record_type,
            "edited_payload": edited_payload,
            "reviewer": reviewer,
            "preview_token": preview.preview_token,
            "command_hash": preview.command_hash,
            "contract_fingerprint": preview.contract_fingerprint,
        }
    )
    return {
        "status": preview.status,
        "can_apply": (
            preview.status in SOURCE_CORRECTION_APPLICABLE_PREVIEW_STATUSES
        ),
        "source_message_id": int(message.id),
        "record_type": record_type,
        "normalized_facts": normalized_payload,
        "proposed_changes": deepcopy(preview.preview_result),
        # 相对现有正式记录改了哪些字段（编译时记的更正痕迹，最后一条是这次）。
        "correction_changes": deepcopy(((((preview.normalized_command.get("evidence") or {})
            .get("correction_trace") or {}).get("entries") or [{}])[-1]).get("changes") or []),
        "inventory_delta": await _inventory_delta(
            db,
            message=message,
            candidate=candidate,
            normalized_payload=normalized_payload,
        ),
        "risks": list(preview.risks),
        "expected_tables": list(preview.expected_tables),
        "command_hash": preview.command_hash,
        "correction_token": token,
        "expires_in_seconds": SOURCE_CORRECTION_TOKEN_TTL_SECONDS,
    }


async def apply_source_correction(
    db: AsyncSession,
    *,
    correction_token: str,
    authenticated_actor: str,
) -> dict[str, Any]:
    token_payload = _decrypt_token(correction_token)
    actor = str(authenticated_actor or "").strip()
    preview_reviewer = str(token_payload.get("reviewer") or "").strip()
    if not actor or preview_reviewer != actor:
        raise BusinessAgentSourceCorrectionError(
            "source_correction_actor_mismatch"
        )
    try:
        return await _apply_source_correction(db, token_payload=token_payload, actor=actor)
    except DocumentKernelError as exc:
        if exc.code != "migrated_document_permission_denied":
            raise
        raise BusinessAgentSourceCorrectionError(
            exc.detail, review_source=(int(token_payload["message_id"]), str(token_payload["record_type"])),
        ) from exc


async def _apply_source_correction(db: AsyncSession, *, token_payload: dict[str, Any], actor: str) -> dict[str, Any]:
    message, candidate = await _compile_source_correction(
        db,
        message_id=int(token_payload["message_id"]),
        record_type=str(token_payload["record_type"]),
        edited_payload=deepcopy(token_payload.get("edited_payload") or {}),
        reviewer=actor,
    )
    preview = await preview_owner_command(db, candidate=candidate)
    if (
        preview.status not in SOURCE_CORRECTION_APPLICABLE_PREVIEW_STATUSES
        or preview.preview_token != token_payload.get("preview_token")
        or preview.command_hash != token_payload.get("command_hash")
        or preview.contract_fingerprint
        != token_payload.get("contract_fingerprint")
    ):
        raise BusinessAgentSourceCorrectionError(
            "source_correction_preview_stale"
        )
    correction_inventory_delta = await _inventory_delta(
        db,
        message=message,
        candidate=candidate,
        normalized_payload=deepcopy(
            preview.normalized_command.get("payload") or {}
        ),
    )
    reviewer = actor
    try:
        decision, final_preview, readback = await apply_human_candidate_once(
            db,
            candidate=candidate,
            preview=preview,
            reviewer=reviewer,
            original_decision_id=(
                "source-correction-preview:"
                + str(token_payload.get("command_hash") or "")
            ),
        )
    except (
        BusinessAgentManualReviewError,
        BusinessAgentOwnerStateChanged,
    ) as exc:
        raise BusinessAgentSourceCorrectionError(str(exc)) from exc
    if decision.action == "review":
        projection = await project_business_agent_review_v2(
            db,
            decision=decision,
            candidate=candidate,
            preview=final_preview,
        )
        return {
            "status": "still_blocked",
            "decision_id": decision.decision_id,
            "review_projection": projection,
            "risks": list(final_preview.risks),
        }

    audit_payload = {
        "schema_version": SOURCE_CORRECTION_AUDIT_VERSION,
        "decision_id": decision.decision_id,
        "source_refs": list(candidate.source_refs),
        "record_type": candidate.record_type,
        "owner_command_hash": final_preview.command_hash,
        "correction_trace": deepcopy(
            (
                final_preview.normalized_command.get("evidence")
                or {}
            ).get("correction_trace")
            or {
                "schema_version": CORRECTION_TRACE_VERSION,
                "entries": [],
            }
        ),
        "correction_context": {
            "requested_facts": deepcopy(
                final_preview.normalized_command.get("payload") or {}
            ),
            "owner_proposed_changes": deepcopy(
                final_preview.preview_result
            ),
            "inventory_delta": correction_inventory_delta,
        },
        "readback": readback,
    }
    await insert_review(
        WechatReview(
            wechat_message_id=int(message.id),
            suggested_type=candidate.record_type,
            suggested_data_json=stable_json(audit_payload),
            reviewer=reviewer,
            review_status="modified",
            final_type=candidate.record_type,
            final_data_json=stable_json(
                final_preview.normalized_command.get("payload") or {}
            ),
            reviewed_at=utc_now(),
        )
    )
    await db.flush()
    return {
        "status": "applied",
        "decision_id": decision.decision_id,
        "record_type": candidate.record_type,
        "source_message_id": int(message.id),
        "owner_command_hash": final_preview.command_hash,
        "readback": readback,
    }
