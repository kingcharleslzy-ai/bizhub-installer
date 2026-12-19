"""杂项物料库存的对外接口；客户规则经 :mod:`.policy` 注入。"""

from __future__ import annotations

from .batch_lifecycle import (
    BATCH_OUTBOUND_KINDS,
    BatchPosition,
    LedgerEvent,
    batch_balances_by_location,
    batch_duplicate_outbounds,
    batch_event_order,
    batch_outbound_conflicts,
    batch_positions,
    batch_receipt_dates,
    batch_status,
    return_conflict,
    unique_batches_by_identity,
    weight_exceeds_tolerance,
)
from .policy import MaterialInventoryPolicy, material_inventory_module_is_enabled, material_policy
from .material_moves import MATERIAL_VIRTUAL_LOCATIONS, material_event_type, material_move_endpoints
from .material_inventory_event_service import (
    EVENT_TYPES,
    FORMAL_STOCKTAKE_STATUSES,
    MaterialInventoryEventError,
    assert_material_balances,
    check_material_move,
    convert_material_quantity,
    get_material_current_balance,
    read_material_monthly_record,
    material_month_receipts,
    list_material_current_balances,
    list_material_inventory_events,
    material_event_movement_kind,
    material_message_source,
    material_registration_context,
    parse_current_material_card_key,
    release_material_receipt_allocations,
    submit_material_move,
    validate_material_event_direction,
)
from .trade_ledger_apply import apply_material_inventory_event_payload, apply_sales_batch_payload, preview_sales_batch_payload
from .material_document_owner import MATERIAL_EVENT_SHAPE, MaterialInventoryEventOwner
from .stock_move_ledger import (
    DOCUMENT_SOURCE_MODEL,
    MaterialLedgerAdapter,
    StockMoveLedgerAdapter,
    attach_moves,
    document_source_message_id,
    stock_move_posted,
)
from .material_semantic_normalization import _normalize_material_inventory_semantics
from .materials_service import (
    get_material_issues,
    get_material_overview,
)



def document_catalog_contribution():
    """本模块登记的单据类型、台账端口与物品口径（``document.catalog.material_inventory``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide()


__all__ = [name for name in dir() if not name.startswith("__") and name != "annotations"]

from .erpnext_stock_adapter import (
    USE_LOSS_LINE_SUFFIX, ErpStockAdapter, inventory_review_source, move_number, recorded_stock_replay, stock_replay_result,
)
from .erpnext_stock_adapter import _business_clock as stock_posting_clock
from backend.modules.inventory.public.erpnext import InventoryLedger, map_row, warehouse

__all__ += ["ErpStockAdapter", "inventory_source_links", "inventory_review_source", "move_number", "stock_posting_clock"]
__all__ += ["USE_LOSS_LINE_SUFFIX", "recorded_stock_replay", "stock_replay_result"]

from backend.modules.inventory.public.erpnext import inventory_source_links




async def apply_inventory_stock_command(db, preview, **options):
    from backend.kernel.runtime.public import document_catalog

    catalog = document_catalog()
    kind = (preview.planned_moves[0].item_kind if preview.planned_moves
            else min(catalog.spec(preview.command.doc_type).item_kinds))
    return await catalog.adapter(kind).apply_stock_command(db, preview, **options)


from .processing_stock import apply_processing_moves, post_processing_stock, valued_processing_moves

__all__ += ["apply_inventory_stock_command", "apply_processing_moves", "post_processing_stock", "valued_processing_moves"]


def attention_policy_contribution():
    """本模块在关注链上登记的东西（``attention.policy.material_inventory``）。"""
    from .attention_policy import attention_policy_contribution as provide

    return provide()


__all__ += ["attention_policy_contribution"]


def edit_datasets():
    """统一更正入口数据集（``business.edit_datasets.material_inventory``）。"""
    from .edit_datasets import edit_datasets as provide

    return provide()


__all__ += ["edit_datasets"]

# 通用的原生单据栏位更正（单据、栏位、取值由企业模块给参数）和批次分组属性读法。
from .native_document_fields import NativeDocumentRows, batch_attribute, native_field_dataset

__all__ += ["NativeDocumentRows", "batch_attribute", "native_field_dataset"]


# 物流负责方复用库存回库运单规则和更正数据集；原业务入口保留登记权。
from .logistics.policy import ExternalRoute, LogisticsPolicy, LogisticsTerms, NoWaybillPolicy, ReceivingRule, logistics_policy
from .logistics.receiving_attribution import ReceivingAttribution, sender_signature, signature_key
from .logistics.edit_datasets import receiving_attribution_dataset

__all__ += ["ExternalRoute", "LogisticsPolicy", "LogisticsTerms", "NoWaybillPolicy", "ReceivingRule", "logistics_policy", "ReceivingAttribution",
            "sender_signature", "signature_key", "receiving_attribution_dataset"]


from . import subcontracting

__all__ += ["subcontracting"]
