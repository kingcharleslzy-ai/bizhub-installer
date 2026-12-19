"""值班任务记在 ERPNext 自带的待办（ToDo）和评论（Comment）上：任务就是待办，进度、提问、回话都是这条待办下的评论。

两种待办：
- 值班台自己的（``duty:`` 开头的编号）：来源在我们小库里的事（读单待审、技术失败），同步成待办，派给值班台角色；
  问所有者时改派给所有者角色，所有者回了再改派回来。待办说明里带着这件事的来源（``data-bizhub-duty-event``）。
- 各模块自己的编号待办（异常、库存和销售待审）：值班台只在上面记评论，不改派（模块下次同步会把指派抢回去）。

评论分两种：值班台、页面经统一写入口记的，带一个 ``data-bizhub-duty`` 标记（JSON，人看的正文照常显示）；
所有者在桌面版那条待办下面自己写的，没有标记，按作者是所有者账号认成回话。
只用统一写入口里现成的 ``comment``、``sync_todos``、``resolve_todo`` 三个动作，扩展包不加口子。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from html import escape, unescape
from typing import Any
from uuid import uuid4

from backend.config import settings
from backend.kernel.runtime.public import decode_comment_payload
from backend.timeutils import utc_now

SCOPE = "duty"
KEY_PREFIX = f"{SCOPE}:"
LEASE_SECONDS = 1800
INTERACTIVE_CHAT_LEASE_SECONDS = 600

# 评论标记里的 t：开始办、放下、进度、问所有者、所有者、结果、新版重做、实时对话租约申请/释放。
CLAIM, RELEASE, NOTE, ASK, OWNER, RESULT, RERUN = "claim", "release", "note", "ask", "owner", "result", "rerun"
CHAT_LEASE, CHAT_LEASE_RELEASE = "chat_lease", "chat_lease_release"
CLAIM_PAUSED_TEXT = "值班台连续尝试未推进，已暂停重领，请直接交代或排查"
_LABELS = {CLAIM: "值班台开始办", RELEASE: "值班台先放下", NOTE: "值班台进度", ASK: "值班台问你",
           OWNER: "所有者", RESULT: "值班台结果", RERUN: "值班台让员工在新版上重做",
           CHAT_LEASE: "正在实时对话", CHAT_LEASE_RELEASE: "结束实时对话"}
_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')
_EVENT = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_TODO_FIELDS = ["name", "bizhub_todo_key", "status", "allocated_to", "description", "modified", "creation",
                "bizhub_attention_since", "bizhub_watch_reason", "_user_tags"]


def duty_role() -> str:
    return str(settings.erpnext_duty_desk_role or "").strip()


def owner_role() -> str:
    return str(settings.erpnext_owner_role or "").strip()


def owner_user() -> str:
    return str(settings.erpnext_reminder_user or "").strip()


MESSAGE_EVENT_KINDS = frozenset({"wechat_review", "mail_review", "wechat_technical_failure", "mail_technical_failure"})


def duty_key(event: dict[str, Any]) -> str:
    """一件事一张值班台待办。群消息、邮件按读单批次成一件（``duty:event:wechat:<这批第一条消息号>``、
    ``duty:event:mail:<邮件号>``）：同一批的每一轮待审、技术失败、重读都是这一件，不按待审号各开一张
    （所有者 12-08 批 #3902：“整个事件都没串起来”）。其他来源仍用登记的事项身份。"""
    identity = str(event.get("incident_key") or "")
    identity = identity[len("incident:"):] if identity.startswith("incident:") else str(event["event_key"])
    if event.get("event_kind") in MESSAGE_EVENT_KINDS:
        identity = "event:" + identity
    key = KEY_PREFIX + identity
    return key if len(key) <= 130 else KEY_PREFIX + "h:" + hashlib.sha256(identity.encode()).hexdigest()


