import * as ed25519 from "./vendor/noble-ed25519.js";
import { installBizHubNativeBridge } from "./native-bridge.js";
import {
  hashAccountId,
  normalizeWorkspaceOrigin,
  parseWorkspaceQrPayload,
  resolveAccountWorkspaces,
  signerFingerprint,
} from "./workspace-discovery.js";
import {
  DEMO_LEDGER_ITEMS,
  DEMO_METRICS,
  DEMO_STOCK_BARS,
  DEMO_TODOS,
  DEMO_WORKSPACE_META,
} from "./demo-data.js";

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

const ERROR_MESSAGES = {
  desktop_account_id_invalid: "账号格式无效，请输入有效的企业账号、邮箱或手机号。",
  desktop_account_directory_timeout: "寻址目录响应超时，请检查网络或手动填写企业服务器网址。",
  desktop_account_directory_unreachable: "暂时无法连接寻址目录，可展开下方扫码或手填服务器网址。",
  desktop_account_not_found: "未在目录中找到该账号对应的企业工作区，请核对账号或手动绑定服务器网址。",
  mobile_workspace_url_invalid: "请输入完整的 https:// 企业服务器网址（不含账号密码或查询参数）。",
  mobile_qr_payload_empty: "请先输入或扫描企业工作区二维码内容。",
  mobile_qr_payload_invalid: "二维码内容格式无效。",
  profile_signature_mismatch: "企业工作区签名校验未通过，已阻断连接。",
  profile_expired: "该企业工作区签名信封已过期，请刷新后重试。",
  voice_permission_denied: "麦克风权限未开启，请在系统设置中允许访问麦克风。",
};

function friendlyError(code) {
  const key = String(code || "");
  if (ERROR_MESSAGES[key]) return ERROR_MESSAGES[key];
  if (key.startsWith("desktop_account_directory_http_")) {
    return "账号寻址服务暂时繁忙，请稍后重试。";
  }
  return key ? "操作未能完成，请核对输入或网络后重试。" : "";
}

async function hasBundledGenericFrontend() {
  try {
    const res = await fetch("./app/index.html", { method: "HEAD" });
    return res.ok;
  } catch {
    return false;
  }
}

