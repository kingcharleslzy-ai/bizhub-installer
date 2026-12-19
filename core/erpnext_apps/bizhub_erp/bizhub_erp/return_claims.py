"""Read customer claims from their source evidence and approved corrections."""

import base64
import json
import re
from collections import Counter
from decimal import Decimal
from html import escape
from unicodedata import normalize
from urllib.parse import quote, unquote

import frappe
from bs4 import BeautifulSoup

from .document_source import digest
from .legacy_refs import return_case_archive


def document_link(doctype, name, label=None):
    path = doctype.lower().replace(" ", "-")
    return f'<a href="/app/{path}/{quote(name, safe="")}">{escape(label or name)}</a>'


def original_line_link(delivery, line, item_name):
    href = f"/app/delivery-note/{quote(delivery, safe='')}#{quote(line, safe='')}"
    return f'<a href="{href}">{escape(item_name)}</a>'


def _waybills(value):
    text = normalize("NFKC", str(value or "")).upper()
    text = re.sub(r"\bSF[ -]*((?:\d[ -]*){11,12}\d)(?!\d)", lambda m: "SF" + re.sub(r"\D", "", m[1]), text)
    return {number.replace("-", "") for number in re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", text)}


def _shipment_numbers(shipment):
    numbers = _waybills(shipment.get("awb_number"))
    if (shipment.get("carrier") or "").lower() == "sf":
        numbers.update(n[2:] for n in tuple(numbers) if re.fullmatch(r"SF[0-9]{12,13}", n))
    return numbers


def _linked_shipments(description):
    return {unquote(a["href"].removeprefix("/app/shipment/"))
            for a in BeautifulSoup(description or "", "html.parser").find_all("a", href=True)
            if re.fullmatch(r"/app/shipment/[^/?#]+", a["href"])}


def task_links(doc, items, waybill, source):
    deliveries = list(dict.fromkeys(r.original_delivery for r in items if r.original_delivery))
    if deliveries:
        if doc.reference_type != "Delivery Note" or doc.reference_name not in deliveries:
            doc.reference_type, doc.reference_name = "Delivery Note", deliveries[0]
    elif source and not doc.reference_name:
        dt, name = source.get("doctype"), source.get("name")
        if source.get("channel") in ("mail", "wechat"):
            from .legacy_refs import MESSAGE_TABLES, make_source_key
            refs = frappe.get_list("Communication", filters={"bizhub_source_key": make_source_key(
                MESSAGE_TABLES[source["channel"]], source["source_id"])}, pluck="name", limit_page_length=2)
            if len(refs) == 1:
                dt, name = "Communication", refs[0]
            elif not refs:
                dt, name = None, None
            else:
                frappe.throw("退货来件有多个匹配的往来记录。")
        if dt is not None and (dt not in ("Sales Invoice", "Sales Order", "Delivery Note", "Communication") or not frappe.db.exists(dt, name)):
            frappe.throw("退货待办关联的正式单据或来件不存在。")
        if dt:
            original = frappe.get_doc(dt, name)
            original.check_permission("read")
            doc.reference_type, doc.reference_name = dt, name
    links = ["原发货单 " + document_link("Delivery Note", n) for n in deliveries if n != doc.reference_name]
    links.extend("原发货行 " + original_line_link(row.original_delivery, row.original_delivery_item, row.item_name)
                 for row in items if row.original_delivery and row.original_delivery_item and row.item_name)
    numbers = _waybills(waybill)
    if numbers:
        or_filters = [["awb_number", "like", f"%{'%'.join(num)}%"] for num in sorted(numbers)[:8]]
        candidates = []
        complete = False
        page_size = 200
        for page in range(20):
            batch = frappe.get_list("Shipment", filters={"docstatus": ["!=", 2]}, or_filters=or_filters,
                                    fields=["name", "carrier", "awb_number"],
                                    limit_start=page * page_size, limit_page_length=page_size)
            candidates.extend(batch)
            if len(batch) < page_size:
                complete = True
                break
        matched = [s.name for s in candidates if _shipment_numbers(s) & numbers]
        if complete and len(matched) == 1:
            links.append("案件关联运单 " + document_link("Shipment", matched[0], waybill))
        else:
            links.append("来件运单号：" + escape(waybill))
    else:
        links.extend("案件关联运单 " + document_link("Shipment", n) for n in sorted(_linked_shipments(doc.description)))
    return "".join("<br>" + line for line in links)


# 退货不另要复称（所有者 12-08：“只要退货的信息在群里就证明实物退货重量没问题了”）。群里的退货消息记成挂原发货行的
# 退货发货单，实物和重量就按它算；退货案只是把同一件退货的来件串起来，收货、回库、关案都看退货发货单（见 _received）。
# 为什么：退货案原先自己记一套“待复称 → 已复称”，读单记退货发货单是另一条路，两边不联动，货早退回、关注还挂着。
_RECEIVABLE = {"reported", "accepted", "in_transit", "received_pending_weigh", "weighed"}


def follow_up(stage, physical, inventory, financial, received):
    if stage == "closed":
        return "待审", ""
    if (stage in {"reported", "accepted", "in_transit"} and physical in {"required", "mixed"}
            and not Decimal(str(received or 0)) and inventory not in {"applied", "review_required"}):
        return "关注", "等退货实物到仓入库后自动推进，也可直接留言交值班台处理。"
    if stage == "received_pending_weigh" and inventory != "applied":
        return "待审", "实物已签收，待记退货入库。"
    if inventory == "review_required":
        return "待审", "退货已入库，待核对原销售单和入库记录。"
    return "待审", "退货扣款或结算待核对。" if financial == "pending" else ""


def _received(result):
    """要实物退回的案件，每块都有挂原发货行的退货发货单入账，就是已到货回库，重量按退货单记；
    财务也已定（不是待处理）就整案办完。状态全由正式退货单推出来，不再等人登记收货或复称。"""
    items = [item for item in result["items"] if item.get("original_delivery_item")]
    if (result.get("physical_return_mode") != "required" or result.get("lifecycle_status") not in _RECEIVABLE
            or not items or not all(item.get("receipts") for item in items)):
        return
    result["inventory_resolution_status"] = "applied"
    result["lifecycle_status"] = "closed" if result.get("financial_adjustment_status") != "pending" else "weighed"


@frappe.whitelist(methods=["GET"])
def case_detail(name: str, with_history: bool = False):
    task = frappe.get_doc("ToDo", name)
    task.check_permission("read")
    task.apply_fieldlevel_read_permissions()
    if not re.fullmatch(r"sales-return-case:[1-9][0-9]*", task.get("bizhub_todo_key") or ""):
        frappe.throw("请选择退货待办。")
    archive = return_case_archive(name)
    keys = {r["original_delivery_key"] for r in archive.get("origin_items", ()) if r.get("original_delivery_key")}
    rows = frappe.qb.get_query("Delivery Note", ignore_permissions=False, filters={
        "docstatus": 1, "is_return": 0, "bizhub_source_key": ["in", sorted(keys)]},
        fields=["name", "bizhub_source_key", "items.name as line", "items.bizhub_line_key", "items.item_name",
                "items.stock_uom", "items.stock_qty"]).run(as_dict=True) if keys else []
    by_source = {r.bizhub_source_key: r.name for r in rows}
    by_line = {(r.name, r.bizhub_line_key): r.line for r in rows}
    decisions = _decisions(task)
    result = _review(task, by_source, by_line, archive, decisions)
    if with_history:
        result.update(archive=archive, decisions=decisions)
    _read_receipts(result, task.bizhub_todo_key.split(":", 1)[1])
    if result.get("actual_received_weight_g") in (None, ""):
        received = [item["actual_weight_g"] for item in result["items"]
                    if item.get("receipts") and item.get("actual_weight_g") not in (None, "")]
        if received:
            result["actual_received_weight_g"] = sum(Decimal(str(weight)) for weight in received)
    _received(result)
    if task.reference_type in ("Delivery Note", "Sales Order", "Sales Invoice") and task.reference_name:
        source = frappe.get_doc(task.reference_type, task.reference_name)
        source.check_permission("read")
        source.apply_fieldlevel_read_permissions()
        result["customer_name"] = source.get("customer_name") or source.get("customer")
    if not result.get("waybill_no"):
        shipments = _linked_shipments(task.description)
        if len(shipments) == 1 and frappe.has_permission("Shipment", "read"):
            numbers = frappe.get_list("Shipment", filters={"name": shipments.pop()}, pluck="awb_number")
            if numbers:
                result["waybill_no"] = numbers[0]
    lines = {(r.name, r.line): r for r in rows}
    labels = {}
    for anchor in BeautifulSoup(task.description or "", "html.parser").find_all("a", href=True):
        link = re.fullmatch(r"/app/delivery-note/([^/#?]+)#([^/#?]+)", anchor["href"])
        if link:
            labels[tuple(map(unquote, link.groups()))] = anchor.get_text(strip=True)
    for item in result["items"]:
        key = item.get("original_delivery"), item.get("original_delivery_item")
        if key in labels:
            item["item_name"] = labels[key]
        line = lines.get(key)
        if line:
            item["item_name"] = item.get("item_name") or line.item_name
    if not result.get("inventory_resolution_status"):
        result["inventory_resolution_status"] = "pending"
    item_fields = ("name", "source_key", "item_index", "crystal_id", "item_name", "spec", "original_weight_g",
                   "claimed_weight_g", "actual_weight_g", "original_delivery", "original_delivery_item",
                   "original_line_key", "receipts", "inspections")
    result["items"] = [{key: item[key] for key in item_fields if key in item} for item in result["items"]]
    return {**result, "date": task.date, "status": task.status}


@frappe.whitelist(methods=["GET"])
def customer_cases(company: str, customers: str):
    names = frappe.parse_json(customers)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        frappe.throw("请选择客户。")
    if not names:
        return []
    tasks = frappe.get_list("ToDo", filters={"status": ["!=", "Cancelled"], "bizhub_todo_key": ["like", "sales-return-case:%"]},
                            fields=["name", "reference_type", "reference_name"], order_by="date desc, name desc",
                            limit_page_length=0)
    references = set()
    for dt in ("Delivery Note", "Sales Order", "Sales Invoice"):
        candidates = [t.reference_name for t in tasks if t.reference_type == dt]
        if candidates and frappe.has_permission(dt, "read"):
            refs = frappe.get_list(dt, filters={"company": company, "customer": ["in", names], "name": ["in", candidates]},
                                   pluck="name", limit_page_length=0)
            references.update((dt, name) for name in refs)
    results = []
    parties = {value for r in frappe.get_list("Customer", filters={"name": ["in", names]},
                                              fields=["name", "customer_name"], limit_page_length=0)
               for value in (r.name, r.customer_name)}
    for task in tasks:
        if (task.reference_type, task.reference_name) in references:
            results.append(case_detail(task.name))
        elif not task.reference_type or task.reference_type == "Communication":
            decisions = _decisions(task)
            participant = decisions[-1].get("participant", {}) if decisions else {}
            if participant.get("company") == company and participant.get("customer") in parties:
                results.append(case_detail(task.name))
    return results


def _decisions(task):
    from .ledger_apply import WRITER_ROLE

    comments = frappe.get_list("Comment", filters={"reference_doctype": "ToDo", "reference_name": task.name,
                               "comment_type": "Comment", "content": ["like", "%BizHubReturnReceipt:%"]},
                               fields=["content", "owner", "modified_by"], order_by="creation asc, name asc",
                               limit_page_length=0)
    decisions = []
    for comment in comments:
        match = re.search(r"BizHubReturnData:([A-Za-z0-9_=-]+)", comment.content)
        if (not match or WRITER_ROLE not in frappe.get_roles(comment.owner)
                or WRITER_ROLE not in frappe.get_roles(comment.modified_by)):
            continue
        decisions.append(json.loads(base64.urlsafe_b64decode(match[1])))
    return decisions


def _review(task, by_source, by_line_key, archive, decisions):
    case_id = int(task.bizhub_todo_key.split(":")[1])
    header = next(iter(archive.get("sales_return_cases") or ()), {})
    archived_items = {str(row["id"]): row for row in archive.get("sales_return_case_items", ())}
    items = []
    for index, origin in enumerate(archive.get("origin_items") or ()):
        delivery = by_source.get(origin.get("original_delivery_key"))
        raw = archived_items.get(origin["source"].split(":")[-1], {})
        items.append({**raw, **origin, "item_index": raw.get("item_index", index), "name": origin["source"], "source_key": origin["source"],
                      "original_delivery": delivery,
                      "original_delivery_item": by_line_key.get((delivery, origin.get("original_line_key")))})
    seen_events = set()
    for decision in decisions:
        for event in decision.get("events", ()):
            receipt = event["idempotency_key"]
            if receipt in seen_events:
                continue
            seen_events.add(receipt)
            data = json.loads(event["payload_json"])
            for field in ("po_number", "shipment_num", "waybill_no", "physical_return_mode", "financial_adjustment_status",
                          "claimed_weight_g", "actual_received_weight_g", "original_shipped_weight_g"):
                value = data.get(field)
                if value not in (None, ""):
                    header[field] = value
            if not header.get("customer_name") and data.get("customer_name"):
                header["customer_name"] = data["customer_name"]
            if event["event_type"] != "claim_corrected" and data.get("lifecycle_status"):
                header["lifecycle_status"] = data["lifecycle_status"]
            stage = {"reported": "reported", "accepted": "accepted", "dispatched": "in_transit",
                     "received_pending_weigh": "received_pending_weigh", "weighed": "weighed",
                     "closed": "closed"}.get(event["event_type"])
            if stage:
                header["lifecycle_status"] = stage
            refs = decision.get("item_refs", {}).get(receipt)
            if refs is not None or event["event_type"] == "reported":
                for position, row in enumerate(data.get("items", ())):
                    binding = refs[position] if refs is not None else None
                    if refs is not None and binding is None:
                        continue
                    origin = row.get("return_origin") or {}
                    delivery, line = (origin.get("name"), origin.get("line")) if origin.get("doctype") == "Delivery Note" else (None, None)
                    if refs is None and line and any(i.get("original_delivery_item") == line and i.get("crystal_id") == row.get("crystal_id")
                                    for i in items):
                        continue
                    index = binding["index"] if binding else len(items)
                    key = f"sales-return-case:{case_id}:item:{index}"
                    items.append({**row, "name": line or key, "item_index": index, "source_key": key,
                                  "crystal_id": str(row.get("crystal_id") or "").strip().upper(),
                                  "claimed_weight_g": row.get("claimed_weight_g", row.get("weight_g")),
                                  "item_name": binding["label"] if binding else row.get("item_name"),
                                  "original_delivery": delivery, "original_delivery_item": line,
                                  "original_line_key": origin.get("line_key")})
            by_index = {item["item_index"]: item for item in items}
            if event["event_type"] == "weighed":
                for values in data.get("items", ()):
                    item = by_index.get(values.get("item_index"))
                    if item is not None and values.get("actual_weight_g") not in (None, ""):
                        item["actual_weight_g"] = values["actual_weight_g"]
            by_id = {(1 << 52) + int(digest([case_id, i])[:13], 16): item for i, item in by_index.items()}
            for change in data.get("item_enrichments", ()):
                item = by_id.get(change["item_id"])
                if item is not None:
                    item.update(change.get("values") or {})
            if event["event_type"] == "claim_corrected":
                after = data.get("after") or {}
                header["claimed_weight_g"] = after["claimed_weight_g"]
                corrected = {row["item_id"]: row["claimed_weight_g"] for row in after.get("items", ())}
                withdrawn = data.get("items") or {}
                for item_id, item in by_id.items():
                    if item_id in corrected:
                        item["claimed_weight_g"] = corrected[item_id]
                    elif str(item_id) in withdrawn:
                        item["claimed_weight_g"] = Decimal(str(item["claimed_weight_g"])) - Decimal(withdrawn[str(item_id)])
        header.update(decision.get("disposition") or {})
        if decision.get("participant", {}).get("customer"):
            header["customer_name"] = decision["participant"]["customer"]
        if decision.get("kind") == "slice":
            for source in decision.get("sources", ()):
                facts = json.loads(source.get("payload_json") or "{}")
                origin = facts.get("return_origin") or {}
                if not origin:
                    continue
                key = f"sales-return-case:{case_id}:item:0"
                linked = origin.get("doctype") == "Delivery Note"
                items = [{"name": key, "item_index": 0, "source_key": key,
                          "item_name": facts.get("item_name"), "spec": facts.get("spec"),
                          "original_delivery": origin.get("name") if linked else None,
                          "original_delivery_item": origin.get("line") if linked else None,
                          "original_line_key": origin.get("line_key") if linked else None}]
    fields = ("customer_name", "po_number", "shipment_num", "waybill_no", "physical_return_mode", "lifecycle_status",
              "inventory_resolution_status", "financial_adjustment_status", "claimed_weight_g", "actual_received_weight_g",
              "original_shipped_weight_g")
    return {**{field: header.get(field) for field in fields}, "name": task.name,
            "case_no": str(header.get("case_no") or case_id), "items": items}


def _read_receipts(case, case_id):
    """Use the posted return quantity. A receipt can exist without an inspection."""
    items = case["items"]
    # 退货单行上的行号是案件明细号，或读单直接记的批次编号（退货按批次编号认，所有者 11-27）。
    keys = {key for item in items for key in (item.get("source_key"), item.get("crystal_id")) if key}
    if not keys or not frappe.has_permission("Delivery Note", "read"):
        return
    source = f"sales_return_inbound:return_case:{case_id}"
    fields = ["name", "bizhub_source", "return_against", "items.name as receipt_line", "items.bizhub_line_key",
              "items.dn_detail", "items.stock_qty", "items.stock_uom", "items.item_code", "items.batch_no",
              "items.quality_inspection"]
    receipts = {}
    for filters in ({"items.bizhub_line_key": ["in", sorted(keys)]}, {"bizhub_source": source}):
        rows = frappe.qb.get_query("Delivery Note", ignore_permissions=False, fields=fields,
                                   filters={"docstatus": 1, "is_return": 1, **filters}).run(as_dict=True)
        receipts.update((r.receipt_line, r) for r in rows)
    receipts = receipts.values()
    names = {r.name for r in receipts}
    inspections = []
    item_counts = {}
    batch_counts = {}
    if names and frappe.has_permission("Quality Inspection", "read"):
        inspections = frappe.get_list("Quality Inspection", filters={"docstatus": 1, "reference_type": "Delivery Note",
                                     "reference_name": ["in", sorted(names)]},
                                      fields=["name", "reference_name", "item_code", "batch_no", "status", "inspected_by"],
                                      limit_page_length=0)
        if inspections:
            all_items = frappe.qb.get_query("Delivery Note", ignore_permissions=False,
                                            filters={"name": ["in", sorted(names)]},
                                            fields=["name", "items.item_code", "items.batch_no"]).run(as_dict=True)
            item_counts = Counter((r.name, r.item_code) for r in all_items)
            batch_counts = Counter((r.name, r.item_code, r.batch_no) for r in all_items)
    origins = Counter((i.get("original_delivery"), i.get("original_delivery_item")) for i in items)
    for item in items:
        origin = item.get("original_delivery"), item.get("original_delivery_item")
        rows = [r for r in receipts if (r.return_against, r.dn_detail) == origin and all(origin)
                and (r.bizhub_line_key in {item.get("source_key"), item.get("crystal_id")}
                     or (r.bizhub_source == source and origins[origin] == 1))]
        if not rows:
            continue
        item["receipts"] = sorted({r.name for r in rows})
        item["inspections"] = [q for q in inspections if any(q.reference_name == r.name and q.item_code == r.item_code
                                  and (q.name == r.quality_inspection or (q.batch_no and q.batch_no == r.batch_no
                                       and batch_counts[(r.name, r.item_code, r.batch_no)] == 1)
                                       or (not q.batch_no and item_counts.get((r.name, r.item_code)) == 1))
                                  for r in rows)]
        if all(r.stock_uom in {"Gram", "g", "克"} and r.stock_qty < 0 for r in rows):
            item["actual_weight_g"] = sum(-Decimal(str(r.stock_qty)) for r in rows)


def delivery_changed(doc, method=None):
    """发货单（含退货发货单）入账或作废后，在事务提交后重算挂着它的退货案，不阻断原单提交授权边界。"""
    if frappe.flags.in_import or (not doc.get("is_return") and doc.docstatus != 1):
        return
    original = doc.get("return_against") if doc.get("is_return") else doc.name
    if not original:
        return
    frappe.enqueue(
        "bizhub_erp.return_claims._reconcile_delivery_return_cases",
        enqueue_after_commit=True,
        original=original,
    )


def _reconcile_delivery_return_cases(original):
    """退货单都到了、财务也定了，退货案当场关（在提交后异步执行，与原单权限和锁隔离）。"""
    href = f"/app/delivery-note/{quote(original, safe='')}"
    filters = {"status": "Open", "bizhub_todo_key": ["like", "sales-return-case:%"]}
    names = set(frappe.get_all("ToDo", filters={**filters, "reference_type": "Delivery Note",
                                                "reference_name": original}, pluck="name"))
    names.update(frappe.get_all("ToDo", filters={**filters, "description": ["like", f"%{href}%"]}, pluck="name"))
    for name in sorted(names):
        detail = case_detail(name)
        if not any(item.get("original_delivery") == original for item in detail["items"]):
            continue
        todo = frappe.get_doc("ToDo", name, for_update=True)
        receipts = sorted({receipt for item in detail["items"] for receipt in item.get("receipts") or ()})
        if detail["lifecycle_status"] == "closed":
            weight = detail.get("actual_received_weight_g")
            todo.status = "Closed"
            todo.description = (f"{todo.description or ''}<br>关闭原因：退货发货单 {escape('、'.join(receipts))} 已入账"
                                + (f"（实收 {escape(str(weight))} 克）" if weight not in (None, "") else "") + "。")
            todo.save(ignore_permissions=True)
            continue
        from .native_attention import todo_kind_tag, write_todo_kind

        kind, reason = follow_up(detail["lifecycle_status"], detail["physical_return_mode"],
                                 detail["inventory_resolution_status"], detail["financial_adjustment_status"],
                                 detail.get("actual_received_weight_g"))
        description = re.sub(r"待办事项：[^<]*", f"待办事项：{escape(reason)}" if reason else "", todo.description or "")
        if description != (todo.description or ""):
            todo.description = description
            todo.save(ignore_permissions=True)
        if not todo.get("bizhub_watch_reason") and todo_kind_tag(todo.get("_user_tags")) != kind:
            write_todo_kind(todo, kind)
