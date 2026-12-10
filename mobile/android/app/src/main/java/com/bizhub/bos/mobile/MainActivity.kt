package com.bizhub.bos.mobile

import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import androidx.webkit.ScriptHandler
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.getcapacitor.BridgeActivity
import com.getcapacitor.BridgeWebViewClient
import com.getcapacitor.JSObject
import org.json.JSONObject

class MainActivity : BridgeActivity() {

    companion object {
        private const val BRIDGE_OBJECT_NAME = "__bizhubAndroidBridge"
        private const val DIRECT_MIC_PERMISSION_REQ = 4102
    }

    private var documentStartScriptHandler: ScriptHandler? = null
    private var webMessageListenerInstalled: Boolean = false
    private val selfUpdater by lazy { AndroidSelfUpdater(this) }

    private fun resolvePluginInstance(): BizHubNativePlugin? {
        return bridge?.getPlugin("BizHubNative")?.instance as? BizHubNativePlugin
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        registerPlugin(BizHubNativePlugin::class.java)
        super.onCreate(savedInstanceState)

        resolvePluginInstance()?.let { plugin ->
            plugin.hostActivity = this
            plugin.directChunkSink = { b64, rms ->
                dispatchVoiceChunkToWebView(b64, rms)
            }
        }

        installSingleOriginWebViewGuard()
        refreshAllowedBridgeBindings()
        if (!openAppLink(intent)) {
            restoreSavedWorkspaceSessionIfPresent()
        }
    }

    override fun onResume() {
        super.onResume()
        // 安卓不走应用商店：回到前台时查一次有没有新版安装包（6 小时内只查一次）
        selfUpdater.resumePendingInstall()
        selfUpdater.checkInBackground()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        openAppLink(intent)
    }

    /**
     * 同一部手机登录：手机网页“在本机 App 中登录”打开 bizhubbos://login?link=<登录确认页网址>。
     * 这里不认码，只把网址原样交给本地引导页，由引导页按扫码同一条路核验后再打开确认页。
     */
    private fun openAppLink(intent: Intent?): Boolean {
        val data = intent?.data ?: return false
        if (intent.action != Intent.ACTION_VIEW || data.scheme?.lowercase() != "bizhubbos" || data.host?.lowercase() != "login") {
            return false
        }
        val link = data.getQueryParameter("link").orEmpty()
        if (link.isEmpty() || link.length > 600) {
            return false
        }
        val target = Uri.parse(BizHubAndroidOriginPolicy.LOCAL_SHELL_URL).buildUpon()
            .appendQueryParameter("stay_shell", "1")
            .appendQueryParameter("device_login", link)
            .build()
            .toString()
        runOnUiThread { bridge?.webView?.loadUrl(target) }
        return true
    }

    override fun onPause() {
        super.onPause()
        // WebView 的登录凭证约每 30 秒才写盘一次；切到后台时立刻写，免得刚扫码登录就被系统清掉进程、下次又要登录。
        CookieManager.getInstance().flush()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        if (requestCode == DIRECT_MIC_PERMISSION_REQ) {
            val granted = grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED
            resolvePluginInstance()?.onDirectBridgePermissionResult(granted)
            return
        }
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
    }

    fun navigateToLocalShell(offline: Boolean) {
        runOnUiThread {
            val url = if (offline) {
                BizHubAndroidOriginPolicy.LOCAL_OFFLINE_URL
            } else {
                BizHubAndroidOriginPolicy.LOCAL_SHELL_URL
            }
            bridge?.webView?.loadUrl(url)
        }
    }

