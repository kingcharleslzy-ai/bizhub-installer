"""Human edit path that reuses the typed compiler and exact formal owner."""

from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from decimal import Decimal
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import SourceMessage, load_source_messages, save_parse_state
from backend.timeutils import utc_now
from .business_agent_typed_command_compiler import (
    OWNER_COMMAND_VERSION,
    BusinessAgentCompileError,
    CompiledCandidateV1,
    _human_edit_fact_projection,
    compile_human_review_edit,
)
from .business_agent_decision_v2_service import (
    build_decision_v2_payload,
    decision_journal,
    _decision_row,
    invalidate_decision_v2,
)
from .business_agent_deterministic_context import (
    close_deterministic_business_context,
)
from .compiler_policy import compiler_policy
from .business_text_catalog import is_semantic_agent_of_kind
from .business_agent_owner import (
    BusinessAgentOwnerStateChanged,
    OwnerPreviewV1,
    apply_owner_command,
    preview_owner_command,
    readback_owner_apply,
)
from .business_agent_review_v2_service import (
    project_business_agent_review_v2,
)
from .business_agent_review_alias_remembering import (
    remember_review_confirmed_aliases,
    review_alias_corrections,
)
from .business_agent_wechat_review_experience import (
    reconcile_wechat_message_after_review_resolution,
    wechat_agent_name_for_group,
)
from .business_agent_registry import (
    REVIEW_VERSION,
    runtime_fingerprint,
    get_runtime_record_spec,
    stable_json,
)

from .prepared_owner_execution import (ExecutionAuthorization, OwnerPlan, OwnerEffect, VerifiedReadback, PreparedOwnerExecutionError, execute_prepared_owner)
from .read_decision_store import DecisionRecord, get_decision
from .review_todo_store import MailReview, WechatReview, get_wechat_review, list_reviews, save_review


logger = logging.getLogger(__name__)


class BusinessAgentManualReviewError(RuntimeError):
    pass


