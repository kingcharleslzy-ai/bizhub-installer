"""单据层：已有单据匹配——补充证据挂原单 / 更正 / 新单据（平台唯一执行点）。

用户口径（09-21、09-27）：补发的明细、重复发的单据是已有单据的补充，挂到原单上，
不新写、不推人；与原单事实不同才走更正。判定 ``decide_existing_document`` 在单据内核
（``backend.kernel.runtime.documents``），正式单据的加载器也由各域在目录条目里声明
（``ExistingDocumentRule.document_loader``，B12/B14：判定与加载各只有一份，平台不直读
客户表）；哪些单据类型参与、用哪些关键字段比对、窗口与容差、文字提示词，同样来自
``document.catalog.<module_id>``，这里只做风险闸与证据装配，不认任何公司名、消息号或审核号。

Owner 预览（有 db）在风险闸之前调用 :func:`match_existing_document`，结果三态：

- ``supplement``：外部单号（如运单号）唯一命中一张正式单据且明细不冲突；或逐行
  关键字段与数值在窗口内唯一对上"这些物品的最新一张正式单据"（候选逐件都在原单里、
  重量在容差内即可，原单多出的余料等行不影响；或邻近日编号相同、总量在容差内）。
  候选比原单多出有编号的新物品才算新单或更正。预览状态 ``duplicate``，零业务写入，
  结果 ``existing_document`` 记下挂到哪张原单，已有疑问全部关闭。
- ``amend``：运单号命中但明细不同，或来源写明补发/更正而同一批物品最新单据的数值
  不同。追加 ``duplicate_identity_conflict``，由人按既有更正路径处理。
- ``same_source``：同一来源消息已写出这一类正式单据（重处理/重跑），已记录，零写入、
  不推人；只有人工/来源更正命令才照常交给写入方更新。
- ``new``：其余情况照原路径预览；人工已确认要写的命令不再判更正。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import re
from typing import Any, Iterable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    CONFLICT_RISK_CODE,
    NEW_DOCUMENT,
    ZERO_WRITE_OUTCOMES,
    ExistingDocumentCatalog,
    ExistingDocumentMatch,
    ExistingDocumentRule,
    FormalDocument,
    decide_existing_document,
    document_catalog,
    hint_date_references,
    normalized_identifier,
    canonical_crystal_id,
    find_crystal_ids,
    find_measure_values,
    finite_decimal,
    canonical_decimal_text,
)

from .business_text_catalog import is_semantic_agent_of_kind
from .business_agent_registry import REVIEW_RISK_DEFINITIONS, get_runtime_record_spec, stable_json, evidence_field_path
from .business_agent_owner_command_v1 import OwnerCommandV1
from .compiler_policy import compiler_policy
from .source_time_policy import apply_message_time, source_time_for
from .original_source_read import list_source_messages, load_source_messages
from backend.modules.platform.agent_attention.public import read_resident_case
from .read_decision_store import DecisionRecord, get_decision
from .review_todo_store import list_reviews

# 关键值读不清或几次读数矛盾时仍要问人：拿一个可能读错的值去对原单，会把真正
# 的新单据误挂到旧单上。
READING_RISK_CODES = frozenset(
    {"visual_value_unreadable", "visual_value_conflict", "source_text_conflict"}
)
HUMAN_AUTHORED_EVIDENCE_KEYS = ("human_override", "source_correction")
# 带这些留痕的命令本身就是对既有单据的更正，同源单据交给写入方更新。
CORRECTION_EVIDENCE_KEYS = (*HUMAN_AUTHORED_EVIDENCE_KEYS, "agent_correction")

_PENDING_NON_FACT_FIELDS = frozenset({
    "formal_context", "source_message_ids", "source_refs", "notes",
    "reported_date_text", "entry_index", "evidence_message_id",
    "evidence_message_ids", "source_row_key",
    # 同一器具可以有不同简称，按编号认物品，按重量和数量核对事实。
    "item_name",
})
# 委外投入口径（投入 = 本次发出 + 加工方上次余料）的字段：两条来源一条只写发出、一条写了
# "发出 + 上次余料"，差额正好是加工方账上的余料时不算事实冲突，合并后取写全的一边。
_INPUT_TOTAL_FIELDS = frozenset({
    "observed_input_total_weight_g", "input_material_total_weight_g", "input_total_basis",
    "input_components", "carryover_residual_weight_g",
})
_PENDING_REPEAT_INTENT = re.compile(r"(?:再(?:次)?|又)(?:领|发|付|收)|另(?:一批|一笔|一次)|第二(?:批|次)")
_PENDING_FIELD = re.compile(r"^(\w+)\[(\d+)\]\.(\w+)$")


@dataclass(frozen=True)
class PendingFactEvidenceReplay:
    decision: DecisionRecord


@dataclass(frozen=True)
class PendingFactEvidenceAmbiguous:
    review_ids: tuple[int, ...]
    reason: str = "identity_ambiguous"


def _pending_fact_value(field: str, value: Any) -> Any:
    if value in (None, "", []):
        return None
    if isinstance(value, dict):
        return {key: _pending_fact_value(key, item) for key, item in value.items()
                if key not in _PENDING_NON_FACT_FIELDS and item not in (None, "", [])}
    if isinstance(value, list):
        return [_pending_fact_value(field, item) for item in value]
    if "spec" in field:
        return compiler_policy().typed.canonicalize_spec_text(value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return canonical_decimal_text(value, notation="normalized", signed_zero=True)
    if field == "crystal_id":
        return canonical_crystal_id(value, prefix="optional") or str(value).strip()
    return normalized_identifier(value) if field.endswith("_id") else str(value).strip()


def _input_total(payload: Mapping[str, Any]) -> Decimal | None:
    for field in ("observed_input_total_weight_g", "input_material_total_weight_g"):
        if (value := finite_decimal(payload.get(field))) is not None:
            return value
    return None


def carryover_complete_side(
    prior: Mapping[str, Any], incoming: Mapping[str, Any], carryover_g: Decimal | None,
) -> str | None:
    """哪一边写全了投入（``"prior"``/``"incoming"``）：它比另一边多出的正好是加工方账上的余料，
    且它写明的上次余料（若有）也是这个数；否则 None。"""

    if not carryover_g or carryover_g <= 0:
        return None
    left, right = _input_total(prior), _input_total(incoming)
    if left is None or right is None:
        return None
    for side, full, short in (("incoming", incoming, right - left), ("prior", prior, left - right)):
        stated = finite_decimal(full.get("carryover_residual_weight_g"))
        if short == carryover_g and stated in (None, carryover_g):
            return side
    return None


def pending_fact_row_alignment(
    *, record_type: str, prior: dict[str, Any], incoming: dict[str, Any],
    prior_risks: Iterable[Mapping[str, Any]] = (), same_media: bool = False,
    carryover_g: Decimal | None = None,
) -> dict[str, tuple[int, ...]] | None:
    """Strict fact identity before any correction; no fuzzy identifier vote.

    The registered identity/required paths decide which collections matter.
    An exact risk-bound difference may be located by the other complete rows
    and a unique, otherwise identical row. Its disputed value is never used
    to prove that the two sources describe the same event.
    """
    spec = get_runtime_record_spec(record_type)
    if spec is None or not prior.get("business_date") or prior.get("business_date") != incoming.get("business_date"):
        return None
    collections = {path.split("[]", 1)[0] for path in (*spec.identity_fields, *spec.required_fact_paths) if "[]" in path}
    scalar_identifiers = [field for field in spec.identity_fields
                          if "[]" not in field and field.endswith(("_no", "_number", "_id"))]
    exact_identifier = any(prior.get(field) and _pending_fact_value(field, prior[field]) == _pending_fact_value(field, incoming.get(field))
                           for field in scalar_identifiers)
    # Advisory counts/notes may be supplied by the original caption while a
    # supplemental transcription contains only the complete item table.
    reconciled = _INPUT_TOTAL_FIELDS if carryover_complete_side(prior, incoming, carryover_g) else frozenset()
    for field in set(prior) & set(incoming) - collections - _PENDING_NON_FACT_FIELDS - reconciled:
        left, right = _pending_fact_value(field, prior[field]), _pending_fact_value(field, incoming[field])
        if left is not None and right is not None and left != right:
            # Reuse the existing formal specification family vocabulary for
            # its whole-family shorthand only. Two different exact dimensions
            # remain contradictory even if they belong to the same family.
            if (record_type == "processing_pickup" and field == "target_spec_text"
                    and ("*" not in left or "*" not in right)
                    and (semantic := compiler_policy().semantic).provided("standard_spec_family_key")
                    and (family := semantic.standard_spec_family_key(left, records=(prior, incoming)))
                    and family == semantic.standard_spec_family_key(right)):
                continue
            return None
    if not collections:
        return {} if exact_identifier or same_media else None
    disputed: dict[tuple[str, int], set[str]] = {}
    for risk in prior_risks:
        match = _PENDING_FIELD.fullmatch(str(risk.get("field") or ""))
        if match and risk.get("code") in READING_RISK_CODES:
            disputed.setdefault((match[1], int(match[2])), set()).add(match[3])
    alignments: dict[str, tuple[int, ...]] = {}
    for collection in collections:
        left, right = prior.get(collection), incoming.get(collection)
        if (not isinstance(left, list) or not left or not isinstance(right, list)
                or len(left) != len(right) or not all(isinstance(row, dict) for row in left + right)):
            return None
        required = [path.split("[].", 1)[1] for path in spec.required_fact_paths if path.startswith(collection + "[].")]
        if any(any(row.get(field) in (None, "", []) for field in required) for row in left + right):
            return None
        identities = [path.split("[].", 1)[1] for path in spec.identity_fields if path.startswith(collection + "[].")]
        # 至少一行编号两边相同即同一事件（废丝这类没编号的行靠重量、数量逐行对上）。
        unique_physical = any(field in {"crystal_id", "item_code", "serial_no"}
                              and ({_pending_fact_value(field, row.get(field)) for row in left} - {None})
                              & ({_pending_fact_value(field, row.get(field)) for row in right} - {None})
                              for field in identities)
        if not (unique_physical or exact_identifier or same_media):
            return None
        normalized_left = [_pending_fact_value(collection, row) for row in left]
        normalized_right = [_pending_fact_value(collection, row) for row in right]
        if len({stable_json(row) for row in normalized_left}) != len(left) or len({stable_json(row) for row in normalized_right}) != len(right):
            return None
        slots, exact = [], 0
        for index, row in enumerate(normalized_left):
            matches = [i for i, other in enumerate(normalized_right) if row == other]
            if len(matches) == 1:
                exact += 1
            elif not matches and (fields := disputed.get((collection, index))):
                remaining = {key: val for key, val in row.items() if key not in fields}
                # A missing identifier cannot be aligned on an empty row or
                # a description alone. Complete numeric measures are needed.
                if not any(key in remaining for key in ("weight_g", "quantity", "sent_quantity")) and not (unique_physical and any(remaining.get(key) for key in ("crystal_id", "item_code", "serial_no"))):
                    return None
                matches = [i for i, other in enumerate(normalized_right)
                           if remaining == {key: val for key, val in other.items() if key not in fields}]
            if len(matches) != 1 or matches[0] in slots:
                return None
            slots.append(matches[0])
        if disputed and exact < 2:
            return None
        alignments[collection] = tuple(slots)
    return alignments


def accumulated_source_field_readings(command: dict[str, Any], field: str) -> list[dict[str, Any]]:
    """Keep every source-local reading, including unverified opposing sources."""
    from .business_agent_visual_verifier import verified_source_form
    evidence = command.get("evidence") or {}
    catalog = evidence.get("source_catalog") or {}
    sources: dict[str, dict[str, Any]] = {}
    for item in evidence.get("field_evidence") or []:
        if not isinstance(item, dict) or item.get("readability") != "readable":
            continue
        try:
            if evidence_field_path(item) != field:
                continue
        except ValueError:
            continue
        ref = str(item.get("source_ref") or "")
        if ref not in command.get("source_refs", []):
            continue
        source = catalog.get(ref) or {}
        source_field = item.get("source_field") or field
        source_candidate = item.get("source_candidate_ref", evidence.get("candidate_ref"))
        raw_texts = [str(item.get("visible_text") or item.get("raw_text") or "")]
        if item.get("raw_value") is not None:
            raw_texts.append(str(item["raw_value"]))
        proof = source.get("source_form_verification") or {}
        form = verified_source_form(ref, source)
        if form in {"physical_photo", "typed_image"}:
            raw_texts.extend(str(read.get("read_value") or "") for read in proof.get("field_reads") or []
                if read.get("field") == source_field and read.get("candidate_ref") == source_candidate
                and read.get("readability") == "readable")
        values, uncertain, ambiguous_field_binding = set(), False, False
        for text in raw_texts:
            if field.endswith(".crystal_id"):
                found = {_pending_fact_value("crystal_id", value) for value in find_crystal_ids(text)}
            elif field.endswith(".weight_g"):
                numbers = find_measure_values(text, target_unit="g")
                found = {canonical_decimal_text(value, notation="normalized", signed_zero=True) for value in numbers}
                uncertain = uncertain or len(numbers) > 1
            else:
                found = set()
            ambiguous_field_binding = ambiguous_field_binding or len(found) > 1
            values.update(found)
        row = sources.setdefault(ref, {"source_ref": ref, "source_form": form,
            "visual_source": bool(source.get("media_sha256s") or source.get("msg_type") == "image"),
            "values": [], "uncertain": False, "ambiguous_field_binding": False})
        row["values"] = sorted(set(row["values"]) | values)
        row["uncertain"] = row["uncertain"] or uncertain
        row["ambiguous_field_binding"] = row["ambiguous_field_binding"] or ambiguous_field_binding
    return list(sources.values())


def _ambiguous_photo_readings(command: dict[str, Any], field: str,
                               image_refs: Iterable[str]) -> list[Any]:
    """Only the disputed original media may supply its candidate readings."""
    refs = set(image_refs)
    catalog = (command.get("evidence") or {}).get("source_catalog") or {}
    media = {digest for ref in refs for digest in (catalog.get(ref) or {}).get("media_sha256s") or []}
    return [value for reading in accumulated_source_field_readings(command, field)
            if not reading["ambiguous_field_binding"] and (reading["source_ref"] in refs or media & set(
                (catalog.get(reading["source_ref"]) or {}).get("media_sha256s") or []))
            for value in reading["values"]]


def _same_document_confirmed_crystal_ids(command: dict[str, Any], *, collection: str,
                                          index: int, risks: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """A crystal already established on another row cannot fill this row."""
    unresolved = {str(risk.get("field") or "") for risk in risks
                  if not risk.get("deterministic_resolution")}
    return {_pending_fact_value("crystal_id", row["crystal_id"]): row_index
            for row_index, row in enumerate(command.get("payload", {}).get(collection) or [])
            if row_index != index and row.get("crystal_id")
            and f"{collection}[{row_index}].crystal_id" not in unresolved}


def _independent_text_confirmation(
    *, command: dict[str, Any], prior_catalog: dict[str, Any], field: str,
    expected: Any, image_refs: Iterable[str],
) -> list[dict[str, Any]]:
    evidence = command.get("evidence") or {}
    catalog = evidence.get("source_catalog") or {}
    from .business_agent_visual_verifier import verified_source_form, _values_equal
    image_refs = frozenset(image_refs)
    # Opposing physical/unknown evidence must not disappear merely because it
    # cannot itself authorize adoption. Only the original ambiguous visual
    # source is adjudicated by its complete candidate set plus the ledger.
    for reading in accumulated_source_field_readings(command, field):
        if reading["source_ref"] not in image_refs and reading["ambiguous_field_binding"]:
            return []
        if reading["source_ref"] not in image_refs and not reading["uncertain"] and len(reading["values"]) == 1 and any(
                not _values_equal(expected, value, field=field) for value in reading["values"]):
            return []
    confirmations = []
    for item in evidence.get("field_evidence") or []:
        if not isinstance(item, dict) or item.get("readability") != "readable":
            continue
        try:
            if evidence_field_path(item) != field:
                continue
        except ValueError:
            continue
        ref = str(item.get("source_ref") or "")
        source = catalog.get(ref) or {}
        if ref not in set(command.get("source_refs") or []):
            continue
        form = verified_source_form(ref, source)
        if ref in image_refs or form not in {"pure_text", "typed_image"}:
            continue
        media = set(source.get("media_sha256s") or [])
        if form == "typed_image" and not media:
            continue
        if any(old_ref != ref and media & set(old_source.get("media_sha256s") or []) for old_ref, old_source in prior_catalog.items()):
            continue
        # Identical media aliases in the current source window are one
        # transcription. They cannot manufacture additional independence.
        if any(other_ref < ref and media & set(other.get("media_sha256s") or []) for other_ref, other in catalog.items()):
            continue
        text = str(item.get("visible_text") or item.get("raw_text") or "").strip()
        if not text:
            continue
        if form == "typed_image":
            proof = source.get("source_form_verification") or {}
            literal = _pending_fact_value(field.rsplit(".", 1)[-1], expected)
            original = str(proof.get("visible_text") or "")
            if field.endswith(".weight_g"):
                if finite_decimal(expected) not in find_measure_values(original, target_unit="g"):
                    return []
            elif not re.search(r"(?<![\w.-])" + re.escape(str(literal)) + r"(?![\w.-])", original, re.IGNORECASE):
                return []
            source_field = item.get("source_field") or field
            source_candidate = item.get("source_candidate_ref", evidence.get("candidate_ref"))
            # A read bound to the source's own candidate, or to the kept candidate
            # when visual verification already ran on the merged fact.
            bound_reads = [read for read in proof.get("field_reads") or []
                           if (read.get("field"), read.get("candidate_ref")) in {
                               (source_field, source_candidate), (field, evidence.get("candidate_ref"))}
                           and read.get("readability") == "readable"]
            if not bound_reads and not proof.get("field_reads") and _typed_line_writes_row(
                    command=command, field=field, literal=str(literal), visible_text=str(proof.get("visible_text") or "")):
                bound_reads = [{"read_value": expected}]
            if not bound_reads or any(not _values_equal(expected, read.get("read_value"), field=field) for read in bound_reads):
                return []
        # Preserve actual source-local text, rather than a model's business
        # summary. Values must occur as complete literals, not substrings.
        value = str(expected)
        if field.endswith(".crystal_id"):
            literals = {canonical_crystal_id(identifier, prefix="optional") for identifier in find_crystal_ids(text)}
            if literals and literals != {canonical_crystal_id(value, prefix="optional")}:
                return []
        if field.endswith(".weight_g"):
            numbers = find_measure_values(text, target_unit="g")
            # A readable field bound to another/ambiguous amount is conflicting
            # evidence, including a row containing multiple numeric values.
            if len(numbers) != 1 or numbers[0] != finite_decimal(expected):
                return []
            value = canonical_decimal_text(numbers[0])
        if form == "pure_text":
            if source.get("msg_type") != "text" or text not in str(source.get("source_text") or ""):
                continue
            content = " ".join(str(source.get("source_text") or "").split())
            if any(old_ref != ref and content == " ".join(str(old.get("source_text") or "").split()) for old_ref, old in prior_catalog.items()):
                continue
        if not field.endswith(".weight_g") and not re.search(r"(?<![\w.-])" + re.escape(value) + r"(?![\w.-])", text, re.IGNORECASE):
            continue
        confirmation = {"source_ref": ref, "source_form": form, "visible_text": text, "value": expected,
                        "source_form_verification": source.get("source_form_verification")}
        if confirmation not in confirmations:
            confirmations.append(confirmation)
    return confirmations


def _typed_line_writes_row(*, command: dict[str, Any], field: str, literal: str, visible_text: str) -> bool:
    """A typed table proves a row only on one of its own lines: same id and weight."""
    match = _PENDING_FIELD.fullmatch(field)
    if not match or match[3] != "crystal_id":
        return False
    rows = (command.get("payload") or {}).get(match[1]) or []
    weight = rows[int(match[2])].get("weight_g") if int(match[2]) < len(rows) else None
    weight = finite_decimal(weight)
    if weight is None:
        return False
    from .business_agent_ledger_identity import ledger_weight_tolerance_g

    tolerance = ledger_weight_tolerance_g()
    for line in visible_text.splitlines():
        ids = {canonical_crystal_id(value, prefix="optional") for value in find_crystal_ids(line)}
        numbers = find_measure_values(line, target_unit="g")
        if ids == {canonical_crystal_id(literal, prefix="optional")} and any(abs(weight - number) <= tolerance for number in numbers):
            return True
    return False


def _main_fact_media_hashes(command: dict[str, Any], record_type: str) -> set[str]:
    """Context images cannot prove that the complete main rows are one fact."""
    spec = get_runtime_record_spec(record_type)
    required = {f"{collection}[{index}].{field}" for path in spec.required_fact_paths if "[]." in path
                for collection, field in [path.split("[].", 1)]
                for index, _ in enumerate(command.get("payload", {}).get(collection) or [])}
    if not required:
        return set()
    coverage: dict[str, set[str]] = {}
    evidence = command.get("evidence") or {}
    for item in evidence.get("field_evidence") or []:
        if not isinstance(item, dict) or item.get("readability") != "readable":
            continue
        try:
            field = evidence_field_path(item)
        except ValueError:
            continue
        ref = str(item.get("source_ref") or "")
        if ref in command.get("source_refs", []) and field in required:
            coverage.setdefault(ref, set()).add(field)
    return {token for ref, fields in coverage.items() if fields == required
            for token in ((evidence.get("source_catalog") or {}).get(ref) or {}).get("media_sha256s") or []}


def merge_pending_fact_commands(
    *, prior: dict[str, Any], incoming: dict[str, Any], prior_risks: Iterable[Mapping[str, Any]],
    incoming_risks: Iterable[Mapping[str, Any]], alignment: dict[str, tuple[int, ...]],
    carryover_g: Decimal | None = None,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Supplement one fact, preserving uncertainty unless two evidence gates close it."""
    command = deepcopy(prior)
    if carryover_complete_side(prior.get("payload") or {}, incoming.get("payload") or {}, carryover_g) == "incoming":
        # 后到的来源写全了投入（发出 + 上次余料）：投入口径整组取它。
        for field in _INPUT_TOTAL_FIELDS & set(incoming.get("payload") or {}):
            command["payload"][field] = deepcopy(incoming["payload"][field])
    if isinstance(incoming.get("formal_context"), list):
        known = {stable_json(item) for item in command.get("formal_context") or []}
        command["formal_context"] = [*(command.get("formal_context") or []),
            *(deepcopy(item) for item in incoming["formal_context"] if stable_json(item) not in known)]
    for key, value in (incoming.get("payload") or {}).items():
        if key == "formal_context" and isinstance(value, list):
            known = {stable_json(item) for item in command["payload"].get("formal_context") or []}
            command["payload"]["formal_context"] = [*(command["payload"].get("formal_context") or []),
                *(deepcopy(item) for item in value if stable_json(item) not in known)]
            continue
        if key in alignment or key in {"source_refs", "source_message_ids"} or value in (None, "", []):
            continue
        if key == "notes" and command["payload"].get("notes"):
            command["payload"]["notes"] = "；".join(dict.fromkeys(
                [*str(command["payload"]["notes"]).split("；"), *str(value).split("；")]))
        elif command["payload"].get(key) in (None, "", []):
            command["payload"][key] = deepcopy(value)
    old_evidence, new_evidence = command["evidence"], incoming.get("evidence") or {}
    old_catalog = deepcopy(old_evidence.get("source_catalog") or {})
    old_evidence["source_catalog"] = {**old_catalog, **deepcopy(new_evidence.get("source_catalog") or {})}
    refs = list(dict.fromkeys([*command.get("source_refs", []), *incoming.get("source_refs", [])]))
    source_ids = [int(ref.split(":", 1)[1]) for ref in refs if ref.startswith("wechat:") and ref.split(":", 1)[1].isdigit()]
    command["source_refs"], command["source_message_ids"] = refs, source_ids
    command["payload"]["source_refs"], command["payload"]["source_message_ids"] = refs, source_ids
    old_evidence["source_refs"] = refs
    added_evidence = deepcopy(new_evidence.get("field_evidence") or [])
    for item in added_evidence:
        try:
            original_field = evidence_field_path(item)
            item.setdefault("source_field", original_field)
            item.setdefault("source_candidate_ref", new_evidence.get("candidate_ref"))
            match = _PENDING_FIELD.fullmatch(original_field)
        except ValueError:
            continue
        if match and match[1] in alignment and int(match[2]) in alignment[match[1]]:
            old_index = alignment[match[1]].index(int(match[2]))
            if "[]" in str(item.get("field") or ""):
                item["item_index"] = old_index
            else:
                item["field"] = f"{match[1]}[{old_index}].{match[3]}"
    fields = []
    for item in [*old_evidence.get("field_evidence", []), *added_evidence]:
        if item not in fields:
            fields.append(item)
    old_evidence["field_evidence"] = fields
    # Determine which other rows are confirmed before any exclusion. Incoming
    # risks are expressed in its own ordering, so bind them to the old table.
    prior_risks = tuple(prior_risks)
    remapped_incoming_risks = []
    for raw in incoming_risks:
        risk = deepcopy(dict(raw))
        match = _PENDING_FIELD.fullmatch(str(risk.get("field") or ""))
        if match and match[1] in alignment and int(match[2]) in alignment[match[1]]:
            risk["field"] = f"{match[1]}[{alignment[match[1]].index(int(match[2]))}].{match[3]}"
        remapped_incoming_risks.append(risk)
    all_unresolved_risks = (*prior_risks, *remapped_incoming_risks)
    risks = []
    for raw in prior_risks:
        risk = deepcopy(dict(raw))
        match = _PENDING_FIELD.fullmatch(str(risk.get("field") or ""))
        if match and risk.get("code") == "visual_value_conflict" and match[1] in alignment:
            collection, index, field = match[1], int(match[2]), match[3]
            if index < len(alignment[collection]):
                new_index = alignment[collection][index]
                value = incoming["payload"][collection][new_index].get(field)
                observed = risk.get("observed_value") or {}
                readings = [observed.get(key) for key in ("primary", "blind", "reread", "independent_reading") if observed.get(key) not in (None, "")]
                accumulated = accumulated_source_field_readings(command, risk["field"])
                readings = list(dict.fromkeys([*readings, *_ambiguous_photo_readings(command, risk["field"], risk.get("source_refs") or [])]))
                ledger_rows = [row for context in command.get("formal_context") or [] for row in context.get("rows") or []
                               if isinstance(row, dict) and row.get("relation_type") == "ledger_identity_candidates"]
                ledger_ids = {_pending_fact_value(field, identifier) for row in ledger_rows for identifier in row.get("ids") or []}
                viable = {_pending_fact_value(field, reading) for reading in readings} & ledger_ids
                excluded = _same_document_confirmed_crystal_ids(command, collection=collection,
                    index=index, risks=all_unresolved_risks) if field == "crystal_id" else {}
                viable -= set(excluded)
                if field == "crystal_id":
                    row_weight = command["payload"][collection][index].get("weight_g")
                    known = {_pending_fact_value("crystal_id", identifier): Decimal(str(weight))
                             for row in ledger_rows for identifier, weight in (row.get("weights") or {}).items()}
                    if row_weight is not None:
                        # A same-event cross-source reading needs the ledger's own
                        # weight as corroboration; no stated weight is no proof.
                        strict = observed.get("independent_reading") not in (None, "")
                        viable = {choice for choice in viable
                                  if (choice in known or not strict)
                                  and (choice not in known or known[choice] == Decimal(str(row_weight)))}
                if field == "weight_g":
                    crystal_id = command["payload"][collection][index].get("crystal_id")
                    ledger_weights = {canonical_decimal_text(weight, notation="normalized", signed_zero=True) for row in ledger_rows
                                      for identifier, weight in (row.get("weights") or {}).items()
                                      if _pending_fact_value("crystal_id", identifier) == _pending_fact_value("crystal_id", crystal_id)}
                    viable = {canonical_decimal_text(reading, notation="normalized", signed_zero=True) for reading in readings if isinstance(reading, (int, float, Decimal))} & ledger_weights
                confirmed = [(choice, confirmation) for choice in sorted(viable)
                    for confirmation in _independent_text_confirmation(command=command, prior_catalog=old_catalog,
                        field=f"{collection}[{index}].{field}", expected=float(choice) if field == "weight_g" else choice,
                        image_refs=risk.get("source_refs") or [])]
                confirmations = []
                if len({choice for choice, _ in confirmed}) == 1:
                    selected = confirmed[0][0]
                    value = float(selected) if field == "weight_g" else selected
                    confirmations = [confirmation for _, confirmation in confirmed]
                # Every actual visual reading participates. A different ledger
                # weight does not make an existing identifier disappear.
                if field in {"crystal_id", "weight_g"} and _pending_fact_value(field, value) in viable and confirmations:
                    command["payload"][collection][index][field] = value
                    audit = {"basis": "independent_source_and_ledger", "field": risk["field"],
                             "original_value": observed.get("primary"), "visual_readings": readings,
                             "selected": value, "image_source_refs": list(risk.get("source_refs") or []),
                             "independent_sources": confirmations, "ledger_candidates": sorted(viable),
                             "ledger_as_of": sorted({str(row["as_of"]) for row in ledger_rows if row.get("as_of")}),
                             "same_document_exclusions": excluded}
                    old_evidence.setdefault("deterministic_normalizations", []).append(audit)
                    note = f"{risk['field']} 原读数{readings}，独立来源{confirmations[0]['source_ref']}（{confirmations[0]['source_form']}）明确写{value}，台账存在；" + "；".join(f"{identifier}已是本单第{row_index+1}行，排除" for identifier, row_index in excluded.items() if identifier in {_pending_fact_value(field, x) for x in readings}) + "；自动纠正。"
                    command["payload"]["notes"] = "；".join(filter(None, (command["payload"].get("notes"), note)))
                    continue
                risk["observed_value"] = {**observed, "accumulated_source_readings": accumulated,
                    "independent_text_evidence": confirmations, "existing_visual_ledger_candidates": sorted(viable)}
        risks.append(risk)
    # New unresolved risks remain visible on the original case. Indexed risk
    # fields are remapped to the original item ordering before projection.
    for risk in remapped_incoming_risks:
        if risk.get("code") == "visual_value_conflict" and any(
                audit.get("basis") == "independent_source_and_ledger"
                and audit.get("field") == risk.get("field")
                and set(risk.get("source_refs") or []).issubset(audit.get("image_source_refs") or [])
                for audit in old_evidence.get("deterministic_normalizations") or []):
            # Recompiling the same ambiguous photograph cannot resurrect the
            # field dispute just closed by its independent original evidence.
            continue
        if risk.get("code") == "source_text_conflict" and any(
                audit.get("basis") == "independent_source_and_ledger" and audit.get("field") == risk.get("field")
                and (named := {_pending_fact_value("crystal_id", value) for value in find_crystal_ids(
                    json.dumps([risk.get("observed_value"), risk.get("formal_context_summary")], ensure_ascii=False))})
                and named <= {_pending_fact_value("crystal_id", value) for value in [*(audit.get("visual_readings") or []), audit.get("selected")] if value}
                for audit in old_evidence.get("deterministic_normalizations") or []):
            # The same pair the audit just decided; any other reading stays.
            continue
        if risk not in risks:
            risks.append(risk)
    return command, tuple(risks)


