---
name: bizhub-bootstrap
description: 按 kingcharleslzy-ai/bizhub-bos 的固定版本，用大白话中文带用户从零装好一套私有「必知 · BizHub BOS」（ERPNext + 通用 BOS，单公司），并衔接到网页端登录和系统内五步开箱。Use when a user provides this repository URL or a fixed release tag, asks to deploy BizHub on Ubuntu 24.04 (cloud server or an always-on office host), configure the one BizHub MCP, or verify backup and restore. Keep passwords and keys out of chat, require the exact plan hash before mutation, and do not create extra generic Skills.
---

# 必知 · BizHub BOS 开箱（bizhub-bootstrap）

动手前先读一遍[共享 Agent 合同](references/agent-contract.md)。下面的流程是本公开
版本在安装和业务动作上的补充要求，不套用任何客户的私有规则。

部署只认仓库里的 `bizhubctl`；业务接口只认唯一的 `bizhub-mcp`。

## 怎么跟用户说话

- 一律用大白话中文，一次只问一件事；先说结果，再说下一步要用户做什么。
- 命令、参数、提交号和计划校验码原样展示，不翻译、不缩写。
- `bizhub_bootstrap_questions` 返回的英文问题，翻成大白话再问；不要求用户懂 Docker。
- 用户说“请帮我按 `kingcharleslzy-ai/bizhub-bos` 的固定版本 `<tag>` 装一套
  必知 · BizHub BOS”（或“装一套 BizHub”）时，从下面第 1 步开始。用户没给固定版本就先请他从仓库说明的固定版本表里
  选一个，不要替他用 `main`。

## 必须停下来等用户本人的 3 处

1. **装插件前**：列出全部插件、MCP、目标机、网络和文件改动，等用户同意。
2. **改机器前**：展示安装计划和计划校验码，等用户亲口确认**这个校验码**。
3. **设密码时**：请用户在目标机的交互终端里亲手输入管理员密码。

恢复、回退、开放业务等其他改动同样只按 `bizhubctl` 要求的精确批准串执行。

## 一条龙流程

### 1. 核对固定版本和校验和

核对仓库、发布标签、提交号和 `install/CHECKSUMS.sha256`。遇到会变动的分支、
有未提交改动的检出、校验和不符、重复的 BizHub MCP 或重复的 BizHub 开箱技能，
立即停下。回读确认本技能和 MCP 都来自唯一一个已启用、装在已核验发布提交上的
`bizhub-core@bizhub-public`；来源可信不等于获得改机器的授权。

### 2. 用大白话问清三件事

先调用 `bizhub_bootstrap_status`，再按 `deployment`、`access`、`company` 的顺序逐段提问。
任何时候都不在聊天里问密码。

- **目标机器**：云服务器，还是办公室里 24 小时开机的 Ubuntu 24.04（x86_64）主机
  （闲置台式机或迷你主机）。经用户已批准的 SSH 访问，只读查看 `nproc`、`free -h`、
  `df -h`，对照实测小微企业生产基线：
  - 最低安全起步：4 核、8 GB 内存（建议另配 4 GB 交换空间）、50 GB 可用硬盘；
  - 推荐：4 核、16 GB 内存、100 GB 硬盘；
  - 低于最低起步时如实说明批量导入、报表或备份高峰会内存耗尽，建议换机，不要把它
    说成“可以用”；不推荐会合盖休眠的个人笔记本。
- **访问方式**：
  - 只在这台机器上或通过 SSH 端口转发用 → `loopback`；
  - 只在公司内网用 → `private`（必须写明内网地址；明文 HTTP 还要显式加
    `--allow-http-private`，并向用户讲清楚）；
  - 已有域名和 HTTPS → `domain`；
  - 没有公网 IP、想在外面也能用 → `cloudflare`（Cloudflare Tunnel 加密通道，需要托管在
    Cloudflare 的域名，机器不开放端口）。
- **公司信息**：法定名称、显示名称、品牌简称、时区、币种、管理员用户名。

### 3. 预检 → 计划 → 等用户亲口确认校验码

