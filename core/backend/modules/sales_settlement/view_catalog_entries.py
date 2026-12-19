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
    list_source as _list,
    report_source as _report,
    source_param as _sparam,
    view_entry as _view,
    view_nav as _nav,
    view_param as _param,
)

_P4 = "P4 接入"


def _history(module: str) -> dict[str, Any]:
    """``history=<module>``: the module page shows that module's archived anomalies."""

    return _param("history", "enum", values=(module,), aliases={"历史异常": module})


# 页面取数合同（所有者 12-12，#4271 销售批）：销售流水（sales.overview）和开出发票（sales.invoices）的数从哪来。
# 页面（frontend/src/erpnext/sales.ts、write/nativeDocOps.ts 的销项税票台账）按这份登记读，总管照同一份取数；
# 单据、栏位、筛选、分组、排序、条数照页面原来的读法原样登记，没改口径。日期段由页面算好传进来（按年看传 1 月 1 日到
# 年底或今天，按天看起止同一天），总管按问的时间段填。
_FROM = _sparam("from_date", "date", "起始日期（含）", required=True)
_TO = _sparam("to_date", "date", "截止日期（含）", required=True)
_CUSTOMER = _sparam("customer", "string", "客户（账本里的客户名，不填就是全部）")
_YEAR = _sparam("year", "int", "年份", default="$this_year")
_PERIOD = ["between", ["$param.from_date", "$param.to_date"]]
_ITEM_FIELDS = ["item_code", "item_name", "description", "qty", "uom", "rate", "amount"]
_ALLOCATIONS = ["reference_doctype", "reference_name", "allocated_amount"]
_INVOICE_FIELDS = ("name", "posting_date", "due_date", "customer", "customer_name", "grand_total", "outstanding_amount",
                   "is_return", "return_against", "bizhub_deduction_credit", "po_no", "bizhub_source_key",
                   "bizhub_source_message", "remarks", "payer_entity", "bizhub_tax_invoice_no",
                   {"items": [*_ITEM_FIELDS, "delivery_note", "batch_no", "base_net_amount", "stock_qty", "stock_uom"]})
_SALES = {"company": "$company", "docstatus": 1, "is_opening": "No", "posting_date": _PERIOD}
_SALES_PAGE = {**_SALES, "customer": "$param.customer"}
_RECEIVABLE = {"report_date": "$today", "party_type": "Customer", "ageing_based_on": "Posting Date", "range": "180"}

