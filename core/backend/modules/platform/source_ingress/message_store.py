"""群消息记在 ERPNext 自带的往来记录（Communication）上：一条群消息就是一条往来记录（消息块读单线）。

和老群消息表一栏对一栏，调用方只换取法、不换用法：
- 消息号 ``id``：来源键 ``opening:wechat_messages:<号>``（和整库搬迁写进去的同一种写法），新消息接着最大号往下排；
- 群名＝标题、发送人＝发送人姓名、正文＝内容（按网页写法存，取出还原）、消息时间＝往来时间（北京时间原样，和搬迁一样）；
- 存档消息号＝自带的消息号栏；
- 读单状态＝扩展包加的隐藏栏 ``bizhub_read_state``（13 种，自带状态只有四个值装不下）；
- 消息种类、原图地址和指纹、采集时刻、读出的类型和投影＝隐藏栏 ``bizhub_read_result``（JSON）。
时间口径（12-08 定，#3880）：``wechat_timestamp`` 是消息时间，北京时间（业务时间）不带时区；``collected_at`` 是采集时刻，
世界时不带时区（收件时记 ``utc_now()``；没记的旧消息用建单时刻 ``creation`` 兜底，账本存的是本地时间，读出时换成世界时）。
两者要放在一起排序、比较、显示（“消息时间，缺了用采集时刻”）一律用 ``occurred_at``；按消息时间筛（``since``/``until``）
给业务时间；按采集时刻筛（``collected_since``）给世界时，和 ``collected_at`` 同一种（账本建单时刻是本地时间，筛时这里换）。
自带状态栏跟着读单结论走（已挂单＝已入账／已结＝不用记／打开），页面和第二条线只看自带状态。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），做法和值班台待办同一处
（``platform.message_operations.duty_todo_store``）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape, unescape
from itertools import batched
from typing import Any, Callable, Iterable, Mapping

from backend.kernel.runtime.public import business_time, decode_comment_payload, utc_time
from backend.timeutils import utc_now

UNKNOWN_SENDER_NAME = "未知成员"


def verified_sender(sender: str | None) -> str:
    value = (sender or "").strip().casefold()
    return "" if value == UNKNOWN_SENDER_NAME else value


async def verify_ingress_user() -> None:
    from backend.config import settings

    client = _ledger()
    try:
        if await client.read_method_get("frappe.auth.get_logged_user") != settings.erpnext_ingress_user:
            raise PermissionError("收件账号与配置不符")
        if settings.generic_runtime and intake_sources():
            companies = await client.read_method_get("frappe.client.get_list", doctype="Company",
                                                     fields='["name"]', limit_page_length=2)
            if not isinstance(companies, list) or len(companies) != 1 or companies[0].get("name") != settings.erpnext_company:
                raise PermissionError("收件账号须限定在本公司")
    finally:
        await client.close()


DOCTYPE = "Communication"
KEY_PREFIX = "opening:wechat_messages:"
STATE_FIELD = "bizhub_read_state"
RESULT_FIELD = "bizhub_read_result"
_FIELDS = ["name", "bizhub_source_key", "subject", "sender_full_name", "content", "communication_date", "creation",
           "message_id", "status", "modified", STATE_FIELD, RESULT_FIELD]
_LIGHT_FIELDS = [field for field in _FIELDS if field != "content"]
# 读完的消息先看本条来源的正式结论；没有结论时，保留原单挂接和“不用记”的读法。
_DONE_STATES = frozenset({"parsed", "reviewed", "imported", "pending_fulfillment"})
_CLOSED_STATES = frozenset({"skipped", "recalled", "ignored", "not_needed"})
# 读坏了（技术隔离、失败）的读单状态：和值班台“读坏了”口（agent_runtime ``READ_FAILURE_STATES``）同一份。
# 这两种状态下已挂上正式单据的，值班台按“已挂单”不派活，状态也认“已挂单”（见 ``closure_status``）。
_FAILED_STATES = frozenset({"semantic_quarantined", "failed"})
IGNORE_TYPE = "ignore"
_INSERT_ATTEMPTS = 5
_SELF_UNRESOLVED_COVERAGE = frozenset({
    "pending", "running", "promotion_running", "awaiting_owner_apply",
    "retry_pending", "review_pending", "quarantined", "promotion_quarantined",
})
_SETTLED_COVERAGE = frozenset({"ignored", "not_needed", "not_business"})
_IGNORED_TYPES = frozenset({IGNORE_TYPE, "growth_image_ignored", "ignored", "not_needed", "source_reference"})
# 被新批次替换、取消的读单批次：不参与判定，只在批次单据的修改记录里留痕。
_RETIRED_BATCH_STATUSES = ("superseded", "cancelled")
_QUEUE_PENDING_STATES = frozenset({"agent_pending", "pending"})
_TARGETED_REPROCESS_QUEUE_REASONS = frozenset({
    "business_agent_semantic_persisted_cluster_reprocess",
    "business_agent_semantic_source_set_reprocess",
    "deterministic_trivial_acknowledgement_recovery",
})
_DUTY_EVENT_WECHAT_PREFIX = "duty:event:wechat:"
_DUTY_EVENT_ATTR = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_OVERDUE_STALL_MINUTES = 20
# 读单批次（BizHub Read Batch）状态：跑完了的（成单、转待审、部分隔离，之后由待审单和值班台接着办），
# 整批技术隔离的；其余（pending、running、retry_pending、awaiting_owner_apply、promotion_running）是没跑完。
_BATCH_FINISHED_STATUSES = frozenset({"completed", "completed_with_quarantine", "review_pending"})
_BATCH_FAILED_STATUSES = frozenset({"quarantined", "promotion_quarantined"})
_OVERDUE_HARD_CAP_MINUTES = 60


class MessageStoreUnavailable(RuntimeError):
    """ERPNext 读写不通：这一轮不收、不读，下次再来（不许退回老库）。"""


class OriginalMismatch(MessageStoreUnavailable):
    """原件核验不符，重传不能解决。"""


class MessageNumberTaken(MessageStoreUnavailable):
    """照老号补历史时这个号已被占、或这条存档号已记在别的号上：拦下交人看，不换号。"""


@dataclass
class SourceMessage:
    """一条群消息。属性名和老群消息表的栏一样。"""

    id: int
    name: str = ""
    source_message_id: str | None = None
    group_name: str = ""
    sender: str = ""
    msg_type: str = "text"
    content: str | None = None
    image_paths_json: str | None = None
    wechat_timestamp: datetime | None = None
    collected_at: datetime | None = None
    parsed_type: str | None = None
    parsed_data_json: str | None = None
    parse_status: str = "pending"
    parse_confidence: float | None = None
    links: list[tuple[str, str]] = field(default_factory=list)
    # 收件时核过的原图：路径、指纹、字节数、核对结果（原来记在存档影子库里，“认原图是不是存档原件”靠它）。
    media: list[dict[str, Any]] = field(default_factory=list)
    modified: str | None = None
    source: dict[str, Any] = field(default_factory=dict)

    @property
    def occurred_at(self) -> datetime | None:
        """消息时间（北京时间），缺了用采集时刻换成北京时间：两种时刻放在一起比之前都经这里。"""
        return self.wechat_timestamp or business_time(self.collected_at)

    @property
    def image_paths(self) -> list[str]:
        try:
            paths = json.loads(self.image_paths_json or "[]")
        except ValueError:
            return []
        return [str(path) for path in paths if path] if isinstance(paths, list) else []


def source_key(message_id: int) -> str:
    return f"{KEY_PREFIX}{int(message_id)}"


def message_number(key: Any) -> int | None:
    text = str(key or "")
    if not text.startswith(KEY_PREFIX):
        return None
    tail = text[len(KEY_PREFIX):].split(":", 1)[0]
    return int(tail) if tail.isdigit() else None


# 已办完时用来分“已入账／不用记”的正式结论（展示摘要回读到的），不用它判办没办完。
def _formal_kind(payload: dict[str, Any]) -> str | None:
    formal = payload.get("formal_status") or (payload.get("formal_result") or {}).get("status")
    written = formal in {"recorded", "partial_review"} or payload.get("content_status") == "formal_or_reviewed" \
        or bool((payload.get("formal_result") or {}).get("sections"))
    if formal in {"partial_review", "review_pending", "technical_failure"}:
        # 整包还有没办完的（兄弟待审、技术失败）：有已写的算“部分已写”，不当整包已入账。
        return "partial_review" if written else formal
    shared = len((payload.get("event_package") or {}).get("source_ids") or []) > 1
    if written and (formal != "recorded" or shared):
        # 有已写内容但整包结论不是“已记”，或这份摘要是几条消息共用的：只在本条自己结案时算入账。
        return "written"
    return formal or None


def closure_status(read_state: str | None, *, linked: bool, parsed_type: str | None = None,
                   coverage: str | None = None, open_review: bool = False, formal: str | None = None,
                   prior: str | None = None, ever_batched: bool = True) -> str:
    """这条群消息办完没有（往来记录自带状态 Open／Linked／Closed）：全系统只在这一处判。

    为什么（所有者 12-17 事项 #356：“同一事实只准一处真判定”）：以前页面、巡检、展示摘要各按存下的副本再算一遍，
    批次被替换后副本没人重算，已审结的消息一直报“群消息没读完”（12-07 20799/20826、#4210、12-17 21045 #4577 三次）。
    现在办没办完只看现读的事实：读单状态、挂单、最新一个没被替换的读单批次里本条成员的结案结果（``coverage``）、
    本条自己还开着的待审（``open_review``）。展示摘要里的正式结论（``formal``）只在已办完后分“已入账／不用记”。
    同包兄弟没办完不把本条拉回 Open（#4210）。被替换的批次天然不算（所有者 12-17：旧批次只在修改记录里留痕）。
    ``prior`` 是往来记录现存的状态，``ever_batched`` 是本条进没进过任何读单批次（含被替换的），只用来认批次制度以前的老消息。"""
    if read_state in _CLOSED_STATES:
        return "Closed"
    # 本条已在 ERPNext 挂上业务单据就是已入账，同包别的消息没办完也不改（2026-12-11 20928 事故）。
    # 读坏了（技术隔离）但单据已写成挂上的也一样：值班台“读坏了”口按“已挂单”不派活，这里若还判“打开”，
    # 就没人办、巡检一直报“没读完”（事项 #404：12-18 21072/21073 写成发货单后回读没对上被整批隔离）。
    # 隔离这件防线照旧记在读单状态和批次上，只是消息状态和值班台同一口径。
    if linked and (read_state in _DONE_STATES or read_state in _FAILED_STATES):
        return "Linked"
    if read_state not in _DONE_STATES:
        return "Open"
    if open_review or coverage in _SELF_UNRESOLVED_COVERAGE:
        return "Open"
    if coverage in _SETTLED_COVERAGE or formal in {"ignored", "not_needed"}:
        return "Closed"
    # 本条结案、整包有正式记录（含部分已写、兄弟还在审）；或本条不在任何在用批次里、整包已正式写入。
    if (coverage == "completed" and formal in {"recorded", "partial_review", "written"}) or (coverage is None and formal == "recorded"):
        return "Linked"
    # 读完了、本条结案，结论是“没形成正式事实”（如图片看过、无新业务）：结案。
    if (coverage == "completed" and formal == "no_formal_fact") or parsed_type in _IGNORED_TYPES:
        return "Closed"
    # 批次制度以前就办完的老消息（12-18 #4603 预演：整年重算会把 2716 条这样的已结案错翻成“打开”）：
    # 从没进过任何读单批次、本条没有待审、也没挂上单，现读的事实判不出办没办完，存着的“已结案”是唯一证据，保留。
    # 进过批次（哪怕后来被替换）的、有待审或新挂单的，都照上面现读的事实判。
    if prior == "Closed" and coverage is None and not ever_batched:
        return "Closed"
    return "Open"


async def closure_inputs(numbers: Iterable[int], communications: Mapping[int, str] | None = None,
                         ) -> tuple[dict[int, str], set[int], dict[int, str | None], set[int]]:
    """``closure_status`` 要现读的四样：每条在最新未替换批次里的结案结果、本条还开着待审的消息号、
    （给了往来记录名时）展示摘要回读的正式结论、进过任何读单批次（含被替换的）的消息号。"""
    ids = sorted({int(number) for number in numbers if int(number) > 0})
    open_reviews = await _open_review_ids(ids)
    coverage = {number: str(member.coverage_status or "") for number, (member, _batch) in (await _latest_batches(ids)).items()}
    formal: dict[int, str | None] = {}
    if communications:
        payloads = await _latest_presentations(dict(communications))
        formal = {number: _formal_kind(payloads.get(number, {})) for number in communications}
    return coverage, open_reviews, formal, set(coverage) | await _ever_batched(set(ids) - set(coverage))


async def _open_review_ids(ids: Iterable[int]) -> set[int]:
    """这些消息里本条还开着待审的消息号。一张待审管主消息和它 source_refs 列的同批补图；开着的待审不多，一次取全再按消息号认。"""
    from backend.modules.platform.agent_runtime.public import review_todo_store

    found: set[int] = set()
    for review in await review_todo_store.list_reviews(review_todo_store.WECHAT, statuses=("pending", "review_failed")):
        refs = (str(ref) for ref in _json_dict(review.suggested_data_json).get("source_refs") or ())
        found.update(int(ref[7:]) for ref in refs if ref.startswith("wechat:") and ref[7:].isdigit())
        if review.wechat_message_id is not None:
            found.add(int(review.wechat_message_id))
    return found & set(ids)


async def _latest_batches(ids: Iterable[int]) -> dict[int, tuple[Any, Any]]:
    """每条消息最新进的那一个读单批次：消息号 →（本条成员, 批次）。被替换、取消的批次不算（只在修改记录里留痕）。"""
    from backend.modules.platform.agent_runtime.public import source_cluster_store

    latest: dict[int, tuple[Any, Any]] = {}
    for chunk in batched(sorted(set(ids)), 200):
        # 每条来源按批次新到旧排好，第一条就是它最新进的那一批。
        for member, batch in await source_cluster_store.source_history(
                source_kind="wechat", source_ids=chunk, exclude_statuses=_RETIRED_BATCH_STATUSES):
            if str(member.source_id).isdecimal():
                latest.setdefault(int(member.source_id), (member, batch))
    return latest


async def _ever_batched(ids: Iterable[int]) -> set[int]:
    """这些消息里进过任何读单批次（含被替换、取消的）的消息号：只查成员，不取批次。"""
    from backend.modules.platform.agent_runtime.public import source_cluster_store

    found: set[int] = set()
    for chunk in batched(sorted(set(ids)), 200):
        found.update(int(member.source_id) for member in await source_cluster_store.list_members(
            source_kind="wechat", source_ids=chunk) if str(member.source_id).isdecimal())
    return found


async def closures(items: Iterable[tuple[int, str, str | None, str | None, bool, str | None]],
                   evidence: dict[int, dict[str, Any]] | None = None) -> dict[int, str]:
    """成批判：``items`` 每项（消息号, 往来记录名, 读单状态, 读出的类型, 已挂单, 现存状态）→ 消息号: ``closure_status``。
    只有读完、没挂单的才要现读批次、待审和正式结论；给了 ``evidence`` 就把这些现读的依据按消息号记进去。"""
    items = list(items)
    wanted = {item[0]: item[1] for item in items if item[2] in _DONE_STATES and not item[4]}
    coverage, reviews, formal, seen = await closure_inputs(wanted, wanted) if wanted else ({}, set(), {}, set())
    if evidence is not None:
        evidence.update({number: {"coverage": coverage.get(number), "open_review": number in reviews,
                                  "batched": number in seen} for number in wanted})
    return {number: closure_status(state, linked=linked, parsed_type=parsed_type, coverage=coverage.get(number),
                                   open_review=number in reviews, formal=formal.get(number), prior=prior,
                                   ever_batched=number in seen)
            for number, _name, state, parsed_type, linked, prior in items}


async def _latest_presentations(communications: dict[int, str]) -> dict[int, dict[str, Any]]:
    from .business_message_presentations import latest_communication_presentations, persisted_presentation_payload

    payloads = {}
    for batch in batched(communications.items(), 200):
        rows = await latest_communication_presentations("wechat", dict(batch))
        payloads.update({number: persisted_presentation_payload(row) for number, row in rows.items()})
    return payloads


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger():
    from .ingress_policy import ingress_client
    return ingress_client(_operations("ErpClient"))


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _wall(value: datetime | None) -> str | None:
    return value.replace(tzinfo=None).isoformat(sep=" ") if value else None


def _plain(html: Any) -> str | None:
    if html is None:
        return None
    text = str(html).replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    return unescape(text)


def _html(text: str | None) -> str | None:
    return escape(text).replace("\n", "<br>") if text is not None else None


def _result(row: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(row.get(RESULT_FIELD) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _record(row: dict[str, Any], links: Iterable[tuple[str, str]] = ()) -> SourceMessage | None:
    number = message_number(row.get("bizhub_source_key"))
    if number is None:
        return None
    data = _result(row)
    images = data.get("image_paths")
    source = data["source"] if isinstance(data.get("source"), dict) else {}
    # 原生收信不改标题和发件人栏（人在 ERPNext 里照常看邮件），收件组和发件标识只记在读单结果里。
    adopted = _adopted_mail(source)
    return SourceMessage(
        id=number, name=str(row.get("name") or ""), source_message_id=row.get("message_id") or None,
        group_name=DIRECT_GROUP if adopted else str(row.get("subject") or ""),
        sender=str(source.get("sender") or "") if adopted else str(row.get("sender_full_name") or ""),
        msg_type=str(data.get("msg_type") or ("text" if row.get("content") else "image")),
        # 原生邮件交读单的是去掉网页标签、截到 4000 字的正文（同直投说明上限）：整封长信原样留在 ERPNext，
        # 不让一封长信超出单次读单预算、每轮读单失败卡住后面的直投。
        content=str(source.get("note") or "") if adopted else _plain(row.get("content")),
        image_paths_json=json.dumps(images, ensure_ascii=False) if isinstance(images, list) and images else None,
        wechat_timestamp=_when(row.get("communication_date")),
        collected_at=_when(data.get("collected_at")) or utc_time(_when(row.get("creation"))),
        parsed_type=data.get("parsed_type"), parsed_data_json=data.get("parsed_data_json"),
        parse_status=str(row.get(STATE_FIELD) or data.get("parse_status") or "imported"),
        parse_confidence=data.get("parse_confidence"), links=list(links),
        media=[item for item in data.get("media") or [] if isinstance(item, dict)],
        modified=row.get("modified"),
        source=source,
    )


def read_result_text(message: SourceMessage) -> str:
    """“读单结果”栏的固定写法（键排序）：按读出的类型筛、补历史比对都靠它一字不差。"""
    return json.dumps({
        **({"source": message.source} if message.source else {}),
        "msg_type": message.msg_type, "image_paths": message.image_paths,
        "collected_at": message.collected_at.isoformat() if message.collected_at else None,
        "parsed_type": message.parsed_type, "parsed_data_json": message.parsed_data_json,
        "parse_confidence": message.parse_confidence, "media": message.media,
    }, ensure_ascii=False, sort_keys=True)


async def _list(filters: list, *, order_by: str = "creation asc, name asc", limit: int | None = None,
                fields: list[str] | None = None) -> list[dict[str, Any]]:
    """给了条数就让 ERPNext 只回这么多条（自带列表接口的 ``limit_page_length``），不整份读回再截。"""
    try:
        erp = _ledger()
        try:
            rows = await erp.list_pages(DOCTYPE, fields=fields or _FIELDS, filters=filters,
                                        order_by=order_by, limit=limit)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息读不到：{exc}") from exc
    return rows


async def _count(filters: list) -> int:
    try:
        erp = _ledger()
        try:
            value = await erp.read_method("frappe.client.get_count", doctype=DOCTYPE, filters=filters)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息数不出：{exc}") from exc
    return int(value or 0)


async def _links(names: list[str]) -> dict[str, list[tuple[str, str]]]:
    """挂了哪些单：自带挂接子表，加上自带的单一挂接（``reference_doctype``／``reference_name``，只挂一张时写在这里）。"""
    found: dict[str, list[tuple[str, str]]] = {name: [] for name in names}
    if not names:
        return found
    wanted = sorted(set(names))
    try:
        erp = _ledger()
        try:
            rows = await erp.list("Communication Link", parent=DOCTYPE,
                                  fields=["parent", "link_doctype", "link_name"],
                                  filters=[["parent", "in", wanted]])
            references = await erp.list(DOCTYPE, fields=["name", "reference_doctype", "reference_name"],
                                        filters=[["name", "in", wanted], ["reference_doctype", "is", "set"]], live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息挂接读不到：{exc}") from exc
    for row in rows:
        found.setdefault(str(row["parent"]), []).append((str(row["link_doctype"]), str(row["link_name"])))
    for row in references:
        pair = (str(row["reference_doctype"]), str(row.get("reference_name") or ""))
        if pair[1] and pair not in found.setdefault(str(row["name"]), []):
            found[str(row["name"])].append(pair)
    return found


async def _records(rows: list[dict[str, Any]], *, with_links: bool) -> list[SourceMessage]:
    links = await _links([str(row["name"]) for row in rows]) if with_links else {}
    return [message for row in rows if (message := _record(row, links.get(str(row["name"]), ()))) is not None]


async def get_message(message_id: int, *, with_links: bool = False) -> SourceMessage | None:
    rows = await _list([["bizhub_source_key", "=", source_key(message_id)]])
    found = await _records(rows, with_links=with_links)
    return found[0] if found else None


async def get_messages(message_ids: Iterable[int], *, with_links: bool = False) -> dict[int, SourceMessage]:
    keys = sorted({source_key(number) for number in message_ids if int(number) > 0})
    if not keys:
        return {}
    rows = await _list([["bizhub_source_key", "in", keys]])
    return {message.id: message for message in await _records(rows, with_links=with_links)}


def _filters(*, groups: Iterable[str] | None = None, group_contains: str | None = None,
             states: Iterable[str] | None = None, since: datetime | None = None, until: datetime | None = None,
             collected_since: datetime | None = None,
             source_message_ids: Iterable[str] | None = None, parsed_type: str | None = None,
             exclude_states: Iterable[str] | None = None, content_contains: str | None = None) -> list | None:
    """查群消息的条件；某一项给了空集合（一定查不到）返回 None。"""
    filters: list = [["bizhub_source_key", "like", KEY_PREFIX + "%"]]
    if groups is not None:
        names = sorted({str(name) for name in groups if name})
        if not names:
            return None
        filters.append(["subject", "in", names])
    if group_contains:
        filters.append(["subject", "like", f"%{group_contains}%"])
    if states is not None:
        wanted = sorted({str(state) for state in states if state})
        if not wanted:
            return None
        filters.append([STATE_FIELD, "in", wanted])
    if exclude_states:
        filters.append([STATE_FIELD, "not in", sorted({str(state) for state in exclude_states if state})])
    if parsed_type:
        # “读单结果”按固定写法存（键排序、冒号后一个空格），按读出的类型筛就是按这一段文字筛。
        filters.append([RESULT_FIELD, "like", "%" + json.dumps({"parsed_type": parsed_type}, ensure_ascii=False)[1:-1] + "%"])
    if content_contains:
        # 正文按网页写法存：按同样写法转过再比。
        filters.append(["content", "like", f"%{_html(content_contains)}%"])
    if since is not None:
        filters.append(["communication_date", ">=", _wall(since)])
    if until is not None:
        filters.append(["communication_date", "<", _wall(until)])
    if collected_since is not None:
        filters.append(["creation", ">=", _wall(business_time(collected_since))])
    if source_message_ids is not None:
        ids = sorted({str(value) for value in source_message_ids if value})
        if not ids:
            return None
        filters.append(["message_id", "in", ids])
    return filters


async def list_messages(*, groups: Iterable[str] | None = None, group_contains: str | None = None,
                        states: Iterable[str] | None = None, exclude_states: Iterable[str] | None = None,
                        parsed_type: str | None = None, content_contains: str | None = None,
                        since: datetime | None = None, until: datetime | None = None,
                        collected_since: datetime | None = None, source_message_ids: Iterable[str] | None = None,
                        newest_first: bool = False, limit: int | None = None,
                        with_links: bool = False, with_content: bool = True) -> list[SourceMessage]:
    """按群（或群名包含某几个字）、读单状态（或排除几种）、读出的类型、消息时间（含 since、不含 until）、采集时刻、存档号查群消息；
    都不给就是全部群消息（慎用）。给了 ``limit`` 只回最前面这么多条；``with_content=False`` 不拉正文大栏位。"""
    filters = _filters(groups=groups, group_contains=group_contains, states=states, since=since, until=until,
                       collected_since=collected_since, source_message_ids=source_message_ids,
                       parsed_type=parsed_type, exclude_states=exclude_states, content_contains=content_contains)
    if filters is None:
        return []
    disabled = []
    if groups is not None and DIRECT_GROUP in set(groups) and states is not None:
        # 按状态取收件（读单队列）只列当前启用渠道：停用渠道留下的待读件占满一页会把后面的直投挤出去。
        disabled = [[RESULT_FIELD, "not like", "%" + json.dumps({"channel": channel})[1:-1] + "%"]
                    for channel in sorted(INTAKE_CHANNELS - intake_sources())]
        filters = filters + disabled
    direction = "desc" if newest_first else "asc"
    rows = await _list(
        filters,
        order_by=f"communication_date {direction}, creation {direction}",
        limit=limit,
        fields=_FIELDS if with_content else _LIGHT_FIELDS,
    )
    if groups is not None and DIRECT_GROUP in set(groups):
        adopted = _filters(group_contains=group_contains, states=states, since=since, until=until,
                           collected_since=collected_since, source_message_ids=source_message_ids,
                           parsed_type=parsed_type, exclude_states=exclude_states, content_contains=content_contains)
        extra = await _list(adopted + _ADOPTED_FILTERS + disabled, order_by=f"communication_date {direction}, creation {direction}",
                            limit=limit, fields=_FIELDS if with_content else _LIGHT_FIELDS)
        seen = {row["name"] for row in rows}
        rows = sorted(rows + [row for row in extra if row["name"] not in seen],
                      key=lambda row: (str(row.get("communication_date") or ""), str(row.get("creation") or "")),
                      reverse=newest_first)[:limit or None]
    found = await _records(rows, with_links=with_links)
    # 文字匹配里下划线算通配，按读出的类型再精确核一遍。
    return [message for message in found if message.parsed_type == parsed_type] if parsed_type else found


async def count_messages(*, groups: Iterable[str] | None = None, group_contains: str | None = None,
                         states: Iterable[str] | None = None, since: datetime | None = None,
                         until: datetime | None = None, collected_since: datetime | None = None) -> int:
    """只数条数，不取正文（大屏、待读数这类）。条件同 ``list_messages``。"""
    filters = _filters(groups=groups, group_contains=group_contains, states=states, since=since, until=until,
                       collected_since=collected_since)
    if filters is None:
        return 0
    total = await _count(filters)
    if groups is not None and DIRECT_GROUP in set(groups):
        total += await _count(_filters(group_contains=group_contains, states=states, since=since, until=until,
                                       collected_since=collected_since) + _ADOPTED_FILTERS)
    return total


def _utc_when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _positive_source_ints(value: Any) -> set[int]:
    items = value if isinstance(value, (list, tuple, set)) else [value]
    result: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        text = str(item or "").strip()
        if text.startswith("wechat:"):
            text = text[len("wechat:"):]
        if text.isdigit():
            number = int(text)
            if number > 0:
                result.add(number)
    return result


_RECALLED_STATES = frozenset({"recalled", "recalled_review"})


def _is_recalled_message(message: SourceMessage) -> bool:
    return (
        str(message.parse_status or "").strip() in _RECALLED_STATES
        or str(message.parsed_type or "").strip() == "source_recall"
    )


def _duty_event_wechat_ids(todo: dict[str, Any]) -> set[int]:
    """从值班台按事件合并的 Open ToDo（duty:event:wechat:<锚点号>）提取当前接管的群消息号。

    为什么不无条件把待办 key 后缀锚点号并入（#4210）：值班台允许新批次沿用旧待办编号（duty_board._by_task），
    说明块 data-bizhub-duty-event 里记着当前实际成员（source_id / batch / members）；
    有说明块时只认说明块里的当前成员，免得沿用的旧锚点号被永久遮住，仅当无说明块时兜底认 key 后缀。
    """
    key = str(todo.get("bizhub_todo_key") or "").strip()
    if not key.startswith(_DUTY_EVENT_WECHAT_PREFIX):
        return set()
    covered: set[int] = set()
    match = _DUTY_EVENT_ATTR.search(str(todo.get("description") or ""))
    if match:
        try:
            event = decode_comment_payload(match.group(1))
        except ValueError:
            event = None
        if isinstance(event, dict):
            for field_name in ("source_id", "source_ref", "batch"):
                covered.update(_positive_source_ints(event.get(field_name)))
            for member in event.get("members") or ():
                if isinstance(member, dict):
                    for field_name in ("source_id", "source_ref", "batch"):
                        covered.update(_positive_source_ints(member.get(field_name)))
    if not covered:
        tail = key[len(_DUTY_EVENT_WECHAT_PREFIX):].split(":", 1)[0]
        if tail.isdigit() and int(tail) > 0:
            covered.add(int(tail))
    return covered


def _is_targeted_reprocess_payload(payload: dict[str, Any]) -> bool:
    queue_reason = str(payload.get("queue_reason") or "").strip()
    if queue_reason == "source_recall_cluster_reprocess":
        return True
    if queue_reason not in _TARGETED_REPROCESS_QUEUE_REASONS:
        return False
    audit = payload.get("reprocess_audit")
    return isinstance(audit, dict) and bool(str(audit.get("actor") or "").strip())


def _queue_time_utc(row: dict[str, Any], data: dict[str, Any], parsed_payload: dict[str, Any]) -> datetime | None:
    """队列真实入队时刻（世界时无时区）：优先 queued_at，其次 collected_at/creation，最后消息时间。"""
    return (
        _utc_when(parsed_payload.get("queued_at"))
        or _utc_when(data.get("collected_at"))
        or utc_time(_when(row.get("creation")))
        or utc_time(_when(row.get("communication_date")))
    )


async def unresolved_open_messages(
    *,
    groups: Iterable[str],
    received_since: datetime,
    now_utc: datetime | None = None,
    group_quiet_seconds: Mapping[str, int] | None = None,
    group_agent_names: Mapping[str, str] | None = None,
    group_business_date_resolvers: Mapping[str, Callable[[SourceMessage], str | None]] | None = None,
    active_agent_names: Iterable[str] = (),
    overdue_minutes: int = _OVERDUE_STALL_MINUTES,
    hard_cap_minutes: int = _OVERDUE_HARD_CAP_MINUTES,
) -> list[int]:
    """“群消息没读完”只报读单真没跑完的群消息（事项 #404，所有者 12-18 批方案一）：

    1. 排队超过 20 分钟还没进读单批次（同一发送人静默期内、读单员持有效租约在跑别的批次时队伍在动，不算；
       排队满 60 分钟不论如何都报）；
    2. 进了批次，批次停在没跑完的状态（等跑、在跑、等重试、等负责方执行）、没有有效租约超过 20 分钟；
    3. 整批技术隔离（``quarantined``）没被更新的批次接替，超过 20 分钟。
    进了批次且批次已跑完（成单、转待审、部分隔离）的一律不报：之后要人办的由待审单、值班台“读坏了”接着办，
    不再按单条消息的挂单、展示摘要、覆盖结果倒推（#3153～#4581 九次修的都是那一支，倒推一处没跟上就假报）。
    本条正等人审、值班台已接手的照旧不报。被替换、取消的批次不算（所有者 12-17：只在修改记录里留痕）。
    为什么不按 creation、往来记录挂接窄过滤（#4210）：重排老消息的 creation 是几小时前，值班台合并待办不挂往来记录。
    """
    filters = _filters(groups=groups)
    if filters is None:
        return []
    rows = await _list(
        [*filters, ["status", "=", "Open"], ["sent_or_received", "=", "Received"],
         ["modified", ">=", _wall(received_since)]],
        fields=["name", "bizhub_source_key", "subject", "sender_full_name",
                "communication_date", "creation", "modified", STATE_FIELD, RESULT_FIELD],
    )
    candidates = {number: row for row in rows if (number := message_number(row["bizhub_source_key"])) is not None}
    if not candidates:
        return []
    current_utc = (
        now_utc.astimezone(timezone.utc).replace(tzinfo=None)
        if now_utc is not None and now_utc.tzinfo is not None
        else (now_utc or utc_now())
    )
    overdue_seconds = max(0, int(overdue_minutes)) * 60
    hard_cap_seconds = max(overdue_seconds, int(hard_cap_minutes) * 60)
    quiet_by_group = group_quiet_seconds or {}
    agent_by_group = group_agent_names or {}
    resolvers_by_group = group_business_date_resolvers or {}
    active_agents = {str(name) for name in active_agent_names if name}

    reviewed_open = await _open_review_ids(candidates)
    batches = await _latest_batches(candidates)
    erp = _ledger()
    try:
        todos = await erp.list(
            "ToDo",
            fields=["reference_type", "reference_name", "bizhub_todo_key", "description"],
            live=True,
            filters=[["status", "=", "Open"]],
            or_filters=[
                ["reference_name", "in", [str(row["name"]) for row in candidates.values()]],
                ["bizhub_todo_key", "like", _DUTY_EVENT_WECHAT_PREFIX + "%"],
            ],
        )
    finally:
        await erp.close()
    waiting = {str(todo["reference_name"]) for todo in todos
               if todo.get("reference_type") == DOCTYPE and todo.get("reference_name")}
    duty_covered_ids: set[int] = set()
    for todo in todos:
        duty_covered_ids.update(_duty_event_wechat_ids(todo))

    def stale(since: datetime | None) -> bool:
        return since is not None and (current_utc - since).total_seconds() >= overdue_seconds

    # 还在排队、没进批次的：按 (业务日, 群, 发送人) 算每个待读流最新入队时刻，
    # 与 group_agent_runtime_service 的同簇静默边界保持完全一致。
    queued: dict[int, tuple[datetime, str, str, str, bool]] = {}
    stream_latest_queue_time: dict[tuple[str, str, str], datetime] = {}
    for number, row in candidates.items():
        data = _result(row)
        if row.get("subject") == DIRECT_GROUP and (data.get("source") or {}).get("media_status") != "ready":
            continue
        if str(row.get(STATE_FIELD) or data.get("parse_status") or "").strip() not in _QUEUE_PENDING_STATES:
            continue
        parsed_payload = _json_dict(data.get("parsed_data_json"))
        queue_time = _queue_time_utc(row, data, parsed_payload)
        batch = batches.get(number, (None, None))[1]
        if queue_time is None or (batch is not None and batch.created_at is not None and batch.created_at >= queue_time):
            continue  # 已进了这次排队之后建的批次：按批次判
        group_name = str(row.get("subject") or "")
        sender = str(row.get("sender_full_name") or "")
        record = _record(row)
        resolver = resolvers_by_group.get(group_name)
        business_date = str(resolver(record) or "") if resolver is not None and record is not None else ""
        if not business_date:
            business_date = str(parsed_payload.get("business_date") or "").strip()
        if not business_date:
            comm_dt = _when(row.get("communication_date")) or business_time(queue_time)
            business_date = comm_dt.date().isoformat() if comm_dt is not None else ""
        is_targeted = _is_targeted_reprocess_payload(parsed_payload)
        queued[number] = (queue_time, business_date, group_name, sender, is_targeted)
        if not is_targeted:
            stream_key = (business_date, group_name, sender)
            if stream_key not in stream_latest_queue_time or queue_time > stream_latest_queue_time[stream_key]:
                stream_latest_queue_time[stream_key] = queue_time

    overdue: list[int] = []
    for number, row in candidates.items():
        # 本条正等人审（含同批补图共用主消息那张待审）、值班台已接手的，交给待审单和值班台，不算卡住。
        if str(row["name"]) in waiting or number in reviewed_open or number in duty_covered_ids:
            continue
        if number in queued:
            queue_time, business_date, group_name, sender, is_targeted = queued[number]
            if (current_utc - queue_time).total_seconds() >= hard_cap_seconds:
                overdue.append(number)
                continue
            quiet_end = queue_time if is_targeted else (
                stream_latest_queue_time.get((business_date, group_name, sender), queue_time)
                + timedelta(seconds=max(0, int(quiet_by_group.get(group_name, 0) or 0))))
            if current_utc < quiet_end or agent_by_group.get(group_name) in active_agents:
                continue
            if (current_utc - quiet_end).total_seconds() >= overdue_seconds:
                overdue.append(number)
            continue
        batch = batches.get(number, (None, None))[1]
        if batch is None:
            # 没进过批次、也不在排队：读完或已结案的不报；停在别的状态（读坏了、等审却没待审）的超时报。
            state = str(row.get(STATE_FIELD) or _result(row).get("parse_status") or "").strip()
            if state not in _DONE_STATES and state not in _CLOSED_STATES and stale(utc_time(_when(row.get("modified")))):
                overdue.append(number)
            continue
        status = str(batch.status or "")
        if status in _BATCH_FINISHED_STATUSES:
            continue
        if status in _BATCH_FAILED_STATUSES:
            if stale(batch.completed_at or batch.updated_at):
                overdue.append(number)
            continue
        # 没跑完：持有效租约就是在跑，不报；租约过了或没人领、超过 20 分钟没动静才报。
        if batch.lease_expires_at is not None and batch.lease_expires_at > current_utc:
            continue
        if stale(batch.updated_at):
            overdue.append(number)
    return overdue


async def group_names(*, contains: str | None = None, limit: int | None = None) -> list[str]:
    """群名去重排序（``contains`` 给了就只要群名包含它的），只取群名一栏。"""
    filters = _filters(group_contains=contains) or []
    rows = await _list(filters, order_by="subject asc", fields=["subject"])
    names = sorted({str(row.get("subject") or "") for row in rows} - {""})
    return names[:limit] if limit else names


async def count_by_state() -> dict[str, int]:
    """每种读单状态各有几条群消息（只取来源键和读单状态两栏）；状态空着的按“已导入”算。"""
    rows = await _list(_filters() or [], fields=["bizhub_source_key", STATE_FIELD])
    counts: dict[str, int] = {}
    for row in rows:
        if message_number(row.get("bizhub_source_key")) is None:
            continue
        state = str(row.get(STATE_FIELD) or "imported")
        counts[state] = counts.get(state, 0) + 1
    return counts


async def next_message_number() -> int:
    """下一个消息号：最新建的那条群消息的号＋1（收件只有一处在写；撞号由来源键唯一约束挡住再取）。"""
    rows = await _list([["bizhub_source_key", "like", KEY_PREFIX + "%"]], order_by="creation desc, name desc",
                       limit=50, fields=["bizhub_source_key"])
    numbers = [number for row in rows if (number := message_number(row.get("bizhub_source_key"))) is not None]
    return (max(numbers) if numbers else 0) + 1


async def find_by_source_message_id(source_message_id: str) -> SourceMessage | None:
    found = await list_messages(source_message_ids=[source_message_id], limit=1)
    return found[0] if found else None


DIRECT_PREFIX = "bizhub:direct:"
DIRECT_GROUP = "bizhub:submissions"
# 通用收件渠道共用同一收件组、串行分号和读单岗位（三方合议 6.2）。直投和三家长连接各建一条往来记录；
# 原生收信（imap）复用 ERPNext 收信时建好的那条往来记录，只补收件号和读单结果，不重插第二张。
INTAKE_CHANNELS = frozenset({"direct", "wecom", "feishu", "dingtalk", "imap"})
LONG_CONNECTION_CHANNELS = frozenset({"wecom", "feishu", "dingtalk"})
_ADOPTED_FILTERS = [["communication_medium", "=", "Email"],
                    [RESULT_FIELD, "like", "%" + json.dumps({"group": DIRECT_GROUP})[1:-1] + "%"]]
_ADOPT_PENDING = "adopt:"
_ALLOWED_SUFFIXES = frozenset({".pdf", ".xml", ".ofd", ".xls", ".xlsx", ".csv", ".wav"})


def _channel_switch_enabled(channel: str, default: bool) -> bool:
    from backend.config import settings

    try:
        data = json.loads(Path(settings.ai_patrol_push_state_path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    val = data.get(f"{channel}_intake") if isinstance(data, dict) else None
    return val if isinstance(val, bool) else default


def intake_sources() -> frozenset[str]:
    """本公司当前启用的通用收件渠道（直投在绑定站点和公司后默认启用；各外部渠道按各自独立热开关与必填配置启用）。"""
    from backend.config import settings

    if not settings.erpnext_site or not settings.erpnext_company:
        return frozenset()
    enabled = {"direct"}
    if _channel_switch_enabled("wecom", bool(settings.wecom_intake_enabled)):
        enabled.add("wecom")
    if _channel_switch_enabled("feishu", bool(settings.feishu_intake_enabled)):
        enabled.add("feishu")
    if _channel_switch_enabled("dingtalk", bool(settings.dingtalk_intake_enabled)):
        enabled.add("dingtalk")
    has_imap = any(item.strip() for item in str(settings.imap_intake_accounts or "").split(",")) and bool(settings.imap_intake_since.strip())
    if has_imap and _channel_switch_enabled("imap", True):
        enabled.add("imap")
    return frozenset(enabled)


def _adopted_mail(source: dict[str, Any]) -> bool:
    return source.get("channel") == "imap" and source.get("group") == DIRECT_GROUP


def ready_for_reader(message: SourceMessage | None) -> bool:
    if not message or _is_recalled_message(message):
        return False
    if message.group_name != DIRECT_GROUP and not (message.source_message_id or "").startswith(DIRECT_PREFIX):
        return not message.source or message.source.get("media_status") == "ready"
    source = message.source
    # 原生收信保留原 Message-ID，唯一性改由账号、原 Message-ID 和原件摘要核（收件时已比对）。
    keyed = (bool(source.get("digest") and source.get("account")) if _adopted_mail(source)
             else (message.source_message_id or "").startswith(DIRECT_PREFIX))
    return bool(message.group_name == DIRECT_GROUP and keyed
                # 只交本公司当前还启用的渠道：停用渠道留下的旧件不进读单，免得读单拒收整轮退避、挡住直投。
                and source.get("channel") in intake_sources() and source.get("sender") == message.sender
                and source.get("media_status") == "ready" and source.get("media")
                and all(entry.get("file") and entry.get("sha256") for entry in source["media"]))


@asynccontextmanager
async def ingress_lock():
    """同机所有通用收件共用数据卷。不能在事件循环线程阻塞等待另一请求。"""
    from filelock import AsyncFileLock
    from backend.config import settings

    root = Path(settings.deploy_path("data"))
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    async with AsyncFileLock(root / "communication.lock", timeout=60):
        yield root / "communication-watermark.json"


async def _highest_number() -> int:
    high = start = 0
    erp = _ledger()
    try:
        while True:
            rows = await erp.read_method("frappe.client.get_list", doctype=DOCTYPE, fields=["bizhub_source_key"],
                                         filters=[["bizhub_source_key", "like", KEY_PREFIX + "%"]],
                                         order_by="name asc", limit_start=start, limit_page_length=500)
            if not isinstance(rows, list):
                raise MessageStoreUnavailable("历史收件水位未核清")
            high = max([high] + [message_number(row["bizhub_source_key"]) or 0 for row in rows])
            if len(rows) < 500:
                return high
            start += len(rows)
    finally:
        await erp.close()


_STALE_PENDING_SECONDS = 600


def _watermark(path: Path, high: int, pending: str = "", reserved: int | None = None) -> None:
    tmp = path.with_suffix(".tmp")
    at = datetime.now(timezone.utc).timestamp() if pending else None
    tmp.write_text(json.dumps(dict(high=high, pending=pending, reserved=reserved, at=at)), encoding="utf-8")
    tmp.replace(path)


async def _insert_serial(message: SourceMessage, path: Path, number: int | None = None) -> SourceMessage:
    external = message.source_message_id
    if not external:
        raise MessageStoreUnavailable("缺少可核对的外部消息号")
    state = json.loads(path.read_text()) if path.exists() else {"high": await _highest_number()}
    high = int(state["high"])
    pending = state.get("pending")
    if pending and pending.startswith(_ADOPT_PENDING):
        high = await _recover_adoption(path, high, pending, state.get("reserved"))
    elif pending:
        previous = await find_by_source_message_id(pending)
        reserved = state.get("reserved")
        if previous and previous.source_message_id == pending and previous.id == reserved:
            high = max(high, previous.id)
            _watermark(path, high)
        elif not previous and reserved and pending == external and number in (None, reserved):
            # 崩溃可能发生在写入前，也可能丢了响应。只在同一个唯一键上恢复同一原件。
            number = reserved
        elif not previous and state.get("at") and (
                datetime.now(timezone.utc).timestamp() - float(state["at"]) > _STALE_PENDING_SECONDS):
            # 占号十分钟后账本里仍没有那条、原件也没再来（企微不重推、投件人换了新号重发）：这个号没落账，放掉。
            # 不放就会让后面所有渠道和直投一直“暂停分号”。持锁期间没有别的写入在途，查不到就是没落。
            _watermark(path, high)
        else:
            if not previous and not state.get("at"):
                _watermark(path, high, pending, reserved)  # 旧格式没记占号时刻：从现在起算
            raise MessageStoreUnavailable("上次收件结果未核清，暂停分号")
    for _ in range(_INSERT_ATTEMPTS):
        current = await find_by_source_message_id(external)
        if current:
            if current.source_message_id != external or (number is not None and number != current.id):
                raise MessageNumberTaken("原始消息号不匹配")
            return current
        chosen = number if number is not None else max(high + 1, await next_message_number())
        _watermark(path, high, external, chosen)
        try:
            saved = await _insert_message(message, number=chosen)
        except MessageNumberTaken:
            if (recovered := await find_by_source_message_id(external)) and recovered.id == chosen:
                _watermark(path, max(high, chosen))
                return recovered
            high = max(high, chosen)
            _watermark(path, high)
            if number is not None:
                raise
            continue
        current = await find_by_source_message_id(external)
        if not current or current.source_message_id != external or current.name != saved.name or current.id != chosen:
            raise MessageStoreUnavailable("收件后未能核实原件")
        _watermark(path, max(high, chosen))
        return current
    raise MessageStoreUnavailable("收件号连续冲突，请核对收件进程")


async def insert_message(message: SourceMessage, *, number: int | None = None) -> SourceMessage:
    from backend.config import settings

    if settings.generic_runtime:
        async with ingress_lock() as path:
            return await _insert_serial(message, path, number)
    return await _insert_message(message, number=number)


async def _insert_message(message: SourceMessage, *, number: int | None = None) -> SourceMessage:
    """收一条新群消息：存档号已收过就返回原来那条（不重记）；否则取下一个号建往来记录。

    ``number`` 给了（补历史照老消息号建）就只用这个号：号已被占、或这条存档号已记在别的号上，报 ``MessageNumberTaken``，
    不换号（老待审、老决定上记的号要对得上）。"""
    fixed = number is not None
    if message.source_message_id:
        existing = await find_by_source_message_id(message.source_message_id)
        if existing is not None:
            if fixed and existing.id != int(number):
                raise MessageNumberTaken(f"存档号 {message.source_message_id} 已记在群消息 {existing.id} 上，不是 {number}")
            return existing
    last_error: BaseException | None = None
    for _attempt in range(1 if fixed else _INSERT_ATTEMPTS):
        message.id = int(number) if fixed else await next_message_number()
        doc = {
            "communication_type": "Communication", "communication_medium": "Chat", "sent_or_received": "Received",
            "subject": message.group_name[:140] or source_key(message.id), "sender_full_name": message.sender or None,
            "content": _html(message.content), "communication_date": _wall(message.wechat_timestamp),
            "message_id": message.source_message_id, "bizhub_source_key": source_key(message.id),
            STATE_FIELD: message.parse_status, RESULT_FIELD: read_result_text(message),
            "status": closure_status(message.parse_status, linked=False, parsed_type=message.parsed_type),
        }
        if message.group_name == DIRECT_GROUP and message.source.get("channel") in {"direct"} | LONG_CONNECTION_CHANNELS:
            # 原生往来记录和私有附件按父单鉴权，公司隔离不能只写在结果 JSON 中（直投和三家长连接新建的都挂公司）。
            doc.update(reference_doctype="Company", reference_name=message.source["tenant"])
        try:
            erp = _ledger()
            try:
                row = await erp.insert(DOCTYPE, {key: value for key, value in doc.items() if value is not None})
                if str(row.get("status") or "") != doc["status"]:
                    # 新建时 ERPNext 自己把自带状态定成“未结”（不看传进去的值）：建好再按读单状态改一次。
                    await erp.update(DOCTYPE, str(row["name"]), {"status": doc["status"]})
            finally:
                await erp.close()
        except _ledger_errors() as exc:
            last_error = exc
            if "Duplicate entry" in str(exc) and "bizhub_source_key" in str(exc):
                if fixed:
                    raise MessageNumberTaken(f"群消息号 {message.id} 已被占：{exc}") from exc
                continue  # 号被别的写入占了：重取下一个号
            if message.source_message_id and (existing := await find_by_source_message_id(message.source_message_id)):
                return existing
            raise MessageStoreUnavailable(f"ERPNext 群消息写不进去：{exc}") from exc
        message.name = str(row.get("name") or "")
        return message
    raise MessageStoreUnavailable(f"ERPNext 群消息连撞 {_INSERT_ATTEMPTS} 次号：{last_error}")


async def save_message(message: SourceMessage) -> None:
    """把读单状态、读出的类型和投影（和自带状态）写回。"""
    if not message.name:
        current = await get_message(message.id)
        if current is None:
            raise MessageStoreUnavailable(f"ERPNext 里没有群消息 {message.id}")
        message.name = current.name
    linked = bool(message.links)
    if not linked and (message.parse_status in _DONE_STATES or message.parse_status in _FAILED_STATES):
        # 取出来时没带挂单信息：先查一次，免得已挂单的被同包未完成兄弟、空挂接或整批隔离错记成“打开”。
        linked = bool((await _links([message.name])).get(message.name))
    status = (await closures([(message.id, message.name, message.parse_status, message.parsed_type, linked, None)]))[message.id]
    values = {STATE_FIELD: message.parse_status, RESULT_FIELD: read_result_text(message), "status": status}
    try:
        erp = _ledger()
        try:
            await erp.update(DOCTYPE, message.name, values)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息改不了：{exc}") from exc


async def link_documents(documents: Iterable[tuple[str, str, Iterable[int]]], *, preview: bool = False) -> list[str]:
    """把记出来的单挂回它来自的群消息（自带挂接子表 ``timeline_links``），读完的跟着改成“已挂单”。

    写账口每记成一张单就交一次（单据类型、单号、来源消息号）；已挂着的不再挂，ERPNext 里没有的消息号跳过。
    返回要改的往来记录名单；``preview`` 只算不写。"""
    wanted: dict[int, set[tuple[str, str]]] = {}
    for doctype, name, numbers in documents:
        for number in numbers:
            if doctype and name and int(number) > 0:
                wanted.setdefault(int(number), set()).add((str(doctype), str(name)))
    return await restate_messages(wanted, wanted=wanted, preview=preview) if wanted else []


async def restate_messages(numbers: Iterable[int], *, wanted: dict[int, set[tuple[str, str]]] | None = None,
                           preview: bool = False, report: list[dict[str, Any]] | None = None) -> list[str]:
    """这几条群消息挂上 ``wanted`` 里的单（已挂着的不动），自带状态按读单结论重算一遍；只改有变化的。

    写账口挂单、补挂并重算状态的决定包都走这一处。返回要改的往来记录名单；``preview`` 只算不写。
    给了 ``report`` 就把每条要改的（消息号、读单状态、原状态、新状态）记进去，供运维先预演给人看。
    已办完（已结案、已挂单）的读完消息要翻回“打开”，却既没有本条待审、也不在没办完的批次里，是“无证据的变化”：
    不改，在 ``report`` 里标 ``held`` 单列（#4603：现读的事实缺一块就翻，会把办完的错翻成没办完）。"""
    wanted = wanted or {}
    keys = sorted({source_key(number) for number in numbers if int(number) > 0})
    rows: list[dict[str, Any]] = []
    for start in range(0, len(keys), 200):
        rows += await _list([["bizhub_source_key", "in", keys[start:start + 200]]],
                            fields=["name", "modified", "bizhub_source_key", "status", "reference_doctype", "reference_name",
                                    STATE_FIELD, RESULT_FIELD])
    have: dict[str, list[tuple[str, str]]] = {}
    names = [str(row["name"]) for row in rows]
    for start in range(0, len(names), 200):
        have.update(await _links(names[start:start + 200]))
    planned = []
    for row in rows:
        # 单一挂接（自带 reference 那一对）算挂着，但不抄进挂接子表。
        reference = {(str(row["reference_doctype"]), str(row["reference_name"]))} \
            if row.get("reference_doctype") and row.get("reference_name") else set()
        old = set(have.get(str(row["name"]), ())) - reference
        number = message_number(row["bizhub_source_key"]) or 0
        links = old | (wanted.get(number, set()) - reference)
        planned.append((row, number, old, links, bool(links or reference)))
    evidence: dict[int, dict[str, Any]] = {}
    statuses = await closures(((number, str(row["name"]), row.get(STATE_FIELD), _result(row).get("parsed_type"), linked,
                                row.get("status")) for row, number, _old, _links, linked in planned), evidence)
    changes: list[tuple[str, dict[str, Any]]] = []
    for row, number, old, links, _linked in planned:
        name, status = str(row["name"]), statuses[number]
        seen = evidence.get(number)
        if seen and status == "Open" and row.get("status") in {"Closed", "Linked"} and links == old \
                and not seen["open_review"] and seen["coverage"] not in _SELF_UNRESOLVED_COVERAGE:
            if report is not None:
                report.append({"message_id": number, "read_state": row.get(STATE_FIELD), "before": row.get("status"),
                               "after": status, "held": "no_evidence", "batched": seen["batched"],
                               "coverage": seen["coverage"]})
            continue
        values: dict[str, Any] = {}
        if links != old:
            values["timeline_links"] = [{"link_doctype": doctype, "link_name": target}
                                        for doctype, target in sorted(links)]
        if links != old or status != row.get("status"):
            values["status"] = status
        if values:
            changes.append((name, {**values, "modified": row["modified"]}))
            if report is not None:
                report.append({"message_id": number, "read_state": row.get(STATE_FIELD), "before": row.get("status"),
                               "after": status, "links_added": sorted(f"{d} {n}" for d, n in links - old)})
    if preview or not changes:
        return [name for name, _values in changes]
    try:
        erp = _ledger()
        try:
            for name, values in changes:
                await erp.update(DOCTYPE, name, values)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息挂不上单、改不了状态：{exc}") from exc
    return [name for name, _values in changes]


