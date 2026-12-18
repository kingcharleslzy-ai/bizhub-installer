const {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  Menu,
  net,
  nativeImage,
  nativeTheme,
  Notification,
  protocol,
  safeStorage,
  session,
  shell,
  systemPreferences,
  Tray,
  WebContentsView,
} = require("electron");
const { mkdir, readFile, stat, writeFile } = require("node:fs/promises");
const path = require("node:path");
const { validateConnectionEnvelope } = require("./connection-profile.cjs");
const {
  createAccountLookupGeneration,
  normalizeAccountId,
  resolveAccountWorkspaces,
  workspaceSessionPartition,
} = require("./account-directory.cjs");
const {
  cloudLoginError,
  erpnextLogoutScript,
  isCloudLoginResponse,
  isCloudLogoutRequest,
  loginToErpnext,
  probeErpnextSession,
  validateCloudLoginInput,
} = require("./cloud-login.cjs");
const {
  clearAccountSession,
  loadSavedAccounts,
  saveAccount,
  setActiveAccount,
} = require("./credential-store.cjs");
const {
  ownSiteExternalUrl,
  remoteRequestAllowed,
} = require("./network-policy.cjs");
const { handleSquirrelStartup, squirrelLoginItem } = require("./squirrel-startup.cjs");
const { mediaPermissionAllowed, permissionOrigin } = require("./media-permission.cjs");
const {
  finalizePendingMacUpdate,
  launchMacUpdate,
  launchWindowsUpdate,
  prepareMacUpdate,
  prepareWindowsUpdate,
} = require("./update-installer.cjs");
const {
  checkForUpdate,
  downloadUpdateArtifactWithFallback,
  normalizeUpdateConfig,
} = require("./update-manager.cjs");
const {
  DEFAULT_PREFERENCES,
  loadPreferences,
  mergePreferences,
  resolveWindowCloseAction,
  savePreferences,
} = require("./preferences.cjs");

const SHELL_ORIGIN = "bizhub-shell://app";
const SHELL_URL = `${SHELL_ORIGIN}/`;
const HEADER_HEIGHT = 72;
const MAX_PROFILE_BYTES = 64 * 1024;
const MIME_TYPES = new Map([
  [".css", "text/css; charset=utf-8"],
  [".html", "text/html; charset=utf-8"],
  [".js", "text/javascript; charset=utf-8"],
  [".json", "application/json; charset=utf-8"],
  [".svg", "image/svg+xml"],
  [".woff2", "font/woff2"],
]);

let mainWindow = null;
let workspaceView = null;
let backgroundTray = null;
const activeAttentionNotifications = new Set();
let attentionBadgeIcon = null;
const remoteSessionPolicies = new WeakMap();
let activeEnterpriseProfiles = new Map();
const accountLookupGeneration = createAccountLookupGeneration();
let shutdownInProgress = false;
let quitRequested = false;
let cloudLogoutCleanupPromise = null;
let updateCheckPromise = null;
let updateDownloadPromise = null;
let availableUpdate = null;
let downloadedUpdate = null;
let desktopPreferences = { ...DEFAULT_PREFERENCES };
let workspaceState = {
  appVersion: app.getVersion(),
  platform: process.platform,
  mode: "none",
  status: "idle",
  displayName: "",
  profileId: "",
  applicationOrigin: "",
  error: "",
  accountLookupStatus: "idle",
  accountNotFound: false,
  enterpriseWorkspaces: [],
  rememberedLoginAvailable: false,
  autoLoginStatus: "idle",
  activeAccountId: "",
  savedAccounts: [],
  updateStatus: "idle",
  updateVersion: "",
  updateProgress: 0,
  updateError: "",
  updateReleaseNotes: "",
  updateDownloaded: false,
  updateLastCheckedAt: "",
  preferences: null,
};

protocol.registerSchemesAsPrivileged([
  {
    scheme: "bizhub-shell",
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
    },
  },
]);
app.enableSandbox();
app.commandLine.appendSwitch("lang", "zh-CN");
if (process.env.BIZHUB_DESKTOP_USER_DATA_ROOT) {
  app.setPath(
    "userData",
    path.join(path.resolve(process.env.BIZHUB_DESKTOP_USER_DATA_ROOT), "electron-profile"),
  );
}
if (process.env.BIZHUB_DESKTOP_SMOKE_EXIT_ON_LOAD === "1") {
  app.disableHardwareAcceleration();
}
const squirrelStartupHandled = handleSquirrelStartup(app);
const hasSingleInstanceLock = !squirrelStartupHandled && app.requestSingleInstanceLock();

function rendererRoot() {
  return path.resolve(__dirname, "..", "dist", "renderer");
}

function trustStorePath() {
  if (!app.isPackaged && process.env.BIZHUB_DESKTOP_TRUSTED_KEYS) {
    return path.resolve(process.env.BIZHUB_DESKTOP_TRUSTED_KEYS);
  }
  return app.isPackaged
    ? path.join(process.resourcesPath, "trusted-connection-keys.json")
    : path.resolve(__dirname, "..", "config", "trusted-connection-keys.json");
}

function desktopUserDataRoot() {
  const override = process.env.BIZHUB_DESKTOP_USER_DATA_ROOT;
  return override ? path.resolve(override) : app.getPath("userData");
}

function credentialStoreOptions() {
  return { safeStorage, userDataRoot: desktopUserDataRoot() };
}

function publicDesktopPreferences() {
  return {
    ...desktopPreferences,
    effectiveTheme: desktopPreferences.theme === "system"
      ? (nativeTheme.shouldUseDarkColors ? "dark" : "light")
      : desktopPreferences.theme,
  };
}

const WINDOW_TITLE_BAR_HEIGHT = 44;

function publicWindowChrome() {
  const isFullScreen = Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isFullScreen());
  return {
    platform: process.platform,
    titleBarStyle: process.platform === "darwin"
      ? "hiddenInset"
      : process.platform === "win32" ? "hidden" : "default",
    titleBarHeight: WINDOW_TITLE_BAR_HEIGHT,
    isFullScreen,
    leadingInset: process.platform === "darwin" && !isFullScreen ? 78 : 0,
    trailingInset: process.platform === "win32" && !isFullScreen ? 138 : 0,
  };
}

// Windows 的最小化/最大化/关闭按钮叠在网页顶栏上：底色透明，顶栏颜色就是网页自己的颜色；只随深浅主题换符号颜色。
function titleBarOverlayForTheme(theme) {
  return {
    color: "#00000000",
    symbolColor: theme === "dark" ? "#e5e7eb" : "#1f2937",
    height: WINDOW_TITLE_BAR_HEIGHT,
  };
}

function sendWindowChrome(webContents) {
  if (!webContents || webContents.isDestroyed()) return;
  webContents.send("desktop:window-chrome", publicWindowChrome());
}

function publishWindowChrome() {
  if (mainWindow && !mainWindow.isDestroyed()) sendWindowChrome(mainWindow.webContents);
  sendWindowChrome(workspaceView?.webContents);
}

function sendDesktopPreferences(webContents) {
  if (!webContents || webContents.isDestroyed()) return;
  webContents.setZoomFactor(desktopPreferences.zoomPercent / 100);
  webContents.send("desktop:preferences", publicDesktopPreferences());
}

function applyDesktopPreferences() {
  const preferences = publicDesktopPreferences();
  workspaceState = { ...workspaceState, preferences };
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(preferences.effectiveTheme === "dark" ? "#15191d" : "#f4f6f8");
    if (process.platform === "win32" && typeof mainWindow.setTitleBarOverlay === "function") {
      mainWindow.setTitleBarOverlay(titleBarOverlayForTheme(preferences.effectiveTheme));
    }
    sendDesktopPreferences(mainWindow.webContents);
    mainWindow.webContents.send("desktop:state", workspaceState);
  }
  sendDesktopPreferences(workspaceView?.webContents);
  if (app.isPackaged) {
    app.setLoginItemSettings({
      openAtLogin: desktopPreferences.launchAtLogin,
      ...(squirrelLoginItem(app.getPath("exe")) || {}),
    });
  }
  return preferences;
}

async function updateDesktopPreferences(patch) {
  desktopPreferences = await savePreferences(
    desktopUserDataRoot(),
    mergePreferences(desktopPreferences, patch),
  );
  return applyDesktopPreferences();
}

function accountDirectoryConfigPath() {
  if (!app.isPackaged && process.env.BIZHUB_DESKTOP_ACCOUNT_DIRECTORY_CONFIG) {
    return path.resolve(process.env.BIZHUB_DESKTOP_ACCOUNT_DIRECTORY_CONFIG);
  }
  return app.isPackaged
    ? path.join(process.resourcesPath, "account-directory.json")
    : path.resolve(__dirname, "..", "config", "account-directory.json");
}

function updateChannelConfigPath() {
  if (!app.isPackaged && process.env.BIZHUB_DESKTOP_UPDATE_CHANNEL_CONFIG) {
    return path.resolve(process.env.BIZHUB_DESKTOP_UPDATE_CHANNEL_CONFIG);
  }
  return app.isPackaged
    ? path.join(process.resourcesPath, "update-channel.json")
    : path.resolve(__dirname, "..", "config", "update-channel.json");
}

