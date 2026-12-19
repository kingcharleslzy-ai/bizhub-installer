"""Public identity-kernel router provider."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled
from backend.routers.auth import router as auth_router
from .constant_time import constant_time_text_equal

MODULE_ID = "kernel.identity"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()


__all__ = ["MODULE_ID", "auth_router", "module_is_enabled", "constant_time_text_equal"]


# Read-only symbols resolvable through "kernel.identity.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
