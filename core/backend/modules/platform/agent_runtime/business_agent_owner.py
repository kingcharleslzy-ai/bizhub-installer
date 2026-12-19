"""Two-phase single-owner boundary for semantic Business Agents."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, timedelta
import hashlib
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.kernel.runtime.public import DocumentKernelError
from .original_source_read import SourceMessage, load_source_message
from .public import compiler_policy
from .compiler_policy import warehouse_event_record_types
from .business_text_catalog import is_semantic_agent_of_kind
from .business_agent_typed_command_compiler import (
    OWNER_COMMAND_VERSION,
    CompiledCandidateV1,
)
from .business_agent_owner_command_v1 import (
    OwnerCommandV1,
    OwnerCommandValidationError,
)
from .business_agent_registry import (
    DECISION_VERSION,
    OWNER_PREVIEW_VERSION,
    REVIEW_RISK_DEFINITIONS,
    runtime_fingerprint,
    get_runtime_record_spec,
    review_partition_scope,
    is_owner_answerable_review_field,
    read_materialized_field_value,
    stable_json,
)
from .agent_host import get_business_write_owner, installed_agent_host
from .trade_ledger_apply_service import apply_trade_ledger_result
from .business_agent_existing_document_match import (
    CONFLICT_RISK_CODE,
    ZERO_WRITE_OUTCOMES,
    match_existing_document,
)
from .read_decision_store import DecisionRecord, get_decision, list_decisions


RETIRED_MODEL_COMMAND_KEYS = {
    "business_outcome",
    "apply_recommendation",
    "needs_human_review",
    "review_reasons",
    "hard_blocker",
    "gate_result",
    "_evidence_validation",
    "critical_reads",
    "_critical_reads",
    "context_requests",
    "candidate_records",
    "records",
    "_master_data_resolution_gate",
    "_business_agent_decision",
}


class BusinessAgentOwnerError(RuntimeError):
    pass


class BusinessAgentOwnerTechnicalError(BusinessAgentOwnerError):
    """Deterministic implementation/shape failure; never a model retry.

    Transient database contention is represented by ``OperationalError`` and
    retried around the already-compiled Owner transaction.  Recalling the
    model cannot repair an Owner contract or integration bug, so the durable
    SourceCluster must quarantine only the affected candidate until its source
    or code version changes.
    """

    category = "owner_contract_or_integration"
    retryable = False


from .prepared_owner_execution import OwnerStateChanged
from .review_reason_presentation import FORMAL_MISMATCHES_KEY


class BusinessAgentOwnerStateChanged(BusinessAgentOwnerError, OwnerStateChanged):
    def __init__(
        self,
        message: str,
        *,
        risks: tuple[dict[str, Any], ...] = (),
        rejected_preview: OwnerPreviewV1 | None = None,
    ) -> None:
        super().__init__(message)
        self.risks = risks
        self.rejected_preview = rejected_preview


@dataclass(frozen=True)
class OwnerPreviewV1:
    schema_version: str
    status: str
    normalized_command: dict[str, Any]
    formal_state_version: str
    idempotency_key: str
    risks: tuple[dict[str, Any], ...]
    expected_tables: tuple[str, ...]
    readback_plan: dict[str, Any]
    command_hash: str
    contract_fingerprint: str
    preview_token: str
    preview_result: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "normalized_command": self.normalized_command,
            "formal_state_version": self.formal_state_version,
            "idempotency_key": self.idempotency_key,
            "risks": list(self.risks),
            "expected_tables": list(self.expected_tables),
            "readback_plan": self.readback_plan,
            "command_hash": self.command_hash,
            "contract_fingerprint": self.contract_fingerprint,
            "preview_token": self.preview_token,
            "preview_result": self.preview_result,
        }


@dataclass(frozen=True)
class OwnerApplyResultV1:
    schema_version: str
    status: str
    command_hash: str
    preview_token: str
    owner_result: dict[str, Any]
    risks: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "command_hash": self.command_hash,
            "preview_token": self.preview_token,
            "owner_result": self.owner_result,
            "risks": list(self.risks),
        }


@dataclass(frozen=True)
class OwnerReadbackV1:
    schema_version: str
    status: str
    verified: bool
    command_hash: str
    expected_tables: tuple[str, ...]
    source_state: dict[str, Any]
    owner_result: dict[str, Any]
    formal_probe: dict[str, Any] | None = None
    # Failed checks as {"check", "expected", "actual"}; empty when verified.
    mismatches: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "status": self.status,
            "verified": self.verified,
            "command_hash": self.command_hash,
            "expected_tables": list(self.expected_tables),
            "source_state": self.source_state,
            "owner_result": self.owner_result,
            "formal_probe": self.formal_probe,
        }
        if self.mismatches:
            payload["mismatches"] = list(self.mismatches)
        return payload


def _hash(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def _json_diff(
    expected: Any,
    actual: Any,
    *,
    path: str = "$",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Leaf-level expected/actual differences, capped for failure logs."""

    if isinstance(expected, dict) and isinstance(actual, dict):
        diffs: list[dict[str, Any]] = []
        for key in sorted(set(expected) | set(actual), key=str):
            diffs.extend(
                _json_diff(
                    expected.get(key),
                    actual.get(key),
                    path=f"{path}.{key}",
                    limit=limit - len(diffs),
                )
            )
            if len(diffs) >= limit:
                break
        return diffs
    if (
        isinstance(expected, list)
        and isinstance(actual, list)
        and len(expected) == len(actual)
    ):
        diffs = []
        for index, (left, right) in enumerate(zip(expected, actual)):
            diffs.extend(
                _json_diff(
                    left,
                    right,
                    path=f"{path}[{index}]",
                    limit=limit - len(diffs),
                )
            )
            if len(diffs) >= limit:
                break
        return diffs
    if stable_json(expected) == stable_json(actual) or limit <= 0:
        return []
    return [{"path": path, "expected": expected, "actual": actual}]


