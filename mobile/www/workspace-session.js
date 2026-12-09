import { normalizeWorkspaceOrigin } from "./workspace-discovery.js";

export const ERPNEXT_LOGIN_PATH = "/api/method/login";
export const ERPNEXT_PROBE_PATH = "/api/method/bizhub_erp.api.desktop_boot";
export const ERPNEXT_LOGOUT_PATH = "/api/method/logout";
export const MOBILE_WORKSPACE_ENTRY_PATH = "/app/mobile";

export const LOCAL_SHELL_ORIGINS = Object.freeze({
  ios: "capacitor://localhost",
  android: "https://localhost",
  harmonyos: "resource://rawfile",
});

export function buildWorkspaceMobileUrl(origin) {
  const cleanOrigin = normalizeWorkspaceOrigin(origin);
  return `${cleanOrigin}${MOBILE_WORKSPACE_ENTRY_PATH}`;
}

/**
 * Extracts a canonical origin (`scheme://host[:port]`) across standard HTTPS URLs
 * and mobile local shell custom schemes (`capacitor://localhost`, `resource://rawfile`).
 * Rejects URLs carrying embedded credentials or opaque/script schemes (`data:`, `javascript:`, `about:`).
 */
export function extractCanonicalOrigin(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 2048) return null;

  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  if (parsed.username || parsed.password) return null;
  const protocol = parsed.protocol.toLowerCase();
  const host = parsed.host.toLowerCase();
  const hostname = parsed.hostname.toLowerCase();

  if (protocol === "capacitor:") {
    return hostname === "localhost" && !parsed.port ? "capacitor://localhost" : null;
  }
  if (protocol === "resource:") {
    return hostname === "rawfile" && !parsed.port ? "resource://rawfile" : null;
  }
  if (protocol === "https:") {
    if (!hostname) return null;
    const portSuffix = parsed.port && parsed.port !== "443" ? `:${parsed.port}` : "";
    return `https://${hostname}${portSuffix}`;
  }
  if (protocol === "http:") {
    if (!hostname) return null;
    const portSuffix = parsed.port && parsed.port !== "80" ? `:${parsed.port}` : "";
    return `http://${hostname}${portSuffix}`;
  }
  return null;
}

/**
 * Enforces the single-origin native bridge & in-app navigation allowlist:
 * ONLY the local built-in neutral guide shell origin OR the single currently bound
 * enterprise HTTPS workspace origin may access `window.BizHubNativeBridge` or load inside the app WebView.
 * Any third-party external URL is blocked from the bridge and routed to the system browser.
 */
export function evaluateNavigationAndBridgePolicy(
  targetUrl,
  { localShellOrigin = LOCAL_SHELL_ORIGINS.ios, boundWorkspaceOrigin = "" } = {},
) {
  const canonicalLocal = extractCanonicalOrigin(localShellOrigin);
  let normalizedWorkspaceOrigin = "";
  if (typeof boundWorkspaceOrigin === "string" && boundWorkspaceOrigin.trim()) {
    try {
      normalizedWorkspaceOrigin = normalizeWorkspaceOrigin(boundWorkspaceOrigin);
    } catch {
      normalizedWorkspaceOrigin = "";
    }
  }

  const targetOrigin = extractCanonicalOrigin(targetUrl);
  if (!targetOrigin) {
    return {
      trustedBridge: false,
      allowInAppNavigation: false,
      openInExternalBrowser: false,
      kind: "blocked",
      origin: null,
    };
  }

  if (canonicalLocal && targetOrigin === canonicalLocal) {
    return {
      trustedBridge: true,
      allowInAppNavigation: true,
      openInExternalBrowser: false,
      kind: "local-shell",
      origin: targetOrigin,
    };
  }

  if (normalizedWorkspaceOrigin && targetOrigin === normalizedWorkspaceOrigin) {
    return {
      trustedBridge: true,
      allowInAppNavigation: true,
      openInExternalBrowser: false,
      kind: "bound-workspace",
      origin: targetOrigin,
    };
  }

  const isExternalHttp = targetOrigin.startsWith("https://") || targetOrigin.startsWith("http://");
  return {
    trustedBridge: false,
    allowInAppNavigation: false,
    openInExternalBrowser: isExternalHttp,
    kind: isExternalHttp ? "external-browser" : "blocked",
    origin: targetOrigin,
  };
}

export function isTrustedBridgeOrigin(targetUrl, options = {}) {
  return evaluateNavigationAndBridgePolicy(targetUrl, options).trustedBridge;
}

/**
 * Mirrors desktop `isCloudLogoutRequest`: detects ERPNext `/api/method/logout` on the bound enterprise origin.
 */
