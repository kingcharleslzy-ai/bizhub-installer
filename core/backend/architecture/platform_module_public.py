"""Shared activation helpers for customer-neutral platform modules.

This module only reads the existing Profile Registry.  It does not maintain a
second module list, dispatch business actions, or authorize writes.
"""

from __future__ import annotations

from backend.architecture.profile_registry import get_runtime_registry


class PlatformModuleDisabledError(RuntimeError):
    """Stable fail-closed error for a module absent from the active Profile."""

    def __init__(self, module_id: str):
        super().__init__(f"platform_module_disabled: {module_id}")
        self.code = "platform_module_disabled"
        self.module_id = module_id


def module_is_enabled(module_id: str) -> bool:
    return any(
        str(item.get("module_id") or "") == module_id
        for item in get_runtime_registry().payload.get("modules") or []
    )


def require_module_enabled(module_id: str) -> None:
    if not module_is_enabled(module_id):
        raise PlatformModuleDisabledError(module_id)


__all__ = [
    "PlatformModuleDisabledError",
    "module_is_enabled",
    "require_module_enabled",
]