def _hash(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def manual_wechat_agent_name(
    *,
    record_type: str,
    group_name: str,
) -> str:
    spec = get_runtime_record_spec(record_type)
    if spec is None:
        raise BusinessAgentManualReviewError(
            f"manual_review_record_type_unregistered:{record_type}"
        )
    preferred = wechat_agent_name_for_group(group_name) or ""
    if preferred in spec.agents:
        return preferred
    non_mail = [
        agent for agent in spec.agents if not is_semantic_agent_of_kind(agent, "mail")
    ]
    if len(non_mail) == 1:
        return non_mail[0]
    raise BusinessAgentManualReviewError(
        f"manual_review_agent_scope_ambiguous:{record_type}:{group_name}"
    )


async def _validated_wechat_sources(
    db: AsyncSession,
    *,
    source_ids: list[int],
    agent_name: str,
    primary_source_id: int | None = None,
) -> tuple[
    tuple[str, ...],
    dict[str, dict[str, Any]],
    dict[int, SourceMessage],
]:
    source_ids = list(
        dict.fromkeys(int(item) for item in source_ids if int(item) > 0)
    )
    if primary_source_id in source_ids:
        source_ids.remove(primary_source_id)
        source_ids.insert(0, primary_source_id)
    if not source_ids or len(source_ids) > 20:
        raise BusinessAgentManualReviewError(
            "manual_review_source_set_invalid"
        )
    by_id = await load_source_messages(db, source_ids)
    rows = list(by_id.values())
    if set(by_id) != set(source_ids):
        raise BusinessAgentManualReviewError(
            "manual_review_source_set_incomplete"
        )
    services = compiler_policy().services
    allowed_groups = (
        {services.growth_wechat_group_name}
        if agent_name == "growth-image-agent"
        else {services.processing_wechat_group_name}
        if agent_name == "processing-chain-agent"
        else services.trade_wechat_group_names
    )
    dates = {
        row.wechat_timestamp.date().isoformat()
        for row in rows
        if row.wechat_timestamp is not None
    }
    groups = {str(row.group_name or "") for row in rows}
    if (
        any(str(row.group_name or "") not in allowed_groups for row in rows)
        or len(groups) != 1
        or len(dates) > 1
    ):
        raise BusinessAgentManualReviewError(
            "manual_review_source_scope_invalid"
        )
    source_refs = tuple(
        f"wechat:{source_id}" for source_id in source_ids
    )
    return source_refs, {
        f"wechat:{source_id}": {
            "message_id": source_id,
            "source_message_id": by_id[source_id].source_message_id,
            "msg_type": by_id[source_id].msg_type,
            "attachment_refs": [],
        }
        for source_id in source_ids
    }, by_id


async def manual_wechat_sources(
    db: AsyncSession,
    *,
    message: SourceMessage,
    edited_payload: dict[str, Any],
    agent_name: str,
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    source_ids = ([int(message.id)] if edited_payload.get("source_message_ids") is None else [])
    for raw_id in edited_payload.get("source_message_ids") or []:
        try:
            source_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if source_id > 0 and source_id not in source_ids:
            source_ids.append(source_id)
    source_refs, source_catalog, _ = await _validated_wechat_sources(
        db,
        source_ids=source_ids,
        agent_name=agent_name,
        primary_source_id=int(message.id),
    )
    return source_refs, source_catalog


async def _refresh_human_review_formal_context(
    db: AsyncSession,
    *,
    agent_name: str,
    record_type: str,
    business_date: str,
    edited_payload: dict[str, Any],
    source_refs: tuple[str, ...],
    source_catalog: dict[str, dict[str, Any]],
    source_scope: str,
) -> list[dict[str, Any]] | None:
    """Re-run registered deterministic relation closure after a human edit.

    This adapter intentionally exposes only typed source facts to the same
    server-owned context planner used by the semantic runtime (客户、原单等正式对象和自动读单同一套认法).
    It does not accept a caller-supplied formal ID or create a second relation rule.  The facts are
    the edit projected into the record's fact vocabulary (the same projection the compiler uses):
    root scalars as candidate facts, each list of rows as items of that collection.
    """

    projected = _human_edit_fact_projection(record_type=record_type, business_date=business_date,
                                            payload=deepcopy(edited_payload))

    def typed(value: Any) -> dict[str, Any]:
        # 和读单事实同一种取值栏：布尔、整数、数、文字
        if isinstance(value, bool):
            return {"boolean_value": value}
        if isinstance(value, int):
            return {"integer_value": value}
        if isinstance(value, (float, Decimal)):
            return {"number_value": float(value)}
        return {"text_value": str(value)}

    def scalar_facts(row: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"field": field, **typed(value)} for field, value in row.items()
                if value not in (None, "") and not isinstance(value, (dict, list))]

    facts = scalar_facts(projected)
    items = [{"item_ref": f"{field}[{index}]", "collection": field, "facts": scalar_facts(row)}
             for field, rows in projected.items() if isinstance(rows, list)
             for index, row in enumerate(rows) if isinstance(row, dict)]
    context_result = await close_deterministic_business_context(
        db,
        agent_name=agent_name,
        semantic_payload={
            "business_date": business_date,
            "candidates": [
                {
                    "candidate_ref": "human_review_edit",
                    "record_type": record_type,
                    "source_refs": list(source_refs),
                    "facts": facts,
                    "items": items,
                    "evidence": [],
                }
            ],
        },
        source_catalog=source_catalog,
        source_scope=source_scope,
    )
    if context_result.failures:
        failure = context_result.failures[0]
        raise BusinessAgentManualReviewError(
            "human_review_deterministic_context_failed:"
            f"{failure.category}:{failure.reason}"
        )
    if not isinstance(context_result.tool_bundle, dict):
        return []
    return [
        deepcopy(item)
        for item in context_result.tool_bundle.get("results") or []
        if isinstance(item, dict)
    ]


async def _retracted_semantic_parent_decision_id(
    db: AsyncSession,
    *,
    review: WechatReview,
    agent_name: str,
    record_type: str,
    source_refs: tuple[str, ...],
) -> str | None:
    """Recover exact lineage for a manual replacement of a retracted Review."""

    prior_reviews = await list_reviews(
        "wechat", source_ids=[review.wechat_message_id], id_below=review.id, statuses=["retracted"],
        newest_first=True,
    )
    expected_refs = set(source_refs)
    for prior_review in prior_reviews:
        payload = _json_object(prior_review.suggested_data_json)
        if payload.get("schema_version") != REVIEW_VERSION:
            continue
        parent_record_type = str(
            payload.get("record_type")
            or prior_review.final_type
            or prior_review.suggested_type
            or ""
        ).strip()
        parent_refs = {
            str(item).strip()
            for item in payload.get("source_refs") or ()
            if str(item).strip()
        }
        if parent_record_type != record_type or parent_refs != expected_refs:
            continue
        decision_id = str(payload.get("decision_id") or "").strip()
        if not decision_id:
            continue
        decision = await get_decision(decision_id)
        if decision is not None and decision.agent_name == agent_name and decision.record_type == record_type:
            return decision.decision_id
    return None


async def _decision_for_review(
    db: AsyncSession,
    *,
    review_payload: dict[str, Any],
) -> DecisionRecord:
    decision_id = str(review_payload.get("decision_id") or "")
    if not decision_id:
        raise BusinessAgentManualReviewError(
            "business_agent_review_decision_missing"
        )
    row = await get_decision(decision_id)
    if row is None:
        raise BusinessAgentManualReviewError(
            "business_agent_review_decision_not_found"
        )
    return row


def _decision_json(row: DecisionRecord) -> dict[str, Any]:
    return _json_object(row.decision_json)


def terminal_wechat_parse_status(
    *,
    record_type: str,
    normalized_payload: dict[str, Any],
) -> str:
    if (
        record_type == "customer_order"
        and str(
            normalized_payload.get("fulfillment_status")
            or "pending_fulfillment"
        )
        in {"pending_fulfillment", "pending"}
    ):
        return "pending_fulfillment"
    return "reviewed"


def _human_decision_payload(
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    reviewer: str,
    original_decision_id: str,
) -> dict[str, Any]:
    payload = build_decision_v2_payload(
        candidate=candidate,
        preview=preview,
        model=f"human_review:{reviewer}",
        usage={
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
        },
        model_call_count=0,
        context_call_count=0,
        observation_hash=_hash(
            {
                "human_edit": candidate.command["payload"],
                "reviewer": reviewer,
            }
        ),
        tool_bundle_hash=None,
    )
    payload["human_override"] = {
        "reviewer": reviewer,
        "original_decision_id": original_decision_id,
        "runtime_fingerprint": runtime_fingerprint(),
    }
    return payload


class _PreparedHumanOwner:
    def __init__(self, db, candidate, plan):
        self.db, self.candidate, self.plan = db, candidate, plan

    async def preview(self):
        return self.plan

    async def apply(self, plan):
        operation = self.db.info.get("answered_review_operation")
        if operation is not None:
            await operation.owner_will_write(plan, self.candidate)
        result = await apply_owner_command(self.db, candidate=self.candidate, preview=plan.preview)
        if operation is not None and result.status == "applied":
            await operation.record(phase="written_unverified", effect=result.to_payload())
        return OwnerEffect(result.status, result)

    async def readback(self, plan, effect):
        result = await readback_owner_apply(self.db, candidate=self.candidate, preview=plan.preview, apply_result=effect.result)
        return VerifiedReadback(result.verified, result.mismatches, result.to_payload())


async def apply_human_candidate_once(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    reviewer: str,
    original_decision_id: str,
) -> tuple[
    DecisionRecord,
    OwnerPreviewV1,
    dict[str, Any] | None,
]:
    non_write_readback = {"schema_version": "owner_readback.v1", "status": "human_non_write_terminal", "verified": True}
    if preview.status == "duplicate" and (candidate.command.get("evidence") or {}).get("answer_recovery"):
        effect = await apply_owner_command(db, candidate=candidate, preview=preview)
        verified = await readback_owner_apply(db, candidate=candidate, preview=preview, apply_result=effect)
        if effect.status != "duplicate" or not verified.verified:
            raise BusinessAgentManualReviewError("review_answer_recovery_duplicate_not_verified")
        non_write_readback = verified.to_payload()
    plan = OwnerPlan(_human_decision_payload(
        candidate=candidate, preview=preview, reviewer=reviewer,
        original_decision_id=original_decision_id,
    ), preview.status, preview.preview_token, preview.command_hash, preview,
        non_write_readback)
    owner = _PreparedHumanOwner(db, candidate, plan)
    try:
        execution = await execute_prepared_owner(journal=decision_journal(db), owner=owner,
            authorization=ExecutionAuthorization("confirmed", f"human_review:{reviewer}", f"human_review:{reviewer}", preview.preview_token),
            initial_plan=plan)
    except PreparedOwnerExecutionError as exc:
        if exc.code == "owner_apply_non_applied":
            raise BusinessAgentManualReviewError(f"human_owner_apply_status_invalid:{exc.effect.status}") from exc
        if exc.code == "owner_readback_failed":
            logger.warning("human review owner readback failed: %s", json.dumps({
                "source_refs": list(candidate.source_refs), "record_type": candidate.record_type,
                "mismatches": list(exc.readback.mismatches)}, ensure_ascii=False, default=str, sort_keys=True))
            raise BusinessAgentManualReviewError("human_owner_readback_failed:" + ",".join(item["check"] for item in exc.readback.mismatches)) from exc
        raise
    decision = await _decision_row(db, execution.decision["decision_id"])
    readback = execution.readback
    if readback is not None and readback.get("status") == "human_non_write_terminal":
        readback = {"verified": True, "status": "human_non_write_terminal"}
    return decision, preview, readback


@dataclass(frozen=True)
class HumanOwnerOutcome:
    """One human-confirmed candidate after Owner preview/apply/readback."""

    decision: DecisionRecord
    preview: OwnerPreviewV1
    readback: dict[str, Any] | None
    still_blocked: dict[str, Any] | None = None


async def recover_answered_owner(db, *, receipt, review, message, reviewer):
    """用原决定、原命令和负责方的正式回读补结案。此路径没有业务写账调用。"""
    from .business_agent_owner import OwnerApplyResultV1
    from .business_agent_owner_execution import (
        _candidate_from_persisted_decision, _owner_preview_from_persisted_decision,
    )
    from backend.kernel.runtime.public import preview_only

    decision = await get_decision(receipt["decision_id"])
    if decision is None or decision.source_key != receipt["source_key"]:
        return None
    original_id = receipt["original_decision"]
    payload = _decision_json(decision)
    override = payload.get("human_override") or {}
    if (override.get("reviewer") != reviewer or override.get("original_decision_id") != original_id
            or _json_object(review.suggested_data_json).get("decision_id") != original_id
            or review.review_status not in {"pending", "modified"}
            or (review.review_status == "modified" and review.reviewer != reviewer)):
        return None
    candidate = _candidate_from_persisted_decision(decision)
    plan = _owner_preview_from_persisted_decision(decision)
    if (list(candidate.source_refs) != receipt["source_refs"] or receipt["source"] not in candidate.source_refs
            or plan.command_hash != receipt["command_hash"]):
        return None
    with preview_only():
        current = await preview_owner_command(db, candidate=candidate)
        if current.command_hash != plan.command_hash or current.idempotency_key != plan.idempotency_key:
            return None
        proof = current.preview_result or {}
        if (current.status != "duplicate" or proof.get("outcome") != "same_source"
                or not (proof.get("existing_document") or {}).get("document_id")):
            return None
        if receipt.get("effect"):
            effect = OwnerApplyResultV1(**receipt["effect"])
            original_docs = effect.owner_result.get("documents") or []
            if isinstance(original_docs, dict):
                original_docs = original_docs.values()
            found = [proof["existing_document"], *(proof.get("existing_documents") or [])]
            found_names = {str(doc["document_id"]) for doc in found if isinstance(doc, dict) and doc.get("document_id")}
            if any(str(name) not in found_names for name in original_docs):
                return None
        else:
            effect = OwnerApplyResultV1("owner_apply_result.v1", "duplicate", plan.command_hash,
                                        plan.preview_token, proof)
        verified = await readback_owner_apply(db, candidate=candidate, preview=plan, apply_result=effect)
    if not verified.verified:
        return None
    readback = verified.to_payload()
    journal = decision_journal(db)
    actor = f"human_review:{reviewer}"
    if decision.state == "current":
        await journal.reserve(decision_id=decision.decision_id, command_hash=plan.command_hash,
                              authorized_by=actor, allow_context_reconciliation=decision.action == "context")
    elif decision.state not in {"applying", "consumed"}:
        return None
    if decision.state != "consumed":
        await journal.finalize(decision_id=decision.decision_id, readback=readback, consumed_by=actor)
        decision = await _decision_row(db, decision.decision_id)
    outcome = HumanOwnerOutcome(decision, plan, readback)
    await close_wechat_review_after_owner(
        db, review=review, message=message, outcome=outcome, record_type=candidate.record_type,
        terminal_review_status="modified", reviewer=reviewer, reviewer_label=actor, agent_name=candidate.agent_name,
        original_decision_id=original_id,
    )
    return _applied_result(outcome)


async def answered_owner_written(db, *, receipt) -> bool | None:
    """中断的续办写没写进账：按原决定的命令只读预览，负责方认出同来源已入账为 True，
    判为新单（账上没有）为 False，原决定缺失或对不上认不清为 None。此路径没有业务写账调用。"""
    from .business_agent_owner_execution import (
        _candidate_from_persisted_decision, _owner_preview_from_persisted_decision,
    )
    from backend.kernel.runtime.public import preview_only

    if not receipt.get("decision_id"):
        return None
    decision = await get_decision(receipt["decision_id"])
    if decision is None or decision.source_key != receipt.get("source_key"):
        return None
    candidate = _candidate_from_persisted_decision(decision)
    plan = _owner_preview_from_persisted_decision(decision)
    if plan.command_hash != receipt.get("command_hash"):
        return None
    with preview_only():
        current = await preview_owner_command(db, candidate=candidate)
    if current.command_hash != plan.command_hash:
        return None
    # 负责方认出同来源已入账即 duplicate；预览仍要写（ready）就是原执行没写进账。
    return {"duplicate": True, "ready": False}.get(current.status)


async def apply_human_candidate_through_owner(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    reviewer: str,
    original_decision_id: str,
    target_wechat_review_id: int | None = None,
    not_reproducible_code: str = "human_owner_state_change_not_reproducible",
) -> HumanOwnerOutcome:
    """Preview, apply once, re-preview once on Owner drift, project a block.

    Shared by every human/verified review terminal so the stale-preview retry
    and the still-blocked Review projection have one implementation.
    """

    preview = await preview_owner_command(db, candidate=candidate)
    try:
        decision, final_preview, readback = await apply_human_candidate_once(
            db, candidate=candidate, preview=preview, reviewer=reviewer,
            original_decision_id=original_decision_id,
        )
    except BusinessAgentOwnerStateChanged:
        refreshed = await preview_owner_command(db, candidate=candidate)
        if refreshed.preview_token == preview.preview_token:
            raise BusinessAgentManualReviewError(not_reproducible_code)
        decision, final_preview, readback = await apply_human_candidate_once(
            db, candidate=candidate, preview=refreshed, reviewer=reviewer,
            original_decision_id=original_decision_id,
        )
    if decision.action != "review":
        return HumanOwnerOutcome(decision, final_preview, readback)
    projection_kwargs: dict[str, Any] = {}
    if target_wechat_review_id is not None:
        projection_kwargs["target_wechat_review_id"] = target_wechat_review_id
    projection = await project_business_agent_review_v2(
        db, decision=decision, candidate=candidate, preview=final_preview,
        **projection_kwargs,
    )
    return HumanOwnerOutcome(decision, final_preview, readback, {
        "status": "still_blocked",
        "decision_id": decision.decision_id,
        "review_projection": projection,
        "risks": list(final_preview.risks),
    })


async def close_wechat_review_after_owner(
    db: AsyncSession,
    *,
    review: WechatReview,
    message: SourceMessage,
    outcome: HumanOwnerOutcome,
    record_type: str,
    terminal_review_status: str,
    reviewer: str,
    reviewer_label: str,
    agent_name: str,
    original_decision_id: str | None,
    answer_recovery_message: SourceMessage | None = None,
) -> dict[str, Any]:
    """Close the review with the normalized payload and reconcile the source."""

    normalized_payload = outcome.preview.normalized_command["payload"]
    review.review_status = terminal_review_status
    review.reviewer = reviewer
    review.reviewed_at = utc_now()
    review.final_type = record_type
    review.final_data_json = stable_json(normalized_payload)
    await save_review(review)
    reconcile_kwargs: dict[str, Any] = {
        "resolved_review": review,
        "original_decision_id": original_decision_id,
        "agent_name": agent_name,
        "reviewer_label": reviewer_label,
        "terminal_parsed_type": record_type,
        "terminal_parsed_data_json": review.final_data_json,
        "terminal_parse_status": terminal_wechat_parse_status(
            record_type=record_type, normalized_payload=normalized_payload,
        ),
    }
    message_projection = await reconcile_wechat_message_after_review_resolution(
        db, message=message, **reconcile_kwargs,
    )
    if answer_recovery_message is not None:
        from .business_agent_review_v2_service import reconcile_review_projections_for_source
        await reconcile_review_projections_for_source(db, source_kind="wechat",
            source_id=int(answer_recovery_message.id), active_review_ids={int(review.id)},
            lifecycle_reason_code="explicit_answer_recovery_owner_verified")
        message_projection = await reconcile_wechat_message_after_review_resolution(
            db, message=answer_recovery_message, **reconcile_kwargs,
        )
    await db.flush()
    return message_projection


def _applied_result(outcome: HumanOwnerOutcome) -> dict[str, Any]:
    return {
        "status": "applied",
        "decision_id": outcome.decision.decision_id,
        "action": outcome.decision.action,
        "readback": outcome.readback,
        "owner_command_hash": outcome.preview.command_hash,
    }


async def _bind_review_answer_recovery(db, *, review, message, candidate, context, field_updates, reviewer):
    """Prove an explicit legacy question replacement through both Owner previews."""
    from .answered_review_execution_service import _set_existing_pointer
    from .business_agent_typed_command_compiler import _project_to_schema
    old = await get_wechat_review(context["old"]["review_id"])
    if (old is None or old.review_status != "pending" or old.wechat_message_id != message.id
            or old.suggested_type != candidate.record_type):
        raise BusinessAgentManualReviewError("review_answer_recovery_old_object_mismatch")
    expected = context["old"]["field_values"]
    if set(field_updates) != set(expected) or any(str(field_updates[k]) != str(v) for k, v in expected.items()):
        raise BusinessAgentManualReviewError("review_answer_recovery_field_scope_mismatch")
    old_payload = _json_object(old.suggested_data_json)
    old_decision = await _decision_for_review(db, review_payload=old_payload)
    old_raw = _decision_json(old_decision)
    old_command = deepcopy(old_raw.get("owner_command") or {})
    if (old_decision.record_type != candidate.record_type or old_decision.source_kind != "wechat"
            or str(old_decision.source_id) != str(message.id)
            or tuple(old_command.get("source_refs") or ()) != candidate.source_refs):
        raise BusinessAgentManualReviewError("review_answer_recovery_old_source_mismatch")
    old_facts = deepcopy(old_command.get("payload") or {})
    for pointer, value in field_updates.items():
        _set_existing_pointer(old_facts, pointer, value)
    old_candidate = compile_human_review_edit(agent_name=old_decision.agent_name,
        record_type=candidate.record_type, business_date=str(old_facts.get("business_date") or old_command.get("business_date")),
        source_key=old_decision.source_key, source_refs=candidate.source_refs,
        original_command=old_command, edited_payload=old_facts, reviewer=reviewer,
        answered_review_field_updates=field_updates)
    old_preview = await preview_owner_command(db, candidate=old_candidate)
    new_preview = await preview_owner_command(db, candidate=candidate)
    schema = get_runtime_record_spec(candidate.record_type, agent_name=candidate.agent_name).facts_schema
    if (old_preview.status not in {"ready", "duplicate"} or new_preview.status not in {"ready", "duplicate"}
            or _project_to_schema(old_preview.normalized_command["payload"], schema)
            != _project_to_schema(new_preview.normalized_command["payload"], schema)):
        raise BusinessAgentManualReviewError("review_answer_recovery_owner_object_or_facts_mismatch")
    proof = {"original_review_id": old.id, "original_decision_id": old_decision.decision_id,
        "original_answer_id": context["old"]["answer_id"], "original_feedback_id": context["old"]["feedback_id"],
        "replacement_review_id": review.id, "replacement_answer_id": context["new"]["answer_id"],
        "replacement_feedback_id": context["new"]["feedback_id"], "field_updates": deepcopy(field_updates),
        "original_question": context["old"]["question"], "replacement_question": context["new"]["question"],
        "original_decision_digest": _hash(old_raw), "original_source_identity_legacy": True,
        "owner_object_facts_hash": _hash(_project_to_schema(new_preview.normalized_command["payload"], schema)),
        "source_kind": "wechat", "source_id": str(message.id), "record_type": candidate.record_type}
    command = deepcopy(candidate.command)
    command.setdefault("evidence", {})["answer_recovery"] = proof
    return compile_human_review_edit(agent_name=candidate.agent_name, record_type=candidate.record_type,
        business_date=candidate.business_date, source_key=command["source_key"],
        source_refs=candidate.source_refs, original_command=command,
        edited_payload=command["payload"], reviewer=reviewer, answered_review_field_updates=field_updates)


async def prepare_business_agent_review_edit(
    *,
    db: AsyncSession,
    review: WechatReview,
    message: SourceMessage,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
    answered_review_field_updates: dict[str, Any] | None = None,
    source_correction_candidate: CompiledCandidateV1 | None = None,
    answered_review_action: dict[str, Any] | None = None,
) -> tuple[CompiledCandidateV1, DecisionRecord, tuple[str, ...], dict[int, SourceMessage], list[int]]:
    """Build the exact typed command shared by read-only preview and apply."""

    review_payload = _json_object(review.suggested_data_json)
    if review_payload.get("schema_version") != REVIEW_VERSION:
        raise BusinessAgentManualReviewError(
            "business_agent_review_contract_required"
        )
    original_decision = await _decision_for_review(
        db,
        review_payload=review_payload,
    )
    original_payload = _decision_json(original_decision)
    raw_original_command = original_payload.get("owner_command")
    if not isinstance(raw_original_command, dict):
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_owner_command_missing"
        )
    original_source_refs = tuple(
        str(item) for item in review_payload.get("source_refs") or []
    )
    source_refs = original_source_refs
    source_rows = {int(message.id): message}
    original_command = deepcopy(raw_original_command)
    if source_correction_candidate is not None:
        # This internal command is selected/proven by the source correction
        # service; the MCP caller cannot submit a command or Decision ID here.
        original_command = deepcopy(source_correction_candidate.command)
    explicit_source_ids: list[int] = []
    raw_explicit_source_ids = edited_payload.get("source_message_ids")
    if raw_explicit_source_ids is not None:
        if not isinstance(raw_explicit_source_ids, list):
            raise BusinessAgentManualReviewError(
                "business_agent_review_source_message_ids_invalid"
            )
        for raw_id in raw_explicit_source_ids:
            try:
                source_id = int(raw_id)
            except (TypeError, ValueError) as exc:
                raise BusinessAgentManualReviewError(
                    "business_agent_review_source_message_ids_invalid"
                ) from exc
            if source_id <= 0:
                raise BusinessAgentManualReviewError(
                    "business_agent_review_source_message_ids_invalid"
                )
            if source_id not in explicit_source_ids:
                explicit_source_ids.append(source_id)
        if not explicit_source_ids:
            raise BusinessAgentManualReviewError(
                "business_agent_review_source_set_empty"
            )
        source_refs, source_catalog, source_rows = (
            await _validated_wechat_sources(
                db,
                source_ids=explicit_source_ids,
                agent_name=original_decision.agent_name,
                primary_source_id=int(message.id),
            )
        )
        if not set(source_refs).intersection(original_source_refs):
            raise BusinessAgentManualReviewError(
                "business_agent_review_source_set_unrelated"
            )
        evidence = original_command.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {}
            original_command["evidence"] = evidence
        catalog = evidence.get("source_catalog")
        if not isinstance(catalog, dict):
            catalog = {}
            evidence["source_catalog"] = catalog
        catalog.update(source_catalog)
    business_date = str(
        edited_payload.get("business_date")
        or original_command.get("business_date")
        or ""
    )
    command_evidence = original_command.get("evidence")
    current_source_catalog = (
        deepcopy(command_evidence.get("source_catalog"))
        if isinstance(command_evidence, dict)
        and isinstance(command_evidence.get("source_catalog"), dict)
        else {}
    )
    # 业务代理审核单原本就带着读单那一轮的正式上下文；只有片退货改了原单线索要按改后的重认（原有范围不变）
    refreshed_formal_context = None if record_type != "slice_sales_return" else await _refresh_human_review_formal_context(
        db,
        agent_name=original_decision.agent_name,
        record_type=record_type,
        business_date=business_date,
        edited_payload=edited_payload,
        source_refs=source_refs,
        source_catalog=current_source_catalog,
        source_scope=str(message.group_name or ""),
    )
    if refreshed_formal_context is not None:
        original_command["formal_context"] = refreshed_formal_context
    candidate = compile_human_review_edit(
        agent_name=original_decision.agent_name,
        record_type=record_type,
        business_date=business_date,
        source_key=original_decision.source_key,
        source_refs=source_refs,
        original_command=original_command,
        edited_payload=edited_payload,
        reviewer=reviewer,
        answered_review_field_updates=answered_review_field_updates,
        answered_review_action=answered_review_action,
    )

    return candidate, original_decision, source_refs, source_rows, explicit_source_ids


