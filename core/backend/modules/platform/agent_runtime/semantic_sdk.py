"""Resolve durable reader identities and validate explicit execution budgets."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_registry import inference_fingerprint, stable_json
from .business_agent_semantic_inference import SemanticInferenceError
from .source_cluster_store import source_history


async def source_executor_history(
    db: AsyncSession, *, agent_name: str, source_refs: tuple[str, ...],
    sdk_fingerprint: str,
) -> dict[str, tuple[str, str]]:
    history: dict[str, tuple[str, str]] = {}
    if not source_refs:
        return history
    pairs = await source_history(source_refs=source_refs, agent_name=agent_name, blobs=("result_json",))
    pairs.sort(key=lambda pair: pair[1].id, reverse=True)  # 原来按批次号新的在前
    rows = [(member.source_ref, cluster.inference_fingerprint, cluster.result_json, cluster.visual_fingerprint,
             cluster.deterministic_fingerprint, cluster.runtime_fingerprint) for member, cluster in pairs]
    for ref, fingerprint, result_json, visual, deterministic, runtime in rows:
        if ref in history:
            continue
        checkpoint = json.loads(result_json or "{}")
        kind = str((checkpoint.get("semantic_executor") or {}).get("kind") or "")
        continuation = (checkpoint.get("semantic_executor") or {}).get("sdk_continuation_fingerprint")
        # Pre-SDK registrations used the base component digest as their runtime
        # identity. SDK registrations override inference only. Reconstruct that
        # historical identity instead of treating every unknown hash as legacy.
        base_identity = hashlib.sha256(stable_json({
            "inference_fingerprint": fingerprint, "visual_fingerprint": visual,
            "deterministic_fingerprint": deterministic,
        }).encode()).hexdigest()
        if kind in {"agents_sdk", "legacy"}:
            family = kind
        elif not kind and fingerprint == sdk_fingerprint:
            family = "agents_sdk"
        elif not kind and (fingerprint == "legacy" or runtime == base_identity):
            family = "legacy"
        else:
            family = "unknown"
        if family == "legacy" and continuation:
            history[ref] = ("legacy_sdk", str(continuation))
        else:
            history[ref] = (family, fingerprint)
    return history


@dataclass(frozen=True)
class SourceExecutorPlan:
    use_sdk: bool
    inference_fingerprint: str
    registered_kind: str
    sdk_continuation_fingerprint: str | None = None


async def resolve_source_executor(
    db: AsyncSession, *, agent_name: str, source_refs: tuple[str, ...],
    sdk_fingerprint: str, enabled_for_new_sources: bool,
) -> SourceExecutorPlan:
    """Preserve registered cache identity while recording a bounded SDK continuation."""
    history = await source_executor_history(
        db, agent_name=agent_name, source_refs=source_refs, sdk_fingerprint=sdk_fingerprint,
    )
    families = {kind for kind, _ in history.values()}
    if "unknown" in families:
        raise SemanticInferenceError("source_executor_identity_unknown", category="runtime_configuration",
                                     retryable=False, source_refs=source_refs)
    if families and families <= {"legacy", "legacy_sdk"}:
        if any(kind == "legacy_sdk" and fingerprint != sdk_fingerprint
               for kind, fingerprint in history.values()):
            raise SemanticInferenceError("pinned_sdk_executor_version_unavailable",
                                         category="runtime_configuration", retryable=False,
                                         source_refs=source_refs)
        use_sdk = enabled_for_new_sources or "legacy_sdk" in families
        return SourceExecutorPlan(use_sdk, inference_fingerprint(), "legacy",
                                  sdk_fingerprint if use_sdk else None)
    if len(families) > 1:
        raise SemanticInferenceError("source_executor_family_conflict", category="runtime_configuration",
                                     retryable=False, source_refs=source_refs)
    if families == {"agents_sdk"}:
        # Keep the executor family, not a retired implementation. The current
        # fingerprint creates a distinct execution and preserves the old audit.
        return SourceExecutorPlan(True, sdk_fingerprint, "agents_sdk")
    return SourceExecutorPlan(enabled_for_new_sources,
                              sdk_fingerprint if enabled_for_new_sources else inference_fingerprint(),
                              "agents_sdk" if enabled_for_new_sources else "legacy")


async def quarantined_sources_due_for_registered_executor(
    db: AsyncSession, *, agent_name: str, source_refs: tuple[str, ...],
    sdk_fingerprint: str, single_source_retry: bool = False,
    include_provider_outage: bool = False,
) -> set[str]:
    from .business_agent_source_cluster_service import (
        provider_outage_source_refs_due,
        quarantined_source_refs_due_for_code,
        single_source_retry_refs,
    )

    history = await source_executor_history(
        db, agent_name=agent_name, source_refs=source_refs, sdk_fingerprint=sdk_fingerprint,
    )
    grouped: dict[str, list[str]] = {}
    for ref in source_refs:
        family, fingerprint = history.get(ref, ("legacy", inference_fingerprint()))
        if family == "unknown" or (family == "legacy_sdk" and fingerprint != sdk_fingerprint):
            continue
        effective = sdk_fingerprint if family == "agents_sdk" else inference_fingerprint()
        grouped.setdefault(effective, []).append(ref)
    due: set[str] = set()
    for fingerprint, refs in grouped.items():
        due.update(await quarantined_source_refs_due_for_code(
            db, source_refs=refs, inference_fingerprint=fingerprint,
        ))
    if single_source_retry:
        # Group runtimes isolate these as single-source clusters (one retry).
        due.update(await single_source_retry_refs(
            db, source_refs=source_refs,
        ))
    if include_provider_outage:
        due.update(await provider_outage_source_refs_due(db, source_refs=source_refs))
    return due



@dataclass(frozen=True)
class SemanticSdkSettings:
    enabled: bool = False
    max_turns: int | None = None
    deadline_seconds: float | None = None
    model: Any = None


def validate_semantic_sdk_settings(settings: SemanticSdkSettings) -> None:
    if not settings.enabled and settings.max_turns is None and settings.deadline_seconds is None:
        return
    if (isinstance(settings.max_turns, bool) or not isinstance(settings.max_turns, int)
        or settings.max_turns < 1 or isinstance(settings.deadline_seconds, bool)
        or not isinstance(settings.deadline_seconds, (int, float))
        or not math.isfinite(settings.deadline_seconds) or settings.deadline_seconds <= 0):
        raise SemanticInferenceError("semantic_sdk_budget_not_configured",
                                     category="runtime_configuration", retryable=False)
