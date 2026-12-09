import assert from "node:assert/strict";
import test from "node:test";
import { createBizHubNativeBridge, installBizHubNativeBridge } from "../src/native-bridge.js";
import {
  authenticateWorkspaceSession,
  evaluateNavigationAndBridgePolicy,
  extractSidFromSetCookieHeaders,
  friendlyError,
  isWorkspaceLogoutUrl,
} from "../src/workspace-session.js";

test("wires iOS/Android Capacitor and direct native bridge without mount-time voiceWarmup", async () => {
  let savedOrigin = "https://initial.example.com";
  const haptics = [];
  let switchedCount = 0;
  let releasedCount = 0;
  let listenerCb = null;
  const docListeners = new Map();

  const fakeCapPlugin = {
    async setWorkspaceOrigin({ origin }) {
      savedOrigin = origin;
      return { origin };
    },
    async haptic({ style }) {
      haptics.push(style);
    },
    async switchWorkspace() {
      savedOrigin = "";
    },
    async addListener(eventName, cb) {
      assert.equal(eventName, "voicePcmChunk");
      listenerCb = cb;
      return {
        async remove() {
          listenerCb = null;
        },
      };
    },
    async voiceStart() {
      const sampleChunk = Buffer.alloc(3_200, 7).toString("base64");
      listenerCb?.({ pcmBase64: sampleChunk, rms: 64, byteLength: 3_200 });
    },
    async voiceStop() {},
    async voiceRelease() {
      releasedCount += 1;
    },
  };

  const mockDocument = {
    visibilityState: "visible",
    addEventListener(type, fn) {
      docListeners.set(type, fn);
    },
  };

  const mockWindow = {
    location: { href: "capacitor://localhost/index.html" },
    document: mockDocument,
    __BIZHUB_NATIVE_BOOT__: {
      platform: "ios",
      appVersion: "0.1.0",
      localShellOrigin: "capacitor://localhost",
      workspaceOrigin: savedOrigin,
    },
    Capacitor: {
      getPlatform: () => "ios",
      Plugins: {
        BizHubNative: fakeCapPlugin,
      },
    },
  };

  const bridge = installBizHubNativeBridge(mockWindow, {
    onWorkspaceSwitched: () => {
      switchedCount += 1;
    },
  });

  assert.ok(bridge);
  assert.equal(bridge.platform, "ios");
  assert.equal(bridge.appVersion, "0.1.0");
  assert.equal(bridge.getWorkspaceOrigin(), "https://initial.example.com");
  assert.equal(bridge.voice.warmup, undefined, "Mount-time warmup must be completely removed");

  await bridge.setWorkspaceOrigin("https://enterprise.example.org/app/");
  assert.equal(bridge.getWorkspaceOrigin(), "https://enterprise.example.org");
  assert.equal(savedOrigin, "https://enterprise.example.org");

  bridge.haptic("warning");
  assert.deepEqual(haptics, ["warning"]);

  const chunks = [];
  const levels = [];
  await bridge.voice.start(
    (buf) => chunks.push(buf),
    (rms) => levels.push(rms),
  );
  assert.equal(chunks.length, 1);
  assert.equal(chunks[0].byteLength, 3_200);
  assert.deepEqual(levels, [64]);
  await bridge.voice.stop();
  assert.equal(listenerCb, null);

  // Hiding document / entering background immediately triggers voice.release()
  mockDocument.visibilityState = "hidden";
  docListeners.get("visibilitychange")?.();
  assert.equal(releasedCount, 1);

  await bridge.switchWorkspace();
  assert.equal(bridge.getWorkspaceOrigin(), "");
  assert.equal(switchedCount, 1);
  assert.equal(releasedCount, 2);
});