function updateDownloadRoot() {
  return path.join(desktopUserDataRoot(), "updates");
}

function automaticUpdateCheckPath() {
  return path.join(updateDownloadRoot(), "automatic-check.json");
}

async function connectionValidationOptions() {
  return {
    trustStore: await readJsonFile(trustStorePath(), MAX_PROFILE_BYTES),
    shellVersion: app.getVersion(),
    now: new Date(),
  };
}

function publishState(next) {
  workspaceState = {
    ...workspaceState,
    ...next,
  };
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send("desktop:state", workspaceState);
  }
}

function savedAccountSummaries(saved) {
  return saved.accounts.map((account) => ({
    accountId: account.accountId,
    displayName: account.displayName,
    mode: account.mode,
    savedAt: account.savedAt,
    canAutoLogin: account.session !== null,
  }));
}

async function refreshSavedAccountState({ isCurrent = () => true } = {}) {
  const saved = await loadSavedAccounts(credentialStoreOptions());
  if (!isCurrent()) return saved;
  publishState({
    activeAccountId: saved.activeAccountId || "",
    savedAccounts: savedAccountSummaries(saved),
    rememberedLoginAvailable: saved.accounts.some((account) => account.session !== null),
  });
  return saved;
}

async function saveDesktopAccount({ accountId, displayName, mode, session: savedSession, isCurrent = () => true }) {
  const saved = await saveAccount({
    account: {
      accountId,
      displayName,
      mode,
      savedAt: new Date().toISOString(),
      session: savedSession,
    },
    ...credentialStoreOptions(),
    isCurrent,
  });
  if (!isCurrent()) return saved;
  publishState({
    activeAccountId: saved.activeAccountId || "",
    savedAccounts: savedAccountSummaries(saved),
    rememberedLoginAvailable: saved.accounts.some((account) => account.session !== null),
  });
  return saved;
}

function finishSmoke(result, exitCode) {
  const encoded = `${JSON.stringify(result)}\n`;
  (exitCode === 0 ? process.stdout : process.stderr).write(encoded);
  app.exit(exitCode);
}

function trustedShellSender(event) {
  try {
    const senderUrl = new URL(event.senderFrame.url);
    return (
      event.sender === mainWindow?.webContents
      && senderUrl.protocol === "bizhub-shell:"
      && senderUrl.host === "app"
    );
  } catch {
    return false;
  }
}

function requireTrustedShellSender(event) {
  if (!trustedShellSender(event)) throw new Error("desktop_ipc_sender_rejected");
}

function trustedCloudSender(event) {
  try {
    const senderUrl = new URL(event.senderFrame.url);
    return (
      workspaceState.mode === "cloud"
      && workspaceState.status === "connected"
      && event.sender === workspaceView?.webContents
      && event.senderFrame === event.sender.mainFrame
      && senderUrl.origin === workspaceState.applicationOrigin
    );
  } catch {
    return false;
  }
}

function requireTrustedCloudSender(event) {
  if (!trustedCloudSender(event)) throw new Error("desktop_cloud_ipc_sender_rejected");
}

const MAX_ATTENTION_TITLE_LENGTH = 120;
const MAX_ATTENTION_PATH_LENGTH = 512;
const MAX_ATTENTION_BADGE_COUNT = 9999;
const MAX_TRACKED_ATTENTION_NOTIFICATIONS = 100;

// Resolve a page-supplied path only inside the connected cloud application origin.
function attentionTargetUrl(value, origin) {
  if (
    typeof value !== "string"
    || value.length === 0
    || value.length > MAX_ATTENTION_PATH_LENGTH
    || !value.startsWith("/")
    || value.startsWith("//")
    || /[\\\u0000-\u001f\u007f]/.test(value)
  ) throw new Error("desktop_attention_path_invalid");
  const target = new URL(value, origin);
  if (target.origin !== origin) throw new Error("desktop_attention_path_invalid");
  return target.href;
}

function attentionTitle(value) {
  const title = typeof value === "string"
    ? value.replace(/[\u0000-\u001f\u007f]+/g, " ").trim()
    : "";
  if (!title || title.length > MAX_ATTENTION_TITLE_LENGTH) throw new Error("desktop_attention_title_invalid");
  return title;
}

function showAttentionNotification(input) {
  if (
    !input
    || typeof input !== "object"
    || Object.keys(input).sort().join(",") !== "path,title"
  ) throw new Error("desktop_attention_notification_shape_invalid");
  const title = attentionTitle(input.title);
  const origin = workspaceState.applicationOrigin;
  const targetUrl = attentionTargetUrl(input.path, origin);
  if (!Notification.isSupported()) return { status: "unsupported" };
  const view = workspaceView;
  const notification = new Notification({ title, silent: false });
  // A Windows toast that times out emits "close" but stays in Action Center, so
  // keep it tracked until workspace teardown closes it explicitly.
  activeAttentionNotifications.add(notification);
  if (activeAttentionNotifications.size > MAX_TRACKED_ATTENTION_NOTIFICATIONS) {
    activeAttentionNotifications.delete(activeAttentionNotifications.values().next().value);
  }
  const release = () => activeAttentionNotifications.delete(notification);
  notification.on("failed", release);
  notification.on("click", () => {
    release();
    showMainWindow();
    if (
      workspaceView !== view
      || !view
      || view.webContents.isDestroyed()
      || workspaceState.mode !== "cloud"
      || workspaceState.applicationOrigin !== origin
    ) return;
    void view.webContents.loadURL(targetUrl).catch(() => {});
  });
  notification.show();
  return { status: "shown" };
}

// 托盘图标：名片上那个标志缩成 32 像素直接写在这里（程序包里只放名单上的文件）；
// 窗口和程序本身的图标由打包时写进去（forge 的 icon），不用在这里给。
const TRAY_ICON_PNG = "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAEhUlEQVR42sVXTWwbRRT+ZnbWm6TJNoldUBt+mkrkBjmgpheKoKhphYREBRduIEiapFSqQJSKvwMHJAhRD0gVBQnEDYwqTiQNlRIQVyMq5JI0JfykSYWatGpie+3d+Xkc1nbtxLFNk8BbjezdnZ33zXvfe/MeUCJExIjIwhYJEVlExEqfiVLljDECoGcXFu67e3v7AcvmXVoZB2QAxv+ltvAbSwhfGzWzfDM7wRibW6WrbOfs7NmEnUplPggCmaZNFilVOpXKDicSCZsxhqIliIjF43ErmUxGvKz/bek3mzyIiMjzcmPJZDISj8dDdxR8nkpl3s/P8YnI0OaLya9NqVRmuMAJAMDVq0v3SKlyRKQqKTfGVB1rNYXXOiCUlMqfn79xLwBwAHDdhl4hLAcAAWCr+cQYqzq01uXz81cFYQBICCvius6hYhQIYXXlla8R3/fheVkIW6xZkghoaWmGZd2OXGkU0jILAGgSDXAsu2KMWJbVVQRAgL1650opCCFw7tw3OHnqTQjbRhAEZVYhIsRiUQz092Fg4CUwMEwu/IyhH0egSeO9nn4898BBKKMheFl6YcRgl+WB9SSby+H64iIGB/rhui7ImFB5uBFcvPgLjg0N4u/F63j3nbeQDjKYXZ4HSGM5yNRMFzUBcM5h2zbefuMUYjtiFee8fPwEPhw5jeN9/djd1oGnd+8HMWCPu6toraqSzmRHSmI/nzjCv599/gU1NrfR1NQ0+X5A2WyOfD8g3w/I8zySUlEi8RPxyDYaHRuvKycREaW97Om6LFCQ5uZmRCKrCRXeT01fBhFhRywaElErWJyHUQK2URcwCCHw2+wsfN+HMQaccxARiAjJS7/ixCuv4dH9j6C7+yEQEQS3apu9XgCel0Xq1iKefOoIlFRr3such4d7evDxmY/AOYcxpiws7xhAYZFDvQfx5Vdfw3EcENHq4xUdHbuwr2dv2fOClTbFArfjPkw8Zc84w/z8AqanL0NKiVgshgOPPwbXbQER1eWGdQForSGEwPh3FzA0eBTb3ChkBRcwBnBugfGQbns6O/HpJ2ewr2dvXZaoaYGmpka4bXchFotCKb1e9ZEHw/HX3Bz6+ofww+QFtLZur2mJmo4yhqCUglI6/1tpaCilIaVEW1sbZn//AxOT34MxBmNM9SjbgroPjAFLSzeK9xsmYenRW3temL67ux8sumVDAIwhSCkhpYJSsqpyIsLi0hJefOH5Igkta4MAGhocRKNRtLe3ViFhnrCNjTg2eBSvn3y1vkOoAIABcnVBIkSI7dlnjuDw4V5wxterWYq+Ds+LSF1UYQRZBBBofaUJlU8Nx3HgOE7dJNRag+cPomp0CbS+UgSQDnLjzbrBF5YlKtWFtZhcKYVXSRhMaR1kpH8epaXxSioz/F+V5SsrmZGi7rAxobAx8XJjW96Y5Pzzo6MzDhHxsu6IMYZEImGnMtlhKdVWtGaZdDozEo8nIwWdKPV1acN47drN+1238QnLFl1klGPozrIiB8As4WupZhZTtyY6d+78s2Jz+n+25/8ArkgYa3oMokMAAAAASUVORK5CYII=";

