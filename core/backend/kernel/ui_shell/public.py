"""Public UI-shell activation surface."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "kernel.ui_shell"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()


__all__ = ["MODULE_ID", "module_is_enabled"]


# Read-only symbols resolvable through "kernel.ui_shell.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
