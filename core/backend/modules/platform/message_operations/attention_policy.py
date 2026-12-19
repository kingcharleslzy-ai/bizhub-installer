"""值班台在关注链上登记的东西：值班台自己的待办算哪一类。

值班台自己的待办编号是 ``duty:<来源>:<号>``（来源在小库里的待审、技术失败，同步成值班台的待办），整个范围算“待审”。
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import AttentionModule, AttentionPolicyContribution, rule_catalog
from backend.modules.platform.evidence.public import (
    OFFICE_SYNC_ATTENTION_ROWS,
    OFFICE_SYNC_SCOPE,
    office_sync_attention_behavior,
)

MODULE_ID = "platform.message_operations"


def attention_policy_contribution() -> AttentionPolicyContribution:
    return AttentionPolicyContribution(
        module_id=MODULE_ID,
        native_todo_kinds={"duty": "待审"},
        rules=rule_catalog(OFFICE_SYNC_SCOPE, OFFICE_SYNC_ATTENTION_ROWS, office_sync_attention_behavior()),
        attention_modules=(AttentionModule(OFFICE_SYNC_SCOPE, "办公文件", f"/messages/attention?m={OFFICE_SYNC_SCOPE}"),),
    )