function createAttentionBadgeIcon() {
  const size = 16;
  const pixels = Buffer.alloc(size * size * 4);
  const center = (size - 1) / 2;
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      const offset = (y * size + x) * 4;
      const inside = (x - center) ** 2 + (y - center) ** 2 <= (size / 2) ** 2;
      pixels[offset] = 48;
      pixels[offset + 1] = 48;
      pixels[offset + 2] = 220;
      pixels[offset + 3] = inside ? 255 : 0;
    }
  }
  return nativeImage.createFromBitmap(pixels, { width: size, height: size, scaleFactor: 1 });
}

function applyAttentionBadge(count) {
  if (process.platform === "win32") {
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (count > 0) {
        attentionBadgeIcon ||= createAttentionBadgeIcon();
        mainWindow.setOverlayIcon(attentionBadgeIcon, `${count} 件要你处理`);
      } else {
        mainWindow.setOverlayIcon(null, "");
      }
    }
    backgroundTray?.setToolTip(count > 0 ? `BizHub BOS（${count} 件要你处理）` : "BizHub BOS");
    return;
  }
  app.setBadgeCount(count);
}

function setAttentionBadge(value) {
  if (!Number.isInteger(value) || value < 0 || value > MAX_ATTENTION_BADGE_COUNT) {
    throw new Error("desktop_attention_badge_invalid");
  }
  applyAttentionBadge(value);
  return { status: "set", count: value };
}

function clearAttention() {
  for (const notification of activeAttentionNotifications) notification.close();
  activeAttentionNotifications.clear();
  try {
    applyAttentionBadge(0);
  } catch {
    // Clearing the badge must never block workspace teardown.
  }
}

function setWorkspaceBounds() {
  if (!mainWindow || !workspaceView) return;
  const [width, height] = mainWindow.getContentSize();
  const topInset = workspaceState.status === "connected" ? 0 : HEADER_HEIGHT;
  workspaceView.setBounds({
    x: 0,
    y: topInset,
    width: Math.max(0, width),
    height: Math.max(0, height - topInset),
  });
}

function destroyWorkspaceView() {
  clearAttention();
  if (!workspaceView) return;
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.contentView.removeChildView(workspaceView);
  }
  if (!workspaceView.webContents.isDestroyed()) workspaceView.webContents.close();
  workspaceView = null;
}

function allowedNavigation(url, allowedOrigins) {
  try {
    return allowedOrigins.includes(new URL(url).origin);
  } catch {
    return false;
  }
}

function handleCloudLogoutRequest(phase) {
  if (phase === "started") {
    if (workspaceView && !workspaceView.webContents.isDestroyed()) {
      workspaceView.setVisible(false);
    }
    return;
  }
  void finalizeCloudLogout();
}

let microphoneAccessRequest = null;

function ensureMicrophoneAccess() {
  if (process.platform !== "darwin") return Promise.resolve(true);
  const status = systemPreferences.getMediaAccessStatus("microphone");
  if (status === "granted") return Promise.resolve(true);
  if (status !== "not-determined") return Promise.resolve(false);
  if (!microphoneAccessRequest) {
    microphoneAccessRequest = systemPreferences.askForMediaAccess("microphone")
      .catch(() => false)
      .finally(() => {
        microphoneAccessRequest = null;
      });
  }
  return microphoneAccessRequest;
}

// Business sessions may capture audio only (push-to-talk) from their allowed origins;
// every other permission, including video and display capture, stays denied.
function installMediaPermissionHandlers(targetSession, currentAllowedOrigins) {
  targetSession.setPermissionCheckHandler((_webContents, permission, requestingOrigin, details) =>
    mediaPermissionAllowed({
      permission,
      mediaTypes: details?.mediaType ? [details.mediaType] : [],
      requestingOrigin: permissionOrigin(requestingOrigin),
      allowedOrigins: currentAllowedOrigins(),
    }));
  targetSession.setPermissionRequestHandler((_webContents, permission, callback, details) => {
    const allowed = mediaPermissionAllowed({
      permission,
      mediaTypes: details?.mediaTypes,
      requestingOrigin: permissionOrigin(details?.requestingUrl),
      allowedOrigins: currentAllowedOrigins(),
    });
    if (!allowed) {
      callback(false);
      return;
    }
    ensureMicrophoneAccess().then(
      (granted) => callback(granted === true),
      () => callback(false),
    );
  });
}

function configureRemoteSession(remoteSession, allowedOrigins) {
  const existingPolicy = remoteSessionPolicies.get(remoteSession);
  if (existingPolicy) {
    existingPolicy.allowedOrigins = allowedOrigins;
    existingPolicy.onWorkspaceLogin = null;
    return existingPolicy;
  }
  const policy = { allowedOrigins, onWorkspaceLogin: null, loginSave: null };
  const isWorkspaceRequest = (details) => (
    workspaceView?.webContents.id === details.webContentsId
    && workspaceView?.webContents.session === remoteSession
  );
  installMediaPermissionHandlers(remoteSession, () => policy.allowedOrigins);
  remoteSession.webRequest.onBeforeRequest((details, callback) => {
    const requestAllowed = remoteRequestAllowed(details.url, policy.allowedOrigins);
    if (requestAllowed && isWorkspaceRequest(details) && isCloudLogoutRequest(details, policy.allowedOrigins)) {
      handleCloudLogoutRequest("started");
    }
    callback({ cancel: !requestAllowed });
  });
  remoteSession.webRequest.onCompleted((details) => {
    if (!isWorkspaceRequest(details)) return;
    if (isCloudLogoutRequest(details, policy.allowedOrigins)) {
      handleCloudLogoutRequest("finished");
      return;
    }
    const onWorkspaceLogin = policy.onWorkspaceLogin;
    if (!onWorkspaceLogin || !isCloudLoginResponse(details, onWorkspaceLogin.applicationUrl)) return;
    policy.loginSave = Promise.resolve(policy.loginSave)
      .then(onWorkspaceLogin.save)
      .catch(() => {});
  });
  remoteSession.webRequest.onErrorOccurred((details) => {
    if (isWorkspaceRequest(details) && isCloudLogoutRequest(details, policy.allowedOrigins)) {
      handleCloudLogoutRequest("finished");
    }
  });
  remoteSession.on("will-download", (event) => {
    event.preventDefault();
    publishState({ error: "desktop_download_not_enabled" });
  });
  remoteSessionPolicies.set(remoteSession, policy);
  return policy;
}

async function readJsonFile(filePath, maxBytes) {
  const metadata = await stat(filePath);
  if (!metadata.isFile() || metadata.size < 2 || metadata.size > maxBytes) {
    throw new Error("desktop_profile_file_size_invalid");
  }
  const raw = await readFile(filePath, "utf8");
  return JSON.parse(raw);
}

function publicUpdateState() {
  return {
    appVersion: app.getVersion(),
    status: workspaceState.updateStatus,
    version: workspaceState.updateVersion,
    progress: workspaceState.updateProgress,
    error: workspaceState.updateError,
    releaseNotes: workspaceState.updateReleaseNotes,
    downloaded: workspaceState.updateDownloaded,
    lastCheckedAt: workspaceState.updateLastCheckedAt,
  };
}

async function cloudDesktopInfo() {
  let updateConfig = { enabled: false, checkIntervalHours: 24 };
  try {
    updateConfig = normalizeUpdateConfig(
      await readJsonFile(updateChannelConfigPath(), MAX_PROFILE_BYTES),
    );
  } catch {
    // The current workspace remains usable when the optional update channel is unavailable.
  }
  return {
    schemaVersion: "bizhub.desktop-cloud-info.v1",
    appVersion: app.getVersion(),
    mode: "cloud",
    rememberedLogin: workspaceState.savedAccounts.some((account) => (
      account.accountId === workspaceState.activeAccountId && account.canAutoLogin
    )),
    automaticUpdates: updateConfig.enabled === true && desktopPreferences.automaticUpdates,
    checkIntervalHours: updateConfig.checkIntervalHours,
    update: publicUpdateState(),
    preferences: publicDesktopPreferences(),
    windowChrome: publicWindowChrome(),
  };
}

async function automaticUpdateCheckDue(config) {
  try {
    const record = await readJsonFile(automaticUpdateCheckPath(), MAX_PROFILE_BYTES);
    const checkedAt = Date.parse(record?.checked_at || "");
    return !Number.isFinite(checkedAt)
      || Date.now() - checkedAt >= config.checkIntervalHours * 60 * 60 * 1000;
  } catch {
    return true;
  }
}

async function recordAutomaticUpdateCheck() {
  await mkdir(updateDownloadRoot(), { recursive: true, mode: 0o700 });
  await writeFile(automaticUpdateCheckPath(), `${JSON.stringify({
    schema_version: "bizhub.desktop-update-check.v1",
    checked_at: new Date().toISOString(),
  }, null, 2)}\n`, { encoding: "utf8", mode: 0o600 });
}

