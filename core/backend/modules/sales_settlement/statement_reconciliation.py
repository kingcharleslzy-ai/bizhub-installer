"""Read original customer statements and the formal settlement projection."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import re
from pathlib import Path
from backend.kernel.runtime.public import parse_measure
from backend.modules.master_data.public import normalize_identity
from backend.modules.trade_core.public import compare_statement_sheet, parse_statement_number as _number


def _text(value):
    return "" if value is None else str(value).strip()


def _statement_value(key, value):
    if key == "weight":
        return parse_measure(value, target_unit="g")
    if key == "quantity":
        text = _text(value).removeprefix("*")
        count = parse_measure(text, target_unit="count")
        if count is not None or "+" not in text:
            return count
        parts = [parse_measure(part, target_unit="count") for part in text.split("+")]
        return sum(parts) if all(part is not None for part in parts) else None
    return _number(value)


def _date(value, *, year, datemode=0):
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)):
        from xlrd import xldate_as_datetime
        try:
            return xldate_as_datetime(value, datemode).date().isoformat()
        except (ValueError, OverflowError):
            return ""
    text = _text(value).split("T")[0].split(" ")[0]
    match = re.fullmatch(r"(?:(\d{2}|20\d{2})[.年/-])?(\d{1,2})[.月/-](\d{1,2})日?", text)
    if not match:
        return ""
    y, m, d = match.groups()
    try:
        return date(int(y) + (2000 if len(y) == 2 else 0) if y else year, int(m), int(d)).isoformat()
    except ValueError:
        return ""



def read_statement_sheet(sheet, values, *, layouts, year, datemode=0):
    """Layout parameters identify columns; every supplied detail stays separate."""
    for layout in layouts:
        for header_index, header in enumerate(values[:10]):
            columns = {key: next((i for i, cell in enumerate(header)
                if normalize_identity(cell) in {normalize_identity(a) for a in aliases}), -1)
                for key, aliases in layout["columns"].items()}
            if any(columns.get(key, -1) < 0 for key in layout["required"]):
                continue
            customer = sheet if layout.get("customer_from_sheet") else ""
            if not customer:
                title = " ".join(_text(cell) for row in values[:header_index] for cell in row)
                match = re.search(layout["customer_pattern"], title)
                customer = match.group(1).strip() if match else ""
            rows, summaries, carried_date = [], [], ""
            historical = 0
            amount_sum, missing_amounts = Decimal(0), 0
            segment_start, prior_sum, prior_missing = 0, Decimal(0), 0
            for offset, row in enumerate(values[header_index + 1:], header_index + 2):
                def cell(key):
                    index = columns.get(key, -1)
                    return row[index] if 0 <= index < len(row) else None
                if not any(_text(v) for v in row):
                    continue
                labels = [label for label in layout.get("summary_labels", ()) if any(label in _text(v) for v in row)]
                if labels:
                    label = labels[0] if len(labels) == 1 else None
                    start, before, missing = (segment_start, prior_sum, prior_missing) if label == "小计" else (0, 0, 0)
                    complete = label in {"小计", "累计", "合计"} and start < len(rows) and missing_amounts == missing
                    summaries.append({"sheet": sheet, "row": offset, "label": label,
                        "detail_amount_sum": str(amount_sum - before) if complete else None,
                        "detail_first_row": rows[start]["row"] if start < len(rows) else None,
                        "detail_last_row": rows[-1]["row"] if start < len(rows) else None,
                        "amounts": [str(amount) for column in layout.get("summary_amount_columns", (columns["amount"],))
                                    if column < len(row) and (amount := _number(row[column])) is not None]})
                    if label == "小计":
                        segment_start, prior_sum, prior_missing = len(rows), amount_sum, missing_amounts
                    continue
                raw_date = cell("date")
                if normalize_identity(raw_date) in {normalize_identity(a) for a in layout["columns"]["date"]}:
                    continue
                observed_date = _date(raw_date, year=year, datemode=datemode)
                if not _text(raw_date) and layout.get("carry_date"):
                    observed_date = carried_date
                if observed_date:
                    carried_date = observed_date
                if observed_date and int(observed_date[:4]) != year:
                    historical += 1
                    missing_amounts += 1
                    continue
                fact = {"sheet": sheet, "row": offset, "customer": customer, "date": observed_date,
                        "spec": _text(cell("spec")), "payment_date": _date(cell("payment_date"), year=year, datemode=datemode)}
                for key in ("quantity", "weight", "unit_price", "amount", "received", "balance"):
                    number = _statement_value(key, cell(key))
                    fact[key] = str(number) if number is not None else None
                    if key in {"quantity", "weight"} and number is None and _text(cell(key)):
                        fact.setdefault("unparsed_fields", {})[key] = _text(cell(key))
                fact["reported_fields"] = [key for key in ("quantity", "weight", "amount", "received", "balance") if _text(cell(key))]
                fact["treatment_state"] = next((state for label, state in layout.get("treatment_labels", ())
                                                 if label in fact["spec"]), None)
                fact["identity_spec"] = next((fact["spec"].replace(label, "").strip("()（） ")
                                              for label, _ in layout.get("treatment_labels", ()) if label in fact["spec"]), fact["spec"])
                if not fact["spec"] and not fact["reported_fields"]:
                    continue
                rows.append(fact)
                if fact["amount"] is None:
                    missing_amounts += 1
                else:
                    amount_sum += Decimal(fact["amount"])
            return {"customer": customer, "sheet": sheet, "rows": rows, "summaries": summaries,
                    "historical": historical, "layout": layout["name"]}
    return None



async def _statement_shipments(db, statements, name_ids, *, policy, year):
    """办事前核对：按客户和原生发货行查单，销售单和红字沿原生行关联核对。"""
    from backend.modules.inventory.public.erpnext import InventoryLedger
    from backend.modules.sales.public import return_origin
    from .ledger_documents import party_name

    party_ids = {next(iter(ids)) for statement in statements
                 if len(ids := name_ids.get(normalize_identity(statement["customer"]), set())) == 1}
    if not party_ids:
        return {}
    margin = timedelta(days=max(policy.statement_date_tolerance_days(), policy.statement_twin_date_tolerance_days()))
    start, end = date(year, 1, 1) - margin, date(year, 12, 31) + margin
    inventory = InventoryLedger()
    result = {}
    try:
        for party_id in sorted(party_ids):
            customer = await party_name(db, party_id)
            deliveries = await inventory.shipment_lines(
                start=start, end=end, customer=customer, origin_fields=True)
            if not deliveries:
                continue
            codes = {row["item_code"] for row in deliveries}
            shipment_names = {row["name"] for row in deliveries}
            details = {row["detail_name"] for row in deliveries}
            originals = await inventory.return_invoice_lines(
                customer=customer, item_codes=codes, delivery_details=details)
            delivered_back = await inventory.shipment_lines(
                end=None, customer=customer, item_codes=codes, origin_fields=True, return_against=shipment_names)
            invoice_names = {row["name"] for row in originals}
            credited = await inventory.return_invoice_lines(
                customer=customer, item_codes=codes, return_against=invoice_names) if invoice_names else []
            physical_links = {row["detail_name"]: row.get("dn_detail") for row in delivered_back}
            original_links = {row["detail_name"]: row["dn_detail"] for row in originals}
            candidate_links = defaultdict(set)
            original_by_delivery, credit_by_delivery = defaultdict(list), defaultdict(list)
            for row in originals:
                original_by_delivery[row["dn_detail"]].append(row)
                candidate_links[row["name"], row["item_code"]].add(row["dn_detail"])
            uncertain = set()
            for row in credited:
                detail = original_links.get(row.get("sales_invoice_item")) or physical_links.get(row.get("dn_detail"))
                if detail:
                    credit_by_delivery[detail].append(row)
                else:
                    uncertain.update(candidate_links[row["return_against"], row["item_code"]])
            docs = {}
            statement_reports_received = any(
                "received" in line["reported_fields"] for statement in statements for line in statement["rows"]
                if party_id in name_ids.get(normalize_identity(statement["customer"]), set()))
            for row in deliveries:
                detail = row["detail_name"]
                key = return_origin.reference_key(reference := return_origin.native_reference(row))
                billed = original_by_delivery[detail]
                credits = credit_by_delivery[detail]
                rates = {Decimal(str(line["rate"])) for line in billed}
                grams = row["stock_uom"] in {"克", "Gram", "g"}
                fact = {
                    "id": key, "reference": reference, "customer_party_id": party_id, "customer_name": customer,
                    "business_date": row["posting_date"], "ship_date": row["posting_date"],
                    "spec": row["item_name"], "product_name": row["item_name"],
                    "quantity_num": (1 if row.get("batch_no") else None) if grams else row["stock_qty"],
                    "rough_detail_weight_g": row["stock_qty"] if grams else None,
                    "unit_price": next(iter(rates)) if len(rates) == 1 else row.get("rate") if not rates else None,
                    "net_receivable": sum(Decimal(str(line["amount"])) for line in [*billed, *credits])
                                      if billed and detail not in uncertain else None,
                }
                if len(billed) == 1:
                    name = billed[0]["name"]
                    if name not in docs:
                        docs[name] = await inventory.erp.get("Sales Invoice", name)
                    invoice = docs[name]
                    if len(invoice["items"]) == 1:
                        fact["remaining_receivable"] = invoice["outstanding_amount"]
                        if statement_reports_received:
                            payments = await inventory.erp.list("Payment Entry", fields=[
                                "posting_date", "`tabPayment Entry Reference`.allocated_amount as allocated_amount",
                            ], filters=[["docstatus", "=", 1], ["company", "=", inventory.config.company],
                                        ["party_type", "=", "Customer"], ["party", "=", customer],
                                        ["Payment Entry Reference", "reference_doctype", "=", "Sales Invoice"],
                                        ["Payment Entry Reference", "reference_name", "=", name]])
                            fact["payment_allocations"] = [
                                {"business_date": payment["posting_date"], "allocated_amount": payment["allocated_amount"]}
                                for payment in payments]
                result[key] = fact
    finally:
        await inventory.close()
    return result


async def read_customer_statement_context(db, *, payload, source_files=None):
    """The reference Owner reads original rows and the existing settlement projection."""
    from backend.modules.platform.evidence.public import read_source_file
    from .erpnext_ledger import Ledger
    from .policy import settlement_policy

    if source_files is None:
        return payload.get("owner_context") or {}
    policy = settlement_policy()
    statements, files, unsupported, totals_sheets = [], [], [], []
    year = date.fromisoformat(payload["business_date"]).year
    for item in source_files:
        if Path(item["filename"]).suffix.lower() not in {".xls", ".xlsx", ".xlsm"}:
            unsupported.append(item["filename"])
            continue
        text, metadata = read_source_file(Path(item["path"]), filename=item["filename"])
        if metadata["sha256"] != item["sha256"]:
            raise ValueError("statement_source_file_hash_changed")
        totals = await policy.statement_totals_sheet(db, Path(item["path"])) if policy.statement_totals_sheet else None
        if totals:
            # 按总数核的客户对账单：不逐笔配，按货品合计和我方“按总数对账”的剩余未开比。
            totals_sheets.append({**totals, "filename": item["filename"]})
            files.append({key: metadata[key] for key in ("source_file_ref", "sha256", "filename", "size_bytes")})
            continue
        sheets = defaultdict(list)
        for line in text.splitlines():
            row = json.loads(line)
            if "row" in row:
                values = row.get("values")
                if values is None:
                    from openpyxl.utils.cell import column_index_from_string
                    cells = row.get("cells", [])
                    values = [None] * max((column_index_from_string(c["column"]) for c in cells), default=0)
                    for cell in cells:
                        values[column_index_from_string(cell["column"]) - 1] = cell.get("value")
                sheets[row["sheet"]].append(values)
        for name, rows in sheets.items():
            parsed = read_statement_sheet(name, rows, layouts=policy.statement_layouts, year=year)
            if parsed is None:
                unsupported.append(f"{item['filename']} / {name}")
            else:
                statements.append({**parsed, "filename": item["filename"]})
        files.append({key: metadata[key] for key in ("source_file_ref", "sha256", "filename", "size_bytes")})
    if not totals_sheets and not statements:
        # 截图只有附件名时，取读单实际选中的一封原信或引用回复；同一份原表不能累加两次。
        emails = {ref.removeprefix("Communication:") for ref in payload.get("attachment_refs") or []
                  if isinstance(ref, str) and ref.startswith("Communication:")}
        if len(emails) == 1:
            from backend.modules.platform.evidence.public import read_mail_body

            name, = emails
            ledger = Ledger.open()
            try:
                mail = await ledger.erp.list("Communication", fields=["name", "content"],
                    filters=[["name", "=", name], ["communication_medium", "=", "Email"]], live=True)
            finally:
                await ledger.close()
            if mail:
                content = mail[0].get("content") or ""
                _, tables = read_mail_body(content)
                sheets = {f"正文表 {index}": rows for index, rows in enumerate(tables, 1)}
                totals = await policy.statement_totals_sheet(db, sheets) if policy.statement_totals_sheet and sheets else None
                if totals:
                    totals_sheets.append({**totals, "filename": name})
                else:
                    for title, rows in sheets.items():
                        parsed = read_statement_sheet(title, rows, layouts=policy.statement_layouts, year=year)
                        if parsed:
                            statements.append({**parsed, "filename": name})
                        else:
                            unsupported.append(title)
                files.append({"source_file_ref": f"Communication:{name}", "filename": name,
                              "sha256": hashlib.sha256(content.encode()).hexdigest(), "size_bytes": len(content.encode())})
    results = await _detail_statement_results(db, statements, policy, year) if statements else []
    details = []
    for result in results:
        counts = {field: sum(any(d["type"] == f"{field}_mismatch" or
                                 (d.get("field") == field and d["type"] == "not_comparable")
                                 for d in row["differences"]) for row in result["rows"])
                  for field in ("quantity", "weight", "unit_price", "amount")}
        weight_detail = f"、重量待核 {counts['weight']} 行" if counts["weight"] else ""
        details.append(f"{result['customer']}：已核对 {len(result['rows'])} 行；"
                       f"数量待核 {counts['quantity']} 行{weight_detail}、单价待核 {counts['unit_price']} 行、"
                       f"金额对不上 {counts['amount']} 行；合计待核 {result['summary_difference_count']} 处")
    if not results and not totals_sheets:
        details.append("缺少可核对的原件/版式")
    if unsupported:
        details.append(f"未覆盖：{'、'.join(unsupported)}")
    risks = []
    if (unsupported or (not results and not totals_sheets)
            or any(r["difference_count"] or r["summary_difference_count"] for r in results)):
        risks.append({"code": "owner_lifecycle_conflict", "field": "notes", "severity": "review",
            "detail": "客户对账单核对：" + "；".join(details) + "。请核实原表与正式单据差异；不自动改钱账。",
            # 逐行明细已在 owner_context.customers；这里只放每家的计数，不再整份复制一遍。
            "source_refs": payload.get("source_refs", []), "observed_value": {"customers": [
                {key: r.get(key) for key in ("customer", "matched_count", "difference_count", "summary_difference_count")}
                for r in results]}})
    if totals_sheets:
        totals, total_risks = await _totals_statement_context(totals_sheets, payload, policy)
        results.extend(totals)
        risks.extend(total_risks)
    # Audit values are JSON scalars; neither this reader nor the reference Owner writes money.
    return json.loads(json.dumps({"files": files, "customers": results, "unsupported": unsupported, "risks": risks}, ensure_ascii=False, default=str))


async def _detail_statement_results(db, statements, policy, year):
    from backend.modules.master_data.public import lookup, run_standard_read
    from .erpnext_ledger import Ledger
    from .ledger_documents import party_name

    name_ids = await run_standard_read(db, lambda connection: lookup.party_name_ids(connection))
    orders = await _statement_shipments(db, statements, name_ids, policy=policy, year=year)
    indexes = {"party_id_by_name": {name: next(iter(ids)) for name, ids in name_ids.items() if len(ids) == 1},
               "party_catalog_complete": True, "sales_orders": orders}
    party_ids = indexes["party_id_by_name"]
    customers = {party_ids[name] for statement in statements
                 if (name := normalize_identity(statement["customer"])) in party_ids}
    tolerances = {}
    default_tolerance = policy.threshold("statement_amount_tolerance")
    if customers:
        ledger = Ledger.open()
        try:
            names = {party_id: await party_name(db, party_id) for party_id in sorted(customers)}
            profiles = await ledger.erp.list("Customer", fields=["name", "bizhub_amount_tolerance"],
                                             filters=[["name", "in", sorted(set(names.values()))]])
            by_name = {row["name"]: value for row in profiles
                       if (value := _number(row["bizhub_amount_tolerance"])) is not None}
            tolerances = {party_id: by_name[name] for party_id, name in names.items() if name in by_name}
        finally:
            await ledger.close()
    # 所有者 2026-08-21 原话：“应该显示结算数量冲突、单价冲突”，而不是只显示笼统的未匹配。  其次0.13确实是误差 可以单独保留，但是匹配时应该忽略”。
    return [compare_statement_sheet(statement, indexes=indexes, spec_key=policy.statement_spec_key,
        amount_tolerance=tolerances.get(party_ids.get(normalize_identity(statement["customer"])), default_tolerance),
        record_amount_tail=True, date_tolerance_days=policy.statement_date_tolerance_days(),
        twin_date_tolerance_days=policy.statement_twin_date_tolerance_days()) for statement in statements]

_TOTALS_ROWS_SHOWN = 40


async def _totals_statement_context(sheets, payload, policy):
    """客户按总数对账的对账单：每个货品表上可开票的合计，和我方“按总数对账”截到对账日的剩余未开比；
    差多少、表上是哪几行（运单号、收货日、克数）交值班台，为什么差由读单按最可能的写备注。不改钱账。"""
    from .erpnext_ledger import Ledger

    as_of = date.fromisoformat(payload["business_date"])
    ledger = Ledger.open()
    try:
        ours_by_customer = {customer: await ledger.customer_unbilled(customer, as_of)
                            for customer in sorted({sheet["customer"] for sheet in sheets})}
    finally:
        await ledger.close()
    results, risks = [], []
    for customer, ours in ours_by_customer.items():
        rows = [{**row, "filename": sheet["filename"]} for sheet in sheets
                if sheet["customer"] == customer for row in sheet["rows"]]
        ours_by_product = defaultdict(Decimal)
        for item_name, remaining in ours.items():
            if (product := policy.statement_totals_product(item_name)) is not None:
                ours_by_product[product] += remaining
        products = []
        for product in sorted({row["product"] for row in rows} | set(ours_by_product)):
            listed = [row for row in rows if row["product"] == product]
            billable = sum((Decimal(str(row["quantity_g"])) for row in listed), Decimal(0))
            difference = billable - ours_by_product.get(product, Decimal(0))
            products.append({
                "product": product, "statement_billable": str(billable),
                "our_unbilled": str(ours_by_product.get(product, Decimal(0))), "difference": str(difference),
                "rows": [{key: row.get(key) for key in ("filename", "sheet", "line_index", "waybill_no",
                                                        "receive_date", "quantity_g", "po_number", "receipt_number")} for row in listed[:_TOTALS_ROWS_SHOWN]],
                "rows_omitted": max(0, len(listed) - _TOTALS_ROWS_SHOWN),
            })
        differing = [item for item in products if Decimal(item["difference"]) != 0]
        results.append({"customer": customer, "as_of": as_of.isoformat(), "mode": "totals", "products": products,
                        "matched_count": len(products) - len(differing), "difference_count": len(differing),
                        "summary_difference_count": 0})
        if differing:
            risks.append({"code": "owner_lifecycle_conflict", "field": "notes", "severity": "review",
                "detail": f"{customer}对账单按总数核（截至 {as_of.isoformat()}）：" + "；".join(
                    f"{item['product']} 表上可开 {item['statement_billable']}、我方未开 {item['our_unbilled']}、"
                    f"差 {item['difference']}" for item in differing)
                    + "。差在哪几行见核对结果里表上的行（运单号、收货日、克数），为什么差请按最可能的写备注；不自动改钱账。",
                "source_refs": payload.get("source_refs", []),
                "observed_value": {"customers": [{"customer": customer, "products": [
                    {key: item[key] for key in ("product", "statement_billable", "our_unbilled", "difference")}
                    for item in differing]}]}})
    return results, risks


def compare_reference_statement_sheet(group, sheet, values, indexes, *, layouts, year, datemode, context,
                                      spec_key=normalize_identity, date_tolerance_days=0):
    from backend.modules.trade_core.public import StageRows

    statement = read_statement_sheet(sheet, values, layouts=layouts, year=year, datemode=datemode)
    if statement is None:
        return None
    result = compare_statement_sheet(statement, indexes={**indexes,
        "party_catalog_complete": "business_parties" in indexes.get("reference_modules", {})},
        spec_key=spec_key, date_tolerance_days=date_tolerance_days)
    rows = StageRows("finished_sales", "sales", "reference_sales_order", "reference_sales_missing")
    for fact in result["rows"]:
        target = fact["formal_order_id"] or next(iter(fact["candidate_order_ids"]), None)
        if target is None:
            rows.add_missing(sheet, fact["row"], fact)
        else:
            rows.add(target, sheet=sheet, row_number=fact["row"], matched=fact, differences=fact["differences"])
    for summary in result["summaries"]:
        if summary["status"] == "needs_review":
            rows.add_missing(sheet, summary["row"], {"type": "source_summary_mismatch", **summary})
    return rows.links(str(group["group_id"]), {**context, "stage": rows.stage}), result
