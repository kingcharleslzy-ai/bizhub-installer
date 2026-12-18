# BizHub Desktop (Pure Cloud Workspace Shell)

This directory contains the customer-neutral Electron desktop shell for BizHub BOS
(Chinese brand: 必知 · BizHub BOS; the installed app and icon name stay `BizHub BOS`).
One login form connects users to their signed cloud enterprise Workspace:

```text
account + password -> account-only HTTPS directory -> signed cloud Workspace -> same-origin ERPNext login
```

The legacy local SQLite Runtime (`bizhub-runtime`), local single-machine setup, and
offline guest demo were removed. The package contains no Python runtime, no SQLite
database or writer, and no customer-private Profile, rule, endpoint, or credential.

## Architecture & Security Boundaries

- **Unauthenticated Shell**: Uses a bundled, customer-neutral blurred workbench
  backdrop; loads no remote business page or customer data before login.
- **Account Discovery**: Sends only the normalized account identifier to the
  customer-neutral HTTPS account directory and never sends the password. Verifies
  each returned Ed25519-signed, expiring connection envelope (`runtime_mode=cloud`,
  `data_authority_mode=cloud`, with ±120s clock-skew tolerance) before every open.
- **Same-Origin ERPNext Login**: Submits the password only to the verified
  Workspace's same-origin ERPNext login route and stores revocable sessions
  encrypted via Electron `safeStorage` (atomic write, `0600` permissions).
- **Isolated Cloud Session**: Each account/Workspace pair uses a persistent
  partition with strict origin allowlists, `nodeIntegration: false`,
  `contextIsolation: true`, `sandbox: true`, and `webSecurity: true`.
- **External Links**: New-window links open in the system browser only for the
  connected Workspace's own HTTPS origins/subdomains plus the official download
  hosts (`qilinshuzhi.com`, `www.qilinshuzhi.com`, `testflight.apple.com`).
- **Background & Tray**: Closing the window hides it in the background while
  retaining the connected cloud Workspace; explicit quit ends the process.
- **Updates**: Packaged with `electron-builder` (Windows NSIS, macOS dmg/zip) and
  updated by `electron-updater` from the newest `desktop-v*` GitHub Release that
  carries `latest.yml` / `latest-mac.yml`, with an optional generic mirror retry.
  See [`desktop-u1-update-contract.md`](../docs/desktop-u1-update-contract.md).

## 麦克风权限

- 只放行业务页的音频采集（总监助手按住说话）：仅限 Connection Profile 的
  `allowed_origins`，权限必须是 `media` 且类型恰为 `audio`。视频、屏幕共享、
  定位、通知、剪贴板等其他权限一律拒绝，Shell 主窗口（`bizhub-shell://app`）
  仍拒绝全部权限。
- macOS：首次按住说话时由系统弹出麦克风授权（用途说明写在 `Info.plist` 的
  `NSMicrophoneUsageDescription`）；已拒绝则需在“系统设置 → 隐私与安全性 → 麦克风”
  里打开。签名主程序的 entitlements 含 `com.apple.security.device.audio-input`。
- Windows：无额外配置，沿用系统麦克风隐私设置。

## Maintainer Verification

Use Node 22 on macOS arm64:

```bash
npm ci
npm test
npm run verify:boundary
npm run audit:runtime
npm run smoke:account-flow
npm run make            # macOS arm64 dmg + zip (CSC_IDENTITY_AUTO_DISCOVERY=false for unsigned)
npm run make:windows    # Windows x64 NSIS installer
npm run verify:artifact -- out/mac-arm64
```

CI runs the same steps on GitHub-hosted `macos-latest` and `windows-latest`
runners (`.github/workflows/desktop.yml`); signing secrets are used only for a
manual run on `main`.
