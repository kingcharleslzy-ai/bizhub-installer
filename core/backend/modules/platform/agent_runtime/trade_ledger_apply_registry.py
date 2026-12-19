"""Registry-backed apply entrypoints for the trade ledger hub.

Apply callables are resolved by ``record_type`` from the Runtime Registry
``apply_entrypoint`` declarations instead of static customer-module imports,
so the hub keeps no function-name mapping of its own.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

logger = logging.getLogger(__name__)

def _resolve_apply_entrypoint(ref: str) -> Any:
    path, _, name = ref.partition(":")
    if path.endswith(".py"):
        path = path[:-3]
    module = importlib.import_module(path.replace("/", "."))
    return getattr(module, name)


def apply_entrypoints(*, registry: Any) -> dict[str, Any]:
    """Resolve every declared ``apply_entrypoint`` keyed by record_type."""

    entrypoints: dict[str, Any] = {}
    for module in registry.payload.get("modules", []):
        for owner in (module.get("ownership") or {}).get("record_types") or []:
            record_type = owner.get("record_type")
            ref = owner.get("apply_entrypoint")
            if not record_type or not ref:
                continue
            try:
                entrypoints[str(record_type)] = _resolve_apply_entrypoint(str(ref))
            except Exception as exc:
                logger.warning(
                    "trade_ledger_apply_entrypoint_unresolved record_type=%s ref=%s error=%s",
                    record_type,
                    ref,
                    exc,
                )
    return entrypoints


def resolve(record_type: str, *, registry: Any) -> Any:
    """Return the declared apply entrypoint for ``record_type`` or None."""

    return apply_entrypoints(registry=registry).get(record_type)
