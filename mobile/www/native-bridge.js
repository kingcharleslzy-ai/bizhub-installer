import { base64ToBytes, normalizeWorkspaceOrigin } from "./workspace-discovery.js";
import {
  VOICE_SAMPLE_RATE,
  WARM_HOLD_MS,
  VoiceStreamSession,
  downsampleFloat32ToInt16Pcm,
} from "./voice-ring-buffer.js";
import {
  LOCAL_SHELL_ORIGINS,
  authenticateWorkspaceSession,
  buildWorkspaceMobileUrl,
  evaluateNavigationAndBridgePolicy,
  extractCanonicalOrigin,
} from "./workspace-session.js";

const STORAGE_ORIGIN_KEY = "bizhub.mobile.workspace_origin";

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

function resolveDefaultLocalShellOrigin(platform, win) {
  const bootLocal = win?.__BIZHUB_NATIVE_BOOT__?.localShellOrigin;
  if (typeof bootLocal === "string" && bootLocal) {
    return bootLocal;
  }
  const currentHref = win?.location?.href;
  if (typeof currentHref === "string") {
    const currentOrigin = extractCanonicalOrigin(currentHref);
    if (
      currentOrigin === LOCAL_SHELL_ORIGINS.ios
      || currentOrigin === LOCAL_SHELL_ORIGINS.android
      || currentOrigin === LOCAL_SHELL_ORIGINS.harmonyos
      || currentOrigin?.startsWith("http://127.0.0.1")
      || currentOrigin?.startsWith("http://localhost")
    ) {
      return currentOrigin;
    }
  }
  return LOCAL_SHELL_ORIGINS[platform] || LOCAL_SHELL_ORIGINS.ios;
}

function createWebAudioFallbackVoice({ onHaptic, win = globalThis.window, warmHoldMs = WARM_HOLD_MS }) {
  let mediaStream = null;
  let audioContext = null;
  let sourceNode = null;
  let processorNode = null;

  async function teardownHardware() {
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
  }

  const session = new VoiceStreamSession({
    onHaptic,
    warmHoldMs,
    onAutoRelease: () => {
      void teardownHardware();
    },
  });

  async function ensureHardwareOpen() {
    if (mediaStream && audioContext) {
      return true;
    }
    const getUserMedia = win?.navigator?.mediaDevices?.getUserMedia;
    const AudioCtx = win?.AudioContext || win?.webkitAudioContext;
    if (typeof getUserMedia !== "function" || typeof AudioCtx !== "function") {
      // Headless test / preview environment without physical mic hardware
      return true;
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
      processorNode.onaudioprocess = (event) => {
        const floatSamples = event.inputBuffer.getChannelData(0);
        const pcm = downsampleFloat32ToInt16Pcm(floatSamples, audioContext.sampleRate, VOICE_SAMPLE_RATE);
        session.feedPcm(pcm);
      };
      sourceNode.connect(processorNode);
      processorNode.connect(audioContext.destination);
      return true;
    } catch {
      session.release();
      await teardownHardware();
      return false;
    }
  }

  return {
    async start(onPcmChunk, onLevel) {
      if (typeof onPcmChunk !== "function") {
        throw new Error("voice_on_pcm_chunk_required");
      }
      const ok = await ensureHardwareOpen();
      if (!ok) {
        throw new Error("voice_permission_denied");
      }
      session.start(onPcmChunk, onLevel);
    },
    async stop() {
      session.stop();
    },
    async release() {
      session.release();
      await teardownHardware();
    },
    __feedSyntheticPcm(pcmBytes) {
      session.feedPcm(pcmBytes);
    },
    __getCaptureState() {
      return session.state;
    },
  };
}

