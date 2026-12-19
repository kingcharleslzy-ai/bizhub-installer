"""Safe hydration of persisted Terra and Sol stages for precise retries."""

from __future__ import annotations

import hashlib
from typing import Any

from .business_agent_registry import runtime_fingerprint, stable_json
from .business_agent_semantic_contract import (
    SEMANTIC_RUNTIME_VERSION,
    strip_retired_replay_fact_fields,
)
from .business_agent_semantic_inference import SemanticClusterInferenceResult
from .business_agent_source_cluster_service import SourceClusterClaim
from .business_agent_typed_command_compiler import CompiledBatchV1
from .business_agent_visual_verifier import VisualVerificationResultV1


def reused_inference_result(
    claim: SourceClusterClaim,
    *,
    model: str,
    expected_part_refs: tuple[str, ...],
) -> SemanticClusterInferenceResult | None:
    payload = getattr(claim, "reused_result", None)
    if getattr(claim, "reuse_mode", "full_inference") not in {"visual_only", "deterministic_only"} or not isinstance(
        payload, dict
    ):
        return None
    return inference_from_checkpoint(payload, model=model, expected_part_refs=expected_part_refs)


def inference_from_checkpoint(
    payload: dict[str, Any], *, model: str, expected_part_refs: tuple[str, ...],
) -> SemanticClusterInferenceResult | None:
    semantic_candidates = payload.get("semantic_candidates")
    processed_part_refs = tuple(
        str(item) for item in payload.get("processed_part_refs") or ()
    )
    if not isinstance(semantic_candidates, dict) or set(processed_part_refs) != set(
        expected_part_refs
    ):
        return None
    # Older completed batches recorded the reader version in their inference trace.
    stored_tools = payload.get("tool_bundle")
    trace = payload.get("inference_tool_trace")
    trace = trace if isinstance(trace, dict) else {}
    if not isinstance(stored_tools, dict):
        stored_tools = {}
    simple_trace = trace.get("simple_reader") or stored_tools.get("simple_reader")
    simple_trace = simple_trace if isinstance(simple_trace, dict) else {}
    return SemanticClusterInferenceResult(
        # Persisted stages predate contract-field retirements; strip the
        # retired keys so a reused observation replays its original decision.
        semantic_candidates=strip_retired_replay_fact_fields(semantic_candidates),
        tool_bundle=trace if trace.get("simple_reader") else stored_tools or None,
        model=str(payload.get("inference_model") or model),
        usage={"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0},
        call_usages=(),
        model_call_count=0,
        context_call_count=0,
        window_results=tuple(
            dict(item)
            for item in payload.get("window_results") or ()
            if isinstance(item, dict)
        ),
        technical_failures=tuple(dict(item) for item in payload.get("inference_failures") or () if isinstance(item, dict)),
        stage_results=tuple(dict(item) for item in payload.get("stage_results") or () if isinstance(item, dict)),
        runtime_version=str(payload.get("inference_runtime_version") or simple_trace.get("version") or SEMANTIC_RUNTIME_VERSION),
        processed_part_refs=processed_part_refs,
        historical_context_groups=tuple(
            dict(item)
            for item in payload.get("historical_context_groups") or ()
            if isinstance(item, dict)
        ),
        historical_corrections=tuple(
            dict(item)
            for item in payload.get("historical_corrections") or ()
            if isinstance(item, dict)
        ),
    )


def visual_candidate_fingerprints(
    compiled: CompiledBatchV1, *, source_hashes: dict[str, str],
    semantic_payload: dict[str, Any],
) -> dict[str, str]:
    """Bind cached verification to the exact candidate and original sources.

    Include the source-aligned visual facts and semantic extraction targets,
    since the Owner command alone can merge rows or omit missing fields.
    """
    semantic = {item.get("candidate_ref"): item for item in semantic_payload.get("candidates", ())
                if isinstance(item, dict)}
    return {
        candidate.candidate_ref: hashlib.sha256(stable_json({
            "record_type": candidate.record_type,
            "command": candidate.command,
            "visual_facts": candidate.visual_facts,
            "semantic_candidate": semantic.get(candidate.candidate_ref),
            "source_hashes": {ref: source_hashes[ref] for ref in candidate.source_refs},
        }).encode()).hexdigest()
        for candidate in compiled.candidates
    }


def visual_result_from_checkpoint(visual: dict[str, Any]) -> VisualVerificationResultV1:
    """Hydrate the original source forms, field reads, risks and failures with zero calls."""
    return VisualVerificationResultV1(
        schema_version=str(visual.get("schema_version") or ""),
        performed=bool(visual.get("performed")),
        blind_reads=tuple(
            dict(item)
            for item in visual.get("blind_reads") or ()
            if isinstance(item, dict)
        ),
        risks=tuple(
            dict(item)
            for item in visual.get("risks") or ()
            if isinstance(item, dict)
        ),
        usage={"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0},
        model_call_count=0,
        runtime_fingerprint=str(visual.get("runtime_fingerprint") or runtime_fingerprint()),
        technical_failures=tuple(dict(item) for item in visual.get("technical_failures") or () if isinstance(item, dict)),
        failed_candidate_refs=tuple(
            str(item) for item in visual.get("failed_candidate_refs") or ()
        ),
        skipped_candidate_refs=tuple(
            str(item) for item in visual.get("skipped_candidate_refs") or ()
        ),
        model_routes=tuple(dict(item) for item in visual.get("model_routes") or () if isinstance(item, dict)),
        source_forms=tuple(dict(item) for item in visual.get("source_forms") or () if isinstance(item, dict)),
        observation_fingerprints=dict(visual.get("observation_fingerprints") or {}),
    )
