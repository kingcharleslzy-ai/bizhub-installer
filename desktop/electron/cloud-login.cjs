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

// 密码只在这段脚本里用一次，发完就清掉。回 ERPNext 给的显示名（full_name），没有就用账号名。
function cloudLoginScript(accountId, password) {
  if (typeof accountId !== "string" || !accountId || accountId.length > 256) {
    fail("desktop_cloud_account_invalid");
  }
  if (typeof password !== "string" || !password || password.length > 1024) {
    fail("desktop_cloud_password_invalid");
  }
  const encodedUser = Buffer.from(accountId, "utf8").toString("base64");
  const encodedPassword = Buffer.from(password, "utf8").toString("base64");
  return `(() => {
    const decode = (value) => new TextDecoder().decode(
      Uint8Array.from(atob(value), (character) => character.charCodeAt(0)),
    );
    const usr = decode(${JSON.stringify(encodedUser)});
    let pwd = decode(${JSON.stringify(encodedPassword)});
    return fetch(new URL(${JSON.stringify(ERPNEXT_LOGIN_PATH)}, window.location.origin), {
      method: "POST",
      redirect: "error",
      credentials: "include",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ usr, pwd }),
    }).then(async (response) => {
      let payload = null;
      try { payload = await response.json(); } catch { payload = null; }
      if (!response.ok) return { ok: false, status: response.status };
      const fullName = payload && typeof payload.full_name === "string" ? payload.full_name.trim() : "";
      return { ok: true, status: response.status, accountName: (fullName || usr).slice(0, 128) };
    }).catch(() => ({ ok: false, status: 0 })).finally(() => {
      pwd = "";
    });
  })()`;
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

// 用记住的登录放回会话凭证以后问一下 ERPNext：connected＝还登着；signed_out＝会话已过期或被撤销，要再输一次密码；
// none＝网络不通等，不拦。
function erpnextProbeScript() {
  return `fetch(new URL(${JSON.stringify(ERPNEXT_PROBE_PATH)}, window.location.origin), {
    method: "GET", redirect: "error", credentials: "include", headers: { Accept: "application/json" },
  }).then((response) => (response.ok ? "connected" : (response.status === 401 || response.status === 403) ? "signed_out" : "none"))
    .catch(() => "none")`;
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
  cloudLoginScript,
  erpnextLogoutScript,
  erpnextProbeScript,
  isCloudLogoutRequest,
  validateCloudLoginInput,
};
