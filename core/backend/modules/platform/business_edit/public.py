"""Public controlled-edit router provider."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled
from backend.routers.business_edit import router as business_edit_router

MODULE_ID = "platform.business_edit"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()


__all__ = ["MODULE_ID", "business_edit_router", "module_is_enabled"]


# Read-only symbols resolvable through "platform.business_edit.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
