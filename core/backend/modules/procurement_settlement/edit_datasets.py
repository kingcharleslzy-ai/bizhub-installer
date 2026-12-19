"""采购统一更正入口（ERPNext 原生采购款项）。"""

from backend.modules.platform.evidence.public import EditDatasetContribution

from .direct_datasets import FIELD_VALIDATORS, direct_datasets


def edit_datasets() -> EditDatasetContribution:
    return EditDatasetContribution(
        module_id="procurement_settlement",
        specs=direct_datasets(),
        field_validators=FIELD_VALIDATORS,
    )
