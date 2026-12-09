import * as ed25519 from "./vendor/noble-ed25519.js";
import { bindHoldToTalkButton } from "./hold-to-talk.js";
import { installBizHubNativeBridge } from "./native-bridge.js";
import { canScanWithCamera, decodeQrFromImageFile, startQrCamera } from "./qr-camera.js";
import {
  hashAccountId,
  normalizeWorkspaceOrigin,
  parseWorkspaceQrPayload,
  resolveAccountWorkspaces,
} from "./workspace-discovery.js";
import { buildWorkspaceMobileUrl, friendlyError } from "./workspace-session.js";
import {
  DEMO_ACTIVITY,
  DEMO_ASK_SUGGESTIONS,
  DEMO_LEDGER_ITEMS,
  DEMO_METRICS,
  DEMO_STOCK_BARS,
  DEMO_TODOS,
  DEMO_WORKSPACE_META,
} from "./demo-data.js";

const APP_VERSION = "0.1.0";
const DEMO_TABS = ["today", "todo", "ask", "business"];
const VOICE_CANCEL_SLIDE_PX = 64;
const VOICE_WAVE_BARS = 9;

async function loadJsonConfig(url, fallback) {
  try {
    const res = await fetch(url);
    if (!res.ok) return fallback;
    return await res.json();
  } catch {
    return fallback;
  }
}

