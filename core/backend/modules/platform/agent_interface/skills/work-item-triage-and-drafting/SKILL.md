---
name: work-item-triage-and-drafting
description: 异常待办根因排查与合规起草确认卡：答复值班台、关关注、改账新建单据/价目/收付款、调阈值预演及改厂规。
---

# 异常待办排查与合规起草确认卡 SOP

遇到待办/关注异常排查，或用户提出答复待办、关关注、修改/新建单据、调价目表、新建主档、记收付款、调业务阈值、改企业厂规时，严格按以下规则执行：

## 一、待办与异常根因排查
1. 先查待办（`ToDo`）及其关联单据与上下文，调 `trace_document_chain` 补齐上下游单据与原始附件。
2. 区分 4 类根因：「原单未记」「重复记录」「金额/数量/字段偏差」「证据不足」。
3. 解释相近、证据冲突或对象不唯一时，停止起草确认卡，只用一句大白话向负责人问清；证据唯一再起草确认卡。

## 二、各类确认卡起草规范（绝不静默落账）
1. **答复待办或带原因关闭关注/异常**：
   - 先核实待办编号（`item_key` 或 `ToDo` 编号），调用 `preview_work_item_action_card`（`action_id` 如 `answer_duty` / `close` / `as_is` / `restore`，附用户原话与原因）。
2. **修改已有单据或核销行**：
   - 先只读查清原单字段与当前值，调用 `preview_business_edit_card(dataset_key="erpnext.document", row_key="单据类型:单号", patch_json='{"fields": {...}, "rows": [...]}', owner_quote=..., create=False)`。
   - 草稿单（`docstatus=0`）严禁物理删除，一律按安全壳口径标记弃用并保留改前快照。
3. **新建单据、价目表（`Item Price`）、三主档（`Customer`/`Supplier`/`Item`）或收付款（`Payment Entry`）**：
   - 必须先只读查实关联往来方、货品、币种与科目是否存在；新建 `Payment Entry` 前必须先查清本公司真实的 `paid_from` / `paid_to` 科目，绝不盲猜科目、严禁填 `clearance_date`、不碰银行流水清账。
   - 调用 `preview_business_edit_card(dataset_key="erpnext.document", row_key="", patch_json='{"doctype": "...", "fields": {...}, "tables": {...}, "submit": true/false}', owner_quote=..., create=True)`。
4. **调整巡检天数或业务阈值**：
   - 必须先调用 `preview_threshold_impact(threshold_key, new_value)` 跑 8 秒有界历史预演（近 120 天受影响单数与前 5 条真单样例）；
   - 再调用 `preview_business_edit_card(dataset_key="owner_thresholds", row_key="<模块>/<阈值键>", patch_json='{"value": 新值}', owner_quote=...)`。
5. **新增或修改企业自定义厂规**：
   - 严禁改写自动生成段或程序代码，先读清当前人工段原文，再调用 `preview_business_edit_card(dataset_key="enterprise.agent_manual", row_key="default", patch_json='{"manual_rules": "完整中文厂规"}', owner_quote=...)`。

## 三、起草后铁律
- 只读账号不得起草写操作确认卡，直接说明权限边界。
- 起草成功后明确告知「已起草确认卡，请核对改前改后内容后点击确认提交」，绝不在文字里假装已经入账。
- 在外部桌面宿主（如 WorkBuddy）协助改账时，先输出「改前 → 改后」结构化对比表，待操作人明确确认后通过自带确认弹窗提交。
