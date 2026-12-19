"""This module's column display dictionary entries (build-time source data only).

Fields and page tables this module owns, in customer-neutral labels. The generator
collects every enabled module's entries; an enterprise layer only adds its own and
overrides labels key by key (``scripts/architecture/column_dictionary.py:merge_column_entries``);
see ``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.column_dictionary import column_field as _f

COLUMN_FIELDS: tuple[dict[str, Any], ...] = (
    # 来源与证据（P2 线上出表：只读 SQL 选了这些内部编号当列）
    _f("source_wechat_message_id", "来源微信消息", hidden_by_default=True, evidence_kind="wechat_image"),
    _f("wechat_message_id", "微信消息", hidden_by_default=True, evidence_kind="wechat_image"),
    _f("image_message_id", "图片消息", hidden_by_default=True, evidence_kind="wechat_image"),
    _f("message_id", "消息", hidden_by_default=True),
    _f("attachment_id", "邮件附件", hidden_by_default=True, evidence_kind="mail_attachment"),
    _f("group_name", "群名"),
    _f("sender", "发送人"),
    _f("message_time", "消息时间", "datetime"),
    _f("review_status", "审核状态"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (

)
