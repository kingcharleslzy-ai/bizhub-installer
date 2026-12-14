# 26 项 ERPNext `v16.61.0` 官方高频配置只读查证表

本表整理了中小企业建站与日常运营最常问到的 **26 项 ERPNext / Frappe `v16.61.0` 官方配置项**（字段名、JSON 默认值与控制器真实行为均按 `v16.61.0` 官方源码核对）。

## 使用规矩

1. **先查官方开关，不急着改程序代码**：遇到业务规则微调诉求，优先按本表与账本原生工具（`Custom Field`、`Property Setter`、`Print Format`、`Translation`、`Payment Reconciliation`）只读查清站点现值。
2. **如实区分三件事**：① 能看字段定义（`get_doctype_schema` / `/api/v2/doctype/<DocType>/meta`）；② 能读当前站点现值（对无读权的 `System Settings` 等系统级配置，如实告知用户“当前维护钥匙无权直读，请管理员在 `/desk` 查看”，绝不索要管理员密码或要求授予 `System Manager`）；③ 涉及红色高危项时必须向企业所有人讲明账务与成本影响，不在未经所有人确认时盲改。

## 26 项官方配置逐行索引

| 序号 | 官方单据 (`DocType`) | 官方字段名 (`fieldname`) | 类型 | `v16.61.0` JSON 默认值（空代表以站点现值为准） | 中文大白话说明 | `v16.61.0` 官方控制器真实行为与影响 | 风险等级 |
| ---: | --- | --- | --- | --- | --- | --- | --- |
| 1 | `Selling Settings` | `selling_price_list` | Link | 空 | 默认销售价目表 | 销售单据默认取价来源；修改前须先核对在用价目表名称存在，防止开单取价落空 | 🟡 须核现值 |
| 2 | `Selling Settings` | `fallback_to_default_price_list` | Check | `0` | 客户专属价目表无价时回退默认价目表 | 开启后当客户专属价目表未录入该货品时自动回退取默认价目表，影响成交默认单价 | 🟡 财务核准 |
| 3 | `Selling Settings` | `allow_multiple_items` | Check | `0` | 允许同张销售单据同一货品出现多行 | 同规格分多批次、或正价行与赠品行同单并列时需开启；按企业实际开单习惯设置 | 🟢 常用可配 |
| 4 | `Selling Settings` | `editable_price_list_rate` | Check | `0` | 允许在单据明细直接修改价目表基准价 | 控制行内基准价能否手改；日常议价通常直接改成交单价 `rate` | 🟢 常用可配 |
| 5 | `Selling Settings` | `so_required` | Select | 空（按 `No`） | 发货单、销售单是否强制必有前置销售订单 | 设为 `Yes`（无客户例外且非 POS）会直接拦截无订单散客出货、样品单与换货补单 | 🔴 严禁盲开 |
| 6 | `Selling Settings` | `dn_required` | Select | 空（按 `No`） | **不扣库存**的销售单是否强制必有发货单 | 官方 `sales_invoice.py` 对退货单、客户例外及 `update_stock=1` 扣库销售单自动跳过此检查；仅拦截既无发货单又不扣库存的销售单（如纯服务费或从订单直开应收单） | 🔴 严禁盲开 |
| 7 | `Selling Settings` | `maintain_same_sales_rate` | Check | `0` | 校验订单→发货→销售单全程单价一致 | 配合 `maintain_same_rate_action`（`Stop` 或 `Warn`）；设为 `Stop` 会拦死结算尾差或现场议价微调 | 🔴 严禁盲开 |
| 8 | `Selling Settings` | `validate_selling_price` | Check | `0` | 校验售价不低于进货价或库存估值成本 | 官方 `selling_controller.py` 在报错消息中会**直接把进货底价或库存成本数字回显给前台录单员**，破坏成本保密边界 | 🔴 严禁盲开 |
| 9 | `Buying Settings` | `buying_price_list` | Link | 空 | 默认采购价目表 | 采购订单、收货单与应付单默认参考进价来源 | 🟡 须核现值 |
| 10 | `Buying Settings` | `allow_multiple_items` | Check | `0` | 允许同张采购单据同一货品出现多行 | 同一物料分多批次、多交期或含赠品行同单录入时开启 | 🟢 常用可配 |
| 11 | `Buying Settings` | `bill_for_rejected_quantity_in_purchase_invoice` | Check | `1` | 采购应付单默认是否对质检拒收数量计费 | 官方默认为 `1`；有来料质检拒收扣款场景的企业应由财务确认是否关为 `0` | 🟡 财务核准 |
| 12 | `Buying Settings` | `po_required` / `pr_required` | Select | 空（按 `No`） | 采购收货/应付单是否强制必有采购订单/收货单 | 设为 `Yes`（无供应商例外）会拦截零星现购与凭票直补采购记录 | 🔴 严禁盲开 |
| 13 | `Stock Settings` | `valuation_method` | Select | 空（`FIFO` / `Moving Average` / `LIFO`） | 全局默认存货计价方法 | 官方 `stock_settings.py` 在站内已存在非零估值库存流水（`Stock Ledger Entry`）时**直接拒绝切换全局计价方法**，不会自动重算历史账 | 🔴 开账后禁改 |
| 14 | `Stock Settings` | `over_delivery_receipt_allowance` | Float | 空 | 允许超订单收发货的百分比容差 | 控制原生超订单收发比例；若系统开启了严格履约余量核对，仍受履约负责方余量约束 | 🟡 谨慎评估 |
| 15 | `Stock Settings` | `stock_frozen_upto` | Date | 空 | 库存冻结截止日 | 官方 `stock_ledger_entry.py` 禁止非特权角色在该日期及之前补录或作废出入库流水（除非另配 `stock_frozen_upto_days` 或特批角色） | 🟡 运维授权 |
| 16 | `Stock Settings` | `use_serial_batch_fields` | Check | `1` | 明细行直接使用批号/序列号栏位 | `v16` 默认为 `1`，兼容单据明细行直接填写批号与底层序列批次包 | 🟢 保持默认 |
| 17 | `Stock Settings` | `allow_negative_stock`（及 `allow_negative_stock_for_batch`） | Check | `0` | 全局允许负库存 ／ 允许批次负库存 | 另受单品 `Item.allow_negative_stock` 影响；一旦开启负库存，缺货拦截与等待先入库后出库的库存防线将失效，还会扭曲移动平均成本 | 🔴 严禁盲开 |
| 18 | `Accounts Settings` | `unlink_payment_on_cancellation_of_invoice` | Check | `1` | 作废销售/采购发票时自动解绑已挂收付款 | 保持 `1` 可避免原收付款单随发票作废而连带作废；解绑后若重开修订发票，仍需走正式改单负责方或收付款核销重新挂接 | 🟢 保持默认 |
| 19 | `Accounts Settings` | `automatically_fetch_payment_terms` | Check | `0` | 生成发票时从前置订单/报价单复制付款条款 | 仅控制从上游关联单据带出付款条款，不会给无订单直开发票强加默认账期 | 🟢 常用可配 |
| 20 | `Accounts Settings` | `check_supplier_invoice_uniqueness` | Check | `0` | 校验同供应商发票号（`bill_no`）同财年不重复 | 开启后可防止同一张供应商进项票号在同一会计年度重复入账 | 🟢 常用可配 |
| 21 | `Accounts Settings` | `over_billing_allowance` | Currency | 空 | 允许开票金额超出订单/收发货金额的百分比容差 | 字段定义为 `Currency` 但实际业务语义为百分比；用于微调运费尾差或含税折算尾差 | 🟡 谨慎评估 |
| 22 | `Accounts Settings` | `auto_reconcile_payments` | Check | `0` | 启用后台自动收付款核销队列开关 | 依赖后台计划任务按顺序自动勾稽；需要由出纳或会计逐笔指定核销关系的中小企业建议保持 `0` | 🟡 财务核准 |
| 23 | `System Settings` | `session_expiry` | Data | `170:00` | 网页登录会话**连续空闲超时**时长（`小时:分钟`） | 指连续无请求的空闲过期时长（仅 `System Manager` 在 `/desk` 可改；主动退出、改密或清除浏览器 Cookie 仍立即失效） | 🟡 管理员后台 |
| 24 | `System Settings` | `logout_on_password_reset` | Check | `1` | 修改密码后自动踢下该账号其他设备旧会话 | 建议保持 `1`，确保员工改密或岗位调整重置密码后旧设备会话立即失效（仅 `/desk` 可改） | 🟢 保持默认 |
| 25 | `System Settings` | `allow_login_using_user_name` | Check | `0`（安装器建站自动置 `1`） | 允许除邮箱外直接使用纯用户名（`username`）登录 | 必知通用版团队账号与管理员登录依赖纯用户名，**必须保持 `1`**，误关会导致非邮箱格式用户名无法登录 | 🔴 严禁误关 |
| 26 | `Company`（单公司主档） | `default_warehouse_for_sales_return` ／ `accounts_frozen_till_date` | Link / Date | 空 | 销售退货默认入库仓 ／ 会计凭证冻结截止日 | 按当前唯一公司记录配置；设置会计冻结日后普通岗位无法修改冻结日前凭证，须经企业负责人明确拍板 | 🟡 财务/负责人核准 |
