"""Public runtime-kernel composition surface."""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase

from . import identifier_grammar as _identifier_grammar
from .comment_payload import decode_comment_payload
from .documents import DOCUMENT_KERNEL_EXPORTS


class Base(DeclarativeBase):
    """One metadata registry; engines and customer configuration belong to the Host."""

    pass


MODULE_ID = "kernel.runtime"


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _module_is_enabled

    return _module_is_enabled(MODULE_ID)


def release_free_heap() -> None:
    """Return freed glibc heap to the OS after a large transient computation; a no-op where malloc_trim is absent."""
    try:
        import ctypes

        ctypes.CDLL(None).malloc_trim(0)
    except Exception:
        pass


class BackgroundPacer:
    """后台重算的共用节拍：算完一次重的（用时不到 ``cheap_seconds`` 的不算），下一次至少隔它用时的 ``gap`` 倍。
    同一个节拍管的重算合起来最多占约 1/(gap+1) 的时间，不论有多少份；各后台循环都用它，不各自定留多久。"""

    def __init__(self, *, gap: float = 4.0, cheap_seconds: float = 1.0) -> None:
        self.gap = gap
        self.cheap_seconds = cheap_seconds
        self.not_before = 0.0

    def ready(self) -> bool:
        import time

        return time.monotonic() >= self.not_before

    def spent(self, seconds: float) -> None:
        import time

        if seconds >= self.cheap_seconds:
            self.not_before = max(self.not_before, time.monotonic() + self.gap * seconds)


def _compose_http() -> None:
    from fastapi import APIRouter

    router = APIRouter()

    @router.get("/health")
    @router.get("/api/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": "0.2.0"}

    globals().update(router=router, health=health)


def __getattr__(name: str):
    if name in {"get_site_config", "site_config_value", "is_production_ledger_site"}:
        from . import site_config as _site_config

        return getattr(_site_config, "get" if name == "site_config_value" else name)
    if name in {"router", "health"}:
        _compose_http()
        return globals()[name]
    if name in {
        "repository_root",
        "resolve_runtime_path",
        "session_database_identity",
        "stable_runtime_data_root",
        "sqlite_database_path",
    }:
        from . import runtime_path_service as _runtime_path_service

        return getattr(_runtime_path_service, name)
    if name in {"SnapshotPreparing", "drop_shared_cache", "read_shared_cache", "shared_cache_revision", "shared_cache_root", "write_shared_cache"}:
        from . import shared_cache as _shared_cache

        return getattr(_shared_cache, name)
    if name in {"acting_agent", "acting_sources", "current_acting_agent", "current_acting_sources"}:
        from . import acting_agent as _acting_agent

        return getattr(_acting_agent, name)
    if name in {"check_finished_product"}:
        from . import validation as _validation

        return getattr(_validation, name)
    if name in {"ProcessRoute", "RepeatableSteps", "RepeatOutcome"}:
        from . import process_route as _process_route

        return getattr(_process_route, name)
    if name in {
        "BUSINESS_WRITE_OWNERSHIP_SCHEMA_VERSION",
        "REVIEW_ONLY_ENTRYPOINT",
        "BusinessWriteOwner",
        "BusinessWriteOwnership",
        "BusinessWriteOwnershipRegistryError",
        "assemble_business_write_ownership",
        "get_business_write_owner",
        "list_business_write_owners",
        "summarize_business_write_ownership",
        "validate_business_write_ownership",
    }:
        from . import business_write_ownership_service as _business_write_ownership

        return getattr(_business_write_ownership, name)
    if name in {"AsyncReadModelCache", "LIVE_CHECK", "REALTIME", "SUMMARY", "forget_summaries", "note_computed_at",
                "once_per_read", "read_memo", "read_summary", "register_read_model", "registered_read_models"}:
        from . import read_model_cache as _read_model_cache

        return getattr(_read_model_cache, name)
    if name in {
        "CommittedRevisionSession",
        "business_data_cache_scope",
        "business_data_cache_version",
        "invalidate_business_read_caches",
        "mark_published_snapshots_stale",
        "refresh_published_snapshots",
        "register_business_read_cache",
        "register_published_snapshot_refresher",
        "registered_business_read_cache_names",
    }:
        from . import cache_invalidation_service as _cache_invalidation

        return getattr(_cache_invalidation, name)
    if name in {"defer_external_batch", "defer_external_write"}:
        from . import external_write_service as _external_write

        return getattr(_external_write, name)
    if name == "run_decision_pack":
        from . import decision_packs as _decision_packs

        return _decision_packs.run_decision_pack
    if name in {
        "BUSINESS_YEAR_SCOPE",
        "business_aware",
        "business_iso",
        "business_now",
        "business_time",
        "business_zone",
        "utc_time",
        "collapse_top_items",
        "date_column_year_filter",
        "get_business_year_scope",
        "iso_date",
        "month_bucket",
        "month_start",
        "parse_quantity_num",
        "rolling_dates",
        "year_bounds",
    }:
        from . import business_year as _business_year
        from . import dashboard_time_series as _time_series
        from . import quantity_parser as _quantity_parser

        if name == "parse_quantity_num":
            return _quantity_parser.parse_quantity_num
        if name in {
            "collapse_top_items",
            "iso_date",
            "month_bucket",
            "month_start",
            "rolling_dates",
        }:
            return getattr(_time_series, name)
        return getattr(_business_year, name)
    if name in ERP_RULE_EXPORTS:
        from importlib import import_module

        return getattr(import_module(f"{__package__}.erp_rules.{ERP_RULE_EXPORTS[name]}"), name)
    if name in NUMERIC_EXPORTS:
        from . import quantity_parser as _quantity_parser

        return getattr(_quantity_parser, name)
    if name in STOCKTAKE_EXPORTS:
        from . import stocktake as _stocktake

        return getattr(_stocktake, name)
    if name in ITEM_OBSERVATION_EXPORTS:
        from . import item_observations as _item_observations

        return getattr(_item_observations, name)
    if name in IDENTIFIER_GRAMMAR_EXPORTS:
        return getattr(_identifier_grammar, name)
    if name in DOCUMENT_KERNEL_EXPORTS:
        from importlib import import_module

        submodule, attribute = DOCUMENT_KERNEL_EXPORTS[name]
        return getattr(import_module(f"{__package__}.documents.{submodule}"), attribute)
    raise AttributeError(name)


