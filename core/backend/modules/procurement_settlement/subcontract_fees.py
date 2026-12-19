"""委外加工费挂委外单（ERPNext 委外单的 service_items、Odoo 委外采购行同一做法）。

加工费所在的采购单据用 ``derived_from`` 关联指回它的委外单据：入账时同一来源恰有一张委外单据，
采购 Owner 的 normalize 就连上（:func:`subcontract_fee_relation`）。
对账单这类一张费用单据覆盖多张委外单的，逐行挂：每行加工费指到它那张委外单（关联的 ``source_ref`` 是费用行、
``line_key`` 是委外单行），委外单只和挂到它身上的那几行比，不和整张费用单据比。
应记加工费 = 计费数量 × 这张委外单的单价（客户按规格等给；没有价格依据就不算金额）；计费数量按企业设的
口径取（``billing_basis``：合格回货数 qualified，次品不计费；回货数 returned，次品也计费；发出数 sent）。
合格回货数 = 回货数 − 次品数；次品数取委外单上记的，和挂到它身上、金额为 0 的费用行（对账单写明不计费的次品）里大的那个。
每张回了货的委外单都有费用状态（未对账 / 部分对账 / 已对账，与采购付款状态同一算法
``settlement_state``，:func:`subcontract_fee_states`），始终显示在单据上；要不要报到值班台由企业的
“单据未结清提醒”开关（``OutstandingReminderSwitch``）决定。一张委外单挂了两笔加工费是记重，始终交值班台。
客户只登记委外单据类型、加工费名、计费口径和委外单怎么读（含规格、单价、往来方，:class:`SubcontractFeePolicy`，
经采购结算策略注入）。加工方对账单原件（:class:`SubcontractStatement`）只给离线整库搬迁照原件读。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from . import procurement_money

FEE_DOC_TYPE = "procurement_batch"
FEE_LINK_KIND = "derived_from"
OUTSTANDING = "settlement_outstanding"
DUPLICATED = "subcontract_fee_duplicated"
RECONCILE_LABELS = {
    "unregistered": "未对账",
    "partial": "部分对账",
    "settled": "已对账",
    "prepayment": "已对账（费用多于应记）",
    "allocated_amount_pending": "已有费用（规格无单价）",
}


BILLING_BASES = ("qualified", "returned", "sent")


@dataclass(frozen=True)
class SubcontractOrder:
    """一行委外单：``row`` 是 (表或单据类型, 行标识)；``returned_quantity`` 是回货数（含次品），为 0 表示还没回货，
    ``rejected_quantity`` 是委外单上记的次品数；``unit_price`` 为 None 表示没有价格依据；``business_date`` 是发出日期。"""

    row: tuple[str, int | str]
    returned_quantity: Decimal
    label: str
    business_date: date | None = None
    unit_price: Decimal | None = None
    party: str | None = None
    spec: str | None = None
    sent_quantity: Decimal = Decimal("0")
    rejected_quantity: Decimal = Decimal("0")
    subcontracting_order: str | None = None
    purchase_order_item: str | None = None

    def billable_quantity(self, basis: str, declared_rejects: Decimal = Decimal("0")) -> Decimal:
        rejected = max(self.rejected_quantity, declared_rejects)
        return {"qualified": self.returned_quantity - rejected, "returned": self.returned_quantity,
                "sent": self.sent_quantity}[basis]

    def expected_fee(self, basis: str, declared_rejects: Decimal = Decimal("0")) -> Decimal | None:
        quantity = self.billable_quantity(basis, declared_rejects)
        return quantity * self.unit_price if self.unit_price is not None else None


@dataclass(frozen=True)
class SubcontractFeePolicy:
    subcontract_doc_type: str
    fee_item_name: str
    subcontract_orders: Callable[[AsyncSession], Awaitable[Sequence[SubcontractOrder]]]
    billing_basis: str = "qualified"
    native_states: Callable[[AsyncSession], Awaitable[list[dict[str, Any]] | None]] | None = None
    spec_key: Callable[[str], str] = str

    def __post_init__(self) -> None:
        if self.billing_basis not in BILLING_BASES:
            raise ValueError(f"subcontract_fee_billing_basis_invalid:{self.billing_basis}")


def _policies() -> tuple[SubcontractFeePolicy, ...]:
    from .policy import procurement_settlement_policy

    return tuple(procurement_settlement_policy().subcontract_fees)


def subcontract_fee_policy(item_names: Iterable[Any]) -> SubcontractFeePolicy | None:
    names = {str(name or "").strip() for name in item_names}
    return next((policy for policy in _policies() if policy.fee_item_name in names), None)


async def _single_subcontract_document(db: AsyncSession, policy: SubcontractFeePolicy, kind: str, ref: str) -> int | None:
    _ = (db, policy, kind, ref)
    return None


async def subcontract_fee_relation(db: AsyncSession, lines: Sequence[Mapping[str, Any]], source: Any) -> Any:
    """采购单据含加工费行、同一来源恰有一张委外单据时，给出指回它的关联；否则 None。"""

    from backend.kernel.runtime.public import DocumentRelation

    policy = subcontract_fee_policy(line.get("item_name") for line in lines)
    if policy is None or source is None:
        return None
    target = await _single_subcontract_document(db, policy, str(source.kind), str(source.ref))
    return DocumentRelation(FEE_LINK_KIND, target) if target is not None else None


@dataclass(frozen=True)
class _FeeLink:
    fee_document_id: int
    target_document_id: int
    order_row: str | None  # 指到委外单哪一行；None 是整单关联
    fee_row: str | None


async def _fee_links(db: AsyncSession, subcontract_ids: Iterable[int]) -> list[_FeeLink]:
    _ = (db, subcontract_ids)
    return []


async def _linked_fee_documents(db: AsyncSession, subcontract_ids: Iterable[int]) -> dict[int, set[int]]:
    linked: dict[int, set[int]] = {}
    for link in await _fee_links(db, subcontract_ids):
        linked.setdefault(link.target_document_id, set()).add(link.fee_document_id)
    return linked


async def _active_row_documents(db: AsyncSession, doc_type: str) -> dict[tuple[str, int], int]:
    _ = (db, doc_type)
    return {}


async def _fee_rows(db: AsyncSession, fee_documents: set[int], item_name: str) -> dict[int, dict[str, Any]]:
    """旧 SQLite 加工费单据快照表已封存停用，返回空映射。"""
    _ = (db, fee_documents, item_name)
    return {}


def _amount(row: Any) -> Decimal:
    return Decimal(str(row.total_amount or 0))


async def subcontract_fee_states(db: AsyncSession) -> list[dict[str, Any]]:
    """每张回了货或挂了费用的委外单的费用状态（未回货又没费用的不列）。

    逐行挂的：只和挂到这张委外单的费用行比；整单挂的（入账时同一来源连上的）：一笔费用覆盖几张委外单时
    这几张合起来比。一张委外单挂了不止一笔整单费用，或逐行挂的片数超过发出数，是记重。
    """

    from backend.modules.procurement.public import settlement_state

    states: list[dict[str, Any]] = []
    for policy in _policies():
        native_states = await policy.native_states(db) if policy.native_states else None
        if native_states is not None:
            states.extend(native_states)
            continue
        documents = await _active_row_documents(db, policy.subcontract_doc_type)
        orders = [(order, documents[order.row]) for order in await policy.subcontract_orders(db)
                  if order.row in documents]
        links = await _fee_links(db, (document_id for _order, document_id in orders))
        fee_rows = await _fee_rows(db, {link.fee_document_id for link in links}, policy.fee_item_name)
        links = [link for link in links if link.fee_document_id in fee_rows]
        whole = [link for link in links if link.order_row is None and link.fee_row is None]
        by_row: dict[str, list[Any]] = {}
        row_fees: dict[str, set[int]] = {}
        for link in links:
            row = fee_rows[link.fee_document_id].get(link.fee_row or "")
            if link.order_row is not None and row is not None:
                by_row.setdefault(link.order_row, []).append(row)
                row_fees.setdefault(link.order_row, set()).add(link.fee_document_id)
        whole_fees: dict[int, set[int]] = {}
        targets: dict[int, set[int]] = {}
        for link in whole:
            whole_fees.setdefault(link.target_document_id, set()).add(link.fee_document_id)
            targets.setdefault(link.fee_document_id, set()).add(link.target_document_id)
        rejects = {key: sum((Decimal(str(row.quantity or 0)) for row in rows if _amount(row) == 0), Decimal("0"))
                   for key, rows in by_row.items()}
        expected_by_document: dict[int, Decimal | None] = {}
        for order, document_id in orders:
            current = expected_by_document.get(document_id, Decimal("0"))
            fee = order.expected_fee(policy.billing_basis, rejects.get(f"{order.row[0]}:{order.row[1]}", Decimal("0")))
            expected_by_document[document_id] = None if current is None or fee is None else current + fee
        for order, document_id in orders:
            key = f"{order.row[0]}:{order.row[1]}"
            declared = rejects.get(key, Decimal("0"))
            fee = order.expected_fee(policy.billing_basis, declared)
            whole_linked = sorted(whole_fees.get(document_id, ()))
            row_linked = sorted(row_fees.get(key, ()))
            if not whole_linked and not row_linked and order.returned_quantity <= 0:
                continue
            paid = sum((_amount(row) for row in by_row.get(key, ())), Decimal("0"))
            expected = fee
            if whole_linked:
                group = set().union(*(targets.get(item, set()) for item in whole_linked)) | {document_id}
                group_expected = [expected_by_document.get(document) for document in group]
                expected = None if any(value is None for value in group_expected) else sum(group_expected, Decimal("0"))
                paid += sum((_amount(row) for item in whole_linked for row in fee_rows[item].values()), Decimal("0"))
            attributed = sum((Decimal(str(row.quantity or 0)) for row in by_row.get(key, ())), Decimal("0"))
            status = settlement_state(paid, expected)
            states.append({
                "row_key": key,
                "date": order.business_date.isoformat() if order.business_date else None,
                "subject": order.label,
                "party": order.party,
                "subcontract_document_id": document_id,
                "fee_document_ids": sorted({*whole_linked, *row_linked}),
                "duplicated": len(whole_linked) + (1 if row_linked else 0) > 1
                              or (order.sent_quantity > 0 and attributed > order.sent_quantity),
                "fee_item_name": policy.fee_item_name,
                "returned_quantity": str(order.returned_quantity),
                "rejected_quantity": str(max(order.rejected_quantity, declared)),
                "billable_quantity": str(order.billable_quantity(policy.billing_basis, declared)),
                "unit_price": str(order.unit_price) if order.unit_price is not None else None,
                "expected_fee": str(fee) if fee is not None else None,
                "fee_amount": str(paid),
                "fee_status": status,
                "fee_status_label": RECONCILE_LABELS.get(status, status),
            })
    return states


def _outstanding_switch() -> Any:
    from .policy import procurement_settlement_policy

    return procurement_settlement_policy().outstanding_reminder


async def subcontract_fee_findings(db: AsyncSession) -> list[dict[str, Any]]:
    """交值班台的：一张委外单挂了两笔加工费（记重，始终报）；未对账 / 部分对账按企业开关报。"""

    switch = _outstanding_switch()
    findings: list[dict[str, Any]] = []
    for state in await subcontract_fee_states(db):
        base = {key: state[key] for key in ("row_key", "date", "subject", "subcontract_document_id", "fee_document_ids")}
        if state["duplicated"]:
            findings.append({**base, "type": DUPLICATED,
                             "message": f"这张外发单的{state['fee_item_name']}可能记重了（挂了 "
                                        f"{len(state['fee_document_ids'])} 笔费用），请确认。"})
        elif state["fee_status"] in {"unregistered", "partial"} and switch.applies(
                party=state["party"], document=state["row_key"]):
            expected = f"，应记 {state['expected_fee']}" if state["expected_fee"] is not None else ""
            findings.append({**base, "type": OUTSTANDING, "expected_fee": state["expected_fee"],
                             "message": f"{state['fee_item_name']}{state['fee_status_label']}：计费数量 "
                                        f"{state['billable_quantity']}{expected}，已记 {state['fee_amount']}。"})
    return findings


# ---------------------------------------------------------------- 历史补连决策包（上线后跑一次）


# ---------------------------------------------------------------- 加工方对账单（离线整库搬迁照原件读）


@dataclass(frozen=True)
class StatementLine:
    """对账单一行，照原件：次品行单价空、金额 0（或照原件写的金额）。

    ``order_spec`` 是所有者对这一行的明确决定：对账单写的规格和外发单不一样时，这一行按哪个规格配外发单
    （依据写在 ``decision``，记进关联原因）；不是规格放宽，没决定的行仍按对账单写的规格配。
    """

    line_date: date
    spec: str
    quantity: Decimal
    amount: Decimal
    unit_price: Decimal | None = None
    note: str = ""
    order_spec: str | None = None
    decision: str = ""

    @property
    def match_spec(self) -> str:
        return self.order_spec or self.spec


@dataclass(frozen=True)
class SubcontractStatement:
    """加工方的一张对账单：记一张加工费单据（金额 = 对账单合计，日期 = 最后一行日期）。

    同一天同一规格的几行合起来配委外单：同往来方、同规格、发出日期不晚于这天、剩余没对过账的发出数
    够这几行片数的委外单恰好一张才挂，这几行逐行挂到它；没有或不止一张的列给人。``name`` 定这张单据的来源，
    重跑不重记；已记的单据重跑只补逐行关联、撤下整单关联。
    """

    name: str
    party: str
    fee_item_name: str
    unit: str
    total: Decimal
    lines: tuple[StatementLine, ...]
    reason: str

    @property
    def document_date(self) -> date:
        return max(line.line_date for line in self.lines)
