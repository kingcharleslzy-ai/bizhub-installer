"""值班任务板：值班大模型每次启动领一件、记进度、问所有者、交结果，做完就走。

任务记在 ERPNext 自带的待办和评论上（``duty_todo_store``），不另建表：

- 有哪些事：各模块登记的 ``surfaces.duty_desk_sources``（待审单、需要人判断的异常、技术失败），领的时候现读；
- 来源在我们小库里的事（读单待审、技术失败）同步成值班台自己的编号待办，派给值班台；
  来源本来就是 ERPNext 编号待办的（异常、库存和销售待审），值班台只在那条待办下记评论；
- 案情：只给引用（登记的案情事实 + 编号），由大模型用 ``platform_query_fact`` 等现成工具去读；
- 问所有者：在待办下记一条“值班台问你”的评论，值班台自己的待办改派给所有者，他在页面“要你处理”里看（不发微信）；
- 所有者的回话：在那条待办下记成“所有者”评论（网页卡片、代理转交都走 ``record_owner_words``），
  或者他直接在桌面版那条待办下面写；值班台自己的待办随之改派回值班台；
- 业务写入不在这里：照旧经各负责方 预览 → 执行 → 回读；这里只记任务进度。

2026-11-26 以前的值班任务记在后台小库的工作流任务记录里，只读留着（处理记录、追查旧问题用）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import threading
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.modules.platform.agent_attention.public import NativeAttentionUnavailable, dev_handoff_label
from backend.kernel.runtime.public import business_time
from backend.modules.platform.agent_runtime.public import (
    QUEUED_WECHAT_SOURCE_STATUSES, answer_case_event_keys, open_wechat_read_failures, record_duty_desk_consumer_heartbeat, requeue_review_with_hint,
    read_decision_store, review_todo_store,
    semantic_runtime_code_version, source_cluster_store,
)
from backend.modules.platform.workflow.public import task_store
from backend.modules.platform.source_ingress.public import (
    TERMINAL_REVIEW_STATUSES, mail_rereading, mail_store, message_store, requeue_mail_with_hint, submit_mail_workbench_review,
)
from backend.timeutils import utc_now
from . import duty_todo_store as store
from .ai_patrol_service import legacy_owner_words, lookup_owner_words

MODULE_ID = "platform.message_operations"
LEGACY_WORKFLOW_ID = "agent.duty.board"
LEGACY_ACTOR_REF = "duty-board"
ACTOR_REF = LEGACY_ACTOR_REF
LEASE_SECONDS = store.LEASE_SECONDS
INTERACTIVE_CHAT_LEASE_SECONDS = store.INTERACTIVE_CHAT_LEASE_SECONDS
_TODO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,139}$")
_LEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
# shelved：所有者说先放着。来源照旧开着、什么都不动；来源指纹变了（如没挂余额变了）才重新出现。
# watch：值班台自己判定这件异常只需留意、不用处理，转为关注（原因记在待办上，所有者能转回异常；所有者 12-06 定）。
OUTCOMES = ("done", "not_needed", "shelved", "dev", "watch")
# 交开发分级（所有者 12-06 定四级，codex-context owner-decisions 第十节）：config＝ERPNext 配置或栏目但值班台改不了，
# private＝要改该企业私有扩展包，generic＝通用扩展包的问题。拿不准按高一级，所以没写按 generic 记。
DEV_LEVELS = ("config", "private", "generic")
DEV_LEVEL_LABELS = {"config": "第 1 级：ERPNext 配置", "private": "第 2 级：私有扩展包", "generic": "第 3 级：通用扩展包"}
SHELVE_SUGGESTION = "先挂着"
# 交开发时给值班台看近几天还在交开发的件，由它认“这件和哪件是同一个程序问题”（same_as）。为什么：转议题原先只按
# 待办的事项键去重，可事项键跟着单子走——同一批消息重读一次换一个待审号、同批几条消息各一个技术失败、同一个入口缺口
# 卡住七张发货单各一个复核待办——12-07 交开发议题 43 张只对应十来件事（所有者同意开线清理并从根上修）。是不是同一个
# 程序问题由大模型对着结论判，代码只列候选、核对点名的那件确实在列，不按词表或单号猜。
DEV_HANDOFF_LOOKBACK = timedelta(days=7)
DEV_HANDOFF_SUMMARY_LIMIT = 160
REVIEW_HINT_LIMIT = 1000  # 员工重做提示的长度上限（与重做入口一致）
# 微信和邮件的待审、读单技术失败都能带提示重做：邮件也是同一套读单员工，只是排回邮件自己的读单队列。
_MAIL_KINDS = ("mail_review", "mail_technical_failure")
_RERUN_KINDS = ("wechat_review", "wechat_technical_failure", *_MAIL_KINDS)
# 任务板的写都在正式机上同一个常驻进程里（值班台工具服务）；那里每次工具调用各开一个线程，
# 所以用线程锁：领活、记进度、问人、交结果在这把锁里排队，两个值班不会领到同一件，过期的领取者交不了结果。
_LOCK = threading.Lock()


@asynccontextmanager
async def _locked():
    await asyncio.to_thread(_LOCK.acquire)
    try:
        yield
    finally:
        _LOCK.release()


def _legacy_scope() -> str:
    return "duty-board-v1:" + str(get_runtime_registry().payload["profile_id"])


def _sources(registry: Any) -> list[dict[str, Any]]:
    return [
        registry.resolve_symbol(str(source["provider"]))(
            registry, include_recent_closed=False, cutoff="0001-01-01", recent_minutes=0,
        )
        for source in registry.duty_desk_sources()
    ]


async def _current_events(db: AsyncSession, registry: Any, *, source_errors: list[str] | None = None) -> list[dict[str, Any]]:
    sources = _sources(registry)
    kinds = registry.duty_desk_event_kinds()
    readable_kinds = {kind for source in sources for kind in source.get("live_state", {})}
    rows = []
    for source in sources:
        if read := source.get("read_events"):
            try:
                rows.extend(await read())
            except NativeAttentionUnavailable as exc:
                # Other callers show or look up the available events. Discovery also reports partial reads.
                if source_errors is not None:
                    source_errors.append(str(exc))
    if "wechat_technical_failure" in readable_kinds:
        failed = await open_wechat_read_failures()
        rows = [row for row in rows if row["event_kind"] != "wechat_technical_failure"]
        rows.extend(failed.values())
    if "mail_technical_failure" in readable_kinds:
        seen = {row["source_id"] for row in rows if row["event_kind"] == "mail_technical_failure"}
        for mail in await mail_store.list_mails(read_states=("retry_pending", "failed", "semantic_quarantined"), with_body=False):
            if (mail.id in seen or mail.native_status != "Open"
                    or (mail.agent_status == "retry_pending" and mail.agent_summary != "semantic_technical_retry")):
                continue
            rows.append({"event_kind": "mail_technical_failure", "event_key": f"mail-technical:{mail.id}:{mail.agent_status}",
                         "object_id": mail.id, "source_id": mail.id, "scope": mail.customer_key,
                         "subject": mail.subject or "", "status": mail.agent_status,
                         "occurred_at": str(mail.received_at or mail.created_at or ""),
                         "fingerprint": str(mail.updated_at or mail.agent_status), "reason": "邮件读单出错，尚未入账"})
        by_id = await mail_store.get_mails(seen, with_body=False)
        rows = [row for row in rows if row["event_kind"] != "mail_technical_failure"
                or row["source_id"] not in seen
                or (row["source_id"] in by_id and by_id[row["source_id"]].native_status == "Open")]
    if "mail_review" in readable_kinds:
        mail_events = {row["source_id"]: row for row in rows
                       if row["event_kind"] in ("mail_review", "mail_technical_failure")}
        if mail_events:
            rounds = await review_todo_store.list_reviews(
                review_todo_store.MAIL, sources=["agent"], statuses=["needs_review"], source_ids=mail_events,
            )
            # 待审口默认按审核号升序。同一封只领最新一轮，办完才轮到仍开着的上一张。
            latest = {review.mail_message_id: review for review in rounds}
            round_events = []
            for review in latest.values():
                source = mail_events[review.mail_message_id]
                key = f"mail-review:{review.mail_message_id}:{review.id}"
                round_events.append({**source, "event_kind": "mail_review", "event_key": key,
                                     "fingerprint": review.modified, "status": "needs_review",
                                     "todo_key": review_todo_store.todo_key(review_todo_store.MAIL, review.id),
                                     "owner_todo_keys": []})
            covered = {row["source_id"] for row in round_events}
            rows = [row for row in rows if row["event_kind"] not in ("mail_review", "mail_technical_failure")
                    or row["source_id"] not in covered]
            rows.extend(round_events)
    for row in rows:
        if row["event_kind"] in _MAIL_KINDS:
            row["incident_key"] = f"incident:mail:{row['source_id']}"  # 一封邮件一件事，每一轮待审、读坏了都是它
    await _batch_wechat(rows)
    return sorted(rows, key=lambda row: (
        int((kinds.get(row["event_kind"]) or {}).get("case_priority", 9)), str(row["occurred_at"] or ""),
    ))


_WECHAT_KINDS = ("wechat_review", "wechat_technical_failure")


async def _batch_wechat(rows: list[dict[str, Any]]) -> None:
    """群消息的待审、技术失败按读单批次合成一件事：取每条消息最近那次读单批次，同一批的几条消息的每张待审、每条技术失败，
    事件号都是这批第一条消息号（``incident:wechat:<号>``，``batch`` 是这批的消息号），值班台一件领、一件问、一件结。

    为什么：以前一张待审一件，12-07 生长日报 20828 一条消息两轮读单×3 张待审＋6 张值班台待办＝12 张，交开发 18 次；
    同一批话分几条发、重读一次换一批待审号，都被拆成好几件。所有者 12-08 批 #3902：事件号跟批次走、不跟待审号走，
    重读只更新这件事、不另开。只按读单批次这个事实合，不看内容。"""
    wechat = [row for row in rows if row["event_kind"] in _WECHAT_KINDS and str(row.get("source_id") or "").isdecimal()]
    for row in wechat:
        row["incident_key"], row["batch"] = f"incident:wechat:{int(row['source_id'])}", [int(row["source_id"])]
    if not wechat:
        return
    history = await source_cluster_store.source_history(
        source_refs={f"wechat:{int(row['source_id'])}" for row in wechat}, exclude_statuses=("superseded",), members=True)
    latest: dict[str, Any] = {}
    for member, cluster in history:
        latest.setdefault(member.source_ref, cluster)  # 新的在前：每条消息最近那一批
    for row in wechat:
        if (cluster := latest.get(f"wechat:{int(row['source_id'])}")) is None:
            continue
        batch = sorted({int(member.source_id) for member in cluster.members
                        if member.source_kind == "wechat" and member.source_id.isdecimal()
                        and latest.get(member.source_ref, cluster).id == cluster.id})
        if batch:
            row["incident_key"], row["batch"] = f"incident:wechat:{batch[0]}", batch


async def _read_requested(db: AsyncSession, expression: Any, event: dict[str, Any]) -> Any:
    """来源给的当前状态、认相关事项原文：SQL 表达式，或按事件读的函数（来源不在老库里的，如待审待办）。"""
    if callable(expression):
        return await expression(event)
    return await db.scalar(
        text(f"with requested(object_id, source_id) as (select :object_id, :source_id) select {expression} from requested"),
        {"object_id": event.get("object_id"), "source_id": event.get("source_id")},
    )


async def _hold_scope(db: AsyncSession, registry: Any, event: dict[str, Any]) -> tuple[str, ...] | None:
    """Read the single object, operation, specification and blocker recorded by Review."""
    if event.get("event_kind") != "wechat_review":
        return None
    expression = next((item["match_text"]["wechat_review"] for item in _sources(registry)
                       if "wechat_review" in item.get("match_text", {})), None)
    raw = await _read_requested(db, expression, event) if expression else None
    review = json.loads(raw or "{}")
    payload = (review.get("editable_owner_command") or {}).get("payload") or {}
    entries = payload.get("entries") or ()
    if len(entries) != 1:
        return None
    entry, = entries
    scope = tuple(str(entry.get(field) or "").strip() for field in ("crystal_id", "operation", "spec"))
    blockers = sorted({str((risk.get("audit") or {}).get("formal_context_summary") or "")
                       for risk in review.get("risks") or ()} - {""})
    if not all(scope) or not blockers:
        return None
    return (*scope, *blockers)


async def _source_state(db: AsyncSession, registry: Any, event: dict[str, Any], *, owner_confirmation="", readback: Any = None) -> str:
    if len(event.get("members") or ()) > 1:
        # 一件事里有几张待审、几条技术失败：还有一张开着，这件事就开着（办完一张不算办完这件）。
        states = [await _source_state(db, registry, {**event, **member, "members": []}) for member in event["members"]]
        return next((state for state in ("active", "unknown") if state in states), states[0])
    if event.get("direct_todo"):
        return "active" if await store.read_todos([event["todo_key"]]) else "resolved"
    kind = str(event.get("event_kind"))
    if kind == "wechat_review":
        review = await review_todo_store.get_wechat_review(event["object_id"])
        if review is None:
            return "missing"
        return "active" if review_todo_store.is_open(review) else "inactive"
    if kind == "wechat_technical_failure":
        source_id = int(event["source_id"])
        if source_id in await open_wechat_read_failures([source_id]):
            return "active"
        message = await message_store.get_message(source_id)
        if message is None:
            return "missing"
        return "active" if await _rereading(db, event) else "inactive"
    if kind == "mail_review" and (round_id := str(event["event_key"]).rsplit(":", 1)[-1]).isdecimal():
        review = await review_todo_store.get_mail_review(int(round_id))
        if review is None or review.mail_message_id != event["source_id"]:
            return "missing"
        return "inactive" if review.decision_status in TERMINAL_REVIEW_STATUSES else "active"
    if kind == "mail_technical_failure":
        mail = await mail_store.get_mail(int(event["source_id"]), with_body=False)
        if mail is None:
            return "missing"
        if mail.native_status != "Open":
            return "inactive"
        if mail.agent_status in {"retry_pending", "semantic_quarantined", "failed"} or mail.review_status == "failed":
            return "active"
    for source in _sources(registry):
        if event.get("todo_key") and (read := source.get("read_state")):
            import inspect
            kw = {"db": db, "owner_confirmation": owner_confirmation}
            if "readback" in inspect.signature(read).parameters:
                kw["readback"] = readback
            return await read(event, **kw)
        expression = (source.get("live_state") or {}).get(kind)
        if expression:
            return str(await _read_requested(db, expression, event))
    return "unknown" if kind in registry.duty_desk_event_kinds() else "retired"


# ----------------------------------------------------------------- 任务（待办 + 评论）

def _utc_instant(value: Any) -> datetime | None:
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)


def _after(items: list[dict[str, Any]], at: Any) -> list[dict[str, Any]]:
    floor = _utc_instant(at)
    return [item for item in items if floor is None or ((when := _utc_instant(item.get("at"))) and when > floor)]


def _occurrence_start(row: dict[str, Any]) -> datetime | None:
    return store.parse_instant(row.get("bizhub_attention_since") or row.get("creation"))


def _in_occurrence(comment: dict[str, Any], start: datetime | None) -> bool:
    return start is None or ((when := _utc_instant(comment["at"])) is not None and when >= start - timedelta(seconds=1))


class Task:
    """一件值班任务：值班台自己的待办，或者模块自己的编号待办（``native``）。"""

    def __init__(self, key: str, event: dict[str, Any], rows: list[dict[str, Any]], timeline: list[dict[str, Any]]):
        # 编号不是 ``duty:`` 开头的就是模块自己的待办：只记评论，不改派、不关、不挂关注。
        self.key, self.event, self.rows = key, event, rows
        self.native = not key.startswith(store.KEY_PREFIX)
        # 这一次出现以来的评论（同一编号关了又开、模块待办换了一回出现，前一回的评论不算）。
        start = min(filter(None, (_occurrence_start(row) for row in rows)), default=None)
        # 群消息、邮件一批一件：这批每张待审的问答、结果都在同一条时间线上（一件事同时最多一句在问所有者）。
        self.timeline = [item for item in timeline if item.get("source_owner_word") or _in_occurrence(item, start)]

    def _of(self, *tags: str) -> list[dict[str, Any]]:
        return [item for item in self.timeline if item["tag"] in tags]

    @property
    def questions(self) -> list[dict[str, Any]]:
        return [{"at": item["at"], "text": item["text"], "suggestions": item["meta"].get("suggestions") or [],
                 "code_version": item["meta"].get("code_version"), "id": item["id"]} for item in self._of(store.ASK)]

    @property
    def notes(self) -> list[dict[str, Any]]:
        return [{"at": item["at"], "text": item["text"]} for item in self._of(store.NOTE, store.RERUN)]

    @property
    def owner_words(self) -> list[dict[str, Any]]:
        return [{"id": item["id"], "at": item["at"], "channel": item["meta"].get("channel"), "text": item["text"],
                 "event_key": self.event.get("event_key")} for item in self._of(store.OWNER)]

    @property
    def last_ask(self) -> dict[str, Any] | None:
        asks = self._of(store.ASK)
        return asks[-1] if asks else None

    @property
    def last_result(self) -> dict[str, Any] | None:
        results = self._of(store.RESULT)
        return results[-1] if results else None

    @property
    def instructed(self) -> bool:
        return bool(_after(self.owner_words, (self.last_result or {}).get("at")))

    @property
    def reply_floor(self) -> str | None:
        """回话从哪一刻之后算：最后一问的时刻；那一问是替换前一问的（所有者还没答又改了问法），从最初那一问算。"""
        ask = self.last_ask
        return (ask["meta"].get("floor_at") or ask["at"]) if ask else None

    @property
    def owner_replies(self) -> list[dict[str, Any]]:
        """最后一问之后所有者的回话。"""
        floor = self.reply_floor
        return _after(self.owner_words, floor) if floor else []

    @property
    def new_replies(self) -> list[dict[str, Any]]:
        """还没被值班台领去看过的回话（最后一问、上一个结果之后，且在最后一次“开始办”之后）：只有这些让任务优先领。"""
        floors = [at for at in (self.reply_floor, (self.last_result or {}).get("at")) if at]
        claims = self._of(store.CLAIM)
        if claims:
            floors.append(claims[-1]["at"])
        latest = max(floors, key=lambda at: _utc_instant(at) or datetime.min.replace(tzinfo=timezone.utc)) if floors else None
        # 新任务板上没有提问、没有结果的件（如 11-26 搬过来时老任务板上已“先挂着”的）也算：从最后一次“开始办”之后算，
        # 从没领过就是所有者说过的全部话。所有者答了就要能办掉，不因为这件在新板上没问过而看不见。
        return _after(self.owner_words, latest) if latest else list(self.owner_words)

    def result_event(self, result: dict[str, Any] | None) -> dict[str, Any]:
        """交结果时这件事是哪个事件、什么指纹（换了就是又出了一回）。"""
        return ((result or {}).get("meta") or {}).get("event") or store.stored_event(self.rows[0]) or {}

    @property
    def awaiting_owner(self) -> bool:
        return self.last_ask is not None and not self.owner_replies and not _after(
            self._of(store.RESULT), self.last_ask["at"])

    @property
    def reopened_after_result(self) -> bool:
        """先放着的那件因为依据变了被拿出来过（恢复时记的“放下”）。"""
        result = self.last_result
        return bool(result and any(item["meta"].get("reopened") for item in _after(self._of(store.RELEASE), result["at"])))

    @property
    def fix_mark(self) -> dict[str, Any] | None:
        return _fix_mark(self.timeline)

    @property
    def voluntary_release_at(self) -> datetime | None:
        marks = self._of(store.CLAIM, store.RELEASE, store.ASK, store.RESULT)
        if marks and marks[-1]["tag"] == store.RELEASE and not marks[-1]["meta"].get("reopened"):
            return _utc_instant(marks[-1]["at"])
        return None

    def lease(self) -> dict[str, Any] | None:
        """还在租约里的那次“开始办”：之后没有放下、问人、交结果，且最近一次动静（开始办，或带这次领取凭据的进度、重做）
        在 30 分钟内——值班台每记一笔就续一次租。"""
        marks = self._of(store.CLAIM, store.RELEASE, store.ASK, store.RESULT)
        if not marks or marks[-1]["tag"] != store.CLAIM:
            return None
        claim = marks[-1]
        if self.event.get("event_kind") == "mail_review" and _changed(claim["meta"].get("event") or {}, self.event):
            return None
        touches = [claim["at"], *(item["at"] for item in _after(self._of(store.NOTE, store.RERUN), claim["at"])
                                  if item["meta"].get("claim") == claim["meta"].get("id"))]
        latest = max(filter(None, (_utc_instant(at) for at in touches)), default=None)
        if latest is None or (datetime.now(timezone.utc) - latest).total_seconds() >= LEASE_SECONDS:
            return None
        return claim

    def interactive_chat_lease(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        """网页端或手机端正在就这条待办实时对话的 10 分钟交互租约（按独立 ``lease_id`` 追踪多窗口状态，根治 #4118）。
        仅当存在任一 ``lease_id`` 最新标记为 ``CHAT_LEASE`` 且距今不满 10 分钟时返回该租约；
        独立于值班台 30 分钟 ``CLAIM`` 租约，不触发 ``stalled_claim``。"""
        marks = self._of(store.CHAT_LEASE, store.CHAT_LEASE_RELEASE)
        if not marks:
            return None
        latest_by_lease: dict[str, dict[str, Any]] = {}
        for item in marks:
            meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
            # 缺省 lease_id 归入空键槽，与具名窗口隔离，旧释放或无编号释放绝不误解其他窗口。
            lid = str(meta.get("lease_id") or "").strip()
            latest_by_lease[lid] = item
        current = now or datetime.now(timezone.utc)
        active: list[tuple[datetime, dict[str, Any]]] = []
        for item in latest_by_lease.values():
            if item.get("tag") != store.CHAT_LEASE:
                continue
            instant = _utc_instant(item.get("at"))
            if instant is not None and (current - instant).total_seconds() < INTERACTIVE_CHAT_LEASE_SECONDS:
                active.append((instant, item))
        if not active:
            return None
        active.sort(key=lambda pair: pair[0])
        return active[-1][1]

    @property
    def watched(self) -> bool:
        # 默认关注仍按登记的核对规则办；只有明确挂起才等复核日。
        return any(row.get("bizhub_watch_reason") for row in self.rows)

    @property
    def stalled_claim(self) -> dict[str, Any] | None:
        return store.stalled_claim(self.timeline, {str(row["name"]) for row in self.rows})

    @property
    def held_by_owner(self) -> bool:
        return not self.native and store.holder_role(self.rows) == store.owner_role() != store.duty_role()

    def comment_target(self) -> str:
        """评论记在哪一份副本上：值班台自己的待办记在开着的那份；模块待办记在最早那份。"""
        return str(self.rows[0]["name"])


def _fix_mark(timeline: list[dict[str, Any]]) -> dict[str, Any] | None:
    """最后一次交开发之后、本机记下的“挂的开发议题修好并上线了”（见 ``mark_fixed``），还没按它重看过的那条。

    为什么：交开发的件以前是“程序发了新版就重跑一遍”，12-05 至 12-08 重跑 67 次几乎全白跑，每跑一次又交一次开发、
    再开一张议题。所有者 12-08 批 #3902：重看只认三种触发——有新证据、挂的开发议题修好并已上线、约定的跟进时间到。
    这里是第二种；重做或领办过一次就算看过（之后再交开发、再修好，会有新的一条）。"""
    results = [item for item in timeline if item["tag"] == store.RESULT]
    if not results or results[-1]["meta"].get("outcome") != "dev":
        return None
    marks = [item for item in _after(timeline, results[-1]["at"]) if item["tag"] == store.NOTE and item["meta"].get("fixed")]
    if not marks or any(item["tag"] in (store.CLAIM, store.RERUN) for item in _after(timeline, marks[-1]["at"])):
        return None
    return marks[-1]


def _fix_text(mark: dict[str, Any] | None) -> str:
    issue = ((mark or {}).get("meta") or {}).get("fixed", {}).get("issue")
    return f"开发议题 #{issue} 已修好上线" if issue else "对应的程序问题已修好上线"


def _event_for(todo: dict[str, Any]) -> dict[str, Any]:
    """登记事件优先，普通编号待办沿用原单和原编号，不另开一张。"""
    key = str(todo.get("bizhub_todo_key") or "")
    subject = store.plain(todo.get("description"))[:80]
    if key.startswith(store.KEY_PREFIX):
        return store.stored_event(todo) or {"event_kind": "", "event_key": key[len(store.KEY_PREFIX):],
                                           "scope": "", "subject": subject}
    # 已分派的普通异常可原单领取。消息待审由读单批次领取，不能再领一个副本。
    assigned = bool(todo.get("allocated_to") and not key.startswith(("wechat-review:", "mail-review:"))
                    and "异常" in str(todo.get("_user_tags") or "").split(","))
    return {
        "event_kind": "native_attention", "event_key": key, "incident_key": key, "todo_key": key,
        "scope": key.split(":", 1)[0], "subject": subject, "source_ref": f"ToDo:{todo['name']}",
        **({"item_key": f"anomaly:erpnext:{key}"} if assigned else {}),
        "owner_reply_only": not assigned, "direct_todo": True,
    }


def _owner_todo_keys(event: dict[str, Any]) -> set[str]:
    return set(event.get("owner_todo_keys") or event.get("round_todo_keys") or ()) - {_task_key(event)}


def _task_timeline(key: str, event: dict[str, Any], timelines: dict[str, list[dict[str, Any]]],
                   copies: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    sources = _owner_todo_keys(event)
    starts = {str(row["name"]): _occurrence_start(row) for source in sources
              for row in copies.get(source, ()) if row["status"] == "Open"}
    source_words = [{**comment, "source_owner_word": True} for source in sources for comment in timelines.get(source, ())
                    if comment["tag"] == store.OWNER and comment["todo"] in starts
                    and _in_occurrence(comment, starts[comment["todo"]])]
    return sorted([*timelines.get(key, ()), *source_words], key=lambda comment: (comment["at"], comment["id"]))


async def _board(events: list[dict[str, Any]] | None):
    """现读开着的编号待办、当前事件的历史副本和原待审下的所有者留言。"""
    opened_rows = await store.read_todos(include_native=True)
    # 展示只认开着的原生待办及其评论；领活才需要按各来源发现新事件。
    if events is None:
        opened_keys = {row["bizhub_todo_key"] for row in opened_rows}
        events = [_event_for(row) for row in opened_rows]
        events = [event for event in events if not (sources := _owner_todo_keys(event)) or sources & opened_keys]
        sources = {source for event in events for source in _owner_todo_keys(event)}
        events = [event for event in events if _task_key(event) not in sources]
    current = _by_task(events, opened_rows)
    source_keys = {source for event in current.values() for source in _owner_todo_keys(event)}
    rows = await store.read_todos(sorted(current.keys() | source_keys), statuses=("Closed",))
    rows += opened_rows
    by_key: dict[str, list] = {}
    for row in rows:
        by_key.setdefault(str(row["bizhub_todo_key"]), []).append(row)
    timelines = await store.read_timelines(rows)
    tasks = {}
    for key, copies in by_key.items():
        if key in source_keys and key not in current:
            continue  # 原待审或同一轮的其他待办，所有者的话交已有的那件处理。
        opened = [row for row in copies if row["status"] == "Open"]
        if not opened:
            continue
        event = current.get(key) or _event_for(opened[0])
        tasks[key] = Task(key, event, opened, _task_timeline(key, event, timelines, by_key))
    return tasks, by_key, timelines, current


def _task_key(event: dict[str, Any]) -> str:
    return str(event["todo_key"]) if event.get("todo_key") else store.duty_key(event)


def _by_task(events: list[dict[str, Any]], opened: list[dict[str, Any]] | tuple = ()) -> dict[str, dict[str, Any]]:
    """当前事件按任务（同一件事）分好：同一件事上有几个事件时，按登记的 ``case_priority``、时间先后排在前面的那个为主
    （``_current_events`` 已按这个顺序排好；领办、显示用它）。

    群消息、邮件的几个事件（同一批消息的几张待审、技术失败）全部记进主事件的 ``members``，指纹把成员一起算进去：
    多了、少了一张待审，就是这件事有了新东西。这件事已有开着的值班台待办（说明里记着当时的成员）就接着用那张：
    重读后这批第一条换了号、12-08 以前一张待审一张的，都接在原来那张上，问过的话、所有者的回话不丢。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        groups.setdefault(_task_key(event), []).append(event)
    held = [(str(row["bizhub_todo_key"]), _identities(saved)) for row in opened
            if str(row["bizhub_todo_key"]).startswith(store.KEY_PREFIX)
            and (saved := store.stored_event(row)) and saved.get("event_kind") in store.MESSAGE_EVENT_KINDS]
    current: dict[str, dict[str, Any]] = {}
    for key, members in groups.items():
        event = members[0]
        if event.get("event_kind") in store.MESSAGE_EVENT_KINDS and not event.get("todo_key"):
            mine = set().union(*map(_identities, members))
            key = next((old for old, ids in held if ids & mine and old not in current), key)
            event = {**event, "members": [{field: item[field] for field in _MEMBER_FIELDS if field in item}
                                          for item in members],
                     "owner_todo_keys": sorted({todo for item in members for todo in item.get("owner_todo_keys") or ()})}
            if len(members) > 1:
                joined = "|".join(f"{item['event_key']}@{item.get('fingerprint')}" for item in members)
                event["fingerprint"] = f"{members[0].get('fingerprint')}+{hashlib.sha256(joined.encode()).hexdigest()[:16]}"
        current.setdefault(key, event)
    return current