function publishUpdateState(next) {
  publishState(Object.fromEntries(
    Object.entries(next).map(([key, value]) => [`update${key[0].toUpperCase()}${key.slice(1)}`, value]),
  ));
}

async function showDesktopMessage(options) {
  if (mainWindow && !mainWindow.isDestroyed()) return dialog.showMessageBox(mainWindow, options);
  return dialog.showMessageBox(options);
}

function autoUpdateSuppressed() {
  return (
    !app.isPackaged
    || process.env.BIZHUB_DESKTOP_DISABLE_AUTO_UPDATE === "1"
    || Object.keys(process.env).some((key) => key.startsWith("BIZHUB_DESKTOP_SMOKE_"))
  );
}

async function promptToDownloadUpdate() {
  if (!availableUpdate) return;
  const result = await showDesktopMessage({
    type: "info",
    title: "BizHub BOS 更新",
    message: `发现新版本 ${availableUpdate.manifest.version}`,
    detail: availableUpdate.manifest.releaseNotes || "可以在后台下载，现有云端数据不会被覆盖。",
    buttons: ["后台下载", "稍后"],
    defaultId: 0,
    cancelId: 1,
    noLink: true,
  });
  if (result.response === 0) await downloadDesktopUpdate({ promptAfterDownload: true });
}

async function checkDesktopUpdate({
  interactive = false,
  automatic = false,
  autoDownload = true,
} = {}) {
  if (updateCheckPromise) return updateCheckPromise;
  updateCheckPromise = (async () => {
    let automaticCheckAttempted = !automatic;
    publishUpdateState({ status: "checking", error: "", progress: 0 });
    try {
      const config = await readJsonFile(updateChannelConfigPath(), MAX_PROFILE_BYTES);
      if (automatic && !await automaticUpdateCheckDue(normalizeUpdateConfig(config))) {
        publishUpdateState({ status: "idle", error: "" });
        return publicUpdateState();
      }
      automaticCheckAttempted = true;
      const result = await checkForUpdate({
        fetchImpl: net.fetch,
        config,
        currentVersion: app.getVersion(),
        platform: process.platform,
        arch: process.arch,
      });
      const checkedAt = new Date().toISOString();
      if (result.status !== "available") {
        availableUpdate = null;
        downloadedUpdate = null;
        publishUpdateState({
          status: result.status,
          version: "",
          releaseNotes: "",
          downloaded: false,
          lastCheckedAt: checkedAt,
        });
        if (interactive) {
          await showDesktopMessage({
            type: "info",
            title: "BizHub BOS 更新",
            message: result.status === "disabled" ? "当前更新通道未启用" : "当前已是最新版本",
            detail: `当前版本 ${app.getVersion()}`,
            buttons: ["好"],
            noLink: true,
          });
        }
        return publicUpdateState();
      }
      availableUpdate = result;
      downloadedUpdate = null;
      publishUpdateState({
        status: "available",
        version: result.manifest.version,
        releaseNotes: result.manifest.releaseNotes,
        downloaded: false,
        lastCheckedAt: checkedAt,
      });
      if (interactive) await promptToDownloadUpdate();
      else if (autoDownload && result.config.autoDownload) {
        await downloadDesktopUpdate({ promptAfterDownload: true });
      }
      return publicUpdateState();
    } catch (error) {
      const code = error instanceof Error ? error.message : "desktop_update_check_failed";
      publishUpdateState({ status: "error", error: code, lastCheckedAt: new Date().toISOString() });
      if (interactive) {
        await showDesktopMessage({
          type: "warning",
          title: "暂时无法检查更新",
          message: "更新服务器暂时不可用",
          detail: "现有 BizHub 可以继续正常使用，请稍后再试。",
          buttons: ["好"],
          noLink: true,
        });
      }
      return publicUpdateState();
    } finally {
      if (automatic && automaticCheckAttempted) await recordAutomaticUpdateCheck().catch(() => {});
      updateCheckPromise = null;
    }
  })();
  return updateCheckPromise;
}

async function promptToInstallUpdate() {
  if (!downloadedUpdate) return;
  const result = await showDesktopMessage({
    type: "info",
    title: "更新已下载",
    message: `BizHub BOS ${downloadedUpdate.version} 已准备好`,
    detail: "客户端将退出并安装新版本，云端业务数据不会被修改。",
    buttons: ["重启并更新", "稍后"],
    defaultId: 0,
    cancelId: 1,
    noLink: true,
  });
  if (result.response === 0) await installDesktopUpdate({ confirmed: true });
}

async function downloadDesktopUpdate({ promptAfterDownload = false } = {}) {
  if (updateDownloadPromise) return updateDownloadPromise;
  updateDownloadPromise = (async () => {
    if (!availableUpdate) {
      await checkDesktopUpdate({ interactive: false, autoDownload: false });
      if (!availableUpdate) return publicUpdateState();
    }
    publishUpdateState({ status: "downloading", error: "", progress: 0, downloaded: false });
    const destination = path.join(
      updateDownloadRoot(),
      availableUpdate.manifest.version,
      availableUpdate.manifest.asset.filename,
    );
    let lastPercent = -1;
    try {
      const downloaded = await downloadUpdateArtifactWithFallback({
        fetchImpl: net.fetch,
        asset: availableUpdate.manifest.asset,
        fallbackAsset: availableUpdate.fallbackManifest?.asset,
        allowedHosts: availableUpdate.config.allowedHosts,
        destination,
        source: availableUpdate.source,
        fallbackSource: availableUpdate.fallbackSource || "github",
        onProgress: ({ bytes, totalBytes }) => {
          const percent = Math.min(100, Math.floor((bytes / totalBytes) * 100));
          if (percent === lastPercent) return;
          lastPercent = percent;
          publishUpdateState({ progress: percent });
          mainWindow?.setProgressBar?.(percent / 100);
        },
      });
      mainWindow?.setProgressBar?.(-1);
      downloadedUpdate = {
        ...downloaded,
        version: availableUpdate.manifest.version,
        kind: availableUpdate.manifest.asset.kind,
      };
      publishUpdateState({ status: "downloaded", progress: 100, downloaded: true, error: "" });
      if (promptAfterDownload) await promptToInstallUpdate();
      return publicUpdateState();
    } catch (error) {
      mainWindow?.setProgressBar?.(-1);
      publishUpdateState({
        status: "error",
        error: error instanceof Error ? error.message : "desktop_update_download_failed",
        downloaded: false,
      });
      return publicUpdateState();
    } finally {
      updateDownloadPromise = null;
    }
  })();
  return updateDownloadPromise;
}

function desktopUpdateInstallErrorDetail(code, workspaceStopped) {
  if (code === "desktop_update_macos_destination_not_writable") {
    return "当前应用目录没有修改权限（例如位于只读位置或受限的“应用程序”目录），请将 BizHub BOS 移到有写入权限的位置或联系管理员后重试。现有客户端和工作区未受影响。";
  }
  if (code === "desktop_update_macos_backup_already_exists") {
    return "检测到上次更新残留的备份目录，请先清理残留备份后再重试更新。现有客户端和工作区未受影响。";
  }
  if ([
    "desktop_update_macos_signature_invalid",
    "desktop_update_macos_team_id_mismatch",
    "desktop_update_windows_signature_invalid",
    "desktop_update_windows_signer_mismatch",
  ].includes(code)) {
    return "更新包安全签名校验未通过，已停止安装。现有客户端和工作区未受影响。";
  }
  if (workspaceStopped) {
    return "更新启动失败，当前工作区已暂停，请重新打开应用后重试。";
  }
  return "更新准备失败，没有修改现有客户端和当前工作区。请稍后重试。";
}

async function installDesktopUpdate({ confirmed = false } = {}) {
  if (!confirmed) {
    await promptToInstallUpdate();
    return publicUpdateState();
  }
  if (!app.isPackaged) throw new Error("desktop_update_install_requires_packaged_app");
  if (!downloadedUpdate) throw new Error("desktop_update_artifact_not_downloaded");
  publishUpdateState({ status: "installing", error: "" });
  let workspaceStopped = false;
  try {
    const executablePath = app.getPath("exe");
    let stagedBundle = null;
    if (process.platform === "darwin") {
      stagedBundle = await prepareMacUpdate({
        artifactPath: downloadedUpdate.path,
        executablePath,
        version: downloadedUpdate.version,
        updateRoot: updateDownloadRoot(),
      });
    } else if (process.platform === "win32" && downloadedUpdate.kind === "windows-squirrel-setup") {
      await prepareWindowsUpdate({
        artifactPath: downloadedUpdate.path,
        executablePath,
      });
    } else {
      throw new Error("desktop_update_install_platform_invalid");
    }
    workspaceStopped = true;
    destroyWorkspaceView();
    shutdownInProgress = true;
    if (process.platform === "darwin") {
      await launchMacUpdate({
        executablePath,
        processId: process.pid,
        stagedBundle,
        updateRoot: updateDownloadRoot(),
        version: downloadedUpdate.version,
      });
    } else {
      await launchWindowsUpdate({
        artifactPath: downloadedUpdate.path,
        executablePath,
      });
    }
    app.quit();
    return publicUpdateState();
  } catch (error) {
    shutdownInProgress = false;
    const code = error instanceof Error ? error.message : "desktop_update_install_failed";
    publishUpdateState({
      status: "error",
      error: code,
    });
    await showDesktopMessage({
      type: "error",
      title: "更新未安装",
      message: "BizHub BOS 保持当前版本",
      detail: desktopUpdateInstallErrorDetail(code, workspaceStopped),
      buttons: ["好"],
      noLink: true,
    });
    return publicUpdateState();
  }
}

