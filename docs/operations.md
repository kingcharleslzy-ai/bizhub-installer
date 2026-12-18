# 运维与灾备手册（Operations）

所有运维命令均在已核验的 Ubuntu 24.04（x86_64）目标主机、固定版本检出目录内执行。`bizhubctl status` 与 `bizhubctl preflight` 为只读检查；其余变更命令均需 `root` 权限并自动获取 `/run/bizhubctl.lock` 互斥锁，需要审批令牌的操作必须传入精确审批字符串。

---

## 第 0 步：开放业务、每晚备份与按需恢复演练

新装完的站点处于样板保护态（`GET /backup-status.json` 返回 `site_stage: "new_install"`），能看页面和运行状态，登录和录入锁住。**开放业务只要管理员显式批准一次，不以异地备份或恢复演练为前提。**

### 1. 管理员显式开放业务

```bash
sudo ./bizhubctl restart --open-business --approve open-business:CURRENT_PLAN_HASH
```

这一条命令会：

- 把站点切到 `site_stage: "live"`，登录、录入、外部助手钥匙随即可用；
- 自动写入并启用每晚本机备份定时器（`/etc/systemd/system/bizhub-backup.service` 与 `bizhub-backup.timer`，每天凌晨 2:30 左右运行 `bizhubctl backup --label scheduled`）。若这两个文件已由运维自己写过（文件开头没有 `# Managed by bizhubctl` 标记），安装器不改它们；
- 给新站 72 小时宽限：`grace_until` 写进安装状态并在 `/backup-status.json` 显示，重启、升级都不会重置。宽限内不出备份红条。

`sample` 样板和未签名演练计划不能开放业务。

### 2. 备份：本机每晚自动，配了异地就双备

每次 `bizhubctl backup`（定时或手动）都先停写做一份一致的完整备份集，放在本机 `/var/backups/bizhub/local/`（目录 `0700`，默认保留最近 7 份）。备份集就是 ERPNext 官方 `bench backup --with-files` 的数据库与附件文件，外加企业参数包、持久会话库和清单，必要时可用官方 `bench restore` 还原。

想换目录或保留份数，写一个仅 `root` 可读的 `/etc/bizhub/backup.env`：

```ini
LOCAL_BACKUP_DIR=/mnt/backup-disk
LOCAL_BACKUP_KEEP=14
```

（实际备份放在 `LOCAL_BACKUP_DIR/local/` 子目录，安装器只清理这个子目录里的旧备份。）

**本机备份防不了整机损坏**，所以建议再配异地加密仓库。在目标机安装发行版自带 `restic`，准备独立故障域的 S3 HTTPS、SFTP、REST HTTPS 或 rclone 远端（同机目录不算异地；密码与访问凭据另存离线副本，严禁放进代码检出目录、容器卷或命令行参数）。以 `root` 创建权限 `0600` 的 `/etc/bizhub/restic.env` 与独立密码文件（`0600`）：

```ini
RESTIC_REPOSITORY=sftp:backup@vault.example.org:/srv/offsite/example
RESTIC_PASSWORD_FILE=/etc/bizhub/offsite-password
RECOVERY_OWNER=operations
FAILURE_DOMAIN=independent-vault
RETENTION=30-days
```

（若使用 S3 对象存储，填写 `s3:https://objects.example.org/bucket/site` 并在同文件配置 `AWS_ACCESS_KEY_ID` 与 `AWS_SECRET_ACCESS_KEY`。）初始化新仓库一次（`restic init`）后，下一次备份就会把同一份本机备份集再加密上传到异地。手动跑一次看结果：

```bash
sudo ./bizhubctl backup
sudo ./bizhubctl status
```

### 3. 三个状态分开看，备份断了只提醒、不拦写

`bizhubctl status` 的 `backup` 段和 `/backup-status.json` 把三件事分开显示：

| 字段 | 意思 |
| --- | --- |
| `local_backup` | 本机备份完成没有（`ok` / `failed` / `never`）、最近一次成功时间、保留份数 |
| `offsite_backup` | 异地已上传没有（`ok` / `failed` / `not_configured`）、最近一次成功时间 |
| `restore_drill` | 恢复演练做过没有（`verified` / `never`）、时间和方式 |

新站宽限过后，异地备份 72 小时没有成功（包括一直没配），或本机备份失败、超过 48 小时没成功时：