def _risk_signature(risk: Mapping[str, Any]) -> tuple[str, str]:
    """Same risk in raw Owner-preview form and in projected Review form.

    A re-projected Review can lose the audit summary, so
    only the code and the asked field identify it.
    """
    return (str(risk.get("code") or ""), str(risk.get("field") or ""))


def _owner_writer_risks(preview: Any) -> list[Mapping[str, Any]]:
    """Risks raised by the Owner writer itself in one preview.

    A blocked preview has a writer result only when the candidate carried no
    risk of its own, so every risk in it is an Owner rejection.
    """
    if isinstance(preview, Mapping):
        result, risks = preview.get("preview_result"), preview.get("risks")
    else:
        result, risks = getattr(preview, "preview_result", None), getattr(preview, "risks", None)
    if result is None:
        return []
    return [risk for risk in risks or () if isinstance(risk, Mapping)]


def _formal_state_signatures(risks: Iterable[Any] | None) -> set[tuple[str, str]]:
    """按正式数据判出的题（定义属关联/负责方类，如目录里认不出唯一产品）。

    说的是当时的目录和台账，不是原图原话；和写入时的拒绝一样由当前负责方重判，不随旧单带走。
    """
    return {_risk_signature(risk) for risk in risks or () if isinstance(risk, Mapping)
            and REVIEW_RISK_DEFINITIONS.get(str(risk.get("code") or ""), {}).get("category") in {"relation", "owner"}}


