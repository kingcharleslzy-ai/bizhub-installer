"""Compile semantic candidates directly into server-owned Owner commands.

This path deliberately does not reconstruct the retired strict observation
union.  Candidate meaning is materialized against the registered fact types,
then server code owns identity, normalization, risk policy and write routing.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from copy import deepcopy
from datetime import timezone
from backend.timeutils import utc_now
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from backend.kernel.runtime.public import (
    MASS_UNIT_GRAMS,
    canonical_decimal_text,
    finite_decimal,
    find_measure_values,
    parse_measure,
    crystal_label_weight_limit_g,
    crystal_prefix,
    crystal_type_of,
    identifier_grammar,
    is_crystal_id,
    text_names_crystal_type,
)
from .compiler_policy import compiler_policy, semantic_preparation

from .business_agent_typed_command_compiler import (
    BusinessAgentCompileError,
    CompiledBatchV1,
    CompiledCandidateV1,
    _compile_payload,
    _source_message_id,
    _digest,
    _enrich_facts_from_formal_context,
    _identity_payload,
    _semantic_business_risks,
    _server_effect_for_payload,
    _server_normalized_observation,
    _source_business_risks,
    _trace_index,
    _validate_field_evidence_paths,
    _validate_visual_identity_evidence,
    VISUAL_IDENTITY_TOKENS,
)
from .business_agent_owner_command_v1 import OwnerCommandV1
from .business_agent_deterministic_context import (
    SERVER_CONTEXT_BINDING_ORIGIN,
)
from .trade_semantic_policy_buyer_order import (
    is_same_unique_formal_customer_representation_conflict,
)
from .business_agent_registry import (
    COMPILED_CANDIDATE_VERSION,
    OWNER_COMMAND_VERSION,
    REVIEW_RISK_DEFINITIONS,
    runtime_fingerprint,
    evidence_field_path,
    get_runtime_record_spec,
    owner_payload_schema_for_record,
    read_materialized_field_value,
    review_risk_human_action_zh,
)
from .semantic_fact_helpers import (
    TARGETED_IDENTITY_BLIND_REGION,
    bind_model_formal_refs,
    has_image_source as _has_image_source,
    normalized_party_identity as _normalized_party_identity,
    party_alias_canonical_map_from_tool_bundle as _party_alias_map_from_bundle,
    normalized_source_identifier as _normalized_source_identifier,
)
from .business_agent_semantic_contract import (
    EFFECT_COVERAGE_AGENT_NAMES,
    SEMANTIC_RUNTIME_VERSION,
    MaterializedSemanticCandidate,
    SemanticCandidateContractError,
    materialize_semantic_batch,
    validate_semantic_candidate_payload,
)
from .business_agent_ledger_identity import (
    INDEPENDENT_TEXT_LEDGER_BASIS,
    LEDGER_RESOLUTION_BASES,
    crystal_id_readings,
    ledger_candidate_trace,
    ledger_from_tool_bundle,
)
from .source_time_policy import apply_message_time, is_message_time_field, source_time_for
from .review_ask_policy import settle_review_risks


@dataclass(frozen=True)
class SemanticCandidateFailure:
    candidate_ref: str
    source_refs: tuple[str, ...]
    category: str
    reason: str
    retryable: bool
    # 哪里不对的中文明细（reason 是原因码，不变）：读单交单时试整理不过，退回模型改用（#3668）。
    detail_zh: str = ""


@dataclass(frozen=True)
class SemanticCompileResult:
    compiled: CompiledBatchV1
    failures: tuple[SemanticCandidateFailure, ...]


def _server_bound_context_trace_refs(
    *,
    candidate: MaterializedSemanticCandidate,
    tool_bundle: dict[str, Any] | None,
) -> tuple[str, ...]:
    """Accept context bindings created by server code, never model-selected refs."""

    output: list[str] = []
    for result in (tool_bundle or {}).get("results") or []:
        if not isinstance(result, dict):
            continue
        if result.get("binding_origin") != SERVER_CONTEXT_BINDING_ORIGIN:
            continue
        if candidate.candidate_ref not in {
            str(item) for item in result.get("candidate_refs") or []
        }:
            continue
        if str(result.get("record_type") or "") != candidate.record_type:
            continue
        if str(result.get("source_ref") or "") not in candidate.source_refs:
            continue
        trace_ref = str(result.get("trace_ref") or "")
        if trace_ref:
            output.append(trace_ref)
    return tuple(dict.fromkeys(output))


UNCERTAINTY_RISK_CODES = {
    "unreadable": "visual_value_unreadable",
    "source_conflict": "source_text_conflict",
    "relation_ambiguous": "formal_relation_ambiguous",
    "relation_multiple": "formal_relation_multiple_matches",
    "party_role_record_type_mismatch": "party_role_record_type_mismatch",
    "missing_source": "source_required_field_missing",
    "missing_item_detail": "missing_item_detail",
    "notes_numeric_fact_not_typed": "source_required_field_missing",
    "other": "source_required_field_missing",
}


def _identity_keys(
    *, agent_name: str, record_type: str, identity: dict[str, Any], source_refs: tuple[str, ...],
) -> tuple[str, str]:
    """``(observation_key, source_key)`` of one compiled identity."""

    observation_key = f"{record_type}:" + _digest({"identity": identity, "source_refs": source_refs})[:32]
    source_key = f"{agent_name}:" + _digest(
        {"record_type": record_type, "identity": identity, "source_refs": source_refs}
    )[:32]
    return observation_key, source_key


def _semantic_idempotency_key(observation_key: str, evidence_hash: str) -> str:
    return "business-agent-semantic-v1:" + _digest(
        {"observation_key": observation_key, "evidence_hash": evidence_hash}
    )


def _identity_slots(
    *,
    spec,
    facts: dict[str, Any],
) -> list[tuple[str, int | None, Any]]:
    slots: list[tuple[str, int | None, Any]] = []
    policy = compiler_policy().semantic
    for field in spec.identity_fields:
        if field == "crystal_type" and spec.record_type in {
            "growth_crystal_prep",
            "growth_daily_log",
        }:
            # Crystal-prep type belongs to the K/L label identity; daily-log
            # type belongs to the complete physical form template. Neither is
            # a standalone printed cell. Asking the visual blind reader to
            # locate one local ``crystal_type`` token manufactures an
            # unreadable result when a clear growth form has only its title
            # partly hidden. Growth semantic inference owns the whole-page
            # material classification; server contracts still require it.
            continue
        header_identity = policy.for_record("is_visual_identity_header_field", spec.record_type)
        customer_header_identity = header_identity is not None and header_identity(
            spec.record_type, field
        )
        if not customer_header_identity and not any(
            token in field.casefold() for token in VISUAL_IDENTITY_TOKENS
        ):
            continue
        if "[]" not in field:
            found, value = read_materialized_field_value(facts, field)
            if found and value not in (None, "", []):
                slots.append((field, None, value))
            continue
        match = re.fullmatch(
            r"(?P<collection>[A-Za-z_][A-Za-z0-9_]*)\[\]\."
            r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)",
            field,
        )
        if match is None:
            continue
        rows = facts.get(match.group("collection"))
        if not isinstance(rows, list):
            continue
        for item_index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            value = row.get(match.group("field"))
            if value not in (None, "", []):
                slots.append((field, item_index, value))
    return slots


def _identity_blind_source(
    *,
    candidate: MaterializedSemanticCandidate,
    source_catalog: dict[str, dict[str, Any]],
    item_index: int | None,
) -> str | None:
    image_sources = {
        source_ref
        for source_ref in candidate.source_refs
        if _has_image_source(source_catalog.get(source_ref, {}))
    }
    if not image_sources:
        return None
    scores = {source_ref: 0 for source_ref in image_sources}
    for evidence in candidate.field_evidence:
        if not isinstance(evidence, dict):
            continue
        source_ref = str(evidence.get("source_ref") or "")
        if (
            source_ref in scores
            and evidence.get("item_index") == item_index
            and evidence.get("region") != TARGETED_IDENTITY_BLIND_REGION
        ):
            scores[source_ref] += 1
    best = max(scores.values(), default=0)
    winners = sorted(
        source_ref for source_ref, score in scores.items() if score == best
    )
    if best > 0 and len(winners) == 1:
        return winners[0]
    if len(image_sources) == 1:
        return next(iter(image_sources))
    return None


def _with_targeted_identity_blind_evidence(
    *,
    spec,
    candidate: MaterializedSemanticCandidate,
    source_catalog: dict[str, dict[str, Any]],
) -> MaterializedSemanticCandidate:
    policy = compiler_policy().semantic
    evidence = [deepcopy(item) for item in candidate.field_evidence]
    existing = {
        (
            str(item.get("field") or ""),
            item.get("item_index"),
        )
        for item in evidence
        if isinstance(item, dict)
    }
    aggregate_fields = policy.for_record("_aggregate_sales_piece_count_fields", spec.record_type)
    aggregate_piece_count_fields = aggregate_fields(
        spec=spec,
        candidate=candidate,
        evidence=evidence,
        existing=existing,
    ) if aggregate_fields is not None else set()
    structural_single_crystal = policy.for_record(
        "_is_structural_single_crystal_sales_quantity", spec.record_type
    )
    for field, item_index, value in _identity_slots(
        spec=spec,
        facts=candidate.facts,
    ):
        # A source row can visibly state one aggregate value for every
        # materialized item (for example, "2 pieces" above two label rows).
        # The aggregate evidence is the authoritative visual target; do not
        # manufacture one additional blind read per child item.
        if (field, item_index) in existing or field in aggregate_piece_count_fields:
            continue
        if structural_single_crystal is not None and structural_single_crystal(
            spec=spec,
            candidate=candidate,
            field=field,
            item_index=item_index,
            value=value,
        ):
            continue
        source_ref = _identity_blind_source(
            candidate=candidate,
            source_catalog=source_catalog,
            item_index=item_index,
        )
        if source_ref is None:
            continue
        evidence.append(
            {
                "source_ref": source_ref,
                "field": field,
                "item_index": item_index,
                "raw_value": None,
                "visible_text": None,
                "page_role": "targeted_identity_blind_read",
                "region": TARGETED_IDENTITY_BLIND_REGION,
                "readability": "partially_readable",
            }
        )
        existing.add((field, item_index))
    return replace(candidate, field_evidence=tuple(evidence))


def _require_targeted_identity_blind_results(
    *,
    candidate: MaterializedSemanticCandidate,
    visual_verification: dict[str, Any] | None,
) -> None:
    if visual_verification is None:
        return
    if candidate.candidate_ref in {
        str(item)
        for item in visual_verification.get("skipped_candidate_refs") or []
    }:
        return
    reads = {
        (
            str(item.get("source_ref") or ""),
            str(item.get("field") or ""),
        )
        for item in visual_verification.get("blind_reads") or []
        if isinstance(item, dict)
    }
    for evidence in candidate.field_evidence:
        if (
            not isinstance(evidence, dict)
            or evidence.get("region") != TARGETED_IDENTITY_BLIND_REGION
        ):
            continue
        source_ref = str(evidence.get("source_ref") or "")
        field = evidence_field_path(evidence)
        if (source_ref, field) not in reads:
            raise BusinessAgentCompileError(
                f"targeted_identity_blind_read_missing:{field}",
                source_refs=(source_ref,),
                retryable=False,
            )


def _noncanonical_crystal_identifier_risks(
    *,
    record_type: str,
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
    source_refs: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Never promote shipment/date/piece labels into formal crystal IDs."""

    if record_type == "growth_crystal_prep":
        rows = payload.get("items") or []
        root_crystal_type = str(payload.get("crystal_type") or "").upper()
        collection = "items"
    elif record_type in {
        "processing_pickup",
        "sales_batch",
        "sales_return_inbound",
    }:
        rows = payload.get("entries") or []
        root_crystal_type = ""
        collection = "entries"
    else:
        return []
    definition = REVIEW_RISK_DEFINITIONS["source_text_conflict"]
    risks: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        item_text = " ".join(
            str(row.get(key) or "")
            for key in ("item_name", "product_name", "crystal_type")
        ).upper()
        crystal_type = root_crystal_type
        if not crystal_type:
            named = [
                rule.code
                for rule in identifier_grammar().crystal_types
                if text_names_crystal_type(item_text, rule.code)
            ]
            crystal_type = named[0] if len(named) == 1 else ""
        expected_prefix = crystal_prefix(crystal_type)
        crystal_id = _normalized_source_identifier(row.get("crystal_id"))
        if (
            expected_prefix is None
            or not crystal_id
            or is_crystal_id(crystal_id, exact=True, crystal_type=crystal_type)
        ):
            continue
        evidence_rows = [
            item
            for item in field_evidence
            if isinstance(item, dict)
            and item.get("field") == f"{collection}[].crystal_id"
            and item.get("item_index") == index
        ]
        affected_sources = tuple(
            dict.fromkeys(
                str(item.get("source_ref") or "")
                for item in evidence_rows
                if str(item.get("source_ref") or "")
            )
        ) or source_refs
        risks.append(
            {
                "code": "source_text_conflict",
                "field": f"{collection}[{index}].crystal_id",
                "source_refs": list(affected_sources),
                    "observed_value": {
                        "source_original": crystal_id,
                        "required_format": f"{expected_prefix}批次-编号",
                    },
                    "formal_context_summary": (
                        f"{crystal_type} 正式晶体号为 {expected_prefix}批次-编号；"
                        f"缺少 {expected_prefix} 前缀的读数、日期或客户外部编号"
                        "服务端不自动补号。"
                ),
                "message_zh": definition["title_zh"],
                "human_action_zh": definition["human_action_zh"],
            }
        )
    return risks


