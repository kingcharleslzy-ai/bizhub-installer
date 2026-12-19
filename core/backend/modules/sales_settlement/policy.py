"""收款、开票、分摊的客户规则挂钩。

通用流程只认这里声明的口子。客户在自己的模块里交一份策略进来，经运行登记表的
``sales_settlement.policy.<模块号>`` 能力取到；必须恰好一家提供，否则拒绝运行。

口子分两类：
- 客户规则：哪些订单算正式销售、应收怎么估、货品家族和规格写法、本公司是谁、
  按客户角色开关的结算方式。
- 还放在客户模块里的通用小工具（写入日期、阈值、税票是否有效、发票号写法）。
  它们挪进通用层后，就从这里删掉对应口子，改为直接引用。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import date
from typing import Any, Callable, Mapping


CAPABILITY_PREFIX = "sales_settlement.policy."
CONTRIBUTION_SYMBOL = "sales_settlement_policy_contribution"


async def _no_plan_item(db: Any, line: dict[str, Any]) -> dict[str, Any] | None:
    return None


async def _no_plan_lines(db: Any, lines: Any) -> dict[int, Any]:
    return {}


def _line_spec(line: Mapping[str, Any]) -> str:
    return str(line.get("spec") or "")


async def _keep_invoice_customer(db: Any, *, payload: dict[str, Any], source_scope: str) -> None:
    return None


def _plan_entry_rate(entry, quantity, unit, rate, supplement):
    return rate, None


@dataclass(frozen=True)
class SalesSettlementPolicy:
    # 按键名读这家客户的结算阈值（容差、默认税率、重复收款窗口等）。
    threshold: Callable[[str], Any]
    # 带默认值读阈值：(键名, 默认值) → 值。
    threshold_or_default: Callable[[str, Any], Any]
    # 单笔金额的精度与上限。
    money_spec: Callable[[], Any]

    # 客户规则
    formal_sales_linkage_predicate: Callable[[Any], Any]
    is_formal_sales_linkage_order: Callable[[Any], bool]
    load_sales_customer_policy: Callable[..., Any]
    match_own_company: Callable[[Any], Any]
    load_sales_order_return_projections: Callable[..., Any]
    build_sales_order_return_projection: Callable[..., Any]
    load_sales_return_movements: Callable[..., Any]
    group_sales_return_movements: Callable[..., Any]
    build_issued_tax_invoice_resolution_map: Callable[..., Any]
    # 发票行与订单上能认出的货品家族；用来不把别的货算进这张票。
    product_families: Callable[[Any], set[str]]
    # 按克计价、不能与按件开票行对上的货品编号。
    piece_excluded_product_ids: Callable[..., Any]
    canonicalize_spec_text: Callable[[Any], Any]
    resolve_master_data: Callable[..., Any]
    unit_code: Callable[..., Any]

    # 还放在客户模块里的通用小工具
    business_write_now: Callable[[], Any]
    resolve_write_time: Callable[..., Any]
    write_date_input: Callable[..., Any]
    document_write_date: Callable[..., Any]
    owner_write_date: Callable[..., Any]
    tax_invoice_is_effective: Callable[..., bool]
    canonical_invoice_number: Callable[[Any], str]
    # 读单发货：企业负责整理原报、识别货品与批次，并给出随发货单记录的提醒。
    prepare_shipment: Callable[..., None]
    close_shipment_master_data: Callable[..., Any]
    shipment_invoice_conflict: Callable[..., Any]
    shipment_identity_error: Callable[..., Any]
    restore_shipment_batches: Callable[..., None]
    shipment_outbound_conflicts: Callable[..., Any]
    shipment_reported_attention: Callable[..., Any]
    # 沿用单据负责方对人工更正和内核阻断的判定。
    confirmed_correction_of: Callable[..., bool]
    document_violation_error: Callable[..., Any]
    # 原单没写交期时，可按收单时刻补交期和依据；企业没给或收单时刻不明时沿用下单日。
    default_plan_delivery_date: Callable[[Any], tuple[date | None, str | None]] = lambda _ordered_at: (None, None)
    # 从归一的销售明细取已选的订单号、NUM 和实发量，按明细下标返回；发货挂接用原生订单行核对。
    sales_plan_lines: Callable[..., Any] = _no_plan_lines
    # 计划行在订单上记哪个货品 {"item_code", "item_name", "uom", "conversion_factor"}：要和发货单行同一个货品、单位、换算，
    # 发货单行才挂得上订单行（ERPNext 核这三样）。企业不给就按销售货品记。
    plan_entry_rate: Callable[..., Any] = _plan_entry_rate
    plan_order_item: Callable[..., Any] = _no_plan_item
    # 一条销售行在库存里是哪个货品键（不分块号的货，如片按规格）：出货价目提示按它认发货单行，必须和库存写口那条移动的
    # 货品键同一个写法（别名、家族归一由企业给）。企业不给就按销售行的规格原文。
    shipment_price: Callable[[Mapping[str, Any]], Mapping[str, Any]] = lambda _line: {}
    stock_item_key: Callable[[Mapping[str, Any]], str] = _line_spec
    stock_spec_key: Callable[[Any], str] = str
    # 读单开票前按买方名认出唯一正式客户、把客户号补进 payload（企业主数据的认人做法）。企业不给就只认 payload 里已有的客户号，
    # 没有客户号照样拦下。
    close_invoice_customer: Callable[..., Any] = _keep_invoice_customer
    # 临时，切换当天删：企业客户页只读适配和已确认期初参数。
    statement_layouts: tuple[dict[str, Any], ...] = ()
    # 按总数核的客户对账单（企业给读法，如客户自己的收货表）：读得出就返回 {"customer": 原生客户名, "rows": [每行
    # product、quantity_g（可开票数量）、receive_date、waybill_no、po_number…]}，读不出回 None，再按上面的版式逐笔核。
    statement_totals_sheet: Callable[..., Any] | None = None
    # 这种对账单的货品对上我方哪个货品（按原生货品名）：返回和表上同一个货品键，对不上回 None。
    statement_totals_product: Callable[[str], Any] = lambda _name: None
    statement_spec_key: Callable[[Any], str] = str
    statement_date_tolerance_days: Callable[[], Any] = lambda: 0
    # 数量金额都相同的“同一笔”可放宽到的日期差（只用来在同身份候选里挑，不放宽身份）。
    statement_twin_date_tolerance_days: Callable[[], Any] = lambda: 0
    # 起算日前一天的期初应收（账本按期初开账）：每家一行，写明金额、由它代表的起算日前老出货行、哪笔收款付的（银行实收）、
    # 哪几张税票挂的、依据。见 ``opening_receivables``；企业没给就是没有。
    opening_receivables: tuple[Any, ...] = ()
    # 货品挂的原生分组（企业参数，和库存、采购同一份；按 ``platform.operations.item_group_for`` 认）。企业没给就是空。
    item_groups: Callable[[], Mapping[str, Any]] = dict
    # 客户默认价（进 ERPNext 默认销售价目表的 Item Price）：每行客户（空＝通用价）、库存货品编号、未税基价、
    # 起用日期、依据。见 ``customer_prices``；企业没给就是没有。
    customer_prices: tuple[Any, ...] = ()
    # 客户上的结算设置（扩展包客户栏，如现结）：每行客户、{栏: 值}、依据。见 ``customer_settings``；企业没给就是没有。
    customer_settings: tuple[Any, ...] = ()
    # 销售明细里对应原生批号的字段。
    shipment_batch_field: str = "batch_no"
    # 销售行交给企业计价时的明细字段和配行提示里的批次称呼。
    shipment_items_field: str = "items"
    shipment_batch_label: str = "批次"
    # 搬迁时保存在原生发货行上的旧明细表名。没有对应表时直接用原生行号。
    legacy_shipment_item_table: str = ""
    # 发货单说明栏允许的免运单物流要求词表（通用默认不含具体承运商名；企业配置可追加如“不走顺丰”）。
    no_waybill_requirements: tuple[str, ...] = ("自提", "别家快递", "无需快递单号")
    # 读单物流要求代码 -> 说明栏中文词表映射。
    no_waybill_requirement_labels: Mapping[str, str] = field(default_factory=lambda: {
        "pickup": "自提",
        "other_carrier": "别家快递",
    })


def assemble_settlement_policy(registry: Any) -> SalesSettlementPolicy:
    found: list[SalesSettlementPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, SalesSettlementPolicy):
            raise ValueError(f"sales_settlement_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) != 1:
        raise ValueError(f"sales_settlement_policy_provider_count:{len(found)}")
    missing = [item.name for item in fields(SalesSettlementPolicy) if getattr(found[0], item.name) is None]
    if missing:
        raise ValueError(f"sales_settlement_policy_slot_missing:{','.join(missing)}")
    return found[0]


_POLICY: SalesSettlementPolicy | None = None
_HOST: Any = None


def settlement_policy() -> SalesSettlementPolicy:
    global _POLICY, _HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _POLICY is None or _HOST is not host:
        _POLICY = assemble_settlement_policy(host.registry)
        _HOST = host
    return _POLICY


__all__ = ["SalesSettlementPolicy", "assemble_settlement_policy", "settlement_policy"]
