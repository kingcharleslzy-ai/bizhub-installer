"""Read ERPNext's native counterpart of an ingested mail message."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from backend.architecture.profile_registry import get_runtime_registry

SOURCE_PREFIX = "opening:mail_messages:"
_READ_BATCH = 1000


def mail_communication_key(mail_id: int) -> str:
    return f"{SOURCE_PREFIX}{int(mail_id)}"


async def read_mail_communications(erp, mail_ids, *, live=False, include_timeline=False):
    """读邮件对应的 ERPNext 往来记录（带挂接对象）。
    不走自带列表：自带往来记录列表对没有邮箱账号的用户（值班台账号就是）滤掉全部邮件类往来，
    列出来永远是空的；扩展包按来源键找到后逐张按读权限核再回。``live``、``include_timeline`` 保留给老调用，
    结果总是直接问账本、总是带挂接对象。"""
    keys = [mail_communication_key(mail_id) for mail_id in dict.fromkeys(mail_ids)]
    result = {}
    for start in range(0, len(keys), _READ_BATCH):
        rows = await erp.read_method("bizhub_erp.legacy_refs.mail_communications", keys=keys[start:start + _READ_BATCH])
        for row in rows or ():
            result[int(row["bizhub_source_key"].removeprefix(SOURCE_PREFIX))] = row
    return result


def mail_communication_targets(row):
    targets = {(link["link_doctype"], link["link_name"]) for link in row.get("timeline_links") or ()}
    if row.get("reference_doctype") and row.get("reference_name"):
        targets.add((row["reference_doctype"], row["reference_name"]))
    return targets


async def read_mail_communication(erp, mail_id, *, live=False):
    return (await read_mail_communications(erp, [mail_id], live=live, include_timeline=True)).get(int(mail_id))


def mail_links_for(message):
    return message.__dict__.get("_mail_link_views") or []


async def load_mail_link_views(db, messages):
    """Read the applicable ledger, retaining the response fields of the mail workbench.
    邮件挂接只认 ERPNext 往来记录；没配全量历史站就没有挂接（老挂接表不再读）。"""
    messages = list(messages)
    ids = [message.id for message in messages]
    if not ids:
        return
    full_history_reader = get_runtime_registry().resolve_capability("platform.operations.read", "full_history_reader")
    async with full_history_reader() as erp:
        links = {} if erp is None else await _native_link_views(erp, ids)
    for message in messages:
        message.__dict__["_mail_link_views"] = links.get(message.id, [])


async def _native_link_views(erp, ids):
    rows = await read_mail_communications(erp, ids, include_timeline=True)
    result = {}
    for mail_id, row in rows.items():
        if row.get("status") != "Linked":
            continue
        created = datetime.fromisoformat(row["creation"]) if row.get("creation") else None
        modified = datetime.fromisoformat(row["modified"]) if row.get("modified") else None
        result[mail_id] = [
            SimpleNamespace(
                id=mail_id, mail_message_id=mail_id, mail_attachment_id=None,
                business_type=doctype, business_key=name,
                status="applied", payload_json=None, created_at=created, updated_at=modified,
            )
            for doctype, name in sorted(mail_communication_targets(row))
        ]
    return result
