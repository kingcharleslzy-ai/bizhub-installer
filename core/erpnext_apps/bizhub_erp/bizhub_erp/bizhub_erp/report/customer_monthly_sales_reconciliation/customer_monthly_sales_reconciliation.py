"""Monthly weight reconciliation against the customer's submitted ERPNext documents."""

from collections import defaultdict
from decimal import Decimal

import frappe
import json

from bizhub_erp.return_claims import customer_cases

from bizhub_erp.bizhub_erp.report.customer_totals_reconciliation.customer_totals_reconciliation import (
    opening_order_lines, opening_qty,
)

GRAM_UNITS = {"Gram", "g", "克"}
NOTE = "实物发货按发货日，退货及扣重可追溯原发货。已开税票按票面日期、品种、克重和价税合计。"
# 期初以后才发生、却归到期初以前的变化（开期初的货、退期初的货、扣期初的货）抵进期初底数。
CHANGE_SIGN = {"shipped_g": 1, "rejected_g": -1, "invoiced_g": -1}
RETURN_MEASUREMENTS = (
    ("reported_g", "claimed_weight_g", "claimed_weight_g"),
    ("received_g", "actual_weight_g", "actual_received_weight_g"),
)


def _lines(doctype, date_field, filters, head_fields=(), line_fields=()):
    fields = ["name", f"{date_field} as date", *head_fields]
    fields.extend(f"items.{field}" for field in ("item_code", "stock_qty", "stock_uom", *line_fields))
    fields.append("items.name as line")
    if doctype == "Sales Order":
        fields.append("items.delivery_date as line_date")
    return frappe.qb.get_query(doctype, filters=filters, fields=fields, ignore_permissions=False).run(as_dict=True)


def _amount(value):
    return Decimal(str(value or 0))


def _review_weights(case, originals, posted, products):
    items = case.get("items") or []
    linked = []
    for item in items:
        key = (item.get("original_delivery"), item.get("original_delivery_item"))
        origin = originals.get(key)
        if origin and origin["date"] and origin["stock_uom"] in GRAM_UNITS and origin["item_code"] in products:
            sources = posted.get(key, ())
            linked.append((item, origin, item.get("source_key") in sources or None in sources or any(name in sources for name in item.get("receipts", ()))))

    buckets = {(str(origin["date"])[:7], products[origin["item_code"]]) for _, origin, _ in linked}
    for kind, field, total_field in RETURN_MEASUREMENTS:
        # A case total is usable once if all pieces belong to the same month and product.
        # A mixed posted/unposted receipt cannot use the whole case total.
        eligible = [(item, origin) for item, origin, booked in linked if kind == "reported_g" or not booked]
        measured = [(item, origin) for item, origin in eligible if item.get(field) not in (None, "")]
        if measured:
            for item, origin in measured:
                yield kind, item["name"], origin, _amount(item[field])
        elif len(buckets) == 1 and len(eligible) == len(items) and case.get(total_field) not in (None, ""):
            yield kind, "", eligible[0][1], _amount(case[total_field])


def _opening_base(openings, products):
    """同一货品码取最晚期初日，当天的全部期初行相加。"""
    by_item = {}
    for row in sorted(openings, key=lambda row: str(row["date"])):
        code, day = row["item_code"], str(row["date"])[:10]
        if code not in products:
            continue
        if by_item.get(code, (None, 0))[0] != day:
            by_item[code] = (day, Decimal(0))
        by_item[code] = (day, by_item[code][1] + Decimal(str(opening_qty(row))))
    return by_item


