from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.workflow.public import (
    attach_workflow_artifact,
    ensure_workflow_definition,
    finish_workflow_run,
    link_workflow_business_entity,
    record_workflow_step,
    start_workflow_run,
    workflow_run_to_dict,
)

LIVE_DATA_CORRECTION_WORKFLOW_ID = "live_data_correction.manual"
LIVE_DATA_CORRECTION_SCHEMA_VERSION = "live_data_correction.workflow_record.v1"

_SENSITIVE_KEY_RE = re.compile(r"(password|passwd|pwd|secret|token|api[_-]?key|cookie|authorization)", re.I)
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(bearer\s+[a-z0-9._~+/=-]{8,}|sk-[a-z0-9_-]{12,}|"
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|cookie|authorization)\s*[:=]\s*[^\s,;]+)"
)


class LiveDataCorrectionWorkflowError(ValueError):
    pass


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _hash(value: Any, *, length: int = 16) -> str:
    return hashlib.sha256(_stable_json(value).encode("utf-8")).hexdigest()[:length]


def _clean_text(value: Any, *, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def _redact_string(value: str) -> str:
    return _SENSITIVE_VALUE_RE.sub("[redacted]", value)


def _redact_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SENSITIVE_KEY_RE.search(key_text):
                redacted[key_text] = "[redacted]"
            else:
                redacted[key_text] = _redact_payload(item)
        return redacted
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_payload(item) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


def _as_dict(value: Mapping[str, Any] | None, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise LiveDataCorrectionWorkflowError(f"{name} must be an object")
    return dict(value)


def _validated_business_link(value: Mapping[str, Any], *, index: int) -> dict[str, Any]:
    row = _as_dict(value, name=f"business_links[{index}]")
    table_name = _clean_text(row.get("table_name"), limit=120)
    row_id = _clean_text(row.get("row_id"), limit=120)
    entity_type = _clean_text(row.get("entity_type") or table_name, limit=80)
    entity_id = _clean_text(row.get("entity_id") or row_id, limit=160)
    if not table_name or not row_id:
        raise LiveDataCorrectionWorkflowError(f"business_links[{index}] requires table_name and row_id")
    if not entity_type or not entity_id:
        raise LiveDataCorrectionWorkflowError(f"business_links[{index}] requires entity_type/entity_id")
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "table_name": table_name,
        "row_id": row_id,
        "source_message_id": _clean_text(row.get("source_message_id"), limit=120) or None,
        "relationship": _clean_text(row.get("relationship") or "corrected", limit=40),
        "summary": _redact_payload(_as_dict(row.get("summary"), name=f"business_links[{index}].summary")),
    }


def _validated_artifact(value: Mapping[str, Any], *, index: int) -> dict[str, Any]:
    row = _as_dict(value, name=f"artifacts[{index}]")
    artifact_ref = _clean_text(row.get("artifact_ref"), limit=800)
    if not artifact_ref:
        raise LiveDataCorrectionWorkflowError(f"artifacts[{index}] requires artifact_ref")
    return {
        "artifact_type": _clean_text(row.get("artifact_type") or "other", limit=40),
        "storage_kind": _clean_text(row.get("storage_kind") or "path", limit=40),
        "artifact_ref": artifact_ref,
        "checksum": _clean_text(row.get("checksum"), limit=128) or None,
        "redaction_level": _clean_text(row.get("redaction_level") or "summary_only", limit=40),
        "summary": _redact_payload(_as_dict(row.get("summary"), name=f"artifacts[{index}].summary")),
    }


def _normalized_sequence(values: Sequence[Mapping[str, Any]] | None, *, item_name: str) -> list[Mapping[str, Any]]:
    if values is None:
        return []
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise LiveDataCorrectionWorkflowError(f"{item_name} must be a list")
    return list(values)


async def ensure_live_data_correction_workflow_definition(db: AsyncSession):
    return await ensure_workflow_definition(
        db,
        workflow_id=LIVE_DATA_CORRECTION_WORKFLOW_ID,
        module="ops",
        title="人工 live 数据修正登记",
        owner="codex-live-data-correction",
        trigger_kind="manual",
        runner_kind="script",
        runner_ref="scripts/record_live_data_correction.py",
        script_registry_name="record_live_data_correction.py",
        data_change_kind="live_write",
        policy_snapshot="live_write_possible",
        can_write_live=True,
        requires_clean_worktree=True,
        requires_live_db_backup=True,
        requires_operator_approval=True,
        official_sources=(
            "ERPNext BizHub Workflow Run（步骤、产物、业务挂接）",
            "live SQLite corrected business rows",
            "authenticated live API readback",
        ),
        forbidden_sources=(
            "unconfirmed business truth",
            "workflow as current business quantity",
            "password/token/secret material",
        ),
        docs_refs=(
            "docs/current-contracts/workflow-ledger.md",
            "docs/current-contracts/bizhub-multi-agent-mcp.md",
        ),
        notes=(
            "只登记人工确认的数据修正证据和受影响业务行；不执行业务表写入。"
            "当前业务事实仍以 live SQLite、正式 API 和 projection 为准。"
        ),
        is_active=True,
    )


async def record_live_data_correction_workflow(
    db: AsyncSession,
    *,
    summary: str,
    reason: str = "",
    environment: str = "local",
    actor_kind: str = "manual",
    actor_ref: str = "",
    trigger_ref: str = "manual",
    commit_short: str | None = None,
    backup_refs: Sequence[str] | None = None,
    verification: Mapping[str, Any] | None = None,
    changed_rows: Sequence[Mapping[str, Any]] | None = None,
    business_links: Sequence[Mapping[str, Any]] | None = None,
    artifacts: Sequence[Mapping[str, Any]] | None = None,
    status: str = "success",
) -> dict[str, Any]:
    clean_summary = _clean_text(summary, limit=220)
    if not clean_summary:
        raise LiveDataCorrectionWorkflowError("summary is required")
    clean_reason = _clean_text(reason, limit=1200)
    backup_ref_rows = [_clean_text(item, limit=800) for item in list(backup_refs or []) if _clean_text(item, limit=800)]
    if environment == "tencent_live" and not backup_ref_rows:
        raise LiveDataCorrectionWorkflowError("backup_refs is required for tencent_live data correction records")

    normalized_changed_rows = [
        _redact_payload(_as_dict(item, name=f"changed_rows[{index}]"))
        for index, item in enumerate(_normalized_sequence(changed_rows, item_name="changed_rows"))
    ]
    normalized_links = [
        _validated_business_link(item, index=index)
        for index, item in enumerate(_normalized_sequence(business_links, item_name="business_links"))
    ]
    normalized_artifacts = [
        _validated_artifact(item, index=index)
        for index, item in enumerate(_normalized_sequence(artifacts, item_name="artifacts"))
    ]
    verification_payload = _redact_payload(_as_dict(verification, name="verification"))

    await ensure_live_data_correction_workflow_definition(db)
    input_summary = {
        "schema_version": LIVE_DATA_CORRECTION_SCHEMA_VERSION,
        "summary": clean_summary,
        "reason": clean_reason,
        "changed_rows": normalized_changed_rows,
        "business_link_count": len(normalized_links),
        "artifact_count": len(normalized_artifacts) + len(backup_ref_rows),
        "records_existing_correction": True,
        "business_fact_write_performed_by_recorder": False,
        "current_fact_priority": "live SQLite / formal API / projection",
        "payload_hash": _hash(
            {
                "summary": clean_summary,
                "reason": clean_reason,
                "changed_rows": normalized_changed_rows,
                "business_links": normalized_links,
                "artifacts": normalized_artifacts,
                "verification": verification_payload,
            }
        ),
    }
    run = await start_workflow_run(
        db,
        workflow_id=LIVE_DATA_CORRECTION_WORKFLOW_ID,
        environment=environment,
        actor_kind=actor_kind,
        actor_ref=actor_ref,
        trigger_ref=trigger_ref,
        commit_short=commit_short,
        input_summary=input_summary,
        backup_refs=backup_ref_rows,
        status="running",
    )
    step = await record_workflow_step(
        db,
        run_id=run.id,
        step_key="record_correction_evidence",
        title="登记人工数据修正证据",
        status=status,
        runner_ref="scripts/record_live_data_correction.py",
        input_ref=input_summary["payload_hash"],
        output_ref=f"workflow_run:{run.id}",
    )
    artifact_count = 0
    for backup_ref in backup_ref_rows:
        await attach_workflow_artifact(
            db,
            run_id=run.id,
            step_id=step.id,
            artifact_type="db_backup",
            storage_kind="path",
            artifact_ref=backup_ref,
            redaction_level="path_only",
            summary={"role": "pre_workflow_record_backup", "quick_check_required": True},
        )
        artifact_count += 1
    for artifact in normalized_artifacts:
        await attach_workflow_artifact(db, run_id=run.id, step_id=step.id, **artifact)
        artifact_count += 1
    for link in normalized_links:
        await link_workflow_business_entity(db, run_id=run.id, **link)

    output_summary = {
        "schema_version": LIVE_DATA_CORRECTION_SCHEMA_VERSION,
        "summary": clean_summary,
        "reason": clean_reason,
        "verification": verification_payload,
        "business_link_count": len(normalized_links),
        "artifact_count": artifact_count,
        "business_fact_write_performed_by_recorder": False,
        "current_fact_priority": "live SQLite / formal API / projection",
        "supersession_rule": "later correction workflow runs can supersede or retract earlier historical context",
    }
    await finish_workflow_run(
        db,
        run_id=run.id,
        status=status,
        output_summary=output_summary,
        artifact_count=artifact_count,
    )
    return {
        **workflow_run_to_dict(run),
        "schema_version": LIVE_DATA_CORRECTION_SCHEMA_VERSION,
        "business_links": normalized_links,
        "artifacts": normalized_artifacts,
        "verification": verification_payload,
    }
