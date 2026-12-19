"""Register the shared dataset under the existing logistics Owner."""

from backend.modules.material_inventory.public import receiving_attribution_dataset
from backend.modules.platform.evidence.public import EditDatasetContribution

from .public import MODULE_ID


def edit_datasets() -> EditDatasetContribution:
    from .logistics_service import receiving_owner

    return EditDatasetContribution(module_id=MODULE_ID, specs=(receiving_attribution_dataset(receiving_owner()),))
