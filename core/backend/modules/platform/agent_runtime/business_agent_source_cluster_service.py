"""Persistent SourceCluster queue, coverage and deterministic quarantine."""

from __future__ import annotations

from backend.config import settings
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import random
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now
from .agent_host import installed_agent_host
from .business_agent_semantic_contract import SEMANTIC_RUNTIME_VERSION
from backend.modules.platform.agent_runtime.business_agent_source_manifest import stable_json
from backend.kernel.runtime.public import repository_root


from .source_journal import (
    SourceClusterClaim, SourceClusterStateError,
    source_cluster_execution_key as _journal_execution_key,
    reduce_source_cluster_status, source_cluster_status_from_member_coverage,
    source_cluster_retry_delay_seconds, source_cluster_failure_with_retry_policy,
    TERMINAL_CLUSTER_STATUSES, DEFAULT_CLUSTER_LEASE_SECONDS,
    MAX_PROVIDER_MODEL_ATTEMPTS, MAX_PROVIDER_RETRY_SECONDS,
    PROVIDER_TRANSIENT_FAILURE_CATEGORIES, SOURCE_TECHNICAL_FAILURE_STATUSES,
    PROVIDER_RETRY_EXHAUSTED_CATEGORY, PROVIDER_OUTAGE_RETRY_BASE_SECONDS, EXECUTION_BUDGET_CATEGORY,
    PROVIDER_OUTAGE_RETRY_MAX_SECONDS,
    UNRESOLVED_MEMBER_COVERAGE_STATUSES, DETERMINISTIC_MEMBER_COVERAGE_STATUSES,
)
from .source_cluster_store import ErpSourceJournal, SourceClusterRecord, get_clusters, source_history

logger = logging.getLogger(__name__)

class SqlAlchemySourceSession:
    def __init__(self, db, timeout_seconds):
        self.db, self.timeout_seconds = db, timeout_seconds
        from .business_agent_decision_v2_service import business_agent_decision_mode
        # 批次在 ERPNext 读单批次单据上，负责方也都直写 ERPNext：这一窗的批次改动先记着，到 commit 当场比对再写，
        # 不再等老库提交（老库这边已没有要和批次一起落的写入）。
        self.checkpoint_retry_delays = ()
        self.journal = ErpSourceJournal(None, deferred=True, legacy_adoptions=(LEGACY_STAGE_ADOPTION_V1,),
            runtime_version=SEMANTIC_RUNTIME_VERSION, owner_promotion_enabled=business_agent_decision_mode()=="enforced",
            promoter_runtime_fingerprint=installed_agent_host().fingerprints.runtime)
    async def claim(self, manifest, identity):
        return await self.journal.register_and_claim_source_cluster(manifest=manifest, **vars(identity))
    async def commit(self):
        """把批次的改动比对再写进 ERPNext；写不成原样往上抛（下一轮按批次状态接着办）。"""
        try:
            await self.journal.push()
        finally:
            self.journal.forget()
            self.journal.updated_cluster_ids.clear()
            self.journal.updated_member_ids.clear()
    async def rollback(self):
        # 老库这边只剩读（负责方阈值、名称快照版本、老单据比对）：结束读事务，免得握着读快照进模型推理。
        await self.db.rollback()
        self.journal.forget()
    release_reads = rollback
    async def refresh_published_snapshots(self):
        from backend.kernel.runtime.public import refresh_published_snapshots
        await refresh_published_snapshots(self.db)
    @staticmethod
    def is_contention(exc):
        return False
    @staticmethod
    def cancellation_fingerprint(claim):
        return hashlib.sha256(f"worker_cancelled:{claim.execution_key}".encode()).hexdigest()
    @staticmethod
    def cleanup_failed(exc):
        logger.error("Source cancellation cleanup failed: %s", exc)

