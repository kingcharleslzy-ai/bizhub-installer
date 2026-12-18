# 客户侧智能助手演进指南（Customer Agent Evolution Guide）

本文档说明客户自己的外部智能助手（Codex、Claude Code、Cursor、Antigravity、WorkBuddy 等）如何在不把生产系统变成“随意自我篡改环境”的前提下，安全代办建站配置、数据导入与受控扩展。

基础权限与客户隔离规则以插件内的[共享 Agent 合同](../plugins/bizhub-core/skills/bizhub-bootstrap/references/agent-contract.md)和唯一操作正文 [SKILL.md](../plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md) 为准。

## 核心演进原则（原生权限分级、显式开放业务、单写入口）

- **网关只守“是否已开放业务”，权限 100% 交回 ERPNext 原生账号分级**：外层网关只核验 `site_stage`；管理员显式开放业务（`site_stage: "live"`）后，备份新旧不再拦写，**老板/管理员的外部智能助手直接使用标准 ERPNext 开发者/管理员账号的原生 API 密钥（文件权限 `0600`，聊天框零密码，拥有全权）**，其他员工使用各自**员工账号**的原生 API 密钥（天然受限于员工自身 ERPNext 角色与单据权限）。改重大系统配置或大批量导入前，建议先跑一次 `sudo ./bizhubctl backup` 备份。
- **高危运行期边界不松口**：服务端动态脚本 `server_script_enabled` 永久锁死关闭；生产运行期禁止 `pip` 在线安装或热挂载未审目录；日常配置后仍须核对 6 个成本/毛利字段 `permlevel=1` 保护锁与四类核心履约单据禁挂阻断性 `Workflow`。
- **确认与留痕不可省**：管理员显式开放业务、核对期初余额汇总并凭一致的 `expected_preview_hash` 入账、以及切换 `customer-pack` 定制镜像，均须由企业所有人知情确认并留存正式回读证据。

---

## 先爬最小定制梯子（能用配置绝不发代码包）

每次接到客户需求，按从轻到重的顺序停在最靠前能解决的一级：

| 级别 | 适用场景 | 交付载体与生效方式 |
| --- | --- | --- |
| **第 0 级：标准开关与税率仓库** | 改默认价目表、超收超发容差、负库存开关、税率模板、仓库层级或中文词条 | 管理员/开发者钥匙调原生 `/api/v2/mcp` 更新官方单例设置或主档，正本在数据库 |
| **第 1 级：自定义栏位与打印套打** | 单据加选填/必填业务栏位、送货单/订单打印模板、`fetch_from` 历史快照固化 | 原生 `/api/v2/mcp` 建 `Custom Field` / `Property Setter` / `Print Format`；选填栏通过 `bizhubctl set-profile` 登记 `customFormFields` 在 `/app/` 日常页显示 |
| **第 2 级：主档与期初批量导入** | 导入几百条货品、客户、供应商、价目表及期初库存、未结应收应付 | 主档走官方 `Data Import` 异步逐单提交与错行导出续办；期初走唯一开账负责方预览核对总额后入账 |
| **第 3 级：定制报表与 `/ext/` 专页** | 多表关联只读报表、轻量单据校验钩子、极少数全新自定义单据或 `/ext/<slug>` 同源行业专属看板 | 宿主机 `/etc/bizhub/customer-pack/`，经 `bizhubctl custom init -> test -> apply` 离线 `.pth` 派生镜像与三容器隔离真 SQL 烟测后班后切换 |

不要为了加一个字段去打代码镜像，不要在 `customer-pack` 里导出 `fixtures/`（避免下次迁移覆盖老板在数据库微调的选项），也不要额外部署第三方 MCP 进程。

---

## 从客户手头最急的一件事开始，一次只问一个问题

新装好的系统是空白账本很正常：

1. **先过第 0 步开放业务**：读取 `GET /backup-status.json` 检查 `site_stage`。若还是 `"new_install"`，请管理员确认计划校验码后执行 `sudo ./bizhubctl restart --open-business --approve open-business:<plan_hash>`（不用先配异地备份、不用先做恢复演练；本机每晚备份随之自动开启）。异地备份和恢复演练是之后按需补的事，见 [运维手册](operations.md)。
2. **问清最先要用起来的一件事**：例如“先把常用货品和客户导进去”“先试开一张销售订单调好送货单打印格式”或“把截至月底的库存和未收未付款录入期初”，一次只问一个缺失事实。
3. **预览 → 核对 → 执行 → 正式回读**：改重大配置或大批量导入前建议先执行一次 `sudo ./bizhubctl backup`；主档导入用 `get_preview_from_template` 预检列映射和外键，错行用 `export_errored_rows` 单独修补重导；期初库存和应收应付把预览汇总报给客户点头后才调 `apply`，做完当场回读总账与业务单据核平。

---

## 第 3 级 `customer-pack` 受控演进闭环

当第 0～2 级确实无法覆盖（如客户需要专属「外协排程看板」页面与聚合报表）时，严格走以下闭环：

1. 执行 `sudo ./bizhubctl custom init` 初始化 `/etc/bizhub/customer-pack/`（自动保留站内已有 `bizhub_profile_pack` 参数）。
2. 在包内编写自定义报表（`execute()` 显式核角色、唯一公司且不暴露受保护成本列）与 `www/ext/<slug>.html` ＋ 下划线控制器 `<slug_underscored>.py`（`no_cache = 1`、核权限、顶栏附「← 返回工作台 `/app/`」、静态资源放 `public/ext/`），并在 `profile_pack.json` 登记 `customViews`。
3. 执行 `sudo ./bizhubctl custom test`：离线 `--network=none` 打出 `.pth` 派生镜像，在共用三容器临时栈内灌入正式库栏位结构、真跑报表 SQL 与页面渲染及未登录拦截测试；报错当场修正重测，正式站零停机。
4. 班后空闲窗口执行 `sudo ./bizhubctl custom apply` 切换上线并回读健康状态与成本锁；如需回退，表结构未变时执行 `sudo ./bizhubctl custom rollback` 即可无损切回上一版镜像并保留全部新单。

---

## 晋升回通用底座的判断标准

客户定制能力只有同时满足以下条件时，才可脱敏提炼进公开通用底座（否则留在客户自己的 `/etc/bizhub/customer-pack/`）：

- 至少两家不同行业或不同公司的真实场景可直接复用同一契约；
- 代码与文档不含任何真实企业名称、产品词、人员、路径、凭据、域名或固定公式；
- 差异完全由纯数据参数表达，不按公司名称写分支；
- 异常路径默认安全关闭（fail-closed），卸载或回退不丢任何已入账业务事实。
