// 云端工作区只登 ERPNext（所有者 11-29 批）：登录框里的账号和密码直接交给 ERPNext 自带的登录接口，
// 登上后 ERPNext 在工作区网址上设会话凭证（sid）；我们的后端从浏览器带来的这个凭证问 ERPNext“是谁”。
// 客户端不再登老后台、不再存老后台的令牌，退出走 ERPNext 自带的退出。
// ERPNext 的接口经门口网关和网页在同一网址下，所以下面的请求都发到工作区自己的网址。
const ERPNEXT_PROBE_PATH = "/api/method/bizhub_erp.api.desktop_boot";
const ERPNEXT_LOGIN_PATH = "/api/method/login";
const ERPNEXT_LOGOUT_PATH = "/api/method/logout";

function fail(code) {
  throw new Error(code);
}

function validateCloudLoginInput(input) {
  if (
    !input
    || typeof input !== "object"
    || Array.isArray(input)
    || Object.keys(input).sort().join(",") !== "accountId,password,remember"
    || typeof input.accountId !== "string"
    || typeof input.password !== "string"
    || typeof input.remember !== "boolean"
  ) {
    fail("desktop_cloud_login_shape_invalid");
  }
  if (!input.password || input.password.length > 1024) {
    fail("desktop_cloud_password_invalid");
  }
  return input;
}

// Authenticate in the workspace's Chromium session before loading any workspace page.
async function loginToErpnext(session, applicationUrl, accountId, password, signal) {
  if (typeof accountId !== "string" || !accountId || accountId.length > 256) {
    fail("desktop_cloud_account_invalid");
  }
  if (typeof password !== "string" || !password || password.length > 1024) {
    fail("desktop_cloud_password_invalid");
  }
  try {
    const response = await session.fetch(new URL(ERPNEXT_LOGIN_PATH, applicationUrl).href, {
      method: "POST",
      redirect: "error",
      credentials: "include",
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15_000)]) : AbortSignal.timeout(15_000),
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ usr: accountId, pwd: password }),
    });
    if (!response.ok) return { ok: false, status: response.status };
    const payload = await response.json();
    const fullName = typeof payload?.full_name === "string" ? payload.full_name.trim() : "";
    return { ok: true, status: response.status, accountName: (fullName || accountId).slice(0, 128) };
  } catch {
    return { ok: false, status: 0 };
  }
}

// ERPNext 登录失败回 401（账号或密码不对）；连续输错它会回 429。
function cloudLoginError(result) {
  if (result?.ok === true) return null;
  if (result?.status === 401 || result?.status === 403) return "desktop_cloud_login_invalid";
  if (result?.status === 429) return "desktop_cloud_login_rate_limited";
  if (result?.status === 502 || result?.status === 503 || result?.status === 504) return "desktop_cloud_login_unavailable";
  return "desktop_cloud_login_failed";
}

// 页面自己点“退出账号”时走 ERPNext 自带的退出（GET 或 POST 都算）：外壳据此清掉记住的登录。
function isCloudLogoutRequest(details, allowedOrigins) {
  if (
    !details
    || !["GET", "POST"].includes(details.method)
    || typeof details.url !== "string"
    || !Array.isArray(allowedOrigins)
  ) {
    return false;
  }
  try {
    const requestUrl = new URL(details.url);
    return allowedOrigins.includes(requestUrl.origin)
      && requestUrl.pathname === ERPNEXT_LOGOUT_PATH;
  } catch {
    return false;
  }
}

function isCloudLoginResponse(details, applicationUrl) {
  return details.method === "POST"
    && details.statusCode >= 200 && details.statusCode < 300
    && !details.fromCache
    && new URL(details.url).href === new URL(ERPNEXT_LOGIN_PATH, applicationUrl).href;
}

async function probeErpnextSession(session, applicationUrl) {
  try {
    const response = await session.fetch(new URL(ERPNEXT_PROBE_PATH, applicationUrl).href, {
      redirect: "error", credentials: "include", cache: "no-store",
      signal: AbortSignal.timeout(15_000), headers: { Accept: "application/json" },
    });
    if (response.status === 401 || response.status === 403) return { status: "signed_out" };
    if (response.ok) {
      const user = (await response.json())?.message?.user;
      if (typeof user === "string" && user && user !== "Guest") return { status: "connected", user };
    }
  } catch {
    // A failed probe does not establish that the saved session expired.
  }
  return { status: "unavailable" };
}

// 外壳自己发起的退出（托盘、切换账号等）：调 ERPNext 自带的退出，并清掉老版本留在页面本机的老后台令牌。
function erpnextLogoutScript() {
  return `fetch(new URL(${JSON.stringify(ERPNEXT_LOGOUT_PATH)}, window.location.origin), {
    method: "POST", redirect: "error", credentials: "include", headers: { Accept: "application/json" },
  }).then(() => true).catch(() => false).finally(() => {
    for (const key of ["token", "bizhub_access_profile", "bizhub_account_name"]) localStorage.removeItem(key);
  })`;
}

module.exports = {
  ERPNEXT_LOGIN_PATH,
  ERPNEXT_LOGOUT_PATH,
  cloudLoginError,
  erpnextLogoutScript,
  isCloudLoginResponse,
  isCloudLogoutRequest,
  loginToErpnext,
  probeErpnextSession,
  validateCloudLoginInput,
};
