import AVFoundation
import Capacitor
import Foundation
import Security
import UIKit
import WebKit

// MARK: - Keychain Secure Storage (Device-Only)

enum BizHubKeychainStore {
    private static let service = "com.bizhub.bos.mobile"
    static let originAccount = "workspace_origin"
    static let sessionSidAccount = "workspace_sid"
    private static let legacyAuthTokenAccount = "auth_token"

    static func readString(account: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        guard status == errSecSuccess, let data = item as? Data else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }

    @discardableResult
    static func writeString(_ value: String?, account: String) -> Bool {
        let deleteQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account
        ]
        SecItemDelete(deleteQuery as CFDictionary)

        guard let value = value, !value.isEmpty, let data = value.data(using: .utf8) else {
            return true
        }
        let addQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        ]
        return SecItemAdd(addQuery as CFDictionary, nil) == errSecSuccess
    }

    static func clearWorkspaceCredentials() {
        writeString(nil, account: sessionSidAccount)
        writeString(nil, account: originAccount)
        writeString(nil, account: legacyAuthTokenAccount)
    }
}

// MARK: - Single-Origin Allowlist & Same-Origin Session Policy

enum BizHubOriginPolicy {
    static let localShellOrigin = "capacitor://localhost"
    static let localShellUrl = "capacitor://localhost/index.html"
    static let localOfflineUrl = "capacitor://localhost/index.html?offline=1"
    static let mobileEntryPath = "/app/mobile"
    static let loginPath = "/api/method/login"
    static let probePath = "/api/method/bizhub_erp.api.desktop_boot"
    static let logoutPath = "/api/method/logout"

    static func validateHttpsOrigin(_ input: String) -> String? {
        let trimmed = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              trimmed.count <= 300,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              let rawHost = components.host,
              rawHost.contains(".") else {
            return nil
        }
        let host = rawHost.lowercased()
        if let port = components.port, port != 443 {
            return "https://\(host):\(port)"
        }
        return "https://\(host)"
    }

    static func currentBoundOrigin() -> String {
        guard let saved = BizHubKeychainStore.readString(account: BizHubKeychainStore.originAccount) else {
            return ""
        }
        return validateHttpsOrigin(saved) ?? ""
    }

    static func canonicalOrigin(of url: URL) -> String? {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.user == nil,
              components.password == nil,
              let scheme = components.scheme?.lowercased(),
              let rawHost = components.host,
              !rawHost.isEmpty else {
            return nil
        }
        let host = rawHost.lowercased()
        if scheme == "capacitor" {
            return (host == "localhost" && components.port == nil) ? localShellOrigin : nil
        }
        if scheme == "https" {
            let portPart = (components.port != nil && components.port != 443) ? ":\(components.port!)" : ""
            return "https://\(host)\(portPart)"
        }
        if scheme == "http" {
            let portPart = (components.port != nil && components.port != 80) ? ":\(components.port!)" : ""
            return "http://\(host)\(portPart)"
        }
        return nil
    }

    static func canonicalOrigin(of securityOrigin: WKSecurityOrigin) -> String? {
        let scheme = securityOrigin.protocol.lowercased()
        let host = securityOrigin.host.lowercased()
        let port = securityOrigin.port
        guard !host.isEmpty else { return nil }
        if scheme == "capacitor" {
            return (host == "localhost" && port == 0) ? localShellOrigin : nil
        }
        if scheme == "https" {
            let portPart = (port > 0 && port != 443) ? ":\(port)" : ""
            return "https://\(host)\(portPart)"
        }
        return nil
    }

    static func isTrustedBridgeOrigin(_ origin: String?, boundOrigin: String) -> Bool {
        guard let origin = origin, !origin.isEmpty else { return false }
        if origin == localShellOrigin { return true }
        if !boundOrigin.isEmpty && origin == boundOrigin { return true }
        return false
    }

    static func mobileWorkspaceUrl(for origin: String) -> URL? {
        guard let clean = validateHttpsOrigin(origin) else { return nil }
        return URL(string: "\(clean)\(mobileEntryPath)")
    }

    static func validateExactHttpsEndpointUrl(_ input: String) -> URL? {
        let trimmed = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              trimmed.count <= 500,
              let url = URL(string: trimmed),
              let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.scheme?.lowercased() == "https",
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              let host = components.host,
              host.contains(".") else {
            return nil
        }
        return url
    }

