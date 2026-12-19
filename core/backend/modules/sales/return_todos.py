"""ERPNext storage for the sales return Owner. A case and its timeline change together."""

from __future__ import annotations

import base64
import json
import asyncio
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import wraps
from hashlib import sha256
from html import escape
from types import SimpleNamespace
from time import monotonic
from typing import Any, Mapping

PREFIX = "sales-return-case:"
HEAD_FIELDS = {
    field: "bizhub_return_" + native for field, native in (
        ("customer_name", "customer_name"), ("po_number", "po_number"), ("shipment_num", "shipment_num"),
        ("waybill_no", "waybill_no"), ("lifecycle_status", "lifecycle_status"),
        ("physical_return_mode", "physical_return_mode"), ("inventory_resolution_status", "inventory_status"),
        ("financial_adjustment_status", "financial_status"), ("claimed_weight_g", "claimed_weight_g"),
        ("actual_received_weight_g", "actual_received_weight_g"), ("original_shipped_weight_g", "original_shipped_weight_g"),
    )
}
ATTENTION_FIELDS = ("_user_tags", "description")
ITEM_FIELDS = (
    "item_index", "crystal_id", "item_name", "spec", "original_delivery", "original_delivery_item",
    "original_line_key", "original_weight_g", "claimed_weight_g", "actual_weight_g", "source_key",
)
_ITEM_REFERENCE_FIELDS = ("original_delivery", "original_delivery_item", "original_line_key", "source_key")
CASE_DETAILS = ("customer_key", "product_name", "claimed_deduction_percentage", "financial_adjustment_amount",
                "mismatch_note", "notes", "created_by")
ITEM_DETAILS = ("claimed_quantity", "claimed_unit", "claimed_deduction_percentage", "physical_return_required",
                "inventory_movement_id", "notes")
_ITEM_ATTRIBUTES = (*ITEM_FIELDS, *ITEM_DETAILS, "created_at", "updated_at")
SOURCE_FIELDS = ("id", "source_channel", "source_id", "source_item_key", "source_role", "evidence_hash", "payload_json")
EVENT_FIELDS = ("id", "event_type", "event_at", "source_channel", "source_id", "actor", "idempotency_key", "payload_json")
WEIGHTS = {"claimed_weight_g", "actual_received_weight_g", "original_shipped_weight_g", "actual_weight_g",
           "original_weight_g", "claimed_quantity", "claimed_deduction_percentage", "financial_adjustment_amount"}
_FORMAL_SITE = object()
# 案件读数还取原销售单和退回入库（都是 Delivery Note）；这类有变动、标记取不到、或满时限才整批重读。
_CASE_INPUT_KINDS = ("Delivery Note",)
_REREAD_ALL_AFTER = 600
_REREAD_ALL_UNSIGNALLED = 120
_SCOPE: ContextVar[ReturnTodoBatch | object | None] = ContextVar("return_todo_batch", default=None)


def return_todo_attention(row: Mapping[str, Any]) -> tuple[str, str]:
    tags = set((row.get("_user_tags") or "").split(","))
    if "关注" in tags:
        return "attention", ""
    if "异常" in tags:
        return "anomaly", ""
    actionable = "待办事项：" in (row.get("description") or "")
    return ("todo" if actionable else "review"), ""


