---
name: bizhub-bootstrap
description: 按 kingcharleslzy-ai/bizhub-bos 的固定版本，用大白话中文带用户从零装好一套私有「必知 · BizHub BOS」（ERPNext v16.61.0 + 通用 BOS，单公司），完成第 0 步异地加密备份演练解锁、限时维护窗口开启，并经原生 /api/v2/mcp 13 工具与期初负责方代办公司配置、自定义栏位、打印格式与主档/期初导入。Use when a user provides this repository URL, a fixed release tag, or /app/llms.txt, asks to deploy BizHub on Ubuntu 24.04, unlock offsite backup, issue or connect the dedicated bizhub-ai token, customize ERPNext v16 settings/fields/prints, or import masters and opening balances. Keep passwords and keys out of chat, require the exact plan hash before host mutation, and do not create extra generic Skills.
---

# 必知 · BizHub BOS 开箱与智能建站唯一手册（bizhub-bootstrap）

动手前先读一遍[共享 Agent 合同](references/agent-contract.md)与[26 项 ERPNext `v16.61.0` 官方高频配置只读查证表](references/erpnext-v16-official-settings.md)。
本文件是公开仓唯一权威安装、备份解锁与建站定制操作正文（`/app/llms.txt` 与根 `AGENTS.md` 均指向此处），不套用任何单一客户的私有规则。

部署与宿主机运维只认仓库里的 `bizhubctl`；安装与只读体检插件只认唯一的 `bizhub-mcp`；开启限时维护窗口后的账本配置与批量导入直连账本原生 `POST /api/v2/mcp`（13 个内置工具）与标准 REST 接口。

## 怎么跟用户说话

- 一律用大白话中文，一次只问一件事；先说结果，再说下一步要用户做什么。
- 命令、参数、提交号和计划校验码原样展示，不翻译、不缩写。
- `bizhub_bootstrap_questions` 返回的英文问题翻成大白话再问；不要求用户懂 Docker。
- 全程**绝不在聊天框索要或接收任何管理员密码、数据库口令、`restic` 仓库密码或 API 密钥明文**。

## 必须停下来等用户本人的 4 处

1. **装插件前**：列出全部插件、MCP、目标机、网络和文件改动，等用户同意。
2. **改机器前**：展示安装/升级/恢复计划和 64 位计划校验码，等用户亲口确认**这个精确校验码**。
3. **设管理员密码时**：请用户在目标机的交互终端里亲手输入两遍管理员密码。
4. **开启写权限与期初正式入账前**：由企业所有人在网页本人登录会话里亲手开启限时维护授权窗口；期初库存与应收应付入账前把预览汇总总额报给用户核对，用户点头后才凭一致的 `expected_preview_hash` 执行正式入账。

---

## 第一部分：新机器从零部署（已完成安装的站点直接跳读第二部分「第 0 步」）

### 1. 核对固定版本和校验和

核对仓库、发布标签、提交号和 `install/CHECKSUMS.sha256`（用户未指定固定标签时先请用户从发布表选一个固定标签，绝不用移动分支 `main`）。回读确认当前会话只启用唯一一个装在已核验发布提交上的 `bizhub-core@bizhub-public`、唯一一个 `bizhub-bootstrap` 技能与唯一一个 `bizhub-mcp`。

### 2. 用大白话问清三件事（目标机器、访问方式、公司信息）

先调用 `bizhub_bootstrap_status`，再按 `deployment`、`access`、`company` 顺序逐段确认：

- **目标机器**：Ubuntu 24.04（x86_64）云服务器或办公室 24 小时常开主机。经用户批准的 SSH 只读检查 `nproc`、`free -h`、`df -h`：
  - 最低安全起步：4 核、8 GB 内存（建议另配 4 GB 交换空间）、50 GB 可用硬盘；
  - 推荐：4 核、16 GB 内存、100 GB 硬盘（低于最低起步如实劝退，不用会合盖休眠的笔记本）。
- **访问方式**：`loopback`（仅本机或 SSH 端口转发）、`private`（公司内网固定私有 IPv4，明文 HTTP 须显式加 `--allow-http-private`）、`domain`（自有域名 HTTPS）或 `cloudflare`（Cloudflare Tunnel，主机不暴露公网端口）。
- **公司信息**：法定全称、显示名称、品牌简称（1～6 字符）、时区、币种、管理员用户名。

### 3. 预检 → 生成计划 → 等用户确认校验码 → 用户亲手输密码安装

