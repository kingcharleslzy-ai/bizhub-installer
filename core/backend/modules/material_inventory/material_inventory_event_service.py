"""杂项物料的库存：和其他库存同一本账（通用库存账 ``stock_moves``，物品类别 ``material``，物品键是物料品目号）。

- 一个写入者：收、领、退、调拨、报废都是物料单据（单据内核 ``material_inventory_event``），由台账端口落成
  ``stock_moves`` 行，作废打标记（同 ERPNext 取消凭证）。这里只给登记入口（经单据内核）、写前校验和余额读取。
- 开账：每个物料 + 库位以最近一次正式月盘点的期末数为底（同 ERPNext Stock Reconciliation），之后逐笔累加该月底
  之后的移动。数量带计量单位，按盘点单位换算（重量单位之间可换算，其余须同单位）；余额任何一天都不许为负。
"""

from __future__ import annotations

import calendar
import json
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.inventory.public import MovementWriteError, check_direction, movement_kind

from backend.modules.platform.source_ingress.public import message_store
from . import public as material_rules
from .material_moves import MATERIAL, MATERIAL_SUPPLIER, MATERIAL_VIRTUAL_LOCATIONS, material_event_type
from .policy import material_policy
from backend.modules.platform.operations.public import LedgerBusinessRuleRejected


EVENT_TYPES = frozenset({"receipt", "usage", "return", "transfer", "scrap"})
FORMAL_STOCKTAKE_STATUSES = frozenset({"imported", "confirmed", "reviewed", "closed"})
EVENT_TYPE_LABELS = {
    "receipt": "采购收货",
    "usage": "日常领用",
    "return": "退回",
    "transfer": "调拨",
    "scrap": "报废",
}
MATERIAL_DOCUMENT = "material_inventory_event"


class MaterialInventoryEventError(ValueError):
    """The proposed movement cannot safely affect the formal material ledger."""

    def __init__(self, message: str, *, risk_code: str | None = None) -> None:
        super().__init__(message)
        # 写入程序自报的审核原因，原样进审核单（不再按错误字眼归类）。
        self.risk_code = risk_code