test("wires HarmonyOS NEXT ArkWeb proxy contract identically without voiceWarmup", async () => {
  let harmonyOrigin = "";
  const harmonyWindow = {
    location: { href: "resource://rawfile/www/index.html" },
    __bizhubHarmonyProxy: {
      setWorkspaceOrigin(o) { harmonyOrigin = o; },
      async loginWorkspace(origin, usr, pwd) {
        assert.equal(usr, "owner@company.example");
        assert.equal(pwd, "secret123");
        harmonyOrigin = origin;
        return JSON.stringify({
          ok: true,
          status: 200,
          origin,
          targetUrl: `${origin}/app/mobile`,
          user: usr,
          navigated: true,
        });
      },
      haptic() {},
      async switchWorkspace() { harmonyOrigin = ""; },
      async voiceStart() {
        const b64 = Buffer.alloc(3_200, 3).toString("base64");
        harmonyWindow.__onBizHubHarmonyVoiceChunk?.(b64, 42);
      },
      async voiceStop() {},
      async voiceRelease() {},
    },
  };

  const bridge = createBizHubNativeBridge({ win: harmonyWindow, appVersion: "0.1.0" });
  assert.equal(bridge.platform, "harmonyos");
  assert.equal(bridge.voice.warmup, undefined);

  const loginRes = await bridge.loginWorkspace({
    origin: "https://harmony.example.com",
    accountId: "owner@company.example",
    password: "secret123",
  });
  assert.equal(loginRes.ok, true);
  assert.equal(bridge.getWorkspaceOrigin(), "https://harmony.example.com");
  assert.equal(harmonyOrigin, "https://harmony.example.com");

  const received = [];
  await bridge.voice.start((chunk) => received.push(chunk));
  assert.equal(received.length, 1);
  assert.equal(received[0].byteLength, 3_200);
  await bridge.voice.stop();
  await bridge.switchWorkspace();
  assert.equal(bridge.getWorkspaceOrigin(), "");
});

