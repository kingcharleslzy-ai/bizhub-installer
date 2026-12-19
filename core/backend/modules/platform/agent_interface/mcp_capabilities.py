"""Assemble MCP interface slot providers only from the Host's enabled Manifest modules.

This is a projection, not a second list of agent tools or writers.  Each
customer module contributes its own company-agent tools, business query
context, and answered-review inventory stocktake through the
``agent.interface.mcp.<module_id>`` capability; the platform shell only
dispatches.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from backend.modules.platform.agent_runtime.public import installed_agent_host


@dataclass(frozen=True)
class McpCompanyTools:
    """Company-level agent tools contributed by one customer module."""

    list_tools: Callable[[], Any]
    get_tool: Callable[[str], Any]
    run_tool: Callable[..., Awaitable[Any]]
    error_type: type[Exception]


@dataclass(frozen=True)
class McpAnsweredReviewInventory:
    """Answered-review inventory stocktake writer contributed by one customer module."""

    apply_stocktake: Callable[..., Awaitable[Any]]
    error_type: type[Exception]


@dataclass(frozen=True)
class McpInterfaceContribution:
    module_id: str
    company_tools: McpCompanyTools | None = None
    answered_review_inventory: McpAnsweredReviewInventory | None = None


@dataclass(frozen=True)
class McpInterfaceSlots:
    company_tools: McpCompanyTools | None
    answered_review_inventory: McpAnsweredReviewInventory | None


_SLOT_FIELDS = (
    "company_tools",
    "answered_review_inventory",
)


def assemble_mcp_interface_slots(registry: Any) -> McpInterfaceSlots:
    """Resolve MCP interface providers through this Registry, rejecting duplicates."""
    slots: dict[str, Any] = {field: None for field in _SLOT_FIELDS}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"agent.interface.mcp.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "mcp_interface_contribution")()
        if (
            not isinstance(contribution, McpInterfaceContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"mcp_interface_provider_mismatch:{module_id}")
        for field in _SLOT_FIELDS:
            provider = getattr(contribution, field)
            if provider is None:
                continue
            if slots[field] is not None:
                raise ValueError(f"mcp_interface_slot_duplicate:{field}")
            slots[field] = provider
    return McpInterfaceSlots(**slots)


_MCP_INTERFACE_SLOTS_CACHE: tuple[Any, McpInterfaceSlots] | None = None


def mcp_interface_slots() -> McpInterfaceSlots:
    global _MCP_INTERFACE_SLOTS_CACHE
    registry = installed_agent_host().registry
    if _MCP_INTERFACE_SLOTS_CACHE is None or _MCP_INTERFACE_SLOTS_CACHE[0] is not registry:
        slots = assemble_mcp_interface_slots(registry)
        _MCP_INTERFACE_SLOTS_CACHE = (registry, slots)
    return _MCP_INTERFACE_SLOTS_CACHE[1]
