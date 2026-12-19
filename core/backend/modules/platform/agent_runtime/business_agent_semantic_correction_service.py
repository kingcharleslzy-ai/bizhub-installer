"""Resolve explicit post-hoc WeChat corrections through typed Owner commands."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import canonical_crystal_id, normalize_crystal_label_id
from .business_agent_registry import get_runtime_record_spec
from .business_agent_semantic_compiler import (
    SemanticCandidateFailure,
    _compile_one_candidate,
)
from .business_agent_semantic_contract import (
    MaterializedSemanticCandidate,
)
from .business_agent_source_correction_service import (
    exact_source_human_review_commands,
    exact_source_owner_commands,
)
from .business_agent_typed_command_compiler import (
    BusinessAgentCompileError,
    CompiledCandidateV1,
    _project_to_schema,
    compile_human_review_edit,
)


@dataclass(frozen=True)
class SemanticCorrectionCompileResult:
    candidates: tuple[CompiledCandidateV1, ...]
    failures: tuple[SemanticCandidateFailure, ...]
    absorbed_candidate_refs: tuple[str, ...] = ()


def _fact_value(fact: dict[str, Any]) -> Any:
    slot = {
        "text": "text_value",
        "number": "number_value",
        "integer": "integer_value",
        "boolean": "boolean_value",
        "null": None,
    }.get(str(fact.get("value_kind") or ""))
    return fact.get(slot) if slot is not None else None


def _stable_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _correction_values_equal(
    actual: Any,
    expected: Any,
    *,
    field: str,
) -> bool:
    if _stable_value(actual) == _stable_value(expected):
        return True
    if "crystal" not in str(field or "").casefold():
        return False
    actual_id = canonical_crystal_id(
        normalize_crystal_label_id(actual)
    )
    expected_id = canonical_crystal_id(
        normalize_crystal_label_id(expected)
    )
    return bool(actual_id and expected_id and actual_id == expected_id)


def _canonical_correction_value(value: Any, *, field: str) -> Any:
    if "crystal" not in str(field or "").casefold():
        return value
    canonical = canonical_crystal_id(
        normalize_crystal_label_id(value)
    )
    return canonical if canonical is not None else value


def _verified_processing_pickup_replacement(
    *,
    current_candidates: tuple[CompiledCandidateV1, ...],
    correction_source_ref: str,
    corrected_value: Any,
) -> tuple[CompiledCandidateV1, dict[str, Any]] | None:
    """Return one complete current label row for a pickup replacement.

    A processing pickup identity replacement changes the physical block, so
    copying only the corrected id would retain the returned block's old
    weight. Reuse the already compiled current pickup row only when one
    current candidate contains exactly that one replacement block and the
    same original-image label manifest independently confirms both id and
    weight. Otherwise the ordinary relation remains fail closed.
    """

    expected_id = canonical_crystal_id(
        normalize_crystal_label_id(corrected_value)
    )
    if expected_id is None:
        return None
    matches: list[tuple[CompiledCandidateV1, dict[str, Any]]] = []
    for candidate in current_candidates:
        if (
            candidate.record_type != "processing_pickup"
            or correction_source_ref not in candidate.source_refs
        ):
            continue
        payload = candidate.command.get("payload")
        entries = (
            payload.get("entries")
            if isinstance(payload, dict)
            else None
        )
        if not isinstance(entries, list) or len(entries) != 1:
            continue
        entry = entries[0]
        if not isinstance(entry, dict):
            continue
        entry_id = canonical_crystal_id(
            normalize_crystal_label_id(entry.get("crystal_id"))
        )
        if entry_id != expected_id:
            continue
        try:
            entry_weight = float(entry.get("weight_g"))
        except (TypeError, ValueError):
            continue
        evidence = candidate.command.get("evidence")
        visual = (
            evidence.get("visual_verification")
            if isinstance(evidence, dict)
            else None
        )
        label_rows = [
            item
            for item in (
                visual.get("blind_reads")
                if isinstance(visual, dict)
                else []
            )
            if isinstance(item, dict)
            and item.get("target_kind") == "complete_label_manifest_row"
            and canonical_crystal_id(
                normalize_crystal_label_id(item.get("crystal_id"))
            )
            == expected_id
        ]
        if len(label_rows) != 1:
            continue
        try:
            label_weight = float(label_rows[0].get("weight_g"))
        except (TypeError, ValueError):
            continue
        if abs(label_weight - entry_weight) > 0.000001:
            continue
        normalized_entry = deepcopy(entry)
        normalized_entry["crystal_id"] = expected_id
        normalized_entry["weight_g"] = entry_weight
        matches.append((candidate, normalized_entry))
    return matches[0] if len(matches) == 1 else None


def _merge_correction_source_evidence(
    original_command: dict[str, Any],
    current_candidate: CompiledCandidateV1,
) -> dict[str, Any]:
    merged = deepcopy(original_command)
    merged_evidence = merged.setdefault("evidence", {})
    current_evidence = current_candidate.command.get("evidence")
    if not isinstance(merged_evidence, dict) or not isinstance(
        current_evidence, dict
    ):
        return merged
    merged_catalog = merged_evidence.setdefault("source_catalog", {})
    if isinstance(merged_catalog, dict):
        for source_ref, item in (
            current_evidence.get("source_catalog") or {}
        ).items():
            if isinstance(item, dict):
                merged_catalog[str(source_ref)] = deepcopy(item)
    field_evidence = [
        deepcopy(item)
        for item in merged_evidence.get("field_evidence") or []
        if isinstance(item, dict)
    ]
    existing = {_stable_value(item) for item in field_evidence}
    for item in current_evidence.get("field_evidence") or []:
        if not isinstance(item, dict) or _stable_value(item) in existing:
            continue
        field_evidence.append(deepcopy(item))
        existing.add(_stable_value(item))
    merged_evidence["field_evidence"] = field_evidence
    current_visual = current_evidence.get("visual_verification")
    if isinstance(current_visual, dict):
        merged_visual = merged_evidence.setdefault(
            "visual_verification", {}
        )
        if isinstance(merged_visual, dict):
            merged_reads = [
                deepcopy(item)
                for item in merged_visual.get("blind_reads") or []
                if isinstance(item, dict)
            ]
            existing_reads = {_stable_value(item) for item in merged_reads}
            for item in current_visual.get("blind_reads") or []:
                if (
                    not isinstance(item, dict)
                    or _stable_value(item) in existing_reads
                ):
                    continue
                merged_reads.append(deepcopy(item))
                existing_reads.add(_stable_value(item))
            merged_visual["blind_reads"] = merged_reads
            merged_visual["schema_version"] = current_visual.get(
                "schema_version"
            ) or merged_visual.get("schema_version")
    return merged


def _matching_leaf_paths(
    value: Any,
    *,
    field: str,
    original_value: Any,
    selectors: dict[str, Any],
    path: tuple[str | int, ...] = (),
) -> list[tuple[str | int, ...]]:
    matches: list[tuple[str | int, ...]] = []
    if isinstance(value, dict):
        selector_match = all(
            key in value
            and _correction_values_equal(
                value.get(key),
                expected,
                field=key,
            )
            for key, expected in selectors.items()
        )
        for key, child in value.items():
            child_path = (*path, str(key))
            if (
                str(key) == field
                and selector_match
                and _correction_values_equal(
                    child,
                    original_value,
                    field=str(key),
                )
            ):
                matches.append(child_path)
            matches.extend(
                _matching_leaf_paths(
                    child,
                    field=field,
                    original_value=original_value,
                    selectors=selectors,
                    path=child_path,
                )
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            matches.extend(
                _matching_leaf_paths(
                    child,
                    field=field,
                    original_value=original_value,
                    selectors=selectors,
                    path=(*path, index),
                )
            )
    return matches


def _matching_value_leaf_paths(
    value: Any,
    *,
    expected_value: Any,
    path: tuple[str | int, ...] = (),
) -> list[tuple[str | int, ...]]:
    matches: list[tuple[str | int, ...]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = (*path, str(key))
            if not isinstance(child, (dict, list)) and (
                _correction_values_equal(
                    child,
                    expected_value,
                    field=str(key),
                )
            ):
                matches.append(child_path)
            matches.extend(
                _matching_value_leaf_paths(
                    child,
                    expected_value=expected_value,
                    path=child_path,
                )
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            matches.extend(
                _matching_value_leaf_paths(
                    child,
                    expected_value=expected_value,
                    path=(*path, index),
                )
            )
    return matches


def _payload_field_names(value: Any) -> set[str]:
    if isinstance(value, dict):
        return {
            *map(str, value),
            *(
                field
                for child in value.values()
                for field in _payload_field_names(child)
            ),
        }
    if isinstance(value, list):
        return {
            field
            for child in value
            for field in _payload_field_names(child)
        }
    return set()


def _replace_path(
    payload: dict[str, Any],
    path: tuple[str | int, ...],
    value: Any,
) -> None:
    target: Any = payload
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value


def _source_message_id(source_ref: str) -> int | None:
    prefix, separator, raw_id = str(source_ref or "").partition(":")
    if prefix != "wechat" or separator != ":":
        return None
    try:
        value = int(raw_id)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


async def _target_commands_with_exact_source_authority(
    db: AsyncSession,
    *,
    agent_name: str,
    business_date: str,
    target_source_ref: str,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return formal commands owned by the exact referenced source."""
    source_id = _source_message_id(target_source_ref)
    if source_id is None:
        return []
    commands = await exact_source_owner_commands(
        db,
        message_id=source_id,
        agent_name=agent_name,
    )
    if not commands:
        commands = await exact_source_human_review_commands(
            db,
            message_id=source_id,
            business_date=business_date,
            source_key=f"prior-human-review:{source_id}",
            source_refs=(target_source_ref,),
            source_catalog={
                target_source_ref: {
                    "message_id": source_id,
                    "msg_type": "human_reviewed_source",
                }
            },
        )
    return [
        (command, deepcopy(command["payload"]))
        for command in commands
        if isinstance(command.get("payload"), dict)
        and get_runtime_record_spec(
            str(command.get("record_type") or ""),
            agent_name=agent_name,
        )
    ]