def _growth_crystal_label_contract_risks(
    *,
    record_type: str,
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
    source_refs: tuple[str, ...],
) -> list[dict[str, Any]]:
    if record_type == "growth_crystal_prep":
        rows = payload.get("items") or []
        collection = "items"
        root_crystal_type = str(
            payload.get("crystal_type") or ""
        ).strip().upper()
    elif record_type in {
        "processing_pickup",
        "sales_batch",
        "sales_return_inbound",
    }:
        rows = payload.get("entries") or []
        collection = "entries"
        root_crystal_type = ""
    else:
        return []
    definition = REVIEW_RISK_DEFINITIONS["source_text_conflict"]
    risks: list[dict[str, Any]] = []
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        crystal_id = _normalized_source_identifier(item.get("crystal_id"))
        crystal_type = root_crystal_type or crystal_type_of(crystal_id) or ""
        expected_prefix = crystal_prefix(crystal_type)
        weight_limit = crystal_label_weight_limit_g(
            crystal_type
        )
        label_fields = {
            str(evidence.get("field") or "")
            for evidence in field_evidence
            if isinstance(evidence, dict)
            and evidence.get("item_index") == index
            and evidence.get("scope") == "product_label"
        }
        if (
            record_type in {"sales_batch", "sales_return_inbound"}
            and not {
                f"{collection}[].crystal_id",
                f"{collection}[].weight_g",
            }.issubset(label_fields)
        ):
            continue
        item_sources = tuple(
            dict.fromkeys(
                str(evidence.get("source_ref") or "")
                for evidence in field_evidence
                if isinstance(evidence, dict)
                and evidence.get("item_index") == index
                and str(evidence.get("source_ref") or "")
            )
        ) or source_refs
        if record_type in {"growth_crystal_prep", "processing_pickup"} and (
            expected_prefix is None
            or not crystal_id.startswith(expected_prefix)
            or not is_crystal_id(crystal_id, exact=True, crystal_type=crystal_type)
        ):
            risks.append(
                {
                    "code": "source_text_conflict",
                    "field": f"{collection}[{index}].crystal_id",
                    "source_refs": list(item_sources),
                    "observed_value": {
                        "source_original": crystal_id,
                        "required_format": f"{expected_prefix or '晶系前缀'}批次-编号",
                    },
                    "formal_context_summary": (
                        "晶体标签第一行必须带对应晶系前缀；正式身份只保留"
                        "批次和编号，尾随位置号仅保留为来源证据。"
                    ),
                    "message_zh": definition["title_zh"],
                    "human_action_zh": definition["human_action_zh"],
                }
            )
        weight = item.get("weight_g")
        try:
            numeric_weight = Decimal(str(weight))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if weight_limit is None or numeric_weight <= weight_limit:
            continue
        risks.append(
            {
                "code": "source_text_conflict",
                "field": f"{collection}[{index}].weight_g",
                "source_refs": list(item_sources),
                "observed_value": {
                    "source_weight_g": float(numeric_weight),
                    "maximum_weight_g": float(weight_limit),
                    "crystal_type": crystal_type,
                },
                "formal_context_summary": (
                    f"{crystal_type} 晶体标签第三行重量不得超过 "
                    f"{weight_limit}g；超限必须回看原图，不能自动写入。"
                ),
                "message_zh": definition["title_zh"],
                "human_action_zh": definition["human_action_zh"],
            }
        )
    return risks


def _source_has_image(
    source_catalog: dict[str, dict[str, Any]],
    source_refs: tuple[str, ...],
) -> bool:
    return any(
        bool(
            source_catalog.get(source_ref, {}).get("image_local_path")
            or source_catalog.get(source_ref, {}).get("image_paths")
        )
        for source_ref in source_refs
    )


NOTES_NUMERIC_GUARD_RECORD_TYPES = (
    "platinum_inbound",
    "platinum_outbound_processing",
    "coating_outbound_processing",
)

# 单据文字里的"数值+单位"片段。数值前不能紧跟字母/数字/连字符等编号字符，
# 单位后不能紧跟字母数字，这样 ``A368``、``K30-357``、``NO 0007094`` 不会被
# 当成业务数值。
_NOTES_NUMERIC_FRAGMENT_RE = re.compile(
    r"(?<![0-9A-Za-z_./\-#＃])"
    r"(\d+(?:\.\d+)?)"
    r"\s*"
    r"(千克|公斤|克|kg|KG|Kg|g|G|片|只|个|件|支|块)"
    r"(?![0-9A-Za-z])"
)
# 单位后接时间词说明这是工期而不是单据数量。
_NOTES_NUMERIC_TIME_SUFFIXES = (
    "工作日",
    "星期",
    "小时",
    "月",
    "年",
    "日",
    "周",
    "天",
)
# 序号词后的数值是位置而不是数量。
_NOTES_NUMERIC_ORDINAL_PREFIXES = ("第",)
_NOTES_SEGMENT_SPLIT_RE = re.compile(r"[；;。\n]+")
# 这些键是标识、日期或版本，不是单据数值，不能用来闭合 notes 里的数字。
# 类型化标识列：命中值所在的文字段落若点名了已登记的行，该数值属于行级冲突
# 机制，不是"文字里多出来的事实"。
_NOTES_NUMERIC_KEY_BLOCKED_NAMES = frozenset(
    {
        "record_type",
        "event_type",
        "schema_version",
        "version",
        # 证据与上下文信封不是本单据的类型化事实，不能用来闭合 notes 数值。
        "formal_context",
        "field_evidence",
        "evidence",
        "source_refs",
        "source_message_ids",
        "source_catalog",
        "deterministic_normalizations",
        "correction_trace",
    }
)

_NOTES_IDENTIFIER_KEY_NAMES = frozenset({"item_code", "crystal_id", "code"})
_NOTES_IDENTIFIER_TOKEN_RE = re.compile(r"(?:[A-Za-z]{1,3}\d{1,6}(?:-\d{1,6})?|\d{1,6}#)")
# 重量单位归一到克；其余单位按件数口径逐字比较。




def _notes_typed_identifiers(payload: dict[str, Any]) -> set[str]:
    identifiers: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                name = str(key or "").lower()
                if name in _NOTES_NUMERIC_KEY_BLOCKED_NAMES:
                    continue
                if (
                    isinstance(value, str)
                    and (name in _NOTES_IDENTIFIER_KEY_NAMES or name.endswith("_code"))
                    and _NOTES_IDENTIFIER_TOKEN_RE.fullmatch(value.strip())
                ):
                    identifiers.add(value.strip().casefold())
                if name == "item_codes" and isinstance(value, list):
                    identifiers.update(item.strip().casefold() for item in value
                        if isinstance(item, str) and _NOTES_IDENTIFIER_TOKEN_RE.fullmatch(item.strip()))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return identifiers


def _notes_decimal(value: Any) -> Decimal | None:
    return finite_decimal(value)






def _notes_unit_symbol(unit: Any) -> str | None:
    """单位归一：复用语义层已有的单位别名表，本文件不另写词表。"""

    text = str(unit or "").strip()
    if not text:
        return None
    return compiler_policy().services.unit_code(text) or text


def _notes_unit_dimension(symbol: str | None) -> str:
    if symbol is None:
        return "other"
    return "weight" if symbol in MASS_UNIT_GRAMS else "count"


def _notes_field_dimension(key: Any) -> str:
    """字段用途：重量口径、件数口径，或两者都不是。

    两者都不是的数字（工期天数之类）不承担单据文字里"数值+单位"的闭合。
    """

    lowered = str(key or "").lower()
    if "weight" in lowered or lowered.endswith(("_g", "_kg")):
        return "weight"
    if (
        "quantity" in lowered
        or lowered.endswith(("_count", "_qty"))
        or lowered in {"count", "pieces", "qty"}
    ):
        return "count"
    return "other"


