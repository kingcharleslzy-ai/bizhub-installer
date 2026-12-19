"""Semantic-first customer mail Business Agent with complete source manifests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import hashlib
import json
import logging
from typing import Any
from uuid import uuid4


from sqlalchemy.ext.asyncio import AsyncSession

from .mail_channel_profile import mail_direction, require_mail_channel_profile
from backend.modules.platform.agent_runtime.public import semantic_sdk_runtime, simple_reader_runtime
from backend.database import async_session
from backend.modules.platform.agent_runtime.public import (
    installed_agent_host, SqlAlchemySourceSession, semantic_runtime_code_version, ExecutionIdentity,
    InferenceCheckpoint, PreparedBatch, SourceCoverageOutcome,
    PendingSourceCommit, run_source_lifecycle,
)
from backend.timeutils import utc_now
from backend.modules.platform.agent_runtime.public import (
    SemanticCandidateFailure,
    compile_semantic_candidate_payload,
)
from backend.modules.platform.agent_runtime.public import (
    DeterministicContextResult,
    close_deterministic_business_context,
    close_visual_deterministic_business_context,
    merge_deterministic_context_results,
)
from backend.modules.platform.agent_runtime.public import SEMANTIC_RUNTIME_VERSION
from backend.modules.platform.agent_runtime.public import (
    normalize_mail_candidate_uncertainties_after_context,
)
from backend.modules.platform.agent_runtime.public import (
    execute_semantic_business_agent_batch,
)
from backend.modules.platform.agent_runtime.public import (
    SemanticInferenceError,
    SemanticModelConfig,
    read_semantic_knowledge,
    with_clarifications,
)
from backend.modules.platform.agent_runtime.public import (
    log_business_agent_semantic_fingerprints,
)
from backend.modules.platform.agent_runtime.public import (
    exclude_visual_failed_candidates,
)
from backend.modules.platform.agent_runtime.public import (
    BUSINESS_BURST_WINDOW_TEXT_CHARS,
    SourceManifestV1,
    plan_source_windows,
    promote_source_cluster_owner_effects,
    refresh_promotion_presentations_after_commit,
    source_catalog_from_manifest,
    stable_json,
)
from backend.modules.platform.agent_runtime.public import (
    SourceClusterClaim,
    SourceClusterStateError,
    claim_next_source_cluster_promotion,
    source_cluster_failure_with_retry_policy,
    supersede_stale_unfinished_source_clusters,
)
from backend.modules.platform.agent_runtime.public import (
    reused_inference_result,
    visual_candidate_fingerprints,
)
from backend.modules.platform.source_ingress.public import (
    OUTGOING_INVOICE_OWNER_NOT_APPLIED,
    build_mail_evidence_manifest,
    mail_received_order,
    apply_outgoing_mail_admission,
    mail_owner_hints,
    mail_source_admission,
    refresh_mail_presentation_safely,
)
from backend.modules.platform.agent_runtime.public import (
    GroupAgentRuntimeSpec,
    group_agent_backoff_snapshot,
    record_group_agent_attempt,
    source_cluster_store,
)
from backend.modules.platform.evidence.public import SourceFileReadError
from backend.modules.platform.source_ingress.public import MailRecord, mail_store


# 邮件 agent 待消费队列取的状态；计数与取队列共用这一份。
MAIL_AGENT_QUEUE_STATUSES = ("not_run", "failed", "retry_pending")
RECOVERABLE_MAIL_CLUSTER_STATUSES = {
    "review_pending",
    "completed_with_quarantine",
    "quarantined",
    "promotion_quarantined",
}
_consumer_lock = asyncio.Lock()
logger = logging.getLogger(__name__)
class MailSemanticAgentError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        category: str,
        message_id: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.message_id = message_id
        self.retryable = retryable


async def build_mail_source_manifest(
    db: AsyncSession,
    *,
    message: MailRecord,
) -> SourceManifestV1:
    try:
        return await build_mail_evidence_manifest(
            message=message,
            agent_name=require_mail_channel_profile().semantic_role,
            scope=f"{require_mail_channel_profile().source_scope_prefix}:{message.id}",
            direction=mail_direction(message),
        )
    except SourceFileReadError as exc:
        raise MailSemanticAgentError(str(exc), category="source_manifest", retryable=False) from exc


async def count_pending_mail_agent_messages(db: AsyncSession) -> int:
    """客户邮件里还等邮件 agent 处理的条数（与取队列同一状态口径）。"""

    return sum(
        1 for mail in await mail_store.list_mails(with_body=False, agent_statuses=MAIL_AGENT_QUEUE_STATUSES)
        if mail.customer_key == require_mail_channel_profile().customer_key
        and mail.workflow_key == require_mail_channel_profile().workflow_key
        and mail.agent_status in MAIL_AGENT_QUEUE_STATUSES
    )


async def _pending_messages(
    db: AsyncSession,
    *,
    limit: int,
    message_ids: list[int] | None,
) -> list[MailRecord]:
    if message_ids is None:
        now = utc_now()
        # 租约过期的在跑批次、到点的等重试批次里的邮件（批次在 ERPNext：按助手和状态取，时刻在这里核）。
        expired_clusters = []
        for cluster in await source_cluster_store.list_clusters(
                agent_name=require_mail_channel_profile().semantic_role, statuses=("running", "retry_pending"), blobs=()):
            due_at = cluster.lease_expires_at if cluster.status == "running" else cluster.next_retry_at
            if due_at is None or due_at <= now:
                expired_clusters.append(cluster.id)
        expired_source_message_ids = [
            int(member.source_id) for member in await source_cluster_store.list_members(
                cluster_ids=expired_clusters, source_kind="mail") if str(member.source_id).isdigit()
        ]

        def wanted(mail: MailRecord) -> bool:
            return mail.agent_status in MAIL_AGENT_QUEUE_STATUSES or int(mail.id) in expired_source_message_ids
    else:
        requested = {int(value) for value in message_ids}

        def wanted(mail: MailRecord) -> bool:
            return int(mail.id) in requested
    if message_ids is None:
        candidates = {mail.id: mail for mail in await mail_store.list_mails(
            with_body=False, agent_statuses=MAIL_AGENT_QUEUE_STATUSES)}
        candidates.update(await mail_store.get_mails(expired_source_message_ids, with_body=False))
    else:
        candidates = await mail_store.get_mails(requested, with_body=False)
    selected = sorted(
        (
            mail for mail in candidates.values()
            if mail.customer_key == require_mail_channel_profile().customer_key
            and mail.workflow_key == require_mail_channel_profile().workflow_key
            and wanted(mail)
        ),
        key=mail_received_order,
    )[: max(1, min(int(limit), 100))]
    found = await mail_store.get_mails(mail.id for mail in selected)
    rows = [found[mail.id] for mail in selected if mail.id in found]
    admitted: list[MailRecord] = []
    for message in rows:
        before = {name: getattr(message, name) for name in _ADMISSION_FIELDS}
        admission = apply_outgoing_mail_admission(message)
        if any(getattr(message, name) != value for name, value in before.items()):
            await mail_store.save_mail(message, *_ADMISSION_FIELDS)
        if admission == "outgoing_non_invoice":
            continue
        admitted.append(message)
    return admitted


# 我方发出邮件的准入会改的栏（改了才写回邮件口）。
_ADMISSION_FIELDS = (
    "status", "agent_status", "agent_classification", "agent_summary", "agent_suggestion_json",
    "review_status", "review_reason", "action_hint",
)


async def _prepare_mail_source_cluster_recovery(
    db: AsyncSession,
    *,
    message: MailRecord,
) -> dict[str, Any] | None:
    """Validate one persisted Mail cluster before creating a new execution.

    Mail processes one message per SourceCluster.  The stored member and the
    freshly rebuilt manifest must still describe that exact immutable mail.
    Later thread context or parser-only changes start a fresh complete cluster;
    changed original mail or attachments fail closed before any Owner is invoked.
    """

    source_ref = f"mail:{int(message.id)}"
    history = await source_cluster_store.source_history(
        source_refs=[source_ref], agent_name=require_mail_channel_profile().semantic_role, blobs=source_cluster_store.BLOB_FIELDS,
        members=True)
    cluster = history[0][1] if history else None
    if (
        cluster is None
        or cluster.status not in RECOVERABLE_MAIL_CLUSTER_STATUSES
    ):
        return None
    if int(cluster.expected_source_count or 0) != 1:
        raise ValueError("mail source cluster must contain exactly one source")

    members = cluster.members
    if len(members) != 1 or int(members[0].ordinal) != 0:
        raise ValueError("mail source cluster member set is incomplete")
    member = members[0]
    raw_message_id = str(member.source_id or "")
    if (
        member.source_kind != "mail"
        or not raw_message_id.isdigit()
        or str(member.source_ref) != f"mail:{raw_message_id}"
    ):
        raise ValueError("mail source cluster member identity is invalid")

    message_id = int(raw_message_id)
    if (
        message_id != int(message.id)
        or message.customer_key != require_mail_channel_profile().customer_key
        or message.workflow_key != require_mail_channel_profile().workflow_key
    ):
        raise ValueError("mail source cluster message is unavailable")

    manifest = await build_mail_source_manifest(db, message=message)
    if (
        manifest.agent_name != cluster.agent_name
        or manifest.business_date != cluster.business_date
        or manifest.scope != cluster.source_scope
        or manifest.manifest_hash != cluster.manifest_hash
        or list(manifest.source_refs) != [str(member.source_ref)]
        or len(manifest.parts) != int(cluster.expected_part_count or 0)
        or manifest.source_sha256(str(member.source_ref))
        != str(member.source_sha256)
    ):
        stored_manifest = json.loads(cluster.manifest_json or "{}")
        current_manifest = manifest.to_persisted_payload()

        def current_mail_identity(snapshot: dict[str, Any]) -> str | None:
            sources = snapshot.get("sources") or []
            if len(sources) != 1 or sources[0].get("source_ref") != source_ref:
                return None
            raw_parts = []
            has_body = False
            for part in snapshot.get("parts") or []:
                role = str(part.get("role") or "")
                is_body = role in {"current:body_text", "current:body_html"} or (
                    role.startswith("current:") and role.endswith(":raw_html_audit")
                )
                if is_body or role in {"current_subject", "current_direction"} or part.get("kind") in {"image", "attachment"}:
                    has_body = has_body or is_body
                    identity = {key: part.get(key) for key in (
                        "source_ref", "kind", "role", "sha256", "size_bytes", "mime_type", "status", "text",
                    )}
                    if part.get("kind") in {"attachment", "image"}:
                        metadata = part.get("metadata") or {}
                        ref = metadata.get("attachment_ref")
                        if (ref and ref == f"mail-attachment:{metadata.get('attachment_id')}"
                                and role in {ref, "source_attachment", "source_image"}):
                            # 图片和普通文件都是原信的这一份附件；旧 reader 曾把媒体分类写进角色。
                            identity.update(kind="attachment", role=ref)
                    raw_parts.append(identity)
            if not has_body:
                return None
            return stable_json({
                "source": {key: value for key, value in sources[0].items() if key not in {"part_refs", "ordinal"}},
                "raw_parts": raw_parts,
            })

        stored_identity = current_mail_identity(stored_manifest)
        if (
            stored_manifest.get("manifest_hash") == cluster.manifest_hash
            and (stored_manifest.get("source_hashes") or {}).get(source_ref) == member.source_sha256
            and len(stored_manifest.get("parts") or []) == cluster.expected_part_count
            and stored_identity is not None
            and stored_identity == current_mail_identity(current_manifest)
        ):
            # The original mail is unchanged, but later replies or a parser
            # update changed its context. Register the new complete manifest;
            # do not resume/reuse the old cluster's observations or coverage.
            return None
        raise ValueError("current Mail source does not match persisted cluster")

    return {
        "source_cluster_row_id": int(cluster.id),
        "cluster_id": str(cluster.cluster_id),
        "manifest_hash": str(cluster.manifest_hash),
        "message_ids": [message_id],
        "recovery_execution_id": uuid4().hex,
        "persistent_cluster_completeness_proven": True,
    }


def _reused_mail_inference(
    claim: SourceClusterClaim,
    *,
    model: str,
    expected_part_refs: tuple[str, ...],
    source_cluster_recovery: dict[str, Any] | None,
):
    if source_cluster_recovery is not None:
        return None
    return reused_inference_result(
        claim,
        model=model,
        expected_part_refs=expected_part_refs,
    )


async def _reactivate_quarantined_mail_for_new_code(
    db: AsyncSession,
) -> None:
    rows = [
        mail for mail in await mail_store.list_mails(with_body=False, read_states=["semantic_quarantined"])
        if mail.customer_key == require_mail_channel_profile().customer_key
        and mail.workflow_key == require_mail_channel_profile().workflow_key
        and mail.agent_status == "semantic_quarantined"
    ]
    sdk = semantic_sdk_runtime()
    refs = tuple(f"mail:{row.id}" for row in rows)
    due = await sdk.quarantined_sources_due_for_registered_executor(
        db, agent_name=require_mail_channel_profile().semantic_role, source_refs=refs,
        sdk_fingerprint=simple_reader_runtime().simple_reader_fingerprint(require_mail_channel_profile().semantic_role),
    )
    for row in rows:
        if f"mail:{row.id}" in due:
            await mail_store.update_mail(
                row.id, agent_status="retry_pending", agent_summary="semantic_reactivated_for_code_change",
            )


def _fingerprint(category: str, reason: str, message_id: int) -> str:
    return hashlib.sha256(
        stable_json(
            {
                "category": category,
                "reason": reason,
                "message_id": message_id,
            }
        ).encode("utf-8")
    ).hexdigest()


def _outgoing_invoice_owner_failure(
    *,
    message_id: int,
    source_admission: str,
    executions: Any,
    technical_failures: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if source_admission != "outgoing_invoice":
        return None
    source_ref = f"mail:{message_id}"
    # 写进去并回读了，或负责方预览确认这张票已在账上（同一封邮件重读）：都算办完。
    if any(
        item.readback is not None
        and (item.action == "write" or item.preview.status == "duplicate")
        for item in executions
    ):
        return None
    if any(
        source_ref in {str(value) for value in item.get("source_refs") or []}
        for item in technical_failures
    ):
        return None
    return {
        "category": OUTGOING_INVOICE_OWNER_NOT_APPLIED,
        "reason": "formal outgoing invoice did not complete Owner write and readback",
        "source_refs": [source_ref],
        "retryable": False,
        "failure_fingerprint": _fingerprint(
            OUTGOING_INVOICE_OWNER_NOT_APPLIED,
            "owner_write_readback_missing",
            message_id,
        ),
    }


async def _mark_mail_owner_promotion_failures(
    db: AsyncSession,
    *,
    failures: tuple[dict[str, Any], ...],
) -> None:
    for failure in failures:
        retryable = bool(failure.get("retryable"))
        for source_ref in failure.get("source_refs") or []:
            prefix, separator, raw_id = str(source_ref).partition(":")
            if prefix != "mail" or separator != ":" or not raw_id.isdigit():
                continue
            # 只写邮件口。
            if await mail_store.get_mail(int(raw_id), with_body=False) is None:
                continue
            if retryable:
                await mail_store.update_mail(int(raw_id), agent_summary="owner_promotion_retry_pending")
            else:
                await mail_store.update_mail(
                    int(raw_id), agent_status="semantic_quarantined", agent_summary="owner_promotion_quarantined",
                )


async def mail_reader_knowledge(db, manifest, message_id):
    return with_clarifications(
        read_semantic_knowledge(manifest=manifest),
        await mail_owner_hints(db, message_id=message_id),
    )


class _MailPreparation:
    def __init__(self, *, db, message_id, config, sdk_settings, manifest=None, windows=(),
                 use_sdk=False, knowledge=None, source_cluster_recovery=None):
        self.db, self.message_id, self.config = db, message_id, config
        self.sdk_settings, self.manifest, self.windows = sdk_settings, manifest, windows
        self.use_sdk, self.knowledge = use_sdk, knowledge
        self.source_cluster_recovery = source_cluster_recovery
        self.source_catalog = source_catalog_from_manifest(manifest) if manifest is not None else {}

    def reuse(self, claim, manifest):
        inference = _reused_mail_inference(claim, model=self.config.primary_model,
            expected_part_refs=manifest.part_refs, source_cluster_recovery=self.source_cluster_recovery)
        return InferenceCheckpoint(inference, {}) if inference is not None else None

    async def read_context(self, manifest):
        if not self.use_sdk:
            raise SemanticInferenceError("legacy_semantic_executor_retired",
                category="runtime_configuration", retryable=False, source_refs=manifest.source_refs)
        return None

    async def infer(self, manifest, context):
        inference = await simple_reader_runtime().run_simple_reader(
            sdk_settings=self.sdk_settings,
            db=self.db, manifest=manifest, windows=self.windows, model_config=self.config,
            request_id=f"mail-semantic-{self.message_id}", prior_context=None,
            source_kind="mail", knowledge=self.knowledge, check_candidates=self.check_candidates)
        return InferenceCheckpoint(inference, {}, inference.model_call_count)

    async def check_candidates(self, semantic_payload, tool_bundle):
        """读单交单时按下面 compile 同一套步骤试整理，返回整理不过的候选（#3668）。只给读单退回模型改用。"""
        from copy import deepcopy
        catalog = deepcopy(self.source_catalog)
        try:
            context = await close_deterministic_business_context(
                self.db, agent_name=require_mail_channel_profile().semantic_role,
                semantic_payload=semantic_payload, source_catalog=catalog, source_scope="mail")
        finally:
            await self.db.rollback()  # 不占着读事务等模型
        base = merge_deterministic_context_results(
            DeterministicContextResult(tool_bundle=tool_bundle, failures=(), context_call_count=0), context)
        after_context = normalize_mail_candidate_uncertainties_after_context(
            semantic_payload, tool_bundle=base.tool_bundle, source_catalog=catalog)
        compiled = compile_semantic_candidate_payload(
            agent_name=require_mail_channel_profile().semantic_role, semantic_payload=after_context,
            source_catalog=catalog, tool_bundle=base.tool_bundle)
        # 编译过了的再按负责方预览只预览一遍，读法类错因一并退回模型（#3992）。
        owner_failures = await simple_reader_runtime().owner_preview_feedback(self.db, compiled.compiled)
        return [*(SemanticCandidateFailure(candidate_ref=ref, source_refs=failure.source_refs, category=failure.category,
                                           reason=failure.reason, retryable=failure.retryable)
                  for failure in context.failures for ref in failure.candidate_refs), *compiled.failures, *owner_failures]

    def sanitize(self, checkpoint, manifest):
        inference = checkpoint.value
        checkpoint.updates = {
            "inference_model": inference.model,
            "inference_runtime_version": inference.runtime_version,
            "semantic_candidates": inference.semantic_candidates,
            "processed_part_refs": list(inference.processed_part_refs),
            "window_results": list(inference.window_results),
            "stage_results": list(inference.stage_results),
            "inference_failures": list(inference.technical_failures),
            "inference_tool_trace": inference.tool_bundle,
        }
        return checkpoint

    async def compile(self, checkpoint, *, visual=None):
        db, config = self.db, self.config
        manifest, source_catalog = self.manifest, self.source_catalog
        message_id = self.message_id
        inference = checkpoint.value
        if visual is None:
            deterministic_context = await close_deterministic_business_context(
                db,
                agent_name=require_mail_channel_profile().semantic_role,
                semantic_payload=inference.semantic_candidates,
                source_catalog=source_catalog,
                source_scope="mail",
            )
            await db.rollback()
            base_context = merge_deterministic_context_results(
                DeterministicContextResult(
                    tool_bundle=inference.tool_bundle,
                    failures=(),
                    context_call_count=0,
                ),
                deterministic_context,
            )
            semantic_candidates_after_context = (
                normalize_mail_candidate_uncertainties_after_context(
                    inference.semantic_candidates,
                    tool_bundle=base_context.tool_bundle,
                    source_catalog=source_catalog,
                )
            )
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
                agent_name=require_mail_channel_profile().semantic_role,
                semantic_payload=semantic_candidates_after_context,
                source_catalog=source_catalog,
                tool_bundle=base_context.tool_bundle,
            )
            self.initial = SimpleNamespace(base_context=base_context,
                semantic_candidates_after_context=semantic_candidates_after_context,
                deterministic_context_failures=deterministic_context_failures)
            if inference.runtime_version != simple_reader_runtime().SIMPLE_READER_VERSION and semantic_candidates_after_context.get("candidates"):
                fingerprints = visual_candidate_fingerprints(
                    initial_compile.compiled,
                    source_hashes={ref: manifest.source_sha256(ref) for ref in manifest.source_refs},
                    semantic_payload=semantic_candidates_after_context,
                )
                return PreparedBatch(self.initial, fingerprints)
        base_context = self.initial.base_context
        semantic_candidates_after_context = self.initial.semantic_candidates_after_context
        deterministic_context_failures = self.initial.deterministic_context_failures
        if visual is None:
            # 简单读法不盲看：整理按“没有盲看结果”走，负责方预览照旧。
            visual_payload, visual = None, simple_reader_runtime().unperformed_visual_result()
        else:
            visual_payload, visual = visual
        visual_context = (
            await close_visual_deterministic_business_context(
                db,
                agent_name=require_mail_channel_profile().semantic_role,
                semantic_payload=semantic_candidates_after_context,
                source_catalog=source_catalog,
                source_scope="mail",
                visual_verification=visual_payload,
            )
        )
        await db.rollback()
        merged_context = (
            merge_deterministic_context_results(
                base_context,
                visual_context,
            )
            if visual_context.tool_bundle is not None
            else DeterministicContextResult(
                tool_bundle=base_context.tool_bundle,
                failures=tuple(
                    [*base_context.failures, *visual_context.failures]
                ),
                context_call_count=(
                    base_context.context_call_count
                    + visual_context.context_call_count
                ),
            )
        )
        visual_context_failed_candidate_refs = {
            candidate_ref
            for failure in visual_context.failures
            for candidate_ref in failure.candidate_refs
        }
        semantic_candidates_for_final_compile = {
            **semantic_candidates_after_context,
            "candidates": [
                candidate
                for candidate in semantic_candidates_after_context.get(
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
            agent_name=require_mail_channel_profile().semantic_role,
            semantic_payload=semantic_candidates_for_final_compile,
            source_catalog=source_catalog,
            tool_bundle=merged_context.tool_bundle,
            visual_verification=visual_payload,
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
        combined_usage = {
            "input_tokens": int(inference.usage.get("input_tokens") or 0)
            + int(visual.usage.get("input_tokens") or 0),
            "output_tokens": int(inference.usage.get("output_tokens") or 0)
            + int(visual.usage.get("output_tokens") or 0),
            "cached_tokens": int(inference.usage.get("cached_tokens") or 0)
            + int(visual.usage.get("cached_tokens") or 0),
            "visual_call_count": visual.model_call_count,
        }
        return PreparedBatch(SimpleNamespace(inference=inference, visual=visual,
            visual_payload=visual_payload, merged_context=merged_context, final_compile=final_compile,
            semantic_candidates_for_final_compile=semantic_candidates_for_final_compile,
            compile_failures=compile_failures, runnable_compiled=runnable_compiled, combined_usage=combined_usage))


class _MailConsumer:
    def __init__(self, db, *, preparation, message_id=None, customer_key="", workflow_key="", source_admission=None):
        self.db, self.preparation, self.message_id = db, preparation, message_id
        self.customer_key, self.workflow_key = customer_key, workflow_key
        self.source_admission, self.started_at = source_admission, utc_now()
        self.technical_failures = []
        # 邮件口的写入（改状态、记读单评论）等老库那边提交以后再写，写不进去原样往上抛。
        self._mail_writes = []

    async def flush_mail_writes(self):
        writes, self._mail_writes = self._mail_writes, []
        for write in writes:
            await write()

    def _record_mail_run(self, *, status, model, input_json=None, output_json=None, error=None, **changes):
        message_id, started_at = self.message_id, self.started_at
        completed_at = utc_now()

        async def write():
            mail = await mail_store.get_mail(message_id, with_body=False)
            if mail is None:
                return
            if changes:
                mail = await mail_store.update_mail(message_id, **changes)
            await mail_store.comment_on_mail(
                mail, mail_store.RUN_TAG, f"读单{status}：{SEMANTIC_RUNTIME_VERSION}，模型 {model or '-'}",
                runner=SEMANTIC_RUNTIME_VERSION, backend="cliproxyapi", model=model, status=status,
                input_json=input_json, output_json=output_json, error=error,
                started_at=started_at.isoformat() if started_at else None, completed_at=completed_at.isoformat(),
            )

        self._mail_writes.append(write)

    async def existing(self, manifest):
        return None

    async def admitted(self, manifest, claim):
        self.claim = claim

    async def consume(self, prepared, claim):
        db, manifest = self.db, self.preparation.manifest
        message_id, source_admission = self.message_id, self.source_admission
        windows, use_sdk = self.preparation.windows, self.preparation.use_sdk
        inference, visual = prepared.value.inference, prepared.value.visual
        visual_payload, merged_context = prepared.value.visual_payload, prepared.value.merged_context
        final_compile = prepared.value.final_compile
        semantic_candidates_for_final_compile = prepared.value.semantic_candidates_for_final_compile
        compile_failures, runnable_compiled = prepared.value.compile_failures, prepared.value.runnable_compiled
        combined_usage = prepared.value.combined_usage
        coordinated = await execute_semantic_business_agent_batch(
            db,
            compiled=runnable_compiled,
            semantic_payload=semantic_candidates_for_final_compile,
            tool_bundle=merged_context.tool_bundle,
            model=inference.model,
            usage=combined_usage,
            model_call_count=inference.model_call_count,
            context_call_count=(
                inference.context_call_count
                + merged_context.context_call_count
            ),
        )
        inference_failures = [
            {
                **dict(item),
                "category": str(
                    item.get("category") or "semantic_window"
                ),
                "reason": str(
                    item.get("reason")
                    or "semantic_window_technical_failure"
                ),
                "source_refs": [
                    str(source_ref)
                    for source_ref in item.get("source_refs") or []
                ],
                "retryable": bool(item.get("retryable")),
                "failure_fingerprint": _fingerprint(
                    str(item.get("category") or "semantic_window"),
                    str(
                        item.get("reason")
                        or "semantic_window_technical_failure"
                    ),
                    message_id,
                ),
            }
            for item in inference.technical_failures
        ]
        visual_failures = [
            {
                **dict(item),
                "category": str(
                    item.get("category")
                    or "blind_visual_verification"
                ),
                "reason": str(
                    item.get("reason")
                    or "blind_visual_verification_failed"
                ),
                "source_refs": [
                    str(source_ref)
                    for source_ref in item.get("source_refs") or []
                ],
                "retryable": bool(item.get("retryable")),
                "failure_fingerprint": _fingerprint(
                    str(
                        item.get("category")
                        or "blind_visual_verification"
                    ),
                    str(
                        item.get("reason")
                        or "blind_visual_verification_failed"
                    ),
                    message_id,
                ),
            }
            for item in visual.technical_failures
        ]
        technical_failures = inference_failures + visual_failures + [
            {
                "category": item.category,
                "reason": item.reason,
                "source_refs": list(item.source_refs),
                "retryable": item.retryable,
                "failure_fingerprint": _fingerprint(
                    item.category,
                    item.reason,
                    message_id,
                ),
                **(
                    {"detail": item.detail}
                    if getattr(item, "detail", None)
                    else {}
                ),
            }
            for item in (*compile_failures, *coordinated.failures)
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
            reason = "semantic_source_observed_without_compiled_candidate"
            technical_failures.append(
                {
                    "category": "source_coverage_uncompiled",
                    "reason": reason,
                    "source_refs": [source_ref],
                    "retryable": False,
                    "failure_fingerprint": _fingerprint(
                        "source_coverage_uncompiled",
                        reason,
                        message_id,
                    ),
                }
            )
        review_refs = {
            source_ref
            for item in coordinated.executions
            if item.action == "review"
            for source_ref in item.candidate.source_refs
        }
        invoice_owner_failure = _outgoing_invoice_owner_failure(
            message_id=message_id,
            source_admission=source_admission,
            executions=coordinated.executions,
            technical_failures=technical_failures,
        )
        if invoice_owner_failure is not None:
            technical_failures.append(invoice_owner_failure)
        output = {
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "message_id": message_id,
            "manifest_hash": manifest.manifest_hash,
            "source_cluster_id": claim.cluster_row_id,
            "stage_reuse": {
                "mode": getattr(claim, "reuse_mode", "full_inference"),
                "source_cluster_id": getattr(
                    claim, "reuse_source_cluster_id", None
                ),
            },
            "inference_model": inference.model,
            "inference_runtime_version": inference.runtime_version,
            "stage_results": list(inference.stage_results),
            "inference_failures": list(inference.technical_failures),
            "window_count": len(windows),
            "semantic_candidates": inference.semantic_candidates,
            "tool_bundle": merged_context.tool_bundle,
            "visual_verification": visual_payload,
            "executions": [
                {
                    "decision_id": item.decision_id,
                    "record_type": item.candidate.record_type,
                    "source_refs": list(item.candidate.source_refs),
                    "action": item.action,
                    "decision_state": item.decision_state,
                    "readback": item.readback,
                }
                for item in coordinated.executions
            ],
            "technical_failures": technical_failures,
            "source_retry_refs": [],
            "source_quarantined_refs": [],
            "usage": combined_usage,
            "model_call_count": inference.model_call_count,
            "context_call_count": (
                inference.context_call_count
                + merged_context.context_call_count
            ),
            "visual_call_count": visual.model_call_count,
            "processed_part_refs": list(inference.processed_part_refs),
            "window_results": list(inference.window_results),
        }
        if use_sdk:
            output["inference_tool_trace"] = inference.tool_bundle
        self.presentation_source_ids = coordinated.presentation_source_ids
        return PendingSourceCommit(SourceCoverageOutcome(inference.semantic_candidates,
            inference.processed_part_refs, tuple(technical_failures), tuple(review_refs)), output)

    async def project_pending(self, pending):
        message_id = self.message_id
        manifest, output = self.preparation.manifest, pending.output
        inference_model = output["inference_model"]
        combined_usage = output["usage"]
        technical_failures = [
            dict(item)
            for item in output.get("technical_failures") or []
            if isinstance(item, dict)
        ]
        retry_refs = {
            str(source_ref)
            for item in technical_failures
            if bool(item.get("retryable"))
            for source_ref in item.get("source_refs") or []
        }
        quarantined_refs = {
            str(source_ref)
            for item in technical_failures
            if not bool(item.get("retryable"))
            for source_ref in item.get("source_refs") or []
        }
        status = (
            "success"
            if not retry_refs and not quarantined_refs
            else "partial"
        )
        changes = {}
        if retry_refs:
            changes = {"agent_status": "retry_pending", "agent_summary": "semantic_technical_retry"}
        elif quarantined_refs:
            changes = {"agent_status": "semantic_quarantined", "agent_summary": "semantic_deterministic_quarantine"}
        self._record_mail_run(status=status, model=inference_model, input_json=stable_json(manifest.to_payload()),
                              output_json=stable_json(output), **changes)
        result = {
            "message_id": message_id,
            "status": status,
            "executions": output["executions"],
            "stage_results": output["stage_results"],
            "usage": combined_usage,
            "source_retry_refs": sorted(retry_refs),
            "source_quarantined_refs": sorted(quarantined_refs),
        }
        pending.value = result
        self.technical_failures = technical_failures

    async def after_commit(self, pending):
        await self.flush_mail_writes()
        await refresh_promotion_presentations_after_commit(self.db, source_ids=self.presentation_source_ids)
        await refresh_mail_presentation_safely(self.db, message_id=self.message_id)

    async def project_failure(self, failure):
        if self.claim.promotion_only:
            async def write():
                await _mark_mail_owner_promotion_failures(self.db, failures=(failure,))

            self._mail_writes.append(write)
            return
        await self.project_preclaim_failure(failure)

    async def project_preclaim_failure(self, failure):
        message_id = self.message_id
        manifest, config = self.preparation.manifest, self.preparation.config
        self._record_mail_run(
            status="failed",
            model=config.primary_model,
            input_json=(
                stable_json(manifest.to_payload())
                if manifest is not None
                else None
            ),
            error=stable_json(failure)[:4_000],
            agent_status=(
                "retry_pending"
                if failure["retryable"]
                else "semantic_quarantined"
            ),
            agent_summary=(
                f"technical_retry:{failure['category']}"
                if failure["retryable"]
                else f"technical_quarantine:{failure['category']}"
            ),
        )

    async def resume_persisted_effects(self, claim):
        promotion = await promote_source_cluster_owner_effects(self.db, claim=claim)
        await _mark_mail_owner_promotion_failures(self.db, failures=promotion.failures)
        await refresh_promotion_presentations_after_commit(self.db, source_ids=promotion.presentation_source_ids)
        # Owner 补跑可能刚把退货案/拒收挂到这封邮件，卡片要按写入后的正式事实重算。
        await refresh_mail_presentation_safely(self.db, message_id=self.message_id)
        self.technical_failures = list(promotion.failures)
        return {"message_id": self.message_id,
            "status": "owner_promoted" if not promotion.failures else "owner_promotion_partial",
            "source_cluster_id": claim.cluster_row_id, "source_cluster_status": promotion.source_cluster_status,
            "executions": list(promotion.execution_replacements.values()), "model_call_count": 0,
            "technical_failures": list(promotion.failures)}


async def run_mail_agent_once(
    db: AsyncSession, *, limit: int = 50, message_ids: list[int] | None = None,
    agents_sdk: Any | None = None,
) -> dict[str, Any]:
    """Process each selected mail through the shared source lifecycle."""
    require_mail_channel_profile().require_enabled()
    sdk = semantic_sdk_runtime()
    if agents_sdk is not None:
        sdk.validate_semantic_sdk_settings(agents_sdk)
    results, failures, source_cluster_recoveries = [], [], []
    explicit_source_recovery = message_ids is not None
    await supersede_stale_unfinished_source_clusters(db,
        agent_name=require_mail_channel_profile().semantic_role,
        additional_inference_fingerprints=(simple_reader_runtime().simple_reader_fingerprint(require_mail_channel_profile().semantic_role),))
    timeout = float(require_mail_channel_profile().agent_timeout_seconds())
    if message_ids is None:
        await _reactivate_quarantined_mail_for_new_code(db)
        for _promotion_index in range(100):
            claim = await claim_next_source_cluster_promotion(db, agent_name=require_mail_channel_profile().semantic_role)
            if claim is None:
                break
            preparation = _MailPreparation(db=db, message_id=None, config=None, sdk_settings=agents_sdk)
            consumer = _MailConsumer(db, preparation=preparation)
            run = await run_source_lifecycle(manifest=None, identity=None, claim=claim,
                store=SqlAlchemySourceSession(db, timeout), preparation=preparation, consumer=consumer)
            await consumer.flush_mail_writes()
            if run.error is not None:
                failures.append(run.failure)
                results.append({"message_id": None, "status": "owner_promotion_failed",
                    "source_cluster_id": claim.cluster_row_id, "failure": run.failure})
            else:
                results.append(run.value)
                failures.extend(consumer.technical_failures)
    messages = await _pending_messages(db, limit=limit, message_ids=message_ids)
    # Freeze the whole selection before any sibling rollback expires ORM rows.
    selected = [(int(message.id), mail_source_admission(message),
                 str(message.customer_key or ""), str(message.workflow_key or "")) for message in messages]
    config = require_mail_channel_profile().model_config()
    for message_id, source_admission, customer_key, workflow_key in selected:
        preparation = _MailPreparation(db=db, message_id=message_id, config=config, sdk_settings=agents_sdk)
        consumer = _MailConsumer(db, preparation=preparation, message_id=message_id,
            source_admission=source_admission, customer_key=customer_key, workflow_key=workflow_key)
        try:
            message = await mail_store.get_mail(message_id)
            manifest = await build_mail_source_manifest(db, message=message)
            preparation.manifest = manifest
            preparation.source_catalog = source_catalog_from_manifest(manifest)
            recovery = (await _prepare_mail_source_cluster_recovery(db, message=message)
                        if explicit_source_recovery else None)
            if recovery is not None:
                source_cluster_recoveries.append(recovery)
            preparation.source_cluster_recovery = recovery
            preparation.windows = plan_source_windows(manifest, max_text_chars=BUSINESS_BURST_WINDOW_TEXT_CHARS)
            sdk_fingerprint = simple_reader_runtime().simple_reader_fingerprint(require_mail_channel_profile().semantic_role)
            executor = await sdk.resolve_source_executor(db, agent_name=require_mail_channel_profile().semantic_role,
                source_refs=manifest.source_refs, sdk_fingerprint=sdk_fingerprint,
                enabled_for_new_sources=True)
            preparation.use_sdk = executor.use_sdk
            # 值班台带提示重做记过的提示，当成这封邮件的澄清（同微信）；提示一变执行身份就变。
            knowledge = (await mail_reader_knowledge(db, manifest, message_id)
                         if executor.use_sdk else None)
            preparation.knowledge = knowledge
            fingerprints = installed_agent_host().fingerprints
            identity = ExecutionIdentity(fingerprints.runtime, executor.inference_fingerprint,
                fingerprints.visual, fingerprints.deterministic, semantic_runtime_code_version(),
                executor.registered_kind,
                knowledge.digest if knowledge is not None and knowledge.clarifications
                else None,
                str(recovery["recovery_execution_id"]) if recovery is not None else None,
                executor.sdk_continuation_fingerprint)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await db.rollback()
            failure = preparation.failure(exc, preparation.manifest)
            claim_lost = isinstance(exc, SourceClusterStateError) and str(exc).startswith("source_cluster_claim_lost:")
            if not claim_lost:
                failure = source_cluster_failure_with_retry_policy(failure, attempt_count=1)
                await consumer.project_preclaim_failure(failure)
                await consumer.flush_mail_writes()
                await refresh_mail_presentation_safely(db, message_id=message_id)
            failures.append(failure)
            results.append({"message_id": message_id, "status": "claim_lost" if claim_lost else "failed", "failure": failure})
            continue
        run = await run_source_lifecycle(manifest=manifest, identity=identity,
            store=SqlAlchemySourceSession(db, timeout), preparation=preparation, consumer=consumer)
        if run.error is not None:
            claim_lost = isinstance(run.error, SourceClusterStateError) and str(run.error).startswith("source_cluster_claim_lost:")
            if run.claim is None and not claim_lost:
                run.failure = source_cluster_failure_with_retry_policy(run.failure, attempt_count=1)
                await consumer.project_preclaim_failure(run.failure)
            await consumer.flush_mail_writes()
            failures.append(run.failure)
            results.append({"message_id": message_id, "status": "claim_lost" if claim_lost else "failed", "failure": run.failure})
            if not claim_lost:
                await refresh_mail_presentation_safely(db, message_id=message_id)
        elif run.value is not None:
            results.append(run.value)
            failures.extend(consumer.technical_failures)
        else:
            claim = run.claim
            failure = claim.technical_failure
            results.append({"message_id": message_id,
                "status": "technical_quarantined" if failure is not None else "skipped",
                "source_cluster_id": claim.cluster_row_id, "source_cluster_status": claim.status,
                "skip_reason": claim.reason, "executions": [], "model_call_count": 0,
                "technical_failures": [dict(failure)] if failure is not None else []})
            if failure is not None:
                failures.append(dict(failure))
                if await mail_store.get_mail(message_id, with_body=False) is not None:
                    await mail_store.update_mail(
                        message_id, agent_status="semantic_quarantined",
                        agent_summary="technical_quarantine:model_retry_exhausted",
                    )
                await refresh_mail_presentation_safely(db, message_id=message_id)
    invoice_archive = None
    if message_ids is None:
        invoice_archive = await require_mail_channel_profile().sync_applied_invoices(db)
    return {
        "invoice_archive": invoice_archive,
        "status": "ok" if not failures else "partial",
        "runtime_version": SEMANTIC_RUNTIME_VERSION,
        "processed": sum(
            item["status"] in {"success", "owner_promoted"}
            for item in results
        ),
        "attempted": len(results),
        "failures": failures,
        "stage_warnings": [
            stage for result in results for stage in result.get("stage_results", [])
            if stage.get("status") == "failed" and not stage.get("required")
        ],
        "review_count": sum(
            execution["action"] == "review"
            for result in results
            for execution in result.get("executions") or []
        ),
        "write_count": sum(
            execution["action"] == "write"
            and execution.get("readback") is not None
            for result in results
            for execution in result.get("executions") or []
        ),
        "results": results,
        "source_cluster_recoveries": source_cluster_recoveries,
    }


async def mail_agent_consumer_loop(
    interval_seconds: int | None = None,
) -> None:
    require_mail_channel_profile().require_enabled()
    log_business_agent_semantic_fingerprints(role="mail", logger=logger)
    interval = max(
        30,
        int(
            interval_seconds
            or require_mail_channel_profile().consumer_interval_seconds()
        ),
    )
    spec = GroupAgentRuntimeSpec(
        name="mail", label=require_mail_channel_profile().semantic_role, owner=SEMANTIC_RUNTIME_VERSION,
        group_names=(), queue_parsed_type="mail_business_agent_semantic", pending_parse_status="retry_pending",
        consumer_interval_seconds=require_mail_channel_profile().consumer_interval_seconds(), consumer_lock=_consumer_lock,
    )
    await asyncio.sleep(40)
    from backend.modules.platform.agent_runtime.public import schedule_review_explanation_backfill
    explanation_task = None
    try:
        while True:
            explanation_task = schedule_review_explanation_backfill(explanation_task, agent_name=require_mail_channel_profile().semantic_role)
            sleep_seconds = float(interval)
            try:
                async with async_session() as db:
                    backoff = await group_agent_backoff_snapshot(
                        db=db,
                        spec=spec,
                    )
                if backoff["backoff_active"]:
                    await asyncio.sleep(
                        min(
                            float(interval),
                            max(
                                30.0,
                                float(backoff.get("retry_after_seconds") or 0.0),
                            ),
                        )
                    )
                    continue
                if _consumer_lock.locked():
                    await asyncio.sleep(min(float(interval), 30.0))
                    continue
                async with _consumer_lock:
                    async with async_session() as db:
                        await run_mail_agent_once(db, limit=50)
                    async with async_session() as db:
                        await record_group_agent_attempt(
                            db=db,
                            spec=spec,
                            error=None,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                try:
                    async with async_session() as db:
                        backoff = await record_group_agent_attempt(
                            db=db,
                            spec=spec,
                            error=exc,
                        )
                    sleep_seconds = min(
                        float(interval),
                        max(
                            30.0,
                            float(backoff.get("retry_after_seconds") or 0.0),
                        ),
                    )
                except Exception:
                    sleep_seconds = min(float(interval), 30.0)
            await asyncio.sleep(sleep_seconds)
    finally:
        if explanation_task is not None:
            explanation_task.cancel()
            await asyncio.gather(explanation_task, return_exceptions=True)
