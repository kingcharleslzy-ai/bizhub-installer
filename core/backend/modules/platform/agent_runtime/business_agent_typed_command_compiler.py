"""Compile source-bound facts into server-owned typed Owner commands."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import math
import re
from typing import Any, Iterable

from jsonschema import Draft202012Validator, ValidationError

from .business_agent_correction_trace import (
    append_correction_trace,
    correction_fact_changes,
)
from .business_agent_registry import (
    COMPILED_CANDIDATE_VERSION,
    OWNER_COMMAND_VERSION,
    runtime_fingerprint,
    RuntimeRecordSpec,
    evidence_field_path,
    get_runtime_record_spec,
    owner_payload_schema_for_record,
    read_materialized_field_value,
    stable_json,
)
from .business_agent_owner_command_v1 import OwnerCommandV1
from .compiler_policy import compiler_policy, warehouse_event_record_types
from backend.modules.trade_core.public import bind_command_fields
from .semantic_fact_helpers import (
    MASTER_ID_FIELD_NAME_FIELDS,
    normalized_party_source_text as _normalized_party_source_text,
)
from backend.kernel.runtime.public import (
    finite_decimal,
    identifier_grammar,
    is_crystal_id,
    parse_quantity_num,
)
from .trade_semantic_policy_buyer_order import (
    apply_customer_order_context_evidence,
)

from backend.kernel.runtime.public import DecimalSpec, quantize_decimal

_NUMERIC_SCALE_2_UP = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_UP, signed_zero=True)


PATH_INDEX_RE = re.compile(r"\[\d+\]|\.\d+(?=\.|$)")
VISUAL_IDENTITY_TOKENS = (
    "crystal",
    "furnace",
    "quantity",
    "piece_count",
    "weight",
    "price",
    "invoice",
    "tracking",
    "reference",
    "item_code",
    "po_number",
    "packing_slip",
)


class BusinessAgentCompileError(RuntimeError):
    """Technical source/contract/compiler error; never a business Review."""

    def __init__(
        self,
        message: str,
        *,
        source_refs: Iterable[str] = (),
        retryable: bool = True,
        detail_zh: str = "",
    ) -> None:
        super().__init__(message)
        self.source_refs = tuple(sorted(set(source_refs)))
        self.retryable = retryable
        # 哪里不对的中文明细（原因码在 message 里不变）：读单交单时退回模型改用（#3668）。
        self.detail_zh = detail_zh


@dataclass(frozen=True)
class CompiledCandidateV1:
    schema_version: str
    agent_name: str
    business_date: str
    record_type: str
    source_key: str
    source_refs: tuple[str, ...]
    observation_key: str
    idempotency_key: str
    owner_record_type: str | None
    effect: str
    command: OwnerCommandV1
    command_hash: str
    evidence_hash: str
    tool_trace_refs: tuple[str, ...]
    business_risks: tuple[dict[str, Any], ...]
    runtime_fingerprint: str
    candidate_ref: str = ""
    # Internal: the identity keys this source would have had under the old
    # spelling-dependent identity (``35.0`` vs ``35``), set only when they
    # differ.  The coordinator keeps them when the decision journal already
    # knows the source under that old key, so no prior decision is missed.
    legacy_identity: dict[str, str] | None = None
    # Internal visual-verification input. Some compilers intentionally merge
    # rows for the Owner command, while field evidence still points at the
    # original semantic rows. Keep those source-aligned facts out of the
    # persisted Owner payload so blind reads bind to the correct image row.
    visual_facts: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "agent_name": self.agent_name,
            "business_date": self.business_date,
            "record_type": self.record_type,
            "source_key": self.source_key,
            "source_refs": list(self.source_refs),
            "observation_key": self.observation_key,
            "idempotency_key": self.idempotency_key,
            "owner_record_type": self.owner_record_type,
            "effect": self.effect,
            "command": self.command,
            "command_hash": self.command_hash,
            "evidence_hash": self.evidence_hash,
            "tool_trace_refs": list(self.tool_trace_refs),
            "business_risks": list(self.business_risks),
            "runtime_fingerprint": self.runtime_fingerprint,
            "candidate_ref": self.candidate_ref,
        }


@dataclass(frozen=True)
class CompiledBatchV1:
    candidates: tuple[CompiledCandidateV1, ...]
    covered_source_refs: tuple[str, ...]
    non_business_source_refs: tuple[str, ...]
    source_retry_refs: tuple[str, ...]


def _digest(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def _project_to_schema(
    value: Any,
    schema: dict[str, Any],
) -> Any:
    schema_type = schema.get("type")
    if schema_type == "object" and isinstance(value, dict):
        properties = schema.get("properties") or {}
        return {
            key: _project_to_schema(value.get(key), child)
            for key, child in properties.items()
        }
    if schema_type == "array" and isinstance(value, list):
        item_schema = schema.get("items") or {}
        return [
            _project_to_schema(item, item_schema) for item in value
        ]
    return deepcopy(value)


def _unique_entry_value(
    entries: list[dict[str, Any]],
    field: str,
) -> str | None:
    """Return the one distinct value the entries state for ``field``.

    A document-level field may summarize its lines only when every line that
    writes it writes the same value.  ``entries[0]`` is a position, not
    evidence that the value covers the other lines, so a mixed document
    returns ``None``: the field stays empty and its normal required-field gate
    opens Review instead of silently relabelling the rest of the document.
    """

    values = [
        str(item.get(field) or "").strip()
        for item in entries
        if isinstance(item, dict) and str(item.get(field) or "").strip()
    ]
    if not values or len(set(values)) != 1:
        return None
    return values[0]


def _carry_chosen_identifiers(
    target: dict[str, Any], edited: dict[str, Any], original: dict[str, Any], schema: dict[str, Any],
    facts_schema: dict[str, Any] | None = None,
) -> None:
    """这次答复/编辑新定下的负责方栏位随同一行带进入账草稿。

    事实格式里没有这些栏位，重新编译会把它筛掉：主数据编号（如续办 master_data 的 formal_ref），
    以及明细行上只在入账格式登记、事实格式没有的栏位（如加工任务选定的领料凭证、籽晶数量）。
    原样没动的旧主数据编号不带：名称改了就按新名称重认，不让旧编号顶替。工作台补记的“原内容”就是这次编辑，
    所以入账格式独有的栏有值就带。
    """

    id_fields = {field for _domain, field in MASTER_ID_FIELD_NAME_FIELDS}

    def carry(dst: dict[str, Any], src: dict[str, Any], before: dict[str, Any], fields: set[str],
              owner_only: set[str] = frozenset()) -> None:
        for field in fields:
            if src.get(field) in (None, ""):
                continue
            if field in owner_only:
                # 入账格式独有的栏（领料凭证、籽晶数量）：编译没给值才带，编译算出来的（应收、金额）以编译为准。
                if dst.get(field) in (None, ""):
                    dst[field] = src[field]
            elif src.get(field) != before.get(field):
                dst[field] = src[field]  # 主数据编号只带这次新选的

    properties = schema.get("properties") or {}
    # 明细行上服务端从事实编出来的栏（晶体号、工序等）不在此列：凡是任何一组事实明细里有的都不带。
    fact_row_fields = {
        field for prop in ((facts_schema or {}).get("properties") or {}).values() if isinstance(prop, dict)
        for field in ((prop.get("items") or {}).get("properties") or {})
    }
    carry(target, edited, original, id_fields & set(properties))
    for name, prop in properties.items():
        rows, targets = edited.get(name), target.get(name)
        before_rows = original.get(name) if isinstance(original.get(name), list) else []
        if isinstance(prop, dict) and isinstance(rows, list) and isinstance(targets, list):
            item_props = set((prop.get("items") or {}).get("properties") or {})
            owner_only = (item_props - fact_row_fields - id_fields) if facts_schema else set()
            for index, (row, dst) in enumerate(zip(rows, targets)):
                if isinstance(row, dict) and isinstance(dst, dict):
                    before = before_rows[index] if index < len(before_rows) and isinstance(before_rows[index], dict) else {}
                    carry(dst, row, before, (id_fields & item_props) | owner_only, owner_only)


def _human_edit_fact_projection(
    *,
    record_type: str,
    business_date: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Project the current editor payload into the canonical fact vocabulary.

    The workbench historically displays owner-shaped payloads.  This adapter
    translates only JSON explicitly submitted by the user; it never reads a
    historical Agent recommendation as write authority and never revives an
    old gate or model action field.
    """

    projected = deepcopy(payload)
    projected["business_date"] = (
        projected.get("business_date") or business_date
    )

    if record_type in {"finished_product", "processing_slice_count"}:
        for entry in projected.get("entries") or []:
            if not isinstance(entry, dict) or entry.get("quality") == "unknown":
                continue
            # Validate the existing operation/quality conflict before adapting
            # legal editor aliases. Canonical observations remain unchanged.
            normalized = compiler_policy().typed.normalize_finished_product_quality(entry)
            if entry.get("quality") not in {"good", "defective", "scrap", "not_indicated"}:
                entry["quality"] = normalized
        return projected

    if record_type == "growth_daily_log":
        normalized_entries: list[dict[str, Any]] = []
        for raw in projected.get("entries") or []:
            if not isinstance(raw, dict):
                continue
            entry = deepcopy(raw)
            furnace_nos = entry.get("furnace_nos")
            activity_text = str(
                entry.get("activity_text") or ""
            ).strip()
            if not entry.get("entry_kind"):
                if isinstance(furnace_nos, list) and furnace_nos:
                    entry["entry_kind"] = "furnace_list"
                elif activity_text:
                    entry["entry_kind"] = "narrative_summary"
            entry.setdefault("furnace_nos", [])
            entry.setdefault("activity_text", None)
            normalized_entries.append(entry)
        projected["entries"] = normalized_entries
        projected.setdefault("notes", None)
        return projected

    if record_type in {
        "sales_batch",
        "sales_return_inbound",
        "customer_order",
    }:
        raw_entries = projected.get("entries")
        entries = [
            deepcopy(item)
            for item in raw_entries or []
            if isinstance(item, dict)
        ]
        if record_type == "customer_order" and not entries:
            entries = [
                {
                    "item_name": projected.get("product_name"),
                    "spec": projected.get("spec_hint")
                    or projected.get("spec"),
                    "quantity": projected.get("quantity_num")
                    or projected.get("quantity"),
                    "unit": projected.get("quantity_unit"),
                }
            ]
        normalized_entries: list[dict[str, Any]] = []
        for raw in entries:
            entry = deepcopy(raw)
            raw_quantity = entry.get("quantity")
            if (
                raw_quantity not in (None, "")
                and not isinstance(raw_quantity, (int, float))
            ):
                parsed_quantity = parse_quantity_num(raw_quantity)
                if parsed_quantity is not None:
                    entry["quantity"] = parsed_quantity
                    if not entry.get("unit"):
                        unit_match = re.search(
                            r"(片|块|个|件|只|张|pcs?)\s*$",
                            str(raw_quantity),
                            re.IGNORECASE,
                        )
                        if unit_match:
                            entry["unit"] = unit_match.group(1)
            entry["item_name"] = (
                entry.get("item_name")
                or entry.get("product_name")
            )
            entry["unit"] = (
                entry.get("unit")
                or entry.get("quantity_unit")
            )
            entry = compiler_policy().typed.normalize_human_sales_states(entry)
            normalized_entries.append(entry)
        projected["entries"] = normalized_entries
        first = normalized_entries[0] if normalized_entries else {}
        projected["customer_name"] = (
            projected.get("customer_name")
            or _unique_entry_value(normalized_entries, "customer_name")
        )
        if record_type == "customer_order":
            projected["document_role"] = "customer_order"
            projected["fulfillment_status"] = (
                projected.get("fulfillment_status")
                or "pending_fulfillment"
            )
        elif projected.get("document_role") in (None, ""):
            projected["document_role"] = (
                "shipment"
                if projected.get("tracking_no")
                or first.get("ship_date")
                else "unknown"
            )
        return projected

    if record_type == "coating_outbound_processing":
        raw_entries = projected.get("items")
        if not isinstance(raw_entries, list):
            raw_entries = projected.get("entries")
        entries = [
            deepcopy(item)
            for item in raw_entries or []
            if isinstance(item, dict)
        ]
        normalized_items: list[dict[str, Any]] = []
        for raw in entries:
            item = deepcopy(raw)
            sent_quantity = item.get("sent_quantity")
            received_quantity = item.get("received_quantity")
            item["quantity"] = (
                item.get("quantity")
                if item.get("quantity") not in (None, "")
                else sent_quantity
                if sent_quantity not in (None, "")
                else received_quantity
            )
            item["item_name"] = (
                item.get("item_name")
                or item.get("product_name")
                or item.get("crystal_type")
            )
            item["unit"] = item.get("unit") or "片"
            if item.get("processing_operation") in (None, ""):
                item["processing_operation"] = "not_indicated"
            normalized_items.append(item)
        projected["items"] = normalized_items
        projected["vendor_name"] = (
            projected.get("vendor_name")
            or _unique_entry_value(entries, "vendor_name")
        )
        if projected.get("direction") in (None, ""):
            projected["direction"] = (
                "return_inbound"
                if any(
                    item.get("received_quantity") not in (None, "")
                    for item in entries
                )
                else "outbound"
            )
        return projected

    if record_type == "return_case_correction":
        projected["items"] = [
            compiler_policy().typed.normalize_human_sales_states(item)
            for item in projected.get("items") or [] if isinstance(item, dict)
        ]
        return projected

    if record_type == "slice_sales_return":
        projected["piece_count"] = (
            projected.get("piece_count")
            or projected.get("returned_quantity")
        )
        projected["outcomes"] = [
            {
                **deepcopy(item),
                "outcome": item.get("outcome") or item.get("outcome_kind"),
            }
            for item in projected.get("outcomes") or []
            if isinstance(item, dict)
        ]
        return projected

    if record_type == "procurement_batch":
        for entry in projected.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("inventory_effect") == "material_inventory_inbound":
                entry["inventory_effect"] = "receipt"
        return projected

    if record_type not in warehouse_event_record_types():
        return projected
    return compiler_policy().typed.project_human_warehouse_event_payload(projected, record_type=record_type)


