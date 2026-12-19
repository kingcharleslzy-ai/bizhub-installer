"""This module's management view catalog entries (build-time source data only)."""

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

# 通用库存页（Wave 1，审计 P1-9）：没有企业自己库存页的商贸站，库存首页直接看 ERPNext 自带的库存余额和流水，
# 页面和总管按同一份报表取数（页面取数合同，所有者 12-12）。企业有自己的库存页时由企业目录覆写落点。
_STOCK_FILTERS = {"company": "$company", "from_date": "$param.from", "to_date": "$param.to",
                  "warehouse": ["$param.warehouse"], "item_code": ["$param.item"]}
_STOCK_PARAMS = (_sparam("from", "date", "开始日期（默认取截至日当年元旦）", required=True),
                 _sparam("to", "date", "截至日期", default="$today"),
                 _sparam("warehouse", "string", "仓库"), _sparam("item", "string", "货品"))

# 逐批结存（#4271 库存批）：某天某个仓库每个批次还剩多少，读账本自带“批次结存历史”报表，起止日都填所看的那天
# （报表的结存＝那天及以前的全部进出）。原来页面每个仓调一次账本方法 get_batch_qty，合同只认单据列表和报表；
# 12-13 正式站晶体库实跑，224 个批次逐个和 get_batch_qty 相同。逐块、按类的库存页（企业库存页）和手机经营页共用，
# 都按这一条读（企业库存页的数，总管在这页按仓库照取）。
BATCH_BALANCES = _report(
    "batch_balances", "某天某个仓库每个批次的结存（账本自带的批次结存历史，起止日都填那天）", "Batch-Wise Balance History",
    filters={"company": "$company", "from_date": "$param.date", "to_date": "$param.date", "warehouse": "$param.warehouse"},
    params=(_sparam("warehouse", "string", "仓库全名（带公司缩写后缀）", required=True),
            _sparam("date", "date", "看哪天", default="$today")))

# 不分批次的货品（按格矩阵页、按类页里按件或按重的器具、散装）在几个仓库的结存（#4271 库存批）：
# 今天读库存结存（Bin，非零的格），看过去哪天读账本自带库存余额报表（起止日都填那天，只问这几个货品）。
# 仓库和货品名单是页面按企业库存页配置和货品分组认出来的，整串传进来；不给货品就是这几个仓库的全部货品。
# 两条的筛选键和顺序就是页面原来传的那一份（报表按“本人＋筛选原文”找预先算好的那份，顺序一变就要现场重算）。
_ITEM_SCOPE = (_sparam("warehouses", "list", "仓库全名（带公司缩写后缀）", required=True),
               _sparam("items", "list", "货品编码；不给就是这几个仓库的全部货品"))
ITEM_BINS = _list(
    "item_bins", "今天这几个仓库各货品的结存（库存结存里不为零的格）", "Bin",
    fields=("name", "item_code", "warehouse", "actual_qty"),
    filters={"warehouse": ["in", "$param.warehouses"], "actual_qty": ["!=", 0], "item_code": ["in", "$param.items"]},
    order_by="name asc", limit=2000, params=_ITEM_SCOPE)
ITEM_BALANCES = _report(
    "item_balances", "某天这几个仓库各货品的结存（账本自带的库存余额，起止日都填那天）", "Stock Balance",
    filters={"company": "$company", "warehouse": "$param.warehouses", "from_date": "$param.date", "to_date": "$param.date",
             "include_zero_stock_items": 0, "item_code": "$param.items"},
    params=(*_ITEM_SCOPE, _sparam("date", "date", "看哪天", required=True)))

# 盘点（#4271 库存批）：原生盘点单（期初单没有可比的实盘，按用途排除）和盘点核对单，页面怎么读就怎么登记。
_TAKE_ITEMS = {"items": ["name", "item_code", "item_name", "stock_uom", "warehouse", "batch_no", "serial_and_batch_bundle",
                         "current_serial_and_batch_bundle", "current_qty", "qty"]}