_MEMBER_FIELDS = ("event_kind", "event_key", "object_id", "source_id", "subject", "status", "fingerprint", "occurred_at")


def _identities(event: dict[str, Any]) -> set[str]:
    """认“是不是同一件事”用的：它的每个成员事件和这批的每条消息。"""
    return ({str(item["event_key"]) for item in event.get("members") or [event]}
            | {f"wechat:{number}" for number in event.get("batch") or ()})


async def task_key_for_event(db: AsyncSession, event_key: str) -> tuple[str, dict[str, Any] | None]:
    """事项键 → 任务的待办编号（和当前的事件，没有就是 None）。"""
    events = await _current_events(db, get_runtime_registry())
    if any(event["event_key"] == event_key for event in events):
        for key, event in _by_task(events, await store.read_todos()).items():
            if event_key in _identities(event):
                return key, event
    rows = await store.read_todos([event_key])
    if rows and not event_key.startswith(store.KEY_PREFIX):
        return event_key, _event_for(rows[0])
    raise ValueError("这件事已经办完了，或者换了一回出现，请刷新后再说")


async def event_key_for_todo(db: AsyncSession, todo_name: str) -> str | None:
    """待办（某一份副本）→ 它对应的事项键：值班台自己的从待办说明里读，模块待办按当前这一回出现认。"""
    rows = await _todos_by_name({str(todo_name)})
    if not rows:
        return None
    key = str(rows[0]["bizhub_todo_key"])
    if key.startswith(store.KEY_PREFIX):
        return (store.stored_event(rows[0]) or {}).get("event_key")
    for event in await _current_events(db, get_runtime_registry()):
        if event.get("todo_key") == key or key in _owner_todo_keys(event):
            return event["event_key"]
    return key if await store.read_todos([key]) else None


