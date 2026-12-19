"""Shared fail-closed gate mechanics for the private operations pack."""

from __future__ import annotations

from typing import Any


class PrivateOperationsModuleDisabledError(RuntimeError):
    """Fail before disabled private operations code reaches a DB or Owner."""

    def __init__(self, module_id: str, code: str) -> None:
        self.code = code
        super().__init__(f"{code}: {module_id} is not enabled")


def module_is_enabled(module_id: str, *, registry: Any) -> bool:
    return any(
        item.get("module_id") == module_id
        for item in registry.payload.get("modules", [])
    )


def require_module_enabled(module_id: str, error_code: str, *, registry: Any) -> None:
    if not module_is_enabled(module_id, registry=registry):
        raise PrivateOperationsModuleDisabledError(module_id, error_code)


__all__ = [
    "PrivateOperationsModuleDisabledError",
    "module_is_enabled",
    "require_module_enabled",
]
