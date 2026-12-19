"""Material inventory direction and evidence-unit normalization."""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from backend.modules.platform.agent_runtime.public import (
    compiler_policy,
    append_semantic_root_note as _append_semantic_root_note,
    find_semantic_fact as _find_semantic_fact,
    set_semantic_text_fact as _set_semantic_text_fact,
)


def _event_wording(purpose: str, text: str) -> str | None:
    """Registered event-type wordings of this enterprise (purpose per reader); none when not configured."""

    resolve = compiler_policy().services.name_wording
    return resolve("material_event_type", purpose, text) if resolve is not None else None

SEMANTIC_UNIT_RE = re.compile(
    r"[-+]?\d+(?:\.\d+)?\s*(公斤|千克|kg|克|g|块|片|个|件|台|份|支|套)",
    re.IGNORECASE,
)

def _quantity_unit_code(token: str) -> str | None:
    """One canonical unit code for an evidence token, from the unit vocabulary."""

    return compiler_policy().services.unit_code(token)

def _normalize_material_inventory_semantics(candidate: dict[str, Any]) -> None:
    if str(candidate.get("record_type") or "") != "material_inventory_event":
        return
    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    event_fact = _find_semantic_fact(facts, "event_type")
    original_event = str((event_fact or {}).get("text_value") or "").strip()
    normalized_event = _event_wording("material_semantic", original_event)
    if normalized_event is not None:
        _set_semantic_text_fact(
            facts,
            field="event_type",
            value=normalized_event,
            semantic_note=f"canonical inventory event label: {original_event}",
        )
    candidate["facts"] = facts
    if _event_wording("material_return_outbound", original_event) is not None:
        _append_semantic_root_note(
            candidate,
            (
                f"来源业务方向为对外退货寄出（原始事件 {original_event}）；"
                "正式物料台账 return 仅表示退回内部仓位，本候选不得按入库自动写入。"
            ),
        )
        outbound_direction_risk = {
            "field": "event_type",
            "item_ref": None,
            "kind": "relation_ambiguous",
            "detail": (
                "来源明确为客户/外部库存向我方的退货寄出履约证据，"
                "但模型选择了内部物料收发类型；应闭合到 return_dispatch Owner，"
                "不得把对外寄出方向解释成退回仓库。"
            ),
            "source_refs": list(candidate.get("source_refs") or []),
        }
        if not any(
            isinstance(item, dict)
            and item.get("field") == "event_type"
            and "return_dispatch Owner" in str(item.get("detail") or "")
            for item in candidate.get("uncertainties") or []
        ):
            candidate.setdefault("uncertainties", []).append(
                outbound_direction_risk
            )
    if _find_semantic_fact(facts, "unit") is None:
        units: set[str] = set()
        for evidence in candidate.get("evidence") or []:
            if not isinstance(evidence, dict) or evidence.get("field") != "quantity":
                continue
            text = " ".join(
                str(evidence.get(key) or "")
                for key in ("raw_text", "visible_text")
            )
            for match in SEMANTIC_UNIT_RE.finditer(text):
                code = _quantity_unit_code(match.group(1))
                if code is not None:
                    units.add(code)
        if len(units) == 1:
            _set_semantic_text_fact(
                facts,
                field="unit",
                value=next(iter(units)),
                semantic_note="single explicit quantity unit in semantic evidence",
            )
    candidate["facts"] = facts
    if normalized_event != "usage":
        return
    retained: list[dict[str, Any]] = []
    for uncertainty in candidate.get("uncertainties") or []:
        if (
            isinstance(uncertainty, dict)
            and uncertainty.get("kind") == "missing_source"
            and uncertainty.get("field") == "to_location"
        ):
            detail = str(uncertainty.get("detail") or "").strip()
            if detail:
                _append_semantic_root_note(candidate, detail)
            continue
        if isinstance(uncertainty, dict):
            retained.append(deepcopy(uncertainty))
    candidate["uncertainties"] = retained