def build(orders, deliveries, invoices, products, reviews=(), openings=(), *, as_of_date=None, vat_lines=()):
    """Orders and physical movements retain their source dates. VAT uses the date on the tax invoice."""
    base = _opening_base(openings, products)
    opening_by_month = defaultdict(Decimal)
    for code, (day, qty) in base.items():
        opening_by_month[day[:7], products[code]] += qty
    buckets = defaultdict(lambda: {"planned_g": Decimal(0), "shipped_g": Decimal(0),
                                   "rejected_g": Decimal(0), "invoiced_g": Decimal(0),
                                   "reported_g": None, "received_g": None,
                                   "invoice_amount": Decimal(0), "documents": []})
    no_vat = {line["name"] for line in invoices if line.get("bizhub_no_vat_invoice")}
    gifted = {(line["delivery_note"], line["dn_detail"]) for line in invoices
              if line["name"] in no_vat and line["delivery_note"]}
    gifted.update((line["name"], line["line"]) for line in deliveries
                  if line.get("against_sales_invoice") in no_vat)
    invoices = [line for line in invoices if line["name"] not in no_vat
                and not (line["is_return"] and line.get("return_against") in no_vat)]
    deliveries = [line for line in deliveries
                  if ((line["return_against"], line["dn_detail"]) if line["is_return"]
                      else (line["name"], line["line"])) not in gifted]
    originals = {(line["name"], line["line"]): line for line in deliveries if not line["is_return"]}
    posted = defaultdict(set)

    def add(line, day, kind, doctype, grams, amount=0, note="", happened=None):
        code = line["item_code"]
        product = products.get(code)
        if product is None or not day or line["stock_uom"] not in GRAM_UNITS:
            return
        if code in base and str(day)[:10] <= (opening_day := base[code][0]):
            # 归到期初那天以前的：当时的已经算在期初里，期初以后才发生的抵期初底数。
            if str(happened or day)[:10] > opening_day and kind in CHANGE_SIGN:
                opening_by_month[opening_day[:7], product] += CHANGE_SIGN[kind] * grams
            return
        bucket = buckets[(str(day)[:7], product)]
        bucket[kind] = _amount(bucket[kind]) + grams
        bucket["invoice_amount"] += amount
        bucket["documents"].append({
            "doctype": doctype,
            "name": line["name"], "line": line["line"], "metric": kind, "weight_g": float(grams),
            "note": note,
        })

    for line in orders:
        add(line, line["line_date"] or line["date"], "planned_g", "Sales Order", _amount(line["stock_qty"]))
    for line in deliveries:
        qty = _amount(line["stock_qty"])
        if line["is_return"]:
            key = (line["return_against"], line["dn_detail"])
            origin = originals.get(key)
            if origin and origin["item_code"] == line["item_code"]:
                add(line, origin["date"], "rejected_g", "Delivery Note", abs(qty), note="实物退回", happened=line["date"])
                add(line, origin["date"], "received_g", "Delivery Note", abs(qty), note="实物退回", happened=line["date"])
                if qty < 0 and line["stock_uom"] in GRAM_UNITS:
                    posted[key].update((line.get("bizhub_line_key") or None, line["name"]))
            continue
        add(line, line["date"], "shipped_g", "Delivery Note", qty)
    for case in reviews:
        note = " · ".join(filter(None, (case["case_no"], case.get("po_number"))))
        for kind, item_name, origin, grams in _review_weights(case, originals, posted, products):
            add({**origin, "name": case["name"], "line": item_name}, origin["date"], kind, "ToDo", grams, note=note)
    sale_lines = {line["line"]: line for line in invoices if not line["is_return"]}
    physical_returns = {line["name"] for line in deliveries if line["is_return"]}
    for line in invoices:
        if not line["is_return"]:
            if line["update_stock"] and not line["delivery_note"]:
                add(line, line["date"], "shipped_g", "Sales Invoice", _amount(line["stock_qty"]))
            continue
        if line["delivery_note"] in physical_returns:
            continue
        original = sale_lines.get(line.get("sales_invoice_item"))
        origin = originals.get((original["delivery_note"], original["dn_detail"])) if original else None
        day = (origin or original or line)["date"]
        qty = abs(_amount(line["stock_qty"]))
        add(line, day, "rejected_g", "Sales Invoice", qty,
            note="实物退回" if line["update_stock"] else "商业扣重", happened=line["date"])
        if line["update_stock"]:
            add(line, day, "received_g", "Sales Invoice", qty, note="实物退回", happened=line["date"])
    for line in vat_lines:
        add(line, line["date"], "invoiced_g", "VAT Invoice", _amount(line["weight_g"]),
            _amount(line["line_net_amount"]) + _amount(line["line_tax_amount"]))
    for key in opening_by_month:
        buckets[key]
    carry = defaultdict(Decimal)
    rows = []
    for (month, product), bucket in sorted(buckets.items()):
        change = bucket["shipped_g"] - bucket["rejected_g"] - bucket["invoiced_g"]
        opening = opening_by_month.get((month, product), carry[product])
        carry[product] = opening + change
        rows.append({"month": month, "product": product, **bucket, "unbilled_g": change,
                     "opening_g": opening, "closing_g": carry[product],
                     "remark": ""})
    return rows[::-1]


