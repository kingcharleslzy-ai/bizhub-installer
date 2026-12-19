# Changelog

## 未发版（main）

- **开箱不再卡在恢复演练。** 装完由管理员显式批准一次（`restart --open-business --approve open-business:<plan_hash>`）即可登录录入；新站给 72 小时宽限，截止时间写进安装状态并在 `/backup-status.json` 显示，重启不重置。
- **备份断了只提醒、不拦写。** 取消“异地备份租约过期只读降级”；宽限过后异地备份 72 小时没成功（或本机备份失败），公开状态 `status` 置为 `failed` 让管理页挂红条，并给值班台落一条“备份提醒”待办。收件与值班台服务号不再看任何备份租约，只在停站维护或未开业时关闭。
- **补齐正式态每晚本机备份。** 开放业务时自动装好并启用 `bizhub-backup.timer`（运维自写的同名定时器不动）；每次备份先在本机留一份官方 `bench backup --with-files` 备份集（默认保留 7 份，可在 `/etc/bizhub/backup.env` 改目录与份数），配了 `/etc/bizhub/restic.env` 就把同一份再加密上传异地。
- **三个状态分开显示。** `bizhubctl status` 与 `/backup-status.json` 分列本机备份、异地上传、恢复演练；`verify-offsite-drill` 成功后自动记进状态并给出大白话结果说明，`--accept-drill` 旧入口保留兼容。
- **外部 AI 能读到账本自带的通用技能。** 只读查询账号经 `/api/v2/mcp` 可调官方 MCP 的 `skills/list`、`skills/get`、`resources/list`、`resources/read`、`resources/directory/read`；只读工具与只读方法名单不变。
- **宿主设了代理也能装。** 安装器本机与容器自检请求一律不走宿主 HTTP 代理（以前免代理名单写网段时会被送进代理返回 502）；拉镜像等外网请求不受影响。
- **零私有词扫描少误伤。** 两个三字母材料词键改为整词匹配（前后不紧邻 ASCII 字母或数字才算命中），常见英文词里碰巧含这几个字母不再误报；其余键照旧按子串拦截。
- **企业配置认两个新开关。** `set-profile` 可写 `enabledBlocks`（业务块按需显示，不写等于全开）和 `scanDirectSubmit`（扫码直提，不写按关）；名单明确列出 `hr` 时顺带装 ERPNext 官方人事应用，只装不卸。
- **安装器认两种镜像来源。** 除原有的外部构建来源外，也认本仓官方 `generic-images.yml` 在主线或版本标签上的构建，运行时依赖锁新旧名二选一；本版仍用原来的镜像清单，换源在后续版本做。
- **端到端脚本的私有词比对与其他三处同口径。** 两个材料词按整词判，其余键照旧按子串拦截。
- **桌面端换成成熟的打包与更新组件。** 弃用已停更的 Squirrel 和自写更新器，改用 electron-builder（Windows NSIS 安装包、macOS dmg/zip）加 electron-updater；显示名和应用标识不变，老用户不用重新登录。发布时继续附老格式 `desktop-update.json`，0.1.37 可一键升到新安装包，新安装包会先静默卸掉旧 Squirrel 程序。桌面工作流收成一条，只用 GitHub 官方托管机。
- **通用底座源码真开源，三镜像改由本仓自己构建。** 后端、前端、账本扩展包与构建配方放进 `core/`（上游单向导出）；`generic-images.yml` 只在 GitHub 官方托管机上构建三镜像，清单与三镜像各带来源证明并当场验签。
- **安装器切到本仓镜像来源。** 镜像清单、钉死摘要、来源提交（`ab3337d6450f`）换成本仓运行 `50437855359` 的产物，底座 Frappe 16.67.0 / ERPNext 16.64.0 / HRMS 16.61.0；零私有词检查删掉“清单可写私有构建仓名”的过渡例外。

## v0.9.0

公开正式通用版 `v0.9.0`。三件通用镜像从最新精修主线一次重打并按 `@sha256:` 固定摘要从公开 GHCR 匿名增量拉取，同源于通用底座提交 `5f35bf867411`（完整提交号 `5f35bf8674112d143c0c28000ebc2546657309e7`），镜像来源清单 `install/manifest.json` 的 SHA-256 为 `79070b3dd0f54f6e1c76c6e8c8f99716739c350615dfc0b924c9a435c33fc8b3`，随本版一起由 GitHub 制品证明签名。

**亮点**