def _owner_writer_signatures(preview: Any) -> set[tuple[str, str]]:
    return {_risk_signature(risk) for risk in _owner_writer_risks(preview)}


def _owner_writer_reports(preview: Any) -> set[str]:
    """What the writer said, not just which field: a rerun whose writer now
    reports more (which item, which furnace) must refresh the question."""
    return {stable_json([risk.get("code"), risk.get("field"), risk.get("observed_value"),
                         risk.get("formal_context_summary")]) for risk in _owner_writer_risks(preview)}


async def _owner_writer_risk_signatures(db: AsyncSession, decision: DecisionRecord) -> set[tuple[str, str]]:
    """Owner rejections anywhere in this Review's bounded supersede ancestry."""
    signatures: set[tuple[str, str]] = set()
    seen: set[str] = set()
    current: DecisionRecord | None = decision
    for _ in range(20):
        if current is None or current.decision_id in seen:
            break
        seen.add(current.decision_id)
        payload = _json_value(current.decision_json)
        payload = payload if isinstance(payload, dict) else {}
        signatures |= _owner_writer_signatures(payload.get("owner_preview") or {})
        parent = current.supersedes_decision_id or payload.get("supersedes_decision_id")
        current = (await get_decision(parent)) if parent else None
    return signatures


async def _processor_carryover(db: AsyncSession, record_type: str, prior: Mapping[str, Any],
                               incoming: Mapping[str, Any], business_date: date) -> Decimal | None:
    """两边投入总重不同时才去读加工方账上的余料（读法由单据目录声明）。"""

    left, right = _input_total(prior), _input_total(incoming)
    if left is None or right is None or left == right:
        return None
    rule = document_catalog().existing_document_catalog().rule_for(record_type)
    if rule is None or rule.processor_carryover is None:
        return None
    return await rule.processor_carryover(db, payloads=(prior, incoming), business_date=business_date)


