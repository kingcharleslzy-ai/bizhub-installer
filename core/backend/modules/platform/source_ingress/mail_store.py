"""邮件记在 ERPNext 自带的往来记录（Communication）上：一封邮件就是一条往来记录（消息块读单线，邮件口）。

和老邮件表一栏对一栏，调用方只换取法、不换用法（``MailRecord`` 的属性名和老邮件表一样）：
- 邮件号 ``id``：来源键 ``opening:mail_messages:<号>``（与整库搬迁和订单邮件关联使用同一格式），新邮件接着最大号往下排；
- 发件地址＝发送人 ``sender``，发件人姓名＝发送人姓名，标题＝标题，正文＝内容，收到时刻＝往来时间，外部邮件号＝自带消息号栏；
- 类型 Email、收到（我方发出的也记“收到”：自带“发出”会走发信）；
- 读单状态（agent_status、review_status、status 三栏）合成扩展包隐藏栏 ``bizhub_read_state`` 的一个值，三栏原值和其余栏
  （客户键、流程键、会话号、文件夹、读出的分类和建议、附件清单、标题和正文的原文……）记在隐藏栏 ``bizhub_read_result``（JSON），
  读出时还原；
- 附件：私有附件挂在这条往来记录上（字节原样上传，同指纹挂过就跳过）；附件号、名字、地址、指纹这些照旧记在读单结果里，
  后端数据目录里的原件照旧按地址取（``evidence.resolve_mail_attachment_path``）。新附件号＝邮件号×1000＋序号，
  不和老附件号（远小于这个数）撞；
- 邮件读单记录（老读单尝试表，只追加）改记成这条往来记录上的评论（开头【邮件读单】【重做提示】），机器要的数据照值班台评论
  的写法藏在标记里，按先后读回。

时刻：老表是世界时、不带时区；往来记录存站点时间（北京时间）。读写在这里换算，对外仍给世界时、不带时区。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），做法同消息口。
注意：自带往来记录列表对没有“系统管理员／超级邮件用户”角色、又没绑邮箱账号的账号滤掉全部邮件类往来，
程序账号必须带这两个角色之一（所有者 11-28：程序账号给全套权限），否则这里读出来是空的。
"""

from __future__ import annotations

import asyncio

import json
from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import datetime, timezone
from html import escape, unescape
from typing import Any, Iterable
from uuid import uuid4

from backend.kernel.runtime.public import decode_comment_payload

DOCTYPE = "Communication"
KEY_PREFIX = "opening:mail_messages:"
STATE_FIELD = "bizhub_read_state"
RESULT_FIELD = "bizhub_read_result"
ATTACHMENT_ID_BASE = 1000  # 新附件号＝邮件号×1000＋序号
_LIGHT_FIELDS = ["name", "bizhub_source_key", "subject", "sender", "sender_full_name", "communication_date",
                 "creation", "modified", "message_id", "status", STATE_FIELD, RESULT_FIELD]
_FIELDS = [*_LIGHT_FIELDS, "content"]
_SAVE_ATTEMPTS = 4
_INSERT_ATTEMPTS = 5

# 评论开头的固定字样和机器标记里的种类。
RUN_TAG = "mail_run"
HINT_TAG = "mail_hint"
_COMMENT_LABELS = {RUN_TAG: "【邮件读单】", HINT_TAG: "【重做提示】"}
_COMMENT_MARK = "data-bizhub-mail"

# 老表三栏 → 扩展包“读单状态”的一个值（选项见扩展包 Communication-bizhub_read_state）。
_AGENT_STATES = {"not_run": "pending", "retry_pending": "retry_pending", "semantic_quarantined": "semantic_quarantined"}
_REVIEW_STATES = {
    "needs_review": "pending_review", "pending": "pending_review", "failed": "failed",
    "agent_processed": "parsed", "approved": "reviewed", "applied": "reviewed",
    "skipped": "skipped", "rejected": "skipped", "imported": "imported",
}
# 老表里没有的、整库搬迁过来没带状态的邮件：三栏都记“搬迁带入”，不进读单队列、不算待审。
MIGRATED_STATE = "imported"


class MailStoreUnavailable(RuntimeError):
    """ERPNext 读写不通：这一轮不收、不读、不改，下次再来（不许退回老库）。"""


class MailNumberTaken(MailStoreUnavailable):
    """照老邮件号补历史时这个号已被占、或这封的外部邮件号已记在别的号上：拦下交人看，不换号。"""