    static func bundledAccountDirectoryResolveUrl() -> Result<URL, BizHubDirectoryRelayError> {
        let configUrl = Bundle.main.url(
            forResource: "account-directory",
            withExtension: "json",
            subdirectory: "public/config"
        ) ?? Bundle.main.url(forResource: "account-directory", withExtension: "json")
        guard let fileUrl = configUrl,
              let data = try? Data(contentsOf: fileUrl),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return .failure(BizHubDirectoryRelayError(code: "desktop_account_directory_shape_invalid"))
        }
        guard (json["schema_version"] as? String) == "bizhub.desktop-account-directory.v1" else {
            return .failure(BizHubDirectoryRelayError(code: "desktop_account_directory_schema_invalid"))
        }
        if json["resolve_url"] is NSNull {
            return .failure(BizHubDirectoryRelayError(code: "desktop_account_directory_not_configured"))
        }
        guard let rawUrl = json["resolve_url"] as? String,
              let validUrl = validateExactHttpsEndpointUrl(rawUrl) else {
            return .failure(BizHubDirectoryRelayError(code: "desktop_account_directory_url_invalid"))
        }
        return .success(validUrl)
    }
}

struct BizHubDirectoryRelayError: Error {
    let code: String
}

// MARK: - Native ERPNext Login + desktop_boot Validator & Cookie Seeder

final class BizHubNoRedirectSessionDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

enum BizHubWorkspaceAuthenticator {
    private static func classifyStatus(_ status: Int) -> String {
        if status == 401 || status == 403 {
            return "mobile_login_invalid_credentials"
        }
        if status == 429 {
            return "mobile_login_rate_limited"
        }
        return "mobile_login_server_unreachable"
    }

