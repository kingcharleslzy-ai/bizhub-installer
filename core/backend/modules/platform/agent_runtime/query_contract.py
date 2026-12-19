"""Customer-neutral query policy contributed by an enabled role's module.

These trusted build-time providers supply enterprise-specific read-only business
rules for the bot cluster and gate registered business-fact readers against the
Host's active Runtime Registry. They do not grant authorization or own a task
loop, database, or business writer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class AgentQueryPolicy:
    agent_name: str
    # Called at Host assembly with the enabled modules and the Registry being
    # installed (not yet queryable through get_runtime_registry).
    bind_modules: Callable[[frozenset[str], Any], AgentQueryPolicy] | None = None
    # Enterprise read-only policy descriptor (exposes optional ``business_rules()``
    # and ``enterprise_rule_markdown_paths`` for dynamic bot-cluster injection).
    director: Any = None


def runtime_modules() -> frozenset[str]:
    from backend.architecture.profile_registry import get_runtime_registry

    return frozenset(item["module_id"] for item in get_runtime_registry().payload.get("modules", []))


def require_business_tool(
    name: str,
    enabled_modules: frozenset[str] | None = None,
) -> None:
    """Gate a registered business-fact reader against the Host's active modules."""
    from backend.architecture.profile_registry import get_runtime_registry, registered_business_facts

    payload = get_runtime_registry().payload
    enabled = frozenset(item["module_id"] for item in payload.get("modules", []))
    if enabled_modules is not None:
        enabled &= enabled_modules
    required: frozenset[str] | None = None
    for fact in registered_business_facts(payload):
        if str(fact["tool"]) == name:
            required = frozenset(fact["requires_modules"]) | {str(fact["declared_by"])}
            break
    if required is None or not (required <= enabled):
        raise PermissionError(f"query_tool_module_unavailable:{name}")