async def set_parse_state(message_id: int, parse_status: str, **changes: Any) -> SourceMessage:
    """改一条群消息的读单状态（可同时改读出的类型、投影、置信度）。

    已撤回消息受共用写口不可逆保护（#4210）：在途读单批次收尾若晚于收件撤回完成，
    严禁把已撤回消息反向覆盖回 pending_review / parsed / skipped。"""
    message = await get_message(message_id, with_links=True)
    if message is None:
        raise MessageStoreUnavailable(f"ERPNext 里没有群消息 {message_id}")
    if _is_recalled_message(message) and parse_status not in _RECALLED_STATES:
        return message
    message.parse_status = parse_status
    for key in ("parsed_type", "parsed_data_json", "parse_confidence"):
        if key in changes:
            setattr(message, key, changes[key])
    await save_message(message)
    return message


async def queue_parse_states(
    updates: dict[int, dict[str, Any]], *, parse_status: str, parsed_type: str,
) -> None:
    """Publish the complete queue plan in one ERPNext request transaction."""
    if not updates:
        return
    messages = await get_messages(updates)
    if set(messages) != set(updates):
        raise MessageStoreUnavailable("ERPNext 群消息不全，整批未排队")
    actions = []
    for message_id in sorted(updates):
        message = messages[message_id]
        if _is_recalled_message(message):
            continue
        update = updates[message_id]
        if not message.modified or message.modified != update["expected_modified"]:
            raise MessageStoreUnavailable(f"群消息 {message_id} 的读单状态已变化，请重新排队")
        message.parse_status = parse_status
        message.parsed_type = parsed_type
        message.parsed_data_json = update["parsed_data_json"]
        message.parse_confidence = 1.0
        actions.append({
            "op": "set",
            "doctype": DOCTYPE,
            "name": message.name,
            "values": {
                # Frappe Document.save uses the supplied modified as its optimistic version.
                "modified": message.modified,
                STATE_FIELD: message.parse_status,
                RESULT_FIELD: read_result_text(message),
                "status": closure_status(parse_status, linked=False, parsed_type=parsed_type),
            },
        })
    if actions:
        await apply_actions(actions)