1. 通过用户现有的 SSH 访问连接到用户批准的 Ubuntu 24.04 目标机，在那里运行
   `sudo ./bizhubctl preflight`。除非审过的计划单独明确包含，否则不装 Docker、
   不改 DNS、不开防火墙、不改通道。
2. 用确认过的公司和访问设置运行 `sudo ./bizhubctl plan`。向用户展示：来源提交、
   钉住的不可变容器镜像、目标机指纹、路径、网络绑定、CPU/内存/进程数上限、预期改动、
   回退方式和计划校验码。只有当实例必须只能通过目标机本身或 SSH 端口转发访问时才用
   `loopback`，这种方式下不加代理、不加公网路由。
3. 停下，等用户亲口确认这个精确的计划校验码。

### 4. 用户亲手输入密码完成安装

只有在用户批准这个精确校验码之后，才在交互终端里运行
`sudo ./bizhubctl install --plan ... --approve <hash>`。管理员密码由用户直接输入该终端。
目标机上不跑任何 Node/Vite 构建。

### 5. 核验、备份和恢复演练

运行 `sudo ./bizhubctl verify`，创建备份，并在接收真实客户数据前完成恢复演练。
用域名或 Cloudflare Tunnel 时，通过最终网址核验 HTTPS 和访问控制。

用大白话告诉用户：新装站点处于样板状态，能打开页面、看运行状态；登录、上传和业务
录入要等定时加密异地备份配好、并在另一台独立的干净机器上恢复演练通过、再按计划
校验码显式批准开放后才解锁。具体步骤按同一固定版本的 `docs/operations.md` 带用户做；
`restic` 的仓库密码和凭据由用户放进仅 root 可读的文件，不进聊天。

### 6. 登录网页端，走完五步开箱

业务开放后，带用户：

1. 在浏览器打开电脑网页版 `https://<域名>/app`（内网为 `http://<内网地址>:<端口>/app`），
   手机浏览器打开手机网页版 `https://<域名>/app/mobile`，不用另建前端。
2. 用管理员账号登录，按系统内“五步开箱”向导一步步走（以向导实际显示的步骤为准）：
   - 核对公司主体、财年和会计科目；
   - 按需填写大模型钥匙（由用户在系统页面或仅 root 可读的
     `/etc/bizhub/secrets.env` 里亲手填写，不进聊天）；
   - 按需配置收件渠道（邮箱、企业微信、飞书、钉钉），以该固定版本实际开放的为准；
   - 选择新开账，或按官方模板导入六类主档和期初；
   - 核对期初结果后再录真实业务。
   所有正式写入只走系统自己的“预览 → 用户明确批准 → 写入 → 精确回读”，助手不直接写数据。
3. 需要桌面端或手机 App 时，指向同一固定版本的 `desktop/README.md` 和
   `docs/mobile-internal-beta.md`，说明它们目前是内测。
4. 需要让助手读取这套系统时，只给这一个 MCP 配置 `BIZHUB_INSTANCE_URL`、
   `BIZHUB_ADMIN_USERNAME` 和本机的 `BIZHUB_ADMIN_PASSWORD_FILE`。密码绝不写进 MCP
   参数、仓库文件、计划、日志或聊天。

## 边界

- 一家公司、一个 ERPNext MariaDB 11.8 站点、一个通用 AI/网关运行服务、一个预构建的
  通用静态网页入口，全部来自钉住的不可变公开容器镜像。
- `uninstall` 保留配置、数据卷和备份。本版本不提供彻底清除操作。
- 只有当 `status` 显示有已核验的回退点，且用户精确批准 `rollback:<current_plan_hash>`
  时，才允许 `rollback`。
- 不新建任何通用 BizHub 技能。以后某个客户的重复流程需要技能时，指向同一固定版本里
  仅文档形式的 `docs/customer-skill-extension.md`。

## 停止条件

预检、校验和、目标机指纹、计划校验码、资源上限回读、健康、备份、恢复、HTTPS 或
回读核验任何一项失败，立即停下并报告确切卡点。不得用这些办法绕过失败的检查：
把 8080 端口公开暴露、关闭认证、直接改数据库、删除已有数据。