async def event_members_for_todo(todo_name: str) -> list[str]:
    """值班台待办（一件事）记着的成员事项键：所有者在这件事上说的话，对这件事的每张待审都算数（#3902）。"""
    rows = await _todos_by_name({str(todo_name)})
    saved = store.stored_event(rows[0]) if rows and str(rows[0]["bizhub_todo_key"]).startswith(store.KEY_PREFIX) else None
    return sorted({str(item["event_key"]) for item in (saved or {}).get("members") or ()})


def _kind_label(event: dict[str, Any]) -> str:
    return {"wechat_review": "群消息待审", "mail_review": "邮件待审", "wechat_technical_failure": "群消息读坏了",
            "mail_technical_failure": "邮件读坏了"}.get(str(event.get("event_kind")), "值班事项")


def _item(event: dict[str, Any], task_key: str | None) -> dict[str, Any]:
    return {"key": task_key or store.duty_key(event), "description": store.event_description(event, _kind_label(event)),
            "status": "Open", "priority": "Medium"}


async def ensure_duty_todo(event: dict[str, Any], *, role: str | None = None, reopen: bool = True,
                           task_key: str | None = None) -> None:
    """值班台自己的待办建好（或重开、改派）给这个角色；默认值班台。模块自己的待办不归这里管。"""
    if event.get("todo_key"):
        raise ValueError("模块自己的待办不能改派")
    await store.apply([store.sync_action([_item(event, task_key)], role or store.duty_role(), reopen=reopen)])


# ----------------------------------------------------------------- 所有者的话

async def owner_words(db: AsyncSession, event_key: str, *, after: Any = None,
                      task: Task | None = None) -> list[dict[str, Any]]:
    """这件事所有者说过的话：待办下的“所有者”评论，加上 11-26 以前记在小库里的（只读）。

    小库里的旧话按事项键记。重读时可带上登记关联的旧答复供参考；当前领取和结案仍按具体事件。"""
    words = list(task.owner_words) if task is not None else []
    legacy = [word for key in await answer_case_event_keys(db, event_key)
              for word in await legacy_owner_words(db, key)]
    return _after(legacy + words, after)


def _kept_candidate(task: Task) -> bool:
    return task.lease() is not None


async def _hold_basis(db: AsyncSession, registry: Any, task: Task,
                      related_reply_id: str | None) -> dict[str, Any] | None:
    event = task.event
    ask = task.last_ask
    direct = await owner_words(db, event["event_key"], after=ask["at"] if ask else None, task=task)
    if direct:
        answer = await lookup_owner_words(db, direct[-1]["id"])
        return {"kind": "direct", "reply_id": answer["id"], "event_key": answer["event_key"],
                "owner_quote": answer["owner_quote"]} if answer else None
    if not related_reply_id or not (scope := await _hold_scope(db, registry, event)):
        return None
    answer = await lookup_owner_words(db, related_reply_id)
    if not answer or answer["event_key"] == event["event_key"]:
        return None
    _, _, source_id = str(answer["event_key"]).partition("wechat-review:")
    if not source_id.isdecimal():
        return None
    original = await _shelved_result(db, answer)
    if original is None:
        return None
    result, old_event, replies, original_key, words = original
    basis = result["meta"].get("hold_basis") or {}
    used_reply = (basis.get("kind") == "direct" and str(basis.get("reply_id")) == str(related_reply_id)
                  or str(related_reply_id) in {str(reply["id"]) for reply in replies})
    # 引用的那句之后所有者在那件事上又说过话（待办下的、小库里的），原搁置就不再算数。
    later = [str(word["id"]) for word in _after(await legacy_owner_words(db, answer["event_key"]) + words, answer["at"])]
    if result["meta"].get("outcome") != "shelved" or not used_reply or later:
        return None
    if old_event.get("object_id") != int(source_id) or scope != await _hold_scope(db, registry, old_event):
        return None
    message = await message_store.get_message(int(event["source_id"]))
    if message is None:
        return None
    # 所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”。
    # 对象（晶体、工序、规格、卡住的原因）一样就沿用原来的“先挂着”，不要求新旧原文逐字一样，
    # 也不因为后来群里又提到这块就作废；是不是同一件事由值班台对着原报和新报判断、写进结果。
    identifier = re.compile(rf"(?<![\w-]){re.escape(scope[0])}(?![\w-])", re.IGNORECASE)

    def lines(source: message_store.SourceMessage) -> list[str]:
        return ["".join(line.split()).casefold() for line in (source.content or "").splitlines()
                if identifier.search(line)]

    return {"kind": "related", "reply_id": answer["id"], "event_key": answer["event_key"],
            "owner_quote": answer["owner_quote"], "original_task_id": original_key,
            "source_message_id": message.id, "evidence": [*scope, *lines(message)]}


async def _shelved_result(db: AsyncSession, answer: dict[str, Any]):
    """那句回话所在那件事最后一次“先放着”的结果、当时的事件、当时挂上的回话和任务编号
    （值班台自己的待办；11-26 以前的从小库读）。"""
    event_key = str(answer["event_key"])
    key = await _todo_key_of_comment(answer.get("id"))
    rows = await store.read_todos([key], statuses=("Open", "Closed")) if key else []
    if rows:
        timeline = (await store.read_timelines(rows)).get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        if results:
            last = results[-1]
            asks = [item for item in timeline if item["tag"] == store.ASK and item["at"] <= last["at"]]
            replies = [item for item in timeline if item["tag"] == store.OWNER
                       and (not asks or item["at"] > asks[-1]["at"]) and item["at"] <= last["at"]]
            words = [item for item in timeline if item["tag"] == store.OWNER]
            return last, last["meta"].get("event") or _event_for(rows[0]), replies, key, words
    legacy = await _legacy_shelved_result(db, event_key)
    return (*legacy[:3], f"workflow-run:{legacy[3]}", []) if legacy else None


async def _todo_key_of_comment(comment_id: Any) -> str | None:
    """回话评论挂在哪条待办（编号）下；11-26 以前的数字编号不在待办上，是 None。"""
    raw = str(comment_id or "")
    if not raw or raw.isdigit():
        return None
    rows = await store._list("Comment", fields=["reference_name"],
                             filters=[["name", "=", raw], ["reference_doctype", "=", "ToDo"]], order_by="creation asc")
    todos = await _todos_by_name({str(rows[0]["reference_name"])}) if rows else []
    return str(todos[0]["bizhub_todo_key"]) if todos else None


async def _legacy_shelved_result(db: AsyncSession, event_key: str):
    found = await task_store().list_tasks(db, workflow_id=LEGACY_WORKFLOW_ID, actor_ref=LEGACY_ACTOR_REF,
                                          scope=_legacy_scope(), statuses=("success",),
                                          trigger_prefix=f"{event_key}#", order_by="name desc", limit=1)
    if not found:
        return None
    run, state = found[0]
    checkpoint = state["checkpoint"]
    result = checkpoint.get("result") or {}
    return {"meta": result}, checkpoint["event"], list(checkpoint.get("owner_replies") or []), int(run.id)


# 运单、采购单这类长编号（可带两位字母前缀）；只拿来认“说的是不是同一批货”。
_IDENTIFIER_RE = re.compile(r"(?<![0-9A-Z])(?:[A-Z]{2})?\d{9,15}(?![0-9A-Z])")
# 来源编号相差这么多以内、同一类同一处来的，算同一批图。
_ADJACENT_SOURCES = 5
_RELATED_LIMIT = 10


def _source_number(event: dict[str, Any]) -> int | None:
    try:
        return int(event.get("source_id"))
    except (TypeError, ValueError):
        return None


async def _related(db: AsyncSession, registry: Any, event: dict[str, Any], events: list[dict[str, Any]],
                   tasks: dict[str, Task]) -> list[dict[str, Any]]:
    """和这件事相关的其他未办事项（同一编号，或同处来的相邻来源）及所有者在那些事项上说过的话。"""
    expressions = {kind: expression for source in _sources(registry)
                   for kind, expression in (source.get("match_text") or {}).items()}

    async def identifiers(item: dict[str, Any]) -> set[str]:
        expression = expressions.get(str(item.get("event_kind")))
        value = await _read_requested(db, expression, item) if expression else item.get("subject")
        if not expression and item.get("todo_key") and (task := tasks.get(item["todo_key"])):
            value = " ".join([str(value or ""), *(store.plain(row.get("description")) for row in task.rows)])
        return set(_IDENTIFIER_RE.findall(str(value or "").upper()))

    mine, number = await identifiers(event), _source_number(event)
    hold_scope = await _hold_scope(db, registry, event)
    related = []
    for other in events:
        if other["event_key"] in _identities(event):
            continue  # 同一件事的成员（同一批的别的待审）已在 event.members 里
        shared = sorted(mine & await identifiers(other))
        other_number = _source_number(other)
        adjacent = (other["event_kind"] == event["event_kind"] and other["scope"] == event["scope"]
                    and number is not None and other_number is not None
                    and abs(other_number - number) <= _ADJACENT_SOURCES)
        same_hold_scope = bool(hold_scope and await _hold_scope(db, registry, other) == hold_scope)
        if not shared and not adjacent and not same_hold_scope:
            continue
        related.append({"event": other, "shared_identifiers": shared[:5], "adjacent_source": adjacent,
                        "same_hold_scope": same_hold_scope,
                        "case_refs": _case_refs(registry, other),
                        "owner_words": await owner_words(db, other["event_key"], task=tasks.get(_task_key(other)))})
        if len(related) >= _RELATED_LIMIT:
            break
    return related


# 待审单之后同群已记账的同类单据（所有者 12-08 验收发现）：上午问所有者“这几件货是哪几个编号”，
# 同群下一条消息把编号发全了，读单逐件记了销售；可这道题挂在前一条消息的待审单上，值班台问过就只等所有者回话，
# 后面的入账没有任何一路回头重核，题目一直挂在“要你处理”里。同一批话分几条发、先缺后补很常见，不只这一家。
# 这里只列事实（同群、在这条之后、同一类单据、已入账且回读核过），这道题是不是已被它办掉由值班台对着正式记录判断，
# 代码不按名称、关键词替它下结论（所有者 12-04：防线和猜测分开）。
# 回看时长与读单“同群前文”一致：之后这么久里读的消息都把这条当前文看过，更晚的不算同一批话。
# 群消息时间是北京时间、不带时区，终点不能拿 UTC 当前时刻去截（12-08 上线回读：终点比起点早，一直查不到）。
LATER_RECORDED_WINDOW = timedelta(hours=36)
_LATER_RECORDED_LIMIT = 10
LATER_RECORDED_HINT = (
    "这条之后同群已入账了同类单据（later_recorded 里的消息）。先看那几条的原图原文和入账的正式单据，"
    "核这道题是不是已被它们办掉（缺的资料后来补齐了、同一件业务已经记了）：办掉了就按“同一来源已经正式入过账”结掉，"
    "agent_continue_answered_review 的 answer_id 写 source-evidence:<那条消息号>、resolution.disposition=ignore_source、"
    "answer_text 写已入账的单号，再 finish；没办掉或只办了一部分，照原规矩办（仍等回答就 note release=true 写清为什么）。"
)