export function isWorkspaceLogoutUrl(targetUrl, boundWorkspaceOrigin) {
  if (typeof targetUrl !== "string" || typeof boundWorkspaceOrigin !== "string" || !boundWorkspaceOrigin.trim()) {
    return false;
  }
  let cleanBound;
  try {
    cleanBound = normalizeWorkspaceOrigin(boundWorkspaceOrigin);
  } catch {
    return false;
  }
  try {
    const parsed = new URL(targetUrl, cleanBound);
    return extractCanonicalOrigin(parsed.href) === cleanBound && parsed.pathname === ERPNEXT_LOGOUT_PATH;
  } catch {
    return false;
  }
}

export function classifyWorkspaceLoginStatus(status) {
  if (status === 401 || status === 403) {
    return "mobile_login_invalid_credentials";
  }
  if (status === 429) {
    return "mobile_login_rate_limited";
  }
  return "mobile_login_server_unreachable";
}

const ERROR_MESSAGES = {
  desktop_account_id_invalid: "请输入企业账号、邮箱或手机号。",
  desktop_account_directory_timeout: "查找企业超时，请检查网络，或改用下方扫码、填写企业网址。",
  desktop_account_directory_unreachable: "暂时查不到所属企业，可以改用下方扫码或填写企业网址。",
  desktop_account_not_found: "没找到这个账号所在的企业，请核对账号，或改用扫码、填写企业网址。",
  mobile_workspace_url_invalid: "请填写完整的企业网址，以 https:// 开头。",
  mobile_qr_payload_empty: "请先扫描或粘贴企业二维码。",
  mobile_qr_payload_invalid: "认不出这个二维码，请换企业管理员给的二维码。",
  mobile_qr_camera_denied: "相机没打开，请在系统设置里允许使用相机，或粘贴二维码内容。",
  mobile_qr_image_unreadable: "这张图里没认出二维码，换一张清楚的截图再试。",
  mobile_login_invalid_credentials: "账号或密码不正确",
  mobile_login_rate_limited: "尝试次数过多，请稍后再试",
  mobile_login_server_unreachable: "无法连接该企业服务器，请检查网络或服务器状态",
  mobile_login_password_required: "请输入企业工作台登录密码。",
  profile_signature_mismatch: "这个企业地址没通过安全核验，已停止连接。",
  profile_expired: "企业连接信息已过期，请重新扫码或稍后重试。",
  voice_permission_denied: "麦克风没打开，请在系统设置里允许使用麦克风。",
  voice_engine_failed: "麦克风暂时用不了，请关掉其他占用麦克风的应用后重试。",
};

export function friendlyError(code) {
  const key = String(code || "");
  if (ERROR_MESSAGES[key]) return ERROR_MESSAGES[key];
  if (key.startsWith("desktop_account_directory_http_")) {
    return "查找企业的服务暂时繁忙，请稍后重试。";
  }
  return key ? "操作未能完成，请核对输入或网络后重试。" : "";
}

/**
 * Extracts a valid authenticated ERPNext `sid` cookie value from HTTP `Set-Cookie` header(s).
 * Rejects empty, deleted, or unauthenticated `Guest` session cookies.
 */
export function extractSidFromSetCookieHeaders(rawHeaders) {
  const list = Array.isArray(rawHeaders)
    ? rawHeaders
    : typeof rawHeaders === "string" && rawHeaders
      ? [rawHeaders]
      : [];

  let latestSid = null;
  for (const headerLine of list) {
    if (typeof headerLine !== "string") continue;
    // Match `sid=<value>` either at start of Set-Cookie or after newline/comma-separated cookies
    const matches = headerLine.matchAll(/(?:^|[\r\n]|,\s*(?=[A-Za-z0-9_-]+=))sid=([^;\r\n,\s]+)/gi);
    for (const match of matches) {
      const candidate = (match[1] || "").trim();
      if (!candidate || candidate.toLowerCase() === "guest" || candidate.toLowerCase() === "deleted") {
        continue;
      }
      if (/max-age\s*=\s*0\b/i.test(headerLine)) {
        continue;
      }
      latestSid = candidate;
    }
  }
  return latestSid;
}

function readResponseSetCookies(headers) {
  if (!headers) return [];
  if (typeof headers.getSetCookie === "function") {
    const values = headers.getSetCookie();
    if (Array.isArray(values) && values.length > 0) return values;
  }
  if (typeof headers.get === "function") {
    const combined = headers.get("set-cookie");
    if (combined) return [combined];
  }
  return [];
}

