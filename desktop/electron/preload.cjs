const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("bizhubDesktop", {
  loginAccount: (input) => ipcRenderer.invoke("desktop:login-account", input),
  resumeAccount: (accountId) => ipcRenderer.invoke("desktop:resume-account", { accountId }),
  switchAccount: (accountId = "") => ipcRenderer.invoke("desktop:switch-account", { accountId }),
  lookupAccount: (accountId) => ipcRenderer.invoke("desktop:lookup-account", { accountId }),
  loginEnterprise: (input) => ipcRenderer.invoke("desktop:login-enterprise", input),
  forgetRememberedLogin: () => ipcRenderer.invoke("desktop:forget-remembered-login"),
  resetAccountLookup: () => ipcRenderer.invoke("desktop:reset-account-lookup"),
  connectEnterpriseWorkspace: (connectionId) => ipcRenderer.invoke(
    "desktop:connect-enterprise-workspace",
    { connectionId },
  ),
  disconnectWorkspace: () => ipcRenderer.invoke("desktop:disconnect-workspace"),
  getUpdateState: () => ipcRenderer.invoke("desktop:get-update-state"),
  checkUpdate: () => ipcRenderer.invoke("desktop:check-update"),
  downloadUpdate: () => ipcRenderer.invoke("desktop:download-update"),
  installUpdate: () => ipcRenderer.invoke("desktop:install-update"),
  getState: () => ipcRenderer.invoke("desktop:get-state"),
  getPreferences: () => ipcRenderer.invoke("desktop:get-preferences"),
  updatePreferences: (patch) => ipcRenderer.invoke("desktop:update-preferences", patch),
  ...(process.env.BIZHUB_DESKTOP_ACCOUNT_FLOW_SMOKE === "1" ? {
    hideWindowForSmoke: () => ipcRenderer.invoke("desktop:smoke-hide-window"),
    restoreWindowForSmoke: () => ipcRenderer.invoke("desktop:smoke-restore-window"),
    quitAppForSmoke: () => ipcRenderer.invoke("desktop:smoke-quit-app"),
  } : {}),
  onStateChange: (listener) => {
    if (typeof listener !== "function") return () => {};
    const handler = (_event, state) => listener(state);
    ipcRenderer.on("desktop:state", handler);
    return () => ipcRenderer.removeListener("desktop:state", handler);
  },
  onPreferencesChange: (listener) => {
    if (typeof listener !== "function") return () => {};
    const handler = (_event, preferences) => listener(preferences);
    ipcRenderer.on("desktop:preferences", handler);
    return () => ipcRenderer.removeListener("desktop:preferences", handler);
  },
  onWindowChromeChange: (listener) => {
    if (typeof listener !== "function") return () => {};
    const handler = (_event, windowChrome) => listener(windowChrome);
    ipcRenderer.on("desktop:window-chrome", handler);
    return () => ipcRenderer.removeListener("desktop:window-chrome", handler);
  },
});
