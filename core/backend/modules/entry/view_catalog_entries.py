"""员工手动录入的页面目录登记（只在生成时读）。

录入工作台左栏两张单子：我的草稿（本人建的、没入账、没丢弃）、待入账（全部录入草稿，主管看）。四类单据各一条来源，
页面和总管按同一份登记取数（页面取数合同，所有者 12-12）。每个档案都登记、靠录入权门控：录入开关默认关，关着谁都没有
录入权，页面和侧栏都不出（所有者 12-13 拍板一）；企业档案想开时只改站点环境、不改代码。
订单草稿认录入页的来源键 ``page:entry:``；发货、收货草稿认现成负责方的凭证键 ``bos:fulfillment:``（和读单同一把键，
手录和读单同一凭证号天然是同一张）。丢弃不删单，打“已弃用”标签，列表按标签排除（所有者 12-10 草稿严禁物理删除）。
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import list_source, report_source, source_param, view_entry, view_nav

DISCARD_FILTER = ["not like", "%已弃用%"]
_SCENES = (
    ("sales_order", "接客户订单", "Sales Order", "customer", "transaction_date", "page:entry:%"),
    ("purchase_order", "采购下单", "Purchase Order", "supplier", "transaction_date", "page:entry:%"),
    ("delivery", "发货出库", "Delivery Note", "customer", "posting_date", "bos:fulfillment:%"),
    ("purchase_receipt", "到货入库", "Purchase Receipt", "supplier", "posting_date", "bos:fulfillment:%"),
)


def _sources() -> tuple[dict[str, Any], ...]:
    out = []
    for key, label, doctype, party, day, prefix in _SCENES:
        fields = ("name", party, f"{party}_name", day, "grand_total", "currency", "owner", "modified")
        base = {"company": "$company", "docstatus": 0, "bizhub_source_key": ["like", prefix], "_user_tags": DISCARD_FILTER}
        out.append(list_source(f"mine_{key}", f"我的{label}草稿（本人建的、没入账、没丢弃）", doctype, fields=fields,
                               filters={**base, "owner": "$user"}, order_by="modified desc", limit=50))
        out.append(list_source(f"pending_{key}", f"待入账的{label}草稿（全部录入草稿）", doctype, fields=fields,
                               filters=base, order_by="modified desc", limit=100))
    return tuple(out)


# 手机扫码办事（第四期 4.1，页面 /mobile/scan，手机页不单独进目录，来源挂在录入页上，总管照同一份取数）：
# 查状态读账本自带“可用批次”报表（某件货某一批现在在哪几个仓、各剩多少）；扫码建的移库单、质检单认来源键 ``page:scan:``；
# 报工列还没完工的工序卡。
def _scan_sources() -> tuple[dict[str, Any], ...]:
    scanned = {"company": "$company", "docstatus": ["<", 2], "bizhub_source_key": ["like", "page:scan:%"]}
    return (
        report_source("scan_batches", "扫码查状态：某件货（某一批）现在在哪几个仓、各剩多少（账本自带的可用批次报表）",
                      "Available Batch Report",
                      filters={"company": "$company", "to_date": "$today", "item_code": "$param.item", "batch_no": "$param.batch"},
                      params=(source_param("item", "string", "货品编码", required=True), source_param("batch", "string", "批次号"))),
        list_source("scan_transfers", "扫码建的移库单（草稿和已提交，最近 50 张）", "Stock Entry",
                    fields=("name", "posting_date", "from_warehouse", "to_warehouse", "docstatus", "owner", "modified"),
                    filters=scanned, order_by="modified desc", limit=50),
        list_source("scan_quality", "扫码建的质检单（草稿和已提交，最近 50 张）", "Quality Inspection",
                    fields=("name", "report_date", "reference_type", "reference_name", "item_code", "batch_no", "status",
                            "docstatus", "owner", "modified"),
                    filters=scanned, order_by="modified desc", limit=50),
        list_source("scan_job_cards", "还没完工的工序卡（报工时选）", "Job Card",
                    fields=("name", "work_order", "operation", "production_item", "for_quantity", "total_completed_qty", "status"),
                    filters={"company": "$company", "docstatus": 0}, order_by="modified desc", limit=100),
    )


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    view_entry(
        "entry.workbench", "录入", ("记一笔", "录单", "手动录入", "接客户订单", "采购下单", "发货出库", "到货入库", "我的草稿", "待入账"),
        "员工手动录入：接客户订单、采购下单、发货出库、到货入库四类，员工只存草稿，有入账权的人预览后入账。"
        "左栏我的草稿、待入账，一行一张；不含收款、付款、销售单。手机扫码办事（查批次在哪几个仓、移库、报工、质检）的数也登记在这页。",
        "entry-workbench", nav=view_nav("entry", "录入", landing_rank=0),
        sources=(*_sources(), *_scan_sources()),
    ),
)
