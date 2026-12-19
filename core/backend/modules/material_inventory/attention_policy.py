"""通用库存在关注链上登记的东西：库存、销售待审待办算哪一类。

本模块登记的值班台来源（盘点、单位换算、发货订单行、发货价、退货应收、退货价这几种待审）都把待办建在
``inventory-review`` 这个范围下，整个范围算“待审”。
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import AttentionPolicyContribution

MODULE_ID = "material_inventory"


def attention_policy_contribution() -> AttentionPolicyContribution:
    return AttentionPolicyContribution(module_id=MODULE_ID, native_todo_kinds={"inventory-review": "待审"})
