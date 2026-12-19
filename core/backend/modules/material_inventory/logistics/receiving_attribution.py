"""Two-step receiving attribution shared by carrier import and manual edits."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable

from backend.kernel.runtime.public import fold_waybill_text
from backend.modules.platform.agent_runtime.public import owner_threshold
from backend.modules.platform.operations.public import ErpClient, LedgerError

from .policy import ReceivingRule, logistics_policy


class LogisticsAttributionError(ValueError):
    """A shipment cannot safely receive the selected attribution."""


def sender_signature(shipment, fields):
    return {field: re.sub(r"\s+", "", str(getattr(shipment, field, None) or "")).casefold() for field in fields}


def signature_key(signature):
    return tuple(signature[field] for field in sorted(signature))


@dataclass(frozen=True)
class ReceivingAttribution:
    require_enabled: Callable
    shipment: Callable
    summary: Callable
    direction: Callable
    import_shipments: Callable
    history_shipments: Callable
    inbound_events: Callable
    waybill_events: Callable
    latest_outbound: Callable
    record_attribution: Callable

    async def signature_counts(self, db, rule):
        counts = Counter()
        for row in await self.history_shipments(db, rule.evidence_party_role):
            signature = sender_signature(row, rule.signature_fields)
            if all(signature.values()):
                counts[signature_key(signature)] += 1
        return counts

    async def plan(self, db, rule: ReceivingRule, *, shipment_id, reviewer, reason, signature_counts=None):
        self.require_enabled()
        shipment, doc = await self.shipment(db, shipment_id)
        if shipment is None:
            raise LogisticsAttributionError("logistics_shipment_not_found")
        if self.direction(shipment.receiver_address) != "receiving":
            raise LogisticsAttributionError("logistics_shipment_is_not_receiving")
        reviewer = " ".join(str(reviewer or "").split())[:120]
        reason = " ".join(str(reason or "").split())[:500]
        if not reviewer or not reason:
            raise LogisticsAttributionError("logistics_attribution_audit_reason_required")
        signature = sender_signature(shipment, rule.signature_fields)
        if not all(signature.values()):
            raise LogisticsAttributionError(rule.signature_incomplete)
        if signature_counts is None:
            signature_counts = await self.signature_counts(db, rule)
        history = signature_counts.get(signature_key(signature), 0)
        if history < owner_threshold("logistics", rule.min_history_threshold):
            raise LogisticsAttributionError(rule.signature_not_formal)
        waybill = fold_waybill_text(shipment.waybill_no)
        existing = await self.summary(db, waybill, doc)
        if existing == "个人/非公司业务":
            raise LogisticsAttributionError("shipment_already_classified_non_business")
        candidate = await self.latest_outbound(db, shipment=shipment, role=rule.evidence_party_role)
        command = {
            "schema_version": rule.schema_version, "shipment_id": shipment.id,
            "waybill_no": waybill, "reviewer": reviewer, "reason": reason, "policy": rule.policy,
            "sender_signature": signature, "signature_history_count": history,
            "candidate_outbound_event_id": candidate, "inventory_fact_linked": False,
        }
        encoded = json.dumps(command, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        preview = {
            "status": "duplicate" if existing == rule.business_summary else "conflict" if existing else "ready",
            "command": command, "command_hash": hashlib.sha256(encoded).hexdigest(),
            "shipment": {"id": shipment.id, "waybill_no": waybill, "sender_name": shipment.sender_name,
                         "signed_time": shipment.signed_time.isoformat() if shipment.signed_time else None,
                         "weight_kg": str(shipment.weight_kg) if shipment.weight_kg is not None else None},
            "readback": {"business_product_summary": existing, "signature_history_count": history,
                         "candidate_outbound_event_id": candidate, "inventory_fact_linked": False},
        }
        result = {"step": "attribution", "preview": preview}
        anchor = shipment.signed_time or shipment.latest_event_time
        if preview["status"] != "ready" or anchor is None:
            return result
        days = {anchor.date(), anchor.date() + timedelta(days=owner_threshold("logistics", rule.next_day_threshold))}
        candidates = []
        for event in await self.inbound_events(db, rule.evidence_party_role):
            day = event.event_date
            if isinstance(day, datetime):
                day = day.date()
            if isinstance(day, date) and day in days and not event.waybills:
                candidates.append(event)
        if len(candidates) != 1:
            return result
        if await self.waybill_events(db, waybills=[waybill]):
            raise LogisticsAttributionError(rule.waybill_occupied)
        exact = candidates[0]
        return {**result, "step": "receipt_waybill", "event_id": exact.id, "stock_entries": list(exact.stock_entries)}

    async def apply(self, db, rule, plan):
        preview = plan["preview"]
        command = preview["command"]
        if command.get("schema_version") != rule.schema_version:
            raise LogisticsAttributionError("logistics_attribution_schema_invalid")
        current = await self.plan(db, rule, shipment_id=command["shipment_id"],
                                  reviewer=command["reviewer"], reason=command["reason"])
        fresh = current["preview"]
        if command != fresh["command"] or preview["command_hash"] != fresh["command_hash"]:
            raise LogisticsAttributionError("logistics_attribution_hash_mismatch")
        waybill = command["waybill_no"]
        result = {"shipment_id": command["shipment_id"], "waybill_no": waybill}
        if fresh["status"] == "conflict":
            return {**result, "status": "conflict", "command_hash": fresh["command_hash"], "readback": fresh["readback"]}
        if fresh["status"] == "ready":
            # Compare the approved write target. Shipment display fields and the order
            # in which a receipt's vouchers were read do not change that target.
            if (preview["status"] != "ready" or current["step"] != plan["step"]
                    or current.get("event_id") != plan.get("event_id")
                    or set(current.get("stock_entries", ())) != set(plan.get("stock_entries", ()))):
                raise LogisticsAttributionError("logistics_attribution_target_changed")
            if current["step"] == "receipt_waybill":
                return await self._link_receipt(db, rule, current, result)
            shipment, _ = await self.shipment(db, command["shipment_id"])
            await self.record_attribution(ErpClient.from_settings(), shipment.id, {
                "schema_version": rule.schema_version, "source": rule.confidence, "source_type": rule.source_type,
                "confidence": rule.confidence, "product_summary": rule.business_summary, "policy": rule.policy,
                "signature_history_count": command["signature_history_count"], "inventory_fact_linked": False,
                "candidate_outbound_event_id": command["candidate_outbound_event_id"],
                "reviewer": command["reviewer"], "reason": command["reason"],
                "source_time": (shipment.order_time or shipment.pickup_time or shipment.signed_time
                                or shipment.latest_event_time or shipment.created_at),
            })
        _, doc = await self.shipment(db, command["shipment_id"])
        summary = await self.summary(db, waybill, doc)
        if summary != rule.business_summary:
            raise LogisticsAttributionError("logistics_attribution_readback_failed")
        return {**result, "status": "duplicate" if fresh["status"] == "duplicate" else "applied",
                "command_hash": fresh["command_hash"],
                "readback": {"verified": True, "business_product_summary": summary, "inventory_fact_linked": False}}

    async def _link_receipt(self, db, rule, plan, result):
        waybill = result["waybill_no"]
        entries = plan["stock_entries"]
        note = rule.receipt_note.format(reviewer=plan["preview"]["command"]["reviewer"], waybill=waybill)
        erp = ErpClient.from_settings()
        try:
            updates, notes, linked = [], [], []
            for name in sorted(set(entries)):
                doc = await erp.get("Stock Entry", name, live=True)
                have = fold_waybill_text(doc.get("bizhub_stock_waybill"))
                if doc.get("docstatus") != 1 or (have and have != waybill) or not doc.get("modified"):
                    raise LogisticsAttributionError("logistics_attribution_target_changed")
                if have:
                    linked.append(name)
                    continue
                # Frappe 的 save 在事务内锁定原单，核对传入的 modified，再写入新的时间戳。
                updates.append({"op": "set", "doctype": "Stock Entry", "name": name,
                                "values": {"bizhub_stock_waybill": waybill, "modified": doc["modified"]}})
                notes.append({"op": "comment", "doctype": "Stock Entry", "name": name, "note": note})
            if linked and updates:
                return {**result, "status": "conflict", "readback": {
                    "reason": f"回库凭证 {'、'.join(linked)} 已登记这票运单，同一事件还有空栏，请核对后再办",
                    "stock_entries": entries,
                }}
            write_error = None
            if notes:
                try:
                    await erp.apply(updates + notes)
                except LedgerError as exc:
                    if exc.status_code != 417:
                        raise
                    write_error = exc
            missing = False
            for name in entries:
                doc = await erp.get("Stock Entry", name, live=True)
                have = fold_waybill_text(doc.get("bizhub_stock_waybill"))
                if doc.get("docstatus") != 1 or (have and have != waybill):
                    raise LogisticsAttributionError("logistics_attribution_target_changed") from write_error
                missing = missing or not have
            if missing:
                if write_error:
                    raise write_error
                raise LogisticsAttributionError(rule.receipt_readback_failed)
        finally:
            await erp.close()
        if not any(event.id == plan["event_id"] for event in await self.waybill_events(db, waybills=[waybill])):
            raise LogisticsAttributionError(rule.receipt_readback_failed)
        return {**result, "status": "exact_event_applied" if notes and not write_error else "duplicate", "readback": {
            "verified": True, rule.event_id_field: plan["event_id"], "stock_entries": entries,
        }}

    async def sync(self, db, *, waybill_nos):
        self.require_enabled()
        counts = {"considered": 0, "applied": 0, "exact_event_applied": 0, "duplicate": 0,
                  "not_formal_signature": 0, "conflict": 0, "waybills": []}
        rules = logistics_policy().receiving_attribution_rules
        if not rules:
            return counts
        numbers = sorted({number for value in waybill_nos if (number := fold_waybill_text(value))})
        shipments = await self.import_shipments(numbers)
        counts["considered"] = len(shipments)
        receiving = [row for row in shipments if self.direction(row.receiver_address) == "receiving"]
        histories = {rule.policy: await self.signature_counts(db, rule) for rule in rules} if receiving else {}
        for shipment in receiving:
            matches = []
            try:
                for rule in rules:
                    try:
                        plan = await self.plan(db, rule, shipment_id=shipment.id, reviewer="logistics_import_owner",
                                               reason=rule.import_reason, signature_counts=histories[rule.policy])
                    except LogisticsAttributionError as exc:
                        if str(exc) in (rule.signature_incomplete, rule.signature_not_formal):
                            continue
                        raise
                    matches.append((rule, plan))
                if not matches:
                    counts["not_formal_signature"] += 1
                    continue
                if len(matches) != 1 or matches[0][1]["preview"]["status"] == "conflict":
                    counts["conflict"] += 1
                    continue
                async with db.begin_nested():
                    result = await self.apply(db, *matches[0])
            except LogisticsAttributionError as exc:
                conflicts = {"shipment_already_classified_non_business", "logistics_attribution_target_changed"}
                conflicts.update(rule.waybill_occupied for rule in rules)
                conflicts.update(rule.receipt_readback_failed for rule in rules)
                counts["conflict" if str(exc) in conflicts else "not_formal_signature"] += 1
                continue
            except LedgerError:
                counts["conflict"] += 1
                continue
            counts[result["status"]] += 1
            if result["status"] in {"applied", "exact_event_applied"}:
                counts["waybills"].append(result["waybill_no"])
        return counts
