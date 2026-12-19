"""Stable activation gate for the office daily archive."""

from backend.architecture.enterprise_operations_public import PrivateOperationsModuleDisabledError
from backend.modules.platform.agent_runtime.public import (
    runtime_module_is_enabled as _module_is_enabled,
    require_runtime_module_enabled as require_module_enabled,
)

from .policy import OfficeDailyPolicy

MODULE_ID = "office_daily"


def _configured() -> bool:
    from .policy import office_daily_policy

    return office_daily_policy() is not None


def module_is_enabled(*, registry=None) -> bool:
    """Profile 启用且企业交了归档参数才算启用；没配置不套用别家的群名。"""
    return _module_is_enabled(MODULE_ID, registry=registry) and _configured()


def require_office_daily_module_enabled(*, registry=None) -> None:
    require_module_enabled(MODULE_ID, "office_daily_module_disabled", registry=registry)
    if not _configured():
        raise PrivateOperationsModuleDisabledError(MODULE_ID, "office_daily_module_disabled")


__all__ = [
    "OfficeDailyPolicy",
    "PrivateOperationsModuleDisabledError",
    "module_is_enabled",
    "require_office_daily_module_enabled",
    "agent_contracts",
]


def agent_contracts(*, identifier_grammar):
    """Expose module-owned observation contracts to the authenticated Host assembly."""
    from .agent_contracts import agent_contracts as provide

    return provide(identifier_grammar=identifier_grammar)


def compiler_policy_contribution():
    """Expose the module's compiler policy slots to the platform compilers."""
    from .compiler_policy import compiler_policy_contribution as provide

    return provide()


__all__.append("compiler_policy_contribution")


def workbench_contribution():
    """Contribute this module's share of the WeChat workbench tables."""
    from .workbench import workbench_contribution as provide

    return provide()


__all__.append("workbench_contribution")


# Read-only symbols resolvable through "office_daily.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()


def document_catalog_contribution():
    """Expose this module's legacy-document enumerators to the document kernel (backfill pack)."""
    from .document_catalog import document_catalog_contribution as provide

    return provide()


__all__.append("document_catalog_contribution")
