"""同类已办旧单只读试跑（三方合议 4.4“怎样试”）：改规则或别名之前，拿已办件和同类最近几件比一比。

两种试法：
- 只改确定性映射（别名、默认值这类模型看不到的）：用当时存下的读数，按当前主档和原单只读再核一遍
  （``NativeAction.suggest``，只读岗口），比对象、数量、余量，注明当前主档变化。不调模型。
- 模型所见变化（工作说明、候选说明）：用候选说明真重读，先报预计请求数和今天剩余额度，本人点头（``confirm_cost``）才调；
  模型只见原件和同公司原单行，不给执行工具。

两种都不产生新正式决定、业务草稿、消息回执、待办或外发：不改读单状态、不记评论、不写单据，整段在只读预演上下文里跑。
只拿本人有权看原件的那几件。不能承诺重建旧时余额：主档和余量按现在的算，变化照实标出来。
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from backend.config import settings

MAX_SAMPLES = 5
_DONE_STATES = ("pending_review", "parsed", "reviewed", "imported")


def _stored(message: Any) -> dict[str, Any]:
    try:
        data = json.loads(message.parsed_data_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _brief(suggestion: dict[str, Any]) -> dict[str, Any]:
    movement = suggestion.get("movement") or {}
    preview = suggestion.get("preview") or {}
    return {"record_type": movement.get("record_type"), "original": movement.get("original"),
            "voucher": movement.get("voucher"),
            "lines": [{"line": row.get("line"), "qty": row.get("qty")} for row in movement.get("lines") or []],
            "item_codes": sorted({row.get("item_code") for row in preview.get("lines") or [] if row.get("item_code")}),
            "remaining": {row.get("line"): row.get("remaining") for row in preview.get("lines") or [] if "remaining" in row}}


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """当时确认的结果和新候选比：对象、数量、遗漏、去向、疑问，以及只因主档或余量变了的地方。"""
    old = [_brief(s) for s in before.get("suggestions") or []]
    new = [_brief(s) for s in after.get("suggestions") or []]
    key = lambda row: (row["record_type"], row["original"], row["voucher"])  # noqa: E731
    old_by, new_by = {key(r): r for r in old}, {key(r): r for r in new}
    changes = []
    for k in sorted(set(old_by) | set(new_by), key=str):
        a, b = old_by.get(k), new_by.get(k)
        if a is None:
            changes.append({"kind": "新多出", "object": list(k)})
        elif b is None:
            changes.append({"kind": "遗漏", "object": list(k)})
        else:
            if a["lines"] != b["lines"]:
                changes.append({"kind": "数量不同", "object": list(k), "before": a["lines"], "after": b["lines"]})
            if a["item_codes"] != b["item_codes"]:
                changes.append({"kind": "货品不同", "object": list(k), "before": a["item_codes"], "after": b["item_codes"]})
            if a["remaining"] != b["remaining"]:
                changes.append({"kind": "主档或余量变了", "object": list(k), "before": a["remaining"], "after": b["remaining"]})
    questions = sorted(set(after.get("unresolved") or []) - set(before.get("unresolved") or []))
    if questions:
        changes.append({"kind": "新疑问", "items": questions})
    return {"same": not changes, "changes": changes}


async def _resuggest(erp: Any, stored: dict[str, Any]) -> dict[str, Any]:
    """确定性试法：当时的读数原样，按现在的原单和主档只读再核一遍。"""
    from .compiler_policy import native_movement_contract

    model, owners = native_movement_contract()
    out: dict[str, Any] = {"suggestions": [], "unresolved": list(stored.get("unresolved") or [])}
    for suggestion in stored.get("suggestions") or []:
        movement = model.model_validate(suggestion.get("movement") or {})
        owner = owners.get(movement.record_type)
        if owner is None:
            out["unresolved"].append("本站已不启用这类单据动作")
            continue
        try:
            preview = await owner.suggest(erp, movement, settings.erpnext_company)
        except (ValueError, PermissionError) as exc:
            out["unresolved"].append(str(exc))
            continue
        out["suggestions"].append({"movement": movement.canonical(), "preview": preview})
    return out


async def _reread(erp: Any, message: Any, instructions: str) -> dict[str, Any]:
    """模型试法：候选说明附在原说明后真重读；编译、只读核原单，一概不落库。"""
    from .agent_runtime_bindings import GENERIC_READER, _generic_proposal, binding_for_agent
    from .agent_host import installed_agent_host
    from .compiler_policy import compile_movement

    binding = binding_for_agent(GENERIC_READER)
    ledger_error = installed_agent_host().registry.resolve_capability("platform.operations.composition", "LedgerError")
    result = await _generic_proposal(erp, message, binding.adapter, ledger_error, extra_instructions=instructions)
    out: dict[str, Any] = {"suggestions": [], "unresolved": list((result or {}).get("unresolved") or [])}
    for record in (result or {}).get("records") or []:
        try:
            action, movement = compile_movement(record, receipt=int(message.id))
            out["suggestions"].append({"movement": movement.canonical(),
                                       "preview": await action.suggest(erp, movement, settings.erpnext_company)})
        except (ValueError, PermissionError, ledger_error) as exc:
            out["unresolved"].append(str(exc))
    return out


def cost_token(actor: str, message_ids: list[int], instructions: str) -> str:
    """付费重读的确认指纹：本人、这一批原件、这段说明三样绑在一起；换了哪样都要重新看额度、重新点头。"""
    import hashlib

    return hashlib.sha256(json.dumps([actor, sorted(int(i) for i in message_ids), str(instructions or "").strip()],
                                     ensure_ascii=False).encode()).hexdigest()


async def trial_reread(*, message_ids: list[int], actor: str, can_read: Callable[[Any], Awaitable[bool]],
                       open_erp: Callable[[], Awaitable[Any]], instructions: str = "", confirm_token: str = "",
                       sample: int = 3) -> dict[str, Any]:
    """拿点名的已办件加同类最近几件（同一群/渠道）只读试跑。

    ``instructions`` 为空＝只改确定性映射，用存下的读数；不为空＝模型所见变化，要 ``confirm_cost`` 才真调模型，
    不点头只回预计请求数和今天额度。"""
    from backend.kernel.runtime.public import preview_only
    from .original_source_read import source_message_store

    if not settings.generic_runtime:
        raise PermissionError("旧单试跑先在通用档案上线")
    store = source_message_store()
    named = [m for m in (await store.get_messages(sorted({int(i) for i in message_ids}))).values()]
    if not named:
        raise ValueError("请点名至少一件已办的单")
    picked: dict[int, Any] = {int(m.id): m for m in named}
    for group in sorted({m.group_name for m in named}):
        for message in await store.list_messages(groups=[group], states=_DONE_STATES, newest_first=True,
                                                 limit=max(0, min(int(sample), MAX_SAMPLES)) + len(named)):
            if len(picked) >= len(named) + max(0, min(int(sample), MAX_SAMPLES)):
                break
            picked.setdefault(int(message.id), message)
    rows, skipped = [], []
    for message in picked.values():
        if message.parse_status not in _DONE_STATES or not _stored(message):
            skipped.append({"message": int(message.id), "reason": "还没读完或没有存下的读数"})
        elif not await can_read(message):
            skipped.append({"message": int(message.id), "reason": "你没有看这件原件的权限"})
        else:
            rows.append(message)
    model_mode = bool(str(instructions or "").strip())
    estimate = {"requests": len(rows) if model_mode else 0, "used_today": None, "limit": None}
    token = cost_token(actor, [int(m.id) for m in rows], instructions)
    if model_mode and confirm_token != token:
        # 没点头，或点头时的那批原件、说明和现在抽到的不一样（换了消息号、改了说明、同群又办完了新件）：重新请本人确认试读件数。
        return {"status": "needs_cost_confirmation", "mode": "model", "estimate": estimate,
                "messages": [int(m.id) for m in rows], "skipped": skipped, "confirm_token": token}
    # 用本人登录连接读原单和主档：本人看不到的单子，试跑也看不到（不借后台账号）。
    erp = await open_erp()
    results = []
    try:
        with preview_only():
            for message in rows:
                stored = _stored(message)
                after = await (_reread(erp, message, instructions) if model_mode else _resuggest(erp, stored))
                results.append({"message": int(message.id), "group": message.group_name, **compare(stored, after)})
    finally:
        await erp.close()
    return {"status": "ok", "mode": "model" if model_mode else "mapping", "estimate": estimate,
            "results": results, "skipped": skipped,
            "note": "只读试跑：没有改读单状态、没有写单据、待办、评论或回执；主档和余量按现在的算。"}


__all__ = ["compare", "cost_token", "trial_reread"]