_TAKE_ORDER = "posting_date desc, posting_time desc, name desc"
TAKE_HISTORY = _list(
    "history", "最近 40 张盘点单（带每行盘前数和实盘数）", "Stock Reconciliation",
    fields=("name", "posting_date", "posting_time", "remarks", _TAKE_ITEMS),
    filters={"company": "$company", "purpose": "Stock Reconciliation", "docstatus": 1}, order_by=_TAKE_ORDER, limit=40)
# 库存页“最近一次盘点”：截至所看那天、盘过这几个仓库（可再限一件货品）的最近一张盘点单；按明细筛表头用官方的“子表栏.栏位”。
LATEST_TAKE = _list(
    "latest_take", "截至某天盘过这几个仓库（可限一件货品）的最近一张盘点单", "Stock Reconciliation",
    fields=("name", "posting_date", "posting_time", _TAKE_ITEMS),
    filters={"company": "$company", "purpose": "Stock Reconciliation", "docstatus": 1, "posting_date": ["<=", "$param.date"],
             "items.warehouse": ["in", "$param.warehouses"], "items.item_code": "$param.item"},
    order_by=_TAKE_ORDER, limit=1,
    params=(_sparam("warehouses", "list", "仓库全名（带公司缩写后缀）", required=True),
            _sparam("date", "date", "截至哪天", default="$today"), _sparam("item", "string", "货品编码")))
CHECK_HISTORY = _list(
    "check_history", "最近 40 张盘点核对（系统数、实盘数、差额逐行）", "BizHub Stocktake Check",
    fields=("name", "section", "stocktake_date", "effective_date", "notes",
            {"items": ["line_key", "label", "uom", "system_qty", "actual_qty", "difference", "note"]}),
    filters={"docstatus": 0}, order_by="stocktake_date desc, modified desc, name desc", limit=40)

# 批次追溯（第四期 4.2 d）：账本自带“序列号和批次追溯”报表，某一批往回追从哪来、往后追去了哪；零自写算法。
BATCH_TRACE = _report(
    "batch_trace", "某件货某几批往回追来源、往后追去向（账本自带的序列号和批次追溯报表）", "Serial No and Batch Traceability",
    filters={"item_code": "$param.item", "batches": "$param.batches", "traceability_direction": "$param.direction"},
    params=(_sparam("item", "string", "货品编码"), _sparam("batches", "list", "批次号", required=True),
            _sparam("direction", "enum", "往哪边追", default="Backward", values=("Backward", "Forward", "Both"))))

VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    _view("inventory.stock", "库存", ("库存", "库存结存", "库存余额", "库存流水", "进出明细", "stock balance", "stock ledger"),
          "原生库存：结存按仓库和货品列数量、金额；流水按日期列每笔进出。可按仓库、货品和日期筛；没开账、没权限或没读到分别说明，不当成零。",
          "inventory-balance",
          params=(_param("tab", "enum", values=("balance", "ledger"), aliases={"结存": "balance", "流水": "ledger"}),
                  _param("warehouse", "string"), _param("item", "string"), _param("from", "date"), _param("to", "date")),
          nav=_nav("inventory", "库存", landing_rank=0, landing_badge_key="/inventory"),
          sources=(_report("balance", "按仓库和货品的库存结存（数量、金额）", "Stock Balance",
                           filters=_STOCK_FILTERS, params=_STOCK_PARAMS),
                   _report("ledger", "按日期的库存进出流水", "Stock Ledger",
                           filters=_STOCK_FILTERS, params=_STOCK_PARAMS),
                   BATCH_BALANCES, ITEM_BINS, ITEM_BALANCES, BATCH_TRACE)),
    _view("inventory.stocktake", "库存盘点", ("盘点", "盘点工作台", "stocktake", "实盘", "盘点差额"),
          "一行一次盘点（日期 · 盘了什么 · 系统 / 实盘 · 差多少），点一行看逐项差额；开始盘点在 ERPNext 原生盘点单里办。",
          "inventory-stocktake",
          nav=_nav("inventory", "盘点"),
          sources=(TAKE_HISTORY, LATEST_TAKE, CHECK_HISTORY)),
)
