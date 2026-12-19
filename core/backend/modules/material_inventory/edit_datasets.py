"""物料库存的统一更正入口：库存凭证（ERPNext 直写）与盘点数量更正，经能力 ``business.edit_datasets.material_inventory`` 取。"""

from __future__ import annotations

from backend.modules.platform.evidence.public import EditDatasetContribution


def edit_datasets() -> EditDatasetContribution:
    from .direct_datasets import stock_document
    from .stock_reconciliation_adjustments import normalize_reconciliation_items, stock_reconciliation_dataset

    return EditDatasetContribution(module_id="material_inventory",
                                   specs=(stock_reconciliation_dataset(),),
                                   field_validators=(("reconciliation_items", normalize_reconciliation_items),),
                                   native_documents=(stock_document(),))
