"""This module's management view catalog entries (build-time source data only).

The pages this module owns, as the command palette / director may open them, in
customer-neutral wording. The generator collects every enabled module's entries; an
enterprise layer only adds its own views and overrides wording field by field
(``scripts/architecture/view_catalog.py:merge_view_catalog_entries``); see
``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import (
    list_source as _list, report_source as _report, source_param as _sparam,
    view_nav as _nav, view_param as _param, view_entry as _view,
)

# 页面取数合同（所有者 12-12，#4271）：供应商主页的数从哪来。页面（frontend/src/erpnext/supplierHome.ts）和
# 总管（read_view_data）照这份登记取数，单据、栏位、筛选不再各写一份。
_SUPPLIER = _sparam("supplier", "string", "供应商（档案里的供应商名）", required=True)
_YEAR = _sparam("year", "int", "年份", default="$this_year")
_YEAR_RANGE = ["between", ["$param.year-01-01", "$param.year-12-31"]]
_SUBMITTED = {"docstatus": 1, "company": "$company"}
_SUPPLIER_INVOICES = {**_SUBMITTED, "supplier": "$param.supplier", "posting_date": _YEAR_RANGE}
_SUPPLIER_PAYMENTS = {**_SUBMITTED, "payment_type": "Pay", "party_type": "Supplier", "party": "$param.supplier",
                      "posting_date": _YEAR_RANGE}
_SUPPLIER_VATS = {**_SUBMITTED, "direction": "进项", "party": "$param.supplier", "posting_date": _YEAR_RANGE}
_SUPPLIER_UNPAID = {**_SUBMITTED, "supplier": "$param.supplier", "outstanding_amount": [">", 0]}
_PURCHASE_FIELDS = ("name", "posting_date", "bill_no", "grand_total", "outstanding_amount", "per_received", "is_return",
                    "payer_entity", {"items": ["item_name", "qty", "uom", "rate", "amount"]})


def _totals(column: str) -> tuple[dict[str, str], ...]:
    return ({"COUNT": "name", "as": "n"}, {"SUM": column, "as": "total"})


_ACTIVE_SINCE = _sparam("since", "date", "最近往来从哪天算起（页面传两年前的今天）", required=True)
_RECENT_SUPPLIER = {"docstatus": 1, "company": "$company", "posting_date": ["between", ["$param.since", "$today"]]}
_SUPPLIER_SOURCES = (
    _list("invoices", "这家供应商某年的采购应付单（含货品明细）", "Purchase Invoice", fields=_PURCHASE_FIELDS,
          filters=_SUPPLIER_INVOICES, order_by="posting_date desc, name desc", limit=200, params=(_SUPPLIER, _YEAR)),
    _list("unbilled_orders", "这家供应商某年还没开应付单的采购订单", "Purchase Order",
          fields=("name", "transaction_date", "per_received", {"items": ["item_name", "qty", "uom"]}),
          filters={**_SUBMITTED, "supplier": "$param.supplier", "per_billed": 0, "transaction_date": _YEAR_RANGE},
          order_by="transaction_date desc, name desc", limit=200, params=(_SUPPLIER, _YEAR)),
    _list("payments", "某年付给这家供应商的付款单（含没挂完的金额）", "Payment Entry",
          fields=("name", "posting_date", "paid_amount", "unallocated_amount", "mode_of_payment"),
          filters=_SUPPLIER_PAYMENTS, order_by="posting_date desc, name desc", limit=200, params=(_SUPPLIER, _YEAR)),
    _list("vats", "某年从这家供应商取得的进项发票", "VAT Invoice",
          fields=("name", "posting_date", "grand_total", "allocated_total", "unallocated_amount"),
          filters=_SUPPLIER_VATS, order_by="posting_date desc, name desc", limit=200, params=(_SUPPLIER, _YEAR)),
    _list("invoice_totals", "年度采购合计：采购应付单张数和金额", "Purchase Invoice", fields=_totals("grand_total"),
          filters=_SUPPLIER_INVOICES, limit=1, params=(_SUPPLIER, _YEAR)),
    _list("payment_totals", "年度付款合计：付款笔数和金额", "Payment Entry", fields=_totals("paid_amount"),
          filters=_SUPPLIER_PAYMENTS, limit=1, params=(_SUPPLIER, _YEAR)),
    _list("vat_totals", "年度进项发票合计：张数和金额", "VAT Invoice", fields=_totals("grand_total"),
          filters=_SUPPLIER_VATS, limit=1, params=(_SUPPLIER, _YEAR)),
    _list("unpaid_totals", "未付金额：还没付清的采购应付单张数和未付合计", "Purchase Invoice",
          fields=_totals("outstanding_amount"), filters=_SUPPLIER_UNPAID, limit=1, params=(_SUPPLIER,)),
    _list("unpaid_bills", "还没付清的采购应付单明细", "Purchase Invoice", fields=_PURCHASE_FIELDS,
          filters=_SUPPLIER_UNPAID, order_by="posting_date desc, name desc", limit=100, params=(_SUPPLIER,)),
    _report("payables", "应付余额和未分配付款（账本自带的应付账款汇总，截至今天）", "Accounts Payable Summary",
            filters={"company": "$company", "report_date": "$today", "party_type": "Supplier", "party": ["$param.supplier"],
                     "ageing_based_on": "Posting Date", "range": "180"}, params=(_SUPPLIER,)),
    # 供应商名单（#4271 销售批下半，和客户名单同一套）：供应商档案、我方开票主体（从名单里剔掉）、近两年按供应商的最近
    # 采购和入库、按供应商的付款和进项发票（最近一笔和没挂完的金额，不限年份）、全部供应商的应付汇总。一家“活跃”＝没停用，
    # 且欠款、预付、没挂完的付款或发票、近两年往来里有一项不为零，这是对这几条来源的简单组合，不另取数。
    _list("suppliers", "供应商档案（不含内部供应商；停用标记填 0 只看在用的，不填含停用）", "Supplier",
          fields=("name", "supplier_name", "disabled"), filters={"is_internal_supplier": 0, "disabled": "$param.disabled"},
          order_by="supplier_name asc, name asc", limit=2000,
          params=(_sparam("disabled", "int", "停用标记（0 只看在用的，不填含停用）"),)),
    _list("own_entities", "我方开票主体（名单里剔掉这些和本公司）", "Payer Entity", fields=("name",),
          order_by="name asc", limit=1000),
    _list("recent_purchases", "近两年每家供应商最近一张采购应付单的日期", "Purchase Invoice",
          fields=("supplier", {"MAX": "posting_date", "as": "last"}), filters=_RECENT_SUPPLIER,
          group_by="supplier", order_by="supplier asc", limit=2000, params=(_ACTIVE_SINCE,)),
    _list("recent_receipts", "近两年每家供应商最近一张入库单的日期", "Purchase Receipt",
          fields=("supplier", {"MAX": "posting_date", "as": "last"}), filters=_RECENT_SUPPLIER,
          group_by="supplier", order_by="supplier asc", limit=2000, params=(_ACTIVE_SINCE,)),
    _list("party_payments", "每家供应商最近一笔付款的日期和没挂完的金额（截至今天，不限年份）", "Payment Entry",
          fields=("party", {"MAX": "posting_date", "as": "last"}, {"SUM": "unallocated_amount", "as": "unallocated"}),
          filters={**_SUBMITTED, "posting_date": ["<=", "$today"], "party_type": "Supplier"},
          group_by="party", order_by="party asc", limit=2000),
    _list("party_vats", "每家供应商最近一张进项发票的日期和没挂完的金额（截至今天，不限年份）", "VAT Invoice",
          fields=("party", {"MAX": "posting_date", "as": "last"}, {"SUM": "unallocated_amount", "as": "unallocated"}),
          filters={**_SUBMITTED, "posting_date": ["<=", "$today"], "direction": "进项"},
          group_by="party", order_by="party asc", limit=2000),
    _report("payables_all", "全部供应商的应付余额和预付（账本自带的应付账款汇总，截至今天）", "Accounts Payable Summary",
            filters={"company": "$company", "report_date": "$today", "party_type": "Supplier",
                     "ageing_based_on": "Posting Date", "range": "180"}),
)

# 采购流水（procurement.overview）和取得发票（procurement.invoices）的数从哪来（#4271 采购批）：页面
# （frontend/src/erpnext/procurement.ts、write/nativeDocOps.ts 的进项税票台账）按这份登记读，总管照同一份取数。
# 单据、栏位、筛选、排序、条数照页面原来的读法原样登记，没改口径；供应商不填就是全部供应商（筛选整项不传）。
_ANY_SUPPLIER = _sparam("supplier", "string", "供应商（档案里的供应商名，不填就是全部）")
_ITEM_FIELDS = ["name", "item_name", "item_group", "qty", "uom", "rate", "amount", "cost_center"]
_PURCHASE_HEAD = ("name", "supplier", "supplier_name", "company", "per_received", "status", "grand_total")
_LEDGER_PURCHASE_FIELDS = (*_PURCHASE_HEAD, "posting_date", "bill_no", "bill_date", "remarks", "is_return", "return_against",
                           "payer_entity", "outstanding_amount", "bizhub_invoice_expectation",
                           "bizhub_invoice_expectation_reason", {"items": _ITEM_FIELDS})
_ALLOCATIONS = ["reference_name", "reference_doctype", "allocated_amount"]
_LEDGER_PAYMENT_FIELDS = ("name", "company", "posting_date", "payment_type", "party", "party_name", "paid_amount",
                          "unallocated_amount", "remarks", "mode_of_payment", "paid_from_account_type", "reference_no",
                          {"references": _ALLOCATIONS})
_YEAR_INVOICES = {"docstatus": 1, "company": "$company", "posting_date": _YEAR_RANGE, "supplier": "$param.supplier"}
_YEAR_ORDERS = {"docstatus": 1, "company": "$company", "transaction_date": _YEAR_RANGE, "supplier": "$param.supplier",
                "per_billed": 0}
_YEAR_PAYMENTS = {"docstatus": 1, "payment_type": "Pay", "party_type": "Supplier", "company": "$company",
                  "posting_date": _YEAR_RANGE, "party": "$param.supplier"}
_ALL_PAYMENTS = {"docstatus": 1, "payment_type": "Pay", "party_type": "Supplier", "company": "$company"}
_OPEN_INVOICES = {"docstatus": 1, "company": "$company", "supplier": "$param.supplier", "outstanding_amount": ["!=", 0]}
_FROM = _sparam("from_date", "date", "起始日期（含）", required=True)
_TO = _sparam("to_date", "date", "截止日期（含）", required=True)
_LEDGER_PAGE = (_ANY_SUPPLIER, _YEAR)

_OVERVIEW_SOURCES = (
    _list("invoices", "某年的采购应付单（含货品明细），可限一家供应商", "Purchase Invoice", fields=_LEDGER_PURCHASE_FIELDS,
          filters=_YEAR_INVOICES, order_by="posting_date desc, name desc", limit=2000, params=_LEDGER_PAGE),
    _list("unbilled_orders", "某年还没开应付单的采购订单，可限一家供应商", "Purchase Order",
          fields=(*_PURCHASE_HEAD, "transaction_date", "schedule_date", "remarks", {"items": _ITEM_FIELDS}),
          filters=_YEAR_ORDERS, order_by="transaction_date desc, name desc", limit=2000, params=_LEDGER_PAGE),
    _list("payments", "某年付给供应商的付款单（含挂到哪些应付单），可限一家供应商", "Payment Entry",
          fields=_LEDGER_PAYMENT_FIELDS, filters=_YEAR_PAYMENTS, order_by="posting_date desc, name desc", limit=2000,
          params=_LEDGER_PAGE),
    _list("vat_links", "进项发票挂到哪些应付单（不分年份，页面用来标哪笔采购还没收到发票）", "VAT Invoice",
          fields=("name", "invoice_status", {"allocations": _ALLOCATIONS}),
          filters={"docstatus": 1, "direction": "进项", "company": "$company", "party": "$param.supplier"},
          order_by="posting_date desc, name desc", limit=2000, params=(_ANY_SUPPLIER,)),
    _list("invoice_totals", "年度采购合计：采购应付单张数、金额、未付", "Purchase Invoice",
          fields=({"COUNT": "name", "as": "n"}, {"SUM": "grand_total", "as": "total"},
                  {"SUM": "outstanding_amount", "as": "outstanding"}),
          filters=_YEAR_INVOICES, limit=1, params=_LEDGER_PAGE),
    _list("unbilled_order_totals", "年度没开应付单的采购订单张数和金额", "Purchase Order", fields=_totals("grand_total"),
          filters=_YEAR_ORDERS, limit=1, params=_LEDGER_PAGE),
    _list("payment_totals", "年度付款合计：笔数、金额、没挂完的金额", "Payment Entry",
          fields=(*_totals("paid_amount"), {"SUM": "unallocated_amount", "as": "unallocated"}),
          filters=_YEAR_PAYMENTS, limit=1, params=_LEDGER_PAGE),
    _list("period_totals", "一段日期内的采购应付单张数和金额（页面上的“本月采购”传当月一号到今天）", "Purchase Invoice",
          fields=_totals("grand_total"),
          filters={"docstatus": 1, "company": "$company", "supplier": "$param.supplier",
                   "posting_date": ["between", ["$param.from_date", "$param.to_date"]]},
          limit=1, params=(_ANY_SUPPLIER, _FROM, _TO)),
    _list("unpaid_totals", "未付合计：现在所有还欠着的采购应付单张数和金额（不分年份）", "Purchase Invoice",
          fields=_totals("outstanding_amount"), filters=_OPEN_INVOICES, limit=1, params=(_ANY_SUPPLIER,)),
    # 下面四条是“按付款渠道筛”（银行流水、发票）时页面读的挂接关系。
    _list("channel_payments", "按渠道筛时读的付款单挂接（全部年份）", "Payment Entry",
          fields=("name", "payment_type", "mode_of_payment", "paid_from_account_type", {"references": _ALLOCATIONS}),
          filters=_ALL_PAYMENTS, order_by="posting_date desc, name desc", limit=500),
    _list("channel_journal_links", "按渠道筛时读的记账凭证冲应付单", "Payment Ledger Entry",
          fields=("name", "against_voucher_no"),
          filters={"delinked": 0, "voucher_type": "Journal Entry", "against_voucher_type": "Purchase Invoice",
                   "company": "$company"},
          order_by="name asc", limit=500),
    _list("channel_unpaid", "按渠道筛时读的还没付清的采购应付单", "Purchase Invoice",
          fields=("name", "posting_date", "grand_total", "outstanding_amount", "is_return", "return_against"),
          filters=_OPEN_INVOICES, order_by="posting_date desc, name desc", limit=500, params=(_ANY_SUPPLIER,)),
    _list("channel_vats", "按渠道筛时读的进项发票挂接（全部年份）", "VAT Invoice",
          fields=("name", "invoice_status", {"allocations": _ALLOCATIONS}),
          filters={"docstatus": 1, "direction": "进项", "company": "$company"},
          order_by="posting_date desc, name desc", limit=500),
)

# 取得发票页：进项税票按年读全（不带公司筛选是现状：税票上的公司是开票主体，照原样登记，没顺手加）。
_YEAR_VATS = {"docstatus": 1, "direction": "进项", "posting_date": _YEAR_RANGE}
_INVOICE_SOURCES = (
    _list("vat_ledger", "某年取得的进项发票（含挂接和票面品名）", "VAT Invoice",
          fields=("name", "company", "posting_date", "invoice_no", "payer_entity", "party", "party_name", "party_tax_id",
                  "invoice_status", "invoice_type", "is_return", "return_against", "grand_total", "net_total",
                  "tax_amount", "allocated_total", "allocated_before_cutover", "unallocated_amount",
                  "bizhub_business_classification",
                  {"allocations": ["reference_doctype", "reference_name", "allocated_amount"]},
                  {"face_lines": ["printed_item_name"]}),
          filters=_YEAR_VATS, order_by="posting_date desc, name desc", limit=2000, params=(_YEAR,)),
    _list("vat_totals", "年度取得进项发票张数和金额", "VAT Invoice", fields=_totals("grand_total"),
          filters=_YEAR_VATS, limit=1, params=(_YEAR,)),
    _list("vat_open_totals", "年度还没挂完的进项发票张数和没挂的金额", "VAT Invoice", fields=_totals("unallocated_amount"),
          filters={**_YEAR_VATS, "unallocated_amount": ["!=", 0]}, limit=1, params=(_YEAR,)),
)

VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 业务 · 采购流水（桌面版重做，直读 ERPNext 采购订单、应付单、收货、付款）：按年份与类别看每一笔采购，按月分组；
    # 付款并在同一页（section=payments）；旧 /procurement/history 地址带着年份转到这里。
    _view("procurement.overview", "采购流水", ("采购", "采购首页", "采购概览", "procurement overview", "采购台账", "本年采购记录",
                                           "采购历史", "历史采购", "往年采购记录", "procurement history"),
          "采购流水账：按年份与类别看每一笔采购，按月分组，可按车间筛；提示没收到发票的笔数（开不了票的不算），可搜品名、供应商、备注；"
          "点一行看详情（收货、付款、发票、原件）；付款单列一个页签。", "procurement",
          params=(_param("section", "enum", values=("payments",), aliases={"采购付款": "payments", "付款挂单": "payments"}),
                  _param("supplier", "string"), _param("year", "int"), _param("month", "month"),
                  _param("q", "string"),
                  _param("status", "enum", values=("unpaid", "missing"), aliases={"未付": "unpaid", "未付款": "unpaid", "待收票": "missing"}),
                  _param("channel", "enum", values=("bank", "vat"), aliases={"银行流水": "bank", "发票": "vat"})),
          nav=_nav("procurement", "采购流水", badge_key="/procurement", landing_rank=0, landing_badge_key="/procurement"),
          sources=_OVERVIEW_SOURCES),
    _view("procurement.supplier", "供应商主页", ("供应商", "供应商详情", "supplier"),
          "一家供应商：资料、款项（付款、没挂完的预付）、应付、历史采购按月、进项发票，可补付款和挂接。", "procurement-supplier",
          params=(_param("supplier", "string"), _param("year", "int")), sources=_SUPPLIER_SOURCES),
    _view("procurement.invoices", "取得发票", ("进项发票", "采购发票", "purchase invoices", "进项票"),
          "本公司取得的供应商进项发票原件，按月分组，可按公司、供应商、挂接状态筛选。", "procurement-invoices",
          nav=_nav("procurement", "发票"), sources=_INVOICE_SOURCES,
          undeclared_query_ok={name: "和采购流水同一个页面组件，这一项只在 /procurement 起作用" for name in ("section", "supplier", "year", "month", "q", "status", "channel")}),
    # 业务 · 采购：采购菜单里的“异常”，进异常和关注工作台、预先筛好采购（所有者 2026-11-23 定）。
    _view("procurement.anomalies", "采购异常", ("采购当前异常", "采购问题", "付款挂不下", "进项发票分不下", "procurement anomalies"),
          "采购当前异常与关注：收付款按先后挂不下、进项发票分不下、单据未结清等，按 ERPNext 原生待办列出。", "procurement-anomalies",
          nav=_nav("procurement", "异常", landing_rank=1, landing_badge_key="/procurement/anomalies", badge_key="/procurement/anomalies"),
          # 页面取数合同（所有者 12-12，#4271）：模块异常页就是异常和关注工作台按模块筛，读同一张报表 Attention Board；
          # 页面只留这个模块的行（模块栏，或企业登记里标了“也在这个模块显示”的子模块），总管照同一条取数后按模块栏筛。
          # 待办说明里会引消息原文，总管只对老板和管理员本人会话照它取数（同工作台）。
          sources=(_report("board", "开着的异常和关注，一件一行，带分栏、模块、规则和值班台在办的状态（页面只看采购模块的行，以及企业登记里标了也在采购显示的子模块）",
                           "Attention Board", filters={"company": "$company"}, owner_only=True),)),
)