async def apply_actions(actions: list[dict[str, Any]], *, files: dict[str, Any] | None = None) -> dict[str, Any]:
    """经统一写账口办（评论、挂附件、改栏），和值班台同一个口子。"""
    try:
        erp = _ledger()
        try:
            return await erp.apply(actions, files=files) if files else await erp.apply(actions)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MessageStoreUnavailable(f"ERPNext 群消息写不进去：{exc}") from exc


async def comment_on_message(message: SourceMessage, text: str) -> None:
    """在这条群消息上记一句（同样文字记过就不再记）。第一行开头用固定字样：【读单】【读单出错】【撤回】。"""
    note = "<br>".join(escape(line) for line in str(text).splitlines())
    await apply_actions([{"op": "comment", "doctype": DOCTYPE, "name": message.name, "note": note}])


async def read_original(erp, parent: str, name: str, entry: dict) -> bytes:
    file = await erp.get("File", entry["file"], live=True)
    if (file.get("attached_to_doctype") != parent or file.get("attached_to_name") != name
            or file.get("is_private") != 1 or not str(file.get("file_url")).startswith("/private/files/")):
        raise PermissionError("原件不属于当前单据")
    raw = await erp.read_private_file(file["file_url"])
    if not raw or len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise OriginalMismatch(
            f"第 {entry['index']} 份原件与账本私有附件的字节数或摘要不符，已停止重传。"
            "请核对同名附件，如为图片请检查系统设置中的清除 EXIF 元数据和图片压缩选项。")
    return raw


