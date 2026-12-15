# 私有扩展与只读安全边界（Read-only & Offline Overlay Boundary）

## 核心原则（始终保留的三条硬底线）

1. **通用核心只读不动**：公开基础镜像与通用核心代码由固定发布提交钉死，任何客户私有定制都不得直接修改正在运行的通用容器文件。
2. **生产运行期严禁热挂载任意未审目录**：Python 模块导入不是安全沙箱。生产环境不接受运行期 `pip` 在线安装、不接受热挂载未审代码目录、不接受任意外部脚本注入，服务端 `server_script_enabled` 始终锁死为关闭。
3. **原生账号与角色分级隔离**：内置机器服务号仅绑定最小只读或收件职责并拒绝浏览器会话复用；外部智能助手直接走 ERPNext 原生账号体系分级——老板/管理员使用开发者/管理员账号原生 API 钥匙拥有全权，普通员工使用员工账号原生 API 钥匙天然受限于员工自身角色权限。

---

## 两条标准定制路径（按改动轻重分级）

### 路径一：七成常见配置与数据导入（零代码包，走官方原语＋原生账号分级）

公司参数、单据选填/必填自定义栏（`Custom Field`）、打印套打（`Print Format`）、字段带出属性（`Property Setter` `fetch_from`）、非核心履约单据审批流、词条翻译与 CSV 主档批量导入，**一律以数据库为唯一正本，不打包进代码镜像**：

1. 先完成异地加密备份恢复演练核验，确保 `GET /backup-status.json` 处于 `site_stage: "live"` 有效租约；改重大配置或大批量导入前，建议先跑一次 `sudo ./bizhubctl backup`。
2. 老板/管理员的外部智能助手凭开发者/管理员账号的 `0600` 原生钥匙直连账本原生 `POST /api/v2/mcp`（全部 13 个内置工具）、REST v2 与文件上传 `/api/method/upload_file`（员工账号连接同一入口则天然受 ERPNext 员工角色权限约束）。
3. 需在日常 `/app/` 新建与编辑抽屉展示选填自定义栏时，通过 `sudo ./bizhubctl set-profile <file.json>` 在 Python 内校验纯数据非密钥结构后增量写入 `bizhub_profile_pack`。
4. 配置完成后回读核对 6 个成本与毛利栏位的 `permlevel=1` 保护锁以及四类核心履约单据无阻断性审批流。

### 路径二：中重度定制报表与 `/ext/<slug>` 同源专页（`customer-pack` 离线 `.pth` 派生叠层）

当企业确实需要多表关联查询报表、单据校验钩子、全新自定义业务单据或 `/ext/<slug>` 同源行业专属看板时，走宿主机受控离线派生镜像流程，**严禁在 `customer-pack` 内放置 `fixtures/`（避免升级迁移覆盖数据库现有栏位配置）**：

1. **初始化标准骨架**：
   ```bash
   sudo ./bizhubctl custom init
   ```
   从仓库 `examples/customer-pack/` 拷贝纯静态骨架到 `/etc/bizhub/customer-pack/`，并自动合并保留站点已有的 `bizhub_profile_pack` 配置，绝不冲掉既有参数。
2. **编写报表与同源专页**：
   - `pyproject.toml` 保持 `dependencies = []`（零外部在线依赖）；
   - 自定义报表在 `execute()` 内显式核验登录身份、角色、唯一公司范围，严禁输出受保护成本列；
   - 同源专属页面放在 `customer_pack/www/ext/<slug>.html`，配套**下划线命名**的 Python 控制器 `<slug_underscored>.py`（显式声明 `no_cache = 1` 并核验角色权限，页头保留返回 `/app/` 链接，静态脚本与样式放在 `public/ext/`，严禁内联脚本，目标机零 Node/Vite 编译）；
   - 在 `profile_pack.json` 登记 `customViews`（含 `view_id`、`title`、`route_path: "/ext/<slug>"`、`nav`、`permissions`、`sources`）与可选 `customGlossary`（上限 4,000 字，仅用于只读问答参考）。
3. **100% 断网构建与三容器隔离真 SQL 烟测（正式站零停机）**：
   ```bash
   sudo ./bizhubctl custom test
   ```
   - 先核验宿主机空闲内存 `MemAvailable ≥ 2.5 GiB`（不足则无损退出，保护白天正式业务）；
   - 使用内置锁死模板执行 `docker build --network=none`，写入一行 `customer_pack.pth`、挂载静态资源链接并预编译字节码，生成 `bizhub-erp-custom:<core12>-<pack12>`；
   - 启动无固定容器名、纯内网、零端口映射的共用三容器隔离临时栈（`db` + `redis-cache` + `erp`），从正式库单向导出无业务数据的栏位结构灌入空白测试库，执行安装与迁移，**真实调用 `query_report.run` 跑通全部自定义报表 SQL、渲染全部 `/ext/<slug>` 页面并校验未登录访问拦截**；
   - 验证通过后归档镜像包至 `/var/lib/bizhub/custom-releases/<core12>-<pack12>/` 并签发绑定摘要的测试回执。
4. **班后窗口切换与 `effective_erp_image()` 单点收口**：
   ```bash
   sudo ./bizhubctl custom apply
   ```
   核验测试回执匹配且无在途导入作业后，停写留存持久快照，通过 `effective_erp_image()` 统一更新运行环境，**显式运行一次 `erp-configurator` 刷新并核验 `sites/apps.txt` 包含 `customer_pack`**，完成单容器安装迁移与参数写回后重建启动全部 ERP 服务容器并回读成本保护锁。日常核验、重启、快照备份、异机恢复与常规无表结构升级均通过同一 `effective_erp_image()` 识别派生镜像身份。
5. **诚实两档回退**：
   ```bash
   sudo ./bizhubctl custom rollback
   ```
   - **第一档（表结构未变）**：停站前核验表结构摘要一致且无新增自定义单据类型，切回上一版镜像并显式刷新 `sites/apps.txt`，期间新录业务单据 100% 保留；
   - **第二档（已变更表结构）**：在停站前零停机直接拦截，提示管理员按“尚未录新单走持久快照恢复、已录新单走向前发修复包”安全处置。

---

## 应用运行时只读扩展模块契约（`BIZHUB_EXTENSION_MODULES`）

若独立评审的派生运行时镜像通过 `BIZHUB_EXTENSION_MODULES` 声明只读扩展模块，仍须遵守固定导入名（不接受路径或 URL）、仅暴露只读 `GET`/`HEAD` 路由、`formal_writer=none` 且由核心统一施加管理员认证；任何校验失败直接阻断启动，绝不静默半开。

## 刚性停止条件

凡遇到要求绕过备份租约、开启服务端动态脚本、直写业务数据库、在目标机在线拉包编译、暴露内部容器端口或绕过唯一写账负责方的请求，必须立即停下拒绝，走正式评审流程解决。
