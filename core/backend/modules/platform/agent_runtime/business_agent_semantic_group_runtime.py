"""Semantic-first live runtime for Growth, Processing and Trade groups."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from .kimi_agent_client import KIMI_CODE_MODELS
from .public import semantic_sdk_runtime
from .original_source_read import (
    SourceMessage,
    list_source_messages,
    load_source_message,
    save_parse_state,
)
from .agent_bundle_path_service import (
    validate_agent_bundle_name,
)
from .business_agent_visual_views import (
    create_role_verification_views,
)
from .business_agent_semantic_compiler import (
    SemanticCandidateFailure,
    compile_semantic_candidate_payload,
)
from .business_agent_semantic_correction_service import (
    SemanticCorrectionCompileResult,
    compile_semantic_source_corrections,
)
from .business_agent_deterministic_context import (
    close_deterministic_business_context,
    with_model_master_data_candidates,
    close_visual_deterministic_business_context,
    merge_deterministic_context_results,
)
from .business_agent_semantic_contract import SEMANTIC_RUNTIME_VERSION
from .business_agent_semantic_contract import SEMANTIC_CANDIDATE_VERSION
from .business_agent_semantic_coordinator import (
    SemanticExecutionFailure,
    execute_semantic_business_agent_batch,
)
from .business_agent_semantic_inference import (
    SemanticClusterInferenceResult,
    SemanticInferenceError,
    SemanticModelConfig,
    read_semantic_knowledge,
)
from .contributions import with_clarifications
from .simple_reader import (SIMPLE_READER_VERSION, owner_preview_feedback, run_simple_reader, simple_reader_fingerprint,
                            unperformed_visual_result)
from .business_agent_semantic_visual import (
    exclude_visual_failed_candidates,
)
from .business_agent_typed_command_compiler import CompiledBatchV1
from .business_agent_owner_execution import (
    _execution_partition_payload,
    _reconcile_execution_sources,
    promote_source_cluster_owner_effects,
    refresh_promotion_presentations_after_commit,
)
from .business_agent_registry import (
    get_runtime_record_spec,
    list_runtime_record_specs,
    review_partition_scope,
)
from .business_agent_source_manifest import (
    BUSINESS_BURST_WINDOW_TEXT_CHARS,
    DEFAULT_WINDOW_SOURCES,
    SEMANTIC_OVERVIEW_CACHE_DIR,
    SourceManifestError,
    SourceManifestV1,
    PriorContextV1,
    build_prior_context,
    build_source_manifest,
    plan_source_windows,
    _bounded_part_groups,
    _build_source_windows,
    source_catalog_from_manifest,
    stable_json,
)
from .business_agent_terminal_state_service import QUEUED_WECHAT_SOURCE_STATUSES
from .business_agent_source_cluster_service import (
    SourceClusterClaim,
    TERMINAL_CLUSTER_STATUSES,
    claim_next_source_cluster_promotion,
    provider_outage_source_refs_due,
    single_source_retry_refs,
)
from .business_agent_stage_reuse import (
    reused_inference_result,
    visual_candidate_fingerprints,
)
from .business_agent_visual_verifier import (
    BusinessAgentVisualVerificationError,
)
from .group_agent_runtime_service import (
    GroupAgentRuntimeSpec,
    is_trivial_acknowledgement_message,
)
from .compiler_policy import semantic_preparation, compiler_policy
from backend.modules.platform.evidence.public import resolve_live_media_path_async
from .parse_failure_record import ParseAttempt, record_parse_failures
from .business_agent_wechat_review_experience import load_wechat_source_terminal_evidence


# Repository anchor: this module moved from ``backend/services`` into
# ``backend/modules/platform/agent_runtime``; ``parents[2]`` from here is
# ``backend/modules``, which in an immutable release is read-only, and the
# semantic runtime then failed every cluster with
# ``[Errno 30] Read-only file system: .../backend/modules/scratch`` (2026-09-19
# clusters 904+).  Use the kernel anchor like the sibling modules do.
from backend.kernel.runtime.public import repository_root  # noqa: E402

REPO_ROOT = repository_root()
ARTIFACT_ROOT = (settings.deploy_path("runtime", "business-agent-semantic-v1") if settings.generic_runtime
                 else REPO_ROOT / "scratch" / "business-agent-semantic-v1")
MAX_DERIVED_VIEWS_PER_IMAGE = 2
# A bounded 36-hour pool covers explicit "yesterday was wrong" corrections.
# Time only limits what the relation model may inspect; it never establishes
# a relation or authorizes a correction by proximity.
PRIOR_CONTEXT_LOOKBACK_HOURS = 36
PRIOR_CONTEXT_MAX_SOURCES = 48
PRIOR_CONTEXT_MAX_IMAGES = 5
logger = logging.getLogger(__name__)



class SemanticGroupRuntimeError(RuntimeError):
    """Cluster-level technical failure; it never becomes a business Review."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        source_refs: tuple[str, ...] = (),
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.source_refs = source_refs
        self.retryable = retryable


@dataclass(frozen=True)
class SemanticGroupAgentAdapter:
    agent_name: str
    role: str
    runtime_spec: GroupAgentRuntimeSpec
    business_date_resolver: Callable[[SourceMessage], str | None]
    cluster_gap_seconds: int
    max_semantic_window_images: int = 5


@dataclass(frozen=True)
class SemanticSourceMessage:
    id: int
    source_message_id: str | None
    group_name: str
    sender: str
    msg_type: str
    content: str | None
    image_paths_json: str | None
    parsed_data_json: str | None
    wechat_timestamp: datetime | None


def snapshot_semantic_source_message(
    message: SourceMessage,
) -> SemanticSourceMessage:
    return SemanticSourceMessage(
        id=int(message.id),
        source_message_id=message.source_message_id,
        group_name=str(message.group_name),
        sender=str(message.sender),
        msg_type=str(message.msg_type or ""),
        content=message.content,
        image_paths_json=message.image_paths_json,
        parsed_data_json=message.parsed_data_json,
        wechat_timestamp=message.wechat_timestamp,
    )


