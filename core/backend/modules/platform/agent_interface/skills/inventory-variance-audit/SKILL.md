---
name: inventory-variance-audit
description: 库存结存与盘盈亏异动排查：按结存表、库存流水、出入库与盘点单锁定数量差额与来源。
---

# 库存结存与盘盈亏异动排查 SOP

当用户追问库存数量为什么变动、某批次去向、盘盈盘亏原因或仓库结存与台账差额时，按以下 4 步查实后作答：

1. **查当前结存基准**：用 `erp_call_method` 跑 `Stock Balance`（按货品分组/货品编号/仓库筛选，多选条件传列表），或核 `Bin`（`actual_qty != 0`）与有效 `Batch`（`batch_qty > 0`）。
2. **查库存进出流水**：跑 `Stock Ledger`（按 `item_code` / `batch_no` / `warehouse` / 日期区间筛选），锁定结存突变的精确日期、凭证类型（`voucher_type`）与凭证号（`voucher_no`）。
3. **顺单号追来源与去向**：对关键 `Stock Entry`、`Purchase Receipt`、`Delivery Note` 或 `Stock Reconciliation` 调用 `trace_document_chain`，核实入库、领料、委外发回、调拨、销售出库或盘点调整的完整链路。
4. **精确验算与合规提醒**：
   - 用 `readonly_compute` 核对期初、入库、出库、盘点差额与当前结存，严禁心算；
   - 如需调整库存或重盘，严禁建议“先出库清零再原数入库”，只按原样记入或差额更正口径以保护库龄与损耗计算。

## 固定输出格式
- **一句话结论数字**（含单位与截至日）
- **前 3 项异动来源**（时间点＋单据类型＋数量变化）
- **原单号与原图依据**
