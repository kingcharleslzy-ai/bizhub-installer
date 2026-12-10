import * as ed25519 from "./vendor/noble-ed25519.js";
import { installBizHubNativeBridge } from "./native-bridge.js";
import { canScanWithCamera, decodeQrFromImageFile, startQrCamera } from "./qr-camera.js";
import {
  hashAccountId,
  normalizeWorkspaceOrigin,
  parseWorkspaceQrPayload,
  resolveAccountWorkspaces,
} from "./workspace-discovery.js";
import { buildWorkspaceMobileUrl, friendlyError } from "./workspace-session.js";

const APP_VERSION = "0.1.0";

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
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  qr: '<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h2v2h-2zM18 18h2v2h-2zM14 18h2M18 14h2"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  cloudOff: '<path d="M3 3l18 18M8.5 6.4A6 6 0 0 1 17.7 10H18a4 4 0 0 1 2.4 7.2M16 18H7a5 5 0 0 1-1.7-9.7"/>',
};

function icon(name, className = "icon") {
  return `<svg class="${className}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name] || ""}</svg>`;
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

export function applyResolvedWorkspaces(state, lookupResult) {
  state.resolvedWorkspaces = Array.isArray(lookupResult?.workspaces) ? lookupResult.workspaces : [];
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
  state.selectedWorkspace = toWorkspaceOption(state.resolvedWorkspaces[idx]);
  state.errorText = "";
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
    mode: "login", // 'login' | 'offline' | 'connected'
    accountInput: "",
    accountSha256Preview: "",
    manualUrlInput: "",
    qrInputVisible: false,
    qrPayloadInput: "",
    manualExpanded: false,
    working: false,
    reconnecting: false,
    errorText: "",
    resolvedWorkspaces: [],
    selectedWorkspace: null,
  };

  const bridge = installBizHubNativeBridge(window, {
    appVersion: APP_VERSION,
    onWorkspaceSwitched: () => {
      state.mode = "login";
      state.resolvedWorkspaces = [];
      state.selectedWorkspace = null;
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
  if (existingOrigin) {
    if (window.location.search.includes("offline=1")) {
      state.mode = "offline";
    } else if (!window.location.search.includes("stay_shell=1")) {
      window.location.replace(buildWorkspaceMobileUrl(existingOrigin));
      return;
    } else {
      state.mode = "connected";
    }
  }

  async function enterWorkspace(origin) {
    const cleanOrigin = normalizeWorkspaceOrigin(origin);
    state.working = true;
    state.errorText = "";
    render();
    try {
      await bridge.setWorkspaceOrigin(cleanOrigin);
      bridge.haptic?.("light");
      if (!window.location.search.includes("stay_shell=1")) {
        window.location.assign(buildWorkspaceMobileUrl(cleanOrigin));
        return;
      }
      state.mode = "connected";
    } catch (err) {
      state.errorText = friendlyError(err?.code || err?.message);
      bridge.haptic?.("warning");
    } finally {
      state.working = false;
      render();
    }
  }

  async function handleAccountLookup(event) {
    event?.preventDefault?.();
    if (state.working) return;
    state.errorText = "";
    state.working = true;
    render();
    let singleOrigin = "";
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
        const selected = applyResolvedWorkspaces(state, res);
        if (state.resolvedWorkspaces.length === 1 && selected?.origin) {
          singleOrigin = selected.origin;
        } else {
          bridge.haptic?.("light");
        }
      }
    } catch (err) {
      state.errorText = friendlyError(err?.message || "lookup_failed");
      bridge.haptic?.("warning");
    } finally {
      state.working = false;
      if (!singleOrigin) {
        render();
      }
    }
    if (singleOrigin) {
      await enterWorkspace(singleOrigin);
    }
  }

  async function handleEnterSelectedWorkspace(event) {
    event?.preventDefault?.();
    if (!state.selectedWorkspace?.origin || state.working) return;
    await enterWorkspace(state.selectedWorkspace.origin);
  }

  function resetWorkspaceChoice() {
    state.resolvedWorkspaces = [];
    state.selectedWorkspace = null;
    state.errorText = "";
    render();
    document.getElementById("account-input")?.focus();
  }

  async function handleManualBind(event) {
    event?.preventDefault?.();
    if (state.working) return;
    state.errorText = "";
    let origin;
    try {
      origin = normalizeWorkspaceOrigin(state.manualUrlInput);
    } catch (err) {
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
      return;
    }
    state.manualExpanded = false;
    await enterWorkspace(origin);
  }

  async function handleQrBind() {
    if (state.working) return;
    state.errorText = "";
    let parsed;
    try {
      parsed = await parseWorkspaceQrPayload(state.qrPayloadInput, {
        trustStore,
        shellVersion: APP_VERSION,
        fallbackVerify: nobleVerifyFallback,
      });
    } catch (err) {
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
      return;
    }
    if (parsed.kind === "device-login") {
      // 已登录手机出示的一次性登录码：先同步绑定这家企业，再在 App 里打开扫码登录确认页。
      state.working = true;
      render();
      try {
        await bridge.setWorkspaceOrigin(parsed.origin);
        bridge.haptic?.("light");
        window.location.assign(parsed.loginUrl);
      } catch (err) {
        state.working = false;
        state.errorText = friendlyError(err?.code || err?.message);
        bridge.haptic?.("warning");
        render();
      }
      return;
    }
    await enterWorkspace(parsed.origin);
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
              前往这个网址
            </button>
          </form>
        </div>
      </details>
    `;
  }

  function renderLoginScreen() {
    const hasMultiChoices = state.resolvedWorkspaces.length > 1 && Boolean(state.selectedWorkspace);
    const heroSubtitle = hasMultiChoices
      ? `找到 ${state.resolvedWorkspaces.length} 家企业，选好后直接前往该企业登录页`
      : "找到企业后直接前往该企业登录页";

    root.innerHTML = `
      <main class="start-screen" data-testid="neutral-login-screen">
        <header class="brand-bar">
          <div class="bos-mark">${bosMarkSvg()}</div>
          <strong class="brand-name">BizHub BOS</strong>
        </header>

        <section class="hero">
          <h1 id="login-heading">${hasMultiChoices ? "选择要进入的企业" : "登录企业工作台"}</h1>
          <p>${heroSubtitle}</p>
        </section>

        ${hasMultiChoices ? `
          ${renderSelectedWorkspaceSectionHtml(state)}

          <form class="form-stack" id="workspace-enter-form" novalidate>
            ${state.errorText ? `<p class="form-error" role="alert" data-testid="error-banner">${escapeHtml(state.errorText)}</p>` : ""}
            <button type="submit" data-testid="enter-workspace-btn" class="btn btn-primary" ${state.working ? "disabled" : ""}>
              ${state.working ? "正在前往…" : "前往企业登录页"}
            </button>
          </form>
          <button type="button" id="change-account-btn" class="btn btn-ghost">换个账号</button>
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
        </div>

        <footer class="start-footer">仅保存企业网址，账号和密码在企业自己的页面输入</footer>
      </main>
    `;

    document.getElementById("account-input")?.addEventListener("input", (e) => {
      state.accountInput = e.target.value;
    });
    document.getElementById("lookup-form")?.addEventListener("submit", handleAccountLookup);
    document.getElementById("workspace-enter-form")?.addEventListener("submit", handleEnterSelectedWorkspace);
    document.getElementById("change-account-btn")?.addEventListener("click", resetWorkspaceChoice);
    for (const choiceBtn of root.querySelectorAll("[data-workspace-index]")) {
      choiceBtn.addEventListener("click", () => {
        const idx = Number(choiceBtn.getAttribute("data-workspace-index"));
        if (selectResolvedWorkspaceAt(state, idx)) {
          bridge.haptic?.("light");
          render();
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
          <button type="button" id="offline-switch-btn" data-testid="switch-workspace-btn" class="btn btn-ghost">切换其他企业</button>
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
    document.getElementById("offline-switch-btn")?.addEventListener("click", () => {
      void bridge.switchWorkspace?.();
    });
  }

  function renderConnectedScreen() {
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
          <p>已绑定企业，可以进入工作台。</p>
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
    if (state.mode === "offline") {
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