_SALES_SOURCES = (
    _list("month_heads", "一段日期内的销售单按月的张数和价税合计（含退货，可限一个客户）", "Sales Invoice",
          fields=({"MONTH": "posting_date", "as": "m"}, {"COUNT": "name", "as": "n"}, {"SUM": "grand_total", "as": "total"}),
          filters=_SALES_PAGE, group_by="m", limit=12, params=(_FROM, _TO, _CUSTOMER)),
    _list("month_invoices", "一段日期内的销售单明细（页面点开哪个月读哪个月，可限一个客户）", "Sales Invoice",
          fields=_INVOICE_FIELDS, filters=_SALES_PAGE, order_by="posting_date desc, name desc", limit=500,
          params=(_FROM, _TO, _CUSTOMER)),
    _list("year_invoices", "某年全部销售单（按收款渠道筛时读）", "Sales Invoice", fields=_INVOICE_FIELDS,
          filters={**_SALES, "posting_date": ["between", ["$param.year-01-01", "$param.year-12-31"]]},
          order_by="posting_date desc, name desc", limit=500, params=(_YEAR,)),
    _list("period_totals", "一段日期内销售单和退货各自的张数、价税合计、未收（页头的年度合计传 1 月 1 日到今天）", "Sales Invoice",
          fields=("is_return", {"COUNT": "name", "as": "n"}, {"SUM": "grand_total", "as": "total"},
                  {"SUM": "outstanding_amount", "as": "outstanding"}),
          filters=_SALES, group_by="is_return", limit=10, params=(_FROM, _TO)),
    _list("month_totals", "一段日期内销售单和退货各自的张数和价税合计（页头“本月”传当月一号到今天）", "Sales Invoice",
          fields=("is_return", {"COUNT": "name", "as": "n"}, {"SUM": "grand_total", "as": "total"}),
          filters={"company": "$company", "docstatus": 1, "posting_date": _PERIOD, "is_opening": "No"},
          group_by="is_return", limit=10, params=(_FROM, _TO)),
    _list("period_receipts", "一段日期内收客户款的笔数和金额（页头“本月收款”传当月一号到今天）", "Payment Entry",
          fields=({"COUNT": "name", "as": "n"}, {"SUM": "paid_amount", "as": "total"}),
          filters={"company": "$company", "docstatus": 1, "posting_date": _PERIOD, "payment_type": "Receive",
                   "party_type": "Customer"},
          limit=1, params=(_FROM, _TO)),
    _list("monthly_sales", "一段日期内按月的销售额（不含退货）", "Sales Invoice",
          fields=({"MONTH": "posting_date", "as": "m"}, {"SUM": "grand_total", "as": "total"}),
          filters={**_SALES, "is_return": 0}, group_by="m", limit=12, params=(_FROM, _TO)),
    _report("receivable_summary", "每个客户的应收和账龄（账本自带的应收账款汇总，截至今天）", "Accounts Receivable Summary",
            filters={"company": "$company", **_RECEIVABLE}),
    _report("receivable_detail", "逐张未收的销售单和账龄（账本自带的应收账款明细，截至今天）", "Accounts Receivable",
            filters={"company": "$company", **_RECEIVABLE}),
    _report("item_analytics", "某年按货品按月的销售额或数量（账本自带的销售分析）", "Sales Analytics",
            filters={"company": "$company", "tree_type": "Item", "doc_type": "Sales Invoice",
                     "value_quantity": "$param.value_quantity", "from_date": "$param.year-01-01",
                     "to_date": "$param.year-12-31", "range": "Monthly"},
            params=(_YEAR, _sparam("value_quantity", "enum", "看金额（Value）还是数量（Quantity）", required=True,
                                   values=("Value", "Quantity")))),
    # 下面三条是“按收款渠道筛”（银行流水、发票）时页面读的挂接关系，不分年份。
    _list("channel_payments", "按渠道筛时读的收款单挂接", "Payment Entry",
          fields=("name", "posting_date", "payment_type", "party", "party_name", "paid_amount", "unallocated_amount",
                  "mode_of_payment", "paid_to_account_type", {"references": _ALLOCATIONS}),
          filters={"company": "$company", "docstatus": 1, "payment_type": "Receive", "party_type": "Customer"},
          order_by="posting_date desc, name desc", limit=500),
    _list("channel_vats", "按渠道筛时读的销项发票挂接", "VAT Invoice",
          fields=("name", "invoice_no", "invoice_status", {"allocations": _ALLOCATIONS}),
          filters={"company": "$company", "docstatus": 1, "direction": "销项"},
          order_by="posting_date desc, name desc", limit=500),
    _list("channel_journal_links", "按渠道筛时读的记账凭证冲销售单", "Payment Ledger Entry",
          fields=("name", "against_voucher_no"),
          filters={"company": "$company", "delinked": 0, "voucher_type": "Journal Entry",
                   "against_voucher_type": "Sales Invoice"},
          order_by="name asc", limit=500),
)

# 待发货页（sales.plans，#4271 销售批下半）：订单历史一条、到期订单一条。到期订单用官方“任一条件成立”：表头交期
# 或任一明细行交期不晚于今天的未关闭订单，按单号去重分页（页面每页 200 张读到底）。页面再逐行看“交期已到且没交完”的
# 行才算到期未发，期初转入的未开票订单（来源键以 bos:sales_opening:unbilled: 开头）不算计划订单，这两步是对这两条来源
# 的行做筛选，不另取数。
_ORDER_FIELDS = ("name", "transaction_date", "delivery_date", "customer", "customer_name", "po_no", "status", "docstatus",
                 "per_delivered", "bizhub_source_key", "bizhub_order_sources",
                 {"items": ["name", *_ITEM_FIELDS, "delivered_qty", "delivery_date", "stock_uom", "conversion_factor",
                            "bizhub_customer_order_line", "bizhub_customer_delivery_batch"]})
_PLAN_SOURCES = (
    _list("orders", "最近的销售订单（含已作废，按下单日倒序）", "Sales Order", fields=_ORDER_FIELDS,
          filters={"company": "$company", "docstatus": ["in", [1, 2]]}, order_by="transaction_date desc, name desc",
          limit=1000),
    _list("due_orders", "交期已到的未关闭订单（表头或任一明细交期不晚于今天），页面再逐行挑没交完的", "Sales Order",
          fields=_ORDER_FIELDS, filters={"company": "$company", "docstatus": 1, "status": ["not in", ["Closed", "Completed"]]},
          or_filters=(("Sales Order", "delivery_date", "<=", "$today"), ("Sales Order Item", "delivery_date", "<=", "$today")),
          group_by="name", order_by="delivery_date asc, name asc", limit=200),
)

