"""Bounded, read-only context data access for Business Agent semantic.

The model can only request a named capability.  This server-side module owns
validation, table access, row/field limits, and redaction.  It never exposes a
database handle, arbitrary SQL, shell, files, protected media, or a writer.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.profile_registry import RuntimeRegistryError
from backend.kernel.runtime.public import identifier_grammar, is_customer_po_number
from backend.modules.platform.agent_attention.public import attention_policy
from backend.modules.trade_core.public import TradeRuleError
from .agent_host import get_business_write_owner
from .business_agent_registry import formal_relation_types_by_agent
from .compiler_policy import compiler_policy

from backend.kernel.runtime.public import DecimalSpec, quantize_decimal

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)


MAX_RESULT_ROWS = 10


def agent_owner_preview_anchors() -> dict[str, set[str]]:
    """Owner-preview anchor fields each enabled agent role declares."""

    from .agent_host import installed_agent_host

    return {
        name: set(role.owner_preview_anchors)
        for name, role in installed_agent_host().contracts.roles.items()
        if role.owner_preview_anchors
    }


class BusinessAgentContextToolError(RuntimeError):
    """A model requested an unsupported or unbounded context operation."""


def _extension(slot: str) -> Any:
    """The customer's registered extension for a generic relation read; ``None`` when none is enabled."""

    policy = compiler_policy().context_data
    return getattr(policy, slot) if policy.provided(slot) else None


async def _generic_read(capability: str, symbol: str, *args: Any, **kwargs: Any) -> Any:
    """Call the enabled generic module's bounded read; its rule rejections keep their codes."""

    from .agent_host import installed_agent_host

    try:
        reader = installed_agent_host().registry.resolve_capability(capability, symbol)
    except RuntimeRegistryError as exc:
        raise BusinessAgentContextToolError(f"generic_module_not_enabled:{capability}") from exc
    try:
        return await reader(*args, **kwargs)
    except TradeRuleError as exc:
        raise BusinessAgentContextToolError(str(exc)) from exc


async def _mail_thread_message_ids(db: AsyncSession, *, message_id: int) -> set[int]:
    """Same-conversation mail ids through the enabled mail channel; none without a channel."""

    factory = attention_policy().mail_channel
    channel = factory() if factory is not None else None
    if channel is None or channel.thread_message_ids is None:
        return set()
    return set(await channel.thread_message_ids(db, message_id=message_id))


def _only_keys(arguments: dict[str, Any], allowed: set[str]) -> None:
    unexpected = sorted(str(key) for key in arguments if str(key) not in allowed)
    if unexpected:
        raise BusinessAgentContextToolError(
            f"context_request_arguments_not_allowed:{','.join(unexpected)}"
        )


def _bounded_text(value: Any, *, field: str, max_length: int = 200) -> str:
    text = str(value or "").strip()
    if not text:
        raise BusinessAgentContextToolError(f"context_request_missing:{field}")
    if len(text) > max_length:
        raise BusinessAgentContextToolError(f"context_request_too_long:{field}")
    return text