export function createBizHubNativeBridge({
  win = globalThis.window,
  appVersion = "0.1.0",
  localShellOrigin,
  boundWorkspaceOrigin,
  warmHoldMs = WARM_HOLD_MS,
  fetchImpl,
  onWorkspaceSwitched,
} = {}) {
  const boot = win?.__BIZHUB_NATIVE_BOOT__ || {};
  const platform = detectNativePlatform(win);
  const resolvedVersion = boot.appVersion || appVersion;
  const effectiveLocalOrigin = localShellOrigin || resolveDefaultLocalShellOrigin(platform, win);

  const directNativeCall = typeof win?.__bizhubNativeCall === "function" ? win.__bizhubNativeCall : null;
  const capPlugin = win?.Capacitor?.Plugins?.BizHubNative || null;
  const harmonyProxy = win?.__bizhubHarmonyProxy || null;

  let cachedOrigin = "";
  const savedWorkspaceCandidate = boundWorkspaceOrigin ?? boot.workspaceOrigin;
  if (typeof savedWorkspaceCandidate === "string" && savedWorkspaceCandidate) {
    try {
      cachedOrigin = normalizeWorkspaceOrigin(savedWorkspaceCandidate);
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

  // Enforce strict single-origin allowlist whenever window.location.href is present
  let isLocalShell = true;
  if (typeof win?.location?.href === "string" && win.location.href) {
    const policy = evaluateNavigationAndBridgePolicy(win.location.href, {
      localShellOrigin: effectiveLocalOrigin,
      boundWorkspaceOrigin: cachedOrigin,
    });
    if (!policy.trustedBridge) {
      return null;
    }
    isLocalShell = policy.kind === "local-shell";
  }

  let activeVoiceListener = null;
  let directVoiceCallback = null;
  let harmonyVoiceCallback = null;
  const switchedListeners = new Set();
  if (typeof onWorkspaceSwitched === "function") {
    switchedListeners.add(onWorkspaceSwitched);
  }

  function triggerHaptic(style = "light") {
    const normalized = style === "medium" || style === "warning" ? style : "light";
    if (directNativeCall) {
      void Promise.resolve(directNativeCall("haptic", { style: normalized })).catch(() => {});
      return;
    }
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
  if (directNativeCall) {
    if (win) {
      win.__onBizHubNativeVoiceChunk = (pcmBase64, rms) => {
        if (!directVoiceCallback || !pcmBase64) return;
        const chunk = arrayBufferFromBase64(pcmBase64);
        directVoiceCallback.onPcmChunk(chunk);
        if (directVoiceCallback.onLevel) {
          directVoiceCallback.onLevel(Number(rms ?? 0));
        }
      };
    }
    voiceBridge = {
      async start(onPcmChunk, onLevel) {
        if (typeof onPcmChunk !== "function") {
          throw new Error("voice_on_pcm_chunk_required");
        }
        directVoiceCallback = {
          onPcmChunk,
          onLevel: typeof onLevel === "function" ? onLevel : null,
        };
        try {
          await directNativeCall("voiceStart", {});
        } catch (err) {
          directVoiceCallback = null;
          throw err;
        }
      },
      async stop() {
        try {
          await directNativeCall("voiceStop", {});
        } finally {
          directVoiceCallback = null;
        }
      },
      async release() {
        directVoiceCallback = null;
        await directNativeCall("voiceRelease", {});
      },
    };
  } else if (capPlugin) {
    voiceBridge = {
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
        try {
          await capPlugin.voiceStart();
        } catch (err) {
          if (activeVoiceListener) {
            try { await activeVoiceListener.remove(); } catch {}
            activeVoiceListener = null;
          }
          throw err;
        }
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
      async start(onPcmChunk, onLevel) {
        if (typeof onPcmChunk !== "function") {
          throw new Error("voice_on_pcm_chunk_required");
        }
        harmonyVoiceCallback = {
          onPcmChunk,
          onLevel: typeof onLevel === "function" ? onLevel : null,
        };
        try {
          await Promise.resolve(harmonyProxy.voiceStart());
        } catch (err) {
          harmonyVoiceCallback = null;
          throw err;
        }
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
    voiceBridge = createWebAudioFallbackVoice({ onHaptic: triggerHaptic, win, warmHoldMs });
  }

  // Immediate hardware mic release on page hide / tab switch / screen lock
  if (win?.document && typeof win.document.addEventListener === "function") {
    win.document.addEventListener("visibilitychange", () => {
      if (win.document.visibilityState === "hidden" || win.document.hidden) {
        void voiceBridge.release?.().catch?.(() => {});
      }
    });
  }
  if (win && typeof win.addEventListener === "function") {
    win.addEventListener("pagehide", () => {
      void voiceBridge.release?.().catch?.(() => {});
    });
  }

  const hasNativeDirectoryRelay = Boolean(
    directNativeCall
    || capPlugin?.resolveAccountDirectory
    || harmonyProxy?.resolveAccountDirectory,
  );

  const bridge = {
    platform,
    appVersion: resolvedVersion,
    getWorkspaceOrigin() {
      return cachedOrigin;
    },
    async setWorkspaceOrigin(origin) {
      const next = origin ? normalizeWorkspaceOrigin(origin) : "";
      if (directNativeCall) {
        await directNativeCall("setWorkspaceOrigin", { origin: next });
      } else if (capPlugin?.setWorkspaceOrigin) {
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
    async loginWorkspace({ origin, accountId, password }) {
      const cleanOrigin = normalizeWorkspaceOrigin(origin);
      const cleanUser = typeof accountId === "string" ? accountId.trim() : "";
      if (directNativeCall) {
        const res = await directNativeCall("loginWorkspace", {
          origin: cleanOrigin,
          accountId: cleanUser,
          password,
        });
        if (res?.ok) {
          cachedOrigin = cleanOrigin;
        }
        return res;
      }
      if (capPlugin?.loginWorkspace) {
        const res = await capPlugin.loginWorkspace({
          origin: cleanOrigin,
          accountId: cleanUser,
          password,
        });
        if (res?.ok) {
          cachedOrigin = cleanOrigin;
        }
        return res;
      }
      if (harmonyProxy?.loginWorkspace) {
        const raw = await Promise.resolve(harmonyProxy.loginWorkspace(cleanOrigin, cleanUser, password));
        const res = typeof raw === "string" ? JSON.parse(raw) : raw;
        if (res?.ok) {
          cachedOrigin = cleanOrigin;
        }
        return res;
      }

      const authRes = await authenticateWorkspaceSession({
        origin: cleanOrigin,
        accountId: cleanUser,
        password,
        fetchImpl: fetchImpl || win?.fetch?.bind(win) || globalThis.fetch,
      });
      if (!authRes.ok) {
        return authRes;
      }
      await bridge.setWorkspaceOrigin(cleanOrigin);
      return authRes;
    },
    async reconnectWorkspace() {
      if (!cachedOrigin) return { ok: false };
      if (directNativeCall) {
        return await directNativeCall("reconnectWorkspace", { origin: cachedOrigin });
      }
      if (capPlugin?.reconnectWorkspace) {
        return await capPlugin.reconnectWorkspace({ origin: cachedOrigin });
      }
      if (harmonyProxy?.reconnectWorkspace) {
        await Promise.resolve(harmonyProxy.reconnectWorkspace());
        return { ok: true };
      }
      if (win?.location?.assign) {
        win.location.assign(buildWorkspaceMobileUrl(cachedOrigin));
      }
      return { ok: true };
    },
    haptic(style = "light") {
      triggerHaptic(style);
    },
    async switchWorkspace() {
      try { await voiceBridge.release?.(); } catch {}
      cachedOrigin = "";
      try { win?.localStorage?.removeItem?.(STORAGE_ORIGIN_KEY); } catch {}
      if (directNativeCall) {
        await directNativeCall("switchWorkspace", {});
      } else if (capPlugin?.switchWorkspace) {
        await capPlugin.switchWorkspace();
      } else if (harmonyProxy?.switchWorkspace) {
        await Promise.resolve(harmonyProxy.switchWorkspace());
      }
      for (const listener of switchedListeners) {
        try { listener(); } catch {}
      }
    },
    __addWorkspaceSwitchedListener(fn) {
      if (typeof fn === "function") switchedListeners.add(fn);
    },
    voice: voiceBridge,
  };

  if (isLocalShell && hasNativeDirectoryRelay) {
    bridge.resolveAccountDirectory = async ({ url = "", body = "" } = {}) => {
      if (!isLocalShell) {
        const denied = new Error("native_bridge_origin_denied");
        denied.code = "native_bridge_origin_denied";
        throw denied;
      }
      const targetUrl = typeof url === "string" ? url.trim() : "";
      const bodyText = typeof body === "string" ? body : JSON.stringify(body ?? {});
      if (directNativeCall) {
        return await directNativeCall("resolveAccountDirectory", { url: targetUrl, body: bodyText });
      }
      if (capPlugin?.resolveAccountDirectory) {
        return await capPlugin.resolveAccountDirectory({ url: targetUrl, body: bodyText });
      }
      const raw = await Promise.resolve(harmonyProxy.resolveAccountDirectory(targetUrl, bodyText));
      const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
      if (!parsed || parsed.ok === false) {
        const code = parsed?.errorCode || "desktop_account_directory_unreachable";
        const err = new Error(code);
        err.code = code;
        throw err;
      }
      return {
        status: Number(parsed.status ?? 0),
        bodyText: typeof parsed.bodyText === "string" ? parsed.bodyText : "",
      };
    };
  }

  return bridge;
}

export function installBizHubNativeBridge(win = globalThis.window, options = {}) {
  if (!win) return createBizHubNativeBridge({ win, ...options });

  // Always check single-origin allowlist first when window.location.href is present
  if (typeof win?.location?.href === "string" && win.location.href) {
    const platform = detectNativePlatform(win);
    const effectiveLocalOrigin = options.localShellOrigin || resolveDefaultLocalShellOrigin(platform, win);
    const candidateBound = options.boundWorkspaceOrigin
      ?? win.__BIZHUB_NATIVE_BOOT__?.workspaceOrigin
      ?? win.BizHubNativeBridge?.getWorkspaceOrigin?.()
      ?? "";
    const policy = evaluateNavigationAndBridgePolicy(win.location.href, {
      localShellOrigin: effectiveLocalOrigin,
      boundWorkspaceOrigin: candidateBound,
    });
    if (!policy.trustedBridge) {
      try { delete win.BizHubNativeBridge; } catch { win.BizHubNativeBridge = undefined; }
      return null;
    }
  }

  if (win.BizHubNativeBridge && !options.forceReplace) {
    if (typeof options.onWorkspaceSwitched === "function") {
      win.BizHubNativeBridge.__addWorkspaceSwitchedListener?.(options.onWorkspaceSwitched);
    }
    return win.BizHubNativeBridge;
  }

  const bridge = createBizHubNativeBridge({ win, ...options });
  if (bridge) {
    win.BizHubNativeBridge = bridge;
  }
  return bridge;
}
