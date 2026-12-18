# 桌面端更新与发布合同

## 结论

桌面端（`BizHub Desktop`）用成熟开源组件打包和更新，不再自写更新器：

- 打包：[electron-builder](https://www.electron.build/)。Windows 出 NSIS 一键安装包，macOS 出 `dmg` 和 `zip`（仅 Apple 芯片）。
- 更新：[electron-updater](https://www.electron.build/auto-update)。下载、`sha512` 校验、Windows 签名核对、替换安装和重启都由它完成。
- 构建：只用 GitHub 官方托管机（`.github/workflows/desktop.yml`），不用任何自托管机。

显示名 `BizHub Desktop` 和应用标识 `com.bizhub.desktop` 不变，所以用户数据目录不变（Windows `%APPDATA%\BizHub Desktop`，macOS `~/Library/Application Support/BizHub Desktop`），换装后老用户不用重新登录。程序启动时把这个目录写成固定路径，作为保险。

## 客户端怎么找新版

1. 启动约 3 秒后按 `desktop/config/update-channel.json` 的间隔（默认 24 小时）自动检查；菜单“检查更新…”和登录页可随时手动检查。开发版和冒烟测试不检查。
2. 读本仓 GitHub 发布列表，挑最新一个标签以 `desktop-v` 开头、非草稿、带本平台更新清单（Windows `latest.yml`，macOS `latest-mac.yml`）的发布。本仓同时发服务端、手机端等产品，所以要先按前缀挑出桌面版。
3. 把这个发布的下载地址交给 electron-updater 的通用（generic）来源，由它比较版本、下载、校验。
4. 连 GitHub 出错时（国内网络常见），若配置了 `mirror_url`，切到这个通用镜像源再试一次。镜像源里要放与 GitHub 发布同一份 `latest.yml`／`latest-mac.yml` 和安装包。默认不配镜像。
5. 下载完弹框，用户点“重启并更新”后关闭当前工作区，Windows 静默安装并自动重开，macOS 由系统更新框架替换并重开。用户点“稍后”，退出程序时自动装上。

macOS 自动更新要求新旧版用同一个开发者证书签名；Windows 安装包若已签名，electron-updater 会核对发布者与当前版一致。

## 老版本（0.1.37 及以前）怎么过渡

老版本用的是自写更新器，只认发布里附带的 `desktop-update.json`（`bizhub.desktop-update.v1`）。发布流程继续生成这份老格式清单：

- Windows 一项（类型仍写 `windows-squirrel-setup`）指向新的 NSIS 安装包。老更新器只核大小、哈希和签名，然后直接运行这个 `.exe`。
- macOS 一项指向新的 `zip`；包内根目录仍是 `BizHub Desktop.app`，包标识与开发者团队不变。

NSIS 安装包在安装前若发现旧 Squirrel 安装（`%LOCALAPPDATA%\bizhub_desktop\Update.exe`），先静默调用它卸掉旧程序、旧快捷方式和旧开机自启项，再装新版；`%APPDATA%\BizHub Desktop` 里的登录信息与偏好不动。老格式清单保留到老版本基本升完再停发。

## 发布

在 `main` 上手动触发 `Desktop` 工作流：

- 不勾“发布”：用仓库机密里的苹果证书签名并公证，核验后只留构建产物一天，不建发布。
- 勾“发布”：另建一个内部预发布，标签 `desktop-v<版本>-internal.<运行序号>`，附 Windows 安装包、macOS `dmg`／`zip`、各自的 `.blockmap`、`latest.yml`、`latest-mac.yml` 和老格式 `desktop-update.json`。

拉取请求和日常推送只做不签名的测试、打包和冒烟，不接触任何机密。Windows 证书配进仓库机密 `BIZHUB_WINDOWS_CERTIFICATE_P12_BASE64`、`BIZHUB_WINDOWS_CERTIFICATE_PASSWORD` 后自动签名；没配就出未签名安装包。

## 没实测、要在真机上走一遍的

真 Windows 10/11 上装着 0.1.37 时：从 0.1.37 一键升到新 NSIS 版、确认不用重新登录、旧 Squirrel 目录和旧快捷方式被清掉、开机自启设置保留；再从新版用 electron-updater 升一版并回退一次。
