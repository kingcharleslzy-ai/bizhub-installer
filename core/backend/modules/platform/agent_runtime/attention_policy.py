"""读单平台层在关注链上登记的东西：它的待审待办算哪一类。

群消息、邮件的待审待办编号是 ``wechat-review:pending:<审核号>``、``mail-review:pending:<审核号>``（整库搬迁现成的写法，
``pending`` 是类型，不是状态：结了编号不变，待办改成已关），不属于任何关注规则，在这里登记算“待审”。
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import AttentionPolicyContribution

MODULE_ID = "platform.agent_runtime"


def attention_policy_contribution() -> AttentionPolicyContribution:
    return AttentionPolicyContribution(
        module_id=MODULE_ID,
        native_todo_kinds={"wechat-review:pending": "待审", "mail-review:pending": "待审"},
    )
