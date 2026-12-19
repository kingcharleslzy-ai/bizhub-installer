"""The one source phase driver; domain preparation and existing Owners stay outside."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any

from .business_agent_stage_reuse import visual_result_from_checkpoint
from .execution import execution_scope
from .source_journal import SourceClusterStateError


@dataclass
class InferenceCheckpoint:
    value: Any
    updates: dict[str, Any]
    model_call_count: int = 0


@dataclass
class PreparedBatch:
    value: Any
    historical_visual_fingerprints: dict[str, str] | None = None


@dataclass
class SourceCoverageOutcome:
    semantic_payload: dict[str, Any]
    processed_part_refs: tuple[str, ...]
    failures: tuple[dict[str, Any], ...] = ()
    review_source_refs: tuple[str, ...] = ()
    model_call_count: int = 0


@dataclass
class PendingSourceCommit:
    coverage: SourceCoverageOutcome
    output: dict[str, Any]
    value: Any = None


@dataclass
class SourceRunResult:
    claim: Any
    value: Any = None
    error: BaseException | None = None
    failure: dict[str, Any] | None = None


async def _save_checkpoint(store, claim, updates):
    # Re-write only the same completed observation after a stale SQLite snapshot.
    for attempt in range(len(store.checkpoint_retry_delays) + 1):
        try:
            await store.journal.checkpoint_source_cluster(claim=claim, updates=updates)
            await store.commit()
            return
        except Exception as exc:
            if not store.is_contention(exc):
                raise
            await store.rollback()
            if attempt == len(store.checkpoint_retry_delays):
                raise
            await asyncio.sleep(store.checkpoint_retry_delays[attempt])


# 发版停进程时读完手上这批再停：收到停止后不再领新批，手上的读完；最多等多久由服务的停止时限定（发布入口一处）。
_DRAIN = {"requested": False, "active": 0}


def request_source_drain() -> None:
    _DRAIN["requested"] = True


def active_source_executions() -> int:
    return _DRAIN["active"]


async def run_source_lifecycle(*, manifest, identity, store, preparation, consumer, claim=None):
    """读单员工处理一窗的共用入口：这一窗里调 ERPNext 都用读单账号（内核的当前助手标记）。"""
    from backend.kernel.runtime.public import acting_agent

    if _DRAIN["requested"]:
        raise asyncio.CancelledError("source_drain_requested")
    _DRAIN["active"] += 1
    try:
        with acting_agent("reader_agent"):
            return await _run_source_lifecycle(manifest=manifest, identity=identity, store=store,
                                               preparation=preparation, consumer=consumer, claim=claim)
    finally:
        _DRAIN["active"] -= 1


async def _run_source_lifecycle(*, manifest, identity, store, preparation, consumer, claim=None):
    existing = await consumer.existing(manifest)
    if existing is not None:
        return SourceRunResult(None, existing)
    budget = None
    calls = 0
    try:
        if claim is None:
            claim = await store.claim(manifest, identity)
            await store.commit()
        await consumer.admitted(manifest, claim)
        if claim.promotion_only:
            return SourceRunResult(claim, await consumer.resume_persisted_effects(claim))
        if not claim.should_run:
            return SourceRunResult(claim)
        budget = await store.journal.begin_source_cluster_execution(claim=claim, timeout_seconds=store.timeout_seconds)
        await store.commit()
        with execution_scope(budget):
            # Name snapshots follow the committed revision before any context, prompt or compile reads them.
            await store.refresh_published_snapshots()
            inference = preparation.reuse(claim, manifest)
            # A stored extraction may need its original visual evidence. A missing
            # or interrupted checkpoint gets one fresh read through the active reader.
            while True:
                reused = inference is not None
                if inference is None:
                    context = await preparation.read_context(manifest)
                    await store.release_reads()
                    inference = await preparation.infer(manifest, context)
                    calls += inference.model_call_count
                inference = preparation.sanitize(inference, manifest)
                await _save_checkpoint(store, claim, inference.updates)
                await store.journal.renew_source_cluster_execution_budget_after_checkpoint(claim=claim, budget=budget,
                    completed_stage="semantic_inference", timeout_seconds=store.timeout_seconds)
                await store.commit()
                await store.release_reads()
                # 编译所读的名称快照随已提交代次刷新（停用即退出新解析，不等进程重启）。
                await store.refresh_published_snapshots()
                prepared = await preparation.compile(inference, visual=None)
                await store.release_reads()
                expected = prepared.historical_visual_fingerprints
                if expected is None:
                    break
                visual = (claim.reused_result or {}).get("visual_verification") if reused else None
                if isinstance(visual, dict) and claim.reuse_mode == "deterministic_only" and (
                    visual.get("candidate_fingerprints") == expected
                    and not any(f.get("retryable") or f.get("category") == "execution_budget"
                                for f in visual.get("technical_failures") or ())
                ):
                    restored = visual_result_from_checkpoint(visual)
                    payload = {**restored.to_payload(), "candidate_fingerprints": expected}
                    prepared = await preparation.compile(inference, visual=(payload, restored))
                    await store.release_reads()
                    break
                if not reused:
                    raise ValueError("reader_returned_legacy_candidates_without_checkpoint")
                claim = replace(claim, reuse_mode="full_inference", reused_result=None, reuse_source_cluster_id=None)
                inference = None
            budget.check()
            pending = await consumer.consume(prepared, claim)
            # Prepared, Decision/Owner/Review and source completion share this commit.
            status = await store.journal.complete_source_cluster(claim=claim,
                semantic_payload=pending.coverage.semantic_payload,
                processed_part_refs=pending.coverage.processed_part_refs,
                output=pending.output, failures=pending.coverage.failures,
                review_source_refs=pending.coverage.review_source_refs, model_call_count=calls)
            pending.output["source_cluster_status"] = status
            await consumer.project_pending(pending)
            await store.commit()
            await consumer.after_commit(pending)
            return SourceRunResult(claim, pending.value if pending.value is not None else pending.output)
    except asyncio.CancelledError:
        if budget is not None:
            budget.cancel_event.set()
        if claim is not None and claim.claim_token:
            async def release():
                await store.rollback()
                failure = {"category": "worker_cancelled", "reason": "worker_cancelled_before_source_cluster_completion",
                    "source_refs": [], "retryable": True, "failure_fingerprint": store.cancellation_fingerprint(claim)}
                if claim.promotion_only:
                    await store.journal.fail_source_cluster_promotion(claim=claim, failure=failure, retry_seconds=1)
                else:
                    await store.journal.fail_source_cluster(claim=claim, failure=failure, model_call_count=calls,
                        retry_seconds=1, enforce_model_retry_policy=False)
                await store.commit()
            try:
                await asyncio.shield(release())
            except Exception as exc:
                await store.rollback()
                store.cleanup_failed(exc)
        raise
    except Exception as exc:
        await store.rollback()
        failure = preparation.failure(exc, manifest)
        calls += int(getattr(exc, "model_call_count", 0) or 0)
        lost = isinstance(exc, SourceClusterStateError) and str(exc).startswith("source_cluster_claim_lost:")
        if claim is not None and claim.claim_token and not lost:
            try:
                if claim.promotion_only:
                    await store.journal.fail_source_cluster_promotion(claim=claim, failure=failure)
                else:
                    await store.journal.fail_source_cluster(claim=claim, failure=failure, model_call_count=calls)
                await consumer.project_failure(failure)
                await store.commit()
            except SourceClusterStateError as state_error:
                await store.rollback()
                if not str(state_error).startswith("source_cluster_claim_lost:"):
                    raise
        return SourceRunResult(claim, error=exc, failure=failure)