def execute(filters=None):
    filters = filters or {}
    profile = (frappe.conf.get("bizhub_profile_pack") or {}).get("salesMonthlyReconciliation") or {}
    customer = filters.get("customer")
    columns = [
        {"fieldname": field, "label": label, "fieldtype": kind, "width": 110}
        for field, label, kind in (
            ("month", "月份", "Data"), ("product", "品种", "Data"), ("planned_g", "计划克重", "Float"),
            ("shipped_g", "出货克重", "Float"), ("rejected_g", "已入账拒收克重", "Float"),
            ("reported_g", "退货申报克重", "Float"), ("received_g", "退货复称克重", "Float"),
            ("invoiced_g", "税票克重", "Float"), ("invoice_amount", "税票金额", "Currency"),
            ("opening_g", "期初未开票克重", "Float"), ("unbilled_g", "本月未开票克重", "Float"),
            ("closing_g", "累计未开票克重", "Float"), ("remark", "说明", "Data"),
        )
    ]
    if not customer or customer != profile.get("customer"):
        return columns, [], NOTE
    customer_doc = frappe.get_doc("Customer", customer)
    customer_doc.check_permission("read")
    company = filters.get("company") or frappe.defaults.get_user_default("Company")
    if not company:
        return columns, [], NOTE
    products = {
        code: label
        for label, codes in (profile.get("products") or {}).items()
        for code in codes
    }
    if not products:
        return columns, [], NOTE
    common = {"company": company, "customer": customer, "docstatus": 1, "items.item_code": ["in", list(products)]}
    as_of_date = filters.get("as_of_date")
    order_filters = {**common, "skip_delivery_note": 0}
    if as_of_date:
        order_filters["transaction_date"] = ["<=", as_of_date]
        common["posting_date"] = ["<=", as_of_date]
    orders = _lines("Sales Order", "delivery_date", order_filters)
    deliveries = _lines("Delivery Note", "posting_date", common,
                        ("is_return", "return_against"), ("dn_detail", "against_sales_invoice", "bizhub_line_key"))
    invoices = _lines("Sales Invoice", "posting_date", {**common, "is_opening": "No"}, ("update_stock", "is_return", "return_against",
                                                     "bizhub_no_vat_invoice", "base_grand_total", "base_net_total"),
                     ("base_net_amount", "delivery_note", "dn_detail", "so_detail", "sales_invoice_item"))
    year = str(filters.get("year") or "")
    reviews = customer_cases(company, json.dumps([customer])) if deliveries else []
    openings = opening_order_lines(company, customer, as_of_date)
    vat_filters = {"company": company, "party": customer, "direction": "销项", "docstatus": 1,
                   "invoice_status": ["!=", "已作废"], "face_lines.item_code": ["in", list(products)]}
    if as_of_date:
        vat_filters["posting_date"] = ["<=", as_of_date]
    vat_lines = frappe.qb.get_query("VAT Invoice", filters=vat_filters, fields=[
        "name", "posting_date as date", "face_lines.name as line", "face_lines.item_code",
        "face_lines.weight_g", "face_lines.line_net_amount", "face_lines.line_tax_amount",
    ], ignore_permissions=False).run(as_dict=True)
    for line in vat_lines:
        line["stock_uom"] = "克"
    rows = build(orders, deliveries, invoices, products, reviews, openings, as_of_date=as_of_date, vat_lines=vat_lines)
    return columns, [row for row in rows if (not year or row["month"].startswith(f"{year}-"))
                     and (not as_of_date or row["month"] <= str(as_of_date)[:7])], NOTE
