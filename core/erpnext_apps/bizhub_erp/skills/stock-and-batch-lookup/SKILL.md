---
name: stock-and-batch-lookup
description: 查库存结存、批次余量和一件货的来龙去脉：按仓库和货品读结存，按批次读进出流水，用官方批次报表追来源去向。只读，不改库存。
license: GPL-3.0-or-later
compatibility: Frappe/ERPNext v16，经 /api/v2/mcp 连接
allowed-tools: list_documents get_document count_documents call_method
---

# 库存与批次

## 现在有多少
- 按仓库、货品的当前结存读 `Bin`（`actual_qty` 实存、`reserved_qty` 已预留、`ordered_qty` 已下单未到）。
- 仓库名带公司缩写后缀，先用 `list_documents` 查 `Warehouse` 认准全名。
- 按批次的余量读 `Batch` 的 `batch_qty`；要分仓的批次余量，跑官方报表“Batch-Wise Balance History”。

## 某段时间进出了什么
- 逐笔进出读库存流水 `Stock Ledger Entry`（`posting_date`、`warehouse`、`item_code`、`batch_no`、`actual_qty`、`voucher_type`、`voucher_no`），`is_cancelled = 0`。
- 也可跑官方报表“Stock Ledger”“Stock Balance”，用 `call_method` 调 `frappe.desk.query_report.run`，传报表名和筛选。

## 一件货的来龙去脉
- 先认批次号，再按批次号筛库存流水，按时间排，逐笔看是哪张单据（采购入库、库存单、发货单、委外收货等）带来、带走。
- 要看单据细节，用 `get_document` 取那张单。

## 注意
- 结存以库存流水和 `Bin` 为准，不用单据数量自己加减推算。
- 只读：本技能不建任何库存单。要动库存按 `draft-then-confirm` 先出草稿，由有权的人确认。
