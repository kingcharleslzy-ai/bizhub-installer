---
name: ledger-data-map
description: 查这套 ERPNext 账之前先读：怎么认单据类型、按单据状态筛有效记录、先认对象再取数、按业务日期而不是创建时间取期间。只用官方 MCP 读工具。
license: GPL-3.0-or-later
compatibility: Frappe/ERPNext v16，经 /api/v2/mcp 连接
allowed-tools: search_doctypes get_doctype_schema list_documents count_documents
---

# 账本怎么查

## 先认单据类型
- 不确定叫什么，先 `search_doctypes` 按中文或英文关键词找，再用 `get_doctype_schema` 看栏位名和子表名，栏位名照原样写进筛选。
- 站点的企业说明（系统设置里的助手说明）写了本站的公司名、货品分组、仓库和常用单据，先按它认对象。

## 有效记录怎么筛
- 提交制单据（销售订单、发货单、发票、收付款、库存单等）：已生效的查 `docstatus = 1`；`0` 是草稿，`2` 是已作废，统计时都不算。
- 非提交制单据（货品、批次、往来方等）：正常保存即有效，按 `disabled` 等启用栏筛。
- 看在办进度（如生产、加工登记）按业务状态栏筛未作废的（`docstatus < 2`），草稿也可能在更新中。

## 先认对象再取数
- 往来方、货品、仓库先用名称、编码或别名在目录里查到唯一一条，再拿它的 `name` 去筛单据。
- 查不唯一或查不到，列出候选或说清缺什么，只问一句，不猜。

## 期间按业务日期
- 某月的单按单据上的业务日期（如 `posting_date`、`transaction_date`），不按 `creation`。
- 问“何时应交、应收”才按交期、到期日。
- 本月至今：从月初到当天，含首尾两天。

## 数数和汇总
- 只要条数用 `count_documents`；要合计按对象分组，用 `list_documents` 的分组和求和，一次取全再算，不逐页拼。
- 结果报数字、单位和截至日期；查无记录且对象、期间都认准了，就报零。
