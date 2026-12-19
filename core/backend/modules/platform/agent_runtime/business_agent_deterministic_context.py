"""Server-owned, read-only context closure for semantic candidates.

The semantic model is intentionally not allowed to choose database tools or
trace references.  This module recognizes a very small set of registered
conditions whose historical rules require formal context, executes bounded
queries, and binds every returned trace to the exact candidate in server code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import re
import unicodedata
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    customer_po_number_pattern,
    find_crystal_ids,
    is_crystal_id,
    is_customer_po_number,
)
from .business_agent_registry import (
    CONTEXT_TOOL_REQUEST_VERSION,
    CONTEXT_TOOLS_VERSION,
    formal_relation_types_by_agent,
    get_runtime_record_spec,
    stable_json,
)
from .business_agent_party_role_type_mismatch import COUNTERPARTY_BUNDLE_KEY, collect_counterparty_parties
from .business_agent_semantic_visual import (
    party_alias_canonical_map_for_visual,
)
from .compiler_policy import compiler_policy
from .business_agent_context_data_service import warehouse_event_relation_type
from .business_agent_ledger_identity import (
    LEDGER_IDENTITY_BUNDLE_KEY,
    load_ledger_identity_candidates,
)
from .business_text_catalog import is_semantic_agent_of_kind
from .semantic_fact_helpers import MODEL_FORMAL_REF_RE, SERVER_CONTEXT_BINDING_ORIGIN, master_data_candidate_results

from backend.kernel.runtime.public import canonical_decimal_text, finite_decimal

_QUERY_FIELDS = (
    "domain",
    "raw_text",
    "role",
    "relation_type",
    "business_date",
    "latest_on_or_before_date",
    "crystal_id",
    "furnace_no",
    "target_spec",
    "related_specs",
    "returned_quantity",
    "recipient",
    "operator",
    "customer_name",
    "contact_name",
    "recipient_phone",
    "recipient_address",
    "quantity",
    "quantity_unit",
    "supplier_name",
    "processor_name",
    "item_name",
    "tracking_no",
    "reference_no",
    "item_code",
    "external_crystal_id",
    "weight_g",
    "event_type",
    "po_number",
    "invoice_number",
    "payment_amount",
    "payment_percentage",
    "crystal_type",
    "activity_window_days",
)

_PAYMENT_PERCENT_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*[%％]")
_PAYMENT_PERCENT_CONTEXT_TOKENS = (
    "货款",
    "款项",
    "付款",
    "支付",
    "预付",
    "定金",
    "尾款",
)


def _is_cny(text: str) -> bool:
    """CNY by this enterprise's registered currency wordings (identity only, never an amount conversion)."""

    from .compiler_policy import compiler_policy

    resolve = compiler_policy().services.name_wording
    return bool(text) and resolve is not None and resolve("currency", "deterministic_context", text) == "CNY"
_PAYMENT_IDENTITY_TARGET_KIND = "verify_payment_identity"
_MAIL_MATERIAL_CONTEXT_RE = re.compile(
    r"(?:\bPO\s*[-:#：]?\s*\d{5,}\b|\bNUM\s*[-:#：]?\s*\d+\b|"
    r"\d+(?:\.\d+)?\s*(?:g|kg|克|公斤|个|块|片)\b|"
    r"已(?:收到|称重|退回|寄出|发出|签收)|运单|物流|退货|扣重|实收)",
    re.IGNORECASE,
)
_MAIL_PO_LABEL = (
    r"(?:\bPO\s*(?:NUMBER|NO\.?|#)?|\bPURCHASE\s+ORDER\b|"
    r"采购凭证|(?:采购)?订单(?:编号|号码|号)?)"
    r"\s*[-:#：]?\s*"
)


def _mail_po_numbers(text: str) -> set[str]:
    pattern = rf"{_MAIL_PO_LABEL}({customer_po_number_pattern()})\b"
    return set(re.findall(pattern, text, re.IGNORECASE))