async def _journal_call(db, name, **kwargs):
    from .business_agent_decision_v2_service import business_agent_decision_mode
    fingerprints = installed_agent_host().fingerprints
    for key in ("runtime_fingerprint", "inference_fingerprint", "visual_fingerprint", "deterministic_fingerprint"):
        if key in kwargs and kwargs[key] is None:
            kwargs[key] = getattr(fingerprints, key.removesuffix("_fingerprint"))
    if "code_version" in kwargs and kwargs["code_version"] is None:
        kwargs["code_version"] = semantic_runtime_code_version()
    # 单独调一步（不在读单处理一窗里）：批次改动当场比对再写进 ERPNext，不碰小库会话。
    journal = ErpSourceJournal(None, legacy_adoptions=(LEGACY_STAGE_ADOPTION_V1,), runtime_version=SEMANTIC_RUNTIME_VERSION,
        owner_promotion_enabled=business_agent_decision_mode()=="enforced", promoter_runtime_fingerprint=fingerprints.runtime)
    result = await getattr(journal, name)(**kwargs)
    await journal.flush()
    return result


REPO_ROOT = repository_root()
# Member coverage that another lifecycle path still owns.  A Review closure
# must never reduce a cluster while one of these is present.

# One immutable pre-component-fingerprint Growth artifact was produced by the
# current semantic contract with complete source/part coverage, but schema 47
# necessarily labelled its three component fingerprints as ``legacy``.  This
# exact provenance tuple is the only legacy artifact that may be adopted.  It
# is deliberately content-addressed on both persisted JSON blobs so a changed
# source, result, release, count, or manifest fails closed to full inference.
LEGACY_STAGE_ADOPTION_V1 = {
    "agent_name": "growth-image-agent",
    "code_version": "a7a6906c59e847048c212cbe2aa55da62a6dfe08",
    "runtime_fingerprint": (
        "bc7b328ad538a4b8f13e45f6f60a52ee8cc77326c102953ca599da005507fd17"
    ),
    "manifest_hash": (
        "b2cbe7a093aa48f2a67b5e9c6e27f1d762cb9d84f3af53844fdd5f0d6586cf22"
    ),
    "manifest_json_sha256": (
        "e06b659338a0ef39cc3b527fd5378e73d0e4034a48faf9273b39a186abe1b35b"
    ),
    "result_json_sha256": (
        "ee4bb7940201640abaf55fcfaca64dcc33aea9c21243696f535bb9c9b7b27745"
    ),
    "source_count": 6,
    "part_count": 6,
}


def _full_commit(value: str) -> bool:
    return len(value) == 40 and all(
        character in "0123456789abcdef" for character in value.casefold()
    )


def semantic_runtime_code_version() -> str:
    """Return the immutable release identity used by deterministic retries."""

    explicit = str(os.environ.get("BIZHUB_DEPLOYED_COMMIT") or "").strip()
    if _full_commit(explicit):
        return explicit.casefold()
    candidates = (
        REPO_ROOT / ".git-archive-full-commit",
        *((settings.deploy_path("current-commit"),) if settings.deploy_root else ()),
    )
    for path in candidates:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if _full_commit(value):
            return value.casefold()
    # Local and synthetic runs do not have a release marker.  The registry
    # fingerprint is deterministic and tests can pass an explicit code version.
    return f"local-{installed_agent_host().fingerprints.runtime[:40]}"


def source_cluster_execution_key(
    *,
    manifest_hash: str,
    inference_fingerprint: str | None = None,
    visual_fingerprint: str | None = None,
    deterministic_fingerprint: str | None = None,
    runtime_fingerprint: str | None = None,
    code_version: str | None = None,
    recovery_execution_id: str | None = None,
    knowledge_digest: str | None = None,
) -> str:
    fingerprints = installed_agent_host().fingerprints
    return _journal_execution_key(manifest_hash=manifest_hash, inference_fingerprint=(inference_fingerprint or fingerprints.inference), visual_fingerprint=(visual_fingerprint or fingerprints.visual), deterministic_fingerprint=(deterministic_fingerprint or fingerprints.deterministic), runtime_fingerprint=runtime_fingerprint, code_version=code_version, recovery_execution_id=recovery_execution_id, knowledge_digest=knowledge_digest)