def _retired_keys(value: Any, *, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text in RETIRED_MODEL_COMMAND_KEYS:
                hits.append(f"{path}.{key_text}")
            hits.extend(_retired_keys(item, path=f"{path}.{key_text}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            hits.extend(_retired_keys(item, path=f"{path}[{index}]"))
    return hits


def _risk(
    *,
    code: str,
    field: str | None,
    detail: str,
    source_refs: list[str],
    observed_value: Any = None,
) -> dict[str, Any]:
    definition = REVIEW_RISK_DEFINITIONS[code]
    return {
        "code": code,
        "field": field,
        "source_refs": source_refs,
        "observed_value": observed_value,
        "formal_context_summary": detail,
        "message_zh": definition["title_zh"],
        "human_action_zh": definition["human_action_zh"],
    }


def _owner_error_risk(
    detail: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...] | None = None,
    error_field: str | None = None,
    error_code: str | None = None,
    observed_value: Any = None,
    risk_code: str | None = None,
) -> dict[str, Any] | None:
    """写入程序拒绝的原因 → 审核风险：只认写入程序自己声明的 ``risk_code``（及 ``error_field``）。

    没声明原因的拒绝不按错误文字猜，交给调用方（内核转人工规则或技术隔离）。
    """
    policy = compiler_policy().owner
    detail_text = str(detail or "")
    typed_code = risk_code or (
        detail.risk_code
        if isinstance(detail, policy.TradeMasterDataError)
        else None
    )
    shape_error = installed_agent_host().contracts.owner_shape_errors.get(error_code)
    if shape_error is not None:
        typed_code, error_field, _ = shape_error
    if typed_code == "reference_ambiguous":
        typed_code = "formal_relation_ambiguous"
    if (
        typed_code is None
        or typed_code not in REVIEW_RISK_DEFINITIONS
        or (allowed_codes is not None and typed_code not in allowed_codes)
    ):
        return None
    return _risk(
        code=typed_code,
        field=error_field or getattr(detail, "field", None),
        detail=detail_text,
        source_refs=source_refs,
        observed_value=observed_value,
    )


KERNEL_REVIEW_ERROR_PREFIXES = ("document_kernel_invariant:", "review_required:")


def _kernel_review_risk(
    error: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...],
    payload: Any = None,
    record_type: str | None = None,
) -> dict[str, Any] | None:
    """单据内核拦下的写入（不变量阻断或转人工）是业务事实冲突，进复核台，不是技术故障。

    内核按单据明细行判定，复核问题落在命令的明细字段上（``entries``/``items``）。
    """

    text = str(error or "")
    prefix = next((item for item in KERNEL_REVIEW_ERROR_PREFIXES if text.startswith(item)), None)
    if prefix is None:
        return None
    codes = [code for code in text[len(prefix):].split(";") if code]
    if any(code.startswith("duplicate_") for code in codes):
        preferred = "duplicate_identity_conflict"
    elif any(code == "manual_correction_conflict" for code in codes):
        preferred = "formal_state_conflict"
    else:
        preferred = "owner_lifecycle_conflict"
    code = next(
        (
            item
            for item in (preferred, "owner_lifecycle_conflict", "formal_state_conflict")
            if item in allowed_codes and item in REVIEW_RISK_DEFINITIONS
        ),
        None,
    )
    if code is None:
        return None
    # A warehouse-event payload carries both the facts
    # collection ``items`` and its Owner-envelope mirror ``entries``; picking
    # the envelope name first made the whole semantic window fail
    # ``review_risk_field_not_owner_answerable``. The risk field must stay on
    # the record's registered facts collection; unregistered record types
    # keep the historical payload-shape fallback.
    spec = get_runtime_record_spec(str(record_type or "")) if record_type else None
    facts_root = (spec.facts_schema.get("properties") or {}) if spec is not None else None
    field = next(
        (
            key
            for key in ("entries", "items")
            if isinstance(payload, dict)
            and isinstance(payload.get(key), list)
            and (facts_root is None or key in facts_root)
        ),
        None,
    )
    return _risk(code=code, field=field, detail=text, source_refs=source_refs)


def _owner_answerable_risks(
    *,
    candidate: CompiledCandidateV1,
    command: OwnerCommandV1,
    risks: tuple[dict[str, Any], ...],
) -> tuple[dict[str, Any], ...]:
    """Every Owner preview risk lands on a field the Owner can formally answer.

    Live 2026-10-27..30 (wechat 20009/20044): host relation projection and
    Owner error mapping produced ``linked_formal_record`` / missing fields that
    the record type cannot answer, so the whole window was quarantined and the
    shipment never recorded. Such a risk moves to the record's registered facts
    collection (same rule as ``_kernel_review_risk``) or ``notes``; the
    original field stays on the risk as ``original_field`` for audit and for the
    SDK window to tell a model-written field (coached) from a host one.
    """

    payload = command.get("payload")

    def answerable(field: Any) -> bool:
        return is_owner_answerable_review_field(
            record_type=candidate.record_type,
            owner_payload=payload,
            field_path=field,
            agent_name=candidate.agent_name,
        )

    output: list[dict[str, Any]] = []
    for risk in risks:
        # A proposal missing its own required source facts is the model's
        # contract defect, isolated technically; it never becomes a question.
        if answerable(risk.get("field")) or risk.get("code") == "source_required_field_missing":
            output.append(risk)
            continue
        fallback = next(
            (
                key
                for key in ("entries", "items", "notes")
                if (key == "notes" or isinstance((payload or {}).get(key), list))
                and answerable(key)
            ),
            None,
        )
        if fallback is None:
            output.append(risk)
            continue
        output.append(
            {
                **risk,
                "field": fallback,
                "original_field": str(risk.get("field") or "").strip() or "<missing>",
            }
        )
    return tuple(output)


def _owner_error_risks(
    detail: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    policy = compiler_policy().owner
    if (
        isinstance(detail, policy.TradeMasterDataError)
        and detail.typed_risks
    ):
        output: list[dict[str, Any]] = []
        seen: set[tuple[str, str | None, str]] = set()
        for code, field, risk_detail in detail.typed_risks:
            key = (code, field, risk_detail)
            if key in seen:
                continue
            if (
                code not in REVIEW_RISK_DEFINITIONS
                or (
                    allowed_codes is not None
                    and code not in allowed_codes
                )
            ):
                return []
            seen.add(key)
            output.append(
                _risk(
                    code=code,
                    field=field,
                    detail=risk_detail,
                    source_refs=source_refs,
                )
            )
        return output
    mapped = _owner_error_risk(
        detail,
        source_refs=source_refs,
        allowed_codes=allowed_codes,
    )
    return [mapped] if mapped is not None else []


def _human_confirmed(command: dict[str, Any]) -> bool:
    """命令带人工确认（复核回答覆盖或来源更正）。"""

    evidence = command.get("evidence")
    return isinstance(evidence, dict) and any(
        isinstance(evidence.get(key), dict)
        for key in ("human_override", "source_correction")
    )


def _warehouse_event_types(_owner_policy: Any) -> frozenset[str]:
    return warehouse_event_record_types()


def _processing_chain_record_types(owner_policy: Any) -> frozenset[str]:
    if not owner_policy.provided("processing_chain_record_types"):
        return frozenset()
    return frozenset(owner_policy.processing_chain_record_types or ())


def _verified_answer_owner_confirmation(command: dict[str, Any]) -> dict[str, Any] | None:
    """Forward existing verified answer masks, never a generic human flag."""
    if not _human_confirmed(command):
        return None
    evidence = command.get("evidence") or {}
    resolution = evidence.get("answered_review_resolution") or {}
    if resolution.get("authority") != "verified_queued_human_answer" or not isinstance(resolution.get("field_updates"), dict):
        return None
    override = evidence.get("human_override") or evidence.get("source_correction") or {}
    original_hash = override.get("original_command_hash")
    if not isinstance(original_hash, str) or len(original_hash) != 64:
        return None
    return {
        "authority": resolution["authority"],
        "original_command_hash": original_hash,
        "source_refs": list(evidence.get("source_refs") or []),
        "field_updates": deepcopy(resolution["field_updates"]),
    }


async def _fresh_human_confirmation(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
    confirmed: bool,
) -> bool:
    """只有本次新的人工答复才算人工确认的更正。

    同一命令已作为决策执行过（重放、恢复已消费的决策）时不算：旧命令里的人工覆盖
    标记不能越过后来的人工更正，由单据内核按人工值版本规则判过期或转人工。
    """

    command_hash = str(command.get("command_hash") or "")
    if not confirmed or not command_hash:
        return False
    prior = await _prior_consumed_decision(db, candidate=candidate, command_hash=command_hash)
    return prior is None


async def _wechat_message(
    db: AsyncSession,
    command: dict[str, Any],
) -> SourceMessage:
    ids = command.get("source_message_ids") or []
    if not ids:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_source_message_missing"
        )
    message = await load_source_message(db, int(ids[0]))
    if message is None:
        raise BusinessAgentOwnerTechnicalError(
            f"owner_command_source_message_not_found:{ids[0]}"
        )
    return message


def _mail_store() -> Any:
    """邮件口：来源接入依赖本模块，不能反过来直接引用，经来源接入登记的组合能力取（和消息口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")


async def _mail_message(
    db: AsyncSession,
    command: dict[str, Any],
) -> Any:
    ids = command.get("source_message_ids") or []
    if not ids:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_mail_message_missing"
        )
    message = await _mail_store().get_mail(int(ids[0]))
    if message is None:
        raise BusinessAgentOwnerTechnicalError(
            f"owner_command_mail_message_not_found:{ids[0]}"
        )
    return message


# Payload key on which the master-data Owner hands near-name resolutions to
# this Owner; they move into command evidence and are remembered after the
# apply readback verified (see readback_owner_apply).
MASTER_DATA_AUTO_ALIASES_KEY = "master_data_auto_aliases"


async def _normalize_owner_command(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
) -> OwnerCommandV1:
    policy = compiler_policy().owner
    retired = _retired_keys(candidate.command)
    if retired:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_contains_retired_fields:"
            + ",".join(retired)
        )
    try:
        command = OwnerCommandV1.from_mapping(
            candidate.command,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
    if command.get("schema_version") != OWNER_COMMAND_VERSION:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_schema_version_mismatch"
        )
    if command.get("record_type") != candidate.record_type:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_record_type_mismatch"
        )
    if command.get("runtime_fingerprint") != runtime_fingerprint():
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_runtime_fingerprint_mismatch"
        )
    retired = _retired_keys(command)
    if retired:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_contains_retired_fields:"
            + ",".join(retired)
        )
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_runtime_record_missing"
        )
    if spec.effect == "write":
        registered = get_business_write_owner(
            spec.owner_record_type or ""
        )
        if registered is None or registered.canonical_writer != spec.owner:
            raise BusinessAgentOwnerTechnicalError(
                "owner_command_single_writer_mismatch"
            )
    payload = command.get("payload")
    if not isinstance(payload, dict):
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_payload_shape_invalid"
        )
    command["evidence"].pop("reused_owner_confirmation", None)
    normalization_risks: list[dict[str, Any]] = []
    if candidate.record_type == "growth_daily_log":
        stage_conflicts = policy.find_growth_stage_conflicts(
            payload.get("entries")
        )
        if stage_conflicts:
            risk = _risk(
                code="owner_lifecycle_conflict",
                field="entries",
                detail=stage_conflicts[0],
                source_refs=list(candidate.source_refs),
            )
            # 结构化事实（哪一炉、哪两道工序）随 risk 带出，供人话句子填参数。
            duplicate_conflicts = policy.growth_stage_duplicate_conflicts(
                payload.get("entries")
            )
            if duplicate_conflicts:
                risk["observed_value"] = {
                    "same_furnace_stage_conflict": duplicate_conflicts,
                }
            normalization_risks.append(risk)
    if (
        candidate.record_type == "processing_tasks"
        and not candidate.business_risks
    ):
        await policy.normalize_low_risk_processing_tasks(
            db,
            command=command,
        )
    if (
        candidate.agent_name == "trade-ledger-agent"
        and spec.owner_record_type is not None
        and (not candidate.business_risks or (
            candidate.record_type == "sales_batch"
            and all(risk.get("field") == "customer_name" for risk in candidate.business_risks)
            and payload.get("entries")
            and all(entry.get("order_kind") in {"rough_crystal_sales", "finished_sales"}
                    for entry in payload["entries"])
        ))
        and not (
            candidate.record_type == "procurement_payment_evidence"
            and candidate.effect == "context"
            and payload.get("business_classification") == "expense"
        )
    ):
        message = await _wechat_message(db, command)
        source_scope = str(message.group_name or "")
        human_confirmed_payment = bool(
            candidate.record_type == "procurement_payment_evidence"
            and isinstance(command.get("evidence"), dict)
            and any(
                isinstance(command["evidence"].get(key), dict)
                for key in ("human_override", "source_correction")
            )
        )
        if not human_confirmed_payment:
            try:
                draft_payload = deepcopy(payload)
                if candidate.record_type == "sales_batch":
                    # Independent product facts survive an unresolved customer;
                    # the same Owner still blocks every business write.
                    command["payload"] = draft_payload
                command["payload"] = await policy.structure_trade_record_payload(
                    db,
                    record_type=candidate.record_type,
                    payload=draft_payload,
                    source_scope=source_scope,
                    semantic_observations=True,
                )
            except policy.TradeMasterDataError as exc:
                risks = _owner_error_risks(
                    exc,
                    source_refs=list(candidate.source_refs),
                    allowed_codes=spec.review_risks,
                )
                if not risks:
                    raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
                normalization_risks.extend(risks)
            auto_aliases = command["payload"].pop(
                MASTER_DATA_AUTO_ALIASES_KEY, None
            )
            if auto_aliases and isinstance(command.get("evidence"), dict):
                command["evidence"][MASTER_DATA_AUTO_ALIASES_KEY] = auto_aliases
        if candidate.record_type == "material_inventory_event":
            normalization_risks.extend(
                await policy.normalize_material_command(
                    db,
                    command=command,
                    source_refs=list(candidate.source_refs),
                    source_scope=source_scope,
                )
            )
        if candidate.record_type in _warehouse_event_types(policy):
            normalization_risks.extend(
                await policy.normalize_warehouse_event_command(
                    db,
                    command=command,
                    record_type=candidate.record_type,
                    source_refs=list(candidate.source_refs),
                )
            )
    if policy.provided("normalize_owner_command_write_time"):
        try:
            await policy.normalize_owner_command_write_time(db, command=command)
        except policy.MaterialInventoryEventError as exc:
            if candidate.record_type != "material_inventory_event" or exc.risk_code != "formal_relation_ambiguous":
                raise
            normalization_risks.append(_risk(code=exc.risk_code, field="source_record_key", detail=str(exc),
                                             source_refs=list(candidate.source_refs)))
    # 只做核对的记录经人工答复时，答复针对的就是已核对过的上下文：仅在原上下文已完整保留时沿用，
    # 否则（如改了日期/附件或旧命令缺快照）仍重读核对（#2008）。
    if (
        spec.effect == "context"
        and spec.owner_case_context_reader is not None
        and not (_human_confirmed(command) and isinstance(payload.get("owner_context"), dict))
    ):
        source_files =[item for source in command.get("evidence", {}).get("source_catalog", {}).values()
                        for item in source.get("source_files", [])]
        context = await spec.owner_case_context_reader(db, payload=payload, source_files=source_files)
        payload["owner_context"] = context
        normalization_risks.extend(_risk(code=risk["code"], field=risk.get("field"),
            detail=risk["detail"], source_refs=list(candidate.source_refs),
            observed_value=risk.get("observed_value")) for risk in context.get("risks", []))
    if (spec.owner_answer_basis_required is not None and spec.owner_case_context_reader is not None
            and not any(command.get("evidence", {}).get(key)
                        for key in ("human_override", "agent_correction", "source_correction"))):
        context = await spec.owner_case_context_reader(db, payload=payload)
        basis = context.get("review_basis") if isinstance(context, dict) else None
        if basis is not None:
            command["formal_context"] = [
                *[row for row in command.get("formal_context", []) if "owner_review_basis" not in row],
                {"owner_review_basis": basis},
            ]
            payload["formal_context"] = deepcopy(command["formal_context"])
    command_hash = _hash(command)
    command["command_hash"] = command_hash
    if normalization_risks:
        command["_normalization_risks"] = normalization_risks
    try:
        return OwnerCommandV1.from_mapping(
            command,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(str(exc)) from exc


def _result_error(result: dict[str, Any]) -> str | None:
    value = result.get("error")
    return str(value) if value not in (None, "") else None


def _raise_migrated_permission_denial(result: dict[str, Any], error: str) -> None:
    code = result.get("error_code")
    if code == "migrated_document_permission_denied":
        raise DocumentKernelError(code, error.removeprefix(f"{code}:"), risk_code=result.get("risk_code"))


EXPLICIT_DUPLICATE_STATUSES = {
    "already_fulfilled",
    "duplicate",
    "exact_duplicate_linked_context",
}
EXPLICIT_DUPLICATE_REASONS = {"payment_duplicate"}


def _result_is_duplicate(
    record_type: str,
    result: dict[str, Any],
) -> bool:
    if (
        result.get("duplicate")
        or result.get("deduplicated")
        or result.get("duplicate_skips")
    ):
        return True
    import_result = result.get("import_result")
    if isinstance(import_result, dict) and import_result.get(
        "duplicate_skips"
    ):
        return True
    status = str(result.get("status") or "").strip()
    reason = str(
        result.get("skip_reason") or result.get("reason") or ""
    ).strip()
    if status in EXPLICIT_DUPLICATE_STATUSES:
        return True
    if reason in EXPLICIT_DUPLICATE_REASONS:
        return True
    if str(result.get("decision") or "").strip() == "same_source":
        return True
    if (
        record_type == "material_inventory_event"
        and result.get("created") is False
        and (result.get("inventory_stock") or {}).get("unchanged", 0) > 0
    ):
        return True
    return False


def _result_has_effect(
    result: dict[str, Any],
    *,
    record_type: str = "",
) -> bool:
    import_result = result.get("import_result")
    if isinstance(import_result, dict) and _result_has_effect(
        import_result,
        record_type=record_type,
    ):
        return True
    for key in (
        "created",
        "inserted",
        "updated",
        "linked",
        "source_cleanup",
        "stale_deleted",
    ):
        value = result.get(key)
        if isinstance(value, bool):
            if value:
                return True
            continue
        try:
            if int(value or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    if _result_is_duplicate(record_type, result):
        return False
    return result.get("applied") is True


def _result_blocking_detail(result: dict[str, Any]) -> str | None:
    if _result_has_effect(result):
        return None
    for key in ("skip_reason", "reason", "status"):
        value = str(result.get(key) or "").strip()
        if value:
            return value
    # Row-level Owner rejections (e.g. a sales return whose weight disagrees
    # with the prior sale, or a crystal already returned) are business
    # reasons; dropping them turned live wechat 19999/20000 into a technical
    # ``owner_preview_no_effect`` failure instead of a Review.  Rows the Owner
    # skipped with a stated reason are the same kind of business result
    # (live wechat 20436/20619: every row skipped, the source was isolated).
    reasons = [
        str(row.get("reason") if isinstance(row, dict) else row or "").strip()
        for row in _owner_row_outcomes(result)
    ]
    if any(reasons):
        return ";".join(dict.fromkeys(reason for reason in reasons if reason))
    if int(result.get("skipped") or 0) > 0:
        return "owner_rows_skipped_without_reason"
    return "owner_preview_no_effect"


def _owner_row_outcomes(result: dict[str, Any]) -> list[Any]:
    """写入程序逐行没写的原样明细：拒绝的（``errors``）和带原因跳过的（``skipped_details``/``skipped_entries``）。"""

    return [row for key in ("errors", "skipped_details", "skipped_entries") for row in result.get(key) or []]


def _result_blocking_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """写入程序逐行拒绝或跳过的原样明细（哪一项、单据值、正式记录值、原单），进审核风险。"""

    if _result_has_effect(result):
        return []
    return [deepcopy(row) for row in _owner_row_outcomes(result) if isinstance(row, dict)]


# 走贸易台账写入分派、写入入口接受 ``confirmed_correction`` 的类型（批次 2B 切内核）。


def _message_has_reprocess_audit(message: Any) -> bool:
    raw = getattr(message, "parsed_data_json", None)
    if not raw or not isinstance(raw, str):
        return False
    try:
        parsed = json.loads(raw)
    except ValueError:
        return False
    return isinstance(parsed, dict) and isinstance(parsed.get("reprocess_audit"), dict)


async def _attach_multi_payment_source_slot(
    payload: dict[str, Any],
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
    message: Any,
) -> dict[str, Any]:
    """同一条消息产出 >=2 笔无流水号收付款候选时，为非首笔候选补稳定来源槽位（#4126）。

    - 单笔无流水号消息（含单笔消息上的值班台更正/重读）保持 ``msg:<id>``，确保历史重放幂等与单笔纠错作废重开；
    - 多笔无流水号消息上的第二笔及以上（含对第二笔的人工更正）始终沿用按 ``candidate.source_key`` 生成的槽位
      ``slot:<digest>``（``source_key`` 在人工改金额/改客户时保持不变），防止更正第二笔时误改第一笔。
    """
    if candidate.record_type not in {"sales_payment", "procurement_payment_evidence"}:
        return payload
    if str(payload.get("reference_no") or "").strip() or str(payload.get("payment_source_slot") or "").strip():
        return payload
    message_id = getattr(message, "id", None)
    if message_id is None:
        return payload
    active = await list_decisions(
        source_kind="wechat",
        source_id=int(message_id),
        record_type=candidate.record_type,
        states=("current", "review_pending", "applying", "consumed"),
        blobs=(),
    )
    if not active:
        return payload
    ordered = sorted(active, key=lambda row: (str(row.created_at or ""), str(row.decision_id)))
    if ordered[0].source_key == candidate.source_key:
        return payload
    evidence = command.get("evidence")
    is_correction = isinstance(evidence, dict) and any(
        isinstance(evidence.get(key), dict) for key in ("human_override", "source_correction", "agent_correction")
    )
    distinct_keys = {row.source_key for row in ordered if row.source_key}
    if len(distinct_keys) <= 1 and (is_correction or _message_has_reprocess_audit(message)):
        return payload
    slot = "slot:" + _hash({"source_key": candidate.source_key})[:12]
    return {**payload, "payment_source_slot": slot}


async def _invoke_writer(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
) -> dict[str, Any]:
    policy = compiler_policy().owner
    record_type = candidate.record_type
    payload = deepcopy(command["payload"])
    if is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        if record_type == "business_note":
            preview = await policy.preview_mail_business_note_source_link(
                db,
                candidate=candidate,
                command=command,
            )
            if preview is None:
                return {
                    "type": record_type,
                    "applied": False,
                    "error": "mail_business_note_formal_case_missing",
                }
            try:
                result = await policy.apply_sales_return_case_source_link(
                    db,
                    command=preview["command"],
                    command_hash=preview["command_hash"],
                )
            except policy.SalesReturnCaseError as exc:
                return {
                    "type": record_type,
                    "applied": False,
                    "error": str(exc),
                    "risk_code": exc.risk_code,
                }
            return {
                "type": record_type,
                "applied": result["status"] == "applied",
                "status": result["status"],
                "return_case_id": result["return_case_id"],
                "source_ref": result["source_ref"],
                "source_link_command_hash": result["command_hash"],
                "readback": result["readback"],
            }
        message = await _mail_message(db, command)
        return await policy.apply_mail_evidence_link(
            db,
            message=message,
            record_type=record_type,
            command=command,
            # 邮件证据已切单据内核：只有本次新的人工答复算人工确认的更正。
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    message = await _wechat_message(db, command)
    human_override = bool(
        isinstance(command.get("evidence"), dict)
        and isinstance(command["evidence"].get("human_override"), dict)
    )
    source_correction = bool(
        isinstance(command.get("evidence"), dict)
        and isinstance(command["evidence"].get("source_correction"), dict)
    )
    fresh_confirmation = await _fresh_human_confirmation(
        db, candidate=candidate, command=command, confirmed=human_override or source_correction
    )
    if record_type == "procurement_invoice" and fresh_confirmation:
        amends = await _corrected_ledger_document(db, candidate=candidate, command=command)
        if amends:
            payload = {**payload, "amends_ledger_document": amends}
    if record_type == "return_dispatch":
        try:
            return await policy.apply_return_case_evidence(
                db,
                source_channel="wechat",
                source_id=str(message.id),
                source_item_key=str(
                    command.get("idempotency_key")
                    or command.get("observation_key")
                    or candidate.source_key
                ),
                source_event_at=message.wechat_timestamp,
                record_type=record_type,
                facts=payload,
                source_payload_extra={
                    "source_refs": list(candidate.source_refs),
                },
                confirmed_correction=fresh_confirmation,
            )
        except policy.SalesReturnCaseError as exc:
            return {
                "type": record_type,
                "created": 0,
                "error": str(exc),
                "risk_code": exc.risk_code,
            }
    if record_type == "material_inventory_event":
        return await _submit_material_move(db, policy, command, payload, message)
    if record_type == "growth_daily_log":
        previous = (
            message.parsed_type,
            message.parsed_data_json,
            message.parse_status,
        )
        # 写入中只是交给生长负责方的入参（它只收“写入中”的这一条），写完原样还原；
        # 一进一出落到消息口上本来就是原值，所以只改手上这条，不写消息口。
        message.parsed_type = record_type
        message.parsed_data_json = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        message.parse_status = "applying"
        try:
            return await policy.apply_growth_message_to_business_tables(
                message=message,
                db=db,
                source_prefix="growth_image_agent",
                confirmed_prediction_drift_events=(
                    policy.confirmed_growth_prediction_drift_events(command)
                ),
                allow_review_timeline_violations=(
                    human_override or source_correction
                ),
                confirmed_correction=fresh_confirmation,
                review_partition=review_partition_scope(record_type, command),
                answered_review_action=(command.get("evidence") or {}).get("answered_review_action"),
            )
        finally:
            message.parsed_type, message.parsed_data_json, message.parse_status = previous
    if record_type == "growth_crystal_prep":
        return await policy.apply_growth_crystal_prep_message_to_inventory(
            msg=message,
            parsed=payload,
            db=db,
            confirmed_terminal_identity_ids=(
                policy.confirmed_growth_prep_terminal_identity_ids(command)
            ),
            confirmed_correction=fresh_confirmation,
        )
    if candidate.owner_record_type in _processing_chain_record_types(policy):
        processing_source_kind = (
            "review"
            if policy.processing_correction_override(command)
            else "business_agent_semantic_v1"
        )
        if record_type == "processing_pickup":
            payload = {**payload, "confirmed_crystal_ids": policy.processing_pickup_confirmed_crystal_ids(command)}
        stock_source_scope = (command.get("evidence") or {}).get("processing_crystal_scope")
        scope_options = ({"stock_source_scope": stock_source_scope}
                         if record_type == "processing_slice_count" and stock_source_scope else {})
        # 加工各类已切单据内核：只有本次新的人工答复算人工确认的更正（重放/恢复不算）。
        return await policy.apply_processing_chain_result(
            semantic_observations=True,
            record_type=record_type,
            payload=payload,
            message=message,
            db=db,
            source_kind=processing_source_kind,
            confirmed_correction=await _processing_fresh_confirmation(
                db, candidate=candidate, command=command
            ),
            **scope_options,
        )
    if record_type == "procurement_payment_evidence":
        payload = await _attach_multi_payment_source_slot(
            payload, candidate=candidate, command=command, message=message
        )
        return await policy.apply_procurement_payment_evidence_payload(
            payload=payload,
            message=message,
            db=db,
            source_kind=(
                "review_approved"
                if human_override or source_correction
                else "trade_ledger_agent"
            ),
            management_confirmed_purchase=(
                human_override or source_correction
            ),
            source_correction=source_correction,
            confirmed_correction=fresh_confirmation,
        )
    if record_type in policy.TRADE_ADAPTER_RECORD_TYPES:
        return await policy.apply_trade_record(
            record_type=record_type,
            payload=payload,
            message=message,
            db=db,
            source_kind="business_agent_semantic_v1",
            confirmed_correction=fresh_confirmation,
            semantic_observations=True,
        )
    trade_source_kind = (
        "review"
        if (record_type == "coating_outbound_processing" and human_override)
        # 贵金属器具单据：人工复核/人工来源更正确认的写入（外发件不在库、回库配不上批次）照写。
        or (
            record_type in _warehouse_event_types(policy)
            and (human_override or source_correction)
        )
        else "business_agent_semantic_v1"
    )
    payload = await _attach_multi_payment_source_slot(
        payload, candidate=candidate, command=command, message=message
    )
    return await apply_trade_ledger_result(
        record_type=record_type,
        payload=payload,
        message=message,
        db=db,
        source_kind=trade_source_kind,
        **({"owner_semantic_version": command["owner_semantic_version"]}
               if "owner_semantic_version" in command else {}),
        semantic_observations=True,
        confirmed_correction=fresh_confirmation,
        owner_confirmation=_verified_answer_owner_confirmation(command) if record_type in _warehouse_event_types(policy) else None,
    )


async def _processing_fresh_confirmation(
    db: AsyncSession, *, candidate: CompiledCandidateV1, command: dict[str, Any]
) -> bool:
    """加工类命令的人工确认（含智能体更正覆盖），同样只认本次新的人工答复。"""

    return await _fresh_human_confirmation(
        db,
        candidate=candidate,
        command=command,
        confirmed=compiler_policy().owner.processing_correction_override(command),
    )


async def _simulate_writer(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
) -> dict[str, Any]:
    policy = compiler_policy().owner
    if candidate.record_type == "growth_daily_log":
        return await policy.validate_growth_owner_command_readonly(
            db,
            candidate=candidate,
            command=command,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "growth_crystal_prep":
        return await policy.preview_growth_crystal_prep_message_to_inventory(
            msg=await _wechat_message(db, command),
            parsed=deepcopy(command["payload"]),
            db=db,
            confirmed_terminal_identity_ids=(
                policy.confirmed_growth_prep_terminal_identity_ids(command)
            ),
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "return_dispatch":
        message = await _wechat_message(db, command)
        try:
            result = await policy.preview_return_case_evidence(
                db,
                source_channel="wechat",
                source_id=str(message.id),
                source_item_key=str(
                    command.get("idempotency_key")
                    or command.get("observation_key")
                    or candidate.source_key
                ),
                source_event_at=message.wechat_timestamp,
                record_type=candidate.record_type,
                facts=deepcopy(command["payload"]),
                source_payload_extra={
                    "source_refs": list(candidate.source_refs),
                },
            )
        except policy.SalesReturnCaseError as exc:
            return {
                "type": candidate.record_type,
                "created": 0,
                "error": str(exc),
                "risk_code": exc.risk_code,
            }
        if result.get("status") == "review_required":
            return {
                "type": candidate.record_type,
                "created": 0,
                "error": str(result.get("reason") or "formal_relation_missing"),
                "risk_code": result.get("risk_code"),
                "candidate_sales_order_ids": result.get(
                    "candidate_sales_order_ids", []
                ),
            }
        return {
            "type": candidate.record_type,
            "applied": True,
            "return_case_preview": result,
        }
    if candidate.record_type in _processing_chain_record_types(policy):
        return await policy.preview_processing_chain_result(
            record_type=candidate.record_type,
            command=command,
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _processing_fresh_confirmation(
                db, candidate=candidate, command=command
            ),
        )
    shape_error_codes = {
        code for code, (_, _, record_types) in installed_agent_host().contracts.owner_shape_errors.items()
        if candidate.record_type in record_types
    }
    if shape_error_codes:
        try:
            # 业务形状异常转换为 Review 前先回滚该预览，保留同簇其他候选的效果。
            async with db.begin_nested():
                return await policy.preview_trade_record(
                    semantic_observations=True,
                    record_type=candidate.record_type,
                    payload=deepcopy(command["payload"]),
                    message=await _wechat_message(db, command),
                    db=db,
                    confirmed_correction=await _fresh_human_confirmation(
                        db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
                    ),
                )
        except DocumentKernelError as exc:
            if exc.code not in shape_error_codes:
                raise
            return {"type": candidate.record_type, "created": 0, "error": str(exc), "error_code": exc.code,
                    "risk_code": exc.risk_code}
    if candidate.record_type == "sales_return_inbound":
        return await policy.preview_trade_record(
            record_type="sales_return_inbound",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "slice_sales_return":
        return await policy.preview_trade_record(
            record_type="slice_sales_return",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "procurement_batch":
        return await policy.preview_trade_record(
            record_type="procurement_batch",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "procurement_invoice":
        confirmed = await _fresh_human_confirmation(
            db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
        )
        payload = deepcopy(command["payload"])
        # 预览和写入指同一张原票（见 _corrected_ledger_document）。
        if confirmed and (amends := await _corrected_ledger_document(db, candidate=candidate, command=command)):
            payload["amends_ledger_document"] = amends
        return await policy.preview_procurement_invoice_payload(
            payload=payload,
            message=await _wechat_message(db, command),
            db=db,
            source_kind="business_agent_semantic_v1",
            confirmed_correction=confirmed,
        )
    if candidate.record_type == "procurement_payment_evidence":
        human_override = bool(
            isinstance(command.get("evidence"), dict)
            and any(
                isinstance(command["evidence"].get(key), dict)
                for key in ("human_override", "source_correction")
            )
        )
        source_correction = bool(
            isinstance(command.get("evidence"), dict)
            and isinstance(
                command["evidence"].get("source_correction"), dict
            )
        )
        message = await _wechat_message(db, command)
        preview_payload = await _attach_multi_payment_source_slot(
            deepcopy(command["payload"]), candidate=candidate, command=command, message=message
        )
        return await policy.preview_procurement_payment_evidence_payload(
            payload=preview_payload,
            message=message,
            db=db,
            management_confirmed_purchase=human_override,
            source_correction=source_correction,
        )
    if candidate.record_type in _warehouse_event_types(policy):
        return await policy.preview_warehouse_event_payload(
            record_type=candidate.record_type,
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            source_kind="review" if _human_confirmed(command) else "business_agent_semantic_v1",
            owner_confirmation=_verified_answer_owner_confirmation(command),
            **({"owner_semantic_version": command["owner_semantic_version"]}
               if "owner_semantic_version" in command else {}),
        )
    if candidate.record_type == "office_daily_report":
        return await policy.preview_office_daily_report_payload(
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
        )
    if candidate.record_type == "coating_outbound_processing":
        human_override = bool(
            isinstance(command.get("evidence"), dict)
            and isinstance(
                command["evidence"].get("human_override"), dict
            )
        )
        return await policy.apply_coating_outbound_payload(
            semantic_observations=True,
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            source_kind=(
                "review" if human_override else "business_agent_semantic_v1"
            ),
            dry_run=True,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "material_inventory_event":
        return await _submit_material_move(
            db, policy, command, command["payload"], await _wechat_message(db, command), dry_run=True,
        )
    # 其余类型：预览就是登记的写入口本身带“只预览”（写入口没声明只预览的照旧报技术错误）。
    try:
        message = await _wechat_message(db, command)
        preview_payload = await _attach_multi_payment_source_slot(
            deepcopy(command["payload"]), candidate=candidate, command=command, message=message
        )
        return await apply_trade_ledger_result(
            record_type=candidate.record_type,
            payload=preview_payload,
            message=message,
            db=db,
            source_kind="business_agent_semantic_v1",
            dry_run=True,
            semantic_observations=True,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    except ValueError as exc:
        if str(exc).startswith("trade_handler_query_only_unsupported:"):
            raise BusinessAgentOwnerTechnicalError(
                f"owner_query_only_preview_missing:{candidate.record_type}"
            ) from exc
        raise


async def _submit_material_move(db, policy, command, payload, message, *, dry_run=False):
    record_type = "material_inventory_event"
    try:
        result = await policy.submit_material_move(
            db, **_material_move_args(policy, command, payload, message), dry_run=dry_run,
        )
    except (policy.MaterialInventoryEventError, TypeError, ValueError) as exc:
        return {
            "type": record_type,
            "created": False,
            "error": str(exc),
            "risk_code": getattr(exc, "risk_code", None),
        }
    return {"type": record_type, **result}


def _material_move_args(policy: Any, command: dict[str, Any], payload: dict[str, Any], message: SourceMessage) -> dict[str, Any]:
    """语义命令 → 物料单据登记：一条消息里的每次登记各一张单据（来源键带命令的来源记录键）。"""

    return {
        "legacy_record_key": command["idempotency_key"],
        "source": policy.material_message_source(int(message.id), str(payload["source_record_key"])),
        "event_date": date.fromisoformat(str(command["business_date"])),
        "event_type": str(payload["event_type"]),
        "item_id": int(payload["material_item_id"]),
        "quantity": payload["quantity"],
        "quantity_unit_id": int(payload["quantity_unit_id"]),
        "from_location_id": int(payload["from_location_id"]) if payload.get("from_location_id") is not None else None,
        "to_location_id": int(payload["to_location_id"]) if payload.get("to_location_id") is not None else None,
        "actor": "trade-ledger-agent-semantic",
        "source_kind": "business_agent_semantic_v1",
        "notes": str(payload.get("notes") or ""),
    }


async def _corrected_ledger_document(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
) -> str | None:
    """人工确认的更正改的是哪张已记的单：按更正链指明的原决定（来源更正的原决定号，或复核答复的原命令号对应的
    已办决定）读它当时回读核实的单号。

    为什么（C211a，#3760）：票号读错、人工改正后按新票号查不到原票，写口会另开一张，错号票和它的分配仍有效。
    原票只能由更正链按决定号指明，不按往来方、金额或消息内容猜；原决定没写成单、没核实回读就不指，照常按票号认。"""

    from .business_agent_decision_v2_service import decision_row_payload

    evidence = command.get("evidence") if isinstance(command.get("evidence"), dict) else {}
    for key in ("source_correction", "human_override"):
        override = evidence.get(key)
        if not isinstance(override, dict):
            continue
        authority = override.get("original_authority") if isinstance(override.get("original_authority"), dict) else {}
        decision_id = str(authority.get("decision_id") or authority.get("original_decision_id") or "")
        original_hash = str(override.get("original_command_hash") or "")
        decision = (await get_decision(decision_id) if decision_id
                    else await _prior_consumed_decision(db, candidate=candidate, command_hash=original_hash)
                    if original_hash else None)
        if decision is None or decision.state != "consumed" or decision.record_type != candidate.record_type:
            continue
        readback = decision_row_payload(decision).get("readback") or {}
        name = (readback.get("owner_result") or {}).get("ledger_document") if readback.get("verified") is True else None
        if name:
            return str(name)
    return None


async def _prior_consumed_decision(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command_hash: str,
) -> DecisionRecord | None:
    # 最早那张（老写法按号从小到大取第一张）：Stable exact receipt; a duplicate context must not become its own next anchor.
    found = await list_decisions(
        source_key=candidate.source_key, record_type=candidate.record_type, state="consumed",
        policy_version=DECISION_VERSION, observed_facts_hash=command_hash, limit=1,
    )
    return found[0] if found else None


async def _prior_duplicate_result(prior: DecisionRecord, *, policy) -> dict[str, Any]:
    """Show the formal stock references from the verified receipt in current site names."""
    from .business_agent_decision_v2_service import decision_row_payload

    result = {"deduplicated": True, "status": "exact_duplicate_linked_context",
              "prior_decision_id": prior.decision_id}
    readback = decision_row_payload(prior).get("readback") or {}
    stock = (readback.get("owner_result") or {}).get("inventory_stock") or {}
    if (readback.get("verified") is True and stock.get("documents")
            and policy.provided("read_prior_stock_documents")):
        result["documents"] = await policy.read_prior_stock_documents(stock["documents"])
    return result


def _material_retry_facts(command, stored):
    """Compare only server-defaulted dates at the original posting day; preserve all explicit facts."""
    facts = deepcopy({k: v for k, v in command.items() if k not in {"command_hash", "_normalization_risks"}})
    current_day = facts.get("business_date")
    posted_day = stored.get("business_date")
    def has_default(facts, day):
        payload = facts["payload"]
        return bool(day and day == payload.get("business_date") and any(
            entry.get("business_time_defaults") == {"business_date": day}
            for entry in payload.get("formal_context") or [] if isinstance(entry, dict)
        ))
    if current_day != posted_day and has_default(facts, current_day) and has_default(stored, posted_day):
        facts["business_date"] = facts["payload"]["business_date"] = posted_day
        for section in (facts, facts["payload"]):
            for entry in section.get("formal_context") or []:
                if isinstance(entry, dict) and entry.get("business_time_defaults") == {"business_date": current_day}:
                    entry["business_time_defaults"] = {"business_date": posted_day}
    return facts


async def _verified_material_retry(db, candidate, command, risks, *, decision=None):
    """An ambiguous raw message can only acknowledge an exact consumed command and its still-matching voucher."""
    if (candidate.record_type != "material_inventory_event" or not risks
            or not all(risk.get("field") == "source_record_key" and risk.get("code") == "formal_relation_ambiguous"
                       for risk in risks)):
        return None
    from .business_agent_decision_v2_service import decision_row_payload

    priors = [decision] if decision else await list_decisions(
        source_key=candidate.source_key, record_type=candidate.record_type, state="consumed",
        policy_version=DECISION_VERSION, action="write",
    )
    matches = []
    for prior in priors:
        facts = decision_row_payload(prior)
        stored = facts.get("owner_command") or {}
        key = (stored.get("payload") or {}).get("source_record_key")
        if not key or command["payload"].get("source_record_key") not in (None, key):
            continue
        stored_facts = {k: v for k, v in stored.items() if k not in {"command_hash", "_normalization_risks"}}
        if not (_hash(stored_facts) == stored.get("command_hash") == facts.get("owner_command_hash")
                == prior.observed_facts_hash):
            continue
        current = _material_retry_facts(command, stored_facts)
        current["payload"] = {**current["payload"], "source_record_key": key}
        if current != {**stored_facts, "runtime_fingerprint": runtime_fingerprint()}:
            continue
        matches.append((prior, current))
    if len(matches) != 1:
        return None
    prior, current = matches[0]
    command = OwnerCommandV1.from_mapping({**current, "command_hash": _hash(current)}, agent_name=candidate.agent_name)
    receipt = await _prior_duplicate_result(prior, policy=compiler_policy().owner)
    if len(receipt.get("documents") or []) != 1:
        return None
    result = await _simulate_writer(db, candidate=candidate, command=command)
    stock = result.get("inventory_stock") or {}
    if (not result.get("error") and not result.get("created") and stock.get("requests") == 0
            and stock.get("unchanged") == 1 and stock.get("documents") == receipt["documents"]):
        return result
    return None


def _formal_state_version(
    *,
    command: dict[str, Any],
    status: str,
    risks: tuple[dict[str, Any], ...],
    preview_result: dict[str, Any] | None,
) -> str:
    stable_result = {
        key: value
        for key, value in (preview_result or {}).items()
        if not key.endswith("_id")
        and not key.endswith("_ids")
        and key not in {"stock_ids"}
    }
    return _hash(
        {
            "command_hash": command["command_hash"],
            "status": status,
            "risks": risks,
            "preview_result": stable_result,
        }
    )


def _preview_token(
    *,
    command_hash: str,
    formal_state_version: str,
    status: str,
) -> str:
    return _hash(
        {
            "command_hash": command_hash,
            "formal_state_version": formal_state_version,
            "status": status,
            "runtime_fingerprint": runtime_fingerprint(),
        }
    )


def _normalized_owner_risks(
    *, candidate: CompiledCandidateV1, command: OwnerCommandV1,
) -> tuple[dict[str, Any], ...]:
    risks = tuple(candidate.business_risks) + tuple(
        command.pop("_normalization_risks", [])
    )
    # “不用记”带着要人确认的疑点也照样进待审，不按字段筛掉（曾按字段筛掉外发加工疑点，导致模型提出
    # 物料扣减疑问被吞掉并按“无新业务”静默结案；所有者批撤掉）。
    customer_identity_risks = compiler_policy().semantic.for_record(
        "sales_customer_identity_risks", candidate.record_type,
    )
    if customer_identity_risks is not None:
        evidence = command.get("evidence") or {}
        source_payload = candidate.command["payload"]
        source_entries = source_payload.get("entries") or []
        entries = command["payload"].get("entries") or []
        # Only a newly closed identity from the formal customer resolver may
        # dismiss this hypothesis; a model-supplied name/ID is not proof.
        owner_resolved_customer = bool(entries and len(entries) == len(source_entries)
            and not any(source_payload.get(key) for key in ("customer_name", "commercial_customer_name", "customer_party_id"))
            and all(not any(source.get(key) for key in ("customer_name", "commercial_customer_name", "customer_party_id", "customer_resolution_authority"))
                    and entry.get("customer_party_id")
                    and entry.get("customer_resolution_authority") == "confirmed_ship_to_customer_alias"
                    for source, entry in zip(source_entries, entries)))
        risks = tuple(customer_identity_risks(
            record_type=candidate.record_type, payload=command["payload"],
            formal_context=command["payload"].get("formal_context") or [],
            field_evidence=evidence.get("field_evidence") or [],
            source_refs=candidate.source_refs, risks=list(risks),
            owner_resolved_customer=owner_resolved_customer,
        ))
    return risks


async def preview_owner_command(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
) -> OwnerPreviewV1:
    policy = compiler_policy().owner
    command = await _normalize_owner_command(db, candidate=candidate)
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_preview_runtime_record_missing"
        )
    owner = (
        get_business_write_owner(spec.owner_record_type or "")
        if spec.owner_record_type
        else None
    )
    expected_tables = tuple(owner.business_fact_tables) if owner else ()
    risks = _normalized_owner_risks(candidate=candidate, command=command)
    preview_result: dict[str, Any] | None = None
    material_source_unresolved = candidate.record_type == "material_inventory_event" and any(
        risk["code"] == "formal_relation_ambiguous" and risk.get("field") == "source_record_key" for risk in risks)
    before_match = stable_json({key: value for key, value in command.items() if key != "command_hash"})
    # 单据层唯一执行点：补充证据挂原单 / 同源重处理已记录（零写入、关闭疑问）/
    # 事实不同走更正。
    existing = (
        await match_existing_document(
            db, candidate=candidate, command=command, risks=risks
        )
        if candidate.effect == "write" and not material_source_unresolved
        and not review_partition_scope(
            candidate.record_type, command, agent_name=candidate.agent_name
        )
        else None
    )
    confirmation = (command.get("evidence") or {}).get("reused_owner_confirmation")
    if confirmation:
        unresolved = []
        for risk in risks:
            field = str(risk.get("field") or "")
            present, value = read_materialized_field_value(command["payload"], field)
            if not (risk.get("code") in {"visual_value_unreadable", "visual_value_conflict", "source_text_conflict",
                    "source_required_field_missing", "master_data_ambiguous"}
                    and field.split(".", 1)[0].split("[", 1)[0] in confirmation["fields"]
                    and present and value not in (None, "", [])):
                unresolved.append(risk)
        risks = tuple(unresolved)
    if confirmation or before_match != stable_json({key: value for key, value in command.items() if key != "command_hash"}):
        command["command_hash"] = _hash({key: value for key, value in command.items()
            if key not in {"command_hash", "_normalization_risks"}})
        try:
            command = OwnerCommandV1.from_mapping(command, agent_name=candidate.agent_name)
        except OwnerCommandValidationError as exc:
            raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
    if material_source_unresolved and (retry := await _verified_material_retry(db, candidate, command, risks)):
        risks, preview_result, status = (), retry, "duplicate"
    elif existing is not None and existing.outcome in ZERO_WRITE_OUTCOMES:
        risks = ()
        preview_result = existing.duplicate_result()
        status = "duplicate"
    elif (
        existing is not None
        and existing.outcome == "amend"
        and CONFLICT_RISK_CODE in spec.review_risks
    ):
        risks = (
            *risks,
            existing.conflict_risk(list(candidate.source_refs)),
        )
        status = "blocked"
    elif (
        risks
        and existing is not None
        and existing.outcome == "recorded"
        and all(str(risk.get("code") or "").startswith("formal_relation_") for risk in risks)
        and _result_is_duplicate(
            candidate.record_type,
            recorded_replay := await _simulate_writer(db, candidate=candidate, command=command),
        )
        and not _result_has_effect(recorded_replay, record_type=candidate.record_type)
    ):
        # 同一来源已有正式单据，读单只是挂不上关联单：照写一遍没有任何改动，就是那张原单，认回原单、零写入，
        # 不再出待审。照写有改动的、或还有别的疑问的，照旧拦下。
        risks = ()
        preview_result = replace(existing, outcome="same_source").duplicate_result()
        status = "duplicate"
    elif risks:
        status = "blocked"
    elif (
        is_semantic_agent_of_kind(candidate.agent_name, "mail")
        and candidate.record_type == "business_note"
    ):
        preview_result = await policy.preview_mail_business_note_source_link(
            db,
            candidate=candidate,
            command=command,
        )
        if preview_result is None:
            status = "context_only"
        else:
            status = (
                "context_reconcile_ready"
                if preview_result["status"] == "ready"
                else "duplicate"
            )
    elif candidate.effect in {"context", "ignore"}:
        if (
            candidate.record_type == "growth_daily_log"
            and command["payload"].get("worksheet_kind")
            != "today_work"
        ):
            preview_result = await _simulate_writer(
                db,
                candidate=candidate,
                command=command,
            )
            error = _result_error(preview_result)
            if error:
                raise BusinessAgentOwnerTechnicalError(
                    "owner_context_reconciliation_error:"
                    f"{error}"
                )
            status = (
                "context_reconcile_ready"
                if _result_has_effect(
                    preview_result,
                    record_type=candidate.record_type,
                )
                else "context_only"
            )
        else:
            status = "context_only"
    elif is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        mail_preview = await policy.preview_mail_evidence_link(
            db,
            message=await _mail_message(db, command),
            record_type=candidate.record_type,
            command=command,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
        preview_result = mail_preview
        status = str(mail_preview["status"])
        if mail_preview.get("native_mail"):
            expected_tables = tuple(table for table in expected_tables if table != "mail_business_links")
            expected_tables += ("ERPNext Communication",)
        if status == "blocked":
            risk_fields = [
                str(field).strip()
                for field in mail_preview.get("risk_fields") or []
                if str(field).strip()
            ]
            if not risk_fields and str(
                mail_preview.get("risk_field") or ""
            ).strip():
                risk_fields = [str(mail_preview["risk_field"]).strip()]
            risks = tuple(
                _risk(
                    code=str(mail_preview["risk_code"]),
                    field=field,
                    detail=str(mail_preview["detail"]),
                    source_refs=list(candidate.source_refs),
                ) | {"observed_value": mail_preview.get("observed_value")}
                for field in risk_fields
            )
            if not risks:
                raise BusinessAgentOwnerTechnicalError(
                    "mail_owner_blocked_without_answerable_risk_field:"
                    f"{candidate.record_type}:{mail_preview['detail']}"
                )
    elif not review_partition_scope(
        candidate.record_type, command, agent_name=candidate.agent_name
    ) and (prior := await _prior_consumed_decision(
        db,
        candidate=candidate,
        command_hash=command["command_hash"],
    )):
        preview_result = await _prior_duplicate_result(prior, policy=policy)
        status = "duplicate"
    else:
        preview_result = await _simulate_writer(
            db,
            candidate=candidate,
            command=command,
        )
        growth_risk = (
            policy.growth_import_owner_risk(
                preview_result,
                source_refs=list(candidate.source_refs),
                allowed_codes=spec.review_risks,
                allow_review_timeline_violations=(
                    policy.growth_review_timeline_override(command)
                ),
            )
            if candidate.record_type == "growth_daily_log"
            else None
        )
        error = _result_error(preview_result)
        if growth_risk is not None:
            risks = (growth_risk,)
            status = "blocked"
        elif error:
            _raise_migrated_permission_denial(preview_result, error)
            mapped_risks = policy.growth_crystal_prep_identity_conflict_risks(
                candidate=candidate,
                command=command,
                error=error,
                allowed_codes=spec.review_risks,
            )
            if not mapped_risks:
                mapped_risks = policy.growth_crystal_prep_sequence_conflict_risks(
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
            if not mapped_risks:
                mapped_risks = policy.growth_crystal_prep_batch_gap_risks(
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
            if not mapped_risks:
                mapped_risks = policy.growth_crystal_prep_duplicate_identity_conflict_risks(
                    candidate=candidate,
                    command=command,
                    result=preview_result,
                    allowed_codes=spec.review_risks,
                )
            if not mapped_risks:
                coating_risk = policy.coating_return_relation_risk(
                    candidate=candidate,
                    command=command,
                    result=preview_result,
                    allowed_codes=spec.review_risks,
                )
                if coating_risk is not None:
                    mapped_risks = [coating_risk]
            if not mapped_risks:
                # 回库配不上外发批次：内核只说"配不上"，这里按目录口径补最接近
                # 正式单据的逐件差额，供审核问题列出候选（W52）。
                pairing_risk = await policy.warehouse_event_apply_error_risk(
                    db,
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
                if pairing_risk is not None:
                    mapped_risks = [pairing_risk]
            if not mapped_risks:
                mapped = await policy.processing_event_package_spec_conflict(
                    db,
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
                if mapped is None:
                    mapped = policy.processing_pickup_requirement_risk(
                        candidate=candidate,
                        command=command,
                        error=error,
                        allowed_codes=spec.review_risks,
                    )
                if mapped is None:
                    mapped = policy.processing_slice_count_error_risk(
                        candidate=candidate,
                        command=command,
                        error=error,
                        error_field=preview_result.get("error_field"),
                        allowed_codes=spec.review_risks,
                    )
                if mapped is None:
                    mapped = _owner_error_risk(
                        preview_result.get("error_detail") or error,
                        error_code=preview_result.get("error_code"),
                        observed_value=preview_result.get("observed_value"),
                        risk_code=preview_result.get("risk_code"),
                        source_refs=list(candidate.source_refs),
                        allowed_codes=spec.review_risks,
                        error_field=str(
                            preview_result.get("error_field") or ""
                        ).strip()
                        or None,
                    )
                if (
                    mapped is not None
                    and not mapped.get("field")
                    and str(
                        preview_result.get("error_field") or ""
                    ).strip()
                ):
                    mapped = {
                        **mapped,
                        "field": str(
                            preview_result.get("error_field")
                        ).strip(),
                    }
                if mapped is not None:
                    mapped_risks = [mapped]
            if not mapped_risks:
                kernel_risk = _kernel_review_risk(
                    error,
                    source_refs=list(candidate.source_refs),
                    allowed_codes=spec.review_risks,
                    payload=command.get("payload"),
                    record_type=candidate.record_type,
                )
                if kernel_risk is not None:
                    mapped_risks = [kernel_risk]
            if not mapped_risks:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_preview_unclassified_error:{error}"
                )
            risks = tuple(mapped_risks)
            status = "blocked"
        elif preview_result.get("context_only"):
            status = "context_only"
        elif preview_result.get("context_reconcile_required"):
            status = "context_reconcile_ready"
        elif _result_has_effect(
            preview_result,
            record_type=candidate.record_type,
        ):
            if existing is not None and existing.outcome == "recorded":
                risks = (existing.conflict_risk(list(candidate.source_refs)),)
                status = "blocked"
            else:
                status = "ready"
        elif _result_is_duplicate(
            candidate.record_type,
            preview_result,
        ):
            status = "duplicate"
            if existing is not None and existing.outcome == "recorded":
                preview_result = replace(existing, outcome="same_source").duplicate_result()
        else:
            detail = _result_blocking_detail(preview_result)
            rows = _result_blocking_rows(preview_result)
            mapped = _owner_error_risk(
                detail or "",
                source_refs=list(candidate.source_refs),
                allowed_codes=spec.review_risks,
                risk_code=preview_result.get("risk_code") or next(
                    (str(row["risk_code"]) for row in rows if row.get("risk_code")),
                    None,
                ),
                error_field=str(preview_result.get("error_field") or "").strip() or None,
                observed_value={FORMAL_MISMATCHES_KEY: rows} if rows else None,
            )
            if mapped is None:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_preview_no_effect:{detail}"
                )
            risks = (mapped,)
            status = "blocked"
    risks = _owner_answerable_risks(candidate=candidate, command=command, risks=risks)
    state_version = _formal_state_version(
        command=command,
        status=status,
        risks=risks,
        preview_result=preview_result,
    )
    token = _preview_token(
        command_hash=command["command_hash"],
        formal_state_version=state_version,
        status=status,
    )
    return OwnerPreviewV1(
        schema_version=OWNER_PREVIEW_VERSION,
        status=status,
        normalized_command=command,
        formal_state_version=state_version,
        idempotency_key=candidate.idempotency_key,
        risks=risks,
        expected_tables=expected_tables,
        readback_plan={
            "source_refs": list(candidate.source_refs),
            "expected_tables": list(expected_tables),
            "owner_record_type": candidate.owner_record_type,
        },
        command_hash=command["command_hash"],
        contract_fingerprint=runtime_fingerprint(),
        preview_token=token,
        preview_result=preview_result,
    )


async def preview_owner_candidates(db: AsyncSession, *, candidate: CompiledCandidateV1, preview_command):
    """Preview a proposal's independent Owner commands before publishing decisions."""
    policy = compiler_policy().owner
    partition = (policy.partition_growth_owner_preview if candidate.record_type == "growth_daily_log"
                 else policy.partition_processing_owner_preview)
    if partition is None:
        return [(candidate, await preview_command(db, candidate=candidate))]
    return await partition(db, candidate=candidate, preview_command=preview_command)


async def preview_consumed_decision_recovery(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    decision_id: str,
) -> OwnerPreviewV1:
    """Re-preview one exact consumed Decision against current formal state.

    Normal Owner preview intentionally short-circuits a consumed Decision as a
    duplicate.  That protects ordinary idempotent delivery, but it cannot
    detect a later sibling command that accidentally removed an earlier
    command's rows.  Recovery is therefore a separate, fail-closed Owner path:
    the caller must name the exact consumed Decision and its persisted command
    hash must still match the normalized command before any writer can run.
    """

    decision = await get_decision(decision_id)
    if decision is not None and (decision.state != "consumed" or decision.action != "write"):
        decision = None
    if decision is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_consumed_decision_missing"
        )
    if (
        decision.source_key != candidate.source_key
        or decision.record_type != candidate.record_type
    ):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_decision_identity_mismatch"
        )

    try:
        decision_payload = json.loads(decision.decision_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_decision_payload_invalid"
        ) from exc
    raw_authorized_command = decision_payload.get("owner_command")
    if not isinstance(raw_authorized_command, dict):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_authorized_command_missing"
        )
    if (
        decision_payload.get("owner_command_hash")
        != decision.observed_facts_hash
        or raw_authorized_command.get("command_hash")
        != decision.observed_facts_hash
    ):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_persisted_command_hash_mismatch"
        )
    authorized_command_payload = {
        key: value
        for key, value in raw_authorized_command.items()
        if key not in {"command_hash", "_normalization_risks"}
    }
    authorized_command_payload["runtime_fingerprint"] = (
        runtime_fingerprint()
    )
    try:
        authorized_command = OwnerCommandV1.from_mapping(
            authorized_command_payload,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_authorized_command_invalid"
        ) from exc
    if dict(candidate.command) != dict(authorized_command):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_candidate_command_mismatch"
        )

    command = await _normalize_owner_command(db, candidate=candidate)
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_runtime_record_missing"
        )
    owner = (
        get_business_write_owner(spec.owner_record_type or "")
        if spec.owner_record_type
        else None
    )
    expected_tables = tuple(owner.business_fact_tables) if owner else ()
    risks = _normalized_owner_risks(candidate=candidate, command=command)
    preview_result: dict[str, Any] | None = None
    if retry := await _verified_material_retry(db, candidate, command, risks, decision=decision):
        risks, preview_result, status = (), retry, "duplicate"
    elif risks:
        status = "blocked"
    else:
        preview_result = await _simulate_writer(
            db,
            candidate=candidate,
            command=command,
        )
        error = _result_error(preview_result)
        if error:
            raise BusinessAgentOwnerTechnicalError(
                f"owner_recovery_preview_error:{error}"
            )
        if _result_has_effect(
            preview_result,
            record_type=candidate.record_type,
        ):
            status = "ready"
        elif _result_is_duplicate(
            candidate.record_type,
            preview_result,
        ):
            status = "duplicate"
        else:
            raise BusinessAgentOwnerTechnicalError(
                "owner_recovery_preview_no_effect:"
                f"{_result_blocking_detail(preview_result)}"
            )
    risks = _owner_answerable_risks(candidate=candidate, command=command, risks=risks)
    state_version = _formal_state_version(
        command=command,
        status=status,
        risks=risks,
        preview_result=preview_result,
    )
    return OwnerPreviewV1(
        schema_version=OWNER_PREVIEW_VERSION,
        status=status,
        normalized_command=command,
        formal_state_version=state_version,
        idempotency_key=candidate.idempotency_key,
        risks=risks,
        expected_tables=expected_tables,
        readback_plan={
            "source_refs": list(candidate.source_refs),
            "expected_tables": list(expected_tables),
            "owner_record_type": candidate.owner_record_type,
            "authorized_consumed_decision_id": decision_id,
        },
        command_hash=command["command_hash"],
        contract_fingerprint=runtime_fingerprint(),
        preview_token=_preview_token(
            command_hash=command["command_hash"],
            formal_state_version=state_version,
            status=status,
        ),
        preview_result=preview_result,
    )