    static func extractSid(from response: HTTPURLResponse, url: URL) -> String? {
        var stringHeaders: [String: String] = [:]
        for (key, value) in response.allHeaderFields {
            if let k = key as? String, let v = value as? String {
                stringHeaders[k] = v
            }
        }
        let cookies = HTTPCookie.cookies(withResponseHeaderFields: stringHeaders, for: url)
        for cookie in cookies where cookie.name.lowercased() == "sid" {
            let val = cookie.value.trimmingCharacters(in: .whitespacesAndNewlines)
            if !val.isEmpty && val.lowercased() != "guest" && val.lowercased() != "deleted" {
                return val
            }
        }
        for (key, value) in response.allHeaderFields {
            guard let k = (key as? String)?.lowercased(), k == "set-cookie",
                  let raw = value as? String else { continue }
            if raw.lowercased().contains("max-age=0") { continue }
            let pattern = "(?:^|[\\r\\n]|,\\s*(?=[A-Za-z0-9_-]+=))sid=([^;\\r\\n,\\s]+)"
            if let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) {
                let nsRange = NSRange(raw.startIndex..<raw.endIndex, in: raw)
                let matches = regex.matches(in: raw, options: [], range: nsRange)
                for match in matches.reversed() where match.numberOfRanges > 1 {
                    if let valRange = Range(match.range(at: 1), in: raw) {
                        let candidate = String(raw[valRange]).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !candidate.isEmpty && candidate.lowercased() != "guest" && candidate.lowercased() != "deleted" {
                            return candidate
                        }
                    }
                }
            }
        }
        return nil
    }

    static func authenticate(
        origin: String,
        accountId: String,
        password: String,
        completion: @escaping ([String: Any], String?) -> Void
    ) {
        guard let cleanOrigin = BizHubOriginPolicy.validateHttpsOrigin(origin),
              let loginUrl = URL(string: "\(cleanOrigin)\(BizHubOriginPolicy.loginPath)"),
              let probeUrl = URL(string: "\(cleanOrigin)\(BizHubOriginPolicy.probePath)") else {
            completion(["ok": false, "status": 0, "errorCode": "mobile_workspace_url_invalid"], nil)
            return
        }
        let trimmedUser = accountId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedUser.isEmpty, trimmedUser.count <= 256 else {
            completion(["ok": false, "status": 0, "errorCode": "desktop_account_id_invalid"], nil)
            return
        }
        guard !password.isEmpty, password.count <= 1024 else {
            completion(["ok": false, "status": 0, "errorCode": "mobile_login_password_required"], nil)
            return
        }

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 15.0
        config.timeoutIntervalForResource = 15.0
        config.httpShouldSetCookies = false
        let delegate = BizHubNoRedirectSessionDelegate()
        let session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)

        var loginReq = URLRequest(url: loginUrl)
        loginReq.httpMethod = "POST"
        loginReq.setValue("application/json", forHTTPHeaderField: "Content-Type")
        loginReq.setValue("application/json", forHTTPHeaderField: "Accept")
        loginReq.httpBody = try? JSONSerialization.data(withJSONObject: [
            "usr": trimmedUser,
            "pwd": password
        ])

        session.dataTask(with: loginReq) { data, response, error in
            guard error == nil, let httpResp = response as? HTTPURLResponse else {
                session.finishTasksAndInvalidate()
                completion(["ok": false, "status": 0, "errorCode": "mobile_login_server_unreachable"], nil)
                return
            }
            let status = httpResp.statusCode
            guard (200..<300).contains(status) else {
                session.finishTasksAndInvalidate()
                completion(["ok": false, "status": status, "errorCode": classifyStatus(status)], nil)
                return
            }
            guard let bodyData = data,
                  let loginJson = (try? JSONSerialization.jsonObject(with: bodyData)) as? [String: Any] else {
                session.finishTasksAndInvalidate()
                completion(["ok": false, "status": status, "errorCode": "mobile_login_server_unreachable"], nil)
                return
            }
            guard let sid = extractSid(from: httpResp, url: loginUrl) else {
                session.finishTasksAndInvalidate()
                completion(["ok": false, "status": 401, "errorCode": "mobile_login_invalid_credentials"], nil)
                return
            }

            let fullName = (loginJson["full_name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""

            var probeReq = URLRequest(url: probeUrl)
            probeReq.httpMethod = "GET"
            probeReq.cachePolicy = .reloadIgnoringLocalCacheData
            probeReq.setValue("application/json", forHTTPHeaderField: "Accept")
            probeReq.setValue("sid=\(sid)", forHTTPHeaderField: "Cookie")

            session.dataTask(with: probeReq) { probeData, probeResponse, probeError in
                session.finishTasksAndInvalidate()
                guard probeError == nil, let probeHttp = probeResponse as? HTTPURLResponse else {
                    completion(["ok": false, "status": 0, "errorCode": "mobile_login_server_unreachable"], nil)
                    return
                }
                let probeStatus = probeHttp.statusCode
                guard probeStatus == 200 else {
                    completion(["ok": false, "status": probeStatus, "errorCode": classifyStatus(probeStatus)], nil)
                    return
                }
                guard let pData = probeData,
                      let probeJson = (try? JSONSerialization.jsonObject(with: pData)) as? [String: Any],
                      let messageObj = probeJson["message"] as? [String: Any],
                      let rawUser = messageObj["user"] as? String else {
                    completion(["ok": false, "status": probeStatus, "errorCode": "mobile_login_server_unreachable"], nil)
                    return
                }
                let verifiedUser = rawUser.trimmingCharacters(in: .whitespacesAndNewlines)
                if verifiedUser == "Guest" {
                    completion(["ok": false, "status": 401, "errorCode": "mobile_login_invalid_credentials"], nil)
                    return
                }
                guard !verifiedUser.isEmpty else {
                    completion(["ok": false, "status": probeStatus, "errorCode": "mobile_login_server_unreachable"], nil)
                    return
                }

                let accountName = String((fullName.isEmpty ? verifiedUser : fullName).prefix(128))
                completion([
                    "ok": true,
                    "status": 200,
                    "origin": cleanOrigin,
                    "targetUrl": "\(cleanOrigin)\(BizHubOriginPolicy.mobileEntryPath)",
                    "user": verifiedUser,
                    "accountName": accountName,
                    "navigated": true
                ], sid)
            }.resume()
        }.resume()
    }

    static func seedSessionCookie(
        origin: String,
        sid: String,
        webView: WKWebView?,
        completion: @escaping () -> Void
    ) {
        guard let cleanOrigin = BizHubOriginPolicy.validateHttpsOrigin(origin),
              let components = URLComponents(string: cleanOrigin),
              let host = components.host?.lowercased(),
              !sid.isEmpty else {
            DispatchQueue.main.async(execute: completion)
            return
        }
        let props: [HTTPCookiePropertyKey: Any] = [
            .name: "sid",
            .value: sid,
            .domain: host,
            .path: "/",
            .secure: "TRUE",
            HTTPCookiePropertyKey("HttpOnly"): "TRUE"
        ]
        guard let cookie = HTTPCookie(properties: props) else {
            DispatchQueue.main.async(execute: completion)
            return
        }
        DispatchQueue.main.async {
            let store = webView?.configuration.websiteDataStore.httpCookieStore
                ?? WKWebsiteDataStore.default().httpCookieStore
            store.setCookie(cookie) {
                completion()
            }
        }
    }

    static func sendBestEffortLogout(origin: String, sid: String?) {
        guard let cleanOrigin = BizHubOriginPolicy.validateHttpsOrigin(origin),
              let logoutUrl = URL(string: "\(cleanOrigin)\(BizHubOriginPolicy.logoutPath)") else {
            return
        }
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 4.0
        config.timeoutIntervalForResource = 4.0
        config.httpShouldSetCookies = false
        let session = URLSession(configuration: config)
        var req = URLRequest(url: logoutUrl)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let sid = sid, !sid.isEmpty {
            req.setValue("sid=\(sid)", forHTTPHeaderField: "Cookie")
        }
        session.dataTask(with: req) { _, _, _ in
            session.finishTasksAndInvalidate()
        }.resume()
    }

    static func resolveAccountDirectory(
        requestedUrl: String,
        bodyText: String,
        completion: @escaping (Result<[String: Any], BizHubDirectoryRelayError>) -> Void
    ) {
        let bundledUrl: URL
        switch BizHubOriginPolicy.bundledAccountDirectoryResolveUrl() {
        case .success(let url):
            bundledUrl = url
        case .failure(let err):
            completion(.failure(err))
            return
        }

        let trimmedRequested = requestedUrl.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedRequested.isEmpty {
            guard let parsedRequested = BizHubOriginPolicy.validateExactHttpsEndpointUrl(trimmedRequested),
                  parsedRequested.absoluteString == bundledUrl.absoluteString else {
                completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_directory_url_invalid")))
                return
            }
        }

        guard !bodyText.isEmpty,
              let bodyData = bodyText.data(using: .utf8),
              bodyData.count <= 4_096 else {
            completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_id_invalid")))
            return
        }

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 10.0
        config.timeoutIntervalForResource = 10.0
        config.httpShouldSetCookies = false
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        let delegate = BizHubNoRedirectSessionDelegate()
        let session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)

        var req = URLRequest(url: bundledUrl)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        req.httpBody = bodyData

        let maxBytes = 64 * 1024 + 1
        session.dataTask(with: req) { data, response, error in
            session.finishTasksAndInvalidate()
            if let nsError = error as NSError? {
                if nsError.domain == NSURLErrorDomain && nsError.code == NSURLErrorTimedOut {
                    completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_directory_timeout")))
                } else {
                    completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_directory_unreachable")))
                }
                return
            }
            guard let httpResp = response as? HTTPURLResponse else {
                completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_directory_unreachable")))
                return
            }
            let rawData = data ?? Data()
            if rawData.count > maxBytes {
                completion(.failure(BizHubDirectoryRelayError(code: "desktop_account_directory_response_size_invalid")))
                return
            }
            let text = String(data: rawData, encoding: .utf8) ?? ""
            completion(.success([
                "status": httpResp.statusCode,
                "bodyText": text
            ]))
        }.resume()
    }
}

