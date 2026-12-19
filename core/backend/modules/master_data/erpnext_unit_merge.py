"""全量历史站：单位合并或挪身份（通用主档能力，直接改 ERPNext 原生单位，不经可写副本）。

把一个主档单位（老编号 N 所在的那个原生单位 A）并进另一个原生单位 B：
- ERPNext 自带的改名合并（``rename_doc`` 带合并）把所有用到 A 的货品、换算行、单据都改成 B，A 删掉；
- 自带合并不带 A 自己的编号、老编号子表和叫法（11-27 副本试验：随 A 一起删了），这三样由这里先挂到 B 上：
  - B 没有编号：B 接过 A 的编号（挪身份），A 的老编号行、叫法（含代码、显示名两种）都挂到 B；
  - B 已有编号：B 留自己的编号，A 的编号和老编号行挂进 B 的老主档编号子表（按老编号仍认得到 B），
    A 的叫法挂到 B，B 已有的代码、显示名不让（A 的那两种改记成普通叫法）。
- 一次交给扩展包写口（同一个事务，要么全成要么全不成），预演时只算不存；写后回读 B 核对。
- 重送：A 已经不在、B 已带着这个编号，就认作办过，零动作。
"""

from __future__ import annotations

from typing import Any

from .erpnext_source import UNIT_LABEL_ORIGINS
from .public import MasterDataError

_REF_TABLE = "measurement_units"


def _refuse(message: str) -> MasterDataError:
    return MasterDataError("master_data_unit_merge_refused", message)


async def _uom(erp: Any, name: str) -> dict[str, Any] | None:
    rows = await erp.list("UOM", fields=["name", "uom_name", "enabled", "bizhub_unit_id"],
                          filters=[["name", "=", name]], live=True)
    if not rows:
        return None
    doc = dict(rows[0])
    for field, child, fields in (("bizhub_master_refs", "BizHub Master Ref", ["name", "ref_table", "ref_id"]),
                                 ("bizhub_aliases", "BizHub Alias", ["name", "alias", "normalized_alias", "origin",
                                                                     "confirmed_at"])):
        doc[field] = await erp.list(child, parent="UOM", fields=fields, order_by="idx asc", live=True,
                                    filters=[["parenttype", "=", "UOM"], ["parentfield", "=", field],
                                             ["parent", "=", name]])
    return doc


async def _unit_holder(erp: Any, unit_id: int) -> str | None:
    """老编号 N 现在在哪个原生单位上：编号栏就是 N 的，或者老编号子表里挂着 N 的。"""
    rows = await erp.list("UOM", fields=["name"], filters=[["bizhub_unit_id", "=", int(unit_id)]], live=True)
    if not rows:
        rows = await erp.list("BizHub Master Ref", parent="UOM", fields=["parent"], live=True, filters=[
            ["parenttype", "=", "UOM"], ["parentfield", "=", "bizhub_master_refs"],
            ["ref_table", "=", _REF_TABLE], ["ref_id", "=", int(unit_id)]])
        rows = [{"name": row["parent"]} for row in rows]
    names = sorted({row["name"] for row in rows})
    if len(names) > 1:
        raise _refuse(f"单位 {unit_id} 同时挂在几个原生单位上：{'、'.join(names)}")
    return names[0] if names else None