def _cluster_recovery_execution_id(
    messages: list[SemanticSourceMessage],
) -> str | None:
    recovery_ids: list[str] = []
    for message in messages:
        try:
            payload = json.loads(message.parsed_data_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        audit = (
            payload.get("reprocess_audit")
            if isinstance(payload, dict)
            else None
        )
        raw_value = (
            audit.get("recovery_execution_id")
            if isinstance(audit, dict)
            else None
        )
        value = str(raw_value or "").strip().casefold()
        if value:
            recovery_ids.append(value)
    if not recovery_ids:
        return None
    unique_ids = set(recovery_ids)
    if any(re.fullmatch(r"[0-9a-f]{32}", value) is None for value in recovery_ids):
        raise SemanticGroupRuntimeError(
            "semantic_source_cluster_recovery_identity_invalid",
            category="source_cluster_state",
            source_refs=tuple(f"wechat:{item.id}" for item in messages),
            retryable=False,
        )
    # A newly assembled source has its own manifest/execution identity. Old
    # per-source recovery audits need not all describe the same earlier batch.
    return recovery_ids[0] if len(recovery_ids) == len(messages) and len(unique_ids) == 1 else None


def _reprocess_audit(message: SemanticSourceMessage) -> dict[str, Any]:
    """重排时写在排队记录里的审计（哪一批、提示、点名的来源）；不是重排的为空。"""
    payload = _json_value(message.parsed_data_json)
    audit = payload.get("reprocess_audit") if isinstance(payload, dict) else None
    return audit if isinstance(audit, dict) else {}


def _cluster_owner_hints(messages: list[SemanticSourceMessage]) -> list[str]:
    """带提示重做时排队记录里的那段提示（``reprocess_audit.owner_hint``）。"""
    return [str(audit["owner_hint"]) for message in messages
            if str((audit := _reprocess_audit(message)).get("owner_hint") or "").strip()]


PRIOR_OWNER_WORDS_LIMIT = 10


async def _prior_owner_words(db: AsyncSession, messages: list[SemanticSourceMessage]) -> list[str]:
    """所有者在这批来源以前各张待审上说过的原话。

    重读（带提示、按来源照原消息、发新版重做都一样）都把它们当这批来源的澄清交给员工：
    答过的事不因重读开了新待审或没开待审就丢掉（20591：8429 上“重报，不算新的”）。
    """
    from backend.architecture.profile_registry import get_runtime_registry
    from .review_todo_store import list_wechat_reviews

    ids = [int(message.id) for message in messages]
    if not ids:
        return []
    reviews = [(review.id, review.wechat_message_id, review.suggested_type)
               for review in await list_wechat_reviews(source_ids=ids)]
    if not reviews:
        return []
    read = get_runtime_registry().resolve_capability(
        "attention.ai_patrol.platform.message_operations", "read_owner_words",
    )
    texts = []
    for review_id, message_id, record_type in reviews:
        for word in await read(db, f"wechat-review:{int(review_id)}"):
            texts.append(f"所有者 {str(word.get('at') or '')[:10]} 在来源 wechat:{int(message_id)} 的待审 "
                         f"{int(review_id)}（{record_type or '未定类型'}）上说：{str(word.get('text') or '').strip()}")
    return texts[-PRIOR_OWNER_WORDS_LIMIT:]


async def group_reader_knowledge(db, manifest, rows):
    return with_clarifications(
        read_semantic_knowledge(manifest=manifest),
        [*await _prior_owner_words(db, rows), *_cluster_owner_hints(rows)],
    )


def _is_trivial_acknowledgement_source(
    message: SemanticSourceMessage,
) -> bool:
    """Recognize only a complete, text-only acknowledgement source."""

    return is_trivial_acknowledgement_message(
        content=message.content, image_paths_json=message.image_paths_json
    )


def deterministic_acknowledgement_inference(
    *,
    messages: list[SemanticSourceMessage],
    manifest: SourceManifestV1,
    adapter: SemanticGroupAgentAdapter,
) -> SemanticClusterInferenceResult | None:
    """Close exact acknowledgement sources without spending a model call."""

    if not messages or not all(
        _is_trivial_acknowledgement_source(message) for message in messages
    ):
        return None
    source_refs = tuple(f"wechat:{message.id}" for message in messages)
    payload = {
        "schema_version": SEMANTIC_CANDIDATE_VERSION,
        "agent_name": adapter.agent_name,
        "business_date": manifest.business_date,
        "source_coverage": [
            {
                "source_ref": source_ref,
                "status": "not_business",
                "reason": "纯确认回复，没有新增业务事实",
            }
            for source_ref in source_refs
        ],
        "candidates": [],
        "technical_notes": ["deterministic_trivial_acknowledgement"],
    }
    if adapter.agent_name == "processing-chain-agent":
        payload["effect_coverage"] = []
    return SemanticClusterInferenceResult(
        semantic_candidates=payload,
        tool_bundle=None,
        model="deterministic-acknowledgement.v1",
        usage={"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0},
        call_usages=(),
        model_call_count=0,
        context_call_count=0,
        window_results=(),
        technical_failures=(),
        runtime_version=SEMANTIC_RUNTIME_VERSION,
        processed_part_refs=manifest.part_refs,
    )


def semantic_group_model_config(
    adapter: SemanticGroupAgentAdapter,
) -> SemanticModelConfig:
    """Resolve the three semantic group agents' model route.

    Primary and CLIProxy blind-read/fallback models come from the group-scoped
    ``business_agent_semantic_group_*`` settings, isolated from the shared
    ``business_agent_semantic_*`` fields that the mail module and the supervisor answer
    chain still consume. Legacy per-chain cliproxy models also stay unchanged. Kimi visual
    reads use the independent ``business_agent_wechat_visual_model`` setting.
    """

    if settings.generic_runtime and adapter.role == "generic":
        from . import agent_model_routing as routing
        route = routing.effective_route("generic_reader")
        target = routing.route_target(
            route["primary_model"],
            gateway_base_url=settings.supervisor_cliproxy_base_url,
            gateway_api_key=settings.supervisor_cliproxy_api_key,
        )
        visual_provider = "kimi" if target.channel_id == "kimi" else "cliproxy"
        return SemanticModelConfig(
            base_url=target.base_url, api_key=target.api_key,
            primary_model=target.model, visual_model=target.model if target.channel_id == "kimi" else settings.resolved_agent_visual_model,
            visual_provider=visual_provider, visual_base_url=target.base_url,
            visual_api_key=target.api_key, visual_region_tools_enabled=False,
            reasoning_effort=settings.business_agent_semantic_reasoning_effort, image_detail="high",
            timeout_seconds=settings.business_agent_semantic_request_timeout_seconds,
            execution_timeout_seconds=settings.business_agent_semantic_request_timeout_seconds,
            transport_max_attempts=1,
        )
    prefix = {
        "growth": "growth_image_agent",
        "processing": "processing_chain_agent",
        "trade": "trade_ledger_agent",
    }[adapter.role]
    backend = str(getattr(settings, f"{prefix}_backend") or "").strip()
    if backend != "cliproxyapi":
        raise SemanticGroupRuntimeError(
            f"semantic_runtime_requires_cliproxyapi:{adapter.role}:{backend}",
            category="runtime_configuration",
            retryable=False,
        )
    visual_provider = str(
        settings.business_agent_wechat_visual_provider or ""
    ).strip().casefold()
    if visual_provider not in {"cliproxy", "kimi"}:
        raise SemanticGroupRuntimeError(
            f"semantic_visual_provider_invalid:{adapter.role}:"
            f"{visual_provider}",
            category="runtime_configuration",
            retryable=False,
        )
    cliproxy_base_url = str(
        getattr(settings, f"{prefix}_cliproxy_base_url")
    ).strip()
    cliproxy_api_key = str(
        getattr(settings, f"{prefix}_cliproxy_api_key") or ""
    ).strip()
    if visual_provider == "kimi":
        visual_api_key = str(settings.kimi_code_api_key or "").strip()
        if not visual_api_key:
            raise SemanticGroupRuntimeError(
                f"semantic_visual_kimi_key_missing:{adapter.role}",
                category="runtime_configuration",
                retryable=False,
            )
        visual_model = str(
            settings.business_agent_wechat_visual_model or ""
        ).strip()
        if visual_model not in KIMI_CODE_MODELS:
            raise SemanticGroupRuntimeError(
                f"semantic_visual_kimi_model_invalid:{adapter.role}:"
                f"{visual_model}",
                category="runtime_configuration",
                retryable=False,
            )
        visual_base_url = str(
            settings.kimi_code_base_url or ""
        ).strip()
        fallback_enabled = bool(
            settings.business_agent_wechat_visual_fallback_enabled
        )
    else:
        visual_api_key = cliproxy_api_key
        visual_model = settings.resolved_agent_visual_model
        visual_base_url = cliproxy_base_url
        fallback_enabled = False
    return SemanticModelConfig(
        base_url=cliproxy_base_url,
        api_key=cliproxy_api_key,
        primary_model=settings.agent_model,
        visual_model=visual_model,
        visual_provider=visual_provider,
        visual_base_url=visual_base_url,
        visual_api_key=visual_api_key,
        visual_region_tools_enabled=(visual_provider == "cliproxy"),
        visual_fallback_provider=(
            "cliproxy" if fallback_enabled else None
        ),
        visual_fallback_base_url=(
            cliproxy_base_url if fallback_enabled else None
        ),
        visual_fallback_api_key=(
            cliproxy_api_key if fallback_enabled else None
        ),
        visual_fallback_model=(
            settings.resolved_agent_visual_model
            if fallback_enabled
            else None
        ),
        reasoning_effort=str(
            settings.business_agent_semantic_reasoning_effort
        ).strip(),
        image_detail=str(
            getattr(settings, f"{prefix}_image_detail") or "high"
        ).strip(),
        timeout_seconds=min(
            int(getattr(settings, f"{prefix}_timeout_seconds")),
            max(
                30,
                int(
                    settings.business_agent_semantic_request_timeout_seconds
                ),
            ),
        ),
        execution_timeout_seconds=float(getattr(settings, f"{prefix}_timeout_seconds")),
        transport_max_attempts=max(
            1,
            int(settings.business_agent_semantic_transport_max_attempts),
        ),
    )


async def _pending_messages(
    db: AsyncSession,
    *,
    adapter: SemanticGroupAgentAdapter,
    business_date: str,
    message_ids: list[int] | None = None,
) -> list[SourceMessage]:
    exact_ids = tuple(
        dict.fromkeys(
            int(value)
            for value in (message_ids or [])
            if int(value) > 0
        )
    )
    if message_ids is not None and not exact_ids:
        raise ValueError("message_ids must contain at least one positive id")
    # 读单状态、群名交给消息口；读出的类型、点名的消息号在这里筛（按消息时间、消息号排）。
    rows = [
        row
        for row in await list_source_messages(
            db,
            groups=adapter.runtime_spec.group_names,
            states=(adapter.runtime_spec.pending_parse_status,),
        )
        if row.parsed_type == adapter.runtime_spec.queue_parsed_type
        and (not exact_ids or int(row.id) in exact_ids)
    ]
    messages = [
        row
        for row in rows
        if adapter.business_date_resolver(row) == business_date
    ]
    if exact_ids and {int(row.id) for row in messages} != set(exact_ids):
        raise ValueError(
            "exact message_ids are not all pending in the requested "
            "business scope and date"
        )
    return messages


async def _reactivate_quarantined_messages_for_new_code(
    db: AsyncSession,
    *,
    adapter: SemanticGroupAgentAdapter,
    business_date: str,
    message_ids: list[int] | None = None,
    source_inference_fingerprint: str | None = None,
) -> frozenset[int]:
    """Reactivate due quarantined sources; return the single-source retries."""

    exact_ids = tuple(
        dict.fromkeys(
            int(value)
            for value in (message_ids or [])
            if int(value) > 0
        )
    )
    if message_ids is not None and not exact_ids:
        raise ValueError("message_ids must contain at least one positive id")
    rows = [
        row
        for row in await list_source_messages(
            db,
            groups=adapter.runtime_spec.group_names,
            states=("semantic_quarantined",),
        )
        if (not exact_ids or int(row.id) in exact_ids)
        and adapter.business_date_resolver(row) == business_date
    ]
    refs = tuple(f"wechat:{row.id}" for row in rows)
    due = await semantic_sdk_runtime().quarantined_sources_due_for_registered_executor(
        db, agent_name=adapter.agent_name, source_refs=refs,
        sdk_fingerprint=source_inference_fingerprint or "",
        single_source_retry=True,
        include_provider_outage=True,
    )
    retry_refs = set(
        await single_source_retry_refs(
            db,
            source_refs=[ref for ref in refs if ref in due],
        )
    )
    outage_refs = set(
        await provider_outage_source_refs_due(
            db, source_refs=[ref for ref in refs if ref in due]
        )
    )
    outage_rows = [row for row in rows if f"wechat:{row.id}" in outage_refs]
    if outage_rows:
        # The unchanged semantic identity would otherwise replay the terminal
        # outage cluster; a shared recovery identity forces one fresh read.
        from .business_agent_semantic_queue import _requeue_messages

        await _requeue_messages(
            db,
            messages=outage_rows,
            adapter=adapter,
            queue_reason="provider_outage_retry",
            audit={
                "actor": "system",
                "reason": "provider_outage_retry",
                "recovery_execution_id": uuid4().hex,
            },
        )
    for row in rows:
        ref = f"wechat:{row.id}"
        if ref in due and ref not in outage_refs:
            await save_parse_state(
                row,
                adapter.runtime_spec.pending_parse_status,
                parsed_type=adapter.runtime_spec.queue_parsed_type,
            )
    if due:
        await db.flush()
    return frozenset(
        int(row.id)
        for row in rows
        if f"wechat:{row.id}" in retry_refs
    )



def _seconds_between(
    first: datetime | None,
    second: datetime | None,
) -> float:
    if first is None or second is None:
        return float("inf")
    return abs((second - first).total_seconds())


def cluster_semantic_messages(
    messages: list[SemanticSourceMessage],
    *,
    adapter: SemanticGroupAgentAdapter,
    isolated_message_ids: set[int] | frozenset[int] = frozenset(),
) -> list[list[SemanticSourceMessage]]:
    """Cluster by business continuity; windowing owns request-size bounds.

    ``isolated_message_ids`` are single-source retries of sources whose
    multi-source window ended without a host preview; each one forms its own
    cluster so the retry cannot be absorbed back into a large window.
    """

    clusters: list[list[SemanticSourceMessage]] = []
    business_cluster: list[SemanticSourceMessage] = []
    requeued_batches: dict[tuple[int, bool], list[SemanticSourceMessage]] = {}
    for message in messages:
        if _is_trivial_acknowledgement_source(message):
            clusters.append([message])
            continue
        if int(message.id) in isolated_message_ids:
            clusters.append([message])
            business_cluster = []
            continue
        # 同一次重做排进来的来源是一批（带提示重做点名的同群来源可能隔得久），不按时间间隔拆开。
        audit = _reprocess_audit(message)
        batch = audit.get("source_cluster_row_id")
        scoped = bool(audit.get("owner_hint"))
        batch_key = (batch, scoped)
        if isinstance(batch, int) and batch_key in requeued_batches:
            requeued_batches[batch_key].append(message)
            continue
        if scoped:
            cluster = [message]
            clusters.append(cluster)
            if isinstance(batch, int):
                requeued_batches[batch_key] = cluster
            continue
        previous = business_cluster[-1] if business_cluster else None
        starts_new = bool(
            previous is None
            or previous.group_name != message.group_name
            or previous.sender != message.sender
            or _seconds_between(
                previous.wechat_timestamp,
                message.wechat_timestamp,
            )
            > adapter.cluster_gap_seconds
        )
        if starts_new:
            business_cluster = [message]
            clusters.append(business_cluster)
        else:
            business_cluster.append(message)
        if isinstance(batch, int):
            requeued_batches[batch_key] = business_cluster
    return clusters


def _json_value(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _raw_media_paths(message: SemanticSourceMessage) -> list[str]:
    output: list[str] = []
    parsed_data = _json_value(message.parsed_data_json)
    if isinstance(parsed_data, dict):
        local_path = str(parsed_data.get("local_path") or "").strip()
        if local_path:
            output.append(local_path)
    raw_paths = _json_value(message.image_paths_json)
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    if isinstance(raw_paths, list):
        output.extend(
            str(item).strip()
            for item in raw_paths
            if str(item or "").strip()
        )
    return list(dict.fromkeys(output))


_MEDIA_ALIAS_LONG_NUMBER_RE = re.compile(r"\d{12,}")


def _media_alias_identity(raw_path: str) -> str:
    """Group legacy/local path aliases for one WeChat media object.

    Historical rows often retain the recovered Linux path, the decrypt-cache
    path and one or more retired Windows paths for the same image.  Their file
    names share the long WeChat media identifier even when the prefixes and
    extensions differ.  Paths without such an identifier remain independent.
    """

    normalized = str(raw_path or "").replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1]
    identifiers = _MEDIA_ALIAS_LONG_NUMBER_RE.findall(basename)
    if identifiers:
        return f"wechat-media:{identifiers[-1]}"
    return f"path:{normalized}"


async def _resolved_media(
    message: SemanticSourceMessage,
    *,
    role: str,
    visual_view_dir: Path,
    include_derived_views: bool = True,
) -> list[dict[str, Any]]:
    raw_paths = _raw_media_paths(message)
    media_kind = "attachment" if message.msg_type == "file" else "image"
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    grouped_paths: list[list[str]] = []
    group_indexes: dict[str, int] = {}
    for raw_path in raw_paths:
        identity = _media_alias_identity(raw_path)
        group_index = group_indexes.get(identity)
        if group_index is None:
            group_indexes[identity] = len(grouped_paths)
            grouped_paths.append([raw_path])
        else:
            grouped_paths[group_index].append(raw_path)
    for raw_index, aliases in enumerate(grouped_paths):
        resolved = await resolve_live_media_path_async(aliases)
        if resolved is None:
            rows.append(
                {
                    "kind": media_kind,
                    "role": "source_attachment" if media_kind == "attachment" else "source_image",
                    "path": aliases[0],
                    "source_path": aliases[0],
                    "source_path_aliases": aliases,
                    "status_hint": "unresolved",
                }
            )
            continue
        identity = str(resolved.resolve())
        if identity in seen:
            continue
        seen.add(identity)
        rows.append(
            {
                "kind": media_kind,
                "role": "source_attachment" if media_kind == "attachment" else "source_image",
                "path": identity,
                "source_path": aliases[0],
                "source_path_aliases": aliases,
                "view_kind": "overview",
            }
        )
        if media_kind == "attachment":
            continue
        focus_views = []
        if include_derived_views:
            focus_views = await asyncio.to_thread(
                create_role_verification_views,
                role=role,
                source_path=resolved,
                output_dir=visual_view_dir,
                output_stem=f"message-{message.id}-{raw_index + 1}",
                max_crops=MAX_DERIVED_VIEWS_PER_IMAGE,
                allow_trade_sales_sheet_focus=True,
            )
        for focus in focus_views[:MAX_DERIVED_VIEWS_PER_IMAGE]:
            focus_path = Path(str(focus.get("path") or ""))
            if not focus_path.is_file():
                continue
            focus_identity = str(focus_path.resolve())
            if focus_identity in seen:
                continue
            seen.add(focus_identity)
            rows.append(
                {
                    "kind": "image",
                    "role": "derived_focus",
                    "path": focus_identity,
                    "source_path": aliases[0],
                    "source_path_aliases": aliases,
                    "view_kind": focus.get("view_kind")
                    or "derived_focus",
                    "position_hint": focus.get("position_hint"),
                    "crop_box_normalized": focus.get(
                        "crop_box_normalized"
                    ),
                }
            )
    if not rows and message.msg_type in {"image", "mixed", "file"}:
        rows.append(
            {
                "kind": media_kind,
                "role": "source_attachment" if media_kind == "attachment" else "source_image",
                "path": None,
                "status_hint": "message_declared_image_without_path",
            }
        )
    return rows


async def build_semantic_group_manifest(
    messages: list[SemanticSourceMessage],
    *,
    adapter: SemanticGroupAgentAdapter,
    business_date: str,
    visual_view_dir: Path,
    include_derived_views: bool = False,
    historical: bool = False,
) -> SourceManifestV1:
    events: list[dict[str, Any]] = []
    for message in messages:
        source_payload = _json_value(message.parsed_data_json)
        source_state = (
            "recalled"
            if isinstance(source_payload, dict)
            and isinstance(source_payload.get("_source_recall"), dict)
            else "active"
        )
        occurred_at = (
            message.wechat_timestamp.isoformat()
            if message.wechat_timestamp is not None
            else None
        )
        media = await _resolved_media(
            message, role=adapter.role, visual_view_dir=visual_view_dir,
            include_derived_views=include_derived_views,
        )
        text_blocks = [{"role": "wechat_message_text", "text": message.content or ""}]
        if message.msg_type == "file":
            from backend.modules.platform.evidence.public import read_source_file
            for part in media:
                path = Path(part["path"]) if part.get("path") else None
                if part.get("status_hint") or path is None or not path.is_file():
                    if historical:
                        part["status_hint"] = "source_attachment_unavailable"
                        continue
                    raise SourceManifestError("source_attachment_unavailable")
                try:
                    attachment_text, file_metadata = await asyncio.to_thread(read_source_file, path, filename=message.content or path.name)
                    part.update(file_metadata)
                    part["kind"] = file_metadata["media_kind"]
                except Exception as exc:
                    if historical:
                        part["status_hint"] = "source_attachment_unreadable"
                        continue
                    raise SourceManifestError(f"source_attachment_unreadable:{exc}") from exc
                text_blocks.append({"role": "attachment_preview:document", "text": attachment_text})
        events.append(
            {
                "source_ref": f"wechat:{message.id}",
                "source_kind": message.msg_type or "unknown",
                "sender": message.sender,
                "occurred_at": occurred_at,
                "context": {
                    "message_id": message.id,
                    "source_message_id": message.source_message_id,
                    "group_name": message.group_name,
                    "sender": message.sender,
                    "wechat_timestamp": occurred_at,
                    "source_state": source_state,
                },
                "text_blocks": text_blocks,
                "media": media,
            }
        )
    return build_source_manifest(
        agent_name=adapter.agent_name,
        business_date=business_date,
        scope="|".join(
            dict.fromkeys(message.group_name for message in messages)
        ),
        source_events=events,
    )


async def build_semantic_group_prior_context(
    db: AsyncSession,
    *,
    messages: list[SemanticSourceMessage],
    adapter: SemanticGroupAgentAdapter,
    business_date: str,
    visual_view_dir: Path,
) -> PriorContextV1 | None:
    """Load a bounded same-group history pool; it is never a relation itself."""

    if not messages or all(
        _is_trivial_acknowledgement_source(message) for message in messages
    ):
        return None
    timestamps = [
        message.wechat_timestamp
        for message in messages
        if message.wechat_timestamp is not None
    ]
    if not timestamps:
        return None
    earliest = min(timestamps)
    group_names = tuple(
        dict.fromkeys(message.group_name for message in messages)
    )
    # 最近的 PRIOR_CONTEXT_MAX_SOURCES * 2 条（按消息时间、消息号从早到晚）。
    rows = (
        await list_source_messages(
            db,
            groups=group_names,
            since=earliest - timedelta(hours=PRIOR_CONTEXT_LOOKBACK_HOURS),
            until=earliest,
        )
    )[-PRIOR_CONTEXT_MAX_SOURCES * 2:]
    snapshots = [
        snapshot_semantic_source_message(row)
        for row in rows
    ]
    snapshots = [
        row
        for row in snapshots
        if not _is_trivial_acknowledgement_source(row)
    ][-PRIOR_CONTEXT_MAX_SOURCES:]
    if not snapshots:
        return None
    manifest = await build_semantic_group_manifest(
        snapshots,
        adapter=adapter,
        business_date=business_date,
        visual_view_dir=visual_view_dir / "source-views",
        include_derived_views=False,
        historical=True,
    )
    return build_prior_context(
        manifest,
        max_images=PRIOR_CONTEXT_MAX_IMAGES,
        overview_cache_dir=visual_view_dir / "overviews",
    )


def _artifact_dir(
    *,
    bundle_name: str,
    cluster_index: int,
) -> Path:
    return ARTIFACT_ROOT / f"{bundle_name}-cluster-{cluster_index:03d}"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )


def _failure_fingerprint(
    *,
    category: str,
    reason: str,
    source_refs: tuple[str, ...],
) -> str:
    return hashlib.sha256(
        stable_json(
            {
                "category": category,
                "reason": reason,
                "source_refs": sorted(source_refs),
            }
        ).encode("utf-8")
    ).hexdigest()


async def _record_source_attempts(
    db: AsyncSession,
    *,
    source_ids: list[int],
    status_by_source: dict[int, str],
    output: dict[str, Any] | None,
    failure_by_source: dict[int, dict[str, Any]],
) -> None:
    """读单尝试只留出错的：失败的各在那条群消息上记一条【读单出错】（成功的不再记）。"""
    await record_parse_failures(
        ParseAttempt(
            wechat_message_id=source_id,
            parser_version=SEMANTIC_RUNTIME_VERSION,
            status=status_by_source.get(source_id, "failed"),
            raw_output_json=(
                stable_json(output) if output is not None else None
            ),
            error=(
                str((failure_by_source.get(source_id) or {}).get("reason") or "")[:2_000]
                or None
            ),
        )
        for source_id in source_ids
    )
    await db.flush()


async def _mark_deterministic_source_quarantine(
    db: AsyncSession,
    *,
    source_refs: set[str],
    keep_settled: bool = False,
) -> None:
    """Remove deterministic failures from the hot queue without losing source.

    ``keep_settled``：这批什么都没写成（读单出错、重试用完）时，只把还在读单队列里的消息标成失败；
    读的这段时间里已经被别的批次或待审单办完离队的（入账、人审改过、跳过……）保持原样，不再拉回“失败”。
    """

    for source_id in _source_ids(tuple(source_refs)):
        message = await load_source_message(db, source_id)
        if message is None:
            continue
        if keep_settled and message.parse_status not in QUEUED_WECHAT_SOURCE_STATUSES:
            continue
        evidence = await load_wechat_source_terminal_evidence(db, message_id=source_id)
        if evidence["open_review_count"] or any(
            decision.state == "consumed" and decision.readback_verified for decision in evidence["write_decisions"]
        ):
            continue
        await save_parse_state(message, "semantic_quarantined")
    await db.flush()


def _source_ids(source_refs: tuple[str, ...]) -> list[int]:
    output: list[int] = []
    for source_ref in source_refs:
        prefix, separator, raw = source_ref.partition(":")
        if prefix != "wechat" or separator != ":" or not raw.isdigit():
            continue
        output.append(int(raw))
    return output


def _consumed_write_count(cluster_results: list[dict[str, Any]]) -> int:
    """Count formal writes by their terminal Decision state."""

    return sum(
        execution.get("action") == "write"
        and execution.get("decision_state") == "consumed"
        for cluster in cluster_results
        for execution in cluster.get("executions") or []
        if isinstance(execution, dict)
    )


def _review_partition_results(cluster_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect declared per-partition outcome rows from cluster executions.

    Rows ride on the storage key the record spec declared, so persisted
    executions from before and after this read stay interchangeable.
    """
    return [
        execution[spec.review_partition.result_key]
        for cluster in cluster_results
        for execution in cluster.get("executions") or ()
        if isinstance(execution, dict)
        and (spec := get_runtime_record_spec(str(execution.get("record_type") or ""))) is not None
        and spec.review_partition is not None
        and execution.get(spec.review_partition.result_key)
    ]


def _review_partition_results_payload(
    cluster_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run-payload entry for partition outcome rows, under the declared key."""
    results = _review_partition_results(cluster_results)
    key = next(
        (
            spec.review_partition.results_key
            for spec in list_runtime_record_specs()
            if spec.review_partition is not None
        ),
        None,
    )
    return {key: results} if key is not None else {}


def _compile_failure_payload(
    failure: SemanticCandidateFailure | SemanticExecutionFailure,
) -> dict[str, Any]:
    payload = {
        "category": failure.category,
        "reason": failure.reason,
        "source_refs": list(failure.source_refs),
        "retryable": failure.retryable,
        "failure_fingerprint": _failure_fingerprint(
            category=failure.category,
            reason=failure.reason,
            source_refs=failure.source_refs,
        ),
    }
    detail = getattr(failure, "detail", None)
    if detail:
        payload["detail"] = detail
    return payload


def _wrap_cluster_failure(
    exc: BaseException,
    *,
    source_refs: tuple[str, ...],
) -> SemanticGroupRuntimeError:
    if isinstance(exc, SemanticGroupRuntimeError):
        return exc
    if isinstance(exc, SemanticInferenceError):
        return SemanticGroupRuntimeError(
            str(exc),
            category=exc.category,
            source_refs=exc.source_refs or source_refs,
            retryable=exc.retryable,
        )
    if isinstance(exc, BusinessAgentVisualVerificationError):
        return SemanticGroupRuntimeError(
            str(exc),
            category=exc.category,
            source_refs=source_refs,
            retryable=exc.retryable,
        )
    if isinstance(exc, SourceManifestError):
        return SemanticGroupRuntimeError(
            str(exc),
            category="source_manifest",
            source_refs=source_refs,
            retryable=False,
        )
    return SemanticGroupRuntimeError(
        f"semantic_cluster_failed:{type(exc).__name__}:{exc}",
        category=str(getattr(exc, "category", "") or "runtime_failure"),
        source_refs=source_refs,
        retryable=bool(getattr(exc, "retryable", True)),
    )


from types import SimpleNamespace
from .source_lifecycle import InferenceCheckpoint, PreparedBatch, SourceCoverageOutcome, PendingSourceCommit, run_source_lifecycle
from .source_journal import ExecutionIdentity, SourceClusterStateError
from .business_agent_source_cluster_service import SqlAlchemySourceSession, semantic_runtime_code_version
from .agent_host import installed_agent_host

class _GroupPreparation:
    def __init__(self, *, db, adapter, manifest, rows, windows, model_config, artifact_dir, sdk_settings, use_sdk, knowledge):
        self.db, self.adapter, self.manifest, self.rows = db, adapter, manifest, rows
        self.windows, self.model_config, self.artifact_dir = windows, model_config, artifact_dir
        self.sdk_settings, self.use_sdk, self.knowledge = sdk_settings, use_sdk, knowledge
        self.source_catalog = source_catalog_from_manifest(manifest)
        self.prior_context = None
        self.scoped_sources = (
            {row.id: row.parsed_data_json for row in rows}
            if _cluster_owner_hints(rows) else None
        )
    def reuse(self, claim, manifest):
        inference = reused_inference_result(claim, model=self.model_config.primary_model, expected_part_refs=manifest.part_refs)
        if inference is None:
            return None
        self.prior_context_audit = (claim.reused_result or {}).get("prior_context")
        return InferenceCheckpoint(inference, {})
    async def read_context(self, manifest):
        self.prior_context_audit = None
        inference = deterministic_acknowledgement_inference(messages=self.rows, manifest=manifest, adapter=self.adapter)
        if inference is not None:
            return inference
        if not self.use_sdk:
            raise SemanticInferenceError("legacy_semantic_executor_retired", category="runtime_configuration", retryable=False, source_refs=manifest.source_refs)
        self.prior_context = await build_semantic_group_prior_context(self.db, messages=self.rows, adapter=self.adapter,
            business_date=manifest.business_date, visual_view_dir=self.artifact_dir / "prior-context")
        if self.prior_context is not None:
            _write_json(self.artifact_dir / "prior-context.json", self.prior_context.prompt_payload())
        return None
    async def infer(self, manifest, context):
        if context is not None:
            return InferenceCheckpoint(context, {})
        inference = await run_simple_reader(sdk_settings=self.sdk_settings, db=self.db, manifest=manifest, windows=self.windows, model_config=self.model_config,
            request_id=self.artifact_dir.name, prior_context=self.prior_context, knowledge=self.knowledge,
            source_role=self.adapter.role, visual_view_dir=self.artifact_dir / "sdk-preview-visual-views",
            check_candidates=self.check_candidates)
        return InferenceCheckpoint(inference, {}, inference.model_call_count)
    async def check_candidates(self, semantic_payload, tool_bundle):
        """读单交单时按下面 compile 同一套步骤（读确定性上下文、编译）试整理，返回整理不过的候选（#3668）。

        只给读单退回模型改用，不留结果、不改写账判断；正式整理照旧在读单结束后跑。来源目录拷一份用，编译会往里写。"""
        from copy import deepcopy
        catalog = deepcopy(self.source_catalog)
        prepared = semantic_preparation().prepare_checkpoint_payload(
            semantic_payload, agent_name=self.adapter.agent_name, source_catalog=catalog)
        try:
            context = with_model_master_data_candidates(await close_deterministic_business_context(
                self.db, agent_name=self.adapter.agent_name, semantic_payload=prepared, source_catalog=catalog,
                source_scope=" / ".join(self.adapter.runtime_spec.group_names)), tool_bundle)
        finally:
            await self.db.rollback()  # 不占着读事务等模型
        context_failed = {ref for failure in context.failures for ref in failure.candidate_refs}
        for_compile = {**prepared, "candidates": [
            candidate for candidate in prepared.get("candidates") or []
            if not isinstance(candidate, dict) or str(candidate.get("candidate_ref") or "") not in context_failed]}
        compiled = compile_semantic_candidate_payload(
            require_visual_identity_evidence=False, agent_name=self.adapter.agent_name, semantic_payload=for_compile,
            withheld_candidates=_withheld_candidates(prepared, for_compile), source_catalog=catalog,
            tool_bundle=context.tool_bundle)
        # 编译过了的再按负责方预览只预览一遍，读法类错因一并退回模型（#3992）。
        owner_failures = await owner_preview_feedback(self.db, compiled.compiled)
        return [*(SemanticCandidateFailure(candidate_ref=ref, source_refs=failure.source_refs, category=failure.category,
                                           reason=failure.reason, retryable=failure.retryable)
                  for failure in context.failures for ref in failure.candidate_refs), *compiled.failures, *owner_failures]
    def failure(self, exc, manifest):
        wrapped = _wrap_cluster_failure(exc, source_refs=manifest.source_refs if manifest is not None else ())
        return {"category": wrapped.category, "reason": str(wrapped), "source_refs": list(wrapped.source_refs), "retryable": wrapped.retryable,
            "failure_fingerprint": _failure_fingerprint(category=wrapped.category, reason=str(wrapped), source_refs=wrapped.source_refs)}
    def sanitize(self, checkpoint, manifest):
        inference=checkpoint.value
        adapter=self.adapter
        source_catalog=self.source_catalog
        semantic_candidates = semantic_preparation().prepare_checkpoint_payload(
            inference.semantic_candidates,
            agent_name=adapter.agent_name,
            source_catalog=source_catalog,
        )
        sanitized_window_results = [
            {
                **dict(window_result),
                "semantic_candidates": semantic_preparation().prepare_checkpoint_payload(
                    window_result.get("semantic_candidates") or {},
                    agent_name=adapter.agent_name,
                    source_catalog=source_catalog,
                    window_result=True,
                ),
            }
            for window_result in inference.window_results
        ]
        self.semantic_candidates=semantic_candidates
        self.sanitized_window_results=sanitized_window_results
        return InferenceCheckpoint(inference, {"inference_model": inference.model, "inference_runtime_version": inference.runtime_version,
            "inference_tool_trace": inference.tool_bundle, "semantic_candidates": semantic_candidates,
            "processed_part_refs": list(inference.processed_part_refs), "window_results": sanitized_window_results,
            "stage_results": list(inference.stage_results), "inference_failures": list(inference.technical_failures),
            "historical_context_groups": list(inference.historical_context_groups), "historical_corrections": list(inference.historical_corrections),
            "prior_context": self.prior_context.audit_payload() if self.prior_context is not None else getattr(self, "prior_context_audit", None)}, checkpoint.model_call_count)
    async def compile(self, checkpoint, *, visual=None):
        db=self.db
        adapter=self.adapter
        manifest=self.manifest
        source_catalog=self.source_catalog
        model_config=self.model_config
        artifact_dir=self.artifact_dir
        business_date=manifest.business_date
        inference=checkpoint.value
        semantic_candidates=self.semantic_candidates
        sanitized_window_results=self.sanitized_window_results
        prior_context=self.prior_context
        if visual is None:
            deterministic_context = with_model_master_data_candidates(await close_deterministic_business_context(
                db,
                agent_name=adapter.agent_name,
                semantic_payload=semantic_candidates,
                source_catalog=source_catalog,
                source_scope=" / ".join(adapter.runtime_spec.group_names),
            ), inference.tool_bundle)
            await db.rollback()
            context_failed_candidate_refs = {
                candidate_ref
                for failure in deterministic_context.failures
                for candidate_ref in failure.candidate_refs
            }
            semantic_candidates_for_compile = {
                **semantic_candidates,
                "candidates": [
                    candidate
                    for candidate in semantic_candidates.get(
                        "candidates"
                    )
                    or []
                    if not isinstance(candidate, dict)
                    or str(candidate.get("candidate_ref") or "")
                    not in context_failed_candidate_refs
                ],
            }
            deterministic_context_failures = tuple(
                SemanticCandidateFailure(
                    candidate_ref=candidate_ref,
                    source_refs=failure.source_refs,
                    category=failure.category,
                    reason=failure.reason,
                    retryable=failure.retryable,
                )
                for failure in deterministic_context.failures
                for candidate_ref in failure.candidate_refs
            )
            initial_compile = compile_semantic_candidate_payload(
                require_visual_identity_evidence=inference.runtime_version != SIMPLE_READER_VERSION,
                agent_name=adapter.agent_name,
                semantic_payload=semantic_candidates_for_compile,
                withheld_candidates=_withheld_candidates(semantic_candidates, semantic_candidates_for_compile),
                source_catalog=source_catalog,
                tool_bundle=deterministic_context.tool_bundle,
                correction_relations=inference.historical_corrections,
            )
            self.initial = SimpleNamespace(deterministic_context=deterministic_context,
                deterministic_context_failures=deterministic_context_failures,
                semantic_candidates_for_compile=semantic_candidates_for_compile)
            if inference.runtime_version != SIMPLE_READER_VERSION and semantic_candidates.get("candidates"):
                fingerprints = visual_candidate_fingerprints(
                    initial_compile.compiled,
                    source_hashes={ref: manifest.source_sha256(ref) for ref in manifest.source_refs},
                    semantic_payload=semantic_candidates_for_compile,
                )
                return PreparedBatch(self.initial, fingerprints)
        deterministic_context=self.initial.deterministic_context
        deterministic_context_failures=self.initial.deterministic_context_failures
        semantic_candidates_for_compile=self.initial.semantic_candidates_for_compile
        if visual is None:
            # 简单读法不盲看：模型自己看原图，整理按“没有盲看结果”走，负责方预览照旧。
            visual_payload, visual = None, unperformed_visual_result()
        else:
            visual_payload, visual = visual
        visual_context = (
            await close_visual_deterministic_business_context(
                db,
                agent_name=adapter.agent_name,
                semantic_payload=semantic_candidates_for_compile,
                source_catalog=source_catalog,
                source_scope=" / ".join(
                    adapter.runtime_spec.group_names
                ),
                visual_verification=visual_payload,
            )
        )
        await db.rollback()
        merged_context = merge_deterministic_context_results(
            deterministic_context,
            visual_context,
        )
        visual_context_failed_candidate_refs = {
            candidate_ref
            for failure in visual_context.failures
            for candidate_ref in failure.candidate_refs
        }
        semantic_candidates_for_final_compile = {
            **semantic_candidates_for_compile,
            "candidates": [
                candidate
                for candidate in semantic_candidates_for_compile.get(
                    "candidates"
                )
                or []
                if not isinstance(candidate, dict)
                or str(candidate.get("candidate_ref") or "")
                not in visual_context_failed_candidate_refs
            ],
        }
        visual_context_failures = tuple(
            SemanticCandidateFailure(
                candidate_ref=candidate_ref,
                source_refs=failure.source_refs,
                category=failure.category,
                reason=failure.reason,
                retryable=failure.retryable,
            )
            for failure in visual_context.failures
            for candidate_ref in failure.candidate_refs
        )
        final_compile = compile_semantic_candidate_payload(
            require_visual_identity_evidence=inference.runtime_version != SIMPLE_READER_VERSION,
            agent_name=adapter.agent_name,
            semantic_payload=semantic_candidates_for_final_compile,
            withheld_candidates=_withheld_candidates(semantic_candidates, semantic_candidates_for_final_compile),
            source_catalog=source_catalog,
            tool_bundle=merged_context.tool_bundle,
            visual_verification=visual_payload,
            correction_relations=inference.historical_corrections,
        )
        visual_failed_candidate_refs = set(
            visual.failed_candidate_refs
        )
        compile_failures = tuple(
            [
                *deterministic_context_failures,
                *visual_context_failures,
                *[
                    item
                    for item in final_compile.failures
                    if item.candidate_ref
                    not in visual_failed_candidate_refs
                ],
            ]
        )
        runnable_compiled = exclude_visual_failed_candidates(
            final_compile.compiled,
            visual,
            semantic_payload=semantic_candidates_for_final_compile,
        )
        correction_compile = await compile_semantic_source_corrections(
            db,
            agent_name=adapter.agent_name,
            business_date=business_date,
            corrections=inference.historical_corrections,
            source_catalog=source_catalog,
            current_candidates=runnable_compiled.candidates,
        )
        semantic_policy = compiler_policy().semantic
        detail_supplements = (
            await semantic_policy.compile_warehouse_event_detail_supplements(
                db,
                agent_name=adapter.agent_name,
                business_date=business_date,
                source_catalog=source_catalog,
                current_candidates=runnable_compiled.candidates,
            )
            if semantic_policy.provided("compile_warehouse_event_detail_supplements")
            else SemanticCorrectionCompileResult(candidates=(), failures=())
        )
        correction_compile = SemanticCorrectionCompileResult(
            candidates=(
                *correction_compile.candidates,
                *detail_supplements.candidates,
            ),
            failures=(
                *correction_compile.failures,
                *detail_supplements.failures,
            ),
            absorbed_candidate_refs=tuple(
                sorted(
                    {
                        *correction_compile.absorbed_candidate_refs,
                        *detail_supplements.absorbed_candidate_refs,
                    }
                )
            ),
        )
        correction_current_refs = {
            str(item.get("correction_source_ref") or "")
            for item in inference.historical_corrections
            if isinstance(item, dict)
        }
        compiled_correction_current_refs = {
            source_ref
            for candidate in correction_compile.candidates
            for source_ref in candidate.source_refs
            if source_ref in correction_current_refs
        }
        if correction_compile.candidates:
            retained_candidates = tuple(
                candidate
                for candidate in runnable_compiled.candidates
                if not (
                    (
                        candidate.record_type == "ignore"
                        and compiled_correction_current_refs.intersection(
                            candidate.source_refs
                        )
                    )
                    or candidate.candidate_ref
                    in correction_compile.absorbed_candidate_refs
                )
            )
            correction_covered_refs = {
                source_ref
                for candidate in correction_compile.candidates
                for source_ref in candidate.source_refs
            }
            runnable_compiled = CompiledBatchV1(
                candidates=(
                    *retained_candidates,
                    *correction_compile.candidates,
                ),
                covered_source_refs=tuple(
                    sorted(
                        set(runnable_compiled.covered_source_refs)
                        | correction_covered_refs
                    )
                ),
                non_business_source_refs=tuple(
                    sorted(
                        set(runnable_compiled.non_business_source_refs)
                        - compiled_correction_current_refs
                    )
                ),
                source_retry_refs=runnable_compiled.source_retry_refs,
            )
        combined_usage = {
            "input_tokens": int(inference.usage.get("input_tokens") or 0)
            + int(visual.usage.get("input_tokens") or 0),
            "output_tokens": int(inference.usage.get("output_tokens") or 0)
            + int(visual.usage.get("output_tokens") or 0),
            "cached_tokens": int(inference.usage.get("cached_tokens") or 0)
            + int(visual.usage.get("cached_tokens") or 0),
            "visual_input_tokens": int(
                visual.usage.get("input_tokens") or 0
            ),
            "visual_output_tokens": int(
                visual.usage.get("output_tokens") or 0
            ),
            "visual_call_count": visual.model_call_count,
        }
        return PreparedBatch(SimpleNamespace(runnable_compiled=runnable_compiled, semantic_candidates_for_final_compile=semantic_candidates_for_final_compile, merged_context=merged_context, combined_usage=combined_usage, compile_failures=compile_failures, correction_compile=correction_compile, final_compile=final_compile, visual=visual, visual_payload=visual_payload, inference=inference, semantic_candidates=semantic_candidates, sanitized_window_results=sanitized_window_results, prior_context=prior_context))

def _withheld_candidates(original: dict, compiled_payload: dict) -> tuple[dict, ...]:
    """Semantic candidates removed before compile (context failures), for finalize."""
    kept = {str(item.get("candidate_ref") or "") for item in compiled_payload.get("candidates") or [] if isinstance(item, dict)}
    return tuple(item for item in original.get("candidates") or []
                 if isinstance(item, dict) and str(item.get("candidate_ref") or "") not in kept)


async def _project_group_source_failure(db, source_ids, failure):
    if not failure.get("retryable"):
        await _mark_deterministic_source_quarantine(db, source_refs=set(failure["source_refs"]), keep_settled=True)
    await _record_source_attempts(db, source_ids=source_ids,
        status_by_source={source_id: "failed" for source_id in source_ids}, output=None,
        failure_by_source={source_id: failure for source_id in source_ids})


class _GroupConsumer:
    def __init__(self, preparation):
        self.preparation=preparation
        self.db=preparation.db
        self.source_ids=[row.id for row in preparation.rows]
    async def existing(self, manifest):
        return None
    async def admitted(self, manifest, claim):
        self.claim=claim
        if manifest is None:
            return
        _write_json(self.preparation.artifact_dir / "input.json", {"runtime_version": SEMANTIC_RUNTIME_VERSION,
            "manifest": manifest.to_payload(), "windows": [window.to_payload() for window in self.preparation.windows],
            "source_cluster": {"row_id": claim.cluster_row_id, "execution_key": claim.execution_key, "status": claim.status, "reason": claim.reason, "code_version": claim.code_version}})
    async def resume_persisted_effects(self, claim):
        promotion=await promote_source_cluster_owner_effects(self.db, claim=claim)
        await _mark_deterministic_source_quarantine(self.db, source_refs={str(ref) for failure in promotion.failures if not failure.get("retryable") for ref in failure.get("source_refs") or []})
        await refresh_promotion_presentations_after_commit(self.db, source_ids=promotion.presentation_source_ids)
        return {"runtime_version": SEMANTIC_RUNTIME_VERSION, "source_cluster_id": claim.cluster_row_id,
            "source_cluster_status": promotion.source_cluster_status, "status": "owner_promoted" if not promotion.failures else "owner_promotion_partial",
            "executions": list(promotion.execution_replacements.values()), "technical_failures": list(promotion.failures), "usage": {}, "model_call_count": 0}
    async def project_failure(self, failure):
        await _project_group_source_failure(self.db, self.source_ids, failure)
    async def consume(self, prepared, claim):
        self.claim=claim
        runnable_compiled=prepared.value.runnable_compiled
        semantic_candidates_for_final_compile=prepared.value.semantic_candidates_for_final_compile
        merged_context=prepared.value.merged_context
        combined_usage=prepared.value.combined_usage
        compile_failures=prepared.value.compile_failures
        correction_compile=prepared.value.correction_compile
        final_compile=prepared.value.final_compile
        visual=prepared.value.visual
        visual_payload=prepared.value.visual_payload
        inference=prepared.value.inference
        semantic_candidates=prepared.value.semantic_candidates
        sanitized_window_results=prepared.value.sanitized_window_results
        prior_context=prepared.value.prior_context
        db=self.preparation.db
        adapter=self.preparation.adapter
        manifest=self.preparation.manifest
        source_catalog=self.preparation.source_catalog
        model_config=self.preparation.model_config
        artifact_dir=self.preparation.artifact_dir
        business_date=manifest.business_date
        dependencies = (
            compiler_policy().semantic.same_batch_relation_dependencies(runnable_compiled)
            if any(item.record_type == "sales_batch" for item in runnable_compiled.candidates)
            else {}
        )
        refreshed_context_calls = 0
        current_tool_bundle = merged_context.tool_bundle

        async def refresh_relation(candidate):
            nonlocal refreshed_context_calls, current_tool_bundle
            # Do not rerun inference, visual reads or the preparation method
            # (which releases read transactions). These reads must see the
            # preceding verified Owner effects in this very transaction.
            from copy import deepcopy
            selected = deepcopy(semantic_candidates_for_final_compile)
            selected["candidates"] = [raw for raw in selected.get("candidates") or []
                                      if raw.get("candidate_ref") == candidate.candidate_ref]
            fresh = await close_deterministic_business_context(
                db, agent_name=adapter.agent_name, semantic_payload=selected,
                source_catalog=source_catalog,
                source_scope=" / ".join(adapter.runtime_spec.group_names),
            )
            refreshed_context_calls += fresh.context_call_count
            if fresh.failures:
                raise SemanticInferenceError(fresh.failures[0].reason,
                    category=fresh.failures[0].category, retryable=fresh.failures[0].retryable,
                    source_refs=candidate.source_refs)
            bundle = deepcopy(current_tool_bundle or {})
            bundle["results"] = [r for r in bundle.get("results") or []
                                 if not (r.get("binding_origin") == "server_deterministic"
                                         and candidate.candidate_ref in (r.get("candidate_refs") or []))]
            bundle["results"].extend((fresh.tool_bundle or {}).get("results") or [])
            refreshed = compile_semantic_candidate_payload(
                require_visual_identity_evidence=inference.runtime_version != SIMPLE_READER_VERSION,
                agent_name=adapter.agent_name,
                semantic_payload=semantic_candidates_for_final_compile,
                withheld_candidates=_withheld_candidates(semantic_candidates, semantic_candidates_for_final_compile),
                source_catalog=source_catalog, tool_bundle=bundle,
                visual_verification=visual_payload,
                correction_relations=inference.historical_corrections,
            )
            matching = next((c for c in refreshed.compiled.candidates
                             if c.candidate_ref == candidate.candidate_ref), None)
            if matching is None:
                raise SemanticInferenceError(refreshed.failures[0].reason,
                    category="candidate_contract_or_compile", retryable=False,
                    source_refs=candidate.source_refs)
            current_tool_bundle = bundle
            return matching, fresh.context_call_count

        failed_preparation_refs = {
            ref for failure in (*inference.technical_failures, *visual.technical_failures)
            for ref in failure.get("source_refs") or ()
        } | {
            ref for failure in (*compile_failures, *correction_compile.failures)
            for ref in failure.source_refs
        }
        coordinated = await execute_semantic_business_agent_batch(
            db,
            compiled=runnable_compiled,
            relation_dependencies=dependencies,
            refresh_relation_candidate=refresh_relation,
            source_cluster_id=claim.cluster_row_id,
            scoped_sources=(
                {
                    source_id: queued
                    for source_id, queued in self.preparation.scoped_sources.items()
                    if f"wechat:{source_id}" not in failed_preparation_refs
                }
                if self.preparation.scoped_sources is not None else None
            ),
            semantic_payload={
                **semantic_candidates_for_final_compile,
                "historical_corrections": list(
                    inference.historical_corrections
                ),
            },
            tool_bundle=merged_context.tool_bundle,
            model=inference.model,
            usage=combined_usage,
            model_call_count=inference.model_call_count,
            context_call_count=(
                inference.context_call_count
                + merged_context.context_call_count
            ),
        )
        inference_failures = []
        for raw_failure in inference.technical_failures:
            source_refs = tuple(
                str(item)
                for item in raw_failure.get("source_refs") or []
            )
            category = str(
                raw_failure.get("category")
                or "semantic_window"
            )
            reason = str(
                raw_failure.get("reason")
                or "semantic_window_technical_failure"
            )
            inference_failures.append(
                {
                    **dict(raw_failure),
                    "category": category,
                    "reason": reason,
                    "source_refs": list(source_refs),
                    "retryable": bool(
                        raw_failure.get("retryable")
                    ),
                    "failure_fingerprint": _failure_fingerprint(
                        category=category,
                        reason=reason,
                        source_refs=source_refs,
                    ),
                }
            )
        visual_failures = []
        for raw_failure in visual.technical_failures:
            source_refs = tuple(
                str(item)
                for item in raw_failure.get("source_refs") or []
            )
            category = str(
                raw_failure.get("category")
                or "blind_visual_verification"
            )
            reason = str(
                raw_failure.get("reason")
                or "blind_visual_verification_failed"
            )
            visual_failures.append(
                {
                    **dict(raw_failure),
                    "category": category,
                    "reason": reason,
                    "source_refs": list(source_refs),
                    "retryable": bool(
                        raw_failure.get("retryable")
                    ),
                    "failure_fingerprint": _failure_fingerprint(
                        category=category,
                        reason=reason,
                        source_refs=source_refs,
                    ),
                }
            )
        failures = [
            *inference_failures,
            *visual_failures,
            *[_compile_failure_payload(item) for item in compile_failures],
            *[
                _compile_failure_payload(item)
                for item in correction_compile.failures
            ],
            *[_compile_failure_payload(item) for item in coordinated.failures],
        ]
        compiled_failure_refs = {
            source_ref
            for item in inference_failures
            for source_ref in item["source_refs"]
        } | {
            source_ref
            for item in compile_failures
            for source_ref in item.source_refs
        } | {
            source_ref
            for item in visual_failures
            for source_ref in item["source_refs"]
        }
        for source_ref in sorted(
            set(final_compile.compiled.source_retry_refs)
            - compiled_failure_refs
        ):
            failures.append(
                {
                    "category": "source_coverage_uncompiled",
                    "reason": "semantic_source_observed_without_compiled_candidate",
                    "source_refs": [source_ref],
                    "retryable": False,
                    "failure_fingerprint": _failure_fingerprint(
                        category="source_coverage_uncompiled",
                        reason=(
                            "semantic_source_observed_without_compiled_candidate"
                        ),
                        source_refs=(source_ref,),
                    ),
                }
            )
        review_source_refs = {
            source_ref
            for item in coordinated.executions
            if item.action == "review"
            for source_ref in item.candidate.source_refs
        }
        prior_context_audit = (
            prior_context.audit_payload()
            if prior_context is not None
            else (
                dict(self.claim.reused_result.get("prior_context") or {})
                if isinstance(self.claim.reused_result, dict)
                and isinstance(
                    self.claim.reused_result.get("prior_context"), dict
                )
                else None
            )
        )
        output = {
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "manifest_hash": manifest.manifest_hash,
            "cluster_id": manifest.cluster_id,
            "source_cluster_id": self.claim.cluster_row_id,
            "scoped_reprocess": self.preparation.scoped_sources is not None,
            "stage_reuse": {
                "mode": getattr(self.claim, "reuse_mode", "full_inference"),
                "source_cluster_id": getattr(
                    claim, "reuse_source_cluster_id", None
                ),
            },
            "inference_model": inference.model,
            "inference_runtime_version": inference.runtime_version,
            "stage_results": list(inference.stage_results),
            "inference_failures": list(inference.technical_failures),
            "semantic_candidates": semantic_candidates,
            "historical_context_groups": list(
                inference.historical_context_groups
            ),
            "historical_corrections": list(
                inference.historical_corrections
            ),
            "prior_context": prior_context_audit,
            "tool_bundle": current_tool_bundle,
            **(
                {"inference_tool_trace": inference.tool_bundle}
                if inference.tool_bundle is not None
                else {}
            ),
            "visual_verification": visual_payload,
            "compiled": [
                next((e.candidate for e in coordinated.executions
                      if e.candidate.candidate_ref == item.candidate_ref
                      and not review_partition_scope(
                          e.candidate.record_type, e.candidate.command,
                          agent_name=e.candidate.agent_name,
                      )), item).to_payload()
                for item in runnable_compiled.candidates
            ],
            "executions": [
                {
                    "decision_id": item.decision_id,
                    "record_type": item.candidate.record_type,
                    "source_refs": list(item.candidate.source_refs),
                    "action": item.action,
                    "decision_state": item.decision_state,
                    "readback": item.readback,
                    **_execution_partition_payload(item),
                }
                for item in coordinated.executions
            ],
            "technical_failures": failures,
            "source_retry_refs": [],
            "source_quarantined_refs": [],
            "usage": combined_usage,
            "model_call_count": inference.model_call_count,
            "context_call_count": (
                inference.context_call_count
                + merged_context.context_call_count
                + refreshed_context_calls
            ),
            "visual_call_count": visual.model_call_count,
            "processed_part_refs": list(inference.processed_part_refs),
            "window_results": sanitized_window_results,
        }
        if self.preparation.use_sdk:
            output["inference_tool_trace"] = inference.tool_bundle
        self.coordinated=coordinated
        return PendingSourceCommit(SourceCoverageOutcome(semantic_candidates, tuple(inference.processed_part_refs), tuple(failures), tuple(review_source_refs)), output)
    async def project_pending(self, pending):
        db=self.db
        source_ids=self.source_ids
        output=pending.output
        failures = [
            dict(item)
            for item in output.get("technical_failures") or []
            if isinstance(item, dict)
        ]
        current_retry_refs = {
            str(source_ref)
            for item in failures
            if bool(item.get("retryable"))
            for source_ref in item.get("source_refs") or []
        }
        current_quarantined_refs = {
            str(source_ref)
            for item in failures
            if not bool(item.get("retryable"))
            for source_ref in item.get("source_refs") or []
        }
        failure_by_source = {
            source_id: failure
            for failure in failures
            for source_id in _source_ids(
                tuple(failure.get("source_refs") or [])
            )
        }
        retry_ids = set(_source_ids(tuple(current_retry_refs)))
        quarantined_ids = set(
            _source_ids(tuple(current_quarantined_refs))
        )
        failed_ids = retry_ids | quarantined_ids
        await _mark_deterministic_source_quarantine(
            db,
            source_refs=current_quarantined_refs,
        )
        await _record_source_attempts(
            db,
            source_ids=source_ids,
            status_by_source={
                source_id: (
                    "failed" if source_id in failed_ids else "success"
                )
                for source_id in source_ids
            },
            output=output,
            failure_by_source=failure_by_source,
        )
        self.failed_ids=failed_ids
    async def after_commit(self, pending):
        await refresh_promotion_presentations_after_commit(self.db, source_ids=self.coordinated.presentation_source_ids)
        _write_json(self.preparation.artifact_dir / "output.json", pending.output)


async def run_group_business_agent_semantic_for_date(
    *,
    db: AsyncSession,
    adapter: SemanticGroupAgentAdapter,
    business_date: str,
    bundle_name: str | None = None,
    queue_wait_seconds: float = 0.0,
    message_ids: list[int] | None = None,
    sdk_settings: Any = None,
) -> dict[str, Any]:
    del queue_wait_seconds  # Per-request admission telemetry owns queue time.
    safe_bundle = validate_agent_bundle_name(
        bundle_name,
        default=f"{adapter.role}-{business_date}",
    )
    source_inference_fingerprint = simple_reader_fingerprint(adapter.agent_name)
    single_source_retry_ids = (
        await _reactivate_quarantined_messages_for_new_code(
            db,
            adapter=adapter,
            business_date=business_date,
            message_ids=message_ids,
            source_inference_fingerprint=source_inference_fingerprint,
        )
        or frozenset()
    )
    cluster_results: list[dict[str, Any]] = []
    cluster_failures: list[dict[str, Any]] = []
    processed_ids: set[int] = set()
    retry_refs: set[str] = set()
    quarantined_refs: set[str] = set()
    promotion_cluster_count = 0
    promotion_limit = 0 if message_ids is not None else 100
    for _promotion_index in range(promotion_limit):
        promotion_claim = await claim_next_source_cluster_promotion(
            db,
            agent_name=adapter.agent_name,
            business_date=business_date,
        )
        if promotion_claim is None:
            break
        promotion_cluster_count += 1
        preparation=SimpleNamespace(db=db, rows=(), adapter=adapter, artifact_dir=None)
        consumer=_GroupConsumer(preparation)
        run=await run_source_lifecycle(manifest=None, identity=None, claim=promotion_claim,
            store=SqlAlchemySourceSession(db, 1), preparation=SimpleNamespace(failure=lambda exc, manifest: _GroupPreparation.failure(None, exc, manifest)), consumer=consumer)
        if run.error is not None:
            cluster_failures.append(run.failure)
            (retry_refs if run.failure.get("retryable") else quarantined_refs).update(run.failure["source_refs"])
            continue
        promotion_output=run.value
        cluster_results.append(promotion_output)
        processed_ids.update(
            source_id
            for execution in promotion_output["executions"]
            for source_id in _source_ids(tuple(execution.get("source_refs") or []))
        )
        cluster_failures.extend(promotion_output["technical_failures"])
        for failure in promotion_output["technical_failures"]:
            target = (
                retry_refs
                if bool(failure.get("retryable"))
                else quarantined_refs
            )
            target.update(
                str(item) for item in failure.get("source_refs") or []
            )
    messages = await _pending_messages(
        db,
        adapter=adapter,
        business_date=business_date,
        message_ids=message_ids,
    )
    if not messages:
        return {
            "status": (
                "empty"
                if not cluster_results and not cluster_failures
                else (
                    "ok"
                    if not retry_refs and not cluster_failures
                    else "partial"
                )
            ),
            "business_date": business_date,
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "processed_message_ids": sorted(processed_ids),
            "source_retry_refs": sorted(retry_refs),
            "source_quarantined_refs": sorted(quarantined_refs),
            "cluster_count": promotion_cluster_count,
            "successful_cluster_count": len(cluster_results),
            "technical_failures": cluster_failures,
            "review_count": sum(
                execution["action"] == "review"
                for cluster in cluster_results
                for execution in cluster["executions"]
            ),
            "write_count": _consumed_write_count(cluster_results),
            **_review_partition_results_payload(cluster_results),
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
            },
        }
    snapshots = [snapshot_semantic_source_message(item) for item in messages]
    await db.commit()
    model_config = semantic_group_model_config(adapter)
    clusters = cluster_semantic_messages(
        snapshots,
        adapter=adapter,
        isolated_message_ids=single_source_retry_ids,
    )
    for cluster_index, rows in enumerate(clusters, start=1):
        artifact_dir = _artifact_dir(
            bundle_name=safe_bundle,
            cluster_index=cluster_index,
        )
        expected_refs = tuple(f"wechat:{item.id}" for item in rows)
        source_ids = [item.id for item in rows]
        claim: SourceClusterClaim | None = None
        try:
            manifest = await build_semantic_group_manifest(
                rows,
                adapter=adapter,
                business_date=business_date,
                visual_view_dir=artifact_dir / "visual-views",
                include_derived_views=False,
            )
            # 值班点名一起取证的来源要让模型一起看到：不按时间切段，只按窗口大小分页。
            if any(part.is_image for part in manifest.parts) and not any(
                _reprocess_audit(item).get("named_source_refs") for item in rows
            ):
                windows = plan_source_windows(
                    manifest,
                    max_images=adapter.max_semantic_window_images,
                    max_text_chars=BUSINESS_BURST_WINDOW_TEXT_CHARS,
                )
            else:
                # Business clustering already owns text continuity. Transport
                # paging must not hide an earlier order from its correction.
                windows = _build_source_windows(
                    manifest=manifest,
                    grouped=_bounded_part_groups(
                        list(manifest.parts),
                        max_images=adapter.max_semantic_window_images,
                        max_sources=DEFAULT_WINDOW_SOURCES,
                        max_text_chars=BUSINESS_BURST_WINDOW_TEXT_CHARS,
                    ),
                    overview_cache_dir=SEMANTIC_OVERVIEW_CACHE_DIR,
                )
            source_catalog = source_catalog_from_manifest(manifest)
            recovery_execution_id = _cluster_recovery_execution_id(rows)
            executor_plan = await semantic_sdk_runtime().resolve_source_executor(
                db, agent_name=adapter.agent_name, source_refs=manifest.source_refs,
                sdk_fingerprint=source_inference_fingerprint, enabled_for_new_sources=True,
            )
            use_source_inference_runner = executor_plan.use_sdk
            knowledge = (await group_reader_knowledge(db, manifest, rows)
                         if use_source_inference_runner else None)
            fingerprints=installed_agent_host().fingerprints
            identity=ExecutionIdentity(fingerprints.runtime, executor_plan.inference_fingerprint,
                fingerprints.visual, fingerprints.deterministic, semantic_runtime_code_version(),
                executor_plan.registered_kind,
                knowledge.digest if knowledge is not None and knowledge.clarifications else None,
                recovery_execution_id, executor_plan.sdk_continuation_fingerprint)
            preparation=_GroupPreparation(db=db, adapter=adapter, manifest=manifest, rows=rows, windows=windows,
                model_config=model_config, artifact_dir=artifact_dir, sdk_settings=sdk_settings,
                use_sdk=use_source_inference_runner, knowledge=knowledge)
            consumer=_GroupConsumer(preparation)
            run=await run_source_lifecycle(manifest=manifest, identity=identity,
                store=SqlAlchemySourceSession(db, getattr(model_config, "execution_timeout_seconds", None) or getattr(model_config, "timeout_seconds", 120)),
                preparation=preparation, consumer=consumer)
            claim=run.claim
            if run.error is not None:
                if isinstance(run.error, SourceClusterStateError) and str(run.error).startswith("source_cluster_claim_lost:"):
                    # 同一批被另一轮先领走（网页“跑某天”和定时同时起）：那一轮在办，这一轮跳过，不算技术失败。
                    continue
                cluster_failures.append(run.failure)
                target=retry_refs if run.failure.get("retryable") else quarantined_refs
                target.update(run.failure["source_refs"])
                continue
            output=run.value
            if output is None:
                output={"runtime_version": SEMANTIC_RUNTIME_VERSION, "manifest_hash": manifest.manifest_hash,
                    "cluster_id": manifest.cluster_id, "source_cluster_id": claim.cluster_row_id,
                    "source_cluster_status": claim.status, "status": "technical_quarantined" if claim.technical_failure else "skipped",
                    "skip_reason": claim.reason, "executions": [], "technical_failures": [claim.technical_failure] if claim.technical_failure else [], "usage": {}, "model_call_count": 0}
                if claim.technical_failure:
                    await consumer.project_failure(claim.technical_failure)
                else:
                    # 与已跑完的那次完全相同而跳过：不重跑，把那次的结果投回来源和待审单（两种重做共用这一步）。
                    if preparation.scoped_sources is not None and claim.status in TERMINAL_CLUSTER_STATUSES:
                        restored = await _reconcile_execution_sources(
                            db, executions=[], scoped_sources=preparation.scoped_sources,
                        )
                        await refresh_promotion_presentations_after_commit(db, source_ids=restored)
                        output["projection_restored"] = {"restored": bool(restored), "source_message_ids": list(restored)}
                    else:
                        from .business_agent_semantic_queue import restore_source_cluster_projection
                        output["projection_restored"] = await restore_source_cluster_projection(
                            db=db, cluster_row_id=claim.cluster_row_id, adapter=adapter)
            cluster_results.append(output)
            failures=output.get("technical_failures") or []
            cluster_failures.extend(failures)
            for failure in failures:
                (retry_refs if failure.get("retryable") else quarantined_refs).update(failure.get("source_refs") or [])
            failed_ids={source_id for failure in failures for source_id in _source_ids(tuple(failure.get("source_refs") or []))}
            processed_ids.update(source_id for execution in output["executions"] for source_id in _source_ids(tuple(execution.get("source_refs") or [])) if source_id not in failed_ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await db.rollback()
            wrapped=_wrap_cluster_failure(exc, source_refs=expected_refs)
            failure={"category": wrapped.category, "reason":str(wrapped), "source_refs":list(wrapped.source_refs), "retryable":wrapped.retryable,
                "failure_fingerprint":_failure_fingerprint(category=wrapped.category, reason=str(wrapped), source_refs=wrapped.source_refs)}
            cluster_failures.append(failure)
            (retry_refs if wrapped.retryable else quarantined_refs).update(wrapped.source_refs)
            await _project_group_source_failure(db, source_ids, failure)

    return {
        "status": "partial" if retry_refs or cluster_failures else "ok",
        "business_date": business_date,
        "runtime_version": SEMANTIC_RUNTIME_VERSION,
        "processed_message_ids": sorted(processed_ids),
        "source_retry_refs": sorted(retry_refs),
        "source_quarantined_refs": sorted(quarantined_refs),
        "cluster_count": len(clusters) + promotion_cluster_count,
        "successful_cluster_count": len(cluster_results),
        "technical_failures": cluster_failures,
        "stage_warnings": [
            stage for cluster in cluster_results for stage in cluster.get("stage_results", [])
            if stage.get("status") == "failed" and not stage.get("required")
        ],
        "review_count": sum(
            execution["action"] == "review"
            for cluster in cluster_results
            for execution in cluster["executions"]
        ),
        "write_count": _consumed_write_count(cluster_results),
        **_review_partition_results_payload(cluster_results),
        "usage": {
            key: sum(
                int(cluster["usage"].get(key) or 0)
                for cluster in cluster_results
            )
            for key in ("input_tokens", "output_tokens", "cached_tokens")
        },
    }
