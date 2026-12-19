"""采购应付直写后端入口。只转调用和证据，账记在 ERPNext。"""

from __future__ import annotations

from typing import Any, Mapping

METHODS = (
    "pay_supplier", "set_payment_allocations", "put_purchase_lines", "amend_purchase", "price_order",
    "set_received", "cancel", "put_vat_invoice", "set_vat_allocations", "purchase_receipt_candidates",
)


async def call(method: str, payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import call_ledger_method

    from .erpnext_ledger import Ledger

    if method not in METHODS:
        raise ValueError(f"procurement_money_method_unknown:{method}")
    preview = is_preview_only()
    return await call_ledger_method(
        Ledger.open, f"bizhub_erp.procurement_money.{method}", payload, preview=preview, db=db,
    )


async def pay_supplier(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("pay_supplier", payload, db=db)


async def set_payment_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_payment_allocations", payload, db=db)


async def put_purchase_lines(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("put_purchase_lines", payload, db=db)


async def purchase_receipt_candidates(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("purchase_receipt_candidates", payload, db=db)


async def amend_purchase(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("amend_purchase", payload, db=db)


async def price_order(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("price_order", payload, db=db)


async def set_received(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_received", payload, db=db)


async def cancel(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("cancel", payload, db=db)


async def put_vat_invoice(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    """``face_lines``：读单读出的票面货品行（原样交，写成账本票面行由共用口统一转）。
    ``correction``：所有者的更正（更正入口、所有者确认过的改读），同一张票要紧事实对不上也照改；
    不带时对不上就留原票、在“要你处理”里开一条待审（扩展包 ``money_common._keep_recorded_vat``）。"""
    from backend.modules.platform.operations.public import printed_face_lines

    faces = printed_face_lines(payload.get("face_lines"))
    return await call("put_vat_invoice", {key: value for key, value in payload.items() if key != "face_lines"}
                      | ({"face_lines": faces} if faces else {}), db=db)


async def set_vat_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_vat_allocations", payload, db=db)
