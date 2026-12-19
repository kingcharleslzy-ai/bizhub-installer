"""Only Review projection authority for Business Agent semantic."""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import require_mail_channel

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import load_source_message, load_source_messages, save_parse_state
from backend.timeutils import utc_now
from .business_agent_review_experience_event_service import (
    load_source_cluster_experience_evidence,
    load_source_cluster_experience_manifest,
)
from .business_agent_typed_command_compiler import CompiledCandidateV1, _identity_payload, _digest
from .source_contract import SOURCE_IDENTITY_HASH_VERSION
from .business_agent_decision_v2_service import (
    decision_row_payload,
    supersede_review_decision_v2,
)
from .business_agent_owner import OwnerPreviewV1
from .compiler_policy import compiler_policy
from .review_ask_policy import ask_class_zh, order_by_ask_class
from .review_reason_presentation import (
    OBSERVED_VALUE_LABELS_ZH as REVIEW_OBSERVED_VALUE_LABELS_ZH,
)
from .review_reason_presentation import (
    ReviewSentenceContext,
    clean_chinese_note,
    field_label_zh,
    format_review_value,
    plain_review_action_zh,
    plain_review_title_zh,
    render_generic_sentences,
    render_module_rule_sentences,
    review_subject,
    risk_audit_summary,
    stored_concrete_action_zh,
)
from .business_agent_registry import (
    REVIEW_RISK_DEFINITIONS,
    REVIEW_VERSION,
    runtime_fingerprint,
    get_runtime_record_spec,
    review_partition_scope,
    is_owner_answerable_review_field,
    review_risk_human_action_zh,
    stable_json,
    read_materialized_field_value,
)
from backend.modules.platform.agent_attention.public import read_resident_case
from .read_decision_store import DecisionRecord, get_decisions, latest_decision, list_decisions
from .review_todo_store import (
    MailReview, WechatReview, get_review, get_wechat_review, insert_review, list_reviews, save_review,
    save_review_where,
)


async def _decision_where(decision_id: Any, **conditions: Any) -> DecisionRecord | None:
    """按决定号取一张、再核几栏（老写法 ``select(...).where(decision_id == x, 栏 == 值)``）；没给决定号查不到。"""
    if not decision_id:
        return None
    return await latest_decision(decision_id=str(decision_id), **conditions)


class BusinessAgentReviewV2Error(RuntimeError):
    pass


@dataclass(frozen=True)
class SourceChangedReview:
    review: WechatReview
    decision: DecisionRecord
    answer_id: str
    original_answer: str
    risks: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class ReviewReplacement:
    agent_name: str
    command: dict[str, Any]
    references: tuple[str, ...]


def _field_label_zh(field: Any) -> str:
    # 兼容旧调用方（总监问答等）：统一走翻译口的字段中文名。
    return field_label_zh(field)


OBSERVED_VALUE_LABELS_ZH = REVIEW_OBSERVED_VALUE_LABELS_ZH


def _compact_business_value_zh(
    value: Any,
    *,
    record_type: str = "",
    field: str = "",
) -> str:
    if value is None or value == "":
        return "未提供"
    if isinstance(value, dict):
        # observed 的结构化键（原消息、能对上的记录等）用登记过的说法展示。
        pairs = []
        for key, item in list(value.items())[:6]:
            key_label = OBSERVED_VALUE_LABELS_ZH.get(str(key))
            if not key_label:
                continue
            item_text = format_review_value(item, record_type=record_type)
            if item_text or key in {"source_original", "formal_candidates"}:
                pairs.append(f"{key_label}：{item_text or '无'}")
        return "；".join(pairs) if pairs else "未提供"
    text = format_review_value(value, record_type=record_type, field=field)
    if not text:
        return "未提供"
    if isinstance(value, list):
        suffix = f"等{len(value)}项" if len(value) > 6 else ""
        return "、".join([text, suffix]) if suffix else text
    return text if len(text) <= 120 else f"{text[:117]}..."


def _business_value_zh(value: Any, *, record_type: str = "") -> str:
    return _compact_business_value_zh(value, record_type=record_type)


def enrich_review_risk_presentation(
    risk: dict[str, Any],
    *,
    fallback_reason_zh: str | None = None,
    fallback_action_zh: str | None = None,
    context: ReviewSentenceContext | None = None,
) -> dict[str, Any]:
    """Expose exact conflicting fields and values to humans and duty agents.

    主句由统一翻译口从结构化事实生成（哪一行、哪个字段、看到的值、系统先填
    的值、要你做什么）；都没有时只出大白话标题。创建 Review 与读取历史
    Review 传同样的 ``context``（Owner payload + 盲读证据）就会得到同一句话。
    """

    output = dict(risk)
    sentence_context = context or ReviewSentenceContext()
    record_type = str(sentence_context.record_type or "").strip()
    subject = review_subject(
        output.get("field"),
        record_type=record_type,
        owner_payload=sentence_context.owner_payload,
    )
    field_label = field_label_zh(
        output.get("field"),
        record_type=record_type,
    )
    observed_value = output.get("observed_value")
    code = str(output.get("code") or "")
    definition = REVIEW_RISK_DEFINITIONS.get(code)
    plain_title = plain_review_title_zh(code, subject) or (
        str(definition["title_zh"]) if definition is not None else ""
    )
    plain_action = plain_review_action_zh(code, subject) or (
        str(definition["human_action_zh"]) if definition is not None else ""
    )
    # 存量 risk 里存的旧官话标题/动作只当兜底来源，不再直接展示。
    stored_action = str(
        output.get("human_action_zh")
        or output.get("required_action_zh")
        or fallback_action_zh
        or ""
    ).strip()
    concrete_reason: str | None = None
    concrete_action: str | None = None
    rendered = render_module_rule_sentences(output, sentence_context)
    owner_rendered = rendered is not None
    if rendered is None:
        rendered = render_generic_sentences(output, sentence_context)
    if rendered is not None:
        concrete_reason = rendered[0]
        concrete_action = rendered[1] or None
    if concrete_reason is None:
        concrete_reason = plain_title or clean_chinese_note(fallback_reason_zh)
    action = (
        concrete_action
        or stored_concrete_action_zh(stored_action)
        or plain_action
    )
    ask_class_label = ask_class_zh(code)
    reason = concrete_reason or plain_title
    if ask_class_label and reason and not reason.startswith("【"):
        # 审核页按三类（读不清 / 和已有记录对不上 / 系统里没有）标出原因。
        reason = f"【{ask_class_label}】{reason}"
    summary_note = clean_chinese_note(risk_audit_summary(output))
    output.update(
        {
            "field_label_zh": field_label,
            "current_value_zh": _business_value_zh(
                observed_value, record_type=record_type
            ),
            "risk_title_zh": concrete_reason if owner_rendered else plain_title or None,
            "ask_class_zh": ask_class_label,
            "reason_zh": reason,
            "required_action_zh": action,
            "why_not_closed_zh": concrete_reason or plain_title,
            "minimum_human_action_zh": action,
            "audit_note_zh": (
                f"系统说明：{summary_note}" if summary_note else None
            ),
        }
    )
    return output


