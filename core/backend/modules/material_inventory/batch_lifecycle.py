"""逐件批次的库位、生命周期、出库与退回核对。调用方提供编号、库位和工序口径。"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from backend.kernel.runtime.public import PostedMove, finite_decimal
from backend.modules.inventory.public.erpnext import InventoryLedger, warehouse

logger = logging.getLogger(__name__)
BATCH_OUTBOUND_KINDS = frozenset({"pickup", "sale"})


@dataclass(frozen=True, eq=False)
class LedgerEvent:
    kind: str
    business_date: date | None
    sort_id: int = 0
    event_type: str | None = None
    detail: str | None = None
    weight_g: Any = None
    ref: Any = None
    posting_time: time = time.min


@dataclass(frozen=True)
class BatchPosition:
    """Current physical position and evidence from the latest sale and arrival."""

    location: str | None
    last_sale_from: str | None = None
    last_sale_document_id: int | None = None
    last_sale_date: date | None = None
    last_sale_weight_g: Decimal | None = None
    last_move: PostedMove | None = None
    last_in_date: date | None = None


def batch_positions(
    keys: Iterable[str], moves: Iterable[PostedMove], sales: Iterable[PostedMove], *,
    base_key: Callable[[str], str], on_hand: Collection[str],
) -> dict[str, BatchPosition]:
    """Use the supplied movement order. Last sale is tracked across all cycles of an item."""
    last_sales = {base_key(move.item_key): move for move in sales}
    by_identity: dict[str, list[PostedMove]] = {}
    for move in moves:
        by_identity.setdefault(base_key(move.item_key), []).append(move)
    positions = {}
    for key in keys:
        identity = base_key(key)
        sale = last_sales.get(identity)
        # A base key spans all its cycles; a qualified key selects just that cycle.
        matching_moves = [
            move for move in by_identity.get(identity, ()) if key == identity or move.item_key == key
        ]
        held = [
            location for location in on_hand
            if sum(move.quantity * (int(move.to_location == location) - int(move.from_location == location))
                   for move in matching_moves) > 0
        ]
        location = held[0] if len(held) == 1 else None
        latest = matching_moves[-1] if matching_moves else None
        if not held:
            last_outbound = next((
                move for move in reversed(matching_moves)
                if move.from_location in on_hand and move.to_location not in on_hand and move.quantity > 0
            ), None)
            if last_outbound is not None:
                latest = last_outbound
                location = last_outbound.to_location

        # Only a positive net arrival that day starts a new period on hand.
        arrivals = defaultdict(Decimal)
        for move in matching_moves:
            if move.move_date:
                arrivals[move.move_date] += move.quantity * (
                    int(move.to_location in on_hand) - int(move.from_location in on_hand)
                )
        positions[key] = BatchPosition(
            location=location,
            last_sale_from=sale.from_location if sale else None,
            last_sale_document_id=sale.document_id if sale else None,
            last_sale_date=sale.move_date if sale else None,
            last_sale_weight_g=sale.weight_g if sale else None,
            last_move=latest,
            last_in_date=max((day for day, amount in arrivals.items() if amount > 0), default=None),
        )
    return positions


def batch_status(
    position: BatchPosition | None, processing_events: Iterable[LedgerEvent], *,
    location_status: Mapping[str, str], stage_rank: Mapping[str, int], stage_status: Mapping[str, str],
    move_event: Callable[[PostedMove | None, str], LedgerEvent | None],
) -> tuple[str, LedgerEvent | None]:
    """Resolve a location first, then the latest stage since the last arrival."""
    location = getattr(position, "location", None)
    move = getattr(position, "last_move", None)
    if location in location_status:
        status = location_status[location]
        return status, move_event(move, status)

    since = getattr(position, "last_in_date", None)
    stages = [event for event in processing_events if since is None or (event.business_date or date.min) >= since]
    if stages:
        latest = max(stages, key=lambda event: batch_event_order(event, stage_rank))
        return stage_status[latest.kind], latest
    status = "picked_up" if location == "processing" else "out_stock"
    return status, move_event(move, status)


def batch_event_order(event: LedgerEvent, kind_order: Mapping[str, int]) -> tuple[date, int, int]:
    return event.business_date or date.min, kind_order[event.kind], int(event.sort_id or 0)


def batch_duplicate_outbounds(events: Iterable[LedgerEvent]) -> list[LedgerEvent]:
    # 防重看原生过账顺序。只有时刻完全相同时，新凭证才排在已有凭证之后。
    # 工序展示仍用 batch_event_order，不能把展示用的类型优先级拿来重排退货。
    def order(event: LedgerEvent):
        return event.business_date or date.min, event.posting_time, event.event_type == "candidate", event.sort_id

    available = True
    duplicates: list[LedgerEvent] = []
    for event in sorted(events, key=order):
        if event.kind in ("inbound", "return"):
            available = True
        elif event.kind in BATCH_OUTBOUND_KINDS:
            if not available:
                duplicates.append(event)
            available = False
    return duplicates


def batch_outbound_conflicts(
    ledger: Mapping[str, Iterable[LedgerEvent]], wanted: Iterable[tuple[str, datetime, str]], *,
    prefix: str, source_date: date,
) -> list[str]:
    # Candidates in the same request share the preceding candidates' history.
    history = {key: list(events) for key, events in ledger.items()}
    conflicts: list[str] = []
    for identity, instant, kind in wanted:
        existing = history.setdefault(identity, [])
        receipts = [datetime.combine(event.business_date, event.posting_time)
                    for event in existing if event.kind == "inbound" and event.business_date]
        if receipts and (min(receipts).date() > source_date or min(receipts) > instant):
            conflicts.append(f"{prefix}:future_inbound:{identity}")
        before = set(batch_duplicate_outbounds(existing))
        existing.append(LedgerEvent(kind, instant.date(), event_type="candidate", posting_time=instant.time()))
        if any(event not in before for event in batch_duplicate_outbounds(existing)):
            conflicts.append(f"{prefix}:duplicate_outbound:{identity}")
    return list(dict.fromkeys(conflicts))


def return_conflict(
    events: Iterable[LedgerEvent],
    *,
    business_date: date,
    require_inbound: bool = True,
) -> tuple[str | None, LedgerEvent | None, LedgerEvent | None]:
    """退货须有入库、须对原销售、上次退货后须再有销售。

    返回（冲突码或 None、被退回的原销售、此前最近一次退货）。无业务日期的销售
    不能证明发生在退货之后，按此前销售处理。
    """

    rows = list(events)
    if require_inbound and not any(event.kind == "inbound" for event in rows):
        return "missing_formal_inbound", None, None

    def latest(kind: str) -> LedgerEvent | None:
        return max(
            (
                event
                for event in rows
                if event.kind == kind
                and (event.business_date is None or event.business_date <= business_date)
            ),
            key=lambda event: (event.business_date or date.min, int(event.sort_id or 0)),
            default=None,
        )

    latest_sale = latest("sale")
    if latest_sale is None:
        return "missing_prior_sale", None, None
    latest_return = latest("return")
    if (
        latest_return is not None
        and latest_sale.business_date is not None
        and latest_return.business_date is not None
        and latest_return.business_date >= latest_sale.business_date
    ):
        return "duplicate_return_without_later_sale", latest_sale, latest_return
    return None, latest_sale, latest_return


def weight_exceeds_tolerance(left: Any, right: Any, tolerance: Decimal) -> bool:
    """两侧都有重量且差值超过容差时为真；缺一侧不判不一致。"""

    left_value, right_value = finite_decimal(left), finite_decimal(right)
    if left_value is None or right_value is None:
        return False
    return abs(left_value - right_value) > tolerance


async def batch_balances_by_location(
    ledger: InventoryLedger, *, kind: str, items: Mapping, identities: Collection[str],
    base_key: Callable[[str], str], on_hand: Collection[str], as_of: date | None, label: str,
):
    batches = []
    if identities:
        batches = [row["batch_no"] for row in await ledger.batch_keys(kind, items=items)
                   if base_key(row["key"]) in identities]
    if not items or (identities and not batches):
        return []
    balances = await ledger.balances(codes=list(items), batches=batches, as_of=as_of)
    settings = await ledger.read_warehouse_settings()
    locations = {warehouse(settings, kind, role): role for role in settings["warehouses"][kind]}
    locations.pop(None, None)
    skipped = sum(bool(row["quantity"]) and row["warehouse"] not in locations for row in balances)
    if skipped:
        logger.warning("%s结存跳过 %d 行未登记仓库", label, skipped)
    return [(row, locations[row["warehouse"]]) for row in balances if row["item_code"] in items and row["batch_no"]
            and locations.get(row["warehouse"]) in on_hand]


def unique_batches_by_identity(
    rows: Iterable[Mapping[str, str]], wanted: Collection[str], *, base_key: Callable[[str], str],
) -> dict[str, str]:
    found: dict[str, set[str]] = {}
    for row in rows:
        identity = base_key(row["key"])
        if identity in wanted:
            found.setdefault(identity, set()).add(row["batch_no"])
    return {identity: next(iter(batches)) for identity, batches in found.items() if len(batches) == 1}


async def batch_receipt_dates(
    ledger: InventoryLedger, wanted: set[str], warehouses: list[str], receipt_type: str, *, through: date,
) -> dict[str, date]:
    """Return a date only for one submitted receipt, including its unambiguous repack chain."""
    ancestors = await ledger.repack_batch_ancestors(wanted, through=through)
    child = "`tabStock Entry Detail`"
    rows = await ledger.erp.list("Stock Entry", fields=[
        "name", "posting_date", "posting_time", f"{child}.batch_no as batch_no", f"{child}.name as stock_row",
    ], filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1],
        ["purpose", "=", "Material Receipt"], ["stock_entry_type", "=", receipt_type],
        ["items.t_warehouse", "in", warehouses], ["items.batch_no", "in", sorted(wanted | ancestors)],
        ["posting_date", "<=", through.isoformat()],
    ])
    # The same forward-chain rules reject a fork or cycle even if only
    # one branch leads back to a requested batch.
    paths = await ledger.repack_batch_paths({row["batch_no"] for row in rows} & ancestors, through=through)

    receipts = defaultdict(dict)
    for row in rows:
        batch = row["batch_no"]
        day = date.fromisoformat(str(row["posting_date"])[:10])
        identity = row["name"], row["stock_row"]
        if batch in wanted:
            receipts[batch][identity] = day
        if (path := paths.get(batch)) and path[-1][1] in wanted:
            receipts[path[-1][1]][identity] = day
    return {batch: next(iter(days.values())) for batch, days in receipts.items() if len(days) == 1}
