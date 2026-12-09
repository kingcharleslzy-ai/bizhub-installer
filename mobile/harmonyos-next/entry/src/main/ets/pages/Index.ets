import { webview } from '@kit.ArkWeb';
import { BizHubHarmonyBridge } from '../bridge/BizHubHarmonyBridge';

@Entry
@Component
struct Index {
  private webController: webview.WebviewController = new webview.WebviewController();
  private readonly bridgeProxy: BizHubHarmonyBridge = BizHubHarmonyBridge.shared();
  private ports: Array<webview.WebMessagePort> = [];

  private buildDocumentStartBootstrap(): string {
    const escapedOrigin = JSON.stringify(this.bridgeProxy.getWorkspaceOrigin());
    return `(function () {
      window.__BIZHUB_NATIVE_BOOT__ = {
        platform: "harmonyos",
        appVersion: "0.1.0",
        workspaceOrigin: ${escapedOrigin}
      };
      if (window.BizHubNativeBridge) return;
      var cachedOrigin = window.__BIZHUB_NATIVE_BOOT__.workspaceOrigin || "";
      var voiceHandler = null;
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
        getAuthToken: async function () {
          if (!window.__bizhubHarmonyProxy) return null;
          var token = window.__bizhubHarmonyProxy.getAuthToken();
          return (typeof token === "string" && token.length > 0) ? token : null;
        },
        setAuthToken: async function (token) {
          if (window.__bizhubHarmonyProxy) window.__bizhubHarmonyProxy.setAuthToken(token || "");
        },
        haptic: function (style) {
          if (window.__bizhubHarmonyProxy) window.__bizhubHarmonyProxy.haptic(style || "light");
        },
        switchWorkspace: async function () {
          cachedOrigin = "";
          if (window.__bizhubHarmonyProxy) await window.__bizhubHarmonyProxy.switchWorkspace();
          window.location.replace("resource://rawfile/www/index.html");
        },
        voice: {
          warmup: async function () {
            if (!window.__bizhubHarmonyProxy) return { ok: false };
            var ok = await window.__bizhubHarmonyProxy.voiceWarmup();
            return { ok: Boolean(ok) };
          },
          start: async function (onPcmChunk, onLevel) {
            voiceHandler = {
              onPcmChunk: onPcmChunk,
              onLevel: typeof onLevel === "function" ? onLevel : null
            };
            await window.__bizhubHarmonyProxy.voiceStart();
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
        .backgroundColor('#F6F7F9')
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
            'getAuthToken',
            'setAuthToken',
            'haptic',
            'switchWorkspace',
            'voiceWarmup',
            'voiceStart',
            'voiceStop',
            'voiceRelease'
          ],
          controller: this.webController
        })
        .javaScriptOnDocumentStart([
          {
            script: this.buildDocumentStartBootstrap(),
            scriptRules: ['*']
          }
        ])
        .onPageEnd(() => {
          try {
            this.ports = this.webController.createWebMessagePorts();
            if (this.ports.length >= 2) {
              this.bridgeProxy.attachWebController(this.webController, this.ports[1]);
              this.webController.postMessage('__bizhub_voice_port__', [this.ports[0]], '*');
            } else {
              this.bridgeProxy.attachWebController(this.webController, null);
            }
          } catch (_) {
            this.bridgeProxy.attachWebController(this.webController, null);
          }
        })
    }
    .width('100%')
    .height('100%')
    .backgroundColor('#F6F7F9')
  }
}