async function loadConnectionProfile(filePath) {
  const [envelope, trustStore] = await Promise.all([
    readJsonFile(filePath, MAX_PROFILE_BYTES),
    readJsonFile(trustStorePath(), MAX_PROFILE_BYTES),
  ]);
  return validateConnectionEnvelope(envelope, {
    trustStore,
    shellVersion: app.getVersion(),
    now: new Date(),
  });
}

// ERPNext 的登录凭证是网址上的 sid（只给服务器看的那种），会过期、可在 ERPNext 里撤销。
const ERPNEXT_SESSION_COOKIE = "sid";
const ERPNEXT_SESSION_FALLBACK_MS = 7 * 24 * 60 * 60 * 1000;

async function readErpnextSession(remoteSession, applicationUrl) {
  const [cookie] = await remoteSession.cookies.get({ url: applicationUrl, name: ERPNEXT_SESSION_COOKIE }).catch(() => []);
  if (!cookie || typeof cookie.value !== "string" || !cookie.value || cookie.value === "Guest") return null;
  const expiresAt = typeof cookie.expirationDate === "number"
    ? Math.floor(cookie.expirationDate * 1000)
    : Date.now() + ERPNEXT_SESSION_FALLBACK_MS;
  return { sid: cookie.value, expiresAt };
}

async function restoreErpnextSession(remoteSession, applicationUrl, erpnext) {
  if (!erpnext || erpnext.expiresAt <= Date.now()) return;
  await remoteSession.cookies.set({
    url: new URL("/", applicationUrl).toString(),
    name: ERPNEXT_SESSION_COOKIE,
    value: erpnext.sid,
    path: "/",
    secure: new URL(applicationUrl).protocol === "https:",
    httpOnly: true,
  });
}

async function openWorkspace(
  profile,
  partitionName = workspaceSessionPartition(profile.connectionId, "standalone.profile"),
  { password = null, erpnextUser = null, savedAccount = null, rememberedSession = null, isCurrent = () => true } = {},
) {
  if (!isCurrent()) throw new Error("desktop_login_superseded");
  destroyWorkspaceView();
  const remoteSession = session.fromPartition(partitionName);
  const policy = configureRemoteSession(remoteSession, profile.allowedOrigins);
  const withPassword = typeof password === "string";
  const needsAuthentication = withPassword || rememberedSession !== null;
  let authenticationPending = needsAuthentication;
  let authenticatedSession = null;
  workspaceView = new WebContentsView({
    webPreferences: {
      allowRunningInsecureContent: false,
      contextIsolation: true,
      devTools: !app.isPackaged,
      experimentalFeatures: false,
      nodeIntegration: false,
      preload: path.join(__dirname, "cloud-preload.cjs"),
      sandbox: true,
      session: remoteSession,
      webSecurity: true,
    },
  });
  const openedView = workspaceView;
  const isActiveView = () => isCurrent() && workspaceView === openedView && !cloudLogoutCleanupPromise;
  const requireCurrent = () => {
    if (!isActiveView()) throw new Error("desktop_login_superseded");
  };
  workspaceView.setVisible(false);
  // 新开窗口的链接一律不在客户端里开；本工作区自己网站的 https 地址交给系统浏览器（见 ownSiteExternalUrl）。
  workspaceView.webContents.setWindowOpenHandler(({ url }) => {
    const target = ownSiteExternalUrl(url, profile.allowedOrigins);
    if (target) void shell.openExternal(target).catch(() => {});
    return { action: "deny" };
  });
  workspaceView.webContents.on("will-navigate", (event, url) => {
    if (!allowedNavigation(url, profile.allowedOrigins)) event.preventDefault();
  });
  workspaceView.webContents.on("will-redirect", (event, url) => {
    if (!allowedNavigation(url, profile.allowedOrigins)) event.preventDefault();
  });
  installContextMenu(workspaceView.webContents);
  workspaceView.webContents.on(
    "did-fail-load",
    (_event, errorCode, errorDescription, validatedUrl, isMainFrame) => {
      if (!isCurrent() || workspaceView !== openedView || !isMainFrame || errorCode === -3) return;
      publishState({
        status: "error",
        error: `workspace_load_failed:${errorCode}:${errorDescription}:${validatedUrl}`,
      });
      if (process.env.BIZHUB_DESKTOP_SMOKE_EXIT_ON_LOAD === "1") {
        void finishSmoke({
          status: "error",
          error: `workspace_load_failed:${errorCode}`,
        }, 1);
      }
    },
  );
  const showWorkspace = (error = "") => {
    if (!isCurrent() || workspaceView !== openedView) return;
    publishState({ status: "connected", error });
    setWorkspaceBounds();
    workspaceView.setVisible(true);
  };
  workspaceView.webContents.on("did-finish-load", () => {
    if (!isActiveView()) return;
    sendDesktopPreferences(openedView.webContents);
    sendWindowChrome(openedView.webContents);
    if (!authenticationPending) showWorkspace();
  });
  mainWindow.contentView.addChildView(workspaceView);
  setWorkspaceBounds();
  publishState({
    mode: "cloud",
    status: "loading",
    displayName: profile.displayName,
    profileId: profile.profileId,
    applicationOrigin: new URL(profile.applicationUrl).origin,
    error: "",
  });
  if (rememberedSession !== null) {
    await restoreErpnextSession(remoteSession, profile.applicationUrl, rememberedSession.erpnext);
    requireCurrent();
  } else if (withPassword) {
    const controller = new AbortController();
    openedView.webContents.once("destroyed", () => controller.abort());
    await remoteSession.cookies.remove(profile.applicationUrl, ERPNEXT_SESSION_COOKIE);
    requireCurrent();
    const result = await loginToErpnext(
      remoteSession, profile.applicationUrl, erpnextUser || savedAccount.accountId, password, controller.signal,
    );
    requireCurrent();
    const error = cloudLoginError(result);
    if (error) throw new Error(error);
    const erpnext = await readErpnextSession(remoteSession, profile.applicationUrl);
    if (!erpnext) throw new Error("desktop_cloud_login_failed");
    authenticatedSession = { accountName: result.accountName, erpnext };
  }
  requireCurrent();
  await openedView.webContents.loadURL(profile.applicationUrl);
  requireCurrent();
  if (needsAuthentication) {
    const probe = await probeErpnextSession(remoteSession, profile.applicationUrl);
    requireCurrent();
    if (probe.status === "unavailable") throw new Error("desktop_cloud_login_unavailable");
    if (
      probe.status === "signed_out"
      || (erpnextUser && probe.user.toLowerCase() !== erpnextUser.toLowerCase())
      || new URL(openedView.webContents.getURL()).pathname.replace(/\/$/, "") === "/app/login"
    ) {
      throw new Error(withPassword ? "desktop_cloud_workspace_access_denied" : "desktop_remembered_erpnext_required");
    }

    const accountName = authenticatedSession?.accountName || rememberedSession.accountName;
    let rememberError = "";
    if (withPassword) {
      try {
        await saveDesktopAccount({
          accountId: savedAccount.accountId,
          displayName: accountName,
          mode: "cloud",
          session: savedAccount.remember ? authenticatedSession : null,
          isCurrent: isActiveView,
        });
      } catch {
        rememberError = "desktop_remembered_session_save_failed";
      }
      requireCurrent();
    }
    policy.onWorkspaceLogin = {
      applicationUrl: profile.applicationUrl,
      save: async () => {
        if (!isActiveView()) return;
        const erpnext = await readErpnextSession(remoteSession, profile.applicationUrl);
        if (!erpnext || !isActiveView()) return;
        // Bind re-login to the account previously confirmed by the workspace.
        const current = await probeErpnextSession(remoteSession, profile.applicationUrl);
        if (!isActiveView() || current.status !== "connected") return;
        if (current.user !== probe.user) {
          await resetAccountLookup();
          return;
        }
        if (!savedAccount.remember) return;
        const verifiedSession = await readErpnextSession(remoteSession, profile.applicationUrl);
        if (!isActiveView() || verifiedSession?.sid !== erpnext.sid) return;
        await saveDesktopAccount({
          accountId: savedAccount.accountId,
          displayName: accountName,
          mode: "cloud",
          session: { accountName, erpnext: verifiedSession },
          isCurrent: isActiveView,
        });
      },
    };
    authenticationPending = false;
    showWorkspace(rememberError);
  }
  if (process.env.BIZHUB_DESKTOP_SMOKE_EXIT_ON_LOAD === "1") {
    finishSmoke({ status: "connected", origin: profile.allowedOrigins[0] }, 0);
  }
}