async def _unapplied_answer_id(db: AsyncSession, row: WechatReview) -> str | None:
    """Use the existing answer authority, without restoring or changing a round."""
    from .answered_review_execution_service import (
        AnsweredReviewExecutionError, _verify_answer_authority,
    )
    from .business_agent_terminal_state_service import (
        decision_lineage, verified_consumed_owner_decision, verified_owner_answer_recovery,
    )

    original_id = _review_payload_decision_id(row.suggested_data_json)
    if not original_id or row.review_status != "pending":
        return None
    current = await read_resident_case(f"REV-{row.id}", scope="codex_patrol") or {}
    if not isinstance(current, dict):
        return None
    answer = current.get("latest_answer") or {}
    if (current.get("answer_status") not in {"queued", "consumed"}
            or not isinstance(answer, dict) or not answer.get("answer_id")
            or not answer.get("answer")):
        return None
    try:
        await _verify_answer_authority(
            db, event_key=f"wechat-review:{row.id}",
            answer_id=answer["answer_id"], answer_text=answer["answer"],
        )
    except AnsweredReviewExecutionError:
        return None
    decisions = await list_decisions(
        source_kind="wechat", source_id=str(row.wechat_message_id), record_type=row.suggested_type,
        blobs=("decision_json",),
    ) if row.suggested_type is not None else []
    lineage = {item.decision_id: {
        **decision_row_payload(item), "state": item.state,
        "source_kind": item.source_kind, "source_id": item.source_id, "record_type": item.record_type,
        "supersedes_decision_id": item.supersedes_decision_id,
    } for item in decisions}
    applied = any(
        verified_consumed_owner_decision(payload)
        and (original_id in decision_lineage(decision_id, lineage)
             or verified_owner_answer_recovery(payload, original_decision_id=original_id,
                                                original_answer_id=str(answer["answer_id"])))
        for decision_id, payload in lineage.items()
    )
    return None if applied else str(answer["answer_id"])


async def _answered_candidate_source_basis(db, *, decision, command, candidate, catalog, source_cluster_id):
    from .business_agent_source_manifest import persisted_manifest_source_hashes_v2, SourceManifestError
    from .business_agent_registry import evidence_field_path
    from .source_cluster_store import get_clusters

    old_refs = tuple(command.get("source_refs") or ())
    refs = candidate.source_refs
    if old_refs == refs:
        hashes, _, _, version = await load_source_cluster_experience_evidence(
            db, agent_name=decision.agent_name, decision_id=decision.decision_id, source_refs=refs)
        return version == SOURCE_IDENTITY_HASH_VERSION and hashes == {
            ref: catalog.get(ref, {}).get("source_sha256") for ref in refs}
    if not source_cluster_id or not set(refs) < set(old_refs):
        return False
    spec = get_runtime_record_spec(candidate.record_type, agent_name=candidate.agent_name)
    if spec is None or spec.owner_review_identity_matches is None:
        return False
    original = decision_row_payload(decision)
    risks = original.get("business_risks") or []
    fields = {risk.get("field") for risk in risks}
    removed = set(old_refs) - set(refs)
    if (not fields or any(removed.intersection(risk.get("source_refs") or ()) for risk in risks)
            or any(item.get("source_ref") in removed and evidence_field_path(item) in fields
                   for item in (command.get("evidence") or {}).get("field_evidence") or ())):
        return False
    hashes, version, old_manifest = await load_source_cluster_experience_manifest(
        db, agent_name=decision.agent_name, decision_id=decision.decision_id, source_refs=old_refs)
    row = (await get_clusters([int(source_cluster_id)], blobs=("manifest_json",))).get(int(source_cluster_id))
    if row is None or row.agent_name != candidate.agent_name or version != SOURCE_IDENTITY_HASH_VERSION:
        return False
    try:
        manifest = json.loads(row.manifest_json or "{}")
        if not isinstance(manifest, dict):
            return False
        current_hashes = persisted_manifest_source_hashes_v2(manifest)
    except (TypeError, ValueError, SourceManifestError):
        return False
    def complete(value):
        sources, parts = value.get("sources") or (), value.get("parts") or ()
        refs = [part.get("part_ref") for part in parts]
        expected = [ref for source in sources for ref in source.get("part_refs") or ()]
        return (bool(sources) and bool(parts) and all(source.get("part_refs") for source in sources)
                and len(refs) == len(set(refs)) and len(expected) == len(set(expected)) and set(refs) == set(expected)
                and all(part.get("status") == "available" and part.get("kind")
                        and part.get("kind") not in {"unknown", "unavailable"} for part in parts))
    return (old_manifest is not None and complete(old_manifest) and complete(manifest)
            and len(manifest["sources"]) == row.expected_source_count
            and len(manifest["parts"]) == row.expected_part_count
            and current_hashes == hashes
            and all(hashes.get(ref) == catalog.get(ref, {}).get("source_sha256") for ref in refs))


async def retain_unapplied_answer_review(
    db: AsyncSession, *, candidate: CompiledCandidateV1, preview: OwnerPreviewV1,
    source_cluster_id: int | None = None,
) -> tuple[DecisionRecord, dict[str, Any]] | SourceChangedReview | None:
    """Hold automatic execution at the one Review that owns an unexecuted answer."""
    spec = get_runtime_record_spec(candidate.record_type, agent_name=candidate.agent_name)
    if spec is None or not candidate.source_refs:
        return None
    compare = spec.owner_review_identity_matches
    refs = candidate.source_refs
    catalog = (preview.normalized_command.get("evidence") or {}).get("source_catalog") or {}
    hashes = {ref: catalog.get(ref, {}).get("source_sha256") for ref in refs}
    if any(not hashes[ref] or catalog.get(ref, {}).get("source_identity_hash_version")
           != SOURCE_IDENTITY_HASH_VERSION for ref in refs):
        return None
    source_ids = [int(ref.split(":", 1)[1]) for ref in refs if ref.startswith("wechat:")]
    if len(source_ids) != len(refs):
        return None
    rows = await list_reviews(
        "wechat", source_ids=source_ids, types=[candidate.record_type], statuses=["pending"],
    )
    matches = []
    unapplied_same_source = False
    changed = []
    unapplied_count = 0
    pending_changed = []
    for row in rows:
        original_id = _review_payload_decision_id(row.suggested_data_json)
        decision = await _decision_where(
            original_id, agent_name=candidate.agent_name, record_type=candidate.record_type,
        ) if original_id else None
        if decision is None:
            continue
        command = decision_row_payload(decision).get("owner_command") or {}
        answer_id = await _unapplied_answer_id(db, row)
        source_decision, source_command = decision, command
        source_change = decision_row_payload(decision).get("source_change_review")
        if source_change and not answer_id:
            # The new Review may be retried before its source-cluster result
            # is finalized. Its server-persisted origin carries the already
            # validated immutable manifest; no answer authority is inherited.
            source_decision = await _decision_where(
                source_change.get("original_decision_id"),
                agent_name=decision.agent_name, record_type=decision.record_type,
            )
            if source_decision is None:
                raise BusinessAgentReviewV2Error("pending_source_changed_review_requires_answer")
            source_command = decision_row_payload(source_decision).get("owner_command") or {}
        source_matches = await _answered_candidate_source_basis(
            db, decision=source_decision, command=source_command, candidate=candidate, catalog=catalog,
            source_cluster_id=source_cluster_id,
        )
        if (answer_id and not source_matches and set(refs) <= set(command.get("source_refs") or ())):
            raise BusinessAgentReviewV2Error("unapplied_answer_candidate_source_basis_changed_or_missing")
        if not source_matches:
            answer_id = None
        if not answer_id and decision_row_payload(decision).get("source_change_review"):
            if not source_matches or command.get("payload") != preview.normalized_command.get("payload"):
                raise BusinessAgentReviewV2Error("pending_source_changed_review_requires_answer")
            pending_changed.append((decision, {"source_kind": "wechat", "review_id": row.id,
                              "payload": json.loads(row.suggested_data_json)}))
        if answer_id:
            unapplied_same_source = True
            unapplied_count += 1
            old_payload = command.get("payload") or {}
            new_payload = preview.normalized_command.get("payload") or {}
            if (await compare(db, old_payload, new_payload) if compare else old_payload == new_payload):
                matches.append((row, decision, answer_id))
            elif spec.owner_source_change_review is not None:
                risks = await spec.owner_source_change_review(db, old_payload, new_payload)
                if risks:
                    case = await read_resident_case(f"REV-{row.id}", scope="codex_patrol")
                    original_answer = (case["latest_answer"])["answer"]
                    changed.append(SourceChangedReview(row, decision, answer_id, original_answer,
                        tuple({**risk, "source_refs": list(refs)} for risk in risks)))
    if pending_changed:
        if len(pending_changed) != 1 or unapplied_count:
            raise BusinessAgentReviewV2Error("unapplied_answer_candidate_identity_not_unique_or_changed")
        return pending_changed[0]
    if not matches and len(changed) == 1 and unapplied_count == 1:
        return changed[0]
    if len(matches) > 1 or (unapplied_same_source and not matches):
        raise BusinessAgentReviewV2Error("unapplied_answer_candidate_identity_not_unique_or_changed")
    if not matches:
        return None
    row, decision, answer_id = matches[0]
    if preview.risks and not isinstance(decision_row_payload(decision).get("business_risks"), list):
        raise BusinessAgentReviewV2Error("unapplied_answer_original_risk_basis_missing")
    payload = await retain_answered_review_risks(
        db, row=row, decision=decision, candidate=candidate, preview=preview, answer_id=answer_id,
    )
    return decision, {"source_kind": "wechat", "review_id": row.id, "payload": payload}


