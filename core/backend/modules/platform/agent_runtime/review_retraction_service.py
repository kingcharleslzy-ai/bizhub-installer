"""审核撤回：撤回一条微信审核，作废它写出的正式单据并让对应已执行决策失效。

撤回即作废该来源在 ERPNext 的有效单据：按扩展包“来源消息”栏（带这一栏的单据名单是平台运维那一份
``SOURCE_MESSAGE_DOCTYPES``）找这几条消息写出的已提交单，经扩展包执行器原生作废并在每张单上留
“来源消息已撤回”。每张单属于哪一类：库存单据看“BizHub 来源”栏（``<类型>:msg:<号>``），收付款看目录登记的
``erpnext_message_retraction``（单据类型＋筛选栏）；认不出的只在这条消息没有别的待审管着时一起作废。
可撤回类型＝写库存的类型＋登记了 ERPNext 撤回的类型＋平台纠错备注；别的类型在 ERPNext 不是凭证
（生产记录、加工任务、便笺、证据），撤回报明白的人话转更正入口，不悄悄报成功。
"""

from __future__ import annotations

import json
import re
from html import escape
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import decode_comment_payload, document_catalog, is_preview_only
from .original_source_read import SourceMessage
from .read_decision_store import DecisionRecord, list_decisions
from .review_todo_store import WechatReview, list_wechat_reviews

# 不写业务行的平台审核类型（业务纠错备注）：撤回只改审核状态，不是单据。
REVIEW_ONLY_TYPES = frozenset({"correction_note"})


class ReviewRetractionUnsupportedError(ValueError):
    """Raised when a review type cannot be safely retracted generically.

    ``needs_manual_review``：ERPNext 那边认不清或没权限，账未改动，交撤回复核由人处理。"""

    def __init__(self, message: str, *, needs_manual_review: bool = False):
        super().__init__(message)
        self.needs_manual_review = needs_manual_review