async def supplement_pending_fact_candidate(db: AsyncSession, *, candidate: Any,
                                          review_id: int | None = None,
                                          supplementary_review_id: int | None = None,
                                          current_preview: Any = None) -> Any:
    """Read/merge at the single execution boundary; no second business writer.

    ``current_preview`` is the current Owner preview of ``candidate``; an
    unchanged replay keeps a Review only while it still shows the same Owner
    rejection.
    """
    if candidate.effect != "write" or is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        return candidate
    incoming = candidate.command
    # A typed plan already produced by this entry uses its exact target and
    # both immutable Review snapshots at the formal projection CAS below.
    if isinstance((incoming.get("evidence") or {}).get("pending_fact_supplement"), dict):
        return candidate
    own_ids = tuple(int(ref.split(":", 1)[1]) for ref in candidate.source_refs if ref.startswith("wechat:") and ref.split(":", 1)[1].isdigit())
    business_date = _as_date(candidate.business_date)
    if not own_ids or business_date is None or any(isinstance((incoming.get("evidence") or {}).get(key), dict) for key in CORRECTION_EVIDENCE_KEYS):
        return candidate
    messages = list((await load_source_messages(db, own_ids)).values())
    if len(messages) != len(own_ids) or len({m.group_name for m in messages}) != 1:
        return candidate
    if any(isinstance(state := _json_value(m.parsed_data_json), dict) and state.get("_source_recall") for m in messages):
        return candidate
    if any(_PENDING_REPEAT_INTENT.search(m.content or "") for m in messages):
        return candidate
    group = messages[0].group_name
    # 先取这个群这一天的群消息，再按消息号查开着的同类审核单（审核单号从新到旧，最多 101 张）。
    day_start = datetime.combine(business_date, datetime.min.time())
    day_messages = {int(m.id): m for m in await list_source_messages(
        db, groups=(group,), since=day_start, until=day_start + timedelta(days=1))}
    rows = [(review, day_messages[int(review.wechat_message_id)]) for review in await list_reviews(
        "wechat", types=[candidate.record_type], statuses=["pending"], source_ids=sorted(day_messages),
        newest_first=True, limit=101,
    )] if day_messages else []
    if len(rows) > 100:
        return PendingFactEvidenceAmbiguous(tuple(review.id for review, _ in rows), "search_budget_exceeded")
    matches = []
    for review, message in rows:
        if review.reviewer not in {None, "business_agent_semantic_runtime"} or review.final_data_json:
            continue
        parsed = _json_value(message.parsed_data_json)
        if (isinstance(parsed, dict) and parsed.get("_source_recall")) or _PENDING_REPEAT_INTENT.search(message.content or ""):
            continue
        payload = _json_value(review.suggested_data_json)
        if not isinstance(payload, dict):
            continue
        # 按决定号取出来，助手、单据种类、待审、review 动作在程序里核（和原来 where 那几条一样）。
        original = await get_decision(payload.get("decision_id"))
        if original is not None and not (
                original.agent_name == candidate.agent_name and original.record_type == candidate.record_type
                and original.state == "review_pending" and original.action == "review"):
            original = None
        if original is None:
            continue
        case_payload = await read_resident_case(f"REV-{review.id}", scope="codex_patrol") or {}
        answered = isinstance(case_payload, dict) and (case_payload.get("latest_answer") or case_payload.get("answer_status") in {"queued", "consumed"})
        original_payload = _json_value(original.decision_json)
        command = (original_payload or {}).get("owner_command")
        editable = payload.get("editable_owner_command") or {}
        if (not isinstance(command, dict) or not isinstance(command.get("payload"), dict)
                or any(editable.get(key) != command.get(key) for key in ("payload", "evidence", "source_refs"))):
            continue
        prior_ids = [int(ref.split(":", 1)[1]) for ref in command.get("source_refs") or [] if ref.startswith("wechat:") and ref.split(":", 1)[1].isdigit()]
        if not prior_ids:
            continue
        prior_messages = list((await load_source_messages(db, prior_ids)).values())
        if len(prior_messages) != len(prior_ids) or any(m.group_name != group or (isinstance(state := _json_value(m.parsed_data_json), dict) and state.get("_source_recall")) for m in prior_messages):
            continue
        old_media = _main_fact_media_hashes(command, candidate.record_type)
        new_media = _main_fact_media_hashes(incoming, candidate.record_type)
        carryover = await _processor_carryover(db, candidate.record_type, command["payload"], incoming["payload"], business_date)
        alignment = pending_fact_row_alignment(record_type=candidate.record_type, prior=command["payload"], incoming=incoming["payload"], prior_risks=payload.get("risks") or [], same_media=bool(old_media & new_media), carryover_g=carryover)
        if alignment is not None:
            matches.append((review, original, command, alignment, payload, bool(answered), carryover))
    supplementary = None
    own = [match for match in matches if set(match[2].get("source_refs") or []) <= set(candidate.source_refs)]
    if review_id is None and supplementary_review_id is None and len(own) == 1 and len(matches) == 2:
        # 后到的来源自己已有一张开着的审核单，又唯一对上另一张更早的：并进那一张，关掉自己这张。
        supplementary, matches = own[0][0], [match for match in matches if match is not own[0]]
    elif review_id is not None or supplementary_review_id is not None:
        requested = {review_id, supplementary_review_id}
        if None in requested or len(requested) != 2 or {match[0].id for match in matches} != requested:
            return PendingFactEvidenceAmbiguous(tuple(row[0].id for row in matches))
        supplementary = next(match[0] for match in matches if match[0].id == supplementary_review_id)
        matches = [match for match in matches if match[0].id == review_id]
    if len(matches) != 1:
        if len(matches) > 1:
            # No arbitrary target selection and no silent adoption while
            # more than one human-visible case may own this fact.
            return PendingFactEvidenceAmbiguous(tuple(row[0].id for row in matches))
        return candidate
    review, original, prior, alignment, payload, answered, carryover = matches[0]
    # Owner rejections in the Review describe formal state at that preview,
    # not source facts: never carry them; the current Owner re-decides below.
    owner_signatures = await _owner_writer_risk_signatures(db, original) | _formal_state_signatures(payload.get("risks"))
    prior_risks = [risk for risk in payload.get("risks") or [] if _risk_signature(risk) not in owner_signatures]
    stale_owner_risks = {_risk_signature(risk) for risk in payload.get("risks") or []} & owner_signatures
    command, risks = merge_pending_fact_commands(prior=prior, incoming=incoming, prior_risks=prior_risks, incoming_risks=candidate.business_risks, alignment=alignment, carryover_g=carryover)
    prior_catalog = (prior.get("evidence") or {}).get("source_catalog") or {}
    incoming_catalog = (incoming.get("evidence") or {}).get("source_catalog") or {}
    if (set(candidate.source_refs).issubset(prior.get("source_refs") or [])
            and all((incoming_catalog.get(ref) or {}).get("source_sha256")
                    and (incoming_catalog.get(ref) or {}).get("source_sha256") == (prior_catalog.get(ref) or {}).get("source_sha256")
                    and (incoming_catalog.get(ref) or {}).get("source_form") == (prior_catalog.get(ref) or {}).get("source_form") for ref in candidate.source_refs)
            and all(item in (prior.get("evidence") or {}).get("field_evidence", []) for item in command["evidence"]["field_evidence"])
            and command["payload"] == prior["payload"] and tuple(risks) == tuple(prior_risks)
            and (not stale_owner_risks or _owner_writer_signatures(current_preview) | _formal_state_signatures(
                current_preview.get("risks") if isinstance(current_preview, Mapping)
                else getattr(current_preview, "risks", None)) == stale_owner_risks)
            and _owner_writer_reports(current_preview)
            == _owner_writer_reports((_json_value(original.decision_json) or {}).get("owner_preview") or {})):
        # Same facts, and the current Owner still raises exactly the rejection
        # the Review already shows: keep the case without a new decision.
        return PendingFactEvidenceReplay(original)
    if answered:
        return PendingFactEvidenceAmbiguous((review.id,))
    command["runtime_fingerprint"] = candidate.runtime_fingerprint
    command.pop("command_hash", None)
    command.pop("_normalization_risks", None)
    command["evidence"]["pending_fact_supplement"] = {"review_id": review.id, "decision_id": original.decision_id,
        "expected_review_sha256": hashlib.sha256(review.suggested_data_json.encode()).hexdigest(),
        "added_source_refs": [ref for ref in candidate.source_refs if ref not in prior["source_refs"]]}
    if supplementary is not None:
        command["evidence"]["pending_fact_supplement"].update(
            supplementary_review_id=supplementary.id,
            expected_supplementary_review_sha256=hashlib.sha256(supplementary.suggested_data_json.encode()).hexdigest())
    evidence_hash = hashlib.sha256(stable_json(command["evidence"]).encode()).hexdigest()
    command["idempotency_key"] = "business-agent-semantic-v1:" + hashlib.sha256(stable_json({"observation_key": command["observation_key"], "evidence_hash": evidence_hash}).encode()).hexdigest()
    typed = OwnerCommandV1.from_mapping(command, agent_name=candidate.agent_name)
    return replace(candidate, source_key=original.source_key, source_refs=tuple(command["source_refs"]),
                   observation_key=command["observation_key"], idempotency_key=command["idempotency_key"], command=typed,
                   command_hash=hashlib.sha256(stable_json(typed).encode()).hexdigest(), evidence_hash=evidence_hash,
                   business_risks=risks)