def _auto_alias_entries(command: dict[str, Any]) -> Any:
    evidence = command.get("evidence")
    return (
        evidence.get(MASTER_DATA_AUTO_ALIASES_KEY)
        if isinstance(evidence, dict)
        else None
    )


async def _remember_auto_aliases(
    db: AsyncSession,
    *,
    command: dict[str, Any],
    source_refs: list[str],
) -> None:
    """Remember the near-name resolutions this successful write relied on."""

    entries = _auto_alias_entries(command)
    if not entries:
        return
    await compiler_policy().context_data.remember_master_data_resolutions(
        db,
        entries,
        source_ref=",".join(source_refs),
    )


async def apply_owner_command(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
) -> OwnerApplyResultV1:
    from backend.config import settings
    if settings.generic_runtime:
        # 第零批只开放核对与预览。执行权由经办人确认口持有，模型不能升级为经办人。
        from backend.routers.auth import has_verified_edit
        if not has_verified_edit():
            raise PermissionError("当前岗位仅可预览，须由有权限的经办人在站内确认")
    current = await preview_owner_command(db, candidate=candidate)
    if (
        current.preview_token != preview.preview_token
        or current.command_hash != preview.command_hash
    ):
        raise BusinessAgentOwnerStateChanged(
            "owner_state_changed_after_preview:"
            f"command_hash={preview.command_hash}|{current.command_hash},"
            f"formal_state_version={preview.formal_state_version}"
            f"|{current.formal_state_version}",
            risks=current.risks,
        )
    if current.status == "blocked":
        return OwnerApplyResultV1(
            schema_version="owner_apply_result.v1",
            status="blocked",
            command_hash=current.command_hash,
            preview_token=current.preview_token,
            owner_result={},
            risks=current.risks,
        )
    if current.status in {"duplicate", "context_only"}:
        return OwnerApplyResultV1(
            schema_version="owner_apply_result.v1",
            status=current.status,
            command_hash=current.command_hash,
            preview_token=current.preview_token,
            owner_result=current.preview_result or {},
        )

    nested = await db.begin_nested()
    try:
        result = await _invoke_writer(
            db,
            candidate=candidate,
            command=current.normalized_command,
        )
        await db.flush()
        error = _result_error(result)
        if error:
            _raise_migrated_permission_denial(result, error)
            spec = get_runtime_record_spec(
                candidate.record_type,
                agent_name=candidate.agent_name,
            )
            mapped = _owner_error_risk(
                error,
                error_code=result.get("error_code"),
                observed_value=result.get("observed_value"),
                risk_code=result.get("risk_code"),
                error_field=str(result.get("error_field") or "").strip() or None,
                source_refs=list(candidate.source_refs),
                allowed_codes=(
                    spec.review_risks if spec is not None else ()
                ),
            )
            await nested.rollback()
            partition = spec.review_partition if spec is not None else None
            if partition is not None and result.get(partition.rejection_result_key):
                mapped = partition.apply_rejection_risk(
                    result, source_refs=list(candidate.source_refs), allowed_codes=spec.review_risks,
                ) or mapped
                if mapped is not None:
                    result["rejected_from_preview_token"] = current.preview_token
                    risks = _owner_answerable_risks(candidate=candidate, command=current.normalized_command,
                                                    risks=(mapped,))
                    version = _formal_state_version(command=current.normalized_command, status="blocked",
                                                    risks=risks, preview_result=result)
                    rejected_preview = replace(
                        current, status="blocked", risks=risks, preview_result=result, formal_state_version=version,
                        preview_token=_preview_token(command_hash=current.command_hash,
                                                     formal_state_version=version, status="blocked"),
                    )
                    raise BusinessAgentOwnerStateChanged("owner_state_changed_during_apply", risks=risks,
                                                         rejected_preview=rejected_preview)
            if mapped is None:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_apply_unclassified_error:{error}"
                )
            raise BusinessAgentOwnerStateChanged(
                "owner_state_changed_during_apply",
                risks=(mapped,),
            )
        if not _result_has_effect(
            result,
            record_type=candidate.record_type,
        ):
            await nested.rollback()
            if _result_is_duplicate(candidate.record_type, result):
                raise BusinessAgentOwnerStateChanged(
                    "owner_became_duplicate_during_apply"
                )
            raise BusinessAgentOwnerTechnicalError(
                "owner_apply_no_effect:"
                f"{_result_blocking_detail(result)}"
            )
        await nested.commit()
    except Exception:
        if nested.is_active:
            await nested.rollback()
        raise
    return OwnerApplyResultV1(
        schema_version="owner_apply_result.v1",
        status="applied",
        command_hash=current.command_hash,
        preview_token=current.preview_token,
        owner_result=deepcopy(result),
    )


