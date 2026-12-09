# BizHub BOS 通用手机客户端内测指南（iOS / Android / HarmonyOS NEXT）

本文档说明 `mobile/` 通用三端手机客户端内测工程的架构边界、原生桥协议与真机内测安装包产出步骤。

## 一、最快产出真机内测安装包（三行速查）

1. **苹果 iOS（TestFlight `.ipa`）**：本机已就位完整 `Xcode.app`（`iOS SDK`），直接注入 App Store Connect API 密钥环境变量（`BIZHUB_APPLE_API_KEY_FILE`、`BIZHUB_APPLE_API_KEY_ID`、`BIZHUB_APPLE_API_ISSUER`）后执行 `bash mobile/scripts/build-ios-testflight-ipa.sh --upload-testflight`，脚本自动切换 `DEVELOPER_DIR`、按团队号 `7N52BW6UTQ` 归档签名并直传 TestFlight。
2. **安卓 Android（兼容鸿蒙 4.x，`.apk`）**：本机当前尚未装 JDK 与 Android SDK，先执行一行 `brew install --cask temurin@17 android-commandlinetools && sdkmanager "platforms;android-36" "build-tools;36.0.0"`，随后运行 `bash mobile/scripts/build-android-internal-apk.sh`，即可在 `mobile/out/` 产出已验签的内测 `.apk`。
3. **纯血鸿蒙 HarmonyOS NEXT（5.0+ `.hap` / `.app`）**：待华为开发者账号注册完成后，用华为官方 `DevEco Studio 5.0+` 打开 `mobile/harmonyos-next/`，在 `File -> Project Structure -> Signing Configs` 勾选自动内测签名即可直接安装至纯血鸿蒙真机。

---

## 二、通用中立架构与安全红线

- **100% 本地静态外壳（零违规远程 `server.url`）**：
  - iOS 与 Android 基于官方 Capacitor 8 工程构建，纯血鸿蒙基于华为官方 Stage 模型（API 12+ `@kit.ArkWeb`）构建；
  - 所有静态外壳资源均打包在应用本地 `www/` 目录内，离线冷启动即可瞬开；**严禁**在 `capacitor.config.json` 中配置远程 `server.url`，仅通过 `HTTPS` / `WSS` 请求用户授权绑定的企业服务器业务接口（符合 Apple App Review Guideline 2.5.2）。
- **中立账号自动寻址与 Ed25519 数字签名验签**：
  - 复用桌面端同一套中立寻址配置（`mobile/config/account-directory.json`）与公钥信任锚点（`mobile/config/trusted-connection-keys.json`，公钥 ID `bizhub-workspace-2026-08`）；
  - 用户输入企业账号、邮箱或手机号后，客户端规范化账号并计算 SHA-256 摘要，请求 `POST /v1/desktop/workspaces/resolve`（绝不向寻址目录发送密码），经内置 Ed25519 公钥校验签名信封通过后，才将企业服务器 `origin` 写入系统硬件安全存储；
  - 同时提供**「扫码或手填企业服务器网址」**私有部署兜底绑定入口，以及免登录离线**「先看看样板」**通用商贸 4 页签演示台账（满足 Apple App Review Guideline 2.1 免账号审核要求）。
- **零私钥入库**：
  - 应用包名统一为 `com.bizhub.bos.mobile`，显示名统一为 `BizHub BOS`，公开团队号为 `7N52BW6UTQ`；
  - 仓库内严禁存放任何 `.p8`、`.p12`、`.mobileprovision`、`.keystore`、`.jks` 或私钥密文，所有签名凭据均由打包机钥匙串或环境变量在构建期注入。

---

## 三、统一 `window.BizHubNativeBridge` 与 16kHz 环形缓冲语音桥

三端在页面文档初始化阶段（Document Start）注入完全一致的 `window.BizHubNativeBridge` 接口：

| 字段 / 方法 | 说明 |
|---|---|
| `platform` | `'ios' \| 'android' \| 'harmonyos'` |
| `appVersion` | 客户端版本号（如 `'0.1.0'`） |
| `getWorkspaceOrigin()` | 同步返回当前已绑定的企业服务器 HTTPS `origin`（未绑定时返回 `""`） |
| `setWorkspaceOrigin(origin)` | 校验 HTTPS `origin` 并持久化至系统安全存储（iOS Keychain / Android Keystore AES-256-GCM / 鸿蒙 AssetStoreKit） |
| `getAuthToken()` / `setAuthToken(token)` | 读写系统级加密存储中的会话凭证 |
| `haptic(style)` | 触发 `'light' \| 'medium' \| 'warning'` 原生触感反馈 |
| `switchWorkspace()` | 停止音频采集，清空已绑定的企业 `origin`、会话凭证与 WebView Cookie，返回中立启动引导页 |
| `voice.warmup()` | 请求麦克风权限并启动 `16000Hz / 单声道 / 16-bit S16LE` 硬件采集，滚动维护最新 `150ms`（4,800 字节）内存环形预录缓冲区 |
| `voice.start(onPcmChunk, onLevel)` | `< 20ms` 触发轻触反馈，先吐出环形缓冲区内的 `150ms` 预录音频（消除按下瞬间开口首字被吞），随后每 `100ms`（3,200 字节）回调二进制 `ArrayBuffer` 与 `0..100` RMS 音量 |
| `voice.stop()` | 触发中等触感反馈，刷出残余尾帧，切回 `150ms` 预热环形缓冲待命状态 |
| `voice.release()` | 彻底停止音频引擎并释放系统音频会话；App 退入后台（iOS `didEnterBackground` / Android `onPause` / 鸿蒙 `onBackground`）时自动触发，杜绝后台麦克风占用与耗电 |

---

## 四、常用开发与自检命令

```bash
# 1. 同步中立启动外壳（或传入 --frontend-dir <前端目录> 同步通用 profile 前端包）到 www / ios / android / harmonyos-next
npm --prefix mobile run sync:web

# 2. 运行全部单元测试（寻址哈希、Ed25519 验签、150ms 环形预录零丢首字、三端原生桥协议、390x844 外壳结构）
npm --prefix mobile test

# 3. 运行公开边界自检（零客户私有词、禁设远程 server.url、Ed25519 公钥指纹一致性、权限声明完整性）
npm --prefix mobile run verify:boundary
```