async def _later_recorded(
    events: list[dict[str, Any]],
    *,
    seen_by_event: dict[str, set[int]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """每件群消息待审：之后同群已入账（写入决定已执行且回读核过）的同类单据，按事件编号给。

    先按来源消息号去重并排除已见，再限制本批最多 ``_LATER_RECORDED_LIMIT`` 条（#3886），
    防止前面已看过的 10 条入账把 36 小时窗口内后续补齐资料的新入账挡在视野外。"""
    wanted = [event for event in events if event.get("event_kind") == "wechat_review"
              and event.get("source_id") and event.get("subject") and event.get("scope")]
    if not wanted:
        return {}
    messages = await message_store.get_messages({int(event["source_id"]) for event in wanted})
    later_ids: dict[str, list[int]] = {}
    for event in wanted:
        message = messages.get(int(event["source_id"]))
        start = message.wechat_timestamp if message is not None else None
        if start is None:
            continue
        rows = await message_store.list_messages(
            groups=[message.group_name], since=start, until=start + LATER_RECORDED_WINDOW,
            limit=500, with_content=False)
        later_ids[event["event_key"]] = [row.id for row in rows if row.id != message.id and (
            row.wechat_timestamp is None or row.wechat_timestamp > start or row.id > message.id)]
    candidates = sorted({source for ids in later_ids.values() for source in ids})
    if not candidates:
        return {}
    try:
        decisions = await read_decision_store.list_decisions(
            source_kind="wechat", source_ids=candidates, action="write", state="consumed",
            record_types=sorted({str(event["subject"]) for event in wanted}), blobs=("decision_json",))
    except read_decision_store.ReadDecisionStoreUnavailable:
        return {}  # 读单决定这一轮读不到：只是少一条重核线索，下一轮再看，不挡领活。
    found: dict[str, list[dict[str, Any]]] = {}
    for event in wanted:
        event_key = event["event_key"]
        ids = set(later_ids.get(event_key) or ())
        seen = (seen_by_event or {}).get(event_key) or set()
        by_message: dict[int, dict[str, Any]] = {}
        for decision in decisions:
            if decision.record_type != event["subject"] or not str(decision.source_id or "").isdecimal():
                continue
            msg_id = int(decision.source_id)
            if msg_id not in ids or msg_id in seen or msg_id in by_message:
                continue
            try:
                readback = (json.loads(decision.decision_json or "{}") or {}).get("readback") or {}
            except (TypeError, ValueError):
                readback = {}
            if readback.get("verified") is not True:
                continue
            by_message[msg_id] = {
                "message_id": msg_id, "record_type": decision.record_type,
                "decision_id": decision.decision_id,
                "recorded_at": str(decision.consumed_at or decision.updated_at or ""),
            }
        if by_message:
            found[event_key] = [by_message[msg_id] for msg_id in sorted(by_message)[:_LATER_RECORDED_LIMIT]]
    return found


# 读到哪儿再判：一批消息出了待审，比这批最后一条早的消息（任何群）还在读，就先等它读完再交值班台（不问人、不报异常）。
# 为什么：每个群各读各的（生产群静默 3 分钟、交易群 10 分钟），读得快的群先读完就去查账，查不到就问“账上还没有”
# （例如生产群领料先出待审、值班台立刻问人，而交易群更早发的退货几分钟后才读完入账）。
# 等它读完再领，值班台领到时看的就是已入账的正式账，按现在的账判（要重读就照常让员工带提示重做），不另设自动重读。
# 做法照告警系统的成熟写法（Prometheus Alertmanager 的 inhibit_rules：另一条还在报时先压住这条），不自创判断。
# 收到 20 分钟还没读完的由健康巡检报“群消息没读完”（同一个 20 分钟，见 operations 的读单超时），不再等它。
READ_WAIT = timedelta(minutes=20)
_STILL_READING = QUEUED_WECHAT_SOURCE_STATUSES - {"pending_review", "failed", "semantic_quarantined"}


def _reviews_of(event: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in event.get("members") or [event] if item.get("event_kind") == "wechat_review"]


async def _batch_messages(events: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """每件有待审的群消息事件：这批的消息（按事件编号给）。"""
    wanted = {event["event_key"]: [int(number) for number in event.get("batch") or [event.get("source_id")]
                                   if str(number or "").isdecimal()] for event in events if _reviews_of(event)}
    found = await message_store.get_messages({number for ids in wanted.values() for number in ids})
    return {key: [found[number] for number in ids if number in found] for key, ids in wanted.items() if ids}


def _last_at(messages: list[Any]) -> datetime | None:
    return max(filter(None, (item.occurred_at for item in messages)), default=None)


async def _reading_before(events: list[dict[str, Any]]) -> dict[str, list[int]]:
    """每件有待审的群消息事件：比这批最后一条早、近 20 分钟收到、还在读的消息号（任何群）。"""
    batches = await _batch_messages(events)
    reading = await message_store.list_messages(states=_STILL_READING, since=business_time(utc_now() - READ_WAIT),
                                                limit=500, with_content=False) if batches else []
    found = {key: sorted(item.id for item in reading if (last := _last_at(messages)) and item.occurred_at
                         and item.occurred_at <= last and item.id not in {message.id for message in messages})
             for key, messages in batches.items()}
    return {key: ids for key, ids in found.items() if ids}


def _later_seen(task: Task) -> set[int]:
    """值班台领这件时已经看过的“之后同群已入账”的消息（记在每次“开始办”上）。"""
    return {int(value) for item in task._of(store.CLAIM)
            for value in item["meta"].get("later_recorded") or () if str(value).isdecimal()}


def _case_refs(registry: Any, event: dict[str, Any]) -> list[dict[str, Any]]:
    """去哪里读案情：登记的案情事实 + 它要的编号。只给引用，不抄内容。"""
    if event.get("direct_todo"):
        return []
    if event.get("item_key") or event.get("round_item_keys"):
        # 事项待办：同一件里合进来的几条待办（同一原因挂在同一张单据上）各给一条案情引用。
        # 邮件待审也带待办编号但没有事项编号，走下面登记的案情事实。
        return [{"tool": "platform_query_fact", "fact_id": "company_work_items", "params": {"item_key": item_key}}
                for item_key in event.get("round_item_keys") or [event["item_key"]]]
    route = registry.duty_desk_answer_routes().get(str(event["event_kind"])) or {}
    fact_id = route.get("case_fact")
    if not fact_id:
        return []
    fact = next((item for item in registry.business_facts() if item.get("fact_id") == fact_id), {})
    ids = {"review_id": event.get("object_id"), "message_id": event.get("source_id")}
    required = (fact.get("params") or {}).get("required") or []
    return [{"tool": "platform_query_fact", "fact_id": fact_id,
             "params": {name: ids[name] for name in required if name in ids}}]


async def _rereading(db: AsyncSession, event: dict[str, Any]) -> bool:
    """这件的来源消息（含同一件里的整批）还在员工的读单队列里（重做没读完）。"""
    if event.get("event_kind") not in _RERUN_KINDS or not event.get("source_id"):
        return False
    if event["event_kind"] in _MAIL_KINDS:
        return await mail_rereading(db, message_id=int(event["source_id"]))
    ids = {int(event["source_id"]), *(int(number) for number in event.get("batch") or ())}
    return any(message.parse_status == "agent_pending" for message in (await message_store.get_messages(ids)).values())


def _auto_rerun_hint(task: Task) -> str:
    """沿用值班台上一次给员工的提示；没有就用交开发时写清的依据。"""
    for note in reversed(task.notes):
        note_text = str(note.get("text") or "")
        if note_text.startswith(("已让员工带提示重做待审单", "已让员工带提示重读邮件")) and "：" in note_text:
            return note_text.split("：", 1)[1].strip()[:REVIEW_HINT_LIMIT]
    result = task.last_result
    basis = str(result["meta"].get("summary") or "").strip() if result else ""
    return ("对应的程序问题已修好上线，请按原来源重做；值班台之前的核对：" + basis)[:REVIEW_HINT_LIMIT] if basis else (
        "对应的程序问题已修好上线，请按原来源重做。")


async def _latest_read(db: AsyncSession, message_id: int, kind: str = "wechat"):
    """这条来源最近一次被读单的那一窗（读单批次）；``kind`` 是来源引用的前缀（wechat / mail）。"""
    return await source_cluster_store.latest_cluster_for_source(f"{kind}:{int(message_id)}", blobs=())


async def _requeue_quarantined_source(
    db: AsyncSession, message_id: int, *, hint: str | None = None,
) -> dict[str, Any]:
    """被隔离的来源：交给它最近所在那一窗的员工，走技术补救重排（只重排还停在技术失败的成员）。"""
    from backend.modules.platform.agent_runtime.public import (
        binding_for_agent, requeue_business_agent_semantic_cluster,
    )

    message = await message_store.get_message(message_id)
    if message is None or message.parse_status != "semantic_quarantined":
        raise ValueError("source is no longer quarantined")
    cluster = await _latest_read(db, message_id)
    binding = binding_for_agent(str(cluster.agent_name or "")) if cluster is not None else None
    if binding is None:
        raise ValueError("source has no persisted cluster or semantic agent to rerun")
    return await requeue_business_agent_semantic_cluster(
        db=db, cluster_row_id=int(cluster.id), adapter=binding.adapter, actor=ACTOR_REF,
        reason="duty_board_hinted_technical_recovery" if hint else "duty_board_fixed_technical_recovery",
        force_new_execution=True, hint=hint,
    )


async def _auto_rerun(db: AsyncSession, task: Task) -> bool:
    """挂的开发议题修好上线后，领任务时替值班排一次重做；排上了返回 True（这件先不交出去），排不上就照常交值班台。"""
    event, version, mark = task.event, semantic_runtime_code_version(), task.fix_mark
    what, why = f"来源 {event.get('source_id')}", _fix_text(mark)
    # 识别做法和提示都没变时，读单记录自己沿用上次的识别结果（不再调模型），只把负责方预览在新版上重跑一遍。
    try:
        if event["event_kind"] in _MAIL_KINDS:
            what, hint = f"邮件 {int(event['source_id'])}", _auto_rerun_hint(task)
            await requeue_mail_with_hint(db, message_id=int(event["source_id"]), hint=hint, actor=ACTOR_REF)
            note, requeued = f"{why}：领任务时已自动让员工重读{what}，读完再交值班台：{hint}", True
        elif event["event_kind"] == "wechat_technical_failure":
            what = f"来源消息 {int(event['source_id'])} 所在的那一窗"
            await _requeue_quarantined_source(db, int(event["source_id"]))
            note, requeued = (f"{why}：领任务时已自动让员工重排{what}（只重排还停在技术失败的来源；"
                              "同一来源重交认回已入账的原单，不另记），读完再交值班台"), True
        else:
            what, hint = f"待审单 {int(event['object_id'])}", _auto_rerun_hint(task)
            await requeue_review_with_hint(db=db, review_id=int(event["object_id"]), hint=hint, actor=ACTOR_REF)
            note, requeued = f"{why}：领任务时已自动让员工重做{what}，读完再交值班台：{hint}", True
    except ValueError as exc:
        note, requeued = f"{why}，自动重做{what}没排上（{exc}），直接交值班台办", False
    await db.commit()
    await store.add_comment(task.comment_target(), store.RERUN, note[:2000], version=version,
                            **({"fixed": mark["meta"]["id"]} if mark else {}))
    return requeued


# ----------------------------------------------------------------- 领活

def _fix_rerun(task: Task) -> bool:
    """挂的开发议题修好上线了、还没按它重看过，且这件能自动重读：领的时候先替值班台排一次重做。"""
    return task.fix_mark is not None and _needs_rerun(task)


async def _dev_relook(db: AsyncSession, task: Task, before: dict[str, Any]) -> str | None:
    """交开发的件什么时候再看一次，只在这一处判断：返回 "look"（交回值班台）、"rerun"（先自动重做，读完再交回）或 None。

    只认两种触发（所有者 12-08 批 #3902：发了新版不重跑，12-05 至 12-08 重跑 67 次几乎全白跑）：
    1. 来了新证据：换了事件、来源指纹变了，或先放着的那件被拿出来过；
    2. 挂的开发议题修好上线（_fix_mark）：能重读的先重做一遍，重做读完再交回值班台；不能重读的直接交回。
       “重做读完”认最后结果之后有重做、来源已不在读（12-09 20875：修好后重读就地改了原待审，指纹没变，
       以前这件一直不再交出去）。值班台交了新结果以后重做就在结果之前，不会反复交回。
    来源还在读的一律等回读（同批任一待办已把来源排上）。12-09 所有者追问“同样的苗头为啥不一起修”：
    原来这三种在领活里各写一段、关掉后重开的又另判一次且只认技术失败，现在都走这里和 _fix_rerun。"""
    if _changed(before, task.event) or task.reopened_after_result:
        return "look"
    result = task.last_result
    if task.fix_mark is None and not (result and _after(task._of(store.RERUN), result["at"])):
        return None
    if await _rereading(db, task.event):
        return None
    return "rerun" if _fix_rerun(task) else "look"


def _needs_rerun(task: Task) -> bool:
    """修好上线后能自动重做（重读来源）的件；别的交回值班台看。"""
    event = task.event
    # 所有者答过话的邮件不再自动重读：邮件重读一次就是新一轮待审，会又交回值班台、一直绕。
    if event.get("event_kind") in _MAIL_KINDS and task.owner_words:
        return False
    return event.get("event_kind") in _RERUN_KINDS and bool(event.get("object_id"))


async def _plan(db: AsyncSession, registry: Any) -> dict[str, Any]:
    """这一轮能领哪些（只读，不写）：所有者已回话的在前，然后是新事和其他能领的；外加要收尾、要重开、要补办的。"""
    source_errors = []
    events = await _current_events(db, registry, source_errors=source_errors)
    tasks, copies, timelines, current = await _board(events)
    answered, fresh, other, stale, reopen, restore, repair = [], [], [], [], [], [], []
    active_event_keys = {key for event in current.values() for key in _identities(event)}
    current_mail = {event["source_id"] for event in current.values() if event["event_kind"] == "mail_review"}
    # 在等所有者回话的群消息待审：之后同群又入账了同类单据、值班台还没看过的，交回值班台重核（见 _later_recorded）。
    waiting_later = [(current[key], _later_seen(task)) for key, task in tasks.items()
                     if key in current and task.awaiting_owner]
    later = await _later_recorded(
        [event for event, _ in waiting_later],
        seen_by_event={event["event_key"]: seen for event, seen in waiting_later},
    )
    # 有待审的群消息事件：比这批早的消息还在读就先等（见 _reading_before）。
    reading = await _reading_before([event for event in current.values() if _reviews_of(event)])

    for key, task in tasks.items():
        if source_errors and (task.native or task.event.get("todo_key")) and key not in current:
            continue  # 未读到来源的待办留到下一轮，不能拿旧状态领取或关闭。
        if (task.native and key not in current and task.event.get("owner_reply_only")
                and not task.instructed and task.fix_mark is None):
            continue  # 没有登记来源的原生待办，仍可由所有者留言交办，或在交开发修好上线后按 fixed 标记重看一次。
        held = _kept_candidate(task)
        if not task.native and key not in current:
            if task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS and task.event["event_key"] in active_event_keys:
                repair.append((task, "close", "同一事件已有独立待办，旧副本归档"))
                continue
            technical = task.event.get("event_kind") == "wechat_technical_failure"
            if held and not technical:
                continue
            state = await _source_state(db, registry, task.event) if task.event.get("event_kind") else "retired"
            if state not in ("active", "unknown"):
                stale.append((task, "来源已退役（不再登记）" if state == "retired" else "来源已正式关闭", state))
                continue
            if task.event.get("event_kind") == "mail_review" and task.event["source_id"] in current_mail:
                continue  # 仍开着的较早审核单等当前一轮办完再领。
            if technical:
                continue  # 退出隔离清单后，在读的只等回读，离队的直接收尾，不受旧租约阻挡。
        if held:
            continue
        if key in current:
            task.event = {**task.event, **current[key]}
        # 所有者答过的要能办掉（所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”）：
        # 不管这件是挂着的、交过结果的还是在等回答，只要来了所有者还没被看过的新回话，就排到最前面领。
        # 判断只在这一处，下面各分支不再各查一遍。
        if task.new_replies:
            answered.append((task, task.new_replies))
            continue
        if task.stalled_claim:
            continue
        result = task.last_result
        outcome = result["meta"].get("outcome") if result is not None else None
        # 交开发的件等修好后续办，不能让被动扫描提前结案。
        if task.native and task.event.get("owner_resolves_todo") and not task.watched and outcome != "dev":
            if await _source_state(db, registry, task.event) == "resolved":
                repair.append((task, "close", "已回读原单确认满足办结条件"))
                continue
        if task.watched and not task.instructed:
            review_at = _utc_instant(((task.last_result or {}).get("meta") or {}).get("follow_up_at"))
            # 复核时刻是带时区的（_utc_instant），任务板的钟 utc_now() 不带时区：换成同一种再比，不然一比就报错、整个任务板领不出件。
            if review_at and review_at <= _utc_instant(utc_now()) and not task.reopened_after_result:
                restore.append(task)
            elif not task.native and await _shelve_changed(db, registry, task, current.get(key)):
                restore.append(task)
            continue
        # 仅在所有者回复后才领的关注待办，若此前已因所有者回复领办并交开发，
        # 开发修好后写入 fixed 标记（task.fix_mark 非空）时放行进入 _dev_relook 重看一次，
        # 领办后 _fix_mark 失效不会重复领，也不影响未回复关注的跳过规矩（12-08 规矩 #3902）。
        if task.event.get("owner_reply_only") and not task.instructed and task.fix_mark is None:
            continue
        if task.event["event_key"] in reading:
            continue  # 比这批早的消息还在读：读完再看，不领、不问
        if result is not None and not task.awaiting_owner and not task.instructed:
            if outcome == "watch" and not task.watched:
                other.append((task, None))  # 值班台转的关注又被所有者转回异常：照新事办
                continue
            if outcome == "dev":
                if relook := await _dev_relook(db, task, task.result_event(result)):
                    other.append((task, "rerun" if relook == "rerun" else None))
                continue
            if _changed(task.result_event(result), task.event) or task.reopened_after_result:
                other.append((task, None))  # 交过结果以后又出了一回：照新事办
                continue
            if (not task.native or task.event.get("owner_resolves_todo")) and outcome in ("done", "not_needed"):
                if task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
                    other.append((task, None))  # 旧结果不能关仍在当前待办来源里的这件。
                    continue
                repair.append((task, "close", str(result["meta"].get("summary") or "已办完")))
            elif (not task.native or task.event.get("owner_resolves_todo")) and outcome == "shelved":
                quote = ((result["meta"].get("hold_basis") or {}).get("owner_quote") or "先放着")[:500]
                repair.append((task, "watch", quote))
            continue  # 这一次出现已经交过结果：不再领
        if task.awaiting_owner:
            # 所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”。
            # 等回答的一律等所有者回话，发了新版也不重读（所有者 12-08，#3902）；只有来了新证据才交回值班台重核：
            # 来源指纹变了（重读出了新结果），或同群后来又入账了同类单据。
            if (not task.native and _changed(store.stored_event(task.rows[0]) or {}, task.event)
                    and not await _rereading(db, task.event)):
                other.append((task, None))
            elif later.get(task.event["event_key"]):
                other.append((task, None))
            continue
        if await _rereading(db, task.event):
            # 来源还在读（不论是值班台带提示重做、技术重试还是命令行重排的）：等回读。原来只认技术重试留的记号，
            # 带提示重做记的是备注，刚排完下一轮又派出去撞车（#4179，12-14 8526）。
            continue
        if not task.timeline:
            fresh.append(task)  # 还没人碰过的（新建的值班台待办、模块待办）
            continue
        other.append((task, None))
    for key, event in current.items():
        if key in tasks:
            continue
        if event.get("todo_key"):
            continue  # 模块待办这一轮没读到开着的副本：不替它建，下一轮再看
        history = copies.get(key, [])
        pending = Task(key, event, [], _task_timeline(key, event, timelines, copies))
        if pending.new_replies:
            answered.append((pending, pending.new_replies))
            continue
        if not history:
            if event["event_key"] not in reading:  # 比这批早的消息还在读：读完再建这件
                fresh.append(event)
            continue
        # 值班台自己的待办已经关了、来源又开着：换了事件或来源指纹变了就照新事重开；群消息、邮件的来源还开着也重开，
        # 挂的议题修好上线、能重读的先自动重做（和开着的件同一条规则，见 _fix_rerun）。比的是最后一个结果记下的事件。
        timeline = timelines.get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        latest = max(history, key=lambda row: str(row.get("modified") or ""))
        before = (results[-1]["meta"].get("event") if results else None) or store.stored_event(latest) or {}
        if _changed(before, event):
            reopen.append((event, None))
        elif event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
            reopen.append((event, "rerun" if _fix_rerun(pending) else None))
    return {"source_errors": source_errors, "events": events, "tasks": tasks, "copies": copies, "answered": answered, "fresh": fresh, "other": other,
            "stale": stale, "reopen": reopen, "restore": restore, "repair": repair, "later": later}


async def _shelve_changed(db: AsyncSession, registry: Any, task: Task, event: dict[str, Any] | None) -> bool:
    """先放着的那件：来源指纹变了，或者引用的原搁置答复不成立了，就重新出现。"""
    if event is None:
        return False
    result = task.last_result
    if _changed(store.stored_event(task.rows[0]) or {}, event):
        return True
    basis = (result["meta"].get("hold_basis") if result else None) or {}
    if basis.get("kind") != "related":
        return False
    probe = Task(task.key, {**task.event, **event}, task.rows, task.timeline)
    return await _hold_basis(db, registry, probe, basis.get("reply_id")) != basis


def _changed(stored: dict[str, Any], event: dict[str, Any]) -> bool:
    """同一件事又出了一回：换了一个事件（同一封邮件从待审变成读坏了、同一条群消息换了一张待审单），或来源指纹变了。"""
    return (str(stored.get("event_key")) != str(event.get("event_key"))
            or str(stored.get("fingerprint")) != str(event.get("fingerprint")))


async def _preview_every_packet(db: AsyncSession, registry: Any) -> dict[str, Any]:
    plan = await _plan(db, registry)
    targets = [*_candidates(plan), *(("paused", task, None) for task in plan["tasks"].values() if task.stalled_claim)]
    failed = []
    for kind, target, _extra in targets:
        task = target if isinstance(target, Task) else Task(_task_key(target), target, [], [])
        try:
            await _packet(db, registry, task, claim_token=None, events=plan["events"], tasks=plan["tasks"],
                          later_recorded=plan["later"].get(task.event.get("event_key")))
        except Exception as exc:  # noqa: BLE001 - 逐件报出，不因一件出错漏看后面的
            failed.append({"task_id": task.key, "event_kind": task.event.get("event_kind"), "candidate": kind,
                           "error": f"{type(exc).__name__}: {exc}"[:300]})
    return {"status": "failed" if failed else "ok", "checked": len(targets), "failed": failed,
            "open_events": len(plan["events"]),
            **({"source_errors": plan["source_errors"]} if plan["source_errors"] else {})}


def _candidates(plan: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    """（种类, 对象, 附加）按领的先后：已回话的、新事、重开的、其他未主动放下的、主动放下的（按放下时间升序，跳过 10 分钟实时对话租约）。"""
    unreleased = [(task, mode) for task, mode in plan["other"] if task.voluntary_release_at is None]
    released = sorted(
        ((task, mode) for task, mode in plan["other"] if task.voluntary_release_at is not None),
        key=lambda pair: pair[0].voluntary_release_at or datetime.min.replace(tzinfo=timezone.utc),
    )
    raw = ([("answered", task, replies) for task, replies in plan["answered"]]
           + [("fresh", event, None) for event in plan["fresh"]]
           + [("reopen", event, mode) for event, mode in plan["reopen"]]
           + [("other", task, mode) for task, mode in unreleased]
           + [("other", task, mode) for task, mode in released])
    return [
        entry for entry in raw
        if not (isinstance(entry[1], Task) and entry[1].interactive_chat_lease() is not None)
    ]


async def _close_stale(db: AsyncSession, plan: dict[str, Any]) -> None:
    """收掉正式关闭的来源，或补办之前已记录的结果。"""
    for task, reason, state in plan["stale"]:
        summary = f"{reason}，任务板自动收尾"
        try:
            await store.add_comment(task.comment_target(), store.RESULT, summary, outcome="not_needed",
                                    summary=summary, source_state=state, code_version=semantic_runtime_code_version(),
                                    event=store.event_snapshot(task.event))
            await _resolve_task(task, "close", summary)
        except store.DutyStoreUnavailable:
            continue  # 这件刚变过：下一轮再收
    for task in plan["restore"]:
        try:
            await store.apply([store.resolve_action(task.key, task.rows, "restore", "")])
            note = ("到了约定复核时间，重新核对群消息和运单"
                    if ((task.last_result or {}).get("meta") or {}).get("follow_up_at") else "先放着的依据变了，重新拿出来办")
            await store.add_comment(task.comment_target(), store.RELEASE, note, reopened=True)
        except store.DutyStoreUnavailable:
            continue
    for task, outcome, note in plan["repair"]:
        # 结果记上了、待办却没关上（或没挂上关注）：补办，不让它一直开着没人领。
        try:
            await _resolve_task(task, outcome, note)
        except store.DutyStoreUnavailable:
            continue


async def _resolve_task(task: Task, outcome: str, note: str) -> None:
    await store.apply([store.resolve_action(task.key, task.rows, outcome, note)])


# 交给值班台模型的时刻栏：任务板内部一律世界时（和租约同一个钟），交出去前换成北京时间带时区。
# 为什么：模型照抄世界时写进进展和问所有者的话，所有者看到“03:09（世界时）”还得自己加 8 小时（12-08 真人验收）。
_MODEL_TIME_KEYS = frozenset({"at", "occurred_at", "answered_at", "floor_at", "follow_up_at"})


def _business_times(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (_local_instant(item) if key in _MODEL_TIME_KEYS else _business_times(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_business_times(item) for item in value]
    return value


def _local_instant(value: Any) -> Any:
    if not isinstance(value, (str, datetime)) or not value:
        return value
    instant = _utc_instant(value)
    return instant.astimezone(ZoneInfo(settings.business_timezone)).isoformat() if instant else value


async def _packet(db: AsyncSession, registry: Any, task: Task, *, claim_token: str | None,
                  events: list[dict[str, Any]], tasks: dict[str, Task],
                  later_recorded: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return _business_times(await _raw_packet(
        db, registry, task, claim_token=claim_token, events=events, tasks=tasks, later_recorded=later_recorded))


async def _raw_packet(db: AsyncSession, registry: Any, task: Task, *, claim_token: str | None,
                      events: list[dict[str, Any]], tasks: dict[str, Task],
                      later_recorded: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    event = task.event
    event_key = event.get("event_key")
    later = (later_recorded if later_recorded is not None else
             (await _later_recorded([event], seen_by_event={event_key: _later_seen(task)})).get(event_key))
    return {
        "task_id": task.key, "claim_token": claim_token, "lease_seconds": LEASE_SECONDS,
        "event": event, "source_state": await _source_state(db, registry, event),
        # 一件事里每张待审、每条技术失败各给一条案情引用（成员在 event.members 里）。
        "case_refs": list({json.dumps(ref, sort_keys=True, default=str): ref for item in event.get("members") or [event]
                           for ref in _case_refs(registry, {**event, **item})}.values()),
        "owner_words": await owner_words(db, event["event_key"], task=task),
        "related": await _related(db, registry, event, events, tasks),
        # 这条之后同群已入账的同类单据：先按正式记录核这道题是不是已被它办掉（见 _later_recorded）。
        **({"later_recorded": later, "later_recorded_hint": LATER_RECORDED_HINT} if later else {}),
        "notes": task.notes, "questions": task.questions, "owner_replies": task.owner_replies,
        "earlier_task": await _earlier_task(db, event),
        # 只在真领到时读（预览和上线逐件组装不读，免得每两分钟多扫一遍评论）。
        **({"open_dev_handoffs": await _open_dev_handoffs(exclude=task.key)} if claim_token else {}),
    }


async def _open_dev_handoffs(*, exclude: str = "") -> list[dict[str, Any]]:
    """近几天最后一次结果仍是交开发的件（每件取最近那次结论），供交开发时用 ``same_as`` 点名同一个程序问题。"""
    comments = await store.read_result_comments(since=utc_now() - DEV_HANDOFF_LOOKBACK)
    keys = {str(row["name"]): str(row.get("bizhub_todo_key") or "")
            for row in await _todos_by_name({item["todo"] for item in comments})}
    seen: set[str] = set()
    items = []
    for comment in comments:  # 最新的在前：每件只认最近一次结果
        key = keys.get(comment["todo"]) or ""
        if not key or key in seen:
            continue
        seen.add(key)
        meta = comment["meta"]
        if key == exclude or meta.get("outcome") != "dev":
            continue
        event = meta.get("event") or {}
        items.append({"task_id": key, "at": comment["at"], "dev_level": meta.get("dev_level") or "generic",
                      "event_kind": event.get("event_kind"),
                      "summary": str(meta.get("summary") or "")[:DEV_HANDOFF_SUMMARY_LIMIT]})
    return items


async def _earlier_task(db: AsyncSession, event: dict[str, Any]) -> dict[str, Any] | None:
    """11-26 切换时还开着的旧任务（小库里，只读）：同一件事上问过的话、所有者回的话、记过的进度和交开发的依据，
    交给值班台接着办，不重新问一遍。只接切换时在办的那一批，不搬历史。"""
    keys = {str(event.get("event_key") or "")} - {""}
    if event.get("event_kind") not in store.MESSAGE_EVENT_KINDS:
        keys.add(str(event.get("incident_key") or ""))
        keys.discard("")
    rows = await task_store().list_tasks(db, workflow_id=LEGACY_WORKFLOW_ID, actor_ref=LEGACY_ACTOR_REF,
                                         scope=_legacy_scope(), statuses=("queued", "running", "abandoned", "blocked"),
                                         order_by="name desc", limit=200)
    for run, state in rows:
        checkpoint = state["checkpoint"]
        old = checkpoint.get("event") or {}
        if not keys & {str(old.get("event_key") or ""), str(old.get("incident_key") or "")}:
            continue
        result = checkpoint.get("result") or {}
        return {"task": f"workflow-run:{int(run.id)}", "status": run.status, "event_key": old.get("event_key"),
                "questions": checkpoint.get("questions") or [], "owner_replies": checkpoint.get("owner_replies") or [],
                "notes": (checkpoint.get("notes") or [])[-10:],
                "result": {key: result.get(key) for key in ("outcome", "summary", "at") if result.get(key)} or None}
    return None


async def _reload(key: str, event: dict[str, Any]) -> Task:
    """重读一件：开着的副本是任务本身，评论连同已关副本下的一起读（改派过的，问和答记在不同副本下）。"""
    rows = await store.read_todos([key, *_owner_todo_keys(event)], statuses=("Open", "Closed"))
    opened = [row for row in rows if row["status"] == "Open" and row["bizhub_todo_key"] == key]
    if not opened:
        raise ValueError("这件任务的待办已关，请重新领")
    copies: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        copies.setdefault(str(row["bizhub_todo_key"]), []).append(row)
    timeline = _task_timeline(key, event, await store.read_timelines(rows), copies)
    return Task(key, event, opened, timeline)


async def next_task(db: AsyncSession, *, preview: bool = False, preview_all: bool = False) -> dict[str, Any]:
    """领下一件（带租约）；``preview`` 只看会领到哪件，不写任何东西。
    ``preview_all`` 给上线合成检查用：能领的和已暂停重领的每一件都按领取时的样子组装一遍，只报哪件组装出错，不写任何东西。"""
    registry = get_runtime_registry()
    if preview_all:
        return await _preview_every_packet(db, registry)
    if preview:
        plan = await _plan(db, registry)
        partial = {"source_errors": plan["source_errors"]} if plan["source_errors"] else {}
        candidates = _candidates(plan)
        if not candidates:
            # 空板仍可能有旧待办要收尾，预览只提示，仍由正式 next 持锁处理。
            cleanup = any(plan[key] for key in ("stale", "restore", "repair"))
            return {"status": "unavailable" if partial else "empty", "open_events": len(plan["events"]),
                    **({"cleanup_pending": True} if cleanup else {}), **partial}
        kind, target, extra = candidates[0]
        task = target if isinstance(target, Task) else Task(_task_key(target), target, [], [])
        return {"status": "preview", **partial, "would_claim": await _packet(
            db, registry, task, claim_token=None, events=plan["events"], tasks=plan["tasks"],
            later_recorded=plan["later"].get(task.event.get("event_key"))),
            "candidates": len(candidates), "open_events": len(plan["events"])}
    async with _locked():
        plan = await _plan(db, registry)
        partial = {"source_errors": plan["source_errors"]} if plan["source_errors"] else {}
        await _close_stale(db, plan)
        version = semantic_runtime_code_version()
        failure = None
        for kind, target, extra in _candidates(plan):
            try:
                taken = await _take(db, kind, target, extra, version, planned_later=plan["later"])
            except (store.DutyStoreUnavailable, ValueError) as exc:
                failure = exc  # 这件刚变过或写不进去：领下一件
                continue
            if taken is None:
                continue
            task, later_batch = taken
            claim = task.lease()
            return {"status": "claimed", **partial, **await _packet(
                db, registry, task, claim_token=claim["meta"]["id"], events=plan["events"], tasks=plan["tasks"],
                later_recorded=later_batch)}
        if failure is not None and isinstance(failure, store.DutyStoreUnavailable):
            raise failure  # 一件都没领上、又是 ERPNext 写不进去：照实报错，不当成“没活”
        return {"status": "unavailable" if partial else "empty", "open_events": len(plan["events"]), **partial}


async def _take(
    db: AsyncSession, kind: str, target: Any, extra: Any, version: str,
    *, planned_later: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[Task, list[dict[str, Any]]] | None:
    """把一个候选变成领到手的任务（建待办、改派回来、自动重做、记“开始办”）；排了自动重做的先不交出去，返回 None。"""
    if kind in ("fresh", "reopen") and not isinstance(target, Task):
        await ensure_duty_todo(target)
        task = await _reload(_task_key(target), target)
    else:
        task = target
        if kind == "answered" and (not task.rows or task.held_by_owner):
            await ensure_duty_todo(task.event, task_key=task.key)  # 所有者回了：改派回值班台
            task = await _reload(task.key, task.event)
        elif not task.native and _changed(store.stored_event(task.rows[0]) or {}, task.event):
            # 同一件事换了事件（换轮、换状态）：待办说明跟上现在这个，还在谁手上照旧。
            await ensure_duty_todo(task.event, role=store.holder_role(task.rows), task_key=task.key)
            task = await _reload(task.key, task.event)
    if extra == "rerun" and await _auto_rerun(db, task):
        return None
    event_key = task.event.get("event_key")
    # 规划、开始办留痕、领办回执使用同一批未见入账，避免标记了本次没看到的消息（#3886）。
    if planned_later is not None and event_key in planned_later:
        seen = list(planned_later[event_key])
    else:
        seen = (await _later_recorded([task.event], seen_by_event={event_key: _later_seen(task)})).get(event_key, [])
    await store.add_comment(task.comment_target(), store.CLAIM, "开始办这件", code_version=version,
                            event=store.event_snapshot(task.event),
                            **({"later_recorded": [item["message_id"] for item in seen]} if seen else {}))
    task = await _reload(task.key, task.event)
    if task.lease() is None:
        raise store.DutyStoreUnavailable("“开始办”记了但读不回")
    return task, seen


_OWNER_WORDS_PREFIX = "owner-words:"
_SOURCE_EVIDENCE_PREFIX = "source-evidence:"


def _normalize_owner_words_id(answer_id: str) -> str:
    """只接受裸评论号或 ``owner-words:<评论号>``，拒绝 ``source-evidence:`` 等其他前缀。"""
    cleaned = str(answer_id or "").strip()
    if not cleaned:
        raise PermissionError("需要当前领件及本人答复")
    if cleaned.startswith(_OWNER_WORDS_PREFIX):
        cleaned = cleaned[len(_OWNER_WORDS_PREFIX):].strip()
    if not cleaned or ":" in cleaned:
        raise PermissionError("需要当前领件及本人答复")
    return cleaned


def _parse_source_evidence_ids(answer_id: str) -> list[int]:
    """解析并校验 ``source-evidence:<id>[,<id>...]`` 中的正整数来源消息号（禁空、禁非数字、禁重复）。"""
    cleaned = str(answer_id or "").strip()
    if not cleaned.startswith(_SOURCE_EVIDENCE_PREFIX):
        raise PermissionError("需要有效的来源证据消息号")
    raw_tail = cleaned[len(_SOURCE_EVIDENCE_PREFIX):].strip()
    if not raw_tail:
        raise PermissionError("需要有效的来源证据消息号")
    parts = [part.strip() for part in raw_tail.split(",")]
    if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
        raise PermissionError("需要有效的来源证据消息号")
    ids = sorted({int(part) for part in parts})
    if len(ids) != len(parts):
        raise PermissionError("来源证据消息号不能重复")
    return ids


def _event_wechat_source_ids(event: Mapping[str, Any], extra_text: str = "") -> set[int]:
    """提取当前领办事件（含整批 batch 与多待审 members）关联的群消息编号集合。"""
    ids: set[int] = set()
    members = [m for m in (event.get("members") or ()) if isinstance(m, Mapping)]
    event_kinds = {str(event.get("event_kind") or ""), *(str(m.get("event_kind") or "") for m in members)}
    event_keys = {str(event.get("event_key") or ""), *(str(m.get("event_key") or "") for m in members)}
    is_wechat = any(k.startswith("wechat") for k in event_kinds) or any(k.startswith("wechat") for k in event_keys)
    if is_wechat:
        candidates: list[Any] = [event.get("source_id"), *(event.get("batch") or ())]
        for member in members:
            candidates.append(member.get("source_id"))
        for raw in candidates:
            text = str(raw or "").strip()
            if text.isdigit() and int(text) > 0:
                ids.add(int(text))
    for text in (str(event.get("incident_key") or ""), extra_text):
        if text:
            for match in re.findall(r"\b(?:wechat|msg):(\d+)\b", text):
                if int(match) > 0:
                    ids.add(int(match))
    return ids


def _owner_reply_actionable(task: Task, reply: dict[str, Any]) -> bool:
    """该条本人答复尚未被业务结果办结，允许当前租约续办。

    1. 正常情形：``task.instructed`` 为真（答复之后尚未交过任何结果）。
    2. 交开发修复后续办：答复后若仅因程序故障交过 ``outcome=dev``（从未被
       ``done``/``not_needed``/``shelved``/``watch`` 办结），且开发已通过
       ``mark_fixed`` 写入修复标记后重领，仍属同一条尚未落地的本人原话。
    """
    if task.instructed:
        return True
    last_result = task.last_result
    if last_result is None or last_result["meta"].get("outcome") != "dev":
        return False
    non_dev_results = [
        item for item in task._of(store.RESULT)
        if item["meta"].get("outcome") != "dev"
    ]
    if non_dev_results and not _after([reply], non_dev_results[-1]["at"]):
        return False
    return any(
        item["tag"] == store.NOTE and item["meta"].get("fixed")
        for item in _after(task.timeline, last_result["at"])
    )


async def _task_scope_texts(db: AsyncSession, event: Mapping[str, Any], descriptions: Iterable[str]) -> list[str]:
    """本件自己的受信任文字：待办说明、事件上的对象与编号、来源原文（群消息待审就是员工的读单结果）。

    内部值班更正口拿它核对“要改的单是不是本件的事”。凭所有者答复、凭来源证据两种依据共用这一份。
    为什么共用（#4555）：原来只有凭答复时才带本件原文，凭来源证据时只剩那条消息的文字栏；原图消息的文字栏
    是空的，结果凭原图改本件读单结果里点名的单也一律被拒，值班台只能交开发。
    """
    parts = [text for item in descriptions if (text := str(item or "").strip())]
    for key in ("scope", "subject", "reference_name", "todo_key"):
        if val := str(event.get(key) or "").strip():
            parts.append(val)
    for todo_key in event.get("round_todo_keys") or ():
        if val := str(todo_key or "").strip():
            parts.append(val)
    try:
        registry = get_runtime_registry()
        expressions = {
            kind: expression
            for source in _sources(registry)
            for kind, expression in (source.get("match_text") or {}).items()
        }
        for member in event.get("members") or [event]:
            expression = expressions.get(str(member.get("event_kind") or ""))
            if expression is None:
                continue
            raw = await _read_requested(db, expression, member)
            if raw_text := str(raw or "").strip():
                parts.append(raw_text)
    except Exception:  # noqa: BLE001 - 来源原文读不到时退回已落盘的说明与编号
        pass
    return parts


async def _task_reply_evidence(db: AsyncSession, task: Task, reply: dict[str, Any]) -> tuple[str, ...]:
    """凭本人答复办时的受信任文字：本人答复、问句、答复前备注，加本件自己的文字。
    只收答复当时已有的备注，避免答复后写备注自授权。"""
    parts: list[str] = []
    if reply_text := str(reply.get("text") or "").strip():
        parts.append(reply_text)
    reply_at = _utc_instant(reply.get("at"))
    for ask in task.questions:
        if text_val := str(ask.get("text") or "").strip():
            parts.append(text_val)
    for note in task.notes:
        note_at = _utc_instant(note.get("at"))
        if reply_at is not None and note_at is not None and note_at <= reply_at:
            if text_val := str(note.get("text") or "").strip():
                parts.append(text_val)
    parts.extend(await _task_scope_texts(db, task.event, (store.plain(row.get("description")) for row in task.rows)))
    return tuple(parts)


async def claimed_owner_reply(
    db: AsyncSession,
    task_id: str,
    claim_token: str,
    answer_id: str,
    *,
    answer_text: str = "",
    allow_source_evidence: bool = False,
    include_evidence: bool = False,
):
    """核验当前值班租约内的答复依据：

    - 默认仅接受尚未办结的最新本人答复，返回规范化的 ``owner-words:<编号>``；
    - 当 ``allow_source_evidence=True``（待审续办、原图工作台只读预览）时，同时允许值班台重读核实的
      ``source-evidence:<id>[,<id>...]``，强校验租约有效、消息真实存在且属于本任务/同批或同一业务群。
    """
    if not task_id or not claim_token or not answer_id:
        raise PermissionError("需要当前领件及本人答复")
    cleaned_answer_id = str(answer_id or "").strip()
    if allow_source_evidence and cleaned_answer_id.startswith(_SOURCE_EVIDENCE_PREFIX):
        evidence_ids = _parse_source_evidence_ids(cleaned_answer_id)
        canonical_id = f"{_SOURCE_EVIDENCE_PREFIX}{','.join(str(mid) for mid in evidence_ids)}"
        finding = str(answer_text or "").strip()
        if len(finding) > 4000:
            raise PermissionError("来源核对说明不能超过 4000 字")
        if settings.generic_runtime and not str(task_id).startswith(store.KEY_PREFIX):
            event, _, extra_desc = await store.verify_assigned_claim(str(task_id), str(claim_token))
        else:
            task = await _claimed(db, task_id, claim_token)
            event = task.event
            extra_desc = "\n".join(store.plain(row.get("description")) for row in task.rows)
        if not event.get("event_key"):
            raise PermissionError("当前任务缺少有效事项")
        task_source_ids = _event_wechat_source_ids(event, extra_desc)
        if not task_source_ids:
            raise PermissionError("当前任务没有关联的群消息来源")
        found_messages = await message_store.get_messages(task_source_ids | set(evidence_ids))
        if any(mid not in found_messages for mid in evidence_ids):
            raise PermissionError("来源证据消息不存在")
        anchor_messages = [found_messages[mid] for mid in task_source_ids if mid in found_messages]
        if not anchor_messages:
            raise PermissionError("当前任务来源消息不存在")
        allowed_groups = {
            str(getattr(msg, "group_name", "") or "").strip()
            for msg in anchor_messages
            if str(getattr(msg, "group_name", "") or "").strip()
        }
        for mid in evidence_ids:
            if mid in task_source_ids:
                continue
            msg_group = str(getattr(found_messages[mid], "group_name", "") or "").strip()
            if not allowed_groups or msg_group not in allowed_groups:
                raise PermissionError("来源证据消息不属于当前领办任务或同一业务群")
        if include_evidence:
            # 核对结论是值班台自己写的，只作署名，不算证据；值班台写的备注、问句同理不收。
            evidence = (
                *(text for mid in evidence_ids
                  if (text := str(getattr(found_messages[mid], "content", "") or "").strip())),
                *await _task_scope_texts(db, event, [extra_desc]),
            )
            return event, finding, canonical_id, evidence
        return event, finding, canonical_id

    raw_id = _normalize_owner_words_id(cleaned_answer_id)
    canonical_id = f"{_OWNER_WORDS_PREFIX}{raw_id}"
    if settings.generic_runtime and not str(task_id).startswith(store.KEY_PREFIX):
        event, reply_text, evidence = await store.verify_assigned_owner_reply(str(task_id), str(claim_token), raw_id)
        return (event, reply_text, canonical_id, evidence) if include_evidence else (event, reply_text, canonical_id)
    task = await _claimed(db, task_id, claim_token)
    replies = task.owner_replies
    if not task.event.get("event_key"):
        raise PermissionError("当前任务缺少有效事项")
    if not replies or not replies[-1]["text"].strip():
        raise PermissionError("这件待办下没有所有者答复；要他定的先问，自己重看来源核实的用 source-evidence:<消息号>")
    if str(replies[-1]["id"]) != raw_id:
        raise PermissionError(f"answer_id 不是这件待办下最新一条所有者答复（最新一条是 owner-words:{replies[-1]['id']}）")
    if not _owner_reply_actionable(task, replies[-1]):
        raise PermissionError("这条所有者答复已经办结过，不能再凭它改账；还要改先问他")
    if include_evidence:
        evidence = await _task_reply_evidence(db, task, replies[-1])
        return task.event, replies[-1]["text"], canonical_id, evidence
    return task.event, replies[-1]["text"], canonical_id


async def _claimed(db: AsyncSession, task_id: str, claim_token: str) -> Task:
    key = str(task_id or "")
    rows = await store.read_todos([key])
    if not rows:
        raise ValueError("这件任务不在你手上了（待办已关），请重新领")
    saved = _event_for(rows[0])
    current = _by_task(await _current_events(db, get_runtime_registry()), rows).get(key)
    task = await _reload(key, current or saved)
    lease = task.lease()
    if lease is None or lease["meta"].get("id") != str(claim_token or ""):
        raise ValueError("这件任务不在你手上了（租约过期或已交结果），请重新领")
    bound = lease["meta"].get("event")
    expected = current if current is not None else (saved if not task.native else bound)
    if not bound or not expected or bound.get("event_key") != expected.get("event_key"):
        raise ValueError("当前事件和领取时不同，请重新领")
    if bound.get("event_kind") == "mail_review":
        if current is None and await _source_state(db, get_runtime_registry(), bound) == "active":
            raise ValueError("邮件审核已换轮或当前轮无法核实，请重新领取")
    task.event = store.event_snapshot(bound)
    return task


def _clean(value: Any, *, name: str, limit: int) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or len(cleaned) > limit:
        raise ValueError(f"{name} must be 1-{limit} characters")
    return cleaned


async def add_note(db: AsyncSession, *, task_id: str, claim_token: str, note: str, release: bool = False) -> dict[str, Any]:
    """记一笔；``release`` 放下这件事（下次启动再领），不交结果。"""
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        await store.add_comment(task.comment_target(), store.NOTE, _clean(note, name="note", limit=2000),
                                claim=str(claim_token))  # 带上领取凭据：记一笔就续一次租
        if release:
            await store.add_comment(task.comment_target(), store.RELEASE, "先放下，下次再领")
    return {"status": "released" if release else "noted", "task_id": task.key}


async def ask_owner(db: AsyncSession, *, task_id: str, claim_token: str, question: str,
                    suggestions: list[str] | None = None) -> dict[str, Any]:
    """用一句大白话问所有者（可附 2–3 个文字建议），记在待办下，值班台自己的待办改派给所有者；任务进入“等回答”。"""
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        kind = get_runtime_registry().duty_desk_event_kinds().get(task.event.get("event_kind"), {})
        if kind.get("technical"):
            raise ValueError("技术故障请交开发处理")
        question = _clean(question, name="question", limit=500)
        options = [_clean(item, name="suggestion", limit=100) for item in (suggestions or [])][:3]
        # 每句提问都给所有者留一条“先挂着”的出路；值班台自己写的“先挂着……”一类不留，免得同一个意思出现两条。
        options = [*(item for item in options if not item.startswith((SHELVE_SUGGESTION, "先放着"))), SHELVE_SUGGESTION]
        options = task.event.get("case_suggestions") or options
        lines = question + "".join(f"\n{index}. {item}" for index, item in enumerate(options, 1))
        # 上一问所有者还没答（发新版后领回来重判、要问的变了）：换成这一问，回话仍从上一问之后算。
        floor = {"floor_at": task.reply_floor} if task.awaiting_owner else {}
        await store.add_comment(task.comment_target(), store.ASK, lines, question=question, suggestions=options,
                                code_version=semantic_runtime_code_version(), **floor)
        if not task.native:
            await ensure_duty_todo(task.event, role=store.owner_role(), task_key=task.key)
    return {"status": "waiting_owner", "task_id": task.key, "delivery": {"status": "page_only"}}


def _formal_report(readback: Any) -> bool:
    """例行体检带回来的必须是读到的数：非空的映射，带状态时必须是 ok（读不到 unavailable、为空 empty、出错都不算）。"""
    return isinstance(readback, Mapping) and bool(readback) and readback.get("status", "ok") == "ok"


async def finish_task(db: AsyncSession, *, task_id: str, claim_token: str, outcome: str, summary: str,
                      readback: Any = None, related_reply_id: Any = None, dev_level: Any = None,
                      owner_notice: Any = None, same_as: Any = None) -> dict[str, Any]:
    """交结果：已办结（带正式回读）、交开发（程序本身的问题）、已不需要（来源已正式关闭）、
    先放着（所有者回话说先挂着或不清楚；不带回读、来源不动）、转为关注（值班台判定这件异常只需留意，
    ``summary`` 写原因，记在待办上；只用于开着的异常，所有者在工作台能转回异常）。

    “已办结”一般要求来源已关（待审已审、待办已结）；例行体检这类来源（登记 ``closes_on_report``）
    整天都“开着”——今天这一回存在就是开着，没有要关的东西——带着读到的正式读数报完就算本日办结，
    读不到的不算。"""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}")
    if dev_level not in (None, "") and (outcome != "dev" or dev_level not in DEV_LEVELS):
        raise ValueError(f"dev_level 只用于交开发，取 {list(DEV_LEVELS)} 之一")
    if owner_notice not in (None, "") and outcome != "done":
        raise ValueError("owner_notice 只用于已办结：替所有者改了账，事后告诉他一声")
    if same_as not in (None, "") and outcome != "dev":
        raise ValueError("same_as 只用于交开发：点名 open_dev_handoffs 里同一个程序问题的那件")
    level = (str(dev_level) if dev_level else "generic") if outcome == "dev" else None
    notice = _clean(owner_notice, name="owner_notice", limit=300) if owner_notice else None
    registry = get_runtime_registry()
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        summary = _clean(summary, name="summary", limit=2000)
        if outcome == "watch":
            # 所有者 12-06 原话：“关注值班台不处理 但是值班台可以决定哪些是关注 或者改异常为关注”。
            if not (task.native and str(task.event.get("item_key") or "").startswith("anomaly:")):
                raise ValueError("只有开着的异常能由值班台转为关注")
            await _resolve_task(task, "watch", f"值班台：{summary}"[:500])
            result = {"outcome": outcome, "summary": summary, "source_state": "watch",
                      "code_version": semantic_runtime_code_version()}
            await store.add_comment(task.comment_target(), store.RESULT, f"转为关注：{summary}", **result,
                                    event=store.event_snapshot(task.event))
            return {"status": "finished", "task_id": task.key, **result, "at": utc_now().isoformat()}
        kind = registry.duty_desk_event_kinds().get(task.event.get("event_kind")) or {}
        same = str(same_as or "").strip()
        if same and same not in {item["task_id"] for item in await _open_dev_handoffs(exclude=task.key)}:
            raise ValueError("same_as 要填 open_dev_handoffs 里另一件的 task_id（近几天仍在交开发的件）")
        owner_resolves_todo = task.native and task.event.get("owner_resolves_todo")
        words = task.owner_replies
        if not words and task.instructed:
            words = task.owner_words[-1:]
        confirmation = str(words[-1]["text"]) if owner_resolves_todo and outcome == "done" and words else ""
        state = await _source_state(
            db, registry, task.event, owner_confirmation=confirmation,
            readback=readback if outcome == "done" else None,
        )
        # 查清无需入账或已由其他负责方入账，都用上面核过非空的结论结掉领取的这一轮。
        # 邮件审核不以所有者回话为前提，也不重读邮件或重做账。
        if outcome in ("done", "not_needed") and state == "active" and task.event["event_kind"] == "mail_review":
            round_id = task.event["event_key"].rsplit(":", 1)[-1]
            if round_id.isdecimal():
                review = await review_todo_store.get_mail_review(int(round_id))
                if review and review.mail_message_id == int(task.event["source_id"]):
                    await submit_mail_workbench_review(
                        db, message_id=review.mail_message_id, review_status="skipped", decision_type=review.decision_type,
                        reviewer=ACTOR_REF, notes=summary, expected_round=(review.id, task.event["fingerprint"]),
                    )
                    state = await _source_state(db, registry, task.event)
                    if outcome == "done" and state == "inactive" and not readback:
                        readback = {
                            "message_id": review.mail_message_id, "review_id": review.id,
                            "source_state": state, "summary": "已回读确认本轮邮件待审已结案",
                        }
        if owner_resolves_todo and outcome == "done" and state == "resolved" and not readback:
            readback = {"source_state": "resolved", "summary": "已回读原单确认满足办结条件"}
        if owner_resolves_todo and outcome in ("done", "not_needed") and state != "resolved":
            raise ValueError("原单或归档回读尚未确认满足办结条件（如补单号、readback 归档目标 targets/contract、标记 reference_only 或已有所有者答复），不能结案")
        if (outcome == "done" and task.event["event_kind"] == "mail_review"
                and state not in {"active", "inactive"}):
            raise ValueError("没有读到领取的邮件审核结果，请核对后重新领取")
        if outcome == "done" and state == "active" and not kind.get("closes_on_report"):
            raise ValueError("领取的原事项还开着，请先通过负责方办结并核对正式记录")
        if outcome == "done" and not readback:
            raise ValueError("已办结必须带负责方的正式回读")
        if outcome == "done" and kind.get("closes_on_report") and not _formal_report(readback):
            raise ValueError("例行体检没读到正式读数（读不到、为空或出错），不能按已办结；读不到请交开发")
        basis = (await _hold_basis(db, registry, task, str(related_reply_id) if related_reply_id else None)
                 if outcome == "shelved" else None)
        if outcome == "shelved" and not basis and owner_resolves_todo and task.event.get("standing_hold"):
            # 这类事项所有者定过“查不到就先挂着”（登记在规则的 duty_standing_hold，如缺快递单号 11-27“不催、不报”），
            # 照那句原话挂着，不再逐件问（所有者 12-09 批：没出处的“查不到就问”改掉）。
            basis = {"kind": "standing_rule", "owner_quote": str(task.event["standing_hold"])}
        if outcome == "not_needed" and state == "active":
            raise ValueError("来源还开着，不能按“已不需要”结束")
        if outcome == "shelved" and not basis:
            raise ValueError("“先放着”须有本事项的所有者回话，或引用同一件事且证据未变的原搁置答复")
        follow_up = None
        if owner_resolves_todo and outcome == "shelved":
            zone = ZoneInfo(settings.business_timezone)
            tomorrow = utc_now().astimezone(zone).date() + timedelta(days=1)
            follow_up = datetime.combine(tomorrow, datetime.min.time(), zone).replace(hour=9).isoformat()
        result = {"outcome": outcome, "summary": summary, "readback": readback, "source_state": state,
                  **({"follow_up_at": follow_up} if follow_up else {}),
                  # 交开发的叫法按登记定（读消息入账的才叫“入账受阻”），写在这里，客户端工作台只读这条评论。
                  **({"handoff_label": dev_handoff_label(task.event.get("event_kind")), "dev_level": level,
                      **({"same_as": same} if same else {})}
                     if outcome == "dev" else {}),
                  **({"owner_notice": notice} if notice else {}),
                  # 记下是在哪一版程序上判的：交开发的发新版后再试；办完但来源仍隔离的技术失败发新版后重开。
                  "code_version": semantic_runtime_code_version(), **({"hold_basis": basis} if basis else {})}
        label = {"done": "已办结", "not_needed": "已不需要", "shelved": "先放着", "dev": "交开发（程序在修）"}[outcome]
        await store.add_comment(task.comment_target(), store.RESULT, f"{label}：{summary}", **result,
                                event=store.event_snapshot(task.event))
        if outcome == "dev" and task.held_by_owner:
            await ensure_duty_todo(task.event, task_key=task.key)  # 交开发不留在所有者的待办里
        elif not task.native or owner_resolves_todo:
            if outcome in ("done", "not_needed"):
                await _resolve_task(task, "close", summary)
            elif outcome == "shelved":
                await _resolve_task(task, "watch", basis["owner_quote"][:500])
    return {"status": "finished", "task_id": task.key, **result, "at": utc_now().isoformat()}


async def rerun_with_hint(db: AsyncSession, *, task_id: str, claim_token: str, hint: str,
                          review_id: int | None = None, source_message_ids: list[int] | None = None) -> dict[str, Any]:
    """按任务来源让员工带提示重读；待审可点名取证，技术隔离恢复已登记的一批。"""
    task = await _claimed(db, task_id, claim_token)
    event = task.event
    if event["event_kind"] in _MAIL_KINDS:
        # 邮件一封一读：重读这封邮件本身，提示记在这封邮件上；点名别的来源不适用。
        if source_message_ids:
            raise ValueError("source_message_ids only applies to wechat reviews")
        result = await requeue_mail_with_hint(db, message_id=int(event["source_id"]), hint=hint, actor=ACTOR_REF,
                                              review_id=review_id)
        await add_note(db, task_id=task.key, claim_token=claim_token,
                       note=f"已让员工带提示重读邮件 {int(event['source_id'])}：{str(hint).strip()}")
        return {"status": "requeued", "task_id": task.key, "mail_id": int(event["source_id"]), "requeue": result}
    if event["event_kind"] == "wechat_technical_failure":
        if review_id is not None or source_message_ids:
            raise ValueError("技术隔离按这件任务的来源批次恢复，请只给重读提示")
        hint = _clean(hint, name="hint", limit=REVIEW_HINT_LIMIT)
        source_id = int(event["source_id"])
        result = await _requeue_quarantined_source(db, source_id, hint=hint)
        await add_note(db, task_id=task.key, claim_token=claim_token,
                       note=(f"来源 {source_id} 最近一次已读成功，没再重读，按那次结果收尾" if result.get("restored")
                             else f"已让员工带提示重读来源 {source_id} 的技术隔离批次：{hint}"))
        return {"status": "requeued", "task_id": task.key, "source_id": source_id, "requeue": result}
    target = review_id or (event["object_id"] if event["event_kind"] == "wechat_review" else None)
    if not target:
        raise ValueError("review_id is required for this task")
    result = await requeue_review_with_hint(db=db, review_id=int(target), hint=hint, actor=ACTOR_REF,
                                            source_message_ids=source_message_ids)
    named = f"（一起取证来源 {', '.join(map(str, source_message_ids))}）" if source_message_ids else ""
    await add_note(db, task_id=task.key, claim_token=claim_token,
                   note=f"已让员工带提示重做待审单 {target}{named}：{str(hint).strip()}")
    return {"status": "requeued", "task_id": task.key, "review_id": int(target), "requeue": result}


# ----------------------------------------------------------------- 给页面和其他模块读

async def open_tasks(db: AsyncSession | None) -> list[dict[str, Any]]:
    """值班台手上还开着的事（现读待办和评论），待办清单据此挂到对应那一行：

    - ``asking``：在等所有者回答（所有者已回话的不算），``text`` 是值班台问的那句话；
    - ``dev``：交开发了、来源还开着，``text`` 是值班台写的结论，``at`` 是交开发的时刻；
    - ``paused``：连续空领，等所有者交代或排查。
    - ``technical``：仍开着的技术失败（原待办还没领也显示）。
    - ``working``：持有有效租约或刚收到回话，``text`` 是值班台最近记的进度，
      ``at`` 是这件任务开始的时刻。
    """
    events = await _current_events(db, get_runtime_registry()) if db is not None else None
    tasks, _, _, current = await _board(events)
    rows = []
    for key, task in tasks.items():
        if key in current:
            task.event = {**task.event, **current[key]}
        elif task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
            continue  # 来源已关闭，等任务板收尾时也不再对外显示。
        if stalled := task.stalled_claim:
            rows.append({"task_id": key, "event": task.event, "state": "paused",
                         "text": store.CLAIM_PAUSED_TEXT, "suggestions": [], "at": stalled["at"]})
            continue
        if task.native and not task.timeline:
            continue
        if task.watched and not task.instructed and not task.awaiting_owner and (
                (task.last_result or {}).get("meta", {}).get("outcome") != "dev"):
            continue
        result = task.last_result
        if result is not None and not task.awaiting_owner and not task.instructed:
            outcome = result["meta"].get("outcome")
            if outcome == "dev":
                rows.append({"task_id": key, "event": task.event, "state": "dev",
                             "text": str(result["meta"].get("summary") or ""), "suggestions": [], "at": result["at"]})
            continue
        if task.awaiting_owner:
            ask = task.last_ask
            rows.append({"task_id": key, "event": task.event, "state": "asking",
                         "text": str(ask["meta"].get("question") or ask["text"]),
                         "suggestions": list(ask["meta"].get("suggestions") or []), "at": ask["at"]})
            continue
        technical = task.event["event_kind"] in {"wechat_technical_failure", "mail_technical_failure"}
        if not (technical or task.lease() or task.new_replies):
            continue
        notes = task.notes
        started = task.timeline[0]["at"] if task.timeline else str(task.rows[0].get("creation") or "")
        rows.append({"task_id": key, "event": task.event, "state": "technical" if technical else "working",
                     "text": str(notes[-1].get("text") or "") if notes else str(task.event.get("reason") or "读单出错"),
                     "suggestions": [], "at": started})
    represented = {row["task_id"] for row in rows}
    for key, event in current.items():
        if key not in represented and event["event_kind"] in {"wechat_technical_failure", "mail_technical_failure"}:
            rows.append({"task_id": key, "event": event, "state": "technical", "suggestions": [],
                         "text": str(event.get("reason") or "读单出错"), "at": event.get("occurred_at")})
    return rows


async def finished_tasks(db: AsyncSession, *, offset: int = 0, limit: int = 200,
                         completed_date: Any = None) -> dict[str, Any]:
    """值班办完的事（处理记录）：已办结、已不需要、先放着、交开发；``completed_date`` 按结果日期（上海时间）筛。

    11-26 起的从待办下的“结果”评论读，更早的从小库旧任务记录读（只读）。"""
    comments = await store.read_result_comments()
    todos = {str(row["name"]): row for row in await _todos_by_name({item["todo"] for item in comments})}
    zone = ZoneInfo(settings.business_timezone)
    items = []
    for comment in comments:
        at = str(comment["at"])
        if completed_date is not None and (instant := _utc_instant(at)) and instant.astimezone(zone).date() != completed_date:
            continue
        todo = todos.get(comment["todo"]) or {"bizhub_todo_key": "", "description": ""}
        event = comment["meta"].get("event") or _event_for(todo)
        items.append({"task_id": comment["id"], "event": event, "outcome": comment["meta"].get("outcome"),
                      "summary": comment["meta"].get("summary") or "", "at": at,
                      **{key: comment["meta"][key] for key in ("dev_level", "owner_notice", "same_as")
                         if comment["meta"].get(key)},
                      "todo": comment["todo"], "task_key": str(todo.get("bizhub_todo_key") or "")})
    items += await _legacy_finished(db, completed_date=completed_date)
    return {"total": len(items), "items": items[offset:offset + limit]}


async def _todos_by_name(names: set[str]) -> list[dict[str, Any]]:
    if not names:
        return []
    return await store._list("ToDo", fields=["name", "bizhub_todo_key", "description"],
                             filters=[["name", "in", sorted(names)]], order_by="creation asc")


def _normalize_lease_id(lease_id: str | None, *, generate: bool) -> str:
    clean = str(lease_id or "").strip()
    if clean and _LEASE_ID_RE.fullmatch(clean):
        return clean
    if not clean and generate:
        return f"chat-{uuid4().hex[:16]}"
    return ""


async def acquire_interactive_chat_lease(
    todo_name: str,
    actor: str = "",
    lease_id: str | None = None,
) -> dict[str, Any]:
    """为正在实时对话的 ERPNext ToDo 写入 10 分钟交互租约评论（按独立 lease_id 隔离多窗口）；
    空值、非法参数或未连 ERPNext 时优雅跳过。"""
    clean_name = str(todo_name or "").strip()
    if not clean_name or not _TODO_NAME_RE.fullmatch(clean_name):
        return {"status": "skipped", "reason": "invalid_todo_name"}
    clean_lease_id = _normalize_lease_id(lease_id, generate=True)
    if not clean_lease_id:
        return {"status": "skipped", "reason": "invalid_lease_id", "todo_name": clean_name}
    clean_actor = " ".join(str(actor or "").split()).strip()[:80] or "用户"
    try:
        rows = await _todos_by_name({clean_name})
        if not rows:
            return {"status": "skipped", "reason": "todo_not_found", "todo_name": clean_name}
        with store._duty_identity():
            comment = await store.add_comment(
                clean_name,
                store.CHAT_LEASE,
                f"{clean_actor}正在与总管实时对话（后台自动避让 10 分钟）",
                actor=clean_actor,
                lease_id=clean_lease_id,
                lease_seconds=INTERACTIVE_CHAT_LEASE_SECONDS,
            )
    except store.DutyStoreUnavailable:
        return {"status": "skipped", "reason": "erpnext_unavailable", "todo_name": clean_name}
    return {
        "status": "acquired",
        "todo_name": clean_name,
        "lease_id": clean_lease_id,
        "lease_seconds": INTERACTIVE_CHAT_LEASE_SECONDS,
        "comment_id": comment["id"],
    }


async def release_interactive_chat_lease(
    todo_name: str,
    actor: str = "",
    lease_id: str | None = None,
) -> dict[str, Any]:
    """释放指定窗口（lease_id）的待办交互租约，绝不误解其他仍打开窗口的避让状态。"""
    clean_name = str(todo_name or "").strip()
    if not clean_name or not _TODO_NAME_RE.fullmatch(clean_name):
        return {"status": "skipped", "reason": "invalid_todo_name"}
    clean_lease_id = _normalize_lease_id(lease_id, generate=False)
    if not clean_lease_id:
        return {"status": "skipped", "reason": "missing_or_invalid_lease_id", "todo_name": clean_name}
    clean_actor = " ".join(str(actor or "").split()).strip()[:80] or "用户"
    try:
        rows = await _todos_by_name({clean_name})
        if not rows:
            return {"status": "skipped", "reason": "todo_not_found", "todo_name": clean_name}
        with store._duty_identity():
            comment = await store.add_comment(
                clean_name,
                store.CHAT_LEASE_RELEASE,
                f"{clean_actor}已结束该窗口实时对话，释放本窗口后台避让",
                actor=clean_actor,
                lease_id=clean_lease_id,
            )
    except store.DutyStoreUnavailable:
        return {"status": "skipped", "reason": "erpnext_unavailable", "todo_name": clean_name}
    return {
        "status": "released",
        "todo_name": clean_name,
        "lease_id": clean_lease_id,
        "comment_id": comment["id"],
    }


async def _legacy_finished(db: AsyncSession, *, completed_date: Any) -> list[dict[str, Any]]:
    rows = await task_store().list_tasks(db, workflow_id=LEGACY_WORKFLOW_ID, actor_ref=LEGACY_ACTOR_REF,
                                         scope=_legacy_scope(), statuses=("success", "blocked"),
                                         order_by="modified desc, name desc", limit=2000)
    items = []
    for run, state in rows:
        result = state["checkpoint"].get("result") or {}
        at = str(result.get("at") or "")
        if completed_date is not None and at:
            local = datetime.fromisoformat(at).replace(tzinfo=timezone.utc).astimezone(
                ZoneInfo(settings.business_timezone)).date()
            if local != completed_date:
                continue
        items.append({"task_id": f"workflow-run:{int(run.id)}", "event": state["checkpoint"]["event"],
                      "outcome": result.get("outcome"), "summary": result.get("summary") or "", "at": at})
    return items


async def _question_for_owner_receipt(task_ref: str, receipt: str):
    """用同一待办、本轮出现、原答复之前的问题核对办理来源。"""
    rows = await store._list("Comment", fields=["reference_name"], filters=[
        ["name", "=", receipt], ["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
    ], order_by="name asc")
    if len(rows) != 1:
        return None
    todos = await store._list("ToDo", fields=[*store._TODO_FIELDS, "reference_type", "reference_name"],
                              filters=[["name", "=", rows[0]["reference_name"]]], order_by="name asc")
    if len(todos) != 1:
        return None
    todo = todos[0]
    key = todo.get("bizhub_todo_key")
    event = _event_for(todo)
    if not key or task_ref not in (todo["name"], key, event["event_key"]):
        return None
    siblings = await store.read_todos([key], statuses=("Open", "Closed"))
    timeline = (await store.read_timelines(siblings)).get(key, [])
    current = Task(key, event, siblings, timeline)
    for index, comment in enumerate(current.timeline):
        if comment["id"] != receipt or comment["tag"] != store.OWNER:
            continue
        asked = next((item for item in reversed(current.timeline[:index]) if item["tag"] == store.ASK), None)
        if asked and asked["at"] < comment["at"]:
            return {"event": event, "todo": todo["name"], "status": todo["status"],
                    "reference_type": todo.get("reference_type"), "reference_name": todo.get("reference_name"),
                    "text": asked["meta"].get("question") or asked["text"], "at": asked["at"],
                    "question_id": asked["id"], "answer": comment["text"], "answered_at": comment["at"]}
    return None


async def asked_question(db: AsyncSession, *, event_key: str, answered_at: datetime | None = None,
                         owner_receipt: str | None = None) -> dict[str, Any] | None:
    """值班台就这件事最近问所有者的那句话（和问的时刻）；没问过就是 None。

    给了 ``answered_at``（所有者回话的时刻）就只认那之前问的最后一句：一句回话答的是它之前的问题，
    后来再追问的不能拿来套旧回话。"""
    if owner_receipt is not None:
        return await _question_for_owner_receipt(event_key, owner_receipt)
    cutoff = _utc_instant(answered_at) if answered_at is not None else None
    latest = None
    try:
        key, _ = await task_key_for_event(db, event_key)
        rows = await store.read_todos([key], statuses=("Open", "Closed"))
        timeline = (await store.read_timelines(rows)).get(key, []) if rows else []
    except (ValueError, store.DutyStoreUnavailable):
        timeline = []
    for item in timeline:
        if item["tag"] != store.ASK:
            continue
        if cutoff is not None and not ((asked := _utc_instant(item["at"])) and asked <= cutoff):
            continue
        if latest is None or str(item["at"]) > str(latest["at"]):
            latest = {"text": item["meta"].get("question") or item["text"], "at": item["at"]}
    return latest or await _legacy_asked_question(db, event_key=event_key, cutoff=cutoff)


async def _legacy_asked_question(db: AsyncSession, *, event_key: str, cutoff: datetime | None):
    latest = None
    for _run, state in await task_store().list_tasks(db, workflow_id=LEGACY_WORKFLOW_ID, actor_ref=LEGACY_ACTOR_REF,
                                                     scope=_legacy_scope(), trigger_prefix=f"{event_key}#",
                                                     order_by="name desc", limit=20):
        for question in state["checkpoint"].get("questions") or []:
            if cutoff is not None and not ((asked := _utc_instant(question.get("at"))) and asked <= cutoff):
                continue
            if latest is None or str(question.get("at") or "") > str(latest.get("at") or ""):
                latest = question
    return {"text": latest["text"], "at": latest.get("at")} if latest else None


async def dev_handoffs(db: AsyncSession, *, since: Any = None) -> dict[str, Any]:
    """交开发的件（只读）：``since`` 之后交的，带级别、值班台写的结论和待办号，供本机开议题、修复工接手。"""

    floor = _utc_instant(str(since)) if since else None
    if since and floor is None:
        raise ValueError("since 要写 ISO 时间")
    payload = await finished_tasks(db, limit=10_000)
    items = []
    for item in payload["items"]:
        if item.get("outcome") != "dev" or not item.get("todo"):
            continue
        instant = _utc_instant(str(item.get("at") or ""))
        if floor is not None and (instant is None or instant <= floor):
            continue
        event = item.get("event") or {}
        level = item.get("dev_level") or "generic"
        items.append({"task_id": item["task_id"], "todo": item["todo"], "task_key": item.get("task_key") or "",
                      "at": item["at"], "dev_level": level,
                      "dev_level_label": DEV_LEVEL_LABELS[level], "summary": item.get("summary") or "",
                      "event_kind": event.get("event_kind"), "event_key": event.get("event_key"),
                      "scope": event.get("scope"), "same_as": item.get("same_as") or ""})
    # 正式站现在跑的版本：本机按它判断议题的修复提交上线没有（见 mark_fixed）。
    return {"status": "ok", "items": items, "code_version": semantic_runtime_code_version()}


async def mark_fixed(db: AsyncSession, *, task_key: str, issue: Any, commit: Any = None) -> dict[str, Any]:
    """本机交开发议题任务报：这件挂的开发议题关了，修复提交已在正式站上线（议题不修了关掉的没有提交）。

    记一条“修好了”的进度；任务板只在这之后再看这件一次（能重读的自动重做，别的交回值班台），
    不再按“发了新版”重跑（所有者 12-08，#3902）。同一议题对同一次交开发只记一次。"""
    _ = db
    key = str(task_key or "").strip()
    try:
        number = int(issue)
    except (TypeError, ValueError):
        raise ValueError("issue 要写议题号") from None
    if not key:
        raise ValueError("task_key 不能为空")
    rows = await store.read_todos([key], statuses=("Open", "Closed"))
    if not rows:
        return {"status": "skipped", "reason": "找不到这件的待办"}
    async with _locked():
        latest = max(rows, key=lambda row: str(row.get("modified") or ""))
        timeline = (await store.read_timelines(rows)).get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        if not results or results[-1]["meta"].get("outcome") != "dev":
            return {"status": "skipped", "reason": "最后的结果不是交开发"}
        if any(item["tag"] == store.NOTE and (item["meta"].get("fixed") or {}).get("issue") == number
               for item in _after(timeline, results[-1]["at"])):
            return {"status": "already"}
        done = "修好上线" if commit else "关闭"
        await store.add_comment(str(latest["name"]), store.NOTE, f"开发议题 #{number} 已{done}，再看一次这件",
                                fixed={"issue": number, "commit": str(commit or "")})
    return {"status": "ok", "task_id": key}


async def escalate_handoff(db: AsyncSession, *, task_key: str, question: str,
                           suggestions: list[str] | None = None) -> dict[str, Any]:
    """修复工修不好（第 2 级没过检查或回放）：在那件交开发的待办下问本企业管理员一句、附 2～3 个办法，
    进他的“要你处理”；不转开发者（所有者 12-06）。管理员回话后值班台照常领回去办。"""

    key = str(task_key or "")
    rows = await store.read_todos([key])
    if not rows:
        raise ValueError("找不到这件交开发的待办（已关）")
    async with _locked():
        task = await _reload(key, _event_for(rows[0]))
        if (task.last_result or {}).get("meta", {}).get("outcome") != "dev":
            raise ValueError("这件待办最后的结果不是交开发，不能由修复工转问")
        question = _clean(question, name="question", limit=500)
        options = [_clean(item, name="suggestion", limit=100) for item in (suggestions or [])][:3]
        options = [*(item for item in options if not item.startswith((SHELVE_SUGGESTION, "先放着"))), SHELVE_SUGGESTION]
        lines = question + "".join(f"\n{index}. {item}" for index, item in enumerate(options, 1))
        await store.add_comment(task.comment_target(), store.ASK, lines, question=question, suggestions=options,
                                code_version=semantic_runtime_code_version(), escalated_by="private_fix_worker")
        if not task.native:
            await ensure_duty_todo(task.event, role=store.owner_role(), task_key=task.key)
    return {"status": "waiting_owner", "task_id": task.key, "delivery": {"status": "page_only"}}


# ----------------------------------------------------------------- 工具入口

async def call_duty_board(db: AsyncSession, *, action: str, **arguments: Any) -> dict[str, Any]:
    if settings.generic_runtime:
        # 通用站心跳由云值班进程记录在已有的状态文件，绝不调用账务批量写口。
        return await store.assigned_task(action, **arguments)
    # 值班每次用任务板（只看不领的预览、领任务、记进度、提问、交结果）就是它的心跳：线上健康检查按这条心跳
    # 判断值班台有没有停（时间用服务器的）。本机定时器每 2 分钟先预览一次、没活不起模型，这一步就是
    # “去看有没有活”，所以预览也记心跳（心跳是运维状态，不是任务板数据：预览仍不改任务板）。
    # 领任务或预览本身报错记成失败。上线合成检查的逐件预览（preview_all）不是值班台在看活，不记心跳。
    if action == "next" and arguments.get("preview_all") is True:
        return await _call_duty_board(db, action=action, **arguments)
    if action == "beat":
        # 本机每小时的定时任务（交开发转议题、修复工）跑成一轮报一声：健康巡检按它看这几项有没有停
        # （Mac 关机、断网、登录失效都会停），停了报“本机定时任务停了”异常。值班台自己的心跳照旧由 next 记。
        job = str(arguments.get("job") or "")
        if job not in ("dev_handoffs", "private_fix"):
            raise ValueError("beat 的 job 只能是 dev_handoffs 或 private_fix")
        return await record_duty_desk_consumer_heartbeat(db, succeeded=True, job=job)
    if action == "handoffs":
        # 只读：本机每小时把新交开发的件开成议题（不是值班台在看活，不记心跳）。
        return await dev_handoffs(db, since=arguments.get("since"))
    if action == "fixed":
        # 本机交开发议题任务报议题已修好上线（不是值班台在看活，不记心跳）。
        return await mark_fixed(db, task_key=str(arguments.get("task_key") or ""), issue=arguments.get("issue"),
                                commit=arguments.get("commit"))
    if action == "escalate":
        # 修复工修不好时转问本企业管理员（不是值班台在看活，不记心跳）。
        result = await escalate_handoff(db, task_key=str(arguments.get("task_key") or ""),
                                        question=str(arguments.get("question") or ""),
                                        suggestions=arguments.get("suggestions"))
        await db.commit()
        return result
    try:
        result = await _call_duty_board(db, action=action, **arguments)
    except Exception as exc:
        if action == "next":
            await db.rollback()
            await record_duty_desk_consumer_heartbeat(db, succeeded=False, failure_category="next_failed", error=str(exc))
            await db.commit()
        raise
    if errors := result.get("source_errors"):
        await record_duty_desk_consumer_heartbeat(db, succeeded=False, failure_category="next_failed", error="；".join(errors))
    else:
        await record_duty_desk_consumer_heartbeat(db, succeeded=True)
    await db.commit()
    return result


async def _call_duty_board(db: AsyncSession, *, action: str, **arguments: Any) -> dict[str, Any]:
    if action == "next":
        return await next_task(db, preview=arguments.get("preview") is True,
                               preview_all=arguments.get("preview_all") is True)
    handlers = {"note": add_note, "ask": ask_owner, "finish": finish_task, "rerun": rerun_with_hint}
    if action not in handlers:
        raise ValueError(f"action must be one of {['next', *handlers]}")
    allowed = {
        "note": ("note", "release"), "ask": ("question", "suggestions"),
        "finish": ("outcome", "summary", "readback", "related_reply_id", "dev_level", "owner_notice", "same_as"), "rerun": ("hint", "review_id", "source_message_ids"),
    }[action]
    return await handlers[action](db, task_id=str(arguments["task_id"]), claim_token=str(arguments.get("claim_token") or ""),
                                  **{name: arguments[name] for name in allowed if name in arguments})