async def supersede_stale_unfinished_source_clusters(
    db: AsyncSession,
    *,
    agent_name: str,
    runtime_fingerprint: str | None = None,
    inference_fingerprint: str | None = None,
    additional_inference_fingerprints: Iterable[str] = (),
    visual_fingerprint: str | None = None,
    deterministic_fingerprint: str | None = None,
    code_version: str | None = None,
    now: datetime | None = None,
) -> int:
    """各识别代理每轮开头的过期补跑（群消息代理和高义邮件共用这一处）。

    只改 ERPNext 读单批次（当场比对再写），小库什么都不写，所以不开小库写锁、不提交小库。"""

    return await _journal_call(db, "supersede_stale_unfinished_source_clusters", agent_name=agent_name, runtime_fingerprint=runtime_fingerprint, inference_fingerprint=inference_fingerprint, additional_inference_fingerprints=additional_inference_fingerprints, visual_fingerprint=visual_fingerprint, deterministic_fingerprint=deterministic_fingerprint, code_version=code_version, now=now)


async def claim_next_source_cluster_promotion(
    db: AsyncSession,
    *,
    agent_name: str,
    business_date: str | None = None,
    runtime_fingerprint: str | None = None,
    code_version: str | None = None,
    lease_seconds: int = DEFAULT_CLUSTER_LEASE_SECONDS,
    now: datetime | None = None,
) -> SourceClusterClaim | None:
    return await _journal_call(db, "claim_next_source_cluster_promotion", agent_name=agent_name, business_date=business_date, runtime_fingerprint=runtime_fingerprint, code_version=code_version, lease_seconds=lease_seconds, now=now)


async def quarantined_source_refs_due_for_code(
    db: AsyncSession,
    *,
    source_refs: Iterable[str],
    code_version: str | None = None,
    inference_fingerprint: str | None = None,
    visual_fingerprint: str | None = None,
    deterministic_fingerprint: str | None = None,
) -> tuple[str, ...]:
    """Return quarantined sources whose relevant semantic component changed.

    Deterministic failures stay outside the hot queue for the same immutable
    release.  A new release is the only automatic reactivation trigger; an
    explicit source edit/reprocess already puts the source back in its normal
    pending state and therefore does not need this helper.
    """
    _fingerprints = installed_agent_host().fingerprints
    if inference_fingerprint is None:
        inference_fingerprint = _fingerprints.inference
    if visual_fingerprint is None:
        visual_fingerprint = _fingerprints.visual
    if deterministic_fingerprint is None:
        deterministic_fingerprint = _fingerprints.deterministic

    refs = tuple(dict.fromkeys(str(item) for item in source_refs if str(item)))
    if not refs:
        return ()
    latest_by_ref: dict[str, tuple[str, str, str, str, str]] = {}
    for member, cluster in await source_history(source_refs=refs):
        latest_by_ref.setdefault(
            str(member.source_ref),
            (
                str(member.coverage_status),
                str(cluster.failure_category or ""),
                str(cluster.inference_fingerprint or ""),
                str(cluster.visual_fingerprint or ""),
                str(cluster.deterministic_fingerprint or ""),
            ),
        )
    def component_changed(values: tuple[str, str, str, str, str]) -> bool:
        _status, category, prior_inference, prior_visual, prior_deterministic = values
        if "visual" in category:
            return prior_visual != str(visual_fingerprint)
        if any(token in category for token in ("compile", "owner", "schema", "context")):
            return prior_deterministic != str(deterministic_fingerprint)
        if any(token in category for token in ("inference", "model", "transport")):
            return prior_inference != str(inference_fingerprint)
        # Generic queue/coverage failures can be raised after inference,
        # visual verification, or deterministic coordination.  They do not
        # identify one component owner, so keep the source quarantined only
        # while every semantic component is unchanged.
        return any(
            (
                prior_inference != str(inference_fingerprint),
                prior_visual != str(visual_fingerprint),
                prior_deterministic != str(deterministic_fingerprint),
            )
        )

    return tuple(
        source_ref
        for source_ref in refs
        if latest_by_ref.get(source_ref, ("", "", "", "", ""))[0]
        in {"quarantined", "promotion_quarantined"}
        and component_changed(latest_by_ref[source_ref])
    )