def _content_hash(raw: bytes) -> str:
    return hashlib.md5(raw, usedforsecurity=False).hexdigest()


async def _private_attachment(erp, parent, name, filename, digest, verified=()):
    # 每批至多十件，锁内逐份挂接。先按内容复用，同批已核过的同名不同件不能挡住下一份。
    rows = await erp.read_method("frappe.client.get_list", doctype="File", fields=["name", "file_name", "content_hash"],
                                 filters=[["attached_to_doctype", "=", parent], ["attached_to_name", "=", name],
                                          ["is_private", "=", 1]], limit_page_length=11)
    if not isinstance(rows, list) or len(rows) > 10:
        raise MessageStoreUnavailable("收件附件未读全，请核对已有附件")
    for row in rows:
        if row.get("content_hash") == digest:
            return row["name"]
    # 账本重编码时也可能为重名文件加后缀。若还有未核的附件，先回读它，不能盲目再传。
    checked = {item["file"] for item in verified}
    remaining = [row for row in rows if row["name"] not in checked]
    if remaining:
        return next((row["name"] for row in remaining if row.get("file_name") == filename), remaining[0]["name"])
    return None


async def attach_verified(erp, parent: str, name: str, entry: dict, raw: bytes, *, verified=()) -> dict:
    # 自带摘要和文件名只用来定位，最终仍回读私有原件核归属、长度和 SHA-256。
    lookup = (erp, parent, name, entry["filename"], _content_hash(raw), verified)
    ref = await _private_attachment(*lookup)
    if not ref:
        try:
            ref = await erp.upload_private_file(parent, name, entry["filename"], raw, classify=False)
        except _ledger_errors():
            if not (ref := await _private_attachment(*lookup)):
                raise
        else:
            ref = ref or await _private_attachment(*lookup)
    if not ref:
        raise MessageStoreUnavailable("原件上传后未找到私有附件")
    saved = {**entry, "file": ref}
    await read_original(erp, parent, name, saved)
    return saved


