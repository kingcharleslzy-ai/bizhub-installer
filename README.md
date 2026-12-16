# 必知 · BizHub BOS

**面向中小企业的 AI 经营操作系统（Business Operating System）。**
一家公司一套，装在你自己的机器上；账本用 ERPNext 官方复式记账，AI 只读同一本账、
同一批原单回答问题，任何正式写入都要你先看预览、再批准、最后回读核对。

[在线试用](https://qilinshuzhi.com/bizhub/try) ·
[让 AI 帮你装](#让-ai-助手帮你装) ·
[硬件与安全底线](#硬件与安全底线) ·
[文档导航](#文档导航) ·
[English summary](#english-summary)

## 它能帮你做什么

| 能力 | 你得到什么 |
| --- | --- |
| **经营五数一路追溯** | 老板最关心的五个数（如资金、应收、应付、存货、本期销售）放在一屏；每个数都能点开，按期间一路追到原始单据，算式和逐笔明细能复核。 |
| **多渠道读单与待办协同** | 邮箱（IMAP）、企业微信、飞书、钉钉收件，不需要公网域名；AI 读单只出“候选”，要人确认的事统一进待办，同一件事只有一张卡、在哪点开都一样。 |
| **AI 总管查账** | 直接问“这个月还欠供应商多少”“这 8 件怎么算出来的”；AI 总管只用只读账号查 ERPNext 单据和报表，边查边汇报，回答带来源，和页面上的数是同一份。 |
| **进销存与财务底账** | 收货、发货、退货，库存分状态管理；数电票解析并与采购、销售单配对；银行、微信、支付宝三渠道对账；不装人事模块也能报销。 |
| **电脑端、手机端、电视大屏** | 电脑网页版和桌面客户端；苹果 iOS 液态玻璃质感的手机端（另有 Android、HarmonyOS NEXT 内测）；电视大屏是只读看板，用专门的只读查看账号登录。 |
| **开箱与搬老账** | 开账页提供「AI 助手引导」「样板体验」「手工开账」三种入口；老账按 ERPNext 官方模板导入主档，期初库存与未结应收应付经唯一开账负责方核平入账。 |
| **升级、回退和灾备** | 升级保留现有账本，可回退到兼容的上一版程序；必须配好真实 `restic` 加密异地备份，并通过恢复演练（支持第二台独立机器异机演练，或单机空闲内存达标时同机隔离演练）才开放正式录入。 |

> [!NOTE]
> 能力随固定版本逐步开放。某个固定版本到底带哪些能力，以该版本的
> [更新记录](CHANGELOG.md)、该版本自带的说明和装后 `bizhubctl verify`
> 回读为准。当前正式通用版是 `v0.9.0`：三件镜像从公开镜像仓库按固定摘要增量拉取，
> 可选工人默认关闭、支持按需组合同时开启（多渠道收件、自动读单、云端值班）；桌面客户端与手机 App 仍是内测。

## 先在线试一试

不想先买机器？打开官网的 [在线试用](https://qilinshuzhi.com/bizhub/try) 先看看效果。
试用环境只放虚构数据，请不要上传真实单据。

## 让 AI 助手帮你装

在 WorkBuddy、Codex 或其他支持标准插件与技能的 AI 助手里说一句：

> 请帮我按 `kingcharleslzy-ai/bizhub-bos` 的固定版本 `<tag>` 装一套必知 · BizHub BOS。

`<tag>` 从下文[固定版本表](#第-1-步选定固定版本)里选。助手会先核验标签、提交号和校验和，
只装一个插件、一个技能、一个 MCP，并在 3 处停下来等你本人：装插件前、改机器前
（确认 64 位计划校验码）、设管理员密码时（只在目标机终端里输入，不经过聊天）。
完整流程见[从零到上线：五步](#从零到上线五步)。

## 硬件与安全底线

下表按**实测小微企业生产基线**校准，是能长期稳定运行的诚实下限，不是“能开机”的最低值。

| 项目 | 最低安全起步 | 推荐（宽裕） |
| --- | --- | --- |
| 操作系统 | Ubuntu 22.04+ / Debian 12+（推荐 Ubuntu 24.04 x86_64） | Ubuntu 24.04（x86_64） |
| 容器环境 | Docker Engine + Docker Compose v2 | Docker Engine + Docker Compose v2 |
| 处理器 | 4 核 | 4 核 |
| 内存 | **8 GB**，另配 **4 GB 交换空间（Swap）** | **16 GB** |
| 可用硬盘 | **50 GB** | **100 GB** |
| 适合 | 账本 + 业务服务，可选功能少量开启 | 全开云端值班和读单，长期留存大量图片附件 |

- 不支持 ARM 机器（如树莓派、苹果芯片电脑）和 Windows/macOS 作为服务器。
- 安装预检只硬性拦截“可用磁盘少于 10 GB”；上表是长期运行的建议，请按它买机器。
- **不要买 4 GB 内存的机器。** 批量导入、出报表或备份时内存会顶到 5 GB 以上，
  4 GB 机器会被系统强制结束进程（内存耗尽），账本服务可能中途断掉。

**安全底线（每个版本都不让步）：**

1. **数据归企业自有**：一家公司一套独立账本，数据只在你自己的机器和你指定的异地备份里。
2. **按摘要核验**：只从固定版本装；全部组件来自固定摘要的公开容器镜像，目标机上不编译前端、
   不装 Node/Vite；仓库文件按 `install/CHECKSUMS.sha256` 核对。
3. **最小权限**：AI 助手和读单、值班等工人各用各的只读或受限身份，不持有数据库管理员登录；
   应用端口只监听本机回环或你指定的内网地址，绝不直接暴露到公网。
4. **灾备先验**：新装站点必须先配好真实异地加密备份，并通过恢复演练（推荐第二台独立干净机器异机演练；单机客户在空闲内存不少于 `2.5 GiB` 时也可跑同机隔离演练，整机故障接管仍需独立新机），才解锁登录和录入。

## 文档导航

| 我想… | 看这里 |
| --- | --- |
| **了解产品** | |
| 看整体架构、ERPNext 底座优先、镜像校验和权限隔离 | [通用架构与安全](docs/architecture/generic-core-and-security.md) |
| 看页面、手机液态玻璃和大屏的设计规范 | [界面与手机端设计规范](docs/design/bos-ui-and-mobile-glass.md) |
| 看内核、模块、能力与拆分方向 | [模块化架构](docs/modular-architecture.md) |
| **装机与运维** | |
| 从零装一套 | 本页[从零到上线：五步](#从零到上线五步) |
| 备份、恢复、升级、回退、卸载 | [运维手册](docs/operations.md) |
| 通用产物身份与镜像边界 | [Common artifact delivery](docs/common-artifact-delivery.md) |
| **接入一家企业** | |
| 交付路线、企业参数包和标准接口 | [必知 · BizHub BOS 三件套总纲](plugins/bizhub-core/docs/generic-bos-kit/README.md) |
| 企业页面怎么设计、怎么审 | [企业页面设计技能](docs/generic-bos-kit/bos-design/SKILL.md) |
| 类型化动作和历史导入边界 | [数据与动作合同](docs/data-import.md) |
| 客户的 AI 助手怎样选择配置、映射、技能或模块 | [Agent evolution](docs/agent-evolution.md)、[Customer Skill extension](docs/customer-skill-extension.md)、[Read-only extension](docs/read-only-extension.md) |
| 用虚构样板公司演练 | [样板包说明](docs/qingyu-sample-pack.md) |
| **客户端** | |
| 桌面客户端 | [桌面端说明](desktop/README.md)、[桌面端 v0.1 边界](docs/desktop-v01-boundary.md)、[发布合同](docs/desktop-r1-release-contract.md)、[更新合同](docs/desktop-u1-update-contract.md) |
| 手机客户端内测 | [手机端内测指南](docs/mobile-internal-beta.md) |
| **参与开发** | |
| 协作规范、复用梯子、零私有词 | [AGENTS.md](AGENTS.md) |
| 漏洞报告与支持版本 | [Security policy](SECURITY.md) |
| 已退役的旧公开内核、公开交付审查 | [Legacy core retirement](docs/legacy-core-retirement.md)、[CP-5 public delivery report](docs/cp-5-public-delivery-report.md) |
| 各版本不可变核验记录 | [Verification records](docs/verification/) |

## 硬件详细说明

### 各服务实际占用

实测小微企业生产基线下，各服务的常态占用和本仓设定的容器上限如下。
容器上限是“最多能用多少”的天花板，不是预先占走的内存。

| 服务 | 作用 | 常态实占 | 容器上限 |
| --- | --- | --- | --- |
| `db` | 账本数据库 | 约 1.3 GiB | 1536 MiB |
| `erp-backend` | 账本后端（2 个工作进程） | 约 1.0–1.1 GiB，高峰约 1.3 GiB | 2048 MiB |
| `erp-worker` | 账本后台任务 | 空闲约 0.1 GiB，导入高峰约 0.5 GiB | 1024 MiB |
| `redis-cache` | 缓存 | 约 110 MiB | 256 MiB |
| `redis-queue` | 任务队列 | 约 2 MiB | 128 MiB |
| `erp-scheduler` | 定时任务 | 约 65 MiB | 256 MiB |
| `erp-websocket` | 实时推送 | 约 45 MiB | 256 MiB |
| `erp-frontend` | 账本网页转发 | 约 8 MiB | 128 MiB |
| `bizhub-edge` | 统一入口 | 约 15 MiB | 192 MiB |
| `bizhub-runtime` | 通用业务与 AI 运行服务 | 约 310 MiB | 默认 2048 MiB（计划参数可调） |
| `cloud-duty` | 可选：云端值班 | 约 280 MiB | 768 MiB |
| `generic-worker` | 可选：读单等通用工人 | 约 260 MiB | 768 MiB |

合计：日常稳定实占约 **3.5–4.5 GiB**，批量导入、报表、备份高峰约
**5.0–5.5 GiB**，另需给 Ubuntu 系统和磁盘缓存留出余量。常驻 10 个容器的
上限合计约 6.7 GiB，再开 1 个可选工人约 7.4 GiB。这就是最低 8 GB 内存并
建议加 4 GB 交换空间的原因。

### 没有云服务器怎么办：办公室本地部署

不必租云服务器，办公室里一台常开的机器就够：

1. **选机器**：闲置的 x86 台式机，或千元级 x86 迷你主机（4 核、配到 8–16 GB
   内存、带固态硬盘）。在 BIOS 里打开“来电自动开机”，最好配一个小型 UPS 防停电。
2. **装系统**：全新安装 Ubuntu 24.04（x86_64）和 Docker，用网线接入公司网络，
   在路由器上给它固定一个内网地址。
3. **选访问方式**（安装计划里的“访问方式”）：
   - **只在公司内网或异地组网里用**：选 `private`，支持局域网内网地址以及异地组网虚拟网卡地址（`100.64.0.0/10`、`fc00::/7`）；同事用浏览器打开
     `http://<内网地址>:<端口>/app`，未配 HTTPS 域名时自动适配普通 HTTP 登录凭证。
   - **在外面也要用，但没有公网 IP**：选 `cloudflare`，用 Cloudflare Tunnel
     加密通道。机器不用开放任何端口，也不需要公网 IP；需要一个托管在
     Cloudflare 的域名。因为机器不直接对外提供端口，通常也不涉及网站备案
     （以当地监管要求为准）；国内访问速度视线路而定。配置示例见
     [`deploy/cloudflared-config.example.yaml`](deploy/cloudflared-config.example.yaml)。
   - **只给管理员自己临时用**：选 `loopback`，通过 SSH 端口转发访问。
4. **不建议装在个人笔记本上**：合盖会休眠，账本、定时备份和收件都会停；
   电池、无线网络切换和随身携带也让数据更容易出事。另外本系统只支持
   Ubuntu 24.04 服务器，不支持在 Windows/macOS 上跑。

## 从零到上线：五步

各固定版本的命令和参数以该版本自带的说明和 `bizhubctl --help` 为准，
不要从 `main` 借参数。

### 第 1 步：选定固定版本

**绝不从 `main` 或其他会变动的分支直接装机。**

| 渠道 | 固定版本 | 身份 | 用途 |
| --- | --- | --- | --- |
| 正式通用版（推荐） | [`v0.9.0`](https://github.com/kingcharleslzy-ai/bizhub-bos/releases/tag/v0.9.0) | 解析并核验这个固定标签 | ERPNext + 通用 BOS + 预构建网页入口的一键整套，三件镜像按固定摘要增量拉取（通用底座 `5f35bf867411`） |
| 上一正式版 | [`v0.8.0`](https://github.com/kingcharleslzy-ai/bizhub-bos/releases/tag/v0.8.0) | 解析并核验这个固定标签 | 上一正式通用版（通用底座 `360724781273`），供已装用户核验或回退对照 |
| 旧稳定版 | [`v0.3.0`](https://github.com/kingcharleslzy-ai/bizhub-bos/releases/tag/v0.3.0) | `1782417f4b05bb8abf657066f217453410128b92` | 旧版单公司部署（早期内核，不含上文通用版能力） |
| 旧预览版 | [`v0.8.0-preview.3`](https://github.com/kingcharleslzy-ai/bizhub-bos/releases/tag/v0.8.0-preview.3) | 解析并核验这个固定标签 | 通用版的早期预览（通用底座 `3b94d5fce13c`），仅供已装用户对照 |

> [!IMPORTANT]
> **仓库改名后的旧版本取法。** 本仓已从 `bizhub-installer` 改名为 `bizhub-bos`，
> GitHub 会把旧地址自动转到这里。表中 `v0.8.0-preview.3`、`v0.3.0` 这两个固定版本
> 里的 `bizhubctl` 只认旧仓库地址，在目标机上取这两个版本时请用旧地址克隆：
> `git clone https://github.com/kingcharleslzy-ai/bizhub-installer.git`，再切到固定标签；
> 不要把它的 `origin` 改成新地址，否则安装器会以“来源不是官方公开仓”拒绝。
> 改名后发布的固定版本起只认新地址 `kingcharleslzy-ai/bizhub-bos`。

正式通用版 `v0.9.0` 延续青屿样板 30 天整月真账六关验收基线并通过私有词扫描；
发布工作流先在全新 Ubuntu 24.04 上匿名拉取三件镜像，跑通冷装、九步业务流、备份恢复和
升级回退，再对校验和清单与镜像清单做 GitHub 制品证明。每套真实部署在客户数据进入前，仍须自行核验自己的 HTTPS 证书、域名或
Cloudflare Tunnel。固定版本不授权迁移客户数据、切换正式写入方或装进已有的私有系统。

### 第 2 步：交给 AI 助手装后端

在 WorkBuddy 或其他支持标准插件和技能的 AI 助手里说：

> 请帮我按 `kingcharleslzy-ai/bizhub-bos` 的固定版本 `<tag>` 装一套必知 · BizHub BOS。

助手会先把这个标签解析成经核验的 40 位提交号，核对
[`install/CHECKSUMS.sha256`](install/CHECKSUMS.sha256) 并检查
[`install/bootstrap.yaml`](install/bootstrap.yaml)，然后只装一个钉在这个提交上的
`bizhub-core` 插件，新开一个任务，只加载一个 `bizhub-bootstrap` 技能和一个
`bizhub-mcp`。接着它会用大白话问清目标机器、访问方式和公司信息，在目标机上跑
预检和计划。

**整个过程中，助手会在这 3 处停下来等你本人：**

1. **装插件前**：列出全部插件、MCP、目标机、网络和文件改动，等你同意。
2. **改机器前**：展示安装计划和它的计划校验码（64 位），等你亲口确认
   这个校验码。没有确认，机器上什么都不会改。
3. **设密码时**：安装在目标机的交互终端里进行，由你亲手输入管理员密码。
   密码不经过聊天，助手也看不到。

助手所在环境的标准插件流程如下（Codex 命令行示例）：

```bash
codex plugin marketplace add kingcharleslzy-ai/bizhub-bos \
  --ref <VERIFIED_COMMIT>
codex plugin add bizhub-core@bizhub-public
codex plugin list --json
```

最后的回读必须正好显示一个来自 `bizhub-public`、已启用、版本与固定版本一致的
`bizhub-core`。如果你的助手没有这些命令，就在它的插件目录里添加同一个钉住
提交号的仓库来源。不要把文件复制进全局技能目录，也不要再注册第二个 MCP。

**也可以自己用命令行装**：在目标机通过你已批准的 SSH 会话，从官方公开仓拉取固定标签并核对校验和清单（**注意**：GitHub 发布页的源码包 ZIP 不含 `.git` 提交、标签与官方仓来源元数据，仅供离线查阅代码，直接解压运行 `bizhubctl plan` 会被来源核验拦截）：

```bash
git clone --branch v0.9.0 --depth 1 https://github.com/kingcharleslzy-ai/bizhub-bos.git
cd bizhub-bos
git tag --points-at HEAD
python3 scripts/verify_checksums.py

sudo ./bizhubctl preflight

sudo ./bizhubctl plan \
  --access domain \
  --bind-address 127.0.0.1 \
  --hostname bizhub.example.com \
  --profile-id example-company \
  --legal-name "Example Company Ltd." \
  --display-name "Example Company" \
  --brand-mark EX \
  --timezone Asia/Shanghai \
  --currency CNY \
  --admin-username admin \
  --output /tmp/bizhub-install-plan.json

sudo ./bizhubctl install \
  --plan /tmp/bizhub-install-plan.json \
  --approve EXACT_PLAN_HASH

sudo ./bizhubctl verify
sudo ./bizhubctl status
```

`domain` 和 `cloudflare` 让应用只监听本机回环地址，外面一律走 HTTPS；
`private` 支持局域网地址与异地组网地址（`100.64.0.0/10`、`fc00::/7`）；`loopback` 只供本机或 SSH 端口转发访问。
计划会绑定内存、额外交换空间、CPU 和进程数上限，`verify` 会核对全部容器健康与 Docker 资源配置。

固定路径：配置 `/etc/bizhub`；数据库和安装状态 `/var/lib/bizhub`；备份
`/var/backups/bizhub`。

### 第 3 步：做异地备份和恢复演练

新装好的站点处于**样板只读状态**：能打开页面、看运行状态，但登录、上传和业务录入
都被锁住，要先完成两件事才解锁：

1. 配好定时的真实 `restic` 加密异地备份（S3 HTTPS 或 SFTP，放在另一个独立故障域；本机目录或同机第二块硬盘不算异地备份）；
2. 用最新异地备份完成一次恢复演练（二选一），拿到演练回执并确认定时备份已启用后，在正式机按计划校验码显式批准开放业务：
   - **双机异机演练（高标推荐）**：在第二台干净、独立的机器上执行 `sudo ./bizhubctl restore ...` 完整还原对账；
   - **单机同机隔离演练（单机便捷路径）**：暂未配备第二台服务器且当前空闲内存不少于 `2.5 GiB` 时，可在同机执行 `sudo ./bizhubctl verify-offsite-drill`，在零端口映射、零挂载正式卷的临时三容器内拉回异地快照还原核验（正式站不停机；该回执仅证明异地备份可拉回还原并用于日常解锁，真正的整机故障接管仍须在第二台独立机器上完成）。

本地沙盒排练快照（`--rehearsal`）不能解锁正式使用。完整命令与边界见
[运维手册](docs/operations.md)。

### 第 4 步：打开电脑端和手机端

不用另建前端，浏览器直接打开：

- **电脑网页版**：`https://<你的域名>/app`（内网方式为 `http://<内网地址>:<端口>/app`）；
- **手机网页版**：`https://<你的域名>/app/mobile`，可在手机浏览器里“添加到主屏幕”。

桌面端和手机 App 目前为内测，连接方式见
[桌面端说明](desktop/README.md) 和 [手机端内测指南](docs/mobile-internal-beta.md)。

如需让 AI 助手通过 `bizhub-mcp` 只读体检系统，只配置两项：
`BIZHUB_INSTANCE_URL` 和原生 API 令牌文件 `BIZHUB_AI_TOKEN_FILE`（权限 `0600`，由 `sudo ./bizhubctl ai-access issue` 或管理员在网页本人会话签发）；异地备份租约解锁后的定制配置与数据导入直连原生 `POST /api/v2/mcp`（老板/管理员用开发者/管理员账号拥有全权，员工用员工账号天然受岗位权限限制）。任何密码或令牌都不要写进 MCP 参数、仓库、计划、日志或聊天。

### 第 5 步：进入开账入口，然后录真实业务

用管理员账号登录电脑网页版打开开账页（`/app/opening`），按页面真实按钮三选一推进：

1. **AI 助手引导**：按第 4 步签发原生账号钥匙并连接 `POST /api/v2/mcp`，由助手对照官方配置表调整公司与税率设置、经官方 `Data Import` 批量导入主档，并调用唯一期初开账负责方生成预览；
2. **样板体验**：先载入虚构样板账体验单据追溯、待办协同与只读查账（真实开账前保持隔离，不混入正式账本）；
3. **手工开账**：直接在网页里核对公司与科目设置，手工录入主档或上传期初库存、未结应收应付并查看借贷核平预览。

所有正式写入都走“预览 → 你明确批准 → 写入 → 精确回读”。详细步骤见
[`bizhub-bootstrap` 开箱手册](plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md)。

## 安全边界

```text
固定版本 + 校验和
          │
          ▼
一个插件 / 一个技能 / 一个 MCP
          │
          ▼
预检 → 不可变计划 → 按计划校验码批准
          │
          ▼
bizhubctl install 或 update
          │
          ▼
健康 + 业务 + 备份回读
```

- 版本链接、本说明、校验和或 GitHub 签名只证明来源，都不授权改动任何机器。
- 每类正式记录只有一个写入方。AI 助手或模块可以提出动作，但不能替代或绕过
  账本的认证、事务、审计、预览、批准、幂等和回读边界。
- 输入、依赖、映射、状态或预览令牌一变，就失效，必须重新预览。
- 管理员密码只在目标机的交互终端里输入。绝不通过聊天发送密码、私钥、令牌、
  Cookie、客户导出文件或数据库。
- 升级前先停写入并做核验快照。`rollback` 只切换兼容的程序和资源上限，保留
  当前账本、附件、消息、公司、账户和凭据；不兼容的版本保持受限状态，等待向前
  修复。只有隔离完好、数据一致的中断升级才能恢复它自己的快照。灾难恢复需要
  单独批准，且目标必须为空。`uninstall` 保留数据卷、配置和恢复点。
- 不要为了绕过失败的检查而把应用端口暴露到公网、关闭认证、直接改数据库或删除已有数据。

## 可选通用工人

全局后台循环和所有可选工人默认关闭。可通过 `--worker` 按需开启一个或多个组合工种（例如 `--worker channel_intake,generic_reader`），也可与 `--cloud-duty agno_api` 同时并存开启（单台主机即可同时运行多渠道收件、自动读单与云端值班）；`--worker off` 关闭。支持直连客户自配的国内大模型接口（如 DeepSeek、Kimi、通义千问）或兼容模型网关，不强制绑定老微信群名单。详见[工人前提和签名镜像组](docs/operations.md#generic-workers)。

值班工人（**在线大模型接口值班**）默认关闭：把模型钥匙（如 `DEEPSEEK_API_KEY` 或 `KIMI_CODE_API_KEY`）写进仅 root 可读的 `/etc/bizhub/secrets.env`，用 `--cloud-duty agno_api` 生成计划并按校验码批准；`--cloud-duty off` 关闭。值班工人使用只读查账账号读取 ERPNext 单据与报表，处理值班任务板第一级数据与配置待办或向管理员提问，不持有数据库管理员密码或主写账令牌。

> [!NOTE]
> `v0.8.0` 起值班工人每次领件前先用任务账号读暂停开关；这个账号要等异地备份和恢复演练
> 解锁访问后才能读账。所以请在解锁之后再开值班：解锁前开启，工人会停在“暂停领件”、
> 不调用模型，`bizhubctl` 报值班未通过健康检查，用 `--cloud-duty off` 关掉即可。

## 数据接入

当前通用版接受类型化的主档、库存、采购和销售动作。客户自己的 CSV、JSON、
ERP、邮件和浏览器适配器放在服务器之外，同样走预览、批准、写入和回读，
不直接访问数据库。详见[数据与动作合同](docs/data-import.md)。

## 维护者核验

以下命令会执行仓库代码：

```bash
python3 scripts/update_checksums.py
python3 scripts/verify_checksums.py
python3 -m venv .venv
.venv/bin/pip install pytest==8.3.5
.venv/bin/pytest -q tests
./bizhubctl sample verify-pack --pack examples/qingyu-trading
```

提交任何新增或修改的受跟踪文件前，用 `python3 scripts/update_checksums.py`
重新生成 `install/CHECKSUMS.sha256` 并一起提交；CI 会在桌面端构建之前先核对
校验和清单。Docker 核验必须在干净环境里进行，`PYTHONPATH` 上不能有客户私有
仓库。发布证据要分清“已实现”“本地测过”“全新 Ubuntu 上测过”。

## English summary

BizHub BOS (Chinese brand: 必知 · BizHub BOS) is an AI business operating
system for small and medium-sized businesses. This repository installs one private, single-company stack per
customer: an independent ERPNext ledger on MariaDB 11.8, one Generic BOS
AI/gateway runtime (`BIZHUB_RUNTIME_PROFILE_ID=generic`), and one prebuilt
static web edge with desktop and mobile web pages. All parts come from pinned
immutable public container images; the target never builds frontend code.

- **Install only from a fixed release** listed above, never from `main`.
  The current generally available release is `v0.9.0`; it pulls all three
  images from public GHCR by immutable digest, layer by layer.
  This repository was renamed from `bizhub-installer` to `bizhub-bos`; the
  installer inside `v0.8.0-preview.3` and `v0.3.0` accepts only the old origin,
  so clone those tags from `https://github.com/kingcharleslzy-ai/bizhub-installer.git`
  (GitHub redirects it here). Releases published after the rename accept only
  `kingcharleslzy-ai/bizhub-bos`.
- **Try it online first**: <https://qilinshuzhi.com/bizhub/try>.
- **Hardware**: Ubuntu 24.04 x86_64 with Docker Engine and Compose v2. Minimum
  4 cores, 8 GB RAM plus 4 GB swap, and 50 GB free disk; recommended 4 cores,
  16 GB RAM and 100 GB disk. Do not use a 4 GB machine: steady usage is about
  3.5–4.5 GiB and peaks reach 5.0–5.5 GiB.
- **Agent flow**: verify the tag, commit and checksums; install exactly one
  `bizhub-core` plugin with one `bizhub-bootstrap` Skill and one `bizhub-mcp`;
  run preflight and plan; mutate only after the user approves the exact plan
  hash; the user types the administrator password in the target's TTY.
- **Before real data**: configure scheduled encrypted offsite backup (real
  remote S3 HTTPS or SFTP fault domain) and pass a restore drill—either on a
  second clean host (`bizhubctl restore`) or via an isolated same-host
  three-container drill (`bizhubctl verify-offsite-drill`, requires at least
  2.5 GiB available RAM; full host failover still requires a second host)—then
  activate live mode, open `/app` (desktop web) or `/app/mobile` (mobile web),
  and start opening books via AI assistant guidance, sample-pack trial, or
  manual opening entry.
- **Safety**: provenance grants no host authority. Never send passwords,
  private keys, tokens, cookies, customer exports or databases through chat.
  Never expose the application port publicly or bypass a failed gate.

## 许可 / Licensing

[LICENSE](LICENSE) 中列出的引导、AI 助手集成、文档和插件路径使用 MIT 许可。
应用内核、部署模板和 `bizhubctl` 使用源码可见的 BizHub Core 私有部署许可：
允许内部部署和修改，不允许再分发、转售或提供托管服务。

The bootstrap, Agent integration, documentation, and plugin paths listed in
[LICENSE](LICENSE) use MIT. The application core, deployment templates, and
`bizhubctl` use the source-available BizHub Core Private Deployment License.
It permits internal deployment and modification but not redistribution, resale,
or hosted/managed service.
