"""Manual image reader configuration and historical visual result handling."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .compiler_policy import compiler_policy
from .business_agent_typed_command_compiler import CompiledBatchV1
from .business_agent_semantic_inference import SemanticModelConfig
from .business_agent_visual_verifier import VisualVerificationResultV1


@dataclass(frozen=True)
class SemanticVisualModelConfig:
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str
    image_detail: str
    timeout_seconds: int
    transport_max_attempts: int = 1
    provider: str = "cliproxy"
    region_tools_enabled: bool = True
    fallback_provider: str | None = None
    fallback_base_url: str | None = None
    fallback_api_key: str | None = None
    fallback_model: str | None = None


def semantic_visual_model_config(
    model_config: SemanticModelConfig,
    *,
    route: str = "visual",
) -> SemanticVisualModelConfig:
    """Translate the semantic runtime config into the visual verifier contract."""

    if route == "primary":
        return SemanticVisualModelConfig(
            base_url=model_config.base_url,
            api_key=model_config.api_key,
            model=model_config.primary_model,
            provider="cliproxy",
            region_tools_enabled=True,
            fallback_provider=None,
            fallback_base_url=None,
            fallback_api_key=None,
            fallback_model=None,
            reasoning_effort=model_config.reasoning_effort,
            image_detail=model_config.image_detail,
            timeout_seconds=model_config.timeout_seconds,
            transport_max_attempts=model_config.transport_max_attempts,
        )
    if route != "visual":
        raise ValueError(f"semantic_visual_route_invalid:{route}")
    return SemanticVisualModelConfig(
        base_url=(model_config.visual_base_url or model_config.base_url),
        api_key=(model_config.visual_api_key or model_config.api_key),
        model=model_config.visual_model,
        provider=model_config.visual_provider,
        region_tools_enabled=model_config.visual_region_tools_enabled,
        fallback_provider=model_config.visual_fallback_provider,
        fallback_base_url=model_config.visual_fallback_base_url,
        fallback_api_key=model_config.visual_fallback_api_key,
        fallback_model=model_config.visual_fallback_model,
        reasoning_effort=model_config.reasoning_effort,
        image_detail=model_config.image_detail,
        timeout_seconds=model_config.timeout_seconds,
        transport_max_attempts=model_config.transport_max_attempts,
    )


async def party_alias_canonical_map_for_visual(
    db: Any,
) -> dict[str, int] | None:
    """Load the confirmed party alias fold for visual identity comparison.

    The map is an accuracy refinement over plain string comparison; a Profile
    without the master-data module keeps the previous string behavior instead
    of failing the visual stage.
    """

    try:
        loader = compiler_policy().context_data.load_party_alias_canonical_map
    except ValueError:
        return None
    if loader is None:
        return None
    try:
        return await loader(db)
    except Exception:
        # Accuracy refinement only: a loader that cannot run against this
        # session (mocked session in tests, transient failure) keeps every
        # caller's own string behavior instead of failing the stage.
        return None


def _compiled_candidate_ref(
    *,
    candidate: Any,
    candidate_index: int,
    semantic_payload: dict[str, Any] | None,
) -> str:
    compiled_ref = str(getattr(candidate, "candidate_ref", "") or "").strip()
    if compiled_ref:
        return compiled_ref
    evidence = candidate.command.get("evidence") or {}
    explicit = str(evidence.get("candidate_ref") or "").strip()
    if explicit:
        return explicit
    source_refs = {str(item) for item in candidate.source_refs}
    matches = [
        str(item.get("candidate_ref") or "").strip()
        for item in (semantic_payload or {}).get("candidates") or []
        if isinstance(item, dict)
        and str(item.get("record_type") or "") == candidate.record_type
        and {str(source_ref) for source_ref in item.get("source_refs") or []}
        == source_refs
        and str(item.get("candidate_ref") or "").strip()
    ]
    if len(set(matches)) == 1:
        return matches[0]
    return f"candidate:{candidate_index + 1}"


def exclude_visual_failed_candidates(
    compiled: CompiledBatchV1,
    visual: VisualVerificationResultV1,
    *,
    semantic_payload: dict[str, Any] | None = None,
) -> CompiledBatchV1:
    failed = set(visual.failed_candidate_refs)
    if not failed:
        return compiled
    return CompiledBatchV1(
        candidates=tuple(
            candidate
            for candidate_index, candidate in enumerate(compiled.candidates)
            if _compiled_candidate_ref(
                candidate=candidate,
                candidate_index=candidate_index,
                semantic_payload=semantic_payload,
            )
            not in failed
        ),
        covered_source_refs=compiled.covered_source_refs,
        non_business_source_refs=compiled.non_business_source_refs,
        source_retry_refs=compiled.source_retry_refs,
    )