test("login strictly rejects 500, network disconnect, 401/403, 429, Guest session, and malformed JSON without binding workspace", async () => {
  const origin = "https://bos.enterprise.example";

  const failureScenarios = [
    {
      name: "HTTP 500 on /api/method/login",
      fetchImpl: async () => new Response("Internal Server Error", { status: 500 }),
      expectedCode: "mobile_login_server_unreachable",
      expectedMessage: "无法连接该企业服务器，请检查网络或服务器状态",
    },
    {
      name: "Network disconnect / DNS failure",
      fetchImpl: async () => {
        throw new TypeError("fetch failed: ENOTFOUND");
      },
      expectedCode: "mobile_login_server_unreachable",
      expectedMessage: "无法连接该企业服务器，请检查网络或服务器状态",
    },
    {
      name: "HTTP 401 wrong credentials",
      fetchImpl: async () => new Response(JSON.stringify({ message: "Invalid login" }), { status: 401 }),
      expectedCode: "mobile_login_invalid_credentials",
      expectedMessage: "账号或密码不正确",
    },
    {
      name: "HTTP 403 forbidden",
      fetchImpl: async () => new Response(JSON.stringify({ message: "Forbidden" }), { status: 403 }),
      expectedCode: "mobile_login_invalid_credentials",
      expectedMessage: "账号或密码不正确",
    },
    {
      name: "HTTP 429 rate limited",
      fetchImpl: async () => new Response(JSON.stringify({ message: "Too Many Requests" }), { status: 429 }),
      expectedCode: "mobile_login_rate_limited",
      expectedMessage: "尝试次数过多，请稍后再试",
    },
    {
      name: "Login 200 but desktop_boot returns 502 Bad Gateway",
      fetchImpl: async (url) => {
        if (url.endsWith("/api/method/login")) {
          return new Response(JSON.stringify({ message: "Logged In" }), {
            status: 200,
            headers: { "set-cookie": "sid=valid_sid_123; Path=/; Secure; HttpOnly" },
          });
        }
        return new Response("Bad Gateway", { status: 502 });
      },
      expectedCode: "mobile_login_server_unreachable",
      expectedMessage: "无法连接该企业服务器，请检查网络或服务器状态",
    },
    {
      name: "Login 200 but desktop_boot returns Guest user",
      fetchImpl: async (url) => {
        if (url.endsWith("/api/method/login")) {
          return new Response(JSON.stringify({ message: "Logged In" }), {
            status: 200,
            headers: { "set-cookie": "sid=Guest; Path=/" },
          });
        }
        return new Response(JSON.stringify({ message: { user: "Guest" } }), { status: 200 });
      },
      expectedCode: "mobile_login_invalid_credentials",
      expectedMessage: "账号或密码不正确",
    },
    {
      name: "Login 200 HTML gateway page (malformed non-JSON)",
      fetchImpl: async () => new Response("<html>503 maintenance</html>", { status: 200 }),
      expectedCode: "mobile_login_server_unreachable",
      expectedMessage: "无法连接该企业服务器，请检查网络或服务器状态",
    },
  ];

  for (const scenario of failureScenarios) {
    let persistedOrigin = "";
    const win = {
      location: { href: "capacitor://localhost/index.html" },
      localStorage: {
        getItem: () => persistedOrigin,
        setItem: (_k, v) => { persistedOrigin = v; },
        removeItem: () => { persistedOrigin = ""; },
      },
    };
    const bridge = createBizHubNativeBridge({
      win,
      localShellOrigin: "capacitor://localhost",
      fetchImpl: scenario.fetchImpl,
    });

    const result = await bridge.loginWorkspace({
      origin,
      accountId: "user@enterprise.example",
      password: "wrong-or-failing-password",
    });

    assert.equal(result.ok, false, `Expected failure for ${scenario.name}`);
    assert.equal(result.errorCode, scenario.expectedCode, `Wrong errorCode for ${scenario.name}`);
    assert.equal(friendlyError(result.errorCode), scenario.expectedMessage, `Wrong Chinese prompt for ${scenario.name}`);
    assert.equal(bridge.getWorkspaceOrigin(), "", `Must NEVER bind workspace on ${scenario.name}`);
    assert.equal(persistedOrigin, "", `Must NEVER persist workspace origin on ${scenario.name}`);
  }

  // Positive control: 200 login + sid cookie + 200 desktop_boot non-Guest user binds workspace and points to /app/mobile
  let savedOrigin = "";
  let probeSawSidHeader = false;
  const okBridge = createBizHubNativeBridge({
    win: {
      location: { href: "capacitor://localhost/index.html" },
      localStorage: {
        getItem: () => savedOrigin,
        setItem: (_k, v) => { savedOrigin = v; },
        removeItem: () => { savedOrigin = ""; },
      },
    },
    localShellOrigin: "capacitor://localhost",
    fetchImpl: async (url, init) => {
      if (url === `${origin}/api/method/login`) {
        return new Response(JSON.stringify({ message: "Logged In", full_name: "张经理" }), {
          status: 200,
          headers: { "set-cookie": "sid=erp_live_sid_9988; Path=/; HttpOnly; Secure; SameSite=Lax" },
        });
      }
      if (url === `${origin}/api/method/bizhub_erp.api.desktop_boot`) {
        probeSawSidHeader = init?.headers?.Cookie === "sid=erp_live_sid_9988";
        return new Response(JSON.stringify({ message: { user: "manager@enterprise.example" } }), {
          status: 200,
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    },
  });

  const okRes = await okBridge.loginWorkspace({
    origin,
    accountId: "manager@enterprise.example",
    password: "correct-password",
  });
  assert.equal(okRes.ok, true);
  assert.equal(okRes.user, "manager@enterprise.example");
  assert.equal(okRes.accountName, "张经理");
  assert.equal(okRes.sid, "erp_live_sid_9988");
  assert.equal(okRes.targetUrl, "https://bos.enterprise.example/app/mobile");
  assert.equal(probeSawSidHeader, true);
  assert.equal(okBridge.getWorkspaceOrigin(), "https://bos.enterprise.example");
  assert.equal(savedOrigin, "https://bos.enterprise.example");

  // Also test extractSidFromSetCookieHeaders edge cases directly
  assert.equal(extractSidFromSetCookieHeaders("sid=Guest; Path=/"), null);
  assert.equal(extractSidFromSetCookieHeaders("sid=abc; Max-Age=0; Path=/"), null);
  assert.equal(
    extractSidFromSetCookieHeaders([
      "sid=Guest; Path=/",
      "system_user=yes; Path=/",
      "sid=real_session_42; Path=/; Secure; HttpOnly",
    ]),
    "real_session_42",
  );
  const directAuth = await authenticateWorkspaceSession({
    origin,
    accountId: "",
    password: "x",
  });
  assert.equal(directAuth.ok, false);
  assert.equal(directAuth.errorCode, "desktop_account_id_invalid");
});

test("enforces strict single-origin allowlist for BizHubNativeBridge and routes third-party origins to external browser", async () => {
  const bound = "https://bos.enterprise.example";

  // 1. Local neutral shells on all 3 platforms are trusted
  assert.equal(
    evaluateNavigationAndBridgePolicy("capacitor://localhost/index.html", {
      localShellOrigin: "capacitor://localhost",
      boundWorkspaceOrigin: bound,
    }).trustedBridge,
    true,
  );
  assert.equal(
    evaluateNavigationAndBridgePolicy("https://localhost/index.html", {
      localShellOrigin: "https://localhost",
      boundWorkspaceOrigin: bound,
    }).trustedBridge,
    true,
  );
  assert.equal(
    evaluateNavigationAndBridgePolicy("resource://rawfile/www/index.html", {
      localShellOrigin: "resource://rawfile",
      boundWorkspaceOrigin: bound,
    }).trustedBridge,
    true,
  );

  // 2. Exact bound enterprise HTTPS origin is trusted for in-app same-origin pages
  const boundDecision = evaluateNavigationAndBridgePolicy("https://bos.enterprise.example/app/mobile", {
    localShellOrigin: "capacitor://localhost",
    boundWorkspaceOrigin: bound,
  });
  assert.equal(boundDecision.trustedBridge, true);
  assert.equal(boundDecision.allowInAppNavigation, true);
  assert.equal(boundDecision.openInExternalBrowser, false);

  // 3. Third-party domains, subdomains, suffix spoofing, HTTP downgrades, and script URLs are strictly blocked from bridge
  for (const untrustedUrl of [
    "https://evil.example.com/phish",
    "https://other.enterprise.example/app/mobile",
    "https://bos.enterprise.example.attacker.com/app/mobile",
    "https://bos.enterprise.example:8443/app/mobile",
    "http://bos.enterprise.example/app/mobile",
  ]) {
    const decision = evaluateNavigationAndBridgePolicy(untrustedUrl, {
      localShellOrigin: "capacitor://localhost",
      boundWorkspaceOrigin: bound,
    });
    assert.equal(decision.trustedBridge, false, `Must deny bridge for ${untrustedUrl}`);
    assert.equal(decision.allowInAppNavigation, false, `Must block in-app load for ${untrustedUrl}`);
    assert.equal(decision.openInExternalBrowser, true, `External web link ${untrustedUrl} should open in system browser`);

    const untrustedWin = {
      location: { href: untrustedUrl },
      __BIZHUB_NATIVE_BOOT__: {
        platform: "ios",
        localShellOrigin: "capacitor://localhost",
        workspaceOrigin: bound,
      },
      BizHubNativeBridge: { leaked: true },
    };
    const installed = installBizHubNativeBridge(untrustedWin);
    assert.equal(installed, null, `installBizHubNativeBridge must return null on ${untrustedUrl}`);
    assert.equal(untrustedWin.BizHubNativeBridge, undefined, `Must strip any bridge on ${untrustedUrl}`);
  }

  for (const dangerousSchemeUrl of [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "https://user:pass@bos.enterprise.example/app/mobile",
  ]) {
    const decision = evaluateNavigationAndBridgePolicy(dangerousSchemeUrl, {
      localShellOrigin: "capacitor://localhost",
      boundWorkspaceOrigin: bound,
    });
    assert.equal(decision.trustedBridge, false);
    assert.equal(decision.allowInAppNavigation, false);
    assert.equal(decision.openInExternalBrowser, false);
  }

  // 4. Logout endpoint detection on bound enterprise origin
  assert.equal(isWorkspaceLogoutUrl("https://bos.enterprise.example/api/method/logout", bound), true);
  assert.equal(isWorkspaceLogoutUrl("/api/method/logout", bound), true);
  assert.equal(isWorkspaceLogoutUrl("https://evil.example.com/api/method/logout", bound), false);

  // 5. resolveAccountDirectory is ONLY exposed on localShellOrigin when native relay exists;
  //    enterprise pages do NOT expose resolveAccountDirectory, and pure browser environments leave it undefined (auto-fallback to fetch).
  let relayedArgs = null;
  const localShellWithNative = createBizHubNativeBridge({
    win: {
      location: { href: "capacitor://localhost/index.html" },
      __bizhubNativeCall: async (action, payload) => {
        if (action === "resolveAccountDirectory") {
          relayedArgs = payload;
          return { status: 200, bodyText: "{\"ok\":true}" };
        }
        return {};
      },
    },
    localShellOrigin: "capacitor://localhost",
    boundWorkspaceOrigin: bound,
  });
  assert.equal(typeof localShellWithNative.resolveAccountDirectory, "function");
  const relayRes = await localShellWithNative.resolveAccountDirectory({
    url: "https://directory.example/v1/desktop/workspaces/resolve",
    body: "{\"account_id\":\"alice\"}",
  });
  assert.equal(relayRes.status, 200);
  assert.equal(relayedArgs.url, "https://directory.example/v1/desktop/workspaces/resolve");

  const enterprisePageWithNative = createBizHubNativeBridge({
    win: {
      location: { href: "https://bos.enterprise.example/app/mobile" },
      __bizhubNativeCall: async () => ({ status: 200, bodyText: "{}" }),
    },
    localShellOrigin: "capacitor://localhost",
    boundWorkspaceOrigin: bound,
  });
  assert.ok(enterprisePageWithNative);
  assert.equal(
    enterprisePageWithNative.resolveAccountDirectory,
    undefined,
    "Bound enterprise page must NOT expose resolveAccountDirectory",
  );

  const pureBrowserLocalShell = createBizHubNativeBridge({
    win: {
      location: { href: "http://127.0.0.1:4173/index.html" },
    },
  });
  assert.equal(
    pureBrowserLocalShell.resolveAccountDirectory,
    undefined,
    "Pure browser environment without native bridge leaves resolveAccountDirectory undefined to auto-fallback to fetch",
  );
});
