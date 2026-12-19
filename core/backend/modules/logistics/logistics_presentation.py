"""How one shipment is said in plain words — the only place it is decided.

The logistics list, the logistics card and the "很久没更新" strip all read this
projection of a ``shipment_to_out`` row, so the party/goods wording, the SF
status sentence and the stale threshold cannot drift between surfaces.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from backend.modules.material_inventory.public import logistics_policy
from backend.timeutils import utc_now

# 承运商明确终止的状态：物流 Owner 把这类运单当作已结束的历史，颜色不再按旧签收时间算。
CANCELLED_SHIPMENT_STATUS_TEXTS = frozenset({"已取消", "已作废"})

# 两周以上没有新进度的单子另说“很久没更新”，不当成正常在路上。
STALE_DAYS = 14
MANUAL_DELIVERED_STATUS = "已收到（人工确认）"

_GENERIC_CARGO = {"顺丰特快", "顺丰标快", "特快", "标快", "物品", "文件"}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _business_tz() -> ZoneInfo:
    from backend.config import settings

    return ZoneInfo(settings.business_timezone)


def _now_local() -> datetime:
    return utc_now().replace(tzinfo=timezone.utc).astimezone(_business_tz()).replace(tzinfo=None)


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        # SF times are stored as naive business-local times; aware values are converted.
        return value if value.tzinfo is None else value.astimezone(_business_tz()).replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = _text(value)
    if not text:
        return None
    try:
        return _parse(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


def month_day(value: Any) -> str:
    parsed = _parse(value)
    return f"{parsed.month}/{parsed.day}" if parsed else ""


def days_since(value: Any, *, now: datetime | None = None) -> int:
    parsed = _parse(value)
    if parsed is None:
        return 0
    return math.floor(((now or _now_local()) - parsed).total_seconds() / 86400)


def business_kind(item: dict[str, Any]) -> str:
    value = _text(item.get("business_kind"))
    policy = logistics_policy()
    kinds = {"sale", "customer_return", "private", policy.terms.stock_out,
             policy.terms.subcontract_out, policy.terms.subcontract_back}
    kinds.update(rule.business_kind for rule in policy.receiving_attribution_rules)
    return value if value in kinds else "other"


def cargo_text(item: dict[str, Any]) -> str:
    cargo = _text(item.get("cargo_name"))
    return cargo if cargo and cargo not in _GENERIC_CARGO else ""


def party_for(item: dict[str, Any], kind: str) -> str:
    """对方：系统登记名；没有时私人件写“个人”，其余写“未登记”。"""

    name = _text(item.get("counterparty_name"))
    if name:
        return name
    return "个人" if kind == "private" else "未登记"


def state_of(item: dict[str, Any]) -> str:
    status = _text(item.get("status_text"))
    # 取消/作废优先于签收：顺丰后发的取消不会清掉旧签收时间。
    if status in CANCELLED_SHIPMENT_STATUS_TEXTS:
        return "cancelled"
    if item.get("signed_time") or "签收" in status:
        return "signed"
    if "取消" in status:
        return "cancelled"
    return "moving"


def manual_delivered(item: dict[str, Any]) -> bool:
    return bool(item.get("manual_delivered")) and _text(item.get("status_text")) == MANUAL_DELIVERED_STATUS


def stale_days(item: dict[str, Any], *, now: datetime | None = None) -> int:
    return days_since(item.get("latest_event_time") or item.get("pickup_time") or item.get("order_time"), now=now)


def status_sentence(item: dict[str, Any], *, now: datetime | None = None) -> str:
    """顺丰状态说成一句人话（原文留在来源里）。"""

    text = re.sub(r"\s+", " ", _text(item.get("status_text")))
    resend = re.search(r"新派送时间\s*[（(]\s*\d{4}-(\d{2})-(\d{2})\s+(\d{1,2}):", text)
    if resend:
        hour = int(resend.group(3))
        part = "上午" if hour < 12 else "下午" if hour < 18 else "晚上"
        return f"顺丰约 {int(resend.group(1))}/{int(resend.group(2))} {part}再送"
    phase = ""
    if re.search(r"待揽收|未揽收", text):
        phase = "还没来取件"
    elif re.search(r"派件异常|派送失败|未妥投", text):
        phase = "派件没成功"
    elif re.search(r"派送中|派件中", text):
        phase = "正在派送"
    elif re.search(r"运输中|在途|到达|发往|中转", text):
        phase = "在运输"
    elif re.search(r"揽收|收取快件", text):
        phase = "已揽收"
    stale = stale_days(item, now=now)
    if stale > STALE_DAYS:
        if phase == "还没来取件":
            return f"下单 {stale} 天顺丰还没来取件"
        return f"顺丰揽收后 {stale} 天没更新" if phase == "已揽收" else f"顺丰 {stale} 天没更新"
    return f"顺丰{phase}" if phase else "顺丰还在送"


def _purpose(kind: str) -> str:
    return logistics_policy().terms.purposes.get(kind, "")


def _result_text(item: dict[str, Any], state: str) -> str:
    if manual_delivered(item):
        return f"{month_day(item.get('manual_delivered_at') or item.get('signed_time'))} 已收到（人工确认）"
    if state == "signed":
        return f"{month_day(item.get('signed_time'))} 签收" if item.get("signed_time") else "已签收"
    if state == "cancelled":
        return "已取消"
    return "还没送到"


def shipment_date(item: dict[str, Any]) -> str:
    for key in ("order_time", "pickup_time", "signed_time", "latest_event_time", "created_at"):
        parsed = _parse(item.get(key))
        if parsed:
            return parsed.date().isoformat()
    return ""


def shipment_presentation(item: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Plain-language view of one ``shipment_to_out`` row for every surface."""

    kind = business_kind(item)
    summary = _text(item.get("business_product_summary"))
    policy = logistics_policy()
    crystal, goods = (policy.display_goods(item, kind, cargo_text(item)) if policy.display_goods
                     else ("", cargo_text(item) or summary))
    party = party_for(item, kind)
    party_known = bool(_text(item.get("counterparty_name")))
    state = state_of(item)
    direction = _text(item.get("direction"))
    stale = stale_days(item, now=now)
    status = status_sentence(item, now=now)
    what = " ".join(part for part in (crystal, goods) if part)
    result = _result_text(item, state)
    receiving = next((rule for rule in policy.receiving_attribution_rules if rule.business_kind == kind), None)
    if kind == policy.terms.stock_out and policy.external_route.headline:
        headline = f"{policy.external_route.headline}，{result}"
    elif receiving:
        headline = f"{receiving.headline}，{result}"
    elif kind == "customer_return":
        headline = f"收到{party}退回的{f' {what}' if what else '货'}，{result}"
    elif template := policy.terms.receiving_headlines.get(kind):
        headline = template.format(party=party, goods=f" {what}" if what else policy.terms.default_goods, result=result)
    elif direction == "receiving":
        headline = f"收到{party}寄来的{f' {what}' if what else '件'}，{result}"
    else:
        headline = f"寄给{party}{f' {what}' if what else ''}{_purpose(kind)}，{result}"
    date_text = shipment_date(item)
    verb = (f"收{party}寄来的" if party_known else "收到") if direction == "receiving" else (f"寄{party}" if party_known else "寄出")
    moving = f"{month_day(date_text)} {verb}{f' {what}' if what else ''}{_purpose(kind)}，{status}"
    return {
        "kind": kind,
        "party": party,
        "party_known": party_known,
        "crystal": crystal,
        "goods": goods,
        "state": state,
        "date": date_text,
        "stale_days": stale,
        "stale": state == "moving" and stale > STALE_DAYS,
        "status_sentence": "" if state == "signed" else status,
        "headline": headline,
        "moving_sentence": moving,
        "manual_delivered": manual_delivered(item),
        "return_unmatched": kind == "customer_return" and "待人工对应" in summary,
    }
