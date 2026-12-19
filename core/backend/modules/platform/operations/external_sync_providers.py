"""Assemble external-sync source providers only from the Host's enabled Manifest modules.

This is a projection, not a second source list and not a second status rule.
Each customer module contributes its own collector-status branch through the
``operations.external_sync.<module_id>`` capability; the platform shell only
freezes the aggregation order, dispatches one call per source and normalizes the
result into the shared operations payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable



@dataclass(frozen=True)
class ExternalSyncContext:
    """Everything the platform shell already resolved once per payload build."""

    db: Any
    now: datetime
    local_health_dir: Path
    browser_tabs: dict[str, Any]


@dataclass(frozen=True)
class ExternalSyncSource:
    key: str
    order: int
    status: Callable[[ExternalSyncContext], Awaitable[dict[str, Any]]]
    coverage_name: str = ""


@dataclass(frozen=True)
class ExternalSyncContribution:
    module_id: str
    sources: tuple[ExternalSyncSource, ...]


def assemble_external_sync_sources(registry: Any) -> dict[str, ExternalSyncSource]:
    """Resolve external-sync sources through this Registry, rejecting duplicates."""
    sources: dict[str, ExternalSyncSource] = {}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"operations.external_sync.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(
            capability, "external_sync_contribution"
        )()
        if (
            not isinstance(contribution, ExternalSyncContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"external_sync_provider_mismatch:{module_id}")
        for source in contribution.sources:
            if source.key in sources:
                raise ValueError(f"external_sync_source_duplicate:{source.key}")
            sources[source.key] = source
    return sources


_EXTERNAL_SYNC_SOURCES: tuple[ExternalSyncSource, ...] | None = None
_EXTERNAL_SYNC_HOST: Any = None


def external_sync_sources() -> list[ExternalSyncSource]:
    global _EXTERNAL_SYNC_SOURCES, _EXTERNAL_SYNC_HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _EXTERNAL_SYNC_SOURCES is None or _EXTERNAL_SYNC_HOST is not host:
        assembled = assemble_external_sync_sources(host.registry)
        _EXTERNAL_SYNC_HOST = host
        _EXTERNAL_SYNC_SOURCES = tuple(
            sorted(assembled.values(), key=lambda item: (item.order, item.key))
        )
    return list(_EXTERNAL_SYNC_SOURCES)


def reset_external_sync_sources_cache() -> None:
    global _EXTERNAL_SYNC_SOURCES, _EXTERNAL_SYNC_HOST
    _EXTERNAL_SYNC_SOURCES = None
    _EXTERNAL_SYNC_HOST = None