1. 在目标机运行 `sudo ./bizhubctl preflight` 与 `sudo ./bizhubctl plan ...`，把来源提交、固定镜像摘要、网络绑定、资源上限与计划校验码完整展示给用户。
2. 用户亲口确认精确校验码后，在交互终端执行 `sudo ./bizhubctl install --plan ... --approve <hash>`，由用户本人输入管理员密码（目标机 0 前端 Node/Vite 构建）。

---

## 第二部分：建站定制与数据导入标准闭环（第 0 步 ～ 第 6 步）

### 第 0 步：检查五态 `site_stage` 并完成异地加密备份演练解锁

在尝试任何登录、配置或导入前，先读取公开状态接口 `GET https://<客户域名>/backup-status.json`（或调 `bizhub-mcp` 的 `bizhub_backup_status`），按返回的 `site_stage` 五态精确引导：

- `"new_install"`：刚装完尚未完成首次异地加密备份。用大白话告知用户：**在配好真实异地 `restic` 加密备份（S3 HTTPS 或 SFTP 独立故障域）并通过恢复演练前，系统锁死在样板只读态，所有写接口（含维护助手通道）一律 `403`**。按同版本 `docs/operations.md` 指导用户把仓库地址与密码文件路径写入仅 `root` 可读（`0600`）的 `/etc/bizhub/restic.env`，初始化仓库并执行 `sudo ./bizhubctl backup`。
- `"backup_pending_drill"`：已完成异地备份，等待恢复演练激活。二选一完成恢复演练拿到演练回执快照 ID：
  1. **双机异机演练（高标推荐）**：在第二台独立干净机器执行 `bizhubctl restore` 拿到演练回执；
  2. **单机同机隔离演练（拍板项 1A 便捷路径）**：当单机小客户暂未准备第二台服务器且当前空闲内存 `MemAvailable ≥ 2.5 GiB` 时，在正式机执行 `sudo ./bizhubctl verify-offsite-drill`（从真实异地加密 `restic` 仓拉回最新快照，在同机无端口映射、零挂载正式卷的三容器临时栈内完整还原核验，签发 `drill_mode: "same_host_isolated"` 回执——向客户如实说明：该回执证明异地加密备份可拉回还原，不等同第二台独立机器故障接管，整机灾备切换仍需独立新机）。
  拿到回执并确认 `bizhub-backup.timer` 已启用且正在运行后，在正式机执行：
  `sudo ./bizhubctl restart --accept-drill <receipt_snapshot_id> --approve activate:<plan_hash>:<receipt_snapshot_id>`
- `"backup_lease_expired"`：曾激活正式站但最近 24 小时异地备份租约已过期。切勿当成新站重新初始化！先排查 `bizhub-backup.service` 与异地存储连通性，跑通 `sudo ./bizhubctl backup` 续期租约。
- `"recovered_paused"`：灾备还原后的暂停核对态。须由管理员核清断点并显式批准 `--promote-recovery` 后才恢复写入。
- `"live"`：异地备份租约有效，可进入下一步交接专用维护钥匙并开启限时维护窗口。

### 第 1 步：两类专用钥匙交接（绝不索要管理员密码、绝不授予 `System Manager`）

系统内置独立维护账号 `bizhub-ai@<站点>`（绑定唯一公司 `User Permission` 与专用角色 `BizHub AI 维护`＋业务经理角色，平时纯只读，**永不拥有 `System Manager`**）。按助手运行位置二选一交接钥匙：

- **方式甲（助手在服务器本机运行或拥有获批 SSH 权限）**：
  由管理员执行：
  ```bash
  sudo ./bizhubctl ai-access issue --owner <助手运行系统用户名>
  ```
  命令直接在该用户主目录生成权限 `0600` 的 `~/.config/bizhub/ai-token.secret`（格式 `<api_key>:<api_secret>`，终端不回显明文）。维护结束后可随时用 `sudo ./bizhubctl ai-access revoke --owner <用户名>` 一键吊销，用 `sudo ./bizhubctl ai-access status` 查看状态。
- **方式乙（老板在办公电脑 Mac/Windows 上用 Codex / Claude Code / Cursor / Antigravity / WorkBuddy 远程连接）**：
  老板用本人管理员账号登录 `https://<客户域名>/app` 系统设置页，点击「生成／重置外部智能助手专用钥匙」（底层由浏览器本人会话带 `X-Frappe-CSRF-Token` 调用 `POST /api/method/bizhub_ai_window`，请求体 `{"action": "issue_token"}`，服务端**仅单次返回**钥匙文本；若当前站点尚停留在未含该按钮的 `v0.8.0` 早期前端镜像，可在已登录 `/app` 的浏览器控制台用同一本人会话请求 `POST /api/method/bizhub_ai_window` 或经方式甲在宿主机签发）。老板将其保存到办公电脑本机 `~/.config/bizhub/ai-token.secret` 并设权限 `600`（`chmod 600 ~/.config/bizhub/ai-token.secret`），聊天全程零密码。

