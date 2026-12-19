"""Failure-isolated coordinator for semantic Business Agent candidates."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_typed_command_compiler import CompiledBatchV1, CompiledCandidateV1
from .business_agent_owner_execution import (
    BusinessAgentCoordinatorTechnicalError,
    CandidateExecution,
    _decision_inputs,
    _execute_candidate,
    adopt_journal_numeric_identity,
    _reconcile_execution_sources,
    _verify_multi_candidate_owner_effects,
)
from .business_agent_owner import preview_owner_candidates, preview_owner_command
from .business_agent_registry import runtime_fingerprint


@dataclass(frozen=True)
class SemanticExecutionFailure:
    observation_key: str
    source_refs: tuple[str, ...]
    record_type: str
    category: str
    reason: str
    retryable: bool
    detail: dict[str, Any] | None = None


@dataclass(frozen=True)
class SemanticCoordinatorResult:
    runtime_fingerprint: str
    executions: tuple[CandidateExecution, ...]
    failures: tuple[SemanticExecutionFailure, ...]
    source_retry_refs: tuple[str, ...]
    non_business_source_refs: tuple[str, ...]
    presentation_source_ids: tuple[int, ...] = ()

    @property
    def review_count(self) -> int:
        return sum(item.action == "review" for item in self.executions)

    @property
    def write_count(self) -> int:
        return sum(
            item.action == "write" and item.readback is not None
            for item in self.executions
        )


def _failure(
    candidate: CompiledCandidateV1,
    exc: BaseException,
) -> SemanticExecutionFailure:
    return SemanticExecutionFailure(
        observation_key=candidate.observation_key,
        source_refs=candidate.source_refs,
        record_type=candidate.record_type,
        category=str(
            getattr(exc, "category", "") or "candidate_orchestration"
        ),
        reason=f"{type(exc).__name__}:{exc}",
        retryable=bool(getattr(exc, "retryable", True)),
        detail=getattr(exc, "detail", None),
    )


# 微信读单员工排队待读的统一状态（加工、贸易、生长三条链都用这一个）。
QUEUED_SOURCE_PARSE_STATUS = "agent_pending"


async def _sources_settled_while_reading(
    db: AsyncSession, scoped_sources: dict[int, str | None] | None,
) -> frozenset[str]:
    """定向重读的来源里，读的期间已被别处办掉的（不再是排队时那一份、也不在排队状态）。"""

    if not scoped_sources:
        return frozenset()
    from .original_source_read import load_source_messages

    rows = (await load_source_messages(db, scoped_sources)).values()
    return frozenset(
        f"wechat:{int(row.id)}" for row in rows
        if row.parse_status != QUEUED_SOURCE_PARSE_STATUS or row.parsed_data_json != scoped_sources[int(row.id)]
    )


async def execute_semantic_business_agent_batch(
    db: AsyncSession,
    *,
    compiled: CompiledBatchV1,
    semantic_payload: dict[str, Any],
    tool_bundle: dict[str, Any] | None,
    model: str,
    usage: dict[str, Any],
    model_call_count: int,
    context_call_count: int,
    source_cluster_id: int | None = None,
    scoped_sources: dict[int, str | None] | None = None,
    relation_dependencies: dict[str, tuple[str, ...]] | None = None,
    refresh_relation_candidate: Callable[[CompiledCandidateV1], Awaitable[tuple[CompiledCandidateV1, int]]] | None = None,
) -> SemanticCoordinatorResult:
    """Execute compiled facts one candidate at a time and continue after failures.

    Model inference and visual verification happen before this boundary.
    Relation snapshots also precede every Owner effect in this batch; an
    evidence dependency must not treat that snapshot as a post-write read.
    负责方都直写 ERPNext：落地前重核预演凭据和单据版本、来源键唯一，重复来源会被 ERPNext 拒；
    这里不再开老库写锁、不再按候选开保存点（老库里没有要随候选撤回的写入）。
    """

    observation_hash, tool_bundle_hash = _decision_inputs(
        observation=semantic_payload,
        tool_bundle=tool_bundle,
    )
    executions: list[CandidateExecution] = []
    failures: list[SemanticExecutionFailure] = []
    dependencies = relation_dependencies or {}
    # Independent commands retain their order. Dependents get one fresh
    # preparation after all their prerequisites have verified Owner effects.
    ordered = [c for c in compiled.candidates if c.candidate_ref not in dependencies]
    ordered.extend(c for c in compiled.candidates if c.candidate_ref in dependencies)
    settled_meanwhile = await _sources_settled_while_reading(db, scoped_sources)
    for candidate in ordered:
        if settled_meanwhile.intersection(candidate.source_refs):
            # 重读排队后、读完之前，这条来源已被人办掉（驳回、确认入账或照原样记）：以人办的为准，
            # 这次重读的结果作废，不写单、不再开待审。
            continue
        if (scoped_sources is not None and candidate.record_type == "ignore"
                and candidate.candidate_ref.startswith("ignore:")):
            # On a directed replay, coverage outside the requested facts is
            # evidence that a source was read, not authority to close it.
            continue
        candidate_tool_hash = tool_bundle_hash
        candidate_context_calls = context_call_count
        try:
            if candidate.candidate_ref in dependencies and refresh_relation_candidate:
                verified = {e.candidate.candidate_ref for e in executions
                            if e.readback is not None and e.readback.get("verified") is True}
                if set(dependencies[candidate.candidate_ref]).issubset(verified):
                    candidate, fresh_context_calls = await refresh_relation_candidate(candidate)
                    candidate_context_calls += fresh_context_calls
                    _, candidate_tool_hash = _decision_inputs(
                        observation=semantic_payload,
                        tool_bundle={"results": candidate.command.get("formal_context") or []},
                    )
            candidate = await adopt_journal_numeric_identity(db, candidate=candidate)
            plans = await preview_owner_candidates(db, candidate=candidate, preview_command=preview_owner_command)
        except Exception as exc:
            failures.append(_failure(candidate, exc))
            continue
        for child, preview in plans:
            try:
                execution = await _execute_candidate(
                    db, candidate=child, preview=preview,
                    observation_hash=observation_hash, tool_bundle_hash=candidate_tool_hash,
                    model=model, usage=usage, model_call_count=model_call_count,
                    context_call_count=candidate_context_calls, source_cluster_id=source_cluster_id,
                )
            except Exception as exc:
                failures.append(_failure(child, exc))
                continue
            executions.append(execution)

    # Same-source Processing siblings can only be re-checked after every
    # candidate has applied; the failing sources join the technical failure
    # set instead of aborting or replaying the already-written Owner effects.
    try:
        await _verify_multi_candidate_owner_effects(
            db,
            executions=executions,
        )
    except BusinessAgentCoordinatorTechnicalError as exc:
        verify_source_refs = tuple(
            sorted(set(getattr(exc, "source_refs", None) or ()))
        )
        matched = [
            execution
            for execution in executions
            if verify_source_refs
            and set(execution.candidate.source_refs).intersection(
                verify_source_refs
            )
        ]
        if not matched:
            raise
        failures.append(_failure(matched[0].candidate, exc))

    failed_sources = {
        source_ref
        for failure in failures
        for source_ref in failure.source_refs
    }
    non_wait_failed_sources = {
        source_ref
        for failure in failures
        if not (failure.category == "external_inventory_shortage" and failure.retryable)
        for source_ref in failure.source_refs
    }
    inventory_wait_sources = frozenset(failed_sources - non_wait_failed_sources)
    reconciled_executions = [
        execution
        for execution in executions
        if not failed_sources.intersection(execution.candidate.source_refs)
    ]
    presentation_source_ids = await _reconcile_execution_sources(
        db,
        executions=reconciled_executions,
        scoped_sources=scoped_sources,
        unresolved_failure_source_refs=(
            frozenset(failed_sources | set(compiled.source_retry_refs))
            if scoped_sources is not None else frozenset()
        ),
        inventory_wait_source_refs=inventory_wait_sources,
    )
    retry_refs = tuple(
        sorted(set(compiled.source_retry_refs) | failed_sources)
    )
    return SemanticCoordinatorResult(
        runtime_fingerprint=runtime_fingerprint(),
        executions=tuple(executions),
        failures=tuple(failures),
        source_retry_refs=retry_refs,
        non_business_source_refs=compiled.non_business_source_refs,
        presentation_source_ids=presentation_source_ids,
    )
