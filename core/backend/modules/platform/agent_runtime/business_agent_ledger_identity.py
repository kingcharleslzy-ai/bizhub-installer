"""台账编号候选：此刻可能合法出现的晶体号/炉号，平台只做一处裁决。

人工员工核对手写编号时看的是"状态"：哪些炉刚提炉待入库、哪些晶体在库
可领、哪些炉此刻在前一道工序。各域 Owner 按消息时间给出这份名单
（``compiler_policy().context_data`` 的 ``*_ledger_identity_candidates`` 槽，
生长、加工各实现一个），并声明名单是否精确到可直接采用（``auto_adopt``）。
名单不下发给模型，只用于事后裁决与推人候选。

裁决规则只有一个入口：读数集合（主读/盲读/定向复读，或原文）与名单求交，
恰一个命中且名单声明 ``auto_adopt`` → 采用；其余（零个或多个命中、名单
不可直接采用）→ 不裁决，照旧推人，风险里附命中号与最接近的至多 3 个候选。
名单取不到时行为与没有名单时相同（推人），从不因名单缺席而写库。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
import logging
import re
import unicodedata
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    read_request_scope,
    finite_decimal,
    canonical_decimal_text,
    canonical_crystal_id,
    compact_crystal_text,
    find_crystal_ids,
    is_crystal_id,
    parse_crystal_id,
    parse_furnace_list,
)
from .business_agent_registry import list_runtime_record_specs
from .compiler_policy import compiler_policy
from .semantic_fact_helpers import (
    append_semantic_root_note,
    find_semantic_fact,
    has_image_source,
)

logger = logging.getLogger(__name__)

LEDGER_IDENTITY_BUNDLE_KEY = "ledger_identity_candidates"
LEDGER_IDENTITY_RELATION = "ledger_identity_candidates"
LEDGER_IDENTITY_SCHEMA_VERSION = "ledger_identity_candidates.v1"
LEDGER_CANDIDATE_UNIQUE_BASIS = "ledger_candidate_unique"
# 重量冲突的台账核对：主读与该晶体号正式库存/入库重量在登记容差内一致、
# 盲读不一致 → 采信主读不推人；其余（盲读对上台账、都不对、查不到）照旧推人。
LEDGER_WEIGHT_BASIS = "crystal_weight_ledger_primary"
INDEPENDENT_TEXT_LEDGER_BASIS = "independent_source_and_ledger"
LEDGER_RESOLUTION_BASES = frozenset(
    {LEDGER_CANDIDATE_UNIQUE_BASIS, LEDGER_WEIGHT_BASIS, INDEPENDENT_TEXT_LEDGER_BASIS}
)
# A retired certificate is recognized solely to invalidate persisted cache;
# it is never reintroduced into the compiler's accepted resolution bases.
_PROCESSING_CACHED_LEDGER_BASES = LEDGER_RESOLUTION_BASES | {"unique_ledger_and_independent_text"}
LEDGER_SUGGESTION_LIMIT = 3
LEDGER_AGENTS = frozenset(
    {"growth-image-agent", "processing-chain-agent", "trade-ledger-agent"}
)
_LEDGER_SLOTS = (
    "growth_ledger_identity_candidates",
    "processing_ledger_identity_candidates",
)

def ledger_weight_tolerance_g() -> Decimal:
    """读单认晶体号时“同一块”的称重容差：由企业的库存模块登记；没登记的企业按重量完全相等。"""

    policy = compiler_policy().context_data
    if not policy.provided("ledger_weight_tolerance_g"):
        return Decimal("0")
    provider = policy.ledger_weight_tolerance_g
    return Decimal("0") if provider is None else Decimal(str(provider()))


_INDEXED_FIELD_RE = re.compile(
    r"^(?P<collection>[A-Za-z_][A-Za-z0-9_]*)\[(?P<index>\d+)\]\."
    r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)$"
)


# ---------------------------------------------------------------------------
# 编号形状
# ---------------------------------------------------------------------------


def normalize_ledger_crystal_id(value: Any) -> str:
    """``K026-0101`` / ``k26 - 101#`` -> ``K26-101``; otherwise the compacted text."""

    return canonical_crystal_id(value, prefix="optional") or re.sub(
        r"[#＃]", "", compact_crystal_text(value)
    )


def _same_batch_number(left: str, right: str) -> bool:
    a = parse_crystal_id(left, prefix="optional")
    b = parse_crystal_id(right, prefix="optional")
    return a is not None and b is not None and (a.batch, a.number) == (b.batch, b.number)


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1]


