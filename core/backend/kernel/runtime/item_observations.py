"""通用带编号物品观测：测量历史 + 放置快照（preview -> apply -> readback）。

本模块只放通用机制，物品类别、单位、位置名、在册编号和在用位置全部来自接入方配置
（``ItemKind`` + ``ItemRegistry``），不出现任何公司字面值。

- 一次导入 = 某个来源（如某次月盘点）对一类物品的一张完整观测：
  ``item_observation_batches`` 一行；同一来源同一类只能一行，重复同内容零写入，内容不同拒绝。
- 测量（``item_measurements``）：某件有编号物品这次测得的值（如克重），只追加不覆盖；
  不改任何账上数量或重量，账怎么用由接入方自己决定。
- 放置（``item_placements``）：这次观测时每个位置（设备、库位）放的是哪件物品，或“有物品但
  未记编号”“位置空”；本类在册但没出现在任何位置的件按“备用”记入这次快照（可配置）。
  “当前”取观测日期最新的一次，旧快照保留成历史。
- 校验（不过就整批拒绝、零写入）：编号必须在册（按观测日期）、位置必须在用、一件物品在一次
  快照里最多出现一处、一个位置最多放 ``max_items_per_location`` 件。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now

from backend.kernel.runtime.quantity_parser import canonical_decimal_text, finite_decimal

ITEM_OBSERVATION_TABLES = ("item_observation_batches", "item_measurements", "item_placements")
OCCUPANCY_CODED = "coded"
OCCUPANCY_UNCODED = "uncoded"
OCCUPANCY_EMPTY = "empty"
OCCUPANCY_LABELS = {OCCUPANCY_CODED: "有编号", OCCUPANCY_UNCODED: "在用，未记编号", OCCUPANCY_EMPTY: "空（未使用）"}
UNREGISTERED_LABEL = "未登记"
SPARE_LABEL = "备用"
STATUS_LEFT = "left"  # 快照之后离开登记，现在仍不在册
LEFT_LABEL = "已不在册，待下次盘点更新"
STATUS_RETURNED = "returned"  # 快照之后离开过、现在又回到登记（新一轮）
RETURNED_LABEL = "快照后离开过，待下次盘点更新"
_STALE_LABELS = {STATUS_LEFT: LEFT_LABEL, STATUS_RETURNED: RETURNED_LABEL}
SPARE_NOTE_UNLISTED = "本次未列出，按不在任何位置记备用"


@dataclass(frozen=True)
class LocationEligibility:
    """Owner 对指定日期位置资格的核验结果；未核实不可当成在用或停用。"""

    locations: frozenset[str] = frozenset()
    eligibility: str = "verified"
    reason: str | None = None


class ItemRegistry(Protocol):
    """接入方回答：哪些编号在册、哪些位置在用、编号和位置怎么归一。"""

    async def item_codes(self, db: Any, *, kind: "ItemKind", as_of: date) -> Mapping[str, Mapping[str, Any]]:
        """某日收盘时在册的编号 -> 说明（可带 ``baseline_value`` 账上值、``since`` 本轮在册起始日）。"""

    async def active_locations(self, db: Any, *, kind: "ItemKind", as_of: date) -> LocationEligibility:
        """观测日期收盘时在用的位置编号（已归一）及 Owner 资格核验状态。"""

    def normalize_code(self, value: Any) -> str | None: ...

    def normalize_location(self, value: Any) -> str | None: ...


@dataclass(frozen=True)
class ItemKind:
    kind_id: str
    label: str
    unit: str
    location_label: str
    registry: Any
    location_format: str = "{ref}"  # 位置显示格式，如“{ref} 号设备”
    max_items_per_location: int = 1
    max_value: Decimal | None = None
    unlisted_as_spare: bool = True

    def __post_init__(self) -> None:
        if not self.kind_id or not self.label or not self.unit or self.max_items_per_location < 1:
            raise ValueError("item kind needs an id, label, unit and a positive location capacity")


@dataclass(frozen=True)
class ObservationRow:
    """一行观测：item_code 为空时 occupancy 必须是 uncoded/empty；location 为空表示备用。"""

    item_code: str | None = None
    value: str | None = None
    location: str | None = None
    occupancy: str = OCCUPANCY_CODED
    placed_on: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class ObservationBatch:
    kind: str
    source_key: str
    observed_on: str
    source_label: str
    rows: tuple[ObservationRow, ...] = field(default_factory=tuple)
    notes: str | None = None
    records_placements: bool = True  # False：只记测量，不形成放置快照（如称重日与装炉表日期不同）

    def digest(self) -> str:
        payload = json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _day(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _text(value: Decimal | Any) -> str:
    return canonical_decimal_text(Decimal(str(value)), signed_zero=True)


class ItemObservations:
    """一个 Host 的全部物品类别：导入、回读和读点都经这里。"""

    def __init__(self, kinds: Iterable[ItemKind], *, business_timezone: str | None = None):
        self._timezone = business_timezone
        ordered = tuple(kinds)
        by_id = {kind.kind_id: kind for kind in ordered}
        if len(by_id) != len(ordered):
            raise ValueError("duplicate item kind")
        self._kinds = MappingProxyType(by_id)

    def business_today(self) -> date:
        name = self._timezone
        if name is None:
            from backend.config import settings

            name = settings.business_timezone
        return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(name)).date()

    @property
    def kinds(self) -> Mapping[str, ItemKind]:
        return self._kinds

    def kind(self, kind_id: Any) -> ItemKind:
        kind = self._kinds.get(str(kind_id or "").strip())
        if kind is None:
            raise ValueError(f"不支持的物品类别：{kind_id or '空'}")
        return kind

    # -- 导入 --------------------------------------------------------------

    async def _existing(self, db: AsyncSession, batch: ObservationBatch) -> Any | None:
        _ = (db, batch)
        return None

    async def preview(self, db: AsyncSession, batch: ObservationBatch) -> dict[str, Any]:
        """只读核对一批观测：返回将写入的测量/放置/备用件数，或逐条拒绝原因。"""

        digest = batch.digest()
        errors: list[dict[str, Any]] = []
        kind = self._kinds.get(batch.kind)
        observed_on = _day(batch.observed_on)
        if kind is None:
            errors.append({"code": "kind_unsupported", "detail": batch.kind})
        if not str(batch.source_key or "").strip() or not str(batch.source_label or "").strip():
            errors.append({"code": "source_missing"})
        if observed_on is None:
            errors.append({"code": "observed_on_invalid", "detail": batch.observed_on})
        elif observed_on > self.business_today():
            errors.append({"code": "observed_on_in_future", "detail": batch.observed_on})
        if errors:
            return {"status": "blocked", "digest": digest, "errors": errors}

        existing = await self._existing(db, batch)
        if existing is not None:
            if existing.content_digest == digest:
                return {"status": "duplicate", "digest": digest, "batch_id": existing.id, "writes": 0, "errors": []}
            return {"status": "blocked", "digest": digest, "errors": [
                {"code": "source_conflict", "detail": f"{batch.source_key} 已按不同内容导入（{existing.content_digest[:12]}），不覆盖"}]}

        registry = kind.registry
        registered = {code: dict(info) for code, info in (await registry.item_codes(db, kind=kind, as_of=observed_on)).items()}
        active: frozenset[str] = frozenset()
        if batch.records_placements:
            eligibility = await registry.active_locations(db, kind=kind, as_of=observed_on)
            if eligibility.eligibility != "verified":
                return {"status": "blocked", "digest": digest, "errors": [{
                    "code": "location_eligibility_unverified", "eligibility": eligibility.eligibility,
                    "reason": eligibility.reason, "requires_manual_review": True,
                    "detail": f"{observed_on} 的{kind.location_label}在用资格未核实，请人工补齐该日资格依据后再导入放置快照",
                }]}
            active = eligibility.locations
        seen_codes: dict[str, int] = {}
        location_load: dict[str, list[int]] = {}
        location_occupancies: dict[str, set[str]] = {}
        measurements: list[dict[str, Any]] = []
        placements: list[dict[str, Any]] = []
        for index, row in enumerate(batch.rows, start=1):
            code = registry.normalize_code(row.item_code)
            location = registry.normalize_location(row.location) if row.location not in (None, "") else None
            where = {"row": index, "item_code": code, "location": location}
            occupancy = OCCUPANCY_CODED if code is not None else row.occupancy
            if code is None and occupancy not in (OCCUPANCY_UNCODED, OCCUPANCY_EMPTY):
                errors.append({**where, "code": "item_code_missing"})
                continue
            if code is not None and row.occupancy != OCCUPANCY_CODED:
                errors.append({**where, "code": "occupancy_conflict", "detail": row.occupancy})
                continue
            if not batch.records_placements and (row.location not in (None, "") or code is None):
                errors.append({**where, "code": "placement_not_recorded", "detail": "本批只记测量"})
                continue
            if row.location not in (None, "") and location is None:
                errors.append({**where, "code": "location_invalid", "detail": row.location})
                continue
            if location is None and code is None:
                errors.append({**where, "code": "spare_without_code"})
                continue
            if code is not None:
                if code in seen_codes:
                    errors.append({**where, "code": "item_duplicated", "detail": f"与第 {seen_codes[code]} 行重复"})
                    continue
                seen_codes[code] = index
                if code not in registered:
                    errors.append({**where, "code": "item_not_registered", "detail": f"{observed_on} 收盘时不在册"})
            if location is not None:
                load = location_load.setdefault(location, [])
                load.append(index)
                occupancies = location_occupancies.setdefault(location, set())
                occupancies.add(occupancy)
                if OCCUPANCY_EMPTY in occupancies and len(occupancies) > 1:
                    errors.append({**where, "code": "location_occupancy_conflict"})
                if len(load) > kind.max_items_per_location:
                    errors.append({**where, "code": "location_over_capacity",
                                   "detail": f"同一{kind.location_label}最多 {kind.max_items_per_location} 件，已见第 {load[0]} 行"})
                if location not in active:
                    errors.append({**where, "code": "location_not_active"})
            placed_on = _day(row.placed_on)
            if row.placed_on not in (None, "") and placed_on is None:
                errors.append({**where, "code": "placed_on_invalid", "detail": row.placed_on})
            elif placed_on is not None and placed_on > observed_on:
                errors.append({**where, "code": "placed_on_after_observed_on", "detail": row.placed_on})
            if row.value not in (None, ""):
                value = finite_decimal(row.value)
                if code is None:
                    errors.append({**where, "code": "value_without_code"})
                elif value is None or not value.is_finite() or value <= 0 or (kind.max_value is not None and value > kind.max_value):
                    errors.append({**where, "code": "value_invalid", "detail": row.value})
                else:
                    measurements.append({"item_code": code, "value": value, "unit": kind.unit, "notes": row.notes})
            if batch.records_placements:
                placements.append({"status": "placed" if location is not None else "spare", "location_ref": location,
                                   "occupancy": occupancy, "item_code": code, "placed_on": placed_on, "notes": row.notes})
        unlisted = sorted(set(registered) - set(seen_codes)) if kind.unlisted_as_spare and batch.records_placements else []
        placements.extend({"status": "spare", "location_ref": None, "occupancy": OCCUPANCY_CODED, "item_code": code,
                           "placed_on": None, "notes": SPARE_NOTE_UNLISTED} for code in unlisted)
        placed = [row for row in placements if row["status"] == "placed"]
        summary = {
            "kind": kind.kind_id, "observed_on": observed_on.isoformat(), "source_key": batch.source_key,
            "source_label": batch.source_label, "registered_count": len(registered),
            "measurement_count": len(measurements), "placement_count": len(placements),
            "placed_count": len(placed),
            "placed_coded_count": sum(1 for row in placed if row["occupancy"] == OCCUPANCY_CODED),
            "placed_uncoded": sorted(row["location_ref"] for row in placed if row["occupancy"] == OCCUPANCY_UNCODED),
            "placed_empty": sorted(row["location_ref"] for row in placed if row["occupancy"] == OCCUPANCY_EMPTY),
            "spare_count": len(placements) - len(placed),
            "unlisted_registered_as_spare": unlisted,
        }
        return {"status": "blocked" if errors else "ready", "digest": digest, "errors": errors, "summary": summary,
                "_measurements": measurements, "_placements": placements}

    async def apply(self, db: AsyncSession, batch: ObservationBatch, *, actor: str) -> dict[str, Any]:
        """旧 SQLite 物品观测表已封存停用，不再写入旧观测表。"""
        _ = (db, actor)
        return {
            "status": "blocked",
            "digest": batch.digest(),
            "applied": False,
            "errors": [{"code": "legacy_item_observations_retired", "detail": "旧 SQLite 物品观测表已封存停用"}],
        }

    async def readback(self, db: AsyncSession, *, kind: str, source_key: str) -> dict[str, Any]:
        _ = db
        return {"applied": False, "kind": kind, "source_key": source_key}

    # -- 读点 --------------------------------------------------------------

    async def _current_batch(self, db: AsyncSession, kind: str) -> Any | None:
        """旧 SQLite 观测快照已封存，返回 None。"""
        _ = (db, kind)
        return None

    async def _latest_measurement(self, db: AsyncSession, kind: str, code: str) -> dict[str, Any] | None:
        _ = (db, kind, code)
        return None

    async def _registered_now(self, db: AsyncSession, kind: ItemKind) -> Mapping[str, Mapping[str, Any]]:
        return await kind.registry.item_codes(db, kind=kind, as_of=self.business_today())

    @staticmethod
    def _stale_status(registered_now: Mapping[str, Mapping[str, Any]], code: str, observed_on: date) -> str | None:
        """快照里的位置是否作废：现在不在册为 left；本轮在册起始（since）晚于快照日期为 returned；仍有效为 None。"""
        info = registered_now.get(code)
        if info is None:
            return STATUS_LEFT
        since = _day(info.get("since"))
        return STATUS_RETURNED if since is not None and since > observed_on else None

    async def location_items(self, db: AsyncSession, location: Any, *, kinds: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """某个位置在各类别当前快照里放的全部物品（旧 SQLite 观测表已封存，返回未登记占位）。"""
        _ = (db, location)
        result = []
        for kind_id in (tuple(kinds) if kinds is not None else tuple(self._kinds)):
            kind = self.kind(kind_id)
            result.append({
                "kind": kind.kind_id,
                "kind_label": kind.label,
                "status": "unregistered",
                "status_label": UNREGISTERED_LABEL,
                "item_code": None,
            })
        return result

    async def item_history(self, db: AsyncSession, *, kind: str, item_code: Any) -> dict[str, Any]:
        """单件物品的测量历史（旧 SQLite 观测表已封存，返回空历史）。"""
        _ = db
        spec = self.kind(kind)
        code = spec.registry.normalize_code(item_code)
        return {"kind": spec.kind_id, "item_code": code, "measurements": [], "current_location": None}


__all__ = [
    "ITEM_OBSERVATION_TABLES",
    "ItemKind",
    "ItemObservations",
    "ItemRegistry",
    "OCCUPANCY_CODED",
    "OCCUPANCY_EMPTY",
    "OCCUPANCY_LABELS",
    "OCCUPANCY_UNCODED",
    "ObservationBatch",
    "ObservationRow",
]
