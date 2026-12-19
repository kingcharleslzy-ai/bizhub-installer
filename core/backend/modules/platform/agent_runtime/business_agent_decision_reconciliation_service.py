"""Reconcile stale Business Agent Decision and SourceCluster audit state.

Business facts, messages, reviews, and mail links are read-only inputs.  A
SourceCluster is closed only when its complete persisted coverage is present
and every referenced Decision is already terminal (or becomes terminal in the
same transaction).
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import require_mail_channel

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import load_source_message
from backend.timeutils import utc_now
from .business_agent_decision_v2_service import TERMINAL_STATES
from .business_agent_history_projection_service import (
    ACTIVE_DECISION_STATES,
    decision_storage_payload_for_reconciliation,
)
from .business_agent_registry import stable_json
from .source_cluster_store import (
    BLOB_FIELDS,
    SourceClusterMemberRecord,
    SourceClusterRecord,
    list_clusters,
    save_cluster_where,
)
from .read_decision_store import get_decisions, list_decisions, save_decision_where
from .review_todo_store import list_reviews


DECISION_RECONCILIATION_VERSION = "business_agent_decision_reconciliation.v3"
SOURCE_CLUSTER_RECONCILIATION_VERSION = (
    "business_agent_source_cluster_reconciliation.v1"
)
SOURCE_CLUSTER_RECONCILABLE_STATES = {
    "awaiting_owner_apply",
    "promotion_running",
}
SOURCE_CLUSTER_UNRESOLVED_MEMBER_STATES = {
    "awaiting_owner_apply",
    "promotion_running",
    "retry_pending",
    "review_pending",
}
WECHAT_TERMINAL_STATUSES = {"imported", "reviewed", "skipped", "recalled"}
WECHAT_HUMAN_TERMINAL_REVIEW_STATUSES = {
    "approved",
    "rejected",
    "modified",
    "retracted",
}
WECHAT_TERMINAL_REVIEW_STATUSES = (
    WECHAT_HUMAN_TERMINAL_REVIEW_STATUSES | {"superseded"}
)
WECHAT_OPEN_REVIEW_STATUSES = {"pending", "review_failed"}
MAIL_TERMINAL_STATUSES = {"approved", "applied", "skipped", "rejected"}


def _json_object(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _cluster_blocker(
    row: SourceClusterRecord,
    *,
    reason: str,
    decision_ids: list[str] | None = None,
    missing_decision_ids: list[str] | None = None,
    active_decision_ids: list[str] | None = None,
    source_refs: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "cluster_row_id": row.id,
        "cluster_id": row.cluster_id,
        "agent_name": row.agent_name,
        "business_date": row.business_date,
        "current_status": row.status,
        "reason": reason,
        "decision_ids": decision_ids or [],
        "missing_decision_ids": missing_decision_ids or [],
        "active_decision_ids": active_decision_ids or [],
        "source_refs": source_refs or [],
    }


async def _plan_terminal_source_cluster_reconciliation(
    db: AsyncSession,
    *,
    planned_decision_states: dict[str, str],
    limit: int,
    now: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    rows = await list_clusters(
        statuses=sorted(SOURCE_CLUSTER_RECONCILABLE_STATES),
        blobs=BLOB_FIELDS,
        limit=limit,
        members=True,
    )
    if not rows:
        return [], [], 0

    # 成员随批次一起读回（已按序号排好）。
    members_by_cluster: dict[int, list[SourceClusterMemberRecord]] = {
        int(row.id): list(row.members) for row in rows
    }

    parsed_outputs: dict[int, dict[str, Any] | None] = {}
    decision_ids_by_cluster: dict[int, list[str]] = {}
    all_decision_ids: set[str] = set()
    for row in rows:
        output = _json_object(row.result_json)
        parsed_outputs[int(row.id)] = output
        executions = output.get("executions") if output is not None else None
        decision_ids: list[str] = []
        if isinstance(executions, list):
            for execution in executions:
                if not isinstance(execution, dict):
                    continue
                decision_id = str(execution.get("decision_id") or "").strip()
                if decision_id:
                    decision_ids.append(decision_id)
                    all_decision_ids.add(decision_id)
        decision_ids_by_cluster[int(row.id)] = list(dict.fromkeys(decision_ids))

    decisions = await get_decisions(all_decision_ids)

    candidates: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    for row in rows:
        row_id = int(row.id)
        output = parsed_outputs[row_id]
        decision_ids = decision_ids_by_cluster[row_id]
        executions = output.get("executions") if output is not None else None
        if output is None or not isinstance(executions, list) or not executions:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_result_payload_invalid",
                    decision_ids=decision_ids,
                )
            )
            continue
        if any(
            not isinstance(execution, dict)
            or not str(execution.get("decision_id") or "").strip()
            for execution in executions
        ):
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_execution_decision_id_missing",
                    decision_ids=decision_ids,
                )
            )
            continue
        if not decision_ids:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_has_no_decisions",
                )
            )
            continue
        missing_decision_ids = sorted(
            decision_id
            for decision_id in decision_ids
            if decision_id not in decisions
        )
        if missing_decision_ids:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_decision_missing",
                    decision_ids=decision_ids,
                    missing_decision_ids=missing_decision_ids,
                )
            )
            continue
        effective_states = {
            decision_id: str(
                planned_decision_states.get(
                    decision_id,
                    decisions[decision_id].state,
                )
            )
            for decision_id in decision_ids
        }
        active_decision_ids = sorted(
            decision_id
            for decision_id, state in effective_states.items()
            if state not in TERMINAL_STATES
        )
        if active_decision_ids:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_decisions_not_terminal",
                    decision_ids=decision_ids,
                    active_decision_ids=active_decision_ids,
                )
            )
            continue
        if (
            row.status == "promotion_running"
            and row.lease_expires_at is not None
            and row.lease_expires_at > now
        ):
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_promotion_lease_active",
                    decision_ids=decision_ids,
                )
            )
            continue
        manifest = _json_object(row.manifest_json)
        coverage = _json_object(row.coverage_json)
        row_members = members_by_cluster.get(row_id, [])
        manifest_sources = (
            manifest.get("sources") if manifest is not None else None
        )
        manifest_parts = manifest.get("parts") if manifest is not None else None
        manifest_source_refs = [
            str(item.get("source_ref") or "")
            for item in manifest_sources or []
            if isinstance(item, dict)
        ]
        manifest_part_refs = [
            str(item.get("part_ref") or "")
            for item in manifest_parts or []
            if isinstance(item, dict)
        ]
        expected_source_refs = [
            str(item) for item in (coverage or {}).get("expected_source_refs") or []
        ]
        processed_source_refs = [
            str(item) for item in (coverage or {}).get("processed_source_refs") or []
        ]
        expected_part_refs = [
            str(item) for item in (coverage or {}).get("expected_part_refs") or []
        ]
        processed_part_refs = [
            str(item) for item in (coverage or {}).get("processed_part_refs") or []
        ]
        member_source_refs = [str(member.source_ref) for member in row_members]
        source_status_refs = set(
            str(item) for item in (coverage or {}).get("source_status", {})
        )
        if (
            manifest is None
            or coverage is None
            or not isinstance(manifest_sources, list)
            or not isinstance(manifest_parts, list)
            or int(row.expected_source_count or 0)
            != int(row.processed_source_count or 0)
            or int(row.expected_part_count or 0)
            != int(row.processed_part_count or 0)
            or len(row_members) != int(row.expected_source_count or 0)
            or len(set(manifest_source_refs)) != len(manifest_source_refs)
            or len(set(manifest_part_refs)) != len(manifest_part_refs)
            or len(set(expected_source_refs)) != len(expected_source_refs)
            or len(set(expected_part_refs)) != len(expected_part_refs)
            or set(manifest_source_refs) != set(expected_source_refs)
            or set(expected_source_refs) != set(processed_source_refs)
            or set(expected_source_refs) != set(member_source_refs)
            or set(expected_source_refs) != source_status_refs
            or set(manifest_part_refs) != set(expected_part_refs)
            or set(expected_part_refs) != set(processed_part_refs)
            or len(expected_source_refs) != int(row.expected_source_count or 0)
            or len(expected_part_refs) != int(row.expected_part_count or 0)
            or list(coverage.get("missing_source_refs") or [])
            or list(coverage.get("missing_part_refs") or [])
        ):
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_coverage_incomplete",
                    decision_ids=decision_ids,
                )
            )
            continue

        technical_failures = [
            item
            for item in output.get("technical_failures") or []
            if isinstance(item, dict)
        ]
        retryable_failures = [
            item for item in technical_failures if bool(item.get("retryable"))
        ]
        if retryable_failures:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_retryable_failure_still_open",
                    decision_ids=decision_ids,
                    source_refs=sorted(
                        {
                            str(source_ref)
                            for failure in retryable_failures
                            for source_ref in failure.get("source_refs") or []
                            if str(source_ref)
                        }
                    ),
                )
            )
            continue

        resolved_source_refs: set[str] = set()
        next_executions: list[dict[str, Any]] = []
        for execution in executions:
            decision_id = str(execution["decision_id"])
            decision = decisions[decision_id]
            next_execution = dict(execution)
            next_execution["decision_state"] = effective_states[decision_id]
            if effective_states[decision_id] == "consumed":
                stored = decision_storage_payload_for_reconciliation(decision)
                if stored.get("readback") is not None:
                    next_execution["readback"] = stored.get("readback")
            next_execution["lifecycle_reconciliation"] = {
                "schema_version": SOURCE_CLUSTER_RECONCILIATION_VERSION,
                "decision_state": effective_states[decision_id],
                "reconciled_at": now.isoformat(),
            }
            next_executions.append(next_execution)
            resolved_source_refs.update(
                str(source_ref)
                for source_ref in execution.get("source_refs") or []
                if str(source_ref)
            )

        deterministic_failure_refs = {
            str(source_ref)
            for failure in technical_failures
            for source_ref in failure.get("source_refs") or []
            if str(source_ref)
        }
        source_status = dict(coverage.get("source_status") or {})
        member_updates: list[dict[str, Any]] = []
        unresolved_source_refs: list[str] = []
        for member in row_members:
            current_status = str(member.coverage_status or "")
            next_status = current_status
            if member.source_ref in deterministic_failure_refs:
                next_status = "quarantined"
            elif (
                member.source_ref in resolved_source_refs
                and current_status
                in {
                    "awaiting_owner_apply",
                    "promotion_running",
                    "promotion_quarantined",
                    "review_pending",
                }
            ):
                next_status = "completed"
            if next_status in SOURCE_CLUSTER_UNRESOLVED_MEMBER_STATES:
                unresolved_source_refs.append(member.source_ref)
            source_status[member.source_ref] = next_status
            if next_status != current_status:
                member_updates.append(
                    {
                        "id": member.id,
                        "source_ref": member.source_ref,
                        "current_status": current_status,
                        "next_status": next_status,
                    }
                )
        if unresolved_source_refs:
            blockers.append(
                _cluster_blocker(
                    row,
                    reason="source_cluster_member_state_unresolved",
                    decision_ids=decision_ids,
                    source_refs=sorted(unresolved_source_refs),
                )
            )
            continue

        next_status = (
            "completed_with_quarantine"
            if technical_failures
            else "completed"
        )
        next_output = dict(output)
        next_output["executions"] = next_executions
        next_output["lifecycle_reconciliation"] = {
            "schema_version": SOURCE_CLUSTER_RECONCILIATION_VERSION,
            "previous_status": row.status,
            "next_status": next_status,
            "decision_states": [
                {
                    "decision_id": decision_id,
                    "state": effective_states[decision_id],
                }
                for decision_id in decision_ids
            ],
            "reconciled_at": now.isoformat(),
            "model_call_count": 0,
            "business_facts_changed": False,
        }
        next_coverage = dict(coverage)
        next_coverage["source_status"] = source_status
        candidates.append(
            {
                "row": row,
                "cluster_row_id": row.id,
                "cluster_id": row.cluster_id,
                "agent_name": row.agent_name,
                "business_date": row.business_date,
                "current_status": row.status,
                "next_status": next_status,
                "decision_ids": decision_ids,
                "decision_states": effective_states,
                "member_updates": member_updates,
                "source_refs": sorted(source_status),
                "original_result_json": row.result_json,
                "next_result_json": stable_json(next_output),
                "next_coverage_json": stable_json(next_coverage),
                "preserve_failure": bool(technical_failures),
                "original_claim_token": row.claim_token,
            }
        )
    return candidates, blockers, len(rows)


async def _apply_terminal_source_cluster_reconciliation(
    db: AsyncSession,
    *,
    candidates: list[dict[str, Any]],
    now: Any,
) -> list[int]:
    applied_ids: list[int] = []
    for item in candidates:
        row = item["row"]
        values: dict[str, Any] = {
            "status": item["next_status"],
            "coverage_json": item["next_coverage_json"],
            "result_json": item["next_result_json"],
            "retryable": False,
            "claim_token": None,
            "lease_expires_at": None,
            "next_retry_at": None,
            "completed_at": now,
        }
        if not item["preserve_failure"]:
            values.update(
                {
                    "failure_category": None,
                    "error_fingerprint": None,
                    "last_error": None,
                }
            )
        member_updates = {
            str(member["id"]): member for member in item["member_updates"]
        }

        def unchanged(current, current_members, item=item, member_updates=member_updates):
            # 原来两条 UPDATE 的比对条件合成一次：批次状态、结果、领活凭据没变，各成员覆盖状态没变。
            return (
                current["status"] == item["current_status"]
                and current.get("result_json") == item["original_result_json"]
                and current.get("claim_token") == item["original_claim_token"]
                and all(
                    current_members[member_id]["coverage_status"] == member["current_status"]
                    for member_id, member in member_updates.items()
                )
            )

        saved = await save_cluster_where(
            int(row.id),
            when=unchanged,
            values=values,
            member_values_by_id={
                member_id: {"coverage_status": member["next_status"], "processed_at": now}
                for member_id, member in member_updates.items()
            },
        )
        if saved is None:
            raise RuntimeError(
                "business_agent_source_cluster_reconciliation_cas_conflict"
            )
        applied_ids.append(int(row.id))
    await db.flush()
    return applied_ids


async def _wechat_terminal_context(
    db: AsyncSession,
    source_id: str,
    record_type: str,
) -> dict[str, Any] | None:
    if not source_id.isdigit():
        return None
    message = await load_source_message(db, int(source_id))
    if message is None:
        return None
    reviews = await list_reviews(
        "wechat", source_ids=[message.id], any_types=[record_type], newest_first=True,
    )
    if any(
        str(item.review_status or "") in WECHAT_OPEN_REVIEW_STATUSES
        for item in reviews
    ):
        return None
    review = next(
        (
            item
            for item in reviews
            if str(item.review_status or "") in WECHAT_TERMINAL_REVIEW_STATUSES
        ),
        None,
    )
    message_status = str(message.parse_status or "")
    if message_status not in WECHAT_TERMINAL_STATUSES and review is None:
        return None
    review_status = str(review.review_status or "") if review is not None else ""
    human_override = review_status in WECHAT_HUMAN_TERMINAL_REVIEW_STATUSES
    return {
        "source_status": (
            message_status
            if message_status in WECHAT_TERMINAL_STATUSES
            else f"review_{review_status}"
        ),
        "human_override": human_override,
        "reviewer": review.reviewer if review is not None else None,
        "final_payload": (
            json.loads(review.final_data_json)
            if human_override and review is not None and review.final_data_json
            else {}
        ),
    }


async def _mail_terminal_context(
    db: AsyncSession,
    source_id: str,
    record_type: str,
) -> dict[str, Any] | None:
    if not source_id.isdigit():
        return None
    message = next(iter(await require_mail_channel().read_messages(db, message_ids=[int(source_id)])), None)
    if message is None:
        return None
    reviews = await require_mail_channel().read_reviews(
        db, message_ids=[message.id], statuses=MAIL_TERMINAL_STATUSES,
        record_type=record_type, include_untyped=True,
    )
    review = reviews[0] if reviews else None
    message_status = str(message.review_status or "")
    if message_status not in MAIL_TERMINAL_STATUSES and review is None:
        return None
    review_status = str(review.decision_status or "") if review is not None else ""
    review_source = str(review.source or "").strip().lower() if review is not None else ""
    human_override = bool(
        review is not None
        and (
            review_source == "manual"
            or (
                review_source not in {"agent", "system"}
                and str(review.reviewer or "").strip()
            )
        )
    )
    final_payload: dict[str, Any] = {}
    if review is not None and review.final_data_json:
        try:
            loaded = json.loads(review.final_data_json)
            if isinstance(loaded, dict):
                final_payload = loaded
        except (TypeError, ValueError, json.JSONDecodeError):
            final_payload = {}
    return {
        "source_status": (
            f"review_{review_status}"
            if review_status
            else message_status
        ),
        "human_override": human_override,
        "reviewer": review.reviewer if review is not None else None,
        "final_payload": final_payload,
    }


async def reconcile_stale_business_agent_decisions(
    db: AsyncSession,
    *,
    apply: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    bounded_limit = max(1, min(int(limit), 5000))
    rows = await list_decisions(states=sorted(ACTIVE_DECISION_STATES), limit=bounded_limit)
    candidates: list[dict[str, Any]] = []
    applying_blockers: list[str] = []
    for row in rows:
        if row.state == "applying":
            applying_blockers.append(row.decision_id)
            continue
        source_id = str(row.source_id or "")
        if row.source_kind == "wechat":
            context = await _wechat_terminal_context(
                db,
                source_id,
                str(row.record_type or ""),
            )
        elif row.source_kind == "mail":
            context = await _mail_terminal_context(
                db,
                source_id,
                str(row.record_type or ""),
            )
        else:
            context = None
        if context is None:
            continue
        next_state = "human_overridden" if context["human_override"] else "superseded"
        candidates.append(
            {
                "row": row,
                "decision_id": row.decision_id,
                "source_kind": row.source_kind,
                "source_id": source_id,
                "source_status": context["source_status"],
                "current_state": row.state,
                "next_state": next_state,
                "reviewer": context["reviewer"],
                "final_payload": context["final_payload"],
            }
        )
    now = utc_now()
    planned_decision_states = {
        str(item["decision_id"]): str(item["next_state"])
        for item in candidates
    }
    (
        cluster_candidates,
        cluster_blockers,
        clusters_scanned,
    ) = await _plan_terminal_source_cluster_reconciliation(
        db,
        planned_decision_states=planned_decision_states,
        limit=bounded_limit,
        now=now,
    )
    applied_ids: list[str] = []
    applied_cluster_ids: list[int] = []
    if apply:
        for item in candidates:
            row = item["row"]
            payload = decision_storage_payload_for_reconciliation(row)
            payload["lifecycle_reconciliation"] = {
                "version": DECISION_RECONCILIATION_VERSION,
                "source_status": item["source_status"],
                "previous_state": item["current_state"],
                "next_state": item["next_state"],
                "reconciled_at": now.isoformat(),
            }
            values: dict[str, Any] = {
                "state": item["next_state"],
                "updated_at": now,
                "decision_json": stable_json(payload),
            }
            if item["next_state"] == "human_overridden":
                payload["human_override"] = {
                    "reviewer": item["reviewer"] or "manual-review",
                    "final_payload": item["final_payload"],
                    "overridden_at": now.isoformat(),
                }
                values.update(
                    {
                        "consumed_by": item["reviewer"] or "manual-review",
                        "consumed_at": now,
                        "decision_json": stable_json(payload),
                    }
                )
            else:
                values["invalidated_at"] = now
            # 比对再写：读出整张单核原状态，改完原生保存整单（核修改时间）；没对上照旧报冲突。
            saved = await save_decision_where(
                row.decision_id,
                when=lambda current, previous_state=row.state: current.state == previous_state,
                values={key: value for key, value in values.items() if key != "updated_at"},
                attempts=1,
            )
            if saved is None:
                raise RuntimeError("business_agent_decision_reconciliation_cas_conflict")
            applied_ids.append(row.decision_id)
        await db.flush()
        applied_cluster_ids = await _apply_terminal_source_cluster_reconciliation(
            db,
            candidates=cluster_candidates,
            now=now,
        )
    return {
        "schema_version": DECISION_RECONCILIATION_VERSION,
        "apply": bool(apply),
        "active_scanned": len(rows),
        "candidate_count": len(candidates),
        "applied_count": len(applied_ids),
        "applied_decision_ids": applied_ids,
        "applying_blocker_decision_ids": applying_blockers,
        "candidates": [
            {
                key: value
                for key, value in item.items()
                if key not in {"row", "final_payload"}
            }
            for item in candidates
        ],
        "source_clusters_scanned": clusters_scanned,
        "source_cluster_candidate_count": len(cluster_candidates),
        "source_cluster_applied_count": len(applied_cluster_ids),
        "source_cluster_applied_ids": applied_cluster_ids,
        "source_cluster_candidates": [
            {
                key: value
                for key, value in item.items()
                if key
                not in {
                    "row",
                    "member_updates",
                    "original_result_json",
                    "next_result_json",
                    "next_coverage_json",
                    "preserve_failure",
                    "original_claim_token",
                }
            }
            for item in cluster_candidates
        ],
        "source_cluster_blocked_count": len(cluster_blockers),
        "source_cluster_blockers": cluster_blockers,
        "model_call_count": 0,
        "business_facts_changed": False,
    }
