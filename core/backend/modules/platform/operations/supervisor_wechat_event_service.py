"""发出去和收到的总监微信（早报、晚报、考勤条、运行告警、私聊问答）记成 ERPNext 往来记录。

一条微信一条往来记录：类型“聊天”，发出或收到；状态用自带的投递状态；外部消息号放自带的消息号栏；
来源键 ``wechat_out|wechat_in:<类型>:<轻重>:<来源>:<身份>``。身份是防重发凭据的摘要，同一凭据只有一条，
重发更新同一条。发不出去另写一条 ERPNext 报错日志。平常跑成功的运行状态不逐条留记录（见运行快照）。
所有记账、回读都走这一个口，别处不直接查。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.modules.platform.operations.clawbot_supervisor_brief_state import (
    LOCAL_TZ,
    brief_due_at,
    load_push_state,
    local_now,
)
from .erpnext_client import ErpClient, LedgerError
from .supervisor_service import (
    _build_supervisor_snapshot_view,
    _load_latest_wecom_archive_ingest_run,
    read_latest_supervisor_health_snapshot,
)
from .supervisor_health_coverage_service import build_supervisor_health_coverage, systemd_unit_state

logger = logging.getLogger(__name__)

VALID_SEVERITIES = {"info", "warning", "critical"}
VALID_DIRECTIONS = {"inbound", "outbound", "internal"}
_KEY_PREFIX = {"outbound": "wechat_out", "inbound": "wechat_in", "internal": "wechat_note"}
_DIRECTION_OF_PREFIX = {prefix: direction for direction, prefix in _KEY_PREFIX.items()}
# 细分的发送结果收成自带投递状态的几种：已发、发送中、确定没发（拦下或通道没准备好）、排着重发、出错。
_DELIVERY_STATUS = {
    "sending": "Sending",
    "sent": "Sent",
    "sent_after_ack": "Sent",
    "retry_sent": "Sent",
    "blocked_policy": "Rejected",
    "failed_bridge_unready": "Rejected",
    "skipped_window_expired": "Rejected",
    "retry_pending": "Scheduled",
    "retry_exhausted": "Expired",
    "received": "",
}
_STATUS_OF_DELIVERY = {"Sending": "sending", "Sent": "sent", "Rejected": "not_sent", "Scheduled": "retry_pending",
                       "Expired": "retry_exhausted", "Error": "failed", "": "received"}
_LIST_FIELDS = ["name", "subject", "content", "sent_or_received", "recipients", "sender_full_name",
                "communication_date", "delivery_status", "message_id", "bizhub_source_key", "creation", "modified"]
_EVENT_LABELS = {
    "morning_brief": "早报",
    "evening_brief": "晚报",
    "morning_attendance": "考勤条",
    "runtime_alert": "运行告警",
    "outbound_reply": "回复",
    "inbound_user": "私聊问题",
    "ack": "回执",
}
_SEVERITY_LABELS = {"warning": "（注意）", "critical": "（严重）"}


def _trim_text(value: Any, *, limit: int = 4000) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


def _key_part(value: Any, *, limit: int) -> str:
    return str(value or "").strip()[:limit].replace(":", "_").replace("-", "_") or "_"


def _normalize_severity(value: str | None) -> str:
    severity = str(value or "info").strip().lower()
    return severity if severity in VALID_SEVERITIES else "info"


def _normalize_direction(value: str | None) -> str:
    direction = str(value or "outbound").strip().lower()
    return direction if direction in VALID_DIRECTIONS else "outbound"


def _local_text(value: datetime | None) -> str:
    """ERPNext 存本地时间（不带时区）。"""

    moment = value or local_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _local_iso(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=LOCAL_TZ)
    return moment.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def delivery_identity(idempotency_key: str) -> str:
    return hashlib.sha256(str(idempotency_key).encode("utf-8")).hexdigest()[:24]


def _identity(*, event_type: str, recipient_name: str | None, due_at: datetime | None,
              idempotency_key: str | None, meta: dict[str, Any]) -> str:
    if due_at is not None:
        # 定点发的（早晚报、考勤条）：同一个人同一个点只有一条，两条发送通道一样认。
        return due_identity(event_type, recipient_name, due_at)
    if meta.get("fingerprint"):
        # 运行告警：每发一次一条，同一指纹的在页面上按时间合在一起看。
        return f"{_key_part(meta.get('fingerprint'), limit=16)}.{uuid.uuid4().hex[:12]}"
    if idempotency_key:
        return delivery_identity(idempotency_key)
    return uuid.uuid4().hex[:24]


def due_identity(event_type: str, recipient_name: str | None, due_at: datetime) -> str:
    return delivery_identity(f"{event_type}|{recipient_name or ''}|{_local_text(due_at)}")


def wechat_event_key(*, direction: str, event_type: str, severity: str, source: str, identity: str) -> str:
    return ":".join((
        _KEY_PREFIX[_normalize_direction(direction)], _key_part(event_type, limit=30),
        _normalize_severity(severity), _key_part(source, limit=40), _key_part(identity, limit=40),
    ))


def _parse_key(key: str) -> dict[str, str]:
    parts = str(key or "").split(":")
    if len(parts) != 5 or parts[0] not in _DIRECTION_OF_PREFIX:
        return {}
    return {"direction": _DIRECTION_OF_PREFIX[parts[0]], "event_type": parts[1], "severity": parts[2],
            "source": parts[3], "identity": parts[4]}


def _subject(*, event_type: str, severity: str, recipient_name: str | None, direction: str) -> str:
    label = _EVENT_LABELS.get(event_type, event_type)
    arrow = "来自" if direction == "inbound" else "发给"
    return _trim_text(f"{label}{_SEVERITY_LABELS.get(severity, '')} {arrow} {recipient_name or '—'}", limit=140)


async def _with_erp(work):
    erp = ErpClient.from_settings()
    try:
        return await work(erp)
    finally:
        await erp.close()


async def _log_send_error(erp: ErpClient, *, name: str, subject: str, error: str) -> None:
    try:
        await erp.insert("Error Log", {
            "method": _trim_text(f"微信没发出去：{subject}", limit=140),
            "error": _trim_text(error, limit=8000),
            "reference_doctype": "Communication",
            "reference_name": name,
        })
    except Exception:
        logger.exception("failed to write ERPNext error log for WeChat event %s", name)


def _insert_doc(key: str, direction: str, recipient: str | None, values: dict[str, Any]) -> dict[str, Any]:
    """新建一条往来记录的整份内容（发出看收件人，收到看发件人姓名）。"""

    doc = {
        **values,
        "communication_type": "Communication",
        "communication_medium": "Chat",
        "sent_or_received": "Received" if direction == "inbound" else "Sent",
        "bizhub_source_key": key,
    }
    doc["sender_full_name" if direction == "inbound" else "recipients"] = recipient or ""
    return doc


async def record_wechat_event(
    db: AsyncSession | None = None,
    *,
    event_type: str,
    direction: str,
    recipient_name: str | None = None,
    severity: str = "info",
    status: str = "received",
    content: str | None = None,
    source: str = "clawbot_supervisor",
    due_at: datetime | None = None,
    sent_at: datetime | None = None,
    received_at: datetime | None = None,
    external_message_ids: list[str] | None = None,
    related_supervisor_message_id: int | None = None,
    error: str | None = None,
    meta: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> str:
    """建一条往来记录（同一身份已有就更新那一条），返回它的单号。``db`` 留着兼容老调用，不再用。"""

    del db, related_supervisor_message_id
    meta = dict(meta or {})
    direction = _normalize_direction(direction)
    severity = _normalize_severity(severity)
    event_type = _trim_text(event_type, limit=30) or "outbound_reply"
    recipient = _trim_text(recipient_name, limit=80) or None
    key = wechat_event_key(
        direction=direction, event_type=event_type, severity=severity, source=source or "clawbot_supervisor",
        identity=_identity(event_type=event_type, recipient_name=recipient, due_at=due_at,
                           idempotency_key=idempotency_key or meta.get("idempotency_key"), meta=meta),
    )
    subject = _subject(event_type=event_type, severity=severity, recipient_name=recipient, direction=direction)
    values: dict[str, Any] = {
        "subject": subject,
        "content": _trim_text(content, limit=20000),
        "communication_date": _local_text(sent_at or received_at or due_at),
        "delivery_status": _DELIVERY_STATUS.get(str(status or ""), "Error"),
    }
    if external_message_ids:
        values["message_id"] = _trim_text(",".join(external_message_ids), limit=900)

    async def write(erp: ErpClient) -> str:
        found = await erp.list("Communication", fields=["name"], filters=[["bizhub_source_key", "=", key]], live=True)
        if found:
            name = str(found[0]["name"])
            await erp.update("Communication", name, values)
        else:
            name = str((await erp.insert("Communication", _insert_doc(key, direction, recipient, values)))["name"])
        if error:
            await _log_send_error(erp, name=name, subject=subject, error=error)
        return name

    return await _with_erp(write)


async def update_wechat_event(
    event_id: str,
    *,
    status: str | None = None,
    content: str | None = None,
    sent_at: datetime | None = None,
    received_at: datetime | None = None,
    external_message_ids: list[str] | None = None,
    error: str | None = None,
    **_ignored: Any,
) -> None:
    """改同一条往来记录的投递结果；``error`` 非空时另写一条报错日志。轻重和附带说明不再单存。"""

    values: dict[str, Any] = {}
    if status is not None:
        values["delivery_status"] = _DELIVERY_STATUS.get(str(status), "Error")
    if content is not None:
        values["content"] = _trim_text(content, limit=20000)
    if sent_at is not None or received_at is not None:
        values["communication_date"] = _local_text(sent_at or received_at)
    if external_message_ids is not None:
        values["message_id"] = _trim_text(",".join(external_message_ids), limit=900)

    async def write(erp: ErpClient) -> None:
        if values:
            await erp.update("Communication", event_id, values)
        if error:
            row = await erp.get("Communication", event_id, live=True)
            await _log_send_error(erp, name=event_id, subject=str(row.get("subject") or ""), error=error)

    await _with_erp(write)


async def safe_record_wechat_event(**kwargs: Any) -> str | None:
    try:
        return await record_wechat_event(**kwargs)
    except Exception:
        logger.exception("failed to record supervisor WeChat event")
        return None


async def safe_update_wechat_event(event_id: str | None, **kwargs: Any) -> None:
    if not event_id:
        return
    try:
        await update_wechat_event(event_id, **kwargs)
    except Exception:
        logger.exception("failed to update supervisor WeChat event id=%s", event_id)


def serialize_wechat_event(row: dict[str, Any]) -> dict[str, Any]:
    parsed = _parse_key(str(row.get("bizhub_source_key") or ""))
    direction = parsed.get("direction") or ("inbound" if row.get("sent_or_received") == "Received" else "outbound")
    sent = row.get("communication_date") if direction != "inbound" else None
    return {
        "id": row.get("name"),
        "event_type": parsed.get("event_type") or "outbound_reply",
        "direction": direction,
        "recipient_name": (row.get("sender_full_name") if direction == "inbound" else row.get("recipients")) or None,
        "severity": parsed.get("severity") or "info",
        "status": _STATUS_OF_DELIVERY.get(str(row.get("delivery_status") or ""), "failed"),
        "content": row.get("content") or "",
        "source": parsed.get("source") or "",
        "due_at": None,
        "sent_at": _local_iso(sent) if row.get("delivery_status") == "Sent" else None,
        "received_at": _local_iso(row.get("communication_date")) if direction == "inbound" else None,
        "external_message_ids": [item for item in str(row.get("message_id") or "").split(",") if item],
        "related_supervisor_message_id": None,
        "error": None,
        "meta": {"fingerprint": parsed["identity"].split(".")[0]} if parsed.get("event_type") == "runtime_alert"
        and "." in parsed.get("identity", "") else {},
        # 微信本身的时刻（补进来的老推送建单时刻是补的那天，不能当发生时刻）。
        "created_at": _local_iso(row.get("communication_date") or row.get("creation")),
        "updated_at": _local_iso(row.get("modified")),
    }


def _wechat_event_filters(
    *,
    event_type: str | None = None,
    severity: str | None = None,
    date_text: str | None = None,
    direction: str | None = None,
    source_prefix: str | None = None,
    identity: str | None = None,
) -> list[Any]:
    pattern = ":".join((
        _KEY_PREFIX[_normalize_direction(direction)] if direction else "wechat_%",
        _key_part(event_type, limit=30) if event_type else "%",
        _normalize_severity(severity) if severity else "%",
        f"{_key_part(source_prefix, limit=40)}%" if source_prefix else "%",
        _key_part(identity, limit=40) if identity else "%",
    ))
    filters: list[Any] = [["bizhub_source_key", "like", pattern]]
    if date_text:
        try:
            target_date = date.fromisoformat(str(date_text))
        except ValueError:
            target_date = None
        if target_date is not None:
            filters.append(["communication_date", "between", [f"{target_date} 00:00:00", f"{target_date} 23:59:59"]])
    return filters


def _person_filters(recipient_name: str | None) -> list[Any] | None:
    """按人筛：发出的看收件人，收到的看发件人姓名。"""

    if not recipient_name:
        return None
    return [["recipients", "=", recipient_name], ["sender_full_name", "=", recipient_name]]


# 按微信本身的时刻排（补进来的老推送建单时刻是补的那天），同一秒的按单号。
_EVENT_ORDER = "communication_date desc, name desc"


async def _get_list(filters: list[Any], *, limit: int, order_by: str = _EVENT_ORDER,
                    or_filters: list[Any] | None = None, start: int = 0) -> list[dict[str, Any]]:
    async def read(erp: ErpClient) -> list[dict[str, Any]]:
        rows = await erp.read_method("frappe.client.get_list", doctype="Communication", fields=_LIST_FIELDS,
                                     filters=filters, or_filters=or_filters, order_by=order_by,
                                     limit_start=start, limit_page_length=limit)
        return rows if isinstance(rows, list) else []

    return await _with_erp(read)


async def find_wechat_events(
    *,
    direction: str | None = None,
    event_type: str | None = None,
    source_prefix: str | None = None,
    identity: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    content_like: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """按来源键里的类型、来源、身份查最近的往来记录（防重发回读、早报查前几天、健康覆盖都用它）。"""

    filters = _wechat_event_filters(direction=direction, event_type=event_type, source_prefix=source_prefix,
                                    identity=identity)
    if since is not None:
        filters.append(["communication_date", ">=", _local_text(since)])
    if until is not None:
        filters.append(["communication_date", "<", _local_text(until)])
    if content_like:
        filters.append(["content", "like", content_like])
    return [serialize_wechat_event(row) for row in await _get_list(filters, limit=limit)]


# 所有者私聊机器人的问题：只由第一条线（读单线）的存档收件程序建往来记录（聊天、收到，发送人姓名写发件人），
# 来源键照这一种拼法；机器人按状态接着处理：Open 没答、Replied 已答、Closed 不用答（11-30 起，替换内存和游标文件）。
ARCHIVE_QA_INBOUND_PREFIX = "wechat_in:inbound_user:info:wecom_archive_qa:"


def archive_qa_inbound_key(seq: int, sender_id: str) -> str:
    return f"{ARCHIVE_QA_INBOUND_PREFIX}{int(seq)}@{str(sender_id or '').strip().replace(':', '_')}"


async def list_open_archive_qa(*, since: datetime, limit: int = 50) -> list[dict[str, Any]]:
    """还没答的私聊问题（往来记录状态 Open、问的时刻不早于 ``since``），按存档序号从小到大。

    答完改成 Replied、不用答的改成 Closed（见 ``mark_archive_qa``）；进程答到一半被停掉的仍是 Open，重启后接着答。
    """

    rows = await _get_list([["bizhub_source_key", "like", ARCHIVE_QA_INBOUND_PREFIX + "%"], ["status", "=", "Open"],
                            ["communication_date", ">=", _local_text(since)]], limit=max(limit, 1))
    items: list[dict[str, Any]] = []
    for row in rows:
        seq_text, _, sender_id = str(row["bizhub_source_key"])[len(ARCHIVE_QA_INBOUND_PREFIX):].partition("@")
        if not seq_text.isdigit():
            continue
        items.append({"communication": row["name"], "seq": int(seq_text), "sender_id": sender_id,
                      "sender_name": row.get("sender_full_name") or "", "content": row.get("content") or "",
                      "msg_time": _local_iso(row.get("communication_date"))})
    items.sort(key=lambda item: item["seq"])
    return items[:limit]


async def mark_archive_qa(communication: str, status: str) -> None:
    """私聊问题的往来记录记上处理结果：Replied 已答（回复已记成往来记录），Closed 不用答。"""

    async def write(erp: ErpClient) -> None:
        await erp.update("Communication", communication, {"status": status})

    await _with_erp(write)


async def count_wechat_events(**filters: str | None) -> int:
    """同一组筛选下的推送记录总条数（未分页、未合并同类告警）。"""

    recipient_name = filters.pop("recipient_name", None)
    base = _wechat_event_filters(**filters)
    sides = [base] if not recipient_name else [
        [*base, ["recipients", "=", recipient_name]], [*base, ["sender_full_name", "=", recipient_name]]]

    async def read(erp: ErpClient) -> int:
        total = 0
        for side in sides:
            total += int(await erp.read_method("frappe.client.get_count", doctype="Communication", filters=side) or 0)
        return total

    return await _with_erp(read)


async def list_wechat_events(
    *,
    before_id: str | None = None,
    limit: int = 50,
    event_type: str | None = None,
    recipient_name: str | None = None,
    severity: str | None = None,
    date_text: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """往前翻页：``before_id`` 是上一页最早那条的单号。"""

    capped_limit = min(max(int(limit or 50), 1), 100)
    filters = _wechat_event_filters(event_type=event_type, severity=severity, date_text=date_text)
    person = _person_filters(recipient_name)
    anchor = await _get_list([["name", "=", before_id]], limit=1) if before_id else []
    if anchor:
        # 严格接着上一页最早那条往前（时刻＋单号倒序）：先取和它同一秒、单号更小的，再取更早的。
        at, name = str(anchor[0]["communication_date"]), str(anchor[0]["name"])
        rows = await _get_list([*filters, ["communication_date", "=", at], ["name", "<", name]],
                               limit=capped_limit, or_filters=person)
        if len(rows) < capped_limit:
            rows += await _get_list([*filters, ["communication_date", "<", at]],
                                    limit=capped_limit - len(rows), or_filters=person)
    else:
        rows = await _get_list(filters, limit=capped_limit, or_filters=person)
    if not rows:
        return [], None
    ordered = [serialize_wechat_event(row) for row in reversed(rows)]
    next_before_id = ordered[0]["id"] if len(rows) >= capped_limit else None
    # 一条一行原样给（页内从旧到新）；同类告警怎么合并看，由桌面版“微信推送”页那一套统一做，后端不再另合一遍。
    return ordered, next_before_id


def _recipient_names() -> list[str]:
    return settings.clawbot_recipient_list or ["wx-a", "wx-b"]


def _brief_statuses_for_today() -> list[dict[str, Any]]:
    now = local_now()
    today = now.date()
    state = load_push_state()
    recipients = state.get("recipients") if isinstance(state.get("recipients"), dict) else {}
    result: list[dict[str, Any]] = []
    for recipient_name in _recipient_names():
        recipient_state = recipients.get(recipient_name) if isinstance(recipients, dict) else {}
        briefs = recipient_state.get("briefs") if isinstance(recipient_state, dict) else {}
        for kind in ("morning", "evening"):
            due_at = brief_due_at(kind, today)
            key = f"{today.isoformat()}:{kind}"
            item = briefs.get(key) if isinstance(briefs, dict) else None
            item = item if isinstance(item, dict) else {}
            result.append(
                {
                    "recipient_name": recipient_name,
                    "kind": kind,
                    "label": "早报" if kind == "morning" else "晚报",
                    "due_at": due_at.astimezone(LOCAL_TZ).isoformat(),
                    "status": item.get("status") or ("pending" if now < due_at else "not_sent"),
                    "updated_at": item.get("updated_at"),
                    "error": item.get("error"),
                }
            )
    return result


def _systemd_unit_state(unit: str) -> dict[str, Any]:
    return systemd_unit_state(unit, trim_text=_trim_text)


async def _health_coverage(db: AsyncSession | None, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    coverage = snapshot.get("health_coverage")
    if not isinstance(coverage, list):
        module_digests = snapshot.get("module_digests") if isinstance(snapshot.get("module_digests"), dict) else {}
        coverage_payload = (
            module_digests.get("health_coverage") if isinstance(module_digests.get("health_coverage"), dict) else {}
        )
        coverage = coverage_payload.get("items") if isinstance(coverage_payload.get("items"), list) else []
    if coverage:
        return [item for item in coverage if isinstance(item, dict)]
    return await build_supervisor_health_coverage(
        db,
        snapshot,
        latest_wecom_ingest_loader=_load_latest_wecom_archive_ingest_run,
        systemd_unit_state_loader=_systemd_unit_state,
    )


async def get_wechat_bootstrap_payload(*, db: AsyncSession | None = None) -> dict[str, Any]:
    snapshot = await read_latest_supervisor_health_snapshot()
    critical_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "critical")
    warning_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "warning")
    today_text = local_now().date().isoformat()
    try:
        events, next_before_id = await list_wechat_events(limit=50, date_text=today_text)
    except LedgerError as exc:
        # 这个账号读不到消息记录（没开微信通知、没有读权）：今天的消息记为空，不报 500（通用站首日真机，12-12）。
        if exc.status_code not in (401, 403, 404, 417):
            raise
        events, next_before_id = [], None
    return {
        "snapshot": _build_supervisor_snapshot_view(snapshot),
        "alert_summary": {
            "overall_status": snapshot.get("overall_status") or "ok",
            "generated_at": snapshot.get("generated_at"),
            "critical_count": critical_count,
            "warning_count": warning_count,
            "alerts": snapshot.get("alerts") or [],
        },
        "today_briefs": _brief_statuses_for_today(),
        "recent_events": events,
        "next_before_id": next_before_id,
        "channel_status": (snapshot.get("module_digests") or {}).get("supervisor_channel") or {},
        "health_coverage": await _health_coverage(db, snapshot),
    }
