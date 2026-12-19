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

# 耗材库存（inventory.misc）的数从哪来（页面取数合同，所有者 12-12，#4271 库存批）：一次看一个车间仓库，
# 页面（frontend/src/components/inventory/Consumables*.vue）按这份登记读，总管照同一份取数。单据、栏位、筛选、
# 排序、条数照页面原来的读法原样登记。车间名单来自企业的页面配置，只决定页面上排哪几个仓，不是数，不登记；
# 总管按仓库全名（带公司缩写后缀）填。
_MISC_WAREHOUSE = _sparam("warehouse", "string", "仓库全名（带公司缩写后缀）", required=True)
_MISC_FROM = _sparam("from", "date", "起始日期（含；按月结存传当月一号）", required=True)
_MISC_TO = _sparam("to", "date", "截至日期（含）", default="$today")
_MISC_SOURCES = (
    _report("balance", "这个仓库的耗材结存（账本自带的库存余额报表；按月结存时连零结存的货品也列）", "Stock Balance",
            filters={"company": "$company", "warehouse": ["$param.warehouse"], "from_date": "$param.from",
                     "to_date": "$param.to", "include_zero_stock_items": "$param.monthly"},
            params=(_MISC_WAREHOUSE, _MISC_FROM, _MISC_TO,
                    _sparam("monthly", "int", "按月结存填 1（列零结存），看余额填 0", default=0))),
    _list("counts", "一段日期内的盘点单和逐项盘点差额（页面只看这个仓库的行）", "Stock Reconciliation",
          fields=("name", {"items": ["item_code", "warehouse", "quantity_difference"]}),
          filters={"company": "$company", "docstatus": 1, "posting_date": ["between", ["$param.from", "$param.to"]]},
          order_by="posting_date asc, name asc", limit=500, params=(_MISC_FROM, _MISC_TO)),
    _list("movements", "这个仓库最近的进出流水（库存单和盘点单，最新 40 笔）", "Stock Ledger Entry",
          fields=("name", "item_code", "stock_uom", "actual_qty", "qty_after_transaction", "posting_date", "posting_time",
                  "voucher_type", "voucher_no"),
          filters={"company": "$company", "warehouse": "$param.warehouse", "is_cancelled": 0,
                   "posting_datetime": [">=", "$param.from 00:00:00"], "posting_date": ["<=", "$param.to"],
                   "voucher_type": ["in", ["Stock Entry", "Stock Reconciliation"]]},
          order_by="posting_datetime desc, creation desc, name desc", limit=40,
          params=(_MISC_WAREHOUSE, _MISC_FROM, _MISC_TO)),
)

_P4 = "P4 接入"


# 实物档案（#4271 库存批）：页面怎么读就怎么登记。一件实物的批次按编号认（老编号带的迁移前缀、同一实物的后缀、
# 说明里写的老编号都算）；企业库存页配了按大小分的才多读批次的“大小”栏（`sized_batches`），别的站没有这一栏。
_CRYSTAL_OR = tuple(("Batch", field, op, value) for field, op, value in (
    ("name", "=", "$param.crystal"), ("name", "like", "$param.crystal@%"), ("name", "like", "$param.crystal＠%"),
    ("name", "like", "BOS-INV-%:$param.crystal"), ("name", "like", "BOS-INV-%:$param.crystal@%"),
    ("name", "like", "BOS-INV-%:$param.crystal＠%"), ("description", "=", "$param.crystal"),
    ("description", "like", "$param.crystal；%")))
_CRYSTAL_PARAM = (_sparam("crystal", "string", "实物编号", required=True),)
_BATCH_FIELDS = ("name", "item", "item_name", "description", "manufacturing_date", "reference_doctype", "reference_name",
                 "disabled", "batch_qty")
