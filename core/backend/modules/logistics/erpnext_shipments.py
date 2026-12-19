"""ERPNext storage for the logistics Owner and its real-time readers."""

from collections import defaultdict
from html import escape, unescape
import json
from types import SimpleNamespace

from backend.modules.platform.operations.public import ErpClient, LedgerError, LedgerUnavailable, digest

DOCTYPE = "Shipment"
TIMES = {
    "order_time": "bizhub_logistics_order_time",
    "pickup_time": "bizhub_logistics_pickup_time",
    "signed_time": "bizhub_logistics_signed_time",
    "latest_event_time": "bizhub_logistics_latest_event",
}
SUMMARY = {
    "sf_order_id": "shipment_id",
    "cargo_name": "description_of_content",
    "product_type": "carrier_service",
    "sender_name": "bizhub_logistics_sender",
    "receiver_name": "bizhub_logistics_receiver",
    "status_code": "bizhub_logistics_status_code",
    "status_text": "tracking_status_info",
    "route_remark": "bizhub_logistics_remark",
    "source": "bizhub_logistics_source",
}
DETAIL = (
    "customer_order_no", "monthly_account", "pay_method", "sender_phone_masked",
    "receiver_phone_masked", "weight_kg",
)
MANUAL = "bizhub_manual_delivery_event"
ROUTES = "bizhub_logistics_routes"
LINKS = "bizhub_logistics_business_links"
DETAIL_FIELD = "bizhub_logistics_detail"
RETURN_ATTRIBUTION = "return_attribution"
LIST_FIELDS = [
    "name", "awb_number", "carrier", "creation", "modified", "shipment_amount",
    "pickup_address", "delivery_address", *SUMMARY.values(), *TIMES.values(), DETAIL_FIELD, MANUAL,
]
ROUTE_FIELDS = ("event_key", "event_time", "status_code", "status_text", "location", "remark")
# 业务单据上记运单的栏，以及认归属时要带的证据栏（各类单据自己有的栏；收货单没有来源栏 bizhub_source）。
DOCUMENT_LINKS = (
    ("Delivery Note", "lr_no", (), ("bizhub_source", "customer", "customer_name", "is_return")),
    ("Purchase Receipt", "lr_no", (), ("supplier",)),
    ("Stock Entry", "bizhub_stock_waybill", ("subcontracting_order",), ("bizhub_source", "supplier")),
)


def timestamp(value):
    return value.isoformat(sep=" ", timespec="microseconds") if value is not None else None


def manual_info(row):
    event = json.loads(row.get(MANUAL) or "{}")
    state = event.get("after") or {}
    return state if state.get("manual_delivered") else None


def shipment_row(doc):
    from .logistics_service import _parse_datetime, _parse_fee, _parse_weight_kg

    details = json.loads(doc.get(DETAIL_FIELD) or "{}")
    return SimpleNamespace(
        id=doc.get("name"), carrier=doc.get("carrier"), waybill_no=doc.get("awb_number"),
        created_at=_parse_datetime(doc.get("creation")), updated_at=_parse_datetime(doc.get("modified")),
        sender_address=unescape(doc.get("pickup_address") or "") or None,
        receiver_address=unescape(doc.get("delivery_address") or "") or None,
        freight_fee=_parse_fee(doc.get("shipment_amount")) if details.get("has_freight") else None,
        raw_summary_json=None, manual_info=manual_info(doc),
        return_attribution=details.get(RETURN_ATTRIBUTION),
        **{key: doc.get(field) for key, field in SUMMARY.items()},
        **{key: _parse_datetime(doc.get(field)) for key, field in TIMES.items()},
        **{key: details.get(key) for key in DETAIL if key != "weight_kg"},
        weight_kg=_parse_weight_kg(details.get("weight_kg")),
    )


async def list_shipments(erp, *, waybills=None, filters=(), fields=None, live=False):
    if waybills is not None and not waybills:
        return []
    where = [["bizhub_logistics_source", "is", "set"], ["docstatus", "=", 0], *filters]
    if waybills is not None:
        where.append(["awb_number", "in", sorted(set(waybills))])
    return await erp.list(DOCTYPE, fields=fields or LIST_FIELDS, filters=where, **({"live": True} if live else {}))


async def shipment_by_ref(erp, shipment_id):
    ref = str(shipment_id)
    field, value = ("bizhub_source_key", f"opening:logistics_shipments:{ref}") if ref.isdecimal() else ("name", ref)
    rows = await list_shipments(erp, filters=[["Shipment", field, "=", value]])
    return await erp.get(DOCTYPE, rows[0]["name"]) if rows else None


