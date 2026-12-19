---
name: payable-procurement-audit
description: 采购与应付穿链核对：排查已收货未开票、已付款未核销、单价税率偏差及供应商应付差额。
---

# 采购与应付穿链核对 SOP

当用户追问供应商应付账款为什么对不上、是否超付/漏票或采购在途与结算差额时，按以下 4 步查实后作答：

1. **取官方基准应付**：用 `erp_call_method` 跑 `Accounts Payable Summary`（带公司名与供应商条件，`ignore_prepared_report: true`），获取基准应付余额与账龄。
2. **比对四类采购单据**：按供应商与区间查已提交的 `Purchase Order`、`Purchase Receipt`、`Purchase Invoice`（含红字退货）与 `Payment Entry`（`payment_type = "Pay"`, `docstatus = 1`）。
3. **穿链定位三类断层**：对未结清或有差额的关键单据调用 `trace_document_chain`，重点定位：
   - 已收货未开应付发票（`per_billed < 100`）；
   - 已付款但未核销挂单（未分配预付款）；
   - 订单、收货单与应付发票之间的数量、单价或税率偏差。
4. **精确算差额**：调用 `readonly_compute` 核对订单额、入库额、开票额、已付额与未结清余额，严禁心算。

## 固定输出格式
- **一句话结论数字**（含口径与截至日）
- **前 3 项差异原因**
- **原单号与原图依据**（需展示原始对账单或回单时调用 `show_erp_attachments`）
