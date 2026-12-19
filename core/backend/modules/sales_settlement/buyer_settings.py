"""客户上的结算设置写进 ERPNext 客户栏（客户栏合一，停掉两本账·销售的钱第 3 步，T9 任务书第 4 条）。

- 栏位是扩展包给客户加的自定义栏（``bizhub_`` 开头，如“现结（出货当单收款）”``bizhub_cash_settlement``）；
  哪家开哪个、为什么由企业参数 ``SalesSettlementPolicy.customer_settings`` 写明，通用代码只照写，不判断。
- 决定包：预览（在 ERPNext 里真走一遍再整体回滚）→ 执行（一次请求，全成或全不成）→ 回读（每家每栏是不是参数里的值）。
  已是目标值的零写入。只改参数里列的客户和栏，别的客户、别的栏不动。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

CUSTOMER_SETTINGS_PACK_VERSION = "sales_customer_settings.v1"


def _rows() -> tuple[Mapping[str, Any], ...]:
    from .policy import settlement_policy

    return tuple(settlement_policy().customer_settings or ())


@dataclass(frozen=True)
class CustomerSettingsPack:
    reviewer: str
    rows: tuple[Mapping[str, Any], ...]


async def derive_customer_settings_pack(*, reviewer: str) -> CustomerSettingsPack:
    if not str(reviewer or "").strip():
        raise ValueError("reviewer required")
    return CustomerSettingsPack(str(reviewer).strip(), _rows())


async def _plan(ledger: Any, pack: CustomerSettingsPack) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []
    plan = []
    for row in pack.rows:
        customer, values = str(row["customer"]), dict(row["values"])
        if not await ledger.erp.list("Customer", fields=["name"], filters=[["name", "=", customer]]):
            errors.append(f"customer_missing:{customer}")
            continue
        doc = await ledger.erp.get("Customer", customer)
        for field, value in values.items():
            if not field.startswith("bizhub_") or field not in doc:
                errors.append(f"field_missing:{field}")
                continue
            plan.append({"customer": customer, "field": field, "current": doc.get(field), "wanted": value,
                         "basis": str(row.get("basis") or ""), "action": "unchanged" if doc.get(field) == value else "set"})
    return plan, errors


def _actions(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    values: dict[str, dict[str, Any]] = {}
    for entry in plan:
        if entry["action"] == "set":
            values.setdefault(entry["customer"], {})[entry["field"]] = entry["wanted"]
    return [{"op": "set", "doctype": "Customer", "name": customer, "values": changes} for customer, changes in values.items()]


def _view(plan: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
    return {"status": "blocked" if errors else "ready", "errors": errors, "pack_version": CUSTOMER_SETTINGS_PACK_VERSION,
            "rows": plan, "to_write": sum(entry["action"] == "set" for entry in plan)}


async def preview_customer_settings_pack(pack: CustomerSettingsPack) -> dict[str, Any]:
    """只算不存：逐家逐栏现在是什么 → 改成什么；要写的在 ERPNext 里真走一遍再整体回滚。"""

    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        plan, errors = await _plan(ledger, pack)
        actions = _actions(plan)
        if actions and not errors:
            await ledger.erp.apply(actions, preview=True)
    finally:
        await ledger.close()
    return _view(plan, errors)


async def apply_customer_settings_pack(pack: CustomerSettingsPack, *, confirmed: bool = False) -> dict[str, Any]:
    if not confirmed:
        return {"applied": False, "error": "customer_settings_pack_confirmation_required"}
    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        plan, errors = await _plan(ledger, pack)
        if errors:
            return {**_view(plan, errors), "applied": False}
        actions = _actions(plan)
        result = await ledger.erp.apply(actions, preview=False) if actions else {"status": "already_done"}
    finally:
        await ledger.close()
    return {"applied": True, "status": result.get("status"), "written": len(actions),
            "readback": await readback_customer_settings()}


async def readback_customer_settings() -> dict[str, Any]:
    """回读：参数里每家每栏在 ERPNext 客户上都是参数里的值。"""

    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        plan, errors = await _plan(ledger, CustomerSettingsPack("readback", _rows()))
    finally:
        await ledger.close()
    problems = errors + [f"{entry['customer']} {entry['field']}：现在 {entry['current']}，应为 {entry['wanted']}"
                         for entry in plan if entry["action"] != "unchanged"]
    return {**_view(plan, errors), "problems": problems, "ok": not problems}


__all__ = ["CUSTOMER_SETTINGS_PACK_VERSION", "CustomerSettingsPack", "derive_customer_settings_pack",
           "preview_customer_settings_pack", "apply_customer_settings_pack", "readback_customer_settings"]