_CRYSTAL_SOURCES = (
    _list("batches", "这件实物的批次（按编号、老编号前缀后缀和说明认）", "Batch",
          fields=_BATCH_FIELDS, or_filters=_CRYSTAL_OR, limit=100, params=_CRYSTAL_PARAM),
    _list("sized_batches", "同上，多带批次的大小（企业库存页按大小分时用）", "Batch",
          fields=(*_BATCH_FIELDS, "bizhub_crystal_size"), or_filters=_CRYSTAL_OR, limit=100, params=_CRYSTAL_PARAM),
    _list("runs", "这个批次的生产轮次和各道工序", "Production Run",
          fields=("name", "workstation", "run_no", "crystal_system", "run_size", "status", "start_date", "end_date",
                  "crystal_weight_g", "grade", "historical_inbound_date", "historical_inbound_source",
                  {"stages": ["stage", "stage_date", "idx", "operator", "remarks", "voided"]}),
          filters={"crystal_batch": "$param.batch", "docstatus": ["<", 2]}, order_by="start_date asc, name asc", limit=100,
          params=(_sparam("batch", "string", "批次号", required=True),)),
    # 加工凭证的产出行在关联键 # 后带实物编号（~ 后是同一实物的行后缀），搬迁带来的产出行没有编号就按投入行的批次认。
    _list("output_entries", "这件实物的出片或成品入库凭证", "Stock Entry",
          fields=("name", "posting_date", "stock_entry_type", "remarks", "bizhub_stock_operator",
                  {"items": ["name", "item_name", "qty", "uom", "t_warehouse", "s_warehouse", "batch_no", "bizhub_line_key"]}),
          filters={"company": "$company", "docstatus": 1, "bizhub_source": ["like", "$param.kind:%"]},
          or_filters=(("Stock Entry Detail", "bizhub_line_key", "like", "%#$param.label"),
                      ("Stock Entry Detail", "bizhub_line_key", "like", "%#$param.label~%"),
                      ("Stock Entry Detail", "batch_no", "=", "$param.batch")),
          order_by="posting_date asc, name asc", limit=1000,
          params=(_sparam("kind", "enum", "出片或成品", required=True, values=("processing_slice_count", "finished_product")),
                  _sparam("label", "string", "实物编号（大写）", required=True),
                  _sparam("batch", "string", "批次号", required=True))),
)

VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    _view("inventory.crystal_profile", "实物档案", ("实物档案", "批次履历", "批次号", "batch profile"),
          "按批次查看生产、入库、领料、加工、销售和退货记录，可打开各环节的原单和原图。", "crystal-profile",
          params=(_param("crystal", "string"), _param("step", "string"), _param("batch", "string")),
          sources=_CRYSTAL_SOURCES),
    _view("inventory.misc", "耗材库存", ("耗材", "杂项", "原材料库存", "misc inventory"),
          "各车间、办公室的耗材结存、月结与流水，可登记收货、领用、退回、报废、调拨。", "inventory-misc",
          # W43 曾因老耗材页坏了从库存菜单收起；11-24 重做直读 ERPNext 并对过数后放回菜单（总管 11-25）。
          nav=_nav("inventory", "耗材"), sources=_MISC_SOURCES),
    _view("inventory.anomalies", "库存异常", ("库存当前异常", "库存问题", "inventory anomalies"), "库存当前正式异常（领料与库存差异、出库链路等）与关注项。", "inventory-anomalies",
          # 11-23 起库存异常进“异常和关注”工作台，直读 ERPNext 原生待办，不再读老清单数据集，总监表格筛选（?t=）随之去掉。
          nav=_nav("inventory", "异常", landing_rank=1, landing_badge_key="/inventory/anomalies", badge_key="/inventory/anomalies"), undeclared_query_ok={"crystal_id": _P4},
          # 页面取数合同（所有者 12-12，#4271）：模块异常页就是异常和关注工作台按模块筛，读同一张报表 Attention Board；
          # 页面只留这个模块的行（模块栏，或企业登记里标了“也在这个模块显示”的子模块），总管照同一条取数后按模块栏筛。
          # 待办说明里会引消息原文，总管只对老板和管理员本人会话照它取数（同工作台）。
          sources=(_report("board", "开着的异常和关注，一件一行，带分栏、模块、规则和值班台在办的状态（页面只看库存模块的行，以及企业登记里标了也在库存显示的子模块）",
                           "Attention Board", filters={"company": "$company"}, owner_only=True),)),
)