- **全站电脑端视觉精修与对齐收口。** 电脑网页端全站共用组件、表格字号间距、操作栏、状态标签与卡片边线统一精修对齐，常用页面视觉层级更清晰。
- **通用底座薄壳化与原生单据编辑。** 卸掉多余自造中间壳，回归 ERPNext 原生单据、字段与打印链路，内置 26 项官方设置只读对照索引，优先用账本自带标准开关和角色配置解决企业需求。
- **外部 AI 引导开账与原生成员分级账号权限。** 提供 `/app/llms.txt` 公开只读引导索引；完成异地加密备份恢复演练解锁后，外部 AI 直连原生 `POST /api/v2/mcp` 与 `POST /api/bots/mcp`，100% 交回 ERPNext 原生账号与岗位角色分级控权（老板/管理员账号拥有全权，员工账号按岗位受限，定制利润与成本报表按财务/管理员角色隔离），彻底移除网关越权手工白名单与限时维护窗口外壳。
- **彻底拆除通用版硬配额与过度安全审查重壳。** 移除每日调用次数、单并发排队、本地用量双账本死锁等自造硬配额限制（保留非阻塞软统计与防死循环轮数护栏），恢复站内总管快模型、长对话工具结果压缩与录入工作台拍照/语音/文本智能预填。
- **多工人并存、国内模型直连与官方数电票畅通解析。** 支持单机按需同时开启多渠道收件（企业微信、飞书、钉钉、IMAP 邮箱）、自动读单与云端值班，解绑老微信群强锁，支持客户直连 DeepSeek / Kimi / 通义千问等国内大模型接口并恢复通用值班台只读查账与第一级数据配置待办处理能力；外来文件解析完整兼容国家税务局官方数电票内嵌税务 XML 的 PDF、常规 Excel/WPS 表格与高像素手机拍单照片。
- **老板专属跨表只读 SQL 与上线后 72 小时备份宽限只读降级。** 安装与扩展升级时自动为物理只读数据库小号动态授予业务主表、明细子表及定制业务表只读权限（硬排除认证、会话与薪酬隐私表）；首次上线前仍须通过异地加密备份恢复演练（支持 SFTP 自定义端口与常见 restic 远端仓库），已上线站点备份租约放宽至 72 小时宽限期（满 24 小时顶栏提醒，超 72 小时仅拦写新账、照常放行登录与只读看账导出）；消除维护中断永久锁死状态，支持重启/升级/备份自愈恢复；内网模式放行异地组网网段（`100.64.0.0/10`、`fc00::/7`）并自动适配局域网 HTTP 登录凭证。
- **同机隔离恢复演练、离线 `.pth` 私有扩展叠层与跨表结构升级快照保护。** 支持在空闲内存充足（`>= 2.5 GiB`）的同机三容器隔离栈中做异地恢复演练、定制扩展包自检与跨表结构升级预演，中断或失败时可从持久冻结快照确定性还原。
- **桌面端固定简体中文。** 桌面客户端界面与原生菜单默认语言固定为简体中文（`zh-CN`）。

**三镜像固定摘要清单**

| 组件 | 公开镜像固定地址（`registry_ref`） | 清单摘要（`oci_digest`） | 配置摘要（`config_id`） |
| --- | --- | --- | --- |
| `erp`（账本） | `ghcr.io/kingcharleslzy-ai/bizhub-erp@sha256:6b244cb85cceee68f5d6e8fa397d27fc50ef21ff34fd5b0e4e6f274a6a188c43` | `sha256:6b244cb85cceee68f5d6e8fa397d27fc50ef21ff34fd5b0e4e6f274a6a188c43` | `sha256:da62a72182d1c15f4f0f62bb4bf97c22558191f1a2c70ac8f93ed78b3b7deeb5` |
| `runtime`（通用运行时） | `ghcr.io/kingcharleslzy-ai/bizhub-generic-runtime@sha256:8cd531074ebb90f5b1bfd4399b55d65f193ef40449b923304565eb7898514e5b` | `sha256:8cd531074ebb90f5b1bfd4399b55d65f193ef40449b923304565eb7898514e5b` | `sha256:58ea80841c6ba6dfd18d101f9cdc170afd2e340d7926232ce96867fba4e4a771` |
| `edge`（网页入口） | `ghcr.io/kingcharleslzy-ai/bizhub-generic-edge@sha256:981a97fa63d6f0b5d9f10c51419660573d604082a0b3221ee3228b78267078d8` | `sha256:981a97fa63d6f0b5d9f10c51419660573d604082a0b3221ee3228b78267078d8` | `sha256:4cbb325c325e51ced2a5c20b54fa5808dd3420b091bd88f01712b1c2e98f88b7` |

**核验方法**

```bash
git checkout v0.9.0
python3 scripts/verify_checksums.py
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml
```

**已知限制**：值班工人仍须在异地备份和恢复演练解锁访问之后再开启；桌面客户端与手机 App 仍是内测；`v0.8.0`、`v0.3.0` 及各历史预览版标签照旧保留。

**Highlights (English)**

