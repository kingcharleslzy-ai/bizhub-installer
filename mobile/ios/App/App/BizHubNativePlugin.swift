import AVFoundation
import Capacitor
import Foundation
import Security
import UIKit
import WebKit

// MARK: - Lightweight Bound Origin Storage (UserDefaults + One-Time Legacy Keychain Migration)

enum BizHubWorkspaceStore {
    private static let defaultsOriginKey = "bizhub.mobile.workspace_origin"
    private static let legacyKeychainService = "com.bizhub.bos.mobile"
    private static let legacyAccounts = ["workspace_origin", "workspace_sid", "auth_token"]

    private static func readLegacyKeychainOrigin() -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: legacyKeychainService,
            kSecAttrAccount as String: "workspace_origin",
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        guard status == errSecSuccess, let data = item as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private static func clearLegacyKeychain() {
        for account in legacyAccounts {
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: legacyKeychainService,
                kSecAttrAccount as String: account
            ]
            SecItemDelete(query as CFDictionary)
        }
    }

    static func readOrigin() -> String? {
        if let saved = UserDefaults.standard.string(forKey: defaultsOriginKey), !saved.isEmpty {
            return saved
        }
        guard let legacy = readLegacyKeychainOrigin(),
              let validated = BizHubOriginPolicy.validateHttpsOrigin(legacy) else {
            return nil
        }
        UserDefaults.standard.set(validated, forKey: defaultsOriginKey)
        clearLegacyKeychain()
        return validated
    }

    static func writeOrigin(_ value: String?) {
        if let value = value, !value.isEmpty {
            UserDefaults.standard.set(value, forKey: defaultsOriginKey)
        } else {
            UserDefaults.standard.removeObject(forKey: defaultsOriginKey)
        }
    }

    static func clear() {
        UserDefaults.standard.removeObject(forKey: defaultsOriginKey)
        clearLegacyKeychain()
    }
}

// MARK: - Single-Origin Allowlist & Same-Origin Session Policy

enum BizHubOriginPolicy {
    static let localShellOrigin = "capacitor://localhost"
    static let localShellUrl = "capacitor://localhost/index.html"
    static let localOfflineUrl = "capacitor://localhost/index.html?offline=1"
    static let mobileEntryPath = "/app/mobile"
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
        guard let saved = BizHubWorkspaceStore.readOrigin() else {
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

// MARK: - Native Account-Directory HTTPS Relay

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

enum BizHubDirectoryRelay {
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
    public let pluginMethods: [CAPPluginMethod] = []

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

    // MARK: Direct Bridge Workspace & Directory Actions

    private func refreshUserScriptsOnMainSync() {
        if Thread.isMainThread {
            hostController?.refreshNativeBridgeUserScripts()
        } else {
            DispatchQueue.main.sync { [weak self] in
                self?.hostController?.refreshNativeBridgeUserScripts()
            }
        }
    }

    func setWorkspaceOriginInternal(_ raw: String) -> Result<String, Error> {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            BizHubWorkspaceStore.clear()
            refreshUserScriptsOnMainSync()
            return .success("")
        }
        guard let validated = BizHubOriginPolicy.validateHttpsOrigin(trimmed) else {
            return .failure(NSError(domain: "BizHubNative", code: 400))
        }
        BizHubWorkspaceStore.writeOrigin(validated)
        refreshUserScriptsOnMainSync()
        return .success(validated)
    }

    func resolveAccountDirectoryInternal(
        requestedUrl: String,
        bodyText: String,
        completion: @escaping (Result<[String: Any], BizHubDirectoryRelayError>) -> Void
    ) {
        BizHubDirectoryRelay.resolveAccountDirectory(
            requestedUrl: requestedUrl,
            bodyText: bodyText,
            completion: completion
        )
    }

    func reconnectWorkspaceInternal(completion: @escaping (Bool) -> Void) {
        let boundOrigin = BizHubOriginPolicy.currentBoundOrigin()
        guard !boundOrigin.isEmpty,
              let targetUrl = BizHubOriginPolicy.mobileWorkspaceUrl(for: boundOrigin) else {
            completion(false)
            return
        }
        let targetWebView = hostController?.webView ?? webView
        DispatchQueue.main.async { [weak self] in
            self?.hostController?.refreshNativeBridgeUserScripts()
            _ = targetWebView?.load(URLRequest(url: targetUrl))
            completion(true)
        }
    }

    func performWorkspaceSwitch(completion: @escaping () -> Void) {
        releaseAudioPipelineSync()
        BizHubWorkspaceStore.clear()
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