- `/backup-status.json` 的 `alerts` 列出原因、`alert_message` 给出大白话提示、`status` 变为 `"failed"`，管理页顶上挂红条；
- 定时备份会给值班台落一条“备份提醒”待办（同一提醒未关闭前不重复落）；
- **记账、收群消息和值班台照常工作，不拦写。**

修好备份后再跑一次 `sudo ./bizhubctl backup`，提醒自动消失。

### 4. 恢复演练：管理员按需运行

恢复演练不是开业前提，客户想确认“备份真能拉回来”时随时可以做（二选一）：

- **单机同机隔离演练**：空闲内存 `MemAvailable ≥ 2.5 GiB` 时在正式机执行：
  ```bash
  sudo ./bizhubctl verify-offsite-drill
  ```
  命令从异地加密 `restic` 仓库拉回最新快照，在无固定容器名、纯内网、零端口映射、零挂载正式卷的临时三容器环境（`db` + `redis-cache` + `erp`）内完整还原，核对核心单据与总账库存表、附件摘要、表结构、企业参数包、持久会话库及加密凭据可解与换钥回读，随后销毁临时环境（正式站不停机）。成功后结果自动记进 `restore_drill`，命令输出里的 `guide` 是给客户看的结果说明：**它只证明异地备份拉得回来，不等同第二台独立机器接管。**
- **双机异机演练**：在另一台干净主机准备相同版本与公司计划（关闭可选后台工人），从异地仓库拉取快照完整还原：
  ```bash
  sudo ./bizhubctl restore --plan recovery.json --snapshot SNAPSHOT_ID \
    --approve restore:TARGET_PLAN_HASH:SNAPSHOT_ID
  ```
  还原主机核对完账本、附件、企业参数包、定制镜像包与持久会话库并重签服务钥匙后，保持在 `recovered_paused` 暂停隔离态，并把演练回执上传到异地仓库。

老版本的 `sudo ./bizhubctl restart --accept-drill RECEIPT_ID --approve activate:CURRENT_PLAN_HASH:RECEIPT_ID` 仍可用：它记下演练回执并开放业务，效果等同于先演练再 `--open-business`。

> **灾难接管硬边界**：`same_host_isolated` 回执绝不能用于 `restart --promote-recovery` 灾备接管。真正的整机故障切换必须在第二台独立恢复主机上，先物理隔离故障原机、核清时间窗口差异并配好新机 `bizhub-backup.timer` 后，显式执行：
> `sudo ./bizhubctl restart --promote-recovery --approve promote-fenced-reconciled:TARGET_PLAN_HASH:SNAPSHOT_ID`

（在合成样板环境上，`backup --rehearsal`、`restore --rehearsal` 与 `verify-offsite-drill --rehearsal` 仅用于本地沙盒演练，不能开放真实业务。）

### 5. 老装机升级

已经开放过业务的老站点升级到本版后：不会被重新锁住（以前异地备份租约过期导致的只读降级整段取消）；若还没有每晚定时器会自动补上；已有的演练回执显示为 `restore_drill: verified`。老站点没有宽限期，异地备份超过 72 小时没成功会直接出提醒。

---

## 外部智能助手钥匙、企业纯数据参数与离线故障草稿

### 1. 原生账号 API 钥匙签发与吊销（`bizhubctl ai-access`）

无需在终端或聊天框暴露登录密码，按需为标准 ERPNext 管理员/开发者账号（默认取站点管理员，也可通过 `--user` 指定具体账号）签发或吊销 `0600` 原生 API 钥匙文件（`~/.config/bizhub/ai-token.secret`）：

```bash
sudo ./bizhubctl ai-access issue --owner ubuntu
sudo ./bizhubctl ai-access status
sudo ./bizhubctl ai-access revoke --owner ubuntu
```

远程办公电脑也可由管理员登录网页本人会话调用 `POST /api/method/bizhub_ai_access`（或在 ERPNext 用户设置页生成 API Key）单次保存钥匙。开放业务后，管理员/开发者账号拥有全权，普通员工账号天然受其 ERPNext 角色权限约束；改重大配置或大批量导入前建议先执行一次 `sudo ./bizhubctl backup`。

### 2. 企业纯数据参数增量更新（`bizhubctl set-profile`）

无需打包代码镜像即可登记日常表单选填自定义栏（`customFormFields`）、同源扩展视图目录（`customViews`）或总管只读问答术语（`customGlossary`，上限 4,000 字）：

```bash
sudo ./bizhubctl set-profile /path/to/profile-patch.json
```

命令在 Python 内严格校验纯数据结构（拒绝任何密钥、令牌或内部状态键 `live_books`），与现值增量合并后通过 `frappe.installer.update_site_config` 写回并清理缓存。