# ---------------------------------------------------------------------------
# 名单
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerList:
    ids: frozenset[str]
    weights: dict[str, Decimal]
    label: str = ""
    # 由域 Owner 声明：名单是否精确到可直接采用。False 时唯一命中也只作为
    # 推人时附带的候选（加工/库存链名单大，碰巧命中另一个真实号的概率高；
    # 历史回测中的加工切片计数误采用）。
    auto_adopt: bool = False


@dataclass(frozen=True)
class LedgerResolution:
    selected: str | None
    basis: str | None
    candidates: tuple[str, ...]
    readings: tuple[str, ...]


def _ledger_list(item: dict[str, Any]) -> LedgerList:
    if str(item.get("field") or "") == "furnace_nos":
        ids = frozenset(
            str(int(value))
            for value in item.get("ids") or []
            if str(value).strip().isdigit()
        )
    else:
        ids = frozenset(
            normalize_ledger_crystal_id(value)
            for value in item.get("ids") or []
            if str(value or "").strip()
        )
    return LedgerList(
        ids=ids,
        weights={
            normalize_ledger_crystal_id(key): weight
            for key, raw in (item.get("weights") or {}).items()
            if (weight := finite_decimal(raw)) is not None
        },
        label=str(item.get("label") or ""),
        auto_adopt=item.get("auto_adopt") is True,
    )


def ledger_list_for(
    ledger: dict[str, Any] | None,
    *,
    record_type: str,
    field: str,
    stage: str | None = None,
    crystal_type: str | None = None,
) -> LedgerList | None:
    """一个记录类型/字段（炉号另按工序与晶体类型）的状态名单。"""

    for item in (ledger or {}).get("lists") or []:
        if (
            isinstance(item, dict)
            and str(item.get("record_type") or "") == record_type
            and str(item.get("field") or "") == field
            and (item.get("stage") is None or str(item["stage"]) == str(stage or ""))
            and (
                item.get("crystal_type") is None
                or str(item["crystal_type"]).upper() == str(crystal_type or "").upper()
            )
        ):
            return _ledger_list(item)
    return None