async def provider_outage_source_refs_due(
    db: AsyncSession,
    *,
    source_refs: Iterable[str],
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Return outage-quarantined sources whose retry cooldown has elapsed.

    A provider/network outage is not a code defect: once one execution spends
    its in-cluster model attempts, the source is retried at 30 minutes, then
    doubling up to 6 hours, instead of waiting for the next release.  The
    run of consecutive outage executions drives the backoff.
    """

    refs = tuple(dict.fromkeys(str(item) for item in source_refs if str(item)))
    if not refs:
        return ()
    rows = await source_history(source_refs=refs, blobs=("result_json",))
    current_time = now or utc_now()
    runs: dict[str, tuple[int, datetime]] = {}
    closed: set[str] = set()
    for member, cluster in rows:
        ref, status = str(member.source_ref), member.coverage_status
        if ref in closed:
            continue
        if str(status) not in {
            "quarantined",
            "promotion_quarantined",
        }:
            closed.add(ref)
            continue
        failure = _source_failure_from_result(row=cluster, source_ref=ref)
        if failure.get("category") != PROVIDER_RETRY_EXHAUSTED_CATEGORY:
            closed.add(ref)
            continue
        # 冷却从这一次读单结束时起算（12-07 从建单起算，隔离当场就到期、立刻重来）。
        count, newest = runs.get(ref, (0, cluster.completed_at or cluster.created_at))
        runs[ref] = (count + 1, newest)
    due: list[str] = []
    for ref in refs:
        count, newest = runs.get(ref, (0, None))
        if not count or newest is None:
            continue
        cooldown = min(
            PROVIDER_OUTAGE_RETRY_BASE_SECONDS * (2 ** (count - 1)),
            PROVIDER_OUTAGE_RETRY_MAX_SECONDS,
        )
        if current_time - newest >= timedelta(seconds=cooldown):
            due.append(ref)
    return tuple(due)


WINDOW_PREVIEW_MISSING_REASON = "semantic_sdk_host_preview_missing"


async def single_source_retry_refs(
    db: AsyncSession,
    *,
    source_refs: Iterable[str],
) -> tuple[str, ...]:
    """Return sources isolated only because their multi-source window ended
    without a judgment: no host Owner preview, or the read ran out of time.

    Such a source was never judged; the window simply ran out (quarantined as
    ``semantic_sdk_host_preview_missing``) or every attempt used up its time
    (``execution_budget``).  It gets exactly one retry as its own single-source
    cluster: once the latest cluster for the source has a single member, a
    repeated failure stays quarantined (a technical failure for the duty desk).
    """

    refs = tuple(dict.fromkeys(str(item) for item in source_refs if str(item)))
    if not refs:
        return ()
    latest: dict[str, tuple[str, int, int, str]] = {}
    for member, cluster in await source_history(source_refs=refs):
        latest.setdefault(
            str(member.source_ref),
            (str(member.coverage_status), int(cluster.id), int(cluster.expected_source_count or 0),
             str(cluster.failure_category or "")),
        )
    clusters = await get_clusters(
        {cluster_id for status, cluster_id, expected, _category in latest.values()
         if status in {"quarantined", "promotion_quarantined"} and expected > 1},
        blobs=("result_json",),
    )
    output: list[str] = []
    for source_ref in refs:
        status, cluster_id, expected, _category = latest.get(
            source_ref, ("", 0, 0, "")
        )
        if status not in {"quarantined", "promotion_quarantined"} or expected <= 1:
            continue
        cluster = clusters.get(cluster_id)
        if cluster is None:
            continue
        failure = _source_failure_from_result(row=cluster, source_ref=source_ref)
        if (str(failure.get("reason") or "") == WINDOW_PREVIEW_MISSING_REASON
                or failure.get("category") == EXECUTION_BUDGET_CATEGORY):
            output.append(source_ref)
    return tuple(output)


def _source_failure_from_result(
    *,
    row: Any,
    source_ref: str,
) -> dict[str, Any]:
    try:
        result = json.loads(row.result_json or "{}")
    except (TypeError, json.JSONDecodeError):
        result = {}
    if not isinstance(result, dict):
        return {}
    failures = result.get("technical_failures")
    failures = list(failures) if isinstance(failures, list) else []
    failures.append(result.get("technical_failure"))
    matching = [failure for failure in failures if isinstance(failure, dict)
                and source_ref in {str(item) for item in failure.get("source_refs") or []}]
    # A deterministic blocker on this source must not be hidden by an outage.
    return next((failure for failure in matching
                 if failure.get("category") != PROVIDER_RETRY_EXHAUSTED_CATEGORY),
                matching[0] if matching else {})


async def latest_source_technical_failures(
    db: AsyncSession,
    *,
    source_refs: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Project the latest bounded technical failure for each source.

    This is a consumer-facing diagnostic projection only.  It intentionally
    omits manifests, model output and protected media while retaining the
    immutable code/fingerprint and source/part coverage needed to prove that a
    source was isolated instead of silently skipped.
    """

    refs = tuple(dict.fromkeys(str(item) for item in source_refs if str(item)))
    if not refs:
        return {}
    rows = await source_history(source_refs=refs, blobs=("result_json",))
    latest: dict[str, tuple[Any, SourceClusterRecord]] = {}
    for member, cluster in rows:
        latest.setdefault(str(member.source_ref), (member, cluster))

    output: dict[str, dict[str, Any]] = {}
    for source_ref, (member, cluster) in latest.items():
        member_status = str(member.coverage_status or "")
        if member_status not in SOURCE_TECHNICAL_FAILURE_STATUSES:
            continue
        failure = _source_failure_from_result(row=cluster, source_ref=source_ref)
        if str(failure.get('category') or cluster.failure_category or '') == 'external_inventory_shortage' and bool(failure.get('retryable', cluster.retryable)):
            continue  # 等货窗口内留在原队列；到点转不可重试才交值班台。
        output[source_ref] = {
            "schema_version": "business_agent_technical_failure_projection.v1",
            "source_ref": source_ref,
            "agent_name": str(cluster.agent_name or ""),
            "cluster_row_id": int(cluster.id),
            "cluster_id": str(cluster.cluster_id or ""),
            "cluster_status": str(cluster.status or ""),
            "source_status": member_status,
            "category": str(failure.get("category") or cluster.failure_category or "runtime_failure"),
            "reason": str(failure.get("reason") or cluster.last_error or "Agent 技术故障")[:800],
            "failure_fingerprint": str(
                failure.get("failure_fingerprint")
                or member.error_fingerprint
                or cluster.error_fingerprint
                or ""
            ),
            "retryable": bool(failure.get("retryable", cluster.retryable)),
            "code_version": str(cluster.code_version or ""),
            "runtime_fingerprint": str(cluster.runtime_fingerprint or ""),
            "coverage": {
                "expected_sources": int(cluster.expected_source_count or 0),
                "processed_sources": int(cluster.processed_source_count or 0),
                "expected_parts": int(cluster.expected_part_count or 0),
                "processed_parts": int(cluster.processed_part_count or 0),
            },
            "completed_at": cluster.completed_at,
        }
    return output


async def _claimed_row(
    db: AsyncSession,
    *,
    claim: SourceClusterClaim,
    expected_status: str = "running",
) -> Any:
    return await _journal_call(db, "_claimed_row", claim=claim, expected_status=expected_status)


async def apply_source_review_closure_coverage(
    db: AsyncSession,
    *,
    coverage_by_source: Mapping[str, str],
    now: datetime | None = None,
) -> dict[str, list[int]]:
    return await _journal_call(db, "apply_source_review_closure_coverage", coverage_by_source=coverage_by_source, now=now)


async def load_source_cluster_promotion_payload(
    db: AsyncSession,
    *,
    claim: SourceClusterClaim,
) -> dict[str, Any]:
    return await _journal_call(db, "load_source_cluster_promotion_payload", claim=claim)


async def unresolved_prior_promotion_failures(
    db: AsyncSession,
    *,
    executions: Iterable[dict[str, Any]],
    replaced_decision_ids: Iterable[str] = (),
) -> tuple[dict[str, Any], ...]:
    return await _journal_call(db, "unresolved_prior_promotion_failures", executions=executions, replaced_decision_ids=replaced_decision_ids)


async def complete_source_cluster_promotion(
    db: AsyncSession,
    *,
    claim: SourceClusterClaim,
    execution_replacements: dict[str, dict[str, Any]],
    promotion_failures: Iterable[dict[str, Any]] = (),
    now: datetime | None = None,
) -> str:
    return await _journal_call(db, "complete_source_cluster_promotion", claim=claim, execution_replacements=execution_replacements, promotion_failures=promotion_failures, now=now)


async def wake_inventory_waits(db, *, inventory_keys, now=None):
    """沿用来源队列，入库只唤醒等待同货品、同批号的单。"""
    return await _journal_call(db, 'wake_inventory_waits', inventory_keys=inventory_keys, now=now)