def _json_value(raw: Any) -> Any:
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None



async def _with_source_identity(
    db: AsyncSession,
    catalog: ExistingDocumentCatalog,
    *,
    own_source_ids: frozenset[int],
    documents: list[FormalDocument],
) -> tuple[frozenset[str], list[FormalDocument]]:
    """同一原图（字节/媒体号相同）即同一张单据：把原图身份并入外部单号。"""

    if catalog.source_identity_tokens is None or not own_source_ids:
        return frozenset(), documents
    message_ids = set(own_source_ids).union(
        *(document.source_message_ids for document in documents)
    )
    tokens: dict[int, frozenset[str]] = {}
    for message in (await load_source_messages(db, message_ids)).values():
        if message.msg_type != "image":
            continue
        tokens[int(message.id)] = frozenset(
            normalized_identifier(f"IMG{token}")
            for token in catalog.source_identity_tokens(message)
        ) - {""}
    own = frozenset().union(*(tokens.get(value, frozenset()) for value in own_source_ids))
    shared = {
        document.document_id: matched
        for document in documents
        if not document.same_source
        and (
            matched := own
            & frozenset().union(
                *(tokens.get(value, frozenset()) for value in document.source_message_ids)
            )
        )
    }
    # 只在唯一一张单据共用原图时才据此认定；多张共用（如同一张上下文图）不作数。
    if len(shared) != 1:
        return frozenset(), documents
    (document_id, matched), = shared.items()
    return matched, [
        replace(document, identifiers=document.identifiers | matched)
        if document.document_id == document_id
        else document
        for document in documents
    ]


async def _hint_text(
    db: AsyncSession,
    *,
    agent_name: str,
    source_ids: frozenset[int],
) -> str:
    if not source_ids or is_semantic_agent_of_kind(agent_name, "mail"):
        return ""
    found = await load_source_messages(db, source_ids)
    contents = [found[number].content for number in sorted(found) if found[number].msg_type == "text"]
    return "\n".join(str(value or "") for value in contents)


def _as_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _key_values_uncertain(
    rule: ExistingDocumentRule,
    risks: Iterable[Mapping[str, Any]],
) -> bool:
    for risk in risks:
        field = str(risk.get("field") or "")
        if str(risk.get("code") or "") in READING_RISK_CODES and (
            field.startswith(rule.line_collection)
            or re.split(r"[.\[]", field, maxsplit=1)[0] in rule.identifier_fields
        ):
            return True
    return False


async def _registered_on_any_document(
    db: AsyncSession,
    catalog: ExistingDocumentCatalog,
    rule: ExistingDocumentRule,
    payload: Mapping[str, Any],
    own_source_ids: frozenset[int],
) -> ExistingDocumentMatch | None:
    """只有外部单号、没有自己明细的来源（如运单存根）：单号已登记在任何一类正式单据上
    （不只本类），且只登记在一张上，就是那张单据的补充证据。"""

    if any(row for row in payload.get(rule.line_collection) or () if isinstance(row, dict)):
        return None
    wanted = frozenset(normalized_identifier(payload.get(name)) for name in rule.identifier_fields) - {""}
    if not wanted:
        return None
    hits: dict[tuple[str, int], FormalDocument] = {}
    for other in catalog.rules:
        found: list[FormalDocument] = []
        if other.relation_type == rule.relation_type and other.document_loader is not None:
            continue  # 本类自己的加载器已在本类判定里查过
        if other.document_loader is not None:
            found = [document for document in await other.document_loader(
                db, business_date=None, window_days=other.window_days, identifiers=wanted,
                own_source_ids=own_source_ids,
            ) if document.identifiers & wanted and not document.same_source]
        elif other.formal_identifiers is not None:
            found = [FormalDocument(relation_type=other.relation_type, document_type=other.document_types[0],
                                    document_id=int(document_id), business_date=None, identifiers=frozenset(ids))
                     for document_id, ids in (await other.formal_identifiers(db, wanted)).items()]
        for document in found:
            hits[(document.relation_type, int(document.document_id))] = document
    # 落在本类单据上的由本类的写入方认（它还要挂证据）；这里只接别类单据上的。
    if len(hits) != 1 or next(iter(hits.values())).relation_type == rule.relation_type:
        return None
    document, = hits.values()
    return ExistingDocumentMatch(
        "supplement", "identifier", document,
        f"外部单号已登记在既有正式单据 {document.relation_type} #{document.document_id} 上，"
        "本来源只作其补充证据。",
    )