def _source_message_id(source: dict[str, Any]) -> int | None:
    value = source.get("message_id")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _path_values(value: Any, path: str) -> list[Any]:
    current = [value]
    for raw_part in str(path).split("."):
        is_array = raw_part.endswith("[]")
        part = raw_part[:-2] if is_array else raw_part
        next_values: list[Any] = []
        for item in current:
            if not isinstance(item, dict):
                continue
            selected = item.get(part)
            if is_array:
                if isinstance(selected, list):
                    next_values.extend(selected)
            else:
                next_values.append(selected)
        current = next_values
    return current


def _normalized_evidence_path(value: Any) -> str:
    return PATH_INDEX_RE.sub("[]", str(value or "").strip())


def _materialized_path_from_json_pointer(pointer: str) -> str | None:
    """Translate a validated payload pointer to the evidence path vocabulary."""

    if (
        not isinstance(pointer, str)
        or not pointer.startswith("/")
        or pointer == "/"
    ):
        return None
    tokens = [
        token.replace("~1", "/").replace("~0", "~")
        for token in pointer[1:].split("/")
    ]
    if not tokens or not tokens[0] or tokens[0].isdigit():
        return None
    path = tokens[0]
    for token in tokens[1:]:
        if token.isdigit():
            path += f"[{int(token)}]"
        elif token:
            path += f".{token}"
        else:
            return None
    return path