def _json(value):
    return json.dumps(value, default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _number(value):
    return Decimal(str(value)).normalize() if value not in (None, "") else None


def _values(row, fields):
    return {
        key: (format(value.normalize(), "f") if isinstance(value, Decimal) else value)
        for key in fields if (value := getattr(row, key, None)) is not None
    }


def _record(fields, **values):
    """Native case projections expose absent fields as None, including fields absent from old archives."""
    return SimpleNamespace(**(dict.fromkeys(fields) | values))


def _restore_numbers(values):
    return {key: _number(value) if key in WEIGHTS else value for key, value in values.items()}


def _time(value):
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


def _id(value):
    # Keep existing integer interfaces, with a disjoint range inside the browser's safe integers.
    return (1 << 52) + int(sha256(_json(value).encode()).hexdigest()[:13], 16)


def _case_id(key):
    tail = str(key or "").removeprefix(PREFIX)
    return int(tail) if str(key or "").startswith(PREFIX) and tail.isdigit() else None


def _source_identity(source):
    return source.source_channel, source.source_id, source.source_item_key


def _source_key(source):
    channel, identity, item = _source_identity(source)
    return f"{channel}:{identity}" + (f":{item}" if item else "")


def _source_marker(identity):
    return sha256(_json(identity).encode()).hexdigest()


def _source_from_key(case_id, key):
    channel, separator, parts = str(key or "").partition(":")
    if not separator or not parts:
        return None
    source_id, _, item_key = parts.partition(":")
    if channel == "opening":
        table, source_id, item_key = source_id, item_key, ""
        channel = {"mail_messages": "mail", "wechat_messages": "wechat"}.get(table, "")
        if not channel or not source_id:
            return None
    identity = (channel, source_id, item_key)
    return _record(
        SOURCE_FIELDS, id=_id([case_id, identity]), sales_return_case_id=case_id, source_channel=channel, source_id=source_id,
        source_item_key=item_key, source_role="evidence", evidence_hash="", payload_json="{}",
    )


class ReturnTodoBatch:
    def __init__(self, erp):
        self.erp = erp
        self.cases = {}
        self.original = {}
        self.loaded_all = False
        self.reviews = {}
        self.attention = {}
        self.extra_actions = []
        self.pending_item_refs = {}
        self.event_item_refs = {}

    async def load(self, case_ids=None, *, known=None, seen=None):
        """known：上次读过的 {案号: (待办 modified, 行)}，待办没改过的直接用；seen 收这次列表里的 modified。"""
        if self.loaded_all:
            return [row for case_id, row in self.cases.items() if case_ids is None or case_id in case_ids]
        if case_ids is not None and all(case_id in self.cases for case_id in case_ids):
            return [self.cases[case_id] for case_id in case_ids]
        filters = [["bizhub_todo_key", "like", PREFIX + "%"]]
        if case_ids is not None:
            filters = [["bizhub_todo_key", "in", [f"{PREFIX}{case_id}" for case_id in case_ids]]]
        fields = ["name", "bizhub_todo_key", *(("modified",) if seen is not None else ())]
        headers = await self.erp.list("ToDo", fields=fields, filters=filters, live=True)
        found = set()
        for header in headers:
            case_id = _case_id(header.get("bizhub_todo_key"))
            if case_id is None:
                continue
            if case_id in found:
                from .return_writes import ReturnWriteError
                raise ReturnWriteError("sales_return_case_number_conflict", str(case_id))
            found.add(case_id)
            if case_id in self.cases:
                continue
            if seen is not None:
                seen[case_id] = header.get("modified")
            reuse = (known or {}).get(case_id)
            if reuse and header.get("modified") and reuse[0] == header["modified"]:
                row = deepcopy(reuse[1])
            else:
                doc = await self.erp.get("ToDo", header["name"], live=True)
                row = await self.read_doc(case_id, doc)
            self.cases[case_id] = row
            self.original[case_id] = self.snapshot(row)
        if case_ids is None:
            self.loaded_all = True
        return [row for case_id, row in self.cases.items() if case_ids is None or case_id in case_ids]

    async def read_doc(self, case_id, doc):
        facts = await self.erp.read_method_get("bizhub_erp.return_claims.case_detail", name=doc["name"], with_history=1)
        archived = facts["archive"]
        case_archive = next(iter(archived.get("sales_return_cases", ())), {})
        state, events = {}, {}
        for event in sorted(archived.get("sales_return_case_events", ()), key=lambda event: event["id"]):
            values = {key: event[key] for key in EVENT_FIELDS if key in event}
            if event.get("event_at") and event.get("idempotency_key"):
                events[event["idempotency_key"]] = _record(
                    EVENT_FIELDS, **dict(values, event_at=_time(event["event_at"])),
                )
        for data in facts["decisions"]:
            state = data
            for event in data.get("events", ()):
                events[event["idempotency_key"]] = _record(
                    EVENT_FIELDS, **dict(event, event_at=_time(event["event_at"])),
                )
        header = _restore_numbers({field: facts.get(field) for field in HEAD_FIELDS})
        for field in WEIGHTS & HEAD_FIELDS.keys():
            if header[field] == 0 and (field in state.get("blank_weights", ()) or (
                not state and case_archive.get(field) is None
            )):
                header[field] = None
        for field in ("customer_name", "po_number", "shipment_num", "waybill_no"):
            header[field] = header[field] or ""
        row = _record(
            (*HEAD_FIELDS, *CASE_DETAILS), id=case_id, **header, **_restore_numbers(state.get("header", {
                key: case_archive[key] for key in CASE_DETAILS if key in case_archive
            })),
            updated_at=_time(doc["modified"]), created_at=_time(doc["creation"]), items=[],
        )
        row.todo_name = doc["name"]
        row.todo_modified = str(doc["modified"])
        row.case_no = facts["case_no"]
        row.source_key = doc.get("bizhub_source_key") or ""
        row.case_kind = state.get("kind", "case")
        row.order_links = [SimpleNamespace(sales_order_id=order_id) for order_id in state.get("orders", (
            link["sales_order_id"] for link in archived.get("sales_return_case_order_links", ()) if link.get("sales_order_id")
        ))]
        row.sources = [_record(SOURCE_FIELDS, sales_return_case_id=case_id, **source)
                       for source in state.get("sources", (
                           {key: source[key] for key in SOURCE_FIELDS if key in source}
                           for source in sorted(archived.get("sales_return_case_sources", ()), key=lambda source: source["id"])
                       ))]
        source = _source_from_key(case_id, row.source_key) if not state else None
        if source is not None and not any(_source_identity(source) == _source_identity(item) for item in row.sources):
            row.sources.append(source)
        row.events = list(events.values())
        archived_items = {item["item_index"]: item for item in archived.get("sales_return_case_items", ())}
        for item in facts["items"]:
            index = int(item["item_index"])
            old_item = archived_items.get(index, {})
            stored = state.get("items", {}).get(str(index), {
                key: old_item[key] for key in ITEM_DETAILS if key in old_item
            })
            fields = {field: item.get(field) for field in ITEM_FIELDS}
            fields["item_index"] = index
            for field in WEIGHTS & fields.keys():
                if _number(fields[field]) == 0 and (field in state.get("blank_item_weights", {}).get(str(index), ()) or (
                    not state and old_item.get(field) is None
                )):
                    fields[field] = None
            if not stored and row.physical_return_mode in {"required", "not_required"}:
                stored = {"physical_return_required": row.physical_return_mode == "required"}
            row.items.append(_record(
                _ITEM_ATTRIBUTES, id=_id([case_id, index]), sales_return_case_id=case_id,
                **_restore_numbers({**fields, **stored, **{key: fields[key] for key in _ITEM_REFERENCE_FIELDS}}),
            ))
        return row

    def new(self, identity, *, case_no=None, kind="case", **fields):
        case_id = _id(identity)
        if case_id in self.cases:
            return self.cases[case_id]
        now = datetime.now()
        row = _record((*HEAD_FIELDS, *CASE_DETAILS), **{
            "id": case_id, "customer_key": "", "customer_name": "", "po_number": "", "shipment_num": "",
            "waybill_no": "", "lifecycle_status": "reported", "inventory_resolution_status": "pending",
            "financial_adjustment_status": "pending", "physical_return_mode": "unknown",
            "created_at": now, "updated_at": now, "order_links": [], "sources": [], "items": [], "events": [], **fields,
        })
        row.todo_name = None
        row.case_no = case_no or str(case_id)
        row.source_key = ""
        row.case_kind = kind
        self.cases[case_id] = row
        return row

    def snapshot(self, row):
        head = _values(row, HEAD_FIELDS)
        doc = {"bizhub_return_case_no": row.case_no, "bizhub_source_key": row.source_key or None,
               **{native: head.get(field) for field, native in HEAD_FIELDS.items()},
               "bizhub_return_items": [{field: _values(item, [field]).get(field) for field in ITEM_FIELDS}
                                      for item in sorted(row.items, key=lambda item: item.item_index)]}
        state = {"header": _values(row, CASE_DETAILS), "orders": sorted(link.sales_order_id for link in row.order_links),
                 "sources": [_values(source, SOURCE_FIELDS) for source in row.sources], "kind": row.case_kind,
                 "items": {str(item.item_index): _values(item, ITEM_DETAILS) for item in row.items},
                 "blank_weights": sorted((WEIGHTS & HEAD_FIELDS.keys()) - head.keys()),
                 "blank_item_weights": {str(item.item_index): sorted(
                     field for field in WEIGHTS.intersection(ITEM_FIELDS) if getattr(item, field, None) is None
                 ) for item in row.items},
                 "events": [_values(event, EVENT_FIELDS) for event in row.events]}
        return doc, state, row.updated_at

    def link_order(self, case_id, order_id, **_):
        row = self.cases[case_id]
        if any(link.sales_order_id == order_id for link in row.order_links):
            return False
        row.order_links.append(SimpleNamespace(sales_order_id=order_id))
        return True

    def link_source(self, case_id, *, source_channel, source_id, source_item_key="", source_role="evidence",
                    evidence_hash="", payload_json="{}", replace=False, now=None):
        from .return_writes import ReturnWriteError

        identity = source_channel, source_id, source_item_key
        row = self.cases[case_id]
        for case in self.cases.values():
            for source in case.sources:
                if _source_identity(source) != identity:
                    continue
                if case.id != case_id:
                    raise ReturnWriteError("sales_return_case_source_already_owned", f"{source_channel}:{source_id}")
                if not replace or (source.source_role, source.evidence_hash, source.payload_json) == (
                    source_role, evidence_hash, payload_json,
                ):
                    return False
                source.source_role, source.evidence_hash, source.payload_json = source_role, evidence_hash, payload_json
                return True
        source = _record(
            SOURCE_FIELDS, id=_id([case_id, identity]), sales_return_case_id=case_id, source_channel=source_channel,
            source_id=source_id, source_item_key=source_item_key, source_role=source_role,
            evidence_hash=evidence_hash, payload_json=payload_json,
        )
        row.sources.append(source)
        if not _source_from_key(case_id, row.source_key):
            primary = _source_key(source)
            row.source_key = primary if len(primary) <= 140 else f"sha256:{_source_marker(identity)}"
        return True

    def append_items(self, case_id, items, *, identity, now=None):
        row = self.cases[case_id]
        seen = {identity(_values(item, (*ITEM_FIELDS, *ITEM_DETAILS))) for item in row.items}
        index = max((item.item_index for item in row.items), default=-1) + 1
        created = []
        positions = []
        for values in items:
            if identity(values) in seen:
                positions.append(None)
                continue
            item_id = _id([case_id, index])
            item = _record(_ITEM_ATTRIBUTES, id=item_id, sales_return_case_id=case_id, item_index=index, **values)
            item.source_key = values.get("source_key") or f"{PREFIX}{case_id}:item:{index}"
            row.items.append(item)
            positions.append({"index": index, "label": item.item_name})
            created.append(item_id)
            index += 1
        if positions:
            self.pending_item_refs[case_id] = positions
        return created

    def update_items(self, case_id, changes, **_):
        from .return_writes import ReturnWriteError

        items = {item.id: item for item in self.cases[case_id].items}
        written = 0
        for item_id, values in changes.items():
            if item_id not in items:
                raise ReturnWriteError("sales_return_case_item_not_found", str(item_id))
            if not values.keys() <= (set(ITEM_FIELDS) - {"item_index", "source_key"}) | set(ITEM_DETAILS):
                raise ReturnWriteError("sales_return_case_item_field_invalid")
            item = items[item_id]
            changed = {field: value for field, value in values.items() if getattr(item, field, None) != value}
            for field, value in changed.items():
                setattr(item, field, value)
            written += bool(changed)
        return written

    def record_event(self, case_id, *, idempotency_key, now=None, **values):
        row = self.cases[case_id]
        if any(event.idempotency_key == idempotency_key for event in row.events):
            return False
        row.events.append(_record(
            EVENT_FIELDS, id=_id([case_id, idempotency_key]), sales_return_case_id=case_id,
            idempotency_key=idempotency_key, **values,
        ))
        if case_id in self.pending_item_refs:
            self.event_item_refs[idempotency_key] = self.pending_item_refs.pop(case_id)
        return True

    def write_received_return(self, *, header, order_id, source, item, received_at, outcomes, actor,
                              identity, prior_case_id, original):
        row = self.cases.get(prior_case_id) or self.new(identity, kind="slice")
        for field, value in header.items():
            setattr(row, field, value)
        row.lifecycle_status = "weighed" if outcomes else "received_pending_weigh"
        if order_id is not None:
            self.link_order(row.id, order_id)
        details = json.loads(source.get("payload_json") or "{}")
        if original:
            details["return_origin"] = original
        details["item_name"] = item.get("item_name")
        details["spec"] = item.get("spec")
        details["outcomes"] = {kind: str(quantity) for kind, quantity in outcomes.items()}
        self.link_source(row.id, **dict(source, payload_json=_json(details)), replace=True)
        values = dict(item)
        if original and original.get("doctype") == "Delivery Note":
            values.update(original_delivery=original["name"], original_delivery_item=original["line"],
                          original_line_key=original.get("line_key"))
        if row.items:
            self.update_items(row.id, {row.items[0].id: values})
        else:
            self.append_items(row.id, [values], identity=lambda _item: "")
        for event_type in ("received_pending_weigh", *(("weighed",) if outcomes else ())):
            key = _source_marker([row.id, event_type, received_at])
            self.record_event(row.id, event_type=event_type, event_at=received_at, actor=actor,
                              source_channel=source["source_channel"], source_id=source["source_id"],
                              idempotency_key=key, payload_json="{}")
        return row.id

    def upsert_review(self, *, source_channel, source_id, source_item_key, values, now=None):
        identity = source_channel, source_id, source_item_key
        review = SimpleNamespace(id=_id(["return-review", identity]), status="pending",
                                 source_channel=source_channel, source_id=source_id,
                                 source_item_key=source_item_key, **values)
        self.reviews[identity] = review
        self.queue_review(review, review.reason_code)
        return review.id

    def resolve_review(self, *, source_channel, source_id, source_item_key, case_id, now=None):
        review_id = _id(["return-review", (source_channel, source_id, source_item_key)])
        self.queue_review(SimpleNamespace(id=review_id), "")
        return True

    def queue_review(self, review, reason):
        key = f"sales:sales_return_relation_review_required:review-{review.id}"
        self.extra_actions.append({
            "op": "sync_todos", "scope": "sales", "role": "Sales Manager", "keys": [key],
            "items": [{"key": key, "description": f"退货证据待核对原销售单（采购单 {escape(review.po_number or '待确认')}）"}]
            if reason else [],
        })

    async def flush(self, *, preview):
        actions = [*self.extra_actions, *self.attention.values()]
        expected = {}
        for case_id, row in self.cases.items():
            doc, state, _ = self.snapshot(row)
            old = self.original.get(case_id)
            if old and (doc, state) == old[:2]:
                continue
            old_state = old[1] if old else {}
            event_keys = {event["idempotency_key"] for event in old_state.get("events", ())}
            sources = {source["id"]: source for source in old_state.get("sources", ())}
            state["events"] = [event for event in state["events"] if event["idempotency_key"] not in event_keys]
            # Record the Owner's actual disposition alongside the decision that produced it.
            # The receipt holds no stock or accounting balance.
            state["disposition"] = _values(row, (
                "case_no", "lifecycle_status", "physical_return_mode",
                "inventory_resolution_status", "financial_adjustment_status",
            ))
            from backend.config import settings
            state["participant"] = {"company": settings.erpnext_company, "customer": row.customer_name}
            state["item_refs"] = {
                event["idempotency_key"]: self.event_item_refs[event["idempotency_key"]]
                for event in state["events"] if event["idempotency_key"] in self.event_item_refs
            }
            new_sources = [source for source in state["sources"] if sources.get(source["id"]) != source]
            event_labels = {"reported": "报案", "accepted": "同意退货", "dispatched": "退货已寄出",
                            "received_pending_weigh": "退货已签收", "weighed": "已登记实收",
                            "closed": "关闭退货案", "claim_corrected": "更正申报重量"}
            notes = []
            related_versions = {}
            for event in state["events"]:
                payload = json.loads(event["payload_json"] or "{}")
                reason = payload.get("reason") or payload.get("notes") or payload.get("close_reason") or ""
                if event["event_type"] == "closed" and payload.get("duplicate_of_case_id"):
                    original_id = payload["duplicate_of_case_id"]
                    related_versions[f"{PREFIX}{original_id}"] = self.cases[original_id].todo_modified
                    reason = f"重复案，原案 {original_id}。{reason}"
                elif event["event_type"] == "closed" and not reason:
                    reason = f"实物处理 {row.inventory_resolution_status}，财务处理 {row.financial_adjustment_status}"
                elif event["event_type"] == "weighed" and row.actual_received_weight_g is not None:
                    reason = f"实收 {format(row.actual_received_weight_g, 'f')} 克。{reason}"
                notes.append(f"{event_labels.get(event['event_type'], event['event_type'])} {event['event_at']} {reason}".strip())
            notes.extend(f"来源 {source['source_channel']}:{source['source_id']} {source.get('source_role') or ''}"
                         for source in new_sources)
            note = "<br>".join(escape(line) for line in notes or ["补充退货案资料"])
            metadata = base64.urlsafe_b64encode(_json(state).encode()).decode()
            key = f"{PREFIX}{case_id}"
            receipt = sha256(_json([key, doc, state]).encode()).hexdigest()
            # 按件数退的行（片按片）随动作带上数量和单位，案件说明按它写；按克的行照旧写克重。
            quantities = {str(item.item_index): f"{format(Decimal(str(item.claimed_quantity)).normalize(), 'f')} {item.claimed_unit}"
                          for item in row.items if item.claimed_quantity is not None
                          and str(item.claimed_unit or "").strip() not in ("", "g", "克")}
            reference = None
            for source in state["sources"]:
                facts = json.loads(source.get("payload_json") or "{}")
                origin = facts.get("return_origin") or next(iter(facts.get("return_origins") or ()), None)
                if origin and origin.get("doctype") in ("Sales Invoice", "Delivery Note", "Sales Order"):
                    reference = {"doctype": origin["doctype"], "name": origin["name"]}
                    break
                if not reference and source["source_channel"] in ("mail", "wechat"):
                    reference = {"channel": source["source_channel"], "source_id": source["source_id"]}
            action = {"op": "sync_return_case", "key": key, "doc": doc, "receipt": receipt,
                      "reference": reference,
                      **({"quantities": quantities} if quantities else {}),
                      "expected_modified": row.todo_modified if old else None,
                      "related_versions": related_versions,
                      "date": row.created_at.date().isoformat(), "note": note + f"<br>BizHubReturnData:{metadata}",
                      "source_markers": [_source_marker((source["source_channel"], source["source_id"], source["source_item_key"]))
                                         for source in new_sources]}
            actions.append(action)
            expected[key] = (row, doc)
        if not actions:
            return
        result = await self.erp.apply(actions, preview=preview)
        if preview:
            return
        from backend.modules.platform.operations.public import LedgerError

        for key, (row, wanted) in expected.items():
            name = (result.get("created") or {}).get(key)
            if not name:
                raise LedgerError("退货待办没有返回正式单号")
            doc = await self.erp.get("ToDo", name, live=True)
            if doc.get("bizhub_todo_key") != key or doc.get("status") != (
                "Closed" if row.lifecycle_status == "closed" else "Open"
            ):
                raise LedgerError("退货待办编号或状态回读不一致")
            got = await self.read_doc(row.id, doc)
            got_doc = self.snapshot(got)[0]
            if _normalize_doc(got_doc) != _normalize_doc(wanted) or (
                [event.idempotency_key for event in got.events] != [event.idempotency_key for event in row.events]
                or [_source_identity(source) for source in got.sources] != [_source_identity(source) for source in row.sources]
            ):
                raise LedgerError("退货待办字段、明细或时间线回读不一致")


def _normalize_doc(doc):
    def empty(value):
        return None if value == "" else value

    return {key: (
        [{field: empty(value) for field, value in item.items()} for item in values]
        if key == "bizhub_return_items" else empty(values)
    ) for key, values in doc.items()}


def current_batch():
    scope = _SCOPE.get()
    return scope if isinstance(scope, ReturnTodoBatch) else None


def case_write_scope(function):
    """Pick the site once per business action, then send one ERPNext transaction."""
    @wraps(function)
    async def wrapped(*args, **kwargs):
        from backend.kernel.runtime.public import is_preview_only
        from backend.modules.platform.operations.public import full_history_writer

        if _SCOPE.get() is not None:
            return await function(*args, **kwargs)
        async with full_history_writer() as erp:
            batch = ReturnTodoBatch(erp) if erp is not None else None
            token = _SCOPE.set(batch if batch is not None else _FORMAL_SITE)
            try:
                result = await function(*args, **kwargs)
                if batch is not None:
                    preview = is_preview_only() or kwargs.get("dry_run") is True
                    await batch.flush(preview=preview)
                    if not preview:
                        forget_native_cases()
                return result
            finally:
                _SCOPE.reset(token)

    return wrapped


class _CaseMemo:
    """本进程最近一次读到的退货案（按站点和读数账号分开）。只给不在写入范围里的读用；写入照旧现读。"""

    def __init__(self):
        self.rows = {}
        self.marker = None
        self.read_all_at = None
        self.lock = asyncio.Lock()

    def usable(self, marker):
        if self.read_all_at is None:
            return False
        age = monotonic() - self.read_all_at
        if marker is None:
            return age < _REREAD_ALL_UNSIGNALLED
        return marker == self.marker and age < _REREAD_ALL_AFTER


_MEMOS: dict[tuple, _CaseMemo] = {}
_MEMO_STATE = {"generation": 0, "loop": None}


def forget_native_cases():
    """作废本进程的退货案读数，下一次读整批现读。"""
    _MEMO_STATE["generation"] += 1
    _MEMOS.clear()


def _memo_for(erp):
    from backend.kernel.runtime.public import current_acting_agent

    loop = asyncio.get_running_loop()
    if _MEMO_STATE["loop"] is not loop:
        _MEMOS.clear()
        _MEMO_STATE["loop"] = loop
    return _MEMOS.setdefault((erp.site_identity, current_acting_agent()), _CaseMemo())


async def _remembered_cases(erp, case_ids):
    """待办列表每次现读（一次请求）；只重读 modified 变了的案件。原单或退回入库一变就整批重读。"""
    from backend.modules.platform.operations.public import erpnext_change_marker

    async def read(known):
        seen = {}
        rows = await ReturnTodoBatch(erp).load(case_ids, known=known, seen=seen)
        return rows, {row.id: (seen.get(row.id), row) for row in rows if seen.get(row.id)}

    memo = _memo_for(erp)
    if case_ids is not None:
        marker = erpnext_change_marker(*_CASE_INPUT_KINDS)
        known = memo.rows if memo.usable(marker) else None
        generation = _MEMO_STATE["generation"]
        rows, read_now = await read(known)
        if known is not None and generation == _MEMO_STATE["generation"] and memo.usable(marker):
            memo.rows = {**memo.rows, **read_now}
        return [deepcopy(row) for row in rows]
    async with memo.lock:
        marker = erpnext_change_marker(*_CASE_INPUT_KINDS)
        usable = memo.usable(marker)
        generation = _MEMO_STATE["generation"]
        started = monotonic()
        rows, read_now = await read(memo.rows if usable else None)
        if generation == _MEMO_STATE["generation"]:
            memo.rows = read_now
            if not usable:
                memo.marker, memo.read_all_at = marker, started
        return [deepcopy(row) for row in rows]


async def native_cases(case_ids=None, *, include_slice=False):
    """Return None on the formal site, even when the legacy database has case rows."""
    from backend.modules.platform.operations.public import full_history_reader

    if _SCOPE.get() is _FORMAL_SITE:
        return None
    if case_ids is not None:
        case_ids = list(case_ids)
    batch = current_batch()
    if batch is not None:
        rows = await batch.load(case_ids)
    else:
        async with full_history_reader(strict=True) as erp:
            if erp is None:
                return None
            rows = await _remembered_cases(erp, case_ids)
    return [row for row in rows if include_slice or row.case_kind != "slice"]


def collect_case_actions(actions):
    batch = current_batch()
    if batch is None:
        return False
    batch.extra_actions.extend(actions)
    return True

async def bound_waybills(db, wanted):
    """退货案已绑运单。None 表示读全部，一组号码则只查该组。"""
    native = await native_cases()
    if native is None:
        return set()
    return {row.waybill_no for row in native if row.waybill_no
            and (wanted is None or row.waybill_no in wanted)}


async def open_physical_waybill_cases(db):
    """顺丰补查用的开放实物退货案。"""
    open_states = ("reported", "accepted", "in_transit")
    native = await native_cases()
    if native is None:
        return []
    return [row for row in native if row.waybill_no and row.lifecycle_status in open_states
            and row.physical_return_mode != "not_required"]


async def unique_waybill_case(db, waybill):
    native = await native_cases()
    if native is None:
        return None
    cases = [case for case in native if case.waybill_no == waybill]
    return cases[0] if len(cases) == 1 else None