async def retain_answered_review_risks(db, *, row, decision, candidate, preview, answer_id):
    """One risk audit merge for ordinary retention and explicit source correction."""
    payload = json.loads(row.suggested_data_json or "{}")
    spec = get_runtime_record_spec(candidate.record_type, agent_name=candidate.agent_name)
    refs = candidate.source_refs
    catalog = (preview.normalized_command.get("evidence") or {}).get("source_catalog") or {}
    hashes = {ref: catalog.get(ref, {}).get("source_sha256") for ref in refs}
    # 旧题目轮次已删除；所有者的话不带题，原风险按当时的 Owner 预览区分。
    answered_question = None
    # Preserve the original command/question. Fresh risks are current draft
    # constraints, consumed by the existing partial-answer gateway before apply.
    fresh = build_business_agent_review_v2(
        decision=decision, candidate=candidate, preview=preview,
    ) if preview.risks else {"risks": [], "minimum_edit_fields": []}
    risks = list(payload.get("risks") or [])
    for risk in fresh["risks"]:
        # Existing risk audit carries the actual preview that introduced it;
        # the answer gateway can distinguish it from the immutable old question.
        risk["audit"].update(owner_preview_hash=preview.command_hash, unapplied_answer_id=answer_id,
                             answered_decision_request=answered_question)
        if risk.get("code") == "visual_value_unreadable" or spec.owner_review_risk_matches is not None:
            from .business_agent_registry import evidence_field_path
            evidence = preview.normalized_command.get("evidence") or {}
            field_refs = {item.get("source_ref") for item in evidence.get("field_evidence") or []
                          if evidence_field_path(item) == risk.get("field")}
            risk["audit"]["owner_field_evidence"] = [dict(item) for item in evidence.get("field_evidence") or []
                                                      if evidence_field_path(item) == risk.get("field")]
            risk["audit"]["visual_field_sources"] = [
                {"source_ref": ref, "source_sha256": hashes.get(ref),
                 "source_identity_hash_version": catalog.get(ref, {}).get("source_identity_hash_version")}
                for ref in sorted(field_refs) if ref in hashes
            ]
        def one_risk(item):
            return {"record_type": candidate.record_type, "risks": [item],
                    "minimum_edit_fields": [item.get("field")],
                    "editable_owner_command": {"payload": preview.normalized_command.get("payload") or {}}}
        already_introduced = any(
            (old.get("audit") or {}).get("owner_preview_hash") == preview.command_hash
            and (old.get("audit") or {}).get("formal_context_summary") == risk["audit"].get("formal_context_summary")
            and _same_review_question_fields(one_risk(old), one_risk(risk))
            for old in risks
        )
        if not already_introduced:
            risks.append(risk)
    fields = sorted(set(payload.get("minimum_edit_fields") or ()) | set(fresh["minimum_edit_fields"]))
    if risks != payload.get("risks") or fields != payload.get("minimum_edit_fields"):
        payload.update(risks=risks, minimum_edit_fields=fields)
        payload.pop("case_explanation", None)
        row.suggested_data_json = stable_json(payload)
        await save_review(row)
        await db.flush()
    return payload


def _review_payload_decision_id(raw: str | None, *, allow_legacy: bool = False) -> str | None:
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or (not allow_legacy and payload.get("schema_version") != REVIEW_VERSION)
    ):
        return None
    value = str(payload.get("decision_id") or "").strip()
    return value or None