def _receipt(message):
    from backend.modules.platform.agent_runtime.public import generic_reader_ready

    status = message.source["media_status"]
    if status == "recalled":
        action = "已撤回"
    elif status != "ready":
        action = "请用原请求号补投"
    elif message.parse_status == "agent_pending":
        action = "等待读单" if generic_reader_ready() else "待启用读单"
    else:
        action = "查看处理结果"
    return dict(receipt=message.id, communication=message.name, item_count=len(message.source["media"]),
                media_status=status, next_action=action)


def _checked_media(files: list[tuple[str, bytes]], note: str = "") -> tuple[int, list[dict[str, Any]]]:
    """各渠道同一套单件、整批和格式上限（直投原样沿用）。"""
    from backend.modules.platform.evidence.public import IMAGE_EXTENSIONS

    size = sum(len(raw) for _, raw in files) + len(note.encode())
    if size > _operations("MAX_REQUEST_BYTES"):
        raise ValueError("整批原件过大")
    media = []
    file_limit = _operations("MAX_FILE_BYTES")
    for index, (filename, raw) in enumerate(files, 1):
        if (not 0 < len(raw) <= file_limit or len(filename) > 140 or not filename.isprintable()
                or Path(filename).suffix.lower() not in IMAGE_EXTENSIONS | _ALLOWED_SUFFIXES):
            raise ValueError("原件大小或格式不符")
        media.append(dict(index=index, filename=filename, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()))
    return size, media


