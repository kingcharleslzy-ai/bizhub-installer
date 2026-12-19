"""模块登记提供默认值；私有 Note 保存更正值和迁移前的行号。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from decimal import Decimal
from typing import Any, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.profile_registry import RuntimeRegistryError
from backend.kernel.runtime.public import is_preview_only
from backend.timeutils import utc_now

from .owner_threshold_service import (
    _module_owner_threshold_defaults,
    installed_source_modules,
    load_owner_thresholds,
    owner_threshold,
    threshold_note,
)


PACK_VERSION = "owner_threshold.v1"

CONFLICT_DUPLICATE_KEY = "duplicate_key"
CONFLICT_UNIT_MISSING = "unit_missing"
CONFLICT_SOURCE_MODULE_UNAVAILABLE = "owner_threshold_source_module_unavailable"


@dataclass(frozen=True, slots=True)
class OwnerThresholdDecision:
    """One reviewed ``module_id``/``key``/``value``/``unit`` row of the pack."""

    module_id: str
    key: str
    value: Decimal
    unit: str
    source: str

    def as_columns(self) -> dict[str, Any]:
        return {
            "module_id": self.module_id,
            "key": self.key,
            "value": self.value,
            "unit": self.unit,
            "effective_from": None,
        }


@dataclass(frozen=True, slots=True)
class OwnerThresholdPack:
    """One exact reviewed owner-threshold decision pack."""

    pack_version: str
    reviewer: str
    decisions: tuple[OwnerThresholdDecision, ...]
    conflicts: tuple[Mapping[str, Any], ...]

    def decision_by_identity(self) -> dict[tuple[str, str], OwnerThresholdDecision]:
        return {(item.module_id, item.key): item for item in self.decisions}


def _decision(module_id: str, key: str, value: Any, unit: str, source: str) -> OwnerThresholdDecision:
    return OwnerThresholdDecision(
        module_id=module_id,
        key=key,
        value=Decimal(str(value)),
        unit=unit,
        source=source,
    )


def _source_decisions() -> tuple[tuple[OwnerThresholdDecision, ...], tuple[dict[str, Any], ...]]:
    """Resolve every contributing module's own defaults through its read capability.

    The shared ``_module_owner_threshold_defaults`` resolver (the same one
    ``owner_threshold()`` reads through) resolves each module by capability at
    call time, so a changed registered default is reflected in what this pack
    would seed. A contributor whose defaults cannot be resolved becomes a
    conflict instead of a silently incomplete pack.
    """

    decisions: list[OwnerThresholdDecision] = []
    conflicts: list[dict[str, Any]] = []
    for module_id in installed_source_modules():
        try:
            defaults = _module_owner_threshold_defaults(module_id)
        except RuntimeRegistryError as exc:
            conflicts.append(
                {
                    "kind": CONFLICT_SOURCE_MODULE_UNAVAILABLE,
                    "module_id": module_id,
                    "detail": str(exc),
                }
            )
            continue
        for key, spec in defaults.items():
            decisions.append(
                _decision(
                    module_id,
                    key,
                    spec["value"],
                    str(spec.get("unit") or ""),
                    str(spec.get("source") or ""),
                )
            )
    return tuple(decisions), tuple(conflicts)


def _validate_pack(pack: OwnerThresholdPack) -> None:
    if pack.pack_version != PACK_VERSION:
        raise ValueError(f"unsupported owner threshold pack version: {pack.pack_version}")
    if not str(pack.reviewer or "").strip():
        raise ValueError("owner threshold pack has no reviewer")
    if not pack.decisions and not pack.conflicts:
        raise ValueError("owner threshold pack has no decisions and no conflicts to explain why")
    for item in pack.decisions:
        if not item.module_id or not item.key:
            raise ValueError("owner threshold decision is missing module_id/key")


async def derive_owner_threshold_pack(db: AsyncSession | None = None, *, reviewer: str) -> OwnerThresholdPack:
    """Build the pack from the reviewed constants, at call time."""

    decisions, conflicts_list = _source_decisions()

    conflicts: list[dict[str, Any]] = list(conflicts_list)
    seen: set[tuple[str, str]] = set()
    for item in decisions:
        identity = (item.module_id, item.key)
        if identity in seen:
            conflicts.append(
                {"kind": CONFLICT_DUPLICATE_KEY, "module_id": item.module_id, "key": item.key}
            )
            continue
        seen.add(identity)
        if not item.unit:
            conflicts.append(
                {"kind": CONFLICT_UNIT_MISSING, "module_id": item.module_id, "key": item.key}
            )

    pack = OwnerThresholdPack(
        pack_version=PACK_VERSION,
        reviewer=str(reviewer).strip(),
        decisions=tuple(decisions),
        conflicts=tuple(conflicts),
    )
    _validate_pack(pack)
    return pack


def _registered():
    decisions, conflicts = _source_decisions()
    if conflicts:
        raise ValueError(f"阈值登记不完整：{conflicts}")
    return {f"{item.module_id}/{item.key}": item for item in decisions}


def _rows(state, registry):
    rows = {}
    ids = set()
    for ref, item in registry.items():
        meta = state.get("legacy_rows", {}).get(ref, {})
        # New registrations have stable row links outside the legacy integer range.
        row_id = meta.get("id", (1 << 48) + int.from_bytes(sha256(ref.encode()).digest()[:6], "big"))
        if row_id in ids:
            raise ValueError("阈值配置行号重复")
        ids.add(row_id)
        edit = state.get("last_edits", {}).get(ref, {})
        rows[ref] = {
            **item.as_columns(), **meta, "id": row_id,
            "updated_at": edit.get("at", meta.get("updated_at")),
            "value": Decimal(state.get("overrides", {}).get(ref, str(item.value))),
        }
    return rows


def _resolve(rows, row_id):
    ref = str(row_id)
    if ref in rows:
        return ref
    return next((key for key, row in rows.items() if str(row["id"]) == ref), None)


async def preview_owner_threshold_pack(db: AsyncSession | None = None, pack: OwnerThresholdPack | None = None) -> dict[str, Any]:
    if pack is None:
        raise TypeError("pack is required")
    _validate_pack(pack)
    decisions, source_conflicts = _source_decisions()
    registry = {f"{item.module_id}/{item.key}": item for item in decisions}
    rows = _rows(await threshold_note(), registry)
    diff = []
    conflicts = list(pack.conflicts)
    conflicts.extend(error for error in source_conflicts if error not in conflicts)
    for item in pack.decision_by_identity().values():
        ref = f"{item.module_id}/{item.key}"
        if ref not in rows:
            conflicts.append({"kind": "unregistered_key", "key": ref})
            continue
        row = rows[ref]
        values = {"value": str(row["value"]), "unit": row["unit"]}
        diff.append({"module_id": item.module_id, "key": item.key, "action": "kept",
                     "before": values, "after": values})
    return {"pack_version": pack.pack_version, "reviewer": pack.reviewer,
            "status": "blocked" if conflicts else "ready", "diff": diff, "conflicts": conflicts,
            "counts": {"total": len(pack.decisions), "insert": 0, "kept": len(diff), "conflicts": len(conflicts)}}


async def apply_owner_threshold_pack(db: AsyncSession | None = None, pack: OwnerThresholdPack | None = None, *, confirmed: bool = False):
    preview = await preview_owner_threshold_pack(db, pack)
    if not confirmed or preview["status"] != "ready":
        error = "owner_threshold_pack_blocked" if confirmed else "owner_threshold_pack_not_confirmed"
        return {**preview, "applied": False, "error": error}
    return {**preview, "applied": True, "written": 0, "inserted": 0,
            "readback": await readback_owner_thresholds(db)}


async def readback_owner_thresholds(db: AsyncSession | None = None) -> dict[str, Any]:
    rows = _rows(await threshold_note(), _registered())
    by_module = {}
    for ref in sorted(rows):
        row = rows[ref]
        by_module.setdefault(row["module_id"], []).append({
            "id": row["id"], "key": row["key"], "unit": row["unit"], "value": str(row["value"]),
            "effective_from": None})
    return {"threshold_rows": len(rows), "by_module_id": by_module}


def _threshold_digest(state):
    import json
    return sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class _ThresholdRows:
    table = "owner_threshold"
    header_model = "OwnerThreshold"
    external_ledger = True

    async def __call__(self, db, row_id, *, fresh=False):
        state = await threshold_note()
        rows = _rows(state, _registered())
        row = rows.get(_resolve(rows, row_id))
        return {**row, "content_digest": _threshold_digest(state)} if row else None


async def _edit_threshold(db, row_id, patch, *, reason, actor, expected_digest=""):
    from backend.modules.platform.evidence.public import BusinessEditError

    if set(patch) != {"value"}:
        raise BusinessEditError("阈值配置只能改数值")
    value = Decimal(str(patch["value"]))
    if not value.is_finite():
        raise BusinessEditError("阈值必须是有限数")
    registry = _registered()
    original = None

    def edit(state):
        nonlocal original
        # 原生保存发生冲突后每次重读仍比较本人预览时看到的摘要。
        if not is_preview_only() and expected_digest != _threshold_digest(state):
            raise BusinessEditError("阈值已变化，请重新预览", code="stale_config")
        rows = _rows(state, registry)
        ref = _resolve(rows, row_id)
        if ref is None:
            raise BusinessEditError("阈值配置不存在")
        row = rows[ref]
        if original is not None and row["value"] not in (original, value):
            raise BusinessEditError("阈值已被其他人修改，请重新预览")
        original = row["value"]
        if row["unit"] == "yyyymmdd":
            try:
                if value != value.to_integral_value() or not 10000101 <= value <= 99991231:
                    raise ValueError(value)
                date(int(value) // 10000, int(value) // 100 % 100, int(value) % 100)
            except ValueError:
                raise BusinessEditError("日期要写成 8 位年月日，如 20260626") from None
        if row["value"] == value:
            return
        overrides = state.setdefault("overrides", {})
        if value == registry[ref].value:
            overrides.pop(ref, None)
        else:
            overrides[ref] = str(value)
        state.setdefault("last_edits", {})[ref] = {"before": str(row["value"]), "after": str(value),
            "actor": actor, "reason": reason, "at": utc_now().isoformat()}

    await threshold_note(edit)
    if not is_preview_only():
        await load_owner_thresholds(None)


def owner_threshold_edit_dataset():
    """统一更正入口里的“阈值配置”数据集（只许改数值）。"""

    from backend.modules.platform.evidence.public import DatasetSpec

    return DatasetSpec(
        key="owner_thresholds",
        rows=_ThresholdRows(),
        ref_rows=True,
        row_prefix="threshold",
        allowed_fields=frozenset({"value"}),
        field_kinds={"value": "number"},
        risk_label="改容差、截止日这类配置，相关核对和提醒按新值算。",
        label_zh="阈值配置",
        field_labels_zh={"value": "数值", "key": "名称", "unit": "单位", "note": "说明"},
        owner_edit=_edit_threshold,
        requires_content_digest=True,
        agent_hint="单位是 yyyymmdd 的是日期，写 8 位年月日",
        write_permissions=("operations.write",),
    )


__all__ = [
    "CONFLICT_DUPLICATE_KEY",
    "CONFLICT_UNIT_MISSING",
    "PACK_VERSION",
    "OwnerThresholdDecision",
    "OwnerThresholdPack",
    "apply_owner_threshold_pack",
    "derive_owner_threshold_pack",
    "load_owner_thresholds",
    "owner_threshold_edit_dataset",
    "preview_owner_threshold_pack",
    "readback_owner_thresholds",
]
