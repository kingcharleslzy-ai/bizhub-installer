"""Stable activation gate for electricity operations."""

from backend.architecture.enterprise_operations_public import PrivateOperationsModuleDisabledError
from backend.modules.platform.agent_runtime.public import (
    runtime_module_is_enabled as _module_is_enabled,
    require_runtime_module_enabled as require_module_enabled,
)

from .policy import ElectricityPolicy

MODULE_ID = "electricity"


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)


def require_electricity_module_enabled(*, registry=None) -> None:
    require_module_enabled(MODULE_ID, "electricity_module_disabled", registry=registry)


__all__ = [
    "ElectricityPolicy",
    "PrivateOperationsModuleDisabledError",
    "module_is_enabled",
    "require_electricity_module_enabled",
]


def external_sync_contribution():
    """Contribute this module's external-sync source to the operations shell."""
    from .external_sync import external_sync_contribution as provide

    return provide()


__all__.append("external_sync_contribution")


# Read-only symbols resolvable through "electricity.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()


async def sync_erpnext_snapshot(plan, result, *, apply):
    from .erpnext_records import sync_snapshot

    return await sync_snapshot(plan, result, apply=apply)