async def submit_originals(*, sender: str, request_id: str, files: list[tuple[str, bytes]],
                           note: str = "", recall: bool = False) -> dict:
    from backend.config import settings
    from backend.modules.platform.evidence.public import read_source_file

    if (not settings.generic_runtime or not settings.erpnext_site or not settings.erpnext_company
            or not verified_sender(sender) or "direct" not in intake_sources()):
        raise PermissionError("请先启用本公司直投来源")
    if (not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", request_id) or len(note) > 4000
            or (not recall and not 1 <= len(files) <= 10) or (recall and (files or note))):
        raise ValueError("请核对请求号、说明和原件数量")
    _size, media = _checked_media(files, note)
    identity = dict(channel="direct", tenant=settings.erpnext_company, connection=settings.erpnext_site,
                    conversation=sender, external_id=request_id, sender=sender, trust="evidence_only")
    external = DIRECT_PREFIX + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    await verify_ingress_user()
    async with ingress_lock() as path:
        message = await find_by_source_message_id(external)
        if message:
            if (message.source_message_id != external or any(message.source.get(k) != v for k, v in identity.items())):
                raise PermissionError("投递身份与原件不符")
            if _is_recalled_message(message):
                return _receipt(message)
            if recall:
                message.source["media_status"] = "recalled"
                message.parse_status = "recalled" if message.parse_status in {"pending", "agent_pending"} else "recalled_review"
                await save_message(message)
                return _receipt(await get_message(message.id))
            if (message.source.get("note") != note or
                    [{k: v for k, v in item.items() if k != "file"} for item in message.source["media"]] != media):
                raise ValueError("该请求号已投递其他内容，请查看原收件")
            if ready_for_reader(message):
                return _receipt(message)
        else:
            for filename, raw in files:
                await asyncio.to_thread(read_source_file, raw, filename=filename)
            now = utc_now()
            source = dict(identity, received_at=now.replace(tzinfo=timezone.utc).isoformat(), note=note, media=media,
                          media_status="recalled" if recall else "pending")
            message = await _insert_serial(SourceMessage(
                id=0, source_message_id=external, group_name=DIRECT_GROUP, sender=sender, msg_type="submission",
                content=note or "原件投递", wechat_timestamp=business_time(now), collected_at=now, source=source,
                parse_status="recalled" if recall else "pending"), path)
            if recall:
                return _receipt(message)

        erp = _ledger()
        try:
            verified = []
            for entry, (_, raw) in zip(media, files, strict=True):
                verified.append(await attach_verified(erp, DOCTYPE, message.name, entry, raw, verified=verified))
        finally:
            await erp.close()
        current = await get_message(message.id)
        if not current or current.name != message.name or current.source_message_id != external:
            raise MessageStoreUnavailable("原件关联发生变化")
        if _is_recalled_message(current):
            return _receipt(current)
        if current.parse_status != "pending" or current.source != message.source:
            raise MessageStoreUnavailable("投件状态变化，请核实原件")
        current.source.update(media=verified, media_status="ready")
        current.parsed_type = "generic_reader"
        current.parse_status = "agent_pending"
        await save_message(current)
        saved = await get_message(current.id)
        if not saved or saved.source != current.source or saved.parse_status != "agent_pending":
            raise MessageStoreUnavailable("未核实投递结果，请用原请求号重试")
        return _receipt(saved)


