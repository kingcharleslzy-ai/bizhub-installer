function originForRemoteRequest(value) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (parsed.protocol === "https:") return parsed.origin;
  if (parsed.protocol === "wss:") {
    parsed.protocol = "https:";
    return parsed.origin;
  }
  if (parsed.protocol === "blob:") return parsed.origin;
  if (parsed.protocol === "data:") return "data:";
  return null;
}

function remoteRequestAllowed(value, allowedOrigins) {
  const origin = originForRemoteRequest(value);
  return origin === "data:" || (origin !== null && allowedOrigins.includes(origin));
}

function normalizeLocalOrigin(value) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (
    parsed.protocol !== "http:"
    || parsed.hostname !== "127.0.0.1"
    || !parsed.port
    || parsed.username
    || parsed.password
  ) {
    return null;
  }
  return parsed.origin;
}

function localRequestAllowed(value, localOrigin) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return false;
  }
  if (parsed.protocol === "data:") return true;
  if (parsed.protocol === "blob:") return parsed.origin === localOrigin;
  return normalizeLocalOrigin(value) === localOrigin;
}

// 工作区页面里点了要“新开窗口”的链接（比如“到后台办”“打开 ERPNext 后台”）：客户端自己不开新窗口，
// 只把本工作区自己网站的 https 地址交给系统浏览器——工作区签名档案里的网址，以及它们的子域名
// （比如工作区是 tenant.example.com，就放行 tenant.example.com 和 erp.tenant.example.com）。别的网址、非 https、
// 带账号密码的地址一律不开（所有者 11-29：“只放开咱们自己的两个网站”）。返回可以交给系统浏览器的地址，不行就回 null。
function ownSiteExternalUrl(value, allowedOrigins) {
  if (typeof value !== "string" || !Array.isArray(allowedOrigins)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    const own = allowedOrigins.some((origin) => {
      const base = new URL(origin);
      return base.protocol === "https:" && (url.hostname === base.hostname || url.hostname.endsWith(`.${base.hostname}`));
    });
    return own ? url.href : null;
  } catch {
    return null;
  }
}

module.exports = {
  localRequestAllowed,
  ownSiteExternalUrl,
  normalizeLocalOrigin,
  originForRemoteRequest,
  remoteRequestAllowed,
};
