"""杂项物料库存模块的单据目录片段（``document.catalog.material_inventory``）。

本模块自己登记物料事件这一类单据（事件行本身即单据行，也是物料台账移动；冲销行不单独成单），
连同物料的台账端口和物品口径（品名、数量、重量；单位随行）。企业只经 :mod:`.policy` 交规则。
"""

from __future__ import annotations

from backend.kernel.runtime.public import (
    DocumentCatalogContribution,
    DocumentTypeSpec,
    ItemDimension,
    ItemKindDisplay,
)

from .material_document_owner import MaterialInventoryEventOwner
from .material_moves import MATERIAL
from .policy import MODULE_ID
from .stock_move_ledger import MaterialLedgerAdapter

# 只说“适用哪些”：有值才显示，没值不显示、不追问。
MATERIAL_ITEM_KIND = ItemKindDisplay(
    MATERIAL, "物料",
    (ItemDimension("item_name", "品名"), ItemDimension("quantity", "数量", unit_field="unit"),
     ItemDimension("weight_g", "重量", unit="g")),
    excluded_fields=frozenset({"spec"}),
)


def document_catalog_contribution() -> DocumentCatalogContribution:
    adapter = MaterialLedgerAdapter()
    return DocumentCatalogContribution(
        module_id=MODULE_ID,
        specs=(
            DocumentTypeSpec(
                doc_type="material_inventory_event",
                owner_module=MODULE_ID,
                header_model=None,
                source_kinds=frozenset({"msg", "page", "legacy"}),
                item_kinds=frozenset({MATERIAL}),
                invariant_modes={"I6": "report"},
                cutover="kernel",
                owner=MaterialInventoryEventOwner(),
                label_zh="物料事件",
                field_labels_zh={"spec": "物料（编号）", "unit_id": "单位（编号）", "from_location": "从哪（库位）", "to_location": "到哪（库位）",
                    "item_name": "品名",
                    "unit": "单位",
                    "weight_g": "重量",
                    "amount": "金额",
                    "counterparty_name": "对方",
                    "move_date": "日期",
                    "quantity": "数量",
                },
                display_fields=('item_name', 'quantity', 'unit', 'weight_g', 'amount', 'counterparty_name'),
                display_numeric_units={'quantity': '', 'weight_g': 'g', 'amount': '元'},
            ),
        ),
        ledger_adapters=(adapter,),
        migrated_document_resolver=adapter.resolve_migrated_document,
        item_kinds=(MATERIAL_ITEM_KIND,),
    )


__all__ = ["document_catalog_contribution"]
