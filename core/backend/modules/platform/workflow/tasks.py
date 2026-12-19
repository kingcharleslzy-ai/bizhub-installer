"""Durable, fenced task transitions owned by the existing workflow store.

No executor or customer policy lives here. Tasks are ERPNext "BizHub Workflow Run"
documents: every transition re-reads the whole document and saves it with its
read-time ``modified`` stamp, so a concurrent change is refused (compare-and-save).
The task write is not part of the caller's SQLite transaction any more; callers
commit their own rows first and transition the task afterwards.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Mapping
from uuid import uuid4

from . import workflow_ledger_service as ledger
from .workflow_ledger_service import WorkflowRunRecord, ensure_workflow_definition, start_workflow_run
from backend.timeutils import utc_now


class TaskConflict(ValueError):
    """The task is occupied, expired, or no longer owned by this executor."""


class TaskAccessError(PermissionError):
    """The current Host identity cannot access this task."""


@dataclass(frozen=True)
class TaskClaim:
    run_id: int
    token: str
    actor_ref: str
    scope: str


def _now() -> float:
    return datetime.now(timezone.utc).timestamp()


def _encode(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _state(run: WorkflowRunRecord) -> dict[str, Any]:
    try:
        payload = json.loads(run.output_summary_json)
        state = payload["task"]
        valid = (
            isinstance(state, dict) and state["version"] == 1
            and isinstance(state["scope"], str) and bool(state["scope"])
            and isinstance(state["checkpoint"], dict)
            and isinstance(state["token"], str)
            and math.isfinite(float(state["lease_until"]))
            and isinstance(state["revision"], int) and state["revision"] >= 0
        )
    except (ValueError, TypeError, KeyError):
        valid = False
    if not valid:
        raise TaskConflict("invalid durable task state")
    return state


def _checked(run: WorkflowRunRecord | None, *, workflow_id: str, actor_ref: str, scope: str) -> dict[str, Any]:
    if run is None or not actor_ref or run.workflow_id != workflow_id or run.actor_ref != actor_ref:
        raise TaskAccessError("task is unavailable for this identity")
    state = _state(run)
    if state["scope"] != scope:
        raise TaskAccessError("task belongs to another instance or module configuration")
    return deepcopy(state)


async def read_task(
    db: Any, *, run_id: int, workflow_id: str, actor_ref: str, scope: str,
) -> tuple[WorkflowRunRecord, dict[str, Any]]:
    run = await ledger.get_workflow_run(run_id)
    return run, _checked(run, workflow_id=workflow_id, actor_ref=actor_ref, scope=scope)


async def list_tasks(
    db: Any, *, workflow_id: str, actor_ref: str, scope: str, statuses: tuple[str, ...] | None = None,
    trigger_refs: tuple[str, ...] | list[str] | None = None, trigger_prefix: str | None = None,
    order_by: str = "name desc", limit: int | None = None,
) -> list[tuple[WorkflowRunRecord, dict[str, Any]]]:
    """Read-only listing of one identity's tasks with their fenced state (same checks as ``read_task``)."""
    runs = await ledger.list_workflow_runs(
        workflow_id=workflow_id, actor_ref=actor_ref, environment=scope, statuses=statuses,
        trigger_refs=trigger_refs, trigger_prefix=trigger_prefix, order_by=order_by, limit=limit,
    )
    return [(run, _checked(run, workflow_id=workflow_id, actor_ref=actor_ref, scope=scope)) for run in runs]


def request_dedupe_key(*, workflow_id: str, actor_ref: str, scope: str, request_key: str) -> str:
    """防重键：流程＋发起方＋环境＋触发的指纹（原来按这四栏查重）。"""
    payload = json.dumps([workflow_id, actor_ref, scope, request_key], ensure_ascii=False, separators=(",", ":"))
    return "task:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _existing_request(dedupe_key: str, task_input: Mapping[str, Any]) -> WorkflowRunRecord | None:
    found = await ledger.list_workflow_runs(dedupe_key=dedupe_key, order_by="name desc", limit=1)
    if not found:
        return None
    existing = found[0]
    if json.loads(existing.input_summary_json) != dict(task_input):
        raise TaskConflict("request key belongs to another task input")
    return existing


