"""Public activation gate for the generic manual-entry module (事项 #220)."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import runtime_module_is_enabled as _module_is_enabled

MODULE_ID = "entry"


def module_is_enabled(*, registry=None) -> bool:
    """模块装没装（构建时）；站点开没开员工录入另看 ``settings.manual_entry_enabled``（企业档案默认关）。"""
    return _module_is_enabled(MODULE_ID, registry=registry)


__all__ = ["MODULE_ID", "module_is_enabled"]