def _notes_field_grams(key: Any, number: Decimal) -> Decimal:
    unit = "kg" if str(key or "").lower().endswith("_kg") else "g"
    return parse_measure(f"{number}{unit}", target_unit="g")






@dataclass(frozen=True)
class _NotesNumericFragment:
    fragment: str
    value: Decimal
    unit: str
    segment: str
    dimension: str
    unit_symbol: str | None
    normalized: Decimal
    # 片段与所属段落在原文里的字符区间：按"哪一次数字出现"精确定位，
    # 同一数值的其它出现不能被同一段声明连带豁免。
    start: int = 0
    end: int = 0
    segment_start: int = 0


def _notes_segment_spans(source: str) -> list[tuple[int, int, str]]:
    """段落及其在原文里的字符区间，用来按数值位置定位所属段落。

    区间对齐到 strip 后的文字（跳过前后空白），这样段落内偏移与去空白
    定位共用同一坐标；分界符旁的排版空白不影响片段定位。
    """

    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for match in _NOTES_SEGMENT_SPLIT_RE.finditer(source):
        text = source[cursor:match.start()].strip()
        if text:
            start = source.index(text, cursor, match.start())
            spans.append((start, start + len(text), text))
        cursor = match.end()
    text = source[cursor:].strip()
    if text:
        start = source.index(text, cursor)
        spans.append((start, start + len(text), text))
    return spans


def _notes_numeric_fragments(text: Any) -> list[_NotesNumericFragment]:
    source = str(text or "")
    if not source:
        return []
    spans = _notes_segment_spans(source)
    found: list[_NotesNumericFragment] = []
    for match in _NOTES_NUMERIC_FRAGMENT_RE.finditer(source):
        digits = match.group(1)
        if source[match.end():].startswith(_NOTES_NUMERIC_TIME_SUFFIXES):
            continue
        if source[: match.start()].endswith(_NOTES_NUMERIC_ORDINAL_PREFIXES):
            continue
        integer_part = digits.split(".")[0]
        if len(integer_part) > 1 and integer_part.startswith("0"):
            # ``NO 0007094`` 之类补零编号不是业务数值。
            continue
        value = _notes_decimal(digits)
        if value is None:
            continue
        segment_start, _segment_end, segment = next(
            (
                (start, end, item)
                for start, end, item in spans
                if start <= match.start() < end
            ),
            (0, len(source), source.strip()),
        )
        unit_symbol = _notes_unit_symbol(match.group(2))
        dimension = _notes_unit_dimension(unit_symbol)
        found.append(
            _NotesNumericFragment(
                fragment=match.group(0),
                value=finite_decimal(canonical_decimal_text(value, notation="normalized", signed_zero=True)),
                unit=match.group(2),
                segment=segment,
                dimension=dimension,
                unit_symbol="g" if dimension == "weight" else unit_symbol,
                normalized=(
                    parse_measure(match.group(0), target_unit="g")
                    if dimension == "weight"
                    else value
                ),
                start=match.start(),
                end=match.end(),
                segment_start=segment_start,
            )
        )
    return found




def _notes_squash(text: Any) -> str:
    """空白无关定位：单据换行与声明片段里的空白不改变具体内容。"""

    return "".join(str(text or "").split())


@dataclass(frozen=True)
class _NotesNonBusinessDeclaration:
    """一条经验证、绑定当前 candidate+source 的 non_business 片段声明。"""

    effect_ref: str
    source_ref: str
    description: str
    reason: str
    description_squashed: str
    item_ref: str | None
    observed_numbers: tuple[Decimal, ...]


def _notes_non_business_declarations(
    effect_coverage: tuple[dict[str, Any], ...],
    *,
    candidate_ref: str,
    source_refs: tuple[str, ...],
) -> tuple[_NotesNonBusinessDeclaration, ...]:
    """effect_coverage 默认只是审计声明，只有结构完整的行才取得排除权。

    non_business 行必须点名当前 candidate、该 candidate 的某个 source、
    非空 reason、明确的 notes 字段和可定位的具体片段，才能解释 notes 里
    某次数字出现为何不是业务事实；未绑定、错来源、缺理由的行保持纯审计。
    """

    allowed_sources = frozenset(source_refs)
    declarations: list[_NotesNonBusinessDeclaration] = []
    seen: set[str] = set()
    for effect in effect_coverage:
        if not isinstance(effect, dict):
            continue
        if str(effect.get("disposition") or "") != "non_business":
            continue
        if str(effect.get("candidate_ref") or "").strip() != candidate_ref:
            continue
        source_ref = str(effect.get("source_ref") or "").strip()
        if source_ref not in allowed_sources:
            continue
        if not str(effect.get("reason") or "").strip():
            continue
        if str(effect.get("field") or "").strip() != "notes":
            continue
        description = str(effect.get("visible_text") or "").strip()
        description_squashed = _notes_squash(description)
        if not description_squashed:
            continue
        effect_ref = str(effect.get("effect_ref") or "").strip()
        if effect_ref in seen:
            continue
        seen.add(effect_ref)
        declarations.append(
            _NotesNonBusinessDeclaration(
                effect_ref=effect_ref,
                source_ref=source_ref,
                description=description,
                reason=str(effect.get("reason") or "").strip(),
                description_squashed=description_squashed,
                item_ref=str(effect.get("item_ref") or "").strip() or None,
                observed_numbers=tuple(number for value in effect.get("observed_numbers") or []
                                       if (number := _notes_decimal(value)) is not None),
            )
        )
    return tuple(declarations)


def _notes_fragment_non_business_declaration(
    fragment: _NotesNumericFragment,
    declarations: tuple[_NotesNonBusinessDeclaration, ...],
) -> _NotesNonBusinessDeclaration | None:
    """声明片段包住这次数字出现，且不是只报裸数字，才算命中。

    匹配以结构为准：description 必须能在该段落原文里定位到一个区间，且
    本次数字出现落在区间内。只写"1kg"这类裸数字的声明无法定位到具体
    出现，不得豁免同一数值的任何一次出现。
    """

    if not declarations:
        return None
    fragment_squashed = _notes_squash(fragment.fragment)
    segment = fragment.segment
    squashed_chars: list[str] = []
    raw_positions: list[int] = []
    for index, character in enumerate(segment):
        if character.isspace():
            continue
        squashed_chars.append(character)
        raw_positions.append(index)
    segment_squashed = "".join(squashed_chars)
    if not segment_squashed:
        return None
    fragment_start = fragment.start - fragment.segment_start
    fragment_end = fragment.end - fragment.segment_start
    squashed_start = bisect_left(raw_positions, fragment_start)
    squashed_end = bisect_left(raw_positions, fragment_end)
    if squashed_start >= squashed_end:
        return None
    for declaration in declarations:
        description = declaration.description_squashed
        if description == fragment_squashed:
            # 裸数字不是可定位的具体片段：它分不清同一数值的不同出现。
            continue
        cursor = segment_squashed.find(description)
        while cursor != -1:
            if cursor <= squashed_start and squashed_end <= cursor + len(
                description
            ):
                return declaration
            cursor = segment_squashed.find(description, cursor + 1)
    return None


def _notes_untyped_zh(fragment: Any) -> str:
    return (f"备注里“{fragment.segment}”中的数“{fragment.fragment}”没有落到任何栏目：是本单的数就填进它该在的栏目，"
            "原件说不清就改成 review 问清楚，不是本单业务的数就从备注里拿掉")