def _decimal(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise MaterialInventoryEventError("quantity_invalid", risk_code="numeric_closure_failed") from exc
    if not result.is_finite() or result <= 0:
        raise MaterialInventoryEventError("quantity_must_be_positive")
    return result


def _month_end(period_month: str) -> date:
    try:
        year, month = (int(part) for part in str(period_month).split("-", 1))
        return date(year, month, calendar.monthrange(year, month)[1])
    except (TypeError, ValueError) as exc:
        raise MaterialInventoryEventError("stocktake_period_invalid") from exc


def _unit_label(unit: Any | None) -> str:
    return str(unit.display_name if unit else "")


async def convert_material_quantity(
    db: AsyncSession,
    item_id: int | str,
    quantity: Decimal,
    *,
    source_unit: Any,
    target_unit: Any,
    voucher_code: str | None = None,
) -> Decimal:
    """物料数量换单位，读写都走这一个口：同一单位原样；千克、克这类重量单位按单位主数据的固定倍数；
    其余业务单位（盒、双、包……）只认 ERPNext 货品自带的换算表。换不过去报 unit_conversion_not_defined。"""
    quantity = Decimal(str(quantity))
    if source_unit.id == target_unit.id:
        return quantity
    from backend.kernel.runtime.public import MASS_UNIT_GRAMS

    def grams(unit):
        return MASS_UNIT_GRAMS.get(str(unit.canonical_code).lower()) or MASS_UNIT_GRAMS.get(str(unit.display_name).lower())

    source_grams, target_grams = grams(source_unit), grams(target_unit)
    if source_grams and target_grams:
        return quantity * source_grams / target_grams
    from .stock_move_ledger import MaterialLedgerAdapter
    factors = await MaterialLedgerAdapter().material_uom_factors(db, item_id, target_unit, voucher_code)
    if factors:
        have, want = factors.get(source_unit.display_name), factors.get(target_unit.display_name)
        if have and want:
            return quantity * have / want
    raise MaterialInventoryEventError(
        f"unit_conversion_not_defined:{source_unit.canonical_code}:{target_unit.canonical_code}", risk_code="master_data_ambiguous"
    )


def _closed_period(until: date) -> str:
    """截止日不晚于 ``until`` 的最后一个月盘期间。"""

    period = until.strftime("%Y-%m")
    if _month_end(period) <= until:
        return period
    return f"{until.year - 1}-12" if until.month == 1 else f"{until.year}-{until.month - 1:02d}"


async def read_material_monthly_record(key: int):
    """Read the historical monthly row preserved with its native count or warehouse."""
    from types import SimpleNamespace
    from backend.modules.master_data.public import entity_record
    from backend.modules.platform.operations.public import ErpClient

    erp = ErpClient.from_settings()
    identity = f"material_monthly_stocktakes:{key}"
    stem = f"legacy-material_monthly_stocktakes-{key}"
    try:
        files = await erp.list("File", fields=["file_url"], filters=[
            ["is_private", "=", 1], ["file_name", "in", [stem + suffix for suffix in
             (".json", "-no-change.json", "-source-file.json")]]])
        original = None
        for url in sorted({f["file_url"] for f in files}):
            content = await erp.read_private_file(url)
            if content is None:
                raise MaterialInventoryEventError("material_monthly_original_missing")
            envelope = json.loads(content)
            if envelope.get("key") not in ("opening:" + identity, "opening:" + identity + ":no-change"):
                raise MaterialInventoryEventError("material_monthly_original_mismatch")
            for source in envelope.get("sources") or ():
                row = source.get("original") or {}
                if source.get("key") == identity and str(row.get("id")) == str(key):
                    if original is not None and original != row:
                        raise MaterialInventoryEventError("material_monthly_original_conflict")
                    original = row
        if original is None:
            return None
        for field in ("opening_qty", "purchase_qty", "transfer_in_qty", "usage_qty",
                      "transfer_out_qty", "closing_qty", "formula_diff"):
            if original.get(field) is not None:
                original[field] = Decimal(str(original[field]))
        return SimpleNamespace(**original, item=await entity_record(None, "material", original["item_id"]))
    finally:
        await erp.close()


async def _latest_stocktake(
    db: AsyncSession, *, item_id: int, location_key: str, baseline_until: date | None = None
) -> Any | None:
    _ = (db, item_id, location_key, baseline_until)
    return None


def material_event_movement_kind(event_type: str) -> str:
    try:
        return movement_kind(event_type)
    except MovementWriteError as exc:
        raise MaterialInventoryEventError(exc.code, risk_code=exc.risk_code) from exc


def validate_material_event_direction(
    event_type: str, *, from_location_id: int | None, to_location_id: int | None,
) -> None:
    try:
        check_direction(event_type, from_location_id, to_location_id)
    except MovementWriteError as exc:
        raise MaterialInventoryEventError(exc.code, risk_code=exc.risk_code) from exc


async def _target_unit_for_location(
    db: AsyncSession,
    *,
    item: Any,
    location: Any,
    baseline_until: date | None = None,
) -> tuple[Any | None, Any | None, date | None]:
    _ = db
    until = baseline_until or material_policy().business_write_now().date()
    _, _, target_unit, baseline, cutoff = await _native_balance_target(int(item.id), int(location.id), until)
    return target_unit, baseline, cutoff


async def _location_effects(
    db: AsyncSession,
    *,
    item_id: int,
    location_key: str,
    target_unit: Any,
    after_date: date | None,
    as_of: date,
) -> list[tuple[Any, Decimal]]:
    effects, _current, _missing = await _native_location_effects(
        db, item_id=item_id, location_key=location_key, target_unit=target_unit, after_date=after_date, as_of=as_of
    )
    return effects


async def _native_location_effects(db, *, item_id, location_key, target_unit, after_date, as_of, moves=None):
    from types import SimpleNamespace
    from backend.modules.master_data.public import entity_record
    from .stock_move_ledger import MaterialLedgerAdapter
    if moves is None:   # 整页结存由调用方一次读好全部物料的流水交进来，这里只在单查一个物料时读
        moves = await MaterialLedgerAdapter().load(db, [str(item_id)], as_of=as_of)
    result, current, missing = [], Decimal(0), set()
    for move in moves:
        sign = int(move.to_location == location_key) - int(move.from_location == location_key)
        if not sign:
            continue
        source_unit = (
            target_unit
            if move.refs["unit_id"] == target_unit.id
            else await entity_record(None, "unit", move.refs["unit_id"])
        )
        try:
            amount = await convert_material_quantity(db, item_id, move.quantity, source_unit=source_unit, target_unit=target_unit)
        except MaterialInventoryEventError:
            # 换不过去的行不进合计，结存行标“单位没对上”（和读原生流水同一个规矩），不让一个物料拖垮整页。
            missing.add(f'{source_unit.display_name}→{target_unit.display_name}')
            continue
        effect = sign * amount
        current += effect
        if after_date is not None and move.move_date <= after_date:
            continue
        if move.move_date == date.min:
            continue
        result.append((SimpleNamespace(id=move.move_id, move_date=move.move_date,
            from_location=move.from_location, to_location=move.to_location, quantity=move.quantity,
            unit_id=source_unit.id, document_id=move.document_id,
            source_wechat_message_id=move.refs.get('source_wechat_message_id')), effect))
    return result, current, missing


async def _unchanged_material_counts(ledger, warehouse_name, item_id, codes):
    from backend.kernel.runtime.public import once_per_read
    from backend.modules.platform.evidence.public import archived_originals

    async def load():
        prefix = "opening:material_monthly_stocktakes:"
        files = await ledger.erp.list("File", fields=["bizhub_source_key"], filters=[
            ["is_private", "=", 1], ["attached_to_doctype", "=", "Warehouse"],
            ["attached_to_name", "=", warehouse_name], ["bizhub_source_key", "like", prefix + "%:no-change"]])
        identities = [row["bizhub_source_key"].removeprefix(prefix) for row in files]
        return await archived_originals(ledger.erp, "material_monthly_stocktakes", identities, with_entry=True)

    archives = await once_per_read("material_unchanged_counts", (ledger.erp.site_identity, warehouse_name), load)
    counts = []
    for key, (source, entry, sources) in archives.items():
        if str(source.get("item_id")) != str(item_id):
            continue
        origin = key.removeprefix("opening:").removesuffix(":no-change")
        if origin != f"material_monthly_stocktakes:{source['id']}":
            raise MaterialInventoryEventError("material_monthly_original_mismatch")
        allowed = {origin}
        for fact in sources:
            move = fact.get("original") or {}
            if (fact.get("key") == f"stock_moves:{move.get('id')}" and move.get("item_kind") == MATERIAL
                    and str(move.get("spec")) == str(item_id) and not move.get("is_cancelled")):
                allowed.add(fact["key"])
        lines = [r for r in entry["items"] if r.get("warehouse") == warehouse_name]
        if not lines or any(r.get("bizhub_line_key") not in allowed or r.get("item_code") not in codes for r in lines):
            raise MaterialInventoryEventError("material_monthly_original_mismatch", risk_code="formal_relation_ambiguous")
        counts.extend({"name": key, "posting_date": entry["posting_date"], "posting_time": entry["posting_time"],
                       "counted_code": line["item_code"]} for line in lines)
    return counts


async def _native_balance_target(item_id, location_id, until):
    from types import SimpleNamespace
    from backend.modules.master_data.public import entity_record
    from .stock_move_ledger import MaterialLedgerAdapter

    item = await entity_record(None, "material", item_id)
    places = [(wh, origin) for wh, origin in await MaterialLedgerAdapter.active_material_locations()
              if str(origin["id"]) == str(location_id)]
    if item is None or len(places) != 1:
        raise MaterialInventoryEventError("material_balance_target_missing")
    unit = await entity_record(None, "unit", item.default_unit_id) if item.default_unit_id else None
    adapter = MaterialLedgerAdapter()
    ledger = await adapter.ledger(None)
    try:
        codes, units = await adapter.item_codes(None, [str(item_id)], ledger)
        place, original = places[0]
        location = SimpleNamespace(id=location_id, key=original["key"], display_name=original["display_name"])
        counts = await ledger.erp.list("Stock Reconciliation", fields=["name", "posting_date", "posting_time", "`tabStock Reconciliation Item`.item_code as counted_code", "`tabStock Reconciliation Item`.bizhub_line_key as line_key"], filters=[
            ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["posting_date", "<=", str(until)],
            ["Stock Reconciliation Item", "item_code", "in", sorted(codes)],
            ["Stock Reconciliation Item", "warehouse", "=", place["name"]]],
            order_by="posting_date desc, posting_time desc, creation desc") if codes else []
        counts = [row for row in counts if not str(row.get("line_key") or "").endswith(":previous_unit")]
        for count in await _unchanged_material_counts(ledger, place["name"], item_id, codes):
            if str(count["posting_date"]) <= str(until):
                counts.append(count)
        counts.sort(key=lambda row: (str(row["posting_date"]), str(row["posting_time"])), reverse=True)
        latest = counts[0] if counts else None
        cutoff = date.fromisoformat(str(latest["posting_date"])) if latest else None
        counted_codes = {row["counted_code"] for row in counts if (str(row["posting_date"]), str(row["posting_time"])) == (str(latest["posting_date"]), str(latest["posting_time"]))} if latest else set()
        if counted_codes - units.keys():
            raise MaterialInventoryEventError("material_historical_item_unresolved", risk_code="master_data_ambiguous")
        stock_units = {units[code].id: units[code] for code in counted_codes}
        if len(stock_units) == 1:
            unit = next(iter(stock_units.values()))
        elif len(stock_units) > 1:
            raise MaterialInventoryEventError("material_unit_unresolved", risk_code="master_data_ambiguous")
        baseline = SimpleNamespace(id=latest["name"], period_month=str(cutoff)[:7], closing_qty=None,
                                   unit=unit.display_name) if latest else None
        return item, location, unit, baseline, cutoff
    finally:
        await ledger.close()


async def material_month_receipts(monthly):
    from backend.modules.inventory.public.erpnext import warehouse
    from .stock_move_ledger import MaterialLedgerAdapter

    adapter = MaterialLedgerAdapter()
    ledger = await adapter.ledger(None)
    try:
        codes, _ = await adapter.item_codes(None, [str(monthly.item_id)], ledger)
        if not codes:
            return []
        place = warehouse(await ledger.read_warehouse_settings(), "material", monthly.location_key)
        return await ledger.erp.list("Stock Entry", fields=["name", "posting_date", "supplier_name",
            "`tabStock Entry Detail`.name as detail_name", "`tabStock Entry Detail`.qty as quantity",
            "`tabStock Entry Detail`.uom as unit"], filters=[
                ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["purpose", "=", "Material Receipt"],
                ["posting_date", "between", [monthly.period_month + "-01", str(_month_end(monthly.period_month))]],
                ["Stock Entry Detail", "item_code", "in", sorted(codes)], ["Stock Entry Detail", "t_warehouse", "=", place]],
                order_by="posting_date asc, posting_time asc, creation asc")
    finally:
        await ledger.close()


async def get_material_current_balance(
    db: AsyncSession,
    *,
    item_id: int,
    location_id: int,
    as_of: date | None = None,
    baseline_until: date | None = None,
    frozen: bool = False,
    moves: list[Any] | None = None,
) -> dict[str, Any]:
    as_of = as_of or material_policy().business_write_now().date()
    until = min(as_of, baseline_until or as_of)
    item, location, target_unit, baseline, cutoff = await _native_balance_target(item_id, location_id, until)
    opening = Decimal(str(baseline.closing_qty or 0)) if baseline else Decimal("0")
    effects = (
        await _location_effects(
            db, item_id=item.id, location_key=location.key, target_unit=target_unit, after_date=cutoff, as_of=as_of,
        )
        if target_unit is not None and frozen
        else []
    )
    missing: set[str] = set()
    if target_unit is not None and not frozen:
        effects, current, missing = await _native_location_effects(db, item_id=item.id, location_key=location.key,
            target_unit=target_unit, after_date=cutoff, as_of=as_of, moves=moves)
        opening = current - sum((effect for _move, effect in effects), Decimal(0))
    totals = {
        "receipt": Decimal("0"),
        "return": Decimal("0"),
        "transfer_in": Decimal("0"),
        "usage": Decimal("0"),
        "transfer_out": Decimal("0"),
        "scrap": Decimal("0"),
    }
    running = opening
    minimum = running
    event_rows: list[dict[str, Any]] = []
    for move, effect in effects:
        running += effect
        minimum = min(minimum, running)
        event_type = material_event_type(move.from_location, move.to_location)
        if event_type == "transfer":
            bucket = "transfer_in" if move.to_location == location.key else "transfer_out"
        else:
            bucket = event_type
        totals[bucket] += abs(effect)
        event_rows.append(
            {
                "id": move.id,
                "event_date": move.move_date,
                "event_type": event_type,
                "event_label": EVENT_TYPE_LABELS[event_type],
                "quantity": move.quantity,
                "quantity_unit_id": move.unit_id,
                "effect_quantity": effect,
                "running_balance": running,
                "document_id": move.document_id,
                "source_wechat_message_id": move.source_wechat_message_id,
            }
        )
    return {
        "as_of_date": as_of,
        "item_id": item.id,
        "item_name": item.canonical_name,
        "location_id": location.id,
        "location_key": location.key,
        "location_name": location.display_name,
        "unit_id": target_unit.id if target_unit else None,
        "unit": _unit_label(target_unit) or (baseline.unit if baseline else item.default_unit),
        "baseline_stocktake_id": baseline.id if baseline else None,
        "baseline_period_month": baseline.period_month if baseline else None,
        "baseline_cutoff_date": cutoff,
        "opening_balance": opening,
        **totals,
        "current_balance": running,
        "minimum_balance": minimum,
        "status": (
            "unit_unresolved"
            if target_unit is None
            else "negative"
            if minimum < 0
            else "no_baseline"
            if baseline is None
            else "normal"
        ),
        "event_count": len(event_rows),
        "events": event_rows,
        **({"unit_conversion_missing": "单位换不过去（" + "、".join(sorted(missing)) + "），这几行没算进结存"} if missing else {}),
    }


async def list_material_current_balances(
    db: AsyncSession,
    *,
    location_key: str | None = None,
    q: str | None = None,
    as_of: date | None = None,
    page: int = 1,
    page_size: int = 100,
    baseline_until: date | None = None,
    frozen: bool = False,
) -> dict[str, Any]:
    from backend.modules.master_data.public import master_source, run_standard_read
    from .stock_move_ledger import MaterialLedgerAdapter
    as_of = as_of or material_policy().business_write_now().date()
    baseline_until = min(as_of, baseline_until or as_of)
    pairs: set[tuple[int, int]] = set()
    moves_by_item: dict[str, list[Any]] = {}
    location_ids = {
        str(row["key"]): int(row["id"])
        for _, row in await MaterialLedgerAdapter.active_material_locations()
        if not location_key or str(row["key"]) == location_key
    }
    keys = await run_standard_read(
        db,
        lambda conn: [str(r["id"]) for r in master_source(conn).table("material_items")],
    )
    all_moves = await MaterialLedgerAdapter().load(db, keys, as_of=as_of) if keys else []
    for move in all_moves:
        moves_by_item.setdefault(str(move.item_key), []).append(move)
        for location in (move.from_location, move.to_location):
            if location in location_ids:
                pairs.add((int(move.item_key), int(location_ids[location])))
    rows: list[dict[str, Any]] = []
    needle = str(q or "").strip().casefold()
    unconvertible = {} if frozen else await MaterialLedgerAdapter().unconvertible_materials(db)
    for item_id, location_id in sorted(pairs):
        # 整页一次读好的流水按物料分给每一行，不再每个物料、每个库位各读一遍整套出入库
        row = await get_material_current_balance(
            db, item_id=item_id, location_id=location_id, as_of=as_of, baseline_until=baseline_until, frozen=frozen,
            moves=None if frozen else moves_by_item.get(str(item_id), []),
        )
        if item_id in unconvertible:
            row = {**row, "unit_conversion_missing": unconvertible[item_id]}
        if location_key and row["location_key"] != location_key:
            continue
        if needle and needle not in f"{row['item_name']} {row['location_name']} {row['unit']}".casefold():
            continue
        rows.append(row)
    rows.sort(key=lambda row: (row["location_name"], row["item_name"]))
    total = len(rows)
    start = max(page - 1, 0) * page_size
    return {"items": rows[start : start + page_size], "total": total, "page": page, "page_size": page_size}


# ---------------------------------------------------------------- 写入：经单据内核

async def material_move_masters(db, item_id, unit_id):
    _ = db
    from backend.modules.master_data.public import entity_record

    item = await entity_record(None, "material", item_id) if str(item_id).isdigit() else None
    unit = await entity_record(None, "unit", unit_id) if unit_id is not None else None
    return item, unit


async def material_location_target(db, item, key):
    _ = db
    from .stock_move_ledger import MaterialLedgerAdapter
    places = [row for _, row in await MaterialLedgerAdapter.active_material_locations() if row["key"] == key]
    if len(places) != 1:
        raise MaterialInventoryEventError("material_location_missing_or_inactive")
    _, _, unit, baseline, cutoff = await _native_balance_target(
        item.id, places[0]["id"], material_policy().business_write_now().date())
    return unit, baseline, cutoff


async def check_material_move(
    db: AsyncSession,
    *,
    move_date: Any,
    item_id: Any,
    quantity: Any,
    unit_id: Any,
    from_location: str,
    to_location: str,
    check_balance: bool = True,
) -> None:
    """物料单据一行的写前校验：物料、单位、库位都有效；日期不晚于今天，旧账按最近月盘检查；
    单位能换成盘点单位；``check_balance`` 时按这一笔记上后两头库位余额任何一天都不为负。"""

    if not material_rules.material_inventory_module_is_enabled():
        raise MaterialInventoryEventError("material_inventory_module_disabled")
    if move_date is None:
        raise MaterialInventoryEventError("event_date_missing")
    move_date = move_date if isinstance(move_date, date) else date.fromisoformat(str(move_date))
    operation_day = material_policy().business_write_now().date()
    if move_date > operation_day:
        raise MaterialInventoryEventError("event_date_in_future", risk_code="owner_lifecycle_conflict")
    try:
        material_event_type(from_location, to_location)
    except ValueError as exc:
        raise MaterialInventoryEventError("event_direction_invalid", risk_code="business_direction_conflict") from exc
    if from_location == to_location:
        raise MaterialInventoryEventError("event_direction_invalid", risk_code="business_direction_conflict")
    quantity_value = _decimal(quantity)
    item, source_unit = await material_move_masters(db, item_id, unit_id)
    if item is None or not item.is_active:
        raise MaterialInventoryEventError("material_item_missing_or_inactive")
    if source_unit is None or source_unit.status != "active":
        raise MaterialInventoryEventError("measurement_unit_missing_or_inactive")
    native_opening = MATERIAL in material_policy().shadow_settings().get("native_opening_kinds", ())
    for key in (from_location, to_location):
        if key in MATERIAL_VIRTUAL_LOCATIONS:
            continue
        target_unit, baseline, cutoff = await material_location_target(db, item, key)
        if target_unit is None:
            raise MaterialInventoryEventError("material_unit_unresolved", risk_code="master_data_ambiguous")
        proposed = await convert_material_quantity(db, item.id, quantity_value, source_unit=source_unit, target_unit=target_unit)
        if cutoff is not None and move_date <= cutoff:
            raise MaterialInventoryEventError(
                f"event_date_not_after_stocktake:{key}:{cutoff.isoformat()}", risk_code="owner_lifecycle_conflict",
            )
        if native_opening or not check_balance:
            continue
        from backend.modules.inventory.public.erpnext import InventoryLedger, map_row, warehouse
        from backend.modules.platform.operations.public import LedgerStockShortage
        from .stock_move_ledger import MaterialLedgerAdapter
        ledger = await MaterialLedgerAdapter().ledger(db)
        settings = ledger.settings
        master = await material_policy().inventory_item(db, 'material', str(item.id), unit=target_unit.display_name)
        code = map_row({'kind': 'material', 'item': master}, settings)['item_code']
        try:
            adapter = MaterialLedgerAdapter()
            codes, units = await adapter.item_codes(db, [str(item.id)], ledger)
            rows = await ledger.balances(codes=tuple(codes)) if codes else []
            available = Decimal(0)
            for native in rows:
                if native['warehouse'] == warehouse(settings, 'material', key):
                    amount, _unit = await adapter.material_quantity(db, native['item_code'], native['quantity'], codes, units, ledger, location=key)
                    available += amount or Decimal(0)
            if key == from_location:
                # 校验整笔替换时，先撤回这个来源已经记过的数量，再算这次领用。
                own_moves = await adapter.context_moves(db, item_keys=(str(item.id),))
                _, own_effect, _ = await _native_location_effects(db, item_id=item.id, location_key=key,
                    target_unit=target_unit, after_date=None, as_of=None, moves=own_moves)
                available -= own_effect
            if key == from_location and available < proposed:
                exc = LedgerStockShortage('物料库存不足，等同货品入库后重试')
                import json
                exc.detail = {'inventory_keys': [json.dumps([code, ''])]}
                raise exc
        finally:
            await ledger.close()


async def assert_material_balances(db: AsyncSession, item_ids: set[str], location_keys: set[str]) -> None:
    """记账或作废后复核：受影响的物料 + 实库位余额任何一天都不为负。"""

    from .stock_move_ledger import MaterialLedgerAdapter
    from backend.modules.platform.operations.public import LedgerStockShortage
    from backend.modules.inventory.public.erpnext import warehouse
    adapter = MaterialLedgerAdapter()
    ledger = await adapter.ledger(db)
    try:
        codes, _units = await adapter.item_codes(db, item_ids, ledger)
        rows = await ledger.balances(codes=tuple(codes)) if codes else []
        warehouses = {warehouse(ledger.settings, 'material', key) for key in location_keys if key not in MATERIAL_VIRTUAL_LOCATIONS}
        if any(row['warehouse'] in warehouses and row['quantity'] < 0 for row in rows):
            raise LedgerStockShortage('物料库存不足，等同货品入库后重试')
    finally:
        await ledger.close()


async def release_material_receipt_allocations(
    db: AsyncSession, move_ids: list[int], *, reason: str, actor: str
) -> int:
    """作废物料收货前：有发票或付款挂着的采购认领拒绝；其余确认认领随之撤销（认领行的写入方是采购 Owner）。

    否则旧认领继续占用采购额度，重新登记的有效收货无法再认领（#986）。"""

    # 采购结算依赖库存，静态导入会成环，调用时再取。
    from backend.modules.procurement_settlement.public import (
        procurement_receipt_reversal_blockers,
        reverse_procurement_receipt_allocation,
        receipt_allocations_for_events,
    )

    receipts = sorted(set(map(int, move_ids)))
    count = 0
    for move_id in receipts:
        blockers = await procurement_receipt_reversal_blockers(db, receipt_event_id=move_id)
        if blockers:
            raise MaterialInventoryEventError("trade_reversal_requires_manual_review:" +
                "；".join(dict.fromkeys(item["message"] for item in blockers)))
        allocations = await receipt_allocations_for_events(db, [move_id])
        for allocation in allocations:
            await reverse_procurement_receipt_allocation(
                db,
                procurement_id=int(allocation['procurement_id']),
                allocation_id=int(allocation['allocation_id']),
                reversed_by=str(actor or "system")[:120],
                notes=f"收货作废失效认领：{str(reason).strip()}",
                commit=False,
            )
            count += 1
    return count


async def _material_registration_key(command, message, outbound_returns):
    """Identify a separate registration only when its typed facts locate one original text line."""
    import hashlib
    import re

    key = command.get("observation_key") or command["idempotency_key"]
    conflict = MaterialInventoryEventError("物料来源不能逐行唯一核准，请按原件分笔核对。",
                                           risk_code="formal_relation_ambiguous")
    if len(command.get("source_message_ids") or ()) != 1 or message is None:
        raise conflict
    if message.msg_type != "text" or not message.content:
        return key
    lines = [(index, line.strip()) for index, line in enumerate(message.content.splitlines(), 1) if line.strip()]
    if len(lines) <= 1:
        return key

    from backend.modules.master_data.public import installed_master_data_policy, lookup, master_source, normalize_identity, run_standard_read

    def vocabulary(conn):
        source = master_source(conn)
        active = {row["id"]: row["canonical_name"] for row in source.materials() if row.get("is_active")}
        names = set((name, ident) for ident, name in active.items() if name)
        names.update((row["alias_name"], row["entity_id"]) for row in source.aliases("material", ("confirmed",))
                     if row.get("alias_name") and row.get("entity_id") in active
                     and row.get("source_scope") in ("", None, message.group_name))
        policy = installed_master_data_policy()
        active_units = {row["id"]: row for row in source.units() if row["status"] == "active"}
        entries = [(ident, row["display_name"], row["canonical_code"]) for ident, row in active_units.items()]
        entries.extend((row["entity_id"], row["alias_name"]) for row in source.aliases("unit", ("confirmed",))
                       if row["entity_id"] in active_units and row.get("source_scope") in ("", None, message.group_name))
        units = {word: next(iter(ids)) for word, ids in lookup.name_index(entries).items() if len(ids) == 1}
        directions = lookup.confirmed_alias_map(conn, "material_event_type", source_scope={"purpose": "material_semantic"},
                                               policy=policy)
        # External supplier returns belong to the dispatch Owner, never to an internal material receipt.
        for word, event_type in outbound_returns.items():
            label = normalize_identity(word)
            if directions.get(label) == event_type:
                directions[label] = "return_dispatch"
        return names, units, directions

    names, units, directions = await run_standard_read(None, vocabulary)
    payload = command["payload"]
    requested_unit = units.get(normalize_identity(payload.get("unit")))
    if not requested_unit or payload.get("quantity_unit_id") not in (None, requested_unit) or not payload.get("quantity"):
        raise conflict
    requested = (payload.get("material_item_id"), _decimal(payload["quantity"]), requested_unit)
    unit_pattern = "|".join(re.escape(unit) for unit in units if unit)
    measure = re.compile(rf"\s*([^0-9\s]+)?\s*([0-9]+(?:\.[0-9]+)?)\s*({unit_pattern})", re.IGNORECASE)
    rows = {}
    for index, line in lines:
        # Consume the whole row. An optional direction must itself be registered.
        matches = set()
        for name, ident in names:
            if not line.startswith(name) or not (match := measure.fullmatch(line[len(name):])):
                continue
            direction = directions.get(normalize_identity(match[1])) if match[1] else None
            if match[1] and direction not in (*EVENT_TYPE_LABELS, "return_dispatch"):
                continue
            matches.add((ident, Decimal(match[2]), units[normalize_identity(match[3])], direction))
        if len(matches) != 1:
            raise conflict
        ident, quantity, unit, direction = matches.pop()
        row = (ident, quantity, unit)
        if quantity <= 0 or row in rows:
            raise conflict
        rows[row] = (index, direction)
    # Compare mixed units using the same warehouse balance unit and Item factors as posting.
    from backend.modules.master_data.public import entity_record

    by_material = {}
    for ident, quantity, unit_id in rows:
        by_material.setdefault(ident, []).append((quantity, unit_id))
    location = payload.get("from_location_id") or payload.get("to_location_id")
    for ident, measures in by_material.items():
        if len({unit_id for _, unit_id in measures}) < 2:
            continue
        converted = set()
        try:
            _, _, target, _, _ = await _native_balance_target(ident, location, command["business_date"])
            if target is None:
                raise conflict
            for quantity, unit_id in measures:
                source = await entity_record(None, "unit", unit_id)
                if source is None:
                    raise conflict
                amount = await convert_material_quantity(None, ident, quantity, source_unit=source, target_unit=target)
                if amount in converted:
                    raise conflict
                converted.add(amount)
        except MaterialInventoryEventError:
            raise conflict from None
    if requested not in rows:
        raise conflict
    index, direction = rows[requested]
    if direction and direction != payload.get("event_type"):
        raise conflict
    digest = hashlib.sha256(message.content.encode()).hexdigest()[:24]
    return f"{key}:row:{digest}:{index}"


async def material_registration_context(command, *, defaulted_date, outbound_returns):
    from .stock_move_ledger import MaterialLedgerAdapter

    ids = command.get("source_message_ids") or ()
    message = await message_store.get_message(int(ids[0])) if ids else None
    key = await _material_registration_key(command, message, outbound_returns)
    if not defaulted_date:
        return key, None
    if not message or len(ids) != 1 or not message.wechat_timestamp:
        raise MaterialInventoryEventError("物料登记缺少唯一原消息日期，请核对。", risk_code="formal_relation_ambiguous")
    instant = message.wechat_timestamp
    if instant.tzinfo is not None:
        instant = instant.astimezone(material_policy().business_write_now().tzinfo)
    day = instant.date()
    ledger = await MaterialLedgerAdapter().ledger(None)
    try:
        labels = {f"{MATERIAL_DOCUMENT}:msg:{message.id}:{value}" for value in (key, command["idempotency_key"])}
        rows = await ledger.erp.list("Stock Entry", fields=["posting_date", "docstatus"], filters=[
            ["company", "=", ledger.config.company], ["bizhub_source", "in", sorted(labels)]])
        if len(rows) > 1 or any(row["docstatus"] != 1 or str(row["posting_date"]) != day.isoformat() for row in rows):
            raise MaterialInventoryEventError("原库存凭证与消息日期或状态不一致，请核对。", risk_code="formal_relation_ambiguous")
        return key, date.fromisoformat(str(rows[0]["posting_date"])) if rows else day
    finally:
        await ledger.close()


def material_message_source(message_id: int, source_record_key: str):
    """消息来源的物料单据：一条消息里的每次登记各一张单据。"""

    from backend.kernel.runtime.public import SourceKey

    return SourceKey("msg", f"{int(message_id)}:{str(source_record_key).strip()}")


async def submit_material_move(
    db: AsyncSession,
    *,
    source: Any,
    event_date: date | None,
    event_type: str,
    item_id: int,
    quantity: Any,
    quantity_unit_id: int,
    from_location_id: int | None,
    to_location_id: int | None,
    actor: str,
    source_kind: str = "",
    legacy_record_key: str | None = None,
    notes: str = "",
    master_data_resolution_event_id: int | None = None,
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """登记一笔物料移动：一张物料单据（同来源同内容重放零写入），台账端口落成库存账行。

    ``dry_run`` 只预览。单据内核判要转人工时报错（错误码即审核原因）。"""

    from backend.kernel.runtime.public import DocumentCommand, DocumentKernelError, document_intake

    if not material_rules.material_inventory_module_is_enabled():
        raise MaterialInventoryEventError("material_inventory_module_disabled")
    posting_time = None
    if source.kind == "msg":
        source_message = await message_store.get_message(int(source.ref.split(":", 1)[0]))
        occurred_at = source_message.wechat_timestamp if source_message is not None else None
        if occurred_at is not None:
            if occurred_at.tzinfo is not None:
                occurred_at = occurred_at.astimezone(material_policy().business_write_now().tzinfo)
            event_date = occurred_at.date()
            posting_time = occurred_at.time().isoformat(timespec="seconds")
    cmd = DocumentCommand(
        doc_type=MATERIAL_DOCUMENT,
        source=source,
        payload={
            "event_date": event_date.isoformat() if event_date else None,
            "event_type": str(event_type or "").strip(),
            "item_id": int(item_id),
            "quantity": quantity,
            "quantity_unit_id": int(quantity_unit_id),
            "from_location_id": from_location_id,
            "to_location_id": to_location_id,
            "source_kind": source_kind,
            "legacy_record_key": legacy_record_key,
            "notes": str(notes or ""),
            "master_data_resolution_event_id": master_data_resolution_event_id,
        },
        idempotency_key=f"{MATERIAL_DOCUMENT}:{source.text()}",
        actor=actor,
        reason=str(notes or "").strip(),
        confirmed_correction=bool(confirmed_correction),
    )
    from backend.kernel.runtime.public import is_preview_only
    from .public import apply_inventory_stock_command

    try:
        native = getattr(db, "bind", None) is None
        if native or source.kind == "msg":
            from backend.kernel.runtime.public import LifecyclePreview, document_catalog
            from .erpnext_stock_adapter import stock_replay_result

            owner = document_catalog().spec(cmd.doc_type).owner
            doc = await owner.normalize_candidate(db, cmd.payload, cmd)
            candidate = LifecyclePreview(command=cmd, decision="new", document=doc, planned_moves=tuple(owner.moves(doc)))
            replay = await apply_inventory_stock_command(db, candidate, basis=notes, posting_time=posting_time,
                                                         match_only=True, verify_native_source=True, dry_run=True)
            if replay:
                return {"created": False, "inventory_stock": stock_replay_result(replay),
                        **({"dry_run": True} if dry_run else {})}
        preview = await document_intake(db, cmd, native_ledger=native)
        blocking = sorted(item.code for item in preview.violations if item.mode != "report")
        if blocking:
            raise MaterialInventoryEventError(";".join(blocking))
        result = await apply_inventory_stock_command(
            db, preview, basis=notes, posting_time=posting_time, dry_run=dry_run or is_preview_only(),
            verify_native_source=native or source.kind == "msg")
    except (DocumentKernelError, LedgerBusinessRuleRejected) as exc:
        raise MaterialInventoryEventError(str(exc), risk_code=exc.risk_code) from exc
    return {"created": bool(result["created"]), "inventory_stock": result,
            **({"dry_run": True} if dry_run else {})}


def material_event_payload(move: Any, *, item_names: dict[int, str], location_names: dict[str, str]) -> dict[str, Any]:
    event_type = material_event_type(move.from_location, move.to_location)
    return {
        "id": move.id,
        "event_date": move.move_date,
        "event_type": event_type,
        "event_label": EVENT_TYPE_LABELS[event_type],
        "item_id": int(move.spec),
        "item_name": item_names.get(int(move.spec), ""),
        "quantity": move.quantity,
        "quantity_unit_id": move.unit_id,
        "from_location_key": move.from_location,
        "from_location_name": location_names.get(move.from_location, ""),
        "to_location_key": move.to_location,
        "to_location_name": location_names.get(move.to_location, ""),
        "document_id": move.document_id,
        "source_wechat_message_id": move.source_wechat_message_id,
        "created_at": getattr(move, "created_at", None),
    }


async def list_material_inventory_events(
    db: AsyncSession,
    *,
    item_id: int | None = None,
    location_id: int | None = None,
    event_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    page: int = 1,
    page_size: int = 100,
) -> dict[str, Any]:
    from types import SimpleNamespace
    from backend.modules.master_data.public import master_source, run_standard_read
    from .stock_move_ledger import MaterialLedgerAdapter

    active_places = [row for _, row in await MaterialLedgerAdapter.active_material_locations()]
    location_names = {str(row["key"]): str(row.get("display_name") or row["key"]) for row in active_places}
    target_key = next((str(row["key"]) for row in active_places if int(row["id"]) == int(location_id)), None) if location_id is not None else None
    item_rows = await run_standard_read(db, lambda conn: list(master_source(conn).table("material_items")))
    item_names = {int(row["id"]): str(row.get("canonical_name") or "") for row in item_rows}
    keys = [str(int(item_id))] if item_id is not None else [str(i) for i in item_names]
    moves = await MaterialLedgerAdapter().load(db, keys, as_of=end_date) if keys else []
    rows = []
    for move in moves:
        if move.move_date == date.min:
            continue
        if start_date and move.move_date < start_date:
            continue
        if end_date and move.move_date > end_date:
            continue
        if location_id is not None and (target_key is None or (move.from_location != target_key and move.to_location != target_key)):
            continue
        if event_type and material_event_type(move.from_location, move.to_location) != event_type:
            continue
        rows.append(
            SimpleNamespace(
                id=move.move_id,
                move_date=move.move_date,
                spec=str(move.item_key),
                quantity=move.quantity,
                unit_id=move.refs.get("unit_id"),
                from_location=move.from_location,
                to_location=move.to_location,
                document_id=move.document_id,
                source_wechat_message_id=move.refs.get("source_wechat_message_id"),
                created_at=None,
            )
        )
    rows.sort(key=lambda r: (r.move_date, str(r.id)), reverse=True)
    total = len(rows)
    rows = rows[max(page - 1, 0) * page_size :][:page_size]
    return {
        "items": [material_event_payload(row, item_names=item_names, location_names=location_names) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def parse_current_material_card_key(key: str) -> dict[str, Any] | None:
    if not str(key).startswith("current:"):
        return None
    try:
        payload = json.loads(str(key)[len("current:") :])
        return {
            "item_id": int(payload["item_id"]),
            "location_id": int(payload["location_id"]),
            "as_of": date.fromisoformat(str(payload["as_of"])),
        }
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MaterialInventoryEventError("material_card_ref_invalid") from exc