async def formal_waybill_documents(erp, waybills):
    """Use the waybill recorded on the submitted business document by its Owner."""
    wanted = set(waybills)
    if not wanted:
        return {}
    result = defaultdict(set)
    for number, doctype, row in await formal_waybill_rows(erp, wanted):
        result[number].add((doctype, row["name"]))
        if doctype == "Stock Entry" and row.get("subcontracting_order"):
            result[number].add(("Subcontracting Order", row["subcontracting_order"]))
    return result


async def formal_waybill_rows(erp, wanted=None, *, include_evidence=False):
    from .logistics_service import extract_waybill_numbers

    result = []
    for doctype, field, extra, evidence in DOCUMENT_LINKS:
        fields = ["name", field, *extra]
        filters = [["docstatus", "=", 1], [field, "is", "set"]]
        if include_evidence:
            fields.extend(("posting_date", "posting_time", *evidence))
        rows = await erp.list(doctype, fields=fields, filters=filters,
                              or_filters=[[field, "like", f"%{number}%"] for number in sorted(wanted)]
                              if wanted is not None and len(wanted) <= 20 else None)
        for row in rows:
            for number in extract_waybill_numbers(row.get(field)):
                if wanted is None or number in wanted:
                    result.append((number, doctype, row))
    return result


def links_for_display(doc, formal=()):
    linked = {
        ("Delivery Note", row["delivery_note"])
        for row in doc.get("shipment_delivery_note") or ()
    }
    linked.update((row["link_doctype"], row["link_name"]) for row in doc.get(LINKS) or ())
    return [{"doctype": doctype, "name": name} for doctype, name in sorted(linked | set(formal))]


def _route_rows(order, summary):
    from .logistics_service import _parse_datetime

    raw = order.get("raw") or {}
    response = raw.get("sf_route_query") or {}
    nodes = response.get("routes") if isinstance(response, dict) else None
    if nodes:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            yield {
                "event_time": timestamp(_parse_datetime(node.get("acceptTime"))),
                "status_code": node.get("secondaryStatusCode") or node.get("firstStatusCode") or node.get("opCode"),
                "status_text": node.get("secondaryStatusName") or node.get("firstStatusName"),
                "location": node.get("acceptAddress"),
                "remark": node.get("remark"),
            }
    elif summary["latest_event_time"] and any(summary[key] for key in ("status_code", "status_text", "route_remark")):
        yield {
            "event_time": timestamp(summary["latest_event_time"]), "status_code": summary["status_code"],
            "status_text": summary["status_text"], "location": None, "remark": summary["route_remark"],
        }


def _observed_shipment(doc, order, *, source, now):
    from .logistics_service import _apply_shipment_summary, _shipment_is_cancelled, _summary_from_laas_order

    summary = _summary_from_laas_order(order, doc["awb_number"])
    row = shipment_row(doc)
    _apply_shipment_summary(row, summary, source=source, now=now)
    values = {field: getattr(row, key) for key, field in SUMMARY.items()}
    values.update({field: timestamp(getattr(row, key)) for key, field in TIMES.items()})
    values.update(
        pickup_address=escape(row.sender_address, quote=False) if row.sender_address else None,
        delivery_address=escape(row.receiver_address, quote=False) if row.receiver_address else None,
        tracking_status="" if _shipment_is_cancelled(row) else ("Delivered" if row.signed_time else "In Progress"),
        **{DETAIL_FIELD: json.dumps({
            **json.loads(doc.get(DETAIL_FIELD) or "{}"),
            **{key: getattr(row, key) for key in DETAIL}, "has_freight": row.freight_fee is not None,
        }, ensure_ascii=False, default=str, sort_keys=True)},
    )
    if row.freight_fee is not None:
        values["shipment_amount"] = float(row.freight_fee)
    routes = {item["event_key"]: item for item in doc.get(ROUTES) or ()}
    for node in _route_rows(order, summary):
        node = {key: (str(value).strip() or None) if value is not None else None for key, value in node.items()}
        key = digest({**node, "event_time": (node["event_time"] or "").split(".")[0]})
        routes.setdefault(key, {**node, "event_key": key})
    values[ROUTES] = list(routes.values())
    return values


