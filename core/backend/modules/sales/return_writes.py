"""销售退货生命周期规则与 ERPNext 原生退货待办批次（``ReturnTodoBatch``）写入派发。

页面、Agent、单据内核都经各自 Owner 在 ``case_write_scope`` 内写入 ERPNext 原生退货待办；
旧 SQLite 子表写入分支已随老演示写层退役。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from .return_schema import LIFECYCLE_STATES
from .return_todos import bound_waybills, open_physical_waybill_cases, unique_waybill_case
from .return_todos import ReturnTodoBatch, case_write_scope, collect_case_actions, current_batch, native_cases


class ReturnWriteError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


STATE_RANK = {state: index for index, state in enumerate(LIFECYCLE_STATES)}
EVENT_TARGET_STATE = {
    "reported": "reported",
    "accepted": "accepted",
    "dispatched": "in_transit",
    "received_pending_weigh": "received_pending_weigh",
    "weighed": "weighed",
    "closed": "closed",
}
_FILL_IF_EMPTY = frozenset({"customer_name"})
# 毛坯整块退货实测克重与原发货克重的默认容差（所有者 2026-12-10 拍板，#4130）。
DEFAULT_RETURN_WEIGHT_TOLERANCE_G = Decimal("1.0")


def return_weight_tolerance_g(
    override: Decimal | float | int | str | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
) -> Decimal:
    """读取毛坯整块退货克重容差（默认 1.0 克，支持调用方显式传参或企业配置覆盖，#4130）。"""
    raw = override
    if raw in (None, "") and isinstance(settings, Mapping):
        raw = settings.get("return_weight_tolerance_g")
        if raw in (None, ""):
            raw = settings.get("sales_return_weight_tolerance_g")
    if raw not in (None, ""):
        value = Decimal(str(raw))
        if value.is_finite() and value >= 0:
            return value
    return DEFAULT_RETURN_WEIGHT_TOLERANCE_G


