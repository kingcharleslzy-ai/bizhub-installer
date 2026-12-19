"""Single orchestration path from compiled facts to formal Business Agent effects.

The coordinator is deliberately transaction-neutral: callers own the outer
transaction and commit.  Technical failures propagate to the durable worker
retry policy and never become business Review rows.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import acting_sources, canonical_crystal_id
from .original_source_read import (
    load_source_message,
    load_source_messages,
    save_parse_state,
    source_message_store,
)
from .business_agent_owner_command_v1 import OwnerCommandV1
from .business_agent_existing_document_match import supplement_pending_fact_candidate, PendingFactEvidenceReplay, PendingFactEvidenceAmbiguous
from .business_agent_source_cluster_service import (
    SourceClusterClaim,
    _claimed_row,
    complete_source_cluster_promotion,
    load_source_cluster_promotion_payload,
    unresolved_prior_promotion_failures,
)
from .source_journal import INVENTORY_WAIT_CATEGORY, inventory_wait
from .business_agent_typed_command_compiler import (
    CompiledCandidateV1,
)
from .business_agent_decision_v2_service import (
    build_decision_v2_payload,
    business_agent_decision_mode,
    decision_row_payload,
    decision_journal,
    _decision_row,
    invalidate_decision_v2,
)
from .business_agent_owner import (
    BusinessAgentOwnerStateChanged,
    OwnerPreviewV1,
    apply_owner_command,
    preview_consumed_decision_recovery,
    preview_owner_command,
    readback_owner_apply,
)
from .business_agent_review_v2_service import (
    ReviewReplacement,
    current_review_projection_for_decision,
    project_business_agent_review_v2,
    reconcile_review_projections_for_source,
    retain_unapplied_answer_review,
    claim_pending_fact_supplement,
)
from .business_agent_terminal_state_service import (
    reduce_source_terminal_status,
    verified_consumed_owner_decision,
)
from .business_agent_wechat_review_experience import (
    load_mail_source_terminal_evidence,
    load_wechat_source_terminal_evidence,
)
from .business_agent_registry import (
    COMPILED_CANDIDATE_VERSION,
    runtime_fingerprint,
    RUNTIME_VERSION,
    get_runtime_record_spec,
    review_partition_scope,
    stable_json,
)
from .public import compiler_policy
from .business_text_catalog import is_semantic_agent_of_kind


from .prepared_owner_execution import (
    ExecutionAuthorization, OwnerPlan, OwnerEffect, VerifiedReadback,
    PreparedOwnerExecutionError, execute_prepared_owner,
)
from .read_decision_store import DecisionRecord, get_decision, get_decisions, latest_decision, list_decisions


logger = logging.getLogger(__name__)


class BusinessAgentCoordinatorTechnicalError(RuntimeError):
    """An implementation, transport, or state-race failure for retry."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        source_refs: tuple[str, ...] = (),
        retryable: bool = True,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.source_refs = source_refs
        self.retryable = retryable
        # Diagnostic facts persisted with the technical failure (outside the
        # rolled-back Owner savepoint), e.g. readback expected/actual checks.
        self.detail = detail


@dataclass(frozen=True)
class CandidateExecution:
    candidate: CompiledCandidateV1
    preview: OwnerPreviewV1
    decision_id: str
    action: str
    decision_state: str
    review_projection: dict[str, Any] | None
    apply_result: dict[str, Any] | None
    readback: dict[str, Any] | None
    repreflight_count: int
    receipt_replay: bool = False


def _execution_review_partition(execution: CandidateExecution):
    spec = get_runtime_record_spec(
        execution.candidate.record_type,
        agent_name=execution.candidate.agent_name,
    )
    return spec.review_partition if spec is not None else None


def _review_partition_result(execution: CandidateExecution) -> dict[str, Any] | None:
    """The declared per-partition outcome row for this execution, if any."""
    contract = _execution_review_partition(execution)
    if contract is None:
        return None
    return contract.execution_result(
        command=execution.preview.normalized_command,
        action=execution.action,
        preview_status=execution.preview.status,
        review_projection=execution.review_projection,
        readback=execution.readback,
    )


def _execution_partition_payload(execution: CandidateExecution) -> dict[str, Any]:
    """Persisted execution entry for the declared partition outcome, if any."""
    contract = _execution_review_partition(execution)
    if contract is None:
        return {}
    result = _review_partition_result(execution)
    return {contract.result_key: result} if result else {}


def _reconcile_partition_rows(
    executions: list[CandidateExecution],
    source_id: int,
) -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for execution in executions:
        contract = _execution_review_partition(execution)
        if contract is None:
            continue
        result = _review_partition_result(execution)
        if result is None or result.get("message_id") != source_id:
            continue
        rows.append(
            contract.reconcile_row(execution.preview.normalized_command, result)
        )
    return tuple(rows)


@dataclass(frozen=True)
class SourceClusterPromotionResult:
    source_cluster_id: int
    source_cluster_status: str
    execution_replacements: dict[str, dict[str, Any]]
    executions: tuple[CandidateExecution, ...]
    failures: tuple[dict[str, Any], ...] = ()
    model_call_count: int = 0
    presentation_source_ids: tuple[int, ...] = ()


def _persisted_command_crystal_ids(command: OwnerCommandV1) -> set[str]:
    payload = command.get("payload")
    if not isinstance(payload, dict):
        return set()
    identifiers: set[str] = set()
    for key in ("entries", "items", "tasks", "finished", "mounts", "discards"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            canonical = canonical_crystal_id(
                row.get("crystal_id")
            )
            if canonical:
                identifiers.add(canonical)
    return identifiers


def _persisted_processing_operations(command: OwnerCommandV1) -> set[str]:
    payload = command.get("payload")
    if not isinstance(payload, dict):
        return set()
    operations: set[str] = set()
    for key in ("entries", "tasks"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        operations.update(
            str(row.get("operation") or "").strip()
            for row in rows
            if isinstance(row, dict) and str(row.get("operation") or "").strip()
        )
    return operations


def _processing_promotion_source_coverage_failures(
    *,
    source_text_by_ref: dict[str, str],
    candidates_by_decision: dict[str, CompiledCandidateV1],
    effect_coverage: list[Any] | tuple[Any, ...] = (),
) -> dict[str, tuple[str, ...]]:
    """Revalidate old Processing Decisions against current coverage rules.

    The check only rejects stale candidates. It never reconstructs a missing
    row or supplies an operation that the persisted Decision omitted.
    """

    retained_by_source: dict[str, set[str]] = {}
    task_decisions_by_source: dict[str, list[str]] = {}
    all_decisions_by_source: dict[str, list[str]] = {}
    for decision_id, candidate in candidates_by_decision.items():
        retained = _persisted_command_crystal_ids(candidate.command)
        for source_ref in candidate.source_refs:
            retained_by_source.setdefault(source_ref, set()).update(retained)
            all_decisions_by_source.setdefault(source_ref, []).append(decision_id)
            if candidate.record_type == "processing_tasks":
                task_decisions_by_source.setdefault(source_ref, []).append(
                    decision_id
                )

    failures: dict[str, set[str]] = {}
    for source_ref, decision_ids in task_decisions_by_source.items():
        source_text = str(source_text_by_ref.get(source_ref) or "")
        processing_source_crystal_ids = (
            compiler_policy().services.processing_source_crystal_ids
        )
        non_business_ids = {
            canonical
            for effect in effect_coverage
            if isinstance(effect, dict)
            and str(effect.get("disposition") or "") == "non_business"
            and str(effect.get("source_ref") or "") == source_ref
            and str(effect.get("visible_text") or "").strip()
            and str(effect["visible_text"]) in source_text
            for reference in effect.get("identifier_refs") or ()
            for canonical in processing_source_crystal_ids(reference)
            if canonical in processing_source_crystal_ids(effect["visible_text"])
        }
        missing = (
            processing_source_crystal_ids(source_text)
            - retained_by_source.get(source_ref, set())
            - non_business_ids
        )
        if not missing:
            continue
        lines_by_identifier = {
            identifier: [
                line
                for line in source_text.splitlines()
                if identifier in processing_source_crystal_ids(line)
            ]
            for identifier in missing
        }
        matched_any = False
        for decision_id in decision_ids:
            operations = _persisted_processing_operations(
                candidates_by_decision[decision_id].command
            )
            attributed = {
                identifier
                for identifier, lines in lines_by_identifier.items()
                if any(
                    operation in line
                    for operation in operations
                    for line in lines
                )
            }
            if attributed:
                matched_any = True
                failures.setdefault(decision_id, set()).update(attributed)
        if not matched_any and set(decision_ids) == set(
            all_decisions_by_source.get(source_ref) or []
        ):
            for decision_id in decision_ids:
                failures.setdefault(decision_id, set()).update(missing)
    return {
        decision_id: tuple(sorted(identifiers))
        for decision_id, identifiers in failures.items()
    }


def _hash(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def _decision_inputs(
    *,
    observation: dict[str, Any],
    tool_bundle: dict[str, Any] | None,
) -> tuple[str, str | None]:
    return (
        _hash(observation),
        _hash(tool_bundle) if tool_bundle is not None else None,
    )


def _decision_payload(
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    observation_hash: str,
    tool_bundle_hash: str | None,
    model: str,
    usage: dict[str, Any],
    model_call_count: int,
    context_call_count: int,
) -> dict[str, Any]:
    payload = build_decision_v2_payload(
        candidate=candidate,
        preview=preview,
        model=model,
        usage=usage,
        model_call_count=model_call_count,
        context_call_count=context_call_count,
        observation_hash=observation_hash,
        tool_bundle_hash=tool_bundle_hash,
    )
    if isinstance((candidate.command.get("evidence") or {}).get("pending_fact_supplement"), dict):
        # Retain exact typed input provenance in the existing immutable journal
        # alongside the normalized Owner command, for same-pack readback.
        payload["input_owner_command_hash"] = _hash(candidate.command)
    return payload


def _candidate_from_persisted_decision(
    decision: DecisionRecord,
) -> CompiledCandidateV1:
    payload = decision_row_payload(decision)
    persisted_runtime_fingerprint = str(
        payload.get("runtime_fingerprint") or ""
    )
    if not persisted_runtime_fingerprint:
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_runtime_fingerprint_missing",
            category="owner_promotion_contract",
            retryable=False,
        )
    agent_name = str(payload.get("agent_name") or "")
    record_type = str(payload.get("record_type") or "")
    spec = get_runtime_record_spec(
        record_type,
        agent_name=agent_name,
    )
    if spec is None:
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_record_type_unregistered",
            category="owner_promotion_contract",
            retryable=False,
        )
    raw_command = payload.get("owner_command")
    if not isinstance(raw_command, dict):
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_command_missing",
            category="owner_promotion_contract",
            retryable=False,
        )
    # Runtime fingerprints are compiler provenance, not business facts.  A
    # review-only Decision may legitimately outlive the release that compiled
    # it.  Rebind only that provenance field, then validate the entire command
    # against the current closed schema.  Any real schema/record drift remains
    # a deterministic visible promotion failure; no model recall is allowed.
    current_command = {
        key: value
        for key, value in raw_command.items()
        if key not in {"command_hash", "_normalization_risks"}
    }
    current_command["runtime_fingerprint"] = runtime_fingerprint()
    try:
        command = OwnerCommandV1.from_mapping(
            current_command,
            agent_name=agent_name,
        )
    except Exception as exc:
        raise BusinessAgentCoordinatorTechnicalError(
            f"owner_promotion_command_invalid:{type(exc).__name__}:{exc}",
            category="owner_promotion_contract",
            retryable=False,
        ) from exc
    source_refs = tuple(
        str(item) for item in command.get("source_refs") or [] if str(item)
    )
    business_risks = tuple(
        dict(item)
        for item in payload.get("business_risks") or []
        if isinstance(item, dict)
    )
    effect = "context" if decision.action == "context" else "write"
    return CompiledCandidateV1(
        schema_version=COMPILED_CANDIDATE_VERSION,
        agent_name=agent_name,
        business_date=str(command.get("business_date") or ""),
        record_type=record_type,
        source_key=str(payload.get("source_key") or ""),
        source_refs=source_refs,
        observation_key=str(payload.get("observation_key") or ""),
        idempotency_key=str(payload.get("idempotency_key") or ""),
        owner_record_type=spec.owner_record_type,
        effect=effect,
        command=command,
        command_hash=_hash(command),
        evidence_hash=str(payload.get("evidence_hash") or ""),
        tool_trace_refs=(),
        business_risks=business_risks,
        runtime_fingerprint=runtime_fingerprint(),
        candidate_ref=str(
            payload.get("candidate_ref")
            or (command.get("evidence") or {}).get("candidate_ref")
            or ""
        ),
    )