async def _match_recorded_source(db, *, candidate, command, risks):
    """先认当前正式版本及来源子单据，再考虑新的前序关系。"""
    from backend.modules.trade_core.public import processing_output_state
    from .business_agent_source_correction_service import exact_source_human_review_commands
    from .business_agent_registry import owner_command_contract_schema_for_record

    payload = command.get("payload") or {}
    rule = document_catalog().existing_document_catalog().rule_for(candidate.record_type)
    evidence = command.get("evidence") or {}
    evidence.pop("reused_owner_confirmation", None)
    if rule is None or rule.line_key is None or any(
            isinstance(evidence.get(key), dict) for key in CORRECTION_EVIDENCE_KEYS):
        return None
    own_ids = frozenset(int(value) for value in command.get("source_message_ids") or []
        if str(value).isdigit())
    direction = str(payload.get("direction") or "")
    types = tuple(kind for event, kind in rule.source_document_types if event == direction)
    if rule.source_document_types and not types:
        return None
    def source_rows(value):
        return next((value[key] for key in (rule.line_collection, "entries", "items", "lines")
            if isinstance(value.get(key), list) and value[key]), [])
    # Native source readers have already handled their types in match_existing_document.
    # A missing legacy binding must never become evidence that a document is new.
    # 本类声明了正式单据加载器的，加载器就是它在 ERPNext 上的原生查法（贵金属按重类读库存凭证及其来源消息号，同来源的不看时间窗全列）：
    # 查过就算数，交回下面的本类查重（同来源认回、同单号、相近日期数量这些防线照旧），查空就是新单。
    # 为什么：贵金属外发、回库没声明原生来源读法，原来走到这里一律回“缺少原生查法”，每一张新的外发/回库单都被当成重复身份转人工，
    # 正式站和旧单回测都一样（20783，12-09 #3668 评论 7535356628）。没声明加载器的类型照旧拦。
    if own_ids:
        if rule.document_loader is not None:
            return None
        return ExistingDocumentMatch("amend", "formal_source_unavailable", detail_zh=
            "这类单据的历史来源缺少原生查法，无法确认是否已经登记，请核对原单。")

    ids: list[tuple[int, str]] = []
    documents: list[FormalDocument] = []
    cancelled: list[FormalDocument] = []
    owner_matches: list[int] = []
    if ids and not documents:
        return ExistingDocumentMatch("amend", "cancelled_source", cancelled[0],
            "本来源的正式单据已撤销，不能因重新识别另建身份或恢复旧单。")
    if documents and not rule.source_document_types and not rule.fact_fields:
        return ExistingDocumentMatch("recorded", "formal_source_owner", documents[0],
            "本来源已有正式单据，须由原负责人认回原明细；不能重复登记或改写。",
            related_documents=tuple(documents))
    if len(owner_matches) == 1:
        matched = next(document for document in documents if document.document_id == owner_matches[0])
        return ExistingDocumentMatch("same_source", "formal_source_owner", matched,
            "原负责人已核对本来源当前单据内容一致；保留原明细及关联，不重复写入。")
    rows = [row for row in source_rows(payload) if isinstance(row, dict)]
    def totals(items, fields, *, additive=False):
        values = {}
        for row in items:
            key = rule.line_key(row)
            numbers = [finite_decimal(row.get(field)) for field in fields if row.get(field) is not None]
            if not key or (fields and (not numbers or any(value is None for value in numbers))):
                return None
            value = sum(numbers, Decimal(0)) if additive else (numbers[0] if numbers else Decimal(0))
            values[key] = values.get(key, Decimal(0)) + value
        return values
    observed = totals(rows, rule.line_measure_fields)
    formal_rows = [row for document in documents for row in document.rows]
    for row in rows:
        prior = [other for other in formal_rows if rule.line_key(row) == rule.line_key(other)]
        original = next((item for item in source_rows(candidate.command.get("payload") or {})
            if rule.line_key(item) == rule.line_key(row)), {})
        if len(prior) == 1 and "output_treatment_state" in row and not original.get("output_treatment_state"):
            row["output_treatment_state"] = processing_output_state(row.get("processing_operation"),
                confirmed=row.get("confirmed_output_treatment_state"),
                default=prior[0].get("output_treatment_state", row["output_treatment_state"]))
    recorded = totals(formal_rows, rule.source_measure_fields or rule.formal_measures(),
        additive=bool(rule.source_measure_fields))
    matched = tuple(document for document in documents
        if any(rule.line_key(row) in (observed or {}) for row in document.rows))
    # 同一条消息按规格拆成几张单据时逐行认：只记了别的规格，不是这几行的原单，照新的一笔走。
    if observed and documents and not matched and not any(
            rule.line_key(row) in observed for document in cancelled for row in document.rows):
        return None
    prior_answers = []
    for source_id in sorted(own_ids):
        prior_answers.extend(await exact_source_human_review_commands(db, message_id=source_id,
            record_type=candidate.record_type, business_date=candidate.business_date,
            source_key=command["source_key"], source_refs=tuple(command.get("source_refs") or ()),
            source_catalog=evidence.get("source_catalog") or {}))
    answer = next((answer for answer in prior_answers
        if (answer.get("payload") or {}).get("direction", "") == direction and observed
        and totals(source_rows(answer.get("payload") or {}), rule.line_measure_fields) == observed), None)
    confirmed = answer is not None
    if confirmed:
        properties = owner_command_contract_schema_for_record(candidate.record_type)["properties"]["payload"]["properties"]
        restored = {}
        for key, value in answer["payload"].items():
            if key not in properties or key in {"formal_context", "source_message_ids", "source_refs"}:
                continue
            item_fields = properties[key].get("items", {}).get("properties")
            if isinstance(value, list) and item_fields is not None:
                value = [{**next((row for row in payload.get(key) or [] if rule.line_key(row) == rule.line_key(old)), {}),
                    **{field: value for field, value in old.items() if field in item_fields}} for old in value]
            restored[key] = deepcopy(value)
        payload.update(restored)
        command["evidence"]["reused_owner_confirmation"] = {
            **answer["evidence"]["correction_original_authority"], "fields": sorted(restored)}
        rows = [row for row in source_rows(payload) if isinstance(row, dict)]
    if not ids:
        wanted = frozenset(normalized_identifier(payload.get(field)) for field in rule.identifier_fields) - {""}
        if confirmed and wanted and rule.formal_identifiers is not None:
            linked = await rule.formal_identifiers(db, wanted)
            if len(linked) == 1:
                return None
        return (ExistingDocumentMatch("amend", "confirmed_source_unlinked", detail_zh=
            "已复用本来源所有者确认，但尚未认回唯一正式单据及原关联；请确认关联，不重复询问已答的事实，也不新增单据。")
            if confirmed else None)
    fact_fields = [(field, field) for field in rule.fact_fields]
    if not confirmed:
        fact_fields.extend((field, formal) for event, field, formal in rule.source_fact_fields if event == direction)
    def fact_value(value):
        # 和内核同一口径：没写、空、合同里的 "unknown"（来源没说）都不拿来比。
        if value is None or str(value).strip() in {"", "unknown"}:
            return None
        number = finite_decimal(value)
        return number if number is not None else str(value).strip()
    conflict = any(stated != kept
        for row in rows for other in formal_rows if rule.line_key(row) == rule.line_key(other)
        for field, formal in fact_fields
        for stated, kept in ((fact_value(row.get(field)), fact_value(other.get(formal))),)
        if stated is not None and kept is not None)
    if not confirmed and direction == "return_inbound":
        for quality in dict(rule.source_quality_fields):
            incoming = totals([row for row in rows if (row.get("quality") or "good") == quality], rule.line_measure_fields)
            prior = totals(formal_rows, tuple(field for kind, field in rule.source_quality_fields if kind == quality), additive=True)
            conflict = conflict or incoming is None or prior is None or any(
                (incoming or {}).get(key, 0) != (prior or {}).get(key, 0) for key in observed or {})
    if (observed and recorded and matched and not conflict
            and all(key in recorded and abs(value - recorded[key]) <= rule.measure_tolerance
                for key, value in observed.items())):
        return ExistingDocumentMatch("same_source", "formal_source_snapshot", matched[0],
            "已认回本来源当前正式单据及原关联，保留已确认的拆分、质量和产出状态；不重复写入。",
            related_documents=matched)
    if documents and not rule.source_document_types and (not observed or not recorded):
        return ExistingDocumentMatch("recorded", "formal_source_owner", documents[0],
            "本来源已有正式单据，须由原负责人认回原明细；不能重复登记或改写。",
            related_documents=tuple(documents))
    return ExistingDocumentMatch("amend", "formal_source_conflict", (matched or tuple(documents) or tuple(cancelled))[0],
        "本来源已有正式或已撤销单据，本次规格、数量或状态与原记录对不上；保留原关联，请核实。")


async def match_existing_document(
    db: AsyncSession,
    *,
    candidate: Any,
    command: dict[str, Any],
    risks: Iterable[Mapping[str, Any]] = (),
) -> ExistingDocumentMatch | None:
    """Owner preview entry; None when not catalogued or key values are uncertain."""

    if candidate.record_type == "processing_tasks":
        from .business_agent_source_correction_service import exact_source_owner_commands

        matched = await compiler_policy().owner.match_recorded_processing_task(
            db, command=command, candidate=candidate, read_prior_commands=exact_source_owner_commands,
        )
        if matched is not None:
            return matched
    spec = document_catalog().spec_for(str(candidate.record_type or ""))
    if spec is not None and spec.native_source_reader is not None:
        from backend.kernel.runtime.public import SourceKey

        evidence = command.get("evidence") or {}
        if any(isinstance(evidence.get(key), dict) for key in CORRECTION_EVIDENCE_KEYS):
            return None
        own_ids = frozenset(int(value) for value in command.get("source_message_ids") or () if str(value).isdigit())
        if not own_ids:
            return None
        rows = await spec.native_source_reader(
            db, doc_type=spec.doc_type, sources=[SourceKey("msg", str(value)) for value in sorted(own_ids)],
            payload=command.get("payload") or {},
        )
        documents = tuple(FormalDocument(
            spec.doc_type, row["doctype"], row["name"], _as_date(row.get("posting_date")),
            same_source=True, source_message_ids=own_ids,
        ) for row in rows if row["docstatus"] == 1)
        if documents:
            return ExistingDocumentMatch("recorded", "erpnext_formal_source", documents[0],
                "ERPNext 已有同来源正式单据，请由原负责方核对内容。", related_documents=documents)
        if rows:
            row = rows[0]
            document = FormalDocument(spec.doc_type, row["doctype"], row["name"], _as_date(row.get("posting_date")))
            return ExistingDocumentMatch("amend", "cancelled_source", document,
                "ERPNext 上同来源单据已撤销，请走正式更正。")
        if spec.native_identifier_reader is not None:
            candidates = await spec.native_identifier_reader(db, payload=command.get("payload") or {})
            if candidates:
                refs = tuple(FormalDocument(spec.doc_type, row["doctype"], row["name"],
                                            _as_date(row.get("posting_date"))) for row in candidates)
                return ExistingDocumentMatch("amend", "erpnext_identifier", refs[0],
                    "ERPNext 上已有这个号码，请核对要关联的原凭证。", related_documents=refs)
        return None

    recorded = await _match_recorded_source(db, candidate=candidate, command=command, risks=risks)
    if recorded is not None:
        return recorded
    own = await _match_own_type(db, candidate=candidate, command=command, risks=risks)
    if own is not None and own.outcome != "new":
        return own
    catalog = document_catalog().existing_document_catalog()
    rule = catalog.rule_for(str(candidate.record_type or ""))
    payload = command.get("payload")
    if rule is None or not isinstance(payload, dict) or _key_values_uncertain(rule, risks):
        return own
    registered = await _registered_on_any_document(
        db, catalog, rule, payload,
        frozenset(int(value) for value in command.get("source_message_ids") or [] if str(value or "").isdigit()),
    )
    return registered or own


async def _match_own_type(
    db: AsyncSession,
    *,
    candidate: Any,
    command: dict[str, Any],
    risks: Iterable[Mapping[str, Any]] = (),
) -> ExistingDocumentMatch | None:
    # 没有启用模块在单据目录里声明匹配口径时，单据层不参与（不是错误）。
    catalog = document_catalog().existing_document_catalog()
    rule = catalog.rule_for(str(candidate.record_type or ""))
    payload = command.get("payload")
    if (
        rule is None
        # 未声明加载器的类型不参与预览查重（判定/加载都在域声明的目录里）。
        or rule.document_loader is None
        or not isinstance(payload, dict)
        or _key_values_uncertain(rule, risks)
    ):
        return None
    business_date = _as_date(payload.get("business_date")) or _as_date(
        command.get("business_date")
    )
    identifiers = frozenset(
        normalized_identifier(payload.get(name)) for name in rule.identifier_fields
    ) - {""}
    own_source_ids = frozenset(
        int(value)
        for value in command.get("source_message_ids") or []
        if str(value or "").isdigit()
    )
    documents = await rule.document_loader(
        db,
        business_date=business_date,
        window_days=rule.window_days,
        identifiers=identifiers,
        own_source_ids=own_source_ids,
    )
    if not documents:
        return NEW_DOCUMENT
    image_identifiers, documents = await _with_source_identity(
        db, catalog, own_source_ids=own_source_ids, documents=documents
    )
    evidence = command.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    human_authored = any(
        isinstance(evidence.get(key), dict) for key in HUMAN_AUTHORED_EVIDENCE_KEYS
    )
    correction = any(
        isinstance(evidence.get(key), dict) for key in CORRECTION_EVIDENCE_KEYS
    )
    return decide_existing_document(
        rule=rule,
        catalog=catalog,
        rows=[
            row
            for row in payload.get(rule.line_collection) or []
            if isinstance(row, dict)
        ],
        identifiers=identifiers | image_identifiers,
        business_date=business_date,
        documents=documents,
        hint_text=await _hint_text(
            db,
            agent_name=str(candidate.agent_name or ""),
            source_ids=own_source_ids,
        ),
        allow_amend=not human_authored,
        allow_same_source=not correction,
        carryover_g=_stated_carryover(payload),
    )