async function lookupAccount(input, generation = accountLookupGeneration.begin(), { matchSavedEmail = false } = {}) {
  if (
    !input
    || typeof input !== "object"
    || Object.keys(input).sort().join(",") !== "accountId"
    || typeof input.accountId !== "string"
  ) {
    throw new Error("desktop_account_lookup_shape_invalid");
  }
  if (!accountLookupGeneration.isCurrent(generation)) return null;
  activeEnterpriseProfiles = new Map();
  publishState({
    mode: "none",
    status: "loading",
    error: "",
    accountLookupStatus: "resolving",
    accountNotFound: false,
    enterpriseWorkspaces: [],
  });
  try {
    const [config, validationOptions] = await Promise.all([
      readJsonFile(accountDirectoryConfigPath(), MAX_PROFILE_BYTES),
      connectionValidationOptions(),
    ]);
    const resolveAccount = (accountId) => resolveAccountWorkspaces(accountId, { config, ...validationOptions });
    let result = await resolveAccount(input.accountId);
    if (matchSavedEmail && result.status === "not_found" && result.accountId.includes("@")) {
      const saved = await loadSavedAccounts(credentialStoreOptions());
      if (!accountLookupGeneration.isCurrent(generation)) return null;
      const cloudAccounts = saved.accounts.filter((account) => account.mode === "cloud" && account.accountId !== result.accountId);
      const candidates = await Promise.all(cloudAccounts.map((account) => resolveAccount(account.accountId)));
      const matches = candidates.filter((candidate) => (
        candidate.workspaces.length > 0 && candidate.erpnextUser?.toLowerCase() === result.accountId
      ));
      if (matches.length === 1) result = matches[0];
    }
    const resolvedProfiles = new Map();
    for (const workspace of result.workspaces) {
      resolvedProfiles.set(workspace.profile.connectionId, {
        envelope: workspace.envelope,
        partitionName: workspaceSessionPartition(
          workspace.profile.connectionId,
          result.accountId,
        ),
      });
    }
    accountLookupGeneration.commit(generation, () => {
      activeEnterpriseProfiles = resolvedProfiles;
      publishState({
        status: "idle",
        error: "",
        accountLookupStatus: result.status,
        accountNotFound: result.status === "not_found",
        enterpriseWorkspaces: result.workspaces.map((workspace) => workspace.summary),
      });
    });
    return accountLookupGeneration.isCurrent(generation)
      ? { accountId: result.accountId, status: result.status, profiles: resolvedProfiles, erpnextUser: result.erpnextUser || null }
      : null;
  } catch (error) {
    accountLookupGeneration.commit(generation, () => {
      activeEnterpriseProfiles = new Map();
      publishState({
        status: "error",
        error: error instanceof Error ? error.message : "desktop_account_lookup_failed",
        accountLookupStatus: "error",
        accountNotFound: false,
        enterpriseWorkspaces: [],
      });
    });
  }
  return null;
}

async function loginEnterprise(input, generation = accountLookupGeneration.begin()) {
  const isCurrent = () => accountLookupGeneration.isCurrent(generation);
  let normalized;
  try {
    const validated = validateCloudLoginInput(input);
    normalized = {
      accountId: normalizeAccountId(validated.accountId),
      password: validated.password,
      remember: validated.remember,
    };
  } catch (error) {
    publishState({
      status: "error",
      error: error instanceof Error ? error.message : "desktop_cloud_login_shape_invalid",
      autoLoginStatus: "idle",
    });
    return workspaceState;
  }

  const lookup = await lookupAccount({ accountId: normalized.accountId }, generation, { matchSavedEmail: true });
  if (!isCurrent() || lookup?.status !== "resolved") return workspaceState;
  if (lookup.profiles.size === 0) return workspaceState;
  if (lookup.profiles.size !== 1) {
    publishState({
      status: "error",
      error: "desktop_account_multiple_workspaces",
      autoLoginStatus: "idle",
    });
    return workspaceState;
  }

  try {
    const workspace = [...lookup.profiles.values()][0];
    const options = await connectionValidationOptions();
    if (!isCurrent()) return workspaceState;
    const profile = validateConnectionEnvelope(workspace.envelope, options);
    publishState({ autoLoginStatus: "idle" });
    await openWorkspace(
      profile,
      workspace.partitionName,
      {
        password: normalized.password,
        erpnextUser: lookup.erpnextUser,
        savedAccount: { accountId: lookup.accountId, remember: normalized.remember },
        isCurrent,
      },
    );
  } catch (error) {
    if (!isCurrent()) return workspaceState;
    destroyWorkspaceView();
    publishState({
      mode: "none",
      status: "error",
      error: error instanceof Error ? error.message : "desktop_cloud_login_failed",
      autoLoginStatus: "idle",
    });
  }
  return workspaceState;
}

function validateUnifiedLoginInput(input) {
  if (
    !input
    || typeof input !== "object"
    || Array.isArray(input)
    || Object.keys(input).sort().join(",") !== "accountId,password,remember"
    || typeof input.accountId !== "string"
    || typeof input.password !== "string"
    || typeof input.remember !== "boolean"
  ) throw new Error("desktop_login_shape_invalid");
  return {
    accountId: normalizeAccountId(input.accountId),
    password: input.password,
    remember: input.remember,
  };
}

async function loginAccount(input) {
  const generation = accountLookupGeneration.begin();
  const isCurrent = () => accountLookupGeneration.isCurrent(generation);
  let normalized;
  try {
    normalized = validateUnifiedLoginInput(input);
  } catch (error) {
    publishState({
      status: "error",
      error: error instanceof Error ? error.message : "desktop_login_shape_invalid",
    });
    return workspaceState;
  }
  await loginEnterprise(normalized, generation);
  if (!isCurrent()) return workspaceState;
  if (workspaceState.accountLookupStatus === "not_found") {
    publishState({
      status: "error",
      error: "desktop_account_not_found",
    });
  } else if (
    workspaceState.accountLookupStatus === "resolved"
    && activeEnterpriseProfiles.size === 0
  ) {
    publishState({
      status: "error",
      error: "desktop_account_no_workspace",
    });
  }
  return workspaceState;
}

async function resumeSavedAccount(accountId, generation = accountLookupGeneration.begin()) {
  const isCurrent = () => accountLookupGeneration.isCurrent(generation);
  const normalized = normalizeAccountId(accountId);
  const saved = await loadSavedAccounts(credentialStoreOptions());
  if (!isCurrent()) return workspaceState;
  const account = saved.accounts.find((item) => item.accountId === normalized);
  if (!account || !account.session) throw new Error("desktop_saved_account_session_missing");
  publishState({ activeAccountId: normalized, autoLoginStatus: "authenticating", error: "" });
  try {
    await setActiveAccount({ accountId: normalized, ...credentialStoreOptions(), isCurrent });
    if (!isCurrent()) return workspaceState;
    const lookup = await lookupAccount({ accountId: normalized }, generation);
    if (!isCurrent()) return workspaceState;
    if (lookup?.status !== "resolved") {
      throw new Error(
        lookup?.status === "not_found"
          ? "desktop_saved_cloud_workspace_not_found"
          : "desktop_saved_cloud_workspace_unavailable",
      );
    }
    if (lookup.profiles.size !== 1) {
      throw new Error("desktop_saved_cloud_workspace_invalid");
    }
    const workspace = [...lookup.profiles.values()][0];
    const profile = validateConnectionEnvelope(
      workspace.envelope,
      await connectionValidationOptions(),
    );
    if (!isCurrent()) return workspaceState;
    await openWorkspace(profile, workspace.partitionName, {
      erpnextUser: lookup.erpnextUser,
      savedAccount: { accountId: normalized, remember: true },
      rememberedSession: account.session,
      isCurrent,
    });
    if (!isCurrent()) return workspaceState;
    publishState({ autoLoginStatus: "connected", error: "" });
  } catch (error) {
    if (!isCurrent()) return workspaceState;
    const code = error instanceof Error ? error.message : "desktop_saved_account_login_failed";
    await refreshSavedAccountState({ isCurrent }).catch(() => {});
    if (!isCurrent()) return workspaceState;
    destroyWorkspaceView();
    publishState({
      mode: "none",
      status: "error",
      autoLoginStatus: "error",
      error: code,
    });
  }
  return workspaceState;
}

async function trySavedAccountLogin() {
  const generation = accountLookupGeneration.begin();
  const isCurrent = () => accountLookupGeneration.isCurrent(generation);
  let saved;
  try {
    saved = await refreshSavedAccountState({ isCurrent });
  } catch (error) {
    if (!isCurrent()) return workspaceState;
    publishState({
      rememberedLoginAvailable: false,
      autoLoginStatus: "error",
      error: error instanceof Error ? error.message : "desktop_saved_accounts_invalid",
    });
    return workspaceState;
  }
  if (!isCurrent()) return workspaceState;
  const active = saved.accounts.find((account) => account.accountId === saved.activeAccountId);
  if (!active?.session) {
    publishState({ autoLoginStatus: "idle" });
    return workspaceState;
  }
  return resumeSavedAccount(active.accountId, generation);
}