- Generally available generic release `v0.9.0` ("必知 · BizHub BOS v0.9.0"). All three images (`bizhub-erp`, `bizhub-generic-runtime`, `bizhub-generic-edge`) are rebuilt in lockstep from generic core commit `5f35bf867411` (`5f35bf8674112d143c0c28000ebc2546657309e7`) and pulled anonymously from public GHCR by immutable `@sha256:` digest. Attested `install/manifest.json` SHA-256: `79070b3dd0f54f6e1c76c6e8c8f99716739c350615dfc0b924c9a435c33fc8b3`.
- Site-wide desktop web visual polish, thin-shell generic core with native ERPNext document editing, 26-item ERPNext v16 official settings reference index, `/app/llms.txt` onboarding, and 100% native ERPNext role-scoped permissions across `/api/v2/mcp` and `/api/bots/mcp`.
- Full removal of artificial hard daily/concurrency quota shells and over-restrictive gateway whitelists: restores fast auxiliary supervisor routing, long-turn tool compression, AI entry prefill, multi-worker coexistence (`channel_intake`, `generic_reader`, `cloud_duty_desk`) with direct domestic LLM keys, official Chinese e-invoice embedded-XML PDF & Office spreadsheet parsing, owner-scoped cross-table read-only SQL (`bizhub_ai_ro` across main, child, and custom business tables), 72-hour live backup lease grace with read-only degradation, self-healing `maintenance_interrupted` recovery, and CGNAT/ULA private mesh networking.
- Same-host isolated 3-container encrypted offsite restore drill (`>= 2.5 GiB` free RAM guard), offline `.pth` customer-pack overlay with role-isolated cost reports, cross-schema upgrade rehearsal with persistent frozen snapshot restore, and desktop client locale pinned to Simplified Chinese (`zh-CN`).

## v0.8.0

首个正式通用版。本版起品牌为「必知 · BizHub BOS」，安装器只认新仓库地址 `kingcharleslzy-ai/bizhub-bos`。

**亮点**

- **按层增量拉取三镜像。** 账本（`bizhub-erp`）、通用运行时（`bizhub-generic-runtime`）、网页入口（`bizhub-generic-edge`）三件全部从公开 GHCR 按 `@sha256:` 固定摘要匿名拉取，只下载缺的层，不再下整包。三件同源于通用底座提交 `360724781273`，镜像清单 SHA-256 为 `ef88e74a923fc6433edd72bb123e0c2406441babbd193294ee5a9dd7339f7844`，随本版一起签名证明。
- **通用开箱和老板五数。** 系统内开箱向导；老板五个数一屏看，每个数都能一路追到原始单据。
- **数电票、多渠道收件、工作台与权限闭环。** 数电票解析并和采购、销售单配对；邮箱和企业 IM 收件只出候选；要人确认的事统一进工作台，读、写、审批各按角色核权。可选工人默认全部关闭，按批准的计划逐个开启。
- **手机液态玻璃端。** 苹果 iOS 液态玻璃质感的手机网页端。
- **青屿样板 30 天真账六关验收。** 在全新空白机上：10 个容器零内存溢出，30 天整月账逐笔核对 11,377 = 11,377，零 500、零 403，第 4 关老板真实结案和转关注都走通，私有词扫描 0 命中。
- **起步门槛。** 最低安全起步 4 核、8 GB 内存另配 4 GB 交换空间、50 GB 可用硬盘（Ubuntu 24.04 x86_64）。

**已知限制**：值班工人要在异地备份和恢复演练解锁访问之后再开；解锁前开启会停在“暂停领件”、不调用模型。桌面客户端和手机 App 仍是内测；`v0.3.0` 及各预览版标签照旧保留。

**Highlights (English)**

- First generally available generic release, branded "必知 · BizHub BOS". The installer accepts only the `kingcharleslzy-ai/bizhub-bos` origin.
- All three images (`bizhub-erp`, `bizhub-generic-runtime`, `bizhub-generic-edge`) are pulled anonymously from public GHCR by immutable `@sha256:` digest, layer by layer. They share generic core commit `360724781273`; the attested image manifest has SHA-256 `ef88e74a923fc6433edd72bb123e0c2406441babbd193294ee5a9dd7339f7844`.
- Generic onboarding, the owner's five key figures with drill-down to source documents, e-invoice matching, multi-channel intake, and a role-checked workbench. Optional workers stay off until an approved plan enables one.
- Liquid-glass mobile web pages.
- Qingyu sample acceptance on a blank host: 10 containers with zero OOM, a full 30-day ledger reconciled 11,377 = 11,377, zero HTTP 500 or 403, and zero private-term hits.
- Minimum safe baseline: 4 CPU cores, 8 GB RAM plus 4 GB swap, 50 GB free disk on Ubuntu 24.04 x86_64.
- Known limitations: enable cloud duty only after the offsite backup drill activates access; before that the worker stays blocked and never calls a model. The desktop client and mobile apps remain internal betas.

## v0.8.0-preview.3

- The supervisor streams progress as it checks the ledger. Choose minimal, summary (default), or full detail.
- The generic runtime uses ERPNext for business records and master data. It removes the legacy business database and the Agents SDK dependency.
- The bot MCP endpoint is stateless.
- **Known limitation — leave cloud duty off (the default).** In an isolated upgrade, ERPNext denied the read-only account access to task comments (HTTP 403), so the worker failed its health check. Activation awaits a separate task service identity in Wave 0. Do not grant extra permissions to the query account.

