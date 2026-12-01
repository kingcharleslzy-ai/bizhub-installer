import { execFileSync, spawn } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes, sign, X509Certificate } from "node:crypto";
import { createServer } from "node:https";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

import { assertMacosSmokeUnchanged, smokeKeychainArguments, stageMacosSmokeApp, treeDigest, verifyMacosSmokeApp } from "./macos-smoke-app.mjs";

const require = createRequire(import.meta.url);
const { signatureInput } = require("../electron/connection-profile.cjs");
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const packageJson = JSON.parse(await readFile(path.join(ROOT, "package.json"), "utf8"));

function option(name) {
  const index = process.argv.indexOf(name);
  if (index === -1) return null;
  const value = process.argv[index + 1];
  if (!value || value.startsWith("--")) throw new Error(`desktop_smoke_option_missing:${name}`);
  return path.resolve(value);
}

let packagedExecutable = option("--packaged-executable");
let packagedTrustStore = option("--packaged-trust-store");
let packagedAccountDirectory = option("--packaged-account-directory");
const packagedOptions = [packagedExecutable, packagedTrustStore, packagedAccountDirectory];
if (packagedOptions.some(Boolean) && !packagedOptions.every(Boolean)) {
  throw new Error("desktop_account_flow_packaged_options_incomplete");
}
const rememberedSessionSmokeSupported = !(
  packagedExecutable && process.platform === "darwin"
);

function fail(code, detail = "") {
  throw new Error(detail ? `${code}:${detail}` : code);
}

async function unusedPort() {
  const { createServer: createTcpServer } = await import("node:net");
  return new Promise((resolve, reject) => {
    const server = createTcpServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(address.port));
    });
  });
}

const DEFAULT_WAIT_TIMEOUT_MS = process.platform === "win32" ? 60_000 : 30_000;

async function waitFor(predicate, code, timeoutMs = DEFAULT_WAIT_TIMEOUT_MS, retryErrors = true) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      if (!retryErrors) throw error;
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  fail(code, lastError instanceof Error ? lastError.message : "timeout");
}

function createCdpClient(webSocketUrl) {
  const socket = new WebSocket(webSocketUrl);
  let nextId = 1;
  const pending = new Map();
  const opened = new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  socket.addEventListener("message", (event) => {
    const message = JSON.parse(String(event.data));
    if (!message.id || !pending.has(message.id)) return;
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  return {
    async send(method, params = {}) {
      await opened;
      const id = nextId;
      nextId += 1;
      return new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        socket.send(JSON.stringify({ id, method, params }));
      });
    },
    close() {
      socket.close();
    },
  };
}

async function evaluate(cdp, expression) {
  const result = await cdp.send("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  if (result.exceptionDetails) {
    fail(
      "desktop_account_flow_evaluation_failed",
      result.exceptionDetails.exception?.description
        || result.exceptionDetails.text
        || "runtime_exception",
    );
  }
  return result.result.value;
}

async function clickButton(cdp, label) {
  const encoded = JSON.stringify(label);
  return evaluate(cdp, `(() => {
    const button = [...document.querySelectorAll("button")]
      .find((item) => item.textContent.trim() === ${encoded});
    if (!button) return false;
    button.click();
    return true;
  })()`);
}

async function enterCredentials(cdp, accountId, password, remember = false) {
  const encodedAccount = JSON.stringify(accountId);
  const encodedPassword = JSON.stringify(password);
  const encodedRemember = JSON.stringify(remember);
  return evaluate(cdp, `(() => {
    const account = document.querySelector('input[autocomplete="username"]');
    const password = document.querySelector('input[autocomplete="current-password"]');
    const remember = document.querySelector('input[type="checkbox"]');
    if (!account || !password || !remember) return false;
    account.value = ${encodedAccount};
    account.dispatchEvent(new Event("input", { bubbles: true }));
    password.value = ${encodedPassword};
    password.dispatchEvent(new Event("input", { bubbles: true }));
    remember.checked = ${encodedRemember};
    remember.dispatchEvent(new Event("change", { bubbles: true }));
    account.form.requestSubmit();
    return true;
  })()`);
}

async function submitLocalCreation(cdp, accountId, password, companyName) {
  const encodedAccount = JSON.stringify(accountId);
  const encodedPassword = JSON.stringify(password);
  const encodedCompany = JSON.stringify(companyName);
  return evaluate(cdp, `(async () => {
    const account = document.querySelector('input[autocomplete="username"]');
    const password = document.querySelector('input[autocomplete="current-password"]');
    const company = [...document.querySelectorAll("input")]
      .find((item) => item.placeholder.includes("绿光"));
    if (!account || !password || !company) return false;
    account.value = ${encodedAccount};
    account.dispatchEvent(new Event("input", { bubbles: true }));
    password.value = ${encodedPassword};
    password.dispatchEvent(new Event("input", { bubbles: true }));
    company.value = ${encodedCompany};
    company.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    const submit = [...document.querySelectorAll("button")]
      .find((item) => item.textContent.trim() === "创建并进入");
    if (!submit || submit.disabled) return false;
    submit.click();
    return true;
  })()`);
}

const temporaryRoot = await mkdtemp(path.join(tmpdir(), "bizhub-account-flow-"));
const trustStorePath = path.join(temporaryRoot, "trust.json");
const directoryConfigPath = path.join(temporaryRoot, "account-directory.json");
const userDataRoot = path.join(temporaryRoot, "user-data");
const savedAccountsPath = path.join(userDataRoot, "saved-accounts.v3.json");
const certificatePath = path.join(temporaryRoot, "certificate.pem");
const certificateKeyPath = path.join(temporaryRoot, "certificate-key.pem");
let directoryServer = null;
let child = null;
let displayActivity = null;
let cdp = null;
let debugPort = null;
let certificatePinArgument = null;
const directoryRequests = [];
const cloudLoginRequests = [];
const nativeWindowRoundtrips = [];
let cloudLogoutRequests = 0;
// 假工作区的 ERPNext 会话凭证（sid）：只在这次冒烟里用。
let syntheticSid = randomBytes(16).toString("hex");
const issuedWorkspaceExpiries = [];
let cacheMarkerRequests = 0;
const workspaceFirstLoads = [];
let macosFixture = null;
let desktopStderr = "";

let originalPackagedTrustStore = null;
let originalPackagedAccountDirectory = null;

async function waitForWindowVisibility(visible, code) {
  if (process.platform !== "darwin") {
    return waitFor(async () => (await evaluate(cdp, "document.visibilityState")) === (visible ? "visible" : "hidden"), code);
  }
  // A locked macOS session can leave Chromium's Page Visibility value stale.
  // Read only the tested process's native, normal-level WindowServer records.
  // No screen pixels, window titles, accessibility grant, or app IPC is needed.
  if (!child || !Number.isInteger(child.pid) || child.exitCode !== null) fail("desktop_account_flow_native_pid_missing");
  return waitFor(() => {
    if (!child || child.exitCode !== null) fail("desktop_account_flow_native_process_exited");
    const script = `ObjC.import("CoreGraphics");
      var list = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0)));
      if (!Array.isArray(list)) throw new Error("native_window_query_unavailable");
      JSON.stringify(list.filter(function(w) {
        return w.kCGWindowOwnerPID === ${child.pid} && w.kCGWindowLayer === 0;
      }).map(function(w) { return w.kCGWindowNumber; }));`;
    const ids = JSON.parse(execFileSync("osascript", ["-l", "JavaScript", "-e", script], {
      encoding: "utf8", timeout: 5_000,
    }));
    if (!Array.isArray(ids) || ids.some((id) => !Number.isInteger(id) || id <= 0)) {
      fail("desktop_account_flow_native_window_query_invalid");
    }
    return (ids.length > 0) === visible ? ids : null;
  }, code, DEFAULT_WAIT_TIMEOUT_MS, false);
}

