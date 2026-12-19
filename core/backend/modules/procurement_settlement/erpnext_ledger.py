"""采购直写共用的 ERPNext 客户端、来源键和正式单据查询。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any


from backend.modules.platform.operations.public import (
    ErpClient as ErpClient,
    LedgerUnavailable as LedgerUnavailable,
    erpnext_token as erpnext_token,
    LedgerError as LedgerError,
    identity_of as raw_identity_of,
    legacy_row_of,
    source_key_patterns,
)


LEGACY_LINE_PREFIX = "bizhub:procurements:"
LEGACY_PAYMENT_PREFIX = "bizhub:procurement_payments:"
UNSPECIFIED_ENTITY = "未指明主体"
# 照抄期（11-14 切换）写的占位单位：货品基本单位、应付单行单位一律 Nos、数量 1，真实数量单位在三个文字栏里。
PLACEHOLDER_UOM = "Nos"


# ------------------------------------------------------------------ 配置和连接


@dataclass(frozen=True)
class LedgerConfig:
    base_url: str
    site: str
    token: str
    company: str
    expense_account: str
    bank_account: str


def ledger_config() -> LedgerConfig:
    from backend.config import settings

    base_url = str(settings.erpnext_base_url or "").strip().rstrip("/")
    token = erpnext_token()
    company = str(settings.erpnext_company or "").strip()
    if not (base_url and token and company):
        raise LedgerUnavailable("采购应付账本（ERPNext）没配置：ERPNEXT_BASE_URL／ERPNEXT_API_TOKEN／ERPNEXT_COMPANY")
    return LedgerConfig(base_url=base_url, site=str(settings.erpnext_site or "").strip(), token=token, company=company,
                        expense_account=str(settings.erpnext_expense_account or "").strip(),
                        bank_account=str(settings.erpnext_bank_account or "").strip())


# ------------------------------------------------------------------ 来源键


def line_identity(doc_type: str, source_kind: str, source_ref: str, line_key: str) -> str:
    """采购行身份 = 通用单据行引用，按单据的来源定（同一来源同类单据只有一张有效单；本地回滚后单据号被复用也认不错）。"""

    from backend.kernel.runtime.public import source_line_ref

    return source_line_ref(doc_type, source_kind, source_ref, line_key)


def payment_identity(source_kind: str, source_ref: str) -> str:
    from backend.kernel.runtime.public import source_document_ref

    return source_document_ref("procurement_payment", source_kind, source_ref)


def identity_of(source_key: str) -> str:
    """采购单据的身份：整库搬迁写的 ``opening:procurements[_payments]:<号>`` 认回老行引用，与老写法同一个身份。"""
    from backend.kernel.runtime.public import legacy_row_ref

    if (legacy := legacy_row_of(source_key)) is not None and legacy[0] in ("procurements", "procurement_payments"):
        return legacy_row_ref(*legacy)
    return raw_identity_of(source_key)


def legacy_line_identity(procurement_id: int) -> str:
    from backend.kernel.runtime.public import legacy_row_ref

    return legacy_row_ref("procurements", procurement_id)


async def read_procurement_archive_original(erp, file, key, *, parents):
    """Read one migrated original from a private file attached to a verified purchase document."""

    table, _, row_id = key.rpartition(":")
    stored_key = f"opening:{key}"
    file_key = file.get("bizhub_source_key")
    if ((file.get("attached_to_doctype"), file.get("attached_to_name")) not in parents
            or file_key not in (None, "", stored_key)
            or not file_key and file.get("file_name") != f"legacy-{table}-{row_id}.json"):
        raise LedgerError("采购迁移附件未挂在对应单据上")
    try:
        payload = json.loads(await erp.read_private_file(file["file_url"]) or "{}")
        matches = [fact.get("original") for fact in payload.get("sources", ()) if fact.get("key") == key]
    except (AttributeError, TypeError, ValueError) as exc:
        raise LedgerError("采购迁移附件无法读取") from exc
    if (payload.get("key") != stored_key or len(matches) != 1 or not isinstance(matches[0], dict)
            or str(matches[0].get("id")) != row_id):
        raise LedgerError("采购迁移附件的原行编号不符")
    return matches[0]


async def migrated_purchase_record(erp, row_id, *, doctype=None, names=None, with_messages=False):
    """Read the frozen purchase line from its native document, retaining only links to that line."""

    key = f"procurements:{row_id}"
    if doctype:
        parents = {(doctype, name) for name in names}
    else:
        targets = await erp.lookup_legacy_reference(table="procurements", legacy_id=row_id)
        parents = {(r["doctype"], r["name"]) for r in targets if r["doctype"] in ("Purchase Order", "Purchase Invoice")}
    if not parents:
        return None
    fields = ["attached_to_doctype", "attached_to_name", "file_url", "file_name", "bizhub_source_key"]
    parent_filters = [["is_private", "=", 1], ["attached_to_doctype", "in", sorted({t for t, _ in parents})],
                      ["attached_to_name", "in", sorted({n for _, n in parents})]]
    files = await erp.list("File", fields=fields, filters=[
        *parent_filters, ["file_name", "=", f"legacy-procurements-{row_id}.json"]])
    originals = [await read_procurement_archive_original(erp, file, key, parents=parents)
                 for file in files if (file["attached_to_doctype"], file["attached_to_name"]) in parents]
    if not originals:
        return None
    row = originals[0]
    if any(other != row for other in originals[1:]):
        raise LedgerError("同一历史采购行的原档不一致")
    if with_messages:
        messages = [row["source_wechat_message_id"]] if row.get("source_wechat_message_id") else []
        links = await erp.list("File", fields=fields, filters=[
            *parent_filters, ["bizhub_source_key", "like", "opening:procurement_evidence_links:%"]])
        for file in links:
            if (file["attached_to_doctype"], file["attached_to_name"]) in parents:
                link = await read_procurement_archive_original(
                    erp, file, file["bizhub_source_key"].removeprefix("opening:"), parents=parents)
                if link.get("procurement_id") == row_id and link.get("wechat_message_id"):
                    messages.append(link["wechat_message_id"])
        row["message_ids"] = list(dict.fromkeys(messages))
    return row


def item_code(material_item_id: Any, item_name: str) -> tuple[str, str]:
    """和照抄同一套编码：有物料的用物料号，没有的按品名摘要。"""

    name = " ".join(str(item_name or "未写品名").split())
    if material_item_id not in (None, ""):
        return f"BH-M-{int(material_item_id)}", name
    return "BH-N-" + hashlib.sha256(name.encode()).hexdigest()[:10], name


# ------------------------------------------------------------------ 要写成什么样


@dataclass(frozen=True)
class PurchaseLine:
    supplier: str
    item_code: str
    item_name: str
    amount: Decimal | None              # None = 金额未定 → 采购订单
    posting_date: date
    bill_date: date | None = None
    quantity: str = ""
    unit: str = ""
    unit_price: str = ""
    entity: str = UNSPECIFIED_ENTITY
    description: str = ""
    route: str = ""
    basis: str = ""
    uom: str = ""                       # ERPNext 计量单位名（主数据的规范单位名）；空 = 用货品的基本单位
    received_date: date | None = None   # 到货日：记成一张采购收货单，不进摘要、不作废重开应付单


# ------------------------------------------------------------------ 账本


class Ledger:
    def __init__(self, client: ErpClient, config: LedgerConfig):
        self.erp = client
        self.config = config

    @classmethod
    def open(cls) -> "Ledger":
        config = ledger_config()
        return cls(ErpClient(config), config)

    async def close(self) -> None:
        await self.erp.close()

    async def _have(self, doctype: str, name: str) -> bool:
        return bool(await self.erp.list(doctype, fields=["name"], filters=[["name", "=", name]]))

    async def merge_supplier(self, source: str, target: str) -> None:
        """主体合并：供应方在账本里用它自带的改名——目标已有就改名并合并，目标没有就直接改名（一次请求，不先建目标）。
        它那边没有源供应方就不用动。"""

        from backend.kernel.runtime.public import is_preview_only

        if source == target or not await self._have("Supplier", source):
            return
        merge = await self._have("Supplier", target)
        if is_preview_only():
            return                          # 只预览：核对到这里为止，不真改名
        await self.erp.call("frappe.client.rename_doc", doctype="Supplier", old_name=source, new_name=target,
                            merge=1 if merge else 0)

    # ---------------------------------------------------------- 认单

    async def current(self, doctype: str, identity: str) -> dict[str, Any] | None:
        """这个身份当前有效（已提交）的那张单；没有返回 None。"""

        scope = [["party_type", "=", "Supplier"]] if doctype == "Payment Entry" else []
        reader = getattr(self.erp, "read_index", None)
        index = await reader(doctype, fields=["name", "bizhub_source_key", "docstatus"], filters=[["docstatus", "=", 1], *scope],
                             key=lambda row: identity_of(row.get("bizhub_source_key") or ""), name="procurement_identity") if reader else None
        if index is not None:
            # 只读范围：有效单走共用的账本只读副本，按身份分好组（与下面逐个模糊查询认的是同一批单）
            rows = [dict(row) for row in index.get(identity, ()) if row.get("bizhub_source_key")]
            if len(rows) > 1:
                raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
            return rows[0] if rows else None
        rows = await self.erp.list(doctype, fields=["name", "bizhub_source_key", "docstatus"], filters=[["docstatus", "=", 1], *scope],
                                   or_filters=[["bizhub_source_key", "like", pattern] for pattern in source_key_patterns(identity)])
        rows = [row for row in rows if identity_of(row["bizhub_source_key"]) == identity]
        if len(rows) > 1:
            raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
        return rows[0] if rows else None

    async def current_line(self, identity: str) -> tuple[str, dict[str, Any]] | None:
        for doctype in ("Purchase Invoice", "Purchase Order"):
            row = await self.current(doctype, identity)
            if row is not None:
                return doctype, row
        return None

    async def supplier_payable(self, as_of: date) -> dict[str, Decimal]:
        """ERPNext 应付汇总。预付款在报表中按负数计。"""
        result = await self.erp.call("frappe.desk.query_report.run", report_name="Accounts Payable Summary", filters={
            "company": self.config.company, "report_date": as_of.isoformat(), "ageing_based_on": "Posting Date",
            "range": "30, 60, 90, 120",
        }, ignore_prepared_report=True)
        if not isinstance(result, dict) or not isinstance(result.get("result"), list):
            raise LedgerUnavailable("账本返回不完整：应付汇总")
        totals: dict[str, Decimal] = {}
        for row in result["result"]:
            if isinstance(row, dict) and row.get("party"):
                name = str(row["party"])
                totals[name] = totals.get(name, Decimal(0)) + Decimal(str(row.get("outstanding") or 0))
        return totals


async def source_revised(ledger: "Ledger", identities: Any) -> bool:
    """这些采购行在账本里被后来的决定改过或撤过：原生修订链上有作废的旧版（更正、重搬、值班台修订、作废都会留下）。
    只记过、没改过的不算；一张都没记过的更不算（切换前只在本地的来源照常补记）。"""

    for doctype in ("Purchase Invoice", "Purchase Order"):
        for identity in sorted(set(identities)):
            rows = await ledger.erp.list(doctype, fields=["bizhub_source_key", "docstatus"], filters=[["docstatus", "=", 2]],
                                         or_filters=[["bizhub_source_key", "like", pattern] for pattern in source_key_patterns(identity)])
            if any(row.get("docstatus") == 2 and identity_of(row.get("bizhub_source_key") or "") == identity
                   for row in rows):
                return True
    return False


async def require_distinct_supplier_payment(db, *, supplier: str, party_id: int, amount: Decimal, day: date,
                                            source_message_ids: Any, source_message_id: int) -> None:
    """没流水号的付供应方：走收付款共用查重，同供应方同一天同金额已有付款（这次引用的来源消息记下的除外）就先停下交值班台。"""

    from backend.modules.platform.operations.public import require_distinct_payment

    ledger = Ledger.open()
    try:
        await require_distinct_payment(db, ledger.erp, payment_type="Pay", party_type="Supplier", party=supplier,
                                       party_id=party_id, amount=amount, day=day, window_days=0,
                                       own_source_messages={int(value) for value in source_message_ids},
                                       record_type="procurement_payment_evidence", source_message_id=source_message_id)
    finally:
        await ledger.close()