# Residual module literals kept in this platform file on purpose (D2 B.4
# inventory; all are dispatch keys or Owner state semantics, not business
# rules): the record_type branch keys below ("growth_daily_log",
# "material_inventory_event", ...) select which owner slot runs and mirror registry
# owner_record_type; the mail agent's branches resolve its name through the
# registry business-text catalog instead of a literal; the growth_daily_log
# context-reconcile call site in preview_owner_command is Owner state-machine
# semantics whose implementation is already slotted; the
# material_inventory_event special case in _result_is_duplicate stays here
# because a hook per site would cost more than the literal it replaces.
async def readback_owner_apply(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    apply_result: OwnerApplyResultV1,
) -> OwnerReadbackV1:
    policy = compiler_policy()
    owner_policy = policy.owner
    await db.flush()
    source_state: dict[str, Any]
    formal_probe: dict[str, Any]
    formal_verified: bool | None = None
    formal_mismatches: list[dict[str, Any]] = []
    if (
        is_semantic_agent_of_kind(candidate.agent_name, "mail")
        and candidate.record_type == "business_note"
    ):
        message = await _mail_message(db, preview.normalized_command)
        post_apply_preview = await owner_policy.preview_mail_business_note_source_link(
            db,
            candidate=candidate,
            command=preview.normalized_command,
        )
        owner_readback = apply_result.owner_result.get("readback")
        source_state = {
            "source_kind": "mail",
            "message_id": message.id,
            "status": message.status,
            "review_status": message.review_status,
        }
        formal_probe = {
            "strategy": "sales_return_case_source_link",
            "status": (
                post_apply_preview.get("status")
                if post_apply_preview is not None
                else None
            ),
            "return_case_id": apply_result.owner_result.get(
                "return_case_id"
            ),
            "source_id": (
                post_apply_preview.get("existing_source_id")
                if post_apply_preview is not None
                else None
            ),
            "source_link_command_hash": apply_result.owner_result.get(
                "source_link_command_hash"
            ),
            "expected_tables": list(preview.expected_tables),
        }
        formal_verified = bool(
            isinstance(owner_readback, dict)
            and owner_readback.get("verified") is True
            and post_apply_preview is not None
            and post_apply_preview.get("status") == "duplicate"
            and post_apply_preview.get("command_hash")
            == apply_result.owner_result.get("source_link_command_hash")
        )
    elif is_semantic_agent_of_kind(candidate.agent_name, "mail") and apply_result.owner_result.get("native_mail"):
        message = await _mail_message(db, preview.normalized_command)
        evidence = await owner_policy.preview_mail_evidence_link(
            db, message=message, record_type=candidate.record_type, command=preview.normalized_command,
        )
        targets = set(map(tuple, evidence.get("communication_targets") or ()))
        expected = set(map(tuple, apply_result.owner_result.get("communication_targets") or ()))
        name = evidence.get("communication")
        # 回读看往来记录确实挂上了这次的单据；退货类邮件的预览总报“就绪”（交退货案再核一遍），不看预览状态。
        formal_verified = bool(evidence.get("native_mail") and evidence["status"] in {"duplicate", "ready"}
                               and name == apply_result.owner_result.get("communication")
                               and expected and expected.issubset(targets))
        source_state = {"source_kind": "mail", "message_id": message.id, "status": message.status,
                        "review_status": message.review_status}
        formal_probe = {"strategy": "erpnext_communication", "name": name, "references": sorted(targets),
                        "status": "Linked" if formal_verified else evidence["status"]}
    elif is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        # 邮件挂接只记在 ERPNext 往来记录上（老挂接表不再写）：不是往来记录挂接的结果，回读一律不通过。
        message = await _mail_message(db, preview.normalized_command)
        source_state = {
            "source_kind": "mail",
            "message_id": message.id,
            "status": message.status,
            "review_status": message.review_status,
        }
        formal_probe = {"strategy": "erpnext_communication", "name": None, "references": [],
                        "status": "not_native_mail"}
        formal_verified = False
    else:
        message = await _wechat_message(db, preview.normalized_command)
        source_state = {
            "source_kind": "wechat",
            "message_id": message.id,
            "parsed_type": message.parsed_type,
            "parse_status": message.parse_status,
        }
        warehouse_event_id = apply_result.owner_result.get("event_id")
        if (
            candidate.record_type == "coating_outbound_processing"
            and apply_result.owner_result.get("type")
            == "coating_return_inbound"
        ):
            formal_probe, formal_verified = (
                await owner_policy.readback_coating_return_outcome_totals(
                    db,
                    preview=preview,
                    apply_result=apply_result,
                    message=message,
                    canonicalize_spec_text=policy.typed.canonicalize_spec_text,
                    finished_product_quality_totals=(
                        policy.services.finished_product_quality_totals
                    ),
                    owner_policy=owner_policy,
                )
            )
        elif candidate.record_type == "finished_product":
            formal_probe, formal_verified = (
                await owner_policy.readback_finished_product_quality_totals(
                    db,
                    preview=preview,
                    message=message,
                    canonicalize_spec_text=policy.typed.canonicalize_spec_text,
                    finished_product_quality_totals=(
                        policy.services.finished_product_quality_totals
                    ),
                )
            )
        elif (
            candidate.record_type
            in _warehouse_event_types(owner_policy)
            and apply_result.status == "applied"
            and str(warehouse_event_id or "").isdigit()
        ):
            formal_probe = await owner_policy.readback_warehouse_event_payload(
                record_type=candidate.record_type,
                payload=deepcopy(preview.normalized_command["payload"]),
                message=message,
                db=db,
                event_id=int(warehouse_event_id),
            )
            formal_probe["command_hash"] = preview.command_hash
            formal_probe["expected_tables"] = list(
                preview.expected_tables
            )
            formal_verified = bool(formal_probe.get("verified"))
        else:
            post_apply_preview = await preview_owner_command(
                db,
                candidate=candidate,
            )
            formal_probe = {
                "strategy": "owner_repreview",
                "status": post_apply_preview.status,
                "formal_state_version": (
                    post_apply_preview.formal_state_version
                ),
                "command_hash": post_apply_preview.command_hash,
                "expected_tables": list(
                    post_apply_preview.expected_tables
                ),
                "preview_result": post_apply_preview.preview_result,
            }
            required_statuses = (
                ("duplicate",)
                if review_partition_scope(
                    candidate.record_type,
                    preview.normalized_command,
                    agent_name=candidate.agent_name,
                )
                else _REPREVIEW_VERIFIED_STATUSES
            )
            if (
                apply_result.status == "applied"
                and post_apply_preview.status == "ready"
                and not review_partition_scope(
                    candidate.record_type,
                    preview.normalized_command,
                    agent_name=candidate.agent_name,
                )
            ):
                if candidate.record_type == "return_dispatch":
                    applied_case_id = (apply_result.owner_result or {}).get("return_case_id")
                    repreview_case_id = (
                        ((post_apply_preview.preview_result or {}).get("return_case_preview") or {})
                        .get("preview")
                        or {}
                    ).get("target_case_id")
                    if applied_case_id is not None and repreview_case_id == applied_case_id:
                        formal_probe["return_case_id"] = applied_case_id
                        required_statuses = (*required_statuses, "ready")
                else:
                    direct_erp_doc = await _verify_direct_erp_doc_submitted(apply_result.owner_result)
                    if direct_erp_doc is not None:
                        formal_probe["direct_erp_doc"] = direct_erp_doc
                        required_statuses = (*required_statuses, "ready")
            formal_mismatches = _repreview_readback_mismatches(
                preview,
                post_apply_preview,
                required_statuses=required_statuses,
            )
            # A blocked re-preview has no result to price; the failed readback
            # already carries its block reason through repreview_status.
            if not formal_mismatches and candidate.record_type == "sales_batch" and any(
                isinstance(entry, dict)
                and entry.get("pricing_input_unit_price") is not None
                for entry in preview.normalized_command["payload"].get("entries") or []
            ):
                pricing_readback = await owner_policy.readback_sales_batch_pricing(
                    db,
                    payload=preview.normalized_command["payload"],
                    message=message,
                    owner_result=apply_result.owner_result,
                    repreview_result=post_apply_preview.preview_result or {},
                    command_hash=preview.command_hash,
                    idempotency_key=candidate.idempotency_key,
                )
                formal_probe["sales_pricing"] = pricing_readback
                formal_mismatches.extend(
                    {"check": f"sales_pricing:{item['field']}", **item}
                    for item in pricing_readback["field_mismatches"]
                )
    if formal_verified is False:
        formal_mismatches.append(
            {
                "check": f"formal_probe:{formal_probe.get('strategy')}",
                "expected": "verified",
                "actual": formal_probe,
            }
        )
    mismatches = _apply_readback_mismatches(preview, apply_result) + formal_mismatches
    verified = not mismatches
    if (
        verified
        and apply_result.status == "applied"
        and _auto_alias_entries(preview.normalized_command)
    ):
        # Near-name resolutions become confirmed aliases only after the
        # readback verified the write.  Remembering them earlier changes the
        # master data the re-preview normalizes against (the alias is then an
        # exact match, so the command loses its auto-alias evidence and its
        # hash) and every first near-name write failed its own readback.
        await _remember_auto_aliases(
            db,
            command=preview.normalized_command,
            source_refs=list(candidate.source_refs),
        )
    return OwnerReadbackV1(
        schema_version="owner_readback.v1",
        status="verified" if verified else "failed",
        verified=verified,
        command_hash=preview.command_hash,
        expected_tables=preview.expected_tables,
        source_state=source_state,
        owner_result=apply_result.owner_result,
        formal_probe=formal_probe,
        mismatches=tuple(mismatches),
    )


