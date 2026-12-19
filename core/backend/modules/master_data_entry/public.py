"""Public policy port and activation gate for the generic master-data entry module."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import (
    runtime_module_is_enabled as _module_is_enabled,
    require_runtime_module_enabled as require_module_enabled,
)

from .policy import MasterDataEntryPolicy

MODULE_ID = "master_data_entry"

_GOVERNANCE_EXPORTS = frozenset({
    "apply_business_party_merge",
    "preview_business_party_merge",
    "preview_confirmed_product_alias_change",
})


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)


def require_master_data_entry_module_enabled(*, registry=None) -> None:
    require_module_enabled(MODULE_ID, "master_data_entry_module_disabled", registry=registry)


def edit_datasets():
    """通用更正数据集（计量单位），经能力 ``business.edit_datasets.master_data_entry`` 取。"""
    from .edit_datasets import edit_datasets as provide

    return provide()


def __getattr__(name: str):
    if name in _GOVERNANCE_EXPORTS:
        from . import governance

        return getattr(governance, name)
    raise AttributeError(name)


__all__ = [
    "MasterDataEntryPolicy",
    "edit_datasets",
    "module_is_enabled",
    "require_master_data_entry_module_enabled",
    *sorted(_GOVERNANCE_EXPORTS),
]


# Read-only symbols resolvable through "master_data_entry.read"; writer functions never enter.
__read_api__: tuple[str, ...] = (
    "preview_business_party_merge",
    "preview_confirmed_product_alias_change",
)
