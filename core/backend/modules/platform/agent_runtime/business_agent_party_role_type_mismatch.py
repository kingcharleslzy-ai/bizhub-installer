"""按收货方判型：平台唯一的"收货方身份 × 方向 × 物品组 → 单据类型"执行点。

装箱单/发货单格式相同，业务类型由收货方的正式身份决定；同一主体有多个
身份时才看物品组。本模块只是机制：判型表、读取候选的收货方/方向/物品组、
以及每种改判的投影函数都由启用模块经 compiler_policy 槽提供，这里不认任何
公司名，也不写死任何客户单据类型。

两个阶段：

- 采集（有 db）：:func:`collect_counterparty_parties` 对每个候选读出收货方
  原文，经统一解析器（``context_data.resolve_master_data``，不限角色、允许
  联系人）认出正式主体，把 ``{原文: {party_id, label, roles}}`` 随 bundle 走。
- 编译（纯函数）：:func:`apply_document_routing` 按判型表裁决；模型判的类型
  已在该收货方身份对应的可选类型范围内时照模型放行，不在可选范围内才调用表里
  登记的投影函数改判并写审计说明"按收货方判型"，不推人。只有模型类型不在该
  收货方任何身份的可选类型里，且收货方多身份连物品组也分不出、或该组合没有
  投影（确属不可能的组合，如客户人名写进外协加工方）时，追加
  ``party_role_record_type_mismatch`` 并列出候选类型。收货方认不出（新主体/
  多候选）或没有任何判型身份时不改判，由既有主数据 Review 处理。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Iterable

from .compiler_policy import compiler_policy
from .semantic_fact_helpers import SERVER_CONTEXT_BINDING_ORIGIN

COUNTERPARTY_BUNDLE_KEY = "counterparty_parties"
ROUTING_RISK_CODE = "party_role_record_type_mismatch"
ROUTING_DIRECTIONS = ("outbound", "inbound")


@dataclass(frozen=True)
class DocumentRoutingRule:
    """一行判型表：收货方身份（角色键）× 方向 × 物品组 → 单据类型。

    ``item_group`` 只在收货方有多个身份时参与：货物命中哪个身份的物品组就按
    哪个身份判；都没命中时由 ``item_group=None`` 的身份（默认货物）决定。
    """

    identity: str
    direction: str
    item_group: str | None
    record_type: str


@dataclass(frozen=True)
class DocumentRoutingReading:
    """一个候选上判型需要的三样东西，由启用模块从候选/来源读出。"""

    counterparty: str
    direction: str
    item_groups: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RoutingDecision:
    status: str  # routed | ask | no_identity
    record_type: str | None = None
    identities: tuple[str, ...] = ()
    candidate_record_types: tuple[str, ...] = ()


def _record_types(rules: Iterable[DocumentRoutingRule]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(rule.record_type for rule in rules))


def route_by_counterparty(
    *,
    party_roles: Iterable[str],
    direction: str,
    item_groups: Iterable[str],
    rules: Iterable[DocumentRoutingRule],
) -> RoutingDecision:
    """按收货方身份与物品组判型；不认公司名，只读判型表。"""

    roles = {str(role).strip() for role in party_roles if str(role).strip()}
    groups = {str(group) for group in item_groups}
    matched = [
        rule
        for rule in rules
        if rule.direction == direction and rule.identity in roles
    ]
    if not matched:
        return RoutingDecision(status="no_identity")
    identities = tuple(dict.fromkeys(rule.identity for rule in matched))
    types = _record_types(matched)
    if len(types) == 1:
        return RoutingDecision("routed", types[0], identities, types)
    picked = [rule for rule in matched if rule.item_group in groups]
    if not picked:
        picked = [rule for rule in matched if rule.item_group is None]
    picked_types = _record_types(picked)
    if len(picked_types) == 1:
        return RoutingDecision(
            "routed",
            picked_types[0],
            tuple(dict.fromkeys(rule.identity for rule in picked)),
            types,
        )
    return RoutingDecision("ask", None, identities, types)


def rebind_bound_results(
    candidate: dict[str, Any],
    tool_bundle: dict[str, Any] | None,
    record_type: str,
) -> None:
    """Point this candidate's server-bound context traces at its new type.

    ``_server_bound_context_trace_refs`` matches results by record type, so a
    re-typed candidate must retag its own bound results or it loses its
    formal-context evidence trail.
    """

    candidate_ref = str(candidate.get("candidate_ref") or "")
    if not candidate_ref:
        return
    for result in (tool_bundle or {}).get("results") or []:
        if (
            isinstance(result, dict)
            and result.get("binding_origin") == SERVER_CONTEXT_BINDING_ORIGIN
            and candidate_ref
            in {str(value) for value in result.get("candidate_refs") or []}
        ):
            result["record_type"] = record_type


def _read(
    candidate: Any,
    source_catalog: dict[str, dict[str, Any]],
) -> DocumentRoutingReading | None:
    if not isinstance(candidate, dict):
        return None
    reading = compiler_policy().semantic.read_document_routing(
        candidate, source_catalog
    )
    if not isinstance(reading, DocumentRoutingReading):
        return None
    if not reading.counterparty or reading.direction not in ROUTING_DIRECTIONS:
        return None
    return reading


async def collect_counterparty_parties(
    db: Any,
    *,
    semantic_payload: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """收货方原文 -> 统一解析器唯一认出的正式主体（含全部角色）。

    认不出、多候选或策略槽未启用时该原文不出现（编译期即不改判）。
    """

    try:
        resolver = compiler_policy().context_data.resolve_master_data
        texts = {
            reading.counterparty
            for candidate in semantic_payload.get("candidates") or []
            for reading in [_read(candidate, source_catalog)]
            if reading is not None
        }
    except ValueError:
        return {}
    output: dict[str, dict[str, Any]] = {}
    for raw_text in sorted(texts):
        try:
            resolution = await resolver(
                db, "party", raw_text, context={"allow_contact": True}
            )
        except Exception:
            continue
        if getattr(resolution, "status", None) != "resolved":
            continue
        output[raw_text] = {
            "party_id": int(resolution.entity_id),
            "label": str(resolution.label or ""),
            "roles": sorted(str(item) for item in resolution.roles or []),
        }
    return output


def _routing_ask_uncertainty(
    *,
    candidate: dict[str, Any],
    reading: DocumentRoutingReading,
    party: dict[str, Any],
    decision: RoutingDecision,
    record_type: str,
    field: str,
) -> dict[str, Any]:
    expected = [
        value for value in decision.candidate_record_types if value != record_type
    ] or list(decision.candidate_record_types)
    label = str(party.get("label") or "")
    return {
        "kind": ROUTING_RISK_CODE,
        "field": field,
        "item_ref": None,
        "detail": (
            f"收货方“{reading.counterparty}”是正式主体“{label}”"
            f"（身份：{'、'.join(decision.identities)}），按收货方判型应为 "
            f"{'、'.join(expected)}，与 {record_type} 不符；请确认记录类型。"
        ),
        "observed_value": {
            "raw_text": reading.counterparty,
            "party_id": party.get("party_id"),
            "party_label": label,
            "roles": list(party.get("roles") or []),
            "identities": list(decision.identities),
            "model_record_type": record_type,
            "expected_record_types": expected,
        },
        "source_refs": [
            str(value) for value in candidate.get("source_refs") or [] if str(value)
        ],
    }


def apply_document_routing(
    *,
    raw_candidates: list[tuple[int, Any]],
    tool_bundle: dict[str, Any] | None,
    source_catalog: dict[str, dict[str, Any]],
) -> tuple[list[tuple[int, Any]], list[str], list[str]]:
    """The one compile-time document-type decision for shipment-shaped candidates.

    Returns ``(candidates, changed_refs, technical_notes)``.
    """

    parties = (tool_bundle or {}).get(COUNTERPARTY_BUNDLE_KEY) or {}
    if not isinstance(parties, dict) or not parties:
        return raw_candidates, [], []
    from .business_agent_registry import get_runtime_record_spec

    policy = compiler_policy().semantic
    rules = tuple(policy.DOCUMENT_ROUTING_TABLE)
    projectors = dict(policy.DOCUMENT_ROUTING_PROJECTORS)
    party_fields = dict(policy.DOCUMENT_ROUTING_COUNTERPARTY_FIELDS)
    output: list[tuple[int, Any]] = []
    changed: list[str] = []
    notes: list[str] = []
    for index, candidate in raw_candidates:
        reading = _read(candidate, source_catalog)
        party = parties.get(reading.counterparty) if reading is not None else None
        if reading is None or not isinstance(party, dict):
            output.append((index, candidate))
            continue
        record_type = str(candidate.get("record_type") or "")
        ref = str(candidate.get("candidate_ref") or f"candidate:{index}")
        decision = route_by_counterparty(
            party_roles=party.get("roles") or (),
            direction=reading.direction,
            item_groups=reading.item_groups,
            rules=rules,
        )
        # 所有者 09-27 口径是“业务类型由收货方身份决定，同一主体有多种身份时再按货物区分”。
        # 多身份时程序靠品名里有没有“去镀膜、抛光好”这类字样猜货物组，猜不中就按客户判成销售单，
        # 把模型判对的镀膜外发单打成待人工（12-03 一张去抛光镀膜的发货单，收货方同时是客户和
        # 镀膜加工方，品名里没写那几个字样）。按所有者 12-04“防线和猜测分开、判断交大模型”，
        # 模型判的类型只要是这家收货方某个身份对应的类型，就照模型；只有模型判的类型不在
        # 这家任何身份的可选类型里，才走原来的改判或待人工。
        if (
            decision.status == "no_identity"
            or decision.record_type == record_type
            or record_type in decision.candidate_record_types
        ):
            output.append((index, candidate))
            continue
        projected = None
        projector_slot = (
            projectors.get((record_type, decision.record_type))
            if decision.status == "routed"
            else None
        )
        if projector_slot is not None:
            projected = getattr(policy, projector_slot)(
                candidate,
                target_record_type=decision.record_type,
                party=party,
                reading=reading,
                source_catalog=source_catalog,
            )
        if isinstance(projected, dict):
            rebind_bound_results(candidate, tool_bundle, decision.record_type)
            projected["business_purpose"] = (
                str(projected.get("business_purpose") or "").strip()
                + f"；服务端按收货方判型：{party.get('label')}"
                f"（{'、'.join(decision.identities)}）→ {decision.record_type}"
            ).strip("；")
            output.append((index, projected))
            changed.append(ref)
            notes.append(
                "server_routed_by_counterparty:"
                f"{ref}:{record_type}->{decision.record_type}"
            )
            continue
        spec = get_runtime_record_spec(record_type)
        if (
            record_type not in party_fields
            or spec is None
            or ROUTING_RISK_CODE not in spec.review_risks
        ):
            # 候选本身不是判型对象（如被忽略的物流截图）：没有投影就保持原样。
            output.append((index, candidate))
            continue
        routed = deepcopy(candidate)
        routed.setdefault("uncertainties", []).append(
            _routing_ask_uncertainty(
                candidate=candidate,
                reading=reading,
                party=party,
                decision=decision,
                record_type=record_type,
                field=str(party_fields[record_type]),
            )
        )
        output.append((index, routed))
        changed.append(ref)
    return output, changed, notes
