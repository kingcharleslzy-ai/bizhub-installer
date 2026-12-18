import { containsPrivateMarker } from "./support/private-markers.mjs";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

test("whole_word markers ignore ASCII words that merely contain them", () => {
  const sha256 = createHash("sha256").update("qzx").digest("hex");
  const word = { prefix: "qz", length: 3, sha256, whole_word: true };
  for (const text of ["QZX", "a qzx.", "qzx-1", "x_qzx", "qzx货"]) assert.ok(containsPrivateMarker(text, "", word), text);
  for (const text of ["mailqzxbox", "fullQzx", "qzx9", "1qzx"]) assert.ok(!containsPrivateMarker(text, "", word), text);
  assert.ok(containsPrivateMarker("mailqzxbox", "", { ...word, whole_word: undefined }));
});

test("remote content uses the hardened WebContentsView boundary", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const accountDirectory = await readFile(
    path.join(ROOT, "electron", "account-directory.cjs"),
    "utf8",
  );
  for (const required of [
    "WebContentsView",
    "allowRunningInsecureContent: false",
    "contextIsolation: true",
    "experimentalFeatures: false",
    "nodeIntegration: false",
    "requestSingleInstanceLock",
    "sandbox: true",
    "webSecurity: true",
    "setPermissionCheckHandler",
    "setPermissionRequestHandler",
    "setWindowOpenHandler",
    "event.sender === mainWindow?.webContents",
    "senderUrl.protocol === \"bizhub-shell:\"",
    "will-navigate",
    "will-redirect",
    "return `persist:workspace-",
    "account-directory.json",
    "createAccountLookupGeneration",
    "resolveAccountWorkspaces",
    "workspaceSessionPartition",
    "activeEnterpriseProfiles = resolvedProfiles",
    "accountLookupGeneration.invalidate()",
    "clearData",
    "clearCache",
    "loginToErpnext",
    "saveDesktopAccount",
    "safeStorage",
    "clearAccountSession",
    "workspaceView.setVisible(false)",
    "workspaceView.setVisible(true)",
    "isCloudLogoutRequest",
    "finalizeCloudLogout",
    "trustedCloudSender",
    "event.senderFrame === event.sender.mainFrame",
    "senderUrl.origin === workspaceState.applicationOrigin",
    "cloud-preload.cjs",
    'titleBarStyle: "hiddenInset"',
    "trafficLightPosition",
    'titleBarStyle: "hidden",',
    "titleBarOverlay: titleBarOverlayForTheme(",
    "mainWindow.setTitleBarOverlay(titleBarOverlayForTheme(",
    "new Tray(createWindowsTrayIcon())",
    'Menu.setApplicationMenu(null)',
    'autoHideMenuBar: process.platform === "win32"',
    "mainWindow.setMenuBarVisibility(false)",
    'mainWindow.on("close", (event)',
    "event.preventDefault()",
    "mainWindow.hide()",
    "showMainWindow()",
    'label: "退出 BizHub"',
  ]) {
    assert.ok(`${main}\n${accountDirectory}`.includes(required), required);
  }
  assert.match(
    main,
    /function installApplicationMenu\(\) \{\s+if \(process\.platform === "win32"\) \{\s+Menu\.setApplicationMenu\(null\);/,
  );
  // 交给系统浏览器只有一处，且只经“本工作区自己网站”那道判断（所有者 11-29 放开自己两个网站）。
  assert.equal(main.split("shell.openExternal").length - 1, 1);
  assert.match(main, /const target = ownSiteExternalUrl\(url, profile\.allowedOrigins\);\s+if \(target\) void shell\.openExternal\(target\)/);
  for (const prohibited of [
    "BrowserView",
    "<webview",
    "node:child_process",
    "better-sqlite3",
    "sqlite3",
    "sql.js",
    "0.0.0.0",
    "persist:workspace-",
  ]) {
    assert.ok(!main.includes(prohibited), prohibited);
  }
});

test("only business sessions may capture audio; the shell window denies every permission", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const section = (start, end) => {
    const from = main.indexOf(start);
    const to = main.indexOf(end, from);
    assert.ok(from >= 0 && to > from, start);
    return main.slice(from, to);
  };
  const installer = section("function installMediaPermissionHandlers", "function configureRemoteSession");
  assert.match(installer, /setPermissionCheckHandler\([\s\S]+mediaPermissionAllowed\(/);
  assert.match(installer, /setPermissionRequestHandler\([\s\S]+mediaPermissionAllowed\(/);
  assert.match(installer, /ensureMicrophoneAccess\(\)/);
  assert.match(main, /systemPreferences\.askForMediaAccess\("microphone"\)/);
  assert.match(
    section("function configureRemoteSession", "async function readJsonFile"),
    /installMediaPermissionHandlers\(remoteSession, \(\) => policy\.allowedOrigins\)/,
  );
  assert.match(
    main,
    /mainWindow\.webContents\.session\.setPermissionCheckHandler\(\(\) => false\);\s+mainWindow\.webContents\.session\.setPermissionRequestHandler\(\s+\(_webContents, _permission, callback\) => callback\(false\),\s+\);/,
  );
  assert.equal((main.match(/mediaPermissionAllowed\(/g) || []).length, 2);
});

test("closing the window keeps the workspace alive in the background", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  assert.match(
    main,
    /mainWindow\.on\("close", \(event\) => \{[\s\S]+resolveWindowCloseAction\(desktopPreferences[\s\S]+event\.preventDefault\(\);\s+mainWindow\.hide\(\);/,
  );
  assert.match(main, /app\.on\("second-instance", \(\) => \{\s+showMainWindow\(\);/);
  assert.match(main, /app\.on\("activate", \(\) => \{[\s\S]*showMainWindow\(\);/);
  assert.match(main, /app\.on\("before-quit", \(\) => \{\s+quitRequested = true;/);
  assert.ok(!main.includes('mainWindow.on("close", destroyWorkspaceView'));
});

test("login uses an integrated title area and connected workspaces replace the shell", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const shell = await readFile(path.join(ROOT, "shell-frontend", "src", "App.vue"), "utf8");
  const style = await readFile(path.join(ROOT, "shell-frontend", "src", "style.css"), "utf8");
  assert.match(main, /const topInset = workspaceState\.status === "connected" \? 0 : HEADER_HEIGHT;/);
  assert.match(main, /if \(!authenticationPending\) showWorkspace\(\);/);
  assert.match(main, /await restoreErpnextSession\([\s\S]*await openedView\.webContents\.loadURL\([\s\S]*await probeErpnextSession\(/);
  assert.ok(shell.includes('class="window-drag-region"'));
  assert.ok(shell.includes('class="workspace-backdrop"'));
  assert.ok(shell.includes('class="login-panel"'));
  assert.ok(!shell.includes('class="brand-lockup"'));
  assert.ok(!shell.includes('class="mark"'));
  assert.ok(!shell.includes('class="shell-bar"'));
  assert.ok(!shell.includes("通用企业客户端"));
  assert.ok(!containsPrivateMarker(shell, "site"));
  assert.ok(!containsPrivateMarker(shell, "profile"));
  assert.ok(!shell.includes("guest-banner"));
  assert.ok(!shell.includes("先看看样板"));
  assert.ok(!shell.includes("创建本机企业"));
  assert.ok(shell.includes("window.bizhubDesktop.onWindowChromeChange(applyWindowChrome)"));
  assert.ok(shell.includes("chrome.isFullScreen"));
  assert.match(style, /\.window-drag-region \{[\s\S]*height: 44px;[\s\S]*-webkit-app-region: drag;/);
  assert.ok(!shell.includes("退出并清除保持登录"));
  assert.ok(style.includes("--shell-action: oklch(0.2 0.012 255)"));
  assert.match(style, /html, body, #app \{[\s\S]*overflow: hidden;/);
  assert.match(style, /\.unified-start \{[\s\S]*height: 100%;[\s\S]*overflow: hidden;/);
  assert.match(style, /\.login-panel \{[\s\S]*max-height: 100%;[\s\S]*overflow-y: auto;/);
  for (const oldGreen of ["#17695f", "#11574f", "#3d9a8c", "#4ba99a", "#25443c", "#9fc5b9"]) {
    assert.ok(!style.includes(oldGreen), oldGreen);
  }
});

test("cloud workspace bridge is narrow, origin-bound, and customer-neutral", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const cloudPreload = await readFile(path.join(ROOT, "electron", "cloud-preload.cjs"), "utf8");
  for (const api of [
    "getInfo",
    "getPreferences",
    "updatePreferences",
    "onPreferencesChange",
    "onWindowChromeChange",
    "checkUpdate",
    "switchAccount",
  ]) {
    assert.ok(cloudPreload.includes(api), api);
  }
  for (const prohibited of ["node:fs", "node:child_process", "shell", "password", "token"]) {
    assert.ok(!cloudPreload.includes(prohibited), prohibited);
  }
  assert.match(main, /workspaceState\.mode === "cloud"/);
  assert.match(main, /event\.sender === workspaceView\?\.webContents/);
  assert.match(main, /event\.senderFrame === event\.sender\.mainFrame/);
  assert.match(main, /senderUrl\.origin === workspaceState\.applicationOrigin/);
  assert.match(main, /preload: path\.join\(__dirname, "cloud-preload\.cjs"\)/);
  assert.match(main, /schemaVersion: "bizhub\.desktop-cloud-info\.v1"/);
  assert.match(main, /windowChrome: publicWindowChrome\(\)/);
  assert.match(main, /sendWindowChrome\(openedView\.webContents\)/);
  for (const eventName of ["enter-full-screen", "leave-full-screen"]) {
    assert.ok(main.includes(`"${eventName}"`), eventName);
  }
  assert.ok(!containsPrivateMarker(cloudPreload, "profile"));
  assert.ok(!containsPrivateMarker(cloudPreload, "site"));
});

test("desktop preferences remain bounded and gate only shell lifecycle behavior", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const preferences = await readFile(path.join(ROOT, "electron", "preferences.cjs"), "utf8");
  const cloudPreload = await readFile(path.join(ROOT, "electron", "cloud-preload.cjs"), "utf8");
  const shellPreload = await readFile(path.join(ROOT, "electron", "preload.cjs"), "utf8");
  for (const value of [
    'theme: "system"',
    'density: "standard"',
    "zoomPercent: 100",
    'closeBehavior: "background"',
    "launchAtLogin: false",
    "automaticUpdates: true",
  ]) assert.ok(preferences.includes(value), value);
  assert.match(main, /desktopPreferences\.zoomPercent \/ 100/);
  assert.match(main, /app\.setLoginItemSettings\(\{\s+openAtLogin: desktopPreferences\.launchAtLogin,\s+\.\.\.\(squirrelLoginItem\(app\.getPath\("exe"\)\) \|\| \{\}\),\s+\}\)/);
  assert.match(main, /!autoUpdateSuppressed\(\) && desktopPreferences\.automaticUpdates/);
  for (const preload of [cloudPreload, shellPreload]) {
    assert.ok(preload.includes("getPreferences"));
    assert.ok(preload.includes("updatePreferences"));
    assert.ok(preload.includes("onPreferencesChange"));
    assert.ok(!preload.includes("node:fs"));
  }
  for (const prohibited of ["Owner", "migration", "sqlite", "password", "token"]) {
    assert.ok(!preferences.toLocaleLowerCase().includes(prohibited.toLocaleLowerCase()), prohibited);
  }
});

test("desktop package keeps Node runtime empty and cloud trust public-only", async () => {
  const packageJson = JSON.parse(await readFile(path.join(ROOT, "package.json"), "utf8"));
  assert.equal(packageJson.dependencies, undefined);
  const trustStore = JSON.parse(
    await readFile(path.join(ROOT, "config", "trusted-connection-keys.json"), "utf8"),
  );
  assert.equal(trustStore.keys.length, 1);
  assert.equal(trustStore.keys[0].algorithm, "Ed25519");
  assert.match(trustStore.keys[0].public_key_pem, /^-----BEGIN PUBLIC KEY-----/);
  assert.ok(!trustStore.keys[0].public_key_pem.includes("PRIVATE KEY"));
  const updateChannel = JSON.parse(
    await readFile(path.join(ROOT, "config", "update-channel.json"), "utf8"),
  );
  assert.equal(updateChannel.schema_version, "bizhub.desktop-update-channel.v1");
  assert.equal(updateChannel.artifact_fallback_base_url, undefined);
  assert.equal("primary_manifest_url" in updateChannel, false);
  assert.equal(updateChannel.release_api_url.startsWith("https://api.github.com/"), true);
  assert.ok(!containsPrivateMarker(JSON.stringify(updateChannel), "site"));
});

test("Descriptor expiry gates each cloud open without expiring the connected Session", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  assert.match(
    main,
    /validateConnectionEnvelope\(workspace\.envelope, options\);\s+await openWorkspace/,
  );
  assert.ok(!main.includes("scheduleWorkspaceExpiry"));
  assert.ok(!main.includes("workspaceExpiryTimer"));
  assert.ok(!main.includes("desktop_connection_profile_expired"));
});

test("account-flow smoke retries locked Windows profiles and enforces cloud-only boundaries", async () => {
  const accountFlow = await readFile(path.join(ROOT, "scripts", "account-flow-smoke.mjs"), "utf8");
  assert.match(accountFlow, /maxRetries: process\.platform === "win32" \? 10 : 0/);
  assert.match(accountFlow, /retryDelay: 200/);
  assert.match(accountFlow, /await stopDesktopProcess\(\);[\s\S]+await rm\(temporaryRoot/);
  assert.match(accountFlow, /packagedExecutable && process\.platform === "darwin"/);
  assert.match(
    accountFlow,
    /DEFAULT_WAIT_TIMEOUT_MS = process\.platform === "win32" \? 60_000 : 30_000/,
  );
  assert.match(accountFlow, /timeoutMs = DEFAULT_WAIT_TIMEOUT_MS/);
  assert.match(accountFlow, /desktop_account_flow_fresh_login_account_not_persisted/);
});

test("desktop shell exposes only cloud, account, update, and preference IPC", async () => {
  const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
  const preload = await readFile(path.join(ROOT, "electron", "preload.cjs"), "utf8");
  const cloudPreload = await readFile(path.join(ROOT, "electron", "cloud-preload.cjs"), "utf8");
  for (const required of [
    "handleSquirrelStartup",
    "checkForUpdate",
    "downloadUpdateArtifact",
  ]) {
    assert.ok(main.includes(required), required);
  }
  for (const api of [
    "lookupAccount",
    "loginAccount",
    "resumeAccount",
    "switchAccount",
    "loginEnterprise",
    "forgetRememberedLogin",
    "resetAccountLookup",
    "connectEnterpriseWorkspace",
    "checkUpdate",
    "downloadUpdate",
    "installUpdate",
  ]) {
    assert.ok(preload.includes(api), api);
  }
  for (const removed of [
    "openGuestDemo",
    "prepareLocal",
    "setupLocal",
    "loginLocal",
    "backupLocal",
    "stopLocal",
  ]) {
    assert.ok(!preload.includes(removed), removed);
  }
  assert.ok(!preload.includes("node:child_process"));
  assert.ok(!preload.includes("node:fs"));
  for (const api of ["getInfo", "checkUpdate", "switchAccount"]) {
    assert.ok(cloudPreload.includes(api), api);
  }
  assert.ok(!cloudPreload.includes("node:child_process"));
  assert.ok(!cloudPreload.includes("node:fs"));
  const squirrelStartup = await readFile(path.join(ROOT, "electron", "squirrel-startup.cjs"), "utf8");
  assert.ok(squirrelStartup.includes("--squirrel-install"));
  assert.ok(squirrelStartup.includes("--squirrel-uninstall"));
});
