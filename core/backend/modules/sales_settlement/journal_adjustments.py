"""统一更正入口的往来与期初调整凭证（ERPNext 日记账）：新建、作废（所有者 12-06）。

为什么要有：搬迁留下的往来和期初口子，只有用 ERPNext 自带的日记账才平得了，比如：
- 收款记错了科目（补记的现金收款落进了银行户），或者搬迁时的银行转期初过渡科目的重分类多转了；
- 客户和供应方互相抵账（用外协加工费冲抵货款，抵不完的部分当预付款）；
- 期初余额过渡科目最后的差额结转到权益（所有者原话：“临时挪冻结日 咱们只要把账全都理清楚了”）。
以前这些只能在 ERPNext 后台手点，不留统一更正入口的改前改后、原话和回读，所以登记成一个数据集。

只管日记账本身：借贷必须相等，往来行写客户或供应方，冲哪张单写单号；科目、往来、冲销是否合法由 ERPNext 自己核。
只能作废本入口建的凭证（来源身份认），搬迁或别处建的日记账不在这里动；不改内容（改就作废重建）。
"""

from __future__ import annotations

import hashlib
import json
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError

_KEY_PREFIX = "bizhub:sales_money:journal:"
_CENT = Decimal("0.01")
# 往来行能冲的单据（ERPNext 日记账行自带的“参考单据”里，往来调整用得到的这几种）。
_REFERENCE_TYPES = frozenset({"Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"})
_PARTY_TYPES = frozenset({"Customer", "Supplier"})
_PREVIEWED: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("sales_journal_previewed", default=None)

JOURNAL_FIELDS = {"posting_date": "date", "opening": "bool", "journal_lines": "text"}


def _amount(value: Any) -> Decimal:
    try:
        number = Decimal(str(value if value not in (None, "") else 0).strip()).quantize(_CENT)
    except (InvalidOperation, ValueError) as exc:
        raise BusinessEditError("借方、贷方要写数字") from exc
    if number < 0:
        raise BusinessEditError("借方、贷方不能是负数")
    return number


def normalize_journal_lines(value: Any) -> list[dict[str, Any]]:
    """日记账行：``[{account, debit|credit, party_type?, party?, reference_type?, reference_name?, advance?}]``。
    每行只写借或贷一边；借贷合计必须相等（不等 ERPNext 也不收，这里先说人话）。"""

    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise BusinessEditError("日记账至少两行：借哪个科目、贷哪个科目")
    out, debit_total, credit_total = [], Decimal(0), Decimal(0)
    for row in value:
        if not isinstance(row, dict) or not str(row.get("account") or "").strip():
            raise BusinessEditError("每一行都要写科目")
        debit, credit = _amount(row.get("debit")), _amount(row.get("credit"))
        if (debit > 0) == (credit > 0):
            raise BusinessEditError("每一行只写借方或贷方其中一边，且大于 0")
        line = {"account": str(row["account"]).strip(), "debit": format(debit, "f"), "credit": format(credit, "f")}
        party_type, party = str(row.get("party_type") or "").strip(), str(row.get("party") or "").strip()
        if party_type or party:
            if party_type not in _PARTY_TYPES or not party:
                raise BusinessEditError("往来行写客户（Customer）或供应方（Supplier）和它的编号")
            line.update(party_type=party_type, party=party)
        reference_type, reference_name = str(row.get("reference_type") or "").strip(), str(row.get("reference_name") or "").strip()
        if reference_type or reference_name:
            if reference_type not in _REFERENCE_TYPES or not reference_name or not party:
                raise BusinessEditError("冲单的行要写往来方，单据类型只能是销售单、采购应付单、收付款单或日记账")
            line.update(reference_type=reference_type, reference_name=reference_name)
        if row.get("advance") is True:
            if not party or reference_name:
                raise BusinessEditError("预付、预收行要写往来方，不冲具体单据")
            line["advance"] = True
        debit_total += debit
        credit_total += credit
        out.append(line)
    if debit_total != credit_total:
        raise BusinessEditError(f"借方合计 {debit_total:,.2f} 和贷方合计 {credit_total:,.2f} 不相等")
    return out


def _lines_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for row in doc.get("accounts") or ():
        line = {"account": row.get("account"), "debit": row.get("debit_in_account_currency") or row.get("debit"),
                "credit": row.get("credit_in_account_currency") or row.get("credit")}
        if row.get("party"):
            line.update(party_type=row.get("party_type"), party=row.get("party"))
        if row.get("reference_name"):
            line.update(reference_type=row.get("reference_type"), reference_name=row.get("reference_name"))
        if str(row.get("is_advance") or "") == "Yes":
            line["advance"] = True
        rows.append(line)
    return normalize_journal_lines(rows)


