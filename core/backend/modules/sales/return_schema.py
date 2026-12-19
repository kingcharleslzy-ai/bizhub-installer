"""销售退货生命周期与检验去向枚举常量。

生命周期：客户提出 → 我方同意 → 已寄出 → 已签收待检验 → 已检验 → 已闭合，只进不退
（状态名沿用首家客户的写法，``received_pending_weigh``/``weighed`` 即“待检验/已检验”）。

检验结果：一条退货明细检验后拆成几个去向（好件回可售库存、坏件留存、退回客户）。
"""

from __future__ import annotations

LIFECYCLE_STATES = ("reported", "accepted", "in_transit", "received_pending_weigh", "weighed", "closed")
PHYSICAL_RETURN_MODES = ("required", "not_required", "mixed", "unknown")
FINANCIAL_ADJUSTMENT_STATUSES = ("pending", "confirmed", "not_applicable")
INVENTORY_RESOLUTION_STATUSES = ("pending", "review_required", "applied", "not_applicable")
INSPECTION_OUTCOMES = ("restocked_saleable", "retained_defective", "returned_to_customer")

__all__ = [
    "FINANCIAL_ADJUSTMENT_STATUSES",
    "INSPECTION_OUTCOMES",
    "INVENTORY_RESOLUTION_STATUSES",
    "LIFECYCLE_STATES",
    "PHYSICAL_RETURN_MODES",
]
