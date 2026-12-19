"""微信审核收尾、来源覆盖与历史确认撤回。"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import require_mail_channel

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import SourceMessage, load_source_message, save_parse_state
from backend.timeutils import utc_now
from .business_agent_decision_v2_service import decision_row_payload
from .business_agent_registry import REVIEW_VERSION
from .compiler_policy import compiler_policy
from .business_agent_review_experience_event_service import (
    ReviewExperienceTruthGateError,
    invalidate_review_experience_event,
)
from .business_agent_source_cluster_service import (
    apply_source_review_closure_coverage,
)
from .business_agent_terminal_state_service import (
    QUEUED_WECHAT_SOURCE_STATUSES,
    SourceWriteDecisionEvidence,
    reduce_source_terminal_status,
)
from . import review_experience_store as experience_store
from .review_experience_store import ReviewExperienceEvent
from .read_decision_store import DecisionRecord, list_decisions
from .review_todo_store import WechatReview, get_wechat_review, insert_review, list_wechat_reviews, save_review


OPEN_WECHAT_REVIEW_STATUSES = frozenset({"pending", "review_failed"})
# A human terminal maps onto the existing SourceCluster coverage vocabulary;
# no new member status is invented for the review workbench.
WECHAT_REVIEW_COVERAGE_STATUS = {
    "approved": "completed",
    "modified": "completed",
    "rejected": "not_business",
}
REVIEW_COVERAGE_PRECEDENCE = ("approved", "modified", "rejected")


def _agent_by_group() -> dict[str, str]:
    """Group name → formal Agent routing, assembled from the policy slots."""

    services = compiler_policy().services
    return {
        services.growth_wechat_group_name: "growth-image-agent",
        services.processing_wechat_group_name: "processing-chain-agent",
        **{
            group_name: "trade-ledger-agent"
            for group_name in services.trade_wechat_group_names
        },
    }


def wechat_agent_name_for_group(group_name: str | None) -> str | None:
    """Return the formal semantic Agent for one of the four WeChat groups."""

    return _agent_by_group().get(str(group_name or "").strip())


def wechat_review_invalidation_event_key(
    *,
    review_id: int,
    target_event_id: str,
) -> str:
    """Stable identity for invalidating one confirmed Review event."""

    return (
        f"wechat-review:{int(review_id)}:retraction:invalidate:"
        f"{str(target_event_id).strip()}"
    )


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        loaded = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _value_message_ids(value: Any) -> list[int]:
    raw_values = value if isinstance(value, list) else [value]
    output: list[int] = []
    for raw in raw_values:
        try:
            message_id = int(raw)
        except (TypeError, ValueError):
            continue
        if message_id > 0 and message_id not in output:
            output.append(message_id)
    return output


def _decision_id_from_review_payload(
    review_payload: Mapping[str, Any],
) -> str | None:
    if review_payload.get("schema_version") != REVIEW_VERSION:
        return None
    value = str(review_payload.get("decision_id") or "").strip()
    return value or None


def _wechat_message_id_from_source_ref(source_ref: str) -> int | None:
    prefix = "wechat:"
    if not source_ref.startswith(prefix):
        return None
    value = source_ref[len(prefix) :]
    return int(value) if value.isdigit() else None


async def _resolved_wechat_source_coverage(
    db: AsyncSession,
    *,
    source_refs: Iterable[str],
) -> dict[str, str]:
    """Map each WeChat source to its coverage once no Review is open.

    A source is only closed when every Review projecting it reached a human
    terminal.  ``retracted`` and ``superseded`` withdraw a projection instead
    of deciding the source, so they never close coverage on their own and the
    member keeps waiting rather than claiming a closure that did not happen.
    """

    candidates = {str(item) for item in source_refs if str(item)}
    message_ids = sorted(
        {
            message_id
            for source_ref in candidates
            if (
                message_id := _wechat_message_id_from_source_ref(source_ref)
            )
            is not None
        }
    )
    if not message_ids:
        return {}
    # A Review projects its primary message *and* every source its
    # ``source_refs`` cover, so the candidate Reviews are the union of both.
    # The text match only fetches rows; the exact projection is still decided
    # below by parsing ``source_refs`` against ``candidates``, so a wider match
    # can never close a source that no Review actually covered.
    found = {review.id: review for review in await list_wechat_reviews(source_ids=message_ids)}
    for source_ref in sorted(candidates):
        found.update((review.id, review) for review in await list_wechat_reviews(json_contains=source_ref))
    rows = [
        (review.wechat_message_id, review.review_status, review.suggested_data_json)
        for review in found.values()
    ]
    open_refs: set[str] = set()
    terminals_by_ref: dict[str, set[str]] = {}
    for message_id, review_status, suggested_data_json in rows:
        payload = _json_object(suggested_data_json)
        refs = {
            str(item)
            for item in payload.get("source_refs") or ()
            if str(item) in candidates
        }
        if not refs:
            fallback = f"wechat:{int(message_id)}"
            refs = {fallback} if fallback in candidates else set()
        if not refs:
            continue
        status = str(review_status or "")
        if status in OPEN_WECHAT_REVIEW_STATUSES:
            open_refs |= refs
            continue
        for source_ref in refs:
            terminals_by_ref.setdefault(source_ref, set()).add(status)

    output: dict[str, str] = {}
    for source_ref, terminals in terminals_by_ref.items():
        if source_ref in open_refs:
            continue
        coverage_status = next(
            (
                WECHAT_REVIEW_COVERAGE_STATUS[status]
                for status in REVIEW_COVERAGE_PRECEDENCE
                if status in terminals
            ),
            None,
        )
        if coverage_status is not None:
            output[source_ref] = coverage_status
    return output


async def append_wechat_review_retraction_experience_events(
    db: AsyncSession,
    *,
    review: WechatReview,
    message: SourceMessage,
    record_type: str | None = None,
    authenticated_actor: str | None = None,
) -> tuple[ReviewExperienceEvent, ...]:
    """逐条撤销历史确认，避免助手卡继续展示已撤回的记录。"""

    review_id = str(int(review.id))
    confirmed_events = await experience_store.list_for_review(
        "wechat_parse_review", review_id, truth_status="confirmed"
    )
    invalidated_target_ids = set(
        await experience_store.find_invalidations(
            event.event_id for event in confirmed_events
        )
    ) if confirmed_events else set()
    effective_confirmed_events = [
        event
        for event in confirmed_events
        if event.event_id not in invalidated_target_ids
    ]
    if not effective_confirmed_events:
        return ()
    if not authenticated_actor:
        # The central invalidation Owner performs the stronger actor-format
        # validation.  Fail before appending a partial set of invalidations.
        raise ReviewExperienceTruthGateError(
            "wechat_review_retraction_authenticated_actor_required"
        )

    invalidations: list[ReviewExperienceEvent] = []
    for target in effective_confirmed_events:
        invalidations.append(
            await invalidate_review_experience_event(
                db,
                event_key=wechat_review_invalidation_event_key(
                    review_id=int(review.id),
                    target_event_id=target.event_id,
                ),
                target_event_id=target.event_id,
                authenticated_actor=authenticated_actor,
                resolution_reason_code="wechat_review_retracted",
            )
        )
    return tuple(invalidations)


def _decision_evidence(rows: Sequence[DecisionRecord]) -> tuple[list[str], list[SourceWriteDecisionEvidence]]:
    """一条来源的决定 → 结案判断要的（各决定状态，写入决定及回读）。"""

    return [str(row.state or "") for row in rows], [
        SourceWriteDecisionEvidence(
            decision_id=str(row.decision_id),
            state=str(row.state or ""),
            readback_verified=(decision_row_payload(row).get("readback") or {}).get("verified") is True,
        )
        for row in rows
        if str(row.action or "") == "write"
    ]


async def load_wechat_source_terminal_evidence(
    db: AsyncSession,
    *,
    message_id: int,
    include_queue_state: bool = False,
) -> dict[str, Any]:
    """Load the durable reduction-gate inputs for one WeChat source message.

    Known limitation: a ``write`` Decision records only its canonical source
    id, so a sibling message of a multi-source candidate is judged by its own
    Decisions and Reviews alone.
    """

    states, write_decisions = _decision_evidence(
        await list_decisions(source_kind="wechat", source_id=str(message_id)),
    )
    open_review_count = len(await list_wechat_reviews(
        source_ids=(message_id,), statuses=sorted(OPEN_WECHAT_REVIEW_STATUSES),
    ))
    queue_open = False
    if include_queue_state:
        # History reads must not teach from an old terminal while the source is
        # queued again. Promotion callers omit this check because they close the
        # very queue entry they currently own.
        from .source_cluster_store import latest_cluster_for_source

        message = await load_source_message(db, message_id)
        queue_open = message is None or message.parse_status in QUEUED_WECHAT_SOURCE_STATUSES
        active_cluster = await latest_cluster_for_source(
            f"wechat:{message_id}",
            statuses=(
                "pending", "retry_pending", "running", "awaiting_owner_apply",
                "promotion_running", "review_pending",
            ),
            blobs=(),
        )
        queue_open = queue_open or active_cluster is not None
    return {
        **({"source_queue_open": queue_open} if include_queue_state else {}),
        "active_decision_states": states,
        "open_review_count": open_review_count,
        "write_decisions": write_decisions,
    }


async def load_mail_source_terminal_evidence(
    db: AsyncSession,
    *,
    message_id: int,
) -> dict[str, Any]:
    """Load the durable reduction-gate inputs for one mail source message.

    Mail keeps its own review kind (mail review to-dos); its open state
    is ``decision_status="needs_review"`` (the mail workbench treats every
    other decision status as terminal), so ``open_review_count`` counts rows
    still awaiting resolution regardless of their source.  Siblings of a
    multi-source candidate are judged by their own Decisions alone, mirroring
    the WeChat loader's known limitation.
    """

    states, write_decisions = _decision_evidence(
        await list_decisions(source_kind="mail", source_id=str(message_id)),
    )
    open_review_count = len(await require_mail_channel().read_reviews(
        db, message_ids=[message_id], statuses=["needs_review"],
    ))
    return {
        "active_decision_states": states,
        "open_review_count": open_review_count,
        "write_decisions": write_decisions,
    }


async def reconcile_wechat_message_after_review_resolution(
    db: AsyncSession,
    *,
    message: SourceMessage,
    terminal_parse_status: str,
    terminal_parsed_type: str | None,
    terminal_parsed_data_json: str | None,
    resolved_review: WechatReview | None = None,
    original_decision_id: str | None = None,
    agent_name: str | None = None,
    reviewer_label: str = "human_review_resolution",
) -> dict[str, list[int]]:
    """Close exact duplicate projections and keep independent siblings open."""

    resolved_payload = (
        _json_object(resolved_review.suggested_data_json)
        if resolved_review is not None
        else {}
    )
    exact_decision_id = (
        str(original_decision_id or "").strip()
        or _decision_id_from_review_payload(resolved_payload)
    )
    rows = await list_wechat_reviews(
        source_ids=(int(message.id),), statuses=sorted(OPEN_WECHAT_REVIEW_STATUSES),
    )
    superseded: list[int] = []
    remaining: list[WechatReview] = []
    resolved_review_id = (
        int(resolved_review.id) if resolved_review is not None else None
    )
    for row in rows:
        if resolved_review_id is not None and int(row.id) == resolved_review_id:
            continue
        row_payload = _json_object(row.suggested_data_json)
        row_decision_id = _decision_id_from_review_payload(row_payload)
        if exact_decision_id and row_decision_id == exact_decision_id:
            row.review_status = "superseded"
            row.reviewer = reviewer_label
            row.reviewed_at = utc_now()
            await save_review(row)
            superseded.append(int(row.id))
            continue
        remaining.append(row)

    terminal_written = False
    # 已撤回消息受不可逆保护（#4210）：非本条自身的撤回复核单联动收尾时，只关上面重复待审，
    # 严禁改写 parse_status/parsed_type/parsed_data_json，免得把 recalled 覆盖成 reviewed 并触发撤回重演。
    is_recalled = (
        str(message.parse_status or "").strip() in {"recalled", "recalled_review"}
        or str(message.parsed_type or "").strip() == "source_recall"
    )
    is_own_recall_review = (
        resolved_review is not None
        and int(resolved_review.wechat_message_id) == int(message.id)
        and is_source_recall_review_payload(resolved_payload)
    )
    if is_recalled and not is_own_recall_review:
        pass
    elif remaining:
        latest = max(remaining, key=lambda item: int(item.id))
        await save_parse_state(
            message,
            "pending_review",
            parsed_type=latest.suggested_type,
            parsed_data_json=latest.suggested_data_json,
            parse_confidence=None,
        )
    else:
        evidence = await load_wechat_source_terminal_evidence(
            db,
            message_id=int(message.id),
        )
        # Every open sibling Review was closed above, so the durable open
        # Review count is zero by construction in this branch.  A withheld
        # terminal leaves the message in its current status until the
        # outstanding Decision/Review effect is closed by its owning flow.
        reduced_terminal, _withhold_reason = reduce_source_terminal_status(
            proposed_terminal=terminal_parse_status,
            active_decision_states=evidence["active_decision_states"],
            open_review_count=0,
            write_decisions=evidence["write_decisions"],
        )
        if reduced_terminal is not None:
            # 待审、决定都在 ERPNext：收尾直接写消息口（写不进去原样往上抛）。
            await save_parse_state(
                message,
                reduced_terminal,
                parsed_type=terminal_parsed_type,
                parsed_data_json=terminal_parsed_data_json,
                parse_confidence=None,
            )
            terminal_written = True
    # The durable SourceCluster coverage is the same closure fact as the
    # Review terminal, so it is written back here instead of staying parked
    # on ``review_pending`` for the rest of the cluster's life.
    closure_source_refs = {f"wechat:{int(message.id)}"}
    closure_source_refs.update(
        str(item)
        for item in resolved_payload.get("source_refs") or ()
        if str(item)
    )
    await apply_source_review_closure_coverage(
        db,
        coverage_by_source=await _resolved_wechat_source_coverage(
            db,
            source_refs=closure_source_refs,
        ),
    )
    return {
        "superseded_review_ids": superseded,
        "remaining_review_ids": [int(row.id) for row in remaining],
        "terminal_written": terminal_written,
    }


# ---------------------------------------------------------------------------
# Source-recall Reviews.  The WeCom archive ingest decides *whether* a recall
# needs a person (resend rule, cluster scope); every write to the Review (an
# ERPNext ToDo) happens here.
# ---------------------------------------------------------------------------

SOURCE_RECALL_REVIEW_REASON_CODE = "source_recall_requires_manual_retraction"
SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE = (
    "source_recall_cluster_requires_manual_retraction"
)
SOURCE_RECALL_REVIEW_TERMINAL_STATUSES = frozenset({"superseded", "retracted"})


def _source_recall_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def is_source_recall_review_payload(payload: Mapping[str, Any]) -> bool:
    """A recall Review carries the recall marker or the cluster reason code."""

    return (
        "_source_recall" in payload
        or payload.get("_review_reason_code")
        == SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE
    )


def source_recall_review_message_ids(
    message_id: int,
    payload: Mapping[str, Any],
) -> tuple[list[int], set[int]]:
    """Recalled message ids of one Review and every message the recall touches."""

    # Cluster and merged Reviews record the whole recall; a single Review is
    # its own message.
    recalled = _value_message_ids(payload.get("recalled_source_message_ids")) or [
        int(message_id)
    ]
    involved = {
        int(message_id),
        *recalled,
        *_value_message_ids(payload.get("source_message_ids")),
    }
    return recalled, involved


def _source_recall_scope_payload(
    payload: Mapping[str, Any],
    *,
    recalled_ids: Iterable[int],
    involved_ids: Iterable[int],
) -> dict[str, Any]:
    scoped = dict(payload)
    scoped["_review_reason_code"] = (
        payload.get("_review_reason_code") or SOURCE_RECALL_REVIEW_REASON_CODE
    )
    scoped["recalled_source_message_ids"] = sorted({int(item) for item in recalled_ids})
    scoped["source_message_ids"] = sorted({int(item) for item in involved_ids})
    return scoped


async def pending_source_recall_reviews(
    db: AsyncSession | None,
) -> list[tuple[WechatReview, dict[str, Any]]]:
    """Every open recall Review with its parsed payload, oldest first."""

    found = {review.id: review for review in await list_wechat_reviews(
        statuses=("pending",), json_contains='"_source_recall"')}
    found.update((review.id, review) for review in await list_wechat_reviews(
        statuses=("pending",), json_contains=SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE))
    rows = [found[review_id] for review_id in sorted(found)]
    output: list[tuple[WechatReview, dict[str, Any]]] = []
    for row in rows:
        payload = _json_object(row.suggested_data_json)
        if is_source_recall_review_payload(payload):
            output.append((row, payload))
    return output


async def open_source_recall_review(
    db: AsyncSession | None,
    *,
    message_id: int,
    suggested_type: str,
    payload: Mapping[str, Any],
) -> str:
    """One recall incident keeps one open Review: merge into an overlap or create.

    Returns ``"merged"`` or ``"created"``.  Whether the recall needs a person at
    all (e.g. a resend already carries the formal result) is the caller's rule.
    """

    if not is_source_recall_review_payload(payload):
        raise ValueError("source_recall_review_payload_required")
    recalled, involved = source_recall_review_message_ids(message_id, payload)
    for existing, existing_payload in await pending_source_recall_reviews(db):
        existing_recalled, existing_involved = source_recall_review_message_ids(
            int(existing.wechat_message_id), existing_payload
        )
        if not existing_involved & involved:
            continue
        merged = _source_recall_scope_payload(
            existing_payload,
            recalled_ids={*existing_recalled, *recalled},
            involved_ids=existing_involved | involved,
        )
        if merged != existing_payload:
            # Only the open Review's explanation changes; not a terminal write.
            existing.suggested_data_json = _source_recall_json(merged)
            await save_review(existing)
        return "merged"
    await insert_review(
        WechatReview(
            wechat_message_id=int(message_id),
            suggested_type=suggested_type,
            suggested_data_json=_source_recall_json(payload),
            review_status="pending",
        )
    )
    return "created"


async def rescope_pending_source_recall_review(
    db: AsyncSession | None,
    *,
    review_id: int,
    recalled_ids: Iterable[int],
    involved_ids: Iterable[int],
) -> None:
    """Rewrite an open recall Review to cover a whole merged incident."""

    review = await get_wechat_review(int(review_id))
    payload = _json_object(review.suggested_data_json) if review is not None else {}
    if (
        review is None
        or review.review_status != "pending"
        or not is_source_recall_review_payload(payload)
    ):
        raise ValueError(f"source_recall_review_not_open:{int(review_id)}")
    review.suggested_data_json = _source_recall_json(
        _source_recall_scope_payload(
            payload, recalled_ids=recalled_ids, involved_ids=involved_ids
        )
    )
    await save_review(review)


async def close_wechat_review_for_source_recall(
    db: AsyncSession | None,
    *,
    review_id: int,
    review_status: str,
    reviewer: str,
    reason_code: str,
    final_type: str | None = None,
    final_data: Mapping[str, Any] | None = None,
    expected_review: WechatReview | None = None,
) -> bool:
    """按确认时的来源和内容关闭撤回待审，重复处理不再保存。"""

    if review_status not in SOURCE_RECALL_REVIEW_TERMINAL_STATUSES:
        raise ValueError(f"source_recall_review_status_invalid:{review_status}")
    review = await get_wechat_review(int(review_id))
    if expected_review is not None and (
        review is None or review.wechat_message_id != expected_review.wechat_message_id
        or review.suggested_data_json != expected_review.suggested_data_json
    ):
        raise ValueError(f"review {review_id} changed after the owner answered; re-read and ask again")
    pending = review is not None and review.review_status == "pending"
    if not pending:
        if expected_review is None:
            return False
        if (review.review_status != review_status or review.reviewer != reviewer
                or _json_object(review.final_data_json) != final_data):
            raise ValueError(f"review {review_id} closed with another decision")

    if pending:
        closed = replace(review, review_status=review_status, reviewer=reviewer, reviewed_at=utc_now())
        if final_type is not None:
            closed.final_type = final_type
        if final_data is not None:
            closed.final_data_json = _source_recall_json(final_data)
        await save_review(closed)
    return pending