def _owner_preview_from_persisted_decision(
    decision: DecisionRecord,
) -> OwnerPreviewV1:
    payload = decision_row_payload(decision)
    preview_payload = payload.get("owner_preview") or {}
    try:
        return OwnerPreviewV1(
            schema_version=str(preview_payload["schema_version"]),
            status=str(preview_payload["status"]),
            normalized_command=dict(
                preview_payload["normalized_command"]
            ),
            formal_state_version=str(
                preview_payload["formal_state_version"]
            ),
            idempotency_key=str(preview_payload["idempotency_key"]),
            risks=tuple(preview_payload.get("risks") or []),
            expected_tables=tuple(
                preview_payload.get("expected_tables") or []
            ),
            readback_plan=dict(
                preview_payload.get("readback_plan") or {}
            ),
            command_hash=str(preview_payload["command_hash"]),
            contract_fingerprint=str(
                preview_payload["contract_fingerprint"]
            ),
            preview_token=str(preview_payload["preview_token"]),
            preview_result=preview_payload.get("preview_result"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BusinessAgentCoordinatorTechnicalError(
            "persisted_owner_preview_invalid",
            category="owner_promotion_contract",
            retryable=False,
        ) from exc


async def _current_persisted_review_executions(
    db: AsyncSession,
    *,
    decisions: list[DecisionRecord],
) -> list[CandidateExecution]:
    """Rehydrate active Review siblings for promotion reconciliation."""

    executions: list[CandidateExecution] = []
    for decision in decisions:
        if decision.action != "review" or decision.state != "review_pending":
            continue
        candidate = _candidate_from_persisted_decision(decision)
        projection = await current_review_projection_for_decision(
            db,
            decision=decision,
        )
        if projection is None:
            raise BusinessAgentCoordinatorTechnicalError(
                "active_review_decision_projection_missing:"
                f"{decision.decision_id}",
                category="review_projection_contract",
                source_refs=candidate.source_refs,
                retryable=False,
            )
        executions.append(
            CandidateExecution(
                candidate=candidate,
                preview=_owner_preview_from_persisted_decision(decision),
                decision_id=decision.decision_id,
                action=decision.action,
                decision_state=decision.state,
                review_projection=projection,
                apply_result=None,
                readback=None,
                repreflight_count=0,
            )
        )
    return executions


def _prior_consumed_promotion_executions(
    *,
    raw_executions: list[dict[str, Any]],
    effective_decisions_by_entry_id: dict[str, DecisionRecord],
    replaced_entry_ids: set[str],
    promoted_source_refs: frozenset[str],
) -> list[CandidateExecution]:
    """Rehydrate prior-round consumed write/context siblings for presentation.

    #893：消息终态 projection 是可重建 read model，必须由该 source 的完整
    已归并结果生成——前轮已成功消费的兄弟与本轮 promoted 一起进入呈现
    归并，decision_ids/record_types 才不缺项。仅做呈现，不重放 Owner 效果。
    只保留来源消息与本轮成功写入条目有交集的兄弟：本轮没触碰的消息
    不重走 reconcile/终态改写（人工重置或待审 Review 不被覆盖）。本轮
    全部失败（无成功写入）时过滤必须同样生效，不并入任何前轮兄弟。
    """
    executions: list[CandidateExecution] = []
    seen_decision_ids: set[str] = set()
    for raw in raw_executions:
        entry_decision_id = str(raw.get("decision_id") or "")
        if (
            not entry_decision_id
            or entry_decision_id in replaced_entry_ids
            or str(raw.get("action") or "") not in {"write", "context"}
        ):
            continue
        decision = effective_decisions_by_entry_id.get(entry_decision_id)
        if decision is None or decision.state != "consumed":
            continue
        if decision.decision_id in seen_decision_ids:
            continue
        try:
            candidate = _candidate_from_persisted_decision(decision)
            preview = _owner_preview_from_persisted_decision(decision)
        except BusinessAgentCoordinatorTechnicalError:
            continue
        if not (set(candidate.source_refs) & promoted_source_refs):
            continue
        seen_decision_ids.add(decision.decision_id)
        executions.append(
            CandidateExecution(
                candidate=candidate,
                preview=preview,
                decision_id=decision.decision_id,
                action=decision.action,
                decision_state=decision.state,
                review_projection=None,
                apply_result=None,
                readback=decision_row_payload(decision).get("readback"),
                repreflight_count=0,
            )
        )
    return executions


async def _latest_owner_promotion_decision(
    db: AsyncSession,
    *,
    persisted: DecisionRecord,
) -> DecisionRecord:
    """Follow a stale persisted execution to its latest durable successor."""

    if persisted.state != "superseded":
        return persisted
    # 老写法“号比它大”：建单时刻晚于它。
    successor = await latest_decision(
        source_key=persisted.source_key,
        created_after=persisted.created_at,
        states=("current", "review_pending", "applying", "consumed"),
    )
    return successor or persisted


async def _reload_decisions(records) -> None:
    """老写法里这些决定是会话里的对象：提交、回滚或决定账改了它，再读就是库里的新值。现在拿到的是快照，
    用到前按决定号重读一遍、原地换上新值（同一张在别处的引用一起变，和老写法一样）。"""
    held = [record for record in records if record is not None]
    fresh = await get_decisions(record.decision_id for record in held)
    for record in held:
        if (latest := fresh.get(record.decision_id)) is not None:
            vars(record).update(vars(latest))


class _PreparedCandidateOwner:
    """Binding to the existing production Owner's three atomic operations."""
    def __init__(self, db, candidate, decision_inputs):
        self.db, self.candidate, self.decision_inputs = db, candidate, decision_inputs
        self.latest_preview = None
        self.rejected_preview = None

    def plan(self, preview, payload=None, non_write_readback=None):
        self.latest_preview = preview
        return OwnerPlan(
            payload if payload is not None else _decision_payload(candidate=self.candidate, preview=preview, **self.decision_inputs),
            preview.status, preview.preview_token, preview.command_hash, preview,
            non_write_readback if non_write_readback is not None else {
                "schema_version": "owner_readback.v1", "status": "non_write_terminal", "verified": True,
                "effect": self.candidate.effect, "runtime_fingerprint": runtime_fingerprint(),
            },
        )

    async def preview(self):
        if self.rejected_preview is not None:
            preview, self.rejected_preview = self.rejected_preview, None
            return self.plan(preview)
        return self.plan(await preview_owner_command(self.db, candidate=self.candidate))

    async def apply(self, plan):
        try:
            # 写账口照这几条来源把记成的单挂回群消息（消息页“已入账”“挂了哪些单”读它）。
            with acting_sources(self.candidate.source_refs):
                result = await apply_owner_command(self.db, candidate=self.candidate, preview=plan.preview)
        except BusinessAgentOwnerStateChanged as error:
            self.rejected_preview = error.rejected_preview
            raise
        return OwnerEffect(result.status, result)

    async def readback(self, plan, effect):
        result = await readback_owner_apply(self.db, candidate=self.candidate, preview=plan.preview, apply_result=effect.result)
        return VerifiedReadback(result.verified, result.mismatches, result.to_payload())


async def adopt_journal_numeric_identity(
    db: AsyncSession, *, candidate: CompiledCandidateV1,
) -> CompiledCandidateV1:
    """New identities compare numbers by value (``35`` = ``35.0``).

    A source the decision journal recorded only under its old spelled
    identity keeps that identity, so every earlier decision (consumed write,
    pending Review, human correction) is still found and nothing is redone.
    Both identities recorded at once is ambiguous: refuse instead of guessing.
    """

    legacy = candidate.legacy_identity
    if not legacy:
        return candidate
    known = {decision.source_key for decision in await list_decisions(
        source_keys=(candidate.source_key, legacy["source_key"]),
        record_type=candidate.record_type, blobs=(),
    )}
    if legacy["source_key"] not in known:
        return replace(candidate, legacy_identity=None)
    if candidate.source_key in known:
        raise BusinessAgentCoordinatorTechnicalError(
            "numeric_identity_ambiguous", category="owner_state_race", retryable=False,
            source_refs=candidate.source_refs,
            detail={"source_key": candidate.source_key, "legacy_source_key": legacy["source_key"]},
        )
    command = OwnerCommandV1.from_mapping({**candidate.command, **legacy}, agent_name=candidate.agent_name)
    return replace(
        candidate, source_key=legacy["source_key"], observation_key=legacy["observation_key"],
        idempotency_key=legacy["idempotency_key"], command=command, command_hash=_hash(command),
        legacy_identity=None,
    )


async def _execute_candidate(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    observation_hash: str,
    tool_bundle_hash: str | None,
    model: str,
    usage: dict[str, Any],
    model_call_count: int,
    context_call_count: int,
    repreflight_count: int = 0,
    source_cluster_id: int | None = None,
) -> CandidateExecution:
    from .business_agent_review_v2_service import SourceChangedReview, supersede_source_changed_review
    if preview.status == "ready" and review_partition_scope(
        candidate.record_type, preview.normalized_command, agent_name=candidate.agent_name
    ):
        prior_rejection = await latest_decision(source_key=candidate.source_key, state="review_pending")
        if prior_rejection is not None:
            rejected = _owner_preview_from_persisted_decision(prior_rejection)
            if (rejected.preview_result or {}).get("rejected_from_preview_token") == preview.preview_token:
                projection = await current_review_projection_for_decision(db, decision=prior_rejection)
                if projection is not None:
                    return CandidateExecution(
                        candidate=candidate, preview=rejected, decision_id=prior_rejection.decision_id,
                        action="review", decision_state=prior_rejection.state, review_projection=projection,
                        apply_result=None, readback=None, repreflight_count=repreflight_count,
                    )
    # A formal document already owns the fact. Keep the existing formal
    # duplicate/context outcome ahead of supplementation of an old Review.
    supplemented = (candidate if preview.status in {"duplicate", "context_only"}
                    else await supplement_pending_fact_candidate(db, candidate=candidate, current_preview=preview))
    if isinstance(supplemented, PendingFactEvidenceAmbiguous):
        raise BusinessAgentCoordinatorTechnicalError("pending_fact_review_" + supplemented.reason,
            category="owner_state_race", retryable=False, source_refs=candidate.source_refs,
            detail={"pending_review_ids": list(supplemented.review_ids), "reason": supplemented.reason})
    if isinstance(supplemented, PendingFactEvidenceReplay):
        original = supplemented.decision
        projection = await current_review_projection_for_decision(db, decision=original)
        return CandidateExecution(candidate=_candidate_from_persisted_decision(original),
            preview=_owner_preview_from_persisted_decision(original), decision_id=original.decision_id,
            action="review", decision_state=original.state, review_projection=projection,
            apply_result=None, readback=None, repreflight_count=repreflight_count)
    if supplemented is not candidate:
        candidate = supplemented
        preview = await preview_owner_command(db, candidate=candidate)
    if isinstance((candidate.command.get("evidence") or {}).get("pending_fact_supplement"), dict):
        # Read an exact immutable journal receipt before checking the original
        # Review CAS snapshot. A successful same-pack replay never re-projects
        # or resurrects the human case after an edit/terminal transition.
        # 决定内容里那一栏 ERPNext 筛不了：先按来源、助手、单据种类、输入指纹、模型和“内容里有这个指纹”缩小，再核那一栏。
        input_command_hash = _hash(candidate.command)
        rows = [decision for decision in await list_decisions(
            source_key=candidate.source_key, agent_name=candidate.agent_name,
            record_type=candidate.record_type, input_hash=observation_hash, model=model,
            json_contains=input_command_hash,
        ) if decision.model == model and decision.payload.get("input_owner_command_hash") == input_command_hash][:2]
        if len(rows) == 1:
            recorded = await decision_journal(db).load(rows[0].decision_id)
            payload = json.loads(recorded["decision_json"])
            if (payload.get("idempotency_key") == candidate.idempotency_key
                    and payload.get("observation_key") == candidate.observation_key
                    and payload.get("tool_bundle_hash") == tool_bundle_hash
                    and payload.get("evidence_hash") == candidate.evidence_hash
                    and (payload.get("owner_command") or {}).get("source_refs") == list(candidate.source_refs)
                    and recorded["state"] in {"review_pending", "superseded", "consumed"}
                    and (recorded["action"] == "review" or (payload.get("readback") or {}).get("verified") is True)):
                original = await _decision_row(db, rows[0].decision_id)
                return CandidateExecution(candidate=_candidate_from_persisted_decision(original),
                    preview=_owner_preview_from_persisted_decision(original), decision_id=original.decision_id,
                    action=original.action, decision_state=original.state,
                    review_projection=await current_review_projection_for_decision(db, decision=original),
                    apply_result=None, readback=payload.get("readback"), repreflight_count=repreflight_count,
                    receipt_replay=True)
    await claim_pending_fact_supplement(db, candidate=candidate)
    retained = await retain_unapplied_answer_review(db, candidate=candidate, preview=preview,
                                                  source_cluster_id=source_cluster_id)
    source_change = retained if isinstance(retained, SourceChangedReview) else None
    if source_change is not None:
        preview = replace(preview, status="blocked", risks=(*preview.risks, *source_change.risks))
    elif retained is not None:
        original, projection = retained
        return CandidateExecution(
            candidate=candidate, preview=preview, decision_id=original.decision_id,
            action="review", decision_state=original.state, review_projection=projection,
            apply_result=None, readback=None, repreflight_count=repreflight_count,
        )
    # Replaying cached inference must not revive the exact proposal that a
    # completed Review already corrected. Re-preview that durable correction
    # through the same Owner; new source observations or proposals still stand.
    corrected = await latest_decision(
        source_key=candidate.source_key, record_type=candidate.record_type,
        state="consumed", actions=("write", "context"), model_prefix="human_review:",
    )
    if corrected is not None:
        override = decision_row_payload(corrected).get("human_override") or {}
        original_id = override.get("original_decision_id")
        original = await get_decision(original_id) if original_id else None
        if original is not None and original.source_key != candidate.source_key:
            original = None
        if (
            original is not None
            and original.input_hash == observation_hash
            and {
                key: value for key, value in
                (decision_row_payload(original).get("owner_command") or {}).items()
                if key not in {"runtime_fingerprint", "command_hash"}
            } == {
                key: value for key, value in preview.normalized_command.items()
                if key not in {"runtime_fingerprint", "command_hash"}
            }
        ):
            candidate = replace(
                _candidate_from_persisted_decision(corrected), effect=candidate.effect,
            )
            preview = await preview_owner_command(db, candidate=candidate)
    owner = _PreparedCandidateOwner(db, candidate, dict(
        observation_hash=observation_hash, tool_bundle_hash=tool_bundle_hash,
        model=model, usage=usage, model_call_count=model_call_count,
        context_call_count=context_call_count,
    ))
    initial_payload = None
    if source_change is not None:
        initial_payload = _decision_payload(candidate=candidate, preview=preview, **owner.decision_inputs)
        initial_payload["source_change_review"] = {
            "original_decision_id": source_change.decision.decision_id,
            "original_review_id": source_change.review.id,
            "original_answer_id": source_change.answer_id,
            "original_answer": source_change.original_answer,
            "prior_review": json.loads(source_change.review.suggested_data_json),
        }
    try:
        execution = await execute_prepared_owner(
            journal=decision_journal(db), owner=owner,
            authorization=ExecutionAuthorization(
                "prepare_only" if business_agent_decision_mode() == "review_only" else "automatic",
                f"{RUNTIME_VERSION}:" + runtime_fingerprint(), RUNTIME_VERSION,
            ), initial_plan=owner.plan(preview, payload=initial_payload),
        )
    except PreparedOwnerExecutionError as exc:
        if exc.code in {"owner_state_changed_twice", "owner_state_change_not_reproducible"}:
            raise BusinessAgentCoordinatorTechnicalError(exc.code, category="owner_state_race", source_refs=candidate.source_refs) from exc
        if exc.code == "owner_apply_non_applied":
            raise BusinessAgentCoordinatorTechnicalError(
                f"write_decision_owner_status_invalid:{exc.effect.status}",
                category="owner_apply_contract", source_refs=candidate.source_refs) from exc
        if exc.code == "owner_readback_failed":
            detail = {
                "record_type": candidate.record_type,
                "command_hash": owner.latest_preview.command_hash,
                "mismatches": list(exc.readback.mismatches),
                "effect_applied": bool(exc.effect is not None and exc.effect.status == "applied"),
            }
            logger.warning("business agent owner readback failed: %s", json.dumps(
                {"source_refs": list(candidate.source_refs), **detail}, ensure_ascii=False, default=str, sort_keys=True))
            # 外部账本写单已发出后的回读失败必须停下转值班台人工核对，绝不自动重试（#4129）：
            # 若按 retryable=True 自动重跑，第二次预览可能命中 duplicate → action="context" 静默吞掉错单。
            raise BusinessAgentCoordinatorTechnicalError(
                exc.code,
                category="owner_readback",
                source_refs=candidate.source_refs,
                retryable=False,
                detail=detail,
            ) from exc
        raise
    preview = execution.plan.preview
    decision = await _decision_row(db, execution.decision["decision_id"])
    projection = await project_business_agent_review_v2(db, decision=decision,
        candidate=candidate, preview=preview) if decision.action == "review" else None
    if source_change is not None:
        # New source facts are a different question. The old answer stays in
        # its original receipt/Decision and can never authorize this Review.
        await supersede_source_changed_review(db, change=source_change)
    return CandidateExecution(
        candidate=candidate, preview=preview, decision_id=decision.decision_id,
        action=decision.action, decision_state=decision.state, review_projection=projection,
        apply_result=execution.effect.result.to_payload() if execution.effect else None,
        readback=execution.readback, repreflight_count=repreflight_count + execution.repreflight_count,
    )


_RECALLED_PARSE_STATUSES = frozenset({"recalled", "recalled_review"})


def _is_recalled_wechat_message(message: Any) -> bool:
    return (
        str(getattr(message, "parse_status", "") or "").strip() in _RECALLED_PARSE_STATUSES
        or str(getattr(message, "parsed_type", "") or "").strip() == "source_recall"
    )


def _source_reference_document_links(
    documents: Any,
    allowed_doctypes: frozenset[str],
) -> list[tuple[str, str]]:
    """从 source_reference 的 documents 列表提取属于正式业务单据类型的 (doctype, name)。"""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in documents or ():
        text = str(raw or "").strip()
        if ":" not in text:
            continue
        doctype, name = text.split(":", 1)
        doctype, name = doctype.strip(), name.strip()
        pair = (doctype, name)
        if doctype in allowed_doctypes and name and pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs


def _source_message_doctypes() -> frozenset[str]:
    from backend.architecture.profile_registry import get_runtime_registry

    return frozenset(
        get_runtime_registry().resolve_capability(
            "platform.operations.composition",
            "SOURCE_MESSAGE_DOCTYPES",
        )
    )


async def _filter_submitted_source_reference_documents(
    pairs: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """核实补充凭据引用的单据在 ERPNext 中确实为已提交正式单（docstatus=1），草稿或已作废单不挂（#4210）。"""
    if not pairs:
        return []
    from backend.architecture.profile_registry import get_runtime_registry

    by_doctype: dict[str, list[str]] = {}
    for doctype, name in pairs:
        by_doctype.setdefault(doctype, []).append(name)
    erp_cls = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient")
    submitted: set[tuple[str, str]] = set()
    erp = erp_cls.from_settings()
    try:
        for doctype, names in by_doctype.items():
            rows = await erp.list(
                doctype,
                fields=["name"],
                filters=[["name", "in", sorted(set(names))], ["docstatus", "=", 1]],
                live=True,
            )
            for row in rows:
                doc_name = str(row.get("name") or "").strip()
                if doc_name:
                    submitted.add((doctype, doc_name))
    finally:
        await erp.close()
    return [pair for pair in pairs if pair in submitted]


async def _link_source_reference_documents_for_executions(
    *,
    source_id: int,
    executions: list[CandidateExecution],
) -> list[str]:
    """补充凭据（source_reference）收尾时，把已核实的已提交正式业务单据经唯一挂单口挂到该群消息上（#4210）。"""
    raw_documents: list[Any] = []
    for item in executions:
        if (
            item.action != "context"
            or item.decision_state != "consumed"
            or item.candidate.record_type != "source_reference"
        ):
            continue
        payload = item.preview.normalized_command.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("documents"), list):
            raw_documents.extend(payload["documents"])
    if not raw_documents:
        return []
    pairs = _source_reference_document_links(raw_documents, _source_message_doctypes())
    pairs = await _filter_submitted_source_reference_documents(pairs)
    if not pairs:
        return []
    return await source_message_store().link_documents(
        [(doctype, name, [source_id]) for doctype, name in pairs]
    )


async def _mark_source_terminal(
    db: AsyncSession,
    *,
    source_kind: str,
    source_id: int,
    executions: list[CandidateExecution],
    unresolved_failure_source_refs: frozenset[str] = frozenset(),
) -> None:
    if not executions:
        return
    if f"{source_kind}:{source_id}" in unresolved_failure_source_refs:
        # #893：同源还有未解决的永久 promotion 失败时，兄弟成功不能把
        # 这条消息推导成 parsed 终态；保持现有隔离状态，故障仍可定位。
        logger.info(
            "source terminal withheld: %s:%s reason=unresolved_promotion_failure",
            source_kind,
            source_id,
        )
        return
    review_projections: dict[int, tuple[str, dict[str, Any]]] = {}
    for execution in executions:
        projection = execution.review_projection
        if (
            projection is None
            or projection.get("source_kind") != source_kind
        ):
            continue
        projection_payload = projection.get("payload") or {}
        try:
            review_projections[int(projection_payload.get("source_id"))] = (
                execution.candidate.record_type, projection_payload,
            )
        except (TypeError, ValueError):
            continue
    if source_id in review_projections:
        # A replay can reuse the Review without reprojecting it. Restore
        # the source state displaced by requeue from that same active Review.
        if source_kind == "wechat":
            message = await load_source_message(db, source_id)
            if (
                message is not None
                and not _is_recalled_wechat_message(message)
                and message.parse_status != "pending_review"
            ):
                record_type, projection_payload = review_projections[source_id]
                await save_parse_state(
                    message,
                    "pending_review",
                    parsed_type=record_type,
                    parsed_data_json=stable_json(projection_payload),
                    parse_confidence=None,
                )
        return
    has_review_context = any(
        item.action == "review" for item in executions
    )
    actions = [item.action for item in executions]
    payload = {
        # Persisted projection version; this is a data contract, not a live
        # strict-v3 inference fallback.
        "schema_version": "business_agent_source_projection.v3",
        "runtime_fingerprint": runtime_fingerprint(),
        "decision_ids": [item.decision_id for item in executions],
        "record_types": [item.candidate.record_type for item in executions],
        "actions": actions,
    }
    if has_review_context:
        # A multi-source candidate projects one formal Review on the canonical
        # source.  Every sibling still needs a durable terminal projection so
        # the queue cannot recall the model while that shared Review is open.
        payload["review_context"] = True
        payload["review_projection_source_ids"] = sorted(review_projections)
    if source_kind == "wechat":
        message = await load_source_message(db, source_id)
        if message is None or _is_recalled_wechat_message(message):
            return
        parse_status = (
            "agent_ready"
            if any(
                item.action == "write" and item.readback is None
                for item in executions
            )
            else "parsed"
        )
        if parse_status == "parsed":
            # ``agent_ready`` is not a terminal; only the ``parsed`` terminal
            # passes the reduction gate.  A sibling candidate that failed this
            # round keeps an active Decision on the same source, so writing the
            # terminal here would close a source whose effects are incomplete.
            evidence = await load_wechat_source_terminal_evidence(
                db,
                message_id=source_id,
            )
            parse_status, withhold_reason = reduce_source_terminal_status(
                proposed_terminal="parsed",
                **evidence,
            )
            if parse_status is None:
                logger.info(
                    "source terminal withheld: message=%s reason=%s",
                    source_id,
                    withhold_reason,
                )
                return
        # 负责方都已直写 ERPNext，终态当场写回消息口（不再等老库提交）。
        await save_parse_state(
            message,
            parse_status,
            parsed_type=(
                "business_agent_review_context"
                if has_review_context
                else (
                    executions[0].candidate.record_type
                    if len({item.candidate.record_type for item in executions}) == 1
                    else "business_agent_batch"
                )
            ),
            parsed_data_json=stable_json(payload),
            parse_confidence=None,
        )
        if parse_status == "parsed":
            await _link_source_reference_documents_for_executions(
                source_id=source_id,
                executions=executions,
            )
    elif source_kind == "mail":
        message = await _mail_store().get_mail(source_id, with_body=False)
        if message is None:
            return
        # Preserve consumed context for the existing mail read model. Decision
        # IDs remain authoritative; this projection does not create a fact.
        context_payloads = [
            item.candidate.command.get("payload") or {}
            for item in executions if item.action == "context"
        ]
        summaries = list(dict.fromkeys(
            str(item["summary"]) for item in context_payloads if item.get("summary")
        ))
        if summaries:
            payload["summary"] = "\n".join(summaries)
        reply_flags = [item["requires_reply"] for item in context_payloads
                       if isinstance(item.get("requires_reply"), bool)]
        if reply_flags:
            payload["requires_reply"] = any(reply_flags)
        message.agent_status = "success"
        message.agent_classification = (
            "business_agent_review_context"
            if has_review_context
            else (
                executions[0].candidate.record_type
                if len(executions) == 1
                else "business_agent_batch"
            )
        )
        message.agent_suggestion_json = stable_json(payload)
        message.agent_summary = (
            "已确认无需进入正式业务台账"
            if all(item.action == "ignore" for item in executions)
            else (
                "已通过 Business Agent Owner 写入并回读"
                if any(
                    item.action == "write" and item.readback is not None
                    for item in executions
                )
                else "已识别为业务上下文，无需新增正式业务事实"
            )
        )
        if all(item.action == "ignore" for item in executions):
            proposed_terminal = "skipped"
        elif any(
            item.action == "write" and item.readback is not None
            for item in executions
        ):
            proposed_terminal = "applied"
        else:
            proposed_terminal = "agent_processed"
        evidence = await load_mail_source_terminal_evidence(
            db,
            message_id=source_id,
        )
        terminal, withhold_reason = reduce_source_terminal_status(
            proposed_terminal=proposed_terminal,
            **evidence,
        )
        if terminal is None:
            # The summary/suggestion projection above stays written; only the
            # lifecycle status keeps its current queue/review owner.
            logger.info(
                "source terminal withheld: message=%s reason=%s",
                source_id,
                withhold_reason,
            )
        else:
            message.review_status = terminal
            message.status = terminal
        # 邮件记在 ERPNext 往来记录上：这几栏改完经邮件口写回（写不进去原样往上抛）。
        await _mail_store().save_mail(
            message, "agent_status", "agent_classification", "agent_suggestion_json", "agent_summary",
            "review_status", "status",
        )


def _mail_store() -> Any:
    """邮件口：来源接入依赖本模块，不能反过来直接引用，经来源接入登记的组合能力取（和消息口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")


def _execution_source_ids(
    execution: CandidateExecution,
) -> tuple[str, tuple[int, ...]]:
    source_kind = (
        "mail"
        if is_semantic_agent_of_kind(execution.candidate.agent_name, "mail")
        else "wechat"
    )
    ids: list[int] = []
    for raw in execution.preview.normalized_command.get(
        "source_message_ids"
    ) or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            ids.append(value)
    return source_kind, tuple(sorted(set(ids)))


def _active_review_ids_for_source(
    *,
    source_kind: str,
    source_id: int,
    executions: list[CandidateExecution],
) -> set[int]:
    active_ids: set[int] = set()
    for execution in executions:
        projection = execution.review_projection
        if (
            projection is None
            or projection.get("source_kind") != source_kind
        ):
            continue
        payload = projection.get("payload") or {}
        try:
            projection_source_id = int(payload.get("source_id"))
            review_id = int(projection.get("review_id"))
        except (TypeError, ValueError):
            continue
        if projection_source_id == source_id:
            active_ids.add(review_id)
    return active_ids


def _review_replacement(execution: CandidateExecution) -> ReviewReplacement | None:
    if execution.review_projection is not None:
        references = (f"待审 {execution.review_projection['review_id']}",)
    elif (execution.decision_state == "consumed" and execution.readback
            and execution.readback.get("verified") is True
            and (execution.action == "write" or execution.preview.status == "duplicate")):
        owner_result = execution.readback.get("owner_result") or (execution.apply_result or {}).get("owner_result") or {}
        result = (execution.preview.preview_result or {}) if execution.action == "context" else owner_result
        if result.get("skipped_details") or result.get("skipped_entries"):
            return None
        existing = [result.get("existing_document"), *(result.get("existing_documents") or ())]
        document_ids = [document.get("document_id") for document in existing if isinstance(document, dict)]
        document_ids.extend(
            (document.get("name") or document.get("document_id")) if isinstance(document, dict) else document
            for document in result.get("documents") or ()
        )
        if result.get("document_id"):
            document_ids.append(result["document_id"])
        references = tuple(dict.fromkeys(f"单据 {value}" for value in document_ids if value))
        if not references:
            references = (f"已办回执 {result.get('prior_decision_id') or execution.decision_id}",)
    else:
        return None
    return ReviewReplacement(execution.candidate.agent_name, execution.preview.normalized_command, references)


async def _reconcile_execution_sources(
    db: AsyncSession,
    *,
    executions: list[CandidateExecution],
    unresolved_failure_source_refs: frozenset[str] = frozenset(),
    scoped_sources: dict[int, str | None] | None = None,
    inventory_wait_source_refs: frozenset[str] = frozenset(),
) -> tuple[int, ...]:
    by_source: dict[
        tuple[str, int],
        list[CandidateExecution],
    ] = {}
    for execution in executions:
        if execution.receipt_replay:
            continue
        source_kind, source_ids = _execution_source_ids(execution)
        for source_id in source_ids:
            by_source.setdefault(
                (source_kind, source_id),
                [],
            ).append(execution)
    # 带提示重读是替哪几张待审单做的（重排时记在排队记录上）：读完由这次的结果接替，
    # 不靠新旧单的来源组合一模一样——同一批图重读时分组常会变（三张一起变成两张加一张）。
    rerun_review_ids = {
        int(review_id)
        for queued in (scoped_sources or {}).values()
        for review_id in (json.loads(queued or "{}").get("reprocess_audit") or {}).get("rerun_review_ids") or ()
    }
    for (source_kind, source_id), source_executions in by_source.items():
        replaced_decision_ids = None
        has_processing_row_duplicate = any(
            (execution.preview.preview_result or {}).get("basis") == "verified_processing_report_row"
            for execution in source_executions
        )
        if scoped_sources is not None or has_processing_row_duplicate:
            decision_ids = {
                execution.decision_id for execution in source_executions
                if execution.decision_state in {"consumed", "review_pending"}
            }
            replaced_decision_ids = {
                decision.supersedes_decision_id
                for decision in (await get_decisions(decision_ids, blobs=())).values()
                if decision.supersedes_decision_id is not None
            }
        active_review_ids = _active_review_ids_for_source(
            source_kind=source_kind,
            source_id=source_id,
            executions=source_executions,
        )
        # 新开的待审单可能挂在同批另一条消息上（几张图并成一张单），说明里写这次重读用到这条来源的所有待审单。
        successor_review_ids = sorted({
            int(execution.review_projection["review_id"]) for execution in source_executions
            if execution.review_projection is not None and execution.review_projection.get("review_id") is not None
        })
        replacement = (
            f"已按重读结果由待审 {'、'.join(str(item) for item in successor_review_ids)} 取代"
            if successor_review_ids else "已按重读结果结案"
        )
        await reconcile_review_projections_for_source(
            db,
            source_kind=source_kind,
            source_id=source_id,
            replaced_decision_ids=replaced_decision_ids,
            replacement_notes={review_id: replacement for review_id in rerun_review_ids},
            replacements=tuple(
                replacement for execution in source_executions
                if (replacement := _review_replacement(execution)) is not None
            ) if source_kind == "wechat" else (),
            partition_results=_reconcile_partition_rows(
                source_executions, source_id
            ),
            active_review_ids=active_review_ids,
        )
        await _mark_source_terminal(
            db,
            source_kind=source_kind,
            source_id=source_id,
            executions=source_executions,
            unresolved_failure_source_refs=unresolved_failure_source_refs,
        )
    presentation_ids = {source_id for source_kind, source_id in by_source if source_kind == "wechat"}
    # 带提示重读命中“等入库自动重试”（external_inventory_shortage，等待窗口内可重试）时没有可落账的 executions，
    # 需同步把触发本次重读的旧待审标为已取代，避免旧待审悬空在待审队列里（#4072）。
    if rerun_review_ids and inventory_wait_source_refs:
        wait_notes = {review_id: "已按重读结果转入等入库自动重试队列" for review_id in rerun_review_ids}
        for source_id in (scoped_sources or ()):
            if ("wechat", source_id) in by_source or f"wechat:{source_id}" not in inventory_wait_source_refs:
                continue
            superseded = await reconcile_review_projections_for_source(
                db,
                source_kind="wechat",
                source_id=source_id,
                replaced_decision_ids=set(),
                replacement_notes=wait_notes,
                active_review_ids=set(),
            )
            if superseded:
                presentation_ids.add(source_id)
    for source_id, queued_payload in (scoped_sources or {}).items():
        if f"wechat:{source_id}" in unresolved_failure_source_refs:
            continue
        message = await load_source_message(db, source_id)
        if message is None or _is_recalled_wechat_message(message) or message.parsed_data_json != queued_payload:
            continue
        previous = json.loads(queued_payload or "{}").get("reprocess_audit", {}).get("previous_projection")
        if previous is None:
            continue
        # A scoped run never owns an omitted result. Restore the projection
        # displaced by queueing, provided no newer projection has taken over.
        # 这条没有负责方写入，不用等老库提交：当场写回消息口，写不进去原样往上抛。
        await save_parse_state(
            message,
            previous["parse_status"],
            parsed_type=previous["parsed_type"],
            parsed_data_json=previous["parsed_data_json"],
            parse_confidence=previous["parse_confidence"],
        )
        presentation_ids.add(source_id)
    return tuple(sorted(presentation_ids))


async def refresh_promotion_presentations_after_commit(
    db: AsyncSession,
    *,
    source_ids: tuple[int, ...],
) -> None:
    """Close covered context and refresh the WeChat projection after Owner effects commit.

    The projection is a rebuildable read model and the safe wrapper commits on
    its own, so this never runs inside an Owner effect transaction.  The
    ingress shell owns the projection writer; resolve it as a declared Profile
    capability so the Agent runtime keeps no import edge into
    ``platform.source_ingress`` and a missing provider fails closed.
    """
    if not source_ids:
        return
    from backend.architecture.profile_registry import get_runtime_registry

    closed_ids = await _close_covered_wechat_context(db, source_ids)
    refresh = get_runtime_registry().resolve_capability(
        "ingress.presentation_projection.platform.source_ingress",
        "refresh_wechat_presentations_for_sources_safely",
    )
    await refresh(db, source_ids=sorted(set(source_ids) | closed_ids))


async def _close_covered_wechat_context(db: AsyncSession, source_ids: tuple[int, ...]) -> set[int]:
    """Close supporting messages with no separate posting and a verified primary."""
    from .source_cluster_store import source_history

    refs = {f"wechat:{number}" for number in source_ids}
    history = await source_history(source_refs=refs, statuses=("completed", "completed_with_quarantine"), members=True)
    clusters = {cluster.id: cluster for _, cluster in history}
    ids = set(source_ids)
    ids.update(int(member.source_id) for cluster in clusters.values() for member in cluster.members
               if member.source_kind == "wechat" and member.source_id.isdecimal())
    store = source_message_store()
    messages = await store.get_messages(ids, with_links=True)
    closed_ids = set()
    # 补充凭据（source_reference）在消费落库/同批收尾时，若尚未挂单且其已消费决定里含正式业务单据，
    # 经唯一挂单口 link_documents 挂回该群消息（同时覆盖同批里此前已读完但未挂单的补充凭据兄弟，#4210）。
    unlinked_references = [
        message
        for message in messages.values()
        if not message.links
        and message.parse_status in {"parsed", "reviewed"}
        and message.parsed_type == "source_reference"
    ]
    if unlinked_references:
        unlinked_ids = {int(message.id) for message in unlinked_references}
        allowed_doctypes = _source_message_doctypes()
        # 多来源决定只把第一个来源存成 decision.source_id，因此按整簇成员号查决定，
        # 再按 owner_command.source_message_ids 挂回每条未挂单的补充凭据消息（#4210）。
        ref_decisions = await list_decisions(
            source_kind="wechat",
            source_ids=sorted(ids),
            record_type="source_reference",
            states=("consumed",),
        )
        candidate_pairs_by_source: dict[int, list[tuple[str, str]]] = {}
        all_pairs: list[tuple[str, str]] = []
        for decision in ref_decisions:
            owner_command = decision_row_payload(decision).get("owner_command") or {}
            command_payload = owner_command.get("payload")
            if not isinstance(command_payload, dict):
                continue
            target_ids: list[int] = []
            for raw_id in owner_command.get("source_message_ids") or ():
                try:
                    num = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if num in unlinked_ids and num not in target_ids:
                    target_ids.append(num)
            if not target_ids and str(decision.source_id or "").isdigit() and int(decision.source_id) in unlinked_ids:
                target_ids.append(int(decision.source_id))
            if not target_ids:
                continue
            pairs = _source_reference_document_links(
                command_payload.get("documents"),
                allowed_doctypes,
            )
            if not pairs:
                continue
            all_pairs.extend(pairs)
            for target_id in target_ids:
                candidate_pairs_by_source.setdefault(target_id, []).extend(pairs)
        submitted_pairs = set(await _filter_submitted_source_reference_documents(all_pairs))
        link_specs: list[tuple[str, str, list[int]]] = []
        linked_source_ids: set[int] = set()
        for target_id, pairs in candidate_pairs_by_source.items():
            for doctype, name in dict.fromkeys(pairs):
                if (doctype, name) in submitted_pairs:
                    link_specs.append((doctype, name, [target_id]))
                    linked_source_ids.add(target_id)
        if link_specs:
            await store.link_documents(link_specs)
            closed_ids.update(linked_source_ids)
    for message in messages.values():
        if (message.links or message.parse_status not in {"parsed", "reviewed"}
                or message.parsed_type not in {"business_agent_linked_context", "business_agent_review_context"}):
            continue
        try:
            projection = json.loads(message.parsed_data_json or "{}")
        except ValueError:
            continue
        if not isinstance(projection, dict):
            continue
        primary_ids = {value for value in projection.get("review_projection_source_ids") or () if isinstance(value, int)}
        primary = projection.get("primary_message_id")
        if (isinstance(primary, int) and projection.get("schema_version") == "business_agent_linked_source.v3"
                and message.id in (projection.get("source_message_ids") or ())):
            primary_ids.add(primary)
        primary_ids.discard(message.id)
        if not primary_ids or not primary_ids <= messages.keys():
            continue
        primaries = [messages[number] for number in primary_ids]
        if not all(source.links and source.parse_status in {"parsed", "reviewed"}
                   and source.group_name == message.group_name for source in primaries):
            continue
        for source in [message, *primaries]:
            evidence = await load_wechat_source_terminal_evidence(db, message_id=source.id)
            terminal, _ = reduce_source_terminal_status(proposed_terminal=source.parse_status, **evidence)
            if terminal is None or (source is not message and not any(
                    decision.state == "consumed" and decision.readback_verified for decision in evidence["write_decisions"])):
                break
        else:
            # 同一主消息也可能办过其他单，保留覆盖依据，不能把其所有单据都挂到附图上。
            await store.set_parse_state(message.id, "skipped")
            closed_ids.add(message.id)
    return closed_ids


def _multi_candidate_processing_write_groups(
    executions: list[CandidateExecution],
) -> list[list[CandidateExecution]]:
    grouped: dict[
        tuple[str, tuple[str, ...]],
        list[CandidateExecution],
    ] = {}
    for execution in executions:
        if (
            execution.action != "write"
            or execution.readback is None
            or execution.decision_state != "consumed"
            or execution.candidate.record_type != "processing_tasks"
        ):
            continue
        key = (
            execution.candidate.record_type,
            tuple(sorted(execution.candidate.source_refs)),
        )
        grouped.setdefault(key, []).append(execution)
    return [items for items in grouped.values() if len(items) > 1]


async def _verify_multi_candidate_owner_effects(
    db: AsyncSession,
    *,
    executions: list[CandidateExecution],
) -> None:
    """Re-read every same-source Processing command after all siblings ran."""

    for group in _multi_candidate_processing_write_groups(executions):
        for execution in group:
            decision = await _decision_row(db, execution.decision_id)
            preview = await preview_consumed_decision_recovery(
                db,
                candidate=_candidate_from_persisted_decision(decision),
                decision_id=execution.decision_id,
            )
            if preview.status != "duplicate":
                raise BusinessAgentCoordinatorTechnicalError(
                    "owner_cluster_readback_failed:"
                    f"{execution.decision_id}:{preview.status}",
                    category="owner_readback",
                    source_refs=execution.candidate.source_refs,
                    retryable=False,
                )


def _promotion_processing_group_key(
    raw: dict[str, Any],
) -> tuple[str, ...] | None:
    """Identify a pending entry of a same-source Processing write group."""

    if (
        str(raw.get("record_type") or "") != "processing_tasks"
        or str(raw.get("action") or "") != "write"
    ):
        return None
    return tuple(sorted(str(ref) for ref in raw.get("source_refs") or []))


async def promote_source_cluster_owner_effects(
    db: AsyncSession,
    *,
    claim: SourceClusterClaim,
) -> SourceClusterPromotionResult:
    """Apply persisted review-only Decisions without another model call."""

    if not claim.promotion_only or not claim.claim_token:
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_claim_invalid",
            category="owner_promotion_contract",
            retryable=False,
        )
    if business_agent_decision_mode() != "enforced":
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_requires_enforced_mode",
            category="owner_promotion_mode",
            retryable=True,
        )
    persisted = await load_source_cluster_promotion_payload(
        db,
        claim=claim,
    )
    raw_executions = [
        item
        for item in persisted.get("executions") or []
        if isinstance(item, dict)
    ]
    pending = [
        item
        for item in raw_executions
        if str(item.get("action") or "") in {"write", "context"}
        and str(item.get("decision_state") or "") == "current"
        and item.get("readback") is None
    ]
    if not pending:
        raise BusinessAgentCoordinatorTechnicalError(
            "owner_promotion_execution_missing",
            category="owner_promotion_contract",
            retryable=False,
        )
    group_size: dict[tuple[str, ...], int] = {}
    for item in pending:
        item_group_key = _promotion_processing_group_key(item)
        if item_group_key is not None:
            group_size[item_group_key] = (
                group_size.get(item_group_key, 0) + 1
            )
    # Same-source Processing write groups verify and commit as one unit, so
    # park their members adjacent; every other entry keeps its relative order.
    pending = sorted(
        pending,
        key=lambda item: _promotion_processing_group_key(item) or (),
    )

    persisted_decision_ids = tuple(
        str(item.get("decision_id") or "")
        for item in raw_executions
        if str(item.get("decision_id") or "")
    )
    entry_decisions = await list_decisions(decision_ids=persisted_decision_ids)
    effective_decisions_by_entry_id: dict[str, DecisionRecord] = {}
    effective_resolution_errors_by_entry_id: dict[str, Exception] = {}
    persisted_decisions: list[DecisionRecord] = []
    seen_effective_decision_ids: set[str] = set()
    for entry_decision in entry_decisions:
        try:
            effective_decision = await _latest_owner_promotion_decision(
                db,
                persisted=entry_decision,
            )
        except Exception as exc:
            effective_resolution_errors_by_entry_id[
                entry_decision.decision_id
            ] = exc
            continue
        effective_decisions_by_entry_id[entry_decision.decision_id] = (
            effective_decision
        )
        if effective_decision.decision_id not in seen_effective_decision_ids:
            persisted_decisions.append(effective_decision)
            seen_effective_decision_ids.add(effective_decision.decision_id)
    candidates_by_decision: dict[str, CompiledCandidateV1] = {}
    for persisted_decision in persisted_decisions:
        try:
            candidates_by_decision[persisted_decision.decision_id] = (
                _candidate_from_persisted_decision(persisted_decision)
            )
        except BusinessAgentCoordinatorTechnicalError:
            # The candidate's own promotion branch below records the precise
            # deterministic contract failure without blocking valid siblings.
            continue
    wechat_ids = {
        int(source_ref.removeprefix("wechat:"))
        for candidate in candidates_by_decision.values()
        for source_ref in candidate.source_refs
        if source_ref.startswith("wechat:")
        and source_ref.removeprefix("wechat:").isdigit()
    }
    source_text_by_ref = {
        f"wechat:{message.id}": str(message.content or "")
        for message in (
            (await load_source_messages(db, wechat_ids)).values()
            if wechat_ids
            else []
        )
    }
    semantic_candidates = persisted.get("semantic_candidates") or {}
    processing_coverage_failures = _processing_promotion_source_coverage_failures(
        source_text_by_ref=source_text_by_ref,
        candidates_by_decision=candidates_by_decision,
        effect_coverage=(
            semantic_candidates.get("effect_coverage") or ()
            if isinstance(semantic_candidates, dict)
            else ()
        ),
    )
    obsolete_return_refs = compiler_policy().services.obsolete_inspected_return_candidate_refs(
        semantic_candidates,
        {ref: {"content": content} for ref, content in source_text_by_ref.items()},
    )

    replacements: dict[str, dict[str, Any]] = {}
    promoted: list[CandidateExecution] = []
    failures: list[dict[str, Any]] = []
    group_executions: dict[tuple[str, ...], list[CandidateExecution]] = {}
    group_entry_decision_ids: dict[tuple[str, ...], list[str]] = {}
    failed_groups: set[tuple[str, ...]] = set()
    for raw in pending:
        entry_decision_id = str(raw.get("decision_id") or "")
        effective_decision_id = entry_decision_id
        source_refs = tuple(
            str(item) for item in raw.get("source_refs") or []
        )
        group_key = _promotion_processing_group_key(raw)
        if group_key is None or group_size[group_key] < 2:
            group_key = None
        if group_key is not None and group_key in failed_groups:
            continue
        try:
            # One short transaction per candidate: a lost lease must surface
            # before this candidate's write phase, not after its effects.
            await _claimed_row(
                db,
                claim=claim,
                expected_status="promotion_running",
            )
            resolution_error = effective_resolution_errors_by_entry_id.get(
                entry_decision_id
            )
            if resolution_error is not None:
                raise resolution_error
            decision = effective_decisions_by_entry_id.get(
                entry_decision_id
            )
            # 前面的候选可能已经把它换掉（老写法里会话对象跟着刷新）：用前重读。
            await _reload_decisions((decision,))
            if decision is None:
                raise BusinessAgentCoordinatorTechnicalError(
                    "owner_promotion_decision_missing",
                    category="owner_promotion_contract",
                    source_refs=source_refs,
                    retryable=False,
                )
            effective_decision_id = decision.decision_id
            decision_payload = decision_row_payload(decision)
            candidate = _candidate_from_persisted_decision(decision)
            source_refs = candidate.source_refs
            if decision.state == "current" and candidate.candidate_ref in obsolete_return_refs:
                raise BusinessAgentCoordinatorTechnicalError(
                    "owner_promotion_inspected_return_source_binding_changed",
                    category="owner_promotion_contract",
                    source_refs=candidate.source_refs,
                    retryable=False,
                )
            missing_source_ids = processing_coverage_failures.get(
                effective_decision_id
            )
            if missing_source_ids:
                raise BusinessAgentCoordinatorTechnicalError(
                    "owner_promotion_processing_source_id_coverage_missing:"
                    + ",".join(missing_source_ids),
                    category="owner_promotion_contract",
                    source_refs=candidate.source_refs,
                    retryable=False,
                )
            if decision.state == "review_pending":
                projection = await current_review_projection_for_decision(
                    db,
                    decision=decision,
                )
                if projection is None:
                    raise BusinessAgentCoordinatorTechnicalError(
                        "owner_promotion_successor_review_projection_missing",
                        category="review_projection_contract",
                        source_refs=candidate.source_refs,
                        retryable=False,
                    )
                execution = CandidateExecution(
                    candidate=candidate,
                    preview=_owner_preview_from_persisted_decision(
                        decision
                    ),
                    decision_id=decision.decision_id,
                    action=decision.action,
                    decision_state=decision.state,
                    review_projection=projection,
                    apply_result=None,
                    readback=None,
                    repreflight_count=0,
                )
            elif decision.state == "consumed":
                try:
                    preview = _owner_preview_from_persisted_decision(
                        decision
                    )
                except BusinessAgentCoordinatorTechnicalError as exc:
                    raise BusinessAgentCoordinatorTechnicalError(
                        "owner_promotion_consumed_preview_invalid",
                        category="owner_promotion_contract",
                        source_refs=candidate.source_refs,
                        retryable=False,
                    ) from exc
                execution = CandidateExecution(
                    candidate=candidate,
                    preview=preview,
                    decision_id=decision.decision_id,
                    action=decision.action,
                    decision_state=decision.state,
                    review_projection=None,
                    apply_result=None,
                    readback=decision_payload.get("readback"),
                    repreflight_count=0,
                )
            elif decision.state == "current":
                preview = await preview_owner_command(
                    db,
                    candidate=candidate,
                )
                usage = dict(decision_payload.get("usage") or {})
                execution = await _execute_candidate(
                    db,
                    candidate=candidate,
                    preview=preview,
                    source_cluster_id=claim.cluster_row_id,
                    observation_hash=str(
                        decision_payload.get("observation_hash") or ""
                    ),
                    tool_bundle_hash=(
                        str(decision_payload.get("tool_bundle_hash"))
                        if decision_payload.get("tool_bundle_hash")
                        is not None
                        else None
                    ),
                    model=str(
                        decision_payload.get("model")
                        or decision.model
                        or ""
                    ),
                    usage=usage,
                    model_call_count=int(
                        usage.get("model_call_count") or 0
                    ),
                    context_call_count=int(
                        usage.get("context_call_count") or 0
                    ),
                )
            else:
                raise BusinessAgentCoordinatorTechnicalError(
                    "owner_promotion_decision_state_invalid:"
                    f"{decision.state}",
                    category="owner_promotion_state",
                    source_refs=candidate.source_refs,
                    retryable=(decision.state == "applying"),
                )
            promoted.append(execution)
            replacements[entry_decision_id] = {
                **raw,
                "decision_id": execution.decision_id,
                "record_type": execution.candidate.record_type,
                "source_refs": list(execution.candidate.source_refs),
                "action": execution.action,
                "decision_state": execution.decision_state,
                "readback": execution.readback,
                **_execution_partition_payload(execution),
            }
            if group_key is not None:
                # Group members verify as one unit at the group
                # tail, outside this try; a unit failure raises out of the
                # loop and discards the round's bookkeeping whole.
                group_executions.setdefault(group_key, []).append(
                    execution
                )
                group_entry_decision_ids.setdefault(
                    group_key,
                    [],
                ).append(entry_decision_id)
        except Exception as exc:
            # The failed candidate may have changed its Decisions; reload the
            # persisted ones so later candidates and the cluster tail read the
            # current state.
            await _reload_decisions(effective_decisions_by_entry_id.values())
            # Bookkeeping maps only to verified effects: if this entry was
            # recorded as promoted in this same round, undo that record so a
            # failed candidate can never surface as a consumed replacement.
            recorded_decision_id = str(
                (replacements.get(entry_decision_id) or {}).get(
                    "decision_id"
                )
                or ""
            )
            if recorded_decision_id and any(
                execution.decision_id == recorded_decision_id
                for execution in promoted
            ):
                replacements.pop(entry_decision_id, None)
                promoted = [
                    execution
                    for execution in promoted
                    if execution.decision_id != recorded_decision_id
                ]
            retryable = bool(getattr(exc, "retryable", True))
            category = str(
                getattr(exc, "category", "")
                or "owner_promotion_candidate"
            )
            waiting_since = None
            if category == INVENTORY_WAIT_CATEGORY:
                # 等多久、何时转值班台只有 source_journal 那一份规则；这里要当场知道还等不等，好决定作不作废这张决定。
                from backend.timeutils import utc_now
                since, retryable = inventory_wait((persisted.get('owner_promotion') or {}).get('failures') or [], utc_now())
                waiting_since = since.isoformat()
            reason = f"{type(exc).__name__}:{exc}"
            failure = {
                **({'waiting_since': waiting_since} if waiting_since else {}),
                "detail": getattr(exc, "detail", None),
                "category": category,
                "reason": reason,
                "source_refs": list(source_refs),
                "retryable": retryable,
                "failure_fingerprint": _hash(
                    {
                        "entry_decision_id": entry_decision_id,
                        "effective_decision_id": effective_decision_id,
                        "category": category,
                        "reason": reason,
                        "source_refs": list(source_refs),
                    }
                ),
            }
            if group_key is not None:
                # Drop the earlier group members so re-entry re-applies the
                # whole unit and their sources join this one failure record.
                failed_groups.add(group_key)
                sibling_entry_ids = [
                    sibling_id
                    for sibling_id in group_entry_decision_ids.get(
                        group_key,
                        [],
                    )
                    if sibling_id != entry_decision_id
                ]
                sibling_decision_ids = {
                    str(replacements[sibling_id].get("decision_id") or "")
                    for sibling_id in sibling_entry_ids
                }
                for sibling_id in sibling_entry_ids:
                    replacements.pop(sibling_id, None)
                promoted = [
                    execution
                    for execution in promoted
                    if execution.decision_id not in sibling_decision_ids
                ]
                failure["source_refs"] = sorted(
                    set(failure["source_refs"]) | set(group_key)
                )
            failures.append(failure)
            if not retryable:
                await invalidate_decision_v2(
                    db,
                    decision_id=effective_decision_id,
                    reason=reason,
                )
                replacements[entry_decision_id] = {
                    **raw,
                    "decision_id": effective_decision_id,
                    "decision_state": "invalidated",
                    "promotion_failure": failure,
                }
            continue
        if group_key is None:
            continue
        if len(group_executions[group_key]) < group_size[group_key]:
            continue
        # The unit verifies as a whole; a failed readback raises out of the
        # loop so re-entry re-applies every member instead of trusting a
        # partial group.
        await _verify_multi_candidate_owner_effects(
            db,
            executions=group_executions[group_key],
        )

    # 老写法里这些决定是会话对象，再读就是新值：这里统一重读一遍。
    await _reload_decisions([*entry_decisions, *effective_decisions_by_entry_id.values()])
    resolved_review_executions: list[CandidateExecution] = []
    for raw in raw_executions:
        entry_id = str(raw.get("decision_id") or "")
        if raw.get("action") != "review" or entry_id in replacements:
            continue
        successor = effective_decisions_by_entry_id.get(entry_id)
        original = next(
            (row for row in entry_decisions if row.decision_id == entry_id), None
        )
        readback = decision_row_payload(successor).get("readback") if successor else None
        if (
            original is None or original.state != "superseded"
            or successor is None
            or successor.supersedes_decision_id != entry_id
            or successor.source_key != original.source_key
            or successor.record_type != original.record_type
            or not verified_consumed_owner_decision({**decision_row_payload(successor), "state": successor.state})
        ):
            continue
        candidate = candidates_by_decision.get(successor.decision_id)
        if candidate is None or set(candidate.source_refs) != set(raw.get("source_refs") or ()):
            continue
        replacements[entry_id] = {
            **raw, "decision_id": successor.decision_id,
            "record_type": candidate.record_type, "action": successor.action,
            "decision_state": successor.state, "readback": readback,
        }
        resolved_review_executions.append(CandidateExecution(
            candidate=candidate, preview=_owner_preview_from_persisted_decision(successor),
            decision_id=successor.decision_id, action=successor.action,
            decision_state=successor.state, review_projection=None, apply_result=None,
            readback=readback, repreflight_count=0,
        ))

    active_review_executions = await _current_persisted_review_executions(
        db,
        decisions=persisted_decisions,
    )
    # #893：呈现输入按候选 lineage 归并前轮已成功的兄弟，消息 projection
    # 才能包含它们的 decision_ids/record_types；仍未解决的永久失败兄弟
    # 保持故障呈现，不给同源消息写 parsed 终态。
    prior_consumed_executions = _prior_consumed_promotion_executions(
        raw_executions=raw_executions,
        effective_decisions_by_entry_id=effective_decisions_by_entry_id,
        replaced_entry_ids=set(replacements),
        promoted_source_refs=frozenset(
            source_ref
            for execution in promoted
            for source_ref in execution.candidate.source_refs
        ),
    )
    unresolved_failures = await unresolved_prior_promotion_failures(
        db,
        executions=raw_executions,
        replaced_decision_ids=(
            str(replacement.get("decision_id") or "")
            for replacement in replacements.values()
        ),
    )
    presentation_source_ids = await _reconcile_execution_sources(
        db,
        scoped_sources={} if persisted.get("scoped_reprocess") else None,
        executions=[
            *promoted,
            *active_review_executions,
            *resolved_review_executions,
            *prior_consumed_executions,
        ],
        unresolved_failure_source_refs=frozenset(
            str(source_ref)
            for failure in unresolved_failures
            for source_ref in failure.get("source_refs") or []
        ),
    )
    status = await complete_source_cluster_promotion(
        db,
        claim=claim,
        execution_replacements=replacements,
        promotion_failures=failures,
    )
    await db.flush()
    return SourceClusterPromotionResult(
        source_cluster_id=claim.cluster_row_id,
        source_cluster_status=status,
        execution_replacements=replacements,
        executions=tuple(promoted),
        failures=tuple(failures),
        presentation_source_ids=presentation_source_ids,
    )