## v0.8.0-preview.2

- Advance all three immutable public container images in lockstep from generic core commit `873f52c3555b4880dd95628a5f8eb33b20ac5fd1` (CP-5 + Gate-B zero hits across `bizhub-common`, `bizhub-deploy-base`, `bizhub-frontend-generic`, and prebuilt static `dist/`):
  - **Clean Core Step 3 (`bizhub_erp` `-38.2%`)**: ships the slimmed generic ERPNext extension package (`ghcr.io/kingcharleslzy-ai/bizhub-erp@sha256:698d1e6e04f05f07c296144159cffbda7804cd7af4208a168305dbd25107693e`) with externalized non-blocking soft attention and UI direct-read compatibility.
  - **Agno v3 Supervisor High-Accuracy Query Upgrade (Batch 1 + Batch 2)**: ships native report catalog/filter discovery (`erp_search_reports`, `erp_get_report_meta`), pooled ERPNext reads, upgraded `readonly_compute` sandbox (`Decimal`/`lambda`/`date`/`print`/`type`), duplicate-call loop guards, and controlled read-only cross-table SQL (`erp_readonly_sql` with `PyMySQL` + `sqlglot` AST whitelist).
  - **Automatic Least-Privilege MariaDB Read-Only Account (`bizhub_ai_ro`)**: pairs with `#113` so `bizhubctl` automatically provisions and verifies single-DB `SELECT`-only `bizhub_ai_ro@'%'` (zero host `3306` exposure) and refreshes grants across `install`, `update`, `backup`/`restore`, and `rollback`, while preserving empty-`ERPNEXT_READONLY_DB_URL` graceful degradation.
  - **Group-Message Reliability & Preview Parity**: includes upstream timeout/recall fixes and aligned preview truncation/threshold semantics.
- Keep `desktop/`, `mobile/`, desktop release workflows, and stable `v0.3.0` untouched.

## v0.8.0-preview.1

- Replace the legacy single-container SQLite demo server (`app/frontend`, `app/runtime`, `app/vendor`) with a three-layer immutable public container stack:
  - ERPNext v16 + generic `bizhub_erp` (`MariaDB 11.8` + `Redis 6.2`) via pinned public GHCR digest;
  - Generic BOS AI/gateway runtime (`BIZHUB_RUNTIME_PROFILE_ID=generic`, Agno v3 team catalog, 3×3 rule-map with `private_code=0`, zero `erpnext_apps/` source files);
  - Prebuilt generic static frontend + unified Nginx edge container (`BIZHUB_DESKTOP_PROFILE=generic`, zero target-host Node/Vite build).
- Upgrade `bizhubctl` for full ERPNext + Generic BOS lifecycle governance (`preflight`, `plan` with 64-char `plan_hash`, TTY-only `install`, `verify` with Linux cgroup v2 readback, MariaDB + site files `backup`/`restore`, `update`/`rollback`, idempotency, and `uninstall --retain-data`).
- Upgrade `release-e2e.yml` and `tests/ubuntu_release_e2e.py` to rehearse full 9-step procurement/production/sales business flows with `tabGL Entry` debit-credit balance `0.00` on disposable GitHub-hosted Ubuntu 24.04 x86_64 hosts.
- Preserve `desktop/`, `mobile/`, desktop release workflows, and stable `v0.3.0` unchanged.

## Unreleased

- Security: upgrade FastAPI to 0.160.0 so Starlette moves from 0.47.3 to
  1.10.0, fixing the published Starlette advisories listed in #55 (Range-header
  CPU exhaustion, Host-header injection, unbounded form fields, Windows UNC
  `StaticFiles`); also bump certifi, setuptools and the dev-only pytest. All
  four locks pass `pip-audit`.
