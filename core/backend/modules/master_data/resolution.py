"""AI 提议 → 人确认：Agent 选中的主数据先过闸，过不了就记成待确认，等人点头才生效。

- ``preview_resolution``：按服务端候选核对 Agent 的选择，留一条解析记录；没过闸且选了
  现有对象时记一条“待确认名称”，完全没有候选时记一条“新对象候选”；以前被驳回过的同一
  映射不再提；
- ``remember_resolutions``：业务写成功后，把错字容忍解析到的写法记成别名（各自保存点，
  撞了只跳过这一条）；
- ``confirm_alias_candidate`` / ``reject_alias_candidate``：人确认或驳回待确认名称。

全部交原生写口（ERPNext 待办和叫法），不写老库。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from . import lookup, writes
from .erpnext_commands import required_writer
from .matching import normalize_identity, resolution_gate_reasons, resolve_server_selection
from .policy import DEFAULT_POLICY, MasterDataPolicy
from .public import MasterDataError
from .source import master_source

STRONG_ANCHOR_TYPES = frozenset(
    {"formal_contact", "po_customer_relation", "confirmed_email_domain", "source_mapping", "existing_business_relation"}
)
ALIAS_CANDIDATE_STATUSES = frozenset({"candidate", "confirmed", "rejected", "deprecated"})


def _load(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def verified_strong_anchor_types(
    connection: sqlite3.Connection, *, domain: str, selected: Mapping[str, Any] | None, strong_anchors: Iterable[Any],
) -> set[str]:
    """只认能用正式关系证明的锚点（联系人、联系人邮箱域名），不信 Agent 自报的标签。"""

    if domain != "party" or selected is None:
        return set()
    party_id = int(selected["entityId"])
    verified: set[str] = set()
    for anchor in strong_anchors:
        if not isinstance(anchor, Mapping):
            continue
        anchor_type = str(anchor.get("type") or "").strip()
        evidence_ref = str(anchor.get("evidenceRef") or "").strip()
        if anchor_type not in STRONG_ANCHOR_TYPES or not evidence_ref:
            continue
        prefix, separator, raw = evidence_ref.partition(":")
        if anchor_type == "formal_contact" and prefix == "contact" and separator and raw.isdigit():
            row = master_source(connection).contact_party_status(int(raw))
            if row is not None and row[1] == "active" and int(row[0]) == party_id:
                verified.add(anchor_type)
        elif anchor_type == "confirmed_email_domain" and prefix == "email-domain" and separator:
            wanted = normalize_identity(raw)
            domains = [row[0] for row in master_source(connection).active_contact_email_domains(party_id)]
            if wanted and any(normalize_identity(item) == wanted for item in domains if item):
                verified.add(anchor_type)
    return verified


def _upsert_candidate(
    connection: sqlite3.Connection, *, domain: str, raw_text: str, normalized_text: str, selected: Mapping[str, Any] | None,
    business_role: str, source_kind: str, source_id: int | None, source_key: str, source_scope: str, agent_name: str,
    confidence: Any, strong_anchors: list[Any], verified_anchor_types: set[str], evidence_refs: list[str],
) -> int:
    # 待确认名称＝原生待办（按指纹认；已有就不再动）。
    entity = selected["entityId"] if selected else None
    return required_writer().propose_candidate({
        "domain": domain, "raw_text": raw_text, "normalized_text": normalized_text, "source_key": source_key,
        "suggested_entity_id": entity if isinstance(entity, int) else None,
        "suggested_entity_key": entity if isinstance(entity, str) else None,
        "suggested_canonical_name": selected["canonicalLabel"] if selected else ""})


def preview_resolution(
    connection: sqlite3.Connection,
    *,
    domain: str,
    raw_text: str,
    selected_canonical_ref: str | None,
    confidence: float | None,
    resolution_method: str,
    strong_anchors: list[Any],
    evidence_refs: list[str],
    ambiguity_reasons: list[str],
    source_kind: str,
    source_id: int | None,
    source_key: str,
    source_scope: str,
    business_role: str,
    agent_name: str,
    identity_values: list[str] | None = None,
    decision_id: int | None = None,
    server_verified_anchor_types: set[str] | None = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    found = lookup.search(connection, domain=domain, raw_text=raw_text, role=business_role, source_scope=source_scope,
                          identity_values=identity_values, policy=policy)
    candidates = found["candidates"]
    selected, server_exact, exact_selected = resolve_server_selection(
        candidates=candidates, selected_canonical_ref=selected_canonical_ref,
        exact_match_methods=lookup.SERVER_EXACT_MATCH_METHODS,
    )
    # 服务端用正式关系算出的锚点与 Agent 自报的锚点分开：Agent 不能给自己的模糊映射授权。
    verified = set(server_verified_anchor_types or set())
    if server_exact:
        verified.add("exact_party_identifier" if selected["matchMethod"] == "confirmed_identifier" else f"exact_{domain}_catalog")
    if not exact_selected:
        verified |= verified_strong_anchor_types(connection, domain=domain, selected=selected, strong_anchors=strong_anchors)
    gate, server_exact, selected, exact_selected = resolution_gate_reasons(
        selected=selected, server_selected_exact=server_exact, selected_canonical_ref=selected_canonical_ref,
        candidates=candidates, ambiguity_reasons=ambiguity_reasons, exact_match_methods=lookup.SERVER_EXACT_MATCH_METHODS,
        confidence=confidence, verified_anchor_types=verified,
    )
    status = "resolved" if not gate else ("new_entity_candidate" if not candidates else "review")
    normalized_raw = normalize_identity(raw_text)
    candidate_id: int | None = None
    rejected = None
    if selected and not exact_selected:
        rejected = master_source(connection).rejected_alias_candidate_id(domain, normalized_raw, selected["entityId"])
        if rejected is not None:
            gate.append("alias_mapping_previously_rejected")
            status = "review"
    common = dict(domain=domain, raw_text=raw_text, normalized_text=normalized_raw, business_role=business_role,
                  source_kind=source_kind, source_id=source_id, source_key=source_key, source_scope=source_scope,
                  agent_name=agent_name, confidence=confidence, strong_anchors=strong_anchors,
                  verified_anchor_types=verified, evidence_refs=evidence_refs)
    if selected and not exact_selected and rejected is None:
        candidate_id = _upsert_candidate(connection, selected=selected, **common)
    elif not candidates:
        candidate_id = _upsert_candidate(connection, selected=None, **common)
    if server_exact:
        method = ("server_exact_party_identifier" if selected and selected["matchMethod"] == "confirmed_identifier"
                  else f"server_exact_{domain}_catalog")
    else:
        method = resolution_method or (selected["matchMethod"] if selected else "new_entity_candidate")
    return {
        "contractVersion": lookup.CONTRACT_VERSION,
        "resolutionEventId": None,  # 解析记录不存（总管 11-27 定）
        "domain": domain,
        "rawText": raw_text,
        "candidates": candidates,
        "selectedCanonicalRef": selected["canonicalRef"] if selected else None,
        "selectedCanonicalLabel": selected["canonicalLabel"] if selected else None,
        "attributes": selected["attributes"] if selected else {},
        "confidence": confidence,
        "resolutionMethod": method,
        "evidenceRefs": evidence_refs,
        "ambiguityReasons": ambiguity_reasons,
        "aliasCandidateRef": candidate_id,
        "gate": {"allowed": not gate, "reasons": gate, "verifiedStrongAnchorTypes": sorted(verified)},
        "resolutionStatus": status,
    }


def remember_resolutions(
    connection: sqlite3.Connection,
    entries: Iterable[Mapping[str, Any]] | None,
    *,
    source_ref: str,
    reviewer: str = "master_data_resolver",
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> list[dict[str, Any]]:
    """业务写成功后，把错字容忍解析到的往来方写法记成别名；撞了只跳过这一条。"""

    outcomes: list[dict[str, Any]] = []
    for entry in entries or []:
        if str(entry.get("domain") or "") != "party":
            continue
        raw_text = str(entry.get("raw_text") or "").strip()
        evidence = {**dict(entry.get("evidence") or {}), "origin": policy.fuzzy_alias_origin, "sourceRef": source_ref}
        native = required_writer()
        mark = native.checkpoint()
        try:
            decision = writes.party_alias_identity(connection, party_id=int(entry["entity_id"]), raw_text=raw_text,
                                                   policy=policy)
            if decision["action"] == "create_identity":
                outcome = writes.record_alias(
                    connection, entity_type="party", entity_id=int(entry["entity_id"]), alias_name=raw_text,
                    origin=policy.fuzzy_alias_origin, evidence=evidence, confirmed_by=reviewer, policy=policy,
                )
                decision = {**decision, "alias_id": outcome["alias_id"]}
        except MasterDataError as exc:
            native.rollback(mark)
            outcomes.append({"raw_text": raw_text, "action": "skipped", "reason": str(exc)})
            continue
        outcomes.append({"raw_text": raw_text, **decision})
    return outcomes


def candidate_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"], "domain": row["domain"], "rawText": row["raw_text"], "normalizedText": row["normalized_text"],
        "suggestedEntityType": row["suggested_entity_type"], "suggestedEntityId": row["suggested_entity_id"],
        "suggestedCanonicalName": row["suggested_canonical_name"], "businessRole": row["business_role"],
        "sourceKind": row["source_kind"], "sourceId": row["source_id"], "sourceKey": row["source_key"],
        "sourceScope": row["source_scope"], "agentName": row["agent_name"],
        "confidence": float(row["confidence"]) if row["confidence"] is not None else None,
        "strongAnchors": _load(row["strong_anchors_json"], []), "evidence": _load(row["evidence_json"], {}),
        "status": row["status"], "reviewedBy": row["reviewed_by"], "reviewedAt": row["reviewed_at"],
        "reviewNote": row["review_note"], "createdAt": row["created_at"],
    }


def list_alias_candidates(
    connection: sqlite3.Connection, *, status: str = "candidate", domain: str | None = None, limit: int = 100,
) -> list[dict[str, Any]]:
    if status not in ALIAS_CANDIDATE_STATUSES:
        raise MasterDataError("master_data_candidate_status_invalid", status)
    return [candidate_payload(row) for row in master_source(connection).alias_candidates(status, domain, limit)]


def _pending(connection: sqlite3.Connection, candidate_id: int) -> dict[str, Any]:
    row = master_source(connection).alias_candidate(int(candidate_id))
    if row is None:
        raise MasterDataError("master_data_candidate_missing", str(candidate_id))
    if row["status"] != "candidate":
        raise MasterDataError("master_data_candidate_not_pending", str(candidate_id))
    return row


def promote_candidate(connection: sqlite3.Connection, row: Mapping[str, Any], *, reviewer: str,
                      policy: MasterDataPolicy = DEFAULT_POLICY) -> None:
    """把一条待确认名称的写法记成它所指对象的别名（往来方走写法身份判断）。"""

    domain, entity_id = str(row["domain"]), int(row["suggested_entity_id"])
    if domain == "party":
        decision = writes.party_alias_identity(connection, party_id=entity_id, raw_text=row["raw_text"], policy=policy)
        if decision["action"] != "create_identity":
            return
        evidence = _load(row["evidence_json"], {})
        if not isinstance(evidence, dict):
            evidence = {"evidence": evidence}
        if str(row["business_role"] or "").strip():
            evidence.setdefault("role_hint", str(row["business_role"]).strip())
        writes.record_alias(connection, entity_type="party", entity_id=entity_id, alias_name=row["raw_text"],
                            source_scope=row["source_scope"] or "", origin=f"alias_candidate:{row['id']}",
                            confidence=row["confidence"], evidence=evidence, confirmed_by=reviewer, policy=policy)
        return
    writes.record_alias(connection, entity_type=domain, entity_id=entity_id, alias_name=row["raw_text"],
                        source_scope=(row["source_scope"] or "") if domain == "product" else "",
                        origin=f"alias_candidate:{row['id']}", confidence=row["confidence"],
                        evidence=row["evidence_json"] or "{}", confirmed_by=reviewer, policy=policy)


def _mark(connection: sqlite3.Connection, candidate_id: int, status: str, *, reviewer: str, review_note: str,
          target: tuple[str, int] | None = None) -> None:
    # 确认、驳回都是关掉这条待办（原因记在待办上；确认的结果是已记上的叫法）。
    native = required_writer()
    row = master_source(connection).alias_candidate(int(candidate_id))
    # 确认到的那一家写进关闭原因（待办挂哪张单后台账号改不了，ERPNext 只许待办自己的负责人改）。
    verdict = (f"已确认，登记成叫法（{target[0]}:{int(target[1])}）" if status == "confirmed" and target
               else "已确认，登记成叫法" if status == "confirmed" else "驳回")
    native.close_candidate(row["_todo"], f"{verdict}：{review_note}（{reviewer}）" if review_note else f"{verdict}（{reviewer}）")


def confirm_alias_candidate(connection: sqlite3.Connection, *, candidate_id: int, reviewer: str, review_note: str = "",
                            policy: MasterDataPolicy = DEFAULT_POLICY,
                            entity: tuple[str, int] | None = None) -> dict[str, Any]:
    """确认一条待确认名称：写法记成所指对象的叫法。``entity``（种类、编号）给了就挂到它（人按证据认定的那一家），
    不给就挂建议主档。"""
    row = _pending(connection, candidate_id)
    if entity is not None:
        row = {**row, "domain": entity[0], "suggested_entity_type": entity[0], "suggested_entity_id": int(entity[1])}
    if row["suggested_entity_id"] is None:
        raise MasterDataError("master_data_candidate_needs_entity", "create the formal entity first")
    if row["domain"] in {"party", "product", "unit"}:
        writes.require_active(connection, row["domain"], int(row["suggested_entity_id"]))
    promote_candidate(connection, row, reviewer=reviewer, policy=policy)
    _mark(connection, candidate_id, "confirmed", reviewer=reviewer, review_note=review_note,
          target=(str(row["domain"]), int(row["suggested_entity_id"])))
    return candidate_payload({**row, "status": "confirmed", "reviewed_by": reviewer, "review_note": review_note})


WITHDRAWN_NOTE = "撤回（已是正式名称，不是驳回）"


def withdraw_alias_candidate(connection: sqlite3.Connection, *, candidate_id: int, entity: tuple[str, int],
                             reviewer: str, review_note: str, policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    """撤回一条过期的待确认名称：这个写法本来就是某个主档的正式名称，不用记叫法、也不算驳回。
    ``entity`` 是那个主档（种类、编号），它的正式名称归一后必须就是这个写法。"""
    row = _pending(connection, candidate_id)
    current = writes.entity_row(connection, entity[0], int(entity[1]), policy=policy)
    names = {normalize_identity(str(value)) for key in ("canonical_name", "display_name", "legal_name")
             if (value := (current or {}).get(key))}
    if normalize_identity(row["raw_text"]) not in names:
        label = str((current or {}).get("canonical_name") or (current or {}).get("display_name") or "")
        raise MasterDataError("master_data_candidate_not_canonical",
                              f"“{row['raw_text']}”不是要挂的那个主档的正式名称（那个主档叫“{label}”）" if label
                              else f"要挂的主档不存在，撤不了“{row['raw_text']}”")
    required_writer().close_candidate(row["_todo"], f"{WITHDRAWN_NOTE}（{entity[0]}:{int(entity[1])}）：{review_note}（{reviewer}）")
    return candidate_payload({**row, "status": "deprecated", "reviewed_by": reviewer, "review_note": review_note})


def reject_alias_candidate(connection: sqlite3.Connection, *, candidate_id: int, reviewer: str, review_note: str) -> dict[str, Any]:
    row = _pending(connection, candidate_id)
    _mark(connection, candidate_id, "rejected", reviewer=reviewer, review_note=review_note)
    return candidate_payload({**row, "status": "rejected", "reviewed_by": reviewer, "review_note": review_note})


__all__ = [
    "ALIAS_CANDIDATE_STATUSES",
    "STRONG_ANCHOR_TYPES",
    "candidate_payload",
    "confirm_alias_candidate",
    "list_alias_candidates",
    "preview_resolution",
    "promote_candidate",
    "reject_alias_candidate",
    "remember_resolutions",
    "withdraw_alias_candidate",
    "verified_strong_anchor_types",
]
