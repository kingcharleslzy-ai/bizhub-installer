import { webview } from '@kit.ArkWeb';
import { BizHubHarmonyBridge } from '../bridge/BizHubHarmonyBridge';

@Entry
@Component
struct Index {
  private webController: webview.WebviewController = new webview.WebviewController();
  private readonly bridgeProxy: BizHubHarmonyBridge = BizHubHarmonyBridge.shared();
  private ports: Array<webview.WebMessagePort> = [];
  @State private boundWorkspaceOrigin: string = '';
  @State private documentStartScripts: Array<ScriptItem> = [];

  aboutToAppear(): void {
    this.applyBoundOriginBindings(this.bridgeProxy.getBoundOriginForHost());
    this.bridgeProxy.setOnBoundOriginChanged((newOrigin: string) => {
      this.applyBoundOriginBindings(newOrigin);
    });
  }

  aboutToDisappear(): void {
    this.bridgeProxy.setOnBoundOriginChanged(undefined);
    this.bridgeProxy.voiceRelease();
  }

  private applyBoundOriginBindings(nextOrigin: string): void {
    const cleanOrigin = nextOrigin && nextOrigin.startsWith('https://') ? nextOrigin : '';
    this.boundWorkspaceOrigin = cleanOrigin;
    this.documentStartScripts = [
      {
        script: this.buildDocumentStartBootstrap(cleanOrigin),
        scriptRules: this.buildAllowedScriptRules(cleanOrigin)
      }
    ];
  }

  private buildAllowedScriptRules(boundOrigin: string): Array<string> {
    if (boundOrigin && boundOrigin.startsWith('https://')) {
      return ['resource://rawfile', boundOrigin];
    }
    return ['resource://rawfile'];
  }

  private buildDocumentStartBootstrap(boundOrigin: string): string {
    const escapedOrigin = JSON.stringify(boundOrigin || '');
    return `(function () {
      var localPrefix = "resource://rawfile/";
      var boundOrigin = ${escapedOrigin};
      var locHref = String((window.location && window.location.href) || "");
      var locOrigin = String((window.location && window.location.origin) || "");
      var isLocal = (locHref.indexOf(localPrefix) === 0);
      var isBound = Boolean(boundOrigin) && (locOrigin === boundOrigin);
      if (!isLocal && !isBound) {
        return;
      }

      window.__BIZHUB_NATIVE_BOOT__ = {
        platform: "harmonyos",
        appVersion: "0.1.0",
        localShellOrigin: "resource://rawfile",
        workspaceOrigin: boundOrigin
      };
      if (window.BizHubNativeBridge) return;
      var cachedOrigin = boundOrigin || "";
      var voiceHandler = null;
      var switchedCallbacks = [];
      function decodeBase64(b64) {
        var bin = atob(b64);
        var bytes = new Uint8Array(bin.length);
        for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        return bytes.buffer;
      }
      window.__onBizHubHarmonyVoiceChunk = function (pcmBase64, rms) {
        if (!voiceHandler || !pcmBase64) return;
        voiceHandler.onPcmChunk(decodeBase64(pcmBase64));
        if (voiceHandler.onLevel) voiceHandler.onLevel(Number(rms || 0));
      };
      window.BizHubNativeBridge = {
        platform: "harmonyos",
        appVersion: "0.1.0",
        getWorkspaceOrigin: function () { return cachedOrigin; },
        setWorkspaceOrigin: async function (origin) {
          var next = origin ? String(origin).trim() : "";
          if (window.__bizhubHarmonyProxy) window.__bizhubHarmonyProxy.setWorkspaceOrigin(next);
          cachedOrigin = next;
        },
        loginWorkspace: async function (params) {
          if (!window.__bizhubHarmonyProxy) return { ok: false, status: 0, errorCode: "native_bridge_unavailable" };
          var raw = await window.__bizhubHarmonyProxy.loginWorkspace(
            (params && params.origin) || "",
            (params && params.accountId) || "",
            (params && params.password) || ""
          );
          var res = (typeof raw === "string") ? JSON.parse(raw) : raw;
          if (res && res.ok && res.origin) cachedOrigin = res.origin;
          return res;
        },
        reconnectWorkspace: async function () {
          if (!window.__bizhubHarmonyProxy) return { ok: false };
          var ok = window.__bizhubHarmonyProxy.reconnectWorkspace();
          return { ok: Boolean(ok) };
        },
        haptic: function (style) {
          if (window.__bizhubHarmonyProxy) window.__bizhubHarmonyProxy.haptic(style || "light");
        },
        switchWorkspace: async function () {
          voiceHandler = null;
          cachedOrigin = "";
          if (window.__bizhubHarmonyProxy) await window.__bizhubHarmonyProxy.switchWorkspace();
          for (var i = 0; i < switchedCallbacks.length; i++) {
            try { switchedCallbacks[i](); } catch (_) {}
          }
          if (!isLocal) {
            window.location.replace("resource://rawfile/www/index.html");
          }
        },
        __addWorkspaceSwitchedListener: function (fn) {
          if (typeof fn === "function") switchedCallbacks.push(fn);
        },
        voice: {
          start: async function (onPcmChunk, onLevel) {
            if (typeof onPcmChunk !== "function") throw new Error("voice_on_pcm_chunk_required");
            voiceHandler = {
              onPcmChunk: onPcmChunk,
              onLevel: typeof onLevel === "function" ? onLevel : null
            };
            try {
              await window.__bizhubHarmonyProxy.voiceStart();
            } catch (e) {
              voiceHandler = null;
              throw e;
            }
          },
          stop: async function () {
            try {
              await window.__bizhubHarmonyProxy.voiceStop();
            } finally {
              voiceHandler = null;
            }
          },
          release: async function () {
            voiceHandler = null;
            await window.__bizhubHarmonyProxy.voiceRelease();
          }
        }
      };

      if (isLocal) {
        window.BizHubNativeBridge.resolveAccountDirectory = async function (params) {
          if (!window.__bizhubHarmonyProxy || !window.__bizhubHarmonyProxy.resolveAccountDirectory) {
            throw new Error("native_bridge_unavailable");
          }
          var p = params || {};
          var raw = await window.__bizhubHarmonyProxy.resolveAccountDirectory(
            p.url ? String(p.url) : "",
            typeof p.body === "string" ? p.body : JSON.stringify(p.body || {})
          );
          var res = (typeof raw === "string") ? JSON.parse(raw) : raw;
          if (!res || res.ok === false) {
            var code = (res && res.errorCode) || "desktop_account_directory_unreachable";
            var err = new Error(code);
            err.code = code;
            throw err;
          }
          return { status: Number(res.status || 0), bodyText: String(res.bodyText || "") };
        };
      }

      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "hidden") {
          window.BizHubNativeBridge.voice.release().catch(function () {});
        }
      });
      window.addEventListener("pagehide", function () {
        window.BizHubNativeBridge.voice.release().catch(function () {});
      });

      if (isBound) {
        function isLogoutEndpoint(inputUrl) {
          try {
            var u = new URL(String(inputUrl || ""), window.location.origin);
            return u.origin === boundOrigin && u.pathname === "/api/method/logout";
          } catch (_) {
            return false;
          }
        }
        var origFetch = window.fetch;
        if (typeof origFetch === "function") {
          window.fetch = function (input) {
            var target = (typeof input === "string") ? input : (input && input.url);
            var p = origFetch.apply(this, arguments);
            if (isLogoutEndpoint(target)) {
              Promise.resolve(p).finally(function () {
                window.BizHubNativeBridge.switchWorkspace().catch(function () {});
              });
            }
            return p;
          };
        }
      }
    })();`;
  }