def ledger_from_tool_bundle(
    tool_bundle: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(tool_bundle, dict):
        return None
    ledger = tool_bundle.get(LEDGER_IDENTITY_BUNDLE_KEY)
    return ledger if isinstance(ledger, dict) else None


# ---------------------------------------------------------------------------
# 唯一裁决
# ---------------------------------------------------------------------------


def _complete_prefix(reading: str, ids: frozenset[str]) -> str:
    """无 K/L 前缀的读数（``29-309``）只在名单里同批次同序号唯一时补全。"""

    parsed = parse_crystal_id(reading, prefix="optional")
    if parsed is None or parsed.prefix:
        return reading
    matches = {
        value
        for value in ids
        if is_crystal_id(value) and _same_batch_number(value, reading)
    }
    return next(iter(matches)) if len(matches) == 1 else reading


def _nearest(readings: list[str], ids: frozenset[str]) -> list[str]:
    ranked = sorted(
        (min(_edit_distance(value, candidate) for value in readings), candidate)
        for candidate in ids
    )
    return [
        candidate
        for distance, candidate in ranked[:LEDGER_SUGGESTION_LIMIT]
        if distance <= 2
    ]


def resolve_ledger_crystal_id(
    readings: list[Any] | tuple[Any, ...],
    ledger_list: LedgerList | None,
    *,
    entry_weight: Any = None,
) -> LedgerResolution:
    """读数集合与状态名单求交的唯一裁决（见模块说明）。

    多个读数命中时，只有条目自身重量唯一匹配一个命中号（在企业登记的称重容差内）才采用。
    """

    if ledger_list is None:
        return LedgerResolution(None, None, (), ())
    normalized: list[str] = []
    for value in readings:
        text = normalize_ledger_crystal_id(value)
        if text:
            text = _complete_prefix(text, ledger_list.ids)
            if text not in normalized:
                normalized.append(text)
    if not normalized:
        return LedgerResolution(None, None, (), ())
    hits = [value for value in normalized if value in ledger_list.ids]
    selected = hits[0] if len(hits) == 1 else None
    expected = finite_decimal(entry_weight)
    if len(hits) > 1 and expected is not None:
        tolerance = ledger_weight_tolerance_g()
        weight_hits = [
            value
            for value in hits
            if value in ledger_list.weights
            and abs(ledger_list.weights[value] - expected) <= tolerance
        ]
        selected = weight_hits[0] if len(weight_hits) == 1 else None
    candidates = tuple(
        dict.fromkeys([*hits, *_nearest(normalized, ledger_list.ids)])
    )[: len(hits) + LEDGER_SUGGESTION_LIMIT]
    if selected is None or not ledger_list.auto_adopt:
        return LedgerResolution(None, None, candidates, tuple(normalized))
    return LedgerResolution(
        selected, LEDGER_CANDIDATE_UNIQUE_BASIS, candidates, tuple(normalized)
    )


def resolve_ledger_furnace_list(
    readings: list[Any],
    ledger_list: LedgerList | None,
) -> list[int] | None:
    """只裁决等长炉号列表中的编号差异，不用名单替代原图完整性证据。"""

    if ledger_list is None or not ledger_list.auto_adopt:
        return None
    normalized = [parse_furnace_list(value) for value in readings]
    if len({len(value) for value in normalized if value}) > 1:
        # A stage roster can be incomplete. Removing an out-of-roster member
        # must not turn a shorter source reading into the uniquely valid one.
        return None
    qualifying: list[list[int]] = []
    for furnaces in normalized:
        if (
            furnaces
            and furnaces not in qualifying
            and all(str(item) in ledger_list.ids for item in furnaces)
        ):
            qualifying.append(furnaces)
    return qualifying[0] if len(qualifying) == 1 else None


# ---------------------------------------------------------------------------
# 编译期：名单切片随候选的 formal_context 走（只含与读数相关的号）
# ---------------------------------------------------------------------------


def crystal_id_readings(
    facts: dict[str, Any],
    field_evidence: list[dict[str, Any]] | None,
) -> list[str]:
    """候选里出现的全部晶体号读数：事实值 + 证据原文里的编号片段。"""

    values: list[str] = []
    for collection in ("entries", "items"):
        for item in facts.get(collection) or []:
            if isinstance(item, dict) and str(item.get("crystal_id") or "").strip():
                values.append(str(item["crystal_id"]))
    for item in field_evidence or []:
        if not isinstance(item, dict) or not str(item.get("field") or "").endswith(
            "crystal_id"
        ):
            continue
        text = unicodedata.normalize("NFKC", str(item.get("raw_value") or ""))
        values.extend(find_crystal_ids(text, prefix="optional", suffixed="skip"))
    return values


def ledger_candidate_trace(
    ledger: dict[str, Any] | None,
    *,
    record_type: str,
    readings: list[Any],
) -> dict[str, Any] | None:
    """为一个候选切出与其读数相关的名单片段，作为服务端 formal_context 行。

    只保留两次编辑以内或同批次同序号（补 K/L 前缀）的号，避免把整份台账
    写进每条命令；切片同时是审计证据。
    """

    item = next(
        (
            value
            for value in (ledger or {}).get("lists") or []
            if isinstance(value, dict)
            and str(value.get("record_type") or "") == record_type
            and str(value.get("field") or "") == "crystal_id"
        ),
        None,
    )
    values = [
        normalize_ledger_crystal_id(value)
        for value in readings
        if str(value or "").strip()
    ]
    if item is None or not values:
        return None
    ledger_list = _ledger_list(item)

    def related(candidate: str) -> bool:
        return any(
            _edit_distance(candidate, value) <= 2
            or _same_batch_number(candidate, value)
            for value in values
        )

    sliced = sorted(value for value in ledger_list.ids if related(value))
    return {
        "trace_ref": f"ledger:{record_type}",
        "rows": [
            {
                "relation_type": LEDGER_IDENTITY_RELATION,
                "record_type": record_type,
                "as_of": (ledger or {}).get("as_of"),
                "label": ledger_list.label,
                "auto_adopt": ledger_list.auto_adopt,
                "ids": sliced,
                "weights": {
                    key: str(value)
                    for key, value in ledger_list.weights.items()
                    if key in sliced
                },
            }
        ],
    }


def ledger_from_formal_context(
    formal_context: list[dict[str, Any]],
) -> LedgerList | None:
    for trace in formal_context or []:
        if not isinstance(trace, dict):
            continue
        for row in trace.get("rows") or []:
            if (
                isinstance(row, dict)
                and row.get("relation_type") == LEDGER_IDENTITY_RELATION
            ):
                return _ledger_list({**row, "field": "crystal_id"})
    return None


# ---------------------------------------------------------------------------
# 读取（Owner 槽）
# ---------------------------------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value or "")).replace(tzinfo=None)
    except ValueError:
        return None


def ledger_as_of(
    source_catalog: dict[str, dict[str, Any]] | None,
    semantic_payload: dict[str, Any] | None = None,
) -> date | None:
    """时间口径：窗口最早来源的微信消息时间；无消息时间时用业务日期。"""

    times: list[datetime] = []
    for entry in (source_catalog or {}).values():
        if not isinstance(entry, dict):
            continue
        context = entry.get("context") if isinstance(entry.get("context"), dict) else {}
        timestamp = _parse_time(
            entry.get("wechat_timestamp")
            or context.get("wechat_timestamp")
            or entry.get("occurred_at")
        )
        if timestamp is not None:
            times.append(timestamp)
    if times:
        return min(times).date()
    try:
        return date.fromisoformat(
            str((semantic_payload or {}).get("business_date") or "")[:10]
        )
    except ValueError:
        return None


async def load_ledger_identity_candidates(
    db: AsyncSession,
    *,
    agent_name: str,
    source_catalog: dict[str, dict[str, Any]] | None,
    semantic_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按消息时间向各域 Owner 取状态名单；取不到返回 ``None``（行为同今天）。"""

    if agent_name not in LEDGER_AGENTS:
        return None
    as_of = ledger_as_of(source_catalog, semantic_payload)
    if as_of is None:
        return None
    record_types = tuple(
        sorted(
            spec.record_type
            for spec in list_runtime_record_specs()
            if agent_name in spec.agents
        )
    )
    policy = compiler_policy().context_data
    lists: list[dict[str, Any]] = []
    # 名单只是证据（不自动采用），整块按一次只读算：几份名单和称重核对共用同一次读到的单据正文、
    # 毛坯流水和账本只读副本（内核“同一次只读里只算一次”），不再各自把整本账重读一遍。
    # 副本在这次读之前先跟一次账本（follow_external）：刚入库几秒的晶体也在名单里，和原来每次现拉一样新。
    async with read_request_scope(follow_external=True):
        for slot in _LEDGER_SLOTS:
            try:
                provider = getattr(policy, slot)
            except Exception:
                # 提供名单的模块未在本 Profile 启用。
                continue
            if provider is None:
                continue
            try:
                result = await provider(db, as_of=as_of, record_types=record_types)
            except Exception as exc:  # 名单只是证据，取不到时照旧推人
                logger.warning(
                    "ledger_identity_candidates_unavailable slot=%s error=%s",
                    slot,
                    exc,
                )
                continue
            lists.extend(
                item for item in (result or {}).get("lists") or [] if isinstance(item, dict)
            )
        crystal_weights = await _load_crystal_weight_ledger(
            db,
            semantic_payload=semantic_payload,
            policy=policy,
        )
    if not lists and crystal_weights is None:
        return None
    ledger = {
        "schema_version": LEDGER_IDENTITY_SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "lists": lists,
    }
    if crystal_weights is not None:
        ledger["crystal_weights"] = crystal_weights
    return ledger


def _payload_crystal_ids(
    semantic_payload: dict[str, Any] | None,
) -> set[str]:
    """候选事实里出现的正式晶体号（主读口径），重量核对只查这些。"""

    output: set[str] = set()
    for candidate in (semantic_payload or {}).get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        fact_sets = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        for item in candidate.get("items") or []:
            if isinstance(item, dict):
                fact_sets.extend(
                    fact
                    for fact in item.get("facts") or []
                    if isinstance(fact, dict)
                )
        for fact in fact_sets:
            if str(fact.get("field") or "") != "crystal_id":
                continue
            identity = normalize_ledger_crystal_id(
                fact.get("text_value")
                if fact.get("text_value") is not None
                else fact.get("raw_value")
            )
            if identity:
                output.add(identity)
    return output


async def _load_crystal_weight_ledger(
    db: AsyncSession,
    *,
    semantic_payload: dict[str, Any] | None,
    policy: Any,
) -> dict[str, Any] | None:
    """晶体号 → 正式台账重量（含登记容差）；取不到返回 ``None``（照旧推人）。"""

    crystal_ids = _payload_crystal_ids(semantic_payload)
    if not crystal_ids:
        return None
    try:
        provider = getattr(
            policy, "load_crystal_weight_ledger_for_visual", None
        )
    except Exception:
        return None
    if provider is None:
        return None
    try:
        return await provider(db, crystal_ids=sorted(crystal_ids))
    except Exception as exc:  # 台账只是证据，取不到时照旧推人
        logger.warning(
            "crystal_weight_ledger_unavailable error=%s",
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# 视觉冲突裁决：写回事实并留审计
# ---------------------------------------------------------------------------


def _item_facts(
    candidate: dict[str, Any], collection: str
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    return [
        (item, [fact for fact in item.get("facts") or [] if isinstance(fact, dict)])
        for item in candidate.get("items") or []
        if isinstance(item, dict) and str(item.get("collection") or "") == collection
    ]


def _text_value(fact: dict[str, Any] | None) -> str:
    if not isinstance(fact, dict):
        return ""
    return str(fact.get("text_value") or "").strip()


def ledger_resolution_note(
    *, field: str, readings: tuple[str, ...], selected: str
) -> str:
    return f"{field} 原文/盲读 {'、'.join(readings)} → 台账候选 {selected}（唯一命中台账候选）"


def _resolve_crystal_conflict(
    *,
    candidate: dict[str, Any],
    item: dict[str, Any],
    facts: list[dict[str, Any]],
    field: str,
    source_ref: str,
    readings: list[Any],
    ledger: dict[str, Any],
    observed: dict[str, Any],
    risk: dict[str, Any],
) -> dict[str, Any] | None:
    fact = find_semantic_fact(facts, "crystal_id")
    ledger_list = ledger_list_for(
        ledger,
        record_type=str(candidate.get("record_type") or ""),
        field="crystal_id",
    )
    if fact is None or ledger_list is None:
        return None
    resolution = resolve_ledger_crystal_id(
        readings,
        ledger_list,
        entry_weight=(find_semantic_fact(facts, "weight_g") or {}).get("number_value"),
    )
    if resolution.selected is None:
        if resolution.candidates:
            risk["observed_value"] = {
                **observed,
                "ledger_candidates": list(resolution.candidates),
            }
        return None
    selected = resolution.selected
    if normalize_ledger_crystal_id(_text_value(fact)) != selected:
        fact.update(
            {
                "value_kind": "text",
                "text_value": selected,
                "semantic_note": "server ledger identity candidate",
            }
        )
        item_ref = str(item.get("item_ref") or "") or None
        for evidence in candidate.get("evidence") or []:
            if (
                isinstance(evidence, dict)
                and str(evidence.get("source_ref") or "") == source_ref
                and str(evidence.get("field") or "") == "crystal_id"
                and (str(evidence.get("item_ref") or "") or None) == item_ref
            ):
                evidence["raw_text"] = selected
                evidence["visible_text"] = selected
                evidence["readability"] = "readable"
    append_semantic_root_note(
        candidate,
        ledger_resolution_note(
            field=field,
            readings=resolution.readings,
            selected=selected,
        ),
    )
    return {
        "basis": resolution.basis,
        "readings": list(resolution.readings),
        "selected": selected,
        "ledger_as_of": ledger.get("as_of"),
        "ledger_list": ledger_list.label,
    }


def _resolve_furnace_conflict(
    *,
    candidate: dict[str, Any],
    facts: list[dict[str, Any]],
    readings: list[Any],
    ledger: dict[str, Any],
) -> dict[str, Any] | None:
    fact = find_semantic_fact(facts, "furnace_nos")
    stage = _text_value(find_semantic_fact(facts, "stage"))
    crystal_type = _text_value(
        find_semantic_fact(
            [value for value in candidate.get("facts") or [] if isinstance(value, dict)],
            "crystal_type",
        )
    ).upper()
    ledger_list = ledger_list_for(
        ledger,
        record_type=str(candidate.get("record_type") or ""),
        field="furnace_nos",
        stage=stage,
        crystal_type=crystal_type,
    )
    selected = resolve_ledger_furnace_list(readings, ledger_list)
    if fact is None or selected is None:
        return None
    primary = list(fact.get("integer_values") or [])
    if selected != primary:
        fact["integer_values"] = list(selected)
    append_semantic_root_note(
        candidate,
        f"{stage}炉号读数 {'、'.join(str(value) for value in readings if value)} → "
        f"按 {ledger.get('as_of')} 台账工序状态取 {selected}",
    )
    return {
        "basis": LEDGER_CANDIDATE_UNIQUE_BASIS,
        "readings": [value for value in readings if value],
        "selected": selected,
        "stage": stage,
        "crystal_type": crystal_type,
        "ledger_as_of": ledger.get("as_of"),
    }


def _resolve_weight_conflict(
    *,
    candidate: dict[str, Any],
    facts: list[dict[str, Any]],
    field: str,
    readings: list[Any],
    ledger: dict[str, Any],
) -> dict[str, Any] | None:
    """重量冲突先对台账：只有主读独中台账容差才采信主读。

    盲读与台账一致（真纠错）、两边都不一致或台账查不到该晶体号时返回
    ``None``，冲突照旧推人。事实不改写：主读本来就是候选值。
    """

    weight_ledger = ledger.get("crystal_weights")
    if not isinstance(weight_ledger, dict):
        return None
    crystal_id = normalize_ledger_crystal_id(
        _text_value(find_semantic_fact(facts, "crystal_id"))
    )
    weights = weight_ledger.get("weights")
    raw_weights = (
        weights.get(crystal_id) if isinstance(weights, dict) else None
    )
    ledger_weights = [
        weight
        for weight in (finite_decimal(value) for value in raw_weights or [])
        if weight is not None
    ]
    if not crystal_id or not ledger_weights:
        return None
    tolerance = finite_decimal(weight_ledger.get("tolerance_g"))
    if tolerance is None:
        return None
    primary, blind = (finite_decimal(value) for value in readings)
    if primary is None:
        return None

    def within(value: Decimal | None) -> bool:
        return value is not None and any(
            abs(value - weight) <= tolerance for weight in ledger_weights
        )

    if not within(primary) or (blind is not None and within(blind)):
        return None
    append_semantic_root_note(
        candidate,
        f"{field} 主读 {primary} 与晶体 {crystal_id} 正式台账重量 "
        f"{'、'.join(str(weight) for weight in ledger_weights)}（容差 "
        f"{tolerance}g）一致，盲读 {blind if blind is not None else '无读数'} "
        "不一致 → 采信主读",
    )
    return {
        "basis": LEDGER_WEIGHT_BASIS,
        "readings": [str(value) for value in readings if value is not None],
        "selected": str(primary),
        "crystal_id": crystal_id,
        "ledger_weights": [str(weight) for weight in ledger_weights],
        "tolerance_g": str(tolerance),
        "ledger_as_of": ledger.get("as_of"),
    }


def _resolve_same_fact_text_confirmation(
    *, candidate: dict[str, Any], source_catalog: dict[str, dict[str, Any]],
    collection: str, index: int, field: str, readings: list[Any],
    image_source_ref: str, ledger: dict[str, Any], visual_risks: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """A clear independent transcription matching a visual candidate in the ledger.

    The source's whole physical-item table must agree, not just the disputed
    number. Two model readings or a derived photograph never form that table.
    This closes same-window evidence at the same arbitration used by pending
    supplementation; it does not change other domains' existing ledger policy.
    """
    from .business_agent_existing_document_match import _independent_text_confirmation, accumulated_source_field_readings, _same_document_confirmed_crystal_ids, _ambiguous_photo_readings

    rows = _item_facts(candidate, collection)
    ledger_list = ledger_list_for(ledger, record_type=str(candidate.get("record_type") or ""), field="crystal_id")
    if ledger_list is None:
        return None
    catalog = {ref: {**source, "source_text": source.get("current_content", source.get("content", source.get("source_text")))} for ref, source in source_catalog.items()}
    evidence = []
    item_indexes = {str(item.get("item_ref") or ""): i for i, (item, _) in enumerate(rows)}
    for raw in candidate.get("evidence") or []:
        if isinstance(raw, dict) and raw.get("item_ref") in item_indexes:
            evidence.append({**raw, "field": f"{collection}[{item_indexes[raw['item_ref']]}].{raw.get('field')}"})
    command = {"source_refs": candidate.get("source_refs") or [], "evidence": {"candidate_ref": candidate.get("candidate_ref"), "field_evidence": evidence, "source_catalog": catalog}}
    accumulated = accumulated_source_field_readings(command, f"{collection}[{index}].{field}")
    readings = list(dict.fromkeys([*readings, *_ambiguous_photo_readings(command, f"{collection}[{index}].{field}", [image_source_ref])]))
    if field == "crystal_id":
        viable = {normalize_ledger_crystal_id(value) for value in readings if value} & ledger_list.ids
    elif field == "weight_g":
        crystal_id = normalize_ledger_crystal_id(_text_value(find_semantic_fact(rows[index][1], "crystal_id")))
        weight = ledger_list.weights.get(crystal_id)
        viable = {canonical_decimal_text(value, notation="normalized", signed_zero=True) for raw in readings if (value := finite_decimal(raw)) is not None and value == weight}
    else:
        return None
    excluded = _same_document_confirmed_crystal_ids(
        {"payload": {collection: [{"crystal_id": _text_value(find_semantic_fact(facts, "crystal_id"))} for _, facts in rows]}},
        collection=collection, index=index, risks=visual_risks) if field == "crystal_id" else {}
    viable -= set(excluded)
    physical_catalog = {image_source_ref: catalog.get(image_source_ref) or {}}
    allowed = {str(ref) for ref in candidate.get("source_refs") or []}
    confirmed = [(selected, confirmation) for selected in sorted(viable)
        for confirmation in _independent_text_confirmation(command=command, prior_catalog=physical_catalog,
            field=f"{collection}[{index}].{field}", expected=float(selected) if field == "weight_g" else selected,
            image_refs=[image_source_ref])]
    if len({selected for selected, _ in confirmed}) != 1:
        return None
    selected = confirmed[0][0]
    confirmations = [confirmation for _, confirmation in confirmed]
    for confirmation in confirmations:
        ref = confirmation["source_ref"]
        if ref not in allowed:
            continue
        complete = True
        for row_index, (_, facts) in enumerate(rows):
            for key in ("crystal_id", "weight_g"):
                fact = find_semantic_fact(facts, key)
                expected = (float(selected) if key == "weight_g" else selected) if row_index == index and key == field else (
                    (fact or {}).get("number_value") if key == "weight_g" else _text_value(fact))
                matches = _independent_text_confirmation(command=command, prior_catalog=physical_catalog,
                    field=f"{collection}[{row_index}].{key}", expected=expected, image_refs=[image_source_ref]) if expected not in (None, "") else []
                if not any(item["source_ref"] == ref for item in matches):
                    complete = False
                    break
            if not complete:
                break
        if not complete:
            continue
        fact = find_semantic_fact(rows[index][1], field)
        if fact is None:
            return None
        if field == "crystal_id":
            fact.update(value_kind="text", text_value=selected)
        else:
            fact.update(value_kind="number", number_value=float(selected))
        append_semantic_root_note(candidate,
            f"{collection}[{index}].{field} 原读数{readings}；独立来源{ref}（{confirmation['source_form']}）"
            f"完整条目一致并明确写{selected}，台账存在；" +
            "；".join(f"{identifier}已是本单第{row_index+1}行，排除" for identifier, row_index in excluded.items() if identifier in readings) + "；自动纠正。")
        return {"basis": INDEPENDENT_TEXT_LEDGER_BASIS, "readings": readings, "selected": selected,
                "image_source_refs": [image_source_ref], "independent_sources": [confirmation],
                "ledger_candidates": sorted(viable), "ledger_as_of": ledger.get("as_of"), "complete_item_count": len(rows), "same_document_exclusions": excluded}
    return None


def apply_ledger_visual_identity_resolutions(
    *,
    semantic_payload: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    visual_verification: dict[str, Any] | None,
    tool_bundle: dict[str, Any] | None,
) -> None:
    """编号字段的视觉冲突：{主读, 盲读, 定向复读} 与状态名单做唯一裁决。"""

    ledger = ledger_from_tool_bundle(tool_bundle)
    if not isinstance(visual_verification, dict):
        return
    candidates = {
        str(item.get("candidate_ref") or ""): item
        for item in semantic_payload.get("candidates") or []
        if isinstance(item, dict) and str(item.get("candidate_ref") or "")
    }
    reads = [
        read
        for read in visual_verification.get("blind_reads") or []
        if isinstance(read, dict)
    ]
    # Old Growth label certificates also covered Processing. A readable
    # disagreement remains a Processing conflict even when that cached path
    # omitted risks or already selected the blind value. Only this arbitration
    # may close it using an independent source and the ledger.
    risks = visual_verification.setdefault("risks", [])
    for read in reads:
        candidate_ref = str(read.get("candidate_ref") or "")
        candidate = candidates.get(candidate_ref)
        field = str(read.get("field") or "")
        match = _INDEXED_FIELD_RE.fullmatch(field)
        source_ref = str(read.get("source_ref") or "")
        if (candidate is None or candidate.get("record_type") != "processing_pickup"
                or match is None or match.group("field") not in {"crystal_id", "weight_g"}
                or source_ref not in candidate.get("source_refs", [])
                or not has_image_source(source_catalog.get(source_ref) or {})
                or read.get("values_match") is not False):
            continue
        rows = _item_facts(candidate, match.group("collection"))
        index = int(match.group("index"))
        if index >= len(rows):
            continue
        fact = find_semantic_fact(rows[index][1], match.group("field"))
        primary = read.get("primary_fact_value")
        if primary is None:
            primary = (fact or {}).get("number_value") if match.group("field") == "weight_g" else _text_value(fact)
        if (str(read.get("blind_validation") or "").startswith("complete_growth_label_")
                and read.get("primary_fact_value") is not None and fact is not None):
            if match.group("field") == "weight_g":
                fact.update(value_kind="number", number_value=primary)
            else:
                fact.update(value_kind="text", text_value=primary)
        if not any(isinstance(risk, dict) and risk.get("code") == "visual_value_conflict"
                and risk.get("candidate_ref") == candidate_ref and risk.get("field") == field
                and risk.get("source_refs") == [source_ref] for risk in risks):
            risks.append({"code": "visual_value_conflict", "candidate_ref": candidate_ref,
                "field": field, "source_refs": [source_ref],
                "observed_value": {"primary": primary, "blind": read.get("read_value")},
                "message_zh": f"必要字段 {field} 的主读与独立盲读不一致，须独立来源及台账佐证。"})
    for item in [*risks, *reads]:
        candidate = candidates.get(str(item.get("candidate_ref") or "")) if isinstance(item, dict) else None
        if (candidate is not None and candidate.get("record_type") == "processing_pickup"
                and (item.get("deterministic_resolution") or {}).get("basis") in _PROCESSING_CACHED_LEDGER_BASES):
            item.pop("deterministic_resolution", None)
    if ledger is None:
        return
    for risk in visual_verification.get("risks") or []:
        if not isinstance(risk, dict) or risk.get("code") != "visual_value_conflict":
            continue
        field = str(risk.get("field") or "")
        match = _INDEXED_FIELD_RE.fullmatch(field)
        candidate_ref = str(risk.get("candidate_ref") or "")
        candidate = candidates.get(candidate_ref)
        source_refs = [str(value) for value in risk.get("source_refs") or [] if str(value)]
        if (
            match is None
            or candidate is None
            or len(source_refs) != 1
            or match.group("field")
            not in {"crystal_id", "furnace_nos", "weight_g"}
        ):
            continue
        source_ref = source_refs[0]
        if source_ref not in {
            str(value) for value in candidate.get("source_refs") or []
        } or not has_image_source(source_catalog.get(source_ref) or {}):
            continue
        rows = _item_facts(candidate, match.group("collection"))
        index = int(match.group("index"))
        if index >= len(rows):
            continue
        read = next(
            (
                value
                for value in reads
                if str(value.get("candidate_ref") or "") == candidate_ref
                and str(value.get("source_ref") or "") == source_ref
                and str(value.get("field") or "") == field
            ),
            None,
        )
        observed = (
            risk.get("observed_value") if isinstance(risk.get("observed_value"), dict) else {}
        )
        blind = (
            (read or {}).get("read_value")
            if (read or {}).get("readability") == "readable"
            else None
        ) or observed.get("blind")
        if candidate.get("record_type") == "processing_pickup":
            audit = _resolve_same_fact_text_confirmation(candidate=candidate, source_catalog=source_catalog,
                collection=match.group("collection"), index=index, field=match.group("field"),
                readings=[observed.get("primary"), blind, observed.get("reread")], image_source_ref=source_ref, ledger=ledger, visual_risks=[item for item in risks if item.get("candidate_ref") == candidate_ref])
            if audit is None:
                if match.group("field") == "crystal_id":
                    candidates_list = ledger_list_for(ledger, record_type="processing_pickup", field="crystal_id")
                    suggestion = resolve_ledger_crystal_id([observed.get("primary"), blind, observed.get("reread")],
                        replace(candidates_list, auto_adopt=False) if candidates_list is not None else None,
                        entry_weight=(find_semantic_fact(rows[index][1], "weight_g") or {}).get("number_value"))
                    if suggestion.candidates:
                        risk["observed_value"] = {**observed, "ledger_candidates": list(suggestion.candidates)}
                # Persisted visual metadata from an older policy cannot carry
                # a ledger-only adoption across the independent-source gate.
                if (risk.get("deterministic_resolution") or {}).get("basis") in _PROCESSING_CACHED_LEDGER_BASES:
                    risk.pop("deterministic_resolution", None)
                if read is not None and (read.get("deterministic_resolution") or {}).get("basis") in _PROCESSING_CACHED_LEDGER_BASES:
                    read.pop("deterministic_resolution", None)
                continue
            risk["deterministic_resolution"] = audit
            if read is not None:
                read["deterministic_resolution"] = audit
            continue
        if match.group("field") == "crystal_id":
            primary = observed.get("primary") or _text_value(
                find_semantic_fact(rows[index][1], "crystal_id")
            )
            audit = _resolve_crystal_conflict(
                candidate=candidate,
                item=rows[index][0],
                facts=rows[index][1],
                field=field,
                source_ref=source_ref,
                readings=[primary, blind, observed.get("reread")],
                ledger=ledger,
                observed=observed,
                risk=risk,
            )
        elif match.group("field") == "weight_g":
            audit = _resolve_weight_conflict(
                candidate=candidate,
                facts=rows[index][1],
                field=field,
                readings=[
                    observed.get("primary")
                    or (find_semantic_fact(rows[index][1], "weight_g") or {}).get(
                        "number_value"
                    ),
                    blind,
                ],
                ledger=ledger,
            )
        else:
            primary = observed.get("primary") or (
                find_semantic_fact(rows[index][1], "furnace_nos") or {}
            ).get("integer_values")
            audit = _resolve_furnace_conflict(
                candidate=candidate,
                facts=rows[index][1],
                readings=[primary, blind, observed.get("reread")],
                ledger=ledger,
            )
        if audit is None:
            continue
        risk["deterministic_resolution"] = audit
        if read is not None:
            read["deterministic_resolution"] = audit
        semantic_payload.setdefault("technical_notes", []).append(
            f"{candidate_ref}: ledger identity resolved {field}"
        )
