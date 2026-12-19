from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from .workflow_ledger_service import (
    attach_workflow_artifact,
    ensure_workflow_definition,
    finish_workflow_run,
    latest_workflow_run_output,
    record_workflow_step,
    start_workflow_run,
    workflow_run_to_dict,
)

CommandRunner = Callable[[Sequence[str], Path, int], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ReadonlyWorkflowSpec:
    workflow_id: str
    module: str
    title: str
    runner_ref: str
    script_registry_name: str
    command_args: tuple[str, ...]
    official_sources: tuple[str, ...]
    docs_refs: tuple[str, ...] = ("docs/current-contracts/workflow-ledger.md",)


READONLY_WORKFLOW_SPECS: dict[str, ReadonlyWorkflowSpec] = {
    "runtime_health.check": ReadonlyWorkflowSpec(
        workflow_id="runtime_health.check",
        module="ops",
        title="正式机 runtime health 巡检",
        runner_ref="scripts/check_tencent_live_runtime_health.py --json",
        script_registry_name="check_tencent_live_runtime_health.py",
        command_args=("scripts/check_tencent_live_runtime_health.py", "--json"),
        official_sources=("runtime_health_script", "supervisor_health_snapshot"),
        docs_refs=("docs/current-contracts/workflow-ledger.md", "docs/current-contracts/README.md"),
    ),
    "script_registry.contract_check": ReadonlyWorkflowSpec(
        workflow_id="script_registry.contract_check",
        module="ops",
        title="脚本 registry 合同检查",
        runner_ref="scripts/registry/script_registry.py --check",
        script_registry_name="script_registry.py",
        command_args=("scripts/registry/script_registry.py", "--check"),
        official_sources=("scripts/registry/scripts.json", "scripts/registry/script_registry.py"),
        docs_refs=("docs/current-contracts/workflow-ledger.md", "docs/current-contracts/script-index.md"),
    ),
    "documentation_history_snapshot.check": ReadonlyWorkflowSpec(
        workflow_id="documentation_history_snapshot.check",
        module="ops",
        title="文档历史快照治理检查",
        runner_ref="scripts/audits/check_documentation_history_snapshots.py --repo {repo}",
        script_registry_name="check_documentation_history_snapshots.py",
        command_args=("scripts/audits/check_documentation_history_snapshots.py", "--repo", "{repo}"),
        official_sources=("docs/history-snapshots", "scripts/audits/check_documentation_history_snapshots.py"),
        docs_refs=("docs/current-contracts/workflow-ledger.md", "docs/current-contracts/documentation-governance.md"),
    ),
}


def workflow_ids() -> tuple[str, ...]:
    return tuple(READONLY_WORKFLOW_SPECS)


def build_workflow_command(
    spec: ReadonlyWorkflowSpec,
    *,
    repo_root: Path,
    python_executable: str = sys.executable,
) -> list[str]:
    command = [python_executable]
    for token in spec.command_args:
        if token == "{repo}":
            command.append(str(repo_root))
        elif token.startswith("scripts/") and token.endswith((".py", ".sh")):
            command.append(str(repo_root / token))
        else:
            command.append(token)
    return command


def run_subprocess_command(
    command: Sequence[str],
    cwd: Path,
    timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds,
    )


def _truncate(text: str | None, limit: int = 1600) -> str:
    value = text or ""
    if len(value) <= limit:
        return value
    return f"{value[:limit]}... [truncated {len(value) - limit} chars]"


def _json_from_stdout(stdout: str) -> Any | None:
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _compact_json(value: Any, *, depth: int = 0) -> Any:
    if depth >= 3:
        if isinstance(value, (list, tuple, set)):
            return {"count": len(value)}
        if isinstance(value, dict):
            return {"keys": sorted(str(key) for key in value)[:20]}
        return value
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 24:
                result["_truncated_keys"] = len(value) - index
                break
            result[str(key)] = _compact_json(item, depth=depth + 1)
        return result
    if isinstance(value, list):
        return {"count": len(value), "sample": [_compact_json(item, depth=depth + 1) for item in value[:5]]}
    if isinstance(value, str):
        return _truncate(value, 240)
    return value


def command_output_summary(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    parsed = _json_from_stdout(completed.stdout)
    summary: dict[str, Any] = {
        "returncode": completed.returncode,
        "stdout_excerpt": _truncate(completed.stdout),
        "stderr_excerpt": _truncate(completed.stderr),
    }
    if parsed is not None:
        summary["json_summary"] = _compact_json(parsed)
    return summary


def _workflow_command_completed(
    *,
    spec: ReadonlyWorkflowSpec,
    completed: subprocess.CompletedProcess[str],
) -> bool:
    if completed.returncode == 0:
        return True
    if spec.workflow_id != "runtime_health.check" or completed.returncode != 2:
        return False
    payload = _json_from_stdout(completed.stdout)
    return bool(
        isinstance(payload, dict)
        and payload.get("status") == "critical"
        and isinstance(payload.get("reasons"), list)
        and payload.get("reasons")
    )


async def ensure_readonly_workflow_definitions(db: AsyncSession) -> list[str]:
    seeded: list[str] = []
    for spec in READONLY_WORKFLOW_SPECS.values():
        await ensure_workflow_definition(
            db,
            workflow_id=spec.workflow_id,
            module=spec.module,
            title=spec.title,
            owner="ops",
            trigger_kind="manual",
            runner_kind="script",
            runner_ref=spec.runner_ref,
            script_registry_name=spec.script_registry_name,
            data_change_kind="read_only",
            policy_snapshot="read_only",
            can_write_live=False,
            requires_clean_worktree=False,
            requires_live_db_backup=False,
            requires_operator_approval=False,
            official_sources=tuple(spec.official_sources),
            forbidden_sources=("live business table writes", "secret material"),
            docs_refs=spec.docs_refs,
            notes="只读 workflow 账本记录；不替代正式业务表，不作为实时业务数量来源。",
            is_active=True,
        )
        seeded.append(spec.workflow_id)
    return seeded


async def run_readonly_workflow(
    db: AsyncSession | None,
    *,
    workflow_id: str,
    repo_root: Path,
    environment: str = "local",
    actor_kind: str = "manual",
    actor_ref: str = "",
    trigger_ref: str = "",
    commit_short: str | None = None,
    backup_refs: Sequence[str] | None = None,
    timeout_seconds: int = 120,
    python_executable: str = sys.executable,
    command_runner: CommandRunner = run_subprocess_command,
    publish_resident_ai: bool = True,
    resident_ai_scope: str = settings.ops_attention_scope,
    resident_ai_publish_policy: str = "all",
) -> dict[str, Any]:
    try:
        spec = READONLY_WORKFLOW_SPECS[workflow_id]
    except KeyError as exc:
        raise ValueError(f"unsupported readonly workflow_id: {workflow_id}") from exc

    await ensure_readonly_workflow_definitions(db)
    command = build_workflow_command(spec, repo_root=repo_root, python_executable=python_executable)
    run = await start_workflow_run(
        db,
        workflow_id=workflow_id,
        environment=environment,
        actor_kind=actor_kind,
        actor_ref=actor_ref,
        trigger_ref=trigger_ref,
        commit_short=commit_short,
        input_summary={
            "command": command,
            "cwd": str(repo_root),
            "timeout_seconds": timeout_seconds,
            "readonly": True,
        },
        backup_refs=backup_refs,
    )
    try:
        completed = command_runner(command, repo_root, timeout_seconds)
        status = (
            "success"
            if _workflow_command_completed(spec=spec, completed=completed)
            else "failed"
        )
        summary = command_output_summary(completed)
        error_detail = None if status == "success" else _truncate(completed.stderr or completed.stdout, 2000)
    except subprocess.TimeoutExpired as exc:
        completed = subprocess.CompletedProcess(command, returncode=124, stdout=exc.stdout or "", stderr=exc.stderr or "")
        status = "failed"
        summary = {
            "returncode": 124,
            "stdout_excerpt": _truncate(str(exc.stdout or "")),
            "stderr_excerpt": _truncate(str(exc.stderr or "")),
            "timeout_seconds": timeout_seconds,
        }
        error_detail = f"workflow command timed out after {timeout_seconds}s"

    step = await record_workflow_step(
        db,
        run_id=run.id,
        step_key="readonly_script",
        title=spec.title,
        status=status,
        runner_ref=spec.runner_ref,
        output_ref=f"returncode={completed.returncode}",
        error_detail=error_detail,
    )
    await attach_workflow_artifact(
        db,
        run_id=run.id,
        step_id=step.id,
        artifact_type="json" if "json_summary" in summary else "log",
        artifact_ref=f"workflow://readonly/{workflow_id}/{run.id}/summary",
        storage_kind="inline_summary",
        redaction_level="summary_only",
        summary=summary,
    )
    await finish_workflow_run(
        db,
        run_id=run.id,
        status=status,
        output_summary=summary,
        error_category=None if status == "success" else "readonly_script_failed",
        error_detail=error_detail,
    )
    payload = workflow_run_to_dict(run)
    payload["command"] = command
    payload["step_id"] = step.id
    del publish_resident_ai, resident_ai_scope, resident_ai_publish_policy
    return payload
