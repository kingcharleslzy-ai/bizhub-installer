"""One bounded read-only context for a single WeChat Review case.

The on-duty console used to reconstruct this by hand with a dozen ad-hoc
old-database SQL calls (message, review payload, cluster, sibling
reviews, Decision history, formal record links).  This module is
the registered ``wechat_review_case_context`` fact's read owner: one call,
existing projections only, no new business rule and no writer.

Boundaries:

* It never returns media bytes.  Image attachments are returned as stable
  references (``/api/wechat/messages/<id>/image``) the caller may open through
  the existing authenticated route.
* It reads the Decision, source-cluster and Review projections this module
  already owns; the owner's words for the case come from the duty board.
* Formal record links are projected by the enabled source Owners through their
  existing workbench contributions; disabled domain models are never scanned.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import SourceMessage, load_source_message, source_message_store
from backend.timeutils import utc_now

from .business_agent_registry import REVIEW_VERSION, get_runtime_record_spec
from .business_agent_history_projection_service import (
    decisions_for_source_object,
    project_current_wechat_review_record,
    project_historical_wechat_review_record,
)
from .source_cluster_store import get_cluster, list_members
from .review_todo_store import WechatReview, get_wechat_review, list_reviews

SCHEMA_VERSION = "bizhub.wechat_review_case_context.v1"
TOOL_NAME = "wechat_review_case_context"

MAX_FORMAL_ROWS_PER_TABLE = 5
MAX_SIBLING_REVIEWS = 20
MAX_CLUSTER_MEMBERS = 40
MAX_CONTENT_CHARS = 4_000

OFFICIAL_SOURCES = (
    "wechat_parse_reviews",
    "wechat_messages",
    "business_agent_decisions",
    "business_agent_source_clusters",
)

def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return None


async def _formal_record_links(
    db: AsyncSession, *, review_id: int, wechat_message_id: int | None, message_links
) -> list[dict[str, Any]]:
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    reader = registry.resolve_capability("platform.operations.read", "full_history_reader")
    read_documents = registry.resolve_capability("platform.operations.read", "read_source_message_documents")
    async with reader() as erp:
        if erp is None:
            raise RuntimeError("正式账无法读取，不能核对这件待审单的已有记录")
        targets = await erp.lookup_legacy_reference(table="wechat_parse_reviews", legacy_id=review_id)
        if wechat_message_id:
            targets += await erp.lookup_legacy_reference(source_kind="wechat", source_id=wechat_message_id)
            targets += await read_documents(erp, [wechat_message_id])
        targets = [{"doctype": doctype, "name": name} for doctype, name in message_links] + targets
        payments = {row["name"] for row in targets if row["doctype"] == "Payment Entry"}
        if payments:
            headers = {r["name"]: r for r in await erp.list("Payment Entry", fields=["name", "docstatus", "status"],
                filters=[["name", "in", sorted(payments)]], live=True)}
            if payments != headers.keys():
                raise RuntimeError("关联的收付款单状态未核清")
            allocations = await erp.list("Payment Entry Reference", parent="Payment Entry",
                fields=["parent", "reference_doctype", "reference_name", "allocated_amount"],
                filters=[["parent", "in", sorted(payments)]])
            for payment in targets:
                if payment["doctype"] == "Payment Entry":
                    payment.update(headers[payment["name"]])
                    payment["allocations"] = ([row for row in allocations if row["parent"] == payment["name"]]
                                              if payment["docstatus"] == 1 else [])
    records = defaultdict(dict)
    for row in targets:
        if row["doctype"] not in {"Communication", "File", "ToDo"}:
            key = (row["name"], (row.get("line") or {}).get("name", ""))
            records[row["doctype"]].setdefault(key, {}).update(row)
    links = [{"table": table, "model": table, "matched_by": ["document_source"],
             "row_count": min(len(rows), MAX_FORMAL_ROWS_PER_TABLE),
             "truncated": len(rows) > MAX_FORMAL_ROWS_PER_TABLE,
             "rows": list(rows.values())[:MAX_FORMAL_ROWS_PER_TABLE]}
            for table, rows in sorted(records.items())]
    for source in _formal_record_sources():
        if source.review_links is not None:
            links.extend(await source.review_links(db, review_id=review_id,
                wechat_message_id=wechat_message_id, limit=MAX_FORMAL_ROWS_PER_TABLE))
    return sorted(links, key=lambda link: link["table"])


def _message_projection(message: SourceMessage | None) -> dict[str, Any]:
    if message is None:
        return {}
    image_paths = _json_list(message.image_paths_json)
    content = str(message.content or "")
    return {
        "wechat_message_id": message.id,
        "source_message_id": message.source_message_id,
        "group_name": message.group_name,
        "sender": message.sender,
        "msg_type": message.msg_type,
        "content": content[:MAX_CONTENT_CHARS],
        "content_truncated": len(content) > MAX_CONTENT_CHARS,
        "wechat_timestamp": _iso(message.wechat_timestamp),
        "collected_at": _iso(message.collected_at),
        "parse_status": message.parse_status,
        "parsed_type": message.parsed_type,
        # References only. Media bytes are never inlined here; the caller opens
        # the existing authenticated image route when it actually needs to look.
        "attachments": {
            "image_count": len(image_paths),
            "image_ref": (
                f"/api/wechat/messages/{message.id}/image" if image_paths else None
            ),
            "workbench_url": f"/messages/review?message_id={message.id}",
            "media_inlined": False,
        },
    }


def _review_payload_projection(review: WechatReview) -> dict[str, Any]:
    suggested = _json_object(review.suggested_data_json)
    final = _json_object(review.final_data_json)
    payload = final or suggested
    projection: dict[str, Any]
    if payload.get("schema_version") == REVIEW_VERSION:
        projection = project_current_wechat_review_record(
            payload=payload,
            review_status=str(review.review_status or ""),
            review_id=int(review.id),
            wechat_message_id=int(review.wechat_message_id or 0),
        )
        projection_kind = "current_review_v2"
    else:
        projection = project_historical_wechat_review_record(
            record_type=str(review.final_type or review.suggested_type or ""),
            payload=payload,
            review_status=str(review.review_status or ""),
            review_id=int(review.id),
            wechat_message_id=int(review.wechat_message_id or 0),
        )
        projection_kind = "legacy_review_projection"
    return {
        "projection_kind": projection_kind,
        "suggested_type": review.suggested_type,
        "final_type": review.final_type,
        "suggested_payload": suggested,
        "final_payload": final,
        "record_type": projection.get("record_type"),
        "record_payload": projection.get("record_payload") or {},
        "source_refs": projection.get("source_refs") or [],
        "minimum_edit_fields": projection.get("minimum_edit_fields") or [],
        "risks": projection.get("risks") or [],
        "review_reasons": projection.get("review_reasons") or [],
        "decision_id": (projection.get("_canonical_record") or {}).get("decision_id"),
    }


async def _prior_context_projection(
    db: AsyncSession, audit: dict[str, Any], *, related_refs: set[str]
) -> dict[str, Any]:
    if not isinstance(audit, dict):
        return {}
    refs = audit.get("source_refs") or []
    hashes = audit.get("source_hashes") or {}
    if not isinstance(refs, list) or not isinstance(hashes, dict):
        return {}
    sources = {row.get("source_ref"): row for row in audit.get("sources") or [] if isinstance(row, dict)}
    rows = []
    for ref in refs[:MAX_CLUSTER_MEMBERS]:
        if ref not in related_refs:
            continue
        if not isinstance(ref, str) or not ref.startswith("wechat:") or not ref[7:].isdigit() or not hashes.get(ref):
            continue
        source = sources.get(ref) or {}
        parts = {}
        if source.get("source_sha256") == hashes[ref]:
            parts = {"part_refs": source.get("part_refs") or [], "images": source.get("images") or []}
        rows.append({"source_ref": ref, "source_sha256": hashes[ref], **parts,
                     "message": _message_projection(await load_source_message(db, int(ref[7:])))})
    return {"authority": "interpretation_and_relation_only", "contract": audit.get("contract"),
            "context_hash": audit.get("context_hash"), "sources": rows}


async def _cluster_projection(
    db: AsyncSession, *, wechat_message_id: int | None
) -> dict[str, Any]:
    if not wechat_message_id:
        return {}
    # 原来取最后记下的那个成员：成员只在建批次时写，就是批次号最大的那一批里的。
    found = await list_members(source_kind="wechat", source_ids=[str(wechat_message_id)])
    member = max(found, key=lambda item: (item.cluster_id, item.ordinal)) if found else None
    if member is None:
        return {}
    cluster = await get_cluster(member.cluster_id)
    if cluster is None:
        return {}
    result = _json_object(cluster.result_json)
    related_refs = set()
    for group in result.get("historical_context_groups") or []:
        steps = group.get("steps") or [] if isinstance(group, dict) else []
        refs = {step.get("source_ref") for step in steps if isinstance(step, dict)}
        if member.source_ref in refs:
            related_refs.update(ref for ref in refs if isinstance(ref, str))
    members = sorted(cluster.members, key=lambda item: item.ordinal)[:MAX_CLUSTER_MEMBERS]
    return {
        "cluster_id": cluster.cluster_id,
        "agent_name": cluster.agent_name,
        "business_date": cluster.business_date,
        "status": cluster.status,
        "attempt_count": cluster.attempt_count,
        "model_call_count": cluster.model_call_count,
        "failure_category": cluster.failure_category,
        "last_error": cluster.last_error,
        "expected_source_count": cluster.expected_source_count,
        "processed_source_count": cluster.processed_source_count,
        "completed_at": _iso(cluster.completed_at),
        "updated_at": _iso(cluster.updated_at),
        "this_source": {
            "source_ref": member.source_ref,
            "ordinal": member.ordinal,
            "coverage_status": member.coverage_status,
            "processed_at": _iso(member.processed_at),
        },
        "prior_context": await _prior_context_projection(
            db, result.get("prior_context") or {}, related_refs=related_refs
        ),
        "members": [
            {
                "ordinal": item.ordinal,
                "source_ref": item.source_ref,
                "source_kind": item.source_kind,
                "source_id": item.source_id,
                "coverage_status": item.coverage_status,
            }
            for item in members
        ],
    }


async def _sibling_reviews(
    db: AsyncSession, *, review_id: int, wechat_message_id: int | None
) -> list[dict[str, Any]]:
    if not wechat_message_id:
        return []
    rows = await list_reviews(
        "wechat", source_ids=[wechat_message_id], exclude_ids=[review_id],
        newest_first=True, limit=MAX_SIBLING_REVIEWS,
    )
    return [
        {
            "review_id": row.id,
            "review_status": row.review_status,
            "suggested_type": row.suggested_type,
            "final_type": row.final_type,
            "reviewer": row.reviewer,
            "reviewed_at": _iso(row.reviewed_at),
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]


async def build_wechat_review_case_context(
    db: AsyncSession, *, review_id: int
) -> dict[str, Any]:
    """Return one Review's complete read-only working context."""

    resolved_id = int(review_id)
    if resolved_id <= 0:
        raise ValueError("review_id_must_be_positive")
    review = await get_wechat_review(resolved_id)
    generated_at = utc_now().isoformat()
    params = {"review_id": resolved_id}
    if review is None:
        return {
            "status": "empty",
            "tool": TOOL_NAME,
            "params": params,
            "summary": {"review_found": False},
            "rows": [],
            "sources": list(OFFICIAL_SOURCES),
            "message": f"审核 {resolved_id} 不存在。",
            "payload": {"schema_version": SCHEMA_VERSION, "review_id": resolved_id},
            "generated_at": generated_at,
            "data_as_of": generated_at,
        }

    wechat_message_id = int(review.wechat_message_id or 0) or None
    message = (
        await source_message_store().get_message(wechat_message_id, with_links=True) if wechat_message_id else None
    )
    review_payload = _review_payload_projection(review)
    decisions = (
        await decisions_for_source_object(
            db=db, source_kind="wechat", source_id=wechat_message_id
        )
        if wechat_message_id
        else []
    )
    cluster = await _cluster_projection(db, wechat_message_id=wechat_message_id)
    siblings = await _sibling_reviews(
        db, review_id=resolved_id, wechat_message_id=wechat_message_id
    )
    formal_links = await _formal_record_links(
        db, review_id=resolved_id, wechat_message_id=wechat_message_id, message_links=message.links if message else ()
    )
    from .compiler_policy import compiler_policy

    history = []
    spec = get_runtime_record_spec(review_payload["record_type"])
    if (review_payload["record_type"] == "procurement_batch"
            and spec is not None and message is not None):
        reader = compiler_policy().services.read_source_interpretation_history
        record_payload = review_payload["record_payload"]
        refs = review_payload.get("source_refs") or record_payload.get("source_refs") or [f"wechat:{message.id}"]
        catalog = {ref: {} for ref in refs}
        history = await reader(db, agent_name=spec.agents[0],
            records=[{"candidate_ref": f"review:{review.id}", "record_type": review_payload["record_type"],
                      "source_refs": refs, "payload": record_payload}],
            source_catalog=catalog, source_scope=message.group_name or "")

    owner_context = None
    if spec is not None and spec.owner_case_context_reader is not None:
        owner_context = await spec.owner_case_context_reader(
            db, payload=review_payload["record_payload"]
        )

    payload = {
        "schema_version": SCHEMA_VERSION,
        "review_id": resolved_id,
        "review": {
            "review_id": review.id,
            "wechat_message_id": wechat_message_id,
            "review_status": review.review_status,
            "reviewer": review.reviewer,
            "created_at": _iso(review.created_at),
            "reviewed_at": _iso(review.reviewed_at),
            "workbench_url": f"/messages/review?review_id={review.id}",
        },
        "review_payload": review_payload,
        "record_facts_schema": spec.facts_schema if spec is not None else None,
        "message": _message_projection(message),
        "cluster": cluster,
        "sibling_reviews": siblings,
        "decisions": decisions,
        "formal_record_links": formal_links,
        "formal_record_link_coverage": _formal_record_link_coverage(),
        "historical_interpretation_context": history,
        "owner_case_context": owner_context,
    }
    # The latest formal timestamp this context actually observed. It is the
    # data cutoff, not the moment the projection ran.
    observed = [
        value
        for value in (
            _iso(review.reviewed_at),
            _iso(review.created_at),
            (payload["message"] or {}).get("wechat_timestamp"),
            (cluster or {}).get("updated_at"),
        )
        if value
    ]
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "params": params,
        "summary": {
            "review_found": True,
            "review_status": review.review_status,
            "record_type": review_payload.get("record_type"),
            "risk_count": len(review_payload.get("risks") or []),
            "minimum_edit_field_count": len(
                review_payload.get("minimum_edit_fields") or []
            ),
            "sibling_review_count": len(siblings),
            "decision_count": len(decisions),
            "formal_linked_table_count": len(formal_links),
            "cluster_status": (cluster or {}).get("status"),
        },
        "rows": [],
        "sources": list(OFFICIAL_SOURCES),
        "message": f"已汇总审核 {resolved_id} 的完整上下文。",
        "payload": payload,
        "generated_at": generated_at,
        "data_as_of": max(observed) if observed else generated_at,
    }


def _formal_record_sources():
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    capability = "platform.source_ingress.composition"
    if not any(capability in (module.get("capabilities") or {}).get("provides", [])
               for module in registry.payload.get("modules", [])):
        return ()
    return registry.resolve_capability(capability, "workbench_policy")().record_sources


def _formal_record_link_coverage() -> dict[str, Any]:
    owners = sorted({source.module_id for source in _formal_record_sources()
                     if source.review_links is not None})
    return {"owners": owners, "available": bool(owners),
            "message": "" if owners else "本企业没有已登记的业务来源链接"}
