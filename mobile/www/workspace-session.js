import { normalizeWorkspaceOrigin } from "./workspace-discovery.js";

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