def _relation_candidate(
    *,
    agent_name: str,
    business_date: str,
    correction: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    reason: str,
    needs_review: bool,
) -> CompiledCandidateV1:
    correction_source_ref = str(correction.get("correction_source_ref") or "")
    target_field = str(
        (correction.get("original_fact") or {}).get("field") or "correction"
    )
    candidate = MaterializedSemanticCandidate(
        candidate_ref=(
            ("correction-review:" if needs_review else "correction-resolved:")
            + str(correction.get("correction_ref") or correction_source_ref)
        ),
        record_type="source_correction_relation",
        business_purpose=(
            "自然语言纠错关系需要唯一定位"
            if needs_review
            else "自然语言纠错已在正式来源中应用"
        ),
        source_refs=(correction_source_ref,),
        facts={
            "correction_ref": str(correction.get("correction_ref") or ""),
            "target_source_ref": str(
                correction.get("target_source_ref") or ""
            ),
            "target_record_type": str(
                correction.get("target_record_type") or ""
            ),
            "target_field": target_field,
            "original_value": str(
                _fact_value(correction.get("original_fact") or {})
            ),
            "corrected_value": str(
                _fact_value(correction.get("corrected_fact") or {})
            ),
            "reason": reason,
        },
        field_evidence=(),
        context_trace_refs=(),
        uncertainties=(
            (
                {
                    # The open question is which formal source the correction
                    # targets, so the Review field must be this record's own
                    # answerable relation field.  Using the business field name
                    # (weight_g, quantity, ...) is unanswerable on a
                    # source_correction_relation and would quarantine the
                    # source instead of producing a Review.
                    "field": "target_source_ref",
                    "item_ref": None,
                    "kind": "relation_ambiguous",
                    "detail": reason,
                    "source_refs": [correction_source_ref],
                },
            )
            if needs_review
            else ()
        ),
    )
    return _compile_one_candidate(
        agent_name=agent_name,
        business_date=business_date,
        candidate=candidate,
        source_catalog=source_catalog,
        source_coverage={
            correction_source_ref: {
                "source_ref": correction_source_ref,
                "status": "observed",
                "reason": None,
            }
        },
        tool_bundle=None,
        visual_verification=None,
    )


