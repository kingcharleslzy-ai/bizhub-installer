"""Enterprise parameters contributed through the active logistics.policy capability."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class ReceivingRule:
    policy: str
    evidence_party_role: str
    display_party_fallback: str
    signature_fields: tuple[str, ...]
    min_history_threshold: str
    next_day_threshold: str
    business_kind: str
    business_summary: str
    manual_selectable: bool
    schema_version: str
    source_type: str
    confidence: str
    headline: str
    import_reason: str
    receipt_note: str
    event_id_field: str
    signature_incomplete: str
    signature_not_formal: str
    waybill_occupied: str
    receipt_readback_failed: str

    def __post_init__(self):
        supported = {"sender_name", "sender_phone_masked", "sender_address", "receiver_name",
                     "receiver_phone_masked", "receiver_address", "cargo_name"}
        fields = set(self.signature_fields)
        if not fields or not fields <= supported or len(fields) != len(self.signature_fields):
            raise ValueError("invalid receiving signature fields")


@dataclass(frozen=True)
class ExternalRoute:
    sender: str = ""
    recipient: str = ""
    address: str = ""
    headline: str = ""
    check_phone: str = ""
    fallback_phones: tuple[str, ...] = ()


@dataclass(frozen=True)
class NoWaybillPolicy:
    text_markers: tuple[str, ...] = ()
    exempt_customers: tuple[str, ...] = ()
    owner_confirmation_comment: str = "物流要求：无需快递单号（所有者确认）"
    owner_confirmation_replies: tuple[str, ...] = (
        "结案，原因：确认这单无需快递单号",
        "确认无需快递单号（客户自提或专车，结案）",
    )


@dataclass(frozen=True)
class LogisticsTerms:
    stock_out: str = "stock_out"
    stock_summary: str = "外加工"
    stock_label: str = "库存外发"
    stock_document_label: str = "库存凭证"
    stock_source: str = "stock_event"
    stock_event_key: str = "stock_event_id"
    stock_prefixes: tuple[str, ...] = ()
    subcontract_out: str = "subcontract_out"
    subcontract_back: str = "subcontract_back"
    subcontract_product_field: str = "item_name"
    subcontract_unit: str = "件"
    return_item_identifier: str = "item_code"
    subcontract_summary: str = "委外加工"
    subcontract_label: str = "委外外发"
    subcontract_source: str = "subcontract_order"
    subcontract_parsed: str = "subcontract_outbound"
    external_parsed: str = ""
    default_goods: str = "货品"
    purposes: dict = field(default_factory=dict)
    receiving_headlines: dict = field(default_factory=dict)


async def _no_rows(*args, **kwargs):
    return []


async def _no_result(*args, **kwargs):
    return None


async def _no_signed_returns(db, **kwargs):
    return {"advanced": 0, "return_case_ids": [], "reconciled_case_ids": []}


async def _standard_labels(db, ids):
    from backend.modules.master_data.public import read_resource_names

    return await read_resource_names(db, resource_kind="party", resource_ids=ids)


async def _standard_resolve(db, domain, text, **options):
    from backend.modules.master_data.public import lookup, run_standard_read

    return await run_standard_read(db, lambda conn: lookup.resolve(conn, domain, text, **options))


@dataclass(frozen=True)
class LogisticsPolicy:
    receiving_attribution_rules: tuple[ReceivingRule, ...] = ()
    receiving_address_keywords: tuple[str, ...] = ()
    sales_shipping_group: str = ""
    external_route: ExternalRoute = ExternalRoute()
    no_waybill: NoWaybillPolicy = field(default_factory=NoWaybillPolicy)
    attention: dict = field(default_factory=dict)
    threshold_defaults: dict = field(default_factory=dict)
    sync_health_hint: str = "确认本机采集任务和同步状态文件是否正常"
    anomaly_start: str = "1970-01-01"
    terms: LogisticsTerms = field(default_factory=LogisticsTerms)
    display_goods: Callable | None = None
    stock_party_role: str = ""
    stock_events: Callable = _no_rows
    subcontract_rows: Callable = _no_rows
    latest_outbound: Callable = _no_result
    party_names_for_role: Callable = _no_rows
    party_labels: Callable = _standard_labels
    resolve_party: Callable = _standard_resolve
    return_deliveries: Callable = _no_rows
    sync_signed_returns: Callable = _no_signed_returns
    refresh_return_mail: Callable = _no_result

    def __post_init__(self):
        # A source/role identifies the stored evidence, a summary identifies a manual selection.
        for field in ("policy", "source_type", "evidence_party_role", "business_summary"):
            values = {getattr(rule, field) for rule in self.receiving_attribution_rules}
            if len(values) != len(self.receiving_attribution_rules):
                raise ValueError(f"ambiguous receiving rule: {field}")

    @property
    def manual_rules(self):
        return {rule.business_summary: rule for rule in self.receiving_attribution_rules if rule.manual_selectable}


def assemble_logistics_policy(registry) -> LogisticsPolicy:
    found = []
    for module in registry.payload.get("modules", []):
        capability = f"logistics.policy.{module['module_id']}"
        if capability in (module.get("capabilities") or {}).get("provides", []):
            policy = registry.resolve_capability(capability, "logistics_policy_contribution")()
            if not isinstance(policy, LogisticsPolicy):
                raise ValueError(f"logistics_policy_provider_mismatch:{module['module_id']}")
            found.append(policy)
    if len(found) > 1:
        raise ValueError(f"logistics_policy_provider_count:{len(found)}")
    return found[0] if found else LogisticsPolicy()


_POLICY: LogisticsPolicy | None = None
_REGISTRY: Any = None


def logistics_policy() -> LogisticsPolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_logistics_policy(registry)
        _REGISTRY = registry
    return _POLICY
