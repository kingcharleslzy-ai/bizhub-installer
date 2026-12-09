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
    static let authTokenAccount = "auth_token"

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

// MARK: - Capacitor Native Bridge Plugin

@objc(BizHubNativePlugin)
public final class BizHubNativePlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "BizHubNativePlugin"
    public let jsName = "BizHubNative"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "getWorkspaceOrigin", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "setWorkspaceOrigin", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "getAuthToken", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "setAuthToken", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "haptic", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "switchWorkspace", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "voiceWarmup", returnType: CAPPluginReturnPromise),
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

    private let audioQueue = DispatchQueue(label: "com.bizhub.bos.mobile.audio", qos: .userInteractive)
    private let ringBuffer = BizHubPcmRingBuffer(capacity: BizHubNativePlugin.preRollBytes)
    private var pendingStreamData = Data()
    private var captureState: CaptureState = .idle
    private var audioEngine: AVAudioEngine?
    private var audioConverter: AVAudioConverter?
    private var targetFormat: AVAudioFormat?
    private var backgroundObserver: NSObjectProtocol?
    private var interruptionObserver: NSObjectProtocol?

    override public func load() {
        super.load()
        backgroundObserver = NotificationCenter.default.addObserver(
            forName: UIApplication.didEnterBackgroundNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.releaseAudioPipelineSync()
        }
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

    deinit {
        if let obs = backgroundObserver {
            NotificationCenter.default.removeObserver(obs)
        }
        if let obs = interruptionObserver {
            NotificationCenter.default.removeObserver(obs)
        }
        releaseAudioPipelineSync()
    }

    // MARK: Workspace & Secure Token Methods

    @objc public func getWorkspaceOrigin(_ call: CAPPluginCall) {
        let origin = BizHubKeychainStore.readString(account: BizHubKeychainStore.originAccount) ?? ""
        call.resolve(["origin": origin])
    }

    @objc public func setWorkspaceOrigin(_ call: CAPPluginCall) {
        let raw = (call.getString("origin") ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !raw.isEmpty {
            guard let validated = Self.validateHttpsOrigin(raw) else {
                call.reject("Invalid HTTPS workspace origin", "mobile_workspace_url_invalid")
                return
            }
            BizHubKeychainStore.writeString(validated, account: BizHubKeychainStore.originAccount)
            call.resolve(["origin": validated])
        } else {
            BizHubKeychainStore.writeString(nil, account: BizHubKeychainStore.originAccount)
            call.resolve(["origin": ""])
        }
    }

    @objc public func getAuthToken(_ call: CAPPluginCall) {
        if let token = BizHubKeychainStore.readString(account: BizHubKeychainStore.authTokenAccount), !token.isEmpty {
            call.resolve(["token": token])
        } else {
            call.resolve(["token": NSNull()])
        }
    }

    @objc public func setAuthToken(_ call: CAPPluginCall) {
        let token = call.getString("token")
        BizHubKeychainStore.writeString(token, account: BizHubKeychainStore.authTokenAccount)
        call.resolve()
    }

    @objc public func haptic(_ call: CAPPluginCall) {
        let style = (call.getString("style") ?? "light").lowercased()
        triggerHaptic(style: style)
        call.resolve()
    }

    @objc public func switchWorkspace(_ call: CAPPluginCall) {
        releaseAudioPipelineSync()
        BizHubKeychainStore.writeString(nil, account: BizHubKeychainStore.authTokenAccount)
        BizHubKeychainStore.writeString(nil, account: BizHubKeychainStore.originAccount)
        DispatchQueue.main.async {
            let dataTypes: Set<String> = [
                WKWebsiteDataTypeCookies,
                WKWebsiteDataTypeSessionStorage
            ]
            WKWebsiteDataStore.default().removeData(ofTypes: dataTypes, modifiedSince: .distantPast) {
                call.resolve()
            }
        }
    }

    // MARK: 16kHz S16LE Ring-Buffer Voice Methods

    @objc public func voiceWarmup(_ call: CAPPluginCall) {
        requestRecordPermission { [weak self] granted in
            guard let self = self else { return }
            guard granted else {
                call.resolve(["ok": false])
                return
            }
            self.audioQueue.async {
                let ok = self.ensureEngineRunningOnQueue()
                call.resolve(["ok": ok])
            }
        }
    }

    @objc public func voiceStart(_ call: CAPPluginCall) {
        triggerHaptic(style: "light")
        requestRecordPermission { [weak self] granted in
            guard let self = self else { return }
            guard granted else {
                call.reject("Microphone permission denied", "voice_permission_denied")
                return
            }
            self.audioQueue.async {
                guard self.ensureEngineRunningOnQueue() else {
                    call.reject("Failed to initialize audio engine", "voice_engine_failed")
                    return
                }
                let preRoll = self.ringBuffer.drain()
                self.pendingStreamData = preRoll
                self.captureState = .streaming
                self.flushFullChunksOnQueue()
                call.resolve()
            }
        }
    }

    @objc public func voiceStop(_ call: CAPPluginCall) {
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
            }
            call.resolve()
        }
    }

    @objc public func voiceRelease(_ call: CAPPluginCall) {
        releaseAudioPipelineSync()
        call.resolve()
    }

    // MARK: Audio Engine Internals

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
    }

    private func releaseAudioPipelineSync() {
        audioQueue.sync {
            teardownEngineOnQueue()
        }
    }

    private func teardownEngineOnQueue() {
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

    private func triggerHaptic(style: String) {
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

    private static func validateHttpsOrigin(_ input: String) -> String? {
        guard input.count <= 300,
              let components = URLComponents(string: input),
              components.scheme?.lowercased() == "https",
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              let host = components.host,
              host.contains(".") else {
            return nil
        }
        var clean = URLComponents()
        clean.scheme = "https"
        clean.host = host.lowercased()
        clean.port = components.port
        return clean.string
    }
}