async def _candidate_rows_for_source_key(
    db: AsyncSession,
    *,
    rows: list[WechatReview] | list[MailReview],
    candidate_source_key: str | None,
    candidate_decision_id: str | None,
    candidate_payload: dict[str, Any] | None = None,
) -> list[WechatReview] | list[MailReview]:
    """Return only projections for one stable candidate identity."""

    if not candidate_source_key and not candidate_decision_id:
        # Direct legacy callers have no Decision identity.  Preserve the old
        # bounded behavior there; the formal semantic path always supplies it.
        return rows
    decision_ids_by_row: dict[int, str] = {}
    for row in rows:
        raw = (
            row.suggested_data_json
            if isinstance(row, WechatReview)
            else row.final_data_json
        )
        decision_id = _review_payload_decision_id(raw)
        if decision_id:
            decision_ids_by_row[int(row.id)] = decision_id
    exact_rows = [
        row
        for row in rows
        if candidate_decision_id
        and decision_ids_by_row.get(int(row.id))
        == candidate_decision_id
    ]
    if not candidate_source_key or not decision_ids_by_row:
        return exact_rows
    decisions = list(
        (await get_decisions(set(decision_ids_by_row.values()), blobs=())).values()
    )
    source_key_by_decision_id = {
        str(decision.decision_id): str(decision.source_key)
        for decision in decisions
    }
    source_key_rows = [
        row
        for row in rows
        if source_key_by_decision_id.get(
            decision_ids_by_row.get(int(row.id), "")
        )
        == candidate_source_key
    ]
    # 待审记录不可哈希：按审核号去重，先出现的在前（和原来按行去重一样）。
    matched = list(
        {int(row.id): row for row in [*exact_rows, *source_key_rows]}.values()
    )
    if matched or candidate_payload is None:
        return matched
    # A historical identity schema may omit a field now required by the
    # registered identity. Recompute facts; never rewrite the historical key.
    command = candidate_payload.get("editable_owner_command") or {}
    record_type = str(candidate_payload.get("record_type") or "")
    if review_partition_scope(record_type, command):
        # The decision key binds the message and one declared partition. An
        # older whole-sheet case or a different partition's case cannot stand
        # in for this question.
        return []
    refs = tuple(candidate_payload.get("source_refs") or ())
    catalog = (command.get("evidence") or {}).get("source_catalog") or {}
    hashes = {ref: catalog.get(ref, {}).get("source_sha256") for ref in refs}
    if not refs or any(
        not hashes[ref] or catalog.get(ref, {}).get("source_identity_hash_version") != SOURCE_IDENTITY_HASH_VERSION
        for ref in refs
    ):
        return []
    decisions_by_id = {row.decision_id: row for row in decisions}
    equivalent = []
    for row in rows:
        decision = decisions_by_id.get(decision_ids_by_row.get(int(row.id), ""))
        if decision is None or decision.record_type != record_type:
            continue
        spec = get_runtime_record_spec(record_type, agent_name=decision.agent_name)
        old_command = decision_row_payload(decision).get("owner_command") or {}
        old_refs = tuple(old_command.get("source_refs") or ())
        if spec is None or old_refs != refs:
            continue
        identity = _identity_payload(spec, facts=old_command.get("payload") or {}, source_refs=refs)
        current_key = decision.agent_name + ":" + _digest({
            "record_type": record_type, "identity": identity, "source_refs": refs,
        })[:32]
        if current_key != candidate_source_key:
            continue
        old_hashes, _, _, version = await load_source_cluster_experience_evidence(
            db, agent_name=decision.agent_name, decision_id=decision.decision_id, source_refs=refs,
        )
        raw = row.suggested_data_json if isinstance(row, WechatReview) else row.final_data_json
        old_payload = json.loads(raw or "{}")
        if version == SOURCE_IDENTITY_HASH_VERSION and old_hashes == hashes and _same_review_question_fields(old_payload, candidate_payload):
            equivalent.append(row)
    return equivalent if len(equivalent) == 1 else []


def normalize_unreadable_review_risk_pair(old, new, command, hashes, version, manifest=None):
    """Compare one unknown image fact without changing persisted risk evidence."""
    if (old.get("code") != "visual_value_unreadable" or new.get("code") != old.get("code")
            or old.get("field") != new.get("field") or old.get("observed_value") is not None
            or version != SOURCE_IDENTITY_HASH_VERSION):
        return old, new
    observed = new.get("observed_value")
    if (not isinstance(observed, dict)
            or not {"primary", "blind", "reread"}.issubset(observed)
            or set(observed) - {"primary", "blind", "reread", "reread_status", "reread_crop_box_normalized"}
            or any(observed[key] is not None for key in ("primary", "blind", "reread"))
            or observed.get("reread_status") != "reread_unreadable"):
        return old, new
    crop = observed.get("reread_crop_box_normalized")
    if (crop is not None and (not isinstance(crop, list) or len(crop) != 4
            or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in crop)
            or crop[0] >= crop[2] or crop[1] >= crop[3])):
        return old, new
    from .business_agent_registry import evidence_field_path
    original_refs = {item.get("source_ref") for item in (command.get("evidence") or {}).get("field_evidence") or []
                     if evidence_field_path(item) == old.get("field")}
    if not original_refs and isinstance(manifest, dict):
        from .source_contract import persisted_manifest_source_hashes_v2, SourceManifestError
        refs = set(old.get("source_refs") or [])
        coverage = manifest.get("coverage") or {}
        parts = manifest.get("parts") or []
        records = manifest.get("sources") or []
        if (manifest.get("source_identity_hash_version") != SOURCE_IDENTITY_HASH_VERSION
                or coverage.get("unavailable_part_refs") != []
                or coverage.get("source_count") != len(records) or coverage.get("part_count") != len(parts)):
            return old, new
        try:
            if persisted_manifest_source_hashes_v2(manifest, source_refs=refs) != {ref: hashes.get(ref) for ref in refs}:
                return old, new
        except SourceManifestError:
            return old, new
        bound = [item for item in parts if item.get("source_ref") in refs]
        declared = [ref for item in records if item.get("source_ref") in refs for ref in item.get("part_refs") or []]
        if (not bound or len(declared) != len(set(declared))
                or set(declared) != {item.get("part_ref") for item in bound}
                or any(item.get("status") != "available" or item.get("kind") not in {"image", "text"}
                       or item.get("role") not in {"source_image", "wechat_message_text"} for item in bound)):
            return old, new
        images = [item for item in bound if item.get("kind") == "image"]
        if len(images) != 1:
            return old, new
        original_refs = {images[0].get("source_ref")}
    sources = (new.get("audit") or {}).get("visual_field_sources") or []
    if len(original_refs) != 1 or len(sources) != 1:
        return old, new
    source = sources[0]
    ref = source.get("source_ref")
    if (original_refs != {ref} or not ref or ref not in set(old.get("source_refs") or [])
            or set(new.get("source_refs") or []) != {ref}
            or source.get("source_identity_hash_version") != SOURCE_IDENTITY_HASH_VERSION
            or not hashes.get(ref) or source.get("source_sha256") != hashes[ref]):
        return old, new
    return {**old, "source_refs": [ref]}, {**new, "source_refs": [ref], "observed_value": None}


def owner_review_risk_equivalent(*, spec, old, new, command, hashes, version):
    """Dispatch field semantics only after exact immutable image evidence matches."""
    compare = spec.owner_review_risk_matches if spec else None
    audit = new.get("audit") or {}
    sources = audit.get("visual_field_sources") or []
    refs = set(old.get("source_refs") or ())
    if (compare is None or version != SOURCE_IDENTITY_HASH_VERSION or not refs
            or refs != set(new.get("source_refs") or ())
            or {item.get("source_ref") for item in sources} != refs
            or len(sources) != len(refs)
            or any(item.get("source_identity_hash_version") != version
                   or hashes.get(item.get("source_ref")) != item.get("source_sha256")
                   or not item.get("source_sha256") for item in sources)):
        return False
    return compare(old, new, command, audit.get("owner_field_evidence"),
                   audit.get("answered_decision_request"))


