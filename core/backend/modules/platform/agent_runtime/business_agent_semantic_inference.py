"""Shared reader configuration, inference checkpoints and installed business knowledge."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from backend.config import settings
from .business_agent_source_manifest import SourceManifestV1
from .contributions import AgentKnowledgeProjection


class SemanticInferenceError(RuntimeError):
    """A model/tool/contract failure; never a business Review."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        retryable: bool,
        source_refs: tuple[str, ...] = (),
        model_call_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.source_refs = source_refs
        self.model_call_count = max(0, int(model_call_count))


@dataclass(frozen=True)
class SemanticModelConfig:
    base_url: str
    api_key: str
    primary_model: str = field(default_factory=lambda: settings.agent_model)
    visual_model: str = field(default_factory=lambda: settings.resolved_agent_visual_model)
    visual_provider: str = "cliproxy"
    visual_base_url: str | None = None
    visual_api_key: str | None = None
    visual_region_tools_enabled: bool = True
    visual_fallback_provider: str | None = None
    visual_fallback_base_url: str | None = None
    visual_fallback_api_key: str | None = None
    visual_fallback_model: str | None = None
    reasoning_effort: str = "medium"
    image_detail: str = "high"
    timeout_seconds: int = 900
    execution_timeout_seconds: float | None = None
    transport_max_attempts: int = 1


@dataclass(frozen=True)
class SemanticClusterInferenceResult:
    semantic_candidates: dict[str, Any]
    tool_bundle: dict[str, Any] | None
    model: str
    usage: dict[str, int]
    call_usages: tuple[dict[str, int], ...]
    model_call_count: int
    context_call_count: int
    window_results: tuple[dict[str, Any], ...]
    technical_failures: tuple[dict[str, Any], ...]
    runtime_version: str
    processed_part_refs: tuple[str, ...]
    historical_context_groups: tuple[dict[str, Any], ...] = ()
    historical_corrections: tuple[dict[str, Any], ...] = ()
    stage_results: tuple[dict[str, Any], ...] = ()


def read_semantic_knowledge(*, manifest: SourceManifestV1) -> AgentKnowledgeProjection:
    """本批适用的读单规则（只按登记的单据种类取）。不带历史纠错经验和历史例子（所有者 12-06 晚批“读单做减法”：
    经验经人确认后变成读单说明、主数据或评测用例，不直接塞回模型）。"""
    from .agent_host import installed_agent_host
    from .contributions import AgentKnowledgeScope, read_agent_knowledge

    host = installed_agent_host()
    specs = tuple(spec for spec in host.record_specs if manifest.agent_name in spec.agents)
    return read_agent_knowledge(host.contracts, scope=AgentKnowledgeScope(
        scene="source_interpretation", consumer=manifest.agent_name,
        record_types=tuple(spec.record_type for spec in specs),
    ))