def resolve_whole_piece_return_weight(
    origin_weight: Decimal | float | int | str,
    measured_weight: Decimal | float | int | str,
    *,
    tolerance_g: Decimal | float | int | str | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[Decimal | None, str | None]:
    """核对整块毛坯退货的实测克重与原发货剩余克重（所有者 2026-12-10 拍板，#4130）。

    - 差值 <= 容差（默认 1.0 克，含实退略重 <= 1.0 克）：返回 ``(原发货克重, 备注)``，
      账面统一按原发货克重记退货入库（兼容 ERPNext 原生退货不能超原发货量），并在单据备注写明实测克重；
      实测与原发货完全一致时备注为 ``None``。
    - 差值 > 容差（偏轻或偏重均停下）：返回 ``(None, 原因说明)``，交上层停下转值班台问人。
    """
    origin = Decimal(str(origin_weight))
    measured = Decimal(str(measured_weight))
    tolerance = return_weight_tolerance_g(tolerance_g, settings=settings)
    diff = abs(measured - origin)
    if diff > tolerance:
        return None, (
            f"实测退货克重 {measured.normalize():f} 克与原发货 {origin.normalize():f} 克"
            f"相差 {diff.normalize():f} 克，超过 {tolerance.normalize():f} 克容差，请转值班台人工核对"
        )
    if measured == origin:
        return origin, None
    return origin, (
        f"实测退货克重 {measured.normalize():f} 克（原发货 {origin.normalize():f} 克，"
        f"差值 {diff.normalize():f} 克在 {tolerance.normalize():f} 克容差内），"
        f"按原发货克重 {origin.normalize():f} 克记退货入库"
    )


# ---- 生命周期与字段合并规则（纯函数） -------------------------------------------------------


def piece_return_rules():
    from . import piece_returns

    return piece_returns


def advanced_state(current: str, event_type: str) -> str:
    """事件之后的状态：只进不退，不推进状态的事件（更正、明细整理等）保持原状态。"""

    target = EVENT_TARGET_STATE.get(event_type)
    return target if target and STATE_RANK[target] > STATE_RANK[current] else current


def close_blockers(case: Mapping[str, Any]) -> list[str]:
    """普通关闭的前提：要实物退回的先回库，财务调整先定下来。"""

    blockers = []
    if case.get("physical_return_mode") != "not_required" and case.get("inventory_resolution_status") != "applied":
        blockers.append("sales_return_case_inventory_not_closed")
    if case.get("financial_adjustment_status") == "pending":
        blockers.append("sales_return_case_financial_not_closed")
    return blockers


def merged_case_facts(case: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    """同一退货事件的后续来源带来的头字段，返回要改的字段（调用方已清洗）。

    新值为空不覆盖；客户名只补不改；实物口径一旦“混合”就保持；财务口径不退回“待处理”。
    """

    changes: dict[str, Any] = {}
    for key, value in incoming.items():
        current = case.get(key)
        if value in (None, ""):
            continue
        if key in _FILL_IF_EMPTY and current not in (None, ""):
            continue
        if key == "physical_return_mode":
            if value not in {"required", "not_required", "mixed"} or (current == "mixed" and value != "mixed"):
                continue
        if key == "financial_adjustment_status" and value == "pending" and current != "pending":
            continue
        if value != current:
            changes[key] = value
    return changes


def _require_batch(connection: Any) -> ReturnTodoBatch:
    if isinstance(connection, ReturnTodoBatch):
        return connection
    raise ReturnWriteError("sales_return_case_requires_erpnext", "销售退货写入须在 ERPNext 原生批次内执行")


async def run_case_write(db, work, *, touches=()):
    """Run case write work inside the active ERPNext return todo batch."""
    _ = (db, touches)
    batch = current_batch()
    if batch is None:
        raise ReturnWriteError("sales_return_case_requires_erpnext", "销售退货写入须在 ERPNext 原生批次内执行")
    return work(batch)


# ---- ERPNext 原生退货待办批次派发 -----------------------------------------------------------


def link_order(connection: Any, case_id: int, sales_order_id: int, *, now: datetime | None = None) -> bool:
    """退货事件挂上一张订单；已挂的零写入返回 False。"""

    return _require_batch(connection).link_order(case_id, sales_order_id, now=now)


def link_source(
    connection: Any,
    case_id: int,
    *,
    source_channel: str,
    source_id: str,
    source_item_key: str = "",
    source_role: str = "evidence",
    evidence_hash: str = "",
    payload_json: str = "{}",
    replace: bool = False,
    now: datetime | None = None,
) -> bool:
    """登记一条来源。"""

    return _require_batch(connection).link_source(
        case_id,
        source_channel=source_channel,
        source_id=source_id,
        source_item_key=source_item_key,
        source_role=source_role,
        evidence_hash=evidence_hash,
        payload_json=payload_json,
        replace=replace,
        now=now,
    )


def append_items(
    connection: Any,
    case_id: int,
    items: Sequence[Mapping[str, Any]],
    *,
    identity: Callable[[Mapping[str, Any]], str],
    now: datetime | None = None,
) -> list[int]:
    """追加明细，已有同身份的跳过（重放零写入）。"""

    return _require_batch(connection).append_items(case_id, items, identity=identity, now=now)


def update_items(
    connection: Any,
    case_id: int,
    changes: Mapping[int, Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> int:
    """改明细字段；值没变的不写。"""

    return _require_batch(connection).update_items(case_id, changes, now=now)


def record_event(
    connection: Any,
    case_id: int,
    *,
    event_type: str,
    event_at: datetime,
    source_channel: str,
    source_id: str,
    actor: str,
    idempotency_key: str,
    payload_json: str,
    now: datetime | None = None,
) -> bool:
    """记一条生命周期事件；同一幂等键已记过的零写入返回 False。"""

    return _require_batch(connection).record_event(
        case_id,
        event_type=event_type,
        event_at=event_at,
        source_channel=source_channel,
        source_id=source_id,
        actor=actor,
        idempotency_key=idempotency_key,
        payload_json=payload_json,
        now=now,
    )


def upsert_review(
    connection: Any,
    *,
    source_channel: str,
    source_id: str,
    source_item_key: str,
    values: Mapping[str, Any],
    now: datetime | None = None,
) -> int:
    """一条来源找不到唯一归属时留一份待人工判定。"""

    return _require_batch(connection).upsert_review(
        source_channel=source_channel,
        source_id=source_id,
        source_item_key=source_item_key,
        values=values,
        now=now,
    )


def resolve_review(
    connection: Any,
    *,
    source_channel: str,
    source_id: str,
    source_item_key: str,
    case_id: int,
    now: datetime | None = None,
) -> bool:
    """来源已归到一个退货事件：把它的待判定记成已判定。"""

    return _require_batch(connection).resolve_review(
        source_channel=source_channel,
        source_id=source_id,
        source_item_key=source_item_key,
        case_id=case_id,
        now=now,
    )


def write_received_return(
    connection: Any,
    *,
    header: Mapping[str, Any],
    sales_order_id: int | None,
    source: Mapping[str, Any],
    item: Mapping[str, Any],
    received_at: datetime,
    outcomes: Mapping[str, Decimal],
    actor: str,
    now: datetime | None = None,
    native_identity=None,
    prior_case_id=None,
    original=None,
) -> int:
    """记一次已收到的退货，返回退货单编号。"""

    _ = now
    return _require_batch(connection).write_received_return(
        header=header,
        order_id=sales_order_id,
        source=source,
        item=item,
        received_at=received_at,
        outcomes=outcomes,
        actor=actor,
        identity=native_identity,
        prior_case_id=prior_case_id,
        original=original,
    )


__all__ = [
    "DEFAULT_RETURN_WEIGHT_TOLERANCE_G",
    "EVENT_TARGET_STATE",
    "ReturnTodoBatch",
    "ReturnWriteError",
    "STATE_RANK",
    "advanced_state",
    "append_items",
    "bound_waybills",
    "case_write_scope",
    "close_blockers",
    "collect_case_actions",
    "current_batch",
    "link_order",
    "link_source",
    "merged_case_facts",
    "native_cases",
    "open_physical_waybill_cases",
    "piece_return_rules",
    "record_event",
    "resolve_review",
    "resolve_whole_piece_return_weight",
    "return_weight_tolerance_g",
    "run_case_write",
    "unique_waybill_case",
    "update_items",
    "upsert_review",
    "write_received_return",
]
