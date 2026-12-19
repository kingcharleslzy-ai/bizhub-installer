"""Server-only Decision lifecycle for Business Agent semantic."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_typed_command_compiler import CompiledCandidateV1
from .business_agent_owner import OwnerPreviewV1
from .business_text_catalog import is_semantic_agent_of_kind
from .business_agent_registry import (
    CONTEXT_TOOLS_VERSION,
    DECISION_VERSION,
    PRIMARY_CANDIDATE_SCHEMA_VERSION,
    REVIEW_RISK_DEFINITIONS,
    runtime_fingerprint,
    RUNTIME_VERSION,
    VISUAL_VERIFICATION_VERSION,
    get_runtime_record_spec,
    stable_json,
)


from .decision_journal import (
    ACTIVE_STATES, TERMINAL_STATES, DECISION_ACTIONS,
    BusinessAgentDecisionV2Error, DecisionJournal,
)
from .read_decision_store import DecisionRecord, ErpDecisionJournal, get_decision

DECISION_MODES = {"enforced", "review_only"}


def business_agent_decision_mode() -> str:
    value = str(
        os.getenv("BIZHUB_BUSINESS_AGENT_DECISION_MODE") or "review_only"
    ).strip().lower()
    return value if value in DECISION_MODES else "review_only"


def decision_action_for_candidate(
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
) -> str:
    if preview.status == "blocked":
        if not preview.risks:
            raise BusinessAgentDecisionV2Error(
                "blocked_owner_preview_has_no_business_risk"
            )
        spec = get_runtime_record_spec(
            candidate.record_type,
            agent_name=candidate.agent_name,
        )
        if spec is None:
            raise BusinessAgentDecisionV2Error(
                "blocked_owner_preview_record_type_unregistered"
            )
        for risk in preview.risks:
            code = str(risk.get("code") or "")
            if (
                code not in REVIEW_RISK_DEFINITIONS
                or code not in spec.review_risks
            ):
                raise BusinessAgentDecisionV2Error(
                    "blocked_owner_preview_risk_unregistered:"
                    f"{candidate.record_type}:{code}"
                )
        return "review"
    if preview.risks:
        raise BusinessAgentDecisionV2Error(
            "non_blocked_owner_preview_has_business_risk"
        )
    if candidate.effect == "ignore":
        return "ignore"
    if (
        candidate.effect == "context"
        or preview.status in {"context_only", "duplicate", "context_reconcile_ready"}
    ):
        return "context"
    if candidate.effect == "write" and preview.status == "ready":
        return "write"
    raise BusinessAgentDecisionV2Error(
        f"decision_state_unmapped:{candidate.effect}:{preview.status}"
    )


def build_decision_v2_payload(
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    model: str,
    usage: dict[str, Any],
    model_call_count: int,
    context_call_count: int,
    observation_hash: str,
    tool_bundle_hash: str | None,
) -> dict[str, Any]:
    action = decision_action_for_candidate(
        candidate=candidate,
        preview=preview,
    )
    source_kind = (
        "mail"
        if is_semantic_agent_of_kind(candidate.agent_name, "mail")
        else "wechat"
    )
    source_ids = preview.normalized_command.get("source_message_ids") or []
    source_id = str(source_ids[0]) if source_ids else None
    decision_basis = {
        "schema_version": DECISION_VERSION,
        "source_key": candidate.source_key,
        "source_kind": source_kind,
        "source_id": source_id,
        "agent_name": candidate.agent_name,
        "record_type": candidate.record_type,
        "action": action,
        "observation_key": candidate.observation_key,
        "idempotency_key": candidate.idempotency_key,
        "observation_hash": observation_hash,
        "tool_bundle_hash": tool_bundle_hash,
        "owner_command_hash": preview.command_hash,
        "evidence_hash": candidate.evidence_hash,
        "formal_state_version": preview.formal_state_version,
        "owner_preview_status": preview.status,
        "business_risks": list(preview.risks),
        "runtime_version": RUNTIME_VERSION,
        "primary_candidate_schema_version": PRIMARY_CANDIDATE_SCHEMA_VERSION,
        "context_tools_version": CONTEXT_TOOLS_VERSION,
        "visual_verification_version": VISUAL_VERIFICATION_VERSION,
        "owner_preview_version": preview.schema_version,
        "review_policy_version": "business_agent_review.v2",
        "runtime_fingerprint": runtime_fingerprint(),
        "model": model,
        "usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cached_tokens": int(usage.get("cached_tokens") or 0),
            "model_call_count": int(model_call_count),
            "context_call_count": int(context_call_count),
            "visual_input_tokens": int(
                usage.get("visual_input_tokens") or 0
            ),
            "visual_output_tokens": int(
                usage.get("visual_output_tokens") or 0
            ),
            "visual_cached_tokens": int(
                usage.get("visual_cached_tokens") or 0
            ),
            "visual_call_count": int(
                usage.get("visual_call_count") or 0
            ),
        },
        "owner_command": preview.normalized_command,
        "owner_preview": preview.to_payload(),
        "readback": None,
    }
    decision_id = "bas1_" + hashlib.sha256(
        stable_json(decision_basis).encode("utf-8")
    ).hexdigest()[:48]
    return {
        **decision_basis,
        "decision_id": decision_id,
    }


def decision_row_payload(row: DecisionRecord) -> dict[str, Any]:
    try:
        value = json.loads(row.decision_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        value = {}
    return value if isinstance(value, dict) else {}


def decision_journal(db: AsyncSession | None = None) -> DecisionJournal:
    """读单决定账：决定存在 ERPNext 读单决定单据上（``db`` 留着只为调用方不用改，不再用老库）。"""
    return ErpDecisionJournal(schema_version=DECISION_VERSION, runtime_fingerprint=runtime_fingerprint())


async def _decision_row(db, decision_id) -> DecisionRecord:
    row = await get_decision(decision_id)
    if row is None:
        raise BusinessAgentDecisionV2Error("decision_not_found")
    return row


async def invalidate_decision_v2(db: AsyncSession, *, decision_id: str, reason: str,
    owner_effect_retracted: bool = False) -> None:
    await decision_journal(db).invalidate(decision_id=decision_id, reason=reason,
        owner_effect_retracted=owner_effect_retracted)


async def supersede_review_decision_v2(db: AsyncSession, *, decision_id: str,
    source_kind: str, source_id: int, reason: str) -> bool:
    return await decision_journal(db).supersede_review(decision_id=decision_id,
        source_kind=source_kind, source_id=source_id, reason=reason)


async def execute_prepared_decision_owner(db: AsyncSession, *, owner, authorization,
                                        initial_plan=None, prior_verified_readback=None):
    """The installed runtime's prepared Owner operation; caller owns the transaction.

    Customer Owners contribute effects/readback, never reserve or finalize the
    platform journal themselves. Keep the same enforced-mode gate as the formal
    Decision reservation entrypoint.
    """
    from .prepared_owner_execution import execute_prepared_owner

    if (authorization.mode != "prepare_only" and prior_verified_readback is None
            and business_agent_decision_mode() != "enforced"):
        raise BusinessAgentDecisionV2Error("decision_mode_review_only")
    return await execute_prepared_owner(
        journal=decision_journal(db), owner=owner, authorization=authorization,
        initial_plan=initial_plan, prior_verified_readback=prior_verified_readback,
    )


async def read_prepared_decision(db: AsyncSession, *, decision_id: str | None) -> dict[str, Any] | None:
    """Read one exact stored proposal through the platform's safe Decision decoder."""
    row = await get_decision(decision_id)
    if row is None:
        return None
    return {"record_type": row.record_type, "state": row.state, "decision": decision_row_payload(row)}
