---
name: sales-purchase-progress
description: 查订单执行进度：销售订单还有多少没发、采购订单还有多少没到，交期和发货收货记录。按订单明细行算未交未收数量。只读。
license: GPL-3.0-or-later
compatibility: Frappe/ERPNext v16，经 /api/v2/mcp 连接
allowed-tools: list_documents get_document count_documents
---

# 订单进度

## 销售订单还差多少没发
- 读已提交、未关闭的销售订单（`Sales Order`，`docstatus = 1`，`status` 不是 Closed、Completed）。
- 逐行看明细 `Sales Order Item`：未发数量 = `qty - delivered_qty`；交期看行上的 `delivery_date`。
- 报“还有多少没发”时同时报单数和按单位汇总的未发数量。

## 采购订单还差多少没到
- 读已提交、未关闭的采购订单（`Purchase Order`）；明细 `Purchase Order Item` 未到数量 = `qty - received_qty`，要求到货日看 `schedule_date`。

## 发了、到了哪些
- 发货记录读 `Delivery Note`（`docstatus = 1`），明细行的 `against_sales_order`、`so_detail` 指回订单行。
- 收货记录读 `Purchase Receipt`，明细行的 `purchase_order`、`purchase_order_item` 指回订单行。

## 注意
- 某月的订单按 `transaction_date`；问交期才按交期。
- 只读：发货、收货要写账时，按 `draft-then-confirm` 先出草稿。