def _bounded_int(value: Any, *, field: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise BusinessAgentContextToolError(f"context_request_invalid:{field}") from exc
    if parsed <= 0:
        raise BusinessAgentContextToolError(f"context_request_invalid:{field}")
    return parsed


def _allocate_nested_row_budget(
    groups: list[list[Any]],
    *,
    limit: int,
) -> list[list[Any]]:
    """Round-robin nested rows so parent + nested rows stay within one limit."""

    selected = [[] for _ in groups]
    remaining = max(0, int(limit))
    offset = 0
    while remaining:
        added = False
        for index, group in enumerate(groups):
            if offset >= len(group) or remaining <= 0:
                continue
            selected[index].append(group[offset])
            remaining -= 1
            added = True
        if not added:
            break
        offset += 1
    return selected


def _within_row_budget(result: dict[str, Any], *, limit: int) -> dict[str, Any]:
    """A provider's result families share one row budget.

    Each single record (a mapping value) costs one row; list families are
    trimmed round-robin in the provider's key order, so no family starves.
    Other values pass through unchanged.
    """

    singles = sum(1 for value in result.values() if isinstance(value, dict))
    keys = [key for key, value in result.items() if isinstance(value, list)]
    selected = _allocate_nested_row_budget(
        [list(result[key]) for key in keys],
        limit=limit - singles,
    )
    return {**result, **dict(zip(keys, selected))}


async def _master_data_candidates(
    db: AsyncSession,
    *,
    agent_name: str,
    arguments: dict[str, Any],
    source_scope: str,
) -> dict[str, Any]:
    policy = compiler_policy().context_data
    _only_keys(arguments, {"domain", "raw_text", "role"})
    domain = _bounded_text(arguments.get("domain"), field="domain", max_length=40)
    if domain not in set(policy.AGENT_MASTER_DATA_DOMAINS().get(agent_name) or ()):
        raise BusinessAgentContextToolError(f"master_data_domain_not_allowed:{domain}")
    raw_text = _bounded_text(arguments.get("raw_text"), field="raw_text")
    # The same unified resolver the Owners use decides the identity; the
    # candidate list is its evidence, so the Agent never sees a second rule.
    resolution = await policy.resolve_master_data(
        db,
        domain,
        raw_text,
        role=str(arguments.get("role") or "")[:80] or None,
        context={"source_scope": source_scope},
    )
    return {
        "domain": domain,
        "raw_text": raw_text,
        "candidates": list(resolution.candidates)[:MAX_RESULT_ROWS],
        "resolution": {
            "status": resolution.status,
            "entity_id": resolution.entity_id,
            "label": resolution.label,
            "method": resolution.method,
        },
        "requires_agent_selection": not resolution.resolved,
    }


async def _owner_match_preview(
    db: AsyncSession,
    *,
    agent_name: str,
    record_type: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    anchor_fields = ("crystal_id", "reference", "sales_order_id", "waybill_no")
    _only_keys(arguments, {"record_type", *anchor_fields})
    requested_type = str(arguments.get("record_type") or record_type).strip()
    if not requested_type or requested_type != record_type:
        raise BusinessAgentContextToolError("owner_preview_record_type_scope_mismatch")
    anchors = [key for key in anchor_fields if arguments.get(key) is not None]
    if len(anchors) != 1:
        raise BusinessAgentContextToolError("owner_preview_requires_one_exact_anchor")
    selected_anchor, = anchors
    if selected_anchor not in agent_owner_preview_anchors().get(
        agent_name,
        set(),
    ):
        raise BusinessAgentContextToolError(
            f"owner_preview_anchor_not_allowed_for_agent:{agent_name}:{selected_anchor}"
        )
    owner = get_business_write_owner(requested_type)
    result: dict[str, Any] = {
        "record_type": requested_type,
        "owner": owner.canonical_writer if owner is not None else None,
        "writer_available": owner is not None,
        "matches": {},
    }
    if arguments.get("crystal_id"):
        crystal_id = _bounded_text(arguments.get("crystal_id"), field="crystal_id", max_length=50)
        policy = compiler_policy().context_data
        reader = policy.for_record("growth_lift_candidates", requested_type) or policy.crystal_owner_matches
        matches = await reader(
            db, crystal_id=crystal_id, limit=MAX_RESULT_ROWS,
        )
        result["matches"]["crystal"] = _within_row_budget(matches, limit=MAX_RESULT_ROWS)
    if selected_anchor == "reference":
        raw_reference = arguments["reference"]
        if not isinstance(raw_reference, dict) or set(raw_reference) != {"doctype", "name", "line"}:
            raise BusinessAgentContextToolError("context_request_invalid:reference")
        reference = {key: _bounded_text(value, field=f"reference.{key}", max_length=140)
                     for key, value in raw_reference.items()}
        result["matches"]["sales_order"] = await _generic_read(
            "sales.order", "read_order_preview", db, reference=reference,
        )
    if arguments.get("sales_order_id") is not None:
        order_id = _bounded_int(arguments["sales_order_id"], field="sales_order_id")
        result["matches"]["sales_order"] = await _generic_read(
            "sales.order", "read_order_preview", db, order_id=order_id,
        )
    if arguments.get("waybill_no"):
        waybill_no = _bounded_text(arguments.get("waybill_no"), field="waybill_no", max_length=80)
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
        capability = "logistics.owner-matches.read"
        if any(capability in (module.get("capabilities") or {}).get("provides", [])
               for module in registry.payload.get("modules", [])):
            reader = registry.resolve_capability(capability, "read_waybill_owner_matches")
            result["matches"]["waybill"] = await reader(db, waybill_no=waybill_no, limit=MAX_RESULT_ROWS)
        else:
            result["matches"]["waybill"] = {"available": False, "message": "本企业没有物流匹配读取功能"}
    return result


async def _formal_relation_candidates(
    db: AsyncSession,
    *,
    agent_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    policy = compiler_policy().context_data
    _only_keys(
        arguments,
        {
            "relation_type",
            "customer_party_id",
            "product_id",
            "product_spec_id",
            "business_date",
            "latest_on_or_before_date",
            "source_message_id",
            "source_channel",
            "event_id",
            "tracking_no",
            "item_code",
            "external_crystal_id",
            "event_date",
            "event_type",
            "weight_g",
            "vendor_party_id",
            "crystal_type",
            "procurement_id",
            "before_procurement_id",
            "supplier_party_id",
            "material_item_id",
            "furnace_no",
            "crystal_id",
            "target_spec",
            "returned_quantity",
            "recipient",
            "operator",
            "source_wechat_message_id",
            "source_wechat_message_ids",
            "po_number",
            "payment_amount",
            "payment_percentage",
            "activity_window_days",
            "batch_no",
            "bizhub_source_key",
        },
    )
    relation_type = str(arguments.get("relation_type") or "sales_order").strip()
    if relation_type not in formal_relation_types_by_agent().get(
        agent_name,
        (),
    ):
        raise BusinessAgentContextToolError(
            f"formal_relation_type_not_allowed_for_agent:{agent_name}:{relation_type}"
        )
    if relation_type == warehouse_event_relation_type():
        return await _warehouse_event_candidates(db, arguments=arguments, relation_type=relation_type)
    if relation_type == "coating_order":
        return await _coating_order_candidates(db, arguments=arguments)
    if relation_type == "procurement":
        return await _procurement_candidates(db, arguments=arguments)
    if relation_type == "growth_furnace":
        return await _growth_furnace_candidates(db, arguments=arguments)
    if relation_type == "processing_work":
        return await _processing_work_candidates(db, arguments=arguments)
    if relation_type == "sales_return_case":
        source_message_id = _bounded_int(
            arguments.get("source_message_id"),
            field="source_message_id",
        )
        source_channel = str(
            arguments.get("source_channel") or "mail"
        ).strip().casefold()
        if source_channel not in {"mail", "wechat"}:
            raise BusinessAgentContextToolError(
                "context_request_invalid:source_channel"
            )
        message_ids = {source_message_id}
        if source_channel == "mail":
            message_ids.update(await _mail_thread_message_ids(db, message_id=source_message_id))
        tracking_no = str(arguments.get("tracking_no") or "").strip()
        return await _generic_read(
            "sales.return-case", "read_return_case_candidates", db,
            source_channel=source_channel,
            source_id=str(source_message_id),
            thread_source_ids=sorted(str(value) for value in message_ids),
            tracking_no=(re.sub(r"[^A-Za-z0-9]+", "", tracking_no).upper() if tracking_no else None),
            po_number=str(arguments.get("po_number") or "").strip() or None,
            external_id=str(arguments.get("external_crystal_id") or "").strip() or None,
            extension=_extension("sales_relation_extension"),
            limit=MAX_RESULT_ROWS,
        )
    if relation_type != "sales_order":
        raise BusinessAgentContextToolError(
            f"formal_relation_type_not_allowed:{relation_type}"
        )
    external_crystal_id = str(
        arguments.get("external_crystal_id") or ""
    ).strip()
    if external_crystal_id:
        customer_party_id = arguments.get("customer_party_id")
        if customer_party_id is None:
            raise BusinessAgentContextToolError(
                "external_crystal_id_requires_customer_scope"
            )
        filters: dict[str, Any] = {
            "external_crystal_id": _bounded_text(
                external_crystal_id,
                field="external_crystal_id",
                max_length=80,
            ),
            "customer_party_id": _bounded_int(customer_party_id, field="customer_party_id"),
        }
        if arguments.get("source_wechat_message_id") is not None:
            filters["source_wechat_message_id"] = _bounded_int(
                arguments.get("source_wechat_message_id"),
                field="source_wechat_message_id",
            )
        return await _generic_read(
            "sales.order", "read_order_by_external_item", db, filters=filters,
            extension=_extension("sales_relation_extension"), limit=MAX_RESULT_ROWS,
        )
    latest_on_or_before_raw = arguments.get(
        "latest_on_or_before_date"
    )
    if latest_on_or_before_raw not in (None, ""):
        try:
            latest_on_or_before_date = date.fromisoformat(
                str(latest_on_or_before_raw)
            )
        except ValueError as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:latest_on_or_before_date"
            ) from exc
        customer_party_id = _bounded_int(
            arguments.get("customer_party_id"),
            field="customer_party_id",
        )
        target_spec = _bounded_text(
            arguments.get("target_spec"),
            field="target_spec",
            max_length=50,
        )
        returned_quantity = _bounded_int(
            arguments.get("returned_quantity"),
            field="returned_quantity",
        )
        scope: dict[str, Any] = {}
        if arguments.get("reference_no"):
            scope["original_order_reference"] = _bounded_text(arguments["reference_no"], field="reference_no", max_length=80)
        elif arguments.get("business_date"):
            scope["original_order_reference"] = str(arguments["business_date"])
        if arguments.get("tracking_no"):
            scope["tracking_no"] = _bounded_text(arguments["tracking_no"], field="tracking_no", max_length=80)
        return await _generic_read(
            "sales.return-case", "read_latest_capacity_sale", db,
            customer_party_id=customer_party_id, spec=target_spec, on_or_before=latest_on_or_before_date,
            returned_quantity_now=returned_quantity, filters=scope,
            extension=_extension("sales_relation_extension"),
        )
    filters = {}
    source_ids = [_bounded_int(value, field="source_wechat_message_ids")
                  for value in (arguments.get("source_wechat_message_ids") or [])[:MAX_RESULT_ROWS]]
    if source_ids:
        filters["source_wechat_message_ids"] = source_ids
    anchors = 0
    for key in ("batch_no", "bizhub_source_key"):
        if arguments.get(key):
            filters[key] = _bounded_text(arguments[key], field=key, max_length=140)
            anchors += 1
    tracking_scoped = False
    for key in ("customer_party_id", "product_id", "product_spec_id"):
        if arguments.get(key) is not None:
            filters[key] = _bounded_int(arguments.get(key), field=key)
            anchors += 1
    if arguments.get("source_wechat_message_id"):
        filters["source_wechat_message_ids"] = list(dict.fromkeys([
            _bounded_int(arguments["source_wechat_message_id"], field="source_wechat_message_id"), *source_ids]))
        anchors += 1
    elif source_ids:
        anchors += 1
    if arguments.get("source_message_id"):
        filters["source_message_id"] = _bounded_text(
            arguments.get("source_message_id"),
            field="source_message_id",
            max_length=120,
        )
        anchors += 1
    if arguments.get("po_number"):
        po_number = re.sub(
            r"[^0-9]+",
            "",
            _bounded_text(
                arguments.get("po_number"),
                field="po_number",
                max_length=40,
            ),
        )
        if not is_customer_po_number(po_number):
            raise BusinessAgentContextToolError(
                "context_request_invalid:po_number"
            )
        filters["po_number"] = po_number
        anchors += 1
        if arguments.get("weight_g") not in (None, ""):
            try:
                weight_g = Decimal(str(arguments.get("weight_g")))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise BusinessAgentContextToolError(
                    "context_request_invalid:weight_g"
                ) from exc
            if not weight_g.is_finite() or weight_g <= 0:
                raise BusinessAgentContextToolError(
                    "context_request_invalid:weight_g"
                )
            filters["weight_g"] = weight_g
            anchors += 1
    if arguments.get("tracking_no"):
        filters["tracking_no"] = re.sub(
            r"[^A-Za-z0-9]+",
            "",
            _bounded_text(
                arguments.get("tracking_no"),
                field="tracking_no",
                max_length=80,
            ),
        )
        anchors += 1
        tracking_scoped = True
    # An exact waybill is already the strongest bounded relation anchor.  The
    # candidate spec supplied by semantic inference may still be raw wording
    # (for example ``6*6*3镀膜``) while the formal order stores the canonical
    # spec (``6*6*3``).  Do not let that pre-normalized hint erase an otherwise
    # exact logistics relation; the compiler and Owner validate canonical
    # business identity after context retrieval.
    if arguments.get("target_spec") and not tracking_scoped:
        filters["target_spec"] = _bounded_text(
            arguments.get("target_spec"),
            field="target_spec",
            max_length=50,
        )
        anchors += 1
    if arguments.get("recipient") and not tracking_scoped:
        filters["recipient"] = _bounded_text(
            arguments.get("recipient"),
            field="recipient",
            max_length=160,
        )
        anchors += 1
    if arguments.get("business_date") and not tracking_scoped:
        try:
            filters["business_date"] = date.fromisoformat(str(arguments.get("business_date")))
        except ValueError as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:business_date"
            ) from exc
        if arguments.get("activity_window_days") is not None:
            # Same-name master-data candidates are probed for recent formal
            # activity: only records inside the window ending on the current
            # business_date count, so the caller keeps party-id scoping.
            filters["activity_window_days"] = _bounded_int(
                arguments.get("activity_window_days"),
                field="activity_window_days",
            )
        anchors += 1
    if anchors == 0:
        raise BusinessAgentContextToolError("formal_relation_requires_exact_scope")
    return await _generic_read(
        "sales_settlement.receipts", "read_sales_shipment_candidates", db, filters=filters,
        extension=_extension("sales_relation_extension"), limit=MAX_RESULT_ROWS,
    )


def warehouse_event_relation_type() -> str | None:
    """登记方声明的器具出入库事件关系类型名；提供模块没开（通用档案）就没有，不读空插槽。"""

    policy = compiler_policy().context_data
    if not policy.provided("warehouse_event_relation_type"):
        return None
    return policy.warehouse_event_relation_type or None


async def _warehouse_event_candidates(
    db: AsyncSession,
    *,
    arguments: dict[str, Any],
    relation_type: str,
) -> dict[str, Any]:
    """器具入出库正式关系候选：参数在这里有界校验，读取与克重/加工解释交登记的库存模块。"""

    reader = compiler_policy().context_data.warehouse_event_candidates
    filters: dict[str, Any] = {}
    anchors = 0
    if arguments.get("source_wechat_message_id") is not None:
        filters["source_message_id"] = _bounded_int(
            arguments.get("source_wechat_message_id"),
            field="source_wechat_message_id",
        )
    if arguments.get("event_id") is not None:
        filters["event_id"] = _bounded_int(arguments.get("event_id"), field="event_id")
        anchors += 1
    if arguments.get("tracking_no"):
        filters["tracking_no"] = _bounded_text(
            arguments.get("tracking_no"),
            field="tracking_no",
            max_length=100,
        )
        anchors += 1
    item_code = str(arguments.get("item_code") or "").strip()
    weight_g = arguments.get("weight_g")
    if item_code:
        filters["item_code"] = _bounded_text(item_code, field="item_code", max_length=80)
        anchors += 1
    elif weight_g not in (None, ""):
        try:
            filters["weight_g"] = float(weight_g)
        except (TypeError, ValueError) as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:weight_g"
            ) from exc
        anchors += 1
    for key in ("event_date", "business_date"):
        if arguments.get(key):
            try:
                filters[key] = date.fromisoformat(str(arguments.get(key)))
            except ValueError as exc:
                raise BusinessAgentContextToolError(
                    f"context_request_invalid:{key}"
                ) from exc
    if arguments.get("event_type"):
        filters["event_type"] = _bounded_text(
            arguments.get("event_type"),
            field="event_type",
            max_length=40,
        )
    if anchors == 0 and not (filters.get("event_type") and filters.get("business_date")):
        raise BusinessAgentContextToolError(
            "platinum_relation_requires_event_id_tracking_item_weight_or_dated_event_type"
        )
    candidates = await reader(db, limit=max(1, MAX_RESULT_ROWS // 2), **filters)
    selected = _allocate_nested_row_budget(
        [list(candidate["items"]) for candidate in candidates],
        limit=MAX_RESULT_ROWS - len(candidates),
    )
    for candidate, items in zip(candidates, selected):
        candidate["items"] = items
    return {"relation_type": relation_type, "candidates": candidates}


async def _coating_order_candidates(
    db: AsyncSession,
    *,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """镀膜外发正式关系候选：参数在这里有界校验，读取与在外剩余量解释交镀膜模块。"""

    reader = compiler_policy().context_data.coating_order_candidates
    filters: dict[str, Any] = {}
    anchors = 0
    if arguments.get("tracking_no"):
        filters["tracking_no"] = _bounded_text(arguments["tracking_no"], field="tracking_no", max_length=80)
        anchors += 1
    for key in ("vendor_party_id", "product_spec_id"):
        if arguments.get(key) is not None:
            filters[key] = _bounded_int(arguments.get(key), field=key)
            anchors += 1
    if arguments.get("target_spec") not in (None, ""):
        # A specification is its own bounded anchor; the module never widens
        # the read with it.
        filters["target_spec"] = _bounded_text(
            arguments.get("target_spec"),
            field="target_spec",
            max_length=50,
        )
        anchors += 1
    if arguments.get("returned_quantity") is not None:
        filters["returned_quantity"] = _bounded_int(
            arguments.get("returned_quantity"),
            field="returned_quantity",
        )
    if arguments.get("business_date"):
        try:
            filters["business_date"] = date.fromisoformat(str(arguments.get("business_date")))
        except ValueError as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:business_date"
            ) from exc
    if arguments.get("crystal_type"):
        filters["crystal_type"] = _bounded_text(
            arguments.get("crystal_type"),
            field="crystal_type",
            max_length=10,
        )
    if arguments.get("include_closed") is True:
        filters["include_closed"] = True
    if anchors == 0:
        raise BusinessAgentContextToolError(
            "coating_relation_requires_vendor_or_spec_anchor"
        )
    return {
        "relation_type": "coating_order",
        "candidates": await reader(db, **filters),
    }


async def _procurement_candidates(
    db: AsyncSession,
    *,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    if arguments.get("before_procurement_id") is not None:
        filters["before_procurement_id"] = _bounded_int(
            arguments["before_procurement_id"], field="before_procurement_id")
    if arguments.get("latest_on_or_before_date"):
        try:
            filters["latest_on_or_before_date"] = date.fromisoformat(str(arguments["latest_on_or_before_date"]))
        except ValueError as exc:
            raise BusinessAgentContextToolError("context_request_invalid:latest_on_or_before_date") from exc
    anchors = 0
    numeric_closure: dict[str, Any] | None = None
    for key in ("procurement_id", "supplier_party_id", "material_item_id"):
        if arguments.get(key) is not None:
            filters[key] = _bounded_int(arguments.get(key), field=key)
            anchors += 1
    if arguments.get("source_message_id"):
        filters["source_message_id"] = _bounded_text(
            arguments.get("source_message_id"),
            field="source_message_id",
            max_length=120,
        )
        anchors += 1
    if arguments.get("business_date"):
        try:
            filters["business_date"] = date.fromisoformat(str(arguments.get("business_date")))
        except ValueError as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:business_date"
            ) from exc
        if arguments.get("activity_window_days") is not None:
            filters["activity_window_days"] = _bounded_int(
                arguments.get("activity_window_days"),
                field="activity_window_days",
            )
    payment_amount_raw = arguments.get("payment_amount")
    payment_percentage_raw = arguments.get("payment_percentage")
    if (payment_amount_raw is None) != (payment_percentage_raw is None):
        raise BusinessAgentContextToolError(
            "procurement_payment_numeric_closure_incomplete"
        )
    if payment_amount_raw is not None:
        if (
            arguments.get("supplier_party_id") is None
            or arguments.get("business_date") in (None, "")
        ):
            raise BusinessAgentContextToolError(
                "procurement_payment_numeric_closure_requires_supplier_date"
            )
        try:
            payment_amount = Decimal(str(payment_amount_raw))
            payment_percentage = Decimal(str(payment_percentage_raw))
        except InvalidOperation as exc:
            raise BusinessAgentContextToolError(
                "procurement_payment_numeric_closure_invalid"
            ) from exc
        if (
            not payment_amount.is_finite()
            or not payment_percentage.is_finite()
            or payment_amount <= 0
            or payment_percentage <= 0
            or payment_percentage > 100
        ):
            raise BusinessAgentContextToolError(
                "procurement_payment_numeric_closure_invalid"
            )
        expected_total = quantize_decimal(payment_amount * Decimal("100") / payment_percentage, _NUMERIC_SCALE_2_EVEN)
        tolerance = Decimal("0.01")
        filters["total_amount_between"] = (expected_total - tolerance, expected_total + tolerance)
        numeric_closure = {
            "basis": "supplier_date_payment_percentage_amount",
            "payment_amount": payment_amount,
            "payment_percentage": payment_percentage,
            "expected_total_amount": expected_total,
        }
    if anchors == 0:
        raise BusinessAgentContextToolError(
            "procurement_relation_requires_exact_id_or_master_data_anchor"
        )
    # 采购的钱记在账本（ERPNext）里：候选从账本的有效应付单里找，带通用单据行引用 ``line_ref``；
    # 切换前的老行另带原来的整数号。按号往前翻页不再需要（账本按日期倒序，一页取满）。
    filters.pop("before_procurement_id", None)
    result = await _generic_read(
        "procurement_settlement.payments", "read_ledger_line_candidates", db, filters=filters,
        limit=MAX_RESULT_ROWS,
    )
    for candidate in result["candidates"]:
        candidate["payment_numeric_closure"] = dict(numeric_closure) if numeric_closure is not None else None
    return result


async def _growth_furnace_candidates(
    db: AsyncSession,
    *,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    allowed_types = tuple(rule.code for rule in identifier_grammar().crystal_types)
    default_type = allowed_types[0] if allowed_types else ""
    crystal_type = str(arguments.get("crystal_type") or default_type).strip().upper()
    if crystal_type not in allowed_types:
        raise BusinessAgentContextToolError(
            f"context_request_invalid:crystal_type:{crystal_type}"
        )
    policy = compiler_policy().context_data
    selected_furnaces: set[int] = set()
    crystal_ids: set[str] = set()
    if arguments.get("furnace_no") is not None:
        selected_furnaces.add(
            _bounded_int(arguments.get("furnace_no"), field="furnace_no")
        )
    if arguments.get("crystal_id"):
        crystal_ids.add(
            _bounded_text(
                arguments.get("crystal_id"),
                field="crystal_id",
                max_length=50,
            )
        )
    if not selected_furnaces and not crystal_ids:
        raise BusinessAgentContextToolError(
            "growth_furnace_relation_requires_furnace_or_crystal_id"
        )
    try:
        business_date = date.fromisoformat(
            str(arguments.get("business_date") or date.today().isoformat())
        )
    except ValueError as exc:
        raise BusinessAgentContextToolError(
            "context_request_invalid:business_date"
        ) from exc
    reference = await policy.get_growth_dashboard_recent_lift_reference(
        db,
        business_date=business_date,
        crystal_type=crystal_type,
        furnace_nos=selected_furnaces or None,
        crystal_ids=crystal_ids or None,
    )
    return {
        "relation_type": "growth_furnace",
        "reference_schema_version": reference["schema_version"],
        "reference_policy": reference["policy"],
        "candidates": list(reference.get("items") or [])[:MAX_RESULT_ROWS],
    }


async def _processing_work_candidates(
    db: AsyncSession,
    *,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """加工正式关系候选：参数在这里有界校验，读取与加工解释交加工模块。"""

    reader = compiler_policy().context_data.processing_work_candidates
    target_spec = str(arguments.get("target_spec") or "").strip()
    product_spec_id = arguments.get("product_spec_id")
    source_wechat_message_id = arguments.get(
        "source_wechat_message_id"
    )
    requested_crystal_id = (
        _bounded_text(
            arguments.get("crystal_id"),
            field="crystal_id",
            max_length=50,
        )
        if arguments.get("crystal_id") not in (None, "")
        else None
    )
    if (
        not target_spec
        and product_spec_id is None
        and source_wechat_message_id is None
    ):
        raise BusinessAgentContextToolError(
            "processing_relation_requires_spec_or_source"
        )

    if source_wechat_message_id is not None:
        source_scoped = await reader(
            db,
            source_message_id=_bounded_int(
                source_wechat_message_id,
                field="source_wechat_message_id",
            ),
            limit=MAX_RESULT_ROWS,
        )
        requested = re.sub(r"[\s#＃]+", "", requested_crystal_id).upper() if requested_crystal_id else None
        # 本条来源已有记录只够回答本来源里的晶体；问的是本来源还没记过的晶体时照常按晶体号查未完领料和
        # 以前的出片（11-28：20476 别的 4 块已记出片，K28-395 一问就只回本来源，见不到 06139 和 11-18 那次出片）。
        if any(isinstance(rows, list) and rows for rows in source_scoped.values()) and (
            requested is None or any(
                isinstance(row, dict) and str(row.get("crystal_id") or "").upper() == requested
                for rows in source_scoped.values() if isinstance(rows, list) for row in rows
            )
        ):
            return {
                "relation_type": "processing_work",
                **_within_row_budget(source_scoped, limit=MAX_RESULT_ROWS),
            }

    filters: dict[str, Any] = {}
    if product_spec_id is not None:
        filters["product_spec_id"] = _bounded_int(product_spec_id, field="product_spec_id")
    else:
        filters["target_spec"] = _bounded_text(
            target_spec,
            field="target_spec",
            max_length=50,
        )
    if arguments.get("recipient"):
        filters["recipient"] = _bounded_text(
            arguments.get("recipient"),
            field="recipient",
            max_length=100,
        )
    if arguments.get("operator"):
        filters["operator"] = _bounded_text(
            arguments.get("operator"),
            field="operator",
            max_length=100,
        )
    if arguments.get("business_date"):
        try:
            filters["business_date"] = date.fromisoformat(str(arguments.get("business_date")))
        except ValueError as exc:
            raise BusinessAgentContextToolError(
                "context_request_invalid:business_date"
            ) from exc
    candidates = await reader(
        db,
        crystal_id=requested_crystal_id,
        limit=MAX_RESULT_ROWS,
        **filters,
    )
    return {
        "relation_type": "processing_work",
        **_within_row_budget(candidates, limit=MAX_RESULT_ROWS),
    }