def _notes_numeric_fact_uncertainties(
    *,
    candidate: MaterializedSemanticCandidate,
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
    declared_uncertainties: tuple[dict[str, Any], ...] = (),
    non_business_declarations: tuple[_NotesNonBusinessDeclaration, ...] = (),
    exclusion_audit: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Reject untyped numeric observations without interpreting their prose.

    A source-bound literal must agree with a typed field on that source and
    row. A model role, an equal number on another row, or words in notes/detail
    cannot create or exempt a fact. Notes-only omissions are technical contract
    failures; they do not manufacture a new business question.
    """
    if candidate.record_type not in NOTES_NUMERIC_GUARD_RECORD_TYPES:
        return candidate.uncertainties
    def declared_non_business(fragment, source_ref=None, item_ref=None):
        for declaration in non_business_declarations:
            if source_ref is not None and declaration.source_ref != source_ref:
                continue
            if (source_ref is not None and declaration.item_ref != item_ref) or fragment.value not in declaration.observed_numbers:
                continue
            source_rows = [row for row in field_evidence if row.get("source_ref") == declaration.source_ref
                           and row.get("field") == "notes" and row.get("readability") == "readable"
                           and (row.get("item_ref") or None) == declaration.item_ref]
            if not any(declaration.description_squashed in _notes_squash(row.get("visible_text") or row.get("raw_value") or row.get("raw_text")) for row in source_rows):
                continue
            if _notes_fragment_non_business_declaration(fragment, (declaration,)) is None:
                continue
            # A declaration cannot hide a visible value already bound to a
            # real business field, including a conflicting actual read.
            if any(row.get("source_ref") == declaration.source_ref
                   and row.get("field") not in {"notes", ""}
                   and not str(row.get("field") or "").endswith(".notes")
                   and row.get("readability") == "readable"
                   and (row.get("item_ref") or None) == declaration.item_ref
                   and fragment.value in {Decimal(token) for token in re.findall(r"(?<![A-Za-z0-9.])[0-9]+(?:\.[0-9]+)?(?![0-9.])", str(row.get("visible_text") or row.get("raw_value") or row.get("raw_text") or ""))}
                   for row in field_evidence):
                continue
            if exclusion_audit is not None:
                exclusion_audit.append({"basis": "source_bound_non_business_literal", "source_ref": declaration.source_ref,
                                        "field": "notes", "item_ref": declaration.item_ref,
                                        "effect_ref": declaration.effect_ref, "visible_text": declaration.description})
            return True
        return False

    def declared_context(fragment, source_ref=None, item_ref=None):
        for observation in field_evidence:
            if observation.get("value_role") not in {"historical_comparison", "input_material_context"} or observation.get("scope") not in {"field", "line"}:
                continue
            if source_ref is not None and observation.get("source_ref") != source_ref:
                continue
            if observation.get("source_ref") not in candidate.source_refs:
                continue
            observed_ref = observation.get("item_ref") or None
            if source_ref is None:
                named_ids = {token.casefold() for token in _NOTES_IDENTIFIER_TOKEN_RE.findall(fragment.segment)}
                path = str(observation.get("field") or "")
                index = observation.get("item_index")
                rows = candidate.facts.get(path.split("[", 1)[0]) or []
                if "[]" in path:
                    if not isinstance(index, int) or not 0 <= index < len(rows) or not named_ids or not named_ids <= _notes_typed_identifiers(rows[index]):
                        continue
                elif named_ids:
                    continue
            if source_ref is not None and observed_ref != item_ref:
                # A whole-document note must literally identify the same row;
                # an equal number elsewhere never establishes that binding.
                path = str(observation.get("field") or "")
                collection = path.split("[", 1)[0]
                index = observation.get("item_index")
                rows = candidate.facts.get(collection) or []
                if item_ref is not None or not isinstance(index, int) or not 0 <= index < len(rows):
                    continue
                ids = _notes_typed_identifiers(rows[index])
                if not ids or not any(identity in fragment.segment.casefold() for identity in ids):
                    continue
            if observation.get("readability") != "readable" or fragment.value not in {_notes_decimal(value) for value in observation.get("observed_numbers") or []}:
                continue
            literal = str(observation.get("visible_text") or observation.get("raw_value") or observation.get("raw_text") or "")
            if fragment.fragment not in literal:
                continue
            path = str(observation.get("field") or "")
            index = observation.get("item_index")
            if "[]" in path:
                if not isinstance(index, int):
                    continue
                path = path.replace("[]", f"[{index}]", 1)
            found, actual = read_materialized_field_value(candidate.facts, path)
            if not found or _notes_decimal(actual) is None:
                continue
            # Keep every genuinely actual source contradiction. The context
            # label cannot remove a different real observation of this cell.
            if any(row.get("source_ref") == observation.get("source_ref")
                   and row.get("field") == observation.get("field") and row.get("item_index") == index
                   and row.get("value_role") in {None, "actual"}
                   and fragment.fragment in str(row.get("visible_text") or row.get("raw_value") or "")
                   for row in field_evidence):
                continue
            return True
        return False

    def bound_number(fragment, *, source_ref=None, item_index=None, item_ref=None):
        named_ids = {token.casefold() for token in _NOTES_IDENTIFIER_TOKEN_RE.findall(fragment.segment)}
        for evidence in field_evidence:
            if evidence.get("readability") != "readable" or evidence.get("source_ref") not in candidate.source_refs:
                continue
            if source_ref is not None and evidence.get("source_ref") != source_ref:
                continue
            path = str(evidence.get("field") or "")
            if path == "notes" or path.endswith(".notes"):
                continue
            index = evidence.get("item_index")
            if item_index is not None and index != item_index:
                continue
            if item_ref is not None and evidence.get("item_ref") != item_ref:
                continue
            if "[]" in path:
                if not isinstance(index, int):
                    continue
                collection = path.split("[", 1)[0]
                rows = candidate.facts.get(collection) or []
                if not 0 <= index < len(rows):
                    continue
                row_ids = _notes_typed_identifiers(rows[index])
                if named_ids and not named_ids <= row_ids:
                    continue
                if not named_ids and item_index is None and item_ref is None:
                    # A naked root number has no row identity. Only a full
                    # same-source literal note binding may locate this row.
                    if not any(note.get("field") == "notes" and note.get("source_ref") == evidence.get("source_ref")
                               and note.get("item_index") == index and note.get("readability") == "readable"
                               and _notes_squash(fragment.segment) in _notes_squash(note.get("visible_text") or note.get("raw_value") or note.get("raw_text"))
                               for note in field_evidence):
                        continue
                path = path.replace("[]", f"[{index}]", 1)
            elif named_ids:
                continue  # A row-named value cannot bind to a root total.
            found, value = read_materialized_field_value(candidate.facts, path)
            number = _notes_decimal(value) if found else None
            if number is None or _notes_field_dimension(path) != fragment.dimension:
                continue
            normalized = _notes_field_grams(path, number) if fragment.dimension == "weight" else number
            literal = str(evidence.get("visible_text") or evidence.get("raw_value") or evidence.get("raw_text") or "")
            observed = find_measure_values(literal, target_unit=("g" if fragment.dimension == "weight" else "count"))
            # Bare evidence values are already in their receiving field's unit.
            if fragment.dimension == "weight" and path.lower().endswith("_kg"):
                observed = find_measure_values(literal, target_unit="kg")
                observed = tuple(_notes_field_grams(path, value) for value in observed)
            if normalized == fragment.normalized and normalized in observed:
                return True
        return False

    def declared_pending(fragment, *, source_ref=None, item_index=None, item_ref=None):
        from .business_agent_registry import is_owner_answerable_review_field
        # 只保留本轮仍未解决的同一条结构化问题；detail 不赋予排除权。
        for uncertainty in declared_uncertainties:
            if uncertainty not in candidate.uncertainties:
                continue
            path = str(uncertainty.get("field") or "")
            refs = set(uncertainty.get("source_refs") or ())
            if not refs or not refs <= set(candidate.source_refs) or (source_ref is not None and source_ref not in refs):
                continue
            if fragment.value not in {_notes_decimal(value) for value in uncertainty.get("observed_numbers") or []}:
                continue
            if _notes_field_dimension(path) != fragment.dimension or not is_owner_answerable_review_field(
                    record_type=candidate.record_type, owner_payload=payload, field_path=path):
                continue
            for evidence in field_evidence:
                if evidence.get("source_ref") not in refs or (source_ref is not None and evidence.get("source_ref") != source_ref):
                    continue
                if evidence_field_path(evidence) != path or evidence.get("readability") not in {"readable", "partially_readable"}:
                    continue
                if item_index is not None and evidence.get("item_index") != item_index:
                    continue
                if item_ref is not None and evidence.get("item_ref") != item_ref:
                    continue
                literal = str(evidence.get("visible_text") or evidence.get("raw_value") or "")
                if fragment.fragment not in literal:
                    continue
                named_ids = {token.casefold() for token in _NOTES_IDENTIFIER_TOKEN_RE.findall(fragment.segment)}
                if "[" in path:
                    index = evidence.get("item_index")
                    rows = candidate.facts.get(path.split("[", 1)[0]) or []
                    if not isinstance(index, int) or not 0 <= index < len(rows):
                        continue
                    if named_ids and not named_ids <= _notes_typed_identifiers(rows[index]):
                        continue
                    if source_ref is None and not named_ids and not any(
                            note.get("field") == "notes" and note.get("source_ref") == evidence.get("source_ref")
                            and note.get("item_index") == index
                            and _notes_squash(fragment.segment) in _notes_squash(note.get("visible_text") or note.get("raw_value"))
                            for note in field_evidence):
                        continue
                elif named_ids:
                    continue
                return True
        return False

    for fragment in _notes_numeric_fragments(payload.get("notes")):
        if not bound_number(fragment) and not declared_non_business(fragment) and not declared_context(fragment) and not declared_pending(fragment):
            raise BusinessAgentCompileError(
                "semantic_notes_fact_untyped:" + candidate.record_type,
                source_refs=candidate.source_refs, retryable=True,
                detail_zh=_notes_untyped_zh(fragment),
            )
    for row in field_evidence:
        if not isinstance(row, dict) or row.get("field") != "notes" or row.get("readability") != "readable":
            continue
        text = row.get("visible_text") or row.get("raw_value") or row.get("raw_text")
        for fragment in _notes_numeric_fragments(text):
            if not bound_number(fragment, source_ref=row.get("source_ref"), item_index=row.get("item_index"), item_ref=row.get("item_ref")) and not declared_non_business(fragment, row.get("source_ref"), row.get("item_ref")) and not declared_context(fragment, row.get("source_ref"), row.get("item_ref")) and not declared_pending(fragment, source_ref=row.get("source_ref"), item_index=row.get("item_index"), item_ref=row.get("item_ref")):
                raise BusinessAgentCompileError(
                    "semantic_notes_fact_untyped:" + candidate.record_type,
                    source_refs=(str(row.get("source_ref") or ""),), retryable=True,
                    detail_zh=_notes_untyped_zh(fragment),
                )
    return candidate.uncertainties


def _uncertainty_risks(
    *,
    candidate: MaterializedSemanticCandidate,
    source_catalog: dict[str, dict[str, Any]],
    allowed_risks: tuple[str, ...],
    agent_name: str | None = None,
) -> list[dict[str, Any]]:
    risks: list[dict[str, Any]] = []
    for item in candidate.uncertainties:
        kind = str(item.get("kind") or "other")
        code = UNCERTAINTY_RISK_CODES.get(
            kind,
            "source_required_field_missing",
        )
        if kind == "unreadable" and not _source_has_image(
            source_catalog,
            candidate.source_refs,
        ):
            code = "source_required_field_missing"
        if code not in allowed_risks:
            raise BusinessAgentCompileError(
                f"semantic_uncertainty_risk_not_allowed:{candidate.record_type}:{code}",
                source_refs=candidate.source_refs,
                retryable=False,
            )
        definition = REVIEW_RISK_DEFINITIONS[code]
        source_refs = tuple(
            sorted(
                set(
                    str(value)
                    for value in item.get("source_refs") or candidate.source_refs
                    if str(value)
                )
            )
        )
        field = str(item.get("field") or "") or None
        if (
            candidate.record_type == "growth_crystal_prep"
            and code == "source_required_field_missing"
            and field in {"items[].crystal_id", "items[].weight_g"}
            and candidate.facts.get("items") == []
        ):
            # No item exists to edit yet. Review must collect the complete
            # registered collection, then let the inventory Owner validate it.
            field = "items"
        observed_value = deepcopy(item.get("observed_value"))
        message_zh = definition["title_zh"]
        if (
            code == "formal_relation_multiple_matches"
            and isinstance(observed_value, dict)
        ):
            identifier_label = compiler_policy().semantic.relation_identifier_label_zh(
                observed_value.get("identifier")
            )
            match_count = len(observed_value.get("matches") or [])
            prefix = f"{identifier_label} " if identifier_label else "正式标识 "
            message_zh = f"{prefix}命中 {match_count} 条记录"
        if (
            code == "party_role_record_type_mismatch"
            and isinstance(observed_value, dict)
        ):
            message_zh = (
                f"“{observed_value.get('raw_text')}”是正式主体"
                f"“{observed_value.get('party_label')}”"
                f"（身份：{'、'.join(str(item) for item in observed_value.get('identities') or [])}），"
                "按收货方判型应为 "
                f"{'、'.join(str(item) for item in observed_value.get('expected_record_types') or [])}"
            )
        risks.append(
            {
                "code": code,
                "field": field,
                "source_refs": list(source_refs),
                "observed_value": observed_value,
                "formal_context_summary": str(item.get("detail") or ""),
                "message_zh": message_zh,
                "human_action_zh": review_risk_human_action_zh(
                    code, agent_name=agent_name
                ),
            }
        )
    return risks


def _visual_risks_for_candidate(
    *,
    candidate: MaterializedSemanticCandidate,
    visual_verification: dict[str, Any] | None,
    allowed_risks: tuple[str, ...],
    source_catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for raw in (visual_verification or {}).get("risks") or []:
        risk = deepcopy(raw)
        # A persisted photograph-only count assertion is inapplicable to a
        # newly source-attested independent typed image. Other unreadable
        # fields stay blocking; zero labels alone never classifies an image.
        observed = risk.get("observed_value")
        if (risk.get("code") == "visual_value_conflict"
                and str(risk.get("field") or "").endswith(".item_code")
                and isinstance(observed, dict)):
            from .business_agent_visual_verifier import _values_equal
            readings = [observed.get("primary"), observed.get("blind")]
            if observed.get("reread") not in (None, ""):
                readings.append(observed["reread"])
            if all(value not in (None, "") for value in readings) and all(
                _values_equal(readings[0], value, field="item_code") for value in readings[1:]
            ):
                continue
        label_sources = risk.get("source_refs") or []
        if (risk.get("field") == "entries[]" and risk.get("code") == "visual_value_unreadable"
                and isinstance(observed, dict) and {"visible_label_count", "returned_label_count", "complete"}.issubset(observed)
                and label_sources and all((source_catalog.get(ref) or {}).get("source_form") == "typed_image" for ref in label_sources)):
            continue
        if (
            isinstance(risk.get("deterministic_resolution"), dict)
            and risk["deterministic_resolution"].get("basis")
            in LEDGER_RESOLUTION_BASES
        ):
            continue
        risk_candidate_ref = str(risk.get("candidate_ref") or "")
        if (
            risk_candidate_ref
            and risk_candidate_ref != candidate.candidate_ref
        ):
            continue
        risk_sources = {
            str(item) for item in risk.get("source_refs") or [] if str(item)
        }
        if not risk_sources.intersection(candidate.source_refs):
            continue
        code = str(risk.get("code") or "")
        if code not in allowed_risks:
            raise BusinessAgentCompileError(
                "semantic_visual_risk_not_allowed:"
                f"{candidate.record_type}:{code}",
                source_refs=candidate.source_refs,
                retryable=False,
            )
        output.append(risk)
    return output


def _visual_risks_after_unique_formal_customer(
    *,
    party_alias_canonical_map: dict[str, int] | None = None,
    candidate: MaterializedSemanticCandidate,
    payload: dict[str, Any],
    formal_context: list[dict[str, Any]],
    risks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Close only an unreadable customer field proven by formal context.

    A shipment can show our own logo while naming the customer only as the
    recipient.  Sol correctly reports that no labelled customer field exists;
    one unique formal recipient relation can close that absence.  A readable
    conflicting customer remains Review and is never suppressed here.
    """

    if candidate.record_type not in {"sales_batch", "customer_order"}:
        return risks
    policy = compiler_policy().semantic
    matched = policy.matched_unique_formal_customer(
        payload=payload,
        formal_context=formal_context,
        require_name_match=True,
        party_alias_canonical_map=party_alias_canonical_map,
    )
    if matched is None:
        return risks
    formal_name, formal_party_id = matched
    closed_visual_fields = policy.unique_formal_relation_closed_fields(
        record_type=str(candidate.record_type or ""),
        payload=payload,
        formal_context=formal_context,
        require_name_match=True,
    )
    if closed_visual_fields is None:
        return risks
    # 客户已由正式主数据唯一闭合时，收件人只是物流信息，读值分歧不挡入库。
    closed_visual_fields = closed_visual_fields | {"recipient_name"}
    output: list[dict[str, Any]] = []
    for risk in risks:
        code = str(risk.get("code") or "")
        field = str(risk.get("field") or "")
        same_formal_customer_representation = (
            is_same_unique_formal_customer_representation_conflict(
                formal_context=formal_context,
                formal_name=formal_name,
                formal_party_id=formal_party_id,
                risk=risk,
            )
        )
        if (
            code in {"visual_value_unreadable", "visual_value_conflict"}
            and field in closed_visual_fields
            and (
                field != "customer_name"
                or code == "visual_value_unreadable"
                or same_formal_customer_representation
            )
        ):
            continue
        output.append(risk)
    return output


def _deduplicate_risks(
    risks: list[dict[str, Any]],
) -> tuple[dict[str, Any], ...]:
    output: list[dict[str, Any]] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for risk in risks:
        key = (
            str(risk.get("code") or ""),
            str(risk.get("field") or ""),
            tuple(sorted(str(item) for item in risk.get("source_refs") or [])),
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(risk)
    return tuple(output)


def _compile_one_candidate(
    *,
    agent_name: str,
    business_date: str,
    candidate: MaterializedSemanticCandidate,
    source_catalog: dict[str, dict[str, Any]],
    source_coverage: dict[str, dict[str, Any]],
    tool_bundle: dict[str, Any] | None,
    visual_verification: dict[str, Any] | None,
    effect_coverage: tuple[dict[str, Any], ...] = (),
    context_source_refs: frozenset[str] = frozenset(),
    operation_at=None,
    require_visual_identity_evidence: bool = True,
) -> CompiledCandidateV1:
    policy = compiler_policy().semantic
    party_alias_canonical_map = _party_alias_map_from_bundle(tool_bundle)
    # 模型自己提出的不确定性在后续策略里会被逐条闭合；notes 数值守门要看的是
    # 原始清单，才能判断某个数字是不是已经由冲突机制拥有。
    declared_uncertainties = tuple(
        deepcopy(item) for item in candidate.uncertainties
    )
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=agent_name,
    )
    if spec is None:
        raise BusinessAgentCompileError(
            f"semantic_record_type_not_registered:{candidate.record_type}",
            source_refs=candidate.source_refs,
            retryable=False,
        )
    if require_visual_identity_evidence:
        candidate = _with_targeted_identity_blind_evidence(
            spec=spec,
            candidate=candidate,
            source_catalog=source_catalog,
        )
        _require_targeted_identity_blind_results(
            candidate=candidate,
            visual_verification=visual_verification,
        )
    source_bound_evidence = [deepcopy(item) for item in candidate.field_evidence]
    for item in source_bound_evidence:
        item["source_field"] = evidence_field_path(item)
        item["source_candidate_ref"] = candidate.candidate_ref
    raw = _server_normalized_observation(
        {
            "record_type": candidate.record_type,
            "source_refs": list(candidate.source_refs),
            "facts": deepcopy(candidate.facts),
            "field_evidence": source_bound_evidence,
            "tool_trace_refs": list(candidate.context_trace_refs),
        },
        source_catalog=source_catalog,
    )
    normalized_record_type = str(raw["record_type"])
    if normalized_record_type != candidate.record_type:
        normalized_spec = get_runtime_record_spec(
            normalized_record_type,
            agent_name=agent_name,
        )
        if normalized_spec is None:
            raise BusinessAgentCompileError(
                f"semantic_normalized_record_type_invalid:{normalized_record_type}",
                source_refs=candidate.source_refs,
                retryable=False,
            )
        spec = normalized_spec
    source_refs = tuple(
        sorted(set(str(item) for item in raw.get("source_refs") or []))
    )
    out_of_scope = sorted(set(source_refs) - set(source_catalog))
    if not source_refs or out_of_scope:
        raise BusinessAgentCompileError(
            "semantic_candidate_source_scope_invalid",
            source_refs=out_of_scope or source_refs,
            retryable=False,
        )
    trace_index = _trace_index(tool_bundle)
    tool_trace_refs = tuple(
        sorted(set(str(item) for item in raw.get("tool_trace_refs") or []))
    )
    unknown_traces = sorted(set(tool_trace_refs) - set(trace_index))
    if unknown_traces:
        raise BusinessAgentCompileError(
            f"semantic_unknown_tool_trace:{','.join(unknown_traces)}",
            source_refs=source_refs,
            retryable=False,
        )
    if require_visual_identity_evidence:
        _validate_visual_identity_evidence(
            spec=spec,
            raw_observation=raw,
            source_refs=source_refs,
            source_catalog=source_catalog,
        )
    _validate_field_evidence_paths(
        raw_observation=raw,
        source_refs=source_refs,
    )
    formal_context = [trace_index[item] for item in tool_trace_refs]
    # 低风险工序只按员工纯文字纠号；图片/OCR 工序号不接受台账改写。
    spec_only = compiler_policy().spec_only
    if not spec_only and spec.compiler_key in policy.PROCESSING_COMPILER_KEYS and not (
        spec.compiler_key == "processing_tasks"
        and any(
            _has_image_source(source_catalog.get(ref) or {})
            for ref in source_refs
        )
    ):
        ledger_trace = ledger_candidate_trace(
            ledger_from_tool_bundle(tool_bundle),
            record_type=spec.record_type,
            readings=crystal_id_readings(
                raw["facts"], raw.get("field_evidence")
            ),
        )
        if ledger_trace is not None:
            formal_context.append(ledger_trace)
    facts = deepcopy(raw["facts"])
    # 模型从主数据候选里选定的正式对象先落到同一行的编号字段：后面按上下文补默认值、编草稿都不再覆盖它，
    # 负责方按编号核对，不再按名称另认。
    formal_bound, formal_ref_uncertainties = bind_model_formal_refs(
        facts, candidate.formal_refs, tool_bundle=tool_bundle,
        owner_schema=owner_payload_schema_for_record(spec.record_type), source_refs=source_refs,
        formal_context=formal_context,
    )
    if formal_ref_uncertainties:
        candidate = replace(candidate, uncertainties=(*candidate.uncertainties, *formal_ref_uncertainties))
    # 通用时间口径：来源规则说“消息时间为准”时，发生日期一律取消息日期，没写的也按消息时间补。
    # 同一窗的上下文记录仍是证据，只让本候选承载业务的来源决定主件和发生时间。
    fact_refs = tuple(ref for ref in source_refs if ref not in context_source_refs)
    primary_ref = None
    if spec.effect == "write" and fact_refs and fact_refs != source_refs:
        primary_ref = min(fact_refs, key=lambda ref: str(source_catalog[ref].get("occurred_at") or "9999"))
    source_time = None if spec_only else source_time_for(policy.source_time_rules, (primary_ref,) if primary_ref else source_refs, source_catalog)
    message_time_references = apply_message_time(facts, source_time) if source_time else []
    if source_time is not None:
        operation_at = source_time.message_at
    _enrich_facts_from_formal_context(
        spec=spec,
        facts=facts,
        formal_context=formal_context,
        party_alias_canonical_map=party_alias_canonical_map,
    )
    from backend.kernel.runtime.public import document_catalog
    from .business_agent_existing_document_match import PROCESSOR_INPUT_CONTEXT_KEY, resolve_processor_input_roles
    rule = document_catalog().existing_document_catalog().rule_for(spec.record_type)
    resolved_input_fields = ()
    if rule is not None and rule.processor_carryover is not None:
        resolved_input_fields = resolve_processor_input_roles(rule=rule, payload=facts,
            context=((tool_bundle or {}).get(PROCESSOR_INPUT_CONTEXT_KEY) or {}).get(candidate.candidate_ref))
        candidate = replace(candidate, facts=deepcopy(facts), uncertainties=tuple(row for row in candidate.uncertainties
            if row.get("field") not in resolved_input_fields or row.get("kind") != "relation_ambiguous"))
    if (project_relation := policy.for_record("project_sales_evidence_relation", candidate.record_type)) is not None:
        candidate = project_relation(
            candidate=candidate, facts=facts, formal_context=formal_context,
        )
    record_type = spec.record_type
    identity = _identity_payload(
        spec,
        facts=facts,
        source_refs=source_refs,
        canonical_numbers=True,
    )
    observation_key, source_key = _identity_keys(
        agent_name=agent_name, record_type=record_type, identity=identity, source_refs=source_refs,
    )
    spelled_identity = _identity_payload(spec, facts=facts, source_refs=source_refs)
    legacy_keys = (
        _identity_keys(
            agent_name=agent_name, record_type=record_type, identity=spelled_identity, source_refs=source_refs,
        )
        # ``35 == 35.0`` in Python, so compare the serialized identities.
        if _digest(spelled_identity) != _digest(identity)
        else None
    )
    field_evidence = [
        deepcopy(item)
        for item in raw.get("field_evidence") or []
        if isinstance(item, dict)
    ]
    from .business_agent_registry import declared_answerable_uncertainty_fields
    unconfirmed_fields = declared_answerable_uncertainty_fields(record_type=record_type, owner_payload=facts,
        source_refs=source_refs, uncertainties=candidate.uncertainties, field_evidence=field_evidence, agent_name=agent_name)
    payload = _compile_payload(
        unconfirmed_fields=unconfirmed_fields,
        spec=spec,
        facts=facts,
        business_date=business_date,
        operation_at=operation_at,
        source_refs=source_refs,
        source_catalog=source_catalog,
        formal_context=formal_context,
        field_evidence=field_evidence,
    )

    def build_evidence(deterministic_normalizations):
        return {
            "schema_version": "business_agent_semantic_evidence.v1",
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "candidate_ref": candidate.candidate_ref,
            "business_purpose": candidate.business_purpose,
            "field_evidence": field_evidence,
            "visual_verification": {
                "schema_version": (visual_verification or {}).get("schema_version"),
                "blind_reads": [
                    deepcopy(item)
                    for item in (visual_verification or {}).get("blind_reads") or []
                    if str(item.get("source_ref") or "") in source_refs
                ],
            },
            "deterministic_normalizations": deterministic_normalizations,
            "source_refs": list(source_refs),
            "source_catalog": {
                source_ref: {
                    "message_id": source_catalog[source_ref].get("message_id"),
                    "source_message_id": source_catalog[source_ref].get(
                        "source_message_id"
                    ),
                    "msg_type": source_catalog[source_ref].get("msg_type"),
                    "source_form": source_catalog[source_ref].get("source_form", "unknown"),
                    "source_form_verification": source_catalog[source_ref].get("source_form_verification"),
                    "media_sha256s": source_catalog[source_ref].get("media_sha256s") or [],
                    "group_name": source_catalog[source_ref].get("group_name"),
                    "sender": source_catalog[source_ref].get("sender"),
                    "occurred_at": source_catalog[source_ref].get("occurred_at"),
                    "source_text": source_catalog[source_ref].get("current_content", source_catalog[source_ref].get("content", source_catalog[source_ref].get("source_text")))
                        if source_catalog[source_ref].get("source_form") == "pure_text" else None,
                    "source_sha256": source_catalog[source_ref].get("source_sha256"),
                    "source_identity_hash_version": source_catalog[source_ref].get("source_identity_hash_version"),
                    "attachment_refs": source_catalog[source_ref].get(
                        "attachment_refs"
                    )
                    or [],
                    "source_files": deepcopy(source_catalog[source_ref].get("source_files") or []),
                }
                for source_ref in source_refs
            },
        }

    if spec_only:
        # 保留共用来源、字段、证据与命令校验。企业加工、厂内工序与邮件规则由对应装配独占。
        if candidate.uncertainties:
            raise BusinessAgentCompileError("unresolved_source", source_refs=source_refs, retryable=False)
        return _compiled_command(
            spec=spec, candidate=candidate, agent_name=agent_name, business_date=business_date,
            source_refs=source_refs, observation_key=observation_key, source_key=source_key,
            legacy_keys=legacy_keys, formal_context=formal_context, evidence_payload=build_evidence([]),
            command_payload=payload, effect=spec.effect, tool_trace_refs=tool_trace_refs,
            risks=[], visual_facts=deepcopy(payload),
        )

    if primary_ref:
        primary_id = _source_message_id(source_catalog[primary_ref])
        ids = payload["source_message_ids"]
        if primary_id in ids:
            ids.remove(primary_id)
            ids.insert(0, primary_id)
    if (retype := policy.for_record(
        "visual_verification_after_sales_rough_weight_column_retype", candidate.record_type,
    )) is not None:
        visual_verification = retype(
            candidate_ref=candidate.candidate_ref,
            payload=payload,
            visual_verification=visual_verification,
        )
    payload, growth_visual_normalizations = policy.normalize_growth_visual_payload(
        candidate,
        payload,
        visual_verification,
    )
    deterministic_normalizations = [*growth_visual_normalizations, *message_time_references]
    if rule is not None and rule.processor_ledger_loader is not None:
        deterministic_normalizations.append({"kind": "processor_material_ledger", "formal_context": deepcopy(
            ((tool_bundle or {}).get(PROCESSOR_INPUT_CONTEXT_KEY) or {}).get(candidate.candidate_ref))})
    if resolved_input_fields:
        deterministic_normalizations.append({"kind": "processor_input_roles", "basis": "formal_outbound_and_processor_carryover",
            "fields": list(resolved_input_fields), "formal_context": deepcopy(
                ((tool_bundle or {}).get(PROCESSOR_INPUT_CONTEXT_KEY) or {}).get(candidate.candidate_ref))})
    visual_facts = deepcopy(payload)
    source_identifier_risks = policy.processing_source_identifier_risks(
        spec=spec,
        facts=facts,
        payload=payload,
        field_evidence=field_evidence,
        source_refs=source_refs,
        source_catalog=source_catalog,
        formal_context=formal_context,
        processing_compiler_keys=policy.PROCESSING_COMPILER_KEYS,
    )
    # Preparation recomputes this proof from the complete independent source
    # table and the frozen ledger; retaining the original photo evidence must
    # not recreate the very field conflict that this proof closed.
    if record_type == "processing_pickup":
        for visual_risk in (visual_verification or {}).get("risks") or []:
            audit = visual_risk.get("deterministic_resolution") or {}
            field = str(visual_risk.get("field") or "")
            if (visual_risk.get("candidate_ref") != candidate.candidate_ref
                    or audit.get("basis") != INDEPENDENT_TEXT_LEDGER_BASIS
                    or not audit.get("independent_sources")):
                continue
            selected = str(audit.get("selected") or "")
            readings = {str(value) for value in audit.get("readings") or [] if value is not None}
            matching = [risk for risk in source_identifier_risks
                if risk.get("code") == "source_text_conflict" and risk.get("field") == field
                and str((risk.get("observed_value") or {}).get("current_candidate") or "") == selected
                and str((risk.get("observed_value") or {}).get("source_original") or "") in readings]
            source_identifier_risks = [risk for risk in source_identifier_risks if risk not in matching]
            deterministic_normalizations.append({"kind": "independent_text_visual_correction", "field": field, **deepcopy(audit)})
    source_identifier_risks.extend(
        _noncanonical_crystal_identifier_risks(
            record_type=record_type,
            payload=payload,
            field_evidence=field_evidence,
            source_refs=source_refs,
        )
    )
    source_identifier_risks.extend(
        _growth_crystal_label_contract_risks(
            record_type=record_type,
            payload=payload,
            field_evidence=field_evidence,
            source_refs=source_refs,
        )
    )
    source_identifier_risks.extend(
        policy._processing_source_spec_risks(
            spec=spec,
            facts=facts,
            payload=payload,
            formal_context=formal_context,
            source_refs=source_refs,
        )
    )
    evidence_payload = build_evidence(deterministic_normalizations)
    candidate = replace(
        candidate,
        uncertainties=policy._processing_uncertainties_after_unique_text_normalization(
            spec=spec,
            candidate=candidate,
            payload=payload,
            formal_context=formal_context,
            field_evidence=field_evidence,
            source_catalog=source_catalog,
        ),
    )
    candidate = replace(
        candidate,
        uncertainties=policy.uncertainties_after_unique_formal_relation(
            candidate=candidate,
            payload=payload,
            formal_context=formal_context,
            party_alias_canonical_map=party_alias_canonical_map,
        ),
    )
    sales_uncertainties, omitted_delivery_detail = candidate.uncertainties, None
    if (optional_address := policy.for_record(
        "_sales_optional_unreadable_address_after_verified_fulfillment", candidate.record_type,
    )) is not None:
        sales_uncertainties, omitted_delivery_detail = optional_address(
            candidate=candidate,
            payload=payload,
            formal_context=formal_context,
            visual_verification=visual_verification,
            party_alias_canonical_map=party_alias_canonical_map,
        )
    candidate = replace(candidate, uncertainties=sales_uncertainties)
    if omitted_delivery_detail is not None:
        deterministic_normalizations.append(omitted_delivery_detail)
        evidence_payload["deterministic_normalizations"] = (
            deterministic_normalizations
        )
    candidate = replace(
        candidate,
        uncertainties=policy._customer_order_uncertainties_after_context_closure(
            candidate=candidate,
            payload=payload,
        ),
    )
    candidate = replace(
        candidate,
        uncertainties=(
            policy._procurement_payment_uncertainties_without_purchase_relation_questions(
                candidate=candidate,
                payload=payload,
            )
        ),
    )
    candidate = replace(
        candidate,
        uncertainties=policy._warehouse_event_return_weight_uncertainties_after_complete_links(
            candidate=candidate,
            payload=payload,
            formal_context=formal_context,
        ),
    )
    notes_non_business_audit: list[dict[str, Any]] = []
    candidate = replace(
        candidate,
        uncertainties=_notes_numeric_fact_uncertainties(
            candidate=candidate,
            payload=payload,
            field_evidence=field_evidence,
            declared_uncertainties=declared_uncertainties,
            non_business_declarations=(
                _notes_non_business_declarations(
                    effect_coverage,
                    candidate_ref=candidate.candidate_ref,
                    source_refs=source_refs,
                )
            ),
            exclusion_audit=notes_non_business_audit,
        ),
    )
    if notes_non_business_audit:
        # 排除依据进入既有 deterministic_normalizations 审计：谁能豁免
        # 哪个片段、依据哪条声明，评审与回放都可追溯，不改来源原文。
        deterministic_normalizations.extend(notes_non_business_audit)
        evidence_payload["deterministic_normalizations"] = (
            deterministic_normalizations
        )
    risks = _uncertainty_risks(
        candidate=candidate,
        source_catalog=source_catalog,
        allowed_risks=spec.review_risks,
        agent_name=agent_name,
    )
    risks.extend(
        _source_business_risks(
            spec=spec,
            observation={
                "record_type": record_type,
                "source_refs": list(source_refs),
                "facts": payload,
                "field_evidence": field_evidence,
            },
            coverage=source_coverage,
            source_catalog=source_catalog,
            formal_context=formal_context,
        )
    )
    risks.extend(
        policy._mail_material_context_risks(
            agent_name=agent_name,
            record_type=record_type,
            source_refs=source_refs,
            source_catalog=source_catalog,
            formal_context=formal_context,
        )
    )
    risks.extend(source_identifier_risks)
    from .business_agent_existing_document_match import processor_ledger_risks
    risks.extend(processor_ledger_risks(rule=rule, payload=payload, source_refs=source_refs,
        context=((tool_bundle or {}).get(PROCESSOR_INPUT_CONTEXT_KEY) or {}).get(candidate.candidate_ref)))
    risks.extend(
        _semantic_business_risks(
            record_type=record_type,
            payload=payload,
            source_refs=source_refs,
        )
    )
    risks.extend(policy.invoice_direction_risks(record_type, payload, source_refs))
    risks.extend(
        policy._visual_risks_after_warehouse_event_weight_column_closure(
            candidate=candidate,
            payload=payload,
            formal_context=formal_context,
            risks=policy._visual_risks_after_warehouse_event_group_quantity_closure(
                candidate=candidate,
                payload=payload,
                risks=_visual_risks_after_unique_formal_customer(
                    party_alias_canonical_map=party_alias_canonical_map,
                    candidate=candidate,
                    payload=payload,
                    formal_context=formal_context,
                    risks=_visual_risks_for_candidate(
                        candidate=candidate,
                        visual_verification=visual_verification,
                        allowed_risks=spec.review_risks,
                        source_catalog=source_catalog,
                    ),
                ),
            ),
        )
    )
    if (customer_identity_risks := policy.for_record("sales_customer_identity_risks", record_type)) is not None:
        risks = customer_identity_risks(
            record_type=record_type, payload=payload, formal_context=formal_context,
            field_evidence=field_evidence, source_refs=source_refs, risks=risks,
        )
    # 名称已由模型选定正式对象：两次读法不一样只是它判断的证据，不再按文字出题。
    risks = [risk for risk in risks if not (
        risk.get("code") == "visual_value_conflict" and str(risk.get("field") or "") in formal_bound)]
    risks, confirmed_visual_closures = settle_review_risks(
        candidate_ref=candidate.candidate_ref,
        candidate_source_refs=list(candidate.source_refs),
        visual_verification=visual_verification,
        risks=risks,
    )
    dated = [risk for risk in risks if is_message_time_field(risk.get("field"), source_time)]
    if dated:
        # 日期已按来源规则取消息时间：识别、盲读、原文比对在日期上的分歧都不推人。
        risks = [risk for risk in risks if risk not in dated]
        confirmed_visual_closures = [*confirmed_visual_closures, *(
            {"field": str(risk.get("field") or ""), "source_refs": sorted(str(ref) for ref in risk.get("source_refs") or []),
             "basis": "message_time_is_business_date"} for risk in dated)]
    if confirmed_visual_closures:
        deterministic_normalizations.extend(confirmed_visual_closures)
        evidence_payload["deterministic_normalizations"] = (
            deterministic_normalizations
        )
    if (
        record_type == "growth_daily_log"
        and payload.get("worksheet_kind") == "tomorrow_plan"
    ):
        # Tomorrow plans are context, never business writes.  Keep
        # A page-kind disagreement remains blocking because it decides whether
        # this physical page should have been the floor's one formal write.
        risks = [
            risk
            for risk in risks
            if str(risk.get("field") or "") == "worksheet_kind"
        ]
    if agent_name == "processing-chain-agent" and record_type == "ignore":
        # Ordinary processing steps are low-risk context. If the Agent cannot
        # close their crystal/spec relation, the source is skipped with an
        # ignore Decision instead of asking a human to repair a non-critical
        # task. Quantity-bearing Processing record types remain strict because
        # their uncertainty fields use their own typed record prefixes.
        risks = [
            risk
            for risk in risks
            if not str(risk.get("field") or "").startswith(
                "processing_tasks."
            )
        ]
    owner_payload = payload
    if record_type == "growth_daily_log":
        owner_payload, risks, ignored_rows = (
            policy.payload_after_nonblocking_secondary_stage_risks(
                payload=payload,
                risks=risks,
                field_evidence=candidate.field_evidence,
            )
        )
        deterministic_normalizations.extend(ignored_rows)
        evidence_payload["deterministic_normalizations"] = (
            deterministic_normalizations
        )

    effect = _server_effect_for_payload(spec=spec, payload=owner_payload)
    command_payload = owner_payload
    if record_type == "growth_daily_log" and effect == "write":
        # Visual verification and source-risk rules keep the original row
        # positions and handwriting order. Only the formal Owner command copy
        # merges worksheet display subrows into canonical business stages.
        command_payload = deepcopy(owner_payload)
        command_payload["entries"] = [
            {
                "entry_kind": "furnace_list",
                "stage": entry["stage"],
                "furnace_nos": entry["furnace_nos"],
                "activity_text": None,
            }
            for entry in policy.normalize_growth_stage_entries(
                owner_payload.get("entries")
            )
        ]
        risks = policy.remap_growth_owner_risk_fields(
            risks=risks, source_entries=payload.get("entries"),
            owner_entries=command_payload.get("entries"),
        )
    return _compiled_command(
        spec=spec, candidate=candidate, agent_name=agent_name, business_date=business_date,
        source_refs=source_refs, observation_key=observation_key, source_key=source_key,
        legacy_keys=legacy_keys, formal_context=formal_context, evidence_payload=evidence_payload,
        command_payload=command_payload, effect=effect, tool_trace_refs=tool_trace_refs,
        risks=risks, visual_facts=visual_facts,
    )


def _compiled_command(
    *, spec, candidate, agent_name, business_date, source_refs, observation_key, source_key,
    legacy_keys, formal_context, evidence_payload, command_payload, effect, tool_trace_refs,
    risks, visual_facts,
) -> CompiledCandidateV1:
    record_type = spec.record_type
    evidence_hash = _digest(evidence_payload)
    idempotency_key = _semantic_idempotency_key(observation_key, evidence_hash)
    legacy_identity = (
        {
            "observation_key": legacy_keys[0],
            "source_key": legacy_keys[1],
            "idempotency_key": _semantic_idempotency_key(legacy_keys[0], evidence_hash),
        }
        if legacy_keys is not None
        else None
    )
    command = OwnerCommandV1.from_mapping(
        {
            **({"owner_semantic_version": spec.owner_semantic_version} if spec.owner_semantic_version is not None else {}),
            "schema_version": OWNER_COMMAND_VERSION,
            "record_type": record_type,
            "business_date": command_payload.get("business_date") or business_date,
            "source_key": source_key,
            "source_refs": list(source_refs),
            "source_message_ids": command_payload.get("source_message_ids") or [],
            "observation_key": observation_key,
            "idempotency_key": idempotency_key,
            "payload": command_payload,
            "evidence": evidence_payload,
            "formal_context": formal_context,
            "runtime_fingerprint": runtime_fingerprint(),
        },
        agent_name=agent_name,
    )
    return CompiledCandidateV1(
        schema_version=COMPILED_CANDIDATE_VERSION,
        agent_name=agent_name,
        business_date=business_date,
        record_type=record_type,
        source_key=source_key,
        source_refs=source_refs,
        observation_key=observation_key,
        idempotency_key=idempotency_key,
        owner_record_type=spec.owner_record_type,
        effect=effect,
        command=command,
        command_hash=_digest(command),
        evidence_hash=evidence_hash,
        tool_trace_refs=tool_trace_refs,
        business_risks=_deduplicate_risks(risks),
        runtime_fingerprint=runtime_fingerprint(),
        candidate_ref=candidate.candidate_ref,
        visual_facts=visual_facts,
        legacy_identity=legacy_identity,
    )


def compile_semantic_candidate_payload(
    *,
    agent_name: str,
    semantic_payload: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    tool_bundle: dict[str, Any] | None,
    visual_verification: dict[str, Any] | None = None,
    correction_relations: tuple[dict[str, Any], ...] = (),
    withheld_candidates: tuple[dict[str, Any], ...] = (),
    require_visual_identity_evidence: bool = True,
) -> SemanticCompileResult:
    """Compile candidates independently; a deterministic bad candidate is isolated.

    ``withheld_candidates`` are semantic candidates the runtime removed before
    compile (context lookup failures); a finalize stage still sees them.
    """
    from .business_agent_visual_verifier import verified_source_form
    proof_index = {}
    conflicting_proof_refs = set()
    for proof in (visual_verification or {}).get("source_forms") or []:
        ref = str(proof.get("source_ref") or "")
        if ref in proof_index:
            existing = proof_index[ref]
            if {key: value for key, value in existing.items() if key != "field_reads"} != {key: value for key, value in proof.items() if key != "field_reads"}:
                conflicting_proof_refs.add(ref)
            else:
                existing["field_reads"] = [*existing.get("field_reads", []),
                    *[read for read in proof.get("field_reads") or [] if read not in existing.get("field_reads", [])]]
            continue
        proof_index[ref] = deepcopy(proof)
    for coverage_item in semantic_payload.get("source_coverage") or []:
        if not isinstance(coverage_item, dict):
            continue
        source = source_catalog.get(str(coverage_item.get("source_ref") or ""))
        if source is not None:
            ref = str(coverage_item.get("source_ref") or "")
            source["source_form_hint"] = coverage_item.get("source_form", "unknown")
            if ref in proof_index:
                source["source_form_verification"] = None if ref in conflicting_proof_refs else deepcopy(proof_index[ref])
            source["source_form"] = verified_source_form(ref, source)
    operation_at = utc_now().replace(tzinfo=timezone.utc)
    policy = compiler_policy().semantic
    party_alias_canonical_map = _party_alias_map_from_bundle(tool_bundle)
    preparation = semantic_preparation()
    semantic_payload, tool_bundle = preparation.prepare_payload(
        agent_name=agent_name, semantic_payload=semantic_payload,
        source_catalog=source_catalog, tool_bundle=tool_bundle,
        visual_verification=visual_verification,
    )
    # Validate the cluster envelope without validating every candidate as one
    # indivisible array. Candidate objects are validated one by one below so a
    # malformed sibling cannot quarantine the whole SourceCluster.
    envelope_payload = {
        **deepcopy(semantic_payload),
        "candidates": [],
    }
    if agent_name in EFFECT_COVERAGE_AGENT_NAMES:
        envelope_payload["effect_coverage"] = []
    validate_semantic_candidate_payload(
        envelope_payload,
        agent_name=agent_name,
        allowed_source_refs=tuple(source_catalog),
    )
    business_date = str(semantic_payload.get("business_date") or "")
    coverage = {
        str(item["source_ref"]): item
        for item in semantic_payload.get("source_coverage") or []
    }
    candidates: list[CompiledCandidateV1] = []
    failures: list[SemanticCandidateFailure] = []
    covered_sources: set[str] = set()
    compiled_candidate_refs: set[str] = set()
    raw_effect_coverage = [
        deepcopy(item)
        for item in semantic_payload.get("effect_coverage") or []
        if isinstance(item, dict)
    ]

    raw_candidates, raw_effect_coverage = preparation.prepare_candidates(
        agent_name=agent_name, semantic_payload=semantic_payload,
        source_catalog=source_catalog, tool_bundle=tool_bundle,
        business_date=business_date, coverage=coverage,
        raw_effect_coverage=raw_effect_coverage,
    )
    normalized_candidate_objects = tuple(
        raw_value
        for _, raw_value in raw_candidates
        if isinstance(raw_value, dict)
    )
    context_source_refs = frozenset(
        ref for item in normalized_candidate_objects if item.get("record_type") == "source_reference"
        for ref in item.get("source_refs") or () if isinstance(ref, str) and ref.startswith("wechat:")
    )

    # Materialize one candidate at a time so a bad model field cannot block
    # unrelated siblings in the same cluster.
    for candidate_index, raw_value in raw_candidates:
        if isinstance(raw_value, SemanticCandidateFailure):
            failures.append(raw_value)
            continue
        if not isinstance(raw_value, dict):
            failures.append(
                SemanticCandidateFailure(
                    candidate_ref=f"candidate:{candidate_index}",
                    source_refs=(),
                    category="candidate_contract_or_compile",
                    reason="semantic_candidate_not_object",
                    retryable=False,
                )
            )
            continue
        raw = raw_value
        candidate_ref = str(raw.get("candidate_ref") or "")
        source_refs = tuple(
            sorted(set(str(item) for item in raw.get("source_refs") or []))
        )
        one_payload = {
            **deepcopy(semantic_payload),
            "source_coverage": [
                deepcopy(coverage[source_ref]) for source_ref in source_catalog
            ],
            "candidates": [deepcopy(raw)],
        }
        candidate_effect_coverage: tuple[dict[str, Any], ...] = ()
        if agent_name in EFFECT_COVERAGE_AGENT_NAMES:
            candidate_effects = [
                deepcopy(item)
                for item in raw_effect_coverage
                if str(item.get("candidate_ref") or "")
                == candidate_ref
            ]
            if not candidate_effects:
                candidate_effects = [
                    {
                        "effect_ref": (
                            f"server:{candidate_ref}:{source_ref}"
                        ),
                        "source_ref": source_ref,
                        "description": str(
                            raw.get("business_purpose")
                            or raw.get("record_type")
                            or "业务候选"
                        ),
                        "disposition": "candidate",
                        "candidate_ref": candidate_ref,
                        "field": None,
                        "reason": "server candidate expansion coverage",
                    }
                    for source_ref in source_refs
                ]
            one_payload["effect_coverage"] = candidate_effects
            candidate_effect_coverage = tuple(candidate_effects)
        try:
            if not compiler_policy().spec_only:
                policy._assert_processing_task_source_identifier_coverage(
                    raw,
                    source_catalog=source_catalog,
                    all_candidates=normalized_candidate_objects,
                    correction_relations=correction_relations,
                    effect_coverage=tuple(raw_effect_coverage),
                )
            batch = materialize_semantic_batch(
                one_payload,
                agent_name=agent_name,
                allowed_source_refs=tuple(source_catalog),
            )
            candidate = batch.candidates[0]
            if not compiler_policy().spec_only:
                candidate = policy.normalize_materialized_mail_context_uncertainties(candidate)
            candidate = replace(
                candidate,
                context_trace_refs=_server_bound_context_trace_refs(
                    candidate=candidate,
                    tool_bundle=tool_bundle,
                ),
            )
            compiled = _compile_one_candidate(
                agent_name=agent_name,
                business_date=business_date,
                candidate=candidate,
                source_catalog=source_catalog,
                source_coverage=coverage,
                tool_bundle=tool_bundle,
                visual_verification=visual_verification,
                effect_coverage=candidate_effect_coverage,
                context_source_refs=context_source_refs,
                operation_at=operation_at,
                require_visual_identity_evidence=require_visual_identity_evidence,
            )
        except (SemanticCandidateContractError, BusinessAgentCompileError) as exc:
            failures.append(
                SemanticCandidateFailure(
                    candidate_ref=candidate_ref,
                    source_refs=source_refs,
                    category="candidate_contract_or_compile",
                    reason=str(exc),
                    detail_zh=getattr(exc, "detail_zh", ""),
                    # Contract/compiler failures are deterministic for the
                    # same source manifest and immutable code release.  The
                    # SourceCluster quarantines only this candidate until one
                    # of those identities changes; calling the model again
                    # cannot repair server code.
                    retryable=False,
                )
            )
            continue
        candidates.append(compiled)
        compiled_candidate_refs.add(candidate_ref)
        covered_sources.update(compiled.source_refs)

    if agent_name in EFFECT_COVERAGE_AGENT_NAMES and raw_effect_coverage:
        failure_by_ref = {
            failure.candidate_ref: failure for failure in failures
        }
        for effect in raw_effect_coverage:
            disposition = str(effect.get("disposition") or "")
            candidate_ref = str(effect.get("candidate_ref") or "")
            candidate_closed = candidate_ref in compiled_candidate_refs or any(
                item.startswith(f"{candidate_ref}:")
                for item in compiled_candidate_refs
            )
            if disposition == "candidate" and candidate_closed:
                continue
            if disposition not in {"candidate", "review"}:
                continue
            source_ref = str(effect.get("source_ref") or "")
            if source_ref not in source_catalog:
                continue
            effect_ref = str(effect.get("effect_ref") or "effect")
            failure = failure_by_ref.get(candidate_ref)
            reason = str(effect.get("reason") or "").strip()
            if failure is not None:
                reason = (
                    f"业务效果已有语义候选，但候选未通过编译：{failure.reason}"
                )
            elif disposition == "candidate":
                reason = "业务效果引用的候选没有形成正式 Owner 候选。"
            # Effect coverage is an audit declaration, not authority for the
            # model to create a business Review.  Keep correct siblings
            # runnable and surface the uncovered effect as a deterministic
            # SourceCluster failure.  A Review must originate from a concrete
            # typed candidate field/relation or Owner conflict.
            failures.append(
                SemanticCandidateFailure(
                    candidate_ref=f"effect-unclosed:{effect_ref}",
                    source_refs=(source_ref,),
                    category="semantic_effect_unclosed",
                    reason=reason
                    or "业务效果没有形成可验收的 typed candidate。",
                    retryable=False,
                )
            )

    # A source classified not-business still gets a durable ignore Decision.
    for source_ref, item in coverage.items():
        if item.get("status") != "not_business" or source_ref in covered_sources:
            continue
        synthetic = MaterializedSemanticCandidate(
            candidate_ref=f"ignore:{source_ref}",
            record_type="ignore",
            business_purpose=str(item.get("reason") or "明确无业务效果"),
            source_refs=(source_ref,),
            facts={
                "reason": item.get("reason"),
                "source_kind": source_catalog[source_ref].get("msg_type")
                or source_catalog[source_ref].get("source_kind"),
            },
            field_evidence=(),
            context_trace_refs=(),
            uncertainties=(),
        )
        try:
            compiled = _compile_one_candidate(
                agent_name=agent_name,
                business_date=business_date,
                candidate=synthetic,
                source_catalog=source_catalog,
                source_coverage=coverage,
                tool_bundle=tool_bundle,
                visual_verification=visual_verification,
            )
        except BusinessAgentCompileError as exc:
            failures.append(
                SemanticCandidateFailure(
                    candidate_ref=synthetic.candidate_ref,
                    source_refs=(source_ref,),
                    category="synthetic_ignore_compile",
                    reason=str(exc),
                    retryable=False,
                )
            )
            continue
        candidates.append(compiled)
        covered_sources.add(source_ref)

    # Customer finalize stage (e.g. one confirmed same-event fact split across
    # source windows), which may only merge through the pending-fact entry.
    if preparation.finalize_candidates is not None:
        candidates = preparation.finalize_candidates(
            candidates=candidates, semantic_payload=semantic_payload,
            visual_verification=visual_verification, withheld_candidates=withheld_candidates,
        )
    retry_sources = tuple(
        sorted(
            source_ref
            for source_ref, item in coverage.items()
            if item.get("status") in {"observed", "unavailable"}
            and source_ref not in covered_sources
        )
    )
    non_business_sources = tuple(
        sorted(
            source_ref
            for source_ref, item in coverage.items()
            if item.get("status") == "not_business"
        )
    )
    return SemanticCompileResult(
        compiled=CompiledBatchV1(
            candidates=tuple(
                sorted(
                    candidates,
                    key=lambda item: (item.observation_key, item.source_refs),
                )
            ),
            covered_source_refs=tuple(sorted(covered_sources)),
            non_business_source_refs=non_business_sources,
            source_retry_refs=retry_sources,
        ),
        failures=tuple(failures),
    )