function recordNativeWindowRoundtrip(context, before, restored, pageWhenHidden) {
  if (process.platform !== "darwin") return;
  if (!restored.some((id) => before.includes(id))) fail("desktop_account_flow_native_window_identity_changed");
  nativeWindowRoundtrips.push({ context, before, hidden: [], restored, page_when_hidden: pageWhenHidden });
}

async function assertLocalInstanceMissing(code) {
  try {
    await stat(path.join(userDataRoot, "local-instance"));
    fail(code);
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}

async function stopDesktopProcess() {
  if (cdp) {
    cdp.close();
    cdp = null;
  }
  if (child && child.exitCode === null) {
    child.kill("SIGTERM");
    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        child.kill("SIGKILL");
        resolve();
      }, 5_000);
      child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
  }
  child = null;
}

async function quitDesktopProcess() {
  if (!child || child.exitCode !== null) return;
  const exitingChild = child;
  const exited = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("desktop_account_flow_quit_timeout")), 15_000);
    exitingChild.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
  await evaluate(cdp, "window.bizhubDesktop.quitAppForSmoke()");
  cdp.close();
  cdp = null;
  await exited;
  child = null;
}

async function launchDesktopProcess() {
  debugPort = await unusedPort();
  const executable = packagedExecutable || require("electron");
  const electronUserDataArgument = `--user-data-dir=${path.join(userDataRoot, "electron-profile")}`;
  const keychainArguments = smokeKeychainArguments();
  const executableArguments = packagedExecutable
    ? [certificatePinArgument, ...keychainArguments, electronUserDataArgument, `--remote-debugging-port=${debugPort}`]
    : [
      certificatePinArgument,
      ...keychainArguments,
      electronUserDataArgument,
      `--remote-debugging-port=${debugPort}`,
      ROOT,
    ];
  child = spawn(executable, executableArguments, {
    cwd: ROOT,
    env: {
      ...process.env,
      BIZHUB_DESKTOP_ACCOUNT_FLOW_SMOKE: "1",
      BIZHUB_DESKTOP_USER_DATA_ROOT: userDataRoot,
      NODE_EXTRA_CA_CERTS: certificatePath,
      ...(packagedExecutable ? {} : {
        BIZHUB_DESKTOP_ACCOUNT_DIRECTORY_CONFIG: directoryConfigPath,
        BIZHUB_DESKTOP_TRUSTED_KEYS: trustStorePath,
      }),
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  desktopStderr = "";
  child.stderr.on("data", (chunk) => { desktopStderr = (desktopStderr + chunk).slice(-8192); });
  const target = await waitFor(async () => {
    const response = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
    const targets = await response.json();
    return targets.find((item) => item.url === "bizhub-shell://app/") || null;
  }, "desktop_account_flow_debug_target_missing");
  cdp = createCdpClient(target.webSocketDebuggerUrl);
  await cdp.send("Runtime.enable");
}

async function workspaceCdpClient() {
  const target = await waitFor(async () => {
    const response = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
    const targets = await response.json();
    return targets.find((item) => item.url.includes("/workspace")) || null;
  }, "desktop_account_flow_workspace_debug_target_missing");
  const client = createCdpClient(target.webSocketDebuggerUrl);
  await client.send("Runtime.enable");
  return client;
}

async function localWorkspaceCdpClient() {
  const target = await waitFor(async () => {
    const response = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
    const targets = await response.json();
    return targets.find((item) => /^http:\/\/127\.0\.0\.1:\d+\/$/.test(item.url)) || null;
  }, "desktop_account_flow_local_workspace_debug_target_missing");
  const client = createCdpClient(target.webSocketDebuggerUrl);
  await client.send("Runtime.enable");
  return client;
}

async function workspaceTargetPresent() {
  const response = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
  const targets = await response.json();
  return targets.some((item) => item.url.includes("/workspace"));
}

try {
  execFileSync("openssl", [
    "req", "-x509", "-newkey", "rsa:2048", "-nodes",
    "-keyout", certificateKeyPath,
    "-out", certificatePath,
    "-subj", "/CN=localhost",
    "-addext", "subjectAltName=IP:127.0.0.1",
    "-days", "1",
  ], { stdio: "ignore" });
  // Chromium refuses to cache responses with certificate errors even when the
  // generic ignore flag allows the test page to load.
  const { publicKey: certificatePublicKey } = new X509Certificate(await readFile(certificatePath));
  const pin = createHash("sha256").update(certificatePublicKey.export({ type: "spki", format: "der" })).digest("base64");
  certificatePinArgument = `--ignore-certificate-errors-spki-list=${pin}`;
  const directoryPort = await unusedPort();
  const now = Date.now();
  const workspaceOrigin = `https://127.0.0.1:${directoryPort}`;
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const keyId = "desktop-account-smoke-key";
  const descriptorTtlMs = 8_000;
  const issueEnvelope = () => {
    const expiresAt = Date.now() + descriptorTtlMs;
    const envelope = {
      schema_version: "bizhub.desktop-connection-envelope.v1",
      key_id: keyId,
      payload: {
        allowed_origins: [workspaceOrigin],
        application_url: `${workspaceOrigin}/workspace`,
        connection_id: "synthetic-enterprise",
        data_authority_mode: "cloud",
        display_name: "Synthetic Enterprise",
        expires_at: new Date(expiresAt).toISOString(),
        profile_id: "synthetic-profile",
        runtime_mode: "cloud",
        shell_min_version: "0.1.0",
      },
      signature: "",
    };
    envelope.signature = sign(null, signatureInput(envelope), privateKey).toString("base64url");
    issuedWorkspaceExpiries.push(expiresAt);
    return envelope;
  };
  const trustStore = {
    schema_version: "bizhub.desktop-trust-store.v1",
    keys: [{
      algorithm: "Ed25519",
      key_id: keyId,
      public_key_pem: publicKey.export({ type: "spki", format: "pem" }),
      valid_from: new Date(now - 60_000).toISOString(),
      valid_until: new Date(now + 24 * 60 * 60_000).toISOString(),
    }],
  };
  await Promise.all([
    writeFile(trustStorePath, `${JSON.stringify(trustStore, null, 2)}\n`, { mode: 0o600 }),
    writeFile(directoryConfigPath, `${JSON.stringify({
      schema_version: "bizhub.desktop-account-directory.v1",
      resolve_url: `https://127.0.0.1:${directoryPort}/v1/desktop/workspaces/resolve`,
    }, null, 2)}\n`, { mode: 0o600 }),
  ]);
  if (packagedExecutable) {
    [originalPackagedTrustStore, originalPackagedAccountDirectory] = await Promise.all([
      readFile(packagedTrustStore),
      readFile(packagedAccountDirectory),
    ]);
    const existingTrust = JSON.parse(originalPackagedTrustStore.toString("utf8"));
    const existingDirectory = JSON.parse(originalPackagedAccountDirectory.toString("utf8"));
    const expectedTrust = JSON.parse(
      await readFile(path.join(ROOT, "config", "trusted-connection-keys.json"), "utf8"),
    );
    const expectedDirectory = JSON.parse(
      await readFile(path.join(ROOT, "config", "account-directory.json"), "utf8"),
    );
    if (
      JSON.stringify(existingTrust) !== JSON.stringify(expectedTrust)
      || JSON.stringify(existingDirectory) !== JSON.stringify(expectedDirectory)
    ) {
      fail("desktop_account_flow_packaged_configuration_mismatch");
    }
    if (process.platform === "darwin") {
      macosFixture = await stageMacosSmokeApp({
        executable: packagedExecutable, resources: path.dirname(packagedTrustStore), temporaryRoot,
      });
      if (packagedTrustStore !== path.join(macosFixture.candidateApp, "Contents", "Resources", "trusted-connection-keys.json")
        || packagedAccountDirectory !== path.join(macosFixture.candidateApp, "Contents", "Resources", "account-directory.json")) {
        fail("desktop_account_flow_fixture_candidate_paths_invalid");
      }
      packagedExecutable = macosFixture.executable;
      packagedTrustStore = path.join(macosFixture.resources, "trusted-connection-keys.json");
      packagedAccountDirectory = path.join(macosFixture.resources, "account-directory.json");
    }
    await Promise.all([
      writeFile(packagedTrustStore, `${JSON.stringify(trustStore, null, 2)}\n`),
      writeFile(packagedAccountDirectory, await readFile(directoryConfigPath)),
    ]);
    if (macosFixture) {
      // Freeze all fixture resources before this staging copy's own complete
      // signing/notarization. Never repair a seal after launching the app.
      const signer = macosFixture.mode === "production"
        ? "scripts/sign-production-macos-app.mjs" : "scripts/sign-synthetic-macos-app.mjs";
      execFileSync(process.execPath, [signer], {
        cwd: ROOT, stdio: "inherit",
        env: { ...process.env, BIZHUB_MACOS_PACKAGED_APP: macosFixture.app },
      });
      verifyMacosSmokeApp(macosFixture);
      macosFixture.sealedDigest = await treeDigest(macosFixture.app);
    }
  }

  directoryServer = createServer({
    cert: await readFile(certificatePath),
    key: await readFile(certificateKeyPath),
  }, (request, response) => {
    const requestUrl = new URL(request.url, workspaceOrigin);
    if (request.method === "GET" && requestUrl.pathname === "/workspace") {
      workspaceFirstLoads.push(String(request.headers.cookie || "").split(/;\s*/).includes(`sid=${syntheticSid}`));
      response.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
      });
      response.end(`<!doctype html><html><body><main id="workspace-status">Workspace Login</main>
        <button id="workspace-logout" type="button">退出账号</button>
        <script>
          fetch("/api/method/bizhub_erp.api.desktop_boot", { credentials: "include" }).then((response) => {
            if (response.ok) document.getElementById("workspace-status").textContent = "Workspace Ready";
          });
          document.getElementById("workspace-logout").addEventListener("click", () => {
            void fetch("/api/method/logout", {
              method: "POST",
              credentials: "include",
              keepalive: true,
            });
          });
        </script></body></html>`);
      return;
    }
    if (request.method === "GET" && requestUrl.pathname === "/cache-marker") {
      cacheMarkerRequests += 1;
      response.writeHead(200, {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "public, max-age=3600, immutable",
      });
      response.end(`cache-marker-${cacheMarkerRequests}`);
      return;
    }
    // 假 ERPNext：自带登录设 sid 会话凭证，桌面版启动读口认它，自带退出把它换成 Guest。
    if (request.method === "POST" && requestUrl.pathname === "/api/method/login") {
      const chunks = [];
      request.on("data", (chunk) => chunks.push(chunk));
      request.on("end", () => {
        const body = Buffer.concat(chunks).toString("utf8");
        cloudLoginRequests.push(body);
        const parsed = JSON.parse(body);
        if (parsed.pwd !== "correct-cloud-password") {
          response.writeHead(401, { "Content-Type": "application/json" });
          response.end(`${JSON.stringify({ message: "Invalid Login. Try again." })}\n`);
          return;
        }
        syntheticSid = randomBytes(16).toString("hex");
        response.writeHead(200, {
          "Content-Type": "application/json",
          "Set-Cookie": `sid=${syntheticSid}; HttpOnly; Secure; SameSite=Lax; Path=/`,
        });
        response.end(`${JSON.stringify({ message: "Logged In", full_name: "Synthetic Operator" })}\n`);
      });
      return;
    }
    if (request.method === "GET" && requestUrl.pathname === "/api/method/bizhub_erp.api.desktop_boot") {
      const signedIn = String(request.headers.cookie || "").split(/;\s*/).includes(`sid=${syntheticSid}`);
      response.writeHead(signedIn ? 200 : 403, { "Content-Type": "application/json" });
      response.end(signedIn ? "{\"message\":{\"user\":\"synthetic.operator@example.invalid\"}}\n" : "{}\n");
      return;
    }
    if (request.method === "POST" && requestUrl.pathname === "/api/method/logout") {
      cloudLogoutRequests += 1;
      response.writeHead(200, {
        "Content-Type": "application/json",
        "Set-Cookie": "sid=Guest; HttpOnly; Secure; SameSite=Lax; Path=/",
      });
      response.end("{}\n");
      return;
    }
    if (request.method !== "POST" || requestUrl.pathname !== "/v1/desktop/workspaces/resolve") {
      response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
      response.end("not found\n");
      return;
    }
    const chunks = [];
    request.on("data", (chunk) => chunks.push(chunk));
    request.on("end", () => {
      const body = Buffer.concat(chunks).toString("utf8");
      directoryRequests.push(body);
      const parsed = JSON.parse(body);
      if (parsed.account_id === "known.empty") {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(`${JSON.stringify({
          schema_version: "bizhub.desktop-workspace-directory-response.v1",
          workspaces: [],
        })}\n`);
        return;
      }
      if (["unknown.account", "synthetic.operator@example.invalid"].includes(parsed.account_id)) {
        response.writeHead(404, { "Content-Type": "application/json" });
        response.end("{}\n");
        return;
      }
      if (parsed.account_id === "network.error") {
        request.socket.destroy();
        return;
      }
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(`${JSON.stringify({
        schema_version: "bizhub.desktop-workspace-directory-response.v1",
        workspaces: [issueEnvelope()],
        // 要了才给这个账号登 ERPNext 用的账号名（和登录框里的账号名不同）。
        ...(parsed.include_erpnext_user === true ? { erpnext_user: "synthetic.operator@example.invalid" } : {}),
      })}\n`);
    });
  });
  await new Promise((resolve, reject) => {
    directoryServer.once("error", reject);
    directoryServer.listen(directoryPort, "127.0.0.1", resolve);
  });
  if (process.platform === "darwin") {
    // Keep WindowServer submitting native visibility changes during this GUI
    // smoke. The assertion is bounded and removed below; no pmset change/unlock.
    displayActivity = spawn("caffeinate", ["-d", "-u", "-t", "300"], { stdio: "ignore" });
    await new Promise((resolve, reject) => {
      displayActivity.once("spawn", resolve);
      displayActivity.once("error", reject);
    });
  }
  await launchDesktopProcess();

  const initial = await waitFor(async () => {
    const value = await evaluate(cdp, `({
      text: document.body.innerText,
      passwords: document.querySelectorAll('input[type="password"]').length,
      remember: document.querySelectorAll('input[type="checkbox"]').length,
      updateRows: document.querySelectorAll('.update-row[role="status"]').length,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth
    })`);
    return value.text.includes("进入你的 BizHub") && value.passwords ? value : null;
  }, "desktop_account_flow_initial_ui_missing");
  if (initial.passwords !== 1 || initial.remember !== 1 || initial.updateRows !== 1 || initial.overflow > 2) {
    fail("desktop_account_flow_initial_boundary_invalid");
  }
  if (initial.text.includes("开始本地设置")) fail("desktop_account_flow_separate_local_entry_present");
  if (!initial.text.includes("第一次使用，创建本机企业")) fail("desktop_account_flow_local_create_entry_missing");
  if (!initial.text.includes("先看看样板")) fail("desktop_account_flow_guest_entry_missing");
  const defaultPreferences = await evaluate(cdp, "window.bizhubDesktop.getPreferences()");
  if (
    defaultPreferences.theme !== "system"
    || defaultPreferences.density !== "standard"
    || defaultPreferences.zoomPercent !== 100
    || defaultPreferences.closeBehavior !== "background"
    || defaultPreferences.launchAtLogin !== false
    || defaultPreferences.automaticUpdates !== true
  ) fail("desktop_account_flow_default_preferences_invalid");
  await evaluate(cdp, "window.bizhubDesktop.updatePreferences({ theme: 'light' })");
  await waitFor(async () => (await evaluate(cdp, "document.documentElement.dataset.theme")) === "light",
    "desktop_account_flow_light_theme_not_applied");
  await evaluate(cdp, "window.bizhubDesktop.updatePreferences({ theme: 'dark', density: 'compact' })");
  await waitFor(async () => {
    const value = await evaluate(cdp, `({
      theme: document.documentElement.dataset.theme,
      density: document.documentElement.dataset.density
    })`);
    return value.theme === "dark" && value.density === "compact";
  }, "desktop_account_flow_preferences_not_applied");
  const directoryRequestsBeforeGuest = directoryRequests.length;
  if (!await clickButton(cdp, "先看看样板")) fail("desktop_account_flow_guest_entry_not_clickable");
  const guestState = await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    if (value.guestDemoStatus === "error" || value.status === "error") {
      throw new Error(value.error || value.localError || "desktop_guest_demo_unknown_error");
    }
    return value.mode === "guest" && value.status === "connected" ? value : null;
  }, "desktop_account_flow_guest_not_connected", 60_000).catch(async (error) => {
    const current = await evaluate(cdp, "window.bizhubDesktop.getState()").catch(() => null);
    throw new Error(`${error.message}:${JSON.stringify(current)}`);
  });
  if (
    directoryRequests.length !== directoryRequestsBeforeGuest
    || guestState.guestDemoStatus !== "ready"
    || guestState.guestDemoReadback?.overview?.parties !== 4
    || guestState.guestDemoReadback?.overview?.procurement_orders !== 2
    || guestState.guestDemoReadback?.overview?.sales_orders !== 2
    || guestState.guestDemoReadback?.overview?.inventory_movements !== 3
  ) {
    fail("desktop_account_flow_guest_boundary_invalid");
  }
  await assertLocalInstanceMissing("desktop_account_flow_guest_created_formal_local_instance");
  await stat(path.join(userDataRoot, "guest-demo", "local-instance", "instance.json"));
  {
    const guestWorkspace = await localWorkspaceCdpClient();
    let lastGuestPage = null;
    const product = await waitFor(async () => {
      const value = await evaluate(guestWorkspace, `({
        text: document.body.innerText,
        title: document.querySelector("h1")?.textContent?.trim() || "",
        settingsTagged: document.querySelectorAll('nav button[data-page="settings"]').length,
        visibleNav: [...document.querySelectorAll("nav button")]
          .filter((item) => getComputedStyle(item).display !== "none")
          .map((item) => item.textContent.trim())
      })`);
      lastGuestPage = { url: await evaluate(guestWorkspace, "location.href"), title: value.title, text: value.text.slice(0, 400) };
      return value.title === "经营概览" && value.text.includes("星河新材料样板间") ? value : null;
    }, "desktop_account_flow_guest_product_missing").catch((error) => {
      fail(error instanceof Error ? error.message : String(error), JSON.stringify(lastGuestPage));
    });
    if (
      !product.visibleNav.includes("基础资料")
      || !product.visibleNav.includes("采购")
      || !product.visibleNav.includes("销售")
      || !product.visibleNav.includes("库存")
      || product.settingsTagged !== 1
      || product.visibleNav.includes("设置")
    ) {
      fail("desktop_account_flow_guest_product_invalid");
    }
    const guestPreferenceWrite = await evaluate(guestWorkspace, `window.bizhubLocalDesktop
      .updatePreferences({ theme: "light" })
      .then(() => ({ accepted: true, error: "" }))
      .catch((error) => ({ accepted: false, error: String(error?.message || error) }))`);
    const guestPreferences = await evaluate(
      guestWorkspace,
      "window.bizhubLocalDesktop.getPreferences()",
    );
    guestWorkspace.close();
    if (
      guestPreferenceWrite.accepted
      || !guestPreferenceWrite.error.includes("desktop_guest_demo_preferences_not_available")
      || guestPreferences.theme !== "dark"
    ) {
      fail("desktop_account_flow_guest_preferences_write_not_rejected");
    }
  }
  const guestChrome = await evaluate(cdp, "document.body.innerText");
  if (
    !guestChrome.includes("游客样板间")
    || !guestChrome.includes("退出样板间或彻底退出应用后自动重置；关闭窗口只进入后台。")
  ) {
    fail("desktop_account_flow_guest_banner_missing");
  }

  const guestWindowBefore = process.platform === "darwin"
    ? await waitForWindowVisibility(true, "desktop_account_flow_guest_native_window_missing") : null;
  await evaluate(cdp, "window.bizhubDesktop.hideWindowForSmoke()");
  await waitForWindowVisibility(false,
    "desktop_account_flow_guest_window_not_hidden_in_background");
  const guestPageWhenHidden = await evaluate(cdp, "document.visibilityState");
  const guestBackgroundState = await evaluate(cdp, "window.bizhubDesktop.getState()");
  await stat(path.join(userDataRoot, "guest-demo", "local-instance", "instance.json"));
  if (
    guestBackgroundState.mode !== "guest"
    || guestBackgroundState.status !== "connected"
    || guestBackgroundState.guestDemoStatus !== "ready"
  ) {
    fail("desktop_account_flow_guest_background_session_not_retained");
  }
  await evaluate(cdp, "window.bizhubDesktop.restoreWindowForSmoke()");
  const guestWindowRestored = await waitForWindowVisibility(true,
    "desktop_account_flow_guest_window_not_restored");
  recordNativeWindowRoundtrip("guest", guestWindowBefore, guestWindowRestored, guestPageWhenHidden);
  const guestRestoredState = await evaluate(cdp, "window.bizhubDesktop.getState()");
  if (guestRestoredState.mode !== "guest" || guestRestoredState.status !== "connected") {
    fail("desktop_account_flow_guest_background_restore_invalid");
  }

  await evaluate(cdp, "window.bizhubDesktop.switchAccount()");
  await waitFor(async () => (await evaluate(cdp, "document.body.innerText")).includes("进入你的 BizHub"),
    "desktop_account_flow_guest_exit_not_returned");
  try {
    await stat(path.join(userDataRoot, "guest-demo"));
    fail("desktop_account_flow_guest_data_not_reset");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  if (directoryRequests.length !== directoryRequestsBeforeGuest) {
    fail("desktop_account_flow_guest_contacted_directory");
  }

  if (!await clickButton(cdp, "先看看样板")) fail("desktop_account_flow_guest_restart_entry_not_clickable");
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.mode === "guest" && value.status === "connected" ? value : null;
  }, "desktop_account_flow_guest_restart_not_connected", 60_000);
  await stat(path.join(userDataRoot, "guest-demo", "local-instance", "instance.json"));
  await quitDesktopProcess();
  try {
    await stat(path.join(userDataRoot, "guest-demo"));
    fail("desktop_account_flow_guest_data_survived_quit");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  await launchDesktopProcess();
  await waitFor(async () => (await evaluate(cdp, "document.body.innerText")).includes("进入你的 BizHub"),
    "desktop_account_flow_guest_restart_initial_ui_missing");
  const restartedPreferences = await evaluate(cdp, "window.bizhubDesktop.getPreferences()");
  if (
    restartedPreferences.theme !== "dark"
    || restartedPreferences.effectiveTheme !== "dark"
    || restartedPreferences.density !== "compact"
    || await evaluate(cdp, "document.documentElement.dataset.theme") !== "dark"
  ) fail("desktop_account_flow_preferences_not_persisted");
  try {
    await stat(path.join(userDataRoot, "guest-demo"));
    fail("desktop_account_flow_guest_data_reappeared_after_restart");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }

  const directoryRequestsBeforeDirectLocal = directoryRequests.length;
  if (!await clickButton(cdp, "第一次使用，创建本机企业")) {
    fail("desktop_account_flow_local_create_entry_not_clickable");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, `({
      text: document.body.innerText,
      companyFields: [...document.querySelectorAll("input")]
        .filter((item) => item.placeholder.includes("绿光")).length
    })`);
    return value.text.includes("创建我的本机企业") && value.companyFields === 1 ? value : null;
  }, "desktop_account_flow_direct_local_setup_missing");
  if (directoryRequests.length !== directoryRequestsBeforeDirectLocal) {
    fail("desktop_account_flow_direct_local_setup_contacted_directory");
  }
  await assertLocalInstanceMissing("desktop_account_flow_direct_local_setup_created_instance_early");
  if (!await clickButton(cdp, "取消")) fail("desktop_account_flow_direct_local_cancel_missing");
  await waitFor(async () => {
    const value = await evaluate(cdp, `({
      companyFields: [...document.querySelectorAll("input")]
        .filter((item) => item.placeholder.includes("绿光")).length
    })`);
    return value.companyFields === 0 ? value : null;
  }, "desktop_account_flow_direct_local_cancel_failed");
  if (!await enterCredentials(cdp, "Charles.Example", "correct-cloud-password", false)) {
    fail("desktop_account_flow_credentials_input_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.mode === "cloud" && value.status === "connected" ? value : null;
  }, "desktop_account_flow_cloud_not_connected", 45_000);
  const connectedShell = await evaluate(cdp, `({
    shellBarVisible: document.querySelector(".shell-bar") !== null,
    startPageVisible: document.querySelector(".unified-start") !== null
  })`);
  if (connectedShell.shellBarVisible || connectedShell.startPageVisible) {
    fail("desktop_account_flow_cloud_chrome_not_removed");
  }
  if (
    directoryRequests.length !== 1
    || directoryRequests[0].includes("password")
    || cloudLoginRequests.length !== 1
    || workspaceFirstLoads.length !== 1 || workspaceFirstLoads[0] !== true
    || JSON.parse(cloudLoginRequests[0]).pwd !== "correct-cloud-password"
    || JSON.parse(cloudLoginRequests[0]).usr !== "synthetic.operator@example.invalid"
  ) {
    fail("desktop_account_flow_credential_routing_invalid");
  }
  const firstDescriptorExpiresAt = issuedWorkspaceExpiries[0];
  if (!Number.isSafeInteger(firstDescriptorExpiresAt)) {
    fail("desktop_account_flow_descriptor_expiry_missing");
  }
  {
    const workspaceCdp = await workspaceCdpClient();
    const state = await evaluate(workspaceCdp, `(async () => ({
      boot: await fetch("/api/method/bizhub_erp.api.desktop_boot").then((response) => response.status),
      token: localStorage.getItem("token"),
      desktopInfo: await window.bizhubDesktop?.getInfo()
    }))()`);
    workspaceCdp.close();
    if (
      state.boot !== 200
      || state.token !== null
      || state.desktopInfo?.schemaVersion !== "bizhub.desktop-cloud-info.v1"
      || state.desktopInfo?.mode !== "cloud"
      || state.desktopInfo?.appVersion !== packageJson.version
    ) {
      fail("desktop_account_flow_direct_login_not_ready");
    }
  }

  const directoryRequestsBeforeBackgroundRestore = directoryRequests.length;
  const cloudLoginRequestsBeforeBackgroundRestore = cloudLoginRequests.length;
  const cloudWindowBefore = process.platform === "darwin"
    ? await waitForWindowVisibility(true, "desktop_account_flow_cloud_native_window_missing") : null;
  await evaluate(cdp, "window.bizhubDesktop.hideWindowForSmoke()");
  await waitForWindowVisibility(false,
    "desktop_account_flow_window_not_hidden_in_background");
  const cloudPageWhenHidden = await evaluate(cdp, "document.visibilityState");
  if (!await workspaceTargetPresent()) {
    fail("desktop_account_flow_workspace_destroyed_in_background");
  }
  await evaluate(cdp, "window.bizhubDesktop.restoreWindowForSmoke()");
  const cloudWindowRestored = await waitForWindowVisibility(true,
    "desktop_account_flow_background_window_not_restored");
  recordNativeWindowRoundtrip("cloud", cloudWindowBefore, cloudWindowRestored, cloudPageWhenHidden);
  const backgroundRestoredState = await evaluate(cdp, "window.bizhubDesktop.getState()");
  if (
    backgroundRestoredState.mode !== "cloud"
    || backgroundRestoredState.status !== "connected"
    || directoryRequests.length !== directoryRequestsBeforeBackgroundRestore
    || cloudLoginRequests.length !== cloudLoginRequestsBeforeBackgroundRestore
    || !await workspaceTargetPresent()
  ) {
    fail("desktop_account_flow_background_session_not_retained");
  }

  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: 960,
    height: 720,
    deviceScaleFactor: 1,
    mobile: false,
  });
  const compactOverflow = await evaluate(
    cdp,
    "document.documentElement.scrollWidth - document.documentElement.clientWidth",
  );
  if (compactOverflow > 2) fail("desktop_account_flow_compact_overflow");
  await cdp.send("Emulation.clearDeviceMetricsOverride");

  await new Promise((resolve) => setTimeout(
    resolve,
    Math.max(0, firstDescriptorExpiresAt + 750 - Date.now()),
  ));
  const connectedAfterDescriptorExpiry = await evaluate(cdp, "window.bizhubDesktop.getState()");
  if (
    connectedAfterDescriptorExpiry.mode !== "cloud"
    || connectedAfterDescriptorExpiry.status !== "connected"
    || !await workspaceTargetPresent()
  ) {
    fail("desktop_account_flow_connected_workspace_expired_with_descriptor");
  }
  await evaluate(cdp, "window.bizhubDesktop.disconnectWorkspace()");
  await evaluate(
    cdp,
    'window.bizhubDesktop.connectEnterpriseWorkspace("synthetic-enterprise")',
  );
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.error === "profile_expired" ? value : null;
  }, "desktop_account_flow_expired_descriptor_reconnect_not_rejected");
  if (await workspaceTargetPresent()) {
    fail("desktop_account_flow_expired_descriptor_reopened_workspace");
  }
  await evaluate(cdp, "window.bizhubDesktop.switchAccount()");
  const savedCloudBeforeFreshLogin = JSON.parse(await readFile(savedAccountsPath, "utf8"))
    .accounts.find((account) => account.accountId === "charles.example");
  if (!savedCloudBeforeFreshLogin) {
    fail("desktop_account_flow_saved_cloud_account_missing_before_fresh_login");
  }
  if (!await enterCredentials(cdp, "Charles.Example", "correct-cloud-password", false)) {
    fail("desktop_account_flow_fresh_descriptor_input_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.mode === "cloud" && value.status === "connected" ? value : null;
  }, "desktop_account_flow_fresh_descriptor_not_connected", 45_000);
  await waitFor(async () => {
    const saved = JSON.parse(await readFile(savedAccountsPath, "utf8"));
    const account = saved.accounts.find((item) => item.accountId === "charles.example");
    return account && account.savedAt !== savedCloudBeforeFreshLogin.savedAt ? account : null;
  }, "desktop_account_flow_fresh_login_account_not_persisted");
  if (
    issuedWorkspaceExpiries.length < 2
    || issuedWorkspaceExpiries[1] <= firstDescriptorExpiresAt
  ) {
    fail("desktop_account_flow_fresh_descriptor_not_issued");
  }
  await evaluate(cdp, "window.bizhubDesktop.disconnectWorkspace()");
  await evaluate(cdp, "window.bizhubDesktop.switchAccount()");

  const directoryRequestsBeforeSavedCloudLocal = directoryRequests.length;
  const savedCloudAccountBeforeExpand = await evaluate(
    cdp,
    'document.querySelector(\'input[autocomplete="username"]\')?.value || ""',
  );
  if (!await clickButton(cdp, "第一次使用，创建本机企业")) {
    fail("desktop_account_flow_saved_cloud_local_create_entry_missing");
  }
  const savedCloudLocalSetup = await waitFor(async () => {
    const value = await evaluate(cdp, `({
      username: document.querySelector('input[autocomplete="username"]')?.value || "",
      text: document.body.innerText
    })`);
    return value.text.includes("确认前会先检查这个账号是否已有企业空间") ? value : null;
  }, "desktop_account_flow_saved_cloud_local_setup_missing");
  if (savedCloudLocalSetup.username !== savedCloudAccountBeforeExpand) {
    fail("desktop_account_flow_saved_cloud_account_changed_on_expand");
  }
  if (directoryRequests.length !== directoryRequestsBeforeSavedCloudLocal) {
    fail("desktop_account_flow_saved_cloud_local_setup_contacted_directory");
  }
  const savedCloudBytesBeforeRejectedCreate = await readFile(savedAccountsPath, "utf8");
  if (!await submitLocalCreation(
    cdp,
    "charles.example",
    "synthetic local password",
    "Cloud Name Collision",
  )) {
    fail("desktop_account_flow_cloud_account_local_submit_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.localError === "desktop_local_creation_cloud_account_exists" ? value : null;
  }, "desktop_account_flow_cloud_account_local_create_not_rejected");
  if (directoryRequests.length !== directoryRequestsBeforeSavedCloudLocal + 1) {
    fail("desktop_account_flow_cloud_account_local_create_lookup_missing");
  }
  const savedCloudBytesAfterRejectedCreate = await readFile(savedAccountsPath, "utf8");
  if (savedCloudBytesAfterRejectedCreate !== savedCloudBytesBeforeRejectedCreate) {
    fail("desktop_account_flow_rejected_local_create_changed_saved_cloud_account");
  }
  await assertLocalInstanceMissing("desktop_account_flow_cloud_account_created_local_instance");
  if (!await clickButton(cdp, "取消")) fail("desktop_account_flow_saved_cloud_local_cancel_missing");

  if (!await clickButton(cdp, "第一次使用，创建本机企业")) {
    fail("desktop_account_flow_registered_local_create_entry_missing");
  }
  const directoryRequestsBeforeRegisteredCreate = directoryRequests.length;
  if (!await submitLocalCreation(
    cdp,
    "known.empty",
    "synthetic local password",
    "Registered Without Workspace",
  )) {
    fail("desktop_account_flow_registered_local_submit_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.localError === "desktop_local_creation_account_registered" ? value : null;
  }, "desktop_account_flow_registered_local_create_not_rejected");
  if (directoryRequests.length !== directoryRequestsBeforeRegisteredCreate + 1) {
    fail("desktop_account_flow_registered_local_create_lookup_missing");
  }
  await assertLocalInstanceMissing("desktop_account_flow_registered_account_created_local_instance");
  if (!await clickButton(cdp, "取消")) fail("desktop_account_flow_registered_local_cancel_missing");

  if (!await clickButton(cdp, "第一次使用，创建本机企业")) {
    fail("desktop_account_flow_network_error_local_create_entry_missing");
  }
  const directoryRequestsBeforeNetworkErrorCreate = directoryRequests.length;
  if (!await submitLocalCreation(
    cdp,
    "network.error",
    "synthetic local password",
    "Network Failure",
  )) {
    fail("desktop_account_flow_network_error_local_submit_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.localError === "desktop_account_directory_unreachable" ? value : null;
  }, "desktop_account_flow_network_error_local_create_not_rejected");
  if (directoryRequests.length !== directoryRequestsBeforeNetworkErrorCreate + 1) {
    fail("desktop_account_flow_network_error_local_create_lookup_missing");
  }
  await assertLocalInstanceMissing("desktop_account_flow_network_error_created_local_instance");
  if (!await clickButton(cdp, "取消")) fail("desktop_account_flow_network_error_local_cancel_missing");

  const cloudLoginsBeforeNoWorkspace = cloudLoginRequests.length;
  if (!await enterCredentials(cdp, "known.empty", "not-sent", false)) {
    fail("desktop_account_flow_empty_input_missing");
  }
  const empty = await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.error === "desktop_account_no_workspace" ? value : null;
  }, "desktop_account_flow_empty_state_missing");
  if (
    empty.canCreateLocal !== false
    || cloudLoginRequests.length !== cloudLoginsBeforeNoWorkspace
  ) {
    fail("desktop_account_flow_empty_fallback_invalid");
  }
  await evaluate(cdp, "window.bizhubDesktop.switchAccount()");
  if (!await enterCredentials(cdp, "unknown.account", "not-sent", false)) {
    fail("desktop_account_flow_unknown_input_missing");
  }
  const unknown = await waitFor(async () => {
    const value = await evaluate(cdp, `(async () => ({
      state: await window.bizhubDesktop.getState(),
      text: document.body.innerText
    }))()`);
    const resolved = value.state;
    return resolved.canCreateLocal && value.text.includes("创建我的本机企业")
      ? { ...resolved, text: value.text }
      : null;
  }, "desktop_account_flow_unknown_state_missing");
  if (
    unknown.pendingLocalAccountId !== "unknown.account"
    || cloudLoginRequests.length !== cloudLoginsBeforeNoWorkspace
  ) {
    fail("desktop_account_flow_unknown_fallback_invalid");
  }
  await assertLocalInstanceMissing("desktop_account_flow_unknown_created_local_instance");
  const setup = await waitFor(async () => {
    const value = await evaluate(cdp, `({
      text: document.body.innerText,
      username: document.querySelector('input[autocomplete="username"]')?.value || "",
      companyFields: [...document.querySelectorAll("input")].filter((item) => item.placeholder.includes("绿光")).length
    })`);
    return value.text.includes("创建我的本机企业") && value.companyFields === 1 ? value : null;
  }, "desktop_account_flow_local_setup_missing");
  if (setup.username !== "unknown.account") fail("desktop_account_flow_local_username_not_carried");

  if (rememberedSessionSmokeSupported) {
    await stopDesktopProcess();
    await launchDesktopProcess();
    await waitFor(async () => await evaluate(cdp, 'Boolean(document.querySelector("input[type=password]"))'),
      "desktop_account_flow_restart_initial_ui_missing");
    if (!await enterCredentials(cdp, "synthetic.operator@example.invalid", "correct-cloud-password", true)) {
      fail("desktop_account_flow_remembered_login_input_missing");
    }
    await waitFor(async () => {
      const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
      return value.mode === "cloud" && value.status === "connected" && value.rememberedLoginAvailable
        ? value
        : null;
    }, "desktop_account_flow_remembered_login_not_connected", 45_000);
    const rememberedSessionPath = path.join(userDataRoot, "saved-accounts.v3.json");
    const rememberedSessionBytes = await readFile(rememberedSessionPath, "utf8");
    if (
      !rememberedSessionBytes.includes("charles.example")
      || rememberedSessionBytes.includes(syntheticSid)
      || !rememberedSessionBytes.includes("bizhub.desktop-encrypted-session.v1")
      || rememberedSessionBytes.includes("correct-cloud-password")
    ) {
      fail("desktop_account_flow_remembered_session_invalid");
    }
    {
      const workspaceCdp = await workspaceCdpClient();
      const beforeRestart = await evaluate(workspaceCdp, `(async () => {
        const renewed = await fetch("/api/method/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ usr: "synthetic.operator@example.invalid", pwd: "correct-cloud-password" }),
        });
        document.cookie = "w1_session=remembered; Max-Age=3600; Secure; SameSite=Lax";
        localStorage.setItem("w1_session", "remembered");
        return {
          cookie: document.cookie,
          storage: localStorage.getItem("w1_session"),
          cache: await fetch("/cache-marker").then((response) => response.text()),
          renewed: renewed.ok,
        };
      })()`);
      workspaceCdp.close();
      if (!beforeRestart.cookie.includes("w1_session=remembered") || beforeRestart.storage !== "remembered" || !beforeRestart.renewed) {
        fail("desktop_account_flow_restart_marker_missing");
      }
    }
    await waitFor(async () => (await readFile(rememberedSessionPath, "utf8")) !== rememberedSessionBytes,
      "desktop_account_flow_workspace_relogin_not_saved");
    const cacheRequestsBeforeRestart = cacheMarkerRequests;
    const directoryRequestsBeforeAutoLogin = directoryRequests.length;
    const cloudLoginRequestsBeforeAutoLogin = cloudLoginRequests.length;
    const workspaceLoadsBeforeAutoLogin = workspaceFirstLoads.length;
    await quitDesktopProcess();
    await launchDesktopProcess();
    await waitFor(async () => {
      const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
      return value.mode === "cloud" && value.status === "connected" && value.autoLoginStatus === "connected"
        ? value
        : null;
    }, "desktop_account_flow_auto_login_not_connected", 45_000);
    if (
      directoryRequests.length !== directoryRequestsBeforeAutoLogin + 1
      || cloudLoginRequests.length !== cloudLoginRequestsBeforeAutoLogin
      || workspaceFirstLoads.length !== workspaceLoadsBeforeAutoLogin + 1
      || workspaceFirstLoads.at(-1) !== true
    ) {
      fail("desktop_account_flow_auto_login_did_not_reuse_token");
    }
    {
      const workspaceCdp = await workspaceCdpClient();
      const restartedSession = await evaluate(workspaceCdp, `(async () => ({
        cookie: document.cookie,
        storage: localStorage.getItem("w1_session"),
        boot: await fetch("/api/method/bizhub_erp.api.desktop_boot").then((response) => response.status),
        cache: await fetch("/cache-marker").then((response) => response.text()),
      }))()`);
      workspaceCdp.close();
      if (
        !restartedSession.cookie.includes("w1_session=remembered")
        || restartedSession.storage !== "remembered"
        || restartedSession.boot !== 200
        || cacheMarkerRequests !== cacheRequestsBeforeRestart
      ) {
        fail("desktop_account_flow_cross_restart_auto_login_invalid", JSON.stringify({
          cookieRetained: restartedSession.cookie.includes("w1_session=remembered"),
          storageRetained: restartedSession.storage === "remembered",
          bootStatus: restartedSession.boot,
          cacheRequests: cacheMarkerRequests - cacheRequestsBeforeRestart,
        }));
      }
    }
    if (directoryRequests.some((body) => body.includes("password"))) {
      fail("desktop_account_flow_directory_credential_leak_after_restart");
    }
    {
      const workspaceCdp = await workspaceCdpClient();
      const clicked = await evaluate(workspaceCdp, `(() => {
        const button = document.getElementById("workspace-logout");
        if (!button) return false;
        button.click();
        return true;
      })()`);
      workspaceCdp.close();
      if (!clicked) fail("desktop_account_flow_workspace_logout_control_missing");
    }
    await waitFor(async () => (await evaluate(cdp, "window.bizhubDesktop.getState()")).mode === "none",
      "desktop_account_flow_workspace_logout_not_returned");
    const signedOutSavedAccounts = JSON.parse(await readFile(rememberedSessionPath, "utf8"));
    const signedOutAccount = signedOutSavedAccounts.accounts.find(
      (account) => account.accountId === "charles.example",
    );
    if (!signedOutAccount || signedOutAccount.session !== null) {
      fail("desktop_account_flow_forget_did_not_clear_session");
    }
    if (cloudLogoutRequests !== 1) {
      fail("desktop_account_flow_cloud_logout_missing");
    }
    if (!await enterCredentials(cdp, "Charles.Example", "correct-cloud-password", false)) {
      fail("desktop_account_flow_signed_out_login_input_missing");
    }
    await waitFor(async () => (await evaluate(cdp, "window.bizhubDesktop.getState()")).status === "connected",
      "desktop_account_flow_signed_out_login_not_connected");
    const workspaceCdp = await workspaceCdpClient();
    const afterLogout = await evaluate(workspaceCdp, `(async () => ({
      cookie: document.cookie,
      storage: localStorage.getItem("w1_session"),
      cache: await fetch("/cache-marker").then((response) => response.text()),
    }))()`);
    workspaceCdp.close();
    if (afterLogout.cookie.includes("w1_session=") || afterLogout.storage !== null
      || cacheMarkerRequests !== cacheRequestsBeforeRestart + 1) {
      fail("desktop_account_flow_workspace_logout_did_not_clear_storage_and_cache");
    }
    await evaluate(cdp, "window.bizhubDesktop.switchAccount()");
  } else {
    await evaluate(cdp, "window.bizhubDesktop.switchAccount()");
    await waitFor(async () => (await evaluate(cdp, "document.body.innerText")).includes("进入你的 BizHub"),
      "desktop_account_flow_packaged_macos_login_reset_missing");
  }

  const directoryRequestsBeforeConfirmedLocal = directoryRequests.length;
  if (!await clickButton(cdp, "第一次使用，创建本机企业")) {
    fail("desktop_account_flow_confirmed_local_create_entry_missing");
  }
  if (!await submitLocalCreation(
    cdp,
    "unknown.account",
    "synthetic local password",
    "Confirmed Local Company",
  )) {
    fail("desktop_account_flow_confirmed_local_submit_missing");
  }
  await waitFor(async () => {
    const value = await evaluate(cdp, "window.bizhubDesktop.getState()");
    return value.mode === "local" && value.status === "connected" ? value : null;
  }, "desktop_account_flow_confirmed_not_found_local_not_created", 45_000);
  if (directoryRequests.length !== directoryRequestsBeforeConfirmedLocal + 1) {
    fail("desktop_account_flow_confirmed_local_create_lookup_missing");
  }
  await stat(path.join(userDataRoot, "local-instance", "instance.json"));
  const savedAfterLocalCreate = JSON.parse(await readFile(savedAccountsPath, "utf8"));
  const preservedCloudAccount = savedAfterLocalCreate.accounts.find(
    (account) => account.accountId === "charles.example",
  );
  const createdLocalAccount = savedAfterLocalCreate.accounts.find(
    (account) => account.accountId === "unknown.account",
  );
  if (
    preservedCloudAccount?.mode !== "cloud"
    || preservedCloudAccount.session !== null
    || createdLocalAccount?.mode !== "local"
  ) {
    fail("desktop_account_flow_confirmed_local_saved_account_boundary_invalid");
  }
  const stoppedLocalState = await evaluate(cdp, "window.bizhubDesktop.stopLocal()");
  if (
    stoppedLocalState.mode !== "none"
    || stoppedLocalState.status !== "idle"
    || stoppedLocalState.localStatus !== "stopped"
  ) {
    fail("desktop_account_flow_confirmed_local_runtime_not_stopped");
  }
  if (await workspaceTargetPresent()) {
    fail("desktop_account_flow_confirmed_local_workspace_not_closed");
  }

  process.stdout.write(`${JSON.stringify({
    status: "passed",
    shell_route: "bizhub-shell://app/",
    account_screen_password_fields: 1,
    unified_account_password_submit: true,
    account_directory_requests: directoryRequests.length,
    account_directory_passwords: 0,
    signed_cloud_workspaces: 1,
    desktop_preferences_persisted: true,
    desktop_light_dark_theme_applied: true,
    guest_demo_without_credentials: true,
    guest_demo_directory_requests: 0,
    guest_demo_owner_seed_readback: true,
    guest_device_preferences_write_rejected: true,
    guest_demo_close_to_background_session_retained: true,
    guest_demo_reset_after_exit: true,
    guest_demo_reset_after_quit_restart: true,
    guest_demo_formal_local_instances_created: 0,
    cloud_password_logins: cloudLoginRequests.length,
    cloud_workspace_connected: true,
    cloud_settings_bridge_connected: true,
    descriptor_ttl_ms: descriptorTtlMs,
    connected_workspace_survived_descriptor_expiry: true,
    expired_descriptor_reconnect_rejected: true,
    fresh_descriptor_requery_reconnected: true,
    cloud_account_local_instances_created: 0,
    known_account_without_workspace_local_instances_created: 0,
    network_error_local_instances_created: 0,
    unconfirmed_unknown_account_local_instances_created: 0,
    confirmed_not_found_local_instances_created: 1,
    final_local_create_directory_lookup: true,
    saved_cloud_account_preserved: true,
    confirmed_local_runtime_stopped: true,
    local_setup_form_reached: true,
    remembered_password_fields: 0,
    remembered_session_token_saved: rememberedSessionSmokeSupported,
    remembered_session_ciphertext_saved: rememberedSessionSmokeSupported,
    remembered_session_auto_connected: rememberedSessionSmokeSupported,
    auto_login_reused_token_without_password: rememberedSessionSmokeSupported,
    forget_clears_session_token: rememberedSessionSmokeSupported,
    forget_revokes_cloud_session: rememberedSessionSmokeSupported,
    cloud_workspace_hides_desktop_chrome: true,
    workspace_logout_clears_desktop_session: rememberedSessionSmokeSupported,
    close_to_background_session_retained: true,
    same_process_restores_background_window: true,
    native_window_roundtrips: nativeWindowRoundtrips,
    windows_tray_background_supported: true,
    cross_restart_cloud_cache_retained: rememberedSessionSmokeSupported,
    cloud_logout_clears_cookie_storage_and_cache: rememberedSessionSmokeSupported,
    remembered_login_test_skipped: !rememberedSessionSmokeSupported,
    cloud_session_persistent: true,
    packaged: Boolean(packagedExecutable),
    viewports: ["1280x820", "960x720"],
  })}\n`);
} catch (error) {
  fail(
    error instanceof Error ? error.message : "desktop_account_flow_smoke_failed",
    `electron_exit=${child?.exitCode ?? "pending"};signal=${child?.signalCode ?? "none"};stderr=${desktopStderr}`,
  );
} finally {
  try {
    if (displayActivity?.pid && displayActivity.exitCode === null) {
      const exited = new Promise((resolve) => displayActivity.once("exit", resolve));
      displayActivity.kill();
      await exited;
    }
    await stopDesktopProcess();
    if (directoryServer) await new Promise((resolve) => directoryServer.close(resolve));
    if (process.platform !== "darwin" && packagedTrustStore && originalPackagedTrustStore) {
      await writeFile(packagedTrustStore, originalPackagedTrustStore);
    }
    if (process.platform !== "darwin" && packagedAccountDirectory && originalPackagedAccountDirectory) {
      await writeFile(packagedAccountDirectory, originalPackagedAccountDirectory);
    }
    if (macosFixture) await assertMacosSmokeUnchanged(macosFixture);
  } finally {
    await rm(temporaryRoot, {
      recursive: true,
      force: true,
      maxRetries: process.platform === "win32" ? 10 : 0,
      retryDelay: 200,
    });
  }
}