def _matches(doc, values):
    for field, expected in values.items():
        actual = doc.get(field)
        if field == ROUTES:
            def route_values(rows):
                return [
                    tuple((str(row.get(key) or "").replace("T", " ")[:19]
                           if key == "event_time" else row.get(key) or "") for key in ROUTE_FIELDS)
                    for row in (rows or ())
                ]
            if route_values(actual) != route_values(expected):
                return False
        elif field in TIMES.values():
            if str(actual or "").replace("T", " ")[:19] != str(expected or "")[:19]:
                return False
        elif field in {"pickup_address", "delivery_address"}:
            if unescape(actual or "") != unescape(expected or ""):
                return False
        elif (actual if actual is not None else "") != (expected if expected is not None else ""):
            return False
    return True


async def save_and_readback(erp, doc, values):
    """Apply the observed document with Frappe's original modified timestamp."""
    name = doc.get("name")
    changed = not name or not _matches(doc, values)
    if changed and name:
        await erp.save({"doctype": DOCTYPE, **doc, **values})
    elif changed:
        created = await erp.insert(DOCTYPE, {"doctype": DOCTYPE, **doc, **values})
        name = created["name"]
    current = await erp.get(DOCTYPE, name)
    if not _matches(current, values):
        raise LedgerUnavailable(f"ERPNext 运单回读不一致：{name}")
    return current, changed


async def record_return_attribution(erp, shipment_name, evidence):
    doc = await erp.get(DOCTYPE, shipment_name)
    details = json.loads(doc.get(DETAIL_FIELD) or "{}")
    details[RETURN_ATTRIBUTION] = evidence
    await save_and_readback(erp, doc, {
        DETAIL_FIELD: json.dumps(details, ensure_ascii=False, default=str, sort_keys=True),
    })


async def import_orders(erp, *, orders, source, now):
    from .logistics_service import canonical_waybill, normalize_waybill

    prepared = defaultdict(list)
    for order in orders:
        number = normalize_waybill(order.get("waybill_no"))
        if number and canonical_waybill(number) == number:
            prepared[number].append(order)
    existing = {}
    for row in await list_shipments(erp, waybills=prepared, filters=[["carrier", "=", "sf"]]):
        number = row["awb_number"]
        if number in existing:
            raise LedgerError(f"ERPNext 已有多张顺丰运单：{number}")
        existing[number] = row["name"]
    imported = {}
    changed_count = 0
    for number, observations in prepared.items():
        name = existing.get(number)
        doc = await erp.get(DOCTYPE, name) if name else {
            "carrier": "sf", "awb_number": number, "bizhub_source_key": f"logistics:sf:{number}",
        }
        planned = doc
        for order in observations:
            planned = {**planned, **_observed_shipment(planned, order, source=source, now=now)}
        values = {field: value for field, value in planned.items() if value != doc.get(field)}
        imported[number], changed = await save_and_readback(erp, doc, values)
        changed_count += int(changed)
    count = sum(map(len, prepared.values()))
    return {
        "source": source, "received": len(orders), "imported": count, "created": len(imported) - len(existing),
        "updated": count - (len(imported) - len(existing)), "skipped": len(orders) - count,
        "waybills": list(imported), "changed": changed_count,
        "shipment_observations": {number: shipment_row(doc) for number, doc in imported.items()},
    }


async def manual_delivery(erp, shipment_id, *, action, actor, reason, delivered_at=None):
    from .logistics_service import _manual_delivered_state
    from backend.timeutils import utc_now

    doc = await shipment_by_ref(erp, shipment_id)
    if doc is None:
        return None
    before = _manual_delivered_state(manual_info(doc))
    after = {
        "manual_delivered": action == "confirm",
        "delivered_at": delivered_at,
        "confirmed_by": actor if action == "confirm" else None,
        "reason": reason or None,
    }
    values = {}
    if before != after and (action == "confirm" or before["manual_delivered"]):
        event = {
            "action": action, "arrival_date": delivered_at, "actor": actor, "reason": reason,
            "occurred_at": timestamp(utc_now()), "before": before, "after": after,
        }
        values[MANUAL] = json.dumps(event, ensure_ascii=False, sort_keys=True)
    current, changed = await save_and_readback(erp, doc, values)
    row = shipment_row(current)
    return {
        "shipment": row, "changed": changed, "manual_delivered": row.manual_info is not None,
        "manual_delivered_at": (row.manual_info or {}).get("delivered_at"),
        "delivery_confirmed_by": (row.manual_info or {}).get("confirmed_by"),
        "route_remark": row.route_remark,
    }
