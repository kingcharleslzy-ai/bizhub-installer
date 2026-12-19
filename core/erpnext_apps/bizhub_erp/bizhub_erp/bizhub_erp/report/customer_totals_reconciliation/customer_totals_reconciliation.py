"""客户应收取付款台账，欠税票取有开票约定的销售额与销项税票。"""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _

OPENING_KEY_PREFIX = "bos:sales_opening:unbilled:"
NOTE = "未开税票金额按期初未开票余额、应开票销售和销项税票的价税合计计算。客户欠款取应收台账。"


def execute(filters=None):
    filters = frappe._dict(filters or {})
    company = filters.get("company") or frappe.defaults.get_user_default("Company") or frappe.defaults.get_global_default("company")
    return columns(), balances(company, filters.get("customer"), filters.get("as_of_date")), NOTE


def columns():
    return [
        {"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link", "options": "Customer", "width": 180},
        {"fieldname": "item_code", "label": _("Item"), "fieldtype": "Link", "options": "Item", "width": 160},
        {"fieldname": "item_name", "label": _("Item Name"), "fieldtype": "Data", "width": 140},
        {"fieldname": "stock_uom", "label": _("UOM"), "fieldtype": "Link", "options": "UOM", "width": 70},
        {"fieldname": "opening_date", "label": "期初日", "fieldtype": "Date", "width": 100},
        {"fieldname": "opening_qty", "label": "期初未开票", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "shipped_qty", "label": "出货", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "returned_qty", "label": "退回", "fieldtype": "Float", "precision": 3, "width": 100},
        {"fieldname": "invoiced_qty", "label": "已开票", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "deducted_qty", "label": "商业扣重", "fieldtype": "Float", "precision": 3, "width": 115},
        {"fieldname": "remaining_qty", "label": "剩余未开票", "fieldtype": "Float", "precision": 3, "width": 120},
        {"fieldname": "rate", "label": "含税单价", "fieldtype": "Float", "precision": 6, "width": 100},
        {"fieldname": "remaining_amount", "label": "剩余未开票金额", "fieldtype": "Currency", "width": 140},
        {"fieldname": "detail_note", "label": "票面明细", "fieldtype": "Data", "width": 180},
        {"fieldname": "receivable", "label": "应收余额", "fieldtype": "Currency", "width": 140},
    ]


def opening_order_lines(company, customer=None, as_of_date=None):
    """读取截至日已生效的期初未开票订单行。"""
    params = {"company": company, "customer": customer, "opening": OPENING_KEY_PREFIX + "%", "as_of_date": as_of_date}
    only = " and so.customer = %(customer)s" if customer else ""
    through = (lambda field: f" and {field} <= %(as_of_date)s") if as_of_date else (lambda field: "")
    return frappe.db.sql(f"""
        select so.customer, soi.item_code, so.transaction_date as date, soi.stock_qty as qty,
               so.status as order_status,
               soi.base_net_amount as amount, so.base_grand_total as grand, so.base_net_total as net,
               soi.idx as line_no, so.name as price_document, soi.name as price_line
        from `tabSales Order` so
        join `tabSales Order Item` soi on soi.parent = so.name and soi.parenttype = 'Sales Order'
        where so.docstatus = 1 and so.company = %(company)s and so.bizhub_source_key like %(opening)s{only}
              {through('so.transaction_date')}
    """, params, as_dict=True)


def opening_qty(row):
    return float(row["qty"] or 0)