async def apply_business_agent_review_edit(
    *,
    db: AsyncSession,
    review: WechatReview,
    message: SourceMessage,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
    terminal_review_status: str = "approved",
    authenticated_actor: str | None = None,
    answered_review_field_updates: dict[str, Any] | None = None,
    source_correction_candidate: CompiledCandidateV1 | None = None,
    answer_recovery_context: dict[str, Any] | None = None,
    answered_review_action: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply one human correction without the retired generic review writer."""

    if review.review_status != "pending" and not (answer_recovery_context and review.review_status in {"approved", "modified"}):
        raise BusinessAgentManualReviewError(
            "business_agent_review_not_pending"
        )
    if terminal_review_status not in {"approved", "modified"}:
        raise BusinessAgentManualReviewError(
            "business_agent_review_terminal_status_invalid"
        )
    candidate, original_decision, source_refs, source_rows, explicit_source_ids = await prepare_business_agent_review_edit(
        db=db, review=review, message=message, record_type=record_type, edited_payload=edited_payload,
        reviewer=reviewer, answered_review_field_updates=answered_review_field_updates,
        source_correction_candidate=source_correction_candidate, answered_review_action=answered_review_action,
    )
    review_payload = _json_object(review.suggested_data_json)
    if answer_recovery_context is not None:
        candidate = await _bind_review_answer_recovery(db, review=review, message=message,
            candidate=candidate, context=answer_recovery_context,
            field_updates=answered_review_field_updates or {}, reviewer=reviewer)
    outcome = await apply_human_candidate_through_owner(
        db,
        candidate=candidate,
        reviewer=reviewer,
        original_decision_id=original_decision.decision_id,
        target_wechat_review_id=int(review.id),
    )
    if outcome.still_blocked is not None:
        return outcome.still_blocked
    readback = outcome.readback

    resolved_message = message
    if int(message.id) not in source_rows:
        resolved_message = source_rows[explicit_source_ids[0]]
        review.wechat_message_id = int(resolved_message.id)
        await save_parse_state(
            message,
            "skipped",
            parsed_type="ignore",
            parsed_data_json=stable_json(
                {
                    "schema_version": (
                        "business_agent_manual_source_resolution.v1"
                    ),
                    "resolution": "excluded_from_confirmed_candidate",
                    "review_id": int(review.id),
                    "selected_source_refs": list(source_refs),
                }
            ),
            parse_confidence=None,
        )
    alias_outcome: dict[str, Any] = {
        "remembered": [],
        "notes": [],
        "conflicts": [],
    }
    if (
        answered_review_field_updates is None
        and isinstance(readback, dict)
        and readback.get("verified") is True
        and readback.get("status") != "human_non_write_terminal"
    ):
        editable_command = review_payload.get("editable_owner_command")
        editable_payload = (
            editable_command.get("payload")
            if isinstance(editable_command, dict)
            and isinstance(editable_command.get("payload"), dict)
            else None
        )
        # The answered-review terminal remembers its own aliases after the
        # readback; every other human terminal remembers them here.
        alias_outcome = await remember_review_confirmed_aliases(
            db,
            corrections=review_alias_corrections(
                original_payload=editable_payload,
                final_payload=outcome.preview.normalized_command["payload"],
            ),
            source_scope=str(resolved_message.group_name or ""),
            reviewer=reviewer,
            source_key_prefix=f"wechat-review:{int(review.id)}",
        )
    message_projection = await close_wechat_review_after_owner(
        db,
        review=review,
        message=resolved_message,
        outcome=outcome,
        record_type=record_type,
        terminal_review_status=terminal_review_status,
        reviewer=reviewer,
        reviewer_label=f"human_review:{reviewer}",
        agent_name=original_decision.agent_name,
        original_decision_id=original_decision.decision_id,
        answer_recovery_message=(
            message if answer_recovery_context is not None else None
        ),
    )
    return {
        **_applied_result(outcome),
        "resolved_message_id": int(resolved_message.id),
        "excluded_primary_message_id": (
            int(message.id)
            if int(message.id) != int(resolved_message.id)
            else None
        ),
        "remembered_master_data_aliases": alias_outcome["remembered"],
        "alias_notes": alias_outcome["notes"],
        **message_projection,
    }


async def _workbench_candidate(
    db: AsyncSession,
    *,
    review_id: int,
    message: SourceMessage,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
) -> tuple[CompiledCandidateV1, str, tuple[str, ...]]:
    """Compile one workbench editor payload into the Owner candidate."""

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
    business_date = str(
        edited_payload.get("business_date")
        or edited_payload.get("event_date")
        or edited_payload.get("date")
        or (
            message.wechat_timestamp.date().isoformat()
            if message.wechat_timestamp is not None
            else ""
        )
    )
    if not business_date:
        raise BusinessAgentManualReviewError(
            "manual_workbench_business_date_missing"
        )
    source_key = (
        f"manual-workbench:{message.id}:{record_type}"
    )
    original_command = {
        "schema_version": OWNER_COMMAND_VERSION,
        "record_type": record_type,
        "business_date": business_date,
        "source_key": source_key,
        "source_refs": list(source_refs),
        "source_message_ids": [
            int(source_ref.split(":", 1)[1])
            for source_ref in source_refs
        ],
        "observation_key": (
            f"manual-workbench:{review_id}:{record_type}"
        ),
        "idempotency_key": (
            f"manual-workbench:{review_id}:{record_type}"
        ),
        "payload": edited_payload,
        "evidence": {
            "source_refs": list(source_refs),
            "source_catalog": source_catalog,
            "field_evidence": [],
        },
        # 工作台补记没有读单那一轮：客户、原单等正式对象按改后的内容，用读单同一套认法当场认一遍
        "formal_context": await _refresh_human_review_formal_context(
            db, agent_name=agent_name, record_type=record_type, business_date=business_date,
            edited_payload=edited_payload, source_refs=tuple(source_refs), source_catalog=source_catalog,
            source_scope=str(message.group_name or "")),
        "runtime_fingerprint": runtime_fingerprint(),
    }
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
            bind_formal_defaults=True,
        )
    except BusinessAgentCompileError as exc:
        raise BusinessAgentManualReviewError(str(exc)) from exc
    return candidate, agent_name, source_refs


async def preview_workbench_manual_edit(
    db: AsyncSession,
    *,
    message: SourceMessage,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
) -> OwnerPreviewV1:
    """Owner preview of the workbench edit that ``apply_workbench_manual_edit`` would apply.

    The Review does not exist yet, so its id in the idempotency key is a
    placeholder; the normalized payload and risks do not depend on it.
    """

    candidate, _agent_name, _source_refs = await _workbench_candidate(
        db,
        review_id=0,
        message=message,
        record_type=record_type,
        edited_payload=edited_payload,
        reviewer=reviewer,
    )
    return await preview_owner_command(db, candidate=candidate)


async def apply_workbench_manual_edit(
    *,
    db: AsyncSession,
    review: WechatReview,
    message: SourceMessage,
    record_type: str,
    edited_payload: dict[str, Any],
    reviewer: str,
    terminal_review_status: str = "approved",
    authenticated_actor: str | None = None,
) -> dict[str, Any]:
    """Compile a user-authored workbench edit into a fresh Decision.

    Historical Agent payloads are never executed.  The caller must submit the
    current editor JSON explicitly; the server projects only registered
    fact fields, rebuilds source identity/evidence, then uses the same preview,
    apply, and readback path as a native semantic Review.
    """

    if review.review_status not in {"pending", "rejected"}:
        raise BusinessAgentManualReviewError(
            "manual_workbench_review_not_editable"
        )
    if terminal_review_status not in {"approved", "modified"}:
        raise BusinessAgentManualReviewError(
            "manual_workbench_terminal_status_invalid"
        )
    if not isinstance(edited_payload, dict):
        raise BusinessAgentManualReviewError(
            "manual_workbench_payload_not_object"
        )
    if record_type == "correction_note":
        review.review_status = terminal_review_status
        review.reviewer = reviewer
        review.reviewed_at = utc_now()
        review.final_type = record_type
        review.final_data_json = stable_json(edited_payload)
        await save_review(review)
        message_projection = (
            await reconcile_wechat_message_after_review_resolution(
                db,
                message=message,
                resolved_review=review,
                agent_name=wechat_agent_name_for_group(message.group_name),
                reviewer_label=f"human_review:{reviewer}",
                terminal_parsed_type=record_type,
                terminal_parsed_data_json=review.final_data_json,
                terminal_parse_status="reviewed",
            )
        )
        await db.flush()
        return {
            "status": "applied",
            "decision_id": None,
            "action": "context",
            "readback": {
                "verified": True,
                "status": "manual_note_context_only",
            },
            "owner_command_hash": None,
            "write_performed": False,
            **message_projection,
        }

    candidate, agent_name, source_refs = await _workbench_candidate(
        db,
        review_id=int(review.id),
        message=message,
        record_type=record_type,
        edited_payload=edited_payload,
        reviewer=reviewer,
    )
    lineage_original_decision_id = (
        await _retracted_semantic_parent_decision_id(
            db,
            review=review,
            agent_name=agent_name,
            record_type=record_type,
            source_refs=source_refs,
        )
    )

    outcome = await apply_human_candidate_through_owner(
        db,
        candidate=candidate,
        reviewer=reviewer,
        original_decision_id=(
            lineage_original_decision_id
            or f"manual-workbench-review:{review.id}"
        ),
        target_wechat_review_id=int(review.id),
        not_reproducible_code=(
            "manual_workbench_owner_state_change_not_reproducible"
        ),
    )
    if outcome.still_blocked is not None:
        return outcome.still_blocked

    message_projection = await close_wechat_review_after_owner(
        db,
        review=review,
        message=message,
        outcome=outcome,
        record_type=record_type,
        terminal_review_status=terminal_review_status,
        reviewer=reviewer,
        reviewer_label=f"human_review:{reviewer}",
        agent_name=agent_name,
        original_decision_id=None,
    )
    return {**_applied_result(outcome), **message_projection}


async def dismiss_business_agent_review(
    *,
    db: AsyncSession,
    review: WechatReview,
    message: SourceMessage,
    reviewer: str,
    authenticated_actor: str | None = None,
) -> dict[str, Any]:
    """Reject one current projection without invoking a business writer."""

    if review.review_status != "pending":
        raise BusinessAgentManualReviewError(
            "business_agent_review_not_pending"
        )
    review_payload = _json_object(review.suggested_data_json)
    if review_payload.get("schema_version") != REVIEW_VERSION:
        raise BusinessAgentManualReviewError(
            "business_agent_review_contract_required"
        )
    decision = await _decision_for_review(
        db,
        review_payload=review_payload,
    )
    await invalidate_decision_v2(
        db,
        decision_id=decision.decision_id,
        reason=f"human_rejected:{reviewer}",
    )
    review.review_status = "rejected"
    review.reviewer = reviewer
    review.reviewed_at = utc_now()
    await save_review(review)
    message_projection = (
        await reconcile_wechat_message_after_review_resolution(
            db,
            message=message,
            resolved_review=review,
            original_decision_id=decision.decision_id,
            agent_name=decision.agent_name,
            reviewer_label=f"human_review:{reviewer}",
            terminal_parsed_type=message.parsed_type,
            terminal_parsed_data_json=message.parsed_data_json,
            terminal_parse_status="skipped",
        )
    )
    await db.flush()
    return {
        "status": "rejected",
        "decision_id": decision.decision_id,
        "write_performed": False,
        **message_projection,
    }


async def review_retraction_decision(db: AsyncSession, *, review: WechatReview) -> DecisionRecord:
    """撤回前先认出这张待审对应的读单决定（只读）：认不到就在作废 ERPNext 单据之前拒掉，不留半截。

    作废写在 ERPNext，回滚不了；会失败的核对都要放在写之前。"""

    review_payload = _json_object(review.suggested_data_json)
    if review_payload.get("schema_version") != REVIEW_VERSION:
        raise BusinessAgentManualReviewError(
            "business_agent_review_contract_required"
        )
    return await _decision_for_review(
        db,
        review_payload=review_payload,
    )


async def invalidate_business_agent_review_after_retraction(
    *,
    db: AsyncSession,
    review: WechatReview,
    reviewer: str,
    decision: DecisionRecord | None = None,
) -> str:
    """Invalidate the exact semantic Decision referenced by a retracted Review.

    ``decision``：撤回前已由 :func:`review_retraction_decision` 认出的那一个；不给就当场认。"""

    if decision is None:
        decision = await review_retraction_decision(db, review=review)
    await invalidate_decision_v2(
        db,
        decision_id=decision.decision_id,
        reason=f"human_retracted:{reviewer}",
    )
    return decision.decision_id


def _mail_edited_payload(
    *,
    review_payload: dict[str, Any],
    final_data_json: str | None,
) -> dict[str, Any]:
    if final_data_json:
        try:
            loaded = json.loads(final_data_json)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise BusinessAgentManualReviewError(
                "business_agent_semantic_mail_edit_json_invalid"
            ) from exc
        if not isinstance(loaded, dict):
            raise BusinessAgentManualReviewError(
                "business_agent_semantic_mail_edit_not_object"
            )
    else:
        loaded = {}
    editable = loaded.get("editable_owner_command")
    if isinstance(editable, dict):
        loaded = editable
    payload = loaded.get("payload")
    if isinstance(payload, dict):
        return payload
    if loaded:
        return loaded
    original_editable = review_payload.get("editable_owner_command")
    if not isinstance(original_editable, dict):
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_mail_editable_command_missing"
        )
    original_payload = original_editable.get("payload")
    if not isinstance(original_payload, dict):
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_mail_editable_payload_missing"
        )
    return original_payload


async def _apply_mail_business_agent_review_edit(
    *,
    db: AsyncSession,
    review: MailReview,
    # 邮件口读出的邮件（ERPNext 往来记录）；这里只改它的几栏，调用方提交老库后经邮件口写回。
    message: Any,
    record_type: str,
    final_data_json: str | None,
    reviewer: str,
    notes: str | None = None,
) -> dict[str, Any]:
    """Apply the selected review and close exact duplicates through the mail workflow."""

    if (
        review.source != "agent"
        or review.decision_status != "needs_review"
    ):
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_mail_review_not_pending"
        )
    review_payload = _json_object(review.final_data_json)
    if review_payload.get("schema_version") != REVIEW_VERSION:
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_mail_review_contract_required"
        )
    original_decision = await _decision_for_review(
        db,
        review_payload=review_payload,
    )
    original_payload = _decision_json(original_decision)
    original_command = original_payload.get("owner_command")
    if not isinstance(original_command, dict):
        raise BusinessAgentManualReviewError(
            "business_agent_semantic_owner_command_missing"
        )
    source_refs = tuple(
        str(item) for item in review_payload.get("source_refs") or []
    )
    edited_payload = _mail_edited_payload(
        review_payload=review_payload,
        final_data_json=final_data_json,
    )
    business_date = str(
        edited_payload.get("business_date")
        or original_command.get("business_date")
        or ""
    )
    candidate = compile_human_review_edit(
        agent_name=original_decision.agent_name,
        record_type=record_type,
        business_date=business_date,
        source_key=original_decision.source_key,
        source_refs=source_refs,
        original_command=original_command,
        edited_payload=edited_payload,
        reviewer=reviewer,
    )
    outcome = await apply_human_candidate_through_owner(
        db,
        candidate=candidate,
        reviewer=reviewer,
        original_decision_id=original_decision.decision_id,
    )
    if outcome.still_blocked is not None:
        return outcome.still_blocked

    review.decision_status = "applied"
    review.decision_type = record_type
    review.reviewer = reviewer
    review.reviewed_at = utc_now()
    review.notes = notes
    review.final_data_json = stable_json(
        outcome.preview.normalized_command["payload"]
    )
    await save_review(review)
    message.agent_status = "success"
    pending = await list_reviews(
        "mail", source_ids=[message.id], exclude_ids=[review.id], sources=["agent"], statuses=["needs_review"],
    )
    original_decision_id = str(review_payload.get("decision_id") or "")
    remaining_reviews: list[MailReview] = []
    superseded_reviews: list[MailReview] = []
    for row in pending:
        pending_payload = _json_object(row.final_data_json)
        if (
            original_decision_id
            and pending_payload.get("schema_version") == REVIEW_VERSION
            and str(pending_payload.get("decision_id") or "")
            == original_decision_id
        ):
            row.decision_status = "skipped"
            row.reviewer = f"human_review:{reviewer}"
            row.reviewed_at = utc_now()
            row.notes = (
                "superseded_exact_duplicate_of_human_business_agent_semantic_apply"
            )
            await save_review(row)
            superseded_reviews.append(row)
        else:
            remaining_reviews.append(row)
    if remaining_reviews:
        next_review = max(remaining_reviews, key=lambda item: int(item.id or 0))
        message.status = "needs_review"
        message.review_status = "needs_review"
        message.agent_classification = next_review.decision_type
        message.agent_summary = (
            "当前候选已通过 semantic Owner 写入并回读；"
            f"同邮件仍有 {len(remaining_reviews)} 个独立候选待审核"
        )
        message.agent_suggestion_json = next_review.final_data_json
    else:
        message.status = "done"
        message.review_status = "applied"
        message.agent_classification = record_type
        message.agent_summary = "已通过 Business Agent semantic Owner 写入并回读"
        message.agent_suggestion_json = None
    await db.flush()
    return {
        **_applied_result(outcome),
        "superseded_review_ids": [
            int(row.id) for row in superseded_reviews
        ],
        "remaining_review_ids": [row.id for row in remaining_reviews],
    }