def _channel_identity(*, channel: str, org: str, app: str, conversation: str, sender: str, external_id: str) -> dict:
    from backend.config import settings

    return dict(channel=channel, tenant=settings.erpnext_company, connection=settings.erpnext_site, org=org, app=app,
                conversation=conversation, external_id=external_id, sender=sender, trust="evidence_only")


def channel_external_id(identity: dict[str, Any]) -> str:
    """幂等键：渠道、本公司、站点、平台企业、应用或机器人、会话、发送者和平台消息号一起算。
    平台重推、断线补投或并发重投都落到同一键上；事件号、帧号只当证据记，不进键（同一条消息重推时会换）。"""
    return DIRECT_PREFIX + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


async def admit_channel_message(*, channel: str, org: str, app: str, conversation: str, sender: str,
                                external_id: str, refs: list[dict[str, Any]], note: str = "",
                                evidence: dict[str, Any] | None = None) -> tuple[SourceMessage, bool]:
    """长连接渠道先留最小收件（只记平台给的资源键，不取媒体），再按平台协议应答，之后才取原件。

    返回 (收件, 是否本次新建)。同一幂等键已收过就原样返回，不重记。发送者只作证据，不当记账授权。"""
    from backend.config import settings

    sender = f"{channel}:{sender}" if sender else ""
    if (channel not in LONG_CONNECTION_CHANNELS or channel not in intake_sources()
            or not settings.erpnext_site or not settings.erpnext_company or not verified_sender(sender)):
        raise PermissionError("本公司未启用该收件渠道")
    if (not all((org, app, conversation)) or not re.fullmatch(r"[\x21-\x7e]{1,128}", external_id)
            or not 1 <= len(refs) <= 10 or len(note) > 4000):
        raise ValueError("请核对平台消息号、会话和原件数量")
    identity = _channel_identity(channel=channel, org=org, app=app, conversation=conversation, sender=sender,
                                 external_id=external_id)
    external = channel_external_id(identity)
    await verify_ingress_user()
    async with ingress_lock() as path:
        message = await find_by_source_message_id(external)
        if message:
            if message.source_message_id != external or any(message.source.get(k) != v for k, v in identity.items()):
                raise PermissionError("收件身份与原收件不符")
            return message, False
        now = utc_now()
        source = dict(identity, received_at=now.replace(tzinfo=timezone.utc).isoformat(), note=note, refs=refs,
                      evidence=evidence or {}, media=[], media_status="pending")
        message = await _insert_serial(SourceMessage(
            id=0, source_message_id=external, group_name=DIRECT_GROUP, sender=sender, msg_type="submission",
            content=note or "原件投递", wechat_timestamp=business_time(now), collected_at=now, source=source,
            parse_status="pending"), path)
        return message, True


_CHANNEL_PARSERS = asyncio.Semaphore(2)


async def _parse_originals(files: list[tuple[str, bytes]]) -> None:
    """收件进程内排队解析：共用解析器只有两个槽，同时到三件时第三件会被“解析繁忙”拒掉，
    那是一时的，不能把好原件当坏件关单（直投在接口进程里照旧当场回“繁忙”让本人重试）。"""
    from backend.modules.platform.evidence.public import read_source_file

    for filename, raw in files:
        async with _CHANNEL_PARSERS:
            try:
                await asyncio.to_thread(read_source_file, raw, filename=filename)
            except ValueError as exc:
                # 解析器把本机的临时目录写不进、磁盘满这类系统错误也包成“格式不符”。那不是原件坏，
                # 是本机一时办不了：留着待补取（渠道件不关单、邮件记待重试），不能把好原件当坏件关掉。
                if isinstance(exc.__cause__, OSError):
                    raise MessageStoreUnavailable("本机暂时无法解析原件") from None
                raise


async def _attach_if_needed(erp, message: SourceMessage, entry: dict, raw: bytes, verified: list) -> dict:
    """挂一个原件；中断重取时已挂好的直接复用，不再重复上传。"""
    lookup = (erp, DOCTYPE, message.name, entry["filename"], _content_hash(raw), verified)
    if ref := await _private_attachment(*lookup):
        saved = {**entry, "file": ref}
        await read_original(erp, DOCTYPE, message.name, saved)
        return saved
    return await attach_verified(erp, DOCTYPE, message.name, entry, raw, verified=verified)


async def attached_originals(message: SourceMessage) -> list[tuple[str, bytes]]:
    """这条收件上已挂好的私有原件（中断在挂完、改就绪之前时，照已挂的续办用）。"""
    erp = _ledger()
    try:
        rows = await erp.read_method("frappe.client.get_list", doctype="File", fields=[
            "name", "file_name", "file_url"], filters=[["attached_to_doctype", "=", DOCTYPE],
            ["attached_to_name", "=", message.name], ["is_private", "=", 1]], order_by="creation asc", limit_page_length=11)
        if not isinstance(rows, list):
            raise MessageStoreUnavailable("收件附件未读全")
        saved = []
        for row in rows:
            raw = await erp.read_private_file(row["file_url"]) if str(row.get("file_url") or "").startswith(
                "/private/files/") else None
            if not raw:
                return []
            saved.append((str(row.get("file_name") or ""), raw))
        return saved
    finally:
        await erp.close()


