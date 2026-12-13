# BizHub BOS

BizHub BOS（商业操作系统）是面向小微和中小企业的数字化与 AI 经营系统。
本仓库是它的公开安装器：**一家公司一套，装在你自己的机器上**，由 WorkBuddy
或其他 AI 助手按固定版本一步步带你装好。每套包含：

- 一套独立的 ERPNext 复式记账账本（MariaDB 11.8 数据库）；
- 一个通用业务与 AI 运行服务（通用版配置，不含任何企业私有代码）；
- 一个预先构建好的网页入口，内置电脑网页版和手机网页版。

全部组件来自固定摘要的公开容器镜像，目标机器上不编译前端、不装 Node/Vite。

English summary: see [English summary](#english-summary) at the end.

## 通用版能做什么

- **独立账本**：每家公司一套 ERPNext + MariaDB 11.8，数据只存在你自己的机器上。
- **电脑端和手机端**：内置电脑网页版和液态玻璃风格的手机网页版，浏览器直接打开，不用另建前端。
- **五步开箱**：系统内向导带你确认公司主体、配置大模型钥匙和收件渠道、选择新开账或导入老账；老账支持按官方模板导入六类主档与期初。
- **进销存**：收货、发货、退货全流程，库存按四种状态分开管理。
- **老板看板**：老板最关心的五个数，每个数都能按期间一路追溯到原始单据。
- **发票**：解析数电票，并与采购单、销售单自动配对。
- **资金对账**：银行、微信、支付宝三个渠道对账，自动识别手续费和账户之间的划转。
- **费用报销**：不需要单独的人事模块也能提交和审核报销。
- **收件**：原生 IMAP 邮箱收件，以及企业微信、飞书、钉钉收件，都不需要公网域名。
- **升级、回退和备份**：升级保留现有账本，可回退到兼容的上一版程序；`restic` 加密异地备份，并能在另一台干净机器上做恢复演练。

> [!NOTE]
> 能力随固定版本逐步开放。某个固定版本到底带哪些能力，以该版本的
> [更新记录](CHANGELOG.md)、该版本自带的说明和装后 `bizhubctl verify`
> 回读为准。当前预览版 `v0.8.0-preview.3` 的已知限制：云端值班请保持默认关闭；
> 该版镜像只开放了值班这一种可选工人，外部收件（群消息、邮件）尚未经安装器开放。

## 硬件与环境要求

下表按**实测小微企业生产基线**校准，是能长期稳定运行的诚实下限，不是“能开机”的最低值。

| 项目 | 最低安全起步 | 推荐（宽裕） |
| --- | --- | --- |
| 操作系统 | Ubuntu 24.04（x86_64） | Ubuntu 24.04（x86_64） |
| 容器环境 | Docker Engine + Docker Compose v2 | Docker Engine + Docker Compose v2 |
| 处理器 | 4 核 | 4 核 |
| 内存 | **8 GB**，另配 **4 GB 交换空间（Swap）** | **16 GB** |
| 可用硬盘 | **50 GB** | **100 GB** |
| 适合 | 账本 + 业务服务，可选功能少量开启 | 全开云端值班和读单，长期留存大量图片附件 |

- 不支持 ARM 机器（如树莓派、苹果芯片电脑）和 Windows/macOS 作为服务器。
- 安装预检只硬性拦截“可用磁盘少于 10 GB”；上表是长期运行的建议，请按它买机器。
- **不要买 4 GB 内存的机器。** 批量导入、出报表或备份时内存会顶到 5 GB 以上，
  4 GB 机器会被系统强制结束进程（内存耗尽），账本服务可能中途断掉。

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
| `bizhub-runtime` | 通用业务与 AI 运行服务 | 约 310 MiB | 默认 1024 MiB（计划参数可调） |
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
   - **只在公司内网用**：选 `private`，同事在公司网络里用浏览器打开
     `http://<内网地址>:<端口>/app`。内网明文访问需要在计划里显式写上
     `--allow-http-private`，计划会醒目标出来。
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
不要从 `main` 借参数。下文“先完成异地备份和恢复演练，才解锁登录和录入”
这一安全约定从下一个经核验的固定版本起生效，表中较早的固定版本不含它。

### 第 1 步：选定固定版本

**绝不从 `main` 或其他会变动的分支直接装机。**

| 渠道 | 固定版本 | 身份 | 用途 |
| --- | --- | --- | --- |
| 稳定版 | [`v0.3.0`](https://github.com/kingcharleslzy-ai/bizhub-installer/releases/tag/v0.3.0) | `1782417f4b05bb8abf657066f217453410128b92` | 旧版单公司部署（早期内核，不含上文通用版能力；作为预览版出问题时的稳定回退基线） |
| 预览版 | [`v0.8.0-preview.3`](https://github.com/kingcharleslzy-ai/bizhub-installer/releases/tag/v0.8.0-preview.3) | 解析并核验这个固定标签 | ERPNext + 通用 BOS + 预构建网页入口的一键整套（通用底座 `3b94d5fce13c`） |

稳定版通过了全新 Ubuntu 24.04 安装、业务流程、备份恢复演练、敏感信息扫描和
全新 AI 助手插件测试。每套真实部署在客户数据进入前，仍须自行核验自己的
HTTPS 证书、域名或 Cloudflare Tunnel。

预览版是预发布版本，不替代稳定版的默认地位，也不授权迁移客户数据、切换
正式写入方或装进已有的私有系统。

### 第 2 步：交给 AI 助手装后端

在 WorkBuddy 或其他支持标准插件和技能的 AI 助手里说：

> 请帮我按 `kingcharleslzy-ai/bizhub-installer` 的固定版本 `<tag>` 装一套 BizHub。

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
codex plugin marketplace add kingcharleslzy-ai/bizhub-installer \
  --ref <VERIFIED_COMMIT>
codex plugin add bizhub-core@bizhub-public
codex plugin list --json
```

最后的回读必须正好显示一个来自 `bizhub-public`、已启用、版本与固定版本一致的
`bizhub-core`。如果你的助手没有这些命令，就在它的插件目录里添加同一个钉住
提交号的仓库来源。不要把文件复制进全局技能目录，也不要再注册第二个 MCP。

**也可以自己用命令行装**：在目标机上取出同一个固定版本，通过你已批准的 SSH
会话运行：

```bash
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
`private` 必须写明一个内网地址；`loopback` 只供本机或 SSH 端口转发访问。
计划会绑定内存、额外交换空间、CPU 和进程数上限，`verify` 同时核对 Docker
设置和容器实际生效的 cgroup v2 数值，缺失、无限制、读不出或对不上都算失败。

固定路径：配置 `/etc/bizhub`；数据库和安装状态 `/var/lib/bizhub`；备份
`/var/backups/bizhub`。

### 第 3 步：做异地备份和恢复演练

新装好的站点处于**样板状态**：能打开页面、看运行状态，但登录、上传和业务录入
都被锁住，要先完成两件事才解锁：

1. 配好定时的 `restic` 加密异地备份（S3 HTTPS 或 SFTP，放在另一个故障域）；
2. 在另一台干净、独立的机器上用最新备份做一次恢复演练，演练通过后在原机上
   按计划校验码显式批准开放业务。

本机目录、第二块硬盘或演练快照都不能解锁正式使用。完整步骤见
[运维手册](docs/operations.md)。

### 第 4 步：打开电脑端和手机端

不用另建前端，浏览器直接打开：

- **电脑网页版**：`https://<你的域名>/app`（内网方式为 `http://<内网地址>:<端口>/app`）；
- **手机网页版**：`https://<你的域名>/app/mobile`，可在手机浏览器里“添加到主屏幕”。

桌面端和手机 App 目前为内测，连接方式见
[桌面端说明](desktop/README.md) 和 [手机端内测指南](docs/mobile-internal-beta.md)。

如需让 AI 助手通过 `bizhub-mcp` 读取这套系统，只配置三项：
`BIZHUB_INSTANCE_URL`、`BIZHUB_ADMIN_USERNAME` 和本机密码文件
`BIZHUB_ADMIN_PASSWORD_FILE`。密码不要写进 MCP 参数、仓库、计划、日志或聊天。

### 第 5 步：系统内五步开箱，然后录真实业务

用管理员账号登录电脑网页版，按系统内“五步开箱”向导完成（具体步骤名称以系统内向导为准）：

1. 核对公司主体、财年和会计科目；
2. 按需填写大模型钥匙；
3. 按需配置收件渠道（邮箱、企业微信、飞书、钉钉）；
4. 选择新开账，或按官方模板导入六类主档和期初老账；
5. 核对期初结果，确认无误后开始录入真实业务。

所有正式写入都走“预览 → 你明确批准 → 写入 → 精确回读”。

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

全局后台循环和所有可选工人默认关闭。每个计划用一个 `--worker` 选择一种工人，
`--worker off` 关闭；不写则保留现有选择。安装的镜像必须实现该角色及其防护。
详见[工人前提和签名镜像组](docs/operations.md#generic-workers)。

预览版 `v0.8.0-preview.3` 只支持**在线大模型接口值班**，且默认关闭：先停掉
其他调度，把模型钥匙（如 `DEEPSEEK_API_KEY`）写进仅 root 可读的
`/etc/bizhub/secrets.env`，用 `--cloud-duty agno_api` 生成计划并按校验码批准；
`--cloud-duty off` 关闭。值班工人只读自己被分配的未关闭任务和评论，只能评论建议，
不能改任务状态、审批、改派或执行记账动作；它不持有数据库登录、管理员令牌或读单钥匙。

## 数据接入

当前通用版接受类型化的主档、库存、采购和销售动作。客户自己的 CSV、JSON、
ERP、邮件和浏览器适配器放在服务器之外，同样走预览、批准、写入和回读，
不直接访问数据库。详见[数据与动作合同](docs/data-import.md)。

## 文档

| 主题 | 文档 |
| --- | --- |
| 目标机运维：备份、恢复、升级、回退、卸载 | [运维手册](docs/operations.md) |
| 当前类型化动作和历史导入边界 | [数据与动作合同](docs/data-import.md) |
| 内核、模块、能力与拆分方向 | [模块化架构](docs/modular-architecture.md) |
| 公开桌面端外壳、账号查找和本地边界 | [桌面端 v0.1 边界](docs/desktop-v01-boundary.md) |
| 桌面端实现与核验记录 | [桌面端说明](desktop/README.md)、[D1](docs/verification/desktop-d1-cloud-shell-2026-08-25.md)、[D2](docs/verification/desktop-d2-local-generic-2026-08-25.md)、[D3](docs/verification/desktop-d3-windows-x64-2026-08-26.md) |
| 手机端内测 | [手机端内测指南](docs/mobile-internal-beta.md) |
| 客户的 AI 助手怎样选择配置、映射、技能或模块 | [Agent evolution](docs/agent-evolution.md) |
| 私有只读扩展边界 | [Read-only extension](docs/read-only-extension.md) |
| 通用产物身份与双配置镜像边界 | [Common artifact delivery](docs/common-artifact-delivery.md) |
| 已退役的旧公开内核 | [Legacy core retirement](docs/legacy-core-retirement.md) |
| 公开交付审查对象与关卡 | [CP-5 public delivery report](docs/cp-5-public-delivery-report.md) |
| 仅文档形式的客户技能指引 | [Customer Skill extension](docs/customer-skill-extension.md) |
| 虚构样板公司演练包 | [样板包说明](docs/qingyu-sample-pack.md) |
| 漏洞报告与支持版本 | [Security policy](SECURITY.md) |
| 各版本不可变核验记录 | [Verification records](docs/verification/) |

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

BizHub BOS is a digitalization and AI platform for small and medium-sized
businesses. This repository installs one private, single-company stack per
customer: an independent ERPNext ledger on MariaDB 11.8, one Generic BOS
AI/gateway runtime (`BIZHUB_RUNTIME_PROFILE_ID=generic`), and one prebuilt
static web edge with desktop and mobile web pages. All parts come from pinned
immutable public container images; the target never builds frontend code.

- **Install only from a fixed release** listed above, never from `main`.
- **Hardware**: Ubuntu 24.04 x86_64 with Docker Engine and Compose v2. Minimum
  4 cores, 8 GB RAM plus 4 GB swap, and 50 GB free disk; recommended 4 cores,
  16 GB RAM and 100 GB disk. Do not use a 4 GB machine: steady usage is about
  3.5–4.5 GiB and peaks reach 5.0–5.5 GiB.
- **Agent flow**: verify the tag, commit and checksums; install exactly one
  `bizhub-core` plugin with one `bizhub-bootstrap` Skill and one `bizhub-mcp`;
  run preflight and plan; mutate only after the user approves the exact plan
  hash; the user types the administrator password in the target's TTY.
- **Before real data**: configure scheduled encrypted offsite backup and pass
  a restore drill on an independent host; then open `/app` (desktop web) or
  `/app/mobile` (mobile web) and complete the in-app five-step onboarding.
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