def balances(company, customer=None, as_of_date=None):
    opening_config = (frappe.conf.get("bizhub_profile_pack") or {}).get("salesMonthlyReconciliation") or {}
    book_start = (opening_config.get("unbilled_opening") or {}).get("date") or "1000-01-01"
    params = {"company": company, "start": book_start, "end": as_of_date or "9999-12-31", "customer": customer}
    customer_filter = " and s.customer = %(customer)s" if customer else ""
    party_filter = " and v.party = %(customer)s" if customer else ""
    sale_scope = f"""s.docstatus=1 and s.company=%(company)s and s.is_opening='No'
        and s.posting_date between %(start)s and %(end)s and not coalesce(s.bizhub_no_vat_invoice,0)
        and not exists (select 1 from `tabSales Invoice` original where original.name=s.return_against
                        and original.bizhub_no_vat_invoice=1){customer_filter}"""
    vat_scope = f"""v.docstatus=1 and v.company=%(company)s and v.direction='销项'
        and coalesce(v.invoice_status,'')!='已作废' and coalesce(v.party,'')!=''
        and v.posting_date between %(start)s and %(end)s{party_filter}"""
    totals = defaultdict(Decimal)
    details = defaultdict(lambda: defaultdict(Decimal))
    for row in opening_order_lines(company, customer, as_of_date):
        qty = Decimal(str(opening_qty(row)))
        raw_qty = Decimal(str(row.qty or 0))
        amount = (Decimal(str(row.amount)) * Decimal(str(row.grand)) / Decimal(str(row.net))
                  * qty / raw_qty) if row.net and raw_qty else 0
        totals[row.customer] += Decimal(str(amount))
        detail = details[row.customer, row.item_code]
        detail["opening_qty"] += qty
        detail["remaining_amount"] += Decimal(str(amount))
    # 现金收款核销（同一单部分开税票、部分现结时，现结金额不计入待开票）及跨起算日税票分配口径对齐：
    # 1) 期内应开票销售单上的已提交现金收款核销额不需再开税票；
    # 2) 销项税票的 allocated_before_cutover（起算日前无销售单的老出货）和分给起算日前/期初销售单的分配额，
    #    因对应销售单未纳入 sale_scope，不应从期内应开票销售额里倒扣（无逐单分配的月结税票仍全额抵扣期初与期内销售）。
    for party, amount in frappe.db.sql(f"""
        select s.customer, sum(s.base_grand_total) from `tabSales Invoice` s where {sale_scope} group by s.customer
        union all
        select s.customer, -sum(r.allocated_amount * coalesce(nullif(r.exchange_rate, 0), 1))
        from `tabPayment Entry Reference` r
        join `tabPayment Entry` pe on pe.name = r.parent and r.parenttype = 'Payment Entry' and r.parentfield = 'references'
        join `tabSales Invoice` s on s.name = r.reference_name
        where r.reference_doctype = 'Sales Invoice' and pe.docstatus = 1 and pe.company = %(company)s
          and pe.payment_type = 'Receive' and pe.posting_date <= %(end)s
          and (lower(trim(coalesce(pe.mode_of_payment, ''))) in ('现金', 'cash')
               or (coalesce(trim(pe.mode_of_payment), '') = '' and pe.paid_to_account_type = 'Cash'))
          and {sale_scope}
        group by s.customer
        union all
        select v.party, -sum(v.grand_total - coalesce(v.allocated_before_cutover, 0))
        from `tabVAT Invoice` v where {vat_scope} group by v.party
        union all
        select v.party, sum(a.allocated_amount)
        from `tabVAT Invoice` v
        join `tabVAT Invoice Allocation` a on a.parent = v.name and a.parenttype = 'VAT Invoice' and a.parentfield = 'allocations'
        join `tabSales Invoice` s on s.name = a.reference_name
        where {vat_scope} and a.reference_doctype = 'Sales Invoice' and s.docstatus = 1
          and (s.is_opening = 'Yes' or s.posting_date < %(start)s)
        group by v.party
    """, params):
        totals[party] += Decimal(str(amount))
    missing = set(frappe.db.sql(f"""
        select distinct v.party from `tabVAT Invoice` v where {vat_scope}
          and not exists (select 1 from `tabVAT Invoice Face Line` f where f.parent=v.name)
    """, params, pluck=True))
    items = {}
    for party, code, name, unit, qty, amount, returned, physical in frappe.db.sql(f"""
        select s.customer,i.item_code,it.item_name,it.stock_uom,sum(i.stock_qty),
               sum(case when s.base_net_total!=0 then i.base_net_amount*s.base_grand_total/s.base_net_total else 0 end),
               s.is_return, coalesce(d.is_return,0) or s.update_stock
        from `tabSales Invoice` s join `tabSales Invoice Item` i on i.parent=s.name
        join tabItem it on it.name=i.item_code left join `tabDelivery Note` d on d.name=i.delivery_note
        where {sale_scope} group by s.customer,i.item_code,it.item_name,it.stock_uom,s.is_return,
          coalesce(d.is_return,0) or s.update_stock
    """, params):
        items[code] = name, unit
        detail = details[party, code]
        field = "shipped_qty" if not returned else ("returned_qty" if physical else "deducted_qty")
        detail[field] += Decimal(str(-qty if returned else qty))
        detail["remaining_amount"] += Decimal(str(amount))
    for party, code, name, unit, qty, amount in frappe.db.sql(f"""
        select v.party,f.item_code,it.item_name,it.stock_uom,sum(f.weight_g),
               sum(coalesce(f.line_net_amount,0)+coalesce(f.line_tax_amount,0))
        from `tabVAT Invoice` v join `tabVAT Invoice Face Line` f on f.parent=v.name
        join tabItem it on it.name=f.item_code where {vat_scope} group by v.party,f.item_code,it.item_name,it.stock_uom
    """, params):
        items[code] = name, unit
        details[party, code]["invoiced_qty"] += Decimal(str(qty))
        details[party, code]["remaining_amount"] -= Decimal(str(amount))
    ar = dict(frappe.db.sql(f"""
        select v.party,sum(v.amount) from `tabPayment Ledger Entry` v where v.delinked=0
          and v.company=%(company)s and v.party_type='Customer' and v.account_type='Receivable'
          and v.posting_date<=%(end)s{party_filter} group by v.party
    """, params))
    by_customer = defaultdict(list)
    for (party, code), d in sorted(details.items()):
        if party in missing:
            continue
        name, unit = items.get(code) or frappe.db.get_value("Item", code, ["item_name","stock_uom"])
        remaining = d["opening_qty"] + d["shipped_qty"] - d["returned_qty"] - d["deducted_qty"] - d["invoiced_qty"]
        amount = round(d["remaining_amount"], 2)
        if remaining or amount:
            by_customer[party].append({"customer": party, "item_code": code, "item_name": name, "stock_uom": unit,
                                       **d, "remaining_qty": remaining, "remaining_amount": amount, "indent": 1})
    rows = []
    for party in sorted(set(ar) | set(totals) | set(by_customer)):
        note = "缺票面货品明细，仅按总额核对" if party in missing else ""
        rows.append({"customer": party, "receivable": ar.get(party, 0), "remaining_amount": round(totals[party], 2),
                     "detail_note": note, "indent": 0})
        rows.extend(by_customer[party])
    return rows