async def _pending_channel_message(message_id: int, external: str) -> SourceMessage | None:
    current = await get_message(message_id)
    if (not current or current.source_message_id != external or current.group_name != DIRECT_GROUP
            or current.source.get("channel") not in LONG_CONNECTION_CHANNELS):
        raise MessageStoreUnavailable("收件关联发生变化")
    if _is_recalled_message(current) or current.source.get("media_status") != "pending":
        return None
    return current


async def complete_channel_media(message_id: int, external: str, files: list[tuple[str, bytes]]) -> SourceMessage:
    """取回的原件挂成本条往来记录的私有附件，核长度和摘要后交读单。已办完、已关闭或已撤回的原样返回。"""
    _size, media = _checked_media(files)
    await _parse_originals(files)
    async with ingress_lock():
        current = await _pending_channel_message(message_id, external)
        if current is None:
            return await get_message(message_id)
        erp = _ledger()
        try:
            verified = []
            for entry, (_, raw) in zip(media, files, strict=True):
                verified.append(await _attach_if_needed(erp, current, entry, raw, verified))
        finally:
            await erp.close()
        again = await get_message(message_id)
        if not again or again.name != current.name or again.source != current.source:
            raise MessageStoreUnavailable("收件状态变化，请核实原件")
        again.source.update(media=verified, media_status="ready")
        again.parsed_type = "generic_reader"
        again.parse_status = "agent_pending"
        await save_message(again)
        saved = await get_message(message_id)
        if not saved or saved.parse_status != "agent_pending" or saved.source != again.source:
            raise MessageStoreUnavailable("未核实收件结果")
        return saved


async def close_channel_media(message_id: int, external: str, status: str, reason: str) -> SourceMessage | None:
    """取不到原件就如实关单：过期、损坏、格式或额度不符都记原因，不交读单，也不伪造原件。"""
    if status not in {"expired", "failed", "refused"}:
        raise ValueError("关闭原因不明")
    async with ingress_lock():
        current = await _pending_channel_message(message_id, external)
        if current is None:
            return await get_message(message_id)
        current.source.update(media_status=status, reason=str(reason)[:200])
        current.parse_status = "skipped"
        await save_message(current)
        return await get_message(message_id)


async def pending_channel_messages(channel: str, *, limit: int = 50) -> list[SourceMessage]:
    """断线重连或进程重启后补取原件用：本渠道已留收件、还没取到原件的。"""
    # 按渠道在账本里筛（结果按固定写法存），免得前面积着的直投待件把本渠道挤出这一页。
    filters = _filters(groups=[DIRECT_GROUP], states=["pending"]) + [
        [RESULT_FIELD, "like", "%" + json.dumps({"channel": channel})[1:-1] + "%"]]
    found = await _records(await _list(filters, limit=limit), with_links=False)
    return [row for row in found if row.source.get("channel") == channel and row.source.get("media_status") == "pending"]


async def _recover_adoption(path: Path, high: int, pending: str, reserved: Any) -> int:
    erp = _ledger()
    try:
        rows = await erp.read_method("frappe.client.get_list", doctype=DOCTYPE, fields=["bizhub_source_key"],
                                     filters=[["name", "=", pending[len(_ADOPT_PENDING):]]], limit_page_length=1)
    finally:
        await erp.close()
    if not isinstance(rows, list):
        raise MessageStoreUnavailable("上次收信结果未核清，暂停分号")
    if rows and reserved and rows[0].get("bizhub_source_key") == source_key(int(reserved)):
        high = max(high, int(reserved))
    _watermark(path, high)
    return high


async def _adopted_twins(account: str, mail_id: str, digest: str) -> list[str]:
    """同一邮箱里已纳入、原 Message-ID 和原件摘要都相同的往来记录（重抓、换 UIDVALIDITY 后重收的同一封）。
    消息号也在账本里筛：同摘要、不同消息号的信再多也挤不掉要找的那条。"""
    filters = [["bizhub_source_key", "like", KEY_PREFIX + "%"], ["email_account", "=", account],
               ["message_id", "=", mail_id] if mail_id else ["message_id", "is", "not set"],
               [RESULT_FIELD, "like", "%" + json.dumps({"digest": digest})[1:-1] + "%"]] + _ADOPTED_FILTERS
    found = await _records(await _list(filters, limit=20), with_links=False)
    return [twin.name for twin in found if _adopted_mail(twin.source) and twin.source.get("account") == account
            and twin.source.get("digest") == digest and str(twin.source.get("message_id") or "") == mail_id]


async def adopt_native_mail(row: dict[str, Any], *, account: str,
                            files: list[tuple[str, str, bytes]]) -> SourceMessage | None:
    """把 ERPNext 原生收信（Email Account 收进的往来记录）纳入通用收件：同一条往来记录补收件号和读单结果，不重插。

    ``files`` 是 (原附件文件号, 文件名, 字节)，都取自这条往来记录的私有附件。唯一性按账号、原 Message-ID
    和摘要（正文连同各原件 SHA-256）核；没有 Message-ID 的就按账号和摘要核——ERPNext 原生收信不在往来记录上
    记文件夹，UID 换了 UIDVALIDITY 也会重复，只作证据。已收过、同件重复或这条已有收件号的返回 None。
    发件地址只作证据，不当身份或记账授权。"""
    from backend.config import settings

    if "imap" not in intake_sources() or not settings.generic_runtime or not settings.erpnext_company:
        raise PermissionError("本公司未启用原生收信")
    name = str(row["name"])
    mail_id = str(row.get("message_id") or "")
    sender = "imap:" + str(row.get("sender") or "").strip().casefold()
    if not verified_sender(sender) or not files or len(files) > 10:
        raise ValueError("缺发件地址或原件数量不符")
    content = _plain(row.get("content")) or ""
    # 正文也交读单：和直投的说明一样计入整批单件与总大小上限。
    _size, media = _checked_media([(filename, raw) for _, filename, raw in files], content)
    await _parse_originals([(filename, raw) for _, filename, raw in files])
    # 摘要取重抓不变的：发件人、主题、去掉网页标签后的正文、各原件 SHA-256。不用网页原文（ERPNext 重抓时把
    # 内嵌图改写成这次的附件地址），不用信头日期（缺日期的信 ERPNext 填收信时刻，重抓会变）。
    html = str(row.get("content") or "")
    text = " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())
    # 正文里的外部链接按出现顺序进摘要（链接不同或对调就是不同的信）；指向本站附件或内嵌图的不算，ERPNext 重抓会改写。
    links = [link for link in re.findall(r"""href\s*=\s*["']([^"']+)["']""", html, re.IGNORECASE)
             if not link.startswith(("/private/files/", "/files/", "cid:"))]
    digest = hashlib.sha256(json.dumps([sender, str(row.get("subject") or ""), text, links,
                                        sorted(entry["sha256"] for entry in media)]).encode()).hexdigest()
    async with ingress_lock() as path:
        erp = _ledger()
        try:
            live = await erp.get(DOCTYPE, name, live=True)
            if (live.get("bizhub_source_key") or live.get("communication_medium") != "Email"
                    or live.get("sent_or_received") != "Received" or live.get("email_account") != account):
                return None
            if await _adopted_twins(account, mail_id, digest):
                return None
            entries = []
            for entry, (file_name, _, raw) in zip(media, files, strict=True):
                saved = {**entry, "file": file_name}
                await read_original(erp, DOCTYPE, name, saved)
                entries.append(saved)
            now = utc_now()
            message = SourceMessage(
                id=0, name=name, source_message_id=mail_id or None, group_name=DIRECT_GROUP, sender=sender,
                msg_type="submission", content=content, collected_at=now, parsed_type="generic_reader",
                parse_status="agent_pending", source=dict(
                    channel="imap", group=DIRECT_GROUP, tenant=settings.erpnext_company,
                    connection=settings.erpnext_site, account=account, message_id=mail_id,
                    uid=row.get("uid"), digest=digest, sender=sender, trust="evidence_only", note=text[:4000],
                    received_at=now.replace(tzinfo=timezone.utc).isoformat(), media=entries, media_status="ready"))
            state = json.loads(path.read_text()) if path.exists() else {"high": await _highest_number()}
            high = int(state["high"])
            pending = str(state.get("pending") or "")
            if pending.startswith(_ADOPT_PENDING):
                high = await _recover_adoption(path, high, pending, state.get("reserved"))
            elif pending:
                # 直投上次分号未收尾：落了就记入水位，没落就放掉这个号（直投重试会重新分号）。
                previous = await find_by_source_message_id(pending)
                if previous and previous.id == state.get("reserved"):
                    high = max(high, previous.id)
                elif previous:
                    raise MessageStoreUnavailable("上次收件结果未核清，暂停分号")
                _watermark(path, high)
            for _ in range(_INSERT_ATTEMPTS):
                message.id = max(high + 1, await next_message_number())
                _watermark(path, high, _ADOPT_PENDING + name, message.id)
                try:
                    await erp.update(DOCTYPE, name, {"bizhub_source_key": source_key(message.id),
                                                     STATE_FIELD: message.parse_status,
                                                     RESULT_FIELD: read_result_text(message),
                                                     "modified": live["modified"]})
                except _ledger_errors() as exc:
                    if "Duplicate entry" in str(exc) and "bizhub_source_key" in str(exc):
                        high = max(high, message.id)
                        _watermark(path, high)
                        continue
                    raise MessageStoreUnavailable(f"原生收信纳入失败：{exc}") from exc
                break
            else:
                raise MessageStoreUnavailable("收件号连续冲突，请核对收件进程")
            saved = await get_message(message.id)
            if not saved or saved.name != name or saved.source != message.source or saved.parse_status != "agent_pending":
                raise MessageStoreUnavailable("原生收信纳入后未能回读")
            _watermark(path, max(high, message.id))
            return saved
        finally:
            await erp.close()
