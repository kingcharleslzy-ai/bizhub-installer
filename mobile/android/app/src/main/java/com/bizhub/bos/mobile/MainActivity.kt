package com.bizhub.bos.mobile

import android.os.Bundle
import android.webkit.WebView
import com.getcapacitor.BridgeActivity
import com.getcapacitor.BridgeWebViewClient
import org.json.JSONObject

class MainActivity : BridgeActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        registerPlugin(BizHubNativePlugin::class.java)
        super.onCreate(savedInstanceState)
        installNativeBridgeInjector()
    }

    private fun installNativeBridgeInjector() {
        val webView = bridge?.webView ?: return
        val existingClient = bridge?.webViewClient ?: return

        bridge?.webViewClient = object : BridgeWebViewClient(bridge) {
            override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                injectBootScript(view)
                existingClient.onPageStarted(view, url, favicon)
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                injectBootScript(view)
                existingClient.onPageFinished(view, url)
            }
        }
    }

    private fun injectBootScript(view: WebView?) {
        val target = view ?: return
        val origin = BizHubKeystoreVault.readString(this, BizHubKeystoreVault.KEY_WORKSPACE_ORIGIN) ?: ""
        val appVersion = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "0.1.0"
        } catch (_: Exception) {
            "0.1.0"
        }
        val originJson = JSONObject.quote(origin)
        val versionJson = JSONObject.quote(appVersion)

        val js = """
            (function () {
              window.__BIZHUB_NATIVE_BOOT__ = {
                platform: "android",
                appVersion: $versionJson,
                workspaceOrigin: $originJson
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
                platform: "android",
                appVersion: $versionJson,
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
                  window.location.replace("https://localhost/index.html");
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
        """.trimIndent()
        target.evaluateJavascript(js, null)
    }
}
