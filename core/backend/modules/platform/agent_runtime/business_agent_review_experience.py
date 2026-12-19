"""Auditable seven-category Review experience records.

Historical rows are evaluation evidence only.  They never authorize a current
Owner command, and only explicitly human-confirmed fields may be treated as
field truth.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Any


EXPERIENCE_SCHEMA_VERSION = "business_agent_review_experience.v1"
EXPERIENCE_CATEGORIES: dict[str, str] = {
    "employee_source_error": "员工原文确实写错",
    "visual_ambiguity": "手写确实模糊或高风险盲读不一致",
    "formal_relation_ambiguous": "正式主数据或业务关系无法唯一闭合",
    "model_read_error": "模型看错但原图可读",
    "technical_failure": "Schema/compiler/writer/tool/auth/timeout 技术故障",
    "false_structural_review": "正确事实被死板结构或无意义必填拦截",
    "context_or_ignore": "日报计划普通跟进或低价值中间状态",
}
TRUTH_STATUSES = {"confirmed", "report_only", "quarantined"}
HUMAN_CONFIRMATION_PREFIXES = ("user:", "review:", "management:")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
PAYLOAD_FIELD_PATH_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\[\])?"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\[\])?)*$"
)


class ReviewExperienceError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewExperienceClassification:
    category: str
    quality_class: str
    confidence: str
    basis: str
    needs_human_confirmation: bool


STRUCTURED_CLASSIFICATIONS = {
    "employee_source_error": ("employee_source_error", "genuine"),
    "visual_ambiguity": ("visual_ambiguity", "genuine"),
    "formal_relation_ambiguous": ("formal_relation_ambiguous", "genuine"),
    "model_read_error": ("model_read_error", "avoidable"),
    "false_structural_review": ("false_structural_review", "avoidable"),
    "context_or_ignore": ("context_or_ignore", "avoidable"),
    "technical_failure": ("technical_failure", "technical"),
}


def _risk_codes(payload: dict[str, Any]) -> set[str]:
    rows: list[Any] = []
    rows.extend(payload.get("business_risks") or [])
    rows.extend(payload.get("risks") or [])
    owner_preview = payload.get("owner_preview") or {}
    if isinstance(owner_preview, dict):
        rows.extend(owner_preview.get("risks") or [])
    return {
        str(item.get("code") or "")
        for item in rows
        if isinstance(item, dict) and str(item.get("code") or "")
    }


def classify_review_experience(
    *,
    record_type: str | None,
    payload: dict[str, Any],
    notes: str = "",
) -> ReviewExperienceClassification:
    risk_rows: list[Any] = []
    risk_rows.extend(payload.get("business_risks") or [])
    risk_rows.extend(payload.get("risks") or [])
    owner_preview = payload.get("owner_preview") or {}
    if isinstance(owner_preview, dict):
        risk_rows.extend(owner_preview.get("risks") or [])
    risks = _risk_codes(payload)
    structured_code = str(
        payload.get("review_classification")
        or payload.get("correction_classification")
        or payload.get("experience_category")
        or ""
    ).strip()
    if structured_code in STRUCTURED_CLASSIFICATIONS:
        category, quality_class = STRUCTURED_CLASSIFICATIONS[structured_code]
        return ReviewExperienceClassification(
            category,
            quality_class,
            "high",
            "explicit_structured_review_classification",
            False,
        )
    technical_failure = payload.get("technical_failure")
    if isinstance(technical_failure, dict) and str(
        technical_failure.get("category") or ""
    ):
        return ReviewExperienceClassification(
            "technical_failure",
            "technical",
            "high",
            "structured_technical_failure",
            False,
        )
    if risks.intersection(
        {"visual_value_unreadable", "visual_value_conflict"}
    ):
        return ReviewExperienceClassification(
            "visual_ambiguity",
            "genuine",
            "high",
            "registered_visual_risk",
            False,
        )
    if risks.intersection(
        {
            "master_data_ambiguous",
            "formal_relation_ambiguous",
            "formal_relation_multiple_matches",
            "owner_lifecycle_conflict",
            "duplicate_identity_conflict",
        }
    ):
        return ReviewExperienceClassification(
            "formal_relation_ambiguous",
            "genuine",
            "high",
            "registered_formal_or_owner_risk",
            False,
        )
    if "source_text_conflict" in risks:
        return ReviewExperienceClassification(
            "formal_relation_ambiguous",
            "genuine",
            "medium",
            "registered_source_conflict_requires_confirmation",
            True,
        )
    if str(record_type or "") in {
        "ignore",
        "not_relevant",
        "business_note",
        "customer_statement",
        "customer_order",
        "unknown",
    }:
        return ReviewExperienceClassification(
            "context_or_ignore",
            "avoidable",
            "medium",
            "registered_context_or_ignore_record_type",
            True,
        )
    return ReviewExperienceClassification(
        "formal_relation_ambiguous",
        "genuine",
        "low",
        "unclassified_legacy_review_conservative_genuine",
        True,
    )


def validate_experience_case(case: dict[str, Any]) -> None:
    required = {
        "case_id",
        "truth_status",
        "experience_category",
        "source_kind",
        "source_ids",
        "agent_role",
        "provenance_note",
        "human_confirmed_fields",
        "source_original_values",
        "formal_corrected_values",
    }
    missing = sorted(required - set(case))
    if missing:
        raise ReviewExperienceError(
            "experience_case_required_missing:" + ",".join(missing)
        )
    if case["truth_status"] not in TRUTH_STATUSES:
        raise ReviewExperienceError("experience_truth_status_invalid")
    if case["experience_category"] not in EXPERIENCE_CATEGORIES:
        raise ReviewExperienceError("experience_category_invalid")
    source_ids = case.get("source_ids")
    if not isinstance(source_ids, list) or not source_ids:
        raise ReviewExperienceError("experience_source_ids_invalid")
    confirmed_fields = case.get("human_confirmed_fields")
    if not isinstance(confirmed_fields, list):
        raise ReviewExperienceError("experience_confirmed_fields_invalid")
    if case["truth_status"] != "confirmed" and confirmed_fields:
        raise ReviewExperienceError(
            "experience_unconfirmed_case_cannot_have_field_truth"
        )
    if case["truth_status"] == "confirmed":
        if not confirmed_fields:
            raise ReviewExperienceError(
                "experience_confirmed_case_field_truth_required"
            )
        confirmed_by = str(case.get("confirmed_by") or "").strip()
        if not confirmed_by.startswith(HUMAN_CONFIRMATION_PREFIXES):
            raise ReviewExperienceError(
                "experience_confirmed_case_human_authority_required"
            )
        if not str(case.get("confirmed_at") or "").strip():
            raise ReviewExperienceError(
                "experience_confirmed_case_timestamp_required"
            )
        source_hashes = case.get("source_sha256")
        expected_hash_keys = {str(item) for item in source_ids}
        if (
            not isinstance(source_hashes, dict)
            or set(source_hashes) != expected_hash_keys
        ):
            raise ReviewExperienceError(
                "experience_confirmed_case_source_hash_coverage_required"
            )
        if any(
            not SHA256_PATTERN.fullmatch(str(value or ""))
            for value in source_hashes.values()
        ):
            raise ReviewExperienceError(
                "experience_confirmed_case_source_hash_invalid"
            )
    candidate_assertions = case.get("candidate_assertions") or []
    if not isinstance(candidate_assertions, list):
        raise ReviewExperienceError(
            "experience_candidate_assertions_invalid"
        )
    if candidate_assertions and case["truth_status"] != "confirmed":
        raise ReviewExperienceError(
            "experience_candidate_assertions_require_confirmed_truth"
        )
    if candidate_assertions and any(
        case.get(key)
        for key in (
            "expected_record_types",
            "allowed_effects",
            "expected_risk_codes",
            "optional_risk_fields",
            "required_payload_text",
        )
    ):
        raise ReviewExperienceError(
            "experience_candidate_assertions_cannot_mix_global_truth"
        )
    optional_risk_fields = case.get("optional_risk_fields") or []
    if not isinstance(optional_risk_fields, list) or any(
        not isinstance(item, dict)
        or not str(item.get("code") or "").strip()
        or not str(item.get("field") or "").strip()
        for item in optional_risk_fields
    ):
        raise ReviewExperienceError(
            "experience_optional_risk_fields_invalid"
        )
    if optional_risk_fields and case["truth_status"] != "confirmed":
        raise ReviewExperienceError(
            "experience_optional_risk_fields_require_confirmed_truth"
        )
    originals = case.get("source_original_values")
    corrected = case.get("formal_corrected_values")
    if not isinstance(originals, dict) or not isinstance(corrected, dict):
        raise ReviewExperienceError("experience_value_maps_invalid")
    confirmed_field_names = {
        str(item).strip() for item in confirmed_fields if str(item).strip()
    }
    for assertion in candidate_assertions:
        if not isinstance(assertion, dict):
            raise ReviewExperienceError(
                "experience_candidate_assertion_not_object"
            )
        if not str(assertion.get("record_type") or "").strip():
            raise ReviewExperienceError(
                "experience_candidate_assertion_record_type_required"
            )
        if not str(assertion.get("effect") or "").strip():
            raise ReviewExperienceError(
                "experience_candidate_assertion_effect_required"
            )
        if "expected_risk_codes" in assertion:
            expected_risk_codes = assertion["expected_risk_codes"]
            if not isinstance(expected_risk_codes, list) or any(
                not isinstance(item, str) or not item.strip()
                for item in expected_risk_codes
            ):
                raise ReviewExperienceError(
                    "experience_candidate_assertion_risk_codes_invalid"
                )
        payload_fields = assertion.get("payload_fields")
        if not isinstance(payload_fields, dict) or not payload_fields:
            raise ReviewExperienceError(
                "experience_candidate_assertion_payload_fields_required"
            )
        for raw_path, expected_values in payload_fields.items():
            path = str(raw_path or "").strip()
            if not PAYLOAD_FIELD_PATH_PATTERN.fullmatch(path):
                raise ReviewExperienceError(
                    "experience_candidate_assertion_path_invalid"
                )
            if not isinstance(expected_values, list) or not expected_values:
                raise ReviewExperienceError(
                    "experience_candidate_assertion_values_invalid"
                )
            if path not in confirmed_field_names:
                raise ReviewExperienceError(
                    "experience_candidate_assertion_field_not_confirmed"
                )
            authority_value = (
                corrected[path] if path in corrected else originals.get(path)
            )
            authority_values = (
                authority_value
                if isinstance(authority_value, list)
                else [authority_value]
            )
            if (
                path not in originals
                and path not in corrected
            ) or authority_values != expected_values:
                raise ReviewExperienceError(
                    "experience_candidate_assertion_values_not_authorized"
                )
    if case["experience_category"] == "employee_source_error":
        if not originals or not corrected:
            raise ReviewExperienceError(
                "employee_source_error_requires_separate_original_and_correction"
            )


def validate_experience_manifest(payload: dict[str, Any]) -> None:
    if payload.get("schema_version") != EXPERIENCE_SCHEMA_VERSION:
        raise ReviewExperienceError("experience_manifest_version_invalid")
    cases = payload.get("cases")
    if not isinstance(cases, list):
        raise ReviewExperienceError("experience_manifest_cases_invalid")
    seen: set[str] = set()
    for raw in cases:
        if not isinstance(raw, dict):
            raise ReviewExperienceError("experience_case_not_object")
        validate_experience_case(raw)
        case_id = str(raw["case_id"])
        if not case_id or case_id in seen:
            raise ReviewExperienceError("experience_case_id_invalid")
        seen.add(case_id)