def _stated_carryover(payload: Mapping[str, Any]) -> Decimal | None:
    """来源写明的加工方上批余料：余料栏，或投入算式里的 processor_carryover 一段。"""
    value = finite_decimal(payload.get("carryover_residual_weight_g"))
    if value is None:
        value = next((finite_decimal(row.get("weight_g")) for row in payload.get("input_components") or []
                      if isinstance(row, Mapping) and row.get("role") == "processor_carryover"), None)
    return value


# ---------------------------------------------------------------- AI 认已有单据
# 编译阶段（落库前）按服务端绑定的正式关系查询结果认已有单据：精确外部单号的查询结果
# （查空也算）优先于按客户的宽查询；精确单号对不上、查到的旧单又都已有自己的运单或
# 已不走默认快递时，旧单不是候选，按新的一笔。各域只声明行身份字段与匹配键字段。

# 物流要求本身不走默认快递：这类旧单不会再等一张快递面单。
SHIPMENT_SETTLED_LOGISTICS_REQUIREMENTS = frozenset({"no_sf", "pickup", "other_carrier"})


def compact_identifier(value: Any) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def bound_relation_results(
    candidate: Mapping[str, Any], tool_bundle: Mapping[str, Any] | None, *, relation_type: str,
) -> list[dict[str, Any]]:
    """本候选、本来源由服务端绑定的正式关系查询结果（保留查空的精确查询）。"""

    from .semantic_fact_helpers import SERVER_CONTEXT_BINDING_ORIGIN

    candidate_ref = str(candidate.get("candidate_ref") or "")
    source_refs = {str(item) for item in candidate.get("source_refs") or [] if str(item)}
    if not candidate_ref:
        return []
    return [
        result for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict)
        and result.get("binding_origin") == SERVER_CONTEXT_BINDING_ORIGIN
        and str(result.get("relation_type") or "") == relation_type
        and candidate_ref in {str(value) for value in result.get("candidate_refs") or []}
        and str(result.get("source_ref") or "") in source_refs
    ]


def bound_relation_rows(
    candidate: Mapping[str, Any], tool_bundle: Mapping[str, Any] | None, *, relation_type: str, id_field: str,
) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for result in bound_relation_results(candidate, tool_bundle, relation_type=relation_type):
        for row in result.get("rows") or []:
            if not isinstance(row, dict):
                continue
            row_id = str(row.get(id_field) or "")
            if row_id:
                rows[row_id] = {**rows.get(row_id, {}), **{key: value for key, value in row.items()
                                                          if value is not None or key not in rows.get(row_id, {})}}
    return list(rows.values())


def row_awaits_shipment(row: Mapping[str, Any], identifiers: Iterable[Mapping[str, Any]]) -> bool:
    """旧单是否仍可能是本次发货的候选（还没发货）。

    已有自己的运单（且不是本次原件上的运单）、或物流要求不走默认快递的旧单已经发完，
    不是候选。历史查询结果未带运单字段时无法证明已发货，按候选保留，照旧提问。
    """

    if "own_waybill_nos" not in row:
        return True
    current = {compact_identifier(item.get("value")) for item in identifiers if item.get("kind") == "sf_waybill"}
    if any(compact_identifier(waybill) not in current for waybill in row.get("own_waybill_nos") or []):
        return False
    return str(row.get("logistics_requirement") or "") not in SHIPMENT_SETTLED_LOGISTICS_REQUIREMENTS


def select_relation_rows(
    rows: list[dict[str, Any]],
    *,
    bound_results: list[dict[str, Any]],
    identifiers: Iterable[Mapping[str, Any]],
    id_field: str,
    identifier_fields: Mapping[str, str],
) -> tuple[str, list[dict[str, Any]], list[Mapping[str, Any]]]:
    """按原件上的精确外部单号筛已绑定的正式关系行。

    返回 ``(结论, 行, 未核实的单号)``：``new`` 旧单都不是候选、按新的一笔；
    ``ambiguous`` 原件单号未全部核实、要问人；``rows`` 剩下的候选行。
    ``identifier_fields`` 是 {单号种类: 行上的字段}，由各域声明。
    """

    identifiers = list(identifiers)
    has_query_provenance = any("formal_query" in result for result in bound_results)
    exact_sets: list[set[int]] = []
    unmatched: list[Mapping[str, Any]] = []
    for identifier in identifiers:
        field = identifier_fields.get(str(identifier.get("kind") or ""))
        value = compact_identifier(identifier.get("value"))
        if field is None or identifier.get("confidence") != "exact" or not value:
            continue
        if has_query_provenance:
            queried = [result for result in bound_results
                       if compact_identifier((result.get("formal_query") or {}).get(field)) == value]
            if not queried:
                continue
            queried_ids = {str(row.get(id_field)) for result in queried for row in result.get("rows") or []}
            matches = {index for index, row in enumerate(rows) if str(row.get(id_field)) in queried_ids}
        else:
            # 历史查询结果没留查询来源：行上没有该字段时证明不了"精确查询为空"。
            if not any(field in row for row in rows):
                continue
            matches = {index for index, row in enumerate(rows) if value in {
                compact_identifier(part) for part in re.split(r"[,，;；/\s]+", str(row.get(field) or ""))}}
        exact_sets.append(matches)
        if not matches:
            unmatched.append(identifier)
    if rows and unmatched and not any(exact_sets) and not any(row_awaits_shipment(row, identifiers) for row in rows):
        return "new", [], unmatched
    if rows and unmatched:
        return "ambiguous", rows, unmatched
    if exact_sets:
        selected = set.intersection(*exact_sets) or set.union(*exact_sets)
        rows = [row for index, row in enumerate(rows) if index in selected]
    return "rows", rows, unmatched


# 模型在工具给出的正式候选里选关联对象：linked_formal_record 写成“类型:编号”，看过候选判断是新的一笔写 new，
# 理由写进 semantic_note。业务判断（补货还是正常发货、挂哪张原单、按什么价）交给模型；这里只核对所选对象在正式候选里。
MODEL_LINKED_RECORD_PATTERN = re.compile(r"^([a-z][a-z_]*):(\d+)$")
MODEL_NEW_RECORD = "new"


def model_linked_record(candidate: Mapping[str, Any]) -> str | None:
    """候选根上模型写的关联（“类型:编号”或 new）；没有或不是这两种返回 ``None``。"""

    for fact in candidate.get("facts") or []:
        if isinstance(fact, dict) and fact.get("field") == "linked_formal_record":
            value = str(fact.get("text_value") or fact.get("value") or "").strip()
            if value == MODEL_NEW_RECORD or MODEL_LINKED_RECORD_PATTERN.match(value):
                return value
    return None


def formal_candidate_refs(rows_by_type: Mapping[str, list[dict[str, Any]]], *,
                          id_fields: Mapping[str, str]) -> set[str]:
    """正式候选行能被选的对象：行本身，以及行上挂着的对象列表（如 ``return_cases`` 里的 ``sales_return_case_id``）。"""

    refs: set[str] = set()
    for relation_type, rows in rows_by_type.items():
        for row in rows:
            if row.get(id_fields[relation_type]) not in (None, ""):
                refs.add(f"{relation_type}:{row[id_fields[relation_type]]}")
            for nested in row.values():
                for item in nested if isinstance(nested, list) else []:
                    for key, value in item.items() if isinstance(item, dict) else ():
                        if key.endswith("_id") and isinstance(value, int) and not isinstance(value, bool):
                            refs.add(f"{key[:-3]}:{value}")
    return refs


def check_model_linked_record(candidate: Mapping[str, Any], rows_by_type: Mapping[str, list[dict[str, Any]]], *,
                              id_fields: Mapping[str, str]) -> dict[str, Any] | None:
    """模型判了关联：判新的一笔或所选对象在正式候选里就原样保留（不再按标识二次判断），不在就加一条疑问；没判返回 ``None``。"""

    linked = model_linked_record(candidate)
    if linked is None:
        return None
    # 新的一笔没有要核对的对象；和已有单据重复仍由负责方的已有单据核对挡住。
    if linked == MODEL_NEW_RECORD or linked in formal_candidate_refs(rows_by_type, id_fields=id_fields):
        return dict(candidate)
    output = deepcopy(dict(candidate))
    output.setdefault("uncertainties", []).append({
        "kind": "relation_ambiguous", "field": "linked_formal_record", "item_ref": None,
        "source_refs": list(candidate.get("source_refs") or []),
        "observed_value": {"linked_formal_record": linked},
        "detail": f"选的关联对象 {linked} 不在这条来源查到的正式候选里，请确认对应哪一条已有记录。",
    })
    return output


def has_repeat_intent(text: Any) -> bool:
    """The source states another pickup/payment/receipt, not the same one."""
    return bool(_PENDING_REPEAT_INTENT.search(str(text or "")))


def finalize_merged_candidate(*, kept: Any, incoming: Any, command: dict[str, Any],
                              risks: Iterable[Mapping[str, Any]], candidate_ref: str) -> Any:
    """Rebuild one compiled candidate from a merge-entry command (identity, hashes)."""
    command = deepcopy(command)
    command.pop("command_hash", None)
    command.pop("_normalization_risks", None)
    evidence_hash = hashlib.sha256(stable_json(command["evidence"]).encode()).hexdigest()
    command["idempotency_key"] = "business-agent-semantic-v1:" + hashlib.sha256(stable_json(
        {"observation_key": command["observation_key"], "evidence_hash": evidence_hash}).encode()).hexdigest()
    typed = OwnerCommandV1.from_mapping(command, agent_name=kept.agent_name)
    return replace(kept, candidate_ref=candidate_ref, source_refs=tuple(command["source_refs"]),
        idempotency_key=command["idempotency_key"], command=typed,
        command_hash=hashlib.sha256(stable_json(typed).encode()).hexdigest(), evidence_hash=evidence_hash,
        tool_trace_refs=tuple(dict.fromkeys((*kept.tool_trace_refs, *incoming.tool_trace_refs))),
        business_risks=tuple(risks))


__all__ = [
    "SHIPMENT_SETTLED_LOGISTICS_REQUIREMENTS",
    "bound_relation_results",
    "bound_relation_rows",
    "compact_identifier",
    "row_awaits_shipment",
    "select_relation_rows",
    "check_model_linked_record",
    "CONFLICT_RISK_CODE",
    "ZERO_WRITE_OUTCOMES",
    "FormalDocument",
    "decide_existing_document",
    "hint_date_references",
    "match_existing_document",
    "finalize_merged_candidate",
    "has_repeat_intent",
    "merge_pending_fact_commands",
    "pending_fact_row_alignment",
]