# 后端和 ERPNext 扩展包共用的纯规则（不连库，见 ``erp_rules``）：名字 → 所在文件。
ERP_RULE_EXPORTS = {
    "ALLOCATION_WATCH_SCOPES": "attention_keys",
    "DELIVERY_OVERDUE": "attention_keys",
    "NOTIFICATION_TODO_RULES": "attention_keys",
    "PAYMENT_ALLOCATION_REMAINDER": "attention_keys",
    "PROCESSING_WATCH": "attention_keys",
    "PROCUREMENT_WATCH": "attention_keys",
    "SALES_DELIVERY_NOTIFICATION": "attention_keys",
    "SALES_WATCH": "attention_keys",
    "VAT_ALLOCATION_REMAINDER": "attention_keys",
    "VAT_SOURCE_CONFLICT": "attention_keys",
    "alias_candidate_description": "attention_keys",
    "alias_candidate_fingerprint": "attention_keys",
    "alias_candidate_source_key": "attention_keys",
    "batch_label": "stock_batch",
    "fingerprint": "attention_keys",
    "office_daily_content": "office_daily",
    "processing_watch_subject": "attention_keys",
    "repack_edges": "stock_batch",
    "repack_paths": "stock_batch",
    "todo_key": "attention_keys",
}

# 通用数值底座：有限 Decimal、规范文本、按字段精度、严格解析（见 ``quantity_parser``）。
NUMERIC_EXPORTS = frozenset({
    "COUNT",
    "COUNT_UNITS",
    "DecimalSpec",
    "MASS_UNIT_GRAMS",
    "MONEY",
    "NumericPrecisionError",
    "NumericRangeError",
    "UNIT_PRICE",
    "WEIGHT_G",
    "canonical_decimal_text",
    "decimal_spec_text",
    "decimal_context",
    "decimal_sum",
    "finite_decimal",
    "find_measure_values",
    "find_measure_tokens",
    "parse_decimal_text",
    "parse_measure",
    "quantize_decimal",
})

