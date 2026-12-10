import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createBizHubNativeBridge, installBizHubNativeBridge } from "../src/native-bridge.js";
import {
  buildWorkspaceMobileUrl,
  evaluateNavigationAndBridgePolicy,
  friendlyError,
  isWorkspaceLogoutUrl,
} from "../src/workspace-session.js";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(TEST_DIR, "..");

test("wires direct native bridge without capPlugin, loginWorkspace, or mount-time voiceWarmup", async () => {
  let savedOrigin = "https://initial.example.com";
  const haptics = [];
  let switchedCount = 0;
  let releasedCount = 0;
  let reconnected = false;
  const docListeners = new Map();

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
    __bizhubNativeCall: async (action, payload) => {
      if (action === "setWorkspaceOrigin") {
        savedOrigin = payload.origin;
        return { origin: savedOrigin };
      }
      if (action === "reconnectWorkspace") {
        reconnected = true;
        return { ok: true };
      }
      if (action === "haptic") {
        haptics.push(payload.style);
        return { ok: true };
      }
      if (action === "switchWorkspace") {
        savedOrigin = "";
        return { ok: true };
      }
      if (action === "voiceStart") {
        const sampleChunk = Buffer.alloc(3_200, 7).toString("base64");
        mockWindow.__onBizHubNativeVoiceChunk?.(sampleChunk, 64);
        return { ok: true };
      }
      if (action === "voiceStop") {
        return { ok: true };
      }
      if (action === "voiceRelease") {
        releasedCount += 1;
        return { ok: true };
      }
      throw new Error(`unexpected_action:${action}`);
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
  assert.equal(bridge.loginWorkspace, undefined, "Native username/password login must be removed");

  await bridge.setWorkspaceOrigin("https://enterprise.example.org/app/");
  assert.equal(bridge.getWorkspaceOrigin(), "https://enterprise.example.org");
  assert.equal(savedOrigin, "https://enterprise.example.org");
  assert.equal(buildWorkspaceMobileUrl(savedOrigin), "https://enterprise.example.org/app/mobile");

  const reconnectRes = await bridge.reconnectWorkspace();
  assert.equal(reconnectRes.ok, true);
  assert.equal(reconnected, true);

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

  // Hiding document / entering background immediately triggers voice.release()
  mockDocument.visibilityState = "hidden";
  docListeners.get("visibilitychange")?.();
  assert.equal(releasedCount, 1);

  await bridge.switchWorkspace();
  assert.equal(bridge.getWorkspaceOrigin(), "");
  assert.equal(switchedCount, 1);
  assert.equal(releasedCount, 2);
});

test("wires HarmonyOS NEXT ArkWeb proxy contract identically without loginWorkspace or voiceWarmup", async () => {
  let harmonyOrigin = "";
  const harmonyWindow = {
    location: { href: "resource://rawfile/www/index.html" },
    __bizhubHarmonyProxy: {
      async setWorkspaceOrigin(o) { harmonyOrigin = o; },
      reconnectWorkspace() { return Boolean(harmonyOrigin); },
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
  assert.equal(bridge.loginWorkspace, undefined);

  await bridge.setWorkspaceOrigin("https://harmony.example.com");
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

test("native shells refresh whitelist synchronously, drop dead dual-bridge/logout patches, and preserve core lifelines", async () => {
  const [androidMain, androidPlugin, iosVc, iosPlugin, harmonyIndex, harmonyBridge] = await Promise.all([
    readFile(path.join(MOBILE_ROOT, "android/app/src/main/java/com/bizhub/bos/mobile/MainActivity.kt"), "utf8"),
    readFile(path.join(MOBILE_ROOT, "android/app/src/main/java/com/bizhub/bos/mobile/BizHubNativePlugin.kt"), "utf8"),
    readFile(path.join(MOBILE_ROOT, "ios/App/App/BizHubBridgeViewController.swift"), "utf8"),
    readFile(path.join(MOBILE_ROOT, "ios/App/App/BizHubNativePlugin.swift"), "utf8"),
    readFile(path.join(MOBILE_ROOT, "harmonyos-next/entry/src/main/ets/pages/Index.ets"), "utf8"),
    readFile(path.join(MOBILE_ROOT, "harmonyos-next/entry/src/main/ets/bridge/BizHubHarmonyBridge.ets"), "utf8"),
  ]);

  // Synchronous whitelist refresh before replying to JS
  assert.ok(androidPlugin.includes("refreshAllowedBridgeBindingsSync()"));
  assert.ok(!androidMain.includes("if (documentStartScriptHandler != null ||"), "Android onPageStarted fallback must not be blocked");
  assert.ok(androidMain.includes("CookieManager.getInstance().flush()"), "Android onPause Cookie flush lifeline must be kept");
  assert.ok(androidMain.includes("if (!webMessageListenerInstalled"), "Android PR #101 register-once WebMessageListener must be kept");

  assert.ok(iosPlugin.includes("refreshUserScriptsOnMainSync()"));
  assert.ok(iosPlugin.includes("UserDefaults.standard"));
  assert.ok(iosPlugin.includes("shouldOverrideLoad("), "iOS single-origin navigation guard must be kept");

  assert.ok(harmonyBridge.includes("async setWorkspaceOrigin(origin: string): Promise<void>"));
  assert.ok(harmonyBridge.includes("await this.refreshHostBindingsBeforeNavigation(validated)"));
  assert.ok(harmonyIndex.includes("await window.__bizhubHarmonyProxy.setWorkspaceOrigin(next)"));

  // No dead dual-bridge, no 10Hz voicePcmChunk broadcasts, no fetch/XHR logout monkey-patch, no native password authenticator
  for (const [name, src] of [
    ["MainActivity.kt", androidMain],
    ["BizHubNativePlugin.kt", androidPlugin],
    ["BizHubBridgeViewController.swift", iosVc],
    ["BizHubNativePlugin.swift", iosPlugin],
    ["Index.ets", harmonyIndex],
    ["BizHubHarmonyBridge.ets", harmonyBridge],
  ]) {
    assert.ok(!src.includes("notifyListeners(\"voicePcmChunk\""), `${name} must not emit unused voicePcmChunk broadcasts`);
    assert.ok(!src.includes("isLogoutEndpoint"), `${name} must not monkey-patch enterprise window.fetch/XHR`);
    assert.ok(!src.includes("loginWorkspace"), `${name} must not retain native password login`);
    assert.ok(!src.includes("seedSessionCookie"), `${name} must not seed legacy workspace_sid cookies`);
  }
  assert.ok(!androidPlugin.includes("@PluginMethod"), "Android unused @PluginMethod wrappers must be removed");
  assert.ok(!androidPlugin.includes("BizHubKeystoreVault"), "Android AES keystore vault must be removed");
  assert.ok(!harmonyIndex.includes("createWebMessagePorts"), "HarmonyOS unused WebMessagePort must be removed");
  assert.ok(friendlyError("mobile_workspace_url_invalid").includes("https://"));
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