def plain(value: Any) -> str:
    return "\n".join(line for part in _BREAK.split(str(value or ""))
                     if (line := unescape(_TAG.sub("", part)).strip()))


def parse_instant(value: Any) -> datetime | None:
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or "").replace(" ", "T"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        # ERPNext 存的是站点时区的本地时刻。
        from zoneinfo import ZoneInfo

        instant = instant.replace(tzinfo=ZoneInfo(settings.business_timezone))
    return instant.astimezone(timezone.utc)


def stored_event(todo: dict[str, Any]) -> dict[str, Any] | None:
    match = _EVENT.search(str(todo.get("description") or ""))
    if not match:
        return None
    try:
        return decode_comment_payload(match.group(1))
    except ValueError:
        return None


def _comment(row: dict[str, Any], service: str) -> dict[str, Any] | None:
    """一条评论 → 值班记录。带标记的只认值班台那个服务账号记的（读单、总监等别的账号写的一律不认，
    防止冒充“所有者的话”拿去当入账授权）；没标记的只认所有者本人在桌面版写的。"""
    content = str(row.get("content") or "")
    match = _MARK.search(content)
    text = plain(content)
    author = str(row.get("comment_email") or "")
    at = parse_instant(row.get("creation"))
    base = {"id": str(row["name"]), "todo": str(row.get("reference_name") or ""),
            "at": at.isoformat() if at else str(row.get("creation") or ""), "author": author}
    if match:
        if not service or author != service:
            return None
        try:
            meta = decode_comment_payload(match.group(1))
            if not isinstance(meta, dict):
                return None
        except ValueError:
            return None
        # 时刻用写评论时后端记下的（和租约比较用同一个钟，不受站点时区设置影响）。
        if (when := _meta_instant(meta.get("at"))) is not None:
            base["at"] = when.isoformat()
        label = _LABELS.get(meta.get("t"), "")
        if label and text.startswith(label + "："):
            text = text[len(label) + 1:]
        if isinstance(meta.get("text"), str):
            text = meta["text"]  # 所有者的原话原样留在标记里（显示的正文会去掉空行和首尾空白）
        return {**base, "tag": meta.get("t"), "meta": meta, "text": text}
    # 所有者在桌面版那条待办下面自己写的话，没有标记（所有者账号和服务账号是同一个时不认，免得模块备注被当成他的话）。
    if owner_user() and author == owner_user() and author != service and text:
        return {**base, "tag": OWNER, "meta": {"t": OWNER, "channel": "erpnext"}, "text": text}
    return None


def _meta_instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)


_SERVICE_USER: dict[str, str] = {}


async def service_user() -> str:
    """值班台记评论用的那个 ERPNext 账号（原来那把钥匙登录出来是谁），每个进程问一次。"""
    if "user" not in _SERVICE_USER:
        try:
            with _duty_identity():
                erp = _ledger()
            try:
                user = await erp.read_method("frappe.auth.get_logged_user")
            finally:
                await erp.close()
        except _ledger_errors() as exc:
            raise DutyStoreUnavailable(f"ERPNext 认不出值班台账号：{exc}") from exc
        if not isinstance(user, str) or not user:
            raise DutyStoreUnavailable("ERPNext 认不出值班台账号")
        _SERVICE_USER["user"] = user
    return _SERVICE_USER["user"]


async def parse_comments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    service = await service_user()
    return [comment for row in rows if (comment := _comment(row, service)) is not None]


class DutyStoreUnavailable(RuntimeError):
    """ERPNext 读写不通：值班台这一轮不领、不写，下次再来。"""