/**
 * Authenticates against the enterprise server using the exact 11-29 desktop same-origin contract:
 * 1) `POST https://<enterprise>/api/method/login` (`{ usr, pwd }`)
 * 2) `GET https://<enterprise>/api/method/bizhub_erp.api.desktop_boot` -> HTTP 200 and `message.user` non-empty !== `'Guest'`
 *
 * Strictly distinguishes 401/403 (`mobile_login_invalid_credentials`), 429 (`mobile_login_rate_limited`),
 * and network / 5xx / malformed payload (`mobile_login_server_unreachable`). Never swallows failures.
 */
export async function authenticateWorkspaceSession({
  origin,
  accountId,
  password,
  fetchImpl = globalThis.fetch,
  timeoutMs = 15_000,
} = {}) {
  let cleanOrigin;
  try {
    cleanOrigin = normalizeWorkspaceOrigin(origin);
  } catch {
    return { ok: false, status: 0, errorCode: "mobile_workspace_url_invalid" };
  }

  const cleanUser = typeof accountId === "string" ? accountId.trim() : "";
  if (!cleanUser || cleanUser.length > 256) {
    return { ok: false, status: 0, errorCode: "desktop_account_id_invalid" };
  }
  if (typeof password !== "string" || !password || password.length > 1024) {
    return { ok: false, status: 0, errorCode: "mobile_login_password_required" };
  }
  if (typeof fetchImpl !== "function") {
    return { ok: false, status: 0, errorCode: "mobile_login_server_unreachable" };
  }

  let loginRes;
  try {
    loginRes = await fetchImpl(`${cleanOrigin}${ERPNEXT_LOGIN_PATH}`, {
      method: "POST",
      redirect: "error",
      credentials: "include",
      signal: AbortSignal.timeout(timeoutMs),
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify({
        usr: cleanUser,
        pwd: password,
      }),
    });
  } catch {
    return { ok: false, status: 0, errorCode: "mobile_login_server_unreachable" };
  }

  if (!loginRes || typeof loginRes.status !== "number") {
    return { ok: false, status: 0, errorCode: "mobile_login_server_unreachable" };
  }
  if (!loginRes.ok) {
    return {
      ok: false,
      status: loginRes.status,
      errorCode: classifyWorkspaceLoginStatus(loginRes.status),
    };
  }

  let loginPayload;
  try {
    loginPayload = await loginRes.json();
  } catch {
    return {
      ok: false,
      status: loginRes.status,
      errorCode: "mobile_login_server_unreachable",
    };
  }
  if (!loginPayload || typeof loginPayload !== "object" || Array.isArray(loginPayload)) {
    return {
      ok: false,
      status: loginRes.status,
      errorCode: "mobile_login_server_unreachable",
    };
  }

  const sid = extractSidFromSetCookieHeaders(readResponseSetCookies(loginRes.headers));

  let probeRes;
  try {
    const probeHeaders = { Accept: "application/json" };
    if (sid) {
      probeHeaders.Cookie = `sid=${sid}`;
    }
    probeRes = await fetchImpl(`${cleanOrigin}${ERPNEXT_PROBE_PATH}`, {
      method: "GET",
      redirect: "error",
      credentials: "include",
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
      headers: probeHeaders,
    });
  } catch {
    return { ok: false, status: 0, errorCode: "mobile_login_server_unreachable" };
  }

  if (!probeRes || typeof probeRes.status !== "number") {
    return { ok: false, status: 0, errorCode: "mobile_login_server_unreachable" };
  }
  if (!probeRes.ok) {
    return {
      ok: false,
      status: probeRes.status,
      errorCode: classifyWorkspaceLoginStatus(probeRes.status),
    };
  }

  let probePayload;
  try {
    probePayload = await probeRes.json();
  } catch {
    return {
      ok: false,
      status: probeRes.status,
      errorCode: "mobile_login_server_unreachable",
    };
  }

  const verifiedUser = typeof probePayload?.message?.user === "string"
    ? probePayload.message.user.trim()
    : "";
  if (verifiedUser === "Guest") {
    return {
      ok: false,
      status: 401,
      errorCode: "mobile_login_invalid_credentials",
    };
  }
  if (!verifiedUser) {
    return {
      ok: false,
      status: probeRes.status,
      errorCode: "mobile_login_server_unreachable",
    };
  }

  const fullName = typeof loginPayload.full_name === "string" ? loginPayload.full_name.trim() : "";
  return {
    ok: true,
    status: 200,
    origin: cleanOrigin,
    targetUrl: buildWorkspaceMobileUrl(cleanOrigin),
    user: verifiedUser,
    accountName: (fullName || verifiedUser).slice(0, 128),
    sid: sid || null,
  };
}
