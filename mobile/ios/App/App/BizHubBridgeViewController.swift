import Capacitor
import Foundation
import UIKit
import WebKit

class BizHubBridgeViewController: CAPBridgeViewController {

    override open func capacitorDidLoad() {
        super.capacitorDidLoad()
        bridge?.registerPluginInstance(BizHubNativePlugin())
        injectNativeBridgeDocumentStartScript()
    }

    private func injectNativeBridgeDocumentStartScript() {
        guard let userContentController = webView?.configuration.userContentController else {
            return
        }
        let storedOrigin = BizHubKeychainStore.readString(account: BizHubKeychainStore.originAccount) ?? ""
        let appVersion = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "0.1.0"
        let originLiteral = Self.jsStringLiteral(storedOrigin)
        let versionLiteral = Self.jsStringLiteral(appVersion)

        let scriptSource = """
        (function () {
          window.__BIZHUB_NATIVE_BOOT__ = {
            platform: "ios",
            appVersion: \(versionLiteral),
            workspaceOrigin: \(originLiteral)
          };
          if (window.BizHubNativeBridge) return;
          var cachedOrigin = window.__BIZHUB_NATIVE_BOOT__.workspaceOrigin || "";
          var activeVoiceListener = null;
          function decodeBase64(b64) {
            var bin = atob(b64);
            var bytes = new Uint8Array(bin.length);
            for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            return bytes.buffer;
          }
          function plugin() {
            return window.Capacitor && window.Capacitor.Plugins && window.Capacitor.Plugins.BizHubNative;
          }
          window.BizHubNativeBridge = {
            platform: "ios",
            appVersion: \(versionLiteral),
            getWorkspaceOrigin: function () { return cachedOrigin; },
            setWorkspaceOrigin: async function (origin) {
              var next = origin ? String(origin).trim() : "";
              var p = plugin();
              if (p) {
                var res = await p.setWorkspaceOrigin({ origin: next });
                cachedOrigin = (res && res.origin) || "";
              } else {
                cachedOrigin = next;
              }
            },
            getAuthToken: async function () {
              var p = plugin();
              if (!p) return null;
              var res = await p.getAuthToken();
              return (res && typeof res.token === "string" && res.token) ? res.token : null;
            },
            setAuthToken: async function (token) {
              var p = plugin();
              if (p) await p.setAuthToken({ token: token || null });
            },
            haptic: function (style) {
              var p = plugin();
              if (p) p.haptic({ style: style || "light" }).catch(function () {});
            },
            switchWorkspace: async function () {
              cachedOrigin = "";
              var p = plugin();
              if (p) await p.switchWorkspace();
              window.location.replace("capacitor://localhost/index.html");
            },
            voice: {
              warmup: async function () {
                var p = plugin();
                if (!p) return { ok: false };
                var res = await p.voiceWarmup();
                return { ok: Boolean(res && res.ok) };
              },
              start: async function (onPcmChunk, onLevel) {
                var p = plugin();
                if (!p) throw new Error("native_voice_unavailable");
                if (activeVoiceListener) {
                  try { await activeVoiceListener.remove(); } catch (_) {}
                  activeVoiceListener = null;
                }
                activeVoiceListener = await p.addListener("voicePcmChunk", function (ev) {
                  if (!ev || !ev.pcmBase64) return;
                  onPcmChunk(decodeBase64(ev.pcmBase64));
                  if (typeof onLevel === "function") onLevel(Number(ev.rms || 0));
                });
                await p.voiceStart();
              },
              stop: async function () {
                var p = plugin();
                try {
                  if (p) await p.voiceStop();
                } finally {
                  if (activeVoiceListener) {
                    try { await activeVoiceListener.remove(); } catch (_) {}
                    activeVoiceListener = null;
                  }
                }
              },
              release: async function () {
                var p = plugin();
                try {
                  if (p) await p.voiceRelease();
                } finally {
                  if (activeVoiceListener) {
                    try { await activeVoiceListener.remove(); } catch (_) {}
                    activeVoiceListener = null;
                  }
                }
              }
            }
          };
        })();
        """

        let userScript = WKUserScript(
            source: scriptSource,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        userContentController.addUserScript(userScript)
    }

    private static func jsStringLiteral(_ value: String) -> String {
        if let data = try? JSONEncoder().encode(value),
           let encoded = String(data: data, encoding: .utf8) {
            return encoded
        }
        return "\"\""
    }
}
