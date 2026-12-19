# 必知 · BizHub BOS

**给中小企业的 AI 经营系统：一家公司一套，装在你自己的机器上。**

把群里的单据照片、聊天和邮件读成待办与候选单据，人确认后入账；账本用 ERPNext 官方复式记账，AI 只读同一本账回答问题，
任何正式写入都要你先看预览、再批准、最后回读核对。

## 三个入口

| 我想… | 去这里 |
| --- | --- |
| **先看看效果**（不用买机器，只放虚构数据） | [在线试用](https://qilinshuzhi.com/bizhub/try) |
| **让 AI 助手帮我装** | 见下方[让 AI 助手帮你装](#让-ai-助手帮你装) |
| **自己动手装 / 看硬件要求** | [自己动手装](docs/install.md)：Ubuntu 24.04 x86_64，最低 4 核、8 GB 内存（另配 4 GB 交换空间）、50 GB 硬盘 |

## 它能帮你做什么

| 能力 | 你得到什么 |
| --- | --- |
| **经营五数一路追溯** | 老板最关心的五个数（如资金、应收、应付、存货、本期销售）放在一屏；每个数都能点开，按期间一路追到原始单据，算式和逐笔明细能复核。 |
| **多渠道读单与待办协同** | 邮箱（IMAP）、企业微信、飞书、钉钉收件，不需要公网域名；AI 读单只出“候选”，要人确认的事统一进待办，同一件事只有一张卡、在哪点开都一样。 |
| **AI 总管查账** | 直接问“这个月还欠供应商多少”“这 8 件怎么算出来的”；AI 总管只用只读账号查 ERPNext 单据和报表，边查边汇报，回答带来源，和页面上的数是同一份。 |
| **进销存与财务底账** | 收货、发货、退货，库存分状态管理；数电票解析并与采购、销售单配对；银行、微信、支付宝三渠道对账；不装人事模块也能报销。 |
| **电脑端、手机端、电视大屏** | 电脑网页版和桌面客户端；苹果 iOS 液态玻璃质感的手机端（另有 Android、HarmonyOS NEXT 内测）；电视大屏是只读看板，用专门的只读查看账号登录。 |
| **开箱与搬老账** | 开账页提供「AI 助手引导」「样板体验」「手工开账」三种入口；老账按 ERPNext 官方模板导入主档，期初库存与未结应收应付经唯一开账负责方核平入账。 |
| **升级、回退和备份** | 升级保留现有账本，可回退到兼容的上一版程序；装完管理员批准一次即可录入，每晚自动本机备份，可再加 `restic` 加密异地备份；备份断了只提醒、不卡记账，恢复演练随时按需跑。 |

> [!NOTE]
> 能力随固定版本逐步开放。某个固定版本到底带哪些能力，以该版本的
> [更新记录](CHANGELOG.md)、该版本自带的说明和装后 `bizhubctl verify`
> 回读为准。当前正式通用版是 `v0.9.0`：三件镜像从公开镜像仓库按固定摘要增量拉取，
> 可选工人默认关闭、支持按需组合同时开启（多渠道收件、自动读单、云端值班）；桌面客户端与手机 App 仍是内测。

## 让 AI 助手帮你装

在 WorkBuddy、Codex 或其他支持标准插件与技能的 AI 助手里说一句：

> 请帮我按 `kingcharleslzy-ai/bizhub-bos` 的固定版本 `<tag>` 装一套必知 · BizHub BOS。

`<tag>` 从[固定版本表](docs/install.md#第-1-步选定固定版本)里选。助手会先核验标签、提交号和校验和，
只装一个插件、一个技能、一个 MCP，并在 3 处停下来等你本人：装插件前、改机器前
（确认 64 位计划校验码）、设管理员密码时（只在目标机终端里输入，不经过聊天）。
完整流程见[自己动手装](docs/install.md#从零到上线五步)。

助手所在环境的标准插件流程（Codex 命令行示例）：

```bash
codex plugin marketplace add kingcharleslzy-ai/bizhub-bos \
  --ref <VERIFIED_COMMIT>
codex plugin add bizhub-core@bizhub-public
codex plugin list --json
```

## 文档导航

| 我想… | 看这里 |
| --- | --- |
| **了解产品** | |
| 看整体架构、ERPNext 底座优先、镜像校验和权限隔离 | [通用架构与安全](docs/architecture/generic-core-and-security.md) |
| 看页面、手机液态玻璃和大屏的设计规范 | [界面与手机端设计规范](docs/design/bos-ui-and-mobile-glass.md) |
| 看内核、模块、能力与拆分方向 | [模块化架构](docs/modular-architecture.md) |
| **装机与运维** | |
| 硬件要求、从零装一套、安全边界 | [自己动手装](docs/install.md) |
| 备份、恢复、升级、回退、卸载 | [运维手册](docs/operations.md) |
| 通用产物身份与镜像边界 | [Common artifact delivery](docs/common-artifact-delivery.md) |
| 通用三镜像的源码与构建配方（后端、前端、账本扩展包，由上游单向导出；外人可用官方托管机原样重建） | [`core/`](core/)、[构建工作流](.github/workflows/generic-images.yml) |
| **接入一家企业** | |
| 交付路线、企业参数包和标准接口 | [必知 · BizHub BOS 三件套总纲](plugins/bizhub-core/docs/generic-bos-kit/README.md) |
| 企业页面怎么设计、怎么审 | [企业页面设计技能](docs/generic-bos-kit/bos-design/SKILL.md) |
| 类型化动作和历史导入边界 | [数据与动作合同](docs/data-import.md) |
| 客户的 AI 助手怎样选择配置、映射、技能或模块 | [Agent evolution](docs/agent-evolution.md)、[Customer Skill extension](docs/customer-skill-extension.md)、[Read-only extension](docs/read-only-extension.md) |
| 用虚构样板公司演练 | [样板包说明](docs/qingyu-sample-pack.md) |
| **客户端** | |
| 桌面客户端 | [桌面端说明](desktop/README.md)、[桌面端 v0.1 边界](docs/desktop-v01-boundary.md)、[更新与发布合同](docs/desktop-u1-update-contract.md) |
| 手机客户端内测 | [手机端内测指南](docs/mobile-internal-beta.md) |
| **参与开发** | |
| 协作规范、复用梯子、零私有词 | [AGENTS.md](AGENTS.md) |
| 漏洞报告与支持版本 | [Security policy](SECURITY.md) |
| 已退役的旧公开内核、公开交付审查 | [Legacy core retirement](docs/legacy-core-retirement.md)、[CP-5 public delivery report](docs/cp-5-public-delivery-report.md) |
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
- **Opening for business** (next fixed release after `v0.9.0`; `v0.9.0` still
  requires a restore drill first): the administrator approves once with
  `bizhubctl restart --open-business --approve open-business:<plan_hash>`.
  A nightly local backup is enabled automatically; an encrypted `restic`
  offsite repository is recommended and adds a second copy. Backup age never
  blocks writes: after a 72-hour new-site grace, a stale offsite backup shows a
  red banner and a duty-desk reminder. Restore drills (`verify-offsite-drill`)
  are an on-demand administrator command. Then open `/app` or `/app/mobile` and
  start opening books. Full steps: [docs/install.md](docs/install.md).
- **Safety**: provenance grants no host authority. Never send passwords,
  private keys, tokens, cookies, customer exports or databases through chat.
  Never expose the application port publicly or bypass a failed gate.

## 许可 / Licensing

本仓已正式开源，按目录分别授权，以 [LICENSE](LICENSE) 为准：

- **主体与文档**（`bizhubctl`、`deploy`、`desktop`、`mobile`、`scripts`、`tests`、`.github`、`docs` 等）：
  [AGPL-3.0-or-later](LICENSES/AGPL-3.0-or-later.txt)，另可向维护者取得[商业授权](COMMERCIAL.md)。
- **安装清单、插件说明与样例**（`install`、`plugins/bizhub-core`、`examples`、`AGENTS.md` 等）：
  [MIT](LICENSES/MIT.txt)，方便直接参考、集成和修改。
- **账本扩展包**（`core/erpnext_apps/bizhub_erp`）：[GPL-3.0-or-later](LICENSES/GPL-3.0-or-later.txt)，与 ERPNext 一致。
- **第三方组件**保留原许可，清单见 [NOTICE](NOTICE)。

想参与贡献，先读 [CONTRIBUTING.md](CONTRIBUTING.md)：提交合并请求即同意其中写明的授权条款（含允许维护者另行商业授权）。

**English**: per-directory licenses as stated in [LICENSE](LICENSE) — AGPL-3.0-or-later for the
main body and documentation, with an optional [commercial license](COMMERCIAL.md); MIT for the
install manifests, plugin guidance and samples; GPL-3.0-or-later for the ERPNext ledger extension
package (`core/erpnext_apps/bizhub_erp`); third-party components keep their original licenses (see [NOTICE](NOTICE)).
Contributions are accepted under the terms in [CONTRIBUTING.md](CONTRIBUTING.md).