async function switchAccount(input = {}) {
  const accountId = typeof input.accountId === "string" && input.accountId
    ? normalizeAccountId(input.accountId)
    : "";
  destroyWorkspaceView();
  accountLookupGeneration.invalidate();
  activeEnterpriseProfiles = new Map();
  publishState({
    mode: "none",
    status: "idle",
    displayName: "",
    profileId: "",
    applicationOrigin: "",
    error: "",
    accountLookupStatus: "idle",
    accountNotFound: false,
    autoLoginStatus: "idle",
  });
  if (accountId) {
    await setActiveAccount({ accountId, ...credentialStoreOptions() });
    await refreshSavedAccountState();
    const selected = workspaceState.savedAccounts.find((item) => item.accountId === accountId);
    if (selected?.canAutoLogin) return resumeSavedAccount(accountId);
  }
  return workspaceState;
}

async function forgetRememberedLogin() {
  return finalizeCloudLogout({ revokeServerSession: true });
}

async function finalizeCloudLogout({ revokeServerSession = false } = {}) {
  if (cloudLogoutCleanupPromise) return cloudLogoutCleanupPromise;
  const accountId = workspaceState.activeAccountId;
  const contents = workspaceState.mode === "cloud" ? workspaceView?.webContents : null;
  const remoteSession = contents?.session;
  const pendingLoginSave = remoteSession && remoteSessionPolicies.get(remoteSession)?.loginSave;
  accountLookupGeneration.invalidate();
  cloudLogoutCleanupPromise = (async () => {
    if (revokeServerSession && contents && !contents.isDestroyed()) {
      await contents.executeJavaScript(erpnextLogoutScript(), true).catch(() => false);
    }
    await pendingLoginSave;
    try {
      if (accountId) await clearAccountSession({
        accountId,
        removeAccount: false,
        ...credentialStoreOptions(),
      });
    } finally {
      await resetAccountLookup();
    }
    await refreshSavedAccountState();
    publishState({ autoLoginStatus: "idle" });
    return workspaceState;
  })();
  try {
    return await cloudLogoutCleanupPromise;
  } finally {
    cloudLogoutCleanupPromise = null;
  }
}

async function resetAccountLookup() {
  const generation = accountLookupGeneration.invalidate();
  const sessionsToClear = new Set([...activeEnterpriseProfiles.values()]
    .map((workspace) => session.fromPartition(workspace.partitionName)));
  if (workspaceState.mode === "cloud" && workspaceView) {
    sessionsToClear.add(workspaceView.webContents.session);
  }
  activeEnterpriseProfiles = new Map();
  destroyWorkspaceView();
  await Promise.all([...sessionsToClear].map(async (remoteSession) => {
    await remoteSession.closeAllConnections();
    await remoteSession.clearData();
    await remoteSession.clearCache();
    await remoteSession.cookies.flushStore();
  }));
  accountLookupGeneration.commit(generation, () => {
    publishState({
      mode: "none",
      status: "idle",
      displayName: "",
      profileId: "",
      applicationOrigin: "",
      error: "",
      accountLookupStatus: "idle",
      accountNotFound: false,
      enterpriseWorkspaces: [],
    });
  });
  return workspaceState;
}

async function connectEnterpriseWorkspace(input) {
  if (
    !input
    || typeof input !== "object"
    || Object.keys(input).sort().join(",") !== "connectionId"
    || typeof input.connectionId !== "string"
  ) {
    throw new Error("desktop_workspace_selection_shape_invalid");
  }
  try {
    const workspace = activeEnterpriseProfiles.get(input.connectionId);
    if (!workspace) throw new Error("desktop_workspace_not_resolved_for_account");
    const options = await connectionValidationOptions();
    const profile = validateConnectionEnvelope(workspace.envelope, options);
    await openWorkspace(profile, workspace.partitionName);
  } catch (error) {
    destroyWorkspaceView();
    publishState({
      status: "error",
      error: error instanceof Error ? error.message : "desktop_workspace_connection_failed",
    });
  }
  return workspaceState;
}

async function disconnectWorkspace() {
  destroyWorkspaceView();
  publishState({
    mode: "none",
    status: "idle",
    displayName: "",
    profileId: "",
    applicationOrigin: "",
    error: "",
  });
  return workspaceState;
}

