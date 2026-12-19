"""Compiler policy slots contributed by the office_daily module."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import (
    CompilerPolicyContribution,
    SemanticCompilePolicy,
    OwnerPolicy,
)

MODULE_ID = "office_daily"


def compiler_policy_contribution() -> CompilerPolicyContribution:
    from .semantic_normalization import (
        prepare_office_daily_semantic_payload,
        _normalize_office_daily_semantics,
    )
    from .office_daily_report_service import preview_office_daily_report_payload

    return CompilerPolicyContribution(
        module_id=MODULE_ID,
        semantic=SemanticCompilePolicy(
            prepare_office_daily_semantic_payload=prepare_office_daily_semantic_payload,
            _normalize_office_daily_semantics=_normalize_office_daily_semantics,
        ),
        owner=OwnerPolicy(
            preview_office_daily_report_payload=preview_office_daily_report_payload,
        ),
    )