# 通用层只用通用退货/拒收重量词匹配，不含行业专词。
_MAIL_REJECTED_WEIGHT_G_RE = re.compile(
    r"(?:(?:退货|拒收)?重量\s*[（(]\s*g\s*[）)]\s*[:：]?\s*"
    r"|(?:退货|拒收)?重量\s*[:：]?\s*)"
    r"(\d+(?:\.\d+)?)\s*(?:g|克)?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DeterministicContextFailure:
    candidate_refs: tuple[str, ...]
    source_refs: tuple[str, ...]
    category: str
    reason: str
    retryable: bool = False


@dataclass(frozen=True)
class DeterministicContextResult:
    tool_bundle: dict[str, Any] | None
    failures: tuple[DeterministicContextFailure, ...]
    context_call_count: int


def _fact_value(facts: list[dict[str, Any]], field: str) -> Any:
    for fact in facts:
        if not isinstance(fact, dict) or fact.get("field") != field:
            continue
        for key in (
            "text_value",
            "integer_value",
            "number_value",
            "boolean_value",
        ):
            if fact.get(key) not in (None, ""):
                return fact[key]
    return None


def _mail_rejected_weight_g(content: str) -> int | float | None:
    values = {
        Decimal(match.group(1))
        for match in _MAIL_REJECTED_WEIGHT_G_RE.finditer(
            unicodedata.normalize("NFKC", str(content or ""))
        )
    }
    if len(values) != 1:
        return None
    value = values.pop()
    return int(value) if value == value.to_integral_value() else float(value)


def _query_payload(**values: Any) -> dict[str, Any]:
    return {key: values.get(key) for key in _QUERY_FIELDS}


# Query fields retired from the trade context schema.  The shared payload
# builder still emits them for agents whose registered schema keeps them,
# so the trade funnel strips them before the per-agent schema validation.
_RETIRED_TRADE_QUERY_FIELDS = frozenset({"related_specs"})


def _schema_scoped_query(
    agent_name: str,
    query: dict[str, Any],
) -> dict[str, Any]:
    if agent_name != "trade-ledger-agent":
        return query
    return {
        key: value
        for key, value in query.items()
        if key not in _RETIRED_TRADE_QUERY_FIELDS
    }


def _slice_return_reference_date(value: Any) -> str | None:
    """Normalize one explicit original-shipment date without guessing it.

    ``slice_sales_return.original_order_reference`` is source-owned text.  A
    complete calendar date is an exact formal relation anchor; partial dates,
    free-form order descriptions, and malformed dates remain unresolved.
    """

    normalized = unicodedata.normalize("NFKC", str(value or "")).strip()
    match = re.fullmatch(
        r"(?P<year>\d{2}|\d{4})\s*(?:[-./年])\s*"
        r"(?P<month>\d{1,2})\s*(?:[-./月])\s*"
        r"(?P<day>\d{1,2})\s*(?:日|号)?",
        normalized,
    )
    if match is None:
        return None
    year = int(match.group("year"))
    if year < 100:
        year += 2000
    try:
        return date(
            year,
            int(match.group("month")),
            int(match.group("day")),
        ).isoformat()
    except ValueError:
        return None


def _normalized_identity(value: Any) -> str:
    return re.sub(
        r"[\s()（）·,，.。：:]+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def _explicit_procurement_payment_percentage(
    candidate: dict[str, Any],
) -> float | None:
    """Read one explicit payment percentage without interpreting prose.

    The percentage must be visibly tied to payment wording.  Conflicting
    percentages stay unresolved; fractions such as ``一半`` are intentionally
    left to Review because they are not an exact numeric source anchor.
    """

    texts = [
        str(value).strip()
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
        for value in (
            fact.get("text_value"),
            *(fact.get("text_values") or []),
        )
        if str(value or "").strip()
    ]
    texts.extend(
        str(value).strip()
        for evidence in candidate.get("evidence") or []
        if isinstance(evidence, dict)
        for value in (
            evidence.get("raw_text"),
            evidence.get("visible_text"),
        )
        if str(value or "").strip()
    )
    percentages: set[Decimal] = set()
    for text in texts:
        for match in _PAYMENT_PERCENT_RE.finditer(text):
            context = text[max(0, match.start() - 8) : match.end() + 8]
            if not any(
                token in context for token in _PAYMENT_PERCENT_CONTEXT_TOKENS
            ):
                continue
            try:
                value = Decimal(match.group(1))
            except InvalidOperation:
                continue
            if Decimal("0") < value <= Decimal("100"):
                percentages.add(finite_decimal(canonical_decimal_text(value, notation="normalized", signed_zero=True)))
    if len(percentages) != 1:
        return None
    return float(next(iter(percentages)))


def _explicit_cny_payment_amount(facts: list[dict[str, Any]]) -> float | None:
    amount_fact = next(
        (
            fact
            for fact in facts
            if isinstance(fact, dict) and fact.get("field") == "amount"
        ),
        None,
    )
    if amount_fact is None:
        return None
    currency = str(_fact_value(facts, "currency") or "").strip().upper()
    amount_unit = str(amount_fact.get("unit") or "").strip().upper()
    if not _is_cny(currency) and not _is_cny(amount_unit):
        return None
    try:
        amount = Decimal(str(_fact_value(facts, "amount")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return float(amount)


def _evidence_source_ref(
    candidate: dict[str, Any],
    *,
    item_ref: str,
    evidence_fields: tuple[str, ...] = ("crystal_id",),
) -> str | None:
    for evidence in candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        if (
            str(evidence.get("field") or "") in evidence_fields
            and str(evidence.get("item_ref") or "") == item_ref
            and str(evidence.get("source_ref") or "")
        ):
            return str(evidence["source_ref"])
    return next(
        (
            str(source_ref)
            for source_ref in candidate.get("source_refs") or []
            if str(source_ref)
        ),
        None,
    )


def _processing_source_crystal_id(
    candidate: dict[str, Any],
    *,
    item_ref: str,
    fallback: str,
) -> str:
    """Prefer one crystal token visibly owned by this exact source item.

    The semantic candidate may already contain a database-influenced typo
    correction.  Relation lookup must therefore be anchored by the source
    token when one item-scoped evidence fragment contains exactly one bounded
    K/L identifier.  Multi-identifier fragments fail closed to the candidate
    value instead of guessing which token belongs to the item.
    """

    tokens: set[str] = set()
    for evidence in candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        if str(evidence.get("item_ref") or "") != item_ref:
            continue
        if str(evidence.get("field") or "") != "crystal_id":
            continue
        for value in (
            evidence.get("raw_text"),
            evidence.get("visible_text"),
        ):
            text = unicodedata.normalize("NFKC", str(value or "")).upper()
            tokens.update(
                find_crystal_ids(text, prefix="optional", suffixed="skip")
            )
    return next(iter(tokens)) if len(tokens) == 1 else fallback


def _processing_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Plan bounded relation lookup for every well-formed processing ID.

    Missing K/L prefixes are one historical closure case, but a visibly typed
    prefixed identifier can also contain a one-character typo.  The query is
    deliberately anchored by date/spec/operator rather than the observed ID so
    the typed compiler can compare that observation with the returned formal
    relation without silently trusting either side.
    """

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    envelope_date = str(semantic_payload.get("business_date") or "") or None
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type") != "processing_slice_count"
        ):
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        if not candidate_ref:
            continue
        root_facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        business_date = _fact_value(root_facts, "business_date") or envelope_date
        operator = _fact_value(root_facts, "operator")
        recipient = _fact_value(root_facts, "recipient")
        for item in candidate.get("items") or []:
            if (
                not isinstance(item, dict)
                or item.get("collection") != "entries"
            ):
                continue
            item_ref = str(item.get("item_ref") or "")
            item_facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            crystal_id = str(
                _fact_value(item_facts, "crystal_id") or ""
            ).strip()
            if not is_crystal_id(crystal_id, exact=True, prefix="optional"):
                continue
            source_ref = _evidence_source_ref(candidate, item_ref=item_ref)
            if source_ref is None:
                continue
            query = _query_payload(
                relation_type="processing_work",
                business_date=business_date,
                crystal_id=_processing_source_crystal_id(
                    candidate,
                    item_ref=item_ref,
                    fallback=crystal_id,
                ),
                target_spec=_fact_value(item_facts, "spec"),
                operator=operator,
                recipient=recipient,
            )
            query_ref = "detq_" + hashlib.sha256(
                stable_json(
                    {
                        "candidate_ref": candidate_ref,
                        "item_ref": item_ref,
                        "source_ref": source_ref,
                        "query": query,
                    }
                ).encode("utf-8")
            ).hexdigest()[:20]
            grouped.setdefault(
                (source_ref, "processing_slice_count"), []
            ).append((query_ref, candidate_ref, query))
    return grouped


def _mail_material_context_queries(
    semantic_payload: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    grouped: dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        record_type = str(candidate.get("record_type") or "")
        if record_type not in {
            "business_note",
            "quality_reject",
            "return_dispatch",
        }:
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        for source_ref in candidate.get("source_refs") or []:
            source_ref = str(source_ref or "")
            source = source_catalog.get(source_ref) or {}
            content = str(source.get("content") or "")
            current_content = str(source.get("current_content") or "")
            material_content = current_content or content
            # 已判为退货/拒收的记录类型不再用词表二次把关；仅泛化备注保留线索过滤防误查。
            if not candidate_ref or not source_ref or (
                record_type == "business_note"
                and _MAIL_MATERIAL_CONTEXT_RE.search(material_content) is None
            ):
                continue
            current_po_matches = _mail_po_numbers(current_content)
            all_po_matches = _mail_po_numbers(content)
            po_number = (
                next(iter(current_po_matches))
                if len(current_po_matches) == 1
                else (
                    next(iter(all_po_matches))
                    if not current_po_matches and len(all_po_matches) == 1
                    else None
                )
            )
            original_tracking_no = (
                str(_fact_value(facts, "reference_tracking_no") or "").strip().upper()
                if record_type == "return_dispatch"
                else None
            )
            if record_type == "business_note":
                relations = ["sales_return_case"]
                if po_number:
                    relations.append("sales_order")
            elif po_number or original_tracking_no:
                relations = ["sales_order"]
            else:
                relations = []
            for relation_type in relations:
                rejected_weight_g = (
                    _fact_value(facts, "rejected_weight_g")
                    if record_type == "quality_reject"
                    else None
                )
                if rejected_weight_g is None and record_type == "quality_reject":
                    rejected_weight_g = _mail_rejected_weight_g(current_content)
                query = _query_payload(
                    relation_type=relation_type,
                    po_number=po_number,
                    weight_g=rejected_weight_g,
                    tracking_no=original_tracking_no,
                )
                query_ref = "detq_" + hashlib.sha256(
                    stable_json(
                        {
                            "candidate_ref": candidate_ref,
                            "source_ref": source_ref,
                            "query": query,
                        }
                    ).encode("utf-8")
                ).hexdigest()[:20]
                grouped.setdefault((source_ref, record_type), []).append(
                    (query_ref, candidate_ref, query)
                )
    return grouped


def _trade_sales_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Plan one server-owned customer-relation lookup per shipment.

    Resolve an observed customer alias to the canonical customer master.  If
    the commercial customer is absent, a printed recipient may instead be used
    as a bounded lookup anchor; it is never accepted merely because the text is
    similar.  One representative item spec narrows an exact formal relation,
    while ambiguity is intentionally left for Review.
    """

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    envelope_date = str(semantic_payload.get("business_date") or "") or None
    for candidate in semantic_payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        record_type = str(candidate.get("record_type") or "")
        if record_type not in {"sales_batch", "customer_order"}:
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        if not candidate_ref:
            continue
        root_facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        customer_name = _fact_value(root_facts, "customer_name")
        recipient = (
            _fact_value(root_facts, "recipient_name")
            or _fact_value(root_facts, "recipient")
        )
        recipient_phone = _fact_value(root_facts, "recipient_phone")
        recipient_address = _fact_value(root_facts, "recipient_address")
        representative_spec = None
        representative_item_name = None
        exact_delivery_items: list[tuple[Any, Any, Any]] = []
        for item in candidate.get("items") or []:
            if (
                not isinstance(item, dict)
                or item.get("collection") != "entries"
            ):
                continue
            item_facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            item_spec = _fact_value(item_facts, "spec")
            if representative_item_name in (None, ""):
                representative_item_name = _fact_value(item_facts, "item_name")
            item_quantity = _fact_value(item_facts, "quantity")
            item_unit = _fact_value(item_facts, "unit")
            if representative_spec in (None, "") and item_spec not in (None, ""):
                representative_spec = item_spec
            if item_spec not in (None, "") and item_quantity not in (None, ""):
                exact_delivery_items.append((item_spec, item_quantity, item_unit))
        representative_quantity = None
        representative_unit = None
        if len(exact_delivery_items) == 1:
            (
                representative_spec,
                representative_quantity,
                representative_unit,
            ) = exact_delivery_items[0]
        has_exact_delivery_signature = all(
            value not in (None, "")
            for value in (
                recipient_phone,
                recipient_address,
                representative_spec,
                representative_quantity,
            )
        )
        if (
            customer_name in (None, "")
            and recipient in (None, "")
            and not has_exact_delivery_signature
        ):
            continue
        # A recipient-only lookup has no commercial customer to anchor the
        # same-day relation, so it must ask for the recipient's recent formal
        # activity window instead of today's orders only.
        recipient_anchored = customer_name in (None, "") and any(
            value not in (None, "")
            for value in (recipient, recipient_phone, recipient_address)
        )
        source_ref = next(
            (
                str(item)
                for item in candidate.get("source_refs") or []
                if str(item)
            ),
            None,
        )
        if source_ref is None:
            continue
        query = _query_payload(
            relation_type="sales_order",
            business_date=(
                _fact_value(root_facts, "business_date") or envelope_date
            ),
            target_spec=representative_spec,
            customer_name=customer_name,
            item_name=representative_item_name,
            recipient=recipient,
            recipient_phone=(recipient_phone if has_exact_delivery_signature else None),
            recipient_address=(recipient_address if has_exact_delivery_signature else None),
            quantity=representative_quantity,
            quantity_unit=representative_unit,
            # 本次运单号一般还没有正式记录，会把收件人历史查询截成空集；
            # 运单号查询已由 relation-first 规划器单独发出。
            tracking_no=(
                None
                if recipient_anchored
                else _fact_value(root_facts, "tracking_no")
            ),
            activity_window_days=(
                compiler_policy().typed.customer_activity_window_days()
                if recipient_anchored
                else None
            ),
        )
        query_ref = "detq_" + hashlib.sha256(
            stable_json(
                {
                    "candidate_ref": candidate_ref,
                    "source_ref": source_ref,
                    "query": query,
                }
            ).encode("utf-8")
        ).hexdigest()[:20]
        grouped.setdefault((source_ref, record_type), []).append(
            (query_ref, candidate_ref, query)
        )
    return grouped


def _trade_sales_return_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Resolve customer-owned return labels through formal shipment rows."""

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        record_type = str(candidate.get("record_type") or "")
        collection = {
            "sales_return_inbound": "entries",
            "return_dispatch": "items",
            "quality_reject": "items",
            "return_case_correction": "items",
        }.get(record_type)
        if collection is None:
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        if not candidate_ref:
            continue
        root_facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        customer_name = _fact_value(root_facts, "customer_name")
        # 原发货一定在退回这天或更早：认原单按这件的业务日往前找（同别的补查，没写就用这批来源的日子）。
        return_date = (_fact_value(root_facts, "business_date")
                       or str(semantic_payload.get("business_date") or "") or None)
        source_ref = next(
            (
                str(value)
                for value in candidate.get("source_refs") or []
                if str(value)
            ),
            None,
        )
        if record_type in {
            "return_dispatch",
            "return_case_correction",
        } and source_ref is not None:
            po_number = _fact_value(root_facts, "po_number")
            reference_tracking_no = _fact_value(
                root_facts, "reference_tracking_no"
            )
            if (
                record_type == "return_case_correction"
                or po_number not in (None, "")
                or reference_tracking_no not in (None, "")
            ):
                query = _query_payload(
                    relation_type="sales_return_case",
                    po_number=po_number,
                    tracking_no=reference_tracking_no,
                )
                query_ref = "detq_" + hashlib.sha256(
                    stable_json(
                        {
                            "candidate_ref": candidate_ref,
                            "source_ref": source_ref,
                            "query": query,
                        }
                    ).encode("utf-8")
                ).hexdigest()[:20]
                grouped.setdefault((source_ref, record_type), []).append(
                    (query_ref, candidate_ref, query)
                )
        for item in candidate.get("items") or []:
            if (
                not isinstance(item, dict)
                or item.get("collection") != collection
            ):
                continue
            item_ref = str(item.get("item_ref") or "")
            item_facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            external_id = _fact_value(
                item_facts, "external_crystal_id"
            )
            if external_id in (None, "") and record_type == "return_case_correction":
                correction_label = str(
                    _fact_value(item_facts, "crystal_id") or ""
                ).strip()
                if correction_label and not is_crystal_id(
                    correction_label, exact=True
                ):
                    external_id = correction_label
            if external_id in (None, ""):
                continue
            source_ref = _evidence_source_ref(
                candidate,
                item_ref=item_ref,
                evidence_fields=("external_crystal_id",),
            )
            if source_ref is None and record_type == "return_case_correction":
                source_ref = next(
                    (
                        str(value)
                        for value in candidate.get("source_refs") or []
                        if str(value)
                    ),
                    None,
                )
            if source_ref is None:
                continue
            if record_type == "return_case_correction":
                query = _query_payload(
                    relation_type="sales_return_case",
                    external_crystal_id=external_id,
                )
            else:
                if customer_name in (None, ""):
                    continue
                query = _query_payload(
                    relation_type="sales_order",
                    customer_name=customer_name,
                    external_crystal_id=external_id,
                    latest_on_or_before_date=return_date,
                )
            query_ref = "detq_" + hashlib.sha256(
                stable_json(
                    {
                        "candidate_ref": candidate_ref,
                        "item_ref": item_ref,
                        "source_ref": source_ref,
                        "query": query,
                    }
                ).encode("utf-8")
            ).hexdigest()[:20]
            grouped.setdefault(
                (source_ref, record_type), []
            ).append((query_ref, candidate_ref, query))
    return grouped


def _trade_slice_sales_return_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Read native refundable lines, narrowing by original date when the source gives one."""

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    candidates_by_source: dict[str, list[dict[str, Any]]] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type") != "slice_sales_return"
        ):
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        original_reference = str(_fact_value(facts, "original_order_reference") or "").strip()
        shipment_date = _slice_return_reference_date(original_reference)
        target_spec = str(_fact_value(facts, "spec") or "").strip()
        source_ref = next(
            (
                str(item)
                for item in candidate.get("source_refs") or []
                if str(item)
            ),
            None,
        )
        if not candidate_ref or not target_spec or source_ref is None:
            continue
        candidates_by_source.setdefault(source_ref, []).append(
            {
                "candidate_ref": candidate_ref,
                "shipment_date": shipment_date,
                "reference_no": original_reference if original_reference.startswith(("MAT-DN-", "ACC-SINV-")) else None,
                "target_spec": target_spec,
                "contact_name": str(
                    _fact_value(facts, "customer_name") or ""
                ).strip(),
                "returned_quantity": _fact_value(facts, "piece_count"),
            }
        )
    canonicalize_spec = compiler_policy().typed.canonicalize_spec_text
    for source_ref, siblings in candidates_by_source.items():
        named_identities = {
            _normalized_identity(item["contact_name"])
            for item in siblings
            if _normalized_identity(item["contact_name"])
        }
        if len(named_identities) > 1:
            # Conflicting non-empty visible names inside one physical
            # source are contradictory evidence; the whole source stays
            # in Review.
            continue
        latest_on_or_before_date = str(
            semantic_payload.get("business_date") or ""
        ).strip()
        if not latest_on_or_before_date:
            continue
        undated_spec_counts: dict[str, int] = {}
        dated_spec_keys: set[str] = set()
        for item in siblings:
            spec_key = (
                canonicalize_spec(item["target_spec"])
                or item["target_spec"]
            )
            if item["shipment_date"] is not None or item["reference_no"]:
                dated_spec_keys.add(spec_key)
                continue
            undated_spec_counts[spec_key] = (
                undated_spec_counts.get(spec_key, 0) + 1
            )
        for item in siblings:
            if not _normalized_identity(item["contact_name"]):
                # A row without its own visible, checkable customer anchor
                # must not ride on a sibling's name.
                continue
            returned_quantity = item["returned_quantity"]
            if (
                not isinstance(returned_quantity, int)
                or isinstance(returned_quantity, bool)
                or returned_quantity <= 0
            ):
                continue
            spec_key = (
                canonicalize_spec(item["target_spec"])
                or item["target_spec"]
            )
            if item["shipment_date"] is None and not item["reference_no"] and (
                undated_spec_counts[spec_key] > 1 or spec_key in dated_spec_keys
            ):
                # Duplicate same-source specifications without a
                # distinguishable original shipment or summable evidence
                # would separately consume the same refundable capacity;
                # the whole duplicate group stops at Review.  An undated
                # row also stops when a dated sibling shares its spec: the
                # dated row may already bind the latest formal sale, so a
                # separate latest-match for the undated row could consume
                # the same capacity twice.  The dated sibling keeps its
                # own exact-date rule.
                continue
            query = _query_payload(
                relation_type="sales_order",
                latest_on_or_before_date=latest_on_or_before_date,
                business_date=item["shipment_date"],
                reference_no=item["reference_no"],
                target_spec=item["target_spec"],
                returned_quantity=returned_quantity,
                contact_name=item["contact_name"],
            )
            query_ref = "detq_" + hashlib.sha256(
                stable_json(
                    {
                        "candidate_ref": item["candidate_ref"],
                        "source_ref": source_ref,
                        "query": query,
                    }
                ).encode("utf-8")
            ).hexdigest()[:20]
            grouped.setdefault(
                (source_ref, "slice_sales_return"), []
            ).append((query_ref, item["candidate_ref"], query))
    return grouped


def _trade_procurement_payment_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Link payment evidence by material or exact supplier/date arithmetic."""

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    envelope_date = str(semantic_payload.get("business_date") or "") or None
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type")
            != "procurement_payment_evidence"
        ):
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        if not candidate_ref:
            continue
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        item_name = _fact_value(facts, "item_name")
        supplier_name = _fact_value(facts, "supplier_name")
        if _fact_value(facts, "business_classification") == "expense":
            continue
        business_date = _fact_value(facts, "business_date") or envelope_date
        payment_amount = _explicit_cny_payment_amount(facts)
        payment_percentage = _explicit_procurement_payment_percentage(
            candidate
        )
        numeric_closure_ready = all(
            value not in (None, "")
            for value in (
                supplier_name,
                business_date,
                payment_amount,
                payment_percentage,
            )
        )
        if item_name in (None, "") and not numeric_closure_ready:
            continue
        source_ref = next(
            (
                str(item)
                for item in candidate.get("source_refs") or []
                if str(item)
            ),
            None,
        )
        if source_ref is None:
            continue
        query = _query_payload(
            relation_type="procurement",
            business_date=business_date,
            supplier_name=supplier_name,
            item_name=item_name,
            payment_amount=(payment_amount if numeric_closure_ready else None),
            payment_percentage=(
                payment_percentage if numeric_closure_ready else None
            ),
        )
        query_ref = "detq_" + hashlib.sha256(
            stable_json(
                {
                    "candidate_ref": candidate_ref,
                    "source_ref": source_ref,
                    "query": query,
                }
            ).encode("utf-8")
        ).hexdigest()[:20]
        grouped.setdefault(
            (source_ref, "procurement_payment_evidence"), []
        ).append((query_ref, candidate_ref, query))
    return grouped


def _trade_coating_return_context_queries(
    semantic_payload: dict[str, Any],
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Ask the ledger which open coating order a processor-less return settles.

    A return page often shows only the specification and the inspected piece
    counts.  The missing processor is not a new business fact: when the formal
    ledger holds exactly one still-open dispatch of that exact specification
    with enough remaining quantity, the relation is already decided.  The
    query stays bounded by specification, return date and settled quantity;
    zero, several or over-quantity matches return nothing extra and the
    original Review question remains unchanged.
    """

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    envelope_date = str(semantic_payload.get("business_date") or "") or None
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or str(candidate.get("record_type") or "")
            != "coating_outbound_processing"
        ):
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "")
        if not candidate_ref:
            continue
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        if str(_fact_value(facts, "direction") or "") != "return_inbound":
            continue
        if str(_fact_value(facts, "vendor_name") or "").strip():
            continue
        business_date = _fact_value(facts, "business_date") or envelope_date
        if business_date in (None, ""):
            continue
        specs: set[str] = set()
        settled_quantity = 0
        quantities_readable = True
        for item in candidate.get("items") or []:
            if not isinstance(item, dict):
                quantities_readable = False
                break
            item_facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            spec = str(_fact_value(item_facts, "spec") or "").strip()
            quantity = _fact_value(item_facts, "quantity")
            if not spec or not isinstance(quantity, (int, float)):
                quantities_readable = False
                break
            if isinstance(quantity, bool) or int(quantity) != quantity:
                quantities_readable = False
                break
            specs.add(spec)
            settled_quantity += int(quantity)
        if (
            not quantities_readable
            or len(specs) != 1
            or settled_quantity <= 0
        ):
            continue
        source_ref = next(
            (
                str(item)
                for item in candidate.get("source_refs") or []
                if str(item)
            ),
            None,
        )
        if source_ref is None:
            continue
        query = _query_payload(
            relation_type="coating_order",
            business_date=str(business_date),
            target_spec=specs.pop(),
            returned_quantity=settled_quantity,
        )
        query_ref = "detq_" + hashlib.sha256(
            stable_json(
                {
                    "candidate_ref": candidate_ref,
                    "source_ref": source_ref,
                    "query": query,
                }
            ).encode("utf-8")
        ).hexdigest()[:20]
        grouped.setdefault(
            (source_ref, "coating_outbound_processing"), []
        ).append((query_ref, candidate_ref, query))
    return grouped