async function serveShellAsset(request) {
  const requestUrl = new URL(request.url);
  const relative = decodeURIComponent(requestUrl.pathname === "/" ? "/index.html" : requestUrl.pathname);
  const root = rendererRoot();
  const target = path.resolve(root, `.${relative}`);
  if (target !== root && !target.startsWith(`${root}${path.sep}`)) {
    return new Response("Not Found", { status: 404 });
  }
  try {
    const content = await readFile(target);
    return new Response(content, {
      status: 200,
      headers: {
        "Content-Type": MIME_TYPES.get(path.extname(target)) || "application/octet-stream",
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    return new Response("Not Found", { status: 404 });
  }
}

function installIpcHandlers() {
  ipcMain.handle("desktop:get-state", (event) => {
    requireTrustedShellSender(event);
    return { ...workspaceState, windowChrome: publicWindowChrome() };
  });
  ipcMain.handle("desktop:get-preferences", (event) => {
    requireTrustedShellSender(event);
    return publicDesktopPreferences();
  });
  ipcMain.handle("desktop:update-preferences", async (event, patch) => {
    requireTrustedShellSender(event);
    return updateDesktopPreferences(patch);
  });
  if (process.env.BIZHUB_DESKTOP_ACCOUNT_FLOW_SMOKE === "1") {
    ipcMain.handle("desktop:smoke-hide-window", (event) => {
      requireTrustedShellSender(event);
      setTimeout(() => mainWindow?.close(), 100);
      return { status: "hiding" };
    });
    ipcMain.handle("desktop:smoke-restore-window", (event) => {
      requireTrustedShellSender(event);
      showMainWindow();
      return { status: "visible" };
    });
    ipcMain.handle("desktop:smoke-quit-app", (event) => {
      requireTrustedShellSender(event);
      setTimeout(() => {
        quitRequested = true;
        app.quit();
      }, 100);
      return { status: "quitting" };
    });
  }
  ipcMain.handle("desktop:get-update-state", (event) => {
    requireTrustedShellSender(event);
    return publicUpdateState();
  });
  ipcMain.handle("desktop:check-update", async (event) => {
    requireTrustedShellSender(event);
    return checkDesktopUpdate({ interactive: false });
  });
  ipcMain.handle("desktop:download-update", async (event) => {
    requireTrustedShellSender(event);
    return downloadDesktopUpdate({ promptAfterDownload: false });
  });
  ipcMain.handle("desktop:install-update", async (event) => {
    requireTrustedShellSender(event);
    return installDesktopUpdate();
  });
  ipcMain.handle("desktop:lookup-account", async (event, input) => {
    requireTrustedShellSender(event);
    await lookupAccount(input);
    return workspaceState;
  });
  ipcMain.handle("desktop:login-enterprise", async (event, input) => {
    requireTrustedShellSender(event);
    return loginEnterprise(input);
  });
  ipcMain.handle("desktop:login-account", async (event, input) => {
    requireTrustedShellSender(event);
    return loginAccount(input);
  });
  ipcMain.handle("desktop:resume-account", async (event, input) => {
    requireTrustedShellSender(event);
    if (
      !input
      || typeof input !== "object"
      || Object.keys(input).sort().join(",") !== "accountId"
    ) throw new Error("desktop_saved_account_selection_invalid");
    return resumeSavedAccount(input.accountId);
  });
  ipcMain.handle("desktop:switch-account", async (event, input) => {
    requireTrustedShellSender(event);
    return switchAccount(input);
  });
  ipcMain.handle("desktop:forget-remembered-login", async (event) => {
    requireTrustedShellSender(event);
    return forgetRememberedLogin();
  });
  ipcMain.handle("desktop:reset-account-lookup", async (event) => {
    requireTrustedShellSender(event);
    return resetAccountLookup();
  });
  ipcMain.handle("desktop:connect-enterprise-workspace", async (event, input) => {
    requireTrustedShellSender(event);
    return connectEnterpriseWorkspace(input);
  });
  ipcMain.handle("desktop:disconnect-workspace", async (event) => {
    requireTrustedShellSender(event);
    return disconnectWorkspace();
  });
  ipcMain.handle("desktop:cloud-get-info", async (event) => {
    requireTrustedCloudSender(event);
    return cloudDesktopInfo();
  });
  ipcMain.handle("desktop:cloud-get-preferences", (event) => {
    requireTrustedCloudSender(event);
    return publicDesktopPreferences();
  });
  ipcMain.handle("desktop:cloud-update-preferences", async (event, patch) => {
    requireTrustedCloudSender(event);
    return updateDesktopPreferences(patch);
  });
  ipcMain.handle("desktop:cloud-check-update", async (event) => {
    requireTrustedCloudSender(event);
    return checkDesktopUpdate({ interactive: false });
  });
  ipcMain.handle("desktop:cloud-show-notification", (event, input) => {
    requireTrustedCloudSender(event);
    return showAttentionNotification(input);
  });
  ipcMain.handle("desktop:cloud-set-badge-count", (event, count) => {
    requireTrustedCloudSender(event);
    return setAttentionBadge(count);
  });
  ipcMain.handle("desktop:cloud-switch-account", async (event) => {
    requireTrustedCloudSender(event);
    setTimeout(() => {
      void switchAccount().catch((error) => {
        publishState({
          status: "error",
          error: error instanceof Error ? error.message : "desktop_switch_account_failed",
        });
      });
    }, 0);
    return { status: "switching" };
  });
}

function installApplicationMenu() {
  if (process.platform === "win32") {
    Menu.setApplicationMenu(null);
    return;
  }
  const updateItem = {
    label: "检查更新…",
    click: () => { void checkDesktopUpdate({ interactive: true }); },
  };
  const template = [{
    label: app.name,
    submenu: [
      { role: "about" },
      updateItem,
      { type: "separator" },
      { role: "services" },
      { type: "separator" },
      { role: "hide" },
      { role: "hideOthers" },
      { role: "unhide" },
      { type: "separator" },
      { role: "quit" },
    ],
  }];
  template.push(
    { label: "编辑", submenu: [{ role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" }, { role: "paste" }, { role: "selectAll" }] },
    { label: "显示", submenu: [{ role: "reload" }, { role: "togglefullscreen" }] },
    { label: "窗口", submenu: [{ role: "minimize" }, { role: "zoom" }, { role: "close" }] },
  );
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function canNavigateHistory(targetWebContents, direction) {
  const history = targetWebContents.navigationHistory;
  const method = direction === "back" ? "canGoBack" : "canGoForward";
  if (typeof history?.[method] === "function") return Boolean(history[method]());
  return Boolean(typeof targetWebContents[method] === "function" && targetWebContents[method]());
}

function navigateHistory(targetWebContents, direction) {
  if (targetWebContents.isDestroyed()) return;
  const history = targetWebContents.navigationHistory;
  const check = direction === "back" ? "canGoBack" : "canGoForward";
  const action = direction === "back" ? "goBack" : "goForward";
  if (typeof history?.[action] === "function") {
    if (history[check]()) history[action]();
  } else if (typeof targetWebContents[action] === "function" && targetWebContents[check]()) {
    targetWebContents[action]();
  }
}

function buildContextMenuTemplate(targetWebContents, params = {}) {
  const editFlags = params?.editFlags || {};
  if (params?.isEditable) {
    return [
      { label: "撤销", role: "undo", enabled: Boolean(editFlags.canUndo) },
      { label: "重做", role: "redo", enabled: Boolean(editFlags.canRedo) },
      { type: "separator" },
      { label: "剪切", role: "cut", enabled: Boolean(editFlags.canCut) },
      { label: "复制", role: "copy", enabled: Boolean(editFlags.canCopy) },
      { label: "粘贴", role: "paste", enabled: Boolean(editFlags.canPaste) },
      { label: "全选", role: "selectAll", enabled: Boolean(editFlags.canSelectAll) },
    ];
  }

  const template = [];
  if (typeof params?.selectionText === "string" && params.selectionText.trim().length > 0) {
    template.push({ label: "复制", role: "copy" }, { type: "separator" });
  }
  template.push(
    {
      label: "刷新页面",
      click: () => {
        if (!targetWebContents.isDestroyed()) targetWebContents.reload();
      },
    },
    {
      label: "返回上一页",
      enabled: canNavigateHistory(targetWebContents, "back"),
      click: () => {
        navigateHistory(targetWebContents, "back");
      },
    },
    {
      label: "前进",
      enabled: canNavigateHistory(targetWebContents, "forward"),
      click: () => {
        navigateHistory(targetWebContents, "forward");
      },
    },
  );
  return template;
}

function installContextMenu(targetWebContents) {
  if (!targetWebContents || targetWebContents.isDestroyed()) return;
  targetWebContents.on("context-menu", (_event, params) => {
    if (targetWebContents.isDestroyed() || !mainWindow || mainWindow.isDestroyed()) return;
    const template = buildContextMenuTemplate(targetWebContents, params);
    if (template.length === 0) return;
    const popupOptions = { window: mainWindow };
    if (params?.frame) popupOptions.frame = params.frame;
    if (params?.menuSourceType) popupOptions.sourceType = params.menuSourceType;
    Menu.buildFromTemplate(template).popup(popupOptions);
  });
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function createWindowsTrayIcon() {
  // 托盘图标和应用图标同一个标志（名片那个），缩到托盘大小。
  return nativeImage.createFromDataURL(`data:image/png;base64,${TRAY_ICON_PNG}`).resize({ width: 16, height: 16, quality: "best" });
}

function installBackgroundTray() {
  if (process.platform !== "win32" || backgroundTray) return;
  backgroundTray = new Tray(createWindowsTrayIcon());
  backgroundTray.setToolTip("BizHub BOS");
  backgroundTray.setContextMenu(Menu.buildFromTemplate([
    { label: "打开 BizHub", click: showMainWindow },
    { label: "检查更新…", click: () => { void checkDesktopUpdate({ interactive: true }); } },
    { type: "separator" },
    {
      label: "退出 BizHub",
      click: () => {
        quitRequested = true;
        app.quit();
      },
    },
  ]));
  backgroundTray.on("click", showMainWindow);
}

async function createMainWindow() {
  const smokeProfile = process.env.BIZHUB_DESKTOP_SMOKE_PROFILE;
  if (!smokeProfile) publishState({ autoLoginStatus: "resolving" });
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 960,
    minHeight: 640,
    autoHideMenuBar: process.platform === "win32",
    backgroundColor: publicDesktopPreferences().effectiveTheme === "dark" ? "#15191d" : "#f4f6f8",
    title: "BizHub BOS",
    ...(process.platform === "darwin" ? {
      titleBarStyle: "hiddenInset",
      trafficLightPosition: { x: 14, y: 15 },
    } : {}),
    ...(process.platform === "win32" ? {
      titleBarStyle: "hidden",
      titleBarOverlay: titleBarOverlayForTheme(publicDesktopPreferences().effectiveTheme),
    } : {}),
    webPreferences: {
      allowRunningInsecureContent: false,
      contextIsolation: true,
      devTools: !app.isPackaged,
      experimentalFeatures: false,
      nodeIntegration: false,
      preload: path.join(__dirname, "preload.cjs"),
      sandbox: true,
      webSecurity: true,
    },
  });
  if (process.platform === "win32") mainWindow.setMenuBarVisibility(false);
  mainWindow.webContents.session.setPermissionCheckHandler(() => false);
  mainWindow.webContents.session.setPermissionRequestHandler(
    (_webContents, _permission, callback) => callback(false),
  );
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  mainWindow.webContents.on("will-navigate", (event, url) => {
    const destination = new URL(url);
    if (destination.protocol !== "bizhub-shell:" || destination.host !== "app") {
      event.preventDefault();
    }
  });
  installContextMenu(mainWindow.webContents);
  mainWindow.on("resize", setWorkspaceBounds);
  for (const eventName of [
    "enter-full-screen",
    "leave-full-screen",
    "enter-html-full-screen",
    "leave-html-full-screen",
  ]) {
    mainWindow.on(eventName, publishWindowChrome);
  }
  mainWindow.on("close", (event) => {
    const closeAction = resolveWindowCloseAction(desktopPreferences, {
      quitRequested,
      shutdownInProgress,
    });
    if (closeAction === "allow") return;
    if (closeAction === "quit") {
      quitRequested = true;
      app.quit();
      return;
    }
    event.preventDefault();
    mainWindow.hide();
  });
  mainWindow.on("closed", () => {
    destroyWorkspaceView();
    mainWindow = null;
  });
  await mainWindow.loadURL(SHELL_URL);
  applyDesktopPreferences();
  if (process.platform === "darwin" && app.isPackaged) {
    await finalizePendingMacUpdate({
      executablePath: app.getPath("exe"),
      currentVersion: app.getVersion(),
      updateRoot: updateDownloadRoot(),
    }).catch(() => {});
  }
  if (smokeProfile) await refreshSavedAccountState();

  if (smokeProfile) {
    try {
      await openWorkspace(await loadConnectionProfile(path.resolve(smokeProfile)));
    } catch (error) {
      finishSmoke({
        status: "error",
        error: error instanceof Error ? error.message : "desktop_smoke_failed",
      }, 1);
    }
    return;
  }
  await trySavedAccountLogin();
}

if (squirrelStartupHandled) {
  // Squirrel startup handling owns this short-lived process.
} else if (!hasSingleInstanceLock) {
  app.quit();
} else {
  app.whenReady().then(async () => {
    protocol.handle("bizhub-shell", serveShellAsset);
    desktopPreferences = await loadPreferences(desktopUserDataRoot())
      .catch(() => ({ ...DEFAULT_PREFERENCES }));
    installIpcHandlers();
    installApplicationMenu();
    installBackgroundTray();
    nativeTheme.on("updated", () => {
      if (desktopPreferences.theme === "system") applyDesktopPreferences();
    });
    await createMainWindow();
    if (!autoUpdateSuppressed() && desktopPreferences.automaticUpdates) {
      setTimeout(() => { void checkDesktopUpdate({ interactive: false, automatic: true }); }, 3_000);
    }
  });

  app.on("second-instance", () => {
    showMainWindow();
  });

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      void createMainWindow();
    } else {
      showMainWindow();
    }
  });

  app.on("before-quit", () => {
    quitRequested = true;
    destroyWorkspaceView();
  });
  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") app.quit();
  });
}