另有两个可选开关（不写就和以前完全一样）：

- `enabledBlocks`：要显示的业务块名单，例如 `["sales_settlement", "hr"]`；不写等于全部显示，写 `null` 恢复全部显示。名单里**明确有 `hr`** 时，会顺带装上镜像自带的 ERPNext 官方人事应用 `hrms`（请假、排班、报销）；之后再把 `hr` 去掉只是不显示，已装的人事应用和数据不会卸掉。
- `scanDirectSubmit`：手机扫码办事是否直接提交，`true` 或 `false`；不写按 `false`（只出草稿，等人确认）。

### 3. 通用底座纯白名单离线故障草稿（`bizhubctl report-bug`）

```bash
sudo ./bizhubctl report-bug --module procurement --error-class ValueError --location bizhubctl:1200
```

命令 `100%` 不联网，仅根据受控模块枚举、异常类名、通用代码相对路径行号与公开镜像摘要在 `/var/lib/bizhub/bug-drafts/` 生成本地 Markdown 草稿，经脱敏扫描确认零敏感类别后供企业所有人审阅复制。

---

## 客户私有扩展包离线叠层（`bizhubctl custom`）

用于承载自定义查询报表、轻量事件钩子、极少数自定义单据及 `/ext/<slug>` 同源行业专属页面（数据库是 `Custom Field`、`Property Setter`、`Print Format` 的唯一正本，严禁在包内放 `fixtures/`）：

```bash
sudo ./bizhubctl custom init
sudo ./bizhubctl custom test
sudo ./bizhubctl custom apply
sudo ./bizhubctl custom rollback
```

- **`custom init`**：拷贝 `examples/customer-pack/` 标准骨架至 `/etc/bizhub/customer-pack/`，若站内已有 `bizhub_profile_pack` 则自动合并保留现值。
- **`custom test`**：核验宿主机空闲内存 `MemAvailable ≥ 2.5 GiB` → `docker build --network=none` 一行 `customer_pack.pth` 断网构建 `bizhub-erp-custom:<core12>-<pack12>` → 启动共用三容器临时栈 → 单向灌入正式库栏位结构 → 安装迁移并真跑全部自定义报表 SQL、`/ext/<slug>` 页面控制器及未登录拒绝测试 → 归档镜像至 `/var/lib/bizhub/custom-releases/` 并签发测试回执（正式站 0 秒停机）。
- **`custom apply`**：核验测试回执完全匹配且无在途 `Data Import` → 停写留存持久快照（`/var/lib/bizhub/custom-snapshots/` 保留最近 2 份） → 更新 `/var/lib/bizhub/custom-state.json`（由 `effective_erp_image()` 统一收口全部 6 处镜像身份核验） → **显式运行 `erp-configurator` 刷新并核验 `sites/apps.txt`** → 单迁移容器安装迁移并写回 `bizhub_profile_pack` → 重建启动全部 ERP 容器并回读成本保护锁。
- **`custom rollback`**：停站前先比对表结构摘要——**第一档（表结构未变且无新增自定义单据类型）**无损切回上一版镜像、重刷 `sites/apps.txt` 并保留期间全部新单；**第二档（表结构已变）**在停站前零停机安全拦截并提示按“未录新单恢复持久快照、已录新单向前发修复包”处置。

---

## 通用升级、回退、可选后台工人与卸载

### 1. 升级与回退（四档真实边界与持久冻结快照）

```bash
sudo ./bizhubctl update --plan next-plan.json --approve EXACT_PLAN_HASH
sudo ./bizhubctl rollback --approve rollback:CURRENT_PLAN_HASH
```

`bizhubctl update` 全程持有 `/run/bizhubctl.lock` 排他锁，按以下直线顺序安全推进，并严格按**四档真实边界**处置失败或回退（绝不作做不到的“自动回退”虚承诺）：