def resolve_retraction_final_type(review: WechatReview, message: SourceMessage | None) -> str | None:
    """Resolve the business type whose side effects should be retracted."""

    for value in (
        review.final_type,
        review.suggested_type,
        getattr(message, "parsed_type", None),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return None


def _load_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _int_values(value: Any) -> list[int]:
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    result: list[int] = []
    for raw in raw_values:
        try:
            number = int(raw)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in result:
            result.append(number)
    return result


def related_message_ids_for_retraction(review: WechatReview, message: SourceMessage) -> list[int]:
    """Collect primary and linked WeChat message ids that should be skipped."""

    ids: list[int] = [int(message.id)]
    payloads = [
        _load_json(review.final_data_json),
        _load_json(review.suggested_data_json),
        _load_json(message.parsed_data_json),
    ]
    for payload in payloads:
        for key in (
            "source_message_ids",
            "linked_context_message_ids",
            "correction_of_message_ids",
            "linked_context_message_id",
            "primary_message_id",
        ):
            for item in _int_values(payload.get(key)):
                if item not in ids:
                    ids.append(item)
    return ids


_RECALLED_NOTE = "来源消息已撤回"
# 带“BizHub 来源”栏（``<类型>:msg:<号>``）的库存单据。
_SOURCE_LABEL_DOCTYPES = frozenset({"Stock Entry", "Delivery Note"})


def _operations(symbol: str) -> Any:
    """运维模块依赖本模块，不能反过来直接引用：经它登记的组合能力取（和待审存取口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def supported_retraction_types() -> frozenset[str]:
    """写库存的类型（目录登记了物品种类）和登记了 ERPNext 撤回的类型都写正式凭证，能按来源消息撤。"""

    return REVIEW_ONLY_TYPES | {
        doc_type for doc_type, spec in document_catalog().specs.items()
        if spec.item_kinds or spec.erpnext_message_retraction is not None
    }


def _record_type_of(doctype: str, row: dict[str, Any]) -> str | None:
    """这张 ERPNext 单是哪一类写出的：库存单据的“BizHub 来源”栏，或目录里收付款的登记；认不出给 None。"""

    label = str(row.get("bizhub_source") or "")
    if ":msg:" in label:
        return label.split(":msg:", 1)[0]
    for doc_type, spec in document_catalog().specs.items():
        target = spec.erpnext_message_retraction
        if target is not None and target.doctype == doctype and all(
            str(row.get(field) or "") == str(value) for field, value in target.filters.items()
        ):
            return doc_type
    return None


async def _message_documents(erp: Any, message_ids: list[int], *, include_cancelled: bool = False) -> list[dict[str, Any]]:
    """这几条消息在 ERPNext 写出的已提交单据（新单在前），每张带它属于哪一类。"""

    field = _operations("SOURCE_MESSAGE_FIELD")
    ids = sorted({str(int(message_id)) for message_id in message_ids})
    if not ids:
        return []
    filter_fields: dict[str, set[str]] = {}
    for spec in document_catalog().specs.values():
        if target := spec.erpnext_message_retraction:
            filter_fields.setdefault(target.doctype, set()).update(target.filters)
    documents: list[dict[str, Any]] = []
    for doctype in sorted(_operations("SOURCE_MESSAGE_DOCTYPES")):
        fields = ["name", "creation", "docstatus", "modified", field, *sorted(filter_fields.get(doctype, ()))]
        if doctype in _SOURCE_LABEL_DOCTYPES:
            fields.append("bizhub_source")
        status = ["docstatus", "in", [1, 2]] if include_cancelled else ["docstatus", "=", 1]
        for row in await erp.list(doctype, fields=fields, filters=[[field, "in", ids], status], live=True):
            documents.append({"doctype": doctype, "name": row["name"], "creation": str(row.get("creation") or ""),
                              "docstatus": row["docstatus"], "modified": row["modified"], "record_type": _record_type_of(doctype, row)})
    documents.sort(key=lambda doc: doc["creation"], reverse=True)
    return documents


async def _with_erp(work):
    erp = _operations("ErpClient").from_settings()
    try:
        return await work(erp)
    finally:
        await erp.close()


async def _cancel_message_documents(
    erp: Any, documents: list[dict[str, Any]], *, review_note: str | None = None,
) -> list[str]:
    """经扩展包执行器一次原生作废这些单（新单在前，后写的引用先写的时先撤下游），每张留“来源消息已撤回”和谁撤的。"""

    actions: list[dict[str, Any]] = []
    for doc in documents:
        ref = {"doctype": doc["doctype"], "name": doc["name"]}
        guard = {"require_active": True, "expected_modified": doc["modified"]} if review_note else {}
        actions.extend(({"op": "cancel", **ref, **guard}, {"op": "comment", **ref, "note": review_note or _RECALLED_NOTE}))
    if not actions:
        return []
    try:
        result = await erp.apply(actions, preview=is_preview_only())
    except _operations("LedgerCancellationPermissionDenied") as exc:
        kinds = "、".join(dict.fromkeys(doc["doctype"] for doc in documents))
        raise ReviewRetractionUnsupportedError(
            f"新站上值班台账号没有作废这类正式单（{kinds}）的权限，这件转撤回复核人工处理，账未改动。",
            needs_manual_review=True,
        ) from exc
    except _operations("LedgerError") as exc:  # 账本拒收（大白话原因，如还有下游有效单）交撤回复核，不吞掉
        raise ReviewRetractionUnsupportedError(str(exc).split("：", 1)[-1]) from exc
    return list((result or {}).get("cancelled") or ())


def _documents_to_cancel(
    documents: list[dict[str, Any]], *, types: list[str], claimed_types: set[str],
) -> list[dict[str, Any]]:
    """撤这几类：属于这几类的单都撤；认不出类的，只在这条消息没有别的待审管着、也不留别类的单时一起撤，
    否则分不清它跟谁走，停下转人工。"""

    unknown = [doc["name"] for doc in documents if doc["record_type"] is None]
    others = {doc["record_type"] for doc in documents if doc["record_type"] not in {*types, None}}
    if unknown and (claimed_types or others):
        raise ReviewRetractionUnsupportedError(
            f"这条消息还有别的待审管着另一类单，{'、'.join(unknown)} 认不出是哪一类写的，这件转撤回复核人工处理，账未改动。",
            needs_manual_review=True,
        )
    wanted = {*types, None}
    return [doc for doc in documents if doc["record_type"] in wanted]


_RETRACTED_REVIEW_STATES = ("retracted", "rejected")


def _declared_record_types(review: WechatReview) -> list[str]:
    """Record types this review itself declared or applied."""

    declared: list[str] = []

    def walk(node: Any, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"record_type", "final_type"} and isinstance(value, str):
                    cleaned = value.strip()
                    if cleaned and cleaned not in declared:
                        declared.append(cleaned)
                elif key == "record_types" and isinstance(value, list):
                    for item in value:
                        cleaned = str(item or "").strip()
                        if cleaned and cleaned not in declared:
                            declared.append(cleaned)
                else:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node[:200]:
                walk(item, depth + 1)

    for raw in (review.final_data_json, review.suggested_data_json):
        walk(_load_json(raw), 0)
    return declared


async def _types_claimed_by_other_active_reviews(
    db: AsyncSession,
    *,
    review: WechatReview,
    message_ids: list[int],
    supported: frozenset[str],
) -> set[str]:
    """Types still owned by another unresolved review of this message.

    A message can carry sibling reviews, one per business type, when it is
    reparsed.  Retracting one of them must not cancel the documents another
    live review is responsible for.
    """

    rows = [
        (other.final_type, other.suggested_type)
        for other in await list_wechat_reviews(
            source_ids=message_ids, exclude_ids=(int(review.id),), exclude_statuses=_RETRACTED_REVIEW_STATES,
        )
    ]
    claimed: set[str] = set()
    for final_type, suggested_type in rows:
        for value in (final_type, suggested_type):
            cleaned = str(value or "").strip()
            if cleaned in supported:
                claimed.add(cleaned)
                break
    return claimed


def _retraction_types(review, final_type, documents, claimed_types, supported) -> list[str]:
    resolved: list[str] = []
    seen_types: set[str] = set()

    def add(candidate: str | None) -> None:
        cleaned = str(candidate or "").strip()
        if cleaned not in supported or cleaned in seen_types:
            return
        seen_types.add(cleaned)
        resolved.append(cleaned)

    add(final_type)
    for declared_type in _declared_record_types(review):
        add(declared_type)
    for doc_type in sorted({doc["record_type"] for doc in documents if doc["record_type"]}):
        if doc_type not in claimed_types:
            add(doc_type)
    return resolved


_RETRACTION_RECEIPT = re.compile(r'data-bizhub-retraction="([^"]+)"')


async def _review_receipt(erp, documents, *, review_id, scope, message_ids):
    """Only a cancelled source document and this writer's exact review receipt can resume a batch."""
    cancelled = {(doc["doctype"], doc["name"]) for doc in documents if doc["docstatus"] == 2}
    if not cancelled:
        return None
    prefix = f"{_RECALLED_NOTE}（审核 {review_id}）"
    old_note = f"{_RECALLED_NOTE}（review:{review_id}）"
    comments = await erp.list("Comment", fields=["content", "creation", "reference_doctype", "reference_name", "owner"],
                              filters=[["comment_type", "=", "Comment"],
                                       ["reference_doctype", "in", sorted({dt for dt, _ in cancelled})],
                                       ["reference_name", "in", sorted({name for _, name in cancelled})]],
                              or_filters=[["content", "like", prefix + "%"], ["content", "=", old_note]], live=True)
    if not comments:
        return None
    writer = await erp.read_method_get("frappe.auth.get_logged_user")
    receipt = None
    marked = set()
    old_marks = {}
    for comment in comments:
        ref = (comment["reference_doctype"], comment["reference_name"])
        if ref not in cancelled or comment["owner"] != writer:
            continue
        if comment["content"] == old_note:
            old_marks[ref] = comment["creation"]
            continue
        match = _RETRACTION_RECEIPT.search(comment["content"])
        if match is None:
            continue
        saved = decode_comment_payload(match[1])
        if saved["scope"] != scope or saved["review"] != review_id:
            continue
        if saved["sources"] != sorted(message_ids) or (receipt is not None and saved != receipt):
            raise ReviewRetractionUnsupportedError("审核撤回留痕与本次范围不一致，请核对原单。")
        receipt = saved
        marked.add(ref)
    if receipt is not None and marked != {tuple(ref) for ref in receipt["documents"]}:
        raise ReviewRetractionUnsupportedError("审核撤回的单据或作废留痕不全，请核对原单。")
    if receipt is None and old_marks:
        return {"old_marks": old_marks}
    return receipt


async def _review_effects(db, *, review, message_ids, final_type, actor, all_types):
    review_id = int(review.id)
    scope = "all" if all_types else final_type
    supported = supported_retraction_types()

    async def work(erp):
        documents = await _message_documents(erp, message_ids, include_cancelled=True)
        receipt = await _review_receipt(erp, documents, review_id=review_id, scope=scope, message_ids=message_ids)
        if receipt is not None and "old_marks" not in receipt:
            return receipt
        active = [doc for doc in documents if doc["docstatus"] == 1]
        claimed = await _types_claimed_by_other_active_reviews(
            db, review=review, message_ids=message_ids, supported=supported)
        if receipt is not None:
            from .source_cluster_store import utc_value

            marks = receipt["old_marks"]
            original = [doc for doc in documents if (doc["doctype"], doc["name"]) in marks]
            types = _retraction_types(review, final_type, original, claimed, supported) if all_types else [final_type]
            selected = _documents_to_cancel(original, types=types, claimed_types=claimed - set(types))
            if not selected or not types:
                raise ReviewRetractionUnsupportedError("旧撤回留痕与本次审核类型不一致，请核对原单。")
            dates = [utc_value(marks[doc["doctype"], doc["name"]]) for doc in selected]
            if None in dates:
                raise ReviewRetractionUnsupportedError("旧撤回留痕缺少时间，请核对原单。")
            cutoff = min(dates)
            decisions = await _live_decision_ids(db, message_ids, types, through=cutoff)
            return {"types": types, "documents": [[doc["doctype"], doc["name"]] for doc in selected],
                    "decisions": decisions}
        types = _retraction_types(review, final_type, active, claimed, supported) if all_types else [final_type]
        if not types and review.review_status != "retracted":
            raise ReviewRetractionUnsupportedError("unsupported_retraction_type:" + (final_type or "unknown"))
        selected = (_documents_to_cancel(active, types=types, claimed_types=claimed - set(types))
                    if set(types) - REVIEW_ONLY_TYPES else [])
        if not selected and set(types) - REVIEW_ONLY_TYPES and review.review_status != "retracted" and any(
            doc["docstatus"] == 2 and doc["record_type"] in {*types, None} for doc in documents
        ):
            raise ReviewRetractionUnsupportedError("来源单据已作废，找不到本次审核的撤回留痕，请核对原单。")
        decisions = await _live_decision_ids(db, message_ids, types)
        receipt = {"review": review_id, "scope": scope, "sources": sorted(message_ids), "types": types,
                   "documents": [[doc["doctype"], doc["name"]] for doc in selected], "decisions": decisions}
        if selected:
            marker = escape(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")), quote=True)
            note = f'{_RECALLED_NOTE}（审核 {review_id}）{escape(actor or "")}<span data-bizhub-retraction="{marker}"></span>'
            cancelled = await _cancel_message_documents(erp, selected, review_note=note)
            if not is_preview_only() and sorted(cancelled) != sorted(doc["name"] for doc in selected):
                raise ReviewRetractionUnsupportedError("账本作废回执与审核范围不一致，请重试核对。")
        return receipt

    receipt = await _with_erp(work)
    if not is_preview_only():
        await _invalidate_decision_ids(db, receipt["decisions"], reason=f"review_retracted:{review_id}")
    return receipt["types"], [name for _, name in receipt["documents"]], receipt["decisions"]


# 仍可被执行/重放的决策状态（已执行的 consumed 也在内：恢复与重放按它重写）；待复核的
# 决策随其复核单走复核台收口，不在这里改。
_LIVE_DECISION_STATES = ("current", "consumed")


def _decision_source_refs(raw: str | None) -> set[str]:
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        return set()
    command = payload.get("owner_command") if isinstance(payload, dict) else None
    refs = command.get("source_refs") if isinstance(command, dict) else None
    return {str(ref) for ref in refs or ()}


async def live_message_type_decisions(db: AsyncSession, message_id: int, record_type: str) -> list[DecisionRecord]:
    """该消息仍有效的某类写入决策（来源是这条消息，或命令来源引用里有这条消息）。

    审核撤回与消息改判共用：作废该来源单据后，按同一份口径把已执行决策失效。"""

    ref = f"wechat:{int(message_id)}"
    # 老写法一句“来源是这条 或 决定内容里引用了这条”：ERPNext 这边分两次查再并起来，按建单时刻排。
    found = {
        row.decision_id: row
        for rows in (
            await list_decisions(record_type=record_type, states=_LIVE_DECISION_STATES,
                                 source_kind="wechat", source_id=str(int(message_id))),
            await list_decisions(record_type=record_type, states=_LIVE_DECISION_STATES,
                                 json_contains=f'"{ref}"'),
        )
        for row in rows
    }
    rows = sorted(found.values(), key=lambda row: (row.created_at is not None, row.created_at, row.decision_id))
    return [
        row
        for row in rows
        if (row.source_kind == "wechat" and str(row.source_id) == str(int(message_id)))
        or ref in _decision_source_refs(row.decision_json)
    ]


async def _live_decision_ids(db, message_ids, types, *, through=None) -> list[str]:
    ids: dict[str, None] = {}
    for record_type in types:
        for message_id in message_ids:
            for decision in await live_message_type_decisions(db, int(message_id), record_type):
                if through is None or (decision.created_at is not None and decision.created_at <= through):
                    ids[decision.decision_id] = None
    return list(ids)


async def _invalidate_decision_ids(db, ids, *, reason):
    from .business_agent_decision_v2_service import invalidate_decision_v2

    for decision_id in ids:
        await invalidate_decision_v2(db, decision_id=decision_id, reason=reason, owner_effect_retracted=True)


async def retract_erpnext_source_message(db: AsyncSession, *, message_id: int) -> list[str]:
    """群里撤回一条消息：按消息号把它在 ERPNext 建的、登记了直接撤回的那几类（收付款）有效单据作废。

    按这条消息还有效的决定认类型：有这类决定才作废这类的单；没有决定的消息不碰账本，作废后决定失效，
    再撤零写入。库存这类已入账的照旧开撤回复核由人处理，这里不自动作废。"""
    targets = [
        record_type for record_type, spec in sorted(document_catalog().specs.items())
        if spec.erpnext_message_retraction is not None
        and await live_message_type_decisions(db, message_id, record_type)
    ]
    if not targets:
        return []

    async def work(erp: Any) -> dict[str, list[str]]:
        documents = await _message_documents(erp, [message_id])
        return {record_type: await _cancel_message_documents(
            erp, [doc for doc in documents if doc["record_type"] == record_type]) for record_type in targets}

    cancelled: list[str] = []
    for record_type, names in (await _with_erp(work)).items():
        if names:
            # 只在真作废了这条消息记的单据时让决定失效；只把它当上下文引用的别条收款不动。
            cancelled.extend(names)
            await _invalidate_decision_ids(db, await _live_decision_ids(db, [message_id], [record_type]),
                                           reason=f"source_message_recalled:{message_id}")
    return cancelled


async def retract_review_business_effects(
    *,
    review: WechatReview,
    message: SourceMessage,
    db: AsyncSession,
    final_type: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Retract the business effects this review/message source wrote for one type.

    Cancel the source documents before invalidating the decisions that wrote them.
    """

    resolved_type = str(final_type or resolve_retraction_final_type(review, message) or "").strip()
    if resolved_type not in supported_retraction_types():
        raise ReviewRetractionUnsupportedError(f"unsupported_retraction_type:{resolved_type or 'unknown'}")

    message_ids = related_message_ids_for_retraction(review, message)
    _, cancelled, decisions = await _review_effects(
        db, review=review, message_ids=message_ids, final_type=resolved_type, actor=actor, all_types=False,
    )
    return {"type": resolved_type, "message_ids": message_ids, "deleted": {}, "deleted_total": 0,
            "erpnext_cancelled": cancelled, "invalidated_decisions": decisions}


async def retract_review_business_effects_for_all_types(
    *,
    review: WechatReview,
    message: SourceMessage,
    db: AsyncSession,
    final_type: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Retract every business type this review/message produced, in one pass.

    Retracting only the declared type left the other derived rows behind, so the
    same review had to be retracted again with another type.  Retracting the whole
    derived set at once keeps the message scope and the transaction boundary of
    the single-type Owner unchanged; a repeated retraction simply touches zero
    rows.  Documents are cancelled together, newest first, so a document of this
    source that references another one of the same source is cancelled before
    its target.
    """

    already_retracted = str(review.review_status or "").strip() == "retracted"
    message_ids = related_message_ids_for_retraction(review, message)
    types, cancelled, invalidated = await _review_effects(
        db, review=review, message_ids=message_ids,
        final_type=final_type or resolve_retraction_final_type(review, message), actor=actor, all_types=True,
    )
    return {
        "types": types,
        "message_ids": message_ids,
        "deleted": {},
        "deleted_total": 0,
        "invalidated_decisions": invalidated,
        "results": [{"type": resolved_type, "message_ids": message_ids, "deleted": {}, "deleted_total": 0}
                    for resolved_type in types],
        "already_retracted": already_retracted,
        "erpnext_cancelled": cancelled,
    }