class MailStoreConflict(MailStoreUnavailable):
    """比对再写连续撞上别人刚改过：交调用方按原来的冲突处理。"""


def read_state(agent_status: str | None, review_status: str | None) -> str:
    """三栏合成一个读单状态：读单还没跑完看读单状态，跑完了看审核状态。"""
    agent = str(agent_status or "")
    if agent in _AGENT_STATES:
        return _AGENT_STATES[agent]
    return _REVIEW_STATES.get(str(review_status or ""), "agent_ready")


def native_status(review_status: str | None, *, linked: bool) -> str:
    """自带状态：挂了单＝已挂单；看过不用记＝已结；其余＝打开。"""
    if linked:
        return "Linked"
    return "Closed" if str(review_status or "") in {"skipped", "rejected"} else "Open"


@dataclass
class MailAttachmentRecord:
    """一封邮件的一个附件。属性名和老邮件附件表一样。"""

    id: int
    mail_message_id: int
    external_attachment_id: str | None = None
    attachment_name: str | None = None
    content_type: str | None = None
    attachment_size: int | None = None
    evidence_type: str | None = None
    download_status: str | None = None
    source_saved_path: str | None = None
    artifact_path: str | None = None
    sha256: str | None = None
    preview_status: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 挂在往来记录上的私有附件（ERPNext 文件号），没上传成功时为空。
    file_name: str | None = None
    merged_ids: tuple[int, ...] = ()


_ATTACHMENT_KEYS = tuple(item.name for item in dataclass_fields(MailAttachmentRecord))


@dataclass
class MailRecord:
    """一封邮件。属性名和老邮件表一样；``name`` 是往来记录号。"""

    id: int
    name: str = ""
    source: str = "outlook"
    customer_key: str = ""
    workflow_key: str = ""
    external_message_id: str = ""
    conversation_id: str | None = None
    folder: str | None = None
    received_at: datetime | None = None
    from_email: str | None = None
    from_name: str | None = None
    subject: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    body_sha1: str | None = None
    sync_batch_id: str | None = None
    sync_source: str | None = None
    status: str = "pending"
    agent_status: str = "not_run"
    agent_classification: str | None = None
    agent_confidence: float | None = None
    agent_summary: str | None = None
    agent_suggestion_json: str | None = None
    review_status: str = "needs_review"
    review_reason: str | None = None
    action_hint: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    attachments: list[MailAttachmentRecord] = field(default_factory=list)
    # 邮件审核记录还在老库（下一批搬进待办），要用的调用方自己查好放进来。
    review_decisions: list[Any] = field(default_factory=list)
    native_status: str = "Open"
    # ERPNext 往来记录的修改时间（比对再写用）。
    modified: str = ""


# 记在“读单结果”里的栏（其余栏是往来记录自带栏）。
_RESULT_KEYS = ("source", "customer_key", "workflow_key", "conversation_id", "folder", "body_sha1", "sync_batch_id",
                "sync_source", "status", "agent_status", "agent_classification", "agent_confidence", "agent_summary",
                "agent_suggestion_json", "review_status", "review_reason", "action_hint")
MAIL_FIELDS = tuple(item.name for item in dataclass_fields(MailRecord))


def source_key(mail_id: int) -> str:
    return f"{KEY_PREFIX}{int(mail_id)}"


def mail_number(key: Any) -> int | None:
    text = str(key or "")
    if not text.startswith(KEY_PREFIX):
        return None
    tail = text[len(KEY_PREFIX):].split(":", 1)[0]
    return int(tail) if tail.isdigit() else None


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger():
    from .ingress_policy import ingress_client
    return ingress_client(_operations("ErpClient"))


async def _admit(mail: MailRecord) -> None:
    from backend.config import settings

    if not settings.generic_runtime:
        return
    if (not mail.from_email or not mail.external_message_id or len(mail.attachments) > 10
            or not settings.erpnext_company or not mail.source):
        raise MailStoreUnavailable("未核实来源、公司或附件数，未收件")
    erp = _ledger()
    try:
        if await erp.read_method_get("frappe.auth.get_logged_user") != settings.erpnext_ingress_user:
            raise PermissionError("收件账号不符")
    finally:
        await erp.close()


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


def _zone():
    from zoneinfo import ZoneInfo

    from backend.config import settings

    return ZoneInfo(settings.business_timezone)


