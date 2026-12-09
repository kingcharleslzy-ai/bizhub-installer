# BizHub BOS 通用手机客户端内测指南（iOS / Android / HarmonyOS NEXT）

本文档说明 `mobile/` 通用三端手机客户端内测工程的同源会话架构、单源白名单原生桥协议、语音连说短热保持策略与真机内测安装包产出步骤。

## 一、最快产出真机内测安装包（三行速查）

1. **苹果 iOS（TestFlight `.ipa`）**：在打包机传入你自己的苹果开发者团队号 `BIZHUB_APPLE_TEAM_ID=<10位团队号>`（或写在本机不入库的 `mobile/ios/LocalSigning.xcconfig`）及 App Store Connect API 密钥环境变量（`BIZHUB_APPLE_API_KEY_FILE`、`BIZHUB_APPLE_API_KEY_ID`、`BIZHUB_APPLE_API_ISSUER`），执行 `bash mobile/scripts/build-ios-testflight-ipa.sh --upload-testflight`，脚本自动在临时目录生成动态 `ExportOptions.plist`、归档签名并直传 TestFlight。
2. **安卓 Android（兼容鸿蒙 4.x，`.apk`）**：安装 JDK 21（Capacitor 8 要求）与 Android SDK（`brew install openjdk@21 && brew install --cask android-commandlinetools && sdkmanager "platforms;android-36" "build-tools;36.0.0"`），执行 `bash mobile/scripts/build-android-internal-apk.sh`，即可在 `mobile/out/` 产出已验签的内测 `.apk`。
3. **纯血鸿蒙 HarmonyOS NEXT（5.0+ `.hap` / `.app`）**：使用华为官方 `DevEco Studio 5.0+` 打开 `mobile/harmonyos-next/`，在 `File -> Project Structure -> Signing Configs` 勾选自动内测签名即可直接安装至纯血鸿蒙真机。

---

## 二、桌面同款同源架构与安全红线

- **未登录本地中立引导壳 ＋ 已登录同源加载企业手机端（零写死远程 `server.url`、彻底关闭 `CapacitorHttp` / `CapacitorCookies`）**：
  - `mobile/capacitor.config.json` 不写死任何远程 `server.url`，且显式关闭 `CapacitorHttp` 与 `CapacitorCookies`（确保企业页面上的 `window.fetch` 与 `XMLHttpRequest` 100% 保持系统原生 WebView 流式实现，SSE 流式回答“边想边出字”、`AbortController.abort()` 中途停下及 WebView `sid` Cookie 携带零劫持）；未绑定企业工作区时冷启动离线瞬开本地 `www/index.html` 中立引导壳；
  - 引导壳提供三路入口：① 输入企业账号由本地引导壳专用的 `resolveAccountDirectory` 原生 10s HTTPS POST 转发（锁定内置 `account-directory.json` `resolve_url`，无原生桥的浏览器环境自动回退 `fetch`），返回后在前端执行完整 SHA-256 摘要与内置 Ed25519 公钥（`bizhub-workspace-2026-08`）验签，匹配 1 家企业自动选中直进密码页，匹配 2～8 家企业展示 BOS 单选列表供点选切换；② 扫码或手填企业 HTTPS 地址；③ 免登录离线瞬开的 4 栏「先看看样板」通用商贸演示（满足 Apple App Review Guideline 2.1 & 2.5.2）；
  - 用户提交账号与密码后，原生层直连该企业服务器执行 `POST https://<企业域名>/api/method/login` 并紧接调用 `GET https://<企业域名>/api/method/bizhub_erp.api.desktop_boot` 校验返回 `200` 且 `message.user` 非空、不为 `'Guest'`（严格区分 `401/403` 账号密码错误、`429` 限流、`5xx`/断网不可达，失败时绝不绑定工作区）；
  - 登录核验通过后，将企业 HTTPS `origin` 与 ERPNext `sid` 加密存入系统硬件安全存储（iOS Keychain / Android Keystore AES-256-GCM / 纯血鸿蒙 `@kit.AssetStoreKit`），向原生 WebView Cookie 存储（`WKHTTPCookieStore` / `CookieManager` / `WebCookieManager`）种入 `HttpOnly; Secure; Path=/` 的 `sid` Cookie，随后直接导航至同源地址 `https://<企业域名>/app/mobile`，使 `frappe-ui` `/api/v2/...` 与同源 `wss://` 语音长连接天然携带认证会话；
  - 下次冷启动自动恢复 `sid` Cookie 并直达企业同源手机页；无网离线时自动回退至本地离线保护页（支持一键重试重连、切回离线样板或切换企业工作区，不裸露系统报错白屏）。