PROCESSOR_INPUT_CONTEXT_KEY = "processor_input_context"


async def collect_processor_input_context(db, *, semantic_payload, agent_name, source_catalog):
    """按已登记的料账读外发与前次余额；模型声明只用于定位，不提供正式值。"""
    from .business_agent_semantic_contract import materialize_semantic_batch

    catalog = document_catalog().existing_document_catalog()
    output = {}
    for raw in semantic_payload.get("candidates") or []:
        rule = catalog.rule_for(str(raw.get("record_type") or "")) if isinstance(raw, dict) else None
        if rule is None or (rule.processor_ledger_loader is None and
                (rule.processor_carryover is None or not rule.processor_outbound_types)):
            continue
        if rule.processor_ledger_loader is None and not any(isinstance(row, dict) and row.get("collection") == "input_components"
                for sibling in semantic_payload.get("candidates") or [] if isinstance(sibling, dict)
                and sibling.get("record_type") == raw.get("record_type") for row in sibling.get("items") or []):
            continue
        try:
            candidate = materialize_semantic_batch({**semantic_payload, "candidates": [raw],
                **({"effect_coverage": [row for row in semantic_payload["effect_coverage"]
                    if row.get("candidate_ref") == raw.get("candidate_ref")]} if "effect_coverage" in semantic_payload else {})},
                agent_name=agent_name, allowed_source_refs=tuple(source_catalog)).candidates[0]
        except ValueError:
            continue  # 候选形状由原编译入口独立隔离。
        # 和编译同一个时间口径：来源规则说“消息时间为准”时先换成消息日期再查料账，
        # 查的那天就是后面认角色时单据上的那天。
        payload = deepcopy(candidate.facts)
        source_time = source_time_for(compiler_policy().semantic.source_time_rules, candidate.source_refs, source_catalog)
        if source_time is not None:
            apply_message_time(payload, source_time)
        day = _as_date(payload.get("business_date") or semantic_payload.get("business_date"))
        if day is not None and rule.processor_ledger_loader is not None:
            output[candidate.candidate_ref] = {"unit": rule.processor_quantity_unit,
                "balance_scope": rule.processor_balance_scope,
                "material_ledger": await rule.processor_ledger_loader(db, payload=payload, business_date=day)}
            continue
        # 加工方是哪一家由模型从候选里选（formal_ref）；没选的不按名称另认。
        chosen = dict(candidate.formal_refs).get("processor_name") or ""
        if day is None or not chosen.startswith("party:"):
            continue
        party_id = int(chosen.split(":", 1)[1])
        payload = {**payload, "processor_party_id": party_id}
        source_ids = frozenset(int(ref.split(":", 1)[1]) for ref in candidate.source_refs
            if ref.startswith("wechat:") and ref.split(":", 1)[1].isdigit())
        documents = await rule.document_loader(db, business_date=day, window_days=rule.window_days,
            identifiers=frozenset(), own_source_ids=source_ids)
        outbound = [document for document in documents
            if document.document_type in rule.processor_outbound_types and document.party_id == party_id
            and not document.same_source and document.business_date is not None and document.business_date <= day
            and document.rows and all(finite_decimal(row.get(rule.formal_measure_field)) is not None for row in document.rows)]
        carry = await rule.processor_carryover(db, payloads=[payload], business_date=day)
        output[candidate.candidate_ref] = {
            "party_id": party_id,
            "outbounds": [{"document_id": document.document_id,
                "shipment_weight_g": str(sum((finite_decimal(row.get(rule.formal_measure_field)) or Decimal(0)
                    for row in document.rows), Decimal(0))),
                "carryover_weight_g": str(carry) if carry is not None else None}
                for document in outbound],
            "carryover_weight_g": str(carry) if carry is not None else None,
        }
    return output


def processor_ledger_observations(unit):
    """只登记来源独立观察；空值不是零，也不要求来源重复抄一遍正式账。"""
    return {**{f"material_{name}_quantity": {"type": ["number", "null"], "minimum": 0,
        "description": f"仅记录来源明确给出的同一批或同一类委外料账{name}累计数，单位{unit}；未写为null。"}
        for name in ("opening", "sent", "returned", "outstanding", "loss")},
        "material_opening_attribution": {"type": ["string", "null"], "enum": ["identified", "unknown", None]},
        "material_event_type": {"type": ["string", "null"],
            "enum": ["outbound", "return_inbound", "loan_outbound", "loan_return", "loan_inbound", "loan_repayment", "unknown", None],
            "description": "普通外发 outbound、回库 return_inbound；借出 loan_outbound、归还 loan_return；先借入再抵还用 loan_inbound、"
                           "loan_repayment。“交换”这类没说清借还的，先查来源单号关联的正式记录再定，不猜成普通外发"}}


def processor_ledger_risks(*, rule, payload, context, source_refs):
    """发出（含借出）＋期初＝收回（含归还）＋在外＋损耗；只出题，不写账。"""
    from backend.modules.trade_core.public import tally_flow

    if rule is None or rule.processor_ledger_loader is None:
        return []
    observations = {name: payload.get(f"material_{name}_quantity")
        for name in ("opening", "sent", "returned", "outstanding", "loss")}
    # 日结存不能替代跨日期事件组；只核来源独立给出的完整组等式。
    checks = []
    if any(value is not None for value in observations.values()):
        # 只核来源独立给出的完整等式；部分观察和声明拿不准交给原可问字段链。
        if all(observations[name] is not None for name in ("sent", "returned", "outstanding", "loss")):
            checks.append({f"{name}_quantity": value for name, value in observations.items()})
    risks = []
    event = payload.get("material_event_type")
    directions = dict(rule.processor_event_types)
    if event == "unknown":
        risks.append({"code": "formal_relation_ambiguous", "field": "material_event_type",
            "source_refs": list(source_refs), "message_zh": "请确认这笔是外发、收回、借出还是归还。"})
    if event in directions and payload.get("direction") in directions and directions[event] != directions[payload["direction"]]:
        risks.append({"code": "business_direction_conflict", "field": "material_event_type",
            "source_refs": list(source_refs), "message_zh": "委外借还类型与发出、收回方向不一致，请核实。"})
    for row in checks:
        amounts = {name: finite_decimal(row.get(f"{name}_quantity")) for name in observations}
        missing = next((name for name, value in amounts.items() if value is None), None)
        if missing:
            risks.append({"code": "source_required_field_missing", "field": f"material_{missing}_quantity",
                "source_refs": list(source_refs), "message_zh": "委外料账缺少有依据的数量，请核实；未知不能当零。"})
            continue
        tally = tally_flow(amounts["opening"] + amounts["sent"],
            [amounts["returned"], amounts["loss"], amounts["outstanding"]], tolerance=rule.processor_input_tolerance,
            shortfall_tolerance=rule.processor_shortfall_tolerance * amounts["sent"]
                if amounts["returned"] + amounts["loss"] > 0 else 0)
        if any(value < 0 for value in amounts.values()) or tally.remaining or tally.over > rule.processor_input_tolerance:
            risks.append({"code": "numeric_closure_failed", "field": "material_outstanding_quantity",
                "source_refs": list(source_refs), "observed_value": row,
                "message_zh": f"委外料账数量不闭合（{rule.processor_quantity_unit}），请核实发出、收回、在外和损耗。"})
    return risks


def resolve_processor_input_roles(*, rule, payload, context):
    """逐项唯一闭合外发与加工方前次余额，返回被正式记录消除的不确定字段。"""
    components = payload.get("input_components") or []
    if not components or not context:
        return ()
    options = context.get("outbounds") or []
    if set(rule.document_types) & set(rule.processor_outbound_types):
        weights = [next((value for field in (*rule.line_measure_fields, "weight_g")
            if (value := finite_decimal(row.get(field))) is not None), None)
            for row in payload.get(rule.line_collection) or []]
        options = ([{"shipment_weight_g": str(sum(weights, Decimal(0))),
            "carryover_weight_g": context.get("carryover_weight_g")}]
            if weights and all(value is not None for value in weights) else [])
    matches = []
    for option in options:
        shipment, carry = (finite_decimal(option.get(key)) for key in ("shipment_weight_g", "carryover_weight_g"))
        if shipment is None or carry is None or shipment <= 0 or carry <= 0 or len(components) != 2:
            continue
        for roles in (("shipment", "processor_carryover"), ("processor_carryover", "shipment")):
            if all(row.get("role") in {"unknown", role} and finite_decimal(row.get("weight_g")) == expected
                   for row, role, expected in zip(components, roles,
                       (shipment, carry) if roles[0] == "shipment" else (carry, shipment))):
                matches.append((option, roles))
    if len(matches) != 1:
        return ()
    option, roles = matches[0]
    resolved = tuple(f"input_components[{index}].role" for index, row in enumerate(components) if row.get("role") == "unknown")
    for row, role in zip(components, roles):
        row["role"] = role
    payload["processor_party_id"] = context["party_id"]
    return resolved


def semantic_processor_input_observation(candidate, *, shipment_weight_g=None):
    """折叠来源前只校验每页原始投入，声明与正式编译使用同一可问字段登记。"""
    from .business_agent_registry import declared_answerable_uncertainty_fields
    from .semantic_fact_helpers import semantic_collection_values
    from backend.kernel.runtime.public import normalize_processor_input_observation

    values = {row["field"]: row.get({"text": "text_value", "number": "number_value", "integer": "integer_value"}.get(row.get("value_kind")))
        for row in candidate.get("facts") or []}
    values["input_components"] = semantic_collection_values(candidate, "input_components")
    indices = {row.get("item_ref"): index for index, row in enumerate(
        row for row in candidate.get("items") or [] if row.get("collection") == "input_components")}
    def path(row):
        return f"input_components[{indices[row['item_ref']]}].{row['field']}" if row.get("item_ref") in indices else row.get("field")
    unconfirmed = declared_answerable_uncertainty_fields(record_type=candidate["record_type"], owner_payload=values,
        source_refs=candidate.get("source_refs") or [],
        uncertainties=[{**row, "field": path(row)} for row in candidate.get("uncertainties") or []],
        field_evidence=[{**row, "source_field": path(row)} for row in candidate.get("evidence") or []])
    rule = document_catalog().existing_document_catalog().rule_for(candidate["record_type"])
    normalize_processor_input_observation(values, unconfirmed_role_fields=unconfirmed,
        tolerance_g=rule.processor_input_tolerance, shipment_weight_g=shipment_weight_g)
    return values