  build() {
    Column() {
      Web({
        src: $rawfile('www/index.html'),
        controller: this.webController
      })
        .width('100%')
        .height('100%')
        .backgroundColor('#FFFFFF')
        .darkMode(WebDarkMode.Auto)
        .forceDarkAccess(false)
        .javaScriptAccess(true)
        .domStorageAccess(true)
        .fileAccess(false)
        .mixedMode(MixedMode.None)
        .javaScriptProxy({
          object: this.bridgeProxy,
          name: '__bizhubHarmonyProxy',
          methodList: [
            'getWorkspaceOrigin',
            'setWorkspaceOrigin',
            'resolveAccountDirectory',
            'loginWorkspace',
            'reconnectWorkspace',
            'haptic',
            'switchWorkspace',
            'voiceStart',
            'voiceStop',
            'voiceRelease'
          ],
          controller: this.webController
        })
        .javaScriptOnDocumentStart(this.documentStartScripts)
        .onControllerAttached(() => {
          this.bridgeProxy.attachWebController(this.webController, null);
          this.bridgeProxy.restoreSavedSessionOnBoot();
        })
        .onLoadIntercept((event) => {
          return this.bridgeProxy.shouldInterceptNavigation(event.data.getRequestUrl());
        })
        .onPageBegin(() => {
          this.bridgeProxy.voiceRelease();
          try {
            const currentOrigin = this.bridgeProxy.getBoundOriginForHost();
            const currentUrl = this.webController.getUrl();
            const isLocal = currentUrl.startsWith('resource://rawfile/');
            const isBound = currentOrigin.length > 0 && currentUrl.startsWith(currentOrigin);
            if (isLocal || isBound) {
              this.webController.runJavaScript(this.buildDocumentStartBootstrap(currentOrigin));
            }
          } catch (_) {
          }
        })
        .onPageEnd(() => {
          try {
            const currentOrigin = this.bridgeProxy.getBoundOriginForHost();
            const currentUrl = this.webController.getUrl();
            const isLocal = currentUrl.startsWith('resource://rawfile/');
            const isBound = currentOrigin.length > 0 && currentUrl.startsWith(currentOrigin);
            if (!isLocal && !isBound) {
              return;
            }
            this.ports = this.webController.createWebMessagePorts();
            if (this.ports.length >= 2) {
              this.bridgeProxy.attachWebController(this.webController, this.ports[1]);
              this.webController.postMessage(
                '__bizhub_voice_port__',
                [this.ports[0]],
                isBound ? currentOrigin : '*'
              );
            } else {
              this.bridgeProxy.attachWebController(this.webController, null);
            }
          } catch (_) {
            this.bridgeProxy.attachWebController(this.webController, null);
          }
        })
        .onErrorReceive((event) => {
          if (event.request.isMainFrame()) {
            this.bridgeProxy.handleMainFrameLoadError(event.request.getRequestUrl());
          }
        })
    }
    .width('100%')
    .height('100%')
    .backgroundColor('#FFFFFF')
  }
}