- **严格单源白名单注入 `window.BizHubNativeBridge`、苹果端三道 Capacitor 隔离与第三方外链拦截**：
  - 三端原生控制器在 WebView 导航拦截、DocumentStart 脚本注入、原生消息通道三道边界严格核验当前页面 `origin`：**仅当页面处于本地内置引导壳源，或精确等于硬件钥匙串当前唯一绑定的企业 HTTPS `origin` 时**，才注入并响应 `window.BizHubNativeBridge`（鸿蒙端在 `loadUrl` 前通过 `onBoundOriginChanged` 先刷新 `javaScriptOnDocumentStart` `ScriptItem` 白名单再导航）；
  - 苹果端 `BizHubBridgeViewController` 对 Capacitor 自身的 `capacitorCoreUserScripts` 逐条包裹 `capacitor://localhost` 主源守卫（`forMainFrameOnly: true`），并用 `BizHubLocalOnlyScriptMessageProxy` 接管 `"bridge"` `WKScriptMessageHandler`：进入企业页面 `https://<企业域名>/app/mobile` 后 `window.Capacitor` 为 `undefined`，企业页面或任何子框架调用 `webkit.messageHandlers.bridge.postMessage` 一律当场静默丢弃；
  - 任何跳往第三方外部域名的链接一律拦截并交系统外部浏览器打开，绝不在非授信源暴露原生桥；
  - 业务页触发 `BizHubNativeBridge.switchWorkspace()` 或请求 `/api/method/logout` 时，原生层自动向该企业发送退出请求、清空钥匙串 `sid` 与工作区绑定、清掉 WebView Cookie 并回到本地中立引导壳。
- **公开仓零私有标识与零私钥入库**：
  - 应用包名统一为 `com.bizhub.bos.mobile`，显示名统一为 `BizHub BOS`；
  - 公开仓库内零硬编码个人/企业苹果开发者团队号，零 `.p8`、`.p12`、`.mobileprovision`、`.keystore`、`.jks` 签名凭据文件；iOS 签名团队号统一通过构建期环境变量 `BIZHUB_APPLE_TEAM_ID` 或本机 `.gitignore` 忽略的 `mobile/ios/LocalSigning.xcconfig` 注入；`Info.plist` 仅保留实际使用的 `NSMicrophoneUsageDescription`。

---

## 三、统一 `window.BizHubNativeBridge` 与「首按开麦 ＋ 15 秒连说短热保持」语音桥

三端在授信单源页面（本地引导壳源与唯一已绑定企业 HTTPS `origin`）注入一致的 `window.BizHubNativeBridge` 接口：

| 字段 / 方法 | 说明 |
|---|---|
| `platform` | `'ios' \| 'android' \| 'harmonyos'` |
| `appVersion` | 客户端版本号（如 `'0.1.0'`） |
| `getWorkspaceOrigin()` | 同步返回当前已绑定的企业服务器 HTTPS `origin`（未绑定时返回 `""`） |
| `resolveAccountDirectory({ url, body })` | 仅本地引导壳源可调用：锁定内置 `account-directory.json` `resolve_url` 执行 10s 无重定向 HTTPS POST 转发并返回 `{ status, bodyText }` 供前端做 Ed25519 验签（企业页面不暴露该接口） |
| `loginWorkspace({ origin, accountId, password })` | 仅本地引导壳源可调用：原生执行 `/api/method/login` ＋ `/api/method/bizhub_erp.api.desktop_boot` 校验、写入硬件安全存储、种入 WebView `sid` Cookie 并加载 `https://<企业域名>/app/mobile` |
| `reconnectWorkspace()` | 恢复已保存的同源 `sid` Cookie 并重连 `https://<企业域名>/app/mobile` |
| `haptic(style)` | 触发 `'light' \| 'medium' \| 'warning'` 原生触感反馈 |
| `switchWorkspace()` | 立即释放麦克风，向企业发送退出请求，清空硬件钥匙串 `sid`、工作区绑定与 WebView Cookie，返回本地中立引导壳 |
| `voice.start(onPcmChunk, onLevel)` | **首按才激活麦克风**（打开页面不自动开麦、不亮录音灯、不打断后台音乐）：按下 `< 20ms` 触发轻触震动；若处于松手后 15 秒连说热窗口内，零冷启动瞬时带出按下前 `150ms`（4,800 字节）内存环形预录帧防吞首字；随后在单一串行队列/单线程执行器上按严格先后顺序每 `100ms`（3,200 字节，`16000Hz / 单声道 / 16-bit S16LE`）推送二进制 `ArrayBuffer` 与 `0..100` 音量值 |
| `voice.stop()` | 触发中等触感反馈，串行刷出残余尾帧，转入最多 **15 秒**内存环形预录短热待命（避免用户说错重按或连续追问时反复冷启吞首字、`NotReadableError` 竞态与蓝牙耳机 `A2DP ↔ HFP` 切档断音）；满 15 秒未再按自动彻底关闭硬件麦克风并恢复系统音频会话 |
| `voice.release()` | 立即取消 15 秒热保持定时器、彻底停止硬件录音并释放系统音频会话（iOS `setActive(false, options: .notifyOthersOnDeactivation)`）；关抽屉/组件卸载、页面切换或 App 退入后台（`visibilitychange` / `didEnterBackground` / `onPause` / `onBackground`）时瞬时自动触发 |

---

## 四、常用开发与自检命令

```bash
# 1. 同步纯净中立引导壳与离线商贸样板间到 www / ios / android / harmonyos-next
npm --prefix mobile run sync:web

# 2. 运行全部单元测试（登录错误严格分类、单源白名单与外链隔离、15s 短热保持与 150ms 预录顺序、按住移出按钮松手停录、Ed25519 验签）
npm --prefix mobile test

# 3. 运行公开边界自检（零客户私有词、零硬编码团队号、禁设远程 server.url、公钥指纹一致性、权限声明最小化）
npm --prefix mobile run verify:boundary
```