def plan_unit_merge(source: dict[str, Any], target: dict[str, Any], *, unit_id: int, note: str) -> list[dict[str, Any]]:
    """把原生单位 source 并进 target 要交的原生动作（顺序即执行顺序）。"""
    if source["name"] == target["name"]:
        raise _refuse("单位不能并进它自己")
    source_number = int(source.get("bizhub_unit_id") or 0)
    target_number = int(target.get("bizhub_unit_id") or 0)
    moving = target_number <= 0
    have_refs = {(row["ref_table"], int(row["ref_id"] or 0)) for row in target["bizhub_master_refs"]}
    wanted = [(row["ref_table"], int(row["ref_id"] or 0)) for row in source["bizhub_master_refs"]]
    if source_number > 0:
        wanted.append((_REF_TABLE, source_number))
    refs = [{"ref_table": table, "ref_id": ref_id} for table, ref_id in dict.fromkeys(wanted)
            if ref_id > 0 and (table, ref_id) not in have_refs]
    target_origins = {row.get("origin") for row in target["bizhub_aliases"]}
    have_aliases = {(row.get("normalized_alias"), row.get("origin") or "") for row in target["bizhub_aliases"]}
    aliases: list[dict[str, Any]] = []
    for row in source["bizhub_aliases"]:
        origin = row.get("origin") or ""
        if origin in UNIT_LABEL_ORIGINS and (not moving or origin in target_origins):
            origin = ""   # B 自己的代码、显示名不让，A 的那一种改记普通叫法
        key = (row.get("normalized_alias"), origin)
        if not key[0] or key in have_aliases:
            continue
        have_aliases.add(key)
        aliases.append({"alias": row.get("alias"), "normalized_alias": key[0], "origin": origin,
                        "confirmed_at": row.get("confirmed_at")})
    actions: list[dict[str, Any]] = []
    if refs:
        actions.append({"op": "master_rows", "doctype": "UOM", "name": target["name"], "table": "bizhub_master_refs",
                        "add": refs, "match": ["ref_table", "ref_id"]})
    if aliases:
        actions.append({"op": "master_rows", "doctype": "UOM", "name": target["name"], "table": "bizhub_aliases",
                        "add": aliases, "match": ["normalized_alias", "origin"]})
    actions.append({"op": "master_rename", "doctype": "UOM", "name": source["name"], "new_name": target["name"],
                    "merge": True})
    if moving and source_number > 0:
        actions.append({"op": "set", "doctype": "UOM", "name": target["name"], "values": {"bizhub_unit_id": source_number}})
    actions.append({"op": "comment", "doctype": "UOM", "name": target["name"], "note": (
        f"主档处理（单位合并）：单位 {unit_id}（原生单位 {source['name']}）并进 {target['name']}"
        + ("，编号随之挪过来" if moving else f"，留 {target['name']} 自己的编号 {target_number}") + f"；{note}")})
    return actions


async def merge_unit(erp: Any, *, unit_id: int, target_name: str, note: str, preview: bool) -> dict[str, Any]:
    """把主档单位 ``unit_id`` 所在的原生单位并进原生单位 ``target_name``；返回办了什么。"""
    target_name = str(target_name or "").strip()
    if not target_name:
        raise _refuse("要写明并进哪个原生单位")
    holder = await _unit_holder(erp, unit_id)
    target = await _uom(erp, target_name)
    if target is None:
        raise _refuse(f"原生单位 {target_name} 不存在")
    if holder == target_name:
        return {"status": "already_done", "unit_id": int(unit_id), "target": target_name, "actions": 0}
    if holder is None:
        raise _refuse(f"单位 {unit_id} 在 ERPNext 上找不到")
    source = await _uom(erp, holder)
    actions = plan_unit_merge(source, target, unit_id=int(unit_id), note=note)
    await erp.apply(actions, preview=preview)
    if preview:
        return {"status": "preview", "unit_id": int(unit_id), "source": holder, "target": target_name,
                "actions": len(actions)}
    after = await _uom(erp, target_name)
    expected = int(target.get("bizhub_unit_id") or 0) or int(source.get("bizhub_unit_id") or 0)
    refs = {(row["ref_table"], int(row["ref_id"] or 0)) for row in (after or {}).get("bizhub_master_refs", ())}
    if (after is None or int(after.get("bizhub_unit_id") or 0) != expected or await _uom(erp, holder) is not None
            or (int(unit_id) != expected and (_REF_TABLE, int(unit_id)) not in refs)):
        raise MasterDataError("master_data_erpnext_readback_drift", f"单位合并回读对不上：{unit_id} → {target_name}",
                              committed=True)
    return {"status": "applied", "unit_id": int(unit_id), "source": holder, "target": target_name,
            "actions": len(actions)}


__all__ = ["merge_unit", "plan_unit_merge"]
