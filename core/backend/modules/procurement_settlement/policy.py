"""采购发票、付款、分摊的客户规则挂钩。

通用流程只认这里声明的口子。客户在自己的模块里交一份策略进来，经运行登记表的
``procurement_settlement.policy.<模块号>`` 能力取到；必须恰好一家提供，否则拒绝运行。

口子分两类：
- 客户规则：主数据怎么认（往来方、物料、单位、写法词表）、缺供应方时怎么登记、
  发票除普通采购和费用外还能转给哪些客户模块。
- 还放在客户模块里的通用小工具（写入日期、税票是否有效）。它们挪进通用层后，
  就从这里删掉对应口子，改为直接引用。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date
from types import SimpleNamespace
from typing import Any, Callable, Mapping

_EXTERNAL_PURCHASE_SOURCE = "external_purchase"
_DEFAULT_INVENTORY_EFFECTS = frozenset({"none", "material_inventory_inbound"})


async def _default_resolve_material_name(
    db: Any, domain: str, raw_text: str = "", *, entity_id: int | None = None, source_scope: str = "",
) -> Any:
    from backend.modules.master_data.public import entity_record, resolve

    if entity_id is not None:
        record = await entity_record(db, domain, int(entity_id))
        if record is None:
            raise ValueError(f"{domain}#{entity_id} not found")
        return SimpleNamespace(entity_id=int(record.entity_id), label=str(record.canonical_name))
    resolution = await resolve(db, domain, raw_text, context={"source_scope": source_scope})
    if not resolution.resolved or resolution.entity_id is None:
        raise ValueError(f"{domain} '{raw_text}' unresolved")
    record = await entity_record(db, domain, int(resolution.entity_id))
    label = str(record.canonical_name) if record is not None else str(raw_text).strip()
    return SimpleNamespace(entity_id=int(resolution.entity_id), label=label)


async def _default_normalize_purchase_batch_entries(
    _db: Any, payload: dict[str, Any],
) -> tuple[list[tuple[int, dict[str, Any], str, str, Any]], dict[str, Any] | None]:
    normalized_entries: list[tuple[int, dict[str, Any], str, str, Any]] = []
    for index, entry in enumerate(payload.get("entries") or [], start=1):
        if not isinstance(entry, dict):
            continue
        item_name = str(entry.get("item_name") or "").strip()
        if not item_name:
            continue
        material_source = str(entry.get("material_source") or "").strip() or _EXTERNAL_PURCHASE_SOURCE
        inventory_effect = str(entry.get("inventory_effect") or "").strip() or "none"
        if material_source != _EXTERNAL_PURCHASE_SOURCE:
            return [], {"type": "procurement_batch", "created": 0,
                        "error": "invalid_procurement_material_source", "entry_index": index}
        if inventory_effect not in _DEFAULT_INVENTORY_EFFECTS:
            return [], {"type": "procurement_batch", "created": 0,
                        "error": "invalid_procurement_inventory_effect", "entry_index": index}
        normalized_entries.append((index, entry, material_source, inventory_effect, None))
    return normalized_entries, None


async def _default_apply_purchase_stock_defaults(
    _db: Any, lines: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
    return tuple(lines), {}


def _default_validate_purchase_stock_doc(_doc: Any) -> list[Any]:
    return []


def _default_purchase_batch_moves(_doc: Any) -> list[Any]:
    return []


CAPABILITY_PREFIX = "procurement_settlement.policy."
CONTRIBUTION_SYMBOL = "procurement_settlement_policy_contribution"


@dataclass(frozen=True)
class ProcurementSettlementPolicy:
    # 客户规则
    resolve_master_data: Callable[..., Any]
    search_master_data: Callable[..., Any]
    project_master_data_names: Callable[..., Any]
    unit_code: Callable[..., Any]
    # 按原话认往来方角色（供应方/加工方等）。
    party_roles_for_wording: Callable[..., Any]
    preview_master_data_write_intent: Callable[..., Any]
    apply_master_data_write_intent: Callable[..., Any]
    # 车间写法里的内包装、外包装单位词表：() → (内包装词, 外包装词)。
    unit_word_lists: Callable[[], tuple[tuple[str, ...], tuple[str, ...]]]
    # 一张发票必须走哪条路（普通采购、费用或转给客户模块）。
    invoice_required_route: Callable[..., Any]
    # 发票可转交的客户模块：路由名 → 接手模块名（如 {"processing": "processing"}）。
    invoice_route_targets: Mapping[str, str]
    # 委外加工费挂委外单：每类委外单据一份（``subcontract_fees.SubcontractFeePolicy``），没有就给空元组。
    subcontract_fees: tuple[Any, ...]
    # 单据未结清提醒开关（``trade_core.OutstandingReminderSwitch``）：企业自己的配置，状态始终显示，只管报不报值班台。
    outstanding_reminder: Any

    # 还放在客户模块里的通用小工具
    resolve_write_time: Callable[..., Any]
    document_write_date: Callable[..., Any]
    owner_write_date: Callable[..., Any]
    tax_invoice_is_effective: Callable[..., bool]
    # 判税票作废/异常的状态词、风险词：() → (状态词, 风险词)。
    ineffective_tax_invoice_tokens: Callable[[], tuple[Any, Any]]

    # 读单企业规则。通用写口仍负责原生单据、挂接和同源重送。
    message_write_date: Callable[..., Any]
    structure_invoice: Callable[..., Any]
    structure_payment_evidence: Callable[..., Any]
    payment_evidence_requirements: Callable[..., tuple[str, bool]]
    payment_currencies: tuple[str, ...]
    cash_payment_note: str
    subcontract_fee_link_start_date: date
    fee_outbounds: Callable[..., Any]
    fee_agreement: Callable[..., Any]
    purchase_stock_weights: Callable[..., Any]
    prepare_purchase_stock: Callable[..., Any]
    purchase_stock_result: Callable[..., dict[str, Any]]
    receipt_item_mismatch_message: str
    receipt_match_description: str

    # 付款要挂到采购行的起算日（ISO 日期）：之前的付款只在供应方层面冲减欠款、标“期初前”；空串表示不分期初。
    payment_line_link_start_date: str = ""
    # 采购货品挂哪个原生分组的企业参数（格式见共用 ERPNext 客户端 ``item_group_for``）；空表示照 ERPNext 默认组。
    item_groups: Callable[[], Mapping[str, Any]] = dict
    # 采购单据 Owner 的企业库存/主数据扩展挂钩：默认保持纯通用行为，企业按需注入专属库存口径。
    resolve_material_name: Callable[..., Any] = _default_resolve_material_name
    normalize_purchase_batch_entries: Callable[..., Any] = _default_normalize_purchase_batch_entries
    apply_purchase_stock_defaults: Callable[..., Any] = _default_apply_purchase_stock_defaults
    validate_purchase_stock_doc: Callable[..., Any] = _default_validate_purchase_stock_doc
    purchase_batch_moves: Callable[..., Any] = _default_purchase_batch_moves
    purchase_batch_item_kinds: frozenset[str] = frozenset()


def assemble_procurement_settlement_policy(registry: Any) -> ProcurementSettlementPolicy:
    found: list[ProcurementSettlementPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, ProcurementSettlementPolicy):
            raise ValueError(f"procurement_settlement_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) != 1:
        raise ValueError(f"procurement_settlement_policy_provider_count:{len(found)}")
    missing = [item.name for item in fields(ProcurementSettlementPolicy) if getattr(found[0], item.name) is None]
    if missing:
        raise ValueError(f"procurement_settlement_policy_slot_missing:{','.join(missing)}")
    return found[0]


_POLICY: ProcurementSettlementPolicy | None = None
_HOST: Any = None


def procurement_settlement_policy() -> ProcurementSettlementPolicy:
    global _POLICY, _HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _POLICY is None or _HOST is not host:
        _POLICY = assemble_procurement_settlement_policy(host.registry)
        _HOST = host
    return _POLICY


__all__ = [
    "ProcurementSettlementPolicy",
    "assemble_procurement_settlement_policy",
    "procurement_settlement_policy",
]