1. **停站前隔离预演与持久冻结快照流程**：
   - **前置检查与跨表结构预演**：停站前先核查无在途 `Data Import` 作业；若目标版本涉及底座镜像/表结构变更（或站点激活了 `customer-pack` 需按 `<new_core12>-<pack12>` 重新离线叠层），先在共用三容器临时栈（前置核验 `MemAvailable ≥ 2.5 GiB`、纯内网隔离、子进程超时与 `finally` 彻底销毁）导入现库自定义栏位与属性配置，完整跑通 `bench migrate` 与核心烟测（定制站含真调全部自定义报表 SQL 与 `/ext/<slug>` 页面检查）。
   - **持久受保护冻结快照（`/var/lib/bizhub/update-snapshots/<id>`）**：进入 `freeze` 停写后，先把升级前完整冻结快照（含整库校验摘要、数据库转储、公私附件、站点配置与 `profile_pack.json`、运行时持久卷及激活的定制包归档）落盘至 `/var/lib/bizhub/update-snapshots/<id>`（目录权限 `0700`，带 `manifest.json` 完整性校验，**自动保留最近 2 份完整快照**并清理残缺或更早副本）。
   - **封闭期迁移与放流前内网核验**：切换至目标镜像，**显式运行 `erp-configurator` 刷新并核验 `sites/apps.txt`**，以单次迁移容器执行 `bench migrate`，并在**尚未对外开门放流前**于内部网络完成数据库、账本后端、业务运行时及成本栏保护锁核验；全部绿灯后才解除停写放流，并在状态记录 `traffic_released: true`。

2. **升级与回退四档真实边界**：
   - **第一档（停站前预演或前置检查失败）**：临时栈迁移预演、内存核验或前置检查任一步失败直接返回报错详情，**正式站 0 秒停机、0 状态污染**。
   - **第二档（停写封闭期内迁移或放流前内部健康核验失败）**：此时从未对外放流且封闭停写证明完好，安装器直接调用 `restore_data` 从 `/var/lib/bizhub/update-snapshots/<id>` 还原数据库、`site_config.json`（含 `bizhub_profile_pack`）与旧 `custom-state.json`，切回旧镜像并重跑 `erp-configurator` 刷回 `sites/apps.txt`，重新拉起旧版容器组并通过健康核验后报“升级已中止并已确定性恢复至升级前快照”。
   - **第三档（已放流恢复营业后发现业务瑕疵）**：一旦解除停写恢复营业，**100% 严禁自动倒库**（防止冲掉放流后新录入的业务单据！）。凡表结构已发生演进，`bizhubctl rollback` 与 `bizhubctl custom rollback` 均在 `freeze` 前零停机拒绝自动倒库；此时只允许向前发布修复版本，或由管理员确认放流后确无新录单据再人工显式从备份恢复。
   - **第四档（无表结构变更的常规升级或定制切换）**：当表结构摘要与账本镜像兼容时，`bizhubctl rollback` 与 `bizhubctl custom rollback` 保持秒级切回上一版程序或定制镜像并重刷 `sites/apps.txt`，零动数据库、100% 保留期间全部新单。

3. **受限保护态与人工干预路径**：
   - 若封闭期内检出非预期的外部写入破坏了隔离证明，或自动还原／旧站拉起健康检查自身失败，安装器**绝不谎报已恢复**，会将站点锁定在 `restricted` 受限保护态（对外流量保持关闭），并在报错信息及 `/var/lib/bizhub/install-state.json` 的 `update_snapshot_path` 字段输出精确持久快照路径 `/var/lib/bizhub/update-snapshots/<id>`。
   - 人工干预步骤：先排查宿主机磁盘空间、容器状态或异常写入来源，核验 `/var/lib/bizhub/update-snapshots/<id>/manifest.json` 与异地加密 `restic` 仓库最新快照；如需在全新空白目标机从异地备份恢复，执行 `sudo ./bizhubctl restore --plan <plan.json> --snapshot <RESTIC_64HEX_ID> --approve restore:<PLAN_HASH>:<RESTIC_64HEX_ID>`，恢复核对账本与成本保护锁无误后再运行 `sudo ./bizhubctl verify` 验收。

### 2. 可选后台工人与资源核验

默认安装不启动外部消息消费或付费模型后台进程（`--worker off`）；如需启用单一已注册角色（`cloud_duty_desk`、`collector`、`generic_reader`、`health`），在计划中指定并在 `/etc/bizhub/secrets.env` 配齐对应通道凭据，各服务号按最小权限独立签发。

`bizhubctl status` 与 `bizhubctl verify` 同时核验容器运行状态、`effective_erp_image()` 有效镜像 ID 以及 Linux cgroup v2 的内存、附加交换空间、CPU 与进程数真实上限。

### 3. 卸载（保留全部数据与备份）

`bizhubctl uninstall` 仅停止并移除容器，完整保留 `/etc/bizhub`、`/var/lib/bizhub`、`/var/backups/bizhub` 与命名数据卷；永久销毁数据不在本命令行范围内，须由企业自行按档案留存制度另行决定。