# 写后回读严禁将未幂等落库的 "ready" / "context_reconcile_ready" 当成已验证通过（#4129）：
# 仅认已落库幂等态（duplicate / context_only）；
# 若写入结果显式返回了 erp_docname，另走注册组合能力直读 ERPNext 核实 docstatus == 1。
_REPREVIEW_VERIFIED_STATUSES = (
    "duplicate",
    "context_only",
)


async def _verify_direct_erp_doc_submitted(owner_result: dict[str, Any] | None) -> dict[str, Any] | None:
    """当写后重预览返回 ready 但写入结果显式带回 erp_docname 时，经组合能力直读 ERPNext 核实单据已提交（docstatus=1）。"""
    if not isinstance(owner_result, dict):
        return None
    docname = str(owner_result.get("erp_docname") or "").strip()
    doctype = str(owner_result.get("erp_doctype") or "").strip()
    if not docname or not doctype:
        return None
    from backend.architecture.profile_registry import get_runtime_registry

    erp_cls = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient")
    erp = erp_cls.from_settings()
    try:
        doc = await erp.get(doctype, docname, live=True)
    except Exception:
        return None
    finally:
        await erp.close()
    if not isinstance(doc, dict) or int(doc.get("docstatus") or 0) != 1:
        return None
    return {"doctype": doctype, "name": docname, "docstatus": 1}


