"""老账按先后挂（所有者 11-19：钱以每家总数为准，看不出对应就按先后自动挂，指所有往来方、不只新来的钱）。

现在账本里没挂完的收款、付款，没分完的销项、进项增值税发票，用读单同一条按先后挂的入口补一遍：扩展包执行器的
``allocate_by_date`` 动作（收付款走 ERPNext 自带付款对账的“分配”，税票走扩展包按记账日期分的那段），每一笔记时间线
“按先后自动挂，依据所有者 11-19 定：单号 金额；…”。老系统已有的挂接不动，只挂还没挂的部分。

不挂、只列出来：
- 供应方勾了“这家付款先挂着，不按先后挂，也不提醒”的（由所有者勾选）；包不替他勾；
- 付款日在账本冻结日及以前的收付款：预收预付单独记账，挂接会在冻结期记总账，不绕过冻结（总管 11-19）。
  这类在时间线记一句为什么不挂（原生评论，不改单据）；
- 红字、作废、红冲过的票；企业参数起算日以前的老票（老数据不强求对上）。
一家往来方一份（一次请求、全成或全不成），预览也按家一次请求算（同一家的几笔按先后接着挂）。执行逐家核应收、应付余额
挂前挂后一分不差；再预览没有要写的。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

PACK_VERSION = "allocation_backlog_by_date.v1"
NOTE = "按先后自动挂，依据所有者 11-19 定"
_CENT = Decimal("0.01")
_PAYMENT_KINDS = {("Receive", "Customer"), ("Pay", "Supplier")}


def _ledger():
    from .erpnext_client import ErpClient

    return ErpClient.from_settings()


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(_CENT)


@dataclass(frozen=True)
class Group:
    """一家往来方这一份：``kind`` 是 payment（收付款）或 vat（税票）；``key`` 是往来方（税票没填往来方的用票面名称）。"""

    kind: str
    party_type: str
    key: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class AllocationBacklogPack:
    reviewer: str
    groups: tuple[Group, ...]
    since: date | None = None


async def _payments(erp: Any) -> list[dict[str, Any]]:
    rows = await erp.list("Payment Entry", fields=["name", "company", "payment_type", "party_type", "party", "posting_date",
                                                   "unallocated_amount"],
                          filters=[["docstatus", "=", 1], ["unallocated_amount", ">", 0.005]])
    return sorted((row for row in rows if (row["payment_type"], row["party_type"]) in _PAYMENT_KINDS),
                  key=lambda row: (str(row["posting_date"]), row["name"]))


async def _vats(erp: Any) -> list[dict[str, Any]]:
    rows = await erp.list("VAT Invoice", fields=["name", "direction", "party", "party_name", "posting_date",
                                                 "unallocated_amount", "invoice_status"],
                          filters=[["docstatus", "=", 1]])
    return sorted((row for row in rows if abs(_money(row.get("unallocated_amount"))) >= _CENT),
                  key=lambda row: (str(row["posting_date"]), row["name"]))


def _vat_party_type(row: dict[str, Any]) -> str:
    return "Customer" if row.get("direction") == "销项" else "Supplier"


async def derive_allocation_backlog_pack(db: Any, *, reviewer: str, since: date | None = None) -> AllocationBacklogPack:
    if not str(reviewer or "").strip():
        raise ValueError("reviewer_required")
    erp = _ledger()
    try:
        payments, vats = await _payments(erp), await _vats(erp)
    finally:
        await erp.close()
    groups: dict[tuple[str, str, str], list[str]] = {}
    for row in payments:
        groups.setdefault(("payment", row["party_type"], row["party"]), []).append(row["name"])
    for row in vats:
        key = ("vat", _vat_party_type(row), row.get("party") or row.get("party_name") or "")
        groups.setdefault(key, []).append(row["name"])
    return AllocationBacklogPack(str(reviewer).strip(), tuple(
        Group(kind, party_type, key, tuple(names)) for (kind, party_type, key), names in groups.items()), since)


def split_allocation_backlog_pack(pack: AllocationBacklogPack) -> list[AllocationBacklogPack]:
    """一家一份，各自一次请求（全成或全不成）。"""
    return [AllocationBacklogPack(pack.reviewer, (group,), pack.since) for group in pack.groups]


async def _plan(erp: Any, pack: AllocationBacklogPack) -> list[dict[str, Any]]:
    """逐家排动作：能挂的交 allocate_by_date；冻结期的付款记一句为什么不挂；先挂着的、红字作废、起算日前的只列。
    扩展包的动作自己也认“先挂着”和冻结日（读单、决定包同一处），这里排出来是为了预览单列给人看。"""

    held = {row["name"] for row in await erp.list("Supplier", fields=["name"],
                                                    filters=[["bizhub_no_unallocated_reminder", "=", 1]])}
    frozen = {row["name"]: date.fromisoformat(str(row["accounts_frozen_till_date"])[:10])
              for row in await erp.list("Company", fields=["name", "accounts_frozen_till_date"])
              if row.get("accounts_frozen_till_date")}
    payments = {row["name"]: row for row in await _payments(erp)}
    vats = {row["name"]: row for row in await _vats(erp)}
    plan = []
    for group in pack.groups:
        entry: dict[str, Any] = {"kind": group.kind, "party_type": group.party_type, "party": group.key,
                                 "actions": [], "frozen": [], "skipped": [], "items": []}
        for name in group.names:
            row = payments.get(name) if group.kind == "payment" else vats.get(name)
            if row is None:
                continue                     # 派生后已挂完（或作废）：不再办
            item = {"name": name, "date": str(row["posting_date"])[:10], "left": str(_money(row.get("unallocated_amount")))}
            entry["items"].append(item)
            until = frozen.get(row.get("company") or "") if group.kind == "payment" else None
            if group.party_type == "Supplier" and (row.get("party") or group.key) in held:
                entry["skipped"].append({**item, "why": "供应方勾了“这家付款先挂着”"})
            elif until and date.fromisoformat(item["date"]) <= until:
                entry["frozen"].append(item)
                entry["actions"].append({"op": "comment", "doctype": "Payment Entry", "name": name,
                                         "note": f"付款日在 {until.month}-{until.day} 冻结期前，挂接会在冻结期生成总账，"
                                                 "不挂；按总数对账（所有者 11-19）"})
            elif group.kind == "vat" and (_money(row.get("unallocated_amount")) < 0
                                          or (row.get("invoice_status") or "正常") != "正常"):
                entry["skipped"].append({**item, "why": "红字、作废或红冲过的票"})
            elif group.kind == "vat" and pack.since and date.fromisoformat(item["date"]) < pack.since:
                entry["skipped"].append({**item, "why": f"{pack.since} 以前的老票"})
            else:
                entry["actions"].append({"op": "allocate_by_date",
                                         "doctype": "Payment Entry" if group.kind == "payment" else "VAT Invoice",
                                         "name": name, "note": NOTE})
        plan.append(entry)
    return plan


async def _balances(erp: Any, parties: set[tuple[str, str]]) -> dict[str, str]:
    """每家应收（销售单还欠减没挂完的收款）、应付（应付单还欠减没挂完的付款）。挂接只在两边之间挪，不该变。"""

    out = {}
    for party_type, party in sorted(parties):
        invoice, field, kind = (("Sales Invoice", "customer", "Receive") if party_type == "Customer"
                                else ("Purchase Invoice", "supplier", "Pay"))
        owed = sum((_money(row["outstanding_amount"]) for row in await erp.list(
            invoice, fields=["outstanding_amount"], filters=[["docstatus", "=", 1], [field, "=", party]])), Decimal(0))
        paid = sum((_money(row["unallocated_amount"]) for row in await erp.list(
            "Payment Entry", fields=["unallocated_amount"],
            filters=[["docstatus", "=", 1], ["party", "=", party], ["payment_type", "=", kind]])), Decimal(0))
        out[f"{party_type}:{party}"] = str(owed - paid)
    return out


def _batches(entry: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """挂接一次请求、冻结期那几句备注另一次请求：执行器把“只差一句理由”的串认作已办，混在一起会漏记备注。"""
    allocate = [action for action in entry["actions"] if action["op"] != "comment"]
    notes = [action for action in entry["actions"] if action["op"] == "comment"]
    return [batch for batch in (allocate, notes) if batch]


async def _send(erp: Any, entry: dict[str, Any], *, preview: bool) -> dict[str, Any]:
    merged: dict[str, Any] = {"status": None, "auto_allocated": []}
    for batch in _batches(entry):
        result = await erp.apply(batch, preview=preview)
        merged["auto_allocated"] += list(result.get("auto_allocated") or ())
        if result.get("status") in ("preview", "applied"):
            merged["status"] = result["status"]
        elif merged["status"] is None:
            merged["status"] = result.get("status")
    return merged


def _summary(entry: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    linked = list(result.get("auto_allocated") or ())
    total = sum((_money(row[2]) for row in linked), Decimal(0))
    left = sum((_money(item["left"]) for item in entry["items"]), Decimal(0))
    return {"kind": entry["kind"], "party_type": entry["party_type"], "party": entry["party"], "items": len(entry["items"]),
            "left_before": str(left), "allocate": str(total), "left_after": str(left - total),
            "allocations": [[row[1], str(_money(row[2]))] for row in linked],
            "frozen": entry["frozen"], "skipped": entry["skipped"],
            "would_write": result.get("status") == "preview"}


async def preview_allocation_backlog_pack(db: Any, pack: AllocationBacklogPack) -> dict[str, Any]:
    """只算不写：每家一次请求，扩展包照做一遍再整体回滚，回挂了哪些。汇总每家挂多少、还剩多少挂不下；先挂着的、
    冻结期的、红字作废和起算日前的单列。"""

    erp = _ledger()
    rows = []
    try:
        for entry in await _plan(erp, pack):
            rows.append(_summary(entry, await _send(erp, entry, preview=True)))
    finally:
        await erp.close()
    return {"status": "ready", "errors": [], "pack_version": PACK_VERSION, "groups": len(rows),
            "would_write": sum(1 for row in rows if row["would_write"]),
            "allocate_total": str(sum((_money(row["allocate"]) for row in rows), Decimal(0))),
            "held": [row for row in rows if any("先挂着" in item["why"] for item in row["skipped"])],
            "frozen_payments": [{"party": row["party"], **item} for row in rows for item in row["frozen"]],
            "skipped": [{"party": row["party"], **item} for row in rows for item in row["skipped"]
                        if "先挂着" not in item["why"]],
            "parties": [{key: row[key] for key in ("kind", "party_type", "party", "items", "left_before", "allocate",
                                                    "left_after", "allocations")}
                        for row in rows if row["allocations"] or row["left_after"] != "0.00"]}


async def apply_allocation_backlog_pack(db: Any, pack: AllocationBacklogPack, *, confirmed: bool = False) -> dict[str, Any]:
    """一家一份：挂前记余额 → 一次请求挂完（全成或全不成）→ 挂后余额必须一分不差，差了就停。"""

    if not confirmed:
        return {"applied": False, "error": "allocation_backlog_confirmation_required"}
    erp = _ledger()
    written = 0
    try:
        plan = await _plan(erp, pack)
        parties = {(entry["party_type"], entry["party"]) for entry in plan if entry["kind"] == "payment"}
        before = await _balances(erp, parties)
        for entry in plan:
            written += (await _send(erp, entry, preview=False))["status"] == "applied"
        after = await _balances(erp, parties)
    finally:
        await erp.close()
    changed = {key: [before[key], after.get(key)] for key in before if before[key] != after.get(key)}
    if changed:
        return {"applied": False, "error": "allocation_backlog_balance_changed", "balance_changed": changed,
                "written": written}
    return {"applied": True, "written": written, "balances": after}


async def readback_allocation_backlog(db: Any) -> dict[str, Any]:
    """还剩多少没挂：没挂完的收付款（逐家）、没分完的税票。"""

    erp = _ledger()
    try:
        payments, vats = await _payments(erp), await _vats(erp)
    finally:
        await erp.close()
    by_party: dict[str, Decimal] = {}
    for row in payments:
        key = f"{row['party_type']}:{row['party']}"
        by_party[key] = by_party.get(key, Decimal(0)) + _money(row["unallocated_amount"])
    return {"status": "clean" if not payments and not vats else "pending",
            "payments_left": len(payments), "vat_left": len(vats),
            "payments_left_by_party": {key: str(value) for key, value in sorted(by_party.items())}}


__all__ = ["AllocationBacklogPack", "Group", "NOTE", "PACK_VERSION", "apply_allocation_backlog_pack",
           "derive_allocation_backlog_pack", "preview_allocation_backlog_pack", "readback_allocation_backlog",
           "split_allocation_backlog_pack"]
