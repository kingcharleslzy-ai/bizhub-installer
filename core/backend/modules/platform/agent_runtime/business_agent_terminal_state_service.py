"""Canonical terminal-state rules for resolved Business Agent Reviews.

This module is deliberately pure.  Callers remain responsible for loading an
exact current Review projection, Decision lineage, and formal readback; the
precedence and closure rules live here so audits and UI projections do not
invent different meanings for the same lifecycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


# 消息还在读单队列里（排着、在读、等重试、等人审、技术失败）；别的状态都是已经办完离队了
# （入账、人审改过、跳过、撤回……）。
QUEUED_WECHAT_SOURCE_STATUSES = frozenset({
    "pending", "agent_pending", "agent_ready", "retry_pending", "failed",
    "pending_review", "semantic_quarantined",
})


def decision_lineage(
    original_decision_id: str | None,
    decisions: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Return the bounded supersede ancestry for one Review decision."""

    output: list[str] = []
    current = str(original_decision_id or "")
    for _ in range(100):
        if not current or current in output:
            break
        output.append(current)
        current = str(
            (decisions.get(current) or {}).get("supersedes_decision_id") or ""
        )
    return output


def verified_consumed_owner_decision(decision: Mapping[str, Any]) -> bool:
    """One terminal rule for source promotion and duty-desk closure."""
    readback = decision.get("readback")
    command_hash = decision.get("owner_command_hash")
    return bool(
        decision.get("state") == "consumed"
        and isinstance(readback, Mapping)
        and readback.get("verified") is True
        and command_hash
        and readback.get("command_hash") == command_hash
    )


def verified_owner_answer_recovery(decision, *, original_decision_id, original_answer_id=None):
    """A separately authorized, server-bound recovery is not a forged ancestry edge."""
    command = decision.get("owner_command") or {}
    proof = (command.get("evidence") or {}).get("answer_recovery") or {}
    override = decision.get("human_override") or {}
    return bool(verified_consumed_owner_decision(decision)
        and (decision.get("action") == "write" or (
            decision.get("action") == "context"
            and (decision.get("readback") or {}).get("formal_probe", {}).get("status") == "duplicate"
            and (decision.get("readback") or {}).get("formal_probe", {}).get("command_hash")
                == decision.get("owner_command_hash")))
        and proof.get("original_decision_id") == original_decision_id
        and (original_answer_id is None or proof.get("original_answer_id") == original_answer_id)
        and proof.get("original_feedback_id") and proof.get("replacement_feedback_id")
        and proof.get("original_decision_digest") and proof.get("owner_object_facts_hash")
        and proof.get("field_updates")
        and override.get("reviewer") == f"ai-duty-desk:{proof.get('replacement_answer_id')}"
        and proof.get("source_kind") == decision.get("source_kind") == "wechat"
        and str(proof.get("source_id")) == str(decision.get("source_id"))
        and proof.get("record_type") == decision.get("record_type"))


@dataclass(frozen=True)
class SourceWriteDecisionEvidence:
    """Durable evidence for one ``write`` Decision of a source message."""

    decision_id: str
    state: str
    readback_verified: bool


def reduce_source_terminal_status(
    *,
    proposed_terminal: str,
    active_decision_states: Iterable[str],
    open_review_count: int,
    write_decisions: Iterable[SourceWriteDecisionEvidence],
    source_queue_open: bool = False,
) -> tuple[str | None, str | None]:
    """Gate one proposed source terminal against durable lifecycle evidence.

    Returns ``(terminal, withhold_reason)``.  ``terminal`` is ``None`` when the
    source must keep its current status and stay owned by the queue/review
    flow: an active Decision (``current``/``applying``), an open Review, or a
    consumed ``write`` Decision without a verified readback each withhold the
    terminal with the matching reason code.  ``review_pending`` is not checked
    separately because it always coexists with an open Review.  Terminal
    values themselves stay the caller's choice; this function only decides
    whether the necessary effects are closed.
    """

    if source_queue_open:
        return None, "source_queue_open"
    if {"current", "applying"} & {
        str(state) for state in active_decision_states
    }:
        return None, "active_decision"
    if int(open_review_count) > 0:
        return None, "open_review"
    for decision in write_decisions:
        if (
            str(decision.state) == "consumed"
            and not decision.readback_verified
        ):
            return None, "unverified_write"
    return proposed_terminal, None