def _trade_visual_supplier_payment_context_queries(
    semantic_payload: dict[str, Any],
    visual_verification: dict[str, Any] | None,
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Plan a second payment lookup anchored only by one independent Sol read.

    The blind read is not a writer and does not replace the semantic supplier
    observation.  It may only become a server-owned lookup anchor when it is
    bound to the same candidate and source, explicitly conflicts with the
    source-visible Terra value, and the payment's CNY amount/percentage/date
    arithmetic is already complete.  Conflicting blind reads or incomplete
    arithmetic deliberately produce no query and remain Reviewable.
    """

    candidates = {
        str(candidate.get("candidate_ref") or ""): candidate
        for candidate in semantic_payload.get("candidates") or []
        if isinstance(candidate, dict)
        and candidate.get("record_type") == "procurement_payment_evidence"
        and str(candidate.get("candidate_ref") or "")
        and _fact_value(candidate.get("facts") or [], "business_classification")
        != "expense"
    }
    sol_values: dict[tuple[str, str], dict[str, str]] = {}
    for read in (visual_verification or {}).get("blind_reads") or []:
        if (
            not isinstance(read, dict)
            or read.get("target_kind") != _PAYMENT_IDENTITY_TARGET_KIND
            or read.get("readability") != "readable"
            or read.get("values_match") is not False
            or str(read.get("field") or "") != "supplier_name"
        ):
            continue
        candidate_ref = str(read.get("candidate_ref") or "")
        candidate = candidates.get(candidate_ref)
        source_ref = str(read.get("source_ref") or "")
        if candidate is None or source_ref not in {
            str(value) for value in candidate.get("source_refs") or []
        }:
            continue
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        terra_supplier = str(
            _fact_value(facts, "supplier_name") or ""
        ).strip()
        sol_supplier = str(read.get("read_value") or "").strip()
        primary_raw = str(read.get("primary_raw_value") or "").strip()
        terra_identity = _normalized_identity(terra_supplier)
        sol_identity = _normalized_identity(sol_supplier)
        primary_identity = _normalized_identity(primary_raw)
        if (
            not terra_identity
            or not sol_identity
            or terra_identity == sol_identity
            or not primary_identity
            or terra_identity not in primary_identity
        ):
            continue
        sol_values.setdefault((candidate_ref, source_ref), {})[
            sol_identity
        ] = sol_supplier

    envelope_date = str(semantic_payload.get("business_date") or "") or None
    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    for (candidate_ref, source_ref), identities in sol_values.items():
        if len(identities) != 1:
            continue
        candidate = candidates[candidate_ref]
        facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        business_date = _fact_value(facts, "business_date") or envelope_date
        payment_amount = _explicit_cny_payment_amount(facts)
        payment_percentage = _explicit_procurement_payment_percentage(
            candidate
        )
        if any(
            value in (None, "")
            for value in (
                business_date,
                payment_amount,
                payment_percentage,
            )
        ):
            continue
        supplier_name = next(iter(identities.values()))
        query = _query_payload(
            relation_type="procurement",
            business_date=business_date,
            supplier_name=supplier_name,
            item_name=_fact_value(facts, "item_name"),
            payment_amount=payment_amount,
            payment_percentage=payment_percentage,
        )
        query_ref = "detq_visual_" + hashlib.sha256(
            stable_json(
                {
                    "candidate_ref": candidate_ref,
                    "source_ref": source_ref,
                    "query": query,
                }
            ).encode("utf-8")
        ).hexdigest()[:20]
        grouped.setdefault(
            (source_ref, "procurement_payment_evidence"), []
        ).append((query_ref, candidate_ref, query))
    return grouped


def _provided_context_planners() -> tuple[Any, ...]:
    """登记方给的交易读单确定性上下文规划（如器具出入库事件）；提供模块没开就没有。"""

    policy = compiler_policy().context_data
    if not policy.provided("warehouse_event_context_queries"):
        return ()
    planner = policy.warehouse_event_context_queries
    return (planner,) if planner is not None else ()


def _supports_formal_relation_context_query(agent_name: str, record_type: str) -> bool:
    """判断单据类型是否登记了 find_formal_relation_candidates 查询能力（#4203 / #4210）。

    为什么：source_reference、source_correction_relation 等 effect='context' 且 context=() 的类型
    只保存来源和已认回正式对象；服务端派生关联候选查询若绕过能力契约，会被下游权限防线抛
    context_capability_out_of_scope 并隔离来源（2026-12-11 20930）。保留下游权限防线，在入口门控。
    """
    spec = get_runtime_record_spec(record_type, agent_name=agent_name)
    return spec is not None and "find_formal_relation_candidates" in spec.context_capabilities


def _trade_relation_first_context_queries(
    semantic_payload: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
    existing_queries: dict[tuple[str, str, str], None],
    agent_name: str = "trade-ledger-agent",
) -> dict[tuple[str, str], list[tuple[str, str, dict[str, Any]]]]:
    """Relation-first v1: plan lookups from formal identifiers, not record_type.

    销售群一个事件常拆成多条消息、间隔很久。无论模型把候选路由成什么
    类型（含 ignore/business_note），只要候选拥有可用正式标识且已登记
    find_formal_relation_candidates 能力，就先按标识查询正式记录：运单 ->
    器具外发事件 + 销售订单；邮件渠道 PO 形态 -> 销售订单；（客户名 +
    业务日期）-> 销售订单。与既有规划器重复的查询（同 relation_type + 同参数）
    只发一次。晶体号/发票号 v1 只抽取、不发查询（external_crystal_id 需要
    customer_party_id 作用域，发票号暂无对应正式关系类型）。
    """

    policy = compiler_policy().deterministic

    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        record_type = str(candidate.get("record_type") or "")
        candidate_ref = str(candidate.get("candidate_ref") or "")
        source_ref = next(
            (
                str(value)
                for value in candidate.get("source_refs") or []
                if str(value)
            ),
            None,
        )
        if not candidate_ref or source_ref is None or not record_type:
            continue
        if not _supports_formal_relation_context_query(agent_name, record_type):
            continue
        for identifier in policy.extract_trade_formal_identifiers(
            candidate, source_catalog
        ):
            kind = str(identifier.get("kind") or "")
            value = identifier.get("value")
            planned: list[dict[str, Any]] = []
            if kind == "sf_waybill":
                planned = [
                    _query_payload(
                        relation_type="coating_order",
                        tracking_no=value,
                    ),
                    *([_query_payload(
                        relation_type=warehouse_relation,
                        tracking_no=value,
                    )] if (warehouse_relation := warehouse_event_relation_type()) else []),
                    _query_payload(
                        relation_type="sales_order",
                        tracking_no=value,
                    ),
                ]
            elif kind == "po_number" and is_customer_po_number(value):
                planned = [
                    _query_payload(
                        relation_type="sales_order",
                        po_number=value,
                    ),
                ]
            elif kind == "customer_date" and isinstance(value, dict):
                planned = [
                    _query_payload(
                        relation_type="sales_order",
                        customer_name=value.get("customer_name"),
                        business_date=value.get("business_date"),
                    ),
                ]
            for query in planned:
                dedup_key = (
                    source_ref,
                    str(query.get("relation_type") or ""),
                    stable_json(query),
                )
                if dedup_key in existing_queries:
                    continue
                existing_queries[dedup_key] = None
                query_ref = "detq_rf_" + hashlib.sha256(
                    stable_json(
                        {
                            "candidate_ref": candidate_ref,
                            "source_ref": source_ref,
                            "query": query,
                        }
                    ).encode("utf-8")
                ).hexdigest()[:20]
                grouped.setdefault((source_ref, record_type), []).append(
                    (query_ref, candidate_ref, query)
                )
    return grouped


async def _execute_deterministic_context_queries(
    db: AsyncSession,
    *,
    agent_name: str,
    grouped: dict[
        tuple[str, str],
        list[tuple[str, str, dict[str, Any]]],
    ],
    source_catalog: dict[str, dict[str, Any]],
    source_scope: str,
) -> DeterministicContextResult:
    policy = compiler_policy().deterministic
    if not grouped:
        return DeterministicContextResult(None, (), 0)

    results: list[dict[str, Any]] = []
    failures: list[DeterministicContextFailure] = []
    context_call_count = 0
    allowed_relation_types = frozenset(formal_relation_types_by_agent().get(agent_name, ()))
    for (source_ref, record_type), planned in grouped.items():
        if not _supports_formal_relation_context_query(agent_name, record_type):
            continue
        eligible_planned = [
            item
            for item in planned
            if str(item[2].get("relation_type") or "sales_order").strip() in allowed_relation_types
        ]
        if not eligible_planned:
            continue
        source = source_catalog.get(source_ref) or {}
        effective_source_scope = (
            str(source.get("group_name") or "").strip()
            or source_scope
        )
        for offset in range(0, len(eligible_planned), policy.MAX_CONTEXT_QUERIES_PER_CALL):
            chunk = eligible_planned[offset : offset + policy.MAX_CONTEXT_QUERIES_PER_CALL]
            query_candidates = {
                query_ref: candidate_ref
                for query_ref, candidate_ref, _query in chunk
            }
            request_ref = "detr_" + hashlib.sha256(
                stable_json(
                    {
                        "source_ref": source_ref,
                        "record_type": record_type,
                        "query_refs": list(query_candidates),
                    }
                ).encode("utf-8")
            ).hexdigest()[:20]
            arguments = {
                "requests": [
                    {
                        "request_ref": request_ref,
                        "source_ref": source_ref,
                        "record_type": record_type,
                        "queries": [
                            {
                                "query_ref": query_ref,
                                "capability": "find_formal_relation_candidates",
                                "query": _schema_scoped_query(
                                    agent_name, query
                                ),
                            }
                            for query_ref, _candidate_ref, query in chunk
                        ],
                    }
                ]
            }
            context_call_count += 1
            try:
                bundle = await policy.execute_business_agent_context_tool(
                    db,
                    agent_name=agent_name,
                    arguments=arguments,
                    source_catalog=source_catalog,
                    source_scope=effective_source_scope,
                )
            except Exception as exc:
                # 外部系统暂时连不上（异常自带 retryable 和类别）：等它恢复后自动接着办，不搁置。
                transient = bool(getattr(exc, "retryable", False))
                failures.append(
                    DeterministicContextFailure(
                        candidate_refs=tuple(
                            dict.fromkeys(query_candidates.values())
                        ),
                        source_refs=(source_ref,),
                        category=str(getattr(exc, "category", "")) if transient else "deterministic_context_closure",
                        reason=(
                            "deterministic_context_query_failed:"
                            f"{type(exc).__name__}:{exc}"
                        ),
                        retryable=transient,
                    )
                )
                continue
            for raw_result in bundle.get("results") or []:
                if not isinstance(raw_result, dict):
                    continue
                query_ref = str(raw_result.get("query_ref") or "")
                candidate_ref = query_candidates.get(query_ref)
                if candidate_ref is None:
                    continue
                results.append(
                    {
                        **raw_result,
                        "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
                        "candidate_refs": [candidate_ref],
                        "formal_query": next(query for ref, _candidate, query in chunk if ref == query_ref),
                    }
                )

    tool_bundle = None
    if results:
        tool_bundle = {
            "contract_version": CONTEXT_TOOLS_VERSION,
            "request_version": CONTEXT_TOOL_REQUEST_VERSION,
            "formal_context_only": True,
            "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
            "results": results,
        }
    return DeterministicContextResult(
        tool_bundle=tool_bundle,
        failures=tuple(failures),
        context_call_count=context_call_count,
    )


async def _model_formal_ref_candidates(
    db: AsyncSession, *, agent_name: str, semantic_payload: dict[str, Any], source_scope: str,
) -> list[dict[str, Any]]:
    """按正式查询口核对模型选的主数据或当前库存批次。

    编译只认落在这些候选里的编号；选哪一个仍是模型的判断。
    """

    from .business_agent_context_data_service import BusinessAgentContextToolError, _master_data_candidates, _owner_match_preview

    queries: dict[tuple[str, str], None] = {}
    batches: dict[tuple[str, str], set[str]] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        record_type = str(candidate.get("record_type") or "")
        spec = get_runtime_record_spec(record_type, agent_name=agent_name)
        for fact in [*(candidate.get("facts") or []), *(fact for item in candidate.get("items") or []
                                                         if isinstance(item, dict) for fact in item.get("facts") or [])]:
            ref = str((fact or {}).get("formal_ref") or "").strip()
            match = MODEL_FORMAL_REF_RE.fullmatch(ref)
            text = str((fact or {}).get("text_value") or "").strip()
            # 晶体批次、提炉炉次都按晶体号查同一个关联候选口（#3787 补炉次）。
            if (ref.startswith(("batch_no:", "production_run:")) and fact.get("field") == "crystal_id" and text and spec is not None
                    and "find_owner_linkage_candidates" in spec.context_capabilities):
                batches.setdefault((record_type, text), set()).update(candidate.get("source_refs") or ())
            elif match is not None and text:
                queries[(match["domain"], text)] = None
    results: list[dict[str, Any]] = []
    for domain, text in queries:
        try:
            found = await _master_data_candidates(
                db, agent_name=agent_name, arguments={"domain": domain, "raw_text": text}, source_scope=source_scope,
            )
        except BusinessAgentContextToolError:
            continue
        results.append({"capability": "resolve_master_data_candidates", "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
                        "query_summary": {"domain": domain, "raw_text": text}, "rows": found["candidates"]})
    for (record_type, crystal_id), source_refs in batches.items():
        try:
            found = await _owner_match_preview(
                db, agent_name=agent_name, record_type=record_type, arguments={"crystal_id": crystal_id},
            )
        except BusinessAgentContextToolError:
            continue
        results.extend({"capability": "find_owner_linkage_candidates", "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
                        "record_type": record_type, "source_ref": source_ref, "rows": [found]}
                       for source_ref in sorted(source_refs))
    return results


def with_model_master_data_candidates(result: DeterministicContextResult, trace: Any) -> DeterministicContextResult:
    """把这次识别里服务端给模型看过的主数据候选并进编译用的上下文，核对模型选的编号用。"""

    shown = master_data_candidate_results(trace)
    if not shown:
        return result
    bundle = dict(result.tool_bundle or {
        "contract_version": CONTEXT_TOOLS_VERSION, "request_version": CONTEXT_TOOL_REQUEST_VERSION,
        "formal_context_only": True, "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN, "results": [],
    })
    bundle["results"] = [*(bundle.get("results") or []), *shown]
    return DeterministicContextResult(tool_bundle=bundle, failures=result.failures,
                                      context_call_count=result.context_call_count)


async def close_deterministic_business_context(
    db: AsyncSession,
    *,
    agent_name: str,
    semantic_payload: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    source_scope: str,
) -> DeterministicContextResult:
    """Execute bounded non-model context queries and bind exact candidates."""

    if agent_name == "processing-chain-agent":
        grouped = _processing_context_queries(semantic_payload)
        result = await _execute_deterministic_context_queries(
            db,
            agent_name=agent_name,
            grouped=grouped,
            source_catalog=source_catalog,
            source_scope=source_scope,
        )
    elif agent_name == "trade-ledger-agent":
        grouped = _trade_sales_context_queries(semantic_payload)
        for planner in (
            _trade_sales_return_context_queries,
            _trade_slice_sales_return_context_queries,
            _trade_procurement_payment_context_queries,
            *_provided_context_planners(),
            _trade_coating_return_context_queries,
        ):
            for key, planned in planner(semantic_payload).items():
                grouped.setdefault(key, []).extend(planned)
        existing_queries = {
            (
                source_ref,
                str(query.get("relation_type") or ""),
                stable_json(query),
            ): None
            for (source_ref, _record_type), planned in grouped.items()
            for _query_ref, _candidate_ref, query in planned
        }
        for key, planned in _trade_relation_first_context_queries(
            semantic_payload,
            source_catalog=source_catalog,
            existing_queries=existing_queries,
            agent_name=agent_name,
        ).items():
            grouped.setdefault(key, []).extend(planned)
        result = await _execute_deterministic_context_queries(
            db,
            agent_name=agent_name,
            grouped=grouped,
            source_catalog=source_catalog,
            source_scope=source_scope,
        )
    elif is_semantic_agent_of_kind(agent_name, "mail"):
        grouped = _trade_sales_return_context_queries(semantic_payload)
        for key, planned in _mail_material_context_queries(
            semantic_payload,
            source_catalog=source_catalog,
        ).items():
            grouped.setdefault(key, []).extend(planned)
        result = await _execute_deterministic_context_queries(
            db,
            agent_name=agent_name,
            grouped=grouped,
            source_catalog=source_catalog,
            source_scope=source_scope,
        )
    else:
        result = DeterministicContextResult(None, (), 0)
    # 当事方别名折叠表同样随 bundle 走：下游纯语义层（关系优先、器具流向、
    # 销售改投影、编译器正式身份）都按同一份已确认别名判等，避免各家自带
    # 字面比对。Profile 未贡献该槽位时保持原行为。
    party_alias_canonical_map = await party_alias_canonical_map_for_visual(db)
    # 按消息时间的台账状态名单随 bundle 走：编译器对编号读数只在这里做一次
    # 唯一裁决；名单取不到时为 None，行为与没有名单时相同。
    ledger = await load_ledger_identity_candidates(
        db,
        agent_name=agent_name,
        source_catalog=source_catalog,
        semantic_payload=semantic_payload,
    )
    # 收货方正式身份随 bundle 走，编译期按收货方判型只读这一份；策略槽未
    # 注册或认不出时为空，编译期即不改判。
    counterparty_parties: dict[str, dict[str, Any]] = {}
    if agent_name == "trade-ledger-agent":
        counterparty_parties = await collect_counterparty_parties(
            db,
            semantic_payload=semantic_payload,
            source_catalog=source_catalog,
        )
    from .business_agent_existing_document_match import collect_processor_input_context, PROCESSOR_INPUT_CONTEXT_KEY
    processor_inputs = await collect_processor_input_context(db, semantic_payload=semantic_payload,
        agent_name=agent_name, source_catalog=source_catalog)
    formal_ref_candidates = await _model_formal_ref_candidates(
        db, agent_name=agent_name, semantic_payload=semantic_payload, source_scope=source_scope)
    if party_alias_canonical_map or counterparty_parties or ledger or processor_inputs or formal_ref_candidates:
        tool_bundle = result.tool_bundle or {
            "contract_version": CONTEXT_TOOLS_VERSION,
            "request_version": CONTEXT_TOOL_REQUEST_VERSION,
            "formal_context_only": True,
            "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
            "results": [],
        }
        if party_alias_canonical_map:
            tool_bundle["party_alias_canonical_map"] = (
                party_alias_canonical_map
            )
        if counterparty_parties:
            tool_bundle[COUNTERPARTY_BUNDLE_KEY] = counterparty_parties
        if ledger:
            tool_bundle[LEDGER_IDENTITY_BUNDLE_KEY] = ledger
        if processor_inputs:
            tool_bundle[PROCESSOR_INPUT_CONTEXT_KEY] = processor_inputs
        tool_bundle["results"] = [*(tool_bundle.get("results") or []), *formal_ref_candidates]
        result = DeterministicContextResult(
            tool_bundle=tool_bundle,
            failures=result.failures,
            context_call_count=result.context_call_count,
        )
    return result


async def close_visual_deterministic_business_context(
    db: AsyncSession,
    *,
    agent_name: str,
    semantic_payload: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    source_scope: str,
    visual_verification: dict[str, Any] | None,
) -> DeterministicContextResult:
    """Use registered blind evidence for one second server lookup.

    This phase performs no model call and grants the blind reader no write
    authority.  Crystal/furnace identity conflicts are decided once by the
    compiler against the ledger candidates already bound in the first phase;
    only trade payment relations need a second lookup here.
    """

    if agent_name != "trade-ledger-agent":
        return DeterministicContextResult(None, (), 0)
    grouped = _trade_visual_supplier_payment_context_queries(
        semantic_payload,
        visual_verification,
    )
    result = await _execute_deterministic_context_queries(
        db,
        agent_name=agent_name,
        grouped=grouped,
        source_catalog=source_catalog,
        source_scope=source_scope,
    )
    if result.tool_bundle is None:
        return result

    queries_by_ref = {
        query_ref: query
        for planned in grouped.values()
        for query_ref, _candidate_ref, query in planned
    }
    validated_results: list[dict[str, Any]] = []
    for raw_result in result.tool_bundle.get("results") or []:
        if not isinstance(raw_result, dict):
            continue
        query = queries_by_ref.get(str(raw_result.get("query_ref") or ""))
        rows = [
            row
            for row in raw_result.get("rows") or []
            if isinstance(row, dict)
        ]
        row = rows[0] if len(rows) == 1 else None
        numeric_closure = (
            row.get("payment_numeric_closure")
            if isinstance(row, dict)
            else None
        )
        uniquely_closed = bool(
            query is not None
            and row is not None
            and bool(row.get("line_ref"))
            and str(row.get("supplier_party_id") or "").isdigit()
            and _normalized_identity(row.get("supplier"))
            == _normalized_identity(query.get("supplier_name"))
            and isinstance(numeric_closure, dict)
            and numeric_closure.get("basis")
            == "supplier_date_payment_percentage_amount"
        )
        validated_results.append(
            raw_result
            if uniquely_closed
            else {
                **raw_result,
                "rows": [],
                "empty_reason": (
                    "visual_supplier_numeric_closure_not_unique"
                ),
            }
        )
    return DeterministicContextResult(
        tool_bundle={
            **result.tool_bundle,
            "results": validated_results,
        },
        failures=result.failures,
        context_call_count=result.context_call_count,
    )


def merge_deterministic_context_results(
    *results: DeterministicContextResult,
) -> DeterministicContextResult:
    """Combine server context phases without changing their candidate bindings."""

    tool_results = [
        item
        for result in results
        for item in (result.tool_bundle or {}).get("results") or []
        if isinstance(item, dict)
    ]
    counterparty_parties: dict[str, Any] = {}
    for result in results:
        for raw_text, payload in (
            (result.tool_bundle or {}).get(COUNTERPARTY_BUNDLE_KEY) or {}
        ).items():
            counterparty_parties.setdefault(str(raw_text), payload)
    from .business_agent_existing_document_match import PROCESSOR_INPUT_CONTEXT_KEY
    processor_inputs = {key: value for result in results
        for key, value in ((result.tool_bundle or {}).get(PROCESSOR_INPUT_CONTEXT_KEY) or {}).items()}
    ledger = next(
        (
            (result.tool_bundle or {}).get(LEDGER_IDENTITY_BUNDLE_KEY)
            for result in results
            if (result.tool_bundle or {}).get(LEDGER_IDENTITY_BUNDLE_KEY)
        ),
        None,
    )
    tool_bundle = (
        {
            "contract_version": CONTEXT_TOOLS_VERSION,
            "request_version": CONTEXT_TOOL_REQUEST_VERSION,
            "formal_context_only": True,
            "binding_origin": SERVER_CONTEXT_BINDING_ORIGIN,
            "results": tool_results,
            **(
                {COUNTERPARTY_BUNDLE_KEY: counterparty_parties}
                if counterparty_parties
                else {}
            ),
            **({LEDGER_IDENTITY_BUNDLE_KEY: ledger} if ledger else {}),
            **({PROCESSOR_INPUT_CONTEXT_KEY: processor_inputs} if processor_inputs else {}),
        }
        if tool_results or counterparty_parties or ledger or processor_inputs
        else None
    )
    return DeterministicContextResult(
        tool_bundle=tool_bundle,
        failures=tuple(
            failure for result in results for failure in result.failures
        ),
        context_call_count=sum(
            result.context_call_count for result in results
        ),
    )


# 登记方搬走的规划函数要用的同一套查询拼装（公开名，经 agent_runtime.public 给出）。
context_fact_value = _fact_value
context_query_payload = _query_payload
context_evidence_source_ref = _evidence_source_ref
