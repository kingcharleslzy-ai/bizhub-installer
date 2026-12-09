import Capacitor
import Foundation
import UIKit
import WebKit

private final class BizHubWeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?

    init(target: WKScriptMessageHandler) {
        self.target = target
        super.init()
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(userContentController, didReceive: message)
    }
}

private final class BizHubLocalOnlyScriptMessageProxy: NSObject, WKScriptMessageHandler {
    weak var forwarded: WKScriptMessageHandler?

    init(forwarded: WKScriptMessageHandler?) {
        self.forwarded = forwarded
        super.init()
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame,
              BizHubOriginPolicy.canonicalOrigin(of: message.frameInfo.securityOrigin) == BizHubOriginPolicy.localShellOrigin else {
            return
        }
        forwarded?.userContentController(userContentController, didReceive: message)
    }
}

private final class BizHubNavigationDelegateProxy: NSObject, WKNavigationDelegate {
    weak var forwarded: WKNavigationDelegate?
    weak var controller: BizHubBridgeViewController?

    init(forwarded: WKNavigationDelegate?, controller: BizHubBridgeViewController) {
        self.forwarded = forwarded
        self.controller = controller
        super.init()
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        controller?.releaseActiveVoiceCapture()
        forwarded?.webView?(webView, didStartProvisionalNavigation: navigation)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if let forwarded = forwarded,
           forwarded.responds(to: #selector(WKNavigationDelegate.webView(_:decidePolicyFor:decisionHandler:) as (WKNavigationDelegate) -> ((WKWebView, WKNavigationAction, @escaping (WKNavigationActionPolicy) -> Void) -> Void)?)) {
            forwarded.webView?(webView, decidePolicyFor: navigationAction, decisionHandler: decisionHandler)
        } else {
            decisionHandler(.allow)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        forwarded?.webView?(webView, didFinish: navigation)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        forwarded?.webView?(webView, didFail: navigation, withError: error)
        handleLoadFailure(webView: webView, error: error)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        forwarded?.webView?(webView, didFailProvisionalNavigation: navigation, withError: error)
        handleLoadFailure(webView: webView, error: error)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        controller?.releaseActiveVoiceCapture()
        forwarded?.webViewWebContentProcessDidTerminate?(webView)
    }

    func webView(
        _ webView: WKWebView,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping @MainActor (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        if let forwarded = forwarded,
           forwarded.responds(to: #selector(WKNavigationDelegate.webView(_:didReceive:completionHandler:))) {
            forwarded.webView?(webView, didReceive: challenge, completionHandler: completionHandler)
        } else {
            completionHandler(.performDefaultHandling, nil)
        }
    }

    func webView(
        _ webView: WKWebView,
        requestMediaCapturePermissionFor origin: WKSecurityOrigin,
        initiatedByFrame frame: WKFrameInfo,
        type: WKMediaCaptureType,
        decisionHandler: @escaping (WKPermissionDecision) -> Void
    ) {
        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let reqOrigin = BizHubOriginPolicy.canonicalOrigin(of: origin)
        if frame.isMainFrame && BizHubOriginPolicy.isTrustedBridgeOrigin(reqOrigin, boundOrigin: boundOrigin) {
            decisionHandler(.grant)
        } else {
            decisionHandler(.deny)
        }
    }

    private func handleLoadFailure(webView: WKWebView, error: Error) {
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain && nsError.code == NSURLErrorCancelled {
            return
        }
        let failingUrlString = (nsError.userInfo[NSURLErrorFailingURLStringErrorKey] as? String) ?? webView.url?.absoluteString ?? ""
        guard !failingUrlString.isEmpty,
              let failingUrl = URL(string: failingUrlString) else {
            return
        }
        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        if !boundOrigin.isEmpty && BizHubOriginPolicy.canonicalOrigin(of: failingUrl) == boundOrigin {
            controller?.navigateToLocalShell(offline: true)
        }
    }
}

class BizHubBridgeViewController: CAPBridgeViewController, WKScriptMessageHandler {

    private static let messageHandlerName = "bizhubNative"
    private static let capacitorBridgeHandlerName = "bridge"

    private let nativePlugin = BizHubNativePlugin()
    private var capacitorCoreUserScripts: [WKUserScript] = []
    private var navigationProxy: BizHubNavigationDelegateProxy?
    private var capacitorBridgeMessageProxy: BizHubLocalOnlyScriptMessageProxy?
    private var themeColorObservation: NSKeyValueObservation?
    private var pendingAppLink: URL?
    private var appLinkTookOver = false

    override open func capacitorDidLoad() {
        super.capacitorDidLoad()
        nativePlugin.hostController = self
        nativePlugin.directChunkSink = { [weak self] base64, rms in
            self?.dispatchVoiceChunkToWebView(base64: base64, rms: rms)
        }
        bridge?.registerPluginInstance(nativePlugin)

        if let userContentController = webView?.configuration.userContentController {
            capacitorCoreUserScripts = userContentController.userScripts

            let originalBridgeHandler: WKScriptMessageHandler? =
                (bridge as? CapacitorBridge)?.webViewDelegationHandler
                ?? (webView?.navigationDelegate as? WKScriptMessageHandler)
            let bridgeProxy = BizHubLocalOnlyScriptMessageProxy(forwarded: originalBridgeHandler)
            capacitorBridgeMessageProxy = bridgeProxy
            userContentController.removeScriptMessageHandler(forName: Self.capacitorBridgeHandlerName)
            userContentController.add(bridgeProxy, name: Self.capacitorBridgeHandlerName)

            userContentController.removeScriptMessageHandler(forName: Self.messageHandlerName)
            userContentController.add(
                BizHubWeakScriptMessageHandler(target: self),
                name: Self.messageHandlerName
            )
        }

        if let currentWebView = webView {
            let proxy = BizHubNavigationDelegateProxy(
                forwarded: currentWebView.navigationDelegate,
                controller: self
            )
            navigationProxy = proxy
            currentWebView.navigationDelegate = proxy
        }

        refreshNativeBridgeUserScripts()

        // 状态条字色跟着页面走：网页通过 <meta name="theme-color"> 报自己的底色（WebKit 自带，iOS 15 起可监听），
        // 深底配白字、浅底配黑字。页面自己切了深浅色也跟着变，不只跟系统。
        themeColorObservation = webView?.observe(\.themeColor, options: [.initial, .new]) { [weak self] webView, _ in
            self?.applyStatusBarStyle(for: webView.themeColor)
        }
    }

    override open func viewDidLoad() {
        super.viewDidLoad()
        if let link = pendingAppLink {
            pendingAppLink = nil
            openAppLink(link)
        } else {
            restoreSavedWorkspaceSessionIfPresent()
        }
    }

    override open func viewDidAppear(_ animated: Bool) {
        // 状态条插件在这一刻按配置把字色设回“跟随系统”，这里再按页面底色设一次。
        super.viewDidAppear(animated)
        applyStatusBarStyle(for: webView?.themeColor)
    }

    private func applyStatusBarStyle(for color: UIColor?) {
        var red: CGFloat = 0, green: CGFloat = 0, blue: CGFloat = 0, alpha: CGFloat = 0
        guard let color, color.getRed(&red, green: &green, blue: &blue, alpha: &alpha) else {
            bridge?.statusBarStyle = .default
            return
        }
        let luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
        bridge?.statusBarStyle = luminance < 0.5 ? .lightContent : .darkContent
    }

    /// 同一部手机登录：手机网页“在本机 App 中登录”打开 bizhubbos://login?link=<登录确认页网址>。
    /// 这里不认码，只把网址原样交给本地引导页，由引导页按扫码同一条路核验（只认 https、固定路径、只带一次性登录码）再打开确认页。
    func openAppLink(_ url: URL) {
        guard url.scheme?.lowercased() == "bizhubbos", url.host?.lowercased() == "login",
              let link = URLComponents(url: url, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "link" })?.value,
              !link.isEmpty, link.count <= 600 else {
            return
        }
        guard isViewLoaded, webView != nil else {
            pendingAppLink = url
            return
        }
        var target = URLComponents(string: BizHubOriginPolicy.localShellUrl)
        target?.queryItems = [
            URLQueryItem(name: "stay_shell", value: "1"),
            URLQueryItem(name: "device_login", value: link),
        ]
        guard let targetUrl = target?.url else { return }
        appLinkTookOver = true
        DispatchQueue.main.async { [weak self] in
            _ = self?.webView?.load(URLRequest(url: targetUrl))
        }
    }

    deinit {
        themeColorObservation?.invalidate()
        let userContentController = webView?.configuration.userContentController
        userContentController?.removeScriptMessageHandler(forName: Self.messageHandlerName)
        userContentController?.removeScriptMessageHandler(forName: Self.capacitorBridgeHandlerName)
    }

    func releaseActiveVoiceCapture() {
        nativePlugin.releaseAudioPipelineSync()
    }

    func navigateToLocalShell(offline: Bool) {
        DispatchQueue.main.async { [weak self] in
            let target = offline ? BizHubOriginPolicy.localOfflineUrl : BizHubOriginPolicy.localShellUrl
            if let url = URL(string: target) {
                _ = self?.webView?.load(URLRequest(url: url))
            }
        }
    }

    private func restoreSavedWorkspaceSessionIfPresent() {
        let storedOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let storedSid = BizHubKeychainStore.readString(account: BizHubKeychainStore.sessionSidAccount) ?? ""
        guard !storedOrigin.isEmpty,
              !storedSid.isEmpty,
              let targetUrl = BizHubOriginPolicy.mobileWorkspaceUrl(for: storedOrigin) else {
            return
        }
        BizHubWorkspaceAuthenticator.seedSessionCookie(
            origin: storedOrigin,
            sid: storedSid,
            webView: webView
        ) { [weak self] in
            self?.refreshNativeBridgeUserScripts()
            // 冷启动时若是被“在本机 App 中登录”拉起的，那边已经打开了登录确认页，这里不再盖回旧工作台。
            guard self?.appLinkTookOver != true else { return }
            _ = self?.webView?.load(URLRequest(url: targetUrl))
        }
    }

    func refreshNativeBridgeUserScripts() {
        guard let userContentController = webView?.configuration.userContentController else {
            return
        }
        let storedOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let appVersion = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "0.1.0"
        let localLiteral = Self.jsStringLiteral(BizHubOriginPolicy.localShellOrigin)
        let originLiteral = Self.jsStringLiteral(storedOrigin)
        let versionLiteral = Self.jsStringLiteral(appVersion)
        let localIndexLiteral = Self.jsStringLiteral(BizHubOriginPolicy.localShellUrl)

        userContentController.removeAllUserScripts()
        for coreScript in capacitorCoreUserScripts {
            let guardedSource = """
            (function() {
              var locOrigin = String((window.location && window.location.origin) || "");
              var locHref = String((window.location && window.location.href) || "");
              if (locOrigin !== \(localLiteral) && locHref.indexOf(\(localLiteral) + "/") !== 0) {
                return;
              }
            \(coreScript.source)
            })();
            """
            let wrappedScript = WKUserScript(
                source: guardedSource,
                injectionTime: coreScript.injectionTime,
                forMainFrameOnly: true
            )
            userContentController.addUserScript(wrappedScript)
        }

        let scriptSource = """
        (function () {
          var localOrigin = \(localLiteral);
          var boundOrigin = \(originLiteral);
          var locOrigin = String((window.location && window.location.origin) || "");
          var locHref = String((window.location && window.location.href) || "");
          var isLocal = (locOrigin === localOrigin) || (locHref.indexOf(localOrigin + "/") === 0);
          var isBound = Boolean(boundOrigin) && (locOrigin === boundOrigin);
          if (!isLocal && !isBound) {
            return;
          }

          window.__BIZHUB_NATIVE_BOOT__ = {
            platform: "ios",
            appVersion: \(versionLiteral),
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
              var handler = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.bizhubNative;
              if (!handler) {
                reject(new Error("native_bridge_unavailable"));
                return;
              }
              var callId = nextCallId++;
              pendingCalls[callId] = { resolve: resolve, reject: reject };
              handler.postMessage({
                id: callId,
                action: action,
                payload: payload || {}
              });
            });
          }

          window.__bizhubNativeCall = sendNative;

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
            platform: "ios",
            appVersion: \(versionLiteral),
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
                window.location.replace(\(localIndexLiteral));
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
              window.fetch = function (input, init) {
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
        """

        let userScript = WKUserScript(
            source: scriptSource,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        userContentController.addUserScript(userScript)
    }

    // MARK: - WKScriptMessageHandler (Strict Main-Frame Single-Origin Allowlist)

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == Self.messageHandlerName,
              message.frameInfo.isMainFrame,
              let dict = message.body as? [String: Any],
              let callId = dict["id"] as? Int,
              let action = dict["action"] as? String else {
            return
        }

        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let callerOrigin = BizHubOriginPolicy.canonicalOrigin(of: message.frameInfo.securityOrigin)
        guard BizHubOriginPolicy.isTrustedBridgeOrigin(callerOrigin, boundOrigin: boundOrigin) else {
            replyToJs(callId: callId, ok: false, payload: ["errorCode": "native_bridge_origin_denied"])
            return
        }

        let payload = (dict["payload"] as? [String: Any]) ?? [:]
        let isLocalShell = (callerOrigin == BizHubOriginPolicy.localShellOrigin)

        switch action {
        case "getWorkspaceOrigin":
            replyToJs(callId: callId, ok: true, payload: ["origin": boundOrigin])

        case "setWorkspaceOrigin":
            guard isLocalShell else {
                replyToJs(callId: callId, ok: false, payload: ["errorCode": "native_bridge_origin_denied"])
                return
            }
            let raw = (payload["origin"] as? String) ?? ""
            switch nativePlugin.setWorkspaceOriginInternal(raw) {
            case .success(let updated):
                replyToJs(callId: callId, ok: true, payload: ["origin": updated])
            case .failure:
                replyToJs(callId: callId, ok: false, payload: ["errorCode": "mobile_workspace_url_invalid"])
            }

        case "resolveAccountDirectory":
            guard isLocalShell else {
                replyToJs(callId: callId, ok: false, payload: ["errorCode": "native_bridge_origin_denied"])
                return
            }
            let requestedUrl = (payload["url"] as? String) ?? ""
            let bodyText = (payload["body"] as? String) ?? ""
            nativePlugin.resolveAccountDirectoryInternal(
                requestedUrl: requestedUrl,
                bodyText: bodyText
            ) { [weak self] result in
                switch result {
                case .success(let responsePayload):
                    self?.replyToJs(callId: callId, ok: true, payload: responsePayload)
                case .failure(let err):
                    self?.replyToJs(callId: callId, ok: false, payload: ["errorCode": err.code])
                }
            }

        case "loginWorkspace":
            guard isLocalShell else {
                replyToJs(callId: callId, ok: false, payload: ["errorCode": "native_bridge_origin_denied"])
                return
            }
            let origin = (payload["origin"] as? String) ?? ""
            let accountId = (payload["accountId"] as? String) ?? ""
            let password = (payload["password"] as? String) ?? ""
            nativePlugin.loginWorkspaceInternal(
                origin: origin,
                accountId: accountId,
                password: password
            ) { [weak self] result in
                self?.replyToJs(callId: callId, ok: true, payload: result)
            }

        case "reconnectWorkspace":
            nativePlugin.reconnectWorkspaceInternal { [weak self] ok in
                self?.replyToJs(callId: callId, ok: true, payload: ["ok": ok])
            }

        case "haptic":
            let style = ((payload["style"] as? String) ?? "light").lowercased()
            nativePlugin.triggerHaptic(style: style)
            replyToJs(callId: callId, ok: true, payload: ["ok": true])

        case "switchWorkspace":
            nativePlugin.performWorkspaceSwitch { [weak self] in
                self?.replyToJs(callId: callId, ok: true, payload: ["ok": true])
                if !isLocalShell {
                    self?.navigateToLocalShell(offline: false)
                }
            }

        case "voiceStart":
            nativePlugin.voiceStartInternal { [weak self] errCode in
                if let code = errCode {
                    self?.replyToJs(callId: callId, ok: false, payload: ["errorCode": code])
                } else {
                    self?.replyToJs(callId: callId, ok: true, payload: ["ok": true])
                }
            }

        case "voiceStop":
            nativePlugin.voiceStopInternal { [weak self] in
                self?.replyToJs(callId: callId, ok: true, payload: ["ok": true])
            }

        case "voiceRelease":
            nativePlugin.releaseAudioPipelineSync()
            replyToJs(callId: callId, ok: true, payload: ["ok": true])

        default:
            replyToJs(callId: callId, ok: false, payload: ["errorCode": "unknown_native_action"])
        }
    }

    private func replyToJs(callId: Int, ok: Bool, payload: [String: Any]) {
        let jsonStr: String
        if let data = try? JSONSerialization.data(withJSONObject: payload),
           let encoded = String(data: data, encoding: .utf8) {
            jsonStr = encoded
        } else {
            jsonStr = "{}"
        }
        let okLiteral = ok ? "true" : "false"
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript(
                "window.__onBizHubNativeReply && window.__onBizHubNativeReply(\(callId), \(okLiteral), \(jsonStr));",
                completionHandler: nil
            )
        }
    }

    private func dispatchVoiceChunkToWebView(base64: String, rms: Int) {
        let b64Literal = Self.jsStringLiteral(base64)
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript(
                "window.__onBizHubNativeVoiceChunk && window.__onBizHubNativeVoiceChunk(\(b64Literal), \(rms));",
                completionHandler: nil
            )
        }
    }

    private static func jsStringLiteral(_ value: String) -> String {
        if let data = try? JSONEncoder().encode(value),
           let encoded = String(data: data, encoding: .utf8) {
            return encoded
        }
        return "\"\""
    }
}