// MARK: - 150ms (4,800-Byte) 16kHz Mono S16LE Ring Buffer

final class BizHubPcmRingBuffer {
    let capacity: Int
    private var storage: [UInt8]
    private var writeCursor: Int = 0
    private var filledCount: Int = 0

    init(capacity: Int = 4_800) {
        self.capacity = max(2, capacity - (capacity % 2))
        self.storage = [UInt8](repeating: 0, count: self.capacity)
    }

    func clear() {
        writeCursor = 0
        filledCount = 0
    }

    func write(_ bytes: UnsafeBufferPointer<UInt8>) {
        let alignedCount = bytes.count - (bytes.count % 2)
        guard alignedCount > 0, let base = bytes.baseAddress else { return }

        if alignedCount >= capacity {
            let offset = alignedCount - capacity
            for idx in 0..<capacity {
                storage[idx] = base[offset + idx]
            }
            writeCursor = 0
            filledCount = capacity
            return
        }

        let firstSpan = min(alignedCount, capacity - writeCursor)
        for idx in 0..<firstSpan {
            storage[writeCursor + idx] = base[idx]
        }
        let secondSpan = alignedCount - firstSpan
        if secondSpan > 0 {
            for idx in 0..<secondSpan {
                storage[idx] = base[firstSpan + idx]
            }
        }
        writeCursor = (writeCursor + alignedCount) % capacity
        filledCount = min(capacity, filledCount + alignedCount)
    }

    func drain() -> Data {
        guard filledCount > 0 else { return Data() }
        var out = Data(capacity: filledCount)
        if filledCount < capacity {
            out.append(contentsOf: storage[0..<filledCount])
        } else {
            out.append(contentsOf: storage[writeCursor..<capacity])
            if writeCursor > 0 {
                out.append(contentsOf: storage[0..<writeCursor])
            }
        }
        writeCursor = 0
        filledCount = 0
        return out
    }
}

// MARK: - Capacitor Native Bridge Plugin (First-Press Activation + 15s Short Warm Hold)

