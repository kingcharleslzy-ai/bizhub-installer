"""ERPNext 销售钱和销售订单的直接更正入口：计划改数量走“销售订单（ERPNext 直写）”，改价走“销售单（ERPNext 直写）”。"""

from __future__ import annotations

from backend.modules.platform.evidence.public import BusinessEditError, EditDatasetContribution, NativeDocument


async def _opening_settlement_void(erp, doc, db, patch, *, reason, actor):
    """客户期初结清凭证只能整张作废（所有者 12-06）。

    为什么：搬迁时把往年老销售单按“期初已结清”用期初凭证冲平了应收，但有的客户其实是今年才付这几张老单的钱，
    今年的到账又被挂到了今年的货上，同一笔钱算了两次（老单跨年回款被重复挂到当年货单）。所有者原话：“临时挪冻结日 咱们只要把账
    全都理清楚了”。作废这张凭证、老单回到欠着，再把今年那几笔到账改挂回老单，才和发票、回款一一对上。
    只认冲客户销售单的那几行（应收、往来方是客户、指向销售单），别的日记账不在这里作废；不改内容（改就是另一笔账）。"""
    if patch is not None:
        raise BusinessEditError("客户期初结清凭证只能整张作废，不改内容")
    if not any(row.get("party_type") == "Customer" and row.get("reference_type") == "Sales Invoice"
               for row in doc.get("accounts") or ()):
        raise BusinessEditError(f"{doc['name']} 不是冲客户销售单的期初结清凭证，这里不作废")
    ref = {"doctype": "Journal Entry", "name": doc["name"]}
    return [{"op": "cancel", **ref, "require_active": True, "expected_modified": str(doc.get("modified") or "")},
            {"op": "comment", **ref, "note": f"{actor}（{reason}）：作废客户期初结清凭证"}], doc


# 交统一更正入口通用原生更正的销售单据（仅保留需跨单联动的退货销售单修订与期初结清凭证作废；单单据编辑走 erpnext.document）。
NATIVE_DOCUMENTS = (
    NativeDocument(
        name="sales_return_invoice", doctype="Sales Invoice", label_zh="退货销售单（ERPNext 修订）",
        write_permissions=("sales.write",), filters=(("is_return", "=", 1),), amend_row_key="sales_invoice_item",
        # 执行器自带修订不照抄来源明细键，修订后按发货单行认回同一行（和销售单数据集同一认法）。
        line_identity=("bizhub_line_key", "dn_detail"),
        tables={"items": {"qty": "number", "rate": "number"}},
        labels={"items": "明细（数量、单价）", "qty": "数量", "rate": "单价"},
        agent_hint="填退货销售单号；明细按原单行号 row 填数量（负数）或单价。收款、发票分配随修订改指新单。",
    ),
    NativeDocument(
        name="sales_opening_settlement", doctype="Journal Entry", label_zh="客户期初结清凭证（ERPNext 日记账，只能作废）",
        write_permissions=("sales.write",), filters=(("voucher_type", "=", "Opening Entry"),),
        fields={"user_remark": "text"}, labels={"user_remark": "备注"},
        plan_actions=_opening_settlement_void, allow_void=True,
        agent_hint="填 ERPNext 日记账单号，只能作废（void），不改内容。作废后它冲平的销售单回到欠着，"
                   "再用收款数据集把实际到账改挂回这几张销售单。冻结期内的凭证 ERPNext 不让作废。",
    ),
)


def edit_datasets() -> EditDatasetContribution:
    from .direct_datasets import FIELD_VALIDATORS, direct_datasets

    return EditDatasetContribution(module_id="sales_settlement", field_validators=FIELD_VALIDATORS,
                                   specs=tuple(direct_datasets()), native_documents=NATIVE_DOCUMENTS)