def _apply_readback_mismatches(
    preview: OwnerPreviewV1,
    apply_result: OwnerApplyResultV1,
) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    if apply_result.command_hash != preview.command_hash:
        mismatches.append(
            {
                "check": "apply_command_hash",
                "expected": preview.command_hash,
                "actual": apply_result.command_hash,
            }
        )
    if apply_result.status not in {"applied", "duplicate", "context_only"}:
        mismatches.append(
            {
                "check": "apply_status",
                "expected": ["applied", "duplicate", "context_only"],
                "actual": apply_result.status,
            }
        )
    if apply_result.owner_result.get("error"):
        mismatches.append(
            {
                "check": "owner_result_error",
                "expected": None,
                "actual": apply_result.owner_result.get("error"),
            }
        )
    return mismatches


def _repreview_readback_mismatches(
    preview: OwnerPreviewV1,
    repreview: OwnerPreviewV1,
    *,
    required_statuses: tuple[str, ...],
) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    if repreview.status not in required_statuses:
        mismatches.append(
            {
                "check": "repreview_status",
                "expected": list(required_statuses),
                "actual": repreview.status,
                "risks": list(repreview.risks),
            }
        )
    if repreview.command_hash != preview.command_hash:
        mismatches.append(
            {
                "check": "repreview_command_hash",
                "expected": preview.command_hash,
                "actual": repreview.command_hash,
                "normalized_command_diff": _json_diff(
                    preview.normalized_command,
                    repreview.normalized_command,
                ),
            }
        )
    if repreview.expected_tables != preview.expected_tables:
        mismatches.append(
            {
                "check": "repreview_expected_tables",
                "expected": list(preview.expected_tables),
                "actual": list(repreview.expected_tables),
            }
        )
    return mismatches