async def enqueue_task(
    db: Any, *, workflow_id: str, actor_ref: str, scope: str,
    task_input: Mapping[str, Any], checkpoint: Mapping[str, Any],
    request_key: str | None = None,
) -> WorkflowRunRecord:
    if not actor_ref or not scope:
        raise TaskAccessError("a verified Host identity and scope are required")
    dedupe_key = None
    if request_key is not None:
        if not request_key.strip():
            raise ValueError("request_key must not be empty")
        if ledger.workflow_definition(workflow_id) is None:
            raise TaskConflict("workflow definition is unavailable")
        # The unique dedupe key replaces the old definition-row lock: the
        # first insert wins, a racing second insert is refused and reads it back.
        dedupe_key = request_dedupe_key(workflow_id=workflow_id, actor_ref=actor_ref, scope=scope,
                                        request_key=request_key)
        existing = await _existing_request(dedupe_key, task_input)
        if existing is not None:
            return existing
    doc = ledger._run_doc(
        workflow_id=workflow_id, environment=scope, actor_kind="authenticated", actor_ref=actor_ref,
        trigger_ref=request_key or "", commit_short=None, input_summary=task_input, backup_refs=None,
        status="queued", started_at=None,
    )
    doc["output_summary_json"] = _encode({"task": {
        "version": 1, "scope": scope, "revision": 0, "token": "",
        "lease_until": 0.0, "checkpoint": dict(checkpoint),
    }})
    if dedupe_key is not None:
        doc["dedupe_key"] = dedupe_key
    try:
        return await ledger.insert_workflow_run(doc)
    except ledger.WorkflowLedgerUnavailable:
        if dedupe_key is not None and (existing := await _existing_request(dedupe_key, task_input)) is not None:
            return existing  # 同一请求同时来了两次：唯一的防重键挡住后一次，读回先建的那张
        raise


async def _transition(
    db: Any, run: WorkflowRunRecord, state: dict[str, Any], *, status: str,
) -> None:
    if run.doc is None:
        raise TaskConflict("task changed during transition")
    state["revision"] += 1
    doc = dict(run.doc)
    doc.update(
        output_summary_json=_encode({"task": state}), status=status,
        finished_at=ledger._site(utc_now()) if status in {"success", "warning", "failed", "blocked"} else None,
    )
    try:
        await ledger.save_workflow_run_doc(doc)
    except ledger.WorkflowRunConflict as exc:
        raise TaskConflict("task changed during transition") from exc


async def claim_task(
    db: Any, *, run_id: int, workflow_id: str, actor_ref: str, scope: str,
    lease_seconds: float = 30, reopen_blocked: bool = False,
) -> tuple[TaskClaim, dict[str, Any]]:
    if not math.isfinite(lease_seconds) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be finite and positive")
    run, state = await read_task(db, run_id=run_id, workflow_id=workflow_id, actor_ref=actor_ref, scope=scope)
    # "abandoned" is the sweep's terminal verdict on a dead executor, not on
    # the task: the same request key may reclaim it, and a checkpoint that had
    # already started still forces the readback fence downstream.
    # "blocked" waits on a code fix; its consumer may reopen the same task once one ships.
    if run.status not in {"queued", "running", "abandoned"} and not (reopen_blocked and run.status == "blocked"):
        raise TaskConflict("task is already terminal")
    if run.status != "abandoned" and state["token"] and state["lease_until"] > _now():
        raise TaskConflict("task already has an active executor")
    token = uuid4().hex
    # lease_seconds feeds the server-side stale-run sweep's grace window.
    state.update(token=token, lease_until=_now() + lease_seconds, lease_seconds=lease_seconds)
    await _transition(db, run, state, status="running")
    return TaskClaim(run_id, token, actor_ref, scope), deepcopy(state["checkpoint"])


async def checkpoint_task(
    db: Any, *, claim: TaskClaim, workflow_id: str,
    updates: Mapping[str, Any] | None = None, lease_seconds: float = 30,
    status: str = "running",
) -> dict[str, Any]:
    if status not in {"running", "queued", "success", "warning", "failed", "blocked"}:
        raise ValueError("unsupported task transition")
    if not math.isfinite(lease_seconds) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be finite and positive")
    run, state = await read_task(
        db, run_id=claim.run_id, workflow_id=workflow_id,
        actor_ref=claim.actor_ref, scope=claim.scope,
    )
    if run.status != "running" or state["token"] != claim.token or state["lease_until"] <= _now():
        raise TaskConflict("executor lost its task lease")
    state["checkpoint"].update(deepcopy(dict(updates or {})))
    state["lease_until"] = _now() + lease_seconds if status == "running" else 0.0
    if status != "running":
        state["token"] = ""
    await _transition(db, run, state, status=status)
    return deepcopy(state["checkpoint"])