def _same_review_question_fields(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Match the exact unknown slots, including a unique legacy bare leaf."""
    from .answered_review_execution_service import _answered_review_fields

    new_owner = (new.get("editable_owner_command") or {}).get("payload") or {}
    old_owner = (old.get("editable_owner_command") or {}).get("payload") or {}
    old_risks = old.get("risks") or []
    new_risks = new.get("risks") or []
    spec = get_runtime_record_spec(str(new.get("record_type") or ""))
    if (
        spec is None or old.get("record_type") != new.get("record_type")
        or not old_risks or len(old_risks) != len(new_risks)
        or any(not isinstance(risk, dict) or risk.get("code") not in spec.review_risks for risk in [*old_risks, *new_risks])
        or set(old.get("minimum_edit_fields") or ()) != {risk.get("field") for risk in old_risks}
        or set(new.get("minimum_edit_fields") or ()) != {risk.get("field") for risk in new_risks}
    ):
        return False
    used: set[int] = set()
    for risk in old_risks:
        matches = []
        old_field = str(risk.get("field") or "")
        for index, current in enumerate(new_risks):
            field = str(current.get("field") or "")
            exists, value = read_materialized_field_value(new_owner, field)
            old_exists, old_value = read_materialized_field_value(old_owner, field)
            if not exists or not old_exists or old_value != value or current.get("observed_value") != risk.get("observed_value"):
                continue
            pointer = "/" + field.replace("[", "/").replace("]", "").replace(".", "/")
            fields = _answered_review_fields(new_owner, {pointer: value}, {old_field}, record_type=new.get("record_type"))
            if old_field not in fields or set(current.get("source_refs") or ()) != set(risk.get("source_refs") or ()):
                continue
            same_code = risk.get("code") == current.get("code")
            legacy_missing_leaf = (
                old_field != field and "." not in old_field and "[" not in old_field
                and old_field not in new_owner and value is None and risk.get("observed_value") is None
                and risk.get("code") == "master_data_ambiguous"
                and current.get("code") == "source_required_field_missing"
            )
            if same_code or legacy_missing_leaf:
                matches.append(index)
        if len(matches) != 1 or matches[0] in used:
            return False
        used.add(matches[0])
    return len(used) == len(new_risks)


async def supersede_source_changed_review(db, *, change: SourceChangedReview) -> None:
    """A persisted replacement question ends old authority without editing it."""
    row = change.review
    row.review_status = "superseded"
    row.reviewer = "business_agent_semantic_runtime"
    row.reviewed_at = utc_now()
    await save_review(row)
    await supersede_review_decision_v2(db, decision_id=change.decision.decision_id,
        source_kind="wechat", source_id=row.wechat_message_id,
        reason="source_changed_requires_new_question")


def build_business_agent_review_v2(
    *,
    decision: DecisionRecord,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
) -> dict[str, Any]:
    decision_payload = decision_row_payload(decision)
    if decision.action != "review" or not preview.risks:
        raise BusinessAgentReviewV2Error(
            "review_projection_requires_review_decision_and_risk"
        )
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentReviewV2Error(
            "review_projection_record_type_unregistered"
        )
    owner_payload = preview.normalized_command.get("payload")
    if not isinstance(owner_payload, dict):
        raise BusinessAgentReviewV2Error(
            "review_projection_owner_payload_missing"
        )
    risk_payloads: list[dict[str, Any]] = []
    sentence_context = ReviewSentenceContext(
        record_type=candidate.record_type,
        agent_name=candidate.agent_name,
        owner_payload=owner_payload if isinstance(owner_payload, dict) else None,
        evidence=(
            preview.normalized_command.get("evidence")
            if isinstance(preview.normalized_command.get("evidence"), dict)
            else None
        ),
    )
    for risk in preview.risks:
        code = str(risk.get("code") or "")
        if (
            code not in REVIEW_RISK_DEFINITIONS
            or code not in spec.review_risks
        ):
            raise BusinessAgentReviewV2Error(
                f"review_risk_not_allowed:{candidate.record_type}:{code}"
            )
        definition = REVIEW_RISK_DEFINITIONS[code]
        field = str(risk.get("field") or "").strip()
        if not is_owner_answerable_review_field(
            record_type=candidate.record_type,
            owner_payload=owner_payload,
            field_path=field,
            agent_name=candidate.agent_name,
        ):
            raise BusinessAgentReviewV2Error(
                "review_risk_field_not_owner_answerable:"
                f"{candidate.record_type}:{field or '<missing>'}"
            )
        risk_payloads.append(
            enrich_review_risk_presentation(
                {
                    "code": code,
                    "field": field,
                    "source_refs": list(
                        risk.get("source_refs") or candidate.source_refs
                    ),
                    "observed_value": risk.get("observed_value"),
                    "evidence_refs": list(
                        risk.get("source_refs") or candidate.source_refs
                    ),
                    "audit": {
                        "formal_context_summary": (
                            risk.get("formal_context_summary")
                            if risk.get("formal_context_summary") is not None
                            else (risk.get("audit") or {}).get("formal_context_summary")
                        ),
                        **(
                            {"original_field": original_field}
                            if (original_field := risk.get("original_field")
                                or (risk.get("audit") or {}).get("original_field"))
                            else {}
                        ),
                    },
                },
                fallback_reason_zh=str(
                    risk.get("message_zh") or definition["title_zh"]
                ),
                fallback_action_zh=str(
                    risk.get("human_action_zh")
                    or review_risk_human_action_zh(
                        code, agent_name=candidate.agent_name
                    )
                ),
                context=sentence_context,
            )
        )
    risk_payloads = order_by_ask_class(risk_payloads)
    fields = sorted(
        {
            str(item["field"])
            for item in risk_payloads
            if item.get("field")
        }
    )
    return {
        "schema_version": REVIEW_VERSION,
        "decision_id": decision.decision_id,
        "parent_decision_id": (
            decision.supersedes_decision_id
            or decision_payload.get("supersedes_decision_id")
        ),
        "parent_proposed_payload": decision_payload.get(
            "parent_proposed_payload"
        ),
        "record_type": candidate.record_type,
        "source_kind": decision.source_kind,
        "source_id": decision.source_id,
        "source_refs": list(candidate.source_refs),
        "source_change_review": decision_payload.get("source_change_review"),
        "risks": risk_payloads,
        "minimum_edit_fields": fields,
        "editable_owner_command": {
            "schema_version": preview.normalized_command.get(
                "schema_version"
            ),
            "record_type": candidate.record_type,
            "business_date": candidate.business_date,
            "source_refs": list(candidate.source_refs),
            "payload": preview.normalized_command.get("payload") or {},
            "formal_context": preview.normalized_command.get("formal_context") or [],
            "evidence": preview.normalized_command.get("evidence") or {},
        },
        "owner_preview_hash": preview.command_hash,
        "runtime_fingerprint": runtime_fingerprint(),
        "decision_versions": {
            "decision": decision_payload.get("schema_version"),
            "runtime": decision_payload.get("runtime_version"),
            "observation": decision_payload.get(
                "observation_schema_version"
            ),
            "context_tools": decision_payload.get(
                "context_tools_version"
            ),
            "visual_verification": decision_payload.get(
                "visual_verification_version"
            ),
            "owner_preview": decision_payload.get(
                "owner_preview_version"
            ),
            "review_policy": decision_payload.get(
                "review_policy_version"
            ),
        },
    }


def _preserve_unchanged_case_explanation(previous_raw: str | None, payload: dict[str, Any]) -> None:
    from .review_case_explanation import review_explanation_material_digest
    try:
        previous = json.loads(previous_raw or "{}")
    except (TypeError, ValueError):
        return
    explanation = previous.get("case_explanation")
    if explanation and review_explanation_material_digest(previous) == review_explanation_material_digest(payload):
        payload["case_explanation"] = explanation


async def _project_wechat_review(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    payload: dict[str, Any],
    candidate_source_key: str | None = None,
    target_review_id: int | None = None,
    separate_question: bool = False,
) -> WechatReview:
    rows = await list_reviews(
        "wechat", source_ids=[message_id], statuses=["pending"], types=[record_type], newest_first=True,
    )
    if target_review_id is not None:
        row = await get_wechat_review(target_review_id)
        if row is None:
            raise BusinessAgentReviewV2Error(
                "target_wechat_review_not_found"
            )
        if int(row.wechat_message_id) != message_id:
            raise BusinessAgentReviewV2Error(
                "target_wechat_review_source_mismatch"
            )
        if row.review_status not in {"pending", "rejected"}:
            raise BusinessAgentReviewV2Error(
                "target_wechat_review_not_editable"
            )
        # A legacy/manual workbench edit already names the exact Review row
        # the human is resolving.  Re-project the Owner risk onto that row;
        # do not search by type and accidentally consume an independent
        # candidate on the same source.
        candidate_rows = []
    else:
        if separate_question:
            rows = [r for r in rows if _review_payload_decision_id(r.suggested_data_json) == payload.get("decision_id")]
        candidate_rows = await _candidate_rows_for_source_key(
            db,
            rows=rows,
            candidate_source_key=candidate_source_key,
            candidate_decision_id=(
                str(payload.get("decision_id") or "") or None
            ),
            candidate_payload=payload,
        )
        row = candidate_rows[0] if candidate_rows else None
    supplement = (payload.get("editable_owner_command", {}).get("evidence") or {}).get("pending_fact_supplement")
    if isinstance(supplement, dict):
        if row is None or row.id != supplement.get("review_id"):
            raise BusinessAgentReviewV2Error("pending_fact_projection_identity_changed")
        supplementary_id = supplement.get("supplementary_review_id")
        if supplementary_id is not None:
            other = await get_wechat_review(supplementary_id)
            siblings = await list_reviews("wechat", source_ids=[other.wechat_message_id], statuses=["pending"])
            await reconcile_review_projections_for_source(db, source_kind="wechat",
                source_id=other.wechat_message_id, active_review_ids={sibling.id for sibling in siblings if sibling.id != other.id},
                lifecycle_reason_code="pending_fact_evidence_supplement:" + str(payload.get("decision_id")))
    is_new = row is None
    if row is None:
        row = WechatReview(
            wechat_message_id=message_id,
            suggested_type=record_type,
            review_status="pending",
        )
    row.suggested_type = record_type
    _preserve_unchanged_case_explanation(row.suggested_data_json, payload)
    row.suggested_data_json = stable_json(payload)
    row.review_status = "pending"
    row.reviewer = "business_agent_semantic_runtime"
    if target_review_id is not None:
        row.reviewed_at = None
        row.final_type = None
        row.final_data_json = None
    row = await insert_review(row) if is_new else await save_review(row)
    # 待审已在 ERPNext：消息读单状态紧接着直接写消息口（写不进去原样往上抛）。
    message = await load_source_message(db, message_id)
    if message is not None:
        await save_parse_state(
            message,
            "pending_review",
            parsed_type=record_type,
            parsed_data_json=stable_json(payload),
            parse_confidence=None,
        )
    await db.flush()
    if candidate_rows[1:]:
        await reconcile_review_projections_for_source(
            db, source_kind="wechat", source_id=message_id, active_review_ids={row.id},
            replacement_notes={duplicate.id: f"已由待审 {row.id} 取代" for duplicate in candidate_rows[1:]},
            replaced_decision_ids=set(), lifecycle_reason_code="new_business_agent_decision_projection",
        )
    return row


async def claim_pending_fact_supplement(db: AsyncSession, *, candidate: CompiledCandidateV1) -> None:
    """Pin the untouched pending projection in the caller's Owner transaction.

    A no-change CAS acquires the existing writer lock before Decision reserve
    or business apply. An answered, edited or resolved case cannot be replaced
    by a stale supplementation plan; outer rollback covers every later step.
    """
    import hashlib
    supplement = (candidate.command.get("evidence") or {}).get("pending_fact_supplement")
    if not isinstance(supplement, dict):
        return
    row = await get_wechat_review(supplement.get("review_id"))
    if (row is None or row.review_status != "pending"
            or row.reviewer not in {None, "business_agent_semantic_runtime"} or row.final_data_json
            or hashlib.sha256(str(row.suggested_data_json or "").encode()).hexdigest() != supplement.get("expected_review_sha256")):
        raise BusinessAgentReviewV2Error("pending_fact_supplement_snapshot_changed")
    # 原来是老库里一次不改值的比对再写（拿到写锁）：改成读出整张待办核原状态和建议内容、原样整单保存（核修改时间）。
    pinned = await save_review_where(
        "wechat", row.id, values={},
        when=lambda current: (current.review_status == "pending"
                              and current.suggested_data_json == row.suggested_data_json),
    )
    if pinned is None:
        raise BusinessAgentReviewV2Error("pending_fact_supplement_cas_conflict")
    prior_payload = json.loads(row.suggested_data_json)
    original = await _decision_where(
        prior_payload.get("decision_id") if prior_payload.get("decision_id") == supplement.get("decision_id") else None,
        source_key=candidate.source_key, agent_name=candidate.agent_name, record_type=candidate.record_type,
        state="review_pending", action="review")
    if original is None:
        raise BusinessAgentReviewV2Error("pending_fact_supplement_decision_changed")
    answer = await read_resident_case(f"REV-{row.id}", scope="codex_patrol") or {}
    if not isinstance(answer, dict) or answer.get("latest_answer") or answer.get("answer_status") in {"queued", "consumed"}:
        raise BusinessAgentReviewV2Error("pending_fact_supplement_already_answered")
    supplementary_id = supplement.get("supplementary_review_id")
    if supplementary_id is not None:
        other = await get_wechat_review(supplementary_id)
        if (other is None or other.review_status != "pending" or other.id == row.id
                or other.reviewer not in {None, "business_agent_semantic_runtime"} or other.final_data_json
                or other.suggested_type != row.suggested_type
                or hashlib.sha256(str(other.suggested_data_json or "").encode()).hexdigest() != supplement.get("expected_supplementary_review_sha256")):
            raise BusinessAgentReviewV2Error("pending_fact_supplementary_snapshot_changed")
        old_payload, other_payload = json.loads(row.suggested_data_json), json.loads(other.suggested_data_json)
        from .business_agent_existing_document_match import _as_date, _processor_carryover, pending_fact_row_alignment
        original = await _decision_where(old_payload.get("decision_id"),
            state="review_pending", source_key=candidate.source_key)
        secondary = await _decision_where(other_payload.get("decision_id"),
            state="review_pending", agent_name=candidate.agent_name)
        sources = list((await load_source_messages(db, (row.wechat_message_id, other.wechat_message_id))).values())
        prior_payload = old_payload["editable_owner_command"]["payload"]
        other_fact_payload = other_payload["editable_owner_command"]["payload"]
        fact_date = _as_date(prior_payload.get("business_date"))
        carryover = (await _processor_carryover(db, row.suggested_type, prior_payload, other_fact_payload, fact_date)
                     if fact_date is not None else None)
        if (original is None or secondary is None or len(sources) != 2 or len({source.group_name for source in sources}) != 1
                or pending_fact_row_alignment(record_type=row.suggested_type,
                    prior=prior_payload, incoming=other_fact_payload,
                    prior_risks=old_payload.get("risks") or [], carryover_g=carryover) is None):
            raise BusinessAgentReviewV2Error("pending_fact_supplementary_identity_not_proven")
        answer = await read_resident_case(f"REV-{other.id}", scope="codex_patrol") or {}
        if not isinstance(answer, dict) or answer.get("latest_answer") or answer.get("answer_status") in {"queued", "consumed"}:
            raise BusinessAgentReviewV2Error("pending_fact_supplementary_already_answered")
        pinned_other = await save_review_where(
            "wechat", other.id, values={},
            when=lambda current: (current.review_status == "pending"
                                  and current.suggested_data_json == other.suggested_data_json),
        )
        if pinned_other is None:
            raise BusinessAgentReviewV2Error("pending_fact_supplementary_cas_conflict")


async def _project_mail_review(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    payload: dict[str, Any],
    candidate_source_key: str | None = None,
) -> MailReview:
    rows = await list_reviews(
        "mail", source_ids=[message_id], sources=["agent"], statuses=["needs_review"], types=[record_type],
        newest_first=True,
    )
    candidate_rows = await _candidate_rows_for_source_key(
        db,
        rows=rows,
        candidate_source_key=candidate_source_key,
        candidate_decision_id=str(payload.get("decision_id") or "") or None,
        candidate_payload=payload,
    )
    row = candidate_rows[0] if candidate_rows else None
    for duplicate in candidate_rows[1:]:
        duplicate.decision_status = "skipped"
        duplicate.reviewer = "business_agent_semantic_runtime"
        duplicate.reviewed_at = utc_now()
        duplicate.notes = "superseded_by_new_business_agent_decision"
        await save_review(duplicate)
    is_new = row is None
    if row is None:
        row = MailReview(
            mail_message_id=message_id,
            decision_status="needs_review",
            decision_type=record_type,
            source="agent",
        )
    row.reviewer = "business_agent_semantic_runtime"
    _preserve_unchanged_case_explanation(row.final_data_json, payload)
    row.final_data_json = stable_json(payload)
    row.notes = "；".join(
        str(item["why_not_closed_zh"])
        for item in payload["risks"]
    )
    row = await insert_review(row) if is_new else await save_review(row)
    await db.flush()
    # 邮件记在 ERPNext 往来记录上：待审单落进老库这一事务后，经邮件口把邮件这几栏写回（写不进去原样往上抛）。
    mail_store = _mail_store()
    if await mail_store.get_mail(message_id, with_body=False) is not None:
        await mail_store.update_mail(
            message_id, status="needs_review", review_status="needs_review", agent_status="success",
            agent_classification=record_type, agent_summary=row.notes, agent_suggestion_json=stable_json(payload),
        )
    return row


def _mail_store() -> Any:
    """邮件口：来源接入依赖本模块，不能反过来直接引用，经来源接入登记的组合能力取（和消息口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")


async def project_business_agent_review_v2(
    db: AsyncSession,
    *,
    decision: DecisionRecord,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    target_wechat_review_id: int | None = None,
) -> dict[str, Any]:
    payload = build_business_agent_review_v2(
        decision=decision,
        candidate=candidate,
        preview=preview,
    )
    try:
        source_id = int(decision.source_id or "")
    except ValueError as exc:
        raise BusinessAgentReviewV2Error(
            "review_source_id_invalid"
        ) from exc
    prior = await current_review_projection_for_decision(db, decision=decision)
    if prior is not None:
        _preserve_unchanged_case_explanation(stable_json(prior["payload"]), payload)
    if decision.source_kind == "wechat":
        row = await _project_wechat_review(
            db,
            message_id=source_id,
            record_type=candidate.record_type,
            payload=payload,
            candidate_source_key=decision.source_key,
            target_review_id=target_wechat_review_id,
            separate_question=bool(decision_row_payload(decision).get("source_change_review")),
        )
        return {
            "source_kind": "wechat",
            "review_id": row.id,
            "payload": payload,
        }
    if decision.source_kind == "mail":
        if target_wechat_review_id is not None:
            raise BusinessAgentReviewV2Error(
                "target_wechat_review_source_kind_invalid"
            )
        row = await _project_mail_review(
            db,
            message_id=source_id,
            record_type=candidate.record_type,
            payload=payload,
            candidate_source_key=decision.source_key,
        )
        return {
            "source_kind": "mail",
            "review_id": row.id,
            "payload": payload,
        }
    raise BusinessAgentReviewV2Error(
        f"review_source_kind_invalid:{decision.source_kind}"
    )


async def current_review_projection_for_decision(
    db: AsyncSession,
    *,
    decision: DecisionRecord,
) -> dict[str, Any] | None:
    """Return the one active domain Review projected by a Review Decision."""

    if decision.action != "review" or decision.state != "review_pending":
        return None
    try:
        source_id = int(decision.source_id or "")
    except ValueError as exc:
        raise BusinessAgentReviewV2Error(
            "review_source_id_invalid"
        ) from exc
    matches: list[dict[str, Any]] = []
    if decision.source_kind == "wechat":
        rows = await list_reviews("wechat", source_ids=[source_id], statuses=["pending"])
        for row in rows:
            try:
                payload = json.loads(str(row.suggested_data_json or ""))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (
                isinstance(payload, dict)
                and str(payload.get("decision_id") or "")
                == decision.decision_id
            ):
                matches.append(
                    {
                        "source_kind": "wechat",
                        "review_id": int(row.id),
                        "payload": payload,
                    }
                )
    elif decision.source_kind == "mail":
        rows = await require_mail_channel().read_reviews(
            db, message_ids=[source_id], source="agent", statuses=["needs_review"],
        )
        for row in rows:
            try:
                payload = json.loads(str(row.final_data_json or ""))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (
                isinstance(payload, dict)
                and str(payload.get("decision_id") or "")
                == decision.decision_id
            ):
                matches.append(
                    {
                        "source_kind": "mail",
                        "review_id": int(row.id),
                        "payload": payload,
                    }
                )
    else:
        raise BusinessAgentReviewV2Error(
            f"review_source_kind_invalid:{decision.source_kind}"
        )
    if len(matches) > 1:
        raise BusinessAgentReviewV2Error(
            "review_decision_has_multiple_active_projections"
        )
    return matches[0] if matches else None


def _whole_sheet_replacement_note(
    row: WechatReview, results: tuple[dict[str, Any], ...],
) -> str | None:
    if not results:
        return None
    spec = get_runtime_record_spec(row.suggested_type)
    if spec is None or spec.review_partition is None:
        return None
    if not _review_payload_decision_id(row.suggested_data_json):
        return None
    command = json.loads(row.suggested_data_json).get("editable_owner_command") or {}
    return spec.review_partition.whole_sheet_note(command, results)


def _review_row_identities(spec, command: dict[str, Any]) -> set[str]:
    """Split the registered identity by row, keeping sibling fields together."""
    arrays = {path.split("[]", 1)[0] for path in spec.identity_fields if "[]" in path}
    if len(arrays) != 1:
        return set()
    array = next(iter(arrays))
    facts = command.get("payload") or {}
    if "." in array or not isinstance(facts.get(array), list):
        return set()
    identities = set()
    for row in facts[array]:
        identity = _identity_payload(spec, facts={**facts, array: [row]}, source_refs=(), canonical_numbers=True)
        if not any(values for path, values in identity.items() if path.startswith(f"{array}[].")):
            return set()
        identities.add(stable_json(identity))
    return identities


def _covered_review_references(
    row: WechatReview, decision: DecisionRecord, replacements: tuple[ReviewReplacement, ...],
) -> tuple[str, ...]:
    command = json.loads(row.suggested_data_json).get("editable_owner_command") or {}
    refs = frozenset(command.get("source_refs") or ())
    if not refs:
        return ()
    spec = get_runtime_record_spec(row.suggested_type, agent_name=decision.agent_name)
    old_identities = _review_row_identities(spec, command) if spec is not None else set()
    by_identity = {}
    for replacement in replacements:
        current = replacement.command
        if (replacement.agent_name != decision.agent_name
                or current.get("record_type") != row.suggested_type
                or frozenset(current.get("source_refs") or ()) != refs):
            continue
        if (current.get("evidence") or {}).get("processing_row_evidence_scoped") and row.suggested_type == "processing_tasks":
            row_keys = compiler_policy().owner.processing_source_row_keys
            old_keys = set(row_keys(command))
            if old_keys and old_keys == set(row_keys(current)):
                return replacement.references
            continue
        if decision.source_key == current.get("source_key"):
            return replacement.references
        if old_identities:
            for identity in _review_row_identities(spec, current) & old_identities:
                by_identity.setdefault(identity, replacement.references)
    if old_identities and old_identities <= by_identity.keys():
        return tuple(dict.fromkeys(ref for identity in sorted(old_identities) for ref in by_identity[identity]))
    return ()


async def reconcile_review_projections_for_source(
    db: AsyncSession,
    *,
    source_kind: str,
    source_id: int,
    active_review_ids: set[int],
    replaced_decision_ids: set[str] | None = None,
    replacements: tuple[ReviewReplacement, ...] = (),
    replacement_notes: dict[int, str] | None = None,
    partition_results: tuple[dict[str, Any], ...] = (),
    lifecycle_reason_code: str = (
        "business_agent_semantic_source_reconciliation"
    ),
) -> list[int]:
    """Retire omitted projections, or only proven replacements on a scoped run."""

    superseded: list[int] = []
    if source_kind == "wechat":
        rows = await list_reviews("wechat", source_ids=[source_id], statuses=["pending"])
        decision_ids = {row.id: _review_payload_decision_id(row.suggested_data_json) for row in rows}
        prior_ids = {decision_id for row_id, decision_id in decision_ids.items()
                     if row_id not in active_review_ids and decision_id is not None}
        prior_decisions = {}
        if replacements and prior_ids:
            prior_decisions = await get_decisions(prior_ids)
        superseded_decisions = set()
        for row in rows:
            if row.id in active_review_ids:
                continue
            split_note = _whole_sheet_replacement_note(row, partition_results)
            note = split_note or (replacement_notes or {}).get(row.id)
            decision = prior_decisions.get(decision_ids[row.id])
            if not note and decision is not None:
                references = _covered_review_references(row, decision, replacements)
                if references:
                    note = f"已由{'、'.join(references)} 取代"
            if (not note and replaced_decision_ids is not None
                    and decision_ids[row.id] not in replaced_decision_ids):
                continue
            if await _unapplied_answer_id(db, row):
                continue
            row.review_status = "superseded"
            row.reviewer = "business_agent_semantic_runtime"
            row.reviewed_at = utc_now()
            if note:
                row.final_data_json = stable_json({"reason_zh": note})
            await save_review(row)
            superseded.append(row.id)
            if decision_id := _review_payload_decision_id(row.suggested_data_json, allow_legacy=True):
                superseded_decisions.add(decision_id)
        still_pending = {
            _review_payload_decision_id(row.suggested_data_json, allow_legacy=True)
            for row in rows if row.review_status == "pending"
        }
        for decision_id in sorted(superseded_decisions - still_pending):
            await supersede_review_decision_v2(
                db, decision_id=decision_id, source_kind="wechat",
                source_id=source_id, reason=lifecycle_reason_code,
            )
    elif source_kind == "mail":
        rows = await list_reviews("mail", source_ids=[source_id], sources=["agent"], statuses=["needs_review"])
        for row in rows:
            if row.id in active_review_ids:
                continue
            row.decision_status = "skipped"
            row.reviewer = "business_agent_semantic_runtime"
            row.reviewed_at = utc_now()
            row.notes = (
                "superseded_by_business_agent_semantic_source_reconciliation"
            )
            await save_review(row)
            superseded.append(row.id)
        terminal_rows = await list_reviews(
            "mail", source_ids=[source_id], sources=["agent"], statuses=["skipped"],
            reviewers=["business_agent_semantic_runtime"],
            predicate=lambda review: review.notes == (
                "superseded_by_business_agent_semantic_"
                "source_reconciliation"
            ),
        )
        for row in terminal_rows:
            try:
                payload = json.loads(str(row.final_data_json or ""))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            decision_id = str(payload.get("decision_id") or "").strip()
            if not decision_id:
                continue
            await supersede_review_decision_v2(
                db,
                decision_id=decision_id,
                source_kind="mail",
                source_id=source_id,
                reason=lifecycle_reason_code,
            )
    await db.flush()
    return superseded


async def write_review_case_explanation(
    db: AsyncSession, *, source_kind: str, review_id: int,
    expected_payload_json: str, explanation: dict[str, Any],
    expected_material_digest: str | None = None,
) -> bool:
    """Display-only CAS: never reproject business fields or change review metadata."""
    kind, pending = ("wechat", "pending") if source_kind == "wechat" else ("mail", "needs_review")
    if expected_material_digest is not None:
        from .review_case_explanation import review_explanation_material_digest
        if review_explanation_material_digest(json.loads(expected_payload_json)) != expected_material_digest:
            return False
        current = await get_review(kind, review_id)
        current_raw = current.payload_json if current is not None and current.status == pending else None
        if current_raw is None or review_explanation_material_digest(json.loads(current_raw)) != expected_material_digest:
            return False
        expected_payload_json = current_raw
    original = json.loads(expected_payload_json)
    if "case_explanation" in original or original.get("schema_version") != REVIEW_VERSION:
        return False
    # Preserve every existing JSON byte (including whitespace/order), only append.
    end = expected_payload_json.rfind("}")
    updated = (expected_payload_json[:end] + ',"case_explanation":' + stable_json(explanation)
               + expected_payload_json[end:])
    column = "suggested_data_json" if kind == "wechat" else "final_data_json"
    saved = await save_review_where(
        kind, review_id, values={column: updated},
        when=lambda current: current.status == pending and current.payload_json == expected_payload_json,
        attempts=1,
    )
    return saved is not None