async def _own_journal(erp, name: str) -> dict[str, Any] | None:
    rows = await erp.list("Journal Entry", fields=["name", "docstatus", "bizhub_source_key"], filters=[["name", "=", name]])
    if not rows or int(rows[0]["docstatus"]) != 1 or not str(rows[0].get("bizhub_source_key") or "").startswith(_KEY_PREFIX):
        return None
    return await erp.get("Journal Entry", name)


class JournalReader:
    table = "erp_journal_entry"
    header_model = None
    fields = JOURNAL_FIELDS

    def field_kind(self, name: str) -> str:
        return self.fields[name]

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        from backend.kernel.runtime.public import is_preview_only

        from .erpnext_ledger import Ledger

        ref = str(ref)
        if is_preview_only() and ref in (_PREVIEWED.get() or {}):
            return dict(_PREVIEWED.get()[ref])
        ledger = Ledger.open()
        try:
            doc = await _own_journal(ledger.erp, ref)
        finally:
            await ledger.close()
        if doc is None:
            return None
        return {"posting_date": str(doc.get("posting_date"))[:10], "opening": doc.get("is_opening") == "Yes",
                "journal_lines": _lines_of(doc)}


async def _create_journal(db: Any, values: dict[str, Any], *, reason: str, actor: str) -> str:
    from backend.kernel.runtime.public import is_preview_only

    from .erpnext_ledger import Ledger

    lines = normalize_journal_lines(values.get("journal_lines"))
    opening = bool(values.get("opening"))
    posting = str(values["posting_date"])[:10]
    content = {"posting_date": posting, "opening": opening, "lines": lines}
    key = _KEY_PREFIX + hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    ledger = Ledger.open()
    try:
        doc = {"company": ledger.config.company, "posting_date": posting, "set_posting_time": 1,
               "voucher_type": "Opening Entry" if opening else "Journal Entry", "is_opening": "Yes" if opening else "No",
               "user_remark": f"{actor}：{reason}", "bizhub_source_key": key,
               "accounts": [{"account": line["account"], "debit_in_account_currency": float(line["debit"]),
                             "credit_in_account_currency": float(line["credit"]),
                             **({"party_type": line["party_type"], "party": line["party"]} if line.get("party") else {}),
                             **({"reference_type": line["reference_type"], "reference_name": line["reference_name"]}
                                if line.get("reference_name") else {}),
                             **({"is_advance": "Yes"} if line.get("advance") else {})} for line in lines]}
        created = await ledger._run([{"ref": "journal", "op": "submit", "doctype": "Journal Entry", "doc": doc}])
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await ledger.close()
    name = str(created.get("journal") or "")
    if is_preview_only():
        _PREVIEWED.set({**(_PREVIEWED.get() or {}), name: {"posting_date": posting, "opening": opening, "journal_lines": lines}})
    return name


async def _void_journal(db: Any, ref: Any, *, reason: str, actor: str) -> None:
    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        doc = await _own_journal(ledger.erp, str(ref))
        if doc is None:
            raise BusinessEditError("只能作废本入口建的、还有效的调整凭证")
        target = {"doctype": "Journal Entry", "name": doc["name"]}
        await ledger._run([{"op": "cancel", **target, "require_active": True, "expected_modified": str(doc.get("modified") or "")},
                           {"op": "comment", **target, "note": f"{actor}（{reason}）：作废调整凭证"}])
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await ledger.close()


def journal_dataset() -> DatasetSpec:
    return DatasetSpec(
        key="sales_money.journal_entry", rows=JournalReader(), row_prefix=JournalReader.table, ref_rows=True,
        allowed_fields=frozenset(), create_fields=frozenset(JOURNAL_FIELDS),
        create_required_fields=frozenset({"posting_date", "journal_lines"}),
        field_kinds=JOURNAL_FIELDS, row_field_kinds={"journal_lines": {"debit": "number", "credit": "number"}},
        field_labels_zh={"posting_date": "记账日期", "opening": "期初凭证", "journal_lines": "借贷行（科目、借、贷、往来方、冲哪张单）"},
        owner_create=_create_journal, owner_void=_void_journal, allow_manual_create=True,
        label_zh="往来与期初调整凭证（ERPNext 日记账）", write_permissions=("sales.write",),
        risk_label="新建一张 ERPNext 日记账并提交（借贷相等，科目、往来、冲单由 ERPNext 核）；只能作废本入口建的凭证，不改内容。",
        agent_hint="新建：posting_date、opening（期初凭证填 true）、journal_lines=[{account, debit 或 credit, party_type, party, "
                   "reference_type, reference_name, advance}]，科目写 ERPNext 全名。理由写进凭证备注。作废：行号写本入口建的日记账单号。",
    )


__all__ = ["journal_dataset", "normalize_journal_lines"]
