---
name: receivable-payable-lookup
description: 查应收应付、未核销单据和往来对账口径：按往来方读未结发票和收付款，用官方应收应付账龄报表和总账核余额。只读。
license: GPL-3.0-or-later
compatibility: Frappe/ERPNext v16，经 /api/v2/mcp 连接
allowed-tools: list_documents count_documents get_document call_method
---

# 应收应付

## 还欠多少
- 客户应收：读已提交销售发票 `Sales Invoice`（`docstatus = 1`）的 `outstanding_amount`，按 `customer` 分组求和；供方应付读 `Purchase Invoice` 同理。
- 账龄和到期：跑官方报表“Accounts Receivable”“Accounts Payable”（`call_method` 调 `frappe.desk.query_report.run`），传公司、截至日期、往来方。

## 哪些没核销
- 未结发票：`outstanding_amount != 0`。
- 未分配的收付款：读 `Payment Entry`（`docstatus = 1`）的 `unallocated_amount`。
- 一张发票被哪些收付款核了：`get_document` 取收付款，看 `references` 子表。

## 对账口径
- 和往来方对账按总账：跑官方报表“General Ledger”，按往来方、期间筛，逐笔借贷和余额以它为准。
- 发票、收付款、日记账都可能影响余额，不能只看发票。
- 报金额带币种和截至日；多币种分开报。

## 注意
- 只读。收款、付款、核销要写账时，按 `draft-then-confirm` 先出草稿。
