"""Mail review workflow separated from semantic Business Agent fact writes."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .mail_channel_profile import require_mail_channel_profile
from backend.timeutils import utc_now
from backend.modules.platform.agent_runtime.public import REVIEW_VERSION
from backend.modules.platform.agent_runtime.public import (
    _apply_mail_business_agent_review_edit,
    invalidate_decision_v2,
    review_todo_store,
)
from backend.modules.platform.source_ingress.public import (
    MailRecord, OPEN_REVIEW_STATUSES, TERMINAL_REVIEW_STATUSES, mail_store, record_mail_communication_review,
)


class MailReviewError(ValueError):
    pass


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _business_review_payload(row: review_todo_store.MailReview) -> dict[str, Any] | None:
    if row.source != "agent" or row.decision_status != "needs_review":
        return None
    payload = _json_object(row.final_data_json)
    if payload.get("schema_version") != REVIEW_VERSION:
        return None
    return payload


def _open_agent_reviews(message: MailRecord) -> list[review_todo_store.MailReview]:
    return [
        row
        for row in message.review_decisions or []
        if row.source == "agent" and row.decision_status == "needs_review"
    ]


async def _verify_mail_apply_duplicates(
    *,
    message: MailRecord,
    apply_result: dict[str, Any],
) -> int:
    """Verify every exact duplicate projection closed by one Mail apply."""

    review_ids = list(
        dict.fromkeys(
            int(item)
            for item in apply_result.get("superseded_review_ids") or []
            if int(item) > 0
        )
    )
    if not review_ids:
        return 0
    rows = await review_todo_store.list_reviews(
        "mail", ids=review_ids, source_ids=[message.id], sources=["agent"], statuses=["skipped"],
    )
    if {int(row.id) for row in rows} != set(review_ids):
        raise MailReviewError(
            "mail_apply_superseded_review_projection_incomplete"
        )
    return len(rows)


async def _apply_and_record_mail_business_review(
    db: AsyncSession,
    *,
    message: MailRecord,
    review: review_todo_store.MailReview,
    record_type: str,
    final_data_json: str | None,
    reviewer: str,
    notes: str | None,
) -> dict[str, Any]:
    """提交前核实本次应关闭的重复待审都已关闭。"""

    result = await _apply_mail_business_agent_review_edit(
        db=db,
        review=review,
        message=message,
        record_type=record_type,
        final_data_json=final_data_json,
        reviewer=reviewer,
        notes=notes,
    )
    if result["status"] == "still_blocked":
        return result
    await _verify_mail_apply_duplicates(
        message=message,
        apply_result=result,
    )
    return result


def _select_business_review(
    message: MailRecord,
    *,
    decision_type: str | None,
) -> tuple[review_todo_store.MailReview, dict[str, Any]] | None:
    for row in sorted(message.review_decisions or (), key=lambda row: row.id or 0, reverse=True):
        if decision_type and row.decision_type != decision_type:
            continue
        if (payload := _business_review_payload(row)) is not None:
            return row, payload
    return None


async def _dismiss_business_review(
    db: AsyncSession,
    *,
    message: MailRecord,
    review: review_todo_store.MailReview,
    review_payload: dict[str, Any],
    review_status: str,
    reviewer: str,
    notes: str | None,
) -> review_todo_store.MailReview:
    decision_id = str(review_payload.get("decision_id") or "")
    if decision_id:
        await invalidate_decision_v2(
            db,
            decision_id=decision_id,
            reason=f"human_{review_status}:{reviewer}",
        )
    review.decision_status = review_status
    review.reviewer = reviewer
    review.reviewed_at = utc_now()
    review.notes = notes
    message.agent_status = "success"
    pending = await review_todo_store.list_reviews(
        "mail", source_ids=[message.id], exclude_ids=[review.id], sources=["agent"], statuses=["needs_review"],
    )
    remaining_reviews: list[review_todo_store.MailReview] = []
    superseded_reviews: list[review_todo_store.MailReview] = []
    for row in pending:
        pending_payload = _json_object(row.final_data_json)
        if (
            decision_id
            and pending_payload.get("schema_version") == REVIEW_VERSION
            and str(pending_payload.get("decision_id") or "") == decision_id
        ):
            row.decision_status = "skipped"
            row.reviewer = f"human_review:{reviewer}"
            row.reviewed_at = utc_now()
            row.notes = (
                "superseded_exact_duplicate_of_human_business_agent_semantic_"
                f"{review_status}"
            )
            superseded_reviews.append(row)
        else:
            remaining_reviews.append(row)
    await review_todo_store.save_reviews([review, *superseded_reviews])
    if remaining_reviews:
        next_review = max(remaining_reviews, key=lambda item: int(item.id or 0))
        message.status = "needs_review"
        message.review_status = "needs_review"
        message.agent_classification = next_review.decision_type
        message.agent_summary = (
            (
                "当前候选已人工确认无需写入正式业务事实；"
                if review_status == "skipped"
                else "当前候选已人工拒绝；"
            )
            + f"同邮件仍有 {len(remaining_reviews)} 个独立候选待审核"
        )
        message.agent_suggestion_json = next_review.final_data_json
    else:
        message.status = "done"
        message.review_status = review_status
        message.agent_classification = review.decision_type
        message.agent_summary = (
            "人工确认无需写入正式业务事实"
            if review_status == "skipped"
            else "人工拒绝当前业务事实"
        )
        message.agent_suggestion_json = None
    return await review_todo_store.insert_review(review_todo_store.MailReview(
        mail_message_id=message.id,
        decision_status=review_status,
        decision_type=review.decision_type,
        reviewer=reviewer,
        source="manual",
        final_data_json=review.final_data_json,
        notes=notes,
        reviewed_at=utc_now(),
    ))


async def submit_mail_workbench_review(
    db: AsyncSession,
    *,
    message_id: int,
    review_status: str,
    decision_type: str | None = None,
    final_data_json: str | None = None,
    reviewer: str = "admin",
    notes: str | None = None,
    authenticated_actor: str | None = None,
    expected_round: tuple[int, str] | None = None,
) -> dict[str, Any] | None:
    """Submit Mail work without allowing UI data to bypass the typed owner."""

    from backend.modules.platform.source_ingress.public import load_mail_link_views, mail_links_for

    require_mail_channel_profile().require_enabled()

    message = await mail_store.get_mail(int(message_id))
    if message is None:
        return None
    # 邮件待审记在待办上：取来放进这封邮件（按审核号先后）。
    message.review_decisions = await review_todo_store.list_reviews("mail", source_ids=[int(message.id)])
    await load_mail_link_views(db, [message])
    normalized_status = str(review_status or "").strip()
    if normalized_status not in (
        OPEN_REVIEW_STATUSES | TERMINAL_REVIEW_STATUSES
    ):
        raise MailReviewError(
            f"unsupported mail review_status: {review_status}"
        )

    open_agent_reviews = _open_agent_reviews(message)
    selected = _select_business_review(message, decision_type=decision_type)
    if expected_round is not None:
        latest = max(open_agent_reviews, key=lambda row: row.id, default=None)
        if (not selected or selected[0] is not latest or (latest.id, latest.modified) != expected_round):
            raise MailReviewError("邮件待审核的内容已经变化，请重新领取")
    if selected is None and open_agent_reviews:
        valid_types = sorted(
            {
                str(row.decision_type or "")
                for row in open_agent_reviews
                if _business_review_payload(row) is not None
                and str(row.decision_type or "")
            }
        )
        if valid_types:
            raise MailReviewError(
                "business_agent_mail_review_decision_type_mismatch:"
                f"requested={str(decision_type or '')}:"
                f"available={','.join(valid_types)}"
            )
        raise MailReviewError(
            "business_agent_semantic_mail_review_contract_required"
        )
    if selected is not None:
        review, review_payload = selected
        if normalized_status in {"approved", "applied"}:
            result = await _apply_and_record_mail_business_review(
                db,
                review=review,
                message=message,
                record_type=str(
                    decision_type
                    or review.decision_type
                    or review_payload.get("record_type")
                    or ""
                ),
                final_data_json=final_data_json,
                reviewer=reviewer,
                notes=notes,
            )
            if result["status"] == "still_blocked":
                message.status = "needs_review"
                message.review_status = "needs_review"
            await db.commit()
        elif normalized_status in {"skipped", "rejected"}:
            await _dismiss_business_review(
                db,
                message=message,
                review=review,
                review_payload=review_payload,
                review_status=normalized_status,
                reviewer=reviewer,
                notes=notes,
            )
            await db.commit()
        else:
            raise MailReviewError(
                "business_agent_review_requires_apply_skip_or_reject"
            )
    else:
        if final_data_json:
            raise MailReviewError(
                "mail_communication_cannot_submit_business_payload"
            )
        if (
            normalized_status == "rejected"
            and (
                "manual_retraction:" in str(notes or "")
                or (
                    message.review_status in {"approved", "applied"}
                    and bool(mail_links_for(message))
                )
            )
        ):
            raise MailReviewError("mail_business_retraction_not_supported")
        await record_mail_communication_review(
            message=message,
            review_status=normalized_status,
            decision_type=decision_type,
            final_data_json=final_data_json,
            reviewer=reviewer,
            notes=notes,
        )
        await db.commit()

    # 审核后将状态和分类、建议写回邮件口。
    await mail_store.save_mail(message)

    # Presentation is a rebuildable read model. Its isolated refresh cannot
    # roll back or reinterpret the completed review/Owner transaction.
    from backend.modules.platform.source_ingress.public import (
        get_mail_workbench_message_detail,
        refresh_mail_presentation_safely,
    )

    await refresh_mail_presentation_safely(db, message_id=message.id)

    return await get_mail_workbench_message_detail(
        db,
        message_id=message.id,
    )
