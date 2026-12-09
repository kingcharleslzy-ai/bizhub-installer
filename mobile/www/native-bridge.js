import { base64ToBytes, normalizeWorkspaceOrigin } from "./workspace-discovery.js";
import {
  VOICE_SAMPLE_RATE,
  VoiceStreamSession,
  downsampleFloat32ToInt16Pcm,
} from "./voice-ring-buffer.js";

const STORAGE_ORIGIN_KEY = "bizhub.mobile.workspace_origin";
const STORAGE_TOKEN_KEY = "bizhub.mobile.auth_token";

export function detectNativePlatform(win = globalThis.window) {
  const explicit = win?.__BIZHUB_NATIVE_BOOT__?.platform;
  if (explicit === "ios" || explicit === "android" || explicit === "harmonyos") {
    return explicit;
  }
  if (win?.__bizhubHarmonyProxy) {
    return "harmonyos";
  }
  const capPlatform = win?.Capacitor?.getPlatform?.();
  if (capPlatform === "ios" || capPlatform === "android") {
    return capPlatform;
  }
  const ua = String(win?.navigator?.userAgent || "").toLowerCase();
  if (ua.includes("arkweb") || ua.includes("openharmony") || ua.includes("harmonyos")) {
    // HarmonyOS NEXT uses ArkWeb without Android token; HarmonyOS 4.x runs Android APK
    if (!ua.includes("android")) return "harmonyos";
    return "android";
  }
  if (/iphone|ipad|ipod/.test(ua)) return "ios";
  if (/android/.test(ua)) return "android";
  return "ios";
}

function arrayBufferFromBase64(b64) {
  const bytes = base64ToBytes(b64);
  return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
}