- Security: the administrator login backs off after five consecutive failures
  from the same client and username (doubling wait, capped at 15 minutes,
  `429` with `Retry-After`), verifies the password off the event loop, and the
  Caddy example now only admits listed source addresses (#54 item 1).
- Desktop 0.1.33 authenticates the cloud Workspace before its first page
  load, keeps remembered sessions on failed startup checks, and saves
  same-account Workspace sign-ins when desktop keep-login is enabled.
  The account's Workspace cache survives restarts and is cleared on logout.
- Sign and notarize internal macOS updates with Developer ID (Apple ID
  notarization) and also publish a stapled DMG; the in-app update payload
  stays the ZIP, and Windows is unchanged.
- Allow business workspaces (allowed cloud origins or the local Runtime origin)
  to capture audio only, for push-to-talk; video and every other permission
  stay denied and the Shell window still denies all permissions. macOS builds
  declare `NSMicrophoneUsageDescription` and the `device.audio-input`
  entitlement and ask for microphone access on first use.
- Preserve the native application menu on macOS and Linux while continuing to
  remove it on Windows, where update access remains available in the tray.
  Desktop version advances to `0.1.19`; Runtime Pack, Profile, Owner, writer,
  schema, and business data are unchanged.
- Remove the native application menu on Windows while retaining update access
  in the tray. The Shell and hosted Workspace now use fixed viewport roots with
  explicitly owned inner scrolling, so resizing no longer creates an extra
  document-level horizontal or vertical scrollbar. Desktop version advances to
  `0.1.18`; Runtime Pack, Profile, Owner, writer, schema, and business data are
  unchanged.
- Publish `bizhub-common` digest `sha256:71e4df905ad6d59ab6a028f011f356da90ecca78cebcdcd43ad87b00a22fa112`
  from private source commit `7c9265d61e23fd9d7051a0df89adacb6cebd1e54`
  as Generic Web `0.7.0-preview.2` and Desktop `0.1.17`. The macOS and
  Windows Runtime trust records must bind this exact digest; release metadata
  changes continue to use the short CI path while actual Runtime packaging
  still runs once per platform.
- Fix macOS update finalization to remove the verified rollback application
  bundle through Electron's unpatched `original-fs` implementation. Electron's
  patched filesystem treated `app.asar` as a virtual directory and could leave
  a small archive stub plus `pending-macos-update.json` after a successful
  upgrade. Exact destination, version, and pending-record validation remains
  unchanged, and the pending marker is removed only after the rollback bundle
  has been deleted. A real-ASAR Electron regression test covers the production
  failure mode. Desktop version advances to `0.1.16`; Runtime Pack, SQLite
  schema, migration, Profile, Owner, writer, customer modules, and formal data
  remain unchanged.
- Add the Generic Pack C system-candidate view without adding a new top-level
  page or mutation API. Once confirmed priority, actual process, responsible
  role, and source-observed material are present, the existing Runtime Owner
  projects readiness, reusable active Generic capabilities, any isolated
  customer-private scaffold candidate, and the three human-readable review
  steps into the existing improvement-opportunities page. The upstream isolated
  Builder re-verifies trusted Blueprint acceptance and emits only a strict
  in-memory candidate; it is Catalog-only and absent from both Runtime Profiles.
  Every write, Profile, Registry, migration, installation, and deployment flag
  remains false. No business table, route, Runtime module, migration, or writer
  is added. Desktop version advances to `0.1.15`, packaging the completed Pack
  A/B/C customer co-build flow for the existing internal update channel.
- Extend the Generic first-entry candidate with a resumable Pack B co-build
  workspace. After the authenticated user enters the one bound company
  Workspace, the existing Generic Runtime Owner asks one plain-language
  question at a time, accepts unknown/deferred/skipped answers, records bounded
  material observations, and projects dialogue, knowledge, pending confirmation,
  improvement opportunities, a first inspectable candidate, and a read-only
  successor handoff. The Desktop exposes the same four customer views and keeps
  experience cards visibly suggestion-only. No business table, module, Profile,
  migration, knowledge database, or writer is added; no formal business write,
  module activation, Runtime self-modification, or deployment is authorized.
  Account registration, cloud provisioning/invitations, arbitrary file/OCR/table
  parsing, model inference, Blueprint compilation, and a module Builder remained
  outside that Pack B candidate; Pack C adds only the isolated non-executable
  system-candidate mechanism described above. Pack B ships with Desktop
  `0.1.15` as part of the same bounded customer co-build flow.
- Add the Generic first-entry candidate on top of the existing unified Desktop
  login, signed cloud discovery, explicit local-company creation, and single
  Runtime authority. A new Workspace is bound to one stable identity and keeps
  every business API/menu closed until the authenticated user explicitly enters
  it; restart resumes the same stage. The state reuses the existing kernel audit
  Owner and adds no migration, business table, module, or writer. The empty
  system now explains data location and offers a few plain-language first tasks
  instead of opening on a zero-filled dashboard. Pack A ships with Desktop
  `0.1.15`; it does not implement registration, cloud provisioning/invitations,
  or a module Builder.
- Keep GitHub as the first artifact source, but treat 30 seconds without any
  response or download progress as a stalled transfer and retry the
  byte-identical artifact mirror immediately. The existing 30-minute total bound,
  GitHub-only Manifest authority, filename, byte-count, and SHA-256 checks stay
  unchanged. Desktop version advances to `0.1.14`; Runtime Pack, SQLite schema,
  migration, Profile, Owner, writer, account directory, private business rules,
  and formal data remain unchanged.
- Make the GitHub Release `desktop-update.json` the sole update metadata
  authority and retain the mirror only as a same-file fallback; encrypt remembered
  cloud and local sessions with Electron `safeStorage`, migrate plaintext
  `saved-accounts.v2.json` once, replace the account file atomically, and reject
  guest writes to device preferences. Runtime Pack, SQLite schema, migration,
  Profile, Owner, writer, directory mapping, private business rules, and formal
  data remain unchanged. Desktop version advances to `0.1.13`.
- Simplify the logged-out card further by removing its decorative `BH` /
  `BizHub Desktop` lockup and replacing the previous green emphasis with the
  warm charcoal, neutral surface, and restrained brass accents used by the
  formal business workspace. Authentication, guest, Generic Local, update,
  Runtime, and data-authority behavior remain unchanged. Desktop version
  advances to `0.1.12`.
- Replace the wide unauthenticated Desktop header with an integrated native
  title area, a bundled customer-neutral blurred workbench background, and one
  compact login card. A selected saved account now asks only for its password;
  `切换账号` expands the account field and saved-account picker. Repeated login,
  guest, and data-boundary copy is removed while update, guest, Generic Local,
  automatic-login, and password-routing behavior stays unchanged. Desktop
  version advances to `0.1.11`; Runtime Pack, SQLite schema, Profile, migration,
  Owner, writer, directory mapping, and production data remain unchanged.
- Prefer immutable GitHub Release files for Desktop downloads while retaining
  the byte-identical mirror-hosted artifact as a validated `fallback_url`.
  Existing clients ignore the optional field and use GitHub immediately; this
  release retries the Aliyun mirror only after the GitHub download fails, with
  the same filename, kind, byte count, and SHA-256 checks. Desktop version
  advances to `0.1.10`; Runtime Pack, SQLite schema, Profile, migration, Owner,
  writer, directory mapping, and production data remain unchanged.
- Add one bounded Desktop preferences file and narrow preload bridge for system,
  light, or dark appearance, standard or compact density, 90/100/110% zoom,
  close-to-background or explicit quit, launch at login, and automatic client
  update checks. Defaults preserve the existing behavior, preferences persist
  across restarts, and the real Electron account-flow smoke covers theme apply,
  restart persistence, close-to-background, guest cleanup, and account/session
  boundaries. Desktop version advances to `0.1.9`; Runtime Pack, SQLite schema,
  Profile, migration, Owner, writer, directory mapping, and production data
  remain unchanged.
- Prefer the versioned BizHub Desktop manifest and artifacts from
  the configured mirror, while retaining the immutable GitHub Release as a full
  metadata and download fallback. A stale mirror cannot hide a newer GitHub
  release, and an artifact fallback is accepted only when filename, kind, byte
  count, and SHA-256 exactly match. Desktop version advances to `0.1.8`; Runtime
  Pack, SQLite schema, Profile, migration, Owner, writer, directory mapping, and
  production data remain unchanged.
- Make the guest settings boundary independent of navigation order by tagging
  the semantic settings button with `data-page="settings"` and hiding that
  stable selector instead of `nav button:last-child`. Clarify that closing the
  window only sends Desktop to the background, while leaving the sample room or
  fully quitting resets it. Account-flow coverage now proves guest state survives
  close-to-background, exits cleanly, and is absent after full quit and restart.
  Desktop version advances to `0.1.7`; Runtime Pack, SQLite schema, Profile,
  migration, Owner, writer, directory mapping, and production data remain unchanged.
- Add a credential-free `游客体验` sample room beside the unified login form.
  It creates a disposable Generic instance outside the formal `local-instance`,
  seeds customer-neutral master data, procurement, sales, and inventory only
  through the existing Owner preview/apply APIs, and removes the entire demo
  instance on exit or application quit. It never queries the account directory,
  saves an account, contacts a customer service, or changes Runtime Pack,
  migration, Profile, Owner, writer, or production data. Desktop version
  advances to `0.1.6`.
- Gate the visible Generic Local creation form at final confirmation. Expanding
  the form remains offline and write-free, but `明确创建并进入` now performs a
  fresh account-directory lookup and permits bootstrap only after an explicit
  `not_found` with no existing local instance. Cloud, registered-without-
  Workspace, network, timeout, response, and signature outcomes fail closed
  without changing a saved cloud account. Desktop version advances to `0.1.5`;
  Runtime Pack, SQLite schema, Profile, migration, Owner, writer, directory
  mapping, and production data remain unchanged.
- Keep the combined account/password login screen while adding one always-visible
  `创建本地账号` action. It opens the existing explicit Generic Local setup
  inline without querying the enterprise directory or creating data before
  confirmation. Desktop version advances to `0.1.4`; Runtime Pack, SQLite,
  Profile, migration, Owner, writer, account mapping, and production data remain
  unchanged.
- Make the combined login surface the single visible client-update status area.
  Available, downloading, downloaded, and installing states receive one compact
  non-blocking emphasis near the account form; cloud/PWA hot refresh remains a
  separate shared frontend mechanism and never creates a second Desktop prompt.
  Desktop version advances to `0.1.3`; Runtime Pack, SQLite, Profile, migration,
  Owner, writer, directory mapping, and production data remain unchanged.
- Keep cloud and Generic Local Sessions alive when the main window is closed on
  macOS or Windows. Closing now hides the window; Dock activation, the Windows
  tray, or launching BizHub Desktop again restores the current Workspace.
  Explicit quit remains the only path that stops the process and local Runtime.
- Integrate the macOS window chrome into the customer-neutral Desktop surface.
  Cloud Workspaces receive a narrow, origin-bound preload for version, update,
  and account-switch controls; it exposes no filesystem, credential, customer,
  or data authority. Generic Local keeps a small safe top inset on macOS.
  Desktop version advances to `0.1.2`; no Runtime Pack, Profile, SQLite,
  migration, Owner, writer, directory mapping, or production service changes.
- Add the small Desktop-U1 internal updater. The customer-neutral Shell checks
  versioned GitHub Desktop releases after startup at a bounded interval, downloads the native
  artifact in the background, enforces the declared byte count and SHA-256,
  and offers one restart action from the native menu or login screen. Generic
  Local creates a verified backup and stops its Runtime
  before installation; cloud mode never changes customer data. macOS retains
  the previous app bundle until the new version starts, while Windows hands off
  to the existing Squirrel Setup. No business module, Profile, migration,
  Owner, writer, production service, or private customer code changes.
- Complete Desktop-L1 as one private-project product slice. One account/password
  form now routes an exact existing local account to Generic Local and every
  other account to the signed cloud directory; only a confirmed directory 404
  can offer first-time local creation, and only when this machine has no local
  instance. Cloud and local accounts share one remembered-account switcher.
  Desktop stores revocable time-bounded tokens in a `0600` file and never stores
  passwords; existing W1 cloud tokens migrate automatically.
- Replace the Generic Local placeholder with a usable modular workspace for
  overview, master data, procurement, sales, inventory, and minimal settings.
  Reads use bounded delivery projections; writes still use the existing typed
  preview/apply Owners, with an explicit source-evidence reference required for
  procurement and sales. Password change increments administrator `auth_version`
  and invalidates every older local session without a SQLite migration.
- Keep the cloud WebContentsView hidden while Desktop performs the first
  same-origin authentication, then reveal the authenticated Workspace at full
  content height without a second Desktop title bar. The Workspace's existing
  `/api/auth/logout` action now also clears Desktop's remembered token and
  returns to the combined account/password form, so cloud users have one logout
  control. Generic Local layout and every business-data boundary are unchanged.
- Replace the two-step cloud entry with one account/password form. The directory
  still receives only the account identifier; after validating exactly one
  signed Workspace, Desktop sends the password only to that same-origin BizHub
  authentication route and opens the authenticated application directly. “保持
  登录” stores only the server-issued, revocable, time-bounded session token in
  the current OS user's application-data directory; it never stores the cloud
  password and does not depend on Keychain or DPAPI. Restart obtains a fresh
  signed Descriptor and reuses the token without another password request;
  explicit logout revokes and removes it. Generic Local, SQLite, migrations,
  Owner, writer, account mapping, and cloud password rules are unchanged.
- Split Desktop-R1 into secret-free synthetic CI, a protected production
  signing-candidate workflow, and a separately protected exact-Artifact publish
  workflow. The candidate ends with a deterministic release-plan SHA for Owner
  approval; publication cannot rebuild or re-sign and must read back an
  immutable GitHub Release. Protect `main` with the two native R1 checks.
- Sign every previously unsigned Windows Runtime PE, including
  `bizhub-runtime.exe`, regenerate release-specific Runtime Manifest/trust, and
  require all packaged/installed PE signatures to be valid. Add native macOS
  and Windows vN to vN+1 to rollback Generic Owner data/readback evidence while
  leaving automatic updates out of scope.
- Add the Desktop-R1 fail-closed dual-platform release candidate. macOS verifies
  the fixed Generic Pack, signs its Mach-O contents, rebuilds release-specific
  trust, signs/notarizes the Shell and DMG, and reads back both ZIP and mounted
  DMG. Windows reuses the approved D3 Squirrel/Runtime chain, requires
  Authenticode, and repeats install/Owner/uninstall data-preservation evidence.
  Synthetic branch runs cannot tag or publish; production is manual-only and
  requires exact public `main`, a version-matching immutable tag, real publisher
  credentials, an owned neutral 443 directory, and explicit `publish=true`.
- Replace the vulnerable Forge extraction transitive with a bounded,
  path-confined BSD-compatible implementation and use a bounded PowerShell
  extractor for the fixed Windows Runtime archive. The complete Desktop npm
  audit is now clean at the release threshold without changing the approved
  Runtime Pack or product authority.
- Treat Workspace Descriptor expiry as connection admission only: every cloud
  open still revalidates signature and expiry, but an already-connected Runtime
  Session is no longer closed when the short Descriptor TTL elapses. Disconnect
  plus stale-envelope reopen fails with `profile_expired`; a fresh directory
  lookup can issue a new Descriptor and reconnect. The real Electron account
  flow now proves all four short-TTL states in development and packaged builds.
- Configure Desktop-W2 with one customer-neutral HTTPS account-directory
  transport and one bounded Ed25519 public trust root. Customer account hashes,
  Workspace URL/Profile mapping, and signing private key remain deployment-only;
  the Shell still sends no password and contains no customer identity. The
  initial `nip.io:8443` transport runs on the existing US operations VPS with a
  source-IP-restricted origin path; it is a configured checkpoint and must move
  to an owned neutral domain on standard port 443 before broad public distribution.
- Add the Desktop-W1 account-to-Workspace product-flow candidate. The public
  Shell submits only an account identifier to a generic HTTPS directory,
  verifies returned cloud Workspaces against the packaged Ed25519 trust root,
  requires signed cloud runtime/data authority, and leaves password validation
  to the selected cloud or local Runtime. Confirmed unknown accounts still
  require explicit local setup; directory and cloud failures create no SQLite
  fallback. Production directory, signing keys, real account mapping, merge,
  signing, and publication remain separately gated.
- Bound account-directory receipt itself to one 10-second fetch/body/parse/
  validation deadline and abort streaming bodies above 64 KiB; make only the
  latest main-process lookup generation eligible to replace active Workspaces.
  Use non-persistent cloud Session partitions and prove across a real Electron
  restart that Cookie, localStorage, and cache do not survive. Account lookup
  remains discovery rather than authentication, and Generic Local remains an
  explicit option for every installation.
- Merge the externally repaired Desktop-D2 Generic local Runtime baseline to
  public `main`, and begin the separately authorized Desktop-D3 Windows x64
  checkpoint with a platform-bound PyInstaller Runtime, Squirrel.Windows
  lifecycle, signing gates, and install/uninstall data-preservation evidence.
- Complete the Desktop-D3 Windows x64 external-review candidate with a
  deterministic fixed Runtime, read-only Windows parent probe, portable archive
  verification, bounded Squirrel events, Shell/installer Authenticode mechanics,
  installed Owner lifecycle, uninstall data preservation, and zero residual
  processes. A shared signing hook prevents Squirrel from changing the fixed
  Runtime Pack; the synthetic signer and unsigned sidecar remain release
  blockers rather than production authority.

- Add the Desktop-D2 macOS arm64 Generic local implementation candidate. The
  customer-neutral Electron shell explicitly initializes one isolated local
  instance, verifies one fixed PyInstaller onedir and the existing
  `bizhub-common` artifact, binds a random loopback origin and per-launch token,
  and delegates every formal write to the existing Generic Owners.
- Add synthetic local acceptance for first-administrator authentication, Owner
  preview/apply/readback, idempotent replay, tamper failure with zero write,
  online backup validation, restart readback, packaged cloud/local smokes, and
  zero residual sidecar processes. No customer-private Runtime, real data,
  synchronization, background service, Windows local Runtime, signing, or
  publication is authorized.
- Bind the fixed D2 Runtime to an independent raw Manifest SHA-256, Pack tree
  digest, file count, and canonical source-record digest; normalize the
  PyInstaller base ZIP order and reject coordinated file-plus-Manifest tamper.
- Serialize local Runtime start/stop/Cloud transitions behind one lifecycle
  controller, recover only marker-matched interrupted setup state, and add a
  fixed public Generic Runtime archive plus a clean macOS arm64 workflow that
  uploads an unsigned external-review Artifact without regenerating trust.
- Document the proposed BizHub Desktop v0.1 boundary: one customer-neutral
  Electron shell, an explicit enterprise-cloud path, and one new Generic local
  instance without central IAM, customer-private code, direct SQLite access,
  cloud/local synchronization, or an automatic writer switch.
- Add the Desktop-D1 cloud-shell implementation candidate with a hardened
  Electron `WebContentsView`, signed Ed25519 connection envelopes, exact HTTPS
  request origins, isolated persistent sessions, denied permissions/downloads,
  an empty production trust store, and macOS arm64 packaging proof. It contains
  no Python, SQLite, customer-private material, production endpoint, or trusted
  connection key, and it is not published or signed for distribution.
- Add final-package boundary scanning, packaged HTTPS smoke support, and a
  Windows x64 GitHub workflow that verifies the same public shell commit without
  adding a trusted production key or publishing a release. Record the exact
  Forge build-dependency reachability and retain it as a release blocker.

## 0.7.0-preview.1 — 2026-08-23

- Replace the preview image's copied public business implementation with the
  deterministic `bizhub-common` artifact exported from the canonical dual-Profile
  source. The image verifies the exact artifact SHA-256 before extraction.
- Bind artifact id, source commit, tree digest, and `core_artifact_digest` into
  every installation plan, image label, health/profile/system-map readback, and
  derived-image check.
- Deliver the Generic master-data, inventory, procurement, and sales Owners from
  that artifact, with a thin public authentication/configuration adapter rather
  than a second set of business writers.
- Add explicit verified rollback to the installer. Backup, restore, update,
  rollback, restart, no-op replay, resource limits, MCP readback, and retained-data
  uninstall are covered by the Ubuntu 24.04 release workflow.
- Retain the previous public business directory for an independently approved
  retirement step, but exclude it from the new container build and runtime import
  path. Stable `v0.3.0` remains unchanged.
- This preview does not deploy or switch the private reference production system.

Older release evidence remains under [`docs/verification/`](docs/verification/).