async function nobleVerifyFallback(signatureBytes, messageBytes, rawPublicKey) {
  return ed25519.verifyAsync(signatureBytes, messageBytes, rawPublicKey);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function bosMarkSvg() {
  return `<svg viewBox="10 6 84 90" aria-hidden="true">
    <path class="logo-ink-stroke" d="M18 14H50a15 15 0 0 1 0 30H18Z" fill="none" stroke-width="8"/>
    <path class="logo-ink-fill" d="M14 54H66a19 19 0 0 1 0 38H14Z"/>
    <rect class="logo-beam" x="76" y="10" width="14" height="14"/>
  </svg>`;
}

const ICON_PATHS = {
  today: '<path d="M3 10.5 12 4l9 6.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/>',
  todo: '<rect x="4" y="3.5" width="16" height="17" rx="2.5"/><path d="m8.5 12 2.5 2.5 4.5-5"/>',
  ask: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>',
  business: '<path d="M4 20V10M10 20V4M16 20v-7M21 20H3"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  qr: '<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h2v2h-2zM18 18h2v2h-2zM14 18h2M18 14h2"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  cloudOff: '<path d="M3 3l18 18M8.5 6.4A6 6 0 0 1 17.7 10H18a4 4 0 0 1 2.4 7.2M16 18H7a5 5 0 0 1-1.7-9.7"/>',
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>',
  arrowUp: '<path d="M12 19V5M6 11l6-6 6 6"/>',
};

function icon(name, className = "icon") {
  return `<svg class="${className}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name] || ""}</svg>`;
}

function formatTodayLabel(date = new Date()) {
  try {
    return new Intl.DateTimeFormat("zh-CN", { month: "long", day: "numeric", weekday: "short" }).format(date);
  } catch {
    return "";
  }
}

function demoTabFromHash(hash) {
  const match = /^#\/demo\/([a-z]+)$/.exec(String(hash || ""));
  if (!match) return null;
  return DEMO_TABS.includes(match[1]) ? match[1] : "today";
}

export { friendlyError };

export function toWorkspaceOption(entry) {
  const summary = entry?.summary || {};
  return {
    origin: summary.applicationOrigin,
    displayName: summary.displayName,
    connectionId: summary.connectionId,
    signerFingerprint: summary.signerFingerprint,
    badge: "已核验",
  };
}

export function applyResolvedWorkspaces(state, lookupResult, rawAccountInput = state.accountInput) {
  state.resolvedWorkspaces = Array.isArray(lookupResult?.workspaces) ? lookupResult.workspaces : [];
  state.erpnextUser = lookupResult?.erpnextUser || lookupResult?.accountId || null;
  state.workspaceAccountInput = String(rawAccountInput || "").trim();
  state.selectedWorkspace = state.resolvedWorkspaces.length > 0
    ? toWorkspaceOption(state.resolvedWorkspaces[0])
    : null;
  return state.selectedWorkspace;
}

export function selectResolvedWorkspaceAt(state, index) {
  const idx = Number(index);
  if (!Array.isArray(state?.resolvedWorkspaces) || !Number.isInteger(idx) || idx < 0 || idx >= state.resolvedWorkspaces.length) {
    return false;
  }
  const next = toWorkspaceOption(state.resolvedWorkspaces[idx]);
  const changed = state.selectedWorkspace?.connectionId !== next.connectionId
    || state.selectedWorkspace?.origin !== next.origin;
  state.selectedWorkspace = next;
  state.errorText = "";
  if (changed) {
    state.passwordInput = "";
  }
  return true;
}

export function renderSelectedWorkspaceSectionHtml(state) {
  const ws = state?.selectedWorkspace;
  if (!ws) return "";

  const resolvedList = Array.isArray(state?.resolvedWorkspaces) ? state.resolvedWorkspaces : [];
  if (resolvedList.length > 1) {
    return `
      <section class="ws-choice-section" data-testid="verified-workspace-box" aria-label="选择要登录的企业">
        <div class="ws-choice-label">选择要进入的企业（共 ${resolvedList.length} 家）</div>
        <ul class="list ws-choice-list" role="radiogroup" aria-label="已找到的企业工作区" data-testid="workspace-choice-list">
          ${resolvedList.map((entry, idx) => {
            const option = toWorkspaceOption(entry);
            const isSelected = Boolean(
              (option.connectionId && ws.connectionId === option.connectionId)
              || (!option.connectionId && option.origin === ws.origin),
            );
            const initial = escapeHtml(String(option.displayName || "企").trim().slice(0, 1));
            let host = "";
            try {
              host = option.origin ? new URL(option.origin).hostname : "";
            } catch {
              host = option.origin || "";
            }
            return `
              <li>
                <button
                  type="button"
                  role="radio"
                  aria-checked="${isSelected ? "true" : "false"}"
                  class="ws-choice-row ${isSelected ? "is-selected" : ""}"
                  data-workspace-index="${idx}"
                  data-workspace-origin="${escapeHtml(option.origin)}"
                  data-testid="workspace-choice-${idx}"
                >
                  <span class="ws-avatar" aria-hidden="true">${initial}</span>
                  <span class="ws-confirm-text">
                    <strong>${escapeHtml(option.displayName)}</strong>
                    <span>${escapeHtml(host)}</span>
                  </span>
                  ${isSelected
                    ? `<span class="ws-badge">${icon("check", "icon icon-xs")}已选</span>`
                    : `<span class="ws-radio-dot" aria-hidden="true"></span>`}
                </button>
              </li>
            `;
          }).join("")}
        </ul>
      </section>
    `;
  }

  const wsInitial = escapeHtml(String(ws.displayName || "企").trim().slice(0, 1));
  let wsHost = "";
  try {
    wsHost = ws.origin ? new URL(ws.origin).hostname : "";
  } catch {
    wsHost = ws.origin || "";
  }
  return `
    <section class="ws-confirm" data-testid="verified-workspace-box" aria-label="已找到的企业">
      <span class="ws-avatar" aria-hidden="true">${wsInitial}</span>
      <span class="ws-confirm-text">
        <strong>${escapeHtml(ws.displayName)}</strong>
        <span>${escapeHtml(wsHost)}</span>
      </span>
      <span class="ws-badge">${icon("check", "icon icon-xs")}${escapeHtml(ws.badge || "已核验")}</span>
    </section>
  `;
}

export function createVoiceHoldActions({
  state,
  bridge,
  warmHoldMs = 15_000,
  onUpdateVoiceDom = () => {},
  onVoiceCompleted = () => {},
  setTimer = setTimeout,
  clearTimer = clearTimeout,
}) {
  let voiceHoldToken = 0;
  let voiceStartPending = false;
  let activeStartedToken = 0;
  let releaseRequestedWhilePending = false;
  let warmStandbyBadgeTimer = null;

  function clearWarmStandbyBadgeTimer() {
    if (warmStandbyBadgeTimer !== null) {
      clearTimer(warmStandbyBadgeTimer);
      warmStandbyBadgeTimer = null;
    }
  }

  function armWarmStandbyBadgeTimer() {
    state.voiceWarmStandby = true;
    clearWarmStandbyBadgeTimer();
    warmStandbyBadgeTimer = setTimer(() => {
      warmStandbyBadgeTimer = null;
      if (!state.voiceRecording && !voiceStartPending) {
        state.voiceWarmStandby = false;
        onUpdateVoiceDom();
      }
    }, warmHoldMs);
  }

  async function startVoiceHold(event, isStillHolding) {
    if (state.voiceRecording || voiceStartPending) return;
    voiceHoldToken += 1;
    const currentToken = voiceHoldToken;
    voiceStartPending = true;
    activeStartedToken = 0;
    releaseRequestedWhilePending = false;

    clearWarmStandbyBadgeTimer();
    state.voiceChunkCount = 0;
    state.voiceByteCount = 0;
    state.voiceRms = 18;
    state.voiceCancelArmed = false;
    state.voiceStartY = typeof event?.clientY === "number" ? event.clientY : null;
    state.voiceRecording = true;
    state.voiceNotice = "";
    bridge.haptic?.("light");
    onUpdateVoiceDom();

    try {
      await bridge.voice.start(
        (chunk) => {
          if (currentToken !== voiceHoldToken || !state.voiceRecording) return;
          state.voiceChunkCount += 1;
          state.voiceByteCount += chunk.byteLength;
          onUpdateVoiceDom();
        },
        (rms) => {
          if (currentToken !== voiceHoldToken || !state.voiceRecording) return;
          state.voiceRms = rms;
          onUpdateVoiceDom();
        },
      );
      voiceStartPending = false;

      const tokenEnded = currentToken !== voiceHoldToken || !state.voiceRecording;
      const fingerReleased = typeof isStillHolding === "function" && !isStillHolding();
      if (tokenEnded || fingerReleased || releaseRequestedWhilePending) {
        const shouldFullRelease = releaseRequestedWhilePending;
        releaseRequestedWhilePending = false;
        if (currentToken === voiceHoldToken) {
          voiceHoldToken += 1;
        }
        state.voiceRecording = false;
        state.voiceCancelArmed = false;
        state.voiceStartY = null;
        state.voiceRms = 0;
        onUpdateVoiceDom();
        try {
          await bridge.voice.stop();
          if (shouldFullRelease) {
            state.voiceWarmStandby = false;
            await bridge.voice?.release?.();
          } else {
            armWarmStandbyBadgeTimer();
          }
        } catch {
          state.voiceWarmStandby = false;
        }
        onUpdateVoiceDom();
        return;
      }

      activeStartedToken = currentToken;
    } catch (err) {
      voiceStartPending = false;
      releaseRequestedWhilePending = false;
      if (currentToken === voiceHoldToken) {
        voiceHoldToken += 1;
      }
      state.voiceRecording = false;
      state.voiceWarmStandby = false;
      state.voiceCancelArmed = false;
      state.voiceStartY = null;
      state.voiceRms = 0;
      state.voiceNotice = friendlyError(err?.code || err?.message || "voice_permission_denied");
      onUpdateVoiceDom();
    }
  }

  async function stopVoiceHold() {
    if (!state.voiceRecording && !voiceStartPending) return;
    const wasPendingStartup = voiceStartPending && activeStartedToken === 0;
    const cancelled = state.voiceCancelArmed;
    voiceHoldToken += 1;
    activeStartedToken = 0;
    state.voiceRecording = false;
    state.voiceCancelArmed = false;
    state.voiceStartY = null;
    state.voiceRms = 0;

    if (wasPendingStartup) {
      onUpdateVoiceDom();
      return;
    }

    try {
      await bridge.voice.stop();
      armWarmStandbyBadgeTimer();
    } catch {
      state.voiceWarmStandby = false;
    }

    if (cancelled) {
      state.voiceNotice = "已取消，这句没有发出";
      onUpdateVoiceDom();
      return;
    }
    const seconds = Math.max(1, Math.round(state.voiceChunkCount / 10));
    state.voiceNotice = "";
    onVoiceCompleted(seconds);
    onUpdateVoiceDom();
  }

  function releaseVoiceHardware() {
    clearWarmStandbyBadgeTimer();
    voiceHoldToken += 1;
    activeStartedToken = 0;
    state.voiceRecording = false;
    state.voiceWarmStandby = false;
    state.voiceCancelArmed = false;
    state.voiceStartY = null;
    state.voiceRms = 0;
    if (voiceStartPending) {
      releaseRequestedWhilePending = true;
      return;
    }
    void bridge.voice?.release?.();
  }

  return {
    clearWarmStandbyBadgeTimer,
    startVoiceHold,
    stopVoiceHold,
    releaseVoiceHardware,
    getStateSnapshot() {
      return {
        voiceHoldToken,
        voiceStartPending,
        activeStartedToken,
      };
    },
  };
}

async function main() {
  const root = document.getElementById("app");
  if (!root) return;

  const [directoryConfig, trustStore] = await Promise.all([
    loadJsonConfig("./config/account-directory.json", {
      schema_version: "bizhub.desktop-account-directory.v1",
      resolve_url: "https://bizhub-account-directory.38.49.54.254.nip.io:8443/v1/desktop/workspaces/resolve",
    }),
    loadJsonConfig("./config/trusted-connection-keys.json", {
      schema_version: "bizhub.desktop-trust-store.v1",
      keys: [],
    }),
  ]);

  const state = {
    mode: "login", // 'login' | 'demo' | 'offline' | 'connected'
    activeTab: "today", // 'today' | 'todo' | 'ask' | 'business'
    ledgerFilter: "all",
    accountInput: "",
    workspaceAccountInput: "",
    accountSha256Preview: "",
    passwordInput: "",
    manualUrlInput: "",
    qrInputVisible: false,
    qrPayloadInput: "",
    manualExpanded: false,
    working: false,
    reconnecting: false,
    errorText: "",
    resolvedWorkspaces: [],
    selectedWorkspace: null,
    erpnextUser: null,
    todoDoneIds: new Set(),
    sheetTodoId: null,
    askHistory: [],
    voiceWarmStandby: false,
    voiceRecording: false,
    voiceCancelArmed: false,
    voiceStartY: null,
    voiceRms: 0,
    voiceChunkCount: 0,
    voiceByteCount: 0,
    voiceNotice: "",
  };

  let activeHoldController = null;
  let sheetKeyHandler = null;

  function disposeHoldController() {
    if (activeHoldController) {
      activeHoldController.dispose();
      activeHoldController = null;
    }
  }

  function detachSheetKeyHandler() {
    if (sheetKeyHandler) {
      document.removeEventListener("keydown", sheetKeyHandler);
      sheetKeyHandler = null;
    }
  }

  function pendingTodoCount() {
    return DEMO_TODOS.filter((todo) => !state.todoDoneIds.has(todo.id)).length;
  }

  let voiceHoldActions = null;

  const bridge = installBizHubNativeBridge(window, {
    appVersion: APP_VERSION,
    onWorkspaceSwitched: () => {
      disposeHoldController();
      voiceHoldActions?.releaseVoiceHardware();
      state.mode = "login";
      state.resolvedWorkspaces = [];
      state.selectedWorkspace = null;
      state.erpnextUser = null;
      state.passwordInput = "";
      state.errorText = "";
      if (window.location.search.includes("offline=1")) {
        window.history.replaceState(null, "", window.location.pathname);
      }
      render();
    },
  });

  if (!bridge) {
    return;
  }

  // 同一部手机登录：App 被手机网页“在本机 App 中登录”拉起时，原生把登录确认页网址带在 device_login 里交过来，
  // 按扫码认到同一张码的路走（同样核验网址），不另立一条登录路。
  const appLinkPayload = new URLSearchParams(window.location.search).get("device_login") || "";
  if (appLinkPayload) {
    window.history.replaceState(null, "", window.location.pathname);
    state.qrPayloadInput = appLinkPayload;
    render();
    void handleQrBind();
    return;
  }

  const existingOrigin = bridge.getWorkspaceOrigin?.() || "";
  const hashTab = demoTabFromHash(window.location.hash);
  if (existingOrigin) {
    if (window.location.search.includes("offline=1")) {
      state.mode = hashTab ? "demo" : "offline";
      if (hashTab) state.activeTab = hashTab;
    } else if (!window.location.search.includes("stay_shell=1")) {
      window.location.replace(buildWorkspaceMobileUrl(existingOrigin));
      return;
    } else {
      state.mode = "connected";
    }
  } else if (hashTab) {
    state.mode = "demo";
    state.activeTab = hashTab;
  }

  async function handleAccountLookup(event) {
    event?.preventDefault?.();
    if (state.working) return;
    state.errorText = "";
    state.working = true;
    render();
    try {
      state.accountSha256Preview = await hashAccountId(state.accountInput);
      const res = await resolveAccountWorkspaces(state.accountInput, {
        config: directoryConfig,
        trustStore,
        shellVersion: APP_VERSION,
        fallbackVerify: nobleVerifyFallback,
        nativeResolve: typeof bridge.resolveAccountDirectory === "function"
          ? (req) => bridge.resolveAccountDirectory(req)
          : undefined,
      });
      if (res.status === "not_found" || res.workspaces.length === 0) {
        state.errorText = friendlyError("desktop_account_not_found");
        bridge.haptic?.("warning");
      } else {
        applyResolvedWorkspaces(state, res, state.accountInput);
        bridge.haptic?.("light");
      }
    } catch (err) {
      state.errorText = friendlyError(err?.message || "lookup_failed");
      bridge.haptic?.("warning");
    } finally {
      state.working = false;
      render();
      if (state.selectedWorkspace) {
        document.getElementById(state.erpnextUser ? "password-input" : "workspace-account-input")?.focus();
      }
    }
  }

  async function handleWorkspaceLogin(event) {
    event?.preventDefault?.();
    if (!state.selectedWorkspace || state.working) return;

    const loginAccount = (
      state.erpnextUser
      || state.workspaceAccountInput.trim()
      || state.accountInput.trim()
    );
    if (!loginAccount) {
      state.errorText = friendlyError("desktop_account_id_invalid");
      bridge.haptic?.("warning");
      render();
      return;
    }
    if (!state.passwordInput) {
      state.errorText = friendlyError("mobile_login_password_required");
      bridge.haptic?.("warning");
      render();
      return;
    }

    state.working = true;
    state.errorText = "";
    render();
    try {
      const origin = state.selectedWorkspace.origin;
      const loginRes = await bridge.loginWorkspace({
        origin,
        accountId: loginAccount,
        password: state.passwordInput,
      });

      if (!loginRes?.ok) {
        state.errorText = friendlyError(loginRes?.errorCode || "mobile_login_server_unreachable");
        bridge.haptic?.("warning");
        return;
      }

      state.passwordInput = "";
      bridge.haptic?.("light");

      if (loginRes.navigated) {
        return;
      }
      if (!window.location.search.includes("stay_shell=1")) {
        window.location.assign(loginRes.targetUrl || buildWorkspaceMobileUrl(origin));
        return;
      }
      state.mode = "connected";
    } catch (err) {
      state.errorText = friendlyError(err?.code || err?.message || "mobile_login_server_unreachable");
      bridge.haptic?.("warning");
    } finally {
      state.working = false;
      render();
    }
  }

  function resetWorkspaceChoice() {
    state.resolvedWorkspaces = [];
    state.selectedWorkspace = null;
    state.erpnextUser = null;
    state.workspaceAccountInput = "";
    state.passwordInput = "";
    state.errorText = "";
    render();
    document.getElementById("account-input")?.focus();
  }

  function selectManualOrQrWorkspace(origin, displayName, badge) {
    state.resolvedWorkspaces = [];
    state.selectedWorkspace = {
      origin,
      displayName: displayName || new URL(origin).hostname,
      badge,
    };
    state.erpnextUser = null;
    if (!state.workspaceAccountInput && state.accountInput.trim()) {
      state.workspaceAccountInput = state.accountInput.trim();
    }
    state.manualExpanded = false;
    bridge.haptic?.("light");
    render();
    document.getElementById("workspace-account-input")?.focus();
  }

  function handleManualBind(event) {
    event?.preventDefault?.();
    state.errorText = "";
    try {
      const origin = normalizeWorkspaceOrigin(state.manualUrlInput);
      selectManualOrQrWorkspace(origin, new URL(origin).hostname, "手动填写");
    } catch (err) {
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
    }
  }

  async function handleQrBind() {
    if (state.working) return;
    state.errorText = "";
    try {
      const parsed = await parseWorkspaceQrPayload(state.qrPayloadInput, {
        trustStore,
        shellVersion: APP_VERSION,
        fallbackVerify: nobleVerifyFallback,
      });
      if (parsed.kind === "device-login") {
        // 已登录手机出示的一次性登录码：先绑定这家企业（之后每次打开 App 直接进它），再在 App 里打开扫码登录确认页，
        // 点“确认登录”后服务器在 App 网页里种下登录凭证（按站点会话有效期记住），以后打开就是登录着的。
        state.working = true;
        render();
        await bridge.setWorkspaceOrigin(parsed.origin);
        bridge.haptic?.("light");
        window.location.assign(parsed.loginUrl);
        return;
      }
      const badge = parsed.kind === "signed-envelope" ? "已核验" : "扫码填写";
      selectManualOrQrWorkspace(parsed.origin, parsed.displayName, badge);
    } catch (err) {
      state.working = false;
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
    }
  }

  // 相机扫码：浮层挂在页面最外层，不随 render() 重画；认到码就关相机、按粘贴同一条路处理，相机打不开就退回粘贴框。
  function openQrScanner() {
    const overlay = document.createElement("div");
    overlay.className = "qr-scan";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-label", "扫描二维码");
    overlay.innerHTML = `
      <video class="qr-scan__video" playsinline muted></video>
      <div class="qr-scan__frame" aria-hidden="true"></div>
      <label class="btn btn-outline qr-scan__album">从相册选择<input type="file" accept="image/*" hidden></label>
      <button type="button" class="btn btn-outline qr-scan__close">取消</button>
    `;
    document.body.appendChild(overlay);
    let stop = () => {};
    const close = () => {
      stop();
      overlay.remove();
    };
    stop = startQrCamera(overlay.querySelector("video"), {
      onResult: (text) => {
        close();
        state.qrPayloadInput = text;
        void handleQrBind();
      },
      onError: (code) => {
        close();
        state.errorText = friendlyError(code);
        state.qrInputVisible = true;
        bridge.haptic?.("warning");
        render();
      },
    });
    overlay.querySelector(".qr-scan__close")?.addEventListener("click", close);
    overlay.querySelector(".qr-scan__album input")?.addEventListener("change", (event) => handleQrImagePick(event, close));
  }

  // 从相册选一张带码的图（截屏、别人发来的图片），用同一个认码器认，认到后按扫到同一条路走。
  async function handleQrImagePick(event, beforeHandle = () => {}) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    const text = await decodeQrFromImageFile(file);
    beforeHandle();
    if (!text) {
      state.errorText = friendlyError("mobile_qr_image_unreadable");
      bridge.haptic?.("warning");
      render();
      return;
    }
    state.qrPayloadInput = text;
    void handleQrBind();
  }

  function setDemoHash(tab) {
    window.history.replaceState(null, "", `${window.location.search}#/demo/${tab}`);
  }

  function openDemoMode() {
    // Do NOT open microphone on page entry: mic only activates on actual press-and-hold!
    state.errorText = "";
    state.mode = "demo";
    state.activeTab = "today";
    state.sheetTodoId = null;
    state.voiceWarmStandby = false;
    state.voiceRecording = false;
    setDemoHash("today");
    window.scrollTo(0, 0);
    bridge.haptic?.("light");
    render();
  }

  function releaseDemoVoiceHardware() {
    disposeHoldController();
    voiceHoldActions?.releaseVoiceHardware();
  }

  function exitDemoMode() {
    releaseDemoVoiceHardware();
    detachSheetKeyHandler();
    state.sheetTodoId = null;
    state.todoDoneIds = new Set();
    state.askHistory = [];
    state.voiceNotice = "";
    state.mode = bridge.getWorkspaceOrigin?.() && window.location.search.includes("offline=1")
      ? "offline"
      : "login";
    window.history.replaceState(null, "", window.location.search || "#/");
    window.scrollTo(0, 0);
    render();
  }

  function voiceWaveHeights() {
    const level = state.voiceRecording ? Math.max(10, Math.min(100, state.voiceRms)) : 0;
    const shape = [0.35, 0.55, 0.8, 0.95, 1, 0.95, 0.8, 0.55, 0.35];
    return shape.slice(0, VOICE_WAVE_BARS).map((factor, index) => {
      const jitter = state.voiceRecording ? ((state.voiceChunkCount + index * 3) % 5) * 0.06 : 0;
      return Math.round(Math.max(12, Math.min(100, level * (factor + jitter))));
    });
  }

  function voiceStatusText() {
    if (state.voiceRecording) return "";
    if (state.voiceWarmStandby) return "可以接着说";
    return "";
  }

  /**
   * Updates the voice dock and recording overlay in place without re-creating `#voice-hold-btn`,
   * preserving pointer capture and element identity throughout the hold gesture.
   */
  function updateVoiceDom() {
    const holdBtn = document.getElementById("voice-hold-btn");
    if (holdBtn) {
      holdBtn.classList.toggle("recording", state.voiceRecording);
      holdBtn.classList.toggle("cancel", state.voiceRecording && state.voiceCancelArmed);
      const label = holdBtn.querySelector(".voice-hold-label");
      if (label) {
        label.textContent = state.voiceRecording
          ? (state.voiceCancelArmed ? "松开 取消" : "松开 发送")
          : "按住 说话";
      }
    }
    const overlay = document.getElementById("voice-overlay");
    if (overlay) {
      overlay.classList.toggle("show", state.voiceRecording);
      overlay.classList.toggle("cancel", state.voiceRecording && state.voiceCancelArmed);
      overlay.setAttribute("aria-hidden", state.voiceRecording ? "false" : "true");
      const title = overlay.querySelector(".voice-overlay-title");
      if (title) {
        title.textContent = state.voiceCancelArmed ? "松开手指，取消发送" : "正在听…";
      }
      const hint = overlay.querySelector(".voice-overlay-hint");
      if (hint) {
        hint.textContent = state.voiceCancelArmed ? "下滑回来可继续说" : "松开发送 · 上滑取消";
      }
      const heights = voiceWaveHeights();
      overlay.querySelectorAll(".voice-wave i").forEach((bar, index) => {
        bar.style.height = `${heights[index] ?? 12}%`;
      });
    }
    const stats = document.getElementById("voice-live-stats");
    if (stats) {
      stats.textContent = voiceStatusText();
    }
    const notice = document.querySelector('[data-testid="voice-notice"]');
    if (notice) {
      notice.textContent = state.voiceNotice;
    }
  }

  function handleVoiceMove(event) {
    if (!state.voiceRecording || state.voiceStartY === null) return;
    const clientY = typeof event?.clientY === "number" ? event.clientY : state.voiceStartY;
    const armed = state.voiceStartY - clientY > VOICE_CANCEL_SLIDE_PX;
    if (armed !== state.voiceCancelArmed) {
      state.voiceCancelArmed = armed;
      if (armed) bridge.haptic?.("warning");
      updateVoiceDom();
    }
  }

  function appendAskAnswer(question, answer) {
    state.askHistory.push({ question, answer });
    if (state.askHistory.length > 6) state.askHistory.shift();
  }

  function sampleTodoAnswer() {
    const pending = pendingTodoCount();
    return pending > 0
      ? `还有 ${pending} 件等你处理，最早的是「${DEMO_TODOS.find((t) => !state.todoDoneIds.has(t.id))?.title ?? ""}」。本月销售 ¥186,400。`
      : "待办都处理完了。本月销售 ¥186,400，待收货款 ¥38,000。";
  }

  voiceHoldActions = createVoiceHoldActions({
    state,
    bridge,
    onUpdateVoiceDom: updateVoiceDom,
    onVoiceCompleted: (seconds) => {
      appendAskAnswer(`语音 ${seconds} 秒`, sampleTodoAnswer());
      renderAskConversationOnly();
    },
  });
  const { startVoiceHold, stopVoiceHold } = voiceHoldActions;

  /* ---------- Start (login) screen ---------- */

  function renderManualSection() {
    return `
      <details class="alt-panel" data-testid="manual-url-details" ${state.manualExpanded ? "open" : ""}>
        <summary class="alt-summary" id="manual-summary" aria-expanded="${state.manualExpanded ? "true" : "false"}">
          ${icon("qr")}
          <span>扫码或填写企业网址</span>
          ${icon("chevronDown", "icon chevron")}
        </summary>
        <div class="alt-body">
          <button type="button" id="toggle-qr-btn" data-testid="scan-qr-btn" class="btn btn-outline btn-compact">
            ${state.qrInputVisible ? "收起二维码" : "扫描企业二维码"}
          </button>
          <label class="btn btn-outline btn-compact" data-testid="pick-qr-image">
            从相册选择二维码<input type="file" id="qr-image-input" accept="image/*" hidden>
          </label>
          ${state.qrInputVisible ? `
            <div class="form-stack">
              <label class="field">
                <span class="field-label">二维码内容</span>
                <input
                  id="qr-payload-input"
                  data-testid="qr-payload-input"
                  class="field-input"
                  type="text"
                  autocomplete="off"
                  placeholder="粘贴扫码结果"
                  value="${escapeHtml(state.qrPayloadInput)}"
                >
              </label>
              <button type="button" id="confirm-qr-btn" class="btn btn-outline">使用这个二维码</button>
            </div>
          ` : ""}
          <form id="manual-url-form" class="form-stack">
            <label class="field">
              <span class="field-label">企业网址</span>
              <input
                id="manual-url-input"
                data-testid="manual-url-input"
                class="field-input"
                type="url"
                inputmode="url"
                autocomplete="url"
                autocapitalize="off"
                spellcheck="false"
                placeholder="https://bos.example.com"
                value="${escapeHtml(state.manualUrlInput)}"
                required
              >
            </label>
            <button type="submit" data-testid="bind-manual-url-btn" class="btn btn-outline">
              连接这个网址
            </button>
          </form>
        </div>
      </details>
    `;
  }

  function renderLoginScreen() {
    disposeHoldController();
    detachSheetKeyHandler();
    const ws = state.selectedWorkspace;
    const needsAccountField = Boolean(ws && !state.erpnextUser);
    const hasMultiChoices = state.resolvedWorkspaces.length > 1;
    const heroSubtitle = ws
      ? (hasMultiChoices ? `找到 ${state.resolvedWorkspaces.length} 家企业，点选要进入的工作台` : "已找到你所在的企业")
      : "输入企业账号自动连接所属工作台";

    root.innerHTML = `
      <main class="start-screen" data-testid="neutral-login-screen">
        <header class="brand-bar">
          <div class="bos-mark">${bosMarkSvg()}</div>
          <strong class="brand-name">BizHub BOS</strong>
        </header>

        <section class="hero">
          <h1 id="login-heading">${ws ? "输入密码登录" : "登录企业工作台"}</h1>
          <p>${heroSubtitle}</p>
        </section>

        ${ws ? `
          ${renderSelectedWorkspaceSectionHtml(state)}

          <form class="form-stack" id="workspace-login-form" novalidate>
            ${needsAccountField ? `
              <label class="field">
                <span class="field-label">企业账号</span>
                <input
                  id="workspace-account-input"
                  data-testid="workspace-account-input"
                  class="field-input"
                  type="text"
                  autocomplete="username"
                  autocapitalize="off"
                  spellcheck="false"
                  maxlength="128"
                  placeholder="这家企业给你的登录账号"
                  value="${escapeHtml(state.workspaceAccountInput || state.accountInput)}"
                  required
                >
              </label>
            ` : `
              <div class="field-readonly">
                <span class="field-label">企业账号</span>
                <strong>${escapeHtml(state.workspaceAccountInput || state.erpnextUser)}</strong>
              </div>
            `}
            <label class="field">
              <span class="field-label">密码</span>
              <input
                id="password-input"
                data-testid="password-input"
                class="field-input"
                type="password"
                autocomplete="current-password"
                placeholder="输入登录密码"
                required
              >
            </label>
            ${state.errorText ? `<p class="form-error" role="alert" data-testid="error-banner">${escapeHtml(state.errorText)}</p>` : ""}
            <button type="submit" data-testid="workspace-login-btn" class="btn btn-primary" ${state.working ? "disabled" : ""}>
              ${state.working ? "正在登录…" : "登录"}
            </button>
          </form>
          <button type="button" id="change-account-btn" class="btn btn-ghost">换个账号或企业</button>
        ` : `
          <form class="form-stack" id="lookup-form" novalidate>
            <label class="field">
              <span class="field-label">企业账号</span>
              <input
                id="account-input"
                data-testid="account-input"
                class="field-input"
                type="text"
                autocomplete="username"
                autocapitalize="off"
                spellcheck="false"
                enterkeyhint="next"
                maxlength="128"
                placeholder="邮箱、手机号或工号"
                value="${escapeHtml(state.accountInput)}"
                required
              >
            </label>
            ${state.errorText ? `<p class="form-error" role="alert" data-testid="error-banner">${escapeHtml(state.errorText)}</p>` : ""}
            <button
              type="submit"
              data-testid="resolve-workspace-btn"
              class="btn btn-primary"
              ${state.working ? "disabled" : ""}
            >
              ${state.working ? "正在查找企业…" : "下一步"}
            </button>
          </form>
        `}

        <div class="divider" role="separator"><span>或</span></div>

        <div class="alt-entries">
          ${renderManualSection()}
          <button
            type="button"
            id="enter-demo-btn"
            data-testid="enter-demo-btn"
            class="btn btn-outline"
          >
            先看看样板
          </button>
          <p class="alt-note">没有账号也能看：用示例商贸公司的数据体验今天、待办、问、经营。</p>
        </div>

        <footer class="start-footer">账号和密码只用于登录你所在企业的工作台</footer>
      </main>
    `;

    document.getElementById("account-input")?.addEventListener("input", (e) => {
      state.accountInput = e.target.value;
    });
    document.getElementById("lookup-form")?.addEventListener("submit", handleAccountLookup);
    document.getElementById("workspace-account-input")?.addEventListener("input", (e) => {
      state.workspaceAccountInput = e.target.value;
    });
    document.getElementById("password-input")?.addEventListener("input", (e) => {
      state.passwordInput = e.target.value;
    });
    document.getElementById("workspace-login-form")?.addEventListener("submit", handleWorkspaceLogin);
    document.getElementById("change-account-btn")?.addEventListener("click", resetWorkspaceChoice);
    for (const choiceBtn of root.querySelectorAll("[data-workspace-index]")) {
      choiceBtn.addEventListener("click", () => {
        const idx = Number(choiceBtn.getAttribute("data-workspace-index"));
        if (selectResolvedWorkspaceAt(state, idx)) {
          bridge.haptic?.("light");
          render();
          document.getElementById(state.erpnextUser ? "password-input" : "workspace-account-input")?.focus();
        }
      });
    }
    document.getElementById("manual-summary")?.addEventListener("click", (e) => {
      e.preventDefault();
      state.manualExpanded = !state.manualExpanded;
      render();
      if (state.manualExpanded) document.getElementById("manual-url-input")?.focus();
    });
    document.getElementById("toggle-qr-btn")?.addEventListener("click", () => {
      if (!state.qrInputVisible && canScanWithCamera(window)) {
        state.errorText = "";
        openQrScanner();
        return;
      }
      state.qrInputVisible = !state.qrInputVisible;
      render();
      if (state.qrInputVisible) document.getElementById("qr-payload-input")?.focus();
    });
    document.getElementById("qr-payload-input")?.addEventListener("input", (e) => {
      state.qrPayloadInput = e.target.value;
    });
    document.getElementById("confirm-qr-btn")?.addEventListener("click", handleQrBind);
    document.getElementById("qr-image-input")?.addEventListener("change", (event) => handleQrImagePick(event));
    document.getElementById("manual-url-input")?.addEventListener("input", (e) => {
      state.manualUrlInput = e.target.value;
    });
    document.getElementById("manual-url-form")?.addEventListener("submit", handleManualBind);
    document.getElementById("enter-demo-btn")?.addEventListener("click", openDemoMode);
  }

  /* ---------- Demo workspace (4 tabs) ---------- */

  function renderPageHead(title, meta) {
    return `
      <div class="page-head">
        <h1>${escapeHtml(title)}</h1>
        ${meta ? `<span>${escapeHtml(meta)}</span>` : ""}
      </div>
    `;
  }

  function renderTodoRow(todo) {
    const isDone = state.todoDoneIds.has(todo.id);
    return `
      <li>
        <button type="button" class="list-row todo-row ${isDone ? "is-done" : ""}" data-open-todo="${escapeHtml(todo.id)}" data-testid="todo-card-${escapeHtml(todo.id)}">
          <span class="row-main">
            <span class="row-kicker tone-${isDone ? "done" : escapeHtml(todo.tagTone)}">${escapeHtml(isDone ? todo.doneLabel : todo.tag)}</span>
            <strong class="row-title">${escapeHtml(todo.title)}</strong>
            <span class="row-sub">${escapeHtml(todo.party)} · ${escapeHtml(todo.when)}</span>
          </span>
          ${icon("chevron", "icon row-chevron")}
        </button>
      </li>
    `;
  }

  function renderTodayTab() {
    const pending = pendingTodoCount();
    const pendingTodos = DEMO_TODOS.filter((todo) => !state.todoDoneIds.has(todo.id));
    const sales = DEMO_METRICS[0];
    const receivable = DEMO_METRICS[3];
    return `
      ${renderPageHead("今天", formatTodayLabel())}
      <section class="summary-strip" aria-label="今日概况">
        <button type="button" class="summary-cell" data-goto-tab="todo">
          <span>要你处理</span>
          <strong class="num">${pending}<small>项</small></strong>
        </button>
        <button type="button" class="summary-cell" data-goto-tab="business">
          <span>${escapeHtml(sales.label)}</span>
          <strong class="num">${escapeHtml(sales.value)}</strong>
        </button>
        <button type="button" class="summary-cell" data-goto-tab="business">
          <span>${escapeHtml(receivable.label)}</span>
          <strong class="num">${escapeHtml(receivable.value)}</strong>
        </button>
      </section>

      <section class="list-section" aria-labelledby="today-todo-heading">
        <div class="section-head">
          <h2 id="today-todo-heading">要你处理</h2>
          ${pending > 0 ? `<button type="button" class="link-btn" data-goto-tab="todo">全部 ${pending} 项</button>` : ""}
        </div>
        ${pendingTodos.length > 0 ? `
          <ul class="list">${pendingTodos.slice(0, 2).map(renderTodoRow).join("")}</ul>
        ` : `<p class="empty-note">都处理完了</p>`}
      </section>

      <section class="list-section" aria-labelledby="today-activity-heading">
        <div class="section-head">
          <h2 id="today-activity-heading">今日动态</h2>
        </div>
        <ul class="list">
          ${DEMO_ACTIVITY.map((entry) => `
            <li class="list-row static-row">
              <span class="activity-time num">${escapeHtml(entry.time)}</span>
              <span class="activity-text">${escapeHtml(entry.text)}</span>
            </li>
          `).join("")}
        </ul>
      </section>
    `;
  }

  function renderTodoTab() {
    const pending = pendingTodoCount();
    const pendingTodos = DEMO_TODOS.filter((todo) => !state.todoDoneIds.has(todo.id));
    const doneTodos = DEMO_TODOS.filter((todo) => state.todoDoneIds.has(todo.id));
    return `
      ${renderPageHead("待办", pending > 0 ? `还有 ${pending} 项` : "都处理完了")}
      <section class="list-section">
        ${pendingTodos.length > 0 ? `<ul class="list">${pendingTodos.map(renderTodoRow).join("")}</ul>` : `<p class="empty-note">没有要你处理的事</p>`}
      </section>
      ${doneTodos.length > 0 ? `
        <section class="list-section" aria-labelledby="todo-done-heading">
          <div class="section-head"><h2 id="todo-done-heading">今天已处理</h2></div>
          <ul class="list">${doneTodos.map(renderTodoRow).join("")}</ul>
        </section>
      ` : ""}
    `;
  }

  function renderAskConversation() {
    if (state.askHistory.length === 0) {
      return `
        <section class="list-section ask-suggest" aria-labelledby="ask-suggest-heading">
          <div class="section-head"><h2 id="ask-suggest-heading">可以这样问</h2></div>
          <ul class="list">
            ${DEMO_ASK_SUGGESTIONS.map((item) => `
              <li>
                <button type="button" class="list-row suggest-row" data-ask-id="${escapeHtml(item.id)}">
                  <span class="row-title">${escapeHtml(item.question)}</span>
                  ${icon("chevron", "icon row-chevron")}
                </button>
              </li>
            `).join("")}
          </ul>
        </section>
      `;
    }
    return `
      <section class="chat" aria-live="polite">
        ${state.askHistory.map((entry) => `
          <div class="chat-q"><span>${escapeHtml(entry.question)}</span></div>
          <div class="chat-a"><p>${escapeHtml(entry.answer)}</p></div>
        `).join("")}
      </section>
      <div class="chip-row" aria-label="接着问">
        ${DEMO_ASK_SUGGESTIONS.map((item) => `
          <button type="button" class="chip" data-ask-id="${escapeHtml(item.id)}">${escapeHtml(item.question)}</button>
        `).join("")}
      </div>
    `;
  }

  function renderAskTab() {
    return `
      ${renderPageHead("问", "按住说话，查经营数据或批复待办")}
      <div id="ask-conversation">${renderAskConversation()}</div>
    `;
  }

  function renderVoiceDock() {
    const heights = voiceWaveHeights();
    return `
      <div class="voice-overlay ${state.voiceRecording ? "show" : ""}" id="voice-overlay" aria-hidden="${state.voiceRecording ? "false" : "true"}" role="status">
        <div class="voice-overlay-card">
          <div class="voice-wave" aria-hidden="true">
            ${heights.map((h) => `<i style="height:${h}%"></i>`).join("")}
          </div>
          <strong class="voice-overlay-title">正在听…</strong>
          <span class="voice-overlay-hint">松开发送 · 上滑取消</span>
          <span class="voice-cancel-cue" aria-hidden="true">${icon("arrowUp", "icon icon-xs")}</span>
        </div>
      </div>
      <section class="voice-dock" data-testid="voice-assistant-card" aria-label="按住说话">
        <p class="voice-notice" data-testid="voice-notice">${escapeHtml(state.voiceNotice)}</p>
        <span class="voice-status" id="voice-live-stats">${escapeHtml(voiceStatusText())}</span>
        <button
          type="button"
          id="voice-hold-btn"
          data-testid="voice-hold-btn"
          class="voice-hold-btn ${state.voiceRecording ? "recording" : ""}"
          aria-label="按住说话，查经营数据或批复待办"
        >
          ${icon("mic", "icon")}
          <span class="voice-hold-label">${state.voiceRecording ? "松开 发送" : "按住 说话"}</span>
        </button>
      </section>
    `;
  }

  function renderBusinessTab() {
    const items = DEMO_LEDGER_ITEMS.filter(
      (item) => state.ledgerFilter === "all" || item.kind === state.ledgerFilter,
    );
    const filters = [
      ["all", "全部"],
      ["sales", "销售"],
      ["procurement", "采购"],
    ];
    return `
      ${renderPageHead("经营", "本月")}
      <section class="metric-grid" aria-label="本月经营">
        ${DEMO_METRICS.map((m) => `
          <div class="metric-cell">
            <span>${escapeHtml(m.label)}</span>
            <strong class="num">${escapeHtml(m.value)}</strong>
            <small>${escapeHtml(m.trend)}</small>
          </div>
        `).join("")}
      </section>

      <section class="list-section" aria-labelledby="ledger-heading">
        <div class="section-head">
          <h2 id="ledger-heading">最近单据</h2>
          <div class="segmented" role="group" aria-label="单据类型">
            ${filters.map(([key, label]) => `
              <button type="button" class="seg-btn ${state.ledgerFilter === key ? "active" : ""}" data-filter="${key}" aria-pressed="${state.ledgerFilter === key ? "true" : "false"}">${label}</button>
            `).join("")}
          </div>
        </div>
        <ul class="list">
          ${items.map((item) => `
            <li class="list-row ledger-row">
              <span class="row-main">
                <strong class="row-title">${escapeHtml(item.party)}</strong>
                <span class="row-sub">${escapeHtml(item.itemSummary)}</span>
                <span class="row-meta">${escapeHtml(item.kindLabel)} · ${escapeHtml(item.date)} · ${escapeHtml(item.id)}</span>
              </span>
              <span class="row-side">
                <strong class="num">${escapeHtml(item.amount)}</strong>
                <span>${escapeHtml(item.status)}</span>
              </span>
            </li>
          `).join("")}
        </ul>
      </section>

      <section class="list-section" aria-labelledby="stock-heading">
        <div class="section-head"><h2 id="stock-heading">重点库存</h2></div>
        <ul class="list">
          ${DEMO_STOCK_BARS.map((bar) => `
            <li class="list-row stock-row">
              <span class="stock-line">
                <span class="row-title">${escapeHtml(bar.name)}<small> · ${escapeHtml(bar.location)}</small></span>
                <strong class="num">${escapeHtml(bar.qty)}</strong>
              </span>
              <span class="stock-track" aria-hidden="true"><i style="width:${Number(bar.percent)}%"></i></span>
            </li>
          `).join("")}
        </ul>
      </section>
    `;
  }

  function renderTodoSheet() {
    const todo = DEMO_TODOS.find((t) => t.id === state.sheetTodoId);
    if (!todo) return "";
    const isDone = state.todoDoneIds.has(todo.id);
    return `
      <div class="sheet-scrim" id="sheet-scrim" data-testid="todo-sheet-scrim"></div>
      <section class="sheet" role="dialog" aria-modal="true" aria-labelledby="sheet-title" data-testid="todo-sheet">
        <span class="sheet-grabber" aria-hidden="true"></span>
        <span class="row-kicker tone-${isDone ? "done" : escapeHtml(todo.tagTone)}">${escapeHtml(isDone ? todo.doneLabel : todo.tag)}</span>
        <h2 id="sheet-title">${escapeHtml(todo.title)}</h2>
        <p class="sheet-party">${escapeHtml(todo.party)} · ${escapeHtml(todo.when)}</p>
        <p class="sheet-detail">${escapeHtml(todo.detail)}</p>
        <dl class="fact-list">
          ${todo.facts.map((fact) => `
            <div class="fact-row"><dt>${escapeHtml(fact.label)}</dt><dd class="num">${escapeHtml(fact.value)}</dd></div>
          `).join("")}
        </dl>
        <p class="sheet-doc">${escapeHtml(todo.docLabel)}</p>
        <div class="sheet-actions">
          <button
            type="button"
            class="btn ${isDone ? "btn-outline" : "btn-primary"} todo-action-btn"
            data-todo-id="${escapeHtml(todo.id)}"
            id="sheet-primary-btn"
          >
            ${escapeHtml(isDone ? "撤销处理" : todo.actionLabel)}
          </button>
          <button type="button" class="btn btn-ghost" id="sheet-close-btn">稍后再说</button>
        </div>
      </section>
    `;
  }

  function renderDemoTabContent() {
    if (state.activeTab === "todo") return renderTodoTab();
    if (state.activeTab === "ask") return renderAskTab();
    if (state.activeTab === "business") return renderBusinessTab();
    return renderTodayTab();
  }

  function renderTabBar() {
    const tabs = [
      ["today", "今天"],
      ["todo", "待办"],
      ["ask", "问"],
      ["business", "经营"],
    ];
    const pending = pendingTodoCount();
    return `
      <nav class="tab-bar" data-testid="demo-tab-bar" aria-label="主导航">
        ${tabs.map(([key, label]) => `
          <button
            type="button"
            class="tab-btn ${state.activeTab === key ? "active" : ""}"
            data-tab="${key}"
            ${state.activeTab === key ? 'aria-current="page"' : ""}
          >
            <span class="tab-pill">
              ${icon(key, "icon tab-icon")}
              ${key === "todo" && pending > 0 ? `<i class="tab-badge num" aria-label="${pending} 项待办">${pending}</i>` : ""}
            </span>
            <span class="tab-label">${label}</span>
          </button>
        `).join("")}
      </nav>
    `;
  }

  function bindAskSuggestionButtons() {
    for (const btn of root.querySelectorAll("[data-ask-id]")) {
      btn.addEventListener("click", () => {
        const item = DEMO_ASK_SUGGESTIONS.find((s) => s.id === btn.getAttribute("data-ask-id"));
        if (!item) return;
        const answer = item.id === "todo" ? sampleTodoAnswer() : item.answer;
        appendAskAnswer(item.question, answer);
        bridge.haptic?.("light");
        renderAskConversationOnly();
      });
    }
  }

  function renderAskConversationOnly() {
    const holder = document.getElementById("ask-conversation");
    if (!holder) return;
    holder.innerHTML = renderAskConversation();
    bindAskSuggestionButtons();
    const last = holder.querySelector(".chat-a:last-of-type");
    last?.scrollIntoView?.({ block: "nearest" });
  }

  function openTodoSheet(id) {
    state.sheetTodoId = id;
    bridge.haptic?.("light");
    render();
    document.getElementById("sheet-primary-btn")?.focus();
  }

  function closeTodoSheet() {
    const lastId = state.sheetTodoId;
    state.sheetTodoId = null;
    render();
    if (lastId) root.querySelector(`[data-open-todo="${CSS.escape(lastId)}"]`)?.focus();
  }

  function renderDemoScreen() {
    disposeHoldController();
    detachSheetKeyHandler();
    const sheetOpen = Boolean(state.sheetTodoId);
    root.innerHTML = `
      <div class="workspace-screen tab-${state.activeTab}" data-testid="demo-workspace-screen" data-active-tab="${state.activeTab}">
        <header class="ws-header">
          <div class="ws-header-left">
            <strong>${escapeHtml(DEMO_WORKSPACE_META.companyName)}</strong>
            <span><i class="sample-dot" aria-hidden="true"></i>${escapeHtml(DEMO_WORKSPACE_META.subtitle)}</span>
          </div>
          <button type="button" id="banner-exit-demo" data-testid="exit-demo-btn" class="btn-ghost-sm">退出样板</button>
        </header>

        <main class="ws-main" ${sheetOpen ? 'aria-hidden="true"' : ""}>
          ${renderDemoTabContent()}
        </main>

        ${state.activeTab === "ask" ? renderVoiceDock() : ""}
        ${renderTabBar()}
        ${renderTodoSheet()}
      </div>
    `;

    document.getElementById("banner-exit-demo")?.addEventListener("click", exitDemoMode);

    const holdBtn = document.getElementById("voice-hold-btn");
    if (holdBtn) {
      activeHoldController = bindHoldToTalkButton(holdBtn, {
        win: window,
        doc: document,
        onPressStart: (event, isHolding) => {
          void startVoiceHold(event, isHolding);
        },
        onPressMove: handleVoiceMove,
        onPressEnd: () => {
          void stopVoiceHold();
        },
      });
      holdBtn.addEventListener("contextmenu", (e) => e.preventDefault());
    }

    bindAskSuggestionButtons();

    for (const row of root.querySelectorAll("[data-open-todo]")) {
      row.addEventListener("click", () => {
        const id = row.getAttribute("data-open-todo");
        if (id) openTodoSheet(id);
      });
    }

    for (const btn of root.querySelectorAll(".todo-action-btn")) {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-todo-id");
        if (!id) return;
        if (state.todoDoneIds.has(id)) state.todoDoneIds.delete(id);
        else state.todoDoneIds.add(id);
        bridge.haptic?.("light");
        closeTodoSheet();
      });
    }

    document.getElementById("sheet-close-btn")?.addEventListener("click", closeTodoSheet);
    document.getElementById("sheet-scrim")?.addEventListener("click", closeTodoSheet);
    if (sheetOpen) {
      sheetKeyHandler = (event) => {
        if (event.key === "Escape") closeTodoSheet();
      };
      document.addEventListener("keydown", sheetKeyHandler);
    }

    for (const chip of root.querySelectorAll("[data-filter]")) {
      chip.addEventListener("click", () => {
        state.ledgerFilter = chip.getAttribute("data-filter") || "all";
        bridge.haptic?.("light");
        render();
      });
    }

    const switchTab = (nextTab) => {
      if (!nextTab || nextTab === state.activeTab || !DEMO_TABS.includes(nextTab)) return;
      if (state.activeTab === "ask") {
        releaseDemoVoiceHardware();
      }
      state.activeTab = nextTab;
      state.sheetTodoId = null;
      setDemoHash(nextTab);
      window.scrollTo(0, 0);
      bridge.haptic?.("light");
      render();
    };

    for (const tabBtn of root.querySelectorAll("[data-tab]")) {
      tabBtn.addEventListener("click", () => switchTab(tabBtn.getAttribute("data-tab")));
    }
    for (const gotoBtn of root.querySelectorAll("[data-goto-tab]")) {
      gotoBtn.addEventListener("click", () => switchTab(gotoBtn.getAttribute("data-goto-tab")));
    }
  }

  /* ---------- Offline / connected status screens ---------- */

  function workspaceHostLabel(origin) {
    try {
      return origin ? new URL(origin).hostname : "";
    } catch {
      return "";
    }
  }

  function renderOfflineFallbackScreen() {
    disposeHoldController();
    detachSheetKeyHandler();
    const origin = bridge.getWorkspaceOrigin?.() || state.selectedWorkspace?.origin || "";
    const hostLabel = workspaceHostLabel(origin);
    root.innerHTML = `
      <main class="start-screen status-screen" data-testid="offline-fallback-screen">
        <header class="brand-bar">
          <div class="bos-mark">${bosMarkSvg()}</div>
          <strong class="brand-name">BizHub BOS</strong>
        </header>

        <section class="status-hero">
          <span class="status-icon">${icon("cloudOff", "icon")}</span>
          <h1>暂时连不上企业服务器</h1>
          <p>请检查手机网络后重新连接。登录状态还保存在本机，连上后直接进入工作台。</p>
          ${hostLabel ? `<p class="status-host">${escapeHtml(hostLabel)}</p>` : ""}
        </section>

        <div class="status-actions">
          <button type="button" id="retry-workspace-btn" data-testid="retry-workspace-btn" class="btn btn-primary" ${state.reconnecting ? "disabled" : ""}>
            ${state.reconnecting ? "正在连接…" : "重新连接"}
          </button>
          <div class="ghost-pair">
            <button type="button" id="offline-demo-btn" class="btn btn-ghost">先看样板</button>
            <span class="ghost-sep" aria-hidden="true"></span>
            <button type="button" id="offline-switch-btn" data-testid="switch-workspace-btn" class="btn btn-ghost">切换其他企业</button>
          </div>
        </div>
      </main>
    `;

    document.getElementById("retry-workspace-btn")?.addEventListener("click", async () => {
      if (state.reconnecting) return;
      bridge.haptic?.("light");
      state.reconnecting = true;
      render();
      try {
        await bridge.reconnectWorkspace?.();
      } finally {
        setTimeout(() => {
          state.reconnecting = false;
          if (state.mode === "offline") render();
        }, 1500);
      }
    });
    document.getElementById("offline-demo-btn")?.addEventListener("click", openDemoMode);
    document.getElementById("offline-switch-btn")?.addEventListener("click", () => {
      void bridge.switchWorkspace?.();
    });
  }

  function renderConnectedScreen() {
    disposeHoldController();
    detachSheetKeyHandler();
    const origin = bridge.getWorkspaceOrigin?.() || state.selectedWorkspace?.origin || "";
    const title = state.selectedWorkspace?.displayName || workspaceHostLabel(origin) || "企业工作台";
    root.innerHTML = `
      <main class="start-screen status-screen" data-testid="connected-workspace-screen">
        <header class="brand-bar">
          <div class="bos-mark">${bosMarkSvg()}</div>
          <strong class="brand-name">BizHub BOS</strong>
        </header>

        <section class="status-hero">
          <span class="status-icon is-ok">${icon("check", "icon")}</span>
          <h1>${escapeHtml(title)}</h1>
          <p>已登录，可以进入工作台。</p>
          ${origin ? `<p class="status-host">${escapeHtml(workspaceHostLabel(origin))}</p>` : ""}
        </section>

        <div class="status-actions">
          <button type="button" id="open-workspace-now-btn" class="btn btn-primary">进入工作台</button>
          <button type="button" id="switch-workspace-btn" data-testid="switch-workspace-btn" class="btn btn-ghost">切换其他企业</button>
        </div>
      </main>
    `;

    document.getElementById("open-workspace-now-btn")?.addEventListener("click", () => {
      void bridge.reconnectWorkspace?.();
    });
    document.getElementById("switch-workspace-btn")?.addEventListener("click", () => {
      void bridge.switchWorkspace?.();
    });
  }

  function render() {
    if (state.mode === "demo") {
      renderDemoScreen();
    } else if (state.mode === "offline") {
      renderOfflineFallbackScreen();
    } else if (state.mode === "connected") {
      renderConnectedScreen();
    } else {
      renderLoginScreen();
    }
  }

  render();
}

if (typeof document !== "undefined" && document.getElementById("app")) {
  void main();
}