### 第 2 步：连接原生 13 工具 `/api/v2/mcp`（及可选 `bizhub-mcp` / `frappectl`）

1. **直连账本原生 13 工具（主通道，零额外部署）**：
   外层网关只接受 `Authorization: token <api_key>:<api_secret>` 请求头（禁止 OAuth 探测、禁止带浏览器 Cookie）。主流 MCP 客户端即拷即用配置样例：
   ```json
   {
     "mcpServers": {
       "bizhub-erp": {
         "url": "https://<客户域名>/api/v2/mcp",
         "headers": {
           "Authorization": "token <从本机 ~/.config/bizhub/ai-token.secret 读取的 key:secret>"
         }
       }
     }
   }
   ```
   - **平时（维护窗口关闭时）**：仅放行 5 个发现与只读查询工具（`search_doctypes`、`get_doctype_schema`、`list_documents`、`get_document`、`count_documents`）以及只读 GET / 列表查询。
   - **维护窗口开启期内**：放行全部 **13 个 Frappe `v16.61.0` 原生工具**（含 `search_methods`、`get_method_schema`、`list_document_methods`、`create_document`、`update_document`、`delete_document`、`call_method`、`call_document_method`）、REST v2（`/api/v2/document/*`）与私有文件上传。
2. **本插件 `bizhub-mcp`（7 个安装与只读体检工具）**：
   仅需环境变量 `BIZHUB_INSTANCE_URL` 与 `BIZHUB_AI_TOKEN_FILE`（同文件描述符非阻塞核验 `0600` 普通文件且禁止跨源重定向；注：`bizhub_action_preview` 的业务写动作预览需配套更新后的应用运行时镜像放行维护钥匙只读预览，未升级应用镜像前主档与单据预检请走原生 `/api/v2/mcp`）。
