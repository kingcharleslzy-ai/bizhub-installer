"""Public build-time API for `kernel.module_builder`.

The module owns the CP-5 artifact builders, packaging allowlists and the
formal manifest loader registered in its manifest; it has no runtime surface.
"""

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "kernel.module_builder"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


__all__ = ["MODULE_ID", "module_is_enabled"]