def _compiler_field_evidence_after_answered_review(
    field_evidence: list[dict[str, Any]],
    answered_review_field_updates: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Keep source evidence for audit but not as authority over a verified answer."""

    answered_paths = {
        materialized
        for pointer in (answered_review_field_updates or {})
        for materialized in [_materialized_path_from_json_pointer(pointer)]
        if materialized is not None
    }
    if not answered_paths:
        return field_evidence
    filtered: list[dict[str, Any]] = []
    for item in field_evidence:
        try:
            materialized = evidence_field_path(item)
        except ValueError:
            materialized = ""
        if materialized not in answered_paths:
            filtered.append(item)
    return filtered


def _field_path_value(facts: dict[str, Any], path: str) -> Any:
    text = str(path or "").strip()
    if "[]" in text:
        values = _path_values(facts, text)
        if not values:
            raise KeyError(text)
        return values
    found, value = read_materialized_field_value(
        facts,
        text,
    )
    if not found:
        raise KeyError(text)
    return value


def _validate_field_evidence_paths(
    *,
    raw_observation: dict[str, Any],
    source_refs: tuple[str, ...],
) -> None:
    facts = raw_observation.get("facts")
    if not isinstance(facts, dict):
        raise BusinessAgentCompileError(
            "observation_facts_not_object",
            source_refs=source_refs,
        )
    for item in raw_observation.get("field_evidence") or []:
        if not isinstance(item, dict):
            continue
        source_ref = str(item.get("source_ref") or "")
        try:
            field = evidence_field_path(item)
        except ValueError as exc:
            raise BusinessAgentCompileError(
                f"field_evidence_reference_invalid:{exc}",
                source_refs=(source_ref,),
            ) from exc
        if source_ref not in source_refs:
            raise BusinessAgentCompileError(
                f"field_evidence_source_out_of_observation:{source_ref}",
                source_refs=(source_ref,),
            )
        try:
            _field_path_value(facts, field)
        except KeyError as exc:
            raise BusinessAgentCompileError(
                f"field_evidence_path_invalid:{field}",
                source_refs=(source_ref,),
            ) from exc


def _validate_visual_identity_evidence(
    *,
    spec: RuntimeRecordSpec,
    raw_observation: dict[str, Any],
    source_refs: tuple[str, ...],
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    if not any(
        bool(
            source_catalog[source_ref].get("image_local_path")
            or source_catalog[source_ref].get("image_paths")
        )
        for source_ref in source_refs
    ):
        return
    evidence_paths = {
        _normalized_evidence_path(
            evidence_field_path(item)
        )
        for item in raw_observation.get("field_evidence") or []
        if isinstance(item, dict)
        and str(item.get("source_ref") or "") in source_refs
    }
    facts = raw_observation.get("facts") or {}
    missing: list[str] = []
    for identity_path in spec.identity_fields:
        normalized = _normalized_evidence_path(identity_path)
        if not any(
            token in normalized.casefold()
            for token in VISUAL_IDENTITY_TOKENS
        ):
            continue
        visible_values = [
            value
            for value in _path_values(facts, identity_path)
            if value not in (None, "", [])
        ]
        if (
            spec.record_type == "growth_crystal_prep"
            and identity_path == "crystal_type"
            and visible_values
        ):
            crystal_type = str(visible_values[0]).strip().upper()
            crystal_ids = [
                str(value).strip().upper()
                for value in _path_values(facts, "items[].crystal_id")
                if value not in (None, "", [])
            ]
            crystal_evidence_indexes = {
                item.get("item_index")
                for item in raw_observation.get("field_evidence") or []
                if isinstance(item, dict)
                and str(item.get("source_ref") or "") in source_refs
                and _normalized_evidence_path(evidence_field_path(item))
                == "items[].crystal_id"
                and isinstance(item.get("item_index"), int)
            }
            if (
                crystal_ids
                and all(
                    is_crystal_id(crystal_id, exact=True, crystal_type=crystal_type)
                    for crystal_id in crystal_ids
                )
                and crystal_evidence_indexes == set(range(len(crystal_ids)))
            ):
                # The crystal type is derived from every label's mandatory K/L first
                # line. There is no separate printed ``crystal_type`` field
                # to blind-read once all ordered identities carry image
                # evidence and agree with that derived type.
                continue
        if (
            spec.record_type == "growth_daily_log"
            and identity_path == "crystal_type"
            and visible_values
            and {
                str(value).strip().upper() for value in visible_values
            }.issubset(rule.code for rule in identifier_grammar().crystal_types)
        ):
            # The Growth semantic Agent classifies the physical worksheet from
            # its complete title template, layout and row structure. There is
            # no standalone crystal-type cell that can carry local evidence;
            # requiring one would reject a correctly classified growth sheet
            # whenever the title token itself is partly obscured.
            continue
        if (
            spec.record_type == "sales_batch"
            and identity_path == "entries[].quantity"
            and visible_values
            and all(value == 1 for value in visible_values)
        ):
            entries = facts.get("entries")
            crystal_evidence_indexes = {
                item.get("item_index")
                for item in raw_observation.get("field_evidence") or []
                if isinstance(item, dict)
                and str(item.get("source_ref") or "") in source_refs
                and _normalized_evidence_path(evidence_field_path(item))
                == "entries[].crystal_id"
                and isinstance(item.get("item_index"), int)
            }
            if (
                isinstance(entries, list)
                and entries
                and all(
                    isinstance(entry, dict)
                    and bool(str(entry.get("crystal_id") or "").strip())
                    and entry.get("quantity") == 1
                    for entry in entries
                )
                and crystal_evidence_indexes == set(range(len(entries)))
            ):
                # One visibly identified crystal row is structurally one
                # piece.  Shipping-detail sheets often have no quantity
                # column, so requiring separate visual quantity evidence
                # makes the blind reader consume the adjacent weight column.
                continue
        if visible_values and normalized not in evidence_paths:
            missing.append(identity_path)
    if missing:
        raise BusinessAgentCompileError(
            "visual_identity_evidence_missing:"
            + ",".join(sorted(missing)),
            source_refs=source_refs,
        )


def _identity_number(value: Any) -> Any:
    """Identity compares numbers by value, not by the model's spelling.

    Model JSON gives ``35`` or ``35.0`` (or ``3.5e1``) for the same count;
    every integral float becomes the int so those spellings share one key.
    Non-integral floats already serialize canonically and stay as they are.
    """

    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return value


def _identity_payload(
    spec: RuntimeRecordSpec,
    *,
    facts: dict[str, Any],
    source_refs: tuple[str, ...],
    canonical_numbers: bool = False,
) -> dict[str, Any]:
    identity: dict[str, Any] = {}
    for path in spec.identity_fields:
        values = [
            _identity_number(value) if canonical_numbers else value
            for value in _path_values(facts, path)
            if value not in (None, "", [])
        ]
        identity[path] = values
    if not any(identity.values()):
        identity["source_refs"] = list(source_refs)
    return identity


def _normalized_crystal_id(value: Any) -> str:
    return re.sub(
        r"[\s#＃]+",
        "",
        str(value or "").strip().upper(),
    )


def _append_business_note(current: Any, note: str) -> str:
    # Compare note segments, not whole strings: a persisted payload recompiled
    # in a later human-edit round already carries the note this call appends.
    parts = [
        segment.strip()
        for item in (current, note)
        for segment in str(item or "").split("；")
        if segment.strip()
    ]
    return "；".join(dict.fromkeys(parts))


def _business_number(value: Decimal) -> int | float:
    normalized = quantize_decimal(value, _NUMERIC_SCALE_2_UP)
    if normalized == normalized.to_integral_value():
        return int(normalized)
    return float(normalized)


def _unique_formal_default(
    formal_context: list[dict[str, Any]],
    key: str,
    *,
    note: str | None = None,
) -> tuple[Any | None, int, str | None]:
    """One unique formal-candidate default, with its mandatory trail note.

    Promoted from the coating-return closure's private lookup: a default
    fill may happen only when the formal context holds exactly one distinct
    non-empty row value for ``key`` (zero or several candidates keep the
    original Review question).  ``note`` is the closure-trail template the
    caller renders with ``value=value``; the rendered segment is returned
    only for the unique case so a default can never be taken silently.
    """
    values: list[Any] = []
    for result in formal_context:
        if not isinstance(result, dict):
            continue
        for row in result.get("rows") or []:
            if not isinstance(row, dict):
                continue
            value = row.get(key)
            if value not in (None, "") and value not in values:
                values.append(value)
    value = values[0] if len(values) == 1 else None
    rendered_note = (
        note.format(value=value)
        if value is not None and note is not None
        else None
    )
    return (value, len(values), rendered_note)


def _formal_master_identities(
    formal_context: list[dict[str, Any]],
    *,
    role: str,
    minimum_score: float,
) -> dict[str, tuple[str, int | None]]:
    identities: dict[str, tuple[str, int | None]] = {}
    for result in formal_context:
        if not isinstance(result, dict):
            continue
        master = result.get("master_context")
        role_context = (
            master.get(role)
            if isinstance(master, dict)
            else None
        )
        candidates = (
            role_context.get("candidates")
            if isinstance(role_context, dict)
            else []
        )
        for item in candidates or []:
            if (
                not isinstance(item, dict)
                or item.get("status") != "active"
                or float(item.get("score") or 0) < minimum_score
            ):
                continue
            label = str(item.get("canonicalLabel") or "").strip()
            entity_id = item.get("entityId")
            identity = str(
                f"id:{entity_id}"
                if str(entity_id or "").isdigit()
                else item.get("canonicalRef") or ""
            ).strip()
            if not label or not identity:
                continue
            parsed_id = (
                int(entity_id)
                if str(entity_id or "").isdigit()
                else None
            )
            identities[identity] = (label, parsed_id)
    return identities


def _unique_formal_customer_identity(
    formal_context: list[dict[str, Any]],
    *,
    party_alias_canonical_map: dict[str, int] | None = None,
    allow_master_context: bool = True,
    allow_historical_rows: bool = True,
    expected_customer_name: str | None = None,
) -> tuple[str | None, int | None]:
    policy = compiler_policy().typed

    def register(
        identities: dict[str, tuple[str, int | None]],
        *,
        label: str,
        parsed_id: int | None,
    ) -> None:
        # One formal party may be written as its canonical name, a confirmed
        # alias, or a bare row label.  Fold every wording onto its party id
        # first so two wordings (and the parsed row id) of one party stay one
        # identity, while two different formal parties never merge.
        folded_id = (
            party_alias_canonical_map.get(
                _normalized_party_source_text(label)
            )
            if party_alias_canonical_map
            else None
        )
        if folded_id is not None:
            key = f"id:{folded_id}"
        elif parsed_id is not None:
            key = f"id:{parsed_id}"
        else:
            key = f"name:{_normalized_party_source_text(label)}"
        existing = identities.get(key)
        if existing is None or (existing[1] is None and parsed_id is not None):
            identities[key] = (label, parsed_id)

    identities: dict[str, tuple[str, int | None]] = {}
    expected_norm = _normalized_party_source_text(expected_customer_name) if expected_customer_name else ""
    if allow_master_context:
        for result in formal_context:
            if not isinstance(result, dict):
                continue
            master = result.get("master_context")
            role_context = master.get("customer") if isinstance(master, dict) else None
            if not isinstance(role_context, dict):
                continue
            raw_text = str(role_context.get("rawText") or "").strip()
            if expected_norm and raw_text and _normalized_party_source_text(raw_text) != expected_norm:
                continue
            for item in role_context.get("candidates") or []:
                if not isinstance(item, dict) or item.get("status") != "active":
                    continue
                if not (
                    float(item.get("score") or 0) >= 0.99
                    or policy.is_safe_unique_party_containment_candidate(raw_text, item)
                ):
                    continue
                label = str(item.get("canonicalLabel") or "").strip()
                entity_id = item.get("entityId")
                identity = str(
                    f"id:{entity_id}"
                    if str(entity_id or "").isdigit()
                    else item.get("canonicalRef") or ""
                ).strip()
                if not label or not identity:
                    continue
                parsed_id = int(entity_id) if str(entity_id or "").isdigit() else None
                register(identities, label=label, parsed_id=parsed_id)
    for result in formal_context:
        if not isinstance(result, dict):
            continue
        for row in result.get("rows") or []:
            if not isinstance(row, dict):
                continue
            is_open_delivery = (
                row.get("relation_subtype")
                == "exact_open_customer_order_delivery_signature"
            )
            if not allow_historical_rows and not is_open_delivery:
                continue
            label = str(row.get("customer_name") or "").strip()
            entity_id = row.get("customer_party_id")
            if not label:
                continue
            if expected_norm:
                # 显式写明客户名时，无论历史发货行还是未发订单行都绝不能把单上明写的客户静默改写成另一家客户：
                # 仅允许行客户与所写客户名归一化一致，或与已命中的主档同一 party_id。
                parsed_row_id = int(entity_id) if str(entity_id).isdigit() else None
                same_name = _normalized_party_source_text(label) == expected_norm
                same_master = parsed_row_id is not None and f"id:{parsed_row_id}" in identities
                if not (same_name or same_master):
                    continue
            if str(entity_id).isdigit():
                register(
                    identities,
                    label=label,
                    parsed_id=int(entity_id),
                )
            else:
                register(identities, label=label, parsed_id=None)
    if len(identities) != 1:
        return None, None
    return next(iter(identities.values()))


def _unique_exact_open_customer_order_delivery(
    formal_context: list[dict[str, Any]],
) -> dict[str, Any] | None:
    rows: dict[int, dict[str, Any]] = {}
    for result in formal_context:
        if not isinstance(result, dict):
            continue
        for row in result.get("rows") or []:
            if (
                not isinstance(row, dict)
                or row.get("relation_subtype")
                != "exact_open_customer_order_delivery_signature"
                or not str(row.get("sales_plan_message_id") or "").isdigit()
            ):
                continue
            rows[int(row["sales_plan_message_id"])] = row
    return next(iter(rows.values())) if len(rows) == 1 else None


def _enrich_facts_from_formal_context(
    *,
    spec: RuntimeRecordSpec,
    facts: dict[str, Any],
    formal_context: list[dict[str, Any]],
    party_alias_canonical_map: dict[str, int] | None = None,
) -> None:
    """Fill server-selected formal defaults in place.

    Every default the compiler takes from the formal context leaves a trace
    in the payload notes with the human-readable reason.
    """

    policy = compiler_policy().typed
    if spec.compiler_key in {
        "sales_return_inbound",
        "mail_return_dispatch",
        "mail_quality_reject",
        "mail_return_case_correction",
    }:
        formal_rows = [
            row
            for result in formal_context
            if isinstance(result, dict)
            for row in result.get("rows") or []
            if isinstance(row, dict)
        ]
        formal_rows.extend(
            sales_item
            for row in tuple(formal_rows)
            for sales_item in row.get("sales_items") or []
            if isinstance(sales_item, dict)
        )
        collection = (
            "entries"
            if spec.compiler_key == "sales_return_inbound"
            else "items"
        )
        mapped_rows: list[dict[str, Any]] = []
        external_ids: list[str] = []
        for entry in facts.get(collection) or []:
            if not isinstance(entry, dict):
                continue
            if spec.compiler_key != "mail_return_case_correction" and entry.get("return_origin"):
                # A native selection has already been made by the model.
                # Copy only the matching tool row's canonical internal number;
                # the return Owner re-reads and validates the line at write time.
                selected = next((row for row in formal_rows if row.get("return_origin") == entry["return_origin"]), None)
                if selected is not None and not entry.get("crystal_id"):
                    entry["crystal_id"] = selected.get("crystal_id")
                if selected is not None:
                    for note in selected.get("reference_notes") or ():
                        entry["notes"] = _append_business_note(entry.get("notes"), note)
                continue
            external_id = str(
                entry.get("external_crystal_id") or ""
            ).strip()
            if (
                not external_id
                and spec.compiler_key == "mail_return_case_correction"
            ):
                observed_label = str(
                    entry.get("crystal_id") or ""
                ).strip()
                if (
                    observed_label
                    and not is_crystal_id(observed_label, exact=True)
                ):
                    external_id = observed_label
            if not external_id:
                continue
            external_ids.append(external_id)
            matches = {
                (
                    int(row["sales_order_id"]),
                    int(row["sales_rough_crystal_item_id"]),
                    str(row["crystal_id"]).strip().upper(),
                )
                for row in formal_rows
                if str(row.get("external_crystal_id") or "").strip()
                == external_id
                and str(row.get("sales_order_id") or "").isdigit()
                and str(
                    row.get("sales_rough_crystal_item_id") or ""
                ).isdigit()
                and str(row.get("crystal_id") or "").strip()
            }
            if len(matches) != 1:
                continue
            sales_order_id, rough_item_id, crystal_id = next(iter(matches))
            matching_row = next(
                row
                for row in formal_rows
                if str(row.get("sales_order_id") or "").isdigit()
                and int(row["sales_order_id"]) == sales_order_id
                and str(
                    row.get("sales_rough_crystal_item_id") or ""
                ).isdigit()
                and int(row["sales_rough_crystal_item_id"])
                == rough_item_id
                and str(row.get("crystal_id") or "").strip().upper()
                == crystal_id
            )
            observed_crystal_id = str(
                entry.get("crystal_id") or ""
            ).strip().upper()
            if (
                spec.compiler_key == "sales_return_inbound"
                and observed_crystal_id
            ):
                continue
            if (
                observed_crystal_id
                and observed_crystal_id != crystal_id
                and not (
                    spec.compiler_key == "mail_return_case_correction"
                    and observed_crystal_id == external_id.upper()
                )
            ):
                continue
            mapped_rows.append(matching_row)
            if (
                entry.get("crystal_id") in (None, "")
                or (
                    spec.compiler_key == "mail_return_case_correction"
                    and observed_crystal_id == external_id.upper()
                )
            ):
                entry["crystal_id"] = crystal_id
            if (
                spec.compiler_key in {"mail_return_dispatch", "mail_quality_reject"}
                and entry.get("original_weight_g") in (None, "")
                and matching_row.get("weight_g") not in (None, "")
            ):
                # Formal rows carry exact decimal text ("425.0000000000"); the
                # Owner command schema takes a number.
                entry["original_weight_g"] = _business_number(
                    Decimal(str(matching_row["weight_g"]))
                )
            entry["notes"] = _append_business_note(
                entry.get("notes"),
                (
                    f"客户晶体编号{external_id}；正式发货映射"
                    f"sales_order_id={sales_order_id}；"
                    f"sales_rough_crystal_item_id={rough_item_id}"
                ),
            )
        if (
            spec.compiler_key == "mail_quality_reject"
            and external_ids
            and len(mapped_rows) == len(external_ids)
        ):
            facts["sales_order_ids"] = sorted({int(row["sales_order_id"]) for row in mapped_rows})
        if (
            spec.compiler_key in {"mail_return_dispatch", "mail_quality_reject"}
            and external_ids
            and len(mapped_rows) == len(external_ids)
            and len(
                {
                    int(row["sales_order_id"])
                    for row in mapped_rows
                }
            )
            == 1
        ):
            for key in ("po_number", "shipment_num"):
                values = {
                    str(row.get(key) or "").strip()
                    for row in mapped_rows
                    if str(row.get(key) or "").strip()
                }
                if len(values) == 1 and facts.get(key) in (None, ""):
                    facts[key] = next(iter(values))
    if spec.compiler_key in {"mail_quality_reject", "mail_return_dispatch"}:
        _normalize_mail_return_disposition_from_items(facts)
    if spec.compiler_key in {
        "mail_quality_reject",
        "mail_return_dispatch",
    }:
        has_external_labels = any(
            str(item.get("external_crystal_id") or "").strip()
            for item in facts.get("items") or []
            if isinstance(item, dict)
        )
        if not has_external_labels:
            for field in ("po_number", "shipment_num"):
                value, _, _ = _unique_formal_default(
                    formal_context,
                    field,
                )
                if value and facts.get(field) in (None, ""):
                    facts[field] = str(value)
    if spec.compiler_key == "sales_batch" and not str(
        facts.get("customer_name") or ""
    ).strip():
        # #4131（规则 4/6 及 sales_extensions/agent_contracts.py）：中介或代收人指定的收件人每次可能不同，
        # 模型未填客户名时严禁按收件人历史自动替模型填死 customer_name/customer_party_id，
        # 避免跳过 sales_customer_identity_risks 提问而静默记错客户；仅针对真实历史发货行（排除未发在办订单）留非约束性提示备注。
        recipient_name = str(facts.get("recipient_name") or "").strip()
        recipient_address = str(facts.get("recipient_address") or "").strip()
        if recipient_name or recipient_address:
            historical_customers = {
                str(row.get("customer_name") or "").strip()
                for result in formal_context
                if isinstance(result, dict)
                and str(result.get("relation_type") or "") == "sales_order"
                for row in result.get("rows") or []
                if isinstance(row, dict)
                and row.get("relation_subtype") != "exact_open_customer_order_delivery_signature"
                and str(row.get("customer_name") or "").strip()
                and (
                    (recipient_name and str(row.get("recipient_name") or "").strip() == recipient_name)
                    or (recipient_address and str(row.get("recipient_address") or "").strip() == recipient_address)
                )
            }
            if len(historical_customers) == 1:
                customer_name = next(iter(historical_customers))
                identity = "/".join(
                    value
                    for value in (recipient_name, recipient_address)
                    if value
                )
                facts["notes"] = _append_business_note(
                    facts.get("notes"),
                    f"收件人 {identity} 历史曾发货给客户 {customer_name}（未自动代填，请核对商业客户）",
                )
    if spec.compiler_key == "sales_batch":
        # A packing/shipment source can omit the printed spec while the
        # customer's own PO already states it.  The customer-order PO query
        # channel already returns every PO line (po_number/spec/quantity/
        # weight_g); only when one entry's item_name/quantity/weight_g match
        # exactly one distinct PO-line spec is that entry's blank spec a
        # server-selected default, never a guess across an unrelated line.
        po_rows = [
            row
            for result in formal_context
            if isinstance(result, dict)
            and str(result.get("relation_type") or "") == "sales_order"
            for row in result.get("rows") or []
            if isinstance(row, dict)
            and str(row.get("po_number") or "").strip()
            and str(row.get("spec") or "").strip()
        ]
        if po_rows:
            for entry in facts.get("entries") or []:
                if (
                    not isinstance(entry, dict)
                    or str(entry.get("spec") or "").strip()
                ):
                    continue
                entry_item_name = str(
                    entry.get("item_name") or ""
                ).strip()
                entry_quantity = finite_decimal(entry.get("quantity"))
                entry_weight = finite_decimal(entry.get("weight_g"))
                matching_rows = [
                    row
                    for row in po_rows
                    if (
                        not entry_item_name
                        or str(row.get("product_name") or "").strip()
                        == entry_item_name
                    )
                    and (
                        entry_quantity is None
                        or finite_decimal(row.get("quantity"))
                        == entry_quantity
                    )
                    and (
                        entry_weight is None
                        or finite_decimal(row.get("weight_g"))
                        == entry_weight
                    )
                ]
                matched_specs = {
                    str(row["spec"]).strip() for row in matching_rows
                }
                if len(matched_specs) != 1:
                    continue
                po_number = str(matching_rows[0].get("po_number") or "")
                entry["spec"] = next(iter(matched_specs))
                facts["notes"] = _append_business_note(
                    facts.get("notes"),
                    f"来源未写规格；按客户订单 PO {po_number} 唯一规格闭合",
                )
    if (
        spec.compiler_key == "procurement_payment"
        and facts.get("business_classification") != "expense"
    ):
        procurement_rows = [
            row
            for result in formal_context
            if isinstance(result, dict)
            for row in result.get("rows") or []
            if isinstance(row, dict)
            and row.get("line_ref")
        ]
        numeric_closed_rows = [
            row
            for row in procurement_rows
            if isinstance(row.get("payment_numeric_closure"), dict)
            and row["payment_numeric_closure"].get("basis")
            == "supplier_date_payment_percentage_amount"
        ]
        numeric_closed_row = (
            numeric_closed_rows[0]
            if len(procurement_rows) == 1 and len(numeric_closed_rows) == 1
            else None
        )
        supplier_name, supplier_count, _ = _unique_formal_default(
            formal_context,
            "supplier",
        )
        supplier_party_id, party_count, _ = _unique_formal_default(
            formal_context,
            "supplier_party_id",
        )
        procurement_id, procurement_count, _ = _unique_formal_default(
            formal_context,
            "procurement_id",
        )
        line_ref, line_ref_count, _ = _unique_formal_default(
            formal_context,
            "line_ref",
        )
        if supplier_count == 1 and supplier_name not in (None, ""):
            facts["supplier_name"] = str(supplier_name)
        if party_count == 1 and supplier_party_id is not None and facts.get("supplier_party_id") is None:
            facts["supplier_party_id"] = int(supplier_party_id)
        if procurement_count == 1 and procurement_id is not None:
            # This is a server-selected formal relation, not a model fact.
            # Carrying its exact ID keeps Owner preview bound to the unique
            # procurement selected by the deterministic context query instead
            # of reopening a broad supplier/material search.
            facts["procurement_id"] = int(procurement_id)
        if line_ref_count == 1 and line_ref:
            # 通用单据行引用：切换后新采购行只有它（没有整数号），老行两样都有。
            facts["purchase_line_ref"] = str(line_ref)
        if numeric_closed_row is not None:
            # The image material wording may contain a one-character OCR
            # error.  Only the exact supplier + business date + percentage ×
            # formal total arithmetic is allowed to replace it, and only when
            # that arithmetic returns one formal procurement row.
            facts["purchase_line_ref"] = str(numeric_closed_row["line_ref"])
            if str(numeric_closed_row.get("procurement_id") or "").isdigit():
                facts["procurement_id"] = int(numeric_closed_row["procurement_id"])
            # 模型已选定物料时以它为准，不按算式命中的那行改名换物料。
            if str(numeric_closed_row.get("item_name") or "").strip() and facts.get("material_item_id") is None:
                facts["item_name"] = str(numeric_closed_row["item_name"])
            if str(
                numeric_closed_row.get("material_item_id") or ""
            ).isdigit() and facts.get("material_item_id") is None:
                facts["material_item_id"] = int(
                    numeric_closed_row["material_item_id"]
                )
    if spec.record_type in warehouse_event_record_types():
        compiler_policy().typed.fill_warehouse_event_formal_semantic(facts, formal_context=formal_context)
    if spec.compiler_key in {
        "sales_batch",
        "customer_order_context",
    }:
        # #4131：sales_batch 客户名未由模型填写时，不借收件人主档搜索或历史发货行替模型填死客户，
        # 仅允许 exact_open_customer_order_delivery_signature（在办未发订单精确收货签名）；
        # 若模型已明写客户名，只按该客户名核对主档，绝不用无关历史发货行改写单上明写的客户。
        explicit_customer_name = str(facts.get("customer_name") or "").strip() or None
        is_sales_batch = spec.compiler_key == "sales_batch"
        has_explicit_customer = bool(explicit_customer_name or facts.get("customer_party_id") is not None)
        policy.apply_sales_formal_identities(
            facts,
            formal_context,
            unique_formal_customer_identity=(
                lambda context: _unique_formal_customer_identity(
                    context,
                    party_alias_canonical_map=party_alias_canonical_map,
                    allow_master_context=(not is_sales_batch or has_explicit_customer),
                    allow_historical_rows=(not is_sales_batch or has_explicit_customer),
                    expected_customer_name=(explicit_customer_name if is_sales_batch else None),
                )
            ),
            unique_exact_open_customer_order_delivery=(
                _unique_exact_open_customer_order_delivery
            ),
        )


def _normalize_mail_return_disposition_from_items(
    facts: dict[str, Any],
) -> None:
    policy = compiler_policy().typed
    physical_flags = {
        item.get("physical_return_required")
        for item in facts.get("items") or []
        if isinstance(item, dict)
        and isinstance(item.get("physical_return_required"), bool)
    }
    facts["return_disposition"] = policy.resolve_mail_return_disposition(
        facts.get("return_disposition"),
        physical_flags,
    )


def _compile_payload(
    *,
    spec: RuntimeRecordSpec,
    facts: dict[str, Any],
    business_date: str,
    source_refs: tuple[str, ...],
    source_catalog: dict[str, dict[str, Any]],
    formal_context: list[dict[str, Any]],
    field_evidence: list[dict[str, Any]],
    party_alias_canonical_map: dict[str, int] | None = None,
    operation_at=None,
    unconfirmed_fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    payload = deepcopy(facts)
    message_ids = [
        message_id
        for source_ref in source_refs
        for message_id in [_source_message_id(source_catalog[source_ref])]
        if message_id is not None
    ]
    payload["source_refs"] = list(source_refs)
    payload["source_message_ids"] = message_ids
    payload["formal_context"] = deepcopy(formal_context)
    if spec.compiler_key == "sales_payment":
        payload = bind_command_fields(
            facts,
            allowed_fields=owner_payload_schema_for_record(spec.record_type)["properties"],
            server_fields={"source_refs": list(source_refs), "source_message_ids": message_ids,
                           "formal_context": deepcopy(formal_context)},
        )
    try:
        from .business_agent_registry import declared_answerable_uncertainty_fields
        unconfirmed_fields = tuple(sorted(set(unconfirmed_fields) | set(declared_answerable_uncertainty_fields(
            record_type=spec.record_type, owner_payload=payload, source_refs=source_refs, field_evidence=field_evidence))))
        from backend.kernel.runtime.public import document_catalog, normalize_processor_input_observation
        rule = document_catalog().existing_document_catalog().rule_for(spec.record_type)
        if rule is not None and rule.processor_carryover is not None:
            weights = [next((value for field in (*rule.line_measure_fields, "weight_g")
                if (value := finite_decimal(row.get(field))) is not None), None)
                for row in payload.get(rule.line_collection) or []]
            observed = normalize_processor_input_observation(payload,
                tolerance_g=rule.processor_input_tolerance, unconfirmed_role_fields=unconfirmed_fields,
                shipment_weight_g=sum(weights, Decimal(0))
                    if set(rule.document_types) & set(rule.processor_outbound_types)
                    and weights and all(value is not None for value in weights) else None)
            if observed is not None and payload.get("input_total_basis") == "combined_input" and payload.get("input_material_total_weight_g") is None:
                payload["input_material_total_weight_g"] = float(observed)
    except ValueError as exc:
        raise BusinessAgentCompileError(str(exc), source_refs=source_refs, retryable=False,
                                        detail_zh=getattr(exc, "detail_zh", "")) from exc
    materialize = compiler_policy().compile_owner_payload
    if materialize is None:
        raise ValueError("compiler_policy_compile_owner_payload_missing")
    try:
        materialize(
            spec=spec,
            payload=payload,
            source_refs=source_refs,
            source_catalog=source_catalog,
            formal_context=formal_context,
            field_evidence=field_evidence,
            party_alias_canonical_map=party_alias_canonical_map,
            operation_at=operation_at,
        )
    except ValueError as exc:
        raise BusinessAgentCompileError(str(exc), source_refs=source_refs, retryable=False,
                                        detail_zh=getattr(exc, "detail_zh", "")) from exc
    if not payload.get("business_date"):
        payload["business_date"] = business_date
    return payload


def _trace_index(
    tool_bundle: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    if tool_bundle is None:
        return {}
    index: dict[str, dict[str, Any]] = {}
    for item in tool_bundle.get("results") or []:
        if not isinstance(item, dict):
            continue
        trace_ref = str(item.get("trace_ref") or "").strip()
        if trace_ref:
            index[trace_ref] = item
    return index


def _formal_master_candidate_count(
    formal_context: list[dict[str, Any]],
    *,
    role: str,
) -> int:
    return len(
        _formal_master_identities(
            formal_context,
            role=role,
            minimum_score=0.75,
        )
    )


def _source_business_risks(
    *,
    spec: RuntimeRecordSpec,
    observation: dict[str, Any],
    coverage: dict[str, dict[str, Any]],
    source_catalog: dict[str, dict[str, Any]],
    formal_context: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    policy = compiler_policy().typed
    risks: list[dict[str, Any]] = []
    evidence = observation.get("field_evidence") or []
    facts = observation.get("facts") or {}
    required_paths = spec.required_fact_paths
    if spec.record_type == "procurement_batch":
        required_paths = policy.procurement_batch_evidence_fields(facts, required_paths)
    elif spec.record_type == "procurement_payment_evidence":
        required_paths = policy.procurement_payment_evidence_fields(
            facts.get("payment_method"), required_paths,
        )
    for path in required_paths:
        if (
            spec.record_type == "growth_daily_log"
            and path == "crystal_type"
            and not any(
                isinstance(entry, dict)
                and (
                    entry.get("furnace_nos")
                    or str(entry.get("activity_text") or "").strip()
                )
                for entry in facts.get("entries") or []
            )
        ):
            # An empty/blank worksheet has no formal Growth fact and is an
            # ignore candidate; it does not need a The crystal type identity merely to
            # close without Review. Every non-empty daily sheet remains
            # required to carry the whole-template classification.
            continue
        paths_to_check = (path,)
        if (
            spec.record_type == "growth_daily_log"
            and path == "entries[].stage"
        ):
            # A narrative summary is evidence-only prose, not a stage event.
            # Required child fields therefore apply only to concrete furnace
            # rows.  Keep indexed paths so one missing stage cannot be hidden
            # by a readable sibling row on the same worksheet.
            paths_to_check = tuple(
                f"entries[{index}].stage"
                for index, entry in enumerate(facts.get("entries") or [])
                if isinstance(entry, dict)
                and entry.get("entry_kind") == "furnace_list"
            )
        for required_path in paths_to_check:
            if (
                spec.record_type == "slice_sales_return"
                and required_path == "original_order_reference"
            ):
                origin, origin_count, _ = _unique_formal_default(formal_context, "return_origin")
                if origin_count == 1 and origin is not None:
                    continue
                if policy.slice_return_batch_context_attempted(formal_context):
                    # The source omitted the date, but the registered
                    # contact-anchored per-spec latest-sale relation was
                    # actually attempted.  Its typed relation risk below is
                    # more accurate than a generic missing-source-field
                    # duplicate.
                    continue
            if (
                spec.record_type == "coating_outbound_processing"
                and required_path == "vendor_name"
                and str(facts.get("direction") or "") == "return_inbound"
            ):
                # The return page did not name the processor, but the bounded
                # ledger lookup found exactly one still-open dispatch of this
                # specification that can absorb this quantity. The processor
                # is then already decided by the formal record; zero or several
                # open dispatches leave the original question unchanged.
                subcontracting_order, coating_order_count, _ = (
                    _unique_formal_default(
                        formal_context,
                        "subcontracting_order",
                    )
                )
                if coating_order_count == 1 and subcontracting_order is not None:
                    continue
            if "[]" in required_path:
                collection_path = required_path.split("[]", 1)[0].rstrip(".")
                collection_values = _path_values(facts, collection_path)
                if not any(
                    isinstance(value, list) and value
                    for value in collection_values
                ):
                    # A strict empty collection contains zero candidate facts.  A
                    # child field cannot be "unreadable" when no row was
                    # observed; record-specific effect calculation decides
                    # whether the source is context or ignore.  Real rows with a
                    # missing child still produce the concrete field risk below.
                    continue
            if "[]" in required_path:
                values = [
                    value
                    for value in _path_values(facts, required_path)
                    if value not in (None, "", [])
                ]
            else:
                found, value = read_materialized_field_value(
                    facts,
                    required_path,
                )
                values = (
                    [value]
                    if found and value not in (None, "", [])
                    else []
                )
            if values:
                continue
            normalized_path = _normalized_evidence_path(required_path)
            unreadable = any(
                isinstance(item, dict)
                and _normalized_evidence_path(
                    evidence_field_path(item)
                )
                == normalized_path
                and item.get("readability") == "unreadable"
                for item in evidence
            )
            affected_sources = [
                ref
                for ref in observation.get("source_refs") or []
                if (coverage.get(ref) or {}).get("status") == "unreadable"
                or unreadable
            ]
            if not affected_sources:
                affected_sources = list(
                    observation.get("source_refs") or []
                )
            master_candidate_count = (
                _formal_master_candidate_count(
                    formal_context,
                    role="customer",
                )
                if required_path == "customer_name"
                else 0
            )
            if master_candidate_count > 1:
                risks.append(
                    {
                        "code": "master_data_ambiguous",
                        "field": required_path,
                        "source_refs": sorted(set(affected_sources)),
                        "observed_value": None,
                        "formal_context_summary": (
                            f"正式客户主数据仍有 {master_candidate_count} 个候选。"
                        ),
                        "message_zh": "正式客户主数据仍有多个候选。",
                    }
                )
                continue
            has_image = any(
                bool(
                    source_catalog.get(ref, {}).get("image_local_path")
                    or source_catalog.get(ref, {}).get("image_paths")
                )
                for ref in affected_sources
            )
            customer_absent = spec.record_type == "sales_batch" and required_path == "customer_name" and not unreadable and not any(
                (coverage.get(ref) or {}).get("status") == "unreadable" for ref in affected_sources
            )
            code = (
                "visual_value_unreadable"
                if has_image and not customer_absent
                else "source_required_field_missing"
            )
            risks.append(
                {
                    "code": code,
                    "field": required_path,
                    "source_refs": sorted(set(affected_sources)),
                    "observed_value": None,
                    "formal_context_summary": None,
                    "message_zh": (
                        f"原图必要字段 {required_path} 无法看清。"
                        if code == "visual_value_unreadable"
                        else f"原始消息没有提供必要字段 {required_path}。"
                    ),
                }
            )
    if spec.record_type == "growth_daily_log":
        for index, entry in enumerate(facts.get("entries") or []):
            if (
                not isinstance(entry, dict)
                or entry.get("entry_kind") != "furnace_list"
                or entry.get("furnace_nos")
            ):
                continue
            affected_sources = list(
                observation.get("source_refs") or []
            )
            has_image = any(
                bool(
                    source_catalog.get(ref, {}).get(
                        "image_local_path"
                    )
                    or source_catalog.get(ref, {}).get("image_paths")
                )
                for ref in affected_sources
            )
            path = f"entries[{index}].furnace_nos"
            risks.append(
                {
                    "code": (
                        "visual_value_unreadable"
                        if has_image
                        else "source_required_field_missing"
                    ),
                    "field": path,
                    "source_refs": sorted(set(affected_sources)),
                    "observed_value": None,
                    "formal_context_summary": None,
                    "message_zh": (
                        f"原图明确是炉号行，但 {path} 无法看清。"
                        if has_image
                        else f"原始消息的炉号行没有提供 {path}。"
                    ),
                }
            )
    from .business_agent_registry import unresolved_answerable_observation_risks
    risks.extend(risk for risk in unresolved_answerable_observation_risks(record_type=spec.record_type,
        owner_payload=facts, source_refs=observation.get("source_refs") or [], field_evidence=evidence)
        if not any(existing.get("field") == risk["field"] for existing in risks))
    return risks


def _server_effect_for_payload(
    *,
    spec: RuntimeRecordSpec,
    payload: dict[str, Any],
) -> str:
    effect = spec.effect
    if spec.record_type == "business_note":
        return "context"
    if spec.record_type in warehouse_event_record_types() and payload.get("item_effect") == "existing_item_context":
        # A waybill-linked screenshot only supplements one already formal
        # warehouse event.  It carries no new business fact and must never
        # reach the Owner writer or create a Review.
        return "context"
    if (
        spec.record_type == "sales_batch"
        and payload.get("item_effect") == "existing_item_context"
    ):
        # Relation-first v1: a uniquely matched formal sales order absorbs
        # its ignore/business_note source as context evidence only.
        return "context"
    if spec.record_type == "processing_pickup":
        entries = [
            item
            for item in payload.get("entries") or []
            if isinstance(item, dict)
        ]
        if (
            not entries
            and payload.get("announced_block_count") not in (None, "")
        ):
            # 领料通知：来源只报了块数，还没有逐块清单。这是对后续
            # 逐块消息的预告，本身不构成库存事实；按既有 context 效果
            # 登记，等清单到达后走现有簇关系合并，不产生
            # numeric_closure_failed 的数量闭合提问。
            return "context"
    if spec.record_type == "growth_daily_log":
        if payload.get("worksheet_kind") == "tomorrow_plan":
            return "context"
        entries = [
            item
            for item in payload.get("entries") or []
            if isinstance(item, dict)
        ]
        if not any(item.get("furnace_nos") for item in entries):
            return "ignore"
    if spec.record_type == "procurement_invoice" and payload.get(
        "business_classification_resolved"
    ) in {
        "expense",
        "platinum",
        "processing",
        "red_invoice",
    }:
        return "context"
    return effect


def _server_normalized_observation(
    raw: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Normalize semantic terminal facts before owner compilation."""

    policy = compiler_policy().typed
    if raw.get("record_type") != "growth_daily_log":
        return raw
    facts = raw.get("facts")
    if not isinstance(facts, dict):
        return raw
    for item in facts.get("entries") or []:
        if (
            isinstance(item, dict)
            and item.get("entry_kind") == "narrative_summary"
        ):
            # A narrative row can carry a Chinese quantity such as “三台”,
            # but without explicit furnace identifiers it must never create
            # per-furnace events.  The typed row mode owns this boundary.
            item["furnace_nos"] = []
    normalized_worksheet_kind = policy.normalize_growth_worksheet_kind(
        crystal_type=facts.get("crystal_type"),
        worksheet_kind=facts.get("worksheet_kind"),
    )
    if normalized_worksheet_kind is not None:
        facts["worksheet_kind"] = normalized_worksheet_kind
    if facts.get("worksheet_kind") != "tomorrow_plan":
        return raw
    actionable_entries = [
        item
        for item in facts.get("entries") or []
        if isinstance(item, dict)
        and (
            str(item.get("stage") or "").strip()
            or bool(item.get("furnace_nos"))
        )
    ]
    if actionable_entries:
        return raw
    source_refs = [
        str(item)
        for item in raw.get("source_refs") or []
        if str(item)
    ]
    source_kinds = sorted(
        {
            str(source_catalog.get(source_ref, {}).get("msg_type") or "")
            for source_ref in source_refs
            if str(
                source_catalog.get(source_ref, {}).get("msg_type")
                or ""
            )
        }
    )
    return {
        "record_type": "ignore",
        "source_refs": source_refs,
        "facts": {
            "reason": (
                "次日计划页没有具体工序或炉号，"
                "不形成可联动的正式业务事实。"
            ),
            "source_kind": ",".join(source_kinds) or None,
        },
        "field_evidence": [],
        "unknown_fields": [],
        "tool_trace_refs": [],
    }


def _semantic_business_risks(
    *,
    record_type: str,
    payload: dict[str, Any],
    source_refs: tuple[str, ...],
) -> list[dict[str, Any]]:
    policy = compiler_policy().typed
    risks: list[dict[str, Any]] = []
    if record_type == "return_case_correction":
        for index, entry in enumerate(payload.get("items") or []):
            if not isinstance(entry, dict):
                continue
            observed_label = str(entry.get("crystal_id") or "").strip()
            if (
                not observed_label
                or is_crystal_id(observed_label, exact=True)
            ):
                continue
            risks.append(
                {
                    "code": "formal_relation_ambiguous",
                    "field": f"items[{index}].crystal_id",
                    "source_refs": list(source_refs),
                    "observed_value": observed_label,
                    "formal_context_summary": (
                        "当前来源给出了客户外部晶体标签，但该标签没有在本次"
                        "退货 Case 绑定的正式原发货逐块明细中唯一映射到 K/L 编号。"
                    ),
                    "message_zh": "客户晶体标签未唯一对应正式原发货物件。",
                    "human_action_zh": (
                        "请确认该标签对应的 K/L 正式晶体编号；确认前不更正申报重量。"
                    ),
                }
            )
    if record_type == "finished_product":
        for index, entry in enumerate(payload.get("entries") or []):
            if not isinstance(entry, dict):
                continue
            try:
                policy.normalize_finished_product_quality(entry)
            except policy.FinishedProductQualityError as exc:
                conflict = exc.code == "finished_product_quality_conflict"
                risks.append(
                    {
                        "code": (
                            "source_text_conflict"
                            if conflict
                            else "source_required_field_missing"
                        ),
                        "field": f"entries[{index}].{exc.field}",
                        "source_refs": list(source_refs),
                        "observed_value": exc.detail,
                        "formal_context_summary": (
                            "同一成品明细的 operation 与 quality 指向不同质量。"
                            if conflict
                            else "成品明细给出了无法规范化的非空质量。"
                        ),
                        "message_zh": (
                            "成品质量表达互相冲突，已拦截写库。"
                            if conflict
                            else "成品质量无法识别，已拦截写库。"
                        ),
                        "human_action_zh": (
                            "只需确认该明细是成品、次品还是废品。"
                        ),
                    }
                )
    if record_type in {"po_order", "quality_reject"}:
        missing = policy.mail_evidence_missing_fields(record_type, payload)
        if missing:
            po_order = record_type == "po_order"
            risks.append(
                {
                    "code": "source_required_field_missing",
                    "field": ",".join(missing),
                    "source_refs": list(source_refs),
                    "observed_value": None,
                    "formal_context_summary": (
                        "计划订单缺少逐行产品、数量/重量或要求交期，"
                        "不能只登记订单头。"
                        if po_order
                        else (
                            "退货/扣减没有同时闭合正式订单关系和客户"
                            "声称的数量、重量或比例。"
                        )
                    ),
                    "message_zh": (
                        "计划订单明细不完整，已拦截自动入账。"
                        if po_order
                        else "退货关系或计量事实不完整，已拦截自动入账。"
                    ),
                    "human_action_zh": (
                        "请核对原始 PO 附件中的每行产品、数量和交期。"
                        if po_order
                        else "请核对订单号和客户声称的退货计量事实。"
                    ),
                }
            )
    if (
        record_type == "procurement_invoice"
        and payload.get("business_classification_resolved") is None
    ):
        choices_zh = (
            compiler_policy().typed.procurement_invoice_classification_choices_zh
            or "普通采购、费用、专项物料、加工或红票"
        )
        risks.append(
            {
                "code": "source_required_field_missing",
                "field": "business_classification",
                "source_refs": list(source_refs),
                "observed_value": "unknown",
                "formal_context_summary": (
                    f"来源与一轮正式上下文仍无法区分{choices_zh}。"
                ),
                "message_zh": "采购发票业务分类无法从来源闭合。",
                "human_action_zh": (
                    f"只需选择{choices_zh}。"
                ),
            }
        )
    if record_type == "procurement_payment_evidence":
        if payload.get("business_classification") == "unknown":
            risks.append(
                {
                    "code": "source_required_field_missing",
                    "field": "business_classification",
                    "source_refs": list(source_refs),
                    "observed_value": "unknown",
                    "formal_context_summary": "来源尚不能区分实际采购货款与经营费用。",
                    "message_zh": "付款用途尚未闭合。",
                    "human_action_zh": "请确认这笔付款的实际用途。",
                }
            )
        currency = str(payload.get("currency") or "").strip().upper()
        if currency and currency != "CNY":
            risks.append(
                {
                    "code": "numeric_closure_failed",
                    "field": "currency",
                    "source_refs": list(source_refs),
                    "observed_value": currency,
                    "formal_context_summary": (
                        "来源币种无法与当前仅支持 CNY 的正式采购付款账闭合。"
                    ),
                    "message_zh": "采购付款币种不是当前正式账支持的 CNY。",
                    "human_action_zh": (
                        "请确认币种；外币付款需先建设完整多币种正式链路。"
                    ),
                }
            )
    if record_type == "sales_batch" and policy.provided("sales_document_closure_risks"):
        # 记账前核对：原件行金额等于单价 × 数量、明细之和等于原件合计（所有者 12-07）；算法归启用的销售模块。
        risks.extend(policy.sales_document_closure_risks(payload, source_refs))
    if record_type == "sales_batch":
        for index, entry in enumerate(payload.get("entries") or []):
            if (
                not isinstance(entry, dict)
                or entry.get("commercial_purpose") != "free_sample"
            ):
                continue
            conflicting_fields: list[str] = []
            if str(entry.get("price_expression") or "").strip():
                conflicting_fields.append("price_expression")
            for field in ("unit_price", "line_amount"):
                value = entry.get(field)
                if value in (None, ""):
                    continue
                try:
                    is_nonzero = Decimal(str(value)) != 0
                except InvalidOperation:
                    is_nonzero = True
                if is_nonzero:
                    conflicting_fields.append(field)
            if not conflicting_fields:
                continue
            risks.append(
                {
                    "code": "numeric_closure_failed",
                    "field": (
                        f"entries[{index}].commercial_purpose"
                    ),
                    "source_refs": list(source_refs),
                    "observed_value": {
                        "commercial_purpose": "free_sample",
                        "conflicting_fields": conflicting_fields,
                    },
                    "formal_context_summary": (
                        "来源同时表达免费样品和非零价格，不能自动形成"
                        "零应收。"
                    ),
                    "message_zh": (
                        "免费试用/赠样与非零价格冲突。"
                    ),
                    "human_action_zh": (
                        "只需确认本次是否免费；若收费则补正确价格。"
                    ),
                }
            )
    if (
        record_type == "slice_sales_return"
        and not payload.get("return_origin")
        and payload.get("sales_order_id") in (None, "")
        and (
            payload.get("original_order_reference") not in (None, "")
            or policy.slice_return_batch_context_attempted(
                payload.get("formal_context") or []
            )
        )
    ):
        batch_context_attempted = policy.slice_return_batch_context_attempted(
            payload.get("formal_context") or []
        )
        candidates = [
            row["return_origin"] for trace in payload.get("formal_context") or []
            if isinstance(trace, dict) for row in trace.get("rows") or []
            if isinstance(row, dict) and row.get("return_origin")
        ]
        risks.append(
            {
                "code": "formal_relation_ambiguous",
                "field": "original_order_reference",
                "source_refs": list(source_refs),
                "observed_value": {
                    "original_order_reference": payload.get(
                        "original_order_reference"
                    ),
                    "spec": payload.get("spec"),
                },
                "formal_context_summary": (
                    (
                        "正式联系人或规格没有唯一命中一条退货日前容量"
                        "足够的正式销售。"
                    )
                    if batch_context_attempted
                    else (
                        "没有找到与原发货日期和规格同时一致的正式销售记录。"
                        if not candidates
                        else "原发货日期和规格对应多个正式销售记录。"
                    )
                ),
                "message_zh": (
                    "退货联系人、规格和可退容量没有唯一对应一条正式销售。"
                    if batch_context_attempted
                    else (
                        "原发货日期和规格没有唯一对应一条正式销售记录。"
                    )
                ),
                "human_action_zh": (
                    "只需补充能唯一识别原发货的日期、订单号或运单号。"
                ),
            }
        )
    return risks



def compile_human_review_edit(
    *,
    agent_name: str,
    record_type: str,
    business_date: str,
    source_key: str,
    source_refs: tuple[str, ...],
    original_command: dict[str, Any],
    edited_payload: dict[str, Any],
    reviewer: str,
    override_kind: str = "human_override",
    answered_review_field_updates: dict[str, Any] | None = None,
    answered_review_action: dict[str, Any] | None = None,
    bind_formal_defaults: bool = False,
) -> CompiledCandidateV1:
    """Recompile a human edit through the same facts-to-owner boundary.

    ``bind_formal_defaults``：正式上下文是按这次改后的内容当场认出来的（工作台补记），就和读单同一步把
    服务端认定的正式对象（如唯一一家客户）补进事实；沿用读单那一轮旧上下文的不补，免得把人改过的名字按旧对象改回去。

    The editable payload may contain server-owned projection fields from the
    UI.  Only registry facts are accepted from the edit; evidence graphs,
    source ids, entry indexes, formal context, and idempotency are regenerated
    by the server.
    """

    spec = get_runtime_record_spec(
        record_type,
        agent_name=agent_name,
    )
    if spec is None:
        raise BusinessAgentCompileError(
            f"human_edit_record_type_unregistered:{agent_name}:{record_type}",
            source_refs=source_refs,
            retryable=False,
        )
    if not isinstance(edited_payload, dict):
        raise BusinessAgentCompileError(
            "human_edit_payload_not_object",
            source_refs=source_refs,
            retryable=False,
        )
    original_payload = original_command.get("payload")
    if not isinstance(original_payload, dict):
        raise BusinessAgentCompileError(
            "human_edit_original_owner_payload_missing",
            source_refs=source_refs,
            retryable=False,
        )
    if record_type in warehouse_event_record_types() and original_command.get("owner_semantic_version") != 2:
        try:
            Draft202012Validator(owner_payload_schema_for_record(record_type)).validate(original_payload)
        except ValidationError as exc:
            raise BusinessAgentCompileError(
                "legacy_semantic_contract_incomplete:warehouse_event_human_edit_original_payload",
                source_refs=source_refs, retryable=False,
            ) from exc
    merged_payload = deepcopy(original_payload)
    merged_payload.update(deepcopy(edited_payload))
    merged_payload = _human_edit_fact_projection(
        record_type=record_type,
        business_date=business_date,
        payload=merged_payload,
    )
    facts = _project_to_schema(merged_payload, spec.facts_schema)
    try:
        Draft202012Validator(spec.facts_schema).validate(facts)
    except ValidationError as exc:
        raise BusinessAgentCompileError(
            f"human_edit_facts_schema_invalid:{exc.message}",
            source_refs=source_refs,
            retryable=False,
        ) from exc
    original_facts = _project_to_schema(
        _human_edit_fact_projection(
            record_type=record_type,
            business_date=business_date,
            payload=original_payload,
        ),
        spec.facts_schema,
    )

    original_evidence = original_command.get("evidence")
    evidence = (
        deepcopy(original_evidence)
        if isinstance(original_evidence, dict)
        else {}
    )
    row_bound = record_type in {"processing_tasks", "processing_slice_count"} and evidence.get("processing_crystal_scope")
    if row_bound:
        evidence = compiler_policy().typed.scope_processing_review_evidence(
            evidence, original_payload.get("entries") or (), source_refs=source_refs,
        )
    raw_catalog = evidence.get("source_catalog")
    source_catalog: dict[str, dict[str, Any]] = {}
    for source_ref in source_refs:
        item = (
            deepcopy(raw_catalog.get(source_ref))
            if isinstance(raw_catalog, dict)
            and isinstance(raw_catalog.get(source_ref), dict)
            else {}
        )
        if item.get("message_id") is None:
            prefix, separator, raw_id = source_ref.partition(":")
            if prefix in {"wechat", "mail"} and separator == ":":
                try:
                    item["message_id"] = int(raw_id)
                except (TypeError, ValueError):
                    pass
        source_catalog[source_ref] = item
    formal_context = (
        deepcopy(original_command.get("formal_context"))
        if isinstance(original_command.get("formal_context"), list)
        else []
    )
    field_evidence = [
        item
        for item in evidence.get("field_evidence") or []
        if isinstance(item, dict)
        and str(item.get("source_ref") or "") in source_refs
    ]
    compiler_field_evidence = _compiler_field_evidence_after_answered_review(
        field_evidence,
        {
            **answered_review_field_updates,
            **{"/entries" + path[len("/tasks"):]: value for path, value in answered_review_field_updates.items()
               if path.startswith("/tasks/")},
        } if record_type == "processing_tasks" and answered_review_field_updates else answered_review_field_updates,
    )
    if bind_formal_defaults:
        _enrich_facts_from_formal_context(spec=spec, facts=facts, formal_context=formal_context)
    owner_payload = _compile_payload(
        spec=spec,
        facts=facts,
        business_date=business_date,
        source_refs=source_refs,
        source_catalog=source_catalog,
        formal_context=formal_context,
        field_evidence=compiler_field_evidence,
    )
    _carry_chosen_identifiers(owner_payload, merged_payload, original_payload,
                              owner_payload_schema_for_record(record_type), spec.facts_schema)
    # 只读核对记录（如 customer_statement）人工确认未改核对日期与附件时，从原命令透传已核对快照（不接收用户输入，#2008）。
    if (
        spec.effect == "context"
        and spec.owner_case_context_reader is not None
        and isinstance(original_payload.get("owner_context"), dict)
        and owner_payload.get("business_date") == original_payload.get("business_date")
        and facts.get("message_date") == original_facts.get("message_date")
        and facts.get("attachment_refs") == original_facts.get("attachment_refs")
    ):
        owner_payload["owner_context"] = deepcopy(original_payload["owner_context"])
    if row_bound:
        expected = [_normalized_crystal_id(row.get("crystal_id")) for row in facts.get("entries") or ()]
        actual = [_normalized_crystal_id(row.get("crystal_id")) for row in owner_payload.get("entries") or ()]
        if actual != expected or len(actual) != len(original_facts.get("entries") or ()):
            raise BusinessAgentCompileError("processing_review_source_row_mismatch",
                                           source_refs=source_refs, retryable=False)
    for relation_field in spec.answerable_relation_fields:
        pointer = f"/{relation_field}"
        if (
            isinstance(answered_review_field_updates, dict)
            and pointer in answered_review_field_updates
            and merged_payload.get(relation_field)
            == answered_review_field_updates[pointer]
        ):
            owner_payload[relation_field] = deepcopy(
                answered_review_field_updates[pointer]
            )
    from .business_agent_registry import unresolved_answerable_observation_risks
    business_risks = tuple(unresolved_answerable_observation_risks(record_type=record_type,
        owner_payload=owner_payload, source_refs=source_refs, field_evidence=compiler_field_evidence)) + tuple(
        _semantic_business_risks(
            record_type=record_type,
            payload=owner_payload,
            source_refs=source_refs,
        )
    )
    identity = _identity_payload(
        spec,
        facts=facts,
        source_refs=source_refs,
    )
    normalized_override_kind = (
        override_kind
        if override_kind in {"agent_correction", "source_correction"}
        else "human_override"
    )
    observation_key = (
        f"{record_type}:"
        + _digest(
            {
                "identity": identity,
                "source_refs": source_refs,
                "override_kind": normalized_override_kind,
            }
        )[:32]
    )
    evidence["source_refs"] = list(source_refs)
    evidence["source_catalog"] = source_catalog
    evidence["field_evidence"] = field_evidence
    evidence.pop("human_override", None)
    evidence.pop("agent_correction", None)
    evidence.pop("answered_review_action", None)
    if answered_review_action is not None:
        evidence["answered_review_action"] = deepcopy(answered_review_action)
    evidence[normalized_override_kind] = {
        "actor": str(reviewer or "business-agent"),
        "original_command_hash": original_command.get("command_hash"),
    }
    if answered_review_field_updates:
        evidence["answered_review_resolution"] = {
            "schema_version": "answered_review_resolution.v1",
            "authority": "verified_queued_human_answer",
            "field_updates": deepcopy(answered_review_field_updates),
        }
    original_authority = (
        original_evidence.get("correction_original_authority")
        if isinstance(original_evidence, dict)
        and isinstance(
            original_evidence.get("correction_original_authority"), dict
        )
        else None
    )
    if (
        normalized_override_kind in {"agent_correction", "source_correction"}
        and original_authority is not None
    ):
        evidence[normalized_override_kind]["original_authority"] = (
            deepcopy(original_authority)
        )
    fact_changes = correction_fact_changes(original_facts, facts)
    if fact_changes or normalized_override_kind in {
        "agent_correction",
        "source_correction",
    }:
        if original_authority is not None and normalized_override_kind != "human_override":
            correction_authority = str(
                original_authority.get("authority") or ""
            )
        elif normalized_override_kind == "agent_correction":
            correction_authority = "exact_prior_consumed_decision"
        elif normalized_override_kind == "source_correction":
            correction_authority = (
                "authenticated_source_correction_preview"
            )
        else:
            correction_authority = "authenticated_human_review"
        correction_basis = {
            "original_command_hash": original_command.get("command_hash"),
            "authority": correction_authority,
        }
        if (
            normalized_override_kind
            in {"agent_correction", "source_correction"}
            and original_authority is not None
        ):
            correction_basis["original_authority"] = deepcopy(
                original_authority
            )
        append_correction_trace(
            evidence,
            kind=normalized_override_kind,
            actor=str(reviewer or "business-agent"),
            source_refs=source_refs,
            changes=fact_changes,
            basis=correction_basis,
        )
    evidence_hash = _digest(evidence)
    # Retain the persisted namespace so historical human corrections remain
    # idempotent after the semantic runtime cutover.
    idempotency_key = (
        (
            "business-agent-v3-agent-correction:"
            if normalized_override_kind == "agent_correction"
            else (
                "business-agent-v3-source-correction:"
                if normalized_override_kind == "source_correction"
                else "business-agent-v3-human:"
            )
        )
        + _digest(
            {
                "source_key": source_key,
                "observation_key": observation_key,
                "evidence_hash": evidence_hash,
            }
        )
    )
    command = OwnerCommandV1.from_mapping({
        **({"owner_semantic_version": spec.owner_semantic_version} if spec.owner_semantic_version is not None else {}),
        "schema_version": OWNER_COMMAND_VERSION,
        "record_type": record_type,
        "business_date": business_date,
        "source_key": source_key,
        "source_refs": list(source_refs),
        "source_message_ids": owner_payload.get(
            "source_message_ids"
        )
        or [],
        "observation_key": observation_key,
        "idempotency_key": idempotency_key,
        "payload": owner_payload,
        "evidence": evidence,
        "formal_context": formal_context,
        "runtime_fingerprint": runtime_fingerprint(),
    }, agent_name=agent_name)
    return CompiledCandidateV1(
        schema_version=COMPILED_CANDIDATE_VERSION,
        agent_name=agent_name,
        business_date=business_date,
        record_type=record_type,
        source_key=source_key,
        source_refs=source_refs,
        observation_key=observation_key,
        idempotency_key=idempotency_key,
        owner_record_type=spec.owner_record_type,
        effect=_server_effect_for_payload(
            spec=spec,
            payload=owner_payload,
        ),
        command=command,
        command_hash=_digest(command),
        evidence_hash=evidence_hash,
        tool_trace_refs=(),
        business_risks=business_risks,
        runtime_fingerprint=runtime_fingerprint(),
    )