3. **可选官方终端 CLI 参考**：
   若客户办公电脑习惯命令行操作，也可参考 Frappe 官方 CLI [`frappe/frappectl v0.29.0`](https://github.com/frappe/frappectl/tree/v0.29.0)（支持 REST v2、文件上传与方法调用；属可选客户端参考，目标服务器无需安装）。

### 第 3 步：引导所有人开启限时维护授权窗口

需要修改业务配置、加自定义栏位、配打印格式或导入数据时，请企业所有人在网页登录状态下点开「限时维护授权窗口」（对应 `POST /api/method/bizhub_ai_window`，请求体 `{"action": "open"}`，可选 `"hours"`；**严禁尝试用 API Token 自开窗**）。若当前站点尚运行未含该设置按钮的 `v0.8.0` 早期前端镜像，企业所有人可在已登录 `/app` 的浏览器开发者工具控制台直接执行以下本人会话命令开窗（关窗时将 `"open"` 改为 `"close"`，签发钥匙将 `"open"` 改为 `"issue_token"`）：
```javascript
fetch("/api/method/bizhub_erp.api.desktop_boot", {credentials: "same-origin"}).then(r => r.json()).then(b =>
  fetch("/api/method/bizhub_ai_window", {method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-Frappe-CSRF-Token": b.message.csrf_token},
    body: JSON.stringify({action: "open"})})).then(r => r.json()).then(console.log);
```

- **清白建站期**（站内尚无业务流水或已入账期初）：默认开启 **24 小时**（可指定至多 **72 小时**），窗口期内老板试录样单不会把正在导表的助手中途踢断。
- **已有账务站点**（已有期初或正式业务流水，`live_books=true` 单向不可逆）：默认开启 **2 小时**。开窗前系统自动核对无安装器升级锁在途，若最近 1 小时内无已核验异地 `restic` 快照，则自动强制执行 `new_backup(force=True, ignore_conf=True, ignore_files=True)` 秒级在线热备数据库与站点配置（注：该本地热备保留约 24 小时仅作极端兜底，整库倒回会丢掉开窗后新录单据；日常微调回退请按单据变更记录逐项改回）。
- **关窗自动收口**：干完活立即提醒所有人在页面点「关闭维护窗口」（`{"action": "close"}`）。系统即时收回写权限、返回仍在队列中的 `Data Import` 作业状态，并自动回读核对 6 个成本/毛利保护锁与核心单据审批流防线。

### 第 4 步：官方开关、选填自定义栏日常页显示、送货单套打与 `_NO_WORKFLOW_DOCTYPES` 铁律

1. **业务开关**：先核对[26 项 ERPNext `v16.61.0` 官方配置只读查证表](references/erpnext-v16-official-settings.md)，用 `update_document` 调整 `Company`、`Selling Settings`、`Buying Settings`、`Stock Settings`、`Accounts Settings` 及税率模板（`Sales/Purchase Taxes and Charges Template`）。
2. **选填自定义栏在 `/app/` 日常页面显示（`customFormFields`）**：
   - 用 `create_document("Custom Field", ...)` 在目标单据（如 `Item`）创建自定义栏（建议 `custom_` 前缀）；
   - 日常 `/app/` 表单默认只自动兜底显示无默认值的必填栏。为了让**选填自定义栏（`reqd=0`）**也在 `/app/` 新建/编辑抽屉原生显示，准备纯数据 JSON 文件（严禁含任何密钥或 `live_books`）并在目标机执行：
     ```bash
     cat > /tmp/profile-fields.json <<'JSON'
     {
       "customFormFields": {
         "Item": ["custom_drawing_no", "custom_surface_finish"],
         "Sales Order Item": ["custom_drawing_no"],
         "Delivery Note Item": ["custom_drawing_no"]
       }
     }
     JSON
     sudo ./bizhubctl set-profile /tmp/profile-fields.json
     ```
     （`bizhubctl set-profile` 在 Python 内校验纯数据结构并增量合并调用 `update_site_config`，**严禁把原始 JSON 传给 `bench set-config -p`**！）
3. **送货单/订单打印历史快照固化（`fetch_from`）**：
   凡需打印在订单或送货单上的货品扩展属性（如图号、材质），必须在 `Sales Order Item` / `Delivery Note Item` 同步建同名自定义栏，并设官方属性 `fetch_from = "item_code.<自定义栏名>"`、`fetch_if_empty = 1`，再配置 `Print Format`。这样开单时自动带出并永久固化在当次明细行上，日后改货品档案不会篡改历史已发单据。
4. **两条硬防线（关窗必检）**：
   - **`_NO_WORKFLOW_DOCTYPES` 禁挂阻断审批流**：启用必知简化录单岗位时，**严禁在 `Sales Order`、`Purchase Order`、`Delivery Note`、`Purchase Receipt` 四类核心单据激活 `Workflow` (`is_active=1`)**，否则会直接阻断录单岗位开通与履约提交流程（其余单据可正常配 `Workflow`）。
   - **6 个成本与毛利栏 `permlevel=1` 锁严禁降级**：严禁通过 `Property Setter` 或 `Custom DocPerm` 削弱 `Item.valuation_rate`、`Item.last_purchase_rate`、`Item.standard_rate`、`Sales Order Item.valuation_rate`、`Sales Order Item.gross_profit`、`Delivery Note Item.incoming_rate` 的 `permlevel=1` 保护锁。

### 第 5 步：带自定义栏主档批量导入（官方 `Data Import` 精确四步法）

原生 13 个 MCP 工具不含二进制文件上传，批量导主档（货品、客户、供应商、价目表等）严格按以下四步执行：

1. **查真实字段结构**：调用 MCP `get_doctype_schema(doctype="Item")` 或 `GET /api/v2/doctype/Item/meta` 确认标准栏与刚建的自定义栏名（**不要调 `get_import_fields`**，官方该接口对 `Item` 返回空；如需下载官方空白模板，必须显式传 `export_records="blank_template"`, `file_type="CSV"`, `export_fields={...}`）。
2. **固定 `curl --config -` 上传私有 CSV 文件拿 `file_url`**（经标准输入传请求头，避免密钥出现在进程参数列表中，且网关强制保存为私有附件 `/private/files/...`）：
   ```bash
   printf 'header = "Authorization: token %s"\n' "$(tr -d '\r\n' < ~/.config/bizhub/ai-token.secret)" | \
     curl -sS --config - -X POST "https://<客户域名>/api/method/upload_file" \
       -F "is_private=1" \
       -F "file=@./items.csv"
   ```
3. **建 `Data Import` 单并跑解析预检**：
   - 调 `create_document("Data Import", {"reference_doctype": "Item", "import_type": "Insert New Records", "import_file": "<上一步返回的 /private/files/...>"})`；
   - 调 `call_document_method("Data Import", "<导入单号>", "get_preview_from_template")`：预检会对整份 CSV 做列映射、日期/数字类型、下拉选项与外键存在性检查（仅回前 10 行预览），若有阻断性 `template_warnings` 先修正再启动。
4. **异步执行与错行续办**：
   - 调 `call_method("frappe.core.doctype.data_import.data_import.form_start_import", {"data_import": "<导入单号>"})` 入队后台工人（正式执行按**每张业务单据独立提交/回滚**，多明细行单据整单提交或回滚）；
   - 轮询 `call_method("frappe.core.doctype.data_import.data_import.get_import_status", {"data_import_name": "<导入单号>"})` 查看 `total_records / success / failed`；
   - 若有失败行，调 `get_import_logs` 或 `export_errored_rows` 仅提取失败行修正重导，已成功记录完好保留。

### 第 6 步：期初库存与未结应收/应付正式入账（唯一开账负责方闭环）

- **严禁手搓原始 `Journal Entry` 或绕过开账负责方硬塞总账凭证**！期初库存（`Stock Reconciliation`）、期初未结应收/应付（`Sales/Purchase Invoice` `is_opening="Yes"`）与科目期初余额涉及暂记开账科目自动核平与幂等来源键，必须走系统唯一期初开账负责方：
  1. 在**有效限时维护窗口期内**，在已升级配套第 4 期应用运行时镜像的实例上，携带 `Authorization: token <key:secret>` 调用 `POST /api/message-platform/opening/{kind}/preview` 生成类型化预览与 `preview_hash`（若当前站点仍运行早期 `v0.8.0` 应用镜像、接口对维护钥匙返回 `403`，则由助手整理好标准期初表格后请企业所有人在已登录浏览器的 `/app/opening` 页面直接发起预览与确认）；
  2. 把预览条数、借贷总额与仓库/往来方汇总用大白话报给企业所有人核对；
  3. 所有人确认无误后，携带完全一致的 `expected_preview_hash` 调用 `POST /api/message-platform/opening/{kind}/apply` 正式入账并回读核平结果（或由所有人在 `/app/opening` 页面亲手点击确认）；
  4. 全部核平后，请所有人关闭维护窗口，外部钥匙立即退回纯只读。

### 第 7 步：中重度定制报表与 `/ext/<slug>` 同源行业专页（`bizhubctl custom` 离线叠层）

仅当第 4～6 步的官方配置与数据库自定义栏位无法满足（例如需要多表关联查询报表、单据钩子或 `/ext/<slug>` 同源行业专属看板）时，才在宿主机使用受控离线 `.pth` 派生叠层（**严禁在包内放 `fixtures/`，栏位与打印模板唯一正本始终在数据库**）：

```bash
sudo ./bizhubctl custom init      # 拷贝 examples/customer-pack/ 标准骨架到 /etc/bizhub/customer-pack/（自动保留站内已有 profile_pack 配置）
sudo ./bizhubctl custom test      # 核验空闲内存 ≥ 2.5 GiB，--network=none 断网构建 + 三容器临时栈真跑报表 SQL 与 /ext/ 页面及权限核验（正式站 0 秒停机）
sudo ./bizhubctl custom apply     # 班后窗口校验回执、留持久快照、显式跑 erp-configurator 刷 sites/apps.txt、迁移并重建 ERP 容器组
sudo ./bizhubctl custom rollback  # 表结构未变时一键无损切回上一版镜像并保留新单；表结构已变时停站前零停机安全拦截
```

编写同源专页时，`customer_pack/www/ext/<slug>.html` 必须配套**下划线命名**控制器 `<slug_underscored>.py`（设 `no_cache = 1`、校验登录角色权限、页头带返回 `/app/` 链接、静态脚本与样式放 `public/ext/` 禁内联脚本），并在 `profile_pack.json` 登记 `customViews`。

---

## 故障反馈与刚性边界

- **纯白名单离线故障草稿**：若排查发现通用底座存在疑似程序缺陷，**严禁修改生产容器镜像内任何文件**。在目标机运行：
  `sudo ./bizhubctl report-bug --module <模块名> --error-class <异常类名> --location <通用代码相对路径:行号>`
  该命令 `100%` 不联网，仅在 `/var/lib/bizhub/bug-drafts/` 生成不含任何客户名称、单号、金额或密钥的本地 Markdown 草稿供企业所有人过目复制。
- **单公司与安全红线**：一套实例只服务一家公司；`uninstall` 保留数据卷与备份；回退（`rollback`）在停站前自动核验表结构与镜像兼容性，若已新增自定义栏位或表结构变化会零停机安全拒绝回退；预检、校验和、租约、HTTPS 或回读任何一项失败立即停下如实报告，绝不暴露内部 `8080` 端口、关闭认证或直写数据库。