@objc(BizHubNativePlugin)
public final class BizHubNativePlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "BizHubNativePlugin"
    public let jsName = "BizHubNative"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "getWorkspaceOrigin", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "setWorkspaceOrigin", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "resolveAccountDirectory", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "loginWorkspace", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "reconnectWorkspace", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "haptic", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "switchWorkspace", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "voiceStart", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "voiceStop", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "voiceRelease", returnType: CAPPluginReturnPromise)
    ]

    private enum CaptureState {
        case idle
        case warmed
        case streaming
    }

    private static let targetSampleRate: Double = 16_000.0
    private static let preRollBytes: Int = 4_800 // 150ms @ 16kHz 1ch S16LE
    private static let chunkBytes: Int = 3_200   // 100ms @ 16kHz 1ch S16LE
    private static let warmHoldSeconds: TimeInterval = 15.0

    weak var hostController: BizHubBridgeViewController?
    var directChunkSink: ((String, Int) -> Void)?

    private let audioQueue = DispatchQueue(label: "com.bizhub.bos.mobile.audio", qos: .userInteractive)
    private let ringBuffer = BizHubPcmRingBuffer(capacity: BizHubNativePlugin.preRollBytes)
    private var pendingStreamData = Data()
    private var captureState: CaptureState = .idle
    private var audioEngine: AVAudioEngine?
    private var audioConverter: AVAudioConverter?
    private var targetFormat: AVAudioFormat?
    private var warmHoldWorkItem: DispatchWorkItem?
    private var backgroundObserver: NSObjectProtocol?
    private var interruptionObserver: NSObjectProtocol?

    override public func load() {
        super.load()
        installLifecycleObserversIfNeeded()
    }

    func installLifecycleObserversIfNeeded() {
        if backgroundObserver == nil {
            backgroundObserver = NotificationCenter.default.addObserver(
                forName: UIApplication.didEnterBackgroundNotification,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                self?.releaseAudioPipelineSync()
            }
        }
        if interruptionObserver == nil {
            interruptionObserver = NotificationCenter.default.addObserver(
                forName: AVAudioSession.interruptionNotification,
                object: nil,
                queue: .main
            ) { [weak self] notification in
                guard let rawValue = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                      let type = AVAudioSession.InterruptionType(rawValue: rawValue) else { return }
                if type == .began {
                    self?.releaseAudioPipelineSync()
                }
            }
        }
    }

    deinit {
        if let obs = backgroundObserver {
            NotificationCenter.default.removeObserver(obs)
        }
        if let obs = interruptionObserver {
            NotificationCenter.default.removeObserver(obs)
        }
        releaseAudioPipelineSync()
    }

    // MARK: Capacitor Navigation Override Hook

    @objc override public func shouldOverrideLoad(_ navigationAction: WKNavigationAction) -> NSNumber? {
        guard let navURL = navigationAction.request.url else { return nil }
        let isMainFrame = navigationAction.targetFrame?.isMainFrame == true
        let isPopup = navigationAction.targetFrame == nil
        guard isMainFrame || isPopup else {
            return nil
        }

        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let navOrigin = BizHubOriginPolicy.canonicalOrigin(of: navURL)

        if isPopup {
            if let scheme = navURL.scheme?.lowercased(), (scheme == "https" || scheme == "http"),
               navOrigin != nil {
                DispatchQueue.main.async {
                    UIApplication.shared.open(navURL, options: [:], completionHandler: nil)
                }
            }
            return NSNumber(value: true)
        }

        if !boundOrigin.isEmpty && navOrigin == boundOrigin && navURL.path == BizHubOriginPolicy.logoutPath {
            performWorkspaceSwitch {
                self.hostController?.navigateToLocalShell(offline: false)
            }
            return NSNumber(value: true)
        }

        if BizHubOriginPolicy.isTrustedBridgeOrigin(navOrigin, boundOrigin: boundOrigin) {
            return NSNumber(value: false)
        }

        if let scheme = navURL.scheme?.lowercased(), (scheme == "https" || scheme == "http"),
           navOrigin != nil {
            DispatchQueue.main.async {
                UIApplication.shared.open(navURL, options: [:], completionHandler: nil)
            }
        }
        return NSNumber(value: true)
    }

    // MARK: Direct & Capacitor Workspace Actions

    @objc public func getWorkspaceOrigin(_ call: CAPPluginCall) {
        call.resolve(["origin": BizHubOriginPolicy.currentBoundOrigin()])
    }

    @objc public func setWorkspaceOrigin(_ call: CAPPluginCall) {
        let raw = (call.getString("origin") ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        switch setWorkspaceOriginInternal(raw) {
        case .success(let origin):
            call.resolve(["origin": origin])
        case .failure:
            call.reject("Invalid HTTPS workspace origin", "mobile_workspace_url_invalid")
        }
    }

    func setWorkspaceOriginInternal(_ raw: String) -> Result<String, Error> {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            BizHubKeychainStore.clearWorkspaceCredentials()
            DispatchQueue.main.async { [weak self] in
                self?.hostController?.refreshNativeBridgeUserScripts()
            }
            return .success("")
        }
        guard let validated = BizHubOriginPolicy.validateHttpsOrigin(trimmed) else {
            return .failure(NSError(domain: "BizHubNative", code: 400))
        }
        BizHubKeychainStore.writeString(validated, account: BizHubKeychainStore.originAccount)
        // 和安卓同样：网页自己绑定企业（扫码登录）时，登录凭证由企业网页种在 WebView 里；钥匙串里若留着以前原生登录的旧凭证，
        // 下次打开 App 会被种回去、盖掉新登录，所以一并清掉。原生账号密码登录不走这里，自己写钥匙串（biz-data-hub #4004）。
        BizHubKeychainStore.writeString(nil, account: BizHubKeychainStore.sessionSidAccount)
        DispatchQueue.main.async { [weak self] in
            self?.hostController?.refreshNativeBridgeUserScripts()
        }
        return .success(validated)
    }

    @objc public func resolveAccountDirectory(_ call: CAPPluginCall) {
        let currentWebUrl = (hostController?.webView ?? webView)?.url
        let currentOrigin = currentWebUrl.flatMap { BizHubOriginPolicy.canonicalOrigin(of: $0) }
        guard currentOrigin == nil || currentOrigin == BizHubOriginPolicy.localShellOrigin else {
            call.reject("native_bridge_origin_denied", "native_bridge_origin_denied")
            return
        }
        let requestedUrl = call.getString("url") ?? ""
        let bodyText = call.getString("body") ?? ""
        resolveAccountDirectoryInternal(requestedUrl: requestedUrl, bodyText: bodyText) { result in
            switch result {
            case .success(let payload):
                call.resolve(payload)
            case .failure(let err):
                call.reject(err.code, err.code)
            }
        }
    }

    func resolveAccountDirectoryInternal(
        requestedUrl: String,
        bodyText: String,
        completion: @escaping (Result<[String: Any], BizHubDirectoryRelayError>) -> Void
    ) {
        BizHubWorkspaceAuthenticator.resolveAccountDirectory(
            requestedUrl: requestedUrl,
            bodyText: bodyText,
            completion: completion
        )
    }

    @objc public func loginWorkspace(_ call: CAPPluginCall) {
        let origin = call.getString("origin") ?? ""
        let accountId = call.getString("accountId") ?? ""
        let password = call.getString("password") ?? ""
        loginWorkspaceInternal(origin: origin, accountId: accountId, password: password) { payload in
            call.resolve(payload)
        }
    }

    func loginWorkspaceInternal(
        origin: String,
        accountId: String,
        password: String,
        completion: @escaping ([String: Any]) -> Void
    ) {
        BizHubWorkspaceAuthenticator.authenticate(
            origin: origin,
            accountId: accountId,
            password: password
        ) { [weak self] result, sid in
            guard let ok = result["ok"] as? Bool, ok,
                  let cleanOrigin = result["origin"] as? String,
                  let validSid = sid, !validSid.isEmpty else {
                completion(result)
                return
            }

            BizHubKeychainStore.writeString(cleanOrigin, account: BizHubKeychainStore.originAccount)
            BizHubKeychainStore.writeString(validSid, account: BizHubKeychainStore.sessionSidAccount)

            let targetWebView = self?.hostController?.webView ?? self?.webView
            BizHubWorkspaceAuthenticator.seedSessionCookie(
                origin: cleanOrigin,
                sid: validSid,
                webView: targetWebView
            ) {
                self?.hostController?.refreshNativeBridgeUserScripts()
                if let targetUrl = BizHubOriginPolicy.mobileWorkspaceUrl(for: cleanOrigin) {
                    _ = targetWebView?.load(URLRequest(url: targetUrl))
                }
                completion(result)
            }
        }
    }

    @objc public func reconnectWorkspace(_ call: CAPPluginCall) {
        reconnectWorkspaceInternal { ok in
            call.resolve(["ok": ok])
        }
    }

    func reconnectWorkspaceInternal(completion: @escaping (Bool) -> Void) {
        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        guard !boundOrigin.isEmpty,
              let targetUrl = BizHubOriginPolicy.mobileWorkspaceUrl(for: boundOrigin) else {
            completion(false)
            return
        }
        let sid = BizHubKeychainStore.readString(account: BizHubKeychainStore.sessionSidAccount) ?? ""
        let targetWebView = hostController?.webView ?? webView
        if !sid.isEmpty {
            BizHubWorkspaceAuthenticator.seedSessionCookie(
                origin: boundOrigin,
                sid: sid,
                webView: targetWebView
            ) {
                _ = targetWebView?.load(URLRequest(url: targetUrl))
                completion(true)
            }
        } else {
            DispatchQueue.main.async {
                _ = targetWebView?.load(URLRequest(url: targetUrl))
                completion(true)
            }
        }
    }

    @objc public func haptic(_ call: CAPPluginCall) {
        let style = (call.getString("style") ?? "light").lowercased()
        triggerHaptic(style: style)
        call.resolve()
    }

    @objc public func switchWorkspace(_ call: CAPPluginCall) {
        performWorkspaceSwitch {
            call.resolve()
        }
    }

    func performWorkspaceSwitch(completion: @escaping () -> Void) {
        releaseAudioPipelineSync()
        let oldOrigin = BizHubOriginPolicy.currentBoundOrigin()
        let oldSid = BizHubKeychainStore.readString(account: BizHubKeychainStore.sessionSidAccount)
        BizHubKeychainStore.clearWorkspaceCredentials()
        if !oldOrigin.isEmpty {
            BizHubWorkspaceAuthenticator.sendBestEffortLogout(origin: oldOrigin, sid: oldSid)
        }
        DispatchQueue.main.async { [weak self] in
            self?.hostController?.refreshNativeBridgeUserScripts()
            let dataTypes: Set<String> = [
                WKWebsiteDataTypeCookies,
                WKWebsiteDataTypeSessionStorage
            ]
            WKWebsiteDataStore.default().removeData(ofTypes: dataTypes, modifiedSince: .distantPast) {
                completion()
            }
        }
    }

    // MARK: 16kHz S16LE Voice Methods (First-Press Activation + 15s Warm Hold)

    @objc public func voiceStart(_ call: CAPPluginCall) {
        voiceStartInternal { errorCode in
            if let code = errorCode {
                call.reject(code, code)
            } else {
                call.resolve()
            }
        }
    }

    func voiceStartInternal(completion: @escaping (String?) -> Void) {
        installLifecycleObserversIfNeeded()
        triggerHaptic(style: "light")
        requestRecordPermission { [weak self] granted in
            guard let self = self else { return }
            guard granted else {
                completion("voice_permission_denied")
                return
            }
            self.audioQueue.async {
                self.cancelWarmHoldTimerOnQueue()
                let wasWarmed = (self.captureState == .warmed)
                guard self.ensureEngineRunningOnQueue() else {
                    completion("voice_engine_failed")
                    return
                }
                let preRoll = wasWarmed ? self.ringBuffer.drain() : Data()
                self.ringBuffer.clear()
                self.pendingStreamData = preRoll
                self.captureState = .streaming
                self.flushFullChunksOnQueue()
                completion(nil)
            }
        }
    }

    @objc public func voiceStop(_ call: CAPPluginCall) {
        voiceStopInternal {
            call.resolve()
        }
    }

    func voiceStopInternal(completion: @escaping () -> Void) {
        triggerHaptic(style: "medium")
        audioQueue.async { [weak self] in
            guard let self = self else { return }
            if self.captureState == .streaming {
                self.flushFullChunksOnQueue()
                if !self.pendingStreamData.isEmpty {
                    let alignedCount = self.pendingStreamData.count - (self.pendingStreamData.count % 2)
                    if alignedCount > 0 {
                        let tail = self.pendingStreamData.prefix(alignedCount)
                        self.emitPcmChunk(Data(tail))
                    }
                    self.pendingStreamData.removeAll(keepingCapacity: true)
                }
                self.ringBuffer.clear()
                self.captureState = .warmed
                self.scheduleWarmHoldExpiryOnQueue()
            }
            completion()
        }
    }

    @objc public func voiceRelease(_ call: CAPPluginCall) {
        releaseAudioPipelineSync()
        call.resolve()
    }

    // MARK: Audio Engine Internals

    private func cancelWarmHoldTimerOnQueue() {
        warmHoldWorkItem?.cancel()
        warmHoldWorkItem = nil
    }

    private func scheduleWarmHoldExpiryOnQueue() {
        cancelWarmHoldTimerOnQueue()
        let item = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.warmHoldWorkItem = nil
            if self.captureState != .streaming {
                self.teardownEngineOnQueue()
            }
        }
        warmHoldWorkItem = item
        audioQueue.asyncAfter(deadline: .now() + Self.warmHoldSeconds, execute: item)
    }

    private func requestRecordPermission(_ completion: @escaping (Bool) -> Void) {
        if #available(iOS 17.0, *) {
            AVAudioApplication.requestRecordPermission(completionHandler: completion)
        } else {
            AVAudioSession.sharedInstance().requestRecordPermission(completion)
        }
    }

    private func ensureEngineRunningOnQueue() -> Bool {
        if captureState != .idle, let engine = audioEngine, engine.isRunning {
            return true
        }
        teardownEngineOnQueue()

        let session = AVAudioSession.sharedInstance()
        do {
            do {
                try session.setCategory(
                    .playAndRecord,
                    mode: .measurement,
                    options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP]
                )
            } catch {
                try session.setCategory(
                    .playAndRecord,
                    mode: .voiceChat,
                    options: [.defaultToSpeaker, .allowBluetooth]
                )
            }
            try? session.setPreferredSampleRate(Self.targetSampleRate)
            try? session.setPreferredIOBufferDuration(0.02)
            try session.setActive(true, options: [])

            let engine = AVAudioEngine()
            let inputNode = engine.inputNode
            let hardwareFormat = inputNode.outputFormat(forBus: 0)
            guard hardwareFormat.sampleRate > 0,
                  let outFormat = AVAudioFormat(
                      commonFormat: .pcmFormatInt16,
                      sampleRate: Self.targetSampleRate,
                      channels: 1,
                      interleaved: true
                  ),
                  let converter = AVAudioConverter(from: hardwareFormat, to: outFormat) else {
                try? session.setActive(false, options: .notifyOthersOnDeactivation)
                return false
            }

            self.targetFormat = outFormat
            self.audioConverter = converter

            inputNode.installTap(onBus: 0, bufferSize: 1_024, format: hardwareFormat) { [weak self] buffer, _ in
                self?.audioQueue.async {
                    self?.processInputBufferOnQueue(buffer)
                }
            }

            engine.prepare()
            try engine.start()
            self.audioEngine = engine
            self.ringBuffer.clear()
            self.pendingStreamData.removeAll(keepingCapacity: true)
            self.captureState = .warmed
            return true
        } catch {
            teardownEngineOnQueue()
            return false
        }
    }

    private func processInputBufferOnQueue(_ inputBuffer: AVAudioPCMBuffer) {
        guard captureState != .idle,
              let converter = audioConverter,
              let outFormat = targetFormat else { return }

        let ratio = outFormat.sampleRate / inputBuffer.format.sampleRate
        let capacityFrames = AVAudioFrameCount(max(64, ceil(Double(inputBuffer.frameLength) * ratio) + 16))
        guard let convertedBuffer = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: capacityFrames) else {
            return
        }

        var didSupplyInput = false
        var conversionError: NSError?
        let status = converter.convert(to: convertedBuffer, error: &conversionError) { _, outStatus in
            if didSupplyInput {
                outStatus.pointee = .noDataNow
                return nil
            }
            didSupplyInput = true
            outStatus.pointee = .haveData
            return inputBuffer
        }

        guard status != .error,
              conversionError == nil,
              convertedBuffer.frameLength > 0,
              let int16Ptr = convertedBuffer.int16ChannelData?[0] else {
            return
        }

        let byteCount = Int(convertedBuffer.frameLength) * MemoryLayout<Int16>.size
        let rawPtr = UnsafeRawPointer(int16Ptr).assumingMemoryBound(to: UInt8.self)
        let bytesBuffer = UnsafeBufferPointer(start: rawPtr, count: byteCount)

        switch captureState {
        case .idle:
            break
        case .warmed:
            ringBuffer.write(bytesBuffer)
        case .streaming:
            pendingStreamData.append(bytesBuffer)
            flushFullChunksOnQueue()
        }
    }

    private func flushFullChunksOnQueue() {
        while pendingStreamData.count >= Self.chunkBytes {
            let chunk = Data(pendingStreamData.prefix(Self.chunkBytes))
            pendingStreamData.removeFirst(Self.chunkBytes)
            emitPcmChunk(chunk)
        }
    }

    private func emitPcmChunk(_ chunk: Data) {
        let rms = Self.computeRms0To100(chunk)
        let base64 = chunk.base64EncodedString()
        notifyListeners("voicePcmChunk", data: [
            "pcmBase64": base64,
            "rms": rms,
            "byteLength": chunk.count
        ])
        directChunkSink?(base64, rms)
    }

    func releaseAudioPipelineSync() {
        audioQueue.sync {
            cancelWarmHoldTimerOnQueue()
            teardownEngineOnQueue()
        }
    }

    private func teardownEngineOnQueue() {
        cancelWarmHoldTimerOnQueue()
        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            if engine.isRunning {
                engine.stop()
            }
        }
        audioEngine = nil
        audioConverter = nil
        targetFormat = nil
        pendingStreamData.removeAll(keepingCapacity: false)
        ringBuffer.clear()
        captureState = .idle
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    func triggerHaptic(style: String) {
        DispatchQueue.main.async {
            switch style {
            case "warning":
                let generator = UINotificationFeedbackGenerator()
                generator.prepare()
                generator.notificationOccurred(.warning)
            case "medium":
                let generator = UIImpactFeedbackGenerator(style: .medium)
                generator.prepare()
                generator.impactOccurred()
            default:
                let generator = UIImpactFeedbackGenerator(style: .light)
                generator.prepare()
                generator.impactOccurred()
            }
        }
    }

    private static func computeRms0To100(_ pcmData: Data) -> Int {
        let sampleCount = pcmData.count / 2
        guard sampleCount > 0 else { return 0 }
        var sumSquares: Double = 0.0
        pcmData.withUnsafeBytes { rawBuffer in
            guard let base = rawBuffer.baseAddress else { return }
            for idx in 0..<sampleCount {
                let value = base.loadUnaligned(fromByteOffset: idx * 2, as: Int16.self)
                let normalized = Double(Int16(littleEndian: value)) / 32_768.0
                sumSquares += normalized * normalized
            }
        }
        let rms = sqrt(sumSquares / Double(sampleCount))
        return min(100, max(0, Int((rms * 320.0).rounded())))
    }
}
