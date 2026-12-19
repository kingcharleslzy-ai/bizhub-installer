"""统一更正入口里的“重开关注”：把已关掉的原生关注待办改回打开，并在待办上留一条评论写重开原因；
也能改关注待办的说明（11-29 总管：整库搬迁写进说明里的老库内部编号要去掉），同样留评论写原因。

总管 11-27 定：所有者说某类关注的关闭口径不对时（如加工切割停滞“出了片数才关”），按他的原话把错关的
关注重开。只认带业务编号（``bizhub_todo_key``）的关注待办，只许从“已关闭”改回“打开”；改状态和
写评论走 ERPNext 原生待办和评论，经统一更正入口预览、执行、回读，值班台和外部会话共用这一个口。
"""

from __future__ import annotations

import re
from html import unescape

from backend.kernel.runtime.public import is_preview_only
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.schemas.source_trace import BusinessEditImpactOut

from .duty_todo_store import _ledger

DOCTYPE = "ToDo"
FIELDS = {"status": "text", "description": "text"}
OPEN, CLOSED = "Open", "Closed"


async def _attention_todo(erp, ref):
    rows = await erp.list(DOCTYPE, fields=["name", "status", "bizhub_todo_key", "modified", "description"],
                          filters=[["name", "=", str(ref)]])
    return rows[0] if rows and rows[0].get("bizhub_todo_key") else None


def _note(reason, actor, *, description=False):
    return f"{actor} {'改关注说明' if description else '重开关注'}：{reason}"


# 关掉时（扩展包 ledger_apply._todo_closure、native_attention）在说明末尾追加“<br>关闭原因：……”。
# 重开后这行还留着，看着像“写了原因却没关”（11-29 总管）：重开时把它去掉，原话挪进重开那条评论留痕。
_CLOSURE = re.compile(r"<br\s*/?>\s*关闭原因：((?:(?!<br\s*/?>).)*)", re.S)


def _without_closure(description):
    text = str(description or "")
    reasons = [unescape(re.sub(r"<[^>]+>", "", reason)).strip() for reason in _CLOSURE.findall(text)]
    return _CLOSURE.sub("", text), [reason for reason in reasons if reason]


class AttentionTodoReader:
    header_model = None
    table = "erp_attention_todo"

    async def __call__(self, db, ref, *, fresh=False):
        erp = _ledger()
        try:
            todo = await _attention_todo(erp, ref)
            return {"status": todo["status"], "description": todo.get("description")} if todo else None
        finally:
            await erp.close()


async def _edit(db, ref, patch, *, reason, actor):
    if set(patch or {}) == {"description"}:
        return await _edit_description(ref, str(patch["description"] or ""), reason=reason, actor=actor)
    if set(patch or {}) != {"status"} or patch["status"] != OPEN:
        raise BusinessEditError("重开关注只能把状态改成 Open；改说明只给 description 一栏",
                                code="attention_reopen_open_only")
    if not str(reason or "").strip():
        raise BusinessEditError("重开要写原因（所有者原话）", code="attention_reopen_reason_required")
    erp = _ledger()
    try:
        todo = await _attention_todo(erp, ref)
        if todo is None:
            raise BusinessEditError("找不到这条关注待办（只认带业务编号的关注）", code="attention_reopen_not_found")
        if todo["status"] == OPEN:
            return BusinessEditImpactOut(level="info", code="attention_reopen_already_open", message="这条关注已经是打开的")
        if todo["status"] != CLOSED:
            raise BusinessEditError(f"这条关注是“{todo['status']}”，只有已关闭的能重开", code="attention_reopen_not_closed")
        description, old_reasons = _without_closure(todo.get("description"))
        if is_preview_only():
            return BusinessEditImpactOut(level="info", code="attention_reopen",
                                         message="将把这条关注改回打开，去掉说明里的旧关闭原因，并在待办上留评论写明重开原因")
        patch = {"status": OPEN, "modified": todo["modified"]}
        if old_reasons:
            patch["description"] = description
        await erp.update(DOCTYPE, todo["name"], patch)
        note = _note(reason, actor) + (f"（原关闭原因：{'；'.join(old_reasons)}）" if old_reasons else "")
        await erp.production_reason(DOCTYPE, todo["name"], note, preview=False)
        current = await _attention_todo(erp, ref)
        if current is None or current["status"] != OPEN:
            raise BusinessEditError("重开后回读不是打开状态，请核对待办", code="attention_reopen_readback_mismatch")
    finally:
        await erp.close()


async def _edit_description(ref, description, *, reason, actor):
    if not str(reason or "").strip():
        raise BusinessEditError("改说明要写原因", code="attention_reopen_reason_required")
    if not description.strip():
        raise BusinessEditError("说明不能改成空的", code="attention_description_empty")
    erp = _ledger()
    try:
        todo = await _attention_todo(erp, ref)
        if todo is None:
            raise BusinessEditError("找不到这条关注待办（只认带业务编号的关注）", code="attention_reopen_not_found")
        if str(todo.get("description") or "") == description:
            return BusinessEditImpactOut(level="info", code="attention_description_unchanged", message="说明已经是这样")
        if is_preview_only():
            return BusinessEditImpactOut(level="info", code="attention_description",
                                         message="将改这条关注待办的说明，并在待办上留评论写明原因")
        await erp.update(DOCTYPE, todo["name"], {"description": description})
        await erp.production_reason(DOCTYPE, todo["name"], _note(reason, actor, description=True), preview=False)
        current = await _attention_todo(erp, ref)
        if current is None or str(current.get("description") or "") != description:
            raise BusinessEditError("改说明后回读对不上，请核对待办", code="attention_description_readback_mismatch")
    finally:
        await erp.close()


async def _replay(db, ref, patch, *, reason, actor):
    erp = _ledger()
    try:
        todo = await _attention_todo(erp, ref)
        if set(patch or {}) == {"description"}:
            return (todo is not None and str(todo.get("description") or "") == str(patch["description"] or "")
                    and _note(reason, actor, description=True) in await erp.document_comments(DOCTYPE, todo["name"]))
        return (todo is not None and todo["status"] == OPEN
                and _note(reason, actor) in await erp.document_comments(DOCTYPE, todo["name"]))
    finally:
        await erp.close()


def attention_reopen_dataset():
    reader = AttentionTodoReader()
    return DatasetSpec(
        key="attention.reopen", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset(FIELDS), field_kinds=FIELDS, field_labels_zh={"status": "关注状态", "description": "关注说明"},
        owner_edit=_edit, owner_replay=_replay,
        label_zh="重开关注、改关注说明（ERPNext 关注待办）", write_permissions=("operations.write",),
        risk_label="把错关的关注改回打开，或改关注待办的说明；待办上留一条评论写原因。重开只认已关闭的关注待办。",
        agent_hint="行号填 ERPNext 关注待办编号；重开：status 填 Open，原因写所有者原话；改说明：只给 description 一栏。",
    )


__all__ = ["attention_reopen_dataset"]