async function main() {
  const root = document.getElementById("app");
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

  let keyShortFp = "";
  try {
    if (trustStore.keys?.[0]?.key_id) {
      const fullFp = await signerFingerprint(trustStore, trustStore.keys[0].key_id);
      keyShortFp = `${trustStore.keys[0].key_id} (${fullFp.slice(0, 12)}…)`;
    }
  } catch {
    keyShortFp = "未加载";
  }

  const state = {
    mode: "login", // 'login' | 'demo' | 'connected'
    activeTab: "today", // 'today' | 'ledger' | 'metrics' | 'profile'
    ledgerFilter: "all",
    accountInput: "",
    accountSha256Preview: "",
    passwordInput: "",
    manualUrlInput: "",
    qrInputVisible: false,
    qrPayloadInput: "",
    manualExpanded: false,
    working: false,
    errorText: "",
    resolvedWorkspaces: [],
    selectedWorkspace: null,
    erpnextUser: null,
    todoDoneIds: new Set(),
    voiceWarmed: false,
    voiceRecording: false,
    voiceRms: 0,
    voiceChunkCount: 0,
    voiceByteCount: 0,
    voiceNotice: "16kHz 单声道 150ms 环形预录缓冲待命，按住即可开口，不吞首字。",
  };

  const bridge = installBizHubNativeBridge(window, {
    appVersion: APP_VERSION,
    onWorkspaceSwitched: () => {
      state.mode = "login";
      state.resolvedWorkspaces = [];
      state.selectedWorkspace = null;
      state.passwordInput = "";
      state.errorText = "";
      render();
    },
  });

  if (bridge.getWorkspaceOrigin?.()) {
    const hasApp = await hasBundledGenericFrontend();
    if (hasApp && !window.location.search.includes("stay_shell=1")) {
      window.location.replace("./app/index.html#/mobile/today");
      return;
    }
    state.mode = "connected";
  } else if (window.location.hash === "#/demo/today") {
    state.mode = "demo";
  }

  async function enterBoundWorkspace(origin, displayName = "") {
    await bridge.setWorkspaceOrigin(origin);
    bridge.haptic?.("light");
    const hasApp = await hasBundledGenericFrontend();
    if (hasApp && !window.location.search.includes("stay_shell=1")) {
      window.location.assign("./app/index.html#/mobile/today");
      return;
    }
    state.selectedWorkspace = {
      origin,
      displayName: displayName || new URL(origin).hostname,
    };
    state.mode = "connected";
    render();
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
      });
      if (res.status === "not_found" || res.workspaces.length === 0) {
        state.errorText = friendlyError("desktop_account_not_found");
        bridge.haptic?.("warning");
      } else {
        state.resolvedWorkspaces = res.workspaces;
        state.erpnextUser = res.erpnextUser || res.accountId;
        state.selectedWorkspace = {
          origin: res.workspaces[0].summary.applicationOrigin,
          displayName: res.workspaces[0].summary.displayName,
          connectionId: res.workspaces[0].summary.connectionId,
          signerFingerprint: res.workspaces[0].summary.signerFingerprint,
        };
        bridge.haptic?.("light");
      }
    } catch (err) {
      state.errorText = friendlyError(err?.message || "lookup_failed");
      bridge.haptic?.("warning");
    } finally {
      state.working = false;
      render();
    }
  }

  async function handleWorkspaceLogin(event) {
    event?.preventDefault?.();
    if (!state.selectedWorkspace || state.working) return;
    state.working = true;
    state.errorText = "";
    render();
    try {
      const origin = state.selectedWorkspace.origin;
      if (state.passwordInput.trim()) {
        try {
          const loginRes = await fetch(`${origin}/api/method/login`, {
            method: "POST",
            credentials: "include",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
            },
            body: JSON.stringify({
              usr: state.erpnextUser || state.accountInput.trim(),
              pwd: state.passwordInput,
            }),
          });
          if (loginRes.status === 401 || loginRes.status === 403) {
            state.errorText = "企业账号或密码不正确，请核对后重试。";
            bridge.haptic?.("warning");
            state.working = false;
            render();
            return;
          }
        } catch {
          // Network/CORS handled inside workspace app via CapacitorHttp once origin is bound
        }
      }
      state.passwordInput = "";
      await enterBoundWorkspace(origin, state.selectedWorkspace.displayName);
    } finally {
      state.working = false;
      render();
    }
  }

  async function handleManualBind(event) {
    event?.preventDefault?.();
    state.errorText = "";
    try {
      const origin = normalizeWorkspaceOrigin(state.manualUrlInput);
      await enterBoundWorkspace(origin, new URL(origin).hostname);
    } catch (err) {
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
    }
  }

  async function handleQrBind() {
    state.errorText = "";
    try {
      const parsed = await parseWorkspaceQrPayload(state.qrPayloadInput, {
        trustStore,
        shellVersion: APP_VERSION,
        fallbackVerify: nobleVerifyFallback,
      });
      await enterBoundWorkspace(parsed.origin, parsed.displayName);
    } catch (err) {
      state.errorText = friendlyError(err?.message);
      bridge.haptic?.("warning");
      render();
    }
  }

  async function openDemoMode() {
    state.errorText = "";
    state.mode = "demo";
    state.activeTab = "today";
    window.history.replaceState(null, "", "#/demo/today");
    window.scrollTo(0, 0);
    bridge.haptic?.("light");
    render();
    try {
      const warm = await bridge.voice?.warmup?.();
      state.voiceWarmed = Boolean(warm?.ok);
      render();
    } catch {}
  }

  function exitDemoMode() {
    void bridge.voice?.release?.();
    state.voiceWarmed = false;
    state.voiceRecording = false;
    state.mode = "login";
    window.history.replaceState(null, "", "#/");
    window.scrollTo(0, 0);
    render();
  }

  async function startVoiceHold(event) {
    event?.preventDefault?.();
    if (state.voiceRecording) return;
    try {
      state.voiceChunkCount = 0;
      state.voiceByteCount = 0;
      state.voiceRms = 18;
      state.voiceRecording = true;
      state.voiceNotice = "正在以 16kHz S16LE 直采（已吐出 150ms 环形预录缓冲首帧）…";
      render();
      await bridge.voice.start(
        (chunk) => {
          state.voiceChunkCount += 1;
          state.voiceByteCount += chunk.byteLength;
          renderVoiceStatusOnly();
        },
        (rms) => {
          state.voiceRms = rms;
          renderVoiceStatusOnly();
        },
      );
    } catch (err) {
      state.voiceRecording = false;
      state.voiceNotice = friendlyError(err?.message || "voice_permission_denied");
      render();
    }
  }

  async function stopVoiceHold(event) {
    event?.preventDefault?.();
    if (!state.voiceRecording) return;
    state.voiceRecording = false;
    try {
      await bridge.voice.stop();
    } catch {}
    state.voiceRms = 0;
    state.voiceNotice = `已完成采集（共 ${state.voiceChunkCount} 帧 / ${state.voiceByteCount} 字节 16kHz PCM）：样板查询「本月销售签约 ¥186,400，待确认待办 ${DEMO_TODOS.length - state.todoDoneIds.size} 项」。`;
    render();
  }

  function renderVoiceStatusOnly() {
    const fill = document.getElementById("voice-meter-fill");
    const stats = document.getElementById("voice-live-stats");
    if (fill) fill.style.width = `${Math.max(6, state.voiceRms)}%`;
    if (stats) stats.textContent = `${state.voiceChunkCount} 帧 · ${state.voiceByteCount} B`;
  }

  function renderLoginScreen() {
    const ws = state.selectedWorkspace;
    root.innerHTML = `
      <main class="start-screen" data-testid="neutral-login-screen">
        <header class="brand-bar">
          <div class="brand-identity">
            <div class="bos-mark">${bosMarkSvg()}</div>
            <div class="brand-titles">
              <strong>BizHub BOS</strong>
              <span>通用企业手机工作台</span>
            </div>
          </div>
          <span class="neutral-pill">通用内测版 v${escapeHtml(bridge.appVersion || APP_VERSION)}</span>
        </header>

        <section class="shell-card" aria-labelledby="login-heading">
          <div class="card-header">
            <h1 id="login-heading">连接你的企业工作区</h1>
            <p>输入企业账号、邮箱或手机号，经中立目录与 Ed25519 数字签名自动识别所属服务器。</p>
          </div>

          <form class="field-group" id="lookup-form">
            <label class="field-label">
              <span>企业账号 / 邮箱 / 手机号</span>
              <input
                id="account-input"
                data-testid="account-input"
                class="field-input"
                type="text"
                autocomplete="username"
                maxlength="128"
                placeholder="例如：account@company.example"
                value="${escapeHtml(state.accountInput)}"
                required
              >
            </label>
            <button
              type="submit"
              data-testid="resolve-workspace-btn"
              class="btn btn-primary"
              ${state.working ? "disabled" : ""}
            >
              ${state.working ? "正在验签识别…" : "识别企业工作区"}
            </button>
          </form>

          ${ws ? `
            <div class="verified-box" data-testid="verified-workspace-box">
              <div class="verified-box-head">
                <strong>${escapeHtml(ws.displayName)}</strong>
                <span class="neutral-pill">Ed25519 已验签</span>
              </div>
              <p class="verified-origin">${escapeHtml(ws.origin)}</p>
              <form class="field-group" id="workspace-login-form" style="margin-top:8px;">
                <label class="field-label">
                  <span>登录密码</span>
                  <input
                    id="password-input"
                    data-testid="password-input"
                    class="field-input"
                    type="password"
                    autocomplete="current-password"
                    placeholder="输入该企业工作台密码"
                  >
                </label>
                <button type="submit" class="btn btn-primary" ${state.working ? "disabled" : ""}>
                  登录并进入工作台
                </button>
              </form>
            </div>
          ` : ""}

          <p class="security-hint">
            <i class="dot-green" aria-hidden="true"></i>
            <span>公钥锚点：${escapeHtml(keyShortFp)}</span>
          </p>
        </section>

        <details class="fallback-details" data-testid="manual-url-details" ${state.manualExpanded ? "open" : ""}>
          <summary class="fallback-summary" id="manual-summary">
            <div class="fallback-summary-left">
              <strong>扫码或手填企业服务器网址</strong>
              <span>私有部署直连 · 支持签名二维码与 HTTPS 域名</span>
            </div>
            <span class="fallback-chevron">${state.manualExpanded ? "收起" : "展开"}</span>
          </summary>
          <div class="fallback-body">
            <div class="qr-row">
              <button type="button" id="toggle-qr-btn" data-testid="scan-qr-btn" class="btn btn-soft">
                扫码识别企业工作区
              </button>
            </div>
            ${state.qrInputVisible ? `
              <div class="field-group" style="margin-top:2px;">
                <label class="field-label">
                  <span>工作区二维码内容（HTTPS 网址或签名信封）</span>
                  <input
                    id="qr-payload-input"
                    data-testid="qr-payload-input"
                    class="field-input"
                    type="text"
                    placeholder="粘贴二维码扫描结果或 https://..."
                    value="${escapeHtml(state.qrPayloadInput)}"
                  >
                </label>
                <button type="button" id="confirm-qr-btn" class="btn btn-secondary">验证二维码并绑定</button>
              </div>
            ` : ""}
            <form id="manual-url-form" class="field-group" style="margin-top:4px;">
              <label class="field-label">
                <span>企业服务器网址</span>
                <input
                  id="manual-url-input"
                  data-testid="manual-url-input"
                  class="field-input"
                  type="url"
                  inputmode="url"
                  placeholder="https://bos.example.com"
                  value="${escapeHtml(state.manualUrlInput)}"
                  required
                >
              </label>
              <button type="submit" data-testid="bind-manual-url-btn" class="btn btn-secondary">
                绑定企业服务器
              </button>
            </form>
          </div>
        </details>

        <section class="demo-entry-card" aria-label="免登录样板演示">
          <div class="demo-entry-head">
            <strong>还没有企业账号？</strong>
            <span class="tag info">离线瞬开</span>
          </div>
          <p>免登录直接体验通用商贸 4 页签工作台（今日待办、业务台账、经营看板、原生语音直采）。</p>
          <button
            type="button"
            id="enter-demo-btn"
            data-testid="enter-demo-btn"
            class="btn btn-secondary"
          >
            先看看样板
          </button>
        </section>

        ${state.errorText ? `<div class="alert-banner" role="alert" data-testid="error-banner">${escapeHtml(state.errorText)}</div>` : ""}

        <footer class="start-footer">
          BizHub BOS · 本地静态安全外壳 · 仅经 HTTPS/WSS 连接你授权的企业服务器
        </footer>
      </main>
    `;

    document.getElementById("account-input")?.addEventListener("input", (e) => {
      state.accountInput = e.target.value;
    });
    document.getElementById("lookup-form")?.addEventListener("submit", handleAccountLookup);
    document.getElementById("password-input")?.addEventListener("input", (e) => {
      state.passwordInput = e.target.value;
    });
    document.getElementById("workspace-login-form")?.addEventListener("submit", handleWorkspaceLogin);
    document.getElementById("manual-summary")?.addEventListener("click", (e) => {
      e.preventDefault();
      state.manualExpanded = !state.manualExpanded;
      render();
    });
    document.getElementById("toggle-qr-btn")?.addEventListener("click", () => {
      state.qrInputVisible = !state.qrInputVisible;
      render();
    });
    document.getElementById("qr-payload-input")?.addEventListener("input", (e) => {
      state.qrPayloadInput = e.target.value;
    });
    document.getElementById("confirm-qr-btn")?.addEventListener("click", handleQrBind);
    document.getElementById("manual-url-input")?.addEventListener("input", (e) => {
      state.manualUrlInput = e.target.value;
    });
    document.getElementById("manual-url-form")?.addEventListener("submit", handleManualBind);
    document.getElementById("enter-demo-btn")?.addEventListener("click", openDemoMode);
  }

  function renderDemoTabContent() {
    if (state.activeTab === "today") {
      const pendingCount = DEMO_TODOS.length - state.todoDoneIds.size;
      return `
        <section class="voice-card" data-testid="voice-assistant-card">
          <div class="voice-head">
            <strong>实时语音助手（16kHz 环形缓冲）</strong>
            <span id="voice-live-stats">${state.voiceWarmed ? "150ms 预热就绪" : "待机就绪"}</span>
          </div>
          <button
            type="button"
            id="voice-hold-btn"
            data-testid="voice-hold-btn"
            class="voice-hold-btn ${state.voiceRecording ? "recording" : ""}"
          >
            ${state.voiceRecording ? "松开结束采集 · 正在聆听…" : "按住说话 · 查经营数据或批复待办"}
          </button>
          <div class="voice-meter" aria-hidden="true">
            <div id="voice-meter-fill" class="voice-meter-fill" style="width:${state.voiceRecording ? Math.max(8, state.voiceRms) : 0}%"></div>
          </div>
          <p class="voice-transcript" data-testid="voice-notice">${escapeHtml(state.voiceNotice)}</p>
        </section>

        <div class="section-heading">
          <strong>要你处理</strong>
          <span>待处理 ${pendingCount} 项</span>
        </div>

        ${DEMO_TODOS.map((todo) => {
          const isDone = state.todoDoneIds.has(todo.id);
          return `
            <article class="item-card" data-testid="todo-card-${escapeHtml(todo.id)}">
              <div class="item-top">
                <span class="tag ${isDone ? "done" : escapeHtml(todo.tagTone)}">${escapeHtml(isDone ? todo.doneLabel : todo.tag)}</span>
                <span class="ref-code">${escapeHtml(todo.refCode)}</span>
              </div>
              <h3>${escapeHtml(todo.title)}</h3>
              <p class="item-party">${escapeHtml(todo.party)}</p>
              <p class="item-detail">${escapeHtml(todo.detail)}</p>
              <div class="item-foot">
                <span class="ref-code">模拟单据核验无误</span>
                <button
                  type="button"
                  class="mini-btn ${isDone ? "" : "primary"} todo-action-btn"
                  data-todo-id="${escapeHtml(todo.id)}"
                >
                  ${escapeHtml(isDone ? "撤销处理" : todo.actionLabel)}
                </button>
              </div>
            </article>
          `;
        }).join("")}
      `;
    }

    if (state.activeTab === "ledger") {
      const items = DEMO_LEDGER_ITEMS.filter(
        (item) => state.ledgerFilter === "all" || item.kind === state.ledgerFilter,
      );
      return `
        <div class="filter-row" role="tablist" aria-label="单据类型筛选">
          <button type="button" class="chip ${state.ledgerFilter === "all" ? "active" : ""}" data-filter="all">全部单据</button>
          <button type="button" class="chip ${state.ledgerFilter === "sales" ? "active" : ""}" data-filter="sales">销售出库</button>
          <button type="button" class="chip ${state.ledgerFilter === "procurement" ? "active" : ""}" data-filter="procurement">采购收货</button>
        </div>
        ${items.map((item) => `
          <article class="item-card">
            <div class="item-top">
              <span class="tag info">${escapeHtml(item.kindLabel)}</span>
              <span class="ref-code">${escapeHtml(item.id)} · ${escapeHtml(item.date)}</span>
            </div>
            <h3>${escapeHtml(item.party)}</h3>
            <p class="item-detail">${escapeHtml(item.itemSummary)}</p>
            <div class="item-foot">
              <strong>${escapeHtml(item.amount)}</strong>
              <span class="tag done">${escapeHtml(item.status)}</span>
            </div>
          </article>
        `).join("")}
      `;
    }

    if (state.activeTab === "metrics") {
      return `
        <div class="section-heading">
          <strong>经营概览</strong>
          <span>本月实时汇总</span>
        </div>
        <section class="metrics-grid">
          ${DEMO_METRICS.map((m) => `
            <div class="metric-card">
              <span>${escapeHtml(m.label)}</span>
              <strong>${escapeHtml(m.value)}</strong>
              <small>${escapeHtml(m.trend)}</small>
            </div>
          `).join("")}
        </section>
        <section class="shell-card" style="padding:14px;">
          <div class="section-heading" style="margin-bottom:8px;">
            <strong>重点货品在库分布</strong>
            <span>2 个仓位</span>
          </div>
          ${DEMO_STOCK_BARS.map((bar) => `
            <div class="stock-bar-row">
              <div class="stock-bar-label">
                <span><b>${escapeHtml(bar.name)}</b> · ${escapeHtml(bar.location)}</span>
                <span>${escapeHtml(bar.qty)}</span>
              </div>
              <div class="stock-track">
                <div class="stock-fill" style="width:${Number(bar.percent)}%"></div>
              </div>
            </div>
          `).join("")}
        </section>
      `;
    }

    return `
      <section class="shell-card">
        <div class="section-heading" style="margin-bottom:12px;">
          <strong>客户端与原生桥状态</strong>
          <span class="neutral-pill">运行正常</span>
        </div>
        <div class="kv-list">
          <div class="kv-row"><span>当前模式</span><strong>通用商贸离线样板间</strong></div>
          <div class="kv-row"><span>原生运行平台</span><strong>${escapeHtml(bridge.platform)}</strong></div>
          <div class="kv-row"><span>客户端版本</span><strong>v${escapeHtml(bridge.appVersion || APP_VERSION)}</strong></div>
          <div class="kv-row"><span>语音直采规格</span><strong>16kHz / 1ch / S16LE / 150ms 预录</strong></div>
          <div class="kv-row"><span>信任公钥锚点</span><strong>${escapeHtml(keyShortFp)}</strong></div>
        </div>
        <div style="margin-top:14px;">
          <button type="button" id="profile-exit-demo-btn" class="btn btn-primary">
            退出样板并连接企业服务器
          </button>
        </div>
      </section>
    `;
  }

  function renderDemoScreen() {
    root.innerHTML = `
      <div class="workspace-screen" data-testid="demo-workspace-screen">
        <div class="demo-top-banner">
          <span><b>样板演示</b> · 通用商贸模拟数据，退出后自动重置</span>
          <button type="button" id="banner-exit-demo" data-testid="exit-demo-btn" class="banner-exit-btn">退出样板</button>
        </div>
        <header class="ws-header">
          <div class="ws-header-left">
            <strong>${escapeHtml(DEMO_WORKSPACE_META.companyName)}</strong>
            <span>${escapeHtml(DEMO_WORKSPACE_META.subtitle)}</span>
          </div>
          <span class="neutral-pill">4 栏标准版</span>
        </header>

        <main class="ws-main">
          ${renderDemoTabContent()}
        </main>

        <nav class="tab-bar" data-testid="demo-tab-bar" aria-label="手机工作台主导航">
          <button type="button" class="tab-btn ${state.activeTab === "today" ? "active" : ""}" data-tab="today">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="17" rx="2"/><path d="M8 2v4M16 2v4M3 10h18"/></svg>
            <span>今日</span>
            <i class="tab-dot"></i>
          </button>
          <button type="button" class="tab-btn ${state.activeTab === "ledger" ? "active" : ""}" data-tab="ledger">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/></svg>
            <span>台账</span>
            <i class="tab-dot"></i>
          </button>
          <button type="button" class="tab-btn ${state.activeTab === "metrics" ? "active" : ""}" data-tab="metrics">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 20V10M12 20V4M6 20v-6"/></svg>
            <span>看板</span>
            <i class="tab-dot"></i>
          </button>
          <button type="button" class="tab-btn ${state.activeTab === "profile" ? "active" : ""}" data-tab="profile">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-3.5 4.5-5 8-5s6.5 1.5 8 5"/></svg>
            <span>我的</span>
            <i class="tab-dot"></i>
          </button>
        </nav>
      </div>
    `;

    document.getElementById("banner-exit-demo")?.addEventListener("click", exitDemoMode);
    document.getElementById("profile-exit-demo-btn")?.addEventListener("click", exitDemoMode);

    const holdBtn = document.getElementById("voice-hold-btn");
    if (holdBtn) {
      holdBtn.addEventListener("pointerdown", startVoiceHold);
      holdBtn.addEventListener("pointerup", stopVoiceHold);
      holdBtn.addEventListener("pointercancel", stopVoiceHold);
    }

    for (const btn of root.querySelectorAll(".todo-action-btn")) {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-todo-id");
        if (!id) return;
        if (state.todoDoneIds.has(id)) state.todoDoneIds.delete(id);
        else state.todoDoneIds.add(id);
        bridge.haptic?.("light");
        render();
      });
    }

    for (const chip of root.querySelectorAll("[data-filter]")) {
      chip.addEventListener("click", () => {
        state.ledgerFilter = chip.getAttribute("data-filter") || "all";
        bridge.haptic?.("light");
        render();
      });
    }

    for (const tabBtn of root.querySelectorAll("[data-tab]")) {
      tabBtn.addEventListener("click", () => {
        const nextTab = tabBtn.getAttribute("data-tab");
        if (nextTab && nextTab !== state.activeTab) {
          state.activeTab = nextTab;
          window.scrollTo(0, 0);
          bridge.haptic?.("light");
          render();
        }
      });
    }
  }

  function renderConnectedScreen() {
    const origin = bridge.getWorkspaceOrigin?.() || state.selectedWorkspace?.origin || "";
    const title = state.selectedWorkspace?.displayName || (origin ? new URL(origin).hostname : "已连接工作区");
    root.innerHTML = `
      <main class="start-screen" data-testid="connected-workspace-screen">
        <header class="brand-bar">
          <div class="brand-identity">
            <div class="bos-mark">${bosMarkSvg()}</div>
            <div class="brand-titles">
              <strong>BizHub BOS</strong>
              <span>企业工作区已安全绑定</span>
            </div>
          </div>
          <span class="neutral-pill">已绑定</span>
        </header>

        <section class="shell-card">
          <div class="card-header">
            <h1>${escapeHtml(title)}</h1>
            <p>已通过安全存储绑定企业服务器地址，原生语音桥（16kHz S16LE）与安全请求通道已就绪。</p>
          </div>
          <div class="kv-list" style="margin-top:14px;">
            <div class="kv-row"><span>企业服务器</span><strong>${escapeHtml(origin)}</strong></div>
            <div class="kv-row"><span>手机工作台入口</span><strong>/mobile/today</strong></div>
            <div class="kv-row"><span>运行平台</span><strong>${escapeHtml(bridge.platform)}</strong></div>
          </div>
          <div class="field-group">
            <button type="button" id="switch-workspace-btn" data-testid="switch-workspace-btn" class="btn btn-secondary">
              切换企业工作区
            </button>
          </div>
        </section>
      </main>
    `;

    document.getElementById("switch-workspace-btn")?.addEventListener("click", () => {
      void bridge.switchWorkspace?.();
    });
  }

  function render() {
    if (state.mode === "demo") {
      renderDemoScreen();
    } else if (state.mode === "connected") {
      renderConnectedScreen();
    } else {
      renderLoginScreen();
    }
  }

  render();
}

void main();