# 通用盘点单（按需加载，避免与 ``Base`` 循环导入）。
STOCKTAKE_EXPORTS = frozenset({
    "EFFECTIVE_PREVIOUS_DAY",
    "EFFECTIVE_SAME_DAY",
    "MODE_ADOPT_ACTUAL",
    "MODE_COMPARE_ONLY",
    "STOCKTAKE_SHEET_TABLE",
    "StocktakeCodeEvidence",
    "StocktakeColumn",
    "StocktakeLine",
    "StocktakeScope",
    "StocktakeSheet",
    "StocktakeSheets",
    "StocktakeSystemUnavailable",
    "StocktakeTiming",
})

# 通用带编号物品观测（测量历史 + 放置快照），同样按需加载。
ITEM_OBSERVATION_EXPORTS = frozenset({
    "ITEM_OBSERVATION_TABLES",
    "ItemKind",
    "ItemObservations",
    "ItemRegistry",
    "LocationEligibility",
    "OCCUPANCY_CODED",
    "OCCUPANCY_EMPTY",
    "OCCUPANCY_LABELS",
    "OCCUPANCY_UNCODED",
    "ObservationBatch",
    "ObservationRow",
})


IDENTIFIER_GRAMMAR_EXPORTS = frozenset(
    name
    for name, value in vars(_identifier_grammar).items()
    if not name.startswith("_") and getattr(value, "__module__", None) == _identifier_grammar.__name__
)


def job_factory() -> None:
    """Metadata target for internal runtime-loop observations."""


def registered_tool_ids() -> tuple[str, ...]:
    return ()


__all__ = [
    "AsyncReadModelCache",
    "LIVE_CHECK",
    "REALTIME",
    "SUMMARY",
    "forget_summaries",
    "note_computed_at",
    "once_per_read",
    "read_memo",
    "read_summary",
    "register_read_model",
    "registered_read_models",
    "release_free_heap",
    "BackgroundPacer",
    "Base",
    "BUSINESS_WRITE_OWNERSHIP_SCHEMA_VERSION",
    "BUSINESS_YEAR_SCOPE",
    "BusinessWriteOwner",
    "BusinessWriteOwnership",
    "BusinessWriteOwnershipRegistryError",
    "assemble_business_write_ownership",
    "MODULE_ID",
    "REVIEW_ONLY_ENTRYPOINT",
    "CommittedRevisionSession",
    "defer_external_batch",
    "defer_external_write",
    "run_decision_pack",
    "business_data_cache_scope",
    "business_data_cache_version",
    "check_finished_product",
    "collapse_top_items",
    "get_business_write_owner",
    "invalidate_business_read_caches",
    "mark_published_snapshots_stale",
    "refresh_published_snapshots",
    "list_business_write_owners",
    "summarize_business_write_ownership",
    "validate_business_write_ownership",
    "date_column_year_filter",
    "decode_comment_payload",
    "iso_date",
    "month_bucket",
    "month_start",
    "get_business_year_scope",
    "business_aware",
    "business_iso",
    "business_now",
    "business_time",
    "business_zone",
    "utc_time",
    "health",
    "job_factory",
    "module_is_enabled",
    "parse_quantity_num",
    "ProcessRoute",
    "RepeatableSteps",
    "RepeatOutcome",
    "register_business_read_cache",
    "register_published_snapshot_refresher",
    "registered_business_read_cache_names",
    "get_site_config",
    "is_production_ledger_site",
    "repository_root",
    "resolve_runtime_path",
    "rolling_dates",
    "site_config_value",
    "router",
    "session_database_identity",
    "sqlite_database_path",
    "stable_runtime_data_root",
    "year_bounds",
    "IDENTIFIER_GRAMMAR_EXPORTS",
    *sorted(IDENTIFIER_GRAMMAR_EXPORTS),
    *sorted(NUMERIC_EXPORTS),
    *sorted(ERP_RULE_EXPORTS),
    *sorted(DOCUMENT_KERNEL_EXPORTS),
    *sorted(STOCKTAKE_EXPORTS),
    *sorted(ITEM_OBSERVATION_EXPORTS),
]


# Read-only symbols resolvable through "kernel.runtime.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