def _wall(value: datetime | None) -> str | None:
    """世界时（不带时区）→ 站点时间文字。"""
    if value is None:
        return None
    instant = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return instant.astimezone(_zone()).replace(tzinfo=None).isoformat(sep=" ")


def _when(value: Any) -> datetime | None:
    """站点时间文字 → 世界时（不带时区）。"""
    if isinstance(value, datetime):
        instant = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=_zone())
    return instant.astimezone(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _from_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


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


def _attachment(mail_id: int, item: dict[str, Any]) -> MailAttachmentRecord | None:
    try:
        number = int(item.get("aid"))
    except (TypeError, ValueError):
        return None
    values = {key: item.get(key) for key in _ATTACHMENT_KEYS if key not in {"id", "mail_message_id"}}
    values["merged_ids"] = tuple(int(key) for key in item.get("merged_ids", {}))
    values["created_at"] = _from_iso(values.get("created_at"))
    values["updated_at"] = _from_iso(values.get("updated_at"))
    return MailAttachmentRecord(id=number, mail_message_id=mail_id, **values)


def _record(row: dict[str, Any]) -> MailRecord | None:
    number = mail_number(row.get("bizhub_source_key"))
    if number is None:
        return None
    data = _result(row)
    migrated = not data  # 整库搬迁带过来、没记读单结果的老邮件
    values = {key: data.get(key) for key in _RESULT_KEYS if data.get(key) is not None}
    if migrated:
        values.update(status=MIGRATED_STATE, agent_status=MIGRATED_STATE, review_status=MIGRATED_STATE)
    content = row.get("content")
    # 标题、正文按读单结果里记的原文还原（见 ``_content``）；没记原文的（整库搬迁带来的、早先写的）才从往来记录栏还原。
    if data.get("content_kind") == "html":
        body_html, body_text = data.get("body_html", content), data.get("body_text")
    else:
        body_html, body_text = data.get("body_html"), data.get("body_text", _plain(content))
    subject = data["subject"] if "subject" in data else (row.get("subject") or None)
    return MailRecord(
        id=number, name=str(row.get("name") or ""), external_message_id=str(row.get("message_id") or ""),
        received_at=_when(row.get("communication_date")), from_email=row.get("sender") or None,
        from_name=row.get("sender_full_name") or None, subject=subject,
        body_text=body_text if "content" in row else None, body_html=body_html if "content" in row else None,
        created_at=_from_iso(data.get("created_at")) or _when(row.get("creation")),
        updated_at=_when(row.get("modified")),
        attachments=[item for raw in data.get("attachments") or () if isinstance(raw, dict)
                     and (item := _attachment(number, raw)) is not None],
        native_status=str(row.get("status") or "Open"), modified=str(row.get("modified") or ""),
        **values,
    )


def _attachment_json(item: MailAttachmentRecord) -> dict[str, Any]:
    values = {key: getattr(item, key) for key in _ATTACHMENT_KEYS if key not in {"id", "mail_message_id"}}
    values.pop("merged_ids")
    if item.merged_ids:
        values["merged_ids"] = {str(number): True for number in item.merged_ids}
    values["created_at"] = _iso(item.created_at)
    values["updated_at"] = _iso(item.updated_at)
    return {"aid": int(item.id), **values}


def _content(mail: MailRecord) -> tuple[str | None, dict[str, Any]]:
    """正文放“内容”（给人看）：有网页正文放网页正文，只有纯文字按网页写法存。

    “内容”是自带的富文本栏，ERPNext 存的时候会清洗（去掉 <html><head><body> 外壳和样式、回车并成换行），标题栏只放 140 字、
    空标题会填成外部邮件号，读回来和原邮件不一样。所以标题、纯文字、网页正文的原文另外一字不差记在读单结果里，读出时按原文还原
    （读单拼来源清单按原文分段、编段号，和老邮件表一致）。"""
    originals = {"subject": mail.subject, "body_text": mail.body_text, "body_html": mail.body_html}
    if mail.body_html:
        return mail.body_html, {"content_kind": "html", **originals}
    return _html(mail.body_text), {"content_kind": "text", **originals}


def read_result_text(mail: MailRecord) -> str:
    """“读单结果”栏的固定写法（键排序）：按附件号找附件、补历史比对都靠它一字不差。"""
    _content_value, extra = _content(mail)
    data = {key: getattr(mail, key) for key in _RESULT_KEYS}
    data.update(extra, created_at=_iso(mail.created_at),
                attachments=[_attachment_json(item) for item in sorted(mail.attachments, key=lambda row: row.id)])
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def doc_values(mail: MailRecord, *, linked: bool) -> dict[str, Any]:
    content, _extra = _content(mail)
    return {
        "subject": (mail.subject or mail.external_message_id or source_key(mail.id))[:140],
        "sender": mail.from_email or None, "sender_full_name": mail.from_name or None,
        "content": content, "communication_date": _wall(mail.received_at),
        "message_id": mail.external_message_id or None,
        STATE_FIELD: read_state(mail.agent_status, mail.review_status), RESULT_FIELD: read_result_text(mail),
        "status": native_status(mail.review_status, linked=linked),
    }


async def _list(filters: list, *, or_filters: list | None = None, order_by: str = "communication_date asc, creation asc",
                limit: int | None = None, fields: list[str] | None = None) -> list[dict[str, Any]]:
    try:
        erp = _ledger()
        try:
            rows = await erp.list_pages(DOCTYPE, fields=fields or _FIELDS, filters=filters, or_filters=or_filters,
                                        order_by=order_by, limit=limit)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MailStoreUnavailable(f"ERPNext 邮件读不到：{exc}") from exc
    return rows


def _base_filters() -> list:
    return [["bizhub_source_key", "like", KEY_PREFIX + "%"], ["communication_medium", "=", "Email"]]


def _records(rows: list[dict[str, Any]]) -> list[MailRecord]:
    return [mail for row in rows if (mail := _record(row)) is not None]


async def get_mail(mail_id: int, *, with_body: bool = True) -> MailRecord | None:
    rows = await _list([*_base_filters(), ["bizhub_source_key", "=", source_key(mail_id)]],
                       fields=_FIELDS if with_body else _LIGHT_FIELDS)
    found = _records(rows)
    return found[0] if found else None


async def get_mails(mail_ids: Iterable[int], *, with_body: bool = True) -> dict[int, MailRecord]:
    keys = sorted({source_key(number) for number in mail_ids if int(number) > 0})
    if not keys:
        return {}
    rows = await _list([*_base_filters(), ["bizhub_source_key", "in", keys]], fields=_FIELDS if with_body else _LIGHT_FIELDS)
    return {mail.id: mail for mail in _records(rows)}


async def list_mails(*, since: datetime | None = None, until: datetime | None = None,
                     read_states: Iterable[str] | None = None, external_message_ids: Iterable[str] | None = None,
                     subject_contains: str | None = None, newest_first: bool = False, limit: int | None = None,
                     conversation_ids: Iterable[str] | None = None, agent_statuses: Iterable[str] | None = None,
                     with_body: bool = True, with_review_result: bool = False) -> list[MailRecord]:
    """按收到时刻（含 since、不含 until）、读单状态、外部邮件号、标题包含查邮件；其余条件（客户键、审核状态……）
    记在读单结果里，调用方取回后照属性筛。都不给就是全部邮件（只取要的栏：``with_body=False`` 不取正文）。"""
    filters = _base_filters()
    # 会话号和助手状态在结果 JSON 里。服务端先缩小范围，解码后按原值精确核对。
    wanted_fields = {key: set(values) for key, values in (("conversation_id", conversation_ids),
                                                          ("agent_status", agent_statuses)) if values is not None}
    or_filters = []
    for key, values in wanted_fields.items():
        if not values:
            return []
        for value in values:
            token = json.dumps(value, ensure_ascii=False).replace("\\", "\\\\")
            or_filters.append([RESULT_FIELD, "like", f'%"{key}"%:%{token}%'])
    if with_review_result:
        # 无读单结果的搬迁邮件在 _record 中固定归为 imported。
        filters.append([RESULT_FIELD, "is", "set"])
    if since is not None:
        filters.append(["communication_date", ">=", _wall(since)])
    if until is not None:
        filters.append(["communication_date", "<", _wall(until)])
    if read_states is not None:
        wanted = sorted({str(state) for state in read_states if state})
        if not wanted:
            return []
        filters.append([STATE_FIELD, "in", wanted])
    if external_message_ids is not None:
        ids = sorted({str(value) for value in external_message_ids if value})
        if not ids:
            return []
        filters.append(["message_id", "in", ids])
    if subject_contains:
        filters.append(["subject", "like", f"%{subject_contains}%"])
    direction = "desc" if newest_first else "asc"
    rows = await _list(filters, order_by=f"communication_date {direction}, creation {direction}",
                       or_filters=or_filters or None, limit=None if wanted_fields else limit,
                       fields=_FIELDS if with_body else _LIGHT_FIELDS)
    found = [mail for mail in _records(rows) if all(getattr(mail, k) in v for k, v in wanted_fields.items())]
    return found[:limit] if wanted_fields and limit else found


async def find_by_external_id(external_message_id: str, *, source: str = "outlook") -> MailRecord | None:
    found = [mail for mail in await list_mails(external_message_ids=[external_message_id]) if mail.source == source]
    return min(found, key=lambda mail: mail.id) if found else None


async def attachment_source(
    erp, attachment_id: int,
) -> tuple[MailRecord, MailAttachmentRecord, str | None] | None:
    if attachment_id <= 0:
        return None
    mail_id, ordinal = divmod(attachment_id, ATTACHMENT_ID_BASE)
    refs = [("mail_attachments", attachment_id)]
    if mail_id and ordinal:
        # Incoming attachments encode the mail number; the historical numbers do not.
        refs.insert(0, ("mail_messages", mail_id))
    for table, legacy_id in refs:
        index = await erp.read_method_get("bizhub_erp.legacy_refs.lookup", table=table, legacy_id=legacy_id)
        targets = (index or {}).get("targets", [])
        communications = {target["name"] for target in targets if target["doctype"] == DOCTYPE}
        if len(communications) != 1:
            continue
        doc = await erp.get(DOCTYPE, communications.pop(), live=True)
        if doc.get("communication_medium") != "Email" or (mail := _record(doc)) is None:
            continue
        if table == "mail_messages" and mail.id != mail_id:
            continue
        matches = [item for item in mail.attachments if item.id == attachment_id or attachment_id in item.merged_ids]
        if len(matches) != 1:
            continue
        originals = {target["name"] for target in targets if target["doctype"] == "File"}
        # The archived original is attached to the migration envelope, so only
        # take a File from the exact legacy attachment index as a direct target.
        original_name = originals.pop() if table == "mail_attachments" and len(originals) == 1 else None
        return mail, matches[0], original_name
    return None


async def get_attachment(attachment_id: int) -> tuple[MailRecord, MailAttachmentRecord] | None:
    """按附件号找附件和它所在的邮件（附件清单按固定写法存在读单结果里，按这一段文字找）。"""
    number = int(attachment_id)
    for pattern in (f'%"aid": {number},%', f'%"{number}": true%'):
        rows = await _list([*_base_filters(), [RESULT_FIELD, "like", pattern]])
        for mail in _records(rows):
            for item in mail.attachments:
                if item.id == number or number in item.merged_ids:
                    return mail, item
    return None


async def next_mail_number() -> int:
    """下一个邮件号：已有邮件号的最大值＋1（只取来源键一栏；撞号由来源键唯一约束挡住再取）。"""
    rows = await _list([["bizhub_source_key", "like", KEY_PREFIX + "%"]], fields=["bizhub_source_key"],
                       order_by="creation asc")
    numbers = [number for row in rows if (number := mail_number(row.get("bizhub_source_key"))) is not None]
    return (max(numbers) if numbers else 0) + 1


def next_attachment_id(mail: MailRecord) -> int:
    used = {number for item in mail.attachments for number in (item.id, *item.merged_ids)}
    for ordinal in range(1, ATTACHMENT_ID_BASE):
        candidate = int(mail.id) * ATTACHMENT_ID_BASE + ordinal
        if candidate not in used:
            return candidate
    raise MailStoreUnavailable(f"邮件 {mail.id} 的附件超过 {ATTACHMENT_ID_BASE - 1} 个")


async def insert_mail(mail: MailRecord, *, number: int | None = None) -> MailRecord:
    """收一封新邮件：同来源同外部邮件号收过就返回原来那封（不重记）；否则取下一个号建往来记录。

    ``number`` 给了（补历史照老邮件号建）就只用这个号：号已被占、或外部邮件号已记在别的号上，报 ``MailNumberTaken``，
    不换号（老待审、老挂单上记的号要对得上）。"""
    fixed = number is not None
    if mail.external_message_id:
        existing = await find_by_external_id(mail.external_message_id, source=mail.source)
        if existing is not None:
            if fixed and existing.id != int(number):
                raise MailNumberTaken(f"外部邮件号已记在邮件 {existing.id} 上，不是 {number}")
            return existing
    last_error: BaseException | None = None
    await _admit(mail)
    for _attempt in range(1 if fixed else _INSERT_ATTEMPTS):
        mail.id = int(number) if fixed else await next_mail_number()
        for item in mail.attachments:
            item.mail_message_id = mail.id
        doc = {"communication_type": "Communication", "communication_medium": "Email", "sent_or_received": "Received",
               "bizhub_source_key": source_key(mail.id), **doc_values(mail, linked=False)}
        try:
            erp = _ledger()
            try:
                row = await erp.insert(DOCTYPE, {key: value for key, value in doc.items() if value is not None})
                if doc.get("status") and str(row.get("status") or "") != doc["status"]:
                    # 新建时 ERPNext 自己把自带状态定成“未结”（不看传进去的值）：建好再按读单状态改一次。
                    await erp.update(DOCTYPE, str(row["name"]), {"status": doc["status"]})
                    row = await erp.get(DOCTYPE, str(row["name"]), live=True)
            finally:
                await erp.close()
        except _ledger_errors() as exc:
            last_error = exc
            if "Duplicate entry" in str(exc) and "bizhub_source_key" in str(exc):
                if fixed:
                    raise MailNumberTaken(f"邮件号 {mail.id} 已被占：{exc}") from exc
                continue  # 号被别的写入占了：重取下一个号
            if mail.external_message_id and (existing := await find_by_external_id(mail.external_message_id,
                                                                                   source=mail.source)):
                return existing
            raise MailStoreUnavailable(f"ERPNext 邮件写不进去：{exc}") from exc
        mail.name = str(row.get("name") or "")
        mail.modified = str(row.get("modified") or "")
        mail.native_status = str(row.get("status") or "Open")
        return mail
    raise MailStoreUnavailable(f"ERPNext 邮件连撞 {_INSERT_ATTEMPTS} 次号：{last_error}")


def _is_stale(exc: BaseException) -> bool:
    text = str(exc)
    return "TimestampMismatch" in text or "has been modified after you have opened it" in text or "已被修改" in text


async def update_mail(mail_id: int, *, expected_modified: str | None = None, **changes: Any) -> MailRecord:
    """改一封邮件的几栏（三栏状态、读出的分类和建议、来信各栏、附件清单 ``attachments``）。
    比对再写：读出整张往来记录，在这份上改，用自带保存交回（核修改时间）；撞上别人刚改过就重读、把这几栏再改一遍。
    只改给了的栏，别人同时改的别的栏不会被盖掉。"""
    unknown = set(changes) - set(MAIL_FIELDS)
    if unknown:
        raise ValueError(f"邮件没有这些栏：{sorted(unknown)}")
    last_error: BaseException | None = None
    for _attempt in range(_SAVE_ATTEMPTS):
        mail = await get_mail(mail_id)
        if mail is None:
            raise MailStoreUnavailable(f"ERPNext 里没有邮件 {mail_id}")
        if expected_modified is not None and mail.modified != expected_modified:
            raise MailStoreConflict("往来记录读出后又被改过，请重新收件")
        for key, value in changes.items():
            setattr(mail, key, value)
        try:
            erp = _ledger()
            try:
                doc = await erp.get(DOCTYPE, mail.name, live=True)
                if str(doc.get("modified") or "") != mail.modified:
                    raise MailStoreConflict("往来记录读出后又被改过")
                doc.update(doc_values(mail, linked=str(doc.get("status") or "") == "Linked"))
                await erp.save(doc)
                fresh = await erp.get(DOCTYPE, mail.name, live=True)
            finally:
                await erp.close()
        except MailStoreConflict as exc:
            last_error = exc
            continue
        except _ledger_errors() as exc:
            if _is_stale(exc):
                last_error = exc
                continue
            raise MailStoreUnavailable(f"ERPNext 邮件改不了：{exc}") from exc
        mail.modified = str(fresh.get("modified") or "")
        mail.native_status = str(fresh.get("status") or mail.native_status)
        mail.updated_at = _when(fresh.get("modified"))
        return mail
    raise MailStoreConflict(f"ERPNext 邮件 {mail_id} 连续 {_SAVE_ATTEMPTS} 次被别人同时改：{last_error}")


async def save_mail(mail: MailRecord, *fields: str) -> MailRecord:
    """把一封邮件改过的这几栏写回（不给栏名就写回三栏状态和读出的分类、建议、说明）。"""
    names = fields or ("status", "agent_status", "agent_classification", "agent_confidence", "agent_summary",
                       "agent_suggestion_json", "review_status", "review_reason", "action_hint")
    saved = await update_mail(mail.id, **{name: getattr(mail, name) for name in names})
    mail.name, mail.modified, mail.native_status, mail.updated_at = (
        saved.name, saved.modified, saved.native_status, saved.updated_at)
    return mail


async def attach_original(mail: MailRecord, attachment: MailAttachmentRecord, content: bytes) -> str | None:
    """把附件原件（字节原样）作为私有附件挂到这条往来记录上；同指纹挂过就跳过。返回文件号。"""
    import hashlib

    content_hash = hashlib.md5(content, usedforsecurity=False).hexdigest()
    file_name = str(attachment.attachment_name or f"附件-{attachment.id}")
    try:
        erp = _ledger()
        try:
            filters = [["attached_to_doctype", "=", DOCTYPE], ["attached_to_name", "=", mail.name],
                       ["is_private", "=", 1], ["content_hash", "=", content_hash]]
            found = await erp.list("File", fields=["name"], filters=filters, live=True)
            if not found:
                from backend.config import settings
                if settings.generic_runtime:
                    await _admit(mail)
                    from backend.modules.platform.evidence.public import read_source_file
                    if attachment not in mail.attachments or not mail.name:
                        raise PermissionError("附件来源不符")
                    await asyncio.to_thread(read_source_file, content, filename=file_name)
                await erp.upload_private_file(DOCTYPE, mail.name, file_name, content)
                found = await erp.list("File", fields=["name"], filters=filters, live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MailStoreUnavailable(f"ERPNext 邮件附件挂不上：{exc}") from exc
    return str(found[0]["name"]) if found else None


# ----------------------------------------------------------------- 评论（读单记录、重做提示）

async def comment_on_mail(mail: MailRecord, tag: str, text: str, /, **data: Any) -> None:
    """在这封邮件上记一句：开头固定字样（【邮件读单】【重做提示】），机器要的数据藏在标记里。"""
    if tag not in _COMMENT_LABELS:
        raise ValueError(f"不认识的邮件评论种类：{tag}")
    if not mail.name:
        current = await get_mail(mail.id, with_body=False)
        if current is None:
            raise MailStoreUnavailable(f"ERPNext 里没有邮件 {mail.id}")
        mail.name = current.name
    from backend.timeutils import utc_now

    payload = escape(json.dumps({"t": tag, "id": uuid4().hex, "at": utc_now().isoformat(), "mail": int(mail.id),
                                 **data}, ensure_ascii=False, default=str), quote=True)
    lines = "<br>".join(escape(line) for line in f"{_COMMENT_LABELS[tag]}{text}".splitlines())
    note = f'<p data-bizhub-mail-tag="{tag}" {_COMMENT_MARK}="{payload}">{lines}</p>'
    try:
        erp = _ledger()
        try:
            await erp.apply([{"op": "comment", "doctype": DOCTYPE, "name": mail.name, "note": note}])
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MailStoreUnavailable(f"ERPNext 邮件评论写不进去：{exc}") from exc


async def mail_comments(mail_id: int, tag: str) -> list[dict[str, Any]]:
    """这封邮件上这一种评论的机器数据，按先后（同一时刻按评论号）。"""
    import re

    mail = await get_mail(mail_id, with_body=False)
    if mail is None:
        return []
    try:
        erp = _ledger()
        try:
            rows = await erp.list("Comment", fields=["name", "content", "creation"], live=True, filters=[
                ["reference_doctype", "=", DOCTYPE], ["reference_name", "=", mail.name],
                ["comment_type", "=", "Comment"], ["content", "like", f'%data-bizhub-mail-tag="{tag}"%'],
            ], order_by="creation asc, name asc")
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise MailStoreUnavailable(f"ERPNext 邮件评论读不到：{exc}") from exc
    found = []
    pattern = re.compile(rf'{_COMMENT_MARK}="([^"]*)"')
    for row in rows:
        match = pattern.search(str(row.get("content") or ""))
        if not match:
            continue
        try:
            data = decode_comment_payload(match.group(1))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("t") == tag:
            found.append(data)
    return found
