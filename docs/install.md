# 自己动手装：硬件、五步上线与安全边界

本页是 [README](../README.md) 的二级文档，写给自己动手装机或想看清细节的人。让 AI 助手代装时，助手会按同一套步骤走。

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
4. **备份不缺席、也不卡业务**：开放业务即自动每晚本机备份；建议再配异地加密备份，断了只提醒不拦写；恢复演练由管理员按需运行。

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
     [`deploy/cloudflared-config.example.yaml`](../deploy/cloudflared-config.example.yaml)。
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
[`install/CHECKSUMS.sha256`](../install/CHECKSUMS.sha256) 并检查
[`install/bootstrap.yaml`](../install/bootstrap.yaml)，然后只装一个钉在这个提交上的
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

### 第 3 步：管理员批准开放业务（备份自动开启）

> 以下是 `v0.9.0` 之后下一个固定版本起的做法（已合入 `main`，待发版）。`v0.9.0` 及更早版本
> 仍按它们自带的说明先配异地备份、做恢复演练再开放。

新装好的站点先处于**样板保护状态**：能打开页面、看运行状态，登录和录入锁住。
确认计划校验码后，管理员在目标机批准一次即可开始录入：

```bash
sudo ./bizhubctl restart --open-business --approve open-business:EXACT_PLAN_HASH
```

- 不需要先配异地备份，也不需要先做恢复演练；
- 每晚本机备份随之自动开启（默认保留最近 7 份）；新站有 72 小时宽限，截止时间在管理页和 `/backup-status.json` 显示；
- 建议随后配好 `restic` 加密异地备份（本机备份防不了整机损坏）。配了就本机＋异地双备；宽限过后异地备份 72 小时没成功，
  管理页挂红条、值班台收到提醒，**但记账照常、不拦写**；
- 恢复演练是管理员按需命令（`sudo ./bizhubctl verify-offsite-drill`），想确认备份拉得回来时随时跑。

本机备份、异地上传、恢复演练三件事分开显示。完整命令与边界见[运维手册](operations.md)。

### 第 4 步：打开电脑端和手机端

不用另建前端，浏览器直接打开：

- **电脑网页版**：`https://<你的域名>/app`（内网方式为 `http://<内网地址>:<端口>/app`）；
- **手机网页版**：`https://<你的域名>/app/mobile`，可在手机浏览器里“添加到主屏幕”。

桌面端和手机 App 目前为内测，连接方式见
[桌面端说明](../desktop/README.md) 和 [手机端内测指南](mobile-internal-beta.md)。

如需让 AI 助手通过 `bizhub-mcp` 只读体检系统，只配置两项：
`BIZHUB_INSTANCE_URL` 和原生 API 令牌文件 `BIZHUB_AI_TOKEN_FILE`（权限 `0600`，由 `sudo ./bizhubctl ai-access issue` 或管理员在网页本人会话签发）；开放业务后的定制配置与数据导入直连原生 `POST /api/v2/mcp`（老板/管理员用开发者/管理员账号拥有全权，员工用员工账号天然受岗位权限限制）。任何密码或令牌都不要写进 MCP 参数、仓库、计划、日志或聊天。

### 第 5 步：进入开账入口，然后录真实业务

用管理员账号登录电脑网页版打开开账页（`/app/opening`），按页面真实按钮三选一推进：

1. **AI 助手引导**：按第 4 步签发原生账号钥匙并连接 `POST /api/v2/mcp`，由助手对照官方配置表调整公司与税率设置、经官方 `Data Import` 批量导入主档，并调用唯一期初开账负责方生成预览；
2. **样板体验**：先载入虚构样板账体验单据追溯、待办协同与只读查账（真实开账前保持隔离，不混入正式账本）；
3. **手工开账**：直接在网页里核对公司与科目设置，手工录入主档或上传期初库存、未结应收应付并查看借贷核平预览。

所有正式写入都走“预览 → 你明确批准 → 写入 → 精确回读”。详细步骤见
[`bizhub-bootstrap` 开箱手册](../plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md)。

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

全局后台循环和所有可选工人默认关闭。可通过 `--worker` 按需开启一个或多个组合工种（例如 `--worker channel_intake,generic_reader`），也可与 `--cloud-duty agno_api` 同时并存开启（单台主机即可同时运行多渠道收件、自动读单与云端值班）；`--worker off` 关闭。支持直连客户自配的国内大模型接口（如 DeepSeek、Kimi、通义千问）或兼容模型网关，不强制绑定老微信群名单。详见[工人前提和签名镜像组](operations.md#generic-workers)。

值班工人（**在线大模型接口值班**）默认关闭：把模型钥匙（如 `DEEPSEEK_API_KEY` 或 `KIMI_CODE_API_KEY`）写进仅 root 可读的 `/etc/bizhub/secrets.env`，用 `--cloud-duty agno_api` 生成计划并按校验码批准；`--cloud-duty off` 关闭。值班工人使用只读查账账号读取 ERPNext 单据与报表，处理值班任务板第一级数据与配置待办或向管理员提问，不持有数据库管理员密码或主写账令牌。

> [!NOTE]
> 值班工人每次领件前先用任务账号读暂停开关；这个账号要等管理员开放业务后才能读。所以请在开放业务之后再开值班：
> 之前开启，工人会停在“暂停领件”、不调用模型，`bizhubctl` 报值班未通过健康检查，用 `--cloud-duty off` 关掉即可。

## 数据接入

当前通用版接受类型化的主档、库存、采购和销售动作。客户自己的 CSV、JSON、
ERP、邮件和浏览器适配器放在服务器之外，同样走预览、批准、写入和回读，
不直接访问数据库。详见[数据与动作合同](data-import.md)。
