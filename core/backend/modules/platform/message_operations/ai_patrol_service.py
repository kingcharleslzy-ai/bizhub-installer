"""“所有者的话”：所有者留给值班的话的唯一入口。

网页卡片（交给值班台、回答值班台）、外部 Agent 转交都只调这里；话记成那件事对应 ERPNext 待办下的一条“所有者”评论
（``duty_todo_store``），值班台自己的待办随之改派回值班台。所有者在桌面版那条待办下面直接写的，同样算他的话。
这句话只是所有者的意思，入账仍由值班经各负责方 预览 → 执行 → 回读。

历史原话从【常驻助手】评论和私有历史便笺读取。
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import read_legacy_resident_feedback
from . import duty_todo_store as store

AI_PATROL_SCOPE = "codex_patrol"
AI_PATROL_MAX_ANSWER_LENGTH = 4000
OWNER_WORDS_FEEDBACK_TYPE = "owner_words"
# Original numeric answer IDs remain valid and sort before post-cutover replies.
_ACTION_WORDS_ID_BASE = 10**12


def _clean_text(value: Any, *, limit: int) -> str:
    return " ".join(str(value or "").split()).strip()[:limit]


async def record_owner_words(
    db: AsyncSession,
    *,
    event_key: str,
    words: str,
    channel: str,
    actor: str,
    item_key: str | None = None,
    owner_relay: dict[str, str] | None = None,
    commit: bool = True,
    decision_id: str | None = None,
    request: str | None = None,
) -> dict[str, Any]:
    """按调用方已核对的完整事项键记话：记在这件事的待办下，值班台领任务时同一处读回。

    ``decision_id``（确认卡的预演指纹）：同一个决定只记一次，重复点或两人同时确认都回第一次的回执（三方合议 6.3
    “每个决定至多一次消费”）。``request="rerun_hint"``：带提示重读的请求，上一次还没被值班台接手办完时拒收，防重复领用。"""
    from .duty_board import ensure_duty_todo, task_key_for_event

    key = str(event_key or "").strip()
    if not key:
        raise ValueError("所有者的话需要有事项编号")
    text = str(words or "").strip()
    if not text:
        raise ValueError("请补一句话")
    if len(text) > AI_PATROL_MAX_ANSWER_LENGTH:
        raise ValueError("补充的话太长了")
    async with _event_lock(key):
        todo_key, event = await task_key_for_event(db, key)
        rows = await store.read_todos([todo_key])
        native = bool(event and event.get("todo_key"))
        if rows and (decision_id or request):
            timeline = (await store.read_timelines(rows)).get(todo_key, [])
            earlier = _decision_receipt(timeline, decision_id, key)
            if earlier is not None:
                # 上次话记上了、改派没成：这次补上改派再回原回执，不谎报“已交值班台”。
                if not native and store.holder_role(rows) == store.owner_role() != store.duty_role():
                    await ensure_duty_todo(event or store.stored_event(rows[0]) or {"event_key": key}, task_key=todo_key)
                return earlier
            if request == "rerun_hint" and _rerun_pending(timeline):
                raise ValueError("上一次带提示重读还没被值班台办完，先别重复交")
        if not rows:
            if event is None or native:
                raise ValueError("这件事已经办完了，或者不在值班台上，请刷新后再说")
            await ensure_duty_todo(event, task_key=todo_key)  # 还没交到值班台的（比如待审卡片上点“交给值班台”）：先建好再记话
            rows = await store.read_todos([todo_key])
        meta: dict[str, Any] = {"event_key": key, "text": text, "channel": _clean_text(channel, limit=40) or "web",
                                "item_key": _clean_text(item_key, limit=300) or None,
                                "actor": _clean_text(actor, limit=80) or "user"}
        if decision_id:
            meta["decision_id"] = _clean_text(decision_id, limit=80)
        if request:
            meta["request"] = _clean_text(request, limit=40)
        if owner_relay:
            meta["owner_relay"] = {name: _clean_text(owner_relay.get(name), limit=500) or None
                                   for name in ("agent", "owner_quote", "session_ref")}
        comment = await store.add_comment(str(rows[0]["name"]), store.OWNER, text, **meta)
        if not native and store.holder_role(rows) == store.owner_role() != store.duty_role():
            await ensure_duty_todo(event or store.stored_event(rows[0]) or {"event_key": key}, task_key=todo_key)
    if commit and db is not None:
        await db.commit()
    return {"status": "recorded", "feedback_id": comment["id"], "event_key": key, "ready_for_duty": True}


_EVENT_LOCKS: dict[str, asyncio.Lock] = {}


def _event_lock(key: str) -> asyncio.Lock:
    """同一件事的话在本进程里一句一句记：先查原回执再写，两人同时确认不会都记上。"""
    if len(_EVENT_LOCKS) > 512:
        for name in [name for name, lock in _EVENT_LOCKS.items() if not lock.locked()]:
            _EVENT_LOCKS.pop(name, None)
    return _EVENT_LOCKS.setdefault(key, asyncio.Lock())


def _decision_receipt(timeline: list[dict[str, Any]], decision_id: str | None, key: str) -> dict[str, Any] | None:
    if not decision_id:
        return None
    for item in timeline:
        if item.get("tag") == store.OWNER and (item.get("meta") or {}).get("decision_id") == decision_id:
            return {"status": "recorded", "feedback_id": item["id"], "event_key": key, "ready_for_duty": True,
                    "duplicate": True}
    return None


def _rerun_pending(timeline: list[dict[str, Any]]) -> bool:
    """最近一次带提示重读的请求之后，值班台还没留进度、结果、提问或放下：算还在排着。"""
    asked = [item["at"] for item in timeline
             if item.get("tag") == store.OWNER and (item.get("meta") or {}).get("request") == "rerun_hint"]
    if not asked:
        return False
    last = max(asked)
    handled = {store.NOTE, store.RESULT, store.RERUN, store.RELEASE, store.ASK}
    return not any(item.get("tag") in handled and str(item["at"]) > str(last) for item in timeline)


def _new_words(comment: dict[str, Any]) -> dict[str, Any]:
    payload = comment["action_result"]
    return {"id": comment["id"], "at": comment["at"],
            "channel": payload.get("channel"), "text": payload["text"], "event_key": payload["event_key"]}


def _old_words(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "at": row["created_at"],
            "channel": row["metadata"].get("channel"),
            "text": row["note"], "event_key": row["observation_key"]}


async def legacy_owner_words(db: AsyncSession | None = None, event_key: str = "") -> list[dict[str, Any]]:
    """按事项键读取常驻助手评论，并从私有便笺补读早期反馈。"""
    from backend.modules.platform.agent_attention.public import read_resident_comments

    comments = await read_resident_comments(OWNER_WORDS_FEEDBACK_TYPE, scope=AI_PATROL_SCOPE, contains=event_key)
    words = [_new_words(comment) for comment in comments
             if comment["action_result"].get("event_key") == event_key and "text" in comment["action_result"]][:20]
    if len(words) < 20:
        old = [row for row in (await read_legacy_resident_feedback()).values()
               if row["scope"] == AI_PATROL_SCOPE and row["observation_key"] == event_key
               and row["feedback_type"] in (OWNER_WORDS_FEEDBACK_TYPE, "case_answer")]
        old.sort(key=lambda row: row["id"], reverse=True)
        words.extend(_old_words(row) for row in old[:20 - len(words)])
    return sorted(words, key=lambda word: str(word["at"]))


async def read_owner_words(db: AsyncSession, event_key: str) -> list[dict[str, Any]]:
    """这件事（事项键）所有者说过的话，按先后：值班待办下的“所有者”评论和历史【常驻助手】评论。

    读单重读时拿它把所有者在这条来源以前各张待审上的原话交给员工；ERPNext 读不到照实报错，不当成没说过。"""
    words = [{"id": item["id"], "at": item["at"], "text": item["text"], "channel": item["meta"].get("channel"),
              "event_key": event_key} for item in await store.owner_comments(str(event_key))]
    return sorted([*await legacy_owner_words(db, str(event_key)), *words], key=lambda word: str(word["at"]))


async def lookup_owner_words(db: AsyncSession, answer_id: Any) -> dict[str, Any] | None:
    """按编号找所有者的一句话：早期的数字引用和 ERPNext 评论号。"""
    raw = str(answer_id or "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        words = await _comment_words(db, raw)
        if words is not None:
            return words
        from backend.modules.platform.agent_attention.public import read_resident_comments

        comments = await read_resident_comments(OWNER_WORDS_FEEDBACK_TYPE, scope=AI_PATROL_SCOPE, comment_id=raw)
        for comment in comments:
            metadata = comment["action_result"]
            if metadata.get("event_key") and "text" in metadata:
                words = _new_words(comment)
                return {**words, "owner_quote": (metadata.get("owner_relay") or {}).get("owner_quote") or words["text"]}
        return None
    answer_id = int(raw)
    if answer_id >= _ACTION_WORDS_ID_BASE:
        # 原来按常驻助手动作号编的号：那批老数据不搬，查不到就当没有。
        return None
    row = (await read_legacy_resident_feedback()).get(str(answer_id))
    if row is None or row["scope"] != AI_PATROL_SCOPE or row["feedback_type"] not in (OWNER_WORDS_FEEDBACK_TYPE, "case_answer"):
        return None
    metadata = row["metadata"]
    return {**_old_words(row), "owner_quote": (metadata.get("owner_relay") or {}).get("owner_quote") or row["note"]}


async def _comment_words(db: AsyncSession, comment_id: str) -> dict[str, Any] | None:
    from .duty_board import event_key_for_todo, event_members_for_todo

    rows = await store._list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                             filters=[["name", "=", comment_id], ["reference_doctype", "=", "ToDo"]],
                             order_by="creation asc")
    comment = next(iter(await store.parse_comments(rows)), None)
    if comment is None or comment["tag"] != store.OWNER:
        return None
    meta = comment["meta"]
    event_key = meta.get("event_key") or await event_key_for_todo(db, comment["todo"])
    if not event_key:
        return None
    return {"id": comment["id"], "at": comment["at"], "channel": meta.get("channel"), "text": comment["text"],
            "event_key": event_key, "event_keys": await event_members_for_todo(comment["todo"]),
            "owner_quote": (meta.get("owner_relay") or {}).get("owner_quote") or comment["text"]}
