---
name: receivable-reconciliation
description: 应收与回款穿链对账：排查客户欠款差额、红字退货冲减、未核销收款与开票原图依据。
---

# 应收与回款穿链对账 SOP

当用户追问客户欠款为什么对不上、回款差额从哪来、退货是否冲减或某客户应收明细时，按以下 4 步查实后作答：

1. **取官方基准余额**：用 `erp_call_method` 调用 `frappe.desk.query_report.run` 跑 `Accounts Receivable Summary`（带公司名与客户条件，预生成报表加 `ignore_prepared_report: true`），拿到基准应收与账龄分段。
2. **拉取区间已提交销售与收款单**：用 `erp_list_documents` 查该客户已提交的 `Sales Invoice`（`docstatus = 1`，区分正数开票与红字退货 `is_return = 1`）及已提交 `Payment Entry`（`payment_type = "Receive"`, `docstatus = 1`）。
3. **穿链核对原单与原图**：对存在未结清余额（`outstanding_amount != 0`）或争议的关键 `Sales Invoice`，调用 `trace_document_chain("Sales Invoice", name)` 一次拉齐「销售订单 → 发货单 → 销售单 → 收款核销行 → 附件时间线」；如需向用户展示原件，再调 `show_erp_attachments`。
4. **精确汇总输出**：一律调用 `readonly_compute` 汇总正数销售额、红字退货冲减、已核销收款、未挂单预收与未结清差额，严禁心算。

## 固定输出格式
- **一句话结论数字**（含口径、期间与截至日）
- **前 3 项差异原因**（如未核销预收、红字退货冲减、未开票发货）
- **原单号与原图依据**（仅用 `display_table` 中文栏名与取值）