def _operations(symbol: str) -> Any:
    """ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger():
    if settings.generic_runtime:
        token = settings.erpnext_duty_task_api_token.strip()
        user = settings.erpnext_duty_task_user.strip()
        # 任务工种不能借查账钥匙、账务写钥匙或安装身份办事。
        if (not token or not user or user in {"Guest", "Administrator"}
                or not settings.erpnext_base_url or token.split(":")[0] in {
                    other.strip().split(":")[0] for other in (
                        settings.erpnext_api_token, settings.erpnext_director_agent_api_token,
                        settings.erpnext_reader_agent_api_token,
                    )
                }):
            raise PermissionError("需要配置独立任务权限")
        return _operations("ErpClient")(base_url=settings.erpnext_base_url,
                                        site=settings.erpnext_site, token=token)
    return _operations("ErpClient").from_settings()


def _duty_identity():
    """读值班台自己的待办和评论一律用值班台那把钥匙：读单等别的助手顺带来读时也一样，
    否则它看不见值班台的待办，“服务账号是谁”也会认成它自己。写照旧按当前助手的账号。"""
    from backend.kernel.runtime.public import acting_agent

    return acting_agent("duty_desk")


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


async def _list(doctype: str, *, fields: list[str], filters: list, order_by: str) -> list[dict[str, Any]]:
    try:
        with _duty_identity():
            erp = _ledger()
        try:
            return await erp.list(doctype, fields=fields, filters=filters, order_by=order_by, live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise DutyStoreUnavailable(f"ERPNext {doctype} 读不到：{exc}") from exc


async def apply(actions: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        erp = _ledger()
        try:
            return await erp.apply(actions)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise DutyStoreUnavailable(f"ERPNext 待办写不进去：{exc}") from exc


async def read_todos(keys: list[str] | None = None, *, statuses: tuple[str, ...] = ("Open",),
                     include_native: bool = False) -> list[dict[str, Any]]:
    """按编号读各人的副本。不给编号时默认只读值班台自己的待办。"""
    filters: list = [["status", "in", list(statuses)]]
    if keys is not None:
        if not keys:
            return []
        filters.append(["bizhub_todo_key", "in", sorted(set(keys))])
    elif include_native:
        filters.append(["bizhub_todo_key", "is", "set"])
    else:
        filters.append(["bizhub_todo_key", "like", KEY_PREFIX + "%"])
    return await _list("ToDo", fields=_TODO_FIELDS, filters=filters, order_by="creation asc, name asc")


async def _requeue_generic_sources(hint: str, task: dict[str, Any], source_message_ids: list[int] | None) -> list[int]:
    from backend.modules.platform.source_ingress.public import message_store as msg_store

    ids = [int(i) for i in (source_message_ids or []) if str(i).strip().isdigit() or isinstance(i, int)]
    if not ids:
        ev = stored_event(task) or {}
        ids = ([int(ev["source_id"])] if str(ev.get("source_id") or "").isdigit()
               else [int(m) for m in re.findall(r"\bmsg:(\d+)\b", str(task.get("description") or ""))])
    clean_ids = sorted({i for i in ids if i > 0})
    if not clean_ids:
        raise ValueError("缺少可重读的收件号（source_message_ids）")
    for mid in clean_ids:
        message = await msg_store.get_message(mid)
        if message is None:
            raise ValueError(f"找不到收件 {mid}")
        message.source, message.parsed_type, message.parse_status = dict(message.source or {}, rerun_hint=hint), "generic_reader", "agent_pending"
        await msg_store.save_message(message)
    return clean_ids


def _result_requires_close(comment: dict[str, Any] | None) -> bool:
    return bool(comment and comment.get("tag") == RESULT and comment.get("meta", {}).get("outcome") not in {"handoff_dev", "waiting_owner"})


# 不走统一入口的“结案”（12-18 第二期核过）：通用站受派待办里有原生“分派给”建的、没有业务编号，结案按编号办不到。
async def _close_todo_verified(erp: Any, name: str) -> None:
    await erp.update("ToDo", name, {"status": "Closed"})
    closed = await erp.read_method("frappe.client.get_list", doctype="ToDo",
                                   filters=[["name", "=", name], ["status", "=", "Closed"]], fields=["name"], limit_page_length=1)
    if not isinstance(closed, list) or not closed:
        raise DutyStoreUnavailable("待办关闭未读回，暂停处理")


async def verify_assigned_claim(task_id: str, claim_token: str) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """通用站原生待办领件内，核实当前租约有效并返回事件快照、已解析评论与纯文本说明。"""
    if not settings.generic_runtime or not task_id or not claim_token:
        raise PermissionError("需要当前领件及本人答复")
    erp = _ledger()
    try:
        user = await erp.read_method_get("frappe.auth.get_logged_user")
        if not user or user != settings.erpnext_duty_task_user.strip():
            raise PermissionError("需要核对任务账号")
        rows = await erp.read_method("frappe.client.get_list", doctype="ToDo",
                                     filters=[["allocated_to", "=", user], ["status", "=", "Open"], ["name", "=", task_id]],
                                     fields=["name", "allocated_to", "description", "modified", "status"], limit_page_length=1)
        if not isinstance(rows, list) or not rows:
            raise PermissionError("这件任务不在你手上了")
        task = rows[0]
        all_comments = await erp.read_method("frappe.client.get_list", doctype="Comment",
                                             filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", task_id], ["comment_type", "=", "Comment"]],
                                             fields=["name", "owner", "comment_email", "content", "reference_name", "creation"],
                                             order_by="creation asc, name asc", limit_page_length=100)
        if not isinstance(all_comments, list):
            raise DutyStoreUnavailable("无法核对任务评论")
        svc = [c for r in all_comments if r.get("owner") == user and (c := _comment(r, user)) is not None]
        if not svc or svc[-1]["tag"] != CLAIM or svc[-1]["id"] != claim_token or svc[-1]["meta"].get("version") != task["modified"]:
            raise PermissionError("领件凭证无效或原件已变")
        desc = plain(task.get("description"))
        ev = stored_event(task) or {"event_key": f"todo:{task_id}", "subject": desc[:200]}
        parsed = [c for r in all_comments if (c := _comment(r, user)) is not None]
        return ev, parsed, desc
    finally:
        await erp.close()


async def verify_assigned_owner_reply(task_id: str, claim_token: str, raw_answer_id: str) -> tuple[dict[str, Any], str, tuple[str, ...]]:
    """通用站原生待办领件内，核实所有者本人在该待办下的最新未办结答复。"""
    if not raw_answer_id:
        raise PermissionError("需要当前领件及本人答复")
    ev, parsed, desc = await verify_assigned_claim(task_id, claim_token)
    replies = [c for c in parsed if c["tag"] == OWNER]
    if not replies or str(replies[-1]["id"]) != raw_answer_id or not replies[-1]["text"].strip():
        raise PermissionError("需要当前领件及本人最新答复")
    return ev, replies[-1]["text"], tuple(p for p in (replies[-1]["text"].strip(), desc.strip()) if p)


async def assigned_task(action: str, *, preview: bool = False, task_id: str = "", claim_token: str = "",
                        note: str = "", release: bool = False, question: str = "", suggestions: list[str] | None = None,
                        outcome: str = "", summary: str = "", hint: str = "", source_message_ids: list[int] | None = None,
                        task_key: str = "", **_unused: Any) -> dict[str, Any]:
    """通用值班在本人受派的原生待办下记评论、重跑提示、提问或完结关单，领件和进展以原站回读为准。"""
    if not settings.generic_runtime or action not in {"next", "note", "ask", "finish", "rerun", "escalate"}:
        raise PermissionError("此任务动作未授权")
    target_id = task_id or task_key
    erp = _ledger()
    try:
        user = await erp.read_method_get("frappe.auth.get_logged_user")
        if not user or user != settings.erpnext_duty_task_user.strip():
            raise PermissionError("需要核对任务账号")
        filters = [["allocated_to", "=", user], ["status", "=", "Open"]]
        if target_id:
            filters.append(["name", "=", target_id])
        async def assignments():
            start = 0
            while True:
                rows = await erp.read_method("frappe.client.get_list", doctype="ToDo", filters=filters,
                                             fields=["name", "allocated_to", "description", "modified", "status"],
                                             order_by="creation asc, name asc", limit_start=start, limit_page_length=20)
                if not isinstance(rows, list):
                    raise DutyStoreUnavailable("任务读取失败")
                for row in rows:
                    yield row
                if target_id or len(rows) < 20:
                    return
                start += len(rows)

        async for task in assignments():
            name = task["name"]
            if task["allocated_to"] != user or task["status"] != "Open" or (target_id and name != target_id):
                raise PermissionError("任务分派已改变")
            async def latest():
                comments = await erp.read_method(
                    "frappe.client.get_list", doctype="Comment",
                    filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", name],
                             ["comment_type", "=", "Comment"], ["owner", "=", user]],
                    fields=["name", "owner", "comment_email", "content", "reference_name", "creation"],
                    order_by="creation desc", limit_page_length=1,
                )
                if not isinstance(comments, list):
                    raise DutyStoreUnavailable("无法核对任务评论")
                return _comment(comments[0], user) if comments and comments[0].get("owner") == user else None

            last = await latest()
            if _result_requires_close(last) and not preview:
                await _close_todo_verified(erp, name)
                if action == "finish" and target_id == name:
                    return {"status": "resolved", "task_id": name, "version": task["modified"],
                            "outcome": last["meta"].get("outcome", "resolved"), "comment": last["id"]}
                continue
            if last and last["tag"] in (NOTE, ASK, RESULT, RERUN) and last["meta"].get("version") == task["modified"]:
                if action == "next":
                    continue
                raise PermissionError("本次任务已留处理记录，请重新领件")
            info = {"task_id": name, "version": task["modified"]}
            if action == "next" and preview:
                return {"status": "ready", **info}
            extra_meta: dict[str, Any] = {}
            close_todo = False
            requeued_ids: list[int] = []
            if action == "next":
                tag, text = CLAIM, "已领取"
            else:
                if action != "escalate" and (not target_id or not claim_token or not last or last["tag"] != CLAIM
                        or last["id"] != claim_token or last["meta"].get("version") != task["modified"]):
                    raise PermissionError("领件凭证无效或原件已变")
                if action == "note":
                    tag, text = (RELEASE if release else NOTE), (note.strip() or ("先放下待后续再核" if release else ""))
                elif action in {"ask", "escalate"}:
                    tag, text = ASK, question.strip()
                    if opts := [str(item).strip() for item in (suggestions or []) if str(item).strip()]:
                        text += "".join(f"\n{idx}. {item}" for idx, item in enumerate(opts, 1))
                        extra_meta["suggestions"] = opts
                elif action == "rerun":
                    tag, text = RERUN, hint.strip()
                    if not text or len(text) > 8000:
                        raise ValueError("重读提示须为 1~8000 字")
                    requeued_ids = await _requeue_generic_sources(text, task, source_message_ids)
                    extra_meta.update(hint=text, source_message_ids=requeued_ids)
                else:
                    tag, clean_outcome, text = RESULT, (outcome.strip() or "resolved"), summary.strip()
                    extra_meta["outcome"] = clean_outcome
                    close_todo = clean_outcome not in {"handoff_dev", "waiting_owner"}
                if not text or len(text) > 8000:
                    raise ValueError("任务说明或问题须为 1~8000 字")
            content, mark = body(tag, text, version=task["modified"], **extra_meta)
            await erp.call("frappe.desk.form.utils.add_comment", reference_doctype="ToDo",
                           reference_name=name, content=content, comment_email=user, comment_by=user)
            saved = await latest()
            if not saved or saved["meta"].get("id") != mark or saved["todo"] != name:
                raise DutyStoreUnavailable("未能核实任务评论，暂停处理")
            if tag == CLAIM:
                return {"status": "claimed", **info, "claim_token": saved["id"],
                        "description": plain(task.get("description"))[:4000]}
            if close_todo:
                await _close_todo_verified(erp, name)
                return {"status": "resolved", **info, "outcome": extra_meta["outcome"], "comment": saved["id"]}
            if tag == RERUN:
                return {"status": "requeued", **info, "comment": saved["id"], "source_message_ids": requeued_ids}
            return {"status": "recorded", **info, "comment": saved["id"], **extra_meta}
        if target_id:
            raise PermissionError("受派任务不可用")
        return {"status": "empty"}
    except _ledger_errors() as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            raise PermissionError("需要配置任务权限") from exc
        raise DutyStoreUnavailable("任务服务暂时不可用") from exc
    finally:
        await erp.close()


def stalled_claim(timeline: list[dict[str, Any]], open_names: set[str]) -> dict[str, Any] | None:
    """同一张开着的待办，最近一次实质进展后是否已连续空领三次。"""
    claims: dict[str, list[dict[str, Any]]] = {}
    for comment in reversed(timeline):
        tag, todo = comment["tag"], comment["todo"]
        if tag in {NOTE, ASK, RESULT, OWNER}:
            break
        if tag == CLAIM and todo in open_names:
            attempts = claims.setdefault(todo, [])
            attempts.append(comment)
            if len(attempts) == 3:
                return attempts[0]
    return None


async def read_timelines(todos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """每个待办编号下（所有副本合起来）按时间排好的值班评论。"""
    names = {str(todo["name"]): str(todo["bizhub_todo_key"]) for todo in todos}
    timelines: dict[str, list[dict[str, Any]]] = {key: [] for key in names.values()}
    if not names:
        return timelines
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
                                ["reference_name", "in", sorted(names)]],
                       order_by="creation asc, name asc")
    for comment in await parse_comments(rows):
        timelines[names[comment["todo"]]].append(comment)
    for timeline in timelines.values():
        timeline.sort(key=lambda item: item["at"])
    return timelines


async def read_result_comments(*, limit: int = 2000, since: datetime | None = None) -> list[dict[str, Any]]:
    """值班台交过的结果（处理记录用），最新的在前；``since`` 只读那之后的（ERPNext 按站点时区存）。"""
    filters = [["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
               ["content", "like", f'%data-bizhub-duty-tag="{RESULT}"%']]
    if since is not None:
        from zoneinfo import ZoneInfo

        local = since.astimezone(ZoneInfo(settings.business_timezone)).replace(tzinfo=None)
        filters.append(["creation", ">=", local.strftime("%Y-%m-%d %H:%M:%S")])
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=filters, order_by="creation desc, name desc")
    return await parse_comments(rows[:limit])


def body(tag: str, text: str, /, **meta: Any) -> tuple[str, str]:
    """评论正文：人看的一句，外加机器认的标记。返回（正文，这条评论自己的标记号）。"""
    mark = uuid4().hex
    payload = escape(json.dumps({"t": tag, "id": mark, "at": utc_now().isoformat(), **meta},
                                ensure_ascii=False), quote=True)
    lines = "<br>".join(escape(line) for line in f"{_LABELS[tag]}：{text}".splitlines())
    return f'<p data-bizhub-duty-tag="{tag}" data-bizhub-duty="{payload}">{lines}</p>', mark


async def owner_comments(event_key: str) -> list[dict[str, Any]]:
    """记在值班待办下、指明是这件事（事项键）的“所有者”评论，按先后。"""
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"],
                                ["content", "like", f'%data-bizhub-duty-tag="{OWNER}"%']], order_by="creation asc")
    return [item for item in await parse_comments(rows)
            if item["tag"] == OWNER and item["meta"].get("event_key") == event_key]


async def find_comment(todo_name: str, mark: str) -> dict[str, Any] | None:
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", todo_name],
                                ["content", "like", f"%{mark}%"]], order_by="creation desc")
    return next((item for item in await parse_comments(rows) if item["meta"].get("id") == mark), None)


def comment_action(todo_name: str, content: str) -> dict[str, Any]:
    return {"op": "comment", "doctype": "ToDo", "name": todo_name, "note": content}


async def add_comment(todo_name: str, tag: str, text: str, /, **meta: Any) -> dict[str, Any]:
    """记一条评论并读回（拿到评论号）；读不回就算没记上。"""
    content, mark = body(tag, text, **meta)
    await apply([comment_action(todo_name, content)])
    comment = await find_comment(todo_name, mark)
    if comment is None:
        raise DutyStoreUnavailable("评论记了但读不回")
    return comment


def event_snapshot(event: dict[str, Any]) -> dict[str, Any]:
    # item_key 要留着：领办后交结果按它认“这是一件开着的异常”，值班台转关注靠它。12-07 前这里漏了它，
    # 领到手的系统异常转关注一律被拒“只有开着的异常能由值班台转为关注”（#3708 第一轮）。
    return {key: event[key] for key in (
        "event_kind", "event_key", "object_id", "source_id", "scope", "subject", "status", "occurred_at",
        "fingerprint", "incident_key", "owner_todo_keys", "todo_key", "item_key", "direct_todo", "source_ref",
        "owner_resolves_todo", "owner_reply_only", "case_suggestions", "batch", "members") if key in event}


def event_description(event: dict[str, Any], label: str) -> str:
    stored = event_snapshot(event)
    payload = escape(json.dumps(stored, ensure_ascii=False, default=str), quote=True)
    subject = " ".join(str(part) for part in (event.get("scope"), event.get("subject")) if part)
    # 同一件事的每张待审都写在“来源”里：页面按这一行认出它们已在值班台这件里，不再各自单列。
    sources = "、".join(dict.fromkeys(str(item["event_key"]) for item in event.get("members") or [event]))
    return (f'<p data-bizhub-duty-event="{payload}">{escape(label)}：{escape(subject or str(event["event_key"]))}</p>'
            f"<p>来源：{escape(sources)}（{escape(_local_stamp(event.get('occurred_at')))}）</p>")


def _local_stamp(value: Any) -> str:
    """来源时刻给人看：事件时刻按世界时记（不带时区当世界时），说明里写北京时间到分钟。
    为什么：页面“涉及 · 时间”和值班台都照这一行读，原来写世界时，11:01 的消息显示成 03:01（12-08 真人验收）。"""
    if value in (None, ""):
        return ""
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return str(value)
    instant = instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant
    from zoneinfo import ZoneInfo

    return f"{instant.astimezone(ZoneInfo(settings.business_timezone)):%Y-%m-%d %H:%M}"


def sync_action(keys_items: list[dict[str, Any]], role: str, *, reopen: bool) -> dict[str, Any]:
    """把这几条值班台自己的待办同步给一个角色（同一编号只留这个角色的人那一份；其余副本自动关）。"""
    return {"op": "sync_todos", "scope": SCOPE, "roles": [role] if role else [],
            "keys": [item["key"] for item in keys_items], "items": keys_items, "reopen_closed": reopen}


def holder_role(rows: list[dict[str, Any]]) -> str:
    """这件现在在谁手上：开着的副本派给所有者就是所有者，否则是值班台。"""
    owner = owner_user()
    return owner_role() if owner and any(str(row.get("allocated_to") or "") == owner for row in rows) else duty_role()


def resolve_action(key: str, rows: list[dict[str, Any]], outcome: str, note: str) -> dict[str, Any]:
    return {"op": "resolve_todo", "key": key, "outcome": outcome, "note": note,
            "expected": {str(row["name"]): row["modified"] for row in rows}}