function createWebAudioFallbackVoice({ onHaptic, win = globalThis.window }) {
  const session = new VoiceStreamSession({ onHaptic });
  let mediaStream = null;
  let audioContext = null;
  let sourceNode = null;
  let processorNode = null;
  let visibilityHandler = null;

  async function teardownHardware() {
    session.release();
    if (processorNode) {
      try { processorNode.disconnect(); } catch {}
      processorNode.onaudioprocess = null;
      processorNode = null;
    }
    if (sourceNode) {
      try { sourceNode.disconnect(); } catch {}
      sourceNode = null;
    }
    if (audioContext) {
      try { await audioContext.close(); } catch {}
      audioContext = null;
    }
    if (mediaStream) {
      for (const track of mediaStream.getTracks()) {
        try { track.stop(); } catch {}
      }
      mediaStream = null;
    }
    if (visibilityHandler && win?.document) {
      win.document.removeEventListener("visibilitychange", visibilityHandler);
      visibilityHandler = null;
    }
  }

  return {
    async warmup() {
      if (session.state !== "idle") return { ok: true };
      const getUserMedia = win?.navigator?.mediaDevices?.getUserMedia;
      const AudioCtx = win?.AudioContext || win?.webkitAudioContext;
      if (typeof getUserMedia !== "function" || typeof AudioCtx !== "function") {
        // Headless test / preview environment without physical mic hardware: enter warmed software ring buffer
        return session.warmup();
      }
      try {
        mediaStream = await getUserMedia.call(win.navigator.mediaDevices, {
          audio: {
            channelCount: 1,
            sampleRate: VOICE_SAMPLE_RATE,
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
          video: false,
        });
        audioContext = new AudioCtx({ sampleRate: VOICE_SAMPLE_RATE });
        sourceNode = audioContext.createMediaStreamSource(mediaStream);
        processorNode = audioContext.createScriptProcessor(1024, 1, 1);
        session.warmup();
        processorNode.onaudioprocess = (event) => {
          const floatSamples = event.inputBuffer.getChannelData(0);
          const pcm = downsampleFloat32ToInt16Pcm(floatSamples, audioContext.sampleRate, VOICE_SAMPLE_RATE);
          session.feedPcm(pcm);
        };
        sourceNode.connect(processorNode);
        processorNode.connect(audioContext.destination);

        if (win?.document && !visibilityHandler) {
          visibilityHandler = () => {
            if (win.document.visibilityState === "hidden") {
              void teardownHardware();
            }
          };
          win.document.addEventListener("visibilitychange", visibilityHandler);
        }
        return { ok: true };
      } catch {
        await teardownHardware();
        return { ok: false };
      }
    },
    async start(onPcmChunk, onLevel) {
      if (session.state === "idle") {
        const res = await this.warmup();
        if (!res.ok) throw new Error("voice_permission_denied");
      }
      session.start(onPcmChunk, onLevel);
    },
    async stop() {
      session.stop();
    },
    async release() {
      await teardownHardware();
    },
    // Exposed for deterministic diagnostics/tests in browser preview
    __feedSyntheticPcm(pcmBytes) {
      session.feedPcm(pcmBytes);
    },
  };
}

export function createBizHubNativeBridge({
  win = globalThis.window,
  appVersion = "0.1.0",
  onWorkspaceSwitched,
} = {}) {
  const boot = win?.__BIZHUB_NATIVE_BOOT__ || {};
  const platform = detectNativePlatform(win);
  const resolvedVersion = boot.appVersion || appVersion;

  const capPlugin = win?.Capacitor?.Plugins?.BizHubNative || null;
  const harmonyProxy = win?.__bizhubHarmonyProxy || null;

  let cachedOrigin = "";
  if (typeof boot.workspaceOrigin === "string" && boot.workspaceOrigin) {
    try {
      cachedOrigin = normalizeWorkspaceOrigin(boot.workspaceOrigin);
    } catch {
      cachedOrigin = "";
    }
  } else {
    try {
      const saved = win?.localStorage?.getItem?.(STORAGE_ORIGIN_KEY) || "";
      cachedOrigin = saved ? normalizeWorkspaceOrigin(saved) : "";
    } catch {
      cachedOrigin = "";
    }
  }

  let memoryAuthToken = null;
  let activeVoiceListener = null;
  let harmonyVoiceCallback = null;

  function triggerHaptic(style = "light") {
    const normalized = style === "medium" || style === "warning" ? style : "light";
    if (capPlugin?.haptic) {
      void Promise.resolve(capPlugin.haptic({ style: normalized })).catch(() => {});
      return;
    }
    if (harmonyProxy?.haptic) {
      try { harmonyProxy.haptic(normalized); } catch {}
      return;
    }
    if (win?.navigator?.vibrate) {
      const pattern = normalized === "warning" ? [18, 40, 24] : normalized === "medium" ? 18 : 10;
      try { win.navigator.vibrate(pattern); } catch {}
    }
  }

  let voiceBridge;
  if (capPlugin) {
    voiceBridge = {
      async warmup() {
        const res = await capPlugin.voiceWarmup();
        return { ok: Boolean(res?.ok) };
      },
      async start(onPcmChunk, onLevel) {
        if (typeof onPcmChunk !== "function") {
          throw new Error("voice_on_pcm_chunk_required");
        }
        if (activeVoiceListener) {
          try { await activeVoiceListener.remove(); } catch {}
          activeVoiceListener = null;
        }
        activeVoiceListener = await capPlugin.addListener("voicePcmChunk", (event) => {
          if (!event?.pcmBase64) return;
          const chunk = arrayBufferFromBase64(event.pcmBase64);
          onPcmChunk(chunk);
          if (typeof onLevel === "function") {
            onLevel(Number(event.rms ?? 0));
          }
        });
        await capPlugin.voiceStart();
      },
      async stop() {
        try {
          await capPlugin.voiceStop();
        } finally {
          if (activeVoiceListener) {
            try { await activeVoiceListener.remove(); } catch {}
            activeVoiceListener = null;
          }
        }
      },
      async release() {
        try {
          await capPlugin.voiceRelease();
        } finally {
          if (activeVoiceListener) {
            try { await activeVoiceListener.remove(); } catch {}
            activeVoiceListener = null;
          }
        }
      },
    };
  } else if (harmonyProxy) {
    if (win) {
      win.__onBizHubHarmonyVoiceChunk = (pcmBase64, rms) => {
        if (!harmonyVoiceCallback || !pcmBase64) return;
        const chunk = arrayBufferFromBase64(pcmBase64);
        harmonyVoiceCallback.onPcmChunk(chunk);
        if (harmonyVoiceCallback.onLevel) {
          harmonyVoiceCallback.onLevel(Number(rms ?? 0));
        }
      };
    }
    voiceBridge = {
      async warmup() {
        const ok = await Promise.resolve(harmonyProxy.voiceWarmup());
        return { ok: Boolean(ok) };
      },
      async start(onPcmChunk, onLevel) {
        if (typeof onPcmChunk !== "function") {
          throw new Error("voice_on_pcm_chunk_required");
        }
        harmonyVoiceCallback = {
          onPcmChunk,
          onLevel: typeof onLevel === "function" ? onLevel : null,
        };
        await Promise.resolve(harmonyProxy.voiceStart());
      },
      async stop() {
        try {
          await Promise.resolve(harmonyProxy.voiceStop());
        } finally {
          harmonyVoiceCallback = null;
        }
      },
      async release() {
        harmonyVoiceCallback = null;
        await Promise.resolve(harmonyProxy.voiceRelease());
      },
    };
  } else {
    voiceBridge = createWebAudioFallbackVoice({ onHaptic: triggerHaptic, win });
  }

  const bridge = {
    platform,
    appVersion: resolvedVersion,
    getWorkspaceOrigin() {
      return cachedOrigin;
    },
    async setWorkspaceOrigin(origin) {
      const next = origin ? normalizeWorkspaceOrigin(origin) : "";
      if (capPlugin?.setWorkspaceOrigin) {
        await capPlugin.setWorkspaceOrigin({ origin: next });
      } else if (harmonyProxy?.setWorkspaceOrigin) {
        await Promise.resolve(harmonyProxy.setWorkspaceOrigin(next));
      }
      cachedOrigin = next;
      try {
        if (next) win?.localStorage?.setItem?.(STORAGE_ORIGIN_KEY, next);
        else win?.localStorage?.removeItem?.(STORAGE_ORIGIN_KEY);
      } catch {}
    },
    async getAuthToken() {
      if (capPlugin?.getAuthToken) {
        const res = await capPlugin.getAuthToken();
        return typeof res?.token === "string" && res.token ? res.token : null;
      }
      if (harmonyProxy?.getAuthToken) {
        const token = await Promise.resolve(harmonyProxy.getAuthToken());
        return typeof token === "string" && token ? token : null;
      }
      try {
        const stored = win?.sessionStorage?.getItem?.(STORAGE_TOKEN_KEY);
        if (typeof stored === "string" && stored) return stored;
      } catch {}
      return memoryAuthToken;
    },
    async setAuthToken(token) {
      const clean = typeof token === "string" && token ? token : null;
      if (capPlugin?.setAuthToken) {
        await capPlugin.setAuthToken({ token: clean });
      } else if (harmonyProxy?.setAuthToken) {
        await Promise.resolve(harmonyProxy.setAuthToken(clean || ""));
      }
      memoryAuthToken = clean;
      try {
        if (clean) win?.sessionStorage?.setItem?.(STORAGE_TOKEN_KEY, clean);
        else win?.sessionStorage?.removeItem?.(STORAGE_TOKEN_KEY);
      } catch {}
    },
    haptic(style = "light") {
      triggerHaptic(style);
    },
    async switchWorkspace() {
      try { await voiceBridge.release?.(); } catch {}
      await bridge.setAuthToken(null);
      await bridge.setWorkspaceOrigin("");
      if (capPlugin?.switchWorkspace) {
        await capPlugin.switchWorkspace();
      } else if (harmonyProxy?.switchWorkspace) {
        await Promise.resolve(harmonyProxy.switchWorkspace());
      }
      if (typeof onWorkspaceSwitched === "function") {
        onWorkspaceSwitched();
      }
    },
    voice: voiceBridge,
  };

  return bridge;
}

export function installBizHubNativeBridge(win = globalThis.window, options = {}) {
  if (!win) return createBizHubNativeBridge({ win, ...options });
  if (win.BizHubNativeBridge && !options.forceReplace) {
    return win.BizHubNativeBridge;
  }
  const bridge = createBizHubNativeBridge({ win, ...options });
  win.BizHubNativeBridge = bridge;
  return bridge;
}
