"""模块登记提供默认阈值，ERPNext 私有笔记保存覆盖；同步调用只读进程快照。"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import acting_agent, business_data_cache_scope, is_preview_only, shared_cache_root, write_shared_cache


logger = logging.getLogger(__name__)

_NOTE = ("owner-thresholds:v1", "所有者业务阈值")
_REVISION_KEY = "owner-thresholds-revision"
DEFAULTS_SYMBOL = "OWNER_THRESHOLD_DEFAULTS"
PREVIEWERS_SYMBOL = "THRESHOLD_IMPACT_PREVIEWERS"


def _module_leaf(module_id: str) -> str:
    return str(module_id or "").rsplit(".", 1)[-1]


def source_module_capabilities(registry: Any) -> dict[str, str]:
    """``{scope: read capability}`` of every enabled module that registers threshold defaults.

    Read from the Runtime Registry: a module contributes when its own
    ``{module_id}.read`` capability exports ``OWNER_THRESHOLD_DEFAULTS``. The
    table scope is the module id's leaf; two contributors sharing a leaf reject.
    """

    import importlib

    found: dict[str, str] = {}
    for module in registry.payload.get("modules", []):
        module_id = str(module.get("module_id") or "")
        capability = f"{module_id}.read"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        public_api = str((module.get("package") or {}).get("public_api") or "").partition(":")[0]
        if not public_api:
            continue
        if DEFAULTS_SYMBOL not in getattr(importlib.import_module(public_api), "__read_api__", ()):
            continue
        scope = _module_leaf(module_id)
        if scope in found:
            raise ValueError(f"owner_threshold_scope_duplicate:{scope}")
        found[scope] = capability
    return found


def _installed_registry() -> Any:
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    return installed_agent_host().registry


_CONTRIBUTORS: tuple[Any, dict[str, str]] | None = None


def installed_source_modules() -> dict[str, str]:
    """Contributors in the process Registry, resolved once per Registry.

    The installed Host's Registry when there is one; a cold entrypoint that never
    installs a Host answers from its declared Registry (the same Profile).
    """

    global _CONTRIBUTORS
    try:
        registry = _installed_registry()
    except RuntimeError:
        from backend.architecture.profile_registry import get_runtime_registry

        registry = get_runtime_registry()
    if _CONTRIBUTORS is None or _CONTRIBUTORS[0] is not registry:
        _CONTRIBUTORS = (registry, source_module_capabilities(registry))
    return _CONTRIBUTORS[1]


# One resolved OWNER_THRESHOLD_DEFAULTS() per source module, per process.
# The defaults files are pure code (constants or literals), so the first
# resolution is authoritative for the process lifetime; cleared together
# with the published snapshot by reset_published_owner_thresholds().
_SOURCE_DEFAULTS_CACHE: dict[str, Mapping[str, Mapping[str, Any]]] = {}


def _module_owner_threshold_defaults(module_id: str) -> Mapping[str, Mapping[str, Any]]:
    """Resolve one source module's ``OWNER_THRESHOLD_DEFAULTS()`` by capability.

    Shared by ``owner_threshold()`` here and ``owner_threshold_pack``'s
    seeding derive, so both always see the same registered defaults.  Raises
    ``RuntimeRegistryError`` (module disabled or capability missing) or
    ``KeyError`` (unknown ``module_id``) to the caller.
    """

    cached = _SOURCE_DEFAULTS_CACHE.get(module_id)
    if cached is not None:
        return cached

    registry = _installed_registry()
    capability = installed_source_modules()[module_id]
    provider = registry.resolve_capability(capability, DEFAULTS_SYMBOL)
    defaults = {str(key): spec for key, spec in provider().items()}
    _SOURCE_DEFAULTS_CACHE[module_id] = defaults
    return defaults


@dataclass(frozen=True, slots=True)
class OwnerThresholds:
    """One site-scoped snapshot of explicitly stored overrides."""

    digest: str
    rows: Mapping[tuple[str, str], str]
    # Site identity retained under the original public field name.
    database_identity: str = ""


_PUBLISHED: OwnerThresholds | None = None


def _rows_digest(rows: list[tuple[str, str, str]]) -> str:
    payload = json.dumps(sorted(rows), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _threshold_client():
    from backend.architecture.profile_registry import get_runtime_registry

    client = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient")
    with acting_agent(None):
        return client.from_settings()


def _external_revision():
    # Shared runtime cache is atomic across workers. Only the revision marker goes on disk.
    try:
        return (shared_cache_root() / f"{_REVISION_KEY}.json").stat().st_mtime_ns
    except FileNotFoundError:
        return None


async def threshold_note(change=None):
    erp = _threshold_client()
    try:
        state = await erp.private_note_state(*_NOTE, change)
        if change is not None and not is_preview_only():
            write_shared_cache(_REVISION_KEY, None)
        return state
    finally:
        await erp.close()


async def load_owner_thresholds(db: AsyncSession | None = None) -> OwnerThresholds:
    """一次读取覆盖值，按内容复用快照。请求热路径只读内存。"""
    global _PUBLISHED
    erp = _threshold_client()
    try:
        state = await erp.private_note_state(*_NOTE)
        identity = erp.site_identity
        if db is not None:
            from backend.modules.platform.agent_attention.public import uses_local_business_history

            if uses_local_business_history():
                identity = f"{identity}/{business_data_cache_scope(db)}"
    finally:
        await erp.close()
    rows = {}
    for ref, value in state.get("overrides", {}).items():
        module, key = ref.split("/", 1)
        rows[module, key] = str(value)
    digest = _rows_digest([(m, k, value) for (m, k), value in rows.items()]) if rows else "empty"
    if _PUBLISHED is None or (_PUBLISHED.database_identity, _PUBLISHED.digest) != (identity, digest):
        _PUBLISHED = OwnerThresholds(digest=digest, rows=rows, database_identity=identity)
    return _PUBLISHED


def reset_published_owner_thresholds() -> None:
    """Drop the published snapshot and the resolved per-module defaults."""

    global _PUBLISHED, _CONTRIBUTORS
    _PUBLISHED = None
    _CONTRIBUTORS = None
    _SOURCE_DEFAULTS_CACHE.clear()


def get_owner_threshold(module_id: str, key: str, default):
    """Return the reviewed override for ``(module_id, key)``, or ``default``.

    Fail-open, matching ``attendance_policy._DEFAULT_POLICY``'s semantics: the
    snapshot being unpublished, the row being absent, or the stored value
    being unparseable into ``type(default)`` are all indistinguishable from
    "no override" and return ``default`` unchanged.  The return type always
    matches ``default``'s type (``Decimal`` in, ``Decimal`` out; ``int`` in,
    ``int`` out; ``float`` in, ``float`` out).
    """

    snapshot = _PUBLISHED
    if snapshot is None:
        return default
    raw = snapshot.rows.get((str(module_id), str(key)))
    return _typed_value(raw, default)


def _typed_value(raw, default):
    if raw is None:
        return default
    try:
        value = Decimal(raw)
        if not value.is_finite():
            return default
        if isinstance(default, bool):
            return default
        if isinstance(default, Decimal):
            return value
        if isinstance(default, int):
            if value != value.to_integral_value():
                return default
            return int(value)
        if isinstance(default, float):
            return float(value)
    except (InvalidOperation, ValueError, TypeError, ArithmeticError):
        return default
    return default


def list_owner_threshold_defaults() -> dict[str, dict[str, Mapping[str, Any]]]:
    """返回当前 Profile 已登记的全部模块默认阈值表（供只读影响预演统一查询，避免跨模块导入私有函数）。"""
    out: dict[str, dict[str, Mapping[str, Any]]] = {}
    for module_id in installed_source_modules():
        try:
            out[module_id] = dict(_module_owner_threshold_defaults(module_id))
        except Exception:
            continue
    return out


def resolve_owner_threshold_previewer(module_id: str, key: str) -> Any | None:
    """按模块读能力解析业务模块登记的只读阈值预演器（``THRESHOLD_IMPACT_PREVIEWERS``）。

    有活跃 Profile 时严格遵守模块登记（未启用的模块绝不加载）；未声明 Profile 的冷调用
    （如隔离只读验证）才退回按通用模块公开 ``__read_api__`` 解析，零静态反向依赖。
    """
    import importlib

    registry = None
    try:
        registry = _installed_registry()
    except RuntimeError:
        try:
            from backend.architecture.profile_registry import get_runtime_registry

            registry = get_runtime_registry()
        except Exception:
            registry = None

    if registry is not None:
        capability = installed_source_modules().get(module_id)
        if not capability:
            return None
        public_api = ""
        for module in registry.payload.get("modules", []):
            mod_id = str(module.get("module_id") or "")
            if mod_id == module_id or _module_leaf(mod_id) == module_id:
                if capability in (module.get("capabilities") or {}).get("provides", []):
                    public_api = str((module.get("package") or {}).get("public_api") or "").partition(":")[0]
                    break
        if not public_api:
            return None
        if PREVIEWERS_SYMBOL not in getattr(importlib.import_module(public_api), "__read_api__", ()):
            return None
        provider = registry.resolve_capability(capability, PREVIEWERS_SYMBOL)
    else:
        if not module_id or "." in module_id:
            return None
        try:
            public_mod = importlib.import_module(f"backend.modules.{module_id}.public")
        except Exception:
            return None
        if PREVIEWERS_SYMBOL not in getattr(public_mod, "__read_api__", ()):
            return None
        provider = getattr(public_mod, PREVIEWERS_SYMBOL, None)

    mapping = provider() if callable(provider) else provider
    if not isinstance(mapping, Mapping):
        return None
    return mapping.get(key)


def owner_threshold(module_id: str, key: str):
    """Return the reviewed override for ``(module_id, key)``, defaulting to the
    value the module itself registered as ``OWNER_THRESHOLD_DEFAULTS``.

    This is the "read it by name" entry point business code calls instead of
    keeping a module constant plus a per-key accessor: the default comes from
    the module's ``OWNER_THRESHOLD_DEFAULTS()[key]["value"]`` (resolved
    through its read capability, same resolution the seeding pack uses), then
    the existing :func:`get_owner_threshold` applies any reviewed table
    override on top with its fail-open semantics.  An unregistered ``key``
    (or ``module_id``) raises ``KeyError`` instead of quietly inventing a
    value, so a misspelled key fails in the test that exercises it.
    """

    defaults = _module_owner_threshold_defaults(module_id)
    try:
        spec = defaults[key]
    except KeyError:
        raise KeyError(
            f"owner_threshold: {module_id}/{key} is not registered in "
            f"{module_id}'s OWNER_THRESHOLD_DEFAULTS"
        ) from None
    return get_owner_threshold(module_id, key, spec["value"])


async def refresh_owner_thresholds(sessions) -> bool:
    """Reload native overrides at startup or after their shared revision changes."""
    try:
        if not installed_source_modules():
            return True
        await load_owner_thresholds(None)
    except Exception:
        logger.warning("owner_thresholds refresh failed; keeping the last published snapshot", exc_info=True)
        return False
    return True


# 各进程下一次业务事务按原生笔记的修改标记刷新。
from backend.kernel.runtime.public import register_published_snapshot_refresher as _register_snapshot_refresher  # noqa: E402

_register_snapshot_refresher("platform.agent_runtime.owner_thresholds", refresh_owner_thresholds,
                            external_revision=_external_revision)


__all__ = [
    "OwnerThresholds",
    "get_owner_threshold",
    "installed_source_modules",
    "list_owner_threshold_defaults",
    "load_owner_thresholds",
    "owner_threshold",
    "refresh_owner_thresholds",
    "reset_published_owner_thresholds",
    "resolve_owner_threshold_previewer",
    "source_module_capabilities",
]