async def compile_semantic_source_corrections(
    db: AsyncSession,
    *,
    agent_name: str,
    business_date: str,
    corrections: tuple[dict[str, Any], ...],
    source_catalog: dict[str, dict[str, Any]],
    current_candidates: tuple[CompiledCandidateV1, ...] = (),
) -> SemanticCorrectionCompileResult:
    """Compile exact corrections; turn only genuine relation gaps into Review."""

    compiled: list[CompiledCandidateV1] = []
    failures: list[SemanticCandidateFailure] = []
    absorbed_candidate_refs: set[str] = set()
    for raw_correction in corrections:
        correction = deepcopy(raw_correction)
        correction_ref = str(correction.get("correction_ref") or "correction")
        correction_source_ref = str(
            correction.get("correction_source_ref") or ""
        )
        try:
            if correction_source_ref not in source_catalog:
                raise BusinessAgentCompileError(
                    "semantic_correction_source_catalog_missing",
                    source_refs=(correction_source_ref,),
                    retryable=False,
                )
            reason: str | None = None
            if str(correction.get("relation_status") or "") != "unique":
                reason = str(correction.get("reason") or "纠错目标关系不唯一。")
            target_source_ref = str(
                correction.get("target_source_ref") or ""
            )
            if not target_source_ref:
                reason = reason or "纠错目标来源未唯一闭合。"

            matches: list[
                tuple[
                    dict[str, Any],
                    dict[str, Any],
                    tuple[str | int, ...],
                ]
            ] = []
            corrected_matches: list[
                tuple[
                    dict[str, Any],
                    dict[str, Any],
                    tuple[str | int, ...],
                ]
            ] = []
            if reason is None:
                original_fact = correction.get("original_fact") or {}
                corrected_fact = correction.get("corrected_fact") or {}
                field = str(original_fact.get("field") or "")
                original_value = _fact_value(original_fact)
                selectors = {
                    str(item.get("field") or ""): _fact_value(item)
                    for item in correction.get("selector_facts") or []
                    if isinstance(item, dict) and str(item.get("field") or "")
                }
                target_commands = (
                    await _target_commands_with_exact_source_authority(
                        db,
                        agent_name=agent_name,
                        business_date=business_date,
                        target_source_ref=target_source_ref,
                    )
                )
                fact_payloads: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for command, owner_payload in target_commands:
                    target_spec = get_runtime_record_spec(
                        str(command.get("record_type") or ""),
                        agent_name=agent_name,
                    )
                    if target_spec is not None:
                        fact_payloads.append(
                            (
                                command,
                                _project_to_schema(
                                    owner_payload,
                                    target_spec.facts_schema,
                                ),
                            )
                        )
                payload_fields = {
                    field_name
                    for _command, fact_payload in fact_payloads
                    for field_name in _payload_field_names(fact_payload)
                }
                if field not in payload_fields:
                    value_paths = [
                        path
                        for _command, fact_payload in fact_payloads
                        for expected_value in (
                            original_value,
                            _fact_value(corrected_fact),
                        )
                        for path in _matching_value_leaf_paths(
                            fact_payload,
                            expected_value=expected_value,
                        )
                    ]
                    discovered_fields = {
                        str(path[-1]) for path in value_paths if path
                    }
                    if len(discovered_fields) == 1:
                        field = discovered_fields.pop()
                        for fact_key in (
                            "original_fact",
                            "corrected_fact",
                        ):
                            fact = correction.get(fact_key)
                            if isinstance(fact, dict):
                                fact["field"] = field
                correction["selector_facts"] = [
                    item
                    for item in correction.get("selector_facts") or []
                    if isinstance(item, dict)
                    and str(item.get("field") or "") in payload_fields
                ]
                selectors = {
                    str(item.get("field") or ""): _fact_value(item)
                    for item in correction.get("selector_facts") or []
                    if isinstance(item, dict) and str(item.get("field") or "")
                }
                for command, fact_payload in fact_payloads:
                    for path in _matching_leaf_paths(
                        fact_payload,
                        field=field,
                        original_value=original_value,
                        selectors=selectors,
                    ):
                        matches.append((command, fact_payload, path))
                    for path in _matching_leaf_paths(
                        fact_payload,
                        field=field,
                        original_value=_fact_value(corrected_fact),
                        selectors=selectors,
                    ):
                        corrected_matches.append(
                            (command, fact_payload, path)
                        )
                selected_match = (
                    matches[0]
                    if len(matches) == 1
                    else corrected_matches[0]
                    if not matches and len(corrected_matches) == 1
                    else None
                )
                if selected_match is not None:
                    correction["target_record_type"] = str(
                        selected_match[0].get("record_type") or ""
                    )
                    field = str(selected_match[2][-1])
                    for fact_key in ("original_fact", "corrected_fact"):
                        fact = correction.get(fact_key)
                        if isinstance(fact, dict):
                            fact["field"] = field
                if not matches and len(corrected_matches) == 1:
                    resolved_command = corrected_matches[0][0]
                    original_authority = (
                        resolved_command.get("evidence", {}).get(
                            "correction_original_authority"
                        )
                        if isinstance(
                            resolved_command.get("evidence"), dict
                        )
                        else None
                    )
                    authority = (
                        str(original_authority.get("authority") or "")
                        if isinstance(original_authority, dict)
                        else "exact_prior_formal_state"
                    )
                    compiled.append(
                        _relation_candidate(
                            agent_name=agent_name,
                            business_date=business_date,
                            correction=correction,
                            source_catalog={
                                correction_source_ref: source_catalog[
                                    correction_source_ref
                                ]
                            },
                            reason=(
                                "纠错新值已在目标来源的最新正式状态中唯一存在；"
                                f"authority={authority}，不重复写库。"
                            ),
                            needs_review=False,
                        )
                    )
                    continue
                if len(matches) != 1:
                    reason = (
                        "纠错原值在既有正式状态中无法唯一定位："
                        f"match_count={len(matches)}。"
                    )
                else:
                    original_command, owner_payload, path = matches[0]
                    target_record_type = str(
                        original_command.get("record_type") or ""
                    )
                    edited_payload = deepcopy(owner_payload)
                    correction_command = original_command
                    correction_source_refs = (
                        target_source_ref,
                        correction_source_ref,
                    )
                    absorbed_candidate_ref = ""
                    replacement = None
                    if (
                        target_record_type == "processing_pickup"
                        and len(path) == 3
                        and path[0] == "entries"
                        and isinstance(path[1], int)
                        and path[2] == "crystal_id"
                    ):
                        replacement = _verified_processing_pickup_replacement(
                            current_candidates=current_candidates,
                            correction_source_ref=correction_source_ref,
                            corrected_value=_fact_value(corrected_fact),
                        )
                    if replacement is not None:
                        replacement_candidate, replacement_entry = replacement
                        edited_payload["entries"][path[1]] = replacement_entry
                        correction_command = _merge_correction_source_evidence(
                            original_command,
                            replacement_candidate,
                        )
                        correction_source_refs = tuple(
                            dict.fromkeys(
                                (
                                    *original_command.get("source_refs", []),
                                    *replacement_candidate.source_refs,
                                )
                            )
                        )
                        absorbed_candidate_ref = str(
                            replacement_candidate.candidate_ref or ""
                        )
                    elif (
                        target_record_type == "processing_pickup"
                        and len(path) == 3
                        and path[0] == "entries"
                        and isinstance(path[1], int)
                        and path[2] == "crystal_id"
                    ):
                        raise BusinessAgentCompileError(
                            "processing_pickup_replacement_complete_label_required",
                            source_refs=(correction_source_ref,),
                            retryable=False,
                        )
                    else:
                        _replace_path(
                            edited_payload,
                            path,
                            _canonical_correction_value(
                                _fact_value(corrected_fact),
                                field=str(path[-1]),
                            ),
                        )
                    target_source_id = _source_message_id(target_source_ref)
                    if target_source_id is None:
                        reason = "纠错目标不是有效的微信来源。"
                    else:
                        compiled_candidate = compile_human_review_edit(
                                agent_name=agent_name,
                                record_type=target_record_type,
                                business_date=str(
                                    original_command.get("business_date")
                                    or business_date
                                ),
                                source_key=(
                                    f"source-correction:{target_source_id}:"
                                    f"{target_record_type}:{correction_ref}"
                                ),
                                source_refs=correction_source_refs,
                                original_command=correction_command,
                                edited_payload=edited_payload,
                                reviewer=f"{agent_name}:semantic-correction",
                                override_kind="agent_correction",
                            )
                        compiled.append(compiled_candidate)
                        if absorbed_candidate_ref:
                            absorbed_candidate_refs.add(
                                absorbed_candidate_ref
                            )
            if reason is not None:
                compiled.append(
                    _relation_candidate(
                        agent_name=agent_name,
                        business_date=business_date,
                        correction=correction,
                        source_catalog={
                            correction_source_ref: source_catalog[
                                correction_source_ref
                            ]
                        },
                        reason=reason,
                        needs_review=True,
                    )
                )
        except BusinessAgentCompileError as exc:
            failures.append(
                SemanticCandidateFailure(
                    candidate_ref=f"correction:{correction_ref}",
                    source_refs=(correction_source_ref,),
                    category="semantic_correction_compile",
                    reason=str(exc),
                    retryable=False,
                )
            )
    return SemanticCorrectionCompileResult(
        candidates=tuple(compiled),
        failures=tuple(failures),
        absorbed_candidate_refs=tuple(sorted(absorbed_candidate_refs)),
    )
