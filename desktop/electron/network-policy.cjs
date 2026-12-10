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

// 官方客户端下载页与苹果 TestFlight 链接：仅限精确域名、HTTPS、标准端口且无凭据。
const OFFICIAL_EXTERNAL_HOSTS = new Set([
  "qilinshuzhi.com",
  "www.qilinshuzhi.com",
  "testflight.apple.com",
]);

// 工作区页面里点了要“新开窗口”的链接（比如“到后台办”“打开 ERPNext 后台”、设置页下载链接）：
// 客户端自己不开新窗口，只把本工作区自己网站的 https 地址（工作区签名档案里的网址及其子域名）
// 以及官方客户端下载页/TestFlight 交给系统浏览器。别的网址、非 https、带账号密码的地址一律不开。
function ownSiteExternalUrl(value, allowedOrigins) {
  if (typeof value !== "string" || !Array.isArray(allowedOrigins)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    if (url.port === "" && OFFICIAL_EXTERNAL_HOSTS.has(url.hostname.toLowerCase())) {
      return url.href;
    }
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
  ownSiteExternalUrl,
  originForRemoteRequest,
  remoteRequestAllowed,
};