    private fun restoreSavedWorkspaceSessionIfPresent() {
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this)
        val savedSid = BizHubKeystoreVault.readString(this, BizHubKeystoreVault.KEY_SESSION_SID).orEmpty()
        val targetUrl = BizHubAndroidOriginPolicy.mobileWorkspaceUrl(boundOrigin)
        if (boundOrigin.isEmpty() || savedSid.isEmpty() || targetUrl == null) {
            return
        }
        BizHubAndroidAuthenticator.seedSessionCookieSync(boundOrigin, savedSid)
        refreshAllowedBridgeBindings()
        bridge?.webView?.loadUrl(targetUrl)
    }

    private fun installSingleOriginWebViewGuard() {
        val currentBridge = bridge ?: return
        val webView = currentBridge.webView ?: return
        val existingClient = currentBridge.webViewClient ?: return

        val guardedClient = object : BridgeWebViewClient(currentBridge) {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val req = request ?: return false
                if (!req.isForMainFrame) {
                    return existingClient.shouldOverrideUrlLoading(view, req)
                }
                val url = req.url ?: return false
                val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this@MainActivity)
                val navOrigin = BizHubAndroidOriginPolicy.canonicalOrigin(url)

                if (boundOrigin.isNotEmpty() && navOrigin == boundOrigin && url.path == BizHubAndroidOriginPolicy.LOGOUT_PATH) {
                    resolvePluginInstance()?.performWorkspaceSwitchInternal {
                        navigateToLocalShell(offline = false)
                    }
                    return true
                }

                if (BizHubAndroidOriginPolicy.isTrustedBridgeOrigin(navOrigin, boundOrigin)) {
                    return false
                }

                val scheme = url.scheme?.lowercase()
                if ((scheme == "https" || scheme == "http") && navOrigin != null) {
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, url))
                    } catch (_: Exception) {
                    }
                }
                return true
            }

            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                resolvePluginInstance()?.releaseAudioInternalSync()
                injectFallbackBootScriptIfTrusted(view, url)
                existingClient.onPageStarted(view, url, favicon)
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                injectFallbackBootScriptIfTrusted(view, url)
                existingClient.onPageFinished(view, url)
            }

            override fun onReceivedError(view: WebView?, request: WebResourceRequest?, error: WebResourceError?) {
                existingClient.onReceivedError(view, request, error)
                if (request?.isForMainFrame == true) {
                    val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this@MainActivity)
                    val failedOrigin = BizHubAndroidOriginPolicy.canonicalOrigin(request.url)
                    if (boundOrigin.isNotEmpty() && failedOrigin == boundOrigin) {
                        navigateToLocalShell(offline = true)
                    }
                }
            }
        }
        currentBridge.webViewClient = guardedClient
        webView.webViewClient = guardedClient
    }

    /**
     * Re-registers `WebViewCompat.addWebMessageListener` and `addDocumentStartJavaScript`
     * with the exact 1-or-2 origin allowlist (`{"https://localhost"}` + bound enterprise HTTPS origin).
     */
    fun refreshAllowedBridgeBindings() {
        val webView = bridge?.webView ?: return
        val allowedOrigins = BizHubAndroidOriginPolicy.allowedOriginRules(this)
        val bootstrapJs = buildBootstrapScript()

        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            if (webMessageListenerInstalled) {
                try {
                    WebViewCompat.removeWebMessageListener(webView, BRIDGE_OBJECT_NAME)
                } catch (_: Exception) {
                }
                webMessageListenerInstalled = false
            }
            try {
                WebViewCompat.addWebMessageListener(
                    webView,
                    BRIDGE_OBJECT_NAME,
                    allowedOrigins
                ) { _, message, sourceOrigin, isMainFrame, _ ->
                    if (!isMainFrame) return@addWebMessageListener
                    handleIncomingBridgeMessage(message.data ?: "", sourceOrigin)
                }
                webMessageListenerInstalled = true
            } catch (_: Exception) {
            }
        }

        if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            try {
                documentStartScriptHandler?.remove()
            } catch (_: Exception) {
            }
            documentStartScriptHandler = try {
                WebViewCompat.addDocumentStartJavaScript(webView, bootstrapJs, allowedOrigins)
            } catch (_: Exception) {
                null
            }
        }
    }

    private fun injectFallbackBootScriptIfTrusted(view: WebView?, url: String?) {
        if (documentStartScriptHandler != null || view == null || url.isNullOrEmpty()) return
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this)
        val pageOrigin = BizHubAndroidOriginPolicy.canonicalOrigin(Uri.parse(url))
        if (!BizHubAndroidOriginPolicy.isTrustedBridgeOrigin(pageOrigin, boundOrigin)) {
            return
        }
        view.evaluateJavascript(buildBootstrapScript(), null)
    }

    private fun handleIncomingBridgeMessage(rawJson: String, sourceOriginUri: Uri) {
        val parsed = try {
            JSONObject(rawJson)
        } catch (_: Exception) {
            return
        }
        val callId = parsed.optInt("id", -1)
        val action = parsed.optString("action", "")
        if (callId <= 0 || action.isEmpty()) return

        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this)
        val callerOrigin = BizHubAndroidOriginPolicy.canonicalOrigin(sourceOriginUri)
        if (!BizHubAndroidOriginPolicy.isTrustedBridgeOrigin(callerOrigin, boundOrigin)) {
            replyToJs(callId, false, JSObject().put("errorCode", "native_bridge_origin_denied"))
            return
        }

        val plugin = resolvePluginInstance()
        if (plugin == null) {
            replyToJs(callId, false, JSObject().put("errorCode", "native_bridge_unavailable"))
            return
        }

        val payload = parsed.optJSONObject("payload") ?: JSONObject()
        val isLocalShell = (callerOrigin == BizHubAndroidOriginPolicy.LOCAL_SHELL_ORIGIN)

        when (action) {
            "getWorkspaceOrigin" -> {
                replyToJs(callId, true, JSObject().put("origin", boundOrigin))
            }
            "setWorkspaceOrigin" -> {
                if (!isLocalShell) {
                    replyToJs(callId, false, JSObject().put("errorCode", "native_bridge_origin_denied"))
                    return
                }
                val updated = plugin.setWorkspaceOriginInternal(payload.optString("origin", ""))
                if (updated == null) {
                    replyToJs(callId, false, JSObject().put("errorCode", "mobile_workspace_url_invalid"))
                } else {
                    replyToJs(callId, true, JSObject().put("origin", updated))
                }
            }
            "resolveAccountDirectory" -> {
                if (!isLocalShell) {
                    replyToJs(callId, false, JSObject().put("errorCode", "native_bridge_origin_denied"))
                    return
                }
                plugin.resolveAccountDirectoryInternal(
                    payload.optString("url", ""),
                    payload.optString("body", "")
                ) { ok, result ->
                    replyToJs(callId, ok, result)
                }
            }
            "loginWorkspace" -> {
                if (!isLocalShell) {
                    replyToJs(callId, false, JSObject().put("errorCode", "native_bridge_origin_denied"))
                    return
                }
                plugin.loginWorkspaceInternal(
                    payload.optString("origin", ""),
                    payload.optString("accountId", ""),
                    payload.optString("password", "")
                ) { result ->
                    replyToJs(callId, true, result)
                }
            }
            "reconnectWorkspace" -> {
                plugin.reconnectWorkspaceInternal { ok ->
                    replyToJs(callId, true, JSObject().put("ok", ok))
                }
            }
            "haptic" -> {
                plugin.triggerHaptic(payload.optString("style", "light").lowercase())
                replyToJs(callId, true, JSObject().put("ok", true))
            }
            "switchWorkspace" -> {
                plugin.performWorkspaceSwitchInternal {
                    replyToJs(callId, true, JSObject().put("ok", true))
                    if (!isLocalShell) {
                        navigateToLocalShell(offline = false)
                    }
                }
            }
            "voiceStart" -> {
                plugin.voiceStartFromDirectBridge { errCode ->
                    if (errCode != null) {
                        replyToJs(callId, false, JSObject().put("errorCode", errCode))
                    } else {
                        replyToJs(callId, true, JSObject().put("ok", true))
                    }
                }
            }
            "voiceStop" -> {
                plugin.voiceStopInternal {
                    replyToJs(callId, true, JSObject().put("ok", true))
                }
            }
            "voiceRelease" -> {
                plugin.releaseAudioInternalSync()
                replyToJs(callId, true, JSObject().put("ok", true))
            }
            else -> {
                replyToJs(callId, false, JSObject().put("errorCode", "unknown_native_action"))
            }
        }
    }

    private fun replyToJs(callId: Int, ok: Boolean, payload: JSObject) {
        val okLiteral = if (ok) "true" else "false"
        val json = payload.toString()
        runOnUiThread {
            bridge?.webView?.evaluateJavascript(
                "window.__onBizHubNativeReply && window.__onBizHubNativeReply($callId, $okLiteral, $json);",
                null
            )
        }
    }

    private fun dispatchVoiceChunkToWebView(base64: String, rms: Int) {
        val b64Quoted = JSONObject.quote(base64)
        runOnUiThread {
            bridge?.webView?.evaluateJavascript(
                "window.__onBizHubNativeVoiceChunk && window.__onBizHubNativeVoiceChunk($b64Quoted, $rms);",
                null
            )
        }
    }

    private fun buildBootstrapScript(): String {
        val boundOrigin = BizHubAndroidOriginPolicy.currentBoundOrigin(this)
        val appVersion = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "0.1.0"
        } catch (_: Exception) {
            "0.1.0"
        }
        val localJson = JSONObject.quote(BizHubAndroidOriginPolicy.LOCAL_SHELL_ORIGIN)
        val localUrlJson = JSONObject.quote(BizHubAndroidOriginPolicy.LOCAL_SHELL_URL)
        val originJson = JSONObject.quote(boundOrigin)
        val versionJson = JSONObject.quote(appVersion)

        return """
            (function () {
              var localOrigin = $localJson;
              var boundOrigin = $originJson;
              var locOrigin = String((window.location && window.location.origin) || "");
              var isLocal = (locOrigin === localOrigin);
              var isBound = Boolean(boundOrigin) && (locOrigin === boundOrigin);
              if (!isLocal && !isBound) {
                return;
              }
              // 老 WebView 没有 DOCUMENT_START_SCRIPT 时，onPageStarted 和 onPageFinished 会各注入一次。
              // 第二次若重建回调表，桥对象仍用第一次的 sendNative，原生回的结果对不上号，所有调用永远不返回。
              // 所以同一页面只装一次。
              if (window.__bizhubAndroidBootInstalled) {
                return;
              }
              window.__bizhubAndroidBootInstalled = true;

              window.__BIZHUB_NATIVE_BOOT__ = {
                platform: "android",
                appVersion: $versionJson,
                localShellOrigin: localOrigin,
                workspaceOrigin: boundOrigin
              };

              var nextCallId = 1;
              var pendingCalls = Object.create(null);

              window.__onBizHubNativeReply = function (callId, ok, payload) {
                var entry = pendingCalls[callId];
                if (!entry) return;
                delete pendingCalls[callId];
                if (ok) {
                  entry.resolve(payload);
                } else {
                  var err = new Error((payload && payload.errorCode) || "native_call_failed");
                  err.code = (payload && payload.errorCode) || "native_call_failed";
                  entry.reject(err);
                }
              };

              function sendNative(action, payload) {
                return new Promise(function (resolve, reject) {
                  var host = window.$BRIDGE_OBJECT_NAME;
                  if (!host || typeof host.postMessage !== "function") {
                    reject(new Error("native_bridge_unavailable"));
                    return;
                  }
                  var callId = nextCallId++;
                  pendingCalls[callId] = { resolve: resolve, reject: reject };
                  host.postMessage(JSON.stringify({
                    id: callId,
                    action: action,
                    payload: payload || {}
                  }));
                });
              }

              if (window.$BRIDGE_OBJECT_NAME && typeof window.$BRIDGE_OBJECT_NAME.postMessage === "function") {
                window.__bizhubNativeCall = sendNative;
              }

              if (window.BizHubNativeBridge) return;
              var cachedOrigin = boundOrigin || "";
              var activeVoiceSink = null;
              var switchedCallbacks = [];

              function decodeBase64(b64) {
                var bin = atob(b64);
                var bytes = new Uint8Array(bin.length);
                for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                return bytes.buffer;
              }

              window.__onBizHubNativeVoiceChunk = function (pcmBase64, rms) {
                if (!activeVoiceSink || !pcmBase64) return;
                activeVoiceSink.onPcmChunk(decodeBase64(pcmBase64));
                if (typeof activeVoiceSink.onLevel === "function") {
                  activeVoiceSink.onLevel(Number(rms || 0));
                }
              };

              window.BizHubNativeBridge = {
                platform: "android",
                appVersion: $versionJson,
                getWorkspaceOrigin: function () { return cachedOrigin; },
                setWorkspaceOrigin: async function (origin) {
                  var next = origin ? String(origin).trim() : "";
                  var res = await sendNative("setWorkspaceOrigin", { origin: next });
                  cachedOrigin = (res && res.origin) || "";
                },
                loginWorkspace: async function (params) {
                  var res = await sendNative("loginWorkspace", params || {});
                  if (res && res.ok && res.origin) {
                    cachedOrigin = res.origin;
                  }
                  return res;
                },
                reconnectWorkspace: async function () {
                  return await sendNative("reconnectWorkspace", {});
                },
                haptic: function (style) {
                  sendNative("haptic", { style: style || "light" }).catch(function () {});
                },
                switchWorkspace: async function () {
                  activeVoiceSink = null;
                  cachedOrigin = "";
                  await sendNative("switchWorkspace", {});
                  for (var i = 0; i < switchedCallbacks.length; i++) {
                    try { switchedCallbacks[i](); } catch (_) {}
                  }
                  if (!isLocal) {
                    window.location.replace($localUrlJson);
                  }
                },
                __addWorkspaceSwitchedListener: function (fn) {
                  if (typeof fn === "function") switchedCallbacks.push(fn);
                },
                voice: {
                  start: async function (onPcmChunk, onLevel) {
                    if (typeof onPcmChunk !== "function") throw new Error("voice_on_pcm_chunk_required");
                    activeVoiceSink = { onPcmChunk: onPcmChunk, onLevel: onLevel };
                    try {
                      await sendNative("voiceStart", {});
                    } catch (e) {
                      activeVoiceSink = null;
                      throw e;
                    }
                  },
                  stop: async function () {
                    try {
                      await sendNative("voiceStop", {});
                    } finally {
                      activeVoiceSink = null;
                    }
                  },
                  release: async function () {
                    activeVoiceSink = null;
                    await sendNative("voiceRelease", {});
                  }
                }
              };

              if (isLocal) {
                window.BizHubNativeBridge.resolveAccountDirectory = async function (params) {
                  var p = params || {};
                  return await sendNative("resolveAccountDirectory", {
                    url: p.url ? String(p.url) : "",
                    body: typeof p.body === "string" ? p.body : JSON.stringify(p.body || {})
                  });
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
                var origOpen = XMLHttpRequest && XMLHttpRequest.prototype && XMLHttpRequest.prototype.open;
                if (typeof origOpen === "function") {
                  XMLHttpRequest.prototype.open = function (_method, url) {
                    if (isLogoutEndpoint(url)) {
                      this.addEventListener("loadend", function () {
                        window.BizHubNativeBridge.switchWorkspace().catch(function () {});
                      }, { once: true });
                    }
                    return origOpen.apply(this, arguments);
                  };
                }
              }
            })();
        """.trimIndent()
    }
}
