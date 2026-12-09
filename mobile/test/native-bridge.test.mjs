import assert from "node:assert/strict";
import test from "node:test";
import { createBizHubNativeBridge, installBizHubNativeBridge } from "../src/native-bridge.js";

test("wires iOS and Android Capacitor BizHubNative plugin methods and PCM stream", async () => {
  let savedOrigin = "https://initial.example.com";
  let savedToken = "tok_initial";
  const haptics = [];
  let switchedCount = 0;
  let listenerCb = null;

  const fakeCapPlugin = {
    async setWorkspaceOrigin({ origin }) {
      savedOrigin = origin;
      return { origin };
    },
    async getAuthToken() {
      return { token: savedToken };
    },
    async setAuthToken({ token }) {
      savedToken = token;
    },
    async haptic({ style }) {
      haptics.push(style);
    },
    async switchWorkspace() {
      savedOrigin = "";
      savedToken = null;
    },
    async voiceWarmup() {
      return { ok: true };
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
    async voiceRelease() {},
  };

  const mockWindow = {
    __BIZHUB_NATIVE_BOOT__: {
      platform: "ios",
      appVersion: "0.1.0",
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

  assert.equal(bridge.platform, "ios");
  assert.equal(bridge.appVersion, "0.1.0");
  assert.equal(bridge.getWorkspaceOrigin(), "https://initial.example.com");

  await bridge.setWorkspaceOrigin("https://enterprise.example.org/app/");
  assert.equal(bridge.getWorkspaceOrigin(), "https://enterprise.example.org");
  assert.equal(savedOrigin, "https://enterprise.example.org");

  assert.equal(await bridge.getAuthToken(), "tok_initial");
  await bridge.setAuthToken("tok_updated");
  assert.equal(await bridge.getAuthToken(), "tok_updated");

  bridge.haptic("warning");
  assert.deepEqual(haptics, ["warning"]);

  const warm = await bridge.voice.warmup();
  assert.deepEqual(warm, { ok: true });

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

  await bridge.switchWorkspace();
  assert.equal(bridge.getWorkspaceOrigin(), "");
  assert.equal(await bridge.getAuthToken(), null);
  assert.equal(switchedCount, 1);
});

test("wires HarmonyOS NEXT ArkWeb proxy contract identically", async () => {
  let harmonyOrigin = "";
  let harmonyToken = "";
  const harmonyWindow = {
    __bizhubHarmonyProxy: {
      setWorkspaceOrigin(o) { harmonyOrigin = o; },
      getAuthToken() { return harmonyToken; },
      setAuthToken(t) { harmonyToken = t; },
      haptic() {},
      async switchWorkspace() { harmonyOrigin = ""; harmonyToken = ""; },
      async voiceWarmup() { return true; },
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
  await bridge.setWorkspaceOrigin("https://harmony.example.com");
  assert.equal(bridge.getWorkspaceOrigin(), "https://harmony.example.com");
  assert.equal(harmonyOrigin, "https://harmony.example.com");

  await bridge.setAuthToken("harmony_session");
  assert.equal(await bridge.getAuthToken(), "harmony_session");

  const received = [];
  await bridge.voice.start((chunk) => received.push(chunk));
  assert.equal(received.length, 1);
  assert.equal(received[0].byteLength, 3_200);
  await bridge.voice.stop();
  await bridge.switchWorkspace();
  assert.equal(bridge.getWorkspaceOrigin(), "");
});
