"""Public rule-governance kernel surface.

Build-time rule placement, the repository manifest catalog and the module
manifest projection are read-only governance answers.  Cross-module callers
bind this surface instead of the package internals; nothing here loads a
database or applies a business fact.
"""

from __future__ import annotations


MODULE_ID = "kernel.rule_governance"

_GOVERNANCE_EXPORTS = frozenset(
    {
        "CATALOG_PATH",
        "RULE_CHANGE_PLAN_SCHEMA_VERSION",
        "RuleGovernanceError",
        "SURFACE_INDEX_PATH",
        "build_all_indexes",
        "build_manifest_v2",
        "build_repository_manifest_catalog",
        "build_surface_ownership_index",
        "plan_rule_change",
        "read_generated_index",
        "render_json",
        "sha256_bytes",
    }
)

_MODULE_MANIFEST_EXPORTS = frozenset(
    {
        "BUSINESS_WRITE_MODE",
        "ModuleManifestError",
        "build_system_map",
        "check_module_manifest_drift",
        "explain_module_metric",
        "get_metric_definition",
        "get_module_evidence",
        "get_module_manifest",
        "list_module_anomalies",
        "list_metric_definitions",
        "list_module_manifests",
        "metric_definitions",
        "reset_module_manifest_source_index_cache",
        "strict_live_readonly_read_apis",
        # Owner-preview internals still bound by platform.agent_runtime; they
        # are listed here so that dependency stays declared and auditable
        # until the owner-preview surface is narrowed.
        "_bounded_value",
        "_build_action_guidance",
        "_copy",
        "_sqlite_db_path_from_settings",
        "_table_exists",
    }
)


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _module_is_enabled

    return _module_is_enabled(MODULE_ID)


def __getattr__(name: str):
    if name in _GOVERNANCE_EXPORTS:
        import backend.kernel.rule_governance as _rule_governance

        return getattr(_rule_governance, name)
    if name in _MODULE_MANIFEST_EXPORTS:
        from . import module_manifest_service as _module_manifest_service

        return getattr(_module_manifest_service, name)
    raise AttributeError(name)


__all__ = [
    "MODULE_ID",
    "module_is_enabled",
    *sorted(_GOVERNANCE_EXPORTS),
    *sorted(_MODULE_MANIFEST_EXPORTS),
]