# 客户名单（sales.customers，#4271 销售批下半）：客户档案、我方开票主体（从名单里剔掉）、本年按客户的销售额和收款、
# 近两年按客户的最近一笔（销售单、发货单、收款）、扩展包的客户总数对账报表。页面上一家客户“活跃”＝没停用，且欠款、
# 未开票、本年销售、本年收款、近两年往来里有一项不为零，这是对这几条来源的简单组合，不另取数。
_ACTIVE_SINCE = _sparam("since", "date", "最近往来从哪天算起（页面传两年前的今天）", required=True)
_RECENT = {"company": "$company", "docstatus": 1, "posting_date": ["between", ["$param.since", "$today"]]}
_YEAR_SPAN = ["between", ["$param.year-01-01", "$param.year-12-31"]]
# 冲往年账（总管 11-28 定的口径：本年收款里挂到往年销售单的那部分）：账本自带报表“按开票日期看收款”逐笔列出某段日期的
# 收款挂到哪张销售单、那张单的开票日期；开票日期早于本年 1 月 1 日的金额加起来就是冲往年账（页面按客户求和，属筛选求和）。
# 为什么不用自写报表：12-13 用这张自带报表算 2026 年各客户的数，和原来网页里自己配对算的逐家相同。
_PAST_YEAR_SETTLEMENTS = _report(
    "past_year_settlements", "某年每笔客户收款挂到的销售单和开票日期（开票日期早于当年的就是冲往年账，可限一个客户）",
    "Payment Period Based On Invoice Date",
    filters={"company": "$company", "from_date": "$param.year-01-01", "to_date": "$param.year-12-31",
             "payment_type": "Incoming", "party_type": "Customer", "party": "$param.customer"},
    params=(_YEAR, _CUSTOMER))
_CUSTOMER_SOURCES = (
    _list("customers", "客户档案（不含内部客户；停用标记填 0 只看在用的，不填含停用）", "Customer",
          fields=("name", "customer_name", "disabled", "is_internal_customer"),
          filters={"is_internal_customer": 0, "disabled": "$param.disabled"}, order_by="customer_name asc, name asc",
          limit=2000, params=(_sparam("disabled", "int", "停用标记（0 只看在用的，不填含停用）"),)),
    _list("own_entities", "我方开票主体（名单里剔掉这些和本公司）", "Payer Entity", fields=("name",),
          order_by="name asc", limit=1000),
    _list("customer_sales", "某年按客户的销售额（价税合计，不含期初）", "Sales Invoice",
          fields=("customer", {"SUM": "grand_total", "as": "sold"}),
          filters={"company": "$company", "docstatus": 1, "posting_date": _YEAR_SPAN, "is_opening": "No"},
          group_by="customer", order_by="customer asc", limit=2000, params=(_YEAR,)),
    _list("customer_receipts", "某年按客户的收款", "Payment Entry", fields=("party", {"SUM": "paid_amount", "as": "paid"}),
          filters={"company": "$company", "docstatus": 1, "posting_date": _YEAR_SPAN, "party_type": "Customer",
                   "payment_type": "Receive"},
          group_by="party", order_by="party asc", limit=2000, params=(_YEAR,)),
    _list("recent_sales", "近两年每家客户最近一张销售单的日期", "Sales Invoice",
          fields=("customer", {"MAX": "posting_date", "as": "last"}), filters={**_RECENT, "is_opening": "No"},
          group_by="customer", order_by="customer asc", limit=2000, params=(_ACTIVE_SINCE,)),
    _list("recent_deliveries", "近两年每家客户最近一张发货单的日期", "Delivery Note",
          fields=("customer", {"MAX": "posting_date", "as": "last"}), filters=_RECENT,
          group_by="customer", order_by="customer asc", limit=2000, params=(_ACTIVE_SINCE,)),
    _list("recent_receipts", "近两年每家客户最近一笔收款的日期", "Payment Entry",
          fields=("party", {"MAX": "posting_date", "as": "last"}),
          filters={**_RECENT, "party_type": "Customer", "payment_type": "Receive"},
          group_by="party", order_by="party asc", limit=2000, params=(_ACTIVE_SINCE,)),
    _report("customer_totals", "每家客户的欠款和未开票（扩展包的客户总数对账）", "Customer Totals Reconciliation",
            filters={"company": "$company"}),
    _PAST_YEAR_SETTLEMENTS,
)

# 开出发票页：销项税票按年读全（不带公司筛选是现状，照原样登记）。
_INVOICE_SOURCES = (
    _list("vat_ledger", "某年开出的销项发票（含挂接和票面品名）", "VAT Invoice",
          fields=("name", "company", "posting_date", "invoice_no", "payer_entity", "party", "party_name", "party_tax_id",
                  "invoice_status", "invoice_type", "is_return", "return_against", "grand_total", "net_total",
                  "tax_amount", "allocated_total", "allocated_before_cutover", "unallocated_amount",
                  "bizhub_business_classification", {"allocations": _ALLOCATIONS}, {"face_lines": ["printed_item_name"]}),
          filters={"docstatus": 1, "direction": "销项", "posting_date": ["between", ["$param.year-01-01", "$param.year-12-31"]]},
          order_by="posting_date desc, name desc", limit=2000, params=(_YEAR,)),
)

VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 业务 · 销售
    # 业务 · 销售（W27 重排：销售流水 / 待发货 / 客户 / 发票 / 异常；桌面版重做后直读 ERPNext 原生销售单据）
    # 往年销售（原销售历史页）并入年份切换；旧 /sales/history 地址带着年份转到这里。
    _view("sales.overview", "销售流水", ("销售", "销售首页", "销售概览", "sales overview", "本年销售记录",
                                     "销售历史", "历史销售", "往年销售记录", "sales history"),
          "销售流水账：按年份与品类看销售单与退货，按月分组、当月展开，上面是近期动态；可搜客户、产品、规格。", "sales",
          params=(_param("year", "int"), _param("month", "month"),
                  _param("status", "enum", values=("unpaid", "overdue"), aliases={"未收款": "unpaid", "未收": "unpaid", "有未收": "unpaid", "逾期": "overdue", "逾期未收": "overdue"}),
                  _param("cat", "string"), _param("customer", "string"), _param("day", "string"), _param("days", "string"), _param("q", "string"), _param("variant", "string"), _param("channel", "string")),
          nav=_nav("sales", "销售流水", landing_rank=0, landing_badge_key="/trade"), sources=_SALES_SOURCES),
    _view("sales.plans", "待发货", ("销售计划", "销售计划订单", "计划订单", "到期未发", "sales plans"),
          "下单群与客户邮件的计划订单：到期未发、未到交期、已发货与全部，可搜客户、产品并按来源筛选。", "sales-plan-orders",
          params=(_param("status", "enum", values=("due", "scheduled", "fulfilled", "all", "closed", "cancelled")),
                  _param("q", "string"), _param("source", "string"), _param("channel", "string"), _param("state", "string")),
          nav=_nav("sales", "待发货"), datasets=("sales.plans.orders",), sources=_PLAN_SOURCES),
    _view("sales.customers", "客户", ("客户主页", "全部客户", "customers"),
          "本年全部客户的销售额、已回款、欠款、未开票与最近一笔，默认按欠款排序，点客户进客户详情。", "sales-customers",
          params=(_param("q", "string"), _param("sort", "string")),
          nav=_nav("sales", "客户"), sources=_CUSTOMER_SOURCES),
    _view("sales.invoices", "开出发票", ("销项发票", "销售开票", "sales invoices"),
          "本公司开给客户的销项发票原件，按月分组，可按公司、标签、客户、挂接状态筛选。", "sales-invoices",
          params=(_param("year", "int"), _param("day", "string"), _param("entity", "string"), _param("party", "string"), _param("q", "string"), _param("state", "string"), _param("status", "string"), _param("tag", "string"), _param("label", "string")),
          nav=_nav("sales", "发票"), sources=_INVOICE_SOURCES),
    # 客户主页：任一客户（customer=<ERPNext 客户名>）分段看发货、开票、收款、退货、欠款结算；有专项页的客户（企业配置）转过去。
    _view("sales.customer", "客户详情", ("客户页", "客户台账", "客户销售", "客户专项"),
          "任一客户分段看发货、开票、收款、退货和欠款结算，可按年份或起止日期看。", "sales-customer",
          params=(_param("customer", "string"), _param("year", "int")),
          # 页面取数合同（所有者 12-12，#4271）。月度对账只对企业配置里开了月度对账的客户有数；客户专项页的月度对账也读这一份。
          sources=(
              _report("monthly", "某客户按月的计划、出货、退货、税票和未开票克重对账", "Customer Monthly Sales Reconciliation",
                      filters={"company": "$company", "customer": "$param.customer"},
                      params=(_sparam("customer", "string", "客户（账本里的客户名）", required=True),)),
              _PAST_YEAR_SETTLEMENTS,
          )),
    _view("sales.anomalies", "销售异常", ("销售当前异常", "销售问题", "sales anomalies"), "销售当前正式异常（严重/待复核/提示）与关注主体。", "sales-anomalies",
          nav=_nav("sales", "异常", badge_key="/sales/anomalies"),
          undeclared_query_ok={"anomaly_type": _P4, "crystal_id": _P4},
          # 页面取数合同（所有者 12-12，#4271）：模块异常页就是异常和关注工作台按模块筛，读同一张报表 Attention Board；
          # 页面只留这个模块的行（模块栏，或企业登记里标了“也在这个模块显示”的子模块），总管照同一条取数后按模块栏筛。
          # 待办说明里会引消息原文，总管只对老板和管理员本人会话照它取数（同工作台）。
          sources=(_report("board", "开着的异常和关注，一件一行，带分栏、模块、规则和值班台在办的状态（页面只看销售模块的行，以及企业登记里标了也在销售显示的子模块）",
                           "Attention Board", filters={"company": "$company"}, owner_only=True),)),
)
